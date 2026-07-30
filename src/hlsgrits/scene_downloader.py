"""
Scene downloader module

Downloads individual HLS scenes (granules) to local storage with nested
parallelism: tile-level (ProcessPoolExecutor) → scene-level (ThreadPoolExecutor)
→ band-level (concurrent downloads).

Supports two download modes:
    - batch: Download all scenes for a date range at once
    - lazy: On-demand download when scenes are requested
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import numpy as np
import pandas as pd

from hlsgrits.hls_io import stream_granule_band, SpatialMeta
from hlsgrits.hls_search import HLSGranule, search_hls_granules
from hlsgrits.cloud_mask import make_valid_mask_from_config
from hlsgrits.canonical_catalog import normalize_catalog_record, upsert_catalog, is_scene_complete
from hlsgrits.cube_contract import HLS_COLLECTIONS, HLS_PRODUCT_SCENES, SOURCE_HLS
from hlsgrits.logger_config import get_logger
from hlsgrits.scene_catalog import (
    scene_cog_filename,
    scene_multiband_filename,
)

logger = get_logger(__name__)


def _record_grid(tile_id: str, geo_info: dict | None) -> tuple[str, list[float], int, int]:
    """Resolve the spatial identity to record in a scene's catalog row.

    Returns ``(crs_str, transform6, width, height)``.

    Provenance matters here. The catalog's ``grid_id`` must describe the grid the
    data was actually written on, otherwise the resolver cannot match a catalog
    record to its Zarr store, and cross-source alignment silently works off the
    wrong georeferencing.

    Priority:

    1. ``geo_info`` — the georeferencing of the granule that was just written.
       This is the same ``transform``/``width``/``height`` the COG and the Zarr
       store use, so it is authoritative by construction.
    2. The authoritative HLS tile grid from the bundled tile footprints
       (:func:`~hlsgrits.mgrs_tile_data.hls_grid_spec`).

    What is deliberately *not* used any more is
    ``tile_affine_transform(tile_id)`` with a hardcoded 3660x3660: without the
    optional ``mgrs_grid.parquet`` LUT bundled it falls back to the ``mgrs``
    library's 100 km grid-square corner, which for e.g. ``46SEG`` returns origin
    ``(500000, 4209800)`` against the true HLS origin ``(499980, 4200000)`` — off
    by ``(+20 m, +9800 m)``. Every catalog row built that way carried a
    ``grid_id`` that did not match its own Zarr store.
    """
    if geo_info:
        crs = geo_info.get("crs")
        transform = geo_info.get("transform")
        width = geo_info.get("width")
        height = geo_info.get("height")
        if crs is not None and transform is not None and width and height:
            epsg = (
                crs.to_epsg() if hasattr(crs, "to_epsg")
                else int(str(crs).split(":")[-1])
            )
            return (
                f"EPSG:{epsg}",
                [float(v) for v in list(transform)[:6]],
                int(width),
                int(height),
            )

    from hlsgrits.mgrs_tile_data import hls_grid_spec

    spec = hls_grid_spec(tile_id)
    logger.debug(
        "No granule georeferencing available for %s; recording the authoritative "
        "HLS tile grid (%dx%d, origin=(%.1f, %.1f))",
        tile_id, spec.width, spec.height, spec.origin_x, spec.origin_y,
    )
    return str(spec.crs), list(spec.transform), spec.width, spec.height

try:
    from rio_cogeo.cog_translate import cog_translate
    from rio_cogeo.profiles import cog_profiles
    HAS_RIO_COGEO = True
except ImportError:
    HAS_RIO_COGEO = False


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------

@dataclass
class SceneDownloadResult:
    """Result of attempting to download one scene."""
    granule_id: str
    tile_id: str
    status: str                      # "ok" | "partial" | "failed"
    bands_downloaded: list[str] = None
    valid_pixel_pct: float = np.nan
    error: str = None

    def __post_init__(self):
        if self.bands_downloaded is None:
            self.bands_downloaded = []


# ---------------------------------------------------------------------------
# Scene downloader
# ---------------------------------------------------------------------------

class SceneDownloader:
    """
    Download individual HLS scenes to local tile storage.

    Manages nested parallelism:
      - Tile level: ProcessPoolExecutor (existing pattern in workflow.py)
      - Scene level: ThreadPoolExecutor (one worker per concurrent scene)
      - Band level: Sequential or async gather (configurable)
    """

    def __init__(self, config: dict, tile_id: str, base_dir: Path, band_alias: dict = None):
        """
        Initialize downloader for one tile.

        Args:
            config: Full configuration dictionary.
            tile_id: MGRS tile ID (e.g., '50SKE').
            base_dir: Output root directory.
            band_alias: Optional band name mapping dict. If provided, maps logical names
                       to product-specific native names. Format:
                       {product: {logical_name: native_name, ...}, ...}
                       Example: {"HLSL30": {"Coastal": "B01", "Blue": "B02", ...}, ...}
        """
        self.tile_id = tile_id
        self.base_dir = Path(base_dir)
        self.config = config
        self.band_alias = band_alias

        scenes_cfg = config.get("scenes", {})
        parallel_cfg = config.get("parallel", {})

        self.max_concurrent_scenes = parallel_cfg.get("max_scene_workers", 4)
        self.max_concurrent_bands = parallel_cfg.get("max_band_workers", 6)
        self.bands_to_download = scenes_cfg.get("bands", ["B02", "B03", "B04", "B05", "B06", "B07"])
        self.include_fmask = scenes_cfg.get("include_fmask", True)
        self.include_indices = scenes_cfg.get("include_indices", False)
        self.min_valid_pixels_pct = scenes_cfg.get("min_valid_pixels_pct", 20)
        self.output_format = scenes_cfg.get("output_format", "cog")  # "cog" | "zarr" | "both"
        self.band_packing = scenes_cfg.get("band_packing", "multiband")  # "multiband" | "separate"

    def download_scenes(
        self,
        granules: list[HLSGranule],
        skip_existing: bool = True,
    ) -> list[SceneDownloadResult]:
        """
        Download multiple scenes with scene-level parallelism.

        Args:
            granules: List of HLSGranule objects to download.
            skip_existing: If True, skip granules already fully downloaded.

        Returns:
            List of SceneDownloadResult objects (one per input granule).
        """
        if not granules:
            return []

        logger.info(
            "Downloading %d scenes for tile %s with %d concurrent workers",
            len(granules), self.tile_id, self.max_concurrent_scenes,
        )

        results: list[SceneDownloadResult] = []

        with ThreadPoolExecutor(max_workers=self.max_concurrent_scenes) as pool:
            futures = {}
            for granule in granules:
                # Skip if already complete
                if skip_existing and is_scene_complete(
                    self.base_dir, granule.granule_id, self.tile_id, self.bands_to_download
                ):
                    logger.debug("Scene already complete: %s", granule.granule_id)
                    results.append(
                        SceneDownloadResult(
                            granule_id=granule.granule_id,
                            tile_id=self.tile_id,
                            status="ok",
                            bands_downloaded=self.bands_to_download.copy(),
                        )
                    )
                    continue

                future = pool.submit(self._download_single_scene, granule)
                futures[future] = granule

            # Collect results as they complete
            for future in as_completed(futures):
                granule = futures[future]
                try:
                    result = future.result()
                    results.append(result)
                except Exception as e:
                    logger.error("Exception downloading %s: %s", granule.granule_id, e)
                    results.append(
                        SceneDownloadResult(
                            granule_id=granule.granule_id,
                            tile_id=self.tile_id,
                            status="failed",
                            error=str(e),
                        )
                    )

        return results

    def _download_single_scene(self, granule: HLSGranule) -> SceneDownloadResult:
        """
        Download all bands for one scene, write COGs, and update catalog.

        Args:
            granule: HLSGranule to download.

        Returns:
            SceneDownloadResult with download status.
        """
        logger.info(
            "Downloading scene: %s (cloud=%.1f%%)",
            granule.granule_id, granule.cloud_cover,
        )

        # Use flat cog/ directory instead of per-scene subdirectories
        cog_dir = self.base_dir / granule.tile_id / "cog"
        cog_dir.mkdir(parents=True, exist_ok=True)
        logger.info("Downloading scene to COG directory: %s", cog_dir)

        bands_requested = self.bands_to_download.copy()
        if self.include_fmask:
            bands_requested.append("Fmask")

        bands_downloaded = []
        valid_pixel_pct = np.nan
        geo_info = None  # Store geospatial metadata from source HLS file

        # Download bands sequentially or concurrently
        band_data = {}
        for band in bands_requested:
            try:
                # Map logical band name to native band name if band_alias is provided
                native_band_name = band
                logical_band_name = band

                if self.band_alias is not None:
                    # Get the product-specific mapping
                    product = granule.product  # "HLSL30" or "HLSS30"
                    if product in self.band_alias and band in self.band_alias[product]:
                        native_band_name = self.band_alias[product][band]
                        logger.debug(
                            "Mapping logical band %s → native band %s for %s",
                            band, native_band_name, product
                        )
                    # For non-mapped bands (like Fmask), use as-is

                # Get geo_info from the first band downloaded
                if geo_info is None:
                    result = stream_granule_band(granule, native_band_name, return_geo_info=True)
                    if result is None:
                        logger.warning(
                            "Failed to download band %s (native: %s) from %s",
                            logical_band_name, native_band_name, granule.granule_id,
                        )
                        continue
                    data, geo_info = result
                    logger.info(
                        "Extracted geo info from %s: origin=(%.2f, %.2f), size=%dx%d",
                        native_band_name, geo_info['transform'].c, geo_info['transform'].f,
                        geo_info['width'], geo_info['height']
                    )
                else:
                    data = stream_granule_band(granule, native_band_name, return_geo_info=False)
                    if data is None:
                        logger.warning(
                            "Failed to download band %s (native: %s) from %s",
                            logical_band_name, native_band_name, granule.granule_id,
                        )
                        continue

                # Store using logical band name for consistency
                band_data[logical_band_name] = data
            except Exception as e:
                logger.warning(
                    "Error downloading band %s from %s: %s",
                    band, granule.granule_id, e,
                )
                continue

        if not band_data:
            logger.error("No bands downloaded for %s", granule.granule_id)
            return SceneDownloadResult(
                granule_id=granule.granule_id,
                tile_id=self.tile_id,
                status="failed",
                error="No bands downloaded",
            )

        # Compute valid pixel percentage from Fmask if available
        if "Fmask" in band_data:
            fmask = band_data["Fmask"].astype(np.uint8)
            valid_mask = make_valid_mask_from_config(fmask, self.config)
            valid_pixel_pct = 100.0 * np.sum(valid_mask) / valid_mask.size

            # Skip scene if below threshold
            if valid_pixel_pct < self.min_valid_pixels_pct:
                logger.info(
                    "Scene %s below minimum valid pixels (%.1f%% < %.1f%%)",
                    granule.granule_id, valid_pixel_pct, self.min_valid_pixels_pct,
                )
                return SceneDownloadResult(
                    granule_id=granule.granule_id,
                    tile_id=self.tile_id,
                    status="failed",
                    error=f"Valid pixels {valid_pixel_pct:.1f}% below threshold {self.min_valid_pixels_pct}%",
                )

        # Write COGs
        status = "ok"
        if self.band_packing == "multiband":
            try:
                bands_downloaded = self._write_scene_multiband_cog(
                    cog_dir, granule, band_data, geo_info, valid_pixel_pct
                )
            except Exception as e:
                logger.warning(
                    "Failed to write multi-band COG for scene %s: %s",
                    granule.granule_id, e,
                )
                status = "failed"
        else:
            # Legacy: separate file per band
            for band, data in band_data.items():
                try:
                    self._write_scene_band_cog(cog_dir, granule, band, data, geo_info, valid_pixel_pct)
                    bands_downloaded.append(band)
                except Exception as e:
                    logger.warning(
                        "Failed to write COG for band %s in scene %s: %s",
                        band, granule.granule_id, e,
                    )
                    status = "partial"

        if not bands_downloaded:
            return SceneDownloadResult(
                granule_id=granule.granule_id,
                tile_id=self.tile_id,
                status="failed",
                error="No bands could be written",
            )

        # Write to scenes Zarr store (same geo_info and band_data as COG)
        zarr_scenes_config = self.config.get("scenes", {}).get("zarr_scenes", {})
        zarr_enabled = zarr_scenes_config.get("enabled", True)

        if zarr_enabled and geo_info is not None:
            try:
                from hlsgrits.scene_zarr import open_or_create_scenes_zarr, append_scene_to_zarr

                zarr_path = self.base_dir / granule.tile_id / "zarr" / "HLS_scenes.zarr"

                # Build spatial_meta from the same geo_info used for COG
                spatial_meta = SpatialMeta(
                    crs_epsg=geo_info['crs'].to_epsg() if hasattr(geo_info['crs'], 'to_epsg') else int(str(geo_info['crs']).split(':')[-1]),
                    transform=geo_info['transform'],
                    width=geo_info['width'],
                    height=geo_info['height'],
                )

                # Extract actual band names from band_data for Zarr metadata
                band_names_for_zarr = list(band_data.keys())

                zarr_store = open_or_create_scenes_zarr(
                    zarr_path,
                    granule.tile_id,
                    self.config,
                    spatial_meta=spatial_meta,
                    band_names=band_names_for_zarr,
                )

                append_scene_to_zarr(
                    zarr_store,
                    granule,
                    band_data,
                    self.config,
                    cloud_cover=granule.cloud_cover,
                    valid_pixel_pct=valid_pixel_pct,
                )

                logger.info(
                    "Scene appended to Zarr: %s (using same geo_info as COG)",
                    granule.granule_id,
                )
            except Exception as e:
                logger.warning(
                    "Failed to write scene to Zarr for %s: %s",
                    granule.granule_id, e,
                )

        # Build canonical catalog record
        try:
            crs_str, transform, rec_width, rec_height = _record_grid(
                granule.tile_id, geo_info
            )

            # Compute file size in MB
            total_bytes = 0.0
            for band in bands_downloaded:
                fname = scene_cog_filename(granule.tile_id, granule, band, valid_pixel_pct)
                fpath = cog_dir / fname
                if fpath.exists():
                    total_bytes += fpath.stat().st_size

            catalog_record = {
                "item_id": f"{granule.tile_id}_HLS_scenes_{granule.granule_id.split('.')[-2] if '.' in granule.granule_id else 'unknown'}",
                "collection_id": HLS_COLLECTIONS[HLS_PRODUCT_SCENES],
                "product_type": HLS_PRODUCT_SCENES,
                "product_label": f"scenes_{granule.product.replace('HLS', '')}_{granule.granule_id.split('.')[-2] if '.' in granule.granule_id else 'unknown'}",
                "data_source": SOURCE_HLS,
                "tile_id": granule.tile_id,
                "sensor": granule.product.replace("HLS", ""),  # L30 or S30
                "crs": crs_str,
                "transform": [float(v) for v in transform[:6]],
                "width": rec_width,
                "height": rec_height,
                "datetime": pd.Timestamp(granule.date),
                "start_datetime": pd.Timestamp(granule.date),
                "end_datetime": pd.Timestamp(granule.date),
                "month": pd.Timestamp(granule.date).strftime("%Y-%m"),
                "granule_id": granule.granule_id,
                "cloud_cover": float(granule.cloud_cover),
                "valid_pixel_pct": float(valid_pixel_pct),
                "zarr_path": f"zarr/HLS_scenes.zarr",
                "cog_path": f"cog/{scene_cog_filename(granule.tile_id, granule, bands_downloaded[0], valid_pixel_pct) if bands_downloaded else ''}",
                "bands": bands_downloaded,
                "processing_level": "L2",
                "status": status,
                "file_size_mb": round(total_bytes / (1024 ** 2), 3),
            }

            normalized_record = normalize_catalog_record(catalog_record, status=status)
            upsert_catalog(self.base_dir, granule.tile_id, normalized_record)
        except Exception as e:
            logger.warning(
                "Failed to update catalog for scene %s: %s",
                granule.granule_id, e,
            )
            status = "partial"

        logger.info(
            "Scene download %s: %s (%d bands, valid=%.1f%%)",
            status, granule.granule_id, len(bands_downloaded), valid_pixel_pct,
        )

        return SceneDownloadResult(
            granule_id=granule.granule_id,
            tile_id=self.tile_id,
            status=status,
            bands_downloaded=bands_downloaded,
            valid_pixel_pct=valid_pixel_pct,
        )

    def _write_scene_band_cog(
        self,
        cog_dir: Path,
        granule: HLSGranule,
        band: str,
        data: np.ndarray,
        geo_info: dict = None,
        valid_pixel_pct: float = None,
    ) -> None:
        """
        Write a single band to a COG file in flat cog/ directory.

        Args:
            cog_dir: Output cog directory (flat structure, no per-scene subdirs).
            granule: The granule being written.
            band: Band name.
            data: 2-D numpy array (3660 x 3660).
            geo_info: Geospatial metadata from source HLS file. If None, falls back to LUT.
            valid_pixel_pct: Valid pixel percentage (0-100), optional. Added to filename if provided.
        """
        import rasterio
        from rasterio.crs import CRS

        fname = scene_cog_filename(granule.tile_id, granule, band, valid_pixel_pct)
        out_path = cog_dir / fname

        # Use geo_info from source HLS file if available (preferred)
        if geo_info is not None:
            transform = geo_info['transform']
            crs = geo_info['crs']
            width = geo_info['width']
            height = geo_info['height']
            logger.debug(
                "Using transform from source HLS file: origin=(%.2f, %.2f)",
                transform.c, transform.f
            )
        else:
            # Fallback to LUT (may have 1km offset warning)
            from hlsgrits.mgrs_tile_data import tile_utm_epsg, tile_affine_transform
            crs_epsg = tile_utm_epsg(granule.tile_id)
            transform = tile_affine_transform(granule.tile_id)
            crs = CRS.from_epsg(crs_epsg)
            width = 3660
            height = 3660
            logger.warning(
                "No geo_info provided, using LUT (may have ~1km coordinate offset)"
            )

        profile = {
            "driver": "GTiff",
            "width": width,
            "height": height,
            "count": 1,
            "dtype": data.dtype,
            "crs": crs,
            "transform": transform,
            "nodata": np.nan if data.dtype == np.float32 else None,
        }

        with rasterio.open(str(out_path), "w", **profile) as dst:
            dst.write(data, 1)

        logger.debug("Wrote COG: %s", fname)

    def _write_scene_multiband_cog(
        self,
        cog_dir: Path,
        granule: HLSGranule,
        band_data: dict[str, np.ndarray],
        geo_info: dict = None,
        valid_pixel_pct: float = None,
    ) -> list[str]:
        """
        Write all bands to a single multi-band COG file in flat cog/ directory.

        Band order follows the config bands list + Fmask (if present).
        Band descriptions are stored in rasterio band metadata.

        Args:
            cog_dir: Output cog directory (flat structure, no per-scene subdirs).
            granule: The granule being written.
            band_data: Mapping of band_name -> 2-D numpy array.
            geo_info: Geospatial metadata from source HLS file. If None, falls back to LUT.
            valid_pixel_pct: Valid pixel percentage (0-100), optional. Added to filename if provided.

        Returns:
            List of band names written (in order).
        """
        import rasterio
        from rasterio.crs import CRS

        # Determine band order: spectral bands first (in config order), then Fmask
        band_order = [b for b in self.bands_to_download if b in band_data]
        if "Fmask" in band_data and "Fmask" not in band_order:
            band_order.append("Fmask")

        if not band_order:
            return []

        fname = scene_multiband_filename(granule.tile_id, granule, valid_pixel_pct)
        out_path = cog_dir / fname

        # Use geo_info from source HLS file if available (preferred)
        if geo_info is not None:
            transform = geo_info['transform']
            crs = geo_info['crs']
            width = geo_info['width']
            height = geo_info['height']
            logger.debug(
                "Using transform from source HLS file for multiband COG: origin=(%.2f, %.2f)",
                transform.c, transform.f
            )
        else:
            # Fallback to LUT (may have 1km offset warning)
            from hlsgrits.mgrs_tile_data import tile_utm_epsg, tile_affine_transform
            crs_epsg = tile_utm_epsg(granule.tile_id)
            transform = tile_affine_transform(granule.tile_id)
            crs = CRS.from_epsg(crs_epsg)
            width = 3660
            height = 3660
            logger.warning(
                "No geo_info provided, using LUT (may have ~1km coordinate offset)"
            )

        first_band = band_data[band_order[0]]
        n_bands = len(band_order)

        profile = {
            "driver": "GTiff",
            "width": width,
            "height": height,
            "count": n_bands,
            "dtype": "float32",
            "crs": crs,
            "transform": transform,
            "nodata": np.nan,
            "compress": "deflate",
            "tiled": True,
            "blockxsize": 512,
            "blockysize": 512,
        }

        with rasterio.open(str(out_path), "w", **profile) as dst:
            for i, band_name in enumerate(band_order, start=1):
                data = band_data[band_name].astype(np.float32)
                dst.write(data, i)
                dst.set_band_description(i, band_name)

        logger.debug(
            "Wrote multi-band COG: %s (%d bands: %s)",
            fname, n_bands, ", ".join(band_order),
        )
        return band_order


# ---------------------------------------------------------------------------
# Lazy scene manager (on-demand download)
# ---------------------------------------------------------------------------

class LazySceneManager:
    """
    Lazy/on-demand scene download: fetch scenes only when requested.

    Useful for analysis workflows where only specific scenes/dates are needed.
    """

    def __init__(self, config: dict, tile_id: str, base_dir: Path):
        self.config = config
        self.tile_id = tile_id
        self.base_dir = Path(base_dir)
        self.downloader = SceneDownloader(config, tile_id, base_dir)

    def get_scene(
        self,
        granule_or_datetime: HLSGranule | pd.Timestamp,
        bands: Optional[list[str]] = None,
    ) -> dict[str, np.ndarray]:
        """
        Return scene data, downloading if not cached.

        Args:
            granule_or_datetime: Either an HLSGranule object or a datetime
                to search for.
            bands: List of bands to load (default: config bands).

        Returns:
            Dict mapping band name → 2-D numpy array.

        Raises:
            ValueError: If scene not found or download failed.
        """
        if isinstance(granule_or_datetime, pd.Timestamp):
            # Search for a single granule near the given datetime
            search_start = (granule_or_datetime - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
            search_end = (granule_or_datetime + pd.Timedelta(days=1)).strftime("%Y-%m-%d")

            granules = search_hls_granules(
                self.tile_id,
                search_start,
                search_end,
                products=self.config.get("processing", {}).get("products", ["HLSL30", "HLSS30"]),
                cloud_cover_max=self.config.get("scenes", {}).get("max_cloud_cover", 50),
            )
            if not granules:
                raise ValueError(
                    f"No granules found for {self.tile_id} near {granule_or_datetime}"
                )
            # Use the first (closest) result
            granule = granules[0]
        else:
            granule = granule_or_datetime

        # Check if already cached
        if is_scene_complete(self.base_dir, granule, bands or self.downloader.bands_to_download):
            logger.debug("Scene loaded from cache: %s", granule.granule_id)
            return self._load_scene_from_disk(granule, bands)

        # Download
        results = self.downloader.download_scenes([granule], skip_existing=False)
        if not results or results[0].status == "failed":
            raise ValueError(
                f"Failed to download scene {granule.granule_id}: "
                f"{results[0].error if results else 'unknown'}"
            )

        # Load from disk
        return self._load_scene_from_disk(granule, bands)

    def prefetch_range(
        self,
        start_date: str,
        end_date: str,
        max_cloud: Optional[float] = None,
    ) -> int:
        """
        Background download for a date range (warm cache).

        Args:
            start_date: Start date string (YYYY-MM-DD).
            end_date: End date string (YYYY-MM-DD).
            max_cloud: Maximum cloud cover (default: config value).

        Returns:
            Number of scenes downloaded.
        """
        if max_cloud is None:
            max_cloud = self.config.get("scenes", {}).get("max_cloud_cover", 50)

        granules = search_hls_granules(
            self.tile_id,
            start_date,
            end_date,
            products=self.config.get("processing", {}).get("products", ["HLSL30", "HLSS30"]),
            cloud_cover_max=max_cloud,
        )

        results = self.downloader.download_scenes(granules, skip_existing=True)
        ok_count = sum(1 for r in results if r.status == "ok")
        logger.info(
            "Prefetch complete: %d/%d scenes downloaded for %s",
            ok_count, len(results), self.tile_id,
        )
        return ok_count

    def _load_scene_from_disk(
        self,
        granule: HLSGranule,
        bands: Optional[list[str]] = None,
    ) -> dict[str, np.ndarray]:
        """Load a scene's bands from disk."""
        if bands is None:
            bands = self.downloader.bands_to_download

        scene_dir = scene_directory(self.base_dir, granule)
        data: dict[str, np.ndarray] = {}

        for band in bands:
            fname = scene_cog_filename(granule.tile_id, granule, band)
            fpath = scene_dir / fname
            if not fpath.exists():
                logger.warning("Band file not found: %s", fpath)
                continue

            try:
                import rasterio
                with rasterio.open(str(fpath)) as src:
                    data[band] = src.read(1)
            except Exception as e:
                logger.warning("Failed to load %s: %s", fpath, e)

        return data

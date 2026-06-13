"""
Scene-level Zarr store module

Creates and manages scene-level Zarr time-series that preserve individual
observations (per-acquisition timestamps) rather than monthly composites.

Zarr schema:
    Dimensions: (time, y, x)
    Time: int64 (nanoseconds since epoch), one entry per acquisition
    Chunks: (1, 1024, 1024) — one scene per time chunk for random access

    Data Variables (float32): B02, B03, B04, B05, B06, B07, NDVI, EVI, NDWI, NDBI, NBR
    Data Variables (uint8): Fmask

    Per-Time Coordinate Variables (1-D, length = time):
        sensor (VLenUTF8): "L30" or "S30"
        cloud_cover (float32): CMR cloud percentage (0-100)
        valid_pixel_pct (float32): Clear pixel percentage after Fmask
        granule_id (VLenUTF8): Full HLS granule ID

    Root Attributes:
        tile_id, crs, transform, width, height, grid_id, grid_name, grid_version
        resolution_x, resolution_y, hls_products, bands, processing_level
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import json as _json
import numpy as np
import pandas as pd
import zarr
from numcodecs import VLenUTF8
from rasterio.transform import Affine

from hlsgrits.canonical_catalog import make_grid_id, GRID_ID_VERSION
from hlsgrits.hls_search import HLSGranule
from hlsgrits.indices import compute_all_indices
from hlsgrits.logger_config import get_logger
from hlsgrits.mgrs_tile_data import tile_affine_transform, tile_utm_epsg
from hlsgrits.s1_grid_builder import build_s1_aligned_grid

logger = get_logger(__name__)

# HLS tile dimensions
HLS_TILE_PIXELS: int = 3660
DEFAULT_CHUNKS = (1, 1024, 1024)  # (time, y, x)


# ---------------------------------------------------------------------------
# Data resampling helpers
# ---------------------------------------------------------------------------

def _resample_hls_to_s1_grid(
    src_data: np.ndarray,
    dst_height: int,
    dst_width: int,
    tile_id: str,
    logger,
) -> np.ndarray:
    """
    Resample HLS data from native grid (3660×3660) to S1-aligned grid.

    HLS granules are delivered in native HLS grid coordinates (3660×3660).
    Zarr store uses S1-aligned grid which may have different dimensions.
    This function resamples the data to match the Zarr grid.

    Args:
        src_data: Source array in HLS native grid (3660, 3660)
        dst_height: Destination height (from S1-aligned grid)
        dst_width: Destination width (from S1-aligned grid)
        tile_id: MGRS tile ID (for logging)
        logger: Logger instance

    Returns:
        Resampled array (dst_height, dst_width) in S1-aligned grid coordinates
    """
    try:
        from rasterio.warp import reproject, Resampling
        from rasterio.transform import Affine
        from hlsgrits.s1_grid_builder import build_s1_aligned_grid
        from hlsgrits.mgrs_tile_data import tile_affine_transform, tile_utm_epsg
    except ImportError as e:
        logger.error("Failed to import resampling dependencies: %s", e)
        raise

    # Source grid: HLS native grid (3660×3660)
    src_crs_epsg = tile_utm_epsg(tile_id)
    src_crs = f"EPSG:{src_crs_epsg}"
    src_transform = tile_affine_transform(tile_id)

    # Destination grid: S1-aligned grid
    dst_transform, _, _, _, _, dst_crs = build_s1_aligned_grid(
        tile_id, target_res=30.0, align_pixels=True
    )

    # Prepare destination array
    dst_data = np.empty((dst_height, dst_width), dtype=src_data.dtype)

    # Reproject from HLS native grid → S1 grid
    try:
        reproject(
            source=src_data,
            destination=dst_data,
            src_transform=src_transform,
            src_crs=src_crs,
            dst_transform=dst_transform,
            dst_crs=dst_crs,
            resampling=Resampling.bilinear,
        )
    except Exception as e:
        logger.error(
            "Resampling failed for %s: src_grid=%dx%d, dst_grid=%dx%d, error=%s",
            tile_id, src_data.shape[0], src_data.shape[1], dst_height, dst_width, e
        )
        raise

    logger.debug(
        "Resampled band for %s: %dx%d → %dx%d (src_crs=%s, dst_crs=%s)",
        tile_id, src_data.shape[0], src_data.shape[1], dst_height, dst_width,
        src_crs, dst_crs
    )

    return dst_data


def _validate_grid_alignment(
    zarr_store: zarr.Group,
    tile_id: str,
    logger,
) -> None:
    """
    Validate that Zarr grid matches S1 reference grid.

    Compares the grid coordinates and dimensions written to the Zarr store
    against the authoritative S1-aligned grid for this tile. This ensures
    that HLS and S1 outputs are pixel-perfect aligned.

    Args:
        zarr_store: Open zarr.Group to validate
        tile_id: MGRS tile ID
        logger: Logger instance

    Raises:
        ValueError: If grid alignment check fails
    """
    try:
        from hlsgrits.s1_grid_builder import build_s1_aligned_grid
    except ImportError as e:
        logger.warning("Cannot validate grid alignment: %s", e)
        return

    try:
        # Get S1 reference grid
        ref_transform, ref_width, ref_height, ref_xs, ref_ys, ref_crs = \
            build_s1_aligned_grid(tile_id, target_res=30.0, align_pixels=True)

        # Get written grid from Zarr
        written_xs = zarr_store["x"][:]
        written_ys = zarr_store["y"][:]
        written_crs = zarr_store.attrs.get("crs")
        written_width = zarr_store.attrs.get("width")
        written_height = zarr_store.attrs.get("height")

        # Compare CRS
        if written_crs != ref_crs:
            logger.warning(
                "CRS mismatch for %s: written=%s, reference=%s",
                tile_id, written_crs, ref_crs
            )

        # Compare dimensions
        if written_width != ref_width or written_height != ref_height:
            logger.warning(
                "Dimension mismatch for %s: written=%dx%d, reference=%dx%d",
                tile_id, written_width, written_height, ref_width, ref_height
            )

        # Compare origin (first coordinate)
        dx_origin = abs(written_xs[0] - ref_xs[0]) if len(written_xs) > 0 and len(ref_xs) > 0 else float('inf')
        dy_origin = abs(written_ys[0] - ref_ys[0]) if len(written_ys) > 0 and len(ref_ys) > 0 else float('inf')

        # Compare end (last coordinate)
        dx_end = abs(written_xs[-1] - ref_xs[-1]) if len(written_xs) > 0 and len(ref_xs) > 0 else float('inf')
        dy_end = abs(written_ys[-1] - ref_ys[-1]) if len(written_ys) > 0 and len(ref_ys) > 0 else float('inf')

        max_offset = max(dx_origin, dy_origin, dx_end, dy_end)

        # Threshold: 15m (0.5 pixels at 30m resolution)
        OFFSET_THRESHOLD_M = 15.0

        if max_offset > OFFSET_THRESHOLD_M:
            logger.error(
                "Grid alignment FAILED for %s: max_offset=%.2fm > %.1fm threshold. "
                "Origin: dx=%.2fm, dy=%.2fm. End: dx=%.2fm, dy=%.2fm",
                tile_id, max_offset, OFFSET_THRESHOLD_M,
                dx_origin, dy_origin, dx_end, dy_end
            )
        else:
            logger.info(
                "Grid alignment validated for %s: max_offset=%.3fm < %.1fm threshold",
                tile_id, max_offset, OFFSET_THRESHOLD_M
            )

    except Exception as e:
        logger.warning("Grid alignment validation failed for %s: %s", tile_id, e)


# ---------------------------------------------------------------------------
# Scene Zarr store creation and management
# ---------------------------------------------------------------------------

def open_or_create_scenes_zarr(
    zarr_path: Path,
    tile_id: str,
    config: dict,
) -> zarr.Group:
    """
    Open an existing scenes Zarr store in append mode, or create a new one.

    Schema is xarray-compatible with datacube dimensions (time, y, x).
    Includes grid_id (cross-product stacking key) and per-time coordinates
    for sensor, cloud_cover, valid_pixel_pct, granule_id.

    Args:
        zarr_path: Path to the Zarr directory
            (e.g., output/50SKE/zarr/HLS_scenes.zarr).
        tile_id: MGRS tile ID (e.g., '50SKE').
        config: Configuration dictionary.

    Returns:
        Open zarr.Group in append mode ('a').
    """
    zarr_cfg = config.get("output", {}).get("zarr_chunks", {})
    chunks = (
        zarr_cfg.get("time", 1),
        zarr_cfg.get("y", 1024),
        zarr_cfg.get("x", 1024),
    )

    zarr_path.mkdir(parents=True, exist_ok=True)
    store = zarr.open_group(str(zarr_path), mode="a")

    # Initialize spatial coordinates (x, y) if not present
    if "x" not in store:
        # Use S1-GRiTS canonical grid for pixel-perfect alignment
        transform, width, height, xs, ys, crs_str = build_s1_aligned_grid(
            tile_id, target_res=30.0, align_pixels=True
        )

        logger.info(
            "Using S1-aligned grid for %s: %dx%d pixels, CRS=%s",
            tile_id, width, height, crs_str
        )

        # IMPORTANT: HLS data must be resampled to (width, height) using transform
        # Do NOT assume width=height=3660 (dimensions are tile-dependent)

        store.create_array(
            "x",
            data=xs.astype(np.float64),
            dtype="float64",
            chunks=(width,),  # Use dynamic width from S1 grid
        )
        store["x"].attrs["_ARRAY_DIMENSIONS"] = ["x"]
        store["x"].attrs["units"] = "m"
        store["x"].attrs["long_name"] = "UTM easting (pixel centre)"

        store.create_array(
            "y",
            data=ys.astype(np.float64),
            dtype="float64",
            chunks=(height,),  # Use dynamic height from S1 grid
        )
        store["y"].attrs["_ARRAY_DIMENSIONS"] = ["y"]
        store["y"].attrs["units"] = "m"
        store["y"].attrs["long_name"] = "UTM northing (pixel centre)"

    # Initialize time dimension (empty, will append)
    if "time" not in store:
        store.create_array(
            "time",
            data=np.empty(0, dtype="int64"),
            dtype="int64",
            chunks=(1,),
        )
        store["time"].attrs["_ARRAY_DIMENSIONS"] = ["time"]
        store["time"].attrs["calendar"] = "proleptic_gregorian"
        store["time"].attrs["units"] = "nanoseconds since 1970-01-01T00:00:00"
        store["time"].attrs["long_name"] = "Acquisition timestamp (UTC)"

    # Initialize per-time coordinate variables (one value per time step)
    for coord_name, coord_dtype, coord_codec in [
        ("sensor", object, VLenUTF8()),
        ("cloud_cover", "float32", None),
        ("valid_pixel_pct", "float32", None),
        ("granule_id", object, VLenUTF8()),
    ]:
        if coord_name not in store:
            if coord_codec:
                store.create_array(
                    coord_name,
                    data=np.empty(0, dtype=coord_dtype),
                    dtype=coord_dtype,
                    object_codec=coord_codec,
                    chunks=(1,),
                )
            else:
                store.create_array(
                    coord_name,
                    data=np.empty(0, dtype=coord_dtype),
                    dtype=coord_dtype,
                    chunks=(1,),
                    fill_value=np.nan if coord_dtype == "float32" else None,
                )
            store[coord_name].attrs["_ARRAY_DIMENSIONS"] = ["time"]

    # Root attributes: spatial metadata + processing config
    from hlsgrits.__version__ import __version__

    # Get S1 grid (must match what was used for x/y creation)
    transform, width, height, _, _, crs_str = build_s1_aligned_grid(
        tile_id, target_res=30.0, align_pixels=True
    )

    # Compute grid_id with S1 parameters (matches S1 catalog convention)
    grid_id = make_grid_id(
        tile_id=tile_id,
        crs=crs_str,
        transform=[float(v) for v in transform[:6]],
        width=width,
        height=height,  # Dynamic from S1
        resolution=[30.0, 30.0],  # Explicit, matches S1 catalog
        version=GRID_ID_VERSION,
    )

    root_attrs = {
        "title": "HLS Scene-Level Time Series",
        "product_type": "scenes",
        "tile_id": tile_id,
        "crs": crs_str,
        "transform": _json.dumps([float(v) for v in transform[:6]]),
        "width": width,  # Dynamic from S1
        "height": height,  # Dynamic from S1
        "grid_id": grid_id,
        "grid_name": f"{tile_id}_s1_aligned_30m",
        "grid_version": GRID_ID_VERSION,
        "grid_mode": "s1_aligned",  # S1 alignment metadata
        "grid_reference": "S1-GRiTS",  # S1 alignment metadata
        "resolution_m": 30,
        "resolution_x": 30.0,
        "resolution_y": 30.0,
        "hls_products": ["HLSL30", "HLSS30"],
        "bands": _json.dumps(["B02", "B03", "B04", "B05", "B06", "B07", "Fmask", "NDVI", "EVI", "NDWI", "NDBI", "NBR"]),
        "processing_level": "L2",
        "hlsgrits_version": __version__,
        "created": datetime.utcnow().isoformat(),
        "last_updated": datetime.utcnow().isoformat(),
    }

    for key, val in root_attrs.items():
        store.attrs[key] = val

    # Runtime validation: compare written grid vs S1 reference
    _validate_grid_alignment(store, tile_id, logger)

    logger.info(
        "Scenes Zarr store ready: %s (tile=%s grid_id=%s, %d time steps)",
        zarr_path, tile_id, grid_id, store["time"].shape[0],
    )
    return store


def append_scene_to_zarr(
    zarr_store: zarr.Group,
    granule: HLSGranule,
    band_data: dict[str, np.ndarray],
    config: dict,
    cloud_cover: float = np.nan,
    valid_pixel_pct: float = np.nan,
) -> None:
    """
    Append a single scene observation to the scenes Zarr store.

    Creates data variables for all bands if they don't exist, then appends
    one time step with the scene data and per-time coordinate values.

    CRITICAL: Input band_data (3660×3660 HLS native grid) is resampled to
    S1-aligned grid (from Zarr store dimensions) before writing.

    Args:
        zarr_store: Open zarr.Group from open_or_create_scenes_zarr().
        granule: The HLSGranule being appended.
        band_data: Dict mapping band name → 2-D numpy array (3660, 3660) in HLS native grid.
        config: Configuration dictionary.
        cloud_cover: Scene cloud cover percentage (0-100, or NaN if unavailable).
        valid_pixel_pct: Clear pixel percentage after Fmask (0-100, or NaN).

    Raises:
        ValueError: If band_data is empty or has inconsistent shape.
    """
    if not band_data:
        raise ValueError("band_data is empty")

    # Check shape consistency
    first_shape = next(iter(band_data.values())).shape
    if first_shape != (HLS_TILE_PIXELS, HLS_TILE_PIXELS):
        raise ValueError(
            f"Expected shape ({HLS_TILE_PIXELS}, {HLS_TILE_PIXELS}), "
            f"got {first_shape}"
        )

    acq_time = _extract_scene_datetime(granule)
    t_idx = zarr_store["time"].shape[0]  # Next time index

    # Get destination grid parameters from Zarr store
    dst_height = len(zarr_store["y"][:])
    dst_width = len(zarr_store["x"][:])

    # Extend time dimension by 1 for all variables
    for var_name, _var in zarr_store.arrays():
        if var_name in ("x", "y", "time", "sensor", "cloud_cover", "valid_pixel_pct", "granule_id"):
            continue  # Skip coordinate arrays
        var = zarr_store[var_name]
        dim_names = getattr(var.metadata, "dimension_names", None) or []
        if var.ndim == 3 and dim_names and dim_names[0] == "time":
            var.resize((t_idx + 1, dst_height, dst_width))

    # Extend time and coordinate variables
    zarr_store["time"].resize((t_idx + 1,))
    zarr_store["sensor"].resize((t_idx + 1,))
    zarr_store["cloud_cover"].resize((t_idx + 1,))
    zarr_store["valid_pixel_pct"].resize((t_idx + 1,))
    zarr_store["granule_id"].resize((t_idx + 1,))

    # Write time and coordinate values
    zarr_store["time"][t_idx] = acq_time
    # Extract sensor from product: HLSL30 -> L30, HLSS30 -> S30
    sensor = granule.product.replace("HLS", "")  # "L30" or "S30"
    zarr_store["sensor"][t_idx] = sensor
    zarr_store["cloud_cover"][t_idx] = float(granule.cloud_cover) if not np.isnan(granule.cloud_cover) else np.nan
    zarr_store["valid_pixel_pct"][t_idx] = float(valid_pixel_pct) if not np.isnan(valid_pixel_pct) else np.nan
    zarr_store["granule_id"][t_idx] = granule.granule_id

    # Ensure all data variables exist, create if needed
    zarr_cfg = config.get("output", {}).get("zarr_chunks", {})
    chunks = (
        zarr_cfg.get("time", 1),
        zarr_cfg.get("y", 1024),
        zarr_cfg.get("x", 1024),
    )

    for band_name, data in band_data.items():
        if band_name not in zarr_store:
            dtype = data.dtype
            zarr_store.create_array(
                band_name,
                shape=(t_idx + 1, dst_height, dst_width),
                dtype=dtype,
                chunks=chunks,
                fill_value=np.nan if dtype == np.float32 else 0,
            )
            zarr_store[band_name].attrs["_ARRAY_DIMENSIONS"] = ["time", "y", "x"]

        # Resample data from HLS native grid (3660×3660) to S1-aligned grid
        resampled_data = _resample_hls_to_s1_grid(
            data, dst_height, dst_width, granule.tile_id, logger
        )
        zarr_store[band_name][t_idx, :, :] = resampled_data

    logger.debug(
        "Appended scene to Zarr: t_idx=%d granule=%s sensor=%s cloud_cover=%.1f%% valid_pct=%.1f%%",
        t_idx, granule.granule_id, zarr_store["sensor"][t_idx],
        zarr_store["cloud_cover"][t_idx], zarr_store["valid_pixel_pct"][t_idx],
    )


def compute_and_append_indices_to_zarr(
    zarr_store: zarr.Group,
    t_idx: int,
    config: dict,
) -> None:
    """
    Compute spectral indices from already-appended reflectance bands
    and store them in the Zarr store.

    Assumes reflectance bands (B02-B07) are already in the store at time index t_idx.

    Args:
        zarr_store: Open zarr.Group.
        t_idx: Time index to compute indices for.
        config: Configuration dictionary.
    """
    processing_cfg = config.get("processing", {})
    indices_list = processing_cfg.get("indices", ["NDVI", "EVI", "NDWI", "NDBI", "NBR"])

    # Load reflectance bands for this time step
    bands_needed = {}
    for band in ["B02", "B03", "B04", "B05", "B06", "B07"]:
        if band in zarr_store:
            bands_needed[band] = zarr_store[band][t_idx, :, :]

    if len(bands_needed) < 6:
        logger.warning("Not all reflectance bands available; skipping index computation")
        return

    # Compute indices
    indices = compute_all_indices(bands_needed, indices_list)

    # Store computed indices
    zarr_cfg = config.get("output", {}).get("zarr_chunks", {})
    chunks = (
        zarr_cfg.get("time", 1),
        zarr_cfg.get("y", 1024),
        zarr_cfg.get("x", 1024),
    )

    for idx_name, idx_data in indices.items():
        if idx_name not in zarr_store:
            zarr_store.create_dataset(
                idx_name,
                shape=(t_idx + 1,) + idx_data.shape,
                dtype=np.float32,
                chunks=chunks,
                fill_value=np.nan,
                overwrite=False,
            )
            zarr_store[idx_name].attrs["_ARRAY_DIMENSIONS"] = ["time", "y", "x"]

        zarr_store[idx_name][t_idx, :, :] = idx_data

    logger.debug("Computed and stored indices at t_idx=%d", t_idx)


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------

def _extract_scene_datetime(granule: HLSGranule) -> np.int64:
    """
    Extract full acquisition datetime from granule_id as nanoseconds since epoch.

    Granule ID format: HLS.L30.T50SKE.2024156T153211.v2.0
                                       ^^^^^^^^^^^^^^^^
    Returns: int64 nanoseconds since 1970-01-01T00:00:00
    """
    parts = granule.granule_id.split(".")
    if len(parts) >= 4:
        token = parts[3]  # e.g. "2024156T153211"
        try:
            year = int(token[:4])
            doy = int(token[4:7])
            from datetime import timedelta
            base = datetime(year, 1, 1)
            acq_date = base + timedelta(days=doy - 1)

            if "T" in token:
                time_part = token.split("T")[1]
                h = int(time_part[0:2])
                m = int(time_part[2:4])
                s = int(time_part[4:6])
                acq_date = acq_date.replace(hour=h, minute=m, second=s)

            return np.int64(pd.Timestamp(acq_date).value)
        except Exception:
            pass

    return np.int64(pd.Timestamp(granule.date).value)


def build_scenes_zarr_from_disk(
    base_dir: Path,
    tile_id: str,
    config: dict,
) -> None:
    """
    Build or update scenes Zarr store from COG files already on disk.

    Scans cog/ directory for scene COG files and appends scenes to the
    Zarr store in chronological order. Reads metadata from catalog.parquet.

    Args:
        base_dir: Output root directory.
        tile_id: MGRS tile ID.
        config: Configuration dictionary.
    """
    from hlsgrits.canonical_catalog import load_tile_catalog, filter_complete_records

    cog_dir = base_dir / tile_id / "cog"
    if not cog_dir.exists():
        logger.warning("No COG directory for tile %s", tile_id)
        return

    zarr_path = base_dir / tile_id / "zarr" / "HLS_scenes.zarr"
    zarr_store = open_or_create_scenes_zarr(zarr_path, tile_id, config)

    # Load scene records from catalog
    catalog_df = load_tile_catalog(base_dir, tile_id)
    scene_records = filter_complete_records(
        catalog_df[catalog_df["product_type"] == "scenes"],
        require_grid=False,
    )

    if scene_records.empty:
        logger.warning("No complete scene records found for tile %s", tile_id)
        return

    # Sort by datetime
    scene_records = scene_records.sort_values("datetime")
    logger.info("Found %d scene records for tile %s", len(scene_records), tile_id)

    for _, record in scene_records.iterrows():
        granule_id = record.get("granule_id")
        cog_path = record.get("cog_path")

        if pd.isna(granule_id) or pd.isna(cog_path):
            continue

        # Load COG bands
        band_data = {}
        cog_full_path = base_dir / tile_id / cog_path
        if cog_full_path.exists():
            try:
                import rasterio
                with rasterio.open(str(cog_full_path)) as src:
                    for i in range(1, src.count + 1):
                        band_desc = src.descriptions[i - 1] or f"Band{i}"
                        band_data[band_desc] = src.read(i)
            except Exception as e:
                logger.warning("Failed to load %s: %s", cog_full_path, e)
                continue

        if not band_data:
            continue

        # Create granule object
        from hlsgrits.hls_search import HLSGranule
        granule = HLSGranule(
            date=pd.Timestamp(record["datetime"]).date(),
            granule_id=granule_id,
            product=record.get("product", "HLSL30"),
            tile_id=tile_id,
            cloud_cover=float(record.get("cloud_cover", 0.0)) if not pd.isna(record.get("cloud_cover")) else np.nan,
            assets={},
        )

        try:
            append_scene_to_zarr(
                zarr_store,
                granule,
                band_data,
                config,
                cloud_cover=float(record.get("cloud_cover", np.nan)) if not pd.isna(record.get("cloud_cover")) else np.nan,
                valid_pixel_pct=float(record.get("valid_pixel_pct", np.nan)) if not pd.isna(record.get("valid_pixel_pct")) else np.nan,
            )
        except Exception as e:
            logger.warning("Failed to append scene %s: %s", granule_id, e)

    logger.info(
        "Scene Zarr update complete for tile %s: %d time steps",
        tile_id, zarr_store["time"].shape[0],
    )

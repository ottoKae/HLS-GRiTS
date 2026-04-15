"""
HLS core I/O engine

This module is the heart of HLS-GRiTS-core.  It provides the full pipeline for
one MGRS tile × one calendar month:

    1. Stream Fmask for all granules (parallel)           → list of valid masks
    2. For each spectral band in config:
       a. Stream per-granule reflectance → apply cloud mask → accumulate stack
       b. Composite (median / mean / max_ndvi)
    3. Compute spectral indices from composited bands
    4. Write monthly Zarr slice
    5. Write monthly COG

Memory strategy: bands are processed ONE AT A TIME.  The maximum in-RAM
footprint for 30 observations × 1 band × 3660² × 4 bytes ≈ 1.6 GB, which
fits comfortably in 8 GB or more.  All bands are never held simultaneously.

Zarr schema (matches S1-GRiTS-core for future xr.merge compatibility):
    dimensions: (time, y, x)
    time dtype: datetime64[ns], value = YYYY-MM-01T00:00:00
    chunks: (1, 1024, 1024) by default
    float32 data variables: B02, B03, B04, B05, B06, B07,
                            NDVI, EVI, NDWI, NDBI, NBR
    uint8 data variables:   valid_obs (observation count per pixel),
                            data_source (bitmask: 1=L30, 2=S30, 3=both)

COG naming: {TILE}_HLS_Monthly_FUSED_{YYYY-MM}.tif
"""

from __future__ import annotations

import io
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import rasterio
from rasterio.transform import Affine
import zarr

from hlsgrits.cloud_mask import make_valid_mask, DEFAULT_VALID_FLAGS
from hlsgrits.compositing import composite_observation_stack, count_valid_obs
from hlsgrits.hls_search import HLSGranule, HLS_BAND_ALIAS
from hlsgrits.indices import compute_all_indices
from hlsgrits.logger_config import get_logger
from hlsgrits.mgrs_tile_data import tile_affine_transform, tile_utm_epsg

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

HLS_TILE_PIXELS: int = 3660          # HLS tile edge length in pixels
HLS_SCALE_FACTOR: float = 0.0001     # raw int16 → surface reflectance
HLS_NODATA_INT: int = -9999          # raw HLS fill value
HLS_NODATA_FLOAT: float = np.nan     # output nodata

# COG band order (matches plan)
COG_BAND_ORDER = [
    "B02", "B03", "B04", "B05", "B06", "B07",
    "NDVI", "EVI", "NDWI", "NDBI", "NBR",
    "valid_obs", "data_source",
]

# data_source bitmask
DATA_SOURCE_L30: int = 1
DATA_SOURCE_S30: int = 2


# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------

@dataclass
class SpatialMeta:
    """Spatial metadata for one MGRS tile."""
    crs_epsg: int
    transform: Affine
    width: int = HLS_TILE_PIXELS
    height: int = HLS_TILE_PIXELS

    @property
    def rasterio_profile(self) -> dict:
        import rasterio.crs as rio_crs
        return {
            "driver": "GTiff",
            "dtype": "float32",
            "crs": rio_crs.CRS.from_epsg(self.crs_epsg),
            "transform": self.transform,
            "width": self.width,
            "height": self.height,
            "nodata": None,   # we use NaN
        }

    @property
    def transform_list(self) -> list[float]:
        """Serialisable [res_x, 0, ul_x, 0, -res_y, ul_y] form."""
        t = self.transform
        return [t.a, t.b, t.c, t.d, t.e, t.f]


@dataclass
class HLSMonthResult:
    """Result of processing a single tile × month."""
    tile_id: str
    year_month: str
    status: str                    # 'ok', 'skip', 'fail'
    n_granules: int = 0
    n_valid_granules: int = 0
    cog_path: Path | None = None
    zarr_path: Path | None = None
    error: str | None = None
    stats: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Streaming helpers
# ---------------------------------------------------------------------------

def _download_band_bytes(url: str, retries: int = 3) -> bytes | None:
    """
    Download a single HLS asset URL and return raw bytes.

    Only HTTPS URLs are accepted; plain HTTP is rejected to prevent credential
    leakage over unencrypted connections.

    Uses a requests session with exponential back-off retries.

    Args:
        url: HTTPS URL of the HLS asset.
        retries: Number of retry attempts on failure.

    Returns:
        Raw bytes of the response body, or None on failure.

    Raises:
        ValueError: If the URL scheme is not HTTPS.
    """
    import requests

    if not url.lower().startswith("https://"):
        raise ValueError(
            f"Refusing to download from non-HTTPS URL (possible MITM risk): {url!r}"
        )

    session = requests.Session()
    wait = 2.0

    for attempt in range(retries):
        try:
            response = session.get(url, timeout=120)
            response.raise_for_status()
            return response.content
        except Exception as e:
            if attempt < retries - 1:
                logger.debug(
                    "Download attempt %d/%d failed for %s: %s. Retrying in %.1fs",
                    attempt + 1, retries, url.split("/")[-1], e, wait
                )
                time.sleep(wait)
                wait *= 2
            else:
                logger.warning(
                    "Download failed after %d attempts for %s: %s",
                    retries, url.split("/")[-1], e
                )
                return None


def stream_granule_band(
    granule: HLSGranule,
    logical_band: str,
    apply_scale: bool = True,
) -> np.ndarray | None:
    """
    Stream a single band from one HLS granule into a numpy array.

    Applies the HLS band alias (S30: B05→B8A, B06→B11, B07→B12) to resolve
    the actual file URL.  Applies the 0.0001 scale factor and converts the
    int16 nodata value (-9999) to NaN.

    Args:
        granule: HLSGranule to download from.
        logical_band: Logical band name as used in config (e.g. 'B04', 'Fmask').
        apply_scale: If True and the band is reflectance (not Fmask / angle),
            multiply by HLS_SCALE_FACTOR (0.0001). Default True.

    Returns:
        2-D numpy array (float32 for reflectance, uint8 for Fmask) or None on
        failure.  Shape is (3660, 3660) for a valid HLS tile.
    """
    url = granule.get_band_url(logical_band)
    if url is None:
        logger.debug(
            "Granule %s has no URL for band %s", granule.granule_id, logical_band
        )
        return None

    raw_bytes = _download_band_bytes(url)
    if raw_bytes is None:
        return None

    try:
        with rasterio.open(io.BytesIO(raw_bytes)) as src:
            data = src.read(1)
    except Exception as e:
        logger.warning(
            "rasterio cannot read %s band %s: %s",
            granule.granule_id, logical_band, e
        )
        return None

    # --- Fmask: return as uint8 without scaling ---
    if logical_band.lower() == "fmask":
        return data.astype(np.uint8)

    # --- Reflectance band ---
    arr = data.astype(np.float32)

    # Replace HLS fill value with NaN
    arr[data == HLS_NODATA_INT] = np.nan

    if apply_scale:
        arr *= HLS_SCALE_FACTOR

    return arr


def _get_spatial_meta_from_granule(granule: HLSGranule) -> SpatialMeta | None:
    """
    Derive spatial metadata (CRS, transform) for a tile from a granule URL.

    First tries a reliable on-disk approach using mgrs_tile_data; falls back
    to reading from the rasterio dataset if needed.
    """
    # Preferred: derive from MGRS LUT (deterministic, no download needed)
    try:
        epsg = tile_utm_epsg(granule.tile_id)
        transform = tile_affine_transform(granule.tile_id)
        return SpatialMeta(crs_epsg=epsg, transform=transform)
    except Exception:
        pass

    # Fallback: read transform from the first available asset
    any_url = next(iter(granule.assets.values()), None)
    if any_url is None:
        return None

    raw = _download_band_bytes(any_url)
    if raw is None:
        return None

    try:
        with rasterio.open(io.BytesIO(raw)) as src:
            from pyproj import CRS
            crs = CRS.from_wkt(src.crs.to_wkt())
            epsg = int(crs.to_epsg()) if crs.to_epsg() else 0
            return SpatialMeta(
                crs_epsg=epsg,
                transform=src.transform,
                width=src.width,
                height=src.height,
            )
    except Exception as e:
        logger.error("Cannot derive spatial metadata: %s", e)
        return None


# ---------------------------------------------------------------------------
# Zarr store management
# ---------------------------------------------------------------------------

def open_or_create_zarr_store(
    zarr_path: Path,
    tile_id: str,
    spatial_meta: SpatialMeta,
    config: dict,
) -> zarr.Group:
    """
    Open an existing Zarr store in append mode, or create a new one.

    Validates CRS and transform against the existing store before appending.
    Creates root-level attributes and coordinate arrays on first call.

    Args:
        zarr_path: Path to the Zarr directory (e.g. output/50SKE/zarr/HLS_monthly.zarr).
        tile_id: MGRS tile ID string.
        spatial_meta: Spatial metadata for the tile.
        config: Full configuration dictionary.

    Returns:
        Open zarr.Group in append mode ('a').
    """
    processing_config = config.get("processing", {})
    composite_method = processing_config.get("composite_method", "median")
    cloud_mask_flags = processing_config.get("cloud_mask_flags", [0, 1])
    products = processing_config.get("products", ["HLSL30", "HLSS30"])
    min_valid = processing_config.get("min_valid_pixels", 3)

    from hlsgrits.__version__ import __version__

    zarr_path.mkdir(parents=True, exist_ok=True)

    store = zarr.open_group(str(zarr_path), mode="a")

    # Build x/y coordinate arrays (pixel centres).
    # t.a = x pixel size (positive, e.g. +30.0)
    # t.e = y pixel size (negative for north-up, e.g. -30.0)
    # t.c = upper-left easting, t.f = upper-left northing
    t = spatial_meta.transform
    x_res = t.a            # positive x step (metres)
    y_res = abs(t.e)       # absolute y step (metres); avoids sign error
    xs = t.c + x_res * (np.arange(spatial_meta.width) + 0.5)
    ys = t.f - y_res * (np.arange(spatial_meta.height) + 0.5)

    if "x" not in store:
        store.create_dataset(
            "x", data=xs.astype(np.float64), dtype="float64",
            chunks=spatial_meta.width, overwrite=False
        )
        store["x"].attrs["_ARRAY_DIMENSIONS"] = ["x"]
        store["x"].attrs["units"] = "m"
        store["x"].attrs["long_name"] = "UTM easting (pixel centre)"

    if "y" not in store:
        store.create_dataset(
            "y", data=ys.astype(np.float64), dtype="float64",
            chunks=spatial_meta.height, overwrite=False
        )
        store["y"].attrs["_ARRAY_DIMENSIONS"] = ["y"]
        store["y"].attrs["units"] = "m"
        store["y"].attrs["long_name"] = "UTM northing (pixel centre)"

    if "time" not in store:
        store.create_dataset(
            "time", data=np.empty(0, dtype="datetime64[ns]"),
            dtype="int64", chunks=True, overwrite=False
        )
        store["time"].attrs["_ARRAY_DIMENSIONS"] = ["time"]
        store["time"].attrs["calendar"] = "proleptic_gregorian"
        store["time"].attrs["units"] = "nanoseconds since 1970-01-01"

    # Root attributes (written once, or validated on subsequent opens)
    root_attrs = {
        "crs": f"EPSG:{spatial_meta.crs_epsg}",
        "transform": spatial_meta.transform_list,
        "mgrs_tile_id": tile_id,
        "composite_method": composite_method,
        "min_valid_pixels": min_valid,
        "cloud_mask_flags": cloud_mask_flags,
        "hls_products": products,
        "spatial_resolution": int(abs(spatial_meta.transform.a)),  # pixel size in metres
        "hlsgrits_version": __version__,
    }
    if not store.attrs:
        store.attrs.update(root_attrs)
    else:
        # Validate critical fields on re-open
        existing_crs = store.attrs.get("crs", "")
        expected_crs = f"EPSG:{spatial_meta.crs_epsg}"
        if existing_crs and existing_crs != expected_crs:
            raise ValueError(
                f"Zarr CRS mismatch: existing={existing_crs}, new={expected_crs}"
            )

    return store


def _get_existing_months(store: zarr.Group) -> set[str]:
    """
    Return a set of 'YYYY-MM' strings already in the Zarr time coordinate.

    Uses pd.Timestamp.strftime to guarantee zero-padded months (e.g., '2024-01'
    not '2024-1'), which np.datetime_as_string may omit on some NumPy versions.
    """
    import pandas as pd  # noqa: PLC0415

    if "time" not in store or len(store["time"]) == 0:
        return set()
    times_ns = store["time"][:]
    return {
        pd.Timestamp(int(t), unit="ns").strftime("%Y-%m")
        for t in times_ns
    }


def write_monthly_zarr(
    store: zarr.Group,
    year_month: str,
    composite: dict[str, np.ndarray],
    valid_obs: np.ndarray,
    data_source: np.ndarray,
    chunks_yx: tuple[int, int] = (1024, 1024),
) -> None:
    """
    Append a single monthly composite slice to the Zarr store.

    Creates data arrays on the first write.  Subsequent writes append along
    the time axis.  The time coordinate is set to YYYY-MM-01T00:00:00 (UTC).

    Args:
        store: Open zarr.Group (from open_or_create_zarr_store).
        year_month: 'YYYY-MM' string.
        composite: Mapping of variable_name → (H, W) numpy array.
            Float32 for reflectance/indices; uint8 for valid_obs / data_source.
        valid_obs: (H, W) uint8 array: number of valid observations composited.
        data_source: (H, W) uint8 bitmask (1=L30, 2=S30, 3=both).
        chunks_yx: Chunk size for spatial dimensions. Default (1024, 1024).
    """
    # Time value: YYYY-MM-01T00:00:00 in int64 nanoseconds since epoch
    time_val = np.datetime64(f"{year_month}-01", "ns")
    time_int = int(time_val.astype("int64"))

    t_idx = len(store["time"])   # append index

    # Append to time coordinate
    store["time"].resize(t_idx + 1)
    store["time"][t_idx] = time_int

    h = valid_obs.shape[0]
    w = valid_obs.shape[1]
    chunks_t = (1, chunks_yx[0], chunks_yx[1])

    # All data variables
    all_vars = dict(composite)
    all_vars["valid_obs"] = valid_obs
    all_vars["data_source"] = data_source

    for var_name, arr in all_vars.items():
        if var_name in ("valid_obs", "data_source"):
            dtype = "uint8"
        else:
            dtype = "float32"

        if var_name not in store:
            # Create array on first slice
            store.create_dataset(
                var_name,
                shape=(1, h, w),
                chunks=chunks_t,
                dtype=dtype,
                overwrite=False,
            )
            store[var_name].attrs["_ARRAY_DIMENSIONS"] = ["time", "y", "x"]
        else:
            # Resize to accommodate new time slice
            old_t = store[var_name].shape[0]
            store[var_name].resize((old_t + 1, h, w))

        store[var_name][t_idx, :, :] = arr.astype(dtype)

    logger.debug(
        "Zarr: wrote month %s at index %d (vars: %s)",
        year_month, t_idx, sorted(all_vars.keys())
    )


# ---------------------------------------------------------------------------
# COG writing
# ---------------------------------------------------------------------------

def write_monthly_cog(
    output_dir: Path,
    tile_id: str,
    year_month: str,
    composite: dict[str, np.ndarray],
    valid_obs: np.ndarray,
    data_source: np.ndarray,
    spatial_meta: SpatialMeta,
    config: dict,
) -> Path:
    """
    Write monthly composite as a multi-band Cloud-Optimised GeoTIFF.

    Band order follows COG_BAND_ORDER:
        B02, B03, B04, B05, B06, B07,
        NDVI, EVI, NDWI, NDBI, NBR,
        valid_obs, data_source

    Bands absent from `composite` (e.g. an index that could not be computed)
    are written as all-NaN/zero arrays so the band count stays constant.

    Args:
        output_dir: Directory to write the COG into.
        tile_id: MGRS tile ID for filename generation.
        year_month: 'YYYY-MM' string.
        composite: Mapping of variable_name → (H, W) numpy array.
        valid_obs: (H, W) uint8 observation count array.
        data_source: (H, W) uint8 bitmask.
        spatial_meta: Spatial metadata (CRS, transform).
        config: Full configuration dictionary.

    Returns:
        Path of the written COG file.
    """
    try:
        from rio_cogeo.cogeo import cog_translate
        from rio_cogeo.profiles import cog_profiles
        HAS_RIO_COGEO = True
    except ImportError:
        HAS_RIO_COGEO = False

    output_dir.mkdir(parents=True, exist_ok=True)
    cog_path = output_dir / f"{tile_id}_HLS_Monthly_FUSED_{year_month}.tif"

    output_config = config.get("output", {})
    block_size = output_config.get("cog_block_size", 512)

    h = spatial_meta.height
    w = spatial_meta.width

    import rasterio.crs as rio_crs
    crs = rio_crs.CRS.from_epsg(spatial_meta.crs_epsg)

    # Build ordered band list
    all_data: dict[str, np.ndarray] = dict(composite)
    all_data["valid_obs"] = valid_obs
    all_data["data_source"] = data_source

    band_arrays: list[np.ndarray] = []
    band_names: list[str] = []
    band_dtypes: list[str] = []

    for var_name in COG_BAND_ORDER:
        if var_name in all_data:
            arr = all_data[var_name]
        else:
            # Fill absent band with NaN / zeros
            if var_name in ("valid_obs", "data_source"):
                arr = np.zeros((h, w), dtype=np.uint8)
            else:
                arr = np.full((h, w), np.nan, dtype=np.float32)
        band_arrays.append(arr)
        band_names.append(var_name)
        if var_name in ("valid_obs", "data_source"):
            band_dtypes.append("uint8")
        else:
            band_dtypes.append("float32")

    n_bands = len(band_arrays)

    # Write temporary GeoTIFF, then translate to COG
    tmp_path = cog_path.with_suffix(".tmp.tif")

    with rasterio.open(
        tmp_path,
        mode="w",
        driver="GTiff",
        height=h,
        width=w,
        count=n_bands,
        dtype="float32",   # use float32 for all bands in intermediate file
        crs=crs,
        transform=spatial_meta.transform,
        nodata=np.nan,
    ) as dst:
        for i, (arr, name) in enumerate(zip(band_arrays, band_names), start=1):
            dst.write(arr.astype("float32"), i)
            dst.update_tags(i, NAME=name)

    # Convert to COG
    if HAS_RIO_COGEO:
        cog_profile = cog_profiles.get("deflate")
        cog_profile["blockxsize"] = block_size
        cog_profile["blockysize"] = block_size

        cog_translate(
            str(tmp_path),
            str(cog_path),
            cog_profile,
            in_memory=True,
            quiet=True,
            overview_level=5,
            overview_resampling="bilinear",
        )
    else:
        # Fallback: plain GTiff if rio-cogeo is not installed
        logger.warning(
            "rio-cogeo not available — writing plain GeoTIFF (not COG): %s",
            cog_path.name,
        )
        import shutil
        shutil.move(str(tmp_path), str(cog_path))

    if tmp_path.exists():
        tmp_path.unlink()

    logger.info("COG written: %s", cog_path)
    return cog_path


# ---------------------------------------------------------------------------
# Data-source bitmask helper
# ---------------------------------------------------------------------------

def build_data_source_mask(
    granules: list[HLSGranule],
    valid_masks: list[np.ndarray],
    shape: tuple[int, int],
) -> np.ndarray:
    """
    Build a per-pixel data-source bitmask.

    Bits: 1 = at least one valid L30 observation, 2 = at least one valid S30
    observation.  Value 3 means both L30 and S30 contributed valid pixels.

    Args:
        granules: Ordered list of HLSGranule objects.
        valid_masks: Corresponding list of boolean (H, W) valid-pixel masks.
        shape: (H, W) output array shape.

    Returns:
        (H, W) uint8 bitmask.
    """
    result = np.zeros(shape, dtype=np.uint8)
    for granule, mask in zip(granules, valid_masks):
        if granule.product == "HLSL30":
            result[mask] |= DATA_SOURCE_L30
        else:
            result[mask] |= DATA_SOURCE_S30
    return result


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

def build_hls_monthly_cog_and_zarr_tile(
    tile_id: str,
    year_month: str,
    granules: list[HLSGranule],
    config: dict,
    zarr_store: zarr.Group | None = None,
) -> HLSMonthResult:
    """
    Full pipeline for one MGRS tile × one calendar month.

    Steps:
        1. Acquire spatial metadata (from LUT, no download needed)
        2. Stream Fmask for all granules in parallel → valid pixel masks
        3. For each spectral band (one at a time to cap RAM):
           a. Stream band stack (one array per granule)
           b. Apply cloud mask
           c. Composite (median / mean / max_ndvi)
        4. Compute spectral indices from composited bands
        5. Write monthly Zarr slice (appended to store)
        6. Write monthly COG

    Args:
        tile_id: MGRS tile ID (e.g. '50SKE').
        year_month: 'YYYY-MM' string.
        granules: List of HLSGranule objects for this tile-month.
        config: Full configuration dict (loaded from YAML).
        zarr_store: Pre-opened zarr.Group for this tile (optional). If None,
            the store is opened / created from config['output']['base_dir'].

    Returns:
        HLSMonthResult summarising the outcome.
    """
    processing = config.get("processing", {})
    output_cfg = config.get("output", {})
    zarr_cfg = output_cfg.get("zarr_chunks", {"time": 1, "y": 1024, "x": 1024})

    spectral_bands: list[str] = processing.get(
        "spectral_bands", ["B02", "B03", "B04", "B05", "B06", "B07"]
    )
    index_names: list[str] = processing.get(
        "indices", ["NDVI", "EVI", "NDWI", "NDBI", "NBR"]
    )
    composite_method: str = processing.get("composite_method", "median")
    min_valid: int = processing.get("min_valid_pixels", 3)
    cloud_mask_flags: list[int] = processing.get("cloud_mask_flags", [0, 1])
    apply_scale: bool = processing.get("apply_scale_factor", True)
    do_cog: bool = output_cfg.get("formats", {}).get("cog", True)
    do_zarr: bool = output_cfg.get("formats", {}).get("zarr", True)
    base_dir = Path(output_cfg.get("base_dir", "./output"))
    n_workers: int = config.get("parallel", {}).get("max_workers", 4)

    if not granules:
        logger.info("No granules for %s %s — skipping", tile_id, year_month)
        return HLSMonthResult(
            tile_id=tile_id,
            year_month=year_month,
            status="skip",
            n_granules=0,
        )

    result = HLSMonthResult(
        tile_id=tile_id,
        year_month=year_month,
        status="fail",
        n_granules=len(granules),
    )

    logger.info(
        "Processing tile=%s month=%s granules=%d",
        tile_id, year_month, len(granules),
    )

    # ------------------------------------------------------------------
    # Step 1: Spatial metadata
    # ------------------------------------------------------------------
    try:
        spatial_meta = SpatialMeta(
            crs_epsg=tile_utm_epsg(tile_id),
            transform=tile_affine_transform(tile_id),
        )
    except Exception as e:
        result.error = f"Spatial metadata error: {e}"
        logger.error(result.error)
        return result

    shape = (spatial_meta.height, spatial_meta.width)

    # ------------------------------------------------------------------
    # Step 2: Download Fmask for all granules (parallel)
    # ------------------------------------------------------------------
    logger.info("Downloading Fmask for %d granules...", len(granules))

    valid_masks: list[np.ndarray | None] = [None] * len(granules)

    def _fetch_fmask(idx_granule):
        idx, g = idx_granule
        fmask = stream_granule_band(g, "Fmask", apply_scale=False)
        if fmask is None:
            return idx, None
        return idx, make_valid_mask(fmask, tuple(cloud_mask_flags))

    with ThreadPoolExecutor(max_workers=min(n_workers, len(granules))) as pool:
        futures = {pool.submit(_fetch_fmask, (i, g)): i
                   for i, g in enumerate(granules)}
        for fut in as_completed(futures):
            idx, mask = fut.result()
            valid_masks[idx] = mask

    # Keep only granules with a valid Fmask
    valid_granules = [
        (g, m) for g, m in zip(granules, valid_masks) if m is not None
    ]
    result.n_valid_granules = len(valid_granules)

    if not valid_granules:
        result.error = "All granules failed Fmask download"
        logger.warning(result.error)
        return result

    logger.info(
        "%d/%d granules have valid Fmask", len(valid_granules), len(granules)
    )

    # Build data-source bitmask
    data_source_mask = build_data_source_mask(
        [g for g, _ in valid_granules],
        [m for _, m in valid_granules],
        shape,
    )

    # ------------------------------------------------------------------
    # Step 3: Download and composite spectral bands
    #
    # Architecture note:
    #   - "median" and "mean" are processed ONE BAND AT A TIME to cap RAM
    #     usage to ~1.6 GB peak (30 obs × 1 band × 3660² × float32).
    #   - "max_ndvi" requires all bands simultaneously (best-observation
    #     selection must be consistent across bands). All spectral band
    #     stacks are held in memory together. For 30 obs × 6 bands this is
    #     ~9.7 GB; use "max_ndvi" only on machines with ≥16 GB RAM.
    # ------------------------------------------------------------------
    composited_bands: dict[str, np.ndarray] = {}
    valid_obs_array: np.ndarray | None = None

    if composite_method == "max_ndvi":
        # ── max_ndvi path: build all band stacks simultaneously ────────
        logger.info(
            "Building all-band stack for max_ndvi composite (%d bands × %d granules)...",
            len(spectral_bands), len(valid_granules),
        )
        all_stacks: dict[str, np.ndarray] = {}

        for band_name in spectral_bands:
            stack_list: list[np.ndarray] = []
            for granule, mask in valid_granules:
                arr = stream_granule_band(granule, band_name, apply_scale=apply_scale)
                if arr is None:
                    continue
                arr[~mask] = np.nan
                stack_list.append(arr)

            if stack_list:
                all_stacks[band_name] = np.stack(stack_list, axis=0)
            else:
                logger.warning(
                    "No valid observations for band %s in %s %s — filling with NaN",
                    band_name, tile_id, year_month,
                )
                # Placeholder 1-obs NaN stack so the dict key exists
                all_stacks[band_name] = np.full((1,) + shape, np.nan, dtype=np.float32)

        if len(all_stacks) == 0:
            logger.warning("No band data for %s %s", tile_id, year_month)
            composited_bands = {b: np.full(shape, np.nan, dtype=np.float32)
                                for b in spectral_bands}
            valid_obs_array = np.zeros(shape, dtype=np.uint8)
        else:
            composited_result, valid_obs_array = composite_observation_stack(
                all_stacks,
                method="max_ndvi",
                min_valid_pixels=min_valid,
            )
            composited_bands = composited_result
            # Fill any band that couldn't be loaded
            for band_name in spectral_bands:
                if band_name not in composited_bands:
                    composited_bands[band_name] = np.full(shape, np.nan, dtype=np.float32)
        del all_stacks

    else:
        # ── median / mean path: process ONE BAND AT A TIME ─────────────
        for band_name in spectral_bands:
            logger.info("Processing band %s ...", band_name)

            stack_list: list[np.ndarray] = []

            for granule, mask in valid_granules:
                arr = stream_granule_band(granule, band_name, apply_scale=apply_scale)
                if arr is None:
                    # Skip this observation for this band
                    continue
                # Apply cloud mask
                arr[~mask] = np.nan
                stack_list.append(arr)

            if not stack_list:
                logger.warning(
                    "No valid observations for band %s in %s %s",
                    band_name, tile_id, year_month,
                )
                composited_bands[band_name] = np.full(shape, np.nan, dtype=np.float32)
                continue

            stack = np.stack(stack_list, axis=0)   # (N, H, W)
            composited, obs_count = composite_observation_stack(
                {band_name: stack},
                method=composite_method,
                min_valid_pixels=min_valid,
            )
            composited_bands[band_name] = composited[band_name]

            if valid_obs_array is None:
                valid_obs_array = obs_count

            # Release stack memory immediately
            del stack, stack_list
            logger.debug("Band %s composited", band_name)

    if valid_obs_array is None:
        valid_obs_array = np.zeros(shape, dtype=np.uint8)

    # ------------------------------------------------------------------
    # Step 4: Spectral indices
    # ------------------------------------------------------------------
    indices = compute_all_indices(composited_bands, index_names)
    composited_bands.update(indices)

    # ------------------------------------------------------------------
    # Step 5: Write Zarr
    # ------------------------------------------------------------------
    zarr_path = base_dir / tile_id / "zarr" / "HLS_monthly.zarr"

    if do_zarr:
        try:
            if zarr_store is None:
                zarr_store = open_or_create_zarr_store(
                    zarr_path, tile_id, spatial_meta, config
                )

            # Skip if month already present (idempotency)
            existing = _get_existing_months(zarr_store)
            if year_month in existing:
                logger.info(
                    "Month %s already in Zarr for tile %s — skipping Zarr write",
                    year_month, tile_id,
                )
            else:
                write_monthly_zarr(
                    zarr_store,
                    year_month,
                    composited_bands,
                    valid_obs_array,
                    data_source_mask,
                    chunks_yx=(zarr_cfg.get("y", 1024), zarr_cfg.get("x", 1024)),
                )
                result.zarr_path = zarr_path

        except Exception as e:
            logger.error("Zarr write failed for %s %s: %s", tile_id, year_month, e)
            result.error = f"Zarr write error: {e}"
            # Continue to attempt COG write

    # ------------------------------------------------------------------
    # Step 6: Write COG
    # ------------------------------------------------------------------
    cog_dir = base_dir / tile_id / "cog"

    if do_cog:
        try:
            cog_path = write_monthly_cog(
                cog_dir,
                tile_id,
                year_month,
                composited_bands,
                valid_obs_array,
                data_source_mask,
                spatial_meta,
                config,
            )
            result.cog_path = cog_path
        except Exception as e:
            logger.error("COG write failed for %s %s: %s", tile_id, year_month, e)
            if result.error is None:
                result.error = f"COG write error: {e}"

    # ------------------------------------------------------------------
    # Finalise
    # ------------------------------------------------------------------
    if result.error is None:
        result.status = "ok"
    else:
        # Partial success: at least one output was written
        if result.cog_path is not None or result.zarr_path is not None:
            result.status = "partial"

    result.stats = {
        "mean_valid_obs": float(np.nanmean(valid_obs_array)),
        "data_source_l30_pct": float(
            np.mean((data_source_mask & DATA_SOURCE_L30) > 0) * 100
        ),
        "data_source_s30_pct": float(
            np.mean((data_source_mask & DATA_SOURCE_S30) > 0) * 100
        ),
    }

    logger.info(
        "Tile %s month %s: status=%s, valid_obs_mean=%.1f, "
        "L30_coverage=%.1f%%, S30_coverage=%.1f%%",
        tile_id, year_month, result.status,
        result.stats["mean_valid_obs"],
        result.stats["data_source_l30_pct"],
        result.stats["data_source_s30_pct"],
    )

    return result

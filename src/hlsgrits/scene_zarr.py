"""
Scene-level Zarr store module

Creates and manages scene-level Zarr time-series that preserve individual
observations (per-acquisition timestamps) rather than monthly composites.

Zarr schema (see :mod:`hlsgrits.cube_contract` for the authoritative definition,
shared with S1-GRiTS):
    Dimensions: (time, y, x) — ``ZARR_DIM_ORDER``
    time: ``datetime64[ns]``, UTC, one entry per acquisition
    x, y: float64 pixel centres; y descending
    Chunks: (1, 1024, 1024) by default — one scene per time chunk, so a
        windowed read touches only the chunks it overlaps

    Data Variables (float32): reflectance bands and spectral indices,
        ``_FillValue = NaN``
    Data Variables (uint8): Fmask, ``_FillValue = 255`` (HLS's own fill; note
        that 0 is a *valid* Fmask value meaning "clear", so 0 must never be used
        as the fill)

    Per-Time Coordinate Variables (1-D over time):
        sensor: "L30" | "S30"
        cloud_cover (float32): CMR cloud percentage (0-100)
        valid_pixel_pct (float32): clear-pixel percentage after Fmask
        granule_id: full HLS granule ID

    Root Attributes: tile_id, crs, transform (list of 6 floats), width, height,
        grid_id, grid_name, grid_version, resolution, resolution_x/y,
        product_type, data_source, time_varying, array_dims, hls_products,
        bands, processing_level, cube_contract_version

    A scalar ``spatial_ref`` variable carries the CF grid mapping so generic
    readers (GDAL/QGIS/rioxarray) auto-detect the CRS.

Grid handling
    HLS data is written on its **native** grid and is never resampled here —
    that is what keeps the numerical results of the preprocessing pipeline
    intact. The HLS grid is *not* generally identical to the S1-GRiTS grid for
    the same tile: S1 snaps the reprojected tile footprint to the resolution
    lattice (typically 3661x3661) whereas HLS uses the 3660x3660 Sentinel-2 tile
    footprint, and for about a quarter of MGRS tiles the two origins differ by
    10 m in y — a third of a pixel. Cross-source registration is therefore an
    explicit step handled by :mod:`hlsgrits.grid_align`, which detects the
    mismatch instead of hiding it.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import json as _json
import numpy as np
import pandas as pd
import zarr
from numcodecs import VLenUTF8
from rasterio.transform import Affine

from hlsgrits.canonical_catalog import make_grid_id, GRID_ID_VERSION
from hlsgrits.cube_contract import (
    CUBE_CONTRACT_VERSION,
    HLS_PRODUCT_SCENES,
    SOURCE_HLS,
    ZARR_DIM_ORDER,
    GridSpec,
    canonical_band_order,
    format_grid_name,
    nodata_for,
)
from hlsgrits.hls_search import HLSGranule
from hlsgrits.indices import compute_all_indices
from hlsgrits.logger_config import get_logger
from hlsgrits.mgrs_tile_data import tile_affine_transform, tile_utm_epsg, build_hls_native_grid
from hlsgrits.zarr_cf import add_cf_grid_mapping

logger = get_logger(__name__)

# P2: Suppress Zarr V3 string type warnings (known upstream issue)
import warnings
try:
    warnings.filterwarnings(
        'ignore',
        category=zarr.errors.UnstableSpecificationWarning,
        message='.*FixedLengthUTF32.*'
    )
    logger.debug("Suppressed Zarr V3 FixedLengthUTF32 string type warnings")
except AttributeError:
    # zarr.errors.UnstableSpecificationWarning may not exist in older versions
    pass

# HLS tile dimensions
HLS_TILE_PIXELS: int = 3660
DEFAULT_CHUNKS = (1, 1024, 1024)  # (time, y, x)


# ---------------------------------------------------------------------------
# Data resampling helpers
# ---------------------------------------------------------------------------

def _store_band_native(
    src_data: np.ndarray,
    dst_height: int,
    dst_width: int,
    tile_id: str,
    logger,
) -> np.ndarray:
    """
    Return band data unchanged, on its native HLS grid.

    HLS bands are stored exactly as the preprocessing pipeline produced them: no
    resampling, no reprojection, no interpolation. Preserving the values bit-for-
    bit is a requirement, and it is also the only honest option — the HLS grid
    and the S1-GRiTS grid for the same tile are *not* generally identical (see
    the module docstring and :mod:`hlsgrits.grid_align`), so any resampling here
    would silently bake a registration decision into the archive.

    Cross-source registration happens at read time instead, as an explicit
    integer-pixel crop with a declared policy.

    Args:
        src_data: The band array on the HLS native grid.
        dst_height: Store height, used only to verify the write will fit.
        dst_width: Store width, used only to verify the write will fit.
        tile_id: MGRS tile ID, for diagnostics.
        logger: Logger instance.

    Returns:
        ``src_data`` unchanged.

    Raises:
        ValueError: When the array does not match the store's grid. Silently
            writing a mis-shaped band would corrupt the cube, so this is fatal
            rather than a warning.
    """
    if src_data.shape != (dst_height, dst_width):
        raise ValueError(
            f"band shape {src_data.shape} does not match the Zarr grid "
            f"({dst_height}, {dst_width}) for tile {tile_id}. The store's grid is "
            f"locked at creation; a mismatch means this granule was produced on a "
            f"different grid. Nothing is resampled here — resolve the grid "
            f"difference upstream or write to a separate store."
        )
    return src_data


# Backwards-compatible alias: the old name claimed a resampling that never
# happened. Kept so external callers do not break.
_resample_hls_to_s1_grid = _store_band_native


def _validate_grid_alignment(
    zarr_store: zarr.Group,
    tile_id: str,
    logger,
) -> None:
    """
    Check the written grid against the authoritative HLS tile grid, and report
    how it relates to the grid S1-GRiTS would build for the same tile.

    Two independent checks, both metadata-only:

    1. **Self-consistency.** The store's coordinates must match the authoritative
       HLS grid derived from the bundled tile footprints
       (:func:`~hlsgrits.mgrs_tile_data.hls_grid_spec`). A mismatch here means
       the granule's georeferencing disagrees with the tile definition and is
       logged as an error — it would make the catalog's ``grid_id`` wrong.
    2. **Cross-source relationship.** The store's grid is compared against the
       predicted S1-GRiTS grid. The two are expected to *differ in extent*, so a
       difference is not an error; what matters is whether they are on a common
       pixel lattice, i.e. whether an exact integer-pixel crop can register them.
       This is reported so the mismatch is visible at write time rather than
       discovered by a failed multimodal query later.

    No tolerance fudging: a sub-pixel offset is reported as exactly that, not
    waved through by a half-pixel threshold.
    """
    try:
        from hlsgrits.grid_align import compare_grids
        from hlsgrits.mgrs_tile_data import hls_grid_spec, s1_reference_grid_spec
    except ImportError as e:  # pragma: no cover - optional dependency path
        logger.warning("Cannot validate grid alignment: %s", e)
        return

    try:
        written = GridSpec.from_zarr_attrs(dict(zarr_store.attrs), tile_id=tile_id)
    except Exception as e:
        logger.warning("Cannot read grid from Zarr attrs for %s: %s", tile_id, e)
        return

    # ---- 1. self-consistency against the authoritative HLS tile grid ----
    try:
        reference = hls_grid_spec(tile_id, target_res=written.res_x)
    except Exception as e:
        logger.info(
            "No authoritative HLS grid available for %s (%s); skipping the "
            "self-consistency check.", tile_id, e,
        )
    else:
        cmp_self = compare_grids(reference, written)
        if cmp_self.same_grid:
            logger.info(
                "Grid check %s: store matches the authoritative HLS tile grid "
                "(%dx%d, origin=(%.1f, %.1f), grid_id=%s)",
                tile_id, written.width, written.height,
                written.origin_x, written.origin_y, written.grid_id(tile_id),
            )
        else:
            logger.error(
                "Grid check %s FAILED: the store's grid differs from the "
                "authoritative HLS tile grid.\n%s",
                tile_id, cmp_self.report(),
            )

    # ---- 2. relationship to the S1-GRiTS grid ----
    try:
        s1_grid = s1_reference_grid_spec(tile_id, target_res=written.res_x)
    except Exception as e:
        logger.debug("No S1 reference grid for %s: %s", tile_id, e)
        return

    cmp_s1 = compare_grids(s1_grid, written)
    if cmp_s1.same_grid:
        logger.info("Grid check %s: identical to the S1-GRiTS grid.", tile_id)
    elif cmp_s1.lattice_compatible:
        logger.info(
            "Grid check %s: extent differs from S1-GRiTS (%dx%d vs %dx%d) but "
            "the grids share a pixel lattice (offset %+d col, %+d row) — "
            "cross-source stacking is an exact integer crop.",
            tile_id, s1_grid.width, s1_grid.height, written.width, written.height,
            int(cmp_s1.col_offset), int(cmp_s1.row_offset),
        )
    else:
        logger.warning(
            "Grid check %s: the HLS and S1-GRiTS grids are NOT on a common "
            "pixel lattice (residual x=%+.1f m, y=%+.1f m at %.0f m). Multimodal "
            "queries for this tile need align_policy='snap' and will carry that "
            "residual registration error.",
            tile_id, cmp_s1.subpixel_x_m, cmp_s1.subpixel_y_m, written.res_x,
        )


# ---------------------------------------------------------------------------
# Scene Zarr store creation and management
# ---------------------------------------------------------------------------

def open_or_create_scenes_zarr(
    zarr_path: Path,
    tile_id: str,
    config: dict,
    spatial_meta = None,
    band_names: list[str] = None,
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
        spatial_meta: Spatial metadata from HLS granule (REQUIRED).
                      Coordinates are derived from this to ensure consistency with COG outputs.
        band_names: List of band names that will be stored in this Zarr.
                    If None, defaults to native HLS band names.
                    For 8-band workflow, pass logical names like
                    ["Coastal", "Blue", "Green", "Red", "NIR", "SWIR1", "SWIR2", "Cirrus", "Fmask"].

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
        # Use explicit spatial_meta from HLS granule (REQUIRED)
        if spatial_meta is None:
            raise ValueError(
                "Zarr initialization requires spatial_meta from HLS granule. "
                "spatial_meta must be provided to ensure coordinate consistency with COG outputs."
            )

        transform = spatial_meta.transform
        crs_epsg = spatial_meta.crs_epsg
        width = spatial_meta.width
        height = spatial_meta.height

        # Generate pixel center coordinates from transform
        xs = (transform.c + (np.arange(width) + 0.5) * transform.a).astype("float64")
        ys = (transform.f + (np.arange(height) + 0.5) * transform.e).astype("float64")
        crs_str = f"EPSG:{crs_epsg}"

        logger.info(
            "Using spatial_meta from HLS granule for Zarr: %dx%d, CRS=%s, "
            "origin=(%.2f, %.2f)",
            width, height, crs_str, transform.c, transform.f
        )

        logger.info(
            "Using HLS native grid for %s: %dx%d pixels, CRS=%s",
            tile_id, width, height, crs_str
        )

        # Record the CRS immediately: the root-attribute block below reads it
        # back from the store, and on a fresh store it would otherwise be absent
        # and have to be re-derived from a tile lookup that can disagree with the
        # granule's own georeferencing.
        store.attrs["crs"] = crs_str

        # HLS data is preserved in native 3660×3660 grid
        # All HLS tiles are standardized to this dimension

        store.create_array(
            "x",
            data=xs.astype(np.float64),
            chunks=(width,),  # Fixed: 3660
            dimension_names=["x"],
        )
        store["x"].attrs["_ARRAY_DIMENSIONS"] = ["x"]
        store["x"].attrs["units"] = "m"
        store["x"].attrs["long_name"] = "UTM easting (pixel centre)"

        store.create_array(
            "y",
            data=ys.astype(np.float64),
            chunks=(height,),  # Fixed: 3660
            dimension_names=["y"],
        )
        store["y"].attrs["_ARRAY_DIMENSIONS"] = ["y"]
        store["y"].attrs["units"] = "m"
        store["y"].attrs["long_name"] = "UTM northing (pixel centre)"

    # Initialize time dimension (empty, will append).
    #
    # dtype is datetime64[ns] per the interop contract, matching S1-GRiTS. The
    # previous int64-nanoseconds encoding was read back by xarray as a plain
    # integer axis, which made label-based `.sel(time=slice(...))` — the way both
    # the resolver and any downstream user slices time — impossible without a
    # manual decode step. Stores already written with int64 keep working: the
    # resolver decodes them on open, and this branch only runs for a fresh store.
    if "time" not in store:
        store.create_array(
            "time",
            shape=(0,),
            dtype="datetime64[ns]",
            chunks=(1,),
            dimension_names=["time"],
        )
        store["time"].attrs["_ARRAY_DIMENSIONS"] = ["time"]
        store["time"].attrs["calendar"] = "proleptic_gregorian"
        store["time"].attrs["long_name"] = "Acquisition timestamp (UTC)"
        store["time"].attrs["standard_name"] = "time"
        store["time"].attrs["axis"] = "T"

    # Initialize per-time coordinate variables (one value per time step)
    # Use shape instead of data to avoid zarr v3 data+dtype conflict
    for coord_name, coord_dtype, coord_fill in [
        ("sensor", "<U10", ""),  # Fixed-length Unicode string (max 10 chars)
        ("cloud_cover", "float32", np.nan),
        ("valid_pixel_pct", "float32", np.nan),
        ("granule_id", "<U50", ""),  # Fixed-length Unicode string (max 50 chars)
    ]:
        if coord_name not in store:
            store.create_array(
                coord_name,
                shape=(0,),
                dtype=coord_dtype,
                chunks=(1,),
                fill_value=coord_fill,
                dimension_names=["time"],
            )
            store[coord_name].attrs["_ARRAY_DIMENSIONS"] = ["time"]

    # Root attributes: spatial metadata + processing config
    from hlsgrits.__version__ import __version__

    # Read grid info from the actual stored x/y coordinates in the Zarr store.
    # This ensures root_attrs always match the actual coordinate data,
    # whether coordinates came from COG or LUT.
    _stored_x = store["x"][:]
    _stored_y = store["y"][:]
    width = len(_stored_x)
    height = len(_stored_y)
    # Derive pixel size from stored coordinates (positive x step, negative y step)
    res_x = float(_stored_x[1] - _stored_x[0]) if width > 1 else 30.0
    res_y = float(_stored_y[1] - _stored_y[0]) if height > 1 else -30.0
    # Reconstruct upper-left corner (pixel center - 0.5 pixel = upper-left edge)
    ul_x = float(_stored_x[0]) - 0.5 * res_x
    ul_y = float(_stored_y[0]) - 0.5 * res_y
    # Build Affine transform: (res_x, 0, ul_x, 0, res_y, ul_y)
    from rasterio.transform import from_origin as _from_origin
    transform = _from_origin(ul_x, ul_y, abs(res_x), abs(res_y))
    # Read CRS from store attrs if available, else derive from tile_id via LUT
    crs_str = store.attrs.get("crs", None)
    if crs_str is None:
        _, _, _, _, _, crs_str = build_hls_native_grid(tile_id, target_res=30.0)

    # Grid identity is derived from the coordinates actually on disk, and from
    # the *observed* resolution rather than a hardcoded 30 m, so the recorded
    # grid_id can never disagree with the stored grid.
    _transform6 = [float(v) for v in transform[:6]]
    grid_id = make_grid_id(
        tile_id=tile_id,
        crs=crs_str,
        transform=_transform6,
        width=width,
        height=height,
        resolution=[abs(res_x), abs(res_y)],
        version=GRID_ID_VERSION,
    )

    _declared_bands = canonical_band_order(
        band_names if band_names
        else ["B02", "B03", "B04", "B05", "B06", "B07", "Fmask"]
    )

    root_attrs = {
        "title": "HLS Scene-Level Time Series",
        # Contract values, so a merged catalog / shared resolver can tell the
        # sources apart without heuristics.
        "product_type": HLS_PRODUCT_SCENES,
        "data_source": SOURCE_HLS,
        "tile_id": tile_id,
        "crs": crs_str,
        # A list of 6 floats, matching S1-GRiTS. It used to be a JSON *string*,
        # which every reader then had to special-case.
        "transform": _transform6,
        "width": width,
        "height": height,
        "grid_id": grid_id,
        # Contract grid name: it describes the grid, not the sensor, so two
        # sources on one grid produce one name.
        "grid_name": format_grid_name(tile_id, _transform6, crs_str),
        "grid_version": GRID_ID_VERSION,
        "resolution": [abs(res_x), abs(res_y)],
        "resolution_m": abs(res_x),
        "resolution_x": abs(res_x),
        "resolution_y": abs(res_y),
        "time_varying": True,
        "array_dims": list(ZARR_DIM_ORDER),
        "hls_products": ["HLSL30", "HLSS30"],
        "bands": _json.dumps(_declared_bands),
        "processing_level": "L2",
        "hlsgrits_version": __version__,
        "cube_contract_version": CUBE_CONTRACT_VERSION,
        "created": store.attrs.get("created") or datetime.now(timezone.utc).isoformat(),
        "last_updated": datetime.now(timezone.utc).isoformat(),
    }

    for key, val in root_attrs.items():
        store.attrs[key] = val

    # Add dimension_names metadata for xarray compatibility (xarray v2024+)
    # This maps each variable name to its list of dimension names
    dimension_names = {
        # Coordinate variables
        "x": ["x"],
        "y": ["y"],
        "time": ["time"],
        # Per-time coordinate variables
        "sensor": ["time"],
        "cloud_cover": ["time"],
        "valid_pixel_pct": ["time"],
        "granule_id": ["time"],
    }

    # Band dimension_names will be populated dynamically as bands are appended
    # No need to pre-declare band variables here

    # Serialize and store as JSON
    store.attrs["dimension_names"] = _json.dumps(dimension_names)

    logger.debug(
        "Added dimension_names metadata with %d variables for xarray compatibility",
        len(dimension_names)
    )

    # CF grid mapping, so generic readers (GDAL / QGIS / rioxarray) discover the
    # CRS from a standard scalar `spatial_ref` variable instead of needing our
    # private root `crs` attribute. Identical to what S1-GRiTS writes, and
    # idempotent — re-applied whenever new band arrays appear.
    add_cf_grid_mapping(store, str(crs_str))

    # Grid check: verify the store against the authoritative HLS tile grid and
    # report how it relates to the S1-GRiTS grid. Metadata only, no pixel reads.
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
                   Band names can be logical (e.g., "Coastal", "Blue") or native (e.g., "B02", "B03").
                   The function dynamically creates Zarr arrays for whatever bands are provided.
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
    # In zarr v3, check array dimensions directly instead of relying on metadata
    for var_name in list(zarr_store.array_keys()):
        # Skip coordinate arrays (1-D arrays)
        if var_name in ("x", "y", "time", "sensor", "cloud_cover", "valid_pixel_pct", "granule_id"):
            continue

        var = zarr_store[var_name]
        # Band arrays are 3-D (time, y, x)
        if var.ndim == 3:
            # Get current shape and resize to add one time step
            current_shape = var.shape
            var.resize((t_idx + 1, dst_height, dst_width))

    # Extend time and coordinate variables
    zarr_store["time"].resize((t_idx + 1,))
    zarr_store["sensor"].resize((t_idx + 1,))
    zarr_store["cloud_cover"].resize((t_idx + 1,))
    zarr_store["valid_pixel_pct"].resize((t_idx + 1,))
    zarr_store["granule_id"].resize((t_idx + 1,))

    # Write time and coordinate values. `acq_time` is int64 nanoseconds; cast it
    # to the array's own dtype so both the contract's datetime64[ns] axis and a
    # legacy int64 axis are written correctly.
    zarr_store["time"][t_idx] = np.asarray(acq_time).astype(zarr_store["time"].dtype)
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

    _created_band = False
    for band_name, data in band_data.items():
        if band_name not in zarr_store:
            dtype = data.dtype
            # NoData comes from the contract, not from an ad-hoc rule. The old
            # `0 for non-float` default was wrong for Fmask, where 0 means
            # "clear": a never-written block would have read back as valid clear
            # land. Contract fill for uint8 QA is 255, HLS's own fill value.
            _fill = nodata_for(dtype, band_name)
            zarr_store.create_array(
                band_name,
                shape=(t_idx + 1, dst_height, dst_width),
                dtype=dtype,
                chunks=chunks,
                fill_value=_fill,
                dimension_names=list(ZARR_DIM_ORDER),
            )
            zarr_store[band_name].attrs["_ARRAY_DIMENSIONS"] = list(ZARR_DIM_ORDER)
            # Declare NoData explicitly so a reader never has to infer it.
            #
            # The array's own zarr `fill_value` is the machine-readable truth,
            # exactly as in S1-GRiTS; `nodata` mirrors it in a human- and
            # GDAL-friendly attribute. `_FillValue` is deliberately NOT written:
            # xarray would then apply CF mask-and-scale on open, silently
            # promoting the uint8 Fmask to float32 with 255 -> NaN, which
            # destroys the ability to do bitwise QA work on the band. Callers get
            # the NoData value from `cube_contract.nodata_for()` or the `nodata`
            # attribute instead, and dtypes round-trip unchanged.
            zarr_store[band_name].attrs["nodata"] = (
                float(_fill) if isinstance(_fill, float) else int(_fill)
            )
            zarr_store[band_name].attrs["long_name"] = str(band_name)
            _created_band = True

            # Update dimension_names in root attrs to include this band
            dimension_names = _json.loads(zarr_store.attrs.get("dimension_names", "{}"))
            if band_name not in dimension_names:
                dimension_names[band_name] = list(ZARR_DIM_ORDER)
                zarr_store.attrs["dimension_names"] = _json.dumps(dimension_names)

        # Stored on the native HLS grid, values untouched (never resampled).
        native_data = _store_band_native(
            data, dst_height, dst_width, granule.tile_id, logger
        )
        zarr_store[band_name][t_idx, :, :] = native_data

    if _created_band:
        # Keep the CF grid mapping in sync: newly created band arrays need their
        # `grid_mapping` attribute, and the store's declared band list must match
        # what is actually present.
        _crs = zarr_store.attrs.get("crs")
        if _crs:
            add_cf_grid_mapping(zarr_store, str(_crs))
        from hlsgrits.cube_contract import band_data_vars as _bdv
        zarr_store.attrs["bands"] = _json.dumps(canonical_band_order(_bdv(zarr_store)))
    zarr_store.attrs["last_updated"] = datetime.now(timezone.utc).isoformat()

    logger.debug(
        "Appended scene to Zarr: t_idx=%d granule=%s sensor=%s cloud_cover=%.1f%% valid_pct=%.1f%%",
        t_idx, granule.granule_id, zarr_store["sensor"][t_idx],
        zarr_store["cloud_cover"][t_idx], zarr_store["valid_pixel_pct"][t_idx],
    )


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

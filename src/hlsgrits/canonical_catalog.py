"""
Canonical catalog schema for HLS-GRiTS-core.

Defines the 34-column normalized parquet schema used for all catalog records
(both scene-level and monthly composites). Adapted from the S1-GRiTS-core
canonical_catalog_schema.py pattern.

ALL workflows must normalize their catalog records through
``normalize_catalog_record()`` before writing to catalog.parquet.
This ensures every per-tile and global catalog has identical columns.

Usage:
    from hlsgrits.canonical_catalog import (
        HLS_CATALOG_COLUMNS, SCHEMA_VERSION,
        normalize_catalog_record, make_grid_id, filter_complete_records,
        upsert_catalog, load_tile_catalog, merge_tile_catalogs,
    )
"""

from __future__ import annotations

import hashlib as _hashlib
import json as _json
from pathlib import Path
from typing import Any

import pandas as pd

from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Schema version — bump when columns are added, removed, or renamed
# ---------------------------------------------------------------------------
SCHEMA_VERSION = 1
GRID_ID_VERSION = 1
_GRID_ROUND_PRECISION = 9

# ---------------------------------------------------------------------------
# Canonical column list (order is the write-order in parquet)
# ---------------------------------------------------------------------------
HLS_CATALOG_COLUMNS: list[str] = [
    # ---- Identity (5) ----
    "item_id",              # "{TILE}_HLS_{scenes|monthly}_{datetime_token}"
    "collection_id",        # "hls-grits-scenes" | "hls-grits-monthly"
    "product_type",         # "scenes" | "monthly"
    "product_label",        # "scenes_L30_20240604T153211" | "monthly_2024-06"
    "schema_version",       # int (always SCHEMA_VERSION)

    # ---- Spatial (11) ----
    "tile_id",              # MGRS tile (e.g. "50SKE")
    "sensor",               # "L30" | "S30" | "FUSED"
    "crs",                  # "EPSG:xxxxx"
    "transform",            # JSON list[float] x 6: affine geotransform
    "width",                # int: 3660
    "height",               # int: 3660
    "grid_id",              # SHA256[:12] (cross-product stacking key)
    "grid_name",            # "{TILE}_native_30m"
    "grid_version",         # int: hash algorithm version
    "resolution_x",         # float: 30.0
    "resolution_y",         # float: 30.0

    # ---- Temporal (4) ----
    "datetime",             # acquisition time (scenes) or month-01 (monthly)
    "start_datetime",       # same as datetime (scenes) or month-01 (monthly)
    "end_datetime",         # same as datetime (scenes) or month-end (monthly)
    "month",                # "YYYY-MM"

    # ---- Observation (5) ----
    "granule_id",           # full HLS granule ID (scenes) | null (monthly)
    "cloud_cover",          # float: CMR cloud % (scenes) | null (monthly)
    "valid_pixel_pct",      # float: post-Fmask clear % | null
    "n_scenes",             # null (scenes) | int count (monthly)
    "composite_method",     # null (scenes) | "median"/"mean"/"max_ndvi"

    # ---- Assets (4) ----
    "zarr_path",            # relative path to Zarr store from tile_dir
    "cog_path",             # relative path to COG file, or null
    "preview_path",         # relative path to preview PNG, or null
    "item_path",            # relative path to STAC item JSON, or null

    # ---- Processing (3) ----
    "bands",                # JSON array '["B02","B03",...]'
    "processing_level",     # "L2" (HLS is always L2 surface reflectance)
    "fmask_config",         # JSON: {"mode":"bitfield","reject_bits":[1,2,3]}

    # ---- Status (2) ----
    "status",               # "complete" | "partial" | "failed" | "deprecated"
    "file_size_mb",         # float: total asset size on disk
]


# ---------------------------------------------------------------------------
# Public API: Normalization and utilities
# ---------------------------------------------------------------------------


def normalize_catalog_record(record: dict[str, Any], status: str = "complete") -> dict[str, Any]:
    """
    Normalize any catalog record dict to the canonical schema.

    Missing keys are filled with ``None``. ``schema_version`` and ``status``
    are always overwritten with canonical defaults.

    Grid_id is auto-computed from spatial parameters if available.

    Args:
        record: Raw catalog record from any workflow.
        status: One of: "complete" (default), "partial", "failed", "deprecated".

    Returns:
        dict with exactly the keys in ``HLS_CATALOG_COLUMNS``.
    """
    out: dict[str, Any] = {}
    for col in HLS_CATALOG_COLUMNS:
        out[col] = record.get(col, None)
    out["schema_version"] = SCHEMA_VERSION
    out["status"] = status

    # Auto-compute grid_id from spatial params if available
    _tid = out["tile_id"] or record.get("mgrs_tile_id")
    _crs = out["crs"]
    _tfm = out["transform"]
    _w = out["width"]
    _h = out["height"]
    if _tid and _crs and _tfm and _w and _h:
        _rx = abs(float(_tfm[0]))
        _ry = abs(float(_tfm[4])) if len(_tfm) >= 5 else _rx
        _computed = make_grid_id(
            str(_tid), str(_crs), list(_tfm), int(_w), int(_h),
            resolution=[_rx, _ry], version=GRID_ID_VERSION,
        )
        out["grid_id"] = _computed
        out["grid_version"] = GRID_ID_VERSION
        out["resolution_x"] = round(_rx, _GRID_ROUND_PRECISION)
        out["resolution_y"] = round(_ry, _GRID_ROUND_PRECISION)
        out["grid_name"] = record.get("grid_name") or _format_grid_name(
            str(_tid), list(_tfm), str(_crs)
        )

    # Ensure bands is always a JSON string
    if out["bands"] is not None and not isinstance(out["bands"], str):
        out["bands"] = _json.dumps(out["bands"])

    # Ensure fmask_config is always a JSON string
    _fmc = out.get("fmask_config")
    if _fmc is not None and not isinstance(_fmc, str):
        out["fmask_config"] = _json.dumps(_fmc, sort_keys=True, ensure_ascii=False)

    return out


def filter_complete_records(
    catalog: str | Path | pd.DataFrame,
    schema_version: int = SCHEMA_VERSION,
    require_grid: bool = False,
) -> pd.DataFrame:
    """
    Return only records that are complete and schema-compatible.

    Filters for ``status == 'complete'`` and ``schema_version == schema_version``.
    When ``require_grid=True``, additionally excludes records with null ``grid_id``.

    Args:
        catalog: Path to catalog.parquet, or a pandas DataFrame.
        schema_version: Expected schema version (default: SCHEMA_VERSION).
        require_grid: If True, exclude records with null grid_id.

    Returns:
        Filtered DataFrame.
    """
    if isinstance(catalog, (str, Path)):
        df = pd.read_parquet(catalog)
    else:
        df = catalog

    df = df[(df["status"] == "complete") & (df["schema_version"] == schema_version)]

    if require_grid:
        df = df[df["grid_id"].notna()]

    return df


def _guess_unit(crs_str: str) -> str:
    """Guess unit of measurement for a CRS: 'm' for projected, 'deg' for geographic."""
    try:
        import pyproj
        _obj = pyproj.CRS.from_user_input(crs_str)
        return "deg" if _obj.is_geographic else "m"
    except Exception:
        return "m"


def _format_grid_name(tile_id: str, transform: list[float], crs_str: str) -> str:
    """Build human-readable grid name (e.g. '50SKE_native_30m')."""
    unit = _guess_unit(crs_str)
    rx = abs(float(transform[0]))
    ry = abs(float(transform[4])) if len(transform) >= 5 else rx
    if abs(rx - ry) < 1e-9:
        suffix = f"{rx:g}{unit}"
    else:
        suffix = f"{rx:g}x{ry:g}{unit}"
    return f"{tile_id}_native_{suffix}"


def make_grid_id(
    tile_id: str,
    crs: str,
    transform: list[float],
    width: int,
    height: int,
    resolution: float | list[float] | None = None,
    version: int = 1,
) -> str:
    """
    Generate stable, deterministic grid identity from spatial parameters.

    Hash describes the SPATIAL grid only — not the product type.
    Same grid (tile, CRS, transform, width, height) = same grid_id,
    regardless of whether the data is scenes or monthly.

    Args:
        tile_id: MGRS tile (e.g. "50SKE")
        crs: Any pyproj-recognised CRS string
        transform: Affine geotransform [a, b, c, d, e, f]
        width, height: Grid dimensions in pixels
        resolution: Optional explicit resolution(s). If None, derived from transform[0].
        version: Hash algorithm version

    Returns:
        12-character hex string
    """
    from pyproj import CRS as _CRS

    _crs_obj = _CRS.from_user_input(crs)
    _auth = _crs_obj.to_authority()
    if _auth:
        _crs_norm = f"{_auth[0]}:{_auth[1]}"
    else:
        _crs_norm = "".join(_crs_obj.to_wkt().split()).upper()

    _t_norm = [round(float(v), _GRID_ROUND_PRECISION) for v in transform]

    _payload: dict = {
        "v": version,
        "tile": str(tile_id).upper(),
        "crs": _crs_norm,
        "transform": [float(v) for v in _t_norm],
        "w": int(width),
        "h": int(height),
    }

    if resolution is not None:
        if isinstance(resolution, (list, tuple)):
            _payload["res"] = [round(float(r), _GRID_ROUND_PRECISION) for r in resolution]
        else:
            _payload["res"] = round(float(resolution), _GRID_ROUND_PRECISION)

    _text = _json.dumps(_payload, sort_keys=True, separators=(",", ":"))
    return _hashlib.sha256(_text.encode("utf-8")).hexdigest()[:12]


# ---------------------------------------------------------------------------
# Catalog I/O helpers
# ---------------------------------------------------------------------------


def load_tile_catalog(base_dir: Path, tile_id: str) -> pd.DataFrame:
    """
    Load per-tile catalog.parquet, or return empty DataFrame with correct schema.

    Args:
        base_dir: Output root directory.
        tile_id: MGRS tile ID.

    Returns:
        DataFrame with HLS_CATALOG_COLUMNS schema.
    """
    catalog_path = base_dir / tile_id / "catalog.parquet"
    if catalog_path.exists():
        return pd.read_parquet(catalog_path)

    # Return empty DataFrame with correct schema
    return pd.DataFrame(columns=HLS_CATALOG_COLUMNS).astype({
        "item_id": "str",
        "collection_id": "str",
        "product_type": "str",
        "product_label": "str",
        "schema_version": "int32",
        "tile_id": "str",
        "sensor": "str",
        "crs": "str",
        "transform": "object",
        "width": "int32",
        "height": "int32",
        "grid_id": "str",
        "grid_name": "str",
        "grid_version": "int32",
        "resolution_x": "float32",
        "resolution_y": "float32",
        "datetime": "datetime64[ns]",
        "start_datetime": "datetime64[ns]",
        "end_datetime": "datetime64[ns]",
        "month": "str",
        "granule_id": "str",
        "cloud_cover": "float32",
        "valid_pixel_pct": "float32",
        "n_scenes": "Int32",
        "composite_method": "str",
        "zarr_path": "str",
        "cog_path": "str",
        "preview_path": "str",
        "item_path": "str",
        "bands": "str",
        "processing_level": "str",
        "fmask_config": "str",
        "status": "str",
        "file_size_mb": "float32",
    })


def upsert_catalog(
    base_dir: Path,
    tile_id: str,
    record: dict[str, Any],
) -> None:
    """
    Insert or update a single record in the per-tile catalog.parquet.

    Uses (product_type, granule_id) for scenes or (product_type, month) for monthly
    as the deduplication key. On duplicate, replaces the entire row.

    Args:
        base_dir: Output root directory.
        tile_id: MGRS tile ID.
        record: Normalized catalog record (from normalize_catalog_record).
    """
    df = load_tile_catalog(base_dir, tile_id)

    # Normalize the new record
    record = normalize_catalog_record(record)

    # Deduplication key depends on product_type
    product_type = record.get("product_type")
    if product_type == "scenes":
        key_cols = ["product_type", "granule_id"]
    else:
        key_cols = ["product_type", "month"]

    # Remove existing row if it exists
    key_vals = tuple(record.get(col) for col in key_cols)
    for col, val in zip(key_cols, key_vals):
        if df[col].dtype == "object":
            df = df[df[col] != val]
        else:
            df = df[df[col] != val]

    # Append new row
    new_row = pd.DataFrame([record])
    for col in df.columns:
        if col not in new_row.columns:
            new_row[col] = None
    df = pd.concat([df, new_row], ignore_index=True)

    # Sort by (tile_id, datetime)
    if "datetime" in df.columns:
        df = df.sort_values("datetime", na_position="last").reset_index(drop=True)

    # Write back
    catalog_path = base_dir / tile_id / "catalog.parquet"
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(str(catalog_path), index=False)

    logger.debug(
        "Catalog updated: tile=%s granule=%s status=%s",
        tile_id, record.get("granule_id", record.get("month")), record.get("status"),
    )


def merge_tile_catalogs(output_root: Path) -> None:
    """
    Merge all per-tile catalog.parquet files into a global catalog.parquet at output_root.

    Walks output_root looking for {tile}/catalog.parquet files, concatenates them,
    deduplicates, sorts, and writes global catalog.

    Args:
        output_root: Output root directory.
    """
    output_root = Path(output_root)
    all_dfs = []

    for tile_dir in output_root.iterdir():
        if not tile_dir.is_dir():
            continue
        tile_catalog = tile_dir / "catalog.parquet"
        if tile_catalog.exists():
            try:
                df = pd.read_parquet(tile_catalog)
                all_dfs.append(df)
            except Exception as e:
                logger.warning("Failed to read %s: %s", tile_catalog, e)

    if not all_dfs:
        logger.warning("No tile catalogs found in %s", output_root)
        return

    # Concatenate
    global_df = pd.concat(all_dfs, ignore_index=True)

    # Deduplicate on (tile_id, product_type, granule_id or month) — keep last
    scene_dups = global_df[global_df["product_type"] == "scenes"].drop_duplicates(
        subset=["tile_id", "product_type", "granule_id"], keep="last"
    )
    monthly_dups = global_df[global_df["product_type"] == "monthly"].drop_duplicates(
        subset=["tile_id", "product_type", "month"], keep="last"
    )
    global_df = pd.concat([scene_dups, monthly_dups], ignore_index=True)

    # Sort
    if "datetime" in global_df.columns:
        global_df = global_df.sort_values("datetime", na_position="last").reset_index(drop=True)

    # Write
    global_catalog_path = output_root / "catalog.parquet"
    global_df.to_parquet(str(global_catalog_path), index=False)

    logger.info(
        "Global catalog merged: %s (%d records)",
        global_catalog_path, len(global_df),
    )


def is_scene_complete(
    base_dir: Path,
    granule_id: str,
    tile_id: str,
    required_bands: list[str],
) -> bool:
    """
    Check if a scene is fully downloaded and recorded in the catalog.

    A scene is considered complete if:
    1. Its catalog record exists for the granule
    2. The status is "complete"
    3. All required bands are present in the bands_downloaded field

    Args:
        base_dir: Output root directory.
        granule_id: Full HLS granule ID.
        tile_id: MGRS tile ID.
        required_bands: List of band names that must be present.

    Returns:
        True if scene is fully downloaded; False otherwise.
    """
    df = load_tile_catalog(base_dir, tile_id)
    rows = df[(df["product_type"] == "scenes") & (df["granule_id"] == granule_id)]
    if rows.empty:
        return False

    row = rows.iloc[0]
    if row.get("status") != "complete":
        return False

    # Parse bands from the bands column (JSON array)
    bands_str = row.get("bands")
    if bands_str is None:
        return False

    try:
        import json
        bands_on_disk = set(json.loads(bands_str)) if isinstance(bands_str, str) else set(bands_str)
    except Exception:
        return False

    return all(b in bands_on_disk for b in required_bands)


# CONTINUE_MARKER_2

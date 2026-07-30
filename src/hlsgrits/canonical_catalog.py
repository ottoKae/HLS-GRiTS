"""
Canonical catalog schema for HLS-GRiTS-core.

Every catalog record — scene-level or monthly composite — is normalised through
:func:`normalize_catalog_record` before it reaches a parquet file, so per-tile
and global catalogs always have identical columns.

The schema is **not** HLS-private: the leading columns are exactly S1-GRiTS's
``CANONICAL_CATALOG_COLUMNS`` at the same ``schema_version``, defined once in
:mod:`hlsgrits.cube_contract`, with HLS-specific fields appended. Consequences:

* an HLS ``catalog.parquet`` can be concatenated with an S1 one without column
  surgery, and
* S1-GRiTS's own ``CubeResolver`` and ``ml_loader`` read HLS records unchanged,
  because ``filter_complete_records(schema_version=6, require_grid=True)``
  accepts them.

Asset paths follow the contract's two-level convention: **per-tile catalogs
store paths relative to their tile directory; the global catalog stores paths
relative to the dataset root.** :func:`merge_tile_catalogs` performs the
rebasing, so nothing is ever absolute and a dataset root can be relocated.

Usage:
    from hlsgrits.canonical_catalog import (
        HLS_CATALOG_COLUMNS, SCHEMA_VERSION,
        normalize_catalog_record, make_grid_id, filter_complete_records,
        upsert_catalog, load_tile_catalog, merge_tile_catalogs,
    )
"""

from __future__ import annotations

import json as _json
from datetime import datetime as _datetime, timezone as _timezone
from pathlib import Path
from typing import Any

import pandas as pd

from hlsgrits.cube_contract import (
    CATALOG_PATH_COLUMNS,
    CATALOG_STATUSES,
    CONTRACT_CATALOG_COLUMNS,
    CONTRACT_SCHEMA_VERSION,
    CUBE_CONTRACT_VERSION,
    GRID_ID_VERSION,
    GRID_ROUND_PRECISION as _GRID_ROUND_PRECISION,
    HLS_CATALOG_COLUMNS,
    HLS_COLLECTIONS,
    HLS_EXTENSION_COLUMNS,
    HLS_PRODUCT_MONTHLY,
    HLS_PRODUCT_SCENES,
    SOURCE_HLS,
    canonical_band_order,
    canonical_collection_id,
    canonical_product_type,
    format_grid_name as _format_grid_name,
    guess_crs_unit as _guess_unit,
    hls_legacy_product_type,
    infer_data_source,
    make_grid_id,
    rebase_catalog_paths,
)
from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Schema version — pinned to the interop contract, i.e. to S1-GRiTS
# ---------------------------------------------------------------------------

#: Must equal S1-GRiTS ``canonical_catalog_schema.SCHEMA_VERSION``, otherwise
#: S1's resolver filters every HLS row out of a merged catalog.
SCHEMA_VERSION: int = CONTRACT_SCHEMA_VERSION

__all__ = [
    "SCHEMA_VERSION", "GRID_ID_VERSION", "HLS_CATALOG_COLUMNS",
    "CONTRACT_CATALOG_COLUMNS", "HLS_EXTENSION_COLUMNS",
    "normalize_catalog_record", "filter_complete_records", "make_grid_id",
    "load_tile_catalog", "upsert_catalog", "merge_tile_catalogs",
    "is_scene_complete", "rebase_catalog_paths", "empty_catalog",
    "canonical_product_type", "canonical_collection_id",
]

# Column dtypes for an empty catalog frame. Only columns whose dtype cannot be
# inferred from an empty object array are listed; everything else stays object.
_EMPTY_DTYPES: dict[str, str] = {
    "schema_version": "int32",
    "width": "Int32",
    "height": "Int32",
    "grid_version": "Int32",
    "resolution_x": "float64",
    "resolution_y": "float64",
    "datetime": "datetime64[ns]",
    "start_datetime": "datetime64[ns]",
    "end_datetime": "datetime64[ns]",
    "n_scenes": "Int32",
    "cloud_cover": "float32",
    "valid_pixel_pct": "float32",
    "file_size_mb": "float32",
}


def empty_catalog() -> pd.DataFrame:
    """An empty DataFrame with the full canonical column set and dtypes."""
    df = pd.DataFrame({c: pd.Series(dtype="object") for c in HLS_CATALOG_COLUMNS})
    for col, dt in _EMPTY_DTYPES.items():
        if col in df.columns:
            try:
                df[col] = df[col].astype(dt)
            except (TypeError, ValueError):  # pragma: no cover - dtype fallback
                pass
    return df


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------

def _coerce_transform(value: Any) -> list[float] | None:
    """Return a 6-float affine list, accepting lists, tuples, Affine or JSON.

    The contract stores ``transform`` as a *list of 6 floats*. Older HLS Zarr
    stores wrote it as a JSON string; accepting both here is what keeps those
    stores readable while new writes are canonical.
    """
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = _json.loads(value)
        except (ValueError, TypeError):
            return None
    try:
        vals = [float(v) for v in list(value)[:6]]
    except (TypeError, ValueError):
        return None
    return vals if len(vals) == 6 else None


def normalize_catalog_record(
    record: dict[str, Any], status: str = "complete"
) -> dict[str, Any]:
    """Normalise any catalog record dict to the canonical schema.

    Missing keys are filled with ``None``; ``schema_version`` and ``status`` are
    always overwritten with the canonical values. In addition this function is
    the single place where derived fields are computed, so no workflow has to
    know the rules:

    * ``product_type`` / ``collection_id`` are mapped to their contract values
      (legacy ``"scenes"``/``"monthly"`` and ``hls-grits-*`` are accepted);
    * ``data_source`` is stamped ``"HLS"``;
    * ``transform`` is coerced to a list of 6 floats;
    * ``grid_id`` / ``grid_version`` / ``grid_name`` / ``resolution_x`` /
      ``resolution_y`` are recomputed from ``(tile_id, crs, transform, width,
      height)`` — a supplied ``grid_id`` that disagrees is overwritten, because
      the spatial parameters are authoritative;
    * ``bands`` is stored as a JSON array string in canonical band order;
    * ``item_path`` is derived as ``items/{product_label}/{item_id}.json``
      (tile-dir relative), matching S1-GRiTS;
    * ``created_at`` / ``software_version`` / ``cube_contract_version`` provenance
      is stamped when absent.

    Args:
        record: Raw catalog record from any workflow.
        status: One of :data:`~hlsgrits.cube_contract.CATALOG_STATUSES`.

    Returns:
        dict with exactly the keys in
        :data:`~hlsgrits.cube_contract.HLS_CATALOG_COLUMNS`.
    """
    if status not in CATALOG_STATUSES:
        logger.warning(
            "Non-canonical status %r; expected one of %s", status, CATALOG_STATUSES
        )

    out: dict[str, Any] = {col: record.get(col, None) for col in HLS_CATALOG_COLUMNS}
    out["schema_version"] = SCHEMA_VERSION
    out["status"] = status

    # ---- identity ----
    # This normaliser only ever writes HLS records, so the ambiguous legacy
    # spellings "scenes"/"monthly" — which are also valid S1-GRiTS product types —
    # are read as the HLS ones. Cross-source code paths use
    # ``canonical_product_type``, which leaves them alone.
    _pt = out.get("product_type")
    out["product_type"] = (
        hls_legacy_product_type(_pt) or canonical_product_type(_pt)
    )
    out["collection_id"] = canonical_collection_id(out.get("collection_id"))
    if not out["collection_id"] and out["product_type"] in HLS_COLLECTIONS:
        out["collection_id"] = HLS_COLLECTIONS[out["product_type"]]
    out["data_source"] = (
        str(out.get("data_source")).upper()
        if out.get("data_source")
        else (infer_data_source(record) or SOURCE_HLS)
    )

    # ---- provenance ----
    out["created_at"] = record.get("created_at") or _datetime.now(
        _timezone.utc
    ).isoformat()
    if not out.get("software_version"):
        from hlsgrits.__version__ import __version__ as _sw
        out["software_version"] = _sw
    out["cube_contract_version"] = (
        out.get("cube_contract_version") or CUBE_CONTRACT_VERSION
    )
    if not out.get("processing_level"):
        out["processing_level"] = "L2"

    # ---- spatial: grid identity is derived, never trusted ----
    out["transform"] = _coerce_transform(out.get("transform"))
    _tid = out.get("tile_id") or record.get("mgrs_tile_id")
    if _tid:
        out["tile_id"] = str(_tid).upper()
    _crs, _tfm, _w, _h = out.get("crs"), out["transform"], out.get("width"), out.get("height")
    if _tid and _crs and _tfm and _w and _h:
        _rx = abs(float(_tfm[0]))
        _ry = abs(float(_tfm[4]))
        _computed = make_grid_id(
            str(_tid), str(_crs), list(_tfm), int(_w), int(_h),
            resolution=[_rx, _ry], version=GRID_ID_VERSION,
        )
        _existing = record.get("grid_id")
        if _existing and _existing != _computed:
            logger.debug(
                "grid_id recomputed for %s: supplied=%s -> derived=%s",
                _tid, _existing, _computed,
            )
        out["grid_id"] = _computed
        out["grid_version"] = GRID_ID_VERSION
        out["resolution_x"] = round(_rx, _GRID_ROUND_PRECISION)
        out["resolution_y"] = round(_ry, _GRID_ROUND_PRECISION)
        out["grid_name"] = record.get("grid_name") or _format_grid_name(
            str(_tid), list(_tfm), str(_crs)
        )
        out["width"] = int(_w)
        out["height"] = int(_h)

    # ---- bands: canonical order, JSON array string ----
    _bands = out.get("bands")
    if _bands is not None:
        if isinstance(_bands, str):
            try:
                _bands = _json.loads(_bands)
            except (ValueError, TypeError):
                _bands = [_bands]
        out["bands"] = _json.dumps(canonical_band_order(list(_bands)))

    # ---- JSON-string columns ----
    for _col in ("fmask_config", "processing_variant_json", "track_coverage_json"):
        _v = out.get(_col)
        if _v is not None and not isinstance(_v, str):
            out[_col] = _json.dumps(_v, sort_keys=True, ensure_ascii=False)

    # ---- product_variant / processing_signature ----
    # HLS's variant identity is the cloud-mask + compositing configuration; when
    # a workflow does not supply one, fall back to the product label so the
    # column is never null (S1's validator warns on nulls here).
    if not out.get("product_variant"):
        out["product_variant"] = out.get("product_label")
    if not out.get("processing_signature") and out.get("fmask_config"):
        import hashlib as _hashlib
        _sig_src = _json.dumps(
            {
                "product_type": out.get("product_type"),
                "fmask_config": out.get("fmask_config"),
                "composite_method": out.get("composite_method"),
                "bands": out.get("bands"),
            },
            sort_keys=True,
        )
        out["processing_signature"] = (
            "p" + _hashlib.sha256(_sig_src.encode("utf-8")).hexdigest()[:10]
        )

    # ---- item_path (tile-dir relative, S1 layout) ----
    if not out.get("item_path"):
        _item_id, _label = out.get("item_id"), out.get("product_label")
        if _item_id and _label:
            out["item_path"] = f"items/{_label}/{_item_id}.json"

    return out


def filter_complete_records(
    catalog: str | Path | pd.DataFrame,
    schema_version: int = SCHEMA_VERSION,
    require_grid: bool = False,
) -> pd.DataFrame:
    """Return only records that are complete and schema-compatible.

    Same semantics as S1-GRiTS's function of the same name, including the
    legacy escape hatch: a catalog lacking ``status``/``schema_version`` is
    returned unchanged rather than emptied.

    Args:
        catalog: Path to a catalog.parquet, or a DataFrame.
        schema_version: Required schema version.
        require_grid: Also drop records with a null ``grid_id``.
    """
    df = (
        pd.read_parquet(catalog)
        if isinstance(catalog, (str, Path))
        else catalog.copy()
    )
    if "status" not in df.columns or "schema_version" not in df.columns:
        return df
    mask = (df["status"] == "complete") & (df["schema_version"] == schema_version)
    if require_grid and "grid_id" in df.columns:
        mask &= df["grid_id"].notna()
    return df[mask].reset_index(drop=True)


# ---------------------------------------------------------------------------
# Catalog I/O
# ---------------------------------------------------------------------------

def load_tile_catalog(base_dir: Path, tile_id: str) -> pd.DataFrame:
    """Load a per-tile ``catalog.parquet``, or an empty canonical frame."""
    catalog_path = Path(base_dir) / tile_id / "catalog.parquet"
    if catalog_path.exists():
        df = pd.read_parquet(catalog_path)
        # Add any column introduced since the file was written, so callers can
        # rely on the full canonical set being present.
        for col in HLS_CATALOG_COLUMNS:
            if col not in df.columns:
                df[col] = None
        return df
    return empty_catalog()


def _dedup_keys(product_type: str | None) -> list[str]:
    """Identity columns for a record, by product type.

    Scenes are identified by their granule (one row per acquisition); monthly
    composites by their month. ``tile_id`` and ``product_type`` are always part
    of the key so a per-tile catalog holding both product types stays consistent.
    """
    pt = canonical_product_type(product_type)
    if pt == HLS_PRODUCT_SCENES:
        return ["tile_id", "product_type", "granule_id"]
    return ["tile_id", "product_type", "month"]


def upsert_catalog(base_dir: Path, tile_id: str, record: dict[str, Any]) -> None:
    """Insert or replace a single record in the per-tile ``catalog.parquet``.

    Identity is ``(tile_id, product_type, granule_id)`` for scenes and
    ``(tile_id, product_type, month)`` for monthly composites; a matching row is
    replaced wholesale so a re-run never leaves a half-updated record.
    """
    base_dir = Path(base_dir)
    df = load_tile_catalog(base_dir, tile_id)
    record = normalize_catalog_record(record, status=record.get("status") or "complete")

    key_cols = _dedup_keys(record.get("product_type"))
    if not df.empty:
        mask = pd.Series(True, index=df.index)
        for col in key_cols:
            if col not in df.columns:
                mask = pd.Series(False, index=df.index)
                break
            mask &= df[col].astype("object") == record.get(col)
        df = df[~mask]

    new_row = pd.DataFrame([{c: record.get(c) for c in HLS_CATALOG_COLUMNS}])
    df = new_row if df.empty else pd.concat([df, new_row], ignore_index=True)
    df = df.reindex(columns=HLS_CATALOG_COLUMNS)

    if "datetime" in df.columns:
        df["datetime"] = pd.to_datetime(df["datetime"], errors="coerce")
        df = df.sort_values("datetime", na_position="last").reset_index(drop=True)

    catalog_path = base_dir / tile_id / "catalog.parquet"
    catalog_path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_parquet(df, catalog_path)

    logger.debug(
        "Catalog updated: tile=%s key=%s status=%s",
        tile_id,
        {k: record.get(k) for k in key_cols},
        record.get("status"),
    )


def _atomic_write_parquet(df: pd.DataFrame, path: Path) -> None:
    """Write a parquet via a temp file + replace, so readers never see a partial.

    Mirrors S1-GRiTS's ``atomic_write_parquet``; concurrent tile workers writing
    a global catalog would otherwise be able to read a truncated file.
    """
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    df.to_parquet(str(tmp), index=False)
    tmp.replace(path)


def _coerce_datetime_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Normalise temporal columns to tz-naive UTC before dedup/sort.

    Per-tile catalogs can be written with differing tz-awareness (a granule
    timestamp may arrive tz-aware, a month boundary naive); mixing them makes
    pandas raise on sort. This is the same normalisation S1-GRiTS does in
    ``_coerce_catalog_datetimes``.
    """
    for col in ("datetime", "start_datetime", "end_datetime"):
        if col not in df.columns:
            continue
        s = pd.to_datetime(df[col], errors="coerce", utc=True)
        try:
            df[col] = s.dt.tz_localize(None)
        except (TypeError, AttributeError):  # pragma: no cover - already naive
            df[col] = s
    return df


def merge_tile_catalogs(
    output_root: Path,
    output_catalog: Path | None = None,
) -> Path | None:
    """Merge every per-tile ``catalog.parquet`` into the global catalog.

    Each per-tile catalog's asset paths are **rebased** from tile-dir-relative to
    root-relative (:func:`~hlsgrits.cube_contract.rebase_catalog_paths`) so the
    global catalog resolves uniformly against the dataset root — the property the
    resolver depends on, and the reason a dataset directory can be moved or
    renamed without invalidating the catalog.

    Args:
        output_root: Dataset root containing ``{TILE}/catalog.parquet`` files.
        output_catalog: Destination; defaults to ``{output_root}/catalog.parquet``.

    Returns:
        Path to the written global catalog, or ``None`` when no tile catalogs
        were found.
    """
    output_root = Path(output_root)
    global_path = Path(output_catalog) if output_catalog else output_root / "catalog.parquet"
    global_abs = global_path.resolve()

    dfs: list[pd.DataFrame] = []
    for tile_catalog in sorted(output_root.rglob("catalog.parquet")):
        if tile_catalog.resolve() == global_abs:
            continue
        try:
            df = pd.read_parquet(tile_catalog)
        except Exception as exc:
            logger.warning("Could not read %s: %s — skipping", tile_catalog, exc)
            continue
        prefix = tile_catalog.parent.relative_to(output_root).as_posix()
        dfs.append(rebase_catalog_paths(df, prefix))

    if not dfs:
        logger.warning("No per-tile catalogs found under %s", output_root)
        return None

    combined = pd.concat(dfs, ignore_index=True)
    for col in HLS_CATALOG_COLUMNS:
        if col not in combined.columns:
            combined[col] = None
    combined = _coerce_datetime_columns(combined)

    # Dedup per product type, matching each type's identity columns.
    parts: list[pd.DataFrame] = []
    for pt, group in combined.groupby("product_type", dropna=False):
        keys = [k for k in _dedup_keys(pt) if k in group.columns]
        parts.append(group.drop_duplicates(subset=keys, keep="last") if keys else group)
    combined = pd.concat(parts, ignore_index=True) if parts else combined

    sort_keys = [k for k in ("tile_id", "product_type", "datetime") if k in combined.columns]
    if sort_keys:
        combined = combined.sort_values(sort_keys, na_position="last").reset_index(drop=True)

    global_path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_parquet(combined, global_path)
    logger.info("Global catalog merged: %s (%d records)", global_path, len(combined))
    return global_path


def is_scene_complete(
    base_dir: Path,
    granule_id: str,
    tile_id: str,
    required_bands: list[str],
) -> bool:
    """True when a scene is fully downloaded and recorded as complete.

    Requires a catalog row for the granule, ``status == "complete"``, and every
    entry of ``required_bands`` present in the recorded band list.
    """
    df = load_tile_catalog(Path(base_dir), tile_id)
    if df.empty or "granule_id" not in df.columns:
        return False
    rows = df[
        df["product_type"].map(canonical_product_type).eq(HLS_PRODUCT_SCENES)
        & (df["granule_id"] == granule_id)
    ]
    if rows.empty:
        return False

    row = rows.iloc[0]
    if row.get("status") != "complete":
        return False

    bands_val = row.get("bands")
    if bands_val is None:
        return False
    try:
        bands_on_disk = set(
            _json.loads(bands_val) if isinstance(bands_val, str) else list(bands_val)
        )
    except Exception:
        return False
    return all(b in bands_on_disk for b in required_bands)


# Backwards-compatible aliases for helpers that used to live here.
_guess_unit = _guess_unit

"""
catalog_resync.py
=================
Rebuild the catalog and its STAC projection from what is actually on disk.

This is the HLS counterpart of S1-GRiTS's ``analysis.catalog.resync_catalog_from_filesystem``
and it is the **only** place that writes STAC. Workflows stay catalog-only, so
STAC never drifts from the catalog: resync is an authoritative reconcile that
rebuilds per-tile catalogs from the surviving Zarr stores, merges them into the
global catalog with root-relative paths, and prunes stale STAC artifacts.

Why a filesystem scan is the source of truth
--------------------------------------------
The Zarr store's own root attributes carry the grid identity that the data was
written with. Deriving catalog records from them — rather than from a tile
lookup table — is what guarantees ``catalog.grid_id == zarr.grid_id``, the
invariant the resolver relies on to match a record to its cube.

Layouts recognised
------------------
* ``{TILE}/{product_label}/zarr/*.zarr`` — the S1-GRiTS layout, preferred for new
  output.
* ``{TILE}/zarr/*.zarr`` — the historical flat HLS layout, still fully supported
  so existing archives can be catalogued without being moved.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

import pandas as pd

from hlsgrits.canonical_catalog import (
    HLS_CATALOG_COLUMNS,
    merge_tile_catalogs,
    normalize_catalog_record,
)
from hlsgrits.cube_contract import (
    HLS_COLLECTIONS,
    HLS_PRODUCT_MONTHLY,
    HLS_PRODUCT_SCENES,
    SOURCE_HLS,
    GridSpec,
    band_data_vars,
    canonical_band_order,
    canonical_product_type,
)
from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)

__all__ = ["resync_catalog", "scan_tile", "scan_zarr_store"]

#: Directory names at the dataset root that are not tiles.
_NON_TILE_DIRS = frozenset({"collections", "items", "logs", "tmp", "cache"})

#: Product subdirectory prefixes recognised in the S1-style layout.
_PRODUCT_PREFIXES = ("scenes", "monthly", "hls_scenes", "hls_monthly")


def _product_type_from(label: str, attrs: dict) -> str | None:
    """Infer the product type from Zarr attrs, then from the directory name.

    Attrs win: they were written by the code that produced the store, whereas a
    directory name can be renamed by a user.
    """
    from_attrs = canonical_product_type(attrs.get("product_type"))
    if from_attrs in (HLS_PRODUCT_SCENES, HLS_PRODUCT_MONTHLY):
        return from_attrs
    low = str(label).lower()
    if "monthly" in low:
        return HLS_PRODUCT_MONTHLY
    if "scene" in low:
        return HLS_PRODUCT_SCENES
    return None


def _times_of(group: Any) -> list[pd.Timestamp]:
    """Decoded, sorted time steps of a store (handles datetime64 and int64)."""
    if "time" not in group or group["time"].shape[0] == 0:
        return []
    import numpy as np

    raw = group["time"][:]
    try:
        if np.issubdtype(raw.dtype, np.datetime64):
            ts = pd.to_datetime(raw)
        else:
            ts = pd.to_datetime(raw.astype("int64"), unit="ns")
        return sorted(pd.DatetimeIndex(ts).tolist())
    except Exception as exc:  # pragma: no cover - malformed store
        logger.warning("Could not decode the time axis: %s", exc)
        return []


def scan_zarr_store(
    zarr_path: Path,
    tile_dir: Path,
    tile_id: str,
    product_label: str,
) -> list[dict[str, Any]]:
    """Build catalog records for one Zarr store.

    A scenes store holds a full time series, so it yields **one record per time
    step** — matching the per-acquisition granularity of the catalog and of
    S1-GRiTS's scenes collection. A monthly store likewise yields one record per
    month. Every record points at the same ``zarr_path``; the resolver dedupes
    stores on load.

    Paths in the returned records are **tile-dir relative**, per the contract.
    """
    import zarr

    try:
        group = zarr.open_group(str(zarr_path), mode="r")
    except Exception as exc:
        logger.warning("Cannot open Zarr %s: %s", zarr_path, exc)
        return []

    attrs = dict(group.attrs)
    product_type = _product_type_from(product_label, attrs)
    if product_type is None:
        logger.warning(
            "Skipping %s: cannot determine a product type from attrs or the "
            "directory name %r", zarr_path, product_label,
        )
        return []

    try:
        grid = GridSpec.from_zarr_attrs(attrs, tile_id=tile_id)
    except Exception as exc:
        logger.warning("Skipping %s: unusable grid metadata (%s)", zarr_path, exc)
        return []

    bands = canonical_band_order(band_data_vars(group))
    times = _times_of(group)
    if not times:
        logger.info("Store %s has no time steps — recording nothing.", zarr_path)
        return []

    zarr_rel = zarr_path.relative_to(tile_dir).as_posix()
    prod_dir = zarr_path.parent.parent
    cog_dir = prod_dir / "cog"
    preview_dir = prod_dir / "preview"
    cogs = sorted(cog_dir.glob("*.tif")) if cog_dir.is_dir() else []
    previews = sorted(preview_dir.glob("*.png")) if preview_dir.is_dir() else []

    sensors = _per_time_strings(group, "sensor")
    granules = _per_time_strings(group, "granule_id")
    clouds = _per_time_floats(group, "cloud_cover")
    valids = _per_time_floats(group, "valid_pixel_pct")

    records: list[dict[str, Any]] = []
    for i, ts in enumerate(times):
        month = ts.strftime("%Y-%m")
        if product_type == HLS_PRODUCT_MONTHLY:
            item_id = f"{tile_id}_HLS_monthly_{month.replace('-', '')}"
            label = f"monthly_{month}"
            start, end = ts, ts + pd.tseries.offsets.MonthEnd(0)
            sensor = "FUSED"
            granule = None
        else:
            item_id = f"{tile_id}_HLS_scenes_{ts.strftime('%Y%m%dT%H%M%S')}"
            sensor = sensors[i] if i < len(sensors) else None
            granule = granules[i] if i < len(granules) else None
            label = f"scenes_{sensor or 'HLS'}_{ts.strftime('%Y%m%dT%H%M%S')}"
            start = end = ts

        record = normalize_catalog_record(
            {
                "item_id": item_id,
                "collection_id": HLS_COLLECTIONS[product_type],
                "product_type": product_type,
                "product_label": label,
                "data_source": SOURCE_HLS,
                "tile_id": tile_id,
                "sensor": sensor,
                "crs": str(grid.crs),
                "transform": list(grid.transform),
                "width": grid.width,
                "height": grid.height,
                "datetime": ts,
                "start_datetime": start,
                "end_datetime": end,
                "month": month,
                "granule_id": granule,
                "cloud_cover": clouds[i] if i < len(clouds) else None,
                "valid_pixel_pct": valids[i] if i < len(valids) else None,
                "n_scenes": (
                    int(attrs.get("n_scenes")) if product_type == HLS_PRODUCT_MONTHLY
                    and attrs.get("n_scenes") else None
                ),
                "composite_method": (
                    attrs.get("composite_method")
                    if product_type == HLS_PRODUCT_MONTHLY else None
                ),
                "zarr_path": zarr_rel,
                "cog_path": _match_asset(cogs, tile_dir, ts, month),
                "preview_path": _match_asset(previews, tile_dir, ts, month),
                "bands": bands,
                "processing_level": attrs.get("processing_level") or "L2",
                "fmask_config": attrs.get("fmask_config")
                or _fmask_config_from_attrs(attrs),
                "cube_contract_version": attrs.get("cube_contract_version"),
                "software_version": attrs.get("hlsgrits_version"),
            },
            status="complete",
        )
        records.append(record)

    logger.info(
        "Scanned %s: %d %s record(s), grid %dx%d, %d band(s)",
        zarr_path.name, len(records), product_type, grid.width, grid.height, len(bands),
    )
    return records


def _fmask_config_from_attrs(attrs: dict) -> str | None:
    """Reconstruct the cloud-mask configuration recorded on a store, if any."""
    flags = attrs.get("cloud_mask_flags")
    if flags is None:
        return None
    return json.dumps({"mode": "bitfield", "accept_flags": list(flags)}, sort_keys=True)


def _per_time_strings(group: Any, name: str) -> list[str | None]:
    if name not in group:
        return []
    try:
        return [
            (str(v) if v not in (None, "") else None) for v in group[name][:].tolist()
        ]
    except Exception:
        return []


def _per_time_floats(group: Any, name: str) -> list[float | None]:
    if name not in group:
        return []
    try:
        vals = group[name][:].tolist()
        return [(None if v is None or v != v else float(v)) for v in vals]
    except Exception:
        return []


_DT_TOKEN = re.compile(r"(\d{8}T\d{6})")
_MONTH_TOKEN = re.compile(r"(\d{4}-\d{2})")


def _match_asset(
    candidates: list[Path], tile_dir: Path, ts: pd.Timestamp, month: str
) -> str | None:
    """Tile-relative path of the asset belonging to one time step.

    Matched on the timestamp token in the filename (scenes) or the month token
    (monthly). Returning ``None`` rather than guessing keeps a wrong asset out of
    the catalog — the validator would otherwise report a phantom mismatch.
    """
    if not candidates:
        return None
    dt_token = ts.strftime("%Y%m%dT%H%M%S")
    for p in candidates:
        if dt_token in p.name:
            return p.relative_to(tile_dir).as_posix()
    for p in candidates:
        m = _MONTH_TOKEN.search(p.name)
        if m and m.group(1) == month:
            return p.relative_to(tile_dir).as_posix()
    return None


def _iter_stores(tile_dir: Path):
    """Yield ``(zarr_path, product_label)`` for every store under a tile.

    Handles both the S1-style ``{TILE}/{product_label}/zarr/*.zarr`` layout and
    the historical flat ``{TILE}/zarr/*.zarr`` one.
    """
    seen: set[Path] = set()
    for prod_dir in sorted(p for p in tile_dir.iterdir() if p.is_dir()):
        zarr_dir = prod_dir / "zarr"
        if zarr_dir.is_dir():
            for zp in sorted(zarr_dir.glob("*.zarr")):
                if zp not in seen:
                    seen.add(zp)
                    yield zp, prod_dir.name
    flat = tile_dir / "zarr"
    if flat.is_dir():
        for zp in sorted(flat.glob("*.zarr")):
            if zp not in seen:
                seen.add(zp)
                yield zp, zp.stem


def scan_tile(tile_dir: Path) -> pd.DataFrame:
    """Rebuild one tile's catalog from its Zarr stores (tile-relative paths)."""
    tile_id = tile_dir.name
    records: list[dict[str, Any]] = []
    for zarr_path, label in _iter_stores(tile_dir):
        records.extend(scan_zarr_store(zarr_path, tile_dir, tile_id, label))
    if not records:
        return pd.DataFrame(columns=HLS_CATALOG_COLUMNS)
    return pd.DataFrame(records).reindex(columns=HLS_CATALOG_COLUMNS)


def resync_catalog(
    output_dir: str | Path,
    write_stac: bool = True,
    stac_format: str = "geoparquet",
) -> dict[str, Any]:
    """Scan the filesystem and rebuild per-tile + global catalogs and STAC.

    Authoritative reconcile: the catalog is made to mirror exactly what is on
    disk. Records whose Zarr store no longer exists disappear (the catalog is
    rebuilt from the surviving stores), and stale STAC artifacts are pruned.

    No workflow is re-run and no pixel is rewritten — only metadata is read.

    Args:
        output_dir: Dataset root.
        write_stac: When ``True`` (default) rebuild the STAC tree. When ``False``,
            reconcile ``catalog.parquet`` only and delete every STAC artifact,
            giving a catalog-only datacube.
        stac_format: ``"geoparquet"`` (default) writes one
            ``collections/{cid}/items.parquet`` per collection and no per-item
            JSON — zero small files, queryable by DuckDB/pyarrow, and readable by
            ``s1grits.ml_loader``. ``"json"`` writes the classic
            one-JSON-per-item static catalog.

    Returns:
        A summary dict: ``success``, ``message``, ``catalog_path``,
        ``total_records``, ``tile_count``, ``tiles``, ``collections``,
        ``collection_counts``, ``stac``, ``stac_format``.
    """
    output_root = Path(output_dir)
    if not output_root.exists():
        return {"success": False, "message": f"Directory not found: {output_root}"}
    if stac_format not in ("geoparquet", "json"):
        return {
            "success": False,
            "message": f"Invalid stac_format: {stac_format!r} (use 'geoparquet' or 'json')",
        }

    tile_dirs = sorted(
        d for d in output_root.iterdir()
        if d.is_dir() and not d.name.startswith(".") and d.name not in _NON_TILE_DIRS
    )

    n_tiles = 0
    for tile_dir in tile_dirs:
        df_tile = scan_tile(tile_dir)
        tile_catalog = tile_dir / "catalog.parquet"
        if df_tile.empty:
            # No surviving stores: drop the stale per-tile catalog so the merge
            # below cannot resurrect records whose data is gone.
            if tile_catalog.exists():
                tile_catalog.unlink()
                logger.info("Removed stale tile catalog: %s", tile_catalog)
            continue
        df_tile.to_parquet(str(tile_catalog), index=False)
        n_tiles += 1
        logger.info("Tile catalog: %s (%d rows)", tile_catalog, len(df_tile))

    if n_tiles == 0:
        return {"success": False, "message": "No Zarr stores found to catalog."}

    global_path = merge_tile_catalogs(output_root)
    if global_path is None:
        return {"success": False, "message": "Global catalog merge produced nothing."}
    df_global = pd.read_parquet(global_path)

    present = (
        set(df_global["collection_id"].dropna().astype(str).unique())
        if "collection_id" in df_global.columns else set()
    )

    if not write_stac:
        _delete_all_stac(output_root, tile_dirs)
    else:
        _write_stac(output_root, df_global, present, stac_format, tile_dirs)

    return {
        "success": True,
        "message": (
            f"Resynced {len(df_global)} records from {n_tiles} tile(s)"
            + ("" if write_stac else " (catalog-only: STAC removed)")
            + (f" [STAC: {stac_format}]" if write_stac else "")
        ),
        "catalog_path": str(global_path),
        "total_records": int(len(df_global)),
        "tile_count": n_tiles,
        "tiles": sorted(
            d.name for d in tile_dirs if (d / "catalog.parquet").exists()
        ),
        "collections": sorted(present),
        "collection_counts": {
            cid: int((df_global["collection_id"] == cid).sum())
            for cid in sorted(present)
        },
        "stac": write_stac,
        "stac_format": stac_format if write_stac else None,
    }


def _write_stac(
    output_root: Path,
    df_global: pd.DataFrame,
    present: set[str],
    stac_format: str,
    tile_dirs: list[Path],
) -> None:
    from hlsgrits.stac_contract import (
        build_stac_item_dict,
        update_root_catalog,
        write_items_geoparquet,
        write_stac_collection,
        write_stac_item,
    )

    if stac_format == "geoparquet":
        for cid in sorted(present):
            sub = df_global[df_global["collection_id"] == cid]
            if sub.empty:
                continue
            coll_dir = output_root / "collections" / cid
            coll_dir.mkdir(parents=True, exist_ok=True)
            items: list[dict] = []
            for _, row in sub.iterrows():
                try:
                    item, _ = build_stac_item_dict(
                        row.to_dict(), output_root, relative_to=coll_dir
                    )
                    items.append(item)
                except Exception as exc:
                    logger.warning(
                        "STAC item build failed for %s: %s", row.get("item_id"), exc
                    )
            try:
                write_items_geoparquet(items, coll_dir / "items.parquet")
                write_stac_collection(
                    sub, output_root, cid, items_parquet="items.parquet"
                )
            except Exception as exc:
                logger.warning("STAC geoparquet failed for %s: %s", cid, exc)
        update_root_catalog(output_root, df_global, prune=True)
        # geoparquet mode has no per-item JSON: drop any tile items/ directory.
        for tile_dir in tile_dirs:
            shutil.rmtree(tile_dir / "items", ignore_errors=True)
    else:
        written: set[str] = set()
        for _, row in df_global.iterrows():
            try:
                written.add(str(Path(write_stac_item(row.to_dict(), output_root)).resolve()))
            except Exception as exc:
                logger.warning("STAC item failed for %s: %s", row.get("item_id"), exc)
        for cid in sorted(present):
            sub = df_global[df_global["collection_id"] == cid]
            if sub.empty:
                continue
            try:
                write_stac_collection(sub, output_root, cid)
            except Exception as exc:
                logger.warning("STAC collection failed for %s: %s", cid, exc)
            stale = output_root / "collections" / cid / "items.parquet"
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass
        update_root_catalog(output_root, df_global, prune=True)
        _prune_orphan_items(tile_dirs, written)

    _prune_orphan_collections(output_root, present)


def _prune_orphan_items(tile_dirs: list[Path], written: set[str]) -> None:
    """Delete item JSONs this resync did not (re)write — orphans of gone stores."""
    for tile_dir in tile_dirs:
        items_root = tile_dir / "items"
        if not items_root.is_dir():
            continue
        for item_json in items_root.rglob("*.json"):
            if str(item_json.resolve()) not in written:
                try:
                    item_json.unlink()
                    logger.info("Pruned orphan STAC item: %s", item_json)
                except OSError as exc:
                    logger.warning("Could not prune %s: %s", item_json, exc)


def _prune_orphan_collections(output_root: Path, present: set[str]) -> None:
    """Remove ``collections/{cid}`` directories not backed by any record."""
    collections_root = output_root / "collections"
    if not collections_root.is_dir():
        return
    for coll_dir in collections_root.iterdir():
        if coll_dir.is_dir() and coll_dir.name not in present:
            try:
                shutil.rmtree(coll_dir)
                logger.info("Pruned orphan STAC collection: %s", coll_dir)
            except OSError as exc:
                logger.warning("Could not prune %s: %s", coll_dir, exc)


def _delete_all_stac(output_root: Path, tile_dirs: list[Path]) -> None:
    """Remove every STAC artifact, leaving catalog.parquet and data intact."""
    try:
        (output_root / "catalog.json").unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Could not remove the root catalog: %s", exc)
    shutil.rmtree(output_root / "collections", ignore_errors=True)
    for tile_dir in tile_dirs:
        shutil.rmtree(tile_dir / "items", ignore_errors=True)
    logger.info("catalog-only mode: removed all STAC artifacts under %s", output_root)

"""
catalog_validator.py
====================
Cross-check ``catalog.parquet`` against the Zarr stores and the STAC projection.

The HLS counterpart of S1-GRiTS's ``catalog_validator``, with the same
``ValidationResult`` shape and the same strict/lenient split, plus the checks the
interop contract adds: relative-path discipline, grid identity agreement, and
dimension-order/NoData declarations.

The single most valuable check here is #3: **the catalog's ``grid_id`` must equal
the Zarr store's**. If they disagree, the resolver aligns data using
georeferencing the pixels were never written with — a silent, invisible error.
This is precisely the failure the pre-contract HLS pipeline had, because catalog
records took their transform from a tile lookup while the store took its grid
from the granule.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from hlsgrits.canonical_catalog import SCHEMA_VERSION, filter_complete_records
from hlsgrits.cube_contract import (
    CATALOG_PATH_COLUMNS,
    CATALOG_STATUSES,
    HLS_CATALOG_COLUMNS,
    HLS_COLLECTIONS,
    ZARR_DIM_ORDER,
    GridSpec,
    band_data_vars,
    canonical_product_type,
    is_relative_asset_path,
)
from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)

__all__ = ["ValidationResult", "validate_catalog_integrity"]


@dataclass
class ValidationResult:
    """Structured result of a catalog integrity check."""

    total_records: int = 0
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    passed: list[str] = field(default_factory=list)

    @property
    def valid(self) -> bool:
        return len(self.errors) == 0

    def report(self) -> str:
        lines = [
            f"Catalog integrity: {len(self.errors)} error(s), "
            f"{len(self.warnings)} warning(s), {len(self.passed)} OK"
        ]
        lines.extend(f"  ERROR: {e}" for e in self.errors)
        lines.extend(f"  WARN:  {w}" for w in self.warnings)
        lines.extend(f"  OK:    {p}" for p in self.passed)
        return "\n".join(lines)


def validate_catalog_integrity(
    output_dir: str | Path,
    strict: bool = False,
) -> ValidationResult:
    """Validate a dataset root's catalog, Zarr stores and STAC projection.

    Checks:

    1. Every record's ``zarr_path`` resolves to an existing store.
    2. Every store carries the contract root attributes.
    3. **Catalog ``grid_id`` equals the store's ``grid_id``** (and the store's
       recorded grid matches its own ``x``/``y`` coordinate arrays).
    4. Asset paths are relative, never absolute, so the dataset root can move.
    5. Band arrays are 3-D in ``(time, y, x)`` order and declare NoData.
    6. ``product_type`` and ``collection_id`` agree with the contract mapping.
    7. ``status`` values are canonical, and the canonical columns are all present.
    8. The STAC projection (items.parquet or per-item JSON) exists for every
       collection and its asset hrefs resolve.
    9. One Zarr store never carries two ``processing_signature`` values.

    Args:
        output_dir: Dataset root.
        strict: Promote warnings that indicate a real inconsistency to errors.

    Returns:
        :class:`ValidationResult`.
    """
    import zarr

    result = ValidationResult()
    root = Path(output_dir)

    catalog_path = root / "catalog.parquet"
    if not catalog_path.exists():
        result.errors.append(f"catalog.parquet not found at {root}")
        return result

    try:
        df_all = pd.read_parquet(catalog_path)
    except Exception as exc:
        result.errors.append(f"Failed to read catalog.parquet: {exc}")
        return result

    result.total_records = len(df_all)

    # ---- 7a: canonical columns present ----
    missing_cols = [c for c in HLS_CATALOG_COLUMNS if c not in df_all.columns]
    if missing_cols:
        msg = f"catalog.parquet is missing canonical columns: {missing_cols}"
        (result.errors if strict else result.warnings).append(msg)

    # ---- 7b: canonical status values ----
    if "status" in df_all.columns:
        bad = sorted(
            set(df_all["status"].dropna().astype(str)) - set(CATALOG_STATUSES)
        )
        if bad:
            result.errors.append(
                f"non-canonical status value(s) {bad}; expected {list(CATALOG_STATUSES)}"
            )

    df = filter_complete_records(df_all, require_grid=True)
    if df.empty:
        result.errors.append(
            f"No complete, schema_version={SCHEMA_VERSION} records with a grid_id. "
            f"Run 'hlsgrits catalog resync' to rebuild."
        )
        return result

    # ---- 4: relative paths only ----
    for col in CATALOG_PATH_COLUMNS:
        if col not in df.columns:
            continue
        offenders = df[~df[col].map(is_relative_asset_path)]
        for _, row in offenders.iterrows():
            result.errors.append(
                f"{row.get('item_id')}: {col} is absolute ({row.get(col)!r}); "
                f"catalog paths must be relative so the dataset root can move"
            )

    # ---- 6: product_type <-> collection_id ----
    for pt, expected in HLS_COLLECTIONS.items():
        sub = df[df["product_type"] == pt]
        if sub.empty:
            continue
        wrong = sorted(
            set(sub.loc[sub["collection_id"] != expected, "collection_id"].dropna().astype(str))
        )
        if wrong:
            result.errors.append(
                f"collection mapping violation: product_type={pt!r} expects "
                f"collection_id={expected!r} but found {wrong}"
            )
    unknown_pt = sorted(
        set(df["product_type"].dropna().astype(str))
        - set(HLS_COLLECTIONS)
    )
    if unknown_pt:
        msg = (
            f"non-contract product_type value(s) {unknown_pt}; expected "
            f"{sorted(HLS_COLLECTIONS)}. Run 'hlsgrits catalog resync' to normalise."
        )
        (result.errors if strict else result.warnings).append(msg)

    # ---- 1, 2, 3, 5: per-store checks ----
    checked: set[str] = set()
    for _, row in df.iterrows():
        zp = row.get("zarr_path")
        if not zp or pd.isna(zp):
            result.warnings.append(f"{row.get('item_id')}: zarr_path is null")
            continue
        full = root / str(zp)
        if not full.exists():
            msg = f"Zarr missing: {zp}"
            (result.errors if strict else result.warnings).append(msg)
            continue
        if str(zp) in checked:
            _check_grid_id(result, row, root, strict)
            continue
        checked.add(str(zp))

        try:
            group = zarr.open_group(str(full), mode="r")
        except Exception as exc:
            result.errors.append(f"Cannot open Zarr {zp}: {exc}")
            continue

        attrs = dict(group.attrs)

        # 2: contract root attributes
        for attr in ("crs", "transform", "width", "height", "grid_id", "grid_name"):
            if attr not in attrs:
                msg = f"Zarr {zp}: missing contract attr {attr!r}"
                (result.errors if strict else result.warnings).append(msg)
        if isinstance(attrs.get("transform"), str):
            msg = (
                f"Zarr {zp}: 'transform' is a JSON string; the contract requires a "
                f"list of 6 floats (pre-contract store — resync will not rewrite "
                f"data, but the writer now emits a list)"
            )
            (result.errors if strict else result.warnings).append(msg)

        # 3a: store attrs vs the store's own coordinates
        try:
            spec = GridSpec.from_zarr_attrs(attrs, tile_id=row.get("tile_id"))
            if "x" in group and "y" in group:
                nx, ny = int(group["x"].shape[0]), int(group["y"].shape[0])
                if (nx, ny) != (spec.width, spec.height):
                    result.errors.append(
                        f"Zarr {zp}: attrs say {spec.width}x{spec.height} but the "
                        f"coordinate arrays are {nx}x{ny}"
                    )
                else:
                    xs, ys = group["x"][:], group["y"][:]
                    ex, ey = spec.x_coords(), spec.y_coords()
                    import numpy as np

                    if nx and abs(float(xs[0]) - float(ex[0])) > 1e-3:
                        result.errors.append(
                            f"Zarr {zp}: x[0]={float(xs[0])} disagrees with the "
                            f"transform's implied {float(ex[0])}"
                        )
                    if ny and abs(float(ys[0]) - float(ey[0])) > 1e-3:
                        result.errors.append(
                            f"Zarr {zp}: y[0]={float(ys[0])} disagrees with the "
                            f"transform's implied {float(ey[0])}"
                        )
                    if ny > 1 and not bool(np.all(np.diff(ys) < 0)):
                        result.errors.append(
                            f"Zarr {zp}: the y coordinate must be descending "
                            f"(north-up), per the contract"
                        )
        except Exception as exc:
            result.errors.append(f"Zarr {zp}: unusable grid metadata ({exc})")

        # 3b: catalog vs store grid identity
        _check_grid_id(result, row, root, strict, zarr_grid_id=attrs.get("grid_id"))

        # 5: band arrays
        bands = band_data_vars(group)
        if not bands:
            msg = f"Zarr {zp}: no 3-D data band arrays found"
            (result.errors if strict else result.warnings).append(msg)
        for band in bands:
            arr = group[band]
            dims = list(
                arr.attrs.get("dimension_names")
                or arr.attrs.get("_ARRAY_DIMENSIONS")
                or getattr(getattr(arr, "metadata", None), "dimension_names", None)
                or []
            )
            if dims and tuple(dims) != ZARR_DIM_ORDER:
                result.errors.append(
                    f"Zarr {zp}: band {band!r} has dimension order {tuple(dims)}; "
                    f"the contract requires {ZARR_DIM_ORDER}"
                )
            if not dims:
                msg = f"Zarr {zp}: band {band!r} declares no dimension names"
                (result.errors if strict else result.warnings).append(msg)
            if "nodata" not in arr.attrs and arr.fill_value is None:
                msg = (
                    f"Zarr {zp}: band {band!r} declares neither a 'nodata' attribute "
                    f"nor a zarr fill_value"
                )
                (result.errors if strict else result.warnings).append(msg)

        # time axis presence
        if "time" not in group:
            result.errors.append(
                f"Zarr {zp}: no time dimension (product_type="
                f"{row.get('product_type')} is time-varying)"
            )

    # ---- 9: one signature per store ----
    if {"processing_signature", "zarr_path"} <= set(df.columns):
        groups = (
            df[df["processing_signature"].notna() & df["zarr_path"].notna()]
            .groupby("zarr_path")["processing_signature"]
            .nunique()
        )
        for zp, n in groups[groups > 1].items():
            result.errors.append(
                f"Zarr store {zp!r} carries {n} distinct processing_signatures — "
                f"must be uniform"
            )

    # ---- 8: STAC projection ----
    _validate_stac(result, root, df, strict)

    result.passed.append(
        f"{result.total_records - len(result.errors)}/{result.total_records} records "
        f"validated ({len(checked)} unique Zarr store(s) checked)"
    )
    return result


def _check_grid_id(
    result: ValidationResult,
    row: pd.Series,
    root: Path,
    strict: bool,
    zarr_grid_id: str | None = None,
) -> None:
    """Catalog ``grid_id`` must equal both the store's and the recomputed value."""
    cat_gid = row.get("grid_id")
    if not cat_gid:
        return
    if zarr_grid_id and cat_gid != zarr_grid_id:
        result.errors.append(
            f"grid_id mismatch for {row.get('zarr_path')}: catalog={cat_gid}, "
            f"Zarr={zarr_grid_id}. The catalog's georeferencing does not describe "
            f"the grid the data was written on; cross-source alignment would use "
            f"the wrong transform. Run 'hlsgrits catalog resync'."
        )
    try:
        recomputed = GridSpec.from_record(row).grid_id(row.get("tile_id"))
    except Exception:
        return
    if recomputed != cat_gid:
        result.errors.append(
            f"{row.get('item_id')}: grid_id {cat_gid} does not match the value "
            f"recomputed from (tile_id, crs, transform, width, height) "
            f"({recomputed})"
        )


def _validate_stac(
    result: ValidationResult, root: Path, df: pd.DataFrame, strict: bool
) -> None:
    """Check the STAC projection, in whichever format is present."""
    collections_root = root / "collections"
    present = sorted(set(df["collection_id"].dropna().astype(str)))
    if not collections_root.is_dir():
        result.warnings.append(
            "no collections/ directory — STAC has not been generated "
            "(run 'hlsgrits catalog resync')"
        )
        return

    for cid in present:
        coll_dir = collections_root / cid
        coll_json = coll_dir / "collection.json"
        if not coll_json.exists():
            msg = f"collection.json missing for {cid}"
            (result.errors if strict else result.warnings).append(msg)
            continue
        try:
            coll = json.loads(coll_json.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            result.errors.append(f"Cannot parse {coll_json}: {exc}")
            continue
        if coll.get("id") != cid:
            result.errors.append(
                f"{coll_json}: collection id is {coll.get('id')!r}, expected {cid!r}"
            )

        items_pq = coll_dir / "items.parquet"
        n_expected = int((df["collection_id"] == cid).sum())
        if items_pq.exists():
            try:
                n_items = len(pd.read_parquet(items_pq, columns=["id"]))
            except Exception as exc:
                result.errors.append(f"Cannot read {items_pq}: {exc}")
                continue
            if n_items != n_expected:
                result.errors.append(
                    f"{items_pq}: {n_items} STAC items but {n_expected} catalog "
                    f"records for {cid}"
                )
            _check_geoparquet_hrefs(result, items_pq, coll_dir, strict)
        else:
            n_json = len(list((root).glob(f"*/items/*/*.json")))
            if n_json == 0:
                msg = (
                    f"{cid}: neither items.parquet nor per-item JSON found under "
                    f"{coll_dir}"
                )
                (result.errors if strict else result.warnings).append(msg)

    root_catalog = root / "catalog.json"
    if not root_catalog.exists():
        result.warnings.append("root catalog.json missing")


def _check_geoparquet_hrefs(
    result: ValidationResult, items_pq: Path, coll_dir: Path, strict: bool
) -> None:
    """Every ``assets.zarr.href`` in a geoparquet must resolve, relative to it.

    Hrefs are relative to the collection directory by construction, which is what
    makes the whole tree relocatable; this check is what proves it.
    """
    try:
        import pyarrow.parquet as pq

        table = pq.read_table(str(items_pq))
    except Exception as exc:
        result.warnings.append(f"Cannot inspect hrefs in {items_pq}: {exc}")
        return

    if "assets" not in table.column_names:
        result.warnings.append(f"{items_pq}: no assets column")
        return

    assets = table.column("assets").to_pylist()
    ids = (
        table.column("id").to_pylist() if "id" in table.column_names
        else [None] * len(assets)
    )
    missing = 0
    for item_id, entry in zip(ids, assets):
        if not isinstance(entry, dict):
            continue
        zasset = entry.get("zarr")
        href = zasset.get("href") if isinstance(zasset, dict) else None
        if not href:
            continue
        if Path(href).is_absolute():
            result.errors.append(
                f"{items_pq}: item {item_id} has an absolute zarr href ({href})"
            )
            continue
        if not (coll_dir / href).exists():
            missing += 1
            if missing <= 5:
                msg = f"{items_pq}: item {item_id} zarr href does not resolve: {href}"
                (result.errors if strict else result.warnings).append(msg)
    if missing > 5:
        result.warnings.append(
            f"{items_pq}: {missing} items in total have unresolvable zarr hrefs"
        )

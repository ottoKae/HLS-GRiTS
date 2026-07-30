"""
stac_contract.py
================
STAC projection of the HLS catalog, in the layout S1-GRiTS uses.

S1-GRiTS distributes STAC as **one stac-geoparquet file per collection**
(``collections/{cid}/items.parquet``) plus a per-collection ``collection.json``
and a root ``catalog.json`` — not tens of thousands of per-item JSON files. This
module produces the same layout for HLS, with the same property keys, so:

* ``s1grits.ml_loader.query_items`` / ``load_timeseries`` read an HLS
  ``items.parquet`` unchanged (it filters on ``mgrs:tile_id``, ``datetime``,
  ``bbox`` and ``assets.zarr.href``), and
* a single STAC client can browse both archives.

``catalog.parquet`` remains the canonical internal index; this module only
handles its STAC *projection*, exactly as in S1-GRiTS.

The legacy :mod:`hlsgrits.stac_builder` / :mod:`hlsgrits.stac_writer` modules are
left untouched for backwards compatibility; new output goes through here.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterable

import pandas as pd
import pyproj

from hlsgrits.cube_contract import (
    CUBE_CONTRACT_VERSION,
    HLS_COLLECTION_TITLES,
    HLS_PRODUCT_MONTHLY,
    HLS_PRODUCT_SCENES,
    canonical_band_order,
)
from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)

__all__ = [
    "STAC_VERSION", "ITEM_STAC_EXTENSION_URIS",
    "build_stac_item_dict", "write_stac_item", "write_stac_collection",
    "update_root_catalog", "stac_geoparquet_available",
    "write_items_geoparquet", "read_items_geoparquet", "iter_items_geoparquet",
]

STAC_VERSION = "1.1.0"
DATACUBE_EXTENSION_URI = "https://stac-extensions.github.io/datacube/v2.3.0/schema.json"
PROJECTION_EXTENSION_URI = "https://stac-extensions.github.io/projection/v2.0.0/schema.json"
EO_EXTENSION_URI = "https://stac-extensions.github.io/eo/v1.1.0/schema.json"

#: Extension set shared by every Item this project emits (mirrors S1-GRiTS's
#: ``ITEM_STAC_EXTENSION_URIS`` minus the SAR-only ``sat`` extension).
ITEM_STAC_EXTENSION_URIS = [
    DATACUBE_EXTENSION_URI,
    PROJECTION_EXTENSION_URI,
    EO_EXTENSION_URI,
]

#: HLS band metadata for ``eo:bands``, keyed by both native codes and the logical
#: names used by the 8-band workflow.
_BAND_META: dict[str, dict[str, Any]] = {
    "B01": {"common_name": "coastal", "center_wavelength": 0.443},
    "B02": {"common_name": "blue", "center_wavelength": 0.482},
    "B03": {"common_name": "green", "center_wavelength": 0.561},
    "B04": {"common_name": "red", "center_wavelength": 0.655},
    "B05": {"common_name": "nir", "center_wavelength": 0.865},
    "B06": {"common_name": "swir16", "center_wavelength": 1.609},
    "B07": {"common_name": "swir22", "center_wavelength": 2.201},
    "B09": {"common_name": "cirrus", "center_wavelength": 1.373},
    "B10": {"common_name": "lwir11", "center_wavelength": 10.895},
    "B11": {"common_name": "lwir12", "center_wavelength": 11.450},
    "Coastal": {"common_name": "coastal", "center_wavelength": 0.443},
    "Blue": {"common_name": "blue", "center_wavelength": 0.482},
    "Green": {"common_name": "green", "center_wavelength": 0.561},
    "Red": {"common_name": "red", "center_wavelength": 0.655},
    "NIR": {"common_name": "nir", "center_wavelength": 0.865},
    "SWIR1": {"common_name": "swir16", "center_wavelength": 1.609},
    "SWIR2": {"common_name": "swir22", "center_wavelength": 2.201},
    "Cirrus": {"common_name": "cirrus", "center_wavelength": 1.373},
}


# ---------------------------------------------------------------------------
# geometry
# ---------------------------------------------------------------------------

def _epsg_int(crs_str: str) -> int:
    try:
        return int(str(crs_str).split(":")[-1])
    except (TypeError, ValueError):
        epsg = pyproj.CRS.from_user_input(str(crs_str)).to_epsg()
        if epsg is None:
            raise ValueError(f"cannot resolve an EPSG code for CRS {crs_str!r}")
        return int(epsg)


def _extent_to_wgs84(
    transform: list, width: int, height: int, crs_str: str
) -> tuple[list[float], dict]:
    """Project a raster's outer bounds to WGS84, returning ``(bbox, geometry)``."""
    x_min = float(transform[2])
    x_max = x_min + float(transform[0]) * int(width)
    y_max = float(transform[5])
    y_min = y_max + float(transform[4]) * int(height)  # transform[4] is negative

    tr = pyproj.Transformer.from_crs(
        pyproj.CRS.from_user_input(str(crs_str)), pyproj.CRS.from_epsg(4326),
        always_xy=True,
    )
    xs = [x_min, x_max, x_max, x_min, x_min]
    ys = [y_min, y_min, y_max, y_max, y_min]
    lons, lats = tr.transform(xs, ys)

    bbox = [
        round(min(lons[:4]), 6), round(min(lats[:4]), 6),
        round(max(lons[:4]), 6), round(max(lats[:4]), 6),
    ]
    geometry = {
        "type": "Polygon",
        "coordinates": [
            [[round(lon, 6), round(lat, 6)] for lon, lat in zip(lons, lats)]
        ],
    }
    return bbox, geometry


def _record_bands(record: dict) -> list[str]:
    """The record's band list, in canonical order.

    The catalog's ``bands`` column is authoritative: it is exactly what the Zarr
    store holds, so a Zarr-only product stays self-describing without opening any
    COG.
    """
    raw = record.get("bands")
    if raw:
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (ValueError, TypeError):
                raw = [raw]
        return canonical_band_order(list(raw))
    return []


# ---------------------------------------------------------------------------
# Item
# ---------------------------------------------------------------------------

def build_stac_item_dict(
    record: dict,
    output_root: str | Path,
    relative_to: str | Path | None = None,
) -> tuple[dict, str]:
    """Build one STAC Item dict from a catalog record. No disk write.

    Single source of truth for item construction, shared by the JSON serializer
    and the stac-geoparquet serializer — the same split S1-GRiTS uses, which is
    what keeps the two projections from drifting.

    Args:
        record: A catalog record (root-relative asset paths, as in the global
            catalog).
        output_root: Dataset root.
        relative_to: Directory that asset/link hrefs are resolved against. When
            ``None`` (JSON mode) hrefs are relative to the item JSON's own
            directory and a ``self`` link is included; when set (e.g. the
            collection directory, for geoparquet) hrefs are relative to it and
            ``self`` is omitted, because a geoparquet row has no standalone file.

    Returns:
        ``(item_dict, item_abs_path)``.
    """
    output_root = str(output_root)
    tile_id = str(record.get("tile_id") or "")
    product_type = record.get("product_type") or ""
    collection_id = record.get("collection_id") or ""

    crs = record["crs"]
    width = int(record["width"])
    height = int(record["height"])
    transform = [float(v) for v in list(record["transform"])[:6]]
    epsg = _epsg_int(crs)

    # ---- identity + datetime ----
    month_raw = record.get("month")
    month = (
        ""
        if month_raw is None
        or str(month_raw).strip().lower() in ("none", "nan", "nat", "")
        else str(month_raw)
    )
    dt_val = record.get("datetime")
    if dt_val is not None and not pd.isna(dt_val):
        ts = pd.Timestamp(dt_val)
        if ts.tzinfo is not None:
            ts = ts.tz_convert("UTC").tz_localize(None)
        datetime_str = ts.strftime("%Y-%m-%dT%H:%M:%SZ")
    elif month:
        datetime_str = f"{month}-01T00:00:00Z"
    else:
        datetime_str = "1970-01-01T00:00:00Z"

    item_id = str(record.get("item_id") or f"{tile_id}_{product_type}_{month}")
    product_label = str(record.get("product_label") or product_type)

    # ---- where the item JSON lives (root-relative), S1's layout ----
    item_rel = record.get("item_path") or f"items/{product_label}/{item_id}.json"
    item_rel = str(item_rel).replace("\\", "/")
    if tile_id and not item_rel.startswith(tile_id + "/"):
        item_rel = f"{tile_id}/{item_rel}"
    item_abs = os.path.join(output_root, item_rel)
    href_base = str(relative_to) if relative_to else os.path.dirname(item_abs)

    def _href(path_from_record: Any) -> str | None:
        """Root-relative catalog path -> href relative to ``href_base``.

        Accepts both conventions in circulation: root-relative (the global
        catalog) and tile-dir-relative (a per-tile catalog), normalising through
        an absolute path so the href is right either way. Nothing absolute ever
        reaches the output.
        """
        if not path_from_record or pd.isna(path_from_record):
            return None
        p = str(path_from_record).replace("\\", "/").lstrip("/")
        if p.startswith("./"):
            p = p[2:]
        if tile_id and not (p == tile_id or p.startswith(tile_id + "/")):
            p = f"{tile_id}/{p}"
        return os.path.relpath(os.path.join(output_root, p), href_base).replace("\\", "/")

    bbox, geometry = _extent_to_wgs84(transform, width, height, crs)
    bands = _record_bands(record)
    pixel_size = abs(transform[0])
    x_min, y_max = transform[2], transform[5]
    x_max = x_min + transform[0] * width
    y_min = y_max + transform[4] * height

    time_step = "P1M" if product_type == HLS_PRODUCT_MONTHLY else "P1D"

    properties: dict[str, Any] = {
        "datetime": datetime_str,
        "platform": "harmonized-landsat-sentinel-2",
        "instruments": ["oli", "msi"],
        # S1-GRiTS uses this exact key; it is what ml_loader filters tiles on.
        "mgrs:tile_id": tile_id,
        "hls:sensor": record.get("sensor") or None,
        "hls:granule_id": record.get("granule_id") or None,
        "hls:cloud_cover": _num(record.get("cloud_cover")),
        "hls:valid_pixel_pct": _num(record.get("valid_pixel_pct")),
        "hls:composite_method": record.get("composite_method") or None,
        "hls:fmask_config": _maybe_json(record.get("fmask_config")),
        "hls:bands": bands or None,
        "processing:level": record.get("processing_level") or None,
        "grits:data_source": record.get("data_source") or None,
        "grits:grid_id": record.get("grid_id") or None,
        "grits:grid_name": record.get("grid_name") or None,
        "grits:product_variant": record.get("product_variant") or None,
        "grits:processing_signature": record.get("processing_signature") or None,
        "grits:cube_contract_version": (
            record.get("cube_contract_version") or CUBE_CONTRACT_VERSION
        ),
        "proj:epsg": epsg,
        "proj:shape": [height, width],
        "proj:transform": transform,
        "proj:geometry": geometry,
        "proj:bbox": bbox,
        "cube:dimensions": {
            "x": {
                "type": "spatial", "axis": "x",
                "extent": [round(x_min, 3), round(x_max, 3)],
                "step": pixel_size, "reference_system": epsg,
            },
            "y": {
                "type": "spatial", "axis": "y",
                "extent": [round(y_min, 3), round(y_max, 3)],
                "step": pixel_size, "reference_system": epsg,
            },
            "time": {
                "type": "temporal",
                "extent": [datetime_str, datetime_str],
                "step": time_step,
            },
            "spectral": {"type": "bands", "values": bands},
        },
    }

    item: dict[str, Any] = {
        "stac_version": STAC_VERSION,
        "stac_extensions": list(ITEM_STAC_EXTENSION_URIS),
        "type": "Feature",
        "id": item_id,
        "collection": collection_id,
        "geometry": geometry,
        "bbox": bbox,
        "properties": properties,
        "assets": {},
        "links": [],
    }

    if relative_to is None:
        item["links"].append(
            {"rel": "self", "href": f"./{os.path.basename(item_abs)}"}
        )
    item["links"].append({
        "rel": "collection",
        "href": os.path.relpath(
            os.path.join(output_root, "collections", collection_id, "collection.json"),
            href_base,
        ).replace("\\", "/"),
    })
    item["links"].append({
        "rel": "root",
        "href": os.path.relpath(
            os.path.join(output_root, "catalog.json"), href_base
        ).replace("\\", "/"),
    })

    eo_bands = [
        {"name": b, **_BAND_META.get(b, {})} for b in bands
    ]

    # The Zarr store is the primary asset for the time-series ML pipeline, and
    # the only data asset in Zarr-only mode; eo:bands keeps the item
    # self-describing without a COG.
    zarr_href = _href(record.get("zarr_path"))
    if zarr_href:
        item["assets"]["zarr"] = {
            "href": zarr_href,
            "type": "application/vnd.zarr; version=3",
            "roles": ["data"],
            "title": "Full Time Series Zarr Store",
            "eo:bands": eo_bands,
        }

    cog_href = _href(record.get("cog_path"))
    if cog_href:
        item["assets"]["cog"] = {
            "href": cog_href,
            "type": "image/tiff; application=geotiff; profile=cloud-optimized",
            "roles": ["data"],
            "title": (
                "Monthly Composite COG" if product_type == HLS_PRODUCT_MONTHLY
                else "Scene COG"
            ),
            "eo:bands": eo_bands,
        }

    preview_href = _href(record.get("preview_path"))
    if preview_href:
        item["assets"]["preview"] = {
            "href": preview_href,
            "type": "image/png",
            "roles": ["overview"],
            "title": "RGB Preview",
        }

    # Drop null properties: STAC extension schemas treat their fields as optional
    # but type-constrained when present, so a literal null fails validation.
    item["properties"] = {k: v for k, v in item["properties"].items() if v is not None}
    return item, item_abs


def _num(value: Any) -> float | None:
    if value is None or (isinstance(value, float) and value != value):
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return None if f != f else f


def _maybe_json(value: Any) -> Any:
    if value is None or (isinstance(value, float) and value != value):
        return None
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return value
    return value


def write_stac_item(record: dict, output_root: str | Path) -> str:
    """Serialise one Item to its own JSON file (classic static-catalog layout)."""
    item, item_abs = build_stac_item_dict(record, output_root)
    os.makedirs(os.path.dirname(item_abs), exist_ok=True)
    tmp = item_abs + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(item, f, indent=2, ensure_ascii=False)
    os.replace(tmp, item_abs)
    return item_abs


# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------

def write_stac_collection(
    catalog_path_or_df: Any,
    output_root: str | Path,
    collection_id: str,
    items_parquet: str | None = None,
) -> str | None:
    """Write ``collections/{collection_id}/collection.json``.

    Args:
        catalog_path_or_df: catalog.parquet path or DataFrame, already filtered
            to this collection.
        output_root: Dataset root.
        collection_id: Collection id.
        items_parquet: When set, the collection's items live in this
            stac-geoparquet file (relative to collection.json) and the collection
            references it via an asset plus an ``items`` link, instead of
            embedding one ``rel=item`` link per row — which is what keeps
            collection.json small at 10k+ items. When ``None``, per-item JSON
            links are written.

    Returns:
        Path to the written file, or ``None`` when there are no records.
    """
    output_root = str(output_root)
    df = (
        pd.read_parquet(catalog_path_or_df)
        if isinstance(catalog_path_or_df, (str, os.PathLike))
        else catalog_path_or_df
    )
    if df is None or df.empty:
        logger.warning("No records — collection.json not written for %s", collection_id)
        return None

    bboxes: list[list[float]] = []
    for _, row in df.iterrows():
        try:
            bbox, _ = _extent_to_wgs84(
                list(row["transform"]), int(row["width"]), int(row["height"]), row["crs"]
            )
            bboxes.append(bbox)
        except Exception as exc:
            logger.debug("Skipping bbox for %s: %s", row.get("item_id"), exc)

    global_bbox = (
        [
            round(min(b[0] for b in bboxes), 6), round(min(b[1] for b in bboxes), 6),
            round(max(b[2] for b in bboxes), 6), round(max(b[3] for b in bboxes), 6),
        ]
        if bboxes else [-180.0, -90.0, 180.0, 90.0]
    )

    dts = pd.to_datetime(df["datetime"], errors="coerce", utc=True).dropna()
    t_start = dts.min().strftime("%Y-%m-%dT%H:%M:%SZ") if len(dts) else None
    t_end = dts.max().strftime("%Y-%m-%dT%H:%M:%SZ") if len(dts) else None

    tiles = sorted(df["tile_id"].dropna().astype(str).unique().tolist())
    all_bands: list[str] = []
    for _, row in df.head(20).iterrows():
        bands = _record_bands(row.to_dict())
        if len(bands) > len(all_bands):
            all_bands = bands
    sensors = (
        sorted(df["sensor"].dropna().astype(str).unique().tolist())
        if "sensor" in df.columns else []
    )
    product_types = sorted(df["product_type"].dropna().astype(str).unique().tolist())

    item_links: list[dict] = []
    if items_parquet is None:
        for _, row in df.iterrows():
            tid = str(row.get("tile_id") or "")
            ipath = str(row.get("item_path") or "")
            if not tid or not ipath:
                continue
            item_links.append({
                "rel": "item",
                "href": f"../../{tid}/{ipath}",
                "type": "application/geo+json",
                "title": str(row.get("item_id") or ""),
            })

    is_monthly = HLS_PRODUCT_MONTHLY in product_types
    collection: dict[str, Any] = {
        "stac_version": STAC_VERSION,
        # A Collection carries its footprint via `extent` and `summaries`; the
        # datacube extension schema requires type=Feature and would reject a
        # Collection, so cube:dimensions lives on the Items only.
        "stac_extensions": [],
        "type": "Collection",
        "id": collection_id,
        "title": HLS_COLLECTION_TITLES.get(
            collection_id,
            "HLS-GRiTS Monthly Composites" if is_monthly else "HLS-GRiTS Scenes",
        ),
        "description": (
            "Harmonized Landsat Sentinel-2 surface reflectance "
            + ("monthly composites " if is_monthly else "per-acquisition scenes ")
            + "gridded to MGRS tiles on the HLS native 30 m grid. "
            + f"Tiles: {', '.join(tiles)}. Bands: {', '.join(all_bands)}."
        ),
        "license": "proprietary",
        "extent": {
            "spatial": {"bbox": [global_bbox]},
            "temporal": {"interval": [[t_start, t_end]]},
        },
        "summaries": {
            "platform": ["landsat-8", "landsat-9", "sentinel-2a", "sentinel-2b"],
            "instruments": ["oli", "msi"],
            "mgrs:tile_id": tiles,
            "hls:sensor": sensors,
            "hls:band_count": [len(all_bands)],
            "grits:product_types": product_types,
            "grits:cube_contract_version": [CUBE_CONTRACT_VERSION],
        },
        "links": [{"rel": "self", "href": "./collection.json"}, *item_links],
    }

    if items_parquet is not None:
        href = (
            f"./{items_parquet}" if not str(items_parquet).startswith(".")
            else str(items_parquet)
        )
        collection["assets"] = {
            "items": {
                "href": href,
                "type": "application/vnd.apache.parquet",
                "roles": ["stac-items"],
                "title": "STAC items (stac-geoparquet)",
            }
        }
        collection["links"].append({
            "rel": "items", "href": href,
            "type": "application/vnd.apache.parquet",
            "title": "STAC items (stac-geoparquet)",
        })

    coll_dir = Path(output_root) / "collections" / collection_id
    coll_dir.mkdir(parents=True, exist_ok=True)
    path = coll_dir / "collection.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(collection, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    tmp.replace(path)
    logger.info(
        "Collection written: %s (%d items, %d bands)", path, len(df), len(all_bands)
    )
    return str(path)


# ---------------------------------------------------------------------------
# Root catalog
# ---------------------------------------------------------------------------

def update_root_catalog(
    output_root: str | Path,
    df_global: pd.DataFrame | None = None,
    prune: bool = False,
) -> None:
    """Write or update the root STAC Catalog at ``{output_root}/catalog.json``.

    Same semantics as S1-GRiTS's ``catalog_sync.update_root_catalog``: existing
    child links added by other runs are preserved by default, and ``prune=True``
    makes the root list exactly the collections present in ``df_global`` — the
    authoritative-reconcile mode used by ``catalog resync``.
    """
    output_root = Path(output_root)
    root_path = output_root / "catalog.json"

    existing: dict[str, dict] = {}
    if root_path.exists():
        try:
            old = json.loads(root_path.read_text(encoding="utf-8"))
            for link in old.get("links", []):
                if link.get("rel") == "child":
                    existing[link["href"]] = link
        except (OSError, ValueError):
            pass

    present: set[str] = set()
    if df_global is not None and "collection_id" in df_global.columns:
        present = set(df_global["collection_id"].dropna().astype(str).unique())

    children: list[dict] = []
    known = dict(HLS_COLLECTION_TITLES)
    for cid in sorted(present | (set() if prune else set(known))):
        href = f"./collections/{cid}/collection.json"
        if prune and cid not in present:
            continue
        if cid in present or not prune:
            children.append({
                "rel": "child", "href": href,
                "type": "application/json",
                "title": known.get(cid, cid),
            })
        elif href in existing:
            children.append(existing[href])

    if not prune:
        for href, link in existing.items():
            if href not in {c["href"] for c in children}:
                children.append(link)

    catalog = {
        "stac_version": STAC_VERSION,
        "type": "Catalog",
        "id": "hls-grits-root",
        "title": "HLS-GRiTS DataCube",
        "description": (
            "Harmonized Landsat Sentinel-2 analysis-ready data"
            + (f": {len(df_global)} records" if df_global is not None else "")
        ),
        "links": [
            {"rel": "self", "href": "./catalog.json"},
            *sorted(children, key=lambda x: x["href"]),
        ],
    }

    root_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = root_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(catalog, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(root_path)
    logger.info("Root catalog updated: %s (%d children)", root_path, len(children))


# ---------------------------------------------------------------------------
# stac-geoparquet I/O
# ---------------------------------------------------------------------------

_INSTALL_HINT = (
    "stac-geoparquet output requires the 'stac-geoparquet' package. "
    "Install it with:  pip install 'hls-grits-core[stac]'  (or: pip install stac-geoparquet)"
)


def stac_geoparquet_available() -> bool:
    """True when the stac-geoparquet stack can be imported."""
    try:
        import stac_geoparquet.arrow  # noqa: F401
        return True
    except Exception:
        return False


def write_items_geoparquet(
    item_dicts: list[dict[str, Any]], out_path: str | Path
) -> str | None:
    """Write STAC Item dicts to a single GeoParquet file.

    One row per item, with a WKB ``geometry`` column plus GeoParquet CRS
    metadata — consumable directly by DuckDB / pyarrow / geopandas, servable via
    stac-fastapi-geoparquet, and readable by ``s1grits.ml_loader``.

    Returns the output path, or ``None`` when there were no items.
    """
    if not item_dicts:
        logger.warning("No items — geoparquet not written: %s", out_path)
        return None
    try:
        import stac_geoparquet.arrow as sga
    except Exception as exc:  # pragma: no cover - surfaced as a clear message
        raise RuntimeError(_INSTALL_HINT) from exc

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(out_path.suffix + ".tmp")
    reader = sga.parse_stac_items_to_arrow(item_dicts)
    sga.to_parquet(reader, str(tmp))
    tmp.replace(out_path)
    logger.info("STAC items written: %s (%d items)", out_path, len(item_dicts))
    return str(out_path)


def read_items_geoparquet(path: str | Path) -> list[dict[str, Any]]:
    """Read a stac-geoparquet file back into STAC Item dicts (round-trip)."""
    try:
        import pyarrow.parquet as pq
        import stac_geoparquet.arrow as sga
    except Exception as exc:  # pragma: no cover
        raise RuntimeError(_INSTALL_HINT) from exc
    return list(sga.stac_table_to_items(pq.read_table(str(path))))


def iter_items_geoparquet(path: str | Path) -> Iterable[dict[str, Any]]:
    """Lazily iterate STAC Item dicts from a stac-geoparquet file."""
    try:
        import pyarrow.parquet as pq
        import stac_geoparquet.arrow as sga
    except Exception as exc:  # pragma: no cover
        raise RuntimeError(_INSTALL_HINT) from exc
    yield from sga.stac_table_to_items(pq.read_table(str(path)))

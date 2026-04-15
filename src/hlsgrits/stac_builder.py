"""
STAC Item and Collection builder for HLS-GRiTS-core outputs.

Generates STAC 1.1.0 Item JSON files alongside COG/Zarr data products and
maintains a STAC Collection JSON at the output root directory.
Implements the STAC datacube extension v2.3.0.

No external STAC library is required — outputs are plain JSON.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pandas as pd
import pyproj

from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)

STAC_VERSION = "1.1.0"
DATACUBE_EXTENSION_URI = "https://stac-extensions.github.io/datacube/v2.3.0/schema.json"
COLLECTION_ID = "hls-grits-monthly"

# Default HLS band / index names in COG band order
HLS_DEFAULT_BANDS = [
    "B02", "B03", "B04", "B05", "B06", "B07",
    "NDVI", "EVI", "NDWI", "NDBI", "NBR",
    "valid_obs", "data_source",
]


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------

def _epsg_int(crs_str: str) -> int:
    """Extract EPSG integer from an 'EPSG:XXXXX' string."""
    return int(crs_str.split(":")[-1])


def _utm_extent_to_wgs84(
    transform: list,
    width: int,
    height: int,
    crs_str: str,
) -> tuple[list, dict]:
    """
    Project raster UTM bounding box corners to WGS84.

    Args:
        transform: Affine transform as [res_x, 0, ul_x, 0, -res_y, ul_y] list.
        width: Raster width in pixels.
        height: Raster height in pixels.
        crs_str: CRS string (e.g. 'EPSG:32650').

    Returns:
        (bbox, geometry) where bbox = [west, south, east, north]
        and geometry is a GeoJSON Polygon dict in WGS84.
    """
    x_min = transform[2]
    x_max = transform[2] + transform[0] * width
    y_max = transform[5]
    y_min = transform[5] + transform[4] * height   # transform[4] is negative

    src_crs = pyproj.CRS.from_user_input(crs_str)
    dst_crs = pyproj.CRS.from_epsg(4326)
    tr = pyproj.Transformer.from_crs(src_crs, dst_crs, always_xy=True)

    xs = [x_min, x_max, x_max, x_min, x_min]
    ys = [y_min, y_min, y_max, y_max, y_min]
    lons, lats = tr.transform(xs, ys)

    bbox = [
        round(min(lons[:4]), 6),
        round(min(lats[:4]), 6),
        round(max(lons[:4]), 6),
        round(max(lats[:4]), 6),
    ]
    geometry = {
        "type": "Polygon",
        "coordinates": [
            [[round(lon, 6), round(lat, 6)] for lon, lat in zip(lons, lats)]
        ],
    }
    return bbox, geometry


def _read_cog_bands(cog_path: str) -> list[str] | None:
    """
    Read band description tags from an HLS COG file.

    Returns list of band names or None on failure.
    """
    try:
        import rasterio
        with rasterio.open(cog_path) as src:
            bands = []
            for i, desc in enumerate(src.descriptions, start=1):
                # Check NAME tag first (set during write_monthly_cog)
                tag = src.tags(i).get("NAME", "")
                bands.append(tag if tag else (desc if desc else f"Band_{i}"))
            return bands
    except Exception as _e:
        logger.debug("Could not read band descriptions from COG: %s", _e)
        return None


def _resolve_bands(record: dict, output_root: str) -> list[str]:
    """
    Resolve the actual band list for a catalog record.

    Priority:
      1. Read NAME tags from the COG file on disk.
      2. Fall back to the default HLS band order.
    """
    cog_path = record.get("cog_path")
    if cog_path:
        cog_abs = (
            cog_path if os.path.isabs(cog_path)
            else os.path.join(output_root, cog_path)
        )
        bands = _read_cog_bands(cog_abs)
        if bands:
            return bands
    return list(HLS_DEFAULT_BANDS)


# ---------------------------------------------------------------------------
# STAC Item writer
# ---------------------------------------------------------------------------

def write_stac_item(
    record: dict,
    output_root: str,
) -> str:
    """
    Write a STAC Item JSON for one tile × month HLS composite.

    The file is written to {output_root}/{tile_id}/{item_id}.json.

    Args:
        record: Catalog record dict with at minimum:
            tile_id, month, crs, width, height, transform.
            Optional: cog_path, zarr_path.
        output_root: Root output directory.

    Returns:
        Path to the written STAC Item JSON file.
    """
    tile_id = record["tile_id"]
    month = str(record["month"])          # "YYYY-MM"
    crs = record["crs"]                   # "EPSG:XXXXX"
    width = int(record.get("width", 3660))
    height = int(record.get("height", 3660))
    transform = list(record["transform"])

    item_id = f"{tile_id}_HLS_Monthly_{month}"
    datetime_str = f"{month}-01T00:00:00Z"

    bbox, geometry = _utm_extent_to_wgs84(transform, width, height, crs)

    x_min = transform[2]
    x_max = transform[2] + transform[0] * width
    y_max = transform[5]
    y_min = transform[5] + transform[4] * height
    pixel_size = abs(transform[0])
    epsg = _epsg_int(crs)

    bands = _resolve_bands(record, output_root)

    products_used = record.get("hls_products", ["HLSL30", "HLSS30"])
    composite_method = record.get("composite_method", "median")

    def _rel_to_tile(path_from_root):
        """Convert an absolute or root-relative path to tile-dir-relative href."""
        if not path_from_root:
            return None
        p = str(path_from_root).replace("\\", "/")
        out_root_norm = str(output_root).replace("\\", "/").rstrip("/") + "/"
        if p.startswith(out_root_norm):
            p = p[len(out_root_norm):]
        prefix = tile_id + "/"
        if p.startswith(prefix):
            return "./" + p[len(prefix):]
        return "../" + p

    item = {
        "stac_version": STAC_VERSION,
        "stac_extensions": [DATACUBE_EXTENSION_URI],
        "type": "Feature",
        "id": item_id,
        "geometry": geometry,
        "bbox": bbox,
        "properties": {
            "datetime": datetime_str,
            "platform": "harmonized-landsat-sentinel-2",
            "instruments": ["oli", "tirs", "msi"],
            "mgrs:tile_id": tile_id,
            "hls:products": products_used,
            "hls:composite_method": composite_method,
            "hls:cloud_mask_flags": record.get("cloud_mask_flags", [0, 1]),
            "cube:dimensions": {
                "x": {
                    "type": "spatial",
                    "axis": "x",
                    "extent": [round(x_min, 3), round(x_max, 3)],
                    "step": pixel_size,
                    "reference_system": epsg,
                },
                "y": {
                    "type": "spatial",
                    "axis": "y",
                    "extent": [round(y_min, 3), round(y_max, 3)],
                    "step": pixel_size,
                    "reference_system": epsg,
                },
                "time": {
                    "type": "temporal",
                    "extent": [datetime_str, datetime_str],
                    "step": "P1M",
                },
                "spectral": {
                    "type": "bands",
                    "values": bands,
                },
            },
        },
        "assets": {},
        "links": [
            {"rel": "self", "href": f"./{item_id}.json"},
            {"rel": "collection", "href": "../collection.json"},
            {"rel": "root", "href": "../collection.json"},
        ],
    }

    # Assets
    cog_href = _rel_to_tile(record.get("cog_path"))
    if cog_href:
        item["assets"]["cog"] = {
            "href": cog_href,
            "type": "image/tiff; application=geotiff; profile=cloud-optimized",
            "roles": ["data"],
            "title": f"Monthly Composite COG ({', '.join(bands[:6])}...)",
        }

    zarr_href = _rel_to_tile(record.get("zarr_path"))
    if zarr_href:
        item["assets"]["zarr"] = {
            "href": zarr_href,
            "type": "application/vnd+zarr",
            "roles": ["data"],
            "title": "Full Time Series Zarr Store",
        }

    tile_dir = os.path.join(output_root, tile_id)
    os.makedirs(tile_dir, exist_ok=True)
    item_path = os.path.join(tile_dir, f"{item_id}.json")
    with open(item_path, "w", encoding="utf-8") as f:
        json.dump(item, f, indent=2, ensure_ascii=False)

    logger.debug("STAC Item written: %s", item_path)
    return item_path


# ---------------------------------------------------------------------------
# STAC Collection writer
# ---------------------------------------------------------------------------

def write_stac_collection(
    catalog_path_or_df,
    output_root: str,
) -> str | None:
    """
    Write or overwrite the STAC Collection JSON at {output_root}/collection.json.

    Args:
        catalog_path_or_df: Path to catalog.parquet, or a pandas DataFrame.
        output_root: Root output directory.

    Returns:
        Path to the written collection.json, or None if no records.
    """
    if isinstance(catalog_path_or_df, (str, os.PathLike)):
        df = pd.read_parquet(catalog_path_or_df)
    else:
        df = catalog_path_or_df

    if df.empty:
        logger.warning("No records — collection.json not written.")
        return None

    # Global WGS84 bounding box
    bboxes: list[list[float]] = []
    for _, row in df.iterrows():
        try:
            bbox, _ = _utm_extent_to_wgs84(
                list(row["transform"]),
                int(row.get("width", 3660)),
                int(row.get("height", 3660)),
                row["crs"],
            )
            bboxes.append(bbox)
        except Exception as _e:
            logger.debug("Skipping bbox computation: %s", _e)

    global_bbox = (
        [
            round(min(b[0] for b in bboxes), 6),
            round(min(b[1] for b in bboxes), 6),
            round(max(b[2] for b in bboxes), 6),
            round(max(b[3] for b in bboxes), 6),
        ]
        if bboxes
        else [-180, -90, 180, 90]
    )

    # Temporal extent
    months = pd.to_datetime(df["month"])
    t_start = months.min().strftime("%Y-%m-01T00:00:00Z")
    t_end = months.max().strftime("%Y-%m-01T00:00:00Z")

    # Pixel size
    pixel_size = 30.0
    for _, row in df.iterrows():
        t = row.get("transform")
        if t is not None:
            try:
                pixel_size = float(abs(list(t)[0]))
                break
            except Exception:
                pass

    # Resolve authoritative band list from COG files
    all_bands: list[str] = list(HLS_DEFAULT_BANDS)
    for _, row in df.head(5).iterrows():
        bands = _resolve_bands(row.to_dict(), output_root)
        if len(bands) > len(all_bands):
            all_bands = bands

    tiles = sorted(df["tile_id"].unique().tolist())

    # Item links
    item_links = []
    for _, row in df.iterrows():
        t_id = row["tile_id"]
        month = str(row["month"])
        item_id = f"{t_id}_HLS_Monthly_{month}"
        item_links.append(
            {
                "rel": "item",
                "href": f"./{t_id}/{item_id}.json",
                "type": "application/geo+json",
                "title": item_id,
            }
        )

    collection = {
        "stac_version": STAC_VERSION,
        "stac_extensions": [DATACUBE_EXTENSION_URI],
        "type": "Collection",
        "id": COLLECTION_ID,
        "title": "HLS-GRiTS: HLS Monthly Composite Time Series",
        "description": (
            "Monthly harmonized Landsat 8/9 + Sentinel-2 optical composites processed "
            "from NASA HLS v2.0 (HLSL30 + HLSS30), gridded to MGRS tiles at 30 m. "
            f"Tiles: {', '.join(tiles)}. "
            f"Bands: {', '.join(all_bands[:8])}... "
            f"Composite method: median (cloud-masked)."
        ),
        "license": "proprietary",
        "extent": {
            "spatial": {"bbox": [global_bbox]},
            "temporal": {"interval": [[t_start, None]]},
        },
        "cube:dimensions": {
            "x": {"type": "spatial", "axis": "x", "step": pixel_size},
            "y": {"type": "spatial", "axis": "y", "step": pixel_size},
            "time": {
                "type": "temporal",
                "step": "P1M",
                "extent": [t_start, t_end],
            },
            "spectral": {
                "type": "bands",
                "values": all_bands,
            },
        },
        "summaries": {
            "platform": ["landsat-8", "landsat-9", "sentinel-2a", "sentinel-2b"],
            "instruments": ["oli", "tirs", "msi"],
            "mgrs:tile_id": tiles,
            "hls:products": ["HLSL30", "HLSS30"],
            "hls:composite_method": "median",
            "hls:band_count": len(all_bands),
        },
        "links": [
            {"rel": "self", "href": "./collection.json"},
            *item_links,
        ],
    }

    collection_path = os.path.join(output_root, "collection.json")
    with open(collection_path, "w", encoding="utf-8") as f:
        json.dump(collection, f, indent=2, ensure_ascii=False)

    logger.info(
        "Collection written: %s (%d items, %d bands)",
        collection_path, len(df), len(all_bands),
    )
    return collection_path


# ---------------------------------------------------------------------------
# Rebuild from catalog
# ---------------------------------------------------------------------------

def rebuild_stac_from_catalog(output_root: str) -> None:
    """
    Rebuild all STAC Item JSONs and collection.json from catalog.parquet.

    Called by 'hlsgrits catalog rebuild' to resync STAC metadata after
    manual file changes or partial re-processing runs.

    Args:
        output_root: Root output directory containing catalog.parquet.
    """
    catalog_path = os.path.join(output_root, "catalog.parquet")
    if not os.path.exists(catalog_path):
        logger.warning("No catalog.parquet found at: %s", catalog_path)
        return

    df = pd.read_parquet(catalog_path)
    logger.info("Rebuilding %d STAC Items from catalog...", len(df))

    ok = 0
    for _, row in df.iterrows():
        try:
            write_stac_item(row.to_dict(), output_root)
            ok += 1
        except Exception as e:
            logger.warning(
                "Item failed for %s %s: %s",
                row.get("tile_id"), row.get("month"), e,
            )

    logger.info("STAC Items written: %d/%d", ok, len(df))
    write_stac_collection(df, output_root)

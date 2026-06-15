"""
STAC Collection builder for HLS-GRiTS-core.

Generates a global collection.json that aggregates all STAC Items
across all tiles and product types.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

import pandas as pd

from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)

STAC_VERSION = "1.1.0"
DATACUBE_EXTENSION_URI = "https://stac-extensions.github.io/datacube/v2.3.0/schema.json"
EO_EXTENSION_URI = "https://stac-extensions.github.io/eo/v1.1.0/schema.json"
PROCESSING_EXTENSION_URI = "https://stac-extensions.github.io/processing/v1.2.0/schema.json"


def compute_global_extent(catalog_df: pd.DataFrame) -> tuple[list, str, Optional[str]]:
    """
    Compute global bounding box and temporal extent from catalog.

    Args:
        catalog_df: Catalog DataFrame with columns: bbox (or spatial metadata), month/datetime.

    Returns:
        (global_bbox, start_datetime, end_datetime) where:
        - global_bbox: [west, south, east, north]
        - start_datetime: ISO 8601 string of earliest date
        - end_datetime: ISO 8601 string of latest date (or None)
    """
    if catalog_df.empty:
        return [-180, -90, 180, 90], None, None

    # Temporal extent from month or datetime column
    if "month" in catalog_df.columns:
        dates = pd.to_datetime(catalog_df["month"], errors="coerce")
    elif "datetime" in catalog_df.columns:
        dates = pd.to_datetime(catalog_df["datetime"], errors="coerce")
    else:
        dates = pd.Series([])

    dates_valid = dates.dropna()
    if not dates_valid.empty:
        start_datetime = dates_valid.min().strftime("%Y-%m-01T00:00:00Z")
        end_datetime = None  # Open-ended temporal extent
    else:
        start_datetime = None
        end_datetime = None

    # Global bounding box (simplified: use WGS84 bounds)
    global_bbox = [-180, -90, 180, 90]

    return global_bbox, start_datetime, end_datetime


def build_summaries(catalog_df: pd.DataFrame) -> dict:
    """
    Build STAC Collection summaries from catalog.

    Args:
        catalog_df: Catalog DataFrame.

    Returns:
        Summaries dict with unique values for key fields.
    """
    summaries = {}

    # Unique tiles
    if "tile_id" in catalog_df.columns:
        tiles = sorted(catalog_df["tile_id"].dropna().unique().tolist())
        summaries["mgrs:tile_id"] = tiles

    # Unique sensors
    if "sensor" in catalog_df.columns:
        sensors = sorted(catalog_df["sensor"].dropna().unique().tolist())
        if sensors:
            summaries["hlsgrits:sensor"] = sensors

    # Unique composite methods
    if "composite_method" in catalog_df.columns:
        methods = sorted(
            [m for m in catalog_df["composite_method"].dropna().unique().tolist() if m]
        )
        if methods:
            summaries["hlsgrits:composite_method"] = methods

    # Platform
    summaries["platform"] = ["landsat-8", "landsat-9", "sentinel-2a", "sentinel-2b"]

    # Instruments
    summaries["instruments"] = ["oli", "tirs", "msi"]

    # Products
    summaries["hls:products"] = ["HLSL30", "HLSS30"]

    return summaries


def collect_item_links(base_dir: str, catalog_df: pd.DataFrame) -> list[dict]:
    """
    Collect STAC Item links from catalog records.

    Args:
        base_dir: Base output directory.
        catalog_df: Catalog DataFrame with item_path column.

    Returns:
        List of STAC item link dicts.
    """
    links = []

    if "item_path" not in catalog_df.columns:
        logger.debug("No item_path column in catalog")
        return links

    for _, row in catalog_df.iterrows():
        item_path = row.get("item_path")
        if item_path:
            # item_path is relative to tile_dir, need to make it relative to output_root
            tile_id = row.get("tile_id")
            if tile_id:
                # Resolve the path
                href = f"./{tile_id}/{item_path}" if not item_path.startswith("./") else f"./{tile_id}/{item_path[2:]}"
                item_id = row.get("item_id") or item_path.replace(".json", "")
                links.append({
                    "rel": "item",
                    "href": href,
                    "type": "application/geo+json",
                    "title": str(item_id),
                })

    return links


def build_collection(
    catalog_df: pd.DataFrame,
    collection_id: str = "hls-grits-monthly",
    output_root: Optional[str] = None,
    config: Optional[dict] = None,
) -> dict:
    """
    Build a STAC Collection dict from catalog DataFrame.

    Args:
        catalog_df: Catalog DataFrame.
        collection_id: Collection ID (default: 'hls-grits-monthly').
        output_root: Output root directory (used for resolving item links).
        config: Optional config dict.

    Returns:
        STAC Collection dict (not yet written to disk).
    """
    global_bbox, start_datetime, end_datetime = compute_global_extent(catalog_df)
    summaries = build_summaries(catalog_df)
    item_links = collect_item_links(output_root or ".", catalog_df)

    # Determine title and description
    if "scenes" in collection_id:
        title = "HLS-GRiTS: Scene-Level Time Series"
        description = (
            "Scene-level harmonized Landsat 8/9 and Sentinel-2 optical imagery "
            "from NASA HLS v2.0, gridded to MGRS tiles at 30 m resolution. "
            "Individual acquisitions with cloud cover metadata."
        )
    else:
        title = "HLS-GRiTS: Monthly Composite Time Series"
        description = (
            "Monthly median composites of harmonized Landsat 8/9 and Sentinel-2 "
            "optical data from NASA HLS v2.0, gridded to MGRS tiles at 30 m. "
            "Cloud-masked with spectral indices."
        )

    # Pixel size (standard for HLS)
    pixel_size = 30.0
    if not catalog_df.empty and "transform" in catalog_df.columns:
        try:
            first_transform = catalog_df.iloc[0]["transform"]
            if isinstance(first_transform, (list, tuple)):
                pixel_size = abs(float(first_transform[0]))
        except Exception:
            pass

    collection = {
        "stac_version": STAC_VERSION,
        "stac_extensions": [DATACUBE_EXTENSION_URI, EO_EXTENSION_URI, PROCESSING_EXTENSION_URI],
        "type": "Collection",
        "id": collection_id,
        "title": title,
        "description": description,
        "license": "proprietary",
        "extent": {
            "spatial": {"bbox": [global_bbox]},
            "temporal": {"interval": [[start_datetime, end_datetime]]},
        },
        "cube:dimensions": {
            "x": {"type": "spatial", "axis": "x", "step": pixel_size},
            "y": {"type": "spatial", "axis": "y", "step": pixel_size},
            "time": {
                "type": "temporal",
                "step": "P1M" if "monthly" in collection_id else None,
                "extent": [start_datetime, end_datetime],
            },
        },
        "summaries": summaries,
        "links": [
            {"rel": "self", "href": "./collection.json"},
            *item_links,
        ],
    }

    return collection


def write_collection(
    catalog_df: pd.DataFrame,
    output_root: str,
    collection_id: str = "hls-grits-monthly",
    config: Optional[dict] = None,
) -> Optional[str]:
    """
    Write STAC Collection JSON to disk.

    Args:
        catalog_df: Catalog DataFrame.
        output_root: Output root directory.
        collection_id: Collection ID.
        config: Optional config dict.

    Returns:
        Path to written collection.json, or None on failure.
    """
    try:
        collection = build_collection(catalog_df, collection_id, output_root, config)
        collection_path = os.path.join(output_root, "collection.json")

        os.makedirs(output_root, exist_ok=True)
        with open(collection_path, "w", encoding="utf-8") as f:
            json.dump(collection, f, indent=2, ensure_ascii=False)

        logger.info("Collection written: %s (%d items)", collection_path, len(catalog_df))
        return collection_path

    except Exception as e:
        logger.error("Failed to write collection: %s", e)
        return None

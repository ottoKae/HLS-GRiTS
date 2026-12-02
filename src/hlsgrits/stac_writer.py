"""
STAC Item writer for HLS-GRiTS scenes and monthly composites.

Generates individual STAC 1.1.0 Item JSON files for:
- Per-scene acquisitions: {tile}/scenes/{granule_id}.json
- Per-month composites: {tile}/monthly/{tile}_{month}.json

Implements datacube, eo, and processing STAC extensions.
No external STAC library required — outputs are plain JSON.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

import pyproj

from hlsgrits.logger_config import get_logger
from hlsgrits.__version__ import __version__

logger = get_logger(__name__)

STAC_VERSION = "1.1.0"
DATACUBE_EXTENSION_URI = "https://stac-extensions.github.io/datacube/v2.3.0/schema.json"
EO_EXTENSION_URI = "https://stac-extensions.github.io/eo/v1.1.0/schema.json"
PROCESSING_EXTENSION_URI = "https://stac-extensions.github.io/processing/v1.2.0/schema.json"

# HLS band metadata (L30/S30 harmonized naming)
HLS_BAND_METADATA = {
    "B02": {"common_name": "blue", "center_wavelength": 0.482, "full_width_half_max": 0.060},
    "B03": {"common_name": "green", "center_wavelength": 0.561, "full_width_half_max": 0.057},
    "B04": {"common_name": "red", "center_wavelength": 0.655, "full_width_half_max": 0.038},
    "B05": {"common_name": "nir", "center_wavelength": 0.865, "full_width_half_max": 0.028},
    "B06": {"common_name": "swir16", "center_wavelength": 1.609, "full_width_half_max": 0.085},
    "B07": {"common_name": "swir22", "center_wavelength": 2.201, "full_width_half_max": 0.187},
    "B11": {"common_name": "thermal", "center_wavelength": 11.450, "full_width_half_max": 0.950},
}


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
    y_min = transform[5] + transform[4] * height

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


def _build_eo_bands(band_names: list[str]) -> list[dict]:
    """
    Build EO extension band objects from band names.

    Args:
        band_names: List of band names (e.g., ['B02', 'B03', 'B04', ...]).

    Returns:
        List of band dictionaries with eo:bands format.
    """
    bands = []
    for i, name in enumerate(band_names):
        if name in HLS_BAND_METADATA:
            meta = HLS_BAND_METADATA[name]
            bands.append({
                "name": name,
                "common_name": meta["common_name"],
                "center_wavelength": meta["center_wavelength"],
                "full_width_half_max": meta["full_width_half_max"],
            })
        else:
            # Generic band without wavelength metadata
            bands.append({"name": name})
    return bands


# ---------------------------------------------------------------------------
# STAC Item builders
# ---------------------------------------------------------------------------

def build_scene_stac_item(
    granule_id: str,
    tile_id: str,
    sensor: str,
    datetime_str: str,
    crs: str,
    transform: list,
    width: int,
    height: int,
    bands: list[str],
    cloud_cover: float,
    valid_pixel_pct: float,
    fmask_breakdown: dict[str, float] | None = None,
    config: dict | None = None,
) -> dict:
    """
    Build a STAC Item dict for a single HLS scene.

    Args:
        granule_id: Full HLS granule ID (e.g., HLS.L30.T46SEG.2025159T042017.v2.0).
        tile_id: MGRS tile ID (e.g., '46SEG').
        sensor: 'L30' or 'S30'.
        datetime_str: ISO 8601 datetime string.
        crs: CRS string (e.g., 'EPSG:32650').
        transform: Affine transform as [res_x, 0, ul_x, 0, -res_y, ul_y].
        width: Raster width in pixels.
        height: Raster height in pixels.
        bands: List of band names.
        cloud_cover: Cloud cover percentage (0-100).
        valid_pixel_pct: Clear pixel percentage after Fmask (0-100).
        fmask_breakdown: Dict with keys like 'fmask_clear_land', 'fmask_cloud', etc.
        config: Optional config dict for processing metadata.

    Returns:
        STAC Item dict (not yet written to disk).
    """
    bbox, geometry = _utm_extent_to_wgs84(transform, width, height, crs)

    x_min = transform[2]
    x_max = transform[2] + transform[0] * width
    y_max = transform[5]
    y_min = transform[5] + transform[4] * height
    pixel_size = abs(transform[0])
    epsg = _epsg_int(crs)

    # Platform and instrument mapping
    if sensor == "L30":
        platform = "landsat-8" if "L8" in granule_id else "landsat-9"
        instruments = ["oli", "tirs"]
        constellation = "landsat"
    else:  # S30
        platform = "sentinel-2a" if "S2A" in granule_id else "sentinel-2b"
        instruments = ["msi"]
        constellation = "sentinel-2"

    # Build properties
    properties = {
        "datetime": datetime_str,
        "platform": platform,
        "instruments": instruments,
        "constellation": constellation,
        "eo:cloud_cover": round(cloud_cover, 2),
        "hlsgrits:valid_pixel_pct": round(valid_pixel_pct, 2),
        "hlsgrits:sensor": sensor,
        "hlsgrits:tile_id": tile_id,
        "hlsgrits:grid_mode": "s1_aligned",
        "hlsgrits:grid_reference": "S1-GRiTS",
        "processing:level": "L2",
        "processing:software": {"hlsgrits": __version__},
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
                "step": None,
            },
        },
    }

    # Add Fmask breakdown if provided
    if fmask_breakdown:
        for key, value in fmask_breakdown.items():
            if key.startswith("fmask_"):
                properties[f"hlsgrits:{key}"] = round(value, 2)

    item = {
        "stac_version": STAC_VERSION,
        "stac_extensions": [DATACUBE_EXTENSION_URI, EO_EXTENSION_URI, PROCESSING_EXTENSION_URI],
        "type": "Feature",
        "id": granule_id,
        "geometry": geometry,
        "bbox": bbox,
        "properties": properties,
        "assets": {},
        "links": [],
    }

    return item


def build_monthly_stac_item(
    tile_id: str,
    month: str,
    crs: str,
    transform: list,
    width: int,
    height: int,
    bands: list[str],
    n_scenes: int,
    mean_cloud_cover: float,
    mean_valid_pct: float,
    composite_method: str = "median",
    sensors_used: list[str] | None = None,
    config: dict | None = None,
) -> dict:
    """
    Build a STAC Item dict for a monthly composite.

    Args:
        tile_id: MGRS tile ID.
        month: Month as 'YYYY-MM' string.
        crs: CRS string.
        transform: Affine transform.
        width: Raster width in pixels.
        height: Raster height in pixels.
        bands: List of band names.
        n_scenes: Number of scenes in composite.
        mean_cloud_cover: Average cloud cover percentage.
        mean_valid_pct: Average clear pixel percentage.
        composite_method: 'median', 'mean', or 'max_ndvi'.
        sensors_used: List of sensors (e.g., ['L30', 'S30']).
        config: Optional config dict.

    Returns:
        STAC Item dict (not yet written to disk).
    """
    if sensors_used is None:
        sensors_used = ["L30", "S30"]

    bbox, geometry = _utm_extent_to_wgs84(transform, width, height, crs)

    x_min = transform[2]
    x_max = transform[2] + transform[0] * width
    y_max = transform[5]
    y_min = transform[5] + transform[4] * height
    pixel_size = abs(transform[0])
    epsg = _epsg_int(crs)

    # Parse month to build datetime range
    year, month_num = month.split("-")
    start_datetime = f"{year}-{month_num}-01T00:00:00Z"
    # End of month (simplified: use next month minus 1 day)
    try:
        import calendar
        last_day = calendar.monthrange(int(year), int(month_num))[1]
        end_datetime = f"{year}-{month_num}-{last_day:02d}T23:59:59Z"
    except Exception:
        end_datetime = start_datetime  # Fallback

    item_id = f"{tile_id}_HLS_{month}_v1"

    properties = {
        "start_datetime": start_datetime,
        "end_datetime": end_datetime,
        "platform": "harmonized-landsat-sentinel-2",
        "instruments": ["oli", "tirs", "msi"],
        "constellation": "multi",
        "eo:cloud_cover": round(mean_cloud_cover, 2),
        "hlsgrits:valid_pixel_pct": round(mean_valid_pct, 2),
        "hlsgrits:tile_id": tile_id,
        "hlsgrits:n_scenes": n_scenes,
        "hlsgrits:composite_method": composite_method,
        "hlsgrits:mean_cloud_cover": round(mean_cloud_cover, 2),
        "hlsgrits:mean_valid_pct": round(mean_valid_pct, 2),
        "hlsgrits:sensors_used": sensors_used,
        "hlsgrits:n_l30": len([s for s in sensors_used if s == "L30"]) * n_scenes // len(sensors_used),
        "hlsgrits:n_s30": len([s for s in sensors_used if s == "S30"]) * n_scenes // len(sensors_used),
        "hlsgrits:grid_mode": "s1_aligned",
        "hlsgrits:grid_reference": "S1-GRiTS",
        "processing:level": "L3",
        "processing:software": {"hlsgrits": __version__},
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
                "extent": [start_datetime, end_datetime],
                "step": "P1M",
            },
        },
    }

    item = {
        "stac_version": STAC_VERSION,
        "stac_extensions": [DATACUBE_EXTENSION_URI, EO_EXTENSION_URI, PROCESSING_EXTENSION_URI],
        "type": "Feature",
        "id": item_id,
        "geometry": geometry,
        "bbox": bbox,
        "properties": properties,
        "assets": {},
        "links": [],
    }

    return item


# ---------------------------------------------------------------------------
# Asset management
# ---------------------------------------------------------------------------

def add_asset(
    item: dict,
    asset_id: str,
    href: str,
    asset_type: str,
    roles: list[str] | None = None,
    title: str | None = None,
    band_metadata: list[dict] | None = None,
) -> None:
    """
    Add or update an asset in a STAC Item.

    Args:
        item: STAC Item dict (modified in-place).
        asset_id: Asset key (e.g., 'zarr', 'cog', 'preview').
        href: Asset href (typically relative path).
        asset_type: Media type (e.g., 'application/vnd+zarr', 'image/tiff').
        roles: List of roles (e.g., ['data'], ['overview']).
        title: Optional asset title.
        band_metadata: Optional list of EO band objects.
    """
    if roles is None:
        roles = ["data"]

    asset = {
        "href": href,
        "type": asset_type,
        "roles": roles,
    }

    if title:
        asset["title"] = title

    if band_metadata:
        asset["eo:bands"] = band_metadata

    item["assets"][asset_id] = asset


def set_links(
    item: dict,
    self_href: str | None = None,
    collection_href: str | None = None,
    root_href: str | None = None,
) -> None:
    """
    Set standard STAC Item links.

    Args:
        item: STAC Item dict (modified in-place).
        self_href: Link to this STAC Item JSON.
        collection_href: Link to parent collection.json.
        root_href: Link to root collection (usually same as collection_href).
    """
    links = []

    if self_href:
        links.append({"rel": "self", "href": self_href})

    if collection_href:
        links.append({"rel": "collection", "href": collection_href})

    if root_href:
        links.append({"rel": "root", "href": root_href})

    item["links"] = links


# ---------------------------------------------------------------------------
# File I/O
# ---------------------------------------------------------------------------

def write_stac_item(item: dict, output_path: str | Path) -> str:
    """
    Write a STAC Item dict to JSON file.

    Args:
        item: STAC Item dict.
        output_path: Path to write JSON file to.

    Returns:
        Absolute path to written file.
    """
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(item, f, indent=2, ensure_ascii=False)

    logger.debug("STAC Item written: %s", output_path)
    return str(output_path)

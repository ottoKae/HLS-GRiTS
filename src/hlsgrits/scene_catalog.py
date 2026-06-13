"""
Scene catalog helpers module

Provides utilities for scene naming and directory structure management.
All scene metadata is stored in the canonical 34-column catalog.parquet
via canonical_catalog module functions (normalize_catalog_record, upsert_catalog).

This module focuses on scene file naming conventions and path construction only.
"""

from __future__ import annotations

from pathlib import Path

from hlsgrits.hls_search import HLSGranule
from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Scene naming and directory helpers
# ---------------------------------------------------------------------------

def granule_scene_subdir(granule: HLSGranule) -> str:
    """
    Return the subdirectory name for a single granule within
    scenes/{product}/.

    Format:  {YYYYMMDD}_T{HHMMSS}
    Example: 20240604_T153211

    The time part is extracted from the granule_id token:
        HLS.L30.T50SKE.2024156T153211.v2.0
                              ^^^^^^^
    """
    parts = granule.granule_id.split(".")
    # parts[3] = "2024156T153211"
    if len(parts) >= 4:
        time_token = parts[3]  # e.g. "2024156T153211"
        if "T" in time_token:
            _, time_part = time_token.split("T", 1)
            date_str = granule.date.strftime("%Y%m%d")
            return f"{date_str}_T{time_part}"
    return granule.date.strftime("%Y%m%d") + "_T000000"


def scene_cog_filename(tile_id: str, granule: HLSGranule, band: str) -> str:
    """
    Return the COG filename for one band of one granule.

    Format:  {TILE}_{L30|S30}_{YYYYMMDD}T{HHMMSS}_{BAND}.tif
    Example: 50SKE_L30_20240604T153211_B04.tif
    """
    product_short = "L30" if granule.product == "HLSL30" else "S30"
    subdir = granule_scene_subdir(granule)
    # subdir = "20240604_T153211" → date_time = "20240604T153211"
    date_time = subdir.replace("_T", "T").replace("_", "")
    return f"{tile_id}_{product_short}_{date_time}_{band}.tif"


def scene_multiband_filename(tile_id: str, granule: HLSGranule) -> str:
    """
    Return the multi-band COG filename for one granule (no band suffix).

    Format:  {TILE}_{L30|S30}_{YYYYMMDD}T{HHMMSS}.tif
    Example: 50SKE_L30_20240604T153211.tif
    """
    product_short = "L30" if granule.product == "HLSL30" else "S30"
    subdir = granule_scene_subdir(granule)
    date_time = subdir.replace("_T", "T").replace("_", "")
    return f"{tile_id}_{product_short}_{date_time}.tif"


def scene_directory(base_dir: Path, granule: HLSGranule) -> Path:
    """
    Return the full Path to the per-scene directory.

    Layout:  {base_dir}/{tile_id}/cog/

    Note: New layout uses flat COG directory instead of per-scene subdirectories.
    This function is maintained for backward compatibility with existing code
    that may reference per-scene paths, but COG files are stored in the flat
    cog/ directory instead.
    """
    # For reference/compatibility, return the tile COG directory
    return base_dir / granule.tile_id / "cog"

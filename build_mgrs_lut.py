"""
Script to build the MGRS grid parquet LUT for HLS-GRiTS-core.

Run with:
    py -3 build_mgrs_lut.py
    -- or --
    python build_mgrs_lut.py

Output: src/hlsgrits/data/mgrs_grid.parquet
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import mgrs as mgrs_lib
import numpy as np
import pandas as pd
from pyproj import CRS, Transformer

logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

# HLS tile dimensions: 3660 pixels × 30 m = 109 800 m per side
HLS_TILE_SIZE_M = 3660 * 30  # 109 800

OUTPUT_PATH = Path(__file__).parent / "src" / "hlsgrits" / "data" / "mgrs_grid.parquet"


def enumerate_all_mgrs_tiles() -> list[str]:
    """
    Enumerate all candidate MGRS 100-km tile IDs in UTM zones 1-60.

    Latitude bands: C-X (excluding I, O).
    100-km square columns: A-Z minus I, O.
    100-km square rows: A-V minus I, O.
    """
    lat_bands = [c for c in "CDEFGHJKLMNPQRSTUVWX"]         # 20 bands
    col_letters = [c for c in "ABCDEFGHJKLMNPQRSTUVWXYZ"]   # 24 columns (skip I, O)
    row_letters = [c for c in "ABCDEFGHJKLMNPQRSTUV"]        # 20 rows (skip I, O)

    tiles = []
    for zone in range(1, 61):
        for band in lat_bands:
            for col in col_letters:
                for row in row_letters:
                    tiles.append(f"{zone:02d}{band}{col}{row}")

    return tiles


def compute_tile_meta(
    tile_id: str,
    m: mgrs_lib.MGRS,
    wgs84_crs: CRS,
) -> dict | None:
    """
    Compute spatial metadata for one MGRS tile.

    Returns None (with a debug log) if the tile ID is invalid.
    """
    try:
        zone_num, hemi, easting, northing = m.MGRSToUTM(tile_id + "0000000000")
    except Exception:
        return None

    # Build UTM EPSG
    epsg = 32600 + zone_num if hemi == "N" else 32700 + zone_num

    try:
        utm_crs = CRS.from_epsg(epsg)
    except Exception:
        return None

    # Lower-left corner in UTM; upper-left = lower-left + tile height
    ll_e = float(easting)
    ll_n = float(northing)
    ul_e = ll_e
    ul_n = ll_n + HLS_TILE_SIZE_M

    # Four corners for WGS84 bounding box
    corners_e = [ll_e, ll_e + HLS_TILE_SIZE_M, ll_e + HLS_TILE_SIZE_M, ll_e]
    corners_n = [ll_n, ll_n,                    ul_n,                   ul_n]

    try:
        transformer = Transformer.from_crs(utm_crs, wgs84_crs, always_xy=True)
        lons, lats = transformer.transform(corners_e, corners_n)
    except Exception:
        return None

    # Sanity check: latitudes must stay within [-90, 90]
    if any(abs(lat) > 90 for lat in lats):
        return None

    return {
        "tile_id":     tile_id,
        "epsg":        epsg,
        "ul_easting":  ul_e,
        "ul_northing": ul_n,
        "min_lon":     float(np.min(lons)),
        "max_lon":     float(np.max(lons)),
        "min_lat":     float(np.min(lats)),
        "max_lat":     float(np.max(lats)),
    }


def build_lut() -> pd.DataFrame:
    t0 = time.time()

    candidates = enumerate_all_mgrs_tiles()
    logger.info("Total candidate tiles to process: %d", len(candidates))

    m = mgrs_lib.MGRS()
    wgs84_crs = CRS.from_epsg(4326)

    records = []
    skipped = 0

    for i, tile_id in enumerate(candidates):
        meta = compute_tile_meta(tile_id, m, wgs84_crs)
        if meta is None:
            skipped += 1
        else:
            records.append(meta)

        if (i + 1) % 10000 == 0:
            elapsed = time.time() - t0
            pct = (i + 1) / len(candidates) * 100
            logger.info(
                "Progress: %d/%d (%.1f%%) — valid: %d, skipped: %d — %.1f s",
                i + 1, len(candidates), pct, len(records), skipped, elapsed,
            )

    df = pd.DataFrame(records)
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(str(OUTPUT_PATH), index=False)

    elapsed = time.time() - t0
    logger.info(
        "MGRS LUT complete: %d valid tiles, %d skipped, written to %s (%.1f s)",
        len(df), skipped, OUTPUT_PATH, elapsed,
    )
    return df


if __name__ == "__main__":
    build_lut()

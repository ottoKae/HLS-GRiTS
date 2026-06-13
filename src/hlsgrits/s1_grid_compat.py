"""
S1-GRiTS CRS utilities for HLS alignment.

Copied from S1-GRiTS-core/src/s1grits/asf_io.py (lines 65-95) on 2026-06-10.
Source: S1-GRiTS-core commit [to be filled]

DO NOT modify unless S1-GRiTS-core is also updated.
This file is maintained in sync with S1-GRiTS-core to ensure pixel-perfect alignment.
"""

import re

# EPSG code bases for UTM zones
UTM_NORTH_BASE = 32600
UTM_SOUTH_BASE = 32700


def _mgrs_to_utm_epsg(mgrs_tile_id: str) -> str:
    """
    Extract UTM EPSG code from MGRS tile ID.

    MGRS tiles are based on UTM zones. Each MGRS tile ID encodes the UTM zone
    and hemisphere information in its first characters.

    Args:
        mgrs_tile_id: MGRS tile identifier (e.g., '46SEG', '17MPV', '50RKV')

    Returns:
        EPSG code string for the corresponding UTM zone (e.g., 'EPSG:32646')

    Raises:
        ValueError: If MGRS tile ID format is invalid

    Example:
        >>> _mgrs_to_utm_epsg("46SEG")
        'EPSG:32646'
        >>> _mgrs_to_utm_epsg("17MPU")
        'EPSG:32617'

    Notes:
        - Zone number: 1-60 (from tile ID first 1-2 digits)
        - Latitude bands C-M: Southern hemisphere (EPSG:327xx)
        - Latitude bands N-X: Northern hemisphere (EPSG:326xx)
        - Band 'S' > 'N' alphabetically → Northern hemisphere
    """
    match = re.match(r'^(\d{1,2})([C-HJ-NP-X])', mgrs_tile_id.upper())
    if not match:
        raise ValueError(
            f"Invalid MGRS tile ID format: {mgrs_tile_id}\n"
            f"Expected format: <zone><band><grid>, e.g., '46SEG', '17MPV'\n"
            f"Zone: 1-60, Band: C-H,J-N,P-X (excluding I,O)"
        )

    zone_num = int(match.group(1))
    lat_band = match.group(2)

    if not (1 <= zone_num <= 60):
        raise ValueError(
            f"Invalid UTM zone number: {zone_num} (must be 1-60)\n"
            f"Tile ID: {mgrs_tile_id}"
        )

    # Latitude bands C-M: Southern hemisphere (EPSG:327xx)
    # Latitude bands N-X: Northern hemisphere (EPSG:326xx)
    if lat_band < 'N':
        epsg_code = UTM_SOUTH_BASE + zone_num
    else:
        epsg_code = UTM_NORTH_BASE + zone_num

    return f"EPSG:{epsg_code}"

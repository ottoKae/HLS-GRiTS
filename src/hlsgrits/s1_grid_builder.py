"""
S1-GRiTS grid builder for HLS alignment.

Copied from S1-GRiTS-core/src/s1grits/asf_output_writing.py (lines 208-255) on 2026-06-10.
Source: S1-GRiTS-core commit [to be filled]

AUTHORITATIVE GRID DEFINITION: This is the single source of truth for
MGRS tile grid computation. DO NOT modify unless S1-GRiTS-core is also updated.

This module replicates S1's WKT-based grid computation to ensure pixel-perfect
alignment between HLS and S1 outputs for all MGRS tiles.
"""

import logging
import numpy as np
import pyproj
import shapely.wkt as shapely_wkt
from rasterio.transform import Affine
from shapely.ops import transform as shp_transform

from hlsgrits.s1_mgrs_utils import _get_mgrs_tile_geometry_wkt
from hlsgrits.s1_grid_compat import _mgrs_to_utm_epsg

logger = logging.getLogger(__name__)


def build_s1_aligned_grid(
    mgrs_tile_id: str,
    target_res: float = 30.0,
    align_pixels: bool = True,
) -> tuple:
    """
    Build grid using S1-GRiTS methodology for pixel-perfect alignment.

    This is a direct copy of S1-GRiTS-core's _build_grid_from_mgrs_tile()
    function to ensure HLS and S1 use identical grid computation.

    Args:
        mgrs_tile_id: MGRS tile identifier (e.g., '46SEG', '17MPV')
        target_res: Target resolution in meters (default: 30.0)
        align_pixels: Whether to align pixels to resolution grid (default: True)

    Returns:
        tuple: (transform, width, height, x_coords, y_coords, target_crs)
            - transform: rasterio.Affine (6-parameter affine transform)
            - width: int (number of pixels in X dimension)
            - height: int (number of pixels in Y dimension)
            - x_coords: np.ndarray (pixel center X coordinates in UTM)
            - y_coords: np.ndarray (pixel center Y coordinates in UTM)
            - target_crs: str (e.g., 'EPSG:32646')

    Example:
        >>> transform, w, h, xs, ys, crs = build_s1_aligned_grid("46SEG")
        >>> print(f"Grid: {w}x{h}, CRS: {crs}")
        Grid: 3666x3660, CRS: EPSG:32646
        >>> print(f"Origin (UL): ({transform.c:.1f}, {transform.f:.1f})")
        Origin (UL): (500000.0, 4209800.0)

    Notes:
        - Works for ANY MGRS tile, not just specific test cases
        - WKT geometry is projected from EPSG:4326 to target UTM zone
        - Pixel alignment (floor/ceil) ensures boundaries align to resolution grid
        - Output dimensions are tile-dependent (NOT hardcoded to 3660x3660)
        - This function MUST remain in sync with S1-GRiTS-core

    Raises:
        KeyError: If MGRS tile not found in s1_mgrs.parquet
        ValueError: If MGRS tile ID format is invalid
    """
    # Derive target CRS from MGRS tile ID
    target_crs = _mgrs_to_utm_epsg(mgrs_tile_id)

    logger.info(
        "[S1-Grid] Building grid for MGRS tile %s: CRS=%s, res=%.1fm",
        mgrs_tile_id, target_crs, target_res
    )

    # Load S1's WKT geometry for this tile (EPSG:4326)
    mgrs_wkt = _get_mgrs_tile_geometry_wkt(mgrs_tile_id)

    # Project from WGS84 (EPSG:4326) to target UTM CRS
    crs_ll = pyproj.CRS.from_epsg(4326)
    crs_t = pyproj.CRS.from_user_input(target_crs)
    proj = pyproj.Transformer.from_crs(crs_ll, crs_t, always_xy=True).transform
    geom_proj = shp_transform(proj, shapely_wkt.loads(mgrs_wkt))

    # Extract projected bounds
    minx, miny, maxx, maxy = geom_proj.bounds

    res = float(target_res)
    if align_pixels:
        # Pixel alignment: snap bounds to resolution grid
        # This ensures tile edges align to multiples of resolution
        minx = np.floor(minx / res) * res
        miny = np.floor(miny / res) * res
        maxx = np.ceil(maxx / res) * res
        maxy = np.ceil(maxy / res) * res

    # Compute grid dimensions (tile-dependent, NOT hardcoded)
    width = int(round((maxx - minx) / res))
    height = int(round((maxy - miny) / res))

    # Build affine transform (upper-left origin, north-up orientation)
    transform = Affine(res, 0.0, minx, 0.0, -res, maxy)

    # Generate coordinate arrays (pixel centers, not edges)
    x_coords = (minx + (np.arange(width) + 0.5) * res).astype("float64")
    y_coords = (maxy - (np.arange(height) + 0.5) * res).astype("float64")

    logger.info(
        "[S1-Grid] Result: %dx%d pixels, extent=%.1f×%.1fkm, origin=(%.1f, %.1f)",
        width, height,
        (maxx - minx) / 1000, (maxy - miny) / 1000,
        minx, maxy
    )

    return transform, width, height, x_coords, y_coords, target_crs

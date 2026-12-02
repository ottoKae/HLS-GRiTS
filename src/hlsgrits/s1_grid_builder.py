"""Legacy S1-style grid construction, maintained independently in HLS-GRiTS.

Imported from S1-GRiTS asf_output_writing.py; the preserved import is HLS-GRiTS
commit 38c2f6ab5e9ed6803d01aa76642e7a67c2921cfa. See docs/provenance.md.
Matching this grid requires checking the actual product coordinates.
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
    Build a grid using the retained S1-GRiTS footprint projection method.

    Adapted from S1-GRiTS's _build_grid_from_mgrs_tile(); verify actual
    product coordinates before combining outputs from different workflows.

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
        Grid: 3661x3661, CRS: EPSG:32646
        >>> print(f"Origin (UL): ({transform.c:.1f}, {transform.f:.1f})")
        Origin (UL): (499950.0, 4200000.0)

    Notes:
        - Works for ANY MGRS tile, not just specific test cases
        - WKT geometry is projected from EPSG:4326 to target UTM zone
        - Pixel alignment (floor/ceil) ensures boundaries align to resolution grid
        - Output dimensions are tile-dependent (NOT hardcoded to 3660x3660)
        - Source and maintenance policy are recorded in docs/provenance.md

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

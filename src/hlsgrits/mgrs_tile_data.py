"""
MGRS tile geometry utilities

Provides tile lookup functions for the MGRS (Military Grid Reference System) grid
used by HLS products. Tile metadata is served from a pre-built parquet LUT bundled
with the package. If the LUT is absent, a lightweight fallback using the `mgrs`
and `pyproj` libraries is used to compute the required values on-the-fly.

Parquet LUT columns:
    tile_id      - MGRS 5-character ID (e.g. "50SKE")
    epsg         - UTM EPSG code (e.g. 32650)
    ul_easting   - Upper-left corner easting  (UTM metres, pixel-outer edge)
    ul_northing  - Upper-left corner northing (UTM metres, pixel-outer edge)
    min_lon      - Bounding box west  (WGS84 degrees)
    max_lon      - Bounding box east  (WGS84 degrees)
    min_lat      - Bounding box south (WGS84 degrees)
    max_lat      - Bounding box north (WGS84 degrees)
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)

# HLS tile size: 3660 × 3660 pixels at 30 m → 109 800 m per side
HLS_TILE_SIZE_M: int = 3660 * 30   # 109 800 m
HLS_PIXEL_SIZE_M: float = 30.0

_LUT_PATH = Path(__file__).parent / "data" / "mgrs_grid.parquet"

# Authoritative MGRS land grid with true tile polygons (EPSG:4326), shared with
# S1-GRiTS-core. Used for accurate WKT-based tile detection. Columns:
#   mgrs_tile_id, utm_epsg, utm_wkt, geometry (Polygon/MultiPolygon, WGS84)
_S1_MGRS_PATH = Path(__file__).parent / "data" / "s1_mgrs.parquet"


# ---------------------------------------------------------------------------
# LUT loading
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _load_lut() -> pd.DataFrame:
    """
    Load the MGRS grid parquet LUT.

    Returns a DataFrame indexed by 'tile_id'. Falls back gracefully when the
    LUT file is absent (the on-demand lookup functions still work via mgrs +
    pyproj but will be slower).
    """
    if _LUT_PATH.exists():
        df = pd.read_parquet(_LUT_PATH)
        df = df.set_index("tile_id")
        logger.debug("MGRS LUT loaded: %d tiles", len(df))
        return df

    logger.warning(
        "MGRS grid LUT not found at %s. "
        "Tile lookups will fall back to on-demand computation via mgrs/pyproj.",
        _LUT_PATH,
    )
    return pd.DataFrame()   # empty → triggers on-demand fallback


# ---------------------------------------------------------------------------
# On-demand fallback helpers
# ---------------------------------------------------------------------------

def _compute_tile_meta(tile_id: str) -> dict:
    """
    Compute spatial metadata for a single MGRS tile using the `mgrs` library.

    The MGRS tile lower-left corner is obtained by converting the 100 km grid
    reference to UTM, then the upper-left is derived by adding the tile extent.

    Args:
        tile_id: Five-character MGRS tile ID (e.g. "50SKE")

    Returns:
        dict with keys: epsg, ul_easting, ul_northing,
                        min_lon, max_lon, min_lat, max_lat
    """
    import mgrs as mgrs_lib
    from pyproj import CRS, Transformer

    m = mgrs_lib.MGRS()

    # Convert tile centre (using 55 km offset into the 100 km grid square)
    # to get the UTM zone and hemisphere
    # Tile lower-left = zone + band + 100km square + "00000 00000" (SW corner)
    # mgrs.MGRSToUTM requires the full MGRS string; for a tile we use the
    # 5-char tile ID padded to 100-km precision.
    try:
        zone_num, hemi, easting, northing = m.MGRSToUTM(tile_id + "0000000000")
    except Exception as e:
        raise ValueError(f"Cannot convert MGRS tile '{tile_id}' to UTM: {e}") from e

    # Build UTM CRS
    if hemi == "N":
        epsg = 32600 + zone_num
    else:
        epsg = 32700 + zone_num

    utm_crs = CRS.from_epsg(epsg)
    wgs84_crs = CRS.from_epsg(4326)

    # Lower-left corner of the 100 km grid square
    ll_e = easting
    ll_n = northing

    # HLS tiles align to the 100 km MGRS grid: ul = ll + tile_height
    ul_e = ll_e
    ul_n = ll_n + HLS_TILE_SIZE_M

    # Bounding box in WGS84
    transformer = Transformer.from_crs(utm_crs, wgs84_crs, always_xy=True)
    corners_e = [ll_e, ll_e + HLS_TILE_SIZE_M,
                 ll_e + HLS_TILE_SIZE_M, ll_e]
    corners_n = [ll_n, ll_n, ul_n, ul_n]
    lons, lats = transformer.transform(corners_e, corners_n)

    return {
        "epsg": epsg,
        "ul_easting": ul_e,
        "ul_northing": ul_n,
        "min_lon": float(np.min(lons)),
        "max_lon": float(np.max(lons)),
        "min_lat": float(np.min(lats)),
        "max_lat": float(np.max(lats)),
    }


def _get_tile_row(tile_id: str) -> dict:
    """
    Get metadata row for a tile, using LUT if available, on-demand otherwise.
    """
    lut = _load_lut()
    if not lut.empty and tile_id in lut.index:
        return lut.loc[tile_id].to_dict()

    # Fallback: compute on-the-fly
    logger.debug("Computing metadata on-demand for tile %s", tile_id)
    return _compute_tile_meta(tile_id)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def tile_bbox_wgs84(tile_id: str) -> tuple[float, float, float, float]:
    """
    Return WGS84 bounding box for an MGRS tile.

    Args:
        tile_id: Five-character MGRS tile ID (e.g. "50SKE")

    Returns:
        (min_lon, min_lat, max_lon, max_lat) in decimal degrees
    """
    meta = _get_tile_row(tile_id)
    return (
        meta["min_lon"],
        meta["min_lat"],
        meta["max_lon"],
        meta["max_lat"],
    )


def tile_utm_epsg(tile_id: str) -> int:
    """
    Return UTM EPSG code for an MGRS tile.

    Args:
        tile_id: Five-character MGRS tile ID (e.g. "50SKE")

    Returns:
        EPSG integer (e.g. 32650 for UTM zone 50N)
    """
    return int(_get_tile_row(tile_id)["epsg"])


def tile_affine_transform(tile_id: str, res: float = HLS_PIXEL_SIZE_M):
    """
    Return rasterio Affine transform for the upper-left corner of an MGRS tile.

    The transform maps pixel (col=0, row=0) to the upper-left outer edge
    of the tile, consistent with the HLS product specification.

    Args:
        tile_id: Five-character MGRS tile ID (e.g. "50SKE")
        res: Pixel size in metres (default 30.0 for HLS)

    Returns:
        affine.Affine transform object
    """
    from affine import Affine

    meta = _get_tile_row(tile_id)
    ul_x = meta["ul_easting"]
    ul_y = meta["ul_northing"]
    return Affine(res, 0.0, ul_x, 0.0, -res, ul_y)


def tile_ul_coords(tile_id: str) -> tuple[float, float]:
    """
    Return upper-left corner coordinates (easting, northing) in UTM metres.

    Args:
        tile_id: Five-character MGRS tile ID

    Returns:
        (ul_easting, ul_northing) in UTM metres
    """
    meta = _get_tile_row(tile_id)
    return float(meta["ul_easting"]), float(meta["ul_northing"])


@lru_cache(maxsize=1)
def _load_s1_mgrs_index():
    """
    Build a spatial index over the authoritative MGRS land grid.

    Reads s1_mgrs.parquet (a GeoParquet with WKB geometries) using pyarrow and
    shapely directly — deliberately avoiding geopandas, whose import is very
    slow (10+ s, far worse on Windows/conda cold starts) and unnecessary here.

    Returns:
        (shapely.STRtree, list[str] tile_ids) aligned by index, or None if the
        file or required libraries are unavailable.
    """
    if not _S1_MGRS_PATH.exists():
        return None
    try:
        import pyarrow.parquet as pq
        from shapely import from_wkb, STRtree
    except ImportError:
        logger.warning(
            "pyarrow/shapely unavailable; falling back to bounding-box WKT tile "
            "detection (less accurate)."
        )
        return None

    tbl = pq.read_table(str(_S1_MGRS_PATH), columns=["mgrs_tile_id", "geometry"])
    tile_ids = [str(x) for x in tbl.column("mgrs_tile_id").to_pylist()]
    geoms = from_wkb(tbl.column("geometry").to_pylist())
    tree = STRtree(geoms)
    logger.debug("S1 MGRS spatial index built: %d tiles (true polygons)", len(tile_ids))
    return tree, tile_ids


def _get_tiles_for_wkt_bbox(wkt_str: str) -> list[str]:
    """
    Legacy bounding-box WKT tile detection over the enumerated mgrs_grid LUT.

    Kept as a fallback only. This OVER-INCLUDES tiles because MGRS squares
    become skewed quadrilaterals in lon/lat and their bounding boxes overlap
    neighbours. Prefer get_tiles_for_wkt(), which uses true tile polygons.
    """
    from shapely import wkt as shapely_wkt
    from shapely.geometry import box

    lut = _load_lut()
    if lut.empty:
        logger.error(
            "MGRS grid LUT is required for WKT-based tile detection but was not found at %s. "
            "Generate it once by calling: python -c \"from hlsgrits.mgrs_tile_data import build_mgrs_lut; build_mgrs_lut()\" "
            "Or specify tiles manually via 'roi.manual_mgrs_tiles' in the config to skip LUT lookup.",
            _LUT_PATH,
        )
        return []

    try:
        roi = shapely_wkt.loads(wkt_str)
    except Exception as e:
        raise ValueError(f"Invalid WKT geometry: {e}") from e

    matching = []
    for tile_id, row in lut.iterrows():
        tile_box = box(row["min_lon"], row["min_lat"], row["max_lon"], row["max_lat"])
        if roi.intersects(tile_box):
            matching.append(tile_id)

    return sorted(matching)


def get_tiles_for_wkt(wkt_str: str) -> list[str]:
    """
    Return MGRS tile IDs whose true footprint intersects a WKT polygon.

    Uses the authoritative MGRS land grid (s1_mgrs.parquet), which stores the
    real tile polygons in EPSG:4326. This is accurate because it intersects the
    actual (skewed) tile geometry rather than its lon/lat bounding box.

    If the authoritative grid (or geopandas) is unavailable, falls back to the
    legacy bounding-box method over mgrs_grid.parquet, which over-includes tiles.

    Args:
        wkt_str: WKT polygon string in EPSG:4326

    Returns:
        Sorted list of intersecting MGRS tile IDs
    """
    from shapely import wkt as shapely_wkt

    try:
        roi = shapely_wkt.loads(wkt_str)
    except Exception as e:
        raise ValueError(f"Invalid WKT geometry: {e}") from e

    index = _load_s1_mgrs_index()
    if index is None:
        logger.warning(
            "Authoritative MGRS grid (%s) unavailable; using legacy bounding-box "
            "tile detection, which may over-include tiles.",
            _S1_MGRS_PATH,
        )
        matching = _get_tiles_for_wkt_bbox(wkt_str)
        logger.info("Found %d MGRS tiles intersecting WKT region (bbox fallback)", len(matching))
        return matching

    # STRtree.query with predicate="intersects" applies the exact geometry
    # predicate (not just bounding boxes), so no second filtering pass is needed.
    tree, tile_ids = index
    candidate_idx = tree.query(roi, predicate="intersects")
    matching = sorted({tile_ids[i] for i in candidate_idx})
    logger.info("Found %d MGRS tiles intersecting WKT region", len(matching))
    return matching


def build_mgrs_lut(
    output_path: Optional[Path] = None,
    tile_ids: Optional[list[str]] = None,
) -> pd.DataFrame:
    """
    Build (or rebuild) the MGRS grid parquet LUT.

    This function can be used to generate the bundled parquet file from scratch
    using the `mgrs` and `pyproj` libraries. It is normally called once after
    package installation:

        python -c "from hlsgrits.mgrs_tile_data import build_mgrs_lut; build_mgrs_lut()"

    Args:
        output_path: Where to write the parquet file.
            Defaults to the bundled data path (src/hlsgrits/data/mgrs_grid.parquet).
        tile_ids: Optional list of tile IDs to include. If None, generates the
            full global MGRS grid (all UTM zones, all 100 km tiles).

    Returns:
        DataFrame with tile metadata.

    Note:
        Generating the full global grid (~60 000 tiles) takes several minutes.
        For development/testing, pass a short list of tile_ids.
    """
    import mgrs as mgrs_lib
    from pyproj import Transformer, CRS

    if output_path is None:
        output_path = _LUT_PATH
        output_path.parent.mkdir(parents=True, exist_ok=True)

    if tile_ids is None:
        tile_ids = _enumerate_all_mgrs_tiles()
        logger.info("Generating full MGRS LUT for %d tiles...", len(tile_ids))
    else:
        logger.info("Generating MGRS LUT for %d specified tiles...", len(tile_ids))

    records = []
    m = mgrs_lib.MGRS()
    wgs84 = CRS.from_epsg(4326)

    for tile_id in tile_ids:
        try:
            meta = _compute_tile_meta(tile_id)
            records.append({"tile_id": tile_id, **meta})
        except Exception as e:
            logger.warning("Skipping tile %s: %s", tile_id, e)

    df = pd.DataFrame(records)
    df.to_parquet(str(output_path), index=False)
    logger.info("MGRS LUT written: %s (%d tiles)", output_path, len(df))
    return df


def _enumerate_all_mgrs_tiles() -> list[str]:
    """
    Enumerate all valid MGRS 100-km tile IDs in the UTM grid zones 1–60.

    MGRS latitude bands: C–X (excluding I and O), 8 degrees each.
    100-km grid square letters: columns A–Z (skip I,O), rows A–V (skip I,O).
    """
    # Latitude band letters (C to X, excluding I and O)
    lat_bands = [c for c in "CDEFGHJKLMNPQRSTUVWX"]

    # 100 km square column letters (A–H, J–N, P–Z) — 8 per zone
    col_letters = [c for c in "ABCDEFGHJKLMNPQRSTUVWXYZ" if c not in "IO"]
    # Only 8 columns fit in each UTM zone; the set cycles with zone parity
    # This is an approximation — actual valid squares depend on zone and band.
    # We enumerate all zone/band/square combos; invalid ones are filtered by
    # the mgrs library when _compute_tile_meta is called.

    tiles = []
    for zone in range(1, 61):
        for band in lat_bands:
            for col in col_letters:
                for row in [c for c in "ABCDEFGHJKLMNPQRSTUV" if c not in "IO"]:
                    tiles.append(f"{zone:02d}{band}{col}{row}")

    return tiles


# ---------------------------------------------------------------------------
# Authoritative HLS grid (from the bundled MGRS/S2 tile footprints)
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _load_utm_footprints() -> dict[str, tuple[int, str]]:
    """Map ``tile_id -> (utm_epsg, utm_wkt)`` from the bundled tile grid.

    ``data/s1_mgrs.parquet`` carries, for every land tile, both the WGS84
    ``geometry`` and the tile footprint already projected into its UTM zone
    (``utm_wkt``). The UTM footprint is the authoritative HLS/Sentinel-2 tile
    extent — 109 800 m square, origin on the 10 m lattice — so it is the correct
    basis for the HLS output grid.

    Read with pyarrow only (no geopandas): the import cost of geopandas is
    seconds, and nothing here needs it.
    """
    if not _S1_MGRS_PATH.exists():
        return {}
    import pyarrow.parquet as pq

    tbl = pq.read_table(
        str(_S1_MGRS_PATH), columns=["mgrs_tile_id", "utm_epsg", "utm_wkt"]
    )
    ids = tbl.column("mgrs_tile_id").to_pylist()
    epsgs = tbl.column("utm_epsg").to_pylist()
    wkts = tbl.column("utm_wkt").to_pylist()
    return {
        str(t): (int(e), str(w))
        for t, e, w in zip(ids, epsgs, wkts)
        if t is not None and e is not None and w is not None
    }


def build_hls_authoritative_grid(
    mgrs_tile_id: str,
    target_res: float = HLS_PIXEL_SIZE_M,
) -> tuple:
    """Build the authoritative HLS grid for an MGRS tile.

    Unlike :func:`build_hls_native_grid`, which derives the origin from
    :func:`tile_affine_transform` (and therefore from the ``mgrs`` library's
    100 km grid-square corner when the optional ``mgrs_grid.parquet`` LUT is not
    bundled), this reads the real tile footprint from the bundled
    ``data/s1_mgrs.parquet`` ``utm_wkt`` column. That footprint is the same one
    HLS granules are delivered on, so the grid returned here matches the
    coordinates inside the downloaded COGs.

    The distinction matters: for tile ``46SEG`` the LUT-less fallback yields
    origin ``(500000, 4209800)`` whereas the true HLS origin is
    ``(499980, 4200000)`` — off by ``(+20 m, +9800 m)``. Catalog records built
    from the fallback therefore carried a ``grid_id`` that did not match the
    Zarr store written from the granule's own georeferencing.

    Args:
        mgrs_tile_id: MGRS tile id, e.g. ``"46SEG"``.
        target_res: Pixel size in metres (default 30).

    Returns:
        ``(transform, width, height, x_coords, y_coords, crs)`` — the same tuple
        shape as :func:`build_hls_native_grid` and
        ``s1_grid_builder.build_s1_aligned_grid``.

    Raises:
        KeyError: When the tile is absent from the bundled tile grid.
    """
    from rasterio.transform import Affine
    from shapely import wkt as _swkt

    footprints = _load_utm_footprints()
    entry = footprints.get(str(mgrs_tile_id).upper())
    if entry is None:
        raise KeyError(
            f"MGRS tile {mgrs_tile_id!r} not found in {_S1_MGRS_PATH.name}. "
            f"The authoritative HLS grid can only be derived for tiles present "
            f"in the bundled tile grid ({len(footprints)} tiles)."
        )
    epsg, utm_wkt = entry
    crs = f"EPSG:{epsg}"

    min_x, min_y, max_x, max_y = _swkt.loads(utm_wkt).bounds
    res = float(target_res)
    width = int(round((max_x - min_x) / res))
    height = int(round((max_y - min_y) / res))

    transform = Affine(res, 0.0, float(min_x), 0.0, -res, float(max_y))
    x_coords = (min_x + (np.arange(width) + 0.5) * res).astype("float64")
    y_coords = (max_y - (np.arange(height) + 0.5) * res).astype("float64")
    return transform, width, height, x_coords, y_coords, crs


def hls_grid_spec(mgrs_tile_id: str, target_res: float = HLS_PIXEL_SIZE_M):
    """The authoritative HLS grid as a :class:`~hlsgrits.cube_contract.GridSpec`."""
    from hlsgrits.cube_contract import GridSpec

    transform, width, height, _xs, _ys, crs = build_hls_authoritative_grid(
        mgrs_tile_id, target_res=target_res
    )
    return GridSpec(
        crs=crs,
        transform=tuple(float(v) for v in list(transform)[:6]),
        width=width,
        height=height,
        tile_id=str(mgrs_tile_id).upper(),
    )


def s1_reference_grid_spec(mgrs_tile_id: str, target_res: float = HLS_PIXEL_SIZE_M):
    """The grid S1-GRiTS would build for this tile, as a ``GridSpec``.

    Reprojects the tile's WGS84 footprint into its UTM zone and snaps the bounds
    outwards to multiples of ``target_res`` — S1-GRiTS's
    ``_build_grid_from_geoms`` / ``_expand_grid_to_tile_bounds`` rule.

    This is a *prediction*, useful for reporting expected alignment before any
    S1 data exists. When real S1 data is available its catalog record is
    authoritative, because S1's grid may be a burst union larger than the tile.
    """
    import pyproj
    from shapely import from_wkb
    from shapely.ops import transform as shp_transform
    from hlsgrits.cube_contract import GridSpec

    if not _S1_MGRS_PATH.exists():
        raise FileNotFoundError(f"tile grid not bundled: {_S1_MGRS_PATH}")

    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    tbl = pq.read_table(
        str(_S1_MGRS_PATH), columns=["mgrs_tile_id", "utm_epsg", "geometry"]
    )
    tid = str(mgrs_tile_id).upper()
    mask = pc.equal(tbl.column("mgrs_tile_id"), tid)
    sub = tbl.filter(mask)
    if sub.num_rows == 0:
        raise KeyError(f"MGRS tile {mgrs_tile_id!r} not found in {_S1_MGRS_PATH.name}")

    epsg = int(sub.column("utm_epsg")[0].as_py())
    geom = from_wkb(sub.column("geometry")[0].as_py())
    crs = f"EPSG:{epsg}"

    proj = pyproj.Transformer.from_crs(
        pyproj.CRS.from_epsg(4326), pyproj.CRS.from_user_input(crs), always_xy=True
    ).transform
    min_x, min_y, max_x, max_y = shp_transform(proj, geom).bounds

    res = float(target_res)
    min_x = float(np.floor(min_x / res) * res)
    min_y = float(np.floor(min_y / res) * res)
    max_x = float(np.ceil(max_x / res) * res)
    max_y = float(np.ceil(max_y / res) * res)

    return GridSpec(
        crs=crs,
        transform=(res, 0.0, min_x, 0.0, -res, max_y),
        width=int(round((max_x - min_x) / res)),
        height=int(round((max_y - min_y) / res)),
        tile_id=tid,
    )


# ---------------------------------------------------------------------------
# HLS Native Grid (3660×3660) - No S1 Alignment
# ---------------------------------------------------------------------------

def build_hls_native_grid(
    mgrs_tile_id: str,
    target_res: float = 30.0,
) -> tuple:
    """
    Build HLS native grid (fixed 3660×3660) for any MGRS tile.
    
    This function returns grid parameters for HLS data in its native
    resolution without any S1 grid alignment. All HLS tiles are
    standardized to 3660×3660 pixels at 30m resolution.
    
    Args:
        mgrs_tile_id: MGRS tile identifier (e.g., '46SEG')
        target_res: Target resolution in meters (default: 30.0)
    
    Returns:
        tuple: (transform, width, height, x_coords, y_coords, target_crs)
            - transform: rasterio.Affine (6-parameter affine transform)
            - width: int (always 3660)
            - height: int (always 3660)
            - x_coords: np.ndarray (pixel center X coordinates in UTM)
            - y_coords: np.ndarray (pixel center Y coordinates in UTM)
            - target_crs: str (e.g., 'EPSG:32646')
    
    Note:
        HLS products from NASA LP DAAC are delivered as 3660×3660 pixels
        covering 109,800m × 109,800m. This is a fixed standard across all
        MGRS tiles. The transform origin is computed from the tile's
        southwest corner in UTM coordinates.
    
    Example:
        >>> transform, w, h, xs, ys, crs = build_hls_native_grid("46SEG")
        >>> print(f"Grid: {w}×{h}, CRS: {crs}")
        Grid: 3660×3660, CRS: EPSG:32646
    """
    import numpy as np
    from rasterio.transform import Affine
    
    # HLS standard dimensions
    HLS_WIDTH = 3660
    HLS_HEIGHT = 3660
    
    # Get tile's UTM CRS
    utm_epsg = tile_utm_epsg(mgrs_tile_id)
    target_crs = f"EPSG:{utm_epsg}"
    
    # Get tile's affine transform (from HLS native grid LUT)
    # This gives us the proper UL corner coordinates
    transform = tile_affine_transform(mgrs_tile_id)
    
    # Extract origin coordinates
    ul_x = transform.c  # Upper-left X (easting)
    ul_y = transform.f  # Upper-left Y (northing)
    
    # Build affine transform for HLS native grid
    # Format: Affine(res_x, 0, ul_x, 0, -res_y, ul_y)
    hls_transform = Affine(
        target_res, 0.0, ul_x,
        0.0, -target_res, ul_y
    )
    
    # Generate pixel center coordinates
    # X: easting values (left to right)
    x_coords = (ul_x + (np.arange(HLS_WIDTH) + 0.5) * target_res).astype("float64")
    
    # Y: northing values (top to bottom, decreasing)
    y_coords = (ul_y - (np.arange(HLS_HEIGHT) + 0.5) * target_res).astype("float64")
    
    return hls_transform, HLS_WIDTH, HLS_HEIGHT, x_coords, y_coords, target_crs

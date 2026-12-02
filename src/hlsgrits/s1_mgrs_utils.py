"""Bundled footprint lookup retained from S1-GRiTS asf_output_writing.py.

Preserved import: HLS-GRiTS commit 38c2f6ab5e9ed6803d01aa76642e7a67c2921cfa.
Maintained independently here; see docs/provenance.md for the asset snapshot.
"""

from pathlib import Path
import geopandas as gpd

_MGRS_PARQUET = Path(__file__).parent / "data" / "s1_mgrs.parquet"


def _get_mgrs_data_path() -> Path:
    """Get path to MGRS parquet file."""
    if not _MGRS_PARQUET.exists():
        raise FileNotFoundError(
            f"S1 MGRS parquet not found: {_MGRS_PARQUET}\n"
            f"Expected location: {_MGRS_PARQUET.resolve()}\n"
            f"Reinstall hls-grits to restore its bundled grid asset."
        )
    return _MGRS_PARQUET


def _get_mgrs_tile_geometry_wkt(mgrs_tile_id: str) -> str:
    """
    Get WKT geometry for an MGRS tile.

    Replicates S1-GRiTS's _get_mgrs_tile_geometry_wkt() function
    to ensure identical grid computation.

    Args:
        mgrs_tile_id: MGRS tile ID (e.g., '46SEG', '17MPV')

    Returns:
        WKT string in EPSG:4326 (lat/lon)

    Raises:
        ValueError: If tile not found in parquet

    Example:
        >>> wkt = _get_mgrs_tile_geometry_wkt("46SEG")
        >>> print(wkt)
        POLYGON((93.0 37.0, 94.25 37.0, ...))
    """
    gdf = gpd.read_parquet(str(_get_mgrs_data_path()))
    row = gdf[gdf["mgrs_tile_id"] == mgrs_tile_id]
    if row.empty:
        raise ValueError(
            f"MGRS tile '{mgrs_tile_id}' not found in s1_mgrs.parquet.\n"
            f"Available tiles: {len(gdf)} total.\n"
            f"Ensure tile ID is valid and parquet file is up-to-date."
        )
    geom = row.iloc[0].geometry
    return geom.wkt

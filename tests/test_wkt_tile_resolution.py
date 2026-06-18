"""
Regression tests for WKT → MGRS tile resolution.

Guards against the bounding-box over-inclusion bug where a small WKT region
resolved to far more tiles than it actually intersects (e.g. 19 expected,
~90 returned), because tile lon/lat bounding boxes overlap neighbours and the
enumerated mgrs_grid LUT contains non-land/invalid tiles.

The fix resolves tiles against the authoritative MGRS land grid
(s1_mgrs.parquet) using true tile polygons.
"""

import pytest

pytest.importorskip("geopandas")
pytest.importorskip("shapely")

from hlsgrits.mgrs_tile_data import (  # noqa: E402
    get_tiles_for_wkt,
    _get_tiles_for_wkt_bbox,
    _load_s1_mgrs_grid,
)

# A small ROI over central Thailand (UTM zone 47N).
THAILAND_WKT = "POLYGON((100.0 13.0, 101.2 13.0, 101.2 14.1, 100.0 14.1, 100.0 13.0))"


def test_polygon_method_does_not_over_include():
    """True-polygon resolution must return no more tiles than the bbox method."""
    new = get_tiles_for_wkt(THAILAND_WKT)
    old = _get_tiles_for_wkt_bbox(THAILAND_WKT)
    assert len(new) <= len(old)
    # The legacy bbox method is known to over-include here.
    assert len(new) < len(old)


def test_resolved_tiles_are_in_correct_utm_zone():
    """A zone-47 ROI must not resolve to tiles from far-away zones (1, 60, ...)."""
    tiles = get_tiles_for_wkt(THAILAND_WKT)
    assert tiles, "expected at least one intersecting tile"
    zones = {t[:2] for t in tiles}
    assert zones <= {"47"}, f"unexpected UTM zones in result: {zones}"


def test_resolved_tiles_exist_in_authoritative_grid():
    """Every returned tile must be a real tile present in s1_mgrs.parquet."""
    gdf = _load_s1_mgrs_grid()
    assert gdf is not None, "authoritative MGRS grid should be available in tests"
    valid = set(gdf["mgrs_tile_id"].astype(str))
    tiles = get_tiles_for_wkt(THAILAND_WKT)
    assert set(tiles) <= valid


def test_invalid_wkt_raises():
    with pytest.raises(ValueError):
        get_tiles_for_wkt("NOT A WKT")

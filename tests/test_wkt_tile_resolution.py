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

pytest.importorskip("shapely")
pytest.importorskip("pyarrow")

from hlsgrits.mgrs_tile_data import (  # noqa: E402
    get_tiles_for_wkt,
    _get_tiles_for_wkt_bbox,
    _load_s1_mgrs_index,
)

# A small ROI over central Thailand (UTM zone 47N).
THAILAND_WKT = "POLYGON((100.0 13.0, 101.2 13.0, 101.2 14.1, 100.0 14.1, 100.0 13.0))"

# A real ROI over the Guangdong / Pearl River Delta coast (UTM zones 49/50).
GUANGDONG_WKT = (
    "POLYGON((112.3586 21.4611,113.9688 21.8093,114.3066 22.0441,115.0278 22.5527,"
    "115.0934 22.6332,115.4216 23.2375,115.4192 23.2462,115.3899 23.2907,"
    "115.303 23.3625,114.265 23.9628,112.2853 24.3922,111.8728 24.2319,"
    "111.4818 23.6292,111.3944 23.4718,111.3877 23.4507,111.3584 23.3429,"
    "111.3567 23.3327,111.3573 23.3263,112.3574 21.4618,112.3586 21.4611))"
)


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
    index = _load_s1_mgrs_index()
    assert index is not None, "authoritative MGRS grid should be available in tests"
    _tree, tile_ids = index
    valid = set(tile_ids)
    tiles = get_tiles_for_wkt(THAILAND_WKT)
    assert set(tiles) <= valid


def test_guangdong_wkt_resolves_to_expected_tiles():
    """Real-world ROI: must resolve to the 19 tiles that actually intersect."""
    tiles = get_tiles_for_wkt(GUANGDONG_WKT)
    assert len(tiles) == 19
    # All within UTM zones 49 and 50 (no spurious far-zone tiles).
    assert {t[:2] for t in tiles} <= {"49", "50"}


def test_invalid_wkt_raises():
    with pytest.raises(ValueError):
        get_tiles_for_wkt("NOT A WKT")

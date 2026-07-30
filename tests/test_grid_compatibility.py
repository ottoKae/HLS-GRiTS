"""
Validation requirement 2 — HLS and Sentinel-1 products for the same MGRS tile use
compatible spatial coordinates and grid definitions — and requirement "do not
silently resample when grids do not match".

These tests encode the measured reality of the two grids rather than an
assumption:

* Same CRS and same 30 m resolution for every tile — always.
* **Different extent** for essentially every tile (HLS 3660x3660 from the
  Sentinel-2 tile footprint; S1 typically 3661x3661 from the reprojected footprint
  snapped to the resolution lattice), so ``grid_id`` never matches and equality of
  ``grid_id`` is the wrong compatibility test.
* Same pixel lattice for about three quarters of tiles, so registration is an
  exact integer crop.
* A **10 m offset in y for the remaining ~27 %** — one third of a pixel, which no
  integer crop can remove. Those must fail loudly under the default policy.
"""

from __future__ import annotations

import numpy as np
import pytest

from conftest import (
    HLS_SIZE,
    RES,
    S1_SIZE,
    TILE_ALIGNED,
    TILE_SUBPIXEL,
    hls_test_grid,
    s1_test_grid,
)
from hlsgrits.grid_align import (
    GridMismatchError,
    compare_grids,
    describe_tile_alignment,
    intersect_windows,
    lattice_compatible,
    window_bounds,
    window_from_bounds,
)
from hlsgrits.mgrs_tile_data import hls_grid_spec, s1_reference_grid_spec


# ---------------------------------------------------------------------------
# the real, full-size grids
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("tile", [TILE_ALIGNED, TILE_SUBPIXEL, "46SEG", "50RKV"])
def test_crs_and_resolution_always_agree(tile: str):
    """CRS and pixel size are shared by construction; only the extent differs."""
    hls = hls_grid_spec(tile)
    s1 = s1_reference_grid_spec(tile)
    cmp = compare_grids(s1, hls)
    assert cmp.same_crs, cmp.report()
    assert cmp.same_resolution, cmp.report()
    assert hls.res_x == hls.res_y == RES


def test_hls_footprint_is_always_3660_square():
    """The HLS grid is the Sentinel-2 tile footprint: 3660x3660 at 30 m."""
    for tile in (TILE_ALIGNED, TILE_SUBPIXEL, "46SEG", "50RKV"):
        grid = hls_grid_spec(tile)
        assert (grid.width, grid.height) == (3660, 3660), tile


def test_grid_ids_differ_between_sources_for_the_same_tile():
    """``grid_id`` equality is *not* the cross-source compatibility test.

    The two grids cover different extents, so their hashes differ even when they
    are perfectly co-registered. Anything that gated stacking on ``grid_id ==
    grid_id`` would refuse every legitimate pairing.
    """
    hls = hls_grid_spec(TILE_ALIGNED)
    s1 = s1_reference_grid_spec(TILE_ALIGNED)
    assert hls.grid_id() != s1.grid_id()
    assert lattice_compatible(s1, hls), "yet they are perfectly alignable"


def test_lattice_compatible_tile_has_integer_pixel_offsets():
    hls = hls_grid_spec(TILE_ALIGNED)
    s1 = s1_reference_grid_spec(TILE_ALIGNED)
    cmp = compare_grids(s1, hls)
    assert cmp.lattice_compatible
    assert float(cmp.col_offset).is_integer()
    assert float(cmp.row_offset).is_integer()
    assert abs(cmp.subpixel_x_m) < 1e-9
    assert abs(cmp.subpixel_y_m) < 1e-9


def test_subpixel_tile_is_detected_not_hidden():
    """The 10 m y offset is reported exactly, with no tolerance fudging.

    A half-pixel tolerance check would pass this tile and quietly mis-register a
    quarter of the archive.
    """
    hls = hls_grid_spec(TILE_SUBPIXEL)
    s1 = s1_reference_grid_spec(TILE_SUBPIXEL)
    cmp = compare_grids(s1, hls)
    assert not cmp.lattice_compatible
    assert cmp.same_crs and cmp.same_resolution
    assert abs(abs(cmp.subpixel_y_m) - 10.0) < 1e-6, cmp.report()
    assert "integer number of pixels" in (cmp.reason or "")


def test_subpixel_offset_is_a_known_share_of_the_mgrs_grid():
    """Quantifies the problem across the whole bundled tile grid.

    Documented so the figure in the architecture notes stays honest: the HLS
    origin is always on the 30 m lattice in x, but 10 m off it in y for a
    substantial minority of tiles.
    """
    import pyarrow.parquet as pq
    from shapely import wkt as shapely_wkt

    from hlsgrits.mgrs_tile_data import _S1_MGRS_PATH

    table = pq.read_table(str(_S1_MGRS_PATH), columns=["utm_wkt"])
    off_x = off_y = total = 0
    for wkt in table.column("utm_wkt").to_pylist():
        min_x, _min_y, _max_x, max_y = shapely_wkt.loads(wkt).bounds
        total += 1
        if abs(min_x % RES) > 1e-6:
            off_x += 1
        if abs(max_y % RES) > 1e-6:
            off_y += 1

    assert total > 1000
    assert off_x == 0, "HLS origin_x is expected to be on the 30 m lattice everywhere"
    fraction = off_y / total
    assert 0.2 < fraction < 0.35, (
        f"{off_y}/{total} = {fraction:.1%} of tiles have an off-lattice origin_y; "
        f"the documented figure is ~27%"
    )


# ---------------------------------------------------------------------------
# policies
# ---------------------------------------------------------------------------

def test_strict_policy_refuses_a_subpixel_offset_with_numbers():
    hls = hls_grid_spec(TILE_SUBPIXEL)
    s1 = s1_reference_grid_spec(TILE_SUBPIXEL)
    with pytest.raises(GridMismatchError) as excinfo:
        intersect_windows(s1, hls, policy="strict")
    message = str(excinfo.value)
    assert "10.0000 m" in message or "+10.0000" in message
    assert "align_policy='snap'" in message


def test_snap_policy_reports_the_residual_instead_of_hiding_it():
    hls = hls_grid_spec(TILE_SUBPIXEL)
    s1 = s1_reference_grid_spec(TILE_SUBPIXEL)
    aligned = intersect_windows(s1, hls, policy="snap")
    assert aligned.shape[0] > 0 and aligned.shape[1] > 0
    assert abs(aligned.subpixel_shift_m[1] - 10.0) < 1e-6
    meta = aligned.as_metadata()
    assert meta["align_policy"] == "snap"
    assert meta["lattice_compatible"] is False


def test_crs_mismatch_is_fatal_under_every_policy():
    """No policy reprojects, so a CRS mismatch can never be waved through."""
    from hlsgrits.cube_contract import GridSpec

    a = GridSpec("EPSG:32649", (30.0, 0, 699960.0, 0, -30.0, 2600040.0), 100, 100, "49QGF")
    b = GridSpec("EPSG:32650", (30.0, 0, 199980.0, 0, -30.0, 4000020.0), 100, 100, "49QGF")
    for policy in ("strict", "snap"):
        with pytest.raises(GridMismatchError, match="CRS differs"):
            intersect_windows(a, b, policy=policy)


def test_resolution_mismatch_is_fatal_under_every_policy():
    from hlsgrits.cube_contract import GridSpec

    a = GridSpec("EPSG:32649", (30.0, 0, 699960.0, 0, -30.0, 2600040.0), 100, 100, "49QGF")
    b = GridSpec("EPSG:32649", (10.0, 0, 699960.0, 0, -10.0, 2600040.0), 300, 300, "49QGF")
    for policy in ("strict", "snap"):
        with pytest.raises(GridMismatchError, match="resolution differs"):
            intersect_windows(a, b, policy=policy)


def test_unknown_policy_is_rejected():
    hls = hls_grid_spec(TILE_ALIGNED)
    s1 = s1_reference_grid_spec(TILE_ALIGNED)
    with pytest.raises(ValueError, match="unknown align policy"):
        intersect_windows(s1, hls, policy="resample")   # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# windows
# ---------------------------------------------------------------------------

def test_aligned_windows_describe_the_same_ground_area():
    """The two windows must have equal shape and identical geographic bounds."""
    hls = hls_test_grid(TILE_ALIGNED, size=HLS_SIZE)
    s1 = s1_test_grid(TILE_ALIGNED, size=S1_SIZE)
    aligned = intersect_windows(s1, hls)

    assert aligned.window_a.shape == aligned.window_b.shape
    bounds_s1 = window_bounds(s1, aligned.window_a)
    bounds_hls = window_bounds(hls, aligned.window_b)
    np.testing.assert_allclose(bounds_s1, bounds_hls, rtol=0, atol=1e-6)


def test_aligned_windows_select_identical_coordinates():
    """Coordinate-level proof: the selected pixel centres are the same numbers."""
    hls = hls_test_grid(TILE_ALIGNED, size=HLS_SIZE)
    s1 = s1_test_grid(TILE_ALIGNED, size=S1_SIZE)
    aligned = intersect_windows(s1, hls)

    xs_s1 = s1.x_coords()[aligned.window_a.col_slice]
    xs_hls = hls.x_coords()[aligned.window_b.col_slice]
    ys_s1 = s1.y_coords()[aligned.window_a.row_slice]
    ys_hls = hls.y_coords()[aligned.window_b.row_slice]

    np.testing.assert_allclose(xs_s1, xs_hls, rtol=0, atol=1e-9)
    np.testing.assert_allclose(ys_s1, ys_hls, rtol=0, atol=1e-9)


def test_roi_restricts_both_windows_consistently():
    hls = hls_test_grid(TILE_ALIGNED, size=HLS_SIZE)
    s1 = s1_test_grid(TILE_ALIGNED, size=S1_SIZE)

    full = intersect_windows(s1, hls)
    min_x, min_y, max_x, max_y = window_bounds(s1, full.window_a)
    roi = (min_x + 10 * RES, min_y + 5 * RES, min_x + 26 * RES, min_y + 21 * RES)

    aligned = intersect_windows(s1, hls, bounds=roi)
    assert aligned.shape == (16, 16)
    np.testing.assert_allclose(
        window_bounds(s1, aligned.window_a),
        window_bounds(hls, aligned.window_b),
        rtol=0, atol=1e-6,
    )


def test_window_from_bounds_snaps_outwards():
    """A window must cover the requested area, never crop it sub-pixel."""
    grid = hls_test_grid(TILE_ALIGNED, size=HLS_SIZE)
    min_x, _min_y, _max_x, max_y = grid.bounds
    # Half a pixel inside the origin: the window must still start at pixel 0.
    win = window_from_bounds(
        grid, (min_x + 0.5 * RES, max_y - 3.5 * RES, min_x + 2.5 * RES, max_y - 0.5 * RES)
    )
    assert win.row_off == 0 and win.col_off == 0
    assert win.height >= 4 and win.width >= 3


def test_disjoint_grids_yield_empty_windows_not_an_exception():
    """No overlap is a legitimate query result, not an error."""
    from hlsgrits.cube_contract import GridSpec

    a = GridSpec("EPSG:32649", (30.0, 0, 699960.0, 0, -30.0, 2600040.0), 50, 50, "49QGF")
    b = GridSpec("EPSG:32649", (30.0, 0, 999960.0, 0, -30.0, 2600040.0), 50, 50, "49QGF")
    aligned = intersect_windows(a, b)
    assert aligned.is_empty()


def test_alignment_report_covers_every_pair():
    s1_grid = s1_reference_grid_spec(TILE_ALIGNED)
    grids = {"S1": s1_grid, "HLS": hls_grid_spec(TILE_ALIGNED)}
    report = describe_tile_alignment(grids, reference="S1")
    assert report["reference"] == "S1"
    assert "S1|HLS" in report["pairs"]
    pair = report["pairs"]["S1|HLS"]
    assert pair["lattice_compatible"] is True
    assert pair["same_grid"] is False
    assert s1_grid.width == 3661

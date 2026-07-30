"""
Validation requirement 4 — a single multimodal query returns spatially aligned
Sentinel-1 and HLS arrays for the same window.

"Aligned" is asserted at the level that actually matters: the two tensors have the
same ``(height, width)``, and the pixel-centre coordinates they were read from are
numerically identical. Shape agreement alone would pass even for a mis-registered
pair.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from conftest import (
    HLS_SCENE_TIMES,
    RES,
    S1_MONTHLY_TIMES,
    TILE_ALIGNED,
    TILE_SUBPIXEL,
    hls_band_values,
    hls_test_grid,
    s1_band_values,
    s1_test_grid,
)
from hlsgrits.grid_align import GridMismatchError
from hlsgrits.multimodal import ModalitySpec, MultiModalCube


def test_single_query_returns_both_modalities(multimodal_roots: dict):
    cube = MultiModalCube(multimodal_roots)
    sample = cube.load(tile_id=TILE_ALIGNED, window=(4, 6, 32, 40))

    assert set(sample.keys()) == {"hls", "s1"}
    assert sample.s1.shape[-2:] == (32, 40)
    assert sample.hls.shape[-2:] == (32, 40)
    assert sample.shape == (32, 40)

    # Separate modality tensors, each (time, channels, height, width).
    assert sample.s1.dims == ("time", "band", "y", "x")
    assert sample.hls.dims == ("time", "band", "y", "x")
    assert sample.s1.shape[0] == len(S1_MONTHLY_TIMES)
    assert sample.hls.shape[0] == len(HLS_SCENE_TIMES)
    assert sample.bands["s1"] == ["VV_dB", "VH_dB"]
    assert sample.bands["hls"] == ["Red", "NIR", "Fmask"]


def test_the_two_modalities_read_identical_coordinates(multimodal_roots: dict):
    """Coordinate-level alignment proof, not just matching shapes."""
    cube = MultiModalCube(multimodal_roots)
    sample = cube.load(tile_id=TILE_ALIGNED, window=(4, 6, 32, 40))

    xs_s1 = sample.s1["x"].values
    xs_hls = sample.hls["x"].values
    ys_s1 = sample.s1["y"].values
    ys_hls = sample.hls["y"].values

    np.testing.assert_allclose(xs_s1, xs_hls, rtol=0, atol=1e-9)
    np.testing.assert_allclose(ys_s1, ys_hls, rtol=0, atol=1e-9)


def test_windows_differ_by_the_expected_integer_offset(multimodal_roots: dict):
    """The per-source windows encode the grids' integer pixel offset.

    For this tile the S1 grid is one pixel larger with the same origin, so the two
    windows are identical; the assertion is on the *mechanism* — the reported
    windows are what each source was actually read at.
    """
    cube = MultiModalCube(multimodal_roots)
    sample = cube.load(tile_id=TILE_ALIGNED, window=(4, 6, 32, 40))

    s1_win = sample.geo["windows"]["s1"]
    hls_win = sample.geo["windows"]["hls"]
    assert (s1_win["height"], s1_win["width"]) == (hls_win["height"], hls_win["width"])

    from hlsgrits.grid_align import compare_grids

    cmp = compare_grids(s1_test_grid(TILE_ALIGNED), hls_test_grid(TILE_ALIGNED))
    assert hls_win["col_off"] == s1_win["col_off"] - int(cmp.col_offset)
    assert hls_win["row_off"] == s1_win["row_off"] - int(cmp.row_offset)


def test_values_come_from_the_right_cube(multimodal_roots: dict):
    """Guards against a modality mix-up: each tensor holds its own band values."""
    cube = MultiModalCube(multimodal_roots)
    sample = cube.load(tile_id=TILE_ALIGNED, window=(8, 8, 16, 16), as_numpy=True)

    s1_idx = sample.bands["s1"].index("VV_dB")
    assert np.all(sample.s1[0, s1_idx] == np.float32(s1_band_values(0)["VV_dB"]))

    hls_idx = sample.bands["hls"].index("Red")
    assert np.all(sample.hls[0, hls_idx] == np.float32(hls_band_values(0)["Red"]))


def test_geospatial_metadata_is_shared_and_complete(multimodal_roots: dict):
    cube = MultiModalCube(multimodal_roots)
    sample = cube.load(tile_id=TILE_ALIGNED, window=(4, 6, 32, 40))
    geo = sample.geo

    assert geo["tile_id"] == TILE_ALIGNED
    assert geo["crs"] == hls_test_grid(TILE_ALIGNED).crs
    assert geo["resolution"] == [RES, RES]
    assert geo["shape"] == [32, 40]
    assert geo["reference_source"] == "S1"
    assert geo["align_policy"] == "strict"
    assert geo["subpixel_shift_m"] == [0.0, 0.0]
    assert geo["lattice_compatible"] == {"hls": True}

    # Bounds are consistent with the reported shape and resolution.
    min_x, min_y, max_x, max_y = geo["bounds"]
    assert abs((max_x - min_x) / RES - 40) < 1e-9
    assert abs((max_y - min_y) / RES - 32) < 1e-9

    # Both source grids are described, including their distinct grid_ids.
    assert set(geo["grids"]) == {"s1", "hls"}
    assert geo["grids"]["s1"]["grid_id"] != geo["grids"]["hls"]["grid_id"]


def test_bbox_query_covers_the_equivalent_pixel_window(multimodal_roots: dict):
    """A WGS84 ROI resolves to a window that fully covers the equivalent area.

    Exact equality is not the right property here and asserting it would be
    misleading. A UTM rectangle is a curved quadrilateral in lon/lat, so a
    round trip through WGS84 inflates the box slightly, and
    ``window_from_bounds`` deliberately snaps **outwards** — it must never crop
    the requested area sub-pixel. What must hold is that the ROI window contains
    the pixel window, overruns it by at most one pixel per side, and reads the
    same values where they overlap.
    """
    cube = MultiModalCube(multimodal_roots)
    by_window = cube.load(tile_id=TILE_ALIGNED, window=(0, 0, 24, 24), as_numpy=True)

    import pyproj

    grid = s1_test_grid(TILE_ALIGNED)
    min_x, min_y, max_x, max_y = by_window.geo["bounds"]
    tr = pyproj.Transformer.from_crs(grid.crs, 4326, always_xy=True)
    lons, lats = tr.transform(
        [min_x, max_x, max_x, min_x], [min_y, min_y, max_y, max_y]
    )
    bbox = (min(lons), min(lats), max(lons), max(lats))

    by_bbox = cube.load(tile_id=TILE_ALIGNED, bbox=bbox, as_numpy=True)
    h_w, w_w = by_window.shape
    h_b, w_b = by_bbox.shape
    assert h_w <= h_b <= h_w + 2 and w_w <= w_b <= w_w + 2, (
        f"ROI window {by_bbox.shape} should cover {by_window.shape} within a pixel"
    )

    # The covered area starts at the same origin, so the overlap must be identical.
    np.testing.assert_array_equal(
        by_bbox.s1[:, :, :h_w, :w_w], by_window.s1
    )
    # Both modalities stay co-registered under the ROI path too.
    assert by_bbox.s1.shape[-2:] == by_bbox.hls.shape[-2:]


def test_full_tile_query_uses_the_intersection(multimodal_roots: dict):
    """With no window, the result is the overlap of the two grids.

    The S1 grid is 97 px and the HLS grid 96 px in the fixtures, so the shared
    footprint is 96 px — the loader must not pad the smaller source.
    """
    cube = MultiModalCube(multimodal_roots)
    sample = cube.load(tile_id=TILE_ALIGNED)
    assert sample.shape == (96, 96)
    assert sample.s1.shape[-2:] == (96, 96)
    assert sample.hls.shape[-2:] == (96, 96)


def test_band_subset_per_modality(multimodal_roots: dict):
    cube = MultiModalCube(multimodal_roots)
    sample = cube.load(
        tile_id=TILE_ALIGNED, window=(0, 0, 16, 16),
        bands={"s1": ["VV_dB"], "hls": ["NIR", "Red"]},
    )
    assert sample.bands["s1"] == ["VV_dB"]
    assert sample.bands["hls"] == ["NIR", "Red"]
    assert sample.s1.shape[1] == 1
    assert sample.hls.shape[1] == 2


def test_modality_spec_selects_the_product(multimodal_roots: dict):
    cube = MultiModalCube(
        multimodal_roots,
        modalities={
            "S1": ModalitySpec(source="S1", product_type="smonthly", bands=("VH_dB",)),
            "HLS": ModalitySpec(
                source="HLS", product_type="hls_scenes", bands=("Red",)
            ),
        },
    )
    sample = cube.load(tile_id=TILE_ALIGNED, window=(0, 0, 8, 8))
    assert sample.bands == {"s1": ["VH_dB"], "hls": ["Red"]}


def test_reference_source_can_be_overridden(multimodal_roots: dict):
    """Using HLS as the reference registers the output on the HLS grid."""
    cube = MultiModalCube(multimodal_roots, reference_source="HLS")
    sample = cube.load(tile_id=TILE_ALIGNED, window=(0, 0, 20, 20))
    assert sample.geo["reference_source"] == "HLS"
    np.testing.assert_allclose(
        sample.hls["x"].values, sample.s1["x"].values, rtol=0, atol=1e-9
    )


# ---------------------------------------------------------------------------
# the sub-pixel tile
# ---------------------------------------------------------------------------

def test_subpixel_tile_is_refused_under_the_default_policy(subpixel_roots):
    """A third-of-a-pixel offset must stop a strict multimodal query."""
    hls_root, s1_root = subpixel_roots
    cube = MultiModalCube({"HLS": hls_root, "S1": s1_root})
    with pytest.raises(GridMismatchError) as excinfo:
        cube.load(tile_id=TILE_SUBPIXEL, window=(0, 0, 16, 16))
    assert "sub-pixel" in str(excinfo.value) or "integer number of pixels" in str(
        excinfo.value
    )


def test_subpixel_tile_under_snap_records_the_residual(subpixel_roots):
    """``snap`` still returns data, and says exactly what it approximated."""
    hls_root, s1_root = subpixel_roots
    cube = MultiModalCube({"HLS": hls_root, "S1": s1_root}, align_policy="snap")
    # An interior window: the whole-pixel shift is satisfiable away from the edge.
    sample = cube.load(tile_id=TILE_SUBPIXEL, window=(4, 4, 16, 16))

    assert sample.geo["align_policy"] == "snap"
    assert abs(sample.geo["subpixel_shift_m"][1] - 10.0) < 1e-6
    assert sample.geo["lattice_compatible"] == {"hls": False}
    assert sample.s1.shape[-2:] == sample.hls.shape[-2:] == (16, 16)
    # The snap is a whole-pixel row shift, not a resample.
    assert (
        sample.geo["windows"]["hls"]["row_off"]
        == sample.geo["windows"]["s1"]["row_off"] - 1
    )
    # And the residual is visible in the human summary too.
    assert "residual registration shift" in sample.describe()


def test_snap_at_the_grid_edge_clips_rather_than_padding(subpixel_roots):
    """A whole-pixel shift can fall off the edge; the overlap shrinks honestly.

    Requesting the topmost rows shifts the HLS window one row above its grid, so
    the shared footprint is one row shorter. Clipping is the correct answer —
    padding would invent data, and both tensors stay the same shape.
    """
    hls_root, s1_root = subpixel_roots
    cube = MultiModalCube({"HLS": hls_root, "S1": s1_root}, align_policy="snap")
    sample = cube.load(tile_id=TILE_SUBPIXEL, window=(0, 0, 16, 16))
    assert sample.s1.shape[-2:] == sample.hls.shape[-2:] == (15, 16)


def test_missing_tile_in_one_source_is_reported(hls_root: Path, tmp_path: Path):
    """A tile absent from one root must fail with a message naming the source."""
    from conftest import build_s1_root

    other = build_s1_root(tmp_path / "s1_other", tiles=("46SEG",))
    cube = MultiModalCube({"HLS": hls_root, "S1": other})
    with pytest.raises(ValueError, match="has no .* record for tile"):
        cube.load(tile_id=TILE_ALIGNED, window=(0, 0, 8, 8))


# ---------------------------------------------------------------------------
# laziness and materialisation
# ---------------------------------------------------------------------------

def test_access_is_lazy_by_default(multimodal_roots: dict):
    """Nothing is computed until asked for — the loader is an index, not a copy."""
    import dask.array as dsa

    cube = MultiModalCube(multimodal_roots)
    sample = cube.load(tile_id=TILE_ALIGNED, window=(0, 0, 32, 32))
    assert isinstance(sample.s1.data, dsa.Array)
    assert isinstance(sample.hls.data, dsa.Array)

    materialised = sample.to_numpy()
    assert isinstance(materialised.s1, np.ndarray)
    assert isinstance(materialised.hls, np.ndarray)


def test_to_npz_round_trips(multimodal_roots: dict, tmp_path: Path):
    """Optional materialisation writes samples, and they read back intact."""
    import json

    cube = MultiModalCube(multimodal_roots)
    sample = cube.load(tile_id=TILE_ALIGNED, window=(0, 0, 16, 16))
    path = sample.to_npz(tmp_path / "sample.npz")
    assert path.exists()

    with np.load(path, allow_pickle=True) as archive:
        assert set(archive.files) >= {
            "s1", "hls", "s1_time", "hls_time", "s1_mask", "hls_mask",
            "s1_observed", "hls_observed", "s1_bands", "hls_bands", "metadata",
        }
        np.testing.assert_array_equal(archive["s1"], sample.to_numpy().s1)
        meta = json.loads(str(archive["metadata"]))
        assert meta["geo"]["tile_id"] == TILE_ALIGNED
        assert meta["geo"]["shape"] == [16, 16]


def test_to_npy_writes_one_array_per_tensor(multimodal_roots: dict, tmp_path: Path):
    cube = MultiModalCube(multimodal_roots)
    sample = cube.load(tile_id=TILE_ALIGNED, window=(0, 0, 8, 8))
    written = sample.to_npy(tmp_path / "npy", prefix="patch0")
    assert {"s1", "hls", "s1_time", "hls_mask", "metadata"} <= set(written)
    for name, path in written.items():
        assert path.exists(), name
    assert np.load(written["s1"]).shape[-2:] == (8, 8)


def test_iter_windows_is_metadata_only(multimodal_roots: dict):
    cube = MultiModalCube(multimodal_roots)
    windows = list(cube.iter_windows(TILE_ALIGNED, patch_size=32))
    # The S1 reference grid is 97 px: three non-overlapping 32 px windows fit.
    assert len(windows) == 9
    assert all(w.height == w.width == 32 for w in windows)


def test_materialize_patches_is_opt_in_and_bounded(multimodal_roots: dict, tmp_path: Path):
    cube = MultiModalCube(multimodal_roots)
    written = cube.materialize_patches(
        TILE_ALIGNED, tmp_path / "patches", patch_size=32, limit=2
    )
    assert len(written) == 2
    assert all(p.suffix == ".npz" for p in written)

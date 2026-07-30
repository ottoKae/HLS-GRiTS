"""
Validation requirement 5 — time alignment, missing observations, NoData values,
masks and dimension order are handled deterministically.

Every alignment mode here is *pure selection*: no averaging, no interpolation, no
compositing. A month with two HLS acquisitions does not become their mean; one of
them is chosen by a named, documented rule. A month with none stays missing, with
``observed=False`` and an all-False spatial mask, so a model can tell "no data"
from "data that happens to be zero".

The fixture's HLS scenes are deliberately irregular — Jan (1), Feb (2), Mar (0),
Apr (1) — against four regular S1 monthly composites, which is exactly the shape
of the real cross-modal problem.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from conftest import (
    HLS_SCENE_TIMES,
    S1_MONTHLY_TIMES,
    TILE_ALIGNED,
    hls_band_values,
)
from hlsgrits.multimodal import (
    MONTHLY_REDUCERS,
    TIME_ALIGN_MODES,
    MultiModalCube,
    TemporalAlignmentError,
    plan_time_alignment,
)


# ---------------------------------------------------------------------------
# the planner, in isolation (no I/O)
# ---------------------------------------------------------------------------

HLS_AXIS = np.array(
    [np.datetime64(pd.Timestamp(t), "ns") for t in HLS_SCENE_TIMES]
)
S1_AXIS = np.array(
    [np.datetime64(pd.Timestamp(t), "ns") for t in S1_MONTHLY_TIMES]
)


def test_mode_none_keeps_native_axes():
    plan = plan_time_alignment({"s1": S1_AXIS, "hls": HLS_AXIS}, mode="none")
    assert plan.shared is False
    assert list(plan.indices["hls"]) == [0, 1, 2, 3]
    assert list(plan.indices["s1"]) == [0, 1, 2, 3]


def test_monthly_axis_spans_the_requested_range_not_the_data():
    """A shared calendar must be the *requested* range, gaps included."""
    plan = plan_time_alignment(
        {"s1": S1_AXIS, "hls": HLS_AXIS}, mode="monthly",
        time_range=("2024-01-01", "2024-05-31"),
    )
    assert [str(pd.Timestamp(t).date()) for t in plan.axis] == [
        "2024-01-01", "2024-02-01", "2024-03-01", "2024-04-01", "2024-05-01"
    ]
    # March and May have no HLS observation -> -1, i.e. "missing". February has
    # two candidates and the default 'nearest_mid' reducer picks the 21st (index 1),
    # 6 days from the month's midpoint, over the 28th (13 days).
    assert list(plan.indices["hls"]) == [0, 1, -1, 3, -1]


@pytest.mark.parametrize("reducer", MONTHLY_REDUCERS)
def test_monthly_reducers_are_pure_selection(reducer: str):
    """Each reducer picks an existing observation; none of them combines values."""
    plan = plan_time_alignment(
        {"hls": HLS_AXIS}, mode="monthly", monthly_reducer=reducer,
        time_range=("2024-01-01", "2024-04-30"),
    )
    idx = plan.indices["hls"]
    assert idx[0] == 0                      # January: only one candidate
    assert idx[2] == -1                     # March: none
    assert idx[3] == 3                      # April: only one candidate
    # February has two (the 21st and the 28th); the choice is the reducer's.
    expected = {"first": 1, "last": 2, "nearest_mid": 1}[reducer]
    assert idx[1] == expected, f"{reducer} picked index {idx[1]}"


def test_monthly_reducer_is_validated():
    with pytest.raises(TemporalAlignmentError, match="unknown monthly_reducer"):
        plan_time_alignment(
            {"hls": HLS_AXIS}, mode="monthly", monthly_reducer="mean",
            time_range=("2024-01-01", "2024-04-30"),
        )


def test_intersection_keeps_only_mutually_matched_steps():
    """With no tolerance, nothing matches across sensors — and that is honest."""
    plan = plan_time_alignment(
        {"s1": S1_AXIS, "hls": HLS_AXIS}, mode="intersection",
        reference_source="s1",
    )
    assert plan.axis.size == 0

    # With a 20-day tolerance every S1 month finds a partner (March 1st pairs
    # with the February 28th scene, 2 days away).
    plan = plan_time_alignment(
        {"s1": S1_AXIS, "hls": HLS_AXIS}, mode="intersection",
        reference_source="s1", time_tolerance="20D",
    )
    assert plan.axis.size == 4
    assert all(i >= 0 for i in plan.indices["hls"])
    assert all(i >= 0 for i in plan.indices["s1"])

    # A tight tolerance keeps only the pair that is genuinely close: March 1st
    # against the February 28th acquisition. Narrowing the tolerance must only
    # ever remove steps, never add them.
    tight = plan_time_alignment(
        {"s1": S1_AXIS, "hls": HLS_AXIS}, mode="intersection",
        reference_source="s1", time_tolerance="3D",
    )
    assert tight.axis.size == 1
    assert str(pd.Timestamp(tight.axis[0]).date()) == "2024-03-01"
    assert list(tight.indices["hls"]) == [2]


def test_union_clusters_within_the_tolerance():
    plan = plan_time_alignment(
        {"s1": S1_AXIS, "hls": HLS_AXIS}, mode="union", time_tolerance="10D"
    )
    # 8 raw timestamps; the Feb 21/28 pair and nearby month starts collapse.
    assert 0 < plan.axis.size <= 8
    assert plan.axis.size == len(np.unique(plan.axis)), "axis must be unique"
    assert list(plan.axis) == sorted(plan.axis), "axis must be sorted"


def test_union_is_order_independent():
    """Cluster representatives must not depend on which axis came first."""
    a = plan_time_alignment(
        {"s1": S1_AXIS, "hls": HLS_AXIS}, mode="union", time_tolerance="10D"
    )
    b = plan_time_alignment(
        {"hls": HLS_AXIS, "s1": S1_AXIS}, mode="union", time_tolerance="10D"
    )
    np.testing.assert_array_equal(a.axis, b.axis)


def test_reference_mode_adopts_one_axis_exactly():
    plan = plan_time_alignment(
        {"s1": S1_AXIS, "hls": HLS_AXIS}, mode="reference",
        reference_source="s1", time_tolerance="15D",
    )
    # The axis is the reference's, unchanged, whether or not partners were found.
    np.testing.assert_array_equal(plan.axis, S1_AXIS)
    assert list(plan.indices["s1"]) == [0, 1, 2, 3]
    # Within 15 days: Jan 12 -> Jan 1 (11d), Feb 28 -> Mar 1 (2d), Apr 6 -> Apr 1 (5d).
    # February's month start has no scene within 15 days, so it stays missing.
    assert list(plan.indices["hls"]) == [0, -1, 2, 3]


def test_reference_mode_keeps_the_axis_when_nothing_matches():
    """An unmatched reference step stays on the axis, flagged as missing.

    Dropping it would silently shorten the reference series; the point of this
    mode is that the reference branch's time axis is exactly what was asked for.
    """
    plan = plan_time_alignment(
        {"s1": S1_AXIS, "hls": HLS_AXIS}, mode="reference",
        reference_source="s1", time_tolerance="1D",
    )
    np.testing.assert_array_equal(plan.axis, S1_AXIS)
    assert list(plan.indices["hls"]) == [-1, -1, -1, -1]


def test_reference_mode_requires_a_reference():
    with pytest.raises(TemporalAlignmentError, match="requires reference_source"):
        plan_time_alignment({"s1": S1_AXIS, "hls": HLS_AXIS}, mode="reference")
    with pytest.raises(TemporalAlignmentError, match="is not one of"):
        plan_time_alignment(
            {"s1": S1_AXIS}, mode="reference", reference_source="landsat"
        )


def test_unknown_mode_is_rejected():
    with pytest.raises(TemporalAlignmentError, match="unknown time_align mode"):
        plan_time_alignment({"s1": S1_AXIS}, mode="interpolate")  # type: ignore[arg-type]


def test_nearest_match_ties_break_deterministically():
    """A midpoint must always resolve the same way, on every platform."""
    source = np.array(
        ["2024-01-01", "2024-01-11"], dtype="datetime64[ns]"
    )
    target = np.array(["2024-01-06"], dtype="datetime64[ns]")
    from hlsgrits.multimodal import _match_nearest

    tol = int(pd.Timedelta("30D").value)
    results = {int(_match_nearest(source, target, tol)[0]) for _ in range(10)}
    assert results == {0}, "ties must resolve to the earlier observation"


def test_every_documented_mode_is_reachable():
    for mode in TIME_ALIGN_MODES:
        kwargs = {}
        if mode in ("reference", "intersection"):
            kwargs["reference_source"] = "s1"
        if mode == "monthly":
            kwargs["time_range"] = ("2024-01-01", "2024-04-30")
        plan = plan_time_alignment(
            {"s1": S1_AXIS, "hls": HLS_AXIS}, mode=mode, **kwargs
        )
        assert plan.mode == mode


# ---------------------------------------------------------------------------
# end to end, through the cube
# ---------------------------------------------------------------------------

def test_monthly_alignment_gives_both_modalities_one_axis(multimodal_roots: dict):
    cube = MultiModalCube(multimodal_roots)
    sample = cube.load(
        tile_id=TILE_ALIGNED, window=(0, 0, 8, 8),
        time=("2024-01-01", "2024-04-30"), time_align="monthly", as_numpy=True,
    )
    assert sample.s1.shape[0] == sample.hls.shape[0] == 4
    np.testing.assert_array_equal(sample.time["s1"], sample.time["hls"])
    assert sample.time_align["mode"] == "monthly"
    assert sample.time_align["monthly_reducer"] == "nearest_mid"
    assert len(sample.time_align["shared_axis"]) == 4


def test_missing_month_is_nodata_not_zero(multimodal_roots: dict):
    """March has no HLS scene: the tensor is NaN there, and the mask says so."""
    cube = MultiModalCube(multimodal_roots)
    sample = cube.load(
        tile_id=TILE_ALIGNED, window=(0, 0, 8, 8),
        time=("2024-01-01", "2024-04-30"), time_align="monthly",
        bands={"hls": ["Red", "NIR"]}, as_numpy=True,
    )
    march = 2
    assert sample.observed["hls"].tolist() == [True, True, False, True]
    assert np.isnan(sample.nodata["hls"]), "float bands declare NaN as NoData"
    assert np.all(np.isnan(sample.hls[march])), "the gap must be NoData, not 0"
    assert not sample.mask["hls"][march].any(), "a gap must be fully masked out"

    # And the months that do have data are untouched (columns 0-3 are the
    # fixture's NoData stripe).
    red = sample.bands["hls"].index("Red")
    january = sample.hls[0, red]
    assert np.all(january[:, 4:] == np.float32(hls_band_values(0)["Red"]))
    assert np.all(np.isnan(january[:, :4]))


def test_observed_flags_and_masks_agree(multimodal_roots: dict):
    cube = MultiModalCube(multimodal_roots)
    sample = cube.load(
        tile_id=TILE_ALIGNED, window=(0, 0, 12, 12),
        time=("2024-01-01", "2024-05-31"), time_align="monthly", as_numpy=True,
    )
    for key in ("s1", "hls"):
        observed = sample.observed[key]
        mask = sample.mask[key]
        assert mask.shape == (observed.size, 12, 12)
        for t, was_observed in enumerate(observed):
            if not was_observed:
                assert not mask[t].any(), f"{key} step {t} unobserved but unmasked"


def test_nodata_stripe_is_masked_but_not_labelled_unobserved(multimodal_roots: dict):
    """Two different kinds of missing must stay distinguishable.

    The fixture writes a NaN stripe over the first four HLS columns of every
    scene. Those pixels are invalid, but the time step itself *was* observed —
    conflating the two would make it impossible to tell a cloudy pixel from a
    missing acquisition.
    """
    cube = MultiModalCube(multimodal_roots)
    sample = cube.load(
        tile_id=TILE_ALIGNED, window=(0, 0, 8, 8),
        bands={"hls": ["Red", "NIR"]}, as_numpy=True,
    )
    assert sample.observed["hls"].all(), "all native scenes were observed"
    mask = sample.mask["hls"]
    assert not mask[:, :, :4].any(), "the NaN stripe must be masked"
    assert mask[:, :, 4:].all(), "the rest must be valid"


def test_intersection_yields_only_observed_steps(multimodal_roots: dict):
    cube = MultiModalCube(multimodal_roots)
    sample = cube.load(
        tile_id=TILE_ALIGNED, window=(0, 0, 8, 8),
        time_align="intersection", time_tolerance="20D", as_numpy=True,
    )
    assert sample.observed["s1"].all()
    assert sample.observed["hls"].all()
    assert sample.s1.shape[0] == sample.hls.shape[0] > 0
    assert sample.time_align["tolerance"] == str(pd.Timedelta("20D"))


def test_union_reports_gaps_per_modality(multimodal_roots: dict):
    cube = MultiModalCube(multimodal_roots)
    sample = cube.load(
        tile_id=TILE_ALIGNED, window=(0, 0, 8, 8),
        time_align="union", time_tolerance="5D", as_numpy=True,
    )
    n = sample.s1.shape[0]
    assert sample.hls.shape[0] == n
    # Neither modality covers the whole union.
    assert not sample.observed["s1"].all()
    assert not sample.observed["hls"].all()
    # But every union step is covered by at least one modality.
    assert np.all(sample.observed["s1"] | sample.observed["hls"])


def test_reference_mode_pins_the_axis_to_one_source(multimodal_roots: dict):
    cube = MultiModalCube(multimodal_roots)
    sample = cube.load(
        tile_id=TILE_ALIGNED, window=(0, 0, 8, 8),
        time_align="reference", reference_source="S1", time_tolerance="15D",
        as_numpy=True,
    )
    np.testing.assert_array_equal(
        sample.time["s1"].astype("datetime64[ns]"), S1_AXIS
    )
    assert sample.observed["s1"].all()
    assert sample.time_align["reference"] == "s1"


def test_alignment_is_reproducible(multimodal_roots: dict):
    """Two identical queries must return identical arrays, bit for bit."""
    cube = MultiModalCube(multimodal_roots)
    kwargs = dict(
        tile_id=TILE_ALIGNED, window=(2, 3, 16, 16),
        time=("2024-01-01", "2024-05-31"), time_align="monthly", as_numpy=True,
    )
    a = cube.load(**kwargs)
    b = cube.load(**kwargs)
    for key in ("s1", "hls"):
        np.testing.assert_array_equal(
            np.nan_to_num(a.data[key], nan=-999.0),
            np.nan_to_num(b.data[key], nan=-999.0),
        )
        np.testing.assert_array_equal(a.observed[key], b.observed[key])
        np.testing.assert_array_equal(a.time[key], b.time[key])


def test_dimension_order_is_honoured_for_both_modalities(multimodal_roots: dict):
    cube = MultiModalCube(multimodal_roots)
    sample = cube.load(
        tile_id=TILE_ALIGNED, window=(0, 0, 8, 8),
        dim_order=("band", "time", "y", "x"),
    )
    assert sample.s1.dims == ("band", "time", "y", "x")
    assert sample.hls.dims == ("band", "time", "y", "x")


def test_qa_band_nodata_is_the_integer_sentinel():
    """QA NoData is 255, never 0 — 0 is a valid Fmask value meaning "clear"."""
    import numpy as np

    from hlsgrits.cube_contract import nodata_for

    assert nodata_for(np.dtype("uint8"), "Fmask") == 255
    assert np.isnan(nodata_for(np.dtype("float32"), "Red"))
    assert np.isnan(nodata_for(np.dtype("float32")))


def test_mixed_dtype_stack_promotes_and_documents_its_fill(multimodal_roots: dict):
    """Stacking uint8 QA with float32 reflectance promotes to one dtype.

    The promotion is inherent to producing a single ``(time, band, y, x)`` tensor.
    Integer QA values are exactly representable in float32, and the fill actually
    used is reported in ``sample.nodata`` so nothing has to be guessed.
    """
    cube = MultiModalCube(multimodal_roots)
    sample = cube.load(
        tile_id=TILE_ALIGNED, window=(0, 0, 8, 8),
        bands={"hls": ["Red", "Fmask"]}, as_numpy=True,
    )
    assert sample.hls.dtype == np.float32
    assert np.isnan(sample.nodata["hls"])
    fmask = sample.hls[:, sample.bands["hls"].index("Fmask")]
    assert set(np.unique(fmask[~np.isnan(fmask)]).tolist()) == {0.0, 255.0}

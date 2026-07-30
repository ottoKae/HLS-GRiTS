"""
Validation requirement 3 — the shared resolver discovers and loads either product
through the same interface.

The point being tested is that a *single* resolver class, given nothing but a
dataset root, works identically against:

* an HLS root written by this repository, and
* an S1-GRiTS root whose ``catalog.parquet`` has S1's 41 canonical columns and no
  ``data_source`` column at all — i.e. every existing S1 archive, untouched.

The request vocabulary (source, product, tile, time range, bands, spatial window,
output format and dimension order) is the same for both.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from conftest import (
    HLS_SCENE_TIMES,
    S1_MONTHLY_TIMES,
    TILE_ALIGNED,
    s1_band_values,
)
from hlsgrits.cube_contract import SOURCE_HLS, SOURCE_S1
from hlsgrits.resolver import CubeRequest, CubeResolver, MultiSourceResolver


# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------

def test_same_class_loads_both_roots(hls_root: Path, s1_root: Path):
    for root, product, expected_bands in (
        (hls_root, "hls_scenes", {"Red", "NIR", "Fmask"}),
        (s1_root, "smonthly", {"VV_dB", "VH_dB"}),
    ):
        resolver = CubeResolver(root)
        df = resolver.query(tile_id=TILE_ALIGNED, product_type=product)
        assert not df.empty, f"{root} has no {product} records"
        da = resolver.load_timeseries(
            tile_id=TILE_ALIGNED, product_type=product, chunks=None
        )
        assert da.dims == ("time", "band", "y", "x")
        assert set(str(b) for b in da["band"].values) == expected_bands


def test_data_source_is_inferred_for_an_untouched_s1_catalog(s1_root: Path):
    """S1 catalogs carry no ``data_source`` column; the resolver fills it in.

    This is what makes the shared resolver work without any change to the S1
    repository: the tag is derived from ``collection_id`` / ``product_type``.
    """
    raw = pd.read_parquet(s1_root / "catalog.parquet")
    assert "data_source" not in raw.columns

    resolver = CubeResolver(s1_root)
    assert set(resolver.catalog["data_source"].unique()) == {SOURCE_S1}
    assert not resolver.query(source=SOURCE_S1).empty
    assert resolver.query(source=SOURCE_HLS).empty


def test_hls_catalog_tags_its_own_source(hls_root: Path):
    resolver = CubeResolver(hls_root)
    assert set(resolver.catalog["data_source"].unique()) == {SOURCE_HLS}


def test_query_filters_compose(hls_root: Path):
    resolver = CubeResolver(hls_root, source=SOURCE_HLS)
    assert len(resolver.query(tile_id=TILE_ALIGNED)) == len(HLS_SCENE_TIMES)
    assert resolver.query(tile_id="00XXX").empty
    assert resolver.query(product_type="smonthly").empty

    # Legacy product-type spellings are accepted and mapped.
    assert len(resolver.query(product_type="scenes")) == len(HLS_SCENE_TIMES)

    subset = resolver.query(
        tile_id=TILE_ALIGNED, time_start="2024-02-01", time_end="2024-02-29"
    )
    assert len(subset) == 2

    assert len(resolver.query(bands=["Red", "NIR"])) == len(HLS_SCENE_TIMES)
    assert resolver.query(bands=["Red", "NotABand"]).empty

    assert len(resolver.query(collection_id="hlsgrits-scenes")) == len(HLS_SCENE_TIMES)
    assert resolver.query(collection_id="s1grits-scenes").empty


def test_time_range_selects_the_same_way_for_both_sources(hls_root: Path, s1_root: Path):
    hls = CubeResolver(hls_root).load_timeseries(
        tile_id=TILE_ALIGNED, product_type="hls_scenes",
        time=("2024-02-01", "2024-02-29"), chunks=None,
    )
    s1 = CubeResolver(s1_root).load_timeseries(
        tile_id=TILE_ALIGNED, product_type="smonthly",
        time=("2024-02-01", "2024-02-29"), chunks=None,
    )
    assert len(hls["time"]) == 2       # two February acquisitions
    assert len(s1["time"]) == 1        # one February composite


def test_timezone_aware_bounds_are_accepted(hls_root: Path):
    """A tz-aware bound must not blow up against the tz-naive UTC Zarr axis."""
    resolver = CubeResolver(hls_root)
    da = resolver.load_timeseries(
        tile_id=TILE_ALIGNED, product_type="hls_scenes",
        time=(pd.Timestamp("2024-02-01", tz="UTC"), pd.Timestamp("2024-03-01", tz="UTC")),
        chunks=None,
    )
    assert len(da["time"]) == 2


# ---------------------------------------------------------------------------
# loading
# ---------------------------------------------------------------------------

def test_band_selection_is_by_name_and_order_is_respected(hls_root: Path):
    resolver = CubeResolver(hls_root)
    da = resolver.load_timeseries(
        tile_id=TILE_ALIGNED, product_type="hls_scenes",
        bands=["NIR", "Red"], chunks=None,
    )
    assert [str(b) for b in da["band"].values] == ["NIR", "Red"]


def test_missing_band_raises_with_the_available_list(hls_root: Path):
    resolver = CubeResolver(hls_root)
    with pytest.raises(KeyError) as excinfo:
        resolver.load_timeseries(
            tile_id=TILE_ALIGNED, product_type="hls_scenes", bands=["Nope"]
        )
    assert "available" in str(excinfo.value)


def test_default_band_order_is_deterministic(hls_root: Path):
    """Zarr key iteration order is not insertion order; the contract fixes it."""
    resolver = CubeResolver(hls_root)
    orders = {
        tuple(
            str(b) for b in resolver.load_timeseries(
                tile_id=TILE_ALIGNED, product_type="hls_scenes", chunks=None
            )["band"].values
        )
        for _ in range(3)
    }
    assert len(orders) == 1
    # Reflectance leads, QA last.
    assert orders.pop() == ("Red", "NIR", "Fmask")


def test_dimension_order_is_caller_controlled(hls_root: Path):
    resolver = CubeResolver(hls_root)
    da = resolver.load_timeseries(
        tile_id=TILE_ALIGNED, product_type="hls_scenes",
        bands=["Red"], dim_order=("band", "time", "y", "x"), chunks=None,
    )
    assert da.dims == ("band", "time", "y", "x")


def test_window_and_bbox_produce_the_same_pixels(hls_root: Path):
    """A pixel window and the equivalent geographic ROI must agree."""
    from hlsgrits.cube_contract import GridSpec
    from hlsgrits.grid_align import window_bounds

    resolver = CubeResolver(hls_root)
    record = resolver.query(tile_id=TILE_ALIGNED).iloc[0]
    grid = GridSpec.from_record(record)

    by_window = resolver.load_timeseries(
        tile_id=TILE_ALIGNED, product_type="hls_scenes",
        bands=["Red"], window=(8, 12, 16, 20), chunks=None,
    )
    assert by_window.shape[-2:] == (16, 20)

    from hlsgrits.grid_align import Window

    bounds = window_bounds(grid, Window(8, 12, 16, 20))
    by_bounds = resolver.load_timeseries(
        tile_id=TILE_ALIGNED, product_type="hls_scenes",
        bands=["Red"], crs_bounds=bounds, chunks=None,
    )
    assert by_bounds.shape == by_window.shape
    np.testing.assert_array_equal(by_window.values, by_bounds.values)


def test_window_outside_the_tile_is_reported(hls_root: Path):
    resolver = CubeResolver(hls_root)
    with pytest.raises(ValueError, match="does not intersect"):
        resolver.load_timeseries(
            tile_id=TILE_ALIGNED, product_type="hls_scenes",
            window=(10_000, 10_000, 32, 32),
        )


def test_scene_records_dedupe_to_one_store(hls_root: Path):
    """Four per-acquisition rows point at one cube; ``load`` opens it once."""
    resolver = CubeResolver(hls_root)
    df = resolver.query(tile_id=TILE_ALIGNED, product_type="hls_scenes")
    assert len(df) == len(HLS_SCENE_TIMES)
    assert df["zarr_path"].nunique() == 1
    result = resolver.load(
        CubeRequest(tile_id=TILE_ALIGNED, product_type="hls_scenes", chunks=None)
    )
    assert not isinstance(result, dict), "a single store must return one DataArray"


def test_missing_catalog_gives_an_actionable_error(tmp_path: Path):
    resolver = CubeResolver(tmp_path)
    with pytest.raises(FileNotFoundError, match="catalog resync"):
        _ = resolver.catalog


def test_no_match_names_the_request(hls_root: Path):
    resolver = CubeResolver(hls_root)
    with pytest.raises(ValueError, match="No catalog records match"):
        resolver.load_timeseries(tile_id="00XXX", product_type="hls_scenes")


def test_valid_mask_uses_declared_nodata(hls_root: Path):
    """The mask must reflect the NaN stripe the fixture wrote."""
    resolver = CubeResolver(hls_root)
    da = resolver.load_timeseries(
        tile_id=TILE_ALIGNED, product_type="hls_scenes",
        bands=["Red", "NIR"], chunks=None,
    )
    mask = resolver.valid_mask(da)
    assert mask.dims == ("time", "y", "x")
    assert not bool(mask.isel(time=0)[:, :4].any()), "the NaN stripe must be invalid"
    assert bool(mask.isel(time=0)[:, 4:].all()), "the rest must be valid"


# ---------------------------------------------------------------------------
# multi-source
# ---------------------------------------------------------------------------

def test_multi_source_resolver_sees_both_roots(multimodal_roots: dict):
    multi = MultiSourceResolver(multimodal_roots)
    assert multi.sources == ["HLS", "S1"]
    assert multi.common_tiles() == [TILE_ALIGNED]

    catalog = multi.catalog()
    assert set(catalog["data_source"].unique()) == {"HLS", "S1"}
    # Each row records the root its relative zarr_path resolves against.
    assert catalog["dataset_root"].nunique() == 2


def test_multi_source_query_is_source_filterable(multimodal_roots: dict):
    multi = MultiSourceResolver(multimodal_roots)
    both = multi.query(tile_id=TILE_ALIGNED)
    assert len(both) == len(HLS_SCENE_TIMES) + len(S1_MONTHLY_TIMES)
    assert len(multi.query(tile_id=TILE_ALIGNED, source="S1")) == len(S1_MONTHLY_TIMES)


def test_multi_source_load_returns_one_array_per_source(multimodal_roots: dict):
    multi = MultiSourceResolver(multimodal_roots)
    out = multi.load(
        CubeRequest(tile_id=TILE_ALIGNED, window=(0, 0, 24, 24), chunks=None)
    )
    assert set(out) == {"HLS", "S1"}
    for source, da in out.items():
        assert da.dims == ("time", "band", "y", "x")
        assert da.shape[-2:] == (24, 24)

    # Values come from the right cube.
    s1_first = out["S1"].sel(band="VV_dB").isel(time=0).values
    expected = np.float32(s1_band_values(0)["VV_dB"])
    assert np.all(s1_first[2:, :] == expected)


def test_multi_source_alignment_report(multimodal_roots: dict):
    multi = MultiSourceResolver(multimodal_roots)
    report = multi.alignment_report(TILE_ALIGNED)
    assert report["tile_id"] == TILE_ALIGNED
    assert report["reference"] == "S1"
    pair = next(iter(report["pairs"].values()))
    assert pair["lattice_compatible"] is True


def test_unknown_source_is_rejected(multimodal_roots: dict):
    multi = MultiSourceResolver(multimodal_roots)
    with pytest.raises(KeyError, match="unknown source"):
        multi.resolver("LANDSAT")

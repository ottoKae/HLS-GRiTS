"""
Validation requirement 1 — HLS preprocessing values are unchanged by the
output-layer refactor.

The refactor was allowed to change the *container* (Zarr metadata, time encoding,
catalog schema, path layout) but not a single number the preprocessing pipeline
produced. These tests pin that down from both directions:

* what goes into the writer comes back out of the resolver bit-for-bit, including
  NaNs and integer QA values, and
* a store written in the **pre-contract** format (int64 time axis, ``transform``
  as a JSON string, no CF grid mapping, no ``nodata`` attributes) reads back
  through the new resolver with byte-identical values — so migrating an existing
  archive changes nothing about its data.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from conftest import (
    HLS_SCENE_TIMES,
    HLS_SIZE,
    TILE_ALIGNED,
    hls_band_values,
    hls_test_grid,
)
from hlsgrits.resolver import CubeResolver


def test_written_band_values_round_trip_exactly(hls_root: Path):
    """Every band value written is returned unchanged by the resolver."""
    resolver = CubeResolver(hls_root, source="HLS")
    da = resolver.load_timeseries(
        tile_id=TILE_ALIGNED, product_type="hls_scenes",
        bands=["Red", "NIR"], chunks=None,
    )
    assert da.dims == ("time", "band", "y", "x")
    assert len(da["time"]) == len(HLS_SCENE_TIMES)

    for step in range(len(HLS_SCENE_TIMES)):
        expected = hls_band_values(step)
        for band, value in expected.items():
            plane = da.sel(band=band).isel(time=step).values
            # The fixture writes a NaN stripe over the first 4 columns.
            valid = plane[:, 4:]
            assert np.all(valid == np.float32(value)), (
                f"band {band} step {step}: expected {value}, got {np.unique(valid)}"
            )
            assert np.all(np.isnan(plane[:, :4])), "NoData stripe was not preserved"


def test_timestamps_round_trip_exactly(hls_root: Path):
    """Acquisition timestamps survive the datetime64 encoding to the second."""
    resolver = CubeResolver(hls_root, source="HLS")
    da = resolver.load_timeseries(
        tile_id=TILE_ALIGNED, product_type="hls_scenes", chunks=None
    )
    got = pd.DatetimeIndex(da["time"].values)
    assert list(got) == list(pd.DatetimeIndex(HLS_SCENE_TIMES))


def test_integer_qa_band_keeps_its_dtype_and_values(hls_root: Path):
    """Fmask stays ``uint8`` with its exact values.

    This is why no ``_FillValue`` attribute is written: xarray would apply CF
    mask-and-scale on open, promote the band to float32 and turn 255 into NaN,
    which destroys the ability to do bitwise QA work.
    """
    import xarray as xr

    resolver = CubeResolver(hls_root, source="HLS")
    record = resolver.query(tile_id=TILE_ALIGNED).iloc[0]
    ds = resolver.open(record, chunks=None)
    assert ds["Fmask"].dtype == np.uint8
    values = np.unique(ds["Fmask"].values)
    assert set(values.tolist()) == {0, 255}


def test_coordinates_match_the_authoritative_grid(hls_root: Path):
    """Pixel-centre coordinates are exactly those implied by the transform."""
    resolver = CubeResolver(hls_root, source="HLS")
    record = resolver.query(tile_id=TILE_ALIGNED).iloc[0]
    ds = resolver.open(record, chunks=None)
    grid = hls_test_grid(TILE_ALIGNED, size=HLS_SIZE)
    np.testing.assert_allclose(ds["x"].values, grid.x_coords(), rtol=0, atol=1e-9)
    np.testing.assert_allclose(ds["y"].values, grid.y_coords(), rtol=0, atol=1e-9)


def _write_legacy_store(path: Path, grid, values: list[dict[str, float]]) -> None:
    """Write a store in the pre-contract HLS format.

    Faithful to what the old writer produced: ``time`` as raw ``int64``
    nanoseconds, ``transform`` as a JSON *string*, ``grid_name`` carrying an
    ``hls`` marker, no CF ``spatial_ref``, no ``nodata`` attributes, and
    ``fill_value=0`` on the Fmask band.
    """
    import zarr

    path.parent.mkdir(parents=True, exist_ok=True)
    group = zarr.open_group(str(path), mode="w", zarr_format=3)
    group.attrs["crs"] = str(grid.crs)
    group.attrs["transform"] = json.dumps(list(grid.transform))   # legacy: a string
    group.attrs["width"] = grid.width
    group.attrs["height"] = grid.height
    group.attrs["product_type"] = "scenes"                        # legacy value
    group.attrs["grid_name"] = f"{grid.tile_id}_hls_native_30m"   # legacy name
    group.attrs["tile_id"] = grid.tile_id

    a = group.create_array("x", data=grid.x_coords(), dimension_names=["x"])
    a.attrs["_ARRAY_DIMENSIONS"] = ["x"]
    a = group.create_array("y", data=grid.y_coords(), dimension_names=["y"])
    a.attrs["_ARRAY_DIMENSIONS"] = ["y"]
    a = group.create_array(
        "time", shape=(0,), chunks=(1,), dtype="int64", dimension_names=["time"]
    )
    a.attrs["_ARRAY_DIMENSIONS"] = ["time"]

    for band, dtype, fill in (
        ("Red", "float32", np.nan), ("NIR", "float32", np.nan), ("Fmask", "uint8", 0)
    ):
        arr = group.create_array(
            band, shape=(0, grid.height, grid.width), chunks=(1, 32, 32),
            dtype=dtype, fill_value=fill, dimension_names=["time", "y", "x"],
        )
        arr.attrs["_ARRAY_DIMENSIONS"] = ["time", "y", "x"]

    for step, (ts, vals) in enumerate(zip(HLS_SCENE_TIMES, values)):
        t = group["time"].shape[0]
        group["time"].resize((t + 1,))
        group["time"][t] = int(pd.Timestamp(ts).value)
        for band in ("Red", "NIR"):
            arr = group[band]
            arr.resize((t + 1, grid.height, grid.width))
            block = np.full((grid.height, grid.width), vals[band], dtype=np.float32)
            block[:, :4] = np.nan
            arr[t, :, :] = block
        fm = group["Fmask"]
        fm.resize((t + 1, grid.height, grid.width))
        block = np.zeros((grid.height, grid.width), dtype=np.uint8)
        block[:, :4] = 255
        fm[t, :, :] = block


def test_legacy_store_reads_back_with_identical_values(tmp_path: Path, hls_root: Path):
    """A pre-contract store yields the same numbers through the new resolver.

    The comparison is against the *contract* store built by the fixture from the
    same inputs: same values in, same values out, so the schema change carries no
    numerical consequence for an existing archive.
    """
    grid = hls_test_grid(TILE_ALIGNED, size=HLS_SIZE)
    values = [hls_band_values(i) for i in range(len(HLS_SCENE_TIMES))]

    legacy_root = tmp_path / "legacy"
    legacy_path = (
        legacy_root / TILE_ALIGNED / "zarr" / f"HLS_scenes_{TILE_ALIGNED}.zarr"
    )
    _write_legacy_store(legacy_path, grid, values)

    from hlsgrits.catalog_resync import resync_catalog

    result = resync_catalog(legacy_root, write_stac=False)
    assert result["success"], result["message"]

    legacy_resolver = CubeResolver(legacy_root, source="HLS")
    legacy_da = legacy_resolver.load_timeseries(
        tile_id=TILE_ALIGNED, product_type="hls_scenes",
        bands=["Red", "NIR"], chunks=None,
    )
    contract_da = CubeResolver(hls_root, source="HLS").load_timeseries(
        tile_id=TILE_ALIGNED, product_type="hls_scenes",
        bands=["Red", "NIR"], chunks=None,
    )

    assert legacy_da.shape == contract_da.shape
    assert list(legacy_da["band"].values) == list(contract_da["band"].values)
    np.testing.assert_array_equal(legacy_da.values, contract_da.values)
    # The int64 axis is decoded to the same instants as the datetime64 one.
    np.testing.assert_array_equal(
        legacy_da["time"].values.astype("datetime64[ns]"),
        contract_da["time"].values.astype("datetime64[ns]"),
    )


def test_legacy_store_transform_string_is_understood(tmp_path: Path):
    """A JSON-string ``transform`` still yields the correct grid identity.

    Legacy stores are readable, and the ``grid_id`` derived from them equals the
    one a contract store would carry — so an archive can be catalogued in place.
    """
    from hlsgrits.cube_contract import GridSpec

    grid = hls_test_grid(TILE_ALIGNED, size=HLS_SIZE)
    legacy_path = tmp_path / "legacy" / TILE_ALIGNED / "zarr" / "HLS_scenes.zarr"
    _write_legacy_store(
        legacy_path, grid, [hls_band_values(i) for i in range(len(HLS_SCENE_TIMES))]
    )

    import zarr

    attrs = dict(zarr.open_group(str(legacy_path), mode="r").attrs)
    assert isinstance(attrs["transform"], str), "fixture must emulate the legacy form"
    recovered = GridSpec.from_zarr_attrs(attrs, tile_id=TILE_ALIGNED)
    assert recovered.transform == grid.transform
    assert recovered.grid_id(TILE_ALIGNED) == grid.grid_id(TILE_ALIGNED)


def test_no_resampling_helper_refuses_a_mismatched_grid():
    """The band-store helper never silently reshapes or resamples.

    The old ``_resample_hls_to_s1_grid`` logged a warning and wrote the array
    anyway; a shape mismatch now raises, because writing a mis-shaped band would
    corrupt the cube.
    """
    from hlsgrits.scene_zarr import _store_band_native

    import logging

    data = np.zeros((10, 10), dtype=np.float32)
    assert _store_band_native(data, 10, 10, "49QGF", logging.getLogger()) is data
    with pytest.raises(ValueError, match="does not match the Zarr grid"):
        _store_band_native(data, 11, 10, "49QGF", logging.getLogger())

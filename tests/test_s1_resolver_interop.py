"""
Validation requirement 9 — existing supported S1-GRiTS resolver behaviour is not
broken.

The S1-GRiTS repository received **no code changes**. These tests prove that was
sufficient, by driving S1-GRiTS's *own* classes against HLS output:

* ``s1grits.resolver.CubeResolver`` reads an HLS dataset root — query, grid
  grouping, lazy open — because the catalog schema, schema version and grid hash
  are the contract's.
* ``s1grits.ml_loader`` reads an HLS ``items.parquet`` and returns a
  ``(time, band, y, x)`` tensor, because the STAC projection uses S1's property
  keys and relative asset hrefs.
* S1-GRiTS's own root still resolves through its own resolver, unchanged.
* A concatenated HLS+S1 catalog survives S1's helpers, including
  ``validate_collection_mapping`` — which is why HLS product types are prefixed
  rather than reusing S1's ``scenes``/``monthly`` names.

Skipped when ``s1grits`` is not importable.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from conftest import (
    HLS_SCENE_TIMES,
    S1_MONTHLY_TIMES,
    TILE_ALIGNED,
    hls_band_values,
    requires_s1grits,
)

pytestmark = requires_s1grits


# ---------------------------------------------------------------------------
# S1's resolver against HLS output
# ---------------------------------------------------------------------------

def test_s1_resolver_reads_the_hls_catalog(hls_root: Path):
    """S1's own ``CubeResolver`` loads HLS records without modification.

    If the schema version or the canonical column set had drifted,
    ``filter_complete_records`` would silently return nothing here.
    """
    from s1grits.resolver import CubeResolver as S1CubeResolver

    resolver = S1CubeResolver(hls_root)
    assert len(resolver.catalog) == len(HLS_SCENE_TIMES)
    df = resolver.query(tile_id=TILE_ALIGNED)
    assert len(df) == len(HLS_SCENE_TIMES)
    assert set(df["product_type"]) == {"hls_scenes"}


def test_s1_resolver_opens_an_hls_zarr_store(hls_root: Path):
    """S1's ``open`` returns a usable Dataset from an HLS store.

    Requires the contract's Zarr schema: ``datetime64`` time, ``(time, y, x)``
    dimension names, and root-relative ``zarr_path``.
    """
    from s1grits.resolver import CubeResolver as S1CubeResolver

    resolver = S1CubeResolver(hls_root)
    record = resolver.query(tile_id=TILE_ALIGNED).iloc[0]
    ds = resolver.open(record)

    assert {"Red", "NIR", "Fmask"} <= set(ds.data_vars)
    assert ds["Red"].dims == ("time", "y", "x")
    assert np.issubdtype(ds["time"].dtype, np.datetime64)
    # Values are the ones the HLS writer produced (columns 0-3 are NoData).
    assert np.all(
        ds["Red"].isel(time=0).values[:, 4:] == np.float32(hls_band_values(0)["Red"])
    )


def test_s1_resolver_groups_hls_products_by_grid(hls_root: Path):
    """``get_aligned_products`` works, because HLS records carry a real grid_id."""
    from s1grits.resolver import CubeResolver as S1CubeResolver

    resolver = S1CubeResolver(hls_root)
    aligned = resolver.get_aligned_products(TILE_ALIGNED)
    assert set(aligned) == {"hls_scenes"}
    assert len(aligned["hls_scenes"]) == len(HLS_SCENE_TIMES)


def test_s1_resolver_open_stack_works_on_hls(hls_root: Path):
    from s1grits.resolver import CubeResolver as S1CubeResolver

    resolver = S1CubeResolver(hls_root)
    stack = resolver.open_stack(TILE_ALIGNED, ["hls_scenes"])
    assert "Red" in stack.data_vars
    assert stack["Red"].shape[0] == len(HLS_SCENE_TIMES)


def test_s1_validator_accepts_the_hls_catalog(hls_root: Path):
    """S1's own integrity checker finds no grid or Zarr inconsistency.

    Its STAC checks look for S1's per-item JSON layout, which geoparquet mode does
    not produce, so those show up as warnings; the assertion is on the checks that
    describe the data — Zarr presence, attrs, and grid_id agreement.
    """
    from s1grits.catalog_validator import validate_catalog_integrity

    result = validate_catalog_integrity(hls_root, strict=False)
    grid_errors = [e for e in result.errors if "grid_id" in e or "Zarr" in e]
    assert not grid_errors, result.report()


def test_s1_collection_mapping_validator_tolerates_a_merged_catalog(
    hls_root: Path, s1_root: Path
):
    """A concatenated HLS+S1 catalog passes S1's collection-mapping check.

    This is the payoff for prefixing HLS product types (``hls_scenes`` rather than
    ``scenes``): S1's validator iterates only its own four product types, so HLS
    rows are simply not selected. Reusing S1's names would have made every merged
    catalog fail validation.
    """
    from s1grits.canonical_catalog_schema import validate_collection_mapping

    hls_df = pd.read_parquet(hls_root / "catalog.parquet")
    s1_df = pd.read_parquet(s1_root / "catalog.parquet")
    merged = pd.concat([s1_df, hls_df], ignore_index=True)

    errors = validate_collection_mapping(merged, raise_on_error=True)
    assert errors == []


def test_s1_filter_complete_records_keeps_hls_rows(hls_root: Path):
    from s1grits.canonical_catalog_schema import filter_complete_records

    df = pd.read_parquet(hls_root / "catalog.parquet")
    kept = filter_complete_records(df, require_grid=True)
    assert len(kept) == len(HLS_SCENE_TIMES)


# ---------------------------------------------------------------------------
# S1's ml_loader against the HLS STAC projection
# ---------------------------------------------------------------------------

def test_s1_ml_loader_queries_the_hls_geoparquet(hls_root: Path):
    """S1's geoparquet query filters HLS items by tile and time."""
    import s1grits.ml_loader as ml

    df = ml.query_items(
        hls_root, collection="hlsgrits-scenes", tile=TILE_ALIGNED,
    )
    assert len(df) == len(HLS_SCENE_TIMES)
    assert set(df["mgrs:tile_id"]) == {TILE_ALIGNED}

    february = ml.query_items(
        hls_root, collection="hlsgrits-scenes", tile=TILE_ALIGNED,
        time=("2024-02-01", "2024-02-29"),
    )
    assert len(february) == 2


def test_s1_ml_loader_loads_an_hls_tensor(hls_root: Path):
    """End-to-end through S1's loader: geoparquet -> Zarr -> model-ready tensor.

    Exercises the parts of the STAC contract that matter to it: an ``assets.zarr``
    href relative to the parquet's own directory, and a ``proj:epsg`` property.
    """
    import s1grits.ml_loader as ml

    da = ml.load_timeseries(
        hls_root, collection="hlsgrits-scenes", tile=TILE_ALIGNED,
        bands=["Red", "NIR"],
    )
    assert da.dims == ("time", "band", "y", "x")
    assert [str(b) for b in da["band"].values] == ["Red", "NIR"]
    assert da.shape[0] == len(HLS_SCENE_TIMES)
    assert np.all(
        da.sel(band="Red").isel(time=0).values[:, 4:]
        == np.float32(hls_band_values(0)["Red"])
    )


def test_s1_ml_loader_samples_patches_from_hls(hls_root: Path):
    """S1's patch sampler runs on an HLS cube unchanged."""
    import s1grits.ml_loader as ml

    da = ml.load_timeseries(
        hls_root, collection="hlsgrits-scenes", tile=TILE_ALIGNED, bands=["Red", "NIR"]
    )
    patches = ml.sample_patches(da, patch_size=32, mode="grid")
    assert patches.ndim == 5                          # (N, time, band, ph, pw)
    assert patches.shape[1:] == (len(HLS_SCENE_TIMES), 2, 32, 32)
    assert patches.shape[0] == 9                      # 96/32 squared


# ---------------------------------------------------------------------------
# S1's own root, unchanged
# ---------------------------------------------------------------------------

def test_s1_resolver_still_works_on_an_s1_root(s1_root: Path):
    """The S1 archive shape keeps resolving through S1's own code."""
    from s1grits.resolver import CubeResolver as S1CubeResolver

    resolver = S1CubeResolver(s1_root)
    assert len(resolver.catalog) == len(S1_MONTHLY_TIMES)
    df = resolver.query(tile_id=TILE_ALIGNED, product_type="smonthly")
    assert len(df) == len(S1_MONTHLY_TIMES)

    ds = resolver.open(df.iloc[0])
    assert {"VV_dB", "VH_dB"} <= set(ds.data_vars)
    assert ds["VV_dB"].dims == ("time", "y", "x")

    aligned = resolver.get_aligned_products(TILE_ALIGNED, ["smonthly"])
    assert set(aligned) == {"smonthly"}


def test_s1_resolver_direction_filter_still_works(s1_root: Path):
    from s1grits.resolver import CubeResolver as S1CubeResolver

    resolver = S1CubeResolver(s1_root)
    assert len(resolver.query(direction="DESCENDING")) == len(S1_MONTHLY_TIMES)
    assert resolver.query(direction="ASCENDING").empty


def test_hls_resolver_and_s1_resolver_agree_on_an_s1_root(s1_root: Path):
    """Both resolvers must return the same records and the same pixels.

    The strongest statement of compatibility: pointed at the same S1 root, the two
    independent implementations agree.
    """
    from s1grits.resolver import CubeResolver as S1CubeResolver

    from hlsgrits.resolver import CubeResolver as HLSCubeResolver

    s1_view = S1CubeResolver(s1_root)
    hls_view = HLSCubeResolver(s1_root)

    s1_df = s1_view.query(tile_id=TILE_ALIGNED, product_type="smonthly")
    hls_df = hls_view.query(tile_id=TILE_ALIGNED, product_type="smonthly")
    assert list(s1_df["item_id"]) == list(hls_df["item_id"])
    assert list(s1_df["grid_id"]) == list(hls_df["grid_id"])

    s1_ds = s1_view.open(s1_df.iloc[0])
    hls_da = hls_view.load_timeseries(
        tile_id=TILE_ALIGNED, product_type="smonthly", bands=["VV_dB"], chunks=None
    )
    np.testing.assert_array_equal(
        hls_da.sel(band="VV_dB").values, s1_ds["VV_dB"].values
    )


def test_merged_catalog_resolves_through_the_hls_resolver(
    hls_root: Path, s1_root: Path, tmp_path: Path
):
    """A physically merged catalog is queryable per source — without merging data.

    This is only a demonstration that the schemas concatenate. The architecture
    does **not** rely on it: the normal path keeps each root as its own source of
    truth and joins them virtually via ``MultiSourceResolver``.
    """
    merged_root = tmp_path / "merged_view"
    merged_root.mkdir()
    # Symlink the tile trees so nothing is duplicated on disk.
    for src in (s1_root, hls_root):
        for tile_dir in src.glob("*/"):
            if not tile_dir.is_dir() or tile_dir.name == "collections":
                continue
            target = merged_root / f"{tile_dir.name}_{src.name}"
            target.symlink_to(tile_dir.resolve(), target_is_directory=True)

    from hlsgrits.cube_contract import HLS_CATALOG_COLUMNS

    frames = []
    for src in (s1_root, hls_root):
        df = pd.read_parquet(src / "catalog.parquet").copy()
        # Repoint each root-relative path at this root's symlinked tile directory.
        df["zarr_path"] = df.apply(
            lambda r, src=src: f"{r['tile_id']}_{src.name}/"
            + "/".join(str(r["zarr_path"]).split("/")[1:]),
            axis=1,
        )
        frames.append(df)
    merged = pd.concat(frames, ignore_index=True).reindex(
        columns=HLS_CATALOG_COLUMNS
    )
    merged.to_parquet(merged_root / "catalog.parquet", index=False)

    from hlsgrits.resolver import CubeResolver

    resolver = CubeResolver(merged_root)
    assert len(resolver.query(source="S1")) == len(S1_MONTHLY_TIMES)
    assert len(resolver.query(source="HLS")) == len(HLS_SCENE_TIMES)

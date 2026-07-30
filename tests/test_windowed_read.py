"""
Validation requirement 8 — windowed loading does not require reading a complete
tile.

This is measured, not asserted from the API shape. A counting Zarr store records
every chunk fetched, so the test can compare the chunks a windowed read touches
against the chunks a full-tile read touches. Anything that quietly materialised
the whole cube — an eager ``[:]``, a ``.values`` before the subset, a dask
rechunk — would show up here immediately.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from conftest import TILE_ALIGNED, build_hls_root
from hlsgrits.cube_contract import HLS_TIME_COORDS, NON_BAND_VARS
from hlsgrits.multimodal import MultiModalCube
from hlsgrits.resolver import CubeResolver


import zarr.storage


class CountingStore(zarr.storage.LocalStore):
    """A ``LocalStore`` that records every key any of its instances reads.

    Subclassing rather than wrapping, because zarr validates that a store *is* a
    ``Store``. The tally is **class-level** on purpose: zarr re-instantiates the
    store internally (``with_read_only()``), so a per-instance counter would miss
    the reads that actually happen. Chunk keys carry the ``/c/`` segment zarr v3
    uses for chunk addresses, which is what separates real pixel I/O from
    metadata reads.
    """

    reads: list[str] = []

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)

    async def get(self, key, *args, **kwargs):  # type: ignore[override]
        CountingStore.reads.append(str(key))
        return await super().get(key, *args, **kwargs)

    @classmethod
    def chunk_reads(cls) -> list[str]:
        """Chunk fetches of **data bands** only.

        Coordinate arrays (``x``, ``y``, ``time``) and the per-time auxiliary
        coordinates are excluded: xarray reads them eagerly on open to build the
        index, which is correct behaviour and independent of the window. Counting
        them would drown out the signal this test is after — how much *pixel* data
        a windowed read pulls.
        """
        out = []
        for key in cls.reads:
            if "/c/" not in key and "/c." not in key:
                continue
            array_name = key.split("/")[0]
            if array_name in NON_BAND_VARS or array_name in HLS_TIME_COORDS:
                continue
            out.append(key)
        return out

    @classmethod
    def reset(cls) -> None:
        cls.reads = []


@pytest.fixture()
def counting_resolver(hls_root: Path):
    """A resolver whose Zarr stores count their chunk reads."""
    CountingStore.reset()
    resolver = CubeResolver(
        hls_root, source="HLS", store_factory=lambda path: CountingStore(str(path))
    )
    yield resolver
    CountingStore.reset()


def _chunk_count(resolver: CubeResolver, **load_kwargs) -> int:
    """Load, force computation, and return the number of chunks fetched."""
    CountingStore.reset()
    da = resolver.load_timeseries(
        tile_id=TILE_ALIGNED, product_type="hls_scenes", **load_kwargs
    )
    _ = np.asarray(da.values)          # force the dask graph
    return len(CountingStore.chunk_reads())


def test_windowed_read_touches_fewer_chunks_than_a_full_read(counting_resolver):
    """The core measurement: a small window must not pull the whole tile.

    The fixture store is 96x96 with 32x32 spatial chunks, i.e. a 3x3 chunk grid
    per band per time step. A 16x16 window inside one chunk must fetch exactly one
    spatial chunk per band/time, against nine for the full extent.
    """
    resolver = counting_resolver

    full = _chunk_count(resolver, bands=["Red"])
    windowed = _chunk_count(resolver, bands=["Red"], window=(0, 0, 16, 16))

    assert windowed > 0, "the window read nothing at all"
    assert windowed < full, (
        f"windowed read fetched {windowed} chunks, full read {full} — the window "
        f"is not restricting I/O"
    )
    # 4 time steps x 1 spatial chunk vs 4 x 9.
    assert windowed == 4
    assert full == 36


def test_a_window_spanning_two_chunks_reads_two(counting_resolver):
    """The count tracks the geometry, so the saving is real and predictable."""
    resolver = counting_resolver
    # Starting at column 24 with width 16 straddles the 0-31 and 32-63 chunks.
    straddling = _chunk_count(resolver, bands=["Red"], window=(0, 24, 16, 16))
    assert straddling == 8, "4 time steps x 2 spatial chunks"


def test_time_subsetting_also_restricts_chunks(counting_resolver):
    """Time is chunked at 1, so a time slice cuts I/O proportionally."""
    resolver = counting_resolver
    all_steps = _chunk_count(resolver, bands=["Red"], window=(0, 0, 16, 16))
    one_month = _chunk_count(
        resolver, bands=["Red"], window=(0, 0, 16, 16),
        time=("2024-01-01", "2024-01-31"),
    )
    assert one_month == 1
    assert one_month < all_steps


def test_band_selection_restricts_chunks(counting_resolver):
    """Unselected bands are never fetched."""
    resolver = counting_resolver
    one_band = _chunk_count(resolver, bands=["Red"], window=(0, 0, 16, 16))
    two_bands = _chunk_count(
        resolver, bands=["Red", "NIR"], window=(0, 0, 16, 16)
    )
    assert two_bands == 2 * one_band


def test_lazy_load_reads_no_chunks_at_all(counting_resolver):
    """Building the request must be pure metadata — an index, not a copy."""
    resolver = counting_resolver
    CountingStore.reset()
    da = resolver.load_timeseries(
        tile_id=TILE_ALIGNED, product_type="hls_scenes",
        bands=["Red", "NIR"], window=(0, 0, 32, 32),
    )
    assert da.shape[-2:] == (32, 32)
    assert len(CountingStore.chunk_reads()) == 0, (
        "opening and slicing must not fetch any pixel data"
    )


def test_windowed_values_equal_the_same_slice_of_a_full_read(counting_resolver):
    """Restricting I/O must not change a single value."""
    resolver = counting_resolver
    full = resolver.load_timeseries(
        tile_id=TILE_ALIGNED, product_type="hls_scenes", bands=["Red"], chunks=None
    )
    windowed = resolver.load_timeseries(
        tile_id=TILE_ALIGNED, product_type="hls_scenes",
        bands=["Red"], window=(8, 12, 16, 20), chunks=None,
    )
    np.testing.assert_array_equal(
        windowed.values, full.values[:, :, 8:24, 12:32]
    )


def test_multimodal_windowed_read_is_also_partial(hls_root: Path, s1_root: Path):
    """The dual-modality path inherits the windowing, on both sources."""
    CountingStore.reset()
    cube = MultiModalCube(
        {"HLS": hls_root, "S1": s1_root},
        store_factory=lambda path: CountingStore(str(path)),
    )

    sample = cube.load(tile_id=TILE_ALIGNED, window=(0, 0, 16, 16))
    assert len(CountingStore.chunk_reads()) == 0, "must stay lazy"

    materialised = sample.to_numpy()
    windowed_chunks = len(CountingStore.chunk_reads())
    assert materialised.s1.shape[-2:] == (16, 16)

    CountingStore.reset()
    cube.load(tile_id=TILE_ALIGNED).to_numpy()
    full_chunks = len(CountingStore.chunk_reads())

    assert 0 < windowed_chunks < full_chunks, (
        f"windowed multimodal read fetched {windowed_chunks} chunks vs "
        f"{full_chunks} for the full tile"
    )


def test_a_large_tile_window_is_bounded(tmp_path: Path):
    """Sanity check at a larger size: cost scales with the window, not the tile.

    Uses a 512x512 store with 64x64 chunks so the ratio is unambiguous — a 64x64
    window is 1/64th of the area and must read on the order of 1/64th of the
    chunks, not all of them.
    """
    import pandas as pd

    root = build_hls_root(
        tmp_path / "big", times=[pd.Timestamp("2024-01-12T03:11:21")], size=512
    )
    resolver = CubeResolver(
        root, source="HLS", store_factory=lambda path: CountingStore(str(path))
    )

    def count(**kwargs) -> int:
        CountingStore.reset()
        da = resolver.load_timeseries(
            tile_id=TILE_ALIGNED, product_type="hls_scenes", bands=["Red"], **kwargs
        )
        _ = np.asarray(da.values)
        return len(CountingStore.chunk_reads())

    full = count()
    windowed = count(window=(128, 128, 64, 64))
    assert windowed <= 4, f"a 64x64 window should touch a handful of chunks, got {windowed}"
    assert full >= 16
    assert windowed < full / 4

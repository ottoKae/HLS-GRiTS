"""
Contract parity with S1-GRiTS (validation requirement 9, foundation).

The interop contract is enforced by *equal values*, not by a shared import — the
two repositories stay independent. These tests are what makes that safe: if
S1-GRiTS ever changes its grid-hash algorithm, its canonical column list, or its
schema version, these fail loudly instead of the two archives silently drifting
into a state where a merged catalog looks fine but resolves to nothing.

Skipped when ``s1grits`` is not importable, so the suite never hard-depends on
the sibling repository.
"""

from __future__ import annotations

import random

import pytest

from conftest import requires_s1grits
from hlsgrits.cube_contract import (
    CONTRACT_CATALOG_COLUMNS,
    CONTRACT_SCHEMA_VERSION,
    GRID_ID_VERSION,
    HLS_CATALOG_COLUMNS,
    HLS_EXTENSION_COLUMNS,
    format_grid_name,
    make_grid_id,
)


def _random_grids(n: int = 200):
    """Deterministic pseudo-random grid parameters spanning realistic values."""
    rng = random.Random(20240730)
    for _ in range(n):
        tile = f"{rng.randint(1, 60):02d}{rng.choice('CMNSX')}KE"
        epsg = f"EPSG:{rng.choice([32601, 32633, 32650, 32717, 32746, 4326])}"
        res = rng.choice([10.0, 20.0, 30.0, 0.00025])
        ox = rng.randrange(100000, 800000, 10) * 1.0
        oy = rng.randrange(1000000, 9000000, 10) * 1.0
        w, h = rng.randint(64, 4096), rng.randint(64, 4096)
        yield tile, epsg, [res, 0.0, ox, 0.0, -res, oy], w, h


def test_hls_schema_is_a_superset_of_the_contract():
    """HLS columns start with the canonical block, then the HLS extensions.

    Order matters: it is the parquet write order, and keeping the canonical block
    first and unmodified is what lets an HLS catalog be concatenated with an S1
    one without column surgery.
    """
    assert HLS_CATALOG_COLUMNS[: len(CONTRACT_CATALOG_COLUMNS)] == CONTRACT_CATALOG_COLUMNS
    assert HLS_CATALOG_COLUMNS[len(CONTRACT_CATALOG_COLUMNS):] == HLS_EXTENSION_COLUMNS
    assert len(set(HLS_CATALOG_COLUMNS)) == len(HLS_CATALOG_COLUMNS), "duplicate column"


@requires_s1grits
def test_canonical_columns_match_s1grits():
    from s1grits.canonical_catalog_schema import CANONICAL_CATALOG_COLUMNS

    assert CONTRACT_CATALOG_COLUMNS == CANONICAL_CATALOG_COLUMNS


@requires_s1grits
def test_schema_version_matches_s1grits():
    """A version skew would make S1's resolver drop every HLS row.

    ``s1grits.CubeResolver`` filters ``schema_version == SCHEMA_VERSION``, so an
    HLS catalog written at a different version is invisible to it — with no error.
    """
    from s1grits.canonical_catalog_schema import GRID_ID_VERSION as S1_GID
    from s1grits.canonical_catalog_schema import SCHEMA_VERSION as S1_SCHEMA

    assert CONTRACT_SCHEMA_VERSION == S1_SCHEMA
    assert GRID_ID_VERSION == S1_GID


@requires_s1grits
def test_grid_id_is_bit_identical_to_s1grits():
    """The grid hash must agree for every input shape S1 supports."""
    from s1grits.canonical_catalog_schema import make_grid_id as s1_make_grid_id

    for tile, crs, transform, w, h in _random_grids():
        res = abs(transform[0])
        assert make_grid_id(tile, crs, transform, w, h) == s1_make_grid_id(
            tile, crs, transform, w, h
        )
        assert make_grid_id(
            tile, crs, transform, w, h, resolution=[res, res]
        ) == s1_make_grid_id(tile, crs, transform, w, h, resolution=[res, res])
        assert make_grid_id(
            tile, crs, transform, w, h, resolution=res
        ) == s1_make_grid_id(tile, crs, transform, w, h, resolution=res)


@requires_s1grits
def test_grid_name_is_identical_to_s1grits():
    from s1grits.canonical_catalog_schema import _format_grid_name as s1_format

    for tile, crs, transform, _w, _h in _random_grids(60):
        assert format_grid_name(tile, transform, crs) == s1_format(tile, transform, crs)


def test_grid_id_is_crs_representation_independent():
    """Different spellings of one CRS must hash the same.

    Without this, an archive that records ``32650`` and one that records
    ``EPSG:32650`` would never be recognised as sharing a grid.
    """
    transform = [30.0, 0.0, 699960.0, 0.0, -30.0, 2600040.0]
    ids = {
        make_grid_id("49QGF", crs, transform, 3660, 3660, resolution=[30.0, 30.0])
        for crs in ("EPSG:32649", "32649", "epsg:32649")
    }
    assert len(ids) == 1


def test_grid_id_changes_with_every_grid_parameter():
    """The hash must be sensitive to each field it claims to describe."""
    base = dict(
        tile_id="49QGF", crs="EPSG:32649",
        transform=[30.0, 0.0, 699960.0, 0.0, -30.0, 2600040.0],
        width=3660, height=3660, resolution=[30.0, 30.0],
    )
    reference = make_grid_id(**base)
    variants = [
        {**base, "tile_id": "49QGG"},
        {**base, "crs": "EPSG:32650"},
        {**base, "transform": [30.0, 0.0, 699990.0, 0.0, -30.0, 2600040.0]},
        {**base, "transform": [30.0, 0.0, 699960.0, 0.0, -30.0, 2600070.0]},
        {**base, "width": 3661},
        {**base, "height": 3661},
        {**base, "resolution": [20.0, 20.0]},
    ]
    for variant in variants:
        assert make_grid_id(**variant) != reference, variant


@requires_s1grits
def test_s1_resolver_accepts_the_hls_column_set():
    """S1's own record normaliser must round-trip a contract HLS record.

    Proves the shared block really is S1's: normalising an HLS record with S1's
    function preserves the identity fields the resolver keys on.
    """
    from s1grits.canonical_catalog_schema import normalize_catalog_record as s1_norm

    from hlsgrits.canonical_catalog import normalize_catalog_record

    record = normalize_catalog_record({
        "item_id": "49QGF_HLS_scenes_20240112T031121",
        "collection_id": "hlsgrits-scenes",
        "product_type": "hls_scenes",
        "product_label": "scenes_L30_20240112T031121",
        "tile_id": "49QGF",
        "crs": "EPSG:32649",
        "transform": [30.0, 0.0, 699960.0, 0.0, -30.0, 2600040.0],
        "width": 3660,
        "height": 3660,
        "bands": ["Red", "NIR"],
    })
    s1_view = s1_norm(record)
    assert s1_view["grid_id"] == record["grid_id"]
    assert s1_view["schema_version"] == record["schema_version"]
    assert s1_view["tile_id"] == "49QGF"
    assert s1_view["zarr_path"] == record["zarr_path"]

"""
Validation requirements 6 and 7 — catalog paths stay valid when the dataset root
moves, and tile-level catalogs can be rebuilt or merged into a global catalog.

The two requirements share one mechanism: **nothing is ever stored absolute**.
Per-tile catalogs hold tile-directory-relative paths, the global catalog holds
root-relative paths, and ``rebase_catalog_paths`` is the (idempotent) bridge.
That is what makes a ``mv`` of the dataset a non-event.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from conftest import HLS_SCENE_TIMES, TILE_ALIGNED, build_hls_root
from hlsgrits.canonical_catalog import (
    HLS_CATALOG_COLUMNS,
    SCHEMA_VERSION,
    load_tile_catalog,
    merge_tile_catalogs,
    normalize_catalog_record,
)
from hlsgrits.catalog_resync import resync_catalog, scan_tile
from hlsgrits.catalog_validator import validate_catalog_integrity
from hlsgrits.cube_contract import (
    CATALOG_PATH_COLUMNS,
    is_relative_asset_path,
    rebase_catalog_paths,
)
from hlsgrits.resolver import CubeResolver


# ---------------------------------------------------------------------------
# requirement 6: relocatable roots
# ---------------------------------------------------------------------------

def test_every_catalog_path_is_relative(hls_root: Path):
    for catalog in [hls_root / "catalog.parquet", *hls_root.glob("*/catalog.parquet")]:
        df = pd.read_parquet(catalog)
        for col in CATALOG_PATH_COLUMNS:
            if col not in df.columns:
                continue
            offenders = [v for v in df[col] if not is_relative_asset_path(v)]
            assert not offenders, f"{catalog}:{col} has absolute paths {offenders}"


def test_catalog_still_resolves_after_the_root_moves(hls_root: Path, tmp_path: Path):
    """Copy the dataset elsewhere and load it without touching the catalog."""
    original = CubeResolver(hls_root).load_timeseries(
        tile_id=TILE_ALIGNED, product_type="hls_scenes", bands=["Red"], chunks=None
    )

    moved = tmp_path / "relocated" / "deeper" / "cube"
    moved.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(hls_root, moved)

    relocated = CubeResolver(moved).load_timeseries(
        tile_id=TILE_ALIGNED, product_type="hls_scenes", bands=["Red"], chunks=None
    )
    np.testing.assert_array_equal(relocated.values, original.values)
    assert str(moved) in relocated.attrs["zarr_path"]


def test_stac_hrefs_still_resolve_after_the_root_moves(hls_root: Path, tmp_path: Path):
    """STAC asset hrefs are relative to the collection directory, so they travel."""
    moved = tmp_path / "moved_stac"
    shutil.copytree(hls_root, moved)

    for coll_dir in (moved / "collections").iterdir():
        items = coll_dir / "items.parquet"
        if not items.exists():
            continue
        table = pd.read_parquet(items, columns=["id", "assets"])
        assert len(table) > 0
        for _, row in table.iterrows():
            href = row["assets"]["zarr"]["href"]
            assert not Path(href).is_absolute()
            assert (coll_dir / href).exists(), f"{row['id']}: {href} does not resolve"


def test_validator_is_clean_on_a_relocated_root(hls_root: Path, tmp_path: Path):
    moved = tmp_path / "validated_move"
    shutil.copytree(hls_root, moved)
    result = validate_catalog_integrity(moved, strict=True)
    assert result.valid, result.report()


def test_validator_rejects_an_absolute_path(hls_root: Path, tmp_path: Path):
    """An absolute path is a hard error — it is what breaks relocation."""
    broken = tmp_path / "absolute"
    shutil.copytree(hls_root, broken)
    catalog = broken / "catalog.parquet"
    df = pd.read_parquet(catalog)
    df.loc[0, "zarr_path"] = str((broken / df.loc[0, "zarr_path"]).resolve())
    df.to_parquet(catalog, index=False)

    result = validate_catalog_integrity(broken)
    assert not result.valid
    assert any("is absolute" in e for e in result.errors), result.report()


def test_rebase_is_idempotent():
    """Rebasing twice must not double-prefix — the merge relies on this."""
    df = pd.DataFrame({
        "zarr_path": ["hls_scenes_L30/zarr/a.zarr"],
        "cog_path": [None],
        "preview_path": [""],
        "item_path": ["items/scenes_L30/x.json"],
    })
    once = rebase_catalog_paths(df.copy(), TILE_ALIGNED)
    twice = rebase_catalog_paths(once.copy(), TILE_ALIGNED)
    assert once["zarr_path"].iloc[0] == f"{TILE_ALIGNED}/hls_scenes_L30/zarr/a.zarr"
    assert twice["zarr_path"].iloc[0] == once["zarr_path"].iloc[0]
    assert twice["item_path"].iloc[0] == once["item_path"].iloc[0]
    # Nulls and empties pass through untouched.
    assert twice["cog_path"].iloc[0] is None
    assert twice["preview_path"].iloc[0] == ""


def test_rebase_handles_windows_separators():
    df = pd.DataFrame({"zarr_path": [r"hls_scenes_L30\zarr\a.zarr"]})
    out = rebase_catalog_paths(df, TILE_ALIGNED)
    assert out["zarr_path"].iloc[0] == f"{TILE_ALIGNED}/hls_scenes_L30/zarr/a.zarr"


# ---------------------------------------------------------------------------
# requirement 7: rebuild and merge
# ---------------------------------------------------------------------------

def test_scan_tile_rebuilds_records_from_the_store_alone(hls_root: Path):
    """The Zarr store is the source of truth; no catalog is consulted."""
    df = scan_tile(hls_root / TILE_ALIGNED)
    assert len(df) == len(HLS_SCENE_TIMES)
    assert list(df.columns) == HLS_CATALOG_COLUMNS
    assert set(df["product_type"]) == {"hls_scenes"}
    # Paths are tile-relative at this level.
    assert all(not p.startswith(TILE_ALIGNED) for p in df["zarr_path"])


def test_rebuilt_catalog_grid_id_matches_the_store(hls_root: Path):
    """The invariant the resolver depends on: catalog grid == store grid."""
    import zarr

    df = pd.read_parquet(hls_root / "catalog.parquet")
    for _, row in df.iterrows():
        group = zarr.open_group(str(hls_root / row["zarr_path"]), mode="r")
        assert row["grid_id"] == group.attrs["grid_id"]


def test_resync_is_idempotent(hls_root: Path, tmp_path: Path):
    """Running resync twice must produce the same catalog, byte for byte."""
    workdir = tmp_path / "idempotent"
    shutil.copytree(hls_root, workdir)

    first = resync_catalog(workdir, write_stac=True)
    df_first = pd.read_parquet(workdir / "catalog.parquet")
    second = resync_catalog(workdir, write_stac=True)
    df_second = pd.read_parquet(workdir / "catalog.parquet")

    assert first["total_records"] == second["total_records"]
    # created_at is a fresh timestamp on every normalisation, so compare the rest.
    stable = [c for c in df_first.columns if c != "created_at"]
    pd.testing.assert_frame_equal(df_first[stable], df_second[stable])


def test_tile_catalogs_merge_into_the_global_catalog(tmp_path: Path):
    """Two tiles, two per-tile catalogs, one global catalog with rebased paths."""
    root = build_hls_root(tmp_path / "two_tiles", tiles=(TILE_ALIGNED, "46SEG"))

    per_tile = sorted(p.parent.name for p in root.glob("*/catalog.parquet"))
    assert per_tile == sorted([TILE_ALIGNED, "46SEG"])

    global_df = pd.read_parquet(root / "catalog.parquet")
    assert len(global_df) == 2 * len(HLS_SCENE_TIMES)
    assert set(global_df["tile_id"]) == {TILE_ALIGNED, "46SEG"}
    # Every global path now starts with its tile directory.
    for _, row in global_df.iterrows():
        assert row["zarr_path"].startswith(f"{row['tile_id']}/")
        assert (root / row["zarr_path"]).exists()

    # And a per-tile catalog keeps its tile-relative form.
    tile_df = load_tile_catalog(root, TILE_ALIGNED)
    assert not tile_df["zarr_path"].iloc[0].startswith(TILE_ALIGNED)


def test_merge_skips_the_global_catalog_itself(hls_root: Path, tmp_path: Path):
    """Merging must never fold the previous global catalog into itself."""
    workdir = tmp_path / "self_merge"
    shutil.copytree(hls_root, workdir)
    before = len(pd.read_parquet(workdir / "catalog.parquet"))
    merge_tile_catalogs(workdir)
    merge_tile_catalogs(workdir)
    after = len(pd.read_parquet(workdir / "catalog.parquet"))
    assert after == before


def test_resync_drops_records_whose_store_is_gone(hls_root: Path, tmp_path: Path):
    """Authoritative reconcile: the catalog mirrors what is on disk."""
    workdir = tmp_path / "pruned"
    shutil.copytree(hls_root, workdir)
    assert len(pd.read_parquet(workdir / "catalog.parquet")) == len(HLS_SCENE_TIMES)

    shutil.rmtree(workdir / TILE_ALIGNED / "hls_scenes_L30" / "zarr")
    result = resync_catalog(workdir, write_stac=True)
    assert not result["success"], "with no stores left there is nothing to catalog"
    assert not (workdir / TILE_ALIGNED / "catalog.parquet").exists()


def test_resync_prunes_stale_collections(hls_root: Path, tmp_path: Path):
    workdir = tmp_path / "stale_collection"
    shutil.copytree(hls_root, workdir)
    orphan = workdir / "collections" / "hlsgrits-monthly"
    orphan.mkdir(parents=True, exist_ok=True)
    (orphan / "collection.json").write_text("{}", encoding="utf-8")

    resync_catalog(workdir, write_stac=True)
    assert not orphan.exists(), "a collection with no records must be pruned"
    assert (workdir / "collections" / "hlsgrits-scenes").exists()


def test_catalog_only_mode_removes_every_stac_artifact(hls_root: Path, tmp_path: Path):
    workdir = tmp_path / "catalog_only"
    shutil.copytree(hls_root, workdir)
    result = resync_catalog(workdir, write_stac=False)
    assert result["success"]
    assert result["stac"] is False
    assert not (workdir / "collections").exists()
    assert not (workdir / "catalog.json").exists()
    assert (workdir / "catalog.parquet").exists()
    # And the data is untouched.
    assert CubeResolver(workdir).query(tile_id=TILE_ALIGNED).shape[0] == len(
        HLS_SCENE_TIMES
    )


def test_json_stac_format_writes_per_item_files(hls_root: Path, tmp_path: Path):
    workdir = tmp_path / "json_stac"
    shutil.copytree(hls_root, workdir)
    result = resync_catalog(workdir, write_stac=True, stac_format="json")
    assert result["stac_format"] == "json"

    items = sorted(workdir.glob(f"{TILE_ALIGNED}/items/*/*.json"))
    assert len(items) == len(HLS_SCENE_TIMES)
    item = json.loads(items[0].read_text(encoding="utf-8"))
    assert item["type"] == "Feature"
    assert item["collection"] == "hlsgrits-scenes"
    # Hrefs resolve relative to the item's own directory.
    href = item["assets"]["zarr"]["href"]
    assert (items[0].parent / href).exists()
    # And the geoparquet from the previous format is gone.
    assert not (workdir / "collections" / "hlsgrits-scenes" / "items.parquet").exists()


def test_invalid_stac_format_is_rejected(hls_root: Path):
    result = resync_catalog(hls_root, stac_format="csv")
    assert not result["success"]
    assert "Invalid stac_format" in result["message"]


def test_flat_legacy_layout_is_catalogued(tmp_path: Path):
    """``{TILE}/zarr/*.zarr`` is scanned as well as ``{TILE}/{label}/zarr/*.zarr``."""
    root = build_hls_root(tmp_path / "flat", product_dir="zarr_shim")
    # Move the store into the historical flat position.
    src = root / TILE_ALIGNED / "zarr_shim" / "zarr"
    dst = root / TILE_ALIGNED / "zarr"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(dst))
    shutil.rmtree(root / TILE_ALIGNED / "zarr_shim")

    result = resync_catalog(root, write_stac=False)
    assert result["success"], result["message"]
    df = pd.read_parquet(root / "catalog.parquet")
    assert len(df) == len(HLS_SCENE_TIMES)
    assert all(p.startswith(f"{TILE_ALIGNED}/zarr/") for p in df["zarr_path"])


# ---------------------------------------------------------------------------
# schema hygiene
# ---------------------------------------------------------------------------

def test_normalize_recomputes_a_wrong_grid_id():
    """A supplied grid_id is never trusted over the spatial parameters.

    This is the guard against the class of bug the old pipeline had: a record
    whose transform came from one source and whose grid_id came from another.
    """
    record = normalize_catalog_record({
        "item_id": "x", "product_type": "hls_scenes", "tile_id": TILE_ALIGNED,
        "crs": "EPSG:32649",
        "transform": [30.0, 0.0, 699960.0, 0.0, -30.0, 2600040.0],
        "width": 3660, "height": 3660,
        "grid_id": "deadbeefcafe",       # deliberately wrong
    })
    assert record["grid_id"] != "deadbeefcafe"
    assert record["grid_name"] == f"{TILE_ALIGNED}_native_30m"
    assert record["resolution_x"] == 30.0


def test_normalize_maps_legacy_identifiers():
    record = normalize_catalog_record({
        "item_id": "x", "product_type": "scenes",
        "collection_id": "hls-grits-scenes", "tile_id": TILE_ALIGNED,
        "product_label": "scenes_L30_20240101T000000",
    })
    assert record["product_type"] == "hls_scenes"
    assert record["collection_id"] == "hlsgrits-scenes"
    assert record["data_source"] == "HLS"
    assert record["schema_version"] == SCHEMA_VERSION
    assert record["item_path"] == "items/scenes_L30_20240101T000000/x.json"
    assert record["created_at"] and record["software_version"]


def test_normalize_accepts_a_json_string_transform():
    record = normalize_catalog_record({
        "item_id": "x", "product_type": "hls_scenes", "tile_id": TILE_ALIGNED,
        "crs": "EPSG:32649", "width": 3660, "height": 3660,
        "transform": "[30.0, 0.0, 699960.0, 0.0, -30.0, 2600040.0]",
    })
    assert isinstance(record["transform"], list)
    assert record["grid_id"]


def test_normalize_orders_bands_canonically():
    record = normalize_catalog_record({
        "item_id": "x", "product_type": "hls_scenes",
        "bands": ["Fmask", "NIR", "Red", "x", "time"],
    })
    assert json.loads(record["bands"]) == ["Red", "NIR", "Fmask"]


def test_upsert_replaces_by_identity(tmp_path: Path):
    from hlsgrits.canonical_catalog import upsert_catalog

    base = tmp_path / "upsert"
    record = {
        "item_id": "a", "product_type": "hls_scenes", "tile_id": TILE_ALIGNED,
        "granule_id": "HLS.L30.T49QGF.2024012T031121.v2.0",
        "datetime": pd.Timestamp("2024-01-12"), "status": "partial",
    }
    upsert_catalog(base, TILE_ALIGNED, record)
    upsert_catalog(base, TILE_ALIGNED, {**record, "status": "complete"})

    df = load_tile_catalog(base, TILE_ALIGNED)
    assert len(df) == 1
    assert df["status"].iloc[0] == "complete"

    # A different granule is a different record.
    upsert_catalog(base, TILE_ALIGNED, {**record, "granule_id": "other"})
    assert len(load_tile_catalog(base, TILE_ALIGNED)) == 2


def test_empty_tile_catalog_has_the_canonical_columns(tmp_path: Path):
    df = load_tile_catalog(tmp_path, "00XXX")
    assert list(df.columns) == HLS_CATALOG_COLUMNS
    assert df.empty


def test_validator_detects_a_grid_id_mismatch(hls_root: Path, tmp_path: Path):
    """The check that catches georeferencing provenance errors."""
    broken = tmp_path / "grid_mismatch"
    shutil.copytree(hls_root, broken)
    catalog = broken / "catalog.parquet"
    df = pd.read_parquet(catalog)
    df["grid_id"] = "0123456789ab"
    df.to_parquet(catalog, index=False)

    result = validate_catalog_integrity(broken)
    assert not result.valid
    assert any("grid_id mismatch" in e for e in result.errors), result.report()


def test_validator_detects_a_missing_store(hls_root: Path, tmp_path: Path):
    broken = tmp_path / "missing_store"
    shutil.copytree(hls_root, broken)
    shutil.rmtree(broken / TILE_ALIGNED / "hls_scenes_L30" / "zarr")
    result = validate_catalog_integrity(broken, strict=True)
    assert not result.valid
    assert any("Zarr missing" in e for e in result.errors), result.report()


def test_validator_detects_a_bad_status(hls_root: Path, tmp_path: Path):
    broken = tmp_path / "bad_status"
    shutil.copytree(hls_root, broken)
    catalog = broken / "catalog.parquet"
    df = pd.read_parquet(catalog)
    df.loc[0, "status"] = "sort-of-done"
    df.to_parquet(catalog, index=False)
    result = validate_catalog_integrity(broken)
    assert any("non-canonical status" in e for e in result.errors), result.report()

"""
Shared fixtures for the data-cube interoperability tests.

The fixtures build two small, self-contained dataset roots:

* an **HLS root**, written through the real ``hlsgrits`` writers
  (:func:`~hlsgrits.scene_zarr.open_or_create_scenes_zarr` /
  :func:`~hlsgrits.scene_zarr.append_scene_to_zarr`) and catalogued through the
  real :func:`~hlsgrits.catalog_resync.resync_catalog`, and
* an **S1-style root**, written to match S1-GRiTS's on-disk schema exactly,
  including a ``catalog.parquet`` with S1's 41 canonical columns and **no**
  ``data_source`` column — the shape of every existing S1-GRiTS archive.

Grids come from the real MGRS tile definitions bundled with the package, so the
geometric relationships under test (shared lattice vs 10 m sub-pixel y offset)
are the ones that occur in production. Only the *extent* is truncated, to keep
the fixtures small: truncation preserves the origin and the lattice, which is
what the alignment logic keys on.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from hlsgrits.cube_contract import (
    CONTRACT_CATALOG_COLUMNS,
    GRID_ID_VERSION,
    GridSpec,
    make_grid_id,
    format_grid_name,
)

#: A tile whose HLS and S1 grids share a pixel lattice (exact integer crop).
TILE_ALIGNED = "49QGF"

#: A tile whose HLS and S1 grids are offset by 10 m in y — a third of a pixel at
#: 30 m, so no integer crop can register them.
TILE_SUBPIXEL = "17MPU"

#: Small test extents. Real tiles are 3660/3661 px; the fixtures keep the real
#: origins and shrink the size.
HLS_SIZE = 96
S1_SIZE = 97          # mirrors S1's grid being one pixel larger than HLS's
RES = 30.0


# ---------------------------------------------------------------------------
# grids
# ---------------------------------------------------------------------------

def hls_test_grid(tile_id: str, size: int = HLS_SIZE) -> GridSpec:
    """Truncated HLS grid for a tile: real origin/CRS, small extent."""
    from hlsgrits.mgrs_tile_data import hls_grid_spec

    full = hls_grid_spec(tile_id, target_res=RES)
    return GridSpec(
        crs=full.crs, transform=full.transform,
        width=size, height=size, tile_id=tile_id,
    )


def s1_test_grid(tile_id: str, size: int = S1_SIZE) -> GridSpec:
    """Truncated S1-GRiTS grid for a tile: real origin/CRS, small extent."""
    from hlsgrits.mgrs_tile_data import s1_reference_grid_spec

    full = s1_reference_grid_spec(tile_id, target_res=RES)
    return GridSpec(
        crs=full.crs, transform=full.transform,
        width=size, height=size, tile_id=tile_id,
    )


# ---------------------------------------------------------------------------
# HLS root
# ---------------------------------------------------------------------------

def _fake_granule(tile_id: str, ts: pd.Timestamp, sensor: str = "L30", cloud: float = 10.0):
    """Minimal stand-in for :class:`~hlsgrits.hls_search.HLSGranule`.

    The writers only touch ``granule_id`` / ``product`` / ``cloud_cover`` /
    ``tile_id`` / ``date``, so a namespace is enough and keeps the fixture free of
    any network or CMR dependency.
    """
    doy = ts.dayofyear
    token = f"{ts.year}{doy:03d}T{ts.strftime('%H%M%S')}"
    return SimpleNamespace(
        granule_id=f"HLS.{sensor}.T{tile_id}.{token}.v2.0",
        product=f"HLS{sensor}",
        cloud_cover=float(cloud),
        tile_id=tile_id,
        date=ts,
    )


#: Band values written by the fixture, indexed by time step. Deterministic and
#: distinct per (band, step) so a value test can detect any reordering.
def hls_band_values(step: int) -> dict[str, float]:
    return {
        "Red": 0.1000 + 0.01 * step,
        "NIR": 0.4000 + 0.02 * step,
    }


HLS_SCENE_TIMES = [
    pd.Timestamp("2024-01-12T03:11:21"),
    pd.Timestamp("2024-02-21T03:11:33"),
    pd.Timestamp("2024-02-28T03:11:41"),   # second observation in February
    pd.Timestamp("2024-04-06T03:11:52"),   # March has no observation -> a gap
]


def build_hls_root(
    root: Path,
    tiles: tuple[str, ...] = (TILE_ALIGNED,),
    times: list[pd.Timestamp] | None = None,
    size: int = HLS_SIZE,
    product_dir: str = "hls_scenes_L30",
) -> Path:
    """Write an HLS dataset root through the real writers, then resync it.

    Uses the S1-style ``{TILE}/{product_label}/zarr/`` layout. ``Fmask`` is
    included so the NoData/QA behaviour of a mixed-dtype store is exercised.
    """
    import hlsgrits.scene_zarr as sz
    from hlsgrits.catalog_resync import resync_catalog
    from hlsgrits.scene_zarr import append_scene_to_zarr, open_or_create_scenes_zarr
    from rasterio.transform import Affine

    times = list(HLS_SCENE_TIMES if times is None else times)
    config = {"output": {"zarr_chunks": {"time": 1, "y": 32, "x": 32}}}

    original_pixels = sz.HLS_TILE_PIXELS
    sz.HLS_TILE_PIXELS = size
    try:
        for tile in tiles:
            grid = hls_test_grid(tile, size=size)
            zarr_path = root / tile / product_dir / "zarr" / f"hlsgrits_scenes_{tile}.zarr"
            spatial_meta = SimpleNamespace(
                crs_epsg=grid.epsg,
                transform=Affine(*grid.transform),
                width=grid.width,
                height=grid.height,
            )
            store = open_or_create_scenes_zarr(
                zarr_path, tile, config,
                spatial_meta=spatial_meta,
                band_names=["Red", "NIR", "Fmask"],
            )
            for step, ts in enumerate(times):
                vals = hls_band_values(step)
                fmask = np.zeros((size, size), dtype=np.uint8)
                # A NoData stripe, so masks have something real to find.
                fmask[:, :4] = 255
                bands = {
                    "Red": np.full((size, size), vals["Red"], dtype=np.float32),
                    "NIR": np.full((size, size), vals["NIR"], dtype=np.float32),
                    "Fmask": fmask,
                }
                bands["Red"][:, :4] = np.nan
                bands["NIR"][:, :4] = np.nan
                append_scene_to_zarr(
                    store,
                    _fake_granule(tile, ts, sensor="L30", cloud=5.0 + step),
                    bands, config, valid_pixel_pct=90.0 - step,
                )
    finally:
        sz.HLS_TILE_PIXELS = original_pixels

    result = resync_catalog(root, write_stac=True, stac_format="geoparquet")
    assert result["success"], result["message"]
    return root


# ---------------------------------------------------------------------------
# S1-style root
# ---------------------------------------------------------------------------

S1_MONTHLY_TIMES = [
    pd.Timestamp("2024-01-01"),
    pd.Timestamp("2024-02-01"),
    pd.Timestamp("2024-03-01"),
    pd.Timestamp("2024-04-01"),
]


def s1_band_values(step: int) -> dict[str, float]:
    return {"VV_dB": -12.0 - step, "VH_dB": -18.0 - step}


def build_s1_root(
    root: Path,
    tiles: tuple[str, ...] = (TILE_ALIGNED,),
    times: list[pd.Timestamp] | None = None,
    size: int = S1_SIZE,
    product_label: str = "smonthly_DESCENDING_VVVH",
) -> Path:
    """Write a stand-in S1-GRiTS dataset root.

    Deliberately reproduces S1-GRiTS's own output shape rather than reusing
    ``hlsgrits`` helpers:

    * store layout ``{TILE}/{product_label}/zarr/*.zarr``,
    * root attrs ``crs`` / ``transform`` (list) / ``grid_id`` / ``grid_name`` /
      ``product_type='smonthly'`` / ``array_dims``,
    * ``time`` as ``datetime64[ns]``, bands ``float32`` with ``fill_value=NaN``,
    * a ``catalog.parquet`` with S1's **41** canonical columns and no
      ``data_source`` column, plus per-tile catalogs holding tile-relative paths.

    That last point is the interesting one: it is what proves the shared resolver
    works against an untouched S1 archive.
    """
    import zarr
    from hlsgrits.zarr_cf import add_cf_grid_mapping

    times = list(S1_MONTHLY_TIMES if times is None else times)
    tile_frames: list[pd.DataFrame] = []

    for tile in tiles:
        grid = s1_test_grid(tile, size=size)
        tile_dir = root / tile
        zarr_path = tile_dir / product_label / "zarr" / f"s1grits_smonthly_{tile}_TK99.zarr"
        zarr_path.parent.mkdir(parents=True, exist_ok=True)

        group = zarr.open_group(str(zarr_path), mode="w", zarr_format=3)
        group.attrs["crs"] = str(grid.crs)
        group.attrs["transform"] = list(grid.transform)
        group.attrs["width"] = grid.width
        group.attrs["height"] = grid.height
        group.attrs["grid_id"] = grid.grid_id(tile)
        group.attrs["grid_name"] = format_grid_name(tile, list(grid.transform), grid.crs)
        group.attrs["grid_version"] = GRID_ID_VERSION
        group.attrs["resolution"] = [grid.res_x, grid.res_y]
        group.attrs["product_type"] = "smonthly"
        group.attrs["tile_id"] = tile
        group.attrs["time_varying"] = True
        group.attrs["array_dims"] = ["time", "y", "x"]
        group.attrs["processing_level"] = "tvbregman5"

        arr = group.create_array(
            "x", data=grid.x_coords(), overwrite=True, dimension_names=["x"]
        )
        arr.attrs["_ARRAY_DIMENSIONS"] = ["x"]
        arr = group.create_array(
            "y", data=grid.y_coords(), overwrite=True, dimension_names=["y"]
        )
        arr.attrs["_ARRAY_DIMENSIONS"] = ["y"]
        arr = group.create_array(
            "time", shape=(0,), chunks=(1,), dtype="datetime64[ns]",
            overwrite=True, dimension_names=["time"],
        )
        arr.attrs["_ARRAY_DIMENSIONS"] = ["time"]

        for band in ("VV_dB", "VH_dB"):
            a = group.create_array(
                band, shape=(0, grid.height, grid.width), chunks=(1, 32, 32),
                dtype="float32", fill_value=np.nan, overwrite=True,
                dimension_names=["time", "y", "x"],
            )
            a.attrs["_ARRAY_DIMENSIONS"] = ["time", "y", "x"]
            a.attrs["nodata"] = float("nan")

        for step, ts in enumerate(times):
            vals = s1_band_values(step)
            t = group["time"].shape[0]
            group["time"].resize((t + 1,))
            group["time"][t] = np.datetime64(ts, "ns")
            for band, value in vals.items():
                a = group[band]
                a.resize((t + 1, grid.height, grid.width))
                block = np.full((grid.height, grid.width), value, dtype=np.float32)
                block[:2, :] = np.nan          # a NoData band along the top edge
                a[t, :, :] = block

        add_cf_grid_mapping(group, str(grid.crs))

        records = []
        for step, ts in enumerate(times):
            month = ts.strftime("%Y-%m")
            records.append({
                "item_id": f"{tile}_DESCENDING_TK99_smonthly_{month}",
                "collection_id": "s1grits-smonthly",
                "product_type": "smonthly",
                "product_label": product_label,
                "schema_version": 6,
                "tile_id": tile,
                "flight_direction": "DESCENDING",
                "crs": str(grid.crs),
                "transform": list(grid.transform),
                "width": grid.width,
                "height": grid.height,
                "grid_id": grid.grid_id(tile),
                "grid_name": format_grid_name(tile, list(grid.transform), grid.crs),
                "grid_version": GRID_ID_VERSION,
                "resolution_x": grid.res_x,
                "resolution_y": grid.res_y,
                "datetime": ts,
                "start_datetime": ts,
                "end_datetime": ts + pd.tseries.offsets.MonthEnd(0),
                "month": month,
                "geometry_group_id": f"{tile}_DESCENDING_TK99",
                "track": 99,
                "n_bursts": None,
                "n_scenes": 4,
                "jpl_burst_ids": None,
                "opera_ids": None,
                "pass_id": None,
                "primary_track": 99,
                "track_coverage_json": None,
                "zarr_path": zarr_path.relative_to(tile_dir).as_posix(),
                "cog_path": None,
                "preview_path": None,
                "item_path": (
                    f"items/{product_label}/"
                    f"{tile}_DESCENDING_TK99_smonthly_{month}.json"
                ),
                "bands": json.dumps(["VV_dB", "VH_dB"]),
                "processing_level": "tvbregman5",
                "product_variant": "smonthly_tvbregman5",
                "processing_signature": "pdeadbeef01",
                "processing_variant_json": json.dumps({"despeckle": "tvbregman5"}),
                "status": "complete",
                "created_at": "2024-05-01T00:00:00+00:00",
                "software_version": "3.0.0",
            })

        df_tile = pd.DataFrame(records).reindex(columns=CONTRACT_CATALOG_COLUMNS)
        df_tile.to_parquet(str(tile_dir / "catalog.parquet"), index=False)
        tile_frames.append(df_tile)

    # Global catalog: S1 rebases per-tile paths to root-relative on merge.
    from hlsgrits.cube_contract import rebase_catalog_paths

    merged = []
    for tile, df_tile in zip(tiles, tile_frames):
        merged.append(rebase_catalog_paths(df_tile.copy(), tile))
    df_global = pd.concat(merged, ignore_index=True)
    df_global = df_global.reindex(columns=CONTRACT_CATALOG_COLUMNS)
    df_global.to_parquet(str(root / "catalog.parquet"), index=False)
    assert "data_source" not in df_global.columns
    return root


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="session")
def hls_root(tmp_path_factory) -> Path:
    """HLS dataset root for the lattice-compatible tile."""
    return build_hls_root(tmp_path_factory.mktemp("hls_cube"))


@pytest.fixture(scope="session")
def s1_root(tmp_path_factory) -> Path:
    """S1-style dataset root for the lattice-compatible tile."""
    return build_s1_root(tmp_path_factory.mktemp("s1_cube"))


@pytest.fixture(scope="session")
def subpixel_roots(tmp_path_factory) -> tuple[Path, Path]:
    """``(hls_root, s1_root)`` for the tile with a 10 m sub-pixel y offset."""
    base = tmp_path_factory.mktemp("subpixel")
    hls = build_hls_root(base / "hls", tiles=(TILE_SUBPIXEL,))
    s1 = build_s1_root(base / "s1", tiles=(TILE_SUBPIXEL,))
    return hls, s1


@pytest.fixture(scope="session")
def multimodal_roots(hls_root, s1_root) -> dict[str, Path]:
    """Roots mapping for :class:`~hlsgrits.multimodal.MultiModalCube`."""
    return {"HLS": hls_root, "S1": s1_root}


def s1grits_available() -> bool:
    """True when the real ``s1grits`` package can be imported.

    The interop tests that drive S1-GRiTS's *own* resolver against HLS output are
    skipped when it is absent, so this suite never hard-depends on the sibling
    repository.
    """
    try:
        import s1grits  # noqa: F401
        return True
    except Exception:
        return False


requires_s1grits = pytest.mark.skipif(
    not s1grits_available(),
    reason="the s1grits package is not importable in this environment",
)

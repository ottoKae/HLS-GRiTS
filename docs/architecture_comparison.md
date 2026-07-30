# S1-GRiTS vs HLS-GRiTS: architecture comparison and adaptation

What the two repositories looked like before this change, what differed, and what
was done about it. The normative contract is
[`interop_contract.md`](interop_contract.md).

---

## 1. What S1-GRiTS actually is

Verified against the code, not the filenames. S1-GRiTS is **not** a nominal STAC
layer bolted onto rasters — it is a catalog-first data cube:

| Component | Implementation |
|---|---|
| Canonical index | `catalog.parquet`, 41 columns, `SCHEMA_VERSION = 6`, `status` lifecycle, SHA-256 `grid_id` (`canonical_catalog_schema.py`) |
| Per-tile → global | `{TILE}/catalog.parquet` merged by `merge_tile_catalogs`, paths rebased root-relative by `rebase_catalog_paths` (`asf_output_writing.py`) |
| Data | Zarr v3, `(time, y, x)`, `datetime64[ns]` time, `float32`/NaN, CF `spatial_ref` grid mapping (`scenes/store.py`, `zarr_cf.py`) |
| STAC | **projection only**, written solely by `catalog resync`: `catalog.json` + `collections/{cid}/collection.json` + `items.parquet` (stac-geoparquet) (`stac_builder.py`, `stac_geoparquet_io.py`, `analysis/catalog.py`) |
| Resolver | `CubeResolver` — query, grid_id grouping, lazy `open_zarr`, static broadcast (`resolver.py`) |
| ML bridge | `ml_loader` — geoparquet query → Zarr → `(time, band, y, x)` (`ml_loader.py`) |
| Validation | `catalog_validator.py` — catalog ↔ Zarr ↔ STAC cross-check |

So the answer to "does S1-GRiTS use STAC, COGs, or a Parquet catalog?" is: a
Parquet catalog as the source of truth, COG + Zarr assets, and STAC as a
geoparquet projection. Everything below follows that design rather than
introducing a parallel one.

---

## 2. Differences found

| Dimension | S1-GRiTS | HLS-GRiTS (before) | Resolved by |
|---|---|---|---|
| **Directory layout** | `{TILE}/{product_label}/zarr\|cog\|preview/` | `{TILE}/zarr/HLS_scenes.zarr`, `{TILE}/cog/` | new output uses S1's layout; `catalog resync` still scans the flat one |
| **Store naming** | `s1grits_{product}_{TILE}_{DIR}_TK{tk}.zarr` | `HLS_scenes.zarr` / `HLS_monthly.zarr` | `hlsgrits_scenes_{TILE}.zarr` (documented, not enforced) |
| **MGRS tile ids** | `_mgrs_to_utm_epsg` from the tile id | `tile_utm_epsg` via LUT, LUT **not bundled** | both agree on EPSG for all 19 002 tiles (verified); the origin did not — see §3 |
| **CRS** | UTM from the tile id | same | already compatible |
| **Resolution** | 30 m | 30 m | already compatible |
| **Affine / extent** | reprojected tile polygon snapped to 30 m → ~3661² | Sentinel-2 tile footprint → 3660² | **not** made identical; reconciled explicitly at read time (§4) |
| **Coordinates** | pixel centres, float64, y descending | same | already compatible |
| **Zarr dims** | `(time, y, x)` | `(time, y, x)` | already compatible |
| **`time` dtype** | `datetime64[ns]` | **`int64` ns** — xarray reads it as an integer axis, so `.sel(time=…)` was impossible | writer emits `datetime64[ns]`; resolver decodes legacy stores |
| **`transform` attr** | `list[float]` | **JSON string** | writer emits a list; readers accept both |
| **CF grid mapping** | scalar `spatial_ref` | **absent** | `zarr_cf.py` ported |
| **`grid_name`** | `{TILE}_native_30m` | `{TILE}_hls_native_30m` | contract form (the name describes the grid, not the sensor) |
| **NoData** | NaN float32; uint8 counts fill 0 | NaN float32; **Fmask fill 0** — and 0 means *clear* | Fmask fill 255 for new arrays; `nodata` attribute declared |
| **Catalog schema** | 41 canonical columns, v6 | 34 different columns, v1 | canonical block adopted verbatim + 9 HLS extensions |
| **`product_type`** | `scenes` / `smonthly` / `static` / `monthly` | `scenes` / `monthly` — **collides** | `hls_scenes` / `hls_monthly` |
| **`collection_id`** | `s1grits-*` | `hls-grits-*` | `hlsgrits-*` |
| **Path rebasing** | `rebase_catalog_paths` on merge | **none** | ported |
| **Catalog provenance** | `created_at`, `software_version`, `item_path` auto-derived | absent | added |
| **Catalog↔Zarr grid** | consistent | **inconsistent** (§3) | fixed at three sites |
| **STAC** | geoparquet + collection + root catalog, written by resync | per-item JSON, monthly only, no `proj:epsg`/`collection` | `stac_contract.py` mirrors S1's projection |
| **Catalog sync** | `catalog resync` authoritative reconcile + pruning | `consolidate_tile_catalogs` (concat only) | `catalog_resync.py` |
| **Validation** | `catalog_validator` | schema-only CLI check | `catalog_validator.py` with grid/path/dim/NoData checks |
| **Resolver** | `CubeResolver` + `ml_loader` | **none** | `resolver.py` (+ `MultiSourceResolver`) |
| **Multimodal access** | none | none | `multimodal.py` |

---

## 3. The two defects this surfaced

### 3.1 The catalog described a grid the data was never on

`scene_downloader` built each catalog record's `transform` from
`tile_affine_transform(tile_id)` with a hardcoded 3660×3660, while the Zarr store
took its grid from the granule's own COG. Because `mgrs_grid.parquet` is not
bundled, `tile_affine_transform` falls back to the `mgrs` library's 100 km
grid-square corner:

| Tile | `tile_affine_transform` origin | True HLS origin | Error |
|---|---|---|---|
| 46SEG | `(500000, 4209800)` | `(499980, 4200000)` | `(+20 m, +9800 m)` |
| 50SKE | `(200000, 4009800)` | `(199980, 4000020)` | `(+20 m, +9780 m)` |

So `catalog.grid_id ≠ zarr.grid_id` for every scene record — a silent error,
because nothing checked it.

### 3.2 The "pixel-perfect alignment" claim was false

`scene_zarr.py` stated that "HLS native grid is pixel-perfect aligned with
S1-GRiTS grid", `_resample_hls_to_s1_grid` was a pass-through that only warned on
mismatch, and `_validate_grid_alignment` used a **15 m (0.5 pixel) tolerance**.

Measured over all 19 002 land tiles:

* HLS `origin_x mod 30 == 0`: **19002 / 19002**
* HLS `origin_y mod 30 == 10 m`: **5054 / 19002 (26.6 %)**
* S1 origins: always `0 mod 30`

A 10 m offset is one third of a pixel — it passes a 15 m tolerance and is
invisible, but it is a real mis-registration on a quarter of the archive.

---

## 4. The adaptation

**Guiding decision: do not force the grids to be identical.** Making them match
would mean resampling HLS onto the S1 grid, which changes the numbers the
preprocessing pipeline produced — explicitly out of scope, and destructive. The
grids stay native and the difference is reconciled at read time, exactly and
visibly:

1. `grid_align.compare_grids` measures CRS / resolution / origin offset and
   reports whether the offset is a whole number of pixels.
2. Lattice-compatible tiles → `intersect_windows` returns two integer windows of
   equal shape over the same ground area. Index arithmetic only; values are
   exactly what is on disk.
3. Non-lattice tiles → `strict` raises with the measured residual; `snap` is
   opt-in and reports `subpixel_shift_m` in the returned metadata.
4. CRS or resolution mismatch → fatal under every policy. Nothing here reprojects
   or rescales.

Everything else is the contract: same catalog columns, same schema version, same
grid hash, same Zarr conventions, same STAC projection.

---

## 5. Result

S1-GRiTS received **no code changes**, and `tests/test_s1_resolver_interop.py`
shows that was sufficient — S1-GRiTS's *own* classes read HLS output:

* `s1grits.resolver.CubeResolver` — query, `get_aligned_products`, `open`,
  `open_stack` on an HLS root;
* `s1grits.ml_loader` — `query_items`, `load_timeseries`, `sample_patches` on an
  HLS `items.parquet`;
* `s1grits.catalog_validator` — no grid or Zarr errors on an HLS root;
* `s1grits.canonical_catalog_schema.validate_collection_mapping` — clean on a
  concatenated HLS+S1 catalog;
* and both resolvers, pointed at the same S1 root, return the same records and
  the same pixels.

---

## 6. Module map

New in `src/hlsgrits/`:

| Module | Role |
|---|---|
| `cube_contract.py` | the contract: columns, versions, grid hash, `GridSpec`, band order, NoData, path rules |
| `grid_align.py` | measurement + policies + integer windows |
| `zarr_cf.py` | CF grid mapping (port of S1's) |
| `resolver.py` | `CubeResolver`, `MultiSourceResolver`, `CubeRequest` |
| `multimodal.py` | `MultiModalCube`, `MultiModalSample`, temporal alignment |
| `stac_contract.py` | STAC items / collections / root catalog / geoparquet |
| `catalog_resync.py` | filesystem → per-tile + global catalog + STAC |
| `catalog_validator.py` | catalog ↔ Zarr ↔ STAC integrity |

Modified: `canonical_catalog.py`, `scene_zarr.py`, `hls_io.py`,
`scene_downloader.py`, `mgrs_tile_data.py`, `cli.py`, `pyproject.toml`.

**No change to** `compositing.py`, `cloud_mask.py`, `indices.py`,
`hls_search.py`, `workflow.py`, `workflow_8bands.py`, or any other science path.

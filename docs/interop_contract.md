# S1-GRiTS ⇄ HLS-GRiTS data-cube interoperability contract

Version **1.0** (`hlsgrits.cube_contract.CUBE_CONTRACT_VERSION`), targeting
S1-GRiTS catalog `SCHEMA_VERSION = 6`.

This document is the normative description of everything the two repositories
must agree on so a single resolver can discover, query, align and load both
Sentinel-1 and HLS products. The machine-readable form lives in
[`src/hlsgrits/cube_contract.py`](../src/hlsgrits/cube_contract.py); this file
explains it.

**The two repositories remain independent.** `hlsgrits` never imports `s1grits`,
and no code was changed in S1-GRiTS. The contract is enforced by *equal values*,
verified by `tests/test_contract_parity.py`, which compares the grid hash, the
column list and the schema version against the installed `s1grits` package.

---

## 1. Dataset layout

```
{root}/
  catalog.parquet                      # global index, root-relative asset paths
  catalog.json                         # root STAC Catalog
  collections/
    {collection_id}/collection.json
    {collection_id}/items.parquet      # stac-geoparquet, one row per STAC Item
  {TILE}/                              # MGRS tile, e.g. 49QGF
    catalog.parquet                    # per-tile index, tile-relative paths
    {product_label}/
      zarr/{store}.zarr
      cog/{...}.tif
      preview/{...}.png
    items/{product_label}/{item_id}.json   # only in stac_format="json"
```

Identical in shape to S1-GRiTS. The historical flat HLS layout
(`{TILE}/zarr/*.zarr`) is still scanned by `catalog resync`, so an existing
archive can be catalogued in place without being moved.

### Path conventions

| Level | Paths are relative to | Written by |
|---|---|---|
| `{TILE}/catalog.parquet` | that tile directory | the workflows (`upsert_catalog`) |
| `{root}/catalog.parquet` | the dataset root | `merge_tile_catalogs` |
| STAC item JSON hrefs | the item's own directory | `stac_contract.write_stac_item` |
| `items.parquet` hrefs | the collection directory | `stac_contract.build_stac_item_dict(relative_to=…)` |

**No path is ever stored absolute.** `merge_tile_catalogs` applies
`rebase_catalog_paths`, which prepends the tile prefix only when it is not
already present, so it is idempotent. This is what makes a dataset root
relocatable: `mv`/`cp -r` the tree and every catalog and STAC href still
resolves. `catalog check` fails on any absolute path.

---

## 2. Catalog schema

`catalog.parquet` columns, in write order. The first **41** are exactly
S1-GRiTS's `CANONICAL_CATALOG_COLUMNS`; the last **9** are HLS extensions, so an
HLS catalog is a strict superset and the two concatenate without column surgery.

### Canonical block (shared with S1-GRiTS)

| Column | Type | Notes |
|---|---|---|
| `item_id` | str | `{TILE}_HLS_{scenes\|monthly}_{token}` |
| `collection_id` | str | `hlsgrits-scenes` / `hlsgrits-monthly` |
| `product_type` | str | `hls_scenes` / `hls_monthly` (see §2.1) |
| `product_label` | str | product directory name |
| `schema_version` | int | **6** — must equal S1's |
| `tile_id` | str | MGRS tile |
| `flight_direction` | str\|null | null for HLS |
| `crs` | str | `EPSG:xxxxx` |
| `transform` | list[float]×6 | affine geotransform |
| `width`, `height` | int | pixels |
| `grid_id` | str | `sha256[:12]`, see §3 |
| `grid_name` | str | `{TILE}_native_{res}m` |
| `grid_version` | int | grid-hash algorithm version (1) |
| `resolution_x`, `resolution_y` | float | positive, CRS units |
| `datetime` | timestamp | acquisition (scenes) or month start (monthly) |
| `start_datetime`, `end_datetime` | timestamp | |
| `month` | str | `YYYY-MM` |
| `geometry_group_id`, `track`, `n_bursts` | — | null for HLS (S1 grouping fields) |
| `n_scenes` | int\|null | scenes composited (monthly) |
| `jpl_burst_ids`, `opera_ids`, `pass_id`, `primary_track`, `track_coverage_json` | — | null for HLS (S1 provenance) |
| `zarr_path`, `cog_path`, `preview_path`, `item_path` | str\|null | **relative** |
| `bands` | str | JSON array, canonical order |
| `processing_level` | str | `L2` |
| `product_variant` | str | falls back to `product_label` |
| `processing_signature` | str | `p` + `sha256[:10]` of the variant fields |
| `processing_variant_json` | str\|null | JSON |
| `status` | str | `complete` / `partial` / `empty` / `failed` / `deprecated` |
| `created_at` | str | UTC ISO-8601 |
| `software_version` | str | producing package version |

### HLS extension block

| Column | Type | Notes |
|---|---|---|
| `data_source` | str | `HLS`. Absent from S1 catalogs — inferred (§2.2) |
| `sensor` | str | `L30` / `S30` / `FUSED` |
| `granule_id` | str\|null | full HLS granule id (scenes) |
| `cloud_cover` | float\|null | CMR scene cloud % |
| `valid_pixel_pct` | float\|null | clear % after Fmask |
| `composite_method` | str\|null | `median` / `mean` / `max_ndvi` (monthly) |
| `fmask_config` | str\|null | JSON cloud-mask configuration |
| `file_size_mb` | float | on-disk asset size |
| `cube_contract_version` | str | contract version used to write |

### 2.1 Why `hls_scenes`, not `scenes`

S1-GRiTS already uses `scenes` and `monthly` as product types. Prefixing the HLS
values keeps a merged catalog unambiguous **and** keeps S1's
`validate_collection_mapping` clean: it iterates only its own four product types,
so HLS rows are simply not selected. Reusing S1's names would make every merged
catalog fail S1's validator. Legacy `scenes` / `monthly` / `hls-grits-*` values
are accepted on read and normalised on write.

### 2.2 Source identity

`infer_data_source()` derives `S1` / `HLS` from, in order: the explicit
`data_source` column, the `collection_id` prefix (`s1grits-*` / `hlsgrits-*`),
then the `product_type`. Step 2 is what lets the shared resolver work against an
untouched S1 archive, which has no `data_source` column at all.

### 2.3 Record identity (dedup keys)

| Product | Key |
|---|---|
| `hls_scenes` | `(tile_id, product_type, granule_id)` |
| `hls_monthly` | `(tile_id, product_type, month)` |

---

## 3. Grid identity

`make_grid_id(tile_id, crs, transform, width, height, resolution, version)` is
**bit-for-bit** S1-GRiTS's algorithm: the CRS is normalised to authority form
(so `32649`, `EPSG:32649` and `epsg:32649` hash the same), transform and
resolution are rounded to 9 decimals, and the JSON-sorted payload is SHA-256'd
and truncated to 12 hex characters.

The hash describes the **grid only**, never the product. Two products with the
same `grid_id` stack directly.

`normalize_catalog_record` **always recomputes** `grid_id` from
`(tile_id, crs, transform, width, height)` and overwrites any supplied value.
The spatial parameters are authoritative; a `grid_id` that disagrees with them is
the signature of a provenance bug (see §7).

---

## 4. Zarr schema

| Property | Value |
|---|---|
| Zarr format | v3 |
| Band array dims | `(time, y, x)` — `ZARR_DIM_ORDER` |
| `time` dtype | `datetime64[ns]`, UTC, tz-naive, strictly increasing |
| `x`, `y` dtype | `float64`, **pixel centres**; `y` strictly descending (north-up) |
| Float band dtype | `float32`, zarr `fill_value = NaN` |
| QA band dtype | `uint8`, zarr `fill_value = 255` |
| Chunking | `(1, chunk_y, chunk_x)` — one time step per chunk |
| CRS | scalar `spatial_ref` variable (CF `grid_mapping`) + root `crs` attribute |

Every array carries `dimension_names` and `_ARRAY_DIMENSIONS`; every band also
carries `nodata` and `long_name`.

### Root attributes

`crs`, `transform` (**list of 6 floats**, not a JSON string), `width`, `height`,
`grid_id`, `grid_name`, `grid_version`, `resolution`, `resolution_x/y`,
`product_type`, `data_source`, `tile_id`, `time_varying`, `array_dims`, `bands`,
`processing_level`, `hlsgrits_version`, `cube_contract_version`, `created`,
`last_updated`.

### HLS per-time coordinates

1-D over `time`, and never treated as bands: `sensor`, `cloud_cover`,
`valid_pixel_pct`, `granule_id`.

### 4.1 NoData

| dtype | NoData | Rationale |
|---|---|---|
| `float32` / `float64` | `NaN` | 0 is a valid reflectance / backscatter |
| `uint8` QA (`Fmask`) | `255` | HLS's own fill; **0 means "clear"** |
| `uint8` counts (`valid_obs`, `data_source`) | `0` | 0 genuinely means "none" |

`_FillValue` is deliberately **not** written. xarray would then apply CF
mask-and-scale on open, promoting the `uint8` Fmask to `float32` with 255 → NaN,
which destroys bitwise QA work. The zarr `fill_value` is the machine-readable
truth (matching S1-GRiTS) and the `nodata` attribute mirrors it for humans and
GDAL. Programmatic access: `cube_contract.nodata_for(dtype, band_name)`.

### 4.2 Band order

`canonical_band_order()` gives a stable, idempotent order independent of Zarr key
iteration: S1 polarisations first (`VV_dB`, `VH_dB`, `HH_dB`, `HV_dB`, `Ratio`,
`RVI` — copied from S1-GRiTS so a cross-source read produces S1's own order),
then HLS reflectance in wavelength order, then spectral indices, then QA.
Unknown bands follow alphabetically. **Always select bands by name**; the stable
order is a convenience, not a positional contract.

### 4.3 Legacy stores

Stores written before this contract used an `int64` nanosecond `time` axis and a
JSON-*string* `transform`. Both are still readable: the resolver decodes the time
axis on open and `GridSpec.from_zarr_attrs` accepts either transform form. No
data is rewritten — see `tests/test_preprocessing_values_unchanged.py`.

---

## 5. STAC projection

`catalog.parquet` is the canonical index; STAC is a *projection* of it, written
only by `catalog resync` — the same split as S1-GRiTS, which is what stops the
two from drifting.

Default format is **stac-geoparquet**: one `collections/{cid}/items.parquet`, one
row per Item, no per-item JSON. `--stac-format json` writes the classic static
catalog instead.

Item properties use S1-GRiTS's keys where they overlap — `mgrs:tile_id`,
`datetime`, `bbox`, `proj:epsg`, `proj:shape`, `proj:transform`,
`cube:dimensions` — plus `hls:*` and `grits:*` namespaces. The Zarr store is
always the primary asset (`assets.zarr`), so a Zarr-only product is fully
self-describing.

Consequence: **`s1grits.ml_loader` reads an HLS `items.parquet` unchanged** —
`query_items`, `load_timeseries` and `sample_patches` all work. Verified in
`tests/test_s1_resolver_interop.py`.

---

## 6. Spatial alignment

### The measurement

Both sources put the same MGRS tile in the same UTM CRS at 30 m, but not on the
same extent, and not always on the same lattice. Measured over all **19 002**
land tiles in `data/s1_mgrs.parquet`:

| Property | Result |
|---|---|
| HLS footprint | **3660×3660** for every tile (the Sentinel-2 tile footprint) |
| S1 footprint | reprojected tile polygon snapped outwards to 30 m, typically **3661×3661** |
| HLS `origin_x mod 30` | `0` for **19002 / 19002** |
| HLS `origin_y mod 30` | `10 m` for **5054 / 19002 (26.6 %)** |
| S1 origins | always `0 mod 30` (floor/ceil snapping) |

So:

* **`grid_id` never matches across sources** — the extents differ. Gating
  stacking on `grid_id == grid_id` would refuse every legitimate pairing.
* For ~73 % of tiles the origins differ by a whole number of pixels →
  registration is an **exact integer crop**, lossless.
* For ~27 % the y origins differ by 10 m = **one third of a pixel** → no integer
  crop can register them.

The pre-contract code claimed "HLS native grid is pixel-perfect aligned with the
S1-GRiTS grid" and validated it with a 15 m (0.5 px) tolerance, which passes the
10 m case. That claim is corrected in `scene_zarr.py`, and
`_resample_hls_to_s1_grid` — which never resampled anything — is now
`_store_band_native`, which raises on a shape mismatch instead of warning.

### Policies

| Policy | Sub-pixel offset | Behaviour |
|---|---|---|
| `strict` (default) | fatal | `GridMismatchError` naming the measured residual in metres and pixels |
| `snap` (opt-in) | tolerated | offset rounded to whole pixels; residual returned in `geo["subpixel_shift_m"]` and logged |

A **CRS or resolution mismatch is fatal under every policy**: nothing in this
layer reprojects or rescales, so there is no honest way to continue.

`intersect_windows()` returns two integer windows of equal shape describing the
same ground area. It computes indices only — it never touches pixels — so the
returned values are exactly the stored values.

Inspect before running: `hlsgrits align check --tile 49QGF` (metadata only,
exit code 2 when there is no shared lattice).

---

## 7. Grid provenance

The catalog's `grid_id` must equal the Zarr store's, or the resolver aligns data
using georeferencing the pixels were never written with.

The pre-contract pipeline violated this. `scene_downloader` built catalog records
from `tile_affine_transform(tile_id)` with a hardcoded 3660×3660, while the Zarr
store took its grid from the granule's own COG. With the optional
`mgrs_grid.parquet` LUT not bundled, `tile_affine_transform` falls back to the
`mgrs` library's 100 km grid-square corner and returns, for **46SEG**, origin
`(500000, 4209800)` against the true HLS origin `(499980, 4200000)` — off by
`(+20 m, +9800 m)`.

Fixed in three places:

1. `scene_downloader._record_grid()` takes the spatial identity from the
   granule's own georeferencing, falling back to
   `mgrs_tile_data.hls_grid_spec()` (derived from the bundled `utm_wkt` tile
   footprints), never from the broken LUT fallback.
2. `scene_zarr` derives `grid_id` from the coordinates actually on disk and the
   observed resolution, not a hardcoded 30 m.
3. `catalog resync` rebuilds records from the Zarr root attributes, so the
   invariant holds by construction.

`catalog check` verifies it, and it is the check most worth running after any
pipeline change.

---

## 8. Temporal conventions

* `time` is `datetime64[ns]`, UTC, tz-naive. Scenes carry the acquisition
  instant; monthly composites carry the month start (`YYYY-MM-01T00:00:00`).
* The resolver accepts tz-aware query bounds and converts them.
* **No temporal alignment happens implicitly.** The resolver never resamples,
  interpolates or joins across frequencies.

Cross-source alignment is always a named strategy
(`hlsgrits.multimodal.TIME_ALIGN_MODES`), and every mode is **pure selection** —
no averaging, no interpolation, no compositing:

| Mode | Shared axis | Behaviour |
|---|---|---|
| `none` (default) | no | each modality keeps its native axis |
| `monthly` | month starts over the requested range | one observation selected per month via `monthly_reducer` (`first` / `last` / `nearest_mid`); empty months are NoData |
| `intersection` | matched reference steps | only steps every modality can match within `time_tolerance`; `observed` is all-True |
| `union` | clustered union | all timestamps, clustered at `time_tolerance`, cluster represented by its earliest member (order-independent) |
| `reference` | one modality's axis | others matched nearest-within-tolerance; the reference axis is never shortened |

Nearest-match ties break toward the **earlier** observation, so results are
reproducible across runs and platforms.

### Missing observations

A step with no observation is filled with the declared NoData value,
`observed[t] == False`, and its spatial mask is False everywhere. Two kinds of
missing stay distinguishable:

* **invalid pixel** (cloud, NoData stripe) → `mask == False`, `observed == True`
* **missing acquisition** → `mask == False`, `observed == False`

---

## 9. Dimension order

| Context | Order |
|---|---|
| On disk (Zarr band arrays) | `(time, y, x)` |
| Resolver / model output | `(time, band, y, x)` — `MODEL_DIM_ORDER` |
| Multimodal masks | `(time, y, x)` |
| Multimodal `observed` | `(time,)` |

Both `CubeResolver.load_timeseries(dim_order=…)` and `MultiModalCube.load(dim_order=…)`
accept an explicit order.

Stacking bands of mixed dtype into one tensor promotes to a common dtype (uint8
QA + float32 reflectance → float32). Integer QA values are exactly representable
in float32, and the fill actually used is reported in `sample.nodata`.

---

## 10. Windowed and chunked reading

`DEFAULT_CHUNKS = {}` — follow the store's own on-disk chunking. Imposing larger
dask chunks coalesces stored chunks into one block, and a windowed read then has
to fetch every stored chunk backing it: measurable read amplification for exactly
the access pattern this layer exists to make cheap.

`tests/test_windowed_read.py` measures this with a counting Zarr store: on a
96×96 store with 32×32 chunks, a 16×16 window fetches **4** band chunks (one per
time step) against **36** for the full extent, and a lazy load fetches **0**.

---

## 11. Known limitations

1. **~27 % of MGRS tiles have no shared pixel lattice.** Those tiles need
   `align_policy="snap"`, which carries a declared 10 m residual registration
   error in y. Removing it would require resampling one product, which this layer
   deliberately does not do. `hlsgrits align check` reports it per tile.
2. **`grid_id` never matches across sources**, by construction. Use
   `grid_align.compare_grids` / `lattice_compatible`, not `grid_id` equality.
3. **`mgrs_grid.parquet` is not bundled.** `tile_affine_transform` and
   `get_tiles_for_wkt`'s bbox fallback therefore still depend on the `mgrs`
   library and are inaccurate for HLS grid derivation. The catalog and Zarr paths
   no longer use them, but they remain in the public API.
   `tests/test_wkt_tile_resolution.py::test_polygon_method_does_not_over_include`
   fails for this reason, on `main` as well as on this branch.
4. **A merged HLS+S1 catalog is a demonstration, not the architecture.** The
   supported path keeps each root as an independent source of truth and joins
   them virtually through `MultiSourceResolver` / `MultiModalCube`.
5. **`stac-geoparquet` is an optional dependency.** Without it, use
   `--stac-format json` or `--no-stac`.
6. **Cross-repo version pinning is by test, not by import.**
   `CONTRACT_SCHEMA_VERSION` must be bumped together with S1-GRiTS's
   `SCHEMA_VERSION`; `tests/test_contract_parity.py` fails loudly if they drift,
   but only when `s1grits` is importable.
7. **The legacy `stac_builder` / `stac_writer` / `collection_builder` modules are
   untouched** and still emit the old monthly-only item layout. New output goes
   through `stac_contract`; they are kept for backwards compatibility.

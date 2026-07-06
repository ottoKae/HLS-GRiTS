# HLS-GRiTS as a product module of S1-GRiTS v3

HLS-GRiTS-core is **not a standalone system**: it is the optical product
module of the S1-GRiTS v3 multi-source Earth observation data cube.
S1-GRiTS is the core repository; the full architecture, rationale, and
joint-system design live there:

> **S1-GRiTS `docs/MULTISOURCE_DATACUBE.md`** — authoritative design document.

This file states only the *contract* this repository must uphold so that
the S1-GRiTS federation layer (`s1grits.multisource`) can consume HLS
outputs without importing `hlsgrits`.

## The parquet catalog contract

The interface between the two repos is **data, not code**: the global
`catalog.parquet` written at the HLS output root.

| Guarantee | Where enforced |
|---|---|
| 34-column canonical schema, `SCHEMA_VERSION = 1` | `hlsgrits/canonical_catalog.py` |
| `status ∈ {complete, partial, failed, deprecated}`; consumers read only `complete` | `normalize_catalog_record()` |
| `tile_id` is the 5-char MGRS ID — the spatial join key | all workflows |
| `grid_id` = SHA-256[:12] of (tile, CRS, transform, w, h, res), **identical algorithm to S1-GRiTS** | `make_grid_id()` (maintained copy; parity locked by the reference-hash test in `tests/test_band_schema.py` and its S1-GRiTS twin `tests/test_multisource_federated_catalog.py`) |
| `month` (`YYYY-MM`) is the temporal join key for monthly composites | scene + monthly writers |
| `collection_id ∈ {hls-grits-scenes, hls-grits-monthly}` — never the `s1grits-*` namespace | `configs/hlsgrits_products.yaml` |
| Asset paths (`zarr_path`, …) are relative to the output root | catalog writers |

**Schema evolution rule:** any column add/remove/rename bumps
`SCHEMA_VERSION` here **and** requires a matching adapter update in
`s1grits.multisource.unified_schema` (`HLS_SUPPORTED_SCHEMA_VERSIONS`)
before release. Unknown versions are dropped (with a warning) by the
federation layer, never mis-read.

## The frozen band schema

The band universe is `hls-core-bands@1.0` (`src/hlsgrits/band_schema.py`):
8 harmonized spectral bands (Coastal, Blue, Green, Red, NIR, SWIR1, SWIR2,
Cirrus) + `Fmask` QA + derived `valid_obs`/`data_source`/index layers.

- Configs may only request bands from this schema (validated fail-fast at
  config load; unknown names abort the run).
- The core list is **frozen**. New bands ship as a versioned extension
  YAML loaded via `band_schema.load_band_extension()` — never by editing
  the core list, the product registry, or by dynamic expansion.

## What this repo deliberately does NOT do

- **No blockwise/burst processing** — HLS is distributed at MGRS tile
  granularity; ingestion stays tile-level (search → download → mask →
  composite per tile).
- **No SAR concepts** — no flight_direction/track/burst columns; S1-only
  semantics stay in the S1-GRiTS schema and are carried into the unified
  view as `acq_json` there.
- **No cross-mission logic** — joint querying, shared time axes, and
  S1×HLS pairing live exclusively in `s1grits.multisource`. Federation is
  read-only and one-directional: this repo never reads or writes S1
  catalogs.

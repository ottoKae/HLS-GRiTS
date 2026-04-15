# HLS-GRiTS-core CLI Reference

HLS-GRiTS-core provides the `hlsgrits` command with the following subcommands:

```
hlsgrits process         Run the full HLS processing workflow
hlsgrits catalog rebuild Rebuild catalog.parquet from COG files on disk
hlsgrits catalog validate Validate catalog integrity (schema + file existence)
hlsgrits catalog inspect  Show global coverage summary by tile
hlsgrits tile inspect     Show temporal completeness for a single MGRS tile
hlsgrits mosaic           Create multi-tile mosaic VRT or COG for a given month
```

---

## Prerequisites

### 1. Install the package

```bash
pip install -e .
```

### 2. NASA Earthdata credentials

HLS data is hosted on NASA Earthdata. One of the following is required before running `hlsgrits process`:

**Option A — Environment variables (recommended for CI / containers)**

```bash
# Windows
set EARTHDATA_USERNAME=your_username
set EARTHDATA_PASSWORD=your_password

# Linux / macOS
export EARTHDATA_USERNAME=your_username
export EARTHDATA_PASSWORD=your_password
```

**Option B — `~/.netrc` file**

```
machine urs.earthdata.nasa.gov login your_username password your_password
```

### 3. Build MGRS grid LUT (required for WKT-mode ROI)

Only needed once after installation. Skip this step if you use `manual_mgrs_tiles` in the config.

```bash
python -c "from hlsgrits.mgrs_tile_data import build_mgrs_lut; build_mgrs_lut()"
```

---

## `hlsgrits process`

Run the full pipeline: config → CMR search → cloud masking → monthly compositing → COG + Zarr output.

```bash
hlsgrits process --config <path/to/config.yaml>
```

**Arguments**

| Argument | Required | Description |
|----------|----------|-------------|
| `--config` | Yes | Path to YAML configuration file |

**Examples**

```bash
# Minimal run
hlsgrits process --config configs/hlsgrits_config_PNG.yaml

# Using a WKT-based config
hlsgrits process --config configs/hlsgrits_config_example_wkt.yaml

# Using an explicit tile list config
hlsgrits process --config configs/hlsgrits_config_example_tiles.yaml
```

**Output structure created automatically**

```
{output.base_dir}/
  {MGRS_tile}/
    cog/   {TILE}_HLS_Monthly_FUSED_{YYYY-MM}.tif   # 13-band COG per month
    zarr/  HLS_monthly.zarr/                         # Zarr time-series store
logs/
  hlsgrits_{YYYYMMDD_HHMMSS}.log
```

---

## `hlsgrits catalog rebuild`

Scan the output directory for COG files and write a `catalog.parquet` index. Run this after the first `process` run, or after manually adding/removing COG files.

```bash
hlsgrits catalog rebuild --output-dir <base_dir>
```

**Arguments**

| Argument | Required | Description |
|----------|----------|-------------|
| `--output-dir` | Yes | Root output directory (`output.base_dir` in config) |

**Example**

```bash
hlsgrits catalog rebuild --output-dir D:/QGIS/hlsgrits-dataset/PNG_EastNewBritain
```

---

## `hlsgrits catalog validate`

Check that every entry in `catalog.parquet` still has a COG file on disk, and that required columns are present.

```bash
hlsgrits catalog validate --output-dir <base_dir>
```

**Example**

```bash
hlsgrits catalog validate --output-dir D:/QGIS/hlsgrits-dataset/PNG_EastNewBritain
```

---

## `hlsgrits catalog inspect`

Print a coverage summary table: tile ID, number of months processed, date range, and total file size.

```bash
hlsgrits catalog inspect --output-dir <base_dir>
```

**Example**

```bash
hlsgrits catalog inspect --output-dir D:/QGIS/hlsgrits-dataset/PNG_EastNewBritain
```

**Sample output**

```
Total records:  21
MGRS tiles:     7
Date range:     2017-06 to 2026-06

  Coverage by Tile
  Tile     Months   First     Last      Size (GB)
  56LNL         3   2017-06   2026-06       0.42
  56LNM         3   2017-06   2026-06       0.41
  ...
```

---

## `hlsgrits tile inspect`

Show temporal completeness for a single MGRS tile. Optionally inspect a specific month.

```bash
hlsgrits tile inspect --tile <TILE_ID> --output-dir <base_dir> [--month <YYYY-MM>]
```

**Arguments**

| Argument | Required | Description |
|----------|----------|-------------|
| `--tile` | Yes | MGRS tile ID, e.g. `56LNL` |
| `--output-dir` | Yes | Root output directory |
| `--month` | No | Inspect a specific month (format: `YYYY-MM`) |

**Examples**

```bash
# List all processed months for a tile
hlsgrits tile inspect \
  --tile 56LNL \
  --output-dir D:/QGIS/hlsgrits-dataset/PNG_EastNewBritain

# Inspect a specific month
hlsgrits tile inspect \
  --tile 56LNL \
  --output-dir D:/QGIS/hlsgrits-dataset/PNG_EastNewBritain \
  --month 2021-06
```

---

## `hlsgrits mosaic`

Merge COG files from multiple MGRS tiles into a single-scene VRT or COG mosaic for a given month. Optionally reprojects all tiles to a common CRS.

```bash
hlsgrits mosaic \
  --month <YYYY-MM> \
  --band <BAND> \
  --output-dir <base_dir> \
  [--output <dest_dir>] \
  [--format VRT|COG] \
  [--crs EPSG:XXXX] \
  [--keep-utm] \
  [--mgrs-prefix <PREFIX>]
```

**Arguments**

| Argument | Required | Default | Description |
|----------|----------|---------|-------------|
| `--month` | Yes | — | Month to mosaic (`YYYY-MM`) |
| `--band` | Yes | — | Band or index name for display (`NDVI`, `B04`, etc.) — HLS COGs are multi-band; all bands are included in the mosaic |
| `--output-dir` | No | `./output` | Source directory containing tile subdirectories |
| `--output` | No | `analysis_results/mosaic/` | Destination directory for mosaic output |
| `--format` | No | `VRT` | Output format: `VRT` (fast, virtual) or `COG` (self-contained GeoTIFF) |
| `--crs` | No | `EPSG:4326` | Target CRS for reprojection (must be `EPSG:<number>` format) |
| `--keep-utm` | No | false | Skip reprojection; keep original UTM CRS of each tile |
| `--mgrs-prefix` | No | — | Filter tiles by MGRS prefix, e.g. `56L` to include only zone-56L tiles |

**Examples**

```bash
# Create a VRT mosaic for June 2021, reprojected to WGS84 (default)
hlsgrits mosaic \
  --month 2021-06 \
  --band NDVI \
  --output-dir D:/QGIS/hlsgrits-dataset/PNG_EastNewBritain \
  --output analysis_results/mosaic

# Create a COG mosaic
hlsgrits mosaic \
  --month 2021-06 \
  --band B04 \
  --output-dir D:/QGIS/hlsgrits-dataset/PNG_EastNewBritain \
  --format COG \
  --crs EPSG:4326

# Keep tiles in their native UTM projections (no reprojection)
hlsgrits mosaic \
  --month 2021-06 \
  --band NDVI \
  --output-dir D:/QGIS/hlsgrits-dataset/PNG_EastNewBritain \
  --keep-utm

# Filter to a specific MGRS zone prefix
hlsgrits mosaic \
  --month 2021-06 \
  --band NDVI \
  --output-dir D:/QGIS/hlsgrits-dataset/PNG_EastNewBritain \
  --mgrs-prefix 56L
```

---

## Typical Workflow

```bash
# Step 1 — process
hlsgrits process --config configs/hlsgrits_config_PNG.yaml

# Step 2 — build index
hlsgrits catalog rebuild  --output-dir D:/QGIS/hlsgrits-dataset/PNG_EastNewBritain

# Step 3 — verify
hlsgrits catalog validate --output-dir D:/QGIS/hlsgrits-dataset/PNG_EastNewBritain

# Step 4 — review coverage
hlsgrits catalog inspect  --output-dir D:/QGIS/hlsgrits-dataset/PNG_EastNewBritain

# Step 5 — inspect one tile
hlsgrits tile inspect \
  --tile 56LNL \
  --output-dir D:/QGIS/hlsgrits-dataset/PNG_EastNewBritain

# Step 6 — mosaic for analysis
hlsgrits mosaic \
  --month 2021-06 \
  --band NDVI \
  --output-dir D:/QGIS/hlsgrits-dataset/PNG_EastNewBritain \
  --format COG
```

---

## Config File Quick Reference

Three example configs are provided under `configs/`:

| File | ROI mode | Time mode | Use case |
|------|----------|-----------|----------|
| `hlsgrits_config_PNG.yaml` | WKT — East New Britain | years + months | PNG case study |
| `hlsgrits_config_example_wkt.yaml` | WKT — Beijing area | years | WKT auto-detect demo |
| `hlsgrits_config_example_tiles.yaml` | manual tile list | years + months | Fast startup demo |
| `hlsgrits_config_base_cn.yaml` | WKT — Beijing area | years + months | Full reference (Chinese annotations) |

Key config sections:

```yaml
roi:
  wkt: "POLYGON(...)"          # or: manual_mgrs_tiles: ["56LNL", ...]
  search_cloud_cover_max: 70   # CMR pre-filter (0-100)

time:
  years: [2021, 2024]
  months: [6, 7, 8]            # omit for all 12 months

output:
  base_dir: "D:/output/HLS"
  formats:
    cog: true
    zarr: true

processing:
  composite_method: "median"   # median | mean | max_ndvi
  cloud_mask_flags: [0, 1]     # 0=clear, 1=water
  spectral_bands: [B02, B03, B04, B05, B06, B07]
  indices: [NDVI, EVI, NDWI, NDBI, NBR]

parallel:
  enabled: true
  max_workers: 2               # <= 16 GB RAM: 1-2 | 32 GB: 2-3 | >= 64 GB: 4-6
```

---

## Output COG Band Order

Each monthly COG contains 13 bands in the following order:

| Band # | Name | Description |
|--------|------|-------------|
| 1 | B02 | Blue reflectance [0–1] |
| 2 | B03 | Green reflectance [0–1] |
| 3 | B04 | Red reflectance [0–1] |
| 4 | B05 | NIR (B8A for S30, B05 for L30) |
| 5 | B06 | SWIR-1 (B11 / B06) |
| 6 | B07 | SWIR-2 (B12 / B07) |
| 7 | NDVI | Normalized Difference Vegetation Index |
| 8 | EVI | Enhanced Vegetation Index |
| 9 | NDWI | Normalized Difference Water Index |
| 10 | NDBI | Normalized Difference Built-up Index |
| 11 | NBR | Normalized Burn Ratio |
| 12 | valid_obs | Number of clear observations composited (uint8) |
| 13 | data_source | Bitmask: 1=L30, 2=S30, 3=both (uint8) |

---

## Zarr Store Structure

```
HLS_monthly.zarr/
  .zattrs      # crs, transform, mgrs_tile_id, composite_method, ...
  time/        # datetime64[ns], first day of each month
  x/           # UTM easting, pixel centres (float64)
  y/           # UTM northing, pixel centres (float64)
  B02/ ... B07/
  NDVI/ EVI/ NDWI/ NDBI/ NBR/
  valid_obs/
  data_source/
```

Open with xarray:

```python
import xarray as xr
ds = xr.open_zarr("D:/QGIS/hlsgrits-dataset/PNG_EastNewBritain/56LNL/zarr/HLS_monthly.zarr")
print(ds)
ndvi_jun2021 = ds["NDVI"].sel(time="2021-06-01")
```

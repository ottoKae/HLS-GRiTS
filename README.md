<p align="center">
  <img src="assets/logo.svg" width="224" height="189" alt="HLS-GRiTS: stacked optical tiles and a harmonized grid">
</p>
<p align="center">
  <em>An HLS spatiotemporal data cube ready for direct agentic access.</em>
  <br>
  <em>30 m MGRS tiles with scene and monthly time series in COG and Zarr.</em>
</p>
<p align="center"><strong>English</strong> | <a href="README.zh-CN.md" lang="zh-CN">简体中文</a></p>
<p align="center">
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&amp;logoColor=white" alt="Python 3.12 or later"></a>
  <a href="https://github.com/ottoKae/HLS-GRiTS/releases/tag/v0.2.0"><img src="https://img.shields.io/badge/version-0.2.0-orange" alt="Version 0.2.0"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-237C73" alt="License: Apache-2.0"></a>
</p>
<p align="center">
  <a href="https://github.com/ottoKae/HLS-GRiTS/actions/workflows/ci.yml"><img src="https://github.com/ottoKae/HLS-GRiTS/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI on main"></a>
  <a href=".github/workflows/ci.yml"><img src="https://img.shields.io/badge/Windows-0078D4" alt="Windows CI"></a>
  <a href=".github/workflows/ci.yml"><img src="https://img.shields.io/badge/Linux-FCC624?logo=linux&amp;logoColor=black" alt="Linux CI"></a>
</p>

---

**HLS-GRiTS organizes NASA HLS (Harmonized Landsat Sentinel-2) observations into COG and Zarr time series by MGRS tile.** Use YAML configuration and CLI commands to download scenes, filter pixels with Fmask, build monthly composites, and calculate spectral indices; read the results in GIS or Python for vegetation, land-cover, and change analysis.

The project installs and runs independently. The Python distribution is `hls-grits`; both the import name and CLI command are `hlsgrits`.

> This documentation describes **0.2.0**. Start with the installation below; see the [CHANGELOG](CHANGELOG.md) for migration and version history. CI builds and runs offline tests on Windows and Linux with Python 3.12.

## Core features

- **Two time scales:** keep individual acquisitions or build monthly mean, median, or max-NDVI composites.
- **Band mapping:** standard workflows use B02–B07; a dedicated scene workflow uses eight physical names: Coastal, Blue, Green, Red, NIR, SWIR1, SWIR2, and Cirrus.
- **Quality and indices:** filter Fmask bits, calculate NDVI, EVI, NDWI, NDBI, and NBR, and record valid observations and sensor contributions in monthly products.
- **Access and inspection:** COG for GIS, Zarr for time-series analysis, and Catalog/STAC for indexing and metadata inspection.

## Data and legend

| Label | Meaning | Role in the workflow |
| --- | --- | --- |
| **L30** | HLS Landsat product | Landsat 8/9 optical observations at 30 m |
| **S30** | HLS Sentinel-2 product | Optical observations at 30 m, harmonized with L30 |
| **Fmask** | Pixel quality bitmask | Cloud, shadow, and other quality filtering |
| **COG** | Cloud Optimized GeoTIFF | Raster inspection and GIS visualization |
| **Zarr** | Chunked multidimensional array storage | Reading time and spatial subsets |

The stacked tiles represent harmonized Landsat and Sentinel-2 observations; the common grid represents the tile-based time-series archive. The orange orbit and TS identify the GRiTS series.

**Choose a starting point:** [Install and run](#quick-start) · [Band mapping](#band-mapping) · [Outputs](#output-products) · [Configuration](#configuration) · [CLI](#cli-reference) · [Grid compatibility](#relationship-to-s1-grits)

## Quick start

### Requirements

- Python ≥ 3.12.
- 16 GB RAM; 32 GB or more recommended for larger workloads.
- A free [NASA Earthdata account](https://urs.earthdata.nasa.gov).

### Install

```bash
git clone https://github.com/ottoKae/HLS-GRiTS.git
cd HLS-GRiTS
pip install -e .
hlsgrits --version
```

When migrating from the former distribution, run `python -m pip uninstall hls-grits-core` in the environment you use, then install from the new directory. Reinstallation updates the editable-install path. Existing output data does not need renaming.

The `mosaic` command also requires `gdalwarp`, `gdalbuildvrt`, and `gdal_translate` on your system PATH. Scene downloads and monthly composites use the Python dependencies installed above.

### Configure NASA Earthdata credentials

Set environment variables in your shell:

```powershell
# PowerShell
$env:EARTHDATA_USERNAME="your_username"
$env:EARTHDATA_PASSWORD="your_password"
```

```bash
# Bash
export EARTHDATA_USERNAME=your_username
export EARTHDATA_PASSWORD=your_password
```

In Windows CMD, use `set EARTHDATA_USERNAME=your_username` and `set EARTHDATA_PASSWORD=your_password`.

Alternatively, create `~/.netrc`:

```text
machine urs.earthdata.nasa.gov login your_username password your_password
```

### MGRS grid index

WKT selection uses the bundled `s1_mgrs.parquet` polygon index, with no manual initialization. This differs from the older optional `mgrs_grid.parquet` lookup table. See [grid provenance](docs/provenance.md).

### Run

```bash
# Monthly composites
hlsgrits process --config configs/hlsgrits_config_example_tiles.yaml

# Scene downloads with B02–B07 names
hlsgrits process_scenes --config configs/hlsgrits_config_example_tiles.yaml

# Scene downloads with eight physical band names
hlsgrits process_scenes_8bands --config configs/hlsgrits_config_8bands_tiles.yaml
```

Both examples select tile **46SEG** in **June 2024** and use output paths relative to the current working directory. Use the eight-band configuration with `process_scenes_8bands`; monthly processing uses the standard configuration.

## Band mapping

HLS brings together Landsat OLI observations (**L30**) and Sentinel-2 MSI observations (**S30**). Corresponding spectral channels have different native band numbers. Standard HLS-GRiTS workflows use **L30-style logical names** such as `B05` for NIR; the eight-band scene workflow uses the physical names below.

| Physical name | L30 native band | S30 native band |
| --- | --- | --- |
| Coastal | B01 | B01 |
| Blue | B02 | B02 |
| Green | B03 | B03 |
| Red | B04 | B04 |
| NIR | B05 | **B8A** |
| SWIR1 | B06 | **B11** |
| SWIR2 | B07 | **B12** |
| Cirrus | B09 | **B10** |

The S30 NIR counterpart is **B8A**, whose narrower spectral response is closer to Landsat B05 than the broad B08 channel.

### Standard workflow

[`HLS_BAND_ALIAS`](src/hlsgrits/hls_search.py) maps `B05 → B8A`, `B06 → B11`, and `B07 → B12` for S30. L30 names pass through unchanged. Downloads resolve the native asset names before compositing and index calculation, so both sensors use the same logical names downstream.

```yaml
processing:
  # Blue, Green, Red, NIR, SWIR1, SWIR2
  spectral_bands: [B02, B03, B04, B05, B06, B07]
```

These six bands support all five built-in indices. Use `B05` for NIR in this configuration, rather than the S30-specific name `B8A`.

### Eight-band scene workflow

The separate [`BANDS_8_ALIAS`](src/hlsgrits/workflow_8bands.py) mapping adds Coastal and Cirrus and uses physical names. Select it with `process_scenes_8bands` and `configs/hlsgrits_config_8bands_tiles.yaml`. Coastal and Cirrus are not included in the standard monthly output.

## Output products

HLS-GRiTS produces quality-filtered scene and monthly products. The paths and band table below describe standard monthly output. Scene Zarr stores default to `HLS_scenes.zarr` and use acquisition timestamps.

| Format | Use | Example path |
| --- | --- | --- |
| **COG** | GIS visualization, including QGIS | `output/46SEG/cog/46SEG_HLS_Monthly_FUSED_2024-06.tif` |
| **Zarr** | Scientific analysis and time-series modeling | `output/46SEG/zarr/HLS_monthly.zarr` |

### Monthly bands

| Position | Name | Meaning |
| --- | --- | --- |
| 1 | `B02` | Blue reflectance |
| 2 | `B03` | Green reflectance |
| 3 | `B04` | Red reflectance |
| 4 | `B05` | NIR reflectance: L30 B05 / S30 B8A |
| 5 | `B06` | SWIR1 reflectance: L30 B06 / S30 B11 |
| 6 | `B07` | SWIR2 reflectance: L30 B07 / S30 B12 |
| 7 | `NDVI` | (NIR − Red) / (NIR + Red) |
| 8 | `EVI` | Enhanced Vegetation Index |
| 9 | `NDWI` | (Green − NIR) / (Green + NIR) |
| 10 | `NDBI` | (SWIR1 − NIR) / (SWIR1 + NIR) |
| 11 | `NBR` | (NIR − SWIR2) / (NIR + SWIR2) |
| 12 | `valid_obs` | Count of valid observations |
| 13 | `data_source` | Sensor contribution mask: 1 = L30, 2 = S30, 3 = both |

The multiband COG stores all bands as `float32`. Zarr stores reflectance and indices as `float32`, and `valid_obs`/`data_source` as `uint8`. Reflectance scaling multiplies raw values by 0.0001; it does not clip them to [0, 1].

```text
output/
├── 46SEG/
│   ├── cog/
│   │   └── 46SEG_HLS_Monthly_FUSED_2024-06.tif
│   └── zarr/
│       └── HLS_monthly.zarr/
│           ├── B02/ B03/ B04/ B05/ B06/ B07/
│           ├── NDVI/ EVI/ NDWI/ NDBI/ NBR/
│           ├── valid_obs/ data_source/
│           ├── time/ x/ y/
│           └── .zattrs
└── catalog.parquet
```

## Configuration

Start from a complete file in `configs/` and edit the relevant sections:

| File | Purpose |
| --- | --- |
| [`hlsgrits_config_example_tiles.yaml`](configs/hlsgrits_config_example_tiles.yaml) | Monthly composites and standard scene downloads; includes WKT guidance |
| [`hlsgrits_config_8bands_tiles.yaml`](configs/hlsgrits_config_8bands_tiles.yaml) | Scene downloads with eight physical band names |

### Spatial selection

Use either a WKT polygon in **EPSG:4326** (longitude/latitude) to select intersecting MGRS tiles:

```yaml
roi:
  wkt: "POLYGON((100.0 13.0,101.2 13.0,101.2 14.1,100.0 14.1,100.0 13.0))"
  search_cloud_cover_max: 80
```

Or specify tile IDs directly:

```yaml
roi:
  manual_mgrs_tiles: ["46SEG", "46SFG"]
  search_cloud_cover_max: 80
```

Remove `manual_mgrs_tiles` when switching the example to WKT. `search_cloud_cover_max` is the scene-level cloud-cover threshold (0–100) used in CMR search. Pixel filtering is configured separately through Fmask.

### Time selection

Select years and optional months:

```yaml
time:
  years: [2021, 2024]
  months: [6, 7, 8]    # Omit to select all months
```

Or request the full archive through an end year:

```yaml
time:
  full: 2026          # Starts at 2013-04; limited to completed months
```

Current and future months are skipped with a warning. For example, if the run date is 2026-04-14, `years: [2026], months: [3, 4, 5]` processes March and skips April and May. In `full` mode, the end date is clipped to the last fully completed month.

### Processing

```yaml
processing:
  products: [HLSL30, HLSS30]
  composite_method: "median"    # median | mean | max_ndvi
  min_valid_pixels: 3           # Minimum valid observations per pixel
  fmask_mode: "bitfield"
  fmask_reject_bits: [1, 2, 3]  # Cloud, adjacent to cloud, cloud shadow
  spectral_bands: [B02, B03, B04, B05, B06, B07]
  indices: [NDVI, EVI, NDWI, NDBI, NBR]
  apply_scale_factor: true      # Raw reflectance values × 0.0001

  zarr_time_fix:
    enabled: true              # Sort the time dimension after updates
    create_backup: true
    backup_dir: null
```

Pixels with fewer than `min_valid_pixels` observations are set to NaN in the composite.

| Method | Use | Memory behavior |
| --- | --- | --- |
| `median` | Robust to residual cloud/shadow outliers | Processes one band at a time |
| `mean` | Averaging well-filtered observations | Processes one band at a time |
| `max_ndvi` | Selects the acquisition with the highest NDVI | Loads all bands together; uses more memory |

**Fmask defaults:** `bitfield` mode rejects bits **1, 2, and 3** (cloud, adjacent to cloud, and cloud shadow) and always excludes fill value 255. In HLS V2.0, bit 0 is reserved and unused, bit 4 indicates snow/ice, bit 5 water, and bits 6–7 aerosol level. Choose rejection bits for your application; see [Table 9 of the HLS V2.0 User Guide](https://lpdaac.usgs.gov/documents/1698/HLS_User_Guide_V2.pdf#page=22).

`cloud_mask_flags` applies only to the legacy `fmask_mode: discrete`; it does not control bitfield filtering.

### Parallelism and memory

The shipped examples use one worker. Increase concurrency to suit available memory:

```yaml
parallel:
  enabled: true
  max_workers: 2

memory:
  max_memory_gb: "auto"      # Automatic detection or a numeric limit in GB
  batch_strategy: "auto"    # auto | yearly | quarterly | monthly
```

## CLI reference

| Command | Purpose |
| --- | --- |
| `hlsgrits process --config <yaml>` | Build monthly products |
| `hlsgrits process_scenes --config <yaml>` | Download standard-band scenes |
| `hlsgrits process_scenes_8bands --config <yaml>` | Download scenes with eight physical band names |
| `hlsgrits scenes search --config <yaml> --tile <ID> --start <date> --end <date>` | Search available scenes |
| `hlsgrits scenes catalog --tile <ID> --output-dir <dir>` | Inspect the scene index |
| `hlsgrits catalog rebuild --output-dir <dir>` | Rebuild catalog.parquet from COG files |
| `hlsgrits catalog validate --output-dir <dir>` | Validate catalog integrity |
| `hlsgrits catalog inspect --output-dir <dir>` | Summarize tile coverage |
| `hlsgrits tile inspect --tile <ID> --output-dir <dir>` | Inspect one tile's time coverage |
| `hlsgrits mosaic --month <YYYY-MM> --band <BAND> --output-dir <dir>` | Mosaic neighboring tiles |

See [the CLI reference](docs/cli_reference.md) for full parameters.

```bash
hlsgrits process --config configs/hlsgrits_config_example_tiles.yaml
hlsgrits catalog rebuild --output-dir ./output
hlsgrits catalog validate --output-dir ./output
hlsgrits catalog inspect --output-dir ./output
hlsgrits tile inspect --tile 46SEG --output-dir ./output
hlsgrits mosaic --month 2024-06 --band NDVI --output-dir ./output --format COG
```

## Read Zarr with xarray

```python
import xarray as xr

ds = xr.open_zarr("output/46SEG/zarr/HLS_monthly.zarr")
print(ds)
# Dimensions: (time: N, y: H, x: W); inspect the actual product
# Variables: B02–B07, NDVI, EVI, NDWI, NDBI, NBR, valid_obs, data_source

ndvi = ds["NDVI"].sel(time="2024-06-01")
```

## Relationship to S1-GRiTS

HLS-GRiTS installs independently and does not require [S1-GRiTS](https://github.com/ottoKae/S1-GRiTS). Both organize products by MGRS tile. A shared tile ID and 30 m resolution alone do not establish pixel alignment.

Monthly processing currently uses the S1-style grid calculation retained in this repository; scene workflows use HLS grids and source-image metadata. Before fusion, compare the actual **CRS, transform, shape, and full x/y coordinates**, and define the temporal alignment. Reproject or resample incompatible grids first; `xr.merge()` does not perform geographic reprojection. See [grid provenance and version boundaries](docs/provenance.md).

| | S1-GRiTS | HLS-GRiTS |
| --- | --- | --- |
| Observations | Sentinel-1 SAR | Landsat 8/9 + Sentinel-2 optical |
| Data access | ASF | NASA Earthdata |
| Processing options | Depend on S1 version and configuration | Fmask filtering; mean / median / max-NDVI |
| Monthly timestamps | Inspect the actual product | `YYYY-MM-01T00:00:00` |

## Development and validation

See [contribution and publication boundaries](CONTRIBUTING.md) before sharing code, configuration, or diagnostic output.

```bash
python -m pip install -e ".[dev]"
python -m pytest tests --basetemp .test-tmp/local -p no:cacheprovider
```

Offline tests do not require Earthdata credentials. The real HLS/S1 alignment test runs only when `HLS_GRITS_TEST_HLS_ZARR` and `HLS_GRITS_TEST_S1_ZARR` point to local products; otherwise it is explicitly skipped.

```bash
python -m pip install hatchling
python -m hatchling build
```

Build releases from committed source and check version, license, and bundled grid assets. CI installs the wheel and runs offline tests on Linux and Windows.

## Documentation and license

[CLI parameters](docs/cli_reference.md) · [Grid provenance](docs/provenance.md) · [Changelog](CHANGELOG.md) · [Releases](https://github.com/ottoKae/HLS-GRiTS/releases) · [Issues](https://github.com/ottoKae/HLS-GRiTS/issues)

HLS-GRiTS is licensed under [Apache-2.0](LICENSE). When using it in a paper or analysis, record the software version, configuration, and HLS product version.

<p align="center"><img src="assets/logo.svg" width="224" height="189" alt="HLS-GRiTS"></p>
<p align="center">
  <strong>Landsat and Sentinel-2 in one 30 m cube.</strong><br>
  <em>Explore scenes and monthly changes locally.</em>
</p>
<p align="center"><strong>English</strong> | <a href="README.zh-CN.md" lang="zh-CN">简体中文</a></p>
<p align="center">
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&amp;logoColor=white" alt="Python 3.12+"></a>
  <a href="#quick-start"><img src="https://img.shields.io/badge/CLI-hlsgrits-FE7402" alt="hlsgrits CLI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GRiTS%20NC%201.0-226476" alt="GRiTS Noncommercial Software License 1.0"></a>
</p>
<p align="center">
  <a href="https://hls.gsfc.nasa.gov/"><img src="https://img.shields.io/badge/HLS-L30%20%2B%20S30-042566" alt="HLS L30 + S30"></a>
  <a href="#read-a-time-series"><img src="https://img.shields.io/badge/Output-COG%20%2B%20Zarr-6B51A3" alt="COG / Zarr"></a>
  <a href="https://github.com/ottoKae/HLS-GRiTS/actions/workflows/ci.yml"><img src="https://github.com/ottoKae/HLS-GRiTS/actions/workflows/ci.yml/badge.svg?branch=main" alt="Windows and Linux CI on main"></a>
</p>
<p align="center"><a href="#ten-years-of-hls-in-california">California</a> · <a href="#quick-start">Start</a> · <a href="#build-and-check">Build</a> · <a href="#read-a-time-series">Read</a> · <a href="#documentation-and-citation">Docs</a></p>

---

🛰️ **[HLS-GRiTS](https://github.com/ottoKae/HLS-GRiTS)** organizes [NASA HLS](https://hls.gsfc.nasa.gov/) observations by MGRS tile and time for the [GRiTS Data Cubes](https://github.com/ottoKae/GRiTS_Data_Cubes_Agent) series. NASA harmonizes Landsat 8/9 (**L30**) and Sentinel-2 (**S30**) surface reflectance on a 30 m grid.

🔎 Search NASA Earthdata by tile and date. Review the scene count before downloading.<br>
📦 Keep individual scenes or use Fmask to build monthly composites. Open GeoTIFFs in GIS and read time series from Zarr.<br>
💬 Run `hlsgrits` yourself or ask an agent with local terminal access to check the configuration and commands.

## Ten years of HLS in California

**How many dates does Landsat add to Sentinel-2?** In 2025 a 300 m square in Northern California had 99 usable Sentinel-2 dates and 54 Landsat dates. They shared 25 dates. Landsat added **29 days**, bringing the total to **128 distinct UTC dates**.

<p align="center">
  <a href="https://raw.githubusercontent.com/ottoKae/HLS-GRiTS/aeccae5e84981df9ed54d003c5299247e7dc29ea/assets/california-hls.png">
    <picture>
      <source media="(max-width: 600px)" srcset="https://raw.githubusercontent.com/ottoKae/HLS-GRiTS/aeccae5e84981df9ed54d003c5299247e7dc29ea/assets/california-hls-mobile.png">
      <img src="https://raw.githubusercontent.com/ottoKae/HLS-GRiTS/aeccae5e84981df9ed54d003c5299247e7dc29ea/assets/california-hls.png" alt="Landsat and Sentinel-2 cover 128 distinct days in 2025 at the white square. Four seasonal views share a stretch. The lower NDVI curve shows 115 of 120 months from 2016 through 2025." width="100%">
    </picture>
  </a>
</p>

The white square marks the sample in all four views. Cyan circles show L30 scenes and orange triangles show S30 scenes. The bars count **scenes** per month, including repeat visits on the same day. The white line shows the normalized difference vegetation index (NDVI) from monthly composites. **115 of 120 months** met the coverage rule. Gaps remain open.

<details>
<summary>Reproduce the window, screening and monthly estimates</summary>

- **Source.** The example uses NASA HLS v2.0 [L30](https://developers.google.com/earth-engine/datasets/catalog/NASA_HLS_HLSL30_v002) and [S30](https://developers.google.com/earth-engine/datasets/catalog/NASA_HLS_HLSS30_v002) windows from Google Earth Engine, queried on 2026-12-28 UTC. We used HLS-GRiTS locally for Fmask screening, band compositing, NDVI and Zarr output. The standard CLI below uses Earthdata directly and requires no Earth Engine account.
- **Location.** Start from the [NASA tutorial field](https://github.com/nasa/HLS-Data-Resources/blob/add514cdd9dc8d150a970ad235976e27102c10fe/data/Field_Boundary.geojson). The 128 × 128 pixel maps are centered at 579870 m E, 4417590 m N in EPSG:32610, on the 30 m grid of HLS tile `10TEK`. North is up. The central 10 × 10 pixels sample the landscape, which can include several land covers.
- **Selection.** Filter `T10TEK_` image IDs from 2016-01-01 through 2025-12-31 by `CLOUD_COVERAGE ≤ 80%`. Of 1,701 scenes, 1,437 passed. Exclude Fmask fill (255) and bits 1, 2 and 3. Use finite, nonnegative red and near-infrared (NIR) pairs with a positive sum. Earth Engine supplies scaled reflectance as `B4` and `B5` (L30) or `B8A` (S30).
- **Calculation.** Use `(NIR − red) / (NIR + red)` per pixel for each scene. Each month, pool all passing pixel pairs from both products, including same-day acquisitions. Require three pairs per pixel, take the median of each band separately, then compute NDVI. Report the spatial median for a scene or month only when at least 80 of 100 pixels qualify. This case adds a paired-band check to the standard workflow.
- **Read the counts.** The ten-year sample contains 1,187 qualifying scenes on 1,049 dates. The monthly series skips April and October 2016, January and February 2017, and January 2018. The low S30 point on 2025-02-05 remains in the plot. Fmask flagged 64 pixels as water, which this screen permits.
- **Display.** For January, April, July and October 2025, alternate L30 and S30. Choose the scene closest to the 18th with 0% reported tile cloud and all 100 sample pixels valid, breaking ties by earlier acquisition. Map NIR, red and green to RGB with fixed linear ranges of 0.02–0.42, 0.02–0.145 and 0.03–0.115. The maps show reflectance before pixel screening.

</details>

## Quick start

Use Python 3.12 or later in a clean environment. Run the examples from the repository root. The installed command should print `hlsgrits 0.2.1`.

```bash
git clone https://github.com/ottoKae/HLS-GRiTS.git
cd HLS-GRiTS
python -m pip install -e .
hlsgrits --version
```

Register for a free [NASA Earthdata Login](https://urs.earthdata.nasa.gov/). For search and download, set `EARTHDATA_USERNAME` and `EARTHDATA_PASSWORD` in your local environment or use a private `~/.netrc`. See [authentication options](docs/cli_reference.md#authentication). Keep credentials out of YAML, chat and Git.

**Search first.** This separate [tutorial configuration](configs/hlsgrits_config_example_tiles.yaml) selects **46SEG in June 2024**. The command queries metadata only and prints a count plus up to 20 scenes. Set `--max-cloud 80` to match the YAML threshold.

```bash
hlsgrits scenes search --config configs/hlsgrits_config_example_tiles.yaml --tile 46SEG --start 2024-06-01 --end 2024-06-30 --max-cloud 80
```

<details>
<summary>Try a local agent without downloading imagery</summary>

Give an agent access to the installed CLI and this checkout. No credentials are needed for this offline request.

> Read the standard example YAML and run `hlsgrits scenes search --help`. Report the tile, dates, products, cloud threshold and output folder. Show the search command and stop before any network request or file change.

</details>

## Build and check

**Monthly composites.** The next command downloads bands for the entire tile. Check available disk space and memory first. The example writes one monthly GeoTIFF under `output/46SEG/cog/` and appends to `output/46SEG/zarr/HLS_monthly.zarr`.

```bash
hlsgrits process --config configs/hlsgrits_config_example_tiles.yaml
```

The default workflow excludes clouds, shadows, pixels adjacent to either, and fill values. It takes the monthly median of each band at pixels with at least three valid observations, then calculates NDVI, EVI, NDWI, NDBI and NBR.

Open `46SEG_HLS_Monthly_FUSED_2024-06.tif` in GIS and view band 7 (NDVI). To check more months, see [catalog inspection](docs/cli_reference.md#monthly-catalog-and-tile-inspection). The optional `catalog rebuild` command replaces the root index.

<details>
<summary>Individual scenes, eight bands and repeat runs</summary>

Use these alternatives when acquisition times matter. The standard scene configuration uses logical bands `B02`–`B07` and Fmask. Inspect the scene catalog separately from the monthly index.

```bash
hlsgrits process_scenes --config configs/hlsgrits_config_example_tiles.yaml
hlsgrits scenes catalog --tile 46SEG --output-dir ./output
```

For Coastal, Blue, Green, Red, NIR, SWIR1, SWIR2 and Cirrus, use the [eight-band configuration](configs/hlsgrits_config_8bands_tiles.yaml). It writes under `output/8bands/`.

```bash
hlsgrits process_scenes_8bands --config configs/hlsgrits_config_8bands_tiles.yaml
```

Scene runs can skip entries marked complete with the requested bands. Monthly Zarr skips an existing month at write time, but downloads and GeoTIFF writes may run again. Use a fresh output directory when changing the grid or processing rules.

</details>

## Read a time series

After a successful monthly run, read the central 10 × 10 pixels of **46SEG**. This example prints each stored month, its finite pixel count and the median NDVI. A month with fewer than 80 finite values returns `NaN`. Add more months to `time.months` to extend the series.

```python
import numpy as np
import zarr

cube = zarr.open_group("output/46SEG/zarr/HLS_monthly.zarr", mode="r")
months = cube["time"][:].astype("datetime64[ns]").astype("datetime64[M]")
ndvi = cube["NDVI"]
_, ny, nx = ndvi.shape
y, x = ny // 2, nx // 2
print(cube.attrs["crs"], ndvi.shape)

for i, month in enumerate(months):
    patch = ndvi[i, y-5:y+5, x-5:x+5]
    good = patch[np.isfinite(patch)]
    value = np.median(good) if good.size >= 80 else np.nan
    print(month, good.size, value)
```

The monthly arrays use `(time, y, x)`. With the default median method, `valid_obs` counts observations for the first available band, usually `B02`. It cannot establish paired red and NIR support. `data_source` records which sensors passed Fmask at each pixel (1 for L30, 2 for S30, 3 for both). See [Zarr and xarray](docs/cli_reference.md#reading-monthly-zarr) for a labeled subset.

## Documentation and citation

**[GRiTS Noncommercial Software License 1.0](LICENSE)**　Starting with `0.2.1`, project-owned code is free for noncommercial research, teaching and personal projects. **Commercial use and paid delivery are prohibited**, including paid client work by universities, internal business use and paid APIs. Earlier versions and third-party materials retain their original terms.

- [CLI, configuration and band mapping](docs/cli_reference.md) · [Grid compatibility with S1-GRiTS](docs/provenance.md)
- [Release notes](CHANGELOG.md) · [Contributing](CONTRIBUTING.md) · [Previous release 0.2.0](https://github.com/ottoKae/HLS-GRiTS/releases/tag/v0.2.0)

Cite the [NASA HLS products](docs/cli_reference.md#data-citation) you use separately and record the software version, configuration and acquisition dates.

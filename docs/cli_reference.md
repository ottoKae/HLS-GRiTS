# HLS-GRiTS CLI reference

[English quick start](../README.md#quick-start) · [中文快速开始](../README.zh-CN.md#快速开始) · [Configuration](#configuration) · [Band mapping](#band-mapping) · [Monthly arrays](#reading-monthly-zarr) · [Mosaics](#mosaics)

NASA’s Harmonized Landsat Sentinel-2 (HLS) products supply the source observations. Use this guide for the **0.2.1** command line.

## Installation

Use Python 3.12 or later. Run these commands from the repository root in an isolated environment. For an older editable checkout, uninstall `hls-grits-core` from that environment before installing the current distribution, `hls-grits`. Existing data directories keep their names.

```bash
python -m pip install -e .
hlsgrits --version
hlsgrits --help
```

The import and executable are both named `hlsgrits`. Start with a single worker and a completed month. Check memory and disk space before expanding to more tiles. Only mosaicking requires additional GDAL executables on `PATH`.

## Authentication

[Register with NASA Earthdata](https://urs.earthdata.nasa.gov/) before running a search or download. The CLI calls [earthaccess](https://earthaccess.readthedocs.io/en/latest/user/howto/authenticate/) and selects a strategy as follows.

1. When both `EARTHDATA_USERNAME` and `EARTHDATA_PASSWORD` are set, it uses the environment. Inject these from a local secret manager or set them for a private session. Clear stale values before switching strategies.
2. Otherwise it uses the local `.netrc` file in your home directory. Add the entry below, replacing the two placeholders locally. Restrict read access to your account (on Linux and macOS, `chmod 600 ~/.netrc`).

```text
machine urs.earthdata.nasa.gov login YOUR_USERNAME password YOUR_PASSWORD
```

Keep credentials and authenticated URLs out of configuration files, Git, screenshots, issues and agent prompts. Use the default HTTPS transport with certificate verification enabled. Local reads and catalog inspection require no login.

## Discovery

```bash
hlsgrits scenes search --config configs/hlsgrits_config_example_tiles.yaml --tile 46SEG --start 2024-06-01 --end 2024-06-30 --max-cloud 80
```

This command requests NASA Common Metadata Repository (CMR) records and prints the count and up to 20 entries. It takes products from the YAML and the tile, date range and cloud ceiling from the command line. The search default of 50% differs from the example YAML's 80%. If a search returns zero, check authentication, network messages, tile and dates before interpreting the result as a coverage gap.

## Configuration

Copy the [standard example](../configs/hlsgrits_config_example_tiles.yaml) or [eight-band scene example](../configs/hlsgrits_config_8bands_tiles.yaml) into `configs/local/` for private edits. Paths in the examples are relative to the working directory. The following excerpt shows the standard selections.

```yaml
roi:
  manual_mgrs_tiles: ["46SEG"]
  search_cloud_cover_max: 80
time:
  years: [2024]
  months: [6]
output:
  base_dir: "./output"
  formats: {cog: true, zarr: true}
  zarr_chunks: {time: 1, y: 1024, x: 1024}
processing:
  products: [HLSL30, HLSS30]
  spectral_bands: [B02, B03, B04, B05, B06, B07]
  indices: [NDVI, EVI, NDWI, NDBI, NBR]
  composite_method: "median"
  min_valid_pixels: 3
  apply_scale_factor: true
  fmask_mode: "bitfield"
  fmask_reject_bits: [1, 2, 3]
```

- **Extent.** A nonempty `roi.manual_mgrs_tiles` takes precedence. To select intersecting tiles instead, remove it and set `roi.wkt` to a longitude/latitude polygon in EPSG:4326, for example `"POLYGON((100 13,101 13,101 14,100 14,100 13))"`. This selects entire tiles. The bundled `s1_mgrs.parquet` handles intersection without a setup step. See [grid provenance](provenance.md).
- **Time.** `years` lists individual years. `months` selects calendar months within each year. Omit it to request whole years. Explicit month lists skip current and future months. The alternative `time: {full: 2024}` starts on 2013-04-11 and stops at the earlier of the chosen year end and the last complete month. Availability varies by product and tile.
- **Quality.** The scene cloud ceiling is a catalog filter. At pixel level, Fmask bit positions 1, 2 and 3 (numbered from zero) mark cloud, adjacency to cloud or shadow, and cloud shadow. Bitfield mode also rejects fill 255. Snow/ice and water alone pass this example. For a land-only analysis, review the mask and explicitly choose the surface types to retain.
- **Resources.** The example runs tiles serially. For parallel runs, set `parallel.enabled` and limit `parallel.max_workers` according to available RAM. The `max_ndvi` method holds multiple band stacks at once. Check the [standard configuration](../configs/hlsgrits_config_example_tiles.yaml) for logging, memory and network settings.

## Monthly composites

```bash
hlsgrits process --config configs/hlsgrits_config_example_tiles.yaml
```

The command searches by tile and date, reads Fmask and reflectance, composites pixels and writes configured outputs. It can fetch source bands independently of the individual-scene workflow. A month without granules can be absent. Check stored timestamps before comparing series.

- `median` and `mean` reduce each band independently after masking. The program computes the indices from those band composites. For example, monthly NDVI is `(NIR − red) / (NIR + red)` using the monthly NIR and red values.
- `min_valid_pixels` sets the minimum number of observations **per pixel**. With the default value of 3, a band with fewer than three eligible samples at a given pixel returns `NaN` there.
- `max_ndvi` uses red and NIR to choose an acquisition for each pixel. Make sure all band stacks share the same acquisitions before using this method.
- The monthly grid uses the retained S1 grid builder at 30 m. Scene products use source metadata. Compare CRS, transform, shape and coordinates before combining products. [Grid checks](provenance.md#grid-compatibility) explain the limits of alignment.

The standard configuration uses these paths.

```text
output/46SEG/cog/46SEG_HLS_Monthly_FUSED_2024-06.tif
output/46SEG/zarr/HLS_monthly.zarr/
```

Zarr checks for a stored month **at write time**. A repeat run can still fetch bands, compute a composite and rewrite the monthly GeoTIFF. When changing the grid, method, bands or mask, use a new `output.base_dir` to keep the products consistent.

## Scene downloads and discovery

Choose the command that matches the configuration. Both examples request June 2024 for 46SEG. They use different output roots.

```bash
hlsgrits process_scenes --config configs/hlsgrits_config_example_tiles.yaml
hlsgrits scenes catalog --tile 46SEG --output-dir ./output
```

```bash
hlsgrits process_scenes_8bands --config configs/hlsgrits_config_8bands_tiles.yaml
hlsgrits scenes catalog --tile 46SEG --output-dir ./output/8bands
```

The examples request multiband GeoTIFFs with Fmask under `<base>/<tile>/cog/`. `scenes.zarr_scenes.enabled` controls `<base>/<tile>/zarr/HLS_scenes.zarr`. Keep the observation timestamp and sensor when counting acquisitions. Two or more scenes can share a UTC date.

When Fmask is available, `scenes.min_valid_pixels_pct` screens the fraction of valid pixels across the scene, 10% in these examples. Inspect Fmask inside your own window as well. A repeat run can skip a scene when the tile catalog records it as complete and lists the requested bands. Check actual files if the catalog may be stale. This check does not resume partial byte transfers.

## Band mapping

Standard processing uses L30-style logical names. For Sentinel-2 choose `B05` in the standard YAML to request narrow NIR (`B8A` in S30). The eight-band scene command uses physical names and adds Coastal and Cirrus.

| Physical name | Standard name | L30 asset | S30 asset |
| --- | --- | --- | --- |
| Coastal | — | B01 | B01 |
| Blue | B02 | B02 | B02 |
| Green | B03 | B03 | B03 |
| Red | B04 | B04 | B04 |
| NIR | B05 | B05 | B8A |
| SWIR1 | B06 | B06 | B11 |
| SWIR2 | B07 | B07 | B12 |
| Cirrus | — | B09 | B10 |

For NASA HLS GeoTIFF inputs, the reflectance reader converts the raw fill value −9999 to `NaN` and applies a factor of 0.0001 by default. It leaves values outside [0, 1] unclipped. Fmask retains its bit values. Check units before using a different provider. The Earth Engine example on the [homepage](../README.md#ten-years-of-hls-in-california) uses reflectance values already scaled by that provider.

## Output COG band order

The monthly Cloud Optimized GeoTIFF (COG) stores 13 `float32` bands. A missing spectral or index output keeps its slot with `NaN` values.

| Position | Variable | Meaning |
| --- | --- | --- |
| 1–6 | `B02` to `B07` | Blue, green, red, NIR, SWIR1, SWIR2 |
| 7 | `NDVI` | Normalized difference vegetation index |
| 8 | `EVI` | Enhanced vegetation index |
| 9 | `NDWI` | (Green − NIR) / (Green + NIR) |
| 10 | `NDBI` | (SWIR1 − NIR) / (SWIR1 + NIR) |
| 11 | `NBR` | (NIR − SWIR2) / (NIR + SWIR2) |
| 12 | `valid_obs` | Observation count for the first contributing band in the default median workflow |
| 13 | `data_source` | Fmask support by sensor, 0 neither, 1 L30, 2 S30, 3 both |

`data_source` comes from the quality masks before individual spectral bands are read. Neither field proves that both red and NIR were available on the same dates. To count valid pairs, intersect the per-scene band and Fmask checks.

## Reading monthly Zarr

The root attributes include `tile_id`, `crs`, `transform`, `grid_id` and `composite_method`. Arrays use `(time, y, x)`, with pixel-center coordinates in UTM meters. Each stored time is an integer number of nanoseconds since 1970-01-01, representing the first day of the composite month. Reflectance and indices use `float32`. Counts and source flags use `uint8`, with zero meaningful for both.

HLS-GRiTS 0.2.1 writes `_ARRAY_DIMENSIONS` attributes on monthly arrays. Some xarray and Zarr v3 combinations require the separate `dimension_names` metadata for `xr.open_zarr`. The following read-only example loads just a 10 × 10 window and supplies its dimensions explicitly. It keeps the original count and source flag values.

```python
import xarray as xr
import zarr

cube = zarr.open_group("output/46SEG/zarr/HLS_monthly.zarr", mode="r")
_, ny, nx = cube["NDVI"].shape
ys = slice(ny // 2 - 5, ny // 2 + 5)
xs = slice(nx // 2 - 5, nx // 2 + 5)
names = ("NDVI", "valid_obs", "data_source")
window = xr.Dataset(
    {k: (("time", "y", "x"), cube[k][:, ys, xs]) for k in names},
    coords={
        "time": cube["time"][:].astype("datetime64[ns]"),
        "y": cube["y"][ys],
        "x": cube["x"][xs],
    },
    attrs={"crs": cube.attrs["crs"]},
)
print(window)
```

## Monthly catalog and tile inspection

The optional `catalog rebuild` command **replaces** the root `catalog.parquet` with a file index containing only monthly COG paths, months, tile IDs and sizes. Preserve a merged catalog first if you need its scene records or additional metadata. Per-tile catalogs stay in place. Use the following sequence in a dedicated monthly output directory. Relative paths resolve from your working directory.

```bash
hlsgrits catalog rebuild --output-dir ./output
hlsgrits catalog validate --output-dir ./output
hlsgrits catalog inspect --output-dir ./output
hlsgrits tile inspect --tile 46SEG --output-dir ./output
hlsgrits tile inspect --tile 46SEG --output-dir ./output --month 2024-06
```

- `validate` checks required columns and paths. Missing files produce a warning even when the command exits successfully. Read the warning text.
- `inspect` summarizes indexed files. `tile inspect` filters by tile and optional month. For individual acquisitions use `scenes catalog`. These checks do not validate Zarr array contents or science quality.

## Mosaics

Install `gdalwarp`, `gdalbuildvrt` and `gdal_translate` on `PATH`. The mosaic command accepts monthly multi-band files. `--band` is a required label and the result includes the other bands.

```bash
hlsgrits mosaic --month 2024-06 --band NDVI --output-dir ./output
hlsgrits mosaic --month 2024-06 --band B04 --format COG --crs EPSG:4326
hlsgrits mosaic --month 2024-06 --band NDVI --keep-utm --mgrs-prefix 46S
```

`--output-dir` points to source tiles (default `./output`). `--output` selects the destination (default `analysis_results/mosaic/`). `--format` defaults to `VRT`. Choose `COG` for a self-contained file. `--crs` defaults to `EPSG:4326`. Use `--keep-utm` only for compatible grids and `--mgrs-prefix` to limit the tile selection. Check categorical quality flags separately after reprojection.

## Data citation

For the NASA HLS v2.0 products in the example, cite [L30](https://developers.google.com/earth-engine/datasets/catalog/NASA_HLS_HLSL30_v002#citations) (DOI `10.5067/HLS/HLSL30.002`) and [S30](https://developers.google.com/earth-engine/datasets/catalog/NASA_HLS_HLSS30_v002#citations) (DOI `10.5067/HLS/HLSS30.002`). Record the actual input collection, processing version and retrieval date for your own results. See [NASA HLS](https://hls.gsfc.nasa.gov/) for product information.

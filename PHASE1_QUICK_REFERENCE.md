# Phase 1 Quick Reference - Module API

## stac_writer.py

### Main Functions

```python
# Build STAC Item for scene
item = build_scene_stac_item(
    granule_id="HLS.L30.T46SEG.2025159T042017.v2.0",
    tile_id="46SEG",
    sensor="L30",  # or "S30"
    datetime_str="2025-06-08T04:20:17Z",
    crs="EPSG:32650",
    transform=[30.0, 0.0, 399960.0, 0.0, -30.0, 5890260.0],
    width=3660,
    height=3660,
    bands=["B02", "B03", "B04", "B05", "B06", "B07", "Fmask", ...],
    cloud_cover=15.5,
    valid_pixel_pct=92.3,
    fmask_breakdown={"fmask_clear_land": 92.1, "fmask_cloud": 5.2, ...},
    config=config
)

# Build STAC Item for monthly
item = build_monthly_stac_item(
    tile_id="46SEG",
    month="2025-06",
    crs="EPSG:32650",
    transform=[30.0, 0.0, 399960.0, 0.0, -30.0, 5890260.0],
    width=3660,
    height=3660,
    bands=["B02", "B03", "B04", "B05", "B06", "B07", "NDVI", ...],
    n_scenes=8,
    mean_cloud_cover=12.5,
    mean_valid_pct=88.3,
    composite_method="median",
    sensors_used=["L30", "S30"],
    config=config
)

# Add asset to item
add_asset(item, "zarr", "../zarr/HLS_scenes.zarr", "application/vnd+zarr", roles=["data"])

# Set item links
set_links(item, 
    self_href="./HLS.L30.T46SEG.2025159T042017.v2.0.json",
    collection_href="../../collection.json",
    root_href="../../collection.json")

# Write to disk
path = write_stac_item(item, "output/46SEG/scenes/HLS.L30.T46SEG.2025159T042017.v2.0.json")
```

---

## preview_generator.py

### Main Functions

```python
# Generate scene preview from COG
preview_path = generate_scene_preview(
    cog_path="output/46SEG/cog/46SEG_L30_20250608T042017.tif",
    output_path="output/46SEG/scenes/HLS.L30.T46SEG.2025159T042017.v2.0_preview.png",
    bands_rgb=["B04", "B03", "B02"],  # Red, Green, Blue
    size=(512, 512),
    stretch=True
)

# Generate monthly preview from Zarr
preview_path = generate_monthly_preview(
    zarr_path="output/46SEG/zarr/HLS_monthly.zarr",
    time_index=0,  # Which month (0=first)
    output_path="output/46SEG/monthly/46SEG_HLS_2025-06_v1_preview.png",
    bands_rgb=["B04", "B03", "B02"],
    size=(512, 512),
    stretch=True
)

# Histogram stretching utility
stretched = apply_histogram_stretch(rgb_array, lower_percentile=2.0, upper_percentile=98.0)
```

---

## collection_builder.py

### Main Functions

```python
# Build collection dict
collection = build_collection(
    catalog_df=global_catalog,
    collection_id="hls-grits-monthly",
    output_root="output",
    config=config
)

# Compute global extent
bbox, start_dt, end_dt = compute_global_extent(catalog_df)

# Build summaries
summaries = build_summaries(catalog_df)

# Collect item links
links = collect_item_links("output", catalog_df)

# Write collection to disk
path = write_collection(
    catalog_df=global_catalog,
    output_root="output",
    collection_id="hls-grits-monthly",
    config=config
)
```

---

## catalog_consolidator.py

### Main Functions

```python
# Consolidate tile catalogs
global_catalog = consolidate_tile_catalogs("output")

# Validate and sort
global_catalog = sort_and_validate(global_catalog)

# Write global catalog
path = write_global_catalog(global_catalog, "output/catalog.parquet")

# Full workflow (recommended)
global_catalog = consolidate_and_validate(
    output_dir="output",
    write_output=True
)
```

---

## Configuration (YAML)

```yaml
output:
  stac:
    enabled: true
    write_items: true
    generate_collection: true
    extensions: [datacube, eo, processing]
  
  preview:
    enabled: true
    format: "png"
    size: [512, 512]
    bands_rgb: ["B04", "B03", "B02"]
    stretch: true
    lower_percentile: 2.0
    upper_percentile: 98.0
  
  catalog:
    consolidate: true
    compute_file_sizes: true
    validate_links: true
```

---

## Integration Pattern

### Scene Workflow (after append_scene_to_zarr)

```python
from hlsgrits.stac_writer import build_scene_stac_item, add_asset, set_links, write_stac_item
from hlsgrits.preview_generator import generate_scene_preview
from hlsgrits.canonical_catalog import normalize_catalog_record, upsert_catalog

# 1. Build STAC
item = build_scene_stac_item(...)
add_asset(item, "zarr", "../zarr/HLS_scenes.zarr", ...)
set_links(item, ...)
write_stac_item(item, f"scenes/{granule_id}.json")

# 2. Generate preview
generate_scene_preview(cog_path, f"scenes/{granule_id}_preview.png", ...)

# 3. Update catalog
record = normalize_catalog_record({...})
upsert_catalog(base_dir, tile_id, record)
```

### Monthly Workflow (after monthly Zarr write)

```python
from hlsgrits.stac_writer import build_monthly_stac_item, add_asset, set_links, write_stac_item
from hlsgrits.preview_generator import generate_monthly_preview
from hlsgrits.collection_builder import write_collection

# 1. Build STAC
item = build_monthly_stac_item(...)
add_asset(item, "zarr", "../zarr/HLS_monthly.zarr", ...)
set_links(item, ...)
write_stac_item(item, f"monthly/{item_id}.json")

# 2. Generate preview
generate_monthly_preview(zarr_path, 0, f"monthly/{item_id}_preview.png", ...)

# 3. Update catalog
record = normalize_catalog_record({...})
upsert_catalog(base_dir, tile_id, record)

# 4. Generate collection (after all tiles)
write_collection(global_catalog, output_root, ...)
```

### Global Consolidation (after all tiles)

```python
from hlsgrits.catalog_consolidator import consolidate_and_validate
from hlsgrits.collection_builder import write_collection

# 1. Consolidate
global_catalog = consolidate_and_validate("output", write_output=True)

# 2. Generate collection (if not already done)
write_collection(global_catalog, "output", ...)
```

---

## Error Handling Pattern

```python
if config.get("output", {}).get("stac", {}).get("enabled", False):
    try:
        item = build_scene_stac_item(...)
        write_stac_item(item, output_path)
    except Exception as e:
        logger.warning("Failed to generate STAC Item: %s", e)
        # Continue processing — don't block scene download

if config.get("output", {}).get("preview", {}).get("enabled", False):
    try:
        generate_scene_preview(cog_path, preview_path, ...)
    except Exception as e:
        logger.warning("Failed to generate preview: %s", e)
        # Continue processing — don't block scene download
```

---

## File Paths Generated

After implementing all phases:

```
output_dir/
├── collection.json                          # Global STAC Collection
├── catalog.parquet                          # Global consolidated catalog
│
└── {tile_id}/
    ├── catalog.parquet                      # Tile-level catalog
    ├── zarr/
    │   ├── HLS_scenes.zarr/
    │   └── HLS_monthly.zarr/
    ├── cog/
    │   └── {tile}_{sensor}_{date}.tif
    ├── scenes/
    │   ├── {granule_id}.json                # Phase 2
    │   └── {granule_id}_preview.png         # Phase 2
    └── monthly/
        ├── {tile}_{month}_v1.json           # Phase 3
        └── {tile}_{month}_v1_preview.png    # Phase 3
```

---

## Validation Commands

```bash
# Validate STAC Collection
stac-validator output/collection.json

# Validate individual STAC Item
stac-validator output/46SEG/scenes/{granule_id}.json

# Check preview images exist
ls -lh output/46SEG/scenes/*_preview.png
ls -lh output/46SEG/monthly/*_preview.png

# Check global catalog
python -c "import pandas as pd; df = pd.read_parquet('output/catalog.parquet'); print(len(df), 'records')"
```

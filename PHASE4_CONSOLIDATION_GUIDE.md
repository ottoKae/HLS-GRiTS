# Phase 4: Global Consolidation Workflow Guide

## Integration Point in workflow.py

After all tiles and all products (scenes + monthly) have been processed, add this consolidation step:

```python
# Phase 4 Integration: In workflow.py after run_multi_mgrs_monthly_workflow() completes

if config.get("output", {}).get("catalog", {}).get("consolidate", False):
    logger.info("Starting global catalog consolidation...")
    
    from hlsgrits.catalog_consolidator import consolidate_and_validate
    from hlsgrits.collection_builder import write_collection
    
    # Consolidate all tile-level catalogs into global catalog
    global_catalog = consolidate_and_validate(
        output_dir=str(output_dir),
        write_output=True  # Writes to {output_dir}/catalog.parquet
    )
    
    if global_catalog is not None and not global_catalog.empty:
        logger.info("Global catalog consolidation complete: %d total records", len(global_catalog))
        
        # Generate collection.json if not already done
        if config.get("output", {}).get("stac", {}).get("generate_collection", False):
            collection_path = write_collection(
                global_catalog,
                output_root=str(output_dir),
                collection_id="hls-grits-monthly",
                config=config
            )
            logger.info("Global collection written: %s", collection_path)
    else:
        logger.warning("Global catalog consolidation produced no records")
```

## Consolidation Workflow Steps

### Step 1: Discover all tile catalogs

```python
from hlsgrits.catalog_consolidator import consolidate_tile_catalogs

# Scans {output_dir}/ for subdirectories containing catalog.parquet
global_catalog = consolidate_tile_catalogs(str(output_dir))
```

This function:
- Walks output_dir looking for {tile}/catalog.parquet files
- Loads each tile catalog into pandas DataFrame
- Concatenates all DataFrames
- Sorts by [tile_id, product_type, datetime]
- Returns consolidated DataFrame

### Step 2: Validate and clean

```python
from hlsgrits.catalog_consolidator import sort_and_validate

global_catalog = sort_and_validate(global_catalog)
```

This function:
- Removes duplicate item_ids (keeps first)
- Validates status field values ("complete", "partial", "failed", "deprecated")
- Validates temporal consistency (start_datetime <= end_datetime)
- Logs warnings for any anomalies

### Step 3: Write global catalog

```python
from hlsgrits.catalog_consolidator import write_global_catalog

catalog_path = write_global_catalog(
    global_catalog,
    output_path=f"{output_dir}/catalog.parquet"
)
```

Writes consolidated catalog to {output_dir}/catalog.parquet

### Step 4: Generate global collection (if STAC enabled)

```python
from hlsgrits.collection_builder import write_collection

collection_path = write_collection(
    global_catalog,
    output_root=str(output_dir),
    collection_id="hls-grits-monthly",
    config=config
)
```

Generates {output_dir}/collection.json with:
- Global bounding box (aggregated from all tiles)
- Temporal extent (min/max dates across all products)
- Summaries (unique tiles, sensors, composite methods, etc.)
- Links to all STAC Items

## Final Directory Structure After Phase 4

```
output_dir/
├── collection.json                   # Global STAC Collection
├── catalog.parquet                   # Global consolidated catalog
│
└── {tile_id}/
    ├── catalog.parquet              # Tile-level catalog (persists)
    ├── zarr/
    │   ├── HLS_scenes.zarr/
    │   └── HLS_monthly.zarr/
    ├── cog/
    │   ├── {tile}_{sensor}_{date}.tif
    │   ├── {tile}_{month}_{band}.tif     (optional)
    │   └── {tile}_{month}_{index}.tif    (optional)
    ├── scenes/
    │   ├── {granule_id}.json
    │   └── {granule_id}_preview.png
    └── monthly/
        ├── {tile}_{month}_v1.json
        └── {tile}_{month}_v1_preview.png
```

## Global Catalog Schema

The consolidated catalog.parquet has 34 columns (from HLS_CATALOG_COLUMNS):

**Identity**: item_id, collection_id, product_type, product_label, schema_version  
**Spatial**: tile_id, sensor, crs, transform, width, height, grid_id, grid_name, grid_version, resolution_x, resolution_y  
**Temporal**: datetime, start_datetime, end_datetime, month  
**Observation**: granule_id, cloud_cover, valid_pixel_pct, n_scenes, composite_method  
**Assets**: zarr_path, cog_path, preview_path, item_path  
**Processing**: bands (JSON), processing_level, fmask_config (JSON)  
**Status**: status, file_size_mb  

Example queries on global catalog:

```python
import pandas as pd

catalog = pd.read_parquet("output_dir/catalog.parquet")

# All monthly records for a specific tile
tile_monthly = catalog[(catalog["tile_id"] == "50SKE") & (catalog["product_type"] == "monthly")]

# All records for a specific month across all tiles
month_records = catalog[catalog["month"] == "2024-06"]

# Complete records only
complete = catalog[catalog["status"] == "complete"]

# Records with valid preview images
with_preview = catalog[catalog["preview_path"].notna()]
```

## Collection.json Structure

Global collection.json includes:

```json
{
  "stac_version": "1.1.0",
  "stac_extensions": [
    "https://stac-extensions.github.io/datacube/v2.3.0/schema.json",
    "https://stac-extensions.github.io/eo/v1.1.0/schema.json",
    "https://stac-extensions.github.io/processing/v1.2.0/schema.json"
  ],
  "type": "Collection",
  "id": "hls-grits-monthly",
  "title": "HLS-GRiTS: Monthly Composite Time Series",
  "extent": {
    "spatial": {"bbox": [[west, south, east, north]]},
    "temporal": {"interval": [["2024-01-01T00:00:00Z", null]]}
  },
  "summaries": {
    "mgrs:tile_id": ["50SKE", "50SLF", ...],
    "hlsgrits:sensor": ["L30", "S30", "FUSED"],
    "hlsgrits:composite_method": ["median", "mean", "max_ndvi"],
    "platform": ["landsat-8", "landsat-9", "sentinel-2a", "sentinel-2b"],
    "instruments": ["oli", "tirs", "msi"]
  },
  "links": [
    {"rel": "item", "href": "./50SKE/monthly/50SKE_HLS_2024-01_v1.json"},
    {"rel": "item", "href": "./50SLF/monthly/50SLF_HLS_2024-01_v1.json"},
    ...
  ]
}
```

## Testing Consolidation

After running Phase 4, validate:

1. **Global catalog exists**:
   ```bash
   ls -lh output_dir/catalog.parquet
   ```

2. **Global collection exists**:
   ```bash
   ls -lh output_dir/collection.json
   ```

3. **Record counts**:
   ```python
   import pandas as pd
   catalog = pd.read_parquet("output_dir/catalog.parquet")
   print(f"Total records: {len(catalog)}")
   print(f"Scenes: {len(catalog[catalog['product_type'] == 'scenes'])}")
   print(f"Monthly: {len(catalog[catalog['product_type'] == 'monthly'])}")
   ```

4. **Validate STAC Collection**:
   ```bash
   stac-validator output_dir/collection.json
   ```

5. **Verify all links resolve**:
   ```python
   import json
   from pathlib import Path
   
   collection = json.load(open("output_dir/collection.json"))
   output_dir = Path("output_dir")
   
   for link in collection["links"]:
       if link["rel"] == "item":
           item_path = output_dir / link["href"].lstrip("./")
           if not item_path.exists():
               print(f"BROKEN LINK: {link['href']}")
           else:
               print(f"OK: {link['href']}")
   ```

## Performance Considerations

- Consolidation is I/O intensive: reads all tile catalogs from disk
- On large deployments (100+ tiles), consolidation may take 1-5 minutes
- The write operation creates an intermediate consolidated DataFrame in memory
- Typical global catalog.parquet size: ~100KB per 1000 records (varies by config)

## Error Handling

During consolidation:
- Missing tile catalogs: logged as warnings, consolidation continues
- Corrupt tile catalogs: logged as warnings, tile skipped
- Duplicate item_ids: first occurrence kept, others removed
- Temporal consistency errors: logged as warnings, record retained

Consolidation is designed to be forgiving — missing or corrupt data doesn't halt the process.

## Integration with Existing Workflows

### Option 1: Automatic (Recommended)

Add to workflow.py after `run_multi_mgrs_monthly_workflow()`:

```python
# Automatic consolidation after all processing
if config.get("output", {}).get("catalog", {}).get("consolidate", False):
    from hlsgrits.catalog_consolidator import consolidate_and_validate
    consolidate_and_validate(str(output_dir), write_output=True)
```

### Option 2: Manual

User can run consolidation separately:

```python
from hlsgrits.catalog_consolidator import consolidate_and_validate
from pathlib import Path

consolidate_and_validate(Path("/path/to/output"), write_output=True)
```

### Option 3: CLI Command (Future)

```bash
hlsgrits catalog consolidate /path/to/output
```

# Phase 3: Monthly Composite Workflow Integration Guide

## Integration Points in hls_io.py

### After monthly Zarr is written (in `write_monthly_zarr()` or equivalent)

When a monthly composite is written to the Zarr store, add these calls:

```python
# Phase 3 Integration: After monthly Zarr write in hls_io.py
# (e.g., at the end of write_monthly_zarr() or in workflow.py after it completes)

if config.get("output", {}).get("stac", {}).get("enabled", False):
    # 1. Build STAC Item for monthly composite
    from hlsgrits.stac_writer import build_monthly_stac_item, add_asset, set_links, write_stac_item
    
    stac_item = build_monthly_stac_item(
        tile_id=tile_id,
        month=month,  # "YYYY-MM"
        crs=crs,
        transform=transform,
        width=width,
        height=height,
        bands=["B02", "B03", "B04", "B05", "B06", "B07", "NDVI", "EVI", "NDWI", "NDBI", "NBR", "valid_obs", "data_source"],
        n_scenes=n_scenes,
        mean_cloud_cover=mean_cloud_cover,
        mean_valid_pct=mean_valid_pct,
        composite_method=composite_method,
        sensors_used=sensors_used,
        config=config,
    )
    
    # Add assets
    add_asset(stac_item, "zarr", "../zarr/HLS_monthly.zarr", "application/vnd+zarr", roles=["data"])
    
    # Optional: Add per-band COGs if they exist
    for band in ["B02", "B03", "B04", "B05", "B06", "B07", "B11"]:
        cog_path = f"../cog/{tile_id}_{month}_{band}.tif"
        if os.path.exists(os.path.join(tile_dir, cog_path)):
            add_asset(stac_item, f"cog_{band}", cog_path, 
                     "image/tiff; application=geotiff; profile=cloud-optimized",
                     roles=["data"])
    
    # Optional: Add spectral indices as COGs
    for index in ["NDVI", "EVI", "NDWI", "NDBI", "NBR"]:
        cog_path = f"../cog/{tile_id}_{month}_{index}.tif"
        if os.path.exists(os.path.join(tile_dir, cog_path)):
            add_asset(stac_item, f"index_{index}", cog_path,
                     "image/tiff; application=geotiff; profile=cloud-optimized",
                     roles=["data", "index"])
    
    # Set links
    item_id = f"{tile_id}_HLS_{month}_v1"
    set_links(stac_item,
        self_href=f"./{item_id}.json",
        collection_href="../../collection.json",
        root_href="../../collection.json")
    
    # Write STAC Item JSON
    monthly_dir = tile_dir / "monthly"
    monthly_dir.mkdir(exist_ok=True)
    item_path = write_stac_item(stac_item, monthly_dir / f"{item_id}.json")

if config.get("output", {}).get("preview", {}).get("enabled", False):
    # 2. Generate preview PNG from Zarr
    from hlsgrits.preview_generator import generate_monthly_preview
    
    item_id = f"{tile_id}_HLS_{month}_v1"
    preview_path = tile_dir / "monthly" / f"{item_id}_preview.png"
    zarr_path = tile_dir / "zarr" / "HLS_monthly.zarr"
    
    # time_index: which time step to extract (0 = first month, 1 = second, etc.)
    # For single-month Zarr, use time_index=0
    time_index = 0
    
    preview_config = config.get("output", {}).get("preview", {})
    generate_monthly_preview(
        zarr_path=str(zarr_path),
        time_index=time_index,
        output_path=str(preview_path),
        bands_rgb=preview_config.get("bands_rgb", ["B04", "B03", "B02"]),
        size=tuple(preview_config.get("size", [512, 512])),
        stretch=preview_config.get("stretch", True),
    )

# 3. Update catalog record with STAC and preview paths
from hlsgrits.canonical_catalog import normalize_catalog_record, upsert_catalog

item_id = f"{tile_id}_HLS_{month}_v1"

catalog_record = normalize_catalog_record({
    "item_id": item_id,
    "collection_id": "hls-grits-monthly",
    "product_type": "monthly",
    "product_label": f"monthly_{month}",
    "tile_id": tile_id,
    "sensor": "FUSED",  # Monthly composites fuse L30 + S30
    "crs": crs,
    "transform": transform,
    "width": width,
    "height": height,
    "month": month,  # "YYYY-MM"
    "start_datetime": f"{month}-01T00:00:00Z",
    "end_datetime": f"{month}-{last_day:02d}T23:59:59Z",
    "n_scenes": n_scenes,
    "composite_method": composite_method,
    "zarr_path": f"zarr/HLS_monthly.zarr",
    "item_path": f"monthly/{item_id}.json",
    "preview_path": f"monthly/{item_id}_preview.png",
    "bands": ["B02", "B03", "B04", "B05", "B06", "B07", "NDVI", "EVI", "NDWI", "NDBI", "NBR", "valid_obs", "data_source"],
    "processing_level": "L3",
    "fmask_config": config.get("processing", {}).get("fmask_mode"),
    "status": "complete",
})

upsert_catalog(base_dir / tile_id, tile_id, catalog_record)
```

## Integration in workflow.py

After `run_multi_mgrs_monthly_workflow()` completes all tiles:

```python
# Phase 3 Integration: In workflow.py after monthly processing completes

if config.get("output", {}).get("stac", {}).get("generate_collection", False):
    # Generate collection.json after all tiles are processed
    from hlsgrits.collection_builder import write_collection
    from hlsgrits.canonical_catalog import load_tile_catalog
    import pandas as pd
    
    # Collect all monthly catalogs
    all_catalogs = []
    for tile_id in tile_ids:
        tile_catalog = load_tile_catalog(output_dir, tile_id)
        monthly_df = tile_catalog[tile_catalog["product_type"] == "monthly"]
        if not monthly_df.empty:
            all_catalogs.append(monthly_df)
    
    if all_catalogs:
        global_catalog = pd.concat(all_catalogs, ignore_index=True)
        collection_path = write_collection(
            global_catalog,
            output_root=str(output_dir),
            collection_id="hls-grits-monthly",
            config=config
        )
        logger.info("Collection written: %s", collection_path)
```

## Directory Structure After Phase 3

```
output_dir/
├── collection.json                   (NEW - global STAC Collection)
│
└── {tile_id}/
    ├── zarr/
    │   ├── HLS_scenes.zarr/          (existing)
    │   └── HLS_monthly.zarr/         (existing)
    ├── cog/
    │   ├── {tile}_{sensor}_{date}.tif     (existing scenes)
    │   ├── {tile}_{month}_{band}.tif      (optional monthly bands)
    │   └── {tile}_{month}_{index}.tif     (optional monthly indices)
    ├── scenes/
    │   ├── {granule_id}.json         (from Phase 2)
    │   └── {granule_id}_preview.png  (from Phase 2)
    ├── monthly/                      (NEW)
    │   ├── {tile}_{month}_v1.json    (NEW - STAC Item)
    │   └── {tile}_{month}_v1_preview.png (NEW - RGB preview)
    └── catalog.parquet               (updated with monthly records)
```

## Config Requirements

Ensure hlsgrits_config_*.yaml has:

```yaml
output:
  stac:
    enabled: true
    write_items: true
    generate_collection: true      # Generate collection.json after all tiles
  preview:
    enabled: true
    bands_rgb: ["B04", "B03", "B02"]
    size: [512, 512]
    stretch: true
  catalog:
    consolidate: true              # Will be done in Phase 4
    compute_file_sizes: true
```

## Time Index Selection

When generating preview from Zarr:
- For tile-level monthly Zarr (typically one month): use `time_index=0`
- For accumulated Zarr (multiple months): use appropriate index for desired month
- The Zarr store's `time` coordinate array tells you which datetime each index represents

Example:
```python
import zarr
store = zarr.open_group("zarr/HLS_monthly.zarr", mode="r")
times = pd.to_datetime(store["time"][:], unit="ns")
# Find index for specific month
month_index = np.where(times.dt.to_period("M") == pd.Period(month, freq="M"))[0][0]
```

## Error Handling

- If STAC generation fails: log warning, continue
- If preview generation fails: log warning, continue
- If catalog update fails: log warning, continue
- Collection generation failures don't block tile processing

Use try/except blocks around each new integration point to ensure robustness.

# Phase 2: Scene Workflow Integration Guide

## Integration Points in scene_zarr.py

### After `append_scene_to_zarr()` completes (line 474)

When a scene is appended to the Zarr store, add these calls:

```python
# Phase 2 Integration: After append_scene_to_zarr() in calling code
# (e.g., in scene_downloader.py or wherever append_scene_to_zarr is called)

if config.get("output", {}).get("stac", {}).get("enabled", False):
    # 1. Build STAC Item for scene
    from hlsgrits.stac_writer import build_scene_stac_item, add_asset, set_links, write_stac_item
    
    stac_item = build_scene_stac_item(
        granule_id=granule.granule_id,
        tile_id=tile_id,
        sensor=sensor,  # "L30" or "S30"
        datetime_str=datetime_str,
        crs=crs,
        transform=transform,
        width=width,
        height=height,
        bands=["B02", "B03", "B04", "B05", "B06", "B07", "Fmask", "NDVI", "EVI", "NDWI", "NDBI", "NBR"],
        cloud_cover=cloud_cover,
        valid_pixel_pct=valid_pixel_pct,
        fmask_breakdown={...},
        config=config,
    )
    
    # Add assets
    add_asset(stac_item, "zarr", "../zarr/HLS_scenes.zarr", "application/vnd+zarr", roles=["data"])
    add_asset(stac_item, "cog", f"../cog/{tile_id}_{sensor}_{date}.tif", "image/tiff; application=geotiff; profile=cloud-optimized", roles=["data"])
    
    # Set links
    set_links(stac_item, 
        self_href=f"./{granule.granule_id}.json",
        collection_href="../../collection.json",
        root_href="../../collection.json")
    
    # Write STAC Item JSON
    scenes_dir = tile_dir / "scenes"
    scenes_dir.mkdir(exist_ok=True)
    item_path = write_stac_item(stac_item, scenes_dir / f"{granule.granule_id}.json")

if config.get("output", {}).get("preview", {}).get("enabled", False):
    # 2. Generate preview PNG
    from hlsgrits.preview_generator import generate_scene_preview
    
    preview_path = tile_dir / "scenes" / f"{granule.granule_id}_preview.png"
    cog_path = tile_dir / "cog" / f"{tile_id}_{sensor}_{date}.tif"
    
    preview_config = config.get("output", {}).get("preview", {})
    generate_scene_preview(
        cog_path=str(cog_path),
        output_path=str(preview_path),
        bands_rgb=preview_config.get("bands_rgb", ["B04", "B03", "B02"]),
        size=tuple(preview_config.get("size", [512, 512])),
        stretch=preview_config.get("stretch", True),
    )

# 3. Update catalog record with STAC and preview paths
from hlsgrits.canonical_catalog import normalize_catalog_record, upsert_catalog

catalog_record = normalize_catalog_record({
    "item_id": granule.granule_id,
    "collection_id": "hls-grits-scenes",
    "product_type": "scenes",
    "product_label": f"scenes_{sensor}_{datetime_str}",
    "tile_id": tile_id,
    "sensor": sensor,
    "crs": crs,
    "transform": transform,
    "width": width,
    "height": height,
    "datetime": datetime_str,
    "start_datetime": datetime_str,
    "end_datetime": datetime_str,
    "granule_id": granule.granule_id,
    "cloud_cover": cloud_cover,
    "valid_pixel_pct": valid_pixel_pct,
    "zarr_path": f"zarr/HLS_scenes.zarr",
    "cog_path": f"cog/{tile_id}_{sensor}_{date}.tif",
    "item_path": f"scenes/{granule.granule_id}.json",
    "preview_path": f"scenes/{granule.granule_id}_preview.png",
    "bands": ["B02", "B03", "B04", "B05", "B06", "B07", "Fmask", "NDVI", "EVI", "NDWI", "NDBI", "NBR"],
    "processing_level": "L2",
    "fmask_config": config.get("processing", {}).get("fmask_mode"),
    "status": "complete",
})

upsert_catalog(base_dir / tile_id, tile_id, catalog_record)
```

## Integration in scene_downloader.py

The main entry point for scene workflow should:

1. Download HLS COG
2. Resample to S1-aligned grid
3. Write to HLS_scenes.zarr (existing: `append_scene_to_zarr()`)
4. Write COG file
5. **[NEW]** Generate STAC Item JSON to `{tile}/scenes/{granule_id}.json`
6. **[NEW]** Generate preview PNG to `{tile}/scenes/{granule_id}_preview.png`
7. **[NEW]** Update catalog with item_path and preview_path

## Directory Structure After Phase 2

```
output_dir/
└── {tile_id}/
    ├── zarr/
    │   └── HLS_scenes.zarr/         (existing)
    ├── cog/
    │   └── {tile}_{sensor}_{date}.tif  (existing)
    ├── scenes/                       (NEW)
    │   ├── {granule_id}.json         (NEW - STAC Item)
    │   └── {granule_id}_preview.png  (NEW - RGB preview)
    └── catalog.parquet               (updated with item_path, preview_path)
```

## Config Requirements

Ensure hlsgrits_config_*.yaml has:

```yaml
output:
  stac:
    enabled: true
    write_items: true
  preview:
    enabled: true
    bands_rgb: ["B04", "B03", "B02"]
    size: [512, 512]
    stretch: true
  catalog:
    compute_file_sizes: true
```

## Error Handling

- If STAC generation fails: log warning, continue (don't break scene processing)
- If preview generation fails: log warning, continue (don't break scene processing)
- If catalog update fails: log warning, continue (don't break scene processing)

Use try/except blocks around each new integration point to ensure robustness.

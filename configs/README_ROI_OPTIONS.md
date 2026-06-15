# HLS-GRiTS-core ROI Configuration Guide

HLS-GRiTS-core supports two flexible ROI (Region of Interest) modes, similar to S1-GRiTS-core.

## ROI Configuration Options

### Option 1: Manual MGRS Tiles (Recommended)

Explicitly specify MGRS tile IDs. This is **faster** as it skips geometry intersection calculations.

#### Single Tile
```yaml
roi:
  manual_mgrs_tiles: ["46SEG"]
  search_cloud_cover_max: 80
```

#### Multiple Tiles (Batch Processing)
```yaml
roi:
  manual_mgrs_tiles: ["46SEG", "46SFG", "46SGG"]
  search_cloud_cover_max: 80
```

**Use cases:**
- Known MGRS tiles for your study area
- Batch processing multiple tiles in parallel
- Faster startup (no WKT intersection needed)

### Option 2: WKT Polygon (Auto-detect)

Provide a WKT polygon, and HLS-GRiTS-core will automatically detect all intersecting MGRS tiles.

```yaml
roi:
  wkt: "POLYGON((116.0 39.5, 117.0 39.5, 117.0 40.5, 116.0 40.5, 116.0 39.5))"
  search_cloud_cover_max: 80
```

**Use cases:**
- Custom study area boundaries
- Don't know MGRS tile IDs
- Large regions spanning multiple tiles

**WKT format:**
- Coordinates in EPSG:4326 (longitude, latitude)
- Format: `POLYGON((lon1 lat1, lon2 lat2, ..., lon1 lat1))`
- Must close the polygon (first point = last point)

## Example Configurations

| Configuration File | Description | Use Case |
|-------------------|-------------|----------|
| `hlsgrits_config_example_tiles.yaml` | Single tile example (46SEG) | Testing, single tile processing |
| `hlsgrits_config_example_multitile.yaml` | Multiple tiles (batch processing) | Regional analysis, multiple tiles |
| `hlsgrits_config_example_wkt.yaml` | WKT polygon example | Custom boundaries, unknown tiles |

## Configuration Priority

HLS-GRiTS-core uses this priority order:

1. **manual_mgrs_tiles** (if specified) → Use explicit tiles
2. **wkt** (if no manual tiles) → Auto-detect tiles from WKT
3. **Error** (if neither specified) → Configuration error

## Implementation Details

HLS-GRiTS-core uses the same ROI logic as S1-GRiTS-core:

```python
def enumerate_mgrs_tiles(config: dict) -> list[str]:
    roi_config = config.get("roi", {})
    
    # Priority 1: Manual tiles
    manual_tiles = roi_config.get("manual_mgrs_tiles")
    if manual_tiles:
        return list(manual_tiles)
    
    # Priority 2: WKT auto-detection
    wkt_str = roi_config.get("wkt")
    if wkt_str:
        tiles = get_tiles_for_wkt(wkt_str)
        return tiles
    
    # Error: No ROI specified
    raise ValueError("Must specify 'manual_mgrs_tiles' or 'wkt'")
```

## MGRS Tile ID Format

MGRS tile IDs are **5 characters**:
- **2 digits**: UTM zone (01-60)
- **1 letter**: Latitude band (C-X, excluding I and O)
- **2 letters**: 100km grid square

**Examples:**
- `46SEG` - Beijing area (Zone 46, Band S, Grid EG)
- `17MPU` - Florida (Zone 17, Band M, Grid PU)
- `50TKM` - Beijing area (Zone 50, Band T, Grid KM)

## Common WKT Examples

### Beijing Area
```yaml
wkt: "POLYGON((116.0 39.5, 117.0 39.5, 117.0 40.5, 116.0 40.5, 116.0 39.5))"
```
Detected tiles: 50SKE, 50TKM, 50TLM

### Florida Keys
```yaml
wkt: "POLYGON((-81.0 24.5, -80.0 24.5, -80.0 25.5, -81.0 25.5, -81.0 24.5))"
```
Detected tiles: 17RNJ, 17RNK, 17RMJ

### Amazon Rainforest Sample
```yaml
wkt: "POLYGON((-62.0 -3.5, -61.0 -3.5, -61.0 -2.5, -62.0 -2.5, -62.0 -3.5))"
```
Detected tiles: 21MVR, 21MWR, 21MXR

## Performance Comparison

| Method | Startup Time | Use Case |
|--------|--------------|----------|
| Manual tiles | Fast (~0s) | Known tiles, production workflows |
| WKT auto-detect | Slower (~1-5s) | Exploratory analysis, custom boundaries |

## Parallel Processing

Both ROI modes support **parallel tile processing**:

```yaml
parallel:
  enabled: true
  max_workers: 4  # Process up to 4 tiles simultaneously
```

**Memory considerations:**
- Each tile requires ~2-4GB RAM
- Set `max_workers` based on available memory
- Example: 16GB RAM → max_workers: 4

## Validation

HLS-GRiTS-core validates MGRS tile IDs before processing:
- Checks tile ID format (5 characters)
- Validates tile exists in MGRS grid
- Reports errors for invalid tiles

## See Also

- S1-GRiTS-core ROI documentation (similar implementation)
- MGRS coordinate system: https://en.wikipedia.org/wiki/Military_Grid_Reference_System
- WKT format: https://en.wikipedia.org/wiki/Well-known_text_representation_of_geometry

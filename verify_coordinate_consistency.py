#!/usr/bin/env python3
"""
Verify coordinate consistency between COG and Zarr outputs.
"""
import sys
from pathlib import Path
import rasterio
import xarray as xr


def verify_coordinate_consistency(base_dir: str, tile_id: str):
    """Verify that COG and Zarr have identical coordinates."""
    base_dir = Path(base_dir)

    print(f"\n{'='*70}")
    print(f"Verifying coordinate consistency for {tile_id}")
    print(f"Base directory: {base_dir}")
    print(f"{'='*70}\n")

    # Get first COG
    cog_dir = base_dir / tile_id / "cog"
    cog_files = sorted(cog_dir.glob("*.tif"))

    if not cog_files:
        print("✗ No COG files found")
        return False

    first_cog = cog_files[0]
    print(f"✓ First COG: {first_cog.name}")

    # Extract COG coordinates
    with rasterio.open(str(first_cog)) as src:
        cog_transform = src.transform
        cog_crs = str(src.crs)
        cog_width = src.width
        cog_height = src.height

        # First pixel center
        cog_x_first = cog_transform.c + 0.5 * cog_transform.a
        cog_y_first = cog_transform.f + 0.5 * cog_transform.e

    print(f"  CRS: {cog_crs}")
    print(f"  Size: {cog_width} × {cog_height}")
    print(f"  First pixel center: ({cog_x_first:.2f}, {cog_y_first:.2f})")

    # Get Zarr
    zarr_path = base_dir / tile_id / "zarr" / "HLS_scenes.zarr"

    if not zarr_path.exists():
        print(f"\n✗ Zarr store not found at {zarr_path}")
        return False

    print(f"\n✓ Opening Zarr: {zarr_path.name}")

    try:
        ds = xr.open_zarr(str(zarr_path))
    except Exception as e:
        print(f"\n✗ Failed to open Zarr with xarray: {e}")
        return False

    # Extract Zarr coordinates
    zarr_x_first = float(ds.x.values[0])
    zarr_y_first = float(ds.y.values[0])
    zarr_crs = ds.attrs.get("crs", "unknown")
    zarr_width = ds.attrs.get("width", 0)
    zarr_height = ds.attrs.get("height", 0)

    print(f"  CRS: {zarr_crs}")
    print(f"  Size: {zarr_width} × {zarr_height}")
    print(f"  First pixel center: ({zarr_x_first:.2f}, {zarr_y_first:.2f})")

    # Compare
    print(f"\n{'='*70}")
    print("Comparison Results:")
    print(f"{'='*70}")

    all_ok = True

    # CRS
    if cog_crs == zarr_crs:
        print(f"✓ CRS matches: {cog_crs}")
    else:
        print(f"✗ CRS mismatch: COG={cog_crs}, Zarr={zarr_crs}")
        all_ok = False

    # Dimensions
    if cog_width == zarr_width and cog_height == zarr_height:
        print(f"✓ Dimensions match: {cog_width} × {cog_height}")
    else:
        print(f"✗ Dimensions mismatch: COG={cog_width}×{cog_height}, "
              f"Zarr={zarr_width}×{zarr_height}")
        all_ok = False

    # Coordinates (allow 1m tolerance)
    dx = abs(cog_x_first - zarr_x_first)
    dy = abs(cog_y_first - zarr_y_first)

    print(f"\nCoordinate differences:")
    print(f"  ΔX: {dx:.3f} m {'✓' if dx < 1.0 else '✗'}")
    print(f"  ΔY: {dy:.3f} m {'✓' if dy < 1.0 else '✗'}")

    if dx < 1.0 and dy < 1.0:
        print(f"\n✓ Coordinates match within tolerance (<1m)")
    else:
        print(f"\n✗ Coordinate mismatch exceeds tolerance (>1m)")
        all_ok = False

    # Check dimension_names
    if "dimension_names" in ds.attrs:
        print(f"\n✓ dimension_names metadata present")
    else:
        print(f"\n✗ dimension_names metadata missing")
        all_ok = False

    ds.close()

    print(f"\n{'='*70}")
    if all_ok:
        print("✅ ALL CHECKS PASSED - Coordinates are consistent!")
    else:
        print("❌ SOME CHECKS FAILED - Coordinates are inconsistent!")
    print(f"{'='*70}\n")

    return all_ok


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("Usage: python verify_coordinate_consistency.py <base_dir> <tile_id>")
        sys.exit(1)

    base_dir = sys.argv[1]
    tile_id = sys.argv[2]

    success = verify_coordinate_consistency(base_dir, tile_id)
    sys.exit(0 if success else 1)

"""
RGB preview image generator for HLS-GRiTS-core scenes and monthly composites.

Generates PNG quicklooks for visual QC:
- Scene previews from COG files
- Monthly composite previews from Zarr stores

Uses histogram stretching to enhance contrast.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

import numpy as np

from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Histogram stretching
# ---------------------------------------------------------------------------

def apply_histogram_stretch(
    rgb_array: np.ndarray,
    lower_percentile: float = 2.0,
    upper_percentile: float = 98.0,
) -> np.ndarray:
    """
    Apply histogram stretching to enhance contrast.

    Args:
        rgb_array: Input RGB array with shape (height, width, 3) and dtype float32 or float64.
                   Values assumed to be in [0, 10000] or similar reflectance range.
        lower_percentile: Lower percentile for contrast stretching (default 2%).
        upper_percentile: Upper percentile for contrast stretching (default 98%).

    Returns:
        Stretched RGB array with values in [0, 255] as uint8.
    """
    if rgb_array.size == 0:
        logger.warning("Empty RGB array provided to histogram stretching")
        return np.zeros((rgb_array.shape[0], rgb_array.shape[1], 3), dtype=np.uint8)

    stretched = np.zeros_like(rgb_array, dtype=np.uint8)

    for i in range(3):
        band = rgb_array[:, :, i].flatten()
        # Remove NaN and inf values
        band_clean = band[np.isfinite(band)]

        if len(band_clean) == 0:
            logger.warning("Band %d has no valid data", i)
            continue

        p_lower = np.percentile(band_clean, lower_percentile)
        p_upper = np.percentile(band_clean, upper_percentile)

        if p_upper <= p_lower:
            p_upper = p_lower + 1  # Avoid division by zero

        # Linear stretch: clip to [p_lower, p_upper], then scale to [0, 255]
        band_stretched = np.clip(rgb_array[:, :, i], p_lower, p_upper)
        band_stretched = ((band_stretched - p_lower) / (p_upper - p_lower)) * 255
        stretched[:, :, i] = band_stretched.astype(np.uint8)

    return stretched


# ---------------------------------------------------------------------------
# Scene preview generation (from COG)
# ---------------------------------------------------------------------------

def generate_scene_preview(
    cog_path: str | Path,
    output_path: str | Path,
    bands_rgb: list[str] | None = None,
    size: tuple[int, int] | None = None,
    stretch: bool = True,
) -> Optional[str]:
    """
    Generate RGB preview PNG from HLS COG file.

    Args:
        cog_path: Path to COG file.
        output_path: Path to write preview PNG to.
        bands_rgb: Band names for [R, G, B] (default: ['B04', 'B03', 'B02'] for natural color).
        size: Target size (height, width). If None, use full resolution.
        stretch: Apply histogram stretching (default True).

    Returns:
        Path to written preview PNG, or None on failure.
    """
    if bands_rgb is None:
        bands_rgb = ["B04", "B03", "B02"]  # Natural color: Red, Green, Blue

    try:
        import rasterio
        from PIL import Image
    except ImportError as e:
        logger.error("Missing required library: %s", e)
        return None

    try:
        with rasterio.open(cog_path) as src:
            # Read band descriptions to find matching bands
            descriptions = {src.descriptions[i]: i + 1 for i in range(src.count)}

            # Find band indices
            band_indices = []
            for band_name in bands_rgb:
                if band_name in descriptions:
                    band_indices.append(descriptions[band_name])
                else:
                    # Fallback: use position (e.g., B04 is band 3 in standard HLS)
                    logger.debug("Band %s not found in descriptions, using positional fallback", band_name)
                    band_indices.append(len(band_indices) + 1)

            # Read bands
            rgb_data = src.read(band_indices)  # Shape: (3, height, width)

            # Convert to (height, width, 3) and float32
            rgb_array = np.transpose(rgb_data, (1, 2, 0)).astype(np.float32)

            # Resize if requested
            if size is not None and size != (rgb_array.shape[0], rgb_array.shape[1]):
                try:
                    from PIL import Image as PILImage
                    rgb_pil = PILImage.fromarray(
                        rgb_array.astype(np.uint16)[:, :, 0] if rgb_array.shape[2] == 1
                        else np.uint8(np.clip(rgb_array / rgb_array.max() * 255, 0, 255))
                    )
                    rgb_pil = rgb_pil.resize(size[::-1], Image.LANCZOS)
                    rgb_array = np.array(rgb_pil, dtype=np.float32)
                except Exception as e:
                    logger.debug("Could not resize image: %s", e)

            # Apply histogram stretching
            if stretch:
                rgb_stretched = apply_histogram_stretch(rgb_array)
            else:
                rgb_stretched = np.clip(rgb_array / rgb_array.max() * 255, 0, 255).astype(np.uint8)

            # Save PNG
            img = Image.fromarray(rgb_stretched, mode="RGB")
            output_path = Path(output_path)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            img.save(output_path, format="PNG")

            logger.debug("Scene preview written: %s", output_path)
            return str(output_path)

    except Exception as e:
        logger.warning("Failed to generate scene preview: %s", e)
        return None


# ---------------------------------------------------------------------------
# Monthly preview generation (from Zarr)
# ---------------------------------------------------------------------------

def generate_monthly_preview(
    zarr_path: str | Path,
    time_index: int,
    output_path: str | Path,
    bands_rgb: list[str] | None = None,
    size: tuple[int, int] | None = None,
    stretch: bool = True,
) -> Optional[str]:
    """
    Generate RGB preview PNG from HLS monthly Zarr store.

    Args:
        zarr_path: Path to Zarr store.
        time_index: Time index to extract (0 = first month, 1 = second, etc.).
        output_path: Path to write preview PNG to.
        bands_rgb: Band names for [R, G, B] (default: ['B04', 'B03', 'B02']).
        size: Target size (height, width). If None, use full resolution.
        stretch: Apply histogram stretching (default True).

    Returns:
        Path to written preview PNG, or None on failure.
    """
    if bands_rgb is None:
        bands_rgb = ["B04", "B03", "B02"]

    try:
        import zarr
        from PIL import Image
    except ImportError as e:
        logger.error("Missing required library: %s", e)
        return None

    try:
        store = zarr.open_group(str(zarr_path), mode="r")

        # Get band array names (typically "B04", "B03", "B02", etc.)
        band_arrays = {}
        for band_name in bands_rgb:
            if band_name in store:
                band_arrays[band_name] = store[band_name]
            else:
                logger.warning("Band %s not found in Zarr store", band_name)

        if not band_arrays:
            logger.error("No valid bands found in Zarr store")
            return None

        # Read RGB bands at time_index
        rgb_data = []
        for band_name in bands_rgb:
            if band_name in band_arrays:
                # Zarr shape is typically (time, y, x)
                band_array = band_arrays[band_name]
                if band_array.ndim == 3 and time_index < band_array.shape[0]:
                    band_data = band_array[time_index, :, :]
                elif band_array.ndim == 2:
                    band_data = band_array[:, :]
                else:
                    logger.warning("Unexpected band array shape: %s", band_array.shape)
                    continue
                rgb_data.append(band_data.astype(np.float32))

        if len(rgb_data) < 3:
            logger.error("Could not read 3 RGB bands from Zarr")
            return None

        # Stack into (height, width, 3)
        rgb_array = np.stack(rgb_data, axis=2)  # Shape: (height, width, 3)

        # Resize if requested
        if size is not None and size != (rgb_array.shape[0], rgb_array.shape[1]):
            try:
                rgb_pil = Image.fromarray(
                    np.uint8(np.clip(rgb_array / np.nanmax(rgb_array) * 255, 0, 255))
                )
                rgb_pil = rgb_pil.resize(size[::-1], Image.LANCZOS)
                rgb_array = np.array(rgb_pil, dtype=np.float32)
            except Exception as e:
                logger.debug("Could not resize image: %s", e)

        # Apply histogram stretching
        if stretch:
            rgb_stretched = apply_histogram_stretch(rgb_array)
        else:
            max_val = np.nanmax(rgb_array)
            if max_val > 0:
                rgb_stretched = np.clip(rgb_array / max_val * 255, 0, 255).astype(np.uint8)
            else:
                rgb_stretched = np.zeros_like(rgb_array, dtype=np.uint8)

        # Save PNG
        img = Image.fromarray(rgb_stretched, mode="RGB")
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        img.save(output_path, format="PNG")

        logger.debug("Monthly preview written: %s", output_path)
        return str(output_path)

    except Exception as e:
        logger.warning("Failed to generate monthly preview: %s", e)
        return None

"""
Monthly compositing module

Provides pixel-wise compositing functions that reduce a stack of cloud-masked
observations into a single representative value per pixel per month.

Compositing methods:
    median    - Pixel-wise nanmedian (default, robust to outliers)
    mean      - Pixel-wise nanmean
    max_ndvi  - Best-observation composite: per pixel, select the observation
                with the highest NDVI value (requires B04 and B05 in the stack)

All functions accept and return float32 arrays.  Pixels with fewer valid
observations than `min_valid_pixels` are set to NaN in the output.
"""

from __future__ import annotations

from typing import Literal

import numpy as np
from numpy.typing import NDArray

from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

def _apply_min_valid_threshold(
    composite: NDArray[np.float32],
    valid_obs: NDArray[np.int_],
    min_valid_pixels: int,
) -> NDArray[np.float32]:
    """
    Set pixels with fewer than `min_valid_pixels` observations to NaN.

    Args:
        composite: (H, W) float32 composite array.
        valid_obs: (H, W) integer array counting valid observations per pixel.
        min_valid_pixels: Minimum number of valid observations required.

    Returns:
        Modified composite (in-place); same array is returned.
    """
    if min_valid_pixels > 0:
        composite[valid_obs < min_valid_pixels] = np.nan
    return composite


def count_valid_obs(stack: NDArray[np.float32]) -> NDArray[np.uint8]:
    """
    Count non-NaN observations per pixel across an observation stack.

    Args:
        stack: (N, H, W) float32 array where NaN indicates masked pixels.

    Returns:
        (H, W) uint8 array: number of non-NaN observations per pixel.
        Values are clipped to [0, 255].
    """
    counts = np.sum(~np.isnan(stack), axis=0).astype(np.uint8)
    return counts


# ---------------------------------------------------------------------------
# Individual compositing functions
# ---------------------------------------------------------------------------

def median_composite(
    stack: NDArray[np.float32],
    min_valid_pixels: int = 3,
) -> NDArray[np.float32]:
    """
    Compute pixel-wise nanmedian composite.

    Args:
        stack: (N, H, W) float32 array. NaN = masked / invalid pixel.
        min_valid_pixels: Pixels with fewer valid observations → NaN output.

    Returns:
        (H, W) float32 composite array.
    """
    if stack.ndim != 3:
        raise ValueError(f"Expected 3-D stack (N, H, W), got shape {stack.shape}")

    valid_obs = count_valid_obs(stack)
    composite = np.nanmedian(stack, axis=0).astype(np.float32)
    return _apply_min_valid_threshold(composite, valid_obs, min_valid_pixels)


def mean_composite(
    stack: NDArray[np.float32],
    min_valid_pixels: int = 3,
) -> NDArray[np.float32]:
    """
    Compute pixel-wise nanmean composite.

    Args:
        stack: (N, H, W) float32 array. NaN = masked / invalid pixel.
        min_valid_pixels: Pixels with fewer valid observations → NaN output.

    Returns:
        (H, W) float32 composite array.
    """
    if stack.ndim != 3:
        raise ValueError(f"Expected 3-D stack (N, H, W), got shape {stack.shape}")

    valid_obs = count_valid_obs(stack)
    composite = np.nanmean(stack, axis=0).astype(np.float32)
    return _apply_min_valid_threshold(composite, valid_obs, min_valid_pixels)


def max_ndvi_composite(
    stacks: dict[str, NDArray[np.float32]],
    min_valid_pixels: int = 3,
) -> dict[str, NDArray[np.float32]]:
    """
    Best-observation composite: for each pixel, select the observation with
    the highest NDVI value.

    Requires both 'B04' (Red) and 'B05' (NIR) to be present in `stacks`.

    Args:
        stacks: Mapping of band_name → (N, H, W) float32 array.
            Must contain at least 'B04' and 'B05'.
        min_valid_pixels: Pixels with fewer valid observations → NaN output
            in all output bands.

    Returns:
        Dict of band_name → (H, W) float32 composite, one value per pixel
        chosen from the observation with the maximum NDVI.

    Raises:
        KeyError: If 'B04' or 'B05' are not in `stacks`.
    """
    if "B04" not in stacks or "B05" not in stacks:
        raise KeyError(
            "max_ndvi compositing requires both 'B04' (Red) and 'B05' (NIR) in stacks. "
            f"Available bands: {sorted(stacks.keys())}"
        )

    red = stacks["B04"].astype(np.float32)
    nir = stacks["B05"].astype(np.float32)

    if red.ndim != 3:
        raise ValueError(f"Expected 3-D stack, got shape {red.shape}")

    n_obs, h, w = red.shape

    # Compute NDVI for every observation; NaN propagates from masked pixels
    with np.errstate(invalid="ignore", divide="ignore"):
        ndvi_stack = (nir - red) / (nir + red + 1e-10)

    # Per-pixel index of the observation with the maximum NDVI
    # Observations where all bands are NaN get index 0 (handled by threshold)
    ndvi_for_argmax = np.where(np.isnan(ndvi_stack), -np.inf, ndvi_stack)
    best_idx = np.argmax(ndvi_for_argmax, axis=0)   # (H, W)

    # Row and column index arrays for advanced indexing
    rows = np.arange(h)[:, np.newaxis]
    cols = np.arange(w)[np.newaxis, :]

    # Count valid NDVI observations per pixel for the threshold check
    valid_obs = count_valid_obs(ndvi_stack)

    composited: dict[str, NDArray[np.float32]] = {}
    for band_name, band_stack in stacks.items():
        selected = band_stack[best_idx, rows, cols].astype(np.float32)
        # Invalidate pixels where the "best" observation was also NaN
        selected[np.isnan(band_stack[best_idx, rows, cols])] = np.nan
        composited[band_name] = _apply_min_valid_threshold(
            selected, valid_obs, min_valid_pixels
        )

    return composited


# ---------------------------------------------------------------------------
# Dispatcher
# ---------------------------------------------------------------------------

def composite_observation_stack(
    stacks: dict[str, NDArray[np.float32]],
    method: Literal["median", "mean", "max_ndvi"] = "median",
    min_valid_pixels: int = 3,
) -> tuple[dict[str, NDArray[np.float32]], NDArray[np.uint8]]:
    """
    Composite a dictionary of per-band observation stacks into a single
    monthly composite.

    Args:
        stacks: Mapping of band_name → (N, H, W) float32 observation stack.
            NaN values indicate masked / invalid pixels.
        method: Compositing method. One of:
            'median'   - Pixel-wise nanmedian (default)
            'mean'     - Pixel-wise nanmean
            'max_ndvi' - Best-observation composite (requires B04 and B05)
        min_valid_pixels: Minimum valid observations per pixel.
            Pixels below this threshold are NaN in the output.

    Returns:
        Tuple of:
            composited: dict band_name → (H, W) float32 composite
            valid_obs:  (H, W) uint8 count of valid observations per pixel
                        (derived from the first band in `stacks`)

    Raises:
        ValueError: If `method` is not one of the supported values.
    """
    if not stacks:
        raise ValueError("stacks dict is empty")

    # Use the first band stack to compute per-pixel valid observation count
    first_stack = next(iter(stacks.values()))
    valid_obs = count_valid_obs(first_stack)

    if method == "median":
        logger.debug("Compositing with method=median")
        composited = {
            band: median_composite(stack, min_valid_pixels)
            for band, stack in stacks.items()
        }

    elif method == "mean":
        logger.debug("Compositing with method=mean")
        composited = {
            band: mean_composite(stack, min_valid_pixels)
            for band, stack in stacks.items()
        }

    elif method == "max_ndvi":
        logger.debug("Compositing with method=max_ndvi")
        composited = max_ndvi_composite(stacks, min_valid_pixels)

    else:
        raise ValueError(
            f"Invalid compositing method: {method!r}. "
            "Must be 'median', 'mean', or 'max_ndvi'."
        )

    return composited, valid_obs

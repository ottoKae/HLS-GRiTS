"""
HLS Fmask cloud masking module

Provides functions to parse the HLS quality assurance (Fmask) band and generate
per-pixel validity masks used during monthly compositing.

The default configuration uses make_valid_mask_bitfield() for HLS v2.0.
The legacy discrete mode uses these class labels with make_valid_mask():
    0   - Clear land
    1   - Water
    2   - Cloud shadow
    3   - Snow / ice
    4   - Cloud
    5   - Adjacent to cloud / shadow
    255 - Fill (no data)

Discrete mode keeps flags {0, 1} by default. Bitfield mode instead rejects
bits 1, 2 and 3 (cloud, adjacent cloud and shadow) and always rejects fill.
"""

from __future__ import annotations

import numpy as np
from numpy.typing import NDArray

from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Fmask constants
# ---------------------------------------------------------------------------

FMASK_CLEAR: int = 0
FMASK_WATER: int = 1
FMASK_CLOUD_SHADOW: int = 2
FMASK_SNOW_ICE: int = 3
FMASK_CLOUD: int = 4
FMASK_ADJ_CLOUD: int = 5
FMASK_FILL: int = 255

# Default valid pixel flags (clear land + water)
DEFAULT_VALID_FLAGS: tuple[int, ...] = (FMASK_CLEAR, FMASK_WATER)

# Flags that count as "cloudy" for cloud fraction estimation
CLOUD_FLAGS: tuple[int, ...] = (FMASK_CLOUD, FMASK_ADJ_CLOUD)


# ---------------------------------------------------------------------------
# Core masking functions
# ---------------------------------------------------------------------------

def make_valid_mask(
    fmask: NDArray[np.uint8],
    valid_flags: tuple[int, ...] | list[int] = DEFAULT_VALID_FLAGS,
) -> NDArray[np.bool_]:
    """
    Convert a raw Fmask array to a boolean valid-pixel mask.

    Args:
        fmask: 2-D uint8 array of Fmask values, shape (H, W).
        valid_flags: Fmask values that are considered valid observations.
            Defaults to (0, 1) — clear land and water.
            Fill pixels (value 255) are always invalid regardless of this list.

    Returns:
        Boolean array of shape (H, W). True = valid pixel.

    Example:
        >>> fmask = np.array([[0, 1, 4, 255]], dtype=np.uint8)
        >>> make_valid_mask(fmask)
        array([[ True,  True, False, False]])
    """
    valid = np.zeros(fmask.shape, dtype=np.bool_)
    for flag in valid_flags:
        valid |= fmask == flag

    # Fill pixels are always invalid
    valid &= fmask != FMASK_FILL

    return valid


def apply_mask_to_band(
    band: NDArray[np.float32],
    mask: NDArray[np.bool_],
) -> NDArray[np.float32]:
    """
    Apply a valid-pixel mask to a single reflectance band.

    Invalid pixels (mask == False) are set to NaN in-place.

    Args:
        band: 2-D float32 reflectance array, shape (H, W).
        mask: Boolean valid-pixel mask, shape (H, W). True = keep pixel.

    Returns:
        Modified copy of `band` with invalid pixels set to NaN.
        The input array is not modified.

    Note:
        This function always returns a copy to avoid unintended in-place
        modification of the source arrays.
    """
    result = band.copy()
    result[~mask] = np.nan
    return result


def apply_mask_to_bands(
    bands: dict[str, NDArray[np.float32]],
    mask: NDArray[np.bool_],
) -> dict[str, NDArray[np.float32]]:
    """
    Apply a valid-pixel mask to a dictionary of reflectance bands.

    Invalid pixels are set to NaN in all bands. Each array is copied;
    the originals are not modified.

    Args:
        bands: Mapping of band_name → 2-D float32 array, shape (H, W).
        mask: Boolean valid-pixel mask, shape (H, W). True = valid pixel.

    Returns:
        New dictionary with the same keys; invalid pixels set to NaN.
    """
    return {name: apply_mask_to_band(arr, mask) for name, arr in bands.items()}


def estimate_cloud_fraction(fmask: NDArray[np.uint8]) -> float:
    """
    Estimate the fraction of cloudy pixels in an Fmask array.

    Only pixels with flag 4 (cloud) or flag 5 (adjacent to cloud/shadow)
    are counted as cloudy. Fill pixels (255) are excluded from the denominator.

    Args:
        fmask: 2-D uint8 Fmask array, shape (H, W).

    Returns:
        Cloud fraction in the range [0.0, 1.0].
        Returns 1.0 if all pixels are fill (no valid data).

    Example:
        >>> fmask = np.array([[0, 0, 4, 255]], dtype=np.uint8)
        >>> estimate_cloud_fraction(fmask)
        0.3333...   # 1 cloud pixel out of 3 non-fill pixels
    """
    valid_pixels = fmask != FMASK_FILL
    n_valid = int(np.sum(valid_pixels))

    if n_valid == 0:
        return 1.0   # conservative: treat fully-fill scenes as 100% cloudy

    n_cloud = int(np.sum((fmask == FMASK_CLOUD) | (fmask == FMASK_ADJ_CLOUD)))
    return n_cloud / n_valid


def make_valid_mask_bitfield(
    fmask: NDArray[np.uint8],
    reject_bits: list[int] | tuple[int, ...] = (1, 2, 3),
) -> NDArray[np.bool_]:
    """
    Create valid-pixel mask using bitfield interpretation of HLS v2.0 Fmask.

    HLS v2.0 Fmask bit layout:
        Bit 0 = Reserved, unused in HLS v2.0
        Bit 1 = Cloud
        Bit 2 = Adjacent to cloud/shadow
        Bit 3 = Cloud shadow
        Bit 4 = Snow/Ice
        Bit 5 = Water
        Bits 6-7 = Aerosol level (00=climatology, 01=low, 10=moderate, 11=high)

    A pixel is INVALID if ANY of the reject_bits are set.
    Fill value (255) is always invalid.

    Args:
        fmask: 2-D uint8 array of Fmask values, shape (H, W).
        reject_bits: Bit positions that indicate bad quality.
            Default (1, 2, 3) rejects cloud, adjacent, shadow.

    Returns:
        Boolean array of shape (H, W). True = valid pixel.

    Example:
        >>> fmask = np.array([[0, 64, 2, 128, 255]], dtype=np.uint8)
        >>> make_valid_mask_bitfield(fmask, reject_bits=[1, 2, 3])
        array([[ True,  True, False,  True, False]])
    """
    reject_mask = 0
    for bit in reject_bits:
        reject_mask |= (1 << bit)

    valid = (fmask.astype(np.uint8) & reject_mask) == 0
    valid &= (fmask != FMASK_FILL)
    return valid


def make_valid_mask_from_config(
    fmask: NDArray[np.uint8],
    config: dict,
) -> NDArray[np.bool_]:
    """
    Route to the correct masking algorithm based on config fmask_mode.

    Supports two modes:
        - "bitfield" (default): Uses bitwise operations per HLS v2.0 spec.
          Controlled by config["processing"]["fmask_reject_bits"].
        - "discrete": Uses class-value comparison (legacy).
          Controlled by config["processing"]["cloud_mask_flags"].

    Args:
        fmask: 2-D uint8 Fmask array, shape (H, W).
        config: Full application config dict.

    Returns:
        Boolean array of shape (H, W). True = valid pixel.
    """
    processing = config.get("processing", {})
    mode = processing.get("fmask_mode", "bitfield")

    if mode == "bitfield":
        reject_bits = processing.get("fmask_reject_bits", [1, 2, 3])
        return make_valid_mask_bitfield(fmask, reject_bits)
    else:
        flags = processing.get("cloud_mask_flags", [0, 1])
        return make_valid_mask(fmask, tuple(flags))


def count_valid_pixels(fmask: NDArray[np.uint8],
                       valid_flags: tuple[int, ...] | list[int] = DEFAULT_VALID_FLAGS
                       ) -> int:
    """
    Count the number of valid (clear) pixels in an Fmask array.

    Args:
        fmask: 2-D uint8 Fmask array, shape (H, W).
        valid_flags: Fmask values that count as valid.

    Returns:
        Integer count of valid pixels.
    """
    mask = make_valid_mask(fmask, valid_flags)
    return int(np.sum(mask))


def fmask_summary(fmask: NDArray[np.uint8]) -> dict[str, int | float]:
    """
    Return a summary of pixel class counts from a single Fmask array.

    Args:
        fmask: 2-D uint8 Fmask array.

    Returns:
        Dict with keys: clear, water, cloud_shadow, snow_ice, cloud,
                         adj_cloud, fill, total, cloud_fraction
    """
    total = fmask.size
    counts = {
        "clear":        int(np.sum(fmask == FMASK_CLEAR)),
        "water":        int(np.sum(fmask == FMASK_WATER)),
        "cloud_shadow": int(np.sum(fmask == FMASK_CLOUD_SHADOW)),
        "snow_ice":     int(np.sum(fmask == FMASK_SNOW_ICE)),
        "cloud":        int(np.sum(fmask == FMASK_CLOUD)),
        "adj_cloud":    int(np.sum(fmask == FMASK_ADJ_CLOUD)),
        "fill":         int(np.sum(fmask == FMASK_FILL)),
        "total":        total,
    }
    n_valid = total - counts["fill"]
    n_cloud = counts["cloud"] + counts["adj_cloud"]
    counts["cloud_fraction"] = (n_cloud / n_valid) if n_valid > 0 else 1.0
    return counts

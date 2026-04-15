"""
Spectral indices computation module

Provides a registry of standard spectral indices computed from HLS reflectance
bands and a dispatcher to compute any requested subset.

Index formulae (all using logical band names):
    B02 = Blue
    B03 = Green
    B04 = Red
    B05 = NIR (narrow; B8A for S30, B05 for L30)
    B06 = SWIR-1 (B11 for S30, B06 for L30)
    B07 = SWIR-2 (B12 for S30, B07 for L30)

Band aliases are resolved upstream in hls_io.py before compositing, so this
module always receives arrays with the logical band names.

Available indices:
    NDVI  - Normalized Difference Vegetation Index
    EVI   - Enhanced Vegetation Index
    NDWI  - Normalized Difference Water Index (Gao 1996: Green-NIR)
    NDBI  - Normalized Difference Built-up Index
    NBR   - Normalized Burn Ratio

All formulae include a small epsilon (1e-10) in the denominator to prevent
division by zero without affecting the physical meaning of the result.
"""

from __future__ import annotations

from typing import Callable

import numpy as np
from numpy.typing import NDArray

from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)

# Type alias for a single-index formula: dict[band_name, array] -> (H,W) array
_IndexFn = Callable[[dict[str, NDArray[np.float32]]], NDArray[np.float32]]

# ---------------------------------------------------------------------------
# Index registry
# ---------------------------------------------------------------------------
# Each entry: (required_bands, formula_function)
# The formula receives a dict of composited band arrays (H, W) and returns
# a (H, W) float32 index array.

INDEX_REGISTRY: dict[str, tuple[list[str], _IndexFn]] = {
    "NDVI": (
        ["B04", "B05"],
        lambda b: (
            (b["B05"] - b["B04"]) / (b["B05"] + b["B04"] + 1e-10)
        ).astype(np.float32),
    ),
    "EVI": (
        ["B02", "B04", "B05"],
        lambda b: (
            2.5 * (b["B05"] - b["B04"])
            / (b["B05"] + 6.0 * b["B04"] - 7.5 * b["B02"] + 1.0 + 1e-10)
        ).astype(np.float32),
    ),
    "NDWI": (
        ["B03", "B05"],
        lambda b: (
            (b["B03"] - b["B05"]) / (b["B03"] + b["B05"] + 1e-10)
        ).astype(np.float32),
    ),
    "NDBI": (
        ["B05", "B06"],
        lambda b: (
            (b["B06"] - b["B05"]) / (b["B06"] + b["B05"] + 1e-10)
        ).astype(np.float32),
    ),
    "NBR": (
        ["B05", "B07"],
        lambda b: (
            (b["B05"] - b["B07"]) / (b["B05"] + b["B07"] + 1e-10)
        ).astype(np.float32),
    ),
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def compute_index(
    index_name: str,
    bands: dict[str, NDArray[np.float32]],
) -> NDArray[np.float32]:
    """
    Compute a single spectral index from composited band arrays.

    Args:
        index_name: Name of the index (e.g. 'NDVI'). Must be a key in
            INDEX_REGISTRY.
        bands: Mapping of logical band_name → (H, W) float32 reflectance array.
            NaN propagates naturally through the arithmetic.

    Returns:
        (H, W) float32 index array. NaN where any required input band is NaN.

    Raises:
        KeyError: If `index_name` is not in INDEX_REGISTRY.
        KeyError: If a required band is missing from `bands`.
    """
    if index_name not in INDEX_REGISTRY:
        raise KeyError(
            f"Unknown index: {index_name!r}. "
            f"Available: {sorted(INDEX_REGISTRY.keys())}"
        )

    required_bands, formula = INDEX_REGISTRY[index_name]

    missing = [b for b in required_bands if b not in bands]
    if missing:
        raise KeyError(
            f"Cannot compute {index_name}: missing bands {missing}. "
            f"Available bands: {sorted(bands.keys())}"
        )

    with np.errstate(invalid="ignore", divide="ignore"):
        result = formula(bands)

    return result


def compute_all_indices(
    bands: dict[str, NDArray[np.float32]],
    requested: list[str],
) -> dict[str, NDArray[np.float32]]:
    """
    Compute a set of spectral indices from composited band arrays.

    Indices whose required bands are absent are silently skipped (a WARNING
    is logged).  Unknown index names are also skipped with a WARNING.

    Args:
        bands: Mapping of logical band_name → (H, W) float32 reflectance array.
        requested: List of index names to compute (e.g. ['NDVI', 'EVI']).

    Returns:
        Dict of index_name → (H, W) float32 array for each successfully
        computed index.  May be smaller than `requested` if some indices
        could not be computed.
    """
    results: dict[str, NDArray[np.float32]] = {}

    for name in requested:
        if name not in INDEX_REGISTRY:
            logger.warning("Unknown spectral index %r — skipping", name)
            continue

        required_bands, _ = INDEX_REGISTRY[name]
        missing = [b for b in required_bands if b not in bands]
        if missing:
            logger.warning(
                "Cannot compute %s: missing bands %s — skipping",
                name, missing,
            )
            continue

        try:
            results[name] = compute_index(name, bands)
            logger.debug("Computed %s", name)
        except Exception as e:
            logger.warning("Failed to compute %s: %s — skipping", name, e)

    return results


def list_available_indices() -> list[str]:
    """Return a sorted list of all registered index names."""
    return sorted(INDEX_REGISTRY.keys())


def required_bands_for_indices(index_names: list[str]) -> set[str]:
    """
    Return the union of all band names required to compute the given indices.

    Args:
        index_names: List of index names (e.g. ['NDVI', 'EVI', 'NBR']).

    Returns:
        Set of logical band names (e.g. {'B02', 'B04', 'B05', 'B07'}).
        Unknown index names are silently ignored.
    """
    needed: set[str] = set()
    for name in index_names:
        if name in INDEX_REGISTRY:
            needed.update(INDEX_REGISTRY[name][0])
    return needed

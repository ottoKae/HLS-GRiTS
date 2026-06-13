"""
HLS granule search module

Provides CMR/STAC search for NASA HLS (Harmonized Landsat Sentinel-2) granules
using the earthaccess library.

Supported products:
    HLSL30  - Harmonized Landsat 8/9 Surface Reflectance (30 m, from 2013-04)
    HLSS30  - Harmonized Sentinel-2 Surface Reflectance (30 m, from 2015-11)

Granule ID format:
    HLS.L30.T17MPU.2024001T153211.v2.0
         ^^^  ^^^^^^ ^^^^^^^^^^^^ ^^^^
         |    tile   date+time    version
         product (L30 or S30)
"""

from __future__ import annotations

import re
import warnings
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Literal

from hlsgrits.logger_config import get_logger
from hlsgrits.mgrs_tile_data import tile_bbox_wgs84

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

HLS_PRODUCTS = ("HLSL30", "HLSS30")

# CMR/earthaccess short names → collection concept IDs are resolved at runtime
_CMR_SHORT_NAMES: dict[str, str] = {
    "HLSL30": "HLSL30",
    "HLSS30": "HLSS30",
}

# Band names present in each product asset listing
# Key: logical config band → actual filename suffix
HLS_BAND_ALIAS: dict[str, dict[str, str]] = {
    "HLSS30": {
        "B05": "B8A",   # NIR narrow (S2 band 8A)
        "B06": "B11",   # SWIR-1 (S2 band 11)
        "B07": "B12",   # SWIR-2 (S2 band 12)
    },
    "HLSL30": {},       # Landsat uses the same band names (B05, B06, B07)
}

# All bands present in HLS asset URLs (excluding angles, QA is "Fmask")
_ALL_ASSET_BANDS = {
    "HLSL30": {"B02", "B03", "B04", "B05", "B06", "B07",
               "B09", "B10", "B11", "Fmask"},
    "HLSS30": {"B01", "B02", "B03", "B04", "B05", "B06", "B07",
               "B08", "B8A", "B09", "B10", "B11", "B12", "Fmask"},
}


# ---------------------------------------------------------------------------
# Data class
# ---------------------------------------------------------------------------

@dataclass(order=True)
class HLSGranule:
    """
    Represents a single HLS granule (one observation of one MGRS tile).

    Attributes:
        granule_id:  Full granule identifier string
        product:     'HLSL30' or 'HLSS30'
        tile_id:     5-char MGRS tile ID (e.g. '50SKE')
        date:        Acquisition date (UTC)
        cloud_cover: Scene-level cloud cover fraction (0–100)
        assets:      Mapping of band/suffix → HTTPS URL
                     Keys follow the *actual file* naming convention, e.g.
                     'B8A', 'B11', 'B12' for S30 NIR/SWIR bands.
    """
    date: date = field(compare=True)
    granule_id: str = field(compare=False)
    product: Literal["HLSL30", "HLSS30"] = field(compare=False)
    tile_id: str = field(compare=False)
    cloud_cover: float = field(compare=False)
    assets: dict[str, str] = field(default_factory=dict, compare=False)

    def get_band_url(self, logical_band: str) -> str | None:
        """
        Return download URL for a logical band name (config-side naming).

        Handles the S30 band alias automatically (e.g. logical 'B05' → 'B8A'
        in the actual URL for HLSS30 granules).

        Args:
            logical_band: Band name as used in the config (e.g. 'B05', 'Fmask')

        Returns:
            URL string, or None if band is not present in this granule's assets
        """
        alias = HLS_BAND_ALIAS.get(self.product, {})
        actual_band = alias.get(logical_band, logical_band)
        return self.assets.get(actual_band)

    def __repr__(self) -> str:
        return (
            f"HLSGranule(product={self.product!r}, tile={self.tile_id!r}, "
            f"date={self.date}, cloud={self.cloud_cover:.1f}%, "
            f"bands={sorted(self.assets.keys())})"
        )


# ---------------------------------------------------------------------------
# Authentication (cached per-process)
# ---------------------------------------------------------------------------

_AUTH_DONE = False


def _ensure_earthaccess_auth(config: dict | None = None) -> None:
    """
    Authenticate with NASA Earthdata (once per process).

    Applies network configuration (SSL, proxy) before attempting login.

    Args:
        config: Optional config dict for network settings (proxy, SSL certs).
    """
    global _AUTH_DONE
    if _AUTH_DONE:
        return

    try:
        import earthaccess
    except ImportError as e:
        raise ImportError(
            "earthaccess is required for HLS search. "
            "Install with: pip install earthaccess"
        ) from e

    import os
    from hlsgrits.network_config import configure_network, patch_earthaccess_session

    # Apply network settings before any HTTPS call
    if config:
        configure_network(config)

    logger.info("Authenticating with NASA Earthdata...")

    # Prefer environment variables when present (avoids netrc file requirement
    # in containerised / CI environments).  Fall back to netrc, then interactive.
    if os.environ.get("EARTHDATA_USERNAME") and os.environ.get("EARTHDATA_PASSWORD"):
        strategy = "environment"
    else:
        strategy = "netrc"

    try:
        auth = earthaccess.login(strategy=strategy)
    except Exception as e:
        raise RuntimeError(
            f"NASA Earthdata authentication failed (strategy={strategy!r}): {e}\n"
            "Set EARTHDATA_USERNAME / EARTHDATA_PASSWORD env vars, or configure ~/.netrc.\n"
            "If behind a proxy/firewall, add network: section to config YAML."
        ) from e

    # Validate that the auth object reports success; earthaccess.login() can
    # return without raising even when credentials are wrong (token is None).
    if not auth or not auth.authenticated:
        raise RuntimeError(
            "NASA Earthdata authentication failed: credentials rejected.\n"
            "Check EARTHDATA_USERNAME / EARTHDATA_PASSWORD or ~/.netrc content."
        )

    # Patch earthaccess internals with our SSL/proxy settings
    patch_earthaccess_session()

    _AUTH_DONE = True
    logger.info("Earthdata authentication successful (strategy=%s)", strategy)


# ---------------------------------------------------------------------------
# Asset parsing
# ---------------------------------------------------------------------------

def _parse_granule_id(granule_id: str) -> tuple[str, str, date] | None:
    """
    Parse product, tile_id, and date from an HLS granule ID.

    Granule ID format:
        HLS.L30.T17MPU.2024001T153211.v2.0
        HLS.S30.T50SKE.2024156T023459.v2.0

    Returns:
        (product, tile_id, acquisition_date) or None if parsing fails
    """
    pattern = r"HLS\.(L30|S30)\.T([0-9]{2}[A-Z]{3})\.(\d{7})T\d{6}\.\w+"
    m = re.match(pattern, granule_id)
    if not m:
        return None

    product_suffix = m.group(1)   # "L30" or "S30"
    tile_id = m.group(2)          # e.g. "50SKE"
    doy_str = m.group(3)          # e.g. "2024156" (year + day-of-year)

    product = f"HLS{product_suffix}"  # "HLSL30" or "HLSS30"

    year = int(doy_str[:4])
    doy = int(doy_str[4:])
    try:
        acq_date = date(year, 1, 1) + __import__("datetime").timedelta(days=doy - 1)
    except Exception:
        return None

    return product, tile_id, acq_date


def parse_granule_assets(
    earthaccess_result,
    download_method: str = "https",
) -> dict[str, str]:
    """
    Extract band → URL mapping from an earthaccess search result item.

    The band name is inferred from the filename suffix, e.g.:
        '...HLS.L30.T17MPU.2024001T153211.v2.0.B04.tif' → 'B04'
        '...HLS.S30.T50SKE.2024156T023459.v2.0.Fmask.tif' → 'Fmask'

    Args:
        earthaccess_result: A single item from earthaccess.search_data()
        download_method: URL preference strategy.
            "https" (default) — HTTPS URLs, works from anywhere.
            "s3" — S3 direct access URIs, requires AWS us-west-2.

    Returns:
        dict mapping band suffix → URL (HTTPS or S3 depending on method)
    """
    assets: dict[str, str] = {}

    try:
        if download_method == "s3":
            # S3 direct access (in-cloud only, requires AWS us-west-2)
            links = earthaccess_result.data_links(access="direct") or []
            if not links:
                links = earthaccess_result.data_links() or []
        else:
            # Default: HTTPS (works from anywhere, including local machines)
            links = earthaccess_result.data_links() or []
            if not links:
                links = earthaccess_result.data_links(access="direct") or []
    except Exception:
        links = []

    for url in links:
        # Extract the part after the last dot before ".tif"
        # Examples: "...v2.0.B04.tif", "...v2.0.Fmask.tif", "...v2.0.B8A.tif"
        m = re.search(r'\.(B\w+|Fmask|SAA|SZA|VAA|VZA)\.tif$', url, re.IGNORECASE)
        if m:
            band_name = m.group(1)
            assets[band_name] = url

    return assets


def _result_to_granule(
    result,
    expected_tile_id: str,
    download_method: str = "https",
) -> HLSGranule | None:
    """
    Convert a single earthaccess search result to an HLSGranule.

    Returns None if the result does not match the expected tile ID or
    cannot be parsed.
    """
    # Granule UR / native_id
    try:
        granule_id = result["umm"]["GranuleUR"]
    except Exception:
        try:
            granule_id = result.get("umm", {}).get("GranuleUR", "")
        except Exception:
            granule_id = ""

    if not granule_id:
        return None

    parsed = _parse_granule_id(granule_id)
    if parsed is None:
        logger.debug("Cannot parse granule ID: %s", granule_id)
        return None

    product, tile_id, acq_date = parsed

    # Filter to the requested tile
    if tile_id != expected_tile_id:
        logger.debug(
            "Granule %s tile mismatch: expected=%s actual=%s — skipping",
            granule_id, expected_tile_id, tile_id,
        )
        return None

    # Cloud cover — parse from structured AdditionalAttributes list
    cloud_cover = 0.0
    try:
        attrs = result["umm"].get("AdditionalAttributes", [])
        for attr in attrs:
            if attr.get("Name") == "CLOUD_COVERAGE":
                vals = attr.get("Values", [])
                if vals:
                    cloud_cover = float(vals[0])
                break
    except Exception:
        pass

    assets = parse_granule_assets(result, download_method=download_method)

    if not assets:
        logger.debug("No downloadable assets found for granule: %s", granule_id)
        return None

    return HLSGranule(
        granule_id=granule_id,
        product=product,
        tile_id=tile_id,
        date=acq_date,
        cloud_cover=cloud_cover,
        assets=assets,
    )


# ---------------------------------------------------------------------------
# Public search API
# ---------------------------------------------------------------------------

def search_hls_granules(
    tile_id: str,
    start_date: str,
    end_date: str,
    products: list[str] | None = None,
    cloud_cover_max: float = 80.0,
    config: dict | None = None,
) -> list[HLSGranule]:
    """
    Search NASA CMR for HLS granules covering a specific MGRS tile.

    Args:
        tile_id: Five-character MGRS tile ID (e.g. '50SKE')
        start_date: Start date string in 'YYYY-MM-DD' format
        end_date: End date string in 'YYYY-MM-DD' format
        products: List of product short names to search.
            Defaults to ['HLSL30', 'HLSS30'] (both Landsat and Sentinel-2).
        cloud_cover_max: Maximum scene-level cloud cover (0–100).
            Granules above this threshold are excluded.
        config: Optional config dict for network settings (proxy, SSL certs).

    Returns:
        List of HLSGranule objects, sorted by acquisition date (ascending).
        Returns an empty list if no granules are found or authentication fails.
    """
    import earthaccess

    if products is None:
        products = list(HLS_PRODUCTS)

    _ensure_earthaccess_auth(config=config)

    # Tile bounding box for spatial filter
    try:
        bbox = tile_bbox_wgs84(tile_id)   # (min_lon, min_lat, max_lon, max_lat)
    except Exception as e:
        logger.error("Cannot get bbox for tile %s: %s", tile_id, e)
        return []

    logger.info(
        "Searching HLS granules: tile=%s, %s to %s, products=%s, cloud<=%s%%",
        tile_id, start_date, end_date, products, cloud_cover_max,
    )

    granules: list[HLSGranule] = []

    # Determine download method from config (default: HTTPS, works from anywhere)
    download_method = "https"
    if config:
        download_method = config.get("network", {}).get("download_method", "https")

    for product in products:
        if product not in HLS_PRODUCTS:
            logger.warning("Unknown product %s, skipping", product)
            continue

        try:
            with warnings.catch_warnings():
                warnings.filterwarnings(
                    "ignore",
                    category=FutureWarning,
                    module="earthaccess",
                )
                results = earthaccess.search_data(
                    short_name=product,
                    temporal=(start_date, end_date),
                    bounding_box=bbox,
                    cloud_cover=(0, int(cloud_cover_max)),
                    count=-1,    # return all matching granules
                )
        except Exception as e:
            logger.error("earthaccess search failed for %s: %s", product, e)
            continue

        logger.info(
            "  %s: %d raw results for bbox %s",
            product, len(results), bbox,
        )

        n_raw = len(results)
        granules_before = len(granules)
        for result in results:
            granule = _result_to_granule(result, tile_id, download_method=download_method)
            if granule is not None:
                granules.append(granule)

        n_accepted = len(granules) - granules_before
        n_dropped = n_raw - n_accepted
        if n_dropped > 0:
            logger.info(
                "%s: %d raw results, %d accepted, %d dropped (tile mismatch or no assets) for %s",
                product, n_raw, n_accepted, n_dropped, tile_id,
            )

    # Sort by date
    granules.sort()

    logger.info(
        "Found %d granules for tile %s (%s to %s)",
        len(granules), tile_id, start_date, end_date,
    )

    return granules


def filter_granules_by_month(
    granules: list[HLSGranule],
    year: int,
    month: int,
) -> list[HLSGranule]:
    """
    Filter a list of granules to a specific calendar month.

    Args:
        granules: List of HLSGranule objects
        year: Calendar year (e.g. 2024)
        month: Calendar month (1–12)

    Returns:
        Subset of granules whose acquisition date falls within the given month.
    """
    return [g for g in granules if g.date.year == year and g.date.month == month]


def deduplicate_granules(granules: list[HLSGranule]) -> list[HLSGranule]:
    """
    Remove duplicate granules (same granule_id).

    Keeps the first occurrence when duplicates exist.

    Args:
        granules: List of HLSGranule objects

    Returns:
        Deduplicated list preserving original order.
    """
    seen: set[str] = set()
    unique: list[HLSGranule] = []
    for g in granules:
        if g.granule_id not in seen:
            seen.add(g.granule_id)
            unique.append(g)
    return unique

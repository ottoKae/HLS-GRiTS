"""
Core workflow orchestration module

Integrates all HLS-GRiTS-core modules to implement the complete pipeline:
    Config → MGRS tiles → Time ranges → Monthly compositing → Zarr/COG output

Tile-level parallelism uses ProcessPoolExecutor (one process per MGRS tile),
matching the S1-GRiTS-core architecture for operator consistency.
"""

from __future__ import annotations

import copy
import gc
import sys
import logging
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any
from warnings import warn

import yaml
import pandas as pd

from hlsgrits.logger_config import get_logger, setup_logging
from hlsgrits.time_utils import parse_time_range_config, iter_months_in_range
from hlsgrits.zarr_time_fix import fix_zarr_order

logger = get_logger(__name__)

try:
    import psutil
    PSUTIL_AVAILABLE = True
except ImportError:
    PSUTIL_AVAILABLE = False


# ---------------------------------------------------------------------------
# 8-Band Logical Name Mapping
# ---------------------------------------------------------------------------

# 8-band logical name mapping (physical-meaning naming convention)
# Maps logical band names to native band names for each HLS product
BANDS_8_ALIAS = {
    "HLSL30": {
        "Coastal": "B01",
        "Blue": "B02",
        "Green": "B03",
        "Red": "B04",
        "NIR": "B05",
        "SWIR1": "B06",
        "SWIR2": "B07",
        "Cirrus": "B09",
    },
    "HLSS30": {
        "Coastal": "B01",
        "Blue": "B02",
        "Green": "B03",
        "Red": "B04",
        "NIR": "B8A",
        "SWIR1": "B11",
        "SWIR2": "B12",
        "Cirrus": "B10",
    },
}

# All valid logical band names for this workflow
VALID_8BANDS = ["Coastal", "Blue", "Green", "Red", "NIR", "SWIR1", "SWIR2", "Cirrus"]


# ---------------------------------------------------------------------------
# Configuration loading
# ---------------------------------------------------------------------------

def load_config(config_path: str | Path) -> dict[str, Any]:
    """
    Load and return a YAML configuration file.

    Args:
        config_path: Path to the YAML configuration file.

    Returns:
        Configuration dictionary.

    Raises:
        FileNotFoundError: If the config file does not exist.
    """
    config_path = Path(config_path)
    if not config_path.exists():
        raise FileNotFoundError(f"Config file does not exist: {config_path}")

    with open(config_path, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    logger.info("Config loaded: %s", config_path)
    return config


def _validate_scenes_config(config: dict) -> None:
    """
    Validate scenes configuration and warn about common mistakes.

    Checks for configuration issues that may lead to unexpected behavior,
    particularly around Zarr generation settings.

    Args:
        config: Full configuration dictionary.
    """
    scenes_cfg = config.get("scenes", {})
    output_cfg = config.get("output", {})

    # Check if user expects Zarr but didn't enable scene Zarr
    global_zarr_enabled = output_cfg.get("formats", {}).get("zarr", False)
    scene_zarr_enabled = scenes_cfg.get("zarr_scenes", {}).get("enabled", True)  # Default: True

    if global_zarr_enabled and not scene_zarr_enabled:
        logger.info(
            "Scene-level Zarr is disabled. Monthly composite Zarr will still be generated."
        )

    # Check output format consistency
    output_format = scenes_cfg.get("output_format", "cog")
    if output_format not in ["cog", "zarr", "both"]:
        logger.warning(
            "Unknown scenes.output_format: %s. Expected 'cog', 'zarr', or 'both'.",
            output_format
        )


def _validate_8bands_config(config: dict) -> None:
    """
    Validate that spectral_bands only contains valid 8-band logical names.

    The 8-band workflow uses physical-meaning naming (Coastal, Blue, Green, Red,
    NIR, SWIR1, SWIR2, Cirrus) instead of native band numbers. This function
    ensures the configuration only references valid logical band names.

    Args:
        config: Full configuration dictionary.

    Raises:
        ValueError: If spectral_bands contains invalid logical band names.
    """
    processing_cfg = config.get("processing", {})
    spectral_bands = processing_cfg.get("spectral_bands", VALID_8BANDS)

    invalid = [b for b in spectral_bands if b not in VALID_8BANDS]
    if invalid:
        raise ValueError(
            f"Invalid band names for 8bands workflow: {invalid}. "
            f"Valid options: {VALID_8BANDS}"
        )


# ---------------------------------------------------------------------------
# MGRS tile enumeration
# ---------------------------------------------------------------------------

def enumerate_mgrs_tiles(config: dict) -> list[str]:
    """
    Return the list of MGRS tile IDs to process from the configuration.

    Two modes are supported:
    - manual_mgrs_tiles: explicit list (preferred, no geometry needed)
    - wkt: auto-detect tiles that intersect the WKT polygon

    Args:
        config: Full configuration dictionary.

    Returns:
        Sorted list of MGRS tile ID strings.

    Raises:
        ValueError: If no tiles can be found from the given ROI.
    """
    roi_config = config.get("roi", {})

    manual_tiles = roi_config.get("manual_mgrs_tiles")
    if manual_tiles:
        logger.info("Using manually specified MGRS tiles: %s", manual_tiles)
        # Validate each tile ID before proceeding
        from hlsgrits.mgrs_tile_data import tile_bbox_wgs84
        for tile_id in manual_tiles:
            try:
                tile_bbox_wgs84(tile_id)
            except Exception as e:
                raise ValueError(
                    f"Invalid MGRS tile '{tile_id}': {e}\n"
                    "MGRS tile IDs must be 5 characters: "
                    "2-digit zone (01-60) + band letter (C-X) + "
                    "2 grid square letters (e.g., '50SKE', '17MPU')."
                ) from e
        return list(manual_tiles)

    wkt_str = roi_config.get("wkt")
    if not wkt_str:
        raise ValueError(
            "Config must specify either 'roi.manual_mgrs_tiles' or 'roi.wkt'."
        )

    from hlsgrits.mgrs_tile_data import get_tiles_for_wkt

    tiles = get_tiles_for_wkt(wkt_str)
    if not tiles:
        raise ValueError(f"No MGRS tiles intersect the given WKT: {wkt_str[:80]}...")

    logger.info("Auto-detected %d MGRS tiles from WKT", len(tiles))
    return tiles


# ---------------------------------------------------------------------------
# Single-tile processing
# ---------------------------------------------------------------------------

def process_single_mgrs_tile(
    tile_id: str,
    time_ranges: list[tuple[str, str]],
    config: dict,
) -> dict[str, Any]:
    """
    Process all requested months for a single MGRS tile.

    For each (start, end) in `time_ranges`:
        1. Enumerate individual months
        2. Search HLS granules for the month
        3. Build monthly COG + Zarr via hls_io

    Args:
        tile_id: MGRS tile ID (e.g. '50SKE').
        time_ranges: List of (start_date, end_date) strings.
        config: Full configuration dictionary.

    Returns:
        Result dict with keys:
            status: 'success' | 'failed'
            tile_id: str
            months_ok: list[str]
            months_skip: list[str]
            months_fail: list[str]
            zarr_path: str | None
            error: str | None
    """
    from hlsgrits.hls_search import search_hls_granules, filter_granules_by_month
    from hlsgrits.hls_io import (
        build_hls_monthly_cog_and_zarr_tile,
        open_or_create_zarr_store,
        SpatialMeta,
    )
    from hlsgrits.mgrs_tile_data import tile_utm_epsg, tile_affine_transform
    from hlsgrits.s1_grid_builder import build_s1_aligned_grid
    from hlsgrits.zarr_time_fix import fix_zarr_order

    processing = config.get("processing", {})
    output_cfg = config.get("output", {})
    roi_cfg = config.get("roi", {})

    products = processing.get("products", ["HLSL30", "HLSS30"])
    cloud_cover_max = float(roi_cfg.get("search_cloud_cover_max", 80.0))
    base_dir = Path(output_cfg.get("base_dir", "./output"))
    do_zarr = output_cfg.get("formats", {}).get("zarr", True)

    logger.info("=" * 60)
    logger.info("Processing tile: %s", tile_id)
    logger.info("=" * 60)

    months_ok: list[str] = []
    months_skip: list[str] = []
    months_fail: list[str] = []
    zarr_store = None
    zarr_path = base_dir / tile_id / "zarr" / "HLS_monthly.zarr"

    try:
        # Get S1-aligned grid parameters
        s1_transform, s1_width, s1_height, _, _, s1_crs = build_s1_aligned_grid(
            tile_id, target_res=30.0, align_pixels=True
        )

        # Extract EPSG code from CRS string (e.g., "EPSG:32646" -> 32646)
        s1_epsg = int(s1_crs.split(":")[-1])

        # Spatial metadata (needed once to open/create the Zarr store)
        spatial_meta = SpatialMeta(
            crs_epsg=s1_epsg,
            transform=s1_transform,
            width=s1_width,
            height=s1_height,
        )

        if do_zarr:
            zarr_store = open_or_create_zarr_store(
                zarr_path, tile_id, spatial_meta, config
            )

        # Iterate months across all requested time ranges
        for start_str, end_str in time_ranges:
            month_list = iter_months_in_range(start_str, end_str)

            if not month_list:
                logger.warning(
                    "Tile %s: empty month list for range %s – %s, skipping",
                    tile_id, start_str, end_str,
                )
                continue

            logger.info(
                "Tile %s: processing %d months (%s to %s)",
                tile_id, len(month_list), month_list[0], month_list[-1],
            )

            # Search granules for the full range (one CMR query per range)
            granules = search_hls_granules(
                tile_id=tile_id,
                start_date=start_str,
                end_date=end_str,
                products=products,
                cloud_cover_max=cloud_cover_max,
            )

            logger.info(
                "  %d granules found for %s (%s – %s)",
                len(granules), tile_id, start_str, end_str,
            )

            for year_month in month_list:
                year, month_num = int(year_month[:4]), int(year_month[5:7])
                month_granules = filter_granules_by_month(granules, year, month_num)

                if not month_granules:
                    logger.info(
                        "  No granules for %s %s — skipping", tile_id, year_month
                    )
                    months_skip.append(year_month)
                    continue

                try:
                    result = build_hls_monthly_cog_and_zarr_tile(
                        tile_id=tile_id,
                        year_month=year_month,
                        granules=month_granules,
                        config=config,
                        zarr_store=zarr_store,
                    )

                    if result.status in ("ok", "partial"):
                        months_ok.append(year_month)
                    elif result.status == "skip":
                        months_skip.append(year_month)
                    else:
                        months_fail.append(year_month)
                        logger.warning(
                            "  Month %s failed for tile %s: %s",
                            year_month, tile_id, result.error,
                        )
                except Exception as e:
                    months_fail.append(year_month)
                    logger.error(
                        "  Exception processing %s %s: %s",
                        tile_id, year_month, e, exc_info=True,
                    )

        # Optional Zarr time-ordering fix
        zarr_fix_cfg = config.get("processing", {}).get("zarr_time_fix", {})
        if zarr_fix_cfg.get("enabled", False) and zarr_path.exists():
            logger.info("Checking Zarr time ordering for tile %s...", tile_id)
            backup_dir_str = zarr_fix_cfg.get("backup_dir")
            backup_dir = Path(backup_dir_str) if backup_dir_str else None
            fix_zarr_order(
                zarr_path=zarr_path,
                dry_run=False,
                skip_backup=not zarr_fix_cfg.get("create_backup", True),
                backup_dir=backup_dir,
            )

        logger.info(
            "Tile %s complete: ok=%d  skip=%d  fail=%d",
            tile_id, len(months_ok), len(months_skip), len(months_fail),
        )

        return {
            "tile_id": tile_id,
            "status": "success",
            "months_ok": months_ok,
            "months_skip": months_skip,
            "months_fail": months_fail,
            "zarr_path": str(zarr_path) if zarr_path.exists() else None,
            "error": None,
        }

    except Exception as e:
        logger.error("Tile %s failed: %s", tile_id, e, exc_info=True)
        return {
            "tile_id": tile_id,
            "status": "failed",
            "months_ok": months_ok,
            "months_skip": months_skip,
            "months_fail": months_fail,
            "zarr_path": None,
            "error": str(e),
        }


def _process_tile_worker(
    tile_id: str,
    time_ranges: list[tuple[str, str]],
    config: dict,
    memory_budget_gb: float,
) -> dict[str, Any]:
    """
    Subprocess wrapper that injects per-worker memory budget into the config
    before calling process_single_mgrs_tile.
    """
    config_copy = copy.deepcopy(config)
    if "memory" not in config_copy:
        config_copy["memory"] = {}
    config_copy["memory"]["max_memory_gb"] = memory_budget_gb
    config_copy["memory"]["batch_strategy"] = "auto"
    return process_single_mgrs_tile(tile_id, time_ranges, config_copy)


# ---------------------------------------------------------------------------
# Top-level entry point
# ---------------------------------------------------------------------------

def run_multi_mgrs_monthly_workflow(config_path: str | Path) -> dict[str, Any]:
    """
    Main workflow: Config → MGRS tiles → Monthly composites → Zarr/COG output.

    Args:
        config_path: Path to the YAML configuration file.

    Returns:
        Dict mapping tile_id → result dict (see process_single_mgrs_tile).
    """
    try:
        from rich.progress import Progress, BarColumn, TextColumn, TimeElapsedColumn
        from rich.console import Console
        HAS_RICH = True
        console = Console(legacy_windows=True)
    except ImportError:
        HAS_RICH = False
        console = None

    # 1. Load config
    config = load_config(config_path)

    # 2. Setup logging (done here only; cli.py must NOT call setup_logging before
    #    this function so the log file path shown to the user is always consistent)
    log_file, _ = setup_logging(config)
    logger.info("Log file: %s", log_file)

    # 3. Enumerate tiles
    tile_ids = enumerate_mgrs_tiles(config)
    logger.info("MGRS tiles to process: %s", tile_ids)

    # 4. Parse time ranges
    time_ranges = parse_time_range_config(config)
    logger.info("Time ranges: %s", time_ranges)

    # 5. Parallel config
    parallel_cfg = config.get("parallel", {})
    parallel_enabled = parallel_cfg.get("enabled", False)
    max_workers = int(parallel_cfg.get("max_workers", 4))

    results: dict[str, Any] = {}

    # 6. Disk space pre-check
    try:
        import shutil as _shutil
        output_root = Path(config["output"]["base_dir"])
        check_path = output_root
        while check_path != check_path.parent and not check_path.exists():
            check_path = check_path.parent
        _, _, free_bytes = _shutil.disk_usage(str(check_path))
        free_gb = free_bytes / (1024 ** 3)
        warn_threshold = float(config.get("output", {}).get("disk_warn_gb", 50.0))
        if free_gb < warn_threshold:
            logger.warning(
                "Low disk space: %.1f GB free on output volume (threshold=%.0f GB)",
                free_gb, warn_threshold,
            )
        else:
            logger.info("Disk space: %.1f GB free on output volume", free_gb)
    except Exception as _e:
        logger.debug("Disk space check skipped: %s", _e)

    # 7. Process tiles
    if parallel_enabled and len(tile_ids) > 1:
        if PSUTIL_AVAILABLE:
            avail_gb = psutil.virtual_memory().available / (1024 ** 3)
        else:
            avail_gb = 16.0
        mem_per_worker = avail_gb / max(max_workers, 1) / 1.2

        logger.info("Parallel mode: %d workers, %.1f GB/worker", max_workers, mem_per_worker)

        with ProcessPoolExecutor(max_workers=max_workers) as executor:
            future_to_tile = {
                executor.submit(
                    _process_tile_worker, tile, time_ranges, config, mem_per_worker
                ): tile
                for tile in tile_ids
            }

            if HAS_RICH:
                with Progress(
                    TextColumn("[progress.description]{task.description}"),
                    BarColumn(),
                    "[progress.percentage]{task.percentage:>3.0f}%",
                    TimeElapsedColumn(),
                    console=console,
                ) as progress:
                    task_id = progress.add_task(
                        f"Processing {len(tile_ids)} MGRS tiles",
                        total=len(future_to_tile),
                    )
                    for future in as_completed(future_to_tile):
                        tile_id = future_to_tile[future]
                        try:
                            results[tile_id] = future.result()
                        except Exception as e:
                            results[tile_id] = {
                                "tile_id": tile_id,
                                "status": "failed",
                                "error": str(e),
                            }
                            logger.error("Worker exception for %s: %s", tile_id, e)
                        progress.update(task_id, advance=1)
            else:
                for future in as_completed(future_to_tile):
                    tile_id = future_to_tile[future]
                    try:
                        results[tile_id] = future.result()
                    except Exception as e:
                        results[tile_id] = {
                            "tile_id": tile_id,
                            "status": "failed",
                            "error": str(e),
                        }

    else:
        # Serial mode
        logger.info("Serial processing mode (%d tile(s))", len(tile_ids))
        for tile_id in tile_ids:
            results[tile_id] = process_single_mgrs_tile(tile_id, time_ranges, config)
            gc.collect()

    # 8. Merge per-tile catalogs into global catalog
    try:
        from hlsgrits.canonical_catalog import merge_tile_catalogs
        output_root = Path(config["output"]["base_dir"])
        merge_tile_catalogs(output_root)
        logger.info("Global catalog merged: %s/catalog.parquet", output_root)
    except Exception as e:
        logger.warning("Failed to merge catalogs: %s", e)

    # 9. Summary
    n_total = len(results)
    n_success = sum(1 for r in results.values() if r.get("status") == "success")
    n_failed = n_total - n_success
    total_months_ok = sum(
        len(r.get("months_ok", [])) for r in results.values()
    )

    logger.info("=" * 60)
    logger.info("WORKFLOW COMPLETE: %d/%d tiles succeeded", n_success, n_total)
    logger.info("Total months written: %d", total_months_ok)

    if n_failed > 0:
        logger.warning("%d tile(s) failed:", n_failed)
        for tid, r in results.items():
            if r.get("status") != "success":
                logger.warning("  %s: %s", tid, r.get("error", "unknown error"))

    logger.info("=" * 60)

    return results


# ---------------------------------------------------------------------------
# Scene-level workflow (new)
# ---------------------------------------------------------------------------

def run_scenes_download_workflow(config_path: str | Path, progress_callback=None) -> dict[str, Any]:
    """
    Scene-download workflow: Config → MGRS tiles → Individual scene downloads.

    Downloads and stores individual HLS observations per MGRS tile, organized by
    product and acquisition time, with per-scene STAC metadata and catalog index.

    Args:
        config_path: Path to YAML configuration file.
        progress_callback: Optional callable(event_type, tile_id, **kwargs) for progress updates.
                          Event types: "tile_start", "tile_complete", "scene_search", "scenes_download"

    Returns:
        Dict mapping tile_id → result dict with keys:
            - tile_id: str
            - status: "success" | "failed"
            - n_scenes_ok: int
            - n_scenes_fail: int
            - error: str or None
    """
    try:
        from rich.progress import Progress, BarColumn, TextColumn, TimeElapsedColumn
        from rich.console import Console

        HAS_RICH = True
        console = Console(legacy_windows=True)
    except ImportError:
        HAS_RICH = False
        console = None

    from hlsgrits.hls_search import search_hls_granules
    from hlsgrits.scene_downloader import SceneDownloader
    from hlsgrits.time_utils import parse_time_range_config

    # 1. Load config
    config = load_config(config_path)

    # 2. Setup logging
    log_file, _ = setup_logging(config)
    logger.info("Log file: %s", log_file)

    # 2.5. Validate scenes configuration
    _validate_scenes_config(config)

    # 3. Enumerate tiles
    tile_ids = enumerate_mgrs_tiles(config)
    logger.info("MGRS tiles for scene download: %s", tile_ids)

    # Log output base directory
    _base_dir = Path(config.get("output", {}).get("base_dir", "./output"))
    logger.info("Output base directory: %s", _base_dir)

    # Log output base directory
    base_dir_root = Path(config.get("output", {}).get("base_dir", "./output"))
    logger.info("Output base directory: %s", base_dir_root)

    # 4. Parse time ranges
    time_ranges = parse_time_range_config(config)
    logger.info("Time ranges: %s", time_ranges)

    # 5. Parallel config
    parallel_cfg = config.get("parallel", {})
    parallel_enabled = parallel_cfg.get("enabled", False)
    max_workers = int(parallel_cfg.get("max_workers", 4))

    results: dict[str, Any] = {}

    # 6. Process scenes for each tile
    def process_scenes_for_tile(tile_id: str) -> dict[str, Any]:
        """Process all scenes for a single tile."""
        try:
            logger.info("=" * 60)
            logger.info("Processing scenes for tile: %s", tile_id)
            logger.info("=" * 60)

            # Notify CLI: tile processing started
            if progress_callback:
                progress_callback("tile_start", tile_id=tile_id)

            base_dir = Path(config.get("output", {}).get("base_dir", "./output"))
            roi_cfg = config.get("roi", {})
            processing_cfg = config.get("processing", {})
            scenes_cfg = config.get("scenes", {})

            products = processing_cfg.get("products", ["HLSL30", "HLSS30"])
            cloud_cover_max = float(roi_cfg.get("search_cloud_cover_max", 80.0))
            download_mode = scenes_cfg.get("download_mode", "batch")

            downloader = SceneDownloader(config, tile_id, base_dir, band_alias=BANDS_8_ALIAS)

            n_scenes_ok = 0
            n_scenes_fail = 0
            n_granules_found = 0
            scene_details = []

            # Iterate over time ranges
            for start_str, end_str in time_ranges:
                logger.info(
                    "Searching scenes for %s (%s to %s)",
                    tile_id, start_str, end_str,
                )

                # Notify CLI: scene search started
                if progress_callback:
                    progress_callback("scene_search", tile_id=tile_id, start_date=start_str, end_date=end_str)

                granules = search_hls_granules(
                    tile_id=tile_id,
                    start_date=start_str,
                    end_date=end_str,
                    products=products,
                    cloud_cover_max=cloud_cover_max,
                    config=config,
                )

                logger.info(
                    "Found %d granules for %s (%s – %s)",
                    len(granules), tile_id, start_str, end_str,
                )

                n_granules_found += len(granules)

                if not granules:
                    continue

                # Download scenes (COG + Zarr written synchronously by scene_downloader)
                results_list = downloader.download_scenes(granules, skip_existing=True)

                # Notify CLI: scenes downloaded
                if progress_callback:
                    progress_callback("scenes_download", tile_id=tile_id, n_downloaded=len(results_list))

                for result in results_list:
                    if result.status in ("ok", "partial"):
                        n_scenes_ok += 1
                    else:
                        n_scenes_fail += 1
                    scene_details.append({
                        "granule_id": result.granule_id,
                        "status": result.status,
                        "valid_pct": result.valid_pixel_pct,
                        "error": result.error,
                    })

            # Verify scenes Zarr (now written synchronously by scene_downloader)
            zarr_scenes_config = scenes_cfg.get("zarr_scenes", {})
            zarr_enabled = zarr_scenes_config.get("enabled", True)

            if zarr_enabled:
                zarr_path = base_dir / tile_id / "zarr" / "HLS_scenes.zarr"
                if zarr_path.exists():
                    try:
                        import zarr as _zarr
                        store = _zarr.open_group(str(zarr_path), mode="r")
                        n_times = store["time"].shape[0]
                        logger.info(
                            "Scenes Zarr verified: %s (%d time steps)",
                            zarr_path, n_times
                        )
                    except Exception as verify_err:
                        logger.warning("Zarr verification failed: %s", verify_err)
                else:
                    logger.info("No Zarr store created (scenes may have been skipped)")

            logger.info(
                "Tile %s complete: ok=%d fail=%d",
                tile_id, n_scenes_ok, n_scenes_fail,
            )

            tile_scenes_dir = str(base_dir / tile_id / "scenes")
            logger.info("Tile %s scene output directory: %s", tile_id, tile_scenes_dir)

            # Report failure if no scenes downloaded successfully
            if n_scenes_ok == 0 and n_scenes_fail > 0:
                tile_status = "failed"
                tile_error = f"All {n_scenes_fail} scenes failed to download"
            else:
                tile_status = "success"
                tile_error = None

            # Notify CLI: tile processing complete
            if progress_callback:
                progress_callback("tile_complete", tile_id=tile_id, n_ok=n_scenes_ok, n_fail=n_scenes_fail)

            return {
                "tile_id": tile_id,
                "status": tile_status,
                "n_scenes_ok": n_scenes_ok,
                "n_scenes_fail": n_scenes_fail,
                "n_granules_found": n_granules_found,
                "scene_details": scene_details,
                "output_dir": tile_scenes_dir,
                "error": tile_error,
            }

        except Exception as e:
            logger.error("Tile %s failed: %s", tile_id, e, exc_info=True)
            return {
                "tile_id": tile_id,
                "status": "failed",
                "n_scenes_ok": 0,
                "n_scenes_fail": 0,
                "error": str(e),
            }

    # 7. Parallel or serial processing
    if parallel_enabled and len(tile_ids) > 1:
        logger.info("Parallel scene download: %d workers", max_workers)

        with ProcessPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(process_scenes_for_tile, tile_id): tile_id
                for tile_id in tile_ids
            }

            if HAS_RICH:
                with Progress(
                    TextColumn("[progress.description]{task.description}"),
                    BarColumn(),
                    "[progress.percentage]{task.percentage:>3.0f}%",
                    TimeElapsedColumn(),
                    console=console,
                ) as progress:
                    task_id = progress.add_task(
                        f"Downloading scenes for {len(tile_ids)} tiles",
                        total=len(futures),
                    )
                    for future in as_completed(futures):
                        tile_id = futures[future]
                        try:
                            results[tile_id] = future.result()
                        except Exception as e:
                            results[tile_id] = {
                                "tile_id": tile_id,
                                "status": "failed",
                                "error": str(e),
                            }
                            logger.error("Worker exception for %s: %s", tile_id, e)
                        progress.update(task_id, advance=1)
            else:
                for future in as_completed(futures):
                    tile_id = futures[future]
                    try:
                        results[tile_id] = future.result()
                    except Exception as e:
                        results[tile_id] = {
                            "tile_id": tile_id,
                            "status": "failed",
                            "error": str(e),
                        }
    else:
        # Serial mode
        logger.info("Serial scene download (%d tile(s))", len(tile_ids))
        for tile_id in tile_ids:
            results[tile_id] = process_scenes_for_tile(tile_id)
            gc.collect()

    # 8. Summary
    n_total = len(results)
    n_success = sum(1 for r in results.values() if r.get("status") == "success")
    n_failed = n_total - n_success

    logger.info("=" * 60)
    logger.info("Scene Download Summary")
    logger.info("=" * 60)
    logger.info("  Total tiles: %d", n_total)
    logger.info("  Success: %d", n_success)
    logger.info("  Failed: %d", n_failed)

    for tile_id, result in sorted(results.items()):
        if result.get("status") != "success":
            logger.warning(
                "  %s: %s", tile_id, result.get("error", "unknown error")
            )

    logger.info("=" * 60)
    logger.info("Log file: %s", log_file)

    # Add log_file to each result dict for CLI display
    for tile_id in results:
        results[tile_id]["log_file"] = log_file

    return results


# ---------------------------------------------------------------------------
# 8-Band Scene Download Workflow (Logical Naming)
# ---------------------------------------------------------------------------

def run_scenes_download_workflow_8bands(config_path: str | Path) -> dict[str, Any]:
    """
    Scene-download workflow using 8-band logical naming convention.

    Maps logical band names (Coastal, Blue, Green, Red, NIR, SWIR1, SWIR2, Cirrus)
    to product-specific native band names for download, then stores using logical names.

    This workflow ensures consistent naming across L30 (Landsat-8) and S30 (Sentinel-2)
    products, eliminating ambiguity in band references.

    Args:
        config_path: Path to YAML configuration file with 8bands workflow.

    Returns:
        Dict mapping tile_id → result dict with keys:
            - tile_id: str
            - status: "success" | "failed"
            - n_scenes_ok: int
            - n_scenes_fail: int
            - error: str or None
    """
    # Load config
    config = load_config(config_path)

    # Validate 8bands configuration
    _validate_8bands_config(config)

    logger.info("Running 8-Band Scene Download Workflow with logical naming")
    logger.info("Valid band names: %s", VALID_8BANDS)

    # Call the main workflow with validated config
    return run_scenes_download_workflow(config_path)

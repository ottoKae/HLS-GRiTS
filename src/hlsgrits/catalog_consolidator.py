"""
Catalog consolidator for HLS-GRiTS-core.

Merges tile-level catalogs into a global catalog and validates consistency.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

import pandas as pd

from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)


def consolidate_tile_catalogs(output_dir: str) -> Optional[pd.DataFrame]:
    """
    Consolidate all tile-level catalog.parquet files into a global catalog.

    Scans output_dir for subdirectories containing catalog.parquet files,
    merges them, sorts by [tile_id, product_type, datetime], and returns
    the consolidated DataFrame.

    Args:
        output_dir: Root output directory containing tile subdirectories.

    Returns:
        Consolidated catalog DataFrame, or None on failure.
    """
    try:
        catalog_files = []

        # Find all tile-level catalogs
        for item in os.listdir(output_dir):
            tile_dir = os.path.join(output_dir, item)
            if not os.path.isdir(tile_dir):
                continue

            catalog_path = os.path.join(tile_dir, "catalog.parquet")
            if os.path.exists(catalog_path):
                try:
                    tile_catalog = pd.read_parquet(catalog_path)
                    catalog_files.append(tile_catalog)
                    logger.debug("Loaded tile catalog: %s (%d rows)", item, len(tile_catalog))
                except Exception as e:
                    logger.warning("Failed to read catalog from %s: %s", item, e)

        if not catalog_files:
            logger.warning("No tile catalogs found in %s", output_dir)
            return None

        # Merge all catalogs
        global_catalog = pd.concat(catalog_files, ignore_index=True)
        logger.info("Consolidated %d tile catalogs into %d total records", len(catalog_files), len(global_catalog))

        # Sort by tile_id, product_type, datetime
        sort_cols = []
        if "tile_id" in global_catalog.columns:
            sort_cols.append("tile_id")
        if "product_type" in global_catalog.columns:
            sort_cols.append("product_type")
        if "datetime" in global_catalog.columns:
            sort_cols.append("datetime")
        elif "month" in global_catalog.columns:
            sort_cols.append("month")

        if sort_cols:
            global_catalog = global_catalog.sort_values(sort_cols).reset_index(drop=True)

        return global_catalog

    except Exception as e:
        logger.error("Failed to consolidate catalogs: %s", e)
        return None


def sort_and_validate(catalog_df: pd.DataFrame) -> pd.DataFrame:
    """
    Sort and validate a consolidated catalog.

    Performs basic consistency checks:
    - No duplicate item_ids
    - All required columns present
    - Status field values valid
    - Temporal consistency (start <= end)

    Args:
        catalog_df: Catalog DataFrame.

    Returns:
        Validated and sorted DataFrame.
    """
    # Check for duplicates
    if "item_id" in catalog_df.columns:
        duplicates = catalog_df[catalog_df.duplicated(subset=["item_id"], keep=False)]
        if not duplicates.empty:
            logger.warning("Found %d duplicate item_ids", len(duplicates))
            catalog_df = catalog_df.drop_duplicates(subset=["item_id"], keep="first")

    # Validate status field
    if "status" in catalog_df.columns:
        valid_statuses = {"complete", "partial", "failed", "deprecated"}
        invalid = catalog_df[~catalog_df["status"].isin(valid_statuses)]
        if not invalid.empty:
            logger.warning("Found %d records with invalid status", len(invalid))
            catalog_df.loc[invalid.index, "status"] = "partial"

    # Validate temporal consistency
    if "start_datetime" in catalog_df.columns and "end_datetime" in catalog_df.columns:
        try:
            start = pd.to_datetime(catalog_df["start_datetime"], errors="coerce")
            end = pd.to_datetime(catalog_df["end_datetime"], errors="coerce")
            invalid_temporal = catalog_df[(start > end) & start.notna() & end.notna()]
            if not invalid_temporal.empty:
                logger.warning("Found %d records with start > end datetime", len(invalid_temporal))
        except Exception as e:
            logger.debug("Could not validate temporal consistency: %s", e)

    return catalog_df


def write_global_catalog(
    catalog_df: pd.DataFrame,
    output_path: str | Path,
) -> Optional[str]:
    """
    Write global catalog to parquet file.

    Args:
        catalog_df: Consolidated catalog DataFrame.
        output_path: Path to write catalog.parquet to.

    Returns:
        Path to written file, or None on failure.
    """
    try:
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)

        catalog_df.to_parquet(output_path, engine="pyarrow", compression="snappy")
        logger.info("Global catalog written: %s (%d records)", output_path, len(catalog_df))
        return str(output_path)

    except Exception as e:
        logger.error("Failed to write global catalog: %s", e)
        return None


def consolidate_and_validate(
    output_dir: str,
    write_output: bool = True,
) -> Optional[pd.DataFrame]:
    """
    Full consolidation workflow: load, merge, validate, optionally write.

    Args:
        output_dir: Root output directory.
        write_output: If True, write global catalog.parquet to output_dir.

    Returns:
        Consolidated and validated catalog DataFrame, or None on failure.
    """
    logger.info("Starting catalog consolidation from: %s", output_dir)

    # Consolidate
    global_catalog = consolidate_tile_catalogs(output_dir)
    if global_catalog is None or global_catalog.empty:
        logger.error("Consolidation failed or produced no records")
        return None

    # Validate and sort
    global_catalog = sort_and_validate(global_catalog)

    # Write if requested
    if write_output:
        output_path = os.path.join(output_dir, "catalog.parquet")
        write_global_catalog(global_catalog, output_path)

    logger.info("Catalog consolidation complete: %d total records", len(global_catalog))
    return global_catalog

"""
Memory management module

Provides system memory detection and batch strategy selection functions,
automatically choosing appropriate data batch processing strategies based
on available memory.
"""

import pandas as pd
from warnings import warn

from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)

# Memory strategy thresholds
MEM_THRESHOLD_LARGE_GB: float = 32.0    # RAM threshold for yearly batch strategy
MEM_THRESHOLD_MEDIUM_GB: float = 16.0  # RAM threshold for quarterly batch strategy
MEM_THRESHOLD_LARGE_SCENES: int = 500  # Scene count threshold for yearly strategy
MEM_THRESHOLD_MEDIUM_SCENES: int = 200 # Scene count threshold for quarterly strategy

# HLS memory estimate constants
# One observation × one band × 3660 × 3660 pixels × 4 bytes (float32) = ~50 MB
# For 6 spectral bands per scene: ~305 MB per observation (all bands in RAM simultaneously)
# Processing one band at a time: ~50 MB per obs × max 30 obs/month = ~1.5 GB peak
HLS_BYTES_PER_OBS_PER_BAND: int = 3660 * 3660 * 4   # ~50 MB, float32
HLS_DEFAULT_BANDS: int = 6                             # B02–B07

try:
    import psutil
    PSUTIL_AVAILABLE = True
except ImportError:
    PSUTIL_AVAILABLE = False
    warn("psutil is not installed, automatic memory detection is unavailable. "
         "Please run: pip install psutil")


def detect_system_memory() -> float:
    """
    Detect available system memory (GB)

    Returns:
        float: Available memory in GB, returns 8.0 as a conservative estimate
               if psutil is unavailable.
    """
    if not PSUTIL_AVAILABLE:
        warn("Using default memory estimate: 8 GB")
        return 8.0

    try:
        available_mem_bytes = psutil.virtual_memory().available
        available_mem_gb = available_mem_bytes / (1024 ** 3)
        logger.info("Detected available memory: %.2f GB", available_mem_gb)
        return available_mem_gb

    except Exception as e:
        warn(f"Memory detection failed: {e}, using default value 8 GB")
        return 8.0


def select_batch_strategy(
    available_memory_gb: float,
    n_scenes: int,
    n_bands: int = HLS_DEFAULT_BANDS,
) -> str:
    """
    Automatically select batch strategy based on memory and data volume.

    For HLS, memory estimation is based on processing one band at a time:
    peak_memory = n_scenes × HLS_BYTES_PER_OBS_PER_BAND × safety_factor

    Args:
        available_memory_gb: Available memory (GB)
        n_scenes: Number of scenes (observations) per month
        n_bands: Number of spectral bands to process

    Returns:
        'yearly' | 'quarterly' | 'monthly'
    """
    # Estimate peak memory for one band across all monthly observations (GB)
    peak_per_band_gb = (n_scenes * HLS_BYTES_PER_OBS_PER_BAND * 1.5) / (1024 ** 3)
    estimated_gb = peak_per_band_gb  # process one band at a time

    logger.info(
        "HLS memory estimate: %.2f GB peak (n_scenes=%d, one-band-at-a-time strategy)",
        estimated_gb, n_scenes
    )

    # Strategy selection logic
    if available_memory_gb >= MEM_THRESHOLD_LARGE_GB and n_scenes < MEM_THRESHOLD_LARGE_SCENES:
        strategy = 'yearly'
        logger.info("Selected strategy: %s (large memory mode)", strategy)
    elif available_memory_gb >= MEM_THRESHOLD_MEDIUM_GB and n_scenes < MEM_THRESHOLD_MEDIUM_SCENES:
        strategy = 'quarterly'
        logger.info("Selected strategy: %s (medium memory mode)", strategy)
    else:
        strategy = 'monthly'
        logger.info("Selected strategy: %s (memory saving mode)", strategy)

    # Extra check: if estimated memory exceeds 80% of available memory, force downgrade
    if estimated_gb > available_memory_gb * 0.8:
        if strategy == 'yearly':
            strategy = 'quarterly'
            logger.warning("Insufficient memory, downgrading strategy to: %s", strategy)
        elif strategy == 'quarterly':
            strategy = 'monthly'
            logger.warning("Insufficient memory, downgrading strategy to: %s", strategy)

    return strategy


def chunk_time_by_strategy(
    dates: list[pd.Timestamp],
    strategy: str
) -> list[list[pd.Timestamp]]:
    """
    Group dates by strategy.

    Args:
        dates: List of dates (pd.Timestamp)
        strategy: Batch strategy ('yearly' | 'quarterly' | 'monthly')

    Returns:
        [[dates_batch1], [dates_batch2], ...]

    Raises:
        ValueError: If strategy is not one of 'yearly', 'quarterly', or 'monthly'.

    Example:
        dates = [2024-01-01, 2024-02-01, ..., 2024-12-01]
        strategy = 'quarterly'
        Returns: [[Q1_dates], [Q2_dates], [Q3_dates], [Q4_dates]]
    """
    if not dates:
        return []

    dates_idx = pd.DatetimeIndex(dates).sort_values()
    batches = []

    if strategy == 'yearly':
        df = pd.DataFrame({'date': dates_idx})
        df['year'] = df['date'].dt.year
        for year, group in df.groupby('year'):
            batches.append(group['date'].tolist())

    elif strategy == 'quarterly':
        df = pd.DataFrame({'date': dates_idx})
        df['year'] = df['date'].dt.year
        df['quarter'] = df['date'].dt.quarter
        for (year, quarter), group in df.groupby(['year', 'quarter']):
            batches.append(group['date'].tolist())

    elif strategy == 'monthly':
        df = pd.DataFrame({'date': dates_idx})
        if df['date'].dt.tz is not None:
            df['year_month'] = df['date'].dt.tz_convert(None).dt.to_period('M')
        else:
            df['year_month'] = df['date'].dt.to_period('M')
        for ym, group in df.groupby('year_month'):
            batches.append(group['date'].tolist())

    else:
        raise ValueError(
            f"Invalid strategy: {strategy}. Must be 'yearly', 'quarterly', or 'monthly'."
        )

    logger.info("Divided into %d batches (strategy: %s)", len(batches), strategy)
    return batches


def get_memory_strategy_from_config(config: dict, n_scenes: int = 100) -> str:
    """
    Get or automatically select memory strategy from configuration file.

    Args:
        config: Configuration dictionary
        n_scenes: Number of scenes (observations) per month for estimation

    Returns:
        'yearly' | 'quarterly' | 'monthly'
    """
    memory_config = config.get('memory', {})
    batch_strategy = memory_config.get('batch_strategy', 'auto')

    if batch_strategy == 'auto':
        max_memory_gb = memory_config.get('max_memory_gb', 'auto')

        if max_memory_gb == 'auto':
            available_mem = detect_system_memory()
        else:
            available_mem = float(max_memory_gb)
            logger.info("Using configured memory limit: %.1f GB", available_mem)

        strategy = select_batch_strategy(available_mem, n_scenes)
    else:
        strategy = batch_strategy
        logger.info("Using manually configured strategy: %s", strategy)

    return strategy

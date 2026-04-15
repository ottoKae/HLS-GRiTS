"""
Time range parsing utility module

Provides parsing functionality for time range configurations.

Supports two config schemas:

  New schema (preferred):
    time:
      full: 2026             # Mode A: full archive, process to end_year
      # -- OR --
      years: [2025, 2026]    # Mode B: specific years
      months: [1, 2]         # optional month filter for Mode B

  Legacy schema (still accepted):
    time_range:
      mode: 'full'
      full_mode:
        end_year: 2026
      # -- OR --
      mode: 'years'
      years: [2025, 2026]
      months: [1, 2]
"""

import calendar
from datetime import date as _date
import pandas as pd
from warnings import warn

from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)


def _is_future_or_current_month(year: int, month: int) -> bool:
    """Return True if (year, month) is the current incomplete month or any future month."""
    today = _date.today()
    return (year, month) >= (today.year, today.month)


def parse_time_range_config(config: dict, wkt: str = None) -> list[tuple[str, str]]:
    """
    Parse the time range from the configuration dictionary.

    Accepts both the new 'time' key schema and the legacy 'time_range' schema.

    Args:
        config: Full configuration dictionary.
        wkt: Unused for HLS (kept for API compatibility with S1-GRiTS).

    Returns:
        List of (start_date, end_date) tuples (YYYY-MM-DD strings).

    Raises:
        KeyError: If neither 'time' nor 'time_range' section is present, or if
                  required sub-keys are missing.
        ValueError: If mode is invalid or months specification is out of range.

    New schema examples:
        # Full archive
        time:
          full: 2026

        # Specific years, all months
        time:
          years: [2022, 2023, 2024]

        # Specific years, selected months
        time:
          years: [2024]
          months: [10, 11, 12]

    Legacy schema examples:
        time_range:
          mode: 'full'
          full_mode:
            end_year: 2026

        time_range:
          mode: 'years'
          years: [2024]
          months: [10, 11, 12]
    """
    # ── Resolve config block (new 'time' key takes priority) ──────────────────
    if 'time' in config:
        time_config = config['time']
        _schema = 'new'
    elif 'time_range' in config:
        time_config = config['time_range']
        _schema = 'legacy'
    else:
        raise KeyError("Configuration must contain a 'time' (or legacy 'time_range') section.")

    # ── Detect mode ───────────────────────────────────────────────────────────
    if _schema == 'new':
        if 'years' in time_config:
            mode = 'years'
        elif 'full' in time_config:
            mode = 'full'
            end_year = int(time_config['full'])
        else:
            raise KeyError(
                "Under 'time:', specify either 'full: <end_year>' or 'years: [...]'."
            )
    else:
        # Legacy schema
        mode = time_config.get('mode', '')
        if mode == 'full':
            end_year = time_config['full_mode']['end_year']
        elif mode != 'years':
            raise ValueError(
                f"Invalid time_range.mode: '{mode}'. Must be 'full' or 'years'."
            )

    # ── Mode A: Full archive ──────────────────────────────────────────────────
    if mode == 'full':
        # HLS data is available from 2013-04 (Landsat 8) / 2015-11 (Sentinel-2)
        # Default to earliest HLS availability
        earliest_date = "2013-04-11"

        # Clip end date to the last fully completed month so we never request
        # data for the current (incomplete) month or any future month.
        today = _date.today()
        last_complete_month = today.month - 1
        if last_complete_month == 0:
            last_complete_year = today.year - 1
            last_complete_month = 12
        else:
            last_complete_year = today.year
        last_day = calendar.monthrange(last_complete_year, last_complete_month)[1]
        effective_end = _date(last_complete_year, last_complete_month, last_day)
        config_end = _date(end_year, 12, 31)
        if config_end > effective_end:
            logger.warning(
                "Clipping end date from %s to %s (last fully completed month; today is %s)",
                config_end.isoformat(), effective_end.isoformat(), today.isoformat(),
            )
            end_date = effective_end.isoformat()
        else:
            end_date = f"{end_year}-12-31"

        logger.info("Time range (full): %s to %s", earliest_date, end_date)
        return [(earliest_date, end_date)]

    # ── Mode B: Specific years ────────────────────────────────────────────────
    years = time_config['years']
    months = time_config.get('months', None)

    if months is not None:
        if not isinstance(months, list) or not all(1 <= m <= 12 for m in months):
            raise ValueError(
                f"Invalid months specification: {months}. "
                "Must be a list of integers between 1 and 12."
            )
        months = sorted(months)

    time_ranges = []
    for year in years:
        if months is None:
            today = _date.today()
            if year > today.year:
                logger.warning(
                    "Skipping year %d: entirely in the future (today is %s)",
                    year, today.isoformat(),
                )
                continue
            time_ranges.append((f"{year}-01-01", f"{year}-12-31"))
        else:
            # One range per requested month so CMR queries are tight and
            # iter_months_in_range returns exactly the requested months.
            for month in months:
                if _is_future_or_current_month(year, month):
                    logger.warning(
                        "Skipping %d-%02d: month is current (incomplete) or future "
                        "(today is %s)",
                        year, month, _date.today().isoformat(),
                    )
                    continue
                last_day = calendar.monthrange(year, month)[1]
                time_ranges.append((
                    f"{year}-{month:02d}-01",
                    f"{year}-{month:02d}-{last_day:02d}",
                ))

    if months is None:
        logger.info("Processing years: %s", years)
    else:
        logger.info("Processing years: %s, months: %s", years, months)

    return time_ranges


def chunk_dates_by_year(time_ranges: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """
    Split large time spans by year

    Args:
        time_ranges: [(start, end), ...] list of time ranges

    Returns:
        List of time ranges split by year

    Example:
        Input: [('2020-01-01', '2023-12-31')]
        Output: [('2020-01-01', '2020-12-31'),
                 ('2021-01-01', '2021-12-31'),
                 ('2022-01-01', '2022-12-31'),
                 ('2023-01-01', '2023-12-31')]
    """
    chunked_ranges = []

    for start_str, end_str in time_ranges:
        start_date = pd.to_datetime(start_str)
        end_date = pd.to_datetime(end_str)

        # Generate start and end dates for each year
        current_year = start_date.year
        end_year = end_date.year

        while current_year <= end_year:
            # Determine start and end dates for the current year
            if current_year == start_date.year:
                year_start = start_date.strftime("%Y-%m-%d")
            else:
                year_start = f"{current_year}-01-01"

            if current_year == end_date.year:
                year_end = end_date.strftime("%Y-%m-%d")
            else:
                year_end = f"{current_year}-12-31"

            chunked_ranges.append((year_start, year_end))
            current_year += 1

    return chunked_ranges


def iter_months_in_range(start_str: str, end_str: str) -> list[str]:
    """
    Iterate over all months (YYYY-MM) within a date range.

    Args:
        start_str: Start date (YYYY-MM-DD)
        end_str: End date (YYYY-MM-DD)

    Returns:
        List of 'YYYY-MM' strings for each month in the range (inclusive).

    Example:
        iter_months_in_range('2022-11-01', '2023-02-28')
        → ['2022-11', '2022-12', '2023-01', '2023-02']
    """
    start = pd.to_datetime(start_str).to_period('M')
    end = pd.to_datetime(end_str).to_period('M')

    months = []
    current = start
    while current <= end:
        months.append(str(current))
        current += 1

    return months


def get_month_bounds(year_month: str) -> tuple[str, str]:
    """
    Get start and end date strings for a given year-month.

    Args:
        year_month: 'YYYY-MM' string

    Returns:
        (start_date, end_date) as 'YYYY-MM-DD' strings

    Example:
        get_month_bounds('2023-02') → ('2023-02-01', '2023-02-28')
    """
    year, month = int(year_month[:4]), int(year_month[5:7])
    last_day = calendar.monthrange(year, month)[1]
    return f"{year}-{month:02d}-01", f"{year}-{month:02d}-{last_day:02d}"

"""
CLI entry point for HLS-GRiTS-core

Provides a professional CLI with subcommands:
    hlsgrits process          --config <yaml>
    hlsgrits process_scenes   --config <yaml>
    hlsgrits catalog rebuild  --output-dir <dir>
    hlsgrits catalog validate --output-dir <dir>
    hlsgrits catalog inspect  --output-dir <dir>
    hlsgrits tile    inspect  --tile <ID> --output-dir <dir>
    hlsgrits mosaic           --month <YYYY-MM> --band <BAND> --output <dir>
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)

try:
    from rich.console import Console
    from rich.table import Table
    console = Console(legacy_windows=True, no_color=False)
    HAS_RICH = True
except ImportError:
    console = None
    HAS_RICH = False


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------

def _print(msg: str) -> None:
    """Print a message, using Rich if available."""
    if HAS_RICH and console:
        console.print(msg)
    else:
        print(msg)


def _rule(title: str = "") -> None:
    if HAS_RICH and console:
        console.rule(f"[bold cyan]{title}[/bold cyan]", style="cyan")
    else:
        print(f"--- {title} ---")


def print_summary(results: dict) -> None:
    """
    Print a Rich-formatted processing summary table.
    Falls back to plain text if Rich is unavailable.
    """
    import os

    success_count = sum(1 for r in results.values() if r.get("status") == "success")
    failed_count = len(results) - success_count
    total_months = sum(len(r.get("months_ok", [])) for r in results.values())

    _rule("Processing Results Summary")

    if HAS_RICH and console:
        summary_table = Table(title="Overall Statistics", show_header=True,
                              header_style="bold magenta")
        summary_table.add_column("Metric", style="cyan")
        summary_table.add_column("Value", justify="right", style="green")
        summary_table.add_row("Total MGRS Tiles", str(len(results)))
        summary_table.add_row("Success", f"[green]{success_count}[/green]")
        summary_table.add_row("Failed", f"[red]{failed_count}[/red]")
        summary_table.add_row("Months written (ok)", str(total_months))
        if results:
            summary_table.add_row(
                "Success Rate",
                f"{success_count/len(results)*100:.1f}%"
            )
        console.print(summary_table)

        detail_table = Table(title="Detailed Results", show_header=True,
                             header_style="bold cyan")
        detail_table.add_column("MGRS Tile", style="cyan", width=10)
        detail_table.add_column("Status", justify="center", width=7)
        detail_table.add_column("OK", justify="right", width=5)
        detail_table.add_column("Skip", justify="right", width=6)
        detail_table.add_column("Fail", justify="right", width=6)
        detail_table.add_column("Path / Error", style="dim")

        for tile_id, r in sorted(results.items()):
            if r.get("status") == "success":
                status_str = "[green]OK[/green]"
                path_str = r.get("zarr_path") or ""
            else:
                status_str = "[red]FAIL[/red]"
                err = str(r.get("error", "unknown"))
                path_str = f"[red]{err[:60]}[/red]"

            detail_table.add_row(
                tile_id,
                status_str,
                str(len(r.get("months_ok", []))),
                str(len(r.get("months_skip", []))),
                str(len(r.get("months_fail", []))),
                path_str,
            )

        console.print(detail_table)
    else:
        print(f"Tiles processed: {len(results)} | Success: {success_count} | "
              f"Failed: {failed_count} | Months written: {total_months}")
        for tile_id, r in sorted(results.items()):
            print(f"  {tile_id}: {r.get('status')} "
                  f"ok={len(r.get('months_ok',[]))} "
                  f"skip={len(r.get('months_skip',[]))} "
                  f"fail={len(r.get('months_fail',[]))}")


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------

def cmd_process(args) -> None:
    """Run the full HLS processing workflow from a YAML config."""
    from hlsgrits.workflow import run_multi_mgrs_monthly_workflow

    import pandas as pd

    config_path = Path(args.config)
    if not config_path.exists():
        _print(f"[red]ERROR: Config file not found: {config_path}[/red]")
        sys.exit(1)

    _rule("HLS-GRiTS: HLS Monthly Composite Processor")
    _print(f"Config: {config_path}")

    start_time = pd.Timestamp.now()

    # run_multi_mgrs_monthly_workflow calls setup_logging internally and returns
    # the actual log path in the result dict — we retrieve it from there.
    results = run_multi_mgrs_monthly_workflow(config_path)

    # Show the log file path written by the workflow (single source of truth)
    log_path = next(
        (r.get("log_file") for r in results.values() if r.get("log_file")),
        None,
    )
    if log_path:
        _print(f"Log: {log_path}\n")

    duration = pd.Timestamp.now() - start_time

    print_summary(results)
    _print(f"\nTotal time: {duration}")

    if all(r.get("status") == "success" for r in results.values()):
        _print("[bold green]Workflow completed successfully.[/bold green]")
        sys.exit(0)
    else:
        _print("[bold yellow]WARNING: Some tiles failed. Check logs for details.[/bold yellow]")
        sys.exit(1)


def cmd_catalog_rebuild(args) -> None:
    """Rebuild global catalog from COG files on disk."""
    import pandas as pd
    import re

    output_dir = Path(args.output_dir)
    _rule("Rebuild Catalog")
    _print(f"Scanning: {output_dir}\n")

    pattern = "**/cog/*_HLS_Monthly_FUSED_????-??.tif"
    cog_files = sorted(output_dir.glob(pattern))

    if not cog_files:
        _print("[red]ERROR: No HLS COG files found[/red]")
        sys.exit(1)

    records = []
    for cog_path in cog_files:
        # Extract tile from parent directory: output/50SKE/cog/...
        tile_id = cog_path.parent.parent.name
        m = re.search(r"(\d{4}-\d{2})", cog_path.stem)
        if not m:
            continue
        year_month = m.group(1)
        size_bytes = cog_path.stat().st_size
        records.append({
            "tile_id": tile_id,
            "month": year_month,
            "cog_path": str(cog_path),
            "size_bytes": size_bytes,
        })

    df = pd.DataFrame(records)
    catalog_path = output_dir / "catalog.parquet"
    df.to_parquet(str(catalog_path), index=False)

    _print(f"[green]INFO   Catalog rebuilt: {catalog_path}[/green]")
    _print(f"[dim]       Tiles:   {df['tile_id'].nunique()}[/dim]")
    _print(f"[dim]       Records: {len(df)}[/dim]")
    sys.exit(0)


def cmd_catalog_validate(args) -> None:
    """Validate catalog integrity (file existence + schema)."""
    import pandas as pd

    output_dir = Path(args.output_dir)
    catalog_path = output_dir / "catalog.parquet"

    _rule("Validate Catalog")
    _print(f"Catalog: {catalog_path}\n")

    if not catalog_path.exists():
        _print(f"[red]ERROR: Catalog not found: {catalog_path}[/red]")
        _print("[dim]       Run: hlsgrits catalog rebuild --output-dir ...[/dim]")
        sys.exit(1)

    df = pd.read_parquet(catalog_path)
    required_cols = {"tile_id", "month", "cog_path"}
    missing_cols = required_cols - set(df.columns)

    if missing_cols:
        _print(f"[red]ERROR: Missing columns: {missing_cols}[/red]")
        sys.exit(1)

    missing_files = [p for p in df["cog_path"] if not Path(p).exists()]
    if missing_files:
        _print(f"[yellow]WARN   {len(missing_files)} COG file(s) in catalog but not on disk[/yellow]")
        for p in missing_files[:5]:
            _print(f"[dim]       Missing: {p}[/dim]")
    else:
        _print(f"[green]INFO   All {len(df)} catalog entries have COG files on disk[/green]")

    _print(f"[dim]       Records: {len(df)} | Tiles: {df['tile_id'].nunique()}[/dim]")
    sys.exit(0)


def cmd_catalog_resync(args) -> None:
    """Rebuild catalogs and STAC from the Zarr stores on disk."""
    from hlsgrits.catalog_resync import resync_catalog

    _rule("Catalog Resync")
    result = resync_catalog(
        args.output_dir,
        write_stac=not args.no_stac,
        stac_format=args.stac_format,
    )
    if not result["success"]:
        _print(f"[red]ERROR: {result['message']}[/red]")
        sys.exit(1)

    _print(f"[green]{result['message']}[/green]")
    _print(f"  catalog:  {result['catalog_path']}")
    _print(f"  tiles:    {result['tile_count']} ({', '.join(result['tiles'])})")
    for cid, n in result["collection_counts"].items():
        _print(f"  {cid}: {n} item(s)")


def cmd_catalog_check(args) -> None:
    """Cross-check catalog.parquet against the Zarr stores and STAC."""
    from hlsgrits.catalog_validator import validate_catalog_integrity

    _rule("Catalog Integrity")
    result = validate_catalog_integrity(args.output_dir, strict=args.strict)
    _print(result.report())
    if not result.valid:
        sys.exit(1)


def cmd_align_check(args) -> None:
    """Report cross-source grid alignment for one MGRS tile."""
    import json

    from hlsgrits.cube_contract import GridSpec
    from hlsgrits.grid_align import describe_tile_alignment
    from hlsgrits.mgrs_tile_data import hls_grid_spec, s1_reference_grid_spec
    from hlsgrits.resolver import CubeResolver

    tile = args.tile
    _rule(f"Grid Alignment: {tile}")

    def _from_root(root: str | None, fallback) -> GridSpec:
        """Prefer a real catalog record's grid; fall back to the tile definition."""
        if root:
            df = CubeResolver(root).query(tile_id=tile)
            if not df.empty:
                return GridSpec.from_record(df.iloc[0])
            _print(f"[yellow]WARNING: no records for {tile} under {root}[/yellow]")
        return fallback(tile)

    grids = {
        "S1": _from_root(args.s1_dir, s1_reference_grid_spec),
        "HLS": _from_root(args.hls_dir, hls_grid_spec),
    }
    report = describe_tile_alignment(grids, reference="S1")
    report["tile_id"] = tile
    _print(json.dumps(report, indent=2))

    pair = report["pairs"].get("S1|HLS", {})
    if pair.get("same_grid"):
        _print("[green]Identical grids — products stack directly.[/green]")
    elif pair.get("lattice_compatible"):
        _print(
            "[green]Different extents but a shared pixel lattice — cross-source "
            "reads are an exact integer crop (align_policy='strict' works).[/green]"
        )
    else:
        _print(
            f"[yellow]WARNING: no shared pixel lattice "
            f"(residual x={pair.get('subpixel_x_m')} m, "
            f"y={pair.get('subpixel_y_m')} m). Multimodal queries need "
            f"align_policy='snap' and will carry that residual registration "
            f"error.[/yellow]"
        )
        sys.exit(2)


def cmd_catalog_inspect(args) -> None:
    """Print coverage summary across all tiles."""
    import pandas as pd

    output_dir = Path(args.output_dir)
    catalog_path = output_dir / "catalog.parquet"

    _rule("Catalog Coverage")

    if not catalog_path.exists():
        _print(f"[red]ERROR: Catalog not found: {catalog_path}[/red]")
        _print("[dim]       Run: hlsgrits catalog rebuild --output-dir ...[/dim]")
        sys.exit(1)

    df = pd.read_parquet(catalog_path)
    df["month_dt"] = pd.to_datetime(df["month"])

    _print(f"Total records:  {len(df)}")
    _print(f"MGRS tiles:     {df['tile_id'].nunique()}")
    _print(f"Date range:     {df['month'].min()} to {df['month'].max()}")

    if HAS_RICH and console:
        table = Table(title="Coverage by Tile", show_header=True,
                      header_style="bold cyan")
        table.add_column("Tile", style="cyan", width=8)
        table.add_column("Months", justify="right", width=7)
        table.add_column("First", width=9)
        table.add_column("Last", width=9)
        table.add_column("Size (GB)", justify="right", width=10)

        for tile_id, group in df.groupby("tile_id"):
            total_bytes = sum(
                Path(p).stat().st_size for p in group["cog_path"]
                if Path(p).exists()
            )
            table.add_row(
                tile_id,
                str(len(group)),
                group["month"].min(),
                group["month"].max(),
                f"{total_bytes/(1024**3):.2f}",
            )
        console.print(table)
    else:
        for tile_id, group in df.groupby("tile_id"):
            print(f"  {tile_id}: {len(group)} months "
                  f"({group['month'].min()} – {group['month'].max()})")

    sys.exit(0)


def cmd_tile_inspect(args) -> None:
    """Show temporal completeness for a single MGRS tile."""
    import pandas as pd

    output_dir = Path(args.output_dir)
    tile_id = args.tile.upper()
    target_month = getattr(args, "month", None)

    catalog_path = output_dir / "catalog.parquet"
    _rule(f"Tile: {tile_id}")

    if not catalog_path.exists():
        _print(f"[red]ERROR: Catalog not found: {catalog_path}[/red]")
        _print("[dim]       Run: hlsgrits catalog rebuild --output-dir ...[/dim]")
        sys.exit(1)

    df = pd.read_parquet(catalog_path)
    tile_data = df[df["tile_id"] == tile_id]

    if tile_data.empty:
        available = sorted(df["tile_id"].unique())
        _print(f"[red]ERROR: No data for tile {tile_id}[/red]")
        _print(f"[dim]       Available: {', '.join(available)}[/dim]")
        sys.exit(1)

    if target_month:
        row = tile_data[tile_data["month"] == target_month]
        if row.empty:
            _print(f"[yellow]WARN   Month {target_month} not found for tile {tile_id}[/yellow]")
        else:
            cog_path = row.iloc[0]["cog_path"]
            size_mb = Path(cog_path).stat().st_size / (1024 ** 2) if Path(cog_path).exists() else 0
            _print(f"Month:    {target_month}")
            _print(f"COG:      {cog_path}")
            _print(f"Size:     {size_mb:.1f} MB")
    else:
        _print(f"Months on disk: {len(tile_data)}")
        _print(f"Range:          {tile_data['month'].min()} – {tile_data['month'].max()}")
        _print(f"Months:         {', '.join(sorted(tile_data['month'].tolist()))}")

    sys.exit(0)


def cmd_mosaic(args) -> None:
    """Create a multi-tile mosaic VRT or COG for a given month and band."""
    from hlsgrits.analysis.mosaic import find_cog_files_for_mosaic, create_mosaic_vrt

    output_dir = Path(args.output_dir).resolve()

    _rule("Create Mosaic")
    _print(f"Month: {args.month}  Band: {args.band}\n")

    # NOTE: HLS COG files are always multi-band (13 bands per file).
    # The --band argument is forwarded here for API symmetry and logging, but
    # find_cog_files_for_mosaic does not filter by band because there is only
    # one COG file per tile per month — band selection happens downstream
    # when reading specific bands from the mosaic output.
    cog_files = find_cog_files_for_mosaic(
        month=args.month,
        output_root=str(output_dir),
        band=args.band,
        mgrs_prefix=getattr(args, "mgrs_prefix", None),
    )

    if not cog_files:
        _print("[red]ERROR: No HLS COG files found[/red]")
        _print(f"[yellow]WARN   Searched in: {output_dir}[/yellow]")
        sys.exit(1)

    _print(f"Found {len(cog_files)} COG file(s)")

    mosaic_output_dir = Path(args.output) if args.output else Path("analysis_results/mosaic")
    mosaic_output_dir.mkdir(parents=True, exist_ok=True)

    target_crs = None if args.keep_utm else args.crs

    try:
        result_path = create_mosaic_vrt(
            cog_files,
            output_dir=str(mosaic_output_dir),
            output_format=args.format,
            target_crs=target_crs,
        )
        _print(f"[green]INFO   Mosaic created: {result_path}[/green]")
        sys.exit(0)
    except Exception as e:
        _print(f"[red]ERROR  {e}[/red]")
        import traceback
        traceback.print_exc()
        sys.exit(1)


# ---------------------------------------------------------------------------
# Scene commands (NEW)
# ---------------------------------------------------------------------------

def cmd_process_scenes(args) -> None:
    """Download individual HLS scenes for specified date range."""
    from hlsgrits.workflow import run_scenes_download_workflow, setup_logging

    config_path = Path(args.config)
    if not config_path.exists():
        _print(f"[red]ERROR: Config file not found: {config_path}[/red]")
        sys.exit(1)

    _rule("HLS-GRiTS: Scene Downloader")
    _print(f"Config: {config_path}")

    # Show output directory and log file from config before starting
    try:
        from hlsgrits.workflow import load_config
        _cfg = load_config(config_path)
        _base_dir = _cfg.get("output", {}).get("base_dir", "(not set)")
        _print(f"Output directory : {_base_dir}")

        # Setup logging to get log file path early
        log_file, _ = setup_logging(_cfg)
        _print(f"Log file         : {log_file}")
    except Exception as e:
        _print(f"[yellow]Warning: Could not get log file path: {e}[/yellow]")
        log_file = None

    import pandas as pd

    # Define progress callback for real-time CLI output
    def progress_callback(event_type, **kwargs):
        """Callback for workflow progress events."""
        if event_type == "tile_start":
            tile_id = kwargs.get("tile_id", "?")
            _print(f"\n[cyan]Tile {tile_id}: Starting scene download...[/cyan]")
        elif event_type == "scene_search":
            tile_id = kwargs.get("tile_id", "?")
            start_date = kwargs.get("start_date", "?")
            end_date = kwargs.get("end_date", "?")
            _print(f"  Searching for scenes: {start_date} to {end_date}")
        elif event_type == "scenes_download":
            tile_id = kwargs.get("tile_id", "?")
            n_downloaded = kwargs.get("n_downloaded", 0)
            _print(f"  Downloaded {n_downloaded} scene(s)")
        elif event_type == "tile_complete":
            tile_id = kwargs.get("tile_id", "?")
            n_ok = kwargs.get("n_ok", 0)
            n_fail = kwargs.get("n_fail", 0)
            _print(f"[green]Tile {tile_id}: Complete ({n_ok} ok, {n_fail} failed)[/green]")

    start_time = pd.Timestamp.now()
    results = run_scenes_download_workflow(config_path, progress_callback=progress_callback)
    duration = pd.Timestamp.now() - start_time

    success_count = sum(1 for r in results.values() if r.get("status") == "success")
    failed_count = len(results) - success_count
    total_scenes_ok = sum(r.get("n_scenes_ok", 0) for r in results.values())
    total_scenes_fail = sum(r.get("n_scenes_fail", 0) for r in results.values())

    _rule("Scene Download Summary")
    _print(f"Total tiles      : {len(results)}")
    _print(f"Success          : {success_count}")
    _print(f"Failed           : {failed_count}")
    _print(f"Total scenes ok  : {total_scenes_ok}")
    _print(f"Total scenes fail: {total_scenes_fail}")
    _print(f"Output directory : {_base_dir}")
    _print(f"Total time       : {duration}")
    if log_file:
        _print(f"Log file         : {log_file}")

    # Per-tile scene summary
    for tile_id, r in results.items():
        n_found = r.get("n_granules_found", 0)
        tile_out = r.get("output_dir", "")
        _print(
            f"\n  Tile {tile_id}: {n_found} granules found, "
            f"{r.get('n_scenes_ok', 0)} ok, "
            f"{r.get('n_scenes_fail', 0)} failed"
            + (f"\n  Output: {tile_out}" if tile_out else "")
        )
        # Per-scene detail
        details = r.get("scene_details", [])
        for d in details:
            gid = d.get("granule_id", "")
            status = d.get("status", "")
            valid_pct = d.get("valid_pct", float("nan"))
            error = d.get("error", "")
            if status in ("ok", "partial"):
                _print(f"    [OK]   {gid} (valid={valid_pct:.1f}%)")
            else:
                _print(f"    [SKIP] {gid} -- {error}")

    if all(r.get("status") == "success" for r in results.values()):
        _print("[bold green]Scene download completed successfully.[/bold green]")
        sys.exit(0)
    else:
        log_file_msg = ""
        for r in results.values():
            if r.get("log_file"):
                log_file_msg = f"\n  Log file: {r.get('log_file')}"
                break
        _print(
            "[bold yellow]WARNING: Some tiles failed. "
            f"Check logs for details.{log_file_msg}[/bold yellow]"
        )
        sys.exit(1)


def cmd_process_scenes_8bands(args) -> None:
    """Download individual HLS scenes using 8-band logical naming (Coastal/Blue/Green/Red/NIR/SWIR1/SWIR2/Cirrus)."""
    from hlsgrits.workflow_8bands import run_scenes_download_workflow_8bands
    from hlsgrits.workflow import setup_logging

    config_path = Path(args.config)
    if not config_path.exists():
        _print(f"[red]ERROR: Config file not found: {config_path}[/red]")
        sys.exit(1)

    _rule("HLS-GRiTS: 8-Band Scene Downloader")
    _print(f"Config: {config_path}")

    # Show output directory and log file from config before starting
    try:
        from hlsgrits.workflow import load_config
        _cfg = load_config(config_path)
        _base_dir = _cfg.get("output", {}).get("base_dir", "(not set)")
        _print(f"Output directory : {_base_dir}")

        # Setup logging to get log file path early
        log_file, _ = setup_logging(_cfg)
        _print(f"Log file         : {log_file}")
    except Exception as e:
        _print(f"[yellow]Warning: Could not get log file path: {e}[/yellow]")
        log_file = None

    import pandas as pd

    start_time = pd.Timestamp.now()
    results = run_scenes_download_workflow_8bands(config_path)
    duration = pd.Timestamp.now() - start_time

    success_count = sum(1 for r in results.values() if r.get("status") == "success")
    failed_count = len(results) - success_count
    total_scenes_ok = sum(r.get("n_scenes_ok", 0) for r in results.values())
    total_scenes_fail = sum(r.get("n_scenes_fail", 0) for r in results.values())

    _rule("Scene Download Summary")
    _print(f"Total tiles      : {len(results)}")
    _print(f"Success          : {success_count}")
    _print(f"Failed           : {failed_count}")
    _print(f"Total scenes ok  : {total_scenes_ok}")
    _print(f"Total scenes fail: {total_scenes_fail}")
    _print(f"Output directory : {_base_dir}")
    _print(f"Total time       : {duration}")
    if log_file:
        _print(f"Log file         : {log_file}")

    # Per-tile scene summary
    for tile_id, r in results.items():
        n_found = r.get("n_granules_found", 0)
        tile_out = r.get("output_dir", "")
        _print(
            f"\n  Tile {tile_id}: {n_found} granules found, "
            f"{r.get('n_scenes_ok', 0)} ok, "
            f"{r.get('n_scenes_fail', 0)} failed"
            + (f"\n  Output: {tile_out}" if tile_out else "")
        )
        # Per-scene detail
        details = r.get("scene_details", [])
        for d in details:
            gid = d.get("granule_id", "")
            status = d.get("status", "")
            valid_pct = d.get("valid_pct", float("nan"))
            error = d.get("error", "")
            if status in ("ok", "partial"):
                _print(f"    [OK]   {gid} (valid={valid_pct:.1f}%)")
            else:
                _print(f"    [SKIP] {gid} -- {error}")

    if all(r.get("status") == "success" for r in results.values()):
        _print("[bold green]Scene download completed successfully.[/bold green]")
        sys.exit(0)
    else:
        log_file_msg = ""
        for r in results.values():
            if r.get("log_file"):
                log_file_msg = f"\n  Log file: {r.get('log_file')}"
                break
        _print(
            "[bold yellow]WARNING: Some tiles failed. "
            f"Check logs for details.{log_file_msg}[/bold yellow]"
        )
        sys.exit(1)


def cmd_scenes_search(args) -> None:
    """Search for available HLS scenes without downloading."""
    from hlsgrits.hls_search import search_hls_granules
    from hlsgrits.workflow import load_config

    config_path = Path(args.config)
    if not config_path.exists():
        _print(f"[red]ERROR: Config file not found: {config_path}[/red]")
        sys.exit(1)

    config = load_config(config_path)
    tile_id = args.tile.upper()
    max_cloud = float(args.max_cloud) if args.max_cloud else 50.0

    _rule(f"Scene Search: {tile_id}")
    _print(f"Date range: {args.start} to {args.end}")
    _print(f"Max cloud cover: {max_cloud}%\n")

    try:
        granules = search_hls_granules(
            tile_id=tile_id,
            start_date=args.start,
            end_date=args.end,
            products=config.get("processing", {}).get("products", ["HLSL30", "HLSS30"]),
            cloud_cover_max=max_cloud,
        )

        _print(f"[green]Found {len(granules)} scene(s)[/green]\n")

        for g in granules[:20]:  # Show first 20
            _print(
                f"  {g.granule_id} | Cloud: {g.cloud_cover:.1f}% | {g.product}"
            )

        if len(granules) > 20:
            _print(f"  ... and {len(granules) - 20} more")

        sys.exit(0)
    except Exception as e:
        _print(f"[red]ERROR: {e}[/red]")
        import traceback

        traceback.print_exc()
        sys.exit(1)


def cmd_scenes_catalog(args) -> None:
    """Inspect per-tile scene catalog."""
    import pandas as pd
    from hlsgrits.canonical_catalog import load_tile_catalog

    output_dir = Path(args.output_dir)
    tile_id = args.tile.upper()

    _rule(f"Scene Catalog: {tile_id}")

    df = load_tile_catalog(output_dir, tile_id)

    # Filter for scenes records only
    df = df[df["product_type"] == "scenes"]

    if df.empty:
        _print(f"[yellow]No scenes found for tile {tile_id}[/yellow]")
        sys.exit(0)

    _print(f"Total scenes: {len(df)}")
    _print(f"Date range: {df['datetime'].min()} to {df['datetime'].max()}")
    _print(f"Storage: {df['file_size_mb'].sum():.1f} MB\n")

    if HAS_RICH and console:
        from rich.table import Table

        table = Table(title="Scenes", show_header=True, header_style="bold cyan")
        table.add_column("Granule ID", style="cyan", width=40)
        table.add_column("Sensor", width=8)
        table.add_column("Date", width=12)
        table.add_column("Cloud %", justify="right", width=8)
        table.add_column("Valid %", justify="right", width=8)
        table.add_column("Status", width=10)

        for _, row in df.iterrows():
            table.add_row(
                str(row["granule_id"])[:40] if pd.notna(row["granule_id"]) else "N/A",
                str(row["sensor"]) if pd.notna(row["sensor"]) else "N/A",
                str(row["datetime"].date()) if pd.notna(row["datetime"]) else "N/A",
                f"{row['cloud_cover']:.1f}" if pd.notna(row["cloud_cover"]) else "N/A",
                (
                    f"{row['valid_pixel_pct']:.1f}"
                    if pd.notna(row["valid_pixel_pct"])
                    else "N/A"
                ),
                str(row["status"]) if pd.notna(row["status"]) else "unknown",
            )

        console.print(table)
    else:
        for _, row in df.iterrows():
            _print(
                f"  {row['granule_id']} | {row['sensor']} | "
                f"Cloud: {row['cloud_cover']:.1f}% | Status: {row['status']}"
            )

    sys.exit(0)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

def main() -> None:
    """CLI entry point (called by hlsgrits console script)."""
    # Initialize SSL/truststore early before any HTTPS connections
    try:
        import truststore
        truststore.inject_into_ssl()
    except ImportError:
        pass

    parser = argparse.ArgumentParser(
        prog="hlsgrits",
        description="HLS-GRiTS-core: Monthly HLS composite processor (COG + Zarr)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Examples:
  # Process all tiles (monthly composites) from config
  hlsgrits process --config configs/hlsgrits_config_example_tiles.yaml

  # Download and process individual scenes from config
  hlsgrits process_scenes --config configs/hlsgrits_config_example_tiles.yaml

  # Catalog management
  hlsgrits catalog rebuild  --output-dir ./output
  hlsgrits catalog validate --output-dir ./output
  hlsgrits catalog inspect  --output-dir ./output

  # Single-tile temporal inspection
  hlsgrits tile inspect --tile 50SKE --output-dir ./output
  hlsgrits tile inspect --tile 50SKE --output-dir ./output --month 2024-06

  # Create regional mosaic for a given month
  hlsgrits mosaic --month 2024-06 --band NDVI
  hlsgrits mosaic --month 2024-06 --band B04 --format COG --crs EPSG:4326
        """,
    )

    parser.add_argument(
        "--version", action="version", version="hlsgrits 0.1.0"
    )

    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # ── process ──────────────────────────────────────────────────────────────
    p_process = subparsers.add_parser(
        "process",
        help="Run the full HLS processing workflow from a YAML config"
    )
    p_process.add_argument("--config", required=True, help="Path to YAML config file")
    p_process.set_defaults(func=cmd_process)

    # ── process_scenes ───────────────────────────────────────────────────────
    p_process_scenes = subparsers.add_parser(
        "process_scenes",
        help="Download and process individual HLS scenes from a YAML config"
    )
    p_process_scenes.add_argument("--config", required=True, help="Path to YAML config file")
    p_process_scenes.set_defaults(func=cmd_process_scenes)

    # ── process_scenes_8bands ────────────────────────────────────────────────
    p_process_scenes_8bands = subparsers.add_parser(
        "process_scenes_8bands",
        help="Download HLS scenes using 8-band logical naming (Coastal/Blue/Green/Red/NIR/SWIR1/SWIR2/Cirrus)"
    )
    p_process_scenes_8bands.add_argument("--config", required=True, help="Path to YAML config file")
    p_process_scenes_8bands.set_defaults(func=cmd_process_scenes_8bands)

    # ── catalog ──────────────────────────────────────────────────────────────
    p_catalog = subparsers.add_parser("catalog", help="Catalog management")
    cat_sub = p_catalog.add_subparsers(dest="catalog_cmd", help="Catalog operations")

    p = cat_sub.add_parser("rebuild", help="Rebuild catalog.parquet from COG files")
    p.add_argument("--output-dir", required=True, help="Output root directory")
    p.set_defaults(func=cmd_catalog_rebuild)

    p = cat_sub.add_parser("validate", help="Validate catalog schema and file existence")
    p.add_argument("--output-dir", required=True, help="Output root directory")
    p.set_defaults(func=cmd_catalog_validate)

    p = cat_sub.add_parser("inspect", help="Show global coverage summary by tile")
    p.add_argument("--output-dir", required=True, help="Output root directory")
    p.set_defaults(func=cmd_catalog_inspect)

    p = cat_sub.add_parser(
        "resync",
        help="Rebuild per-tile + global catalog.parquet and STAC from the Zarr "
             "stores on disk (authoritative reconcile)",
    )
    p.add_argument("--output-dir", required=True, help="Dataset root directory")
    p.add_argument(
        "--no-stac", action="store_true",
        help="Reconcile catalog.parquet only and DELETE every STAC artifact "
             "(catalog-only datacube)",
    )
    p.add_argument(
        "--stac-format", choices=("geoparquet", "json"), default="geoparquet",
        help="STAC item serialization: one items.parquet per collection "
             "(default) or the classic one-JSON-per-item static catalog",
    )
    p.set_defaults(func=cmd_catalog_resync)

    p = cat_sub.add_parser(
        "check",
        help="Cross-check catalog.parquet against the Zarr stores and STAC "
             "(grid identity, relative paths, dimension order, NoData)",
    )
    p.add_argument("--output-dir", required=True, help="Dataset root directory")
    p.add_argument(
        "--strict", action="store_true",
        help="Promote warnings that indicate a real inconsistency to errors",
    )
    p.set_defaults(func=cmd_catalog_check)

    # ── align ────────────────────────────────────────────────────────────────
    p_align = subparsers.add_parser(
        "align",
        help="Inspect cross-source spatial alignment for an MGRS tile",
    )
    align_sub = p_align.add_subparsers(dest="align_cmd", help="Alignment operations")

    p = align_sub.add_parser(
        "check",
        help="Report whether a tile's HLS and S1-GRiTS grids share a pixel "
             "lattice — metadata only, no pixels read",
    )
    p.add_argument("--tile", required=True, help="MGRS tile ID (e.g. 49QGF)")
    p.add_argument(
        "--hls-dir", default=None,
        help="HLS dataset root; when omitted the authoritative tile grid is used",
    )
    p.add_argument(
        "--s1-dir", default=None,
        help="S1-GRiTS dataset root; when omitted the predicted S1 grid is used",
    )
    p.set_defaults(func=cmd_align_check)

    # ── tile ─────────────────────────────────────────────────────────────────
    p_tile = subparsers.add_parser("tile", help="Tile-level operations")
    tile_sub = p_tile.add_subparsers(dest="tile_cmd", help="Tile operations")

    p = tile_sub.add_parser(
        "inspect",
        help="Show temporal completeness for a single MGRS tile"
    )
    p.add_argument("--tile", required=True, help="MGRS tile ID (e.g. 50SKE)")
    p.add_argument("--output-dir", required=True, help="Output root directory")
    p.add_argument(
        "--month", required=False, default=None,
        help="Inspect a specific month (YYYY-MM)"
    )
    p.set_defaults(func=cmd_tile_inspect)

    # ── mosaic ────────────────────────────────────────────────────────────────
    p_mosaic = subparsers.add_parser(
        "mosaic",
        help="Create multi-tile mosaic VRT/COG for a given month"
    )
    p_mosaic.add_argument("--month", required=True, help="Month to mosaic (YYYY-MM)")
    p_mosaic.add_argument(
        "--band", required=True,
        help="Band or index name to mosaic (e.g. B04, NDVI)"
    )
    p_mosaic.add_argument(
        "--output-dir", default="./output",
        help="Source output directory containing tile subdirectories (default: ./output)"
    )
    p_mosaic.add_argument(
        "--output", default=None,
        help="Destination directory for mosaic output (default: analysis_results/mosaic/)"
    )
    p_mosaic.add_argument(
        "--format", choices=["VRT", "COG"], default="VRT",
        help="Output format (default: VRT)"
    )
    p_mosaic.add_argument(
        "--crs", default="EPSG:4326",
        help="Target CRS for reprojection (default: EPSG:4326)"
    )
    p_mosaic.add_argument(
        "--keep-utm", action="store_true",
        help="Preserve original UTM projection; skip reprojection"
    )
    p_mosaic.add_argument(
        "--mgrs-prefix", default=None,
        help="Filter tiles by MGRS prefix (e.g. 50S)"
    )
    p_mosaic.set_defaults(func=cmd_mosaic)

    # ── scenes ────────────────────────────────────────────────────────────────
    p_scenes = subparsers.add_parser("scenes", help="Single-scene download and management")
    scenes_sub = p_scenes.add_subparsers(dest="scenes_cmd", help="Scene operations")

    p = scenes_sub.add_parser(
        "search",
        help="Search for available HLS scenes (CMR query, no download)"
    )
    p.add_argument("--config", required=True, help="Path to YAML config file")
    p.add_argument("--tile", required=True, help="MGRS tile ID (e.g. 50SKE)")
    p.add_argument("--start", required=True, help="Start date (YYYY-MM-DD)")
    p.add_argument("--end", required=True, help="End date (YYYY-MM-DD)")
    p.add_argument(
        "--max-cloud", default=50, help="Maximum cloud cover %% (default: 50)"
    )
    p.set_defaults(func=cmd_scenes_search)

    p = scenes_sub.add_parser(
        "catalog",
        help="Inspect per-tile scene catalog (index.parquet)"
    )
    p.add_argument("--tile", required=True, help="MGRS tile ID (e.g. 50SKE)")
    p.add_argument("--output-dir", required=True, help="Output root directory")
    p.set_defaults(func=cmd_scenes_catalog)

    # ── dispatch ──────────────────────────────────────────────────────────────
    args = parser.parse_args()

    if not hasattr(args, "func"):
        parser.print_help()
        sys.exit(1)

    try:
        args.func(args)
    except KeyboardInterrupt:
        _print("\n[yellow]WARNING: Interrupted by user[/yellow]")
        sys.exit(130)
    except Exception as e:
        _print(f"\n[red]ERROR: {e}[/red]")
        import traceback
        traceback.print_exc()
        sys.exit(1)


if __name__ == "__main__":
    main()

"""
Mosaic module for combining multiple MGRS tiles into a single image

This module provides functionality to create virtual mosaics from monthly COG files
across multiple MGRS tiles for HLS optical composite data.

Rules:
- Only tiles from the same month can be mosaicked together
- All tiles must share the same sensor / band content
- Output is saved in analysis_results/mosaic/ directory
- Naming convention: TopLeft-BottomRight-YYYY-MM[-CRS].tif

Unlike the S1-GRiTS mosaic module, HLS does not have flight direction,
so there is no direction filtering. All tiles for a given month can be
combined into a single regional mosaic.
"""

import subprocess
import re
from pathlib import Path
from typing import List, Optional, Tuple, Dict
import tempfile

# Suppress GDAL 4.0 future warning about exceptions
try:
    from osgeo import gdal
    gdal.UseExceptions()
except ImportError:
    pass

from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)

# Allowed EPSG authority prefixes for CRS strings.  gdalwarp accepts both
# "EPSG:4326" and "EPSG:32650" style values.  This allowlist prevents shell
# injection or path traversal if `target_crs` originates from user input.
_CRS_RE = re.compile(r'^EPSG:\d{4,6}$', re.IGNORECASE)


def parse_mgrs_from_path(cog_path: str) -> str:
    """
    Parse MGRS tile ID from HLS COG file path

    Args:
        cog_path: Path to COG file
            Example: "output/50SKE/cog/50SKE_HLS_Monthly_FUSED_2024-01.tif"

    Returns:
        MGRS tile ID (e.g., "50SKE")

    Raises:
        ValueError: If path format is invalid
    """
    path = Path(cog_path)

    # The tile directory is two levels above the file: tile/cog/file.tif
    tile_dir = path.parent.parent.name

    # MGRS tile ID is two-digit zone + three uppercase letters (e.g., 50SKE)
    match = re.match(r'^([0-9]{2}[A-Z]{3})$', tile_dir)
    if not match:
        raise ValueError(f"Invalid tile directory format: {tile_dir!r}")

    return match.group(1)


def parse_month_from_filename(cog_path: str) -> str:
    """
    Parse month from HLS COG filename

    Args:
        cog_path: Path to COG file
            Example: "output/50SKE/cog/50SKE_HLS_Monthly_FUSED_2024-01.tif"

    Returns:
        Month string in YYYY-MM format

    Raises:
        ValueError: If filename format is invalid
    """
    filename = Path(cog_path).stem  # e.g. "50SKE_HLS_Monthly_FUSED_2024-01"

    # Extract YYYY-MM pattern
    match = re.search(r'(\d{4}-\d{2})', filename)
    if not match:
        raise ValueError(f"Invalid filename format: {filename!r}")

    return match.group(1)


def get_mgrs_bounds(mgrs_id: str) -> Tuple[int, int]:
    """
    Get numeric bounds from MGRS tile ID for spatial sorting

    Args:
        mgrs_id: MGRS tile ID (e.g., "17MPU")

    Returns:
        Tuple of (zone_number, letter_code) used for sorting
    """
    zone = int(mgrs_id[:2])
    letters = mgrs_id[2:]

    # Create a sortable numeric value from letters
    letter_code = sum(ord(c) * (100 ** (2-i)) for i, c in enumerate(letters))

    return zone, letter_code


def find_topleft_bottomright(mgrs_tiles: List[str]) -> Tuple[str, str]:
    """
    Find the top-left and bottom-right MGRS tiles from a list

    Args:
        mgrs_tiles: List of MGRS tile IDs

    Returns:
        Tuple of (topleft_tile, bottomright_tile)

    Example:
        ["17MPU", "17MPV", "17MQU", "17MQV"] -> ("17MPU", "17MQV")
    """
    if not mgrs_tiles:
        raise ValueError("No tiles provided")

    sorted_tiles = sorted(mgrs_tiles, key=lambda t: get_mgrs_bounds(t))
    return sorted_tiles[0], sorted_tiles[-1]


def validate_mosaic_inputs(cog_files: List[str]) -> Dict:
    """
    Validate that all COG files can be mosaicked together

    Checks:
    - All files share the same month
    - At least one file is provided

    Args:
        cog_files: List of COG file paths

    Returns:
        Dict with validation results:
        {
            'valid': bool,
            'month': str or None,
            'mgrs_tiles': List[str],
            'errors': List[str]
        }
    """
    result = {
        'valid': True,
        'month': None,
        'mgrs_tiles': [],
        'errors': []
    }

    if not cog_files:
        result['valid'] = False
        result['errors'].append("No COG files provided")
        return result

    months = set()
    mgrs_tiles = set()

    for cog_path in cog_files:
        try:
            mgrs_id = parse_mgrs_from_path(cog_path)
            month = parse_month_from_filename(cog_path)
            months.add(month)
            mgrs_tiles.add(mgrs_id)
        except ValueError as e:
            result['errors'].append(str(e))
            result['valid'] = False

    # All files must come from the same month
    if len(months) > 1:
        result['valid'] = False
        result['errors'].append(
            f"Multiple months found: {sorted(months)}. Only the same month can be mosaicked."
        )
    elif len(months) == 1:
        result['month'] = list(months)[0]

    result['mgrs_tiles'] = sorted(list(mgrs_tiles))

    return result


def generate_mosaic_filename(
    mgrs_tiles: List[str],
    month: str,
    crs_suffix: Optional[str] = None
) -> str:
    """
    Generate mosaic filename following the naming convention

    Format: TopLeft-BottomRight-YYYY-MM[-CRS].tif

    Args:
        mgrs_tiles: List of MGRS tile IDs
        month: Month string (YYYY-MM)
        crs_suffix: Optional CRS suffix (e.g., "4326" for EPSG:4326)

    Returns:
        Filename string

    Example:
        ["50SKE", "50SLF"], "2024-06" -> "50SKE-50SLF-2024-06.tif"
        ["50SKE", "50SLF"], "2024-06", "4326" -> "50SKE-50SLF-2024-06-4326.tif"
    """
    topleft, bottomright = find_topleft_bottomright(mgrs_tiles)
    base_name = f"{topleft}-{bottomright}-{month}"

    if crs_suffix:
        base_name += f"-{crs_suffix}"

    return f"{base_name}.tif"


def create_mosaic_vrt(
    cog_files: List[str],
    output_dir: str = "analysis_results/mosaic",
    output_format: str = "VRT",
    validate: bool = True,
    target_crs: Optional[str] = "EPSG:4326",
) -> Optional[str]:
    """
    Create a virtual mosaic (VRT) or COG from multiple HLS COG files

    HLS tiles are already in UTM projection but may span different UTM zones.
    When target_crs is set (default EPSG:4326), a two-step reprojection is
    performed: each tile is first warped individually, then merged via
    gdalbuildvrt.

    Args:
        cog_files: List of COG file paths to mosaic
        output_dir: Output directory (default: "analysis_results/mosaic")
        output_format: Output format - "VRT" or "COG" (default: "VRT")
        validate: Whether to validate inputs before processing (default: True)
        target_crs: Target CRS (default: "EPSG:4326").
            Set to None to keep the original tile CRS (requires all tiles
            to be in the same CRS for a seamless merge).

    Returns:
        Path to output file if successful, None otherwise

    Raises:
        ValueError: If validation fails
        RuntimeError: If any GDAL command fails

    Example:
        >>> files = find_cog_files_for_mosaic("2024-06", output_root="output")
        >>> mosaic_path = create_mosaic_vrt(files)
        >>> print(mosaic_path)
        analysis_results/mosaic/50SKE-50SLF-2024-06-4326.vrt
    """
    # Validate inputs
    if validate:
        validation = validate_mosaic_inputs(cog_files)
        if not validation['valid']:
            error_msg = "Mosaic validation failed:\n" + "\n".join(
                f"  - {e}" for e in validation['errors']
            )
            raise ValueError(error_msg)

        month = validation['month']
        mgrs_tiles = validation['mgrs_tiles']
    else:
        # Extract from first file without full validation
        mgrs_tiles = [parse_mgrs_from_path(cog_files[0])]
        month = parse_month_from_filename(cog_files[0])

    # Validate CRS string before passing to gdalwarp to prevent injection.
    if target_crs is not None and not _CRS_RE.match(target_crs):
        raise ValueError(
            f"Invalid CRS value {target_crs!r}. "
            "Only 'EPSG:<number>' values are accepted (e.g. 'EPSG:4326')."
        )

    # Create output directory
    output_path = Path(output_dir)
    output_path.mkdir(parents=True, exist_ok=True)

    # Build CRS suffix for filename
    crs_suffix = None
    if target_crs:
        if "EPSG:" in target_crs.upper():
            crs_suffix = target_crs.split(":")[-1]
        else:
            crs_suffix = target_crs.replace(":", "").replace("+", "")[:10]

    base_filename = generate_mosaic_filename(mgrs_tiles, month, crs_suffix)

    if output_format.upper() == "VRT":
        output_file = output_path / base_filename.replace(".tif", ".vrt")
    else:
        output_file = output_path / base_filename

    logger.info("Creating mosaic: %s", output_file.name)
    logger.info("MGRS tiles: %s", ", ".join(mgrs_tiles))
    logger.info("Month: %s", month)
    logger.info("File count: %d", len(cog_files))
    if target_crs:
        logger.info("Target CRS: %s", target_crs)
    else:
        logger.info("Target CRS: original (no reprojection)")

    # Normalize paths for GDAL
    normalized_paths = [str(Path(f).resolve().as_posix()) for f in cog_files]

    with tempfile.NamedTemporaryFile(mode='w', delete=False, suffix='.txt') as tmp:
        tmp.write('\n'.join(normalized_paths))
        filelist_path = tmp.name

    try:
        if output_format.upper() == "VRT":
            if target_crs:
                # Two-step: reproject each tile, then merge
                logger.info("Step 1: Reprojecting %d tiles to %s...", len(cog_files), target_crs)
                temp_vrts = []
                temp_dir = output_path / f".tmp_{output_file.stem}"
                temp_dir.mkdir(exist_ok=True)

                for i, cog_file in enumerate(cog_files, 1):
                    cog_p = Path(cog_file)
                    temp_vrt = temp_dir / f"{cog_p.stem}_reprojected.vrt"

                    cmd_warp = [
                        "gdalwarp",
                        "-t_srs", target_crs,
                        "-of", "VRT",
                        "-srcnodata", "-9999",
                        "-dstnodata", "-9999",
                        "-overwrite",
                        str(cog_p),
                        str(temp_vrt),
                    ]
                    result = subprocess.run(cmd_warp, capture_output=True, text=True)

                    if result.returncode != 0:
                        logger.warning(
                            "gdalwarp failed for %s: %s", cog_p.name, result.stderr
                        )
                        continue

                    # Verify output has bands
                    try:
                        ds = gdal.Open(str(temp_vrt))
                        if ds is not None and ds.RasterCount > 0:
                            temp_vrts.append(str(temp_vrt.resolve().as_posix()))
                        ds = None
                    except Exception:
                        temp_vrts.append(str(temp_vrt.resolve().as_posix()))

                    if i % 10 == 0:
                        logger.info(
                            "Reprojected %d/%d tiles (%d valid)...",
                            i, len(cog_files), len(temp_vrts)
                        )

                if not temp_vrts:
                    raise RuntimeError(
                        "No valid reprojected VRT files were created. "
                        "Check that source COG files have valid georeferencing."
                    )

                logger.info("Step 2: Merging %d reprojected VRTs...", len(temp_vrts))
                with tempfile.NamedTemporaryFile(
                    mode='w', delete=False, suffix='.txt'
                ) as tmp2:
                    tmp2.write('\n'.join(temp_vrts))
                    reprojected_list = tmp2.name

                cmd_build = [
                    "gdalbuildvrt",
                    "-srcnodata", "-9999",
                    "-input_file_list", reprojected_list,
                    str(output_file),
                ]
                subprocess.run(cmd_build, check=True, capture_output=True, text=True)
                Path(reprojected_list).unlink()

            else:
                # No reprojection: direct merge (requires uniform CRS)
                logger.info("Creating VRT in source CRS (no reprojection)...")
                cmd = [
                    "gdalbuildvrt",
                    "-srcnodata", "-9999",
                    "-input_file_list", filelist_path,
                    str(output_file),
                ]
                subprocess.run(cmd, check=True, capture_output=True, text=True)

            fix_vrt_paths(str(output_file), make_absolute=True)
            logger.info("Mosaic VRT created: %s", output_file)

        else:
            # Build intermediate VRT, then convert to COG
            temp_vrt = output_file.with_suffix('.temp.vrt')

            if target_crs:
                logger.info("Step 1: Reprojecting %d tiles to %s...", len(cog_files), target_crs)
                temp_vrts = []
                temp_dir = output_path / f".tmp_{output_file.stem}"
                temp_dir.mkdir(exist_ok=True)

                for i, cog_file in enumerate(cog_files, 1):
                    cog_p = Path(cog_file)
                    temp_vrt_file = temp_dir / f"{cog_p.stem}_reprojected.vrt"

                    cmd_warp = [
                        "gdalwarp",
                        "-t_srs", target_crs,
                        "-of", "VRT",
                        "-srcnodata", "-9999",
                        "-dstnodata", "-9999",
                        "-overwrite",
                        str(cog_p),
                        str(temp_vrt_file),
                    ]
                    result = subprocess.run(cmd_warp, capture_output=True, text=True)

                    if result.returncode != 0:
                        logger.warning(
                            "gdalwarp failed for %s: %s", cog_p.name, result.stderr
                        )
                        continue

                    try:
                        ds = gdal.Open(str(temp_vrt_file))
                        if ds is not None and ds.RasterCount > 0:
                            temp_vrts.append(str(temp_vrt_file.resolve().as_posix()))
                        ds = None
                    except Exception:
                        temp_vrts.append(str(temp_vrt_file.resolve().as_posix()))

                if not temp_vrts:
                    raise RuntimeError(
                        "No valid reprojected VRT files were created. "
                        "Check that source COG files have valid georeferencing."
                    )

                logger.info("Step 2: Merging %d reprojected VRTs...", len(temp_vrts))
                with tempfile.NamedTemporaryFile(
                    mode='w', delete=False, suffix='.txt'
                ) as tmp2:
                    tmp2.write('\n'.join(temp_vrts))
                    reprojected_list = tmp2.name

                cmd_build = [
                    "gdalbuildvrt",
                    "-srcnodata", "-9999",
                    "-input_file_list", reprojected_list,
                    str(temp_vrt),
                ]
                subprocess.run(cmd_build, check=True, capture_output=True, text=True)
                Path(reprojected_list).unlink()

            else:
                cmd_vrt = [
                    "gdalbuildvrt",
                    "-srcnodata", "-9999",
                    "-input_file_list", filelist_path,
                    str(temp_vrt),
                ]
                subprocess.run(cmd_vrt, check=True, capture_output=True, text=True)

            logger.info("Converting to COG...")
            cmd_cog = [
                "gdal_translate",
                "-of", "COG",
                "-co", "COMPRESS=DEFLATE",
                "-co", "PREDICTOR=3",
                "-co", "BLOCKSIZE=512",
                str(temp_vrt),
                str(output_file),
            ]
            subprocess.run(cmd_cog, check=True, capture_output=True, text=True)
            temp_vrt.unlink()
            logger.info("Mosaic COG created: %s", output_file)

        Path(filelist_path).unlink()
        return str(output_file)

    except subprocess.CalledProcessError as e:
        error_msg = f"GDAL command failed: {' '.join(e.cmd)}"
        if e.stderr:
            error_msg += f"\nStderr: {e.stderr}"
        raise RuntimeError(error_msg)

    except FileNotFoundError:
        raise RuntimeError(
            "GDAL tools not found (gdalbuildvrt, gdal_translate). "
            "Please ensure GDAL is installed and in PATH. "
            "Install with: conda install gdal"
        )

    finally:
        if Path(filelist_path).exists():
            Path(filelist_path).unlink()


def find_cog_files_for_mosaic(
    month: str,
    output_root: str = "output",
    band: Optional[str] = None,
    mgrs_prefix: Optional[str] = None,
) -> List[str]:
    """
    Find all HLS COG files matching the specified month

    Args:
        month: Month in YYYY-MM format (e.g., "2024-06")
        output_root: Root output directory (default: "output")
        band: Unused — HLS COG files are multi-band. Kept for API symmetry
              with the S1-GRiTS mosaic module.
        mgrs_prefix: Optional MGRS tile prefix filter (e.g., "50S")
            Only tiles whose ID starts with this string are included.

    Returns:
        Sorted list of COG file paths

    Example:
        >>> files = find_cog_files_for_mosaic("2024-06", output_root="output")
        >>> print(files)
        ['output/50SKE/cog/50SKE_HLS_Monthly_FUSED_2024-06.tif',
         'output/50SLF/cog/50SLF_HLS_Monthly_FUSED_2024-06.tif']
    """
    import glob

    if mgrs_prefix:
        pattern = (
            f"{output_root}/{mgrs_prefix}*/cog/"
            f"{mgrs_prefix}*_HLS_Monthly_FUSED_{month}.tif"
        )
    else:
        pattern = f"{output_root}/*/cog/*_HLS_Monthly_FUSED_{month}.tif"

    files = sorted(glob.glob(pattern))

    logger.info("Searching for HLS COG files:")
    logger.info("Pattern: %s", pattern)
    if mgrs_prefix:
        logger.info("MGRS prefix filter: %s", mgrs_prefix)
    logger.info("Found: %d files", len(files))

    return files


def fix_vrt_paths(vrt_file: str, make_absolute: bool = True) -> None:
    """
    Fix paths in an existing VRT file to use absolute or relative paths

    Args:
        vrt_file: Path to the VRT file to fix
        make_absolute: If True, convert to absolute paths; if False, use relative paths

    Example:
        >>> fix_vrt_paths("analysis_results/mosaic/50SKE-50SLF-2024-06-4326.vrt")
        INFO - Fixed VRT file: ...
        INFO - Converted 4 source file paths to absolute paths
    """
    import defusedxml.ElementTree as ET

    vrt_path = Path(vrt_file)
    if not vrt_path.exists():
        raise FileNotFoundError(f"VRT file not found: {vrt_file}")

    tree = ET.parse(vrt_path)
    root = tree.getroot()

    vrt_dir = vrt_path.parent.resolve()
    source_files = root.findall(".//SourceFilename")
    count = 0

    for elem in source_files:
        original_path = elem.text

        if make_absolute:
            abs_path = (vrt_dir / original_path).resolve()
            if not abs_path.exists():
                abs_path = Path(original_path).resolve()
            elem.text = str(abs_path.as_posix())
            elem.set('relativeToVRT', '0')
        else:
            abs_path = Path(original_path).resolve()
            rel_path = abs_path.relative_to(vrt_dir)
            elem.text = str(rel_path.as_posix())
            elem.set('relativeToVRT', '1')

        count += 1

    tree.write(vrt_path, encoding='utf-8', xml_declaration=True)

    path_type = "absolute" if make_absolute else "relative"
    logger.info("Fixed VRT file: %s", vrt_file)
    logger.info("Converted %d source file paths to %s paths", count, path_type)

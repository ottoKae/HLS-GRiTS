"""
MGRS grid data directory

This directory contains the pre-built MGRS tile lookup table (mgrs_grid.parquet).

If the parquet file is absent, run:
    hlsgrits catalog rebuild --generate-lut

or from Python:
    from hlsgrits.mgrs_tile_data import build_mgrs_lut
    build_mgrs_lut()

The LUT is not checked into version control due to its size (~5 MB).
"""

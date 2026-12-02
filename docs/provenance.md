# Grid provenance and maintenance

HLS-GRiTS is independently installable and maintained. The `s1_` module names
identify the origin of a retained grid implementation; they do not require an
S1-GRiTS checkout at runtime.

## Verifiable snapshot

The earliest recorded import of the grid helpers and bundled footprint file
dates to 2026-06-13. The original headers state that they were copied from
S1-GRiTS on 2026-06-10; the original upstream commit was not recorded.
The content identifiers below verify the bundled grid independently of commit
author metadata or changes to repository history.

| HLS-GRiTS asset | Recorded upstream origin |
| --- | --- |
| `s1_grid_builder.py` | S1-GRiTS `src/s1grits/asf_output_writing.py`, grid construction |
| `s1_grid_compat.py` | S1-GRiTS `src/s1grits/asf_io.py`, UTM CRS derivation |
| `s1_mgrs_utils.py` | S1-GRiTS `src/s1grits/asf_output_writing.py`, footprint lookup |
| `data/s1_mgrs.parquet` | S1-GRiTS `src/s1grits/data/mgrs.parquet` |

Bundled Parquet identifiers:

- SHA256: `5c1ebd1f234ae74d9c249d91cb9c269eb6defa37a901da0c7bbcb7e50523fc6b`
- Git blob at the import commit: `cbd8a120e48d0332a64eae9a63bf6016258dd9cc`

This asset is shipped in both wheel and sdist and is used directly for WKT
polygon intersection. The optional `mgrs_grid.parquet` LUT is a separate,
locally generated table; ordinary WKT queries do not require generating it.

## Grid compatibility

Monthly processing retains `build_s1_aligned_grid()`. Scene processing also
uses HLS-native grids and source raster metadata. These paths are not a promise
that every HLS product matches every S1-GRiTS version pixel for pixel.

Before combining real products, compare CRS, affine transform, shape and the
entire x/y coordinate arrays. Reproject/resample when the grids differ, then
choose the temporal alignment explicitly. An xarray merge or concat alone does
not perform geographic reprojection. The optional integration test accepts
`HLS_GRITS_TEST_HLS_ZARR` and `HLS_GRITS_TEST_S1_ZARR` and checks spatial equality;
without both paths it is skipped.

Changes to the retained helpers are reviewed and tested in HLS-GRiTS. Record
future source/data snapshot updates here and in the changelog; synchronous edits
to another repository are not required. Existing output identifiers are retained
for compatibility and should not be interpreted as evidence of grid equality.

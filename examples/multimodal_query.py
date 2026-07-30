"""
One resolver query loading spatially aligned Sentinel-1 and HLS time series.

Run:
    python examples/multimodal_query.py --s1-dir /data/s1_cube --hls-dir /data/hls_cube \
        --tile 49QGF --time 2024-01-01 2024-12-31

The two archives stay independent — separate roots, separate catalogs, nothing
copied or merged on disk. The joined view exists only in memory, and reads stay
lazy until ``to_numpy()``.
"""

from __future__ import annotations

import argparse

from hlsgrits.multimodal import ModalitySpec, MultiModalCube


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--s1-dir", required=True, help="S1-GRiTS dataset root")
    parser.add_argument("--hls-dir", required=True, help="HLS-GRiTS dataset root")
    parser.add_argument("--tile", required=True, help="MGRS tile id, e.g. 49QGF")
    parser.add_argument(
        "--time", nargs=2, metavar=("START", "END"),
        default=["2024-01-01", "2024-12-31"],
    )
    parser.add_argument(
        "--window", nargs=4, type=int, metavar=("ROW", "COL", "H", "W"),
        default=[1024, 1024, 512, 512],
        help="Read window in the reference (S1) grid's pixel indices",
    )
    parser.add_argument(
        "--time-align", default="monthly",
        choices=["none", "monthly", "intersection", "union", "reference"],
    )
    parser.add_argument(
        "--align-policy", default="strict", choices=["strict", "snap"],
        help="'strict' refuses sub-pixel-offset grids; 'snap' accepts a "
             "whole-pixel approximation and reports the residual",
    )
    parser.add_argument(
        "--s1-bands", nargs="+", default=None,
        help="S1 channels, in model order (default: every band in the store)",
    )
    parser.add_argument(
        "--hls-bands", nargs="+", default=None,
        help="HLS channels, in model order (default: every band in the store)",
    )
    args = parser.parse_args()

    cube = MultiModalCube(
        roots={"S1": args.s1_dir, "HLS": args.hls_dir},
        modalities={
            # S1 per-track monthly composites vs HLS per-acquisition scenes.
            # bands=None means "every data band in the store, in canonical
            # order", which keeps the example runnable against any archive.
            "S1": ModalitySpec(
                source="S1", product_type="smonthly",
                bands=tuple(args.s1_bands) if args.s1_bands else None,
            ),
            "HLS": ModalitySpec(
                source="HLS", product_type="hls_scenes",
                bands=tuple(args.hls_bands) if args.hls_bands else None,
            ),
        },
        align_policy=args.align_policy,
        reference_source="S1",
    )

    # ---- 1. Check the grids before reading a single pixel -------------------
    # This is metadata only. For roughly a quarter of MGRS tiles the HLS and S1
    # grids are offset by 10 m in y — a third of a pixel — and no integer crop
    # can register them. Better to find that out here than mid-training.
    report = cube.alignment_report(args.tile)
    pair = next(iter(report["pairs"].values()), {})
    print(f"Tile {args.tile}: lattice_compatible={pair.get('lattice_compatible')}")
    if not pair.get("lattice_compatible"):
        print(
            f"  residual offset: x={pair.get('subpixel_x_m')} m, "
            f"y={pair.get('subpixel_y_m')} m -> needs --align-policy snap"
        )

    # ---- 2. One query, both modalities --------------------------------------
    sample = cube.load(
        tile_id=args.tile,
        time=(args.time[0], args.time[1]),
        window=tuple(args.window),
        time_align=args.time_align,
        time_tolerance="15D",          # only used by the tolerance-based modes
        monthly_reducer="nearest_mid",  # pure selection; nothing is averaged
    )

    print(sample.describe())

    # ---- 3. What came back ---------------------------------------------------
    print("\nTensors (lazy until .to_numpy()):")
    print(f"  s1 : {sample.s1.shape}  dims={sample.s1.dims}  bands={sample.bands['s1']}")
    print(f"  hls: {sample.hls.shape}  dims={sample.hls.dims}  bands={sample.bands['hls']}")

    print("\nShared geospatial metadata:")
    geo = sample.geo
    print(f"  crs         : {geo['crs']}")
    print(f"  bounds      : {geo['bounds']}")
    print(f"  resolution  : {geo['resolution']}")
    print(f"  shape       : {geo['shape']}")
    print(f"  align policy: {geo['align_policy']}  residual={geo['subpixel_shift_m']} m")
    print(f"  read windows: {geo['windows']}")

    # The two sources sit on different grids (different extents, hence different
    # grid_ids) but the returned windows describe exactly the same ground area.
    s1_x = sample.s1["x"].values
    hls_x = sample.hls["x"].values
    print(
        f"\nCoordinate check: x[0] s1={s1_x[0]:.1f} hls={hls_x[0]:.1f} "
        f"(max |diff| = {abs(s1_x - hls_x).max():.6f} m)"
    )

    print("\nTimestamps:")
    print(f"  s1 : {[str(t)[:10] for t in sample.time['s1']]}")
    print(f"  hls: {[str(t)[:10] for t in sample.time['hls']]}")
    print(f"  observed s1 : {sample.observed['s1'].tolist()}")
    print(f"  observed hls: {sample.observed['hls'].tolist()}")
    print(f"  NoData      : {sample.nodata}")


if __name__ == "__main__":
    main()

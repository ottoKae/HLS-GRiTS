"""
Preparing the returned arrays for a dual-branch deep-learning model.

Takes the output of :class:`hlsgrits.multimodal.MultiModalCube` and turns it into
the tensors a two-encoder model consumes: one branch over the SAR series, one over
the optical series, both on the same spatial footprint.

Run:
    python examples/dual_branch_model_input.py --s1-dir /data/s1 --hls-dir /data/hls \
        --tile 49QGF

The example is deliberately explicit about the three decisions that a model
actually cares about, none of which the data layer makes on your behalf:

1. **Temporal alignment.** ``time_align`` names the strategy. Here: a shared
   monthly calendar, so both branches have the same ``T`` and step ``t`` means the
   same month in both.
2. **Missing observations.** Gaps stay NoData with ``observed[t] == False`` and an
   all-False mask. The model gets an explicit mask channel rather than a silent
   zero that looks like valid dark ground.
3. **Normalisation.** Applied after masking, per band, ignoring NoData.

``torch`` is optional — everything below works on NumPy alone.
"""

from __future__ import annotations

import argparse

import numpy as np

from hlsgrits.multimodal import ModalitySpec, MultiModalCube


def to_model_arrays(sample) -> dict[str, np.ndarray]:
    """Convert a :class:`MultiModalSample` into model-ready NumPy arrays.

    Returns a dict with, per modality:

    * ``{k}``          — ``(T, C, H, W)`` float32, NoData replaced by 0 **after**
      normalisation, so the fill is a neutral value in normalised space rather
      than a real reflectance;
    * ``{k}_mask``     — ``(T, 1, H, W)`` float32, 1 where every band is valid;
    * ``{k}_observed`` — ``(T,)`` float32, 1 where the step has an observation.

    The mask is kept as a separate channel rather than folded into the data. A
    model that cannot see which pixels were filled will happily learn from the
    fill value.
    """
    snap = sample.to_numpy(dtype="float32")
    out: dict[str, np.ndarray] = {}

    for key in snap.keys():
        data = snap.data[key]                        # (T, C, H, W)
        mask = snap.mask[key].astype(bool)           # (T, H, W)
        observed = snap.observed[key].astype(bool)   # (T,)

        # Per-band statistics over valid pixels only. NoData must never enter the
        # mean/std, or a cloudy scene would shift the whole normalisation.
        valid = np.broadcast_to(mask[:, None, :, :], data.shape)
        stats = np.where(valid, data, np.nan)
        with np.errstate(invalid="ignore"):
            mean = np.nanmean(stats, axis=(0, 2, 3), keepdims=True)
            std = np.nanstd(stats, axis=(0, 2, 3), keepdims=True)
        mean = np.nan_to_num(mean, nan=0.0)
        std = np.nan_to_num(std, nan=1.0)
        std[std == 0] = 1.0

        normalised = (data - mean) / std
        # Fill AFTER normalising: 0 is then "the band's mean", a neutral input.
        normalised = np.where(valid, normalised, 0.0).astype("float32")

        out[key] = normalised
        out[f"{key}_mask"] = mask[:, None, :, :].astype("float32")
        out[f"{key}_observed"] = observed.astype("float32")

    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--s1-dir", required=True)
    parser.add_argument("--hls-dir", required=True)
    parser.add_argument("--tile", required=True)
    parser.add_argument("--patch", type=int, default=256)
    parser.add_argument("--n-patches", type=int, default=4)
    parser.add_argument(
        "--time", nargs=2, metavar=("START", "END"),
        default=["2024-01-01", "2024-12-31"],
    )
    parser.add_argument("--align-policy", default="strict", choices=["strict", "snap"])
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

    # A patch index is pure metadata: no pixels are read until a sample is loaded,
    # so a whole tile never has to fit in memory.
    windows = list(cube.iter_windows(args.tile, patch_size=args.patch))
    print(f"{len(windows)} candidate {args.patch}x{args.patch} patches on {args.tile}")

    batch_s1, batch_hls, batch_masks = [], [], []
    for window in windows[: args.n_patches]:
        sample = cube.load(
            tile_id=args.tile,
            time=(args.time[0], args.time[1]),
            window=window,
            time_align="monthly",           # shared calendar: same T in both branches
            monthly_reducer="nearest_mid",  # selection only, never an average
        )
        arrays = to_model_arrays(sample)
        batch_s1.append(arrays["s1"])
        batch_hls.append(arrays["hls"])
        batch_masks.append((arrays["s1_mask"], arrays["hls_mask"]))

    s1_batch = np.stack(batch_s1)      # (N, T_s1,  C_s1,  H, W)
    hls_batch = np.stack(batch_hls)    # (N, T_hls, C_hls, H, W)

    print("\nBatch ready for a dual-branch model:")
    print(f"  s1  branch input: {s1_batch.shape}   dtype={s1_batch.dtype}")
    print(f"  hls branch input: {hls_batch.shape}  dtype={hls_batch.dtype}")
    print(f"  finite values   : s1={np.isfinite(s1_batch).all()} "
          f"hls={np.isfinite(hls_batch).all()}")

    # ---- optional: hand the batch to torch ---------------------------------
    try:
        import torch
    except ImportError:
        print("\n(torch not installed — the NumPy arrays above are the deliverable)")
        return

    s1_t = torch.from_numpy(s1_batch)
    hls_t = torch.from_numpy(hls_batch)

    class DualBranch(torch.nn.Module):
        """Minimal illustration: one encoder per modality, then a joint head.

        Each branch flattens time into the channel axis, which is the simplest
        thing that works when both branches share a common calendar. Swap in a
        temporal encoder (LSTM / transformer) without changing anything above —
        the data layer's job ends at "two aligned tensors plus masks".
        """

        def __init__(self, c_s1: int, c_hls: int, n_classes: int = 2) -> None:
            super().__init__()
            self.s1_encoder = torch.nn.Conv2d(c_s1, 32, 3, padding=1)
            self.hls_encoder = torch.nn.Conv2d(c_hls, 32, 3, padding=1)
            self.head = torch.nn.Conv2d(64, n_classes, 1)

        def forward(self, s1: torch.Tensor, hls: torch.Tensor) -> torch.Tensor:
            n = s1.shape[0]
            s1_flat = s1.reshape(n, -1, *s1.shape[-2:])
            hls_flat = hls.reshape(n, -1, *hls.shape[-2:])
            return self.head(
                torch.cat(
                    [
                        torch.relu(self.s1_encoder(s1_flat)),
                        torch.relu(self.hls_encoder(hls_flat)),
                    ],
                    dim=1,
                )
            )

    model = DualBranch(
        c_s1=s1_t.shape[1] * s1_t.shape[2],
        c_hls=hls_t.shape[1] * hls_t.shape[2],
    )
    with torch.no_grad():
        logits = model(s1_t, hls_t)
    print(f"  model output    : {tuple(logits.shape)}")


if __name__ == "__main__":
    main()

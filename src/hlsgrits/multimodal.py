"""
multimodal.py
=============
Virtual, lazy dual-modality access to Sentinel-1 and HLS cubes.

This is the data-access layer a dual-branch model sits on. Given one MGRS tile,
one time range and one spatial window it returns **separate** per-modality
tensors on an identical spatial footprint:

    s1  : (time_s1,  channels_s1,  height, width)
    hls : (time_hls, channels_hls, height, width)

plus per-modality timestamps, valid-data masks, the declared NoData values, and
the shared geospatial metadata.

Design commitments
------------------
* **Virtual, not duplicated.** Each source stays an independent cube with its own
  catalog. Nothing is copied or merged on disk; the joined view exists only in
  memory, and reads stay lazy (dask-backed) until the caller asks for NumPy.
* **No implicit resampling.** Spatial registration is an exact integer-pixel crop
  computed by :mod:`hlsgrits.grid_align`. If the two grids are not on a common
  lattice the default policy raises with the measured offset; the ``"snap"``
  policy accepts a whole-pixel approximation and reports the residual in the
  returned metadata.
* **Temporal alignment is always named.** Observations are never silently
  matched. :data:`TIME_ALIGN_MODES` enumerates the supported strategies and every
  one of them is pure *selection* — no averaging, no interpolation, no
  compositing — so returned values are exactly the values on disk.
* **Missing observations stay visible.** A time step with no observation is
  filled with the declared NoData value, ``observed[t]`` is ``False`` and the
  spatial mask is ``False`` everywhere for that step.

Usage
-----
    from hlsgrits.multimodal import MultiModalCube

    cube = MultiModalCube({"S1": "/data/s1_cube", "HLS": "/data/hls_cube"})
    sample = cube.load(
        tile_id="49QGF",
        time=("2024-01-01", "2024-12-31"),
        window=(1024, 1024, 256, 256),
        time_align="monthly",
    )
    s1  = sample.s1     # (12, C_s1, 256, 256)
    hls = sample.hls    # (12, C_hls, 256, 256)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Sequence

import numpy as np
import pandas as pd

from hlsgrits.cube_contract import (
    HLS_PRODUCT_MONTHLY,
    HLS_PRODUCT_SCENES,
    MODEL_DIM_ORDER,
    SOURCE_HLS,
    SOURCE_S1,
    GridSpec,
    nodata_for,
)
from hlsgrits.grid_align import (
    AlignedWindows,
    AlignPolicy,
    GridMismatchError,
    Window,
    intersect_windows,
    window_bounds,
    window_from_bounds,
)
from hlsgrits.logger_config import get_logger
from hlsgrits.resolver import (
    DEFAULT_CHUNKS,
    CubeRequest,
    CubeResolver,
    MultiSourceResolver,
    normalise_window,
)

logger = get_logger(__name__)

__all__ = [
    "TIME_ALIGN_MODES", "TimeAlignMode", "ModalitySpec", "MultiModalSample",
    "MultiModalCube", "TemporalAlignmentError",
]

#: Supported temporal alignment strategies.
#:
#: ``"none"``
#:     Default. Each modality keeps its own native time axis. The two tensors
#:     have different ``time`` lengths; ``sample.time["s1"]`` and
#:     ``sample.time["hls"]`` carry the timestamps. Nothing is matched, so
#:     nothing can be mismatched — the right choice when the model's branches
#:     have their own temporal encoders.
#: ``"monthly"``
#:     A shared calendar of month starts spanning the requested range. Every
#:     modality is placed onto that axis by *selecting* one observation per month
#:     (see ``monthly_reducer``); months with no observation are NoData and
#:     ``observed`` is ``False``. No averaging or compositing is performed.
#: ``"intersection"``
#:     Only time steps where **every** modality has an observation within
#:     ``time_tolerance`` survive. The shared axis is the reference modality's
#:     matched timestamps. Guarantees ``observed`` is all-``True``.
#: ``"union"``
#:     The union of all modalities' timestamps, clustered at ``time_tolerance``.
#:     Every modality is reindexed onto it; gaps are NoData with
#:     ``observed=False``.
#: ``"reference"``
#:     One modality (``reference_source``) defines the axis; the others are
#:     matched onto it nearest-within-``time_tolerance``. Unmatched steps are
#:     NoData with ``observed=False``.
TIME_ALIGN_MODES: tuple[str, ...] = (
    "none", "monthly", "intersection", "union", "reference",
)

TimeAlignMode = Literal["none", "monthly", "intersection", "union", "reference"]

#: Selection rules for ``time_align="monthly"`` when a month holds several
#: observations. All are pure selection — the chosen observation's values are
#: returned untouched.
MONTHLY_REDUCERS: tuple[str, ...] = ("first", "last", "nearest_mid")


class TemporalAlignmentError(ValueError):
    """A temporal alignment request cannot be satisfied deterministically."""


# ---------------------------------------------------------------------------
# Modality specification
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ModalitySpec:
    """Which product and channels one modality branch reads.

    Attributes:
        source: source tag, matching a key of the cube's ``roots``.
        product_type: contract product type to read from that source.
        bands: channel names in the order the model expects them. ``None`` means
            every data band in canonical order. Selection is always by name.
        direction: optional S1 flight-direction filter.
    """

    source: str
    product_type: str | None = None
    bands: tuple[str, ...] | None = None
    direction: str | None = None

    @property
    def key(self) -> str:
        """Lower-case tensor key, e.g. ``"s1"`` / ``"hls"``."""
        return self.source.lower()


#: Sensible defaults: S1 per-track monthly composites against HLS scenes.
DEFAULT_MODALITIES: dict[str, ModalitySpec] = {
    SOURCE_S1: ModalitySpec(source=SOURCE_S1, product_type="smonthly"),
    SOURCE_HLS: ModalitySpec(source=SOURCE_HLS, product_type=HLS_PRODUCT_SCENES),
}


# ---------------------------------------------------------------------------
# Sample
# ---------------------------------------------------------------------------

@dataclass
class MultiModalSample:
    """One spatially aligned, multi-modality sample.

    Attributes:
        data: ``{modality_key: array}`` in ``dim_order`` (default
            ``(time, band, y, x)``). Values are lazy ``xarray.DataArray`` unless
            the sample was produced with ``as_numpy=True``.
        time: ``{modality_key: datetime64[ns] array}`` of length ``T`` for that
            modality.
        observed: ``{modality_key: bool array}`` of length ``T`` — ``False`` where
            the aligned axis has no underlying observation.
        mask: ``{modality_key: bool array}`` of shape ``(T, H, W)`` — ``True``
            where every selected band is valid (not NoData) for that step.
        bands: ``{modality_key: [band names]}`` in channel order.
        nodata: ``{modality_key: fill value}`` actually used for that tensor.
        geo: shared geospatial metadata — CRS, bounds, resolution, shape, tile,
            per-modality read windows, alignment policy and any residual
            sub-pixel shift.
        time_align: the temporal alignment that was applied (mode, tolerance,
            reducer, shared axis when there is one).
    """

    data: dict[str, Any]
    time: dict[str, np.ndarray]
    observed: dict[str, np.ndarray]
    mask: dict[str, Any]
    bands: dict[str, list[str]]
    nodata: dict[str, Any]
    geo: dict[str, Any]
    time_align: dict[str, Any]

    # -- convenience accessors ---------------------------------------------

    @property
    def s1(self) -> Any:
        """The Sentinel-1 tensor, ``(time_s1, channels_s1, height, width)``."""
        return self.data["s1"]

    @property
    def hls(self) -> Any:
        """The HLS tensor, ``(time_hls, channels_hls, height, width)``."""
        return self.data["hls"]

    @property
    def shape(self) -> tuple[int, int]:
        """Shared spatial shape ``(height, width)``."""
        return tuple(self.geo["shape"])  # type: ignore[return-value]

    def keys(self) -> list[str]:
        return sorted(self.data)

    # -- materialisation ---------------------------------------------------

    def to_numpy(self, dtype: str | None = None) -> "MultiModalSample":
        """Compute every lazy array into NumPy, returning a new sample.

        This is the only point at which pixels are read. Normal access stays
        lazy, so a patch index over thousands of windows costs no I/O until a
        sample is actually requested.
        """
        def _np(v: Any) -> np.ndarray:
            arr = np.asarray(v.values if hasattr(v, "values") else v)
            return arr.astype(dtype) if dtype else arr

        return MultiModalSample(
            data={k: _np(v) for k, v in self.data.items()},
            time=dict(self.time),
            observed=dict(self.observed),
            mask={k: np.asarray(_np(v), dtype=bool) for k, v in self.mask.items()},
            bands=dict(self.bands),
            nodata=dict(self.nodata),
            geo=dict(self.geo),
            time_align=dict(self.time_align),
        )

    def to_npz(self, path: str | Path, compress: bool = True) -> Path:
        """Materialise this sample to a single ``.npz``.

        Optional by design: nothing in the loader writes files unless asked, and
        a materialised sample is a *sample*, never a duplicated cube. The archive
        holds one array per modality plus its timestamps, mask and ``observed``
        flags, and a JSON metadata blob.

        Keys: ``{k}``, ``{k}_time``, ``{k}_mask``, ``{k}_observed``,
        ``{k}_bands``, and ``metadata`` (JSON string).
        """
        import json

        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        snap = self.to_numpy()

        arrays: dict[str, np.ndarray] = {}
        for k, arr in snap.data.items():
            arrays[k] = arr
            arrays[f"{k}_time"] = np.asarray(snap.time[k])
            arrays[f"{k}_mask"] = np.asarray(snap.mask[k], dtype=bool)
            arrays[f"{k}_observed"] = np.asarray(snap.observed[k], dtype=bool)
            arrays[f"{k}_bands"] = np.asarray(snap.bands[k], dtype=object)
        arrays["metadata"] = np.asarray(
            json.dumps(
                {
                    "geo": _jsonable(snap.geo),
                    "time_align": _jsonable(snap.time_align),
                    "bands": snap.bands,
                    "nodata": {k: _jsonable(v) for k, v in snap.nodata.items()},
                },
                indent=2,
            )
        )
        (np.savez_compressed if compress else np.savez)(str(path), **arrays)
        logger.info("Materialised multimodal sample: %s", path)
        return path

    def to_npy(self, directory: str | Path, prefix: str = "sample") -> dict[str, Path]:
        """Materialise each modality tensor to its own ``.npy``.

        Returns ``{name: path}``. Metadata is written alongside as
        ``{prefix}_metadata.json`` — an ``.npy`` cannot carry it.
        """
        import json

        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        snap = self.to_numpy()
        written: dict[str, Path] = {}
        for k, arr in snap.data.items():
            for name, value in (
                (k, arr),
                (f"{k}_time", np.asarray(snap.time[k])),
                (f"{k}_mask", np.asarray(snap.mask[k], dtype=bool)),
                (f"{k}_observed", np.asarray(snap.observed[k], dtype=bool)),
            ):
                p = directory / f"{prefix}_{name}.npy"
                np.save(str(p), value)
                written[name] = p
        meta = directory / f"{prefix}_metadata.json"
        meta.write_text(
            json.dumps(
                {
                    "geo": _jsonable(snap.geo),
                    "time_align": _jsonable(snap.time_align),
                    "bands": snap.bands,
                    "nodata": {k: _jsonable(v) for k, v in snap.nodata.items()},
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        written["metadata"] = meta
        return written

    def describe(self) -> str:
        """One-paragraph human summary, for logs and notebooks."""
        lines = [
            f"MultiModalSample tile={self.geo.get('tile_id')} "
            f"shape={tuple(self.geo.get('shape', ()))} crs={self.geo.get('crs')}",
            f"  time_align: {self.time_align.get('mode')} "
            f"(tolerance={self.time_align.get('tolerance')})",
        ]
        for k in sorted(self.data):
            arr = self.data[k]
            shape = tuple(getattr(arr, "shape", ()))
            n_obs = int(np.sum(self.observed[k])) if k in self.observed else -1
            lines.append(
                f"  {k}: shape={shape} bands={self.bands.get(k)} "
                f"observed={n_obs}/{shape[0] if shape else 0} "
                f"nodata={self.nodata.get(k)}"
            )
        if self.geo.get("subpixel_shift_m") not in (None, [0.0, 0.0]):
            lines.append(
                f"  WARNING residual registration shift (m): "
                f"{self.geo['subpixel_shift_m']}"
            )
        return "\n".join(lines)


def _jsonable(value: Any) -> Any:
    """Best-effort conversion of numpy/pandas scalars for JSON serialisation."""
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        return float(value)
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if isinstance(value, np.ndarray):
        return [_jsonable(v) for v in value.tolist()]
    if isinstance(value, (pd.Timestamp, np.datetime64)):
        return str(pd.Timestamp(value))
    return value


# ---------------------------------------------------------------------------
# Temporal alignment
# ---------------------------------------------------------------------------

def _to_datetime64(values: Any) -> np.ndarray:
    arr = np.asarray(values)
    if arr.size == 0:
        return arr.astype("datetime64[ns]")
    if np.issubdtype(arr.dtype, np.datetime64):
        return arr.astype("datetime64[ns]")
    if np.issubdtype(arr.dtype, np.integer):
        return arr.astype("datetime64[ns]")
    return pd.to_datetime(arr).values.astype("datetime64[ns]")


def _match_nearest(
    source: np.ndarray, target: np.ndarray, tolerance_ns: int
) -> np.ndarray:
    """Index into ``source`` of the nearest entry to each ``target`` step.

    Returns ``-1`` where no source entry lies within ``tolerance_ns``. Ties break
    towards the earlier source observation so the mapping is deterministic and
    reproducible across runs and platforms.
    """
    out = np.full(target.shape[0], -1, dtype=np.int64)
    if source.size == 0 or target.size == 0:
        return out
    src = source.astype("datetime64[ns]").astype("int64")
    tgt = target.astype("datetime64[ns]").astype("int64")
    order = np.argsort(src, kind="stable")
    src_sorted = src[order]
    pos = np.searchsorted(src_sorted, tgt)
    for i, (t, p) in enumerate(zip(tgt, pos)):
        best_idx, best_dist = -1, None
        for cand in (p - 1, p):
            if 0 <= cand < src_sorted.size:
                d = abs(int(src_sorted[cand]) - int(t))
                # strict '<' keeps the earlier candidate on a tie
                if best_dist is None or d < best_dist:
                    best_dist, best_idx = d, int(order[cand])
        if best_idx >= 0 and best_dist is not None and best_dist <= tolerance_ns:
            out[i] = best_idx
    return out


def _cluster_union(axes: list[np.ndarray], tolerance_ns: int) -> np.ndarray:
    """Union of several time axes, collapsing steps closer than the tolerance.

    Each cluster is represented by its **earliest** member, which makes the
    result deterministic and independent of the order the axes were supplied in.
    """
    all_t = np.concatenate([a.astype("datetime64[ns]") for a in axes if a.size]) if axes else None
    if all_t is None or all_t.size == 0:
        return np.array([], dtype="datetime64[ns]")
    vals = np.unique(all_t.astype("int64"))
    if tolerance_ns <= 0:
        return vals.astype("datetime64[ns]")
    keep = [vals[0]]
    for v in vals[1:]:
        if v - keep[-1] > tolerance_ns:
            keep.append(v)
    return np.asarray(keep, dtype="int64").astype("datetime64[ns]")


def _month_axis(t0: pd.Timestamp, t1: pd.Timestamp) -> np.ndarray:
    """Month-start axis covering ``[t0, t1]`` inclusive."""
    start = pd.Timestamp(year=t0.year, month=t0.month, day=1)
    end = pd.Timestamp(year=t1.year, month=t1.month, day=1)
    return pd.date_range(start, end, freq="MS").values.astype("datetime64[ns]")


def _monthly_indices(
    times: np.ndarray, months: np.ndarray, reducer: str
) -> np.ndarray:
    """For each month, the index of the observation representing it (or ``-1``).

    Pure selection: ``"first"`` / ``"last"`` take the earliest / latest
    observation in the month, ``"nearest_mid"`` the one closest to the 15th. No
    values are combined.
    """
    if reducer not in MONTHLY_REDUCERS:
        raise TemporalAlignmentError(
            f"unknown monthly_reducer {reducer!r}; expected one of {MONTHLY_REDUCERS}"
        )
    out = np.full(months.shape[0], -1, dtype=np.int64)
    if times.size == 0:
        return out
    ts = pd.DatetimeIndex(pd.to_datetime(times))
    keys = ts.to_period("M")
    for i, m in enumerate(months):
        mp = pd.Timestamp(m).to_period("M")
        idx = np.flatnonzero(keys == mp)
        if idx.size == 0:
            continue
        if reducer == "first":
            out[i] = int(idx[0])
        elif reducer == "last":
            out[i] = int(idx[-1])
        else:
            mid = pd.Timestamp(m) + pd.Timedelta(days=14)
            deltas = np.abs(
                (ts[idx].values.astype("datetime64[ns]").astype("int64")
                 - np.datetime64(mid, "ns").astype("int64"))
            )
            out[i] = int(idx[int(np.argmin(deltas))])
    return out


@dataclass
class _AlignedAxis:
    """Internal: a target axis plus each modality's index mapping onto it."""

    axis: np.ndarray
    indices: dict[str, np.ndarray]
    mode: str
    tolerance: str | None
    reducer: str | None = None
    reference: str | None = None
    shared: bool = True


def plan_time_alignment(
    times: dict[str, np.ndarray],
    mode: TimeAlignMode = "none",
    time_tolerance: Any = None,
    monthly_reducer: str = "nearest_mid",
    reference_source: str | None = None,
    time_range: tuple[Any, Any] | None = None,
) -> _AlignedAxis:
    """Decide the shared time axis and each modality's mapping onto it.

    Pure index arithmetic — no pixels are touched, so an alignment can be
    inspected or asserted in a test without any I/O.

    Args:
        times: ``{modality_key: native datetime64 axis}``.
        mode: see :data:`TIME_ALIGN_MODES`.
        time_tolerance: matching window for ``intersection`` / ``union`` /
            ``reference``; anything ``pd.Timedelta`` accepts (``"5D"``,
            ``"36h"``, …). ``None`` means exact matching.
        monthly_reducer: see :data:`MONTHLY_REDUCERS`.
        reference_source: required for ``mode="reference"``.
        time_range: ``(start, end)`` used to build the ``monthly`` calendar; when
            omitted the observed extent is used.

    Raises:
        TemporalAlignmentError: for an unknown mode, a missing/unknown
            ``reference_source``, or a ``monthly`` request with no derivable
            range.
    """
    if mode not in TIME_ALIGN_MODES:
        raise TemporalAlignmentError(
            f"unknown time_align mode {mode!r}; expected one of {TIME_ALIGN_MODES}"
        )

    axes = {k: _to_datetime64(v) for k, v in times.items()}
    tol_ns = (
        int(pd.Timedelta(time_tolerance).value) if time_tolerance is not None else 0
    )
    tol_str = str(pd.Timedelta(time_tolerance)) if time_tolerance is not None else None

    if mode == "none":
        return _AlignedAxis(
            axis=np.array([], dtype="datetime64[ns]"),
            indices={k: np.arange(v.size, dtype=np.int64) for k, v in axes.items()},
            mode=mode, tolerance=tol_str, shared=False,
        )

    if mode == "monthly":
        if time_range is not None and time_range[0] is not None and time_range[1] is not None:
            t0, t1 = pd.Timestamp(time_range[0]), pd.Timestamp(time_range[1])
        else:
            present = [a for a in axes.values() if a.size]
            if not present:
                raise TemporalAlignmentError(
                    "time_align='monthly' needs either a time range or at least "
                    "one modality with observations."
                )
            allt = np.concatenate(present)
            t0, t1 = pd.Timestamp(allt.min()), pd.Timestamp(allt.max())
        months = _month_axis(t0, t1)
        return _AlignedAxis(
            axis=months,
            indices={
                k: _monthly_indices(v, months, monthly_reducer) for k, v in axes.items()
            },
            mode=mode, tolerance=tol_str, reducer=monthly_reducer,
        )

    if mode == "reference":
        if reference_source is None:
            raise TemporalAlignmentError(
                "time_align='reference' requires reference_source=<modality key>"
            )
        ref = reference_source.lower()
        if ref not in axes:
            raise TemporalAlignmentError(
                f"reference_source {reference_source!r} is not one of {sorted(axes)}"
            )
        target = axes[ref]
        indices = {
            k: (
                np.arange(target.size, dtype=np.int64) if k == ref
                else _match_nearest(v, target, tol_ns)
            )
            for k, v in axes.items()
        }
        return _AlignedAxis(
            axis=target, indices=indices, mode=mode, tolerance=tol_str, reference=ref,
        )

    if mode == "union":
        target = _cluster_union(list(axes.values()), tol_ns)
        return _AlignedAxis(
            axis=target,
            indices={k: _match_nearest(v, target, tol_ns) for k, v in axes.items()},
            mode=mode, tolerance=tol_str,
        )

    # intersection: start from the reference (or first) axis and keep only the
    # steps every modality can match.
    ref = (reference_source or sorted(axes)[0]).lower()
    if ref not in axes:
        raise TemporalAlignmentError(
            f"reference_source {reference_source!r} is not one of {sorted(axes)}"
        )
    candidate = axes[ref]
    matched = {k: _match_nearest(v, candidate, tol_ns) for k, v in axes.items()}
    keep = np.ones(candidate.size, dtype=bool)
    for idx in matched.values():
        keep &= idx >= 0
    target = candidate[keep]
    return _AlignedAxis(
        axis=target,
        indices={k: idx[keep] for k, idx in matched.items()},
        mode="intersection", tolerance=tol_str, reference=ref,
    )


# ---------------------------------------------------------------------------
# The cube
# ---------------------------------------------------------------------------

class MultiModalCube:
    """Virtual joined view over several independent GRiTS cubes.

    Args:
        roots: ``{source_tag: dataset_root}``, e.g.
            ``{"S1": "/data/s1", "HLS": "/data/hls"}``.
        modalities: ``{source_tag: ModalitySpec}``. Defaults to S1 ``smonthly``
            plus HLS ``hls_scenes``; a spec is auto-derived for any root not
            listed.
        align_policy: spatial policy, see
            :data:`~hlsgrits.grid_align.AlignPolicy`. ``"strict"`` (default)
            refuses sub-pixel-offset grids; ``"snap"`` accepts a whole-pixel
            approximation and reports the residual.
        reference_source: which modality's grid defines the output registration.
            Defaults to ``"S1"`` when present (S1's grid is the superset), else
            the first source.
        chunks: dask chunking for lazy reads.
        store_factory: forwarded to the underlying resolvers.
    """

    def __init__(
        self,
        roots: dict[str, str | Path],
        modalities: dict[str, ModalitySpec] | None = None,
        align_policy: AlignPolicy = "strict",
        reference_source: str | None = None,
        chunks: dict[str, int] | None = None,
        store_factory: Any = None,
    ) -> None:
        self.multi = MultiSourceResolver(roots, store_factory=store_factory)
        self.align_policy: AlignPolicy = align_policy
        self.chunks = dict(DEFAULT_CHUNKS) if chunks is None else chunks

        specs = dict(modalities) if modalities else {}
        for tag in self.multi.sources:
            if tag not in specs:
                specs[tag] = DEFAULT_MODALITIES.get(tag, ModalitySpec(source=tag))
        self.modalities: dict[str, ModalitySpec] = {
            tag: spec for tag, spec in specs.items() if tag in self.multi.resolvers
        }
        if not self.modalities:
            raise ValueError("no modality matches the configured roots")

        ref = (reference_source or (SOURCE_S1 if SOURCE_S1 in self.modalities else None))
        self.reference_source = (
            str(ref).upper() if ref in self.modalities else sorted(self.modalities)[0]
        )

    # -- introspection ------------------------------------------------------

    @property
    def sources(self) -> list[str]:
        return sorted(self.modalities)

    def common_tiles(self) -> list[str]:
        """Tiles available in every configured root."""
        return self.multi.common_tiles()

    def grid_specs(self, tile_id: str) -> dict[str, GridSpec]:
        """Representative grid per source for a tile."""
        return self.multi.grid_specs(
            tile_id,
            product_types={t: s.product_type for t, s in self.modalities.items()},
        )

    def alignment_report(self, tile_id: str) -> dict:
        """Pairwise grid verdict for a tile — no pixels read.

        Call this before a batch run: it tells you, per tile, whether the sources
        are lattice-compatible and therefore whether ``align_policy="strict"``
        will succeed.
        """
        return self.multi.alignment_report(
            tile_id,
            product_types={t: s.product_type for t, s in self.modalities.items()},
        )

    # -- loading ------------------------------------------------------------

    def load(
        self,
        tile_id: str,
        time: tuple[Any, Any] | None = None,
        window: Any = None,
        bbox: tuple[float, float, float, float] | None = None,
        crs_bounds: tuple[float, float, float, float] | None = None,
        bands: dict[str, Sequence[str]] | None = None,
        time_align: TimeAlignMode = "none",
        time_tolerance: Any = None,
        monthly_reducer: str = "nearest_mid",
        reference_source: str | None = None,
        dim_order: tuple[str, ...] = MODEL_DIM_ORDER,
        as_numpy: bool = False,
        chunks: dict[str, int] | None = None,
    ) -> MultiModalSample:
        """Load spatially aligned per-modality time series for one window.

        Args:
            tile_id: MGRS tile present in every root.
            time: ``(start, end)`` inclusive.
            window: read window **in the reference modality's pixel indices**,
                as ``(row_off, col_off, height, width)``. Each modality's own
                window is derived from it by exact integer offset.
            bbox: WGS84 ROI, used when ``window`` is not given.
            crs_bounds: ROI already in the tile CRS; takes precedence over
                ``bbox``.
            bands: ``{modality_key: [band names]}`` overriding the specs.
            time_align: see :data:`TIME_ALIGN_MODES`.
            time_tolerance: matching window for the tolerance-based modes.
            monthly_reducer: see :data:`MONTHLY_REDUCERS`.
            reference_source: override the reference modality for this call.
            dim_order: output dimension order.
            as_numpy: compute to NumPy before returning (default lazy).
            chunks: dask chunking override.

        Returns:
            :class:`MultiModalSample`.

        Raises:
            GridMismatchError: grids are not alignable under ``align_policy``.
            TemporalAlignmentError: the temporal request is not satisfiable.
            ValueError: a source has no record for this tile/time.
        """
        ref_tag = str(reference_source or self.reference_source).upper()
        if ref_tag not in self.modalities:
            raise ValueError(
                f"reference_source {ref_tag!r} is not configured; "
                f"available: {self.sources}"
            )

        # 1. one representative record per modality (defines its grid) ---------
        records: dict[str, pd.Series] = {}
        for tag, spec in self.modalities.items():
            res = self.multi.resolver(tag)
            df = res.query(
                tile_id=tile_id,
                product_type=spec.product_type,
                direction=spec.direction,
            )
            if df.empty:
                raise ValueError(
                    f"source {tag!r} has no {spec.product_type!r} record for tile "
                    f"{tile_id!r} in {res.root}"
                )
            records[tag] = df.iloc[0]

        grids = {tag: GridSpec.from_record(rec) for tag, rec in records.items()}
        ref_grid = grids[ref_tag]

        # 2. reference window -------------------------------------------------
        ref_window = normalise_window(window)
        if ref_window is None:
            bounds = crs_bounds
            if bounds is None and bbox is not None:
                from hlsgrits.resolver import _reproject_bbox

                bounds = _reproject_bbox(bbox, ref_grid.crs)
            ref_window = (
                window_from_bounds(ref_grid, bounds, clip=True)
                if bounds is not None
                else Window(0, 0, ref_grid.height, ref_grid.width)
            )
        else:
            ref_window = ref_window.clip_to(ref_grid)
        if ref_window.is_empty():
            raise ValueError(
                f"requested window/ROI does not intersect tile {tile_id} on the "
                f"reference grid ({ref_grid})"
            )

        # 3. spatial alignment: the reference window on every modality's grid --
        roi_bounds = window_bounds(ref_grid, ref_window)
        windows: dict[str, Window] = {}
        alignments: dict[str, AlignedWindows] = {}
        subpixel = (0.0, 0.0)
        for tag, grid in grids.items():
            if tag == ref_tag:
                continue
            aw = intersect_windows(
                ref_grid, grid, bounds=roi_bounds, policy=self.align_policy,
                label_a=f"{ref_tag} {tile_id}", label_b=f"{tag} {tile_id}",
            )
            if aw.is_empty():
                raise ValueError(
                    f"requested window does not intersect {tag} coverage of tile "
                    f"{tile_id}; {aw.comparison.report()}"
                )
            alignments[tag] = aw
            windows[tag] = aw.window_b
            if any(abs(v) > 0 for v in aw.subpixel_shift_m):
                subpixel = aw.subpixel_shift_m

        # Every modality must end up with the same pixel shape. Intersecting the
        # reference window against each secondary grid can shrink it, so take the
        # tightest result and re-derive the others from it.
        if alignments:
            tight = min(alignments.values(), key=lambda a: a.shape[0] * a.shape[1])
            if tight.shape != ref_window.shape:
                ref_window = tight.window_a
                roi_bounds = window_bounds(ref_grid, ref_window)
                for tag, grid in grids.items():
                    if tag == ref_tag:
                        continue
                    aw = intersect_windows(
                        ref_grid, grid, bounds=roi_bounds, policy=self.align_policy,
                        label_a=f"{ref_tag} {tile_id}", label_b=f"{tag} {tile_id}",
                    )
                    alignments[tag] = aw
                    windows[tag] = aw.window_b
        windows[ref_tag] = ref_window

        # 4. lazy per-modality load, each on its own window -------------------
        arrays: dict[str, Any] = {}
        band_names: dict[str, list[str]] = {}
        native_times: dict[str, np.ndarray] = {}
        for tag, spec in self.modalities.items():
            res = self.multi.resolver(tag)
            sel = None
            if bands and spec.key in bands:
                sel = list(bands[spec.key])
            elif bands and tag in bands:
                sel = list(bands[tag])
            elif spec.bands:
                sel = list(spec.bands)
            da = res._load_one(
                records[tag],
                CubeRequest(
                    source=tag,
                    product_type=spec.product_type,
                    tile_id=tile_id,
                    time=time,
                    bands=sel,
                    window=windows[tag],
                    dim_order=dim_order,
                    chunks=dict(self.chunks) if chunks is None else chunks,
                    direction=spec.direction,
                ),
            )
            arrays[spec.key] = da
            band_names[spec.key] = [str(b) for b in da["band"].values]
            native_times[spec.key] = _to_datetime64(
                da["time"].values if "time" in da.coords else []
            )

        # 5. temporal alignment (named, selection-only) -----------------------
        plan = plan_time_alignment(
            native_times,
            mode=time_align,
            time_tolerance=time_tolerance,
            monthly_reducer=monthly_reducer,
            reference_source=(
                self.modalities[ref_tag].key if time_align in ("reference", "intersection")
                else None
            ),
            time_range=time,
        )

        data: dict[str, Any] = {}
        times: dict[str, np.ndarray] = {}
        observed: dict[str, np.ndarray] = {}
        nodata: dict[str, Any] = {}
        for key, da in arrays.items():
            fill = _fill_for(da, band_names[key])
            nodata[key] = fill
            idx = plan.indices[key]
            if plan.shared:
                aligned, obs = _take_time(da, idx, plan.axis, fill)
                data[key] = aligned
                times[key] = plan.axis
                observed[key] = obs
            else:
                data[key] = da
                times[key] = native_times[key]
                observed[key] = np.ones(native_times[key].size, dtype=bool)

        # 6. masks -------------------------------------------------------------
        masks: dict[str, Any] = {}
        for key, da in data.items():
            masks[key] = _valid_mask(da, band_names[key], observed[key])

        geo = {
            "tile_id": str(tile_id),
            "crs": str(ref_grid.crs),
            "epsg": ref_grid.epsg,
            "bounds": [float(v) for v in roi_bounds],
            "resolution": [ref_grid.res_x, ref_grid.res_y],
            "shape": [int(ref_window.height), int(ref_window.width)],
            "reference_source": ref_tag,
            "align_policy": str(self.align_policy),
            "subpixel_shift_m": [float(subpixel[0]), float(subpixel[1])],
            "windows": {
                self.modalities[t].key: {
                    "row_off": w.row_off, "col_off": w.col_off,
                    "height": w.height, "width": w.width,
                }
                for t, w in windows.items()
            },
            "grids": {
                self.modalities[t].key: {
                    "crs": str(g.crs), "width": g.width, "height": g.height,
                    "origin": [g.origin_x, g.origin_y],
                    "grid_id": records[t].get("grid_id"),
                    "grid_name": records[t].get("grid_name"),
                }
                for t, g in grids.items()
            },
            "lattice_compatible": {
                self.modalities[t].key: bool(a.comparison.lattice_compatible)
                for t, a in alignments.items()
            },
        }
        align_meta = {
            "mode": plan.mode,
            "tolerance": plan.tolerance,
            "monthly_reducer": plan.reducer,
            "reference": plan.reference,
            "shared_axis": (
                [str(pd.Timestamp(t)) for t in plan.axis] if plan.shared else None
            ),
        }

        sample = MultiModalSample(
            data=data, time=times, observed=observed, mask=masks,
            bands=band_names, nodata=nodata, geo=geo, time_align=align_meta,
        )
        return sample.to_numpy() if as_numpy else sample

    # -- batch --------------------------------------------------------------

    def iter_windows(
        self,
        tile_id: str,
        patch_size: int | tuple[int, int] = 256,
        stride: int | tuple[int, int] | None = None,
        drop_partial: bool = True,
    ):
        """Yield reference-grid windows tiling a tile — metadata only, no I/O.

        Combine with :meth:`load` to build a patch dataset without ever holding a
        whole tile in memory.
        """
        grids = self.grid_specs(tile_id)
        ref = grids.get(self.reference_source) or next(iter(grids.values()))
        ph, pw = (
            (int(patch_size), int(patch_size))
            if isinstance(patch_size, (int, float))
            else (int(patch_size[0]), int(patch_size[1]))
        )
        sy, sx = (ph, pw) if stride is None else (
            (int(stride), int(stride))
            if isinstance(stride, (int, float))
            else (int(stride[0]), int(stride[1]))
        )
        rows = list(range(0, max(ref.height - ph, 0) + 1, sy))
        cols = list(range(0, max(ref.width - pw, 0) + 1, sx))
        if not drop_partial:
            if rows and rows[-1] != ref.height - ph and ref.height - ph > 0:
                rows.append(ref.height - ph)
            if cols and cols[-1] != ref.width - pw and ref.width - pw > 0:
                cols.append(ref.width - pw)
        for r in rows:
            for c in cols:
                yield Window(r, c, ph, pw)

    def materialize_patches(
        self,
        tile_id: str,
        out_dir: str | Path,
        time: tuple[Any, Any] | None = None,
        patch_size: int | tuple[int, int] = 256,
        stride: int | tuple[int, int] | None = None,
        limit: int | None = None,
        compress: bool = True,
        **load_kwargs: Any,
    ) -> list[Path]:
        """Optionally write selected windows as ``.npz`` samples.

        Materialisation is always opt-in: it exists for cases where a training
        cluster cannot see the cube, and it writes *samples*, never a duplicated
        cube. ``limit`` caps how many windows are written.
        """
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        written: list[Path] = []
        for i, win in enumerate(self.iter_windows(tile_id, patch_size, stride)):
            if limit is not None and i >= limit:
                break
            sample = self.load(tile_id=tile_id, time=time, window=win, **load_kwargs)
            path = out_dir / (
                f"{tile_id}_r{win.row_off:05d}_c{win.col_off:05d}"
                f"_{win.height}x{win.width}.npz"
            )
            written.append(sample.to_npz(path, compress=compress))
        logger.info("Materialised %d patches for %s -> %s", len(written), tile_id, out_dir)
        return written

    def close(self) -> None:
        self.multi.close()


# ---------------------------------------------------------------------------
# array helpers
# ---------------------------------------------------------------------------

def _fill_for(da: Any, bands: Sequence[str]) -> Any:
    """The NoData value for a stacked ``(time, band, y, x)`` array.

    Stacking bands of mixed dtype promotes to one common dtype (e.g. ``uint8``
    QA plus ``float32`` reflectance -> ``float32``), so the fill is chosen from
    the *stacked* dtype rather than per band. Integer QA values survive the
    promotion exactly, and the mask records which pixels are fill.
    """
    dtype = getattr(da, "dtype", None)
    if dtype is None:
        return float("nan")
    name = str(getattr(dtype, "name", dtype))
    if name.startswith("float"):
        return float("nan")
    single = bands[0] if len(bands) == 1 else None
    return nodata_for(dtype, single)


def _take_time(da: Any, idx: np.ndarray, axis: np.ndarray, fill: Any) -> tuple[Any, np.ndarray]:
    """Select time steps by index onto a target axis, filling gaps with ``fill``.

    ``idx[i] == -1`` marks a target step with no source observation; that step is
    filled and flagged in the returned ``observed`` array. Selection only — the
    values of matched steps are the stored values, untouched.
    """
    import xarray as xr

    observed = idx >= 0
    if axis.size == 0:
        empty = da.isel(time=slice(0, 0))
        return empty.assign_coords(time=axis), observed

    safe = np.where(observed, idx, 0)
    if da.sizes.get("time", 0) == 0:
        # No source observations at all: fabricate an all-fill array of the right
        # shape so the tensor still has the requested time length.
        template = da.isel(time=slice(0, 0))
        shape = (axis.size,) + tuple(
            template.sizes[d] for d in template.dims if d != "time"
        )
        arr = xr.DataArray(
            np.full(shape, fill, dtype=da.dtype),
            dims=("time",) + tuple(d for d in template.dims if d != "time"),
            coords={
                "time": axis,
                **{
                    k: v for k, v in template.coords.items()
                    if k != "time" and "time" not in v.dims
                },
            },
            attrs=dict(da.attrs),
        )
        return arr, observed

    out = da.isel(time=safe).assign_coords(time=axis)
    if not observed.all():
        keep = xr.DataArray(observed, dims=["time"], coords={"time": axis})
        out = out.where(keep, other=fill)
        if str(da.dtype) != str(out.dtype):
            out = out.astype(da.dtype)
    return out, observed


def _valid_mask(da: Any, bands: Sequence[str], observed: np.ndarray) -> Any:
    """``(time, y, x)`` mask, ``True`` where every band is valid data.

    Combines two notions of "missing": a pixel equal to its band's declared
    NoData, and a whole time step with no observation (``observed[t] is False``),
    which is masked out entirely.
    """
    import xarray as xr

    parts = []
    for name in bands:
        sub = da.sel(band=name)
        nd = nodata_for(sub.dtype, str(name))
        parts.append(
            sub.notnull() if isinstance(nd, float) and np.isnan(nd) else sub != nd
        )
    mask = parts[0]
    for p in parts[1:]:
        mask = mask & p
    if "band" in mask.dims:
        mask = mask.isel(band=0, drop=True)

    if observed.size and not observed.all() and "time" in mask.dims:
        obs = xr.DataArray(
            np.asarray(observed, dtype=bool), dims=["time"],
            coords={"time": mask["time"]},
        )
        mask = mask & obs
    return mask.rename("valid_mask")

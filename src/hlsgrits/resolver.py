"""
resolver.py
===========
Catalog-driven discovery and lazy, windowed loading of GRiTS data cubes.

:class:`CubeResolver` works against **any** dataset root that conforms to the
interop contract in :mod:`hlsgrits.cube_contract` — an HLS-GRiTS root or an
S1-GRiTS root, unchanged, with no import from the ``s1grits`` package. That is
the whole point of the contract: one resolver, two independent repositories.

:class:`MultiSourceResolver` fans the same request out across several roots and
is what :mod:`hlsgrits.multimodal` builds the dual-modality view on.

Scope
-----
In scope: catalog querying, grid identity, lazy asset opening, band selection in
a deterministic order, integer spatial windowing, chunked reads, dimension-order
control, NoData/valid-mask derivation.

Deliberately **out** of scope: temporal resampling and cross-source time
alignment (that is an explicit, named policy — see
:mod:`hlsgrits.multimodal`), band arithmetic, and any form of implicit
reprojection or resampling (see :mod:`hlsgrits.grid_align`).

The API mirrors S1-GRiTS's ``CubeResolver`` (``catalog``, ``query``,
``get_aligned_products``, ``open``, ``open_stack``, ``close``) so existing S1
call sites keep working when pointed at this class, and adds the request-shaped
entry points ``load`` / ``load_timeseries``.

Usage
-----
    from hlsgrits.resolver import CubeResolver, CubeRequest

    r = CubeResolver("/data/hls_cube")
    df = r.query(tile_id="46SEG", product_type="hls_scenes")

    da = r.load_timeseries(
        tile_id="46SEG", product_type="hls_scenes",
        time=("2024-01-01", "2024-12-31"),
        bands=["Red", "NIR"],
        window=(1000, 1000, 512, 512),      # row_off, col_off, h, w
    )                                        # -> (time, band, y, x), lazy
"""

from __future__ import annotations

import json as _json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

import numpy as np
import pandas as pd

from hlsgrits.cube_contract import (
    HLS_PRODUCT_MONTHLY,
    HLS_PRODUCT_SCENES,
    MODEL_DIM_ORDER,
    SOURCE_HLS,
    SOURCE_S1,
    GridSpec,
    canonical_band_order,
    canonical_product_type,
    hls_legacy_product_type,
    infer_data_source,
    nodata_for,
)
from hlsgrits.grid_align import Window, window_from_bounds
from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)

__all__ = [
    "CubeRequest", "CubeResolver", "MultiSourceResolver",
    "DEFAULT_CHUNKS", "normalise_window",
]

#: Default dask chunking for lazy reads: **the store's own on-disk chunking**.
#:
#: An empty dict tells xarray to use each variable's encoded chunk sizes. That is
#: deliberate, not laziness. Imposing dask chunks larger than the on-disk chunks
#: coalesces several stored chunks into one dask block, and a windowed read then
#: has to fetch every stored chunk backing that block — measurable read
#: amplification for exactly the access pattern this layer exists to make cheap.
#: The contract already writes one time step per chunk and modest spatial chunks,
#: so following the store is both the fastest and the least surprising default.
#: Callers who want coarser blocks can always pass ``chunks=`` explicitly.
DEFAULT_CHUNKS: dict[str, int] = {}


def normalise_window(window: Any) -> Window | None:
    """Coerce the several convenient window spellings into a :class:`Window`.

    Accepts a :class:`~hlsgrits.grid_align.Window`, a
    ``(row_off, col_off, height, width)`` sequence, or a mapping with those
    keys. ``None`` passes through.
    """
    if window is None or isinstance(window, Window):
        return window
    if isinstance(window, dict):
        return Window(
            int(window["row_off"]), int(window["col_off"]),
            int(window["height"]), int(window["width"]),
        )
    seq = list(window)
    if len(seq) != 4:
        raise ValueError(
            f"window must be (row_off, col_off, height, width); got {window!r}"
        )
    return Window(int(seq[0]), int(seq[1]), int(seq[2]), int(seq[3]))


# ---------------------------------------------------------------------------
# Request
# ---------------------------------------------------------------------------

@dataclass
class CubeRequest:
    """A source-agnostic cube request.

    The same request object is valid against an HLS root and an S1 root, which
    is what lets :class:`MultiSourceResolver` and the multimodal loader treat the
    two symmetrically.

    Attributes:
        source: ``"HLS"`` / ``"S1"``, or ``None`` for any.
        product_type: e.g. ``"hls_scenes"``, ``"scenes"``, ``"smonthly"``.
            HLS legacy spellings (``"scenes"``, ``"monthly"``) are mapped to
            their contract values when the resolver's source is HLS.
        tile_id: MGRS tile id.
        time: ``(start, end)`` inclusive; either bound may be ``None``.
        bands: band names to stack, in the order given. ``None`` means every
            data band in canonical order. Selection is always **by name**, so it
            is robust to band-count changes between products.
        window: integer read window in the *product's own* pixel indices.
        bbox: WGS84 ``(min_lon, min_lat, max_lon, max_lat)`` region of interest;
            reprojected to the product CRS and snapped outwards to whole pixels.
        crs_bounds: ROI already in the product CRS, ``(min_x, min_y, max_x,
            max_y)``. Takes precedence over ``bbox``.
        dim_order: output dimension order; defaults to ``("time","band","y","x")``.
        chunks: dask chunking, or ``None`` to load eagerly.
        direction: S1 flight direction filter (ignored by HLS products).
        collection_id: exact collection filter.
    """

    source: str | None = None
    product_type: str | None = None
    tile_id: str | None = None
    time: tuple[Any, Any] | None = None
    bands: Sequence[str] | None = None
    window: Any = None
    bbox: tuple[float, float, float, float] | None = None
    crs_bounds: tuple[float, float, float, float] | None = None
    dim_order: tuple[str, ...] = MODEL_DIM_ORDER
    chunks: dict[str, int] | None = field(default_factory=lambda: dict(DEFAULT_CHUNKS))
    direction: str | None = None
    collection_id: str | None = None

    def time_bounds(self) -> tuple[pd.Timestamp | None, pd.Timestamp | None]:
        """``time`` as tz-naive UTC Timestamps (either may be ``None``)."""
        return _as_time_range(self.time)


def _as_time_range(time: Any) -> tuple[pd.Timestamp | None, pd.Timestamp | None]:
    """Normalise a time spec to tz-naive UTC ``(start, end)``.

    Zarr time axes are tz-naive UTC by contract, so bounds are stripped of any
    timezone after conversion — comparing tz-aware bounds against a tz-naive
    axis is a hard error in pandas, and silently dropping the tz would be wrong
    for non-UTC inputs.
    """
    if time is None:
        return None, None
    if isinstance(time, (str, bytes)) or not isinstance(time, Sequence):
        t0 = pd.Timestamp(time)
        return (t0.tz_localize(None) if t0.tzinfo else t0), None
    t0, t1 = time

    def _norm(v: Any) -> pd.Timestamp | None:
        if v is None:
            return None
        ts = pd.Timestamp(v)
        return ts.tz_convert("UTC").tz_localize(None) if ts.tzinfo else ts

    return _norm(t0), _norm(t1)


# ---------------------------------------------------------------------------
# Resolver
# ---------------------------------------------------------------------------

class CubeResolver:
    """Query a dataset root's catalog and open its Zarr assets lazily.

    Args:
        output_dir: Dataset root containing ``catalog.parquet``.
        source: Optional source tag override (``"HLS"`` / ``"S1"``). When
            omitted it is inferred per record from ``data_source`` /
            ``collection_id`` / ``product_type``, so an untouched S1-GRiTS root
            resolves correctly.
        store_factory: Optional ``callable(path) -> zarr store``. When given, it
            is used instead of passing the path to ``xr.open_zarr``. This is the
            hook for alternative stores (fsspec/S3) and for instrumenting chunk
            reads in tests.
        schema_version: Required catalog schema version.
    """

    def __init__(
        self,
        output_dir: str | Path,
        source: str | None = None,
        store_factory: Any = None,
        schema_version: int | None = None,
    ) -> None:
        self.root = Path(output_dir)
        self.source = str(source).upper() if source else None
        self._store_factory = store_factory
        self._schema_version = schema_version
        self._df: pd.DataFrame | None = None

    # -- catalog ------------------------------------------------------------

    @property
    def catalog(self) -> pd.DataFrame:
        """The root's complete, schema-compatible, grid-bearing records."""
        if self._df is None:
            self._load()
        assert self._df is not None
        return self._df

    def _load(self) -> None:
        path = self.root / "catalog.parquet"
        if not path.exists():
            raise FileNotFoundError(
                f"catalog.parquet not found at {self.root}. Build it with "
                f"'hlsgrits catalog resync --output-dir {self.root}'."
            )
        from hlsgrits.canonical_catalog import SCHEMA_VERSION, filter_complete_records

        df = pd.read_parquet(path)
        df = filter_complete_records(
            df,
            schema_version=(
                self._schema_version if self._schema_version is not None
                else SCHEMA_VERSION
            ),
            require_grid=True,
        )
        if "data_source" not in df.columns:
            df["data_source"] = None
        # Fill the source tag for roots written before the column existed
        # (every current S1-GRiTS catalog) so cross-source queries work.
        missing = df["data_source"].isna()
        if missing.any():
            df.loc[missing, "data_source"] = [
                self.source or infer_data_source(row) for _, row in df[missing].iterrows()
            ]
        self._df = df.reset_index(drop=True)
        logger.info("Loaded %d complete records from %s", len(self._df), path)

    def close(self) -> None:
        """Release the cached catalog DataFrame."""
        self._df = None

    # -- query --------------------------------------------------------------

    def query(
        self,
        tile_id: str | Iterable[str] | None = None,
        product_type: str | Iterable[str] | None = None,
        direction: str | None = None,
        time_start: Any = None,
        time_end: Any = None,
        source: str | None = None,
        collection_id: str | None = None,
        bands: Sequence[str] | None = None,
    ) -> pd.DataFrame:
        """Filter the catalog.

        Signature-compatible with S1-GRiTS's ``CubeResolver.query`` (the first
        five parameters are positionally identical) and extended with
        ``source``, ``collection_id`` and ``bands``.

        Args:
            tile_id: MGRS tile, or an iterable of tiles.
            product_type: contract product type, or an iterable. HLS legacy
                spellings are accepted.
            direction: S1 flight direction (``ASCENDING``/``DESCENDING``).
            time_start: inclusive lower bound on ``datetime``.
            time_end: inclusive upper bound on ``datetime``.
            source: ``"HLS"`` / ``"S1"``.
            collection_id: exact collection id.
            bands: keep only records whose recorded band list contains **all**
                of these names.

        Returns:
            The filtered records, index reset.
        """
        df = self.catalog.copy()

        if tile_id is not None:
            tiles = (
                [str(tile_id).upper()]
                if isinstance(tile_id, str)
                else [str(t).upper() for t in tile_id]
            )
            df = df[df["tile_id"].astype(str).str.upper().isin(tiles)]
        if product_type is not None:
            requested = (
                [product_type] if isinstance(product_type, str) else list(product_type)
            )
            df = df[df["product_type"].isin(self._resolve_product_types(requested, df))]
        if direction and "flight_direction" in df.columns:
            df = df[df["flight_direction"] == direction]
        if source:
            df = df[df["data_source"].astype(str).str.upper() == str(source).upper()]
        if collection_id:
            df = df[df["collection_id"] == collection_id]
        if time_start is not None or time_end is not None:
            dt = pd.to_datetime(df["datetime"], errors="coerce", utc=True)
            try:
                dt = dt.dt.tz_localize(None)
            except (TypeError, AttributeError):  # pragma: no cover - already naive
                pass
            t0, t1 = _as_time_range((time_start, time_end))
            # Build the full mask before subsetting: filtering twice in sequence
            # would index the already-shortened frame with the original index.
            mask = pd.Series(True, index=df.index)
            if t0 is not None:
                mask &= dt >= t0
            if t1 is not None:
                mask &= dt <= t1
            df = df[mask]
        if bands:
            wanted = set(bands)

            def _has_all(v: Any) -> bool:
                if v is None:
                    return False
                try:
                    have = set(_json.loads(v) if isinstance(v, str) else list(v))
                except Exception:
                    return False
                return wanted <= have

            df = df[df["bands"].map(_has_all)]

        return df.reset_index(drop=True)

    @staticmethod
    def _resolve_product_types(
        requested: Sequence[str], df: pd.DataFrame
    ) -> list[str]:
        """Match requested product types against the values actually present.

        ``"scenes"`` and ``"monthly"`` are genuinely ambiguous: they are valid
        S1-GRiTS product types *and* the legacy HLS spellings of ``hls_scenes`` /
        ``hls_monthly``. Rather than guessing from a static table, each requested
        value is matched literally first and only mapped to its HLS equivalent if
        the literal value is absent from this catalog while the mapped one is
        present. An S1 root therefore keeps resolving ``"scenes"`` to its own
        product, and an HLS root accepts the legacy spelling.
        """
        available = (
            set(df["product_type"].dropna().astype(str)) if "product_type" in df else set()
        )
        resolved: list[str] = []
        for value in requested:
            literal = str(value)
            if literal in available:
                resolved.append(literal)
                continue
            mapped = hls_legacy_product_type(literal) or canonical_product_type(literal)
            if mapped and mapped != literal and mapped in available:
                logger.debug(
                    "product_type %r resolved to the contract value %r for this "
                    "catalog", literal, mapped,
                )
                resolved.append(mapped)
            else:
                resolved.append(literal)
        return resolved

    def query_request(self, request: CubeRequest) -> pd.DataFrame:
        """:meth:`query` driven by a :class:`CubeRequest`.

        ``request.bands`` is deliberately **not** used as a record filter here.
        Band selection is a load-time concern: filtering records by band would
        turn a typo into an empty, unexplained result set, whereas letting the
        load fail produces a ``KeyError`` naming the bands that do exist. Callers
        who want band-based *discovery* pass ``bands=`` to :meth:`query`.
        """
        t0, t1 = request.time_bounds()
        return self.query(
            tile_id=request.tile_id,
            product_type=request.product_type,
            direction=request.direction,
            time_start=t0,
            time_end=t1,
            source=request.source or self.source,
            collection_id=request.collection_id,
        )

    # -- grids --------------------------------------------------------------

    def grid_spec(self, record: pd.Series | dict) -> GridSpec:
        """The :class:`GridSpec` of a catalog record."""
        return GridSpec.from_record(record)

    def tile_grid_specs(
        self, tile_id: str, product_type: str | None = None
    ) -> dict[str, GridSpec]:
        """Distinct grids present on a tile, keyed ``"{product_type}:{grid_id}"``.

        More than one entry means the tile carries products on different
        extents, which :mod:`hlsgrits.grid_align` must reconcile before they can
        be stacked.
        """
        df = self.query(tile_id=tile_id, product_type=product_type)
        out: dict[str, GridSpec] = {}
        for _, row in df.iterrows():
            key = f"{row.get('product_type')}:{row.get('grid_id')}"
            if key not in out:
                out[key] = GridSpec.from_record(row)
        return out

    def get_aligned_products(
        self,
        tile_id: str,
        product_types: list[str] | None = None,
        require_same_grid: bool = False,
        require_same_processing: bool = True,
    ) -> dict[str, pd.DataFrame]:
        """Products on a tile that share one spatial grid.

        Records are grouped by ``grid_id`` and the largest group wins — the same
        rule, and the same error semantics, as S1-GRiTS's method of this name.

        Raises:
            ValueError: with ``require_same_grid=True`` and more than one
                ``grid_id`` on the tile, or with ``require_same_processing=True``
                and more than one ``processing_signature`` inside a product type.
        """
        df = self.query(tile_id=tile_id)
        if product_types:
            pts = [canonical_product_type(p) for p in product_types]
            df = df[df["product_type"].isin(pts)]

        counts = df["grid_id"].value_counts()
        if counts.empty:
            return {}

        if require_same_grid and len(counts) > 1:
            summary = ", ".join(f"{gid} (n={n})" for gid, n in counts.items())
            raise ValueError(
                f"require_same_grid=True but tile '{tile_id}' has "
                f"{len(counts)} distinct grid_ids: {summary}. Products on the "
                f"same tile must share identical CRS, transform, resolution and "
                f"dimensions; use hlsgrits.grid_align to align different grids."
            )

        aligned = df[df["grid_id"] == counts.index[0]]

        has_sig = "processing_signature" in aligned.columns
        if has_sig and require_same_processing:
            for pt in aligned["product_type"].dropna().unique():
                sigs = aligned.loc[
                    aligned["product_type"] == pt, "processing_signature"
                ].dropna().unique()
                if len(sigs) > 1:
                    raise ValueError(
                        f"require_same_processing=True but product_type '{pt}' "
                        f"on tile '{tile_id}' has {len(sigs)} distinct "
                        f"processing_signatures: {list(sigs)}. Use "
                        f"require_same_processing=False to get grouped results."
                    )

        result: dict[str, pd.DataFrame] = {}
        for pt in aligned["product_type"].dropna().unique():
            sub = aligned[aligned["product_type"] == pt]
            if has_sig and not require_same_processing:
                sigs = sub["processing_signature"].dropna().unique()
                if len(sigs) > 1:
                    for sig in sigs:
                        result[f"{pt}:{sig}"] = sub[
                            sub["processing_signature"] == sig
                        ].reset_index(drop=True)
                    legacy = sub[sub["processing_signature"].isna()]
                    if not legacy.empty:
                        result[f"{pt}:legacy"] = legacy.reset_index(drop=True)
                    continue
            result[pt] = sub.reset_index(drop=True)
        return result

    # -- opening ------------------------------------------------------------

    def zarr_path(self, record: pd.Series | dict) -> Path:
        """Absolute path to a record's Zarr store.

        Catalog paths are root-relative by contract; an absolute value is
        tolerated for backwards compatibility but is a validation error.
        """
        zp = record.get("zarr_path") if isinstance(record, dict) else record["zarr_path"]
        if not zp:
            raise ValueError(
                f"catalog record {record.get('item_id')!r} has no zarr_path"
            )
        p = Path(str(zp))
        return p if p.is_absolute() else self.root / p

    def _open_target(self, path: Path) -> Any:
        return self._store_factory(path) if self._store_factory else str(path)

    def open(
        self,
        record: pd.Series | dict,
        chunks: dict | None = None,
        broadcast_static: bool = False,
        reference_time: np.ndarray | None = None,
    ) -> "Any":
        """Open a record's Zarr store as a lazy ``xarray.Dataset``.

        Signature-compatible with S1-GRiTS's ``CubeResolver.open``. The time
        coordinate is decoded to ``datetime64[ns]`` even when the store predates
        the contract and wrote raw ``int64`` nanoseconds, so ``.sel(time=...)``
        behaves identically for old and new stores.
        """
        import xarray as xr

        full = self.zarr_path(record)
        logger.debug("Opening %s", full)
        ds = xr.open_zarr(self._open_target(full), chunks=chunks, consolidated=False)
        ds = _decode_time_axis(ds)

        if broadcast_static and reference_time is not None:
            ds = _broadcast_static(ds, reference_time)
        return ds

    def open_stack(
        self,
        tile_id: str,
        product_types: list[str] | None = None,
        direction: str | None = None,
        chunks: dict | None = None,
        require_same_processing: bool = True,
    ) -> "Any":
        """Open a tile's grid-aligned products, merged when their time axes match.

        Same contract as S1-GRiTS's ``open_stack``: returns a single
        ``xr.Dataset`` when everything can be merged, and a
        ``dict[product_type, Dataset]`` when the time axes differ — HLS scenes
        (irregular, per-acquisition) and HLS monthly composites have different
        temporal semantics and are never merged implicitly.
        """
        import xarray as xr

        aligned = self.get_aligned_products(
            tile_id=tile_id,
            product_types=product_types,
            require_same_processing=require_same_processing,
        )
        if not aligned:
            raise ValueError(f"No aligned products found for tile '{tile_id}'")

        if direction:
            aligned = {
                k: (
                    v[v["flight_direction"] == direction].reset_index(drop=True)
                    if "flight_direction" in v.columns else v
                )
                for k, v in aligned.items()
            }
            aligned = {k: v for k, v in aligned.items() if not v.empty}
            if not aligned:
                raise ValueError(
                    f"No products for tile '{tile_id}' with direction {direction!r}"
                )

        opened = {
            pt: self.open(df.iloc[0], chunks=chunks) for pt, df in aligned.items()
        }
        if len(opened) == 1:
            return next(iter(opened.values()))

        axes = [ds["time"].values for ds in opened.values() if "time" in ds.dims]
        can_merge = all(
            len(axes[0]) == len(a) and bool(np.all(axes[0] == a)) for a in axes[1:]
        )
        if can_merge:
            return xr.merge(list(opened.values()), compat="override")

        logger.info(
            "open_stack: products have different time axes; returning a dict "
            "instead of a merged Dataset. Products: %s", list(opened)
        )
        return opened

    # -- loading ------------------------------------------------------------

    def load(self, request: CubeRequest) -> "Any":
        """Resolve a :class:`CubeRequest` to a model-ready lazy ``DataArray``.

        Returns a single ``xarray.DataArray`` when the request resolves to one
        Zarr store, otherwise a ``dict`` keyed by absolute store path (e.g. a
        multi-tile or multi-direction query).
        """
        df = self.query_request(request)
        if df.empty:
            raise ValueError(
                f"No catalog records match the request "
                f"(source={request.source}, product_type={request.product_type}, "
                f"tile_id={request.tile_id}, time={request.time})."
            )

        # Scene rows are per-acquisition slices of one full-series store, so the
        # stores must be deduped or the same cube would be opened N times.
        stores: dict[str, pd.Series] = {}
        for _, row in df.iterrows():
            stores.setdefault(str(self.zarr_path(row)), row)

        out = {
            path: self._load_one(row, request) for path, row in stores.items()
        }
        return next(iter(out.values())) if len(out) == 1 else out

    def load_timeseries(
        self,
        tile_id: str | None = None,
        product_type: str | None = None,
        time: tuple[Any, Any] | None = None,
        bands: Sequence[str] | None = None,
        window: Any = None,
        bbox: tuple[float, float, float, float] | None = None,
        crs_bounds: tuple[float, float, float, float] | None = None,
        dim_order: tuple[str, ...] = MODEL_DIM_ORDER,
        chunks: dict[str, int] | None = None,
        source: str | None = None,
        direction: str | None = None,
    ) -> "Any":
        """Keyword front-end for :meth:`load`.

        Example:
            >>> da = r.load_timeseries(tile_id="46SEG", product_type="hls_scenes",
            ...                        time=("2024-06-01", "2024-08-31"),
            ...                        bands=["Red", "NIR"], window=(0, 0, 256, 256))
            >>> da.dims
            ('time', 'band', 'y', 'x')
        """
        return self.load(
            CubeRequest(
                source=source or self.source,
                product_type=product_type,
                tile_id=tile_id,
                time=time,
                bands=bands,
                window=window,
                bbox=bbox,
                crs_bounds=crs_bounds,
                dim_order=dim_order,
                chunks=dict(DEFAULT_CHUNKS) if chunks is None else chunks,
                direction=direction,
            )
        )

    def _load_one(self, record: pd.Series, request: CubeRequest) -> "Any":
        """Open, subset and stack one store into ``request.dim_order``."""
        import xarray as xr

        ds = self.open(record, chunks=request.chunks)
        grid = GridSpec.from_record(record)

        # --- temporal subset (label-based; the axis is datetime64 by contract) --
        t0, t1 = request.time_bounds()
        if (t0 is not None or t1 is not None) and "time" in ds.coords:
            ds = ds.sel(time=slice(t0, t1))

        # --- spatial subset: everything becomes one integer window ------------
        win = normalise_window(request.window)
        if win is not None:
            # Clip to the grid so an out-of-range window is reported rather than
            # silently returning a zero-sized array.
            win = win.clip_to(grid)
        else:
            bounds = request.crs_bounds
            if bounds is None and request.bbox is not None:
                bounds = _reproject_bbox(request.bbox, grid.crs)
            if bounds is not None:
                win = window_from_bounds(grid, bounds, clip=True)
        if win is not None:
            if win.is_empty():
                raise ValueError(
                    f"Requested window/ROI does not intersect tile "
                    f"{record.get('tile_id')} ({grid})."
                )
            ds = ds.isel(y=win.row_slice, x=win.col_slice)

        # --- band selection, by name, in a deterministic order ---------------
        available = canonical_band_order(list(ds.data_vars))
        if request.bands:
            missing = [b for b in request.bands if b not in available]
            if missing:
                raise KeyError(
                    f"bands {missing} not in store {self.zarr_path(record)}; "
                    f"available: {available}"
                )
            sel = list(request.bands)
        else:
            sel = available
        if not sel:
            raise ValueError(f"no data bands found in {self.zarr_path(record)}")

        da = ds[sel].to_array(dim="band")

        # --- dimension order -------------------------------------------------
        order = [d for d in request.dim_order if d in da.dims]
        order += [d for d in da.dims if d not in order]
        da = da.transpose(*order)

        da.name = str(record.get("collection_id") or record.get("product_type") or "cube")
        da.attrs.update(
            {
                "crs": str(grid.crs),
                "transform": list(grid.transform),
                "grid_id": str(record.get("grid_id")),
                "grid_name": str(record.get("grid_name")),
                "tile_id": str(record.get("tile_id")),
                "data_source": str(
                    record.get("data_source") or infer_data_source(record) or ""
                ),
                "product_type": str(record.get("product_type")),
                "zarr_path": str(self.zarr_path(record)),
                "window": (
                    [win.row_off, win.col_off, win.height, win.width] if win else None
                ),
            }
        )
        return da

    # -- masks --------------------------------------------------------------

    def valid_mask(self, da: "Any", bands: Sequence[str] | None = None) -> "Any":
        """Boolean valid-data mask for a ``(time, band, y, x)`` DataArray.

        A pixel is valid when it differs from its band's declared NoData value:
        NaN for floating-point radiometry, the integer sentinel for QA bands (see
        :data:`~hlsgrits.cube_contract.NODATA`). The mask is reduced over
        ``band`` with a logical AND, so a pixel is valid only where every
        requested band is valid — the conservative choice for model input.
        """
        import xarray as xr

        names = [str(b) for b in (bands if bands is not None else da["band"].values)]
        parts = []
        for name in names:
            sub = da.sel(band=name)
            nd = nodata_for(sub.dtype, name)
            if isinstance(nd, float) and np.isnan(nd):
                parts.append(sub.notnull())
            else:
                parts.append(sub != nd)
        mask = parts[0]
        for p in parts[1:]:
            mask = mask & p
        return mask.rename("valid_mask") if isinstance(mask, xr.DataArray) else mask


# ---------------------------------------------------------------------------
# Multi-source
# ---------------------------------------------------------------------------

class MultiSourceResolver:
    """One request, several dataset roots.

    Each root keeps its own catalog and stays an independent source of truth —
    nothing is copied, merged on disk, or duplicated. The merged view exists
    only in memory, which is what makes the multimodal cube virtual.

    Args:
        roots: ``{source_tag: dataset_root}``, e.g.
            ``{"HLS": "/data/hls", "S1": "/data/s1"}``. Tags are free-form but
            ``"HLS"`` / ``"S1"`` are what :mod:`hlsgrits.multimodal` looks for.
        store_factory: forwarded to every :class:`CubeResolver`.
    """

    def __init__(
        self,
        roots: dict[str, str | Path],
        store_factory: Any = None,
    ) -> None:
        if not roots:
            raise ValueError("MultiSourceResolver needs at least one root")
        self.resolvers: dict[str, CubeResolver] = {
            str(tag).upper(): CubeResolver(
                root, source=str(tag).upper(), store_factory=store_factory
            )
            for tag, root in roots.items()
        }

    # -- introspection ------------------------------------------------------

    @property
    def sources(self) -> list[str]:
        return sorted(self.resolvers)

    def resolver(self, source: str) -> CubeResolver:
        key = str(source).upper()
        if key not in self.resolvers:
            raise KeyError(
                f"unknown source {source!r}; configured sources: {self.sources}"
            )
        return self.resolvers[key]

    def catalog(self) -> pd.DataFrame:
        """Every root's records in one frame, tagged with ``data_source``.

        In-memory only: the per-root ``catalog.parquet`` files are untouched.
        ``zarr_path`` values stay root-relative, so an extra ``dataset_root``
        column carries the root each row resolves against.
        """
        frames = []
        for tag, res in self.resolvers.items():
            df = res.catalog.copy()
            df["data_source"] = df["data_source"].fillna(tag)
            df["dataset_root"] = str(res.root)
            frames.append(df)
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    def query(self, **kwargs: Any) -> pd.DataFrame:
        """:meth:`CubeResolver.query` across every root (or just ``source=``)."""
        source = kwargs.pop("source", None)
        targets = (
            {str(source).upper(): self.resolver(source)} if source else self.resolvers
        )
        frames = []
        for tag, res in targets.items():
            df = res.query(**kwargs)
            if not df.empty:
                df = df.copy()
                df["data_source"] = df["data_source"].fillna(tag)
                df["dataset_root"] = str(res.root)
                frames.append(df)
        return (
            pd.concat(frames, ignore_index=True) if frames
            else pd.DataFrame(columns=list(self.catalog().columns))
        )

    def tiles(self) -> list[str]:
        """Tiles present in at least one root."""
        cat = self.catalog()
        return sorted(cat["tile_id"].dropna().astype(str).unique()) if not cat.empty else []

    def common_tiles(self) -> list[str]:
        """Tiles present in **every** root — the candidates for a multimodal query."""
        sets = [
            set(res.catalog["tile_id"].dropna().astype(str)) for res in self.resolvers.values()
        ]
        return sorted(set.intersection(*sets)) if sets else []

    def grid_specs(
        self, tile_id: str, product_types: dict[str, str] | None = None
    ) -> dict[str, GridSpec]:
        """One representative :class:`GridSpec` per source for a tile.

        Args:
            tile_id: MGRS tile.
            product_types: optional ``{source: product_type}`` to pick which
                product's grid represents each source.
        """
        out: dict[str, GridSpec] = {}
        for tag, res in self.resolvers.items():
            pt = (product_types or {}).get(tag)
            df = res.query(tile_id=tile_id, product_type=pt)
            if df.empty:
                continue
            out[tag] = GridSpec.from_record(df.iloc[0])
        return out

    def alignment_report(
        self, tile_id: str, product_types: dict[str, str] | None = None
    ) -> dict:
        """Pairwise grid-alignment verdict for a tile, without reading pixels."""
        from hlsgrits.grid_align import describe_tile_alignment

        grids = self.grid_specs(tile_id, product_types=product_types)
        if not grids:
            return {"tile_id": tile_id, "error": "no records for this tile"}
        ref = SOURCE_S1 if SOURCE_S1 in grids else sorted(grids)[0]
        report = describe_tile_alignment(grids, reference=ref)
        report["tile_id"] = tile_id
        return report

    def load(self, request: CubeRequest) -> dict[str, Any]:
        """Run one request against every configured root.

        Returns ``{source: DataArray-or-dict}``, skipping sources with no match.
        Use :mod:`hlsgrits.multimodal` when the arrays must also be spatially
        and temporally aligned to each other.
        """
        out: dict[str, Any] = {}
        targets = (
            {str(request.source).upper(): self.resolver(request.source)}
            if request.source else self.resolvers
        )
        for tag, res in targets.items():
            req = CubeRequest(**{**request.__dict__, "source": tag})
            try:
                out[tag] = res.load(req)
            except ValueError as exc:
                logger.info("[%s] no data for request: %s", tag, exc)
        return out

    def close(self) -> None:
        for res in self.resolvers.values():
            res.close()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _decode_time_axis(ds: "Any") -> "Any":
    """Ensure ``time`` is ``datetime64[ns]``.

    Contract-conforming stores already are. Pre-contract HLS stores wrote raw
    ``int64`` nanoseconds since the epoch, which xarray leaves as integers;
    those are converted here so every downstream ``.sel(time=...)`` works
    identically regardless of store vintage.
    """
    if "time" not in ds.coords:
        return ds
    vals = ds["time"].values
    if np.issubdtype(ds["time"].dtype, np.datetime64):
        return ds
    if np.issubdtype(ds["time"].dtype, np.integer):
        return ds.assign_coords(time=vals.astype("datetime64[ns]"))
    return ds.assign_coords(time=pd.to_datetime(vals))


def _reproject_bbox(
    bbox: tuple[float, float, float, float], dst_crs: str
) -> tuple[float, float, float, float]:
    """WGS84 ``(minlon, minlat, maxlon, maxlat)`` -> bounds in ``dst_crs``."""
    import pyproj

    tr = pyproj.Transformer.from_crs(4326, dst_crs, always_xy=True)
    lons = [bbox[0], bbox[2], bbox[2], bbox[0]]
    lats = [bbox[1], bbox[1], bbox[3], bbox[3]]
    xs, ys = tr.transform(lons, lats)
    return (min(xs), min(ys), max(xs), max(ys))


def _broadcast_static(ds: "Any", reference_time: np.ndarray) -> "Any":
    """Replicate 2-D ``(y, x)`` variables onto a ``(time, y, x)`` axis.

    Present for parity with S1-GRiTS's static-layer handling; HLS has no static
    product today, but a shared resolver must not silently drop the capability
    when pointed at an S1 root.
    """
    import xarray as xr

    ref = np.asarray(reference_time)
    if "time" in ds.dims or ref.size == 0:
        return ds
    new: dict[str, Any] = {}
    for name, da in ds.data_vars.items():
        if "time" not in da.dims and da.ndim == 2:
            new[name] = xr.DataArray(
                np.broadcast_to(da.values[np.newaxis, ...], (ref.size, *da.shape)),
                dims=["time", "y", "x"],
                coords={"time": ref},
            )
        else:
            new[name] = da
    for name, coord in ds.coords.items():
        if name != "time":
            new[name] = coord
    new["time"] = xr.DataArray(ref, dims=["time"])
    return xr.Dataset(new)

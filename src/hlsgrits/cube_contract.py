"""
cube_contract.py
================
The **S1-GRiTS ⇄ HLS-GRiTS data-cube interoperability contract**.

This module is the single source of truth for everything that has to be
*identical* between the two repositories so one resolver can discover, query,
align and load both Sentinel-1 and HLS products. It deliberately contains no
HLS science logic and no imports from the S1-GRiTS package: the two repos stay
independent, and the contract is enforced by *equal values*, not by shared code.

What the contract fixes
-----------------------
1. **Catalog schema** — the canonical column block (:data:`CONTRACT_CATALOG_COLUMNS`)
   is a copy of S1-GRiTS ``canonical_catalog_schema.CANONICAL_CATALOG_COLUMNS``
   (schema version :data:`CONTRACT_SCHEMA_VERSION`). HLS-specific columns are
   *appended* in :data:`HLS_EXTENSION_COLUMNS` so an HLS catalog is a strict
   superset and can be concatenated with an S1 catalog without column surgery.
2. **Grid identity** — :func:`make_grid_id` is bit-for-bit the same algorithm as
   S1-GRiTS ``make_grid_id`` (same payload keys, same rounding, same
   ``sha256[:12]``). ``tests/test_contract_grid_id_parity.py`` asserts parity
   against the installed ``s1grits`` package when it is importable.
3. **Zarr schema** — dimension order, coordinate dtypes, attribute names and
   NoData declarations (:data:`ZARR_DIM_ORDER`, :data:`ZARR_ROOT_ATTRS`,
   :data:`NODATA`).
4. **Path conventions** — per-tile catalogs store *tile-dir-relative* asset
   paths; global catalogs store *root-relative* paths; rebasing happens in
   :func:`rebase_catalog_paths`. Nothing is ever stored absolute, so a dataset
   root can be moved.
5. **Source identity** — :func:`infer_data_source` derives ``"S1"`` / ``"HLS"``
   from a record even when the record predates the explicit ``data_source``
   column (i.e. for every existing S1-GRiTS catalog).

Version pinning
---------------
:data:`CONTRACT_SCHEMA_VERSION` MUST equal the S1-GRiTS ``SCHEMA_VERSION`` that
this contract targets, otherwise S1's
``filter_complete_records(schema_version=SCHEMA_VERSION)`` silently drops every
HLS row from a merged catalog. ``tests/test_contract_schema_parity.py`` pins it.
"""

from __future__ import annotations

import hashlib as _hashlib
import json as _json
import re
from dataclasses import dataclass
from typing import Any, Iterable

# ---------------------------------------------------------------------------
# Versions
# ---------------------------------------------------------------------------

#: S1-GRiTS ``canonical_catalog_schema.SCHEMA_VERSION`` this contract targets.
#: Bump only together with S1-GRiTS.
CONTRACT_SCHEMA_VERSION: int = 6

#: S1-GRiTS ``GRID_ID_VERSION``. Bump only when :func:`make_grid_id` changes.
GRID_ID_VERSION: int = 1

#: Decimal places used when rounding transforms/resolutions into the grid hash.
GRID_ROUND_PRECISION: int = 9

#: Version of this contract document itself (informational; recorded in Zarr
#: attrs and catalog records so mixed-vintage datasets are diagnosable).
CUBE_CONTRACT_VERSION: str = "1.0"


# ---------------------------------------------------------------------------
# Canonical catalog columns (copy of S1-GRiTS, order == parquet write order)
# ---------------------------------------------------------------------------

CONTRACT_CATALOG_COLUMNS: list[str] = [
    # ---- Identity ----
    "item_id",
    "collection_id",
    "product_type",
    "product_label",
    "schema_version",
    # ---- Spatial ----
    "tile_id",
    "flight_direction",
    "crs",
    "transform",
    "width",
    "height",
    "grid_id",
    "grid_name",
    "grid_version",
    "resolution_x",
    "resolution_y",
    # ---- Temporal ----
    "datetime",
    "start_datetime",
    "end_datetime",
    "month",
    # ---- Grouping ----
    "geometry_group_id",
    "track",
    "n_bursts",
    "n_scenes",
    # ---- Provenance ----
    "jpl_burst_ids",
    "opera_ids",
    "pass_id",
    "primary_track",
    "track_coverage_json",
    # ---- Assets ----
    "zarr_path",
    "cog_path",
    "preview_path",
    "item_path",
    # ---- Processing ----
    "bands",
    "processing_level",
    "product_variant",
    "processing_signature",
    "processing_variant_json",
    # ---- Status ----
    "status",
    # ---- Bookkeeping ----
    "created_at",
    "software_version",
]

#: HLS-only columns, appended after the canonical block. An S1 catalog simply
#: has NaN here after a concat; an HLS catalog is a strict superset.
HLS_EXTENSION_COLUMNS: list[str] = [
    "data_source",          # "HLS" | "S1" — explicit source tag (see infer_data_source)
    "sensor",               # "L30" | "S30" | "FUSED" | null
    "granule_id",           # full HLS granule id (scenes only)
    "cloud_cover",          # CMR scene cloud percentage
    "valid_pixel_pct",      # clear-pixel percentage after Fmask
    "composite_method",     # "median" | "mean" | "max_ndvi" | null (monthly)
    "fmask_config",         # JSON string describing the cloud-mask configuration
    "file_size_mb",         # total on-disk size of this record's assets
    "cube_contract_version",
]

#: Full HLS catalog column order.
HLS_CATALOG_COLUMNS: list[str] = CONTRACT_CATALOG_COLUMNS + HLS_EXTENSION_COLUMNS

#: Catalog columns holding filesystem-relative paths (rebased on merge).
CATALOG_PATH_COLUMNS: tuple[str, ...] = (
    "zarr_path", "cog_path", "preview_path", "item_path",
)

#: Legal ``status`` values (identical to S1-GRiTS).
CATALOG_STATUSES: tuple[str, ...] = (
    "complete", "partial", "empty", "failed", "deprecated",
)


# ---------------------------------------------------------------------------
# Source / product identity
# ---------------------------------------------------------------------------

#: Data-source tags used by the resolver request.
SOURCE_S1: str = "S1"
SOURCE_HLS: str = "HLS"

#: HLS product types. Deliberately prefixed so a merged catalog never collides
#: with S1's ``scenes`` / ``smonthly`` / ``static`` / ``monthly`` values — which
#: also keeps S1's ``validate_collection_mapping`` clean when it is pointed at a
#: merged catalog (it only selects its own four product_type values).
HLS_PRODUCT_SCENES: str = "hls_scenes"
HLS_PRODUCT_MONTHLY: str = "hls_monthly"

#: HLS collection ids, mirroring S1's ``s1grits-{product}`` convention.
HLS_COLLECTIONS: dict[str, str] = {
    HLS_PRODUCT_SCENES: "hlsgrits-scenes",
    HLS_PRODUCT_MONTHLY: "hlsgrits-monthly",
}

#: Human-readable collection titles (used by the root STAC catalog).
HLS_COLLECTION_TITLES: dict[str, str] = {
    "hlsgrits-scenes": "HLS-GRiTS Scenes (per-acquisition)",
    "hlsgrits-monthly": "HLS-GRiTS Monthly Composites",
}

#: Legacy ``product_type`` values accepted on read and normalised on write.
_LEGACY_PRODUCT_TYPES: dict[str, str] = {
    "scenes": HLS_PRODUCT_SCENES,
    "monthly": HLS_PRODUCT_MONTHLY,
    "hls-scenes": HLS_PRODUCT_SCENES,
    "hls-monthly": HLS_PRODUCT_MONTHLY,
}

#: Legacy collection ids accepted on read.
_LEGACY_COLLECTIONS: dict[str, str] = {
    "hls-grits-scenes": "hlsgrits-scenes",
    "hls-grits-monthly": "hlsgrits-monthly",
}

#: S1-GRiTS product types, for source inference on S1 records.
S1_PRODUCT_TYPES: frozenset[str] = frozenset(
    {"scenes", "smonthly", "static", "monthly"}
)


def canonical_product_type(product_type: str | None) -> str | None:
    """Map a legacy/loose HLS ``product_type`` onto its contract value.

    S1 product types pass through untouched, so this is safe to call on rows
    from a merged catalog.
    """
    if product_type is None:
        return None
    pt = str(product_type).strip()
    if pt in (HLS_PRODUCT_SCENES, HLS_PRODUCT_MONTHLY):
        return pt
    if pt in S1_PRODUCT_TYPES:
        return pt
    return _LEGACY_PRODUCT_TYPES.get(pt.lower(), pt)


def hls_legacy_product_type(product_type: str | None) -> str | None:
    """The HLS contract value a legacy spelling maps to, ignoring S1 ambiguity.

    ``canonical_product_type`` deliberately leaves ``"scenes"`` and ``"monthly"``
    alone because they are also valid S1-GRiTS product types. This function gives
    the HLS reading unconditionally, for callers that already know they are
    looking at an HLS catalog (see ``CubeResolver._resolve_product_types``, which
    only falls back to it when the literal value is absent from the catalog).
    """
    if product_type is None:
        return None
    return _LEGACY_PRODUCT_TYPES.get(str(product_type).strip().lower())


def canonical_collection_id(collection_id: str | None) -> str | None:
    """Map a legacy HLS collection id onto its contract value."""
    if collection_id is None:
        return None
    cid = str(collection_id).strip()
    return _LEGACY_COLLECTIONS.get(cid.lower(), cid)


def infer_data_source(record: "dict[str, Any] | Any") -> str | None:
    """Derive ``"S1"`` / ``"HLS"`` for a catalog record.

    Order of evidence:

    1. an explicit ``data_source`` column (HLS records written by this contract);
    2. the ``collection_id`` prefix (``s1grits-*`` / ``hlsgrits-*``, ``hls-*``);
    3. the ``product_type`` (``hls_*`` vs S1's four values).

    Existing S1-GRiTS catalogs carry no ``data_source`` column, so step 2 is
    what makes them resolvable without touching the S1 repository.
    """
    def _get(key: str) -> Any:
        if isinstance(record, dict):
            return record.get(key)
        try:
            return record[key]
        except Exception:
            return None

    explicit = _get("data_source")
    if explicit is not None and str(explicit) == str(explicit) and str(explicit).strip():
        val = str(explicit).strip().upper()
        if val in (SOURCE_S1, SOURCE_HLS):
            return val

    cid = _get("collection_id")
    if cid:
        low = str(cid).lower()
        if low.startswith("s1grits") or low.startswith("s1-"):
            return SOURCE_S1
        if low.startswith("hlsgrits") or low.startswith("hls"):
            return SOURCE_HLS

    pt = _get("product_type")
    if pt:
        low = str(pt).lower()
        if low.startswith("hls"):
            return SOURCE_HLS
        if low in S1_PRODUCT_TYPES:
            return SOURCE_S1

    return None


# ---------------------------------------------------------------------------
# Zarr schema
# ---------------------------------------------------------------------------

#: On-disk dimension order of every 3-D band array in both repositories.
ZARR_DIM_ORDER: tuple[str, str, str] = ("time", "y", "x")

#: Dimension order the resolver/ML loaders hand to models.
MODEL_DIM_ORDER: tuple[str, str, str, str] = ("time", "band", "y", "x")

#: dtype of the ``time`` coordinate. S1-GRiTS writes ``datetime64[ns]``; HLS
#: used to write raw ``int64`` nanoseconds, which xarray decodes as a plain
#: integer axis and therefore cannot be time-sliced. Aligning this is what makes
#: ``ds.sel(time=slice(...))`` work identically for both sources.
ZARR_TIME_DTYPE: str = "datetime64[ns]"

#: dtype of the ``x`` / ``y`` coordinates (pixel centres, UTM metres).
ZARR_COORD_DTYPE: str = "float64"

#: Variables that are never data bands (coordinates + CF grid mapping).
NON_BAND_VARS: frozenset[str] = frozenset({
    "x", "y", "time", "lat", "lon", "latitude", "longitude",
    "spatial_ref", "crs", "grid_mapping", "band",
})

#: Per-time auxiliary coordinates HLS stores alongside ``time``. They are 1-D
#: over ``time`` and must not be mistaken for bands.
HLS_TIME_COORDS: tuple[str, ...] = (
    "sensor", "cloud_cover", "valid_pixel_pct", "granule_id",
)

#: Root attributes every contract-conforming Zarr store carries. Values are
#: descriptions; see ``hlsgrits.zarr_cf`` / ``scene_zarr`` for the writers.
ZARR_ROOT_ATTRS: dict[str, str] = {
    "crs": "CRS as an authority string, e.g. 'EPSG:32650'",
    "transform": "affine geotransform as a list of 6 floats (NOT a JSON string)",
    "width": "int, number of columns",
    "height": "int, number of rows",
    "grid_id": "sha256[:12] grid identity from make_grid_id()",
    "grid_name": "human-readable grid name, '{TILE}_native_{res}m'",
    "grid_version": "int, make_grid_id algorithm version",
    "resolution": "[res_x, res_y] as positive floats in CRS units",
    "product_type": "contract product_type value",
    "tile_id": "MGRS tile id",
    "time_varying": "bool, True when the store has a time dimension",
    "array_dims": "on-disk dimension order of band arrays: ['time','y','x']",
    "data_source": "'HLS' or 'S1'",
    "cube_contract_version": "version of the interop contract used to write",
}

#: NoData / fill declarations by dtype family. Band arrays declare these in
#: ``_FillValue`` so a reader never has to guess.
#:
#: ``Fmask`` deserves a note: HLS's own fill value is 255 and **0 is a valid,
#: meaningful value** ("clear"). A store created with ``fill_value=0`` therefore
#: reports never-written blocks as clear land. New stores use 255.
NODATA: dict[str, Any] = {
    "float32": float("nan"),
    "float64": float("nan"),
    "uint8": 255,
    "uint16": 65535,
    "int16": -32768,
}

#: Band names treated as categorical QA rather than radiometry (never
#: interpolated, never normalised, NoData is an integer sentinel).
QA_BANDS: frozenset[str] = frozenset({"Fmask", "fmask", "QA", "qa", "n_obs"})


def nodata_for(dtype: Any, band_name: str | None = None) -> Any:
    """Return the contract NoData value for a dtype / band name."""
    name = str(getattr(dtype, "name", dtype))
    if band_name is not None and str(band_name) in QA_BANDS and name.startswith("uint"):
        return NODATA.get(name, 255)
    return NODATA.get(name, float("nan") if name.startswith("float") else 0)


def band_data_vars(group: Any) -> list[str]:
    """Names of the 3-D data-band arrays in an open Zarr group.

    Mirrors S1-GRiTS ``zarr_cf.band_data_vars``: excludes coordinates, the
    scalar ``spatial_ref`` grid-mapping variable, and HLS's 1-D per-time
    coordinates, and is robust to auxiliary variables of other ranks.
    """
    out: list[str] = []
    for name in group.keys():
        if name in NON_BAND_VARS or name in HLS_TIME_COORDS:
            continue
        try:
            if group[name].ndim == 3:
                out.append(name)
        except Exception:
            continue
    return out


# ---------------------------------------------------------------------------
# Band ordering
# ---------------------------------------------------------------------------

#: S1-GRiTS's own band priority, copied verbatim from
#: ``s1grits.stac_builder._BAND_PRIORITY``. It leads the shared list because the
#: resolver is cross-source: when it opens an S1 store, the band order it produces
#: must be the order S1-GRiTS itself produces, or a model trained through one
#: repository would see permuted channels through the other.
S1_BAND_PRIORITY: list[str] = ["VV_dB", "VH_dB", "HH_dB", "HV_dB", "Ratio", "RVI"]

#: Deterministic band order. S1's polarisation channels first (see above), then
#: HLS reflectance in wavelength order, then spectral indices, then QA. Mirrors
#: the intent of S1's ``_canonical_band_order`` — stable, idempotent, filters
#: non-band variables — extended with the HLS vocabulary.
BAND_PRIORITY: list[str] = S1_BAND_PRIORITY + [
    # HLS logical (8-band workflow) names
    "Coastal", "Blue", "Green", "Red", "RedEdge1", "RedEdge2", "RedEdge3",
    "NIR", "NIR_Narrow", "SWIR1", "SWIR2", "Cirrus", "Thermal",
    # HLS native band codes
    "B01", "B02", "B03", "B04", "B05", "B06", "B07", "B08", "B8A",
    "B09", "B10", "B11", "B12",
    # Derived indices
    "NDVI", "EVI", "NDWI", "NDBI", "NBR", "SAVI", "MSAVI",
    # QA last
    "Fmask", "n_obs",
]


def canonical_band_order(bands: Iterable[str] | None) -> list[str]:
    """Order a band list deterministically and drop non-band variables.

    Bands in :data:`BAND_PRIORITY` come first in that order; unknown bands
    follow, sorted by name. Stable and idempotent, exactly like S1's
    ``_canonical_band_order``, so a store's band order never depends on Zarr
    key-iteration order.
    """
    if not bands:
        return []
    filtered = [b for b in bands if b not in NON_BAND_VARS and b not in HLS_TIME_COORDS]

    def _key(b: str) -> tuple[int, Any]:
        try:
            return (0, BAND_PRIORITY.index(b))
        except ValueError:
            return (1, str(b))

    return sorted(filtered, key=_key)


# ---------------------------------------------------------------------------
# Grid identity — MUST stay bit-identical to S1-GRiTS make_grid_id
# ---------------------------------------------------------------------------

def make_grid_id(
    tile_id: str,
    crs: str,
    transform: list[float],
    width: int,
    height: int,
    resolution: float | list[float] | None = None,
    version: int = GRID_ID_VERSION,
) -> str:
    """Stable, deterministic identity for a spatial grid.

    Byte-for-byte the S1-GRiTS algorithm: the CRS is normalised to authority
    form, transform/resolution values are rounded to
    :data:`GRID_ROUND_PRECISION`, and the JSON-sorted payload is hashed with
    SHA-256 and truncated to 12 hex characters.

    The hash describes the **grid only** — not the product. Two products on the
    same tile/CRS/transform/size share a ``grid_id`` and can be stacked
    directly; a different ``grid_id`` means the extents differ and an explicit
    alignment step is required (see :mod:`hlsgrits.grid_align`).

    Args:
        tile_id: MGRS tile, e.g. ``"50SKE"``.
        crs: any pyproj-recognised CRS string.
        transform: affine geotransform ``[a, b, c, d, e, f]``.
        width: grid width in pixels.
        height: grid height in pixels.
        resolution: optional explicit resolution(s); when omitted the payload
            carries no ``res`` key (matching S1's behaviour).
        version: hash algorithm version.

    Returns:
        12-character hex digest.
    """
    from pyproj import CRS as _CRS

    _crs_obj = _CRS.from_user_input(crs)
    _auth = _crs_obj.to_authority()
    if _auth:
        _crs_norm = f"{_auth[0]}:{_auth[1]}"
    else:
        _crs_norm = "".join(_crs_obj.to_wkt().split()).upper()

    _t_norm = [round(float(v), GRID_ROUND_PRECISION) for v in transform]

    _payload: dict = {
        "v": version,
        "tile": str(tile_id).upper(),
        "crs": _crs_norm,
        "transform": [float(v) for v in _t_norm],
        "w": int(width),
        "h": int(height),
    }

    if resolution is not None:
        if isinstance(resolution, (list, tuple)):
            _payload["res"] = [
                round(float(r), GRID_ROUND_PRECISION) for r in resolution
            ]
        else:
            _payload["res"] = round(float(resolution), GRID_ROUND_PRECISION)

    _text = _json.dumps(_payload, sort_keys=True, separators=(",", ":"))
    return _hashlib.sha256(_text.encode("utf-8")).hexdigest()[:12]


def guess_crs_unit(crs_str: str) -> str:
    """``"m"`` for a projected CRS, ``"deg"`` for a geographic one."""
    try:
        import pyproj
        return "deg" if pyproj.CRS.from_user_input(crs_str).is_geographic else "m"
    except Exception:
        return "m"


def format_grid_name(tile_id: str, transform: list[float], crs_str: str) -> str:
    """Human-readable grid name, identical in form to S1's ``_format_grid_name``.

    Examples: ``50SKE_native_30m``, ``50SKE_native_30x20m``.

    Note the deliberate absence of an ``hls`` marker: the name describes the
    *grid*, and two sources on the same grid must produce the same name.
    """
    unit = guess_crs_unit(crs_str)
    rx = abs(float(transform[0]))
    ry = abs(float(transform[4])) if len(transform) >= 5 else rx
    suffix = f"{rx:g}{unit}" if abs(rx - ry) < 1e-9 else f"{rx:g}x{ry:g}{unit}"
    return f"{tile_id}_native_{suffix}"


# ---------------------------------------------------------------------------
# Grid specification
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class GridSpec:
    """An immutable georeferenced grid: CRS + affine transform + pixel size.

    This is the unit of comparison for alignment. It is intentionally minimal —
    exactly the fields that go into :func:`make_grid_id` — so a ``GridSpec`` can
    be built from a catalog record, from a Zarr store's attrs, or from an
    authoritative tile definition, and the three must agree.
    """

    crs: str
    transform: tuple[float, float, float, float, float, float]
    width: int
    height: int
    tile_id: str | None = None

    # -- constructors -------------------------------------------------------

    @classmethod
    def from_record(cls, record: "dict[str, Any] | Any") -> "GridSpec":
        """Build from a catalog record (dict or pandas Series)."""
        def _get(key: str) -> Any:
            if isinstance(record, dict):
                return record.get(key)
            try:
                return record[key]
            except Exception:
                return None

        tfm = _get("transform")
        if tfm is None:
            raise ValueError("record has no 'transform'")
        if isinstance(tfm, str):
            tfm = _json.loads(tfm)
        tfm = [float(v) for v in list(tfm)[:6]]
        crs = _get("crs")
        if not crs:
            raise ValueError("record has no 'crs'")
        return cls(
            crs=str(crs),
            transform=tuple(tfm),  # type: ignore[arg-type]
            width=int(_get("width")),
            height=int(_get("height")),
            tile_id=(str(_get("tile_id")) if _get("tile_id") else None),
        )

    @classmethod
    def from_zarr_attrs(cls, attrs: dict, tile_id: str | None = None) -> "GridSpec":
        """Build from a Zarr group's root attributes.

        Accepts ``transform`` either as a list (contract form) or as a JSON
        string (the pre-contract HLS form), so legacy stores stay readable.
        """
        tfm = attrs.get("transform")
        if tfm is None:
            raise ValueError("Zarr attrs have no 'transform'")
        if isinstance(tfm, str):
            tfm = _json.loads(tfm)
        tfm = [float(v) for v in list(tfm)[:6]]
        return cls(
            crs=str(attrs["crs"]),
            transform=tuple(tfm),  # type: ignore[arg-type]
            width=int(attrs["width"]),
            height=int(attrs["height"]),
            tile_id=tile_id or attrs.get("tile_id"),
        )

    # -- derived properties -------------------------------------------------

    @property
    def res_x(self) -> float:
        return abs(float(self.transform[0]))

    @property
    def res_y(self) -> float:
        return abs(float(self.transform[4]))

    @property
    def origin_x(self) -> float:
        """Upper-left *edge* easting."""
        return float(self.transform[2])

    @property
    def origin_y(self) -> float:
        """Upper-left *edge* northing."""
        return float(self.transform[5])

    @property
    def bounds(self) -> tuple[float, float, float, float]:
        """``(min_x, min_y, max_x, max_y)`` outer edges in CRS units."""
        min_x = self.origin_x
        max_x = min_x + self.res_x * self.width
        max_y = self.origin_y
        min_y = max_y - self.res_y * self.height
        return (min_x, min_y, max_x, max_y)

    @property
    def epsg(self) -> int | None:
        try:
            import pyproj
            return pyproj.CRS.from_user_input(self.crs).to_epsg()
        except Exception:
            return None

    def x_coords(self):
        """Pixel-centre easting array (float64)."""
        import numpy as np
        return (self.origin_x + (np.arange(self.width) + 0.5) * self.res_x).astype(
            "float64"
        )

    def y_coords(self):
        """Pixel-centre northing array (float64, descending)."""
        import numpy as np
        return (self.origin_y - (np.arange(self.height) + 0.5) * self.res_y).astype(
            "float64"
        )

    def grid_id(self, tile_id: str | None = None) -> str:
        """This grid's :func:`make_grid_id`."""
        tid = tile_id or self.tile_id
        if not tid:
            raise ValueError("grid_id() needs a tile_id")
        return make_grid_id(
            tid, self.crs, list(self.transform), self.width, self.height,
            resolution=[self.res_x, self.res_y], version=GRID_ID_VERSION,
        )

    def grid_name(self, tile_id: str | None = None) -> str:
        tid = tile_id or self.tile_id or "UNKNOWN"
        return format_grid_name(tid, list(self.transform), self.crs)

    def same_crs(self, other: "GridSpec") -> bool:
        """CRS equality by EPSG code when available, else by string."""
        a, b = self.epsg, other.epsg
        if a is not None and b is not None:
            return a == b
        return str(self.crs).upper() == str(other.crs).upper()

    def __str__(self) -> str:  # pragma: no cover - diagnostics only
        return (
            f"GridSpec({self.tile_id or '?'}, {self.crs}, {self.width}x{self.height}, "
            f"origin=({self.origin_x:g},{self.origin_y:g}), "
            f"res=({self.res_x:g},{self.res_y:g}))"
        )


# ---------------------------------------------------------------------------
# Path conventions
# ---------------------------------------------------------------------------

def rebase_catalog_paths(df, tile_prefix: str):
    """Rebase a per-tile catalog's asset paths to be output-root-relative.

    Identical semantics to S1-GRiTS ``rebase_catalog_paths``: per-tile catalogs
    store paths relative to their own tile directory; the global catalog (which
    the resolver consumes) needs them relative to the dataset root, so the tile
    directory's root-relative path is prepended. The prefix is added only when a
    value does not already start with it, making the operation idempotent — the
    property that keeps catalog paths valid when the dataset root moves.

    The DataFrame is modified in place and also returned.
    """
    tile_prefix = str(tile_prefix).replace("\\", "/").strip("/")
    if not tile_prefix or tile_prefix == ".":
        return df
    _lead = tile_prefix + "/"

    def _rebase(v: Any) -> Any:
        if not isinstance(v, str) or not v:
            return v
        p = v.replace("\\", "/")
        if p == tile_prefix or p.startswith(_lead):
            return p
        return _lead + p.lstrip("/")

    for col in CATALOG_PATH_COLUMNS:
        if col in df.columns:
            df[col] = df[col].map(_rebase)
    return df


_ABS_PATH_RE = re.compile(r"^(?:[a-zA-Z]:[\\/]|[\\/]{1,2})")


def is_relative_asset_path(value: Any) -> bool:
    """True when ``value`` is a usable *relative* asset path (or empty).

    The contract forbids absolute paths in catalogs so a dataset root can be
    relocated; :func:`hlsgrits.catalog_validator` uses this as a hard check.
    """
    if value is None or (isinstance(value, float) and value != value):
        return True
    s = str(value)
    if not s:
        return True
    return not bool(_ABS_PATH_RE.match(s))


__all__ = [
    "CONTRACT_SCHEMA_VERSION", "GRID_ID_VERSION", "GRID_ROUND_PRECISION",
    "CUBE_CONTRACT_VERSION",
    "CONTRACT_CATALOG_COLUMNS", "HLS_EXTENSION_COLUMNS", "HLS_CATALOG_COLUMNS",
    "CATALOG_PATH_COLUMNS", "CATALOG_STATUSES",
    "SOURCE_S1", "SOURCE_HLS",
    "HLS_PRODUCT_SCENES", "HLS_PRODUCT_MONTHLY", "HLS_COLLECTIONS",
    "HLS_COLLECTION_TITLES", "S1_PRODUCT_TYPES",
    "canonical_product_type", "hls_legacy_product_type",
    "canonical_collection_id", "infer_data_source",
    "ZARR_DIM_ORDER", "MODEL_DIM_ORDER", "ZARR_TIME_DTYPE", "ZARR_COORD_DTYPE",
    "NON_BAND_VARS", "HLS_TIME_COORDS", "ZARR_ROOT_ATTRS", "NODATA", "QA_BANDS",
    "nodata_for", "band_data_vars",
    "BAND_PRIORITY", "S1_BAND_PRIORITY", "canonical_band_order", "S1_BAND_PRIORITY",
    "make_grid_id", "guess_crs_unit", "format_grid_name", "GridSpec",
    "rebase_catalog_paths", "is_relative_asset_path",
]

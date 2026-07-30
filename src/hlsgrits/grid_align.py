"""
grid_align.py
=============
Explicit, non-destructive spatial alignment between grids from different sources.

Why this module exists
----------------------
S1-GRiTS and HLS-GRiTS put their products on the *same CRS at the same
resolution* but **not on the same extent**, and for a substantial minority of
MGRS tiles not even on the same pixel lattice:

* S1-GRiTS derives a tile grid by reprojecting the tile footprint to UTM and
  snapping the bounds with ``floor``/``ceil`` to multiples of the resolution.
  Its origin is therefore always ``0 mod res``.
* HLS products come on the Sentinel-2 / HLS tiling grid: a fixed 3660x3660
  footprint whose origin is a multiple of 10 m but **not always a multiple of
  30 m**. Measured over the 19 002 land tiles in ``data/s1_mgrs.parquet``:
  ``origin_x mod 30 == 0`` for all of them, but ``origin_y mod 30 == 10`` for
  5 054 of them (26.6 %).

So the two grids differ in size for essentially every tile (typically
3661x3661 vs 3660x3660), which means their ``grid_id`` values never match, and
for ~27 % of tiles they are offset by 10 m in y — a **one-third of a pixel**
shift that cannot be removed by any integer crop.

This module makes that situation explicit instead of hiding it:

* :func:`compare_grids` measures the relationship and returns a verdict.
* :func:`lattice_compatible` answers the only question that matters for
  lossless stacking: *is the origin offset an exact integer number of pixels?*
* :func:`intersect_windows` turns two lattice-compatible grids into two integer
  read windows over their geographic intersection — an exact crop on both
  sides, no interpolation, no resampling, values bit-identical to what is on
  disk.
* Sub-pixel offsets are **never** silently resampled. Under the default
  ``"strict"`` policy they raise :class:`GridMismatchError` with the measured
  numbers; under the opt-in ``"snap"`` policy the offset is rounded to the
  nearest whole pixel and the residual is reported back to the caller in
  ``AlignedWindows.subpixel_shift_m`` so it can be recorded in metadata and
  propagated into training provenance.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from hlsgrits.cube_contract import GridSpec
from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)

#: Tolerance, in CRS units (metres for UTM), for treating two coordinates as
#: identical. 1 mm is far below any real georeferencing precision and safely
#: above float64 round-off on UTM-scale numbers.
COORD_TOL_M: float = 1e-3

#: Alignment policies.
#:
#: ``"strict"``
#:     Default. A CRS mismatch, a resolution mismatch or a sub-pixel origin
#:     offset raises :class:`GridMismatchError`. Nothing is resampled, nothing
#:     is silently approximated.
#: ``"snap"``
#:     Opt-in. Sub-pixel origin offsets are rounded to the nearest whole pixel;
#:     the unresolved residual is returned in ``subpixel_shift_m`` and logged as
#:     a warning. Still no resampling — the data is read at its native
#:     registration and merely *labelled* onto the reference grid.
AlignPolicy = Literal["strict", "snap"]

ALIGN_POLICIES: tuple[str, ...] = ("strict", "snap")


class GridMismatchError(ValueError):
    """Two grids cannot be aligned losslessly under the requested policy.

    The message always carries the measured discrepancy (CRS, resolution or
    sub-pixel offset in metres and in pixels) so the caller can decide what to
    do rather than guessing.
    """


@dataclass(frozen=True)
class GridComparison:
    """The measured relationship between two grids.

    Attributes:
        same_crs: Both grids use the same CRS.
        same_resolution: Pixel sizes agree within :data:`COORD_TOL_M`.
        same_grid: Identical CRS, transform *and* size — the grids are the same
            grid, and their ``grid_id`` values match.
        col_offset: Column offset of ``b``'s origin relative to ``a``'s, in
            pixels. Fractional when the origins are not an integer number of
            pixels apart.
        row_offset: Row offset, same convention.
        dx_m: Origin easting difference ``b - a`` in CRS units.
        dy_m: Origin northing difference ``b - a`` in CRS units.
        subpixel_x_m: Residual easting offset after removing whole pixels.
        subpixel_y_m: Residual northing offset after removing whole pixels.
        lattice_compatible: True when both sub-pixel residuals are within
            :data:`COORD_TOL_M` — i.e. an exact integer-pixel crop can align
            the two grids with no interpolation.
        reason: Human-readable summary of why the grids are not compatible,
            or ``None`` when they are.
    """

    same_crs: bool
    same_resolution: bool
    same_grid: bool
    col_offset: float
    row_offset: float
    dx_m: float
    dy_m: float
    subpixel_x_m: float
    subpixel_y_m: float
    lattice_compatible: bool
    reason: str | None = None

    def report(self) -> str:
        """Multi-line diagnostic, suitable for logs and error messages."""
        lines = [
            f"same_crs={self.same_crs} same_resolution={self.same_resolution} "
            f"same_grid={self.same_grid} lattice_compatible={self.lattice_compatible}",
            f"origin offset: dx={self.dx_m:+.4f} m ({self.col_offset:+.4f} px), "
            f"dy={self.dy_m:+.4f} m ({self.row_offset:+.4f} px)",
            f"sub-pixel residual: x={self.subpixel_x_m:+.4f} m, "
            f"y={self.subpixel_y_m:+.4f} m",
        ]
        if self.reason:
            lines.append(f"reason: {self.reason}")
        return "\n".join(lines)


def compare_grids(a: GridSpec, b: GridSpec) -> GridComparison:
    """Measure how grid ``b`` sits relative to grid ``a``.

    Pure measurement — never raises for a mismatch, never modifies anything.
    Use this for diagnostics and reporting; use :func:`require_lattice_compatible`
    when a mismatch must stop the operation.
    """
    same_crs = a.same_crs(b)
    same_res = (
        abs(a.res_x - b.res_x) < COORD_TOL_M and abs(a.res_y - b.res_y) < COORD_TOL_M
    )

    dx = b.origin_x - a.origin_x
    dy = b.origin_y - a.origin_y

    if same_res and a.res_x > 0 and a.res_y > 0:
        col_off = dx / a.res_x
        row_off = -dy / a.res_y          # rows increase southwards
        sub_x = dx - round(col_off) * a.res_x
        sub_y = dy + round(row_off) * a.res_y
        lattice = abs(sub_x) < COORD_TOL_M and abs(sub_y) < COORD_TOL_M
    else:
        col_off = row_off = float("nan")
        sub_x = dx
        sub_y = dy
        lattice = False

    same_grid = (
        same_crs
        and same_res
        and lattice
        and abs(dx) < COORD_TOL_M
        and abs(dy) < COORD_TOL_M
        and a.width == b.width
        and a.height == b.height
    )

    reason: str | None = None
    if not same_crs:
        reason = f"CRS differs: {a.crs} vs {b.crs}"
    elif not same_res:
        reason = (
            f"resolution differs: ({a.res_x:g}, {a.res_y:g}) vs "
            f"({b.res_x:g}, {b.res_y:g})"
        )
    elif not lattice:
        reason = (
            f"origins are not an integer number of pixels apart: residual "
            f"x={sub_x:+.4f} m, y={sub_y:+.4f} m at {a.res_x:g} m resolution"
        )

    return GridComparison(
        same_crs=same_crs,
        same_resolution=same_res,
        same_grid=same_grid,
        col_offset=col_off,
        row_offset=row_off,
        dx_m=dx,
        dy_m=dy,
        subpixel_x_m=sub_x,
        subpixel_y_m=sub_y,
        lattice_compatible=lattice,
        reason=reason,
    )


def lattice_compatible(a: GridSpec, b: GridSpec) -> bool:
    """True when ``a`` and ``b`` can be aligned by an exact integer-pixel crop."""
    return compare_grids(a, b).lattice_compatible


def require_lattice_compatible(
    a: GridSpec,
    b: GridSpec,
    policy: AlignPolicy = "strict",
    label_a: str = "grid A",
    label_b: str = "grid B",
) -> GridComparison:
    """Assert that two grids can be aligned under ``policy``.

    CRS and resolution mismatches are fatal under *every* policy: no policy in
    this module reprojects or rescales, so there is no honest way to continue.
    A sub-pixel origin offset is fatal under ``"strict"`` and tolerated (with a
    warning and a reported residual) under ``"snap"``.

    Returns:
        The :class:`GridComparison`, so callers can read the offsets.

    Raises:
        GridMismatchError: When the grids cannot be aligned under ``policy``.
        ValueError: When ``policy`` is not one of :data:`ALIGN_POLICIES`.
    """
    if policy not in ALIGN_POLICIES:
        raise ValueError(
            f"unknown align policy {policy!r}; expected one of {ALIGN_POLICIES}"
        )

    cmp = compare_grids(a, b)

    if not cmp.same_crs or not cmp.same_resolution:
        raise GridMismatchError(
            f"Cannot align {label_b} to {label_a} — {cmp.reason}.\n"
            f"{label_a}: {a}\n{label_b}: {b}\n"
            f"This layer never reprojects or rescales data. Regenerate one of "
            f"the products on the other's CRS/resolution, or handle the "
            f"conversion explicitly upstream."
        )

    if not cmp.lattice_compatible:
        if policy == "strict":
            raise GridMismatchError(
                f"Cannot align {label_b} to {label_a} losslessly — {cmp.reason}.\n"
                f"{label_a}: {a}\n{label_b}: {b}\n"
                f"{cmp.report()}\n"
                f"The grids share a CRS and resolution but their origins are "
                f"offset by a fraction of a pixel, so no integer crop can "
                f"register them. Options: (1) pass align_policy='snap' to "
                f"accept a whole-pixel approximation with the residual "
                f"recorded in the returned metadata, or (2) resample one "
                f"product explicitly outside this layer."
            )
        logger.warning(
            "[align] %s vs %s: sub-pixel offset x=%+.3f m y=%+.3f m accepted "
            "under policy='snap'; the returned data is NOT resampled and "
            "carries this residual registration error.",
            label_a, label_b, cmp.subpixel_x_m, cmp.subpixel_y_m,
        )

    return cmp


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Window:
    """An integer read window into a grid: ``(row_off, col_off, height, width)``.

    Always expressed in the *own* grid's pixel indices, so it can be handed
    straight to ``ds.isel(y=slice(...), x=slice(...))`` or to a Zarr slice
    without any further arithmetic.
    """

    row_off: int
    col_off: int
    height: int
    width: int

    @property
    def row_slice(self) -> slice:
        return slice(self.row_off, self.row_off + self.height)

    @property
    def col_slice(self) -> slice:
        return slice(self.col_off, self.col_off + self.width)

    @property
    def shape(self) -> tuple[int, int]:
        return (self.height, self.width)

    def is_empty(self) -> bool:
        return self.height <= 0 or self.width <= 0

    def clip_to(self, grid: GridSpec) -> "Window":
        """Clip this window to a grid's valid index range."""
        r0 = max(0, self.row_off)
        c0 = max(0, self.col_off)
        r1 = min(grid.height, self.row_off + self.height)
        c1 = min(grid.width, self.col_off + self.width)
        return Window(r0, c0, max(0, r1 - r0), max(0, c1 - c0))

    def sub_window(self, row_off: int, col_off: int, height: int, width: int) -> "Window":
        """A window *inside* this window, expressed in the parent grid's indices."""
        return Window(
            self.row_off + int(row_off),
            self.col_off + int(col_off),
            int(height),
            int(width),
        )


@dataclass(frozen=True)
class AlignedWindows:
    """Two integer windows describing the same ground area on two grids.

    ``window_a`` and ``window_b`` always have the same ``shape``, so the two
    reads produce arrays that stack directly along a new modality/band axis.

    Attributes:
        window_a: Read window into grid ``a``.
        window_b: Read window into grid ``b``.
        bounds: ``(min_x, min_y, max_x, max_y)`` of the aligned area, in the
            shared CRS, taken from grid ``a``'s registration.
        crs: The shared CRS.
        resolution: ``(res_x, res_y)``.
        comparison: The underlying :class:`GridComparison`.
        subpixel_shift_m: ``(x, y)`` residual registration error carried by this
            alignment — ``(0.0, 0.0)`` for a lattice-compatible pair, non-zero
            only under the ``"snap"`` policy. Propagate this into any metadata
            you persist.
        policy: The policy this alignment was produced under.
    """

    window_a: Window
    window_b: Window
    bounds: tuple[float, float, float, float]
    crs: str
    resolution: tuple[float, float]
    comparison: GridComparison
    subpixel_shift_m: tuple[float, float] = (0.0, 0.0)
    policy: str = "strict"

    @property
    def shape(self) -> tuple[int, int]:
        return self.window_a.shape

    def is_empty(self) -> bool:
        return self.window_a.is_empty() or self.window_b.is_empty()

    def as_metadata(self) -> dict:
        """JSON-serialisable description, for embedding in outputs."""
        return {
            "crs": str(self.crs),
            "bounds": [float(v) for v in self.bounds],
            "resolution": [float(self.resolution[0]), float(self.resolution[1])],
            "shape": [int(self.shape[0]), int(self.shape[1])],
            "align_policy": self.policy,
            "subpixel_shift_m": [
                float(self.subpixel_shift_m[0]),
                float(self.subpixel_shift_m[1]),
            ],
            "lattice_compatible": bool(self.comparison.lattice_compatible),
            "window_a": {
                "row_off": self.window_a.row_off, "col_off": self.window_a.col_off,
                "height": self.window_a.height, "width": self.window_a.width,
            },
            "window_b": {
                "row_off": self.window_b.row_off, "col_off": self.window_b.col_off,
                "height": self.window_b.height, "width": self.window_b.width,
            },
        }


def window_from_bounds(
    grid: GridSpec,
    bounds: tuple[float, float, float, float],
    clip: bool = True,
) -> Window:
    """Convert CRS-unit ``(min_x, min_y, max_x, max_y)`` into an integer window.

    The bounds are snapped *outwards* to whole pixels so the returned window
    fully contains the requested area (no silent sub-pixel cropping). Set
    ``clip=False`` to allow windows that extend past the grid, which the caller
    can then pad explicitly.
    """
    import math

    min_x, min_y, max_x, max_y = (float(v) for v in bounds)
    if max_x < min_x:
        min_x, max_x = max_x, min_x
    if max_y < min_y:
        min_y, max_y = max_y, min_y

    col0 = math.floor((min_x - grid.origin_x) / grid.res_x + COORD_TOL_M)
    col1 = math.ceil((max_x - grid.origin_x) / grid.res_x - COORD_TOL_M)
    row0 = math.floor((grid.origin_y - max_y) / grid.res_y + COORD_TOL_M)
    row1 = math.ceil((grid.origin_y - min_y) / grid.res_y - COORD_TOL_M)

    win = Window(int(row0), int(col0), int(row1 - row0), int(col1 - col0))
    return win.clip_to(grid) if clip else win


def window_bounds(grid: GridSpec, window: Window) -> tuple[float, float, float, float]:
    """The CRS-unit outer bounds of ``window`` on ``grid``."""
    min_x = grid.origin_x + window.col_off * grid.res_x
    max_x = min_x + window.width * grid.res_x
    max_y = grid.origin_y - window.row_off * grid.res_y
    min_y = max_y - window.height * grid.res_y
    return (min_x, min_y, max_x, max_y)


def intersect_windows(
    a: GridSpec,
    b: GridSpec,
    bounds: tuple[float, float, float, float] | None = None,
    policy: AlignPolicy = "strict",
    label_a: str = "grid A",
    label_b: str = "grid B",
) -> AlignedWindows:
    """Integer read windows covering the shared area of two grids.

    This is the core alignment primitive. Both returned windows have the same
    pixel shape and describe the same ground area, so:

    * reading them yields arrays that stack directly, and
    * the values are exactly the stored values — this function only computes
      indices, it never touches pixels.

    Args:
        a: Reference grid (its registration defines the output ``bounds``).
        b: Secondary grid.
        bounds: Optional region of interest, ``(min_x, min_y, max_x, max_y)`` in
            the shared CRS. When given, the result is the intersection of both
            grids *and* this ROI. When ``None``, the full overlap is used.
        policy: See :data:`AlignPolicy`.
        label_a: Name of ``a`` used in error messages (e.g. ``"S1 46SEG"``).
        label_b: Name of ``b`` used in error messages.

    Returns:
        :class:`AlignedWindows`. Check ``is_empty()`` — a disjoint pair or an
        ROI outside the overlap yields empty windows rather than an exception,
        because "no data here" is a legitimate query result.

    Raises:
        GridMismatchError: CRS/resolution mismatch (any policy), or a sub-pixel
            origin offset under ``policy="strict"``.
    """
    cmp = require_lattice_compatible(a, b, policy=policy, label_a=label_a, label_b=label_b)

    a_min_x, a_min_y, a_max_x, a_max_y = a.bounds
    b_min_x, b_min_y, b_max_x, b_max_y = b.bounds

    min_x = max(a_min_x, b_min_x)
    min_y = max(a_min_y, b_min_y)
    max_x = min(a_max_x, b_max_x)
    max_y = min(a_max_y, b_max_y)

    if bounds is not None:
        r_min_x, r_min_y, r_max_x, r_max_y = (float(v) for v in bounds)
        min_x = max(min_x, min(r_min_x, r_max_x))
        min_y = max(min_y, min(r_min_y, r_max_y))
        max_x = min(max_x, max(r_min_x, r_max_x))
        max_y = min(max_y, max(r_min_y, r_max_y))

    subpixel = (0.0, 0.0)
    if not cmp.lattice_compatible:
        # policy == "snap": keep grid a's registration and shift b by whole
        # pixels; the residual is reported, never silently absorbed.
        subpixel = (cmp.subpixel_x_m, cmp.subpixel_y_m)

    if max_x <= min_x or max_y <= min_y:
        empty = Window(0, 0, 0, 0)
        return AlignedWindows(
            window_a=empty, window_b=empty,
            bounds=(min_x, min_y, max_x, max_y),
            crs=a.crs, resolution=(a.res_x, a.res_y),
            comparison=cmp, subpixel_shift_m=subpixel, policy=policy,
        )

    # Snap the shared area onto grid a's lattice, then express the identical
    # ground area on grid b. Under "snap" the fractional part of b's offset is
    # dropped by round(), which is exactly the declared approximation.
    win_a = window_from_bounds(a, (min_x, min_y, max_x, max_y), clip=True)
    aligned_bounds = window_bounds(a, win_a)

    col_shift = round(cmp.col_offset) if cmp.col_offset == cmp.col_offset else 0
    row_shift = round(cmp.row_offset) if cmp.row_offset == cmp.row_offset else 0
    win_b = Window(
        row_off=win_a.row_off - int(row_shift),
        col_off=win_a.col_off - int(col_shift),
        height=win_a.height,
        width=win_a.width,
    )

    # Shrink both windows to whatever fits inside *both* grids, keeping shapes equal.
    clipped_b = win_b.clip_to(b)
    if clipped_b.shape != win_b.shape:
        d_row = clipped_b.row_off - win_b.row_off
        d_col = clipped_b.col_off - win_b.col_off
        win_a = Window(
            win_a.row_off + d_row, win_a.col_off + d_col,
            clipped_b.height, clipped_b.width,
        ).clip_to(a)
        win_b = Window(
            clipped_b.row_off, clipped_b.col_off, win_a.height, win_a.width,
        )
        aligned_bounds = window_bounds(a, win_a)

    return AlignedWindows(
        window_a=win_a, window_b=win_b,
        bounds=aligned_bounds,
        crs=a.crs, resolution=(a.res_x, a.res_y),
        comparison=cmp, subpixel_shift_m=subpixel, policy=policy,
    )


def describe_tile_alignment(
    grids: "dict[str, GridSpec]",
    reference: str | None = None,
) -> dict:
    """Pairwise alignment report for several named grids on one tile.

    Handy for the CLI (``hlsgrits align check``) and for provenance: it answers
    "can these products be stacked, and if not, why not" for every pair without
    reading a single pixel.
    """
    names = list(grids)
    ref = reference or (names[0] if names else None)
    out: dict = {"reference": ref, "grids": {}, "pairs": {}}
    for n, g in grids.items():
        out["grids"][n] = {
            "crs": str(g.crs), "width": g.width, "height": g.height,
            "origin": [g.origin_x, g.origin_y],
            "resolution": [g.res_x, g.res_y],
            "grid_id": (g.grid_id() if g.tile_id else None),
        }
    for i, n1 in enumerate(names):
        for n2 in names[i + 1:]:
            cmp = compare_grids(grids[n1], grids[n2])
            out["pairs"][f"{n1}|{n2}"] = {
                "same_grid": cmp.same_grid,
                "lattice_compatible": cmp.lattice_compatible,
                "dx_m": cmp.dx_m, "dy_m": cmp.dy_m,
                "col_offset_px": cmp.col_offset, "row_offset_px": cmp.row_offset,
                "subpixel_x_m": cmp.subpixel_x_m, "subpixel_y_m": cmp.subpixel_y_m,
                "reason": cmp.reason,
            }
    return out


__all__ = [
    "COORD_TOL_M", "AlignPolicy", "ALIGN_POLICIES", "GridMismatchError",
    "GridComparison", "compare_grids", "lattice_compatible",
    "require_lattice_compatible",
    "Window", "AlignedWindows", "window_from_bounds", "window_bounds",
    "intersect_windows", "describe_tile_alignment",
]

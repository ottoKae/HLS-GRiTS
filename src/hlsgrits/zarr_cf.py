"""
zarr_cf.py
==========
CF grid-mapping helpers for HLS Zarr stores.

A functional port of S1-GRiTS ``s1grits/zarr_cf.py``. Keeping the two identical
is what lets a generic reader (GDAL, QGIS, rioxarray, ``xr.open_zarr`` +
``rio.write_crs``) pick up the CRS from an HLS store exactly the way it does
from an S1 store, instead of relying on the private ``group.attrs['crs']``
string that only these two packages understand.

The port is deliberate duplication: the two repositories must stay independent,
so the contract is enforced by identical *behaviour*, verified by
``tests/test_zarr_schema_contract.py``, not by a shared import.
"""

from __future__ import annotations

from typing import Any

from hlsgrits.cube_contract import band_data_vars

__all__ = ["add_cf_grid_mapping", "band_data_vars", "read_grid_mapping_crs"]


def add_cf_grid_mapping(group: Any, target_crs: str) -> None:
    """Write a CF-compliant grid mapping onto an already-populated Zarr group.

    Adds a scalar ``spatial_ref`` variable carrying ``grid_mapping_name`` plus
    the full ``crs_wkt`` (via :meth:`pyproj.CRS.to_cf`), sets
    ``grid_mapping='spatial_ref'`` on every 3-D data band, and stamps CF
    ``standard_name`` / ``long_name`` / ``units`` / ``axis`` onto the ``x`` and
    ``y`` coordinates.

    Call once at store creation, after the coordinate and band arrays exist, and
    again whenever new band arrays are added (it is idempotent).

    Args:
        group: An open, writable ``zarr.Group``.
        target_crs: Any pyproj-recognised CRS string, e.g. ``"EPSG:32650"``.
    """
    from pyproj import CRS as _PyCRS

    crs_obj = _PyCRS.from_user_input(str(target_crs))
    cf = crs_obj.to_cf()
    is_geographic = crs_obj.is_geographic
    if is_geographic:
        x_std, y_std, units = "longitude", "latitude", "degrees"
    else:
        x_std, y_std, units = (
            "projection_x_coordinate",
            "projection_y_coordinate",
            "metre",
        )

    if "x" in group:
        _ax = group["x"]
        _ax.attrs["standard_name"] = x_std
        _ax.attrs["long_name"] = "x coordinate of projection"
        _ax.attrs["units"] = units
        _ax.attrs["axis"] = "X"
    if "y" in group:
        _ay = group["y"]
        _ay.attrs["standard_name"] = y_std
        _ay.attrs["long_name"] = "y coordinate of projection"
        _ay.attrs["units"] = units
        _ay.attrs["axis"] = "Y"

    sr = group.create_array(
        "spatial_ref", shape=(), dtype="int64", overwrite=True, dimension_names=[]
    )
    sr[...] = 0
    sr.attrs["_ARRAY_DIMENSIONS"] = []
    for k, v in cf.items():
        sr.attrs[k] = v
    # GDAL convention duplicates the WKT under the variable's own name.
    if cf.get("crs_wkt"):
        sr.attrs.setdefault("spatial_ref", cf["crs_wkt"])
    if "grid_mapping_name" not in sr.attrs:
        sr.attrs["grid_mapping_name"] = (
            "latitude_longitude" if is_geographic else "transverse_mercator"
        )

    for name in band_data_vars(group):
        group[name].attrs["grid_mapping"] = "spatial_ref"


def read_grid_mapping_crs(group: Any) -> str | None:
    """Recover a CRS string from a store, preferring the CF grid mapping.

    Order: the ``spatial_ref`` variable's ``crs_wkt``, then the root
    ``crs`` attribute. Returns ``None`` when neither is present.
    """
    try:
        if "spatial_ref" in group:
            wkt = group["spatial_ref"].attrs.get("crs_wkt") or group[
                "spatial_ref"
            ].attrs.get("spatial_ref")
            if wkt:
                from pyproj import CRS as _PyCRS

                crs = _PyCRS.from_user_input(str(wkt))
                auth = crs.to_authority()
                return f"{auth[0]}:{auth[1]}" if auth else str(wkt)
    except Exception:
        pass
    val = group.attrs.get("crs")
    return str(val) if val else None

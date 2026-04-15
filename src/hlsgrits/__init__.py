"""
HLS-GRiTS-core

Monthly HLS (Harmonized Landsat Sentinel-2) composites as COG + Zarr per MGRS tile.
"""

from hlsgrits.__version__ import __version__, __version_info__

__all__ = [
    "__version__",
    "__version_info__",
    "run_multi_mgrs_monthly_workflow",
]

_LAZY: dict[str, str] = {
    "run_multi_mgrs_monthly_workflow": "hlsgrits.workflow",
    "build_hls_monthly_cog_and_zarr_tile": "hlsgrits.hls_io",
    "search_hls_granules": "hlsgrits.hls_search",
    "HLSGranule": "hlsgrits.hls_search",
}


def __getattr__(name: str):
    if name in _LAZY:
        import importlib
        mod = importlib.import_module(_LAZY[name])
        return getattr(mod, name)
    raise AttributeError(f"module 'hlsgrits' has no attribute {name!r}")

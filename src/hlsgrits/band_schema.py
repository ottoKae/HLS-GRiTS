"""
band_schema.py
==============
Frozen band schema governance for HLS-GRiTS-core.

The HLS band list is FIXED and versioned.  Only bands defined in the core
schema (below) may be requested in YAML configuration for download or
processing.  The core list is never extended in place: any future band
addition ships as a *versioned extension file* loaded explicitly via
:func:`load_band_extension`, so existing catalogs, Zarr stores and STAC
collections keep a stable, reproducible meaning.

Naming: two equivalent families are accepted in configs —

  - physical names (canonical):   Coastal, Blue, Green, Red, NIR,
                                  SWIR1, SWIR2, Cirrus
  - L30-style logical names:      B01, B02, B03, B04, B05, B06, B07, B09

Both resolve to the same 8 harmonized bands.  The S30 file-level aliasing
(B05→B8A etc.) is a separate download-time concern handled by
``hls_search.HLS_BAND_ALIAS`` and is NOT part of this schema.

Usage::

    from hlsgrits.band_schema import validate_spectral_bands, validate_config_bands

    canonical = validate_spectral_bands(["B02", "Red", "NIR"])
    # → ["Blue", "Red", "NIR"]

    validate_config_bands(config)   # fail-fast at config load time
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from hlsgrits.logger_config import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Core schema v1 — FROZEN.  Do not add, remove, or rename entries.
# New bands go into a versioned extension file (see load_band_extension).
# ---------------------------------------------------------------------------

BAND_SCHEMA_NAME = "hls-core-bands"
BAND_SCHEMA_VERSION = "1.0"

#: Canonical spectral band names (physical naming), in wavelength order.
CORE_SPECTRAL_BANDS: tuple[str, ...] = (
    "Coastal", "Blue", "Green", "Red", "NIR", "SWIR1", "SWIR2", "Cirrus",
)

#: L30-style logical aliases accepted in configs, mapped to canonical names.
LEGACY_BAND_ALIASES: dict[str, str] = {
    "B01": "Coastal",
    "B02": "Blue",
    "B03": "Green",
    "B04": "Red",
    "B05": "NIR",
    "B06": "SWIR1",
    "B07": "SWIR2",
    "B09": "Cirrus",
}

#: QA input band (downloadable alongside spectral bands).
QA_BANDS: tuple[str, ...] = ("Fmask",)

#: Derived per-pixel QA layers written by the compositing pipeline.
DERIVED_QA_BANDS: tuple[str, ...] = ("valid_obs", "data_source")

#: Spectral indices computable from the core bands.
CORE_INDICES: tuple[str, ...] = ("NDVI", "EVI", "NDWI", "NDBI", "NBR")


class BandSchemaError(ValueError):
    """Raised when a config requests bands outside the frozen schema."""


@dataclass(frozen=True)
class BandSchema:
    """An immutable band schema: the frozen core, or core + one extension."""

    name: str
    version: str
    spectral_bands: tuple[str, ...]
    aliases: dict[str, str] = field(default_factory=dict)
    extends: str | None = None

    def canonicalize(self, band: str) -> str:
        """Resolve a config band name to its canonical form (raises if unknown)."""
        if band in self.spectral_bands or band in QA_BANDS:
            return band
        if band in self.aliases:
            return self.aliases[band]
        raise BandSchemaError(
            f"Band '{band}' is not part of the {self.name}@{self.version} schema. "
            f"Allowed spectral bands: {list(self.spectral_bands)} "
            f"(aliases: {sorted(self.aliases)}), QA: {list(QA_BANDS)}. "
            f"New bands must be added via a versioned extension file "
            f"(hlsgrits.band_schema.load_band_extension), not by editing configs "
            f"with unknown names."
        )


#: The frozen core schema instance.
CORE_SCHEMA = BandSchema(
    name=BAND_SCHEMA_NAME,
    version=BAND_SCHEMA_VERSION,
    spectral_bands=CORE_SPECTRAL_BANDS,
    aliases=dict(LEGACY_BAND_ALIASES),
)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def validate_spectral_bands(
    bands: list[str] | tuple[str, ...],
    schema: BandSchema = CORE_SCHEMA,
) -> list[str]:
    """
    Validate a config band list against the (frozen) schema and return the
    canonicalized list (order preserved, duplicates rejected).

    Raises:
        BandSchemaError: On unknown band names or duplicates after
            canonicalization (e.g. both "B05" and "NIR" requested).
    """
    unknown = [
        b for b in bands
        if b not in schema.spectral_bands
        and b not in schema.aliases
        and b not in QA_BANDS
    ]
    if unknown:
        raise BandSchemaError(
            f"Unknown band(s) {unknown} — not in the {schema.name}@{schema.version} "
            f"schema. Allowed: {list(schema.spectral_bands)} "
            f"(aliases: {sorted(schema.aliases)}), QA: {list(QA_BANDS)}. "
            f"The core band list is frozen; new bands require a versioned "
            f"extension (see hlsgrits.band_schema.load_band_extension)."
        )
    canonical = [schema.canonicalize(b) for b in bands]
    seen: set[str] = set()
    dupes = [b for b in canonical if b in seen or seen.add(b)]  # type: ignore[func-returns-value]
    if dupes:
        raise BandSchemaError(
            f"Duplicate band(s) after canonicalization: {sorted(set(dupes))}. "
            f"Do not mix alias and canonical names for the same band."
        )
    return canonical


def validate_indices(indices: list[str] | tuple[str, ...]) -> list[str]:
    """Validate requested spectral indices against the core index list."""
    unknown = [i for i in indices if i not in CORE_INDICES]
    if unknown:
        raise BandSchemaError(
            f"Unknown index/indices {unknown}. Allowed: {list(CORE_INDICES)}."
        )
    return list(indices)


def validate_config_bands(config: dict[str, Any], schema: BandSchema = CORE_SCHEMA) -> None:
    """
    Fail-fast validation of every band list in a workflow config:

      - ``processing.spectral_bands``
      - ``processing.indices``
      - ``scenes.bands``

    Missing sections are skipped (defaults are schema-conformant).

    Raises:
        BandSchemaError: If any list references a band outside the schema.
    """
    processing = config.get("processing") or {}
    scenes = config.get("scenes") or {}

    spectral = processing.get("spectral_bands")
    if spectral:
        validate_spectral_bands(spectral, schema=schema)

    indices = processing.get("indices")
    if indices:
        validate_indices(indices)

    scene_bands = scenes.get("bands")
    if scene_bands:
        validate_spectral_bands(scene_bands, schema=schema)


# ---------------------------------------------------------------------------
# Versioned extensions
# ---------------------------------------------------------------------------

def load_band_extension(path: str | Path) -> BandSchema:
    """
    Load a versioned band extension YAML and return a NEW BandSchema
    (core + extension).  The core schema object is never mutated.

    Extension file format::

        extends: hls-core-bands        # must match core schema name
        name: hls-thermal-bands        # extension identity
        version: "1.1"                 # must differ from core version
        bands:
          - name: Thermal1             # must not collide with core names
            l30: B10
            s30: null                  # band may be absent from one sensor
            wavelength_um: [10.6, 11.19]

    Raises:
        BandSchemaError: On name collisions, missing fields, or a
            version identical to the core version.
    """
    path = Path(path)
    with open(path, "r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)

    if not isinstance(data, dict):
        raise BandSchemaError(f"Invalid band extension file: {path}")
    if data.get("extends") != BAND_SCHEMA_NAME:
        raise BandSchemaError(
            f"{path}: 'extends' must be '{BAND_SCHEMA_NAME}', "
            f"got {data.get('extends')!r}"
        )
    version = str(data.get("version", ""))
    if not version or version == BAND_SCHEMA_VERSION:
        raise BandSchemaError(
            f"{path}: extension 'version' must be set and differ from the "
            f"core version {BAND_SCHEMA_VERSION!r}"
        )
    ext_bands: list[str] = []
    for entry in data.get("bands", []):
        name = entry.get("name") if isinstance(entry, dict) else None
        if not name:
            raise BandSchemaError(f"{path}: every extension band needs a 'name'")
        if (name in CORE_SPECTRAL_BANDS or name in LEGACY_BAND_ALIASES
                or name in QA_BANDS or name in ext_bands):
            raise BandSchemaError(
                f"{path}: extension band '{name}' collides with an existing name"
            )
        ext_bands.append(name)
    if not ext_bands:
        raise BandSchemaError(f"{path}: extension defines no bands")

    logger.info(
        "Loaded band extension %s@%s (+%d band(s): %s) on top of %s@%s",
        data.get("name", path.stem), version, len(ext_bands), ext_bands,
        BAND_SCHEMA_NAME, BAND_SCHEMA_VERSION,
    )
    return BandSchema(
        name=str(data.get("name", path.stem)),
        version=version,
        spectral_bands=CORE_SPECTRAL_BANDS + tuple(ext_bands),
        aliases=dict(LEGACY_BAND_ALIASES),
        extends=BAND_SCHEMA_NAME,
    )

"""
Tests for the frozen band schema (band_schema.py) and the cross-repo
grid_id parity contract with S1-GRiTS.
"""

from __future__ import annotations

import textwrap

import pytest

from hlsgrits.band_schema import (
    BAND_SCHEMA_VERSION,
    CORE_SCHEMA,
    CORE_SPECTRAL_BANDS,
    BandSchemaError,
    load_band_extension,
    validate_config_bands,
    validate_indices,
    validate_spectral_bands,
)


# ---------------------------------------------------------------------------
# Cross-repo grid_id parity anchor
# ---------------------------------------------------------------------------

def test_grid_id_parity_with_s1grits():
    """make_grid_id here is a maintained copy of the S1-GRiTS algorithm.
    S1-GRiTS asserts the identical literal in
    tests/test_multisource_federated_catalog.py — together the two tests
    lock cross-repo pixel-registration key parity."""
    pytest.importorskip("pyproj")
    from hlsgrits.canonical_catalog import make_grid_id

    grid_id = make_grid_id(
        "17MPU", "EPSG:32617",
        [30.0, 0.0, 199980.0, 0.0, -30.0, 9100000.0],
        3660, 3660, resolution=[30.0, 30.0], version=1,
    )
    assert grid_id == "338a494e1f0b"


# ---------------------------------------------------------------------------
# Frozen core schema
# ---------------------------------------------------------------------------

def test_core_schema_is_frozen_8_bands():
    assert CORE_SPECTRAL_BANDS == (
        "Coastal", "Blue", "Green", "Red", "NIR", "SWIR1", "SWIR2", "Cirrus",
    )
    assert BAND_SCHEMA_VERSION == "1.0"
    with pytest.raises(Exception):  # frozen dataclass
        CORE_SCHEMA.version = "2.0"  # type: ignore[misc]


def test_validate_physical_names_pass_through():
    assert validate_spectral_bands(["Blue", "Red", "NIR"]) == ["Blue", "Red", "NIR"]


def test_validate_legacy_aliases_canonicalized():
    assert validate_spectral_bands(["B02", "B05", "B07"]) == ["Blue", "NIR", "SWIR2"]


def test_fmask_allowed_in_scene_bands():
    assert validate_spectral_bands(["Red", "NIR", "Fmask"]) == ["Red", "NIR", "Fmask"]


def test_unknown_band_rejected():
    with pytest.raises(BandSchemaError, match="B8A"):
        validate_spectral_bands(["Blue", "B8A"])  # S30 file suffix, not a logical band
    with pytest.raises(BandSchemaError, match="Thermal"):
        validate_spectral_bands(["Thermal"])


def test_mixed_alias_and_canonical_duplicate_rejected():
    with pytest.raises(BandSchemaError, match="Duplicate"):
        validate_spectral_bands(["B05", "NIR"])


def test_validate_indices():
    assert validate_indices(["NDVI", "NBR"]) == ["NDVI", "NBR"]
    with pytest.raises(BandSchemaError, match="SAVI"):
        validate_indices(["SAVI"])


def test_validate_config_bands_full_config():
    config = {
        "processing": {
            "spectral_bands": ["Coastal", "Blue", "Green", "Red",
                               "NIR", "SWIR1", "SWIR2", "Cirrus"],
            "indices": ["NDVI", "EVI"],
        },
        "scenes": {"bands": ["B02", "B03", "B04", "B05", "Fmask"]},
    }
    validate_config_bands(config)  # must not raise


def test_validate_config_bands_rejects_unknown():
    with pytest.raises(BandSchemaError):
        validate_config_bands({"processing": {"spectral_bands": ["Blue", "PANCHRO"]}})


def test_validate_config_bands_tolerates_missing_sections():
    validate_config_bands({})
    validate_config_bands({"processing": None, "scenes": None})


# ---------------------------------------------------------------------------
# Versioned extensions
# ---------------------------------------------------------------------------

VALID_EXTENSION = textwrap.dedent("""\
    extends: hls-core-bands
    name: hls-thermal-bands
    version: "1.1"
    bands:
      - name: Thermal1
        l30: B10
        s30: null
        wavelength_um: [10.6, 11.19]
""")


def test_load_band_extension(tmp_path):
    ext_file = tmp_path / "ext.yaml"
    ext_file.write_text(VALID_EXTENSION, encoding="utf-8")
    schema = load_band_extension(ext_file)

    # Extended schema accepts the new band...
    assert validate_spectral_bands(["Blue", "Thermal1"], schema=schema) == [
        "Blue", "Thermal1",
    ]
    # ...but the frozen core schema still rejects it.
    with pytest.raises(BandSchemaError):
        validate_spectral_bands(["Thermal1"])
    # Core schema object was not mutated.
    assert "Thermal1" not in CORE_SPECTRAL_BANDS
    assert CORE_SCHEMA.spectral_bands == CORE_SPECTRAL_BANDS


def test_extension_rejects_core_name_collision(tmp_path):
    ext_file = tmp_path / "bad.yaml"
    ext_file.write_text(VALID_EXTENSION.replace("Thermal1", "NIR"), encoding="utf-8")
    with pytest.raises(BandSchemaError, match="collides"):
        load_band_extension(ext_file)


def test_extension_rejects_same_version(tmp_path):
    ext_file = tmp_path / "bad.yaml"
    ext_file.write_text(VALID_EXTENSION.replace('"1.1"', '"1.0"'), encoding="utf-8")
    with pytest.raises(BandSchemaError, match="version"):
        load_band_extension(ext_file)


def test_extension_rejects_wrong_extends(tmp_path):
    ext_file = tmp_path / "bad.yaml"
    ext_file.write_text(
        VALID_EXTENSION.replace("hls-core-bands", "something-else"), encoding="utf-8"
    )
    with pytest.raises(BandSchemaError, match="extends"):
        load_band_extension(ext_file)

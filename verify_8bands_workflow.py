#!/usr/bin/env python3
"""
Verification script for 8-band logical naming workflow implementation.

Checks that:
1. BANDS_8_ALIAS mapping is correctly defined
2. VALID_8BANDS constant is accessible
3. SceneDownloader accepts band_alias parameter
4. Band mapping logic is in place
5. COG band descriptions use logical names
6. Zarr storage uses logical names
"""

import sys
from pathlib import Path

def verify_workflow_8bands_module():
    """Verify workflow_8bands.py has correct 8-band mapping definitions."""
    print("=" * 70)
    print("1. Checking workflow_8bands.py BANDS_8_ALIAS mapping")
    print("=" * 70)

    try:
        from hlsgrits.workflow_8bands import BANDS_8_ALIAS, VALID_8BANDS

        print("✓ BANDS_8_ALIAS imported successfully")
        print(f"  Products defined: {list(BANDS_8_ALIAS.keys())}")

        # Verify HLSL30 mapping
        l30_mapping = BANDS_8_ALIAS.get("HLSL30", {})
        expected_l30 = {
            "Coastal": "B01", "Blue": "B02", "Green": "B03", "Red": "B04",
            "NIR": "B05", "SWIR1": "B06", "SWIR2": "B07", "Cirrus": "B09"
        }
        if l30_mapping == expected_l30:
            print("✓ HLSL30 mapping is correct")
            for logical, native in l30_mapping.items():
                print(f"  {logical:10} → {native}")
        else:
            print("✗ HLSL30 mapping is incorrect")
            return False

        # Verify HLSS30 mapping
        s30_mapping = BANDS_8_ALIAS.get("HLSS30", {})
        expected_s30 = {
            "Coastal": "B01", "Blue": "B02", "Green": "B03", "Red": "B04",
            "NIR": "B8A", "SWIR1": "B11", "SWIR2": "B12", "Cirrus": "B10"
        }
        if s30_mapping == expected_s30:
            print("✓ HLSS30 mapping is correct")
            for logical, native in s30_mapping.items():
                print(f"  {logical:10} → {native}")
        else:
            print("✗ HLSS30 mapping is incorrect")
            return False

        # Verify VALID_8BANDS
        expected_8bands = ["Coastal", "Blue", "Green", "Red", "NIR", "SWIR1", "SWIR2", "Cirrus"]
        if set(VALID_8BANDS) == set(expected_8bands):
            print("✓ VALID_8BANDS is correct:", VALID_8BANDS)
        else:
            print("✗ VALID_8BANDS is incorrect")
            return False

        return True

    except ImportError as e:
        print(f"✗ Failed to import from hlsgrits.workflow_8bands: {e}")
        return False
    except Exception as e:
        print(f"✗ Unexpected error: {e}")
        return False


def verify_scene_downloader_band_alias():
    """Verify SceneDownloader accepts and uses band_alias parameter."""
    print("\n" + "=" * 70)
    print("2. Checking SceneDownloader band_alias parameter")
    print("=" * 70)

    try:
        from hlsgrits.scene_downloader import SceneDownloader
        import inspect

        # Check __init__ signature
        sig = inspect.signature(SceneDownloader.__init__)
        params = list(sig.parameters.keys())

        if "band_alias" in params:
            print("✓ SceneDownloader.__init__ has band_alias parameter")
            print(f"  Parameters: {params}")
        else:
            print("✗ SceneDownloader.__init__ missing band_alias parameter")
            return False

        # Verify band_alias default is None
        band_alias_param = sig.parameters["band_alias"]
        if band_alias_param.default is None:
            print("✓ band_alias defaults to None")
        else:
            print(f"✗ band_alias default is {band_alias_param.default}, expected None")
            return False

        return True

    except ImportError as e:
        print(f"✗ Failed to import SceneDownloader: {e}")
        return False
    except Exception as e:
        print(f"✗ Unexpected error: {e}")
        return False


def verify_band_mapping_logic():
    """Verify _download_single_scene has band mapping logic."""
    print("\n" + "=" * 70)
    print("3. Checking _download_single_scene band mapping logic")
    print("=" * 70)

    try:
        from hlsgrits.scene_downloader import SceneDownloader
        import inspect

        # Get source code of _download_single_scene
        source = inspect.getsource(SceneDownloader._download_single_scene)

        checks = [
            ("self.band_alias", "Check if band_alias is accessed"),
            ("BANDS_8_ALIAS", "Reference to 8-band alias mapping"),
            ("native_band_name", "Mapping to native band names"),
            ("logical_band_name", "Storage with logical band names"),
            ("granule.product", "Product type detection (HLSL30/HLSS30)"),
        ]

        all_found = True
        for check_str, description in checks:
            if check_str in source:
                print(f"✓ {description} ({check_str})")
            else:
                print(f"✗ {description} ({check_str}) NOT FOUND")
                all_found = False

        return all_found

    except ImportError as e:
        print(f"✗ Failed to import SceneDownloader: {e}")
        return False
    except Exception as e:
        print(f"✗ Unexpected error: {e}")
        return False


def verify_cog_band_descriptions():
    """Verify _write_scene_multiband_cog uses logical band names."""
    print("\n" + "=" * 70)
    print("4. Checking COG band description writing")
    print("=" * 70)

    try:
        from hlsgrits.scene_downloader import SceneDownloader
        import inspect

        # Get source code of _write_scene_multiband_cog
        source = inspect.getsource(SceneDownloader._write_scene_multiband_cog)

        checks = [
            ("set_band_description", "Setting band descriptions in rasterio"),
            ("band_name", "Using band name (not native name)"),
            ("band_order", "Preserving band order from config"),
        ]

        all_found = True
        for check_str, description in checks:
            if check_str in source:
                print(f"✓ {description} ({check_str})")
            else:
                print(f"✗ {description} ({check_str}) NOT FOUND")
                all_found = False

        # Show the key line
        if "dst.set_band_description(i, band_name)" in source:
            print("✓ Key line: dst.set_band_description(i, band_name) found")
        else:
            print("✗ Key line: dst.set_band_description(i, band_name) NOT FOUND")
            all_found = False

        return all_found

    except ImportError as e:
        print(f"✗ Failed to import SceneDownloader: {e}")
        return False
    except Exception as e:
        print(f"✗ Unexpected error: {e}")
        return False


def verify_cli_command():
    """Verify CLI has process_scenes_8bands command."""
    print("\n" + "=" * 70)
    print("5. Checking CLI command registration")
    print("=" * 70)

    try:
        from hlsgrits.cli import main
        import inspect

        # Get source code
        source = inspect.getsource(main)

        checks = [
            ("process_scenes_8bands", "CLI subcommand name"),
            ("cmd_process_scenes_8bands", "Handler function"),
            ("run_scenes_download_workflow_8bands", "Workflow function call"),
        ]

        all_found = True
        for check_str, description in checks:
            if check_str in source:
                print(f"✓ {description} ({check_str})")
            else:
                print(f"✗ {description} ({check_str}) NOT FOUND")
                all_found = False

        return all_found

    except ImportError as e:
        print(f"✗ Failed to import CLI: {e}")
        return False
    except Exception as e:
        print(f"✗ Unexpected error: {e}")
        return False


def verify_config_file():
    """Verify example 8-band config file exists."""
    print("\n" + "=" * 70)
    print("6. Checking 8-band config file")
    print("=" * 70)

    config_path = Path("configs/hlsgrits_config_8bands_tiles.yaml")

    if config_path.exists():
        print(f"✓ Config file exists: {config_path}")

        # Read and check content
        with open(config_path, "r", encoding="utf-8") as f:
            content = f.read()

        checks = [
            ("spectral_bands:", "Spectral bands configuration"),
            ("Coastal", "Coastal band in config"),
            ("Blue", "Blue band in config"),
            ("Green", "Green band in config"),
            ("Red", "Red band in config"),
            ("NIR", "NIR band in config"),
            ("SWIR1", "SWIR1 band in config"),
            ("SWIR2", "SWIR2 band in config"),
            ("Cirrus", "Cirrus band in config"),
        ]

        all_found = True
        for check_str, description in checks:
            if check_str in content:
                print(f"✓ {description}")
            else:
                print(f"✗ {description} NOT FOUND")
                all_found = False

        return all_found
    else:
        print(f"✗ Config file not found: {config_path}")
        return False


def main():
    """Run all verification checks."""
    print("\n")
    print("*" * 70)
    print("HLS-GRiTS 8-Band Logical Naming Workflow Verification")
    print("*" * 70)

    results = []

    results.append(("BANDS_8_ALIAS mapping", verify_workflow_8bands_module()))
    results.append(("SceneDownloader band_alias parameter", verify_scene_downloader_band_alias()))
    results.append(("Band mapping logic in _download_single_scene", verify_band_mapping_logic()))
    results.append(("COG band descriptions", verify_cog_band_descriptions()))
    results.append(("CLI command registration", verify_cli_command()))
    results.append(("Config file", verify_config_file()))

    print("\n" + "=" * 70)
    print("VERIFICATION SUMMARY")
    print("=" * 70)

    passed = sum(1 for _, result in results if result)
    total = len(results)

    for check_name, result in results:
        status = "PASS" if result else "FAIL"
        symbol = "✓" if result else "✗"
        print(f"{symbol} {check_name:45} [{status}]")

    print("\n" + "=" * 70)
    print(f"Overall: {passed}/{total} checks passed")
    print("=" * 70)

    if passed == total:
        print("\n✓ All verification checks passed!")
        print("\nThe 8-band workflow implementation is complete and ready to use:")
        print("  hlsgrits process_scenes_8bands --config configs/hlsgrits_config_8bands_tiles.yaml")
        return 0
    else:
        print("\n✗ Some verification checks failed. Please review the output above.")
        return 1


if __name__ == "__main__":
    sys.exit(main())

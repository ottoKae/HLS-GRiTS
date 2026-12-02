"""Offline checks for the installed distribution and its public examples."""

from importlib.metadata import version
from pathlib import Path
import re
import subprocess
import sys
import tomllib

import numpy as np
import pytest

from hlsgrits import __version__
from hlsgrits.cloud_mask import make_valid_mask_from_config
from hlsgrits.stac_writer import build_monthly_stac_item, build_scene_stac_item
from hlsgrits.workflow import enumerate_mgrs_tiles, load_config
from hlsgrits.workflow_8bands import _validate_8bands_config

ROOT = Path(__file__).resolve().parents[1]


def test_installed_cli_version(tmp_path):
    result = subprocess.run(
        [sys.executable, "-m", "hlsgrits", "--version"],
        cwd=tmp_path, check=True, capture_output=True, text=True,
    )
    assert result.stdout.strip() == f"hlsgrits {version('hls-grits')}"
    assert __version__ == version("hls-grits")


@pytest.mark.parametrize("filename", [
    "hlsgrits_config_example_tiles.yaml", "hlsgrits_config_8bands_tiles.yaml",
])
def test_public_config(filename):
    config = load_config(ROOT / "configs" / filename)
    assert enumerate_mgrs_tiles(config) == ["46SEG"]
    assert config["output"]["base_dir"].startswith("./output")
    if "8bands" in filename:
        _validate_8bands_config(config)
    quality = np.array([[0, 2, 4, 8, 32, 64, 255]], dtype=np.uint8)
    np.testing.assert_array_equal(
        make_valid_mask_from_config(quality, config),
        [[True, False, False, False, True, True, False]],
    )


def test_documented_configs_exist():
    for path in [ROOT / "README.md", ROOT / "README.zh-CN.md", ROOT / "docs/cli_reference.md"]:
        filenames = re.findall(r"hlsgrits_config_[\w]+\.yaml", path.read_text(encoding="utf-8"))
        assert filenames
        for filename in filenames:
            assert (ROOT / "configs" / filename).is_file(), (path.name, filename)


def test_public_package_contacts():
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    for contact in metadata["authors"] + metadata["maintainers"]:
        assert "email" not in contact or contact["email"].endswith("@users.noreply.github.com")


@pytest.mark.skipif(not (ROOT / ".git").exists(), reason="requires a Git checkout")
def test_publication_ignore_boundary():
    private = [
        ".env.production", ".netrc", "_netrc", ".urs_cookies", "private.key",
        "configs/local/run.yaml", "configs/run.local.yaml", ".claude/settings.json",
        ".codex/session.json", "docs/_work/audit.md", "archive/report.md",
        "IMPLEMENTATION_SUMMARY.md", "logs/run.log", "dist/package.whl",
    ]
    public = [
        "README.md", "README.zh-CN.md", "CONTRIBUTING.md", "docs/provenance.md",
        "configs/hlsgrits_config_example_tiles.yaml", "src/hlsgrits/data/s1_mgrs.parquet",
    ]
    result = subprocess.run(
        ["git", "check-ignore", "--no-index", "--stdin", "-z"], cwd=ROOT,
        input=("\0".join(private + public) + "\0").encode(), capture_output=True, check=True,
    )
    assert set(result.stdout.decode().rstrip("\0").split("\0")) == set(private)


def test_stac_software_version():
    grid = dict(
        tile_id="46SEG", crs="EPSG:32646",
        transform=[30, 0, 500000, 0, -30, 4200000],
        width=2, height=2, bands=["B04"],
    )
    scene = build_scene_stac_item(
        **grid, granule_id="HLS.L30.T46SEG.2024153T042017.v2.0", sensor="L30",
        datetime_str="2024-06-01T04:20:17Z", cloud_cover=0, valid_pixel_pct=100,
    )
    monthly = build_monthly_stac_item(
        **grid, month="2024-06", n_scenes=3, mean_cloud_cover=0, mean_valid_pct=100,
    )
    for item in [scene, monthly]:
        assert item["properties"]["processing:software"] == {"hlsgrits": version("hls-grits")}

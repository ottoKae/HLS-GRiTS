# Changelog

## Unreleased

- Apply the [GRiTS Noncommercial Software License 1.0](LICENSE) to project-owned
  code starting with `0.2.1`. Commercial use and paid delivery are
  prohibited. Prior grants and third-party terms remain in force.

## 0.2.0

- Publish under the HLS-GRiTS repository and `hls-grits` distribution names;
  keep `import hlsgrits`, the `hlsgrits` command and existing output identifiers.
- Provide portable monthly and eight-band scene examples, complete the CLI
  documentation, and describe bitfield masks and optional GDAL system tools.
- Include Pillow for previews and explicitly select source distribution content.
- Use one version definition for package metadata, CLI output and STAC software
  provenance.
- Make the WKT regression independent of an unbundled legacy LUT; use explicit
  product paths and full grid comparisons for optional HLS/S1 integration tests.
- Add Linux/Windows CI that builds distributions and tests the installed wheel.
- Record the bundled grid snapshot and independent maintenance policy; qualify
  cross-sensor fusion claims with actual grid and coordinate checks.

### Migration

Uninstall `hls-grits-core` in each environment that used the old distribution,
then install this checkout or its wheel. Reinstall editable checkouts after
renaming/moving their directories. Existing datasets do not need to be renamed.

The historical local `v2.1.0` tag predates this release and contains package
metadata version `0.1.0`. It is preserved as history; the new distribution
continues from package version `0.1.0` to `0.2.0`.

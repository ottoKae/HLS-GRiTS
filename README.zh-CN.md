<p align="center"><img src="assets/logo.svg" width="224" height="189" alt="HLS-GRiTS"></p>
<p align="center">
  <strong>Landsat 与 Sentinel-2 的 30 米时空数据立方体</strong><br>
  <em>在本地管理逐景影像，逐月比较同一地点的变化。</em>
</p>
<p align="center"><a href="README.md" lang="en">English</a> | <strong>简体中文</strong></p>
<p align="center">
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&amp;logoColor=white" alt="Python 3.12+"></a>
  <a href="#快速开始"><img src="https://img.shields.io/badge/CLI-hlsgrits-FE7402" alt="hlsgrits CLI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GRiTS%20NC%201.0-226476" alt="GRiTS 非商业软件许可 1.0"></a>
</p>
<p align="center">
  <a href="https://hls.gsfc.nasa.gov/"><img src="https://img.shields.io/badge/HLS-L30%20%2B%20S30-042566" alt="HLS L30 + S30"></a>
  <a href="#读取时间序列"><img src="https://img.shields.io/badge/Output-COG%20%2B%20Zarr-6B51A3" alt="COG / Zarr"></a>
  <a href="https://github.com/ottoKae/HLS-GRiTS/actions/workflows/ci.yml"><img src="https://github.com/ottoKae/HLS-GRiTS/actions/workflows/ci.yml/badge.svg?branch=main" alt="主分支 Windows 和 Linux 检查"></a>
</p>
<p align="center"><a href="#加州北部农田区的十年观测">加州案例</a> · <a href="#快速开始">安装</a> · <a href="#建库与检查">建库</a> · <a href="#读取时间序列">读取</a> · <a href="#文档与引用">文档</a></p>

---

🛰️ **[HLS-GRiTS](https://github.com/ottoKae/HLS-GRiTS)** 按 MGRS 瓦片和时间组织 [NASA HLS](https://hls.gsfc.nasa.gov/) 观测，是 [GRiTS Data Cubes](https://github.com/ottoKae/GRiTS_Data_Cubes_Agent/blob/main/README.zh-CN.md) 系列的光学遥感建库工具。NASA 将 Landsat 8/9（**L30**）与 Sentinel-2（**S30**）的地表反射率协调到 30 米网格。

🔎 按瓦片和日期检索 NASA Earthdata，先查景数，再决定下载范围。<br>
📦 可保留逐景影像，也可用 Fmask 筛选像元后按月合成。在 GIS 中查看 GeoTIFF，从 Zarr 读取时序。<br>
💬 可以直接运行 `hlsgrits`，也可以请有本机终端权限的 Agent 核对配置和命令。

## 加州北部农田区的十年观测

**在 Sentinel-2 的基础上加入 Landsat，一年能多观测多少天？** 2025 年，同一个 300 米见方的样方有 99 个合格的 Sentinel-2 观测日和 54 个 Landsat 观测日。扣除重合的 25 天，Landsat 补充了 **29 天**，合计 **128 个观测日**，均按 UTC 日期统计。

<p align="center">
  <a href="https://raw.githubusercontent.com/ottoKae/HLS-GRiTS/aeccae5e84981df9ed54d003c5299247e7dc29ea/assets/california-hls.zh-CN.png">
    <picture>
      <source media="(max-width: 600px)" srcset="https://raw.githubusercontent.com/ottoKae/HLS-GRiTS/aeccae5e84981df9ed54d003c5299247e7dc29ea/assets/california-hls-mobile.zh-CN.png">
      <img src="https://raw.githubusercontent.com/ottoKae/HLS-GRiTS/aeccae5e84981df9ed54d003c5299247e7dc29ea/assets/california-hls.zh-CN.png" alt="四期影像统一拉伸。白框内两类卫星在 2025 年共覆盖 128 个观测日。底部的十年 NDVI 曲线保留 115 个合格月份和 5 个未达到门槛的月份。" width="100%">
    </picture>
  </a>
</p>

四幅图的白框指向同一个样方。青色圆点代表 L30，橙色三角形代表 S30。柱形按月统计**景数**，同一天的多次过境分别计数。白线表示由月合成反射率计算的归一化植被指数（NDVI）。十年中有 **115 个月**达到样方覆盖要求，其余 5 个月留空。

<details>
<summary>复核样窗、筛选规则和月度计算</summary>

- **数据来源**　2026-12-28（UTC）通过 Google Earth Engine 读取 NASA HLS v2.0 [L30](https://developers.google.com/earth-engine/datasets/catalog/NASA_HLS_HLSL30_v002) 和 [S30](https://developers.google.com/earth-engine/datasets/catalog/NASA_HLS_HLSS30_v002) 的小样窗，在本地调用 HLS-GRiTS 完成 Fmask 筛选、波段合成、NDVI 计算和 Zarr 写入。下文的标准命令直接访问 Earthdata，无需 Earth Engine 账户。
- **样窗定位**　参考 [NASA 教程地块](https://github.com/nasa/HLS-Data-Resources/blob/add514cdd9dc8d150a970ad235976e27102c10fe/data/Field_Boundary.geojson)，在 HLS 瓦片 `10TEK` 的 30 米网格上，以东坐标 579870 米、北坐标 4417590 米（EPSG:32610）为中心。每幅图为 128 × 128 像元，北向上。时序取中央 10 × 10 像元，可能包含多种地表类型。
- **筛选规则**　选取 2016-01-01 至 2025-12-31 编号以 `T10TEK_` 开头的影像。1,701 景中有 1,437 景满足 `CLOUD_COVERAGE ≤ 80%`。剔除 Fmask 填充值 255 和第 1、2、3 位任一置位的像元。红光和近红外反射率都须有限、非负，且两者之和大于零。Earth Engine 中的反射率已缩放，红光为 `B4`，近红外为 L30 的 `B5` 或 S30 的 `B8A`。
- **计算顺序**　逐景按像元计算 `(近红外 − 红光) / (近红外 + 红光)`。月合成汇集两类产品中所有通过筛选的像元对，同日不同景也计入。每个像元每月须有至少 3 对观测，先分别求两个波段的中位数，再计算 NDVI。逐景和逐月都要求样方内至少 80 个像元有效，才展示 NDVI 的空间中位数。红光与近红外成对筛选是本案例增加的条件。
- **结果核对**　十年共 1,187 景合格，覆盖 1,049 个日期。月序列空缺出现在 2016 年 4 月和 10 月、2017 年 1 月和 2 月、2018 年 1 月。图中保留了 2025-02-05 的 S30 低值，当天有 64 个像元带水体标志，本次筛选允许保留水体。
- **地图显示**　2025 年 1、4、7、10 月交替选用 L30 和 S30。要求整景报告云量为 0%，样方内 100 个像元全部合格。选最接近当月 18 日的一景，距离相同时取较早者。按近红外、红光、绿光映射 RGB，四期均用 0.02–0.42、0.02–0.145、0.03–0.115 线性拉伸。底图展示逐像元筛选前的反射率。

</details>

## 快速开始

建议在独立的 Python 3.12 或更高版本环境中安装。从仓库根目录运行示例，版本命令应显示 `hlsgrits 0.2.1`。

```bash
git clone https://github.com/ottoKae/HLS-GRiTS.git
cd HLS-GRiTS
python -m pip install -e .
hlsgrits --version
```

免费注册 [NASA Earthdata Login](https://urs.earthdata.nasa.gov/)。检索和下载前，在本机配置环境变量 `EARTHDATA_USERNAME` 和 `EARTHDATA_PASSWORD`，或使用私有的 `~/.netrc` 文件。详见[认证说明](docs/cli_reference.md#authentication)。请勿把凭据写入 YAML、聊天记录或 Git。

**先查目录。** [教学配置](configs/hlsgrits_config_example_tiles.yaml) 另选 **46SEG 瓦片的 2024 年 6 月**。下面的命令只查元数据，返回总景数，最多列出前 20 条记录。显式设置 `--max-cloud 80`，与配置文件的云量上限保持一致。

```bash
hlsgrits scenes search --config configs/hlsgrits_config_example_tiles.yaml --tile 46SEG --start 2024-06-01 --end 2024-06-30 --max-cloud 80
```

<details>
<summary>让本机 Agent 离线核对参数</summary>

将已安装的命令行工具和仓库目录提供给 Agent。下列任务无需凭据。

> 请阅读标准示例 YAML，运行 `hlsgrits scenes search --help`，列出瓦片、日期、产品、云量上限和输出目录。写出检索命令后停止，不联网，不改文件。

</details>

## 建库与检查

**按月合成。** 下一条命令会下载整块瓦片的波段数据，请先检查磁盘空间和内存。示例将月度 GeoTIFF 写入 `output/46SEG/cog/`，并把月度切片追加到 `output/46SEG/zarr/HLS_monthly.zarr`。

```bash
hlsgrits process --config configs/hlsgrits_config_example_tiles.yaml
```

默认流程会剔除云、云影、两者的邻近区域以及填充值。逐像元、逐波段统计当月观测，至少有 3 次有效观测才取该波段的中位数，随后计算 NDVI、EVI、NDWI、NDBI 和 NBR。

在 GIS 中打开 `46SEG_HLS_Monthly_FUSED_2024-06.tif`，选择第 7 波段即可查看 NDVI。核对多个月份时请参考[目录检查](docs/cli_reference.md#monthly-catalog-and-tile-inspection)。可选命令 `catalog rebuild` 会替换输出根目录的索引。

<details>
<summary>逐景下载、八波段配置与重复运行</summary>

需要保留过境时间时，可以选择逐景流程。标准配置使用 `B02`–`B07` 六个逻辑波段和 Fmask，逐景目录与月度索引分开查询。

```bash
hlsgrits process_scenes --config configs/hlsgrits_config_example_tiles.yaml
hlsgrits scenes catalog --tile 46SEG --output-dir ./output
```

如需 Coastal、Blue、Green、Red、NIR、SWIR1、SWIR2 和 Cirrus，使用[八波段配置](configs/hlsgrits_config_8bands_tiles.yaml)。结果保存在 `output/8bands/`。

```bash
hlsgrits process_scenes_8bands --config configs/hlsgrits_config_8bands_tiles.yaml
```

逐景流程可跳过目录中标记为完整且记录了所需波段的影像。月度 Zarr 在写入时跳过已有月份，下载和 GeoTIFF 写入仍可能重复执行。改变网格或处理规则时，请使用新的输出目录。

</details>

## 读取时间序列

月度建库成功后，读取 **46SEG** 中央的 10 × 10 像元。下面的代码逐月打印月份、有效像元数和 NDVI 中位数。少于 80 个有效像元时返回 `NaN`。在 `time.months` 中增加月份即可扩展时序。

```python
import numpy as np
import zarr

cube = zarr.open_group("output/46SEG/zarr/HLS_monthly.zarr", mode="r")
months = cube["time"][:].astype("datetime64[ns]").astype("datetime64[M]")
ndvi = cube["NDVI"]
_, ny, nx = ndvi.shape
y, x = ny // 2, nx // 2
print(cube.attrs["crs"], ndvi.shape)

for i, month in enumerate(months):
    patch = ndvi[i, y-5:y+5, x-5:x+5]
    good = patch[np.isfinite(patch)]
    value = np.median(good) if good.size >= 80 else np.nan
    print(month, good.size, value)
```

月度数组按 `(time, y, x)` 排列。默认中位数合成时，`valid_obs` 统计首个可用波段（通常为 `B02`）的有效观测次数，不能据此推断红光和近红外同时有效的次数。`data_source` 记录哪些传感器在该像元上通过了 Fmask 筛选，1 表示 L30，2 表示 S30，3 表示两者。需要带坐标的子集时，参阅 [Zarr 与 xarray 读取示例](docs/cli_reference.md#reading-monthly-zarr)。

## 文档与引用

**[GRiTS 非商业软件许可 1.0](LICENSE)**　自有代码从本版（`0.2.1`）起免费用于非商业科研、教学和个人项目。**禁止商用及有偿交付**，包括高校承接的有偿委托项目、企业内部商业运营和收费 API。旧版及第三方材料保留原有条款。

- [命令、配置与波段映射](docs/cli_reference.md) · [与 S1-GRiTS 的网格兼容性](docs/provenance.md)
- [更新记录](CHANGELOG.md) · [贡献指南](CONTRIBUTING.md) · [旧版 0.2.0](https://github.com/ottoKae/HLS-GRiTS/releases/tag/v0.2.0)

请单独引用所用的 [NASA HLS 产品](docs/cli_reference.md#data-citation)，并记录软件版本、处理配置和影像日期。

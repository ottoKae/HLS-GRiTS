<p align="center">
  <img src="assets/logo.svg" width="180" height="180" alt="HLS-GRiTS 标志：双传感器轨道与光学瓦片网格">
</p>
<h1 align="center">HLS-GRiTS</h1>
<p align="center">
  <em>将 Landsat 与 Sentinel-2 的 HLS 观测整理为光学时序数据。</em>
  <br>
  <em>逐景下载 · 月度合成 · MGRS 瓦片归档</em>
</p>
<p align="center"><a href="README.md" lang="en">English</a> | <strong>简体中文</strong></p>
<p align="center">
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&amp;logoColor=white" alt="Python 3.12 及以上"></a>
  <a href="https://github.com/ottoKae/HLS-GRiTS/releases/tag/v0.2.0"><img src="https://img.shields.io/badge/version-0.2.0-orange" alt="版本 0.2.0"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-237C73" alt="Apache-2.0 许可证"></a>
</p>
<p align="center">
  <a href="https://github.com/ottoKae/HLS-GRiTS/actions/workflows/ci.yml"><img src="https://github.com/ottoKae/HLS-GRiTS/actions/workflows/ci.yml/badge.svg?branch=main" alt="main 分支 CI"></a>
  <a href=".github/workflows/ci.yml"><img src="https://img.shields.io/badge/Windows-0078D4" alt="Windows CI"></a>
  <a href=".github/workflows/ci.yml"><img src="https://img.shields.io/badge/Linux-FCC624?logo=linux&amp;logoColor=black" alt="Linux CI"></a>
</p>

---

**HLS-GRiTS 将 NASA HLS（Harmonized Landsat Sentinel-2）观测按 MGRS 瓦片整理为 COG 与 Zarr 时序产品。** 使用 YAML 配置与 CLI 命令完成逐景下载、Fmask 质量筛选、月度合成与指数计算，再通过 GIS 或 Python 读取结果，服务于植被监测、土地覆盖与变化分析。

项目可独立安装和维护。Python 分发名为 `hls-grits`，导入名与命令均为 `hlsgrits`。

> 本文对应 **0.2.0**。安装从下方快速开始；旧版迁移与版本记录见 [CHANGELOG](CHANGELOG.md)。CI 使用 Python 3.12，在 Windows 和 Linux 上构建并运行离线测试。

## 核心特性

- **两种时间尺度**：保存单次观测，或按月生成 mean、median、max-NDVI 合成产品。
- **波段协调**：标准工作流使用 B02–B07；专用逐景工作流使用 Coastal、Blue、Green、Red、NIR、SWIR1、SWIR2、Cirrus 八个物理名称。
- **质量与指数**：按 Fmask 位标志筛选像素，计算 NDVI、EVI、NDWI、NDBI、NBR，并记录月合成的有效观测数与传感器来源。
- **读取与检查**：COG 用于 GIS，Zarr 用于时序分析，Catalog 与 STAC 用于索引和元数据检查。

## 数据与图例

| 标记 | 含义 | 在工作流中的作用 |
| --- | --- | --- |
| **L30** | HLS Landsat 产品 | Landsat 8/9 的 30 m 光学观测 |
| **S30** | HLS Sentinel-2 产品 | 与 L30 协调的 30 m 光学观测 |
| **Fmask** | 像素质量位掩膜 | 云、阴影等质量筛选 |
| **COG** | Cloud Optimized GeoTIFF | 栅格检查与 GIS 可视化 |
| **Zarr** | 分块多维数组存储 | 按时间和空间读取序列 |

标志中的橙色与青色轨道分别表示 Landsat 和 Sentinel-2，方格表示瓦片归档。

**从哪里开始：** [安装与运行](#快速开始) · [波段映射](#波段映射) · [输出产品](#输出产品) · [配置](#配置文件详解) · [CLI](#cli-命令参考) · [网格兼容性](#与-s1-grits-的关系)

## 快速开始

### 前置要求

- Python ≥ 3.12
- 内存 ≥ 16 GB（推荐 32 GB 以上）
- NASA Earthdata 账号（免费注册：[urs.earthdata.nasa.gov](https://urs.earthdata.nasa.gov)）

### 安装

```bash
git clone https://github.com/ottoKae/HLS-GRiTS.git
cd HLS-GRiTS
pip install -e .
hlsgrits --version
```

从旧版迁移时，先在使用的环境中运行 `python -m pip uninstall hls-grits-core`，再从新目录安装。重新安装可更新 editable 安装路径，已有输出数据无需改名。

`mosaic` 另外需要系统 GDAL 工具 `gdalwarp`、`gdalbuildvrt`、`gdal_translate` 位于 PATH 中。基础下载与合成不要求这些命令行工具；Python 依赖由安装命令处理。

### 配置 NASA Earthdata 凭据

**方式 A：环境变量**

```powershell
# PowerShell
$env:EARTHDATA_USERNAME="your_username"
$env:EARTHDATA_PASSWORD="your_password"
```

```bash
# Bash
export EARTHDATA_USERNAME=your_username
export EARTHDATA_PASSWORD=your_password
```

Windows CMD 使用 `set EARTHDATA_USERNAME=your_username` 与 `set EARTHDATA_PASSWORD=your_password`。

**方式 B：`~/.netrc` 文件**

```
machine urs.earthdata.nasa.gov login your_username password your_password
```

### MGRS 网格索引

WKT 模式直接使用随包提供的 `s1_mgrs.parquet` 多边形索引，无需手工初始化。该文件与旧的可选 `mgrs_grid.parquet` 查找表不同，来源见 [网格来源说明](docs/provenance.md)。

### 运行

```bash
hlsgrits process --config configs/hlsgrits_config_example_tiles.yaml

# 逐景下载，使用 B02–B07 波段名
hlsgrits process_scenes --config configs/hlsgrits_config_example_tiles.yaml

# 逐景下载，使用 Coastal/Blue/Green/Red/NIR/SWIR1/SWIR2/Cirrus
hlsgrits process_scenes_8bands --config configs/hlsgrits_config_8bands_tiles.yaml
```

两个示例均选取单瓦片 46SEG、2024 年 6 月；输出路径相对于运行命令的当前目录。8 波段配置用于 `process_scenes_8bands`，月合成使用标准波段配置。

---

## 波段映射

HLS 项目同时提供来自两套传感器的一致地表观测：

- **OLI**（Operational Land Imager）—— 搭载于 NASA/USGS 联合的 **Landsat 8 / Landsat 9**（HLS 产品代号 **L30**）
- **MSI**（Multispectral Imager）—— 搭载于欧洲 Copernicus **Sentinel-2**（HLS 产品代号 **S30**）

得益于 Landsat（L30）与 Sentinel-2（S30）两种仪器在光谱上的高度相似性，对其进行传感器间数据协调（harmonization）后，可生成时间频率更高的影像产品，服务于地表监测与各类应用。

### 逻辑波段映射表

两套传感器的对应光谱通道具有不同的原生编号。标准工作流使用 **L30 风格的逻辑波段名**（如 `B05` 表示 NIR）；8 波段逐景工作流使用下表的物理名称，并按各产品映射到真实文件名：

| 物理名称 | L30 原生 | S30 原生 |
| :--- | :--- | :--- |
| Coastal | B01 | B01 |
| Blue | B02 | B02 |
| Green | B03 | B03 |
| Red | B04 | B04 |
| NIR | B05 | **B8A** |
| SWIR1 | B06 | **B11** |
| SWIR2 | B07 | **B12** |
| Cirrus | B09 | **B10** |

S30 的 NIR 对应 **B8A**。相较于宽 NIR 通道 B08，B8A 的光谱响应更接近 Landsat B05。

### 在代码中的实现

映射关系定义在 [`src/hlsgrits/hls_search.py`](src/hlsgrits/hls_search.py) 的 `HLS_BAND_ALIAS`：

```python
HLS_BAND_ALIAS = {
    "HLSS30": {
        "B05": "B8A",   # NIR  narrow (S2 band 8A)
        "B06": "B11",   # SWIR-1       (S2 band 11)
        "B07": "B12",   # SWIR-2       (S2 band 12)
    },
    "HLSL30": {},       # Landsat 原生即为 B05/B06/B07，无需映射
}
```

下载单个波段时，`HLSGranule.get_band_url(logical_band)` 会先按当前产品查表，把逻辑名翻译成真实文件后缀再取 URL：

- 对 **L30**：`B05` → `B05`（直通）
- 对 **S30**：`B05` → `B8A`、`B06` → `B11`、`B07` → `B12`

因此无论数据来自哪个传感器，合成与指数计算阶段看到的都是**同一套逻辑波段名**，下游分析无需关心来源。每个像素的实际来源记录在输出的 `data_source` 波段中（1=L30，2=S30，3=两者）。

### 与 YAML 配置的对应

标准工作流的 `processing.spectral_bands` 使用 **L30 风格逻辑名**：

```yaml
processing:
  # 输出波段配置（使用逻辑波段名；S30 的别名映射由系统自动完成）
  #   B02 — 蓝   (Blue)        L30: B02 / S30: B02
  #   B03 — 绿   (Green)       L30: B03 / S30: B03
  #   B04 — 红   (Red)         L30: B04 / S30: B04
  #   B05 — 近红外 (NIR)        L30: B05 / S30: B8A
  #   B06 — 短波红外1 (SWIR-1)  L30: B06 / S30: B11
  #   B07 — 短波红外2 (SWIR-2)  L30: B07 / S30: B12
  spectral_bands: [B02, B03, B04, B05, B06, B07]
```

**说明：**

- 默认输出 6 个反射率波段 `B02–B07`，覆盖可见光 + NIR + 双 SWIR，足以计算全部 5 个内置指数（NDVI/EVI/NDWI/NDBI/NBR）。
- 表中的 **Coastal（B01）** 与 **Cirrus（L30 B09 / S30 B10）** 默认不纳入标准月合成输出。
- 增删 `spectral_bands` 时务必使用**逻辑名**：例如若要 NIR，写 `B05` 而非 `B8A`——系统会针对 S30 自动完成映射；直接写 S30 原生名会导致 L30 场景找不到对应波段。

### 8 波段逐景工作流

独立的 [`BANDS_8_ALIAS`](src/hlsgrits/workflow_8bands.py) 映射使用物理名称，并加入 Coastal 与 Cirrus。通过 `process_scenes_8bands` 配合 `configs/hlsgrits_config_8bands_tiles.yaml` 使用。

---

## 输出产品

`HLS-GRiTS` 生成经过质量筛选的逐景与月度产品。以下目录和波段表说明标准配置的月度输出；逐景 Zarr 默认名为 `HLS_scenes.zarr`，使用实际获取时间。

| 格式 | 用途 | 路径示例 |
| :--- | :--- | :--- |
| **COG** | GIS 可视化、QGIS 加载 | `output/46SEG/cog/46SEG_HLS_Monthly_FUSED_2024-06.tif` |
| **Zarr** | 科学分析、时序建模 | `output/46SEG/zarr/HLS_monthly.zarr` |

### COG 波段组成（13 个波段）

| 波段 | 名称 | 说明 |
| :--- | :--- | :--- |
| 1 | `B02` | 蓝（Blue）反射率 |
| 2 | `B03` | 绿（Green）反射率 |
| 3 | `B04` | 红（Red）反射率 |
| 4 | `B05` | 近红外 NIR 反射率（S30: B8A，L30: B05） |
| 5 | `B06` | 短波红外 SWIR-1 反射率（S30: B11，L30: B06） |
| 6 | `B07` | 短波红外 SWIR-2 反射率（S30: B12，L30: B07） |
| 7 | `NDVI` | 归一化植被指数 (NIR−Red)/(NIR+Red) |
| 8 | `EVI` | 增强植被指数 |
| 9 | `NDWI` | 归一化水体指数 (Green−NIR)/(Green+NIR) |
| 10 | `NDBI` | 归一化建设用地指数 (SWIR1−NIR)/(SWIR1+NIR) |
| 11 | `NBR` | 归一化燃烧比 (NIR−SWIR2)/(NIR+SWIR2) |
| 12 | `valid_obs` | 参与合成的有效观测数 |
| 13 | `data_source` | 数据来源掩膜：1=L30，2=S30，3=两者 |

多波段 COG 中所有波段统一存为 `float32`。Zarr 中反射率与指数为 `float32`，`valid_obs` 和 `data_source` 为 `uint8`。反射率缩放将原始值乘以 0.0001，不会裁剪到 `[0, 1]`。

### 输出目录结构

```text
output/
├── 46SEG/
│   ├── cog/
│   │   ├── 46SEG_HLS_Monthly_FUSED_2024-06.tif
│   │   └── ...
│   └── zarr/
│       └── HLS_monthly.zarr/
│           ├── B02/ B03/ B04/ B05/ B06/ B07/
│           ├── NDVI/ EVI/ NDWI/ NDBI/ NBR/
│           ├── valid_obs/  data_source/
│           ├── time/  x/  y/
│           └── .zattrs   (crs, transform, composite_method, ...)
├── 46SFG/
│   └── ...
└── catalog.parquet
```

---

## 配置文件详解

从 `configs/` 中的完整示例开始，按需修改相应配置段：

| 文件 | 说明 |
| :--- | :--- |
| [`hlsgrits_config_example_tiles.yaml`](configs/hlsgrits_config_example_tiles.yaml) | 月合成与标准波段逐景下载；含 WKT 切换说明 |
| [`hlsgrits_config_8bands_tiles.yaml`](configs/hlsgrits_config_8bands_tiles.yaml) | 8 波段物理名称逐景下载 |

---

### 空间范围（ROI）配置

支持两种模式，在 YAML 中选择其一：

#### Mode A：WKT 多边形（自动检测瓦片）

系统自动计算与多边形相交的所有 MGRS 瓦片，适合不熟悉 MGRS 编号的用户。WKT 坐标系为 EPSG:4326（经纬度）。

```yaml
roi:
  wkt: "POLYGON((100.0 13.0,101.2 13.0,101.2 14.1,100.0 14.1,100.0 13.0))"
  search_cloud_cover_max: 80
```

#### Mode B：手动 MGRS 列表（精确控制，启动更快）

直接指定瓦片编号，跳过多边形计算，适合已知目标区域的场景。

```yaml
roi:
  manual_mgrs_tiles:
    - "46SEG"
    - "46SFG"
  search_cloud_cover_max: 80
```

切换示例为 WKT 时，先移除 `manual_mgrs_tiles`。`search_cloud_cover_max` 是 CMR 搜索的场景级云量预过滤阈值（0–100）；像素级筛选通过 Fmask 单独配置。

---

### 时间范围配置

支持两种模式，在 YAML 中选择其一：

#### Mode A：指定年份（推荐）

```yaml
time:
  years: [2021, 2024]    # 单年或多年
  months: [6, 7, 8]      # 可选：指定月份（省略 = 全年 12 个月）
```

#### Mode B：完整归档

```yaml
time:
  full: 2026    # 从 HLS 最早可用数据（2013-04）处理至 2026 年底
```

#### 时间守卫规则

系统在构建搜索请求前，会自动检查每个月份是否可处理。**无需修改配置**，系统自动跳过并在终端输出 WARNING：

| 月份类型 | 判断条件 | 处理方式 |
| :--- | :--- | :--- |
| 过去月 | `(year, month) < (今年, 今月)` | 正常处理 |
| 当月（未完成） | `year == 今年 AND month == 今月` | 跳过 + WARNING |
| 未来月 | `(year, month) > (今年, 今月)` | 跳过 + WARNING |

**示例**：假设运行日期为 2026-04-14，配置 `years: [2026], months: [3, 4, 5]`：

```
WARNING  Skipping 2026-04: month is current (incomplete) or future (today is 2026-04-14)
WARNING  Skipping 2026-05: month is current (incomplete) or future (today is 2026-04-14)
```

系统继续处理 2026-03，不中断整个任务。如果所有月份均被跳过，该年份静默跳过，其余年份正常执行。

`full` 模式下，end_date 自动裁剪至上个完整月的最后一天：

```
WARNING  Clipping end date from 2026-12-31 to 2026-03-31 (last fully completed month; today is 2026-04-14)
```

---

### 处理配置

```yaml
processing:
  products: [HLSL30, HLSS30]    # 使用 Landsat 8/9 + Sentinel-2（推荐两者都用）
  composite_method: "median"    # median（推荐）| mean | max_ndvi
  min_valid_pixels: 3           # 每像素最少有效观测数，不足则输出 NaN
  fmask_mode: "bitfield"
  fmask_reject_bits: [1, 2, 3]  # 排除云、邻云与云阴影；任一位为 1 即拒绝
  spectral_bands: [B02, B03, B04, B05, B06, B07]
  indices: [NDVI, EVI, NDWI, NDBI, NBR]
  apply_scale_factor: true      # 原始反射率值 × 0.0001

  zarr_time_fix:
    enabled: true               # 增量处理后自动修复时间维度排序
    create_backup: true
    backup_dir: null
```

**合成方法说明：**

| 方法 | 适用场景 | 内存需求 |
| :--- | :--- | :--- |
| `median` | 推荐。对残余云/阴影异常值鲁棒 | 低（逐波段处理） |
| `mean` | 数据质量高、观测数多时使用 | 低（逐波段处理） |
| `max_ndvi` | 植被监测，选取 NDVI 最高的观测 | 高（需同时加载所有波段） |

**默认 Fmask 位掩膜：** `fmask_mode: bitfield` 将质量值按位解析，默认拒绝第 1、2、3 位（云、邻云、云阴影），始终排除填充值 255。第 0 位在 HLS V2.0 中保留但不使用，第 4 位为冰雪，第 5 位为水体，第 6–7 位为气溶胶等级。位定义见 [HLS V2.0 用户指南，表 9](https://lpdaac.usgs.gov/documents/1698/HLS_User_Guide_V2.pdf#page=22)；按研究需求设置拒绝位。

`cloud_mask_flags` 仅在兼容旧分类掩膜的 `fmask_mode: discrete` 下使用，不控制默认的 bitfield 筛选。

---

### 并行与内存配置

随库示例使用单个 worker；可按可用内存调整并行数量：

```yaml
parallel:
  enabled: true
  max_workers: 2

memory:
  max_memory_gb: "auto"      # "auto" = 自动检测 | 数字 = 手动指定 (GB)
  batch_strategy: "auto"     # auto | yearly | quarterly | monthly
```

---

## CLI 命令参考

| 命令 | 功能 |
| :--- | :--- |
| `hlsgrits process --config <yaml>` | 生成月度产品 |
| `hlsgrits process_scenes --config <yaml>` | 标准波段逐景下载 |
| `hlsgrits process_scenes_8bands --config <yaml>` | 8 波段物理名称逐景下载 |
| `hlsgrits scenes search --config <yaml> --tile <ID> --start <日期> --end <日期>` | 查询可用场景 |
| `hlsgrits scenes catalog --tile <ID> --output-dir <dir>` | 查看逐景索引 |
| `hlsgrits catalog rebuild --output-dir <dir>` | 从 COG 文件重建 catalog.parquet |
| `hlsgrits catalog validate --output-dir <dir>` | 验证目录完整性 |
| `hlsgrits catalog inspect --output-dir <dir>` | 查看所有瓦片覆盖汇总 |
| `hlsgrits tile inspect --tile <ID> --output-dir <dir>` | 查看单个瓦片时序详情 |
| `hlsgrits mosaic --month <YYYY-MM> --band <BAND> --output-dir <dir>` | 创建多瓦片镶嵌图 |

完整参数说明见 [docs/cli_reference.md](docs/cli_reference.md)。

### 典型工作流

```bash
# 1. 处理
hlsgrits process --config configs/hlsgrits_config_example_tiles.yaml

# 2. 建立索引
hlsgrits catalog rebuild  --output-dir ./output

# 3. 验证
hlsgrits catalog validate --output-dir ./output

# 4. 查看覆盖情况
hlsgrits catalog inspect  --output-dir ./output

# 5. 查看单个瓦片
hlsgrits tile inspect --tile 46SEG --output-dir ./output

# 6. 创建镶嵌图
hlsgrits mosaic --month 2024-06 --band NDVI --output-dir ./output --format COG
```

---

## 用 xarray 读取 Zarr

```python
import xarray as xr

ds = xr.open_zarr("output/46SEG/zarr/HLS_monthly.zarr")
print(ds)
# Dimensions: (time: N, y: H, x: W)，以实际产品为准
# Variables:  B02, B03, B04, B05, B06, B07, NDVI, EVI, NDWI, NDBI, NBR, valid_obs, data_source

# 提取 2024 年 6 月的 NDVI
ndvi = ds["NDVI"].sel(time="2024-06-01")
```

---

## 与 S1-GRiTS 的关系

HLS-GRiTS 独立安装和维护，不需要安装 [S1-GRiTS](https://github.com/ottoKae/S1-GRiTS)。两者均按 MGRS 组织产品，但相同瓦片编号和 30 m 分辨率不足以证明逐像素对齐。

当前月合成使用本库保留的 S1 风格网格计算，逐景流程使用 HLS 网格及源影像信息。融合前须核对实际产品的 CRS、transform、shape 和完整 x/y 坐标，并明确时间对齐规则；网格不一致时先重投影/重采样。`xr.merge()` 本身不会完成地理重投影。网格来源和版本边界见 [provenance.md](docs/provenance.md)。

| | S1-GRiTS | HLS-GRiTS |
| :--- | :--- | :--- |
| 数据源 | Sentinel-1 SAR | Landsat 8/9 + Sentinel-2 光学 |
| 数据接入 | ASF | NASA Earthdata |
| 合成方法 | 取决于 S1 版本与配置 | Fmask 筛选 + mean / median / max-NDVI |
| 月度 Zarr 时间坐标 | 以实际产品为准 | `YYYY-MM-01T00:00:00` |

## 开发与验证

提交代码、配置或诊断结果前，请阅读[贡献与公开边界](CONTRIBUTING.md)。

```bash
python -m pip install -e ".[dev]"
python -m pytest tests --basetemp .test-tmp/local -p no:cacheprovider
```

离线测试不需要 Earthdata 凭据。真实 HLS/S1 对齐测试仅在设置 `HLS_GRITS_TEST_HLS_ZARR` 和 `HLS_GRITS_TEST_S1_ZARR` 后运行；未提供产品时会明确跳过。

```bash
python -m pip install hatchling
python -m hatchling build
```

正式发布从已提交内容构建 wheel/sdist，并检查版本、许可证和随包网格资产。CI 在 Linux 和 Windows 上从 wheel 安装并运行离线测试。版本变更见 [CHANGELOG.md](CHANGELOG.md)。

## 文档与许可

[CLI 参数](docs/cli_reference.md) · [网格来源与维护](docs/provenance.md) · [版本记录](CHANGELOG.md) · [发布下载](https://github.com/ottoKae/HLS-GRiTS/releases) · [问题反馈](https://github.com/ottoKae/HLS-GRiTS/issues)

HLS-GRiTS 使用 [Apache-2.0 许可证](LICENSE)。论文或数据分析使用本软件时，请记录所用软件版本、配置和 HLS 产品版本。

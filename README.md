# HLS-GRiTS-core

`hlsgrits` 是 HLS-GRiTS-core 的 Python 包，提供核心 API 与命令行工具。

NASA HLS（Harmonized Landsat Sentinel-2）数据融合了 Landsat 8/9 与 Sentinel-2A/2B 的地表反射率，时间分辨率高、覆盖范围广，但原始数据体量大、云污染严重，难以直接用于长时序分析。`HLS-GRiTS-core` 的目标是将这些光学数据自动处理为逐月云掩膜合成产品，以 COG + Zarr 格式按 MGRS 网格归档，直接服务于植被监测、土地覆盖分类与变化检测研究。

[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](https://www.python.org/downloads/)

---

## 快速开始

### 前置要求

- Python ≥ 3.12
- 内存 ≥ 16 GB（推荐 32 GB 以上）
- NASA Earthdata 账号（免费注册：[urs.earthdata.nasa.gov](https://urs.earthdata.nasa.gov)）

### 安装

```bash
git clone https://github.com/your-org/HLS-GRiTS-core.git
cd HLS-GRiTS-core
pip install -e .
```

### 配置 NASA Earthdata 凭据

**方式 A：环境变量（推荐，适合服务器/容器）**

```bash
# Windows
set EARTHDATA_USERNAME=your_username
set EARTHDATA_PASSWORD=your_password

# Linux / macOS
export EARTHDATA_USERNAME=your_username
export EARTHDATA_PASSWORD=your_password
```

**方式 B：`~/.netrc` 文件**

```
machine urs.earthdata.nasa.gov login your_username password your_password
```

### 初始化 MGRS 网格索引（仅需一次）

WKT 模式需要本地 MGRS 网格索引文件。安装后运行一次：

```bash
python -c "from hlsgrits.mgrs_tile_data import build_mgrs_lut; build_mgrs_lut()"
```

如果使用 `manual_mgrs_tiles` 手动指定瓦片，可跳过此步骤。

### 运行

```bash
hlsgrits process --config configs/hlsgrits_config_PNG.yaml
```

---

## 波段设计：L30 / S30 传感器协调（Harmonization）

HLS 项目同时提供来自两套传感器的一致地表观测：

- **OLI**（Operational Land Imager）—— 搭载于 NASA/USGS 联合的 **Landsat 8 / Landsat 9**（HLS 产品代号 **L30**）
- **MSI**（Multispectral Imager）—— 搭载于欧洲 Copernicus **Sentinel-2A / 2B / 2C**（HLS 产品代号 **S30**）

得益于 Landsat（L30）与 Sentinel-2（S30）两种仪器在光谱上的高度相似性，对其进行传感器间数据协调（harmonization）后，可生成时间频率更高的影像产品，服务于地表监测与各类应用。

### 逻辑波段映射表

两套传感器虽然观测的物理波长几乎相同，但**波段编号命名不一致**。`HLS-GRiTS-core` 在配置中统一使用 **L30 风格的逻辑波段名**（如 `B05` 表示 NIR），下载时自动将其解析为各产品的真实文件命名：

| 逻辑名 | 波长 (μm) | L30 原生 | S30 原生 | 需要映射 |
| :--- | :--- | :--- | :--- | :--- |
| Coastal | 0.43–0.45 | B01 | B01 | 不需要 |
| Blue | 0.45–0.51 | B02 | B02 | 不需要 |
| Green | 0.53–0.59 | B03 | B03 | 不需要 |
| Red | 0.64–0.67 | B04 | B04 | 不需要 |
| NIR | 0.85–0.88 | B05 | **B8A** | **需要** |
| SWIR1 | 1.57–1.65 | B06 | **B11** | **需要** |
| SWIR2 | 2.11–2.29 | B07 | **B12** | **需要** |
| Cirrus | 1.36–1.38 | B09 | B10 | **需要** |

> **为什么 NIR 用 S2 的 B8A 而不是 B08？** Sentinel-2 的 B08（宽 NIR，10 m）带宽较宽，与 Landsat OLI 的 B05 光谱响应差异较大；而 B8A（窄 NIR，20 m）的带宽与中心波长更接近 OLI B05，因此 HLS 协调时选用 B8A，以保证 L30 与 S30 的 NIR 反射率可直接互换比较。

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

`processing.spectral_bands` 使用的就是上表中的**逻辑名**（L30 风格命名）：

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
- 表中的 **Coastal（B01）** 与 **Cirrus（L30 B09 / S30 B10）** 属于 HLS 协调设计的完整波段集，但**默认不纳入合成输出**（前者多用于气溶胶反演，后者用于卷云检测；像素级云/卷云筛选已由 Fmask 统一处理）。
- 增删 `spectral_bands` 时务必使用**逻辑名**：例如若要 NIR，写 `B05` 而非 `B8A`——系统会针对 S30 自动完成映射；直接写 S30 原生名会导致 L30 场景找不到对应波段。

---

## 输出产品

`HLS-GRiTS-core` 生成**分析就绪（ARD）月度合成产品**，以 COG + Zarr 两种格式存储。

| 格式 | 用途 | 路径示例 |
| :--- | :--- | :--- |
| **COG** | GIS 可视化、QGIS 加载 | `output/56LNL/cog/56LNL_HLS_Monthly_FUSED_2024-06.tif` |
| **Zarr** | 科学分析、时序建模 | `output/56LNL/zarr/HLS_monthly.zarr` |

### COG 波段组成（13 个波段）

| 波段 | 名称 | 说明 |
| :--- | :--- | :--- |
| 1 | `B02` | 蓝（Blue）反射率 [0–1] |
| 2 | `B03` | 绿（Green）反射率 [0–1] |
| 3 | `B04` | 红（Red）反射率 [0–1] |
| 4 | `B05` | 近红外 NIR（S30: B8A，L30: B05）[0–1] |
| 5 | `B06` | 短波红外 SWIR-1（S30: B11，L30: B06）[0–1] |
| 6 | `B07` | 短波红外 SWIR-2（S30: B12，L30: B07）[0–1] |
| 7 | `NDVI` | 归一化植被指数 (NIR−Red)/(NIR+Red) |
| 8 | `EVI` | 增强植被指数 |
| 9 | `NDWI` | 归一化水体指数 (Green−NIR)/(Green+NIR) |
| 10 | `NDBI` | 归一化建设用地指数 (SWIR1−NIR)/(SWIR1+NIR) |
| 11 | `NBR` | 归一化燃烧比 (NIR−SWIR2)/(NIR+SWIR2) |
| 12 | `valid_obs` | 参与合成的有效观测数（uint8） |
| 13 | `data_source` | 数据来源掩膜：1=L30，2=S30，3=两者（uint8） |

### 输出目录结构

```text
output/
├── 56LNL/
│   ├── cog/
│   │   ├── 56LNL_HLS_Monthly_FUSED_2024-06.tif
│   │   └── ...
│   └── zarr/
│       └── HLS_monthly.zarr/
│           ├── B02/ B03/ B04/ B05/ B06/ B07/
│           ├── NDVI/ EVI/ NDWI/ NDBI/ NBR/
│           ├── valid_obs/  data_source/
│           ├── time/  x/  y/
│           └── .zattrs   (crs, transform, composite_method, ...)
├── 56LNM/
│   └── ...
└── catalog.parquet
```

---

## 配置文件详解

配置文件位于 `configs/` 目录：

| 文件 | 说明 |
| :--- | :--- |
| `hlsgrits_config_PNG.yaml` | Papua New Guinea East New Britain 案例 |
| `hlsgrits_config_example_wkt.yaml` | WKT 模式示例 |
| `hlsgrits_config_example_tiles.yaml` | 手动瓦片列表示例 |
| `hlsgrits_config_base_cn.yaml` | 完整参考配置（中文注释） |

---

### 空间范围（ROI）配置

支持两种模式，在 YAML 中选择其一：

#### Mode A：WKT 多边形（自动检测瓦片）

系统自动计算与多边形相交的所有 MGRS 瓦片，适合不熟悉 MGRS 编号的用户。WKT 坐标系为 EPSG:4326（经纬度）。

```yaml
roi:
  wkt: "POLYGON ((155.2106 -6.3128, 154.7345 -5.9189, ...))"
  search_cloud_cover_max: 70
```

#### Mode B：手动 MGRS 列表（精确控制，启动更快）

直接指定瓦片编号，跳过多边形计算，适合已知目标区域的场景。

```yaml
roi:
  manual_mgrs_tiles:
    - "56LNL"
    - "56LNM"
  search_cloud_cover_max: 70
```

`search_cloud_cover_max`：CMR 搜索的场景级云量预过滤阈值（0–100）。建议设置 70–80，保留足够的候选场景；像素级云掩膜由 Fmask 精确控制。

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

**示例**：今天是 2026-04-14，配置 `years: [2026], months: [3, 4, 5]`：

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
  cloud_mask_flags: [0, 1]      # Fmask 有效像素标志：0=晴空，1=水体
  spectral_bands: [B02, B03, B04, B05, B06, B07]
  indices: [NDVI, EVI, NDWI, NDBI, NBR]
  apply_scale_factor: true      # 将原始 int16 × 0.0001 转为反射率 [0,1]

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

**Fmask 标志值参考：**

| 值 | 含义 | 默认是否保留 |
| :--- | :--- | :--- |
| 0 | 晴空陆地 | 是 |
| 1 | 水体 | 是 |
| 2 | 云阴影 | 否 |
| 3 | 冰雪 | 否 |
| 4 | 云 | 否 |
| 5 | 邻近云 | 否 |
| 255 | 填充值 | 否（始终排除） |

---

### 并行与内存配置

```yaml
parallel:
  enabled: true
  max_workers: 2    # 推荐：≤16 GB RAM → 1-2 | 32 GB → 2-3 | ≥64 GB → 4-6

memory:
  max_memory_gb: "auto"      # "auto" = 自动检测 | 数字 = 手动指定 (GB)
  batch_strategy: "auto"     # auto | yearly | quarterly | monthly
```

---

## CLI 命令参考

| 命令 | 功能 |
| :--- | :--- |
| `hlsgrits process --config <yaml>` | 运行完整处理工作流 |
| `hlsgrits catalog rebuild --output-dir <dir>` | 从 COG 文件重建 catalog.parquet |
| `hlsgrits catalog validate --output-dir <dir>` | 验证目录完整性 |
| `hlsgrits catalog inspect --output-dir <dir>` | 查看所有瓦片覆盖汇总 |
| `hlsgrits tile inspect --tile <ID> --output-dir <dir>` | 查看单个瓦片时序详情 |
| `hlsgrits mosaic --month <YYYY-MM> --band <BAND> --output-dir <dir>` | 创建多瓦片镶嵌图 |

完整参数说明见 [docs/cli_reference.md](docs/cli_reference.md)。

### 典型工作流

```bash
# 1. 处理
hlsgrits process --config configs/hlsgrits_config_PNG.yaml

# 2. 建立索引
hlsgrits catalog rebuild  --output-dir D:/QGIS/hlsgrits-dataset/PNG_EastNewBritain

# 3. 验证
hlsgrits catalog validate --output-dir D:/QGIS/hlsgrits-dataset/PNG_EastNewBritain

# 4. 查看覆盖情况
hlsgrits catalog inspect  --output-dir D:/QGIS/hlsgrits-dataset/PNG_EastNewBritain

# 5. 查看单个瓦片
hlsgrits tile inspect --tile 56LNL --output-dir D:/QGIS/hlsgrits-dataset/PNG_EastNewBritain

# 6. 创建镶嵌图
hlsgrits mosaic --month 2021-06 --band NDVI \
  --output-dir D:/QGIS/hlsgrits-dataset/PNG_EastNewBritain --format COG
```

---

## 用 xarray 读取 Zarr

```python
import xarray as xr

ds = xr.open_zarr("output/56LNL/zarr/HLS_monthly.zarr")
print(ds)
# Dimensions: (time: N, y: 3660, x: 3660)
# Variables:  B02, B03, B04, B05, B06, B07, NDVI, EVI, NDWI, NDBI, NBR, valid_obs, data_source

# 提取 2021 年 6 月的 NDVI
ndvi = ds["NDVI"].sel(time="2021-06-01")
```

---

## 与 S1-GRiTS-core 的关系

HLS-GRiTS-core 与 S1-GRiTS-core 共享相同的输出结构（MGRS 网格 + COG + Zarr），两者产品可通过 `xr.merge()` 直接融合，用于光学-SAR 联合分析。

| | S1-GRiTS-core | HLS-GRiTS-core |
| :--- | :--- | :--- |
| 数据源 | Sentinel-1 SAR | Landsat 8/9 + Sentinel-2 |
| 数据接入 | ASF Direct S3 | NASA Earthdata HTTPS |
| 核心波段 | VV_dB, VH_dB, Ratio, RVI | B02–B07, NDVI, EVI, NDWI, NDBI, NBR |
| 合成方法 | Trimmed Mean + TV 去噪 | Fmask 云掩膜 + Median |
| 空间分辨率 | 30 m | 30 m |
| 时间分辨率 | 月度 | 月度 |
| Zarr 时间坐标 | `YYYY-MM-01T00:00:00` | `YYYY-MM-01T00:00:00` |

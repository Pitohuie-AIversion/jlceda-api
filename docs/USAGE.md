# 工程操作指南

[返回首页](../README.md) · [AI 接入](MCP_AI_GUIDE.md) · [插件连接指南](../extension/easyeda-pro-bridge/README.md) · [接口目录](INTERFACE_CATALOG.md)

以下命令在已安装 `jlceda` 的 PowerShell 中执行。可以使用[首页示例](../README.md#创建并检查-led-工程)生成的文件。若已退出示例目录，在同一终端执行 `Set-Location $demo`。处理自己的项目时，将文件名和板名替换为实际值，保留原始工程备份。

## 先识别工程，再选板

```powershell
jlceda inspect .\led_board.epro --json
```

先看 `format` 和 `native_warnings_count`，再查看 `schematics` 与 `boards`。原生工程出现导入警告时，先核对页数、器件、网络和板框。多板工程可用 `--board` 指定板名或 UUID。路径包含空格时用双引号括起。

| 输入 | 用途 |
| --- | --- |
| `.epro` | 可能是 SDK 归档（`jlceda_epro`）或原生 V2 文件，先用 `inspect` 判断 |
| `.epro2` | 原生 V3 归档 |
| `.eprj2` | 读取含明文设计表的 SQLite 工程，转换时另存为归档 |
| `.eprj3` | 传入工程目录路径 |

## 工程格式与转换

`.eprj2` 和 `.eprj3` 只支持导入。如果 `.eprj2` 只有 V3 的 `history_data` 快照，读取会返回 `OPAQUE_V3_HISTORY_DATA`。先在桌面客户端导出原生 V3 `.epro2`、原生 V2 `.epro` 或 `.eprj3` 目录。

同一扩展名可能对应不同格式。向桌面端交付时显式指定目标格式并使用新文件名。`--no-overwrite` 可防止覆盖已有输出。

```powershell
jlceda convert led_board.epro led_native.epro2 --format epro2 --no-overwrite
jlceda inspect led_native.epro2 --json
jlceda convert led_board.epro led_v2.epro --format epro --no-overwrite
```

第一条命令输出原生 V3，最后一条输出原生 V2。若需保存为 SDK 格式，使用 `--format jlceda`。转换后在桌面客户端打开副本，复核图纸、封装、网络和层信息。读取成功不能保证所有原生对象都能无损往返。

## 定位规则错误

```powershell
jlceda erc led_board.epro
jlceda drc led_board.epro --board MainPCB
jlceda validate led_board.epro --json
```

- **ERC** 检查原理图电气连接。出现引脚错误时，根据位号和引脚号检查导线端点、电源标记与网络名。
- **DRC** 检查 PCB。`DRC006` 表示铜、焊盘或铺铜与禁布区或开槽相交，`CUTOUT` 贯穿所有铜层。若出现 `DRC007`，查看报告中未布线的网络和两端焊盘。原理图同步到 PCB 后仍需布线。
- **validate** 汇总工程检查结果。自动化脚本可在命令结束后检查 `$LASTEXITCODE`，遇到非零值先处理错误。

## 导出与检查制造文件

选一个新的输出目录，避免旧文件混入本次检查。

```powershell
jlceda export-mfg led_board.epro --board MainPCB --out .\mfg-check
jlceda verify-mfg .\mfg-check --min-aperture 0.08 --min-drill 0.15 --json
jlceda review-mfg led_board.epro --board MainPCB --fab-tier standard --report-md .\mfg-review.md --json
jlceda verify-mfg led_board.epro --deep --fab-tier precision --solder-mask-expansion 0.05 --report-json .\mfg-review.json
```

| 输出 | 核对内容 |
| --- | --- |
| Gerber、Excellon | 板框、铜层、阻焊、丝印和钻孔 |
| BOM、CPL | 器件数量、位号、贴装坐标、角度与板面 |
| `netlist_report.json` | 网络连接记录 |

两个阈值分别是最小光圈尺寸和最小钻孔直径，单位均为 mm。请按板厂工艺调整。`verify-mfg` 检查导出结果，`verify-mfg --deep` 与 `review-mfg` 进一步执行打样级复杂板 DFM 与 Gerber/Excellon 深度几何复核（覆盖线宽/间距、阻焊桥、丝印压焊盘、孔环、槽孔/NPTH 间距、酸角陷阱、孤岛铜皮、器件禁布区碰撞与 BOM/CPL 一致性），并输出推荐工艺等级及 Markdown/JSON 报告。需要由桌面客户端导出时，使用[桌面导出命令](../extension/easyeda-pro-bridge/README.md#检查与导出)。

## 自动布线、拼板与成本估算

下面的布线、拼板、STEP 导出和估价命令各自读取原工程，输出到不同文件。若要对布线结果拼板，请先对 `routed.epro` 执行 DRC，再把拼板命令的输入换成该文件。

```powershell
jlceda autoroute led_board.epro --out routed.epro
jlceda drc routed.epro --board MainPCB
jlceda panelize led_board.epro --rows 2 --cols 2 --mode vcut --out panel.epro
jlceda export-step led_board.epro --out board.step
jlceda export-step led_board.epro --detail detailed --out board_detailed.step
jlceda view led_board.epro --out board_viewer.html
jlceda view led_board.epro --board MainPCB --fab-tier precision --out board_viewer.html --overwrite --json
jlceda view-sch led_board.epro --out sch_viewer.html
jlceda view-sch led_board.epro --page Page1 --no-erc --out sch_viewer.html --overwrite --json
jlceda quote-bom led_board.epro --qty 10 --out quote.csv
jlceda quote-bom led_board.epro --qty 10 --offline --out quote_offline.csv
jlceda search-lcsc "AMS1117-3.3" --limit 5
jlceda fetch-part C6186 --out c6186.json
jlceda fetch-footprint C6186 --out c6186_fp.json
jlceda import-part C6186 led_board.epro --out led_with_c6186.epro
```

- **布线**。先查看 `remaining_airwires`。首页示例已经布线，出现 `0/0 nets routed` 属于预期结果。`--grid` 指定网格间距（mm），`--auto-place` 会在布线前调整器件布局。
- **等长与差分对**。Python 脚本可从 `jlceda.pcb` 导入 `measure_net_length`、`check_matched_lengths`、`check_diff_pairs` 和 `tune_net_length`。参见[等长测试示例](../tests/test_pcb_length_tuning.py)。
- **拼板**。示例生成两行两列的 V 割拼板。使用邮票孔时改为 `--mode mousebites`。`--rail` 指定上下工艺边宽度（mm）。
- **三维导出**。`export-step` 离线生成 STEP AP214 文件。按实际板厚设置 `--thickness`（默认 1.6 mm），使用 `--detail detailed` 可输出多实体精细器件封装（本体、1 脚倒角/缺口、弯脚/直插引脚、圆柱件）、板框槽孔/钻孔（`--include-holes/--no-include-holes`）及 AP214 表面着色（`--include-colors/--no-include-colors`）。
- **二维交互式 PCB 查看器（HTML5）**。`jlceda view` 生成零外部依赖、可离线在浏览器打开的交互式 HTML5 2D 查看器，集中展示板框/开槽/禁布区、各铜层走线焊盘过孔、布尔裁剪后的铺铜（含散热焊盘桥接与被移除死铜孤岛）、矢量丝印、飞线与 DRC/DFM 问题定位（点击问题可自动居中并激活对应图层），同时支持正反面镜像翻转（`B`）、适应屏幕（`F`）、网络搜索高亮与两点测距（`M`）。常用选项：
  - `--out` / `-o`：目标 `.html` / `.htm` 文件路径；`--overwrite` 允许覆盖已有文件。
  - `--board` / `-b`：多板工程中指定板名或 UUID；`--title` 自定义页面标题。
  - `--fab-tier`：`standard` 或 `precision`（控制 DFM 复核工艺等级），配合 `--thickness`（默认 `1.6` mm）与 `--solder-mask-expansion`。
  - `--drc/--no-drc`、`--dfm/--no-dfm`、`--clipped-pours/--no-clipped-pours`、`--islands/--no-islands`、`--ratsnest/--no-ratsnest`：按需开关规则检查叠加层、真实铺铜裁剪及飞线。
  - `--json`：以 JSON 格式输出 `BoardViewerSummary` 摘要。
- **二维交互式原理图查看器（HTML5）**。`jlceda view-sch` 将工程内所有原理图页导出为零外部依赖、可离线在浏览器打开的单文件 HTML5 查看器：多页标签、缩放/平移/适应图纸（`F`）、2.54 mm（100 mil）网格开关（`G`）、导线/总线/引脚号与名称/网络标签/ERC 标记叠加层开关；点击器件显示位号、值、器件、封装、LCSC 料号、MPN 与引脚-网络表，点击导线或网络标签高亮整条网络（跨页网络提供页面跳转徽标）；顶部搜索框可按位号、值、LCSC 料号和网络名过滤；右侧 ERC 面板列出 ERC001-ERC008 问题，点击后自动切页并缩放到对应坐标。常用选项：
  - `--out` / `-o`：目标 `.html` / `.htm` 文件路径；`--overwrite` 允许覆盖已有文件。
  - `--page` / `-p`：首个显示的页（UUID 或页名）；`--title` 自定义页面标题。
  - `--erc/--no-erc`、`--net-labels/--no-net-labels`、`--pin-numbers/--no-pin-numbers`、`--grid/--no-grid`：控制 ERC 叠加层与初始显示项。
  - `--json`：以 JSON 格式输出 `SchematicViewerSummary` 摘要。
- **估价**。`--qty 10` 表示组装十块板。`quote-bom` 默认启用立创商城实时报价与库存查询（`--online`），离线或网络不可达时回退内置目录；使用 `--offline` 强制仅用离线目录，使用 `--strict-online` 禁用离线回退。留意 `Unpriced` 中未计价的条目，下单前请核实当前库存与实际价格。
- **在线元件与封装拉取**。`search-lcsc`、`fetch-part`、`fetch-footprint` 和 `import-part` 支持直接按立创料号检索和获取真实符号/封装并导入 `.epro` / `.epro2` 工程（原地更新需要 `--overwrite`；`.eprj2` / `.eprj3` 需配合 `--out` 另存）。

## Python 接口

在示例工程所在目录运行以下代码，读取工程并打印名称。完整的创建、布线和保存流程见 [led_board.py](../examples/led_board.py)。

```python
from pathlib import Path
from jlceda import EdaAPI
from jlceda.pcb.viewer import BoardViewerOptions, export_board_viewer

api = EdaAPI(workspace_root=Path.cwd())
project = api.load_project("led_board.epro")
print(project.name)  # LED_Board

# 方式一：通过 EdaAPI 门面导出当前绑定 PCB 的交互式 HTML5 查看器
opts = BoardViewerOptions(
    output_path=Path("board_viewer.html"),
    fab_tier="precision",
    overwrite=True,
)
html_text, summary = api.export_board_viewer(options=opts)

# 方式二：直接调用 jlceda.pcb.viewer 模块
html_text2, summary2 = export_board_viewer(api.pcb_Document, options=opts, lib_registry=api.lib_LibrariesList)

# 原理图查看器：导出工程内全部页（输出文件已存在时会被原子替换）
from jlceda.sch.viewer import SchematicViewerOptions

sch_html, sch_summary = api.export_schematic_viewer(
    options=SchematicViewerOptions(title="LED_Board 原理图"),
    output_path=Path("sch_viewer.html"),
)
print(sch_summary.page_count, sch_summary.net_count, sch_summary.erc_passed)
```

| 模块 | 入口与用途 |
| --- | --- |
| `eda`、`dmt` | 用 `EdaAPI` 创建或加载工程，调用 `bind_schematic` 和 `bind_board` 选择当前页和板 |
| `lib`、`sch` | 查找符号和封装，放置器件，连接引脚，导出 BOM 与 SPICE 网表 |
| `pcb` | 板框、叠层、走线、铺铜、规则检查和制造输出 |
| `core`、`sys` | 单位换算、几何、文件存储、消息和 RPC 服务 |
| `live` | 用 `LiveEdaClient` 访问桌面画布 |

`sync_schematic_to_pcb` 将原理图连接关系同步给 PCB。保存 SDK 工程前调用 `sync_active_to_project()`，再调用 `dmt_Project.save_project(...)`。这两步在本地运行，不会修改桌面端的打开文件。

用 `jlceda catalog --domain sch` 查看原理图接口，或用 `jlceda catalog --json` 获取完整目录。

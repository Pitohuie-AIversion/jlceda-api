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
```

| 输出 | 核对内容 |
| --- | --- |
| Gerber、Excellon | 板框、铜层、阻焊、丝印和钻孔 |
| BOM、CPL | 器件数量、位号、贴装坐标、角度与板面 |
| `netlist_report.json` | 网络连接记录 |

两个阈值分别是最小光圈尺寸和最小钻孔直径，单位均为 mm。请按板厂工艺调整。`verify-mfg` 检查导出结果，即使通过也应复核设计规则和生产预览。需要由桌面客户端导出时，使用[桌面导出命令](../extension/easyeda-pro-bridge/README.md#检查与导出)。

## 自动布线、拼板与成本估算

下面的布线、拼板、STEP 导出和估价命令各自读取原工程，输出到不同文件。若要对布线结果拼板，请先对 `routed.epro` 执行 DRC，再把拼板命令的输入换成该文件。

```powershell
jlceda autoroute led_board.epro --out routed.epro
jlceda drc routed.epro --board MainPCB
jlceda panelize led_board.epro --rows 2 --cols 2 --mode vcut --out panel.epro
jlceda export-step led_board.epro --out board.step
jlceda quote-bom led_board.epro --qty 10 --out quote.csv
```

- **布线**。先查看 `remaining_airwires`。首页示例已经布线，出现 `0/0 nets routed` 属于预期结果。`--grid` 指定网格间距（mm），`--auto-place` 会在布线前调整器件布局。
- **等长与差分对**。Python 脚本可从 `jlceda.pcb` 导入 `measure_net_length`、`check_matched_lengths`、`check_diff_pairs` 和 `tune_net_length`。参见[等长测试示例](../tests/test_pcb_length_tuning.py)。
- **拼板**。示例生成两行两列的 V 割拼板。使用邮票孔时改为 `--mode mousebites`。`--rail` 指定上下工艺边宽度（mm）。
- **三维导出**。`export-step` 离线生成 STEP AP214 文件。按实际板厚设置 `--thickness`，默认值为 1.6 mm。
- **估价**。`--qty 10` 表示组装十块板。命令使用离线价格估算物料成本，留意 `Unpriced` 中未计价的条目。下单前请核实当前库存与实际价格。

## Python 接口

在示例工程所在目录运行以下代码，读取工程并打印名称。完整的创建、布线和保存流程见 [led_board.py](../examples/led_board.py)。

```python
from pathlib import Path
from jlceda import EdaAPI

api = EdaAPI(workspace_root=Path.cwd())
project = api.load_project("led_board.epro")
print(project.name)  # LED_Board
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

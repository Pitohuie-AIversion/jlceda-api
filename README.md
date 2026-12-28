# 嘉立创 EDA 专业版 Python 工具集 · jlceda

通过 AI 客户端、Python 或命令行，从器件和网络连接生成原理图与 PCB，运行 ERC / DRC，导出生产资料。本地工程可离线处理。读写嘉立创 EDA 专业版中已打开的画布时，再启用桌面插件。

## 用 AI 生成第一块板

1. **Windows x64 便携版**用户完整解压 `jlceda-0.1.7-windows-x64.zip`，双击 `MCP-Config.cmd`，无需安装 Python。**Python 版**用户按下方步骤安装后运行 `jlceda mcp --print-config`。
2. 将生成的 `jlceda` 配置合并到 AI 客户端的本地 stdio 服务列表，刷新或重启。已有的其他服务请保留。
3. 对 AI 说「用 jlceda_verify_manifest 检查接口，再查 LED_0603 和 R_0603 的引脚」。看到 `217/217` 和器件引脚后，按[示例生成并检查 LED 板](docs/MCP_AI_GUIDE.md#3-生成第一块板)。

[AI / MCP 指南](docs/MCP_AI_GUIDE.md)与 [AI Agent 接入与提示词指南](docs/AGENT_ONBOARDING.md)包含 Antigravity、Codex、Cursor、Claude Desktop、Cherry Studio、VS Code（stdio）以及 Dify、Coze、n8n、OpenAI/Claude SDK、LangGraph（`jlceda mcp --http` Streamable HTTP + Bearer 鉴权）的完整接入配方与通用 System Prompt。MCP 提供 **21 个工作流工具和 2 个只读资源**（支持通过 `jlceda_fetch_lcsc_part` 在线拉取立创商城器件或通过 `jlceda_define_part` 与 **25 个 IPC-7351 封装模板**定义自定义器件，或使用内置 **20 个标准器件**），SDK 的 **217 项接口**可通过工具查询。MCP 默认保留已有输出文件。

## 使用入口

| 我想做什么 | 从这里开始 |
| --- | --- |
| 跑通第一个工程 | [安装](#安装)后运行 [LED 示例](examples/led_board.py) |
| 接入 AI Agent / 复制提示词与 HTTP 配置 | [AI / MCP 指南](docs/MCP_AI_GUIDE.md) · [Agent 接入与提示词指南](docs/AGENT_ONBOARDING.md) · [云端多租户部署](docs/CLOUD_DEPLOYMENT.md) |
| 检查已有工程、转换格式或导出生产资料 | [工程操作指南](docs/USAGE.md) |
| 自动布线、拼板、导出 STEP 或估算 BOM 成本 | [PCB 操作示例](docs/USAGE.md#自动布线拼板与成本估算) |
| 连接桌面客户端 | [下载插件 v0.1.7](extension/easyeda-pro-bridge/jlceda-python-bridge-0.1.7.eext) · [安装、连接与排错](extension/easyeda-pro-bridge/README.md) |
| 编写自动化脚本 | [Python 示例与模块索引](docs/USAGE.md#python-接口) · [接口目录](docs/INTERFACE_CATALOG.md) |

## 安装

如果使用便携包，在解压目录把下面命令中的 `jlceda` 换成 `.\jlceda.exe`。运行 Python 示例或开发项目时需要 **Python 3.11 或更高版本**。Node.js 仅用于插件开发与测试。

以下命令在含有 `pyproject.toml` 的源码目录中运行。已有 wheel 时，将 `python -m pip install -e .` 换为 `python -m pip install .\jlceda_api-0.1.7-py3-none-any.whl`，按实际位置修改文件路径。

```powershell
python --version
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
jlceda verify-manifest --strict
```

看到 `Manifest Verification: PASSED` 表示接口检查通过。重新打开终端后需再次激活虚拟环境。若 PowerShell 限制脚本执行，可跳过激活，将命令中的 `python` 和 `jlceda` 分别换成虚拟环境里的 `python.exe` 和 `jlceda.exe` 的完整路径。

## 创建并检查 LED 工程

在仓库根目录运行下面的命令。示例会在临时目录中生成一个 40 × 30 mm 的双器件工程，连接 R1 与 D1，并在顶层铺设一条 0.25 mm 宽的走线。

```powershell
$demo = Join-Path $env:TEMP ("jlceda-" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $demo
$example = Resolve-Path .\examples\led_board.py
Push-Location $demo
python $example
jlceda inspect led_board.epro
jlceda validate led_board.epro
```

预期看到 `LED_Board`、原理图 `Main` 和电路板 `MainPCB`。`validate` 应报告 ERC、DRC 均为 `PASSED`。接着导出制造文件并检查输出目录。

```powershell
jlceda export-mfg led_board.epro --board MainPCB --out .\mfg
jlceda verify-mfg .\mfg
Pop-Location
Write-Output $demo
```

最后一行打印工程和 `mfg` 所在目录。示例用于验证流程，板上没有供电接口。`led_board.epro` 是 SDK 工程归档，交给桌面端前请参考[格式转换说明](docs/USAGE.md#工程格式与转换)。

## 连接桌面客户端

1. 下载上方的 `.eext` 文件。若打开的是仓库文件页，点击 **Download** 下载原文件。便携包内的 `extension/easyeda-pro-bridge` 目录也包含安装包。
2. 在嘉立创 EDA 专业版 2.2.0 或更高版本的扩展管理器导入插件，开启「允许外部交互」。
3. 在已激活虚拟环境的终端运行 `jlceda serve --port 8765`，保持终端运行。
4. 在客户端的 **jlceda Bridge** 菜单先点 **Check Local RPC Server**，再点 **Start Reverse Canvas Sync**。
5. 在另一个已激活虚拟环境的终端运行 `jlceda live ping`，确认客户端响应。

**首次同步请使用工程副本。** `jlceda live sync` 默认使用 `replace`，会先清理目标画布上的图元。详见[同步模式与故障排查](extension/easyeda-pro-bridge/README.md)。

## 设计和制造能力

| 工作 | 入口和检查要点 |
| --- | --- |
| 原理图与 PCB | 查标准库、放置器件、提取网表，运行 ERC 后将连接同步到 PCB。SPICE 可校验网表结构，仿真还需对应模型和求解器 |
| 自动布局布线 | `jlceda autoroute` 使用多层网格 A*。适合中小规模板，检查未布通的网络和剩余飞线，再运行 DRC |
| 等长与差分 | MCP `jlceda_length_tuning` 或 [Python 接口](docs/USAGE.md#自动布线拼板与成本估算)可测长、检查偏差和差分间距、用蛇形走线补长 |
| 拼板 | `jlceda panelize` 支持 V 割、邮票孔、工艺边、定位孔及 Mark 点 |
| 三维预览 | `jlceda export-step` 导出 STEP AP214，支持 `--detail standard`（兼容单实体轮廓）与 `--detail detailed`（多实体精细封装外形、弯脚/插针穿板伸出、开槽/钻孔与 AP214 表面着色） |
| 二维交互预览 | `jlceda view` 导出零依赖离线 HTML5 2D 交互式 PCB 查看器，支持多层可见性与透明度控制、布尔裁剪铺铜（含散热焊盘与死铜孤岛）、矢量丝印、网络高亮、DRC/DFM 问题点击定位及两点测距；`jlceda view-sch` 导出多页原理图查看器，支持器件/引脚网络表检视、跨页网络高亮与跳转、位号/值/LCSC 料号/网络搜索及 ERC 问题点击定位 |
| 在线器件与物料估价 | `jlceda search-lcsc` / `fetch-part` / `fetch-footprint` / `import-part` 从立创商城 / EasyEDA 在线搜索并导入符号、封装与器件；`jlceda quote-bom` 默认启用在线 LCSC 实时阶梯价与库存查询（支持 `--offline` 与 `--strict-online`，离线内置 22 个料号，Python 可自行提供 `fetcher`）。以采购时的报价和库存为准 |
| 制造资料与打样复核 | `jlceda export-mfg` 输出 Gerber、Excellon、BOM、CPL 和网表报告，`jlceda verify-mfg`（含 `--deep` 模式）与 `jlceda review-mfg` 提供打样级复杂板 DFM 与 Gerber/Excellon 深度几何检查（`DFM101`–`DFM114` / `DFM201`–`DFM210`），支持工艺能力分级与 Markdown/JSON 复核报告导出 |

**文件兼容性**。可读写 SDK `.epro`、原生 V2 `.epro` 和原生 V3 `.epro2`。`.eprj2` 数据库与 `.eprj3` 目录可作为输入。仅含不透明 `history_data` 快照的 `.eprj2` 需要先在桌面客户端导出。原生格式转换可能保留不完整，请参考[工程格式与转换](docs/USAGE.md#工程格式与转换)，使用副本复查。

**桌面同步**。MCP 的 `sync_project` 默认使用 `upsert`，仍会写入当前画布。先让 AI 读取工程和文档信息，确认目标后再操作。`jlceda serve` 负责连接插件，`jlceda mcp` 由 AI 客户端通过 stdio 启动。

## 开发与验证

```powershell
python -m pip install pytest
$env:PYTHONUTF8 = "1"
python -m pytest -q
jlceda catalog --domain pcb
jlceda --help
jlceda live --help
```

桌面实机测试默认跳过。插件已连接时设置 `$env:JLCEDA_LIVE_TEST = "1"` 可一并运行只读测试。协议联调见[官方 Python 客户端示例](examples/mcp_smoke.py)与[接入指南](docs/MCP_AI_GUIDE.md#排错与互操作验证)。插件开发者可按[插件构建步骤](extension/easyeda-pro-bridge/README.md#从源码构建)运行 TypeScript 测试并重新打包。

## 本地打包

在独立虚拟环境中安装项目后，以下命令将 wheel 和源码包写入 `dist`。Windows x64 便携包需要额外安装 PyInstaller，并在包含插件与文档的完整仓库中构建。构建时请使用空的 `dist/jlceda` 目标目录。

```powershell
python -m pip install build
python -m build
# 仅构建 Windows x64 便携包时执行
python -m pip install "pyinstaller>=6.17,<7"
python scripts/build_windows.py
```

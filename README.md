# 嘉立创 EDA 专业版 Python 工具集 · jlceda

用 Python 或命令行创建原理图和 PCB、检查工程、导出制造文件。处理本地工程时可以独立运行。要操作嘉立创 EDA 专业版中打开的画布，还需安装 **jlceda Python RPC Bridge** 插件。

| 我想做什么 | 从这里开始 |
| --- | --- |
| 跑通第一个工程 | [安装](#安装)后运行 [LED 示例](examples/led_board.py) |
| 检查已有工程、转换格式或导出生产资料 | [工程操作指南](docs/USAGE.md) |
| 自动布线、拼板、导出 STEP 或估算 BOM 成本 | [PCB 操作示例](docs/USAGE.md#自动布线拼板与成本估算) |
| 连接桌面客户端 | [下载插件 v0.1.3](extension/easyeda-pro-bridge/jlceda-python-bridge-0.1.3.eext) · [安装、连接与排错](extension/easyeda-pro-bridge/README.md) |
| 编写自动化脚本 | [Python 示例与模块索引](docs/USAGE.md#python-接口) · [接口目录](docs/INTERFACE_CATALOG.md) |

## 安装

需要 **Python 3.11 或更高版本**。克隆仓库或解压源码后，在含有 `pyproject.toml` 的根目录打开 PowerShell。以下示例使用 Windows，离线功能无需安装 Node.js 或桌面插件。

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

1. 下载上方的 `.eext` 文件。若打开的是仓库文件页，点击 **Download** 下载原文件。GitLab 用户也可从项目的 **Releases → v0.1.3** 获取安装包。
2. 在嘉立创 EDA 专业版 2.2.0 或更高版本的扩展管理器导入插件，开启「允许外部交互」。
3. 在已激活虚拟环境的终端运行 `jlceda serve --port 8765`，保持终端运行。
4. 在客户端的 **jlceda Bridge** 菜单先点 **Check Local RPC Server**，再点 **Start Reverse Canvas Sync**。
5. 在另一个已激活虚拟环境的终端运行 `jlceda live ping`，确认客户端响应。

**首次同步请使用工程副本。** `jlceda live sync` 默认使用 `replace`，会先清理目标画布上的图元。详见[同步模式与故障排查](extension/easyeda-pro-bridge/README.md)。

## 开发与验证

```powershell
python -m pip install pytest
$env:PYTHONUTF8 = "1"
python -m pytest -q
jlceda catalog --domain pcb
jlceda --help
jlceda live --help
```

桌面实机测试默认跳过。插件开发者可按[插件构建步骤](extension/easyeda-pro-bridge/README.md#从源码构建)运行 TypeScript 测试并重新打包。

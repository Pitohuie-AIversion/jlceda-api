# jlceda Python RPC Bridge v0.1.4

插件将嘉立创 EDA 专业版桌面客户端与本机 Python 服务连接起来。客户端可以查询 Python 器件库，Python 脚本也可以通过插件读取和修改当前画布。

## 安装与首次连接

需要嘉立创 EDA 专业版 **2.2.0 或更高版本**，以及按[项目首页](../../README.md#安装)安装好的 Python 环境。直接安装插件无需 Node.js。

1. 下载 [jlceda-python-bridge-0.1.4.eext](jlceda-python-bridge-0.1.4.eext)。在仓库文件页选择下载原文件，保留 `.eext` 后缀。
2. 在客户端打开「设置 / 高级 → 扩展 → 扩展管理器 → 导入扩展」，选择安装包。在扩展详情中开启「允许外部交互」。
3. 在已激活虚拟环境的终端启动服务。默认只监听本机，按 `Ctrl+C` 停止。

```powershell
jlceda serve --port 8765
```

4. 在主页、原理图或 PCB 编辑器打开 **jlceda Bridge** 菜单。点击 **Check Local RPC Server** 验证客户端可以访问 Python 服务。
5. 点击 **Start Reverse Canvas Sync**，让插件轮询 Python 下发的画布命令。另开一个已激活虚拟环境的终端执行以下命令。

```powershell
Invoke-RestMethod http://127.0.0.1:8765/health
jlceda live ping --json
```

`/health` 返回 `ok: true` 说明 Python 服务在运行。`live ping` 还需要插件响应。可在 **Bridge Connection Status** 查看连接状态，完成操作后点 **Stop Reverse Canvas Sync** 停止轮询。

## 端口与访问令牌

使用自定义端口时，在 **Configure Bridge URL** 中填入服务根地址，例如 `http://127.0.0.1:8766`，不要附加 `/rpc`。若启用鉴权，在 **Configure Bridge Token** 中填写相同的令牌。插件会保存这些设置。

以下示例假定已在两个终端中设置相同的 `JLCEDA_BRIDGE_TOKEN` 环境变量。先停止旧服务，再分别运行：

```powershell
# 服务终端会自动读取 JLCEDA_BRIDGE_TOKEN
jlceda serve --port 8766
```

```powershell
# 调用终端，其他 live 子命令也需要相同的参数
jlceda live ping --url http://127.0.0.1:8766 --token $env:JLCEDA_BRIDGE_TOKEN
```

## 检查与导出

下面的示例使用默认端口且未启用令牌。先在桌面客户端打开目标工程，使用 **Inspect Active Project & Document** 核对当前工程和文档。在对应编辑器内执行检查或导出。

```powershell
jlceda live drc --domain sch
jlceda live drc --domain pcb
jlceda live export gerber --out .\Gerber.zip
jlceda live export sch-pdf --out .\schematic.pdf
```

也可从插件菜单选择 **Run Active Canvas DRC / ERC**。**Search jlceda Component Library** 可按名称、MPN 或 LCSC 编号查找器件。**Show Python Interface Catalog** 和 **Verify Manifest via Python** 用于检查 Python 接口。

## 同步到桌面画布

**这一步会修改桌面工程。先备份，在副本中试用。** 下方命令将本地工程写入当前桌面工程。把终端切换到 `led_board.epro` 所在目录，并再次核对客户端当前工程。

```powershell
jlceda live sync .\led_board.epro --mode upsert
```

- `upsert` 尝试按位号匹配器件，仍可能新增图元或替换板框。重复执行前检查已有图元。
- `replace` 是默认模式，会先清理目标页或板上的图元，再写入新内容。
- `--save` 让客户端在同步后保存文档。省略它仍会修改画布。首次建议在界面中核对后手动保存。

## Python 连接示例

```python
from jlceda import LiveEdaClient

with LiveEdaClient(base_url="http://127.0.0.1:8765", timeout=15.0) as client:
    client.wait_for_connected(timeout=10.0)
    print(client.ping())
```

插件通过 `POST /rpc` 调用 Python 方法。反方向由插件使用 `GET /canvas/poll` 领取指令，再用 `POST /canvas/result` 回传结果。

## 故障排查

| 现象 | 处理方法 |
| --- | --- |
| 找不到 `jlceda` | 在当前终端激活安装时创建的虚拟环境，执行 `python -m pip show jlceda-api` |
| `/health` 连接失败 | 确认服务终端仍在运行，核对启动时显示的监听端口 |
| 浏览器能访问服务，插件检查失败 | 核对「允许外部交互」与插件根地址，点击 **Reconnect Bridge Now** |
| 返回 401 | 对照服务端、插件和命令行的令牌，修改后重新连接 |
| 服务正常但 `live ping` 超时 | 启动反向同步，查看 **Bridge Connection Status**，确认插件和命令行访问同一服务 |

## 从源码构建

仅修改插件时需要 Node.js 与 npm。在仓库根目录运行。打包脚本会重写同版本的 `.eext` 文件。

```powershell
Set-Location .\extension\easyeda-pro-bridge
npm.cmd ci
npm.cmd run typecheck
npm.cmd run build
npm.cmd test
python -X utf8 scripts/pack_eext.py
python -m zipfile -t jlceda-python-bridge-0.1.4.eext
```

安装包包含 `extension.json`、`dist/index.js` 和本说明文件。版本号取自 `extension.json`。

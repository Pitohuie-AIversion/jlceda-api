# 让 AI 操作嘉立创 EDA 工程

[返回首页](../README.md) · [AI Agent 接入与提示词指南](AGENT_ONBOARDING.md) · [工程操作指南](USAGE.md) · [桌面插件](../extension/easyeda-pro-bridge/README.md) · [Python 接口目录](INTERFACE_CATALOG.md)

先让 AI 生成一个本地工程，再按需要连接桌面画布。离线流程可以建板、运行 ERC 和 DRC、自定义器件并导出制造文件。只有读写已打开的桌面画布需要 `jlceda serve` 和 `.eext` 插件。如需直接复制的通用 AI System Prompt / Skill 模板，以及 Dify、Coze、n8n、OpenAI SDK、Claude SDK、LangGraph、Cherry Studio 等客户端的完整接入配方，请先阅读 [AI Agent 接入与提示词指南](AGENT_ONBOARDING.md)。

## 1. 生成适合本机的配置

**Windows x64 便携包**。把 ZIP 完整解压到固定目录，保留 `jlceda.exe` 旁的 `_internal`。双击 `MCP-Config.cmd`，复制从第一个 `{` 到最后一个 `}` 的 JSON。也可以在解压目录运行 `.\jlceda.exe mcp --print-config`。移动目录后请重新生成。

**Python 用户**。按[安装说明](../README.md#安装)安装 wheel 或源码，在相应虚拟环境中运行以下命令。第一条打印配置，第二条列出工具参数，均会自动退出。

```powershell
jlceda mcp --print-config
jlceda mcp --list-tools
```

生成的配置使用绝对路径，不依赖 AI 客户端的 `PATH`。便携版的输出类似下面的示例，请使用自己电脑上的实际路径。

```json
{
  "mcpServers": {
    "jlceda": {
      "command": "D:\\Tools\\jlceda\\jlceda.exe",
      "args": ["mcp"]
    }
  }
}
```

Python 版会使用虚拟环境的 Python 可执行文件和 `["-m", "jlceda.mcp_server"]`。若已将 `jlceda-mcp` 加入客户端的 `PATH`，也可直接将它设为 `command`，不传参数。

## 2. 添加本地 stdio 或 Streamable HTTP 服务

### 本地 stdio 模式

选择 **stdio**。客户端会自行启动进程。已有其他服务时，只合并 `jlceda` 这一项并保留原有配置。

| 客户端 | 如何填写 |
| --- | --- |
| [Antigravity](https://antigravity.google/docs/mcp/) | 在自定义 MCP 服务配置 `mcp_config.json` 的 `mcpServers` 下加入 `jlceda` |
| [Codex](https://developers.openai.com/codex/mcp) | 在 `%USERPROFILE%\.codex\config.toml` 中追加 `[mcp_servers.jlceda]`（详见[接入指南](AGENT_ONBOARDING.md#42-codex)） |
| [Cursor](https://cursor.com/docs/context/mcp) | 在 MCP 设置中编辑 `mcp.json`。项目配置可放在 `.cursor/mcp.json`，个人绝对路径不建议提交到仓库 |
| [Claude Desktop](https://modelcontextprotocol.io/docs/develop/connect-local-servers) | 打开 Settings → Developer → Edit Config，合并 `mcpServers`，保存并完全退出后重启 |
| [Cherry Studio](https://docs.cherry-ai.com/advanced-basic/mcp/config) | 手动新增 stdio 服务。命令栏填可执行文件路径，参数栏按顺序逐项填 `args`，路径本身不加 JSON 引号 |
| [VS Code](https://code.visualstudio.com/docs/agent-customization/mcp-servers) | 在 `.vscode/mcp.json` 中将顶层键改为 `servers`，在 `jlceda` 内加入 `"type": "stdio"`，保留原来的 `command` 与 `args` |

### Streamable HTTP 模式

对于 Dify、Coze、n8n、OpenAI SDK、Claude SDK、LangGraph 或 Cherry Studio HTTP 等通过远程/HTTP 协议接入的客户端，可直接启动内置的纯 Python Streamable HTTP MCP 服务：

```powershell
jlceda mcp --http --host 127.0.0.1 --port 8766
```

- 端点地址为 `http://127.0.0.1:8766/mcp`，默认开启 **Bearer Token 鉴权**（自动生成高强度随机令牌并在启动时打印一次，也可通过 `--auth-token` 或 `JLCEDA_MCP_TOKEN` 指定）。
- 客户端需携带请求头 `Authorization: Bearer <token>`；`GET /health` 仅用于存活探针，不暴露令牌。
- 完整的 Dify / Coze / n8n / OpenAI / Claude / LangGraph / Cherry Studio HTTP 配置配方及安全参数（`--allow-remote`、`--custom-parts-file` 等）见 [AI Agent 接入与提示词指南](AGENT_ONBOARDING.md#2-streamable-http-mcp-启动与安全指南)。
- 团队共享与公网 HTTPS 多租户部署（哈希 API Key、RBAC 权限隔离、工作区路径沙箱、限流、审计日志、Docker Compose + Caddy/Nginx）见 [云端部署与多租户安全指南](CLOUD_DEPLOYMENT.md)。

界面会随版本变化。保存后刷新工具列表，或重启客户端。以下请求可检查连接，不会改动本地工程。

> 调用 jlceda_verify_manifest，告诉我 verified_entries、total_entries 和 stubs。再用 jlceda_search_parts 查 LED_0603，列出引脚号。

正常返回 `217/217` 和空的 `stubs`。服务发布 **21 个工具、2 个只读资源**（含 `jlceda_fetch_lcsc_part` / `jlceda_fetch_lcsc_footprint` 在线立创商城器件/封装拉取工具、`jlceda_define_part` 自定义器件工具与 **25 个 IPC-7351 封装模板**）。217 是 SDK 的设计接口数量，工具按工作流程组合这些接口。客户端如果只显示工具，仍然可以完成下面的任务。

## 3. 生成第一块板

把输出路径改为自己的空闲文件名。以下示例只有电阻和 LED，用来检查连接与布线，板上没有供电接口。

> 用 jlceda_create_project 生成 40 × 30 mm 的双层板，保存到 D:\EDA\led.epro。R1 用 R_0603，阻值 1k，D1 用 LED_0603。R1 的 1 脚接 VCC_3V3，R1 的 2 脚与 D1 的 1 脚接 LED_A，D1 的 2 脚接 GND。自动布局布线，另行读取保存后的工程运行 ERC 和 DRC。报告错误、警告、剩余飞线和输出路径，不覆盖已有文件。

要手动检查调用内容，`jlceda_create_project` 对应的 `arguments` 如下。

```json
{
  "name": "LED_Demo",
  "output_path": "D:\\EDA\\led.epro",
  "board_width_mm": 40,
  "board_height_mm": 30,
  "copper_layers": 2,
  "components": [
    {"designator": "R1", "part": "R_0603", "value": "1k"},
    {"designator": "D1", "part": "LED_0603"}
  ],
  "connections": [
    {"net": "VCC_3V3", "pins": [["R1", "1"]]},
    {"net": "LED_A", "pins": [["R1", "2"], ["D1", "1"]]},
    {"net": "GND", "pins": [["D1", "2"]]}
  ]
}
```

用 `jlceda_search_parts` 返回的 `name` 和字符串引脚号填写连接。`x`、`y` 用 mm，`rotation` 用度，`layer` 为 1（顶层）或 2（底层）。指定坐标的器件在布局期间固定。建板返回 `ok` 只表示已生成工程，另看 `erc_passed`、`drc_passed`、`remaining_airwires`。检查失败时请查看详细报告。

**采购前核对料号**。通过 MCP 改变标准阻容感器件的标称值时，按内置目录匹配封装和值。没有匹配项的器件会列入 `unassigned_lcsc_parts`，不会沿用默认值的料号。请核对实物的额定值、封装、容差和料号。

**文件与格式（含桌面端 `allowed-roots` 提示）**。路径由 MCP 进程在本机解析，推荐使用绝对路径。默认 `overwrite=false`，制造输出选新目录或空目录。建板、布线、调长和拼板用 `.epro` 默认保存 SDK 归档，用 `.epro2` 保存原生 V3。要创建原生 V2，使用 `.epro` 并指定 `target_format="epro"`。转换工具的 `auto` 会按源文件和目标后缀判断，交付前建议显式指定格式并复查。`.eprj2` 和 `.eprj3` 仅作为输入，详见[工程格式与转换](USAGE.md#工程格式与转换)。

若计划将生成的 `.epro2` 导入嘉立创 EDA 专业版 `4.1.128` 桌面端，请将输出路径保存到允许的工程目录下：`%USERPROFILE%\Documents\LCEDA-Pro\projects\`（或 `example-projects\`）。桌面端 `/api/client/readFileSync` 会拒绝外部路径并返回 `outside-allowed-roots`；`jlceda_create_project` 与 `jlceda_convert_project` 的返回值中也会包含 `desktop_import_ready`、`recommended_desktop_dir` 和 `desktop_path_hint` 字段供 Agent 自动判断。

## 4. 连接正在运行的桌面画布

1. 按[插件连接指南](../extension/easyeda-pro-bridge/README.md)导入 [Bridge v0.1.6](../extension/easyeda-pro-bridge/jlceda-python-bridge-0.1.6.eext)，允许外部交互。
2. 在另一个终端启动 `jlceda serve --port 8765`，便携版运行 `.\jlceda.exe serve --port 8765`。保持终端运行。已有服务时直接复用。
3. 在插件菜单选择 **Check Local RPC Server**，再选择 **Start Reverse Canvas Sync**。
4. 让 AI 按顺序调用 `jlceda_live_desktop` 的 `health`、`ping`、`project_info`、`current_doc`。`health.ok` 说明服务在线，`ping.has_eda` 说明扩展能访问编辑器。核对工程、文档和板名后再修改。

**同步会修改当前画布**。请先备份并在工程副本上试用。MCP 的 `sync_project` 需要 `project_path`，默认用 `upsert`，仍可能新增图元或替换板框。显式选 `replace` 会先清空目标图元。CLI 的 `jlceda live sync` 默认是 `replace`。两种入口的默认值不同。MCP 同步后请在桌面端人工检查再保存。

**令牌与非默认端口**。服务默认只监听本机。启用鉴权时，在服务进程和 MCP 进程中分别设置同一个 `JLCEDA_BRIDGE_TOKEN`，并在插件的 **Configure Bridge Token** 填写相同值。客户端未继承环境变量时，可在个人配置的 `jlceda` 项中设置 `env`，不要把真实令牌发给 AI 或提交到版本库。改端口时也要同步插件地址。以下命令会把自定义地址写进输出的配置，不包含令牌。

```powershell
jlceda mcp --bridge-url http://127.0.0.1:8766 --print-config
```

## 工具速查

| 工具 | 关键输入与结果 |
| --- | --- |
| `jlceda_catalog` | 用 `domain`、`query`、`limit` 筛选 SDK 接口，返回签名与说明 |
| `jlceda_verify_manifest` | 检查接口、参数签名和 AST 空桩 |
| `jlceda_search_parts` | 用 `query`、`classification`、`lcsc_part` 搜索标准库与自定义器件库；设置 `include_online=true`（及 `online_limit`）可同时检索立创商城在线目录并返回 `online_parts` |
| `jlceda_fetch_lcsc_part` | 按立创料号（如 `C25804`、`C6186`）在线拉取符号、封装、器件与实时报价/库存；可选 `import_to_custom_library=true` 写入自定义库，或导入到 `project_path` 并保存 |
| `jlceda_fetch_lcsc_footprint` | 按立创料号在线拉取 PCB 封装（焊盘、轮廓、丝印、3D 模型引用），可选导入到 `project_path` 并保存 |
| `jlceda_define_part` | 定义自定义 IC、模块或接插件：指定引脚电气属性与 **25 个 IPC-7351 `footprint_template`**（如 `SOIC-8`、`QFN-24`、`LQFP-48`，支持 `exposed_pad`）或 `custom_pads` |
| `jlceda_inspect_project` | 输入 `project_path`，查看格式、导入警告数、页、板和层数 |
| `jlceda_convert_project` | 指定 `src_path`、`dst_path` 和 `target_format`，格式可选 `jlceda`、`epro`、`epro2`、`auto` |
| `jlceda_create_project` | 见上面的 LED 示例。支持 2、4、6 层板 |
| `jlceda_run_erc` | 对所有原理图页运行电气规则检查 |
| `jlceda_run_drc` | 对选定 PCB 运行 DRC。多板工程用 `board` 指定板名或 UUID |
| `jlceda_export_spice` | `ground_mode` 可选 `strict`、`merge_all`、`star_tie`，返回网表和结构校验结果 |
| `jlceda_autoroute` | 可选 `auto_place`、`grid_mm`、`trace_width_mm`、`clearance_mm`，另存到 `output_path` |
| `jlceda_length_tuning` | `measure_nets` 测长，`diff_pairs` 和 `match_groups` 检查差分与等长。`tune_net` 与 `target_length_mm` 成对填写，省略 `output_path` 只预览 |
| `jlceda_panelize` | `rows` × `cols`，`mode` 选 `vcut` 或 `mousebites`，可配置工艺边与间距 |
| `jlceda_export_and_verify_mfg` | 导出 Gerber、钻孔、BOM、CPL 和网表报告并做 DFM。`verify_only=true` 时仅检查已有 `output_dir`；设置 `deep=true`（支持 `fab_tier`、`board_thickness_mm`、`solder_mask_expansion_mm` 与 `.md`/`.json` `report_path`）可运行打样级复杂板深度复核 |
| `jlceda_export_step` | 输出 STEP AP214（默认板厚 1.6 mm），支持 `detail_level="detailed"`（精细封装本体/引脚、槽孔钻孔 `include_holes`、表面着色 `include_colors`）并返回 `geometry_summary` |
| `jlceda_export_viewer` | 导出自包含离线 HTML5 2D 交互式 PCB 查看器到 `output_path`（`.html`/`.htm`），支持 `board`、`title`、`include_clipped_pours`、`include_removed_islands`、`include_drc`、`include_dfm`、`fab_tier`（`standard`/`precision`）、`board_thickness_mm`、`solder_mask_expansion_mm`、`include_ratsnest` 与 `overwrite`，可在浏览器中进行图层控制、铺铜/孤岛检视、网表高亮、DRC/DFM 点击定位及测距 |
| `jlceda_export_sch_viewer` | 导出自包含离线 HTML5 2D 交互式原理图查看器到 `output_path`（`.html`/`.htm`，需要 `mfg` 权限，默认不覆盖已有文件），汇总工程内所有原理图页，支持 `title`、`page`（页 UUID 或名称，作为首个显示页）、`include_erc`、`include_net_labels`、`include_pin_numbers`、`include_grid` 与 `overwrite`；浏览器中可多页切换、缩放平移、2.54 mm 网格、点击器件查看位号/值/LCSC/封装与引脚网络表、点击网络跨页高亮与跳转、按位号/值/LCSC 料号/网络搜索，以及 ERC001-ERC008 问题列表点击定位 |
| `jlceda_quote_bom` | 按 `boards_qty` 默认启用在线 LCSC 实时阶梯报价与库存校验（`online=true`、`strict_online=false` 自动回退离线目录），选填 `output_csv`。未计价料号另行核实 |
| `jlceda_live_desktop` | 读取连接与当前工程，支持 `selected`、`toast`、`sync_project`、`search_library`、`place_component`、`run_drc`，或用 `export` 写入 `output_path` |

资源 `jlceda://catalog` 返回完整接口清单，`jlceda://status` 返回版本、清单状态、桥接地址和是否已配置令牌。

## 排错与互操作验证

| 现象 | 处理 |
| --- | --- |
| 手动运行 `jlceda mcp` 后没有提示 | 正在等待客户端输入。按 Ctrl+C 退出，改用 `--print-config` 或 `--list-tools` |
| 找不到命令或模块 | 重新生成配置。核对路径，保留便携包的整个目录，或确认 Python 环境已安装 `jlceda-api` |
| 服务在线但无法读画布 | 检查插件是否轮询，遇到 `401` 时核对三处令牌。`/rpc` 是桌面桥地址，不能填作 MCP 端点 |
| `CONFLICT` | 选择新文件或空目录。确认允许替换后才使用 `overwrite=true` |
| `OPAQUE_V3_HISTORY_DATA` | 在嘉立创 EDA 专业版中另存为 `.epro2`、原生 V2 `.epro` 或 `.eprj3`，再读取 |

服务使用 [MCP stdio](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports)，以 UTF-8 单行 JSON-RPC 收发消息，支持 [2026-07-28 的服务发现](https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning) 和 [旧版 initialize 握手](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle)。也兼容发送 `Content-Length` 帧的适配器。服务进程无需安装 MCP Python SDK。

开发者可选装官方 Python 客户端运行[互操作示例](../examples/mcp_smoke.py)。它按实际生成的配置启动子进程，在临时目录验证查件、建板和 ERC/DRC，不操作桌面工程。

```powershell
python -m pip install "mcp>=2.3,<3"
python examples/mcp_smoke.py
# 使用便携版时，向示例传入程序路径和子命令
python examples/mcp_smoke.py .\jlceda.exe mcp
```

# AI Agent 接入与提示词指南（Onboarding）

[返回首页](../README.md) · [AI / MCP 接入指南](MCP_AI_GUIDE.md) · [云端部署指南](CLOUD_DEPLOYMENT.md) · [工程操作指南](USAGE.md) · [桌面插件](../extension/easyeda-pro-bridge/README.md) · [Python 接口目录](INTERFACE_CATALOG.md)

本文档提供 **jlceda v0.1.6**（`jlceda-mcp`）的通用 AI Agent 系统提示词与 Skill 模板、Streamable HTTP MCP 安全启动指南，以及 Dify、Coze、n8n、OpenAI SDK、Claude SDK、LangGraph、Cherry Studio、Antigravity、Codex、Claude Desktop、Cursor、VS Code 的标准连接配置。

- **能力规模**：**21 个 MCP 工具**、**2 个只读资源**（`jlceda://catalog`、`jlceda://status`），底层对应 **217 个 SDK 设计接口**。
- **内置器件与封装**：内置 **20 个标准器件**，以及 **25 个 IPC-7351 封装模板**（支持通过 `jlceda_define_part` 扩展任意自定义 IC、模块与接插件）。

---

## 1. 通用 AI Agent 系统提示词与 Skill 模板

### 1.1 可直接复制的通用 System Prompt

将以下提示词直接粘贴到任意 LLM / Agent 框架的 System Prompt 中：

```markdown
You are a PCB & Schematic Engineering Agent powered by `jlceda` MCP (v0.1.6).
Follow this mandatory workflow whenever designing or modifying electronics projects:

1. **Discover & Define Parts First**
   - Always call `jlceda_search_parts` before placing any component to check the 20 built-in standard parts and any previously defined custom parts (pass `include_online: true` to search the live LCSC / EasyEDA Pro catalog).
   - For any LCSC part (`C...`) discovered online, you can call `jlceda_fetch_lcsc_part` (`import_to_custom_library: true`) to fetch its real symbol, footprint, and pricing and register it directly into the custom library (use the returned `device_name`, e.g. `AMS1117-3.3_C6186`, in `jlceda_create_project`), or call `jlceda_fetch_lcsc_footprint` to inspect/import only its footprint.
   - For any IC, sensor, regulator, or connector NOT found in `jlceda_search_parts` or online LCSC, call `jlceda_define_part` first:
     - Provide `name`, `designator_prefix` (e.g., `"U"`, `"J"`, `"Q"`), `classification` (e.g., `"IC"`, `"CONNECTOR"`), `pins` (`number`, `name`, `electrical_type`, optional `side`), and `footprint_template` (e.g., `"SOIC-8"`, `"SOT-23"`, `"SOT-23-5"`, `"QFN-24"`, `"LQFP-48"`, `"HDR-1x6"`).
     - For QFN thermal pads, set `exposed_pad: true` and either include `{"number": "EP", "name": "GND", "electrical_type": "POWER_IN"}` in `pins` (or map via `pin_map`) or leave `"EP"` unmapped.
     - Use valid `electrical_type` values: `INPUT`, `OUTPUT`, `BIDIRECTIONAL`, `POWER_IN`, `POWER_OUT`, `PASSIVE`, `OPEN_COLLECTOR`, `NC`.
     - Keep `overwrite: false` unless explicitly replacing an existing custom part.

2. **Create Project in an Allowed Desktop Root**
   - Call `jlceda_create_project` with `output_path` ending in `.epro2` (EasyEDA Pro native V3) saved inside the LCEDA-Pro allowed project root:
     - `%USERPROFILE%\Documents\LCEDA-Pro\projects\<ProjectName>.epro2` (or `X:\Users\Administrator\Documents\LCEDA-Pro\projects\<ProjectName>.epro2`).
     - Reason: EasyEDA Pro `4.1.128` `/api/client/readFileSync` rejects external paths with `outside-allowed-roots`. Check `desktop_import_ready` and `desktop_path_hint` in the tool response.
   - Never overwrite existing user files: keep `overwrite: false` unless explicitly instructed.

3. **Schematic & PCB Rules**
   - All custom symbol pins (`jlceda_define_part`) and schematic placements (`jlceda_create_project`) snap to the `2.54 mm` (100 mil) schematic grid.
   - `jlceda_create_project` automatically adds `5.08 mm` (200 mil) collision-free outward stub wires with net flags on connected pins to prevent `OVERLAPPIN`, `CHECKFLOATPIN`, and `NETOBJECTONGRID` ERC errors.
   - Use standard power rail names so flags are typed correctly:
     - Ground (`GND` flag): `GND`, `AGND`, `DGND`, `PGND`, `VSS`, `AVSS`, `DVSS`, `EARTH`, `GND_EARTH` (or `*GND` / `GND*` / `*VSS`).
     - Power (`POWER` flag): `VCC*`, `VDD*`, `VBUS*`, `VBAT*`, `VSYS*`, `VIN*`, `VOUT*`, `AVCC*`, `DVCC*`, `AVDD*`, `DVDD*`, `PVDD*`, or voltage rails like `+5V`, `+3V3`, `+3.3V`, `+12V`, `-5V`, `3V3`, `5V`, `1V8`, `3V3_SYS`.
   - Fine-pitch packages (`<= 0.65 mm`, e.g., `TSSOP-16`, `QFN-24`, `LQFP-48`) automatically use fine-pitch autorouting (`grid_mm=0.10`, `trace_width_mm=0.1524`, `clearance_mm=0.1524`, i.e., `6.0 mil`).

4. **Mandatory Verification Gate**
   - Inspect the `jlceda_create_project` response (and run `jlceda_run_erc` / `jlceda_run_drc` when checking existing files).
   - Confirm:
     - `erc_passed == true` and `erc_errors == 0`
     - `drc_passed == true` and `drc_errors == 0`
     - `remaining_airwires == 0`
   - Report any `unassigned_lcsc_parts`, warnings, or unrouted nets clearly before recommending fabrication (`jlceda_export_and_verify_mfg`, `jlceda_quote_bom`, `jlceda_export_step`, `jlceda_export_viewer`, `jlceda_export_sch_viewer`).

5. **Optional Live Desktop Sync & Export (`jlceda_live_desktop`)**
   - Only use `jlceda_live_desktop` when the user wants to inspect or mutate a running EasyEDA Pro desktop canvas.
   - Always call `health`, `ping`, `project_info`, and `current_doc` BEFORE calling `sync_project`, `place_component`, or `export`.
   - Remember `sync_project` defaults to `mode="upsert"` and modifies the live canvas; never use `mode="replace"` without explicit confirmation.
```

### 1.2 Agent Skill 模板（`SKILL.md` 格式）

适用于支持 `SKILL.md` 规范的 Agent 平台（如 Antigravity、Claude Skills、Codex Skills）：

```markdown
---
name: jlceda-pcb-design
description: Design schematics and PCBs end-to-end with jlceda MCP (search/define parts, generate .epro2, verify ERC/DRC/airwires, export manufacturing files, and optionally sync to EasyEDA Pro desktop).
---

# jlceda PCB Design Skill

## Workflow
1. Search built-in, custom, and online LCSC parts with `jlceda_search_parts` (use `include_online=true` for online search).
2. Fetch LCSC parts (`C...`) via `jlceda_fetch_lcsc_part` (`import_to_custom_library=true`) or define missing ICs/connectors with `jlceda_define_part` using an IPC-7351 `footprint_template`.
3. Generate `.epro2` inside `%USERPROFILE%\Documents\LCEDA-Pro\projects\` (or `X:\Users\Administrator\Documents\LCEDA-Pro\projects\`) via `jlceda_create_project` (`overwrite=false`).
4. Verify `erc_errors == 0`, `drc_errors == 0`, and `remaining_airwires == 0`.
5. Export Gerber/BOM/CPL/DFM (`jlceda_export_and_verify_mfg`), STEP (`jlceda_export_step`), interactive 2D HTML5 PCB viewer (`jlceda_export_viewer`), interactive 2D HTML5 schematic viewer with cross-page nets and ERC overlay (`jlceda_export_sch_viewer`), or quote BOM (`jlceda_quote_bom`) as requested.
6. If desktop interaction is requested, verify `jlceda_live_desktop` (`health` -> `ping` -> `project_info` -> `current_doc`) before `sync_project`, `search_library`, `place_component`, `run_drc`, or `export`.
```

### 1.3 内置器件与 25 个 IPC-7351 封装模板速查

- **内置 20 个标准器件**：`R_0402`、`C_0402`、`R_0603`、`C_0603`、`L_0603`、`LED_0603`、`D_SOD123`、`R_0805`、`C_0805`、`NMOS_2N7002`、`NPN_S8050`、`OPAMP_LM358`、`SW_TACT_2P`、`XTAL_3225`、`AMS1117-3.3`、`HDR_1x4`、`USB_C_16P`、`PWR_VCC_3V3`、`PWR_VCC_5V`、`PWR_GND`。
- **25 个 `footprint_template`（`jlceda_define_part`）**：
  - **片式阻容感**：`0402_SMD`、`0603_SMD`、`0805_SMD`、`1206_SMD`
  - **分立 / SOT**：`SOT-23`、`SOT-23-5`、`SOT-23-6`、`SOT-223`
  - **SOIC / TSSOP**：`SOIC-8`、`SOIC-16`、`TSSOP-16`、`TSSOP-20`
  - **QFN（0.50 mm 间距，支持 `exposed_pad: true`）**：`QFN-16`、`QFN-24`、`QFN-32`
  - **LQFP**：`LQFP-32`（0.80 mm）、`LQFP-48`（0.50 mm）、`LQFP-64`（0.50 mm）
  - **直插 DIP 与排针**：`DIP-8`、`DIP-16`、`HDR-1x2`、`HDR-1x4`、`HDR-1x6`、`HDR-1x8`、`HDR-2x5`
  - 非模板封装可改用 `custom_pads`（与 `footprint_template` 二选一）。

---

## 2. Streamable HTTP MCP 启动与安全指南

`jlceda` 内置纯 Python 标准库实现的 Streamable HTTP MCP 服务（无需额外安装第三方 `mcp` / `uvicorn`），默认监听回环地址并强制启用 Bearer Token 鉴权。

### 2.1 启动命令

```powershell
# 1. 自动生成高强度随机 Bearer Token（启动时打印一次，不写入 /health）
jlceda mcp --http --host 127.0.0.1 --port 8766

# 2. 使用固定令牌并持久化自定义器件库（推荐生产/多 Agent 共享）
$env:JLCEDA_MCP_TOKEN = "replace-with-your-long-random-token"
jlceda mcp --http --host 127.0.0.1 --port 8766 --custom-parts-file "$env:USERPROFILE\.jlceda\custom_parts.json"

# 3. 通过 Python 模块或便携版 exe 启动
.\.venv\Scripts\python.exe -m jlceda.mcp_server --http --host 127.0.0.1 --port 8766
.\jlceda.exe mcp --http --host 127.0.0.1 --port 8766
```

### 2.2 核心参数与环境变量

| 参数 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `--http` | — | 关闭 | 启用 Streamable HTTP 模式（不传则为 stdio 模式） |
| `--host` | — | `127.0.0.1` | 监听地址；默认仅允许回环地址（`127.0.0.1`、`localhost`、`::1`） |
| `--port` | — | `8766` | TCP 端口（`0..65535`，`0` 表示自动分配空闲端口） |
| `--path` | — | `/mcp` | MCP HTTP 端点路径（不能与 `/health` 冲突） |
| `--auth-token` | `JLCEDA_MCP_TOKEN` | 自动生成 | `Authorization: Bearer <token>` 鉴权令牌 |
| `--no-auth` | — | 关闭 | 仅允许在回环地址下临时关闭鉴权；与 `--allow-remote` 互斥 |
| `--allow-remote` | — | 关闭 | 允许绑定非回环地址（要求必须启用 Bearer 鉴权） |
| `--custom-parts-file` | `JLCEDA_CUSTOM_PARTS_PATH` | 无 | 原子持久化 `jlceda_define_part` 自定义器件库的 JSON 路径 |
| `--bridge-url` | — | `http://127.0.0.1:8765` | 桌面 RPC 桥接服务地址（供 `jlceda_live_desktop` 使用） |
| `--token` | `JLCEDA_BRIDGE_TOKEN` | 无 | 桌面 RPC 桥接服务访问令牌 |

### 2.3 端点与安全机制

| 端点与方法 | 鉴权 | 用途与行为说明 |
| --- | --- | --- |
| `GET /health` | 无需 | 存活与能力探针（返回 `{"ok": true, "service": "jlceda-mcp-http", "endpoint": "/mcp", "auth_enabled": true, ...}`，**永不泄露令牌**） |
| `POST /mcp` | Bearer | 处理 JSON-RPC 2.0 单条/批量请求及通知；仅接受 `Content-Type: application/json`（否则返回 `415`）；`initialize` 返回 `Mcp-Session-Id`；支持无会话直连或会话跟踪（未知/已销毁会话返回 `404`） |
| `GET /mcp` | Bearer | 建立 SSE 通知流（需 `Accept: text/event-stream`，否则返回 `405`） |
| `DELETE /mcp` | Bearer | 终止指定 `Mcp-Session-Id` 会话（成功返回 `204`，缺头返回 `400`，不存在返回 `404`） |
| `OPTIONS /mcp` | 无需 | CORS 预检（返回 `204`） |

**安全基线**：
1. **回环隔离**：默认拒绝绑定 `0.0.0.0` 或局域网 IP，除非显式传入 `--allow-remote`（此时禁止 `--no-auth`）。
2. **恒定时间校验**：所有 `/mcp` 请求使用 `hmac.compare_digest` 校验 `Authorization: Bearer <token>`，失败返回 `401 Unauthorized`。
3. **DNS 重绑定防护**：在非 `--allow-remote` 模式下，若请求携带非回环 `Origin` 头（例如恶意网页），服务端直接拒绝并返回 `403 Forbidden`。
4. **切勿混用端口**：`8765` 是桌面插件桥接（`jlceda serve`，`/rpc`），`8766` 是 Streamable HTTP MCP 端点（`jlceda mcp --http`，`/mcp`）。

快速自检（PowerShell）：

```powershell
Invoke-RestMethod http://127.0.0.1:8766/health
```

---

## 3. 多客户端接入配置（Streamable HTTP）

以下配方均指向 `http://127.0.0.1:8766/mcp`，并携带 `Authorization: Bearer <your-token>`。请将 `<your-token>` 替换为服务端启动时打印或通过 `JLCEDA_MCP_TOKEN` 指定的真实令牌。

### 3.1 Dify

1. 打开 **Dify → 工具（Tools）→ MCP → 添加 MCP 服务**。
2. 填写连接信息：
   - **传输类型 / Transport**：`Streamable HTTP`
   - **Server URL**：`http://127.0.0.1:8766/mcp`
   - **Header / 鉴权**：`Authorization` = `Bearer <your-token>`
3. 保存后点击刷新，即可看到 `jlceda_search_parts`、`jlceda_fetch_lcsc_part`、`jlceda_define_part`、`jlceda_create_project` 等 21 个工具。

> 若 Dify 运行在 Docker 容器中，请将 Server URL 设为 `http://host.docker.internal:8766/mcp`，并在宿主机以 `--host 0.0.0.0 --allow-remote`（配合强 `JLCEDA_MCP_TOKEN`）启动 `jlceda mcp --http`。

### 3.2 Coze（扣子）

1. 在 Coze **插件 / MCP 管理** 中选择 **新建 MCP 工具（Streamable HTTP）**。
2. 配置参数：
   - **Endpoint URL**：`http://127.0.0.1:8766/mcp`（若使用 Coze 云端版本，需通过内网穿透或反向代理暴露受 TLS 保护的 `https://<domain>/mcp`，切勿省略 `--auth-token`）
   - **认证方式**：`Bearer Token` / 自定义请求头 `Authorization: Bearer <your-token>`
3. 拉取工具列表并绑定到 Bot 或 Workflow 节点。

### 3.3 n8n

1. 在 n8n 工作流中添加 **MCP Client Tool** 节点（连接至 AI Agent 节点）。
2. 配置节点参数：
   - **Transport**：`HTTP Streamable`
   - **Endpoint**：`http://127.0.0.1:8766/mcp`（Docker 部署使用 `http://host.docker.internal:8766/mcp`）
   - **Authentication**：`Header Auth` / `Bearer Auth`
   - **Header Name / Value**：`Authorization` / `Bearer <your-token>`
3. 选择 **Include Tools = All** 或按需勾选设计/检查工具。

### 3.4 OpenAI SDK（Responses API 与 Agents SDK）

**方式 A：OpenAI Agents SDK（本机直接连接 `127.0.0.1:8766/mcp`）**

```python
import asyncio
import os
from agents import Agent, Runner
from agents.mcp import MCPServerStreamableHttp


async def main() -> None:
    token = os.environ["JLCEDA_MCP_TOKEN"]
    async with MCPServerStreamableHttp(
        name="jlceda",
        params={
            "url": "http://127.0.0.1:8766/mcp",
            "headers": {"Authorization": f"Bearer {token}"},
        },
        cache_tools_list=True,
    ) as mcp_server:
        agent = Agent(
            name="PCB Engineer",
            instructions="Use jlceda MCP tools to define parts, create .epro2 boards, and verify ERC/DRC.",
            mcp_servers=[mcp_server],
        )
        result = await Runner.run(agent, "Search LED_0603 and verify the jlceda manifest.")
        print(result.final_output)


asyncio.run(main())
```

**方式 B：OpenAI Responses API（通过可公网访问的 HTTPS 网关/隧道）**

```python
import os
from openai import OpenAI

client = OpenAI()
resp = client.responses.create(
    model="gpt-5",
    tools=[
        {
            "type": "mcp",
            "server_label": "jlceda",
            "server_url": "https://<your-mcp-gateway>/mcp",
            "headers": {"Authorization": f"Bearer {os.environ['JLCEDA_MCP_TOKEN']}"},
            "require_approval": "never",
        }
    ],
    input="Check jlceda_verify_manifest and search R_0603.",
)
print(resp.output_text)
```

### 3.5 Claude SDK / Anthropic API MCP Connector

使用 Anthropic `anthropic` Python SDK 的 MCP Connector（beta 头 `mcp-client-2025-04-04`，需可从服务端访问的 HTTPS URL；本地直接调试请使用 Section 4 的 stdio 或本地 Agent 客户端）：

```python
import os
import anthropic

client = anthropic.Anthropic()
message = client.beta.messages.create(
    model="claude-sonnet-4-5",
    max_tokens=2048,
    betas=["mcp-client-2025-04-04"],
    mcp_servers=[
        {
            "type": "url",
            "url": "https://<your-mcp-gateway>/mcp",
            "name": "jlceda",
            "authorization_token": os.environ["JLCEDA_MCP_TOKEN"],
        }
    ],
    messages=[{"role": "user", "content": "Verify jlceda manifest and list QFN-24 pinout rules."}],
)
print(message.content)
```

### 3.6 LangGraph（`langchain-mcp-adapters`）

```python
import asyncio
import os
from langchain_mcp_adapters.client import MultiServerMCPClient
from langgraph.prebuilt import create_react_agent


async def main() -> None:
    token = os.environ["JLCEDA_MCP_TOKEN"]
    client = MultiServerMCPClient(
        {
            "jlceda": {
                "transport": "streamable_http",
                "url": "http://127.0.0.1:8766/mcp",
                "headers": {"Authorization": f"Bearer {token}"},
            }
        }
    )
    tools = await client.get_tools()
    agent = create_react_agent("openai:gpt-4.1", tools)
    result = await agent.ainvoke(
        {"messages": [{"role": "user", "content": "Use jlceda_verify_manifest and report status."}]}
    )
    print(result["messages"][-1].content)


asyncio.run(main())
```

### 3.7 Cherry Studio（Streamable HTTP）

1. 打开 **Cherry Studio → 设置 → MCP 服务器 → 添加服务器**。
2. 填写：
   - **名称**：`jlceda`
   - **类型**：`Streamable HTTP (streamableHttp)`
   - **URL**：`http://127.0.0.1:8766/mcp`
   - **请求头（Headers）**：
     ```text
     Authorization=Bearer <your-token>
     ```
3. 保存并启用开关，测试加载 21 个工具。

---

## 4. 多客户端接入配置（本地 Stdio）

以下配置均以本地子进程方式启动 `jlceda` stdio MCP。请将可执行文件路径替换为本机实际路径（可通过 `jlceda mcp --print-config` 自动生成）：

- **Python 虚拟环境**：`command` 为 `D:\...\jialichuangEDA\.venv\Scripts\python.exe`，`args` 为 `["-m", "jlceda.mcp_server"]`。
- **Windows x64 便携包**：`command` 为 `D:\Tools\jlceda\jlceda.exe`，`args` 为 `["mcp"]`。
- 如需持久化自定义器件库，可在 `env` 中追加 `"JLCEDA_CUSTOM_PARTS_PATH": "C:\\Users\\<User>\\.jlceda\\custom_parts.json"`；如需开启桌面桥接鉴权，可追加 `"JLCEDA_BRIDGE_TOKEN": "<bridge-token>"`。

### 4.1 Antigravity

编辑 `%USERPROFILE%\.gemini\antigravity\mcp_config.json`（保留已有其他服务，合并 `jlceda` 项）：

```json
{
  "mcpServers": {
    "jlceda": {
      "command": "D:\\📁 01_Workspaces (代码与工程区)\\jialichuangEDA\\.venv\\Scripts\\python.exe",
      "args": ["-m", "jlceda.mcp_server"],
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

### 4.2 Codex

编辑 `%USERPROFILE%\.codex\config.toml`（保留已有配置，在末尾追加）：

```toml
[mcp_servers.jlceda]
command = "D:\\📁 01_Workspaces (代码与工程区)\\jialichuangEDA\\.venv\\Scripts\\python.exe"
args = ["-m", "jlceda.mcp_server"]

[mcp_servers.jlceda.env]
PYTHONUTF8 = "1"
```

### 4.3 Claude Desktop

打开 **Settings → Developer → Edit Config**（Windows 路径通常为 `%APPDATA%\Claude\claude_desktop_config.json`），合并 `mcpServers` 后完全退出并重启 Claude Desktop：

```json
{
  "mcpServers": {
    "jlceda": {
      "command": "D:\\📁 01_Workspaces (代码与工程区)\\jialichuangEDA\\.venv\\Scripts\\python.exe",
      "args": ["-m", "jlceda.mcp_server"],
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

### 4.4 Cursor

编辑 `~/.cursor/mcp.json`（全局）或项目内 `.cursor/mcp.json`（请勿将个人绝对路径提交到仓库）：

```json
{
  "mcpServers": {
    "jlceda": {
      "command": "D:\\📁 01_Workspaces (代码与工程区)\\jialichuangEDA\\.venv\\Scripts\\python.exe",
      "args": ["-m", "jlceda.mcp_server"],
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

### 4.5 Cherry Studio（Stdio）

在 **设置 → MCP 服务器 → 添加服务器** 中逐栏填写（路径与参数不要加多余 JSON 引号）：

- **名称**：`jlceda`
- **类型**：`STDIO`
- **命令（Command）**：`D:\📁 01_Workspaces (代码与工程区)\jialichuangEDA\.venv\Scripts\python.exe`（便携版填 `D:\Tools\jlceda\jlceda.exe`）
- **参数（Args）**：每行一项：
  - Python 版：`-m`、下一行 `jlceda.mcp_server`
  - 便携版：`mcp`
- **环境变量（Env）**：`PYTHONUTF8=1`

### 4.6 VS Code

编辑工作区 `.vscode/mcp.json` 或用户级 `mcp.json`（注意 VS Code 顶层键为 `"servers"` 且必须声明 `"type": "stdio"`）：

```json
{
  "servers": {
    "jlceda": {
      "type": "stdio",
      "command": "D:\\📁 01_Workspaces (代码与工程区)\\jialichuangEDA\\.venv\\Scripts\\python.exe",
      "args": ["-m", "jlceda.mcp_server"],
      "env": {
        "PYTHONUTF8": "1"
      }
    }
  }
}
```

---

## 5. 最小端到端验收对话示例

连接任意客户端后，可直接发送以下指令验证完整链路（自定义 IC 定义 + 建板 + 零错误校验 + 桌面路径就绪）：

> 1. 调用 `jlceda_verify_manifest` 确认接口状态为 217/217 且 `stubs` 为空。
> 2. 用 `jlceda_define_part` 定义一个 `CH340C`（`SOIC-16` 封装，前缀 `U`，包含 TXD/RXD/VCC/GND 等引脚）。
> 3. 用 `jlceda_create_project` 创建 50 × 40 mm 双层板，保存到 `%USERPROFILE%\Documents\LCEDA-Pro\projects\CH340_Test.epro2`，加入 `CH340C`、`USB_C_16P`、`C_0603`（100nF）与 `LED_0603`，连接 `+5V`、`+3V3` 和 `GND`，自动布局布线并检查 `erc_errors == 0`、`drc_errors == 0`、`remaining_airwires == 0` 以及 `desktop_import_ready == true`。

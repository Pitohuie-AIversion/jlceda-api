# 云端部署与多租户安全指南（Streamable HTTP MCP）

[返回首页](../README.md) · [AI / MCP 接入指南](MCP_AI_GUIDE.md) · [AI Agent 接入与提示词指南](AGENT_ONBOARDING.md)

`jlceda mcp --http` 内置面向公网/团队共享部署的纯 Python 安全层（零额外第三方依赖）：

- **多用户哈希 API Key 鉴权（`--auth-config`）**：仅保存 `token_sha256` 或 `pbkdf2_sha256$...` 摘要（拒绝配置文件中的明文 `token`/`secret`），恒定时间校验（`hmac.compare_digest`），支持过期时间（`expires_at`）、即时吊销（`revoked`）与独立密钥 ID（`key_id`）。
- **RBAC 工具权限隔离（`scopes`）**：支持 `read`、`design`、`mfg`、`live`、`admin`（`*`）。`tools/list` 仅暴露用户有权发现的工具；越权 `tools/call` 或 `resources/read` 返回 HTTP `403`（JSON-RPC `-32003`）。
- **租户工作区路径沙箱（`workspace_root`）**：相对路径自动解析到该用户根目录；`..` 穿越、波浪号展开、绝对路径越界以及指向外部的符号链接全部拒绝（`403` / `SANDBOX_VIOLATION`）。每个沙箱用户拥有独立的自定义器件库文件（`<workspace_root>/.jlceda/custom_parts.json`）。
- **会话归属校验**：`Mcp-Session-Id` 绑定创建它的 `user_id`；其他用户尝试复用或 `DELETE` 该会话返回 HTTP `403`。
- **Origin / Host 防护**：支持 `--allowed-origin`（精确白名单，绝不在远程模式下盲目回显任意浏览器 `Origin`）与 `--allowed-host`（防御 DNS Rebinding）。
- **滑动窗口限流（`--rate-limit-rpm`）**：支持全局默认 RPM 与按用户覆盖，超限返回 HTTP `429` 与 `Retry-After` 响应头。
- **结构化 JSONL 审计日志（`--audit-log`）**：记录时间、用户/密钥 ID、来源 IP、方法、工具名、参数键名（**绝不记录原始令牌或工具参数值**）、状态码与耗时。
- **可选原生 TLS 1.2+（`--tls-cert` / `--tls-key`）**：或由 Caddy / Nginx 在边缘终结 HTTPS 并禁用 SSE 缓冲。

---

## 1. 初始化多用户鉴权配置

运行以下命令生成首个管理员配置（原始令牌**仅打印一次**，文件仅写入 SHA-256 哈希）：

```bash
jlceda mcp --init-users ./deploy/users.json
```

文件由宿主机当前用户创建且权限为 `600`。若通过 Docker Compose 部署，容器以 UID `10001` 运行，必须先移交文件属主（保持 `600`），否则容器无法读取、永远不会 healthy，依赖它的 Caddy 也不会启动：

```bash
sudo chown 10001:10001 deploy/users.json
```

如需为新成员追加密钥，在 Python 中调用 `jlceda.mcp_auth.generate_user_entry` 生成条目并粘贴到 `users.json` 的 `users` 数组：

```python
import json
from jlceda.mcp_auth import generate_user_entry

raw_token, entry = generate_user_entry(
    "alice",
    scopes=["read", "design", "mfg"],
    workspace_root="/data/workspaces/alice",
    expires_at="2027-12-31T23:59:59Z",
    rate_limit_rpm=60,
    description="PCB design agent for Alice",
)
print("Send this token ONCE over a secure channel:", raw_token)
print(json.dumps(entry, indent=2))
```

参考示例文件：[deploy/users.example.json](../deploy/users.example.json)。

### 权限范围（`scopes`）对照表

| Scope | 允许的能力 |
| --- | --- |
| `read` | `jlceda_catalog`、`jlceda_verify_manifest`、`jlceda_search_parts`、`jlceda_inspect_project`、`jlceda_run_erc`、`jlceda_run_drc`、`resources/*`；以及无写盘/无导入参数的 `jlceda_fetch_lcsc_part`、`jlceda_fetch_lcsc_footprint`、`jlceda_export_spice`、`jlceda_length_tuning`、`jlceda_quote_bom`、仅核验模式的 `jlceda_export_and_verify_mfg(verify_only=true)` |
| `design` | `jlceda_define_part`、`jlceda_convert_project`、`jlceda_create_project`、`jlceda_autoroute`、`jlceda_panelize`；以及带写盘/导入参数的器件拉取、SPICE 导出与等长调线 |
| `mfg` | `jlceda_export_and_verify_mfg`（导出/报告）、`jlceda_export_step`、`jlceda_export_viewer`、`jlceda_export_sch_viewer`、带 `output_csv` 的 `jlceda_quote_bom` |
| `live` | `jlceda_live_desktop`（操作本地/指定 EasyEDA Pro 桌面桥接） |
| `admin` / `*` | 全部工具与资源权限 |

> 建议公网共享实例**不要**向普通云端用户授予 `live` 权限，避免共享桌面桥接实例。

---

## 2. Docker Compose + Caddy 自动 HTTPS 部署

1. 准备 `deploy/users.json`（参见第 1 步），确认权限为 `600` 且勿提交至 Git，并执行 `sudo chown 10001:10001 deploy/users.json` 将其移交给容器用户（UID `10001`）。
2. 设置域名与白名单环境变量后启动：

```bash
export MCP_DOMAIN=mcp.example.com
export JLCEDA_MCP_ALLOWED_HOSTS=mcp.example.com,localhost,127.0.0.1,jlceda-mcp
export JLCEDA_MCP_ALLOWED_ORIGINS=https://mcp.example.com
docker compose -f deploy/docker-compose.yml up -d --build
```

部署拓扑说明（见 [Dockerfile](../Dockerfile)、[docker-compose.yml](../deploy/docker-compose.yml)、[Caddyfile](../deploy/Caddyfile)）：
- 容器以非 root 用户 `jlceda`（UID `10001`）运行，根文件系统只读（`read_only: true`），`cap_drop: [ALL]`，`no-new-privileges:true`。
- 仅 `caddy` 暴露 `80/443`，`jlceda-mcp:8766` 仅在 Docker 内网 `mcp_internal`（`internal: true`，无外网出口）可达；`caddy` 另接 `edge` 网络以发布端口并申请证书。
- `jlceda-mcp` 带 `healthcheck`（`/health`），`caddy` 通过 `depends_on: condition: service_healthy` 等待其就绪；另有 `init: true`、`pids_limit`、内存/CPU 限额与日志轮转。
- `Caddyfile` 已配置 `flush_interval -1` 以确保 SSE 事件流实时推送。
- 如使用自有 Nginx，可参考 [deploy/nginx.conf.example](../deploy/nginx.conf.example)（务必保留 `proxy_buffering off;`）。

---

## 3. 原生 TLS 直接启动（无反向代理）

```bash
jlceda mcp --http \
  --host 0.0.0.0 \
  --port 8443 \
  --allow-remote \
  --auth-config ./deploy/users.json \
  --allowed-host mcp.example.com \
  --allowed-origin https://app.example.com \
  --rate-limit-rpm 60 \
  --audit-log ./logs/audit.jsonl \
  --tls-cert ./certs/fullchain.pem \
  --tls-key ./certs/privkey.pem
```

启动后 `--print-config` 会自动生成 `https://...` 的客户端端点配置（依然只输出 `${JLCEDA_MCP_TOKEN}` 占位符）。

---

## 4. 生产运维与安全检查清单

- **密钥轮换与吊销**：新增同 `user_id` 的新 `key_id` 条目 → 分发新令牌 → 将旧条目的 `"revoked": true` 或删除旧条目并重启服务（编程调用支持 `auth_store.reload()`）。
- **代理头信任**：仅在明确位于 Caddy / Nginx 等可信反向代理之后时开启 `--trust-proxy-headers`；公网直连时**务必关闭**以防止伪造 `X-Forwarded-For` 绕过 IP 限流或污染审计日志。
- **离线运行 / 在线 LCSC**：Compose 默认 `JLCEDA_LCSC_OFFLINE=1`，且 `mcp_internal` 为内网无出口，避免在线 LCSC 请求超时。如需在线查询 LCSC，请设置 `JLCEDA_LCSC_OFFLINE=0`，并在 `deploy/docker-compose.yml` 中为 `jlceda-mcp` 服务额外加入 `edge` 网络。
- **安全基线核对**：
  - [ ] 使用 `--auth-config`（哈希存储）而非明文共享令牌
  - [ ] 为每个租户配置独立 `workspace_root` 且不授予多余 `live` / `admin` 权限
  - [ ] 配置 `--allowed-host` 与 `--allowed-origin`
  - [ ] 启用 HTTPS（Caddy/Nginx 或 `--tls-cert`/`--tls-key`）
  - [ ] 开启 `--rate-limit-rpm` 与 `--audit-log`

---

## 5. 持续集成（GitHub Actions）

工作流 `.github/workflows/ci.yml`（`push` 到 `main`、`pull_request`、手动触发；权限仅 `contents: read`，同一 PR 的旧运行会被取消）包含三个任务：

- **`python-tests`**：Ubuntu（Python 3.11 / 3.12 / 3.13）+ Windows（3.12）；安装可编辑包后依次执行 `jlceda verify-manifest --strict`、`docs/INTERFACE_CATALOG.md` 与 `render_interface_catalog_markdown()` 逐字节比对（LF 归一化）、`pytest -q`；Linux 上额外保证 `openssl` 存在，并断言原生 TLS 与符号链接沙箱测试**真正执行而非跳过**。
- **`extension-tests`**（Node 22）：`npm ci`、`npm run typecheck`、`npm run build`、`npm test`，再运行 `scripts/pack_eext.py` 并用 `python3 -m zipfile -t` 校验 `.eext`。
- **`packaging-and-docker`**：构建 sdist/wheel 并校验其包含 `Dockerfile`、`.dockerignore`、`deploy/*`、本文档；校验 Compose 与 Caddyfile；构建镜像后检查 UID `10001`、容器内 `verify-manifest --strict`、多用户 `/health`（`auth_mode: multi_user`）、未认证 `/mcp` 返回 `401`、管理员令牌 `ping` 返回 `200`、`HEALTHCHECK` 变为 healthy 以及 `SIGTERM` 优雅退出，并用宿主机生成的 `users.json`（`chown 10001:10001`）端到端拉起 Compose。

本地可运行 `python -m pytest tests/test_ci_and_docker.py` 静态校验 Dockerfile、Compose、Caddy、Nginx 与示例用户文件。

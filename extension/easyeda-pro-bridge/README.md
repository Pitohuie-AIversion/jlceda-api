# EasyEDA Pro Python RPC Bridge Extension (v0.1.3)

将嘉立创EDA专业版客户端（已在 `>=2.2.0` 及本机 `4.1.128` 适配）与本地 `jlceda` Python `SYS_RpcServer`（默认 `http://127.0.0.1:8765`）双向连接：
- **EasyEDA Pro → Python**：调用 `POST /rpc` 执行 `jlceda` JSON-RPC 2.0 方法
- **Python → EasyEDA Pro 画布**：通过 `GET /canvas/poll` + `POST /canvas/result` 反向驱动桌面版 `eda.*` 接口
- **官方类型与连接治理**：接入 `@jlceda/pro-api-types`，支持指数退避自动重连（`1s -> 2s -> 4s -> 8s -> 16s -> 30s`）、持久化 Bearer Token / URL 配置 UI、以及持久化连接状态提示

## 1. 启动本地 Python RPC 服务

推荐使用 CLI 服务化命令启动：

```powershell
jlceda serve --port 8765
# 若需要开启 Bearer Token 鉴权：
jlceda serve --port 8765 --token your-secret-token
```

## 2. 编译、测试并打包 `.eext`

```powershell
cd extension/easyeda-pro-bridge
npm.cmd install
npm.cmd run typecheck
npm.cmd run build
npm.cmd test
python scripts/pack_eext.py
```

产物：`extension/easyeda-pro-bridge/jlceda-python-bridge-0.1.3.eext`

## 3. 导入嘉立创EDA专业版并开启权限

1. 打开嘉立创EDA专业版 → 「设置 / 高级 → 扩展 → 扩展管理器 → 导入扩展」
2. 选择 `jlceda-python-bridge-0.1.3.eext`
3. 在扩展详情中勾选 **允许外部交互**（`eda.sys_ClientUrl.request` 必需）
4. 在顶部 `jlceda Bridge` 菜单（主页 / 原理图 / PCB 均已挂载）可使用以下动作：
   - **Check Local RPC Server**：检测 `/health` 与 `/rpc` (`sys.get_version`) 连通性与鉴权状态
   - **Bridge Connection Status**：查看当前连接状态、服务地址、掩码令牌、重连次数与错误详情
   - **Reconnect Bridge Now**：重置退避计时并立即重连
   - **Configure Bridge Token**：配置或清除 Bearer Token（通过 `eda.sys_Storage` 持久化）
   - **Configure Bridge URL**：配置本地 RPC 服务地址
   - **Start Reverse Canvas Sync**：开启反向画布同步轮询（支持断连自动重连与状态 Toast 更新）
   - **Stop Reverse Canvas Sync**：停止反向画布同步并取消退避重连定时器
   - **Verify Manifest via Python**：远端调用 `eda.verify_manifest`
   - **Inspect Active Project & Document**：查看当前工程、文档类型、选中图元数及 Python 版本
   - **Search jlceda Component Library**：检索本地 `jlceda` 器件库（支持名称 / MPN / LCSC 编号）
   - **Run Active Canvas DRC / ERC**：在当前激活的原理图或 PCB 画布上执行规则检查
   - **Show Python Interface Catalog**：按域统计并展示 Python 接口目录摘要

## 4. Python 反向驱动画布示例

```python
import json, urllib.request

def send_canvas(action, params=None, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(
        "http://127.0.0.1:8765/canvas/enqueue",
        data=json.dumps({"action": action, "params": params or {}}).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))

print(send_canvas("toast", {"message": "Hello from Python!"}))
print(send_canvas("get_project_info"))
```

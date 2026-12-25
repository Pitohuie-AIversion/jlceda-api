import { pollOnceReverseCommand as pollOnceCanvas, serializeResult } from "./canvas";
import { BridgeConfigStore, DEFAULT_BRIDGE_URL } from "./config";
import { BridgeController, computeBackoffMs } from "./controller";
import { BRIDGE_STATUS_TOAST_ID, BridgeNotifier } from "./notifier";
import {
  HttpStatusError,
  buildHeaders,
  callPythonRpc as rpcCall,
  checkBridgeHealth,
} from "./transport";
import {
  BridgeRuntimeDeps,
  CatalogEntryRecord,
  ConnectionStatusSnapshot,
  HealthPayload,
  LibDeviceRecord,
  ManifestCheckResult,
  ReconnectOptions,
  formatError,
  getDefaultEda,
} from "./types";

export {
  BRIDGE_STATUS_TOAST_ID,
  BridgeConfigStore,
  BridgeController,
  BridgeNotifier,
  DEFAULT_BRIDGE_URL,
  HttpStatusError,
  buildHeaders,
  checkBridgeHealth,
  computeBackoffMs,
  serializeResult,
};

export type {
  BridgeConfig,
  BridgeRuntimeDeps,
  CanvasCommand,
  CatalogEntryRecord,
  ConnectionState,
  ConnectionStatusSnapshot,
  HealthPayload,
  JsonRpcResponse,
  LibDeviceRecord,
  ManifestCheckResult,
  NotifyLevel,
  ReconnectOptions,
  StorageFallback,
} from "./types";

function describeDocumentType(docType: number | undefined): string {
  switch (docType) {
    case 1:
      return "原理图页 (SCH)";
    case 3:
      return "PCB 画布 (PCB)";
    case 2:
      return "元件符号 (Symbol)";
    case 0:
      return "空白页";
    case -1:
      return "开始页";
    default:
      return docType !== undefined ? `类型 ${docType}` : "未知";
  }
}

function collectDrcItems(
  nodes: unknown[],
  samples: string[],
): number {
  let count = 0;
  for (const node of nodes) {
    if (node === null || node === undefined) {
      continue;
    }
    if (Array.isArray(node)) {
      count += collectDrcItems(node, samples);
      continue;
    }
    if (typeof node === "object") {
      const record = node as Record<string, unknown>;
      const nested =
        (Array.isArray(record.children) && record.children) ||
        (Array.isArray(record.errors) && record.errors) ||
        (Array.isArray(record.items) && record.items) ||
        (Array.isArray(record.list) && record.list) ||
        null;
      if (nested && typeof record.rule !== "string") {
        count += collectDrcItems(nested, samples);
        continue;
      }
      count += 1;
      if (samples.length < 5) {
        const label =
          (typeof record.rule === "string" && record.rule) ||
          (typeof record.message === "string" && record.message) ||
          (typeof record.name === "string" && record.name) ||
          (typeof record.type === "string" && record.type) ||
          JSON.stringify(record);
        samples.push(label);
      }
      continue;
    }
    count += 1;
    if (samples.length < 5) {
      samples.push(String(node));
    }
  }
  return count;
}

function summarizeDrcResult(raw: unknown): {
  passed: boolean;
  violationCount: number;
  samples: string[];
} {
  if (typeof raw === "boolean") {
    return { passed: raw, violationCount: raw ? 0 : 1, samples: [] };
  }
  if (Array.isArray(raw)) {
    const samples: string[] = [];
    const violationCount = collectDrcItems(raw, samples);
    return {
      passed: violationCount === 0,
      violationCount,
      samples,
    };
  }
  return {
    passed: Boolean(raw),
    violationCount: raw ? 0 : 1,
    samples: [],
  };
}

async function invokeDrcCheck(drcApi: {
  check(
    strict: boolean,
    userInterface: boolean,
    includeVerboseError: true,
  ): Promise<unknown>;
  check(
    strict: boolean,
    userInterface: boolean,
    includeVerboseError: false,
  ): Promise<unknown>;
}): Promise<unknown> {
  try {
    return await drcApi.check(true, true, true);
  } catch {
    const legacyCheck = drcApi.check as unknown as (
      strict: boolean,
      userInterface: boolean,
    ) => Promise<unknown>;
    return legacyCheck.call(drcApi, true, true);
  }
}

export interface BridgeRuntime {
  configStore: BridgeConfigStore;
  notifier: BridgeNotifier;
  controller: BridgeController;
  activate: () => Promise<void>;
  pingBridge: (baseUrl?: string, token?: string) => Promise<HealthPayload>;
  showBridgeStatus: () => ConnectionStatusSnapshot;
  reconnectBridge: () => Promise<HealthPayload | null>;
  configureToken: () => void;
  configureBridgeUrl: () => void;
  startReverseSync: (baseUrl?: string, token?: string) => void;
  stopReverseSync: () => void;
  runRemoteManifestCheck: (
    baseUrl?: string,
    token?: string,
  ) => Promise<ManifestCheckResult>;
  inspectActiveContext: () => Promise<Record<string, unknown>>;
  searchComponentLibrary: () => void;
  runLiveRuleCheck: () => Promise<Record<string, unknown> | null>;
  showPythonCatalogSummary: () => Promise<Record<string, unknown>>;
  callPythonRpc: <T = unknown>(
    method: string,
    params?: Record<string, unknown> | unknown[],
    options?: { baseUrl?: string; token?: string },
  ) => Promise<T>;
  pollOnceReverseCommand: (
    baseUrl?: string,
    token?: string,
    waitSeconds?: number,
  ) => Promise<boolean>;
}

export function createBridgeRuntime(
  deps: BridgeRuntimeDeps = {},
  reconnectOptions: ReconnectOptions = {},
): BridgeRuntime {
  const configStore = new BridgeConfigStore(deps);
  const notifier = new BridgeNotifier(deps);
  const controller = new BridgeController(
    configStore,
    notifier,
    deps,
    reconnectOptions,
  );
  const getEda = deps.getEda ?? getDefaultEda;

  const callPythonRpcScoped = <T = unknown>(
    method: string,
    params: Record<string, unknown> | unknown[] = {},
    options: { baseUrl?: string; token?: string } = {},
  ): Promise<T> => {
    const resolved = controller.resolveEffectiveConfig(options.baseUrl, options.token);
    return rpcCall<T>(method, params, {
      baseUrl: resolved.baseUrl,
      token: resolved.token,
      deps,
    });
  };

  const pollOnceScoped = (
    baseUrl?: string,
    token?: string,
    waitSeconds = 1.0,
  ): Promise<boolean> => {
    const resolved = controller.resolveEffectiveConfig(baseUrl, token);
    return pollOnceCanvas(
      resolved.baseUrl,
      resolved.token,
      waitSeconds,
      deps,
      notifier,
    );
  };

  const activate = (): Promise<void> => controller.activate();

  const pingBridge = (baseUrl?: string, token?: string): Promise<HealthPayload> =>
    controller.ping(baseUrl, token);

  const showBridgeStatus = (): ConnectionStatusSnapshot => {
    const snap = controller.getSnapshot();
    const lines = [
      `连接状态: ${snap.state}`,
      `服务地址: ${snap.baseUrl}`,
      `鉴权令牌: ${snap.hasToken ? `已配置 (${snap.maskedToken})` : "未配置"}`,
      `反向画布同步: ${snap.reverseSyncRunning ? "运行中" : "已停止"}`,
      `重连次数: ${snap.retryAttempt}${
        snap.nextRetryDelayMs !== null ? ` (下次等待 ${snap.nextRetryDelayMs}ms)` : ""
      }`,
      `最近连接: ${
        snap.lastConnectedAt !== null
          ? new Date(snap.lastConnectedAt).toISOString()
          : "暂无"
      }`,
      `已注册 RPC 方法数: ${snap.lastHealth?.methods?.length ?? "未知"}`,
      `最近错误: ${snap.lastError ?? "无"}`,
    ];
    notifier.showInfoModal(lines.join("\n"), "jlceda Bridge 连接状态");
    return snap;
  };

  const reconnectBridge = (): Promise<HealthPayload | null> =>
    controller.reconnectNow();

  const configureToken = (): void => {
    configStore.configureToken(notifier, (next) =>
      controller.handleConfigUpdated(next),
    );
  };

  const configureBridgeUrl = (): void => {
    configStore.configureBridgeUrl(notifier, (next) =>
      controller.handleConfigUpdated(next),
    );
  };

  const startReverseSync = (baseUrl?: string, token?: string): void => {
    controller.startReverseSync(baseUrl, token);
  };

  const stopReverseSync = (): void => {
    controller.stopReverseSync();
  };

  const runRemoteManifestCheck = async (
    baseUrl?: string,
    token?: string,
  ): Promise<ManifestCheckResult> => {
    const effective = controller.resolveEffectiveConfig(baseUrl, token);
    notifier.notify("正在通过 Python 核验接口清单...", "info");
    try {
      const result = await rpcCall<ManifestCheckResult>(
        "eda.verify_manifest",
        { strict: true },
        { baseUrl: effective.baseUrl, token: effective.token, deps },
      );
      const verified = String(result.verified_entries ?? "?");
      const total = String(result.total_entries ?? "?");
      const ok = Boolean(result.ok);
      notifier.notify(
        `jlceda manifest: ${ok ? "PASSED" : "FAILED"} (${verified}/${total})`,
        ok ? "success" : "error",
        true,
      );
      return result;
    } catch (err) {
      notifier.notify(`远端核验失败: ${formatError(err)}`, "error", true);
      throw err;
    }
  };

  const inspectActiveContext = async (): Promise<Record<string, unknown>> => {
    const api = getEda();
    let projectInfo: IDMT_ProjectItem | undefined;
    let projectError: string | null = null;
    try {
      projectInfo = await api?.dmt_Project?.getCurrentProjectInfo?.();
    } catch (err) {
      projectError = formatError(err);
    }

    let docInfo: IDMT_EditorDocumentItem | undefined;
    let docError: string | null = null;
    try {
      docInfo = await api?.dmt_SelectControl?.getCurrentDocumentInfo?.();
    } catch (err) {
      docError = formatError(err);
    }

    let selectionCount: number | null = null;
    let selectionNote = "N/A";
    try {
      if (docInfo?.documentType === 1) {
        const selected = await api?.sch_SelectControl?.getAllSelectedPrimitives?.();
        selectionCount = Array.isArray(selected) ? selected.length : 0;
        selectionNote = `${selectionCount} (SCH)`;
      } else if (docInfo?.documentType === 3) {
        const selected = await api?.pcb_SelectControl?.getAllSelectedPrimitives?.();
        selectionCount = Array.isArray(selected) ? selected.length : 0;
        selectionNote = `${selectionCount} (PCB)`;
      } else {
        selectionNote = "N/A (非原理图/PCB画布)";
      }
    } catch (err) {
      selectionNote = `读取失败: ${formatError(err)}`;
    }

    let pythonVersion: Record<string, unknown> | null = null;
    let pythonNote = "未连接 / 不可达";
    try {
      const cfg = configStore.load();
      pythonVersion = await rpcCall<Record<string, unknown>>(
        "sys.get_version",
        {},
        { baseUrl: cfg.baseUrl, token: cfg.token, deps },
      );
      pythonNote = JSON.stringify(pythonVersion);
    } catch (err) {
      pythonNote = `未连接 (${formatError(err)})`;
    }

    const projectLabel = projectInfo
      ? `${projectInfo.friendlyName || projectInfo.name} (uuid=${projectInfo.uuid}, docs=${
          Array.isArray(projectInfo.data) ? projectInfo.data.length : 0
        })`
      : projectError
        ? `读取失败 (${projectError})`
        : "未打开工程";

    const docLabel = docInfo
      ? `${describeDocumentType(docInfo.documentType)} | uuid=${docInfo.uuid} | tabId=${
          docInfo.tabId
        }${docInfo.parentProjectUuid ? ` | project=${docInfo.parentProjectUuid}` : ""}`
      : docError
        ? `读取失败 (${docError})`
        : "无激活文档";

    const summary = [
      `工程: ${projectLabel}`,
      `当前文档: ${docLabel}`,
      `选中图元数: ${selectionNote}`,
      `Python 服务版本: ${pythonNote}`,
    ].join("\n");

    notifier.showInfoModal(summary, "当前工程与画布上下文");
    return {
      project: projectInfo ?? null,
      document: docInfo ?? null,
      selectionCount,
      pythonVersion,
    };
  };

  const searchComponentLibrary = (): void => {
    const api = getEda();
    if (typeof api?.sys_Dialog?.showInputDialog !== "function") {
      notifier.notify(
        "当前客户端不支持输入弹窗 (eda.sys_Dialog.showInputDialog 不可用)",
        "error",
        true,
      );
      return;
    }

    api.sys_Dialog.showInputDialog(
      "请输入要检索的器件名称、型号 (MPN) 或立创编号 (LCSC Part)。",
      "例如: LM358、C25804、0603",
      "搜索 jlceda 器件库",
      "text",
      "",
      { placeholder: "输入搜索关键词..." },
      (value: unknown) => {
        void (async () => {
          try {
            if (value === undefined || value === null) {
              notifier.notify("已取消器件搜索", "info");
              return;
            }
            const keyword = String(value).trim();
            if (!keyword) {
              notifier.notify("请输入非空器件搜索关键词", "warn");
              return;
            }
            const cfg = configStore.load();
            const devices = await rpcCall<LibDeviceRecord[]>(
              "lib.search",
              { query: keyword, limit: 15 },
              { baseUrl: cfg.baseUrl, token: cfg.token, deps },
            );
            if (!Array.isArray(devices) || devices.length === 0) {
              notifier.showInfoModal(
                `未找到匹配器件: "${keyword}"`,
                "jlceda 器件库搜索",
              );
              return;
            }
            const lines = devices.map((dev, index) => {
              const name = dev.name ?? "Unnamed";
              const cls = dev.classification ?? "OTHER";
              const part = dev.lcsc_part ?? dev.mpn ?? "-";
              const fp = dev.footprint_uuid ?? "无封装";
              const pinCount = Object.keys(dev.pin_map ?? {}).length;
              return `${index + 1}. ${name} [${cls}] | 料号/MPN: ${part} | 封装: ${fp} | ${pinCount} pins`;
            });
            notifier.showInfoModal(
              lines.join("\n"),
              `jlceda 器件库搜索 (${devices.length} 条)`,
            );
          } catch (err) {
            notifier.notify(`器件库搜索失败: ${formatError(err)}`, "error", true);
          }
        })();
      },
    );
  };

  const runLiveRuleCheck = async (): Promise<Record<string, unknown> | null> => {
    const api = getEda();
    let docInfo: IDMT_EditorDocumentItem | undefined;
    try {
      docInfo = await api?.dmt_SelectControl?.getCurrentDocumentInfo?.();
    } catch (err) {
      notifier.notify(`获取当前文档信息失败: ${formatError(err)}`, "error", true);
      return null;
    }

    if (docInfo?.documentType === 1) {
      if (typeof api?.sch_Drc?.check !== "function") {
        notifier.notify("eda.sch_Drc.check 在当前客户端不可用", "error", true);
        return null;
      }
      try {
        const raw = await invokeDrcCheck(api.sch_Drc);
        const summary = summarizeDrcResult(raw);
        const lines = [
          `检查类型: 原理图 ERC/DRC`,
          `检查结论: ${summary.passed ? "通过 (PASSED)" : "未通过 (FAILED)"}`,
          `违规数量: ${summary.violationCount}`,
        ];
        if (summary.samples.length > 0) {
          lines.push(`示例规则:\n- ${summary.samples.join("\n- ")}`);
        }
        notifier.notify(
          `原理图检查${summary.passed ? "通过" : `发现 ${summary.violationCount} 项问题`}`,
          summary.passed ? "success" : "warn",
        );
        notifier.showInfoModal(lines.join("\n"), "原理图 DRC/ERC 结果");
        return { domain: "sch", ...summary };
      } catch (err) {
        notifier.notify(`原理图 DRC/ERC 执行失败: ${formatError(err)}`, "error", true);
        throw err;
      }
    }

    if (docInfo?.documentType === 3) {
      if (typeof api?.pcb_Drc?.check !== "function") {
        notifier.notify("eda.pcb_Drc.check 在当前客户端不可用", "error", true);
        return null;
      }
      try {
        const raw = await invokeDrcCheck(api.pcb_Drc);
        const summary = summarizeDrcResult(raw);
        const lines = [
          `检查类型: PCB DRC`,
          `检查结论: ${summary.passed ? "通过 (PASSED)" : "未通过 (FAILED)"}`,
          `违规数量: ${summary.violationCount}`,
        ];
        if (summary.samples.length > 0) {
          lines.push(`示例规则:\n- ${summary.samples.join("\n- ")}`);
        }
        notifier.notify(
          `PCB DRC ${summary.passed ? "通过" : `发现 ${summary.violationCount} 项问题`}`,
          summary.passed ? "success" : "warn",
        );
        notifier.showInfoModal(lines.join("\n"), "PCB DRC 结果");
        return { domain: "pcb", ...summary };
      } catch (err) {
        notifier.notify(`PCB DRC 执行失败: ${formatError(err)}`, "error", true);
        throw err;
      }
    }

    notifier.notify("请先打开原理图或 PCB 画布后再执行 DRC / ERC 检查", "warn", true);
    return null;
  };

  const showPythonCatalogSummary = async (): Promise<Record<string, unknown>> => {
    const cfg = configStore.load();
    try {
      const entries = await rpcCall<CatalogEntryRecord[]>(
        "eda.catalog",
        {},
        { baseUrl: cfg.baseUrl, token: cfg.token, deps },
      );
      const list = Array.isArray(entries) ? entries : [];
      const domainCounts: Record<string, number> = {};
      for (const entry of list) {
        const domain =
          typeof entry.domain === "string" && entry.domain.length > 0
            ? entry.domain
            : typeof entry.name === "string" && entry.name.includes("_")
              ? entry.name.split("_")[0]
              : "other";
        domainCounts[domain] = (domainCounts[domain] ?? 0) + 1;
      }
      const lines = Object.entries(domainCounts)
        .sort(([a], [b]) => a.localeCompare(b))
        .map(([domain, count]) => `- ${domain}: ${count} 个接口`);
      lines.push(`总计: ${list.length} 个接口`);
      notifier.showInfoModal(lines.join("\n"), "jlceda Python 接口目录摘要");
      return { total: list.length, domains: domainCounts };
    } catch (err) {
      notifier.notify(`获取 Python 接口目录失败: ${formatError(err)}`, "error", true);
      throw err;
    }
  };

  return {
    configStore,
    notifier,
    controller,
    activate,
    pingBridge,
    showBridgeStatus,
    reconnectBridge,
    configureToken,
    configureBridgeUrl,
    startReverseSync,
    stopReverseSync,
    runRemoteManifestCheck,
    inspectActiveContext,
    searchComponentLibrary,
    runLiveRuleCheck,
    showPythonCatalogSummary,
    callPythonRpc: callPythonRpcScoped,
    pollOnceReverseCommand: pollOnceScoped,
  };
}

const GLOBAL_RUNTIME_KEY = "__jlcedaBridgeRuntime_v015__";
const globalHolder = globalThis as Record<string, unknown>;
const existingRuntime = globalHolder[GLOBAL_RUNTIME_KEY] as BridgeRuntime | undefined;
const defaultRuntime: BridgeRuntime =
  existingRuntime && typeof existingRuntime.showBridgeStatus === "function"
    ? existingRuntime
    : createBridgeRuntime();
globalHolder[GLOBAL_RUNTIME_KEY] = defaultRuntime;

export const activate = defaultRuntime.activate;
export const pingBridge = defaultRuntime.pingBridge;
export const showBridgeStatus = defaultRuntime.showBridgeStatus;
export const reconnectBridge = defaultRuntime.reconnectBridge;
export const configureToken = defaultRuntime.configureToken;
export const configureBridgeUrl = defaultRuntime.configureBridgeUrl;
export const startReverseSync = defaultRuntime.startReverseSync;
export const stopReverseSync = defaultRuntime.stopReverseSync;
export const runRemoteManifestCheck = defaultRuntime.runRemoteManifestCheck;
export const inspectActiveContext = defaultRuntime.inspectActiveContext;
export const searchComponentLibrary = defaultRuntime.searchComponentLibrary;
export const runLiveRuleCheck = defaultRuntime.runLiveRuleCheck;
export const showPythonCatalogSummary = defaultRuntime.showPythonCatalogSummary;
export const callPythonRpc = defaultRuntime.callPythonRpc;
export const pollOnceReverseCommand = defaultRuntime.pollOnceReverseCommand;

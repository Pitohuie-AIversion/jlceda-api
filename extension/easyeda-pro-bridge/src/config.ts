import { BridgeNotifier } from "./notifier";
import {
  BridgeConfig,
  BridgeRuntimeDeps,
  StorageFallback,
  formatError,
  getDefaultEda,
} from "./types";

export const DEFAULT_BRIDGE_URL = "http://127.0.0.1:8765";
export const CONFIG_KEY_URL = "jlceda.bridge.url";
export const CONFIG_KEY_TOKEN = "jlceda.bridge.token";

export function normalizeBridgeUrl(raw: unknown): string {
  if (typeof raw !== "string") {
    throw new Error("Bridge URL must be a string");
  }
  const trimmed = raw.trim();
  if (!trimmed || !/^https?:\/\//i.test(trimmed)) {
    throw new Error("Bridge URL must start with http:// or https://");
  }
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    throw new Error(`Invalid Bridge URL: ${trimmed}`);
  }
  if (!parsed.hostname) {
    throw new Error(`Bridge URL is missing hostname: ${trimmed}`);
  }
  return trimmed.replace(/\/+$/, "");
}

export function normalizeToken(raw: unknown): string | undefined {
  if (typeof raw !== "string") {
    return undefined;
  }
  const trimmed = raw.trim();
  return trimmed.length > 0 ? trimmed : undefined;
}

export function maskToken(token?: string): string {
  const normalized = normalizeToken(token);
  if (!normalized) {
    return "未配置";
  }
  if (normalized.length <= 4) {
    return "****";
  }
  return `****${normalized.slice(-4)}`;
}

function getDefaultStorageFallback(): StorageFallback | undefined {
  try {
    if (typeof localStorage !== "undefined" && localStorage) {
      return localStorage;
    }
  } catch {
    // ignore inaccessible localStorage
  }
  return undefined;
}

export class BridgeConfigStore {
  private readonly getEda: () => EDA | undefined;
  private readonly storageFallback: StorageFallback | undefined;
  private readonly memoryCache = new Map<string, string>();
  private readonly fallbackOverrides = new Set<string>();

  constructor(deps: BridgeRuntimeDeps = {}) {
    this.getEda = deps.getEda ?? getDefaultEda;
    this.storageFallback = deps.storageFallback ?? getDefaultStorageFallback();
  }

  private getStoredValue(key: string): string | undefined {
    if (!this.fallbackOverrides.has(key)) {
      const api = this.getEda();
      if (typeof api?.sys_Storage?.getExtensionUserConfig === "function") {
        try {
          const val = api.sys_Storage.getExtensionUserConfig(key);
          if (typeof val === "string") {
            return val;
          }
        } catch {
          // fall back
        }
      }
    }

    if (this.storageFallback) {
      try {
        const val = this.storageFallback.getItem(key);
        if (typeof val === "string") {
          return val;
        }
      } catch {
        // fall back
      }
    }

    return this.memoryCache.get(key);
  }

  private async setStoredValue(key: string, value: string): Promise<void> {
    this.memoryCache.set(key, value);
    if (this.storageFallback) {
      try {
        this.storageFallback.setItem(key, value);
      } catch {
        // ignore fallback storage write error
      }
    }

    const api = this.getEda();
    if (typeof api?.sys_Storage?.setExtensionUserConfig === "function") {
      try {
        const saved = await api.sys_Storage.setExtensionUserConfig(key, value);
        if (saved === true) {
          this.fallbackOverrides.delete(key);
          return;
        }
      } catch {
        // use fallback
      }
    }
    this.fallbackOverrides.add(key);
  }

  private async deleteStoredValue(key: string): Promise<void> {
    this.memoryCache.delete(key);
    if (this.storageFallback) {
      try {
        this.storageFallback.removeItem(key);
      } catch {
        // ignore fallback storage delete error
      }
    }

    const api = this.getEda();
    if (typeof api?.sys_Storage?.deleteExtensionUserConfig === "function") {
      try {
        const deleted = await api.sys_Storage.deleteExtensionUserConfig(key);
        if (deleted === true) {
          this.fallbackOverrides.delete(key);
          return;
        }
      } catch {
        // use fallback
      }
    }
    this.fallbackOverrides.add(key);
  }

  load(): BridgeConfig {
    const rawUrl = this.getStoredValue(CONFIG_KEY_URL);
    let baseUrl = DEFAULT_BRIDGE_URL;
    if (rawUrl !== undefined) {
      try {
        baseUrl = normalizeBridgeUrl(rawUrl);
      } catch {
        baseUrl = DEFAULT_BRIDGE_URL;
      }
    }

    const rawToken = this.getStoredValue(CONFIG_KEY_TOKEN);
    const token = normalizeToken(rawToken);
    return { baseUrl, token };
  }

  async saveUrl(rawUrl: string): Promise<BridgeConfig> {
    const normalized = normalizeBridgeUrl(rawUrl);
    await this.setStoredValue(CONFIG_KEY_URL, normalized);
    return this.load();
  }

  async saveToken(rawToken: string | undefined): Promise<BridgeConfig> {
    const normalized = normalizeToken(rawToken);
    if (normalized) {
      await this.setStoredValue(CONFIG_KEY_TOKEN, normalized);
    } else {
      await this.deleteStoredValue(CONFIG_KEY_TOKEN);
    }
    return this.load();
  }

  async clearToken(): Promise<BridgeConfig> {
    await this.deleteStoredValue(CONFIG_KEY_TOKEN);
    return this.load();
  }

  configureToken(
    notifier: BridgeNotifier,
    onTokenUpdated?: (config: BridgeConfig) => Promise<void> | void,
  ): void {
    const api = this.getEda();
    if (typeof api?.sys_Dialog?.showInputDialog !== "function") {
      notifier.notify(
        "当前客户端不支持输入弹窗 (eda.sys_Dialog.showInputDialog 不可用)",
        "error",
        true,
      );
      return;
    }

    const current = this.load();
    const statusHint = current.token
      ? `当前已配置令牌: ${maskToken(current.token)}`
      : "当前未配置令牌";

    api.sys_Dialog.showInputDialog(
      "请输入本地 jlceda 服务启动时指定的 Bearer Token（与 `jlceda serve --token` 一致）。",
      statusHint,
      "配置 jlceda Bridge 鉴权令牌",
      "password",
      "",
      { placeholder: "输入 Bearer Token（留空可选择清除）" },
      (value: unknown) => {
        void (async () => {
          try {
            if (value === undefined || value === null) {
              notifier.notify("已取消令牌配置", "info");
              return;
            }
            if (typeof value !== "string") {
              notifier.notify("无效的令牌输入", "error", true);
              return;
            }

            const trimmed = value.trim();
            if (!trimmed) {
              if (!this.load().token) {
                notifier.notify("当前未配置令牌", "info");
                return;
              }
              if (typeof api.sys_Dialog?.showConfirmationMessage === "function") {
                api.sys_Dialog.showConfirmationMessage(
                  "输入为空，是否清除已保存的鉴权令牌？",
                  "清除鉴权令牌",
                  "确认清除",
                  "取消",
                  (confirmed: boolean) => {
                    void (async () => {
                      try {
                        if (!confirmed) {
                          notifier.notify("已取消清除鉴权令牌", "info");
                          return;
                        }
                        const next = await this.clearToken();
                        notifier.notify("已清除鉴权令牌", "info");
                        await onTokenUpdated?.(next);
                      } catch (err) {
                        notifier.notify(
                          `清除鉴权令牌失败: ${formatError(err)}`,
                          "error",
                          true,
                        );
                      }
                    })();
                  },
                );
              } else {
                const next = await this.clearToken();
                notifier.notify("已清除鉴权令牌", "info");
                await onTokenUpdated?.(next);
              }
              return;
            }

            const next = await this.saveToken(trimmed);
            notifier.notify(`鉴权令牌已更新 (${maskToken(next.token)})`, "success");
            await onTokenUpdated?.(next);
          } catch (err) {
            notifier.notify(`保存鉴权令牌失败: ${formatError(err)}`, "error", true);
          }
        })();
      },
    );
  }

  configureBridgeUrl(
    notifier: BridgeNotifier,
    onUrlUpdated?: (config: BridgeConfig) => Promise<void> | void,
  ): void {
    const api = this.getEda();
    if (typeof api?.sys_Dialog?.showInputDialog !== "function") {
      notifier.notify(
        "当前客户端不支持输入弹窗 (eda.sys_Dialog.showInputDialog 不可用)",
        "error",
        true,
      );
      return;
    }

    const current = this.load();
    api.sys_Dialog.showInputDialog(
      "请输入本地 jlceda RPC 服务地址（例如 http://127.0.0.1:8765）。",
      `当前服务地址: ${current.baseUrl}`,
      "配置 jlceda Bridge 服务地址",
      "text",
      current.baseUrl,
      { placeholder: DEFAULT_BRIDGE_URL },
      (value: unknown) => {
        void (async () => {
          try {
            if (value === undefined || value === null) {
              notifier.notify("已取消服务地址配置", "info");
              return;
            }
            const next = await this.saveUrl(String(value));
            notifier.notify(`Bridge 服务地址已更新: ${next.baseUrl}`, "success");
            await onUrlUpdated?.(next);
          } catch (err) {
            notifier.notify(`Bridge 服务地址无效: ${formatError(err)}`, "error", true);
          }
        })();
      },
    );
  }
}

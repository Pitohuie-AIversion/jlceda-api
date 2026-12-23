import { pollOnceReverseCommand } from "./canvas";
import { BridgeConfigStore, maskToken, normalizeToken } from "./config";
import { BridgeNotifier } from "./notifier";
import { HttpStatusError, checkBridgeHealth } from "./transport";
import {
  BridgeConfig,
  BridgeRuntimeDeps,
  ConnectionState,
  ConnectionStatusSnapshot,
  HealthPayload,
  ReconnectOptions,
  formatError,
} from "./types";

export const EXTENSION_VERSION = "0.1.4";

export function computeBackoffMs(attempt: number, options: ReconnectOptions = {}): number {
  const baseDelayMs = options.baseDelayMs ?? 1000;
  const maxDelayMs = options.maxDelayMs ?? 30000;
  const multiplier = options.multiplier ?? 2;
  const exponent = Math.max(0, attempt - 1);
  return Math.min(maxDelayMs, Math.round(baseDelayMs * multiplier ** exponent));
}

function isAuthHttpError(err: unknown): err is HttpStatusError {
  return err instanceof HttpStatusError && (err.status === 401 || err.status === 403);
}

export class BridgeController {
  private readonly configStore: BridgeConfigStore;
  private readonly notifier: BridgeNotifier;
  private readonly deps: BridgeRuntimeDeps;
  private readonly reconnectOptions: ReconnectOptions;
  private readonly setTimeoutFn: (fn: () => void, ms: number) => unknown;
  private readonly clearTimeoutFn: (handle: unknown) => void;
  private readonly nowFn: () => number;

  private state: ConnectionState = "disconnected";
  private reverseSyncRunning = false;
  private pausedOnAuthError = false;
  private pendingRestartSync = false;
  private syncSessionId = 0;
  private retryAttempt = 0;
  private nextRetryDelayMs: number | null = null;
  private lastConnectedAt: number | null = null;
  private lastError: string | null = null;
  private lastHealth: HealthPayload | null = null;
  private pendingTimerHandle: unknown = null;
  private pendingTimerResolve: ((completed: boolean) => void) | null = null;
  private activeConfig: BridgeConfig;

  constructor(
    configStore: BridgeConfigStore,
    notifier: BridgeNotifier,
    deps: BridgeRuntimeDeps = {},
    reconnectOptions: ReconnectOptions = {},
  ) {
    this.configStore = configStore;
    this.notifier = notifier;
    this.deps = deps;
    this.reconnectOptions = reconnectOptions;
    this.setTimeoutFn =
      deps.setTimeoutFn ?? ((fn, ms) => globalThis.setTimeout(fn, ms));
    this.clearTimeoutFn =
      deps.clearTimeoutFn ??
      ((handle) => globalThis.clearTimeout(handle as ReturnType<typeof setTimeout>));
    this.nowFn = deps.nowFn ?? Date.now;
    this.activeConfig = this.configStore.load();
  }

  resolveEffectiveConfig(overrideUrl?: string, overrideToken?: string): BridgeConfig {
    const stored = this.configStore.load();
    const baseUrl =
      typeof overrideUrl === "string" && /^https?:\/\//i.test(overrideUrl.trim())
        ? overrideUrl.trim().replace(/\/+$/, "")
        : stored.baseUrl;
    const token =
      overrideToken !== undefined ? normalizeToken(overrideToken) : stored.token;
    return { baseUrl, token };
  }

  getSnapshot(): ConnectionStatusSnapshot {
    const stored = this.configStore.load();
    const effective = this.reverseSyncRunning ? this.activeConfig : stored;
    return {
      state: this.state,
      baseUrl: effective.baseUrl,
      hasToken: Boolean(effective.token),
      maskedToken: maskToken(effective.token),
      reverseSyncRunning: this.reverseSyncRunning,
      retryAttempt: this.retryAttempt,
      nextRetryDelayMs: this.nextRetryDelayMs,
      lastConnectedAt: this.lastConnectedAt,
      lastError: this.lastError,
      lastHealth: this.lastHealth,
    };
  }

  private cancelPendingBackoff(): void {
    if (this.pendingTimerHandle !== null) {
      try {
        this.clearTimeoutFn(this.pendingTimerHandle);
      } catch {
        // ignore clearTimeout errors
      }
      this.pendingTimerHandle = null;
    }
    if (this.pendingTimerResolve !== null) {
      const resolve = this.pendingTimerResolve;
      this.pendingTimerResolve = null;
      resolve(false);
    }
  }

  private waitCancellable(delayMs: number, sessionId: number): Promise<boolean> {
    if (!this.reverseSyncRunning || sessionId !== this.syncSessionId) {
      return Promise.resolve(false);
    }
    this.cancelPendingBackoff();
    return new Promise<boolean>((resolve) => {
      this.pendingTimerResolve = resolve;
      this.pendingTimerHandle = this.setTimeoutFn(() => {
        this.pendingTimerHandle = null;
        if (this.pendingTimerResolve === resolve) {
          this.pendingTimerResolve = null;
        }
        resolve(this.reverseSyncRunning && sessionId === this.syncSessionId);
      }, delayMs);
    });
  }

  private transitionToConnected(health?: HealthPayload): void {
    const wasConnected = this.state === "connected";
    this.state = "connected";
    this.retryAttempt = 0;
    this.nextRetryDelayMs = null;
    this.lastError = null;
    this.lastConnectedAt = this.nowFn();
    if (health) {
      this.lastHealth = health;
    }
    if (!wasConnected) {
      this.notifier.notifyConnected(
        this.activeConfig.baseUrl,
        this.lastHealth?.methods?.length ?? 0,
      );
    }
  }

  private transitionToAuthError(err: unknown, pauseSync = true): void {
    const message = formatError(err);
    const alreadyAuthError = this.state === "auth_error";
    this.state = "auth_error";
    this.nextRetryDelayMs = null;
    this.lastError = message;
    if (pauseSync && this.reverseSyncRunning) {
      this.reverseSyncRunning = false;
      this.pausedOnAuthError = true;
    }
    this.cancelPendingBackoff();
    if (!alreadyAuthError) {
      this.notifier.notifyAuthError(message);
    }
  }

  async ping(
    overrideUrl?: string,
    overrideToken?: string,
    options: { silent?: boolean } = {},
  ): Promise<HealthPayload> {
    const hasOverride = overrideUrl !== undefined || overrideToken !== undefined;
    const target = this.resolveEffectiveConfig(overrideUrl, overrideToken);
    if (!hasOverride) {
      this.activeConfig = target;
    }
    const sessionAtStart = this.syncSessionId;
    if (!options.silent) {
      this.notifier.notify("正在检测本地 jlceda RPC 服务...", "info");
    }
    if (!hasOverride && this.state !== "connected" && !this.reverseSyncRunning) {
      this.state = "connecting";
    }

    try {
      const { health } = await checkBridgeHealth(target.baseUrl, target.token, this.deps);
      if (!hasOverride && sessionAtStart === this.syncSessionId) {
        this.transitionToConnected(health);
      }
      if (!options.silent) {
        const count = Array.isArray(health.methods) ? health.methods.length : 0;
        this.notifier.notify(`jlceda RPC connected (${count} methods)`, "success", true);
      }
      return health;
    } catch (err) {
      if (!hasOverride && sessionAtStart === this.syncSessionId) {
        if (isAuthHttpError(err)) {
          this.transitionToAuthError(err, true);
        } else {
          this.lastError = formatError(err);
          if (!this.reverseSyncRunning) {
            this.state = "disconnected";
          }
        }
      }
      if (!options.silent) {
        if (isAuthHttpError(err)) {
          this.notifier.notify(
            "jlceda Bridge 鉴权失败 (HTTP 401)：请通过菜单「Configure Bridge Token」配置正确的 Bearer Token",
            "error",
            true,
          );
        } else {
          this.notifier.notify(`连接本地 RPC 失败: ${formatError(err)}`, "error", true);
        }
      }
      throw err;
    }
  }

  startReverseSync(overrideUrl?: string, overrideToken?: string): void {
    const nextConfig = this.resolveEffectiveConfig(overrideUrl, overrideToken);
    if (this.reverseSyncRunning) {
      const sameTarget =
        nextConfig.baseUrl === this.activeConfig.baseUrl &&
        nextConfig.token === this.activeConfig.token;
      if (sameTarget) {
        this.notifier.notify("jlceda reverse canvas sync already running", "info");
        return;
      }
      this.cancelPendingBackoff();
    }

    this.activeConfig = nextConfig;
    this.reverseSyncRunning = true;
    this.pausedOnAuthError = false;
    this.pendingRestartSync = false;
    this.retryAttempt = 0;
    this.nextRetryDelayMs = null;
    const sessionId = ++this.syncSessionId;
    if (this.state !== "connected") {
      this.state = "connecting";
    }
    this.notifier.notify(`jlceda reverse canvas sync started (${nextConfig.baseUrl})`, "success");
    void this.runSyncLoop(sessionId);
  }

  private async runSyncLoop(sessionId: number): Promise<void> {
    while (this.reverseSyncRunning && sessionId === this.syncSessionId) {
      const { baseUrl, token } = this.activeConfig;
      try {
        await pollOnceReverseCommand(baseUrl, token, 1.5, this.deps, this.notifier);
        if (!this.reverseSyncRunning || sessionId !== this.syncSessionId) {
          return;
        }
        this.transitionToConnected();
      } catch (err) {
        if (!this.reverseSyncRunning || sessionId !== this.syncSessionId) {
          return;
        }
        if (isAuthHttpError(err)) {
          this.transitionToAuthError(err, true);
          return;
        }

        this.retryAttempt += 1;
        const delayMs = computeBackoffMs(this.retryAttempt, this.reconnectOptions);
        this.state = "reconnecting";
        this.nextRetryDelayMs = delayMs;
        this.lastError = formatError(err);
        this.notifier.notifyReconnecting(this.retryAttempt, delayMs, this.lastError);

        const waited = await this.waitCancellable(delayMs, sessionId);
        if (!waited || !this.reverseSyncRunning || sessionId !== this.syncSessionId) {
          return;
        }
      }
    }
  }

  stopReverseSync(): void {
    const wasRunning = this.reverseSyncRunning;
    this.reverseSyncRunning = false;
    this.pausedOnAuthError = false;
    this.pendingRestartSync = false;
    this.syncSessionId += 1;
    this.cancelPendingBackoff();
    this.retryAttempt = 0;
    this.nextRetryDelayMs = null;
    this.state = "disconnected";
    this.notifier.notifyDisconnected(
      wasRunning
        ? "jlceda Bridge 反向同步已停止"
        : "jlceda Bridge 反向同步未运行",
    );
  }

  async reconnectNow(): Promise<HealthPayload | null> {
    this.pendingRestartSync =
      this.pendingRestartSync || this.reverseSyncRunning || this.pausedOnAuthError;
    this.reverseSyncRunning = false;
    this.pausedOnAuthError = false;
    this.syncSessionId += 1;
    const sessionAtStart = this.syncSessionId;
    this.cancelPendingBackoff();
    this.retryAttempt = 0;
    this.nextRetryDelayMs = null;
    this.activeConfig = this.configStore.load();
    this.state = "connecting";

    try {
      const { health } = await checkBridgeHealth(
        this.activeConfig.baseUrl,
        this.activeConfig.token,
        this.deps,
      );
      if (sessionAtStart !== this.syncSessionId) {
        return null;
      }
      const shouldRestartSync = this.pendingRestartSync;
      this.pendingRestartSync = false;
      this.transitionToConnected(health);
      if (shouldRestartSync) {
        this.startReverseSync();
      }
      return health;
    } catch (err) {
      if (sessionAtStart !== this.syncSessionId) {
        return null;
      }
      if (isAuthHttpError(err)) {
        const wasRestarting = this.pendingRestartSync;
        this.pendingRestartSync = false;
        this.transitionToAuthError(err, true);
        if (wasRestarting) {
          this.pausedOnAuthError = true;
        }
        return null;
      }
      const shouldRestartSync = this.pendingRestartSync;
      this.pendingRestartSync = false;
      this.lastError = formatError(err);
      this.state = "disconnected";
      this.notifier.notify(`重连失败: ${this.lastError}`, "error", true);
      if (shouldRestartSync) {
        this.startReverseSync();
      }
      return null;
    }
  }

  async handleConfigUpdated(nextConfig: BridgeConfig): Promise<void> {
    this.activeConfig = nextConfig;
    if (
      this.state === "auth_error" ||
      this.reverseSyncRunning ||
      this.pausedOnAuthError ||
      this.pendingRestartSync
    ) {
      await this.reconnectNow();
      return;
    }
    await this.ping(undefined, undefined, { silent: true }).catch(() => undefined);
  }

  async activate(): Promise<void> {
    this.activeConfig = this.configStore.load();
    this.notifier.notify(`jlceda Python RPC Bridge v${EXTENSION_VERSION} loaded`, "info");
    await this.ping(undefined, undefined, { silent: true }).catch(() => undefined);
  }
}

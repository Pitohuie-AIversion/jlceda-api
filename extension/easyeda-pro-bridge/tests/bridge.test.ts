import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";
import vm from "node:vm";

import { pollOnceReverseCommand } from "../src/canvas";
import { maskToken, normalizeBridgeUrl, normalizeToken } from "../src/config";
import {
  BRIDGE_STATUS_TOAST_ID,
  BridgeConfigStore,
  BridgeController,
  BridgeNotifier,
  BridgeRuntimeDeps,
  DEFAULT_BRIDGE_URL,
  HttpStatusError,
  buildHeaders,
  checkBridgeHealth,
  computeBackoffMs,
  createBridgeRuntime,
  pollOnceReverseCommand as defaultPollOnceReverseCommand,
} from "../src/index";

interface ToastCall {
  message: string;
  level: unknown;
  timer: unknown;
  id: unknown;
}

interface LogCall {
  message: string;
  type: unknown;
}

interface DialogInfoCall {
  content: string;
  title?: string;
}

interface FetchRecord {
  url: string;
  method: string;
  headers: Record<string, string>;
  body?: string;
}

function makeJsonResponse(status: number, data: unknown): Response {
  const text = typeof data === "string" ? data : JSON.stringify(data);
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => (typeof data === "string" ? JSON.parse(data) : data),
    text: async () => text,
  } as unknown as Response;
}

function makeEmptyResponse(status: number): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: async () => null,
    text: async () => "",
  } as unknown as Response;
}

function createFakeTimers() {
  let nextId = 1;
  const tasks = new Map<number, { fn: () => void; ms: number; cancelled: boolean }>();
  const scheduledDelays: number[] = [];
  const clearedIds: number[] = [];

  const setTimeoutFn = (fn: () => void, ms: number): number => {
    const id = nextId++;
    scheduledDelays.push(ms);
    tasks.set(id, { fn, ms, cancelled: false });
    return id;
  };

  const clearTimeoutFn = (handle: unknown): void => {
    const id = Number(handle);
    clearedIds.push(id);
    const entry = tasks.get(id);
    if (entry) {
      entry.cancelled = true;
      tasks.delete(id);
    }
  };

  const flushNext = async (): Promise<number | null> => {
    const next = tasks.entries().next();
    if (next.done) {
      return null;
    }
    const [id, task] = next.value;
    tasks.delete(id);
    if (!task.cancelled) {
      task.fn();
      await new Promise((r) => setImmediate(r));
    }
    return task.ms;
  };

  return {
    setTimeoutFn,
    clearTimeoutFn,
    scheduledDelays,
    clearedIds,
    pendingCount: () => tasks.size,
    flushNext,
  };
}

function createMemoryFallback() {
  const map = new Map<string, string>();
  return {
    map,
    storageFallback: {
      getItem: (key: string) => map.get(key) ?? null,
      setItem: (key: string, value: string) => {
        map.set(key, value);
      },
      removeItem: (key: string) => {
        map.delete(key);
      },
    },
  };
}

interface MockEdaOptions {
  storageSetReturns?: boolean;
  storageThrow?: boolean;
  legacyToastOnly?: boolean;
  omitModernToastHelpers?: boolean;
  omitClientUrl?: boolean;
  clientUrlThrows?: boolean;
  projectInfo?: unknown;
  projectInfoThrows?: boolean;
  docInfo?: unknown;
  schSelected?: unknown[];
  pcbSelected?: unknown[];
  schDrcFn?: (...args: unknown[]) => Promise<unknown>;
  pcbDrcFn?: (...args: unknown[]) => Promise<unknown>;
  inputDialogResponder?: (title?: string, before?: string) => unknown;
  confirmDialogResponder?: (content?: string) => boolean;
}

function createMockEdaHarness(opts: MockEdaOptions = {}) {
  const storageMap = new Map<string, string>();
  const toasts: ToastCall[] = [];
  const updatedToasts: Array<{ id: string; message: string }> = [];
  const closedToasts: string[] = [];
  const legacyToasts: ToastCall[] = [];
  const logs: LogCall[] = [];
  const infoModals: DialogInfoCall[] = [];
  const clientUrlCalls: FetchRecord[] = [];
  const inputDialogs: Array<{ title?: string; type?: string; value?: string }> = [];
  const confirmDialogs: Array<{ content: string; title?: string }> = [];

  const mockEda: Record<string, unknown> = {
    sys_Storage: {
      getExtensionUserConfig: (key: string) => {
        if (opts.storageThrow) {
          throw new Error("storage read boom");
        }
        return storageMap.get(key);
      },
      setExtensionUserConfig: async (key: string, value: string) => {
        if (opts.storageThrow) {
          throw new Error("storage write boom");
        }
        if (opts.storageSetReturns === false) {
          return false;
        }
        storageMap.set(key, value);
        return true;
      },
      deleteExtensionUserConfig: async (key: string) => {
        if (opts.storageThrow) {
          throw new Error("storage delete boom");
        }
        if (opts.storageSetReturns === false) {
          return false;
        }
        storageMap.delete(key);
        return true;
      },
    },
    sys_Log: {
      add: (message: string, type: unknown) => {
        logs.push({ message, type });
      },
    },
    sys_ToastMessage: {
      showMessage: (message: string, level: unknown, timer: unknown) => {
        legacyToasts.push({ message, level, timer, id: undefined });
      },
    },
    sys_Dialog: {
      showInformationMessage: (content: string, title?: string) => {
        infoModals.push({ content, title });
      },
      showInputDialog: (
        before?: string,
        _after?: string,
        title?: string,
        type?: string,
        value?: string,
        _other?: unknown,
        callbackFn?: (val: unknown) => void,
      ) => {
        inputDialogs.push({ title, type, value });
        if (callbackFn && opts.inputDialogResponder) {
          callbackFn(opts.inputDialogResponder(title, before));
        }
      },
      showConfirmationMessage: (
        content: string,
        title?: string,
        _mainBtn?: string,
        _btn?: string,
        callbackFn?: (confirmed: boolean) => void,
      ) => {
        confirmDialogs.push({ content, title });
        if (callbackFn) {
          callbackFn(opts.confirmDialogResponder ? opts.confirmDialogResponder(content) : true);
        }
      },
    },
    dmt_Project: {
      getCurrentProjectInfo: async () => {
        if (opts.projectInfoThrows) {
          throw new Error("project read unavailable");
        }
        return opts.projectInfo;
      },
    },
    dmt_SelectControl: {
      getCurrentDocumentInfo: async () => opts.docInfo,
    },
    sch_SelectControl: {
      getAllSelectedPrimitives: async () => opts.schSelected ?? [],
    },
    pcb_SelectControl: {
      getAllSelectedPrimitives: async () => opts.pcbSelected ?? [],
    },
    sch_Drc: {
      check: opts.schDrcFn ?? (async () => []),
    },
    pcb_Drc: {
      check: opts.pcbDrcFn ?? (async () => []),
    },
  };

  if (!opts.legacyToastOnly) {
    const sysMsg: Record<string, unknown> = {
      showToastMessage: (
        message: string,
        level: unknown,
        timer: unknown,
        _bp?: unknown,
        _bt?: unknown,
        _bc?: unknown,
        id?: unknown,
      ) => {
        toasts.push({ message, level, timer, id });
      },
    };
    if (!opts.omitModernToastHelpers) {
      sysMsg.updateToastMessage = (id: string, message: string) => {
        updatedToasts.push({ id, message });
      };
      sysMsg.closeToastMessage = (id: string) => {
        closedToasts.push(id);
      };
    }
    mockEda.sys_Message = sysMsg;
  }

  return {
    eda: mockEda as unknown as EDA,
    storageMap,
    toasts,
    updatedToasts,
    closedToasts,
    legacyToasts,
    logs,
    infoModals,
    clientUrlCalls,
    inputDialogs,
    confirmDialogs,
    attachClientUrl: (
      handler: (url: string, method: string, body?: string, headers?: Record<string, string>) => Promise<Response>,
    ) => {
      if (opts.omitClientUrl) {
        return;
      }
      mockEda.sys_ClientUrl = {
        request: async (
          url: string,
          method = "GET",
          body?: string,
          reqOpts?: { headers?: Record<string, string> },
        ) => {
          clientUrlCalls.push({
            url,
            method,
            headers: { ...(reqOpts?.headers ?? {}) },
            body,
          });
          if (opts.clientUrlThrows) {
            throw new Error("permission denied");
          }
          return handler(url, method, body, reqOpts?.headers ?? {});
        },
      };
    },
  };
}

async function flushMicrotasks(rounds = 6): Promise<void> {
  for (let i = 0; i < rounds; i += 1) {
    await new Promise((r) => setImmediate(r));
  }
}

describe("config & normalization", () => {
  test("normalizeBridgeUrl, normalizeToken, and maskToken handle valid and invalid inputs", () => {
    assert.equal(normalizeBridgeUrl("  http://127.0.0.1:8765///  "), "http://127.0.0.1:8765");
    assert.equal(normalizeBridgeUrl("https://localhost:9443/"), "https://localhost:9443");
    assert.throws(() => normalizeBridgeUrl(""), /http:\/\/ or https:\/\//);
    assert.throws(() => normalizeBridgeUrl("ftp://127.0.0.1:8765"), /http:\/\/ or https:\/\//);
    assert.throws(() => normalizeBridgeUrl("http://"), /Invalid Bridge URL/);

    assert.equal(normalizeToken(undefined), undefined);
    assert.equal(normalizeToken("   \t "), undefined);
    assert.equal(normalizeToken("  secret-xyz  "), "secret-xyz");

    assert.equal(maskToken(undefined), "未配置");
    assert.equal(maskToken("   "), "未配置");
    assert.equal(maskToken("abcd"), "****");
    assert.equal(maskToken("my-secret-9876"), "****9876");
  });

  test("BridgeConfigStore reads/writes/deletes sys_Storage and falls back cleanly when setExtensionUserConfig returns false", async () => {
    const harness = createMockEdaHarness({ storageSetReturns: true });
    const fb = createMemoryFallback();
    const store = new BridgeConfigStore({
      getEda: () => harness.eda,
      storageFallback: fb.storageFallback,
    });

    assert.deepEqual(store.load(), { baseUrl: DEFAULT_BRIDGE_URL, token: undefined });

    const saved = await store.saveToken("  tok-12345  ");
    assert.equal(saved.token, "tok-12345");
    assert.equal(harness.storageMap.get("jlceda.bridge.token"), "tok-12345");

    const cleared = await store.clearToken();
    assert.equal(cleared.token, undefined);
    assert.equal(harness.storageMap.has("jlceda.bridge.token"), false);

    // Fallback test when setExtensionUserConfig returns false & stale value exists in sys_Storage
    const fallbackHarness = createMockEdaHarness({ storageSetReturns: false });
    fallbackHarness.storageMap.set("jlceda.bridge.token", "stale-token");
    const fb2 = createMemoryFallback();
    const store2 = new BridgeConfigStore({
      getEda: () => fallbackHarness.eda,
      storageFallback: fb2.storageFallback,
    });

    const updated = await store2.saveToken("fresh-9999");
    assert.equal(updated.token, "fresh-9999");
    assert.equal(fb2.map.get("jlceda.bridge.token"), "fresh-9999");

    const afterClear = await store2.clearToken();
    assert.equal(afterClear.token, undefined);
    assert.equal(fb2.map.has("jlceda.bridge.token"), false);
  });

  test("configureToken and configureBridgeUrl handle cancel, empty confirm, validation, and live reconnect", async () => {
    let dialogResult: unknown = undefined;
    let confirmResult = true;
    const harness = createMockEdaHarness({
      inputDialogResponder: () => dialogResult,
      confirmDialogResponder: () => confirmResult,
    });
    const fetchCalls: FetchRecord[] = [];
    harness.attachClientUrl(async (url, method, body, headers) => {
      fetchCalls.push({ url, method, body, headers: headers ?? {} });
      if (url.endsWith("/health")) {
        return makeJsonResponse(200, { ok: true, methods: ["sys.get_version"] });
      }
      return makeJsonResponse(200, { jsonrpc: "2.0", id: 1, result: "0.1.0" });
    });

    const fb = createMemoryFallback();
    const deps: BridgeRuntimeDeps = {
      getEda: () => harness.eda,
      storageFallback: fb.storageFallback,
    };
    const runtime = createBridgeRuntime(deps);

    // 1. Cancel on undefined
    dialogResult = undefined;
    runtime.configureToken();
    await flushMicrotasks();
    assert.ok(harness.toasts.some((t) => t.message.includes("已取消令牌配置")));

    // 2. Empty when no token saved -> info without saving
    dialogResult = "   ";
    runtime.configureToken();
    await flushMicrotasks();
    assert.ok(harness.toasts.some((t) => t.message.includes("当前未配置令牌")));
    assert.equal(runtime.configStore.load().token, undefined);

    // 3. Save non-empty token
    dialogResult = "  token-alpha-7777  ";
    runtime.configureToken();
    await flushMicrotasks();
    assert.equal(runtime.configStore.load().token, "token-alpha-7777");
    assert.ok(harness.toasts.some((t) => t.message.includes("鉴权令牌已更新")));
    assert.ok(
      fetchCalls.some((c) => c.headers["Authorization"] === "Bearer token-alpha-7777"),
    );

    // 4. Empty when token IS saved -> confirmation cancel keeps token
    dialogResult = "";
    confirmResult = false;
    runtime.configureToken();
    await flushMicrotasks();
    assert.equal(runtime.configStore.load().token, "token-alpha-7777");

    // 5. Empty when token IS saved -> confirmation confirm clears token
    confirmResult = true;
    runtime.configureToken();
    await flushMicrotasks();
    assert.equal(runtime.configStore.load().token, undefined);
    assert.ok(harness.toasts.some((t) => t.message.includes("已清除鉴权令牌")));

    // 6. configureBridgeUrl rejects invalid URL and accepts valid URL
    dialogResult = "invalid-url";
    runtime.configureBridgeUrl();
    await flushMicrotasks();
    assert.equal(runtime.configStore.load().baseUrl, DEFAULT_BRIDGE_URL);
    assert.ok(harness.toasts.some((t) => t.message.includes("Bridge 服务地址无效")));

    dialogResult = "http://127.0.0.1:9123/";
    runtime.configureBridgeUrl();
    await flushMicrotasks();
    assert.equal(runtime.configStore.load().baseUrl, "http://127.0.0.1:9123");
  });
});

describe("transport & canvas auth/error handling", () => {
  test("buildHeaders, Bearer injection across all 4 endpoints, and permission hint fallback", async () => {
    assert.deepEqual(buildHeaders(undefined, false), {});
    assert.deepEqual(buildHeaders("  abc  ", true), {
      "Content-Type": "application/json",
      Authorization: "Bearer abc",
    });

    const recorded: FetchRecord[] = [];
    const harness = createMockEdaHarness();
    harness.attachClientUrl(async (url, method, body, headers) => {
      recorded.push({ url, method, body, headers: headers ?? {} });
      if (url.endsWith("/health")) {
        return makeJsonResponse(200, { ok: true, methods: ["sys.get_version"] });
      }
      if (url.endsWith("/rpc")) {
        return makeJsonResponse(200, { jsonrpc: "2.0", id: 1, result: { version: "0.1.0" } });
      }
      if (url.includes("/canvas/poll")) {
        return makeJsonResponse(200, { id: "cmd-1", action: "ping", params: {} });
      }
      if (url.endsWith("/canvas/result")) {
        return makeJsonResponse(200, { ok: true });
      }
      return makeEmptyResponse(404);
    });

    const deps: BridgeRuntimeDeps = { getEda: () => harness.eda };
    await checkBridgeHealth("http://127.0.0.1:8765", "my-tok", deps);
    const handled = await pollOnceReverseCommand("http://127.0.0.1:8765", "my-tok", 0.5, deps);
    assert.equal(handled, true);

    assert.equal(recorded.length, 4);
    assert.ok(recorded[0].url.endsWith("/health"));
    assert.ok(recorded[1].url.endsWith("/rpc"));
    assert.ok(recorded[2].url.includes("/canvas/poll"));
    assert.ok(recorded[3].url.endsWith("/canvas/result"));
    for (const rec of recorded) {
      assert.equal(rec.headers["Authorization"], "Bearer my-tok");
    }

    // When both sys_ClientUrl and fetch fail, error preserves Chinese permission hint
    const failHarness = createMockEdaHarness({ clientUrlThrows: true });
    failHarness.attachClientUrl(async () => makeEmptyResponse(500));
    await assert.rejects(
      () =>
        checkBridgeHealth("http://127.0.0.1:8765", undefined, {
          getEda: () => failHarness.eda,
          fetchFn: async () => {
            throw new Error("network down");
          },
        }),
      /请在扩展管理器勾选「允许外部交互」/,
    );
  });

  test("checkBridgeHealth detects HTTP 401 and JSON-RPC error payload", async () => {
    const deps401: BridgeRuntimeDeps = {
      getEda: () => undefined,
      fetchFn: async (input) => {
        const url = String(input);
        if (url.endsWith("/health")) {
          return makeJsonResponse(200, { ok: true, methods: [] });
        }
        return makeEmptyResponse(401);
      },
    };
    await assert.rejects(
      () => checkBridgeHealth("http://127.0.0.1:8765", "bad", deps401),
      (err: unknown) => err instanceof HttpStatusError && err.status === 401,
    );

    const depsRpcErr: BridgeRuntimeDeps = {
      getEda: () => undefined,
      fetchFn: async (input) => {
        const url = String(input);
        if (url.endsWith("/health")) {
          return makeJsonResponse(200, { ok: true, methods: [] });
        }
        return makeJsonResponse(200, {
          jsonrpc: "2.0",
          id: 1,
          error: { code: -32601, message: "Method not found" },
        });
      },
    };
    await assert.rejects(
      () => checkBridgeHealth("http://127.0.0.1:8765", undefined, depsRpcErr),
      /jlceda RPC error -32601: Method not found/,
    );
  });

  test("pollOnceReverseCommand handles /canvas/result 401 vs 404 vs 500", async () => {
    const harness = createMockEdaHarness();
    const notifier = new BridgeNotifier({ getEda: () => harness.eda });

    const makeDepsWithResultStatus = (resultStatus: number): BridgeRuntimeDeps => ({
      getEda: () => harness.eda,
      fetchFn: async (input) => {
        const url = String(input);
        if (url.includes("/canvas/poll")) {
          return makeJsonResponse(200, { id: "c-42", action: "ping", params: {} });
        }
        return makeEmptyResponse(resultStatus);
      },
    });

    await assert.rejects(
      () => pollOnceReverseCommand("http://127.0.0.1:8765", "tok", 0, makeDepsWithResultStatus(401), notifier),
      (err: unknown) => err instanceof HttpStatusError && err.status === 401,
    );

    const ok404 = await pollOnceReverseCommand(
      "http://127.0.0.1:8765",
      "tok",
      0,
      makeDepsWithResultStatus(404),
      notifier,
    );
    assert.equal(ok404, true);
    assert.ok(harness.logs.some((l) => l.type === "warn" && l.message.includes("HTTP 404")));

    await assert.rejects(
      () => pollOnceReverseCommand("http://127.0.0.1:8765", "tok", 0, makeDepsWithResultStatus(500), notifier),
      (err: unknown) => err instanceof HttpStatusError && err.status === 500,
    );
  });
});

describe("auto-reconnect state machine, backoff, and race guards", () => {
  test("computeBackoffMs computes exponential delays capped at maxDelayMs", () => {
    const sequence = [1, 2, 3, 4, 5, 6, 7].map((n) => computeBackoffMs(n));
    assert.deepEqual(sequence, [1000, 2000, 4000, 8000, 16000, 30000, 30000]);
  });

  test("reverse sync transitions connected -> reconnecting -> connected with backoff and persistent toast", async () => {
    const harness = createMockEdaHarness();
    const timers = createFakeTimers();
    let pollStep = 0;

    const deps: BridgeRuntimeDeps = {
      getEda: () => harness.eda,
      setTimeoutFn: timers.setTimeoutFn,
      clearTimeoutFn: timers.clearTimeoutFn,
      nowFn: () => 1700000000000,
      fetchFn: async (input) => {
        const url = String(input);
        if (url.includes("/canvas/poll")) {
          pollStep += 1;
          if (pollStep === 1) {
            return makeEmptyResponse(204);
          }
          if (pollStep <= 3) {
            throw new Error(`ECONNREFUSED #${pollStep}`);
          }
          if (pollStep === 4) {
            return makeEmptyResponse(204);
          }
          // Park subsequent polls cleanly so microtask loop yields
          return new Promise<Response>(() => undefined);
        }
        return makeEmptyResponse(404);
      },
    };

    const configStore = new BridgeConfigStore(deps);
    const notifier = new BridgeNotifier(deps);
    const controller = new BridgeController(configStore, notifier, deps, {
      baseDelayMs: 1000,
      maxDelayMs: 30000,
      multiplier: 2,
    });

    assert.equal(controller.getSnapshot().state, "disconnected");
    controller.startReverseSync();
    assert.equal(controller.getSnapshot().state, "connecting");

    // Step 1 succeeds -> connected, Step 2 fails -> reconnecting (1000ms)
    await flushMicrotasks();
    let snap = controller.getSnapshot();
    assert.equal(snap.state, "reconnecting");
    assert.equal(snap.retryAttempt, 1);
    assert.equal(snap.nextRetryDelayMs, 1000);
    assert.ok(
      harness.toasts.some(
        (t) => t.id === BRIDGE_STATUS_TOAST_ID && t.timer === 0 && t.level === "warn",
      ),
    );

    // Flush 1st timer -> Step 3 fails -> reconnecting (2000ms), updates toast rather than creating spam
    const toastCountBeforeUpdate = harness.toasts.length;
    await timers.flushNext();
    await flushMicrotasks();
    snap = controller.getSnapshot();
    assert.equal(snap.state, "reconnecting");
    assert.equal(snap.retryAttempt, 2);
    assert.equal(snap.nextRetryDelayMs, 2000);
    assert.equal(harness.toasts.length, toastCountBeforeUpdate);
    assert.ok(harness.updatedToasts.some((u) => u.id === BRIDGE_STATUS_TOAST_ID));

    // Flush 2nd timer -> Step 4 succeeds -> connected, waitCancellable stops loop only on stopReverseSync
    const origPollThreshold = pollStep;
    await timers.flushNext();
    // Wait just enough microtasks before infinite 204 loop spins too far: stop after recovery
    await new Promise((r) => setImmediate(r));
    assert.ok(pollStep > origPollThreshold);
    assert.equal(controller.getSnapshot().state, "connected");
    assert.equal(controller.getSnapshot().retryAttempt, 0);

    controller.stopReverseSync();
    assert.equal(controller.getSnapshot().state, "disconnected");
    assert.equal(controller.getSnapshot().reverseSyncRunning, false);
  });

  test("401 pauses sync in auth_error and reconnectNow resumes after token update", async () => {
    const harness = createMockEdaHarness();
    const fb = createMemoryFallback();
    const timers = createFakeTimers();
    const expectedToken = "good-token-9999";
    let controllerFirstPollDone = false;

    const deps: BridgeRuntimeDeps = {
      getEda: () => harness.eda,
      storageFallback: fb.storageFallback,
      setTimeoutFn: timers.setTimeoutFn,
      clearTimeoutFn: timers.clearTimeoutFn,
      fetchFn: async (input, init) => {
        const url = String(input);
        const auth = (init?.headers as Record<string, string> | undefined)?.["Authorization"];
        if (url.endsWith("/health")) {
          return makeJsonResponse(200, { ok: true, methods: ["sys.get_version"] });
        }
        if (auth !== `Bearer ${expectedToken}`) {
          return makeEmptyResponse(401);
        }
        if (url.endsWith("/rpc")) {
          return makeJsonResponse(200, { jsonrpc: "2.0", id: 1, result: "0.1.0" });
        }
        if (url.includes("/canvas/poll")) {
          // Park on subsequent poll after first authorized poll succeeds
          if (controllerFirstPollDone) {
            return new Promise<Response>(() => undefined);
          }
          controllerFirstPollDone = true;
          return makeEmptyResponse(204);
        }
        return makeEmptyResponse(404);
      },
    };

    const runtime = createBridgeRuntime(deps);
    runtime.startReverseSync();
    await flushMicrotasks();

    assert.equal(runtime.controller.getSnapshot().state, "auth_error");
    assert.equal(runtime.controller.getSnapshot().reverseSyncRunning, false);
    assert.ok(harness.toasts.some((t) => t.level === "error" && t.message.includes("401")));

    // Saving updated token triggers handleConfigUpdated -> reconnectNow -> restarts reverse sync
    const nextCfg = await runtime.configStore.saveToken(expectedToken);
    await runtime.controller.handleConfigUpdated(nextCfg);
    await new Promise((r) => setImmediate(r));

    const snap = runtime.controller.getSnapshot();
    assert.equal(snap.state, "connected");
    assert.equal(snap.reverseSyncRunning, true);
    runtime.stopReverseSync();
  });

  test("stopReverseSync cancels pending backoff timer and syncSessionId blocks stale in-flight poll", async () => {
    const harness = createMockEdaHarness();
    const timers = createFakeTimers();

    const rejectBox: { fn: ((err: Error) => void) | null } = { fn: null };
    let pollAttempt = 0;

    const deps: BridgeRuntimeDeps = {
      getEda: () => harness.eda,
      setTimeoutFn: timers.setTimeoutFn,
      clearTimeoutFn: timers.clearTimeoutFn,
      fetchFn: async (input) => {
        const url = String(input);
        if (url.includes("/canvas/poll")) {
          pollAttempt += 1;
          if (pollAttempt === 1) {
            return new Promise<Response>((_resolve, reject) => {
              rejectBox.fn = reject;
            });
          }
          return makeEmptyResponse(204);
        }
        if (url.endsWith("/health")) {
          return makeJsonResponse(200, { ok: true, methods: [] });
        }
        if (url.endsWith("/rpc")) {
          return makeJsonResponse(200, { jsonrpc: "2.0", id: 1, result: "0.1.0" });
        }
        return makeEmptyResponse(404);
      },
    };

    const runtime = createBridgeRuntime(deps);
    runtime.startReverseSync();
    await flushMicrotasks();
    assert.ok(rejectBox.fn !== null);

    // Stop while poll #1 is still pending, then reject poll #1
    runtime.stopReverseSync();
    assert.equal(runtime.controller.getSnapshot().state, "disconnected");

    rejectBox.fn(new Error("late network failure"));
    await flushMicrotasks();

    // Stale session rejection MUST NOT flip state to reconnecting or schedule any timer
    assert.equal(runtime.controller.getSnapshot().state, "disconnected");
    assert.equal(runtime.controller.getSnapshot().retryAttempt, 0);
    assert.equal(timers.pendingCount(), 0);

    // Also verify stopReverseSync clears a pending backoff timer
    pollAttempt = 1; // subsequent polls fail immediately
    const depsFail: BridgeRuntimeDeps = {
      getEda: () => harness.eda,
      setTimeoutFn: timers.setTimeoutFn,
      clearTimeoutFn: timers.clearTimeoutFn,
      fetchFn: async () => {
        throw new Error("offline");
      },
    };
    const ctrl2 = new BridgeController(new BridgeConfigStore(depsFail), new BridgeNotifier(depsFail), depsFail);
    ctrl2.startReverseSync();
    await flushMicrotasks();
    assert.equal(ctrl2.getSnapshot().state, "reconnecting");
    assert.equal(timers.pendingCount(), 1);

    ctrl2.stopReverseSync();
    assert.equal(timers.pendingCount(), 0);
    assert.ok(timers.clearedIds.length >= 1);
    assert.equal(ctrl2.getSnapshot().state, "disconnected");
  });

  test("override pingBridge failure does not mutate active reverse sync URL or state", async () => {
    const harness = createMockEdaHarness();
    const timers = createFakeTimers();
    let firstPollDone = false;

    const runtime = createBridgeRuntime({
      getEda: () => harness.eda,
      setTimeoutFn: timers.setTimeoutFn,
      clearTimeoutFn: timers.clearTimeoutFn,
      fetchFn: async (input) => {
        const url = String(input);
        if (url.startsWith("http://127.0.0.1:8765/canvas/poll")) {
          if (firstPollDone) {
            return new Promise<Response>(() => undefined);
          }
          firstPollDone = true;
          return makeEmptyResponse(204);
        }
        if (url.startsWith("http://127.0.0.1:1/health")) {
          return makeEmptyResponse(401);
        }
        throw new Error(`Unexpected URL: ${url}`);
      },
    });

    runtime.startReverseSync("http://127.0.0.1:8765", "good-token");
    await new Promise((r) => setImmediate(r));
    assert.equal(runtime.controller.getSnapshot().state, "connected");
    assert.equal(runtime.controller.getSnapshot().reverseSyncRunning, true);

    await assert.rejects(
      () => runtime.pingBridge("http://127.0.0.1:1", "wrong-token"),
      (err: unknown) => err instanceof HttpStatusError && err.status === 401,
    );

    const snap = runtime.showBridgeStatus();
    assert.equal(snap.baseUrl, "http://127.0.0.1:8765");
    assert.equal(snap.reverseSyncRunning, true);
    assert.equal(snap.state, "connected");
    runtime.stopReverseSync();
  });

  test("overlapping reconnectNow() calls preserve reverseSyncRunning intent and end connected", async () => {
    const harness = createMockEdaHarness();
    const timers = createFakeTimers();
    let pollCounter = 0;
    const healthGate: { release: (() => void) | null } = { release: null };
    let healthCall = 0;

    const runtime = createBridgeRuntime({
      getEda: () => harness.eda,
      setTimeoutFn: timers.setTimeoutFn,
      clearTimeoutFn: timers.clearTimeoutFn,
      fetchFn: async (input) => {
        const url = String(input);
        if (url.includes("/canvas/poll")) {
          pollCounter += 1;
          if (pollCounter === 1 || pollCounter === 2) {
            return makeEmptyResponse(204);
          }
          return new Promise<Response>(() => undefined);
        }
        if (url.endsWith("/health")) {
          healthCall += 1;
          if (healthCall === 1) {
            await new Promise<void>((resolve) => {
              healthGate.release = resolve;
            });
          }
          return makeJsonResponse(200, { ok: true, methods: ["sys.get_version"] });
        }
        if (url.endsWith("/rpc")) {
          return makeJsonResponse(200, { jsonrpc: "2.0", id: 1, result: "0.1.0" });
        }
        return makeEmptyResponse(404);
      },
    });

    runtime.startReverseSync();
    await new Promise((r) => setImmediate(r));
    assert.equal(runtime.controller.getSnapshot().reverseSyncRunning, true);

    const p1 = runtime.controller.reconnectNow();
    await flushMicrotasks();
    const p2 = runtime.controller.reconnectNow();
    assert.ok(healthGate.release !== null);
    healthGate.release();

    const [h1, h2] = await Promise.all([p1, p2]);
    await new Promise((r) => setImmediate(r));
    assert.equal(h1, null);
    assert.equal(h2?.ok, true);

    const snap = runtime.controller.getSnapshot();
    assert.equal(snap.state, "connected");
    assert.equal(snap.reverseSyncRunning, true);
    runtime.stopReverseSync();
  });
});

describe("notifier compatibility and log level mapping", () => {
  test("maps 'success' to 'info' for sys_Log.add and tolerates missing update/closeToastMessage", () => {
    const harness = createMockEdaHarness({ omitModernToastHelpers: true });
    const notifier = new BridgeNotifier({ getEda: () => harness.eda });

    notifier.notify("ok message", "success");
    assert.equal(harness.logs[0]?.type, "info");
    assert.equal(harness.toasts[0]?.level, "success");

    // Pre-4.1.102 runtime without updateToastMessage / closeToastMessage must not throw
    notifier.notifyConnected("http://127.0.0.1:8765", 10);
    notifier.notifyReconnecting(1, 1000, "timeout");
    notifier.notifyReconnecting(2, 2000, "timeout");
    notifier.notifyReconnecting(3, 4000, "timeout");
    notifier.notifyAuthError("401");
    notifier.notifyDisconnected();

    assert.ok(harness.logs.every((l) => l.type !== "success"));
    assert.ok(harness.logs.some((l) => l.message.includes("第 3 次重连")));
  });
});

describe("menu actions & backwards compatibility", () => {
  test("pingBridge, showBridgeStatus, reconnectBridge, runRemoteManifestCheck, showPythonCatalogSummary", async () => {
    const harness = createMockEdaHarness();
    const fb = createMemoryFallback();
    const seenAuthHeaders: Array<string | undefined> = [];

    const deps: BridgeRuntimeDeps = {
      getEda: () => harness.eda,
      storageFallback: fb.storageFallback,
      fetchFn: async (input, init) => {
        const url = String(input);
        const headers = (init?.headers ?? {}) as Record<string, string>;
        seenAuthHeaders.push(headers["Authorization"]);
        if (url.endsWith("/health")) {
          return makeJsonResponse(200, { ok: true, methods: ["sys.get_version", "eda.catalog"] });
        }
        if (url.endsWith("/rpc")) {
          const req = JSON.parse(String(init?.body ?? "{}")) as { method?: string };
          if (req.method === "sys.get_version") {
            return makeJsonResponse(200, { jsonrpc: "2.0", id: 1, result: { version: "0.1.0" } });
          }
          if (req.method === "eda.verify_manifest") {
            return makeJsonResponse(200, {
              jsonrpc: "2.0",
              id: 2,
              result: { ok: true, verified_entries: 190, total_entries: 190 },
            });
          }
          if (req.method === "eda.catalog") {
            return makeJsonResponse(200, {
              jsonrpc: "2.0",
              id: 3,
              result: [
                { name: "sys_Env", domain: "sys" },
                { name: "pcb_Doc", domain: "pcb" },
                { name: "pcb_Drc", domain: "pcb" },
              ],
            });
          }
        }
        return makeEmptyResponse(404);
      },
    };

    const runtime = createBridgeRuntime(deps);
    await runtime.configStore.saveToken("saved-secret-1234");

    assert.equal(typeof defaultPollOnceReverseCommand, "function");

    // 0-arg pingBridge uses saved token
    const h0 = await runtime.pingBridge();
    assert.equal(h0.ok, true);
    assert.equal(seenAuthHeaders[0], "Bearer saved-secret-1234");

    // Override-arg pingBridge overrides stored token
    await runtime.pingBridge("http://127.0.0.1:9000", "override-9999");
    assert.ok(seenAuthHeaders.includes("Bearer override-9999"));

    // showBridgeStatus masks token
    const snap = runtime.showBridgeStatus();
    assert.equal(snap.maskedToken, "****1234");
    const statusModal = harness.infoModals[harness.infoModals.length - 1];
    assert.ok(statusModal.content.includes("****1234"));
    assert.equal(statusModal.content.includes("saved-secret-1234"), false);

    // runRemoteManifestCheck
    const manifestRes = await runtime.runRemoteManifestCheck();
    assert.equal(manifestRes.ok, true);
    assert.ok(harness.toasts.some((t) => t.message.includes("PASSED (190/190)")));

    // showPythonCatalogSummary
    const catalogSummary = await runtime.showPythonCatalogSummary();
    assert.equal(catalogSummary.total, 3);
    assert.deepEqual(catalogSummary.domains, { sys: 1, pcb: 2 });

    // reconnectBridge
    const reconnected = await runtime.reconnectBridge();
    assert.equal(reconnected?.ok, true);
  });

  test("inspectActiveContext handles SCH/PCB selection gating and tolerates partial failures", async () => {
    const harness = createMockEdaHarness({
      projectInfoThrows: true,
      docInfo: { documentType: 3, uuid: "pcb-1", tabId: "tab-9", parentProjectUuid: "proj-1" },
      pcbSelected: [{ id: "p1" }, { id: "p2" }],
    });
    const runtime = createBridgeRuntime({
      getEda: () => harness.eda,
      fetchFn: async () => {
        throw new Error("server stopped");
      },
    });

    const ctx = await runtime.inspectActiveContext();
    assert.equal(ctx.selectionCount, 2);
    assert.equal(ctx.pythonVersion, null);
    const modal = harness.infoModals[harness.infoModals.length - 1];
    assert.ok(modal.content.includes("PCB 画布 (PCB)"));
    assert.ok(modal.content.includes("2 (PCB)"));
    assert.ok(modal.content.includes("读取失败"));
  });

  test("searchComponentLibrary formats LIB_Device records and handles empty/cancel", async () => {
    let keyword: unknown = "R_0603";
    const harness = createMockEdaHarness({
      inputDialogResponder: () => keyword,
    });
    let rpcCalls = 0;

    const runtime = createBridgeRuntime({
      getEda: () => harness.eda,
      fetchFn: async (_url, init) => {
        rpcCalls += 1;
        const body = JSON.parse(String(init?.body ?? "{}")) as { params?: { query?: string } };
        if (body.params?.query === "NONE") {
          return makeJsonResponse(200, { jsonrpc: "2.0", id: 1, result: [] });
        }
        return makeJsonResponse(200, {
          jsonrpc: "2.0",
          id: 1,
          result: [
            {
              name: "R_0603",
              classification: "RESISTOR",
              lcsc_part: "C25804",
              footprint_uuid: "fp-0603",
              pin_map: { "1": "1", "2": "2" },
            },
          ],
        });
      },
    });

    // Cancel
    keyword = null;
    runtime.searchComponentLibrary();
    await flushMicrotasks();
    assert.equal(rpcCalls, 0);

    // Empty result
    keyword = "NONE";
    runtime.searchComponentLibrary();
    await flushMicrotasks();
    assert.ok(harness.infoModals.some((m) => m.content.includes('未找到匹配器件: "NONE"')));

    // Found device
    keyword = "R_0603";
    runtime.searchComponentLibrary();
    await flushMicrotasks();
    const lastModal = harness.infoModals[harness.infoModals.length - 1];
    assert.ok(lastModal.content.includes("R_0603 [RESISTOR]"));
    assert.ok(lastModal.content.includes("C25804"));
    assert.ok(lastModal.content.includes("fp-0603"));
    assert.ok(lastModal.content.includes("2 pins"));
  });

  test("runLiveRuleCheck gates on documentType 1/3, parses nested/flat errors, and supports 4.1.x 2-arg fallback", async () => {
    // 1. SCH flat errors
    const schHarness = createMockEdaHarness({
      docInfo: { documentType: 1, uuid: "sch-1", tabId: "t1" },
      schDrcFn: async () => [{ rule: "ERC001", message: "Unconnected pin" }],
    });
    const schRuntime = createBridgeRuntime({ getEda: () => schHarness.eda });
    const schRes = await schRuntime.runLiveRuleCheck();
    assert.deepEqual(schRes, {
      domain: "sch",
      passed: false,
      violationCount: 1,
      samples: ["ERC001"],
    });

    // 2. PCB grouped errors + 4.1.x fallback when 3-arg call throws
    let drcCalls: unknown[][] = [];
    const pcbHarness = createMockEdaHarness({
      docInfo: { documentType: 3, uuid: "pcb-1", tabId: "t2" },
      pcbDrcFn: async (...args: unknown[]) => {
        drcCalls.push(args);
        if (args.length === 3) {
          throw new Error("4.1.x does not support 3rd arg");
        }
        return true;
      },
    });
    const pcbRuntime = createBridgeRuntime({ getEda: () => pcbHarness.eda });
    const pcbRes = await pcbRuntime.runLiveRuleCheck();
    assert.equal(drcCalls.length, 2);
    assert.deepEqual(drcCalls[0], [true, true, true]);
    assert.deepEqual(drcCalls[1], [true, true]);
    assert.deepEqual(pcbRes, { domain: "pcb", passed: true, violationCount: 0, samples: [] });

    // 3. PCB grouped tree array
    const pcbTreeHarness = createMockEdaHarness({
      docInfo: { documentType: 3, uuid: "pcb-2", tabId: "t3" },
      pcbDrcFn: async () => [
        { name: "Clearance", children: [{ rule: "DRC_CLR_1" }, { rule: "DRC_CLR_2" }] },
      ],
    });
    const treeRuntime = createBridgeRuntime({ getEda: () => pcbTreeHarness.eda });
    const treeRes = await treeRuntime.runLiveRuleCheck();
    assert.deepEqual(treeRes, {
      domain: "pcb",
      passed: false,
      violationCount: 2,
      samples: ["DRC_CLR_1", "DRC_CLR_2"],
    });

    // 4. Non-SCH/PCB document warns and returns null
    const homeHarness = createMockEdaHarness({ docInfo: { documentType: 0, uuid: "x", tabId: "t0" } });
    const homeRuntime = createBridgeRuntime({ getEda: () => homeHarness.eda });
    const homeRes = await homeRuntime.runLiveRuleCheck();
    assert.equal(homeRes, null);
    assert.ok(homeHarness.toasts.some((t) => t.level === "warn"));
  });
});

describe("structural parity & compiled bundle safety", () => {
  test("extension.json menus have unique IDs, match exports, and dist/index.js has zero ambient enum runtime refs", () => {
    const extRoot = path.resolve(process.cwd());
    const manifestPath = path.join(extRoot, "extension.json");
    const distPath = path.join(extRoot, "dist", "index.js");

    const manifest = JSON.parse(fs.readFileSync(manifestPath, "utf-8")) as {
      version: string;
      headerMenus: Record<
        string,
        Array<{ id: string; menuItems: Array<{ id: string; registerFn: string }> }>
      >;
    };

    const runtime = createBridgeRuntime() as unknown as Record<string, unknown>;
    const seenIds = new Set<string>();
    const registeredFns = new Set<string>();

    for (const env of ["home", "sch", "pcb"]) {
      const groups = manifest.headerMenus[env];
      assert.ok(Array.isArray(groups) && groups.length > 0, `Missing headerMenus.${env}`);
      for (const group of groups) {
        assert.ok(!seenIds.has(group.id), `Duplicate menu group id: ${group.id}`);
        seenIds.add(group.id);
        for (const item of group.menuItems) {
          assert.ok(!seenIds.has(item.id), `Duplicate menu item id: ${item.id}`);
          seenIds.add(item.id);
          registeredFns.add(item.registerFn);
          assert.equal(
            typeof runtime[item.registerFn],
            "function",
            `Missing runtime handler for registerFn=${item.registerFn}`,
          );
        }
      }
    }

    assert.equal(registeredFns.size, 12);

    assert.ok(fs.existsSync(distPath), `Built bundle missing: ${distPath}`);
    const bundleCode = fs.readFileSync(distPath, "utf-8");

    // Verify no ambient @jlceda/pro-api-types enum runtime references leaked into dist/index.js
    const ambientEnumPattern = /\b(?:ESYS_|EDMT_|ELIB_|ESCH_|EPCB_)[A-Za-z0-9_]+\b/g;
    const matches = bundleCode.match(ambientEnumPattern) ?? [];
    assert.deepEqual(
      matches,
      [],
      `Found forbidden ambient enum runtime reference(s) in dist/index.js: ${matches.join(", ")}`,
    );

    // Evaluate built IIFE bundle in vm sandbox and check all exported registerFns + backwards-compat fns
    const sandbox: Record<string, unknown> = {
      console,
      setTimeout,
      clearTimeout,
      URL,
      Blob: typeof Blob !== "undefined" ? Blob : undefined,
      btoa,
      Uint8Array,
      TextEncoder,
      TextDecoder,
    };
    sandbox.globalThis = sandbox;
    vm.runInNewContext(bundleCode, sandbox);
    const exported = sandbox.edaEsbuildExportName as Record<string, unknown>;
    assert.ok(exported && typeof exported === "object", "edaEsbuildExportName not exported");

    for (const fnName of [
      ...registeredFns,
      "activate",
      "callPythonRpc",
      "pollOnceReverseCommand",
      "serializeResult",
    ]) {
      assert.equal(
        typeof exported[fnName],
        "function",
        `Built bundle edaEsbuildExportName missing function ${fnName}`,
      );
    }
  });
});

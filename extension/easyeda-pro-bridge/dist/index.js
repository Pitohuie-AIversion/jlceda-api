"use strict";
var edaEsbuildExportName = (() => {
  var __defProp = Object.defineProperty;
  var __getOwnPropDesc = Object.getOwnPropertyDescriptor;
  var __getOwnPropNames = Object.getOwnPropertyNames;
  var __hasOwnProp = Object.prototype.hasOwnProperty;
  var __export = (target, all) => {
    for (var name in all)
      __defProp(target, name, { get: all[name], enumerable: true });
  };
  var __copyProps = (to, from, except, desc) => {
    if (from && typeof from === "object" || typeof from === "function") {
      for (let key of __getOwnPropNames(from))
        if (!__hasOwnProp.call(to, key) && key !== except)
          __defProp(to, key, { get: () => from[key], enumerable: !(desc = __getOwnPropDesc(from, key)) || desc.enumerable });
    }
    return to;
  };
  var __toCommonJS = (mod) => __copyProps(__defProp({}, "__esModule", { value: true }), mod);

  // src/index.ts
  var index_exports = {};
  __export(index_exports, {
    BRIDGE_STATUS_TOAST_ID: () => BRIDGE_STATUS_TOAST_ID,
    BridgeConfigStore: () => BridgeConfigStore,
    BridgeController: () => BridgeController,
    BridgeNotifier: () => BridgeNotifier,
    DEFAULT_BRIDGE_URL: () => DEFAULT_BRIDGE_URL,
    HttpStatusError: () => HttpStatusError,
    activate: () => activate,
    buildHeaders: () => buildHeaders,
    callPythonRpc: () => callPythonRpc2,
    checkBridgeHealth: () => checkBridgeHealth,
    computeBackoffMs: () => computeBackoffMs,
    configureBridgeUrl: () => configureBridgeUrl,
    configureToken: () => configureToken,
    createBridgeRuntime: () => createBridgeRuntime,
    inspectActiveContext: () => inspectActiveContext,
    pingBridge: () => pingBridge,
    pollOnceReverseCommand: () => pollOnceReverseCommand2,
    reconnectBridge: () => reconnectBridge,
    runLiveRuleCheck: () => runLiveRuleCheck,
    runRemoteManifestCheck: () => runRemoteManifestCheck,
    searchComponentLibrary: () => searchComponentLibrary,
    serializeResult: () => serializeResult,
    showBridgeStatus: () => showBridgeStatus,
    showPythonCatalogSummary: () => showPythonCatalogSummary,
    startReverseSync: () => startReverseSync,
    stopReverseSync: () => stopReverseSync
  });

  // src/types.ts
  function getDefaultEda() {
    if (typeof eda !== "undefined" && eda) {
      return eda;
    }
    return globalThis.eda;
  }
  function formatError(err) {
    return err instanceof Error ? err.message : String(err);
  }

  // src/config.ts
  var DEFAULT_BRIDGE_URL = "http://127.0.0.1:8765";
  var CONFIG_KEY_URL = "jlceda.bridge.url";
  var CONFIG_KEY_TOKEN = "jlceda.bridge.token";
  function normalizeBridgeUrl(raw) {
    if (typeof raw !== "string") {
      throw new Error("Bridge URL must be a string");
    }
    const trimmed = raw.trim();
    if (!trimmed || !/^https?:\/\//i.test(trimmed)) {
      throw new Error("Bridge URL must start with http:// or https://");
    }
    let parsed;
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
  function normalizeToken(raw) {
    if (typeof raw !== "string") {
      return void 0;
    }
    const trimmed = raw.trim();
    return trimmed.length > 0 ? trimmed : void 0;
  }
  function maskToken(token) {
    const normalized = normalizeToken(token);
    if (!normalized) {
      return "\u672A\u914D\u7F6E";
    }
    if (normalized.length <= 4) {
      return "****";
    }
    return `****${normalized.slice(-4)}`;
  }
  function getDefaultStorageFallback() {
    try {
      if (typeof localStorage !== "undefined" && localStorage) {
        return localStorage;
      }
    } catch {
    }
    return void 0;
  }
  var BridgeConfigStore = class {
    getEda;
    storageFallback;
    memoryCache = /* @__PURE__ */ new Map();
    fallbackOverrides = /* @__PURE__ */ new Set();
    constructor(deps = {}) {
      this.getEda = deps.getEda ?? getDefaultEda;
      this.storageFallback = deps.storageFallback ?? getDefaultStorageFallback();
    }
    getStoredValue(key) {
      if (!this.fallbackOverrides.has(key)) {
        const api = this.getEda();
        if (typeof api?.sys_Storage?.getExtensionUserConfig === "function") {
          try {
            const val = api.sys_Storage.getExtensionUserConfig(key);
            if (typeof val === "string") {
              return val;
            }
          } catch {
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
        }
      }
      return this.memoryCache.get(key);
    }
    async setStoredValue(key, value) {
      this.memoryCache.set(key, value);
      if (this.storageFallback) {
        try {
          this.storageFallback.setItem(key, value);
        } catch {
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
        }
      }
      this.fallbackOverrides.add(key);
    }
    async deleteStoredValue(key) {
      this.memoryCache.delete(key);
      if (this.storageFallback) {
        try {
          this.storageFallback.removeItem(key);
        } catch {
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
        }
      }
      this.fallbackOverrides.add(key);
    }
    load() {
      const rawUrl = this.getStoredValue(CONFIG_KEY_URL);
      let baseUrl = DEFAULT_BRIDGE_URL;
      if (rawUrl !== void 0) {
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
    async saveUrl(rawUrl) {
      const normalized = normalizeBridgeUrl(rawUrl);
      await this.setStoredValue(CONFIG_KEY_URL, normalized);
      return this.load();
    }
    async saveToken(rawToken) {
      const normalized = normalizeToken(rawToken);
      if (normalized) {
        await this.setStoredValue(CONFIG_KEY_TOKEN, normalized);
      } else {
        await this.deleteStoredValue(CONFIG_KEY_TOKEN);
      }
      return this.load();
    }
    async clearToken() {
      await this.deleteStoredValue(CONFIG_KEY_TOKEN);
      return this.load();
    }
    configureToken(notifier, onTokenUpdated) {
      const api = this.getEda();
      if (typeof api?.sys_Dialog?.showInputDialog !== "function") {
        notifier.notify(
          "\u5F53\u524D\u5BA2\u6237\u7AEF\u4E0D\u652F\u6301\u8F93\u5165\u5F39\u7A97 (eda.sys_Dialog.showInputDialog \u4E0D\u53EF\u7528)",
          "error",
          true
        );
        return;
      }
      const current = this.load();
      const statusHint = current.token ? `\u5F53\u524D\u5DF2\u914D\u7F6E\u4EE4\u724C: ${maskToken(current.token)}` : "\u5F53\u524D\u672A\u914D\u7F6E\u4EE4\u724C";
      api.sys_Dialog.showInputDialog(
        "\u8BF7\u8F93\u5165\u672C\u5730 jlceda \u670D\u52A1\u542F\u52A8\u65F6\u6307\u5B9A\u7684 Bearer Token\uFF08\u4E0E `jlceda serve --token` \u4E00\u81F4\uFF09\u3002",
        statusHint,
        "\u914D\u7F6E jlceda Bridge \u9274\u6743\u4EE4\u724C",
        "password",
        "",
        { placeholder: "\u8F93\u5165 Bearer Token\uFF08\u7559\u7A7A\u53EF\u9009\u62E9\u6E05\u9664\uFF09" },
        (value) => {
          void (async () => {
            try {
              if (value === void 0 || value === null) {
                notifier.notify("\u5DF2\u53D6\u6D88\u4EE4\u724C\u914D\u7F6E", "info");
                return;
              }
              if (typeof value !== "string") {
                notifier.notify("\u65E0\u6548\u7684\u4EE4\u724C\u8F93\u5165", "error", true);
                return;
              }
              const trimmed = value.trim();
              if (!trimmed) {
                if (!this.load().token) {
                  notifier.notify("\u5F53\u524D\u672A\u914D\u7F6E\u4EE4\u724C", "info");
                  return;
                }
                if (typeof api.sys_Dialog?.showConfirmationMessage === "function") {
                  api.sys_Dialog.showConfirmationMessage(
                    "\u8F93\u5165\u4E3A\u7A7A\uFF0C\u662F\u5426\u6E05\u9664\u5DF2\u4FDD\u5B58\u7684\u9274\u6743\u4EE4\u724C\uFF1F",
                    "\u6E05\u9664\u9274\u6743\u4EE4\u724C",
                    "\u786E\u8BA4\u6E05\u9664",
                    "\u53D6\u6D88",
                    (confirmed) => {
                      void (async () => {
                        try {
                          if (!confirmed) {
                            notifier.notify("\u5DF2\u53D6\u6D88\u6E05\u9664\u9274\u6743\u4EE4\u724C", "info");
                            return;
                          }
                          const next2 = await this.clearToken();
                          notifier.notify("\u5DF2\u6E05\u9664\u9274\u6743\u4EE4\u724C", "info");
                          await onTokenUpdated?.(next2);
                        } catch (err) {
                          notifier.notify(
                            `\u6E05\u9664\u9274\u6743\u4EE4\u724C\u5931\u8D25: ${formatError(err)}`,
                            "error",
                            true
                          );
                        }
                      })();
                    }
                  );
                } else {
                  const next2 = await this.clearToken();
                  notifier.notify("\u5DF2\u6E05\u9664\u9274\u6743\u4EE4\u724C", "info");
                  await onTokenUpdated?.(next2);
                }
                return;
              }
              const next = await this.saveToken(trimmed);
              notifier.notify(`\u9274\u6743\u4EE4\u724C\u5DF2\u66F4\u65B0 (${maskToken(next.token)})`, "success");
              await onTokenUpdated?.(next);
            } catch (err) {
              notifier.notify(`\u4FDD\u5B58\u9274\u6743\u4EE4\u724C\u5931\u8D25: ${formatError(err)}`, "error", true);
            }
          })();
        }
      );
    }
    configureBridgeUrl(notifier, onUrlUpdated) {
      const api = this.getEda();
      if (typeof api?.sys_Dialog?.showInputDialog !== "function") {
        notifier.notify(
          "\u5F53\u524D\u5BA2\u6237\u7AEF\u4E0D\u652F\u6301\u8F93\u5165\u5F39\u7A97 (eda.sys_Dialog.showInputDialog \u4E0D\u53EF\u7528)",
          "error",
          true
        );
        return;
      }
      const current = this.load();
      api.sys_Dialog.showInputDialog(
        "\u8BF7\u8F93\u5165\u672C\u5730 jlceda RPC \u670D\u52A1\u5730\u5740\uFF08\u4F8B\u5982 http://127.0.0.1:8765\uFF09\u3002",
        `\u5F53\u524D\u670D\u52A1\u5730\u5740: ${current.baseUrl}`,
        "\u914D\u7F6E jlceda Bridge \u670D\u52A1\u5730\u5740",
        "text",
        current.baseUrl,
        { placeholder: DEFAULT_BRIDGE_URL },
        (value) => {
          void (async () => {
            try {
              if (value === void 0 || value === null) {
                notifier.notify("\u5DF2\u53D6\u6D88\u670D\u52A1\u5730\u5740\u914D\u7F6E", "info");
                return;
              }
              const next = await this.saveUrl(String(value));
              notifier.notify(`Bridge \u670D\u52A1\u5730\u5740\u5DF2\u66F4\u65B0: ${next.baseUrl}`, "success");
              await onUrlUpdated?.(next);
            } catch (err) {
              notifier.notify(`Bridge \u670D\u52A1\u5730\u5740\u65E0\u6548: ${formatError(err)}`, "error", true);
            }
          })();
        }
      );
    }
  };

  // src/notifier.ts
  var BRIDGE_STATUS_TOAST_ID = "jlceda-bridge-status";
  function toLogType(level) {
    if (level === "success" || level === "info") {
      return "info";
    }
    if (level === "warn") {
      return "warn";
    }
    return "error";
  }
  function formatDelaySeconds(delayMs) {
    const sec = delayMs / 1e3;
    return Number.isInteger(sec) ? String(sec) : sec.toFixed(1);
  }
  var BridgeNotifier = class {
    getEda;
    constructor(deps = {}) {
      this.getEda = deps.getEda ?? getDefaultEda;
    }
    log(message, level = "info") {
      console.log(`[jlceda Bridge][${level}] ${message}`);
      const api = this.getEda();
      try {
        api?.sys_Log?.add?.(`[jlceda Bridge] ${message}`, toLogType(level));
      } catch {
      }
    }
    notify(message, level = "info", modalOnError = false, toastId, timerOverride) {
      this.log(message, level);
      const api = this.getEda();
      const timer = timerOverride !== void 0 ? timerOverride : level === "error" ? 6 : 4;
      const toastLevel = level;
      let shown = false;
      if (typeof api?.sys_Message?.showToastMessage === "function") {
        try {
          if (toastId !== void 0) {
            api.sys_Message.showToastMessage(
              message,
              toastLevel,
              timer,
              void 0,
              void 0,
              void 0,
              toastId
            );
          } else {
            api.sys_Message.showToastMessage(message, toastLevel, timer);
          }
          shown = true;
        } catch {
        }
      }
      if (!shown && typeof api?.sys_ToastMessage?.showMessage === "function") {
        try {
          api.sys_ToastMessage.showMessage(message, toastLevel, timer);
          shown = true;
        } catch {
        }
      }
      if ((!shown || modalOnError) && typeof api?.sys_Dialog?.showInformationMessage === "function") {
        try {
          api.sys_Dialog.showInformationMessage(message, "jlceda Bridge");
        } catch {
        }
      }
    }
    showInfoModal(content, title = "jlceda Bridge") {
      const api = this.getEda();
      if (typeof api?.sys_Dialog?.showInformationMessage === "function") {
        try {
          api.sys_Dialog.showInformationMessage(content, title);
          return;
        } catch {
        }
      }
      this.notify(content, "info");
    }
    closeStatusToast() {
      const api = this.getEda();
      if (typeof api?.sys_Message?.closeToastMessage === "function") {
        try {
          api.sys_Message.closeToastMessage(BRIDGE_STATUS_TOAST_ID);
        } catch {
        }
      }
    }
    notifyConnected(baseUrl, methodCount) {
      this.closeStatusToast();
      this.notify(
        `jlceda Bridge \u5DF2\u8FDE\u63A5 (${baseUrl}, ${methodCount} methods)`,
        "success",
        false,
        BRIDGE_STATUS_TOAST_ID,
        3
      );
    }
    notifyReconnecting(attempt, delayMs, errorMessage) {
      const secStr = formatDelaySeconds(delayMs);
      const msg = `jlceda Bridge \u8FDE\u63A5\u4E2D\u65AD\uFF0C\u5C06\u5728 ${secStr}s \u540E\u7B2C ${attempt} \u6B21\u91CD\u8FDE...`;
      if (attempt === 1 || attempt === 3 || attempt % 5 === 0) {
        const detail = errorMessage ? ` (${errorMessage})` : "";
        this.log(`${msg}${detail}`, "warn");
      }
      const api = this.getEda();
      if (attempt === 1) {
        if (typeof api?.sys_Message?.showToastMessage === "function") {
          try {
            api.sys_Message.showToastMessage(
              msg,
              "warn",
              0,
              void 0,
              void 0,
              void 0,
              BRIDGE_STATUS_TOAST_ID
            );
            return;
          } catch {
          }
        }
        if (typeof api?.sys_ToastMessage?.showMessage === "function") {
          try {
            api.sys_ToastMessage.showMessage(msg, "warn", 0);
          } catch {
          }
        }
        return;
      }
      if (typeof api?.sys_Message?.updateToastMessage === "function") {
        try {
          api.sys_Message.updateToastMessage(BRIDGE_STATUS_TOAST_ID, msg);
        } catch {
        }
      }
    }
    notifyAuthError(detail) {
      this.closeStatusToast();
      const detailSuffix = detail ? ` [${detail}]` : "";
      this.log(`\u9274\u6743\u5931\u8D25${detailSuffix}`, "error");
      const api = this.getEda();
      const msg = "jlceda Bridge \u9274\u6743\u5931\u8D25 (HTTP 401)\uFF1A\u8BF7\u901A\u8FC7\u83DC\u5355\u300CConfigure Bridge Token\u300D\u914D\u7F6E\u4EE4\u724C";
      if (typeof api?.sys_Message?.showToastMessage === "function") {
        try {
          api.sys_Message.showToastMessage(
            msg,
            "error",
            8,
            void 0,
            void 0,
            void 0,
            BRIDGE_STATUS_TOAST_ID
          );
          return;
        } catch {
        }
      }
      if (typeof api?.sys_ToastMessage?.showMessage === "function") {
        try {
          api.sys_ToastMessage.showMessage(msg, "error", 8);
        } catch {
        }
      }
    }
    notifyDisconnected(reason = "jlceda Bridge \u53CD\u5411\u540C\u6B65\u5DF2\u505C\u6B62") {
      this.closeStatusToast();
      this.notify(reason, "info", false, BRIDGE_STATUS_TOAST_ID, 3);
    }
  };

  // src/transport.ts
  var HttpStatusError = class extends Error {
    status;
    url;
    body;
    constructor(status, url, message, body) {
      super(message ?? `HTTP ${status} (${url})`);
      this.name = "HttpStatusError";
      this.status = status;
      this.url = url;
      this.body = body;
    }
  };
  function buildHeaders(token, jsonBody = false) {
    const headers = {};
    if (jsonBody) {
      headers["Content-Type"] = "application/json";
    }
    const cleanToken = typeof token === "string" ? token.trim() : "";
    if (cleanToken.length > 0) {
      headers["Authorization"] = `Bearer ${cleanToken}`;
    }
    return headers;
  }
  async function httpRequest(url, method, body, headers = {}, deps = {}) {
    const api = (deps.getEda ?? getDefaultEda)();
    const fetchFn = deps.fetchFn ?? (typeof fetch === "function" ? fetch : void 0);
    if (typeof api?.sys_ClientUrl?.request === "function") {
      try {
        const options = { headers };
        return await api.sys_ClientUrl.request(url, method, body, options);
      } catch (clientUrlErr) {
        if (fetchFn) {
          try {
            return await fetchFn(url, { method, headers, body });
          } catch {
            throw new Error(
              `sys_ClientUrl.request failed: ${formatError(clientUrlErr)} (\u8BF7\u5728\u6269\u5C55\u7BA1\u7406\u5668\u52FE\u9009\u300C\u5141\u8BB8\u5916\u90E8\u4EA4\u4E92\u300D)`
            );
          }
        }
        throw new Error(
          `sys_ClientUrl.request failed: ${formatError(clientUrlErr)} (\u8BF7\u5728\u6269\u5C55\u7BA1\u7406\u5668\u52FE\u9009\u300C\u5141\u8BB8\u5916\u90E8\u4EA4\u4E92\u300D)`
        );
      }
    }
    if (fetchFn) {
      return fetchFn(url, {
        method,
        headers,
        body
      });
    }
    throw new Error("Neither eda.sys_ClientUrl.request nor fetch is available");
  }
  async function callPythonRpc(method, params = {}, options = {}) {
    const baseUrl = (options.baseUrl ?? DEFAULT_BRIDGE_URL).replace(/\/+$/, "");
    const rpcUrl = `${baseUrl}/rpc`;
    const resp = await httpRequest(
      rpcUrl,
      "POST",
      JSON.stringify({
        jsonrpc: "2.0",
        id: (options.deps?.nowFn ?? Date.now)(),
        method,
        params
      }),
      buildHeaders(options.token, true),
      options.deps
    );
    if (!resp.ok) {
      throw new HttpStatusError(resp.status, rpcUrl, `jlceda RPC HTTP ${resp.status}`);
    }
    const payload = await resp.json();
    if (payload.error) {
      throw new Error(`jlceda RPC error ${payload.error.code}: ${payload.error.message}`);
    }
    return payload.result;
  }
  async function checkBridgeHealth(baseUrl = DEFAULT_BRIDGE_URL, token, deps = {}) {
    const cleanUrl = baseUrl.replace(/\/+$/, "");
    const healthUrl = `${cleanUrl}/health`;
    const healthResp = await httpRequest(
      healthUrl,
      "GET",
      void 0,
      buildHeaders(token, false),
      deps
    );
    if (!healthResp.ok) {
      throw new HttpStatusError(
        healthResp.status,
        healthUrl,
        `Health check failed: HTTP ${healthResp.status}`
      );
    }
    const health = await healthResp.json();
    if (!health || health.ok !== true) {
      throw new Error("Bridge /health returned ok !== true");
    }
    const version = await callPythonRpc(
      "sys.get_version",
      {},
      { baseUrl: cleanUrl, token, deps }
    );
    return { health, version: version ?? {} };
  }

  // src/canvas.ts
  var FORBIDDEN_PATH_PARTS = /* @__PURE__ */ new Set(["__proto__", "prototype", "constructor"]);
  function uint8ArrayToBase64(bytes) {
    const chunkSize = 8192;
    const chunks = [];
    for (let i = 0; i < bytes.length; i += chunkSize) {
      const slice = bytes.subarray(i, i + chunkSize);
      chunks.push(String.fromCharCode(...slice));
    }
    return btoa(chunks.join(""));
  }
  function isBlobLike(value) {
    if (typeof Blob !== "undefined" && value instanceof Blob) {
      return true;
    }
    return value !== null && typeof value === "object" && typeof value.arrayBuffer === "function";
  }
  async function serializeResult(value, seen = /* @__PURE__ */ new WeakSet()) {
    if (value === void 0 || value === null) {
      return null;
    }
    if (typeof value === "boolean" || typeof value === "number" || typeof value === "string") {
      return value;
    }
    if (typeof value === "bigint") {
      return value.toString();
    }
    if (typeof value === "function" || typeof value === "symbol") {
      return null;
    }
    if (value instanceof Date) {
      return value.toISOString();
    }
    if (isBlobLike(value)) {
      const buf = await value.arrayBuffer();
      const bytes = new Uint8Array(buf);
      const rawName = value.name;
      const rawType = value.type;
      const rawSize = value.size;
      return {
        __jlceda_file__: true,
        name: typeof rawName === "string" && rawName.length > 0 ? rawName : "export.bin",
        mimeType: typeof rawType === "string" && rawType.length > 0 ? rawType : "application/octet-stream",
        size: typeof rawSize === "number" ? rawSize : bytes.byteLength,
        base64: uint8ArrayToBase64(bytes)
      };
    }
    if (typeof value !== "object") {
      return value;
    }
    const obj = value;
    if (seen.has(obj)) {
      return null;
    }
    seen.add(obj);
    try {
      if (Array.isArray(value)) {
        const result = [];
        for (const item of value) {
          result.push(await serializeResult(item, seen));
        }
        return result;
      }
      const record = value;
      const out = {};
      for (const [key, propVal] of Object.entries(record)) {
        if (typeof propVal === "function" || typeof propVal === "symbol" || propVal === void 0) {
          continue;
        }
        out[key] = await serializeResult(propVal, seen);
      }
      if (typeof record.getSource === "function") {
        try {
          const src = record.getSource.call(record);
          if (src !== void 0) {
            const serializedSrc = await serializeResult(src, seen);
            if (out.source === void 0) {
              out.source = serializedSrc;
            }
            if (out.polygonSource === void 0) {
              out.polygonSource = serializedSrc;
            }
          }
        } catch {
        }
      }
      if (typeof record.getSourceStrictComplex === "function") {
        try {
          const complexSrc = record.getSourceStrictComplex.call(record);
          if (complexSrc !== void 0) {
            const serializedComplex = await serializeResult(complexSrc, seen);
            if (out.complexSource === void 0) {
              out.complexSource = serializedComplex;
            }
            if (out.source === void 0) {
              out.source = serializedComplex;
            }
            if (out.polygonSource === void 0) {
              out.polygonSource = serializedComplex;
            }
          }
        } catch {
        }
      }
      return out;
    } finally {
      seen.delete(obj);
    }
  }
  function resolveApiTarget(api, apiPath) {
    const parts = apiPath.split(".").filter(Boolean);
    if (parts.length < 2 || parts.some((p) => FORBIDDEN_PATH_PARTS.has(p))) {
      throw new Error(`Invalid api_path: ${apiPath}`);
    }
    let target = api;
    let parent = api;
    for (const part of parts) {
      if (target === null || typeof target !== "object") {
        throw new Error(`API path not found: ${apiPath}`);
      }
      parent = target;
      target = target[part];
    }
    if (typeof target !== "function") {
      throw new Error(`Target is not callable: ${apiPath}`);
    }
    return { parent, target };
  }
  function buildPolygonInstance(api, source, complex) {
    const mathPoly = api.pcb_MathPolygon;
    if (!mathPoly) {
      throw new Error("eda.pcb_MathPolygon is unavailable");
    }
    const builder = complex ? mathPoly.createComplexPolygon : mathPoly.createPolygon;
    if (typeof builder !== "function") {
      throw new Error(
        `eda.pcb_MathPolygon.${complex ? "createComplexPolygon" : "createPolygon"} is unavailable`
      );
    }
    const poly = complex ? mathPoly.createComplexPolygon(
      source
    ) : mathPoly.createPolygon(source);
    if (!poly) {
      throw new Error("Failed to construct polygon instance from polygon_source");
    }
    return poly;
  }
  function normalizeSearchItem(serialized, sysLibUuid) {
    if (serialized === null || typeof serialized !== "object" || Array.isArray(serialized)) {
      return null;
    }
    const item = { ...serialized };
    const existingLib = typeof item.libraryUuid === "string" ? item.libraryUuid.trim() : "";
    if (!existingLib && sysLibUuid) {
      item.libraryUuid = sysLibUuid;
    }
    if (item.name === void 0) {
      if (typeof item.displayTitle === "string" && item.displayTitle.length > 0) {
        item.name = item.displayTitle;
      } else if (typeof item.title === "string" && item.title.length > 0) {
        item.name = item.title;
      }
    }
    return item;
  }
  async function resolveSystemLibraryUuid(api) {
    try {
      const fn = api.lib_LibrariesList?.getSystemLibraryUuid;
      if (typeof fn !== "function") {
        return void 0;
      }
      const val = await fn.call(api.lib_LibrariesList);
      return typeof val === "string" && val.trim().length > 0 ? val.trim() : void 0;
    } catch {
      return void 0;
    }
  }
  async function executeSearchNativeLibrary(api, params) {
    if (!api) {
      return {
        ok: false,
        supported: false,
        fallback_recommended: true,
        error: "Global eda API object is unavailable",
        items: []
      };
    }
    const query = typeof params.query === "string" ? params.query.trim() : "";
    const lcscPart = typeof params.lcsc_part === "string" ? params.lcsc_part.trim() : "";
    const kind = typeof params.kind === "string" ? params.kind.trim().toLowerCase() : "device";
    const rawLimit = params.limit;
    const limit = typeof rawLimit === "number" && Number.isFinite(rawLimit) && rawLimit >= 1 ? Math.floor(rawLimit) : 10;
    if (kind !== "device" && kind !== "footprint" && kind !== "symbol") {
      return {
        ok: false,
        supported: false,
        fallback_recommended: true,
        error: `Unsupported library search kind: ${kind}`,
        items: []
      };
    }
    if (!query && !lcscPart) {
      return {
        ok: false,
        supported: false,
        fallback_recommended: true,
        error: "query or lcsc_part is required",
        items: []
      };
    }
    try {
      const sysLibUuid = await resolveSystemLibraryUuid(api);
      let rawItems = [];
      if (kind === "device") {
        if (lcscPart) {
          const getByLcsc = api.lib_Device?.getByLcscIds;
          if (typeof getByLcsc !== "function") {
            return {
              ok: false,
              supported: false,
              fallback_recommended: true,
              error: "eda.lib_Device.getByLcscIds is unavailable",
              items: []
            };
          }
          const res = await api.lib_Device.getByLcscIds(lcscPart, sysLibUuid);
          if (Array.isArray(res)) {
            rawItems = res;
          } else if (res !== null && res !== void 0) {
            rawItems = [res];
          }
        } else {
          let usedBatch = false;
          let batchError;
          const batchFn = api.lib_Device?.batchSearchDevices;
          if (limit <= 10 && typeof batchFn === "function") {
            const batchLimit = Math.max(1, Math.min(10, limit));
            try {
              const groups = await batchFn.call(api.lib_Device, {
                queries: [{ wd: query, limit: batchLimit }]
              });
              if (Array.isArray(groups)) {
                for (const grp of groups) {
                  if (grp && Array.isArray(grp.devices)) {
                    rawItems.push(...grp.devices);
                  }
                }
              }
              if (rawItems.length > 0) {
                usedBatch = true;
              }
            } catch (err) {
              batchError = formatError(err);
            }
          }
          if (!usedBatch) {
            const searchFn = api.lib_Device?.search;
            if (typeof searchFn !== "function") {
              return {
                ok: false,
                supported: false,
                fallback_recommended: true,
                error: batchError ?? "eda.lib_Device.search is unavailable",
                items: []
              };
            }
            const searchRes = await searchFn.call(
              api.lib_Device,
              query,
              sysLibUuid,
              void 0,
              void 0,
              limit,
              1
            );
            if (Array.isArray(searchRes)) {
              rawItems = searchRes;
            }
          }
        }
      } else if (kind === "footprint") {
        const searchFn = api.lib_Footprint?.search;
        if (typeof searchFn !== "function") {
          return {
            ok: false,
            supported: false,
            fallback_recommended: true,
            error: "eda.lib_Footprint.search is unavailable",
            items: []
          };
        }
        const res = await searchFn.call(
          api.lib_Footprint,
          query || lcscPart,
          sysLibUuid,
          void 0,
          limit,
          1
        );
        if (Array.isArray(res)) {
          rawItems = res;
        }
      } else {
        const searchFn = api.lib_Symbol?.search;
        if (typeof searchFn !== "function") {
          return {
            ok: false,
            supported: false,
            fallback_recommended: true,
            error: "eda.lib_Symbol.search is unavailable",
            items: []
          };
        }
        const res = await searchFn.call(
          api.lib_Symbol,
          query || lcscPart,
          sysLibUuid,
          void 0,
          void 0,
          limit,
          1
        );
        if (Array.isArray(res)) {
          rawItems = res;
        }
      }
      const items = [];
      for (const raw of rawItems) {
        if (items.length >= limit) {
          break;
        }
        const serialized = await serializeResult(raw);
        const normalized = normalizeSearchItem(serialized, sysLibUuid);
        if (normalized) {
          items.push(normalized);
        }
      }
      return { ok: true, supported: true, items };
    } catch (err) {
      return {
        ok: false,
        supported: false,
        fallback_recommended: true,
        error: formatError(err),
        items: []
      };
    }
  }
  function readPrimitiveState(prim, methodName, propName) {
    if (prim === null || typeof prim !== "object") {
      return void 0;
    }
    const rec = prim;
    const fn = rec[methodName];
    if (typeof fn === "function") {
      try {
        return fn.call(prim);
      } catch {
        return rec[propName];
      }
    }
    return rec[propName];
  }
  async function executePlaceNativeComponent(api, params) {
    if (!api) {
      return {
        placed: false,
        fallback_recommended: true,
        reason: "Global eda API object is unavailable"
      };
    }
    const domain = typeof params.domain === "string" ? params.domain.trim().toLowerCase() : "pcb";
    if (domain !== "sch" && domain !== "pcb") {
      return {
        placed: false,
        fallback_recommended: true,
        reason: `Unsupported domain: ${domain}`
      };
    }
    try {
      const getDocInfo = api.dmt_SelectControl?.getCurrentDocumentInfo;
      if (typeof getDocInfo !== "function") {
        return {
          placed: false,
          fallback_recommended: true,
          reason: "eda.dmt_SelectControl.getCurrentDocumentInfo is unavailable"
        };
      }
      const docInfo = await getDocInfo.call(api.dmt_SelectControl);
      const expectedDocType = domain === "sch" ? 1 : 3;
      if (!docInfo || docInfo.documentType !== expectedDocType) {
        return {
          placed: false,
          fallback_recommended: true,
          reason: "wrong_document_type",
          current_document_type: docInfo?.documentType ?? null
        };
      }
      const sysLibUuid = await resolveSystemLibraryUuid(api);
      let compRef = null;
      if (params.component !== null && params.component !== void 0 && typeof params.component === "object" && !Array.isArray(params.component)) {
        compRef = { ...params.component };
        if (!compRef.libraryUuid && sysLibUuid) {
          compRef.libraryUuid = sysLibUuid;
        }
      } else {
        const lcscPart = typeof params.lcsc_part === "string" ? params.lcsc_part.trim() : "";
        const query = typeof params.query === "string" ? params.query.trim() : "";
        if (!lcscPart && !query) {
          return {
            placed: false,
            fallback_recommended: true,
            reason: "component, lcsc_part, or query is required"
          };
        }
        const searchRes = await executeSearchNativeLibrary(api, {
          kind: "device",
          lcsc_part: lcscPart || void 0,
          query: query || void 0,
          limit: 1
        });
        if (!searchRes.ok || searchRes.items.length === 0) {
          return {
            placed: false,
            fallback_recommended: true,
            reason: searchRes.error ?? "Component not found in native library"
          };
        }
        compRef = { ...searchRes.items[0] };
        if (!compRef.libraryUuid && sysLibUuid) {
          compRef.libraryUuid = sysLibUuid;
        }
      }
      if (typeof compRef.uuid !== "string" || !compRef.uuid) {
        return {
          placed: false,
          fallback_recommended: true,
          reason: "Resolved component is missing uuid"
        };
      }
      const x = typeof params.x === "number" && Number.isFinite(params.x) ? params.x : 0;
      const y = typeof params.y === "number" && Number.isFinite(params.y) ? params.y : 0;
      const rotation = typeof params.rotation === "number" && Number.isFinite(params.rotation) ? params.rotation : 0;
      const designator = typeof params.designator === "string" ? params.designator : void 0;
      const value = typeof params.value === "string" ? params.value : void 0;
      let created;
      if (domain === "sch") {
        const createFn2 = api.sch_PrimitiveComponent?.create;
        if (typeof createFn2 !== "function") {
          return {
            placed: false,
            fallback_recommended: true,
            reason: "eda.sch_PrimitiveComponent.create is unavailable"
          };
        }
        created = await createFn2.call(
          api.sch_PrimitiveComponent,
          compRef,
          x,
          y,
          void 0,
          rotation,
          false,
          true,
          true
        );
        const primitiveId2 = readPrimitiveState(created, "getState_PrimitiveId", "primitiveId");
        if (typeof primitiveId2 !== "string" || !primitiveId2) {
          return {
            placed: false,
            fallback_recommended: true,
            reason: "sch_PrimitiveComponent.create returned empty result"
          };
        }
        if (designator !== void 0 || value !== void 0) {
          const patch = {};
          if (designator !== void 0) {
            patch.designator = designator;
          }
          if (value !== void 0) {
            patch.otherProperty = { Value: value };
          }
          if (typeof api.sch_PrimitiveComponent?.modify === "function") {
            await api.sch_PrimitiveComponent.modify(
              primitiveId2,
              patch
            );
          }
          if (typeof api.sch_PrimitiveComponent?.get === "function") {
            const refreshed = await api.sch_PrimitiveComponent.get(primitiveId2);
            if (refreshed) {
              created = refreshed;
            }
          }
        }
        const outDes2 = readPrimitiveState(created, "getState_Designator", "designator");
        const outName2 = readPrimitiveState(created, "getState_Name", "name");
        const outX2 = readPrimitiveState(created, "getState_X", "x");
        const outY2 = readPrimitiveState(created, "getState_Y", "y");
        return {
          placed: true,
          primitiveId: primitiveId2,
          designator: typeof outDes2 === "string" ? outDes2 : designator ?? null,
          name: typeof outName2 === "string" ? outName2 : typeof compRef.name === "string" ? compRef.name : null,
          x: typeof outX2 === "number" ? outX2 : x,
          y: typeof outY2 === "number" ? outY2 : y
        };
      }
      const createFn = api.pcb_PrimitiveComponent?.create;
      if (typeof createFn !== "function") {
        return {
          placed: false,
          fallback_recommended: true,
          reason: "eda.pcb_PrimitiveComponent.create is unavailable"
        };
      }
      const layer = typeof params.layer === "number" && Number.isFinite(params.layer) ? params.layer : 1;
      created = await createFn.call(
        api.pcb_PrimitiveComponent,
        compRef,
        layer,
        x,
        y,
        rotation,
        false
      );
      const primitiveId = readPrimitiveState(created, "getState_PrimitiveId", "primitiveId");
      if (typeof primitiveId !== "string" || !primitiveId) {
        return {
          placed: false,
          fallback_recommended: true,
          reason: "pcb_PrimitiveComponent.create returned empty result"
        };
      }
      if (designator !== void 0 || value !== void 0) {
        const patch = {};
        if (designator !== void 0) {
          patch.designator = designator;
        }
        if (value !== void 0) {
          patch.otherProperty = { Value: value };
        }
        if (typeof api.pcb_PrimitiveComponent?.modify === "function") {
          await api.pcb_PrimitiveComponent.modify(
            primitiveId,
            patch
          );
        }
        if (typeof api.pcb_PrimitiveComponent?.get === "function") {
          const refreshed = await api.pcb_PrimitiveComponent.get(primitiveId);
          if (refreshed) {
            created = refreshed;
          }
        }
      }
      const outDes = readPrimitiveState(created, "getState_Designator", "designator");
      const outName = readPrimitiveState(created, "getState_Name", "name");
      const outX = readPrimitiveState(created, "getState_X", "x");
      const outY = readPrimitiveState(created, "getState_Y", "y");
      return {
        placed: true,
        primitiveId,
        designator: typeof outDes === "string" ? outDes : designator ?? null,
        name: typeof outName === "string" ? outName : typeof compRef.name === "string" ? compRef.name : null,
        x: typeof outX === "number" ? outX : x,
        y: typeof outY === "number" ? outY : y
      };
    } catch (err) {
      return {
        placed: false,
        fallback_recommended: true,
        reason: formatError(err)
      };
    }
  }
  async function executeCanvasCommand(cmd, deps = {}, notifier) {
    const api = (deps.getEda ?? getDefaultEda)();
    const activeNotifier = notifier ?? new BridgeNotifier(deps);
    const params = cmd.params ?? {};
    switch (cmd.action) {
      case "ping":
        return { ok: true, client: "easyeda-pro", has_eda: Boolean(api) };
      case "toast": {
        const msg = String(params.message ?? "");
        activeNotifier.notify(msg, "success");
        return { shown: msg };
      }
      case "get_project_info": {
        if (!api?.dmt_Project?.getCurrentProjectInfo) {
          throw new Error("eda.dmt_Project.getCurrentProjectInfo is unavailable");
        }
        return serializeResult(await api.dmt_Project.getCurrentProjectInfo());
      }
      case "get_current_document": {
        if (!api?.dmt_SelectControl?.getCurrentDocumentInfo) {
          throw new Error("eda.dmt_SelectControl.getCurrentDocumentInfo is unavailable");
        }
        return serializeResult(await api.dmt_SelectControl.getCurrentDocumentInfo());
      }
      case "get_selected": {
        const domain = String(params.domain ?? "pcb").toLowerCase();
        if (domain === "sch" && api?.sch_SelectControl?.getAllSelectedPrimitives) {
          return serializeResult(await api.sch_SelectControl.getAllSelectedPrimitives());
        }
        if (domain === "pcb" && api?.pcb_SelectControl?.getAllSelectedPrimitives) {
          return serializeResult(await api.pcb_SelectControl.getAllSelectedPrimitives());
        }
        throw new Error(`Selection API unavailable for domain: ${domain}`);
      }
      case "invoke_api": {
        if (!api) {
          throw new Error("Global eda API object is unavailable");
        }
        const apiPath = String(params.api_path ?? "");
        const { parent, target } = resolveApiTarget(api, apiPath);
        const args = Array.isArray(params.args) ? params.args : [];
        return serializeResult(await target.apply(parent, args));
      }
      case "create_polygon_primitive": {
        if (!api) {
          throw new Error("Global eda API object is unavailable");
        }
        const apiPath = String(params.api_path ?? "");
        const { parent, target } = resolveApiTarget(api, apiPath);
        if (!Array.isArray(params.polygon_source)) {
          throw new Error("polygon_source must be an array");
        }
        const poly = buildPolygonInstance(api, params.polygon_source, Boolean(params.complex));
        const argsBefore = Array.isArray(params.args_before) ? params.args_before : [];
        const argsAfter = Array.isArray(params.args_after) ? params.args_after : [];
        return serializeResult(await target.apply(parent, [...argsBefore, poly, ...argsAfter]));
      }
      case "modify_polygon_primitive": {
        if (!api) {
          throw new Error("Global eda API object is unavailable");
        }
        const apiPath = String(params.api_path ?? "");
        const { parent, target } = resolveApiTarget(api, apiPath);
        const primitiveId = String(params.primitive_id ?? "");
        if (!primitiveId) {
          throw new Error("primitive_id is required");
        }
        const rawProperty = params.property;
        const merged = rawProperty !== null && typeof rawProperty === "object" && !Array.isArray(rawProperty) ? { ...rawProperty } : {};
        if (params.polygon_source !== void 0) {
          if (!Array.isArray(params.polygon_source)) {
            throw new Error("polygon_source must be an array");
          }
          const poly = buildPolygonInstance(api, params.polygon_source, Boolean(params.complex));
          const fieldName = typeof params.polygon_field === "string" && params.polygon_field.length > 0 ? params.polygon_field : "polygon";
          merged[fieldName] = poly;
        }
        return serializeResult(await target.apply(parent, [primitiveId, merged]));
      }
      case "export_file": {
        if (!api) {
          throw new Error("Global eda API object is unavailable");
        }
        const apiPath = String(params.api_path ?? "");
        const { parent, target } = resolveApiTarget(api, apiPath);
        const args = Array.isArray(params.args) ? params.args : [];
        const file = await target.apply(parent, args);
        if (file === void 0 || file === null) {
          throw new Error("Export returned empty result");
        }
        return serializeResult(file);
      }
      case "search_native_library": {
        return executeSearchNativeLibrary(api, params);
      }
      case "place_native_component": {
        return executePlaceNativeComponent(api, params);
      }
      case "batch": {
        if (!Array.isArray(params.commands)) {
          throw new Error("batch commands must be an array");
        }
        const stopOnError = params.stop_on_error !== void 0 ? Boolean(params.stop_on_error) : true;
        for (const item of params.commands) {
          if (item === null || typeof item !== "object" || typeof item.action !== "string" || !item.action) {
            throw new Error("Each batch command must have a non-empty string action");
          }
          if (item.action === "batch") {
            throw new Error("Nested batch commands are not allowed");
          }
        }
        const results = [];
        for (let i = 0; i < params.commands.length; i += 1) {
          const sub = params.commands[i];
          const subCmd = {
            id: `${cmd.id}:${i}`,
            action: sub.action,
            params: sub.params !== null && typeof sub.params === "object" && !Array.isArray(sub.params) ? sub.params : {}
          };
          try {
            const subResult = await executeCanvasCommand(subCmd, deps, activeNotifier);
            results.push({ ok: true, result: subResult });
          } catch (err) {
            results.push({ ok: false, error: formatError(err) });
            if (stopOnError) {
              break;
            }
          }
        }
        return { results };
      }
      default:
        throw new Error(`Unsupported canvas action: ${cmd.action}`);
    }
  }
  async function pollOnceReverseCommand(baseUrl = DEFAULT_BRIDGE_URL, token, waitSeconds = 1, deps = {}, notifier) {
    const cleanUrl = baseUrl.replace(/\/+$/, "");
    const pollUrl = `${cleanUrl}/canvas/poll?wait=${encodeURIComponent(String(waitSeconds))}`;
    const resp = await httpRequest(pollUrl, "GET", void 0, buildHeaders(token, false), deps);
    if (resp.status === 204) {
      return false;
    }
    if (!resp.ok) {
      throw new HttpStatusError(resp.status, pollUrl, `Canvas poll failed: HTTP ${resp.status}`);
    }
    const cmd = await resp.json();
    let resultPayload;
    try {
      const result = await executeCanvasCommand(cmd, deps, notifier);
      resultPayload = { id: cmd.id, ok: true, result };
    } catch (err) {
      resultPayload = {
        id: cmd.id,
        ok: false,
        error: formatError(err)
      };
    }
    const resultUrl = `${cleanUrl}/canvas/result`;
    const resultResp = await httpRequest(
      resultUrl,
      "POST",
      JSON.stringify(resultPayload),
      buildHeaders(token, true),
      deps
    );
    if (!resultResp.ok) {
      if (resultResp.status === 401 || resultResp.status === 403) {
        throw new HttpStatusError(
          resultResp.status,
          resultUrl,
          `Canvas result unauthorized: HTTP ${resultResp.status}`
        );
      }
      if (resultResp.status === 404) {
        const warnMsg = `Canvas result expired or unknown command id (${cmd.id}): HTTP 404`;
        if (notifier) {
          notifier.log(warnMsg, "warn");
        } else {
          console.warn(`[jlceda Bridge][warn] ${warnMsg}`);
        }
        return true;
      }
      throw new HttpStatusError(
        resultResp.status,
        resultUrl,
        `Canvas result failed: HTTP ${resultResp.status}`
      );
    }
    return true;
  }

  // src/controller.ts
  var EXTENSION_VERSION = "0.1.5";
  function computeBackoffMs(attempt, options = {}) {
    const baseDelayMs = options.baseDelayMs ?? 1e3;
    const maxDelayMs = options.maxDelayMs ?? 3e4;
    const multiplier = options.multiplier ?? 2;
    const exponent = Math.max(0, attempt - 1);
    return Math.min(maxDelayMs, Math.round(baseDelayMs * multiplier ** exponent));
  }
  function isAuthHttpError(err) {
    return err instanceof HttpStatusError && (err.status === 401 || err.status === 403);
  }
  var BridgeController = class {
    configStore;
    notifier;
    deps;
    reconnectOptions;
    setTimeoutFn;
    clearTimeoutFn;
    nowFn;
    state = "disconnected";
    reverseSyncRunning = false;
    pausedOnAuthError = false;
    pendingRestartSync = false;
    syncSessionId = 0;
    retryAttempt = 0;
    nextRetryDelayMs = null;
    lastConnectedAt = null;
    lastError = null;
    lastHealth = null;
    pendingTimerHandle = null;
    pendingTimerResolve = null;
    activeConfig;
    constructor(configStore, notifier, deps = {}, reconnectOptions = {}) {
      this.configStore = configStore;
      this.notifier = notifier;
      this.deps = deps;
      this.reconnectOptions = reconnectOptions;
      this.setTimeoutFn = deps.setTimeoutFn ?? ((fn, ms) => globalThis.setTimeout(fn, ms));
      this.clearTimeoutFn = deps.clearTimeoutFn ?? ((handle) => globalThis.clearTimeout(handle));
      this.nowFn = deps.nowFn ?? Date.now;
      this.activeConfig = this.configStore.load();
    }
    resolveEffectiveConfig(overrideUrl, overrideToken) {
      const stored = this.configStore.load();
      const baseUrl = typeof overrideUrl === "string" && /^https?:\/\//i.test(overrideUrl.trim()) ? overrideUrl.trim().replace(/\/+$/, "") : stored.baseUrl;
      const token = overrideToken !== void 0 ? normalizeToken(overrideToken) : stored.token;
      return { baseUrl, token };
    }
    getSnapshot() {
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
        lastHealth: this.lastHealth
      };
    }
    cancelPendingBackoff() {
      if (this.pendingTimerHandle !== null) {
        try {
          this.clearTimeoutFn(this.pendingTimerHandle);
        } catch {
        }
        this.pendingTimerHandle = null;
      }
      if (this.pendingTimerResolve !== null) {
        const resolve = this.pendingTimerResolve;
        this.pendingTimerResolve = null;
        resolve(false);
      }
    }
    waitCancellable(delayMs, sessionId) {
      if (!this.reverseSyncRunning || sessionId !== this.syncSessionId) {
        return Promise.resolve(false);
      }
      this.cancelPendingBackoff();
      return new Promise((resolve) => {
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
    transitionToConnected(health) {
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
          this.lastHealth?.methods?.length ?? 0
        );
      }
    }
    transitionToAuthError(err, pauseSync = true) {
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
    async ping(overrideUrl, overrideToken, options = {}) {
      const hasOverride = overrideUrl !== void 0 || overrideToken !== void 0;
      const target = this.resolveEffectiveConfig(overrideUrl, overrideToken);
      if (!hasOverride) {
        this.activeConfig = target;
      }
      const sessionAtStart = this.syncSessionId;
      if (!options.silent) {
        this.notifier.notify("\u6B63\u5728\u68C0\u6D4B\u672C\u5730 jlceda RPC \u670D\u52A1...", "info");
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
              "jlceda Bridge \u9274\u6743\u5931\u8D25 (HTTP 401)\uFF1A\u8BF7\u901A\u8FC7\u83DC\u5355\u300CConfigure Bridge Token\u300D\u914D\u7F6E\u6B63\u786E\u7684 Bearer Token",
              "error",
              true
            );
          } else {
            this.notifier.notify(`\u8FDE\u63A5\u672C\u5730 RPC \u5931\u8D25: ${formatError(err)}`, "error", true);
          }
        }
        throw err;
      }
    }
    startReverseSync(overrideUrl, overrideToken) {
      const nextConfig = this.resolveEffectiveConfig(overrideUrl, overrideToken);
      if (this.reverseSyncRunning) {
        const sameTarget = nextConfig.baseUrl === this.activeConfig.baseUrl && nextConfig.token === this.activeConfig.token;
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
    async runSyncLoop(sessionId) {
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
    stopReverseSync() {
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
        wasRunning ? "jlceda Bridge \u53CD\u5411\u540C\u6B65\u5DF2\u505C\u6B62" : "jlceda Bridge \u53CD\u5411\u540C\u6B65\u672A\u8FD0\u884C"
      );
    }
    async reconnectNow() {
      this.pendingRestartSync = this.pendingRestartSync || this.reverseSyncRunning || this.pausedOnAuthError;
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
          this.deps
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
        this.notifier.notify(`\u91CD\u8FDE\u5931\u8D25: ${this.lastError}`, "error", true);
        if (shouldRestartSync) {
          this.startReverseSync();
        }
        return null;
      }
    }
    async handleConfigUpdated(nextConfig) {
      this.activeConfig = nextConfig;
      if (this.state === "auth_error" || this.reverseSyncRunning || this.pausedOnAuthError || this.pendingRestartSync) {
        await this.reconnectNow();
        return;
      }
      await this.ping(void 0, void 0, { silent: true }).catch(() => void 0);
    }
    async activate() {
      this.activeConfig = this.configStore.load();
      this.notifier.notify(`jlceda Python RPC Bridge v${EXTENSION_VERSION} loaded`, "info");
      await this.ping(void 0, void 0, { silent: true }).catch(() => void 0);
    }
  };

  // src/index.ts
  function describeDocumentType(docType) {
    switch (docType) {
      case 1:
        return "\u539F\u7406\u56FE\u9875 (SCH)";
      case 3:
        return "PCB \u753B\u5E03 (PCB)";
      case 2:
        return "\u5143\u4EF6\u7B26\u53F7 (Symbol)";
      case 0:
        return "\u7A7A\u767D\u9875";
      case -1:
        return "\u5F00\u59CB\u9875";
      default:
        return docType !== void 0 ? `\u7C7B\u578B ${docType}` : "\u672A\u77E5";
    }
  }
  function collectDrcItems(nodes, samples) {
    let count = 0;
    for (const node of nodes) {
      if (node === null || node === void 0) {
        continue;
      }
      if (Array.isArray(node)) {
        count += collectDrcItems(node, samples);
        continue;
      }
      if (typeof node === "object") {
        const record = node;
        const nested = Array.isArray(record.children) && record.children || Array.isArray(record.errors) && record.errors || Array.isArray(record.items) && record.items || Array.isArray(record.list) && record.list || null;
        if (nested && typeof record.rule !== "string") {
          count += collectDrcItems(nested, samples);
          continue;
        }
        count += 1;
        if (samples.length < 5) {
          const label = typeof record.rule === "string" && record.rule || typeof record.message === "string" && record.message || typeof record.name === "string" && record.name || typeof record.type === "string" && record.type || JSON.stringify(record);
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
  function summarizeDrcResult(raw) {
    if (typeof raw === "boolean") {
      return { passed: raw, violationCount: raw ? 0 : 1, samples: [] };
    }
    if (Array.isArray(raw)) {
      const samples = [];
      const violationCount = collectDrcItems(raw, samples);
      return {
        passed: violationCount === 0,
        violationCount,
        samples
      };
    }
    return {
      passed: Boolean(raw),
      violationCount: raw ? 0 : 1,
      samples: []
    };
  }
  async function invokeDrcCheck(drcApi) {
    try {
      return await drcApi.check(true, true, true);
    } catch {
      const legacyCheck = drcApi.check;
      return legacyCheck.call(drcApi, true, true);
    }
  }
  function createBridgeRuntime(deps = {}, reconnectOptions = {}) {
    const configStore = new BridgeConfigStore(deps);
    const notifier = new BridgeNotifier(deps);
    const controller = new BridgeController(
      configStore,
      notifier,
      deps,
      reconnectOptions
    );
    const getEda = deps.getEda ?? getDefaultEda;
    const callPythonRpcScoped = (method, params = {}, options = {}) => {
      const resolved = controller.resolveEffectiveConfig(options.baseUrl, options.token);
      return callPythonRpc(method, params, {
        baseUrl: resolved.baseUrl,
        token: resolved.token,
        deps
      });
    };
    const pollOnceScoped = (baseUrl, token, waitSeconds = 1) => {
      const resolved = controller.resolveEffectiveConfig(baseUrl, token);
      return pollOnceReverseCommand(
        resolved.baseUrl,
        resolved.token,
        waitSeconds,
        deps,
        notifier
      );
    };
    const activate2 = () => controller.activate();
    const pingBridge2 = (baseUrl, token) => controller.ping(baseUrl, token);
    const showBridgeStatus2 = () => {
      const snap = controller.getSnapshot();
      const lines = [
        `\u8FDE\u63A5\u72B6\u6001: ${snap.state}`,
        `\u670D\u52A1\u5730\u5740: ${snap.baseUrl}`,
        `\u9274\u6743\u4EE4\u724C: ${snap.hasToken ? `\u5DF2\u914D\u7F6E (${snap.maskedToken})` : "\u672A\u914D\u7F6E"}`,
        `\u53CD\u5411\u753B\u5E03\u540C\u6B65: ${snap.reverseSyncRunning ? "\u8FD0\u884C\u4E2D" : "\u5DF2\u505C\u6B62"}`,
        `\u91CD\u8FDE\u6B21\u6570: ${snap.retryAttempt}${snap.nextRetryDelayMs !== null ? ` (\u4E0B\u6B21\u7B49\u5F85 ${snap.nextRetryDelayMs}ms)` : ""}`,
        `\u6700\u8FD1\u8FDE\u63A5: ${snap.lastConnectedAt !== null ? new Date(snap.lastConnectedAt).toISOString() : "\u6682\u65E0"}`,
        `\u5DF2\u6CE8\u518C RPC \u65B9\u6CD5\u6570: ${snap.lastHealth?.methods?.length ?? "\u672A\u77E5"}`,
        `\u6700\u8FD1\u9519\u8BEF: ${snap.lastError ?? "\u65E0"}`
      ];
      notifier.showInfoModal(lines.join("\n"), "jlceda Bridge \u8FDE\u63A5\u72B6\u6001");
      return snap;
    };
    const reconnectBridge2 = () => controller.reconnectNow();
    const configureToken2 = () => {
      configStore.configureToken(
        notifier,
        (next) => controller.handleConfigUpdated(next)
      );
    };
    const configureBridgeUrl2 = () => {
      configStore.configureBridgeUrl(
        notifier,
        (next) => controller.handleConfigUpdated(next)
      );
    };
    const startReverseSync2 = (baseUrl, token) => {
      controller.startReverseSync(baseUrl, token);
    };
    const stopReverseSync2 = () => {
      controller.stopReverseSync();
    };
    const runRemoteManifestCheck2 = async (baseUrl, token) => {
      const effective = controller.resolveEffectiveConfig(baseUrl, token);
      notifier.notify("\u6B63\u5728\u901A\u8FC7 Python \u6838\u9A8C\u63A5\u53E3\u6E05\u5355...", "info");
      try {
        const result = await callPythonRpc(
          "eda.verify_manifest",
          { strict: true },
          { baseUrl: effective.baseUrl, token: effective.token, deps }
        );
        const verified = String(result.verified_entries ?? "?");
        const total = String(result.total_entries ?? "?");
        const ok = Boolean(result.ok);
        notifier.notify(
          `jlceda manifest: ${ok ? "PASSED" : "FAILED"} (${verified}/${total})`,
          ok ? "success" : "error",
          true
        );
        return result;
      } catch (err) {
        notifier.notify(`\u8FDC\u7AEF\u6838\u9A8C\u5931\u8D25: ${formatError(err)}`, "error", true);
        throw err;
      }
    };
    const inspectActiveContext2 = async () => {
      const api = getEda();
      let projectInfo;
      let projectError = null;
      try {
        projectInfo = await api?.dmt_Project?.getCurrentProjectInfo?.();
      } catch (err) {
        projectError = formatError(err);
      }
      let docInfo;
      let docError = null;
      try {
        docInfo = await api?.dmt_SelectControl?.getCurrentDocumentInfo?.();
      } catch (err) {
        docError = formatError(err);
      }
      let selectionCount = null;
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
          selectionNote = "N/A (\u975E\u539F\u7406\u56FE/PCB\u753B\u5E03)";
        }
      } catch (err) {
        selectionNote = `\u8BFB\u53D6\u5931\u8D25: ${formatError(err)}`;
      }
      let pythonVersion = null;
      let pythonNote = "\u672A\u8FDE\u63A5 / \u4E0D\u53EF\u8FBE";
      try {
        const cfg = configStore.load();
        pythonVersion = await callPythonRpc(
          "sys.get_version",
          {},
          { baseUrl: cfg.baseUrl, token: cfg.token, deps }
        );
        pythonNote = JSON.stringify(pythonVersion);
      } catch (err) {
        pythonNote = `\u672A\u8FDE\u63A5 (${formatError(err)})`;
      }
      const projectLabel = projectInfo ? `${projectInfo.friendlyName || projectInfo.name} (uuid=${projectInfo.uuid}, docs=${Array.isArray(projectInfo.data) ? projectInfo.data.length : 0})` : projectError ? `\u8BFB\u53D6\u5931\u8D25 (${projectError})` : "\u672A\u6253\u5F00\u5DE5\u7A0B";
      const docLabel = docInfo ? `${describeDocumentType(docInfo.documentType)} | uuid=${docInfo.uuid} | tabId=${docInfo.tabId}${docInfo.parentProjectUuid ? ` | project=${docInfo.parentProjectUuid}` : ""}` : docError ? `\u8BFB\u53D6\u5931\u8D25 (${docError})` : "\u65E0\u6FC0\u6D3B\u6587\u6863";
      const summary = [
        `\u5DE5\u7A0B: ${projectLabel}`,
        `\u5F53\u524D\u6587\u6863: ${docLabel}`,
        `\u9009\u4E2D\u56FE\u5143\u6570: ${selectionNote}`,
        `Python \u670D\u52A1\u7248\u672C: ${pythonNote}`
      ].join("\n");
      notifier.showInfoModal(summary, "\u5F53\u524D\u5DE5\u7A0B\u4E0E\u753B\u5E03\u4E0A\u4E0B\u6587");
      return {
        project: projectInfo ?? null,
        document: docInfo ?? null,
        selectionCount,
        pythonVersion
      };
    };
    const searchComponentLibrary2 = () => {
      const api = getEda();
      if (typeof api?.sys_Dialog?.showInputDialog !== "function") {
        notifier.notify(
          "\u5F53\u524D\u5BA2\u6237\u7AEF\u4E0D\u652F\u6301\u8F93\u5165\u5F39\u7A97 (eda.sys_Dialog.showInputDialog \u4E0D\u53EF\u7528)",
          "error",
          true
        );
        return;
      }
      api.sys_Dialog.showInputDialog(
        "\u8BF7\u8F93\u5165\u8981\u68C0\u7D22\u7684\u5668\u4EF6\u540D\u79F0\u3001\u578B\u53F7 (MPN) \u6216\u7ACB\u521B\u7F16\u53F7 (LCSC Part)\u3002",
        "\u4F8B\u5982: LM358\u3001C25804\u30010603",
        "\u641C\u7D22 jlceda \u5668\u4EF6\u5E93",
        "text",
        "",
        { placeholder: "\u8F93\u5165\u641C\u7D22\u5173\u952E\u8BCD..." },
        (value) => {
          void (async () => {
            try {
              if (value === void 0 || value === null) {
                notifier.notify("\u5DF2\u53D6\u6D88\u5668\u4EF6\u641C\u7D22", "info");
                return;
              }
              const keyword = String(value).trim();
              if (!keyword) {
                notifier.notify("\u8BF7\u8F93\u5165\u975E\u7A7A\u5668\u4EF6\u641C\u7D22\u5173\u952E\u8BCD", "warn");
                return;
              }
              const cfg = configStore.load();
              const devices = await callPythonRpc(
                "lib.search",
                { query: keyword, limit: 15 },
                { baseUrl: cfg.baseUrl, token: cfg.token, deps }
              );
              if (!Array.isArray(devices) || devices.length === 0) {
                notifier.showInfoModal(
                  `\u672A\u627E\u5230\u5339\u914D\u5668\u4EF6: "${keyword}"`,
                  "jlceda \u5668\u4EF6\u5E93\u641C\u7D22"
                );
                return;
              }
              const lines = devices.map((dev, index) => {
                const name = dev.name ?? "Unnamed";
                const cls = dev.classification ?? "OTHER";
                const part = dev.lcsc_part ?? dev.mpn ?? "-";
                const fp = dev.footprint_uuid ?? "\u65E0\u5C01\u88C5";
                const pinCount = Object.keys(dev.pin_map ?? {}).length;
                return `${index + 1}. ${name} [${cls}] | \u6599\u53F7/MPN: ${part} | \u5C01\u88C5: ${fp} | ${pinCount} pins`;
              });
              notifier.showInfoModal(
                lines.join("\n"),
                `jlceda \u5668\u4EF6\u5E93\u641C\u7D22 (${devices.length} \u6761)`
              );
            } catch (err) {
              notifier.notify(`\u5668\u4EF6\u5E93\u641C\u7D22\u5931\u8D25: ${formatError(err)}`, "error", true);
            }
          })();
        }
      );
    };
    const runLiveRuleCheck2 = async () => {
      const api = getEda();
      let docInfo;
      try {
        docInfo = await api?.dmt_SelectControl?.getCurrentDocumentInfo?.();
      } catch (err) {
        notifier.notify(`\u83B7\u53D6\u5F53\u524D\u6587\u6863\u4FE1\u606F\u5931\u8D25: ${formatError(err)}`, "error", true);
        return null;
      }
      if (docInfo?.documentType === 1) {
        if (typeof api?.sch_Drc?.check !== "function") {
          notifier.notify("eda.sch_Drc.check \u5728\u5F53\u524D\u5BA2\u6237\u7AEF\u4E0D\u53EF\u7528", "error", true);
          return null;
        }
        try {
          const raw = await invokeDrcCheck(api.sch_Drc);
          const summary = summarizeDrcResult(raw);
          const lines = [
            `\u68C0\u67E5\u7C7B\u578B: \u539F\u7406\u56FE ERC/DRC`,
            `\u68C0\u67E5\u7ED3\u8BBA: ${summary.passed ? "\u901A\u8FC7 (PASSED)" : "\u672A\u901A\u8FC7 (FAILED)"}`,
            `\u8FDD\u89C4\u6570\u91CF: ${summary.violationCount}`
          ];
          if (summary.samples.length > 0) {
            lines.push(`\u793A\u4F8B\u89C4\u5219:
- ${summary.samples.join("\n- ")}`);
          }
          notifier.notify(
            `\u539F\u7406\u56FE\u68C0\u67E5${summary.passed ? "\u901A\u8FC7" : `\u53D1\u73B0 ${summary.violationCount} \u9879\u95EE\u9898`}`,
            summary.passed ? "success" : "warn"
          );
          notifier.showInfoModal(lines.join("\n"), "\u539F\u7406\u56FE DRC/ERC \u7ED3\u679C");
          return { domain: "sch", ...summary };
        } catch (err) {
          notifier.notify(`\u539F\u7406\u56FE DRC/ERC \u6267\u884C\u5931\u8D25: ${formatError(err)}`, "error", true);
          throw err;
        }
      }
      if (docInfo?.documentType === 3) {
        if (typeof api?.pcb_Drc?.check !== "function") {
          notifier.notify("eda.pcb_Drc.check \u5728\u5F53\u524D\u5BA2\u6237\u7AEF\u4E0D\u53EF\u7528", "error", true);
          return null;
        }
        try {
          const raw = await invokeDrcCheck(api.pcb_Drc);
          const summary = summarizeDrcResult(raw);
          const lines = [
            `\u68C0\u67E5\u7C7B\u578B: PCB DRC`,
            `\u68C0\u67E5\u7ED3\u8BBA: ${summary.passed ? "\u901A\u8FC7 (PASSED)" : "\u672A\u901A\u8FC7 (FAILED)"}`,
            `\u8FDD\u89C4\u6570\u91CF: ${summary.violationCount}`
          ];
          if (summary.samples.length > 0) {
            lines.push(`\u793A\u4F8B\u89C4\u5219:
- ${summary.samples.join("\n- ")}`);
          }
          notifier.notify(
            `PCB DRC ${summary.passed ? "\u901A\u8FC7" : `\u53D1\u73B0 ${summary.violationCount} \u9879\u95EE\u9898`}`,
            summary.passed ? "success" : "warn"
          );
          notifier.showInfoModal(lines.join("\n"), "PCB DRC \u7ED3\u679C");
          return { domain: "pcb", ...summary };
        } catch (err) {
          notifier.notify(`PCB DRC \u6267\u884C\u5931\u8D25: ${formatError(err)}`, "error", true);
          throw err;
        }
      }
      notifier.notify("\u8BF7\u5148\u6253\u5F00\u539F\u7406\u56FE\u6216 PCB \u753B\u5E03\u540E\u518D\u6267\u884C DRC / ERC \u68C0\u67E5", "warn", true);
      return null;
    };
    const showPythonCatalogSummary2 = async () => {
      const cfg = configStore.load();
      try {
        const entries = await callPythonRpc(
          "eda.catalog",
          {},
          { baseUrl: cfg.baseUrl, token: cfg.token, deps }
        );
        const list = Array.isArray(entries) ? entries : [];
        const domainCounts = {};
        for (const entry of list) {
          const domain = typeof entry.domain === "string" && entry.domain.length > 0 ? entry.domain : typeof entry.name === "string" && entry.name.includes("_") ? entry.name.split("_")[0] : "other";
          domainCounts[domain] = (domainCounts[domain] ?? 0) + 1;
        }
        const lines = Object.entries(domainCounts).sort(([a], [b]) => a.localeCompare(b)).map(([domain, count]) => `- ${domain}: ${count} \u4E2A\u63A5\u53E3`);
        lines.push(`\u603B\u8BA1: ${list.length} \u4E2A\u63A5\u53E3`);
        notifier.showInfoModal(lines.join("\n"), "jlceda Python \u63A5\u53E3\u76EE\u5F55\u6458\u8981");
        return { total: list.length, domains: domainCounts };
      } catch (err) {
        notifier.notify(`\u83B7\u53D6 Python \u63A5\u53E3\u76EE\u5F55\u5931\u8D25: ${formatError(err)}`, "error", true);
        throw err;
      }
    };
    return {
      configStore,
      notifier,
      controller,
      activate: activate2,
      pingBridge: pingBridge2,
      showBridgeStatus: showBridgeStatus2,
      reconnectBridge: reconnectBridge2,
      configureToken: configureToken2,
      configureBridgeUrl: configureBridgeUrl2,
      startReverseSync: startReverseSync2,
      stopReverseSync: stopReverseSync2,
      runRemoteManifestCheck: runRemoteManifestCheck2,
      inspectActiveContext: inspectActiveContext2,
      searchComponentLibrary: searchComponentLibrary2,
      runLiveRuleCheck: runLiveRuleCheck2,
      showPythonCatalogSummary: showPythonCatalogSummary2,
      callPythonRpc: callPythonRpcScoped,
      pollOnceReverseCommand: pollOnceScoped
    };
  }
  var GLOBAL_RUNTIME_KEY = "__jlcedaBridgeRuntime_v015__";
  var globalHolder = globalThis;
  var existingRuntime = globalHolder[GLOBAL_RUNTIME_KEY];
  var defaultRuntime = existingRuntime && typeof existingRuntime.showBridgeStatus === "function" ? existingRuntime : createBridgeRuntime();
  globalHolder[GLOBAL_RUNTIME_KEY] = defaultRuntime;
  var activate = defaultRuntime.activate;
  var pingBridge = defaultRuntime.pingBridge;
  var showBridgeStatus = defaultRuntime.showBridgeStatus;
  var reconnectBridge = defaultRuntime.reconnectBridge;
  var configureToken = defaultRuntime.configureToken;
  var configureBridgeUrl = defaultRuntime.configureBridgeUrl;
  var startReverseSync = defaultRuntime.startReverseSync;
  var stopReverseSync = defaultRuntime.stopReverseSync;
  var runRemoteManifestCheck = defaultRuntime.runRemoteManifestCheck;
  var inspectActiveContext = defaultRuntime.inspectActiveContext;
  var searchComponentLibrary = defaultRuntime.searchComponentLibrary;
  var runLiveRuleCheck = defaultRuntime.runLiveRuleCheck;
  var showPythonCatalogSummary = defaultRuntime.showPythonCatalogSummary;
  var callPythonRpc2 = defaultRuntime.callPythonRpc;
  var pollOnceReverseCommand2 = defaultRuntime.pollOnceReverseCommand;
  return __toCommonJS(index_exports);
})();

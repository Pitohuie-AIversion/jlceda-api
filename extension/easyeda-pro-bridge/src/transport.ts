import { DEFAULT_BRIDGE_URL } from "./config";
import {
  BridgeRuntimeDeps,
  HealthPayload,
  JsonRpcResponse,
  formatError,
  getDefaultEda,
} from "./types";

export class HttpStatusError extends Error {
  readonly status: number;
  readonly url: string;
  readonly body?: string;

  constructor(status: number, url: string, message?: string, body?: string) {
    super(message ?? `HTTP ${status} (${url})`);
    this.name = "HttpStatusError";
    this.status = status;
    this.url = url;
    this.body = body;
  }
}

export function buildHeaders(token?: string, jsonBody = false): Record<string, string> {
  const headers: Record<string, string> = {};
  if (jsonBody) {
    headers["Content-Type"] = "application/json";
  }
  const cleanToken = typeof token === "string" ? token.trim() : "";
  if (cleanToken.length > 0) {
    headers["Authorization"] = `Bearer ${cleanToken}`;
  }
  return headers;
}

export async function httpRequest(
  url: string,
  method: "GET" | "POST",
  body?: string,
  headers: Record<string, string> = {},
  deps: BridgeRuntimeDeps = {},
): Promise<Response> {
  const api = (deps.getEda ?? getDefaultEda)();
  const fetchFn = deps.fetchFn ?? (typeof fetch === "function" ? fetch : undefined);

  if (typeof api?.sys_ClientUrl?.request === "function") {
    try {
      const options: ISYS_ClientUrlRequestOptions = { headers };
      return await api.sys_ClientUrl.request(url, method, body, options);
    } catch (clientUrlErr) {
      if (fetchFn) {
        try {
          return await fetchFn(url, { method, headers, body });
        } catch {
          throw new Error(
            `sys_ClientUrl.request failed: ${formatError(clientUrlErr)} (请在扩展管理器勾选「允许外部交互」)`,
          );
        }
      }
      throw new Error(
        `sys_ClientUrl.request failed: ${formatError(clientUrlErr)} (请在扩展管理器勾选「允许外部交互」)`,
      );
    }
  }

  if (fetchFn) {
    return fetchFn(url, {
      method,
      headers,
      body,
    });
  }

  throw new Error("Neither eda.sys_ClientUrl.request nor fetch is available");
}

export async function callPythonRpc<T = unknown>(
  method: string,
  params: Record<string, unknown> | unknown[] = {},
  options: { baseUrl?: string; token?: string; deps?: BridgeRuntimeDeps } = {},
): Promise<T> {
  const baseUrl = (options.baseUrl ?? DEFAULT_BRIDGE_URL).replace(/\/+$/, "");
  const rpcUrl = `${baseUrl}/rpc`;
  const resp = await httpRequest(
    rpcUrl,
    "POST",
    JSON.stringify({
      jsonrpc: "2.0",
      id: (options.deps?.nowFn ?? Date.now)(),
      method,
      params,
    }),
    buildHeaders(options.token, true),
    options.deps,
  );
  if (!resp.ok) {
    throw new HttpStatusError(resp.status, rpcUrl, `jlceda RPC HTTP ${resp.status}`);
  }
  const payload = (await resp.json()) as JsonRpcResponse<T>;
  if (payload.error) {
    throw new Error(`jlceda RPC error ${payload.error.code}: ${payload.error.message}`);
  }
  return payload.result as T;
}

export async function checkBridgeHealth(
  baseUrl: string = DEFAULT_BRIDGE_URL,
  token?: string,
  deps: BridgeRuntimeDeps = {},
): Promise<{ health: HealthPayload; version: Record<string, unknown> }> {
  const cleanUrl = baseUrl.replace(/\/+$/, "");
  const healthUrl = `${cleanUrl}/health`;
  const healthResp = await httpRequest(
    healthUrl,
    "GET",
    undefined,
    buildHeaders(token, false),
    deps,
  );
  if (!healthResp.ok) {
    throw new HttpStatusError(
      healthResp.status,
      healthUrl,
      `Health check failed: HTTP ${healthResp.status}`,
    );
  }
  const health = (await healthResp.json()) as HealthPayload;
  if (!health || health.ok !== true) {
    throw new Error("Bridge /health returned ok !== true");
  }

  const version = await callPythonRpc<Record<string, unknown>>(
    "sys.get_version",
    {},
    { baseUrl: cleanUrl, token, deps },
  );

  return { health, version: version ?? {} };
}

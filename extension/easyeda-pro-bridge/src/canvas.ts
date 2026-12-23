import { DEFAULT_BRIDGE_URL } from "./config";
import { BridgeNotifier } from "./notifier";
import { HttpStatusError, buildHeaders, httpRequest } from "./transport";
import {
  BridgeRuntimeDeps,
  CanvasCommand,
  formatError,
  getDefaultEda,
} from "./types";

const FORBIDDEN_PATH_PARTS = new Set(["__proto__", "prototype", "constructor"]);

function uint8ArrayToBase64(bytes: Uint8Array): string {
  const chunkSize = 8192;
  const chunks: string[] = [];
  for (let i = 0; i < bytes.length; i += chunkSize) {
    const slice = bytes.subarray(i, i + chunkSize);
    chunks.push(String.fromCharCode(...slice));
  }
  return btoa(chunks.join(""));
}

function isBlobLike(value: unknown): value is Blob & { name?: unknown } {
  if (typeof Blob !== "undefined" && value instanceof Blob) {
    return true;
  }
  return (
    value !== null &&
    typeof value === "object" &&
    typeof (value as { arrayBuffer?: unknown }).arrayBuffer === "function"
  );
}

export async function serializeResult(
  value: unknown,
  seen: WeakSet<object> = new WeakSet<object>(),
): Promise<unknown> {
  if (value === undefined || value === null) {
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
    const rawName = (value as { name?: unknown }).name;
    const rawType = (value as { type?: unknown }).type;
    const rawSize = (value as { size?: unknown }).size;
    return {
      __jlceda_file__: true,
      name: typeof rawName === "string" && rawName.length > 0 ? rawName : "export.bin",
      mimeType:
        typeof rawType === "string" && rawType.length > 0 ? rawType : "application/octet-stream",
      size: typeof rawSize === "number" ? rawSize : bytes.byteLength,
      base64: uint8ArrayToBase64(bytes),
    };
  }

  if (typeof value !== "object") {
    return value;
  }

  const obj = value as object;
  if (seen.has(obj)) {
    return null;
  }
  seen.add(obj);

  try {
    if (Array.isArray(value)) {
      const result: unknown[] = [];
      for (const item of value) {
        result.push(await serializeResult(item, seen));
      }
      return result;
    }

    const record = value as Record<string, unknown>;
    const out: Record<string, unknown> = {};
    for (const [key, propVal] of Object.entries(record)) {
      if (typeof propVal === "function" || typeof propVal === "symbol" || propVal === undefined) {
        continue;
      }
      out[key] = await serializeResult(propVal, seen);
    }

    if (typeof record.getSource === "function") {
      try {
        const src = (record.getSource as () => unknown).call(record);
        if (src !== undefined) {
          const serializedSrc = await serializeResult(src, seen);
          if (out.source === undefined) {
            out.source = serializedSrc;
          }
          if (out.polygonSource === undefined) {
            out.polygonSource = serializedSrc;
          }
        }
      } catch {
        // ignore getSource errors on partial/non-polygon objects
      }
    }

    if (typeof record.getSourceStrictComplex === "function") {
      try {
        const complexSrc = (record.getSourceStrictComplex as () => unknown).call(record);
        if (complexSrc !== undefined) {
          const serializedComplex = await serializeResult(complexSrc, seen);
          if (out.complexSource === undefined) {
            out.complexSource = serializedComplex;
          }
          if (out.source === undefined) {
            out.source = serializedComplex;
          }
          if (out.polygonSource === undefined) {
            out.polygonSource = serializedComplex;
          }
        }
      } catch {
        // ignore getSourceStrictComplex errors
      }
    }

    return out;
  } finally {
    seen.delete(obj);
  }
}

export function resolveApiTarget(
  api: EDA,
  apiPath: string,
): { parent: unknown; target: (...a: unknown[]) => unknown } {
  const parts = apiPath.split(".").filter(Boolean);
  if (parts.length < 2 || parts.some((p) => FORBIDDEN_PATH_PARTS.has(p))) {
    throw new Error(`Invalid api_path: ${apiPath}`);
  }
  let target: unknown = api as unknown as Record<string, unknown>;
  let parent: unknown = api;
  for (const part of parts) {
    if (target === null || typeof target !== "object") {
      throw new Error(`API path not found: ${apiPath}`);
    }
    parent = target;
    target = (target as Record<string, unknown>)[part];
  }
  if (typeof target !== "function") {
    throw new Error(`Target is not callable: ${apiPath}`);
  }
  return { parent, target: target as (...a: unknown[]) => unknown };
}

function buildPolygonInstance(api: EDA, source: unknown[], complex: boolean): unknown {
  const mathPoly = api.pcb_MathPolygon;
  if (!mathPoly) {
    throw new Error("eda.pcb_MathPolygon is unavailable");
  }
  const builder = complex ? mathPoly.createComplexPolygon : mathPoly.createPolygon;
  if (typeof builder !== "function") {
    throw new Error(
      `eda.pcb_MathPolygon.${complex ? "createComplexPolygon" : "createPolygon"} is unavailable`,
    );
  }
  const poly = complex
    ? mathPoly.createComplexPolygon(
        source as TPCB_PolygonSourceArray | Array<TPCB_PolygonSourceArray>,
      )
    : mathPoly.createPolygon(source as TPCB_PolygonSourceArray);
  if (!poly) {
    throw new Error("Failed to construct polygon instance from polygon_source");
  }
  return poly;
}

export async function executeCanvasCommand(
  cmd: CanvasCommand,
  deps: BridgeRuntimeDeps = {},
  notifier?: BridgeNotifier,
): Promise<unknown> {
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
      const merged: Record<string, unknown> =
        rawProperty !== null && typeof rawProperty === "object" && !Array.isArray(rawProperty)
          ? { ...(rawProperty as Record<string, unknown>) }
          : {};
      if (params.polygon_source !== undefined) {
        if (!Array.isArray(params.polygon_source)) {
          throw new Error("polygon_source must be an array");
        }
        const poly = buildPolygonInstance(api, params.polygon_source, Boolean(params.complex));
        const fieldName =
          typeof params.polygon_field === "string" && params.polygon_field.length > 0
            ? params.polygon_field
            : "polygon";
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
      if (file === undefined || file === null) {
        throw new Error("Export returned empty result");
      }
      return serializeResult(file);
    }
    case "batch": {
      if (!Array.isArray(params.commands)) {
        throw new Error("batch commands must be an array");
      }
      const stopOnError = params.stop_on_error !== undefined ? Boolean(params.stop_on_error) : true;
      for (const item of params.commands) {
        if (
          item === null ||
          typeof item !== "object" ||
          typeof (item as { action?: unknown }).action !== "string" ||
          !(item as { action: string }).action
        ) {
          throw new Error("Each batch command must have a non-empty string action");
        }
        if ((item as { action: string }).action === "batch") {
          throw new Error("Nested batch commands are not allowed");
        }
      }
      const results: Array<{ ok: boolean; result?: unknown; error?: string }> = [];
      for (let i = 0; i < params.commands.length; i += 1) {
        const sub = params.commands[i] as { action: string; params?: Record<string, unknown> };
        const subCmd: CanvasCommand = {
          id: `${cmd.id}:${i}`,
          action: sub.action,
          params:
            sub.params !== null && typeof sub.params === "object" && !Array.isArray(sub.params)
              ? sub.params
              : {},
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

export async function pollOnceReverseCommand(
  baseUrl = DEFAULT_BRIDGE_URL,
  token?: string,
  waitSeconds = 1.0,
  deps: BridgeRuntimeDeps = {},
  notifier?: BridgeNotifier,
): Promise<boolean> {
  const cleanUrl = baseUrl.replace(/\/+$/, "");
  const pollUrl = `${cleanUrl}/canvas/poll?wait=${encodeURIComponent(String(waitSeconds))}`;
  const resp = await httpRequest(pollUrl, "GET", undefined, buildHeaders(token, false), deps);
  if (resp.status === 204) {
    return false;
  }
  if (!resp.ok) {
    throw new HttpStatusError(resp.status, pollUrl, `Canvas poll failed: HTTP ${resp.status}`);
  }
  const cmd = (await resp.json()) as CanvasCommand;
  let resultPayload: Record<string, unknown>;
  try {
    const result = await executeCanvasCommand(cmd, deps, notifier);
    resultPayload = { id: cmd.id, ok: true, result };
  } catch (err) {
    resultPayload = {
      id: cmd.id,
      ok: false,
      error: formatError(err),
    };
  }
  const resultUrl = `${cleanUrl}/canvas/result`;
  const resultResp = await httpRequest(
    resultUrl,
    "POST",
    JSON.stringify(resultPayload),
    buildHeaders(token, true),
    deps,
  );
  if (!resultResp.ok) {
    if (resultResp.status === 401 || resultResp.status === 403) {
      throw new HttpStatusError(
        resultResp.status,
        resultUrl,
        `Canvas result unauthorized: HTTP ${resultResp.status}`,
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
      `Canvas result failed: HTTP ${resultResp.status}`,
    );
  }
  return true;
}

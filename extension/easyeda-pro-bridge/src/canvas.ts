import { DEFAULT_BRIDGE_URL } from "./config";
import { BridgeNotifier } from "./notifier";
import { HttpStatusError, buildHeaders, httpRequest } from "./transport";
import {
  BridgeRuntimeDeps,
  CanvasCommand,
  NormalizedLibrarySearchItem,
  PlaceNativeComponentResult,
  SearchNativeLibraryResult,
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

function normalizeSearchItem(
  serialized: unknown,
  sysLibUuid: string | undefined,
): NormalizedLibrarySearchItem | null {
  if (serialized === null || typeof serialized !== "object" || Array.isArray(serialized)) {
    return null;
  }
  const item = { ...(serialized as Record<string, unknown>) };
  const existingLib = typeof item.libraryUuid === "string" ? item.libraryUuid.trim() : "";
  if (!existingLib && sysLibUuid) {
    item.libraryUuid = sysLibUuid;
  }
  if (item.name === undefined) {
    if (typeof item.displayTitle === "string" && item.displayTitle.length > 0) {
      item.name = item.displayTitle;
    } else if (typeof item.title === "string" && item.title.length > 0) {
      item.name = item.title;
    }
  }
  return item as NormalizedLibrarySearchItem;
}

async function resolveSystemLibraryUuid(api: EDA): Promise<string | undefined> {
  try {
    const fn = api.lib_LibrariesList?.getSystemLibraryUuid;
    if (typeof fn !== "function") {
      return undefined;
    }
    const val = await fn.call(api.lib_LibrariesList);
    return typeof val === "string" && val.trim().length > 0 ? val.trim() : undefined;
  } catch {
    return undefined;
  }
}

async function executeSearchNativeLibrary(
  api: EDA | undefined,
  params: Record<string, unknown>,
): Promise<SearchNativeLibraryResult> {
  if (!api) {
    return {
      ok: false,
      supported: false,
      fallback_recommended: true,
      error: "Global eda API object is unavailable",
      items: [],
    };
  }
  const query = typeof params.query === "string" ? params.query.trim() : "";
  const lcscPart = typeof params.lcsc_part === "string" ? params.lcsc_part.trim() : "";
  const kind = typeof params.kind === "string" ? params.kind.trim().toLowerCase() : "device";
  const rawLimit = params.limit;
  const limit =
    typeof rawLimit === "number" && Number.isFinite(rawLimit) && rawLimit >= 1
      ? Math.floor(rawLimit)
      : 10;

  if (kind !== "device" && kind !== "footprint" && kind !== "symbol") {
    return {
      ok: false,
      supported: false,
      fallback_recommended: true,
      error: `Unsupported library search kind: ${kind}`,
      items: [],
    };
  }
  if (!query && !lcscPart) {
    return {
      ok: false,
      supported: false,
      fallback_recommended: true,
      error: "query or lcsc_part is required",
      items: [],
    };
  }

  try {
    const sysLibUuid = await resolveSystemLibraryUuid(api);
    let rawItems: unknown[] = [];

    if (kind === "device") {
      if (lcscPart) {
        const getByLcsc = api.lib_Device?.getByLcscIds;
        if (typeof getByLcsc !== "function") {
          return {
            ok: false,
            supported: false,
            fallback_recommended: true,
            error: "eda.lib_Device.getByLcscIds is unavailable",
            items: [],
          };
        }
        const res = await api.lib_Device.getByLcscIds(lcscPart, sysLibUuid);
        if (Array.isArray(res)) {
          rawItems = res;
        } else if (res !== null && res !== undefined) {
          rawItems = [res];
        }
      } else {
        let usedBatch = false;
        let batchError: string | undefined;
        const batchFn = api.lib_Device?.batchSearchDevices;
        if (limit <= 10 && typeof batchFn === "function") {
          const batchLimit = Math.max(1, Math.min(10, limit));
          try {
            const groups = await batchFn.call(api.lib_Device, {
              queries: [{ wd: query, limit: batchLimit }],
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
              items: [],
            };
          }
          const searchRes = await searchFn.call(
            api.lib_Device,
            query,
            sysLibUuid,
            undefined,
            undefined,
            limit,
            1,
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
          items: [],
        };
      }
      const res = await searchFn.call(
        api.lib_Footprint,
        query || lcscPart,
        sysLibUuid,
        undefined,
        limit,
        1,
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
          items: [],
        };
      }
      const res = await searchFn.call(
        api.lib_Symbol,
        query || lcscPart,
        sysLibUuid,
        undefined,
        undefined,
        limit,
        1,
      );
      if (Array.isArray(res)) {
        rawItems = res;
      }
    }

    const items: NormalizedLibrarySearchItem[] = [];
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
      items: [],
    };
  }
}

function readPrimitiveState(
  prim: unknown,
  methodName: string,
  propName: string,
): unknown {
  if (prim === null || typeof prim !== "object") {
    return undefined;
  }
  const rec = prim as Record<string, unknown>;
  const fn = rec[methodName];
  if (typeof fn === "function") {
    try {
      return (fn as () => unknown).call(prim);
    } catch {
      return rec[propName];
    }
  }
  return rec[propName];
}

async function executePlaceNativeComponent(
  api: EDA | undefined,
  params: Record<string, unknown>,
): Promise<PlaceNativeComponentResult> {
  if (!api) {
    return {
      placed: false,
      fallback_recommended: true,
      reason: "Global eda API object is unavailable",
    };
  }

  const domain =
    typeof params.domain === "string" ? params.domain.trim().toLowerCase() : "pcb";
  if (domain !== "sch" && domain !== "pcb") {
    return {
      placed: false,
      fallback_recommended: true,
      reason: `Unsupported domain: ${domain}`,
    };
  }

  try {
    const getDocInfo = api.dmt_SelectControl?.getCurrentDocumentInfo;
    if (typeof getDocInfo !== "function") {
      return {
        placed: false,
        fallback_recommended: true,
        reason: "eda.dmt_SelectControl.getCurrentDocumentInfo is unavailable",
      };
    }
    const docInfo = await getDocInfo.call(api.dmt_SelectControl);
    const expectedDocType = domain === "sch" ? 1 : 3;
    if (!docInfo || docInfo.documentType !== expectedDocType) {
      return {
        placed: false,
        fallback_recommended: true,
        reason: "wrong_document_type",
        current_document_type: docInfo?.documentType ?? null,
      };
    }

    const sysLibUuid = await resolveSystemLibraryUuid(api);
    let compRef: Record<string, unknown> | null = null;
    if (
      params.component !== null &&
      params.component !== undefined &&
      typeof params.component === "object" &&
      !Array.isArray(params.component)
    ) {
      compRef = { ...(params.component as Record<string, unknown>) };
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
          reason: "component, lcsc_part, or query is required",
        };
      }
      const searchRes = await executeSearchNativeLibrary(api, {
        kind: "device",
        lcsc_part: lcscPart || undefined,
        query: query || undefined,
        limit: 1,
      });
      if (!searchRes.ok || searchRes.items.length === 0) {
        return {
          placed: false,
          fallback_recommended: true,
          reason: searchRes.error ?? "Component not found in native library",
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
        reason: "Resolved component is missing uuid",
      };
    }

    const x = typeof params.x === "number" && Number.isFinite(params.x) ? params.x : 0;
    const y = typeof params.y === "number" && Number.isFinite(params.y) ? params.y : 0;
    const rotation =
      typeof params.rotation === "number" && Number.isFinite(params.rotation) ? params.rotation : 0;
    const designator = typeof params.designator === "string" ? params.designator : undefined;
    const value = typeof params.value === "string" ? params.value : undefined;

    let created: unknown;
    if (domain === "sch") {
      const createFn = api.sch_PrimitiveComponent?.create;
      if (typeof createFn !== "function") {
        return {
          placed: false,
          fallback_recommended: true,
          reason: "eda.sch_PrimitiveComponent.create is unavailable",
        };
      }
      created = await createFn.call(
        api.sch_PrimitiveComponent,
        compRef as unknown as Parameters<EDA["sch_PrimitiveComponent"]["create"]>[0],
        x,
        y,
        undefined,
        rotation,
        false,
        true,
        true,
      );
      const primitiveId = readPrimitiveState(created, "getState_PrimitiveId", "primitiveId");
      if (typeof primitiveId !== "string" || !primitiveId) {
        return {
          placed: false,
          fallback_recommended: true,
          reason: "sch_PrimitiveComponent.create returned empty result",
        };
      }
      if (designator !== undefined || value !== undefined) {
        const patch: Record<string, unknown> = {};
        if (designator !== undefined) {
          patch.designator = designator;
        }
        if (value !== undefined) {
          patch.otherProperty = { Value: value };
        }
        if (typeof api.sch_PrimitiveComponent?.modify === "function") {
          await api.sch_PrimitiveComponent.modify(
            primitiveId,
            patch as Parameters<EDA["sch_PrimitiveComponent"]["modify"]>[1],
          );
        }
        if (typeof api.sch_PrimitiveComponent?.get === "function") {
          const refreshed = await api.sch_PrimitiveComponent.get(primitiveId);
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
        designator: typeof outDes === "string" ? outDes : (designator ?? null),
        name:
          typeof outName === "string"
            ? outName
            : typeof compRef.name === "string"
              ? compRef.name
              : null,
        x: typeof outX === "number" ? outX : x,
        y: typeof outY === "number" ? outY : y,
      };
    }

    const createFn = api.pcb_PrimitiveComponent?.create;
    if (typeof createFn !== "function") {
      return {
        placed: false,
        fallback_recommended: true,
        reason: "eda.pcb_PrimitiveComponent.create is unavailable",
      };
    }
    const layer =
      typeof params.layer === "number" && Number.isFinite(params.layer) ? params.layer : 1;
    created = await createFn.call(
      api.pcb_PrimitiveComponent,
      compRef as unknown as Parameters<EDA["pcb_PrimitiveComponent"]["create"]>[0],
      layer as Parameters<EDA["pcb_PrimitiveComponent"]["create"]>[1],
      x,
      y,
      rotation,
      false,
    );
    const primitiveId = readPrimitiveState(created, "getState_PrimitiveId", "primitiveId");
    if (typeof primitiveId !== "string" || !primitiveId) {
      return {
        placed: false,
        fallback_recommended: true,
        reason: "pcb_PrimitiveComponent.create returned empty result",
      };
    }
    if (designator !== undefined || value !== undefined) {
      const patch: Record<string, unknown> = {};
      if (designator !== undefined) {
        patch.designator = designator;
      }
      if (value !== undefined) {
        patch.otherProperty = { Value: value };
      }
      if (typeof api.pcb_PrimitiveComponent?.modify === "function") {
        await api.pcb_PrimitiveComponent.modify(
          primitiveId,
          patch as Parameters<EDA["pcb_PrimitiveComponent"]["modify"]>[1],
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
      designator: typeof outDes === "string" ? outDes : (designator ?? null),
      name:
        typeof outName === "string"
          ? outName
          : typeof compRef.name === "string"
            ? compRef.name
            : null,
      x: typeof outX === "number" ? outX : x,
      y: typeof outY === "number" ? outY : y,
    };
  } catch (err) {
    return {
      placed: false,
      fallback_recommended: true,
      reason: formatError(err),
    };
  }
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

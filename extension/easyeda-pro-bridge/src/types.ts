/**
 * Shared types and runtime dependency injection contracts for the jlceda Bridge extension.
 * Uses official ambient types from @jlceda/pro-api-types (type-level only for enums).
 */

export type ConnectionState =
  | "disconnected"
  | "connecting"
  | "connected"
  | "reconnecting"
  | "auth_error";

export type NotifyLevel = "info" | "success" | "warn" | "error";

export interface BridgeConfig {
  baseUrl: string;
  token?: string;
}

export interface HealthPayload {
  ok: boolean;
  service?: string;
  methods?: string[];
  canvas_connected?: boolean;
  canvas_queue_size?: number;
  canvas_last_poll?: number | null;
}

export interface JsonRpcResponse<T = unknown> {
  jsonrpc: "2.0";
  id: string | number | null;
  result?: T;
  error?: { code: number; message: string; data?: unknown };
}

export interface CanvasCommand {
  id: string;
  action: string;
  params?: Record<string, unknown>;
}

export interface ConnectionStatusSnapshot {
  state: ConnectionState;
  baseUrl: string;
  hasToken: boolean;
  maskedToken: string;
  reverseSyncRunning: boolean;
  retryAttempt: number;
  nextRetryDelayMs: number | null;
  lastConnectedAt: number | null;
  lastError: string | null;
  lastHealth: HealthPayload | null;
}

export interface ReconnectOptions {
  baseDelayMs?: number;
  maxDelayMs?: number;
  multiplier?: number;
}

export interface StorageFallback {
  getItem: (key: string) => string | null;
  setItem: (key: string, value: string) => void;
  removeItem: (key: string) => void;
}

export interface BridgeRuntimeDeps {
  getEda?: () => EDA | undefined;
  fetchFn?: typeof fetch;
  setTimeoutFn?: (fn: () => void, ms: number) => unknown;
  clearTimeoutFn?: (handle: unknown) => void;
  nowFn?: () => number;
  storageFallback?: StorageFallback;
}

export interface LibDeviceRecord {
  uuid?: string;
  name?: string;
  lcsc_part?: string | null;
  mpn?: string | null;
  manufacturer?: string | null;
  classification?: string;
  symbol_uuid?: string;
  footprint_uuid?: string | null;
  pin_map?: Record<string, string>;
}

export interface CatalogEntryRecord {
  name?: string;
  domain?: string;
  [key: string]: unknown;
}

export interface ManifestCheckResult {
  ok?: boolean;
  verified_entries?: number;
  total_entries?: number;
  [key: string]: unknown;
}

export interface NormalizedLibrarySearchItem {
  uuid: string;
  libraryUuid?: string;
  name?: string;
  [key: string]: unknown;
}

export interface SearchNativeLibraryResult {
  ok: boolean;
  supported: boolean;
  fallback_recommended?: boolean;
  error?: string;
  items: NormalizedLibrarySearchItem[];
}

export interface PlaceNativeComponentResult {
  placed: boolean;
  primitiveId?: string | null;
  designator?: string | null;
  name?: string | null;
  x?: number;
  y?: number;
  fallback_recommended?: boolean;
  reason?: string;
  current_document_type?: number | null;
}

export function getDefaultEda(): EDA | undefined {
  if (typeof eda !== "undefined" && eda) {
    return eda;
  }
  return (globalThis as unknown as { eda?: EDA }).eda;
}

export function formatError(err: unknown): string {
  return err instanceof Error ? err.message : String(err);
}

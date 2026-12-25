"""Top-level ``LiveEdaClient`` real-time EasyEDA Pro proxy SDK."""

from __future__ import annotations

import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError as PydanticValidationError

from jlceda.core.errors import BridgeError, ValidationError
from jlceda.core.validation import require_finite, require_non_empty_str, require_positive
from jlceda.dmt.models import DMT_ProjectInfo
from jlceda.eda import EdaAPI
from jlceda.live.models import (
    LiveDocumentInfo,
    LivePingResult,
    LiveProjectInfo,
    LiveSyncResult,
    mm_to_pcb_mil,
    mm_to_sch_coord,
)
from jlceda.live.pcb import LivePcbClient
from jlceda.live.sch import LiveSchClient
from jlceda.live.transport import (
    HttpCanvasTransport,
    LiveHealthStatus,
    LiveTransport,
    RpcServerCanvasTransport,
)
from jlceda.sys.bridge import SYS_Bridge
from jlceda.sys.rpc_server import SYS_RpcServer

_VALID_COORD_UNITS = frozenset({"mm", "native"})
_VALID_LIBRARY_KINDS = frozenset({"device", "footprint", "symbol"})
_VALID_PLACE_DOMAINS = frozenset({"sch", "pcb"})


def _validate_coord_unit(coord_unit: str) -> Literal["mm", "native"]:
    if coord_unit not in _VALID_COORD_UNITS:
        raise ValidationError(
            f"Unsupported coord_unit {coord_unit!r}; expected 'mm' or 'native'",
            details={"coord_unit": coord_unit},
        )
    return coord_unit  # type: ignore[return-value]


class LiveEdaClient:
    """Strongly-typed real-time proxy client for a live EasyEDA Pro desktop session."""

    def __init__(
        self,
        transport: LiveTransport | None = None,
        *,
        base_url: str = "http://127.0.0.1:8765",
        token: str | None = None,
        server: SYS_RpcServer | None = None,
        bridge: SYS_Bridge | None = None,
        timeout: float = 15.0,
        coord_unit: Literal["mm", "native"] = "mm",
    ) -> None:
        validated_timeout = require_positive(timeout, "timeout")
        validated_unit = _validate_coord_unit(coord_unit)

        if transport is not None:
            if not isinstance(transport, LiveTransport):
                raise ValidationError(
                    f"transport must be a LiveTransport instance, got {type(transport).__name__}",
                    details={"field": "transport"},
                )
            selected_transport = transport
        elif server is not None:
            selected_transport = RpcServerCanvasTransport(
                server,
                bridge=bridge,
                default_timeout=validated_timeout,
            )
        else:
            selected_transport = HttpCanvasTransport(
                base_url=base_url,
                token=token,
                default_timeout=validated_timeout,
            )

        self._transport: LiveTransport = selected_transport
        self._timeout: float = validated_timeout
        self._coord_unit: Literal["mm", "native"] = validated_unit
        self.sch: LiveSchClient = LiveSchClient(selected_transport, coord_unit=validated_unit)
        self.pcb: LivePcbClient = LivePcbClient(selected_transport, coord_unit=validated_unit)

    @property
    def transport(self) -> LiveTransport:
        """Underlying live canvas transport."""
        return self._transport

    @property
    def coord_unit(self) -> Literal["mm", "native"]:
        """Coordinate unit exposed by ``self.sch`` and ``self.pcb`` ('mm' or 'native')."""
        return self._coord_unit

    def __enter__(self) -> LiveEdaClient:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying transport and release client resources."""
        self._transport.close()

    def _get_system_library_uuid(self) -> str:
        sys_lib_uuid = self.invoke_api("lib_LibrariesList.getSystemLibraryUuid")
        if not isinstance(sys_lib_uuid, str) or not sys_lib_uuid.strip():
            raise BridgeError(
                "Unable to resolve system libraryUuid via lib_LibrariesList.getSystemLibraryUuid()",
                details={"libraryUuid": sys_lib_uuid},
            )
        return sys_lib_uuid.strip()

    # ------------------------------------------------------------------
    # Session / Health / Document Lifecycle / Escape Hatches
    # ------------------------------------------------------------------

    def ping(self) -> LivePingResult:
        """Probe the live EasyEDA Pro extension bridge."""
        raw = self._transport.execute("ping")
        if not isinstance(raw, dict):
            raise BridgeError(
                "Bridge ping returned malformed response",
                details={"result": raw},
            )
        try:
            return LivePingResult(
                ok=bool(raw.get("ok", False)),
                client=str(raw.get("client") or "unknown"),
                has_eda=bool(raw.get("has_eda", False)),
            )
        except (PydanticValidationError, ValidationError) as exc:
            raise BridgeError(
                f"Malformed ping payload from bridge: {exc}",
                details={"result": raw},
            ) from exc

    def health(self) -> LiveHealthStatus:
        """Fetch RPC server health and reverse-canvas polling status."""
        return self._transport.health(timeout=self._timeout)

    def wait_for_connected(
        self,
        timeout: float = 10.0,
        poll_interval: float = 0.25,
    ) -> LiveHealthStatus:
        """Wait until the bridge is healthy and a desktop extension has polled recently."""
        total_timeout = require_positive(timeout, "timeout")
        interval = require_positive(poll_interval, "poll_interval")
        deadline = time.monotonic() + total_timeout
        last_status: LiveHealthStatus | None = None
        last_error: BridgeError | None = None

        while True:
            remaining = deadline - time.monotonic()
            probe_timeout = max(0.05, min(interval * 2.0, total_timeout, 5.0))
            try:
                status = self._transport.health(timeout=probe_timeout)
                last_status = status
                last_error = None
                if status.ok and status.canvas_connected:
                    return status
            except BridgeError as exc:
                if exc.code == "BRIDGE_UNAUTHORIZED":
                    raise
                last_error = exc

            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                break
            time.sleep(min(interval, remaining))

        if last_error is not None:
            raise BridgeError(
                f"Timed out waiting {total_timeout}s for live EasyEDA Pro bridge connection: {last_error.message}",
                code="BRIDGE_TIMEOUT",
                details={"timeout": total_timeout, "last_error": last_error.message},
            ) from last_error

        raise BridgeError(
            f"Timed out after {total_timeout}s waiting for EasyEDA Pro extension reverse-canvas poll",
            code="BRIDGE_TIMEOUT",
            details={
                "timeout": total_timeout,
                "last_status": last_status.model_dump() if last_status is not None else None,
            },
        )

    def toast(self, message: str) -> dict[str, Any]:
        """Display a toast notification inside the live EasyEDA Pro window."""
        clean_msg = require_non_empty_str(message, "message")
        raw = self._transport.execute("toast", {"message": clean_msg})
        if isinstance(raw, dict):
            return dict(raw)
        return {"shown": clean_msg, "result": raw}

    def get_project_info(self) -> LiveProjectInfo | None:
        """Return metadata for the currently open project, or None if no project is open."""
        raw = self._transport.execute("get_project_info")
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise BridgeError(
                "Expected project info dictionary or None from bridge",
                details={"result": raw},
            )
        raw_items = raw.get("items")
        if not isinstance(raw_items, list):
            raw_items = raw.get("data")
        items = [dict(item) for item in raw_items if isinstance(item, dict)] if isinstance(raw_items, list) else []
        try:
            return LiveProjectInfo(
                uuid=str(raw.get("uuid") or ""),
                name=str(raw.get("name") or ""),
                friendly_name=str(raw.get("friendlyName") or raw.get("friendly_name") or ""),
                description=str(raw.get("description") or ""),
                items=items,
            )
        except (PydanticValidationError, ValidationError) as exc:
            raise BridgeError(
                f"Malformed project info payload from bridge: {exc}",
                details={"result": raw},
            ) from exc

    def get_current_document(self) -> LiveDocumentInfo | None:
        """Return metadata for the currently active document tab, or None if none is open."""
        raw = self._transport.execute("get_current_document")
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise BridgeError(
                "Expected document info dictionary or None from bridge",
                details={"result": raw},
            )
        doc_type = raw.get("documentType")
        if doc_type is None:
            doc_type = raw.get("document_type", 0)
        try:
            return LiveDocumentInfo(
                uuid=str(raw.get("uuid") or ""),
                document_type=doc_type,
                tab_id=str(raw.get("tabId") or raw.get("tab_id") or ""),
                parent_project_uuid=raw.get("parentProjectUuid") or raw.get("parent_project_uuid"),
                name=str(raw.get("name") or ""),
            )
        except (PydanticValidationError, ValidationError) as exc:
            raise BridgeError(
                f"Malformed current document payload from bridge: {exc}",
                details={"result": raw},
            ) from exc

    def open_document(
        self,
        document_uuid: str,
        *,
        wait_ready: bool = True,
        timeout_ms: int = 10000,
    ) -> str:
        """Open a schematic page or PCB document by UUID and optionally wait until ready."""
        clean_uuid = require_non_empty_str(document_uuid, "document_uuid")
        if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int) or timeout_ms <= 0:
            raise ValidationError(
                f"timeout_ms must be a positive integer, got {timeout_ms!r}",
                details={"timeout_ms": timeout_ms},
            )
        tab_id = self.invoke_api("dmt_EditorControl.openDocument", clean_uuid)
        if not isinstance(tab_id, str) or not tab_id.strip():
            raise BridgeError(
                f"Failed to open document {clean_uuid!r}: openDocument returned {tab_id!r}",
                details={"document_uuid": clean_uuid, "tab_id": tab_id},
            )
        if wait_ready:
            call_timeout = max(self._timeout, timeout_ms / 1000.0 + 2.0)
            ready = self.invoke_api(
                "dmt_EditorControl.waitForDocumentReady",
                tab_id,
                timeout_ms,
                timeout=call_timeout,
            )
            if ready is False:
                raise BridgeError(
                    f"Document {clean_uuid!r} (tab {tab_id!r}) did not become ready within {timeout_ms}ms",
                    code="BRIDGE_TIMEOUT",
                    details={
                        "document_uuid": clean_uuid,
                        "tab_id": tab_id,
                        "timeout_ms": timeout_ms,
                    },
                )
        return tab_id

    def activate_document(self, tab_id: str) -> bool:
        """Switch editor focus to an already open document tab ID."""
        clean_tab = require_non_empty_str(tab_id, "tab_id")
        return bool(self.invoke_api("dmt_EditorControl.activateDocument", clean_tab))

    def invoke_api(self, api_path: str, *args: Any, timeout: float | None = None) -> Any:
        """Invoke an arbitrary ``eda.<namespace>.<method>`` path on the live bridge."""
        clean_path = require_non_empty_str(api_path, "api_path").strip()
        return self._transport.execute(
            "invoke_api",
            {"api_path": clean_path, "args": list(args)},
            timeout=timeout,
        )

    def batch(
        self,
        commands: Sequence[dict[str, Any]],
        *,
        stop_on_error: bool = True,
        timeout: float | None = None,
    ) -> list[dict[str, Any]]:
        """Execute a sequence of reverse-canvas subcommands inside a single roundtrip."""
        if not isinstance(commands, Sequence) or isinstance(commands, (str, bytes)):
            raise ValidationError("commands must be a sequence of command dicts")
        normalized: list[dict[str, Any]] = []
        for idx, cmd in enumerate(commands):
            if not isinstance(cmd, dict):
                raise ValidationError(
                    f"commands[{idx}] must be a dict, got {type(cmd).__name__}",
                    details={"index": idx},
                )
            action = require_non_empty_str(str(cmd.get("action") or ""), f"commands[{idx}].action").strip()
            if action == "batch":
                raise ValidationError("Nested 'batch' commands are not allowed")
            params = cmd.get("params")
            if params is not None and not isinstance(params, dict):
                raise ValidationError(
                    f"commands[{idx}].params must be a dict or None",
                    details={"index": idx},
                )
            normalized.append({"action": action, "params": dict(params) if params else {}})

        raw = self._transport.execute(
            "batch",
            {"commands": normalized, "stop_on_error": bool(stop_on_error)},
            timeout=timeout,
        )
        if not isinstance(raw, dict) or not isinstance(raw.get("results"), list):
            raise BridgeError(
                "Malformed batch response from bridge",
                details={"result": raw},
            )
        return [dict(item) if isinstance(item, dict) else {"ok": False, "result": item} for item in raw["results"]]

    def search_device_by_lcsc(
        self,
        lcsc_id: str,
        library_uuid: str | None = None,
    ) -> dict[str, Any] | None:
        """Look up a library device by LCSC part number (e.g. 'C25804'), injecting ``libraryUuid`` if absent."""
        clean_lcsc = require_non_empty_str(lcsc_id, "lcsc_id").strip()
        if library_uuid is not None:
            clean_lib = require_non_empty_str(library_uuid, "library_uuid").strip()
            raw = self.invoke_api("lib_Device.getByLcscIds", clean_lcsc, clean_lib)
        else:
            raw = self.invoke_api("lib_Device.getByLcscIds", clean_lcsc)

        item: dict[str, Any] | None = None
        if isinstance(raw, dict):
            item = dict(raw)
        elif isinstance(raw, list):
            first = next((entry for entry in raw if isinstance(entry, dict)), None)
            if first is not None:
                item = dict(first)

        if item is None:
            return None
        if not item.get("libraryUuid"):
            item["libraryUuid"] = (
                library_uuid.strip()
                if library_uuid is not None
                else self._get_system_library_uuid()
            )
        return item

    def search_devices(self, keyword: str, *, limit: int = 10) -> list[dict[str, Any]]:
        """Fuzzy-search EasyEDA Pro devices by keyword, injecting ``libraryUuid`` when missing."""
        clean_kw = require_non_empty_str(keyword, "keyword").strip()
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValidationError(
                f"limit must be a positive integer, got {limit!r}",
                details={"limit": limit},
            )
        raw = self.invoke_api("lib_Device.search", clean_kw, None, None, None, limit, 1)
        if not isinstance(raw, list):
            return []
        items = [dict(entry) for entry in raw if isinstance(entry, dict)][:limit]
        if any(not entry.get("libraryUuid") for entry in items):
            sys_lib_uuid = self._get_system_library_uuid()
            for entry in items:
                if not entry.get("libraryUuid"):
                    entry["libraryUuid"] = sys_lib_uuid
        return items

    def search_library(
        self,
        query: str = "",
        *,
        lcsc_part: str | None = None,
        kind: Literal["device", "footprint", "symbol"] = "device",
        limit: int = 10,
    ) -> dict[str, Any]:
        """Search LCEDA native library (devices, footprints, symbols) with graceful fallback."""
        if kind not in _VALID_LIBRARY_KINDS:
            raise ValidationError(
                f"Unsupported library kind {kind!r}; expected one of {sorted(_VALID_LIBRARY_KINDS)}",
                details={"kind": kind},
            )
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValidationError(
                f"limit must be a positive integer >= 1, got {limit!r}",
                details={"limit": limit},
            )
        if not isinstance(query, str):
            raise ValidationError(
                f"query must be a str, got {type(query).__name__}",
                details={"query": repr(query)},
            )
        if lcsc_part is not None and not isinstance(lcsc_part, str):
            raise ValidationError(
                f"lcsc_part must be a str or None, got {type(lcsc_part).__name__}",
                details={"lcsc_part": repr(lcsc_part)},
            )
        clean_query = query.strip()
        clean_lcsc = lcsc_part.strip() if lcsc_part is not None else ""
        if not clean_query and not clean_lcsc:
            raise ValidationError(
                "At least one of non-empty query or lcsc_part must be provided",
                details={"query": query, "lcsc_part": lcsc_part},
            )

        payload = {
            "query": clean_query,
            "lcsc_part": clean_lcsc or None,
            "kind": kind,
            "limit": limit,
        }
        try:
            raw = self._transport.execute("search_native_library", payload)
        except BridgeError as exc:
            if "Unsupported canvas action" not in exc.message:
                raise
            try:
                items: list[dict[str, Any]] = []
                if kind == "device":
                    if clean_lcsc:
                        found = self.search_device_by_lcsc(clean_lcsc)
                        if found is not None:
                            items = [found]
                    else:
                        items = self.search_devices(clean_query, limit=limit)
                else:
                    api_path = "lib_Footprint.search" if kind == "footprint" else "lib_Symbol.search"
                    search_term = clean_query or clean_lcsc
                    if kind == "footprint":
                        raw_list = self.invoke_api(api_path, search_term, None, None, limit, 1)
                    else:
                        raw_list = self.invoke_api(api_path, search_term, None, None, None, limit, 1)
                    if isinstance(raw_list, list):
                        items = [dict(entry) for entry in raw_list if isinstance(entry, dict)][:limit]
                        if any(not entry.get("libraryUuid") for entry in items):
                            sys_lib_uuid = self._get_system_library_uuid()
                            for entry in items:
                                if not entry.get("libraryUuid"):
                                    entry["libraryUuid"] = sys_lib_uuid
                return {
                    "ok": True,
                    "supported": True,
                    "fallback_recommended": False,
                    "kind": kind,
                    "items": items,
                    "error": None,
                }
            except BridgeError as fallback_exc:
                if fallback_exc.code == "BRIDGE_UNAUTHORIZED":
                    raise
                return {
                    "ok": False,
                    "supported": False,
                    "fallback_recommended": True,
                    "kind": kind,
                    "items": [],
                    "error": fallback_exc.message,
                }

        if not isinstance(raw, dict):
            raise BridgeError(
                "Malformed search_native_library response from bridge",
                details={"result": raw},
            )
        ok = bool(raw.get("ok", False))
        supported = bool(raw.get("supported", ok))
        fallback_recommended = bool(raw.get("fallback_recommended", not ok))
        raw_items = raw.get("items")
        items_out = (
            [dict(entry) for entry in raw_items if isinstance(entry, dict)][:limit]
            if isinstance(raw_items, list)
            else []
        )
        err_val = raw.get("error")
        return {
            "ok": ok,
            "supported": supported,
            "fallback_recommended": fallback_recommended,
            "kind": kind,
            "items": items_out,
            "error": str(err_val) if err_val is not None else None,
        }

    def place_native_component(
        self,
        *,
        domain: Literal["sch", "pcb"] = "pcb",
        component: dict[str, Any] | None = None,
        lcsc_part: str | None = None,
        query: str | None = None,
        x: float = 0.0,
        y: float = 0.0,
        rotation: float = 0.0,
        layer: int = 1,
        designator: str | None = None,
        value: str | None = None,
    ) -> dict[str, Any]:
        """Place a native library device/footprint/symbol on the active SCH or PCB canvas."""
        if domain not in _VALID_PLACE_DOMAINS:
            raise ValidationError(
                f"Unsupported domain {domain!r}; expected 'sch' or 'pcb'",
                details={"domain": domain},
            )
        x_val = require_finite(x, "x")
        y_val = require_finite(y, "y")
        rot_val = require_finite(rotation, "rotation")
        if isinstance(layer, bool) or not isinstance(layer, int):
            raise ValidationError(
                f"layer must be an integer, got {type(layer).__name__}",
                details={"layer": repr(layer)},
            )
        if domain == "pcb" and layer not in (1, 2):
            raise ValidationError(
                f"PCB component layer must be 1 (Top) or 2 (Bottom), got {layer}",
                details={"layer": layer},
            )
        if component is not None:
            if not isinstance(component, dict) or not str(component.get("uuid") or "").strip():
                raise ValidationError(
                    "component must be a dict containing a non-empty 'uuid'",
                    details={"component": component},
                )
        if lcsc_part is not None and not isinstance(lcsc_part, str):
            raise ValidationError(
                f"lcsc_part must be a str or None, got {type(lcsc_part).__name__}",
                details={"lcsc_part": repr(lcsc_part)},
            )
        if query is not None and not isinstance(query, str):
            raise ValidationError(
                f"query must be a str or None, got {type(query).__name__}",
                details={"query": repr(query)},
            )
        clean_lcsc = lcsc_part.strip() if lcsc_part and lcsc_part.strip() else None
        clean_query = query.strip() if query and query.strip() else None
        if component is None and clean_lcsc is None and clean_query is None:
            raise ValidationError(
                "At least one of component, lcsc_part, or query must be provided",
                details={"lcsc_part": lcsc_part, "query": query},
            )

        if self._coord_unit == "mm":
            cx = mm_to_sch_coord(x_val) if domain == "sch" else mm_to_pcb_mil(x_val)
            cy = mm_to_sch_coord(y_val) if domain == "sch" else mm_to_pcb_mil(y_val)
        else:
            cx = x_val
            cy = y_val

        payload = {
            "domain": domain,
            "component": dict(component) if component is not None else None,
            "lcsc_part": clean_lcsc,
            "query": clean_query,
            "x": cx,
            "y": cy,
            "rotation": rot_val,
            "layer": layer,
            "designator": designator,
            "value": value,
        }
        try:
            raw = self._transport.execute("place_native_component", payload)
        except BridgeError as exc:
            if "Unsupported canvas action" not in exc.message:
                raise
            try:
                comp_ref = dict(component) if component is not None else None
                if comp_ref is None:
                    if clean_lcsc is not None:
                        comp_ref = self.search_device_by_lcsc(clean_lcsc)
                    elif clean_query is not None:
                        found = self.search_devices(clean_query, limit=1)
                        comp_ref = found[0] if found else None
                if comp_ref is None:
                    return {
                        "placed": False,
                        "primitiveId": None,
                        "designator": None,
                        "name": None,
                        "fallback_recommended": True,
                        "reason": "Component not found in native library",
                    }
                if domain == "sch":
                    placed = self.sch.place_component(
                        comp_ref,
                        x_val,
                        y_val,
                        designator=designator,
                        value=value,
                        rotation=rot_val,
                    )
                else:
                    placed = self.pcb.place_component(
                        comp_ref,
                        x_val,
                        y_val,
                        layer=layer,
                        rotation=rot_val,
                        designator=designator,
                        value=value,
                    )
                return {
                    "placed": True,
                    "primitiveId": placed.primitive_id or None,
                    "designator": placed.designator or None,
                    "name": placed.name or None,
                    "fallback_recommended": False,
                    "reason": None,
                }
            except BridgeError as fallback_exc:
                if fallback_exc.code == "BRIDGE_UNAUTHORIZED":
                    raise
                return {
                    "placed": False,
                    "primitiveId": None,
                    "designator": None,
                    "name": None,
                    "fallback_recommended": True,
                    "reason": fallback_exc.message,
                }

        if not isinstance(raw, dict):
            raise BridgeError(
                "Malformed place_native_component response from bridge",
                details={"result": raw},
            )
        placed_ok = bool(raw.get("placed", False))
        return {
            "placed": placed_ok,
            "primitiveId": raw.get("primitiveId"),
            "designator": raw.get("designator"),
            "name": raw.get("name"),
            "fallback_recommended": bool(raw.get("fallback_recommended", not placed_ok)),
            "reason": raw.get("reason"),
        }

    def sync_project(
        self,
        source: EdaAPI | DMT_ProjectInfo | Path | str,
        *,
        mode: Literal["replace", "upsert"] = "replace",
        sync_schematic: bool = True,
        sync_pcb: bool = True,
        open_documents: bool = True,
        create_missing_documents: bool = False,
        save_after_sync: bool = False,
        resolve_library: bool = True,
    ) -> LiveSyncResult:
        """One-click sync of a local ``EdaAPI``, ``DMT_ProjectInfo``, or ``.epro`` project onto the live canvas."""
        from jlceda.live.sync import LiveProjectSync

        syncer = LiveProjectSync(self)
        return syncer.sync(
            source,
            mode=mode,
            sync_schematic=sync_schematic,
            sync_pcb=sync_pcb,
            open_documents=open_documents,
            create_missing_documents=create_missing_documents,
            save_after_sync=save_after_sync,
            resolve_library=resolve_library,
        )

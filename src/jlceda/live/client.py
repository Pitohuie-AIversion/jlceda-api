"""Top-level ``LiveEdaClient`` real-time EasyEDA Pro proxy SDK."""

from __future__ import annotations

import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError as PydanticValidationError

from jlceda.core.errors import BridgeError, ValidationError
from jlceda.core.validation import require_non_empty_str, require_positive
from jlceda.dmt.models import DMT_ProjectInfo
from jlceda.eda import EdaAPI
from jlceda.live.models import (
    LiveDocumentInfo,
    LivePingResult,
    LiveProjectInfo,
    LiveSyncResult,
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

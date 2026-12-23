"""Document selection and editor viewport / undo-redo controls."""

from __future__ import annotations

import copy
from collections import deque
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any

from jlceda.core.errors import StateError, ValidationError
from jlceda.core.validation import require_finite, require_non_empty_str, require_positive
from jlceda.sys.events import SYS_MessageBus


class DMT_SelectControl:
    """Tracks active document and selected primitive UUIDs per document."""

    def __init__(self, bus: SYS_MessageBus | None = None) -> None:
        self._bus = bus
        self._active_doc_uuid: str | None = None
        self._selected: dict[str, list[str]] = {}

    def set_active_document(self, doc_uuid: str) -> None:
        """Set the currently active document UUID."""
        require_non_empty_str(doc_uuid, "doc_uuid")
        self._active_doc_uuid = doc_uuid
        if self._bus is not None:
            self._bus.publish(
                "dmt.select.active_document",
                {"doc_uuid": doc_uuid},
                source="dmt",
            )

    def get_active_document_uuid(self) -> str | None:
        """Return the currently active document UUID, or None."""
        return self._active_doc_uuid

    def select(
        self,
        doc_uuid: str,
        primitive_uuids: Sequence[str],
        append: bool = False,
    ) -> list[str]:
        """Select primitive UUIDs in a document, optionally appending to current selection."""
        require_non_empty_str(doc_uuid, "doc_uuid")
        current = list(self._selected.get(doc_uuid, [])) if append else []
        seen = set(current)
        for pid in primitive_uuids:
            require_non_empty_str(pid, "primitive_uuid")
            if pid not in seen:
                current.append(pid)
                seen.add(pid)
        self._selected[doc_uuid] = current
        if self._bus is not None:
            self._bus.publish(
                "dmt.select.changed",
                {"doc_uuid": doc_uuid, "selected": list(current)},
                source="dmt",
            )
        return list(current)

    def deselect(
        self,
        doc_uuid: str,
        primitive_uuids: Sequence[str] | None = None,
    ) -> list[str]:
        """Deselect specified primitive UUIDs (or all when None) in a document."""
        require_non_empty_str(doc_uuid, "doc_uuid")
        if primitive_uuids is None:
            self._selected[doc_uuid] = []
        else:
            to_remove = set(primitive_uuids)
            self._selected[doc_uuid] = [
                pid for pid in self._selected.get(doc_uuid, []) if pid not in to_remove
            ]
        remaining = list(self._selected[doc_uuid])
        if self._bus is not None:
            self._bus.publish(
                "dmt.select.changed",
                {"doc_uuid": doc_uuid, "selected": remaining},
                source="dmt",
            )
        return remaining

    def get_selected(self, doc_uuid: str | None = None) -> list[str]:
        """Return selected primitive UUIDs for doc_uuid (or active document when None)."""
        target_uuid = doc_uuid if doc_uuid is not None else self._active_doc_uuid
        if target_uuid is None:
            return []
        return list(self._selected.get(target_uuid, []))

    def clear_all(self) -> None:
        """Clear selections across all documents."""
        self._selected.clear()
        if self._bus is not None:
            self._bus.publish("dmt.select.cleared", {}, source="dmt")


class DMT_EditorControl:
    """Tracks open editor tabs, viewport transform, and bounded undo/redo stacks."""

    def __init__(self, bus: SYS_MessageBus | None = None, max_undo: int = 100) -> None:
        if isinstance(max_undo, bool) or not isinstance(max_undo, int) or max_undo < 1:
            raise ValidationError(
                f"max_undo must be an integer >= 1, got {max_undo!r}"
            )
        self._bus = bus
        self._max_undo = max_undo
        self._open_docs: dict[str, dict[str, Any]] = {}
        self._undo_stacks: dict[str, deque[dict[str, Any]]] = {}
        self._redo_stacks: dict[str, deque[dict[str, Any]]] = {}

    def open_document(self, doc_uuid: str) -> dict[str, Any]:
        """Open a document tab in the editor (idempotent if already open)."""
        require_non_empty_str(doc_uuid, "doc_uuid")
        if doc_uuid not in self._open_docs:
            self._open_docs[doc_uuid] = {
                "doc_uuid": doc_uuid,
                "zoom": 1.0,
                "pan_x": 0.0,
                "pan_y": 0.0,
            }
            self._undo_stacks[doc_uuid] = deque(maxlen=self._max_undo)
            self._redo_stacks[doc_uuid] = deque(maxlen=self._max_undo)
        if self._bus is not None:
            self._bus.publish("dmt.editor.opened", {"doc_uuid": doc_uuid}, source="dmt")
        return dict(self._open_docs[doc_uuid])

    def close_document(self, doc_uuid: str) -> bool:
        """Close an open document tab and discard its undo/redo history."""
        require_non_empty_str(doc_uuid, "doc_uuid")
        if doc_uuid not in self._open_docs:
            return False
        del self._open_docs[doc_uuid]
        self._undo_stacks.pop(doc_uuid, None)
        self._redo_stacks.pop(doc_uuid, None)
        if self._bus is not None:
            self._bus.publish("dmt.editor.closed", {"doc_uuid": doc_uuid}, source="dmt")
        return True

    def get_open_documents(self) -> list[str]:
        """Return ordered list of currently open document UUIDs."""
        return list(self._open_docs.keys())

    def set_viewport(
        self,
        doc_uuid: str,
        zoom: float = 1.0,
        pan_x: float = 0.0,
        pan_y: float = 0.0,
    ) -> dict[str, Any]:
        """Update viewport zoom (> 0) and pan offsets for an open document."""
        require_non_empty_str(doc_uuid, "doc_uuid")
        if doc_uuid not in self._open_docs:
            raise StateError(f"Document is not open: {doc_uuid}")
        z = require_positive(zoom, "zoom")
        px = require_finite(pan_x, "pan_x")
        py = require_finite(pan_y, "pan_y")
        self._open_docs[doc_uuid].update({"zoom": z, "pan_x": px, "pan_y": py})
        viewport = dict(self._open_docs[doc_uuid])
        if self._bus is not None:
            self._bus.publish("dmt.editor.viewport", dict(viewport), source="dmt")
        return viewport

    def get_viewport(self, doc_uuid: str) -> dict[str, Any]:
        """Return viewport state for an open document."""
        require_non_empty_str(doc_uuid, "doc_uuid")
        if doc_uuid not in self._open_docs:
            raise StateError(f"Document is not open: {doc_uuid}")
        return dict(self._open_docs[doc_uuid])

    def push_undo_snapshot(
        self,
        doc_uuid: str,
        state: dict[str, Any],
        label: str = "",
    ) -> None:
        """Push a deep-copied state snapshot onto the undo stack and clear redo."""
        require_non_empty_str(doc_uuid, "doc_uuid")
        if doc_uuid not in self._open_docs:
            raise StateError(f"Document is not open: {doc_uuid}")
        if not isinstance(state, dict):
            raise ValidationError("state must be a dictionary")
        if not isinstance(label, str):
            raise ValidationError("label must be a string")
        entry = {
            "label": label,
            "state": copy.deepcopy(state),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        self._undo_stacks[doc_uuid].append(entry)
        self._redo_stacks[doc_uuid].clear()

    def undo(self, doc_uuid: str, strict: bool = False) -> dict[str, Any] | None:
        """Pop the latest undo snapshot (returns {'label', 'state', 'timestamp'})."""
        require_non_empty_str(doc_uuid, "doc_uuid")
        if doc_uuid not in self._open_docs:
            raise StateError(f"Document is not open: {doc_uuid}")
        stack = self._undo_stacks[doc_uuid]
        if not stack:
            if strict:
                raise StateError(f"Undo stack is empty for document: {doc_uuid}")
            return None
        entry = stack.pop()
        self._redo_stacks[doc_uuid].append(entry)
        if self._bus is not None:
            self._bus.publish(
                "dmt.editor.undo",
                {"doc_uuid": doc_uuid, "label": entry["label"]},
                source="dmt",
            )
        return copy.deepcopy(entry)

    def redo(self, doc_uuid: str, strict: bool = False) -> dict[str, Any] | None:
        """Pop the latest redo snapshot (returns {'label', 'state', 'timestamp'})."""
        require_non_empty_str(doc_uuid, "doc_uuid")
        if doc_uuid not in self._open_docs:
            raise StateError(f"Document is not open: {doc_uuid}")
        stack = self._redo_stacks[doc_uuid]
        if not stack:
            if strict:
                raise StateError(f"Redo stack is empty for document: {doc_uuid}")
            return None
        entry = stack.pop()
        self._undo_stacks[doc_uuid].append(entry)
        if self._bus is not None:
            self._bus.publish(
                "dmt.editor.redo",
                {"doc_uuid": doc_uuid, "label": entry["label"]},
                source="dmt",
            )
        return copy.deepcopy(entry)

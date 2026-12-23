"""PCB selection controls integrated with DMT_SelectControl."""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import BaseModel

from jlceda.core.errors import NotFoundError, StateError, ValidationError
from jlceda.core.validation import require_non_empty_str
from jlceda.dmt.controls import DMT_SelectControl
from jlceda.pcb.document import PCB_Document


class PCB_SelectControl:
    """Selection controller bound to an active PCB_Document."""

    def __init__(self, dmt_select: DMT_SelectControl | None = None) -> None:
        self._dmt_select = dmt_select if dmt_select is not None else DMT_SelectControl()
        self._doc: PCB_Document | None = None

    def bind_document(self, doc: PCB_Document) -> None:
        """Bind a PCB_Document and mark it active in DMT_SelectControl."""
        if not isinstance(doc, PCB_Document):
            raise ValidationError("doc must be a PCB_Document instance")
        self._doc = doc
        self._dmt_select.set_active_document(doc.doc_uuid)

    def _require_doc(self) -> PCB_Document:
        if self._doc is None:
            raise StateError("No PCB_Document is bound to PCB_SelectControl")
        return self._doc

    def select_primitives(
        self,
        primitive_uuids: Sequence[str],
        append: bool = False,
    ) -> list[str]:
        """Validate primitive UUIDs against the bound board and select them."""
        doc = self._require_doc()
        for uid in primitive_uuids:
            doc.get_primitive(uid)
        return self._dmt_select.select(doc.doc_uuid, primitive_uuids, append=append)

    def select_by_net(self, net_name: str) -> list[str]:
        """Select all PCB primitives and pads belonging to net_name."""
        doc = self._require_doc()
        require_non_empty_str(net_name, "net_name")
        matched = doc.list_primitives(net_name=net_name)
        uuids = [getattr(prim, "uuid") for prim in matched]
        return self._dmt_select.select(doc.doc_uuid, uuids, append=False)

    def select_by_layer(self, layer: int) -> list[str]:
        """Select all PCB primitives residing on or spanning the given layer."""
        doc = self._require_doc()
        if isinstance(layer, bool) or not isinstance(layer, int):
            raise ValidationError(f"layer must be an integer, got {type(layer).__name__}")
        matched = doc.list_primitives(layer=layer)
        uuids = [getattr(prim, "uuid") for prim in matched]
        return self._dmt_select.select(doc.doc_uuid, uuids, append=False)

    def get_selected_primitives(self) -> list[BaseModel]:
        """Return resolved primitive objects currently selected on the bound board."""
        doc = self._require_doc()
        selected_uuids = self._dmt_select.get_selected(doc.doc_uuid)
        primitives: list[BaseModel] = []
        for uid in selected_uuids:
            try:
                primitives.append(doc.get_primitive(uid))
            except NotFoundError:
                continue
        return primitives

    def clear(self) -> None:
        """Clear selection on the bound PCB document."""
        doc = self._require_doc()
        self._dmt_select.deselect(doc.doc_uuid, None)

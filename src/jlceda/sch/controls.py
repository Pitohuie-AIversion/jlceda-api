"""Schematic selection controls integrated with DMT_SelectControl."""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import BaseModel

from jlceda.core.errors import NotFoundError, StateError, ValidationError
from jlceda.dmt.controls import DMT_SelectControl
from jlceda.sch.document import SCH_Document
from jlceda.sch.primitives import SCH_PrimitiveComponent


class SCH_SelectControl:
    """Selection controller bound to an active SCH_Document."""

    def __init__(self, dmt_select: DMT_SelectControl | None = None) -> None:
        self._dmt_select = dmt_select if dmt_select is not None else DMT_SelectControl()
        self._doc: SCH_Document | None = None

    def bind_document(self, doc: SCH_Document) -> None:
        """Bind an SCH_Document and mark it active in DMT_SelectControl."""
        if not isinstance(doc, SCH_Document):
            raise ValidationError("doc must be an SCH_Document instance")
        self._doc = doc
        self._dmt_select.set_active_document(doc.doc_uuid)

    def _require_doc(self) -> SCH_Document:
        if self._doc is None:
            raise StateError("No SCH_Document is bound to SCH_SelectControl")
        return self._doc

    def select_primitives(
        self,
        primitive_uuids: Sequence[str],
        append: bool = False,
    ) -> list[str]:
        """Validate primitive UUIDs against the bound schematic and select them."""
        doc = self._require_doc()
        for uid in primitive_uuids:
            doc.get_primitive(uid)
        return self._dmt_select.select(doc.doc_uuid, primitive_uuids, append=append)

    def select_components(self, designators: Sequence[str] | None = None) -> list[str]:
        """Select components on the bound sheet (all components if designators is None)."""
        doc = self._require_doc()
        components = [
            p for p in doc.list_primitives("component") if isinstance(p, SCH_PrimitiveComponent)
        ]
        if designators is None:
            target_uuids = [c.uuid for c in components]
        else:
            allowed = set(designators)
            target_uuids = [c.uuid for c in components if c.designator in allowed]
        return self._dmt_select.select(doc.doc_uuid, target_uuids, append=False)

    def get_selected_primitives(self) -> list[BaseModel]:
        """Return resolved primitive objects currently selected on the bound sheet."""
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
        """Clear selection on the bound schematic document."""
        doc = self._require_doc()
        self._dmt_select.deselect(doc.doc_uuid, None)

"""One-click synchronization of local ``jlceda`` projects onto a live EasyEDA Pro canvas."""

from __future__ import annotations

import math
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from jlceda.core.errors import BridgeError, NotFoundError, StateError, ValidationError
from jlceda.core.geometry import Point2D
from jlceda.dmt.models import DMT_ProjectInfo
from jlceda.eda import EdaAPI
from jlceda.lib.models import PadShape, PadType
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.live.models import LiveProjectInfo, LiveSyncResult
from jlceda.live.pcb import _REGION_ALLOWED_LAYER_IDS, LivePcbClient
from jlceda.live.sch import LiveSchClient, _orthogonalize_points
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.layers import PCB_LayerId
from jlceda.pcb.primitives import (
    PCB_PrimitiveArc,
    PCB_PrimitiveComponent,
    PCB_PrimitiveHole,
    PCB_PrimitiveLine,
    PCB_PrimitivePad,
    PCB_PrimitivePour,
    PCB_PrimitiveRegion,
    PCB_PrimitiveText,
    PCB_PrimitiveVia,
)
from jlceda.sch.document import SCH_Document
from jlceda.sch.primitives import (
    SCH_PrimitiveArc,
    SCH_PrimitiveBus,
    SCH_PrimitiveCircle,
    SCH_PrimitiveComponent,
    SCH_PrimitiveLine,
    SCH_PrimitiveNetFlag,
    SCH_PrimitiveNetPort,
    SCH_PrimitivePolygon,
    SCH_PrimitiveRectangle,
    SCH_PrimitiveText,
    SCH_PrimitiveWire,
)

if TYPE_CHECKING:
    from jlceda.live.client import LiveEdaClient

_VALID_SYNC_MODES = frozenset({"replace", "upsert"})
_PCB_REPLACE_DELETE_ORDER: tuple[tuple[str, str], ...] = (
    ("component", "pcb_components"),
    ("pad", "pcb_pads"),
    ("line", "pcb_tracks"),
    ("arc", "pcb_arcs"),
    ("via", "pcb_vias"),
    ("pour", "pcb_pours"),
    ("region", "pcb_regions"),
    ("string", "pcb_texts"),
    ("polyline", "pcb_polylines"),
)


def _round_num(value: float, digits: int = 3) -> float:
    return round(float(value), digits)


def _map_sch_stroke_index(width_mm: float) -> int:
    return max(1, min(10, int(round(float(width_mm) / 0.25))))


def _map_pad_shape(shape: PadShape) -> Literal["ELLIPSE", "RECT", "OVAL", "POLYGON"]:
    if shape == PadShape.RECT:
        return "RECT"
    if shape == PadShape.ROUND:
        return "ELLIPSE"
    if shape == PadShape.OVAL:
        return "OVAL"
    return "POLYGON"


def _map_region_rule_type(region_type: str) -> list[int]:
    upper = region_type.strip().upper()
    if upper == "CUTOUT":
        return [1]
    if upper == "SOLID":
        return [0]
    return [2, 5]


def _normalize_source(
    source: EdaAPI | DMT_ProjectInfo | Path | str,
) -> tuple[str, list[SCH_Document], list[PCB_Document], LIB_LibrariesList]:
    if isinstance(source, EdaAPI):
        lib_registry = source.lib_LibrariesList
        if source.dmt_Project.is_open():
            proj_info = source.dmt_Project.get_project_info()
            sch_docs: list[SCH_Document] = []
            for sch in proj_info.schematics:
                for page in sch.pages:
                    if page.uuid == source._bound_schematic_page_uuid:
                        sch_docs.append(source.sch_Document)
                    elif page.document_data:
                        sch_docs.append(SCH_Document.from_dict(page.document_data))
                    else:
                        sch_docs.append(
                            SCH_Document(
                                doc_uuid=page.uuid,
                                name=page.name,
                                sheet_number=page.sheet_number,
                            )
                        )
            pcb_docs: list[PCB_Document] = []
            for brd in proj_info.boards:
                if brd.uuid == source._bound_board_uuid:
                    pcb_docs.append(source.pcb_Document)
                elif brd.document_data:
                    pcb_docs.append(PCB_Document.from_dict(brd.document_data))
                else:
                    pcb_docs.append(PCB_Document(doc_uuid=brd.uuid, name=brd.name))
            return (proj_info.name, sch_docs, pcb_docs, lib_registry)

        proj_name = source.pcb_Document.name or source.sch_Document.name or "EdaProject"
        return (proj_name, [source.sch_Document], [source.pcb_Document], lib_registry)

    if isinstance(source, DMT_ProjectInfo):
        lib_registry = LIB_LibrariesList(include_standard_parts=True)
        if source.libraries:
            lib_registry.import_library(source.libraries, overwrite=True)
        sch_docs = []
        for sch in source.schematics:
            for page in sch.pages:
                if page.document_data:
                    sch_docs.append(SCH_Document.from_dict(page.document_data))
                else:
                    sch_docs.append(
                        SCH_Document(
                            doc_uuid=page.uuid,
                            name=page.name,
                            sheet_number=page.sheet_number,
                        )
                    )
        pcb_docs = []
        for brd in source.boards:
            if brd.document_data:
                pcb_docs.append(PCB_Document.from_dict(brd.document_data))
            else:
                pcb_docs.append(PCB_Document(doc_uuid=brd.uuid, name=brd.name))
        return (source.name, sch_docs, pcb_docs, lib_registry)

    if isinstance(source, (Path, str)):
        raw_str = str(source).strip()
        if not raw_str:
            raise ValidationError("Project archive path must not be empty")
        loader = EdaAPI()
        proj_info = loader.load_project(source)
        return _normalize_source(loader)

    raise ValidationError(
        f"Unsupported sync source {type(source).__name__}; expected EdaAPI, DMT_ProjectInfo, or .epro Path/str",
        details={"source_type": type(source).__name__},
    )


def _inc(counts: dict[str, int], key: str, amount: int = 1) -> None:
    if amount > 0:
        counts[key] = counts.get(key, 0) + amount


def _is_standalone_net_label_attr(item: dict[str, Any]) -> bool:
    if item.get("parentPrimitiveId"):
        return False
    if "key" in item and item.get("key") is not None:
        key_upper = str(item.get("key")).strip().upper()
        if key_upper not in ("", "NET", "NETLABEL", "NET_LABEL", "NAME"):
            return False
    return True


def _extract_attr_net_name(item: dict[str, Any]) -> str:
    return str(item.get("value") or item.get("net") or item.get("name") or "")


class LiveProjectSync:
    """Synchronizes a local ``EdaAPI``, ``DMT_ProjectInfo``, or ``.epro`` project to the live canvas."""

    def __init__(self, client: LiveEdaClient) -> None:
        if not hasattr(client, "sch") or not hasattr(client, "pcb"):
            raise ValidationError("client must be a LiveEdaClient instance")
        self._client = client
        # Local models are always in mm; ensure mm-unit proxies even if client.coord_unit == 'native'.
        if client.coord_unit == "mm":
            self._sch = client.sch
            self._pcb = client.pcb
        else:
            self._sch = LiveSchClient(client.transport, coord_unit="mm")
            self._pcb = LivePcbClient(client.transport, coord_unit="mm")

    def sync(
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
        """Execute project synchronization onto the currently open live EasyEDA Pro project."""
        if mode not in _VALID_SYNC_MODES:
            raise ValidationError(
                f"Unsupported sync mode {mode!r}; expected 'replace' or 'upsert'",
                details={"mode": mode},
            )

        started = time.perf_counter()
        project_name, sch_docs, pcb_docs, lib_registry = _normalize_source(source)

        live_project = self._client.get_project_info()
        if live_project is None:
            raise StateError(
                "No EasyEDA Pro project is currently open in the live desktop session",
                details={"source_project": project_name},
            )

        created_counts: dict[str, int] = {}
        updated_counts: dict[str, int] = {}
        deleted_counts: dict[str, int] = {}
        fallback_components: list[str] = []
        warnings: list[str] = []
        device_cache: dict[tuple[str | None, str], dict[str, Any] | None] = {}

        schematic_pages_synced = 0
        boards_synced = 0
        created_sch_uuids: list[str] = []
        created_pcb_uuids: list[str] = []

        if sync_schematic and sch_docs:
            target_pages = self._resolve_target_schematic_pages(
                sch_docs,
                live_project=live_project,
                create_missing_documents=create_missing_documents,
                warnings=warnings,
                created_sch_uuids=created_sch_uuids,
            )
            for local_doc, page_uuid in zip(sch_docs, target_pages):
                if page_uuid is None:
                    continue
                self._ensure_document_ready(page_uuid, open_documents=open_documents)
                self._sync_schematic_page(
                    local_doc,
                    page_uuid=page_uuid,
                    live_project=live_project,
                    lib_registry=lib_registry,
                    mode=mode,
                    resolve_library=resolve_library,
                    device_cache=device_cache,
                    created_counts=created_counts,
                    updated_counts=updated_counts,
                    deleted_counts=deleted_counts,
                    fallback_components=fallback_components,
                    warnings=warnings,
                )
                schematic_pages_synced += 1
                if save_after_sync:
                    self._sch.save()

        if sync_pcb and pcb_docs:
            target_pcbs = self._resolve_target_pcb_boards(
                pcb_docs,
                live_project=live_project,
                create_missing_documents=create_missing_documents,
                warnings=warnings,
                created_sch_uuids=created_sch_uuids,
                created_pcb_uuids=created_pcb_uuids,
            )
            for local_brd, pcb_uuid in zip(pcb_docs, target_pcbs):
                if pcb_uuid is None:
                    continue
                self._ensure_document_ready(pcb_uuid, open_documents=open_documents)
                self._sync_pcb_board(
                    local_brd,
                    lib_registry=lib_registry,
                    mode=mode,
                    resolve_library=resolve_library,
                    device_cache=device_cache,
                    created_counts=created_counts,
                    updated_counts=updated_counts,
                    deleted_counts=deleted_counts,
                    fallback_components=fallback_components,
                    warnings=warnings,
                )
                boards_synced += 1
                if save_after_sync:
                    self._pcb.save()

        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return LiveSyncResult(
            project_name=project_name,
            mode=mode,
            schematic_pages_synced=schematic_pages_synced,
            boards_synced=boards_synced,
            created_counts=created_counts,
            updated_counts=updated_counts,
            deleted_counts=deleted_counts,
            fallback_components=fallback_components,
            warnings=warnings,
            elapsed_ms=elapsed_ms,
        )

    # ------------------------------------------------------------------
    # Document Resolution & Readiness
    # ------------------------------------------------------------------

    def _ensure_document_ready(self, document_uuid: str, *, open_documents: bool) -> None:
        if open_documents:
            self._client.open_document(document_uuid, wait_ready=True)
            return
        current = self._client.get_current_document()
        if current is None or current.uuid != document_uuid:
            self._client.open_document(document_uuid, wait_ready=True)
        else:
            self._client.invoke_api(
                "dmt_EditorControl.waitForDocumentReady",
                current.tab_id or document_uuid,
                10000,
            )

    def _list_live_schematics(self, live_project: LiveProjectInfo) -> list[dict[str, Any]]:
        try:
            raw = self._client.invoke_api("dmt_Schematic.getAllSchematicsInfo")
            if isinstance(raw, list):
                return [dict(item) for item in raw if isinstance(item, dict)]
        except BridgeError:
            pass
        schematics: list[dict[str, Any]] = []
        for item in live_project.items:
            sch = item.get("schematic")
            if isinstance(sch, dict) and sch.get("uuid"):
                schematics.append(dict(sch))
            elif item.get("itemType") == "SCHEMATIC" and item.get("uuid"):
                schematics.append(dict(item))
        return schematics

    def _list_live_pcbs(self, live_project: LiveProjectInfo) -> list[dict[str, Any]]:
        try:
            raw = self._client.invoke_api("dmt_Pcb.getAllPcbsInfo")
            if isinstance(raw, list):
                return [dict(item) for item in raw if isinstance(item, dict)]
        except BridgeError:
            pass
        pcbs: list[dict[str, Any]] = []
        for item in live_project.items:
            pcb = item.get("pcb")
            if isinstance(pcb, dict) and pcb.get("uuid"):
                pcbs.append(dict(pcb))
            elif item.get("itemType") == "PCB" and item.get("uuid"):
                pcbs.append(dict(item))
        return pcbs

    def _resolve_target_schematic_pages(
        self,
        local_docs: list[SCH_Document],
        *,
        live_project: LiveProjectInfo,
        create_missing_documents: bool,
        warnings: list[str],
        created_sch_uuids: list[str],
    ) -> list[str | None]:
        live_schematics = self._list_live_schematics(live_project)
        live_pages: list[tuple[str, str, str]] = []  # (sch_uuid, page_uuid, page_name)
        for sch in live_schematics:
            sch_uuid = str(sch.get("uuid") or "")
            pages = sch.get("page")
            if isinstance(pages, list):
                for pg in pages:
                    if isinstance(pg, dict) and pg.get("uuid"):
                        live_pages.append((sch_uuid, str(pg["uuid"]), str(pg.get("name") or "")))

        current_doc = self._client.get_current_document()
        active_sch_page_uuid = (
            current_doc.uuid if current_doc is not None and current_doc.document_type == 1 else None
        )

        if not live_pages and not create_missing_documents:
            raise StateError(
                "No schematic page found in live EasyEDA Pro project; "
                "set create_missing_documents=True to create one",
                details={"project_uuid": live_project.uuid},
            )

        used_page_uuids: set[str] = set()
        resolved: list[str | None] = []
        primary_sch_uuid: str | None = live_schematics[0]["uuid"] if live_schematics else None

        for idx, local_doc in enumerate(local_docs):
            matched_uuid: str | None = None
            target_name = local_doc.name.strip().lower()

            for sch_uuid, pg_uuid, pg_name in live_pages:
                if pg_uuid not in used_page_uuids and pg_name.strip().lower() == target_name:
                    matched_uuid = pg_uuid
                    primary_sch_uuid = primary_sch_uuid or sch_uuid
                    break

            if matched_uuid is None and idx == 0 and active_sch_page_uuid is not None:
                if active_sch_page_uuid not in used_page_uuids:
                    matched_uuid = active_sch_page_uuid

            if matched_uuid is None:
                for sch_uuid, pg_uuid, _ in live_pages:
                    if pg_uuid not in used_page_uuids:
                        matched_uuid = pg_uuid
                        primary_sch_uuid = primary_sch_uuid or sch_uuid
                        break

            if matched_uuid is None:
                if create_missing_documents:
                    if primary_sch_uuid is None:
                        new_sch = self._client.invoke_api("dmt_Schematic.createSchematic")
                        self._client.invoke_api("dmt_Project.waitForReady")
                        if not isinstance(new_sch, str) or not new_sch:
                            raise BridgeError("dmt_Schematic.createSchematic failed to create schematic")
                        primary_sch_uuid = new_sch
                        created_sch_uuids.append(new_sch)
                        sch_info = self._client.invoke_api("dmt_Schematic.getSchematicInfo", new_sch)
                        pages_list = sch_info.get("page") if isinstance(sch_info, dict) else None
                        if isinstance(pages_list, list) and pages_list and isinstance(pages_list[0], dict):
                            matched_uuid = str(pages_list[0].get("uuid") or "")
                    if not matched_uuid:
                        new_pg = self._client.invoke_api(
                            "dmt_Schematic.createSchematicPage", primary_sch_uuid
                        )
                        self._client.invoke_api("dmt_Project.waitForReady")
                        if not isinstance(new_pg, str) or not new_pg:
                            raise BridgeError(
                                f"dmt_Schematic.createSchematicPage failed for schematic {primary_sch_uuid!r}"
                            )
                        matched_uuid = new_pg
                else:
                    warnings.append(
                        f"Skipped schematic page {local_doc.name!r}: no unused live page and create_missing_documents=False"
                    )
                    resolved.append(None)
                    continue

            used_page_uuids.add(matched_uuid)
            resolved.append(matched_uuid)

        return resolved

    def _resolve_target_pcb_boards(
        self,
        local_boards: list[PCB_Document],
        *,
        live_project: LiveProjectInfo,
        create_missing_documents: bool,
        warnings: list[str],
        created_sch_uuids: list[str],
        created_pcb_uuids: list[str],
    ) -> list[str | None]:
        live_pcbs = self._list_live_pcbs(live_project)
        current_doc = self._client.get_current_document()
        active_pcb_uuid = (
            current_doc.uuid if current_doc is not None and current_doc.document_type == 3 else None
        )

        if not live_pcbs and not create_missing_documents:
            raise StateError(
                "No PCB board found in live EasyEDA Pro project; "
                "set create_missing_documents=True to create one",
                details={"project_uuid": live_project.uuid},
            )

        live_schematics = self._list_live_schematics(live_project)
        link_sch_uuid = (
            created_sch_uuids[0]
            if created_sch_uuids
            else (str(live_schematics[0]["uuid"]) if live_schematics else None)
        )

        used_pcb_uuids: set[str] = set()
        resolved: list[str | None] = []

        for idx, local_brd in enumerate(local_boards):
            matched_uuid: str | None = None
            target_name = local_brd.name.strip().lower()

            for item in live_pcbs:
                puuid = str(item.get("uuid") or "")
                pname = str(item.get("name") or "").strip().lower()
                if puuid and puuid not in used_pcb_uuids and pname == target_name:
                    matched_uuid = puuid
                    break

            if matched_uuid is None and idx == 0 and active_pcb_uuid is not None:
                if active_pcb_uuid not in used_pcb_uuids:
                    matched_uuid = active_pcb_uuid

            if matched_uuid is None:
                for item in live_pcbs:
                    puuid = str(item.get("uuid") or "")
                    if puuid and puuid not in used_pcb_uuids:
                        matched_uuid = puuid
                        break

            if matched_uuid is None:
                if create_missing_documents:
                    new_pcb = self._client.invoke_api("dmt_Pcb.createPcb")
                    self._client.invoke_api("dmt_Project.waitForReady")
                    if not isinstance(new_pcb, str) or not new_pcb:
                        raise BridgeError("dmt_Pcb.createPcb failed to create PCB")
                    matched_uuid = new_pcb
                    created_pcb_uuids.append(new_pcb)
                    try:
                        pcb_info = self._client.invoke_api("dmt_Pcb.getPcbInfo", new_pcb)
                        has_board = isinstance(pcb_info, dict) and bool(pcb_info.get("parentBoardName"))
                    except BridgeError:
                        has_board = False
                    if not has_board and link_sch_uuid is not None:
                        self._client.invoke_api("dmt_Board.createBoard", link_sch_uuid, new_pcb)
                        self._client.invoke_api("dmt_Project.waitForReady")
                else:
                    warnings.append(
                        f"Skipped PCB board {local_brd.name!r}: no unused live PCB and create_missing_documents=False"
                    )
                    resolved.append(None)
                    continue

            used_pcb_uuids.add(matched_uuid)
            resolved.append(matched_uuid)

        return resolved

    # ------------------------------------------------------------------
    # Library Resolution
    # ------------------------------------------------------------------

    def _resolve_device(
        self,
        *,
        lcsc_part: str | None,
        name: str,
        resolve_library: bool,
        device_cache: dict[tuple[str | None, str], dict[str, Any] | None],
    ) -> dict[str, Any] | None:
        if not resolve_library:
            return None
        clean_lcsc = lcsc_part.strip() if isinstance(lcsc_part, str) and lcsc_part.strip() else None
        clean_name = name.strip()
        cache_key = (clean_lcsc, clean_name)
        if cache_key in device_cache:
            return device_cache[cache_key]

        resolved: dict[str, Any] | None = None
        if clean_lcsc is not None:
            try:
                resolved = self._client.search_device_by_lcsc(clean_lcsc)
            except BridgeError:
                resolved = None

        if resolved is None and clean_name:
            try:
                candidates = self._client.search_devices(clean_name, limit=10)
            except BridgeError:
                candidates = []
            target_lower = clean_name.lower()
            for cand in candidates:
                cand_name = str(cand.get("name") or "").strip().lower()
                cand_mpn = str(cand.get("mpn") or "").strip().lower()
                cand_fp = str(cand.get("footprintName") or "").strip().lower()
                if cand_name == target_lower or cand_mpn == target_lower or cand_fp == target_lower:
                    resolved = cand
                    break

        device_cache[cache_key] = resolved
        return resolved

    # ------------------------------------------------------------------
    # Schematic Page Sync
    # ------------------------------------------------------------------

    def _resolve_page_source_identity(
        self,
        page_uuid: str | None,
        live_project: LiveProjectInfo | None,
    ) -> tuple[str, str, str] | None:
        if not page_uuid or live_project is None or not live_project.uuid:
            return None
        for sch in self._list_live_schematics(live_project):
            sch_name = str(sch.get("name") or "").strip()
            pages = sch.get("page")
            if not sch_name or not isinstance(pages, list):
                continue
            for pg in pages:
                if isinstance(pg, dict) and str(pg.get("uuid") or "") == page_uuid:
                    pg_name = str(pg.get("name") or "").strip()
                    if pg_name:
                        return (live_project.uuid, sch_name, pg_name)
        return None

    def _clear_schematic_page(
        self,
        deleted_counts: dict[str, int],
        warnings: list[str],
        *,
        page_uuid: str | None = None,
        live_project: LiveProjectInfo | None = None,
    ) -> None:
        existing_comps = self._sch.get_components()
        comp_ids = [c.primitive_id for c in existing_comps if c.primitive_id]
        if comp_ids:
            self._sch.delete_primitives(comp_ids, primitive_type="component")
            _inc(deleted_counts, "sch_components", len(comp_ids))

        try:
            raw_attrs = self._sch._invoke("sch_PrimitiveAttribute.getAll")
        except BridgeError:
            raw_attrs = None
        if isinstance(raw_attrs, list):
            standalone_attr_ids = [
                str(item["primitiveId"])
                for item in raw_attrs
                if isinstance(item, dict)
                and item.get("primitiveId")
                and _is_standalone_net_label_attr(item)
            ]
            if standalone_attr_ids:
                remaining_ids = list(standalone_attr_ids)
                identity = self._resolve_page_source_identity(page_uuid, live_project)
                if identity is not None:
                    proj_id, sch_name, pg_name = identity
                    removed_via_source = 0
                    next_remaining: list[str] = []
                    source_unavailable = False
                    for idx, aid in enumerate(standalone_attr_ids):
                        if source_unavailable:
                            next_remaining.append(aid)
                            continue
                        try:
                            res = self._client.invoke_api(
                                "sch_SourcePrimitiveAttribute.removeNetLabel",
                                {
                                    "projectId": proj_id,
                                    "schematicName": sch_name,
                                    "pageName": pg_name,
                                    "primitiveId": aid,
                                },
                            )
                            if res is True or (isinstance(res, dict) and res.get("ok") is True):
                                removed_via_source += 1
                            else:
                                next_remaining.append(aid)
                        except BridgeError:
                            source_unavailable = True
                            next_remaining.extend(standalone_attr_ids[idx:])
                            break
                    if removed_via_source > 0:
                        _inc(deleted_counts, "sch_net_labels", removed_via_source)
                        try:
                            self._sch._invoke("sch_Document.waitForAllDocsConsistent")
                        except BridgeError:
                            pass
                    remaining_ids = next_remaining

                if remaining_ids:
                    try:
                        del_res = self._sch._invoke("sch_PrimitiveAttribute.delete", remaining_ids)
                    except BridgeError:
                        del_res = False
                    if del_res is True:
                        _inc(deleted_counts, "sch_net_labels", len(remaining_ids))
                    else:
                        warnings.append(
                            f"Could not delete {len(remaining_ids)} standalone schematic net label(s): "
                            "sch_PrimitiveAttribute.delete() is a no-op and sch_SourcePrimitiveAttribute.removeNetLabel() "
                            "was unavailable or unsuccessful"
                        )

        existing_wires = self._sch.get_wires()
        wire_ids = [w.primitive_id for w in existing_wires if w.primitive_id]
        if wire_ids:
            self._sch.delete_primitives(wire_ids, primitive_type="wire")
            _inc(deleted_counts, "sch_wires", len(wire_ids))

        existing_texts = self._sch.get_texts()
        text_ids = [t.primitive_id for t in existing_texts if t.primitive_id]
        if text_ids:
            self._sch.delete_primitives(text_ids, primitive_type="text")
            _inc(deleted_counts, "sch_texts", len(text_ids))

        for shape_kind in ("rectangle", "circle", "arc", "polygon", "bus"):
            existing_shapes = self._sch.get_shapes(shape_kind)
            shape_ids = [s.primitive_id for s in existing_shapes if s.primitive_id]
            if shape_ids:
                self._sch.delete_primitives(shape_ids, primitive_type=shape_kind)
                _inc(deleted_counts, f"sch_{shape_kind}s", len(shape_ids))

    def _draw_sch_fallback_component(
        self,
        comp: SCH_PrimitiveComponent,
        *,
        existing_text_keys: set[tuple[str, float, float]],
        existing_rect_keys: set[tuple[float, float, float, float]],
        created_counts: dict[str, int],
        fallback_components: list[str],
        warnings: list[str],
    ) -> None:
        if comp.designator not in fallback_components:
            fallback_components.append(comp.designator)
        warnings.append(
            f"Schematic component {comp.designator!r} ({comp.name!r}) not resolved in live library; drew geometric symbol proxy"
        )

        if comp.pins:
            world_pins = [comp.world_pin_position(p.pin_number) for p in comp.pins]
            xs = [pt.x for pt in world_pins]
            ys = [pt.y for pt in world_pins]
            half_w = max(2.54, (max(xs) - min(xs)) * 0.35)
            half_h = max(2.54, (max(ys) - min(ys)) * 0.35)
        else:
            half_w = 5.08
            half_h = 5.08

        rx = _round_num(comp.x - half_w)
        ry = _round_num(comp.y - half_h)
        rw = _round_num(2.0 * half_w)
        rh = _round_num(2.0 * half_h)
        rect_key = (rx, ry, rw, rh)
        if rect_key not in existing_rect_keys:
            self._sch.create_rectangle(rx, ry, rw, rh, line_width=1)
            existing_rect_keys.add(rect_key)
            _inc(created_counts, "sch_shapes")

        label = f"{comp.designator} {comp.value}".strip() or comp.name
        label_key = (label, _round_num(comp.x), _round_num(comp.y))
        if label_key not in existing_text_keys:
            self._sch.create_text(label, comp.x, comp.y, rotation=comp.rotation)
            existing_text_keys.add(label_key)
            _inc(created_counts, "sch_texts")

        for pin in comp.pins:
            wpt = comp.world_pin_position(pin.pin_number)
            anchor_x = max(comp.x - half_w, min(comp.x + half_w, wpt.x))
            anchor_y = max(comp.y - half_h, min(comp.y + half_h, wpt.y))
            if abs(wpt.x - anchor_x) > 1e-4 or abs(wpt.y - anchor_y) > 1e-4:
                flat_stub = self._sch._points_to_canvas_flat(
                    [Point2D(x=anchor_x, y=anchor_y), wpt]
                )
                self._sch._invoke("sch_PrimitivePolygon.create", flat_stub, None, None, 1)
                _inc(created_counts, "sch_shapes")
            pin_label = pin.pin_number
            pin_key = (pin_label, _round_num(wpt.x), _round_num(wpt.y))
            if pin_key not in existing_text_keys:
                self._sch.create_text(pin_label, wpt.x, wpt.y, font_size=1.2)
                existing_text_keys.add(pin_key)
                _inc(created_counts, "sch_texts")

    def _sync_schematic_page(
        self,
        local_doc: SCH_Document,
        *,
        page_uuid: str | None = None,
        live_project: LiveProjectInfo | None = None,
        lib_registry: LIB_LibrariesList,
        mode: Literal["replace", "upsert"],
        resolve_library: bool,
        device_cache: dict[tuple[str | None, str], dict[str, Any] | None],
        created_counts: dict[str, int],
        updated_counts: dict[str, int],
        deleted_counts: dict[str, int],
        fallback_components: list[str],
        warnings: list[str],
    ) -> None:
        if mode == "replace":
            self._clear_schematic_page(
                deleted_counts,
                warnings,
                page_uuid=page_uuid,
                live_project=live_project,
            )

        existing_part_by_des: dict[str, Any] = {}
        existing_flag_keys: set[tuple[str, str, float, float]] = set()
        existing_label_keys: set[tuple[str, float, float]] = set()
        existing_wire_keys: set[tuple[str, tuple[tuple[float, float], ...]]] = set()
        existing_text_keys: set[tuple[str, float, float]] = set()
        existing_rect_keys: set[tuple[float, float, float, float]] = set()
        existing_circle_keys: set[tuple[float, float, float]] = set()
        existing_arc_keys: set[tuple[float, float, float, float]] = set()
        existing_poly_keys: set[tuple[tuple[float, float], ...]] = set()
        existing_bus_keys: set[tuple[str, tuple[tuple[float, float], ...]]] = set()

        if mode == "upsert":
            for comp in self._sch.get_components():
                if comp.component_type == "part" and comp.designator:
                    existing_part_by_des[comp.designator] = comp
                elif comp.component_type in ("netflag", "netport"):
                    existing_flag_keys.add(
                        (comp.component_type, comp.net, _round_num(comp.x), _round_num(comp.y))
                    )
            try:
                raw_attrs = self._sch._invoke("sch_PrimitiveAttribute.getAll")
                if isinstance(raw_attrs, list):
                    for item in raw_attrs:
                        if not isinstance(item, dict) or not _is_standalone_net_label_attr(item):
                            continue
                        net_name = _extract_attr_net_name(item)
                        if not net_name:
                            continue
                        ax = self._sch._from_canvas(item.get("x", 0.0))
                        ay = self._sch._from_canvas(item.get("y", 0.0))
                        existing_label_keys.add((net_name, _round_num(ax), _round_num(ay)))
            except BridgeError:
                pass
            for wire in self._sch.get_wires():
                pts_key = tuple((_round_num(p.x), _round_num(p.y)) for p in wire.points)
                existing_wire_keys.add((wire.net, pts_key))
            for txt in self._sch.get_texts():
                existing_text_keys.add((txt.text, _round_num(txt.x), _round_num(txt.y)))
            for shp in self._sch.get_shapes():
                d = shp.data
                if shp.kind == "rectangle":
                    existing_rect_keys.add(
                        (
                            _round_num(d.get("topLeftX", 0.0)),
                            _round_num(d.get("topLeftY", 0.0)),
                            _round_num(d.get("width", 0.0)),
                            _round_num(d.get("height", 0.0)),
                        )
                    )
                elif shp.kind == "circle":
                    existing_circle_keys.add(
                        (
                            _round_num(d.get("centerX", 0.0)),
                            _round_num(d.get("centerY", 0.0)),
                            _round_num(d.get("radius", 0.0)),
                        )
                    )
                elif shp.kind == "arc":
                    existing_arc_keys.add(
                        (
                            _round_num(d.get("startX", 0.0)),
                            _round_num(d.get("startY", 0.0)),
                            _round_num(d.get("endX", 0.0)),
                            _round_num(d.get("endY", 0.0)),
                        )
                    )
                elif shp.kind == "polygon":
                    pts = d.get("points") or []
                    existing_poly_keys.add(
                        tuple((_round_num(p["x"]), _round_num(p["y"])) for p in pts if isinstance(p, dict))
                    )
                elif shp.kind == "bus":
                    pts = d.get("points") or []
                    existing_bus_keys.add(
                        (
                            str(d.get("busName") or ""),
                            tuple((_round_num(p["x"]), _round_num(p["y"])) for p in pts if isinstance(p, dict)),
                        )
                    )

        for prim in local_doc.list_primitives():
            if isinstance(prim, SCH_PrimitiveComponent):
                is_virtual_power = prim.is_virtual and (
                    (prim.pins and prim.pins[0].net_override is not None)
                    or prim.name.upper().startswith("PWR_")
                )
                if is_virtual_power:
                    net_name = (
                        prim.pins[0].net_override
                        if prim.pins and prim.pins[0].net_override
                        else (prim.value or prim.name)
                    )
                    ident: Literal["Power", "Ground"] = (
                        "Ground"
                        if "GND" in net_name.upper() or "GND" in prim.name.upper()
                        else "Power"
                    )
                    flag_key = ("netflag", net_name, _round_num(prim.x), _round_num(prim.y))
                    if flag_key not in existing_flag_keys:
                        self._sch.create_net_flag(
                            ident,
                            net_name,
                            prim.x,
                            prim.y,
                            rotation=prim.rotation,
                            mirror=prim.mirrored,
                        )
                        existing_flag_keys.add(flag_key)
                        _inc(created_counts, "sch_net_flags")
                    continue

                if mode == "upsert" and prim.designator in existing_part_by_des:
                    existing_comp = existing_part_by_des[prim.designator]
                    self._sch.move_component(
                        existing_comp.primitive_id,
                        x=prim.x,
                        y=prim.y,
                        rotation=prim.rotation,
                    )
                    if prim.value != existing_comp.value:
                        self._sch._invoke(
                            "sch_PrimitiveComponent.modify",
                            existing_comp.primitive_id,
                            {"otherProperty": {"Value": prim.value}},
                        )
                    _inc(updated_counts, "sch_components")
                    continue

                lcsc_part = prim.attributes.get("lcsc_part") or prim.attributes.get("supplier_id")
                if not lcsc_part:
                    try:
                        dev_entry = lib_registry.get_device(prim.device_uuid)
                        lcsc_part = dev_entry.lcsc_part
                    except NotFoundError:
                        lcsc_part = None

                dev_dict = self._resolve_device(
                    lcsc_part=lcsc_part,
                    name=prim.name,
                    resolve_library=resolve_library,
                    device_cache=device_cache,
                )
                if dev_dict is not None:
                    self._sch.place_component(
                        dev_dict,
                        prim.x,
                        prim.y,
                        designator=prim.designator,
                        value=prim.value,
                        rotation=prim.rotation,
                        mirror=prim.mirrored,
                        add_into_bom=not prim.bom_exclude,
                        add_into_pcb=not prim.is_virtual,
                    )
                    _inc(created_counts, "sch_components")
                else:
                    self._draw_sch_fallback_component(
                        prim,
                        existing_text_keys=existing_text_keys,
                        existing_rect_keys=existing_rect_keys,
                        created_counts=created_counts,
                        fallback_components=fallback_components,
                        warnings=warnings,
                    )

            elif isinstance(prim, SCH_PrimitiveWire):
                routed = _orthogonalize_points(prim.points)
                wire_net = prim.net_name or ""
                wire_key = (wire_net, tuple((_round_num(p.x), _round_num(p.y)) for p in routed))
                if wire_key not in existing_wire_keys:
                    self._sch.create_wire(routed, net=prim.net_name, orthogonalize=False)
                    existing_wire_keys.add(wire_key)
                    _inc(created_counts, "sch_wires")

            elif isinstance(prim, SCH_PrimitiveNetFlag):
                if prim.flag_type == "NET_LABEL":
                    lbl_key = (prim.net_name, _round_num(prim.x), _round_num(prim.y))
                    if lbl_key not in existing_label_keys:
                        self._sch.create_net_label(prim.net_name, prim.x, prim.y)
                        existing_label_keys.add(lbl_key)
                        _inc(created_counts, "sch_net_labels")
                else:
                    ident_flag: Literal["Power", "Ground"] = (
                        "Power" if prim.flag_type == "POWER" else "Ground"
                    )
                    flag_key = ("netflag", prim.net_name, _round_num(prim.x), _round_num(prim.y))
                    if flag_key not in existing_flag_keys:
                        self._sch.create_net_flag(
                            ident_flag,
                            prim.net_name,
                            prim.x,
                            prim.y,
                            rotation=prim.rotation,
                        )
                        existing_flag_keys.add(flag_key)
                        _inc(created_counts, "sch_net_flags")

            elif isinstance(prim, SCH_PrimitiveNetPort):
                dir_map: dict[str, Literal["IN", "OUT", "BI"]] = {
                    "INPUT": "IN",
                    "OUTPUT": "OUT",
                    "BIDIRECTIONAL": "BI",
                }
                port_dir = dir_map.get(prim.direction, "BI")
                port_key = ("netport", prim.net_name, _round_num(prim.x), _round_num(prim.y))
                if port_key not in existing_flag_keys:
                    self._sch.create_net_port(port_dir, prim.net_name, prim.x, prim.y)
                    existing_flag_keys.add(port_key)
                    _inc(created_counts, "sch_net_ports")

            elif isinstance(prim, SCH_PrimitiveBus):
                routed_bus = _orthogonalize_points(prim.points)
                bus_key = (
                    prim.bus_name,
                    tuple((_round_num(p.x), _round_num(p.y)) for p in routed_bus),
                )
                if bus_key not in existing_bus_keys:
                    self._sch.create_bus(prim.bus_name, routed_bus)
                    existing_bus_keys.add(bus_key)
                    _inc(created_counts, "sch_shapes")

            elif isinstance(prim, SCH_PrimitiveText):
                txt_key = (prim.text, _round_num(prim.x), _round_num(prim.y))
                if txt_key not in existing_text_keys:
                    self._sch.create_text(
                        prim.text,
                        prim.x,
                        prim.y,
                        rotation=prim.rotation,
                        font_size=prim.font_size,
                    )
                    existing_text_keys.add(txt_key)
                    _inc(created_counts, "sch_texts")

            elif isinstance(prim, SCH_PrimitiveRectangle):
                rect_key = (
                    _round_num(prim.x),
                    _round_num(prim.y),
                    _round_num(prim.width),
                    _round_num(prim.height),
                )
                if rect_key not in existing_rect_keys:
                    self._sch.create_rectangle(
                        prim.x,
                        prim.y,
                        prim.width,
                        prim.height,
                        line_width=_map_sch_stroke_index(prim.stroke_width),
                    )
                    existing_rect_keys.add(rect_key)
                    _inc(created_counts, "sch_shapes")

            elif isinstance(prim, SCH_PrimitiveCircle):
                circ_key = (
                    _round_num(prim.center.x),
                    _round_num(prim.center.y),
                    _round_num(prim.radius),
                )
                if circ_key not in existing_circle_keys:
                    self._sch.create_circle(
                        prim.center.x,
                        prim.center.y,
                        prim.radius,
                        line_width=_map_sch_stroke_index(prim.width),
                    )
                    existing_circle_keys.add(circ_key)
                    _inc(created_counts, "sch_shapes")

            elif isinstance(prim, SCH_PrimitiveArc):
                sweep = prim.end_angle - prim.start_angle
                if abs(sweep) <= 1e-6:
                    warnings.append(f"Skipped zero-sweep schematic arc {prim.uuid}")
                    continue
                if abs(sweep) >= 360.0:
                    circ_key = (
                        _round_num(prim.center.x),
                        _round_num(prim.center.y),
                        _round_num(prim.radius),
                    )
                    if circ_key not in existing_circle_keys:
                        self._sch.create_circle(
                            prim.center.x,
                            prim.center.y,
                            prim.radius,
                            line_width=_map_sch_stroke_index(prim.width),
                        )
                        existing_circle_keys.add(circ_key)
                        _inc(created_counts, "sch_shapes")
                    continue
                a0 = math.radians(prim.start_angle)
                amid = math.radians(0.5 * (prim.start_angle + prim.end_angle))
                a1 = math.radians(prim.end_angle)
                start_pt = Point2D(
                    x=prim.center.x + prim.radius * math.cos(a0),
                    y=prim.center.y + prim.radius * math.sin(a0),
                )
                ref_pt = Point2D(
                    x=prim.center.x + prim.radius * math.cos(amid),
                    y=prim.center.y + prim.radius * math.sin(amid),
                )
                end_pt = Point2D(
                    x=prim.center.x + prim.radius * math.cos(a1),
                    y=prim.center.y + prim.radius * math.sin(a1),
                )
                arc_key = (
                    _round_num(start_pt.x),
                    _round_num(start_pt.y),
                    _round_num(end_pt.x),
                    _round_num(end_pt.y),
                )
                if arc_key not in existing_arc_keys:
                    self._sch.create_arc(
                        start_pt,
                        ref_pt,
                        end_pt,
                        line_width=_map_sch_stroke_index(prim.width),
                    )
                    existing_arc_keys.add(arc_key)
                    _inc(created_counts, "sch_shapes")

            elif isinstance(prim, SCH_PrimitivePolygon):
                poly_key = tuple((_round_num(p.x), _round_num(p.y)) for p in prim.points)
                if poly_key not in existing_poly_keys:
                    self._sch.create_polygon(
                        prim.points,
                        line_width=_map_sch_stroke_index(prim.stroke_width),
                    )
                    existing_poly_keys.add(poly_key)
                    _inc(created_counts, "sch_shapes")

            elif isinstance(prim, SCH_PrimitiveLine):
                line_key = (
                    (_round_num(prim.start.x), _round_num(prim.start.y)),
                    (_round_num(prim.end.x), _round_num(prim.end.y)),
                )
                if line_key not in existing_poly_keys:
                    flat_line = self._sch._points_to_canvas_flat([prim.start, prim.end])
                    self._sch._invoke(
                        "sch_PrimitivePolygon.create",
                        flat_line,
                        None,
                        None,
                        _map_sch_stroke_index(prim.width),
                    )
                    existing_poly_keys.add(line_key)
                    _inc(created_counts, "sch_shapes")

    # ------------------------------------------------------------------
    # PCB Board Sync
    # ------------------------------------------------------------------

    def _clear_pcb_board(self, deleted_counts: dict[str, int]) -> None:
        fetchers = {
            "component": lambda: [c.primitive_id for c in self._pcb.get_components() if c.primitive_id],
            "pad": lambda: [p.primitive_id for p in self._pcb.get_pads() if p.primitive_id],
            "line": lambda: [t.primitive_id for t in self._pcb.get_tracks() if t.primitive_id],
            "arc": lambda: [a.primitive_id for a in self._pcb.get_arcs() if a.primitive_id],
            "via": lambda: [v.primitive_id for v in self._pcb.get_vias() if v.primitive_id],
            "pour": lambda: [p.primitive_id for p in self._pcb.get_pours() if p.primitive_id],
            "region": lambda: [r.primitive_id for r in self._pcb.get_regions() if r.primitive_id],
            "string": lambda: [t.primitive_id for t in self._pcb.get_texts() if t.primitive_id],
            "polyline": lambda: [pl.primitive_id for pl in self._pcb.get_polylines() if pl.primitive_id],
        }
        for prim_type, count_key in _PCB_REPLACE_DELETE_ORDER:
            ids = fetchers[prim_type]()
            if ids:
                self._pcb.delete_primitives(ids, primitive_type=prim_type)
                _inc(deleted_counts, count_key, len(ids))

    def _draw_pcb_fallback_component(
        self,
        comp: PCB_PrimitiveComponent,
        *,
        existing_pad_keys: set[tuple[str, int, float, float, str]],
        existing_text_keys: set[tuple[str, int, float, float]],
        created_counts: dict[str, int],
        fallback_components: list[str],
        warnings: list[str],
    ) -> None:
        if comp.designator not in fallback_components:
            fallback_components.append(comp.designator)
        warnings.append(
            f"PCB component {comp.designator!r} ({comp.name!r}) not resolved in live library; drew pad+silkscreen fallback"
        )

        for pad in comp.pads:
            wpos = comp.world_pad_position(pad.pad_number)
            wrot = comp.world_pad_rotation(pad)
            is_drilled = pad.drill_diameter > 0.0 or pad.pad_type in (PadType.THT, PadType.NPTH)
            target_layer = int(PCB_LayerId.MULTI_LAYER) if is_drilled else int(pad.layer)
            pad_net = pad.net_name or ""
            pad_key = (
                pad.pad_number,
                target_layer,
                _round_num(wpos.x),
                _round_num(wpos.y),
                pad_net,
            )
            if pad_key not in existing_pad_keys:
                self._pcb.create_pad(
                    pad.pad_number,
                    wpos.x,
                    wpos.y,
                    layer=target_layer,
                    shape=_map_pad_shape(pad.shape),
                    width=pad.width,
                    height=pad.height,
                    drill_diameter=pad.drill_diameter,
                    rotation=wrot,
                    net=pad_net,
                    plated=(pad.pad_type != PadType.NPTH),
                    locked=comp.locked,
                )
                existing_pad_keys.add(pad_key)
                _inc(created_counts, "pcb_pads")

        silk_layer = (
            int(PCB_LayerId.BOTTOM_SILK)
            if comp.layer == int(PCB_LayerId.BOTTOM_LAYER)
            else int(PCB_LayerId.TOP_SILK)
        )
        silk_key = (comp.designator, silk_layer, _round_num(comp.x), _round_num(comp.y))
        if silk_key not in existing_text_keys:
            self._pcb.create_text(
                comp.designator,
                comp.x,
                comp.y,
                layer=silk_layer,
                font_size=1.0,
                line_width=0.15,
                rotation=comp.rotation,
                mirror=(comp.layer == int(PCB_LayerId.BOTTOM_LAYER)),
                locked=comp.locked,
            )
            existing_text_keys.add(silk_key)
            _inc(created_counts, "pcb_texts")

    def _sync_pcb_board(
        self,
        local_brd: PCB_Document,
        *,
        lib_registry: LIB_LibrariesList,
        mode: Literal["replace", "upsert"],
        resolve_library: bool,
        device_cache: dict[tuple[str | None, str], dict[str, Any] | None],
        created_counts: dict[str, int],
        updated_counts: dict[str, int],
        deleted_counts: dict[str, int],
        fallback_components: list[str],
        warnings: list[str],
    ) -> None:
        self._pcb.set_copper_layers(local_brd.copper_layers)

        if mode == "replace":
            self._clear_pcb_board(deleted_counts)

        existing_comp_by_des: dict[str, Any] = {}
        existing_pad_keys: set[tuple[str, int, float, float, str]] = set()
        existing_text_keys: set[tuple[str, int, float, float]] = set()
        existing_track_keys: set[tuple[int, str, tuple[float, float], tuple[float, float]]] = set()
        existing_arc_keys: set[tuple[int, str, float, float, float, float, float]] = set()
        existing_via_keys: set[tuple[float, float, str]] = set()
        existing_pour_keys: set[tuple[int, str, tuple[Any, ...]]] = set()
        existing_region_keys: set[tuple[int, str, tuple[Any, ...]]] = set()

        if mode == "upsert":
            for c in self._pcb.get_components():
                if c.designator:
                    existing_comp_by_des[c.designator] = c
            for p in self._pcb.get_pads():
                existing_pad_keys.add(
                    (p.pad_number, p.layer, _round_num(p.x), _round_num(p.y), p.net)
                )
            for t in self._pcb.get_texts():
                existing_text_keys.add((t.text, t.layer, _round_num(t.x), _round_num(t.y)))
            for tr in self._pcb.get_tracks():
                p1 = (_round_num(tr.start.x), _round_num(tr.start.y))
                p2 = (_round_num(tr.end.x), _round_num(tr.end.y))
                ordered = (p1, p2) if p1 <= p2 else (p2, p1)
                existing_track_keys.add((tr.layer, tr.net, ordered[0], ordered[1]))
            for ar in self._pcb.get_arcs():
                existing_arc_keys.add(
                    (
                        ar.layer,
                        ar.net,
                        _round_num(ar.start.x),
                        _round_num(ar.start.y),
                        _round_num(ar.end.x),
                        _round_num(ar.end.y),
                        _round_num(ar.arc_angle, 2),
                    )
                )
            for v in self._pcb.get_vias():
                existing_via_keys.add((_round_num(v.x), _round_num(v.y), v.net))
            for pr in self._pcb.get_pours():
                src_sig = tuple(
                    _round_num(item) if isinstance(item, (int, float)) else item
                    for item in pr.source
                )
                existing_pour_keys.add((pr.layer, pr.net, src_sig))
            for rg in self._pcb.get_regions():
                src_sig = tuple(
                    _round_num(item) if isinstance(item, (int, float)) else item
                    for item in rg.source
                )
                existing_region_keys.add((rg.layer, rg.region_name, src_sig))

        outline = local_brd.get_board_outline()
        if outline:
            self._pcb.set_board_outline(outline, replace=True)
            _inc(created_counts, "pcb_board_outline")

        for prim in local_brd.list_primitives():
            if isinstance(prim, PCB_PrimitiveComponent):
                if mode == "upsert" and prim.designator in existing_comp_by_des:
                    existing_comp = existing_comp_by_des[prim.designator]
                    self._pcb.move_component(
                        existing_comp.primitive_id,
                        x=prim.x,
                        y=prim.y,
                        rotation=prim.rotation,
                        layer=prim.layer,
                    )
                    if prim.value != existing_comp.value:
                        self._pcb._invoke(
                            "pcb_PrimitiveComponent.modify",
                            existing_comp.primitive_id,
                            {"otherProperty": {"Value": prim.value}},
                        )
                    _inc(updated_counts, "pcb_components")
                    continue

                lcsc_part = (
                    prim.lcsc_part
                    or prim.attributes.get("lcsc_part")
                    or prim.attributes.get("supplier_id")
                )
                dev_dict = self._resolve_device(
                    lcsc_part=lcsc_part,
                    name=prim.name,
                    resolve_library=resolve_library,
                    device_cache=device_cache,
                )
                if dev_dict is not None:
                    self._pcb.place_component(
                        dev_dict,
                        prim.x,
                        prim.y,
                        layer=prim.layer,
                        rotation=prim.rotation,
                        locked=prim.locked,
                        designator=prim.designator,
                        value=prim.value,
                    )
                    _inc(created_counts, "pcb_components")
                else:
                    self._draw_pcb_fallback_component(
                        prim,
                        existing_pad_keys=existing_pad_keys,
                        existing_text_keys=existing_text_keys,
                        created_counts=created_counts,
                        fallback_components=fallback_components,
                        warnings=warnings,
                    )

            elif isinstance(prim, PCB_PrimitiveLine):
                t_net = prim.net_name or ""
                p1 = (_round_num(prim.start.x), _round_num(prim.start.y))
                p2 = (_round_num(prim.end.x), _round_num(prim.end.y))
                ordered = (p1, p2) if p1 <= p2 else (p2, p1)
                t_key = (prim.layer, t_net, ordered[0], ordered[1])
                if t_key not in existing_track_keys:
                    self._pcb.create_track(
                        prim.start,
                        prim.end,
                        width=prim.width,
                        layer=prim.layer,
                        net=t_net,
                    )
                    existing_track_keys.add(t_key)
                    _inc(created_counts, "pcb_tracks")

            elif isinstance(prim, PCB_PrimitiveArc):
                sweep = prim.end_angle - prim.start_angle
                if abs(sweep) <= 1e-6:
                    warnings.append(f"Skipped zero-sweep PCB arc {prim.uuid}")
                    continue
                segments = 1 if abs(sweep) < 360.0 else max(2, math.ceil((abs(sweep) + 1e-6) / 359.0))
                sub_sweep = sweep / segments
                a_net = prim.net_name or ""
                for idx in range(segments):
                    a0 = prim.start_angle + idx * sub_sweep
                    a1 = prim.start_angle + (idx + 1) * sub_sweep
                    sx = prim.center.x + prim.radius * math.cos(math.radians(a0))
                    sy = prim.center.y + prim.radius * math.sin(math.radians(a0))
                    ex = prim.center.x + prim.radius * math.cos(math.radians(a1))
                    ey = prim.center.y + prim.radius * math.sin(math.radians(a1))
                    arc_key = (
                        prim.layer,
                        a_net,
                        _round_num(sx),
                        _round_num(sy),
                        _round_num(ex),
                        _round_num(ey),
                        _round_num(sub_sweep, 2),
                    )
                    if arc_key not in existing_arc_keys:
                        self._pcb.create_arc(
                            (sx, sy),
                            (ex, ey),
                            sub_sweep,
                            width=prim.width,
                            layer=prim.layer,
                            net=a_net,
                        )
                        existing_arc_keys.add(arc_key)
                        _inc(created_counts, "pcb_arcs")

            elif isinstance(prim, PCB_PrimitiveVia):
                v_net = prim.net_name or ""
                v_key = (_round_num(prim.x), _round_num(prim.y), v_net)
                if v_key not in existing_via_keys:
                    self._pcb.create_via(
                        prim.x,
                        prim.y,
                        diameter=prim.diameter,
                        hole_diameter=prim.drill_diameter,
                        net=v_net,
                    )
                    existing_via_keys.add(v_key)
                    _inc(created_counts, "pcb_vias")

            elif isinstance(prim, PCB_PrimitivePad):
                is_drilled = prim.drill_diameter > 0.0 or prim.pad_type in (
                    PadType.THT,
                    PadType.NPTH,
                )
                target_layer = int(PCB_LayerId.MULTI_LAYER) if is_drilled else int(prim.layer)
                p_net = prim.net_name or ""
                p_key = (
                    prim.pad_number,
                    target_layer,
                    _round_num(prim.x),
                    _round_num(prim.y),
                    p_net,
                )
                if p_key not in existing_pad_keys:
                    self._pcb.create_pad(
                        prim.pad_number,
                        prim.x,
                        prim.y,
                        layer=target_layer,
                        shape=_map_pad_shape(prim.shape),
                        width=prim.width,
                        height=prim.height,
                        drill_diameter=prim.drill_diameter,
                        rotation=prim.rotation,
                        net=p_net,
                        plated=(prim.pad_type != PadType.NPTH),
                    )
                    existing_pad_keys.add(p_key)
                    _inc(created_counts, "pcb_pads")

            elif isinstance(prim, PCB_PrimitivePour):
                poly_src = self._pcb._points_to_polygon_source(prim.points, close=True)
                converted_sig = tuple(
                    _round_num(item) if isinstance(item, (int, float)) else item
                    for item in self._pcb._convert_polygon_source_from_canvas(poly_src)
                )
                pour_key = (prim.layer, prim.net_name, converted_sig)
                if pour_key not in existing_pour_keys:
                    self._pcb.create_pour(
                        prim.points,
                        prim.net_name,
                        layer=prim.layer,
                        fill_method="solid",
                        priority=prim.priority,
                    )
                    existing_pour_keys.add(pour_key)
                    _inc(created_counts, "pcb_pours")

            elif isinstance(prim, PCB_PrimitiveRegion):
                target_layer = int(prim.layer)
                if target_layer not in _REGION_ALLOWED_LAYER_IDS:
                    warnings.append(
                        f"Remapped PCB region {prim.uuid} from layer {target_layer} "
                        f"to MULTI_LAYER ({int(PCB_LayerId.MULTI_LAYER)}) per TPCB_LayersOfRegion"
                    )
                    target_layer = int(PCB_LayerId.MULTI_LAYER)
                poly_src = self._pcb._points_to_polygon_source(prim.points, close=True)
                converted_sig = tuple(
                    _round_num(item) if isinstance(item, (int, float)) else item
                    for item in self._pcb._convert_polygon_source_from_canvas(poly_src)
                )
                reg_key = (target_layer, prim.region_type, converted_sig)
                if reg_key not in existing_region_keys:
                    self._pcb.create_region(
                        prim.points,
                        layer=target_layer,
                        rule_type=_map_region_rule_type(prim.region_type),
                        region_name=prim.region_type,
                    )
                    existing_region_keys.add(reg_key)
                    _inc(created_counts, "pcb_regions")

            elif isinstance(prim, PCB_PrimitiveText):
                t_key = (prim.text, prim.layer, _round_num(prim.x), _round_num(prim.y))
                if t_key not in existing_text_keys:
                    self._pcb.create_text(
                        prim.text,
                        prim.x,
                        prim.y,
                        layer=prim.layer,
                        font_size=prim.height,
                        line_width=prim.stroke_width,
                        rotation=prim.rotation,
                        mirror=prim.mirrored,
                    )
                    existing_text_keys.add(t_key)
                    _inc(created_counts, "pcb_texts")

            elif isinstance(prim, PCB_PrimitiveHole):
                hole_layer = int(PCB_LayerId.MULTI_LAYER)
                h_key = ("MH", hole_layer, _round_num(prim.x), _round_num(prim.y), "")
                if h_key not in existing_pad_keys:
                    self._pcb.create_pad(
                        "MH",
                        prim.x,
                        prim.y,
                        layer=hole_layer,
                        shape="ELLIPSE",
                        width=prim.diameter,
                        height=prim.diameter,
                        drill_diameter=prim.diameter,
                        net="",
                        plated=bool(prim.plated),
                    )
                    existing_pad_keys.add(h_key)
                    _inc(created_counts, "pcb_holes")

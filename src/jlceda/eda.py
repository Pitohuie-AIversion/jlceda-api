"""Unified EasyEDA Pro style `eda` facade (`EdaAPI`) and default singleton."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from jlceda.catalog import CatalogEntry, get_interface_catalog, verify_manifest
from jlceda.core.errors import ConflictError
from jlceda.core.validation import require_non_empty_str
from jlceda.dmt.controls import DMT_EditorControl, DMT_SelectControl
from jlceda.dmt.models import DMT_ProjectInfo
from jlceda.dmt.project import DMT_Project
from jlceda.lib.lcsc_online import LcscComponentBundle, LcscOnlineClient, LcscSearchHit
from jlceda.lib.models import LIB_Footprint
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.pcb.controls import PCB_SelectControl
from jlceda.pcb.dfm_deep import (
    DeepDfmRules,
    FabCapabilityProfile,
    PrototypeReviewReport,
)
from jlceda.pcb.document import PCB_Document
from jlceda.pcb.drc import PCB_DRC
from jlceda.pcb.layers import PCB_Layer
from jlceda.pcb.manufacture import PCB_ManufactureData
from jlceda.pcb.step_export import StepExportOptions, StepExportReport
from jlceda.pcb.viewer import BoardViewerOptions, BoardViewerSummary
from jlceda.sch.controls import SCH_SelectControl
from jlceda.sch.document import SCH_Document
from jlceda.sch.erc import SCH_DRC
from jlceda.sch.manufacture import SCH_ManufactureData
from jlceda.sch.netlist import SCH_Netlist
from jlceda.sch.viewer import SchematicViewerOptions, SchematicViewerSummary
from jlceda.sys.bridge import SYS_Bridge
from jlceda.sys.environment import SYS_Environment
from jlceda.sys.events import SYS_MessageBus
from jlceda.sys.file_manager import SYS_FileManager
from jlceda.sys.storage import SYS_Storage
from jlceda.sys.ui import SYS_Dialog, SYS_ToastMessage


class EdaAPI:
    """Unified facade exposing EasyEDA Pro compatible `sys`, `dmt`, `lib`, `sch`, and `pcb` domains."""

    def __init__(
        self,
        workspace_root: Path | str | None = None,
        storage_path: Path | str | None = None,
        include_standard_parts: bool = True,
    ) -> None:
        """Initialize EdaAPI facade and all domain controllers."""
        self._include_standard_parts = bool(include_standard_parts)

        # System domain
        self.sys_Environment: SYS_Environment = SYS_Environment(workspace_root=workspace_root)
        self.sys_FileManager: SYS_FileManager = SYS_FileManager(self.sys_Environment)
        self.sys_Storage: SYS_Storage = SYS_Storage(storage_path=storage_path)
        self.sys_MessageBus: SYS_MessageBus = SYS_MessageBus()
        self.sys_ToastMessage: SYS_ToastMessage = SYS_ToastMessage(bus=self.sys_MessageBus)
        self.sys_Dialog: SYS_Dialog = SYS_Dialog(bus=self.sys_MessageBus)
        self.sys_Bridge: SYS_Bridge = SYS_Bridge()

        # Document management domain
        self.dmt_Project: DMT_Project = DMT_Project(
            file_manager=self.sys_FileManager,
            bus=self.sys_MessageBus,
        )
        self.dmt_SelectControl: DMT_SelectControl = DMT_SelectControl(bus=self.sys_MessageBus)
        self.dmt_EditorControl: DMT_EditorControl = DMT_EditorControl(bus=self.sys_MessageBus)

        # Library domain
        self.lib_LibrariesList: LIB_LibrariesList = LIB_LibrariesList(
            include_standard_parts=self._include_standard_parts
        )

        # Schematic domain
        self.sch_Document: SCH_Document = SCH_Document()
        self.sch_SelectControl: SCH_SelectControl = SCH_SelectControl(
            dmt_select=self.dmt_SelectControl
        )
        self.sch_SelectControl.bind_document(self.sch_Document)
        self.sch_Netlist: SCH_Netlist = SCH_Netlist()
        self.sch_DRC: SCH_DRC = SCH_DRC()
        self.sch_ManufactureData: SCH_ManufactureData = SCH_ManufactureData()

        # PCB domain
        self.pcb_Document: PCB_Document = PCB_Document()
        self.pcb_SelectControl: PCB_SelectControl = PCB_SelectControl(
            dmt_select=self.dmt_SelectControl
        )
        self.pcb_SelectControl.bind_document(self.pcb_Document)
        self.pcb_Layer: PCB_Layer = self.pcb_Document.layer_stack
        self.pcb_DRC: PCB_DRC = PCB_DRC()
        self.pcb_ManufactureData: PCB_ManufactureData = PCB_ManufactureData()

        self._bound_schematic_page_uuid: str | None = None
        self._bound_board_uuid: str | None = None
        self._register_default_bridge_methods()

    def _register_default_bridge_methods(self) -> None:
        self.sys_Bridge.register_method("sys.get_version", self.sys_Environment.get_version)
        self.sys_Bridge.register_method("sys.get_api_level", self.sys_Environment.get_api_level)
        self.sys_Bridge.register_method("sys.get_platform", self.sys_Environment.get_platform)
        self.sys_Bridge.register_method("eda.catalog", self._bridge_catalog)
        self.sys_Bridge.register_method("eda.verify_manifest", self.verify_manifest)
        self.sys_Bridge.register_method("dmt.list_documents", self.dmt_Project.list_documents)
        self.sys_Bridge.register_method("lib.search", self._bridge_lib_search)
        self.sys_Bridge.register_method("sch.erc", self._bridge_sch_erc)
        self.sys_Bridge.register_method("pcb.drc", self._bridge_pcb_drc)
        self.sys_Bridge.register_method(
            "pcb.review_prototype", self._bridge_pcb_review_prototype
        )
        self.sys_Bridge.register_method(
            "pcb.export_html_viewer", self._bridge_pcb_export_html_viewer
        )
        self.sys_Bridge.register_method(
            "sch.export_html_viewer", self._bridge_sch_export_html_viewer
        )
        self.sys_Bridge.register_method("eda.sync_schematic_to_pcb", self.sync_schematic_to_pcb)

    def _bridge_catalog(self, domain: str | None = None) -> list[dict[str, Any]]:
        return [entry.model_dump(mode="json") for entry in self.catalog(domain=domain)]

    def _bridge_lib_search(self, query: str = "", limit: int = 20) -> list[dict[str, Any]]:
        return [
            dev.model_dump(mode="json")
            for dev in self.lib_LibrariesList.search(query=query, limit=limit)
        ]

    def _bridge_sch_erc(self) -> dict[str, Any]:
        report = self.sch_DRC.check(
            self.sch_Document,
            lib_registry=self.lib_LibrariesList,
            raise_on_error=False,
        )
        return report.model_dump(mode="json")

    def _bridge_pcb_drc(self) -> dict[str, Any]:
        report = self.pcb_DRC.check(self.pcb_Document, raise_on_error=False)
        return report.model_dump(mode="json")

    def _bridge_pcb_review_prototype(
        self, solder_mask_expansion_mm: float = 0.0
    ) -> dict[str, Any]:
        report = self.review_prototype_manufacturing(
            solder_mask_expansion_mm=solder_mask_expansion_mm
        )
        return report.model_dump(mode="json")

    def _bridge_pcb_export_html_viewer(
        self,
        title: str | None = None,
        output_path: str | None = None,
        include_clipped_pours: bool = True,
        include_removed_islands: bool = True,
        include_drc: bool = True,
        include_dfm: bool = True,
        fab_tier: str = "standard",
        board_thickness_mm: float = 1.6,
        solder_mask_expansion_mm: float = 0.0,
        include_ratsnest: bool = True,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        opts = BoardViewerOptions(
            title=title,
            output_path=output_path,
            include_clipped_pours=include_clipped_pours,
            include_removed_islands=include_removed_islands,
            include_drc=include_drc,
            include_dfm=include_dfm,
            fab_tier=fab_tier,  # type: ignore[arg-type]
            board_thickness_mm=board_thickness_mm,
            solder_mask_expansion_mm=solder_mask_expansion_mm,
            include_ratsnest=include_ratsnest,
            overwrite=overwrite,
        )
        _, summary = self.export_board_viewer(options=opts)
        return summary.model_dump(mode="json")

    def _bridge_sch_export_html_viewer(
        self,
        title: str | None = None,
        output_path: str | None = None,
        include_erc: bool = True,
        include_net_labels: bool = True,
        include_pin_numbers: bool = True,
        include_grid: bool = True,
        page_uuid: str | None = None,
        overwrite: bool = False,
    ) -> dict[str, Any]:
        if output_path is not None and not overwrite:
            dest = Path(output_path)
            if dest.is_symlink() or dest.exists():
                raise ConflictError(
                    f"Viewer output file already exists (pass overwrite=True to replace): {output_path}",
                    details={"output_path": str(output_path)},
                )
        opts = SchematicViewerOptions(
            title=title,
            include_erc=include_erc,
            include_net_labels=include_net_labels,
            include_pin_numbers=include_pin_numbers,
            include_grid=include_grid,
            page_uuid=page_uuid,
        )
        _, summary = self.export_schematic_viewer(options=opts, output_path=output_path)
        return summary.model_dump(mode="json")

    def _flush_bound_schematic(self) -> None:
        if self._bound_schematic_page_uuid is None or not self.dmt_Project.is_open():
            return
        project_info = self.dmt_Project.get_project_info()
        exists = any(
            page.uuid == self._bound_schematic_page_uuid
            for sch in project_info.schematics
            for page in sch.pages
        )
        if exists:
            self.dmt_Project.update_page_data(
                self._bound_schematic_page_uuid,
                self.sch_Document.to_dict(),
            )

    def _flush_bound_board(self) -> None:
        if self._bound_board_uuid is None or not self.dmt_Project.is_open():
            return
        project_info = self.dmt_Project.get_project_info()
        exists = any(board.uuid == self._bound_board_uuid for board in project_info.boards)
        if exists:
            self.dmt_Project.update_board_data(
                self._bound_board_uuid,
                self.pcb_Document.to_dict(),
            )

    def catalog(self, domain: str | None = None) -> list[CatalogEntry]:
        """Return interface catalog entries, optionally filtered by domain."""
        return get_interface_catalog(domain=domain)

    def verify_manifest(self, strict: bool = False) -> dict[str, Any]:
        """Verify live interface catalog bindings, AST stub absence, and facade attributes."""
        return verify_manifest(strict=strict)

    def bind_schematic(self, page_uuid: str) -> SCH_Document:
        """Flush any previously bound schematic page and bind page_uuid to sch_Document."""
        require_non_empty_str(page_uuid, "page_uuid")
        self._flush_bound_schematic()
        page = self.dmt_Project.get_schematic_page(page_uuid)
        if page.document_data:
            doc = SCH_Document.from_dict(page.document_data)
        else:
            doc = SCH_Document(
                doc_uuid=page.uuid,
                name=page.name,
                sheet_number=page.sheet_number,
            )
        self.sch_Document = doc
        self._bound_schematic_page_uuid = page.uuid
        self.sch_SelectControl.bind_document(doc)
        self.dmt_EditorControl.open_document(page.uuid)
        self.sys_MessageBus.publish(
            "eda.schematic.bound",
            {"page_uuid": page.uuid, "name": doc.name},
            source="eda",
        )
        return doc

    def bind_board(self, board_uuid: str) -> PCB_Document:
        """Flush any previously bound PCB board and bind board_uuid to pcb_Document."""
        require_non_empty_str(board_uuid, "board_uuid")
        self._flush_bound_board()
        board_entry = self.dmt_Project.get_board(board_uuid)
        if board_entry.document_data:
            doc = PCB_Document.from_dict(board_entry.document_data)
        else:
            doc = PCB_Document(doc_uuid=board_entry.uuid, name=board_entry.name)
        self.pcb_Document = doc
        self.pcb_Layer = doc.layer_stack
        self._bound_board_uuid = board_entry.uuid
        self.pcb_SelectControl.bind_document(doc)
        self.dmt_EditorControl.open_document(board_entry.uuid)
        self.sys_MessageBus.publish(
            "eda.board.bound",
            {"board_uuid": board_entry.uuid, "name": doc.name},
            source="eda",
        )
        return doc

    def sync_active_to_project(self) -> None:
        """Flush bound schematic, bound board, and library registry back into DMT_Project."""
        project_info = self.dmt_Project.get_project_info()
        self._flush_bound_schematic()
        self._flush_bound_board()
        project_info.libraries = self.lib_LibrariesList.export_library()
        self.sys_MessageBus.publish(
            "eda.project.synced",
            {"project_uuid": project_info.uuid, "name": project_info.name},
            source="eda",
        )

    def load_project(self, epro_path: str | Path) -> DMT_ProjectInfo:
        """Open an .epro archive, load its libraries, and bind first schematic page and board."""
        project_info = self.dmt_Project.open_project(epro_path)
        self._bound_schematic_page_uuid = None
        self._bound_board_uuid = None

        self.lib_LibrariesList = LIB_LibrariesList(
            include_standard_parts=self._include_standard_parts
        )
        if project_info.libraries:
            self.lib_LibrariesList.import_library(project_info.libraries, overwrite=True)

        first_page_uuid: str | None = None
        for sch in project_info.schematics:
            if sch.pages:
                first_page_uuid = sch.pages[0].uuid
                break

        if first_page_uuid is not None:
            self.bind_schematic(first_page_uuid)
        else:
            self.sch_Document = SCH_Document()
            self.sch_SelectControl.bind_document(self.sch_Document)

        if project_info.boards:
            self.bind_board(project_info.boards[0].uuid)
        else:
            self.pcb_Document = PCB_Document()
            self.pcb_Layer = self.pcb_Document.layer_stack
            self.pcb_SelectControl.bind_document(self.pcb_Document)

        self.sys_MessageBus.publish(
            "eda.project.loaded",
            {"project_uuid": project_info.uuid, "name": project_info.name},
            source="eda",
        )
        return project_info

    def sync_schematic_to_pcb(self, auto_place_missing: bool = True) -> dict[str, Any]:
        """Flush active schematic, extract project-wide netlist, and ECO-sync onto pcb_Document."""
        docs: list[SCH_Document] = []
        schematic_name = "Schematic"
        if self.dmt_Project.is_open():
            self._flush_bound_schematic()
            project_info = self.dmt_Project.get_project_info()
            schematic_name = project_info.name
            for sch in project_info.schematics:
                for page in sch.pages:
                    if page.uuid == self._bound_schematic_page_uuid:
                        docs.append(self.sch_Document)
                    elif page.document_data:
                        docs.append(SCH_Document.from_dict(page.document_data))
                    else:
                        docs.append(
                            SCH_Document(
                                doc_uuid=page.uuid,
                                name=page.name,
                                sheet_number=page.sheet_number,
                            )
                        )
        if not docs:
            docs = [self.sch_Document]
            schematic_name = self.sch_Document.name

        netlist = self.sch_Netlist.extract(
            docs,
            lib_registry=self.lib_LibrariesList,
            schematic_name=schematic_name,
        )
        eco_result = self.pcb_Document.import_netlist(
            netlist,
            self.lib_LibrariesList,
            auto_place_missing=auto_place_missing,
        )
        self.sys_MessageBus.publish(
            "eda.eco.synced",
            {"schematic_name": schematic_name, **eco_result},
            source="eda",
        )
        return eco_result

    def search_lcsc_online(
        self,
        query: str,
        page: int = 1,
        limit: int = 20,
        online_client: LcscOnlineClient | None = None,
    ) -> list[LcscSearchHit]:
        """Search the online LCSC / EasyEDA Pro catalog."""
        client = online_client if online_client is not None else LcscOnlineClient()
        return client.search(query, page=page, limit=limit)

    def fetch_lcsc_part(
        self,
        lcsc_part: str,
        include_pricing: bool = True,
        online_client: LcscOnlineClient | None = None,
    ) -> LcscComponentBundle:
        """Fetch an online LCSC component bundle (symbol, optional footprint, device, and quote)."""
        client = online_client if online_client is not None else LcscOnlineClient()
        return client.fetch_component(lcsc_part, include_pricing=include_pricing)

    def fetch_lcsc_footprint(
        self,
        lcsc_part: str,
        online_client: LcscOnlineClient | None = None,
    ) -> LIB_Footprint:
        """Fetch only the PCB footprint for an online LCSC part code."""
        client = online_client if online_client is not None else LcscOnlineClient()
        return client.fetch_footprint(lcsc_part)

    def import_lcsc_part(
        self,
        lcsc_part: str,
        overwrite: bool = False,
        include_pricing: bool = True,
        online_client: LcscOnlineClient | None = None,
    ) -> LcscComponentBundle:
        """Fetch an online LCSC part and import its symbol, footprint, and device into lib_LibrariesList."""
        bundle = self.fetch_lcsc_part(
            lcsc_part,
            include_pricing=include_pricing,
            online_client=online_client,
        )
        device = self.lib_LibrariesList.import_lcsc_bundle(bundle, overwrite=overwrite)
        self.sys_MessageBus.publish(
            "lib.lcsc.imported",
            {
                "lcsc_part": bundle.lcsc_part,
                "device_uuid": device.uuid,
                "device_name": device.name,
                "symbol_uuid": bundle.symbol.uuid,
                "footprint_uuid": bundle.footprint.uuid if bundle.footprint is not None else None,
            },
            source="lib",
        )
        return bundle

    def export_board_step(
        self,
        options: StepExportOptions | None = None,
    ) -> tuple[str, StepExportReport]:
        """Export the active PCB document to ISO-10303-21 STEP AP214 3D geometry."""
        return self.pcb_ManufactureData.export_step(self.pcb_Document, options=options)

    def export_board_viewer(
        self,
        options: BoardViewerOptions | None = None,
    ) -> tuple[str, BoardViewerSummary]:
        """Export the active PCB document to a self-contained interactive HTML5 2D viewer."""
        return self.pcb_ManufactureData.export_html_viewer(
            self.pcb_Document,
            options=options,
            lib_registry=self.lib_LibrariesList,
        )

    def export_schematic_viewer(
        self,
        options: SchematicViewerOptions | None = None,
        output_path: Path | str | None = None,
    ) -> tuple[str, SchematicViewerSummary]:
        """Export all schematic pages of the open project (or the active sheet) to an interactive HTML5 2D viewer."""
        docs: list[SCH_Document] = []
        project_name: str | None = None
        if self.dmt_Project.is_open():
            self._flush_bound_schematic()
            project_info = self.dmt_Project.get_project_info()
            project_name = project_info.name
            for sch in project_info.schematics:
                for page in sch.pages:
                    if page.uuid == self._bound_schematic_page_uuid:
                        docs.append(self.sch_Document)
                    elif page.document_data:
                        docs.append(SCH_Document.from_dict(page.document_data))
                    else:
                        docs.append(
                            SCH_Document(
                                doc_uuid=page.uuid,
                                name=page.name,
                                sheet_number=page.sheet_number,
                            )
                        )
        if not docs:
            docs = [self.sch_Document]
        return self.sch_ManufactureData.export_html_viewer(
            docs,
            output_path=output_path,
            options=options,
            lib_registry=self.lib_LibrariesList,
            project_name=project_name,
        )

    def review_prototype_manufacturing(
        self,
        output_dir: Path | str | None = None,
        profile: FabCapabilityProfile | None = None,
        rules: DeepDfmRules | None = None,
        solder_mask_expansion_mm: float = 0.0,
    ) -> PrototypeReviewReport:
        """Run unified board-level DFM and deep Gerber/Excellon review on the active PCB."""
        return self.pcb_ManufactureData.review_prototype(
            self.pcb_Document,
            output_dir=output_dir,
            profile=profile,
            rules=rules,
            lib_registry=self.lib_LibrariesList,
            solder_mask_expansion_mm=solder_mask_expansion_mm,
        )


eda = EdaAPI()

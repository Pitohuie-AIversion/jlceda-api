# 嘉立创EDA (`jlceda`) Core Design Interface Catalog

Total declared interfaces: **217**

## Unified Facade (`eda`) (16 interfaces)

| Interface ID | Class | Method | Signature | Summary |
| :--- | :--- | :--- | :--- | :--- |
| `eda.EdaAPI.__init__` | `EdaAPI` | `__init__` | `(self, workspace_root: Path \| str \| None = None, storage_path: Path \| str \| None = None, include_standard_parts: bool = True) -> None` | Initialize EdaAPI facade and all domain controllers. |
| `eda.EdaAPI.bind_board` | `EdaAPI` | `bind_board` | `(self, board_uuid: str) -> PCB_Document` | Flush any previously bound PCB board and bind board_uuid to pcb_Document. |
| `eda.EdaAPI.bind_schematic` | `EdaAPI` | `bind_schematic` | `(self, page_uuid: str) -> SCH_Document` | Flush any previously bound schematic page and bind page_uuid to sch_Document. |
| `eda.EdaAPI.catalog` | `EdaAPI` | `catalog` | `(self, domain: str \| None = None) -> list[CatalogEntry]` | Return interface catalog entries, optionally filtered by domain. |
| `eda.EdaAPI.export_board_step` | `EdaAPI` | `export_board_step` | `(self, options: StepExportOptions \| None = None) -> tuple[str, StepExportReport]` | Export the active PCB document to ISO-10303-21 STEP AP214 3D geometry. |
| `eda.EdaAPI.export_board_viewer` | `EdaAPI` | `export_board_viewer` | `(self, options: BoardViewerOptions \| None = None) -> tuple[str, BoardViewerSummary]` | Export the active PCB document to a self-contained interactive HTML5 2D viewer. |
| `eda.EdaAPI.export_schematic_viewer` | `EdaAPI` | `export_schematic_viewer` | `(self, options: SchematicViewerOptions \| None = None, output_path: Path \| str \| None = None) -> tuple[str, SchematicViewerSummary]` | Export all schematic pages of the open project (or the active sheet) to an interactive HTML5 2D viewer. |
| `eda.EdaAPI.fetch_lcsc_footprint` | `EdaAPI` | `fetch_lcsc_footprint` | `(self, lcsc_part: str, online_client: LcscOnlineClient \| None = None) -> LIB_Footprint` | Fetch only the PCB footprint for an online LCSC part code. |
| `eda.EdaAPI.fetch_lcsc_part` | `EdaAPI` | `fetch_lcsc_part` | `(self, lcsc_part: str, include_pricing: bool = True, online_client: LcscOnlineClient \| None = None) -> LcscComponentBundle` | Fetch an online LCSC component bundle (symbol, optional footprint, device, and quote). |
| `eda.EdaAPI.import_lcsc_part` | `EdaAPI` | `import_lcsc_part` | `(self, lcsc_part: str, overwrite: bool = False, include_pricing: bool = True, online_client: LcscOnlineClient \| None = None) -> LcscComponentBundle` | Fetch an online LCSC part and import its symbol, footprint, and device into lib_LibrariesList. |
| `eda.EdaAPI.load_project` | `EdaAPI` | `load_project` | `(self, epro_path: str \| Path) -> DMT_ProjectInfo` | Open an .epro archive, load its libraries, and bind first schematic page and board. |
| `eda.EdaAPI.review_prototype_manufacturing` | `EdaAPI` | `review_prototype_manufacturing` | `(self, output_dir: Path \| str \| None = None, profile: FabCapabilityProfile \| None = None, rules: DeepDfmRules \| None = None, solder_mask_expansion_mm: float = 0.0) -> PrototypeReviewReport` | Run unified board-level DFM and deep Gerber/Excellon review on the active PCB. |
| `eda.EdaAPI.search_lcsc_online` | `EdaAPI` | `search_lcsc_online` | `(self, query: str, page: int = 1, limit: int = 20, online_client: LcscOnlineClient \| None = None) -> list[LcscSearchHit]` | Search the online LCSC / EasyEDA Pro catalog. |
| `eda.EdaAPI.sync_active_to_project` | `EdaAPI` | `sync_active_to_project` | `(self) -> None` | Flush bound schematic, bound board, and library registry back into DMT_Project. |
| `eda.EdaAPI.sync_schematic_to_pcb` | `EdaAPI` | `sync_schematic_to_pcb` | `(self, auto_place_missing: bool = True) -> dict[str, Any]` | Flush active schematic, extract project-wide netlist, and ECO-sync onto pcb_Document. |
| `eda.EdaAPI.verify_manifest` | `EdaAPI` | `verify_manifest` | `(self, strict: bool = False) -> dict[str, Any]` | Verify live interface catalog bindings, AST stub absence, and facade attributes. |

## System Domain (`sys`) (47 interfaces)

| Interface ID | Class | Method | Signature | Summary |
| :--- | :--- | :--- | :--- | :--- |
| `sys.SYS_Bridge.__init__` | `SYS_Bridge` | `__init__` | `(self) -> None` | Initialize SYS_Bridge instance. |
| `sys.SYS_Bridge.build_request` | `SYS_Bridge` | `build_request` | `(self, method: str, params: dict[str, Any] \| list[Any] \| None = None, request_id: str \| int \| None = None) -> dict[str, Any]` | Construct a JSON-RPC 2.0 request (or notification when request_id is None). |
| `sys.SYS_Bridge.dispatch` | `SYS_Bridge` | `dispatch` | `(self, request: dict[str, Any]) -> dict[str, Any] \| None` | Dispatch a JSON-RPC 2.0 request dict; returns None for valid notifications. |
| `sys.SYS_Bridge.dispatch_json` | `SYS_Bridge` | `dispatch_json` | `(self, raw_json: str) -> str` | Parse raw JSON-RPC 2.0 payload, dispatch, and serialize response. |
| `sys.SYS_Bridge.list_methods` | `SYS_Bridge` | `list_methods` | `(self) -> list[str]` | Return sorted list of registered RPC method names. |
| `sys.SYS_Bridge.register_method` | `SYS_Bridge` | `register_method` | `(self, name: str, func: Callable[..., Any]) -> None` | Register a callable under an RPC method name. |
| `sys.SYS_Bridge.unregister_method` | `SYS_Bridge` | `unregister_method` | `(self, name: str) -> bool` | Remove a registered RPC method; returns True if it existed. |
| `sys.SYS_Dialog.__init__` | `SYS_Dialog` | `__init__` | `(self, bus: SYS_MessageBus \| None = None) -> None` | Initialize SYS_Dialog instance. |
| `sys.SYS_Dialog.alert` | `SYS_Dialog` | `alert` | `(self, title: str, message: str) -> None` | Display an informational alert dialog. |
| `sys.SYS_Dialog.confirm` | `SYS_Dialog` | `confirm` | `(self, title: str, message: str, default: bool = False) -> bool` | Display a confirmation dialog or fall back to default in headless mode. |
| `sys.SYS_Dialog.prompt` | `SYS_Dialog` | `prompt` | `(self, title: str, message: str, default: str = '') -> str` | Display a text prompt dialog or fall back to default in headless mode. |
| `sys.SYS_Dialog.set_handler` | `SYS_Dialog` | `set_handler` | `(self, handler: Callable[[str, dict[str, Any]], Any] \| None) -> None` | Register or clear a custom dialog callback handler. |
| `sys.SYS_Environment.__init__` | `SYS_Environment` | `__init__` | `(self, workspace_root: Path \| str \| None = None, mode: str = 'headless') -> None` | Initialize SYS_Environment instance. |
| `sys.SYS_Environment.get_api_level` | `SYS_Environment` | `get_api_level` | `(self) -> str` | Return the EasyEDA Pro compatible API level string. |
| `sys.SYS_Environment.get_platform` | `SYS_Environment` | `get_platform` | `(self) -> dict[str, str]` | Return host platform and runtime mode details. |
| `sys.SYS_Environment.get_version` | `SYS_Environment` | `get_version` | `(self) -> str` | Return the jlceda package version string. |
| `sys.SYS_Environment.get_workspace_root` | `SYS_Environment` | `get_workspace_root` | `(self) -> Path` | Return the resolved workspace root directory. |
| `sys.SYS_Environment.is_headless` | `SYS_Environment` | `is_headless` | `(self) -> bool` | Return True when running in headless mode. |
| `sys.SYS_Environment.set_workspace_root` | `SYS_Environment` | `set_workspace_root` | `(self, path: Path \| str) -> Path` | Validate/create and switch the active workspace root directory. |
| `sys.SYS_FileManager.__init__` | `SYS_FileManager` | `__init__` | `(self, environment: SYS_Environment) -> None` | Initialize SYS_FileManager instance. |
| `sys.SYS_FileManager.delete` | `SYS_FileManager` | `delete` | `(self, relative_path: str) -> bool` | Delete a file or subdirectory inside workspace; never allows deleting root. |
| `sys.SYS_FileManager.exists` | `SYS_FileManager` | `exists` | `(self, relative_path: str) -> bool` | Check whether a file or directory exists within the workspace. |
| `sys.SYS_FileManager.list_dir` | `SYS_FileManager` | `list_dir` | `(self, relative_path: str = '.') -> list[str]` | List sorted entry names inside a workspace directory. |
| `sys.SYS_FileManager.mkdir` | `SYS_FileManager` | `mkdir` | `(self, relative_path: str) -> Path` | Create a directory (and parents) inside the workspace. |
| `sys.SYS_FileManager.read_bytes` | `SYS_FileManager` | `read_bytes` | `(self, relative_path: str) -> bytes` | Read raw bytes from a workspace file. |
| `sys.SYS_FileManager.read_text` | `SYS_FileManager` | `read_text` | `(self, relative_path: str, encoding: str = 'utf-8') -> str` | Read UTF-8 (or specified encoding) text from a workspace file. |
| `sys.SYS_FileManager.write_bytes` | `SYS_FileManager` | `write_bytes` | `(self, relative_path: str, data: bytes, overwrite: bool = True) -> Path` | Write raw bytes to a workspace file. |
| `sys.SYS_FileManager.write_text` | `SYS_FileManager` | `write_text` | `(self, relative_path: str, content: str, overwrite: bool = True, encoding: str = 'utf-8') -> Path` | Write text to a workspace file, creating parent directories as needed. |
| `sys.SYS_MessageBus.__init__` | `SYS_MessageBus` | `__init__` | `(self, max_history: int = 500) -> None` | Initialize SYS_MessageBus instance. |
| `sys.SYS_MessageBus.clear_history` | `SYS_MessageBus` | `clear_history` | `(self) -> None` | Clear all recorded events from history. |
| `sys.SYS_MessageBus.get_history` | `SYS_MessageBus` | `get_history` | `(self, topic: str \| None = None, limit: int = 50) -> list[SYS_Event]` | Retrieve recent events optionally filtered by topic or wildcard pattern. |
| `sys.SYS_MessageBus.publish` | `SYS_MessageBus` | `publish` | `(self, topic: str, payload: dict[str, Any] \| None = None, source: str = 'sys') -> SYS_Event` | Publish an event to matching subscribers and record it in history. |
| `sys.SYS_MessageBus.subscribe` | `SYS_MessageBus` | `subscribe` | `(self, topic: str, handler: Callable[[SYS_Event], None]) -> str` | Subscribe a callback to an exact topic or trailing wildcard (e.g. 'dmt.*', '*'). |
| `sys.SYS_MessageBus.unsubscribe` | `SYS_MessageBus` | `unsubscribe` | `(self, subscription_id: str) -> bool` | Remove a subscription by its ID; returns True if removed. |
| `sys.SYS_Storage.__init__` | `SYS_Storage` | `__init__` | `(self, storage_path: Path \| str \| None = None) -> None` | Initialize SYS_Storage instance. |
| `sys.SYS_Storage.clear` | `SYS_Storage` | `clear` | `(self) -> None` | Remove all entries from storage and persist. |
| `sys.SYS_Storage.get_item` | `SYS_Storage` | `get_item` | `(self, key: str, default: Any = None) -> Any` | Retrieve a deep copy of the value for key, or default if missing. |
| `sys.SYS_Storage.has_key` | `SYS_Storage` | `has_key` | `(self, key: str) -> bool` | Return True if key exists in storage. |
| `sys.SYS_Storage.keys` | `SYS_Storage` | `keys` | `(self, prefix: str = '') -> list[str]` | Return sorted keys matching prefix. |
| `sys.SYS_Storage.remove_item` | `SYS_Storage` | `remove_item` | `(self, key: str) -> bool` | Delete key from storage; returns True if key existed. |
| `sys.SYS_Storage.set_item` | `SYS_Storage` | `set_item` | `(self, key: str, value: Any) -> None` | Store a JSON-serializable value under a non-empty key. |
| `sys.SYS_ToastMessage.__init__` | `SYS_ToastMessage` | `__init__` | `(self, bus: SYS_MessageBus \| None = None) -> None` | Initialize SYS_ToastMessage instance. |
| `sys.SYS_ToastMessage.clear` | `SYS_ToastMessage` | `clear` | `(self) -> None` | Clear all recorded toast messages. |
| `sys.SYS_ToastMessage.get_messages` | `SYS_ToastMessage` | `get_messages` | `(self, level: str \| None = None) -> list[dict[str, Any]]` | Return recorded toast messages, optionally filtered by level. |
| `sys.SYS_ToastMessage.show_error` | `SYS_ToastMessage` | `show_error` | `(self, message: str, title: str = 'Error') -> dict[str, Any]` | Emit an error toast message. |
| `sys.SYS_ToastMessage.show_info` | `SYS_ToastMessage` | `show_info` | `(self, message: str, title: str = 'Info') -> dict[str, Any]` | Emit an informational toast message. |
| `sys.SYS_ToastMessage.show_warning` | `SYS_ToastMessage` | `show_warning` | `(self, message: str, title: str = 'Warning') -> dict[str, Any]` | Emit a warning toast message. |

## Document Management Domain (`dmt`) (34 interfaces)

| Interface ID | Class | Method | Signature | Summary |
| :--- | :--- | :--- | :--- | :--- |
| `dmt.DMT_EditorControl.__init__` | `DMT_EditorControl` | `__init__` | `(self, bus: SYS_MessageBus \| None = None, max_undo: int = 100) -> None` | Initialize DMT_EditorControl instance. |
| `dmt.DMT_EditorControl.close_document` | `DMT_EditorControl` | `close_document` | `(self, doc_uuid: str) -> bool` | Close an open document tab and discard its undo/redo history. |
| `dmt.DMT_EditorControl.get_open_documents` | `DMT_EditorControl` | `get_open_documents` | `(self) -> list[str]` | Return ordered list of currently open document UUIDs. |
| `dmt.DMT_EditorControl.get_viewport` | `DMT_EditorControl` | `get_viewport` | `(self, doc_uuid: str) -> dict[str, Any]` | Return viewport state for an open document. |
| `dmt.DMT_EditorControl.open_document` | `DMT_EditorControl` | `open_document` | `(self, doc_uuid: str) -> dict[str, Any]` | Open a document tab in the editor (idempotent if already open). |
| `dmt.DMT_EditorControl.push_undo_snapshot` | `DMT_EditorControl` | `push_undo_snapshot` | `(self, doc_uuid: str, state: dict[str, Any], label: str = '') -> None` | Push a deep-copied state snapshot onto the undo stack and clear redo. |
| `dmt.DMT_EditorControl.redo` | `DMT_EditorControl` | `redo` | `(self, doc_uuid: str, strict: bool = False) -> dict[str, Any] \| None` | Pop the latest redo snapshot (returns {'label', 'state', 'timestamp'}). |
| `dmt.DMT_EditorControl.set_viewport` | `DMT_EditorControl` | `set_viewport` | `(self, doc_uuid: str, zoom: float = 1.0, pan_x: float = 0.0, pan_y: float = 0.0) -> dict[str, Any]` | Update viewport zoom (> 0) and pan offsets for an open document. |
| `dmt.DMT_EditorControl.undo` | `DMT_EditorControl` | `undo` | `(self, doc_uuid: str, strict: bool = False) -> dict[str, Any] \| None` | Pop the latest undo snapshot (returns {'label', 'state', 'timestamp'}). |
| `dmt.DMT_Project.__init__` | `DMT_Project` | `__init__` | `(self, file_manager: SYS_FileManager \| None = None, bus: SYS_MessageBus \| None = None) -> None` | Initialize DMT_Project instance. |
| `dmt.DMT_Project.close_project` | `DMT_Project` | `close_project` | `(self) -> None` | Close the currently active project. |
| `dmt.DMT_Project.create_board` | `DMT_Project` | `create_board` | `(self, name: str, schematic_uuid: str \| None = None, folder_uuid: str \| None = None) -> DMT_Board` | Create a PCB board document optionally linked to a schematic and folder. |
| `dmt.DMT_Project.create_folder` | `DMT_Project` | `create_folder` | `(self, name: str, parent_uuid: str \| None = None) -> DMT_Folder` | Create a folder under optional parent_uuid. |
| `dmt.DMT_Project.create_project` | `DMT_Project` | `create_project` | `(self, name: str, description: str = '', unit: Unit = Unit.MM) -> DMT_ProjectInfo` | Create and activate a new in-memory EasyEDA Pro project. |
| `dmt.DMT_Project.create_schematic` | `DMT_Project` | `create_schematic` | `(self, name: str, folder_uuid: str \| None = None) -> DMT_Schematic` | Create a schematic with an initial Page1 sheet. |
| `dmt.DMT_Project.create_schematic_page` | `DMT_Project` | `create_schematic_page` | `(self, schematic_uuid: str, page_name: str) -> DMT_SchematicPage` | Append a new numbered sheet page to an existing schematic. |
| `dmt.DMT_Project.delete_document` | `DMT_Project` | `delete_document` | `(self, doc_uuid: str) -> bool` | Delete a schematic (and child pages), schematic page, board, or folder by UUID. |
| `dmt.DMT_Project.get_board` | `DMT_Project` | `get_board` | `(self, uuid_or_name: str) -> DMT_Board` | Look up a board by UUID or name. |
| `dmt.DMT_Project.get_project_info` | `DMT_Project` | `get_project_info` | `(self) -> DMT_ProjectInfo` | Return active DMT_ProjectInfo or raise StateError if closed. |
| `dmt.DMT_Project.get_schematic` | `DMT_Project` | `get_schematic` | `(self, uuid_or_name: str) -> DMT_Schematic` | Look up a schematic by UUID or name. |
| `dmt.DMT_Project.get_schematic_page` | `DMT_Project` | `get_schematic_page` | `(self, page_uuid: str) -> DMT_SchematicPage` | Look up a schematic page by its UUID. |
| `dmt.DMT_Project.is_open` | `DMT_Project` | `is_open` | `(self) -> bool` | Return True if a project is currently open. |
| `dmt.DMT_Project.list_documents` | `DMT_Project` | `list_documents` | `(self) -> list[dict[str, Any]]` | List all folders, schematics, schematic pages, and boards in the project. |
| `dmt.DMT_Project.open_project` | `DMT_Project` | `open_project` | `(self, epro_path: str \| Path) -> DMT_ProjectInfo` | Open and validate an .epro ZIP project archive. |
| `dmt.DMT_Project.save_project` | `DMT_Project` | `save_project` | `(self, epro_path: str \| Path \| None = None, overwrite: bool = True) -> Path` | Persist the open project atomically to an .epro ZIP archive. |
| `dmt.DMT_Project.update_board_data` | `DMT_Project` | `update_board_data` | `(self, board_uuid: str, document_data: dict[str, Any]) -> None` | Replace serialized document_data on a board. |
| `dmt.DMT_Project.update_page_data` | `DMT_Project` | `update_page_data` | `(self, page_uuid: str, document_data: dict[str, Any]) -> None` | Replace serialized document_data on a schematic page. |
| `dmt.DMT_SelectControl.__init__` | `DMT_SelectControl` | `__init__` | `(self, bus: SYS_MessageBus \| None = None) -> None` | Initialize DMT_SelectControl instance. |
| `dmt.DMT_SelectControl.clear_all` | `DMT_SelectControl` | `clear_all` | `(self) -> None` | Clear selections across all documents. |
| `dmt.DMT_SelectControl.deselect` | `DMT_SelectControl` | `deselect` | `(self, doc_uuid: str, primitive_uuids: Sequence[str] \| None = None) -> list[str]` | Deselect specified primitive UUIDs (or all when None) in a document. |
| `dmt.DMT_SelectControl.get_active_document_uuid` | `DMT_SelectControl` | `get_active_document_uuid` | `(self) -> str \| None` | Return the currently active document UUID, or None. |
| `dmt.DMT_SelectControl.get_selected` | `DMT_SelectControl` | `get_selected` | `(self, doc_uuid: str \| None = None) -> list[str]` | Return selected primitive UUIDs for doc_uuid (or active document when None). |
| `dmt.DMT_SelectControl.select` | `DMT_SelectControl` | `select` | `(self, doc_uuid: str, primitive_uuids: Sequence[str], append: bool = False) -> list[str]` | Select primitive UUIDs in a document, optionally appending to current selection. |
| `dmt.DMT_SelectControl.set_active_document` | `DMT_SelectControl` | `set_active_document` | `(self, doc_uuid: str) -> None` | Set the currently active document UUID. |

## Component Library Domain (`lib`) (29 interfaces)

| Interface ID | Class | Method | Signature | Summary |
| :--- | :--- | :--- | :--- | :--- |
| `lib.LIB_Footprint.get_pad` | `LIB_Footprint` | `get_pad` | `(self, pad_number: str) -> LIB_FootprintPad` | Return pad matching pad_number or raise NotFoundError. |
| `lib.LIB_Footprint.validate_footprint` | `LIB_Footprint` | `validate_footprint` | `(self) -> list[str]` | Validate footprint integrity and return a list of issue messages. |
| `lib.LIB_LibrariesList.__init__` | `LIB_LibrariesList` | `__init__` | `(self, include_standard_parts: bool = True) -> None` | Initialize LIB_LibrariesList instance. |
| `lib.LIB_LibrariesList.export_library` | `LIB_LibrariesList` | `export_library` | `(self) -> dict[str, Any]` | Export all symbols, footprints, simulation models, and devices to a plain dict. |
| `lib.LIB_LibrariesList.get_device` | `LIB_LibrariesList` | `get_device` | `(self, uuid_or_name: str) -> LIB_Device` | Look up a registered device by UUID or name. |
| `lib.LIB_LibrariesList.get_footprint` | `LIB_LibrariesList` | `get_footprint` | `(self, uuid_or_name: str) -> LIB_Footprint` | Look up a registered footprint by UUID or name. |
| `lib.LIB_LibrariesList.get_simulation_model` | `LIB_LibrariesList` | `get_simulation_model` | `(self, uuid_or_name: str) -> LIB_SimulationModel` | Look up a registered simulation model by UUID or name. |
| `lib.LIB_LibrariesList.get_symbol` | `LIB_LibrariesList` | `get_symbol` | `(self, uuid_or_name: str) -> LIB_Symbol` | Look up a registered symbol by UUID or name. |
| `lib.LIB_LibrariesList.import_lcsc_bundle` | `LIB_LibrariesList` | `import_lcsc_bundle` | `(self, bundle: LcscComponentBundle, overwrite: bool = False) -> LIB_Device` | Atomically register symbol, optional footprint, and device from an LcscComponentBundle. |
| `lib.LIB_LibrariesList.import_library` | `LIB_LibrariesList` | `import_library` | `(self, data: dict[str, Any], overwrite: bool = False) -> int` | Import symbols, footprints, simulation models, and devices from a dictionary. |
| `lib.LIB_LibrariesList.register_device` | `LIB_LibrariesList` | `register_device` | `(self, device: LIB_Device, overwrite: bool = False) -> LIB_Device` | Validate symbol/footprint/pin_map bindings and register a device. |
| `lib.LIB_LibrariesList.register_footprint` | `LIB_LibrariesList` | `register_footprint` | `(self, footprint: LIB_Footprint, overwrite: bool = False) -> LIB_Footprint` | Validate and register a PCB footprint. |
| `lib.LIB_LibrariesList.register_simulation_model` | `LIB_LibrariesList` | `register_simulation_model` | `(self, model: LIB_SimulationModel, overwrite: bool = False) -> LIB_SimulationModel` | Register a SPICE or IBIS simulation model. |
| `lib.LIB_LibrariesList.register_symbol` | `LIB_LibrariesList` | `register_symbol` | `(self, symbol: LIB_Symbol, overwrite: bool = False) -> LIB_Symbol` | Validate and register a schematic symbol. |
| `lib.LIB_LibrariesList.remove_device` | `LIB_LibrariesList` | `remove_device` | `(self, uuid_or_name: str) -> bool` | Remove a device by UUID or name; return True if removed or False if absent. |
| `lib.LIB_LibrariesList.search` | `LIB_LibrariesList` | `search` | `(self, query: str = '', classification: LIB_Classification \| None = None, lcsc_part: str \| None = None, limit: int = 50) -> list[LIB_Device]` | Search registered devices by keyword, classification, and/or LCSC part code. |
| `lib.LIB_LibrariesList.validate_device_mapping` | `LIB_LibrariesList` | `validate_device_mapping` | `(self, device_uuid: str) -> list[str]` | Return validation issues for a registered device's symbol/footprint/pin_map. |
| `lib.LIB_Symbol.get_pin` | `LIB_Symbol` | `get_pin` | `(self, pin_number: str) -> LIB_SymbolPin` | Return pin matching pin_number or raise NotFoundError. |
| `lib.LIB_Symbol.validate_symbol` | `LIB_Symbol` | `validate_symbol` | `(self) -> list[str]` | Validate symbol integrity and return a list of issue messages. |
| `lib.LcscOnlineClient.__init__` | `LcscOnlineClient` | `__init__` | `(self, *, timeout: float = 10.0, max_retries: int = 2, backoff_base_s: float = 0.3, max_retry_delay_s: float = 5.0, cache_ttl_seconds: float = 300.0, transport: HttpTransportFn \| None = None, sleep_fn: Callable[[float], None] = time.sleep, user_agent: str = ...) -> None` | Initialize LcscOnlineClient with configurable timeout, retry/backoff policy, TTL cache, and transport. |
| `lib.LcscOnlineClient.fetch_component` | `LcscOnlineClient` | `fetch_component` | `(self, lcsc_part: str, *, include_pricing: bool = True) -> LcscComponentBundle` | Fetch online symbol, footprint, device binding, and optional pricing for an LCSC part. |
| `lib.LcscOnlineClient.fetch_footprint` | `LcscOnlineClient` | `fetch_footprint` | `(self, lcsc_part: str) -> LIB_Footprint` | Fetch only the PCB footprint (LIB_Footprint) for an LCSC part code. |
| `lib.LcscOnlineClient.fetch_quote` | `LcscOnlineClient` | `fetch_quote` | `(self, lcsc_part: str) -> LcscPartQuote` | Fetch live USD pricing, stock, MOQ, and metadata for an LCSC part code. |
| `lib.LcscOnlineClient.search` | `LcscOnlineClient` | `search` | `(self, query: str, *, page: int = 1, limit: int = 20) -> list[LcscSearchHit]` | Search the online LCSC / EasyEDA Pro component catalog. |
| `lib.LcscPricingClient.__init__` | `LcscPricingClient` | `__init__` | `(self, *, custom_quotes: Mapping[str, LcscPartQuote \| dict[str, Any]] \| None = None, fetcher: Callable[[str], dict[str, Any] \| LcscPartQuote \| None] \| None = None, online: bool = False, fallback_to_offline: bool = True, online_client: LcscOnlineClient \| None = None, timeout: float = 10.0) -> None` | Initialize LcscPricingClient with custom overrides, live online LCSC API, and offline fallback. |
| `lib.LcscPricingClient.export_quote_csv` | `LcscPricingClient` | `export_quote_csv` | `(self, report: BomQuoteReport, output_path: str \| Path \| None = None) -> str` | Render a BomQuoteReport as UTF-8 CSV (and optionally write to disk). |
| `lib.LcscPricingClient.lookup_part` | `LcscPricingClient` | `lookup_part` | `(self, lcsc_part: str) -> LcscPartQuote \| None` | Resolve an LCSC part code via custom catalog, live fetcher, online LCSC, or offline catalog. |
| `lib.LcscPricingClient.quote_bom` | `LcscPricingClient` | `quote_bom` | `(self, bom_rows: Sequence[dict[str, Any]], *, boards_qty: int = 10) -> BomQuoteReport` | Price a grouped schematic or PCB BOM for boards_qty assembled boards. |
| `lib.LcscPricingClient.unit_price_for_qty` | `LcscPricingClient` | `unit_price_for_qty` | `(self, quote: LcscPartQuote, qty: int) -> float` | Select the applicable volume-discounted unit price for qty pieces. |

## Schematic Domain (`sch`) (35 interfaces)

| Interface ID | Class | Method | Signature | Summary |
| :--- | :--- | :--- | :--- | :--- |
| `sch.SCH_DRC.check` | `SCH_DRC` | `check` | `(self, documents: SCH_Document \| Sequence[SCH_Document], lib_registry: LIB_LibrariesList \| None = None, netlist: NetlistData \| None = None, raise_on_error: bool = False) -> ErcReport` | Execute ERC001-ERC008 across one or more schematic sheets. |
| `sch.SCH_Document.__init__` | `SCH_Document` | `__init__` | `(self, doc_uuid: str \| None = None, name: str = 'Sheet1', sheet_number: int = 1) -> None` | Initialize SCH_Document instance. |
| `sch.SCH_Document.auto_annotate` | `SCH_Document` | `auto_annotate` | `(self) -> dict[str, str]` | Assign sequential numbers to unannotated '?' designators while preserving existing ones. |
| `sch.SCH_Document.create_arc` | `SCH_Document` | `create_arc` | `(self, center: Point2D \| tuple[float, float], radius: float, start_angle: float, end_angle: float, width: float = 0.25) -> SCH_PrimitiveArc` | Create and add a non-electrical graphic circular arc. |
| `sch.SCH_Document.create_bus` | `SCH_Document` | `create_bus` | `(self, points: Sequence[Point2D \| tuple[float, float]], bus_name: str, members: list[str] \| None = None) -> SCH_PrimitiveBus` | Create and add a signal bus polyline. |
| `sch.SCH_Document.create_circle` | `SCH_Document` | `create_circle` | `(self, center: Point2D \| tuple[float, float], radius: float, width: float = 0.25, filled: bool = False) -> SCH_PrimitiveCircle` | Create and add a non-electrical graphic circle. |
| `sch.SCH_Document.create_component` | `SCH_Document` | `create_component` | `(self, component: SCH_PrimitiveComponent) -> SCH_PrimitiveComponent` | Add an SCH_PrimitiveComponent, permitting duplicate or '?' designators (rejects duplicate uuid). |
| `sch.SCH_Document.create_junction` | `SCH_Document` | `create_junction` | `(self, x: float, y: float) -> SCH_PrimitiveJunction` | Create and add an explicit electrical wire junction. |
| `sch.SCH_Document.create_line` | `SCH_Document` | `create_line` | `(self, start: Point2D \| tuple[float, float], end: Point2D \| tuple[float, float], width: float = 0.25) -> SCH_PrimitiveLine` | Create and add a non-electrical graphic line. |
| `sch.SCH_Document.create_net_flag` | `SCH_Document` | `create_net_flag` | `(self, net_name: str, x: float, y: float, flag_type: str = 'NET_LABEL', rotation: float = 0.0) -> SCH_PrimitiveNetFlag` | Create and add a net label, power flag, or GND flag. |
| `sch.SCH_Document.create_net_port` | `SCH_Document` | `create_net_port` | `(self, net_name: str, x: float, y: float, direction: str = 'BIDIRECTIONAL', sheet_link: str \| None = None) -> SCH_PrimitiveNetPort` | Create and add a cross-sheet net port. |
| `sch.SCH_Document.create_polygon` | `SCH_Document` | `create_polygon` | `(self, points: Sequence[Point2D \| tuple[float, float]], stroke_width: float = 0.25, filled: bool = False) -> SCH_PrimitivePolygon` | Create and add a non-electrical graphic polygon. |
| `sch.SCH_Document.create_rectangle` | `SCH_Document` | `create_rectangle` | `(self, x: float, y: float, width: float, height: float, stroke_width: float = 0.25, filled: bool = False) -> SCH_PrimitiveRectangle` | Create and add a non-electrical graphic rectangle. |
| `sch.SCH_Document.create_text` | `SCH_Document` | `create_text` | `(self, text: str, x: float, y: float, font_size: float = 1.8, rotation: float = 0.0) -> SCH_PrimitiveText` | Create and add a schematic text annotation. |
| `sch.SCH_Document.create_wire` | `SCH_Document` | `create_wire` | `(self, points: Sequence[Point2D \| tuple[float, float]], net_name: str \| None = None) -> SCH_PrimitiveWire` | Create and add an electrical wire polyline. |
| `sch.SCH_Document.delete_primitive` | `SCH_Document` | `delete_primitive` | `(self, primitive_uuid: str) -> bool` | Delete a primitive by UUID, returning True if removed or False if absent. |
| `sch.SCH_Document.from_dict` | `SCH_Document` | `from_dict` | `(data: dict[str, Any]) -> SCH_Document` | Deserialize an SCH_Document from a plain dictionary. |
| `sch.SCH_Document.get_primitive` | `SCH_Document` | `get_primitive` | `(self, primitive_uuid: str) -> BaseModel` | Retrieve a primitive by UUID or raise NotFoundError. |
| `sch.SCH_Document.list_primitives` | `SCH_Document` | `list_primitives` | `(self, kind: str \| None = None) -> list[BaseModel]` | List all primitives, optionally filtered by primitive kind or class name. |
| `sch.SCH_Document.place_device` | `SCH_Document` | `place_device` | `(self, device: LIB_Device, symbol: LIB_Symbol, designator: str, x: float, y: float, rotation: float = 0.0, mirrored: bool = False, value: str \| None = None, attributes: dict[str, Any] \| None = None) -> SCH_PrimitiveComponent` | Instantiate a library device and symbol onto this schematic sheet. |
| `sch.SCH_Document.to_dict` | `SCH_Document` | `to_dict` | `(self) -> dict[str, Any]` | Serialize the schematic document and all primitives to a JSON-compatible dictionary. |
| `sch.SCH_ManufactureData.export_bom_csv` | `SCH_ManufactureData` | `export_bom_csv` | `(self, documents: SCH_Document \| Sequence[SCH_Document], lib_registry: LIB_LibrariesList \| None = None, output_path: Path \| str \| None = None) -> str` | Export grouped schematic BOM as a UTF-8 CSV string (and optionally write to file). |
| `sch.SCH_ManufactureData.export_html_viewer` | `SCH_ManufactureData` | `export_html_viewer` | `(self, documents: SCH_Document \| Sequence[SCH_Document] \| Mapping[str, SCH_Document], output_path: Path \| str \| None = None, options: SchematicViewerOptions \| None = None, lib_registry: LIB_LibrariesList \| None = None, project_name: str \| None = None) -> tuple[str, SchematicViewerSummary]` | Export schematic pages to a self-contained interactive HTML5 2D viewer. |
| `sch.SCH_ManufactureData.export_netlist` | `SCH_ManufactureData` | `export_netlist` | `(self, documents: SCH_Document \| Sequence[SCH_Document], lib_registry: LIB_LibrariesList \| None = None, fmt: str = 'json') -> str` | Extract and serialize the schematic netlist in 'json' or 'spice' format. |
| `sch.SCH_ManufactureData.extract_bom` | `SCH_ManufactureData` | `extract_bom` | `(self, documents: SCH_Document \| Sequence[SCH_Document], lib_registry: LIB_LibrariesList \| None = None) -> list[dict[str, Any]]` | Extract grouped BOM rows across schematic sheets, excluding virtual and BOM-excluded parts. |
| `sch.SCH_Netlist.extract` | `SCH_Netlist` | `extract` | `(self, documents: SCH_Document \| Sequence[SCH_Document], lib_registry: LIB_LibrariesList \| None = None, schematic_name: str = 'Schematic') -> NetlistData` | Extract electrical nets, components, and naming conflicts across schematic sheets. |
| `sch.SCH_Netlist.to_json` | `SCH_Netlist` | `to_json` | `(self, netlist: NetlistData) -> str` | Serialize NetlistData to formatted UTF-8 JSON text. |
| `sch.SCH_Netlist.to_spice` | `SCH_Netlist` | `to_spice` | `(self, netlist: NetlistData, lib_registry: LIB_LibrariesList \| None = None) -> str` | Format NetlistData as a SPICE netlist string mapping GND/0 to reference node 0. |
| `sch.SCH_PrimitiveComponent.world_pin_position` | `SCH_PrimitiveComponent` | `world_pin_position` | `(self, pin_number: str) -> Point2D` | Transform local pin coordinates using component mirror, rotation, and translation. |
| `sch.SCH_SelectControl.__init__` | `SCH_SelectControl` | `__init__` | `(self, dmt_select: DMT_SelectControl \| None = None) -> None` | Initialize SCH_SelectControl instance. |
| `sch.SCH_SelectControl.bind_document` | `SCH_SelectControl` | `bind_document` | `(self, doc: SCH_Document) -> None` | Bind an SCH_Document and mark it active in DMT_SelectControl. |
| `sch.SCH_SelectControl.clear` | `SCH_SelectControl` | `clear` | `(self) -> None` | Clear selection on the bound schematic document. |
| `sch.SCH_SelectControl.get_selected_primitives` | `SCH_SelectControl` | `get_selected_primitives` | `(self) -> list[BaseModel]` | Return resolved primitive objects currently selected on the bound sheet. |
| `sch.SCH_SelectControl.select_components` | `SCH_SelectControl` | `select_components` | `(self, designators: Sequence[str] \| None = None) -> list[str]` | Select components on the bound sheet (all components if designators is None). |
| `sch.SCH_SelectControl.select_primitives` | `SCH_SelectControl` | `select_primitives` | `(self, primitive_uuids: Sequence[str], append: bool = False) -> list[str]` | Validate primitive UUIDs against the bound schematic and select them. |

## PCB Engine Domain (`pcb`) (56 interfaces)

| Interface ID | Class | Method | Signature | Summary |
| :--- | :--- | :--- | :--- | :--- |
| `pcb.PCB_DRC.check` | `PCB_DRC` | `check` | `(self, board: PCB_Document, rules: DrcRules \| None = None, raise_on_error: bool = False) -> DrcReport` | Execute DRC001-DRC009 on board and return DrcReport. |
| `pcb.PCB_DfmReviewer.__init__` | `PCB_DfmReviewer` | `__init__` | `(self, profile: FabCapabilityProfile \| None = None, rules: DeepDfmRules \| None = None) -> None` | Initialize PCB_DfmReviewer with fabrication capability profile and deep DFM rules. |
| `pcb.PCB_DfmReviewer.review_board` | `PCB_DfmReviewer` | `review_board` | `(self, board: PCB_Document, lib_registry: LIB_LibrariesList \| None = None) -> PrototypeReviewReport` | Run board-level complex DFM checks (DFM201-DFM210) on PCB_Document. |
| `pcb.PCB_DfmReviewer.review_manufacturing_dir` | `PCB_DfmReviewer` | `review_manufacturing_dir` | `(self, output_dir: str \| Path) -> PrototypeReviewReport` | Run deep Gerber, Excellon, and BOM/CPL checks (DFM101-DFM114) on an output directory. |
| `pcb.PCB_DfmReviewer.review_prototype` | `PCB_DfmReviewer` | `review_prototype` | `(self, board: PCB_Document, output_dir: str \| Path \| None = None, lib_registry: LIB_LibrariesList \| None = None, solder_mask_expansion_mm: float = 0.0) -> PrototypeReviewReport` | Execute combined board-level DFM and exported Gerber/Excellon prototype review. |
| `pcb.PCB_Document.__init__` | `PCB_Document` | `__init__` | `(self, doc_uuid: str \| None = None, name: str = 'Board1', copper_layers: int = 2) -> None` | Initialize PCB_Document instance. |
| `pcb.PCB_Document.compute_ratsnest` | `PCB_Document` | `compute_ratsnest` | `(self, net_name: str \| None = None) -> list[dict[str, Any]]` | Compute minimum-spanning-tree (MST) unrouted airwires across copper islands. |
| `pcb.PCB_Document.create_arc` | `PCB_Document` | `create_arc` | `(self, center: Point2D \| tuple[float, float], radius: float, start_angle: float, end_angle: float, width: float, layer: int = 1, net_name: str \| None = None) -> PCB_PrimitiveArc` | Create and register a circular copper or graphic arc on the board. |
| `pcb.PCB_Document.create_hole` | `PCB_Document` | `create_hole` | `(self, x: float, y: float, diameter: float, plated: bool = False) -> PCB_PrimitiveHole` | Create and register a standalone mounting/tooling drill hole. |
| `pcb.PCB_Document.create_pad` | `PCB_Document` | `create_pad` | `(self, pad: PCB_PrimitivePad) -> PCB_PrimitivePad` | Register a standalone pad primitive onto the board. |
| `pcb.PCB_Document.create_pour` | `PCB_Document` | `create_pour` | `(self, points: Sequence[Point2D \| tuple[float, float]], net_name: str, layer: int = 1, clearance_mm: float = 0.2, thermal_relief: bool = True, priority: int = 0) -> PCB_PrimitivePour` | Create and register a copper pour polygon zone. |
| `pcb.PCB_Document.create_region` | `PCB_Document` | `create_region` | `(self, points: Sequence[Point2D \| tuple[float, float]], region_type: str = 'KEEPOUT', layer: int = 47) -> PCB_PrimitiveRegion` | Create and register a keepout, cutout, or solid region polygon. |
| `pcb.PCB_Document.create_text` | `PCB_Document` | `create_text` | `(self, text: str, x: float, y: float, layer: int = 3, height: float = 1.0, stroke_width: float = 0.15, rotation: float = 0.0, mirrored: bool = False) -> PCB_PrimitiveText` | Create and register a PCB text primitive. |
| `pcb.PCB_Document.create_track` | `PCB_Document` | `create_track` | `(self, start: Point2D \| tuple[float, float], end: Point2D \| tuple[float, float], width: float, layer: int = 1, net_name: str \| None = None) -> PCB_PrimitiveLine` | Create and register a copper track or graphic line on the board. |
| `pcb.PCB_Document.create_via` | `PCB_Document` | `create_via` | `(self, x: float, y: float, diameter: float, drill_diameter: float, net_name: str \| None = None, start_layer: int = 1, end_layer: int = 2) -> PCB_PrimitiveVia` | Create and register a plated via spanning active copper layers. |
| `pcb.PCB_Document.delete_primitive` | `PCB_Document` | `delete_primitive` | `(self, primitive_uuid: str) -> bool` | Delete a top-level primitive by UUID, returning True if deleted. |
| `pcb.PCB_Document.flip_component` | `PCB_Document` | `flip_component` | `(self, uuid_or_designator: str) -> PCB_PrimitiveComponent` | Flip component TopLayer <-> BottomLayer and update SMD pad layers without mutating local x/y. |
| `pcb.PCB_Document.from_dict` | `PCB_Document` | `from_dict` | `(data: dict[str, Any]) -> PCB_Document` | Deserialize a PCB_Document from a plain dictionary (empty dict -> default empty board). |
| `pcb.PCB_Document.get_board_outline` | `PCB_Document` | `get_board_outline` | `(self) -> list[Point2D]` | Return copy of the board outline polygon vertices. |
| `pcb.PCB_Document.get_net` | `PCB_Document` | `get_net` | `(self, net_name: str) -> PCB_Net` | Return PCB_Net by name or raise NotFoundError. |
| `pcb.PCB_Document.get_primitive` | `PCB_Document` | `get_primitive` | `(self, primitive_uuid: str) -> BaseModel` | Retrieve a top-level primitive or component pad by UUID, or raise NotFoundError. |
| `pcb.PCB_Document.import_netlist` | `PCB_Document` | `import_netlist` | `(self, netlist: NetlistData, lib_registry: LIB_LibrariesList, auto_place_missing: bool = True) -> dict[str, Any]` | Perform ECO import from schematic NetlistData onto this PCB. |
| `pcb.PCB_Document.list_nets` | `PCB_Document` | `list_nets` | `(self) -> list[PCB_Net]` | Return all defined PCB_Net objects sorted by net name. |
| `pcb.PCB_Document.list_primitives` | `PCB_Document` | `list_primitives` | `(self, kind: str \| None = None, layer: int \| None = None, net_name: str \| None = None) -> list[BaseModel]` | List board primitives with optional kind, layer, and net_name filters. |
| `pcb.PCB_Document.move_component` | `PCB_Document` | `move_component` | `(self, uuid_or_designator: str, x: float, y: float, rotation: float \| None = None) -> PCB_PrimitiveComponent` | Move and optionally rotate an unlocked PCB component. |
| `pcb.PCB_Document.place_component` | `PCB_Document` | `place_component` | `(self, designator: str, footprint: LIB_Footprint, x: float, y: float, rotation: float = 0.0, layer: int = 1, value: str = '', lcsc_part: str \| None = None, attributes: dict[str, Any] \| None = None) -> PCB_PrimitiveComponent` | Instantiate and place a footprint component onto the PCB. |
| `pcb.PCB_Document.set_board_outline` | `PCB_Document` | `set_board_outline` | `(self, points: Sequence[Point2D \| tuple[float, float]], auto_close: bool = False) -> list[Point2D]` | Set and validate closed simple board outline polygon. |
| `pcb.PCB_Document.to_dict` | `PCB_Document` | `to_dict` | `(self) -> dict[str, Any]` | Serialize the PCB document, stackup, outline, nets, and primitives to a dict. |
| `pcb.PCB_Layer.__init__` | `PCB_Layer` | `__init__` | `(self, copper_layers: int = 2) -> None` | Initialize PCB_Layer instance. |
| `pcb.PCB_Layer.active_copper_layer_ids` | `PCB_Layer` | `active_copper_layer_ids` | `(self) -> list[int]` | Return ordered active copper layer IDs from Top to Bottom. |
| `pcb.PCB_Layer.copper_layers_between` | `PCB_Layer` | `copper_layers_between` | `(self, start_layer: int, end_layer: int) -> set[int]` | Return active copper layer IDs spanned inclusively between start_layer and end_layer. |
| `pcb.PCB_Layer.get_layer` | `PCB_Layer` | `get_layer` | `(self, layer_id: int \| PCB_LayerId) -> PCB_LayerDef` | Return enabled PCB_LayerDef matching layer_id or raise NotFoundError. |
| `pcb.PCB_Layer.is_copper_layer` | `PCB_Layer` | `is_copper_layer` | `(self, layer_id: int) -> bool` | Return True if layer_id is an active copper layer (Top, Bottom, or active Inner). |
| `pcb.PCB_Layer.is_valid_layer` | `PCB_Layer` | `is_valid_layer` | `(self, layer_id: int) -> bool` | Return True if layer_id is defined and enabled in the current stackup. |
| `pcb.PCB_Layer.list_layers` | `PCB_Layer` | `list_layers` | `(self, copper_only: bool = False) -> list[PCB_LayerDef]` | List active layers (optionally filtered to copper signal/inner layers). |
| `pcb.PCB_Layer.set_copper_layers` | `PCB_Layer` | `set_copper_layers` | `(self, count: int) -> None` | Update active copper layer count (2, 4, or 6). |
| `pcb.PCB_ManufactureData.export_all` | `PCB_ManufactureData` | `export_all` | `(self, board: PCB_Document, output_dir: Path \| str, solder_mask_expansion_mm: float = 0.0) -> dict[str, Path]` | Export complete PCB manufacturing package (Gerbers, drill, BOM, CPL, netlist report). |
| `pcb.PCB_ManufactureData.export_bom_csv` | `PCB_ManufactureData` | `export_bom_csv` | `(self, board: PCB_Document, output_path: Path \| str \| None = None) -> str` | Export grouped PCB Bill of Materials CSV with UTF-8 encoding. |
| `pcb.PCB_ManufactureData.export_cpl_csv` | `PCB_ManufactureData` | `export_cpl_csv` | `(self, board: PCB_Document, output_path: Path \| str \| None = None) -> str` | Export Component Placement List (Pick & Place) CSV with UTF-8 encoding. |
| `pcb.PCB_ManufactureData.export_excellon_drill` | `PCB_ManufactureData` | `export_excellon_drill` | `(self, board: PCB_Document, output_path: Path \| str \| None = None) -> str` | Export Excellon M48 METRIC drill file covering vias, THT pads, NPTH pads, and holes. |
| `pcb.PCB_ManufactureData.export_gerber_bundle` | `PCB_ManufactureData` | `export_gerber_bundle` | `(self, board: PCB_Document, output_dir: Path \| str \| None = None, solder_mask_expansion_mm: float = 0.0) -> dict[str, str]` | Export all active Gerber layers into a filename->RS-274X mapping (and optional dir). |
| `pcb.PCB_ManufactureData.export_gerber_layer` | `PCB_ManufactureData` | `export_gerber_layer` | `(self, board: PCB_Document, layer: int \| PCB_LayerId, solder_mask_expansion_mm: float = 0.0) -> str` | Render a single PCB layer into an RS-274X Gerber string. |
| `pcb.PCB_ManufactureData.export_html_viewer` | `PCB_ManufactureData` | `export_html_viewer` | `(self, board: PCB_Document, options: BoardViewerOptions \| None = None, lib_registry: LIB_LibrariesList \| None = None) -> tuple[str, BoardViewerSummary]` | Export a PCB document to a self-contained interactive HTML5 2D viewer. |
| `pcb.PCB_ManufactureData.export_ipc_netlist_report` | `PCB_ManufactureData` | `export_ipc_netlist_report` | `(self, board: PCB_Document) -> dict[str, Any]` | Build structured IPC-style PCB net connectivity and ratsnest summary report. |
| `pcb.PCB_ManufactureData.export_step` | `PCB_ManufactureData` | `export_step` | `(self, board: PCB_Document, options: StepExportOptions \| None = None) -> tuple[str, StepExportReport]` | Export a PCB document and placed components to ISO-10303-21 STEP AP214 geometry. |
| `pcb.PCB_ManufactureData.review_prototype` | `PCB_ManufactureData` | `review_prototype` | `(self, board: PCB_Document, output_dir: Path \| str \| None = None, profile: FabCapabilityProfile \| None = None, rules: DeepDfmRules \| None = None, lib_registry: LIB_LibrariesList \| None = None, solder_mask_expansion_mm: float = 0.0) -> PrototypeReviewReport` | Run unified board-level DFM and deep Gerber/Excellon prototype manufacturing review. |
| `pcb.PCB_PrimitiveComponent.get_pad` | `PCB_PrimitiveComponent` | `get_pad` | `(self, pad_number: str) -> PCB_PrimitivePad` | Return component pad matching pad_number or raise NotFoundError. |
| `pcb.PCB_PrimitiveComponent.world_pad_position` | `PCB_PrimitiveComponent` | `world_pad_position` | `(self, pad_number: str) -> Point2D` | Compute pad world coordinates dynamically without mutating local pad.x/pad.y. |
| `pcb.PCB_PrimitiveComponent.world_pad_rotation` | `PCB_PrimitiveComponent` | `world_pad_rotation` | `(self, pad: PCB_PrimitivePad) -> float` | Return effective world rotation angle in degrees for a component pad. |
| `pcb.PCB_SelectControl.__init__` | `PCB_SelectControl` | `__init__` | `(self, dmt_select: DMT_SelectControl \| None = None) -> None` | Initialize PCB_SelectControl instance. |
| `pcb.PCB_SelectControl.bind_document` | `PCB_SelectControl` | `bind_document` | `(self, doc: PCB_Document) -> None` | Bind a PCB_Document and mark it active in DMT_SelectControl. |
| `pcb.PCB_SelectControl.clear` | `PCB_SelectControl` | `clear` | `(self) -> None` | Clear selection on the bound PCB document. |
| `pcb.PCB_SelectControl.get_selected_primitives` | `PCB_SelectControl` | `get_selected_primitives` | `(self) -> list[BaseModel]` | Return resolved primitive objects currently selected on the bound board. |
| `pcb.PCB_SelectControl.select_by_layer` | `PCB_SelectControl` | `select_by_layer` | `(self, layer: int) -> list[str]` | Select all PCB primitives residing on or spanning the given layer. |
| `pcb.PCB_SelectControl.select_by_net` | `PCB_SelectControl` | `select_by_net` | `(self, net_name: str) -> list[str]` | Select all PCB primitives and pads belonging to net_name. |
| `pcb.PCB_SelectControl.select_primitives` | `PCB_SelectControl` | `select_primitives` | `(self, primitive_uuids: Sequence[str], append: bool = False) -> list[str]` | Validate primitive UUIDs against the bound board and select them. |

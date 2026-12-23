# 嘉立创EDA (`jlceda`) Core Design Interfaces

A complete, headless Python engineering SDK and CLI toolchain implementing EasyEDA Pro (嘉立创EDA) core design interfaces across system services, project/document management, component libraries, schematic capture/ERC/netlist, PCB layout/DRC/manufacturing, and a unified `eda` facade.

## Architecture

- **`jlceda.core`**: Canonical millimeter (`mm`) unit conversions (`mm`, `mil`, `inch`, `coord`), strict `JlcBaseModel` (`extra="forbid"`, `validate_assignment=True`), structured exception hierarchy (`JlcEdaError` -> `ValidationError`, `NotFoundError`, `ConflictError`, `SecurityError`, `StateError`, `BridgeError`, `RuleCheckError`, `ExportError`), validation invariants, and 2D computational geometry.
- **`jlceda.sys`**: Workspace-sandboxed file manager (`SYS_Environment`, `SYS_FileManager`), atomic UTF-8 persistent JSON storage (`SYS_Storage`), wildcard pub-sub event bus (`SYS_MessageBus`), toast/dialog abstractions (`SYS_ToastMessage`, `SYS_Dialog`), and JSON-RPC 2.0 dispatcher (`SYS_Bridge`).
- **`jlceda.dmt`**: Project lifecycle & Zip-Slip-hardened `.epro` ZIP archive serialization (`DMT_Project`), folder/schematic/board hierarchy models, selection state (`DMT_SelectControl`), and viewport/undo-redo stack (`DMT_EditorControl`).
- **`jlceda.lib`**: Symbols, footprints (`SMD`, `THT`, `NPTH`), SPICE/IBIS simulation models, device pin-to-pad mapping validation, and built-in standard parts registry (`LIB_LibrariesList`).
- **`jlceda.sch`**: Schematic primitives, device placement & auto-annotation (`SCH_Document`), connectivity graph & netlist extraction with SPICE/JSON export (`SCH_Netlist`), Electrical Rule Check `ERC001`–`ERC008` (`SCH_DRC`), and grouped BOM export (`SCH_ManufactureData`).
- **`jlceda.pcb`**: 2/4/6-layer stackup (`PCB_Layer`), board outline validation, component placement/mirroring/flipping, `MULTI_LAYER` (`12`) THT/NPTH pad semantics, ECO netlist sync, copper-island MST ratsnest (`PCB_Document`), Design Rule Check `DRC001`–`DRC009` (`PCB_DRC`), and RS-274X Gerber, Excellon M48 drill, CPL CSV, BOM CSV, and IPC netlist exports (`PCB_ManufactureData`).
- **`jlceda.eda`**: Unified `EdaAPI` facade and default `eda` singleton binding all domains together (`bind_schematic`, `bind_board`, `sync_active_to_project`, `load_project`, `sync_schematic_to_pcb`).
- **`jlceda.live`**: Strongly-typed real-time desktop proxy SDK (`LiveEdaClient`, `LiveSchClient`, `LivePcbClient`, `LiveProjectSync`, `HttpCanvasTransport`, `RpcServerCanvasTransport`) operating over the bidirectional EasyEDA Pro `SYS_RpcServer` + `extension/easyeda-pro-bridge` (`v0.1.2`) channel, supporting live schematic/PCB read/create/move/delete, layer stackup, net highlighting & cross-probing, verbose ERC/DRC, real file exports (Gerber, BOM, CPL, PDF, IPC, DXF, STEP, PNG, SVG), and one-click project sync (`replace`/`upsert`).
- **`jlceda.catalog`**: Machine-readable `INTERFACE_CATALOG` (190 declared public interfaces) and AST + live signature + `EdaAPI` attribute manifest verifier (`verify_manifest`). See [`docs/INTERFACE_CATALOG.md`](docs/INTERFACE_CATALOG.md).
- **`jlceda.cli`**: Typer CLI (`jlceda`) for catalog inspection, manifest verification, `.epro` inspection/validation, ERC, DRC, manufacturing export, and `jlceda live` desktop bridge commands.

## Installation

Requires Python 3.11+ (tested on Python 3.14.7):

```powershell
python -m pip install -e . --no-build-isolation --no-deps
```

## Quickstart (Python API)

```python
from pathlib import Path
from jlceda import EdaAPI
from jlceda.pcb import PCB_LayerId

api = EdaAPI(workspace_root=Path("./my_workspace"))
proj = api.dmt_Project.create_project("LED_Board")
sch = api.dmt_Project.create_schematic("Main")
brd = api.dmt_Project.create_board("MainPCB", schematic_uuid=sch.uuid)

# Bind schematic page and place parts
api.bind_schematic(sch.pages[0].uuid)
dev_r = api.lib_LibrariesList.get_device("R_0603")
sym_r = api.lib_LibrariesList.get_symbol(dev_r.symbol_uuid)
dev_led = api.lib_LibrariesList.get_device("LED_0603")
sym_led = api.lib_LibrariesList.get_symbol(dev_led.symbol_uuid)

r1 = api.sch_Document.place_device(dev_r, sym_r, "R1", x=0.0, y=0.0, value="1k")
d1 = api.sch_Document.place_device(dev_led, sym_led, "D1", x=30.0, y=0.0)
api.sch_Document.create_wire([r1.world_pin_position("2"), d1.world_pin_position("1")], net_name="LED_DRIVE")
api.sch_Document.create_net_flag("VCC_3V3", *r1.world_pin_position("1").to_tuple(), flag_type="POWER")
api.sch_Document.create_net_flag("GND", *d1.world_pin_position("2").to_tuple(), flag_type="GND")

# Run ERC and ECO sync to PCB
erc_report = api.sch_DRC.check(api.sch_Document, lib_registry=api.lib_LibrariesList, raise_on_error=True)
api.bind_board(brd.uuid)
api.pcb_Document.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
api.sync_schematic_to_pcb(auto_place_missing=True)

# Flush all active documents & libraries and save .epro archive
api.sync_active_to_project()
epro_path = api.dmt_Project.save_project("led_board.epro")
```

## CLI Usage

```powershell
# Inspect declared interface catalog
jlceda catalog --domain pcb
jlceda catalog --json

# Verify live API bindings, signatures, and zero AST stubs
jlceda verify-manifest --strict

# Inspect, validate, check ERC/DRC, and export manufacturing files from an .epro project
jlceda inspect project.epro
jlceda erc project.epro
jlceda drc project.epro --board MainPCB
jlceda validate project.epro
jlceda export-mfg project.epro --out ./mfg_out

# Live EasyEDA Pro desktop bridge commands (requires extension/easyeda-pro-bridge v0.1.2)
jlceda live ping --url http://127.0.0.1:8765
jlceda live sync project.epro --mode replace --save
jlceda live drc --domain all
jlceda live export gerber --out ./Gerber.zip
```

## Live Desktop Proxy (`LiveEdaClient`) & Bridge Extension v0.1.2

Install `extension/easyeda-pro-bridge/jlceda-python-bridge-0.1.2.eext` inside EasyEDA Pro (`>=2.2.0`, tested with `4.1.128`) and start reverse sync to control the open desktop canvas from Python in canonical `mm` coordinates:

```python
from jlceda import LiveEdaClient

with LiveEdaClient(base_url="http://127.0.0.1:8765", timeout=15.0) as client:
    client.wait_for_connected(timeout=10.0)
    print(client.ping())

    # Sync a local .epro or EdaAPI project onto the open desktop project
    sync_report = client.sync_project("led_board.epro", mode="replace", save_after_sync=True)
    print(sync_report.model_dump())

    # Run real client DRC and export fabrication Gerber ZIP
    drc = client.pcb.check_drc(strict=True)
    gerber = client.pcb.export_gerber("./mfg_out/Gerber.zip")
```

## Verification & Tests

Run the full automated test suite and manifest checks:

```powershell
python -m pytest -v
python -c "import jlceda; r = jlceda.eda.verify_manifest(strict=True); print(r)"
jlceda verify-manifest --strict
```

"""用两个器件演示原理图、PCB 和工程归档。请在空目录中运行。"""

from pathlib import Path

from jlceda import EdaAPI


def main() -> None:
    root = Path.cwd()
    if (root / "led_board.epro").exists():
        raise FileExistsError("led_board.epro 已存在，请切换到空目录")

    api = EdaAPI(workspace_root=root)
    project = api.dmt_Project
    project.create_project("LED_Board")
    sch = project.create_schematic("Main")
    board = project.create_board("MainPCB", schematic_uuid=sch.uuid)
    api.bind_schematic(sch.pages[0].uuid)

    lib = api.lib_LibrariesList
    doc = api.sch_Document
    resistor = lib.standard_part_for_value("R_0603", "1k")
    led = lib.get_device("LED_0603")
    r1 = doc.place_device(
        resistor, lib.get_symbol(resistor.symbol_uuid), "R1", x=0.0, y=0.0, value="1k"
    )
    # 器件坐标与电源/地引出线对齐 2.54 mm (100 mil) 原理图格点，避免与引脚端点直接重叠。
    d1 = doc.place_device(led, lib.get_symbol(led.symbol_uuid), "D1", x=30.48, y=0.0)
    r1_p1 = r1.world_pin_position("1")
    d1_p2 = d1.world_pin_position("2")
    vcc_pos = (round(r1_p1.x - 5.08, 4), r1_p1.y)
    gnd_pos = (round(d1_p2.x + 5.08, 4), d1_p2.y)
    doc.create_wire(
        [r1.world_pin_position("2"), d1.world_pin_position("1")], net_name="LED_DRIVE"
    )
    doc.create_wire([r1_p1, vcc_pos], net_name="VCC_3V3")
    doc.create_wire([d1_p2, gnd_pos], net_name="GND")
    doc.create_net_flag("VCC_3V3", *vcc_pos, flag_type="POWER")
    doc.create_net_flag("GND", *gnd_pos, flag_type="GND")
    api.sch_DRC.check(doc, lib_registry=lib, raise_on_error=True)

    api.bind_board(board.uuid)
    pcb = api.pcb_Document
    pcb.set_board_outline([(0, 0), (40, 0), (40, 30), (0, 30)], auto_close=True)
    api.sync_schematic_to_pcb(auto_place_missing=True)
    # 这个示例只有一条飞线，两个焊盘之间没有障碍物。
    airwire, = pcb.compute_ratsnest("LED_DRIVE")
    pcb.create_track(airwire["from_pos"], airwire["to_pos"], width=0.25, net_name="LED_DRIVE")
    api.sync_active_to_project()
    print(project.save_project("led_board.epro"))


if __name__ == "__main__":
    main()

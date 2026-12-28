"""Schematic manufacturing outputs: BOM extraction, BOM CSV export, and netlist export."""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from jlceda.core.errors import ExportError, NotFoundError, ValidationError
from jlceda.lib.registry import LIB_LibrariesList
from jlceda.sch.document import SCH_Document
from jlceda.sch.netlist import SCH_Netlist, normalize_documents
from jlceda.sch.primitives import SCH_PrimitiveComponent
from jlceda.sch.viewer import SchematicViewerOptions, SchematicViewerSummary, export_schematic_viewer


def _natural_sort_key(text: str) -> list[tuple[int, int | str]]:
    """Sort key ordering numeric segments numerically (e.g., R2 before R10)."""
    parts = re.split(r"(\d+)", text)
    return [(0, int(p)) if p.isdigit() else (1, p) for p in parts if p]


class SCH_ManufactureData:
    """Extracts and exports schematic BOM and netlist manufacturing data."""

    def extract_bom(
        self,
        documents: SCH_Document | Sequence[SCH_Document],
        lib_registry: LIB_LibrariesList | None = None,
    ) -> list[dict[str, Any]]:
        """Extract grouped BOM rows across schematic sheets, excluding virtual and BOM-excluded parts."""
        docs = normalize_documents(documents)
        grouped: dict[tuple[str, str, str], dict[str, Any]] = {}

        for doc in docs:
            for prim in doc.list_primitives("component"):
                assert isinstance(prim, SCH_PrimitiveComponent)
                if prim.is_virtual or prim.bom_exclude:
                    continue

                lcsc_part = str(prim.attributes.get("lcsc_part") or "")
                mpn = str(prim.attributes.get("mpn") or "")
                manufacturer = str(prim.attributes.get("manufacturer") or "")
                footprint_name = str(prim.footprint_uuid or "")

                if lib_registry is not None:
                    try:
                        dev = lib_registry.get_device(prim.device_uuid)
                        if not lcsc_part and dev.lcsc_part:
                            lcsc_part = dev.lcsc_part
                        if not mpn and dev.mpn:
                            mpn = dev.mpn
                        if not manufacturer and dev.manufacturer:
                            manufacturer = dev.manufacturer
                    except NotFoundError:
                        pass
                    if prim.footprint_uuid:
                        try:
                            fp = lib_registry.get_footprint(prim.footprint_uuid)
                            footprint_name = fp.name
                        except NotFoundError:
                            pass

                key = (prim.value, prim.footprint_uuid or "", lcsc_part, mpn)
                if key not in grouped:
                    grouped[key] = {
                        "designators": [],
                        "designator": "",
                        "quantity": 0,
                        "name": prim.name,
                        "value": prim.value,
                        "footprint_uuid": prim.footprint_uuid,
                        "footprint": footprint_name,
                        "lcsc_part": lcsc_part,
                        "mpn": mpn,
                        "manufacturer": manufacturer,
                    }
                grouped[key]["designators"].append(prim.designator)

        rows = list(grouped.values())
        for row in rows:
            row["designators"].sort(key=_natural_sort_key)
            row["designator"] = ", ".join(row["designators"])
            row["quantity"] = len(row["designators"])

        rows.sort(
            key=lambda r: (
                _natural_sort_key(r["designators"][0]),
                r["value"],
                r["lcsc_part"],
                r["mpn"],
            )
        )
        return rows

    def export_bom_csv(
        self,
        documents: SCH_Document | Sequence[SCH_Document],
        lib_registry: LIB_LibrariesList | None = None,
        output_path: Path | str | None = None,
    ) -> str:
        """Export grouped schematic BOM as a UTF-8 CSV string (and optionally write to file)."""
        rows = self.extract_bom(documents, lib_registry=lib_registry)
        buf = io.StringIO()
        fieldnames = [
            "Designator",
            "Quantity",
            "Name",
            "Value",
            "Footprint",
            "FootprintUUID",
            "LCSC Part",
            "MPN",
            "Manufacturer",
        ]
        writer = csv.DictWriter(buf, fieldnames=fieldnames, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    "Designator": row["designator"],
                    "Quantity": row["quantity"],
                    "Name": row["name"],
                    "Value": row["value"],
                    "Footprint": row["footprint"],
                    "FootprintUUID": row["footprint_uuid"] or "",
                    "LCSC Part": row["lcsc_part"],
                    "MPN": row["mpn"],
                    "Manufacturer": row["manufacturer"],
                }
            )
        csv_text = buf.getvalue()
        if output_path is not None:
            try:
                target = Path(output_path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(csv_text, encoding="utf-8")
            except OSError as exc:
                raise ExportError(f"Failed to write schematic BOM CSV to {output_path}: {exc}") from exc
        return csv_text

    def export_netlist(
        self,
        documents: SCH_Document | Sequence[SCH_Document],
        lib_registry: LIB_LibrariesList | None = None,
        fmt: str = "json",
    ) -> str:
        """Extract and serialize the schematic netlist in 'json' or 'spice' format."""
        if not isinstance(fmt, str):
            raise ValidationError("fmt must be a string ('json' or 'spice')")
        normalized_fmt = fmt.strip().lower()
        if normalized_fmt not in ("json", "spice"):
            raise ValidationError(
                f"Unsupported netlist export format {fmt!r}; expected 'json' or 'spice'"
            )
        extractor = SCH_Netlist()
        netlist_data = extractor.extract(documents, lib_registry=lib_registry)
        if normalized_fmt == "json":
            return extractor.to_json(netlist_data)
        return extractor.to_spice(netlist_data, lib_registry=lib_registry)

    def export_html_viewer(
        self,
        documents: SCH_Document | Sequence[SCH_Document] | Mapping[str, SCH_Document],
        output_path: Path | str | None = None,
        options: SchematicViewerOptions | None = None,
        lib_registry: LIB_LibrariesList | None = None,
        project_name: str | None = None,
    ) -> tuple[str, SchematicViewerSummary]:
        """Export schematic pages to a self-contained interactive HTML5 2D viewer."""
        return export_schematic_viewer(
            documents,
            output_path,
            lib_registry=lib_registry,
            project_name=project_name,
            options=options,
        )

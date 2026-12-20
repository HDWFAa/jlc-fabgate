"""Unit tests for Stage 1 (.eprj3 read-only parser: inspect_eprj3)."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from jlc_fabgate.parser import (
    MIL_TO_MM,
    _transform_pad_geometry,
    compute_dir_sha256,
    inspect_eprj3,
    parse_document_file,
    resolve_v4_records,
)


def _rec(outer: dict, inner) -> str:
    return f"{json.dumps(outer, ensure_ascii=False)}||{json.dumps(inner, ensure_ascii=False)}|"


def _make_minimal_eprj3(
    root: Path,
    *,
    width_mil: float = 2000,
    height_mil: float = 1500,
    canvas_unit: str = "mil",
    layer_phys_mode: str = "mil",
    empty_inner: bool = False,
    corrupt_line: bool = False,
    multi_board: bool = False,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "pcb").mkdir(exist_ok=True)
    (root / "sch" / "Schematic1").mkdir(parents=True, exist_ok=True)

    pcbs = {
        "pcb1-uuid": {"uuid": "pcb1-uuid", "title": "PCB1", "board": "board1-uuid"}
    }
    boards = {"board1-uuid": {"uuid": "board1-uuid", "title": "Board1"}}
    if multi_board:
        pcbs["pcb2-uuid"] = {"uuid": "pcb2-uuid", "title": "PCB2", "board": "board2-uuid"}
        boards["board2-uuid"] = {"uuid": "board2-uuid", "title": "Board2"}

    idx = {
        "name": "test-board",
        "format": "folder",
        "profile": {
            "boards": boards,
            "pcbs": pcbs,
            "schematics": {"sch1-uuid": {"uuid": "sch1-uuid", "name": "Schematic1", "board": "board1-uuid"}},
            "sheets": {"sheet1-uuid": {"uuid": "sheet1-uuid", "title": "P1", "schematic_uuid": "sch1-uuid"}},
        },
    }
    (root / "test-board.eprj3").write_text(json.dumps(idx, indent=2), encoding="utf-8")

    lines = [
        # Embedded DEVICE (SMD resistor)
        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "DEVICE", "uuid": "dev-r1", "client": "c1"}),
        _rec(
            {"type": "META", "ticket": 1, "id": "META"},
            {
                "title": "0402WGF1002TCE",
                "attributes": {
                    "Supplier Part": "C25744",
                    "Supplier Footprint": "0402",
                    "Add into BOM": "yes",
                    "LCSC Part Name": "10kΩ ±1% 62.5mW 0402",
                },
            },
        ),
        # Embedded DEVICE (THT header)
        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "DEVICE", "uuid": "dev-j1", "client": "c1"}),
        _rec(
            {"type": "META", "ticket": 1, "id": "META"},
            {
                "title": "HDR-1x4P",
                "attributes": {
                    "Supplier Part": "C492403",
                    "Supplier Footprint": "插件,P=2.54mm",
                    "Add into BOM": "yes",
                },
            },
        ),
        # Embedded DEVICE (QR Code non-BOM)
        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "DEVICE", "uuid": "dev-qr", "client": "c1"}),
        _rec(
            {"type": "META", "ticket": 1, "id": "META"},
            {"title": "嘉立创二维码5x5", "attributes": {"Add into BOM": "yes"}},
        ),
        # Embedded FOOTPRINT (0402 SMD)
        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "FOOTPRINT", "uuid": "fp-0402", "client": "c1"}),
        _rec({"type": "META", "ticket": 1, "id": "META"}, {"title": "R0402"}),
        _rec({"type": "PAD", "ticket": 1, "id": "p1"}, {"layerId": 1, "num": "1", "centerX": -20, "centerY": 0, "hole": None, "defaultPad": {"padType": "RECT", "width": 20, "height": 20}}),
        _rec({"type": "PAD", "ticket": 2, "id": "p2"}, {"layerId": 1, "num": "2", "centerX": 20, "centerY": 0, "hole": None, "defaultPad": {"padType": "RECT", "width": 20, "height": 20}}),
        # Embedded FOOTPRINT (THT header)
        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "FOOTPRINT", "uuid": "fp-tht", "client": "c1"}),
        _rec({"type": "META", "ticket": 1, "id": "META"}, {"title": "HDR-1x4P"}),
        _rec({"type": "PAD", "ticket": 1, "id": "p1"}, {"layerId": 12, "num": "1", "centerX": 0, "centerY": 0, "hole": {"holeType": "ROUND", "width": 39.37, "height": 39.37}, "defaultPad": {"padType": "ELLIPSE", "width": 65, "height": 65}}),
        # Embedded FOOTPRINT (QR Code - 0 pads)
        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "FOOTPRINT", "uuid": "fp-qr", "client": "c1"}),
        _rec({"type": "META", "ticket": 1, "id": "META"}, {"title": "JLC-QRCODE-5x5"}),
        # Main PCB segment
        _rec({"type": "DOCHEAD", "ticket": 10}, {"docType": "PCB", "uuid": "pcb1-uuid", "client": "c1"}),
        _rec({"type": "CANVAS", "ticket": 1, "id": "CANVAS"}, {"originX": 0, "originY": 0, "unit": canvas_unit}),
        _rec({"type": "LAYER", "ticket": 1, "id": '["LAYER",1]'}, {"layerType": "TOP", "layerName": "Top Layer", "use": True}),
        _rec({"type": "LAYER", "ticket": 1, "id": '["LAYER",2]'}, {"layerType": "BOTTOM", "layerName": "Bottom Layer", "use": True}),
        _rec({"type": "LAYER", "ticket": 1, "id": '["LAYER",11]'}, {"layerType": "OUTLINE", "layerName": "Board Outline", "use": True}),
    ]

    if empty_inner:
        lines.append(_rec({"type": "LAYER", "ticket": 1, "id": '["LAYER",15]'}, {"layerType": "SIGNAL", "layerName": "Inner1", "use": True}))
        lines.append(_rec({"type": "LAYER", "ticket": 1, "id": '["LAYER",16]'}, {"layerType": "SIGNAL", "layerName": "Inner2", "use": True}))

    if layer_phys_mode == "0.1mm":
        lines.extend([
            _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",1]'}, {"material": "COPPER", "thickness": 0.35}),
            _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",361]'}, {"material": "FR4", "thickness": 15.3}),
            _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",2]'}, {"material": "COPPER", "thickness": 0.35}),
        ])
    else:
        lines.extend([
            _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",1]'}, {"material": "COPPER", "thickness": 1.379}),
            _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",361]'}, {"material": "FR4", "thickness": 59.449}),
            _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",2]'}, {"material": "COPPER", "thickness": 1.378}),
            _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",5]'}, {"material": "", "thickness": 0.394}),
            _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",6]'}, {"material": "", "thickness": 0.394}),
        ])

    lines.extend([
        _rec({"type": "POLY", "ticket": 1, "id": "outline1"}, {"layerId": 11, "width": 10, "path": ["R", 0, height_mil, width_mil, height_mil, 0, 0]}),
        _rec({"type": "LINE", "ticket": 1, "id": "tr1"}, {"layerId": 1, "startX": 200, "startY": 200, "endX": 400, "endY": 200, "width": 12, "netName": "GND"}),
        _rec({"type": "LINE", "ticket": 1, "id": "tr2"}, {"layerId": 2, "startX": 200, "startY": 300, "endX": 400, "endY": 300, "width": 12, "netName": "GND"}),
        # R1 (SMD top)
        _rec({"type": "COMPONENT", "ticket": 1, "id": "comp-r1"}, {"layerId": 1, "x": 400, "y": 400, "angle": 0, "attrs": {}}),
        _rec({"type": "ATTR", "ticket": 1, "id": "a1"}, {"parentId": "comp-r1", "key": "Designator", "value": "R1"}),
        _rec({"type": "ATTR", "ticket": 1, "id": "a2"}, {"parentId": "comp-r1", "key": "Device", "value": "dev-r1"}),
        _rec({"type": "ATTR", "ticket": 1, "id": "a3"}, {"parentId": "comp-r1", "key": "Footprint", "value": "fp-0402"}),
        _rec({"type": "PAD_NET", "ticket": 1, "id": '["PAD_NET","comp-r1","1","p1"]'}, {"padNet": "3V3"}),
        _rec({"type": "PAD_NET", "ticket": 1, "id": '["PAD_NET","comp-r1","2","p2"]'}, {"padNet": "GND"}),
        # R2 (DNP)
        _rec({"type": "COMPONENT", "ticket": 1, "id": "comp-r2"}, {"layerId": 1, "x": 600, "y": 400, "angle": 0, "attrs": {}}),
        _rec({"type": "ATTR", "ticket": 1, "id": "b1"}, {"parentId": "comp-r2", "key": "Designator", "value": "R2"}),
        _rec({"type": "ATTR", "ticket": 1, "id": "b2"}, {"parentId": "comp-r2", "key": "Device", "value": "dev-r1"}),
        _rec({"type": "ATTR", "ticket": 1, "id": "b3"}, {"parentId": "comp-r2", "key": "Footprint", "value": "fp-0402"}),
        _rec({"type": "ATTR", "ticket": 1, "id": "b4"}, {"parentId": "comp-r2", "key": "Add into BOM", "value": "no"}),
        # J1 (THT)
        _rec({"type": "COMPONENT", "ticket": 1, "id": "comp-j1"}, {"layerId": 1, "x": 800, "y": 400, "angle": 0, "attrs": {}}),
        _rec({"type": "ATTR", "ticket": 1, "id": "c1"}, {"parentId": "comp-j1", "key": "Designator", "value": "J1"}),
        _rec({"type": "ATTR", "ticket": 1, "id": "c2"}, {"parentId": "comp-j1", "key": "Device", "value": "dev-j1"}),
        _rec({"type": "ATTR", "ticket": 1, "id": "c3"}, {"parentId": "comp-j1", "key": "Footprint", "value": "fp-tht"}),
        # QR1 (NON_BOM)
        _rec({"type": "COMPONENT", "ticket": 1, "id": "comp-qr"}, {"layerId": 1, "x": 1100, "y": 400, "angle": 0, "attrs": {}}),
        _rec({"type": "ATTR", "ticket": 1, "id": "d1"}, {"parentId": "comp-qr", "key": "Designator", "value": "QR1"}),
        _rec({"type": "ATTR", "ticket": 1, "id": "d2"}, {"parentId": "comp-qr", "key": "Device", "value": "dev-qr"}),
        _rec({"type": "ATTR", "ticket": 1, "id": "d3"}, {"parentId": "comp-qr", "key": "Footprint", "value": "fp-qr"}),
    ])

    if corrupt_line:
        lines.append('{"type":"LINE","ticket":99,"id":"bad1"}||{"layerId":1, BROKEN_JSON')

    (root / "pcb" / "PCB1.epcb2").write_text("\n".join(lines), encoding="utf-8")
    if multi_board:
        lines2 = [ln.replace("pcb1-uuid", "pcb2-uuid") for ln in lines]
        (root / "pcb" / "PCB2.epcb2").write_text("\n".join(lines2), encoding="utf-8")

    (root / "sch" / "Schematic1" / "P1.esch2").write_text(
        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "SCH_PAGE", "uuid": "sheet1-uuid", "client": "c1"}),
        encoding="utf-8",
    )
    return root


class ParserTest(unittest.TestCase):
    def test_v4_conflict_resolution_and_tombstone(self):
        recs = [
            {"type": "ATTR", "id": "a1", "ticket": 5, "client": "client_a", "data": {"value": "OLD"}, "line_no": 1},
            {"type": "ATTR", "id": "a1", "ticket": 10, "client": "client_a", "data": {"value": "TIE_A"}, "line_no": 2},
            {"type": "ATTR", "id": "a1", "ticket": 10, "client": "client_z", "data": {"value": "TIE_Z_WINS"}, "line_no": 3},
            {"type": "ATTR", "id": "a2", "ticket": 3, "client": "c1", "data": {"value": "ALIVE"}, "line_no": 4},
            {"type": "ATTR", "id": "a2", "ticket": 4, "client": "c1", "data": "", "line_no": 5},  # deleted
        ]
        resolved = resolve_v4_records(recs)
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["id"], "a1")
        self.assertEqual(resolved[0]["data"]["value"], "TIE_Z_WINS")

    def test_minimal_board_roles_and_sha256_readonly(self):
        with tempfile.TemporaryDirectory() as td:
            proj = _make_minimal_eprj3(Path(td) / "demo")
            h_before = compute_dir_sha256(proj)
            res = inspect_eprj3(proj)
            h_after = compute_dir_sha256(proj)
            self.assertEqual(h_before, h_after)
            self.assertEqual(res["status"], "ok")
            self.assertAlmostEqual(res["geometry"]["width_mm"], 50.8, delta=0.05)
            self.assertAlmostEqual(res["geometry"]["height_mm"], 38.1, delta=0.05)
            self.assertAlmostEqual(res["geometry"]["thickness_mm"], 1.6, delta=0.01)
            self.assertEqual(res["layers"]["effective_copper_count"], 2)
            self.assertEqual(res["assembly"]["smd_count"], 1)
            self.assertEqual(res["assembly"]["tht_count"], 1)
            self.assertEqual(res["assembly"]["dnp_count"], 1)
            self.assertEqual(res["assembly"]["non_bom_count"], 1)
            self.assertEqual(res["assembly"]["mounting_sides"], "top")

    def test_layer_phys_0_1mm_scaling(self):
        with tempfile.TemporaryDirectory() as td:
            proj = _make_minimal_eprj3(Path(td) / "scaled", layer_phys_mode="0.1mm")
            res = inspect_eprj3(proj)
            self.assertAlmostEqual(res["geometry"]["thickness_mm"], 1.6, delta=0.01)
            self.assertEqual(res["geometry"]["thickness_source"], "layer_phys_0.1mm_scaled")

    def test_uppercase_canvas_unit_warning(self):
        with tempfile.TemporaryDirectory() as td:
            proj = _make_minimal_eprj3(Path(td) / "upper", canvas_unit="MM")
            res = inspect_eprj3(proj)
            self.assertEqual(res["status"], "warning")
            self.assertFalse(res["canvas"]["unit_valid"])
            self.assertTrue(any("CANVAS.unit" in w for w in res["warnings"]))

    def test_empty_inner_copper_layers_detected(self):
        with tempfile.TemporaryDirectory() as td:
            proj = _make_minimal_eprj3(Path(td) / "empty_in", empty_inner=True)
            res = inspect_eprj3(proj)
            self.assertEqual(res["layers"]["declared_copper_count"], 4)
            self.assertEqual(res["layers"]["effective_copper_count"], 2)
            self.assertEqual(len(res["layers"]["empty_copper_layers"]), 2)

    def test_corrupt_line_reports_exact_line_number_without_crash(self):
        with tempfile.TemporaryDirectory() as td:
            proj = _make_minimal_eprj3(Path(td) / "broken", corrupt_line=True)
            res = inspect_eprj3(proj)
            self.assertEqual(res["status"], "error")
            self.assertEqual(len(res["parse_errors"]), 1)
            err = res["parse_errors"][0]
            self.assertEqual(err["file"], "pcb/PCB1.epcb2")
            self.assertGreater(err["line_no"], 30)
            self.assertIn("JSON", err["reason"])

    def test_multi_board_prompt_and_selection(self):
        with tempfile.TemporaryDirectory() as td:
            proj = _make_minimal_eprj3(Path(td) / "multi", multi_board=True)
            r0 = inspect_eprj3(proj)
            self.assertEqual(r0["status"], "needs_board_selection")
            self.assertEqual(len(r0["available_boards"]), 2)
            r1 = inspect_eprj3(proj, board_id="PCB2")
            self.assertEqual(r1["status"], "ok")
            self.assertEqual(r1["selected_board"]["pcb_title"], "PCB2")

    def test_bottom_smd_transform_r_theta_my_all_quadrants(self):
        pad = {
            "num": "1",
            "layerId": 1,
            "centerX": 10.0,
            "centerY": 20.0,
            "padAngle": 0.0,
            "defaultPad": {"padType": "RECT", "width": 30.0, "height": 15.0},
            "hole": None,
        }
        # R(theta) * M_y applied to (10, 20): first (10, -20), then rotate CCW by theta.
        expected = {
            0.0: (10.0, -20.0, 0.0),
            90.0: (20.0, 10.0, 90.0),
            180.0: (-10.0, 20.0, 180.0),
            270.0: (-20.0, -10.0, 270.0),
        }
        for angle, (dx_mil, dy_mil, exp_rot) in expected.items():
            pg = _transform_pad_geometry(
                "U1", {"x": 100.0, "y": 200.0, "angle": angle}, 2, pad, "NET1"
            )
            self.assertIsNotNone(pg)
            self.assertEqual(pg["layer_id"], 2)
            self.assertFalse(pg["is_tht"])
            self.assertTrue(pg["fitted"])
            self.assertAlmostEqual(pg["cx_mm"], (100.0 + dx_mil) * MIL_TO_MM, delta=1e-4)
            self.assertAlmostEqual(pg["cy_mm"], (200.0 + dy_mil) * MIL_TO_MM, delta=1e-4)
            self.assertAlmostEqual(pg["rot_deg"], exp_rot, delta=1e-3)

    def test_bottom_tht_mirror_and_asymmetric_pad_angle(self):
        pad = {
            "num": "1",
            "layerId": 12,
            "centerX": 10.0,
            "centerY": 20.0,
            "padAngle": 30.0,
            "defaultPad": {"padType": "RECT", "width": 40.0, "height": 20.0},
            "hole": {"holeType": "ROUND", "width": 16.0, "height": 16.0},
        }
        # comp_angle=45, padAngle=30 on bottom -> R(45)*M_y gives (10, -20) rotated by 45 deg
        # and pad_rot = 45 - 30 = 15 deg (NOT 45 + 30 = 75 deg).
        pg = _transform_pad_geometry(
            "J1", {"x": 0.0, "y": 0.0, "angle": 45.0}, 2, pad, "SIG"
        )
        self.assertIsNotNone(pg)
        self.assertEqual(pg["layer_id"], 12)
        self.assertTrue(pg["is_tht"])
        import math
        c45, s45 = math.cos(math.radians(45.0)), math.sin(math.radians(45.0))
        self.assertAlmostEqual(pg["cx_mm"], (10.0 * c45 - (-20.0) * s45) * MIL_TO_MM, delta=1e-4)
        self.assertAlmostEqual(pg["cy_mm"], (10.0 * s45 + (-20.0) * c45) * MIL_TO_MM, delta=1e-4)
        self.assertAlmostEqual(pg["rot_deg"], 15.0, delta=1e-3)
        hx = (20.0 * abs(math.cos(math.radians(15.0))) + 10.0 * abs(math.sin(math.radians(15.0)))) * MIL_TO_MM
        hy = (20.0 * abs(math.sin(math.radians(15.0))) + 10.0 * abs(math.cos(math.radians(15.0)))) * MIL_TO_MM
        self.assertAlmostEqual(pg["max_x_mm"] - pg["cx_mm"], hx, delta=1e-4)
        self.assertAlmostEqual(pg["max_y_mm"] - pg["cy_mm"], hy, delta=1e-4)
        self.assertGreater(pg["max_x_mm"] - pg["cx_mm"], pg["max_y_mm"] - pg["cy_mm"])

    def test_drill_offset_and_relative_angle_do_not_move_copper_pad(self):
        pad = {
            "num": "1",
            "layerId": 1,
            "centerX": -20.0,
            "centerY": 10.0,
            "padOffsetX": 15.0,
            "padOffsetY": -12.0,
            "padAngle": 0.0,
            "relativeAngle": 90.0,
            "defaultPad": {"padType": "RECT", "width": 40.0, "height": 20.0},
            "hole": {"holeType": "SLOT", "width": 10.0, "height": 20.0},
        }
        pg_top = _transform_pad_geometry(
            "J2", {"x": 100.0, "y": 50.0, "angle": 0.0}, 1, pad, "USB"
        )
        self.assertIsNotNone(pg_top)
        self.assertAlmostEqual(pg_top["cx_mm"], 80.0 * MIL_TO_MM, delta=1e-4)
        self.assertAlmostEqual(pg_top["cy_mm"], 60.0 * MIL_TO_MM, delta=1e-4)
        self.assertAlmostEqual(pg_top["rot_deg"], 0.0, delta=1e-3)
        self.assertAlmostEqual(pg_top["max_x_mm"] - pg_top["min_x_mm"], 40.0 * MIL_TO_MM, delta=1e-4)
        self.assertAlmostEqual(pg_top["max_y_mm"] - pg_top["min_y_mm"], 20.0 * MIL_TO_MM, delta=1e-4)

        # Bottom SMD with non-zero padOffset/relativeAngle also keeps copper anchored on centerX/Y and padAngle.
        smd_pad = {**pad, "layerId": 1, "hole": None}
        pg_bot = _transform_pad_geometry(
            "C1", {"x": 100.0, "y": 50.0, "angle": 90.0}, 2, smd_pad, "3V3"
        )
        self.assertIsNotNone(pg_bot)
        # R(90) * M_y * (-20, 10) = R(90) * (-20, -10) = (10, -20)
        self.assertAlmostEqual(pg_bot["cx_mm"], 110.0 * MIL_TO_MM, delta=1e-4)
        self.assertAlmostEqual(pg_bot["cy_mm"], 30.0 * MIL_TO_MM, delta=1e-4)
        self.assertAlmostEqual(pg_bot["rot_deg"], 90.0, delta=1e-3)

    def test_footprint_fallback_from_device_meta_when_component_attr_empty(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "fp_fallback"
            root.mkdir(parents=True, exist_ok=True)
            (root / "pcb").mkdir(exist_ok=True)
            (root / "sch" / "Schematic1").mkdir(parents=True, exist_ok=True)
            idx = {
                "name": "fp-fallback",
                "format": "folder",
                "profile": {
                    "boards": {"b1": {"uuid": "b1", "title": "Board1"}},
                    "pcbs": {"p1": {"uuid": "p1", "title": "PCB1", "board": "b1"}},
                    "schematics": {"s1": {"uuid": "s1", "name": "Schematic1", "board": "b1"}},
                    "sheets": {"sh1": {"uuid": "sh1", "title": "P1", "schematic_uuid": "s1"}},
                },
            }
            (root / "fp-fallback.eprj3").write_text(json.dumps(idx), encoding="utf-8")
            lines = [
                # Embedded DEVICE whose attributes.Footprint points to fp-hdr3
                _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "DEVICE", "uuid": "dev-h4", "client": "c1"}),
                _rec(
                    {"type": "META", "ticket": 1, "id": "META"},
                    {
                        "title": "HDR-M_2.54_1x3P",
                        "attributes": {
                            "Footprint": "fp-hdr3",
                            "Supplier Footprint": "插件",
                            "Add into BOM": "yes",
                        },
                    },
                ),
                # Embedded DEVICE whose attributes.Footprint points to fp-hdr4 (DNP)
                _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "DEVICE", "uuid": "dev-h1", "client": "c1"}),
                _rec(
                    {"type": "META", "ticket": 1, "id": "META"},
                    {
                        "title": "HDR-M_2.54_1x4P",
                        "attributes": {
                            "Footprint": "fp-hdr4",
                            "Supplier Footprint": "插件",
                            "Add into BOM": "no",
                        },
                    },
                ),
                # Embedded FOOTPRINT for 3-pin header
                _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "FOOTPRINT", "uuid": "fp-hdr3", "client": "c1"}),
                _rec({"type": "META", "ticket": 1, "id": "META"}, {"title": "HDR-TH_3P-P2.54-V-M"}),
                _rec({"type": "PAD", "ticket": 1, "id": "p1"}, {"layerId": 12, "num": "1", "centerX": -100, "centerY": 0, "hole": {"holeType": "ROUND", "width": 40, "height": 40}, "defaultPad": {"padType": "RECT", "width": 65, "height": 65}}),
                _rec({"type": "PAD", "ticket": 2, "id": "p2"}, {"layerId": 12, "num": "2", "centerX": 0, "centerY": 0, "hole": {"holeType": "ROUND", "width": 40, "height": 40}, "defaultPad": {"padType": "ELLIPSE", "width": 65, "height": 65}}),
                _rec({"type": "PAD", "ticket": 3, "id": "p3"}, {"layerId": 12, "num": "3", "centerX": 100, "centerY": 0, "hole": {"holeType": "ROUND", "width": 40, "height": 40}, "defaultPad": {"padType": "ELLIPSE", "width": 65, "height": 65}}),
                # Embedded FOOTPRINT for 4-pin header
                _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "FOOTPRINT", "uuid": "fp-hdr4", "client": "c1"}),
                _rec({"type": "META", "ticket": 1, "id": "META"}, {"title": "HDR-TH_4P-P2.54-V-M"}),
                _rec({"type": "PAD", "ticket": 1, "id": "q1"}, {"layerId": 12, "num": "1", "centerX": -150, "centerY": 0, "hole": {"holeType": "ROUND", "width": 40, "height": 40}, "defaultPad": {"padType": "RECT", "width": 65, "height": 65}}),
                _rec({"type": "PAD", "ticket": 2, "id": "q2"}, {"layerId": 12, "num": "2", "centerX": -50, "centerY": 0, "hole": {"holeType": "ROUND", "width": 40, "height": 40}, "defaultPad": {"padType": "ELLIPSE", "width": 65, "height": 65}}),
                _rec({"type": "PAD", "ticket": 3, "id": "q3"}, {"layerId": 12, "num": "3", "centerX": 50, "centerY": 0, "hole": {"holeType": "ROUND", "width": 40, "height": 40}, "defaultPad": {"padType": "ELLIPSE", "width": 65, "height": 65}}),
                _rec({"type": "PAD", "ticket": 4, "id": "q4"}, {"layerId": 12, "num": "4", "centerX": 150, "centerY": 0, "hole": {"holeType": "ROUND", "width": 40, "height": 40}, "defaultPad": {"padType": "ELLIPSE", "width": 65, "height": 65}}),
                # PCB segment
                _rec({"type": "DOCHEAD", "ticket": 10}, {"docType": "PCB", "uuid": "p1", "client": "c1"}),
                _rec({"type": "CANVAS", "ticket": 1, "id": "CANVAS"}, {"originX": 0, "originY": 0, "unit": "mil"}),
                _rec({"type": "LAYER", "ticket": 1, "id": '["LAYER",1]'}, {"layerType": "TOP", "layerName": "Top Layer", "use": True}),
                _rec({"type": "LAYER", "ticket": 1, "id": '["LAYER",2]'}, {"layerType": "BOTTOM", "layerName": "Bottom Layer", "use": True}),
                _rec({"type": "LAYER", "ticket": 1, "id": '["LAYER",11]'}, {"layerType": "OUTLINE", "layerName": "Board Outline", "use": True}),
                _rec({"type": "POLY", "ticket": 1, "id": "out"}, {"layerId": 11, "width": 10, "path": ["R", 0, 1000, 1600, 1000, 0, 0]}),
                # H4: empty Footprint attr -> must fall back to dev-h4 -> fp-hdr3 (3 pads)
                _rec({"type": "COMPONENT", "ticket": 1, "id": "c-h4"}, {"layerId": 1, "x": 500, "y": 500, "angle": 0, "attrs": {}}),
                _rec({"type": "ATTR", "ticket": 1, "id": "a1"}, {"parentId": "c-h4", "key": "Designator", "value": "H4"}),
                _rec({"type": "ATTR", "ticket": 1, "id": "a2"}, {"parentId": "c-h4", "key": "Device", "value": "dev-h4"}),
                _rec({"type": "ATTR", "ticket": 1, "id": "a3"}, {"parentId": "c-h4", "key": "Footprint", "value": ""}),
                _rec({"type": "PAD_NET", "ticket": 1, "id": '["PAD_NET","c-h4","1","p1"]'}, {"padNet": "GND"}),
                # H1: Footprint attr points to DEVICE segment dev-h1 -> must resolve fp-hdr4 (4 pads, DNP)
                _rec({"type": "COMPONENT", "ticket": 1, "id": "c-h1"}, {"layerId": 1, "x": 1100, "y": 500, "angle": 0, "attrs": {}}),
                _rec({"type": "ATTR", "ticket": 1, "id": "b1"}, {"parentId": "c-h1", "key": "Designator", "value": "H1"}),
                _rec({"type": "ATTR", "ticket": 1, "id": "b2"}, {"parentId": "c-h1", "key": "Device", "value": "dev-h1"}),
                _rec({"type": "ATTR", "ticket": 1, "id": "b3"}, {"parentId": "c-h1", "key": "Footprint", "value": "dev-h1"}),
                _rec({"type": "PAD_NET", "ticket": 1, "id": '["PAD_NET","c-h1","1","q1"]'}, {"padNet": "SWCLK"}),
            ]
            (root / "pcb" / "PCB1.epcb2").write_text("\n".join(lines), encoding="utf-8")
            (root / "sch" / "Schematic1" / "P1.esch2").write_text(
                _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "SCH_PAGE", "uuid": "sh1", "client": "c1"}),
                encoding="utf-8",
            )
            res = inspect_eprj3(root)
            self.assertEqual(res["status"], "ok")
            by_des = {c["designator"]: c for c in res["components"]}
            self.assertEqual(by_des["H4"]["footprint"], "HDR-TH_3P-P2.54-V-M")
            self.assertEqual(by_des["H4"]["pad_count"], 3)
            self.assertEqual(by_des["H4"]["tht_pad_count"], 3)
            self.assertEqual(by_des["H4"]["assembly_role"], "THT")
            self.assertEqual(by_des["H1"]["footprint"], "HDR-TH_4P-P2.54-V-M")
            self.assertEqual(by_des["H1"]["pad_count"], 4)
            self.assertEqual(by_des["H1"]["tht_pad_count"], 4)
            self.assertEqual(by_des["H1"]["assembly_role"], "DNP")
            pad_geoms = res["pcb_geometry"]["pad_geometries"]
            self.assertEqual(len(pad_geoms), 7)
            self.assertTrue(all(p["fitted"] for p in pad_geoms if p["designator"] == "H4"))
            self.assertTrue(all(not p["fitted"] for p in pad_geoms if p["designator"] == "H1"))


if __name__ == "__main__":
    unittest.main()

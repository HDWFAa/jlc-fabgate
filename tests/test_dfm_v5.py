"""v5.0 Phase A regression tests: curved/voided POURED.pourFill, footprint origin, and DFM-05 cross-net clearance."""

from __future__ import annotations

import json
import math
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from jlc_fabgate import EXIT_UNKNOWN
from jlc_fabgate.audit import audit_board, render_audit_markdown
from jlc_fabgate.dfm import (
    CROSS_NET_CLEARANCE_FAIL_MM,
    CROSS_NET_CLEARANCE_WARN_MM,
    _check_dfm_05_cross_net_clearance,
    check_pcb_dfm,
)
from jlc_fabgate.parser import (
    MIL_TO_MM,
    POUR_ARC_MAX_SAG_MM,
    POUR_ARC_MAX_SEGMENTS,
    _extract_pour_geometry_mm,
    _extract_poured_fill_geometry_mm,
    _sample_arc_adaptive_mil,
    _sample_arc_adaptive_mil_info,
    _transform_pad_geometry,
)
from jlc_fabgate.validation import UNCOVERED_CHECKS


def _rec(hdr: dict[str, Any], payload: dict[str, Any]) -> str:
    return json.dumps(hdr, separators=(",", ":")) + "||" + json.dumps(payload, separators=(",", ":")) + "|"


def _pad(
    pin_id: str,
    net: str,
    cx_mm: float,
    cy_mm: float,
    *,
    layer_id: int = 1,
    shape: str = "rect",
    width_mm: float = 0.6,
    height_mm: float = 0.6,
    rot_deg: float = 0.0,
    plated: bool = True,
    geometry_approx: str = "exact",
) -> dict[str, Any]:
    rad = math.radians(rot_deg)
    ca, sa = abs(math.cos(rad)), abs(math.sin(rad))
    hx = (width_mm / 2.0) * ca + (height_mm / 2.0) * sa
    hy = (width_mm / 2.0) * sa + (height_mm / 2.0) * ca
    des, _, pnum = pin_id.partition(".")
    return {
        "designator": des,
        "pad_num": pnum or "1",
        "pin_id": pin_id,
        "net": net,
        "layer_id": layer_id,
        "plated": plated,
        "is_tht": layer_id == 12,
        "fitted": True,
        "shape": shape,
        "geometry_approx": geometry_approx,
        "cx_mm": cx_mm,
        "cy_mm": cy_mm,
        "width_mm": width_mm,
        "height_mm": height_mm,
        "rot_deg": rot_deg,
        "radius_mm": width_mm / 2.0 if shape == "circle" else None,
        "min_x_mm": cx_mm - hx,
        "min_y_mm": cy_mm - hy,
        "max_x_mm": cx_mm + hx,
        "max_y_mm": cy_mm + hy,
    }


def _track(
    tid: str,
    layer_id: int,
    x1_mm: float,
    y1_mm: float,
    x2_mm: float,
    y2_mm: float,
    width_mm: float = 0.2,
) -> dict[str, Any]:
    return {
        "id": tid,
        "layer_id": layer_id,
        "x1_mm": x1_mm,
        "y1_mm": y1_mm,
        "x2_mm": x2_mm,
        "y2_mm": y2_mm,
        "width_mm": width_mm,
        "width_mil": width_mm / MIL_TO_MM,
    }


def _outline_rect(w: float = 40.0, h: float = 30.0) -> list[dict[str, float]]:
    return [
        {"x1_mm": 0.0, "y1_mm": 0.0, "x2_mm": w, "y2_mm": 0.0},
        {"x1_mm": w, "y1_mm": 0.0, "x2_mm": w, "y2_mm": h},
        {"x1_mm": w, "y1_mm": h, "x2_mm": 0.0, "y2_mm": h},
        {"x1_mm": 0.0, "y1_mm": h, "x2_mm": 0.0, "y2_mm": 0.0},
    ]


def _base_inspection(
    *,
    pads: list[dict[str, Any]] | None = None,
    vias: list[dict[str, Any]] | None = None,
    tracks_by_net: dict[str, list[dict[str, Any]]] | None = None,
    pours_by_net: dict[str, list[dict[str, Any]]] | None = None,
    copper_stack_order: list[int] | None = None,
) -> dict[str, Any]:
    return {
        "netlist": {},
        "pcb_geometry": {
            "outline_segments": _outline_rect(),
            "pad_geometries": pads or [],
            "pad_net_pins": [],
            "via_geometries": vias or [],
            "tracks_by_net": tracks_by_net or {},
            "pours_by_net": pours_by_net or {},
            "copper_stack_order": copper_stack_order or [1, 2],
        },
    }


class TestCurvedAndVoidedPourFill(unittest.TestCase):
    def test_arc_discretization_chord_error_and_dos_cap(self):
        # 10 mm radius quarter-circle (90 deg CCW from (R, 0) to (0, R)).
        r_mil = 10.0 / MIL_TO_MM
        pts = _sample_arc_adaptive_mil(r_mil, 0.0, 0.0, r_mil, 90.0)
        self.assertIsNotNone(pts)
        assert pts is not None
        self.assertLessEqual(len(pts), POUR_ARC_MAX_SEGMENTS)
        prev = (r_mil, 0.0)
        for cur in pts:
            mx, my = (prev[0] + cur[0]) / 2.0, (prev[1] + cur[1]) / 2.0
            sag_mm = (r_mil - math.hypot(mx, my)) * MIL_TO_MM
            self.assertGreaterEqual(sag_mm, -1e-6)
            self.assertLessEqual(sag_mm, POUR_ARC_MAX_SAG_MM + 1e-6)
            prev = cur

        # Huge radius arc (5000 mm) exceeds 0.005 mm sagitta under DoS cap -> fail closed by default.
        huge_mil = 5000.0 / MIL_TO_MM
        self.assertIsNone(_sample_arc_adaptive_mil(huge_mil, 0.0, 0.0, huge_mil, 90.0))
        huge_pts, huge_sag, huge_err, _ = _sample_arc_adaptive_mil_info(
            huge_mil, 0.0, 0.0, huge_mil, 90.0, allow_over_sag=True
        )
        self.assertIsNotNone(huge_pts)
        assert huge_pts is not None
        self.assertEqual(len(huge_pts), POUR_ARC_MAX_SEGMENTS)
        self.assertGreater(huge_sag, POUR_ARC_MAX_SAG_MM)
        self.assertEqual(huge_err, "arc_chord_error_exceeds_limit")

        # G04: 359.9 deg and 359.99 deg arcs (chord 100 mil) exceed 0.005 mm chord error at 128 segs -> unknown!
        for ang, min_sag in ((359.9, 0.43), (359.99, 4.30)):
            with self.subTest(angle_deg=ang):
                self.assertIsNone(_sample_arc_adaptive_mil(0.0, 0.0, 100.0, 0.0, ang))
                pts_ov, sag_ov, err_ov, _ = _sample_arc_adaptive_mil_info(
                    0.0, 0.0, 100.0, 0.0, ang, allow_over_sag=True
                )
                self.assertIsNotNone(pts_ov)
                self.assertEqual(err_ov, "arc_chord_error_exceeds_limit")
                self.assertGreater(sag_ov, min_sag)
                poured_big_arc = {"pourFill": [{"fill": True, "path": [[0, 0, "ARC", ang, 10, 0, 0, 0]]}]}
                r_big = _extract_poured_fill_geometry_mm(1, "p_big", {"pourType": "SOLID"}, poured_big_arc)
                self.assertEqual(r_big["geometry_status"], "unknown")
                self.assertEqual(r_big["reason"], "arc_chord_error_exceeds_limit")
                self.assertGreater(r_big["chord_error_mm"], min_sag)

        # Full-circle CIRCLE and spoke ARC exceeding segment cap must also return unknown.
        huge_circle = {"pourFill": [{"fill": True, "path": [["CIRCLE", 0, 0, huge_mil / 10.0]]}]}
        r_hc = _extract_poured_fill_geometry_mm(1, "p_hc", {"pourType": "SOLID"}, huge_circle)
        self.assertEqual(r_hc["geometry_status"], "unknown")
        self.assertEqual(r_hc["reason"], "arc_chord_error_exceeds_limit")
        self.assertGreater(r_hc["chord_error_mm"], POUR_ARC_MAX_SAG_MM)

        huge_spoke = {
            "pourFill": [
                {"fill": True, "path": [[0, 0, 100, 0, 100, 100, 0, 100, 0, 0]]},
                {"fill": False, "strokeWidth": 1, "path": [[0, 0, "ARC", 359.9, 10, 0]]},
            ]
        }
        r_hs = _extract_poured_fill_geometry_mm(1, "p_hs", {"pourType": "SOLID"}, huge_spoke)
        self.assertEqual(r_hs["geometry_status"], "unknown")
        self.assertEqual(r_hs["reason"], "arc_chord_error_exceeds_limit")

        # Full 360 deg / zero-chord non-zero arc must fail closed.
        self.assertIsNone(_sample_arc_adaptive_mil(0.0, 0.0, 0.0, 100.0, 360.0))
        self.assertIsNone(_sample_arc_adaptive_mil(10.0, 10.0, 10.0, 10.0, 90.0))

    def test_curved_poured_fill_connects_pads_and_tracks_via_dfm04(self):
        # 0.1x units: scale 10x -> radius 100 mil = 2.54 mm semicircle + chord closing on Y=2.54 mm.
        # Arc starts at (20, 10) -> (5.08, 2.54 mm), sweeps +180 deg CCW around (2.54, 2.54 mm)
        # to (0, 10) -> (0, 2.54 mm), bowing upward to y = 5.08 mm in Y-up PCB coords.
        poured = {
            "pourFill": [
                {
                    "fill": True,
                    "strokeWidth": 0,
                    "path": [[20, 10, "ARC", 180, 0, 10, "L", 20, 10]],
                }
            ]
        }
        pour = _extract_poured_fill_geometry_mm(1, "p_arc", {"pourType": {"pourType": "SOLID"}}, poured)
        self.assertEqual(pour["geometry_status"], "polygon")
        self.assertTrue(pour["has_arc"])
        self.assertEqual(pour["hole_count"], 0)
        # Pad inside the curved belly (x=2.54, y=4.0 mm) and pad near the chord edge (x=2.54, y=2.58 mm) connect.
        p_in = _pad("U1.1", "5V", 2.54, 4.0, shape="circle", width_mm=0.3, height_mm=0.3)
        p_edge = _pad("U2.1", "5V", 2.54, 2.58, shape="circle", width_mm=0.3, height_mm=0.3)
        dfm = check_pcb_dfm(_base_inspection(pads=[p_in, p_edge], pours_by_net={"5V": [pour]}))
        dfm04 = next(c for c in dfm["checks"] if c["rule_id"] == "DFM-04")
        self.assertEqual(dfm04["status"], "PASS")
        self.assertEqual(dfm04["routed_net_count"], 1)

        # Pad placed outside the chord (y=1.0 mm) must NOT connect.
        p_out = _pad("U3.1", "5V", 2.54, 1.0, shape="circle", width_mm=0.3, height_mm=0.3)
        dfm_out = check_pcb_dfm(_base_inspection(pads=[p_in, p_out], pours_by_net={"5V": [pour]}))
        dfm04_out = next(c for c in dfm_out["checks"] if c["rule_id"] == "DFM-04")
        self.assertEqual(dfm04_out["status"], "FAIL")
        self.assertEqual(dfm04_out["findings"][0]["code"], "DISCONNECTED_NET_ISLANDS")

    def test_void_hole_excludes_pad_and_nested_island_connects(self):
        # 0.1x units -> scale 10x -> outer 0..1000 mil (0..25.4 mm), hole 200..800 mil (5.08..20.32 mm),
        # inner island 400..600 mil (10.16..15.24 mm).
        poured = {
            "pourFill": [
                {
                    "fill": True,
                    "strokeWidth": 0,
                    "path": [
                        [0, 0, 100, 0, 100, 100, 0, 100, 0, 0],
                        [20, 20, 20, 80, 80, 80, 80, 20, 20, 20],
                        [40, 40, 60, 40, 60, 60, 40, 60, 40, 40],
                    ],
                }
            ]
        }
        pour = _extract_poured_fill_geometry_mm(1, "p_void", {"pourType": "SOLID"}, poured)
        self.assertEqual(pour["geometry_status"], "polygon")
        self.assertEqual(pour["island_count"], 2)
        self.assertEqual(pour["hole_count"], 1)
        self.assertEqual(pour["polygons_mm"], [])
        self.assertEqual(pour["regions_mm"][0]["ring_roles"], ["outer", "hole", "outer"])

        # Pad on outer solid ring (2.0, 2.0) and pad strictly inside the moat hole (7.5, 7.5) -> DISCONNECTED!
        p_ring = _pad("U1.1", "GND", 2.0, 2.0, width_mm=0.5, height_mm=0.5)
        p_void = _pad("U2.1", "GND", 7.5, 7.5, width_mm=0.5, height_mm=0.5)
        dfm_void = check_pcb_dfm(_base_inspection(pads=[p_ring, p_void], pours_by_net={"GND": [pour]}))
        dfm04_void = next(c for c in dfm_void["checks"] if c["rule_id"] == "DFM-04")
        self.assertEqual(dfm04_void["status"], "FAIL")
        self.assertEqual(dfm04_void["findings"][0]["code"], "DISCONNECTED_NET_ISLANDS")

        # Pad on outer solid ring (2.0, 2.0) and pad on nested depth-2 island (12.7, 12.7) WITHOUT bridge -> DISCONNECTED! (G01)
        p_island = _pad("U3.1", "GND", 12.7, 12.7, width_mm=0.5, height_mm=0.5)
        dfm_isl = check_pcb_dfm(_base_inspection(pads=[p_ring, p_island], pours_by_net={"GND": [pour]}))
        dfm04_isl = next(c for c in dfm_isl["checks"] if c["rule_id"] == "DFM-04")
        self.assertEqual(dfm04_isl["status"], "FAIL")
        self.assertEqual(dfm04_isl["findings"][0]["code"], "DISCONNECTED_NET_ISLANDS")

        # Bridging outer ring (2.0, 2.0) to nested island (12.7, 12.7) via a track restores PASS.
        t_bridge = _track("tb", 1, 2.0, 2.0, 12.7, 12.7, 0.2)
        dfm_br = check_pcb_dfm(_base_inspection(pads=[p_ring, p_island], tracks_by_net={"GND": [t_bridge]}, pours_by_net={"GND": [pour]}))
        dfm04_br = next(c for c in dfm_br["checks"] if c["rule_id"] == "DFM-04")
        self.assertEqual(dfm04_br["status"], "PASS")

        # Bridging outer ring to nested island via a thermal-relief spoke also restores PASS.
        poured_spoked = {
            "pourFill": [
                poured["pourFill"][0],
                {"fill": False, "strokeWidth": 1, "path": [[10, 50, "L", 45, 50]]},
            ]
        }
        pour_spoked = _extract_poured_fill_geometry_mm(1, "p_void_sp", {"pourType": "SOLID"}, poured_spoked)
        self.assertEqual(pour_spoked["geometry_status"], "polygon")
        dfm_sp = check_pcb_dfm(_base_inspection(pads=[p_ring, p_island], pours_by_net={"GND": [pour_spoked]}))
        dfm04_sp = next(c for c in dfm_sp["checks"] if c["rule_id"] == "DFM-04")
        self.assertEqual(dfm04_sp["status"], "PASS")

    def test_g01_disjoint_solid_islands_fail_regardless_of_subpath_grouping(self):
        # 0.1x units -> scale 10x -> A = (0..1000 mil = 0..25.4 mm), Z = (1100..1500 mil = 27.94..38.1 mm), gap = 2.54 mm.
        rect_a = [0, 0, 100, 0, 100, 100, 0, 100, 0, 0]
        rect_z = [110, 0, 150, 0, 150, 100, 110, 100, 110, 0]
        cases = [
            ("grouped_single_item", {"pourFill": [{"fill": True, "strokeWidth": 0, "path": [rect_a, rect_z]}]}),
            (
                "split_two_items",
                {
                    "pourFill": [
                        {"fill": True, "strokeWidth": 0, "path": rect_a},
                        {"fill": True, "strokeWidth": 0, "path": rect_z},
                    ]
                },
            ),
        ]
        for label, poured in cases:
            with self.subTest(label=label):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td) / f"g01_{label}"
                    (root / "pcb").mkdir(parents=True)
                    (root / "sch" / "S1").mkdir(parents=True)
                    idx = {
                        "name": root.name,
                        "profile": {
                            "boards": {"b1": {"title": "B1", "uuid": "b1"}},
                            "pcbs": {"p1": {"title": "PCB1", "uuid": "pcb1", "board": "b1"}},
                            "schematics": {},
                            "sheets": {},
                        },
                    }
                    (root / f"{root.name}.eprj3").write_text(json.dumps(idx), encoding="utf-8")
                    fp_uuid = "fp-1"
                    # Pad centers at (2, 2) mm and (30, 12.7) mm in mil.
                    p1x, p1y = 2.0 / MIL_TO_MM, 2.0 / MIL_TO_MM
                    p2x, p2y = 30.0 / MIL_TO_MM, 12.7 / MIL_TO_MM
                    pcb_lines = [
                        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "FOOTPRINT", "uuid": fp_uuid, "client": "c1"}),
                        _rec({"type": "META", "ticket": 1, "id": "META"}, {"title": "TP"}),
                        _rec(
                            {"type": "PAD", "ticket": 1, "id": "p1"},
                            {"num": "1", "layerId": 1, "centerX": 0, "centerY": 0, "defaultPad": {"padType": "RECT", "width": 23.622, "height": 23.622}},
                        ),
                        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "PCB", "uuid": "pcb1", "client": "c1"}),
                        _rec({"type": "CANVAS", "ticket": 1, "id": "CANVAS"}, {"unit": "mil"}),
                        _rec({"type": "LAYER", "ticket": 1, "id": "1"}, {"layerId": 1, "layerType": "TOP", "layerName": "Top", "use": True}),
                        _rec({"type": "LAYER", "ticket": 1, "id": "2"}, {"layerId": 2, "layerType": "BOTTOM", "layerName": "Bottom", "use": True}),
                        _rec({"type": "POLY", "ticket": 1, "id": "ol"}, {"layerId": 11, "path": ["R", 0, 1200, 1600, 1200]}),
                        _rec({"type": "COMPONENT", "ticket": 1, "id": "c1"}, {"layerId": 1, "x": p1x, "y": p1y, "angle": 0, "attrs": {"Designator": "TP1", "Footprint": fp_uuid}}),
                        _rec({"type": "COMPONENT", "ticket": 1, "id": "c2"}, {"layerId": 1, "x": p2x, "y": p2y, "angle": 0, "attrs": {"Designator": "TP2", "Footprint": fp_uuid}}),
                        _rec({"type": "PAD_NET", "ticket": 1, "id": ["PAD_NET", "c1", "1", "p1"]}, {"padNet": "TEST"}),
                        _rec({"type": "PAD_NET", "ticket": 1, "id": ["PAD_NET", "c2", "1", "p1"]}, {"padNet": "TEST"}),
                        _rec({"type": "POUR", "ticket": 1, "id": "pr1"}, {"layerId": 1, "netName": "TEST", "pourType": {"pourType": "SOLID"}, "path": [["R", 0, 1000, 1500, 1000]]}),
                        _rec({"type": "POURED", "ticket": 1, "id": ["POURED", "pr1"]}, poured),
                    ]
                    (root / "pcb" / "PCB1.epcb2").write_text("\n".join(pcb_lines), encoding="utf-8")
                    (root / "sch" / "S1" / "P1.esch2").write_text(
                        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "SCH_PAGE", "uuid": "s1", "client": "c1"}),
                        encoding="utf-8",
                    )
                    res = audit_board(root)
                    self.assertEqual(res["exit_code"], EXIT_UNKNOWN)
                    dfm04 = next(c for c in res["pcb_dfm"]["checks"] if c["rule_id"] == "DFM-04")
                    self.assertEqual(dfm04["status"], "FAIL")
                    self.assertIn("DISCONNECTED_NET_ISLANDS", {f["code"] for f in dfm04["findings"]})

    def test_g06_ambiguous_pour_rect_params_stroke_and_same_winding_fail_closed(self):
        # Same-winding nested rings: even-odd punches hole, EasyEDA viewer's nonzero fills solid -> unknown!
        same_winding = {
            "pourFill": [
                {
                    "fill": True,
                    "strokeWidth": 0,
                    "path": [
                        [0, 0, 100, 0, 100, 100, 0, 100, 0, 0],
                        [20, 20, 40, 20, 40, 40, 20, 40, 20, 20],
                    ],
                }
            ]
        }
        r_sw = _extract_poured_fill_geometry_mm(1, "p_sw", {"pourType": "SOLID"}, same_winding)
        self.assertEqual(r_sw["geometry_status"], "unknown")
        self.assertEqual(r_sw["reason"], "ambiguous_fill_rule_same_winding")

        # Rotated or rounded R in pourFill disagrees with geom.ts -> unknown!
        for label, r_item in (
            ("rotated", ["R", 0, 100, 50, 50, 45]),
            ("rounded", ["R", 0, 100, 50, 50, 0, 5]),
            ("rot_and_round", ["R", 0, 100, 50, 50, 30, 5]),
        ):
            with self.subTest(label=label):
                r_res = _extract_poured_fill_geometry_mm(
                    1, "p_r", {"pourType": "SOLID"}, {"pourFill": [{"fill": True, "strokeWidth": 0, "path": [r_item]}]}
                )
                self.assertEqual(r_res["geometry_status"], "unknown")
                self.assertEqual(r_res["reason"], "ambiguous_pour_rect_params")

        # Explicit strokeWidth > 0 on a filled pourFill item widens copper in pcb.ts -> unknown!
        r_stw = _extract_poured_fill_geometry_mm(
            1, "p_stw", {"pourType": "SOLID"}, {"pourFill": [{"fill": True, "strokeWidth": 2, "path": [[0, 0, 10, 0, 10, 10, 0, 10, 0, 0]]}]}
        )
        self.assertEqual(r_stw["geometry_status"], "unknown")
        self.assertEqual(r_stw["reason"], "ambiguous_pour_fill_stroke_width")

        # Rotated R in unpoured POUR.path -> unknown!
        r_unp = _extract_pour_geometry_mm(1, {"netName": "GND", "path": ["R", 0, 100, 50, 50, 15]})
        self.assertEqual(r_unp["geometry_status"], "unknown")
        self.assertEqual(r_unp["reason"], "ambiguous_pour_rect_rotation")

    def test_thermal_relief_spokes_connect_pad_inside_void(self):
        # Outer 0..1000 mil, hole 200..400 mil (5.08..10.16 mm), spoke from hole center (300,300) to (100,300).
        poured = {
            "pourFill": [
                {
                    "fill": True,
                    "strokeWidth": 0,
                    "path": [
                        [0, 0, 100, 0, 100, 100, 0, 100, 0, 0],
                        [20, 20, 20, 40, 40, 40, 40, 20, 20, 20],
                    ],
                },
                {
                    "fill": False,
                    "strokeWidth": 1,
                    "path": [[30, 30, "L", 10, 30]],
                },
            ]
        }
        pour = _extract_poured_fill_geometry_mm(1, "p_spoke", {"pourType": "SOLID"}, poured)
        self.assertEqual(pour["geometry_status"], "polygon")
        self.assertEqual(len(pour["stroke_segments_mm"]), 1)
        self.assertAlmostEqual(pour["stroke_segments_mm"][0]["width_mm"], 10.0 * MIL_TO_MM, delta=1e-4)

        p_ring = _pad("U1.1", "GND", 20.0, 20.0, width_mm=0.5, height_mm=0.5)
        p_tht = _pad("J1.1", "GND", 300 * MIL_TO_MM, 300 * MIL_TO_MM, layer_id=12, shape="circle", width_mm=1.0, height_mm=1.0)
        dfm = check_pcb_dfm(_base_inspection(pads=[p_ring, p_tht], pours_by_net={"GND": [pour]}))
        dfm04 = next(c for c in dfm["checks"] if c["rule_id"] == "DFM-04")
        self.assertEqual(dfm04["status"], "PASS")

    def test_invalid_poured_fills_fail_closed_with_exit_code_2(self):
        cases = [
            ("unclosed", {"pourFill": [{"fill": True, "path": [[0, 0, "L", 10, 0, 10, 10]]}]}),
            ("bowtie", {"pourFill": [{"fill": True, "path": [[0, 0, 10, 10, 0, 10, 10, 0, 0, 0]]}]}),
            ("unknown_opcode", {"pourFill": [{"fill": True, "path": [[0, 0, "SPLINE", 5, 5, 10, 10, 0, 0]]}]}),
            ("cubic_bezier", {"pourFill": [{"fill": True, "path": [[0, 0, "C", 1, 1, 2, 2, 3, 3, 0, 0]]}]}),
            ("quad_bezier", {"pourFill": [{"fill": True, "path": [[0, 0, "Q", 1, 1, 2, 2, 0, 0]]}]}),
            ("empty", {"pourFill": []}),
            ("stroke_only", {"pourFill": [{"fill": False, "strokeWidth": 1, "path": [[0, 0, "L", 10, 0]]}]}),
            ("full_360_arc", {"pourFill": [{"fill": True, "path": [[0, 0, "ARC", 360, 10, 0, 0, 0]]}]}),
        ]
        for label, poured in cases:
            with self.subTest(label=label):
                res = _extract_poured_fill_geometry_mm(1, "p_bad", {"pourType": "SOLID"}, poured)
                self.assertEqual(res["geometry_status"], "unknown")

        # Verify end-to-end exit code 2 on an actual .eprj3 with unclosed POURED.pourFill.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "bad_pour_proj"
            (root / "pcb").mkdir(parents=True)
            (root / "sch" / "S1").mkdir(parents=True)
            idx = {
                "name": "bad_pour_proj",
                "profile": {
                    "boards": {"b1": {"title": "B1", "uuid": "b1"}},
                    "pcbs": {"p1": {"title": "PCB1", "uuid": "pcb1", "board": "b1"}},
                    "schematics": {},
                    "sheets": {},
                },
            }
            (root / "bad_pour_proj.eprj3").write_text(json.dumps(idx), encoding="utf-8")
            fp_uuid = "fp-1"
            pcb_lines = [
                _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "FOOTPRINT", "uuid": fp_uuid, "client": "c1"}),
                _rec({"type": "META", "ticket": 1, "id": "META"}, {"title": "R0603"}),
                _rec(
                    {"type": "PAD", "ticket": 1, "id": "p1"},
                    {"num": "1", "layerId": 1, "centerX": 0, "centerY": 0, "defaultPad": {"padType": "RECT", "width": 20, "height": 20}},
                ),
                _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "PCB", "uuid": "pcb1", "client": "c1"}),
                _rec({"type": "CANVAS", "ticket": 1, "id": "CANVAS"}, {"unit": "mil"}),
                _rec({"type": "LAYER", "ticket": 1, "id": "1"}, {"layerId": 1, "layerType": "TOP", "layerName": "Top", "use": True}),
                _rec({"type": "LAYER", "ticket": 1, "id": "2"}, {"layerId": 2, "layerType": "BOTTOM", "layerName": "Bottom", "use": True}),
                _rec({"type": "POLY", "ticket": 1, "id": "ol"}, {"layerId": 11, "path": ["R", 0, 1000, 1000, 1000]}),
                _rec({"type": "COMPONENT", "ticket": 1, "id": "c1"}, {"layerId": 1, "x": 200, "y": 500, "angle": 0, "attrs": {"Designator": "R1", "Footprint": fp_uuid}}),
                _rec({"type": "COMPONENT", "ticket": 1, "id": "c2"}, {"layerId": 1, "x": 600, "y": 500, "angle": 0, "attrs": {"Designator": "R2", "Footprint": fp_uuid}}),
                _rec({"type": "PAD_NET", "ticket": 1, "id": ["PAD_NET", "c1", "1", "p1"]}, {"padNet": "GND"}),
                _rec({"type": "PAD_NET", "ticket": 1, "id": ["PAD_NET", "c2", "1", "p1"]}, {"padNet": "GND"}),
                _rec({"type": "POUR", "ticket": 1, "id": "pr1"}, {"layerId": 1, "netName": "GND", "pourType": {"pourType": "SOLID"}, "path": [["R", 0, 1000, 1000, 1000]]}),
                _rec({"type": "POURED", "ticket": 1, "id": ["POURED", "pr1"]}, {"pourFill": [{"fill": True, "path": [[0, 0, "L", 50, 0, 50, 50]]}]}),
            ]
            (root / "pcb" / "PCB1.epcb2").write_text("\n".join(pcb_lines), encoding="utf-8")
            (root / "sch" / "S1" / "P1.esch2").write_text(
                _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "SCH_PAGE", "uuid": "s1", "client": "c1"}),
                encoding="utf-8",
            )
            res = audit_board(root)
            self.assertEqual(res["exit_code"], EXIT_UNKNOWN)
            dfm04 = next(c for c in res["pcb_dfm"]["checks"] if c["rule_id"] == "DFM-04")
            self.assertEqual(dfm04["status"], "FAIL")
            self.assertIn("POUR_GEOMETRY_UNKNOWN", {f["code"] for f in dfm04["findings"]})

    def test_footprint_canvas_origin_subtracted_before_rotate_and_mirror(self):
        # Replicates RA6E2 C0402: originX=16.7323 mil, pad 1 at (0,0), pad 2 at (33.4646, 0).
        comp = {"x": 5435.3245, "y": -2602.58, "angle": 90}
        pad1 = {"num": "1", "layerId": 1, "centerX": 0.0, "centerY": 0.0, "padAngle": -90, "defaultPad": {"padType": "RECT", "width": 25.5906, "height": 23.622}}
        pad2 = {"num": "2", "layerId": 1, "centerX": 33.4646, "centerY": 0.0, "padAngle": -90, "defaultPad": {"padType": "RECT", "width": 25.5906, "height": 23.622}}
        g1 = _transform_pad_geometry("C10", comp, 1, pad1, "GND", fp_origin_x=16.7323, fp_origin_y=0.0)
        g2 = _transform_pad_geometry("C10", comp, 1, pad2, "P213", fp_origin_x=16.7323, fp_origin_y=0.0)
        assert g1 is not None and g2 is not None
        self.assertAlmostEqual(g1["cy_mm"], (-2602.58 - 16.7323) * MIL_TO_MM, delta=1e-4)
        self.assertAlmostEqual(g2["cy_mm"], (-2602.58 + 16.7323) * MIL_TO_MM, delta=1e-4)
        self.assertAlmostEqual((g1["cy_mm"] + g2["cy_mm"]) / 2.0, -2602.58 * MIL_TO_MM, delta=1e-4)


class TestDFM05CrossNetClearance(unittest.TestCase):
    def test_cross_net_short_fail_warn_pass_thresholds(self):
        # Two parallel horizontal tracks of width 0.2 mm (half-width 0.1 mm).
        # Center dy = 0.2 + clearance_mm.
        cases = [
            ("short_cross", _track("t1", 1, 2.0, 5.0, 8.0, 5.0, 0.2), _track("t2", 1, 5.0, 2.0, 5.0, 8.0, 0.2), "FAIL", "CROSS_NET_SHORT"),
            ("short_touch", _track("t1", 1, 2.0, 5.0, 8.0, 5.0, 0.2), _track("t2", 1, 2.0, 5.2005, 8.0, 5.2005, 0.2), "FAIL", "CROSS_NET_SHORT"),
            ("fail_lt_3_5mil", _track("t1", 1, 2.0, 5.0, 8.0, 5.0, 0.2), _track("t2", 1, 2.0, 5.25, 8.0, 5.25, 0.2), "FAIL", "CROSS_NET_CLEARANCE_FAIL"),
            ("warn_3_5_to_5mil", _track("t1", 1, 2.0, 5.0, 8.0, 5.0, 0.2), _track("t2", 1, 2.0, 5.30, 8.0, 5.30, 0.2), "WARN", "CROSS_NET_CLEARANCE_WARN"),
            ("pass_ge_5mil", _track("t1", 1, 2.0, 5.0, 8.0, 5.0, 0.2), _track("t2", 1, 2.0, 5.327, 8.0, 5.327, 0.2), "PASS", "CROSS_NET_CLEARANCE_OK"),
        ]
        for label, ta, tb, exp_status, exp_code in cases:
            with self.subTest(label=label):
                res = _check_dfm_05_cross_net_clearance([], [], {"NET_A": [ta], "NET_B": [tb]}, [1, 2])
                self.assertEqual(res["status"], exp_status)
                self.assertEqual(res["findings"][0]["code"], exp_code)

        # Verify threshold constants match JLC 3.5 mil / 5.0 mil rules.
        self.assertAlmostEqual(CROSS_NET_CLEARANCE_FAIL_MM, 0.0889, delta=1e-6)
        self.assertAlmostEqual(CROSS_NET_CLEARANCE_WARN_MM, 0.127, delta=1e-6)

    def test_same_net_empty_net_and_different_layer_ignored(self):
        # Same net overlap -> PASS
        r_same = _check_dfm_05_cross_net_clearance(
            [], [], {"VCC": [_track("t1", 1, 1.0, 1.0, 5.0, 1.0), _track("t2", 1, 3.0, 0.0, 3.0, 2.0)]}, [1, 2]
        )
        self.assertEqual(r_same["status"], "PASS")
        # Empty net overlap -> PASS
        r_empty = _check_dfm_05_cross_net_clearance(
            [], [], {"": [_track("t1", 1, 1.0, 1.0, 5.0, 1.0)], "VCC": [_track("t2", 1, 3.0, 0.0, 3.0, 2.0)]}, [1, 2]
        )
        self.assertEqual(r_empty["status"], "PASS")
        # Different copper layers crossing -> PASS
        r_layer = _check_dfm_05_cross_net_clearance(
            [], [], {"NET_A": [_track("t1", 1, 1.0, 1.0, 5.0, 1.0)], "NET_B": [_track("t2", 2, 3.0, 0.0, 3.0, 2.0)]}, [1, 2]
        )
        self.assertEqual(r_layer["status"], "PASS")

    def test_through_via_shorts_bottom_track_while_blind_via_isolated(self):
        t_bot = _track("tb", 2, 4.0, 5.0, 6.0, 5.0, 0.2)
        v_thru = {
            "id": "v1",
            "net": "VCC",
            "cx_mm": 5.0,
            "cy_mm": 5.0,
            "outer_diameter_mm": 0.6,
            "via_type": "NORMAL",
            "plated": True,
            "connected_layers": [1, 15, 16, 2],
            "layer_span_known": True,
        }
        r_short = _check_dfm_05_cross_net_clearance([], [v_thru], {"GND": [t_bot]}, [1, 15, 16, 2])
        self.assertEqual(r_short["status"], "FAIL")
        self.assertEqual(r_short["findings"][0]["code"], "CROSS_NET_SHORT")
        self.assertEqual(r_short["findings"][0]["layer_id"], 2)

        v_blind = {
            **v_thru,
            "id": "v2",
            "via_type": "BLIND",
            "connected_layers": [1, 15],
        }
        r_iso = _check_dfm_05_cross_net_clearance([], [v_blind], {"GND": [t_bot]}, [1, 15, 16, 2])
        self.assertEqual(r_iso["status"], "PASS")

    def test_rotated_obb_and_oval_stadium_exact_clearance(self):
        # Two 1.0 x 0.4 mm rect pads rotated 45 deg: their AABBs overlap diagonally,
        # yet exact rotated OBB clearance is strictly > 0.127 mm!
        # Along normal (-sin45, cos45), half-thickness is 0.2 mm; centers separated by 0.6 mm along normal -> gap = 0.20 mm.
        s2 = math.sqrt(2.0) / 2.0
        p1 = _pad("U1.1", "NET_A", 5.0, 5.0, shape="rect", width_mm=1.0, height_mm=0.4, rot_deg=45.0)
        p2 = _pad("U2.1", "NET_B", 5.0 - 0.6 * s2, 5.0 + 0.6 * s2, shape="rect", width_mm=1.0, height_mm=0.4, rot_deg=45.0)
        r_obb = _check_dfm_05_cross_net_clearance([p1, p2], [], {}, [1, 2])
        self.assertEqual(r_obb["status"], "PASS")
        self.assertAlmostEqual(r_obb["min_clearance_mm"], 0.2, delta=1e-4)

        # Stadium oval pad (width 2.0, height 0.6 -> semicircle endcap radius 0.3, spine [-0.7, +0.7])
        # vs circular pad (radius 0.2) right off the endcap along X at distance 1.0 + 0.2 + 0.1 = 1.3 mm -> gap = 0.10 mm (WARN).
        p_oval = _pad("J1.1", "NET_A", 10.0, 10.0, shape="oval", width_mm=2.0, height_mm=0.6, rot_deg=0.0)
        p_circ = _pad("J2.1", "NET_B", 11.3, 10.0, shape="circle", width_mm=0.4, height_mm=0.4)
        r_oval = _check_dfm_05_cross_net_clearance([p_oval, p_circ], [], {}, [1, 2])
        self.assertEqual(r_oval["status"], "WARN")
        self.assertEqual(r_oval["findings"][0]["code"], "CROSS_NET_CLEARANCE_WARN")
        self.assertAlmostEqual(r_oval["min_clearance_mm"], 0.1, delta=1e-4)

    def test_dfm05_untrusted_net_name_anti_markdown_injection(self):
        evil_net = "GND\n## INJECTED_HEADER\n`cmd`"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "inj_dfm05"
            (root / "pcb").mkdir(parents=True)
            (root / "sch" / "S1").mkdir(parents=True)
            idx = {
                "name": "inj_dfm05",
                "profile": {
                    "boards": {"b1": {"title": "B1", "uuid": "b1"}},
                    "pcbs": {"p1": {"title": "PCB1", "uuid": "pcb1", "board": "b1"}},
                    "schematics": {},
                    "sheets": {},
                },
            }
            (root / "inj_dfm05.eprj3").write_text(json.dumps(idx), encoding="utf-8")
            pcb_lines = [
                _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "PCB", "uuid": "pcb1", "client": "c1"}),
                _rec({"type": "CANVAS", "ticket": 1, "id": "CANVAS"}, {"unit": "mil"}),
                _rec({"type": "LAYER", "ticket": 1, "id": "1"}, {"layerId": 1, "layerType": "TOP", "layerName": "Top", "use": True}),
                _rec({"type": "LAYER", "ticket": 1, "id": "2"}, {"layerId": 2, "layerType": "BOTTOM", "layerName": "Bottom", "use": True}),
                _rec({"type": "POLY", "ticket": 1, "id": "ol"}, {"layerId": 11, "path": ["R", 0, 1000, 1000, 1000]}),
                _rec({"type": "LINE", "ticket": 1, "id": "t1"}, {"layerId": 1, "netName": evil_net, "startX": 200, "startY": 500, "endX": 800, "endY": 500, "width": 10}),
                _rec({"type": "LINE", "ticket": 1, "id": "t2"}, {"layerId": 1, "netName": "VCC", "startX": 500, "startY": 200, "endX": 500, "endY": 800, "width": 10}),
            ]
            (root / "pcb" / "PCB1.epcb2").write_text("\n".join(pcb_lines), encoding="utf-8")
            (root / "sch" / "S1" / "P1.esch2").write_text(
                _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "SCH_PAGE", "uuid": "s1", "client": "c1"}),
                encoding="utf-8",
            )
            res = audit_board(root)
            self.assertEqual(res["exit_code"], EXIT_UNKNOWN)
            self.assertEqual(res["uncovered_checks"], list(UNCOVERED_CHECKS))
            self.assertTrue(res["requires_native_drc"])

            clr_actions = [a for a in res["agent_actions"] if a["rule_code"] == "CROSS_NET_SHORT"]
            self.assertEqual(len(clr_actions), 1)
            act = clr_actions[0]
            self.assertEqual(act["priority"], "P0_BLOCKER")
            self.assertIn(evil_net, act["untrusted_data"]["nets"])
            self.assertNotIn("\n", act["summary"])
            self.assertNotIn("\n", act["suggested_fix"])
            self.assertNotIn("## INJECTED_HEADER", act["summary"])

            md = render_audit_markdown(res)
            for line in md.splitlines():
                self.assertFalse(line.lstrip().startswith("## INJECTED_HEADER"), f"Injected header: {line}")

    def test_g02_adaptive_arc_trace_catches_short_and_dedups_by_parent_id(self):
        # L1 net A semicircle from (40, 0) to (-40, 0) mm, +180 deg CCW, width 0.15 mm.
        # Net B circular pad diameter 0.15 mm at polar (40.14 mm, pi/32) -> true clearance = -0.010 mm!
        r_arc_mm = 40.0
        pad_r_polar = 40.14
        theta = math.pi / 32.0
        px_mm = pad_r_polar * math.cos(theta)
        py_mm = pad_r_polar * math.sin(theta)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "g02_arc_short"
            (root / "pcb").mkdir(parents=True)
            (root / "sch" / "S1").mkdir(parents=True)
            idx = {
                "name": "g02_arc_short",
                "profile": {
                    "boards": {"b1": {"title": "B1", "uuid": "b1"}},
                    "pcbs": {"p1": {"title": "PCB1", "uuid": "pcb1", "board": "b1"}},
                    "schematics": {},
                    "sheets": {},
                },
            }
            (root / "g02_arc_short.eprj3").write_text(json.dumps(idx), encoding="utf-8")
            fp_uuid = "fp-c"
            d_mil = 0.15 / MIL_TO_MM
            pcb_lines = [
                _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "FOOTPRINT", "uuid": fp_uuid, "client": "c1"}),
                _rec({"type": "META", "ticket": 1, "id": "META"}, {"title": "PAD_C"}),
                _rec(
                    {"type": "PAD", "ticket": 1, "id": "p1"},
                    {"num": "1", "layerId": 1, "centerX": 0, "centerY": 0, "defaultPad": {"padType": "ELLIPSE", "width": d_mil, "height": d_mil}},
                ),
                _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "PCB", "uuid": "pcb1", "client": "c1"}),
                _rec({"type": "CANVAS", "ticket": 1, "id": "CANVAS"}, {"unit": "mil"}),
                _rec({"type": "LAYER", "ticket": 1, "id": "1"}, {"layerId": 1, "layerType": "TOP", "layerName": "Top", "use": True}),
                _rec({"type": "LAYER", "ticket": 1, "id": "2"}, {"layerId": 2, "layerType": "BOTTOM", "layerName": "Bottom", "use": True}),
                _rec({"type": "POLY", "ticket": 1, "id": "ol"}, {"layerId": 11, "path": ["R", -2000, 2000, 4000, 4000]}),
                _rec(
                    {"type": "ARC", "ticket": 1, "id": "arcA"},
                    {
                        "layerId": 1,
                        "netName": "NET_A",
                        "startX": r_arc_mm / MIL_TO_MM,
                        "startY": 0.0,
                        "endX": -r_arc_mm / MIL_TO_MM,
                        "endY": 0.0,
                        "angle": 180.0,
                        "width": 0.15 / MIL_TO_MM,
                    },
                ),
                _rec(
                    {"type": "COMPONENT", "ticket": 1, "id": "cB"},
                    {
                        "layerId": 1,
                        "x": px_mm / MIL_TO_MM,
                        "y": py_mm / MIL_TO_MM,
                        "angle": 0,
                        "attrs": {"Designator": "TP1", "Footprint": fp_uuid},
                    },
                ),
                _rec({"type": "PAD_NET", "ticket": 1, "id": ["PAD_NET", "cB", "1", "p1"]}, {"padNet": "NET_B"}),
            ]
            (root / "pcb" / "PCB1.epcb2").write_text("\n".join(pcb_lines), encoding="utf-8")
            (root / "sch" / "S1" / "P1.esch2").write_text(
                _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "SCH_PAGE", "uuid": "s1", "client": "c1"}),
                encoding="utf-8",
            )
            res = audit_board(root)
            self.assertEqual(res["exit_code"], EXIT_UNKNOWN)
            arc_segs = res["inspection"]["pcb_geometry"]["tracks_by_net"]["NET_A"]
            self.assertGreater(len(arc_segs), 16)
            self.assertTrue(all(s["parent_id"] == "arcA" for s in arc_segs))
            self.assertTrue(all(s["chord_error_mm"] <= POUR_ARC_MAX_SAG_MM + 2e-5 for s in arc_segs))

            dfm05 = next(c for c in res["pcb_dfm"]["checks"] if c["rule_id"] == "DFM-05")
            self.assertEqual(dfm05["status"], "FAIL")
            self.assertEqual(dfm05["short_count"], 1)
            self.assertEqual(dfm05["findings"][0]["code"], "CROSS_NET_SHORT")
            self.assertEqual(dfm05["findings"][0]["clearance_mm"], 0.0)
            ev0 = dfm05["findings"][0]["evidence"]
            self.assertEqual({ev0["item_a"]["parent_id"], ev0["item_b"]["parent_id"]}, {"arcA", "TP1.1"})

        # Sub-sagitta overlap (-0.002 mm) must also be caught via exact sub-arc distance check!
        pad_sub = _pad("TP2.1", "NET_B", 40.148 * math.cos(theta), 40.148 * math.sin(theta), shape="circle", width_mm=0.15, height_mm=0.15)
        r_sub = _check_dfm_05_cross_net_clearance([pad_sub], [], {"NET_A": arc_segs}, [1, 2])
        self.assertEqual(r_sub["status"], "FAIL")
        self.assertEqual(r_sub["short_count"], 1)

        # Rounding guard on a valid arc (arc_unverified=False, chord_error_mm=0.00501) must NOT false-positive.
        seg_valid_guard = {**_track("arcOk#0", 1, 0.0, 0.0, 1.0, 0.0, 0.15), "parent_id": "arcOk", "chord_error_mm": 0.00501, "arc_unverified": False}
        dfm_vg = check_pcb_dfm(_base_inspection(tracks_by_net={"NET_OK": [seg_valid_guard]}))
        dfm05_vg = next(c for c in dfm_vg["checks"] if c["rule_id"] == "DFM-05")
        self.assertEqual(dfm05_vg["status"], "PASS")
        self.assertEqual(dfm05_vg["unverified_arc_count"], 0)

        # Oversized / invalid ARC tracks must downgrade PASS -> WARN and populate uncovered_checks.
        r_ua = check_pcb_dfm(
            {
                **_base_inspection(),
                "pcb_geometry": {
                    **_base_inspection()["pcb_geometry"],
                    "unverified_arcs": [{"id": "arcHuge", "parent_id": "arcHuge", "layer_id": 1, "net": "NET_X", "reason": "arc_chord_error_exceeds_limit", "chord_error_mm": 0.45}],
                },
            }
        )
        dfm05_ua = next(c for c in r_ua["checks"] if c["rule_id"] == "DFM-05")
        self.assertEqual(dfm05_ua["status"], "WARN")
        self.assertIn("DFM05_UNVERIFIED_ARCS", {f["code"] for f in dfm05_ua["findings"]})
        self.assertIn("unverified_arc_track_cross_net_clearance", r_ua["uncovered_checks"])

    def test_g03_approx_pads_and_unknown_vias_never_silently_pass(self):
        p_a = _pad("U1.1", "NET_A", 10.0, 10.0, shape="rect", width_mm=1.0, height_mm=1.0, geometry_approx="rotated_rect_bbox_conservative")
        p_b = _pad("U2.1", "NET_B", 10.0, 10.0, shape="rect", width_mm=1.0, height_mm=1.0, geometry_approx="rotated_rect_bbox_conservative")
        dfm = check_pcb_dfm(_base_inspection(pads=[p_a, p_b]))
        dfm05 = next(c for c in dfm["checks"] if c["rule_id"] == "DFM-05")
        self.assertEqual(dfm05["status"], "WARN")
        self.assertEqual(dfm05["skipped_approx_pads"], 2)
        f_codes = {f["code"] for f in dfm05["findings"]}
        self.assertIn("DFM05_APPROX_PADS_UNVERIFIED", f_codes)
        self.assertNotIn("CROSS_NET_CLEARANCE_OK", f_codes)
        ap_f = next(f for f in dfm05["findings"] if f["code"] == "DFM05_APPROX_PADS_UNVERIFIED")
        self.assertEqual(ap_f["evidence"]["nearby_cross_net_pair_count"], 1)
        self.assertIn("approx_pad_cross_net_clearance", dfm["uncovered_checks"])
        self.assertFalse(dfm["geometry_coverage_complete"])

        v_unk = {"id": "v_unk", "net": "VCC", "cx_mm": 5.0, "cy_mm": 5.0, "outer_diameter_mm": 0.5, "layer_span_known": False}
        dfm_v = check_pcb_dfm(_base_inspection(vias=[v_unk]))
        dfm05_v = next(c for c in dfm_v["checks"] if c["rule_id"] == "DFM-05")
        self.assertEqual(dfm05_v["status"], "WARN")
        self.assertIn("DFM05_UNKNOWN_SPAN_VIAS_UNVERIFIED", {f["code"] for f in dfm05_v["findings"]})
        self.assertIn("unknown_span_via_cross_net_clearance", dfm_v["uncovered_checks"])

    def test_g05_min_clearance_scope_disclosed_as_candidate_radius(self):
        # Four 0.6 mm square pads: true min clearance is 0.13 mm ((1,1) vs (1.73,1)), outside 0.127 mm radius.
        pads = [
            _pad("U1.1", "N1", 1.0, 1.0),
            _pad("U2.1", "N2", 1.73, 1.0),
            _pad("U3.1", "N3", 5.0, 5.0),
            _pad("U4.1", "N4", 5.71, 5.71),
        ]
        res = _check_dfm_05_cross_net_clearance(pads, [], {}, [1, 2])
        self.assertEqual(res["status"], "PASS")
        self.assertEqual(res["min_clearance_scope"], "within_candidate_search_radius")
        self.assertEqual(res["min_checked_clearance_mm"], res["min_clearance_mm"])
        self.assertEqual(res["candidate_search_radius_mm"], CROSS_NET_CLEARANCE_WARN_MM)
        self.assertEqual(res["findings"][0]["evidence"]["min_clearance_scope"], "within_candidate_search_radius")

    def test_g07_connected_net_with_unknown_pour_reports_incomplete_coverage(self):
        p1 = _pad("R1.1", "VCC", 10.0, 10.0)
        p2 = _pad("R2.1", "VCC", 20.0, 10.0)
        unk_pour = {"pour_id": "pr_unk", "layer_id": 1, "geometry_status": "unknown", "reason": "unsupported_pour_opcode", "polygons_mm": []}
        bridge = {"VCC": [_track("t1", 1, 10.0, 10.0, 20.0, 10.0, 0.3)]}
        dfm = check_pcb_dfm(_base_inspection(pads=[p1, p2], tracks_by_net=bridge, pours_by_net={"VCC": [unk_pour]}))
        dfm04 = next(c for c in dfm["checks"] if c["rule_id"] == "DFM-04")
        self.assertEqual(dfm04["status"], "PASS")
        self.assertFalse(dfm04["geometry_coverage_complete"])
        self.assertEqual(dfm04["unverified_geometry"]["unknown_pour_count"], 1)
        self.assertEqual(dfm04["unverified_geometry"]["items"][0]["id"], "pr_unk")
        self.assertIn("unknown_pour_geometry_connectivity", dfm["uncovered_checks"])
        self.assertFalse(dfm["geometry_coverage_complete"])
        self.assertIn("DFM04_UNVERIFIED_GEOMETRY_NOTE", {f["code"] for f in dfm04["findings"]})

    def test_g08_gjk_boundary_0_001_mm_classifies_as_short_without_jitter(self):
        obb = _pad("U1.1", "NET_A", 0.0, 0.0, shape="rect", width_mm=2.0, height_mm=1.0, rot_deg=140.435349575)
        ell = _pad("U2.1", "NET_B", 0.489082041, -1.919804273, shape="ellipse", width_mm=2.0, height_mm=1.0, rot_deg=288.872768936)
        r_oe = _check_dfm_05_cross_net_clearance([obb, ell], [], {}, [1, 2])
        self.assertEqual(r_oe["status"], "FAIL")
        self.assertEqual(r_oe["short_count"], 1)
        self.assertEqual(r_oe["clearance_fail_count"], 0)
        self.assertEqual(r_oe["findings"][0]["code"], "CROSS_NET_SHORT")
        self.assertEqual(r_oe["findings"][0]["clearance_mm"], 0.001)

        # Two ellipses separated by exactly 0.001 mm at arbitrary angle.
        ang = 37.0
        rad = math.radians(ang)
        dist_c = 1.0 + 0.001  # along minor axis (b = 0.5 mm each)
        e1 = _pad("E1.1", "NET_A", 0.0, 0.0, shape="ellipse", width_mm=2.0, height_mm=1.0, rot_deg=ang)
        e2 = _pad("E2.1", "NET_B", -dist_c * math.sin(rad), dist_c * math.cos(rad), shape="ellipse", width_mm=2.0, height_mm=1.0, rot_deg=ang)
        r_ee = _check_dfm_05_cross_net_clearance([e1, e2], [], {}, [1, 2])
        self.assertEqual(r_ee["status"], "FAIL")
        self.assertEqual(r_ee["short_count"], 1)
        self.assertEqual(r_ee["clearance_fail_count"], 0)

    def test_i02_warn_aggregation_by_layer_net_pair_and_severity(self):
        # 10 segmented tracks of NET_A running closely alongside NET_B on L2 -> 1 grouped WARN finding.
        segs_a = [{**_track(f"arcA#{k}", 2, float(k), 5.0, float(k) + 1.0, 5.0, 0.2), "parent_id": "arcA"} for k in range(10)]
        segs_b = [{**_track(f"arcB#{k}", 2, float(k), 5.30, float(k) + 1.0, 5.30, 0.2), "parent_id": "arcB"} for k in range(10)]
        # Make segment 5 slightly tighter (0.095 mm vs 0.100 mm).
        segs_b[5]["y1_mm"] = 5.295
        segs_b[5]["y2_mm"] = 5.295
        dfm = check_pcb_dfm(_base_inspection(tracks_by_net={"NET_A": segs_a, "NET_B": segs_b}))
        dfm05 = next(c for c in dfm["checks"] if c["rule_id"] == "DFM-05")
        self.assertEqual(dfm05["status"], "WARN")
        self.assertEqual(dfm05["grouped_warn_count"], 1)
        self.assertEqual(dfm05["clearance_warn_count"], 1)
        self.assertGreater(dfm05["raw_warn_pair_count"], 10)
        self.assertEqual(dfm["summary"]["grouped_warn_count"], 1)
        self.assertEqual(dfm["summary"]["raw_warn_pair_count"], dfm05["raw_warn_pair_count"])
        f = dfm05["findings"][0]
        self.assertEqual(f["code"], "CROSS_NET_CLEARANCE_WARN")
        self.assertAlmostEqual(f["clearance_mm"], 0.095, delta=1e-4)
        self.assertEqual(f["evidence"]["violation_pair_count"], dfm05["raw_warn_pair_count"])
        self.assertEqual(f["evidence"]["unique_primitive_pair_count"], 1)
        self.assertIn("worst_location_mm", f["evidence"])
        self.assertEqual(f["evidence"]["base_primitive_ids"], ["arcA", "arcB"])

    def test_multi_group_warn_count_conservation(self):
        # 3 distinct (layer_id, net_lo, net_hi) WARN groups on one board:
        # 1) L1 NET_A<->NET_B (3 non-adjacent segment pairs, 1 unique primitive pair)
        # 2) L2 NET_A<->NET_B (same net names on a different layer; must not merge with L1)
        # 3) L1 NET_C<->NET_D (2 distinct pad-to-track pairs, 2 unique primitive pairs)
        tracks_by_net = {
            "NET_A": [
                {**_track("a_l1#0", 1, 2.0, 5.0, 3.0, 5.0, 0.2), "parent_id": "a_l1"},
                {**_track("a_l1#1", 1, 4.0, 5.0, 5.0, 5.0, 0.2), "parent_id": "a_l1"},
                {**_track("a_l1#2", 1, 6.0, 5.0, 7.0, 5.0, 0.2), "parent_id": "a_l1"},
                {**_track("a_l2#0", 2, 2.0, 5.0, 3.0, 5.0, 0.2), "parent_id": "a_l2"},
                {**_track("a_l2#1", 2, 4.0, 5.0, 5.0, 5.0, 0.2), "parent_id": "a_l2"},
            ],
            "NET_B": [
                {**_track("b_l1#0", 1, 2.0, 5.300, 3.0, 5.300, 0.2), "parent_id": "b_l1"},
                {**_track("b_l1#1", 1, 4.0, 5.295, 5.0, 5.295, 0.2), "parent_id": "b_l1"},
                {**_track("b_l1#2", 1, 6.0, 5.310, 7.0, 5.310, 0.2), "parent_id": "b_l1"},
                {**_track("b_l2#0", 2, 2.0, 5.305, 3.0, 5.305, 0.2), "parent_id": "b_l2"},
                {**_track("b_l2#1", 2, 4.0, 5.292, 5.0, 5.292, 0.2), "parent_id": "b_l2"},
            ],
            "NET_D": [
                _track("td1", 1, 15.0, 15.400, 17.0, 15.400, 0.2),
                _track("td2", 1, 20.0, 15.410, 22.0, 15.410, 0.2),
            ],
        }
        pads = [
            _pad("U1.1", "NET_C", 15.0, 15.0, layer_id=1, shape="circle", width_mm=0.4, height_mm=0.4),
            _pad("U2.1", "NET_C", 20.0, 15.0, layer_id=1, shape="circle", width_mm=0.4, height_mm=0.4),
        ]
        dfm = check_pcb_dfm(_base_inspection(pads=pads, tracks_by_net=tracks_by_net))
        dfm05 = next(c for c in dfm["checks"] if c["rule_id"] == "DFM-05")
        warn_findings = [f for f in dfm05["findings"] if f["severity"] == "warn"]

        self.assertEqual(dfm05["status"], "WARN")
        self.assertEqual(len(warn_findings), 3)
        self.assertEqual(len(warn_findings), dfm05["grouped_warn_count"])
        self.assertEqual(dfm05["grouped_warn_count"], dfm05["clearance_warn_count"])
        self.assertEqual(dfm05["clearance_warn_count"], dfm["summary"]["grouped_warn_count"])
        self.assertEqual(dfm["summary"]["cross_net_clearance_warn_count"], 3)
        self.assertEqual(
            sum(f["evidence"]["violation_pair_count"] for f in warn_findings),
            dfm05["raw_warn_pair_count"],
        )
        self.assertEqual(dfm05["raw_warn_pair_count"], dfm["summary"]["raw_warn_pair_count"])
        self.assertEqual(dfm05["raw_warn_pair_count"], 7)

        by_key = {(f["layer_id"], f["target"]): f for f in warn_findings}
        self.assertEqual(
            set(by_key.keys()),
            {(1, "NET_A<->NET_B"), (2, "NET_A<->NET_B"), (1, "NET_C<->NET_D")},
        )
        for f in warn_findings:
            self.assertEqual(f["code"], "CROSS_NET_CLEARANCE_WARN")
            ev = f["evidence"]
            self.assertGreaterEqual(ev["violation_pair_count"], ev["unique_primitive_pair_count"])
            self.assertGreaterEqual(ev["unique_primitive_pair_count"], 1)

        f_l1_ab = by_key[(1, "NET_A<->NET_B")]
        self.assertEqual(f_l1_ab["evidence"]["violation_pair_count"], 3)
        self.assertEqual(f_l1_ab["evidence"]["unique_primitive_pair_count"], 1)
        self.assertAlmostEqual(f_l1_ab["clearance_mm"], 0.095, delta=1e-4)

        f_l2_ab = by_key[(2, "NET_A<->NET_B")]
        self.assertEqual(f_l2_ab["evidence"]["violation_pair_count"], 2)
        self.assertEqual(f_l2_ab["evidence"]["unique_primitive_pair_count"], 1)
        self.assertAlmostEqual(f_l2_ab["clearance_mm"], 0.092, delta=1e-4)

        f_l1_cd = by_key[(1, "NET_C<->NET_D")]
        self.assertEqual(f_l1_cd["evidence"]["violation_pair_count"], 2)
        self.assertEqual(f_l1_cd["evidence"]["unique_primitive_pair_count"], 2)
        self.assertAlmostEqual(f_l1_cd["clearance_mm"], 0.100, delta=1e-4)

        self.assertEqual(dfm05["raw_fail_pair_count"], 0)
        self.assertEqual(dfm05["short_count"], 0)
        self.assertEqual(dfm05["clearance_fail_count"], 0)
        self.assertEqual(dfm["summary"]["raw_fail_pair_count"], 0)
        self.assertEqual(dfm["summary"]["cross_net_short_count"], 0)
        self.assertEqual(dfm["summary"]["cross_net_clearance_fail_count"], 0)

    def test_same_net_pair_fail_and_warn_coexistence(self):
        # Same (layer_id=1, NET_A<->NET_B):
        # Case A: t_fail_a vs t_fail_b hits FAIL on 2 segments (0.050, 0.040 mm) and WARN distance on 1 segment (0.100 mm).
        # Case B: independent pair t_warn_a vs t_warn_b hits WARN on 2 segments (0.100, 0.095 mm).
        tracks_by_net = {
            "NET_A": [
                {**_track("t_fail_a#0", 1, 2.0, 5.0, 3.0, 5.0, 0.2), "parent_id": "t_fail_a"},
                {**_track("t_fail_a#1", 1, 4.0, 5.0, 5.0, 5.0, 0.2), "parent_id": "t_fail_a"},
                {**_track("t_fail_a#2", 1, 6.0, 5.0, 7.0, 5.0, 0.2), "parent_id": "t_fail_a"},
                {**_track("t_warn_a#0", 1, 12.0, 5.0, 13.0, 5.0, 0.2), "parent_id": "t_warn_a"},
                {**_track("t_warn_a#1", 1, 14.0, 5.0, 15.0, 5.0, 0.2), "parent_id": "t_warn_a"},
            ],
            "NET_B": [
                {**_track("t_fail_b#0", 1, 2.0, 5.250, 3.0, 5.250, 0.2), "parent_id": "t_fail_b"},
                {**_track("t_fail_b#1", 1, 4.0, 5.240, 5.0, 5.240, 0.2), "parent_id": "t_fail_b"},
                {**_track("t_fail_b#2", 1, 6.0, 5.300, 7.0, 5.300, 0.2), "parent_id": "t_fail_b"},
                {**_track("t_warn_b#0", 1, 12.0, 5.300, 13.0, 5.300, 0.2), "parent_id": "t_warn_b"},
                {**_track("t_warn_b#1", 1, 14.0, 5.295, 15.0, 5.295, 0.2), "parent_id": "t_warn_b"},
            ],
        }
        dfm = check_pcb_dfm(_base_inspection(tracks_by_net=tracks_by_net))
        dfm05 = next(c for c in dfm["checks"] if c["rule_id"] == "DFM-05")
        fail_findings = [f for f in dfm05["findings"] if f["severity"] == "fail"]
        warn_findings = [f for f in dfm05["findings"] if f["severity"] == "warn"]

        self.assertEqual(dfm05["status"], "FAIL")
        self.assertEqual(len(fail_findings), 1)
        self.assertEqual(fail_findings[0]["code"], "CROSS_NET_CLEARANCE_FAIL")
        self.assertEqual(fail_findings[0]["layer_id"], 1)
        self.assertEqual(fail_findings[0]["target"], "NET_A<->NET_B")
        self.assertAlmostEqual(fail_findings[0]["clearance_mm"], 0.040, delta=1e-4)
        self.assertEqual(fail_findings[0]["evidence"]["segment_hit_count"], 2)
        self.assertEqual(
            sum(f["evidence"]["segment_hit_count"] for f in fail_findings),
            dfm05["raw_fail_pair_count"],
        )
        self.assertEqual(dfm05["raw_fail_pair_count"], dfm["summary"]["raw_fail_pair_count"])
        self.assertEqual(dfm05["raw_fail_pair_count"], 2)
        self.assertEqual(dfm05["short_count"], 0)
        self.assertEqual(dfm05["clearance_fail_count"], 1)

        self.assertEqual(len(warn_findings), 1)
        self.assertEqual(len(warn_findings), dfm05["grouped_warn_count"])
        self.assertEqual(dfm05["grouped_warn_count"], dfm05["clearance_warn_count"])
        self.assertEqual(dfm05["grouped_warn_count"], dfm["summary"]["grouped_warn_count"])
        self.assertEqual(warn_findings[0]["code"], "CROSS_NET_CLEARANCE_WARN")
        self.assertEqual(warn_findings[0]["layer_id"], 1)
        self.assertEqual(warn_findings[0]["target"], "NET_A<->NET_B")
        self.assertAlmostEqual(warn_findings[0]["clearance_mm"], 0.095, delta=1e-4)
        self.assertEqual(warn_findings[0]["evidence"]["base_primitive_ids"], ["t_warn_a", "t_warn_b"])
        self.assertEqual(warn_findings[0]["evidence"]["unique_primitive_pair_count"], 1)
        self.assertEqual(
            sum(f["evidence"]["violation_pair_count"] for f in warn_findings),
            dfm05["raw_warn_pair_count"],
        )
        self.assertEqual(dfm05["raw_warn_pair_count"], dfm["summary"]["raw_warn_pair_count"])
        self.assertEqual(dfm05["raw_warn_pair_count"], 2)

    def test_multiple_fail_pairs_never_collapsed(self):
        # Same (layer_id=1, NET_A<->NET_B) with 2 distinct FAIL primitive pairs:
        # Pair 1: crossing tracks -> CROSS_NET_SHORT (1 hit)
        # Pair 2: 2 non-adjacent clearance-fail segments -> CROSS_NET_CLEARANCE_FAIL (2 hits)
        tracks_by_net = {
            "NET_A": [
                _track("t_short_a", 1, 2.0, 5.0, 4.0, 5.0, 0.2),
                {**_track("t_clr_a#0", 1, 10.0, 5.0, 11.0, 5.0, 0.2), "parent_id": "t_clr_a"},
                {**_track("t_clr_a#1", 1, 12.0, 5.0, 13.0, 5.0, 0.2), "parent_id": "t_clr_a"},
            ],
            "NET_B": [
                _track("t_short_b", 1, 3.0, 4.0, 3.0, 6.0, 0.2),
                {**_track("t_clr_b#0", 1, 10.0, 5.250, 11.0, 5.250, 0.2), "parent_id": "t_clr_b"},
                {**_track("t_clr_b#1", 1, 12.0, 5.240, 13.0, 5.240, 0.2), "parent_id": "t_clr_b"},
            ],
        }
        dfm = check_pcb_dfm(_base_inspection(tracks_by_net=tracks_by_net))
        dfm05 = next(c for c in dfm["checks"] if c["rule_id"] == "DFM-05")
        fail_findings = [f for f in dfm05["findings"] if f["severity"] == "fail"]
        warn_findings = [f for f in dfm05["findings"] if f["severity"] == "warn"]

        self.assertEqual(dfm05["status"], "FAIL")
        self.assertEqual(len(fail_findings), 2)
        self.assertEqual({f["code"] for f in fail_findings}, {"CROSS_NET_SHORT", "CROSS_NET_CLEARANCE_FAIL"})
        self.assertTrue(all(f["layer_id"] == 1 and f["target"] == "NET_A<->NET_B" for f in fail_findings))
        self.assertEqual(dfm05["short_count"], 1)
        self.assertEqual(dfm05["clearance_fail_count"], 1)
        self.assertEqual(dfm["summary"]["cross_net_short_count"], 1)
        self.assertEqual(dfm["summary"]["cross_net_clearance_fail_count"], 1)
        self.assertEqual(
            sum(f["evidence"]["segment_hit_count"] for f in fail_findings),
            dfm05["raw_fail_pair_count"],
        )
        self.assertEqual(dfm05["raw_fail_pair_count"], dfm["summary"]["raw_fail_pair_count"])
        self.assertEqual(dfm05["raw_fail_pair_count"], 3)

        by_code = {f["code"]: f for f in fail_findings}
        self.assertEqual(by_code["CROSS_NET_SHORT"]["clearance_mm"], 0.0)
        self.assertEqual(by_code["CROSS_NET_SHORT"]["evidence"]["segment_hit_count"], 1)
        self.assertAlmostEqual(by_code["CROSS_NET_CLEARANCE_FAIL"]["clearance_mm"], 0.040, delta=1e-4)
        self.assertEqual(by_code["CROSS_NET_CLEARANCE_FAIL"]["evidence"]["segment_hit_count"], 2)

        self.assertEqual(warn_findings, [])
        self.assertEqual(dfm05["grouped_warn_count"], 0)
        self.assertEqual(dfm05["raw_warn_pair_count"], 0)
        self.assertEqual(dfm05["clearance_warn_count"], 0)
        self.assertEqual(dfm["summary"]["grouped_warn_count"], 0)
        self.assertEqual(dfm["summary"]["raw_warn_pair_count"], 0)


if __name__ == "__main__":
    unittest.main()

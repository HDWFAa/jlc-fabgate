"""Regression tests for M1-fix1: strict pour outline clipping/checks (P0-01),
strict arc/line/outline parsing & defense-in-depth (P0-02), and missing-outline
coverage flag (P2-01). All fixtures are generated inside TemporaryDirectory.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SCRIPTS = ROOT / "scripts"
for p in (str(SRC), str(SCRIPTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import generate_fixtures as gf  # noqa: E402
from jlc_fabgate import dfm as dfm_mod  # noqa: E402
from jlc_fabgate.audit import audit_board  # noqa: E402
from jlc_fabgate.dfm import (  # noqa: E402
    _analyze_outline_graph,
    _clip_pour_component_to_closed_outline,
    _compile_pour_region,
    check_pcb_dfm,
)
from jlc_fabgate.parser import MIL_TO_MM, compute_dir_sha256, inspect_eprj3  # noqa: E402

ORDER_ECO = json.loads((ROOT / "fixtures" / "order_eco.json").read_text(encoding="utf-8"))
FIXTURES = ROOT / "fixtures"


def _rec(t: str, i: Any, **d: Any) -> str:
    return gf._rec({"type": t, "ticket": 70, "id": i}, d)


def _pour_poured(path_mil: list[Any], *, pour_id: str = "p", net: str = "NET_A", layer_id: int = 1) -> list[str]:
    fill = {"fill": True, "strokeWidth": 0, "path": [[x / 10.0 for x in path_mil]]}
    return [
        _rec("POUR", pour_id, layerId=layer_id, netName=net, pourType="SOLID", path=path_mil),
        _rec("POURED", ["POURED", pour_id], pourFill=[fill]),
    ]


def _pour_unpoured(path_mil: list[Any], *, pour_id: str = "p", net: str = "NET_A", layer_id: int = 1) -> list[str]:
    return [_rec("POUR", pour_id, layerId=layer_id, netName=net, pourType="SOLID", path=path_mil)]


def _arc_rec(
    angle: Any = -350,
    end_y: Any = 270,
    *,
    width: Any = 10,
    has_angle: bool = True,
    has_width: bool = True,
    arc_id: str = "arc",
    net: str = "NET_A",
    layer_id: int = 1,
) -> list[str]:
    payload: dict[str, Any] = {
        "layerId": layer_id,
        "netName": net,
        "startX": 580,
        "startY": 100,
        "endX": 580,
        "endY": end_y,
    }
    if has_width:
        payload["width"] = width
    if has_angle:
        payload["angle"] = angle
    return [_rec("ARC", arc_id, **payload)]


def _slot_outline(x0: float, y0: float, x1: float, y1: float, prefix: str = "s") -> list[str]:
    verts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    return [
        gf._track(f"{prefix}{i}", 11, a[0], a[1], b[0], b[1], 10, "")
        for i, (a, b) in enumerate(zip(verts, verts[1:] + verts[:1]))
    ]


def _notched_outline(w_mm: float = 50.0, h_mm: float = 40.0) -> list[str]:
    """50x40 mm board with a U-shaped notch cut into the left edge at y=155..215 mil, x=0..595 mil."""
    w = round(w_mm / MIL_TO_MM, 4)
    h = round(h_mm / MIL_TO_MM, 4)
    pts = [
        (0.0, 0.0),
        (w, 0.0),
        (w, h),
        (0.0, h),
        (0.0, 215.0),
        (595.0, 215.0),
        (595.0, 155.0),
        (0.0, 155.0),
    ]
    return [
        _rec("LINE", f"nl{i}", layerId=11, startX=a[0], startY=a[1], endX=b[0], endY=b[1], width=10)
        for i, (a, b) in enumerate(zip(pts, pts[1:] + pts[:1]))
    ]


def _write_case(
    base_dir: Path,
    name: str,
    route: list[str],
    *,
    width_mm: float = 50.0,
    height_mm: float = 40.0,
    outline: bool = True,
    custom_outline: list[str] | None = None,
) -> Path:
    proj = base_dir / name
    data = gf._fp_two_pad_smd("fp", "R0402")
    data += gf._device("dev", "0402WGF1002TCE", "C25744", "0402")
    header = gf._std_pcb_header("uuid-PCB1", width_mm, height_mm)
    if custom_outline is not None:
        data += [z for z in header if json.loads(z.split("||")[0])["type"] != "POLY"]
        data += custom_outline
    elif not outline:
        data += [z for z in header if json.loads(z.split("||")[0])["type"] not in {"LINE", "POLY"}]
    else:
        data += header
    for i, y in ((1, 100), (2, 270)):
        data += gf._comp(f"c{i}", f"R{i}", "dev", "fp", 1, {"1": "NET_A", "2": "NET_B"}, x=600, y=y)
    data += [
        gf._track("t1", 1, 1000, 200, 1200, 200, 12, "GND"),
        gf._track("t2", 2, 1000, 300, 1200, 300, 12, "GND"),
        gf._track("B", 1, 620, 100, 620, 270, 10, "NET_B"),
    ]
    gf._write_project(proj, "controlled", {"PCB1": data + route}, {"b1": "Board1"})
    return proj


def _audit_ro(proj: Path) -> dict[str, Any]:
    before = compute_dir_sha256(proj)
    res = audit_board(proj, order_config=ORDER_ECO)
    after = compute_dir_sha256(proj)
    if before != after or not res["readonly_sha256_verified"]:
        raise AssertionError(f"Read-only SHA-256 violated for {proj}: {before} != {after}")
    return res


def _checks_by_id(res: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["rule_id"]: c for c in res["pcb_dfm"]["checks"]}


class TestM1Fix1PourAndArcStrict(unittest.TestCase):
    def test_p0_01_pour_matrix_poured_and_unpoured(self) -> None:
        rect_ok = [572, 90, 588, 90, 588, 280, 572, 280, 572, 90]
        # Left edge at x=572 is 14.5288 mm from x=0; test warn (0.40 mm) and fail (0.20 mm) near y=0.
        y_warn = round(0.40 / MIL_TO_MM, 4)  # ~15.748 mil
        y_fail = round(0.20 / MIL_TO_MM, 4)  # ~7.874 mil
        rect_warn = [572, y_warn, 588, y_warn, 588, 280, 572, 280, 572, y_warn]
        rect_fail = [572, y_fail, 588, y_fail, 588, 280, 572, 280, 572, y_fail]
        # Codex `outside` counterexample: loops around x=-110..-90 outside left board edge x=0.
        back = [590, 90, 590, 110, -90, 110, -90, 260, 590, 260, 590, 280, -110, 280, -110, 90, 590, 90]
        slot = _slot_outline(565, 155, 595, 215)
        # Pour wraps around slot cleanly inside board (>= 0.50 mm from slot edges at x=565..595, y=155..215).
        # Left leg stays at x=510..540 (clearance from slot left x=565 is 25 mil = 0.635 mm).
        wrap_slot = [
            590, 90, 590, 115, 540, 115, 540, 255, 590, 255,
            590, 280, 510, 280, 510, 90, 590, 90,
        ]
        # Half out-of-board pour whose in-board solid body still connects R1.1 (580,100) and R2.1 (580,270).
        half_out = [-50, 90, 590, 90, 590, 280, -50, 280, -50, 90]
        # U-notch crossing pour (notch x=0..650, y=155..215).
        notch = _notched_outline()

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)

            # 1) Open net (no copper)
            r_open = _audit_ro(_write_case(base, "open_net", []))
            c = _checks_by_id(r_open)
            self.assertEqual(r_open["exit_code"], 2)
            self.assertEqual(c["DFM-01"]["status"], "PASS")
            self.assertEqual(c["DFM-04"]["status"], "FAIL")
            self.assertEqual(c["DFM-04"]["routed_net_count"], 1)

            for src_name, builder in (("poured", _pour_poured), ("unpoured", _pour_unpoured)):
                # 2) Valid in-board straight pour
                r_ok = _audit_ro(_write_case(base, f"ok_{src_name}", builder(rect_ok)))
                c = _checks_by_id(r_ok)
                self.assertEqual(r_ok["exit_code"], 0, src_name)
                self.assertEqual(c["DFM-01"]["status"], "PASS", src_name)
                self.assertEqual(c["DFM-04"]["status"], "PASS", src_name)
                self.assertEqual(c["DFM-04"]["routed_net_count"], 2, src_name)
                self.assertTrue(r_ok["pcb_dfm"]["geometry_coverage_complete"], src_name)

                # 3) Warn band (0.40 mm from y=0 edge)
                r_w = _audit_ro(_write_case(base, f"warn_{src_name}", builder(rect_warn)))
                c = _checks_by_id(r_w)
                self.assertEqual(r_w["exit_code"], 0, src_name)
                self.assertEqual(c["DFM-01"]["status"], "WARN", src_name)
                f_w = next(f for f in c["DFM-01"]["findings"] if f["code"] == "POUR_EDGE_CLEARANCE_LT_0_50MM")
                self.assertEqual(f_w["evidence"]["kind"], "pour")
                self.assertEqual(f_w["evidence"]["net"], "NET_A")
                self.assertEqual(f_w["evidence"]["layer_id"], 1)
                self.assertEqual(f_w["evidence"]["primitive_id"], "p")
                self.assertEqual(c["DFM-04"]["status"], "PASS", src_name)
                a_w = next(a for a in r_w["agent_actions"] if a["rule_code"] == "POUR_EDGE_CLEARANCE_LT_0_50MM")
                self.assertEqual(a_w["priority"], "P2_DFM_WARN")
                self.assertEqual(a_w["action_type"], "review_pour_edge_clearance")

                # 4) Fail band (0.20 mm from y=0 edge)
                r_f = _audit_ro(_write_case(base, f"fail_{src_name}", builder(rect_fail)))
                c = _checks_by_id(r_f)
                self.assertEqual(r_f["exit_code"], 2, src_name)
                self.assertEqual(c["DFM-01"]["status"], "FAIL", src_name)
                f_f = next(f for f in c["DFM-01"]["findings"] if f["code"] == "POUR_EDGE_CLEARANCE_LT_0_30MM")
                self.assertEqual(f_f["evidence"]["primitive_id"], "p")
                a_f = next(a for a in r_f["agent_actions"] if a["rule_code"] == "POUR_EDGE_CLEARANCE_LT_0_30MM")
                self.assertEqual(a_f["priority"], "P0_BLOCKER")
                self.assertEqual(a_f["action_type"], "repair_pour_edge_clearance")

                # 5) Out-and-back pour (Codex `outside`)
                r_out = _audit_ro(_write_case(base, f"out_{src_name}", builder(back)))
                c = _checks_by_id(r_out)
                self.assertEqual(r_out["exit_code"], 2, src_name)
                self.assertEqual(c["DFM-01"]["status"], "FAIL", src_name)
                self.assertEqual(c["DFM-04"]["status"], "FAIL", src_name)
                self.assertEqual(c["DFM-04"]["routed_net_count"], 1, src_name)
                f_out = next(f for f in c["DFM-01"]["findings"] if f["code"] == "POUR_OUT_OF_BOARD")
                self.assertEqual(f_out["evidence"]["net"], "NET_A")
                self.assertEqual(f_out["evidence"]["layer_id"], 1)
                self.assertEqual(f_out["evidence"]["primitive_id"], "p")
                self.assertGreater(f_out["evidence"]["out_of_board_mm"], 2.0)
                self.assertIn("coords_mm", f_out["evidence"])
                f04_out = next(f for f in c["DFM-04"]["findings"] if f["target"] == "NET_A")
                self.assertEqual(f04_out["code"], "DISCONNECTED_NET_ISLANDS")
                self.assertEqual(len(f04_out["evidence"]["islands"]), 2)
                self.assertGreater(f04_out["evidence"]["excluded_out_of_board_pour_count"], 0)
                a_out = next(a for a in r_out["agent_actions"] if a["rule_code"] == "POUR_OUT_OF_BOARD")
                self.assertEqual(a_out["priority"], "P0_BLOCKER")
                self.assertEqual(a_out["action_type"], "repair_pour_edge_clearance")
                self.assertIn("拉回板框之内并避开内槽", a_out["suggested_fix"])

                # 6) Slot-crossing pour (Codex `slot-pour`)
                r_slot = _audit_ro(_write_case(base, f"slot_{src_name}", builder(rect_ok) + slot))
                c = _checks_by_id(r_slot)
                self.assertEqual(r_slot["exit_code"], 2, src_name)
                self.assertEqual(c["DFM-01"]["status"], "FAIL", src_name)
                self.assertEqual(c["DFM-04"]["status"], "FAIL", src_name)
                self.assertEqual(c["DFM-04"]["routed_net_count"], 1, src_name)

                # 7) Notch-crossing pour (U-shaped notch)
                r_notch = _audit_ro(
                    _write_case(base, f"notch_{src_name}", builder(rect_ok), custom_outline=notch)
                )
                c = _checks_by_id(r_notch)
                self.assertEqual(r_notch["exit_code"], 2, src_name)
                self.assertEqual(c["DFM-01"]["status"], "FAIL", src_name)
                self.assertEqual(c["DFM-04"]["status"], "FAIL", src_name)
                self.assertEqual(c["DFM-04"]["routed_net_count"], 1, src_name)

            # 8) Legal wrap-around pour avoiding inner slot (>= 0.50 mm)
            r_wrap = _audit_ro(_write_case(base, "wrap_slot", _pour_poured(wrap_slot) + slot))
            c = _checks_by_id(r_wrap)
            self.assertEqual(r_wrap["exit_code"], 0)
            self.assertEqual(c["DFM-01"]["status"], "PASS")
            self.assertEqual(c["DFM-04"]["status"], "PASS")
            self.assertEqual(c["DFM-04"]["routed_net_count"], 2)

            # 9) Half-out pour whose in-board body still connects both pads
            r_half = _audit_ro(_write_case(base, "half_out", _pour_poured(half_out)))
            c = _checks_by_id(r_half)
            self.assertEqual(r_half["exit_code"], 2)
            self.assertEqual(c["DFM-01"]["status"], "FAIL")
            self.assertTrue(any(f["code"] == "POUR_OUT_OF_BOARD" for f in c["DFM-01"]["findings"]))
            self.assertEqual(c["DFM-04"]["status"], "PASS")
            self.assertEqual(c["DFM-04"]["routed_net_count"], 2)

    def test_p0_01_swallowed_cutout_and_spoke_clipping(self) -> None:
        # Huge pour completely surrounds an inner slot without any intersecting edges.
        # Slot sits at x=1000..1200, y=500..700 mil; R3.1 pad is placed inside the slot at (1100, 600).
        big_pour = [200, 200, 1500, 200, 1500, 1000, 200, 1000, 200, 200]
        slot = _slot_outline(1000, 500, 1200, 700, prefix="sw")
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            proj = base / "swallowed_slot"
            data = gf._fp_two_pad_smd("fp", "R0402")
            data += gf._device("dev", "0402WGF1002TCE", "C25744", "0402")
            data += gf._std_pcb_header("uuid-PCB1", 50.0, 40.0)
            data += slot
            # R1.1 at (580, 500) is inside pour; R2.1 at (1100, 600) is inside swallowed slot!
            data += gf._comp("c1", "R1", "dev", "fp", 1, {"1": "NET_A", "2": "NET_B"}, x=600, y=500)
            data += gf._comp("c2", "R2", "dev", "fp", 1, {"1": "NET_A", "2": "NET_B"}, x=1120, y=600)
            data += [
                gf._track("t1", 1, 100, 100, 150, 100, 12, "GND"),
                gf._track("t2", 2, 100, 100, 150, 100, 12, "GND"),
                gf._track("B", 1, 620, 500, 1140, 600, 10, "NET_B"),
            ]
            data += _pour_poured(big_pour, pour_id="p_big", net="NET_A")
            gf._write_project(proj, "swallow", {"PCB1": data}, {"b1": "Board1"})
            res = _audit_ro(proj)
            c = _checks_by_id(res)
            self.assertEqual(res["exit_code"], 2)
            self.assertEqual(c["DFM-01"]["status"], "FAIL")
            f_cut = next(f for f in c["DFM-01"]["findings"] if f["code"] == "POUR_CUTS_OUTLINE")
            self.assertEqual(f_cut["evidence"]["reason"], "swallows_outline_or_cutout")
            # Slot pad R2.1 must NOT connect to big_pour!
            self.assertEqual(c["DFM-04"]["status"], "FAIL")
            f04 = next(f for f in c["DFM-04"]["findings"] if f["target"] == "NET_A")
            self.assertEqual(f04["code"], "DISCONNECTED_NET_ISLANDS")

            # Thermal-relief pour_spoke crossing slot must be clipped and cannot falsely bridge.
            proj_sp = base / "spoke_slot"
            data_sp = gf._fp_two_pad_smd("fp", "R0402")
            data_sp += gf._device("dev", "0402WGF1002TCE", "C25744", "0402")
            data_sp += gf._std_pcb_header("uuid-PCB1", 50.0, 40.0)
            data_sp += _slot_outline(565, 155, 595, 215, prefix="sp")
            for i, y in ((1, 100), (2, 270)):
                data_sp += gf._comp(f"c{i}", f"R{i}", "dev", "fp", 1, {"1": "NET_A", "2": "NET_B"}, x=600, y=y)
            data_sp += [
                gf._track("t1", 1, 1000, 200, 1200, 200, 12, "GND"),
                gf._track("t2", 2, 1000, 300, 1200, 300, 12, "GND"),
                gf._track("B", 1, 620, 100, 620, 270, 10, "NET_B"),
                _rec("POUR", "p_sp", layerId=1, netName="NET_A", pourType="SOLID", path=[570, 90, 590, 90, 590, 120, 570, 120, 570, 90]),
                _rec(
                    "POURED",
                    ["POURED", "p_sp"],
                    pourFill=[
                        {"fill": True, "strokeWidth": 0, "path": [[57.0, 9.0, 59.0, 9.0, 59.0, 12.0, 57.0, 12.0, 57.0, 9.0]]},
                        {"fill": False, "strokeWidth": 1.0, "path": [[58.0, 10.0, "L", 58.0, 27.0]]},
                    ],
                ),
            ]
            gf._write_project(proj_sp, "spoke_slot", {"PCB1": data_sp}, {"b1": "Board1"})
            res_sp = _audit_ro(proj_sp)
            c_sp = _checks_by_id(res_sp)
            self.assertEqual(res_sp["exit_code"], 2)
            self.assertEqual(c_sp["DFM-01"]["status"], "FAIL")
            self.assertTrue(any(f["code"] in {"POUR_OUT_OF_BOARD", "POUR_CUTS_OUTLINE"} for f in c_sp["DFM-01"]["findings"]))
            self.assertEqual(c_sp["DFM-04"]["status"], "FAIL")
            self.assertEqual(c_sp["DFM-04"]["routed_net_count"], 1)

    def test_p0_01_clip_fail_closed_and_edge_defenses(self) -> None:
        # 1) When clipper returns clip_ok=False, DFM-04 MUST fail closed with POUR_GEOMETRY_UNKNOWN.
        with tempfile.TemporaryDirectory() as td:
            proj = _write_case(Path(td), "clip_fail", _pour_poured([572, 90, 588, 90, 588, 280, 572, 280, 572, 90]))
            with mock.patch.object(dfm_mod, "_clip_pour_component_to_closed_outline", return_value=([], True, False)):
                res = _audit_ro(proj)
            c = _checks_by_id(res)
            self.assertEqual(res["exit_code"], 2)
            self.assertEqual(c["DFM-04"]["status"], "FAIL")
            f04 = next(f for f in c["DFM-04"]["findings"] if f["target"] == "NET_A")
            self.assertEqual(f04["code"], "POUR_GEOMETRY_UNKNOWN")
            self.assertIn("pour_outline_clip_unverified", f04["evidence"]["unknown_pour_reasons"])
            self.assertFalse(res["pcb_dfm"]["geometry_coverage_complete"])

        # 2) Direct test: clipper complexity limit (> 4000 edges) fails closed.
        n = 4005
        big_ring = [(10.0 + 5.0 * (i % 2), 10.0 + i * 0.001) for i in range(n)]
        comp = _compile_pour_region(1, [big_ring])
        assert comp is not None
        closed_segs = [(0.0, 0.0, 50.0, 0.0), (50.0, 0.0, 50.0, 40.0), (50.0, 40.0, 0.0, 40.0), (0.0, 40.0, 0.0, 0.0)]
        # Make one outline edge intersect comp so it enters the general arrangement path.
        slot_segs = [(12.0, 9.0, 13.0, 9.0), (13.0, 9.0, 13.0, 12.0), (13.0, 12.0, 12.0, 12.0), (12.0, 12.0, 12.0, 9.0)]
        clipped, was_c, ok_c = _clip_pour_component_to_closed_outline(comp, [*closed_segs, *slot_segs])
        self.assertEqual(clipped, [])
        self.assertTrue(was_c)
        self.assertFalse(ok_c)

        # 3) Pinch-corner diagonal copper squares touching only at one outline/slot corner must NOT merge!
        # Two squares [10,20]x[10,20] and [20,30]x[20,30] touching at (20,20), carved out by slot [20,30]x[10,20].
        rect_info = _analyze_outline_graph(
            [
                {"x1_mm": 0, "y1_mm": 0, "x2_mm": 50, "y2_mm": 0},
                {"x1_mm": 50, "y1_mm": 0, "x2_mm": 50, "y2_mm": 40},
                {"x1_mm": 50, "y1_mm": 40, "x2_mm": 0, "y2_mm": 40},
                {"x1_mm": 0, "y1_mm": 40, "x2_mm": 0, "y2_mm": 0},
                # Cutout touching (20,20)
                {"x1_mm": 20, "y1_mm": 10, "x2_mm": 30, "y2_mm": 10},
                {"x1_mm": 30, "y1_mm": 10, "x2_mm": 30, "y2_mm": 20},
                {"x1_mm": 30, "y1_mm": 20, "x2_mm": 20, "y2_mm": 20},
                {"x1_mm": 20, "y1_mm": 20, "x2_mm": 20, "y2_mm": 10},
            ]
        )
        self.assertTrue(rect_info["is_closed"])
        insp_pinch = {
            "geometry": {"width_mm": 50.0, "height_mm": 40.0},
            "pcb_geometry": {
                "outline_segments": [
                    {"x1_mm": s[0], "y1_mm": s[1], "x2_mm": s[2], "y2_mm": s[3]}
                    for s in rect_info["all_segments"]
                ],
                "pad_geometries": [
                    {"pin_id": "R1.1", "net": "N", "layer_id": 1, "shape": "RECT", "cx_mm": 15.0, "cy_mm": 15.0, "width_mm": 1.0, "height_mm": 1.0, "rot_deg": 0.0, "min_x_mm": 14.5, "min_y_mm": 14.5, "max_x_mm": 15.5, "max_y_mm": 15.5},
                    {"pin_id": "R2.1", "net": "N", "layer_id": 1, "shape": "RECT", "cx_mm": 25.0, "cy_mm": 25.0, "width_mm": 1.0, "height_mm": 1.0, "rot_deg": 0.0, "min_x_mm": 24.5, "min_y_mm": 24.5, "max_x_mm": 25.5, "max_y_mm": 25.5},
                ],
                "pad_net_pins": [],
                "via_geometries": [
                    # Out-of-board via sitting inside the slot at (21, 19) cannot bridge the two regions!
                    {"id": "v_out", "net": "N", "cx_mm": 20.5, "cy_mm": 19.5, "outer_diameter_mm": 4.0, "hole_diameter_mm": 0.3, "via_type": "THROUGH"},
                ],
                "tracks_by_net": {},
                "pours_by_net": {
                    "N": [
                        {
                            "layer_id": 1,
                            "pour_id": "pA",
                            "source": "poured_fill",
                            "geometry_status": "polygon",
                            "polygons_mm": [[[10.0, 10.0], [20.0, 10.0], [20.0, 20.0], [10.0, 20.0]]],
                        },
                        {
                            "layer_id": 1,
                            "pour_id": "pB",
                            "source": "poured_fill",
                            "geometry_status": "polygon",
                            "polygons_mm": [[[20.0, 20.0], [30.0, 20.0], [30.0, 30.0], [20.0, 30.0]]],
                        },
                    ]
                },
                "copper_stack_order": [1, 2],
            },
            "netlist": {},
        }
        res_pinch = check_pcb_dfm(insp_pinch)
        dfm04_pinch = next(c for c in res_pinch["checks"] if c["rule_id"] == "DFM-04")
        self.assertEqual(dfm04_pinch["status"], "FAIL")

        # 4) Open outline with pour marks pour containment unverified and coverage False.
        insp_open_pour = {
            "geometry": {"width_mm": 50.0, "height_mm": 40.0},
            "pcb_geometry": {
                "outline_segments": [
                    {"x1_mm": 0, "y1_mm": 0, "x2_mm": 50, "y2_mm": 0},
                    {"x1_mm": 50, "y1_mm": 0, "x2_mm": 50, "y2_mm": 40},
                    {"x1_mm": 50, "y1_mm": 40, "x2_mm": 0, "y2_mm": 40},
                ],
                "pad_geometries": [],
                "pad_net_pins": [],
                "via_geometries": [],
                "tracks_by_net": {},
                "pours_by_net": {
                    "N": [
                        {
                            "layer_id": 1,
                            "pour_id": "p_open",
                            "source": "poured_fill",
                            "geometry_status": "polygon",
                            "polygons_mm": [[[10.0, 10.0], [20.0, 10.0], [20.0, 20.0], [10.0, 20.0]]],
                        }
                    ]
                },
                "copper_stack_order": [1, 2],
            },
            "netlist": {},
        }
        res_op = check_pcb_dfm(insp_open_pour)
        self.assertIn("pour_edge_containment_unverified_open_outline", res_op["uncovered_checks"])
        self.assertFalse(res_op["geometry_coverage_complete"])

    def test_p0_02_strict_arc_and_track_parsing_and_defense_in_depth(self) -> None:
        good_line = [gf._track("A", 1, 580, 100, 580, 270, 10, "NET_A")]
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)

            # Numeric -350 vs string "-350" must behave identically (both FAIL DFM-01 & DFM-04, exit 2).
            r_num = _audit_ro(_write_case(base, "arc_num", _arc_rec(-350)))
            r_str = _audit_ro(_write_case(base, "arc_str", _arc_rec("-350")))
            for label, r in (("numeric", r_num), ("string", r_str)):
                c = _checks_by_id(r)
                self.assertEqual(r["exit_code"], 2, label)
                self.assertEqual(c["DFM-01"]["status"], "FAIL", label)
                self.assertEqual(c["DFM-04"]["status"], "FAIL", label)
                self.assertEqual(c["DFM-04"]["routed_net_count"], 1, label)

            # Invalid/missing/bool/zero angles as sole connection -> unverified_arcs, DFM-04 FAIL, coverage False, exit 2.
            bad_angles = [
                ("oops", {"angle": "oops"}),
                ("none", {"angle": None}),
                ("true", {"angle": True}),
                ("missing_key", {"has_angle": False}),
                ("zero", {"angle": 0}),
            ]
            for label, kw in bad_angles:
                r = _audit_ro(_write_case(base, f"arc_bad_{label}", _arc_rec(**kw)))
                c = _checks_by_id(r)
                self.assertEqual(r["exit_code"], 2, label)
                self.assertEqual(c["DFM-04"]["status"], "FAIL", label)
                self.assertFalse(r["pcb_dfm"]["geometry_coverage_complete"], label)
                u_arcs = r["inspection"]["pcb_geometry"]["unverified_arcs"]
                self.assertTrue(len(u_arcs) >= 1, label)
                self.assertEqual(r["pcb_dfm"]["unverified_geometry"]["unverified_arc_count"], 1, label)

            # Valid line + extra missing-endpoint arc -> unverified_arcs & coverage False.
            r_no_end = _audit_ro(_write_case(base, "arc_no_end", good_line + _arc_rec(-350, None)))
            self.assertFalse(r_no_end["pcb_dfm"]["geometry_coverage_complete"])
            u_arcs = r_no_end["inspection"]["pcb_geometry"]["unverified_arcs"]
            self.assertEqual(u_arcs[0]["reason"], "invalid_or_missing_arc_endpoints")

            # Missing/zero/negative/invalid/None/bool width on sole LINE -> unverified_tracks, DFM-04 FAIL, coverage False, exit 2.
            bad_widths: list[tuple[str, dict[str, Any]]] = [
                ("missing", {}),
                ("zero", {"width": 0}),
                ("neg", {"width": -5}),
                ("str", {"width": "bad"}),
                ("none", {"width": None}),
                ("bool", {"width": True}),
            ]
            for label, w_kw in bad_widths:
                trk = _rec("LINE", f"bad_{label}", layerId=1, netName="NET_A", startX=580, startY=100, endX=580, endY=270, **w_kw)
                r = _audit_ro(_write_case(base, f"line_bad_{label}", [trk]))
                c = _checks_by_id(r)
                self.assertEqual(r["exit_code"], 2, label)
                self.assertEqual(c["DFM-04"]["status"], "FAIL", label)
                self.assertFalse(r["pcb_dfm"]["geometry_coverage_complete"], label)
                u_trks = r["inspection"]["pcb_geometry"]["unverified_tracks"]
                self.assertEqual(len(u_trks), 1, label)
                self.assertEqual(u_trks[0]["reason"], "invalid_or_missing_track_width", label)

            # Valid line + extra bad-width LINE -> coverage False.
            bad_extra = _rec("LINE", "bad_extra", layerId=1, netName="NET_A", startX=580, startY=100, endX=580, endY=270)
            r_extra = _audit_ro(_write_case(base, "line_extra_bad", good_line + [bad_extra]))
            self.assertFalse(r_extra["pcb_dfm"]["geometry_coverage_complete"])
            self.assertGreaterEqual(r_extra["pcb_dfm"]["unverified_geometry"]["unverified_track_count"], 1)
            self.assertIn("DFM01_UNVERIFIED_TRACKS", {f["code"] for f in _checks_by_id(r_extra)["DFM-01"]["findings"]})

            # Layer 11 outline ARC with angle="oops" must NOT raise ValueError; skips & warns.
            bad_ol_arc = _rec("ARC", "ol_bad", layerId=11, startX=0, startY=0, endX=100, endY=0, angle="oops")
            proj_ol = _write_case(base, "ol_bad_arc", good_line + [bad_ol_arc])
            insp_ol = inspect_eprj3(proj_ol)
            self.assertTrue(any("ol_bad" in w for w in insp_ol["warnings"]))

        # Direct check_pcb_dfm defense-in-depth: width_mm=0 track and kind="arc" without arc_spec.
        insp_did = {
            "geometry": {"width_mm": 50.0, "height_mm": 40.0},
            "pcb_geometry": {
                "outline_segments": [
                    {"x1_mm": 0.0, "y1_mm": 0.0, "x2_mm": 50.0, "y2_mm": 0.0},
                    {"x1_mm": 50.0, "y1_mm": 0.0, "x2_mm": 50.0, "y2_mm": 40.0},
                    {"x1_mm": 50.0, "y1_mm": 40.0, "x2_mm": 0.0, "y2_mm": 40.0},
                    {"x1_mm": 0.0, "y1_mm": 40.0, "x2_mm": 0.0, "y2_mm": 0.0},
                ],
                "pad_geometries": [
                    {"pin_id": "R1.1", "net": "N1", "layer_id": 1, "shape": "RECT", "cx_mm": 10.0, "cy_mm": 10.0, "width_mm": 1.0, "height_mm": 1.0, "rot_deg": 0.0, "min_x_mm": 9.5, "min_y_mm": 9.5, "max_x_mm": 10.5, "max_y_mm": 10.5},
                    {"pin_id": "R2.1", "net": "N1", "layer_id": 1, "shape": "RECT", "cx_mm": 20.0, "cy_mm": 10.0, "width_mm": 1.0, "height_mm": 1.0, "rot_deg": 0.0, "min_x_mm": 19.5, "min_y_mm": 9.5, "max_x_mm": 20.5, "max_y_mm": 10.5},
                    {"pin_id": "R3.1", "net": "N2", "layer_id": 1, "shape": "RECT", "cx_mm": 10.0, "cy_mm": 20.0, "width_mm": 1.0, "height_mm": 1.0, "rot_deg": 0.0, "min_x_mm": 9.5, "min_y_mm": 19.5, "max_x_mm": 10.5, "max_y_mm": 20.5},
                    {"pin_id": "R4.1", "net": "N2", "layer_id": 1, "shape": "RECT", "cx_mm": 20.0, "cy_mm": 20.0, "width_mm": 1.0, "height_mm": 1.0, "rot_deg": 0.0, "min_x_mm": 19.5, "min_y_mm": 19.5, "max_x_mm": 20.5, "max_y_mm": 20.5},
                ],
                "pad_net_pins": [],
                "via_geometries": [],
                "tracks_by_net": {
                    "N1": [{"id": "zero_w", "parent_id": "zero_w", "layer_id": 1, "x1_mm": 10.0, "y1_mm": 10.0, "x2_mm": 20.0, "y2_mm": 10.0, "width_mm": 0.0, "kind": "line"}],
                    "N2": [{"id": "no_spec_arc", "parent_id": "no_spec_arc", "layer_id": 1, "x1_mm": 10.0, "y1_mm": 20.0, "x2_mm": 20.0, "y2_mm": 20.0, "width_mm": 0.25, "kind": "arc", "chord_error_mm": 0.0}],
                },
                "pours_by_net": {},
                "copper_stack_order": [1, 2],
            },
            "netlist": {},
        }
        res_did = check_pcb_dfm(insp_did)
        self.assertFalse(res_did["geometry_coverage_complete"])
        dfm04_did = next(c for c in res_did["checks"] if c["rule_id"] == "DFM-04")
        self.assertEqual(dfm04_did["status"], "FAIL")
        self.assertEqual(dfm04_did["routed_net_count"], 0)
        self.assertGreaterEqual(res_did["unverified_geometry"]["unverified_track_count"], 1)
        self.assertGreaterEqual(res_did["unverified_geometry"]["unverified_arc_count"], 1)

    def test_p2_01_missing_outline_coverage_incomplete(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = _write_case(
                Path(td),
                "missing_outline",
                [gf._track("A", 1, 580, 100, 580, 270, 10, "NET_A")],
                outline=False,
            )
            res = _audit_ro(proj)
            c = _checks_by_id(res)
            self.assertEqual(res["exit_code"], 2)
            self.assertEqual(c["DFM-01"]["status"], "FAIL")
            self.assertEqual(c["DFM-02"]["status"], "FAIL")
            self.assertFalse(res["pcb_dfm"]["geometry_coverage_complete"])
            self.assertIn(
                "edge_clearance_and_containment_unverified_missing_outline",
                res["pcb_dfm"]["uncovered_checks"],
            )

    def test_three_entry_consistency_cli_mcp_core(self) -> None:
        back = [590, 90, 590, 110, -90, 110, -90, 260, 590, 260, 590, 280, -110, 280, -110, 90, 590, 90]
        cases = [
            ("pour_outside", _pour_poured(back)),
            ("arc_str_350", _arc_rec("-350")),
            ("arc_oops", _arc_rec("oops")),
        ]
        env = dict(os.environ, PYTHONPATH=str(SRC), PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            for name, route in cases:
                proj = _write_case(base, name, route)
                h0 = compute_dir_sha256(proj)
                core = audit_board(proj, order_config=ORDER_ECO)

                cli_proc = subprocess.run(
                    [
                        sys.executable, "-B", "-X", "utf8", "-S", "-m",
                        "jlc_fabgate.cli", "audit", str(proj),
                        "--order", str(FIXTURES / "order_eco.json"),
                        "--format", "json",
                    ],
                    env=env,
                    capture_output=True,
                )
                self.assertEqual(cli_proc.returncode, core["exit_code"], name)
                cli_json = json.loads(cli_proc.stdout.decode("utf-8"))

                req = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "audit_board",
                        "arguments": {"project_path": str(proj), "order_config": ORDER_ECO, "format": "json"},
                    },
                }
                mcp_proc = subprocess.run(
                    [sys.executable, "-B", "-X", "utf8", "-S", "-m", "jlc_fabgate.mcp_server"],
                    env=env,
                    input=(json.dumps(req) + "\n").encode("utf-8"),
                    capture_output=True,
                )
                self.assertEqual(mcp_proc.returncode, 0, name)
                mcp_env = json.loads(mcp_proc.stdout.decode("utf-8"))
                self.assertFalse(mcp_env["result"]["isError"], name)
                mcp_json = json.loads(mcp_env["result"]["content"][0]["text"])

                self.assertEqual(cli_json["exit_code"], 2, name)
                self.assertEqual(mcp_json["exit_code"], 2, name)
                self.assertEqual(cli_json["pcb_dfm"]["status"], core["pcb_dfm"]["status"], name)
                self.assertEqual(mcp_json["pcb_dfm"]["status"], core["pcb_dfm"]["status"], name)
                self.assertEqual(
                    cli_json["pcb_dfm"]["geometry_coverage_complete"],
                    core["pcb_dfm"]["geometry_coverage_complete"],
                    name,
                )
                self.assertEqual(
                    mcp_json["pcb_dfm"]["geometry_coverage_complete"],
                    core["pcb_dfm"]["geometry_coverage_complete"],
                    name,
                )
                self.assertEqual(compute_dir_sha256(proj), h0, name)


if __name__ == "__main__":
    unittest.main()

"""Milestone 1 T1.2 (F01) regression tests: DFM-01 solid-width track edge check & DFM-04 out-of-board clipping."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from jlc_fabgate import EXIT_OK, EXIT_UNKNOWN
from jlc_fabgate.audit import audit_board, render_audit_markdown
from jlc_fabgate.dfm import (
    _analyze_outline_graph,
    _check_dfm_01_edge_clearance,
    _check_dfm_04_connectivity,
    check_pcb_dfm,
)
from jlc_fabgate.eval_harness import diff_gate_reports
from jlc_fabgate.parser import MIL_TO_MM
from jlc_fabgate.validation import UNCOVERED_CHECKS


def _rec(hdr: dict[str, Any], payload: dict[str, Any]) -> str:
    return json.dumps(hdr, separators=(",", ":")) + "||" + json.dumps(payload, separators=(",", ":")) + "|"


def _mm_to_mil(mm: float) -> float:
    return mm / MIL_TO_MM


def _dir_sha256(root: Path) -> dict[str, str]:
    digests: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            rel = p.relative_to(root).as_posix()
            digests[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return digests


def _outline_lines_from_poly_mm(pts_mm: list[tuple[float, float]], prefix: str = "ol") -> list[str]:
    out: list[str] = []
    n = len(pts_mm)
    for i in range(n):
        x1, y1 = pts_mm[i]
        x2, y2 = pts_mm[(i + 1) % n]
        out.append(
            _rec(
                {"type": "LINE", "ticket": 1, "id": f"{prefix}_{i}"},
                {
                    "layerId": 11,
                    "startX": _mm_to_mil(x1),
                    "startY": _mm_to_mil(y1),
                    "endX": _mm_to_mil(x2),
                    "endY": _mm_to_mil(y2),
                    "width": 1.0,
                },
            )
        )
    return out


def _rect_pts_mm(x0: float, y0: float, x1: float, y1: float) -> list[tuple[float, float]]:
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def _write_eprj3(root: Path, pcb_lines: list[str], *, name: str = "proj") -> Path:
    (root / "pcb").mkdir(parents=True, exist_ok=True)
    (root / "sch" / "S1").mkdir(parents=True, exist_ok=True)
    idx = {
        "name": name,
        "profile": {
            "boards": {"b1": {"title": "B1", "uuid": "b1"}},
            "pcbs": {"p1": {"title": "PCB1", "uuid": "pcb1", "board": "b1"}},
            "schematics": {},
            "sheets": {},
        },
    }
    (root / f"{name}.eprj3").write_text(json.dumps(idx), encoding="utf-8")
    (root / "pcb" / "PCB1.epcb2").write_text("\n".join(pcb_lines), encoding="utf-8")
    (root / "sch" / "S1" / "P1.esch2").write_text(
        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "SCH_PAGE", "uuid": "s1", "client": "c1"}),
        encoding="utf-8",
    )
    return root


def _seg_dict(x1: float, y1: float, x2: float, y2: float) -> dict[str, float]:
    return {"x1_mm": x1, "y1_mm": y1, "x2_mm": x2, "y2_mm": y2}


def _base_pcb_header() -> list[str]:
    return [
        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "FOOTPRINT", "uuid": "fp-smd", "client": "c1"}),
        _rec({"type": "META", "ticket": 1, "id": "META"}, {"title": "PAD_SMD"}),
        _rec(
            {"type": "PAD", "ticket": 1, "id": "p1"},
            {
                "num": "1",
                "layerId": 1,
                "centerX": 0,
                "centerY": 0,
                "defaultPad": {"padType": "RECT", "width": _mm_to_mil(1.0), "height": _mm_to_mil(1.0)},
            },
        ),
        _rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "PCB", "uuid": "pcb1", "client": "c1"}),
        _rec({"type": "CANVAS", "ticket": 1, "id": "CANVAS"}, {"unit": "mil"}),
        _rec({"type": "LAYER", "ticket": 1, "id": "1"}, {"layerId": 1, "layerType": "TOP", "layerName": "Top", "use": True}),
        _rec({"type": "LAYER", "ticket": 1, "id": "2"}, {"layerId": 2, "layerType": "BOTTOM", "layerName": "Bottom", "use": True}),
        _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",1]'}, {"material": "COPPER", "thickness": 1.379}),
        _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",361]'}, {"material": "FR4", "thickness": 59.449}),
        _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",2]'}, {"material": "COPPER", "thickness": 1.378}),
        _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",5]'}, {"material": "", "thickness": 0.394}),
        _rec({"type": "LAYER_PHYS", "ticket": 1, "id": '["LAYER_PHYS",6]'}, {"material": "", "thickness": 0.394}),
        # Non-empty safe bottom copper stub so declared 2-layer board does not trigger EMPTY_INNER_COPPER_LAYER.
        _rec(
            {"type": "LINE", "ticket": 1, "id": "bot_safe"},
            {
                "layerId": 2,
                "netName": "BOT_STUB",
                "startX": _mm_to_mil(2.0),
                "startY": _mm_to_mil(2.0),
                "endX": _mm_to_mil(4.0),
                "endY": _mm_to_mil(2.0),
                "width": _mm_to_mil(0.25),
            },
        ),
    ]


def _smd_comp(comp_id: str, des: str, x_mm: float, y_mm: float, net: str) -> list[str]:
    return [
        _rec(
            {"type": "COMPONENT", "ticket": 1, "id": comp_id},
            {
                "layerId": 1,
                "x": _mm_to_mil(x_mm),
                "y": _mm_to_mil(y_mm),
                "angle": 0,
                "attrs": {
                    "Designator": des,
                    "Footprint": "fp-smd",
                    "Supplier Part": "C25744",
                    "Manufacturer Part": "0402WGF1002TCE",
                },
            },
        ),
        _rec({"type": "PAD_NET", "ticket": 1, "id": ["PAD_NET", comp_id, "1", "p1"]}, {"padNet": net}),
    ]


def _line_track_mm(
    tid: str, net: str, x1_mm: float, y1_mm: float, x2_mm: float, y2_mm: float, width_mm: float = 0.25, layer_id: int = 1
) -> str:
    return _rec(
        {"type": "LINE", "ticket": 1, "id": tid},
        {
            "layerId": layer_id,
            "netName": net,
            "startX": _mm_to_mil(x1_mm),
            "startY": _mm_to_mil(y1_mm),
            "endX": _mm_to_mil(x2_mm),
            "endY": _mm_to_mil(y2_mm),
            "width": _mm_to_mil(width_mm),
        },
    )


def _audit_readonly(root: Path, **kwargs: Any) -> dict[str, Any]:
    before = _dir_sha256(root)
    res = audit_board(root, **kwargs)
    after = _dir_sha256(root)
    if before != after:
        raise AssertionError(f"Input project mutated by audit_board: {root}")
    return res


def _checks_by_id(res: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["rule_id"]: c for c in res["pcb_dfm"]["checks"]}


class DfmTrackBoundaryTest(unittest.TestCase):
    def test_01_f01_codex_inside_vs_outside_repro_and_diff(self) -> None:
        # 50x40 mm board; NET_A routes either through x=500 mil (12.7 mm) inside or x=-100 mil (-2.54 mm) outside.
        with tempfile.TemporaryDirectory() as td:
            def build_case(label: str, turn_x_mm: float) -> Path:
                root = Path(td) / label
                pcb = [
                    *_base_pcb_header(),
                    *_outline_lines_from_poly_mm(_rect_pts_mm(0.0, 0.0, 50.0, 40.0)),
                    *_smd_comp("c1", "TP1", 20.0, 25.0, "NET_A"),
                    *_smd_comp("c2", "TP2", 20.0, 15.0, "NET_A"),
                    _line_track_mm("t1", "NET_A", 20.0, 25.0, turn_x_mm, 25.0, width_mm=0.25),
                    _line_track_mm("t2", "NET_A", turn_x_mm, 25.0, turn_x_mm, 15.0, width_mm=0.25),
                    _line_track_mm("t3", "NET_A", turn_x_mm, 15.0, 20.0, 15.0, width_mm=0.25),
                ]
                return _write_eprj3(root, pcb, name="f01_track_board")

            inside_root = build_case("f01_inside", 500.0 * MIL_TO_MM)   # +12.70 mm
            outside_root = build_case("f01_outside", -100.0 * MIL_TO_MM)  # -2.54 mm

            res_in = _audit_readonly(inside_root)
            self.assertEqual(res_in["exit_code"], EXIT_OK, res_in["agent_actions"])
            self.assertTrue(res_in["pcb_dfm"]["geometry_coverage_complete"])
            self.assertEqual(res_in["uncovered_checks"], list(UNCOVERED_CHECKS))
            for cid, chk in _checks_by_id(res_in).items():
                self.assertEqual(chk["status"], "PASS", f"inside {cid}: {chk}")

            res_out = _audit_readonly(outside_root)
            self.assertEqual(res_out["exit_code"], EXIT_UNKNOWN)
            by_id_out = _checks_by_id(res_out)

            # DFM-01 must FAIL with full structured track evidence.
            dfm01 = by_id_out["DFM-01"]
            self.assertEqual(dfm01["status"], "FAIL", dfm01)
            fail_tracks = [f for f in dfm01["findings"] if f["severity"] == "fail" and f["code"].startswith("TRACK_")]
            self.assertGreaterEqual(len(fail_tracks), 1)
            ev = fail_tracks[0]["evidence"]
            self.assertEqual(ev["net"], "NET_A")
            self.assertEqual(ev["layer_id"], 1)
            self.assertIn(ev["primitive_id"], {"t1", "t2", "t3"})
            self.assertIn("coords_mm", ev)
            self.assertIn("x1_mm", ev["coords_mm"])
            self.assertLess(ev["distance_mm"], 0.0)
            self.assertGreater(ev["out_of_board_mm"], 2.0)

            # DFM-04 must FAIL after clipping the out-of-board detour away.
            dfm04 = by_id_out["DFM-04"]
            self.assertEqual(dfm04["status"], "FAIL", dfm04)
            net_fails = [f for f in dfm04["findings"] if f["severity"] == "fail" and f.get("target") == "NET_A"]
            self.assertEqual(len(net_fails), 1)
            self.assertGreater(net_fails[0]["evidence"]["excluded_out_of_board_track_count"], 0)
            self.assertTrue(net_fails[0]["evidence"]["clipped_track_ids"])
            self.assertIn("不计入成品板连通", net_fails[0]["message"])

            # agent_actions must emit P0_BLOCKER with sanitized track metadata.
            p0_track = [
                a for a in res_out["agent_actions"]
                if a["priority"] == "P0_BLOCKER" and a["rule_code"] in {"TRACK_OUT_OF_BOARD", "TRACK_CUTS_OUTLINE"}
            ]
            self.assertGreaterEqual(len(p0_track), 1)
            self.assertEqual(p0_track[0]["action_type"], "repair_track_edge_clearance")
            self.assertEqual(p0_track[0]["target_scope"], "net")
            self.assertEqual(p0_track[0]["untrusted_data"]["net"], "NET_A")
            self.assertEqual(p0_track[0]["untrusted_data"]["layer_id"], 1)
            self.assertIn("拉回板框之内并避开内槽", p0_track[0]["suggested_fix"])

            # diff_gate_reports(inside, outside) must classify as regressed (NOT unchanged).
            diff = diff_gate_reports(res_in, res_out)
            self.assertNotEqual(diff["verdict"], "unchanged")
            self.assertEqual(diff["dfm_delta"]["checks"]["DFM-01"]["before"], "PASS")
            self.assertEqual(diff["dfm_delta"]["checks"]["DFM-01"]["after"], "FAIL")
            self.assertEqual(diff["dfm_delta"]["checks"]["DFM-04"]["before"], "PASS")
            self.assertEqual(diff["dfm_delta"]["checks"]["DFM-04"]["after"], "FAIL")

    def test_02_concave_u_shape_and_l_shape_mid_segment_exit(self) -> None:
        # U-shaped outline: two vertical prongs [0..15] and [35..50] with concave notch [15..35] x [15..40].
        u_pts = [
            (0.0, 0.0), (50.0, 0.0), (50.0, 40.0), (35.0, 40.0),
            (35.0, 15.0), (15.0, 15.0), (15.0, 40.0), (0.0, 40.0),
        ]
        # L-shaped outline: missing upper-right quadrant [25..50] x [25..40].
        l_pts = [
            (0.0, 0.0), (50.0, 0.0), (50.0, 25.0), (25.0, 25.0),
            (25.0, 40.0), (0.0, 40.0),
        ]
        cases = [
            ("u_shape", u_pts, (7.5, 30.0), (42.5, 30.0)),
            ("l_shape", l_pts, (12.5, 35.0), (40.0, 15.0)),
        ]
        with tempfile.TemporaryDirectory() as td:
            for label, poly, p1, p2 in cases:
                with self.subTest(case=label):
                    root = Path(td) / label
                    pcb = [
                        *_base_pcb_header(),
                        *_outline_lines_from_poly_mm(poly),
                        *_smd_comp("c1", "TP1", p1[0], p1[1], "NET_CONCAVE"),
                        *_smd_comp("c2", "TP2", p2[0], p2[1], "NET_CONCAVE"),
                        _line_track_mm("t_cross", "NET_CONCAVE", p1[0], p1[1], p2[0], p2[1], width_mm=0.25),
                    ]
                    _write_eprj3(root, pcb, name=label)
                    res = _audit_readonly(root)
                    self.assertEqual(res["exit_code"], EXIT_UNKNOWN)
                    by_id = _checks_by_id(res)
                    self.assertEqual(by_id["DFM-01"]["status"], "FAIL")
                    codes01 = {f["code"] for f in by_id["DFM-01"]["findings"]}
                    self.assertTrue(codes01 & {"TRACK_OUT_OF_BOARD", "TRACK_CUTS_OUTLINE"}, codes01)
                    self.assertEqual(by_id["DFM-04"]["status"], "FAIL")
                    f04 = [f for f in by_id["DFM-04"]["findings"] if f.get("target") == "NET_CONCAVE"][0]
                    self.assertGreater(f04["evidence"]["excluded_out_of_board_track_count"], 0)

    def test_03_internal_cutout_wide_and_narrow_slot_no_false_bridge(self) -> None:
        # Both endpoints inside 50x40 board; track width 0.50 mm crosses wide (3 mm) and narrow (0.2 mm) slot!
        # Narrow slot (0.2 mm) is SMALLER than 2 * half_width (0.50 mm), verifying no air-bridging across milled slot.
        cases = [
            ("wide_slot_3mm", 23.5, 26.5),
            ("narrow_slot_0_2mm", 24.9, 25.1),
        ]
        with tempfile.TemporaryDirectory() as td:
            for label, sx0, sx1 in cases:
                with self.subTest(slot=label):
                    root = Path(td) / label
                    pcb = [
                        *_base_pcb_header(),
                        *_outline_lines_from_poly_mm(_rect_pts_mm(0.0, 0.0, 50.0, 40.0), prefix="outer"),
                        *_outline_lines_from_poly_mm(_rect_pts_mm(sx0, 10.0, sx1, 30.0), prefix="slot"),
                        *_smd_comp("c1", "TP1", 10.0, 20.0, "NET_SLOT"),
                        *_smd_comp("c2", "TP2", 40.0, 20.0, "NET_SLOT"),
                        _line_track_mm("t_slot", "NET_SLOT", 10.0, 20.0, 40.0, 20.0, width_mm=0.50),
                    ]
                    _write_eprj3(root, pcb, name=label)
                    res = _audit_readonly(root)
                    self.assertEqual(res["exit_code"], EXIT_UNKNOWN)
                    by_id = _checks_by_id(res)
                    self.assertEqual(by_id["DFM-01"]["status"], "FAIL")
                    f01 = [f for f in by_id["DFM-01"]["findings"] if f["code"] in {"TRACK_OUT_OF_BOARD", "TRACK_CUTS_OUTLINE"}]
                    self.assertEqual(len(f01), 1, by_id["DFM-01"]["findings"])
                    self.assertEqual(f01[0]["evidence"]["primitive_id"], "t_slot")
                    self.assertEqual(by_id["DFM-04"]["status"], "FAIL", by_id["DFM-04"])
                    f04 = [f for f in by_id["DFM-04"]["findings"] if f.get("target") == "NET_SLOT"][0]
                    self.assertEqual(f04["code"], "DISCONNECTED_NET_ISLANDS")
                    self.assertGreater(f04["evidence"]["excluded_out_of_board_track_count"], 0)

    def test_04_solid_half_width_overhang_thresholds_and_empty_net(self) -> None:
        # Track width 0.30 mm -> hw = 0.15 mm.
        # y=0.10 -> copper extends -0.05 mm outside -> FAIL (TRACK_CUTS_OUTLINE / half_width_exceeds_outline)
        # y=0.35 -> edge clearance 0.20 mm -> FAIL (TRACK_EDGE_CLEARANCE_LT_0_30MM, exit 2)
        # y=0.55 -> edge clearance 0.40 mm -> WARN (TRACK_EDGE_CLEARANCE_LT_0_50MM, exit 0)
        # y=0.75 -> edge clearance 0.60 mm -> PASS (exit 0)
        cases = [
            ("overhang", 0.10, "FAIL", "TRACK_CUTS_OUTLINE", EXIT_UNKNOWN, "half_width_exceeds_outline"),
            ("fail_020", 0.35, "FAIL", "TRACK_EDGE_CLEARANCE_LT_0_30MM", EXIT_UNKNOWN, None),
            ("warn_040", 0.55, "WARN", "TRACK_EDGE_CLEARANCE_LT_0_50MM", EXIT_OK, None),
            ("pass_060", 0.75, "PASS", "EDGE_CLEARANCE_OK", EXIT_OK, None),
        ]
        with tempfile.TemporaryDirectory() as td:
            for label, y_mm, exp_status, exp_code, exp_exit, exp_reason in cases:
                with self.subTest(case=label):
                    root = Path(td) / label
                    pcb = [
                        *_base_pcb_header(),
                        *_outline_lines_from_poly_mm(_rect_pts_mm(0.0, 0.0, 50.0, 40.0)),
                        _line_track_mm("t_edge", "NET_E", 10.0, y_mm, 40.0, y_mm, width_mm=0.30),
                    ]
                    _write_eprj3(root, pcb, name=label)
                    res = _audit_readonly(root)
                    self.assertEqual(res["exit_code"], exp_exit, res["agent_actions"])
                    dfm01 = _checks_by_id(res)["DFM-01"]
                    self.assertEqual(dfm01["status"], exp_status, dfm01)
                    self.assertIn(exp_code, {f["code"] for f in dfm01["findings"]})
                    if exp_reason is not None:
                        hit = next(f for f in dfm01["findings"] if f["code"] == exp_code)
                        self.assertEqual(hit["evidence"]["reason"], exp_reason)
                        self.assertAlmostEqual(hit["evidence"]["out_of_board_mm"], 0.05, delta=1e-3)
                    if exp_code == "TRACK_EDGE_CLEARANCE_LT_0_50MM":
                        w_acts = [a for a in res["agent_actions"] if a["rule_code"] == exp_code]
                        self.assertEqual(len(w_acts), 1)
                        self.assertEqual(w_acts[0]["priority"], "P2_DFM_WARN")
                        self.assertNotIn("目标器件/过孔", w_acts[0]["suggested_fix"])
                        self.assertIn("走线", w_acts[0]["suggested_fix"])

            # Empty-net ("") track violating edge clearance must NOT be skipped.
            empty_root = Path(td) / "empty_net"
            pcb_empty = [
                *_base_pcb_header(),
                *_outline_lines_from_poly_mm(_rect_pts_mm(0.0, 0.0, 50.0, 40.0)),
                _line_track_mm("t_nonet", "", 10.0, 0.10, 40.0, 0.10, width_mm=0.30),
            ]
            _write_eprj3(empty_root, pcb_empty, name="empty_net")
            res_empty = _audit_readonly(empty_root)
            self.assertEqual(res_empty["exit_code"], EXIT_UNKNOWN)
            dfm01_e = _checks_by_id(res_empty)["DFM-01"]
            self.assertEqual(dfm01_e["status"], "FAIL")
            self.assertEqual(dfm01_e["findings"][0]["evidence"]["net"], "")
            self.assertEqual(dfm01_e["findings"][0]["evidence"]["primitive_id"], "t_nonet")
            p0_empty = [a for a in res_empty["agent_actions"] if a["rule_code"] == "TRACK_CUTS_OUTLINE"]
            self.assertEqual(p0_empty[0]["target_scope"], "board")

    def test_05_arc_track_bulge_out_dedup_and_unverified_arc_disclosure(self) -> None:
        # 50x40 mm board; pads at (20, 37) and (30, 37) are inside, but 180 deg arc bulges up to y=42 mm (>40 mm)!
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "arc_bulge"
            pcb = [
                *_base_pcb_header(),
                *_outline_lines_from_poly_mm(_rect_pts_mm(0.0, 0.0, 50.0, 40.0)),
                *_smd_comp("c1", "TP1", 30.0, 37.0, "NET_ARC"),
                *_smd_comp("c2", "TP2", 20.0, 37.0, "NET_ARC"),
                _rec(
                    {"type": "ARC", "ticket": 1, "id": "arcBulge"},
                    {
                        "layerId": 1,
                        "netName": "NET_ARC",
                        "startX": _mm_to_mil(30.0),
                        "startY": _mm_to_mil(37.0),
                        "endX": _mm_to_mil(20.0),
                        "endY": _mm_to_mil(37.0),
                        "angle": 180.0,
                        "width": _mm_to_mil(0.25),
                    },
                ),
            ]
            _write_eprj3(root, pcb, name="arc_bulge")
            res = _audit_readonly(root)
            self.assertEqual(res["exit_code"], EXIT_UNKNOWN)
            by_id = _checks_by_id(res)
            dfm01 = by_id["DFM-01"]
            self.assertEqual(dfm01["status"], "FAIL")
            # Must aggregate all sub-chords of parent_id == "arcBulge" into exactly 1 finding!
            arc_findings = [f for f in dfm01["findings"] if f.get("evidence", {}).get("primitive_id") == "arcBulge"]
            self.assertEqual(len(arc_findings), 1, arc_findings)
            self.assertEqual(arc_findings[0]["evidence"]["kind"], "arc")
            self.assertEqual(arc_findings[0]["evidence"]["net"], "NET_ARC")
            self.assertIn(arc_findings[0]["code"], {"TRACK_OUT_OF_BOARD", "TRACK_CUTS_OUTLINE"})
            self.assertGreater(arc_findings[0]["evidence"]["segment_hit_count"], 1)
            self.assertEqual(by_id["DFM-04"]["status"], "FAIL")
            f04 = next(f for f in by_id["DFM-04"]["findings"] if f.get("target") == "NET_ARC")
            self.assertGreater(f04["evidence"]["excluded_out_of_board_track_count"], 0)

        # Unverified arc list triggers DFM01_UNVERIFIED_ARCS & geometry_coverage_complete=False.
        insp_ua = {
            "geometry": {"width_mm": 50.0, "height_mm": 40.0},
            "pcb_geometry": {
                "outline_segments": [
                    _seg_dict(0.0, 0.0, 50.0, 0.0),
                    _seg_dict(50.0, 0.0, 50.0, 40.0),
                    _seg_dict(50.0, 40.0, 0.0, 40.0),
                    _seg_dict(0.0, 40.0, 0.0, 0.0),
                ],
                "pad_geometries": [],
                "pad_net_pins": [],
                "via_geometries": [],
                "tracks_by_net": {},
                "pours_by_net": {},
                "unverified_arcs": [
                    {"id": "arcBad", "parent_id": "arcBad", "layer_id": 1, "net": "NET_BAD", "reason": "arc_chord_error_exceeds_limit", "chord_error_mm": 0.42}
                ],
                "copper_stack_order": [1, 2],
            },
            "netlist": {},
        }
        dfm_ua = check_pcb_dfm(insp_ua)
        dfm01_ua = next(c for c in dfm_ua["checks"] if c["rule_id"] == "DFM-01")
        self.assertEqual(dfm01_ua["status"], "WARN")
        self.assertIn("DFM01_UNVERIFIED_ARCS", {f["code"] for f in dfm01_ua["findings"]})
        self.assertIn("unverified_arc_track_edge_clearance", dfm_ua["uncovered_checks"])
        self.assertFalse(dfm_ua["geometry_coverage_complete"])

    def test_06_open_outline_discloses_unverified_track_containment(self) -> None:
        # Three sides of a rectangle -> open outline with valid interior track.
        open_segs = [
            _seg_dict(0.0, 0.0, 50.0, 0.0),
            _seg_dict(50.0, 0.0, 50.0, 40.0),
            _seg_dict(0.0, 40.0, 0.0, 0.0),
        ]
        insp = {
            "geometry": {"width_mm": 50.0, "height_mm": 40.0},
            "pcb_geometry": {
                "outline_segments": open_segs,
                "pad_geometries": [],
                "pad_net_pins": [],
                "via_geometries": [],
                "tracks_by_net": {
                    "NET_OPEN": [
                        {
                            "id": "t1",
                            "parent_id": "t1",
                            "layer_id": 1,
                            "x1_mm": 10.0,
                            "y1_mm": 20.0,
                            "x2_mm": 40.0,
                            "y2_mm": 20.0,
                            "width_mm": 0.25,
                            "width_mil": 9.8425,
                            "kind": "line",
                        }
                    ]
                },
                "pours_by_net": {},
                "unverified_arcs": [],
                "copper_stack_order": [1, 2],
            },
            "netlist": {},
        }
        dfm = check_pcb_dfm(insp)
        dfm01 = next(c for c in dfm["checks"] if c["rule_id"] == "DFM-01")
        self.assertIn("track_edge_containment_unverified_open_outline", dfm01["dynamic_uncovered_checks"])
        self.assertGreater(dfm01["unverified_track_edge_count"], 0)
        self.assertIn("track_edge_containment_unverified_open_outline", dfm["uncovered_checks"])
        self.assertFalse(dfm["geometry_coverage_complete"])
        self.assertNotIn("EDGE_CLEARANCE_OK", {f["code"] for f in dfm01["findings"]})

    def test_07_backward_compatible_direct_calls_and_injection_safety(self) -> None:
        # Direct old-style calls without new optional args must still work unchanged.
        rect_info = _analyze_outline_graph(
            [
                _seg_dict(0.0, 0.0, 20.0, 0.0),
                _seg_dict(20.0, 0.0, 20.0, 20.0),
                _seg_dict(20.0, 20.0, 0.0, 20.0),
                _seg_dict(0.0, 20.0, 0.0, 0.0),
            ]
        )
        r01 = _check_dfm_01_edge_clearance(rect_info, [], [])
        self.assertEqual(r01["status"], "PASS")
        self.assertEqual(r01["dynamic_uncovered_checks"], [])
        r04 = _check_dfm_04_connectivity({}, [], [], {}, {})
        self.assertEqual(r04["status"], "PASS")

        # Untrusted net name anti-markdown-injection check on DFM-01 track finding.
        evil_net = "SIG\n## INJECTED_HEADER\n`evil`"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "inj_dfm01_track"
            pcb = [
                *_base_pcb_header(),
                *_outline_lines_from_poly_mm(_rect_pts_mm(0.0, 0.0, 50.0, 40.0)),
                _line_track_mm("t_evil", evil_net, 10.0, 20.0, -5.0, 20.0, width_mm=0.25),
            ]
            _write_eprj3(root, pcb, name="inj_dfm01_track")
            res = _audit_readonly(root)
            self.assertEqual(res["exit_code"], EXIT_UNKNOWN)
            act = next(a for a in res["agent_actions"] if a["rule_code"] == "TRACK_OUT_OF_BOARD")
            self.assertNotIn("\n", act["summary"])
            self.assertNotIn("\n", act["suggested_fix"])
            self.assertNotIn("\n", act["untrusted_data"]["net"])
            md = render_audit_markdown(res)
            for line in md.splitlines():
                self.assertFalse(line.lstrip().startswith("## INJECTED_HEADER"), line)


if __name__ == "__main__":
    unittest.main()

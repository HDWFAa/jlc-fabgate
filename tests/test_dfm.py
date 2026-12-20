"""Unit & integration tests for Stage 6 (CSV importer & catalog_meta) and Stage 7 (PCB physical DFM engine)."""

from __future__ import annotations

import json
import math
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures"
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from import_catalog_csv import merge_csv_into_parts, write_sqlite_snapshot
from jlc_fabgate.audit import audit_board
from jlc_fabgate.dfm import check_pcb_dfm
from jlc_fabgate.mcp_server import handle_jsonrpc_message
from jlc_fabgate.parser import compute_dir_sha256, inspect_eprj3


def _rect_outline_mm(w: float = 50.0, h: float = 40.0) -> list[dict]:
    return [
        {"x1_mm": 0.0, "y1_mm": 0.0, "x2_mm": w, "y2_mm": 0.0, "kind": "line"},
        {"x1_mm": w, "y1_mm": 0.0, "x2_mm": w, "y2_mm": h, "kind": "line"},
        {"x1_mm": w, "y1_mm": h, "x2_mm": 0.0, "y2_mm": h, "kind": "line"},
        {"x1_mm": 0.0, "y1_mm": h, "x2_mm": 0.0, "y2_mm": 0.0, "kind": "line"},
    ]


def _pad(pin_id: str, cx: float, cy: float, w: float = 1.0, h: float = 1.0, net: str = "", layer_id: int = 1, shape: str = "rect", radius: float | None = None) -> dict:
    des, _, pnum = pin_id.partition(".")
    return {
        "designator": des,
        "pad_num": pnum or "1",
        "pin_id": pin_id,
        "net": net,
        "layer_id": layer_id,
        "is_tht": layer_id == 12,
        "shape": shape,
        "cx_mm": cx,
        "cy_mm": cy,
        "width_mm": w,
        "height_mm": h,
        "rot_deg": 0.0,
        "radius_mm": radius,
        "min_x_mm": cx - w / 2.0,
        "min_y_mm": cy - h / 2.0,
        "max_x_mm": cx + w / 2.0,
        "max_y_mm": cy + h / 2.0,
    }


def _insp(outline=None, pads=None, vias=None, tracks=None, pours=None, netlist=None) -> dict:
    return {
        "pcb_geometry": {
            "outline_segments": _rect_outline_mm() if outline is None else outline,
            "pad_geometries": pads or [],
            "via_geometries": vias or [],
            "tracks_by_net": tracks or {},
            "pours_by_net": pours or {},
        },
        "netlist": netlist or {},
    }


class DfmEngineTest(unittest.TestCase):
    def test_dfm01_edge_clearance_boundaries_and_via(self):
        # Pad edge at 0.29 mm -> FAIL; 0.30 mm -> WARN; 0.49 mm -> WARN; 0.50 mm -> PASS; outside -> FAIL
        cases = [
            (0.29, "FAIL", "EDGE_CLEARANCE_LT_0_30MM"),
            (0.30, "WARN", "EDGE_CLEARANCE_LT_0_50MM"),
            (0.49, "WARN", "EDGE_CLEARANCE_LT_0_50MM"),
            (0.50, "PASS", "EDGE_CLEARANCE_OK"),
        ]
        for edge_d, exp_status, exp_code in cases:
            pad = _pad("R1.1", cx=10.0, cy=edge_d + 0.5, w=1.0, h=1.0)
            res = check_pcb_dfm(_insp(pads=[pad]))
            c1 = res["checks"][0]
            self.assertEqual(c1["status"], exp_status, f"edge_d={edge_d}")
            self.assertIn(exp_code, {f["code"] for f in c1["findings"]})

        # Out-of-board pad -> FAIL (OUT_OF_BOARD)
        out_pad = _pad("R2.1", cx=55.0, cy=10.0, w=1.0, h=1.0)
        res_out = check_pcb_dfm(_insp(pads=[out_pad]))
        self.assertEqual(res_out["checks"][0]["status"], "FAIL")
        self.assertIn("OUT_OF_BOARD", {f["code"] for f in res_out["checks"][0]["findings"]})

        # Via copper ring at 0.20 mm from left edge (center=0.50, outer_d=0.60 -> r=0.30 -> edge=0.20)
        via = {"id": "v1", "net": "GND", "cx_mm": 0.50, "cy_mm": 10.0, "hole_diameter_mm": 0.30, "outer_diameter_mm": 0.60}
        res_via = check_pcb_dfm(_insp(vias=[via]))
        self.assertEqual(res_via["checks"][0]["status"], "FAIL")
        self.assertAlmostEqual(res_via["checks"][0]["min_clearance_mm"], 0.20, delta=0.005)

    def test_dfm02_outline_integrity_cases(self):
        # Missing outline -> FAIL
        r_miss = check_pcb_dfm(_insp(outline=[]))
        self.assertEqual(r_miss["checks"][1]["status"], "FAIL")
        self.assertIn("OUTLINE_MISSING", {f["code"] for f in r_miss["checks"][1]["findings"]})

        # Open gap (2 mm) -> FAIL
        open_segs = _rect_outline_mm()
        open_segs[1]["y1_mm"] = 2.0
        r_open = check_pcb_dfm(_insp(outline=open_segs))
        self.assertEqual(r_open["checks"][1]["status"], "FAIL")
        self.assertIn("OUTLINE_OPEN_GAP", {f["code"] for f in r_open["checks"][1]["findings"]})

        # Tiny 0.03 mm misalignment (within 0.05 mm snap tolerance) -> PASS
        snap_segs = _rect_outline_mm()
        snap_segs[1]["y1_mm"] = 0.03
        r_snap = check_pcb_dfm(_insp(outline=snap_segs))
        self.assertEqual(r_snap["checks"][1]["status"], "PASS")

        # Two independent closed loops (outer board + internal cutout slot) -> WARN
        slot = [
            {"x1_mm": 10.0, "y1_mm": 10.0, "x2_mm": 15.0, "y2_mm": 10.0, "kind": "line"},
            {"x1_mm": 15.0, "y1_mm": 10.0, "x2_mm": 15.0, "y2_mm": 15.0, "kind": "line"},
            {"x1_mm": 15.0, "y1_mm": 15.0, "x2_mm": 10.0, "y2_mm": 15.0, "kind": "line"},
            {"x1_mm": 10.0, "y1_mm": 15.0, "x2_mm": 10.0, "y2_mm": 10.0, "kind": "line"},
        ]
        r_multi = check_pcb_dfm(_insp(outline=_rect_outline_mm() + slot))
        self.assertEqual(r_multi["checks"][1]["status"], "WARN")
        self.assertIn("OUTLINE_MULTIPLE_LOOPS", {f["code"] for f in r_multi["checks"][1]["findings"]})

    def test_dfm03_ipc2221_outer_and_inner_ampacity(self):
        # 6 mil outer 1oz (1.37 mil): k=0.048
        exp_i20_outer = 0.048 * (20.0 ** 0.44) * ((6.0 * 1.37) ** 0.725)
        tracks = {
            "+5V": [{"layer_id": 1, "layer_type": "TOP", "x1_mm": 5.0, "y1_mm": 5.0, "x2_mm": 20.0, "y2_mm": 5.0, "width_mil": 6.0, "width_mm": 0.1524}],
            "GND": [{"layer_id": 15, "layer_type": "SIGNAL", "x1_mm": 5.0, "y1_mm": 10.0, "x2_mm": 20.0, "y2_mm": 10.0, "width_mil": 12.0, "width_mm": 0.3048}],
        }
        # No declared current -> +5V WARN (< 10 mil)
        r_warn = check_pcb_dfm(_insp(tracks=tracks))
        c3 = r_warn["checks"][2]
        self.assertEqual(c3["status"], "WARN")
        p5 = next(x for x in c3["power_nets"] if x["net"] == "+5V")
        self.assertAlmostEqual(p5["max_current_dt20_a"], exp_i20_outer, delta=0.005)
        # Inner 0.5 oz (0.685 mil), 12 mil, k=0.024
        exp_i20_inner = 0.024 * (20.0 ** 0.44) * ((12.0 * 0.685) ** 0.725)
        pgnd = next(x for x in c3["power_nets"] if x["net"] == "GND")
        self.assertAlmostEqual(pgnd["max_current_dt20_a"], exp_i20_inner, delta=0.005)

        # Declared 2.0 A on +5V -> FAIL
        r_fail = check_pcb_dfm(_insp(tracks=tracks), order_config={"rail_currents_a": {"+5V": 2.0}})
        self.assertEqual(r_fail["checks"][2]["status"], "FAIL")
        self.assertIn("POWER_TRACE_OVERCURRENT", {f["code"] for f in r_fail["checks"][2]["findings"]})

    def test_dfm04_connectivity_via_bridge_floating_and_islands(self):
        p1 = _pad("U1.1", 5.0, 5.0, net="SIG_OK", layer_id=1)
        p2 = _pad("R1.1", 15.0, 5.0, net="SIG_OK", layer_id=2)
        v1 = {"id": "v1", "net": "SIG_OK", "cx_mm": 10.0, "cy_mm": 5.0, "hole_diameter_mm": 0.3, "outer_diameter_mm": 0.6}
        p_nc = _pad("U1.2", 5.0, 10.0, net="NC_PIN2", layer_id=1)
        p_flt = _pad("U1.3", 5.0, 15.0, net="FLOAT_X", layer_id=1)
        p_un1 = _pad("U1.4", 20.0, 20.0, net="UNROUTED", layer_id=1)
        p_un2 = _pad("R2.1", 25.0, 20.0, net="UNROUTED", layer_id=1)
        p_b1 = _pad("U1.5", 30.0, 10.0, net="BROKEN", layer_id=1)
        p_b2 = _pad("R3.1", 35.0, 10.0, net="BROKEN", layer_id=1)
        p_b3 = _pad("R4.1", 42.0, 10.0, net="BROKEN", layer_id=1)
        tracks = {
            "SIG_OK": [
                {"layer_id": 1, "x1_mm": 5.0, "y1_mm": 5.0, "x2_mm": 10.0, "y2_mm": 5.0, "width_mil": 8.0, "width_mm": 0.2032},
                {"layer_id": 2, "x1_mm": 10.0, "y1_mm": 5.0, "x2_mm": 15.0, "y2_mm": 5.0, "width_mil": 8.0, "width_mm": 0.2032},
            ],
            "BROKEN": [
                {"layer_id": 1, "x1_mm": 30.0, "y1_mm": 10.0, "x2_mm": 35.0, "y2_mm": 10.0, "width_mil": 8.0, "width_mm": 0.2032},
            ],
        }
        res = check_pcb_dfm(_insp(pads=[p1, p2, p_nc, p_flt, p_un1, p_un2, p_b1, p_b2, p_b3], vias=[v1], tracks=tracks))
        c4 = res["checks"][3]
        self.assertEqual(c4["status"], "FAIL")
        codes = {(f["code"], f["target"]) for f in c4["findings"]}
        self.assertIn(("SINGLE_PAD_FLOATING_NET", "FLOAT_X"), codes)
        self.assertNotIn(("SINGLE_PAD_FLOATING_NET", "NC_PIN2"), codes)
        self.assertIn(("UNROUTED_NET", "UNROUTED"), codes)
        self.assertIn(("DISCONNECTED_NET_ISLANDS", "BROKEN"), codes)
        self.assertNotIn(("DISCONNECTED_NET_ISLANDS", "SIG_OK"), codes)
        self.assertEqual(c4["routed_net_count"], 1)

    def test_fixture6_cli_and_mcp_parity_and_agent_actions(self):
        proj = FIXTURES / "fixture6_dfm_geometry_traps"
        order_path = FIXTURES / "order_dfm_trap.json"
        order = json.loads(order_path.read_text(encoding="utf-8"))
        h0 = compute_dir_sha256(proj)

        cli_dfm = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "jlc_fabgate.cli", "dfm", str(proj), "--order", str(order_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env={**subprocess.os.environ, "PYTHONPATH": str(ROOT / "src")},
        )
        self.assertEqual(cli_dfm.returncode, 2, cli_dfm.stderr + cli_dfm.stdout)
        cli_dfm_data = json.loads(cli_dfm.stdout)

        mcp_resp = handle_jsonrpc_message(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "check_pcb_dfm", "arguments": {"project_path": str(proj), "order_config": order}},
            }
        )
        self.assertFalse(mcp_resp["result"]["isError"])
        mcp_dfm_data = json.loads(mcp_resp["result"]["content"][0]["text"])
        self.assertEqual(cli_dfm_data, mcp_dfm_data)

        # All 4 DFM checks catch their respective geometry traps on fixture6
        by_id = {c["rule_id"]: c for c in cli_dfm_data["checks"]}
        self.assertEqual(by_id["DFM-01"]["status"], "FAIL")
        self.assertEqual(by_id["DFM-02"]["status"], "FAIL")
        self.assertEqual(by_id["DFM-03"]["status"], "FAIL")
        self.assertEqual(by_id["DFM-04"]["status"], "FAIL")

        # Full audit returns exit_code=2 and structured P0_BLOCKER agent_actions
        audit_res = audit_board(proj, order_config=order)
        self.assertEqual(audit_res["exit_code"], 2)
        self.assertEqual(h0, compute_dir_sha256(proj))
        actions = audit_res["agent_actions"]
        self.assertGreaterEqual(len(actions), 4)
        required_keys = {
            "action_id", "priority", "pillar", "target_scope",
            "targets", "summary", "suggested_fix", "safety_constraint",
        }
        for act in actions:
            self.assertTrue(required_keys.issubset(act.keys()))
        p0_pillars = {a["pillar"] for a in actions if a["priority"] == "P0_BLOCKER"}
        self.assertIn("pcb_dfm", p0_pillars)
        self.assertEqual(actions[0]["priority"], "P0_BLOCKER")

    def test_dfm04_pour_connectivity_four_cases_and_e2e_repro(self):
        # Pads R1.1 (10,10) and R2.1 (20,10) on Top (layer 1), disconnected without copper bridge.
        p1 = _pad("R1.1", 10.0, 10.0, w=1.0, h=1.0, net="3V3", layer_id=1)
        p2 = _pad("R2.1", 20.0, 10.0, w=1.0, h=1.0, net="3V3", layer_id=1)

        # 1) Remote same-layer pour island -> MUST still FAIL (DISCONNECTED_NET_ISLANDS)
        remote_pour = {
            "layer_id": 1,
            "geometry_status": "polygon",
            "polygons_mm": [[[35.0, 25.0], [40.0, 25.0], [40.0, 30.0], [35.0, 30.0]]],
        }
        r_remote = check_pcb_dfm(_insp(pads=[p1, p2], pours={"3V3": [remote_pour]}))
        c4_remote = r_remote["checks"][3]
        self.assertEqual(c4_remote["status"], "FAIL")
        self.assertIn("DISCONNECTED_NET_ISLANDS", {f["code"] for f in c4_remote["findings"]})

        # 2) Other-layer pour covering both X/Y positions without vias -> MUST still FAIL
        bot_pour = {
            "layer_id": 2,
            "geometry_status": "polygon",
            "polygons_mm": [[[5.0, 5.0], [25.0, 5.0], [25.0, 15.0], [5.0, 15.0]]],
        }
        r_other = check_pcb_dfm(_insp(pads=[p1, p2], pours={"3V3": [bot_pour]}))
        c4_other = r_other["checks"][3]
        self.assertEqual(c4_other["status"], "FAIL")
        self.assertIn("DISCONNECTED_NET_ISLANDS", {f["code"] for f in c4_other["findings"]})

        # 3) Real same-layer solid pour bridging both pads -> PASS
        top_bridge = {
            "layer_id": 1,
            "geometry_status": "polygon",
            "polygons_mm": [[[5.0, 5.0], [25.0, 5.0], [25.0, 15.0], [5.0, 15.0]]],
        }
        r_bridge = check_pcb_dfm(_insp(pads=[p1, p2], pours={"3V3": [top_bridge]}))
        self.assertEqual(r_bridge["checks"][3]["status"], "PASS")

        # 3b) Other-layer pour WITH two vias at both pads -> PASS
        v1 = {"id": "v1", "net": "3V3", "cx_mm": 10.0, "cy_mm": 10.0, "hole_diameter_mm": 0.3, "outer_diameter_mm": 0.6}
        v2 = {"id": "v2", "net": "3V3", "cx_mm": 20.0, "cy_mm": 10.0, "hole_diameter_mm": 0.3, "outer_diameter_mm": 0.6}
        r_via_pour = check_pcb_dfm(_insp(pads=[p1, p2], vias=[v1, v2], pours={"3V3": [bot_pour]}))
        self.assertEqual(r_via_pour["checks"][3]["status"], "PASS")

        # 4) Missing / unparseable / multi-subpath pour geometry -> FAIL (POUR_GEOMETRY_UNKNOWN), never waived
        unk_pour = {"layer_id": 1, "geometry_status": "unknown", "reason": "multi_subpath_or_void_pour", "polygons_mm": []}
        r_unk = check_pcb_dfm(_insp(pads=[p1, p2], pours={"3V3": [unk_pour]}))
        c4_unk = r_unk["checks"][3]
        self.assertEqual(c4_unk["status"], "FAIL")
        self.assertIn("POUR_GEOMETRY_UNKNOWN", {f["code"] for f in c4_unk["findings"]})

        # Legacy dict without geometry_status also conservatively fails rather than waiving disconnect.
        legacy_pour = {"layer_id": 1, "min_x_mm": 5.0, "min_y_mm": 5.0, "max_x_mm": 25.0, "max_y_mm": 15.0}
        r_legacy = check_pcb_dfm(_insp(pads=[p1, p2], pours={"3V3": [legacy_pour]}))
        self.assertEqual(r_legacy["checks"][3]["status"], "FAIL")
        self.assertIn("POUR_GEOMETRY_UNKNOWN", {f["code"] for f in r_legacy["checks"][3]["findings"]})

        # E2E reproduction matching Codex review appendix (linked=0, gap=2, gap_pour=2, multi_subpath=2)
        import generate_fixtures as gf

        nets = {"1": "3V3", "2": "GND"}
        base = (
            gf._fp_two_pad_smd("fp", "R0402")
            + gf._device("dev", "RC0402FR-0710KL", "C60490", "0402")
            + gf._std_pcb_header("uuid-PCB1", 50, 40)
            + gf._comp("a", "R1", "dev", "fp", 1, nets, x=400, y=500)
            + gf._comp("b", "R2", "dev", "fp", 1, nets, x=400, y=900)
            + [
                gf._track("g", 1, 420, 500, 420, 900, 12, "GND"),
                gf._track("v", 1, 380, 500, 380, 650, 12, "3V3"),
            ]
        )
        bridge = gf._track("link", 1, 380, 650, 380, 900, 12, "3V3")
        remote = gf._rec(
            {"type": "POUR", "ticket": 35, "id": "remote"},
            {"layerId": 2, "netName": "3V3", "path": [["R", 1200, 1200, 100, 100, 0, 0]]},
        )
        ambiguous = gf._rec(
            {"type": "POUR", "ticket": 36, "id": "ambig"},
            {
                "layerId": 1,
                "netName": "3V3",
                "path": [["R", 300, 1000, 200, 600, 0, 0], ["R", 350, 800, 100, 100, 0, 0]],
            },
        )
        with tempfile.TemporaryDirectory() as td:
            cfg = json.loads((FIXTURES / "order_eco.json").read_text(encoding="utf-8"))
            cfg["std_diff_fee_fen"] = 100  # synthetic test value to isolate DFM-04 exit code
            for name, extra, exp_exit, exp_status, exp_code in [
                ("linked", [bridge], 0, "PASS", "ROUTING_CONNECTIVITY_OK"),
                ("gap", [], 2, "FAIL", "DISCONNECTED_NET_ISLANDS"),
                ("gap_pour", [remote], 2, "FAIL", "DISCONNECTED_NET_ISLANDS"),
                ("gap_ambig_pour", [ambiguous], 2, "FAIL", "POUR_GEOMETRY_UNKNOWN"),
            ]:
                p = Path(td) / name
                gf._write_project(p, name, {"PCB1": base + extra}, {"b1": "Board"})
                h0 = compute_dir_sha256(p)
                res = audit_board(p, order_config=cfg)
                self.assertEqual(h0, compute_dir_sha256(p))
                self.assertEqual(res["exit_code"], exp_exit, f"{name}: {res['pcb_dfm']}")
                c4 = next(c for c in res["pcb_dfm"]["checks"] if c["rule_id"] == "DFM-04")
                self.assertEqual(c4["status"], exp_status, name)
                self.assertIn(exp_code, {f["code"] for f in c4["findings"]}, name)

    def test_normal_fixtures_have_no_cross_net_track_overlaps(self):
        from jlc_fabgate.dfm import _segment_to_segment_dist

        for name in ("fixture1_small_2layer", "fixture3_fab_gate_traps", "fixture4_safety_guardrails"):
            ins = inspect_eprj3(FIXTURES / name)
            tbn = (ins.get("pcb_geometry") or {}).get("tracks_by_net") or {}
            segs = [(net, t) for net, ts in tbn.items() for t in ts]
            for i in range(len(segs)):
                n1, t1 = segs[i]
                for j in range(i + 1, len(segs)):
                    n2, t2 = segs[j]
                    if n1 == n2 or int(t1["layer_id"]) != int(t2["layer_id"]):
                        continue
                    d = _segment_to_segment_dist(
                        t1["x1_mm"], t1["y1_mm"], t1["x2_mm"], t1["y2_mm"],
                        t2["x1_mm"], t2["y1_mm"], t2["x2_mm"], t2["y2_mm"],
                    )
                    half = (float(t1.get("width_mm") or 0.0) + float(t2.get("width_mm") or 0.0)) / 2.0
                    self.assertGreaterEqual(d, half, f"{name}: {n1} overlaps {n2} on L{t1['layer_id']}")

    def test_dfm04_pour_gap_and_flat_multi_subpath_regressions(self):
        import generate_fixtures as gf

        def rect(a: int, b: int) -> list[int]:
            return [370, a, 390, a, 390, b, 370, b, 370, a]

        def pour(idx: int, path: list) -> str:
            return gf._rec({"type": "POUR", "ticket": 35 + idx, "id": f"pour{idx}"}, {"layerId": 1, "netName": "3V3", "path": path})

        nets = {"1": "3V3", "2": "GND"}
        base = (
            gf._fp_two_pad_smd("fp", "R0402")
            + gf._device("dev", "RC0402FR-0710KL", "C60490", "0402")
            + gf._std_pcb_header("uuid-PCB1", 50, 40)
            + gf._comp("a", "R1", "dev", "fp", 1, nets, x=400, y=500)
            + gf._comp("b", "R2", "dev", "fp", 1, nets, x=400, y=900)
            + [gf._track("g", 1, 420, 500, 420, 900, 12, "GND")]
        )
        with tempfile.TemporaryDirectory() as td:
            # 1) Electrical gap between two same-layer pours: 0 mil touches, 1/2/10 mil MUST FAIL.
            for gap_mil, exp_status, exp_exit, exp_code in [
                (0, "PASS", 0, "ROUTING_CONNECTIVITY_OK"),
                (1, "FAIL", 2, "DISCONNECTED_NET_ISLANDS"),
                (2, "FAIL", 2, "DISCONNECTED_NET_ISLANDS"),
                (10, "FAIL", 2, "DISCONNECTED_NET_ISLANDS"),
            ]:
                p = Path(td) / f"gap_{gap_mil}"
                extra = [pour(1, rect(480, 700)), pour(2, rect(700 + gap_mil, 920))]
                gf._write_project(p, p.name, {"PCB1": base + extra}, {"b1": "Board"})
                h0 = compute_dir_sha256(p)
                r = audit_board(p, order_config={"full_reel_coupon_k": 0})
                self.assertEqual(h0, compute_dir_sha256(p))
                c4 = r["pcb_dfm"]["checks"][3]
                self.assertEqual(c4["status"], exp_status, f"gap={gap_mil}")
                self.assertEqual(r["exit_code"], exp_exit, f"gap={gap_mil}")
                self.assertIn(exp_code, {f["code"] for f in c4["findings"]}, f"gap={gap_mil}")

            # 2) Nested multi-subpath, flat M...Z M...Z multi-subpath, and valid single M...Z subpath.
            a, b = rect(480, 520), rect(880, 920)
            bridge = rect(480, 920)
            for name, path, exp_status, exp_exit, exp_code in [
                ("nested_multi", [a, b], "FAIL", 2, "POUR_GEOMETRY_UNKNOWN"),
                ("flat_mz_multi", ["M", *a, "Z", "M", *b, "Z"], "FAIL", 2, "POUR_GEOMETRY_UNKNOWN"),
                ("single_mz_bridge", ["M", *bridge, "Z"], "PASS", 0, "ROUTING_CONNECTIVITY_OK"),
            ]:
                p = Path(td) / name
                gf._write_project(p, name, {"PCB1": base + [pour(1, path)]}, {"b1": "Board"})
                h0 = compute_dir_sha256(p)
                r = audit_board(p, order_config={"full_reel_coupon_k": 0})
                self.assertEqual(h0, compute_dir_sha256(p))
                c4 = r["pcb_dfm"]["checks"][3]
                self.assertEqual(c4["status"], exp_status, name)
                self.assertEqual(r["exit_code"], exp_exit, name)
                self.assertIn(exp_code, {f["code"] for f in c4["findings"]}, name)

    def test_bottom_smd_rotations_layer2_connectivity_and_edge_clearance(self):
        import generate_fixtures as gf
        from jlc_fabgate.parser import MIL_TO_MM

        # Asymmetric footprint so X-mirror vs Y-mirror produces distinct endpoints at 90/270 deg.
        fp_asym = [
            gf._rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "FOOTPRINT", "uuid": "fp-asym", "client": "c1"}),
            gf._rec({"type": "META", "ticket": 1, "id": "META"}, {"title": "ASYM-0402"}),
            gf._rec({"type": "PAD", "ticket": 1, "id": "p1"}, {"layerId": 1, "num": "1", "centerX": -20, "centerY": 10, "padAngle": 0, "hole": None, "defaultPad": {"padType": "RECT", "width": 20, "height": 20}}),
            gf._rec({"type": "PAD", "ticket": 2, "id": "p2"}, {"layerId": 1, "num": "2", "centerX": 20, "centerY": 10, "padAngle": 0, "hole": None, "defaultPad": {"padType": "RECT", "width": 20, "height": 20}}),
        ]

        def r_my(lx: float, ly: float, deg: float) -> tuple[float, float]:
            ly = -ly
            rad = math.radians(deg)
            return lx * math.cos(rad) - ly * math.sin(rad), lx * math.sin(rad) + ly * math.cos(rad)

        for angle in (0, 90, 180, 270):
            dx1, dy1 = r_my(-20, 10, angle)
            dx2, dy2 = r_my(20, 10, angle)
            cx, cy = 400.0, 500.0
            rx, ry = 800.0, 500.0
            rdx1, rdy1 = r_my(-20, 10, 0)
            rdx2, rdy2 = r_my(20, 10, 0)
            lines = (
                fp_asym
                + gf._device("dev", "RC0402FR-0710KL", "C60490", "0402")
                + gf._std_pcb_header("uuid-PCB1", 50, 40)
                + gf._comp("b1", "R1", "dev", "fp-asym", 2, {"1": "SIG_A", "2": "SIG_B"}, x=cx, y=cy, angle=angle)
                + gf._comp("b2", "R2", "dev", "fp-asym", 2, {"1": "SIG_A", "2": "SIG_B"}, x=rx, y=ry, angle=0)
                + [
                    gf._track("t1", 2, cx + dx1, cy + dy1, rx + rdx1, ry + rdy1, 10, "SIG_A"),
                    gf._track("t2", 2, cx + dx2, cy + dy2, rx + rdx2, ry + rdy2, 10, "SIG_B"),
                ]
            )
            with tempfile.TemporaryDirectory() as td:
                p = Path(td) / f"bot_{angle}"
                gf._write_project(p, p.name, {"PCB1": lines}, {"b1": "Board"})
                ins = inspect_eprj3(p)
                r1_p1 = next(pd for pd in ins["pcb_geometry"]["pad_geometries"] if pd["pin_id"] == "R1.1")
                self.assertEqual(r1_p1["layer_id"], 2)
                self.assertAlmostEqual(r1_p1["cx_mm"], (cx + dx1) * MIL_TO_MM, delta=1e-4)
                self.assertAlmostEqual(r1_p1["cy_mm"], (cy + dy1) * MIL_TO_MM, delta=1e-4)
                dfm = check_pcb_dfm(ins)
                by_id = {c["rule_id"]: c for c in dfm["checks"]}
                self.assertEqual(by_id["DFM-01"]["status"], "PASS", f"angle={angle}")
                self.assertEqual(by_id["DFM-04"]["status"], "PASS", f"angle={angle}")

    def test_dnp_header_pads_checked_by_dfm_and_excluded_from_bom_cost(self):
        import generate_fixtures as gf
        from jlc_fabgate.catalog import OfflineCatalog
        from jlc_fabgate.cost import analyze_bom_cost

        fp_hdr = [
            gf._rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "FOOTPRINT", "uuid": "fp-hdr2", "client": "c1"}),
            gf._rec({"type": "META", "ticket": 1, "id": "META"}, {"title": "HDR-TH_2P"}),
            gf._rec({"type": "PAD", "ticket": 1, "id": "h1"}, {"layerId": 12, "num": "1", "centerX": 0, "centerY": 0, "hole": {"holeType": "ROUND", "width": 36, "height": 36}, "defaultPad": {"padType": "RECT", "width": 60, "height": 60}}),
            gf._rec({"type": "PAD", "ticket": 2, "id": "h2"}, {"layerId": 12, "num": "2", "centerX": 100, "centerY": 0, "hole": {"holeType": "ROUND", "width": 36, "height": 36}, "defaultPad": {"padType": "ELLIPSE", "width": 60, "height": 60}}),
        ]
        dev_hdr = [
            gf._rec({"type": "DOCHEAD", "ticket": 1}, {"docType": "DEVICE", "uuid": "dev-hdr2", "client": "c1"}),
            gf._rec({"type": "META", "ticket": 1, "id": "META"}, {"title": "HDR-1x2P", "attributes": {"Supplier Footprint": "插件", "Add into BOM": "no"}}),
        ]
        # Place R1 inside board and DNP header H1 near board edge (y=35 mil -> edge distance = 35 - 30 = 5 mil = 0.127 mm < 0.30 mm).
        # H1.1 shares net P000 with R1.1 (routed), H1.2 shares GND with R1.2 (routed).
        lines = (
            gf._fp_two_pad_smd("fp-r", "R0402")
            + fp_hdr
            + gf._device("dev-r", "RC0402FR-0710KL", "C60490", "0402")
            + dev_hdr
            + gf._std_pcb_header("uuid-PCB1", 50, 40)
            + gf._comp("r1", "R1", "dev-r", "fp-r", 1, {"1": "P000", "2": "GND"}, x=400, y=500)
            + gf._comp("h1", "H1", "dev-hdr2", "fp-hdr2", 1, {"1": "P000", "2": "GND"}, x=400, y=35)
            + [
                gf._track("t1", 1, 380, 500, 400, 35, 10, "P000"),
                gf._track("t2", 1, 420, 500, 500, 35, 10, "GND"),
            ]
        )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "dnp_hdr"
            gf._write_project(p, p.name, {"PCB1": lines}, {"b1": "Board"})
            ins = inspect_eprj3(p)
            dfm = check_pcb_dfm(ins)
            by_id = {c["rule_id"]: c for c in dfm["checks"]}
            # DFM-04 MUST NOT falsely emit SINGLE_PAD_FLOATING_NET on P000 or GND!
            self.assertEqual(by_id["DFM-04"]["status"], "PASS", by_id["DFM-04"])
            self.assertEqual(by_id["DFM-04"]["routed_net_count"], 2)
            # DFM-01 MUST catch the DNP header pad violating the 0.30 mm board-edge clearance rule!
            self.assertEqual(by_id["DFM-01"]["status"], "FAIL", by_id["DFM-01"])
            self.assertIn("H1.1", {f.get("target") for f in by_id["DFM-01"]["findings"]})

            # DNP component MUST remain excluded from BOM/SMT billing and netlist peer table.
            with OfflineCatalog() as cat:
                bc = analyze_bom_cost(ins["components"], catalog=cat, order_config={"full_reel_coupon_k": 0})
            self.assertEqual(bc["summary"]["smd_unique_parts"], 1)
            self.assertEqual(bc["summary"]["dnp_component_count"], 1)
            self.assertEqual(bc["dnp_excluded"], ["H1"])
            self.assertEqual({x["designator"] for x in ins["netlist"]["P000"]}, {"R1"})
            self.assertTrue(all(not pg["fitted"] for pg in ins["pcb_geometry"]["pad_geometries"] if pg["designator"] == "H1"))


class CatalogCsvImporterTest(unittest.TestCase):
    def test_import_cdfer_and_cn_csv_and_catalog_meta(self):
        with tempfile.TemporaryDirectory() as td:
            csv_path = Path(td) / "sample.csv"
            csv_path.write_text(
                "lcsc,mfr,manufacturer,package,library_type,preferred,description,attributes\n"
                '999001,0603WAF3301T5E,UNI ROYAL,0603,base,0,"","{""Resistance"":""3.3kΩ"",""Tolerance"":""±1%"",""Power(Watts)"":""100mW"",""Voltage-Supply(Max)"":""75V""}"\n'
                '999002,PREF-IC-1,TI,SOIC-8,expand,1,"Preferred IC","{}"\n',
                encoding="utf-8",
            )
            merged, sha = merge_csv_into_parts(csv_path, [])
            by_l = {p["lcsc"]: p for p in merged}
            self.assertEqual(by_l["C999001"]["library"], "basic")
            self.assertAlmostEqual(by_l["C999001"]["value_ohms"], 3300.0)
            # Preferred/expand MUST stay conservatively extended
            self.assertEqual(by_l["C999002"]["library"], "extended")

            db_path = Path(td) / "test.sqlite"
            write_sqlite_snapshot(
                merged,
                db_path,
                source_name="test-csv",
                source_sha256=sha,
                built_at="2026-12-20",
            )
            conn = sqlite3.connect(db_path)
            try:
                row = conn.execute("SELECT source_name, part_count, basic_count, extended_count FROM catalog_meta").fetchone()
                self.assertEqual(row, ("test-csv", 2, 1, 1))
                meta_kv = dict(conn.execute("SELECT key, value FROM metadata").fetchall())
                self.assertEqual(meta_kv["part_count"], "2")
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()

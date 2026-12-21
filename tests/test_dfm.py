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

    def test_p0_02_missing_pad_geometry_fails_instead_of_routed_or_single_pad_warn(self):
        # 1) Two netlist pins, ZERO pad geometries, distant track -> MUST FAIL (PAD_GEOMETRY_MISSING), never routed.
        netlist = {"SIG": [{"designator": "R1", "pin_number": "1"}, {"designator": "R2", "pin_number": "1"}]}
        distant_track = {"SIG": [{"layer_id": 1, "x1_mm": 30.0, "y1_mm": 30.0, "x2_mm": 40.0, "y2_mm": 30.0, "width_mil": 10.0, "width_mm": 0.254}]}
        r_empty = check_pcb_dfm(_insp(pads=[], tracks=distant_track, netlist=netlist))
        c4_empty = r_empty["checks"][3]
        self.assertEqual(c4_empty["status"], "FAIL")
        self.assertIn("PAD_GEOMETRY_MISSING", {f["code"] for f in c4_empty["findings"]})
        self.assertEqual(c4_empty["routed_net_count"], 0)

        # 2) Two netlist pins, only ONE pad geometry -> MUST FAIL (PAD_GEOMETRY_MISSING), never SINGLE_PAD_FLOATING_NET warn.
        p1 = _pad("R1.1", 10.0, 10.0, net="SIG", layer_id=1)
        r_one = check_pcb_dfm(_insp(pads=[p1], netlist=netlist))
        c4_one = r_one["checks"][3]
        self.assertEqual(c4_one["status"], "FAIL")
        codes_one = {f["code"] for f in c4_one["findings"]}
        self.assertIn("PAD_GEOMETRY_MISSING", codes_one)
        self.assertNotIn("SINGLE_PAD_FLOATING_NET", codes_one)

        # 3) Missing DNP pin declared in pcb_geometry.pad_net_pins -> MUST also fail!
        insp_dnp_miss = _insp(pads=[p1])
        insp_dnp_miss["pcb_geometry"]["pad_net_pins"] = [
            {"pin_id": "R1.1", "net": "SIG", "fitted": True},
            {"pin_id": "H1.1", "net": "SIG", "fitted": False},
        ]
        r_dnp = check_pcb_dfm(insp_dnp_miss)
        self.assertEqual(r_dnp["checks"][3]["status"], "FAIL")
        self.assertIn("PAD_GEOMETRY_MISSING", {f["code"] for f in r_dnp["checks"][3]["findings"]})

    def test_p0_03_independently_routed_net_not_blocked_by_unknown_pour(self):
        p1 = _pad("R1.1", 10.0, 10.0, net="VCC", layer_id=1)
        p2 = _pad("R2.1", 20.0, 10.0, net="VCC", layer_id=1)
        unk_pour = {"layer_id": 1, "geometry_status": "unknown", "reason": "poured_fill_has_curves", "polygons_mm": []}
        bridge = {"VCC": [{"layer_id": 1, "x1_mm": 10.0, "y1_mm": 10.0, "x2_mm": 20.0, "y2_mm": 10.0, "width_mil": 12.0, "width_mm": 0.3048}]}
        r_ok = check_pcb_dfm(_insp(pads=[p1, p2], tracks=bridge, pours={"VCC": [unk_pour]}))
        self.assertEqual(r_ok["checks"][3]["status"], "PASS")
        self.assertEqual(r_ok["checks"][3]["routed_net_count"], 1)

        r_fail = check_pcb_dfm(_insp(pads=[p1, p2], pours={"VCC": [unk_pour]}))
        self.assertEqual(r_fail["checks"][3]["status"], "FAIL")
        self.assertIn("POUR_GEOMETRY_UNKNOWN", {f["code"] for f in r_fail["checks"][3]["findings"]})

    def test_p0_05_exact_copper_contact_gap_overlap_direct_pads_and_via_spans(self):
        gap = 0.0254  # 1 mil
        # 1) Track-to-pad 1 mil gap MUST FAIL (pad edge at x=10.5, track half-width=0.1 -> end at 10.6 + 0.0254)
        p1 = _pad("R1.1", 10.0, 10.0, w=1.0, h=1.0, net="N1", layer_id=1)
        p2 = _pad("R2.1", 20.0, 10.0, w=1.0, h=1.0, net="N1", layer_id=1)
        tr_gap = {"N1": [{"layer_id": 1, "x1_mm": 10.5 + 0.1 + gap, "y1_mm": 10.0, "x2_mm": 20.0, "y2_mm": 10.0, "width_mil": 7.874, "width_mm": 0.2}]}
        self.assertEqual(check_pcb_dfm(_insp(pads=[p1, p2], tracks=tr_gap))["checks"][3]["status"], "FAIL")

        # 2) Track-to-via 1 mil gap MUST FAIL
        v1 = {"id": "v1", "net": "N2", "cx_mm": 15.0, "cy_mm": 10.0, "hole_diameter_mm": 0.3, "outer_diameter_mm": 0.6}
        p3 = _pad("R3.1", 10.0, 10.0, w=1.0, h=1.0, net="N2", layer_id=1)
        p4 = _pad("R4.1", 20.0, 10.0, w=1.0, h=1.0, net="N2", layer_id=2)
        tr_vgap = {
            "N2": [
                {"layer_id": 1, "x1_mm": 10.0, "y1_mm": 10.0, "x2_mm": 15.0 - 0.3 - 0.1 - gap, "y2_mm": 10.0, "width_mil": 7.874, "width_mm": 0.2},
                {"layer_id": 2, "x1_mm": 15.0, "y1_mm": 10.0, "x2_mm": 20.0, "y2_mm": 10.0, "width_mil": 7.874, "width_mm": 0.2},
            ]
        }
        self.assertEqual(check_pcb_dfm(_insp(pads=[p3, p4], vias=[v1], tracks=tr_vgap))["checks"][3]["status"], "FAIL")

        # 3) Two same-layer 0.20 mm wide tracks [0,1] and [1.15,3] overlap 0.05 mm -> MUST PASS!
        pa = _pad("A.1", 5.0, 10.0, w=1.0, h=1.0, net="OV", layer_id=1)
        pb = _pad("B.1", 8.0, 10.0, w=1.0, h=1.0, net="OV", layer_id=1)
        tr_ov = {
            "OV": [
                {"layer_id": 1, "x1_mm": 5.0, "y1_mm": 10.0, "x2_mm": 6.0, "y2_mm": 10.0, "width_mil": 7.874, "width_mm": 0.20},
                {"layer_id": 1, "x1_mm": 6.15, "y1_mm": 10.0, "x2_mm": 8.0, "y2_mm": 10.0, "width_mil": 7.874, "width_mm": 0.20},
            ]
        }
        self.assertEqual(check_pcb_dfm(_insp(pads=[pa, pb], tracks=tr_ov))["checks"][3]["status"], "PASS")

        # 4) Two 1x1 same-net pads at center distance 0.8 mm (direct copper contact, no tracks/pours) -> MUST PASS!
        pc1 = _pad("C1.1", 10.0, 10.0, w=1.0, h=1.0, net="DIR", layer_id=1)
        pc2 = _pad("C2.1", 10.8, 10.0, w=1.0, h=1.0, net="DIR", layer_id=1)
        self.assertEqual(check_pcb_dfm(_insp(pads=[pc1, pc2]))["checks"][3]["status"], "PASS")
        # While 1.0 + 1 mil apart -> MUST FAIL!
        pc3 = _pad("C3.1", 11.0 + gap, 10.0, w=1.0, h=1.0, net="DIR_GAP", layer_id=1)
        pc4 = _pad("C4.1", 10.0, 10.0, w=1.0, h=1.0, net="DIR_GAP", layer_id=1)
        self.assertEqual(check_pcb_dfm(_insp(pads=[pc3, pc4]))["checks"][3]["status"], "FAIL")

        # 5) Via layer span: blind 1->15 must NOT bridge 1->2; unusedInnerLayers=[15] must NOT bridge L15; unknown blind -> VIA_LAYER_SPAN_UNKNOWN.
        pt = _pad("T.1", 10.0, 10.0, net="SP", layer_id=1)
        pb2 = _pad("B.1", 10.0, 10.0, net="SP", layer_id=2)
        v_blind_ok = {"id": "vb", "net": "SP", "cx_mm": 10.0, "cy_mm": 10.0, "outer_diameter_mm": 0.6, "via_type": "BLIND", "from_layer": 1, "to_layer": 15}
        self.assertEqual(check_pcb_dfm(_insp(pads=[pt, pb2], vias=[v_blind_ok]))["checks"][3]["status"], "FAIL")

        v_unk = {"id": "vu", "net": "SP", "cx_mm": 10.0, "cy_mm": 10.0, "outer_diameter_mm": 0.6, "via_type": "BLIND"}
        r_unk = check_pcb_dfm(_insp(pads=[pt, pb2], vias=[v_unk]))
        self.assertEqual(r_unk["checks"][3]["status"], "FAIL")
        self.assertIn("VIA_LAYER_SPAN_UNKNOWN", {f["code"] for f in r_unk["checks"][3]["findings"]})

        v_unused = {"id": "vui", "net": "IN", "cx_mm": 10.0, "cy_mm": 10.0, "outer_diameter_mm": 0.6, "unused_inner_layers": [15]}
        pi1 = _pad("I1.1", 10.0, 10.0, net="IN", layer_id=1)
        pi15 = _pad("I2.1", 10.0, 10.0, net="IN", layer_id=15)
        self.assertEqual(check_pcb_dfm(_insp(pads=[pi1, pi15], vias=[v_unused]))["checks"][3]["status"], "FAIL")

        v_npth = {"id": "vn", "net": "NP", "cx_mm": 10.0, "cy_mm": 10.0, "outer_diameter_mm": 0.6, "plated": False}
        self.assertEqual(check_pcb_dfm(_insp(pads=[_pad("N1.1", 10.0, 10.0, net="NP", layer_id=1), _pad("N2.1", 10.0, 10.0, net="NP", layer_id=2)], vias=[v_npth]))["checks"][3]["status"], "FAIL")

    def test_p0_06_outline_backtrack_bowtie_and_slot_inside_pad(self):
        # 1) Backtrack outline (0,0)->(10,0)->(0,0) -> DFM-02 FAIL (OUTLINE_DEGENERATE)
        backtrack = [
            {"x1_mm": 0.0, "y1_mm": 0.0, "x2_mm": 10.0, "y2_mm": 0.0, "kind": "line"},
            {"x1_mm": 10.0, "y1_mm": 0.0, "x2_mm": 0.0, "y2_mm": 0.0, "kind": "line"},
        ]
        r_bt = check_pcb_dfm(_insp(outline=backtrack))
        self.assertEqual(r_bt["checks"][1]["status"], "FAIL")
        self.assertIn("OUTLINE_DEGENERATE", {f["code"] for f in r_bt["checks"][1]["findings"]})

        # 2) Self-intersecting bowtie outline -> DFM-02 FAIL (OUTLINE_SELF_INTERSECTING)
        bowtie = [
            {"x1_mm": 0.0, "y1_mm": 0.0, "x2_mm": 10.0, "y2_mm": 10.0, "kind": "line"},
            {"x1_mm": 10.0, "y1_mm": 10.0, "x2_mm": 10.0, "y2_mm": 0.0, "kind": "line"},
            {"x1_mm": 10.0, "y1_mm": 0.0, "x2_mm": 0.0, "y2_mm": 10.0, "kind": "line"},
            {"x1_mm": 0.0, "y1_mm": 10.0, "x2_mm": 0.0, "y2_mm": 0.0, "kind": "line"},
        ]
        r_bow = check_pcb_dfm(_insp(outline=bowtie))
        self.assertEqual(r_bow["checks"][1]["status"], "FAIL")
        self.assertIn("OUTLINE_SELF_INTERSECTING", {f["code"] for f in r_bow["checks"][1]["findings"]})

        # 3) 20x20 outer frame with 0.4x0.4 internal cutout slot inside a 6x6 pad -> DFM-01 FAIL (OUTLINE_CUTS_COPPER)
        slot = [
            {"x1_mm": 9.8, "y1_mm": 9.8, "x2_mm": 10.2, "y2_mm": 9.8, "kind": "line"},
            {"x1_mm": 10.2, "y1_mm": 9.8, "x2_mm": 10.2, "y2_mm": 10.2, "kind": "line"},
            {"x1_mm": 10.2, "y1_mm": 10.2, "x2_mm": 9.8, "y2_mm": 10.2, "kind": "line"},
            {"x1_mm": 9.8, "y1_mm": 10.2, "x2_mm": 9.8, "y2_mm": 9.8, "kind": "line"},
        ]
        big_pad = _pad("P1.1", cx=10.0, cy=10.0, w=6.0, h=6.0)
        r_slot = check_pcb_dfm(_insp(outline=_rect_outline_mm(20.0, 20.0) + slot, pads=[big_pad]))
        self.assertEqual(r_slot["checks"][0]["status"], "FAIL")
        self.assertIn("OUTLINE_CUTS_COPPER", {f["code"] for f in r_slot["checks"][0]["findings"]})

        big_via = {"id": "vb", "net": "GND", "cx_mm": 10.0, "cy_mm": 10.0, "hole_diameter_mm": 0.3, "outer_diameter_mm": 2.0}
        r_vslot = check_pcb_dfm(_insp(outline=_rect_outline_mm(20.0, 20.0) + slot, vias=[big_via]))
        self.assertEqual(r_vslot["checks"][0]["status"], "FAIL")
        self.assertIn("OUTLINE_CUTS_COPPER", {f["code"] for f in r_vslot["checks"][0]["findings"]})

    def test_p1_05_dfm03_separates_narrowest_from_lowest_ampacity_and_flags_unmatched_rails(self):
        from jlc_fabgate.dfm import _check_dfm_03_power_ampacity

        # Outer 7 mil + inner 12 mil on VCC -> MUST warn on outer 7 mil AND record both segments!
        tracks = {
            "VCC": [
                {"layer_id": 1, "layer_type": "TOP", "x1_mm": 5.0, "y1_mm": 5.0, "x2_mm": 10.0, "y2_mm": 5.0, "width_mil": 7.0, "width_mm": 0.1778},
                {"layer_id": 15, "layer_type": "SIGNAL", "x1_mm": 10.0, "y1_mm": 5.0, "x2_mm": 20.0, "y2_mm": 5.0, "width_mil": 12.0, "width_mm": 0.3048},
            ],
            "ZERO_W": [
                {"layer_id": 1, "layer_type": "TOP", "x1_mm": 5.0, "y1_mm": 12.0, "x2_mm": 10.0, "y2_mm": 12.0, "width_mil": 0.0, "width_mm": 0.0},
            ],
        }
        r = check_pcb_dfm(_insp(tracks=tracks, pours={"POUR_ONLY": [{"layer_id": 1, "geometry_status": "unknown"}]}), order_config={"rail_currents_a": {"VCC": 0.3, "BATT": 5.0, "POUR_ONLY": 1.0, "ZERO_W": 1.0}})
        c3 = r["checks"][2]
        self.assertEqual(c3["status"], "FAIL")
        vcc = next(p for p in c3["power_nets"] if p["net"] == "VCC")
        self.assertEqual(vcc["min_width_mil"], 7.0)
        self.assertEqual(vcc["min_width_layer_zone"], "outer")
        self.assertEqual(vcc["lowest_ampacity_width_mil"], 12.0)
        self.assertEqual(vcc["layer_zone"], "inner")
        self.assertIsNotNone(vcc["margin_dt10_a"])
        self.assertIsNotNone(vcc["margin_dt20_a"])
        codes = {(f["code"], f.get("target")) for f in c3["findings"]}
        self.assertIn(("POWER_TRACE_NARROW_LT_10MIL", "VCC"), codes)
        self.assertIn(("POWER_RAIL_NOT_FOUND", "BATT"), codes)
        self.assertIn(("POWER_RAIL_POUR_ONLY_UNVERIFIED", "POUR_ONLY"), codes)
        self.assertIn(("POWER_RAIL_NO_VALID_WIDTH", "ZERO_W"), codes)

        # Direct call guards against non-positive copper thickness / rail current
        c3_bad, _ = _check_dfm_03_power_ampacity(tracks, {"outer_copper_oz": 0, "rail_currents_a": {"VCC": 0}})
        self.assertEqual(c3_bad["status"], "FAIL")
        bad_codes = {f["code"] for f in c3_bad["findings"]}
        self.assertIn("INVALID_COPPER_THICKNESS", bad_codes)
        self.assertIn("INVALID_RAIL_CURRENT", bad_codes)

    def test_p2_02_rotated_ellipse_and_oval_exact_edge_clearance_and_no_bbox_contact(self):
        # 1) 2x1 ellipse rotated 45 deg, center 1.28 mm from straight edge y=0:
        # exact = 1.28 - sqrt(0.625) = 0.48943 mm -> WARN (NOT rotated-rect bbox 0.219 mm FAIL!)
        def make_rot_pad(pin_id: str, cx: float, cy: float, w: float, h: float, rot: float, shape: str, net: str = "", approx: str = "exact") -> dict:
            rad = math.radians(rot)
            hx = (w / 2.0) * abs(math.cos(rad)) + (h / 2.0) * abs(math.sin(rad))
            hy = (w / 2.0) * abs(math.sin(rad)) + (h / 2.0) * abs(math.cos(rad))
            return {
                "designator": pin_id.split(".")[0],
                "pad_num": "1",
                "pin_id": pin_id,
                "net": net,
                "layer_id": 1,
                "is_tht": False,
                "shape": shape,
                "geometry_approx": approx,
                "cx_mm": cx,
                "cy_mm": cy,
                "width_mm": w,
                "height_mm": h,
                "rot_deg": rot,
                "radius_mm": None,
                "min_x_mm": cx - hx,
                "min_y_mm": cy - hy,
                "max_x_mm": cx + hx,
                "max_y_mm": cy + hy,
            }

        ell = make_rot_pad("E1.1", cx=10.0, cy=1.28, w=2.0, h=1.0, rot=45.0, shape="ellipse")
        r_ell = check_pcb_dfm(_insp(pads=[ell]))
        self.assertEqual(r_ell["checks"][0]["status"], "WARN")
        self.assertAlmostEqual(r_ell["checks"][0]["min_clearance_mm"], 0.489, delta=0.002)

        # 2) 2x1 oval (stadium) rotated 45 deg, center 1.28 mm from y=0:
        # exact = 1.28 - (0.5*sin(45) + 0.5) = 0.42645 mm -> WARN
        ov = make_rot_pad("O1.1", cx=10.0, cy=1.28, w=2.0, h=1.0, rot=45.0, shape="oval")
        r_ov = check_pcb_dfm(_insp(pads=[ov]))
        self.assertEqual(r_ov["checks"][0]["status"], "WARN")
        self.assertAlmostEqual(r_ov["checks"][0]["min_clearance_mm"], 0.426, delta=0.002)

        # 3) Track touching ONLY the empty corner of the rotated ellipse's bbox MUST NOT connect in DFM-04!
        # Bbox top-left corner is (10 - 1.0607, 10 + 1.0607); route strictly outside the ellipse body.
        ell_a = make_rot_pad("EA.1", cx=10.0, cy=10.0, w=2.0, h=1.0, rot=45.0, shape="ellipse", net="ELL")
        ell_b = make_rot_pad("EB.1", cx=20.0, cy=10.0, w=2.0, h=1.0, rot=0.0, shape="rect", net="ELL")
        corner_x, corner_y = 10.0 - 0.90, 10.0 + 0.90  # inside bbox, well outside true ellipse!
        tr_corner = {
            "ELL": [
                {"layer_id": 1, "x1_mm": corner_x, "y1_mm": corner_y, "x2_mm": corner_x, "y2_mm": 14.0, "width_mil": 4.0, "width_mm": 0.1},
                {"layer_id": 1, "x1_mm": corner_x, "y1_mm": 14.0, "x2_mm": 20.0, "y2_mm": 14.0, "width_mil": 4.0, "width_mm": 0.1},
                {"layer_id": 1, "x1_mm": 20.0, "y1_mm": 14.0, "x2_mm": 20.0, "y2_mm": 10.0, "width_mil": 4.0, "width_mm": 0.1},
            ]
        }
        self.assertEqual(check_pcb_dfm(_insp(pads=[ell_a, ell_b], tracks=tr_corner))["checks"][3]["status"], "FAIL")

        # 4) Unverified conservative bbox approximation turns clearance FAIL into WARN review, never fakes contact.
        poly_approx = make_rot_pad("U1.1", cx=10.0, cy=1.28, w=2.0, h=1.0, rot=45.0, shape="rect", net="APX", approx="rotated_rect_bbox_conservative")
        u2_near = make_rot_pad("U2.1", cx=10.0, cy=2.50, w=0.5, h=0.5, rot=0.0, shape="rect", net="APX")
        r_apx = check_pcb_dfm(_insp(pads=[poly_approx, u2_near]))
        self.assertEqual(r_apx["checks"][0]["status"], "WARN")
        self.assertIn("EDGE_CLEARANCE_APPROX_REVIEW", {f["code"] for f in r_apx["checks"][0]["findings"]})
        self.assertEqual(r_apx["checks"][3]["status"], "FAIL")

    def test_p2_new_01_overcurrent_message_separates_ws_and_ns_coords(self):
        # Outer 7 mil (narrowest width ns) vs inner 12 mil (lowest ampacity ws) at distinct coords.
        tracks = {
            "VCC": [
                {"layer_id": 1, "layer_type": "TOP", "x1_mm": 1.0, "y1_mm": 2.0, "x2_mm": 6.0, "y2_mm": 2.0, "width_mil": 7.0, "width_mm": 0.1778},
                {"layer_id": 15, "layer_type": "SIGNAL", "x1_mm": 10.0, "y1_mm": 5.0, "x2_mm": 20.0, "y2_mm": 5.0, "width_mil": 12.0, "width_mm": 0.3048},
            ],
        }
        r = check_pcb_dfm(_insp(tracks=tracks), order_config={"rail_currents_a": {"VCC": 1.5}})
        oc = next(f for f in r["checks"][2]["findings"] if f["code"] == "POWER_TRACE_OVERCURRENT")
        msg = oc["message"]
        self.assertIn("最低载流段坐标 (10.00, 5.00) → (20.00, 5.00) mm", msg)
        self.assertIn("最窄线宽段 7.00 mil，坐标 (1.00, 2.00) → (6.00, 2.00) mm", msg)

    def test_p2_new_02_parsed_ellipse_pad_45deg_uses_exact_stadium_clearance(self):
        from jlc_fabgate.parser import MIL_TO_MM, _transform_pad_geometry

        w_mil = 2.0 / MIL_TO_MM
        h_mil = 1.0 / MIL_TO_MM
        cx_mil = 1.28 / MIL_TO_MM
        cy_mil = 10.0 / MIL_TO_MM
        pg = _transform_pad_geometry(
            "E1",
            {"x": cx_mil, "y": cy_mil, "angle": 45.0},
            1,
            {"num": "1", "layerId": 1, "centerX": 0.0, "centerY": 0.0, "defaultPad": {"padType": "ELLIPSE", "width": w_mil, "height": h_mil}},
            "SIG",
        )
        self.assertIsNotNone(pg)
        self.assertEqual(pg["shape"], "oval")
        self.assertEqual(pg["raw_pad_type"], "ELLIPSE")
        self.assertEqual(pg["geometry_approx"], "exact")
        res = check_pcb_dfm(_insp(pads=[pg]))
        self.assertEqual(res["checks"][0]["status"], "WARN")
        self.assertAlmostEqual(res["checks"][0]["min_clearance_mm"], 0.426, delta=0.002)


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

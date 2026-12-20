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

"""Regression tests for M1-fix3 (Codex R2 P0-A, P0-B, P0-C, P1-D + cleanup invariants).

Covers:
1. P0-A: Exact analytic rounded/arc outline distance & containment (inner slot & outer corner,
   off-threshold controls, rotated rounded rect, negative w/h flip, standalone ARC outline,
   embedded circular cutout swallowed by pour, chord-vs-arc containment gap, legacy outline_segments
   fallback, `wrap` exact `min_edge_clearance_mm == 0.508`, and Core/CLI/stdio-MCP parity).
2. P0-B: Strict `POURED.pourFill` `fill` boolean validation & `strokeWidth` validation
   (10 `fill` variants, `fill=True` `strokeWidth` variants, `fill=False` valid thermal relief
   spokes vs invalid `strokeWidth` paired with valid solid island).
3. P0-C: Unified Layer 11 validation & unverified outline primitive ledger (degenerate/invalid
   `ARC`/`CARC` rejected instead of falling back to chord line; corrupt extra Layer 11 `LINE`,
   `ARC`, `POLY R null`, `POLY CIRCLE r=0`, `POLY` unsupported opcode `"C"`, odd coordinates,
   truncated arc, with `DFM-02=WARN`, `DFM-01=WARN`, `geometry_coverage_complete=False`,
   `blocking_reasons=[]`, `review_reasons` containing `DFM_OUTLINE_PRIMITIVES_UNVERIFIED`,
   `agent_actions` P2_DFM_WARN without P0_BLOCKER, exit 2, and Core/CLI/stdio-MCP parity).
4. P1-D: Exact analytic 0/90/180/270-degree extrema for arc/rounded/circle/rotated outlines
   (Codex R2 all 3 semicircle top cases matching `override_height_mm`, CW sweep `-180`,
   major arcs `±270`, 0/180/270-degree convex lobes, rotated rounded rect `rot=30, r=100`,
   and unrounded `9.9999 mm` rectangle blocking control).

All synthetic .eprj3 projects are created inside TemporaryDirectory.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SCRIPTS = ROOT / "scripts"
TESTS = ROOT / "tests"
for p in (str(SRC), str(SCRIPTS), str(TESTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

import generate_fixtures as gf  # noqa: E402
from jlc_fabgate.audit import audit_board  # noqa: E402
from jlc_fabgate.dfm import (  # noqa: E402
    _analyze_outline_graph,
    _compile_closed_outline_index,
    _point_in_closed_index,
    check_pcb_dfm,
)
from jlc_fabgate.parser import MIL_TO_MM, compute_dir_sha256, inspect_eprj3  # noqa: E402
from test_dfm_pour_and_arc_strict import (  # noqa: E402
    _pour_poured,
    _pour_unpoured,
    _rec,
    _slot_outline,
    _write_case,
)

ORDER_ECO = json.loads((ROOT / "fixtures" / "order_eco.json").read_text(encoding="utf-8"))
NET_A_LINE = [gf._track("A", 1, 580, 100, 580, 270, 10, "NET_A")]
SIMPLE_RECT = [572, 90, 588, 90, 588, 280, 572, 280, 572, 90]


def _subprocess_env() -> dict[str, str]:
    return {
        **os.environ,
        "PYTHONPATH": str(SRC),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    }


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-m", "jlc_fabgate.cli", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_subprocess_env(),
    )


def _call_mcp_stdio(tool_name: str, arguments: dict[str, Any], req_id: int = 1) -> tuple[dict[str, Any], bool, int]:
    req = {
        "jsonrpc": "2.0",
        "id": req_id,
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
    }
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-S", "-m", "jlc_fabgate.mcp_server"],
        cwd=ROOT,
        input=json.dumps(req, ensure_ascii=False) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_subprocess_env(),
    )
    if proc.returncode != 0:
        raise AssertionError(f"stdio MCP failed (rc={proc.returncode}): {proc.stderr}")
    resp = json.loads(proc.stdout.strip().splitlines()[-1])
    res = resp["result"]
    return json.loads(res["content"][0]["text"]), bool(res["isError"]), int(res["_meta"]["exit_code"])


def _audit_ro(project_path: Path, order_config: dict[str, Any] | None = ORDER_ECO) -> dict[str, Any]:
    sha_before = compute_dir_sha256(project_path)
    report = audit_board(project_path, order_config=order_config)
    sha_after = compute_dir_sha256(project_path)
    if sha_before != sha_after:
        raise AssertionError(f"Read-only SHA-256 mutated for {project_path}")
    if not report.get("readonly_sha256_verified"):
        raise AssertionError(f"readonly_sha256_verified not True for {project_path}")
    return report


def _frame_lines(verts: list[tuple[float, float]]) -> list[str]:
    return [
        gf._track(f"o{i}", 11, s[0], s[1], t[0], t[1], 10, "")
        for i, (s, t) in enumerate(zip(verts, verts[1:] + verts[:1]))
    ]


def _statuses(report: dict[str, Any]) -> str:
    return "".join(c["status"][0] for c in report["pcb_dfm"]["checks"])


def _check_map(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["rule_id"]: c for c in report["pcb_dfm"]["checks"]}


def _write_order_json(base_dir: Path, name: str, cfg: dict[str, Any]) -> Path:
    path = base_dir / name
    path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    return path


def _assert_three_entry_parity(proj: Path, order_path: Path, cfg: dict[str, Any], expected_exit: int) -> dict[str, Any]:
    core_report = _audit_ro(proj, order_config=cfg)
    self_check_exit = core_report["exit_code"]
    if self_check_exit != expected_exit:
        raise AssertionError(f"Core exit {self_check_exit} != expected {expected_exit} for {proj.name}")

    cli_proc = _run_cli("audit", str(proj), "--order", str(order_path), "--format", "json")
    if cli_proc.returncode != expected_exit:
        raise AssertionError(f"CLI exit {cli_proc.returncode} != {expected_exit}: {cli_proc.stderr}")
    cli_report = json.loads(cli_proc.stdout)

    mcp_report, is_err, mcp_exit = _call_mcp_stdio(
        "audit_board",
        {"project_path": str(proj), "order_config": cfg, "format": "json"},
    )
    if mcp_exit != expected_exit:
        raise AssertionError(f"MCP exit {mcp_exit} != {expected_exit} for {proj.name}")
    if is_err != (expected_exit >= 3):
        raise AssertionError(f"MCP isError={is_err} unexpected for exit {expected_exit}")

    if cli_report != core_report:
        raise AssertionError(f"CLI != Core report for {proj.name}")
    if mcp_report != core_report:
        raise AssertionError(f"MCP != Core report for {proj.name}")
    return core_report


def _point_at_clearance_from_inner_arc(cx: float, cy: float, r_mil: float, ang_deg: float, clear_mm: float) -> tuple[float, float]:
    rad = math.radians(ang_deg)
    dist_mil = r_mil + clear_mm / MIL_TO_MM
    return (cx + dist_mil * math.cos(rad), cy + dist_mil * math.sin(rad))


def _point_at_clearance_from_outer_arc(cx: float, cy: float, r_mil: float, ang_deg: float, clear_mm: float) -> tuple[float, float]:
    rad = math.radians(ang_deg)
    dist_mil = r_mil - clear_mm / MIL_TO_MM
    return (cx + dist_mil * math.cos(rad), cy + dist_mil * math.sin(rad))


def _rotate_pt(x: float, y: float, cx: float, cy: float, deg: float) -> tuple[float, float]:
    rad = math.radians(deg)
    ca, sa = math.cos(rad), math.sin(rad)
    dx, dy = x - cx, y - cy
    return (cx + dx * ca - dy * sa, cy + dx * sa + dy * ca)


def _rounded_rect_exact_extents_mil(x: float, y: float, w: float, h: float, rot_deg: float, radius: float) -> tuple[float, float]:
    """Independent analytic width/height of rotated rounded rect via quarter-circle extrema."""
    r = max(0.0, min(abs(radius), abs(w) / 2.0, abs(h) / 2.0))
    sx = 1.0 if w >= 0 else -1.0
    sy = 1.0 if h >= 0 else -1.0
    aw, ah = abs(w), abs(h)
    rad = math.radians(rot_deg)
    ca, sa = math.cos(rad), math.sin(rad)

    def _tf(lx: float, ly: float) -> tuple[float, float]:
        dx, dy = sx * lx, sy * ly
        return (x + dx * ca - dy * sa, y + dx * sa + dy * ca)

    # For a rotated rounded rect with R > 0, its exact width/height is the projection of
    # the inner rectangle of centers (aw-2r) x (ah-2r) plus 2r on each axis.
    inner_pts = [
        _tf(r, -r),
        _tf(aw - r, -r),
        _tf(aw - r, -(ah - r)),
        _tf(r, -(ah - r)),
    ]
    xs = [p[0] for p in inner_pts]
    ys = [p[1] for p in inner_pts]
    return ((max(xs) - min(xs)) + 2.0 * r, (max(ys) - min(ys)) + 2.0 * r)


class TestM1Fix3RoundedArcGeometry(unittest.TestCase):
    """P0-A: exact analytic rounded/arc outline distance, containment, and min_edge_clearance."""

    def test_codex_r2_six_counterexamples_exact(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            slot = _rec("POLY", "slot", layerId=11, width=10, path=["R", 100, 640, 330, 400, 0, 130])
            outer = [_rec("POLY", "o", layerId=11, width=10, path=["R", 0, 1574, 1968, 1574, 0, 130])]

            for tag, copper in (("fill", _pour_poured), ("path", _pour_unpoured)):
                # Inner slot right-bottom corner (center 300, 370), true clearance 0.2900006 mm -> FAIL / 2
                x, y = 409.3171, 280.2858
                p_in = _write_case(td_path, f"{tag}-inner", copper([x, 90, 588, 90, 588, y, x, y, x, 90]) + [slot])
                r_in = _audit_ro(p_in)
                self.assertEqual(r_in["exit_code"], 2)
                self.assertEqual(_statuses(r_in), "FWPPP")
                self.assertTrue(r_in["pcb_dfm"]["geometry_coverage_complete"])
                self.assertEqual(r_in["pcb_dfm"]["summary"]["routed_net_count"], 2)
                self.assertEqual(r_in["pcb_dfm"]["summary"]["min_edge_clearance_mm"], 0.29)

                # Outer bottom-left corner (center 130, 130)
                for idx, (ox, oy, exp_exit, exp_status, exp_d) in enumerate(
                    (
                        (38.943, 55.2715, 0, "WPPPP", 0.31),
                        (45.0297, 60.2667, 0, "PPPPP", 0.51),
                    )
                ):
                    p_out = _write_case(
                        td_path,
                        f"{tag}-outer-{idx}",
                        copper([ox, oy, 588, oy, 588, 280, ox, 280, ox, oy]),
                        custom_outline=outer,
                    )
                    r_out = _audit_ro(p_out)
                    self.assertEqual(r_out["exit_code"], exp_exit)
                    self.assertEqual(_statuses(r_out), exp_status)
                    self.assertTrue(r_out["pcb_dfm"]["geometry_coverage_complete"])
                    self.assertEqual(r_out["pcb_dfm"]["summary"]["routed_net_count"], 2)
                    self.assertEqual(r_out["pcb_dfm"]["summary"]["min_edge_clearance_mm"], exp_d)

    def test_p0a_three_entry_parity_inner_and_outer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            order_path = _write_order_json(td_path, "order.json", ORDER_ECO)
            slot = _rec("POLY", "slot", layerId=11, width=10, path=["R", 100, 640, 330, 400, 0, 130])
            outer = [_rec("POLY", "o", layerId=11, width=10, path=["R", 0, 1574, 1968, 1574, 0, 130])]

            x_in, y_in = 409.3171, 280.2858
            p_in = _write_case(td_path, "fill-inner", _pour_poured([x_in, 90, 588, 90, 588, y_in, x_in, y_in, x_in, 90]) + [slot])
            r_in = _assert_three_entry_parity(p_in, order_path, ORDER_ECO, expected_exit=2)
            self.assertEqual(r_in["pcb_dfm"]["summary"]["min_edge_clearance_mm"], 0.29)

            x_out, y_out = 38.943, 55.2715
            p_out = _write_case(
                td_path,
                "fill-outer0",
                _pour_poured([x_out, y_out, 588, y_out, 588, 280, x_out, 280, x_out, y_out]),
                custom_outline=outer,
            )
            r_out = _assert_three_entry_parity(p_out, order_path, ORDER_ECO, expected_exit=0)
            self.assertEqual(r_out["pcb_dfm"]["summary"]["min_edge_clearance_mm"], 0.31)

    def test_off_threshold_controls_and_wrap_exact_clearance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            slot = _rec("POLY", "slot", layerId=11, width=10, path=["R", 100, 640, 330, 400, 0, 130])
            outer = [_rec("POLY", "o", layerId=11, width=10, path=["R", 0, 1574, 1968, 1574, 0, 130])]

            for clear_mm, exp_d1, exp_exit in ((0.28, "FAIL", 2), (0.32, "WARN", 0), (0.52, "PASS", 0)):
                xi, yi = _point_at_clearance_from_inner_arc(300.0, 370.0, 130.0, -40.0, clear_mm)
                p_in = _write_case(
                    td_path,
                    f"ctrl-in-{clear_mm}",
                    _pour_poured([xi, 90, 588, 90, 588, yi, xi, yi, xi, 90]) + [slot],
                )
                r_in = _audit_ro(p_in)
                self.assertEqual(_check_map(r_in)["DFM-01"]["status"], exp_d1)
                self.assertEqual(r_in["exit_code"], exp_exit)
                self.assertAlmostEqual(r_in["pcb_dfm"]["summary"]["min_edge_clearance_mm"], clear_mm, places=3)

                xo, yo = _point_at_clearance_from_outer_arc(130.0, 130.0, 130.0, -140.0, clear_mm)
                p_out = _write_case(
                    td_path,
                    f"ctrl-out-{clear_mm}",
                    _pour_poured([xo, yo, 588, yo, 588, 280, xo, 280, xo, yo]),
                    custom_outline=outer,
                )
                r_out = _audit_ro(p_out)
                self.assertEqual(_check_map(r_out)["DFM-01"]["status"], exp_d1)
                self.assertEqual(r_out["exit_code"], exp_exit)
                self.assertAlmostEqual(r_out["pcb_dfm"]["summary"]["min_edge_clearance_mm"], clear_mm, places=3)

            # Codex R2 Section 5: `wrap` must report exact 0.508 mm instead of clamped 0.5 mm lower bound.
            wrap = [590, 90, 590, 115, 540, 115, 540, 255, 590, 255, 590, 280, 510, 280, 510, 90, 590, 90]
            p_wrap = _write_case(td_path, "wrap", _pour_poured(wrap) + _slot_outline(565, 155, 595, 215))
            r_wrap = _audit_ro(p_wrap)
            self.assertEqual(r_wrap["exit_code"], 0)
            self.assertEqual(_statuses(r_wrap), "PWPPP")
            self.assertEqual(r_wrap["pcb_dfm"]["summary"]["min_edge_clearance_mm"], 0.508)

    def test_circle_cutout_swallowed_and_standalone_arc_outline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            # Embedded circular cutout completely swallowed by pour -> POUR_CUTS_OUTLINE
            circle_cut = _rec("POLY", "ccut", layerId=11, width=10, path=["CIRCLE", 560, 185, 20])
            big_pour = [530, 90, 600, 90, 600, 280, 530, 280, 530, 90]
            p_circ = _write_case(td_path, "circ-cut", _pour_poured(big_pour) + [circle_cut])
            r_circ = _audit_ro(p_circ)
            self.assertEqual(r_circ["exit_code"], 2)
            d1_codes = [f["code"] for f in _check_map(r_circ)["DFM-01"]["findings"]]
            self.assertIn("POUR_CUTS_OUTLINE", d1_codes)

            # Standalone ARC outline (bottom-left rounded corner, R=130 mil) + exact distance check
            r_mil = 130.0
            outer_lines_and_arc = [
                gf._track("ol0", 11, r_mil, 0, 1968, 0, 10, ""),
                gf._track("ol1", 11, 1968, 0, 1968, 1574, 10, ""),
                gf._track("ol2", 11, 1968, 1574, 0, 1574, 10, ""),
                gf._track("ol3", 11, 0, 1574, 0, r_mil, 10, ""),
                _rec("ARC", "corner", layerId=11, startX=0, startY=r_mil, endX=r_mil, endY=0, width=10, angle=90),
            ]
            xo, yo = 38.943, 55.2715
            p_arc = _write_case(
                td_path,
                "standalone-arc-outer",
                _pour_poured([xo, yo, 588, yo, 588, 280, xo, 280, xo, yo]),
                custom_outline=outer_lines_and_arc,
            )
            r_arc = _audit_ro(p_arc)
            self.assertEqual(r_arc["exit_code"], 0)
            self.assertEqual(_statuses(r_arc), "WPPPP")
            self.assertEqual(r_arc["pcb_dfm"]["summary"]["min_edge_clearance_mm"], 0.31)

    def test_rotated_rounded_rect_and_exact_arc_chord_gap_containment(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            # Negative w sign flips arc sweep orientation (sx * sy < 0); exact containment & distance must hold.
            neg_w_outline = [_rec("POLY", "negw", layerId=11, width=10, path=["R", 1968, 1574, -1968, 1574, 0, 130])]
            xo, yo = 38.943, 55.2715
            p_negw = _write_case(
                td_path,
                "neg-w-outer",
                _pour_poured([xo, yo, 588, yo, 588, 280, xo, 280, xo, yo]),
                custom_outline=neg_w_outline,
            )
            r_negw = _audit_ro(p_negw)
            self.assertEqual(r_negw["exit_code"], 0)
            self.assertEqual(_statuses(r_negw), "WPPPP")
            self.assertEqual(r_negw["pcb_dfm"]["summary"]["min_edge_clearance_mm"], 0.31)

            # Exact pill / stadium rounded rect where 2*r == |h| skips zero-length vertical straight edges.
            stadium = [_rec("POLY", "stad", layerId=11, width=10, path=["R", 0, 1000, 2000, 1000, 0, 500])]
            p_stad = _write_case(td_path, "stadium", NET_A_LINE, custom_outline=stadium)
            insp_stad = inspect_eprj3(p_stad)
            prims_stad = insp_stad["pcb_geometry"]["outline_primitives"]
            self.assertEqual(len(prims_stad), 6)  # 4 quarter arcs + 2 horizontal lines
            self.assertEqual(sum(1 for p in prims_stad if p["kind"] == "arc"), 4)
            self.assertEqual(sum(1 for p in prims_stad if p["kind"] == "line"), 2)

            # Point strictly inside rounded corner arc but outside the old 8-segment chord.
            outer = [_rec("POLY", "o", layerId=11, width=10, path=["R", 0, 1574, 1968, 1574, 0, 130])]
            p_o = _write_case(td_path, "gap-check", NET_A_LINE, custom_outline=outer)
            insp = inspect_eprj3(p_o)
            info = _analyze_outline_graph(
                insp["pcb_geometry"]["outline_segments"],
                outline_primitives=insp["pcb_geometry"]["outline_primitives"],
            )
            idx = _compile_closed_outline_index(info["closed_segments"], closed_prims=info["closed_primitives"])
            # At 225 deg, midpoint of 8-seg chord is at radius r*cos(pi/32) ≈ 129.373 mil.
            # Test point at radius 129.75 mil: strictly INSIDE true arc, OUTSIDE 8-seg chord.
            pt_x_mil = 130.0 + 129.75 * math.cos(math.radians(-129.375))
            pt_y_mil = 130.0 + 129.75 * math.sin(math.radians(-129.375))
            self.assertTrue(_point_in_closed_index(pt_x_mil * MIL_TO_MM, pt_y_mil * MIL_TO_MM, idx))

            # Rotated rounded rect + rotated corner clearance check (30 deg rotation around (1000, 800))
            rot_deg = 30.0
            rot_outline = [_rec("POLY", "rot", layerId=11, width=10, path=["R", 0, 1574, 1968, 1574, rot_deg, 130])]
            p_rot = _write_case(td_path, "rot-check", NET_A_LINE, custom_outline=rot_outline)
            insp_rot = inspect_eprj3(p_rot)
            info_rot = _analyze_outline_graph(
                insp_rot["pcb_geometry"]["outline_segments"],
                outline_primitives=insp_rot["pcb_geometry"]["outline_primitives"],
            )
            idx_rot = _compile_closed_outline_index(info_rot["closed_segments"], closed_prims=info_rot["closed_primitives"])
            # Bottom-left corner center before rotation is (130, 130) relative to (0, 1574) anchor.
            rcx, rcy = _rotate_pt(130.0, 130.0, 0.0, 1574.0, rot_deg)
            in_px, in_py = _rotate_pt(rcx + 129.75 * math.cos(math.radians(-129.375)), rcy + 129.75 * math.sin(math.radians(-129.375)), rcx, rcy, rot_deg)
            self.assertTrue(_point_in_closed_index(in_px * MIL_TO_MM, in_py * MIL_TO_MM, idx_rot))

            # Backward-compatibility: direct check_pcb_dfm with only outline_segments (no outline_primitives).
            legacy_insp = json.loads(json.dumps(insp))
            legacy_insp["pcb_geometry"].pop("outline_primitives", None)
            legacy_insp["pcb_geometry"].pop("unverified_outline_primitives", None)
            legacy_dfm = check_pcb_dfm(legacy_insp, ORDER_ECO)
            self.assertIn(legacy_dfm["status"], ("PASS", "WARN"))


class TestM1Fix3PouredFillValidation(unittest.TestCase):
    """P0-B: strict `POURED.pourFill` `fill` boolean and `strokeWidth` validation."""

    def test_fill_flag_ten_variants(self) -> None:
        missing = object()
        variants: list[tuple[str, Any, bool]] = [
            ("bool_false", False, False),
            ("bool_true", True, True),
            ("str_false", "false", False),
            ("str_true", "true", False),
            ("dict", {}, False),
            ("list", [], False),
            ("none", None, False),
            ("int_0", 0, False),
            ("int_1", 1, False),
            ("missing_key", missing, False),
        ]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            for label, val, should_pass in variants:
                pf: dict[str, Any] = {"strokeWidth": 0, "path": [[a / 10.0 for a in SIMPLE_RECT]]}
                if val is not missing:
                    pf["fill"] = val
                p = _write_case(
                    td_path,
                    f"flag-{label}",
                    _pour_unpoured(SIMPLE_RECT) + [_rec("POURED", ["POURED", "p"], pourFill=[pf])],
                )
                rep = _audit_ro(p)
                if should_pass:
                    self.assertEqual(rep["exit_code"], 0, label)
                    self.assertEqual(_statuses(rep), "PPPPP", label)
                    self.assertTrue(rep["pcb_dfm"]["geometry_coverage_complete"], label)
                    self.assertEqual(rep["pcb_dfm"]["summary"]["routed_net_count"], 2, label)
                else:
                    self.assertEqual(rep["exit_code"], 2, label)
                    self.assertEqual(_check_map(rep)["DFM-04"]["status"], "FAIL", label)
                    codes = [f["code"] for f in _check_map(rep)["DFM-04"]["findings"]]
                    self.assertIn("POUR_GEOMETRY_UNKNOWN", codes, label)
                    self.assertFalse(rep["pcb_dfm"]["geometry_coverage_complete"], label)
                    self.assertEqual(rep["pcb_dfm"]["summary"]["routed_net_count"], 1, label)

    def test_fill_true_stroke_width_variants(self) -> None:
        missing = object()
        variants: list[tuple[str, Any, bool]] = [
            ("sw_0", 0, True),
            ("sw_none", None, True),
            ("sw_missing", missing, True),
            ("sw_1", 1, False),
            ("sw_str_1", "1", False),
            ("sw_neg_1", -1, False),
            ("sw_oops", "oops", False),
            ("sw_bool_true", True, False),
            ("sw_nan", float("nan"), False),
            ("sw_inf", float("inf"), False),
        ]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            for label, sw, should_pass in variants:
                pf: dict[str, Any] = {"fill": True, "path": [[a / 10.0 for a in SIMPLE_RECT]]}
                if sw is not missing:
                    pf["strokeWidth"] = sw
                p = _write_case(
                    td_path,
                    f"fsw-{label}",
                    _pour_unpoured(SIMPLE_RECT) + [_rec("POURED", ["POURED", "p"], pourFill=[pf])],
                )
                rep = _audit_ro(p)
                if should_pass:
                    self.assertEqual(rep["exit_code"], 0, label)
                    self.assertTrue(rep["pcb_dfm"]["geometry_coverage_complete"], label)
                    self.assertEqual(rep["pcb_dfm"]["summary"]["routed_net_count"], 2, label)
                else:
                    self.assertEqual(rep["exit_code"], 2, label)
                    self.assertFalse(rep["pcb_dfm"]["geometry_coverage_complete"], label)
                    self.assertEqual(rep["pcb_dfm"]["summary"]["routed_net_count"], 1, label)
                    codes = [f["code"] for f in _check_map(rep)["DFM-04"]["findings"]]
                    self.assertIn("POUR_GEOMETRY_UNKNOWN", codes, label)

    def test_fill_false_thermal_spokes_valid_vs_invalid_stroke_width(self) -> None:
        island = [572, 90, 588, 90, 588, 120, 572, 120, 572, 90]
        island_pf = {"fill": True, "strokeWidth": 0, "path": [[a / 10.0 for a in island]]}

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            # Straight valid spoke (PASS), cross-slot spoke (FAIL), bypass spoke (PASS)
            straight_spoke = {"fill": False, "strokeWidth": 1, "path": [["M", 58.0, 10.0, "L", 58.0, 27.0]]}
            p_ok = _write_case(
                td_path,
                "spoke-ok",
                _pour_unpoured(SIMPLE_RECT) + [_rec("POURED", ["POURED", "p"], pourFill=[island_pf, straight_spoke])],
            )
            r_ok = _audit_ro(p_ok)
            self.assertEqual(r_ok["exit_code"], 0)
            self.assertEqual(_statuses(r_ok), "PPPPP")

            p_slot = _write_case(
                td_path,
                "spoke-slot",
                _pour_unpoured(SIMPLE_RECT)
                + [_rec("POURED", ["POURED", "p"], pourFill=[island_pf, straight_spoke])]
                + _slot_outline(565, 155, 595, 215),
            )
            r_slot = _audit_ro(p_slot)
            self.assertEqual(r_slot["exit_code"], 2)
            self.assertEqual(_check_map(r_slot)["DFM-04"]["status"], "FAIL")

            bypass_spoke = {"fill": False, "strokeWidth": 1, "path": [["M", 58.0, 10.0, "L", 52.0, 10.0, "L", 52.0, 27.0, "L", 58.0, 27.0]]}
            p_bypass = _write_case(
                td_path,
                "spoke-bypass",
                _pour_unpoured(SIMPLE_RECT)
                + [_rec("POURED", ["POURED", "p"], pourFill=[island_pf, bypass_spoke])]
                + _slot_outline(565, 155, 595, 215),
            )
            r_bypass = _audit_ro(p_bypass)
            self.assertEqual(r_bypass["exit_code"], 0)
            self.assertEqual(_check_map(r_bypass)["DFM-04"]["status"], "PASS")

            # Invalid strokeWidth values paired with a valid solid island MUST fail closed as unknown.
            for label, bad_sw in (("str_1", "1"), ("neg_1", -1), ("oops", "oops"), ("bool_true", True)):
                bad_spoke = {"fill": False, "strokeWidth": bad_sw, "path": [["M", 58.0, 10.0, "L", 58.0, 27.0]]}
                p_bad = _write_case(
                    td_path,
                    f"spoke-bad-{label}",
                    _pour_unpoured(SIMPLE_RECT) + [_rec("POURED", ["POURED", "p"], pourFill=[island_pf, bad_spoke])],
                )
                r_bad = _audit_ro(p_bad)
                self.assertEqual(r_bad["exit_code"], 2, label)
                self.assertFalse(r_bad["pcb_dfm"]["geometry_coverage_complete"], label)
                self.assertEqual(r_bad["pcb_dfm"]["summary"]["routed_net_count"], 1, label)
                codes = [f["code"] for f in _check_map(r_bad)["DFM-04"]["findings"]]
                self.assertIn("POUR_GEOMETRY_UNKNOWN", codes, label)


class TestM1Fix3Layer11OutlineValidation(unittest.TestCase):
    """P0-C: unified Layer 11 validation, reject degenerate arcs, maintain unverified outline ledger."""

    def test_degenerate_arcs_cannot_close_missing_edge(self) -> None:
        outer3 = _frame_lines([(0, 0), (1968, 0), (1968, 1574), (0, 1574)])[:3]
        bad_arcs: list[tuple[str, str, dict[str, Any]]] = [
            ("arc360", "ARC", {"angle": 360}),
            ("arc_neg360", "ARC", {"angle": -360}),
            ("carc400", "CARC", {"angle": 400}),
            ("arc720", "ARC", {"angle": 720}),
            ("arc0", "ARC", {"angle": 0}),
            ("arc_missing", "ARC", {}),
            ("arc_nan", "ARC", {"angle": float("nan")}),
        ]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            for label, rec_type, extra in bad_arcs:
                left = _rec(rec_type, f"bad_{label}", layerId=11, startX=0, startY=1574, endX=0, endY=0, width=10, **extra)
                p = _write_case(td_path, label, NET_A_LINE, custom_outline=[*outer3, left])
                rep = _audit_ro(p)
                self.assertEqual(rep["exit_code"], 2, label)
                self.assertEqual(_check_map(rep)["DFM-02"]["status"], "FAIL", label)
                self.assertFalse(rep["pcb_dfm"]["geometry_coverage_complete"], label)
                self.assertGreaterEqual(rep["pcb_dfm"]["unverified_geometry"]["unverified_outline_count"], 1, label)
                blocking_codes = [r["code"] for r in rep["gate_decision"]["blocking_reasons"]]
                self.assertIn("PCB_DFM_FAIL", blocking_codes, label)

    def test_corrupt_extra_outline_primitives_warn_review_and_parity(self) -> None:
        outer4 = _frame_lines([(0, 0), (1968, 0), (1968, 1574), (0, 1574)])
        corrupt_cases: list[tuple[str, str, str]] = [
            ("badslot", _rec("LINE", "badslot", layerId=11, startX=565, startY=155, endX=595, width=10), "badslot"),
            ("nanline", _rec("LINE", "nanline", layerId=11, startX=565, startY=155, endX=float("inf"), endY=155, width=10), "nanline"),
            ("badarc", _rec("ARC", "badarc", layerId=11, startX=565, startY=155, endX=595, endY=155, width=10, angle=360), "badarc"),
            ("missarc", _rec("ARC", "missarc", layerId=11, startX=565, startY=155, endX=595, endY=155, width=10), "missarc"),
            ("badrect", _rec("POLY", "badrect", layerId=11, width=10, path=["R", 550, 200, 45, None, 0, 0]), "badrect"),
            ("badcirc", _rec("POLY", "badcirc", layerId=11, width=10, path=["CIRCLE", 500, 500, 0]), "badcirc"),
            ("badcurve", _rec("POLY", "badcurve", layerId=11, width=10, path=[500, 500, "C", 510, 510, 520, 520, 530, 500]), "badcurve"),
            ("polyarc360", _rec("POLY", "polyarc360", layerId=11, width=10, path=[500, 500, "ARC", 360, 600, 500]), "polyarc360"),
            ("polyodd", _rec("POLY", "polyodd", layerId=11, width=10, path=[500, 500, 600]), "polyodd"),
        ]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            order_path = _write_order_json(td_path, "order.json", ORDER_ECO)
            for label, rec_line, expected_id in corrupt_cases:
                p = _write_case(td_path, label, NET_A_LINE, custom_outline=[*outer4, rec_line])
                rep = _audit_ro(p)
                cm = _check_map(rep)
                self.assertEqual(rep["exit_code"], 2, label)
                self.assertEqual(rep["status"], "needs_attention", label)
                self.assertEqual(cm["DFM-02"]["status"], "WARN", label)
                self.assertEqual(cm["DFM-01"]["status"], "WARN", label)
                self.assertIn("OUTLINE_UNVERIFIED_PRIMITIVES", [f["code"] for f in cm["DFM-02"]["findings"]], label)
                self.assertIn("DFM01_UNVERIFIED_OUTLINE_PRIMITIVES", [f["code"] for f in cm["DFM-01"]["findings"]], label)
                self.assertFalse(rep["pcb_dfm"]["geometry_coverage_complete"], label)
                ug = rep["pcb_dfm"]["unverified_geometry"]
                self.assertGreaterEqual(ug["unverified_outline_count"], 1, label)
                self.assertIn(expected_id, [it["id"] for it in ug["items"]], label)
                self.assertIn("unverified_outline_primitives", rep["pcb_dfm"]["uncovered_checks"], label)
                self.assertEqual(rep["gate_decision"]["blocking_reasons"], [], label)
                review_codes = [r["code"] for r in rep["gate_decision"]["review_reasons"]]
                self.assertIn("DFM_OUTLINE_PRIMITIVES_UNVERIFIED", review_codes, label)
                # Ensure agent_actions maps to P2_DFM_WARN (never P0_BLOCKER) with requires_native_drc=True
                relevant_actions = [
                    a for a in rep["agent_actions"]
                    if a["rule_code"] in ("OUTLINE_UNVERIFIED_PRIMITIVES", "DFM01_UNVERIFIED_OUTLINE_PRIMITIVES")
                ]
                self.assertEqual(len(relevant_actions), 2, label)
                for act in relevant_actions:
                    self.assertEqual(act["priority"], "P2_DFM_WARN", label)
                    self.assertTrue(act["untrusted_data"].get("requires_native_drc"), label)

            # Three-entry parity on `skip` (badslot) and `badrect` (POLY R null)
            for label, rec_line in (
                ("parity-skip", _rec("LINE", "badslot", layerId=11, startX=565, startY=155, endX=595, width=10)),
                ("parity-badrect", _rec("POLY", "badrect", layerId=11, width=10, path=["R", 550, 200, 45, None, 0, 0])),
            ):
                p = _write_case(td_path, label, NET_A_LINE, custom_outline=[*outer4, rec_line])
                _assert_three_entry_parity(p, order_path, ORDER_ECO, expected_exit=2)


class TestM1Fix3ArcAnalyticExtrema(unittest.TestCase):
    """P1-D: exact analytic 0/90/180/270-degree bounding-box extrema for arc outlines."""

    def test_codex_r2_semicircle_caps_match_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            for idx, (h_mil, exp_coupon) in enumerate(
                (
                    (393.71, "eligible"),
                    (393.882, "eligible"),
                    (3937.0236, "ineligible"),
                )
            ):
                y = h_mil - 45.0
                outline = _frame_lines([(0, 0), (1968, 0), (1968, y), (1045, y), (955, y), (0, y)])
                outline[3] = _rec("ARC", "cap", layerId=11, startX=1045, startY=y, endX=955, endY=y, width=10, angle=180)
                p = _write_case(td_path, f"cap-{idx}", NET_A_LINE, custom_outline=outline)
                rep = _audit_ro(p)
                expected_h_mm = h_mil * MIL_TO_MM
                self.assertAlmostEqual(rep["inspection"]["geometry"]["raw_height_mm"], expected_h_mm, places=9)
                self.assertEqual(rep["exit_code"], 0)
                self.assertEqual(rep["fab_gates"]["free_pcb_coupon_2026"]["status"], exp_coupon)

                rep_ov_exact = _audit_ro(p, dict(ORDER_ECO, override_height_mm=rep["inspection"]["geometry"]["raw_height_mm"]))
                self.assertEqual(rep["fab_gates"], rep_ov_exact["fab_gates"])
                rep_ov_round = _audit_ro(p, dict(ORDER_ECO, override_height_mm=round(expected_h_mm, 8)))
                self.assertEqual(rep["fab_gates"]["free_pcb_coupon_2026"], rep_ov_round["fab_gates"]["free_pcb_coupon_2026"])
                self.assertEqual(rep["fab_gates"]["economic_smt_2026"], rep_ov_round["fab_gates"]["economic_smt_2026"])
                self.assertEqual(rep["fab_gates"]["fab_manufacturability"], rep_ov_round["fab_gates"]["fab_manufacturability"])
                self.assertEqual(rep["fab_gates"]["gate_decision"], rep_ov_round["fab_gates"]["gate_decision"])

    def test_cw_major_cardinal_extrema_and_rotated_rounded_rect(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            # 1. CW 180-deg top lobe (955, y) -> (1045, y), angle = -180 => top at y + 45
            h_mil = 393.71
            y_top = h_mil - 45.0
            o_cw = _frame_lines([(0, 0), (1968, 0), (1968, y_top), (955, y_top), (1045, y_top), (0, y_top)])
            o_cw[3] = _rec("ARC", "cw_top", layerId=11, startX=955, startY=y_top, endX=1045, endY=y_top, width=10, angle=-180)
            p_cw = _write_case(td_path, "cw-top", NET_A_LINE, custom_outline=o_cw)
            self.assertAlmostEqual(inspect_eprj3(p_cw)["geometry"]["raw_height_mm"], h_mil * MIL_TO_MM, places=9)

            # 2. Major arcs (+270 and -270) covering 0/90/270 cardinal extrema
            # Chord (0, 0) -> (0, 100), angle=+270: center (50, 50), r=50*sqrt(2), spans 225 -> 135 deg CCW.
            r_maj = 50.0 * math.sqrt(2.0)
            p_maj_ccw = _write_case(
                td_path,
                "major-ccw",
                NET_A_LINE,
                custom_outline=[
                    _rec("ARC", "maj", layerId=11, startX=0, startY=0, endX=0, endY=100, width=10, angle=270),
                    gf._track("cl", 11, 0, 100, 0, 0, 10, ""),
                ],
            )
            g_maj = inspect_eprj3(p_maj_ccw)["geometry"]
            # x: [0, 50+r] => 50+r; y: [50-r, 50+r] => 2*r
            self.assertAlmostEqual(g_maj["raw_width_mm"], (50.0 + r_maj) * MIL_TO_MM, places=9)
            self.assertAlmostEqual(g_maj["raw_height_mm"], (2.0 * r_maj) * MIL_TO_MM, places=9)

            p_maj_cw = _write_case(
                td_path,
                "major-cw",
                NET_A_LINE,
                custom_outline=[
                    _rec("ARC", "majcw", layerId=11, startX=0, startY=100, endX=0, endY=0, width=10, angle=-270),
                    gf._track("cl", 11, 0, 0, 0, 100, 10, ""),
                ],
            )
            g_maj_cw = inspect_eprj3(p_maj_cw)["geometry"]
            self.assertAlmostEqual(g_maj_cw["raw_width_mm"], (50.0 + r_maj) * MIL_TO_MM, places=9)
            self.assertAlmostEqual(g_maj_cw["raw_height_mm"], (2.0 * r_maj) * MIL_TO_MM, places=9)

            # 3. Right (0 deg), left (180 deg), bottom (270 deg) protruding lobes
            x_r = 1000.0
            o_lobe_r = [
                gf._track("b", 11, 0, 0, x_r, 0, 10, ""),
                _rec("ARC", "rl", layerId=11, startX=x_r, startY=0, endX=x_r, endY=100, width=10, angle=180),
                gf._track("t", 11, x_r, 100, 0, 100, 10, ""),
                _rec("ARC", "ll", layerId=11, startX=0, startY=100, endX=0, endY=0, width=10, angle=180),
            ]
            p_lr = _write_case(td_path, "lobe-lr", NET_A_LINE, custom_outline=o_lobe_r)
            self.assertAlmostEqual(inspect_eprj3(p_lr)["geometry"]["raw_width_mm"], 1100.0 * MIL_TO_MM, places=9)

            o_lobe_b = [
                _rec("ARC", "bl", layerId=11, startX=0, startY=0, endX=100, endY=0, width=10, angle=180),
                gf._track("r", 11, 100, 0, 100, 400, 10, ""),
                gf._track("t", 11, 100, 400, 0, 400, 10, ""),
                gf._track("l", 11, 0, 400, 0, 0, 10, ""),
            ]
            p_lb = _write_case(td_path, "lobe-b", NET_A_LINE, custom_outline=o_lobe_b)
            self.assertAlmostEqual(inspect_eprj3(p_lb)["geometry"]["raw_height_mm"], 450.0 * MIL_TO_MM, places=9)

            # 4. Rotated rounded rectangle (rot=30, radius=100)
            rot_r_outline = [_rec("POLY", "rr30", layerId=11, width=10, path=["R", 0, 1200, 2000, 1200, 30, 100])]
            p_rr30 = _write_case(td_path, "rot-r30", NET_A_LINE, custom_outline=rot_r_outline)
            g_rr30 = inspect_eprj3(p_rr30)["geometry"]
            exp_w_mil, exp_h_mil = _rounded_rect_exact_extents_mil(0, 1200, 2000, 1200, 30, 100)
            self.assertAlmostEqual(g_rr30["raw_width_mm"], exp_w_mil * MIL_TO_MM, places=9)
            self.assertAlmostEqual(g_rr30["raw_height_mm"], exp_h_mil * MIL_TO_MM, places=9)

            # 5. Control: unrounded rectangle 9.9999 mm (393.6969 mil) still blocked as unmanufacturable.
            h_tiny = 393.6969
            o_tiny = [_rec("POLY", "tiny", layerId=11, width=10, path=["R", 0, h_tiny, 1968, h_tiny, 0, 0])]
            p_tiny = _write_case(td_path, "rect-99999", NET_A_LINE, custom_outline=o_tiny)
            r_tiny = _audit_ro(p_tiny)
            self.assertEqual(r_tiny["exit_code"], 2)
            self.assertEqual(r_tiny["fab_gates"]["fab_manufacturability"]["manufacturable"], "ineligible")


if __name__ == "__main__":
    unittest.main()

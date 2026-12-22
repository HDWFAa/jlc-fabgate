"""Unit tests for Stage 2: 2026 PCB free-coupon & Economic SMT gates + offline catalog snapshot."""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from jlc_fabgate.catalog import OfflineCatalog
from jlc_fabgate.rules import check_fab_gates


def _board(
    w: float = 50.0,
    h: float = 40.0,
    thickness: float = 1.6,
    layers: int = 2,
    effective_layers: int | None = None,
    sides: str = "top",
    tiny: list | None = None,
    fine_ic: float | None = None,
    bga_pitch: float | None = None,
    bga_pad: float | None = None,
    drill_density: float = 50000.0,
    min_trace_mil: float = 6.0,
    panelize_on: bool = False,
) -> dict:
    eff = layers if effective_layers is None else effective_layers
    empty = [{"layer_name": f"Inner{i}"} for i in range(max(0, layers - eff))]
    bga_list = [{"designator": "U_BGA", "min_pitch_mm": bga_pitch, "min_pad_mm": bga_pad}] if bga_pad or bga_pitch else []
    fine_list = [{"designator": "U_FP", "min_pitch_mm": fine_ic}] if fine_ic else []
    return {
        "geometry": {"width_mm": w, "height_mm": h, "thickness_mm": thickness},
        "layers": {
            "declared_copper_count": layers,
            "effective_copper_count": eff,
            "empty_copper_layers": empty,
        },
        "assembly": {
            "mounting_sides": sides,
            "top_smd_count": 10 if sides in ("top", "both") else 0,
            "bottom_smd_count": 5 if sides in ("bottom", "both") else 0,
            "panelize_enabled": panelize_on,
        },
        "process_features": {
            "tiny_packages": tiny or [],
            "fine_pitch_ics": fine_list,
            "bga_components": bga_list,
            "min_ic_pitch_mm": fine_ic,
            "min_bga_pitch_mm": bga_pitch,
            "min_bga_pad_mm": bga_pad,
            "drill_density_per_m2": drill_density,
            "min_trace_width_mil": min_trace_mil,
        },
    }


class FabGatesBoundaryTest(unittest.TestCase):
    def test_dimension_exact_boundaries(self):
        # 9.99 -> blocked; 10.00 -> ok; 100.00 -> ok; 100.01 -> blocked
        r_999 = check_fab_gates(_board(w=9.99, h=50.0))
        self.assertEqual(r_999["free_pcb_coupon_2026"]["status"], "ineligible")
        self.assertEqual(r_999["economic_smt_2026"]["status"], "ineligible")

        r_10 = check_fab_gates(_board(w=10.0, h=50.0))
        self.assertEqual(r_10["free_pcb_coupon_2026"]["status"], "eligible")
        self.assertEqual(r_10["economic_smt_2026"]["status"], "eligible")

        r_100 = check_fab_gates(_board(w=100.0, h=100.0))
        self.assertEqual(r_100["free_pcb_coupon_2026"]["status"], "eligible")
        self.assertIsNone(r_100["small_board_panel_coupling"])

        r_10001 = check_fab_gates(_board(w=100.01, h=50.0))
        self.assertEqual(r_10001["free_pcb_coupon_2026"]["status"], "ineligible")
        # Manufacturable & economic SMT still eligible!
        self.assertEqual(r_10001["economic_smt_2026"]["status"], "eligible")
        self.assertEqual(r_10001["fab_manufacturability"]["manufacturable"], "eligible")

    def test_69_99_vs_70_small_board_coupling(self):
        # 69.99 x 70 with double-sided SMT triggers small-board panelization coupling trap
        r_69 = check_fab_gates(_board(w=69.99, h=70.0, sides="both"))
        self.assertEqual(r_69["economic_smt_2026"]["status"], "ineligible")
        self.assertIsNotNone(r_69["small_board_panel_coupling"])
        self.assertEqual(r_69["small_board_panel_coupling"]["severity"], "error")

        # 70.0 x 70.0 does NOT trigger small-board coupling
        r_70 = check_fab_gates(_board(w=70.0, h=70.0, sides="both"))
        self.assertEqual(r_70["economic_smt_2026"]["status"], "ineligible")
        self.assertIsNone(r_70["small_board_panel_coupling"])

    def test_four_layer_thickness_and_soldermask_rules(self):
        # 2L allows black 1.2 mm
        r_2l = check_fab_gates(_board(layers=2, thickness=1.2), {"soldermask_color": "black"})
        self.assertEqual(r_2l["free_pcb_coupon_2026"]["status"], "eligible")

        # 4L requires 1.6 mm green
        r_4l_ok = check_fab_gates(_board(layers=4, thickness=1.6), {"soldermask_color": "green"})
        self.assertEqual(r_4l_ok["free_pcb_coupon_2026"]["status"], "eligible")

        r_4l_bad = check_fab_gates(_board(layers=4, thickness=1.2), {"soldermask_color": "black"})
        codes = {f["code"] for f in r_4l_bad["free_pcb_coupon_2026"]["findings"]}
        self.assertIn("THICKNESS_NOT_FREE_4_6L", codes)
        self.assertIn("SOLDERMASK_NOT_GREEN_4_6L", codes)

    def test_bga_forced_enig_breaks_osp_coupon_and_gold_area(self):
        r_osp = check_fab_gates(
            _board(layers=4, bga_pad=0.25, bga_pitch=0.45),
            {"surface_finish": "OSP", "enig_area_pct": 15.0},
        )
        codes = {f["code"] for f in r_osp["free_pcb_coupon_2026"]["findings"]}
        self.assertIn("BGA_FORCED_ENIG_CONFLICT", codes)
        self.assertEqual(r_osp["evaluated_params"]["effective_surface_finish"], "ENIG")

        # ENIG area > 20% loses free coupon, > 30% triggers paid surcharge
        r_enig_32 = check_fab_gates(_board(layers=4), {"surface_finish": "ENIG", "enig_area_pct": 32.0})
        self.assertEqual(r_enig_32["free_pcb_coupon_2026"]["status"], "ineligible")
        sur_codes = {s["code"] for s in r_enig_32["hidden_surcharges"]}
        self.assertIn("ENIG_AREA_SURCHARGE_GT_30PCT", sur_codes)

    def test_0201_fine_pitch_and_customer_vs_factory_panel(self):
        r_0201 = check_fab_gates(_board(tiny=[{"designator": "R99", "package": "0201"}]))
        self.assertEqual(r_0201["economic_smt_2026"]["status"], "ineligible")
        self.assertEqual(r_0201["free_pcb_coupon_2026"]["status"], "eligible")  # Separated!

        r_fp = check_fab_gates(_board(fine_ic=0.35))
        self.assertEqual(r_fp["economic_smt_2026"]["status"], "ineligible")

        r_cust_panel = check_fab_gates(_board(), {"customer_panelize": True})
        self.assertEqual(r_cust_panel["free_pcb_coupon_2026"]["status"], "ineligible")

        r_fact_panel = check_fab_gates(_board(), {"customer_panelize": False, "factory_internal_panel": True})
        self.assertEqual(r_fact_panel["free_pcb_coupon_2026"]["status"], "eligible")

    def test_hidden_surcharges(self):
        r = check_fab_gates(_board(layers=4, drill_density=165000.0, min_trace_mil=3.2))
        codes = {s["code"] for s in r["hidden_surcharges"]}
        self.assertIn("HIGH_DRILL_DENSITY", codes)
        self.assertIn("MULTILAYER_FINE_TRACE_LT_3_5MIL", codes)

    def test_v41_1l_soldermask_and_enig_and_2l_mixed_color(self):
        # 1L red soldermask -> blocked
        r_1l_red = check_fab_gates(_board(layers=1, thickness=1.6), {"soldermask_color": "red", "surface_finish": "OSP"})
        self.assertEqual(r_1l_red["free_pcb_coupon_2026"]["status"], "ineligible")
        self.assertIn("SOLDERMASK_NOT_GREEN_1L", {f["code"] for f in r_1l_red["free_pcb_coupon_2026"]["findings"]})

        # 1L green OSP -> eligible
        r_1l_ok = check_fab_gates(_board(layers=1, thickness=1.6), {"soldermask_color": "green", "surface_finish": "OSP"})
        self.assertEqual(r_1l_ok["free_pcb_coupon_2026"]["status"], "eligible")

        # 1L ENIG -> blocked (ENIG_NOT_FREE_1L), manufacturable still eligible
        r_1l_enig = check_fab_gates(_board(layers=1, thickness=1.6), {"surface_finish": "ENIG", "enig_area_pct": 10.0})
        self.assertEqual(r_1l_enig["free_pcb_coupon_2026"]["status"], "ineligible")
        self.assertIn("ENIG_NOT_FREE_1L", {f["code"] for f in r_1l_enig["free_pcb_coupon_2026"]["findings"]})
        self.assertEqual(r_1l_enig["fab_manufacturability"]["manufacturable"], "eligible")

        # 2L mixed color purple + OSP -> eligible; 2L ENIG -> eligible with no-exam info
        r_2l_purple = check_fab_gates(_board(layers=2, thickness=1.0), {"soldermask_color": "purple", "surface_finish": "OSP"})
        self.assertEqual(r_2l_purple["free_pcb_coupon_2026"]["status"], "eligible")

        r_2l_enig = check_fab_gates(_board(layers=2, thickness=1.6), {"surface_finish": "ENIG", "enig_area_pct": 15.0})
        self.assertEqual(r_2l_enig["free_pcb_coupon_2026"]["status"], "eligible")
        self.assertIn("ENIG_1_4L_NO_EXAM_REQUIRED", {f["code"] for f in r_2l_enig["free_pcb_coupon_2026"]["findings"]})

    def test_v41_hasl_cancelled_osp_allowed_and_6l_policy(self):
        for finish in ("HASL", "LEAD_FREE_HASL"):
            r = check_fab_gates(_board(layers=2), {"surface_finish": finish})
            self.assertEqual(r["free_pcb_coupon_2026"]["status"], "ineligible")
            self.assertIn("HASL_FREE_COUPON_CANCELLED", {f["code"] for f in r["free_pcb_coupon_2026"]["findings"]})
            self.assertEqual(r["fab_manufacturability"]["manufacturable"], "eligible")
            self.assertEqual(r["economic_smt_2026"]["status"], "eligible")

        r_osp = check_fab_gates(_board(layers=2), {"surface_finish": "OSP"})
        self.assertEqual(r_osp["free_pcb_coupon_2026"]["status"], "eligible")

        r_6l = check_fab_gates(_board(layers=6, thickness=1.6), {"soldermask_color": "green", "surface_finish": "ENIG", "enig_area_pct": 15.0})
        self.assertEqual(r_6l["free_pcb_coupon_2026"]["status"], "eligible")
        self.assertIn("LAYER_6_NO_PHOTO_REQUIRED", {f["code"] for f in r_6l["free_pcb_coupon_2026"]["findings"]})

    def test_v41_special_process_and_new_hidden_surcharges(self):
        for flag in ("moisture_sensitive", "low_mid_temp_reflow", "sink_board", "clip_board"):
            r_sp = check_fab_gates(_board(layers=2), {flag: True})
            self.assertEqual(r_sp["economic_smt_2026"]["status"], "ineligible")
            self.assertIn("ECO_SPECIAL_PROCESS_UNSUPPORTED", {f["code"] for f in r_sp["economic_smt_2026"]["findings"]})

        # 10-layer < 3.5 mil -> +30% surcharge code (not 4-8L 20% code)
        r_10l = check_fab_gates(_board(layers=10, min_trace_mil=3.2))
        s10 = {s["code"] for s in r_10l["hidden_surcharges"]}
        self.assertIn("MULTILAYER_10P_FINE_TRACE_LT_3_5MIL", s10)
        self.assertNotIn("MULTILAYER_FINE_TRACE_LT_3_5MIL", s10)

        # >= 600 mm oversize + flying probe >= 8000 + slot milling >= 80
        r_big = check_fab_gates(
            _board(w=600.0, h=100.0, layers=2),
            {"flying_probe_test_points": 8000, "slot_milling_0_8_1_0_m_per_m2": 80.0},
        )
        sb = {s["code"] for s in r_big["hidden_surcharges"]}
        self.assertIn("OVERSIZE_BOARD_GE_600MM", sb)
        self.assertIn("FLYING_PROBE_GE_8000_PTS", sb)
        self.assertIn("HIGH_SLOT_MILLING_DENSITY", sb)

        # < 15 mm micro vcut + qty != 5 and max_side <= 30 mm
        r_tiny = check_fab_gates(_board(w=14.9, h=29.0, layers=2), {"pcb_quantity": 20})
        st = {s["code"] for s in r_tiny["hidden_surcharges"]}
        self.assertIn("MICRO_VCUT_LT_15MM", st)
        self.assertIn("SMALL_BOARD_SINGLE_SHIP_LE_30MM", st)

        # ENIG > 30% surcharge includes paid reference metadata
        r_enig = check_fab_gates(_board(layers=2), {"surface_finish": "ENIG", "enig_area_pct": 35.0})
        enig_sur = next(s for s in r_enig["hidden_surcharges"] if s["code"] == "ENIG_AREA_SURCHARGE_GT_30PCT")
        self.assertIsNotNone(enig_sur["evidence"]["paid_reference"])
        self.assertIn("140元/㎡", enig_sur["message"])

    def test_v41_legacy_layer_1_2_rules_fallback(self):
        import json, tempfile
        legacy_rules = {
            "version": "legacy-test",
            "verified_date": "2026-01-01",
            "region": "CN",
            "disclaimer": "test",
            "pcb_free_coupon_2026": {
                "allowed_copper_layers": [1, 2, 4, 6],
                "min_side_mm": 10.0,
                "max_side_mm": 100.0,
                "layer_1_2": {"allowed_thickness_mm": [1.6], "allowed_soldermask": ["green", "red"]},
                "layer_4_6": {"allowed_thickness_mm": [1.6], "allowed_soldermask": ["green"]},
                "free_quantity": 5,
                "bga_forced_enig_max_pad_mm": 0.25,
                "enig_free_max_area_pct": 20.0,
            },
            "smt_economic_2026": {
                "min_side_mm": 10.0,
                "allowed_thickness_mm": [1.6],
                "min_ic_pitch_mm": 0.35,
                "min_bga_pitch_mm": 0.4,
                "supported_soldermask": ["green", "red"],
                "supported_surface_finish": ["OSP", "ENIG"],
                "standard_smt_min_side_mm": 70.0,
            },
            "hidden_surcharges_2026": {
                "max_drill_density_per_m2": 150000,
                "multilayer_min_trace_width_mil": 3.5,
                "multilayer_fine_trace_surcharge_pct": 20,
                "multilayer_surcharge_layers": [4, 6, 8],
                "enig_area_surcharge_pct_threshold": 30.0,
            },
        }
        with tempfile.TemporaryDirectory() as td:
            rp = Path(td) / "legacy.json"
            rp.write_text(json.dumps(legacy_rules), encoding="utf-8")
            r = check_fab_gates(_board(layers=1, thickness=1.6), {"soldermask_color": "red"}, rules_path=rp)
            self.assertEqual(r["free_pcb_coupon_2026"]["status"], "eligible")
            self.assertEqual(r["rules_version"], "legacy-test")


class CatalogSnapshotTest(unittest.TestCase):
    def test_metadata_and_non_downgrade_matching(self):
        with OfflineCatalog() as cat:
            meta = cat.metadata()
            self.assertIn("built_at", meta)
            self.assertIn("source_sha256", meta)
            self.assertGreaterEqual(int(meta["part_count"]), 300)
            self.assertLess(cat.db_path.stat().st_size, 500 * 1024)

            # Extended YAGEO 10k 0402 1% (C60490) -> Basic UNI-ROYAL 10k 0402 1% (C25744)
            orig = cat.get_part("C60490")
            self.assertEqual(orig["library"], "extended")
            cands = cat.find_basic_rc_candidates(orig)
            self.assertTrue(any(c["lcsc"] == "C25744" for c in cands))

            # High-precision 0.1% resistor (C412944) MUST NOT downgrade to 1% Basic C25744!
            prec = cat.get_part("C412944")
            self.assertEqual(cat.find_basic_rc_candidates(prec), [])

            # Murata 100nF 50V X7R (C77020) MUST NOT downgrade to 16V C1525; only 50V Basic C307331 allowed!
            cap50 = cat.get_part("C77020")
            cap_cands = cat.find_basic_rc_candidates(cap50)
            self.assertEqual([c["lcsc"] for c in cap_cands], ["C307331"])

            # Tantalum caps (C7198 extended & C7171 corrected basic) MUST NOT match MLCC Basic cap
            for tant_lcsc in ("C7198", "C7171"):
                tant = cat.get_part(tant_lcsc)
                self.assertEqual(tant["cap_type"], "TANTALUM")
                self.assertEqual(cat.find_basic_rc_candidates(tant), [])

            # v4.2 Muse v2 domestic catalog expansion (488 -> 1,424, zero conflicts)
            self.assertEqual(int(meta["part_count"]), 1424)
            self.assertEqual(int(meta["basic_count"]), 353)
            self.assertEqual(int(meta["extended_count"]), 1071)
            self.assertEqual(cat.get_part("C82942")["library"], "extended")
            self.assertEqual(cat.get_part("C7171")["library"], "basic")
            self.assertEqual(cat.get_part("C7171")["mpn"], "TAJA106K016RNJ")
            self.assertEqual(cat.get_part("C96446")["library"], "basic")
            self.assertEqual(cat.get_part("C13585")["library"], "basic")
            self.assertEqual(cat.get_part("C720477")["library"], "basic")
            self.assertIn("XL2EL89CSI-111YLC-12M", cat.get_part("C9002")["description"])

    def test_free_coupon_surface_finish_whitelist(self):
        from jlc_fabgate.audit import audit_board

        proj = ROOT / "fixtures" / "fixture1_small_2layer"
        cases = [
            ("OSP", {}, "eligible", 0, None),
            ("ENIG", {"enig_area_pct": 10.0}, "eligible", 0, None),
            ("HASL", {}, "ineligible", 0, "HASL_FREE_COUPON_CANCELLED"),
            ("IMMERSION_SILVER", {}, "ineligible", 0, "SURFACE_FINISH_NOT_FREE_COUPON"),
            ("OSPP", {}, "needs_review", 2, "SURFACE_FINISH_UNKNOWN"),
        ]
        for finish, extra, exp_status, exp_exit, exp_code in cases:
            with self.subTest(finish=finish):
                res = audit_board(proj, order_config={"surface_finish": finish, "full_reel_coupon_k": 0, **extra})
                gate = res["fab_gates"]["free_pcb_coupon_2026"]
                self.assertEqual(gate["status"], exp_status, f"{finish}: {gate}")
                self.assertEqual(res["exit_code"], exp_exit, f"{finish}: {res['exit_code']}")
                if exp_code:
                    self.assertIn(exp_code, {f["code"] for f in gate["findings"]}, finish)
                coupling = res["fab_gates"]["small_board_panel_coupling"]
                manuf = res["fab_gates"]["fab_manufacturability"]
                notes_text = " ".join(manuf["notes"])
                if finish == "OSP":
                    self.assertEqual(res["fab_gates"]["economic_smt_2026"]["status"], "eligible")
                    self.assertEqual(manuf["recommended_smt_tier"], "economic")
                    self.assertEqual(coupling["severity"], "info")
                    self.assertNotIn("经济型与标准型 SMT 产线均可生产", notes_text)
                    self.assertNotIn("均可生产", notes_text)
                    self.assertIn("满足已核验的经济型 SMT 规则", notes_text)
                    self.assertIn("拼板", notes_text)
                    self.assertTrue(res["requires_native_drc"])
                    self.assertTrue(res["uncovered_checks"])
                elif finish == "OSPP":
                    self.assertEqual(res["fab_gates"]["economic_smt_2026"]["status"], "needs_review")
                    self.assertEqual(manuf["manufacturable"], "needs_review")
                    self.assertEqual(manuf["recommended_smt_tier"], "needs_review")
                    self.assertEqual(coupling["severity"], "warning")
                    self.assertNotIn("满足经济型", coupling["message"])
                    self.assertNotIn("已满足", coupling["message"])
                    self.assertNotIn("无需拼板", coupling["message"])
                    self.assertIn("尚未确认", coupling["message"])
                    self.assertIn("核实", coupling["message"])

    def test_p1_01_surface_finish_null_empty_whitespace_and_bga_forced_enig(self):
        from jlc_fabgate.audit import audit_board

        proj = ROOT / "fixtures" / "fixture1_small_2layer"
        # Explicit null, "", whitespace must all yield SURFACE_FINISH_UNKNOWN -> needs_review & exit 2 (never default OSP!).
        for bad_finish in (None, "", "   "):
            with self.subTest(surface_finish=bad_finish):
                res = audit_board(proj, order_config={"surface_finish": bad_finish, "full_reel_coupon_k": 0})
                gate = res["fab_gates"]["free_pcb_coupon_2026"]
                self.assertEqual(gate["status"], "needs_review")
                self.assertIn("SURFACE_FINISH_UNKNOWN", {f["code"] for f in gate["findings"]})
                self.assertEqual(res["exit_code"], 2)
                self.assertEqual(res["fab_gates"]["fab_manufacturability"]["manufacturable"], "needs_review")
                self.assertEqual(res["fab_gates"]["fab_manufacturability"]["recommended_smt_tier"], "needs_review")
                self.assertEqual(res["fab_gates"]["economic_smt_2026"]["status"], "needs_review")
                coupling = res["fab_gates"]["small_board_panel_coupling"]
                self.assertIsNotNone(coupling)
                self.assertEqual(coupling["severity"], "warning")
                self.assertNotIn("满足经济型", coupling["message"])
                self.assertNotIn("已满足", coupling["message"])
                self.assertNotIn("无需拼板", coupling["message"])
                self.assertIn("尚未确认", coupling["message"])
                self.assertIn("核实", coupling["message"])
                self.assertIsNone(res["bom_cost"]["summary"]["eco_eligible"])

        # Omitting surface_finish still defaults to OSP -> eligible & exit 0.
        r_omit = audit_board(proj, order_config={"full_reel_coupon_k": 0})
        self.assertEqual(r_omit["fab_gates"]["evaluated_params"]["surface_finish_source"], "default_omitted_OSP")
        self.assertEqual(r_omit["fab_gates"]["free_pcb_coupon_2026"]["status"], "eligible")
        self.assertEqual(r_omit["exit_code"], 0)

        # OSPP + BGA forced ENIG + enig_area_pct=10 MUST NOT become eligible/0!
        r_ospp_bga = audit_board(
            proj,
            order_config={"surface_finish": "OSPP", "min_bga_pad_mm": 0.25, "enig_area_pct": 10.0, "full_reel_coupon_k": 0},
        )
        codes = {f["code"] for f in r_ospp_bga["fab_gates"]["free_pcb_coupon_2026"]["findings"]}
        self.assertIn("SURFACE_FINISH_UNKNOWN", codes)
        self.assertIn("BGA_FORCED_ENIG_REQUIRES_CONFIRMATION", codes)
        self.assertEqual(r_ospp_bga["fab_gates"]["free_pcb_coupon_2026"]["status"], "needs_review")
        self.assertEqual(r_ospp_bga["exit_code"], 2)

        # IMMERSION_SILVER + BGA forced ENIG MUST preserve unsupported finish error (never become eligible/0!).
        r_ag_bga = audit_board(
            proj,
            order_config={
                "surface_finish": "IMMERSION_SILVER",
                "min_bga_pad_mm": 0.25,
                "enig_area_pct": 10.0,
                "full_reel_coupon_k": 0,
            },
        )
        ag_codes = {f["code"] for f in r_ag_bga["fab_gates"]["free_pcb_coupon_2026"]["findings"]}
        self.assertIn("SURFACE_FINISH_NOT_FREE_COUPON", ag_codes)
        self.assertIn("BGA_FORCED_ENIG_CONFLICT", ag_codes)
        self.assertEqual(r_ag_bga["fab_gates"]["free_pcb_coupon_2026"]["status"], "ineligible")

        # OSPP + pcb_quantity=6 MUST NOT swallow SURFACE_FINISH_UNKNOWN into exit 0!
        r_ospp_q6 = audit_board(proj, order_config={"surface_finish": "OSPP", "pcb_quantity": 6, "full_reel_coupon_k": 0})
        q6_gate = r_ospp_q6["fab_gates"]["free_pcb_coupon_2026"]
        q6_codes = {f["code"] for f in q6_gate["findings"]}
        self.assertIn("QUANTITY_NOT_5", q6_codes)
        self.assertIn("SURFACE_FINISH_UNKNOWN", q6_codes)
        self.assertEqual(q6_gate["status"], "ineligible")
        self.assertGreater(q6_gate["review_count"], 0)
        self.assertEqual(r_ospp_q6["exit_code"], 2)

    def test_p1_02_three_state_manufacturable_and_70mm_conflict_notice(self):
        from jlc_fabgate.audit import audit_board, render_audit_markdown

        # thickness_mm=None -> manufacturable="needs_review", recommended_smt_tier="needs_review", eco_eligible=None
        proj = ROOT / "fixtures" / "fixture1_small_2layer"
        res_t_null = audit_board(proj, order_config={"thickness_mm": None, "full_reel_coupon_k": 0})
        self.assertEqual(res_t_null["fab_gates"]["fab_manufacturability"]["manufacturable"], "needs_review")
        self.assertEqual(res_t_null["fab_gates"]["fab_manufacturability"]["recommended_smt_tier"], "needs_review")
        self.assertIsNone(res_t_null["bom_cost"]["summary"]["eco_eligible"])
        self.assertEqual(res_t_null["bom_cost"]["summary"]["cross_tier_recommendation"], "unknown")
        self.assertIsNone(res_t_null["bom_cost"]["summary"]["total_safe_saving_fen"])
        self.assertEqual(res_t_null["exit_code"], 2)
        self.assertIn("待人工确认", render_audit_markdown(res_t_null))

        # side < 10 mm -> manufacturable="ineligible"
        r_small = check_fab_gates(_board(w=9.5, h=50.0))
        self.assertEqual(r_small["fab_manufacturability"]["manufacturable"], "ineligible")
        self.assertEqual(r_small["fab_manufacturability"]["recommended_smt_tier"], "needs_panelization")

        # 70 mm operator conflict explicitly surfaced (warning when forced to standard SMT)
        r_70_std = check_fab_gates(_board(w=70.0, h=70.0, sides="both"))
        notice = r_70_std["standard_smt_70mm_boundary_notice"]
        self.assertIsNotNone(notice)
        self.assertTrue(notice["hit_exact_boundary"])
        self.assertEqual(notice["operator_conflict"], [">", "≥"])
        f70 = next(f for f in r_70_std["economic_smt_2026"]["findings"] if f["code"] == "STANDARD_SMT_70MM_BOUNDARY_CONFLICT")
        self.assertEqual(f70["severity"], "warning")

    def test_fg01_fg02_small_board_coupling_and_70mm_manuf_notes(self):
        # Case 1: 50x40 mm + OSP -> eligible economic, info coupling, conditional standard note
        r_eco = check_fab_gates(_board(w=50.0, h=40.0), {"surface_finish": "OSP"})
        self.assertEqual(r_eco["economic_smt_2026"]["status"], "eligible")
        self.assertEqual(r_eco["fab_manufacturability"]["recommended_smt_tier"], "economic")
        self.assertEqual(r_eco["small_board_panel_coupling"]["severity"], "info")
        self.assertIn("无需拼板", r_eco["small_board_panel_coupling"]["message"])
        notes_eco = " ".join(r_eco["fab_manufacturability"]["notes"])
        self.assertNotIn("经济型与标准型 SMT 产线均可生产", notes_eco)
        self.assertNotIn("均可生产", notes_eco)
        self.assertIn("满足已核验的经济型 SMT 规则", notes_eco)
        self.assertIn("小于标准型 SMT 最小边长", notes_eco)
        self.assertIn("拼板", notes_eco)

        # Case 2: 50x40 mm + unknown surface_finish or missing thickness -> warning fail-closed
        for label, brd, order in [
            ("OSPP", _board(w=50.0, h=40.0), {"surface_finish": "OSPP"}),
            ("None", _board(w=50.0, h=40.0), {"surface_finish": None}),
            ("empty", _board(w=50.0, h=40.0), {"surface_finish": ""}),
            ("spaces", _board(w=50.0, h=40.0), {"surface_finish": "   "}),
            ("thickness_none", _board(w=50.0, h=40.0, thickness=None), {"surface_finish": "OSP"}),
        ]:
            with self.subTest(case=label):
                r_rev = check_fab_gates(brd, order)
                self.assertEqual(r_rev["economic_smt_2026"]["status"], "needs_review")
                self.assertEqual(r_rev["fab_manufacturability"]["manufacturable"], "needs_review")
                self.assertEqual(r_rev["fab_manufacturability"]["recommended_smt_tier"], "needs_review")
                c = r_rev["small_board_panel_coupling"]
                self.assertTrue(c["triggered"])
                self.assertEqual(c["severity"], "warning")
                self.assertNotIn("满足经济型", c["message"])
                self.assertNotIn("已满足", c["message"])
                self.assertNotIn("无需拼板", c["message"])
                self.assertIn("尚未确认", c["message"])
                self.assertIn("核实", c["message"])
                self.assertIn("70 mm", c["message"])

        # Case 3: small board ineligible (double-sided) -> stays error coupling warning
        r_std = check_fab_gates(_board(w=50.0, h=40.0, sides="both"), {"surface_finish": "OSP"})
        self.assertEqual(r_std["economic_smt_2026"]["status"], "ineligible")
        self.assertEqual(r_std["small_board_panel_coupling"]["severity"], "error")
        self.assertIn("小板拼板耦合陷阱", r_std["small_board_panel_coupling"]["message"])
        self.assertIn("免费打样券", r_std["small_board_panel_coupling"]["message"])

        # Case 4: min side 69.9 / 70.0 / 70.1 mm with OSP
        r_699 = check_fab_gates(_board(w=69.9, h=80.0), {"surface_finish": "OSP"})
        self.assertIsNotNone(r_699["small_board_panel_coupling"])
        self.assertEqual(r_699["small_board_panel_coupling"]["severity"], "info")
        self.assertEqual(r_699["fab_manufacturability"]["recommended_smt_tier"], "economic")
        n_699 = " ".join(r_699["fab_manufacturability"]["notes"])
        self.assertNotIn("均可生产", n_699)
        self.assertIn("小于标准型 SMT 最小边长", n_699)
        self.assertIn("工艺边/拼板", n_699)

        r_700 = check_fab_gates(_board(w=70.0, h=80.0), {"surface_finish": "OSP"})
        self.assertIsNone(r_700["small_board_panel_coupling"])
        self.assertTrue(r_700["standard_smt_70mm_boundary_notice"]["hit_exact_boundary"])
        self.assertIn(
            "STANDARD_SMT_70MM_BOUNDARY_CONFLICT",
            {f["code"] for f in r_700["economic_smt_2026"]["findings"]},
        )
        self.assertEqual(r_700["fab_manufacturability"]["recommended_smt_tier"], "economic")
        n_700 = " ".join(r_700["fab_manufacturability"]["notes"])
        self.assertNotIn("均可生产", n_700)
        self.assertIn("口径冲突边界", n_700)
        self.assertIn("下单页或客服确认", n_700)

        r_701 = check_fab_gates(_board(w=70.1, h=80.0), {"surface_finish": "OSP"})
        self.assertIsNone(r_701["small_board_panel_coupling"])
        self.assertFalse(r_701["standard_smt_70mm_boundary_notice"]["hit_exact_boundary"])
        self.assertEqual(r_701["fab_manufacturability"]["recommended_smt_tier"], "economic")
        n_701 = " ".join(r_701["fab_manufacturability"]["notes"])
        self.assertNotIn("均可生产", n_701)
        self.assertIn("高于标准型 SMT 70 mm 最小边长阈值", n_701)
        self.assertIn("对应工艺与订单条件", n_701)

    def test_p1_09_snapshot_preserves_evidence_columns(self):
        with OfflineCatalog() as cat:
            meta = cat.metadata()
            self.assertEqual(int(meta["verified_count"]), 1211)
            self.assertEqual(int(meta["pending_login_count"]), 9)
            self.assertEqual(int(meta["pending_source_count"]), 2)
            self.assertEqual(int(meta["fresh_verified_count"]), 499)
            self.assertEqual(int(meta["stale_crawl_count"]), 485)
            self.assertEqual(int(meta["unknown_crawl_count"]), 210)
            p_login = cat.get_part("C106258")
            self.assertEqual(p_login["cn_verified_status"], "pending_login")
            self.assertTrue(p_login["verified_date"])
            p_src = cat.get_part("C82868")
            self.assertEqual(p_src["cn_verified_status"], "pending_source")
            self.assertIsNone(p_src["source_url"])
            p_ver = cat.get_part("C60490")
            self.assertEqual(p_ver["cn_verified_status"], "verified")
            self.assertTrue(str(p_ver["source_url"]).startswith("https://"))
            p_fresh = cat.get_part("C5137636")
            self.assertEqual(p_fresh["freshness"], "fresh_<=6mo")
            self.assertEqual(p_fresh["page_crawl_date"], "2026-07-03")
            self.assertEqual(p_fresh["dielectric"], "X7R")


if __name__ == "__main__":
    unittest.main()

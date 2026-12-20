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
        self.assertTrue(r_10001["fab_manufacturability"]["manufacturable"])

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

            # Tantalum cap (C7171) MUST NOT match MLCC Basic cap
            tant = cat.get_part("C7171")
            self.assertEqual(cat.find_basic_rc_candidates(tant), [])


if __name__ == "__main__":
    unittest.main()

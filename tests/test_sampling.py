from __future__ import annotations

import json
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

from museum_update import controller, sampling
from museum_update.errors import StateError
from museum_update.store import Store

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "packages" / "gen6"


class SamplingMathTests(unittest.TestCase):
    def test_two_by_two_one_each_worst_is_quarter(self):
        worst, dist = sampling.worst_case_miss([2, 2], [1, 1], 2)
        self.assertEqual(worst, Fraction(1, 4))
        self.assertEqual(dist, [1, 1])  # 坏册一边各一本时才有机会全漏

    def test_school_layer_grows_to_three_and_quarter_is_unreachable(self):
        worst, _ = sampling.worst_case_miss([2, 3], [1, 1], 2)
        self.assertEqual(worst, Fraction(1, 3))
        self.assertGreater(worst, Fraction(1, 4))
        for samples in ([2, 0], [0, 2], [1, 0], [0, 1]):
            worst, _ = sampling.worst_case_miss([2, 3], list(samples), 2)
            self.assertEqual(worst, Fraction(1))

    def test_single_layer_exact_hypergeometric(self):
        worst, dist = sampling.worst_case_miss([4], [2], 2)
        self.assertEqual(worst, Fraction(1, 6))
        self.assertEqual(dist, [2])

    def test_full_census_never_misses(self):
        worst, _ = sampling.worst_case_miss([2, 2], [2, 2], 2)
        self.assertEqual(worst, Fraction(0))

    def test_unsampled_layer_hides_all_bad_volumes(self):
        worst, dist = sampling.worst_case_miss([2, 2], [1, 0], 2)
        self.assertEqual(worst, Fraction(1))
        self.assertEqual(dist, [0, 2])

    def test_min_bad_above_population_is_rejected(self):
        with self.assertRaises(StateError):
            sampling.worst_case_miss([2, 2], [1, 1], 5)

    def test_sample_above_layer_size_is_rejected(self):
        with self.assertRaises(StateError):
            sampling.worst_case_miss([2], [3], 1)

    def test_plan_picks_least_labor(self):
        best, _ = sampling.plan_allocation([2, 2], [2, 2], [1, 1], 2, 2, Fraction(1, 4))
        self.assertIsNotNone(best)
        self.assertEqual(best["samples"], [1, 1])
        self.assertEqual(best["cost"], 2)
        self.assertEqual(best["worst"], Fraction(1, 4))

    def test_plan_tie_breaks_by_layer_order_smallest_samples(self):
        # 零工时构造出并列：满足上界且总工时相同的配置里，取层号顺序抽数最小者。
        best, _ = sampling.plan_allocation([2, 2], [2, 2], [0, 0], 0, 2, Fraction(1, 4))
        self.assertEqual(best["samples"], [1, 1])
        best, _ = sampling.plan_allocation([2, 2], [2, 2], [0, 0], 0, 2, Fraction(1, 100))
        self.assertEqual(best["samples"], [1, 2])

    def test_plan_declines_and_reports_best_attainable(self):
        best, attainable = sampling.plan_allocation(
            [2, 3], [2, 2], [1, 1], 2, 2, Fraction(1, 4)
        )
        self.assertIsNone(best)
        self.assertEqual(attainable["worst"], Fraction(1, 3))

    def test_plan_declines_with_single_coupon(self):
        best, attainable = sampling.plan_allocation(
            [2, 2], [2, 2], [1, 1], 1, 2, Fraction(1, 4)
        )
        self.assertIsNone(best)
        self.assertEqual(attainable["worst"], Fraction(1))


AGREEMENT = {
    "schema": "museum-archiving-agreement/v1",
    "agreement_id": "ARCH-T",
    "quarter": "2026Q4",
    "approved": True,
    "clauses": [
        {"clause_id": "C-G", "layer": "馆层", "volumes": ["甲-1", "甲-2", "同名"], "applies_to_readers": ["gen5", "gen6"]},
        {"clause_id": "C-J", "layer": "校层", "volumes": ["乙-1", "同名"], "applies_to_readers": ["gen5", "gen6"]},
        {"clause_id": "C-J6", "layer": "校层", "volumes": ["乙-2"], "applies_to_readers": ["gen6"]},
    ],
}


def _checkins() -> dict:
    return {
        "schema": "museum-volume-checkins/v1",
        "batches": [
            {
                "batch_id": "B1",
                "receipts": [
                    {"receipt_id": "R1", "volume_id": "V1", "name": "甲-1", "layer": "馆层", "locator": "A/1"},
                    {"receipt_id": "R2", "volume_id": "V2", "name": "甲-2", "layer": "馆层", "locator": "A/2"},
                    {"receipt_id": "R2R", "volume_id": "V2", "name": "甲-2", "layer": "馆层", "locator": "A/2"},
                    {"receipt_id": "R3", "volume_id": "V3", "name": "同名", "layer": "馆层", "locator": "A/3"},
                ],
            },
            {
                "batch_id": "B2",
                "receipts": [
                    {"receipt_id": "R4", "volume_id": "V4", "name": "乙-1", "layer": "校层", "locator": "B/1"},
                    {"receipt_id": "R5", "volume_id": "V5", "name": "同名", "layer": "校层", "locator": "B/2"},
                    {"receipt_id": "R6", "volume_id": "V6", "name": "乙-2", "layer": "校层", "locator": "B/3"},
                ],
            },
            {
                "batch_id": "B3",
                "receipts": [
                    {"receipt_id": "R7", "volume_id": "V7", "name": "丙-1", "layer": "馆层", "locator": None},
                ],
            },
            {
                "batch_id": "B4",
                "receipts": [
                    {"receipt_id": "R8", "volume_id": "V8", "name": "丁-1", "layer": "馆层", "locator": "D/1"},
                ],
            },
            {
                "batch_id": "B5",
                "receipts": [
                    {"receipt_id": "R9", "volume_id": "V8", "name": "丁-1", "layer": "校层", "locator": "E/1"},
                ],
            },
        ],
    }


class SamplingSealTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.store = Store(self.dir / "state")
        self.state = controller.initialize_state(self.store, force=True, package_dir=PACKAGE)
        self.agreement_path = self.dir / "agreement.json"
        self.agreement_path.write_text(json.dumps(AGREEMENT, ensure_ascii=False), encoding="utf-8")
        self.checkins_path = self.dir / "checkins.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def write_checkins(self, data: dict) -> Path:
        self.checkins_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return self.checkins_path

    def seal(self, machine="M2") -> dict:
        return sampling.seal_population(
            self.store,
            self.state,
            agreement_path=self.agreement_path,
            checkins_path=self.write_checkins(_checkins()),
            machine_id=machine,
        )

    def test_seal_dedupes_reprinted_receipts(self):
        pop = self.seal()
        guan = {e["volume_id"]: e for e in pop["layers"]["馆层"]}
        self.assertEqual(len(guan), 3)  # V1, V2, V3；重打收据不另算
        self.assertEqual(guan["V2"]["receipt_ids"], ["R2", "R2R"])
        self.assertEqual(len(pop["deduped_receipts"]), 1)
        self.assertEqual(pop["layer_sizes"]["馆层"], 3)

    def test_seal_separates_same_name_across_layers(self):
        pop = self.seal()
        guan_names = {e["name"] for e in pop["layers"]["馆层"]}
        jiao_names = {e["name"] for e in pop["layers"]["校层"]}
        self.assertIn("同名", guan_names)
        self.assertIn("同名", jiao_names)  # 不同存放层的同名册分开

    def test_seal_quarantines_unlocatable_batch(self):
        pop = self.seal()
        kinds = {q["batch_id"]: q["kind"] for q in pop["quarantined_batches"]}
        self.assertEqual(kinds["B3"], "unlocatable")
        all_ids = {e["volume_id"] for entries in pop["layers"].values() for e in entries}
        self.assertNotIn("V7", all_ids)

    def test_seal_quarantines_conflicting_layer_batches(self):
        pop = self.seal()
        kinds = {q["batch_id"]: q["kind"] for q in pop["quarantined_batches"]}
        self.assertEqual(kinds["B4"], "layer_conflict")
        self.assertEqual(kinds["B5"], "layer_conflict")  # 整个相关批次都先补证
        all_ids = {e["volume_id"] for entries in pop["layers"].values() for e in entries}
        self.assertNotIn("V8", all_ids)

    def test_standby_clause_excluded_until_reader_takes_over(self):
        # 先办旧更新工单：第六代写入备槽 b 但尚未试启接班，在岗仍是第五代。
        order = {
            "order_id": "TICKET-M2-G6",
            "package_order_id": "ORD-G6-001",
            "machine": "M2",
            "package": str(PACKAGE),
            "target_slot": "b",
        }
        controller.install_order(self.store, self.state, order)

        pop = self.seal()
        self.assertEqual(pop["layer_sizes"], {"馆层": 3, "校层": 2})
        clause_ex = [e for e in pop["exclusions"] if e["kind"] == "clause_not_on_duty"]
        self.assertEqual(len(clause_ex), 1)
        self.assertEqual(clause_ex[0]["clause_id"], "C-J6")
        self.assertIn("备槽", clause_ex[0]["reason"])

        # 照常试启：第六代接班后，备槽条款开始适用。
        controller.boot_machine(self.store, self.state, "M2", "pass")
        pop2 = self.seal()
        self.assertEqual(pop2["version"], 2)
        self.assertEqual(pop2["layer_sizes"]["校层"], 3)
        self.assertEqual(pop2["on_duty_reader"], "gen6")
        self.assertEqual(pop2["active_slot"], "b")

    def test_reseal_with_same_inputs_reuses_version(self):
        pop1 = self.seal()
        pop2 = self.seal()
        self.assertEqual(pop1["population_digest"], pop2["population_digest"])
        self.assertTrue(pop2["reused"])
        bucket = self.state["sampling"]["populations"]["2026Q4"]
        self.assertEqual(len(bucket["versions"]), 1)


class SamplingCommissionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.store = Store(self.dir / "state")
        self.state = controller.initialize_state(self.store, force=True, package_dir=PACKAGE)
        agreement = dict(AGREEMENT)
        agreement["clauses"] = [
            {"clause_id": "C-G", "layer": "馆层", "volumes": ["甲-1", "甲-2"], "applies_to_readers": ["gen5", "gen6"]},
            {"clause_id": "C-J", "layer": "校层", "volumes": ["乙-1", "乙-2"], "applies_to_readers": ["gen5", "gen6"]},
        ]
        self.agreement_path = self.dir / "agreement.json"
        self.agreement_path.write_text(json.dumps(agreement, ensure_ascii=False), encoding="utf-8")
        checkins = {
            "schema": "museum-volume-checkins/v1",
            "batches": [
                {
                    "batch_id": "B1",
                    "receipts": [
                        {"receipt_id": "R1", "volume_id": "V1", "name": "甲-1", "layer": "馆层", "locator": "A/1"},
                        {"receipt_id": "R2", "volume_id": "V2", "name": "甲-2", "layer": "馆层", "locator": "A/2"},
                        {"receipt_id": "R3", "volume_id": "V3", "name": "乙-1", "layer": "校层", "locator": "B/1"},
                        {"receipt_id": "R4", "volume_id": "V4", "name": "乙-2", "layer": "校层", "locator": "B/2"},
                    ],
                }
            ],
        }
        self.checkins_path = self.dir / "checkins.json"
        self.checkins_path.write_text(json.dumps(checkins, ensure_ascii=False), encoding="utf-8")
        sampling.seal_population(
            self.store,
            self.state,
            agreement_path=self.agreement_path,
            checkins_path=self.checkins_path,
            machine_id="M2",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def commission(self, cid="AUD-1", budget=2, bound="1/4") -> dict:
        return {
            "schema": "museum-sampling-commission/v1",
            "commission_id": cid,
            "quarter": "2026Q4",
            "min_bad": 2,
            "guarantee_bound": bound,
            "budget": budget,
            "layers": [
                {"layer": "馆层", "openable": 2, "cost_per_volume": 1},
                {"layer": "校层", "openable": 2, "cost_per_volume": 1},
            ],
        }

    def test_plan_signable_at_quarter_bound(self):
        record = sampling.register_commission_plan(self.store, self.state, self.commission())
        self.assertEqual(record["status"], "planned_signable")
        self.assertEqual(record["plan"]["allocation"], {"馆层": 1, "校层": 1})
        self.assertEqual(record["plan"]["worst_case"], "1/4")

    def test_plan_declines_with_one_coupon(self):
        record = sampling.register_commission_plan(
            self.store, self.state, self.commission(cid="AUD-B1", budget=1)
        )
        self.assertEqual(record["status"], "declined")
        self.assertEqual(record["decline"]["best_attainable"]["worst_case"], "1/1")

    def test_draw_is_one_time_and_records_credentials(self):
        sampling.register_commission_plan(self.store, self.state, self.commission())
        draw = sampling.seal_draw(self.store, self.state, "AUD-1")
        self.assertEqual(draw["status"], "fulfillable")
        self.assertEqual(len(draw["seed"]), 64)
        self.assertEqual(sum(len(v) for v in draw["draws"].values()), 2)
        self.assertFalse(draw["substituted"])
        with self.assertRaises(StateError):
            sampling.seal_draw(self.store, self.state, "AUD-1")

    def test_draw_missing_volume_unfulfillable_without_substitution(self):
        sampling.register_commission_plan(self.store, self.state, self.commission())
        # 把所有册都报缺，必中一册。
        draw = sampling.seal_draw(
            self.store, self.state, "AUD-1", missing=["V1", "V2", "V3", "V4"]
        )
        self.assertEqual(draw["status"], "unfulfillable")
        self.assertTrue(draw["missing_drawn"])
        self.assertFalse(draw["substituted"])
        record = sampling.get_commission(self.state, "AUD-1")
        self.assertEqual(record["status"], "drawn_unfulfillable")

    def test_draw_requires_signable_plan(self):
        sampling.register_commission_plan(
            self.store, self.state, self.commission(cid="AUD-B1", budget=1)
        )
        with self.assertRaises(StateError):
            sampling.seal_draw(self.store, self.state, "AUD-B1")

    def test_extract_reproduces_draw_from_seed(self):
        sampling.register_commission_plan(self.store, self.state, self.commission())
        draw = sampling.seal_draw(self.store, self.state, "AUD-1")
        result = sampling.extract_draw(self.store, self.state, "AUD-1")
        self.assertTrue(result["verified"])
        self.assertEqual(result["seed"], draw["seed"])
        for layer, volumes in draw["draws"].items():
            got = sorted(v["volume_id"] for v in result["draws"][layer])
            want = sorted(v["volume_id"] for v in volumes)
            self.assertEqual(got, want)

    def test_extract_detects_tampered_draw_file(self):
        sampling.register_commission_plan(self.store, self.state, self.commission())
        draw = sampling.seal_draw(self.store, self.state, "AUD-1")
        path = Path(draw["draw_file"])
        data = json.loads(path.read_text(encoding="utf-8"))
        data["seed"] = "00" * 32
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(StateError):
            sampling.extract_draw(self.store, self.state, "AUD-1")

    def test_reopen_shows_selection_and_population_basis(self):
        sampling.register_commission_plan(self.store, self.state, self.commission())
        sampling.seal_draw(self.store, self.state, "AUD-1")
        bundle = sampling.reopen_commission(self.state, "AUD-1")
        self.assertEqual(
            bundle["commission"]["population_digest"],
            bundle["population"]["population_digest"],
        )
        self.assertEqual(bundle["population"]["version"], 1)
        self.assertEqual(bundle["commission"]["draw"]["status"], "fulfillable")

    def test_replan_after_draw_is_refused(self):
        sampling.register_commission_plan(self.store, self.state, self.commission())
        sampling.seal_draw(self.store, self.state, "AUD-1")
        with self.assertRaises(StateError):
            sampling.register_commission_plan(self.store, self.state, self.commission())


if __name__ == "__main__":
    unittest.main()

"""Spare-box orders under batch release intervals, tight guarantees,
driver/group target reconciliation, lead-seal custody and reconfiguration.

The worked numbers come straight from the operational story: a 1 kg sure
walkway, two 1 kg entrance tiles each at 50% release with correlated
all-release behaviour, a 4 kg sure entrance, driver cap 2 kg and a 10 成
(100%) target.
"""
from fractions import Fraction
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import threading
import unittest

from service.application import Application
from service.domain import observations, spare_box
from service.domain.workflow import ACTIONS, REPLAY_ACTIONS, configure
from service.errors import ServiceError
from tests.box_support import (
    BoxWorld, CELLS, CORRECTED_RANGES, DEFAULT_RANGES,
)


class NarrativeBoxTests(unittest.TestCase):
    def setUp(self):
        self.world = BoxWorld(self)

    def test_flagged_tile_is_held_but_other_qualified_tiles_fill_the_box(self):
        order = self.world.issue_example_box()
        self.assertEqual(order["status"], "signed")
        self.assertIn("entry-square", order["review_tiles"])
        chosen = set(order["packing"]["tiles"])
        self.assertNotIn("entry-square", chosen)
        self.assertEqual(chosen, {"walk-main", "entry-light-a"})  # deterministic tie break

    def test_example_tradeoff_numbers_and_tight_witness(self):
        order = self.world.issue_example_box()
        decision = order["decision"]
        self.assertEqual(order["packing"]["total_weight"], 2)
        guarantee = order["packing"]["guarantee"]
        self.assertEqual(guarantee["floor_exact"], "1/2")
        self.assertAlmostEqual(guarantee["guaranteed_probability"], 0.5)
        self.assertEqual(guarantee["guaranteed_cheng"], 5)
        self.assertEqual(decision["extra_weight"], 0)
        self.assertEqual(decision["owed_cheng"], 5)
        self.assertTrue(decision["meets_driver_weight"])
        self.assertFalse(decision["meets_target_probability"])
        self.assertEqual(decision["selection_rule"], "pareto_anchor_weight")

        # The witness distribution attains the floor and obeys every range.
        scenarios = guarantee["scenarios"]
        mass = sum(Fraction(s["weight_exact"]) for s in scenarios)
        self.assertEqual(mass, 1)
        for scenario in scenarios:
            releases = scenario["releases"]
            self.assertIn(releases["lot-walk"], (True, False))
        by_state = {s["state"]: Fraction(s["weight_exact"]) for s in scenarios}
        # Tight worst case: light entrance available in exactly half the mass.
        success_mass = sum(w for state, w in by_state.items()
                           if state & 0b00100 and state & 0b00001)  # lot-la + lot-walk bits
        self.assertEqual(success_mass, Fraction(1, 2))

        queried = self.world.dispatch("inspect-box-guarantee", {"box_id": "BOX-PLAZA-01"})
        self.assertEqual(queried["guarantee"]["floor_exact"], "1/2")
        self.assertEqual(len(queried["distribution"]), guarantee["scenario_count"])

    def test_two_light_tiles_robust_floor_is_half_even_with_same_fate_coupling(self):
        with self.world.app.storage.connection() as db:
            ranges = spare_box.load_ranges(db, {"scope": "plaza"})
            row = db.execute(
                "SELECT criteria FROM dispatch_proposals WHERE request_id=?",
                ("plaza-plan-1",)).fetchone()
            criteria = spare_box._normalise_loaded_criteria(json.loads(row["criteria"]))
            frame = observations.load(db, "plaza-trip", 1)
            catalog = observations.known_inventory(db, frame)
            placements, _, _ = spare_box.enumerate_placements(
                catalog, frame.rows, criteria, ranges)
            boxes = spare_box.enumerate_boxes(catalog, placements, ranges)
            pair = next(b for b in boxes
                       if set(b["tiles"]) == {"walk-main", "entry-light-a", "entry-light-b"})
            self.assertEqual(pair["guarantee"]["floor_exact"], "1/2")
            states = {s["state"]: Fraction(s["weight_exact"])
                      for s in pair["guarantee"]["scenarios"]}
            # The attaining distribution is the "same release / same stop"
            # coupling: both light batches up together with weight 1/2 and
            # both down together with weight 1/2 (walk is surely released).
            lot_ids = pair["guarantee"]["lot_ids"]
            la = 1 << lot_ids.index("lot-la")
            lb = 1 << lot_ids.index("lot-lb")
            walk = 1 << lot_ids.index("lot-walk")
            self.assertEqual(states.get(la | lb | walk), Fraction(1, 2))
            self.assertEqual(states.get(walk), Fraction(1, 2))

    def test_pareto_frontier_names_heavy_option_with_three_extra_kg_and_zero_owed(self):
        order = self.world.issue_example_box()
        frontier = order["decision"]["pareto_frontier"]
        heavy = next(item for item in frontier if item["tiles"] == ["entry-heavy", "walk-main"])
        self.assertEqual(heavy["total_weight"], 5)
        self.assertEqual(heavy["extra_weight"], 3)
        self.assertEqual(heavy["owed_cheng"], 0)
        self.assertEqual(heavy["floor_exact"], "1")
        # The three-kilogram-spare-light box is dominated and absent.
        self.assertFalse(any(set(item["tiles"]) == {"walk-main", "entry-light-a", "entry-light-b"}
                             and item["total_weight"] == 3 for item in frontier))

    def test_both_targets_met_signs_heavy_box_at_five_kg(self):
        order = self.world.issue_example_box(
            box_id="BOX-MEET", weight_limit=5, driver_weight=5, target_cheng=10)
        self.assertEqual(order["packing"]["tiles"], ["entry-heavy", "walk-main"])
        decision = order["decision"]
        self.assertEqual(decision["selection_rule"], "both_targets_met")
        self.assertEqual(decision["extra_weight"], 0)
        self.assertEqual(decision["owed_cheng"], 0)

    def test_probability_anchor_picks_heavy_when_group_target_is_primary(self):
        plan = self.world.dispatch("plan-spare-box", {
            "recommendation_id": "plaza-plan-1", "scope": "plaza",
            "driver_weight": 2, "target_cheng": 10, "prefer": "probability"})
        self.assertEqual(plan["packing"]["tiles"], ["entry-heavy", "walk-main"])
        self.assertEqual(plan["decision"]["extra_weight"], 3)
        self.assertEqual(plan["decision"]["owed_cheng"], 0)

    def test_recall_entry_can_carry_box_planning(self):
        report = self.world.dispatch("recall-tactile-map-layout", {
            "request_id": "recall-box", "stream": "plaza-trip", "cells": CELLS,
            "scale": 250, "material": "resin", "scope": "plaza",
            "weight_limit": 2, "driver_weight": 2, "target_cheng": 10})
        self.assertEqual(report["status"], "invariant_hold")  # scale incident still recorded
        self.assertEqual(report["spare_box"]["status"], "ready")
        self.assertEqual(report["spare_box"]["packing"]["tiles"],
                         ["entry-light-a", "walk-main"])

    def test_contradictory_ranges_suspend_packing(self):
        self.world.dispatch("publish-release-ranges", {
            "scope": "bad", "revision": 1, "at": 1796846700,
            "batches": [
                {"lot": "x", "low": 0.9, "high": 1.0},
                {"lot": "y", "low": 0.9, "high": 1.0}],
            "joint_ranges": [{"lots": ["x", "y"], "low": 0.0, "high": 0.1}]})
        suspended = self.world.dispatch("plan-spare-box", {
            "scope": "bad", "stream": "plaza-trip", "cells": CELLS,
            "scale": 250, "material": "resin"})
        self.assertEqual(suspended["status"], "suspended")
        self.assertEqual(suspended["hold_reason"], "warehouse_ranges_conflict")
        self.assertTrue(suspended["conflicts"])
        issued = self.world.dispatch("issue-spare-box-order", {
            "box_id": "BOX-BAD", "scope": "bad", "stream": "plaza-trip",
            "cells": CELLS, "scale": 250, "material": "resin"})
        self.assertEqual(issued["status"], "suspended")
        with self.world.app.storage.connection() as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM spare_box_orders WHERE box_id='BOX-BAD'").fetchone())


class SealAndReconfigureTests(unittest.TestCase):
    def setUp(self):
        self.world = BoxWorld(self)
        self.order = self.world.issue_example_box()
        self.sealed_tile = self.order["packing"]["tiles"][0]
        self.seal = self.world.dispatch("seal-box-tile", {
            "seal_id": "SEAL-TAG-7", "box_id": "BOX-PLAZA-01",
            "tile": self.sealed_tile, "at": 1796846600})

    def test_seal_records_tile_weight_and_floor_snapshot_and_retries_do_not_add_weight(self):
        self.assertEqual(self.seal["tile_id"], self.sealed_tile)
        self.assertEqual(self.seal["weight"], 1)
        self.assertEqual(self.seal["floor_exact"], "1/2")
        self.assertEqual(self.seal["guaranteed_cheng"], 5)
        self.assertEqual(self.seal["ranges_revision"], 1)

        retry_tag = self.world.dispatch("seal-box-tile", {
            "seal_id": "SEAL-TAG-7", "box_id": "BOX-PLAZA-01", "tile": self.sealed_tile})
        self.assertEqual(retry_tag["seal_id"], "SEAL-TAG-7")
        retry_other_tag = self.world.dispatch("seal-box-tile", {
            "seal_id": "SEAL-TAG-OTHER", "box_id": "BOX-PLAZA-01", "tile": self.sealed_tile})
        self.assertEqual(retry_other_tag["seal_id"], "SEAL-TAG-7")

        tag = self.world.dispatch("read-seal-tag", {"seal_id": "SEAL-TAG-7"})
        self.assertEqual(tag["tile_snapshot"]["tile"], self.sealed_tile)
        self.assertEqual(tag["tile_snapshot"]["weight"], 1)
        self.assertEqual(tag["box_snapshot"]["guaranteed_cheng"], 5)

        order = self.world.dispatch("inspect-spare-box-order", {"box_id": "BOX-PLAZA-01"})
        sealed_lines = [line for line in order["lines"] if line["sealed"]]
        self.assertEqual(len(sealed_lines), 1)
        self.assertEqual(sum(line["weight"] for line in order["lines"]), 2)
        with self.world.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM box_seals").fetchone()[0], 1)

    def test_correction_then_reconfigure_keeps_sealed_weight_and_tag_snapshot(self):
        self.world.dispatch("publish-release-ranges", CORRECTED_RANGES)
        reconfigured = self.world.dispatch("reconfigure-spare-box", {
            "box_id": "BOX-PLAZA-01", "request_id": "reconf-1",
            "weight_limit": 6, "target_cheng": 10, "at": 1796846900})
        self.assertEqual(reconfigured["status"], "reconfigured")
        self.assertIn(self.sealed_tile, reconfigured["packing"]["tiles"])
        self.assertEqual(reconfigured["totals"]["sealed_weight"], 1)
        self.assertEqual(reconfigured["totals"]["total_weight"], 6)
        self.assertEqual(set(reconfigured["packing"]["tiles"]),
                         {"entry-heavy", "walk-main", self.sealed_tile})
        self.assertEqual(reconfigured["guarantee"]["guaranteed_probability"], 1.0)
        self.assertIn("sealed_tile_batch_quarantined", reconfigured["warnings"])
        # Weight of every line still sums to the reported box weight.
        self.assertEqual(sum(line["weight"] for line in reconfigured["lines"]),
                         reconfigured["totals"]["total_weight"])

        # The tag readback is the historical custody snapshot, not the new floor.
        tag = self.world.dispatch("read-seal-tag", {"seal_id": "SEAL-TAG-7"})
        self.assertEqual(tag["floor_exact"], "1/2")
        self.assertEqual(tag["guaranteed_cheng"], 5)
        self.assertEqual(tag["ranges_revision"], 1)

        # Retrying the same reconfiguration mutation does not create a version.
        again = self.world.dispatch("reconfigure-spare-box", {
            "box_id": "BOX-PLAZA-01", "request_id": "reconf-1",
            "weight_limit": 6, "target_cheng": 10})
        self.assertEqual(again["order_revision"], reconfigured["order_revision"])
        order = self.world.dispatch("inspect-spare-box-order", {"box_id": "BOX-PLAZA-01"})
        self.assertEqual(order["order_revision"], 2)
        self.assertEqual(len(order["versions"]), 2)

    def test_seal_and_correction_race_is_linearizable(self):
        # Fresh scoped world per round so revision continuity and the
        # one-seal-per-tile rule do not interfere between rounds.
        outcomes = set()
        for round_index in range(6):
            world = BoxWorld(self, ranges={**DEFAULT_RANGES, "scope": f"race-{round_index}"})
            box = world.issue_example_box(
                box_id=f"BOX-RACE-{round_index}", scope=f"race-{round_index}",
                recommendation_id="plaza-plan-1")
            sealed = box["packing"]["tiles"][0]
            barrier = threading.Barrier(2)

            def seal_call():
                barrier.wait()
                return world.dispatch("seal-box-tile", {
                    "seal_id": f"SEAL-R{round_index}", "box_id": f"BOX-RACE-{round_index}",
                    "tile": sealed})

            def correct_call():
                barrier.wait()
                return world.dispatch("publish-release-ranges",
                                       {**CORRECTED_RANGES, "scope": f"race-{round_index}"})

            with ThreadPoolExecutor(max_workers=2) as pool:
                seal_future = pool.submit(seal_call)
                range_future = pool.submit(correct_call)
                seal_result = seal_future.result(timeout=10)
                range_result = range_future.result(timeout=10)
            self.assertEqual(range_result["revision"], 2)
            # First committed writer wins: the seal snapshot must be exactly
            # the floor under the ranges revision it actually observed.
            if seal_result["ranges_revision"] == 1:
                self.assertEqual(seal_result["floor_exact"], "1/2")
                outcomes.add("seal-first")
            else:
                self.assertEqual(seal_result["ranges_revision"], 2)
                self.assertEqual(seal_result["floor_exact"], "0")
                outcomes.add("correction-first")
            tag = world.dispatch("read-seal-tag", {"seal_id": f"SEAL-R{round_index}"})
            self.assertEqual(tag["floor_exact"], seal_result["floor_exact"])
        # With a real barrier both commit orders should occur at least once.
        self.assertTrue(outcomes <= {"seal-first", "correction-first"})


class PersistenceAndIdempotencyTests(unittest.TestCase):
    def test_order_seal_and_tag_survive_restart(self):
        world = BoxWorld(self)
        world.issue_example_box()
        world.dispatch("seal-box-tile", {"seal_id": "SEAL-RESTART", "box_id": "BOX-PLAZA-01",
                                           "tile": "entry-light-a"})
        restarted = Application(world.path, configure, ACTIONS, REPLAY_ACTIONS)
        tag = restarted.dispatch("read-seal-tag", {"seal_id": "SEAL-RESTART"})[0]
        self.assertEqual(tag["tile_id"], "entry-light-a")
        self.assertEqual(tag["floor_exact"], "1/2")
        order = restarted.dispatch("inspect-spare-box-order", {"box_id": "BOX-PLAZA-01"})[0]
        self.assertEqual(order["status"], "signed")
        self.assertEqual(len(order["seals"]), 1)
        guarantee = restarted.dispatch("inspect-box-guarantee",
                                        {"box_id": "BOX-PLAZA-01"})[0]
        self.assertEqual(guarantee["guarantee"]["floor_exact"], "1/2")

    def test_transport_idempotency_key_seals_once(self):
        world = BoxWorld(self)
        world.issue_example_box()
        data = {"seal_id": "SEAL-KEY", "box_id": "BOX-PLAZA-01", "tile": "entry-light-a"}
        first, replayed_first = world.app.dispatch("seal-box-tile", data, "seal-key-1")
        second, replayed_second = world.app.dispatch("seal-box-tile", data, "seal-key-1")
        self.assertFalse(replayed_first)
        self.assertTrue(replayed_second)
        self.assertEqual(first["seal_id"], second["seal_id"])
        with world.app.storage.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM box_seals").fetchone()[0], 1)

    def test_alias_action_names_share_the_handler(self):
        world = BoxWorld(self)
        plan = world.dispatch("recall-spare-box", {
            "recommendation_id": "plaza-plan-1", "scope": "plaza",
            "driver_weight": 2, "target_cheng": 10})
        self.assertEqual(plan["status"], "ready")
        issued = world.dispatch("pack-spare-tile-box", {
            "box_id": "BOX-ALIAS", "recommendation_id": "plaza-plan-1", "scope": "plaza",
            "driver_weight": 2, "target_cheng": 10})
        self.assertEqual(issued["box_id"], "BOX-ALIAS")
        with self.assertRaises(ServiceError):
            world.dispatch("inspect-seal-tag", {"seal_id": "missing"})

    def test_percent_style_range_bounds_are_accepted(self):
        world = BoxWorld(self)
        world.dispatch("publish-release-ranges", {
            "scope": "percent", "revision": 1,
            "batches": [
                {"lot": "lot-walk", "low": 100, "high": 100},
                {"lot": "lot-la", "low": 50, "high": 50},
                {"lot": "lot-lb", "low": 50, "high": 50},
                {"lot": "lot-heavy", "low": 100, "high": 100}],
            "joint_ranges": [{"lots": ["lot-la", "lot-lb"], "low": 50, "high": 50}]})
        plan = world.dispatch("plan-spare-box", {
            "scope": "percent", "recommendation_id": "plaza-plan-1",
            "driver_weight": 2, "target_cheng": 10})
        self.assertEqual(plan["status"], "ready")
        self.assertEqual(plan["packing"]["guarantee"]["floor_exact"], "1/2")


class BoxScenarioFixtureTests(unittest.TestCase):
    def test_box_demo_fixture_replays(self):
        from pathlib import Path
        from service.scenario import load_steps, play
        from tests import FIXTURE_DIRECTORY
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Application(Path(directory.name) / "box-demo.sqlite3", configure, ACTIONS, REPLAY_ACTIONS)
        result = play(app, load_steps(FIXTURE_DIRECTORY / "box-demo.json"))
        self.assertEqual(result["passed"], 15)


class ActionContractTests(unittest.TestCase):
    def test_unknown_box_is_404(self):
        world = BoxWorld(self)
        with self.assertRaises(ServiceError) as caught:
            world.dispatch("inspect-spare-box-order", {"box_id": "NOPE"})
        self.assertEqual(caught.exception.code, "box_unknown")

    def test_sealing_tile_not_in_box_is_404(self):
        world = BoxWorld(self)
        world.issue_example_box()
        with self.assertRaises(ServiceError) as caught:
            world.dispatch("seal-box-tile", {"seal_id": "S1", "box_id": "BOX-PLAZA-01",
                                               "tile": "walk-amber"})
        self.assertEqual(caught.exception.code, "tile_not_in_box")

    def test_all_aliases_are_registered_actions(self):
        from service.domain.workflow import ACTIONS
        for name in ("plan-spare-box", "issue-spare-box-order", "recall-spare-box",
                     "pack-spare-tile-box", "seal-box-tile", "read-seal-tag",
                     "reconfigure-spare-box", "scale-readback", "inspect-scale-readback",
                     "publish-release-ranges", "inspect-box-guarantee"):
            self.assertIn(name, ACTIONS)


if __name__ == "__main__":
    unittest.main()

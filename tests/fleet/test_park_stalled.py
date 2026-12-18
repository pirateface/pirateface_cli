"""A planned model that keeps stalling must not hold the budget the rest of the plan needs.

    uv run --frozen python -m unittest discover -s tests -t . -p "*.py" -v

Seen on a node: the plan's top model was a 287 GB repo with no seeders that could only come from the web
seed, which was rate-limited. Every cycle its fetch stalled with nothing added, and decide() still reserved
the bytes its missing files need, so every other planned file was skipped for lack of budget.

Stalls (pure, clock supplied) parks a model after N fetches in a row without progress; decide() passes
over parked models: their missing files are neither fetched nor reserved, and what they hold stays held.

What a mistake in this file costs: a node idling on one unreachable model (too eager to keep it), or a model
that is downloading slowly being dropped from the plan (too eager to park it).
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pirateface import config
from pirateface.fleet.apply import Stalls, decide
from pirateface.fleet.plan import Plan, PlanFile, PlanModel
from pirateface.fleet.store import HeldFile, file_path


def model(name, size):
    return PlanModel(name, name, "", (PlanFile("weights", name, size, 0, 0),))


class StallsParkAfterRepeatedNoProgress(unittest.TestCase):
    def test_parks_after_the_limit_and_not_before(self):
        stalls = Stalls(3, 100)
        self.assertIsNone(stalls.record("a", False, 0))
        self.assertIsNone(stalls.record("a", False, 10))
        self.assertEqual(stalls.record("a", False, 20), 120)
        self.assertEqual(stalls.parked(50), {"a": 120})
        self.assertEqual(stalls.parked(120), {})

    def test_progress_resets_the_count(self):
        stalls = Stalls(3, 100)
        stalls.record("a", False, 0)
        stalls.record("a", False, 1)
        stalls.record("a", True, 2)
        self.assertIsNone(stalls.record("a", False, 3))
        self.assertIsNone(stalls.record("a", False, 4))
        self.assertEqual(stalls.parked(5), {})

    def test_one_more_failure_after_the_park_parks_it_again(self):
        stalls = Stalls(3, 100)
        for t in (0, 1, 2):
            stalls.record("a", False, t)
        self.assertEqual(stalls.record("a", False, 200), 300)

    def test_models_are_counted_separately(self):
        stalls = Stalls(2, 100)
        stalls.record("a", False, 0)
        stalls.record("b", False, 0)
        stalls.record("a", False, 1)
        self.assertEqual(set(stalls.parked(2)), {"a"})

    def test_zero_turns_parking_off(self):
        stalls = Stalls(0, 100)
        for t in range(10):
            self.assertIsNone(stalls.record("a", False, t))
        self.assertEqual(stalls.parked(10), {})


class ParkSettingsFromTheEnvironment(unittest.TestCase):
    def count(self, raw):
        env = {} if raw is None else {"PF_STALL_PARK_AFTER": raw}
        with mock.patch.dict(os.environ, env, clear=False), mock.patch.object(config, "_TIMEOUT_ERROR", None):
            if raw is None:
                os.environ.pop("PF_STALL_PARK_AFTER", None)
            return config._count("PF_STALL_PARK_AFTER", 3), config._TIMEOUT_ERROR

    def test_unset_is_the_default(self):
        self.assertEqual(self.count(None), (3, None))

    def test_zero_is_kept_so_parking_can_be_turned_off(self):
        self.assertEqual(self.count("0"), (0, None))

    def test_a_bad_value_falls_back_and_is_reported_not_raised(self):
        for raw in ("x", "-1", "2.5"):
            value, error = self.count(raw)
            self.assertEqual(value, 3)
            self.assertIn("PF_STALL_PARK_AFTER", error)


class DecidePassesOverParkedModels(unittest.TestCase):
    def test_a_parked_model_frees_its_reserve_for_the_next(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = Plan(10, 20, (model("big", 10), model("small", 5)), ())
            stuck = decide(plan, [], 10, root)
            self.assertEqual([job.model.repo_id for job in stuck.jobs], ["big"])
            freed = decide(plan, [], 10, root, {"big": 999})
            self.assertEqual([job.model.repo_id for job in freed.jobs], ["small"])
            self.assertEqual(freed.skipped[0][0], "big")
            self.assertIsNone(freed.skipped[0][1])

    def test_a_parked_models_held_files_stay_counted_and_kept(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            entry = HeldFile("weights", "big", "big", "big", "big", 6, partial=True)
            target = file_path(root, entry)
            target.parent.mkdir(parents=True)
            target.write_bytes(b"x" * 6)
            plan = Plan(10, 20, (model("big", 10), model("small", 5), model("tiny", 4)), ("big",))
            decision = decide(plan, [entry], 10, root, {"big": 999})
            self.assertEqual(decision.evictions, [])
            self.assertEqual([job.model.repo_id for job in decision.jobs], ["tiny"])

    def test_no_parked_argument_is_the_old_behaviour(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plan = Plan(10, 20, (model("big", 10), model("small", 5)), ())
            self.assertEqual(decide(plan, [], 10, root).jobs, decide(plan, [], 10, root, {}).jobs)


if __name__ == "__main__":
    unittest.main()

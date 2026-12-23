"""A lower-priority fetch must not evict a completed higher-priority holding.

    uv run --frozen python -m unittest discover -s tests -t . -p "*.py" -v

Every case goes through the public entry point `pirateface.fleet.apply.decide`, a pure function over
Plan/HeldFile records: no disk state is patched or stubbed, and the plan and held entries are built by hand.

What a mistake in this file costs: evicting a completed higher-priority holding to make room for a lower-priority
fetch, and losing a seeded file that must stay.
"""

import tempfile
import unittest
from pathlib import Path

from pirateface.fleet.apply import decide
from pirateface.fleet.plan import Plan, PlanFile, PlanModel
from pirateface.fleet.store import HeldFile, file_path


class PriorityHoldings(unittest.TestCase):
    def model(self, name):
        return PlanModel(name, name, "", (PlanFile("weights", name, 10, 0, 0),))

    def held(self, root, name):
        entry = HeldFile("weights", name, name, name, name, 10, placed=0)
        target = file_path(root, entry)
        target.parent.mkdir(parents=True)
        target.write_bytes(b"x" * 10)
        return entry

    def test_lower_priority_fetch_preserves_higher_priority_holding(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = self.held(root, "first")
            plan = Plan(10, 20, (self.model("first"), self.model("second")), {"first": 1})
            decision = decide(plan, [first], 10, root)
            self.assertEqual(decision.evictions, [])
            self.assertEqual(decision.jobs, [])
            self.assertEqual(len(decision.skipped), 1)

    def test_higher_priority_fetch_can_evict_lower_priority_holding(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            second = self.held(root, "second")
            plan = Plan(10, 20, (self.model("first"), self.model("second")), {"second": 1})
            decision = decide(plan, [second], 10, root)
            self.assertEqual(decision.evictions, [second])
            self.assertEqual([job.model.repo_id for job in decision.jobs], ["first"])

    def test_a_model_keeps_its_other_completed_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = self.held(root, "first")
            model = PlanModel("first", "first", "", (PlanFile("extra", "extra", 10, 0, 0),))
            plan = Plan(10, 10, (model,), {"first": 1})
            decision = decide(plan, [first], 10, root)
            self.assertEqual(decision.evictions, [])
            self.assertEqual(decision.jobs, [])

    def test_unlisted_holding_remains_evictable(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = self.held(root, "old")
            plan = Plan(10, 10, (self.model("first"),), {"old": 1})
            decision = decide(plan, [old], 10, root)
            self.assertEqual(decision.evictions, [old])
            self.assertEqual([job.model.repo_id for job in decision.jobs], ["first"])

    def test_an_incomplete_file_is_resumed_not_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.held(root, "first")
            partial = HeldFile("weights", "first", "first", "first", "first", 5, partial=True, placed=0)
            file_path(root, partial).write_bytes(b"x" * 5)
            plan = Plan(10, 10, (self.model("first"),), {"first": 1})
            decision = decide(plan, [partial], 10, root)
            self.assertEqual(decision.evictions, [])
            self.assertEqual([job.model.repo_id for job in decision.jobs], ["first"])

    def test_a_partial_no_evict_list_names_is_still_credited(self):
        # plan.evict is often empty: the partial's bytes must count toward the fetch anyway, or a
        # partially downloaded file that fills the budget can never be finished.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            partial = HeldFile("weights", "first", "first", "first", "first", 5, partial=True, placed=0)
            file_path(root, partial).parent.mkdir(parents=True)
            file_path(root, partial).write_bytes(b"x" * 5)
            plan = Plan(10, 10, (self.model("first"),), {})
            decision = decide(plan, [partial], 10, root)
            self.assertEqual(decision.evictions, [])
            self.assertEqual([job.model.repo_id for job in decision.jobs], ["first"])
            self.assertEqual(decision.skipped, [])

    def test_oversized_download_does_not_evict_anything(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old = self.held(root, "old")
            plan = Plan(5, 10, (self.model("first"),), {"old": 1})
            decision = decide(plan, [old], 5, root)
            self.assertEqual(decision.evictions, [])
            self.assertEqual(decision.jobs, [])

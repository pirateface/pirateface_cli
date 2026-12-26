"""A plan's evictions are acted on only while they are fresh: right after the fetch and before evict_expires_at.

What a mistake here costs: the only copies of a file are deleted on advice from before its other seeders left; or
every plan waits out the poll interval before it is applied, and no full node ever makes room.

    uv run --frozen python -m unittest tests.fleet.test_evict_expiry -v
"""

import contextlib
import io
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from pirateface.fleet import plan, runner
from pirateface.fleet.plan import Plan, PlanFile, PlanModel
from pirateface.fleet.store import HeldFile, Store, file_path

NOW = datetime(2026, 12, 26, 20, 0, tzinfo=UTC)
FRESH = NOW + timedelta(minutes=10)
WANTED = PlanModel("o/new", "b" * 40, "", (PlanFile("new.bin", "", 10, 0, 0),))
OLD_ROOT = "c" * 64


class _Stop(Exception):
    """Ends the loop."""


class EvictExpiry(unittest.TestCase):
    def setUp(self):
        self.fleet = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.held = Store(self.fleet)
        old = HeldFile("old.bin", OLD_ROOT, "a" * 40, "o/old", "old", 10)
        self.old = file_path(self.fleet, old)
        self.old.parent.mkdir(parents=True)
        self.old.write_bytes(b"x" * 10)
        self.held.entries = [old]
        self.now = NOW
        self.monotonic = 100.0
        self.enterContext(mock.patch.object(runner, "_utcnow", lambda: self.now))
        self.enterContext(mock.patch.object(runner, "_monotonic", lambda: self.monotonic))
        self.enterContext(mock.patch.object(runner, "_fetch_all", return_value=[]))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(io.StringIO()))

    def plan(self, expiry=FRESH, evict=(OLD_ROOT,), deadline=None):
        return Plan(10, 10, (WANTED,), evict, expiry, deadline)

    def kept_after(self, current, **options):
        runner._apply(10, current, self.fleet, self.held, runner.Session(self.fleet), **options)
        self.assertEqual(self.old.exists(), bool(self.held.entries))
        return self.old.exists()

    def test_a_fresh_plan_evicts(self):
        self.assertFalse(self.kept_after(self.plan()))

    def test_without_an_expiry_nothing_is_deleted(self):
        self.assertTrue(self.kept_after(self.plan(expiry=None)))

    def test_from_the_expiry_on_nothing_is_deleted(self):
        for now in (FRESH, FRESH + timedelta(hours=1)):
            with self.subTest(now=now):
                self.now = now
                self.assertTrue(self.kept_after(self.plan()))

    def test_a_plan_applied_again_deletes_nothing(self):
        self.assertTrue(self.kept_after(self.plan(), fetched=False))

    def test_a_check_that_outlasts_the_expiry_deletes_nothing(self):
        def demote(*_):
            self.now = FRESH

        with mock.patch.object(runner, "_demote_unverified", demote):
            self.assertTrue(self.kept_after(self.plan()))

    def test_a_monotonic_deadline_evicts_even_with_the_wall_clock_an_hour_ahead(self):
        self.now = FRESH + timedelta(hours=1)
        self.assertFalse(self.kept_after(self.plan(deadline=self.monotonic + 600)))

    def test_a_monotonic_deadline_stops_even_with_the_wall_clock_an_hour_behind(self):
        self.now = FRESH - timedelta(hours=1)
        self.monotonic = self.monotonic + 600
        self.assertTrue(self.kept_after(self.plan(deadline=self.monotonic)))

    def test_a_check_that_crosses_the_monotonic_deadline_deletes_nothing(self):
        deadline = self.monotonic + 30

        def demote(*_):
            self.monotonic = deadline

        with mock.patch.object(runner, "_demote_unverified", demote):
            self.assertTrue(self.kept_after(self.plan(deadline=deadline)))

    def test_a_plan_with_a_monotonic_deadline_applied_again_deletes_nothing(self):
        self.assertTrue(self.kept_after(self.plan(deadline=self.monotonic + 600), fetched=False))

    def test_a_stalled_download_still_goes_without_the_plan_naming_it(self):
        self.held.entries = [
            HeldFile("old.bin", OLD_ROOT, "a" * 40, "o/old", "old", 10, partial=True, full_bytes=20, stalled=True)
        ]
        with mock.patch.object(runner, "_incomplete", return_value={("a" * 40, "old.bin")}):
            self.assertFalse(self.kept_after(self.plan(expiry=None, evict=()), fetched=False))

    def run_loop(self, answers, apply=None, args=None):
        """What the loop did, in order, until it was stopped by the last answer."""
        events = []
        answers = iter(answers)

        def fetch(*asked):
            events.append("fetch")
            self.asked = asked
            answer = next(answers)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        real = runner._apply

        def applied(*given, fetched, **options):
            events.append(("apply", given[1].evict_expires_at, fetched))
            if apply:
                apply(events)
            real(*given, fetched=fetched, **options)

        with (
            mock.patch.object(runner.plan, "fetch", fetch),
            mock.patch.object(runner, "_apply", applied),
            mock.patch.object(runner.heartbeat, "send", lambda *_: events.append("beat")),
            mock.patch.object(runner.random, "uniform", return_value=1),
            mock.patch.object(runner.time, "sleep", lambda seconds: events.append(("wait", seconds))),
            self.assertRaises(_Stop),
        ):
            runner._loop(
                args or SimpleNamespace(budget=10),
                self.fleet,
                self.held,
                self.plan(evict=()),
                runner.Session(self.fleet),
                None,
                {},
                None,
                "n" * 32,
                None,
                None,
            )
        return events

    def test_a_plan_is_applied_right_after_its_fetch(self):
        later = FRESH + timedelta(hours=1)
        self.assertEqual(
            self.run_loop([self.plan(later), _Stop()]),
            [
                ("apply", FRESH, True),
                "beat",
                ("wait", runner.POLL_SECONDS),
                "fetch",
                ("apply", later, True),
                "beat",
                ("wait", runner.POLL_SECONDS),
                "fetch",
            ],
        )
        self.assertFalse(self.old.exists())

    def test_after_a_failed_fetch_the_plan_is_asked_for_after_the_short_pause(self):
        events = self.run_loop([plan.Unavailable("down"), plan.Unavailable("down"), _Stop()])
        again = ("apply", FRESH, False)
        first, second = ("wait", runner.BACKOFF_START), ("wait", runner.BACKOFF_START * 2)
        self.assertEqual(events[3:], ["fetch", first, again, "fetch", second, again, "fetch"])

    def test_a_plan_that_failed_locally_does_not_evict_when_applied_again(self):
        def fail_second(events):
            if sum(event[0] == "apply" for event in events) == 2:
                raise OSError("disk")

        events = self.run_loop([self.plan(), _Stop()], fail_second)
        self.assertEqual(
            events[4:],
            [("apply", FRESH, True), ("wait", runner.BACKOFF_START), ("apply", FRESH, False), "fetch"],
        )
        self.assertTrue(self.old.exists())

    def test_every_request_carries_the_policy(self):
        args = SimpleNamespace(budget=10, max_account_copies=2, file_size_gb=None, avoid_author=["org"])
        policy = {"max_account_copies": 2, "avoid_authors": ["org"]}
        self.run_loop([_Stop()], args=args)
        self.assertEqual(self.asked[-1], policy)
        with mock.patch.object(runner.plan, "fetch") as fetch:
            runner._first_plan(args, self.held, None, "n" * 32, None, None)
        self.assertEqual(fetch.call_args.args[-1], policy)


if __name__ == "__main__":
    unittest.main()

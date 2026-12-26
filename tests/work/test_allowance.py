"""pf work --allowance: the human summary, raw JSON output and the blocked reasons. No network."""

import contextlib
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

from pirateface import cli
from pirateface._internal import key as key_module
from pirateface.client.api import endpoints
from pirateface.work import runner

NOTICE = "notice  pf work is deprecated; use pf seed --build instead\n"

ALLOWED = {
    "canClaim": True,
    "reason": None,
    "activeLeases": 1,
    "maxActiveLeases": 3,
    "completedToday": 2,
    "dailyLimit": None,
    "resetsAt": "2026-12-20T00:00:00.000Z",
    "remainingLeases": 2,
    "finishedInWindow": 4,
    "abandonedInWindow": 0,
    "windowDays": 7,
    "leaseIdleMinutes": 10,
    "cooldown": {"active": False, "until": None, "retryAfterSeconds": None},
}

LEASE_LIMIT = {
    **ALLOWED,
    "canClaim": False,
    "reason": "lease_limit",
    "activeLeases": 3,
    "remainingLeases": 0,
    "resetsAt": "2026-12-20T00:05:00.000Z",
}

STRIKE_COOLDOWN = {
    **ALLOWED,
    "canClaim": False,
    "reason": "strike_cooldown",
    "activeLeases": 0,
    "remainingLeases": 3,
    "resetsAt": "2026-12-20T01:00:00.000Z",
    "cooldown": {"active": True, "until": "2026-12-20T01:00:00.000Z", "retryAfterSeconds": 3600},
}


class Allowance(unittest.TestCase):
    def setUp(self):
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(key_module, "KEY_FILE", tmp / "key"))
        self.enterContext(mock.patch.dict(os.environ, {"PIRATEFACE_KEY": "pfct_test"}))

    def run_cli(self, *argv, answer=ALLOWED):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["pf", "work", *argv]),
            mock.patch.object(endpoints, "_get_json", return_value=answer) as get_json,
            mock.patch.object(runner, "run") as worker,
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = cli._main()
        worker.assert_not_called()
        return code, out.getvalue(), err.getvalue(), get_json

    def test_human_summary_when_work_can_be_claimed(self):
        code, out, err, get_json = self.run_cli("--allowance")
        self.assertEqual(code, 0)
        self.assertEqual(err, NOTICE)
        self.assertIn("can claim", out)
        self.assertIn("yes", out)
        self.assertIn("1 of 3 active, 2 remaining", out)
        self.assertIn("2 today", out)
        self.assertIn("4 finished, 0 abandoned over 7 days", out)
        self.assertIn("resets at", out)
        self.assertNotIn("reason", out)
        self.assertNotIn("cooldown", out)
        get_json.assert_called_once_with("/api/work/allowance", 15, "pfct_test")

    def test_json_prints_the_site_answer(self):
        code, out, err, _ = self.run_cli("--allowance", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(err, NOTICE)
        self.assertEqual(json.loads(out), ALLOWED)

    def test_human_summary_when_the_lease_limit_is_reached(self):
        code, out, err, _ = self.run_cli("--allowance", answer=LEASE_LIMIT)
        self.assertEqual(code, 0)
        self.assertEqual(err, NOTICE)
        self.assertIn("no", out)
        self.assertIn("lease_limit", out)
        self.assertIn("3 of 3 active, 0 remaining", out)
        self.assertIn("resets at", out)
        self.assertNotIn("cooldown", out)

    def test_human_summary_during_a_strike_cooldown(self):
        code, out, err, _ = self.run_cli("--allowance", answer=STRIKE_COOLDOWN)
        self.assertEqual(code, 0)
        self.assertEqual(err, NOTICE)
        self.assertIn("strike_cooldown", out)
        self.assertIn("cooldown until", out)
        self.assertIn("2026-12-20T01:00:00.000Z", out)
        self.assertIn("retry in 3600 s", out)
        self.assertIn("resets at", out)

    def test_json_without_allowance_is_refused(self):
        with mock.patch.object(sys, "argv", ["pf", "work", "--json"]), self.assertRaises(SystemExit) as caught:
            cli._main()
        self.assertIn("--json requires --allowance", str(caught.exception))

    def test_a_missing_key_is_reported(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PIRATEFACE_KEY", None)
            code, out, err, get_json = self.run_cli("--allowance")
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("no Pirate Face key", err)
        get_json.assert_not_called()

    def test_an_unreadable_answer_is_reported(self):
        code, out, err, _ = self.run_cli("--allowance", answer=None)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("could not read your work allowance", err)


if __name__ == "__main__":
    unittest.main()

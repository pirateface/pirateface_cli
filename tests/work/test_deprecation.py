"""pf work deprecation notices go to stderr and never pollute stdout."""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pirateface import cli
from pirateface.work import checkpoint


class WorkDeprecation(unittest.TestCase):
    def run_cli(self, *args, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["pf", "work", *args]),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            self.assertEqual(cli.main(), expected)
        return out.getvalue(), err.getvalue()

    def test_worker_run_prints_the_replacement_to_stderr_only(self):
        with mock.patch("pirateface.work.run", return_value=0):
            out, err = self.run_cli()
        self.assertEqual(out, "")
        self.assertIn("deprecated", err)
        self.assertIn("pf seed --build", err)
        self.assertNotIn("pf seed --budget", err)

    def test_seed_run_points_to_the_budget_build_command(self):
        with mock.patch("pirateface.work.run", return_value=0):
            out, err = self.run_cli("--seed", "--budget", "1G")
        self.assertEqual(out, "")
        self.assertIn("deprecated", err)
        self.assertIn("pf seed --budget SIZE --build", err)

    def test_status_json_stdout_stays_clean(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(checkpoint, "STATE_FILE", directory / "work-lease.json"))
        out, err = self.run_cli("--status", "--json")
        self.assertEqual(json.loads(out), {"schema": 1, "lanes": []})
        self.assertNotIn("deprecated", out)
        self.assertIn("pf seed --build", err)


if __name__ == "__main__":
    unittest.main()

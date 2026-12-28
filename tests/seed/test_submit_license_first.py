"""pf submit settles the license before it hashes anything (#667): a large model can take hours to hash, and a license
question after that, or a -y run that can't answer it, wasted all of it."""

import contextlib
import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pirateface.cli import main
from pirateface.seed import hub, hybrid, user
from pirateface.seed.submit import command as submit_command

COMMIT = "c" * 40
FILES = {"model.bin": b"w" * 5000, "README.md": b"# card", "config.json": b"{}"}
MIT = {"id": "mit", "hfNames": ["mit"], "requiredFile": None}


class Hashing(Exception):
    """Raised where hashing would begin."""


class LicenseBeforeHashing(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.folder = self.root / "model"
        for name, data in FILES.items():
            (self.folder / name).parent.mkdir(parents=True, exist_ok=True)
            (self.folder / name).write_bytes(data)
        self.card, self.approved, self.printed_at_hashing = {}, [], None
        self.verdict, self.checks = None, []

    def get(self, url):
        """Hugging Face's answer to hub._get(): one public commit, with self.card as its card."""
        if url.endswith("/commits/main"):
            return None, [{"id": COMMIT}]
        siblings = [
            {"rfilename": p, "size": len(d), "blobId": hashlib.sha1(b"blob %d\0" % len(d) + d).hexdigest()}
            | ({"lfs": {"sha256": hashlib.sha256(d).hexdigest()}} if p.startswith("model.") else {})
            for p, d in FILES.items()
        ]
        return None, {"id": "org/model", "sha": COMMIT, "cardData": self.card, "siblings": siblings}

    def run_pf(self, *options):
        """(what pf stopped with, whether it reached hashing, everything it printed)."""
        licenses = {"licenses": [MIT], "repoLicenses": self.approved}
        out = io.StringIO()
        self.checks = []

        def hashing(*_args, **_kwargs):
            self.printed_at_hashing = out.getvalue()
            raise Hashing

        def license_check(repo, revision):
            self.checks.append((repo, revision))
            return self.verdict

        argv = ["pf", "submit", "--repo", "org/model", "--out", str(self.root / "out"), *options, str(self.folder)]
        with (
            patch("sys.argv", argv),
            patch.object(hub, "_get", self.get),
            patch.object(submit_command, "check_client_version"),
            patch.object(submit_command.hub, "licenses_or_fail", return_value=licenses),
            patch.object(submit_command.api, "license_check", side_effect=license_check),
            patch.object(submit_command.user, "load_key", return_value="k" * 32),
            patch.object(submit_command, "_submission_trackers", return_value=[]),
            patch.object(hybrid, "build", side_effect=hashing),
            patch.object(user, "YES", False),
            patch("sys.stdin.isatty", return_value=False),
            contextlib.redirect_stdout(out),
        ):
            try:
                main()
                stopped, hashed = "", False
            except SystemExit as error:
                stopped, hashed = str(error), False
            except Hashing:
                stopped, hashed = "", True
        return stopped, hashed, out.getvalue()

    def test_no_license_on_the_card_is_asked_before_hashing(self):
        """-y can't answer the question: it stops at once, before any file is hashed."""
        stopped, hashed, printed = self.run_pf("-y")
        self.assertFalse(hashed)
        self.assertIn("needs an answer to 'License (mit):'", stopped)
        self.assertIn("org/model has no license on its Hugging Face model card", printed)

    def test_no_terminal_stops_before_hashing_too(self):
        stopped, hashed, _ = self.run_pf()
        self.assertFalse(hashed)
        self.assertIn("no terminal for prompts", stopped)

    def test_license_flag_answers_it_and_hashing_goes_on(self):
        stopped, hashed, printed = self.run_pf("-y", "--license", "mit")
        self.assertEqual((stopped, hashed), ("", True))
        self.assertIn("org/model has no license on its Hugging Face model card", printed)

    def test_a_license_approved_for_the_repo_needs_no_question_or_note(self):
        self.approved = [{"repoId": "org/model", "license": "mit"}]
        stopped, hashed, printed = self.run_pf("-y")
        self.assertEqual((stopped, hashed), ("", True))
        self.assertNotIn("no license on its Hugging Face model card", printed)
        self.assertEqual(self.checks, [])

    def test_a_license_on_the_card_needs_no_question_or_note(self):
        self.card = {"license": "mit"}
        stopped, hashed, printed = self.run_pf("-y")
        self.assertEqual((stopped, hashed), ("", True))
        self.assertNotIn("no license on its Hugging Face model card", printed)
        self.assertEqual(self.checks, [])

    def test_an_inherited_blank_license_is_used_without_a_prompt(self):
        self.verdict = {
            "allowed": True,
            "status": "allowed",
            "license": "mit",
            "path": None,
            "reason": None,
            "inheritedFrom": "org/base",
        }
        stopped, hashed, printed = self.run_pf("-y")
        self.assertEqual((stopped, hashed), ("", True))
        self.assertEqual(self.checks, [("org/model", COMMIT)])
        self.assertIn("No license on Hugging Face. Using mit from its base model org/base.", printed)
        self.assertNotIn("no license on its Hugging Face model card", printed)

    def test_an_inherited_bare_other_license_is_used_without_a_prompt(self):
        self.card = {"license": "other"}
        self.verdict = {
            "allowed": True,
            "status": "allowed",
            "license": "mit",
            "path": None,
            "reason": None,
            "inheritedFrom": "org/base",
        }
        stopped, hashed, printed = self.run_pf("-y")
        self.assertEqual((stopped, hashed), ("", True))
        self.assertIn("License is other on Hugging Face. Using mit from its base model org/base.", printed)
        self.assertNotIn("needs an answer", stopped)

    def test_matching_license_flag_uses_the_inherited_license(self):
        self.verdict = {
            "allowed": True,
            "status": "allowed",
            "license": "mit",
            "path": None,
            "reason": None,
            "inheritedFrom": "org/base",
        }
        stopped, hashed, printed = self.run_pf("-y", "--license", " MIT ")
        self.assertEqual((stopped, hashed), ("", True))
        self.assertIn("Using mit from its base model org/base.", printed)

    def test_mismatching_license_flag_stops_before_hashing(self):
        self.verdict = {
            "allowed": True,
            "status": "allowed",
            "license": "mit",
            "path": None,
            "reason": None,
            "inheritedFrom": "org/base",
        }
        stopped, hashed, _ = self.run_pf("-y", "--license", "apache-2.0")
        self.assertFalse(hashed)
        self.assertIn("--license apache-2.0", stopped)
        self.assertIn("mit", stopped)
        self.assertIn("org/base", stopped)

    def test_needs_review_stops_with_reason_and_approval_hint(self):
        self.verdict = {
            "allowed": False,
            "status": "needs_review",
            "license": "",
            "path": None,
            "reason": "custom license needs a human look",
        }
        stopped, hashed, _ = self.run_pf("-y")
        self.assertFalse(hashed)
        self.assertIn("custom license needs a human look", stopped)
        self.assertIn("approval", stopped)

    def test_refused_stops_with_reason_and_no_approval_hint(self):
        self.verdict = {
            "allowed": False,
            "status": "refused",
            "license": "",
            "path": None,
            "reason": "the base model license is not open",
        }
        stopped, hashed, _ = self.run_pf("-y")
        self.assertFalse(hashed)
        self.assertIn("the base model license is not open", stopped)
        self.assertNotIn("approv", stopped.lower())

    def test_unreachable_license_check_keeps_the_old_license_flag_flow(self):
        self.verdict = None
        stopped, hashed, printed = self.run_pf("-y", "--license", "mit")
        self.assertEqual((stopped, hashed), ("", True))
        self.assertIn("org/model has no license on its Hugging Face model card", printed)

    def test_a_dry_run_reports_the_question_before_it_hashes(self):
        stopped, hashed, _ = self.run_pf("--dry-run")
        self.assertEqual((stopped, hashed), ("", True))
        self.assertIn("a real run asks for the license here", self.printed_at_hashing)

    def test_a_license_not_listed_stops_before_hashing(self):
        self.card = {"license": "cc-by-nc-4.0"}
        stopped, hashed, _ = self.run_pf("-y")
        self.assertFalse(hashed)
        self.assertIn("license is cc-by-nc-4.0", stopped)


if __name__ == "__main__":
    unittest.main()

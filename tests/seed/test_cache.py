"""plan_cache judges a real (non-symlink) snapshot file by its bytes, not only its name.
Also checks that a failed --hf-cache run exits non-zero after printing its summary."""

import contextlib
import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pirateface.seed.cache import Plan, PlanStatus, plan_cache, seed_cache
from pirateface.seed.user import SeedError


def _blob_id(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _cache_dir(directory, config_bytes):
    """A one-repo HF cache whose snapshot holds a real config.json (no symlinks)."""
    snap = Path(directory) / "models--org--model" / "snapshots" / "rev"
    snap.mkdir(parents=True)
    (snap / "config.json").write_bytes(config_bytes)
    return snap


class PlanCache(unittest.TestCase):
    def _plan(self, directory, blob_id):
        licenses = {"licenses": [{"id": "-", "hfNames": [], "requiredFile": None}], "repoLicenses": []}
        with (
            mock.patch("huggingface_hub.constants.HF_HUB_CACHE", str(directory)),
            mock.patch(
                "pirateface.seed.cache.hub.model",
                return_value=("a" * 40, {}, {"config.json": (blob_id, False)}, False, False),
            ),
            mock.patch("pirateface.seed.cache.hub.licenses_or_fail", return_value=licenses),
            mock.patch("pirateface.seed.cache.api.lookup_soft", return_value=None),
        ):
            return list(plan_cache())

    def test_a_matching_real_file_passes_the_differ_check(self):
        with tempfile.TemporaryDirectory() as directory:
            data = b'{"model_type": "llama"}'
            _cache_dir(directory, data)
            row = self._plan(directory, _blob_id(data))[0]
            # It got past the differ check: the skip reason is the unreachable site, not the file.
            self.assertIn("could not reach Pirate Face", row.why)

    def test_an_inheritable_bare_other_license_is_not_skipped(self):
        license = {"id": "mit", "hfNames": ["mit"], "requiredFile": None}
        licenses = {"licenses": [license], "repoLicenses": []}
        answer = {
            "allowed": True,
            "status": "allowed",
            "license": "mit",
            "path": None,
            "reason": None,
            "inheritedFrom": "org/base",
        }
        with tempfile.TemporaryDirectory() as directory:
            data = b'{"model_type": "llama"}'
            snap = _cache_dir(directory, data)
            with (
                mock.patch("huggingface_hub.constants.HF_HUB_CACHE", str(directory)),
                mock.patch(
                    "pirateface.seed.cache.hub.model",
                    return_value=(
                        "a" * 40,
                        {"license": "other"},
                        {"config.json": (_blob_id(data), False)},
                        False,
                        False,
                    ),
                ),
                mock.patch("pirateface.seed.cache.hub.licenses_or_fail", return_value=licenses),
                mock.patch("pirateface.seed.cache.api.license_check", return_value=answer) as check,
                mock.patch("pirateface.seed.cache.api.lookup_soft", return_value=None),
            ):
                row = next(iter(plan_cache()))
            self.assertEqual(row.snap, snap)
            check.assert_called_once_with("org/model", "rev")
            self.assertIn("could not reach Pirate Face", row.why)

    def test_a_modified_real_file_is_caught_by_its_git_blob_sha1(self):
        with tempfile.TemporaryDirectory() as directory:
            data = b'{"model_type": "llama"}'
            _cache_dir(directory, data + b"tampered")
            # Hugging Face still names the original bytes' blob id.
            row = self._plan(directory, _blob_id(data))[0]
            self.assertIn("differ from Hugging Face", row.why)


class SeedCacheExit(unittest.TestCase):
    def plan(self, repo="org/model"):
        return Plan(PlanStatus.SUBMIT, repo, "a" * 40, Path("/nonexistent"), "1 MB", "complete")

    def test_a_failed_model_raises_after_printing_the_summary(self):
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch("pirateface.seed.cache.plan_cache", return_value=[self.plan()]),
            mock.patch("pirateface.seed.cache.user.load_key", return_value=None),
            mock.patch("pirateface.seed.cache.user.YES", True),
            mock.patch("pirateface.seed.cache.submit_new", side_effect=RuntimeError("boom")),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
            self.assertRaises(SeedError) as caught,
        ):
            seed_cache()
        self.assertIn("Not done (see the error above each one): org/model", out.getvalue())
        self.assertIn("org/model", str(caught.exception))

    def test_a_successful_model_does_not_raise(self):
        out = io.StringIO()
        with (
            mock.patch("pirateface.seed.cache.plan_cache", return_value=[self.plan()]),
            mock.patch("pirateface.seed.cache.user.load_key", return_value=None),
            mock.patch("pirateface.seed.cache.user.YES", True),
            mock.patch("pirateface.seed.cache.submit_new"),
            contextlib.redirect_stdout(out),
        ):
            seed_cache()
        self.assertIn("submit  org/model", out.getvalue())

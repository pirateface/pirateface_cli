"""The name pf submit and pf seed give a torrent: always the Hugging Face commit, which is known before any hashing."""

import contextlib
import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from pirateface.cli import main
from pirateface.seed import command, hub, hybrid
from pirateface.seed.submit import command as submit_command

NEW, OLD, OLDEST = "c" * 40, "b" * 40, "a" * 40
WEIGHTS, README = b"w" * 5000, b"# Model card 2"
LICENSES = {"licenses": [{"id": "mit", "hfNames": ["mit"], "requiredFile": None}], "repoLicenses": []}


def listed(files):
    """The files of a commit, as the revision endpoint lists them. model.* is in LFS."""
    return [
        {"rfilename": path, "size": len(data), "blobId": hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()}
        | ({"lfs": {"sha256": hashlib.sha256(data).hexdigest()}} if path.startswith("model.") else {})
        for path, data in files.items()
    ]


class Names(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.commits = {
            NEW: {"model.bin": WEIGHTS + b"new", "README.md": README},
            OLD: {"model.bin": WEIGHTS, "README.md": README, "config.json": b"{}"},
            OLDEST: {"model.bin": WEIGHTS, "README.md": b"# Model card 1", "config.json": b"{}"},
        }
        self.asked = []

    def get(self, url):
        """Hugging Face's answer to hub._get()."""
        self.asked.append(url)
        if url.endswith("/commits/main"):
            return None, [{"id": commit} for commit in self.commits]
        name = url.split("/revision/")[1].removesuffix("?blobs=true")
        commit = NEW if name == "main" else name
        return None, {"sha": commit, "cardData": {"license": "mit"}, "siblings": listed(self.commits[commit])}

    def folder(self, files, path="my folder"):
        for name, data in files.items():
            (self.root / path / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path / name).write_bytes(data)
        return str(self.root / path)

    def run_pf(self, *argv):
        """(names of the torrents pf hashed, what it stopped with)."""
        with (
            patch("sys.argv", ["pf", *argv]),
            patch.object(hub, "_get", self.get),
            patch.object(submit_command, "check_client_version"),
            patch.object(submit_command.hub, "licenses_or_fail", return_value=LICENSES),
            patch.object(submit_command.user, "read_key", return_value=None),
            patch.object(hybrid, "build", wraps=hybrid.build) as build,
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            try:
                main()
                stopped = ""
            except SystemExit as error:
                stopped = str(error)
        self.printed = out.getvalue()
        return [call.args[0].name for call in build.call_args_list], stopped

    def submit(self, folder, *options, repo="org/model"):
        out = ["--out", str(self.root / "out")]
        return self.run_pf("submit", "--dry-run", "--repo", repo, *out, *options, folder)

    def test_the_newest_commit_that_fits_names_the_torrent(self):
        for commit in (NEW, OLD, OLDEST):
            with self.subTest(commit=commit):
                files = self.commits[commit]
                names, stopped = self.submit(self.folder(files, commit[:3]))
                self.assertEqual((names, stopped), ([f"org--model@{commit[:12]}"], ""))
                self.assertIn(f'"revision": "{commit}"', self.printed)

    def test_part_of_a_commit_fits(self):
        names, _ = self.submit(self.folder({"model.bin": WEIGHTS}))
        self.assertEqual(names, [f"org--model@{OLD[:12]}"])

    def test_no_commit_that_fits_stops_before_hashing(self):
        for name, data in (
            ("model.bin", b"other size"),
            ("notes.txt", b"not in the repo"),
            ("README.md", b"# Model card X"),
        ):
            with self.subTest(name=name):
                names, stopped = self.submit(self.folder(self.commits[OLD] | {name: data}, name))
                self.assertEqual(names, [])
                self.assertIn("rerun with --revision <commit>", stopped)

    def test_hugging_face_out_of_reach_stops_before_hashing(self):
        with patch.object(self, "get", side_effect=OSError("no route")):
            names, stopped = self.submit(self.folder(self.commits[NEW]))
        self.assertEqual(names, [])
        self.assertIn("could not read org/model from Hugging Face (no route)", stopped)

    def test_a_cache_snapshot_names_its_own_commit(self):
        folder = self.folder(self.commits[OLDEST], f"hub/models--org--model/snapshots/{OLDEST}")
        self.assertEqual(self.submit(folder), ([f"org--model@{OLDEST[:12]}"], ""))
        self.assertFalse([url for url in self.asked if "/commits/" in url])

    def test_hashes_that_do_not_confirm_the_commit_stop_the_submission(self):
        folder = self.folder(self.commits[OLD] | {"model.bin": WEIGHTS[::-1].replace(b"w", b"x")})
        names, stopped = self.submit(folder)
        self.assertEqual(names, [f"org--model@{OLD[:12]}"])
        self.assertIn(f"do not confirm that these files are org/model at commit {OLD}", stopped)
        self.assertNotIn("Dry run: nothing", self.printed)

    def test_revision_names_the_torrent_without_a_lookup(self):
        names, _ = self.submit(self.folder(self.commits[OLD]), "--revision", OLD.upper())
        self.assertEqual(names, [f"org--model@{OLD[:12]}"])
        self.assertFalse([url for url in self.asked if "/commits/" in url])

    def test_name_is_only_for_direct_listings(self):
        folder = self.folder(self.commits[OLD], "local")
        names, stopped = self.submit(folder, "--revision", OLD, "--name", "mine")
        self.assertEqual(names, [])
        self.assertIn("--name is only for direct listings", stopped)
        for options, name in (
            ([], "local"),
            (["--name", "mine"], "mine"),
            (["--revision", OLD], "org--model@" + "b" * 12),
        ):
            with self.subTest(options=options):
                self.assertEqual(self.submit(folder, "--direct", "--license", "mit", *options)[0], [name])

    def test_pf_seed_with_a_folder_looks_the_commit_up_too(self):
        not_listed = Mock(license_required=False, not_listed=True)
        with (
            patch.object(command.api, "lookup_soft", return_value=not_listed),
            patch.object(command.user, "load_key", return_value=None),
            patch.object(submit_command, "SEEDS", self.root / "seeds"),
            patch.object(submit_command, "start_seeding", side_effect=command.SeedError("no client")),
            patch.object(submit_command, "confirm_terms"),
        ):
            names, _ = self.run_pf("seed", "org/model", self.folder(self.commits[OLD]))
        self.assertEqual(names, [f"org--model@{OLD[:12]}"])


if __name__ == "__main__":
    unittest.main()

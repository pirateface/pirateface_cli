"""What pf submit and pf seed pack of a Hugging Face repo: the files of one commit, under its name, and nothing else."""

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
            NEW: {"model.bin": WEIGHTS + b"new", "README.md": README, "config.json": b"{}"},
            OLD: {"model.bin": WEIGHTS, "README.md": README, "config.json": b"{}"},
            OLDEST: {"model.bin": WEIGHTS, "README.md": b"# Model card 1", "config.json": b"{}"},
        }
        self.asked, self.id = [], "org/model"

    def get(self, url):
        """Hugging Face's answer to hub._get()."""
        self.asked.append(url)
        if url.endswith("/commits/main"):
            return None, [{"id": commit} for commit in self.commits]
        name = url.split("/revision/")[1].removesuffix("?blobs=true")
        commit = NEW if name == "main" else name.lower()
        return None, {
            "id": self.id,
            "sha": commit,
            "cardData": {"license": "mit"},
            "siblings": listed(self.commits[commit]),
        }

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

    def test_the_commit_that_fits_names_the_torrent(self):
        for commit in (NEW, OLD, OLDEST):
            with self.subTest(commit=commit):
                names, stopped = self.submit(self.folder(self.commits[commit], commit[:3]))
                self.assertEqual((names, stopped), ([f"org--model@{commit[:12]}"], ""))
                self.assertIn(f'"revision": "{commit}"', self.printed)

    def test_a_complete_copy_of_an_older_commit_when_main_added_a_file(self):
        self.commits[NEW] = self.commits[OLD] | {"added.json": b"{}"}
        names, stopped = self.submit(self.folder(self.commits[OLD]))
        self.assertEqual((names, stopped), ([f"org--model@{OLD[:12]}"], ""))

    def test_missing_or_changed_files_stop_before_hashing_and_are_named(self):
        files = self.commits[OLD]
        snapshot = f"hub/models--org--model/snapshots/{OLD}"
        for name, data, problem in (
            ("config.json", None, "config.json is missing"),
            ("model.bin", b"short", "model.bin is 5 bytes, not 5000"),
            ("README.md", b"# Model card X", "README.md has other contents"),
        ):
            changed = {p: d for p, d in (files | {name: data}).items() if d is not None}
            for path, options in (("a", []), ("b", ["--revision", OLD]), (snapshot, [])):
                with self.subTest(problem=problem, path=path):
                    names, stopped = self.submit(self.folder(changed, f"{name}/{path}"), *options)
                    self.assertEqual(names, [])
                    self.assertIn("model.bin is" if path == "a" else problem, stopped)

    def test_several_commits_that_fit(self):
        """The newest when they pack the same files, else pf asks: here for same-size weights and for a removed file."""
        self.commits[NEW] = self.commits[OLD] | {".gitattributes": b"*"}
        names, _ = self.submit(self.folder(self.commits[OLD]))
        self.assertEqual(names, [f"org--model@{NEW[:12]}"])
        without_config = {p: d for p, d in self.commits[OLD].items() if p != "config.json"}
        for newer, differs in (
            (self.commits[OLD] | {"model.bin": b"x" * 5000}, "model.bin"),
            (without_config, "config.json"),
        ):
            with self.subTest(differs=differs):
                self.commits[NEW] = newer
                names, stopped = self.submit(self.folder(self.commits[OLD]))
                self.assertEqual(names, [])
                self.assertIn(f"{NEW}\n    {OLD}\nThey differ in {differs}. Rerun with --revision", stopped)

    def test_hugging_face_out_of_reach_stops_before_hashing(self):
        folder = self.folder(self.commits[OLD], f"hub/models--org--model/snapshots/{OLD}")
        for options in ([], ["--revision", OLD]):
            with self.subTest(options=options), patch.object(self, "get", side_effect=OSError("no route")):
                names, stopped = self.submit(folder, *options)
                self.assertEqual(names, [])
                self.assertIn("could not read the files of org/model from Hugging Face (no route)", stopped)

    def test_a_cache_snapshot_names_its_own_commit(self):
        folder = self.folder(self.commits[OLDEST], f"hub/models--org--model/snapshots/{OLDEST}")
        self.assertEqual(self.submit(folder), ([f"org--model@{OLDEST[:12]}"], ""))
        self.assertFalse([url for url in self.asked if "/commits/" in url])

    def test_weights_with_another_hash_stop_the_submission(self):
        folder = self.folder(self.commits[OLD] | {"model.bin": b"x" * 5000})
        names, stopped = self.submit(folder, "--revision", OLD.upper())
        self.assertEqual(names, [f"org--model@{OLD[:12]}"])
        self.assertIn(f"is not that of org/model at commit {OLD}", stopped)
        self.assertNotIn("Dry run: nothing", self.printed)

    def test_a_repo_without_lfs_files(self):
        self.commits = {c: {p: d for p, d in files.items() if p != "model.bin"} for c, files in self.commits.items()}
        names, stopped = self.submit(self.folder(self.commits[OLDEST]))
        self.assertEqual((names, stopped), ([f"org--model@{OLDEST[:12]}"], ""))
        self.assertIn("their git hashes match", self.printed)

    def test_a_renamed_repo_stops_before_hashing(self):
        self.id = "org/Model"
        names, stopped = self.submit(self.folder(self.commits[OLD]), "--revision", OLD)
        self.assertEqual(names, [])
        self.assertIn("org/model is named org/Model on Hugging Face", stopped)

    def test_only_the_files_of_the_commit_are_packed(self):
        """Files of the user's own and links to folders change nothing, and a link outside the folder is refused."""
        clean = self.folder(self.commits[OLD], "clean")
        messy = Path(
            self.folder(self.commits[OLD] | {"notes.txt": b"mine", "id_ed25519": b"mine", ".env": b"x"}, "messy")
        )
        (messy / "real").mkdir()
        (messy / "config.json").rename(messy / "real" / "config.json")
        (messy / "config.json").symlink_to("real/config.json")
        for link, target in ((".cache", "real"), ("again", "real"), ("loop", "."), ("outside", self.root)):
            (messy / link).symlink_to(target, target_is_directory=True)
        hashes = []
        for folder in (clean, str(messy)):
            self.assertEqual(self.submit(folder)[1], "")
            hashes.append([line for line in self.printed.splitlines() if "infohash" in line])
        self.assertEqual(hashes[0], hashes[1])
        self.assertIn("ignoring 3 files that the commit does not have, such as id_ed25519", self.printed)
        (self.root / "secret").write_bytes(b"{}")
        (messy / "config.json").unlink()
        (messy / "config.json").symlink_to(self.root / "secret")
        names, stopped = self.submit(str(messy))
        self.assertEqual(names, [])
        self.assertIn("config.json links outside the model folder", stopped)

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

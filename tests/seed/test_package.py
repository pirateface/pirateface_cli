"""Tests for the Hugging Face cache links pf seed is willing to read through."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pirateface.seed.package import LinkError, _allowed_link, stage


class AllowedLinkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cache = self.root / "hub"
        self.model = self.cache / "models--Acme--TestModel"
        self.snapshot = self.model / "snapshots" / "3e22aa0741b856d64e3276538d9822e8550a5c16"
        self.snapshot.mkdir(parents=True)
        (self.model / "blobs").mkdir()
        (self.cache / "blobs" / "44").mkdir(parents=True)

    def blob(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"model data")
        return path.resolve()

    def test_file_inside_snapshot(self):
        self.assertTrue(_allowed_link(self.blob(self.snapshot / "model.gguf"), self.snapshot))

    def test_classic_per_repo_blob(self):
        blob = self.blob(self.model / "blobs" / ("a" * 64))
        self.assertTrue(_allowed_link(blob, self.snapshot))

    def test_classic_per_repo_sha1_blob(self):
        # Hugging Face names small git blobs by their 40-hex sha1, LFS files by 64-hex sha256.
        blob = self.blob(self.model / "blobs" / ("a" * 40))
        self.assertTrue(_allowed_link(blob, self.snapshot))

    def test_shared_store_blob(self):
        blob = self.blob(self.cache / "blobs" / "44" / ("4" * 64))
        self.assertTrue(_allowed_link(blob, self.snapshot))

    def test_shared_store_blob_without_prefix_folder(self):
        blob = self.blob(self.cache / "blobs" / ("4" * 64))
        self.assertFalse(_allowed_link(blob, self.snapshot))

    def test_shared_store_prefix_directory(self):
        # A symlink to the prefix folder would let stage() walk into blobs of other repos and sidecar files.
        prefix = self.cache / "blobs" / "44"
        self.blob(prefix / ("4" * 64))
        self.blob(prefix / ".refs")
        self.assertFalse(_allowed_link(prefix.resolve(), self.snapshot))

    def test_classic_blobs_directory(self):
        self.assertFalse(_allowed_link((self.model / "blobs").resolve(), self.snapshot))

    def test_blob_with_a_non_hash_name(self):
        self.assertFalse(_allowed_link(self.blob(self.cache / "blobs" / "44" / "weights.gguf"), self.snapshot))

    def test_blob_of_another_repo(self):
        other = self.cache / "models--Acme--OtherModel"
        blob = self.blob(other / "blobs" / ("b" * 64))
        self.assertFalse(_allowed_link(blob, self.snapshot))

    def test_shared_store_of_another_cache(self):
        blob = self.blob(self.root / "other" / "blobs" / "44" / ("4" * 64))
        self.assertFalse(_allowed_link(blob, self.snapshot))

    def test_file_outside_the_cache(self):
        self.assertFalse(_allowed_link(self.blob(self.root / "secrets" / "key"), self.snapshot))

    def test_missing_file(self):
        self.assertFalse(_allowed_link(self.cache / "blobs" / "44" / ("0" * 64), self.snapshot))

    def test_snapshot_outside_a_repo(self):
        folder = self.root / "plain-model"
        folder.mkdir()
        blob = self.blob(self.cache / "blobs" / "44" / ("4" * 64))
        self.assertFalse(_allowed_link(blob, folder))


class LinkedFolderTests(unittest.TestCase):
    def test_a_folder_is_listed_under_each_path_that_is_not_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp, "model")
            (src / "sub").mkdir(parents=True)
            (src / "r.txt").write_bytes(b"r")
            (src / "sub" / "f.bin").write_bytes(bytes(200_000))
            for link, target in ((".cache", "sub"), ("again", "sub"), ("sub/loop", "..")):
                (src / link).symlink_to(target, target_is_directory=True)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                included, skipped = stage(src, Path(tmp, "out"))
            self.assertEqual(included, ["again/f.bin", "r.txt", "sub/f.bin"])
            self.assertEqual(skipped, ["again/loop", "sub/loop"])
            self.assertEqual(
                err.getvalue(), "Warning: folder links pack sub under 2 paths; repeated files add 0.2 MB.\n"
            )

    def test_only_paths_through_folder_links_count_toward_the_limit(self):
        with tempfile.TemporaryDirectory() as tmp, patch("pirateface.seed.package.MAX_SUBMIT_FILES", 5):
            src = Path(tmp, "model")
            for name in "abc":
                (src / name).mkdir(parents=True)
                for i in range(3):
                    (src / name / f"{i}.bin").write_bytes(b"x")
            self.assertEqual(len(stage(src, Path(tmp, "out"))[0]), 9)
            for name, other in ("ab", "bc", "ca"):
                (src / name / "next").symlink_to(f"../{other}", target_is_directory=True)
            with self.assertRaisesRegex(LinkError, "more than 5 paths to this model, such as ./next"):
                stage(src, Path(tmp, "out"))

    def test_a_loop_does_not_count_the_files_it_leaves_out(self):
        with tempfile.TemporaryDirectory() as tmp, patch("pirateface.seed.package.MAX_SUBMIT_FILES", 5):
            src = Path(tmp, "model")
            src.mkdir()
            for i in range(9):
                (src / f"{i}.bin").write_bytes(b"x")
            without_loop = stage(src, Path(tmp, "out"))[0]
            (src / "self").symlink_to(".", target_is_directory=True)
            self.assertEqual(stage(src, Path(tmp, "out")), (without_loop, ["self"]))


if __name__ == "__main__":
    unittest.main()

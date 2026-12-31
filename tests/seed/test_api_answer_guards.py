"""Malformed site answers and HTTP errors are guarded, never crash the batch."""

import contextlib
import io
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, patch

from pirateface.seed.per_file import adder as adder_module
from pirateface.seed.per_file.adder import TRACKER_TRIES, TRACKER_WAIT, Adder
from pirateface.seed.submit import request as submit_request
from pirateface.seed.upgrade import execute as upgrade_execute
from pirateface.seed.user import SeedError


class TrackedHTTPError(urllib.error.HTTPError):
    def __init__(self, code):
        super().__init__("https://example.test", code, "error", {}, io.BytesIO(b""))
        self.close_calls = 0

    def close(self):
        self.close_calls += 1
        super().close()


class AdderAnswerGuards(unittest.TestCase):
    def _adder(self, qbt=None):
        qbt = qbt or MagicMock()
        qbt.torrents.return_value = []
        return Adder(qbt, mine="https://example.test/tracker")

    def test_uppercase_v1_matching_lowercase_sibling_is_skipped(self):
        adder = self._adder()
        v1 = "A" * 40
        entry = {"siblings": [{"infohash": "a" * 40}], "infohashV2": "b" * 64}
        with (
            patch.object(adder_module.api, "file_root", return_value=entry),
            patch.object(adder, "add_file") as add_file,
        ):
            adder.add_files([(Path("model.bin"), "0" * 16)], v1, verified=False)
        add_file.assert_not_called()
        self.assertEqual(adder.asked, 1)
        self.assertEqual(adder.listed, 1)
        self.assertEqual(adder.added, set())

    def test_distinct_sibling_is_added(self):
        adder = self._adder()
        entry = {"siblings": [{"infohash": "b" * 40}], "infohashV2": "C" * 64}
        with (
            patch.object(adder_module.api, "file_root", return_value=entry),
            patch.object(adder, "add_file", return_value=True) as add_file,
        ):
            adder.add_files([(Path("model.bin"), "0" * 16)], "A" * 40, verified=False)
        add_file.assert_called_once()
        self.assertEqual(adder.added, {"c" * 64})

    def test_malformed_entry_and_siblings_are_skipped_cleanly(self):
        adder = self._adder()
        answers = [
            None,
            "not a dict",
            [],
            {"siblings": None},
            {"siblings": "not a list"},
            {"siblings": [None, 1, {"infohash": 2}, {"infohash": ""}]},
        ]
        found = [(Path(f"file-{i}.bin"), "0" * 16) for i in range(len(answers))]
        with (
            patch.object(adder_module.api, "file_root", side_effect=answers),
            patch.object(adder, "add_file") as add_file,
        ):
            adder.add_files(found, "A" * 40, verified=False)
        add_file.assert_not_called()
        self.assertEqual(adder.asked, len(answers))
        self.assertEqual(adder.listed, 3)

    def test_seeding_tracker_closes_retried_404_errors(self):
        qbt = MagicMock()
        qbt.torrents.return_value = []
        errors = [TrackedHTTPError(404) for _ in range(TRACKER_TRIES - 1)]
        qbt.add_tracker.side_effect = [*errors, None]
        adder = Adder(qbt, mine="https://example.test/tracker")
        entry = {"infohashV2": "b" * 64, "name": "model.bin"}
        with patch.object(adder_module.time, "sleep") as sleep:
            adder._add_seeding_tracker(entry, label="org/model")
        self.assertEqual(qbt.add_tracker.call_count, TRACKER_TRIES)
        for error in errors:
            self.assertEqual(error.close_calls, 1)
        self.assertEqual(sleep.call_count, TRACKER_TRIES - 1)
        sleep.assert_called_with(TRACKER_WAIT)

    def test_seeding_tracker_closes_and_reraises_non_404(self):
        qbt = MagicMock()
        qbt.torrents.return_value = []
        error = TrackedHTTPError(500)
        qbt.add_tracker.side_effect = error
        adder = Adder(qbt, mine="https://example.test/tracker")
        entry = {"infohashV2": "b" * 64, "name": "model.bin"}
        with patch.object(adder_module.time, "sleep") as sleep, self.assertRaises(urllib.error.HTTPError):
            adder._add_seeding_tracker(entry, label="org/model")
        self.assertEqual(error.close_calls, 1)
        self.assertEqual(qbt.add_tracker.call_count, 1)
        sleep.assert_not_called()


class SubmitAnswerGuards(unittest.TestCase):
    def _confirm(self, code, answer):
        with (
            patch.object(submit_request.api, "submit", return_value=(code, answer)),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            submit_request.confirm_and_post(
                "org/model",
                "folder",
                "key",
                {},
                "mit",
                [],
                Path("out"),
                Path("model.torrent"),
            )
        return out.getvalue()

    def test_409_with_existing_null(self):
        printed = self._confirm(409, {"existing": None})
        self.assertIn("Already submitted.", printed)
        self.assertIn("Keep seeding.", printed)

    def test_409_with_non_dict_answer(self):
        for answer in (None, "text", ["unexpected"]):
            with self.subTest(answer=answer):
                printed = self._confirm(409, answer)
                self.assertIn("Already submitted.", printed)
                self.assertIn("Keep seeding.", printed)


class UpgradeAnswerGuards(unittest.TestCase):
    def test_send_upgrade_formats_non_dict_answer(self):
        with (
            patch.object(upgrade_execute.api, "upgrade", return_value=(500, ["bad", "answer"])),
            self.assertRaises(SeedError) as raised,
        ):
            upgrade_execute.send_upgrade("key", "a" * 40, b"torrent", [])
        self.assertIn("HTTP 500", str(raised.exception))
        self.assertIn("['bad', 'answer']", str(raised.exception))

    def test_upgrade_one_safe_rejects_malformed_rows(self):
        rows = [
            "not a row",
            None,
            {},
            {"repo": 1, "infohash": "a" * 40},
            {"repo": "org/model", "infohash": None},
        ]
        with patch.object(upgrade_execute, "upgrade_one") as upgrade_one:
            for row in rows:
                with self.subTest(row=row):
                    result, problem = upgrade_execute._upgrade_one_safe(object(), "key", row)
                    self.assertIsNone(result)
                    self.assertTrue(problem.startswith("malformed torrent row: "))
        upgrade_one.assert_not_called()

    def test_upgrade_mine_rejects_non_list_torrents_answer(self):
        for answer in ({}, None, "not a list"):
            with (
                self.subTest(answer=answer),
                patch.object(upgrade_execute.user, "load_key", return_value="key"),
                patch.object(upgrade_execute, "_qbittorrent", return_value=MagicMock()),
                patch.object(upgrade_execute.api, "my_torrents", return_value=answer),
                self.assertRaises(SeedError),
            ):
                upgrade_execute.upgrade_mine()


if __name__ == "__main__":
    unittest.main()

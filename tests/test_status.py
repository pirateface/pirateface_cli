"""pf status reads fleet state.json defensively: malformed non-dict manifests summarize as empty."""

import json
import tempfile
import unittest
from pathlib import Path

from pirateface.status import _fleet_summary


class FleetSummary(unittest.TestCase):
    def setUp(self):
        self.fleet_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def summary(self, body):
        (self.fleet_dir / "state.json").write_text(body, encoding="utf-8")
        return _fleet_summary(self.fleet_dir)

    def test_a_json_list_falls_back_to_empty(self):
        self.assertEqual(self.summary("[]"), {"held_files": 0, "held_bytes": 0})

    def test_other_non_dict_or_non_list_entries_fall_back_to_empty(self):
        for body in ('"text"', "42", "null", '{"entries": {}}', '{"entries": "none"}', "not json"):
            with self.subTest(body=body):
                self.assertEqual(self.summary(body), {"held_files": 0, "held_bytes": 0})

    def test_a_missing_manifest_falls_back_to_empty(self):
        self.assertEqual(_fleet_summary(self.fleet_dir), {"held_files": 0, "held_bytes": 0})

    def test_valid_entries_are_summarized(self):
        body = json.dumps({"entries": [{"size_bytes": 10}, {"size_bytes": 5}]})
        self.assertEqual(self.summary(body), {"held_files": 2, "held_bytes": 15})

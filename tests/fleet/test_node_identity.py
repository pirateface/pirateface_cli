"""#426: a Smart Seeding node carries a stable identity (fleet/node.py's node_id, and the optional --name)
in every heartbeat and plan request, so the site can tell two nodes on one account apart once it keys by
(account, node_id)."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pirateface.fleet import heartbeat, plan
from pirateface.fleet.node import NODE_FILE, node_id
from pirateface.fleet.store import HeldFile


def _entry(infohash="a" * 40, name="Name", path="x.bin", size=4):
    return HeldFile(path=path, file_root="", infohash=infohash, repo_id="org/Name", torrent_name=name, size_bytes=size)


class _Answer:
    """The context manager plan.fetch and heartbeat.send expect from request()."""

    def __init__(self, body=b"{}"):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


class NodeIdTests(unittest.TestCase):
    """#426: the id is generated once per Smart Seeding directory and survives restarts."""

    def test_generated_once_and_stable(self):
        with tempfile.TemporaryDirectory() as tmp:
            fleet = Path(tmp)
            first = node_id(fleet)
            self.assertEqual(first, node_id(fleet))
            saved = json.loads((fleet / NODE_FILE).read_text())["node_id"]
            self.assertEqual(first, saved)

    def test_each_directory_has_its_own(self):
        with tempfile.TemporaryDirectory() as tmp:
            one, two = node_id(Path(tmp) / "one"), node_id(Path(tmp) / "two")
            self.assertNotEqual(one, two)

    def test_a_bad_file_is_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            fleet = Path(tmp)
            (fleet / NODE_FILE).write_text("not json")
            fresh = node_id(fleet)
            self.assertEqual(fresh, node_id(fleet))
            self.assertEqual(fresh, json.loads((fleet / NODE_FILE).read_text())["node_id"])

    def test_a_file_the_shape_cannot_use_still_identifies_this_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            fleet = Path(tmp)
            (fleet / NODE_FILE).mkdir()  # node.json cannot be read or written
            self.assertEqual(len(node_id(fleet)), 32)


class BeatIdentityTests(unittest.TestCase):
    """#426: the beat's body carries the node's id, and the --name label only when one was given."""

    def test_payload_names_the_node(self):
        body = heartbeat.payload(1024, [_entry()], node_id="1" * 32, name="attic")
        self.assertEqual(body["node_id"], "1" * 32)
        self.assertEqual(body["name"], "attic")

    def test_payload_without_an_identity_has_neither_field(self):
        body = heartbeat.payload(1024, [_entry()])
        self.assertNotIn("node_id", body)
        self.assertNotIn("name", body)

    def test_send_posts_the_identity(self):
        sent = {}

        def request(url, timeout, method, headers, data):
            sent["url"], sent["data"] = url, data
            return _Answer()

        key = mock.patch.object(heartbeat, "read_key", return_value=None)
        call = mock.patch.object(heartbeat, "request", request)
        with key, call:
            heartbeat.send(1024, [_entry()], node_id="1" * 32, name="attic")
        body = json.loads(sent["data"])
        self.assertEqual(body["node_id"], "1" * 32)
        self.assertEqual(body["name"], "attic")
        self.assertIn("/api/smart-seed/heartbeat", sent["url"])


class PlanIdentityTests(unittest.TestCase):
    """#426: the plan request carries the node's id and label as query parameters."""

    def _fetch(self, **kwargs):
        asked = {}
        answer = json.dumps({"budget_bytes": 0, "allocated_bytes": 0, "models": [], "evict": []}).encode()

        def request(url, timeout):
            asked["url"] = url
            return _Answer(answer)

        with mock.patch.object(plan, "request", request):
            fetched = plan.fetch(0, [], **kwargs)
        return asked["url"], fetched

    def test_fetch_asks_with_the_identity(self):
        url, fetched = self._fetch(node_id="1" * 32, name="attic")
        self.assertIn("node_id=" + "1" * 32, url)
        self.assertIn("name=attic", url)
        self.assertEqual(fetched.models, ())

    def test_fetch_without_an_identity_sends_neither(self):
        url, _fetched = self._fetch()
        self.assertNotIn("node_id", url)
        self.assertNotIn("name=", url)


if __name__ == "__main__":
    unittest.main()

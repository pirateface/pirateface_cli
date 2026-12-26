"""The plan request: POST /api/smart-seed/plan with budget_bytes and every unique held root in a JSON body.

    uv run --frozen python -m unittest discover -s tests -t . -p "*.py" -v

Every case goes through the public entry point pirateface.fleet.plan.fetch and stubs only the HTTP
transport. What a mistake in this file costs: dropping held roots from the request (so the server cannot
advise what to evict), or sending a request the endpoint refuses, which the runner reads as an outage.
"""

import contextlib
import io
import json
import unittest
import urllib.error
from datetime import UTC, datetime
from unittest import mock

from pirateface.config import API
from pirateface.fleet import plan

PLAN = {
    "budget_bytes": 1_000,
    "allocated_bytes": 20,
    "models": [
        {
            "repo_id": "org/model",
            "infohash": "a" * 40,
            "reason": "endangered",
            "files": [
                {
                    "path": "weights.bin",
                    "file_root": "b" * 64,
                    "size_bytes": 20,
                    "seeders": 2,
                    "leechers": 1,
                }
            ],
        }
    ],
    "evict": ["c" * 64],
}


class _Answer:
    def __init__(self, body):
        self._body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return self._body


class PlanRequest(unittest.TestCase):
    def request_plan(self, holding, budget=1_000, response=None, key=None, policy=None):
        seen = {}

        def fake_request(url, timeout, *, method=None, headers=None, data=None):
            seen.update(url=url, timeout=timeout, method=method, headers=headers, data=data)
            if isinstance(response, BaseException):
                raise response
            return _Answer(response if response is not None else json.dumps(PLAN).encode())

        def fake_read_key():
            if isinstance(key, BaseException):
                raise key
            return key

        with mock.patch.object(plan, "request", fake_request), mock.patch.object(plan, "read_key", fake_read_key):
            result = plan.fetch(budget, holding, policy=policy)
        return result, seen

    def assert_unavailable(self, response, message):
        with self.assertRaises(plan.Unavailable) as caught:
            self.request_plan(["a" * 64], response=response)
        self.assertIn(message, str(caught.exception))

    def test_the_request_is_a_post_with_a_json_body(self):
        roots = [f"{i:064x}" for i in range(5)]
        _, seen = self.request_plan(roots, budget=10_000)
        self.assertEqual(seen["url"], f"{API}/api/smart-seed/plan")
        self.assertEqual(seen["method"], "POST")
        self.assertEqual(seen["headers"], {"Content-Type": "application/json"})
        self.assertEqual(json.loads(seen["data"]), {"budget_bytes": 10_000, "holding": roots})

    def test_a_saved_key_is_sent_as_a_bearer_token(self):
        _, seen = self.request_plan(["a" * 64], key="saved-key")
        self.assertEqual(seen["headers"]["Authorization"], "Bearer saved-key")
        self.assertEqual(seen["headers"]["Content-Type"], "application/json")

    def test_no_saved_key_sends_no_authorization_header(self):
        _, seen = self.request_plan(["a" * 64])
        self.assertNotIn("Authorization", seen["headers"])

    def test_an_unreadable_key_file_still_sends_the_request(self):
        _, seen = self.request_plan(["a" * 64], key=OSError("permission denied"))
        self.assertNotIn("Authorization", seen["headers"])
        self.assertEqual(json.loads(seen["data"]), {"budget_bytes": 1_000, "holding": ["a" * 64]})

    def test_every_unique_holding_root_is_sent_whole(self):
        roots = [f"{i:064x}" if i % 2 else f"{i:040x}" for i in range(1_000)]
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            _, seen = self.request_plan(roots)
        body = json.loads(seen["data"])
        self.assertEqual(body["holding"], roots)
        self.assertEqual(len(body["holding"]), 1_000)
        self.assertGreater(len(seen["data"]), 8_000)
        self.assertEqual(seen["url"], f"{API}/api/smart-seed/plan")
        self.assertEqual(output.getvalue(), "")

    def test_duplicates_are_sent_once(self):
        roots = ["a" * 64, "a" * 64, "b" * 64, "a" * 64]
        _, seen = self.request_plan(roots)
        self.assertEqual(json.loads(seen["data"])["holding"], ["a" * 64, "b" * 64])

    def test_an_empty_holding_is_sent_as_an_empty_array(self):
        _, seen = self.request_plan([])
        self.assertEqual(json.loads(seen["data"]), {"budget_bytes": 1_000, "holding": []})

    def test_the_answer_is_parsed_into_typed_records(self):
        result, _ = self.request_plan(["a" * 64])
        self.assertEqual(result.budget_bytes, 1_000)
        self.assertEqual(result.allocated_bytes, 20)
        self.assertEqual(result.evict, ("c" * 64,))
        model = result.models[0]
        self.assertEqual((model.repo_id, model.infohash, model.reason), ("org/model", "a" * 40, "endangered"))
        self.assertEqual(model.files[0].path, "weights.bin")
        self.assertEqual(model.files[0].file_root, "b" * 64)
        self.assertEqual(model.files[0].size_bytes, 20)

    def parsed(self, **fields):
        return self.request_plan([], response=json.dumps(PLAN | fields).encode())[0]

    def test_evict_entries_are_objects_or_plain_roots(self):
        self.assertEqual(self.parsed(evict=[{"file_root": "d" * 64}, "e" * 64]).evict, ("d" * 64, "e" * 64))

    def test_evict_entries_that_name_no_file_are_dropped(self):
        entries = [
            f" {'d' * 64}\n",
            "",
            "  ",
            {},
            {"file_root": None},
            {"file_root": " "},
            {"file_root": 7},
            None,
            7,
            [],
        ]
        self.assertEqual(self.parsed(evict=entries).evict, ("d" * 64,))
        for evict in (None, {}, "d" * 64, 7):
            with self.subTest(evict=evict):
                self.assertEqual(self.parsed(evict=evict).evict, ())

    def test_the_eviction_expiry_is_an_aware_utc_time(self):
        expected = datetime(2026, 12, 26, 20, 10, tzinfo=UTC)
        for value in (
            "2026-12-26T20:10:00Z",
            "2026-12-26T20:10:00.000Z",
            "2026-12-26T22:10:00+02:00",
            "2026-12-26T20:10:00",
        ):
            with self.subTest(value=value):
                expiry = self.parsed(evict_expires_at=value).evict_expires_at
                self.assertEqual((expiry, expiry.tzinfo), (expected, UTC))

    def test_no_readable_expiry_is_none(self):
        self.assertIsNone(self.parsed().evict_expires_at)
        for value in (None, "", "soon", "2026-13-40T00:00:00Z", 1_798_000_000, "0001-01-01T00:00:00+02:00"):
            with self.subTest(value=value):
                self.assertIsNone(self.parsed(evict_expires_at=value).evict_expires_at)

    def test_evict_deadline_is_measured_from_the_server_generated_at(self):
        with mock.patch.object(plan.time, "monotonic", return_value=500.0):
            result = self.parsed(
                generated_at="2026-12-26T20:00:00Z",
                evict_expires_at="2026-12-26T20:10:00Z",
            )
        self.assertEqual(result.evict_deadline, 1100.0)
        self.assertEqual(result.evict_expires_at, datetime(2026, 12, 26, 20, 10, tzinfo=UTC))

    def test_an_expiry_at_or_before_generated_at_is_already_expired(self):
        cases = (("2026-12-26T20:00:00Z", 500.0), ("2026-12-26T19:50:00Z", -100.0))
        for expires, deadline in cases:
            with self.subTest(expires=expires), mock.patch.object(plan.time, "monotonic", return_value=500.0):
                result = self.parsed(
                    generated_at="2026-12-26T20:00:00Z",
                    evict_expires_at=expires,
                )
            self.assertEqual(result.evict_deadline, deadline)
            self.assertLessEqual(result.evict_deadline, 500.0)

    def test_without_generated_at_the_deadline_is_none_and_the_expiry_is_kept(self):
        with mock.patch.object(plan.time, "monotonic", return_value=500.0):
            result = self.parsed(evict_expires_at="2026-12-26T20:10:00Z")
        self.assertIsNone(result.evict_deadline)
        self.assertEqual(result.evict_expires_at, datetime(2026, 12, 26, 20, 10, tzinfo=UTC))

    def test_a_policy_is_sent_as_given(self):
        policy = {"max_account_copies": 2, "file_size_gb": [0.5, 20.0], "avoid_authors": ["org"]}
        _, seen = self.request_plan([], policy=policy)
        self.assertEqual(json.loads(seen["data"])["policy"], policy)

    def test_no_policy_is_left_out(self):
        for policy in (None, {}):
            with self.subTest(policy=policy):
                _, seen = self.request_plan([], policy=policy)
                self.assertNotIn("policy", json.loads(seen["data"]))

    def test_a_missing_endpoint_is_unavailable(self):
        error = urllib.error.HTTPError(f"{API}/api/smart-seed/plan", 404, "Not Found", {}, None)
        self.assert_unavailable(error, "POST /api/smart-seed/plan is not deployed")

    def test_a_server_error_is_unavailable(self):
        error = urllib.error.HTTPError(f"{API}/api/smart-seed/plan", 503, "Unavailable", {}, None)
        self.assert_unavailable(error, "the server answered 503")

    def test_a_refused_request_is_unavailable(self):
        error = urllib.error.HTTPError(f"{API}/api/smart-seed/plan", 400, "Bad Request", {}, None)
        self.assert_unavailable(error, "refused the Smart Seeding plan request (HTTP 400)")

    def test_an_unreachable_site_is_unavailable(self):
        self.assert_unavailable(OSError("connection refused"), "could not reach the Smart Seeding plan")

    def test_a_body_that_is_not_json_is_unavailable(self):
        self.assert_unavailable(b"not json", "could not reach the Smart Seeding plan")

    def test_a_malformed_answer_is_unavailable(self):
        self.assert_unavailable(json.dumps({"models": []}).encode(), "budget_bytes is missing or not a number")


if __name__ == "__main__":
    unittest.main()

"""GET /api/licenses/check: the site's verdict on a repo's license, including an inherited base-model one."""

import json
import unittest
import urllib.error
import urllib.parse
from unittest import mock

from pirateface.client import api
from pirateface.client.api import endpoints, transport

COMMIT = "c" * 40
VERDICT = {
    "allowed": True,
    "status": "allowed",
    "license": "mit",
    "path": None,
    "reason": None,
    "inheritedFrom": "org/base",
}


class LicenseCheck(unittest.TestCase):
    def test_queries_the_encoded_repo_and_revision(self):
        with mock.patch.object(endpoints, "_get_json", return_value=VERDICT) as get_json:
            self.assertEqual(api.license_check("org/model", COMMIT), VERDICT)
        query = urllib.parse.urlencode({"repo": "org/model", "revision": COMMIT})
        get_json.assert_called_once_with(f"/api/licenses/check?{query}", 15)

    def test_timeout_is_forwarded(self):
        with mock.patch.object(endpoints, "_get_json", return_value=VERDICT) as get_json:
            api.license_check("org/model", COMMIT, 7)
        get_json.assert_called_once_with(
            f"/api/licenses/check?{urllib.parse.urlencode({'repo': 'org/model', 'revision': COMMIT})}", 7
        )

    def test_an_unavailable_or_malformed_answer_is_none(self):
        for answer in (
            {"allowed": False, "status": "unavailable", "license": "", "path": None, "reason": None},
            {"status": "weird"},
            {},
            None,
            [],
            "allowed",
        ):
            with self.subTest(answer=answer), mock.patch.object(endpoints, "_get_json", return_value=answer):
                self.assertIsNone(api.license_check("org/model", COMMIT))

    def test_network_and_http_errors_are_none(self):
        url = f"{api.API}/api/licenses/check"
        errors = (
            urllib.error.HTTPError(url, 429, "rate limited", {}, None),
            urllib.error.HTTPError(url, 503, "unavailable", {}, None),
            urllib.error.URLError("offline"),
            TimeoutError("timed out"),
            json.JSONDecodeError("no json", "", 0),
        )
        for error in errors:
            with self.subTest(error=error), mock.patch.object(transport, "_http_request_json", side_effect=error):
                self.assertIsNone(api.license_check("org/model", COMMIT))

    def test_an_error_status_is_none(self):
        for status in (429, 503):
            with (
                self.subTest(status=status),
                mock.patch.object(transport, "_http_request_json", return_value=(status, VERDICT)),
            ):
                self.assertIsNone(api.license_check("org/model", COMMIT))


if __name__ == "__main__":
    unittest.main()

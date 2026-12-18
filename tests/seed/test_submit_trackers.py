import io
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from pirateface.seed.submit import command


class SubmissionTrackerTests(unittest.TestCase):
    def test_public_only_response_retries_and_recovers(self):
        public = command.api.TRACKERS
        account = [*public, "http://tracker.pirateface.co:6970/example/announce"]
        stderr = io.StringIO()
        with (
            patch.object(command.api, "trackers", side_effect=[public, account]) as fetch,
            patch.object(command.time, "sleep") as sleep,
            redirect_stderr(stderr),
        ):
            self.assertEqual(command._submission_trackers("test-key"), account)
        self.assertEqual(fetch.call_count, 2)
        sleep.assert_called_once_with(1)
        self.assertIn("Retrying", stderr.getvalue())
        self.assertNotIn("Continuing with public", stderr.getvalue())

    def test_exhausted_retries_warn_about_profile_attribution(self):
        public = command.api.TRACKERS
        stderr = io.StringIO()
        with (
            patch.object(command.api, "trackers", return_value=public) as fetch,
            patch.object(command.time, "sleep"),
            redirect_stderr(stderr),
        ):
            self.assertEqual(command._submission_trackers("test-key"), public)
        self.assertEqual(fetch.call_count, 3)
        self.assertIn("Seeding may not appear on your profile", stderr.getvalue())
        self.assertNotIn("test-key", stderr.getvalue())

    def test_unkeyed_build_uses_public_trackers_without_retry(self):
        with patch.object(command.api, "trackers") as fetch:
            self.assertEqual(command._submission_trackers(None), command.api.TRACKERS)
        fetch.assert_not_called()

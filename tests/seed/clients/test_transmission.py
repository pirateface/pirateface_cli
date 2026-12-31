"""Tests for the Transmission RPC client."""

import io
import json
import os
import unittest
import urllib.error
from unittest import mock

from pirateface.seed.clients import LoginRefused, Transmission

ARGUMENTS = {"rpc-version": 17}


def _error(code, headers=None):
    fp = io.BytesIO(b"")
    return urllib.error.HTTPError("http://tr", code, "error", headers or {}, fp), fp


def _client(version=17):
    client = Transmission.__new__(Transmission)
    client.url = "http://tr:9091/transmission/rpc"
    client.headers = {"Content-Type": "application/json"}
    client.version = version
    return client


class HostNormalization(unittest.TestCase):
    def url_for(self, host):
        env = {} if host is None else {"TR_HOST": host}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(Transmission, "rpc", return_value=dict(ARGUMENTS)) as rpc,
        ):
            client = Transmission()
        rpc.assert_called_once_with("session-get", {"fields": ["rpc-version"]})
        return client.url

    def test_tr_host_is_normalized_to_the_rpc_url(self):
        cases = [
            (None, "http://localhost:9091/transmission/rpc"),
            ("", "http://localhost:9091/transmission/rpc"),
            ("box:9091", "http://box:9091/transmission/rpc"),
            ("http://box:9091", "http://box:9091/transmission/rpc"),
            ("https://box:9091/", "https://box:9091/transmission/rpc"),
            ("HTTP://box:9091", "HTTP://box:9091/transmission/rpc"),
            ("HTTPS://box:9091/", "HTTPS://box:9091/transmission/rpc"),
            ("httpbox:9091", "http://httpbox:9091/transmission/rpc"),
            ("httpsbox:9091/", "http://httpsbox:9091/transmission/rpc"),
            ("box:9091///", "http://box:9091/transmission/rpc"),
            ("box:9091/rpc", "http://box:9091/rpc"),
            ("box:9091/rpc/", "http://box:9091/rpc"),
            ("https://box:9091/transmission/rpc/", "https://box:9091/transmission/rpc"),
        ]
        for host, expected in cases:
            with self.subTest(host=host):
                self.assertEqual(self.url_for(host), expected)


class ErrorHandling(unittest.TestCase):
    def test_a_401_closes_the_error_and_refuses_the_login(self):
        client = _client()
        error, fp = _error(401)
        with (
            mock.patch("pirateface.seed.clients.transmission._http_open_request", side_effect=error),
            self.assertRaisesRegex(LoginRefused, "refused the login"),
        ):
            client.rpc("session-get", {})
        self.assertTrue(fp.closed)

    def test_a_redirect_closes_the_error_and_names_the_location(self):
        client = _client()
        error, fp = _error(302, {"Location": "http://other:9091/transmission/rpc"})
        with (
            mock.patch("pirateface.seed.clients.transmission._http_open_request", side_effect=error),
            self.assertRaisesRegex(LoginRefused, "http://other:9091"),
        ):
            client.rpc("session-get", {})
        self.assertTrue(fp.closed)

    def test_a_409_without_a_session_id_closes_the_error(self):
        client = _client()
        error, fp = _error(409)
        with (
            mock.patch("pirateface.seed.clients.transmission._http_open_request", side_effect=error),
            self.assertRaisesRegex(RuntimeError, "no X-Transmission-Session-Id"),
        ):
            client.rpc("session-get", {})
        self.assertTrue(fp.closed)

    def test_a_409_with_a_session_id_closes_the_error_and_retries(self):
        client = _client()
        error, fp = _error(409, {"X-Transmission-Session-Id": "sid"})
        reply = io.BytesIO(json.dumps({"result": "success", "arguments": {"ok": 1}}).encode())
        opened = []

        def open_request(url, timeout, *, headers, data, method, policy):
            opened.append((url, dict(headers), policy))
            if len(opened) == 1:
                raise error
            return reply

        with mock.patch("pirateface.seed.clients.transmission._http_open_request", side_effect=open_request):
            self.assertEqual(client.rpc("torrent-get", {"ids": [1]}), {"ok": 1})
        self.assertTrue(fp.closed)
        self.assertEqual(len(opened), 2)
        self.assertNotIn("X-Transmission-Session-Id", opened[0][1])
        self.assertEqual(opened[1][1]["X-Transmission-Session-Id"], "sid")


class TrackerList(unittest.TestCase):
    MINE = "https://tracker.pirateface.co:6970/" + "a" * 32 + "/announce"
    OLD = "https://tracker.pirateface.co:6970/" + "b" * 32 + "/announce"

    def update(self, client, trackers):
        calls = []

        def rpc(method, args):
            calls.append((method, args))
            if method == "torrent-get":
                return {"torrents": [{"id": 7, "trackers": trackers}]}
            return {}

        client.rpc = rpc
        result = client.update_trackers(self.MINE)
        return result, calls

    def test_an_empty_kept_tracker_list_is_only_the_new_tracker(self):
        result, calls = self.update(_client(), [{"tier": 0, "announce": self.OLD}])
        self.assertEqual(result, (1, 0, 0, ""))
        self.assertEqual(
            [args for method, args in calls if method == "torrent-set"],
            [{"ids": [7], "trackerList": self.MINE}],
        )
        self.assertEqual([args for method, args in calls if method == "torrent-reannounce"], [{"ids": [7]}])

    def test_kept_trackers_stay_before_the_new_tracker(self):
        trackers = [
            {"tier": 0, "announce": self.OLD},
            {"tier": 0, "announce": "udp://tracker.test:6969/announce"},
            {"tier": 1, "announce": "udp://other.test:6969/announce"},
        ]
        _, calls = self.update(_client(), trackers)
        expected = "udp://tracker.test:6969/announce\n\nudp://other.test:6969/announce\n\n" + self.MINE
        self.assertEqual(
            [args for method, args in calls if method == "torrent-set"],
            [{"ids": [7], "trackerList": expected}],
        )

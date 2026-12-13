"""Unit tests for the shared torrent client abstraction in pirateface.seed.clients."""

import io
import unittest
from contextlib import redirect_stdout
from unittest import mock

from pirateface.seed import clients
from pirateface.seed.clients import LoginRefused, QBittorrent, Spill, Transmission
from pirateface.seed.user import SeedError

BASE_METHODS = ("has", "add", "update_trackers", "torrents_named")
V2_METHODS = (
    *BASE_METHODS,
    "torrents",
    "trackers",
    "export",
    "find",
    "revive",
    "all_infohashes",
    "add_magnet",
    "add_magnets",
    "add_paused_and_recheck",
    "remove",
    "force_start",
    "add_tracker",
)


class _FakeClient:
    def __init__(self, name, *, present=(), revive_result=False, add_error=None):
        self.name = name
        self.present = set(present)
        self.revive_result = revive_result
        self.add_error = add_error
        self.added = []
        self.revived = []

    def has(self, infohash):
        return infohash in self.present

    def revive(self, infohash):
        self.revived.append(infohash)
        return self.revive_result

    def add(self, data, save_dir):
        if self.add_error:
            raise self.add_error
        self.added.append((data, save_dir))


class ClientAbstractionTests(unittest.TestCase):
    def test_v2_clients_precedence_and_contract(self):
        self.assertEqual(clients.V2_CLIENTS, (QBittorrent, Spill))
        for cls in (Transmission, QBittorrent, Spill):
            with self.subTest(client=cls.__name__):
                self.assertTrue(getattr(cls, "name", ""))
                for method in BASE_METHODS:
                    self.assertTrue(callable(getattr(cls, method, None)), f"{cls.__name__}.{method}")
        for cls in clients.V2_CLIENTS:
            with self.subTest(v2_client=cls.__name__):
                for method in V2_METHODS:
                    self.assertTrue(callable(getattr(cls, method, None)), f"{cls.__name__}.{method}")

    def test_v2_client_selection_and_precedence(self):
        qbt = mock.create_autospec(QBittorrent, instance=True)
        spill = mock.create_autospec(Spill, instance=True)
        tr = mock.create_autospec(Transmission, instance=True)

        with mock.patch.object(clients, "running", return_value=[tr, qbt, spill]):
            self.assertIs(clients.v2_client(), qbt)

        with mock.patch.object(clients, "running", return_value=[tr, spill]):
            self.assertIs(clients.v2_client(), spill)

        with mock.patch.object(clients, "running", return_value=[tr]):
            self.assertIsNone(clients.v2_client())

    def test_v2_client_or_fail_precedence_and_fallback(self):
        qbt = object()
        spill = object()

        with mock.patch.object(clients, "V2_CLIENTS", (lambda: qbt, lambda: spill)):
            self.assertIs(clients.v2_client_or_fail(), qbt)

        def fail_connect():
            raise OSError("unreachable")

        with mock.patch.object(clients, "V2_CLIENTS", (fail_connect, lambda: spill)):
            self.assertIs(clients.v2_client_or_fail(), spill)

        with (
            mock.patch.object(clients, "V2_CLIENTS", (fail_connect, fail_connect)),
            self.assertRaisesRegex(SeedError, "not reachable"),
        ):
            clients.v2_client_or_fail()

    def test_v2_client_or_fail_surfaces_login_refused(self):
        def refused_qbt():
            raise LoginRefused("qBittorrent refused the login")

        def old_spill():
            raise LoginRefused("spill 0.7.6 is too old; upgrade to spill >= 0.8.4")

        def unreachable():
            raise OSError("down")

        # Surfaces qBittorrent refusal when no other v2 client answers.
        with (
            mock.patch.object(clients, "V2_CLIENTS", (refused_qbt, unreachable)),
            self.assertRaisesRegex(SeedError, "qBittorrent refused"),
        ):
            clients.v2_client_or_fail()

        # Surfaces spill refusal (e.g. outdated version) when qBittorrent is unreachable.
        with (
            mock.patch.object(clients, "V2_CLIENTS", (unreachable, old_spill)),
            self.assertRaisesRegex(SeedError, "0.7.6"),
        ):
            clients.v2_client_or_fail()

        # Falls through to spill if qBittorrent refused login but spill is healthy.
        healthy_spill = object()
        with mock.patch.object(clients, "V2_CLIENTS", (refused_qbt, lambda: healthy_spill)):
            self.assertIs(clients.v2_client_or_fail(), healthy_spill)

    def test_running_skips_unreachable_and_prints_login_refused(self):
        spill = object()
        buf = io.StringIO()
        with (
            mock.patch.object(clients, "Transmission", side_effect=OSError("not running")),
            mock.patch.object(clients, "QBittorrent", side_effect=LoginRefused("bad password")),
            mock.patch.object(clients, "Spill", return_value=spill),
            redirect_stdout(buf),
        ):
            found = clients.running()

        self.assertEqual(found, [spill])
        self.assertIn("bad password", buf.getvalue())

    def test_add_respects_prefer_revives_stuck_and_reports_refusals(self):
        class _FakeTr(_FakeClient):
            pass

        class _FakeV2(_FakeClient):
            pass

        tr = _FakeTr("Transmission")
        v2 = _FakeV2("spill")
        with mock.patch.object(clients, "running", return_value=[tr, v2]):
            msg = clients.add(b"data", "/save", "h1", prefer=(_FakeV2,))
        self.assertIn("spill", msg)
        self.assertEqual(v2.added, [(b"data", "/save")])
        self.assertEqual(tr.added, [])

        stuck = _FakeV2("spill", present={"h1"}, revive_result=True)
        with mock.patch.object(clients, "running", return_value=[stuck]):
            msg = clients.add(b"data", "/save", "h1")
        self.assertIn("rechecking", msg)
        self.assertEqual(stuck.revived, ["h1"])

        broken = _FakeV2("spill", add_error=RuntimeError("disk full"))
        with (
            mock.patch.object(clients, "running", return_value=[broken]),
            self.assertRaisesRegex(SeedError, "disk full"),
        ):
            clients.add(b"data", "/save", "h1")

    def test_is_pirateface_matches_site_trackers(self):
        self.assertTrue(clients.is_pirateface(["https://tracker.pirateface.co/announce"]))
        self.assertTrue(clients.is_pirateface(["udp://tracker.pirateface.co:6969/announce"]))
        self.assertFalse(clients.is_pirateface(["https://example.org/announce"]))
        self.assertFalse(clients.is_pirateface([]))


if __name__ == "__main__":
    unittest.main()

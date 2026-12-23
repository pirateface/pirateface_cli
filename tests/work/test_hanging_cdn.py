"""pf work reads past CDN addresses that accept a connection and then send nothing.

Local servers only: Hugging Face is one HTTP server, and the CDN is one hostname whose addresses 127.0.0.2 and up
are TLS servers that each behave in their own way."""

import contextlib
import hashlib
import http.server
import io
import os
import socket
import ssl
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from pirateface._internal import http as pf_http
from pirateface.work import source
from pirateface.work.errors import WorkUnreachable

HOST = "cdn.test"
CERTIFICATE = Path(__file__).with_name("cdn_test.pem")  # self-signed for cdn.test; its key is public
DATA = bytes(range(256)) * 160  # 40,960 bytes
SPAN = 10_000
WAIT = 0.4
LINE = "Hugging Face's download server isn't responding, trying another one"


class Quiet(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # clients hang up on purpose


class Hub(http.server.BaseHTTPRequestHandler):
    """Redirects every request to the CDN link, after the (seconds, status) answers in failures."""

    def do_GET(self):
        self.server.seen.append(self.headers["Authorization"])
        if self.server.failures:
            seconds, status = self.server.failures.pop(0)
            self.server.released.wait(seconds)
            return self.send_error(status)
        self.send_response(302)
        self.send_header("Location", f"{self.server.link}?signature={len(self.server.seen)}")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args):
        pass


class Address(http.server.BaseHTTPRequestHandler):
    """One CDN address: works, hangs, stops halfway through a body, or is slow."""

    def do_GET(self):
        server = self.server
        server.seen.append((self.path, self.headers["Range"], self.headers["Host"], self.headers["Authorization"]))
        if refusals := server.refusals.get(self.path):
            return self.send_error(refusals.pop(0))
        if server.mode == "hangs":
            server.released.wait(10)
            return
        start, end = map(int, self.headers["Range"].removeprefix("bytes=").split("-"))
        end = min(end, len(DATA) - 1)
        body = DATA[start : end + 1]
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {start}-{end}/{len(DATA)}")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if server.mode == "stops halfway":
            self.wfile.write(body[: len(body) // 2])
            server.released.wait(10)
        elif server.mode == "slow":
            for at in range(0, len(body), 2500):
                time.sleep(WAIT / 2)
                self.wfile.write(body[at : at + 2500])
        else:
            self.wfile.write(body)

    def log_message(self, *args):
        pass


class Proxy(http.server.BaseHTTPRequestHandler):
    """Tunnels every CONNECT to one address."""

    def do_CONNECT(self):
        self.server.seen.append(self.path)
        with socket.create_connection(self.server.target) as upstream:
            self.send_response(200)
            self.end_headers()
            threading.Thread(target=pump, args=(self.connection, upstream), daemon=True).start()
            pump(upstream, self.connection)

    def log_message(self, *args):
        pass


def pump(source_socket, sink):
    with contextlib.suppress(OSError):
        while data := source_socket.recv(65536):
            sink.sendall(data)


class HangingCdn(unittest.TestCase):
    def setUp(self):
        self.released = threading.Event()
        self.names = []  # the SNI names the CDN was asked for
        self.hub = self.serve(("127.0.0.1", 0), Hub)
        hf = f"http://127.0.0.1:{self.hub.server_port}"
        values = {"HF": hf, "SPAN": SPAN, "CDN_TIMEOUT": WAIT, "TIMEOUT": 3 * WAIT, "_backoff": lambda attempt: 0.01}
        for name, value in values.items():
            self.enterContext(mock.patch.object(source, name, value))
        self.enterContext(mock.patch.dict(os.environ, {"HF_TOKEN": "secret", "no_proxy": "*"}))
        self.new_openers()

    def new_openers(self):
        """Every opener is new, trusts the test certificate and sees the current proxy settings."""
        context = ssl.create_default_context(cafile=CERTIFICATE)
        self.enterContext(mock.patch.object(urllib.request.HTTPSHandler, "__init__", trusting(context)))
        openers = {
            pf_http.NO_REDIRECTS: urllib.request.build_opener(pf_http.NoRedirects()),
            pf_http.SAME_HOST_AUTH: urllib.request.build_opener(pf_http.SameHostAuth()),
        }
        self.enterContext(mock.patch.dict(pf_http._OPENERS, openers))
        if hasattr(pf_http, "_work_opener"):
            from pirateface._internal import hanging

            pf_http._work_opener.cache_clear()
            self.addCleanup(pf_http._work_opener.cache_clear)
            self.enterContext(mock.patch.object(hanging, "_marks", {}))
            self.enterContext(mock.patch.object(hanging, "_last_report", float("-inf")))

    def serve(self, address, handler):
        server = Quiet(address, handler)
        server.seen, server.released, server.failures = [], self.released, []
        if handler is Address:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(CERTIFICATE)
            context.sni_callback = lambda sock, name, ctx: self.names.append(name)
            server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(self.released.set)
        return server

    def cdn(self, *modes):
        """Servers on 127.0.0.2 and up, one per mode, which HOST resolves to in this order."""
        servers, port = [], 0
        for number, mode in enumerate(modes, 2):
            servers.append(self.serve((f"127.0.0.{number}", port), Address))
            servers[-1].mode, servers[-1].refusals = mode, {}
            port = servers[-1].server_port
        self.hub.link = f"https://{HOST}:{port}/file"
        real = socket.getaddrinfo

        def resolve(host, *args, **kwargs):
            if host != HOST:
                return real(host, *args, **kwargs)
            return [found for s in servers for found in real(s.server_address[0], *args, **kwargs)]

        self.enterContext(mock.patch.object(socket, "getaddrinfo", resolve))
        return servers

    def read(self, connections=1):
        """What pf work read, and what it printed."""
        out, ended = io.StringIO(), []
        with (
            contextlib.redirect_stdout(out),
            source.open_file(
                "org/model",
                "main",
                "f",
                lambda n: None,
                lambda *a: ended.append(a),
                expected_size=len(DATA),
                connections=connections,
            ) as stream,
        ):
            data = b"".join(iter(lambda: stream.read(16384), b""))
        self.assertEqual(data, DATA)
        self.assertEqual(ended, [("f", hashlib.sha256(DATA).hexdigest(), len(DATA))])
        return out.getvalue()

    def test_a_hanging_address_is_tried_once_and_reported_once(self):
        hanging, working = self.cdn("hangs", "works")
        self.assertEqual(self.read().count(LINE), 1)
        self.assertEqual(self.read(connections=4).count(LINE), 0)  # the next file, still the same outage
        self.assertEqual(len(hanging.seen), 1)
        self.assertEqual(len(working.seen), 10)

    def test_the_retry_asks_the_same_link_and_range_under_the_same_name(self):
        hanging, working = self.cdn("hangs", "works")
        self.read()
        self.assertEqual(hanging.seen[0], working.seen[0])
        path, wanted, host, token = working.seen[0]
        self.assertEqual((path, wanted), ("/file?signature=1", f"bytes=0-{SPAN - 1}"))
        self.assertEqual(host, f"{HOST}:{working.server_port}")
        self.assertEqual(set(self.names), {HOST})
        self.assertEqual(self.hub.seen, ["Bearer secret"])  # one request, and only this host gets the token
        self.assertEqual({seen[3] for seen in hanging.seen + working.seen}, {None}, token)

    def test_a_certificate_for_another_name_is_refused(self):
        self.cdn("works")
        self.hub.link = self.hub.link.replace(HOST, "127.0.0.2")
        with self.assertRaisesRegex(WorkUnreachable, "certificate verify failed"):
            self.read()

    def test_a_body_that_stops_halfway_goes_on_from_another_address(self):
        stopping, working = self.cdn("stops halfway", "works")
        with mock.patch.object(source, "CHUNK", 1000):
            self.assertEqual(self.read().count(LINE), 1)
        self.assertEqual(len(stopping.seen), 1)
        self.assertEqual(working.seen[0][1], f"bytes={SPAN // 2}-{SPAN - 1}")

    def test_a_slow_address_is_kept(self):
        slow, working = self.cdn("slow", "works")
        self.assertNotIn(LINE, self.read())
        self.assertEqual((len(slow.seen), len(working.seen)), (5, 0))

    def test_when_every_address_hangs_the_error_says_so_and_the_next_try_can_succeed(self):
        servers = self.cdn("hangs", "hangs", "hangs")
        with self.assertRaisesRegex(WorkUnreachable, "isn't responding on any address pf tried"):
            self.read()
        self.assertTrue(all(server.seen for server in servers))
        for server in servers:
            server.mode = "works"
        self.read()

    def test_a_proxy_still_picks_the_address(self):
        (working,) = self.cdn("works")
        proxy = self.serve(("127.0.0.1", 0), Proxy)
        proxy.target = working.server_address
        proxies = {"https_proxy": f"http://127.0.0.1:{proxy.server_port}", "no_proxy": "127.0.0.1"}
        self.enterContext(mock.patch.dict(os.environ, proxies))
        self.new_openers()
        self.read()
        self.assertEqual(proxy.seen, [f"{HOST}:{working.server_port}"] * 5)

    def dial(self, drops=(), most=30):
        """Record the CDN addresses pf connects to. Those in drops never answer. Fail a loop without an end."""
        real, dialed = socket.create_connection, []

        def connect(address, timeout, *args, **kwargs):
            if address[0] != "127.0.0.1":
                dialed.append(address[0])
                self.assertLess(len(dialed), most, "pf kept trying")
            if address[0] in drops:
                time.sleep(timeout)
                raise TimeoutError("timed out")
            return real(address, timeout, *args, **kwargs)

        self.enterContext(mock.patch.object(socket, "create_connection", connect))
        return dialed

    def test_a_hanging_and_a_refusing_address_end_in_an_error(self):
        hanging, refusing = self.cdn("hangs", "works")
        refusing.shutdown()
        refusing.server_close()
        self.dial()
        with self.assertRaisesRegex(WorkUnreachable, "isn't responding"):
            self.read()
        # One more than ATTEMPTS: after the first hang pf does not know yet that the other address refuses.
        self.assertEqual(len(hanging.seen), source.ATTEMPTS + 1)

    def test_addresses_that_drop_every_connection_end_in_an_error(self):
        self.cdn(*["works"] * 12)
        dialed = self.dial(drops={f"127.0.0.{n}" for n in range(2, 14)})
        with (
            mock.patch("pirateface._internal.hanging.MARK_SECONDS", 3 * WAIT),
            self.assertRaisesRegex(WorkUnreachable, "isn't responding"),
        ):
            self.read()
        self.assertEqual(len(dialed), source.FREE_RETRIES + source.ATTEMPTS)

    def test_a_link_that_fails_is_replaced(self):
        for refusals in ([503, 403], [403]):
            with self.subTest(refusals=refusals):
                self.hub.seen.clear()
                (working,) = self.cdn("works")
                working.refusals["/file?signature=1"] = refusals
                self.read()
                self.assertEqual(self.hub.seen, ["Bearer secret"] * 2)
                self.assertEqual({seen[3] for seen in working.seen}, {None})

    def test_a_new_link_that_is_refused_too_is_an_answer(self):
        (working,) = self.cdn("works")
        working.refusals = {f"/file?signature={n}": [403] for n in (1, 2, 3)}
        with self.assertRaisesRegex(source._Refused, "403"):
            self.read()
        self.assertEqual(len(self.hub.seen), 2)

    def test_a_hang_at_hugging_face_itself_ends_after_the_attempts(self):
        (working,) = self.cdn("works")
        self.hub.failures = [(10, 504)] * 5
        started = time.monotonic()
        with self.assertRaisesRegex(WorkUnreachable, "could not open f on Hugging Face"):
            self.read()
        self.assertLess(time.monotonic() - started, source.ATTEMPTS * source.TIMEOUT + 2)
        self.assertEqual((len(self.hub.seen), len(working.seen)), (source.ATTEMPTS, 0))

    def test_a_server_error_does_not_mark_the_address(self):
        failing, other = self.cdn("works", "works")
        failing.refusals = {"/file?signature=1": [500], "/file?signature=2": [502]}
        self.assertNotIn(LINE, self.read())
        self.assertEqual((len(failing.seen), len(other.seen)), (7, 0))

    def test_slow_server_errors_and_hangs_together_use_up_the_attempts(self):
        hanging, failing = self.cdn("hangs", "works")
        failing.refusals = {f"/file?signature={n}": [504] for n in range(1, 9)}
        self.hub.failures = [(2 * WAIT, 504)]
        self.dial()
        with self.assertRaisesRegex(WorkUnreachable, "504"):
            self.read()
        self.assertEqual(len(self.hub.seen), source.ATTEMPTS)
        self.assertEqual((len(hanging.seen), len(failing.seen)), (1, 2))

    def test_an_address_that_recovers_is_used_again(self):
        first, second = self.cdn("hangs", "works")
        self.read()
        first.mode, second.mode = "works", "hangs"
        first.seen.clear()
        self.read()
        self.assertEqual(len(first.seen), 5)


def trusting(context):
    def init(self, debuglevel=None, context_=None, check_hostname=None):
        urllib.request.AbstractHTTPHandler.__init__(self, 0)
        self._context = context

    return init


if __name__ == "__main__":
    unittest.main()

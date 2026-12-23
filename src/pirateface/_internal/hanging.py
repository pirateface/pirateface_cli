"""HTTPS connections that avoid the addresses of a host that accept a connection and then send nothing.

Every connection of the process shares the marks. One is for an address and a file: on Hugging Face's CDN an
address can hang for one file and serve the next."""

import http.client
import socket
import threading
import time
import urllib.parse
import urllib.request

MARK_SECONDS = 180.0
OUTAGE_SECONDS = 600.0  # hangs closer together than this are one outage

_lock = threading.Lock()
_marks = {}  # (address, URL path) -> when it hung
_last_report = float("-inf")


class Hanging(TimeoutError):
    """An address sent nothing within the timeout. another: an address not marked for this file is left."""

    def __init__(self, another):
        super().__init__("the server sent nothing")
        self.another = another


def new_outage():
    """True for the first hang the caller reports, and again only after OUTAGE_SECONDS without one."""
    global _last_report
    with _lock:
        now = time.monotonic()
        new, _last_report = now - _last_report > OUTAGE_SECONDS, now
        return new


def _prune():
    now = time.monotonic()
    for key in [key for key, since in _marks.items() if now - since >= MARK_SECONDS]:
        del _marks[key]


class _Connection(http.client.HTTPSConnection):
    """Only the address is chosen here: SNI, the certificate check and the Host header use the hostname."""

    def __init__(self, *args, file, **kwargs):
        super().__init__(*args, **kwargs)
        self._file, self._known, self._address, self._dialed = file, [], None, 0.0
        self._create_connection = self._dial  # called by HTTPConnection.connect

    def _dial(self, address, timeout, source_address):
        """socket.create_connection, with marked addresses last, the oldest mark first. An address that does not
        answer ends it, so one connection waits for one address; one that refuses is passed over."""
        host, port = address
        found = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        self._known = list(dict.fromkeys(info[4][0] for info in found))
        with _lock:
            _prune()
            order = sorted(self._known, key=lambda ip: _marks.get((ip, self._file), 0.0))
        for ip in order:
            self._address, self._dialed = ip, time.monotonic()
            try:
                return socket.create_connection((ip, port), timeout, source_address)
            except TimeoutError as e:
                raise self.hung() from e
            except OSError as e:
                self._known.remove(ip)  # not another one to try
                error = e
        raise error

    def hung(self):
        """Mark the address of this connection. Returns the error to raise."""
        with _lock:
            _prune()
            _marks[self._address, self._file] = time.monotonic()
            return Hanging(any((ip, self._file) not in _marks for ip in self._known))

    def connect(self):
        try:
            super().connect()
        except Hanging:
            raise
        except TimeoutError as e:  # the TLS handshake
            raise self.hung() from e

    def getresponse(self):
        try:
            response = super().getresponse()
        except TimeoutError as e:
            raise self.hung() from e
        with _lock:  # a mark made since this connection was opened is newer than what it shows
            if _marks.get((self._address, self._file), self._dialed) < self._dialed:
                del _marks[self._address, self._file]
        response.hung = self.hung  # for a body that stops part way
        return response


class Handler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        url = urllib.parse.urlsplit(req.full_url)
        if req.host != url.netloc:  # through a proxy, which picks the address itself
            return super().https_open(req)

        def connection(host, **kwargs):
            return _Connection(host, file=url.path, **kwargs)

        return self.do_open(connection, req, context=self._context)

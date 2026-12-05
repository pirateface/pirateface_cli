"""Transport plumbing: base URL, headers, auth, retry/backoff, error mapping."""

import contextlib
import functools
import json
import time
import urllib.error
import urllib.parse

from pirateface._internal.http import NO_REDIRECTS
from pirateface._internal.http import open_request as _http_open_request
from pirateface._internal.http import request_json as _http_request_json
from pirateface._internal.http import retryable_status as _retryable_status
from pirateface._internal.http import version as _version
from pirateface.client.api.models import Unreachable
from pirateface.config import API

# One dead lookup per half-minute, not one per file: an outage costs 10s once, then fails fast.
UNREACHABLE_FOR = 30.0
_down_until = 0.0

# The site takes .torrent uploads up to 3 MB; the copy it serves adds its trackers and web seeds.
MAX_TORRENT_BYTES = 4_000_000

# Fallback when the site doesn't answer; normally replaced by /api/trackers.
TRACKERS = ["udp://tracker.pirateface.co:6969/announce", "http://tracker.pirateface.co:6969/announce"]


def _mark_down():
    global _down_until
    _down_until = time.monotonic() + UNREACHABLE_FOR


def request(url, timeout, *, method=None, headers=None, data=None):
    """One way to talk to the site: every request carries `User-Agent: pirateface/<version>`, and no
    redirect is ever followed (a credential is never carried to another host)."""
    return _http_open_request(url, timeout, headers=headers, policy=NO_REDIRECTS, method=method, data=data)


def _site_answer(fetch):
    """The memo policy for site answers: an answer is kept for the process, an outage never is. An outage
    (fetch raising Unreachable) starts the UNREACHABLE_FOR latch, during which uncached calls fail fast."""
    answers = {}

    @functools.wraps(fetch)
    def answer(*args):
        if args not in answers:
            if time.monotonic() < _down_until:
                raise Unreachable(f"could not reach {API}")
            try:
                answers[args] = fetch(*args)
            except Unreachable:
                _mark_down()
                raise
        return answers[args]

    return answer


def _get(url, timeout, limit=None, headers=None):
    """(HTTP status, body) of the site's answer at url; an error answer's body is b"" if it can't be read.

    Raises Unreachable when there is no answer: no connection, or rate limiting, a timeout, a redirect loop
    or a 5xx from a CDN or reverse proxy in front of the site."""
    try:
        with request(url, timeout, headers=headers) as r:
            return r.status, r.read(limit)
    except urllib.error.HTTPError as e:
        if _retryable_status(e.code):
            raise Unreachable(f"could not reach {API}") from e
        error = e
    except Exception as e:  # http.client.HTTPException (truncated body, bad status line) is not an OSError
        raise Unreachable(f"could not reach {API}") from e
    with contextlib.suppress(Exception):
        return error.code, error.read(limit)
    return error.code, b""


def _get_json(path, timeout, key=None, parse=json.loads):
    """parse(body) of the site's 2xx answer at path, sent as this account when key is given; None for no answer,
    an error status, or a body parse() rejects."""
    headers = None if key is None else {"Authorization": f"Bearer {key}"}
    with contextlib.suppress(Exception):
        status, body = _http_request_json(f"{API}{path}", timeout, headers=headers, policy=NO_REDIRECTS, parse=parse)
        return body if status < 400 else None
    return None


def _torrent(path):
    """The .torrent at path (as the API gives it), or None: an answer that there is none (403/404/410 and
    friends) or one over MAX_TORRENT_BYTES. Raises Unreachable."""
    status, data = _get(urllib.parse.urljoin(API, path), 30, MAX_TORRENT_BYTES + 1)
    return data if status < 400 and len(data) <= MAX_TORRENT_BYTES else None


VERSION = _version()


def post(key, path, data, timeout, content_type="application/json", parse=json.loads):
    """POST data to the site as this account. Returns (HTTP status, parse(body)); an error status comes back with
    the site's JSON or {"error": reason}. No answer at all raises, and so does a body parse() rejects (an empty
    one, by default)."""
    headers = {"Authorization": f"Bearer {key}", "Content-Type": content_type}
    try:
        return _http_request_json(
            f"{API}{path}", timeout, headers=headers, policy=NO_REDIRECTS, method="POST", data=data, parse=parse
        )
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.load(e)
        except Exception:
            return e.code, {"error": e.reason}

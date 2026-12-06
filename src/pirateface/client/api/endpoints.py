"""Per-route endpoint methods: the calls to the site's routes."""

import contextlib
import functools
import json
import re
import ssl
import time
import urllib.error
import urllib.parse

from pirateface._internal.http import NO_REDIRECTS
from pirateface._internal.http import request_json as _http_request_json
from pirateface.client.api import transport as api_transport
from pirateface.client.api.models import SiteAnswer, Status, Unreachable, Unreadable
from pirateface.client.api.transport import (
    TRACKERS,
    _get,
    _get_json,
    _site_answer,
    _torrent,
    post,
    request,
)
from pirateface.config import API


@_site_answer
def lookup(repo_id, quant=None):
    """Pirate Face's answer about the repo, as a typed SiteAnswer: Status.FOUND carries the entry,
    Status.NOT_LISTED / LICENSE_REQUIRED / UNUSABLE carry no entry.
    Raises Unreachable when the site cannot be reached at all, so an outage is never "not on Pirate Face".
    quant: one of entry["quants"][i]["quant"], when the revision has a torrent per quant."""
    params = {"repo": repo_id, **({"quant": quant} if quant else {})}
    status, body = _get(f"{API}/api/torrents?" + urllib.parse.urlencode(params), 10)
    if status == 404:
        return SiteAnswer(Status.NOT_LISTED)
    if status >= 400 and status not in (401, 403):
        return SiteAnswer(Status.UNUSABLE)
    try:
        entry = json.loads(body)
    except ValueError as e:
        # HTML from a captive portal, proxy or WAF in front of the site is an outage, not an answer: an HTML
        # 401/403 must not send the user to accept licence terms for the wrong fix.
        raise Unreachable(f"could not read {API}'s answer") from e
    if status in (401, 403):
        return SiteAnswer(Status.LICENSE_REQUIRED)
    return SiteAnswer(Status.FOUND, entry) if isinstance(entry, dict) else SiteAnswer(Status.UNUSABLE)


def lookup_soft(repo_id):
    """lookup(), with no usable answer (an unreachable site or UNUSABLE) reported as None. The other answers
    pass through, so callers that print their own message can still tell them apart."""
    try:
        answer = lookup(repo_id)
    except Unreachable:
        return None
    return None if answer.unusable else answer


@_site_answer
def torrent_file(repo_id, quant=None):
    """The .torrent's bytes if Pirate Face publishes one for the repo (or that quant), else None."""
    answer = lookup(repo_id, quant)
    path = answer.entry.get("torrent") if answer.found else None
    if not path:
        return None
    try:
        return _torrent(path)  # "no .torrent" is an answer pf_only() relies on; an outage is never kept
    except Unreachable as e:
        if isinstance(getattr(e.__cause__, "reason", None), ssl.SSLError):
            return None  # this request's handshake failed; lookups to the site can still work
        raise


def pf_only(repo_id):
    """listed(repo_id) if only Pirate Face has the repo, else None. Raises Unreadable if the site's
    listing cannot be read: every caller in huggingface/ catches it."""
    answer = lookup(repo_id)
    return listed(repo_id) if answer.found and answer.entry.get("hf") is False else None


@functools.cache
def listed(repo_id):
    """The listed commit and files {path: (size, sha256, url)}: the torrent's files the listing has a sha256
    for. None if the repo isn't listed, has no .torrent (a licence-gated listing carries none) or no sha256s.
    Raises Unreadable when the site answered with something this client cannot read: that is not an outage,
    and functools.cache keeps no exception, so the answer is parsed again on the next call."""
    answer = lookup(repo_id)
    if not answer.found:
        return None
    data = torrent_file(repo_id)
    if not data:
        return None
    from pirateface.client import torrent  # torrent imports api

    try:
        sha = {f["path"]: f["sha256"] for f in answer.entry.get("files") or []}
        files = {path: (size, sha[path], url) for path, size, url in torrent.files_in(data) if path in sha}
        found = {"repo_id": answer.entry["repoId"], "commit": answer.entry["revision"], "files": files}
    except torrent.Unsafe:
        return None  # a listing the client won't write: same answer as "not only on Pirate Face"
    except (MemoryError, RecursionError):
        # Not an answer about the site: never turn our own exhaustion into "unreadable, forever".
        raise
    except Exception as e:
        # Deliberately broad: the exception surface of a bencode parser is not a list anyone can keep
        # in step. Anything that is not Unsafe means the answer could not be read.
        raise Unreadable(f"{repo_id}: the site's listing could not be read ({e})") from e
    return found | {"trust": "Pirate Face's listing"} if files else None


def file_root(root):
    """One file's own swarm, by BEP 52 pieces root (GET /api/files/<root>): name, infohashV2, siblings
    (the listed uploads holding it) and the path of its .torrent. None if not listed or unreachable."""
    if time.monotonic() < api_transport._down_until:
        return None
    try:
        with request(f"{API}/api/files/{root}", 15) as r:
            return json.load(r)
    except urllib.error.HTTPError:
        return None  # an answer about this file (404: not listed)
    except Exception:
        api_transport._mark_down()  # no answer: the next lookups fail fast for UNREACHABLE_FOR, as lookup() does
        return None


def rows_by_sha256(digests):
    """The listed rows whose sha256 is one of these digests (POST /api/files/by-sha256, at most 100 per call),
    as a {digest: [rows]} map keyed by the lowercased digests.

    An empty map is an answer: no listed model holds these files. Raises Unreachable when the site cannot be
    reached, Unreadable when the site's answer is refused or cannot be read."""
    rows = {}
    digests = sorted({digest.lower() for digest in digests})
    for start in range(0, len(digests), 100):
        chunk = digests[start : start + 100]
        payload = json.dumps({"hashes": chunk}).encode()
        try:
            status, body = _http_request_json(
                f"{API}/api/files/by-sha256",
                30,
                headers={"Content-Type": "application/json"},
                policy=NO_REDIRECTS,
                method="POST",
                data=payload,
            )
        except urllib.error.HTTPError as e:
            raise Unreadable(f"the site refused the lookup (HTTP {e.code})") from e
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise Unreachable(f"could not reach {API} ({e})") from e
        except json.JSONDecodeError as e:
            raise Unreadable(f"the site's answer could not be read ({e})") from e
        if status != 200:
            raise Unreadable(f"the site answered HTTP {status}")
        if not isinstance(body, dict):
            raise Unreadable("the site's answer was not a {hash: [rows]} map")
        for digest in chunk:
            listed = body.get(digest)
            if not isinstance(listed, list):
                raise Unreadable(f"the site's answer was missing or malformed for {digest}")
            for row in listed:
                if not isinstance(row, dict) or not row.get("repoId") or not row.get("path"):
                    raise Unreadable(f"the site's answer was malformed for {digest}")
            rows[digest] = listed
    return rows


def download(path):
    """A .torrent on the site (path as the API gives it), or None."""
    with contextlib.suppress(Exception):
        return _torrent(path)
    return None


def trackers(key):
    """Public trackers plus, last, this account's seeding tracker (from the site, so changes need no release)."""
    lines = _get_json("/api/trackers", 15, key, parse=lambda body: body.decode().split()) or []
    return [t for t in lines if t.startswith(("udp://", "http://", "https://"))] or TRACKERS


@functools.cache
def licenses():
    """The licenses Pirate Face lists, and repos approved one by one."""
    with request(f"{API}/api/licenses", 30) as r:
        return json.load(r)


def min_client_version():
    """The oldest pirateface Pirate Face takes submissions from (GET /api/cli), or None if it doesn't say."""
    answer = _get_json("/api/cli", 15)  # None from an older site without /api/cli, or offline
    minimum = answer.get("minVersion") if isinstance(answer, dict) else None
    return minimum if isinstance(minimum, str) and re.fullmatch(r"\d+(\.\d+)*", minimum) else None


def _release(v):
    return [int(x) for x in re.match(r"\d+(?:\.\d+)*", v).group().split(".")]


def older(a, b):
    """a < b, comparing release numbers like 0.1.2 (a suffix such as .dev1 is ignored)."""
    return _release(a) < _release(b)


def submit(key, body, path="/api/community-torrents"):
    """POST a community torrent. Returns (HTTP status, JSON answer)."""
    return post(key, path, json.dumps(body).encode(), 120)


def upgrade(key, body):
    """POST a hybrid rebuild of a v1-only torrent ({from, torrent, manifest}). Returns (HTTP status, JSON answer)."""
    return submit(key, body, "/api/torrents/upgrade")


def torrent_status(infohash, timeout=15):
    """Pirate Face's record of a torrent by v1 infohash ({infohash, repo, status, supersededBy}), or None."""
    return _get_json(f"/api/torrents/{infohash}", timeout)


def my_torrents(key):
    """This account's listed v1-only torrents as [{repo, infohash}], for pf seed --upgrade --mine.
    None if the site did not answer (key rejected or unreachable)."""
    answer = _get_json("/api/torrents?mine=1", 30, key)
    return answer.get("torrents") if isinstance(answer, dict) else None


def restore(key, data):
    """POST raw .torrent bytes to /api/torrents/restore. Returns (HTTP status, JSON answer)."""
    return post(key, "/api/torrents/restore", data, 60, "application/x-bittorrent")

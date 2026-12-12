"""The Smart Seeding heartbeat: POST /api/smart-seed/heartbeat while `pf smart-seed` runs, telling the node what it holds. It beats on start, after every plan rotation, and every five minutes. Failures are silent by design:
the beat informs the node -- it never delays, blocks, or stops seeding."""

import contextlib
import json
import re
import threading
import time

from pirateface.client.api import request
from pirateface.config import API
from pirateface.seed.user import read_key

HEARTBEAT_SECONDS = 5 * 60  # one beat every five minutes while Smart Seeding runs
TIMEOUT = 10  # a beat is fire-and-forget: a slow endpoint is skipped, never waited on
MAX_ACTIVE_INFOHASHES = 500  # the most active Smart Seeding torrents one beat reports

_HEX40 = re.compile(r"[0-9a-f]{40}")
_HEX40_OR_64 = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _active_file_roots(entries):
    """The held files' file roots for the beat: deduplicated, lowercased, only well-formed file roots, at most MAX_ACTIVE_INFOHASHES of them. Accepts 40-hex v1 file roots and 64-hex file roots (the backend matches both fr.root 64-hex and fr.infohash 40-hex). Falls back to the infohash, as held_roots() does, when an entry carried no file root."""
    roots, seen = [], set()
    for entry in entries:
        root = str(entry.file_root or entry.infohash).strip().lower()
        if _HEX40_OR_64.fullmatch(root) and root not in seen:
            seen.add(root)
            roots.append(root)
            if len(roots) == MAX_ACTIVE_INFOHASHES:
                break
    return roots


def _active_infohashes(entries):
    """The held torrents' infohashes for the beat: deduplicated, lowercased, only well-formed 40-character
    v1 infohashes, at most MAX_ACTIVE_INFOHASHES of them."""
    active, seen = [], set()
    for entry in entries:
        infohash = str(entry.infohash).strip().lower()
        if _HEX40.fullmatch(infohash) and infohash not in seen:
            seen.add(infohash)
            active.append(infohash)
            if len(active) == MAX_ACTIVE_INFOHASHES:
                break
    return active


def payload(budget_bytes, entries):
    """One beat's JSON body: what the node pledged, how many files it holds, which file roots and which
    torrents are active."""
    return {
        "pledged_bytes": int(budget_bytes),
        "active_file_count": len(entries),
        "active_infohashes": _active_infohashes(entries),
        "active_file_roots": _active_file_roots(entries),
    }


def send(budget_bytes, entries):
    """One beat to POST /api/smart-seed/heartbeat, carrying the account key when one is saved. Never raises: an
    unreachable site, a refused request, or a malformed body is an outage of the beat, not of the node."""
    with contextlib.suppress(Exception):
        headers = {"Content-Type": "application/json"}
        key = read_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        body = json.dumps(payload(budget_bytes, entries)).encode()
        with request(f"{API}/api/smart-seed/heartbeat", TIMEOUT, method="POST", headers=headers, data=body) as answer:
            answer.read()


def start(budget_bytes, held):
    """The background beat: one every HEARTBEAT_SECONDS for as long as the process runs. A daemon thread --
    startup never waits on it, and seeding never does either."""
    threading.Thread(target=_tick, args=(budget_bytes, held), daemon=True).start()


def _tick(budget_bytes, held):
    while True:
        time.sleep(HEARTBEAT_SECONDS)
        send(budget_bytes, held.entries)

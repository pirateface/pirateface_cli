"""The stored value: compact JSON with up to 4 torrent entries, at most 1000 bytes bencoded."""

import json
import re
import urllib.parse

import libtorrent as lt

from pirateface.client.files import real_files

_MAX_VALUE = 1000  # BEP 44's limit on the bencoded value
_MAX_ENTRIES = 4
MAX_NOTE = 80
MAX_NAME = 255
_HEX40 = re.compile(r"[0-9a-f]{40}")
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _encode(repo, entries):
    return json.dumps({"v": 1, "repo": repo, "t": entries}, separators=(",", ":"), ensure_ascii=False).encode()


def _entry(raw):
    """A stored entry with only the known fields, or None if it is malformed."""
    if not isinstance(raw, dict):
        return None
    e = {k: raw[k] for k in ("ih", "ih2", "n", "sz", "f", "at", "note") if k in raw}
    if not ("ih" in e or "ih2" in e):
        return None
    ok = (
        all(isinstance(e.get(k, ""), str) for k in ("ih", "ih2", "n", "note"))
        and all(type(e.get(k, 0)) is int and e.get(k, 0) >= 0 for k in ("sz", "f", "at"))
        and (not e.get("ih") or _HEX40.fullmatch(e["ih"]))
        and (not e.get("ih2") or _HEX64.fullmatch(e["ih2"]))
        and len(e.get("n", "")) <= MAX_NAME
        and len(e.get("note", "")) <= MAX_NOTE
    )
    return e if ok else None


def entries(item, repo):
    """The valid entries of a stored value for repo; a malformed value has none."""
    try:
        value = json.loads(item)
    except ValueError:  # JSONDecodeError and UnicodeDecodeError
        return []
    if not (isinstance(value, dict) and value.get("v") == 1 and value.get("repo") == repo):
        return []
    found = value.get("t")
    return [e for e in map(_entry, found) if e] if isinstance(found, list) else []


def _same(a, b):
    return any(a.get(k) and a.get(k) == b.get(k) for k in ("ih", "ih2"))


def merge(item, repo, entry):
    """The value to put: entry first, then the newest other entries that still fit in 1000 bytes, 4 at most."""
    others = sorted((e for e in entries(item, repo) if not _same(e, entry)), key=lambda e: -e.get("at", 0))
    kept = []
    for e in [entry, *others]:
        if len(kept) < _MAX_ENTRIES and len(lt.bencode(_encode(repo, [*kept, e]))) <= _MAX_VALUE:
            kept.append(e)
    if not kept:
        raise ValueError("this torrent's entry alone is over the 1000 bytes a DHT item can hold")
    return _encode(repo, kept)


def from_torrent_info(ti):
    hashes, fs = ti.info_hashes(), ti.files()
    real = real_files(fs)
    return {
        "ih": str(hashes.v1) if hashes.has_v1() else None,
        "ih2": str(hashes.v2) if hashes.has_v2() else None,
        "n": ti.name(),
        "sz": sum(fs.file_size(i) for i in real),
        "f": len(real),
    }


def magnet_of(e):
    params = []
    if e.get("ih"):
        params.append(f"xt=urn:btih:{e['ih']}")
    if e.get("ih2"):
        params.append(f"xt=urn:btmh:1220{e['ih2']}")
    if e.get("n"):
        params.append(f"dn={urllib.parse.quote(e['n'])}")
    return "magnet:?" + "&".join(params)

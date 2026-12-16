"""Isolated API adapter for Labs Provenance endpoints and JSON field mappings.

All endpoint paths and request/response field names live here so backend schema
adjustments require editing only this module.
"""

import json
import os
import urllib.error
import urllib.parse
from dataclasses import dataclass

from pirateface._internal.http import NO_REDIRECTS, open_request
from pirateface._internal.key import read_key
from pirateface.config import API
from pirateface.provenance.payload import (
    btmh_from_magnet,
    btmh_from_torrent_bytes,
    expected_v11_name,
    normalize_btmh,
)

# Endpoint paths (single place to update if backend routes change).
KEYS_ENDPOINT = "/api/signing-keys"
SIGNATURES_ENDPOINT = "/api/signatures"
TORRENTS_ENDPOINT = "/api/torrents"

_TIMEOUT = 15
_KEYGEN_REGISTER_TIMEOUT = 5
_MAX_TORRENT_BYTES = 4_000_000


@dataclass(frozen=True)
class KeyRegistration:
    registered: bool
    status: str
    key_id: str | None
    reason: str | None = None


@dataclass(frozen=True)
class RemoteSignature:
    signature: str
    key_id: str | None
    org_namespace: str | None
    domain: str | None
    public_key: str | None
    valid_from: str | None
    revoked_at: str | None
    anchor_status: str
    anchor_type: str | None
    anchor_ref: str | None
    btmh: str | None


@dataclass(frozen=True)
class PublishResult:
    published: bool
    status_code: int
    detail: str | None = None


def api_base() -> str:
    return (os.environ.get("PF_API") or API).rstrip("/")


def _auth_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    headers = dict(extra or {})
    token = read_key()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _first(mapping: dict, *keys: str):
    for key in keys:
        value = mapping.get(key)
        if value is not None:
            return value
    return None


def _as_str(value) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _request_json(
    path: str,
    *,
    method: str = "GET",
    payload: dict | None = None,
    timeout: float = _TIMEOUT,
    with_auth: bool = False,
) -> tuple[int, object]:
    url = f"{api_base()}{path}"
    headers = _auth_headers() if with_auth else {}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    try:
        with open_request(url, timeout, headers=headers or None, policy=NO_REDIRECTS, method=method, data=data) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = {"error": e.reason}
        return e.code, body


def _download_same_origin(path: str, *, timeout: float = _TIMEOUT) -> bytes | None:
    base = api_base()
    url = urllib.parse.urljoin(base + "/", path)
    headers = _auth_headers() if urllib.parse.urlsplit(url)[:2] == urllib.parse.urlsplit(base)[:2] else None
    try:
        with open_request(url, timeout, headers=headers, policy=NO_REDIRECTS) as resp:
            data = resp.read(_MAX_TORRENT_BYTES + 1)
            return data if resp.status < 400 and len(data) <= _MAX_TORRENT_BYTES else None
    except Exception:
        return None


def _normalize_anchor_status(raw_status: str | None, revoked_at: str | None) -> str:
    if revoked_at:
        return "revoked"
    status = (raw_status or "").strip().lower()
    if status == "revoked":
        return "revoked"
    if status in ("anchored", "verified"):
        return "anchored"
    return "unanchored"


def _normalize_anchor_type(raw_type: str | None) -> str | None:
    if not raw_type:
        return None
    lower = raw_type.strip().lower()
    if lower == "dns":
        return "dns_txt"
    return lower


def _parse_signature_row(row: dict) -> RemoteSignature | None:
    sig = _as_str(_first(row, "signature", "sshsig", "signature_armored", "signatureArmored"))
    if not sig:
        return None
    key_obj = row.get("key") if isinstance(row.get("key"), dict) else {}
    anchor_obj = row.get("anchor") if isinstance(row.get("anchor"), dict) else {}
    revoked_at = _as_str(_first(row, "revoked_at", "revokedAt")) or _as_str(_first(key_obj, "revoked_at", "revokedAt"))
    raw_status = _as_str(_first(row, "status", "anchor_status", "anchorStatus", "key_status", "keyStatus")) or _as_str(
        _first(key_obj, "status", "anchor_status", "anchorStatus")
    )
    raw_btmh = _as_str(_first(row, "btmh", "btmh_v11", "btmhV11", "v11_btmh", "v11Btmh"))
    clean_btmh = None
    if raw_btmh:
        try:
            clean_btmh = normalize_btmh(raw_btmh)
        except ValueError:
            clean_btmh = None
    anchor_type = _normalize_anchor_type(
        _as_str(_first(anchor_obj, "type"))
        or _as_str(_first(row, "anchor_type", "anchorType"))
        or _as_str(_first(key_obj, "anchor_type", "anchorType"))
    )
    anchor_ref = (
        _as_str(_first(anchor_obj, "url", "domain", "value"))
        or _as_str(_first(row, "anchor_ref", "anchorRef", "anchor_url", "anchorUrl"))
        or _as_str(_first(key_obj, "anchor_ref", "anchorRef", "anchor_url", "anchorUrl"))
    )
    domain = (
        _as_str(_first(anchor_obj, "domain")) or _as_str(_first(row, "domain")) or _as_str(_first(key_obj, "domain"))
    )
    return RemoteSignature(
        signature=sig,
        key_id=_as_str(_first(row, "key_id", "keyId")) or _as_str(_first(key_obj, "key_id", "keyId")),
        org_namespace=_as_str(_first(row, "org_namespace", "orgNamespace", "org"))
        or _as_str(_first(key_obj, "org_namespace", "orgNamespace", "org")),
        domain=domain,
        public_key=_as_str(_first(row, "public_key", "publicKey", "pubkey"))
        or _as_str(_first(key_obj, "public_key", "publicKey", "pubkey")),
        valid_from=_as_str(_first(row, "valid_from", "validFrom"))
        or _as_str(_first(key_obj, "valid_from", "validFrom")),
        revoked_at=revoked_at,
        anchor_status=_normalize_anchor_status(raw_status, revoked_at),
        anchor_type=anchor_type,
        anchor_ref=anchor_ref,
        btmh=clean_btmh,
    )


def register_key(
    *,
    public_key: str,
    key_id: str,
    fingerprint: str,
    org_namespace: str | None = None,
    domain: str | None = None,
) -> KeyRegistration:
    """Best-effort silent registration of a newly generated key, staged as unanchored.

    Never raises: offline or unavailable servers never block local key generation.
    """
    body = {
        "key_id": key_id,
        "public_key": public_key,
        "fingerprint": fingerprint,
        "status": "unanchored",
        **({"org_namespace": org_namespace} if org_namespace else {}),
        **({"domain": domain} if domain else {}),
    }
    try:
        status, resp = _request_json(
            KEYS_ENDPOINT,
            method="POST",
            payload=body,
            timeout=_KEYGEN_REGISTER_TIMEOUT,
            with_auth=True,
        )
    except Exception as e:
        return KeyRegistration(registered=False, status="unanchored", key_id=None, reason=str(e))
    if 200 <= status < 300 and isinstance(resp, dict):
        remote_id = _as_str(_first(resp, "key_id", "keyId")) or key_id
        revoked_at = _as_str(_first(resp, "revoked_at", "revokedAt"))
        anchor_status = _normalize_anchor_status(
            _as_str(_first(resp, "anchor_status", "anchorStatus", "status")),
            revoked_at,
        )
        return KeyRegistration(registered=True, status=anchor_status, key_id=remote_id)
    reason = _as_str(resp.get("error")) if isinstance(resp, dict) else None
    return KeyRegistration(
        registered=False,
        status="unanchored",
        key_id=None,
        reason=reason or f"HTTP {status}",
    )


def _extract_v11_btmh_from_entry(entry: dict, repo: str, rev: str) -> str | None:
    entry_rev = _as_str(_first(entry, "revision", "rev"))
    if entry_rev and entry_rev.lower() != rev.lower():
        return None
    # Explicit v1.1 btmh field always wins (safe even while active swarm is still v1.0).
    explicit = _as_str(
        _first(
            entry,
            "btmh_v11",
            "btmhV11",
            "v11_btmh",
            "v11Btmh",
            "infohashV2V11",
            "infohash_v2_v11",
            "v11InfohashV2",
        )
    )
    if explicit:
        return normalize_btmh(explicit)
    # Otherwise accept the entry's primary btmh only if it is confirmed to be Packing Standard v1.1.
    packing_ver = _as_str(_first(entry, "packing_version", "packingVersion", "spec_version", "specVersion"))
    info_name = _as_str(_first(entry, "info_name", "infoName", "name"))
    want_name = expected_v11_name(repo, rev)
    is_v11 = packing_ver in ("1.1", "v1.1") or (want_name is not None and info_name == want_name)
    if is_v11:
        direct = _as_str(_first(entry, "btmh", "infohashV2", "infohash_v2"))
        if direct:
            return normalize_btmh(direct)
        magnet = _as_str(entry.get("magnet"))
        if magnet:
            found = btmh_from_magnet(magnet)
            if found:
                return found
    # Fallback: fetch the listed .torrent and verify its info.name matches v1.1.
    torrent_path = _as_str(entry.get("torrent"))
    if torrent_path:
        data = _download_same_origin(torrent_path)
        if data:
            try:
                return btmh_from_torrent_bytes(data, repo=repo, rev=rev)
            except ValueError:
                return None
    return None


def resolve_v11_btmh(repo: str, rev: str) -> str:
    """Resolve the Packing Standard v1.1 btmh for repo@rev from the site API."""
    query = urllib.parse.urlencode({"repo": repo, "revision": rev})
    try:
        status, body = _request_json(f"{TORRENTS_ENDPOINT}?{query}", with_auth=True)
    except Exception as e:
        raise RuntimeError(f"could not reach {api_base()} to resolve v1.1 btmh ({e})") from e
    if status == 404:
        raise ValueError(f"{repo}@{rev} is not listed on {api_base()}; pass --btmh or --torrent")
    if status >= 400 or not isinstance(body, dict):
        err = _as_str(body.get("error")) if isinstance(body, dict) else None
        raise RuntimeError(f"API error resolving v1.1 btmh for {repo} (HTTP {status}: {err or 'unusable response'})")
    candidates = [body]
    listed = body.get("torrents")
    if isinstance(listed, list):
        candidates.extend(item for item in listed if isinstance(item, dict))
    for entry in candidates:
        btmh = _extract_v11_btmh_from_entry(entry, repo, rev)
        if btmh:
            return btmh
    entry_rev = _as_str(_first(body, "revision", "rev"))
    if entry_rev and entry_rev.lower() != rev.lower():
        raise ValueError(
            f"listed revision for {repo} is {entry_rev}, not {rev}; pass --btmh or --torrent for the target revision"
        )
    raise ValueError(
        f"no Packing Standard v1.1 btmh found for {repo}@{rev} on {api_base()} "
        "(v1.0 torrents are not signed); pass --btmh or --torrent"
    )


def publish_signature(
    *,
    repo: str,
    rev: str,
    btmh: str,
    signature: str,
    public_key: str,
    key_id: str | None = None,
    signed_at: str | None = None,
    anchor: dict[str, str] | None = None,
) -> PublishResult:
    """POST a detached SSHSIG to POST /api/signatures.

    Server derives org_namespace from the <org> prefix of repo and stages new
    (org_namespace, public_key) pairs as status='unanchored'.
    """
    payload: dict[str, object] = {
        "repo": repo,
        "rev": rev,
        "btmh": btmh,
        "public_key": public_key,
        "signature": signature,
    }
    if key_id:
        payload["key_id"] = key_id
    if signed_at:
        payload["signed_at"] = signed_at
    if anchor:
        payload["anchor"] = anchor
    try:
        status, resp = _request_json(SIGNATURES_ENDPOINT, method="POST", payload=payload, with_auth=True)
    except Exception as e:
        return PublishResult(published=False, status_code=0, detail=str(e))
    if 200 <= status < 300:
        return PublishResult(published=True, status_code=status)
    detail = _as_str(resp.get("error")) if isinstance(resp, dict) else None
    return PublishResult(published=False, status_code=status, detail=detail or f"HTTP {status}")


def _extract_rows(body: object) -> list[dict]:
    if isinstance(body, list):
        return [item for item in body if isinstance(item, dict)]
    if isinstance(body, dict):
        rows = _first(body, "signatures", "items", "results")
        if isinstance(rows, list):
            return [item for item in rows if isinstance(item, dict)]
        if _first(body, "signature", "sshsig", "signature_armored", "signatureArmored"):
            return [body]
    return []


def fetch_signatures(repo: str, rev: str, *, btmh: str | None = None) -> list[RemoteSignature]:
    """Fetch signatures and key anchor/revocation state from GET /api/signatures.

    Queries GET /api/signatures?btmh=<64-hex> when btmh is known (otherwise
    ?repo=<org>/<repo>&rev=<rev>), falling back cleanly to GET /api/torrents if
    the standalone read endpoint is absent (404/405) or empty.
    """
    params = {"btmh": btmh} if btmh else {"repo": repo, "rev": rev}
    query = urllib.parse.urlencode(params)
    status = 404
    try:
        status, body = _request_json(f"{SIGNATURES_ENDPOINT}?{query}", with_auth=True)
    except Exception as e:
        raise RuntimeError(f"could not reach {api_base()} ({e})") from e
    if 200 <= status < 300:
        rows = _extract_rows(body)
        parsed = [sig for row in rows if (sig := _parse_signature_row(row)) is not None]
        if parsed:
            return parsed
    elif status not in (404, 405):
        err = _as_str(body.get("error")) if isinstance(body, dict) else None
        raise RuntimeError(f"provenance API error (HTTP {status}: {err or 'request refused'})")

    # Fallback: check /api/torrents exposure (exposes signatures from status='verified' keys).
    t_query = urllib.parse.urlencode({"repo": repo, "revision": rev})
    try:
        t_status, t_body = _request_json(f"{TORRENTS_ENDPOINT}?{t_query}", with_auth=True)
    except Exception as e:
        if status in (404, 405):
            return []
        raise RuntimeError(f"could not reach {api_base()} ({e})") from e
    if 200 <= t_status < 300 and isinstance(t_body, dict):
        t_rev = _as_str(_first(t_body, "revision", "rev"))
        if not t_rev or t_rev.lower() == rev.lower():
            rows = _extract_rows(t_body)
            return [sig for row in rows if (sig := _parse_signature_row(row)) is not None]
    return []


def fetch_key_status(*, fingerprint: str, public_key: str, org_namespace: str | None = None) -> RemoteSignature | None:
    """Look up anchor/revocation metadata for a local signature's key via the API.

    Returns None gracefully if the online read endpoint is absent (404/405) or the key is unknown.
    """
    params = {
        "fingerprint": fingerprint,
        **({"org": org_namespace} if org_namespace else {}),
    }
    query = urllib.parse.urlencode(params)
    try:
        status, body = _request_json(f"{KEYS_ENDPOINT}?{query}", with_auth=True)
    except Exception as e:
        raise RuntimeError(f"could not reach {api_base()} ({e})") from e
    if status in (404, 405):
        return None
    if status >= 400:
        err = _as_str(body.get("error")) if isinstance(body, dict) else None
        raise RuntimeError(f"key lookup failed (HTTP {status}: {err or 'request refused'})")
    candidates = (
        body if isinstance(body, list) else _first(body, "keys", "items", "results") if isinstance(body, dict) else None
    )
    rows = (
        [r for r in candidates if isinstance(r, dict)]
        if isinstance(candidates, list)
        else ([body] if isinstance(body, dict) else [])
    )
    for row in rows:
        row_pub = _as_str(_first(row, "public_key", "publicKey", "pubkey"))
        row_fp = _as_str(_first(row, "fingerprint", "key_id", "keyId"))
        if row_pub and row_pub != public_key:
            continue
        if not row_pub and row_fp and row_fp != fingerprint:
            continue
        anchor_obj = row.get("anchor") if isinstance(row.get("anchor"), dict) else {}
        revoked_at = _as_str(_first(row, "revoked_at", "revokedAt"))
        raw_status = _as_str(_first(row, "status", "anchor_status", "anchorStatus"))
        return RemoteSignature(
            signature="",
            key_id=_as_str(_first(row, "key_id", "keyId")),
            org_namespace=_as_str(_first(row, "org_namespace", "orgNamespace", "org")),
            domain=_as_str(_first(anchor_obj, "domain")) or _as_str(_first(row, "domain")),
            public_key=row_pub or public_key,
            valid_from=_as_str(_first(row, "valid_from", "validFrom")),
            revoked_at=revoked_at,
            anchor_status=_normalize_anchor_status(raw_status, revoked_at),
            anchor_type=_normalize_anchor_type(
                _as_str(_first(anchor_obj, "type")) or _as_str(_first(row, "anchor_type", "anchorType"))
            ),
            anchor_ref=_as_str(_first(anchor_obj, "url", "domain", "value"))
            or _as_str(_first(row, "anchor_ref", "anchorRef", "anchor_url", "anchorUrl")),
            btmh=None,
        )
    return None

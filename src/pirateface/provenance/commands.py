"""CLI implementations for pf keygen, pf sign, and pf verify."""

import json
import sys
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path

from pirateface import ui
from pirateface._internal.atomic import write_bytes
from pirateface.provenance import api, sshsig
from pirateface.provenance.payload import (
    NAMESPACE,
    btmh_from_torrent_bytes,
    canonical_payload,
    normalize_btmh,
    normalize_org,
    normalize_repo,
    normalize_rev,
)


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _resolve_btmh(args, repo: str, rev: str, *, offline: bool) -> str:
    if args.btmh and args.torrent:
        raise ValueError("pass either --btmh or --torrent, not both")
    if args.btmh:
        return normalize_btmh(args.btmh)
    if args.torrent:
        torrent_path = Path(args.torrent).expanduser()
        if not torrent_path.is_file():
            raise ValueError(f"torrent file not found: {torrent_path}")
        return btmh_from_torrent_bytes(torrent_path.read_bytes(), repo=repo, rev=rev)
    if offline:
        raise ValueError("--offline requires --btmh or --torrent (no API lookup is allowed)")
    return api.resolve_v11_btmh(repo, rev)


def run_keygen(args) -> int:
    org = normalize_org(args.org) if args.org else None
    target = Path(args.out) if args.out else sshsig.default_key_path(org)
    kp = sshsig.generate_keypair(target, org=org, force=args.force)

    key_id = kp.key_id
    allowed_line = kp.allowed_signers
    if args.offline:
        status_label = "unanchored (local only, --offline)"
    else:
        reg = api.register_key(
            public_key=kp.public_key,
            key_id=kp.key_id,
            fingerprint=kp.fingerprint,
            org_namespace=org,
            domain=args.domain,
        )
        if reg.registered:
            if reg.key_id and reg.key_id != key_id:
                key_id = reg.key_id
                allowed_line = sshsig.format_allowed_signers(org or key_id, kp.public_key)
            status_label = f"{reg.status} (staged)" if reg.status == "unanchored" else reg.status
        else:
            status_label = f"unanchored (local only; registration skipped: {reg.reason})"

    ui.aligned(
        [
            ("key_id", key_id),
            ("private", str(kp.private_path)),
            ("public", str(kp.public_path)),
            ("fingerprint", kp.fingerprint),
            ("status", status_label),
            ("allowed_signers", allowed_line),
            (
                "anchor",
                (
                    f"publish {kp.public_key} or {kp.fingerprint} via X post (x), HTTPS page on your domain (web), "
                    "or DNS TXT on your domain (dns_txt); no Pirate Face branding required"
                ),
            ),
        ]
    )
    return 0


def _build_anchor(args) -> dict[str, str] | None:
    raw_type = args.anchor_type
    if raw_type == "dns":
        raw_type = "dns_txt"
    url = args.anchor_url.strip() if args.anchor_url else None
    domain = args.domain.strip() if args.domain else None

    if raw_type is None:
        if url:
            host = (urllib.parse.urlsplit(url).hostname or "").lower()
            raw_type = "x" if host in ("x.com", "www.x.com", "twitter.com", "www.twitter.com") else "web"
        elif domain:
            raw_type = "dns_txt"
        else:
            return None

    anchor: dict[str, str] = {"type": raw_type}
    if raw_type in ("x", "web"):
        if not url:
            raise ValueError(f"--anchor-type {raw_type} requires --anchor-url <https-url>")
        anchor["url"] = url
        if domain:
            anchor["domain"] = domain
    elif raw_type == "dns_txt":
        if not domain:
            raise ValueError("--anchor-type dns_txt requires --domain <domain>")
        anchor["domain"] = domain
    return anchor


def run_sign(args) -> int:
    repo = normalize_repo(args.repo)
    rev = normalize_rev(args.rev)
    btmh = _resolve_btmh(args, repo, rev, offline=False)
    org = repo.split("/", 1)[0]
    key_path = sshsig.resolve_signing_key(args.key, org)
    payload_bytes = canonical_payload(repo, rev, btmh)
    signature = sshsig.sign_payload(key_path, payload_bytes)
    parsed = sshsig.parse_sshsig(signature)

    if args.out:
        out_path = Path(args.out).expanduser()
        write_bytes(out_path, signature.encode("utf-8"))
        sys.stdout.write(payload_bytes.decode("utf-8"))
        ui.aligned(
            [
                ("signature", str(out_path)),
                ("fingerprint", parsed.fingerprint),
                ("namespace", parsed.namespace),
                ("btmh", btmh),
            ],
            stream=sys.stderr,
        )
    else:
        sys.stdout.write(payload_bytes.decode("utf-8") + "\n" + signature)

    if args.publish:
        anchor = _build_anchor(args)
        pub = api.publish_signature(
            repo=repo,
            rev=rev,
            btmh=btmh,
            signature=signature,
            public_key=parsed.public_key,
            org_namespace=org,
            domain=args.domain.strip() if args.domain else None,
            anchor=anchor,
        )
        if not pub.published:
            print(f"error: failed to publish signature ({pub.detail})", file=sys.stderr)
            return 1
        print(f"published signature to {api.api_base()}{api.SIGNATURES_ENDPOINT}", file=sys.stderr)
    return 0


def _evaluate_remote(
    payload_bytes: bytes,
    repo_org: str,
    expected_btmh: str,
    record: api.RemoteSignature,
    *,
    identity: str | None = None,
) -> dict:
    try:
        parsed = sshsig.parse_sshsig(record.signature)
    except ValueError as e:
        return {
            "verified": False,
            "signature_valid": False,
            "status": "invalid",
            "key_id": record.key_id,
            "org_namespace": record.org_namespace,
            "fingerprint": None,
            "anchor_status": record.anchor_status,
            "anchor_type": record.anchor_type,
            "anchor_ref": record.anchor_ref,
            "revoked_at": record.revoked_at,
            "detail": str(e),
        }

    if parsed.namespace != NAMESPACE:
        return {
            "verified": False,
            "signature_valid": False,
            "status": "invalid",
            "key_id": record.key_id,
            "org_namespace": record.org_namespace,
            "fingerprint": parsed.fingerprint,
            "anchor_status": record.anchor_status,
            "anchor_type": record.anchor_type,
            "anchor_ref": record.anchor_ref,
            "revoked_at": record.revoked_at,
            "detail": f"signature namespace is {parsed.namespace!r}, expected {NAMESPACE!r}",
        }

    if record.btmh and record.btmh != expected_btmh:
        return {
            "verified": False,
            "signature_valid": False,
            "status": "btmh_mismatch",
            "key_id": record.key_id,
            "org_namespace": record.org_namespace,
            "fingerprint": parsed.fingerprint,
            "anchor_status": record.anchor_status,
            "anchor_type": record.anchor_type,
            "anchor_ref": record.anchor_ref,
            "revoked_at": record.revoked_at,
            "detail": f"signature record btmh {record.btmh} does not match expected v1.1 btmh {expected_btmh}",
        }

    if record.public_key:
        try:
            canonical_record_pub, _ = sshsig.parse_public_key(record.public_key)
        except ValueError as e:
            return {
                "verified": False,
                "signature_valid": False,
                "status": "invalid",
                "key_id": record.key_id,
                "org_namespace": record.org_namespace,
                "fingerprint": parsed.fingerprint,
                "anchor_status": record.anchor_status,
                "anchor_type": record.anchor_type,
                "anchor_ref": record.anchor_ref,
                "revoked_at": record.revoked_at,
                "detail": f"invalid API public_key: {e}",
            }
        if canonical_record_pub != parsed.public_key:
            return {
                "verified": False,
                "signature_valid": False,
                "status": "key_mismatch",
                "key_id": record.key_id,
                "org_namespace": record.org_namespace,
                "fingerprint": parsed.fingerprint,
                "anchor_status": record.anchor_status,
                "anchor_type": record.anchor_type,
                "anchor_ref": record.anchor_ref,
                "revoked_at": record.revoked_at,
                "detail": "SSHSIG embedded public key does not match API key record",
            }

    principal = identity or record.key_id or "signer"
    ver = sshsig.verify_public_key(payload_bytes, record.signature, parsed.public_key, identity=principal)
    if not ver.ok:
        return {
            "verified": False,
            "signature_valid": False,
            "status": "invalid",
            "key_id": record.key_id,
            "org_namespace": record.org_namespace,
            "fingerprint": parsed.fingerprint,
            "anchor_status": record.anchor_status,
            "anchor_type": record.anchor_type,
            "anchor_ref": record.anchor_ref,
            "revoked_at": record.revoked_at,
            "detail": ver.detail,
        }

    if record.org_namespace and record.org_namespace.lower() != repo_org.lower():
        return {
            "verified": False,
            "signature_valid": True,
            "status": "org_mismatch",
            "key_id": record.key_id,
            "org_namespace": record.org_namespace,
            "fingerprint": parsed.fingerprint,
            "anchor_status": record.anchor_status,
            "anchor_type": record.anchor_type,
            "anchor_ref": record.anchor_ref,
            "revoked_at": record.revoked_at,
            "detail": f"key belongs to org {record.org_namespace!r}, not {repo_org!r}",
        }

    if record.revoked_at or record.anchor_status == "revoked":
        return {
            "verified": False,
            "signature_valid": True,
            "status": "revoked",
            "key_id": record.key_id,
            "org_namespace": record.org_namespace,
            "fingerprint": parsed.fingerprint,
            "anchor_status": "revoked",
            "anchor_type": record.anchor_type,
            "anchor_ref": record.anchor_ref,
            "revoked_at": record.revoked_at,
            "detail": f"key was revoked at {record.revoked_at}" if record.revoked_at else "key is revoked",
        }

    valid_from = _parse_iso_utc(record.valid_from)
    if valid_from and valid_from > datetime.now(UTC):
        return {
            "verified": False,
            "signature_valid": True,
            "status": "not_yet_valid",
            "key_id": record.key_id,
            "org_namespace": record.org_namespace,
            "fingerprint": parsed.fingerprint,
            "anchor_status": record.anchor_status,
            "anchor_type": record.anchor_type,
            "anchor_ref": record.anchor_ref,
            "revoked_at": record.revoked_at,
            "detail": f"key is not valid until {record.valid_from}",
        }

    if record.anchor_status == "anchored":
        anchor_desc = record.anchor_type or "external anchor"
        if record.anchor_ref:
            anchor_desc = f"{anchor_desc} ({record.anchor_ref})"
        return {
            "verified": True,
            "signature_valid": True,
            "status": "anchored",
            "key_id": record.key_id,
            "org_namespace": record.org_namespace,
            "domain": record.domain,
            "fingerprint": parsed.fingerprint,
            "anchor_status": "anchored",
            "anchor_type": record.anchor_type,
            "anchor_ref": record.anchor_ref,
            "revoked_at": None,
            "detail": f"valid signature from anchored key via {anchor_desc}",
        }

    return {
        "verified": False,
        "signature_valid": True,
        "status": "unanchored",
        "key_id": record.key_id,
        "org_namespace": record.org_namespace,
        "domain": record.domain,
        "fingerprint": parsed.fingerprint,
        "anchor_status": "unanchored",
        "anchor_type": record.anchor_type,
        "anchor_ref": record.anchor_ref,
        "revoked_at": None,
        "detail": "signature is cryptographically valid, but key is unanchored (unverified; no x, web, or dns_txt anchor)",
    }


def _read_signature_file(path_str: str) -> str:
    sig_path = Path(path_str).expanduser()
    if not sig_path.is_file():
        raise ValueError(f"signature file not found: {sig_path}")
    return sig_path.read_text(encoding="utf-8")


def run_verify(args) -> int:
    if args.key and args.allowed_signers:
        raise ValueError("pass either --key or --allowed-signers, not both")

    repo = normalize_repo(args.repo)
    rev = normalize_rev(args.rev)
    repo_org = repo.split("/", 1)[0]
    local_trust = bool(args.key or args.allowed_signers)

    if args.offline:
        if not args.signature:
            raise ValueError("--offline requires --signature <file>")
        if not local_trust:
            raise ValueError("--offline requires --key <pubkey> or --allowed-signers <file>")

    btmh = _resolve_btmh(args, repo, rev, offline=args.offline)
    payload_bytes = canonical_payload(repo, rev, btmh)

    # Local/offline verification against user-provided key or allowed_signers.
    if args.offline or (args.signature and local_trust):
        sig_text = _read_signature_file(args.signature)
        if args.allowed_signers:
            res = sshsig.verify_allowed_signers(
                payload_bytes,
                sig_text,
                Path(args.allowed_signers),
                identity=args.identity,
            )
        else:
            pubkey = sshsig.read_public_key_arg(args.key)
            res = sshsig.verify_public_key(
                payload_bytes,
                sig_text,
                pubkey,
                identity=args.identity or "signer",
            )
        report = {
            "mode": "offline" if args.offline else "local",
            "repo": repo,
            "rev": rev,
            "btmh": btmh,
            "verified": res.ok,
            "signature_valid": res.ok,
            "anchor_status": "not_checked",
            "principal": res.principal,
            "fingerprint": res.fingerprint,
            "detail": res.detail,
        }
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            status_text = (
                "VALID (offline local trust; anchor and revocation not checked)"
                if res.ok
                else f"INVALID ({res.detail})"
            )
            ui.aligned(
                [
                    ("result", status_text),
                    ("repo", repo),
                    ("rev", rev),
                    ("btmh", btmh),
                    ("principal", res.principal),
                    ("fingerprint", res.fingerprint),
                ]
            )
        return 0 if res.ok else 1

    # Online mode: check API signatures and anchor/revocation state.
    if args.signature:
        sig_text = _read_signature_file(args.signature)
        parsed = sshsig.parse_sshsig(sig_text)
        key_meta = api.fetch_key_status(
            fingerprint=parsed.fingerprint,
            public_key=parsed.public_key,
            org_namespace=repo_org,
        )
        if key_meta is None:
            records = [
                api.RemoteSignature(
                    signature=sig_text,
                    key_id=args.identity,
                    org_namespace=None,
                    domain=None,
                    public_key=parsed.public_key,
                    valid_from=None,
                    revoked_at=None,
                    anchor_status="unanchored",
                    anchor_type=None,
                    anchor_ref=None,
                    btmh=btmh,
                )
            ]
        else:
            records = [
                api.RemoteSignature(
                    signature=sig_text,
                    key_id=key_meta.key_id,
                    org_namespace=key_meta.org_namespace,
                    domain=key_meta.domain,
                    public_key=key_meta.public_key,
                    valid_from=key_meta.valid_from,
                    revoked_at=key_meta.revoked_at,
                    anchor_status=key_meta.anchor_status,
                    anchor_type=key_meta.anchor_type,
                    anchor_ref=key_meta.anchor_ref,
                    btmh=btmh,
                )
            ]
    else:
        records = api.fetch_signatures(repo, rev, btmh=btmh)

    if not records:
        report = {
            "mode": "online",
            "repo": repo,
            "rev": rev,
            "btmh": btmh,
            "verified": False,
            "status": "unsigned",
            "signatures": [],
        }
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            ui.aligned(
                [
                    ("result", "UNSIGNED (no verified online provenance signatures found)"),
                    ("repo", repo),
                    ("rev", rev),
                    ("btmh", btmh),
                    ("hint", "for offline verification pass --offline --signature <file> --allowed-signers <file>"),
                ]
            )
        return 1

    outcomes = [_evaluate_remote(payload_bytes, repo_org, btmh, rec, identity=args.identity) for rec in records]
    anchored = [item for item in outcomes if item["verified"]]
    unanchored = [item for item in outcomes if item["status"] == "unanchored"]
    revoked = [item for item in outcomes if item["status"] == "revoked"]

    if anchored:
        overall_status = "anchored"
        primary = anchored[0]
    elif unanchored:
        overall_status = "unanchored"
        primary = unanchored[0]
    elif revoked:
        overall_status = "revoked"
        primary = revoked[0]
    else:
        overall_status = outcomes[0]["status"]
        primary = outcomes[0]

    report = {
        "mode": "online",
        "repo": repo,
        "rev": rev,
        "btmh": btmh,
        "verified": bool(anchored),
        "status": overall_status,
        "signatures": outcomes,
    }
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        labels = {
            "anchored": f"VERIFIED (anchored: {primary['detail']})",
            "unanchored": "UNANCHORED (unverified key; signature cryptographically valid, key is NOT anchored)",
            "revoked": f"REVOKED ({primary['detail']})",
        }
        result_line = labels.get(overall_status, f"INVALID ({primary['detail']})")
        anchor_line = primary.get("anchor_status")
        if primary.get("anchor_type") and primary.get("anchor_ref"):
            anchor_line = f"{anchor_line} ({primary['anchor_type']}: {primary['anchor_ref']})"
        elif primary.get("anchor_type"):
            anchor_line = f"{anchor_line} ({primary['anchor_type']})"
        ui.aligned(
            [
                ("result", result_line),
                ("repo", repo),
                ("rev", rev),
                ("btmh", btmh),
                ("key_id", primary.get("key_id")),
                ("org", primary.get("org_namespace")),
                ("fingerprint", primary.get("fingerprint")),
                ("anchor", anchor_line),
                ("revoked_at", primary.get("revoked_at")),
            ]
        )
    return 0 if anchored else 1

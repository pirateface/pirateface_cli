"""CLI implementation for pf verify (offline OpenSSH and online anchor/revocation checks)."""

import json
from datetime import UTC, datetime
from pathlib import Path

from pirateface import ui
from pirateface.provenance import api, sshsig
from pirateface.provenance.commands import resolve_btmh
from pirateface.provenance.payload import NAMESPACE, canonical_payload, normalize_repo, normalize_rev


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _read_signature_file(path_str: str) -> str:
    sig_path = Path(path_str).expanduser()
    if not sig_path.is_file():
        raise ValueError(f"signature file not found: {sig_path}")
    return sig_path.read_text(encoding="utf-8")


def _outcome(
    record: api.RemoteSignature,
    *,
    verified: bool,
    signature_valid: bool | None,
    status: str,
    fingerprint: str | None,
    detail: str,
    anchor_status: str | None = None,
    revoked_at: str | None = None,
) -> dict:
    return {
        "verified": verified,
        "signature_valid": signature_valid,
        "status": status,
        "key_id": record.key_id,
        "org_namespace": record.org_namespace,
        "domain": record.domain,
        "fingerprint": fingerprint,
        "anchor_status": anchor_status if anchor_status is not None else record.anchor_status,
        "anchor_type": record.anchor_type,
        "anchor_ref": record.anchor_ref,
        "revoked_at": revoked_at,
        "detail": detail,
    }


def _evaluate_policy(
    record: api.RemoteSignature,
    repo_org: str,
    expected_btmh: str,
    *,
    fingerprint: str | None,
    signature_valid: bool | None,
) -> dict:
    if record.btmh and record.btmh != expected_btmh:
        return _outcome(
            record,
            verified=False,
            signature_valid=signature_valid,
            status="btmh_mismatch",
            fingerprint=fingerprint,
            detail=f"signature record btmh {record.btmh} does not match expected v1.1 btmh {expected_btmh}",
            revoked_at=record.revoked_at,
        )
    if record.org_namespace and record.org_namespace.lower() != repo_org.lower():
        return _outcome(
            record,
            verified=False,
            signature_valid=signature_valid,
            status="org_mismatch",
            fingerprint=fingerprint,
            detail=f"key belongs to org {record.org_namespace!r}, not {repo_org!r}",
            revoked_at=record.revoked_at,
        )
    if record.revoked_at or record.anchor_status == "revoked":
        return _outcome(
            record,
            verified=False,
            signature_valid=signature_valid,
            status="revoked",
            fingerprint=fingerprint,
            anchor_status="revoked",
            revoked_at=record.revoked_at,
            detail=f"key was revoked at {record.revoked_at}" if record.revoked_at else "key is revoked",
        )
    valid_from = _parse_iso_utc(record.valid_from)
    if valid_from and valid_from > datetime.now(UTC):
        return _outcome(
            record,
            verified=False,
            signature_valid=signature_valid,
            status="not_yet_valid",
            fingerprint=fingerprint,
            detail=f"key is not valid until {record.valid_from}",
        )
    if record.anchor_status == "anchored":
        anchor_desc = record.anchor_type or "external anchor"
        if record.anchor_ref:
            anchor_desc = f"{anchor_desc} ({record.anchor_ref})"
        if signature_valid is None:
            return _outcome(
                record,
                verified=True,
                signature_valid=None,
                status="server_verified",
                fingerprint=fingerprint,
                anchor_status="anchored",
                detail=f"server-verified via /api/torrents ({anchor_desc}; no sshsig returned for local crypto verify)",
            )
        return _outcome(
            record,
            verified=True,
            signature_valid=True,
            status="anchored",
            fingerprint=fingerprint,
            anchor_status="anchored",
            detail=f"valid signature from anchored key via {anchor_desc}",
        )
    return _outcome(
        record,
        verified=False,
        signature_valid=signature_valid,
        status="unanchored",
        fingerprint=fingerprint,
        anchor_status="unanchored",
        detail="signature is cryptographically valid, but key is unanchored (unverified; no x, web, or dns_txt anchor)",
    )


def _evaluate_remote(
    payload_bytes: bytes,
    repo_org: str,
    expected_btmh: str,
    record: api.RemoteSignature,
    *,
    identity: str | None = None,
) -> dict:
    # /api/torrents summary rows omit sshsig/pubkey and are already filtered server-side to status='verified'.
    if not record.signature:
        return _evaluate_policy(record, repo_org, expected_btmh, fingerprint=record.fingerprint, signature_valid=None)
    try:
        parsed = sshsig.parse_sshsig(record.signature)
    except ValueError as e:
        return _outcome(
            record,
            verified=False,
            signature_valid=False,
            status="invalid",
            fingerprint=None,
            detail=str(e),
            revoked_at=record.revoked_at,
        )
    if parsed.namespace != NAMESPACE:
        return _outcome(
            record,
            verified=False,
            signature_valid=False,
            status="invalid",
            fingerprint=parsed.fingerprint,
            detail=f"signature namespace is {parsed.namespace!r}, expected {NAMESPACE!r}",
            revoked_at=record.revoked_at,
        )
    if record.public_key:
        try:
            canonical_record_pub, _ = sshsig.parse_public_key(record.public_key)
        except ValueError as e:
            return _outcome(
                record,
                verified=False,
                signature_valid=False,
                status="invalid",
                fingerprint=parsed.fingerprint,
                detail=f"invalid API pubkey: {e}",
                revoked_at=record.revoked_at,
            )
        if canonical_record_pub != parsed.public_key:
            return _outcome(
                record,
                verified=False,
                signature_valid=False,
                status="key_mismatch",
                fingerprint=parsed.fingerprint,
                detail="SSHSIG embedded public key does not match API key record",
                revoked_at=record.revoked_at,
            )
    principal = identity or record.org_namespace or record.key_id or "signer"
    ver = sshsig.verify_public_key(payload_bytes, record.signature, parsed.public_key, identity=principal)
    if not ver.ok:
        return _outcome(
            record,
            verified=False,
            signature_valid=False,
            status="invalid",
            fingerprint=parsed.fingerprint,
            detail=ver.detail,
            revoked_at=record.revoked_at,
        )
    return _evaluate_policy(record, repo_org, expected_btmh, fingerprint=parsed.fingerprint, signature_valid=True)


def _verify_local(args, repo: str, rev: str, btmh: str, payload_bytes: bytes) -> int:
    sig_text = _read_signature_file(args.signature)
    if args.allowed_signers:
        res = sshsig.verify_allowed_signers(payload_bytes, sig_text, Path(args.allowed_signers), identity=args.identity)
    else:
        pubkey = sshsig.read_public_key_arg(args.key)
        res = sshsig.verify_public_key(payload_bytes, sig_text, pubkey, identity=args.identity or "signer")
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
            "VALID (offline local trust; anchor and revocation not checked)" if res.ok else f"INVALID ({res.detail})"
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


def _load_online_records(args, repo: str, rev: str, repo_org: str, btmh: str) -> list[api.RemoteSignature]:
    if not args.signature:
        return api.fetch_signatures(repo, rev, btmh=btmh)
    sig_text = _read_signature_file(args.signature)
    parsed = sshsig.parse_sshsig(sig_text)
    meta = api.fetch_key_status(fingerprint=parsed.fingerprint, public_key=parsed.public_key, org_namespace=repo_org)
    if meta is None:
        return [
            api.RemoteSignature(
                signature=sig_text,
                key_id=args.identity or parsed.fingerprint,
                org_namespace=None,
                domain=None,
                public_key=parsed.public_key,
                fingerprint=parsed.fingerprint,
                valid_from=None,
                revoked_at=None,
                anchor_status="unanchored",
                anchor_type=None,
                anchor_ref=None,
                btmh=btmh,
            )
        ]
    return [
        api.RemoteSignature(
            signature=sig_text,
            key_id=meta.key_id,
            org_namespace=meta.org_namespace,
            domain=meta.domain,
            public_key=meta.public_key,
            fingerprint=parsed.fingerprint,
            valid_from=meta.valid_from,
            revoked_at=meta.revoked_at,
            anchor_status=meta.anchor_status,
            anchor_type=meta.anchor_type,
            anchor_ref=meta.anchor_ref,
            btmh=btmh,
        )
    ]


def _verify_online(args, repo: str, rev: str, repo_org: str, btmh: str, payload_bytes: bytes) -> int:
    records = _load_online_records(args, repo, rev, repo_org, btmh)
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
    verified_rows = [item for item in outcomes if item["verified"]]
    unanchored = [item for item in outcomes if item["status"] == "unanchored"]
    revoked = [item for item in outcomes if item["status"] == "revoked"]

    if verified_rows:
        primary = next((item for item in verified_rows if item["status"] == "anchored"), verified_rows[0])
        overall_status = primary["status"]
    elif unanchored:
        primary, overall_status = unanchored[0], "unanchored"
    elif revoked:
        primary, overall_status = revoked[0], "revoked"
    else:
        primary, overall_status = outcomes[0], outcomes[0]["status"]

    report = {
        "mode": "online",
        "repo": repo,
        "rev": rev,
        "btmh": btmh,
        "verified": bool(verified_rows),
        "status": overall_status,
        "signatures": outcomes,
    }
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        labels = {
            "anchored": f"VERIFIED (anchored: {primary['detail']})",
            "server_verified": f"VERIFIED ({primary['detail']})",
            "unanchored": "UNANCHORED (unverified key; signature cryptographically valid, key is NOT anchored)",
            "revoked": f"REVOKED ({primary['detail']})",
        }
        anchor_line = primary.get("anchor_status")
        if primary.get("anchor_type") and primary.get("anchor_ref"):
            anchor_line = f"{anchor_line} ({primary['anchor_type']}: {primary['anchor_ref']})"
        elif primary.get("anchor_type"):
            anchor_line = f"{anchor_line} ({primary['anchor_type']})"
        ui.aligned(
            [
                ("result", labels.get(overall_status, f"INVALID ({primary['detail']})")),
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
    return 0 if verified_rows else 1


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
    btmh = resolve_btmh(args, repo, rev, offline=args.offline)
    payload_bytes = canonical_payload(repo, rev, btmh)
    if args.offline or (args.signature and local_trust):
        return _verify_local(args, repo, rev, btmh, payload_bytes)
    return _verify_online(args, repo, rev, repo_org, btmh, payload_bytes)

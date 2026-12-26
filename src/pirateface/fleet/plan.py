"""The Smart Seeding plan: POST /api/smart-seed/plan, parsed into typed records. The endpoint answers which
individual files the network needs most inside the pledged budget, and which held files it may evict."""

import json
import time
import urllib.error
from dataclasses import dataclass
from datetime import UTC, datetime

from pirateface.client.api import request
from pirateface.config import API
from pirateface.seed.user import read_key


class Unavailable(Exception):
    """No usable plan this time: the endpoint is not deployed, errored, unreachable, or answered something
    this client cannot read. The message says which; nothing is deleted on any of these."""


@dataclass(frozen=True)
class PlanFile:
    path: str
    file_root: str
    size_bytes: int
    seeders: int
    leechers: int


@dataclass(frozen=True)
class PlanModel:
    repo_id: str
    infohash: str
    reason: str
    files: tuple


@dataclass(frozen=True)
class Plan:
    budget_bytes: int
    allocated_bytes: int
    models: tuple
    evict: tuple
    evict_expires_at: datetime | None = None
    evict_deadline: float | None = None


def _number(entry, key):
    value = entry.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Unavailable(f"the Smart Seeding plan's answer is malformed: {key} is missing or not a number")
    return value


def _parse_file(entry):
    return PlanFile(
        path=entry["path"],
        file_root=str(entry.get("file_root") or ""),
        size_bytes=int(_number(entry, "size_bytes")),
        seeders=int(entry.get("seeders") or 0),
        leechers=int(entry.get("leechers") or 0),
    )


def _parse_evict(entries):
    """The file roots the plan lets go. An entry is {"file_root": root}, or the root itself as older servers send
    it. One that is neither names no file, and is dropped: the rest of the plan is still good."""
    if not isinstance(entries, list):
        return ()
    roots = (entry.get("file_root") if isinstance(entry, dict) else entry for entry in entries)
    return tuple(root.strip() for root in roots if isinstance(root, str) and root.strip())


def _parse_time(value):
    """An ISO 8601 time as an aware UTC datetime, or None when there is none to read."""
    if not isinstance(value, str):
        return None
    try:
        expiry = datetime.fromisoformat(value.strip())
        return expiry.replace(tzinfo=UTC) if expiry.tzinfo is None else expiry.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _parse(body, received_at=None):
    if not isinstance(body, dict):
        raise Unavailable("the Smart Seeding plan's answer is not an object")
    try:
        models = tuple(
            PlanModel(
                repo_id=model["repo_id"],
                infohash=str(model["infohash"]),
                reason=str(model.get("reason") or ""),
                files=tuple(_parse_file(file) for file in model["files"]),
            )
            for model in body["models"]
        )
    except (KeyError, TypeError, ValueError) as e:
        raise Unavailable(f"the Smart Seeding plan's answer is malformed: {e}") from e
    generated_at = _parse_time(body.get("generated_at"))
    evict_expires_at = _parse_time(body.get("evict_expires_at"))
    evict_deadline = None
    if generated_at is not None and evict_expires_at is not None and received_at is not None:
        evict_deadline = received_at + (evict_expires_at - generated_at).total_seconds()
    return Plan(
        budget_bytes=int(_number(body, "budget_bytes")),
        allocated_bytes=int(_number(body, "allocated_bytes")),
        models=models,
        evict=_parse_evict(body.get("evict")),
        evict_expires_at=evict_expires_at,
        evict_deadline=evict_deadline,
    )


def policy_of(args):
    """What this node's owner asks of the plan, from the command line, or None when nothing is asked."""
    options = {
        "max_account_copies": getattr(args, "max_account_copies", None),
        "file_size_gb": getattr(args, "file_size_gb", None),
        "avoid_authors": getattr(args, "avoid_author", None),
    }
    return {key: value for key, value in options.items() if value is not None} or None


def _plan_json(budget_bytes, holding, node_id=None, name=None, policy=None):
    """The POST body: the budget and every unique held root, deduplicated in order, plus this node's
    identity (node_id, and the optional --name label) and its policy when given."""
    body = {"budget_bytes": budget_bytes, "holding": list(dict.fromkeys(holding))}
    if node_id:
        body["node_id"] = node_id
    if name:
        body["name"] = name
    if policy:
        body["policy"] = policy
    return json.dumps(body).encode()


def fetch(budget_bytes, holding, node_id=None, name=None, policy=None):
    """The plan for budget_bytes, asking POST /api/smart-seed/plan with the held file roots in the JSON
    body, and carrying this node's identity (node_id, and the optional --name label) so the site can
    account per node once it keys Smart Seeding by (account, node_id) (#426). policy: see policy_of.
    A saved account key is sent as a Bearer token; an unreadable key file is not an outage of the plan.
    Raises Unavailable with the message the user needs when there is no usable plan: a 404 (the endpoint
    is not deployed yet), an error status, no answer, or a body this client cannot read."""
    url = f"{API}/api/smart-seed/plan"
    headers = {"Content-Type": "application/json"}
    try:
        key = read_key()
    except Exception:
        key = None
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        with request(
            url,
            30,
            method="POST",
            headers=headers,
            data=_plan_json(budget_bytes, holding, node_id, name, policy),
        ) as answer:
            body = json.loads(answer.read())
            received_at = time.monotonic()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise Unavailable(
                "the server does not offer a Smart Seeding plan yet: POST /api/smart-seed/plan is not deployed"
            ) from e
        if e.code >= 500:
            raise Unavailable(f"the server answered {e.code} to the Smart Seeding plan request") from e
        raise Unavailable(f"the server refused the Smart Seeding plan request (HTTP {e.code})") from e
    except Exception as e:  # no connection, timeout, a body that is not JSON: an outage, not an answer
        raise Unavailable(f"could not reach the Smart Seeding plan: {e}") from e
    return _parse(body, received_at=received_at)

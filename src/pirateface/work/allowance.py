"""pf work --allowance: whether this account can claim a work lease right now, and why not."""

import json
import sys

from pirateface import ui
from pirateface._internal.key import read_key
from pirateface.client import api
from pirateface.config import API


def _rows(answer):
    """The human summary as (label, value) rows; missing fields are left out."""
    rows = [("can claim", "yes" if answer.get("canClaim") is True else "no")]
    reason = answer.get("reason")
    if reason:
        rows.append(("reason", str(reason)))
    active = answer.get("activeLeases")
    maximum = answer.get("maxActiveLeases")
    if active is not None or maximum is not None:
        leases = f"{active} of {maximum} active"
        remaining = answer.get("remainingLeases")
        if remaining is not None:
            leases += f", {remaining} remaining"
        rows.append(("leases", leases))
    completed = answer.get("completedToday")
    if completed is not None:
        daily = answer.get("dailyLimit")
        rows.append(("completed", f"{completed} today" + (f" of {daily}" if daily is not None else "")))
    window = answer.get("windowDays")
    if window is not None:
        finished = answer.get("finishedInWindow", 0)
        abandoned = answer.get("abandonedInWindow", 0)
        rows.append(("window", f"{finished} finished, {abandoned} abandoned over {window} days"))
    cooldown = answer.get("cooldown")
    if isinstance(cooldown, dict) and cooldown.get("active"):
        until = cooldown.get("until") or "active"
        retry = cooldown.get("retryAfterSeconds")
        rows.append(("cooldown until", until + (f" (retry in {retry} s)" if retry is not None else "")))
    resets_at = answer.get("resetsAt")
    if resets_at:
        rows.append(("resets at", str(resets_at)))
    return rows


def run(args):
    """Print the allowance and return 0, or report why it could not be read and return 1. Nothing is leased,
    no worker starts and Hugging Face is never contacted."""
    key = read_key()
    if not key:
        ui.note("error", f"no Pirate Face key; save one from {API}/settings or set PIRATEFACE_KEY", stream=sys.stderr)
        return 1
    answer = api.work_allowance(key)
    if not isinstance(answer, dict):
        ui.note(
            "error",
            f"could not read your work allowance from {API} (key rejected or site down)",
            stream=sys.stderr,
        )
        return 1
    if args.json:
        print(json.dumps(answer, indent=2))
        return 0
    ui.aligned(_rows(answer), stream=sys.stdout)
    return 0

"""Progress/output formatting for pf seed --upgrade."""

from pirateface import ui

from .models import MAX_PROBLEMS
from .plan import superseded_in_client


def _report_mine(done, already, upgraded, problems):
    """The one layer block plus the capped problems list: the first MAX_PROBLEMS, then a count of the rest."""
    rows = [
        ("model", f"{done} upgraded, {already} already hybrid"),
        ("per-file", f"{sum(r['added'] for r in upgraded)} added, {sum(r['skipped'] for r in upgraded)} skipped"),
    ]
    if problems:
        rows.append(("could not", str(len(problems))))
    nxt = "pf seed --upgrade" if done == 0 and already and not problems else None
    ui.layer_block(rows, nxt)
    if not problems:
        return
    print("    Not upgraded:")
    for line in problems[:MAX_PROBLEMS]:
        print(f"      {line}")
    if len(problems) > MAX_PROBLEMS:
        print(f"      ... and {len(problems) - MAX_PROBLEMS} more")


def nudge(repo=None, name=None):
    """Best-effort note, never fatal: the client holds superseded torrents and how to switch them."""
    entries = superseded_in_client(repo, name)
    if not entries:
        return
    repos = sorted({s["repo"] for _, s in entries if isinstance(s.get("repo"), str) and s["repo"]})
    names = ", ".join(repos) if repos else "your torrents"
    print(f"    {len(entries)} superseded torrent(s) in your torrent client ({names}): switch with: pf seed --upgrade")

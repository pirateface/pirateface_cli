"""pf seed --upgrade: move v1-only Pirate Face torrents to hybrid (v1 + v2) ones, whose files get per-file swarms.

With a repo (its uploader): rebuild your v1 torrent of it as a hybrid from the copy qBittorrent seeds, same name and
paths, and have Pirate Face list it in place of the old one. Then seed it at once from the same files, drop the old
torrent (files stay) and add the per-file swarms. With --mine (its uploader too): the same for every listed v1
torrent you submitted that has a complete copy in qBittorrent, in one command, reporting the ones it could not.
Without a repo (any seeder): switch every v1-only Pirate Face torrent in qBittorrent that Pirate Face replaced
to its replacement, so you keep seeding the swarm that is listed."""

from .execute import (
    _upgrade_one_safe,
    build_hybrid,
    rebuild,
    send_upgrade,
    switch,
    switch_all,
    upgrade_mine,
    upgrade_one,
)
from .models import (
    MAX_PROBLEMS,
    NUDGE_CALL_TIMEOUT,
    NUDGE_TOTAL_BUDGET,
    _qbittorrent,
    _ScanBudget,
)
from .plan import (
    _matching,
    _superseded,
    complete_copy,
    listed_v1,
    replacement,
    superseded_in_client,
)
from .report import _report_mine, nudge

__all__ = [
    "MAX_PROBLEMS",
    "NUDGE_CALL_TIMEOUT",
    "NUDGE_TOTAL_BUDGET",
    "_ScanBudget",
    "_matching",
    "_qbittorrent",
    "_report_mine",
    "_superseded",
    "_upgrade_one_safe",
    "build_hybrid",
    "complete_copy",
    "listed_v1",
    "nudge",
    "rebuild",
    "replacement",
    "send_upgrade",
    "superseded_in_client",
    "switch",
    "switch_all",
    "upgrade_mine",
    "upgrade_one",
]

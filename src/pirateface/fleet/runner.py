"""pf smart-seed: the loop. Polls the Smart Seeding plan on a jittered cadence, applies each plan inside the
Smart Seeding directory, and seeds what it holds. The first plan fetch is one-shot -- a missing or failing
endpoint ends the invocation with a clean error -- while a running Smart Seeding node backs off on failures,
keeps every file it holds and deletes nothing when a fetch fails."""

import contextlib
import random
import sys
import time
from pathlib import Path

from pirateface import config, ui
from pirateface.client.torrent.session import _get_session
from pirateface.fleet import apply, heartbeat, plan
from pirateface.fleet.download import FetchError, fetch_model
from pirateface.fleet.store import HeldFile, Store, StoreError, file_path, on_disk

POLL_SECONDS = 45 * 60  # the plan is re-asked about every 45 minutes, +/- 25% jitter
JITTER = 0.25
BACKOFF_START = 60  # the first pause after a failed fetch or apply; doubles to the cap
BACKOFF_CAP = 30 * 60


def fleet_dir_of(args):
    """--dir when given, else a dedicated Smart Seeding subdirectory of the CLI's cache directory."""
    return Path(args.dir) if args.dir else Path(config.CACHE_DIR) / "fleet"


def run(args):
    if args.max_down is not None:
        config.SWARM_DOWNLOAD_RATE = args.max_down
    if args.max_up is not None:
        config.SWARM_UPLOAD_RATE = args.max_up
    fleet_dir = fleet_dir_of(args)
    try:
        fleet_dir.mkdir(parents=True, exist_ok=True)
        held = Store(fleet_dir)
        held.load()
    except (OSError, StoreError) as e:
        sys.exit(f"error: could not use the Smart Seeding directory {fleet_dir}: {e}")
    heartbeat.send(args.budget, held.entries)  # the first beat, before the first plan
    heartbeat.start(args.budget, held)
    try:
        current = plan.fetch(args.budget, held.held_roots())
    except plan.Unavailable as e:
        sys.exit(f"error: {e}")
    ui.aligned(
        [
            ("smart-seed", "pledged " + ui.gb(args.budget) + f" in {fleet_dir}"),
            ("plan", f"{len(current.models)} models, {ui.gb(current.allocated_bytes)} allocated"),
            ("holding", f"{len(held.entries)} files"),
        ]
    )
    _loop(args, fleet_dir, held, current)


def _loop(args, fleet_dir, held, current):
    handles = {}
    backoff = BACKOFF_START
    while True:
        try:
            _apply(args.budget, current, fleet_dir, held, handles)
            nxt = plan.fetch(args.budget, held.held_roots())
        except plan.Unavailable as e:
            print(
                f"[pirateface] smart-seed: {e}; what is held stays seeded. Asking again in {backoff} s.",
                file=sys.stderr,
            )
            time.sleep(backoff)
            backoff = min(backoff * 2, BACKOFF_CAP)
            continue
        except (OSError, RuntimeError) as e:
            # A local failure (disk, manifest): every held file is kept; ask again after a pause.
            print(
                f"[pirateface] smart-seed: {e}; what is held stays seeded. Asking again in {backoff} s.",
                file=sys.stderr,
            )
            time.sleep(backoff)
            backoff = min(backoff * 2, BACKOFF_CAP)
            continue
        backoff = BACKOFF_START
        current = nxt
        heartbeat.send(args.budget, held.entries)  # a beat after every rotation
        time.sleep(POLL_SECONDS * random.uniform(1 - JITTER, 1 + JITTER))


def _apply(budget_bytes, current, fleet_dir, held, handles):
    """One plan applied: prune entries whose files are gone, evict only what frees space for named
    higher-priority files, fetch the missing files, and record what was placed."""
    held.entries = [entry for entry in held.entries if on_disk(fleet_dir, entry)]
    decision = apply.decide(current, held.entries, budget_bytes, fleet_dir)
    for entry in decision.evictions:
        _evict(entry, fleet_dir, held, handles)
    for job in decision.jobs:
        _fetch(job, fleet_dir, held, handles)
    for repo_id, path, why in decision.skipped:
        print(f"[pirateface] smart-seed: skipped {repo_id} {path}: {why}")
    held.save()


def _evict(entry, fleet_dir, held, handles):
    """Delete one held file the plan named for eviction -- only files this command placed, only inside
    the Smart Seeding directory -- and stop seeding the torrent when its last file is gone."""
    held.entries.remove(entry)
    if on_disk(fleet_dir, entry):
        file_path(fleet_dir, entry).unlink()
        print(f"[pirateface] smart-seed: evicted {entry.repo_id} {entry.path} ({ui.gb(entry.size_bytes)})")
    if not any(other.infohash == entry.infohash for other in held.entries):
        handle = handles.pop(entry.infohash, None)
        if handle is not None:
            with contextlib.suppress(Exception):
                _get_session().remove_torrent(handle)


def _fetch(job, fleet_dir, held, handles):
    """Download one model's missing files, then record them. A model whose bytes did not arrive keeps
    whatever files did: libtorrent re-checks them on the next attempt instead of starting over."""
    model = job.model
    try:
        name, placed = fetch_model(model, job.files, fleet_dir, handles)
    except FetchError as e:
        print(f"[pirateface] smart-seed: {e}; its held files are kept, asking again later")
        name = getattr(e, "torrent_name", None)
        placed = getattr(e, "placed", ())
    except (RuntimeError, TimeoutError, OSError) as e:
        print(f"[pirateface] smart-seed: {model.repo_id}: {e}; its held files are kept, asking again later")
        name = getattr(e, "torrent_name", None)
        placed = getattr(e, "placed", ())
    for file in placed:
        held.entries.append(
            HeldFile(
                path=file.path,
                file_root=file.file_root,
                infohash=model.infohash,
                repo_id=model.repo_id,
                torrent_name=name,
                size_bytes=file.size_bytes,
            )
        )

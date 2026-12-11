"""pf seed: share a model on Pirate Face. Listed already -> seed it (here). Not listed -> package, submit and seed it
(submit/). --hf-cache does that for the whole Hugging Face cache (cache.py). Local files are only read, never changed."""

import os
import sys
from pathlib import Path

from pirateface import magnet, ui
from pirateface._internal.atomic import write_bytes
from pirateface._internal.regex import COMMIT_ANY, REPO_STRICT, WEIGHT
from pirateface.client import api, torrent
from pirateface.config import API, SEEDS
from pirateface.index import seeding as index_seeding
from pirateface.seed import clients, package, upgrade, user
from pirateface.seed.per_file.command import seed_model, update_all
from pirateface.seed.submit.command import start_seeding, submit, submit_new
from pirateface.seed.submit.helpers import hashing_threads
from pirateface.seed.user import SeedError


def local_copy(repo, revision, download):
    """The model's folder in the Hugging Face cache; downloads it first if download and it isn't there."""
    from huggingface_hub import snapshot_download

    try:
        return Path(snapshot_download(repo, revision=revision, local_files_only=True))
    except Exception:
        if not download:
            return None
    print(f"==> Downloading {repo}")
    os.environ["PF_NO_RESCUE"] = "1"  # we're about to submit it ourselves
    try:
        return Path(snapshot_download(repo, revision=revision, max_workers=1))
    except Exception as e:  # not an OSError-only path: huggingface_hub raises plain exceptions
        raise SeedError(f"could not download {repo}: {e}") from e


def weights(src, paths):
    """The weight files (each quant's own files) among paths that src has."""
    return {p for p in paths if WEIGHT.search(p) and Path(src, p).is_file()} if src else set()


def matching_quant(repo, src):
    """The listed quant whose weight files src has most of, or None for the default torrent.
    A revision can have one torrent per quant (say UD-Q8_K_XL and UD-IQ4_XS)."""
    answer = api.lookup_soft(repo)  # an outage becomes None; the .torrent fetch reports it
    quants = (answer.entry.get("quants") or []) if answer and answer.found else []
    best = max(
        ((q, len(weights(src, [f["path"] for f in q["files"]]))) for q in quants),
        key=lambda t: t[1],
        default=(None, 0),
    )
    return best[0]["quant"] if best[0] and len(quants) > 1 and best[1] else None


def seed_listed(repo, src, key, per_file=False):
    """Seed the torrent Pirate Face already lists, with whatever files src has."""
    try:
        data = api.torrent_file(repo, matching_quant(repo, src))
    except api.Unreachable as e:
        raise SeedError(f"could not reach {API}") from e
    if not data:
        raise SeedError(f"Pirate Face has no .torrent for {repo} you can use yet (license terms?). See {API}/{repo}")
    try:
        paths = [p for p, _, _ in torrent.files_in(data)]
    except torrent.Unsafe as e:
        raise SeedError(f"Pirate Face's .torrent for {repo} lists paths pf won't write: {e}") from e
    package.check_listing(data, paths)
    mine = weights(src, [str(p.relative_to(src)) for p in Path(src).rglob("*")]) if src else set()
    if mine and not weights(src, paths):
        # Another quant of this revision: seeding the listed torrent would download it instead.
        raise SeedError(
            f"Pirate Face doesn't list your files for {repo} yet ({', '.join(sorted(mine)[:3])}). "
            f"Submit them as their own torrent: pf submit --repo {repo} {src}"
        )
    trackers = api.trackers(key)
    data = package.with_trackers(data, trackers)
    name, v1, v2, single = package.info(data)
    out = Path(SEEDS, package.seeds_folder(repo, v1))
    save_dir = out / "files"
    have = package.link_existing(src, save_dir if single else save_dir / name, paths) if src else 0
    torrent_path = out / f"{name}.torrent"
    out.mkdir(parents=True, exist_ok=True)  # link_existing makes it only when there is a file to link
    write_bytes(torrent_path, data)
    rest = "" if have == len(paths) else "; the client downloads the rest"
    print(f"==> {repo} is on Pirate Face. You have {have} of its {len(paths)} files{rest}.")
    if not v2 and not single and 0 < have < len(paths):
        print(
            f"    This listing is v1 only. Pieces that cross a file edge also hold the next file's bytes, so the client fetches those too and rewrites the edges of your files with the same bytes (your files stay intact). To seed only your files, rebuild it as a hybrid from a complete copy: pf seed --upgrade {repo}"
        )
    upgrade.nudge(repo, name)
    start_seeding(repo, data, save_dir, v1, v2, name, trackers, torrent_path, wait=False, per_file=per_file)
    if per_file:
        seed_model(data, save_dir, v1, label=repo)


def seed(repo, folder=None, revision=None, per_file=False, threads=1):
    if not REPO_STRICT.fullmatch(repo):
        raise SeedError("the repo must look like author/model")
    if revision and not COMMIT_ANY.fullmatch(revision):
        raise SeedError("--revision must be a full 40-character commit ID")
    if folder and not Path(folder).is_dir():
        raise SeedError(f"{folder} is not a folder")
    key = user.load_key()
    answer = api.lookup_soft(repo)
    if answer is None:
        raise SeedError(f"could not reach {API}")
    if answer.license_required:
        raise SeedError(f"accept the license terms at {API}/{repo}")
    if answer.not_listed:
        src = Path(folder) if folder else local_copy(repo, revision, download=True)
        submit_new(repo, src, revision or (None if folder else src.name), key, per_file=per_file, threads=threads)
    else:
        src = Path(folder) if folder else local_copy(repo, answer.entry.get("revision"), download=False)
        seed_listed(repo, src, key, per_file)


def update_trackers():
    """Add this account's seeding tracker to every Pirate Face torrent already in the client. Trackers are
    outside the info dict: the infohash stays the same and nothing is downloaded again. A client seeding a
    magnet index build also gets the newest build (index/seeding.py)."""
    mine = user.seeding_tracker_or_fail()
    print("==> Adding your seeding tracker to Pirate Face torrents")
    try:
        clients.update_trackers(mine)
        index_seeding.add_newest(mine)
    except RuntimeError as e:
        raise SeedError(str(e)) from e
    print("    Done. Pirate Face counts your seeding from the next announce (within 10 minutes).")
    upgrade.nudge()


def run(args):
    user.YES = args.yes
    try:
        if args.cmd != "submit" and args.comfyui:
            if (
                args.repo_id
                or args.update_trackers
                or args.update_per_file
                or args.upgrade
                or args.mine
                or args.hf_cache
            ):
                raise SeedError("--comfyui can't be combined with other seed modes")
            args.from_cache = True  # --comfyui implies --from-cache
        if args.cmd == "submit":
            submit(args)
        elif args.repo_id and (m := magnet.target_magnet(args.repo_id)):
            if args.revision:
                raise SeedError("--revision can't be used with a magnet or infohash")
            if (
                args.update_trackers
                or args.update_per_file
                or args.hf_cache
                or args.from_cache
                or args.upgrade
                or args.mine
            ):
                raise SeedError("a magnet or infohash can't be combined with other seed modes")
            if not args.folder:
                raise SeedError("a magnet or infohash needs a folder: pf seed <magnet> FOLDER")
            if not Path(args.folder).is_dir():
                raise SeedError(f"{args.folder} is not a folder")
            magnet.seed(m, args.folder)
            ui.star_hint()
        elif args.update_trackers:
            update_trackers()
        elif args.update_per_file:
            update_all()
        elif args.from_cache:
            from pirateface.seed import from_cache

            from_cache.seed_from_cache(args.per_file, args.comfyui)
        elif args.upgrade:
            if args.repo_id:
                upgrade.rebuild(args.repo_id)
            elif args.mine:
                upgrade.upgrade_mine()
            else:
                upgrade.switch_all()
        elif args.hf_cache:
            from pirateface.seed import cache  # imports this module for seed_listed

            cache.seed_cache(args.per_file, hashing_threads(args.hashing_threads))
        elif args.repo_id:
            if not REPO_STRICT.fullmatch(args.repo_id):
                raise SeedError(magnet.NOT_A_TARGET.format(target=args.repo_id))
            seed(args.repo_id, args.folder, args.revision, args.per_file, hashing_threads(args.hashing_threads))
        else:
            raise SeedError(
                "give a repo (author/model), --hf-cache, --from-cache, --update-trackers, --update-per-file or --upgrade"
            )
    except user.RateLimited as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(75)  # same code as package.sh, so scripts that loop over models can stop
    except (SeedError, package.LinkError) as e:
        sys.exit(f"error: {e}")
    except OSError as e:  # unreadable file, full disk, path too long: a message, not a stack trace
        hint = ""
        if os.name == "nt" and len(str(e.filename or "")) >= 260:
            hint = " (path over 260 characters: use a shorter --out, or turn on Windows long paths)"
        sys.exit(f"error: {e}{hint}")

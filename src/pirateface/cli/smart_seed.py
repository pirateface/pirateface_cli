import argparse
import sys
from contextlib import redirect_stdout

from pirateface.cli.arguments import (
    _account_copies,
    _Authors,
    _budget_or_zero,
    _connections,
    _file_size_gb,
    _hashing_threads,
    _max_size,
    _nonempty,
    _swarm_rate,
    _work_name,
)

_SMART_SEED_DESCRIPTION = (
    "Smart Seeding pledges a disk budget. The node downloads the individual model files the network "
    "needs most -- ranked by scarcity and demand -- into a dedicated folder, and seeds them from there, "
    "up to four models at a time. It "
    "re-checks the plan about every 45 minutes and evicts only the files the plan names, and only when "
    "higher-priority files need the space. Files are only ever placed inside the Smart Seeding directory; user "
    "download folders are never touched. A saved account key is announced on its own tracker, which is what "
    "seeding points are counted from. Keeps running to keep seeding; Ctrl-C stops it. With --client "
    "qbittorrent the torrents run in qBittorrent instead, one new model at a time, which keeps seeding after pf stops; "
    "pf runs to follow the plan."
)


def _add_smart_seed_options(fl):
    """The Smart Seeding options of pf smart-seed and pf seed. On pf seed, --budget or --build activates it."""
    budget_help = "disk space to pledge: a size like 200G or 1.5T (binary units), or a whole number of bytes. "
    budget_help += "Required, except with --build"
    fl.add_argument(
        "--budget",
        default=None,
        type=_budget_or_zero,
        metavar="SIZE",
        help=budget_help,
    )
    fl.add_argument(
        "--build",
        action="store_true",
        help="also build queued models from Hugging Face, submit them under your account and seed them; needs your "
        "Pirate Face key. They take at most a quarter of --budget and are never removed automatically. A model that "
        "does not fit is still built and submitted, but not kept. Without --budget (or with 0) it only builds and "
        "submits, and keeps nothing on disk; run it again to start another worker beside it",
    )
    fl.add_argument(
        "--max-size",
        type=_max_size,
        metavar="GiB",
        help="with --build: biggest model to build, in GiB; 0 means any size (default: the server's 500 GiB cap)",
    )
    fl.add_argument(
        "--dir",
        type=_nonempty,
        metavar="PATH",
        help="the Smart Seeding directory (default: a fleet subdirectory of the CLI's cache directory)",
    )
    fl.add_argument(
        "--stats-dir",
        type=_nonempty,
        metavar="PATH",
        help="write live Smart Seeding JSON to PATH/smart-seed-PID.json every two seconds, outside --dir",
    )
    fl.add_argument(
        "--max-down",
        dest="max_down",
        type=_swarm_rate,
        metavar="MB/s",
        help="cap Smart Seeding's download at this many decimal MB/s (default: unlimited)",
    )
    fl.add_argument(
        "--max-up",
        dest="max_up",
        type=_swarm_rate,
        metavar="MB/s",
        help="cap Smart Seeding's upload at this many decimal MB/s (default: unlimited)",
    )
    fl.add_argument(
        "--unrecorded",
        choices=("ask", "delete", "keep"),
        help="files in the Smart Seeding directory that its manifest does not list (old-layout leftovers, "
        "interrupted fetches): ask at startup (default; Enter, no terminal or no answer in 120 s = keep), delete "
        "them, or keep them to repair by hand. Kept files count against the budget",
    )
    fl.add_argument(
        "--name",
        type=_work_name,
        help="optional label for this Smart Seeding node, sent with every beat and plan request "
        "(1 to 24 letters, digits, . _ -)",
    )
    fl.add_argument(
        "--status",
        action="store_true",
        help="list local Smart Seeding nodes and build workers and their last activity",
    )
    fl.add_argument("--json", action="store_true", help="print --status as JSON")
    fl.add_argument(
        "--log-json",
        action="store_true",
        help="with --build: emit worker events as JSON lines on stdout and human messages on stderr",
    )
    fl.add_argument(
        "--connections",
        type=_connections,
        default=None,
        metavar="N",
        help="with --build: connections to Hugging Face's Xet storage at once, 1 to 8 (default 4)",
    )
    fl.add_argument(
        "--client",
        choices=("internal", "qbittorrent"),
        default=None,
        help="where the torrents run: pf's own session (internal, the default; seeds while pf runs) or "
        "qBittorrent over its Web UI (QBT_URL, QBT_USER, QBT_PASS; keeps seeding after pf stops). "
        "qBittorrent must see --dir at the same path. Not with --build",
    )
    fl.add_argument(
        "--max-account-copies",
        type=_account_copies,
        metavar="N",
        help="download no file that N other nodes of your account already have, 1 to 8 (default: the server's choice)",
    )
    fl.add_argument(
        "--file-size-gb",
        type=_file_size_gb,
        metavar="MIN:MAX",
        help="download only files from MIN to MAX decimal GB, for example 1:50 or 0.5:20",
    )
    fl.add_argument(
        "--avoid-author",
        action=_Authors,
        metavar="AUTHOR",
        help="download nothing from this Hugging Face user or organization; repeatable, or separated by commas "
        "(at most 100)",
    )


def register(sub):
    fl = sub.add_parser(
        "smart-seed",
        help="pledge a disk budget; download and seed the most-needed model files",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=_SMART_SEED_DESCRIPTION,
    )
    _add_smart_seed_options(fl)
    fl.add_argument(
        "--hashing-threads",
        type=_hashing_threads,
        default=None,
        metavar="N",
        help="with --build: hash up to N files at once (1 to 256; default: 1, or PF_HASHING_THREADS)",
    )


_STATUS_CONFLICTS = (
    ("--budget", lambda args: getattr(args, "budget", None) is not None),
    ("--build", lambda args: getattr(args, "build", False)),
    ("--log-json", lambda args: getattr(args, "log_json", False)),
    ("--hf-cache", lambda args: getattr(args, "hf_cache", False)),
    ("--from-cache", lambda args: getattr(args, "from_cache", False)),
    ("--comfyui", lambda args: getattr(args, "comfyui", None) is not None),
    ("--update-per-file", lambda args: getattr(args, "update_per_file", False)),
    ("--upgrade", lambda args: getattr(args, "upgrade", False)),
    ("--dual-seed", lambda args: getattr(args, "dual_seed", False)),
    ("--update-trackers", lambda args: getattr(args, "update_trackers", False)),
    ("--dry-run", lambda args: getattr(args, "dry_run", False)),
    ("--revision", lambda args: getattr(args, "revision", None) is not None),
    ("--include-key-files", lambda args: getattr(args, "include_key_files", False)),
    ("--accept-terms", lambda args: getattr(args, "accept_terms", None) is not None),
    ("--mine", lambda args: getattr(args, "mine", False)),
    ("--limit", lambda args: getattr(args, "limit", None) is not None),
    ("--max-ram-gb", lambda args: getattr(args, "max_ram_gb", None) is not None),
    ("--max-size", lambda args: getattr(args, "max_size", None) is not None),
    ("--dir", lambda args: getattr(args, "dir", None) is not None),
    ("--stats-dir", lambda args: getattr(args, "stats_dir", None) is not None),
    ("--max-down", lambda args: getattr(args, "max_down", None) is not None),
    ("--max-up", lambda args: getattr(args, "max_up", None) is not None),
    ("--unrecorded", lambda args: getattr(args, "unrecorded", None) is not None),
    ("--connections", lambda args: getattr(args, "connections", None) is not None),
    ("--client", lambda args: getattr(args, "client", None) is not None),
    ("--max-account-copies", lambda args: getattr(args, "max_account_copies", None) is not None),
    ("--file-size-gb", lambda args: getattr(args, "file_size_gb", None) is not None),
    ("--avoid-author", lambda args: getattr(args, "avoid_author", None) is not None),
    ("--hashing-threads", lambda args: getattr(args, "hashing_threads", None) is not None),
)


def _status_mode(args):
    """Run --status, or return None when it is not requested. Shared by pf seed and pf smart-seed."""
    if not getattr(args, "status", False):
        if getattr(args, "json", False):
            sys.exit("error: --json requires --status")
        return None
    conflicts = []
    if getattr(args, "repo_id", None) or getattr(args, "folder", None):
        conflicts.append("a model repo or folder")
    conflicts.extend(flag for flag, given in _STATUS_CONFLICTS if given(args))
    if conflicts:
        sys.exit(f"error: --status cannot be used with {', '.join(conflicts)}")
    from pirateface.work import control

    try:
        return control.run(args, seeders=True)
    except OSError as e:
        sys.exit(f"error: could not access local worker status: {e}")


def run(args):
    if (status := _status_mode(args)) is not None:
        return status
    if getattr(args, "log_json", False) and not args.build:
        sys.exit("error: --log-json requires --build")
    if args.max_size is not None and not args.build:
        sys.exit("error: --max-size requires --build")
    if getattr(args, "connections", None) is not None and not args.build:
        sys.exit("error: --connections requires --build")
    if getattr(args, "hashing_threads", None) is not None and not args.build:
        sys.exit("error: --hashing-threads requires --build when a budget is set")
    if args.budget is None:
        if not args.build:
            sys.exit("error: --budget SIZE is required, for example --budget 200G; only --build works without it")
        args.budget = 0
    if not args.budget and not args.build:
        sys.exit("error: --budget 0 needs --build; to download and seed, use a budget above zero bytes")
    if not args.budget and (args.max_account_copies or args.file_size_gb or args.avoid_author):
        sys.exit(
            "error: --max-account-copies, --file-size-gb and --avoid-author need a --budget: they choose what is "
            "downloaded, not what is built"
        )
    if args.build and args.client == "qbittorrent":
        # The builder seeds from pf's own session, which would then run beside qBittorrent, outside its network settings.
        sys.exit("error: --build does not work with --client qbittorrent: built models are seeded by pf's own session")
    from pirateface import fleet

    if getattr(args, "log_json", False):
        events = sys.stdout
        with redirect_stdout(sys.stderr):
            return fleet.run(args, events=events)
    return fleet.run(args)

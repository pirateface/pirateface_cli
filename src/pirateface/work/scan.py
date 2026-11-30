"""Level 2 of the trust layer: scan a leased job's GGUF pieces with gguf-radar before it is reported.

gguf-radar is an optional extra (`pip install pirateface[scan]`), never a hard dependency. This module
never changes whether a job is built, listed or retried: a missing scanner, an unreadable repository, a
crash or a timeout all come back as a verdict of `UNAVAILABLE` or `ERROR`, and the job is reported
without a clean bill of health. Only GGUF pieces are scanned; a job with none is skipped cleanly.

The rescue lane streams model bytes through memory, so the scan reads the Hugging Face source directly.
gguf-radar fetches only the small parts it needs (the header and the end of each file), one worker at a
time, capped by `PF_SCAN_MAX_FILES` and `PF_SCAN_TIMEOUT`, so it does not compete with the build.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from pirateface.config import flag

SCANNER = "gguf-radar"
DEFAULT_TIMEOUT = 120.0  # seconds; well under the 10-minute lease, so a slow scan cannot lapse the job
DEFAULT_MAX_FILES = 8  # shards of one quantisation count separately; this bounds a huge repository
REQUEST_TIMEOUT = 30.0  # gguf-radar's own per-request wait, which keeps a hung fetch inside the overall cap
SEVERITY = {"CLEAN": 0, "ERROR": 1, "SUSPICIOUS": 2, "MALICIOUS": 3}


def enabled(cli_flag=False):
    """Opt-in: `pf work --scan`, or PF_RESCUE_SCAN=1 for a worker that always scans."""
    return cli_flag or flag("PF_RESCUE_SCAN")


def _timeout():
    try:
        return max(1.0, float(os.environ.get("PF_SCAN_TIMEOUT", DEFAULT_TIMEOUT)))
    except ValueError:
        return DEFAULT_TIMEOUT


def _max_files():
    try:
        return max(1, int(os.environ.get("PF_SCAN_MAX_FILES", DEFAULT_MAX_FILES)))
    except ValueError:
        return DEFAULT_MAX_FILES


def _version():
    try:
        return version(SCANNER)
    except PackageNotFoundError:
        return None


def _command():
    """The gguf-radar command, or None when the optional extra is not installed."""
    found = shutil.which("gguf-radar")
    if found:
        return [found]
    beside = Path(sys.executable).parent / "gguf-radar"
    if beside.exists():
        return [str(beside)]
    try:
        import gguf_radar  # noqa: F401
    except ImportError:
        return None
    return [sys.executable, "-m", "gguf_radar"]


def _gguf_targets(job, max_files):
    """Pinned Hugging Face file addresses for the job's GGUF pieces, and whether any were left out."""
    repo, revision = job["repoId"], job.get("revision")
    paths = [str(f.get("path", "")) for f in job.get("files", []) if str(f.get("path", "")).lower().endswith(".gguf")]
    if revision:
        base = f"https://huggingface.co/{repo}/blob/{revision}"
    else:
        base = f"https://huggingface.co/{repo}/resolve/main"
    return [f"{base}/{path}" for path in paths[:max_files]], len(paths) > max_files


def _verdict(report):
    """The most serious file verdict in a gguf-radar report, or None when it cannot be read."""
    try:
        files = [f for result in report["results"] for f in result.get("files", [])]
    except (KeyError, TypeError, AttributeError):
        return None
    if not files:
        return None
    return max((f.get("verdict", "ERROR") for f in files), key=lambda v: SEVERITY.get(v, 1))


def _findings(report):
    """Template findings plus structural anomalies across every file the report lists."""
    try:
        files = [f for result in report["results"] for f in result.get("files", [])]
    except (KeyError, TypeError, AttributeError):
        return 0
    return sum(len(f.get("template_findings") or []) + len(f.get("anomalies") or []) for f in files)


def _result(verdict, started, findings=0, error=None):
    scan = {
        "verdict": verdict,
        "scanner": SCANNER,
        "scannerVersion": _version(),
        "findings": findings,
        "cleanedCopyAvailable": False,  # the rescue lane writes no cleaned copy; reserved for a later sanitizer
        "durationMs": int((time.monotonic() - started) * 1000),
    }
    if error:
        scan["error"] = error
    return scan


def scan_job(job):
    """Scan one job's GGUF pieces. Always returns a report; never raises, never blocks the job.

    Verdicts: CLEAN, SUSPICIOUS, MALICIOUS and ERROR come from gguf-radar. SKIPPED means the job holds no
    GGUF piece. UNAVAILABLE means the optional scanner is not installed. None of them is a claim of safety.
    """
    started = time.monotonic()
    targets, truncated = _gguf_targets(job, _max_files())
    if not targets:
        return _result("SKIPPED", started)
    command = _command()
    if command is None:
        return _result("UNAVAILABLE", started, error="gguf-radar is not installed (pip install pirateface[scan])")
    argv = [
        *command,
        "scan",
        *targets,
        "--json",
        "-",
        "--no-color",
        "--workers",
        "1",
        "--timeout",
        str(int(REQUEST_TIMEOUT)),
    ]
    try:
        run = subprocess.run(argv, capture_output=True, text=True, timeout=_timeout(), check=False)
    except subprocess.TimeoutExpired:
        return _result("ERROR", started, error=f"scan timed out after {_timeout():.0f} s")
    except OSError as e:
        return _result("ERROR", started, error=f"could not run gguf-radar ({e})")
    try:
        report = json.loads(run.stdout)
    except (TypeError, ValueError):
        return _result("ERROR", started, error=f"gguf-radar gave no readable report (exit {run.returncode})")
    verdict = _verdict(report)
    if verdict is None:
        return _result("ERROR", started, error="gguf-radar reported no files")
    if truncated:
        return _result(
            "ERROR",
            started,
            _findings(report),
            error=f"only {len(targets)} GGUF pieces scanned; the job holds more",
        )
    return _result(verdict, started, _findings(report))

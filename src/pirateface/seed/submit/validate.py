import hashlib
import re
import urllib.parse
from pathlib import Path

from pirateface import ui
from pirateface._internal.regex import COMMIT_ANY, REPO_STRICT
from pirateface.client import api
from pirateface.config import API
from pirateface.seed import hub
from pirateface.seed.submit.helpers import UPGRADE, leftover_files
from pirateface.seed.user import SeedError


def check_repo(repo, label="the repo"):
    """label: what the message calls the value, such as the flag it came from."""
    if not REPO_STRICT.fullmatch(repo):
        raise SeedError(f"{label} must look like author/model")


def check_revision(revision):
    """No revision is fine: the caller then finds the commit itself."""
    if revision and not COMMIT_ANY.fullmatch(revision):
        raise SeedError("--revision must be a full 40-character commit ID")


def check_folder(folder):
    if not Path(folder).is_dir():
        raise SeedError(f"{folder} is not a folder")


def check_web_seed(url):
    """The site stores a direct listing's web seed (BEP 19 base URL) as given; only its form is checked here."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise SeedError("--web-seed must be an https:// URL without a user name or password")


def check_direct_flags(args):
    """--name and --web-seed: only for direct listings, and well formed."""
    if args.name and not args.direct:
        raise SeedError(
            "--name is only for direct listings (--direct): a Hugging Face model's torrent is named after its commit"
        )
    if args.name and not re.fullmatch(r"[A-Za-z0-9._-]+", args.name):
        raise SeedError("--name may only use letters, numbers, . _ -")
    if args.web_seed:
        if not args.direct:
            raise SeedError("--web-seed is only for direct listings (--direct)")
        check_web_seed(args.web_seed)


def check_submit_args(args):
    """Stop on arguments of pf submit that can't be used, before any other work."""
    if not (args.folder and args.repo):
        raise SeedError("usage: pf submit --repo author/model [options] ./model-folder")
    check_repo(args.repo, "--repo")
    check_revision(args.revision)
    check_direct_flags(args)
    check_folder(args.folder)


def check_client_version():
    """Stop before any hashing if Pirate Face no longer accepts submissions from this version."""
    minimum = api.min_client_version()
    if minimum and api.older(api.VERSION, minimum):
        raise SeedError(
            f"this is pirateface {api.VERSION}; Pirate Face now needs {minimum} or newer to submit. Upgrade: {UPGRADE}"
        )


def check_hashes(repo, commit, files, sums, src, staged):
    """Stop when an LFS file of the torrent is not the one Hugging Face lists. plan_folder() compared the others.
    Returns how many LFS files there are. staged: the folder that was hashed, where the files of src are linked."""
    lfs = [f for f in files if f["sha256"]]
    if bad := [f["path"] for f in lfs if sums[f["path"]] != f["sha256"]]:
        if left := [p for p in bad if not (staged / p).samefile(src / p)]:
            raise leftover_files(src, staged, [f"{p} has other contents" for p in left])
        raise SeedError(
            f"the SHA-256 of these files is not that of {repo} at commit {commit}, which the torrent is named after:\n    "
            + "\n    ".join(bad[:20])
            + "\nDownload them again, or pass --revision <commit>, the full 40-character commit ID they came from"
        )
    print(f"==> All {len(files)} files match huggingface.co/{repo} at commit {commit}")
    return len(lfs)


def resolve_license_inheritance(repo, revision, hf_license, licenses, requested_license=None):
    """The license Pirate Face allows for a card whose license it does not list and has no per-repo
    approval, inherited from a base model. None when the site has no verdict, so the caller keeps its
    blank-license / --license flow. Stops when the site refuses the license or when --license contradicts
    the inherited one."""
    ids = hub.license_ids(licenses)
    if hf_license in ids or hub.approved_license(repo, licenses):
        return None
    verdict = api.license_check(repo, revision)
    if verdict is None:
        return None
    canonical = {lic.lower(): lic for lic in ids}
    server_license = verdict.get("license")
    inherited_from = verdict.get("inheritedFrom")
    inherited_from = inherited_from.strip() if isinstance(inherited_from, str) and inherited_from.strip() else None
    if verdict.get("allowed") is True and isinstance(server_license, str) and server_license.strip():
        server_license = server_license.strip()
        server_license = canonical.get(server_license.lower(), server_license)
        shown_license = ui.printable(server_license)
        shown_base = ui.printable(inherited_from) if inherited_from else None
        if requested_license and requested_license.strip().lower() != server_license.lower():
            shown_req = ui.printable(requested_license)
            if shown_base:
                raise SeedError(
                    f"--license {shown_req} does not match the inherited license {shown_license} "
                    f"from base model {shown_base} that Pirate Face allows for this repo"
                )
            raise SeedError(
                f"--license {shown_req} does not match {shown_license}, the license Pirate Face allows for this repo"
            )
        if shown_base:
            if hf_license in ("-", "unknown"):
                print(f"    No license on Hugging Face. Using {shown_license} from its base model {shown_base}.")
            else:
                print(
                    f"    License is {ui.printable(hf_license)} on Hugging Face. Using {shown_license} "
                    f"from its base model {shown_base}."
                )
        return server_license
    if verdict.get("allowed") is False or verdict.get("status") in ("needs_review", "refused"):
        reason = verdict.get("reason")
        reason = ui.printable(reason.strip()) if isinstance(reason, str) and reason.strip() else None
        if verdict.get("status") == "needs_review":
            raise SeedError(
                f"{reason or f'Pirate Face needs to review the license for {repo}'}; "
                "ask Pirate Face for an approval for this repo"
            )
        raise SeedError(reason or f"Pirate Face refuses the license for {repo}")
    return None


def pick_license(repo, hf_license, licenses, answers):
    """The Pirate Face license id to submit under, settled before any hashing; stops if it isn't listed."""
    ids = hub.license_ids(licenses)
    approved = hub.approved_license(repo, licenses)
    if approved and hf_license in (approved, "other", "-"):
        # Approved one by one: with no license on Hugging Face, or "other" for a listed license, it takes the approved one.
        return approved if hf_license == "-" or (hf_license == "other" and approved in ids) else hf_license
    if hf_license in ids:
        return hf_license
    if hf_license == "-":
        lic = answers.ask(f"    License ({', '.join(ids)}): ", "license")
        if lic is not None and lic not in ids:
            raise SeedError(f"Pirate Face lists only the licenses at {API}/policy")
        return lic
    raise SeedError(f"license is {hf_license}; Pirate Face lists only the licenses at {API}/policy")


def check_license_file(lic, sums, licenses):
    """Stop if the license requires a file the torrent lacks or carries empty. Needs the checksums."""
    need = lic and hub.required_file(lic, licenses)
    if need and need not in sums:
        raise SeedError(
            f"the {lic} license requires {need} in the torrent; download it into the model folder and rerun"
        )
    if need and sums.get(need) == hashlib.sha256(b"").hexdigest():
        raise SeedError(
            f"the {lic} license requires {need} in the torrent, but it is empty; "
            "download it into the model folder and rerun"
        )

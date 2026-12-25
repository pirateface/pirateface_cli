import hashlib
import urllib.parse

from pirateface.client import api
from pirateface.config import API
from pirateface.seed import hub
from pirateface.seed.submit.helpers import UPGRADE, leftover_files
from pirateface.seed.user import SeedError


def check_web_seed(url):
    """The site stores a direct listing's web seed (BEP 19 base URL) as given; only its form is checked here."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.username or parts.password:
        raise SeedError("--web-seed must be an https:// URL without a user name or password")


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


def choose_license(repo, hf_license, sums, licenses, answers):
    """The Pirate Face license id to submit under; stops if it isn't listed or its required file is missing."""
    ids = hub.license_ids(licenses)
    approved = hub.approved_license(repo, licenses)
    if approved and hf_license in (approved, "other", "-"):
        # Approved one by one: with no license on Hugging Face, or "other" for a listed license, it takes the approved one.
        lic = approved if hf_license == "-" or (hf_license == "other" and approved in ids) else hf_license
    elif hf_license in ids:
        lic = hf_license
    elif hf_license == "-":
        lic = answers.ask(f"    License ({', '.join(ids)}): ", "license")
        if lic is not None and lic not in ids:
            raise SeedError(f"Pirate Face lists only the licenses at {API}/policy")
    else:
        raise SeedError(f"license is {hf_license}; Pirate Face lists only the licenses at {API}/policy")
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
    return lic

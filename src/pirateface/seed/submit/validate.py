import hashlib
import urllib.parse
from pathlib import Path

from pirateface._internal.folders import repo_folder
from pirateface._internal.regex import COMMIT_ANY as COMMIT
from pirateface.client import api
from pirateface.config import API
from pirateface.seed import hub, package
from pirateface.seed.submit.helpers import UPGRADE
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


def _fits(src, sizes, files):
    """True when every file of src (sizes: {path: bytes}) is in files, as hub.recent_revisions() lists them. Small
    files are read, because only the LFS files are compared after hashing."""
    for path, size in sizes.items():
        fingerprint, is_lfs, listed = files.get(path, (None, False, None))
        if size != listed:
            return False
        if not is_lfs and hashlib.sha1(b"blob %d\0" % size + Path(src, path).read_bytes()).hexdigest() != fingerprint:
            return False
    return True


def find_commit(repo, src):
    """The commit of repo that the files in src came from: the torrent's name needs it before any hashing. Taken from
    the folder of a Hugging Face cache snapshot, else the newest commit whose files fit. Stops when there is none."""
    snapshot = Path(src).resolve()
    snapshots = (f"models--{repo_folder(repo)}", "snapshots")
    if snapshot.parts[-3:-1] == snapshots and COMMIT.fullmatch(snapshot.name):
        return snapshot.name
    print(f"==> Looking for the commit of huggingface.co/{repo} that these files came from")
    sizes = {path: Path(src, path).stat().st_size for path in package.model_files(src)[0]}
    if not sizes:
        raise SeedError("no files left to package")
    revisions = hub.recent_revisions(repo)
    while True:
        try:
            commit, files = next(revisions)
        except StopIteration:
            raise SeedError(
                f"no recent commit of {repo} on Hugging Face has all the files in {src} with the same contents; "
                "rerun with --revision <commit>, the full 40-character commit ID they came from"
            ) from None
        except Exception as e:
            raise SeedError(
                f"could not read {repo} from Hugging Face ({e}); rerun with --revision <commit>, the full "
                "40-character commit ID the files came from"
            ) from e
        if _fits(src, sizes, files):
            print(f"    commit {commit}")
            return commit


def check_hugging_face(repo, revision, license, sums, licenses):
    """Compare the hashes with Hugging Face. Returns (match, revision, Hugging Face's license id). match is
    "n of the m" LFS files that are in the torrent and match, when at least one is and none differs, else None."""
    # If every Hugging Face LFS hash matches, it's listed right away instead of going to review.
    print(f"==> Checking against huggingface.co/{repo}")
    match = None
    try:
        commit, card, remote, _, _ = hub.model(repo, revision)
        lfs = {p: h for p, (h, is_lfs) in remote.items() if is_lfs}
        bad = [p for p in lfs if p in sums and sums[p] != lfs[p]]
        missing = [p for p in lfs if p not in sums]
        hf_license = hub.license_id(card, licenses)
        matched = len(lfs) - len(bad) - len(missing)
        print(f"    revision {commit}: {matched}/{len(lfs)} LFS files match, license {hf_license}")
        for p in bad:
            print(f"    MISMATCH  {p}")
        for p in missing:
            print(f"    not in torrent  {p}")
        match = f"{matched} of the {len(lfs)}" if matched and not bad else None
    except Exception as e:
        print(f"    could not read it from Hugging Face ({e}); the review team will check by hand")
        commit, hf_license = None, "-"
    if hf_license == "-" and license:
        hf_license = license
    return match, commit if match else revision, hf_license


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

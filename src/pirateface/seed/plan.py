"""What goes into the torrent of a Hugging Face repo at a commit: decided here, for every pf command that packs one."""

from pathlib import Path

from pirateface import ui
from pirateface._internal.folders import packing_name, repo_folder
from pirateface._internal.regex import COMMIT_ANY
from pirateface._internal.skip import is_skipped_path, kept_files
from pirateface.seed import hub, package
from pirateface.seed.hybrid import torrent_order
from pirateface.seed.user import SeedError


def sorted_files(files):
    """Files (dicts with a "path") in torrent order, the order the torrent lists them."""
    return sorted(files, key=lambda f: torrent_order(f["path"].split("/")))


def plan(repo, commit, listed):
    """(name of the torrent, its files in torrent order). listed: a dict with "path" and "size" per file.

    WHOLE REPO OR ONE WEIGHT VERSION: listed alone decides. pf submit and pf seed give Hugging Face's full list. pf work
    and pf seed --build give the list of the lease, which the site may limit to one weight version of the repo.

    A path that can't be stored everywhere refuses the repo: without that file, or with another name for it, the
    torrent would not be the repo's."""
    files = sorted_files(kept_files(listed))
    if not files:
        raise SeedError(f"{repo}: every file is left out of the torrent; nothing to build")
    if problems := package.unportable([f["path"] for f in files]):
        raise SeedError(f"{repo} has paths a torrent can't list: {'; '.join(problems[:3])}")
    return packing_name(repo, commit), files


def plan_folder(repo, src, revision):
    """(Hugging Face's answer about the commit, name, files) for a folder that holds the files of repo at revision.
    Without a revision: the commit of a Hugging Face cache snapshot, else the recent commit that src holds every file
    of. When src holds several, the newest is taken only if all of them pack the same files. Stops before any hashing."""
    snapshot = Path(src).resolve()
    if snapshot.parts[-3:-1] == (f"models--{repo_folder(repo)}", "snapshots") and COMMIT_ANY.fullmatch(snapshot.name):
        revision = revision or snapshot.name
    print(f"==> Comparing {src} with the files of huggingface.co/{repo}")
    revisions, fits, closest = hub.revisions(repo, revision), [], None
    while True:
        try:
            answer, listed = next(revisions)
        except StopIteration:
            break
        except Exception as e:
            raise SeedError(f"could not read the files of {repo} from Hugging Face ({e}), so nothing was packed") from e
        try:
            name, files = plan(repo, answer["sha"], listed)
            problems = package.differences(src, files)
        except SeedError as e:
            problems = [str(e)]
        if problems:
            closest = closest or (answer["sha"], problems)
        else:
            fits.append((answer, name, files))
    if not fits:
        commit, problems = closest
        more = f"\n    and {len(problems) - 20} more" if len(problems) > 20 else ""
        raise SeedError(
            f"{src} does not hold the files of {repo} at commit {commit}:\n    "
            + "\n    ".join(problems[:20])
            + more
            + "\nDownload them again, or pass --revision <commit>, the full 40-character commit ID they came from"
        )
    packs = [{(f["path"], f["size"], f["sha256"], f["blobId"]) for f in files} for _, _, files in fits]
    if differ := sorted({path for path, *_ in set.union(*packs) - set.intersection(*packs)}):
        raise SeedError(
            f"{src} fits several commits of {repo}, so pf cannot tell which one it came from:\n    "
            + "\n    ".join(answer["sha"] for answer, _, _ in fits)
            + f"\nThey differ in {', '.join(differ[:5])}. Rerun with --revision <commit>"
        )
    packed = {f["path"] for f in fits[0][2]}
    local = (p.relative_to(src).as_posix() for p in Path(src).rglob("*") if p.is_file())
    if extra := sorted(p for p in local if p not in packed and not is_skipped_path(p)):
        print(f"    ignoring {ui.many(len(extra), 'file')} that the commit does not have, such as {extra[0]}")
    print(f"    commit {fits[0][0]['sha']}")
    return fits[0]

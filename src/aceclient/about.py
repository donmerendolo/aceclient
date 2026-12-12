"""What this aceclient is: its version, and the commit its code comes from."""

import functools
import importlib.metadata
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
SHA = re.compile(r"[0-9a-f]{40}")


def version():
    return importlib.metadata.version("aceclient-p2p")


@functools.cache
def commit():
    """The commit this code comes from, or None if that can't be told: written
    into the package when a release is built (COMMIT, see release.yml), else
    read from the git checkout it runs from (an install from a clone, kept up
    to date by contrib/update.sh), by reading its files: no git needed. Changes
    not committed yet aren't told."""
    try:
        sha = (HERE / "COMMIT").read_text().strip()
        return sha if SHA.fullmatch(sha) else None
    except OSError:
        pass
    git = HERE.parent.parent / ".git"  # src/aceclient in the checkout only
    try:
        if git.is_file():  # a worktree: "gitdir: <its folder>"
            git = git.parent / git.read_text().split(":", 1)[1].strip()
        return head(git)
    except (OSError, IndexError, UnicodeDecodeError):
        return None


def head(git):
    """The commit HEAD is at in a .git folder, or None."""
    ref = (git / "HEAD").read_text().strip()
    if SHA.fullmatch(ref):  # detached
        return ref
    if not ref.startswith("ref: "):
        return None
    name = ref[5:]
    common = git
    if (git / "commondir").is_file():  # a worktree's branches are the main one's
        common = git / (git / "commondir").read_text().strip()
    for folder in (git, common):
        if (folder / name).is_file():
            sha = (folder / name).read_text().strip()
            return sha if SHA.fullmatch(sha) else None
    packed = common / "packed-refs"
    if packed.is_file():
        for line in packed.read_text().splitlines():
            sha, _, refname = line.partition(" ")
            if refname == name and SHA.fullmatch(sha):
                return sha
    return None


def describe():
    """'0.5.0 (commit 1a2b3c4d5e6f)', or the version alone."""
    sha = commit()
    return f"{version()} (commit {sha[:12]})" if sha else version()

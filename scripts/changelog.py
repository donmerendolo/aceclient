"""The newest released version in CHANGELOG.md, which is what a release publishes.

    python scripts/changelog.py          # its version ("" if none is released yet)
    python scripts/changelog.py --notes  # its section, as the release notes

A section like `## [0.2.0] - 2027-01-15` is a release: the Release workflow
publishes it once CI passes on main. `## [Unreleased]` collects changes until then.
Stdlib only: it runs before anything is installed.
"""

import re
import sys
from pathlib import Path

HEADING = re.compile(r"^## \[([^\]]+)\](?: - (\S+))?\s*$", re.MULTILINE)
VERSION = re.compile(r"\d+\.\d+\.\d+")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def sections(text):
    """[(name, date or None, body)] of every `## [...]` section, newest first."""
    found = list(HEADING.finditer(text))
    return [
        (m[1], m[2], text[m.end() : nxt.start() if nxt else len(text)].strip())
        for m, nxt in zip(found, [*found[1:], None], strict=True)
    ]


def released(text):
    """(version, notes) of the newest released section, or None; ValueError if
    the file is malformed in a way that would publish something wrong."""
    versions = [s for s in sections(text) if s[0] != "Unreleased"]
    for name, date, body in versions:
        if not VERSION.fullmatch(name):
            raise ValueError(f"[{name}] is not a version (X.Y.Z)")
        if not (date and DATE.fullmatch(date)):
            raise ValueError(f"[{name}] needs a date: ## [{name}] - YYYY-MM-DD")
        if not body:
            raise ValueError(f"[{name}] says nothing")
    numbers = [tuple(map(int, s[0].split("."))) for s in versions]
    if numbers != sorted(set(numbers), reverse=True):
        raise ValueError("versions must go newest first, each once")
    return (versions[0][0], versions[0][2]) if versions else None


def main():
    text = (Path(__file__).parent.parent / "CHANGELOG.md").read_text("utf-8")
    newest = released(text)
    if newest is None:
        print()
    elif sys.argv[1:] == ["--notes"]:
        print(newest[1])
    else:
        print(newest[0])


if __name__ == "__main__":
    main()

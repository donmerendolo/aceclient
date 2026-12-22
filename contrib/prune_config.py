"""Take the settings aceclient no longer uses out of a config file, each with the
comments right above it (as config.example.toml lays them out), drop the header
of a section that is gone as a whole, and give the
renamed ones their new name (value kept; the old name in comments too).

    sudo /opt/aceclient/.venv/bin/python /opt/aceclient/contrib/prune_config.py \\
        /etc/aceclient/config.toml           # removes them (the file keeps its owner
                                              # and mode)
    ... prune_config.py --check FILE          # only lists them; exit 1 if any
    ... prune_config.py --comment-defaults FILE
                                              # also comments out keys set to
                                              # their current default value

The rest of the file is left as it is, byte for byte.
"""

import contextlib
import re
import sys
import tomllib

from aceclient.config import REMOVED, RENAMED, Settings

SECTION = re.compile(r"^\s*\[([A-Za-z0-9_.]+)\]\s*(#.*)?$")
KEY = re.compile(r"^\s*([A-Za-z0-9_]+)\s*=")
COMMENTED_KEY = re.compile(r"^\s*#\s*([A-Za-z0-9_]+)\s*=\s*(.+)$")


def _commented_key(line):
    """Return the key name if `line` is a commented-out TOML assignment, else None."""
    if not (m := COMMENTED_KEY.match(line)):
        return None
    try:
        tomllib.loads(f"{m[1]} = {m[2].strip()}")
    except tomllib.TOMLDecodeError:
        return None
    return m[1]


def _pop_comments(out):
    """Pop prose comment lines immediately above a removed key/section, stopping
    before any preceding commented-out key assignment."""
    while out and out[-1].lstrip().startswith("#") and _commented_key(out[-1]) is None:
        out.pop()


def _is_default(defaults, section, key, line):
    """Whether single-line assignment `line` sets section.key to its default."""
    sec = getattr(defaults, section, None) if section else None
    if sec is None or not hasattr(sec, key):
        return False
    try:
        parsed = tomllib.loads(line)
    except tomllib.TOMLDecodeError:
        return False
    if key not in parsed:
        return False
    val, default = parsed[key], getattr(sec, key)
    return isinstance(val, bool) is isinstance(default, bool) and val == default


def _whole(lines):
    """The lines, with those of a value that takes several (a list) as one."""
    i = 0
    while i < len(lines):
        end = i + 1
        if KEY.match(lines[i]):
            for j in range(i + 1, len(lines) + 1):
                with contextlib.suppress(tomllib.TOMLDecodeError):
                    tomllib.loads("".join(lines[i:j]))
                    end = j
                    break
        yield "".join(lines[i:end])
        i = end


def prune(lines, comment_defaults=False):
    """(lines kept, [(section.key, why)] taken out, renamed, or commented)."""
    defaults = Settings()
    out, gone, section = [], [], None
    for line in _whole(lines):
        if m := SECTION.match(line):
            section = m[1]
            if not hasattr(defaults, section) and any(
                k.startswith(f"{section}.") for k in REMOVED
            ):  # a section that is gone: its header, comments and blank line too
                gone.append((section, "section no longer used"))
                _pop_comments(out)
                if out and not out[-1].strip():
                    out.pop()
                continue
        elif line.lstrip().startswith("#"):
            if (ckey := _commented_key(line)) is not None:
                if new := RENAMED.get(f"{section}.{ckey}"):
                    gone.append((f"{section}.{ckey}", f"renamed to {new}"))
                    line = line.replace(ckey, new.split(".", 1)[1], 1)
                elif why := REMOVED.get(f"{section}.{ckey}"):
                    gone.append((f"{section}.{ckey}", why))
                    _pop_comments(out)
                    continue
            else:  # prose comments naming a renamed key
                for old, new in RENAMED.items():
                    line = re.sub(rf"\b{old.split('.')[1]}\b", new.split(".")[1], line)
        elif (m := KEY.match(line)) and (new := RENAMED.get(f"{section}.{m[1]}")):
            gone.append((f"{section}.{m[1]}", f"renamed to {new}"))
            line = line.replace(m[1], new.split(".")[1], 1)
        elif (m := KEY.match(line)) and (why := REMOVED.get(f"{section}.{m[1]}")):
            gone.append((f"{section}.{m[1]}", why))
            _pop_comments(out)
            continue
        elif (
            comment_defaults
            and line.count("\n") <= 1  # one of several lines is left as it is
            and (m := KEY.match(line))
            and _is_default(defaults, section, m[1], line)
        ):
            gone.append((f"{section}.{m[1]}", "default value"))
            line = re.sub(r"^(\s*)", r"\1# ", line)
        out.append(line)
    return out, gone


def main():
    args = sys.argv[1:]
    check = "--check" in args
    comment_defaults = "--comment-defaults" in args
    paths = [a for a in args if a not in ("--check", "--comment-defaults")]
    if len(paths) != 1:
        sys.exit(__doc__)
    path = paths[0]
    # newline="": line endings are kept as they are
    with open(path, encoding="utf-8-sig", newline="") as f:
        lines = f.readlines()
    kept, gone = prune(lines, comment_defaults=comment_defaults)
    for key, why in gone:
        if "." not in key:  # a whole section
            print(f"{'no longer used' if check else 'removed'}: [{key}]")
        elif why.startswith("renamed"):
            print(f"{key}: {why}" if check else f"{key}: {why} (value kept)")
        elif why == "default value":
            print(f"{'matches default' if check else 'commented default'}: {key}")
        else:
            print(f"{'no longer used' if check else 'removed'}: {key} ({why})")
    if check:
        sys.exit(1 if gone else 0)
    if gone:
        # in place: owner, mode kept
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.writelines(kept)


if __name__ == "__main__":
    main()

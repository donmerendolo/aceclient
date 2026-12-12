"""Take the settings aceclient no longer uses out of a config file, each with the
comments right above it (as config.example.toml lays them out), drop the header
of a section that is gone as a whole, and give the
renamed ones their new name (value kept; the old name in comments too).

    sudo /opt/aceclient/.venv/bin/python /opt/aceclient/contrib/prune_config.py \\
        /etc/aceclient/config.toml           # removes them (the file keeps its owner
                                              # and mode)
    ... prune_config.py --check FILE          # only lists them; exit 1 if any

The rest of the file is left as it is, byte for byte.
"""

import re
import sys

from aceclient.config import REMOVED, RENAMED, Settings

SECTION = re.compile(r"^\s*\[([A-Za-z0-9_.]+)\]\s*(#.*)?$")
KEY = re.compile(r"^\s*([A-Za-z0-9_]+)\s*=")


def prune(lines):
    """(lines kept, [(section.key, why)] taken out or renamed)."""
    out, gone, section = [], [], None
    for line in lines:
        if m := SECTION.match(line):
            section = m[1]
            if not hasattr(Settings(), section) and any(
                k.startswith(f"{section}.") for k in REMOVED
            ):  # a section that is gone: its header, comments and blank line too
                gone.append((section, "section no longer used"))
                while out and out[-1].lstrip().startswith("#"):
                    out.pop()
                if out and not out[-1].strip():
                    out.pop()
                continue
        elif line.lstrip().startswith("#"):  # comments naming a renamed key
            for old, new in RENAMED.items():
                line = re.sub(rf"\b{old.split('.')[1]}\b", new.split(".")[1], line)
        elif (m := KEY.match(line)) and (new := RENAMED.get(f"{section}.{m[1]}")):
            gone.append((f"{section}.{m[1]}", f"renamed to {new}"))
            line = line.replace(m[1], new.split(".")[1], 1)
        elif (m := KEY.match(line)) and (why := REMOVED.get(f"{section}.{m[1]}")):
            gone.append((f"{section}.{m[1]}", why))
            while out and out[-1].lstrip().startswith("#"):  # its comments
                out.pop()
            continue
        out.append(line)
    return out, gone


def main():
    args = sys.argv[1:]
    check = "--check" in args
    paths = [a for a in args if a != "--check"]
    if len(paths) != 1:
        sys.exit(__doc__)
    path = paths[0]
    with open(path, encoding="utf-8") as f:
        lines = f.readlines()
    kept, gone = prune(lines)
    for key, why in gone:
        if "." not in key:  # a whole section
            print(f"{'no longer used' if check else 'removed'}: [{key}]")
        elif why.startswith("renamed"):
            print(f"{key}: {why}" if check else f"{key}: {why} (value kept)")
        else:
            print(f"{'no longer used' if check else 'removed'}: {key} ({why})")
    if check:
        sys.exit(1 if gone else 0)
    if gone:
        with open(path, "w", encoding="utf-8") as f:  # in place: owner, mode kept
            f.writelines(kept)


if __name__ == "__main__":
    main()

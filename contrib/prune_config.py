"""Take the settings aceclient no longer uses out of a config file, each with the
comments right above it (as config.example.toml lays them out).

    sudo /opt/aceclient/.venv/bin/python /opt/aceclient/contrib/prune_config.py \\
        /etc/aceclient/config.toml           # removes them (the file keeps its owner
                                              # and mode)
    ... prune_config.py --check FILE          # only lists them; exit 1 if any

The rest of the file is left as it is, byte for byte.
"""

import re
import sys

from aceclient.config import REMOVED

SECTION = re.compile(r"^\s*\[([A-Za-z0-9_.]+)\]\s*(#.*)?$")
KEY = re.compile(r"^\s*([A-Za-z0-9_]+)\s*=")


def prune(lines):
    """(lines kept, [(section.key, why)] taken out)."""
    out, gone, section = [], [], None
    for line in lines:
        if m := SECTION.match(line):
            section = m[1]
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
        print(f"{'no longer used' if check else 'removed'}: {key} ({why})")
    if check:
        sys.exit(1 if gone else 0)
    if gone:
        with open(path, "w", encoding="utf-8") as f:  # in place: owner, mode kept
            f.writelines(kept)


if __name__ == "__main__":
    main()

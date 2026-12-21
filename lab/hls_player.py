"""A minimal HLS player: follow a playlist and fetch every new segment.

    python hls_player.py PLAYLIST_URL SECS

Prints a line per segment fetched."""

import sys
import time
import urllib.parse
import urllib.request


def get(url):
    with urllib.request.urlopen(url, timeout=20) as r:
        return r.geturl(), r.read()


def main():
    url, end, seen = sys.argv[1], time.monotonic() + float(sys.argv[2]), set()
    while time.monotonic() < end:
        try:
            base, body = get(url)
            for line in body.decode().splitlines():
                segment = urllib.parse.urljoin(base, line)
                if line and line[0] != "#" and segment not in seen:
                    seen.add(segment)
                    print(
                        "segment",
                        segment.rsplit("/", 1)[1],
                        len(get(segment)[1]),
                        flush=True,
                    )
        except OSError as e:
            print("error", repr(e), flush=True)
        time.sleep(1)


if __name__ == "__main__":
    main()

def bencode(x):
    if isinstance(x, (bool, int)):
        return b"i%de" % x
    if isinstance(x, str):
        x = x.encode()
    if isinstance(x, bytes):
        return b"%d:%s" % (len(x), x)
    if isinstance(x, (list, tuple)):
        return b"l" + b"".join(map(bencode, x)) + b"e"
    if isinstance(x, dict):
        items = sorted(
            (k.encode() if isinstance(k, str) else k, v) for k, v in x.items()
        )
        return b"d" + b"".join(bencode(k) + bencode(v) for k, v in items) + b"e"
    raise TypeError(type(x))


MAX_DEPTH = 64  # container nesting depth at most
MAX_ITEMS = 100_000  # decoded values at most (a 2 MB list of i0e holds ~600k)


def bdecode_prefix(data):
    """Decode one bencoded value from the start of `data`, returning (value, end)."""
    items = 0

    def dec(i, depth=0):
        nonlocal items
        items += 1
        if items > MAX_ITEMS:
            raise ValueError(f"malformed bencode: over {MAX_ITEMS} items")
        c = data[i : i + 1]
        if c == b"i":
            j = data.index(b"e", i)
            return int(data[i + 1 : j]), j + 1
        if c in (b"l", b"d"):
            if depth >= MAX_DEPTH:
                raise ValueError(f"malformed bencode: nested past {MAX_DEPTH}")
            i, out = i + 1, []
            while data[i : i + 1] != b"e":
                v, i = dec(i, depth + 1)
                out.append(v)
            if c == b"d":
                if len(out) % 2:
                    raise ValueError("malformed bencode: odd dictionary")
                return dict(zip(out[::2], out[1::2], strict=True)), i + 1
            return out, i + 1
        j = data.index(b":", i)
        n = int(data[i:j])
        if n < 0 or j + 1 + n > len(data):  # a negative length would loop forever
            raise ValueError(f"bad string length {n} at {i}")
        return data[j + 1 : j + 1 + n], j + 1 + n

    # any malformed input is a ValueError: lists nested past the limit, or a
    # list as a dict key, would otherwise raise something else
    try:
        return dec(0)
    except (RecursionError, TypeError) as e:
        raise ValueError(f"malformed bencode: {e!r}") from e


def bdecode(data):
    return bdecode_prefix(data)[0]

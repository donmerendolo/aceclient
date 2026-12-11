"""Strategies the fuzz tests (test_fuzz_*) share: data from outside, made up."""

from hypothesis import strategies as st

from aceclient.bencode import bencode


def bencoded():
    """Valid bencode of any shape."""
    leaf = st.one_of(st.integers(-(10**30), 10**30), st.binary(max_size=40))
    tree = st.recursive(
        leaf,
        lambda c: st.one_of(
            st.lists(c, max_size=5),
            st.dictionaries(st.binary(max_size=8), c, max_size=5),
        ),
        max_leaves=30,
    )
    return tree.map(bencode)


def mutated(base):
    """base's bytes with a few spans overwritten: almost right, the worst kind."""
    edits = st.lists(
        st.tuples(st.integers(0, 10**6), st.binary(max_size=4)), max_size=6
    )
    return st.tuples(base, edits).map(lambda t: _apply(*t))


def _apply(data, edits):
    b = bytearray(data)
    for pos, new in edits:
        p = pos % (len(b) + 1)
        b[p : p + len(new)] = new
    return bytes(b)


def hostile():
    """Bytes a peer, tracker or server could send: noise, or bencode gone wrong."""
    return st.one_of(st.binary(max_size=200), bencoded(), mutated(bencoded()))

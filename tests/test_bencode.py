import pytest

from aceclient.bencode import bdecode, bencode


def test_round_trip():
    d = {"a": [1, b"xy", {"b": -2}], "c": b""}
    assert bdecode(bencode(d)) == {b"a": [1, b"xy", {b"b": -2}], b"c": b""}


@pytest.mark.parametrize("bad", [b"l-3:e", b"-1:", b"5:abc", b"d1:a"])
def test_malformed_raises_instead_of_looping(bad):
    with pytest.raises((ValueError, IndexError)):
        bdecode(bad)

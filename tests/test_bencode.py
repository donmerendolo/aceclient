import contextlib

import pytest
from fuzz import hostile
from hypothesis import given

from aceclient.bencode import bdecode, bencode


def test_round_trip():
    d = {"a": [1, b"xy", {"b": -2}], "c": b""}
    assert bdecode(bencode(d)) == {b"a": [1, b"xy", {b"b": -2}], b"c": b""}


@pytest.mark.parametrize("bad", [b"l-3:e", b"-1:", b"5:abc", b"d1:a"])
def test_malformed_raises_instead_of_looping(bad):
    with pytest.raises((ValueError, IndexError)):
        bdecode(bad)


@pytest.mark.parametrize(
    "bad",
    [
        b"l" * 5000,  # past the depth limit
        b"l" * 70 + b"e" * 70,  # nested deeper than MAX_DEPTH
        b"dl1:ae1:be",  # a list as a dict key
        b"d1:ae",  # odd number of dict items
    ],
)
def test_malformed_is_a_value_error(bad):
    # callers tell bad data (ValueError) from failures elsewhere: a transport file
    # nested this deep once read as the resolving servers failing, pausing them all
    with pytest.raises(ValueError, match="malformed"):
        bdecode(bad)


def test_item_count_is_bounded(monkeypatch):
    from aceclient import bencode as mod

    monkeypatch.setattr(mod, "MAX_ITEMS", 20)
    with pytest.raises(ValueError, match="over 20 items"):
        bdecode(b"l" + b"i0e" * 25 + b"e")


@given(hostile())
def test_fuzz_bdecode(data):
    with contextlib.suppress(ValueError):
        bdecode(data)

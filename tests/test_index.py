from aceclient.index import describe


def test_describe_tolerates_malformed_index_entries():
    ih = bytes.fromhex("ab" * 20)
    bad = {
        ih.hex(): {
            "availability": None,
            "availability_updated_at": "bad",
            "bitrate": "not-a-number",
            "categories": "not-a-list",
            "country": [1, None],
        }
    }
    text = describe(bad, ih)
    assert text.startswith("listed in Ace's index: availability 0.00")
    assert "country 1,None" in text
    assert (
        describe({ih.hex(): "not-a-dict"}, ih) == "not in Ace's index of live channels"
    )


def test_fetch_skips_malformed_items_and_rejects_non_list(monkeypatch):
    from aceclient import index

    monkeypatch.setattr(index, "_data", None)
    monkeypatch.setattr(index, "_next_fetch", 0.0)
    monkeypatch.setattr(
        index,
        "http_get",
        lambda url, timeout: (
            b'[{"infohash": "aa"}, {"no_hash": 1}, "junk", {"infohash": 123}]'
        ),
    )
    data = index.live_index()
    assert data == {"aa": {"infohash": "aa"}}

    # non-list JSON keeps previous data and backs off
    monkeypatch.setattr(index, "_next_fetch", 0.0)
    monkeypatch.setattr(index, "http_get", lambda url, timeout: b'{"error": "down"}')
    assert index.live_index() == {"aa": {"infohash": "aa"}}


def test_a_channel_that_drops_out_of_the_index_keeps_its_name(monkeypatch):
    from aceclient import index

    monkeypatch.setattr(index, "_data", None)
    monkeypatch.setattr(index, "_names", {})
    monkeypatch.setattr(index, "MAX_NAMES", 2)
    answers = [
        b'[{"infohash": "aa", "name": " Sports One "}, {"infohash": "bb", "name": 7}]',
        b'[{"infohash": "cc", "name": "Sports Two"}]',
        b'[{"infohash": "dd", "name": "Sports Three"}]',
    ]
    monkeypatch.setattr(index, "http_get", lambda url, timeout: answers.pop(0))

    def fetch():
        monkeypatch.setattr(index, "_next_fetch", 0.0)
        return index.live_index()

    assert "aa" in fetch() and index.name_of("bb") is None
    assert "aa" not in fetch() and index.name_of("aa") == "Sports One"
    fetch()  # over the cap: the one not listed for longest goes
    assert index.name_of("aa") is None and index.name_of("cc") == "Sports Two"

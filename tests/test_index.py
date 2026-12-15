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

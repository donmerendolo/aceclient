import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location(
    "same_stream", Path(__file__).parent.parent / "contrib" / "same_stream.py"
)
same_stream = importlib.util.module_from_spec(spec)
spec.loader.exec_module(same_stream)

A, B, C, D = ("a" * 40, "b" * 40, "c" * 40, "d" * 40)
IH1, IH2 = "1" * 40, "2" * 40


def test_entries_are_grouped_by_the_infohash_they_come_to():
    one = f"""#EXTM3U
#EXTINF:-1,Uno
acestream://{A}
#EXTINF:-1,Uno HD
http://host/ace/getstream?id={B}
#EXTINF:-1,Not Ace
http://example.com/x.ts
#EXTINF:-1,Alone
acestream://{C}
"""
    two = f"""#EXTINF:-1,Uno again
acestream://{A}
#EXTINF:-1,Bare
http://host/ace/getstream?infohash={IH1}
#EXTINF:-1,Unresolved
acestream://{D}
#EXTINF:-1,Unresolved too
acestream://{D}
"""
    resolved = {A: IH1, B: IH1, C: IH2}
    same, unresolved = same_stream.groups([("one", one), ("two", two)], resolved.get)
    assert same == {
        IH1: [
            ("one", "Uno", A),
            ("one", "Uno HD", B),
            ("two", "Uno again", A),
            ("two", "Bare", None),
        ],
        D: [("two", "Unresolved", D), ("two", "Unresolved too", D)],
    }
    assert unresolved == 2

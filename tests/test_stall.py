from types import SimpleNamespace

import pytest

from aceclient import collect
from aceclient.config import cfg
from aceclient.connections import Connections
from aceclient.stall import ReconnectProbe, Stall, Stalls


def peer(have, choked=False, pending=()):
    return SimpleNamespace(
        have=set(have), choked=choked, pending=dict.fromkeys(pending)
    )


def stall(peers, newest, piece=10, now=5.0, still_until=None):
    s = Stall(since=0.0, piece=piece, edge=12, received=0)
    if still_until is not None:  # the edge stood still, then caught up at once
        s.update(peers, 12, piece, still_until)
    s.update(peers, newest, piece, now)
    return s


def test_edge_not_moving_is_the_emitter():
    assert (
        stall([peer(range(5, 13))], newest=12)
        .cause(0, 5, 900, 1.0)
        .startswith("emitter")
    )


def test_missing_piece_is_the_peers():
    s = stall([peer(range(11, 20)), peer(range(10, 20), choked=True)], newest=19)
    assert s.cause(0, 5, 900, 1.0).startswith("peers")


def test_offered_but_late_is_the_download():
    s = stall([peer(range(5, 20), pending=[10])], newest=19)
    why = s.cause(1_000_000, 5, 900, 1.0)
    assert why.startswith("download") and "200 KB/s" in why and "asked" in why


def test_no_peers():
    assert stall([], newest=0).cause(0, 5, 900, 1.0).startswith("no peers")


def test_source_stopped_mid_piece_is_the_emitter():
    # the source announced the piece it was filling, then stopped: offered, asked,
    # but the edge moved one piece in 9 s of a stream making one a second
    peers = [peer(range(5, 14), pending=[13])]
    s = Stall(since=0.0, piece=13, edge=12, received=0)
    s.update(peers, 13, 13, 0.5)  # announced as it started filling it
    s.update(peers, 13, 13, 9.0)  # and nothing since
    assert s.cause(0, 9, 62, 1.0).startswith("emitter")


def test_source_catching_up_after_a_pause_is_still_the_emitter():
    s = stall([peer(range(5, 20), pending=[13])], newest=19, now=9, still_until=8)
    assert s.cause(0, 9, 62, 1.0).startswith("emitter")


def test_stale_connections_are_told_apart_from_the_emitter():
    peers = [peer(range(5, 13))]
    s = Stall(since=0.0, piece=13, edge=12, received=0)
    s.update(peers, 12, 13, 15.0)  # stuck 15 s: we reconnect
    s.probe = ReconnectProbe(12, 15.0)
    s.update([peer(range(150, 200))], 199, 13, 16.5)  # fresh bitfield: far ahead
    assert s.cause(0, 17, 1000, 0.5).startswith("stale peer connections")


def test_emitter_resuming_after_a_reconnect_is_still_the_emitter():
    peers = [peer(range(5, 13))]
    s = Stall(since=0.0, piece=13, edge=12, received=0)
    s.update(peers, 12, 13, 15.0)
    s.probe = ReconnectProbe(12, 15.0)
    s.update(peers, 12, 13, 16.5)  # fresh connections: still stuck
    s.update([peer(range(5, 40))], 39, 13, 25.0)  # the emitter resumes later
    assert s.cause(0, 25, 1000, 0.5).startswith("emitter")


def test_newer_pieces_none_of_our_peers_has_are_the_peers():
    p = peer(range(5, 13))
    p.newest_known = 40  # its MYINFO: piece 40 exists, and it has up to 12
    s = Stall(since=0.0, piece=13, edge=12, received=0)
    s.update([p], 12, 13, 2.0)
    s.update([p], 12, 13, 9.0)
    why = s.cause(0, 9, 1000, 0.5)
    assert why.startswith("peers") and "up to 40" in why and "7.0s" in why


def test_newer_pieces_told_a_moment_before_they_are_announced_are_the_emitter():
    # recorded: it stopped for 15 s, and stats told of its burst before the HAVEs
    p = peer(range(5, 13))
    s = Stall(since=0.0, piece=13, edge=12, received=0)
    s.update([p], 12, 13, 14.7)
    p.newest_known = 27
    s.update([p], 12, 13, 14.8)
    p.have.update(range(13, 28))
    s.update([p], 27, 13, 15.0)
    assert s.cause(0, 15, 1000, 0.8).startswith("emitter")


def test_an_emitter_too_far_ahead_to_be_the_edge_did_announce_its_pieces():
    # recorded: it sent the same 27 s many times over, 150 pieces in seconds
    emitter, other = peer(range(5, 180)), peer(range(5, 13))
    emitter.is_emitter, other.newest_known = True, 179
    s = Stall(since=0.0, piece=13, edge=12, received=0)
    s.update([emitter, other], 12, 13, 1.0)  # the edge leaves its claim out
    s.update([emitter, other], 12, 13, 9.0)
    assert s.cause(0, 9, 1000, 0.8).startswith("emitter")


def test_bursty_emitters_raise_the_stall_threshold():
    s = Stalls(None, None, None, {}, None, 0.0)
    s.edge_gaps.extend([0.1, 2.8] * 15)  # pieces come in bursts every 2.8 s
    threshold = s.threshold(0.7)
    assert 4 < threshold <= 8
    s.edge_gaps.clear()
    s.edge_gaps.extend([0.7] * 29 + [40.0])  # one long freeze doesn't inflate it
    assert s.threshold(0.7) == pytest.approx(2.1)


def test_a_burst_of_many_pieces_doesn_t_hide_the_pause_between_bursts(monkeypatch):
    monkeypatch.setattr(cfg.stream, "start_behind", 8.0)
    # as recorded: a 6 s segment's pieces announced milliseconds apart
    s = Stalls(None, None, None, {}, None, 0.0)
    s.edge_gaps.extend(([0.01] * 15 + [6.0]) * 3 + [0.01] * 12 + [22.0])
    assert s.threshold(1.0) == pytest.approx(8.0)  # 1.5 x 6 s, up to the cushion


def test_until_the_rhythm_is_known_only_a_pause_past_the_cushion_counts(monkeypatch):
    monkeypatch.setattr(cfg.stream, "start_behind", 8.0)
    s = Stalls(None, None, None, {}, None, 0.0)
    s.edge_gaps.extend([0.01, 6.0] * 5)
    assert s.threshold(1.0) == 8.0  # stream.start_behind


def test_the_source_s_own_clock_tells_a_pause_from_late_news():
    def stall(made_gap):
        s = Stall(since=0.0, piece=13, edge=12, received=0)
        s.update([SimpleNamespace(have={12}, choked=False, pending={})], 12, 13, 9.0)
        return s.cause(0, 9, 900, 1.0, made_gap)

    assert stall(1.1).startswith("late news")  # made on time, a piece a second
    assert stall(8.5).startswith("emitter")  # the source itself paused
    assert stall(None).startswith("emitter")  # no timestamps: as before


class Conn:
    def __init__(self, name, got):
        self.addr, self.got_bytes, self.since, self.kicked = (name, 1), got, 0.0, 0
        self.have, self.choked, self.pending = {1}, False, {}
        self.is_emitter = self.incoming = False

    def kick(self):
        self.kicked += 1


def test_a_stuck_edge_reconnects_a_few_first_and_the_rest_only_if_they_help():
    peers = [Conn(f"p{i}", got) for i, got in enumerate([50, 900, 10, 700, 5, 990])]
    peers[-1].is_emitter = True  # the one we get most from, and never reconnected
    t = SimpleNamespace(content_id="ab" * 20)
    conns = Connections(SimpleNamespace(infohash=bytes(20)), [], None, None)
    s = Stalls(
        t,
        None,
        SimpleNamespace(next=13),
        {p.addr: p for p in peers},
        conns.reconnect,
        0.0,
    )
    s.emitted_any = True
    s.current = Stall(since=0.0, piece=13, edge=12, received=0)
    s.current.still = 20.0
    s.watch(peers, 12, 20.0, 1.0)
    assert [p.kicked for p in peers] == [0, 1, 0, 1, 0, 0]  # the two we get most from
    assert s.current.probe is not None and not s.current.probe.reconnected_all
    s.current.probe.stale_jump = 30  # they came back with the edge further on
    s.watch(peers, 42, 22.0, 1.0)
    assert [p.kicked for p in peers] == [1, 1, 1, 1, 1, 0]
    assert s.current.probe.reconnected_all is True


def test_with_nobody_to_reconnect_the_emitter_resuming_is_the_emitter():
    # seen in a recording: the emitter our only peer, stuck 21 s, then a burst
    emitter = Conn("e", 900)
    emitter.is_emitter = True
    t = SimpleNamespace(content_id="ab" * 20)
    s = Stalls(t, None, SimpleNamespace(next=13), {emitter.addr: emitter}, None, 0.0)
    s.emitted_any = True
    s.current = Stall(since=0.0, piece=13, edge=12, received=0)
    s.watch([emitter], 12, 16.0, 1.0)  # stuck past stall_resync: nobody to kick
    emitter.have = set(range(5, 29))
    s.watch([emitter], 28, 18.0, 1.0)  # its burst, right after
    assert emitter.kicked == 0
    assert s.current.cause(0, 18, 1000, 1.0).startswith("emitter")


def test_incoming_peers_are_never_hung_up_on_to_reconnect():
    def conn(name, got, incoming):
        return SimpleNamespace(
            addr=(name, 1),
            since=0.0,
            is_emitter=False,
            incoming=incoming,
            got_bytes=got,
        )

    a, b = conn("in", 900, True), conn("out", 10, False)
    s = Stalls(None, None, None, {a.addr: a, b.addr: b}, None, 0.0)
    assert s.reconnectable() == [b]


def test_the_stall_line_says_the_video_is_back(caplog, monkeypatch):
    kept = []
    monkeypatch.setattr(collect, "stall", lambda *a: kept.append(a[1:]))
    t = SimpleNamespace(content_id="ab" * 20, content_len=1000, infohash=bytes(20))
    pieces = SimpleNamespace(next=14, received=0)
    pace = SimpleNamespace(secs=lambda: 1.0, gap=lambda first, last: None)
    s = Stalls(t, pace, pieces, {}, None, 0.0)
    s.current = Stall(since=0.0, piece=13, edge=12, received=0)
    s.end(4.6)
    assert (
        "abababab: video back after stopping 4.6s at piece 13, going on from "
        "piece 14. Cause: no peers" in caplog.text
    )
    assert kept == [(4.6, 13, 14, "no peers: every peer with pieces was gone")]


def test_resync_after_scales_with_piece_duration_on_slow_channels(monkeypatch):
    from aceclient import stall as st
    from aceclient.config import cfg

    monkeypatch.setattr(cfg.stream, "dead_after", 60.0)
    assert st.resync_after(1.0) == st.RESYNC
    assert st.resync_after(9.5) == 28.5  # 3 * 9.5 s
    assert st.resync_after(20.0) == 30.0  # capped at dead_after / 2

    reconnected = []
    p = SimpleNamespace(
        addr=("192.0.2.1", 1),
        since=0.0,
        is_emitter=False,
        incoming=False,
        got_bytes=100,
        have={10},
        choked=False,
        pending={},
    )
    pieces = SimpleNamespace(next=11, received=0)
    s = Stalls(
        SimpleNamespace(content_id="ab" * 20),
        None,
        pieces,
        {p.addr: p},
        lambda ps, now: reconnected.append((ps, now)),
        0.0,
    )
    s.emitted(0.0, 10)
    s.current = Stall(since=0.0, piece=11, edge=10, received=0)
    # 16 s > RESYNC (15 s), but < 3 * 9.5 s = 28.5 s: must NOT reconnect yet
    s.watch([p], 10, 16.0, 9.5)
    assert not reconnected
    s.watch([p], 10, 29.0, 9.5)
    assert len(reconnected) == 1

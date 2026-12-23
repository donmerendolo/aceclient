from types import SimpleNamespace

import pytest

from aceclient import collect
from aceclient.config import cfg
from aceclient.pace import Pace
from aceclient.stall import Stall, Stalls


def peer(have, choked=False, pending=()):
    return SimpleNamespace(
        have=set(have), choked=choked, pending=dict.fromkeys(pending)
    )


def stall(peers, newest, piece=10, now=5.0, still_until=None):
    s = Stall(since=0.0, piece=piece, edge=12, received=0)
    if still_until is not None:  # the edge stood still, then caught up at once
        s.update(peers, 12, still_until)
        s.update(peers, newest, now)
        return s
    for k in range(1, 6):  # it moves little by little
        s.update(peers, 12 + (newest - 12) * k // 5, now * k / 5)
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
    s.update(peers, 13, 0.5)  # announced as it started filling it
    s.update(peers, 13, 9.0)  # and nothing since
    assert s.cause(0, 9, 62, 1.0).startswith("emitter")


def test_source_catching_up_after_a_pause_is_still_the_emitter():
    s = stall([peer(range(5, 20), pending=[13])], newest=19, now=9, still_until=8)
    assert s.cause(0, 9, 62, 1.0).startswith("emitter")


def test_newer_pieces_none_of_our_peers_has_are_the_peers():
    p = peer(range(5, 13))
    p.newest_known = 40  # its MYINFO: piece 40 exists, and it has up to 12
    s = Stall(since=0.0, piece=13, edge=12, received=0)
    s.update([p], 12, 2.0)
    s.update([p], 12, 9.0)
    why = s.cause(0, 9, 1000, 0.5)
    assert why.startswith("peers") and "up to 40" in why and "7.0s" in why


def test_newer_pieces_told_a_moment_before_they_are_announced_are_the_emitter():
    # recorded: it stopped for 15 s, and stats told of its burst before the HAVEs
    p = peer(range(5, 13))
    s = Stall(since=0.0, piece=13, edge=12, received=0)
    s.update([p], 12, 14.7)
    p.newest_known = 27
    s.update([p], 12, 14.8)
    p.have.update(range(13, 28))
    s.update([p], 27, 15.0)
    assert s.cause(0, 15, 1000, 0.8).startswith("emitter")


def test_an_emitter_too_far_ahead_to_be_the_edge_did_announce_its_pieces():
    # recorded: it sent the same 27 s many times over, 150 pieces in seconds
    emitter, other = peer(range(5, 180)), peer(range(5, 13))
    emitter.is_emitter, other.newest_known = True, 179
    s = Stall(since=0.0, piece=13, edge=12, received=0)
    s.update([emitter, other], 12, 1.0)  # the edge leaves its claim out
    s.update([emitter, other], 12, 9.0)
    assert s.cause(0, 9, 1000, 0.8).startswith("emitter")


def test_bursty_emitters_raise_the_stall_threshold():
    s = Stalls(None, None, None, 0.0)
    s.edge_gaps.extend([0.1, 2.8] * 15)  # pieces come in bursts every 2.8 s
    threshold = s.threshold(0.7)
    assert 4 < threshold <= 8
    s.edge_gaps.clear()
    s.edge_gaps.extend([0.7] * 29 + [40.0])  # one long freeze doesn't inflate it
    assert s.threshold(0.7) == pytest.approx(2.1)


def test_a_burst_of_many_pieces_doesn_t_hide_the_pause_between_bursts(monkeypatch):
    monkeypatch.setattr(cfg.stream, "start_behind", 8.0)
    # as recorded: a 6 s segment's pieces announced milliseconds apart
    s = Stalls(None, None, None, 0.0)
    s.edge_gaps.extend(([0.01] * 15 + [6.0]) * 3 + [0.01] * 12 + [22.0])
    assert s.threshold(1.0) == pytest.approx(8.0)  # 1.5 x 6 s, up to the cushion


def test_until_the_rhythm_is_known_only_a_pause_past_the_cushion_counts(monkeypatch):
    monkeypatch.setattr(cfg.stream, "start_behind", 8.0)
    s = Stalls(None, None, None, 0.0)
    s.edge_gaps.extend([0.01, 6.0] * 5)
    assert s.threshold(1.0) == 8.0  # stream.start_behind


def test_the_source_s_own_clock_tells_a_pause_from_late_news():
    def stall(made_gap):
        s = Stall(since=0.0, piece=13, edge=12, received=0)
        s.update([SimpleNamespace(have={12}, choked=False, pending={})], 12, 9.0)
        return s.cause(0, 9, 900, 1.0, made_gap)

    assert stall(1.1).startswith("late news")  # made on time, a piece a second
    assert stall(8.5).startswith("emitter")  # the source itself paused
    assert stall(None).startswith("emitter")  # no timestamps: as before


def test_the_stall_line_says_the_video_is_back(caplog, monkeypatch):
    kept = []
    monkeypatch.setattr(collect, "stall", lambda *a: kept.append(a[1:]))
    t = SimpleNamespace(content_id="ab" * 20, content_len=1000, infohash=bytes(20))
    pieces = SimpleNamespace(next=14, received=0)
    pace = SimpleNamespace(secs=lambda: 1.0, gap=lambda first, last: None)
    s = Stalls(t, pace, pieces, 0.0)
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


def test_totals_count_the_stalls_over_and_the_current_one(monkeypatch):
    monkeypatch.setattr(collect, "stall", lambda *a: None)
    t = SimpleNamespace(content_id="ab" * 20, content_len=1000, infohash=bytes(20))
    pieces = SimpleNamespace(next=14, received=0)
    pace = SimpleNamespace(secs=lambda: 1.0, gap=lambda first, last: None)
    s = Stalls(t, pace, pieces, 0.0)
    assert s.totals(5.0) == (0, 0.0)
    s.current = Stall(since=10.0, piece=13, edge=12, received=0)
    assert s.totals(14.0) == (1, 4.0)
    assert s.totals(9.0) == (1, 0.0)  # never less than none
    s.end(15.0)
    s.took = []  # the status line's, started again every time
    assert s.totals(100.0) == (1, 5.0)
    s.current = Stall(since=20.0, piece=14, edge=12, received=0)
    assert s.totals(22.0) == (2, 7.0)


def test_a_skipped_piece_is_not_the_one_a_stall_is_about():
    # nobody had piece 10; piece 11, skipped to, was there and asked for
    s = stall([peer(range(11, 20), pending=[11])], newest=19)
    assert not s.offered and not s.asked
    assert "had piece 10" in s.cause(0, 5, 900, 1.0)


class Playing:
    """Stalls of a channel at 1 s per piece, whose rhythm is known: a pause of
    more than 3 s is a stall."""

    def __init__(self, monkeypatch, gaps=(1.0,) * 30):
        monkeypatch.setattr(cfg.stream, "start_behind", 30.0)
        self.kept = []  # (seconds, piece, going on from, cause)
        monkeypatch.setattr(collect, "stall", lambda t, *a: self.kept.append(a))
        self.changes, self.made = [], {}
        t = SimpleNamespace(content_id="ab" * 20, content_len=1000, infohash=bytes(20))
        self.pieces = SimpleNamespace(next=12, received=0)
        pace = Pace(SimpleNamespace(content_len=1000, bitrate=1000))
        pace.made = self.made
        self.stalls = Stalls(t, pace, self.pieces, 0.0, self.changes.append)
        self.stalls.edge_gaps.extend(gaps)

    def emit(self, now, newest):
        """The piece due goes out, as in Swarm._emit_ready()."""
        self.stalls.emitted(now, newest)
        self.pieces.next += 1

    def watch(self, peers, newest, *times):
        for now in times:
            self.stalls.watch(peers, newest, now, 1.0)


def test_a_freeze_over_as_the_rhythm_gets_known_is_the_emitter(monkeypatch):
    # lab/run.sh freeze: with 19 moves of the edge seen, only a pause of over
    # 30 s counts; the one that ends the freeze is the 20th, and now 3 s do
    c = Playing(monkeypatch, gaps=[1.0] * 19)
    p = peer(range(5, 13))
    c.emit(100.0, 12)
    c.watch([p], 12, *range(100, 122))
    assert c.stalls.current is None
    c.stalls.edge_gaps.append(22.0)
    p.have.add(13)
    p.pending[13] = None
    c.watch([p], 13, 122.0)
    assert c.changes == [True]
    c.emit(122.3, 13)
    ((took, piece, _, why),) = c.kept
    assert (took, piece) == (pytest.approx(22.3), 13)
    assert why.startswith("emitter") and "22.0s" in why


def test_a_freeze_after_a_last_have_counts_whole(monkeypatch):
    c = Playing(monkeypatch)
    p = peer(range(5, 13))
    c.emit(100.0, 12)
    c.watch([p], 12, 100.0)
    p.have.add(13)  # announced as it starts to be filled, before the threshold
    c.watch([p], 13, 101.0, 102.0, 103.0, 104.0, 105.0)
    c.emit(107.0, 13)
    ((_, _, _, why),) = c.kept
    assert why.startswith("emitter") and "6.0s" in why


def test_pieces_lacking_before_the_threshold_count(monkeypatch):
    c = Playing(monkeypatch)
    p = peer(range(5, 13))
    p.newest_known = 40
    c.emit(100.0, 12)
    c.watch([p], 12, 100.0, 101.0, 102.0, 103.0, 104.0)  # a stall since 104
    c.emit(105.0, 13)
    ((_, _, _, why),) = c.kept
    assert why.startswith("peers: newer pieces existed") and "5.0s" in why


@pytest.mark.parametrize("skip_at", [102, 105])  # before the stall, and during it
def test_a_stall_is_about_the_piece_it_stopped_at(monkeypatch, caplog, skip_at):
    c = Playing(monkeypatch)
    have = {*range(5, 13), *range(14, 40)}  # not 13
    c.emit(100.0, 20)
    for now in range(100, 108):
        if now == skip_at:
            c.pieces.next = 14
        c.watch([peer(have, pending=[14])], now - 80, now)
    c.emit(108.0, 28)
    ((_, piece, going_on, why),) = c.kept
    assert (piece, going_on) == (13, 14)
    assert why.startswith("peers") and "had piece 13" in why
    assert "at piece 13, going on from piece 14" in caplog.text


def test_a_stall_over_between_two_ticks_counts(monkeypatch, caplog):
    c = Playing(monkeypatch)
    c.emit(100.0, 12)
    c.watch([peer(range(5, 13))], 12, 100.0, 101.0, 102.0, 103.0)
    c.emit(103.5, 13)
    assert c.stalls.totals(104.0) == (1, 3.5)
    assert "video back after stopping 3.5s at piece 13" in caplog.text
    assert c.changes == []  # it was never said to begin
    c.emit(104.0, 14)  # a normal pause isn't one
    assert c.stalls.totals(104.0) == (1, 3.5)


def test_a_piece_stamped_when_finished_shows_the_source_s_pause(monkeypatch):
    # piece 13 was announced, so the edge, when the source stopped filling it
    c = Playing(monkeypatch)
    p = peer(range(5, 14), pending=[13])
    c.made.update({11: 1010.0, 12: 1011.0})
    c.emit(100.0, 13)
    c.watch([p], 13, *range(100, 109))
    c.made.update({13: 1020.0, 14: 1020.5})
    c.watch([p], 14, 109.0)
    c.emit(109.0, 14)
    ((_, _, _, why),) = c.kept
    assert why.startswith("emitter")


def test_an_opening_burst_does_not_tell_the_rhythm(monkeypatch):
    monkeypatch.setattr(cfg.stream, "start_behind", 30.0)
    s = Stalls(None, None, None, 0.0)
    s.edge_gaps.extend([0.01] * 20 + [6.0] * 3)
    assert s.threshold(1.0) == 30.0
    s.edge_gaps.append(6.0)
    assert s.threshold(1.0) == pytest.approx(9.0)


def test_losing_every_peer_during_a_stall_is_no_peers(monkeypatch):
    c = Playing(monkeypatch)
    p = peer(range(5, 40), pending=[13])
    c.emit(100.0, 39)
    c.watch([p], 39, 100.0, 101.0)
    c.watch([], 39, 102.0, 103.0, 104.0, 105.0)
    assert c.stalls.cause(105.0).startswith("no peers")
    c.watch([p], 39, 106.0)  # back: how long there were none is kept
    assert c.stalls.current.peerless == 4.0
    assert c.stalls.cause(106.5).startswith("no peers")
    c.watch([p], 39, 110.0)  # but it isn't why once most of it was with peers
    assert not c.stalls.cause(112.0).startswith("no peers")

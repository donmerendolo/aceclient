import struct
import time
from types import SimpleNamespace

import fake
import pytest

from aceclient import collect, stall, swarm
from aceclient.bencode import bdecode, bencode
from aceclient.config import cfg
from aceclient.peer import CHOKE, EXTEND, PIECE, UNCHOKE, Peer
from aceclient.swarm import HANDSHAKE_STATS, Phase, Swarm

T = fake.transport()


def test_myinfo_and_handshake_come_from_the_same_stats():
    s = Swarm(T, [], None)
    s.pieces.next, s.start_piece, s.newest = 120, 100, 130
    stats = s.own_stats()
    assert set(stats) >= HANDSHAKE_STATS
    mi = {k.decode(): v for k, v in bdecode(s.myinfo()).items()}
    assert list(mi) == list("abcdefghijklmnopqrst")
    assert mi["g"] == 120  # our position, not where we started
    assert mi["r"] == 130  # the newest piece we know of
    assert mi["s"] == min(120 + s.pieces.window() - 1, 130)  # furthest we ask for
    assert mi["c"] == mi["d"] == mi["e"] == 0  # we don't upload
    hs = bdecode(s.handshake("192.0.2.1"))
    assert hs[b"mi"][b"position"] == 120 and hs[b"lsp"] == 130


def test_a_peer_far_behind_the_newest_piece_does_not_set_the_live_edge():
    swarm = SimpleNamespace(pace=SimpleNamespace(secs=lambda: 0.5, piece_secs=0.5))
    lagging = lambda p: Swarm.lagging(swarm, p)
    p = Peer(None, ("1.2.3.4", 1))
    # its handshake says the source is at 10000 before its pieces arrive
    p.on_message(bytes([EXTEND, 0]) + bencode({b"lsp": 10000, b"p": 1}))
    p.have.update(range(150, 214))  # a viewer watching hours behind
    assert lagging(p)
    p.have.update(range(9890, 9900))  # 50 s behind: under 60, but not under 45
    assert lagging(p)  # so it stays out (no flipping around one threshold)
    p.have.update(range(9900, 9950))  # 25 s behind: back in
    assert not lagging(p)
    q = Peer(None, ("1.2.3.5", 1))
    q.on_message(bytes([EXTEND, 0]) + bencode({b"lsp": 10000, b"p": 1}))
    q.have.update(range(9890, 9900))  # 50 s behind, never lagging before: in
    assert not lagging(q)


def chunk_msg(idx, chunk, ts):
    return bytes([PIECE]) + struct.pack(">QdH", idx, ts, chunk) + b"\x00" * 4


def swarm_with_peer(verify=True):
    t = SimpleNamespace(**vars(T))
    t.verify = lambda piece: verify
    s = Swarm(t, [], lambda data: None)
    p = Peer(s, ("192.0.2.1", 1))
    p.send = lambda *a: None
    s.connected[p.addr] = p
    return s, p


def test_only_pieces_asked_for_and_signed_set_the_pace():
    s, p = swarm_with_peer()
    p.on_message(chunk_msg(7, 0, 1e9))  # nobody asked it for piece 7
    assert s.pace.made == {}
    p.request(7)
    for c in range(3):
        p.on_message(chunk_msg(7, c, 1e9 + 1))
    assert s.pace.made == {7: 1e9 + 1}
    bad, q = swarm_with_peer(verify=False)
    q.request(8)
    for c in range(3):
        q.on_message(chunk_msg(8, c, 1e9))
    assert bad.pace.made == {}


def test_the_phase_moves_only_along_its_moves():
    s = Swarm(T, [], lambda data: None)
    assert s.phase is Phase.STARTING
    with pytest.raises(RuntimeError):
        s.enter(Phase.PLAYING)  # nothing chosen yet
    s.enter(Phase.BUFFERING)
    with pytest.raises(RuntimeError):
        s.enter(Phase.STALLED)  # nothing went out yet: nothing to stall
    s.enter(Phase.PLAYING)
    s.stalls.changed(True)  # what Stalls says when a stall begins
    assert s.phase is Phase.STALLED
    assert s.status(time.monotonic())["state"] == "stalled"
    s.stalls.changed(False)
    assert s.phase is Phase.PLAYING
    with pytest.raises(RuntimeError):
        s.enter(Phase.BUFFERING)  # never back


def test_a_channel_that_played_is_not_dead_for_not_starting(monkeypatch):
    s = Swarm(T, [], lambda data: None)
    later = s.opened_at + 10_000
    s.stalls.emitted_at = later - 1  # a piece just went out
    s.phase = Phase.PLAYING
    assert s.dead(later) is None
    s.phase = Phase.BUFFERING
    assert "no video within" in s.dead(later)


def playing_swarm(have):
    """A swarm one peer with these pieces feeds, at 1 s per piece, past its
    start: (swarm, peer, what went out)."""
    out = []
    s = Swarm(T, [], out.append)
    p = Peer(s, ("192.0.2.1", 1))
    p.send, p.writer, p.choked, p.have = (lambda *a: None), True, False, set(have)
    s.connected[p.addr] = p
    s.pace.piece_secs = 1.0  # measured: nothing waits for it
    s.schedule()
    assert s.phase is Phase.BUFFERING
    s.pieces.done[s.pieces.next] = b"v" * T.content_len
    s.schedule()
    assert s.phase is Phase.PLAYING and out
    return s, p, out


def test_playing_starts_start_behind_seconds_from_the_edge():
    s, _, out = playing_swarm(range(1000, 1100))
    assert s.start_piece == 1099 - int(cfg.stream.start_behind)
    assert s.pieces.next == s.start_piece + 1 and len(out) == 1


def test_a_piece_nobody_has_is_skipped_after_a_while():
    s, p, _ = playing_swarm(range(1000, 1100))
    gone = s.pieces.next
    p.have.discard(gone)
    s.schedule()
    assert s.pieces.next == gone  # not yet
    s.stall_since -= swarm.STALL_SKIP + 1
    s.schedule()
    assert s.pieces.next == gone + 1


def test_the_output_is_told_of_a_jump_before_what_follows_it():
    s, p, _ = playing_swarm(range(1000, 1100))
    seen = []
    out = lambda data: seen.append(("data", s.pieces.next))
    out.jumped = lambda: seen.append(("jumped", s.pieces.next))
    s.out = out
    gone = s.pieces.next
    p.have.discard(gone)
    s.schedule()
    s.stall_since -= swarm.STALL_SKIP + 1
    s.schedule()  # skips to gone + 1
    s.pieces.done[gone + 1] = s.pieces.done[gone + 2] = b"v" * T.content_len
    s.schedule()
    assert seen == [("jumped", gone + 1), ("data", gone + 1), ("data", gone + 2)]


def test_no_progress_for_long_resyncs_near_the_edge():
    s, p, _ = playing_swarm(range(1000, 1100))
    s.pieces.next = 1050  # far behind, after a long stall
    p.have.update(range(1000, 1100))  # and offered
    s.progress_at -= stall.RESYNC + 1  # offered, but nothing arrives
    s.edge_resumed_at = s.progress_at
    s.schedule()
    assert s.pieces.next == 1099 - int(cfg.stream.start_behind)


def ticking(monkeypatch):
    """A clock the test moves by hand: tick(secs) moves it."""
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    def tick(secs):
        clock[0] += secs

    return tick


def test_a_piece_is_asked_for_when_a_long_choke_ends_not_skipped(monkeypatch):
    tick = ticking(monkeypatch)
    s, p, _ = playing_swarm(range(1000, 1100))
    waiting = s.pieces.next
    p.on_message(bytes([CHOKE]))
    for k in range(int(stall.RESYNC) + 5):  # the live edge goes on meanwhile
        tick(1.0)
        p.have.add(1100 + k)
        s.schedule()
    assert s.pieces.next == waiting and not p.pending
    p.on_message(bytes([UNCHOKE]))
    s.schedule()
    assert s.pieces.next == waiting and waiting in p.pending
    tick(stall.RESYNC - 1)  # it gets all the time any piece gets
    s.schedule()
    assert s.pieces.next == waiting
    tick(2.0)  # and no more
    s.schedule()
    assert s.pieces.next == s.newest - int(cfg.stream.start_behind)


def test_losing_every_peer_plays_what_is_here_and_is_a_stall(monkeypatch, caplog):
    tick = ticking(monkeypatch)
    s, p, out = playing_swarm(range(1000, 1100))
    s.stalls.edge_gaps.extend([1.0] * 30)  # its rhythm is known: 3 s is a stall
    gone, data = s.pieces.next + 1, b"v" * T.content_len
    s.pieces.done.update({gone - 1: data, gone + 1: data, gone + 2: data})
    del s.connected[p.addr]
    s.schedule()
    assert len(out) == 2 and s.pieces.next == gone  # what is next still plays
    for _ in range(4):
        tick(1.0)
        s.schedule()
    assert s.phase is Phase.STALLED and s.stalls.totals(time.monotonic()) == (1, 4.0)
    assert s.status(time.monotonic())["stall"]["cause"].startswith("no peers")
    for _ in range(3):
        tick(1.0)
        s.schedule()
    assert len(out) == 4 and s.pieces.next == gone + 3  # the missing one, skipped
    assert s.phase is Phase.PLAYING
    assert f"at piece {gone}, going on from piece {gone + 1}. Cause: no peers" in (
        caplog.text
    )
    for _ in range(4):
        tick(1.0)
        s.schedule()
    assert s.phase is Phase.STALLED
    assert s.stalls.totals(time.monotonic()) == (2, 11.0)


def test_a_channel_dead_for_lack_of_peers_says_so(monkeypatch):
    s, p, _ = playing_swarm(range(1000, 1100))
    s.peers.known.clear()
    monkeypatch.setattr(s.peers, "spawn", lambda coro: coro.close())
    monkeypatch.setattr(s.peers, "dial", lambda now: None)
    del s.connected[p.addr]
    clock = [time.monotonic()]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    async def sleep(secs):
        clock[0] += secs

    monkeypatch.setattr(swarm.asyncio, "sleep", sleep)
    with pytest.raises(swarm.ChannelDead, match=r"no video for 60s.*Cause: no peers"):
        swarm.asyncio.run(s.loop())


def test_a_stall_over_between_two_ticks_leaves_the_channel_playing(monkeypatch):
    tick = ticking(monkeypatch)
    s, _, _ = playing_swarm(range(1000, 1100))
    s.stalls.edge_gaps.extend([1.0] * 30)
    tick(2.9)
    s.schedule()
    assert s.phase is Phase.PLAYING
    tick(0.5)
    s.pieces.done[s.pieces.next] = b"v" * T.content_len
    s.schedule()
    assert s.phase is Phase.PLAYING
    assert s.stalls.totals(time.monotonic()) == (1, pytest.approx(3.4))


def test_losing_every_peer_while_opening_keeps_the_start(monkeypatch):
    tick = ticking(monkeypatch)
    s, p, out = _calibrating_swarm(1.0, range(1000, 1100))
    s.schedule()
    start, probe = s.pieces.next, s.startup.probe
    _deliver(s, probe, _video_piece(probe * 1.0, 1.0))
    del s.connected[p.addr]
    for _ in range(int(swarm.STALL_SKIP) + 3):
        tick(1.0)
        s.schedule()
    # not opened at the live-edge probe, with no cushion
    assert not out and s.pieces.next == start and s.held is None


@pytest.mark.parametrize("lag", [0, 86400])
def test_the_start_plays_without_peers_unless_they_were_in_time_shift(lag):
    s, (p,) = swarm_with(range(1000, 1100), lag=lag)
    s.schedule()
    s.pieces.done[s.pieces.next] = b"v" * T.content_len
    del s.connected[p.addr]
    s.schedule()
    assert bool(s.written) is (lag == 0)
    assert s.held == ("only peers in time shift, gone since" if lag else None)


def swarm_with(*peers_have, lag=0):
    """A swarm (1 s per piece) and peers with these pieces, `lag` pieces behind
    the newest one by their own MYINFO (time shift if far)."""
    s = Swarm(T, [], [].append)
    s.pace.piece_secs = 1.0
    ps = []
    for k, have in enumerate(peers_have):
        p = Peer(s, (f"192.0.2.{k + 1}", 1))
        p.send, p.writer, p.choked, p.have = (lambda *a: None), True, False, set(have)
        p.info[b"r"] = max(have) + lag
        s.connected[p.addr] = p
        ps.append(p)
    return s, ps


def test_only_peers_in_time_shift_are_not_played(monkeypatch, caplog):
    s, _ = swarm_with(range(1000, 1100), range(1050, 1095), lag=86400)  # a day back
    s.schedule()
    assert s.phase is Phase.BUFFERING  # read, in case a live one shows up
    s.pace.made[s.pieces.next] = time.time() - 86400
    s.pieces.done[s.pieces.next] = b"v" * T.content_len
    s.schedule()
    assert s.phase is Phase.BUFFERING and not s.written  # nothing went out
    assert s.held == "only peers in time shift (2), video made 1 d ago"
    assert "not playing: only peers in time shift" in caplog.text
    later = s.opened_at + cfg.stream.start_deadline + 1
    assert "only peers in time shift" in s.dead(later)  # a 503: try another source
    st = s.status(time.monotonic())
    assert st["held"] == s.held
    assert 86399 < st["video_age"] < 86402  # what is held back: how old it is


def test_a_live_peer_showing_up_moves_the_start_to_the_live_edge():
    s, _ = swarm_with(range(1000, 1100), lag=86400)
    s.schedule()
    old_start = s.pieces.next
    live = Peer(s, ("192.0.2.9", 1))
    live.send, live.writer, live.choked = (lambda *a: None), True, False
    live.have = set(range(1095, 1300))  # at the live edge: says nothing of more
    s.connected[live.addr] = live
    s.schedule()
    assert s.pieces.next == 1299 - int(cfg.stream.start_behind) != old_start
    s.pieces.done[s.pieces.next] = b"v" * T.content_len
    s.schedule()
    assert s.phase is Phase.PLAYING and s.held is None


def test_starting_over_forgets_how_long_the_old_piece_was_waited_for(monkeypatch):
    tick = ticking(monkeypatch)
    s, (old,) = swarm_with(range(1000, 1100), lag=86400)
    old.choked = True
    s.schedule()
    assert s.stall_since is not None
    tick(swarm.STALL_SKIP + 1)
    live = Peer(s, ("192.0.2.9", 1))
    live.send, live.writer, live.choked = (lambda *a: None), True, False
    start = 1299 - int(cfg.stream.start_behind)
    live.have = set(range(1095, 1300)) - {start}  # not there yet
    s.connected[live.addr] = live
    s.schedule()
    assert s.pieces.next == start  # waited for, not skipped at once
    tick(swarm.STALL_SKIP + 1)
    s.schedule()
    assert s.pieces.next == start + 1


def test_video_made_long_ago_is_not_played(monkeypatch):
    monkeypatch.setattr(cfg.stream, "max_age", 600.0)
    s, _ = swarm_with(range(1000, 1100))  # no time shift by their account
    s.schedule()
    s.pace.made[s.pieces.next] = time.time() - 3 * 3600
    s.pieces.done[s.pieces.next] = b"v" * T.content_len
    s.schedule()
    assert not s.written and s.held == "video made 3 h ago"
    s.pace.made[s.pieces.next] = time.time() - 5  # live after all
    s.schedule()
    assert s.written and s.held is None
    assert 4 < s.status(time.monotonic())["video_age"] < 7


def test_opening_while_the_emitter_is_paused_plays_what_there_is_and_waits():
    # a real one stopped for 129 s and went on: opened 101 s into it, the 30 s
    # its peers kept carried the player until then
    s, (p,) = swarm_with(range(1000, 1100))
    s.schedule()
    s.pace.made[1099] = time.time() - 101
    for i in range(s.pieces.next, 1100):
        s.pieces.done[i] = b"v" * T.content_len
    s.schedule()
    assert s.held is None and s.pieces.next == 1100  # the whole cushion went out
    late = s.opened_at + cfg.stream.dead_after - 1  # long past start_deadline
    assert s.dead(late) is None
    assert "no video for 60s" in s.dead(s.stalls.emitted_at + 61)
    p.have.add(1100)  # it goes on
    s.pieces.done[1100] = b"v" * T.content_len
    s.schedule()
    assert s.pieces.next == 1101 and s.phase is Phase.PLAYING


def test_an_old_piece_is_held_even_when_a_much_newer_one_came_first(monkeypatch):
    # a source that makes a piece now and then: the stamps of the pieces in
    # the window lie hours apart, further than the pace keeps them
    monkeypatch.setattr(cfg.stream, "max_age", 600.0)
    s, _ = swarm_with(range(1000, 1100))
    s.schedule()
    now, data = time.time(), b"v" * T.content_len
    s.got_piece(1099, data, now - 24 * 60)
    s.got_piece(s.pieces.next, data, now - 8 * 3600)
    s.pieces.done[s.pieces.next] = data
    s.schedule()
    assert not s.written and s.held == "video made 24 min ago"  # the newest


def test_a_peer_lying_an_old_stamp_does_not_hold_live_video(monkeypatch):
    monkeypatch.setattr(cfg.stream, "max_age", 600.0)
    s, _ = swarm_with(range(1000, 1100))
    s.schedule()
    now, data = time.time(), b"v" * T.content_len
    s.got_piece(1099, data, now - 5)
    s.got_piece(s.pieces.next, data, now - 8 * 3600)  # its stamp isn't signed
    s.pieces.done[s.pieces.next] = data
    s.schedule()
    assert s.written and s.held is None


def test_max_age_zero_allows_time_shifted_and_old_video(monkeypatch):
    monkeypatch.setattr(cfg.stream, "max_age", 0.0)
    s, _ = swarm_with(range(1000, 1100), lag=86400)
    s.schedule()
    s.pace.made[s.pieces.next] = time.time() - 3 * 3600
    s.pieces.done[s.pieces.next] = b"v" * T.content_len
    s.schedule()
    assert s.phase is Phase.PLAYING and s.written and s.held is None


def test_once_playing_a_numbering_with_only_time_shift_is_never_switched_to():
    s, p, _ = playing_swarm(range(1000, 1100))
    p.have = set(range(10, 110))  # a numbering of old video only
    p.info[b"r"] = 109 + 86400
    s.progress_at -= stall.RESYNC + 1  # ours stalled
    playing = s.pieces.next
    s.schedule()
    assert s.pieces.next == playing  # stays, stalled: better than old video


def test_each_peer_says_how_old_what_it_sends_is():
    s, p, _ = playing_swarm(range(1000, 1100))
    p.since = time.monotonic()  # handshake done: listed
    p.on_message(chunk_msg(5, 0, time.time() - 3600))  # unasked: shown, not used
    st = s.status(time.monotonic())
    (row,) = st["peers"]
    assert st["got"] == 0 and st["sent"] == 0  # unasked: not counted
    assert 3599 < row["age"] < 3602
    assert s.pace.made == {}


def test_ages_for_people():
    from aceclient.config import ago

    assert [ago(x) for x in (40, 720, 23 * 3600, 3 * 86400)] == [
        "40 s",
        "12 min",
        "23 h",
        "3 d",
    ]


def test_with_the_emitter_there_its_newest_piece_is_the_live_edge():
    s = Swarm(T, [], None)
    a, b = Peer(s, ("1.2.3.4", 1)), Peer(s, ("1.2.3.5", 1))
    a.have.update(range(100, 120))
    b.have.update(range(100, 900))  # a claim nobody can check
    assert s.edge([a, b]) == 899  # two peers: the middle claim is no check
    a.node_type = 2  # a is the emitter: nothing exists past its newest
    assert s.edge([a, b]) == 119


def test_the_pace_is_kept_for_collect_when_first_measured(monkeypatch):
    kept = []
    monkeypatch.setattr(collect, "pace", lambda t, secs, why: kept.append((secs, why)))
    _, p = swarm_with_peer()
    for idx, ts in ((7, 1e9), (9, 1e9 + 3)):  # 2 pieces, 3 s: 1.5 s each
        p.request(idx)
        for c in range(3):
            p.on_message(chunk_msg(idx, c, ts))
    assert kept == [(1.5, "first")]


def test_huge_have_does_not_hang_stall_skip():
    s, p, _ = playing_swarm(range(1000, 1010))
    p.have = {10**12}  # next (1000..) is unavailable and newest is huge
    s.stall_since = time.monotonic() - swarm.STALL_SKIP - 1
    t0 = time.monotonic()
    s.schedule()
    assert time.monotonic() - t0 < 0.5
    assert s.pieces.next == 10**12


def test_a_fake_emitter_cannot_pull_the_live_edge_past_honest_peers():
    s = Swarm(T, [], None)
    peers = [Peer(s, (f"1.2.3.{i}", 1)) for i in range(4)]
    for p in peers[:3]:
        p.have.update(range(100, 120))
    fake_em = peers[3]
    fake_em.node_type = 2
    fake_em.have.update(range(100, 99999))
    assert s.edge(peers) == 119
    # with a real emitter too, the fake one still can't pull past it
    peers[0].node_type = 2
    assert s.edge([peers[0], fake_em]) == 119


def test_status_orders_peers_by_total_received_then_connection_time():
    s = Swarm(T, [], None)
    a = Peer(s, ("1.2.3.1", 1))
    b = Peer(s, ("1.2.3.2", 1))
    c = Peer(s, ("1.2.3.3", 1))
    d = Peer(s, ("1.2.3.4", 1))
    a.since, a.got_bytes, a.node_type = 10.0, 0, 2  # emitter, sent nothing
    b.since, b.got_bytes = 20.0, 500
    c.since, c.got_bytes = 30.0, 1000
    d.since, d.got_bytes = 40.0, 0
    for p in (a, b, c, d):
        s.connected[p.addr] = p
    addrs = [row["addr"] for row in s.status(50.0)["peers"]]
    assert addrs == ["1.2.3.3:1", "1.2.3.2:1", "1.2.3.1:1", "1.2.3.4:1"]


def test_status_and_describe_peer_report_node_roles():
    s = Swarm(T, [], None)
    roles = [
        (1, 2, "emitter", "the emitter"),
        (2, 3, "support", "support"),
        (3, 4, "bootstrap", "bootstrap"),
        (4, 1, None, None),
    ]
    for i, nt, _, _ in roles:
        p = Peer(s, (f"1.2.3.{i}", 1))
        p.since, p.node_type = float(i), nt
        s.connected[p.addr] = p
    rows = {r["addr"]: r for r in s.status(50.0)["peers"]}
    for i, _, flag, desc in roles:
        addr = f"1.2.3.{i}:1"
        for k in ("emitter", "support", "bootstrap"):
            assert rows[addr][k] is (k == flag)
        text = s.describe_peer((f"1.2.3.{i}", 1), s.connected[(f"1.2.3.{i}", 1)], 50.0)
        if desc:
            assert f"({desc}, " in text
        else:
            assert (
                "emitter" not in text
                and "support" not in text
                and "bootstrap" not in text
            )


def test_status_reports_smoothed_channel_and_peer_rates():
    s = Swarm(T, [], None)
    p = Peer(s, ("1.2.3.4", 1))
    p.since = 1.0
    s.connected[p.addr] = p
    # raw rates are higher/lower than the smoothed values to prove status() uses Smooth
    s.rates.extend([(1.0, 0), (6.0, 5_000_000)])
    s.down_smooth.update(6.0, 400_000)
    s.upload.rates.extend([(1.0, 0), (6.0, 2_500_000)])
    s.upload.smooth.update(6.0, 200_000)
    p.down_samples.extend([(1.0, 0), (6.0, 3_000_000)])
    p.down_smooth.update(6.0, 300_000)
    p.up_samples.extend([(1.0, 0), (6.0, 1_500_000)])
    p.up_smooth.update(6.0, 100_000)
    st = s.status(6.0)
    assert (st["down"], st["up"]) == (400_000, 200_000)
    (row,) = st["peers"]
    assert (row["rate"], row["up"]) == (300_000, 100_000)


def _video_piece(t0, dur, step=0.04):
    """Build a synthetic MPEG-TS piece spanning `dur` seconds starting at `t0`."""
    from tsdata import VIDEO_PID, pes

    n = max(2, round(dur / step))
    return b"".join(pes(VIDEO_PID, 0xE0, t0 + k * step) for k in range(n))


def _deliver(s, idx, data, ts=None):
    """Deliver a verified piece into a Swarm during tests."""
    if ts is None:
        ts = time.time()
    s.pieces.done[idx] = data
    s.got_piece(idx, data + bytes(96), ts)


def _calibrating_swarm(declared_secs, have):
    t = fake.transport()
    t.content_len = 65536
    t.bitrate = max(1, int(t.content_len / declared_secs))
    out = []
    s = Swarm(t, [], out.append)
    p = Peer(s, ("192.0.2.1", 1))
    p.send, p.writer, p.choked, p.have = (lambda *a: None), True, False, set(have)
    s.connected[p.addr] = p
    return s, p, out


def test_startup_calibration_moves_forward_when_declared_bitrate_is_too_high(
    monkeypatch,
):
    # declared 1 s/piece, real 5 s/piece -> initial start 30 pieces back (150 s!)
    kept = []
    monkeypatch.setattr(collect, "pace", lambda t, secs, why: kept.append((secs, why)))
    s, p, out = _calibrating_swarm(1.0, range(900, 1100))
    # even if connecting took > PACE_WAIT, calibration still runs from buffering_at
    s.opened_at -= swarm.PACE_WAIT + 5
    s.schedule()
    assert s.phase is Phase.BUFFERING
    assert s.pieces.next == 1069 and s.startup.probe == 1098

    # probe arrives first (5.0 s/piece > 1.8x declared): retargets immediately to 6 back
    _deliver(s, 1098, _video_piece(1098 * 5.0, 5.0))
    s.schedule()
    assert s.pieces.next == 1093 and not out
    assert 1069 not in p.pending
    assert kept == []  # intermediate 1-piece retarget does not report "first" yet

    # retargeted start arrives -> 2-piece span confirms 30 s (in 24..36 s) -> emits!
    _deliver(s, 1093, _video_piece(1093 * 5.0, 5.0))
    s.schedule()
    assert s.phase is Phase.PLAYING and len(out) == 1
    assert s.start_piece == 1093
    assert s.pace.piece_secs == pytest.approx(5.0, rel=0.05)
    assert len(kept) == 1 and kept[0][1] == "first"
    assert 1098 in s.pieces.done  # probe kept for reuse


def test_startup_calibration_moves_back_when_declared_bitrate_is_too_low():
    # declared 2 s/piece, real 0.6 s/piece -> initial start 15 pieces back (~9.6 s)
    s, _, out = _calibrating_swarm(2.0, range(1000, 1100))
    s.schedule()
    assert s.pieces.next == 1084 and s.startup.probe == 1098

    # both arrive -> 2-piece span sees ~9.6 s (< 20 s) -> hops back to ~50 pieces back
    _deliver(s, 1084, _video_piece(1084 * 0.6, 0.6))
    _deliver(s, 1098, _video_piece(1098 * 0.6, 0.6))
    s.schedule()
    assert s.pieces.next == 1049 and not out

    _deliver(s, 1049, _video_piece(1049 * 0.6, 0.6))
    s.schedule()
    assert s.phase is Phase.PLAYING and s.start_piece == 1049 and len(out) == 1
    assert s.pace.piece_secs == pytest.approx(0.6, rel=0.05)


def test_startup_calibration_rejects_broken_span_across_repeat():
    # repeat/DTS reset between start and probe: span is negative -> falls back to avg_dur
    s, _, out = _calibrating_swarm(1.0, range(1000, 1100))
    s.schedule()
    assert s.pieces.next == 1069 and s.startup.probe == 1098

    _deliver(s, 1069, _video_piece(500.0, 1.2))
    _deliver(s, 1098, _video_piece(100.0, 1.2))  # DTS reset in between!
    s.schedule()
    assert s.phase is Phase.PLAYING and s.start_piece == 1069 and len(out) == 1
    assert s.pace.piece_secs == pytest.approx(1.2, rel=0.05)


def test_startup_calibration_skips_tiny_padded_probe_piece():
    from tsdata import PAT

    s, _, out = _calibrating_swarm(1.0, range(1000, 1100))
    s.schedule()
    assert s.startup.probe == 1098

    # padded pre-cut piece with only 2 video frames (0.08 s) -> steps probe back to 1097
    _deliver(s, 1098, PAT + _video_piece(1098.0, 0.08))
    s.schedule()
    assert s.startup.probe == 1097 and s.phase is Phase.BUFFERING

    _deliver(s, 1097, _video_piece(1097.0, 1.0))
    _deliver(s, 1069, _video_piece(1069.0, 1.0))
    s.schedule()
    assert s.phase is Phase.PLAYING and len(out) == 1


def test_startup_calibration_drops_probe_immediately_on_audio_only():
    s, _, out = _calibrating_swarm(1.0, range(1000, 1100))
    s.schedule()
    assert s.startup.probe == 1098
    # audio-only probe has no video packets (piece_duration is None) -> drops probe
    _deliver(s, 1098, b"audio-only" * 100)
    s.schedule()
    assert s.startup.probe is None and not out


def test_startup_calibration_buffer_matches_newest_minus_behind_for_slow_pieces():
    # 16 s/piece with target 30 s: 2 pieces behind (1097..1098 = 32 s) must land
    # directly inside 24..36 s without off-by-one overshoot
    s, _, out = _calibrating_swarm(16.0, range(1000, 1100))
    s.schedule()
    assert s.pieces.next == 1097 and s.startup.probe == 1098
    _deliver(s, 1097, _video_piece(1097 * 16.0, 16.0, step=0.08))
    _deliver(s, 1098, _video_piece(1098 * 16.0, 16.0, step=0.08))
    s.schedule()
    assert s.phase is Phase.PLAYING and s.start_piece == 1097 and s.startup is None
    assert len(out) == 2  # both 1097 and the reused adjacent probe 1098 went out


def test_startup_calibration_scales_band_proportionally_to_start_behind(monkeypatch):
    # target 15 s -> band is 12..18 s; a 26 s landing must hop forward
    monkeypatch.setattr(cfg.stream, "start_behind", 15.0)
    s, _, out = _calibrating_swarm(0.6, range(1000, 1100))
    s.schedule()
    assert s.pieces.next == 1074  # 25 pieces back

    # real is 1.0 s/piece -> 26 s buffer > 18 s -> hops to 1099 - 15 = 1084
    _deliver(s, 1074, _video_piece(1074.0, 1.0))
    _deliver(s, 1098, _video_piece(1098.0, 1.0))
    s.schedule()
    assert s.pieces.next == 1084 and not out

    _deliver(s, 1084, _video_piece(1084.0, 1.0))
    s.schedule()
    assert s.phase is Phase.PLAYING and s.start_piece == 1084 and len(out) == 1


def test_startup_calibration_tight_band_and_closest_piece_tolerance(monkeypatch):
    # 1. With target 30 s (band 24..36 s), 45 s behind (like 030127) now hops to 30 s
    s, _, out = _calibrating_swarm(0.75, range(1000, 1100))
    s.schedule()
    assert s.pieces.next == 1059  # 40 pieces back
    _deliver(s, 1059, _video_piece(1059 * 1.12, 1.12))
    _deliver(s, 1098, _video_piece(1098 * 1.12, 1.12))
    s.schedule()
    assert s.phase is Phase.BUFFERING and s.pieces.next == 1072 and not out

    # 2. On coarse pieces (7 s/piece) with target 10 s (band 8..12 s), 1 piece
    # (7 s) is already within rate/2 (3.5 s) of 10 s -> emits without hopping
    monkeypatch.setattr(cfg.stream, "start_behind", 10.0)
    s2, _, out2 = _calibrating_swarm(7.0, range(1000, 1100))
    s2.schedule()
    assert s2.pieces.next == 1098  # 1 piece back (newest=1099)
    _deliver(s2, 1098, _video_piece(1098 * 7.0, 7.0, step=0.08))
    s2.schedule()
    assert s2.phase is Phase.PLAYING and s2.start_piece == 1098 and len(out2) == 1


def test_startup_calibration_uses_remembered_pace_and_corrects_on_shift(
    monkeypatch, tmp_path
):
    from aceclient import pace

    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    t = fake.transport()
    t.content_len, t.bitrate = 65536, 65536  # declared 1.0 s
    monkeypatch.setattr(pace, "_known_paces", {t.infohash.hex(): 1.2})

    out = []
    s = Swarm(t, [], out.append)
    p = Peer(s, ("192.0.2.1", 1))
    p.send, p.writer, p.choked, p.have = (
        (lambda *a: None),
        True,
        False,
        set(range(1000, 1100)),
    )
    s.connected[p.addr] = p
    s.schedule()
    # initial placement used remembered 1.2 s/piece -> 25 pieces back (1074), not 30
    assert s.pieces.next == 1074

    # channel shifted to 2.5 s/piece (65 s behind > 45 s) -> hops to 12 pieces back (1087)
    _deliver(s, 1074, _video_piece(1074 * 2.5, 2.5))
    _deliver(s, 1098, _video_piece(1098 * 2.5, 2.5))
    s.schedule()
    assert s.pieces.next == 1087 and not out

    _deliver(s, 1087, _video_piece(1087 * 2.5, 2.5))
    s.schedule()
    assert s.phase is Phase.PLAYING and s.start_piece == 1087 and len(out) == 1


def test_startup_calibration_falls_back_on_timeout_or_no_video_dts():
    s, _, out = _calibrating_swarm(1.0, range(1000, 1100))
    s.schedule()
    # non-MPEG-TS pieces: drops probe and waits up to PACE_WAIT as before
    now_ts = time.time()
    _deliver(s, 1069, b"audio-only" * 100, ts=now_ts)
    _deliver(s, 1098, b"audio-only" * 100, ts=now_ts + 0.5)
    s.schedule()
    assert s.startup.probe is None and s.startup.ready is True and not out
    # past PACE_WAIT (measured from startup.started_at) it emits cleanly without hanging
    s.startup.started_at -= swarm.PACE_WAIT + 1
    s.schedule()
    assert s.phase is Phase.PLAYING and s.startup is None and len(out) == 1


def test_startup_calibration_waits_for_a_peer_that_can_send(monkeypatch):
    # declared 2 s/piece, real 0.6: the first start is only ~9.6 s back
    tick = ticking(monkeypatch)
    s, p, out = _calibrating_swarm(2.0, range(1000, 1100))
    p.on_message(bytes([CHOKE]))
    s.schedule()
    assert s.pieces.next == 1084 and s.startup.started_at is None
    for _ in range(4):  # choked for longer than PACE_WAIT
        tick(1.0)
        s.schedule()
    assert s.startup.started_at is None and not s.startup.ready

    p.on_message(bytes([UNCHOKE]))
    s.schedule()
    assert s.startup.started_at == time.monotonic()
    probe = s.startup.probe
    assert 1084 in p.pending
    tick(1.0)
    for i in (1084, probe):
        _deliver(s, i, _video_piece(i * 0.6, 0.6))
    s.schedule()
    assert s.pieces.next == 1049 and not out  # 30 s back
    _deliver(s, 1049, _video_piece(1049 * 0.6, 0.6))
    s.schedule()
    assert s.phase is Phase.PLAYING and s.start_piece == 1049


@pytest.mark.parametrize("arrived", ["start", "probe", "both"])
def test_pace_timeout_places_the_start_with_the_video_already_here(
    monkeypatch, arrived
):
    tick = ticking(monkeypatch)
    s, p, out = _calibrating_swarm(2.0, range(1000, 1100))
    s.schedule()
    a, b = s.pieces.next, s.startup.probe
    if arrived != "probe":
        p.forget(a)
        _deliver(s, a, _video_piece(a * 0.6, 0.6))
    if arrived == "start":
        s.schedule()  # still waiting for the probe
    tick(swarm.PACE_WAIT)
    if arrived != "start":
        p.forget(b)
        _deliver(s, b, _video_piece(b * 0.6, 0.6))
    s.schedule()
    assert not out and s.start_piece == 1049 and 1049 in p.pending
    _deliver(s, 1049, _video_piece(1049 * 0.6, 0.6))
    s.schedule()
    assert out and s.phase is Phase.PLAYING


def test_the_start_moves_back_when_the_first_video_comes_after_pace_wait(monkeypatch):
    tick = ticking(monkeypatch)
    s, _, out = _calibrating_swarm(2.0, range(1000, 1100))
    s.schedule()
    assert s.pieces.next == 1084
    tick(swarm.PACE_WAIT + 0.5)  # an unchoked but slow peer: nothing came
    s.schedule()
    assert s.startup.ready and s.pace.piece_secs is None
    _deliver(s, 1084, _video_piece(1084 * 0.6, 0.6))
    s.schedule()
    assert s.phase is Phase.BUFFERING and not out
    assert s.pieces.next == s.start_piece == 1049  # 30 s back, not 9
    _deliver(s, 1049, _video_piece(1049 * 0.6, 0.6))
    s.schedule()
    assert s.phase is Phase.PLAYING and s.start_piece == 1049


def test_with_no_calibration_a_choked_start_still_plays(monkeypatch):
    monkeypatch.setattr(cfg.stream, "start_behind", 0.0)  # nothing to calibrate
    tick = ticking(monkeypatch)
    s, p, out = _calibrating_swarm(1.0, range(1000, 1100))
    p.on_message(bytes([CHOKE]))
    s.schedule()
    assert s.startup.ready and s.startup.started_at is None
    p.on_message(bytes([UNCHOKE]))
    s.schedule()
    _deliver(s, s.pieces.next, b"audio-only" * 100)  # no video: no pace either
    s.schedule()
    assert not out
    tick(swarm.PACE_WAIT)
    s.schedule()
    assert out and s.phase is Phase.PLAYING


def test_startup_calibration_steps_past_start_piece_with_internal_jump():
    # Regression for 20261216-025714: if the candidate start piece itself
    # contains an internal backward DTS jump (cut of an emitter repeat), step
    # to a + 1 instead of opening right before the discontinuity.
    s, _, out = _calibrating_swarm(2.0, range(1000, 1100))
    s.schedule()
    assert s.pieces.next == 1084 and s.startup.probe == 1098

    # piece 1084 jumps backwards -23 s mid-piece (jmps=1); probe 1098 is clean
    cut_piece = _video_piece(592.0, 1.0) + _video_piece(570.0, 1.0)
    _deliver(s, 1084, cut_piece)
    _deliver(s, 1098, _video_piece(596.0, 2.0))
    s.schedule()
    assert s.phase is Phase.BUFFERING and s.pieces.next == 1085 and not out

    # clean piece 1085 arrives -> starts cleanly at 1085 without the cut
    _deliver(s, 1085, _video_piece(571.0, 2.0))
    s.schedule()
    assert s.phase is Phase.PLAYING and s.start_piece == 1085 and len(out) == 1


def test_slow_channel_scales_stall_skip_and_resync_with_piece_secs():
    s, p, _ = playing_swarm(range(1000, 1100))
    s.pace.piece_secs = 9.0  # slow channel: 9 s/piece -> skip >13.5s, resync >27s
    gone = s.pieces.next
    p.have.discard(gone)
    s.schedule()
    s.stall_since -= 8.0  # past STALL_SKIP (6 s), but under 1.5 * 9 s (13.5 s)
    s.schedule()
    assert s.pieces.next == gone
    s.stall_since -= 7.0  # now 15 s > 13.5 s: skips
    s.schedule()
    assert s.pieces.next == gone + 1

    # offered but nothing arrives: 18 s (> RESYNC=15 s) must not resync at 9 s/piece
    cur = s.pieces.next
    p.have.add(cur)
    s.progress_at -= 18.0
    s.edge_resumed_at = s.progress_at
    s.schedule()
    assert s.pieces.next == cur
    s.progress_at -= 12.0  # now 30 s > 27 s: resyncs
    s.edge_resumed_at = s.progress_at
    s.schedule()
    assert s.pieces.next == 1099 - round(cfg.stream.start_behind / 9.0)


def test_stateful_swarm_invariants(monkeypatch):
    from hypothesis import settings
    from hypothesis import strategies as st
    from hypothesis.stateful import (
        RuleBasedStateMachine,
        invariant,
        precondition,
        rule,
        run_state_machine_as_test,
    )
    from tsdata import PAT, PMT, VIDEO_PID, pes

    from aceclient.peer import HAVE, LOST

    def make_ts_piece(idx, dur):
        n = max(2, round(dur / 0.04))
        body = (
            PAT
            + PMT
            + b"".join(pes(VIDEO_PID, 0xE0, idx * dur + k * 0.04) for k in range(n))
        )
        return body.ljust(16384, b"\xff")[:16384]

    class Machine(RuleBasedStateMachine):
        def __init__(self):
            super().__init__()
            self.now, self.wall = 1000.0, 1_750_000_000.0
            self.t = SimpleNamespace(
                infohash=b"\xab" * 20,
                content_id="ab" * 20,
                name="fuzz",
                piece_len=16384 + 96,
                content_len=16384,
                chunk_len=4096,
                n_chunks=4,
                bitrate=16384,
                declared_pace=1.0,
                verify=lambda piece: piece[-4:] == b"GOOD",
            )
            self.restarted = False
            self.last_idx = None
            monkeypatch.setattr(time, "monotonic", lambda: self.now)
            monkeypatch.setattr(time, "time", lambda: self.wall)
            self.s = Swarm(self.t, [], self._on_out)
            self.peers = []
            for k in range(3):
                p = Peer(self.s, (f"192.0.2.{k + 1}", 8621))
                p.send = lambda *a: None
                p.writer = SimpleNamespace(
                    transport=SimpleNamespace(
                        is_closing=lambda: False, get_write_buffer_size=lambda: 0
                    ),
                    close=lambda: None,
                    is_closing=lambda: False,
                )
                p.since, p.choked = self.now, False
                self.s.connected[p.addr] = p
                self.peers.append(p)

        def _on_out(self, data):
            idx = self.s.pieces.next
            if not self.restarted and self.last_idx is not None:
                assert idx > self.last_idx
            self.last_idx = idx

        @rule(
            p_idx=st.integers(0, 2),
            start=st.integers(960, 1080),
            span=st.integers(1, 35),
        )
        def peer_have(self, p_idx, start, span):
            p = self.peers[p_idx]
            for i in range(start, start + span):
                p.on_message(bytes([HAVE]) + struct.pack(">Q", i))
            self.s.schedule()

        @rule(p_idx=st.integers(0, 2), piece=st.integers(960, 1115))
        def peer_lost(self, p_idx, piece):
            self.peers[p_idx].on_message(bytes([LOST]) + struct.pack(">Q", piece))
            self.s.schedule()

        @rule(p_idx=st.integers(0, 2), choke=st.booleans())
        def peer_choke(self, p_idx, choke):
            self.peers[p_idx].on_message(bytes([CHOKE if choke else UNCHOKE]))
            self.s.schedule()

        @rule(
            p_idx=st.integers(0, 2),
            good=st.booleans(),
            real_ts=st.booleans(),
            dur=st.sampled_from([0.08, 0.5, 1.0, 4.0]),
            dup=st.booleans(),
        )
        def deliver_piece(self, p_idx, good, real_ts, dur, dup):
            p = self.peers[p_idx]
            if not p.pending:
                return
            idx = next(iter(p.pending))
            payload = make_ts_piece(idx, dur) if real_ts else (b"x" * 16384)
            full = payload + (b"\x00" * 92) + (b"GOOD" if good else b"BAD!")
            for c in range(self.t.n_chunks):
                chunk = full[c * self.t.chunk_len : (c + 1) * self.t.chunk_len]
                msg = bytes([PIECE]) + struct.pack(">QdH", idx, self.wall, c) + chunk
                p.on_message(msg)
                if dup and c == 0:
                    p.on_message(msg)
            self.s.schedule()

        @rule(dt=st.floats(0.1, 12.0))
        def tick(self, dt):
            self.now += dt
            self.wall += dt
            self.s.schedule()

        @rule()
        @precondition(lambda self: self.s.phase is Phase.BUFFERING)
        def start_over(self):
            self.restarted = True
            self.last_idx = None
            self.s.start_over()
            self.s.schedule()

        @invariant()
        def verify_invariants(self):
            s = self.s
            if s.phase in (Phase.PLAYING, Phase.STALLED):
                assert s.startup is None
            elif s.phase is Phase.BUFFERING and s.pieces.next is not None:
                assert s.startup is not None
                if s.startup.ready:
                    assert s.startup.probe is None and not s.startup.dts_info
            if s.pieces.next is not None:
                for p in self.peers:
                    for idx in p.pending:
                        assert idx >= s.pieces.next
            assert len(s.pieces.done) <= 600

    run_state_machine_as_test(
        Machine,
        settings=settings(max_examples=50, stateful_step_count=30, deadline=None),
    )

from types import SimpleNamespace

import pytest

from aceclient.stall import Stall, Stalls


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


def test_silent_peers_are_retried_less_and_less():
    from aceclient.config import cfg
    from aceclient.connections import Connections

    s = Connections(SimpleNamespace(infohash=bytes(20)), [], None, None)
    wait = s.retry_wait
    first = wait("a")
    s.fails["a"] = 3
    assert wait("a") == 4 * first
    s.fails["a"] = 50
    assert wait("a") == cfg.peers.max_retry_wait


def test_stale_connections_are_told_apart_from_the_emitter():
    peers = [peer(range(5, 13))]
    s = Stall(since=0.0, piece=13, edge=12, received=0)
    s.update(peers, 12, 13, 15.0)  # stuck 15 s: we reconnect
    s.reconnected_edge, s.reconnected_at = 12, 15.0
    s.update([peer(range(150, 200))], 199, 13, 16.5)  # fresh bitfield: far ahead
    assert s.cause(0, 17, 1000, 0.5).startswith("stale peer connections")


def test_emitter_resuming_after_a_reconnect_is_still_the_emitter():
    peers = [peer(range(5, 13))]
    s = Stall(since=0.0, piece=13, edge=12, received=0)
    s.update(peers, 12, 13, 15.0)
    s.reconnected_edge, s.reconnected_at = 12, 15.0
    s.update(peers, 12, 13, 16.5)  # fresh connections: still stuck
    s.update([peer(range(5, 40))], 39, 13, 25.0)  # the emitter resumes later
    assert s.cause(0, 25, 1000, 0.5).startswith("emitter")


def test_peers_saying_there_are_newer_pieces_means_stale_connections():
    p = peer(range(5, 13))
    p.newest_known = 40  # its MYINFO: piece 40 exists, but it told us up to 12
    s = Stall(since=0.0, piece=13, edge=12, received=0)
    s.update([p], 12, 13, 9.0)
    why = s.cause(0, 9, 1000, 0.5)
    assert why.startswith("stale peer connections") and "piece 40" in why


def test_bursty_emitters_raise_the_stall_threshold():
    s = Stalls(None, None, None, {}, None, 0.0)
    s.edge_gaps.extend([0.1, 2.8] * 15)  # pieces come in bursts every 2.8 s
    threshold = s.threshold(0.7)
    assert 4 < threshold <= 8
    s.edge_gaps.clear()
    s.edge_gaps.extend([0.7] * 29 + [40.0])  # one long freeze doesn't inflate it
    assert s.threshold(0.7) == pytest.approx(2.1)


def test_myinfo_and_handshake_come_from_the_same_stats():
    from aceclient.bencode import bdecode
    from aceclient.swarm import HANDSHAKE_STATS, Swarm

    t = SimpleNamespace(infohash=bytes(20), content_len=60000, bitrate=60000)
    s = Swarm(t, [], lambda data: None)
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
    from aceclient.bencode import bencode
    from aceclient.peer import EXTEND, Peer
    from aceclient.swarm import Swarm

    swarm = SimpleNamespace(pace=SimpleNamespace(secs=lambda: 0.5))  # 0.5 s/piece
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

"""The state machines (Swarm.phase, Output.state) and the invariants the audit
found broken: the pace, the video PID, a closed output, the lists being read
while transports are fetched, and peers we can't call back."""

import asyncio
import logging
import struct
import threading
import time
from types import SimpleNamespace

import pytest

from aceclient import resolver as res
from aceclient.channel import Output, Watched
from aceclient.pace import Pace
from aceclient.peer import PIECE, Peer
from aceclient.stall import Stalls
from aceclient.swarm import Phase, Swarm
from aceclient.ts import Timeline

T = SimpleNamespace(
    infohash=bytes(20),
    content_id="ab" * 20,
    content_len=60000,
    bitrate=60000,
    piece_len=12,
    chunk_len=4,
    n_chunks=3,
    verify=lambda piece: True,
)


def honest(pace, first, n, t0, secs):
    for k in range(n):
        pace.note(first + k, t0 + secs * k)


# the pace


def test_a_bad_stamp_is_not_taken():
    p = Pace(T)
    honest(p, 1000, 30, 1e9, 0.5)
    assert not p.note(1030, float("nan")) and 1030 not in p.made
    assert not p.note(1031, float("inf")) and p.piece_secs == pytest.approx(0.5)
    # one from the future would push every real one out: not taken
    assert not p.note(1032, time.time() + 1e6) and len(p.made) == 30


def test_a_stamp_out_of_place_ages_out_by_time():
    """One odd piece (far ahead in number) skews the pace only while its stamp is
    recent; the stamps kept stay bounded either way."""
    p = Pace(T)
    honest(p, 1000, 30, 1e9, 0.5)
    p.note(5000, 1e9 + 15.2)
    honest(p, 1030, 3600, 1e9 + 15, 1.0)  # an hour more, at 1 s per piece
    assert p.piece_secs == pytest.approx(1.0)
    assert len(p.made) < 100


def test_a_new_numbering_measures_its_own_pace():
    p = Pace(T)
    honest(p, 100_000, 30, 1e9, 0.5)
    p.reset()  # Swarm.schedule, switching numbering
    honest(p, 10, 600, 1e9 + 20, 1.0)
    assert p.piece_secs == pytest.approx(1.0) and len(p.made) < 100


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
    p.pending[7] = time.monotonic()
    for c in range(3):
        p.on_message(chunk_msg(7, c, 1e9 + 1))
    assert s.pace.made == {7: 1e9 + 1}
    bad, q = swarm_with_peer(verify=False)
    q.pending[8] = time.monotonic()
    for c in range(3):
        q.on_message(chunk_msg(8, c, 1e9))
    assert bad.pace.made == {}


def test_losing_to_a_bad_piece_is_not_being_slow():
    s, p = swarm_with_peer(verify=False)
    other = Peer(s, ("192.0.2.2", 1))
    s.connected[other.addr] = other
    p.pending[8] = other.pending[8] = time.monotonic()
    for c in range(3):
        p.on_message(chunk_msg(8, c, 1e9))
    assert other.slow == 0 and 8 not in other.pending  # asked again later


# the video PID


def pes(pid, sid, seconds):
    pts = int(seconds * 90000)
    stamp = [
        0x21 | (pts >> 29 & 0x0E),
        pts >> 22 & 0xFF,
        pts >> 14 & 0xFE | 1,
        pts >> 7 & 0xFF,
        pts << 1 & 0xFE | 1,
    ]
    body = bytes([0, 0, 1, sid, 0, 0, 0x80, 0x80, 5, *stamp])
    return bytes([0x47, 0x40 | pid >> 8, pid & 0xFF, 0x10]) + body.ljust(184, b"\xff")


def test_video_moving_to_another_pid_is_followed():
    t = Timeline(pid_switch=3.0)
    for k in range(25):
        t.feed(pes(0x100, 0xE0, k * 0.04) + pes(0x101, 0xC0, k * 0.04))
    before, events = t.fresh, []
    for k in range(250):  # 10 s of the new mux, its own clock
        _, ev = t.feed(
            pes(0x200, 0xE0, 50 + k * 0.04) + pes(0x201, 0xC0, 50 + k * 0.04)
        )
        events += ev
    assert ("pid", 0x200) in events
    assert t.pid == 0x200 and t.apid == 0x201
    assert t.fresh - before > 150  # seen as new video: not a stream repeating


def test_a_second_video_pid_alongside_ours_is_not_followed():
    t = Timeline(pid_switch=3.0)
    for k in range(250):
        t.feed(pes(0x100, 0xE0, k * 0.04) + pes(0x300, 0xE0, k * 0.04))
    assert t.pid == 0x100


def test_a_repeat_being_left_out_ends_with_the_new_pid():
    t = Timeline(pid_switch=1.0)
    for k in range(100):
        t.feed(pes(0x100, 0xE0, k * 0.04))
    t.feed(pes(0x100, 0xE0, 1.0))  # back 3 s to frames sent: left out
    assert t.dropping is not None
    out = b""
    for k in range(50):
        data, _ = t.feed(pes(0x200, 0xE0, 80 + k * 0.04))
        out += data
    assert t.dropping is None and out  # it goes out again


# the output


def test_output_states():
    out = Output()
    assert out.state is Watched.ALONE
    q = asyncio.Queue()
    out.join(q)
    assert out.state is Watched.WATCHED and out.alone_for(time.monotonic()) == 0
    out.leave(q)
    assert out.state is Watched.ALONE
    out.join(q)
    out.close()
    assert out.state is Watched.CLOSED and not out.queues
    out.leave(q)  # nothing moves it out of CLOSED
    assert out.state is Watched.CLOSED


def test_a_viewer_after_the_end_is_turned_away_at_once():
    out = Output()
    out(b"\x47" + bytes(187))  # something in `recent`, as a real channel has
    out.close()

    async def send(data):
        raise AssertionError("nothing should be sent")

    with pytest.raises(ConnectionError):
        asyncio.run(asyncio.wait_for(out.consume(send), 1))


# the lists, read while transports are fetched


def test_lists_can_be_read_while_transports_are_fetched(monkeypatch):
    r = res.Resolver()
    monkeypatch.setattr(res, "have_transport", lambda cid: False)
    r.set_list("a", {f"{i:040x}": "x" for i in range(2000)})
    stop = threading.Event()

    def reading():  # what playlist() does from a thread
        n = 0
        while not stop.is_set():
            r.set_list("b", {f"{i:040x}": "y" for i in range(10**6, 10**6 + n)})
            n += 1

    th = threading.Thread(target=reading)
    th.start()
    try:
        for _ in range(100):
            assert len(r.missing_transports()) >= 2000
    finally:
        stop.set()
        th.join()


def test_fetching_transports_survives_a_bug(monkeypatch, caplog):
    from aceclient.config import cfg

    monkeypatch.setattr(cfg.playlists, "transport_every", 0.001)
    monkeypatch.setattr(cfg.playlists, "keep_transports", True)
    r = res.Resolver()
    calls = []

    async def run():
        done = asyncio.Event()

        async def step():
            calls.append(1)
            if len(calls) == 1:
                raise KeyError("a bug")
            if len(calls) == 3:
                done.set()

        r.fetch_next_transport = step
        task = asyncio.create_task(r.keep_transports())
        await done.wait()
        task.cancel()

    with caplog.at_level(logging.ERROR, logger="ace"):
        asyncio.run(asyncio.wait_for(run(), 2))
    assert "fetching transport files" in caplog.text


# peers we can't call back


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
    s = Stalls(T, None, None, {a.addr: a, b.addr: b}, None, 0.0)
    assert s.reconnectable() == [b]


# the swarm's phase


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

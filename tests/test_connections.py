import time
from types import SimpleNamespace

from aceclient import connections
from aceclient.connections import Connections
from aceclient.peer import Peer
from aceclient.swarm import Swarm
from aceclient.wire import REQUEST
from aceclient.writer import state

T = SimpleNamespace(infohash=bytes(20), content_len=60000, bitrate=60000)


def test_silent_peers_are_retried_less_and_less():
    s = Connections(SimpleNamespace(infohash=bytes(20)), [], None, None)
    wait = s.retry_wait
    first = wait("a")
    s.fails["a"] = 3
    assert wait("a") == 4 * first
    s.fails["a"] = 50
    assert wait("a") == connections.MAX_RETRY_WAIT


def test_good_peers_remembered_and_tried_first(monkeypatch, tmp_path):
    from aceclient import connections as sw

    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(sw, "_good_peers", None)
    s = Swarm(T, [], None).peers
    good = SimpleNamespace(incoming=False, got_bytes=500, addr=("192.0.2.7", 8621))
    poor = SimpleNamespace(incoming=False, got_bytes=0, addr=("192.0.2.8", 8621))
    them = SimpleNamespace(incoming=True, got_bytes=900, addr=("192.0.2.9", 40000))
    s.connected.update({1: good, 2: poor, 3: them})
    s.remember()
    state.join()  # written by the state thread
    monkeypatch.setattr(sw, "_good_peers", None)  # as after a restart
    assert ("192.0.2.7", 8621) in Swarm(T, [], None).peers.known
    assert ("192.0.2.9", 40000) not in Swarm(
        T, [], None
    ).peers.known  # incoming: ephemeral port


def test_pex_peers_are_filtered_and_tried_first():
    s = Connections(SimpleNamespace(infohash=bytes(20)), [], None, None)
    s.known.add(("8.8.4.4", 8621))  # from a tracker
    me = s.peer_id
    s.from_pex(
        ("1.1.1.1", 8621),
        [
            ("8.8.8.8", 8621, b"x" * 20),
            ("9.9.9.9", 8621, me),  # us, as the sender sees us
            ("192.168.1.10", 8621, b"y" * 20),  # its LAN, not ours
            ("0.0.0.0", 8621, b"z" * 20),
        ],
    )
    assert s.pexed == {("8.8.8.8", 8621)}
    dialled = []
    s.connect, s.spawn = (lambda addr: addr), dialled.append
    s.dial(1e9)
    assert dialled[0] == ("8.8.8.8", 8621)


def test_peers_behind_warp_are_tried_last_but_tried(monkeypatch):
    monkeypatch.setattr(connections, "MAX_CONNECTING", 100)
    warp, other = ("104.28.1.2", 8621), ("8.8.4.4", 8621)
    s = Connections(SimpleNamespace(infohash=bytes(20)), [warp, other], None, None)
    s.known.add(("2001:db8::1", 8621))  # IPv6, and not an IP at all: no error
    s.known.add(("not-an-ip", 8621))
    dialled = []
    s.connect, s.spawn = (lambda addr: addr), dialled.append
    s.dial(1e9)
    assert dialled[-1] == warp and other in dialled


def test_a_banned_peer_is_hung_up_on_and_kept_away(monkeypatch):
    from aceclient import connections

    s = Connections(SimpleNamespace(infohash=bytes(20)), [], None, None)
    s.known |= {("8.8.8.8", 8621), ("8.8.4.4", 8621)}
    closed = []
    s.ban(
        SimpleNamespace(
            addr=("8.8.8.8", 8621),
            writer=SimpleNamespace(close=lambda: closed.append(1)),
        )
    )
    assert closed == [1]
    dialled = []
    s.connect, s.spawn = (lambda addr: addr), dialled.append
    s.dial(connections.time.monotonic())
    assert dialled == [("8.8.4.4", 8621)]
    writer = SimpleNamespace(get_extra_info=lambda k: ("8.8.8.8", 50000))
    assert s.accept(None, writer, b"") is False  # nor taken when it calls us
    later = connections.time.monotonic() + connections.BAN + 1
    monkeypatch.setattr(connections.time, "monotonic", lambda: later)
    dialled.clear()
    s.dial(later)
    assert ("8.8.8.8", 8621) in dialled


def test_a_peer_that_keeps_closing_on_us_is_retried_less_and_less():
    import asyncio

    from aceclient.peer import Closed

    class Full:
        since = 0.0  # it did answer the handshake
        kicked = False

        async def run(self, incoming):
            raise Closed("it hung up")

    s = Connections(
        SimpleNamespace(infohash=bytes(20)), [], lambda a, i: Full(), lambda: None
    )
    addr = ("8.8.8.8", 8621)
    waits = []
    for _ in range(3):
        asyncio.run(s.connect(addr))
        waits.append(s.retry_wait(addr))
    assert waits == [connections.RETRY_AFTER * k for k in (1, 2, 4)]
    assert addr in s.answered and addr not in s.connected


def test_retry_wait_never_overflows_after_many_failures():
    s = Connections(SimpleNamespace(infohash=bytes(20)), [], None, None)
    s.fails[("8.8.8.8", 8621)] = 5000
    assert s.retry_wait(("8.8.8.8", 8621)) == connections.MAX_RETRY_WAIT


def test_with_no_place_left_only_a_mute_peer_loses_its_own(monkeypatch):
    monkeypatch.setattr(connections.cfg.peers, "max_peers", 5)
    s = Swarm(T, [], None).peers
    s.t.content_id = "ab" * 20
    spawned = []
    monkeypatch.setattr(s, "spawn", lambda coro: (coro.close(), spawned.append(1)))
    now, closed = time.monotonic(), []

    def peer(n, secs, **does):
        p = s.connected[n] = Peer(s, (f"192.0.2.{n}", 8621))
        p.since = now - secs
        transport = SimpleNamespace(is_closing=lambda: n in closed)
        p.writer = SimpleNamespace(transport=transport, close=lambda: closed.append(n))
        for k, v in does.items():
            setattr(p, k, v)
        return p

    def come(port):
        who = SimpleNamespace(get_extra_info=lambda _: ("198.51.100.1", port))
        return s.accept(None, who, b"")

    peer(1, 900, have={7})  # offers something
    peer(2, 900).seen[REQUEST] = 1  # asked us for something
    peer(3, 900, got_bytes=5)  # gave us something
    peer(4, 900, node_type=2)  # emitter: never dropped as mute
    peer(5, 5)  # only just arrived
    assert not come(1) and closed == []
    peer(5, 100)
    assert come(2) and closed == [5] and spawned == [1]
    assert not come(3)  # it is leaving: its place is taken


def test_accept_without_peername_is_refused():
    s = Connections(SimpleNamespace(infohash=bytes(20)), [], None, None)
    writer = SimpleNamespace(get_extra_info=lambda k: None)
    assert s.accept(None, writer, b"") is False


def test_corrupted_non_dict_peers_json_is_ignored(monkeypatch, tmp_path):
    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(connections, "_good_peers", None)
    (tmp_path / "peers.json").write_text("[]", encoding="utf-8")
    assert connections.good_peers() == {}
    s = Connections(SimpleNamespace(infohash=bytes(20)), [], None, None)
    assert s.known == set()


def test_known_peers_from_trackers_are_capped(monkeypatch):
    monkeypatch.setattr(connections, "MAX_KNOWN", 5)
    s = Connections(SimpleNamespace(infohash=bytes(20)), [], None, None)
    monkeypatch.setattr(
        connections,
        "announce",
        lambda *a: [(f"8.8.8.{i}", 8621) for i in range(1, 20)],
    )
    import asyncio

    asyncio.run(s.announce("http://t.example/announce"))
    assert len(s.known) == 5


def test_dial_prioritizes_rejoin_then_remembered_then_pex_then_tracker(monkeypatch):
    monkeypatch.setattr(connections, "MAX_CONNECTING", 100)
    s = Connections(SimpleNamespace(infohash=bytes(20)), [], None, None)
    rejoin = ("8.8.1.1", 8621)
    remembered = ("8.8.2.2", 8621)
    pexed = ("8.8.3.3", 8621)
    tracker = ("8.8.4.4", 8621)
    warp = ("104.28.1.1", 8621)
    s.known = {tracker, warp, pexed, remembered, rejoin}
    s.rejoin[rejoin] = 1e12
    s.remembered.add(remembered)
    s.pexed.add(pexed)
    dialled = []
    s.connect, s.spawn = (lambda addr: addr), dialled.append
    s.dial(1e9)
    assert dialled == [rejoin, remembered, pexed, tracker, warp]


def test_is_us_does_not_ignore_remote_peer_sharing_fixed_port():
    s = Connections(SimpleNamespace(infohash=bytes(20)), [], None, None)
    assert not s.is_us(("198.51.100.7", s.fixed_port))
    s.ignored.add(("198.51.100.7", s.fixed_port))
    assert s.is_us(("198.51.100.7", s.fixed_port))


def test_incoming_peers_do_not_grow_failed_or_answered_unboundedly(monkeypatch):
    import asyncio

    monkeypatch.setattr(connections, "MAX_KNOWN", 2)

    class FailingIncoming:
        since = 1.0
        kicked = False
        got_bytes = 0
        uploaded = 0
        choked = True
        have = ()

        def __init__(self):
            self.seen = {}

        async def run(self, incoming):
            raise ConnectionError("left")

    s = Connections(
        SimpleNamespace(infohash=bytes(20)),
        [],
        lambda a, inc: FailingIncoming(),
        lambda: None,
    )
    for port in range(40000, 40005):
        asyncio.run(s.connect(("198.51.100.1", port), incoming=(None, None, b"")))
    assert s.failed == {}
    assert len(s.answered) == 2

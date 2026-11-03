from types import SimpleNamespace

from aceclient.config import cfg
from aceclient.connections import Connections
from aceclient.swarm import Swarm

T = SimpleNamespace(infohash=bytes(20), content_len=60000, bitrate=60000)


def test_silent_peers_are_retried_less_and_less():
    s = Connections(SimpleNamespace(infohash=bytes(20)), [], None, None)
    wait = s.retry_wait
    first = wait("a")
    s.fails["a"] = 3
    assert wait("a") == 4 * first
    s.fails["a"] = 50
    assert wait("a") == cfg.peers.max_retry_wait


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
    monkeypatch.setattr(sw, "_good_peers", None)  # as after a restart
    assert ("192.0.2.7", 8621) in Swarm(T, [], None).peers.known
    assert ("192.0.2.9", 40000) not in Swarm(
        T, [], None
    ).peers.known  # incoming: ephemeral port

from ipaddress import ip_address

from aceclient.trackers import usable

PUBLIC = ip_address("1.1.1.1")  # a tracker on the internet


def test_junk_and_local_addresses_from_a_public_tracker_are_dropped():
    peers = [
        ("8.8.8.8", 8621),  # the one real peer
        ("0.0.0.0", 0),
        ("0.0.0.0", 65535),  # Linux dials this machine
        ("0.1.2.3", 8621),
        ("127.0.0.1", 8621),
        ("192.168.1.10", 8621),
        ("10.0.0.1", 8621),
        ("100.64.0.1", 8621),
        ("169.254.0.1", 8621),
        ("255.255.255.255", 8621),
        ("239.1.1.1", 8621),
        ("8.8.4.4", 22),  # someone's SSH
        ("8.8.4.4", 0),
        ("::ffff:127.0.0.1", 8621),
        ("::1", 8621),
        ("localhost", 8621),
        ("8.8.4.4", "8621"),
    ]
    assert usable(peers, PUBLIC) == [("8.8.8.8", 8621)]


def test_a_tracker_on_this_machine_or_the_lan_may_list_peers_there():
    peers = [("127.0.0.1", 8621), ("192.168.1.10", 8621), ("8.8.8.8", 8621)]
    assert usable(peers, ip_address("127.0.0.1")) == peers
    assert usable(peers, ip_address("192.168.1.2")) == peers[1:]
    assert usable([("0.0.0.0", 8621)], ip_address("127.0.0.1")) == []

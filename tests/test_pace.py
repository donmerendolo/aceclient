import time
from types import SimpleNamespace

import pytest

from aceclient.pace import Pace

T = SimpleNamespace(content_len=1, bitrate=1)


def test_the_pace_is_measured_all_along_and_bursts_wash_out():
    calls = []
    s = Pace(T)
    feed = lambda i, ts: s.note(i, ts) and calls.append(s.piece_secs)
    for i in range(20, 40):  # we join as the source catches up: a burst
        feed(i, 39 + (i - 20) / 50)
    for i in range(40, 45):
        feed(i, i)
    assert s.piece_secs < 0.5 and len(calls) == 1  # first measure: off
    for i in range(45, 110):  # a minute later the burst is out of the window
        feed(i, i)
    assert abs(s.piece_secs - 1.0) < 0.01 and len(calls) == 1


def honest(pace, first, n, t0, secs):
    for k in range(n):
        pace.note(first + k, t0 + secs * k)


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


def test_starting_over_measures_the_pace_again():
    p = Pace(T)
    honest(p, 100_000, 30, 1e9, 0.5)
    p.reset()  # Swarm.start_over
    honest(p, 10, 600, 1e9 + 20, 1.0)
    assert p.piece_secs == pytest.approx(1.0) and len(p.made) < 100


def test_gap_over_huge_range_is_fast():
    p = Pace(T)
    honest(p, 1000, 10, 1e9, 1.0)
    t0 = time.monotonic()
    assert p.gap(1000, 10**12) == pytest.approx(1.0)
    assert time.monotonic() - t0 < 0.5


def test_secs_has_a_safe_floor():
    from aceclient.pace import MIN_PIECE_SECS

    p = Pace(SimpleNamespace(content_len=100, bitrate=10**12))
    assert p.secs() == MIN_PIECE_SECS


def test_dts_pace_overrides_piece_ts_and_smoothly_averages():
    p = Pace(T)
    assert p.set_dts(2.0) is True
    assert p.piece_secs == pytest.approx(2.0)
    # noisy PIECE.ts bursts no longer overwrite DTS pace, though made is still tracked
    honest(p, 100, 10, 1e9, 0.1)
    assert p.piece_secs == pytest.approx(2.0)
    assert p.gap(100, 109) == pytest.approx(0.1)
    # subsequent pieces blend with the seeded startup span
    assert p.note_video(1.0) is False
    assert p.piece_secs == pytest.approx((2.0 * 3 + 1.0) / 4)


def test_remembered_pace_persists_in_paces_json_and_ignores_corrupt(
    monkeypatch, tmp_path
):
    import json

    from aceclient import pace, writer

    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path))
    monkeypatch.setattr(pace, "_known_paces", None)
    (tmp_path / "paces.json").write_text("[]", encoding="utf-8")
    assert pace.known_paces() == {}

    ih = bytes.fromhex("ab" * 20)
    t = SimpleNamespace(content_len=1000, bitrate=1000, infohash=ih)
    p = Pace(t)
    assert p.remembered is None and p.secs() == pytest.approx(1.0)
    p.note_video(3.5)
    p.remember()
    writer.state.join()
    saved = json.loads((tmp_path / "paces.json").read_text("utf-8"))
    assert saved == {ih.hex(): 3.5}

    # reopening loads it as initial estimate (piece_secs stays None until verified)
    monkeypatch.setattr(pace, "_known_paces", None)
    p2 = Pace(t)
    assert p2.remembered == pytest.approx(3.5)
    assert p2.piece_secs is None and p2.secs() == pytest.approx(3.5)

    # out-of-range or boolean entries in paces.json are ignored
    monkeypatch.setattr(pace, "_known_paces", {ih.hex(): True})
    assert Pace(t).remembered is None
    monkeypatch.setattr(pace, "_known_paces", {ih.hex(): 9999.0})
    assert Pace(t).remembered is None


def test_smooth_seeds_smooths_bursts_tracks_steps_and_settles_to_zero():
    from aceclient.pace import Smooth

    s = Smooth(tau=2.5)
    assert s.get(123) == 123
    # first update seeds directly with no ramp from 0
    assert s.update(10.0, 500_000) == 500_000
    assert s.get() == 500_000

    # non-positive dt leaves the value unchanged
    assert s.update(10.0, 2_000_000) == 500_000
    assert s.update(9.0, 2_000_000) == 500_000

    # alternating bursts are damped between 0 and 600 KB/s
    vals = []
    for k in range(1, 9):
        raw = 600_000 if k % 2 else 0
        vals.append(s.update(10.0 + k, raw))
    assert all(0 < v < 600_000 for v in vals)

    # a large sustained step moves decisively within 2 s
    base = s.update(20.0, 500_000)
    s.update(21.0, 2_000_000)
    after_2s = s.update(22.0, 2_000_000)
    assert after_2s - base > 700_000

    # dropping to 0 settles cleanly to 0 once below 500 B/s
    t = 22.0
    for _ in range(30):
        t += 1.0
        out = s.update(t, 0)
    assert out == 0 and s.value == 0.0

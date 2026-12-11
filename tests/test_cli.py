import asyncio
import os
import signal
import sys
import time
from types import SimpleNamespace

import pytest

from aceclient import cli


def test_player_cmd(monkeypatch):
    installed = {"vlc", "ffplay"}
    monkeypatch.setattr(cli.shutil, "which", lambda p: p if p in installed else None)
    assert cli.player_cmd(None) == ["vlc", "-"]  # mpv first, but not installed
    # on Windows the command line goes as is: Windows parses it itself
    given = '"C:\\Program Files\\mpv\\mpv.exe" -' if os.name == "nt" else "mpv -"
    expected = given if os.name == "nt" else ["mpv", "-"]
    assert cli.player_cmd(given) == expected
    installed.clear()
    assert cli.player_cmd(None) is None


def test_closing_the_player_ends_a_stalled_channel_at_once():
    class Stalled:  # a channel that has nothing to write
        async def consume(self, send):
            await asyncio.sleep(60)

    async def go():
        chan = SimpleNamespace(out=Stalled(), task=asyncio.sleep(60))
        await cli.play(chan, None, [sys.executable, "-c", "pass"])  # exits at once

    t0 = time.monotonic()
    with pytest.raises(BrokenPipeError):
        asyncio.run(go())
    assert time.monotonic() - t0 < 10


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM kills at once there")
def test_sigterm_stops_as_ctrl_c_does_so_channels_close():
    old = signal.getsignal(signal.SIGTERM)
    closed = []

    async def serving():
        try:
            os.kill(os.getpid(), signal.SIGTERM)
            await asyncio.sleep(10)
        except asyncio.CancelledError:  # a channel closing
            os.kill(os.getpid(), signal.SIGTERM)  # again (uv run passes it on)
            await asyncio.sleep(0.1)  # its cleanup, not cut short by that
            closed.append(True)
            raise

    try:
        cli.stop_on_sigterm()
        with pytest.raises(KeyboardInterrupt):
            asyncio.run(serving())
    finally:
        signal.signal(signal.SIGTERM, old)
    assert closed == [True]

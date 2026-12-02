from aceclient import cli


def test_player_cmd(monkeypatch):
    installed = {"vlc", "ffplay"}
    monkeypatch.setattr(cli.shutil, "which", lambda p: p if p in installed else None)
    assert cli.player_cmd(None) == ["vlc", "-"]  # mpv first, but not installed
    assert cli.player_cmd("mpv --no-cache -") == ["mpv", "--no-cache", "-"]
    installed.clear()
    assert cli.player_cmd(None) is None

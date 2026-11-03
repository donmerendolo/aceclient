import pytest

from aceclient import playlist
from aceclient import resolver as res


@pytest.fixture(autouse=True)
def fresh_resolver(monkeypatch):
    """Each test its own resolver: no cache file, nothing left from another."""
    r = res.Resolver()
    r.load_cache = r.save_cache = lambda: None
    monkeypatch.setattr(playlist, "resolver", r)
    monkeypatch.setattr(res, "resolver", r)
    return r

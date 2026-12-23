import pytest
from hypothesis import HealthCheck, settings

from aceclient import channel, config, playlist, stats
from aceclient import resolver as res

# the fuzz tests (test_fuzz_*): a few hundred inputs each in every run; many more
# with --hypothesis-profile=long (CONTRIBUTING.md). No deadline: CI machines are
# slow at times, and the tests that care time themselves
_fuzz = {
    "deadline": None,
    "suppress_health_check": [
        HealthCheck.function_scoped_fixture,
        HealthCheck.too_slow,
    ],
}
settings.register_profile("default", max_examples=200, **_fuzz)
settings.register_profile("long", max_examples=200_000, **_fuzz)
settings.load_profile("default")


@pytest.fixture(autouse=True)
def fresh_resolver(monkeypatch):
    """Each test its own resolver and isolated state/warnings (no touching user disk)."""
    monkeypatch.setenv("STATE_DIRECTORY", "")
    monkeypatch.delenv("CONFIGURATION_DIRECTORY", raising=False)
    monkeypatch.setattr(config, "warnings", [])
    monkeypatch.setattr(config, "reload_error", None)
    monkeypatch.setattr(stats, "_store", None)
    r = res.Resolver()
    r.load_cache = r.save_cache = lambda: None
    monkeypatch.setattr(channel, "resolver", r)
    monkeypatch.setattr(playlist, "resolver", r)
    monkeypatch.setattr(res, "resolver", r)
    return r

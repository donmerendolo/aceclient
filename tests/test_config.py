import tomllib
from pathlib import Path

from aceclient.config import Settings, parse


def test_example_config_is_the_defaults():
    example = Path(__file__).parent.parent / "config.example.toml"
    assert parse(tomllib.loads(example.read_text())) == Settings()

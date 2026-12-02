"""scripts/changelog.py, and the changelog it reads: what a release would publish."""

import importlib.util
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
spec = importlib.util.spec_from_file_location(
    "changelog", ROOT / "scripts/changelog.py"
)
changelog = importlib.util.module_from_spec(spec)
spec.loader.exec_module(changelog)

TEXT = """# Cambios

## [Unreleased]

- next

## [0.2.0] - 2027-01-15

### Añadido

- b

## [0.1.0] - 2026-12-20

- a
"""


def test_newest_released_section():
    assert changelog.released(TEXT) == ("0.2.0", "### Añadido\n\n- b")


def test_nothing_released_yet():
    assert changelog.released("## [Unreleased]\n\n- a\n") is None


@pytest.mark.parametrize(
    "bad",
    [
        "## [0.2] - 2027-01-15\n\n- a\n",  # not X.Y.Z
        "## [0.2.0]\n\n- a\n",  # no date
        "## [0.2.0] - 2027-01-15\n",  # empty
        "## [0.1.0] - 2027-01-15\n\n- a\n## [0.2.0] - 2027-01-01\n\n- b\n",  # order
    ],
)
def test_a_malformed_release_is_refused(bad):
    with pytest.raises(ValueError):
        changelog.released(bad)


def test_the_repository_changelog_matches_pyproject():
    """A release publishes pyproject's version under the changelog's: they agree."""
    newest = changelog.released((ROOT / "CHANGELOG.md").read_text("utf-8"))
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert newest is None or newest[0] == version

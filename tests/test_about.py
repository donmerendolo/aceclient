import pytest

from aceclient import about

A, B = "a" * 40, "b" * 40


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    """A clone with the package at src/aceclient: its .git folder."""
    here = tmp_path / "src" / "aceclient"
    here.mkdir(parents=True)
    monkeypatch.setattr(about, "HERE", here)
    about.commit.cache_clear()
    yield tmp_path / ".git"
    about.commit.cache_clear()


def test_a_release_says_the_commit_it_was_built_from(checkout):
    (checkout.parent / "src" / "aceclient" / "COMMIT").write_text(A + "\n")
    assert about.commit() == A


def test_a_clone_says_the_commit_its_branch_is_at(checkout):
    (checkout / "refs" / "heads").mkdir(parents=True)
    (checkout / "HEAD").write_text("ref: refs/heads/main\n")
    (checkout / "refs" / "heads" / "main").write_text(A + "\n")
    assert about.commit() == A


def test_a_branch_only_in_packed_refs_and_a_detached_head(checkout):
    checkout.mkdir()
    (checkout / "HEAD").write_text("ref: refs/heads/main\n")
    (checkout / "packed-refs").write_text(
        f"# pack-refs\n{B} refs/heads/other\n{A} refs/heads/main\n"
    )
    assert about.commit() == A
    about.commit.cache_clear()
    (checkout / "HEAD").write_text(B + "\n")
    assert about.commit() == B


def test_a_worktree_finds_its_branch_in_the_main_checkout(checkout, tmp_path):
    main = tmp_path / "main.git"
    (main / "refs" / "heads").mkdir(parents=True)
    (main / "refs" / "heads" / "topic").write_text(B)
    wt = main / "worktrees" / "x"
    wt.mkdir(parents=True)
    (wt / "HEAD").write_text("ref: refs/heads/topic\n")
    (wt / "commondir").write_text("../..\n")
    checkout.write_text(f"gitdir: {wt}\n")
    assert about.commit() == B


def test_nothing_to_tell_it_by_is_none_not_an_error(checkout):
    assert about.commit() is None  # no COMMIT, no .git: installed from a plain copy
    checkout.mkdir()
    (checkout / "HEAD").write_text("ref: refs/heads/gone\n")
    about.commit.cache_clear()
    assert about.commit() is None
    (checkout.parent / "src" / "aceclient" / "COMMIT").write_text("not a commit")
    about.commit.cache_clear()
    assert about.commit() is None
    assert about.describe() == about.version()

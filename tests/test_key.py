import os

import pytest

from claude_batch.errors import RunnerError
from claude_batch.key import read_key, scrub_environment

KEY = "sk-ant-api03-SECRET"


@pytest.fixture
def path(tmp_path):
    p = tmp_path / "key"
    p.write_text(KEY + "\n")
    p.chmod(0o600)
    return p


def test_reads_the_key_without_the_newline(path):
    assert read_key(path) == KEY


@pytest.mark.parametrize("mode", [0o400, 0o604, 0o640, 0o700, 0o644, 0o4600])
def test_refuses_each_other_mode(path, mode):
    path.chmod(mode)
    with pytest.raises(RunnerError, match=f"has mode {mode:o}. The mode must be 600"):
        read_key(path)


def test_refuses_a_symlink(path, tmp_path):
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(RunnerError, match="is a symlink or cannot be opened: "):
        read_key(link)


def test_refuses_a_different_owner(path, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    with pytest.raises(RunnerError, match="has a different owner"):
        read_key(path)


def test_refuses_a_missing_file(tmp_path):
    with pytest.raises(RunnerError, match="does not exist"):
        read_key(tmp_path / "none")


def test_refuses_a_pipe_and_does_not_wait(tmp_path):
    os.mkfifo(tmp_path / "pipe", 0o600)
    with pytest.raises(RunnerError, match="is not a regular file"):
        read_key(tmp_path / "pipe")


@pytest.mark.parametrize(
    "text, reason",
    [
        ("", "does not hold one"),
        ("password", "does not hold one"),
        (f"{KEY}\n{KEY}", "does not hold one"),
        ("sk-ant-é", "does not hold one"),
        ("sk-ant-oat01-SECRET", "login token or an admin key"),
        ("sk-ant-ort01-SECRET", "login token or an admin key"),
        ("sk-ant-admin01-SECRET", "login token or an admin key"),
    ],
)
def test_refuses_wrong_content_and_does_not_show_it(path, text, reason):
    path.write_text(text)
    with pytest.raises(RunnerError, match=reason) as e:
        read_key(path)
    assert "SECRET" not in str(e.value)


def test_scrub_removes_each_anthropic_variable_only():
    env = {"ANTHROPIC_API_KEY": "a", "ANTHROPIC_PROFILE": "b", "anthropic_x": "c", "HOME": "/"}
    scrub_environment(env)
    assert env == {"HOME": "/"}

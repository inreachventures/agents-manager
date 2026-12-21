import os
from pathlib import Path

import pytest

from agentmgr.config import load_github_inbox, save_github_inbox


def _write(text: str) -> Path:
    path = Path(os.environ["AGENTMGR_HOME"]) / "config.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_missing_table_is_off(env):
    inbox, problems = load_github_inbox()
    assert inbox.enabled is False
    assert inbox.active is False
    assert problems == []


def test_defaults(env):
    _write('[github_inbox]\nenabled = true\nlabel = "ws-alice"\n')
    inbox, problems = load_github_inbox()
    assert problems == []
    assert inbox.active
    assert inbox.label == "ws-alice"
    assert inbox.permission_mode == "auto"
    assert inbox.ask_tools == []
    assert inbox.env == {}
    assert inbox.interval_seconds == 120


def test_enabled_without_label_is_a_problem(env):
    _write("[github_inbox]\nenabled = true\n")
    inbox, problems = load_github_inbox()
    assert problems
    assert inbox.active is False
    assert inbox.enabled is False


@pytest.mark.parametrize("line", [
    'label = " x"',
    'label = "a,b"',
    f'label = "{"x" * 51}"',
    'permission_mode = "yolo"',
    "interval_seconds = 10",
    'ask_tools = "x"',
    "env = {A = 1}",
])
def test_bad_values_are_problems(env, line):
    base = "" if line.startswith("label") else 'label = "ws-alice"\n'
    _write(f"[github_inbox]\nenabled = true\n{base}{line}\n")
    inbox, problems = load_github_inbox()
    assert problems
    assert inbox.active is False


def test_bypass_permissions_is_refused(env):
    _write('[github_inbox]\nenabled = true\nlabel = "ws-alice"\npermission_mode = "bypassPermissions"\n')
    inbox, problems = load_github_inbox()
    assert problems == ["permission_mode bypassPermissions is not allowed for the inbox: it also skips Claude Code's "
                        "protection of .claude/"]
    assert inbox.active is False


def test_non_bool_enabled_is_a_problem(env):
    _write('[github_inbox]\nenabled = "yes"\nlabel = "ws-alice"\n')
    inbox, problems = load_github_inbox()
    assert problems == ["enabled must be true or false"]
    assert inbox.enabled is False and inbox.active is False


def test_unreadable_toml_is_a_problem(env):
    _write('[github_inbox]\nenabled = true\nlabel = "ws-alice\n')
    inbox, problems = load_github_inbox()
    assert len(problems) == 1 and problems[0].startswith("config.toml is unreadable")
    assert inbox.active is False


def test_save_keeps_the_rest(env):
    path = _write('# my notes\nremote_control = true\n\n[github_inbox]\nask_tools = ["Bash(x *)"]\n')
    save_github_inbox(True, "ws-alice")
    text = path.read_text()
    assert "# my notes" in text
    assert "remote_control = true" in text
    inbox, problems = load_github_inbox()
    assert problems == []
    assert inbox.active
    assert inbox.label == "ws-alice"
    assert inbox.ask_tools == ["Bash(x *)"]
    save_github_inbox(False, "ws-alice")  # a second save replaces the keys instead of repeating them
    assert load_github_inbox()[0].enabled is False
    assert path.read_text().count("enabled") == 1


def test_save_without_label_clears_the_stored_one(env):
    path = _write('[github_inbox]\nenabled = true\nlabel = "ws-alice"\ninterval_seconds = 60\n')
    save_github_inbox(False, None)
    assert "label" not in path.read_text()
    inbox, problems = load_github_inbox()
    assert problems == []
    assert inbox.enabled is False and inbox.label is None
    assert inbox.interval_seconds == 60


def test_save_creates_the_table(env):
    path = _write("remote_control = true\n")
    save_github_inbox(True, "ws-alice")
    assert "remote_control = true" in path.read_text()
    assert load_github_inbox()[0].active


def test_save_refuses_enabled_without_label(env):
    path = _write("remote_control = true\n")
    before = path.read_text()
    with pytest.raises(ValueError):
        save_github_inbox(True, None)
    with pytest.raises(ValueError):
        save_github_inbox(False, "a,b")
    assert path.read_text() == before


@pytest.mark.parametrize("key", ["PATH", "AGENTMGR_HOME", "AGENTMGR_AUX"])
def test_env_keys_wm_sets_are_problems(env, key):
    _write(f'[github_inbox]\nenabled = true\nlabel = "ws-alice"\nenv = {{ {key} = "/tmp/x", AWS_PROFILE = "ro" }}\n')
    inbox, problems = load_github_inbox()
    assert problems == [f"env {key} is set by wm and can't be overridden"]
    assert not inbox.active

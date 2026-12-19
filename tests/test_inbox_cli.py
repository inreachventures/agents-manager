import json
import shutil

from typer.testing import CliRunner

from agentmgr import config, inbox, inbox_github
from agentmgr.cli import _core_commands, app

runner = CliRunner()


def turn_on(label="ws-alice"):
    config.save_github_inbox(True, label)


def test_inbox_is_a_core_command():
    assert "inbox" in _core_commands()


def test_inbox_check_off_makes_no_gh_call(env, monkeypatch):
    def boom(args):
        raise AssertionError(f"gh was called: {args}")

    monkeypatch.setattr(inbox_github, "gh", boom)
    result = runner.invoke(app, ["inbox", "check"])
    assert result.exit_code == 0
    assert "GitHub inbox is off" in result.output


def test_inbox_check_with_problems_points_to_doctor(env, monkeypatch):
    def boom(args):
        raise AssertionError(f"gh was called: {args}")

    monkeypatch.setattr(inbox_github, "gh", boom)
    env.root.joinpath("home").mkdir(exist_ok=True)
    (env.root / "home" / "config.toml").write_text('[github_inbox]\nenabled = true\nlabel = "ws-alice"\n'
                                                   'permission_mode = "nope"\n')
    config.get_config.cache_clear()
    result = runner.invoke(app, ["inbox", "check"])
    assert result.exit_code == 0
    assert "GitHub inbox is not set up correctly; run wm doctor" in result.output


def test_inbox_check_lines(env, monkeypatch):
    turn_on()
    monkeypatch.setattr(inbox_github, "check", lambda settings: [
        inbox.Outcome("https://github.com/acme/web/issues/1", "created", "WS-1", "fix it", "started"),
        inbox.Outcome("https://github.com/acme/web/issues/2", "skipped", None, None, "no such repo")])
    result = runner.invoke(app, ["inbox", "check"])
    assert result.exit_code == 0
    assert result.output.splitlines() == ["created https://github.com/acme/web/issues/1 WS-1 started",
                                          "skipped https://github.com/acme/web/issues/2 - no such repo"]


def test_inbox_check_json(env, monkeypatch):
    turn_on()
    monkeypatch.setattr(inbox_github, "check", lambda settings: [
        inbox.Outcome("https://github.com/acme/web/issues/1", "created", "WS-1", "fix it", "started"),
        inbox.Outcome("https://github.com/acme/web/issues/2", "skipped", None, None, "no such repo")])
    result = runner.invoke(app, ["inbox", "check", "--json"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert [d["kind"] for d in data] == ["created", "skipped"]
    assert data[0]["key"] == "WS-1"


def test_inbox_check_busy(env, monkeypatch):
    turn_on()

    def busy(settings):
        raise inbox_github.Busy("another check is running")

    monkeypatch.setattr(inbox_github, "check", busy)
    result = runner.invoke(app, ["inbox", "check"])
    assert result.exit_code == 0
    assert "another check is running" in result.output


def test_inbox_check_search_failure_exits_1(env, monkeypatch):
    turn_on()

    def fail(settings):
        raise inbox_github.GhError("gh search failed: no network")

    monkeypatch.setattr(inbox_github, "check", fail)
    result = runner.invoke(app, ["inbox", "check"])
    assert result.exit_code == 1
    assert "no network" in result.output


def test_doctor_reports_inbox_problems(env):
    env.root.joinpath("home").mkdir(exist_ok=True)
    (env.root / "home" / "config.toml").write_text("[github_inbox]\nenabled = true\n")
    config.get_config.cache_clear()
    result = runner.invoke(app, ["doctor"])
    assert "! github_inbox: enabled needs a label" in result.output


def test_doctor_reports_gh_logged_out(env, monkeypatch):
    turn_on()
    calls = []

    def run(cmd, *a, **k):
        calls.append(cmd)
        return type("R", (), {"returncode": 1, "stdout": "", "stderr": ""})()

    monkeypatch.setattr("subprocess.run", run)
    monkeypatch.setattr("shutil.which", lambda cmd: f"/bin/{cmd}")
    result = runner.invoke(app, ["doctor"])
    assert "! gh is not logged in to github.com" in result.output
    assert ["gh", "auth", "status", "--hostname", "github.com"] in calls


def test_doctor_reports_gh_missing(env, monkeypatch):
    turn_on()
    real = shutil.which
    monkeypatch.setattr("shutil.which", lambda cmd: None if cmd == "gh" else real(cmd))
    result = runner.invoke(app, ["doctor"])
    assert "! gh is not installed; the GitHub inbox needs it" in result.output

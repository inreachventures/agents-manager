import json
import time

import pytest

from agentmgr import db
from agentmgr import workstream as ws_mod

from .conftest import sh

EXTERNAL_ID = "acme:alarm:a@2026-12-07T14:31Z"


def make(name):
    return ws_mod.new(launch=False, name=name)


def test_external_id_is_unique_and_survives_archive(env):
    one, two = make("one"), make("two")
    conn = db.connect()
    db.set_external_id(conn, one.key, EXTERNAL_ID)
    assert db.get_external_id(conn, one.key) == EXTERNAL_ID
    assert db.external_ids(conn) == {one.key: EXTERNAL_ID}
    assert db.find_by_external_id(conn, EXTERNAL_ID).key == one.key
    with pytest.raises(db.ExternalIdTaken) as taken:
        db.set_external_id(conn, two.key, EXTERNAL_ID)
    assert taken.value.key == one.key
    db.update_workstream(conn, one.key, status=db.ARCHIVED)
    assert db.find_by_external_id(conn, EXTERNAL_ID).key == one.key
    db.set_external_id(conn, one.key, None)
    assert db.find_by_external_id(conn, EXTERNAL_ID) is None
    db.set_external_id(conn, two.key, EXTERNAL_ID)
    assert db.find_by_external_id(conn, EXTERNAL_ID).key == two.key


def test_launch_round_trip(env):
    one, two = make("one"), make("two")
    conn = db.connect()
    assert db.get_launch(conn, one.key) == db.Launch.empty()
    launch = db.Launch("auto", {"AWS_PROFILE": "readonly-bot"}, ["Bash(mail send *)"])
    db.set_launch(conn, one.key, launch)
    assert db.get_launch(conn, one.key) == launch
    db.set_external_id(conn, one.key, EXTERNAL_ID)
    assert db.get_launch(conn, one.key) == launch
    assert db.get_launch(conn, two.key) == db.Launch.empty()
    db.delete_extra(conn, one.key)
    assert db.get_launch(conn, one.key) == db.Launch.empty()
    assert db.get_external_id(conn, one.key) is None


def test_find_on_branch_ignores_archived(env):
    one = make("one")
    conn = db.connect()
    db.insert_repo(conn, db.RepoLink(one.key, "acme-web", "/code/acme-web", "/ws/acme-web", "fix-retry", "main",
                                     True, time.time()))
    assert db.find_on_branch(conn, "acme-web", "fix-retry").key == one.key
    assert db.find_on_branch(conn, "acme-web", "other") is None
    db.update_workstream(conn, one.key, status=db.ARCHIVED)
    assert db.find_on_branch(conn, "acme-web", "fix-retry") is None


def test_deny_tools_are_written_to_settings(env):
    import json

    ws = make("deny")
    conn = db.connect()
    db.set_launch(conn, ws.key, db.Launch(None, {}, ["mcp__crm__update_record"]))
    ws_mod.regenerate(conn, ws)
    deny = json.loads((ws.path / ".claude" / "settings.json").read_text())["permissions"]["deny"]
    assert "EnterWorktree" in deny
    assert "mcp__crm__update_record" in deny


def test_launch_settings_survive_resume(env, monkeypatch):
    from agentmgr import claudetrust, tmux

    ws = make("resumed")
    conn = db.connect()
    db.set_launch(conn, ws.key, db.Launch("auto", {"AWS_PROFILE": "readonly-bot"}, []))
    started = []
    monkeypatch.setattr(ws_mod, "session_alive", lambda _ws: False)
    monkeypatch.setattr(ws_mod, "_check_session_tools", lambda: None)
    monkeypatch.setattr(tmux, "has_session", lambda _name: False)
    monkeypatch.setattr(claudetrust, "ensure_trusted", lambda *a, **k: None)
    monkeypatch.setattr(tmux, "prune_views", lambda: None)
    monkeypatch.setattr(tmux, "new_session", lambda name, cwd, command, env=None: started.append((command, env)))
    ws_mod.resume(ws.key)
    command, session_env = started[0]
    assert command[command.index("--permission-mode") + 1] == "auto"
    assert session_env["AWS_PROFILE"] == "readonly-bot"
    assert session_env["AGENTMGR_WS"] == ws.key


def test_no_launch_row_means_no_permission_mode(env):
    ws = make("plain")
    assert "--permission-mode" not in ws_mod.claude_command(ws, resume=False)


def test_env_cannot_override_wm_variables():
    for bad in (["PATH=/x"], ["AGENTMGR_WS=X"], ["NOEQUALS"], ["=v"]):
        with pytest.raises(ws_mod.WorkstreamError):
            ws_mod.parse_env(bad)
    assert ws_mod.parse_env(["A=b=c"]) == {"A": "b=c"}


def test_new_with_external_id_returns_the_existing_one(env, monkeypatch):
    monkeypatch.setattr("agentmgr.gh.available", lambda: False)
    first = ws_mod.new(launch=False, name="queue stuck", external_id="acme:x")
    with pytest.raises(ws_mod.AlreadyExists) as exists:
        ws_mod.new(launch=False, name="other thing", external_id="acme:x")
    assert exists.value.ws.key == first.key == "WS-1"
    assert not (env.workstreams / "WS-2").exists()
    ws_mod.archive(first.key)
    with pytest.raises(ws_mod.AlreadyExists) as exists:
        ws_mod.new(launch=False, name="other thing", external_id="acme:x")
    assert exists.value.ws.key == "WS-1"
    assert exists.value.ws.status == db.ARCHIVED


def test_external_id_race_rolls_back(env, monkeypatch):
    ws_mod.new(launch=False, name="first one", external_id="acme:x")
    monkeypatch.setattr(db, "find_by_external_id", lambda conn, external_id: None)
    with pytest.raises(ws_mod.AlreadyExists) as exists:
        ws_mod.new(launch=False, name="late one", external_id="acme:x", repo_queries=["web"])
    assert exists.value.ws.key == "WS-1"
    assert [w.key for w in db.list_workstreams(db.connect())] == ["WS-1"]
    assert not (env.workstreams / "WS-2").exists()
    assert "ws-2-late-one" not in sh(env.code / "acme-web", "git", "branch", "--list", "ws-2-late-one")


def test_external_id_is_validated(env):
    with pytest.raises(ws_mod.WorkstreamError):
        ws_mod.new(launch=False, name="a b", external_id="")
    with pytest.raises(ws_mod.WorkstreamError):
        ws_mod.new(launch=False, name="a b", external_id="x" * 201)


def push_foreign_branch(env):
    sh(env.code / "acme-web", "git", "push", "-q", "origin", "HEAD:refs/heads/fix-retry")


def test_repo_at_branch_continues_a_foreign_branch(env):
    push_foreign_branch(env)
    ws = ws_mod.new(launch=False, name="retry fix", repo_queries=["web@fix-retry"])
    [link] = db.list_repos(db.connect(), ws.key)
    assert link.branch == "fix-retry"
    assert link.created_branch is False


def test_repo_at_branch_already_worked_on(env):
    push_foreign_branch(env)
    first = ws_mod.new(launch=False, name="retry fix", repo_queries=["web@fix-retry"])
    with pytest.raises(ws_mod.AlreadyExists) as exists:
        ws_mod.new(launch=False, name="again", repo_queries=["web@fix-retry"])
    assert exists.value.ws.key == first.key
    assert not (env.workstreams / "WS-2").exists()


def test_repo_at_branch_needs_a_name(env):
    with pytest.raises(ws_mod.WorkstreamError):
        ws_mod.new(launch=False, repo_queries=["web@fix-retry"])


def test_task_file_skips_intake(env, tmp_path):
    brief = tmp_path / "brief.md"
    brief.write_text("## Goal\nFix it\n")
    ws = ws_mod.new(launch=False, name="primed task", task_file=brief)
    assert (ws.path / "TASK.md").read_text() == "---\nkey: WS-1\nticket: \nname: primed task\n---\n## Goal\nFix it\n"
    claude_md = (ws.path / "CLAUDE.md").read_text()
    assert "@TASK.md" in claude_md
    assert "## Intake" not in claude_md
    framed = tmp_path / "framed.md"
    framed.write_text("---\nkey: X\n---\nbody\n")
    two = ws_mod.new(launch=False, name="second task", task_file=framed)
    assert (two.path / "TASK.md").read_bytes() == framed.read_bytes()


def test_task_file_needs_name(env, tmp_path):
    brief = tmp_path / "brief.md"
    brief.write_text("## Goal\n")
    with pytest.raises(ws_mod.WorkstreamError):
        ws_mod.new(launch=False, task_file=brief)
    with pytest.raises(ws_mod.WorkstreamError):
        ws_mod.new(launch=False, name="a b", task_file=tmp_path / "missing.md")


def test_launch_settings_are_stored(env):
    launch = db.Launch("auto", {"AWS_PROFILE": "bot"}, ["Bash(rm *)"])
    ws = ws_mod.new(launch=False, name="with launch", launch_settings=launch)
    assert db.get_launch(db.connect(), ws.key) == launch


def test_cli_new_json(env):
    from typer.testing import CliRunner

    from agentmgr import cli

    args = ["new", "--name", "cli made", "--external-id", "acme:y", "--no-launch", "--no-open", "--json"]
    runner = CliRunner()
    made = runner.invoke(cli.app, args)
    assert made.exit_code == 0, made.output
    first = json.loads(made.stdout)
    assert first["created"] is True and first["archived"] is False
    again = runner.invoke(cli.app, args)
    assert again.exit_code == 0, again.output
    second = json.loads(again.stdout)
    assert second["created"] is False and second["key"] == first["key"] and second["archived"] is False
    assert runner.invoke(cli.app, ["new", "--name", "x y", "--json"]).exit_code == 1


def test_repeat_call_for_a_held_id_needs_no_session_tools(env, monkeypatch):
    from agentmgr import tmux

    ws_mod.new(launch=False, name="held one", external_id="acme:x")
    monkeypatch.setattr(tmux, "available", lambda: False)
    with pytest.raises(ws_mod.AlreadyExists) as exists:
        ws_mod.new(launch=True, name="held one", external_id="acme:x", repo_queries=["no-such-repo"])
    assert exists.value.ws.key == "WS-1"


def test_failed_create_after_extra_row_rolls_back(env):
    with pytest.raises(ws_mod.WorkstreamError):
        ws_mod.new(launch=False, name="bad branch", external_id="acme:z", launch_settings=db.Launch("auto", {}, []),
                   repo_queries=["web@no-such-branch"])
    conn = db.connect()
    assert db.find_by_external_id(conn, "acme:z") is None
    assert db.list_workstreams(conn) == []
    assert not (env.workstreams / "WS-1").exists()


def test_set_external_id(env):
    one = ws_mod.new(launch=False, name="one thing")
    ws_mod.new(launch=False, name="two thing")
    ws, warnings = ws_mod.set_(one.key, external_id="github:acme/web#12")
    assert db.get_external_id(db.connect(), ws.key) == "github:acme/web#12" and warnings == []
    with pytest.raises(ws_mod.WorkstreamError, match="already held by WS-1"):
        ws_mod.set_("WS-2", external_id="github:acme/web#12")
    ws_mod.set_(one.key, external_id="")
    assert db.get_external_id(db.connect(), one.key) is None
    with pytest.raises(ws_mod.WorkstreamError, match="nothing to set"):
        ws_mod.set_(one.key)
    with pytest.raises(ws_mod.WorkstreamError):
        ws_mod.set_(one.key, external_id="x" * 201)


def _find_setup(env):
    from typer.testing import CliRunner

    ws = ws_mod.new(launch=False, name="find me", repo_queries=["web"], external_id="github:acme/web#12")
    branch = db.list_repos(db.connect(), ws.key)[0].branch
    return CliRunner(), ws, branch


def test_find_cli(env):
    from agentmgr import cli

    runner, ws, branch = _find_setup(env)
    found = runner.invoke(cli.app, ["find", "--external-id", "github:acme/web#12", "--json"])
    assert found.exit_code == 0, found.output
    assert json.loads(found.stdout)["key"] == "WS-1"
    assert json.loads(found.stdout)["external_id"] == "github:acme/web#12"
    by_branch = runner.invoke(cli.app, ["find", "--repo", "web", "--branch", branch])
    assert by_branch.exit_code == 0 and by_branch.stdout == "WS-1\n"
    missing = runner.invoke(cli.app, ["find", "--external-id", "github:acme/web#99"])
    assert missing.exit_code == 1 and missing.stdout == ""
    assert runner.invoke(cli.app, ["find"]).exit_code == 1
    assert runner.invoke(cli.app, ["find", "--external-id", "x", "--repo", "web", "--branch", branch]).exit_code == 1
    assert runner.invoke(cli.app, ["find", "--repo", "web"]).exit_code == 1


def test_set_cli_external_id(env):
    from typer.testing import CliRunner

    from agentmgr import cli

    ws_mod.new(launch=False, name="one thing")
    result = CliRunner().invoke(cli.app, ["set", "WS-1", "--external-id", "linear:ACME-4"])
    assert result.exit_code == 0 and "external id=linear:ACME-4" in result.stdout


def test_ls_json_has_external_id(env, monkeypatch):
    monkeypatch.setattr("agentmgr.gh.available", lambda: False)
    runner, ws, _ = _find_setup(env)
    from agentmgr import cli

    rows = json.loads(runner.invoke(cli.app, ["ls", "--json"]).stdout)
    assert rows[0]["external_id"] == "github:acme/web#12"


def test_no_repo_task_file_workstream_is_not_intake(env, tmp_path):
    from agentmgr import view

    brief = tmp_path / "brief.md"
    brief.write_text("## Goal\nlook into it\n")
    ws_mod.new(launch=False, name="cost spike", task_file=brief)
    ws_mod.new(launch=False)
    rows = {r.ws.key: r for r in view.load(git_status=False)}
    assert rows["WS-1"].intake is False
    assert rows["WS-2"].intake is True


def test_intake_mentions_external_id(env):
    ws = ws_mod.new(launch=False)
    text = (ws.path / "CLAUDE.md").read_text()
    assert f"wm set {ws.key} --external-id" in text
    assert "github:<owner>/<repo>#<number>" in text

import json
import time
from pathlib import Path

import pytest

from agentmgr import db, hooks
from agentmgr import workstream as ws_mod

from .conftest import sh

EXTERNAL_ID = "acme:alarm:a@2026-12-07T14:31Z"


def make(name):
    return ws_mod.new(launch=False, name=name)


def test_external_id_is_unique_and_survives_archive(env):
    one, two = make("one"), make("two")
    conn = db.connect()
    db.add_external_id(conn, one.key, EXTERNAL_ID)
    db.add_external_id(conn, one.key, EXTERNAL_ID)  # again: nothing to do
    assert db.get_external_ids(conn, one.key) == [EXTERNAL_ID]
    assert db.all_external_ids(conn) == {one.key: [EXTERNAL_ID]}
    assert db.find_by_external_id(conn, EXTERNAL_ID).key == one.key
    with pytest.raises(db.ExternalIdTaken) as taken:
        db.add_external_id(conn, two.key, EXTERNAL_ID)
    assert taken.value.key == one.key
    db.update_workstream(conn, one.key, status=db.ARCHIVED)
    assert db.find_by_external_id(conn, EXTERNAL_ID).key == one.key
    assert db.remove_external_id(conn, two.key, EXTERNAL_ID) is False
    assert db.remove_external_id(conn, one.key, EXTERNAL_ID) is True
    assert db.find_by_external_id(conn, EXTERNAL_ID) is None
    db.add_external_id(conn, two.key, EXTERNAL_ID)
    assert db.find_by_external_id(conn, EXTERNAL_ID).key == two.key


def test_a_workstream_holds_several_ids_in_the_order_added(env):
    one, two = make("one"), make("two")
    conn = db.connect()
    for external_id in ("acme:c", "acme:a", "acme:b"):
        db.add_external_id(conn, one.key, external_id)
    db.add_external_id(conn, two.key, "acme:z")
    assert db.get_external_ids(conn, one.key) == ["acme:c", "acme:a", "acme:b"]
    assert db.all_external_ids(conn) == {one.key: ["acme:c", "acme:a", "acme:b"], two.key: ["acme:z"]}
    assert all(db.find_by_external_id(conn, i).key == one.key for i in ("acme:a", "acme:b", "acme:c"))
    db.remove_external_id(conn, one.key, "acme:a")
    db.add_external_id(conn, one.key, "acme:a")
    assert db.get_external_ids(conn, one.key) == ["acme:c", "acme:b", "acme:a"]
    assert db.get_external_ids(conn, "WS-99") == []


def test_launch_round_trip(env):
    one, two = make("one"), make("two")
    conn = db.connect()
    assert db.get_launch(conn, one.key) == db.Launch.empty()
    launch = db.Launch("auto", {"AWS_PROFILE": "readonly-bot"}, ["Bash(mail send *)"], [], False, None, None, False)
    db.set_launch(conn, one.key, launch)
    assert db.get_launch(conn, one.key) == launch
    db.add_external_id(conn, one.key, EXTERNAL_ID)
    assert db.get_launch(conn, one.key) == launch
    assert db.get_launch(conn, two.key) == db.Launch.empty()
    assert db.all_launches(conn) == {one.key: launch}
    db.clear_launch(conn, one.key)
    assert db.get_launch(conn, one.key) == db.Launch.empty()
    assert db.get_external_ids(conn, one.key) == [EXTERNAL_ID]
    db.set_launch(conn, one.key, launch)
    db.delete_extra(conn, one.key)
    assert db.get_launch(conn, one.key) == db.Launch.empty()
    assert db.get_external_ids(conn, one.key) == []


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
    db.set_launch(conn, ws.key, db.Launch(None, {}, ["mcp__crm__update_record"], [], False, None, None, False))
    ws_mod.regenerate(conn, ws)
    deny = json.loads((ws.path / ".claude" / "settings.json").read_text())["permissions"]["deny"]
    assert "EnterWorktree" in deny
    assert "mcp__crm__update_record" in deny


def test_ask_tools_are_written_to_settings(env):
    import json

    ws = make("ask")
    conn = db.connect()
    db.set_launch(conn, ws.key, db.Launch(None, {}, [], ["Bash(gh pr merge *)"], False, None, None, False))
    ws_mod.regenerate(conn, ws)
    permissions = json.loads((ws.path / ".claude" / "settings.json").read_text())["permissions"]
    assert permissions["ask"] == ["Bash(gh pr merge *)"]
    assert "Bash(gh pr merge *)" not in permissions["deny"]
    assert "EnterWorktree" in permissions["deny"]


def test_no_ask_key_without_ask_tools(env):
    ws = make("no ask")
    conn = db.connect()
    db.set_launch(conn, ws.key, db.Launch(None, {}, ["Bash(rm *)"], [], False, None, None, False))
    ws_mod.regenerate(conn, ws)
    assert "ask" not in json.loads((ws.path / ".claude" / "settings.json").read_text())["permissions"]


def test_launch_stored_before_ask_tools_reads_with_no_ask_rules():
    stored = '{"permission_mode": "auto", "env": {}, "deny_tools": ["Bash(rm *)"]}'
    assert db.Launch.from_json(stored) == db.Launch("auto", {}, ["Bash(rm *)"], [], False, None, None, False)


def test_ask_tool_option_is_stored(env):
    import json

    from typer.testing import CliRunner

    from agentmgr import cli

    made = CliRunner().invoke(cli.app, ["new", "--name", "asks first", "--ask-tool", "Bash(gh pr merge *)",
                                        "--ask-tool", "mcp__mail__send", "--no-launch", "--json"])
    assert made.exit_code == 0, made.output
    key = json.loads(made.stdout)["key"]
    assert db.get_launch(db.connect(), key).ask_tools == ["Bash(gh pr merge *)", "mcp__mail__send"]


def test_launch_settings_survive_resume(env, monkeypatch):
    from agentmgr import claudetrust, tmux

    ws = make("resumed")
    conn = db.connect()
    db.set_launch(conn, ws.key, db.Launch("auto", {"AWS_PROFILE": "readonly-bot"}, [], [], False, None, None, False))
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
    for bad in (["PATH=/x"], ["AGENTMGR_WS=X"], ["AGENTMGR_HOME=/tmp/x"], ["AGENTMGR_ANY=1"], ["NOEQUALS"], ["=v"]):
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


def test_external_id_race_between_two_connections(env, monkeypatch):
    import threading

    monkeypatch.setattr("agentmgr.gh.available", lambda: False)
    db.connect()  # the database exists already, as it does for any caller after wm's first run
    real_find = db.find_by_external_id
    both_checked = threading.Barrier(2, timeout=30)

    def find_then_wait(conn, external_id):  # both callers see the id free before either stores it
        found = real_find(conn, external_id)
        both_checked.wait()
        return found

    monkeypatch.setattr(db, "find_by_external_id", find_then_wait)
    outcomes: dict[str, object] = {}
    connections: dict[str, object] = {}

    def call(name):
        connections[name] = id(db.connect())
        try:
            outcomes[name] = ws_mod.new(launch=False, name=name, external_id="acme:x")
        except Exception as e:  # noqa: BLE001 - recorded for the asserts below
            outcomes[name] = e

    threads = [threading.Thread(target=call, args=(name,)) for name in ("first caller", "second caller")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    monkeypatch.setattr(db, "find_by_external_id", real_find)
    assert connections["first caller"] != connections["second caller"]
    made = [o for o in outcomes.values() if isinstance(o, db.Workstream)]
    lost = [o for o in outcomes.values() if isinstance(o, ws_mod.AlreadyExists)]
    assert len(made) == 1 and len(lost) == 1, outcomes
    assert lost[0].ws.key == made[0].key
    conn = db.connect()
    assert [w.key for w in db.list_workstreams(conn)] == [made[0].key]
    assert db.all_external_ids(conn) == {made[0].key: ["acme:x"]}
    loser = {"WS-1", "WS-2"} - {made[0].key}
    assert not (env.workstreams / loser.pop()).exists()


def test_failure_after_a_branch_is_made_removes_it_and_frees_the_id(env, monkeypatch):
    def broken_regenerate(*args, **kwargs):
        raise ws_mod.WorkstreamError("regenerate failed")

    monkeypatch.setattr(ws_mod, "regenerate", broken_regenerate)
    with pytest.raises(ws_mod.WorkstreamError, match="regenerate failed"):
        ws_mod.new(launch=False, name="late one", external_id="acme:x", repo_queries=["web"])
    conn = db.connect()
    assert db.list_workstreams(conn) == [] and db.find_by_external_id(conn, "acme:x") is None
    assert not (env.workstreams / "WS-1").exists()
    assert sh(env.code / "acme-web", "git", "branch", "--list", "ws-1-late-one") == ""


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
    launch = db.Launch("auto", {"AWS_PROFILE": "bot"}, ["Bash(rm *)"], ["Bash(gh pr merge *)"], False, None, None,
                       False)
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
        ws_mod.new(launch=False, name="bad branch", external_id="acme:z",
                   launch_settings=db.Launch("auto", {}, [], [], False, None, None, False),
                   repo_queries=["web@no-such-branch"])
    conn = db.connect()
    assert db.find_by_external_id(conn, "acme:z") is None
    assert db.list_workstreams(conn) == []
    assert not (env.workstreams / "WS-1").exists()


def test_set_external_id(env):
    one = ws_mod.new(launch=False, name="one thing")
    ws_mod.new(launch=False, name="two thing")
    ws, notes = ws_mod.set_(one.key, external_id="github:acme/web#12")
    assert db.get_external_ids(db.connect(), ws.key) == ["github:acme/web#12"] and notes == []
    ws_mod.set_(one.key, external_id="linear:ACME-4")
    ws_mod.set_(one.key, external_id="github:acme/web#12")  # already its own: nothing to do
    assert db.get_external_ids(db.connect(), one.key) == ["github:acme/web#12", "linear:ACME-4"]
    with pytest.raises(ws_mod.WorkstreamError, match="'github:acme/web#12' is already held by WS-1"):
        ws_mod.set_("WS-2", external_id="github:acme/web#12")
    with pytest.raises(ws_mod.WorkstreamError, match="held by WS-1, not WS-2"):
        ws_mod.set_("WS-2", remove_external_id="linear:ACME-4")
    ws_mod.set_(one.key, remove_external_id="github:acme/web#12")
    assert db.get_external_ids(db.connect(), one.key) == ["linear:ACME-4"]
    _, notes = ws_mod.set_(one.key, remove_external_id="github:acme/web#12")
    assert notes == ["WS-1 did not hold external id 'github:acme/web#12'; nothing removed"]
    with pytest.raises(ws_mod.WorkstreamError, match="nothing to set"):
        ws_mod.set_(one.key)
    for bad in ("", "x" * 201):
        with pytest.raises(ws_mod.WorkstreamError, match="1 to 200"):
            ws_mod.set_(one.key, external_id=bad)
    with pytest.raises(ws_mod.WorkstreamError, match="same id"):
        ws_mod.set_(one.key, external_id="acme:q", remove_external_id="acme:q")


def test_set_that_fails_changes_nothing(env):
    one = ws_mod.new(launch=False, name="one thing", external_id="acme:one")
    ws_mod.new(launch=False, name="two thing", external_id="acme:two")
    with pytest.raises(ws_mod.WorkstreamError, match="held by WS-1"):
        ws_mod.set_("WS-2", name="renamed", external_id="acme:one")
    with pytest.raises(ws_mod.WorkstreamError, match="held by WS-1, not WS-2"):
        ws_mod.set_("WS-2", external_id="acme:new", remove_external_id="acme:one")
    conn = db.connect()
    assert db.get_workstream(conn, "WS-2").name == "two thing"
    assert db.all_external_ids(conn) == {one.key: ["acme:one"], "WS-2": ["acme:two"]}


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
    assert json.loads(found.stdout) == {"key": "WS-1", "archived": False, "folder": ws.folder,
                                        "external_ids": ["github:acme/web#12"], "launch": None}
    by_branch = runner.invoke(cli.app, ["find", "--repo", "web", "--branch", branch])
    assert by_branch.exit_code == 0 and by_branch.stdout == "WS-1\n"
    missing = runner.invoke(cli.app, ["find", "--external-id", "github:acme/web#99"])
    assert missing.exit_code == 1 and missing.stdout == ""
    assert missing.stderr == ""
    by_branch_missing = runner.invoke(cli.app, ["find", "--repo", "web", "--branch", "no-such-branch"])
    assert by_branch_missing.exit_code == 1 and by_branch_missing.stdout == "" and by_branch_missing.stderr == ""
    assert runner.invoke(cli.app, ["find"]).exit_code == 2
    assert runner.invoke(cli.app, ["find", "--external-id", "x", "--repo", "web", "--branch", branch]).exit_code == 2
    assert runner.invoke(cli.app, ["find", "--repo", "web"]).exit_code == 2
    unknown_repo = runner.invoke(cli.app, ["find", "--repo", "no-such-repo", "--branch", branch])
    assert unknown_repo.exit_code == 2 and "error" in unknown_repo.stderr
    assert runner.invoke(cli.app, ["find", "--no-such-option"]).exit_code == 2


def test_set_cli_external_id(env):
    from typer.testing import CliRunner

    from agentmgr import cli

    ws_mod.new(launch=False, name="one thing")
    ws_mod.new(launch=False, name="two thing")
    runner = CliRunner()
    result = runner.invoke(cli.app, ["set", "WS-1", "--external-id", "linear:ACME-4"])
    assert result.exit_code == 0 and result.stdout == "WS-1: external ids=linear:ACME-4\n"
    result = runner.invoke(cli.app, ["set", "WS-1", "--external-id", "github:acme/web#3"])
    assert result.stdout == "WS-1: external ids=linear:ACME-4, github:acme/web#3\n"
    held = runner.invoke(cli.app, ["set", "WS-2", "--external-id", "linear:ACME-4"])
    assert held.exit_code == 1 and "already held by WS-1" in held.stderr
    removed = runner.invoke(cli.app, ["set", "WS-1", "--remove-external-id", "linear:ACME-4"])
    assert removed.exit_code == 0 and removed.stdout == "WS-1: external ids=github:acme/web#3\n"
    for args in (["--external-id", "github:acme/web#3"], ["--remove-external-id", "github:acme/web#3"]):
        found = runner.invoke(cli.app, ["find", "--external-id", "github:acme/web#3"])
        assert found.stdout == "WS-1\n"
        runner.invoke(cli.app, ["set", "WS-1", *args])
    assert runner.invoke(cli.app, ["find", "--external-id", "github:acme/web#3"]).exit_code == 1
    assert runner.invoke(cli.app, ["set", "WS-1", "--external-id", ""]).exit_code == 1


def test_ls_json_has_external_id(env, monkeypatch):
    monkeypatch.setattr("agentmgr.gh.available", lambda: False)
    runner, ws, _ = _find_setup(env)
    from agentmgr import cli

    launch = db.Launch("plan", {"AWS_PROFILE": "bot"}, ["Bash(x)"], ["Bash(y)"], False, None, None, False)
    ws_mod.new(launch=False, name="no ids", launch_settings=launch)
    ws_mod.set_(ws.key, external_id="linear:ACME-4")
    rows = {r["key"]: r for r in json.loads(runner.invoke(cli.app, ["ls", "--json"]).stdout)}
    assert rows["WS-1"]["external_ids"] == ["github:acme/web#12", "linear:ACME-4"]
    assert rows["WS-1"]["launch"] is None
    assert rows["WS-2"]["external_ids"] == []
    assert rows["WS-2"]["launch"] == {"permission_mode": "plan", "env": {"AWS_PROFILE": "bot"},
                                      "deny_tools": ["Bash(x)"], "ask_tools": ["Bash(y)"],
                                      "asks_until_takeover": False, "issue": None, "away": False}
    assert "external_id" not in rows["WS-1"]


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
    assert "already covers this" in text


def test_set_external_id_on_an_archived_workstream(env):
    first = ws_mod.new(launch=False, name="queue stuck", external_id="acme:x")
    ws_mod.archive(first.key)
    ws, notes = ws_mod.set_(first.key.lower(), external_id="acme:x-issue")
    assert ws.key == first.key and notes == []
    ws_mod.set_(first.key, remove_external_id="acme:x")
    assert db.get_external_ids(db.connect(), first.key) == ["acme:x-issue"]
    second = ws_mod.new(launch=False, name="queue stuck again", external_id="acme:x")
    assert second.key != first.key
    assert db.find_by_external_id(db.connect(), "acme:x").key == second.key
    with pytest.raises(ws_mod.WorkstreamError, match="no workstream"):
        ws_mod.set_("WS-99", external_id="acme:y")
    with pytest.raises(ws_mod.WorkstreamError, match="archived"):
        ws_mod.set_(first.key, name="new name", external_id="acme:y")


def _capture_sessions(monkeypatch):
    from agentmgr import claudetrust, tmux

    started = []
    monkeypatch.setattr(ws_mod, "_check_session_tools", lambda: None)
    monkeypatch.setattr(tmux, "has_session", lambda _name: False)
    monkeypatch.setattr(claudetrust, "ensure_trusted", lambda *a, **k: None)
    monkeypatch.setattr(tmux, "prune_views", lambda: None)
    monkeypatch.setattr(tmux, "new_session", lambda name, cwd, command, env=None: started.append(command))
    return started


def test_task_file_without_task_starts_work(env, tmp_path, monkeypatch):
    started = _capture_sessions(monkeypatch)
    brief = tmp_path / "brief.md"
    brief.write_text("## Goal\nFix it\n")
    ws_mod.new(name="primed task", task_file=brief)
    assert started[-1][-1] == "TASK.md is written. Start on it now."
    ws_mod.new(name="told what next", task_file=brief, task="Look at the logs first.")
    assert started[-1][-1] == "Look at the logs first."
    ws_mod.new(name="plain one")
    assert "TASK.md is written. Start on it now." not in started[-1]


def test_branch_match_claims_the_callers_id(env):
    push_foreign_branch(env)
    holder = ws_mod.new(launch=False, name="retry fix", repo_queries=["web@fix-retry"])
    with pytest.raises(ws_mod.AlreadyExists) as exists:
        ws_mod.new(launch=False, name="again", repo_queries=["web@fix-retry"], external_id="acme:retry")
    assert exists.value.ws.key == holder.key
    assert db.get_external_ids(db.connect(), holder.key) == ["acme:retry"]
    with pytest.raises(ws_mod.AlreadyExists) as exists:
        ws_mod.new(launch=False, name="again", repo_queries=["web@fix-retry"], external_id="acme:retry")
    assert exists.value.ws.key == holder.key


def test_branch_match_adds_the_callers_id_to_the_holders_own(env):
    push_foreign_branch(env)
    holder = ws_mod.new(launch=False, name="retry fix", repo_queries=["web@fix-retry"], external_id="acme:first")
    with pytest.raises(ws_mod.AlreadyExists) as exists:
        ws_mod.new(launch=False, name="again", repo_queries=["web@fix-retry"], external_id="acme:second")
    assert exists.value.ws.key == holder.key
    assert str(exists.value) == "WS-1 is already working on acme-web branch fix-retry"
    conn = db.connect()
    assert db.get_external_ids(conn, holder.key) == ["acme:first", "acme:second"]
    with pytest.raises(ws_mod.AlreadyExists) as exists:
        ws_mod.new(launch=False, name="again", external_id="acme:second")
    assert str(exists.value) == "WS-1 already holds external id 'acme:second'"


def test_repeat_branch_call_needs_no_session_tools(env, monkeypatch):
    from agentmgr import repos, tmux

    push_foreign_branch(env)
    holder = ws_mod.new(launch=False, name="retry fix", repo_queries=["web@fix-retry"])
    monkeypatch.setattr(tmux, "available", lambda: False)
    with pytest.raises(ws_mod.AlreadyExists) as exists:
        ws_mod.new(launch=True, name="again", repo_queries=["web@fix-retry"])
    assert exists.value.ws.key == holder.key

    def no_repos(_cfg):
        raise AssertionError("repos.discover ran")

    monkeypatch.setattr(repos, "discover", no_repos)
    with pytest.raises(ws_mod.AlreadyExists) as exists:
        ws_mod.new(launch=True, name="again", repo_queries=["acme-web@fix-retry"])
    assert exists.value.ws.key == holder.key


def test_branch_match_ignores_a_race_for_the_id(env, monkeypatch):
    push_foreign_branch(env)
    holder = ws_mod.new(launch=False, name="retry fix", repo_queries=["web@fix-retry"])
    other = ws_mod.new(launch=False, name="other work", external_id="acme:raced")
    monkeypatch.setattr(db, "find_by_external_id", lambda conn, external_id: None)
    with pytest.raises(ws_mod.AlreadyExists) as exists:
        ws_mod.new(launch=False, name="again", repo_queries=["web@fix-retry"], external_id="acme:raced")
    assert exists.value.ws.key == holder.key
    conn = db.connect()
    assert db.get_external_ids(conn, holder.key) == []
    assert db.get_external_ids(conn, other.key) == ["acme:raced"]


def test_empty_branch_after_at_is_an_error(env):
    with pytest.raises(ws_mod.WorkstreamError, match="no branch"):
        ws_mod.split_repo_query("web@")
    assert ws_mod.split_repo_query("web") == ("web", None)
    assert ws_mod.split_repo_query("web@fix") == ("web", "fix")
    with pytest.raises(ws_mod.WorkstreamError):
        ws_mod.new(launch=False, name="a b", repo_queries=["web@"])
    assert db.list_workstreams(db.connect()) == []


def test_adopt_rejects_launch_flags(env):
    from typer.testing import CliRunner

    from agentmgr import cli

    for extra in (["--deny-tool", "Bash(rm *)"], ["--ask-tool", "Bash(rm *)"], ["--env", "A=b"],
                  ["--permission-mode", "auto"]):
        result = CliRunner().invoke(cli.app, ["new", "--name", "a b", "--repo", "web", "--adopt", "--yes", *extra])
        assert result.exit_code == 1 and "--adopt cannot be combined" in result.stderr
    assert db.list_workstreams(db.connect()) == []


def test_json_without_launch_needs_no_no_open(env):
    from typer.testing import CliRunner

    from agentmgr import cli

    result = CliRunner().invoke(cli.app, ["new", "--name", "quiet one", "--no-launch", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["created"] is True


def test_plugin_output_does_not_corrupt_json(env, monkeypatch):
    from typer.testing import CliRunner

    from agentmgr import cli, plugins

    real_parts = plugins.claude_md_parts

    def noisy_parts(ws, links):
        print("plugin chatter")
        return real_parts(ws, links)

    monkeypatch.setattr(plugins, "claude_md_parts", noisy_parts)
    result = CliRunner().invoke(cli.app, ["new", "--name", "noisy one", "--no-launch", "--no-open", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["key"] == "WS-1"
    assert "plugin chatter" in result.stderr
    prose = CliRunner().invoke(cli.app, ["new", "--name", "noisy two", "--no-launch"])
    assert "plugin chatter" in prose.stdout


def test_set_cli_echoes_name_and_external_id(env):
    from typer.testing import CliRunner

    from agentmgr import cli

    ws_mod.new(launch=False, name="one thing")
    result = CliRunner().invoke(cli.app, ["set", "WS-1", "--name", "two thing", "--external-id", "linear:ACME-4"])
    assert result.exit_code == 0, result.output
    assert result.stdout == "WS-1: name='two thing' ticket=- external ids=linear:ACME-4\n"


def test_find_exits_2_on_an_unexpected_error(env, monkeypatch):
    from typer.testing import CliRunner

    from agentmgr import cli

    def broken(_external_id):
        raise OSError("database is locked")

    monkeypatch.setattr(ws_mod, "find_external", broken)
    result = CliRunner().invoke(cli.app, ["find", "--external-id", "acme:x"])
    assert result.exit_code == 2 and "database is locked" in result.stderr


def test_permission_mode_is_checked_before_anything_is_made(env):
    from typer.testing import CliRunner

    from agentmgr import cli

    runner = CliRunner()
    bad = runner.invoke(cli.app, ["new", "--name", "a b", "--permission-mode", "yolo", "--no-launch"])
    assert bad.exit_code == 2 and "acceptEdits" in bad.output
    assert db.list_workstreams(db.connect()) == []
    with pytest.raises(ws_mod.WorkstreamError, match="not one of"):
        ws_mod.new(launch=False, name="a b", launch_settings=db.Launch("yolo", {}, [], [], False, None, None, False))
    assert db.list_workstreams(db.connect()) == [] and not env.workstreams.exists()
    for mode in ws_mod.PERMISSION_MODES:
        made = runner.invoke(cli.app, ["new", "--name", f"mode {mode.lower()}", "--permission-mode", mode,
                                       "--no-launch", "--json"])
        assert made.exit_code == 0, made.output
        assert db.get_launch(db.connect(), json.loads(made.stdout)["key"]).permission_mode == mode


def test_launch_settings_are_shown_and_can_be_cleared(env):
    from typer.testing import CliRunner

    from agentmgr import cli

    launch = db.Launch("auto", {"AWS_PROFILE": "bot"}, ["Bash(rm *)"], ["Bash(gh pr merge *)"], False, None, None,
                       False)
    ws = ws_mod.new(launch=False, name="with launch", external_id="acme:l", launch_settings=launch)
    runner = CliRunner()
    found = json.loads(runner.invoke(cli.app, ["find", "--external-id", "acme:l", "--json"]).stdout)
    assert found["launch"] == {"permission_mode": "auto", "env": {"AWS_PROFILE": "bot"}, "deny_tools": ["Bash(rm *)"],
                               "ask_tools": ["Bash(gh pr merge *)"], "asks_until_takeover": False, "issue": None,
                               "away": False}
    settings = ws.path / ".claude" / "settings.json"
    assert "Bash(rm *)" in json.loads(settings.read_text())["permissions"]["deny"]
    assert json.loads(settings.read_text())["permissions"]["ask"] == ["Bash(gh pr merge *)"]

    cleared = runner.invoke(cli.app, ["set", ws.key, "--clear-launch"])
    assert cleared.exit_code == 0 and cleared.stdout == "WS-1: launch settings cleared\n"
    assert "bot" not in cleared.output
    assert db.get_launch(db.connect(), ws.key) == db.Launch.empty()
    assert "Bash(rm *)" not in json.loads(settings.read_text())["permissions"]["deny"]
    assert "--permission-mode" not in ws_mod.claude_command(ws, resume=True)
    found = json.loads(runner.invoke(cli.app, ["find", "--external-id", "acme:l", "--json"]).stdout)
    assert found["launch"] is None and found["external_ids"] == ["acme:l"]


def test_clear_launch_on_an_archived_workstream(env):
    ws = ws_mod.new(launch=False, name="with launch",
                    launch_settings=db.Launch("auto", {}, [], [], False, None, None, False))
    ws_mod.archive(ws.key)
    ws_mod.set_(ws.key, clear_launch=True)
    assert db.get_launch(db.connect(), ws.key) == db.Launch.empty()


def test_adopt_rejects_json_and_branches(env):
    from typer.testing import CliRunner

    from agentmgr import cli

    runner = CliRunner()
    as_json = runner.invoke(cli.app, ["new", "--name", "a b", "--repo", "web", "--adopt", "--yes", "--no-launch",
                                      "--json"])
    assert as_json.exit_code == 1 and "--json" in as_json.stderr
    at_branch = runner.invoke(cli.app, ["new", "--name", "a b", "--repo", "web@fix", "--adopt", "--yes"])
    assert at_branch.exit_code == 1 and "without @BRANCH" in at_branch.stderr
    assert db.list_workstreams(db.connect()) == []


def test_find_json_exits_2_when_describing_fails(env, monkeypatch):
    from typer.testing import CliRunner

    from agentmgr import cli

    ws_mod.new(launch=False, name="find me", external_id="acme:f")

    def broken(_ws):
        raise OSError("disk I/O error")

    monkeypatch.setattr(ws_mod, "describe_for_callers", broken)
    result = CliRunner().invoke(cli.app, ["find", "--external-id", "acme:f", "--json"])
    assert result.exit_code == 2 and "disk I/O error" in result.stderr and result.stdout == ""


def test_task_file_with_crlf_front_matter_is_not_framed_again(env, tmp_path):
    framed = tmp_path / "framed.md"
    framed.write_bytes(b"---\r\nkey: X\r\n---\r\nbody\r\n")
    ws = ws_mod.new(launch=False, name="crlf task", task_file=framed)
    assert (ws.path / "TASK.md").read_text().count("---") == 2
    assert ws_mod._task_file_text("---\r\nkey: X\r\n---\r\n", "WS-9", None, "n") == "---\r\nkey: X\r\n---\r\n"


def test_task_file_that_is_not_utf8_is_a_clean_error(env, tmp_path):
    from typer.testing import CliRunner

    from agentmgr import cli

    latin = tmp_path / "latin.md"
    latin.write_bytes("## Goal\ncafé\n".encode("latin-1"))
    result = CliRunner().invoke(cli.app, ["new", "--name", "bad bytes", "--task-file", str(latin), "--no-launch"])
    assert result.exit_code == 1 and "not UTF-8" in result.stderr
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert db.list_workstreams(db.connect()) == []


def test_existing_workstream_is_named_once(env):
    from typer.testing import CliRunner

    from agentmgr import cli

    args = ["new", "--name", "once only", "--external-id", "acme:o", "--no-launch"]
    runner = CliRunner()
    runner.invoke(cli.app, args)
    again = runner.invoke(cli.app, args)
    assert again.exit_code == 0
    assert again.stdout == "nothing created: WS-1 already holds external id 'acme:o'\n"


ASKS = ["Bash(gh pr merge *)", "Bash(* AWS_PROFILE=admin *)"]


def _until_takeover(name, task="eng-agent opened this workstream. Start now."):
    return ws_mod.new(launch=False, name=name, task=task,
                      launch_settings=db.Launch("auto", {"AWS_PROFILE": "bot"}, ["Bash(rm *)"], ASKS, True, None,
                                                None, False))


def _settings(ws) -> dict:
    return json.loads((ws.path / ".claude" / "settings.json").read_text())["permissions"]


TYPED = {"promptSource": "typed", "turnOrigin": "human", "origin": {"kind": "human"}}
SCHEDULED = {"isMeta": True, "promptSource": "system", "turnOrigin": "scheduled", "wakeupSource": "loop_wakeup"}
# as Claude Code 2.1.353 records them
TYPED_COMMAND = {"turnOrigin": "human", "origin": {"kind": "human"}}
SCHEDULED_COMMAND = {"turnOrigin": "scheduled", "wakeupSource": "schedule_wakeup"}
TASK_NOTIFICATION = {"promptSource": "system", "origin": {"kind": "task-notification"}}
PEER = {"isMeta": True, "promptSource": "system", "origin": {"kind": "peer"}}
COMMAND = ("<command-message>ship</command-message>\n<command-name>/ship</command-name>\n"
           "<command-args>now</command-args>")


def _transcript(ws) -> Path:
    return ws.path / "transcript.jsonl"


def _record(ws, entry: dict) -> None:
    with _transcript(ws).open("a") as f:
        f.write(json.dumps(entry) + "\n")


def _prompt(monkeypatch, capsys, ws, prompt, marks=TYPED, event="PostToolUse"):
    """A prompt as Claude Code 2.1.353 delivers it: `UserPromptSubmit` before the prompt is in the transcript (the
    same payload whoever sent it), then the prompt recorded with its marks, then the first tool call (or the end of
    the turn). Returns what the later hook printed."""
    from .test_guard_hooks import run_hook

    monkeypatch.setattr("agentmgr.notify.notify", lambda *a: None)
    base = {"session_id": ws.session_id, "cwd": ws.folder, "transcript_path": str(_transcript(ws))}
    assert run_hook(monkeypatch, capsys, "UserPromptSubmit", {**base, "prompt": prompt}) == ""
    _record(ws, {"type": "user", **marks, "message": {"role": "user", "content": prompt}})
    out = run_hook(monkeypatch, capsys, event, {**base, "tool_name": "Read", "tool_input": {}, "tool_response": {}})
    return json.loads(out) if out else {}


def test_asks_until_takeover_keeps_the_asks_through_the_start_prompt(env, monkeypatch, capsys):
    ws = _until_takeover("start prompt")
    assert _settings(ws)["ask"] == ASKS
    assert db.get_launch(db.connect(), ws.key).start_prompt == "eng-agent opened this workstream. Start now."
    out = _prompt(monkeypatch, capsys, ws, "eng-agent opened this workstream. Start now.")
    assert "additionalContext" not in json.dumps(out)
    assert _settings(ws)["ask"] == ASKS


def test_the_users_first_prompt_drops_the_asks_and_keeps_the_rest(env, monkeypatch, capsys):
    ws = _until_takeover("taken over")
    _prompt(monkeypatch, capsys, ws, "eng-agent opened this workstream. Start now.")
    out = _prompt(monkeypatch, capsys, ws, "ok")
    assert "user has joined this session" in out["hookSpecificOutput"]["additionalContext"]
    permissions = _settings(ws)
    assert "ask" not in permissions
    assert "Bash(rm *)" in permissions["deny"] and "EnterWorktree" in permissions["deny"]
    launch = db.get_launch(db.connect(), ws.key)
    assert launch == db.Launch("auto", {"AWS_PROFILE": "bot"}, ["Bash(rm *)"], [], False, None, None, False)
    assert ws_mod.claude_command(ws, resume=True)[ws_mod.claude_command(ws, resume=True).index("--permission-mode")
                                                  + 1] == "auto"
    ws_mod.regenerate(db.connect(), ws)
    assert "ask" not in _settings(ws)  # gone for good, not only until the files are written again
    assert _prompt(monkeypatch, capsys, ws, "next") == {}  # nothing more to drop or say


def test_task_file_start_prompt_is_not_a_takeover(env, monkeypatch, capsys, tmp_path):
    brief = tmp_path / "brief.md"
    brief.write_text("## Goal\nfix it\n")
    ws = ws_mod.new(launch=False, name="task file", task_file=brief,
                    launch_settings=db.Launch("auto", {}, [], ASKS, True, None, None, False))
    _prompt(monkeypatch, capsys, ws, ws_mod.TASK_FILE_PROMPT)
    assert _settings(ws)["ask"] == ASKS


def test_without_the_option_asks_stay_after_the_user_prompts(env, monkeypatch, capsys):
    ws = ws_mod.new(launch=False, name="asks stay", task="start",
                    launch_settings=db.Launch("auto", {}, [], ASKS, False, None, None, False))
    assert _prompt(monkeypatch, capsys, ws, "ok") == {}
    assert _settings(ws)["ask"] == ASKS
    assert db.get_launch(db.connect(), ws.key).ask_tools == ASKS


def test_asks_until_takeover_needs_ask_tools(env):
    from typer.testing import CliRunner

    from agentmgr import cli

    bad = CliRunner().invoke(cli.app, ["new", "--name", "no asks", "--asks-until-takeover", "--no-launch"])
    assert bad.exit_code != 0 and "--asks-until-takeover needs at least one --ask-tool" in bad.output
    with pytest.raises(ws_mod.WorkstreamError):
        ws_mod.new(launch=False, name="no asks", launch_settings=db.Launch("auto", {}, [], [], True, None, None, False))


def test_asks_until_takeover_option_is_stored_and_shown(env):
    from typer.testing import CliRunner

    from agentmgr import cli

    made = CliRunner().invoke(cli.app, ["new", "--name", "until takeover", "--ask-tool", "Bash(gh pr merge *)",
                                        "--asks-until-takeover", "--task", "go", "--external-id", "acme:t",
                                        "--no-launch", "--json"])
    assert made.exit_code == 0, made.output
    launch = db.get_launch(db.connect(), json.loads(made.stdout)["key"])
    assert launch.asks_until_takeover and launch.start_prompt == "go"
    found = json.loads(CliRunner().invoke(cli.app, ["find", "--external-id", "acme:t", "--json"]).stdout)
    assert found["launch"]["asks_until_takeover"] is True and "start_prompt" not in found["launch"]


def test_launch_stored_before_takeover_reads_as_asks_that_stay():
    stored = '{"permission_mode": "auto", "env": {}, "deny_tools": [], "ask_tools": ["Bash(y)"]}'
    assert db.Launch.from_json(stored) == db.Launch("auto", {}, [], ["Bash(y)"], False, None, None, False)


def test_a_failed_takeover_is_tried_again_on_the_next_prompt(env, monkeypatch, capsys):
    ws = _until_takeover("retried")
    real = ws_mod.regenerate

    def broken(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(ws_mod, "regenerate", broken)
    assert _prompt(monkeypatch, capsys, ws, "ok") == {}
    assert _settings(ws)["ask"] == ASKS
    assert db.get_launch(db.connect(), ws.key).asks_until_takeover
    monkeypatch.setattr(ws_mod, "regenerate", real)
    out = _prompt(monkeypatch, capsys, ws, "ok again")
    assert "user has joined this session" in out["hookSpecificOutput"]["additionalContext"]
    assert "ask" not in _settings(ws)


def test_plugin_output_during_takeover_stays_off_the_hook_output(env, monkeypatch, capsys):
    ws = _until_takeover("noisy plugin")
    real = ws_mod.regenerate

    def noisy(*a, **k):
        print("plugin noise")
        return real(*a, **k)

    monkeypatch.setattr(ws_mod, "regenerate", noisy)
    out = _prompt(monkeypatch, capsys, ws, "ok")  # json.loads fails if the noise reached stdout
    assert "user has joined this session" in out["hookSpecificOutput"]["additionalContext"]


def test_a_background_task_reporting_back_is_not_a_takeover(env, monkeypatch, capsys):
    ws = _until_takeover("unattended")
    _prompt(monkeypatch, capsys, ws, "eng-agent opened this workstream. Start now.")
    notice = "<task-notification> <task-id>b7de</task-id> <status>completed</status></task-notification>"
    assert _prompt(monkeypatch, capsys, ws, notice, marks=TASK_NOTIFICATION) == {}
    assert _prompt(monkeypatch, capsys, ws, "from another session", marks=PEER) == {}
    assert _prompt(monkeypatch, capsys, ws, notice) == {}  # tag-wrapped text never counts, however it is marked
    assert _settings(ws)["ask"] == ASKS
    assert db.get_launch(db.connect(), ws.key).asks_until_takeover
    pasted = '<pasted_content id="a1">\nTraceback\n</pasted_content id="a1">\nwhy?'
    out = _prompt(monkeypatch, capsys, ws, pasted)  # a paste the user sends is their message
    assert "user has joined this session" in out["hookSpecificOutput"]["additionalContext"]
    assert "ask" not in _settings(ws)


def test_a_scheduled_prompt_is_not_a_takeover(env, monkeypatch, capsys):
    ws = _until_takeover("scheduled")
    assert _prompt(monkeypatch, capsys, ws, "check the build", marks=SCHEDULED) == {}
    assert _settings(ws)["ask"] == ASKS
    out = _prompt(monkeypatch, capsys, ws, "check the build")  # the same words, typed
    assert "user has joined this session" in out["hookSpecificOutput"]["additionalContext"]


def test_a_typed_slash_command_is_a_takeover_and_a_scheduled_one_is_not(env, monkeypatch, capsys):
    ws = _until_takeover("slash")
    assert _prompt(monkeypatch, capsys, ws, COMMAND, marks=SCHEDULED_COMMAND) == {}
    _record(ws, {"type": "user", "isMeta": True, "message": {"role": "user", "content": "the command's text"}})
    assert _prompt(monkeypatch, capsys, ws, "noted", marks={}) == {}  # an unmarked entry isn't a prompt
    assert _settings(ws)["ask"] == ASKS
    out = _prompt(monkeypatch, capsys, ws, COMMAND, marks=TYPED_COMMAND)
    assert "user has joined this session" in out["hookSpecificOutput"]["additionalContext"]
    assert hooks._prompt_text({"message": {"content": COMMAND}}) == "/ship now"


def test_odd_transcript_lines_are_skipped(env, tmp_path):
    transcript = tmp_path / "t.jsonl"
    typed = json.dumps({"type": "user", **TYPED, "message": {"content": "go"}})
    transcript.write_text("\n".join([typed, '["promptSource"]', '{"promptSource": "x"', "x" * 5_000_000]))
    started = time.monotonic()
    assert hooks.latest_prompt_entry(transcript)["message"]["content"] == "go"
    assert time.monotonic() - started < 2  # one long line is joined once, not once per block
    transcript.write_bytes(b"\xff\xfe" + typed.encode())
    assert hooks.latest_prompt_entry(transcript) is None


def test_a_prompt_without_marks_is_not_a_takeover(env, monkeypatch, capsys):
    ws = _until_takeover("old claude")
    assert _prompt(monkeypatch, capsys, ws, "ok", marks={"promptSource": "typed"}) == {}  # no origin: can't tell
    assert _prompt(monkeypatch, capsys, ws, "ok", marks={**TYPED, "isMeta": True}) == {}
    assert _prompt(monkeypatch, capsys, ws, "ok", marks={}) == {}
    assert _settings(ws)["ask"] == ASKS


def test_takeover_at_the_end_of_a_turn_without_tools(env, monkeypatch, capsys):
    ws = _until_takeover("no tools")
    assert _prompt(monkeypatch, capsys, ws, "hi", event="Stop") == {}  # nobody left to tell
    assert "ask" not in _settings(ws)


def test_tool_results_after_the_prompt_dont_hide_it(env, monkeypatch, capsys):
    ws = _until_takeover("long turn")
    _record(ws, {"type": "user", **TYPED, "message": {"role": "user", "content": "go"}})
    for _ in range(300):  # past the first block read from the end
        _record(ws, {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "content": "x" * 500}]}})
        _record(ws, {"type": "assistant", "message": {"role": "assistant", "content": "promptSource " * 20}})
    entry = hooks.latest_prompt_entry(_transcript(ws))
    assert entry is not None and entry["message"]["content"] == "go"
    assert hooks.latest_prompt_entry(ws.path / "missing.jsonl") is None


def test_a_broken_launch_row_never_breaks_the_prompt(env, monkeypatch, capsys):
    ws = _until_takeover("broken row")
    db.connect().execute("UPDATE ws_extra SET launch = '{not json' WHERE ws_key = ?", (ws.key,))
    assert _prompt(monkeypatch, capsys, ws, "ok") == {}

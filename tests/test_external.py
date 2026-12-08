import time

import pytest

from agentmgr import db
from agentmgr import workstream as ws_mod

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

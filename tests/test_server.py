import io
import json
import subprocess

import pytest

from agentmgr import db, inbox_github, server, tmux, view
from agentmgr import workstream as ws_mod


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr("agentmgr.gh.available", lambda: False)
    monkeypatch.setattr("agentmgr.fetcher.fetch_stale", lambda *a, **k: {})


def ask(srv, method, **params):
    out = srv.out
    out.seek(0)
    out.truncate()
    srv.call(json.dumps({"id": 7, "method": method, "params": params}))
    [reply] = [json.loads(line) for line in out.getvalue().splitlines()]
    assert reply["id"] == 7
    return reply


def test_state_lists_workstreams_with_their_repos(env):
    ws = ws_mod.new(launch=False, ticket="PROJ-1", name="dark mode", repo_queries=["web"])
    gone = ws_mod.new(launch=False, name="old work")
    ws_mod.archive(gone.key)
    (ws.path / "acme-web" / "new.txt").write_text("x\n")

    data = server.state({})
    [row] = data["workstreams"]
    assert (row["key"], row["label"], row["status"], row["intake"]) == ("PROJ-1", "PROJ-1 dark mode", "stopped", True)
    [repo] = row["repos"]
    assert (repo["repo"], repo["branch"], repo["state"], repo["tone"]) == (
        "acme-web", "proj-1-dark-mode", "✎ 1 uncommitted", "yellow")
    assert [r["key"] for r in data["archived"]] == [gone.key]
    assert data["origin"] == {"repos": 1, "checked_at": None}


def test_requests_go_through_the_workstream_service(env):
    srv = server.Server(io.StringIO())
    ws = ws_mod.new(launch=False, name="ship it", repo_queries=["web"])
    wt = ws.path / "acme-web"

    assert "acme-ml-pipeline" in ask(srv, "repos")["result"]["repos"]
    added = ask(srv, "add_repo", key=ws.key, repo="ml pipeline")["result"]
    assert (added["repo"], added["branch"], added["created_branch"]) == ("acme-ml-pipeline", "ws-1-ship-it", True)
    assert (ws.path / "acme-ml-pipeline").is_dir()

    (wt / "wip.txt").write_text("wip\n")
    diff = ask(srv, "diff", key=ws.key)["result"]
    assert [(r["repo"], [f["path"] for f in r["files"]]) for r in diff["repos"]] == [
        ("acme-web", ["wip.txt"]), ("acme-ml-pipeline", [])]
    again = ask(srv, "diff", key=ws.key, since=diff["digest"])["result"]
    assert again["unchanged"] and again["repos"] == []
    (wt / "wip.txt").write_text("wip, more\n")
    assert not ask(srv, "diff", key=ws.key, since=diff["digest"])["result"].get("unchanged")

    report = ask(srv, "archive_report", key=ws.key)["result"]
    assert report["blocked"] and report["repos"][0]["blockers"] == ["1 uncommitted change(s)"]
    assert "refusing to archive" in ask(srv, "archive", key=ws.key)["error"]  # same guard as the CLI
    assert wt.exists()

    (wt / "wip.txt").unlink()
    assert ask(srv, "archive", key=ws.key)["result"]["log"][-1].startswith(f"{ws.key} archived")
    assert not wt.exists() and db.get_workstream(db.connect(), ws.key).status == db.ARCHIVED
    assert "error" in ask(srv, "diff", key=ws.key)
    assert ask(srv, "unarchive", key=ws.key)["result"]["log"]
    assert wt.exists()
    assert ask(srv, "nope")["error"] == "LookupError: unknown method 'nope'"


def test_serve_answers_each_line_and_pushes_state(env):
    ws_mod.new(launch=False, name="one")
    out = io.StringIO()
    srv = server.Server(out)
    srv.serve(io.StringIO('{"id": 1, "method": "state"}\n\n{"id": 2, "method": "repos"}\n'))
    msgs = [json.loads(line) for line in out.getvalue().splitlines()]
    replies = {m["id"]: m for m in msgs if "id" in m}
    assert set(replies) == {1, 2}
    assert [w["key"] for w in replies[1]["result"]["workstreams"]] == ["WS-1"]


def test_serve_starts_when_repointing_hooks_raises(env, monkeypatch, capsys):
    def boom():
        raise AttributeError("a plugin returned the wrong thing")

    monkeypatch.setattr(ws_mod, "repoint_hooks", boom)
    out = io.StringIO()
    server.Server(out).serve(io.StringIO('{"id": 1, "method": "repos"}\n'))
    assert [json.loads(line)["id"] for line in out.getvalue().splitlines() if '"id"' in line] == [1]
    assert "AttributeError: a plugin returned the wrong thing" in capsys.readouterr().err


@pytest.mark.skipif(not tmux.available(), reason="needs tmux")
def test_app_views_share_the_session_and_go_with_it(env):
    try:
        tmux.new_session("WS-1", env.root, ["sleep", "600"])
        view = tmux.ensure_view("WS-1")
        assert view == "WS-1_app" and tmux.ensure_view("WS-1") == view
        assert tmux.session_option(view, "status") == "off"
        pane = tmux.run("display-message", "-p", "-t", "=WS-1:", "#{pane_id}").stdout
        assert tmux.run("display-message", "-p", "-t", "=WS-1_app:", "#{pane_id}").stdout == pane  # same Claude
        tmux.set_window_option("WS-1", "@wm_prompt", "fix the tests")  # the prompt bar shows in both
        assert tmux.run("display-message", "-p", "-t", "=WS-1_app:", "#{@wm_prompt}").stdout.strip() == "fix the tests"
        argv = tmux.attach_command(view)
        assert argv[-2:] == ["-t", "=WS-1_app"] and "-u" in argv

        assert not tmux.watched("WS-1")
        tmux.run("rename-session", "-t", "=WS-1_app", "renamed")  # C-b $ in the app
        tmux.kill_session("WS-1")
        assert not tmux.sessions() & {"WS-1", "WS-1_app", "renamed"}  # the whole group goes

        tmux.new_session("WS-2", env.root, ["sleep", "600"])
        tmux.ensure_view("WS-2")
        tmux.run("kill-session", "-t", "=WS-2")  # as an older wm would: the view keeps the window alive
        assert "WS-2_app" in tmux.sessions()
        tmux.prune_views()
        assert "WS-2_app" not in tmux.sessions()

        tmux.new_session("WS-3", env.root, ["sleep", "600"])
        tmux.ensure_view("WS-3")
        tmux.run("kill-session", "-t", "=WS-3")
        tmux.new_session("WS-3", env.root, ["sleep", "600"])  # started again before the stale view was pruned
        tmux.ensure_view("WS-3")
        pane = tmux.run("display-message", "-p", "-t", "=WS-3:", "#{pane_id}").stdout
        assert tmux.run("display-message", "-p", "-t", "=WS-3_app:", "#{pane_id}").stdout == pane
    finally:
        tmux.run("kill-server", check=False)


@pytest.mark.skipif(not tmux.available(), reason="needs tmux")
def test_a_server_started_by_an_older_wm_gets_the_app_aware_bindings(env):
    from agentmgr.config import get_config

    socket = get_config().tmux_socket
    try:  # started without wm's config, as by a wm from before the app
        subprocess.run(["tmux", "-L", socket, "-f", "/dev/null", "new-session", "-d", "-s", "WS-1", "sleep 600"],
                       check=True)
        tmux.reload_conf()
        [h] = [line for line in tmux.run("list-keys", "-T", "prefix").stdout.splitlines() if line.split()[3] == "h"]
        assert "*_app" in h and "switch-client" in h
    finally:
        tmux.run("kill-server", check=False)


def test_attach_refuses_a_stopped_session(env):
    srv = server.Server(io.StringIO())
    ws = ws_mod.new(launch=False, name="not running")
    assert "is stopped" in ask(srv, "attach", key=ws.key)["error"]
    assert ask(srv, "switch", key=ws.key, pid=1)["result"] == {"switched": False}


@pytest.mark.skipif(not tmux.available(), reason="needs tmux")
def test_the_app_counts_as_watching_only_while_in_front(env, monkeypatch):
    try:
        tmux.new_session("WS-1", env.root, ["sleep", "600"])
        view = tmux.ensure_view("WS-1")
        monkeypatch.setattr(tmux, "client_sessions", lambda: {4242: view})  # the app's client shows WS-1
        srv = server.Server(io.StringIO())
        ask(srv, "focus", active=True)
        assert tmux.watched("WS-1")
        ask(srv, "focus", active=False)
        assert not tmux.watched("WS-1")
        monkeypatch.setattr(tmux, "client_sessions", lambda: {4242: view, 4343: "WS-1"})  # and a terminal does
        assert tmux.watched("WS-1")
    finally:
        tmux.run("kill-server", check=False)


def test_changes_to_one_workstream_wait_for_each_other(env, monkeypatch):
    import threading
    import time

    srv = server.Server(io.StringIO())
    ws = ws_mod.new(launch=False, name="one change only", repo_queries=["web"])
    order = []
    archiving = threading.Event()

    def slow_archive(key, force=False):
        order.append("archive starts")
        archiving.set()
        time.sleep(0.5)
        order.append("archive ends")
        return ["archived"]

    def add_repo(*args, **kwargs):
        order.append("add repo")
        raise ws_mod.WorkstreamError("archived")

    monkeypatch.setattr(ws_mod, "archive", slow_archive)
    monkeypatch.setattr(ws_mod, "add_repo", add_repo)
    first = threading.Thread(target=srv.call, args=(json.dumps({"id": 1, "method": "archive",
                                                                "params": {"key": ws.key}}),))
    first.start()
    assert archiving.wait(10)
    srv.call(json.dumps({"id": 2, "method": "add_repo", "params": {"key": ws.key, "repo": "ml"}}))
    first.join()
    assert order == ["archive starts", "archive ends", "add repo"]


def test_the_example_is_made_once_and_ready_to_archive(env):
    srv = server.Server(io.StringIO())
    assert ask(srv, "create_example")["result"] == {"key": "EXAMPLE-1"}
    assert ask(srv, "create_example")["result"] == {"key": None}
    [row] = server.state({})["workstreams"]
    assert (row["label"], row["ready_to_archive"], row["status_text"]) == (
        "EXAMPLE-1 archive me", True, "example · ready to archive")
    assert ask(srv, "archive_report", key="EXAMPLE-1")["result"]["blocked"] is False
    ask(srv, "archive", key="EXAMPLE-1")
    assert ask(srv, "create_example")["result"] == {"key": None}  # archived still counts: not made again
    assert [r["key"] for r in server.state({})["archived"]] == ["EXAMPLE-1"]


def test_ready_to_archive_once_merged_with_green_or_no_ci_on_base():
    ws = db.Workstream("PROJ-1", "PROJ-1", "x", "s", "/w", db.YOUR_TURN, None, 0, 0, None)
    link = db.RepoLink("PROJ-1", "r", "/r", "/w/r", "proj-1-x", "origin/main", True, 0)

    def ready(base_ci, merged=True):
        row = view.Row(ws, db.YOUR_TURN, "your turn", False, [view.RepoRow(link, "✓ merged", "PR #1 merged", None,
                                                                          merged, base_ci)])
        return server._row(row, False, None, [])["ready_to_archive"]

    assert ready("pass") and ready(None)
    assert not ready("fail") and not ready("pending") and not ready("n/a") and not ready("pass", merged=False)


def test_only_requests_that_change_something_push_the_state(env, monkeypatch):
    monkeypatch.setattr(tmux, "set_app_active", lambda active: None)
    srv = server.Server(io.StringIO())
    ws = ws_mod.new(launch=False, name="quiet", repo_queries=["web"])
    for method, params in (("state", {}), ("repos", {}), ("diff", {"key": ws.key}), ("setup", {}),
                           ("archive_report", {"key": ws.key}), ("rebase_plan", {"key": ws.key}),
                           ("focus", {"active": False})):
        ask(srv, method, **params)
        assert not srv.wake.is_set(), method  # the app asks for a diff every 3s: that mustn't rerun the state loop
    assert not srv.app_active
    ask(srv, "focus", active=True)  # back in front: catch up at once
    assert srv.app_active and srv.wake.is_set()
    srv.wake.clear()
    ask(srv, "archive", key=ws.key)
    assert srv.wake.is_set()


def test_the_state_loop_reads_git_less_often_in_the_background(env, monkeypatch):
    ages = []
    monkeypatch.setattr(server, "state", lambda colors, git_max_age=0: ages.append(git_max_age) or {"push": len(ages)})
    srv = server.Server(io.StringIO())
    srv.push_state()
    srv.app_active = False
    srv.push_state()
    ask(srv, "refresh")  # the refresh button: every repo is read again
    srv.push_state()
    srv.push_state()
    assert ages == [view.GIT_MAX_AGE, server.BACKGROUND_GIT_MAX_AGE, 0, server.BACKGROUND_GIT_MAX_AGE]


@pytest.mark.skipif(not tmux.available(), reason="needs tmux")
def test_a_waiting_session_counts_as_unseen_until_someone_looks_at_it(env, monkeypatch):
    ws = ws_mod.new(launch=False, name="badge")
    conn = db.connect()
    try:
        tmux.new_session(ws.key, env.root, ["sleep", "600"])
        view_ = tmux.ensure_view(ws.key)
        db.set_status(conn, ws.key, db.YOUR_TURN)
        unseen = lambda: server.state({})["workstreams"][0]["unseen"]  # noqa: E731
        monkeypatch.setattr(tmux, "client_sessions", lambda: {})
        assert unseen()
        srv = server.Server(io.StringIO())
        monkeypatch.setattr(tmux, "client_sessions", lambda: {4242: view_})  # the app shows it, but from behind
        ask(srv, "focus", active=False)
        assert unseen()
        ask(srv, "focus", active=True)  # now in front
        assert not unseen()
        monkeypatch.setattr(tmux, "client_sessions", lambda: {})  # looked at, then moved on: still seen
        assert not unseen()
        db.set_status(conn, ws.key, db.WORKING)
        assert not unseen()  # working: not waiting on you
        db.set_status(conn, ws.key, db.YOUR_TURN)  # Claude's next turn ends
        assert unseen()
        monkeypatch.setattr(tmux, "client_sessions", lambda: {4343: ws.key})  # a terminal shows it
        assert not unseen()
        monkeypatch.setattr(tmux, "client_sessions", lambda: {})
        db.set_status(conn, ws.key, db.NEEDS_YOU, "Claude needs permission to use Bash")  # a new question
        assert unseen()
    finally:
        tmux.run("kill-server", check=False)


def test_a_terminal_showing_the_session_marks_it_seen_at_once(env, capsys):
    """tmux draws `wm status-line --left` every 2s for each terminal showing a session: a short look counts, even
    when the app's state loop is slow (in the background) or the app is closed."""
    from agentmgr import cli

    ws = ws_mod.new(launch=False, name="glance")
    conn = db.connect()
    db.set_status(conn, ws.key, db.YOUR_TURN)
    assert db.unseen(conn, db.get_workstream(conn, ws.key))
    cli.status_line(left=ws.key, right=False, title=None)
    assert ws.label in capsys.readouterr().out
    assert not db.unseen(conn, db.get_workstream(conn, ws.key))
    db.set_status(conn, ws.key, db.WORKING)
    assert not db.unseen(conn, db.get_workstream(conn, ws.key))  # not waiting


def test_save_github_inbox_round_trip(env):
    srv = server.Server(io.StringIO())
    out = srv.rpc_save_github_inbox(True, "ws-alice")
    assert out["github_inbox"]["enabled"] is True
    assert out["github_inbox"]["label"] == "ws-alice"
    with pytest.raises(server.EXPECTED):
        srv.rpc_save_github_inbox(True, "")
    assert srv.rpc_save_github_inbox(False, "")["github_inbox"]["enabled"] is False


def test_save_github_inbox_error_reaches_the_app_as_plain_text(env):
    srv = server.Server(io.StringIO())
    srv.call(json.dumps({"id": 7, "method": "save_github_inbox", "params": {"enabled": True, "label": "a,b"}}))
    reply = json.loads(srv.out.getvalue().splitlines()[-1])
    assert reply == {"id": 7, "error": "label must not contain a comma or newline"}


def test_suggest_label_caches_only_a_success(env, monkeypatch):
    srv = server.Server(io.StringIO())
    assert srv.rpc_inbox_suggest_label() == {"label": None}  # gh is stubbed to fail
    assert server._login is None
    monkeypatch.setattr("agentmgr.inbox_github.gh", lambda args: inbox_github.GhResult(0, "Alice\n", ""))
    assert srv.rpc_inbox_suggest_label() == {"label": "ws-alice"}
    monkeypatch.setattr("agentmgr.inbox_github.gh", lambda args: pytest.fail("looked up twice"))
    assert srv.rpc_inbox_suggest_label() == {"label": "ws-alice"}


def test_suggest_label_looks_the_login_up_again_after_a_while(env, monkeypatch):
    srv = server.Server(io.StringIO())
    now = [1000.0]
    monkeypatch.setattr(server.time, "monotonic", lambda: now[0])
    monkeypatch.setattr("agentmgr.inbox_github.gh", lambda args: inbox_github.GhResult(0, "alice\n", ""))
    assert srv.rpc_inbox_suggest_label() == {"label": "ws-alice"}
    monkeypatch.setattr("agentmgr.inbox_github.gh", lambda args: inbox_github.GhResult(0, "bob\n", ""))
    now[0] += server.LOGIN_TTL - 1
    assert srv.rpc_inbox_suggest_label() == {"label": "ws-alice"}
    now[0] += 2
    assert srv.rpc_inbox_suggest_label() == {"label": "ws-bob"}


def test_setup_does_not_call_gh(env, monkeypatch):
    monkeypatch.setattr("agentmgr.inbox_github.gh", lambda args: pytest.fail("setup called gh"))
    assert "suggested_label" not in server.setup()["github_inbox"]


def test_inbox_notices_once(env, monkeypatch):
    from agentmgr import config, inbox

    config.save_github_inbox(True, "ws-alice")
    srv = server.Server(io.StringIO())
    failed = inbox.Outcome("https://github.com/acme/web/issues/3", "failed", None, None, "could not start")
    monkeypatch.setattr(inbox_github, "check", lambda settings: [failed])
    assert srv.inbox_pass() == config.load_github_inbox()[0].interval_seconds
    srv.inbox_pass()
    notices = [json.loads(line) for line in srv.out.getvalue().splitlines()]
    assert [(n["data"]["level"], n["data"]["message"]) for n in notices] == [
        ("warning", "https://github.com/acme/web/issues/3: could not start")]


def test_inbox_pass_when_off_does_not_check(env, monkeypatch):
    monkeypatch.setattr(inbox_github, "check", lambda settings: pytest.fail("checked while off"))
    assert server.Server(io.StringIO()).inbox_pass() == server.INBOX_IDLE_SECONDS


def test_inbox_check_reports_problems_as_notices_once(env, monkeypatch):
    from agentmgr import config, inbox

    config.save_github_inbox(True, "ws-alice")
    srv = server.Server(io.StringIO())
    ignored = inbox.Outcome("https://github.com/acme/web/issues/4", "ignored", None, None, "labelled by bob")
    monkeypatch.setattr(inbox_github, "check", lambda settings: [ignored])
    assert srv.rpc_inbox_check()["outcomes"][0]["kind"] == "ignored"
    srv.inbox_pass()  # the timer saw the same problem: no second notice

    def fail(settings):
        raise inbox_github.GhError("gh is not logged in")

    monkeypatch.setattr(inbox_github, "check", fail)
    assert srv.rpc_inbox_check() == {"outcomes": []}
    srv.rpc_inbox_check()
    notices = [json.loads(line) for line in srv.out.getvalue().splitlines()]
    assert [n["data"]["message"] for n in notices] == [
        "https://github.com/acme/web/issues/4: labelled by bob", "GitHub inbox: gh is not logged in"]

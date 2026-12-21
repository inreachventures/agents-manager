import subprocess

import pytest

from agentmgr import db, inbox, workstream
from agentmgr.config import GithubInbox


def _settings(**kw):
    base = dict(enabled=True, label="ws-alice", env={"A": "1"}, interval_seconds=60)
    return GithubInbox(**{**base, **kw})


def _item(repo="acme-web", number=3, title="Fix the login redirect loop", body="Steps:\n\n1. log in"):
    return inbox.Item(external_id=f"github:acme/web#{number}", issue=f"acme/web#{number}", repo=repo, title=title,
                      body=body, url=f"https://github.com/acme/web/issues/{number}", number=number)


def test_name_from_title():
    assert inbox.name_from_title("Fix the login redirect loop", 1) == "fix the login"
    assert inbox.name_from_title("Dark-mode: toggle!", 1) == "dark mode toggle"
    assert inbox.name_from_title("🚀", 9) == "issue 9"


def test_task_markdown_quotes_the_body():
    text = inbox.task_markdown(_item(body="line one\n\nline two"))
    assert "> line one\n>\n> line two" in text
    assert "https://github.com/acme/web/issues/3" in text
    assert "comments on the issue are other people's" in text
    assert "`wm comment <this workstream's key> --body-file <file>`" in text
    assert text.startswith("## While the user is away\n")
    assert "## Goal\nFix the login redirect loop" in text
    assert "- [ ] Replace this with real criteria before changing code." in text
    assert not text.startswith("---")


def test_start_creates_a_manual_mode_workstream(env):
    outcome = inbox.start(_item(), _settings(), launch=False)
    assert outcome.kind == "created" and outcome.name == "fix the login"
    conn = db.connect()
    launch = db.get_launch(conn, outcome.key)
    assert launch == db.Launch("manual", {"A": "1"}, [], [], False, None, "acme/web#3")
    assert db.find_by_external_id(conn, "github:acme/web#3").key == outcome.key
    ws = db.get_workstream(conn, outcome.key)
    assert "## Intake" not in (ws.path / "CLAUDE.md").read_text()
    assert "Fix the login redirect loop" in (ws.path / "TASK.md").read_text()


def test_start_twice_is_existing(env):
    first = inbox.start(_item(), _settings(), launch=False)
    second = inbox.start(_item(), _settings(), launch=False)
    assert second.kind == "existing" and second.key == first.key
    assert len(db.list_workstreams(db.connect())) == 1


def test_start_unknown_repo_fails(env):
    outcome = inbox.start(_item(repo="nope"), _settings(), launch=False)
    assert outcome.kind == "failed" and outcome.key is None and outcome.detail
    assert db.list_workstreams(db.connect()) == []


def _fake_gh(monkeypatch, returncode=0):
    calls = []

    def run(args, stdin=None):
        calls.append((args, stdin))
        return subprocess.CompletedProcess(args, returncode, stdout="https://github.com/acme/web/issues/3#c1\n",
                                           stderr="boom")
    monkeypatch.setattr("agentmgr.gh.run", run)
    return calls


def _from_issue(issue="acme/web#3"):
    ws = workstream.new(launch=False, name="x")
    db.set_launch(db.connect(), ws.key, db.Launch("manual", {}, [], [], False, None, issue))
    return ws


def test_comment_posts_to_the_issue_in_the_launch_settings(env, monkeypatch):
    calls = _fake_gh(monkeypatch)
    ws = _from_issue()
    db.add_external_id(db.connect(), ws.key, "github:other/repo#9")  # `wm set --external-id` can't redirect it
    assert workstream.comment(ws.key, "half done") == "https://github.com/acme/web/issues/3#c1"
    assert calls == [(["issue", "comment", "3", "--repo", "acme/web", "--body-file", "-"], "half done")]


def test_comment_needs_a_workstream_started_from_an_issue(env, monkeypatch):
    calls = _fake_gh(monkeypatch)
    ws = workstream.new(launch=False, name="x")
    db.add_external_id(db.connect(), ws.key, "github:acme/web#3")
    with pytest.raises(workstream.WorkstreamError, match="was not started from a GitHub issue"):
        workstream.comment(ws.key, "hi")
    assert calls == []


def test_comment_reports_a_gh_failure(env, monkeypatch):
    _fake_gh(monkeypatch, returncode=1)
    ws = _from_issue()
    with pytest.raises(workstream.WorkstreamError, match="boom"):
        workstream.comment(ws.key, "hi")


def test_comment_command_takes_exactly_one_body(env, monkeypatch, tmp_path):
    from typer.testing import CliRunner

    from agentmgr import cli

    calls = _fake_gh(monkeypatch)
    ws = _from_issue()
    run = CliRunner().invoke
    assert run(cli.app, ["comment", ws.key]).exit_code != 0
    note = tmp_path / "n.md"
    note.write_text("from file")
    assert run(cli.app, ["comment", ws.key, "--body", "x", "--body-file", str(note)]).exit_code != 0
    assert calls == []
    assert run(cli.app, ["comment", ws.key, "--body", "inline"]).exit_code == 0
    assert run(cli.app, ["comment", ws.key, "--body-file", str(note)]).exit_code == 0
    assert [c[1] for c in calls] == ["inline", "from file"]


def _allowed(ws):
    cmd = workstream.claude_command(ws, resume=False)
    return cmd[cmd.index("--allowedTools") + 1].split(","), cmd


def test_an_inbox_session_starts_in_manual_mode_with_edits_and_comments_allowed(env):
    outcome = inbox.start(_item(), _settings(), launch=False)
    ws = db.get_workstream(db.connect(), outcome.key)
    allowed, cmd = _allowed(ws)
    assert cmd[cmd.index("--permission-mode") + 1] == "manual"
    assert f"Bash(wm comment {ws.key} *)" in allowed
    assert "Edit(./acme-web/**)" in allowed
    assert {"Bash(git -C acme-web status)", "Bash(git -C acme-web diff *)"} <= set(allowed)
    assert not any("commit" in a or "push" in a for a in allowed)
    workstream.add_repo(ws.key, "release-tools")  # a repo added later is editable too
    assert "Edit(./release-tools/**)" in _allowed(ws)[0]


def test_other_sessions_get_neither(env):
    ws = workstream.new(launch=False, name="x", repo_queries=["acme-web"])
    db.set_launch(db.connect(), ws.key, db.Launch("auto", {}, [], ["mcp__*"], True, None, None))
    allowed, _ = _allowed(ws)
    assert not any("wm comment" in a or "acme-web" in a for a in allowed)

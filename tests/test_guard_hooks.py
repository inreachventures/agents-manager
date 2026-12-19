import io
import json
import subprocess
from pathlib import Path

import pytest

from agentmgr import db, guard, hooks
from agentmgr import workstream as ws_mod

from .conftest import sh


@pytest.fixture
def ctx(tmp_path):
    folder = tmp_path / "workstreams" / "WS-1"
    return guard.Context(ws_key="WS-1", folder=folder, cwd=folder, code_roots=[tmp_path / "code"],
                         branches={"acme-web": "ws-1-x"})


def test_file_tools(ctx, tmp_path):
    ok = guard.check_file_tool("Edit", {"file_path": str(ctx.folder / "acme-web/a.py")}, ctx)
    assert ok is None
    assert guard.check_file_tool("Write", {"file_path": "TASK.md"}, ctx) is None
    assert "outside" in guard.check_file_tool("Edit", {"file_path": str(tmp_path / "code/acme-web/a.py")}, ctx)
    assert "outside" in guard.check_file_tool("Write", {"file_path": "../../x"}, ctx)
    assert "generated" in guard.check_file_tool("Edit", {"file_path": "CLAUDE.md"}, ctx)


def test_shared_memory_and_scratchpad_are_writable(ctx, tmp_path):
    memory, scratch = tmp_path / "home" / "memory", tmp_path / "scratch"
    ctx.writable = [memory, scratch]
    assert guard.check_file_tool("Write", {"file_path": str(memory / "MEMORY.md")}, ctx) is None
    assert guard.check_file_tool("Write", {"file_path": str(scratch / "s1" / "scratchpad" / "x.py")}, ctx) is None
    assert "outside" in guard.check_file_tool("Write", {"file_path": str(memory / ".." / "config.toml")}, ctx)
    memory.mkdir(parents=True)
    (memory / "code").symlink_to(tmp_path / "code")
    assert "outside" in guard.check_file_tool("Edit", {"file_path": str(memory / "code" / "a.py")}, ctx)


@pytest.mark.parametrize("cmd", [
    "git worktree add ../x",
    "cd acme-web && git switch main",
    "cd acme-web && git checkout main",
    "git -C acme-web checkout -b other",
    "cd ~/code/foo",
    "FOO=1 git -C {code}/acme-web commit -m x",
    "cd {code}/acme-web; ls",
    "git branch -m newname",
])
def test_bash_blocked(ctx, cmd, tmp_path):
    ctx.code_roots.append(Path.home() / "code")
    assert guard.check_bash(cmd.format(code=tmp_path / "code"), ctx) is not None


@pytest.mark.parametrize("cmd", [
    "cd acme-web && git status && git commit -am 'PROJ-1 x'",
    "git -C acme-web checkout -- src/a.py",
    "git worktree list",
    "cat {code}/acme-web/README.md",
    "git -C {code}/acme-web log --oneline -5",
    "cd acme-web && git checkout .",
    "echo 'git worktree add' > notes.txt",
    "wm add-repo WS-1 web",
])
def test_bash_allowed(ctx, cmd, tmp_path):
    assert guard.check_bash(cmd.format(code=tmp_path / "code"), ctx) is None


def test_agent_isolation(ctx):
    assert guard.check_agent({"isolation": "worktree"}, ctx)
    assert guard.check_agent({"prompt": "x"}, ctx) is None


def run_hook(monkeypatch, capsys, event, payload):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    hooks.main(event)
    return capsys.readouterr().out


def test_hook_status_and_guard(env, monkeypatch, capsys):
    monkeypatch.setattr("agentmgr.notify.notify", lambda *a: None)
    ws = ws_mod.new(launch=False, name="x y", repo_queries=["web"])
    base = {"session_id": ws.session_id, "cwd": ws.folder}
    conn = db.connect()

    out = run_hook(monkeypatch, capsys, "SessionStart", base)
    assert "acme-web/: on ws-1-x-y" in out and "Intake is not complete" in out
    assert db.get_workstream(conn, ws.key).status == db.YOUR_TURN

    run_hook(monkeypatch, capsys, "UserPromptSubmit", base)
    assert db.get_workstream(conn, ws.key).status == db.WORKING

    out = run_hook(monkeypatch, capsys, "PreToolUse", {**base, "tool_name": "Edit",
                   "tool_input": {"file_path": str(env.code / "acme-web" / "README.md")}})
    decision = json.loads(out)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    for allowed in (env.root / "home" / "memory" / "MEMORY.md",
                    hooks.scratch_dir(ws) / ws.session_id / "scratchpad" / "check.py"):
        assert run_hook(monkeypatch, capsys, "PreToolUse", {**base, "tool_name": "Write",
                        "tool_input": {"file_path": str(allowed)}}) == ""

    run_hook(monkeypatch, capsys, "Notification", {**base, "notification_type": "permission_prompt",
                                                   "message": "Claude needs permission to use Bash"})
    got = db.get_workstream(conn, ws.key)
    assert got.status == db.NEEDS_YOU and "permission" in got.status_reason

    run_hook(monkeypatch, capsys, "PostToolUse", {**base, "tool_name": "Read"})
    assert db.get_workstream(conn, ws.key).status == db.WORKING

    run_hook(monkeypatch, capsys, "Stop", base)
    assert db.get_workstream(conn, ws.key).status == db.YOUR_TURN

    # unmanaged sessions are ignored
    assert run_hook(monkeypatch, capsys, "PreToolUse", {"session_id": "other", "cwd": "/tmp",
                    "tool_name": "Bash", "tool_input": {"command": "git worktree add x"}}) == ""


def test_drift_detection(env, monkeypatch, capsys):
    ws = ws_mod.new(launch=False, name="x y", repo_queries=["web"])
    wt = Path(ws.folder) / "acme-web"
    sh(wt, "git", "checkout", "-q", "-b", "sneaky")
    out = run_hook(monkeypatch, capsys, "PostToolUse", {"session_id": ws.session_id, "cwd": ws.folder,
                                                         "tool_name": "Bash"})
    assert json.loads(out)["decision"] == "block"
    assert "sneaky" in db.get_workstream(db.connect(), ws.key).drift
    sh(wt, "git", "checkout", "-q", "ws-1-x-y")
    assert run_hook(monkeypatch, capsys, "PostToolUse", {"session_id": ws.session_id, "cwd": ws.folder,
                                                          "tool_name": "Bash"}) == ""
    assert db.get_workstream(db.connect(), ws.key).drift is None


def test_unattached_repo_redirects_to_add_repo(ctx, tmp_path):
    other = tmp_path / "code" / "acme-mobile" / "src" / "app.ts"
    msg = guard.check_file_tool("Edit", {"file_path": str(other)}, ctx)
    assert "wm add-repo WS-1 acme-mobile" in msg
    msg = guard.check_file_tool("Edit", {"file_path": str(tmp_path / "code" / "acme-web" / "a.py")}, ctx)
    assert str(ctx.folder / "acme-web" / "a.py") in msg
    assert "wm add-repo WS-1 acme-mobile" in guard.check_bash(f"cd {tmp_path}/code/acme-mobile", ctx)
    assert "wm add-repo" in guard.check_bash("git clone git@github.com:x/acme-mobile.git", ctx)


def test_unattached_checkout_in_folder_is_drift(env, monkeypatch, capsys):
    ws = ws_mod.new(launch=False, name="x y", repo_queries=["web"])
    sh(ws.folder, "git", "clone", "-q", str(env.origins / "acme-ml-pipeline.git"))
    out = run_hook(monkeypatch, capsys, "PostToolUse", {"session_id": ws.session_id, "cwd": ws.folder,
                                                         "tool_name": "Bash"})
    assert "not attached" in json.loads(out)["reason"]


def test_prompt_bar(env, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr("agentmgr.notify.notify", lambda *a: None)
    shown = []
    monkeypatch.setattr("agentmgr.tmux.available", lambda: True)
    monkeypatch.setattr("agentmgr.tmux.set_window_option", lambda *a: shown.append(a))
    ws = ws_mod.new(launch=False, name="x y", repo_queries=["web"])
    base = {"session_id": ws.session_id, "cwd": ws.folder}

    run_hook(monkeypatch, capsys, "UserPromptSubmit", {**base, "prompt": "fix  issue #34\nthen\trebase"})
    assert shown[-1] == (ws.key, hooks.PROMPT_OPTION, "fix issue ##34 then rebase")

    # a turn Claude Code injects itself (a background task finishing) leaves the bar alone, but Claude is working
    n = len(shown)
    run_hook(monkeypatch, capsys, "Stop", base)
    run_hook(monkeypatch, capsys, "UserPromptSubmit",
             {**base, "prompt": "<task-notification> <task-id>b7de</task-id> <status>completed</status>"})
    assert len(shown) == n
    assert db.get_workstream(db.connect(), ws.key).status == db.WORKING

    # text you pasted first is still your message; the paste itself is abbreviated
    pasted = '<pasted_content id="a1">\nTraceback (most recent call last):\n  boom\n</pasted_content id="a1">\nwhy?'
    run_hook(monkeypatch, capsys, "UserPromptSubmit", {**base, "prompt": pasted})
    assert shown[-1] == (ws.key, hooks.PROMPT_OPTION, "[pasted text] why?")

    transcript = tmp_path / "t.jsonl"
    transcript.write_text("\n".join(json.dumps(e) for e in [
        {"type": "user", "message": {"content": "first ask"}},
        {"type": "user", "message": {"content": '<pasted_content id="b">\nlog\n</pasted_content id="b">\nsecond ask'}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"}]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "content": "out"}]}},
        {"type": "user", "isMeta": True, "message": {"content": "caveat"}},
        {"type": "user", "message": {"content": "<command-name>/clear</command-name>"}},
    ]) + "\nnot json\n")
    assert hooks.last_prompt(transcript) == "[pasted text]\nsecond ask"
    assert hooks.last_prompt(tmp_path / "missing.jsonl") == ""

    run_hook(monkeypatch, capsys, "SessionStart", {**base, "transcript_path": str(transcript)})
    assert shown[-1] == (ws.key, hooks.PROMPT_OPTION, "[pasted text] second ask")


def test_compaction_keeps_status_and_refreshes_claude_md(env, monkeypatch, capsys):
    ws = ws_mod.new(launch=False, name="x y", repo_queries=["web"])
    base = {"session_id": ws.session_id, "cwd": ws.folder}
    conn = db.connect()
    run_hook(monkeypatch, capsys, "UserPromptSubmit", base)
    (ws.path / "acme-web" / "CLAUDE.md").write_text("# acme-web rules\n")  # appeared after the repo was attached

    # auto-compaction happens while Claude works: the session isn't waiting for the user
    out = run_hook(monkeypatch, capsys, "SessionStart", {**base, "source": "compact"})
    assert "acme-web/: on ws-1-x-y" in out
    assert db.get_workstream(conn, ws.key).status == db.WORKING
    assert "@acme-web/CLAUDE.md" in (ws.path / "CLAUDE.md").read_text()

    run_hook(monkeypatch, capsys, "SessionStart", {**base, "source": "resume"})
    assert db.get_workstream(conn, ws.key).status == db.YOUR_TURN

    # /clear re-reads CLAUDE.md too
    (ws.path / "acme-web" / "CLAUDE.md").unlink()
    run_hook(monkeypatch, capsys, "SessionStart", {**base, "source": "clear"})
    assert "@acme-web/CLAUDE.md" not in (ws.path / "CLAUDE.md").read_text()

    # nothing changed: nothing is rewritten (Claude Code may be reading the file right then)
    before = (ws.path / "CLAUDE.md").stat().st_mtime_ns, (ws.path / ".claude" / "settings.json").stat().st_mtime_ns
    run_hook(monkeypatch, capsys, "SessionStart", {**base, "source": "compact"})
    assert before == ((ws.path / "CLAUDE.md").stat().st_mtime_ns,
                      (ws.path / ".claude" / "settings.json").stat().st_mtime_ns)

    # a failure to regenerate is logged and still leaves Claude the live state
    def broken(*a, **kw):
        raise OSError("disk full")
    monkeypatch.setattr(ws_mod, "regenerate", broken)
    out = run_hook(monkeypatch, capsys, "SessionStart", {**base, "source": "compact"})
    assert "acme-web/: on ws-1-x-y" in out
    assert "regenerate: OSError: disk full" in (env.root / "home" / "hooks.log").read_text()


def test_a_turn_that_ends_while_you_look_is_seen_and_not_notified(env, monkeypatch, capsys):
    sent = []
    monkeypatch.setattr("agentmgr.notify.notify", lambda *a: sent.append(a))
    ws = ws_mod.new(launch=False, name="x y")
    base = {"session_id": ws.session_id, "cwd": ws.folder}
    conn = db.connect()
    looking = set()
    monkeypatch.setattr("agentmgr.tmux.watched_sessions", lambda shown: looking)

    run_hook(monkeypatch, capsys, "UserPromptSubmit", base)
    looking.add(ws.key)
    run_hook(monkeypatch, capsys, "Stop", base)
    assert sent == [] and db.seen_times(conn)[ws.key] >= db.get_workstream(conn, ws.key).status_at

    run_hook(monkeypatch, capsys, "UserPromptSubmit", base)
    looking.clear()
    run_hook(monkeypatch, capsys, "Stop", base)
    assert sent == [(ws.label, "finished, your turn")]
    assert db.seen_times(conn)[ws.key] < db.get_workstream(conn, ws.key).status_at


@pytest.mark.parametrize("cmd", [
    "wm comment WS-1 --body x",
    "wm comment ws-1 --body-file note.md",
    "cd x && wm comment WS-1 -b 'progress'",
])
def test_wm_comment_allowed_for_own_key(ctx, cmd):
    assert guard.check_bash(cmd, ctx) is None


@pytest.mark.parametrize("cmd", [
    "wm comment WS-2 --body x",
    "wm comment --body WS-1 WS-2",
    "wm comment",
    "echo hi | wm comment WS-22 --body-file -",
    "FOO=1 wm comment WS-2 --body x",
])
def test_wm_comment_refused_for_other_keys(ctx, cmd):
    assert "wm comment WS-1" in guard.check_bash(cmd, ctx)


def test_wm_other_commands_are_not_affected(ctx):
    assert guard.check_bash("wm set WS-2 --name x", ctx) is None
    assert guard.check_bash("wm ls", ctx) is None


def _fake_gh(monkeypatch, returncode=0):
    calls = []

    def run(args, stdin=None):
        calls.append((args, stdin))
        return subprocess.CompletedProcess(args, returncode, stdout="https://github.com/acme/web/issues/3#c1\n",
                                           stderr="boom")
    monkeypatch.setattr("agentmgr.gh.run", run)
    return calls


def test_comment_posts_to_the_first_github_id(env, monkeypatch):
    calls = _fake_gh(monkeypatch)
    ws = ws_mod.new(launch=False, name="x")
    conn = db.connect()
    db.add_external_id(conn, ws.key, "linear:ENG-4")
    db.add_external_id(conn, ws.key, "github:acme/web#3")
    db.add_external_id(conn, ws.key, "github:other/repo#9")
    assert ws_mod.comment(ws.key, "half done") == "https://github.com/acme/web/issues/3#c1"
    assert calls == [(["issue", "comment", "3", "--repo", "acme/web", "--body-file", "-"], "half done")]


def test_comment_without_a_github_id_fails(env, monkeypatch):
    calls = _fake_gh(monkeypatch)
    ws = ws_mod.new(launch=False, name="x")
    db.add_external_id(db.connect(), ws.key, "linear:ENG-4")
    with pytest.raises(ws_mod.WorkstreamError, match="holds no GitHub issue id"):
        ws_mod.comment(ws.key, "hi")
    assert calls == []


def test_comment_reports_a_gh_failure(env, monkeypatch):
    _fake_gh(monkeypatch, returncode=1)
    ws = ws_mod.new(launch=False, name="x")
    db.add_external_id(db.connect(), ws.key, "github:acme/web#3")
    with pytest.raises(ws_mod.WorkstreamError, match="boom"):
        ws_mod.comment(ws.key, "hi")


def test_comment_command_takes_exactly_one_body(env, monkeypatch, tmp_path):
    from typer.testing import CliRunner

    from agentmgr import cli

    calls = _fake_gh(monkeypatch)
    ws = ws_mod.new(launch=False, name="x")
    db.add_external_id(db.connect(), ws.key, "github:acme/web#3")
    run = CliRunner().invoke
    assert run(cli.app, ["comment", ws.key]).exit_code != 0
    note = tmp_path / "n.md"
    note.write_text("from file")
    assert run(cli.app, ["comment", ws.key, "--body", "x", "--body-file", str(note)]).exit_code != 0
    assert calls == []
    assert run(cli.app, ["comment", ws.key, "--body", "inline"]).exit_code == 0
    assert run(cli.app, ["comment", ws.key, "--body-file", str(note)]).exit_code == 0
    assert [c[1] for c in calls] == ["inline", "from file"]


def test_wm_comment_is_pre_approved(env):
    from agentmgr import templates

    ws = ws_mod.new(launch=False, name="x")
    assert f"Bash(wm comment {ws.key} *)" in templates.allowed_tools(ws, Path("/m"), [])



HELD_SETS = [
    "wm set WS-1 --external-id github:x/y#1",
    "wm set WS-1 --remove-external-id=github:a/b#3",
    "wm set WS-1 --clear-launch",
    "wm set WS-1 --name x && wm set WS-1 --clear-launch",
    "wm set WS-1 --external-id=github:x/y#1 && wm comment WS-1 --body x",
]


@pytest.mark.parametrize("cmd", HELD_SETS)
def test_wm_set_that_changes_the_session_waits_for_takeover(ctx, cmd):
    ctx.unattended = True
    assert "takes over" in guard.check_bash(cmd, ctx)
    ctx.unattended = False
    assert guard.check_bash(cmd, ctx) is None


def test_wm_set_name_and_ticket_stay_allowed_unattended(ctx):
    ctx.unattended = True
    assert guard.check_bash('wm set WS-1 --name "a b c" --ticket ENG-1', ctx) is None


def test_context_unattended_follows_the_launch(env):
    ws = ws_mod.new(launch=False, name="x")
    conn = db.connect()
    assert hooks._context(conn, ws, {}, []).unattended is False
    db.set_launch(conn, ws.key, db.Launch(None, {}, [], ["mcp__*"], True, None))
    assert hooks._context(conn, ws, {}, []).unattended is True

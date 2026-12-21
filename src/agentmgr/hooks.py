"""`wm hook <event>`: called by Claude Code with the hook payload on stdin.

Must be fast and must never break the session: any unexpected error exits 0 silently.

Each event runs core's checks (guard, drift) first; if core refuses, that is the answer. Otherwise the plugins that
list the event run in name order, then core applies its status change, then one combined output goes to Claude Code.
In an auxiliary session (`AGENTMGR_AUX=<plugin>`) core runs only its checks and only that plugin is called.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import time
from pathlib import Path

from . import db, fetcher, gh, gitops, guard, naming, notify, plugins, templates, tmux
from .config import get_config
from .plugin import HookContext, HookResult

PROMPT_OPTION = "@wm_prompt"  # shown in the pane's top border by tmux.conf
PROMPT_MAX = 500

# Claude Code marks text you pasted: <pasted_content id="…"> … </pasted_content id="…">
PASTED = re.compile(r"<pasted_content\b[^>]*>.*?</pasted_content\b[^>]*>", re.DOTALL)

NEEDS_YOU_NOTIFICATIONS = {"permission_prompt", "elicitation_dialog", "elicitation_url_dialog", "agent_needs_input"}

AUX_ENV = "AGENTMGR_AUX"  # names the plugin whose auxiliary session this is
PLUGIN_BUDGET = 2.0  # seconds a plugin's hook handler may take before it is logged


def _emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj))


def _deny(reason: str) -> None:
    _emit({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                  "permissionDecisionReason": reason}})


def _find(conn, payload: dict) -> db.Workstream | None:
    ws = db.find_by_session(conn, payload.get("session_id", ""))
    if ws is None and payload.get("cwd"):
        ws = db.find_by_folder(conn, str(Path(payload["cwd"]).resolve()))
    return ws if ws and ws.status != db.ARCHIVED else None


def _transition(conn, ws: db.Workstream, status: str, reason: str | None = None, quiet: bool = False) -> None:
    """Set the status; notify when the session starts waiting on you and you aren't looking. `quiet` (a wait on
    something Claude started) never notifies and counts as seen, so it is not on the dock badge."""
    if ws.status == status and ws.status_reason == reason:
        return
    db.set_status(conn, ws.key, status, reason)
    checked_at = time.time()
    if status in (db.NEEDS_YOU, db.YOUR_TURN) and (quiet or tmux.watched(ws.key)):
        db.mark_seen(conn, ws.key, checked_at)  # you're looking as it starts waiting: not on the dock badge
    elif not quiet and (status == db.NEEDS_YOU or (status == db.YOUR_TURN and ws.status == db.WORKING)):
        msg = reason or ("needs your input" if status == db.NEEDS_YOU else "finished, your turn")
        notify.notify(ws.label, msg)  # nobody is looking at this session


def scratch_dir(ws: db.Workstream) -> Path:
    """Claude Code's temp folder for this workstream; each session's scratchpad lives inside it."""
    return Path("/tmp") / f"claude-{os.getuid()}" / naming.claude_slug(ws.path)


def _context(conn, ws: db.Workstream, payload: dict, protected: list[tuple[str, Path]]) -> guard.Context:
    cfg = get_config()
    cwd = Path(payload.get("cwd") or ws.folder).resolve()
    return guard.Context(
        ws_key=ws.key,
        folder=ws.path.resolve(),
        cwd=cwd,
        code_roots=list(cfg.code_roots),
        repos=list(cfg.repos),
        branches={Path(r.worktree_path).name: r.branch for r in db.list_repos(conn, ws.key)},
        writable=[cfg.memory_dir, scratch_dir(ws)],
        protected=protected,
    )


def _one_line(text: str) -> str:
    # "#" is special in tmux formats; "##" renders as a literal "#"
    return " ".join(text.split())[:PROMPT_MAX].replace("#", "##")


def typed_text(prompt: str) -> str:
    """The prompt as you wrote it, with each pasted block shown as "[pasted text]"; "" for a turn Claude Code sends on
    its own. Those are wrapped in a tag: a background task or subagent reporting back ("<task-notification>…"), and in
    the transcript also a slash command's recorded form ("<command-name>…")."""
    text = PASTED.sub("[pasted text]", prompt).strip()
    return "" if text.startswith("<") else text


def _show_prompt(ws: db.Workstream, prompt: str) -> None:
    text = typed_text(prompt)
    if text and tmux.available():
        tmux.set_window_option(ws.key, PROMPT_OPTION, _one_line(text))


def last_prompt(transcript: Path) -> str:
    """Text of the last message the user typed in a Claude Code transcript (JSONL), or ""."""
    last = ""
    try:
        lines = transcript.read_text().splitlines()
    except OSError:
        return ""
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("type") != "user" or entry.get("isMeta"):
            continue
        content = (entry.get("message") or {}).get("content")
        if isinstance(content, list):  # tool results, or a prompt with attachments
            if any(b.get("type") == "tool_result" for b in content if isinstance(b, dict)):
                continue
            content = " ".join(b.get("text", "") for b in content if isinstance(b, dict))
        if isinstance(content, str) and typed_text(content):
            last = typed_text(content)
    return last


# ---------------------------------------------------------------------------- events


def on_session_start(conn, ws: db.Workstream, payload: dict) -> str:
    """Status, CLAUDE.md refresh and prompt bar; returns the live state for Claude."""
    source = payload.get("source")
    # Not on compaction: auto-compaction happens mid-turn, while Claude is still working. (A /compact typed by the user
    # fires no UserPromptSubmit or Stop either, so an idle session stays "your turn".)
    if source != "compact":
        _transition(conn, ws, db.YOUR_TURN, None)
    if source in ("compact", "clear"):
        # Claude Code re-reads CLAUDE.md from disk now: bring its repo imports up to date (a repo may have gained a
        # CLAUDE.md since it was attached). If this lands after that read, the next compaction or resume picks it up.
        _regenerate(conn, ws)
    if payload.get("transcript_path"):  # resumed session: show the prompt the history ends with
        _show_prompt(ws, last_prompt(Path(payload["transcript_path"])))
    lines = [f"[wm] Live state of workstream {ws.label} (key {ws.key}):"]
    links = db.list_repos(conn, ws.key)
    errors = fetcher.fetch_stale(fetcher.SESSION_START_MAX_AGE, timeout=5, ws_key=ws.key)
    prs, branch_prs = db.get_prs(conn, ws.key), db.get_branch_prs(conn, ws.key)
    for link in links:
        try:
            st = gitops.status(Path(link.worktree_path), link.base)
            state = f"on {st.branch or 'DETACHED'}, {st.summary()}, {st.ahead_of_base} commits ahead of {link.base}"
            if st.branch != link.branch:
                state += f"  ⚠ expected branch {link.branch}"
            if errors.get(link.repo_path):
                state += f" (could not fetch {link.base}, numbers may be stale)"
            elif st.behind_base >= fetcher.BEHIND_WARN:
                state += f" — consider rebasing onto {link.base}"
        except gitops.GitError as e:
            state = f"unavailable ({e})"
        prs_text = gh.repo_prs(link, prs.get(link.repo), branch_prs.get(link.repo, [])).describe()
        lines.append(f"- {Path(link.worktree_path).name}/: {state}; {prs_text}")
    if not links:
        lines.append("- no repos attached yet")
    if templates.is_intake(ws):
        lines.append("Intake is not complete — follow the Intake section of CLAUDE.md before changing code.")
    return "\n".join(lines)


def _regenerate(conn, ws: db.Workstream) -> None:
    """Without failing the hook: the live state printed after it is what Claude most needs after a compaction."""
    try:
        from . import workstream  # here, not at the top: it pulls in rapidfuzz, and every tool call runs a hook

        with _plugin_output():  # regenerating calls plugins' CLAUDE.md handlers
            workstream.regenerate(conn, ws)
    except Exception as e:  # noqa: BLE001
        _log(f"SessionStart: regenerate: {type(e).__name__}: {e}")


def check_tool(conn, ws: db.Workstream, payload: dict, aux: str | None) -> str | None:
    """PreToolUse guard: the reason to refuse the call, or None. Plugins' protected folders are read from their
    manifests (never by importing them); an auxiliary session may write its own plugin's."""
    tool = payload.get("tool_name", "")
    tool_input = payload.get("tool_input") or {}
    try:
        manifests, _ = plugins.discover()
    except Exception as e:  # noqa: BLE001 - a broken plugin setup must not switch the guard off
        _log(f"PreToolUse: plugins: {type(e).__name__}: {e}")
        manifests = []
    protected = [(m.name, Path(".wm") / m.name) for m in manifests if m.protect and m.name != aux]
    ctx = _context(conn, ws, payload, protected)
    if tool in guard.FILE_TOOLS:
        return guard.check_file_tool(tool, tool_input, ctx)
    if tool == "Bash":
        return guard.check_bash(tool_input.get("command", ""), ctx)
    if tool in ("Agent", "Task"):
        return guard.check_agent(tool_input, ctx)
    if tool == "EnterWorktree":
        return guard.check_enter_worktree(ctx)
    return None


def drift(conn, ws: db.Workstream) -> list[str]:
    problems = []
    folder = ws.path.resolve()
    for link in db.list_repos(conn, ws.key):
        wt = Path(link.worktree_path)
        if not wt.exists():
            problems.append(f"{wt.name}/ is missing")
            continue
        branch = gitops.current_branch(wt)
        if branch != link.branch:
            problems.append(f"{wt.name}/ is on {branch or 'a detached HEAD'} instead of {link.branch}")
        for other in gitops.worktrees(Path(link.repo_path)):
            p = other.path.resolve()
            if p != wt.resolve() and (p == folder or folder in p.parents):
                problems.append(f"unexpected worktree {p} in {link.repo}")
    attached = {Path(link.worktree_path).name for link in db.list_repos(conn, ws.key)}
    for child in ws.path.iterdir():
        if child.name not in attached and (child / ".git").exists():
            problems.append(
                f"{child.name}/ is a git checkout not attached to the workstream "
                f"(remove it and run `wm add-repo {ws.key} <repo>`)"
            )
    return problems


def check_drift(conn, ws: db.Workstream, payload: dict) -> str | None:
    """PostToolUse after Bash: record drift and return the block reason while there is any."""
    if payload.get("tool_name") != "Bash":
        return None
    problems = drift(conn, ws)
    text = "; ".join(problems) or None
    if text != ws.drift:
        db.update_workstream(conn, ws.key, drift=text)
    if not problems:
        return None
    return (
        f"[wm] Workstream {ws.key} drifted: {text}. Restore it now (e.g. switch the worktree back to its "
        "branch, `git worktree remove` anything you created) and don't repeat the command."
    )


def _working(conn, ws: db.Workstream) -> None:
    if ws.status != db.WORKING:
        _transition(conn, ws, db.WORKING)


def on_notification(conn, ws: db.Workstream, payload: dict) -> None:
    kind = payload.get("notification_type") or ""
    message = payload.get("message") or ""
    if kind in NEEDS_YOU_NOTIFICATIONS or (not kind and "permission" in message.lower()):
        _transition(conn, ws, db.NEEDS_YOU, message or kind)
    elif kind == "idle_prompt" and ws.status not in (db.NEEDS_YOU, db.YOUR_TURN):
        _transition(conn, ws, db.YOUR_TURN, None)


# ---------------------------------------------------------------------------- plugins


def merge(results: list[HookResult]) -> HookResult:
    """One result from the plugins' results, in order: contexts joined, the first deny, block and waiting_on."""
    def first(field: str) -> str | None:
        return next((v for r in results if (v := getattr(r, field))), None)

    contexts = [r.context for r in results if r.context]
    return HookResult(context="\n\n".join(contexts) or None, deny=first("deny"), block=first("block"),
                      waiting_on=first("waiting_on"))


def _hook_result(result: object) -> HookResult | None:
    """A handler's result, checked for `plugins.call`: None, or a HookResult whose fields are text or None."""
    if result is None or (isinstance(result, HookResult) and all(
            v is None or isinstance(v, str) for v in (result.context, result.deny, result.block, result.waiting_on))):
        return result
    raise plugins.WrongResult(f"returned {result!r}, not a HookResult of text fields")


def _plugin_output() -> contextlib.AbstractContextManager:
    """While plugin code runs: what it prints goes to stderr, as the hook's stdout is read by Claude Code (JSON, or
    context Claude sees)."""
    return contextlib.redirect_stdout(sys.stderr)


def run_plugins(conn, ws: db.Workstream, event: str, payload: dict, aux: str | None) -> list[HookResult]:
    """Call the handlers of the plugins that list `event` (only the `aux` plugin in its auxiliary session), each
    isolated: a plugin that raises, is slow or returns nonsense is logged and left out."""
    manifests, _ = plugins.discover()
    declared = {m.name for m in manifests if event in m.hooks and aux in (None, m.name)}
    if not declared:
        return []  # nothing imported
    with _plugin_output():  # importing a plugin runs its code
        lps = [lp for lp in plugins.loaded(event=event, name=aux) if lp.manifest.name in declared]
    if missing := declared - {lp.manifest.name for lp in lps}:
        for s in plugins.skipped():
            if s.name in missing:
                plugins.log(f"plugin {s.name}: skipped: {s.reason}")
    info = plugins.workstream_info(ws, db.list_repos(conn, ws.key))
    results = []
    for lp in lps:
        fn = lp.api.registered.hooks.get(event)
        if fn is None:
            continue
        what = f"hook {event}"
        with _plugin_output():
            result = plugins.call(lp, what, fn, HookContext(ws=info, event=event, payload=payload,
                                                            aux=aux is not None), budget=PLUGIN_BUDGET,
                                  convert=_hook_result)
        if result is not None:
            results.append(result)
    return results


# ---------------------------------------------------------------------------- dispatch


def _status(conn, ws: db.Workstream, event: str, payload: dict, result: HookResult) -> str | None:
    """Core's status change for the event, after the plugins ran; SessionStart returns the live state."""
    if event == "SessionStart":
        return on_session_start(conn, ws, payload)
    if event == "UserPromptSubmit":
        _transition(conn, ws, db.WORKING)
        _show_prompt(ws, payload.get("prompt") or "")
    elif event == "PreToolUse":
        if not result.deny:
            _working(conn, ws)
    elif event == "PostToolUse":
        _working(conn, ws)  # a permission prompt was answered and the tool ran: back to working
    elif event == "Notification":
        on_notification(conn, ws, payload)
    elif event == "Stop" and not result.block:  # a block keeps Claude going: no change
        if result.waiting_on:
            _transition(conn, ws, db.YOUR_TURN, result.waiting_on, quiet=True)
        else:
            _transition(conn, ws, db.YOUR_TURN)
    elif event == "SessionEnd":
        _transition(conn, ws, db.STOPPED, payload.get("reason"))
    return None


_TAIL_BLOCK = 1 << 16
PROMPT_MARKS = ("promptSource", "turnOrigin", "origin")  # on prompt entries only, never on tool results


def _is_prompt_entry(line: bytes) -> dict | None:
    if not any(f'"{mark}"'.encode() in line for mark in PROMPT_MARKS):
        return None
    try:
        entry = json.loads(line)
    except ValueError:
        return None  # a line still being written, or not JSON
    if isinstance(entry, dict) and entry.get("type") == "user" and any(mark in entry for mark in PROMPT_MARKS):
        return entry
    return None


def latest_prompt_entry(transcript: Path) -> dict | None:
    """The transcript entry of the latest prompt the session was given, by a person or not; None if there is none or
    the file can't be read. Claude Code (2.1.353) marks prompt entries with `turnOrigin`, `promptSource` and `origin`
    (a typed slash command carries `turnOrigin` and `origin` only); tool results and a command's expanded text carry
    none. Read from the end, a block at a time: transcripts grow to megabytes and this runs on every tool call while
    a session waits for its user."""
    try:
        with transcript.open("rb") as f:
            end = f.seek(0, os.SEEK_END)
            partial: list[bytes] = []  # the start of the earliest line seen so far, newest block last
            while end > 0:
                start = max(0, end - _TAIL_BLOCK)
                f.seek(start)
                block = f.read(end - start)
                end = start
                cut = block.find(b"\n")
                if cut == -1 and end > 0:
                    partial.insert(0, block)  # one long line: join it once, when its start turns up
                    continue
                head, body = (block[:cut], block[cut + 1:]) if end > 0 else (b"", block)
                lines = (body + b"".join(partial)).split(b"\n")
                partial = [head] if end > 0 else []
                for line in reversed(lines):
                    if (entry := _is_prompt_entry(line)) is not None:
                        return entry
    except (OSError, ValueError):
        return None
    return None


_COMMAND = re.compile(r"<command-name>(.*?)</command-name>", re.DOTALL)
_COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.DOTALL)


def _prompt_text(entry: dict) -> str:
    """The prompt as the person sent it: a typed slash command (recorded wrapped in tags) as `/name args`."""
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, list):
        content = " ".join(b.get("text", "") for b in content if isinstance(b, dict))
    if not isinstance(content, str):
        return ""
    if name := _COMMAND.search(content):
        args = _COMMAND_ARGS.search(content)
        return " ".join(p for p in (name[1].strip(), args[1].strip() if args else "") if p)
    return typed_text(content)


def _take_over(conn, ws: db.Workstream, payload: dict) -> str | None:
    """The note for Claude when the user has taken the session over (`wm new --asks-until-takeover`, or an inbox
    session the user has joined); None otherwise.

    Decided after the fact, from the transcript: the `UserPromptSubmit` hook fires for a prompt someone typed and for
    one Claude Code sends on its own (a scheduled task or `/loop` wakeup) with nothing in the payload to tell them
    apart, and the prompt is not in the transcript yet. By the next tool call or the end of the turn it is, marked
    with `origin.kind` "human" when a person sent it. Anything else, including a transcript this code can't read or
    a Claude Code that doesn't mark prompts, leaves the session as it is."""
    try:
        launch = db.get_launch(conn, ws.key)
        if not (launch.asks_until_takeover or launch.away):
            return None  # the common case, without reading the transcript
        entry = latest_prompt_entry(Path(payload.get("transcript_path") or ""))
        if entry is None or entry.get("isMeta") or (entry.get("origin") or {}).get("kind") != "human":
            return None
        prompt = _prompt_text(entry)
        if not prompt:
            return None
        from . import workstream  # here, not at the top: it pulls in rapidfuzz, and every tool call runs a hook

        with _plugin_output():  # regenerating runs plugins' CLAUDE.md handlers
            return workstream.take_over(conn, ws, prompt)
    except Exception as e:  # noqa: BLE001 - never break the hook; the session stays as it is until the next one
        _log(f"takeover: {type(e).__name__}: {e}")
        return None


def _output(event: str, result: HookResult, text: str | None) -> None:
    """One output in Claude Code's shape for the event."""
    if event == "SessionStart":
        if parts := [p for p in (text, result.context) if p]:
            print("\n\n".join(parts))
        return
    if event == "PreToolUse":
        if result.deny:
            _deny(result.deny)
        return
    out: dict = {}
    if event in ("PostToolUse", "Stop") and result.block:
        out.update(decision="block", reason=result.block)
    if event in ("UserPromptSubmit", "PostToolUse") and result.context:
        out["hookSpecificOutput"] = {"hookEventName": event, "additionalContext": result.context}
    if out:
        _emit(out)


def away_message(key: str) -> str:
    return ("Not run: this needs the user's approval and they are away. Don't look for another way to do it. Note it "
            "in TASK.md as waiting for the user and carry on with what you can do without approval. When nothing "
            f"else is left, post a summary on the issue with `wm comment {key} --body-file <file>`, saying what is "
            "waiting, and end your turn.")


def _permission_request(conn, ws: db.Workstream, payload: dict) -> None:
    """While the user is away (`Launch.away`), decline the prompt so the session carries on instead of waiting on it.
    No output otherwise: Claude Code shows its prompt. If this hook fails, the prompt is shown too. The user may have
    just arrived: their prompt is checked first, so the first step they ask for reaches them."""
    _take_over(conn, ws, payload)
    if db.get_launch(conn, ws.key).away:
        _emit({"hookSpecificOutput": {"hookEventName": "PermissionRequest",
                                      "decision": {"behavior": "deny", "message": away_message(ws.key)}}})


def dispatch(event: str, payload: dict) -> None:
    conn = db.connect()
    ws = _find(conn, payload)
    if ws is None:
        return  # not a managed session
    if event == "PermissionRequest":
        if not os.environ.get(AUX_ENV):
            _permission_request(conn, ws, payload)
        return
    aux = os.environ.get(AUX_ENV) or None
    note = _take_over(conn, ws, payload) if event in ("PostToolUse", "Stop") and not aux else None
    if event == "PreToolUse" and (reason := check_tool(conn, ws, payload, aux)):
        _deny(reason)
        return
    if event == "PostToolUse" and (reason := check_drift(conn, ws, payload)):
        if not aux:
            _working(conn, ws)
        out: dict = {"decision": "block", "reason": reason}
        if note:
            out["hookSpecificOutput"] = {"hookEventName": event, "additionalContext": note}
        _emit(out)
        return
    try:
        results = run_plugins(conn, ws, event, payload, aux)
    except Exception as e:  # noqa: BLE001 - core's status change and output still happen
        _log(f"{event}: plugins: {type(e).__name__}: {e}")
        results = []
    result = merge(results)
    if note and event == "PostToolUse":  # after Stop the note would reach no one; the rules are gone all the same
        result.context = "\n\n".join(c for c in (result.context, note) if c)
    text = None if aux else _status(conn, ws, event, payload, result)
    _output(event, result, text)


@contextlib.contextmanager
def _children_off_stdout():
    """While the hook runs, file descriptor 1 points at stderr and `sys.stdout` at a copy of the real stdout (Claude
    Code's pipe). Then a process a plugin starts writes to stderr rather than into the hook's output, and can't hold
    that pipe open; core's output still goes to `sys.stdout`. When stdout is not a real file (tests capture it) there
    is nothing to protect."""
    try:
        fd = sys.stdout.fileno()
        err = sys.stderr.fileno()
        sys.stdout.flush()
        saved = os.dup(fd)
    except (AttributeError, OSError, ValueError):
        yield
        return
    try:
        os.dup2(err, fd)
    except OSError:
        os.close(saved)
        yield
        return
    original = sys.stdout
    sys.stdout = real = os.fdopen(saved, "w", encoding=original.encoding or "utf-8",
                                  errors=original.errors or "strict")
    try:
        yield
    finally:
        sys.stdout = original
        with contextlib.suppress(OSError, ValueError):  # Claude Code may have closed the pipe: nothing to do then
            real.flush()
        with contextlib.suppress(OSError, ValueError):
            os.dup2(saved, fd)  # as it was: matters only when the hook runs in another program's process (tests)
        with contextlib.suppress(OSError, ValueError):
            real.close()


def main(event: str) -> None:
    plugins.set_logger(_log)
    with _children_off_stdout():
        try:
            payload = json.loads(sys.stdin.read() or "{}")
            dispatch(event, payload)
        except Exception as e:  # noqa: BLE001
            _log(f"{event}: {type(e).__name__}: {e}")


def _log(line: str) -> None:
    try:
        with (get_config().home / "hooks.log").open("a") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass

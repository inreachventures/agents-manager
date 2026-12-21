"""`wm` command line. Thin layer over the workstream service; heavy imports stay lazy
(hooks and the tmux status line run this on every event)."""

from __future__ import annotations

import contextlib
import json
import sys
import time
from pathlib import Path
from typing import Annotated

import typer

app = typer.Typer(
    add_completion=False,
    no_args_is_help=False,
    invoke_without_command=True,
    help="Agents manager: multi-repo Claude Code workstreams.",
    context_settings={"help_option_names": ["-h", "--help"]},
)


def _fail(msg: str, code: int = 1) -> None:
    typer.secho(f"error: {msg}", fg="red", err=True)
    raise typer.Exit(code)


def _service():
    from . import workstream

    return workstream


def _expected_errors() -> tuple[type[Exception], ...]:
    from .gitops import GitError
    from .naming import NamingError
    from .repos import RepoMatchError
    from .tmux import TmuxError
    from .workstream import WorkstreamError

    return WorkstreamError, NamingError, RepoMatchError, GitError, TmuxError


def _run(fn, *args, **kwargs):
    """Call the service, turning expected errors into a clean message."""
    from .workstream import AlreadyExists

    try:
        return fn(*args, **kwargs)
    except AlreadyExists:
        raise
    except _expected_errors() as e:
        _fail(str(e))


@app.callback()
def root(ctx: typer.Context) -> None:
    """With no command: open the dashboard."""
    if ctx.invoked_subcommand is None:
        home()


def home() -> None:
    from . import tmux

    if not tmux.available():
        _fail("tmux is not installed (brew install tmux)")
    tmux.ensure_home([tmux.wm_executable(), "dashboard"])
    tmux.open_session(tmux.HOME_SESSION)


# ---------------------------------------------------------------------------- workstreams


def _permission_mode(mode: str | None) -> str | None:
    """Checked by the parser, so a bad mode is a usage error (exit 2) and nothing is created."""
    from .workstream import PERMISSION_MODES

    if mode is not None and mode not in PERMISSION_MODES:
        raise typer.BadParameter(f"{mode!r} is not one of {', '.join(PERMISSION_MODES)}")
    return mode


@app.command()
def new(
    ticket: Annotated[str | None, typer.Argument(help="Ticket id, e.g. PROJ-313 (optional)")] = None,
    name: Annotated[str | None, typer.Option("--name", "-n", help="3-word name")] = None,
    repo: Annotated[list[str] | None, typer.Option("--repo", "-r", help="Repo to attach (repeatable)")] = None,
    task: Annotated[str | None, typer.Option("--task", "-t", help="Task description (first prompt)")] = None,
    launch: Annotated[bool, typer.Option(help="Start the Claude session")] = True,
    open_: Annotated[bool, typer.Option("--open/--no-open", help="Switch to the session")] = True,
    adopt: Annotated[bool, typer.Option(
        "--adopt", help="Adopt the in-progress work of each --repo from its normal checkout (needs --name)")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="With --adopt: don't ask for confirmation")] = False,
    external_id: Annotated[str | None, typer.Option(
        "--external-id", help="Caller's id for this work; a second `new` with the same id returns the first")] = None,
    task_file: Annotated[Path | None, typer.Option(
        "--task-file", help="Use this file as TASK.md, skipping intake (needs --name)")] = None,
    permission_mode: Annotated[str | None, typer.Option(
        "--permission-mode", callback=_permission_mode,
        help="Claude permission mode for the session: acceptEdits, auto, bypassPermissions, manual, dontAsk or plan",
    )] = None,
    env: Annotated[list[str] | None, typer.Option(
        "--env", help="KEY=VALUE for the session's environment (repeatable)")] = None,
    deny_tool: Annotated[list[str] | None, typer.Option(
        "--deny-tool", help="Permission rule to deny (repeatable)")] = None,
    ask_tool: Annotated[list[str] | None, typer.Option(
        "--ask-tool", help="Permission rule that always asks the user first (repeatable)")] = None,
    asks_until_takeover: Annotated[bool, typer.Option(
        "--asks-until-takeover",
        help="Drop the --ask-tool rules once the user takes the session over (sends their first prompt)")] = False,
    json_: Annotated[bool, typer.Option(
        "--json", help="Print the result as JSON (needs --no-open when a session starts)")] = False,
) -> None:
    """Create a workstream. With no arguments you land in Claude and describe the task (voice or text)."""
    svc = _service()
    if json_ and launch and open_:
        _fail("--json needs --no-open")
    if adopt and not (name and repo):
        _fail("--adopt needs --name and at least one --repo")
    if asks_until_takeover and not ask_tool:
        _fail("--asks-until-takeover needs at least one --ask-tool")
    if adopt and (external_id or task_file or permission_mode or env or deny_tool or ask_tool or json_):
        _fail("--adopt cannot be combined with --external-id, --task-file, --permission-mode, --env, --deny-tool, "
              "--ask-tool, --asks-until-takeover or --json")
    if adopt and any("@" in r for r in repo):
        _fail("--adopt takes each repo's branch from its checkout; give --repo NAME without @BRANCH")
    launch_settings = None
    if permission_mode or env or deny_tool or ask_tool:
        launch_settings = svc.db.Launch(permission_mode, _run(svc.parse_env, env or []), deny_tool or [],
                                        ask_tool or [], asks_until_takeover, None, None, False)
    if adopt:
        ws = _run(svc.new, ticket=ticket, name=name, task=task, launch=False)
        typer.echo(f"created {ws.key} in {ws.folder}")
        for r in repo:
            _adopt(ws.key, r, None, yes)
        if launch:
            _run(svc.start_session, svc.db.get_workstream(svc.db.connect(), ws.key), initial_prompt=task)
    else:
        # plugin code runs inside `new` and may print; under --json only the result may reach stdout
        quiet = contextlib.redirect_stdout(sys.stderr) if json_ else contextlib.nullcontext()
        try:
            with quiet:
                ws = _run(svc.new, ticket=ticket, name=name, repo_queries=repo, task=task, launch=launch,
                          external_id=external_id, task_file=task_file, launch_settings=launch_settings)
        except svc.AlreadyExists as e:
            _report_existing(e, json_)
            return
        if json_:
            typer.echo(json.dumps({"key": ws.key, "created": True, "archived": False, "folder": ws.folder}))
        else:
            typer.echo(f"created {ws.key} in {ws.folder}")
    if launch and open_:
        svc.open_(ws.key)


def _report_existing(e, as_json: bool) -> None:
    ws = e.ws
    if as_json:
        archived = ws.status == _service().db.ARCHIVED
        typer.echo(json.dumps({"key": ws.key, "created": False, "archived": archived, "folder": ws.folder}))
    else:
        typer.echo(f"nothing created: {e}")


@app.command("set")
def set_cmd(
    key: str,
    name: Annotated[str | None, typer.Option("--name", "-n")] = None,
    ticket: Annotated[str | None, typer.Option("--ticket")] = None,
    external_id: Annotated[str | None, typer.Option(
        "--external-id", help="Add a caller's id for this work, e.g. github:acme/web#12")] = None,
    remove_external_id: Annotated[str | None, typer.Option(
        "--remove-external-id", help="Remove one of the workstream's external ids")] = None,
    clear_launch: Annotated[bool, typer.Option(
        "--clear-launch", help="Forget the stored permission mode, env, deny and ask rules")] = False,
) -> None:
    """Set a workstream's 3-word name and/or ticket id, add or remove an external id, or clear its launch settings."""
    svc = _service()
    ws, notes = _run(svc.set_, key, name=name, ticket=ticket, external_id=external_id,
                     remove_external_id=remove_external_id, clear_launch=clear_launch)
    shown = [] if name is None and ticket is None else [f"name={ws.name!r}", f"ticket={ws.ticket or '-'}"]
    if external_id is not None or remove_external_id is not None:
        ids = svc.db.get_external_ids(svc.db.connect(), ws.key)
        shown.append(f"external ids={', '.join(ids) or '-'}")
    if clear_launch:
        shown.append("launch settings cleared")
    typer.echo(f"{ws.key}: {' '.join(shown)}")
    for n in notes:
        typer.echo(f"note: {n}")


@app.command()
def comment(
    key: str,
    body: Annotated[str | None, typer.Option("--body", "-b", help="The comment text")] = None,
    body_file: Annotated[Path | None, typer.Option(
        "--body-file", "-F", help="Read the comment text from this file, or - for standard input")] = None,
) -> None:
    """Comment on the GitHub issue that started this workstream (its first `github:` external id)."""
    if (body is None) == (body_file is None):
        _fail("give exactly one of --body and --body-file")
    if body is None:
        try:
            text = sys.stdin.read() if str(body_file) == "-" else body_file.read_text()  # type: ignore[union-attr]
        except OSError as e:
            _fail(f"cannot read {body_file}: {e}")
    else:
        text = body
    url = _run(_service().comment, key, text)
    typer.echo(url or "commented")


@app.command()
def find(
    external_id: Annotated[str | None, typer.Option(
        "--external-id", help="One of the ids given to `wm new`/`wm set`")] = None,
    repo: Annotated[str | None, typer.Option("--repo", "-r", help="Repo name (with --branch)")] = None,
    branch: Annotated[str | None, typer.Option("--branch", "-b", help="Branch checked out in the repo")] = None,
    json_: Annotated[bool, typer.Option(
        "--json", help="Print key, archived, folder, external ids and launch settings as JSON")] = False,
) -> None:
    """Print the key of the workstream holding an external id, or working on a repo's branch.
    Exit 1 if none, 2 on an error."""
    if bool(external_id) == bool(repo or branch) or bool(repo) != bool(branch):
        _fail("give --external-id, or --repo with --branch", code=2)
    svc = _service()
    try:
        ws = svc.find_external(external_id) if external_id else svc.find_branch(repo, branch)
        found = svc.describe_for_callers(ws) if ws is not None and json_ else None
    except Exception as e:  # noqa: BLE001 - callers rely on exit 1 meaning only "nothing found"
        _fail(str(e) if isinstance(e, _expected_errors()) else f"{type(e).__name__}: {e}", code=2)
    if ws is None:
        raise typer.Exit(1)
    typer.echo(json.dumps(found) if json_ else ws.key)


@app.command("add-repo")
def add_repo(
    key: str,
    repo: str,
    branch: Annotated[str | None, typer.Option("--branch", "-b", help="Existing branch to continue")] = None,
    allow_foreign_branch: bool = False,
    adopt: Annotated[bool, typer.Option(
        "--adopt", help="Move in-progress work (current branch + uncommitted changes) from the checkout into the "
                        "workstream")] = False,
    from_: Annotated[str | None, typer.Option(
        "--from", help="With --adopt: the checkout holding the work (default: the main checkout in ~/code)")] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="With --adopt: don't ask for confirmation")] = False,
) -> None:
    """Attach a repo: creates the worktree and branch inside the workstream folder."""
    if adopt:
        _adopt(key, repo, from_, yes)
        return
    res = _run(_service().add_repo, key, repo, branch=branch, allow_foreign_branch=allow_foreign_branch)
    link = res.link
    how = f"new branch {link.branch} from {link.base}" if res.created_branch else f"existing branch {link.branch}"
    typer.echo(f"attached {link.repo} → {link.worktree_path} ({how})")
    typer.echo(f"work in {link.worktree_path} (stay on branch {link.branch}); CLAUDE.md repo table updated")
    for n in res.notes:
        typer.echo(f"note: {n}")


def _adopt(key: str, repo: str, source: str | None, yes: bool) -> None:
    svc = _service()
    plan = _run(svc.plan_adopt, key, repo, source=source)
    for line in plan.describe():
        typer.echo(line)
    if not yes:
        if not sys.stdin.isatty():
            _fail("confirm the plan above with the user, then rerun with --yes")
        if not typer.confirm("proceed?", default=True):
            raise typer.Exit(1)
    res = _run(svc.adopt, key, plan)
    link = res.link
    typer.echo(f"attached {link.repo} → {link.worktree_path} (branch {link.branch})")
    typer.echo(f"work in {link.worktree_path} (stay on branch {link.branch}); CLAUDE.md repo table updated")
    for n in res.notes:
        typer.echo(f"note: {n}")


@app.command("remove-repo")
def remove_repo(key: str, repo: str, force: bool = False) -> None:
    """Detach a repo (only if it has no uncommitted changes or commits of its own, unless --force)."""
    _run(_service().remove_repo, key, repo, force=force)
    typer.echo(f"removed {repo} from {key}")


@app.command("open")
def open_cmd(ref: str) -> None:
    """Switch to (or attach) a workstream's session; resumes it if it stopped."""
    svc = _service()
    ws = _run(svc.resolve, svc.db.connect(), ref)
    _run(svc.open_, ws.key)


@app.command()
def resume(ref: str) -> None:
    """Restart a stopped session with the same conversation."""
    svc = _service()
    ws = _run(svc.resolve, svc.db.connect(), ref)
    _run(svc.resume, ws.key)
    typer.echo(f"{ws.key} running")


@app.command()
def archive(
    ref: str,
    force: Annotated[bool, typer.Option(help="Discard uncommitted/unpushed work")] = False,
    keep_branches: Annotated[bool, typer.Option(help="Don't delete merged branches")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
) -> None:
    """Stop the session and remove the worktrees (after a safety report)."""
    from . import view

    svc = _service()
    ws = _run(svc.resolve, svc.db.connect(), ref)
    ws, reports = _run(svc.cleanup_report, ws.key)
    typer.echo(f"{ws.label}:")
    for r in reports:
        state, _ = view.git_state(r.link, r.status, r.pr, after_pr=r.after_pr, in_base=r.in_base,
                                  others=r.others)
        typer.echo(f"  {r.link.repo:<28} {r.link.branch:<40} {state} · {r.describe_prs()}")
        for b in r.blockers:
            typer.secho(f"    ✗ {b}", fg="red")
    if any(r.blockers for r in reports) and not force:
        _fail("work would be lost; commit/push first or pass --force")
    if not yes and not typer.confirm("archive?", default=True):
        raise typer.Exit(1)
    for line in _run(svc.archive, ws.key, force=force, delete_branches=not keep_branches):
        typer.echo(line)


@app.command()
def rebase(ref: str, yes: Annotated[bool, typer.Option("--yes", "-y")] = False) -> None:
    """Rebase the branches that are behind their base; ones already on origin are force-pushed (with lease)."""
    svc = _service()
    ws = _run(svc.resolve, svc.db.connect(), ref)
    ws, steps = _run(svc.rebase_plan, ws.key)
    typer.echo(f"{ws.label}:")
    for s in steps:
        what = f"skipped: {s.skip}" if s.skip else (
            f"{s.behind} behind {s.link.base} → rebase" + (", then force-push" if s.pushed_at else ""))
        typer.echo(f"  {s.link.repo:<28} {s.link.branch:<40} {what}")
    if all(s.skip for s in steps):
        typer.echo("nothing to rebase")
        return
    if not yes and not typer.confirm("rebase?", default=True):
        raise typer.Exit(1)
    for line in _run(svc.rebase, ws.key):
        typer.echo(line)


@app.command()
def unarchive(
    ref: str,
    open_: Annotated[bool, typer.Option("--open", help="Resume the session and switch to it")] = False,
) -> None:
    """Restore an archived workstream: recreate its worktrees on the same branches."""
    svc = _service()
    ws = _run(svc.resolve, svc.db.connect(), ref, archived=True)
    for line in _run(svc.unarchive, ws.key):
        typer.echo(line)
    if open_:
        _run(svc.open_, ws.key)


STATUS_ICON = {"needs_you": "⚠", "working": "●", "your_turn": "◐", "intake": "✎", "stopped": "○",
               "archived": "·"}


def _ago(ts: float) -> str:
    s = int(time.time() - ts)
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{s // n}{unit}"
    return f"{s}s"


@app.command("ls")
def ls(
    all_: Annotated[bool, typer.Option("--all", "-a", help="Include archived")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    fetch: Annotated[bool, typer.Option("--fetch", "-f", help="Fetch each repo's base branch first")] = False,
) -> None:
    """List workstreams."""
    from . import fetcher, view

    if fetch:
        for path, err in fetcher.fetch_stale(0).items():
            if err:
                typer.secho(f"could not fetch {path}: {err}", fg="yellow", err=True)

    rows = view.load(include_archived=all_, git_status=True)
    if as_json:
        typer.echo(json.dumps([r.to_dict() for r in rows], indent=2))
        return
    if not rows:
        typer.echo("no workstreams — create one with `wm new`")
        return
    for r in rows:
        typer.echo(f"{STATUS_ICON.get(r.status, '?')} {r.ws.label:<40} {r.status_text:<34} {_ago(r.ws.status_at)}")
        for rr in r.repos:
            typer.echo(f"      {rr.link.repo:<26} {rr.link.branch:<40} {rr.git} · {rr.pr}")


@app.command()
def repos(query: Annotated[str | None, typer.Argument()] = None) -> None:
    """List (or fuzzy-match) repos under the code roots."""
    from . import repos as repos_mod
    from .config import get_config

    found = repos_mod.discover(get_config())
    if query:
        typer.echo(_run(repos_mod.match, query, found).name)
        return
    for r in found:
        typer.echo(f"{r.name:<32} {r.path}")


@app.command()
def branches(repo: str) -> None:
    """List local + remote branches of a repo."""
    from pathlib import Path

    from . import gitops
    from . import repos as repos_mod
    from .config import get_config

    r = _run(repos_mod.match, repo, repos_mod.discover(get_config()))
    names = sorted(set(gitops.local_branches(Path(r.path))) | set(gitops.remote_branches(Path(r.path))))
    typer.echo("\n".join(names))


@app.command()
def doctor() -> None:
    """Check required tools."""
    import shutil
    import subprocess
    from pathlib import Path

    from . import claudetrust
    from .config import get_config

    cfg = get_config()
    ok = True
    for tool, cmd, args, required in (("git", "git", ["--version"], True), ("tmux", "tmux", ["-V"], True),
                                      ("claude", cfg.claude_cmd, ["--version"], True),  # the command sessions run
                                      ("gh", "gh", ["--version"], False)):
        path = shutil.which(cmd)
        if not path:
            ok = ok and not required
            typer.secho(f"{'✗' if required else '!'} {tool}: {cmd} not found", fg="red" if required else "yellow")
            continue
        out = subprocess.run([path, *args], capture_output=True, text=True).stdout.splitlines()
        typer.echo(f"✓ {tool}: {out[0] if out else path}")
    typer.echo(f"  home: {cfg.home}\n  workstreams: {cfg.workstreams_dir}\n  code roots: "
               + ", ".join(map(str, cfg.code_roots))
               + (f"\n  single repos: {', '.join(map(str, cfg.repos))}" if cfg.repos else ""))
    if not claudetrust.is_trusted(cfg.workstreams_dir, Path.home() / claudetrust.STATE_FILE_NAME):
        typer.secho(f"! {cfg.workstreams_dir} is not trusted by Claude Code yet: wm trusts it when it next "
                    "starts a session.", fg="yellow")
    if not shutil.which("wm"):
        typer.secho("! `wm` is not on PATH; Claude sessions call it during intake", fg="yellow")
    from . import plugins

    problems = plugins.doctor_problems()
    unmounted = _unmounted(plugins.discover()[0], plugins.loaded())
    problems += [f"{name}: not mounted: {why}" for name, why in sorted(unmounted.items())]
    if problems:
        typer.echo("Plugins")
        for problem in problems:
            typer.secho(f"! {problem}", fg="yellow")
    from .config import load_github_inbox

    inbox_settings, inbox_problems = load_github_inbox()
    for problem in inbox_problems:  # an enabled inbox with a bad value is switched off, so these show regardless
        typer.secho(f"! github_inbox: {problem}", fg="yellow")
    if inbox_settings.enabled:
        if not shutil.which("gh"):
            typer.secho("! gh is not installed; the GitHub inbox needs it", fg="yellow")
        elif subprocess.run(["gh", "auth", "status", "--hostname", "github.com"],
                            capture_output=True).returncode != 0:
            typer.secho("! gh is not logged in to github.com", fg="yellow")
    if not ok:
        raise typer.Exit(1)


# ---------------------------------------------------------------------------- internal (hooks / tmux)


@app.command(hidden=True)
def hook(event: str) -> None:
    from . import hooks

    hooks.main(event)


@app.command("status-line", hidden=True)
def status_line(
    left: Annotated[str | None, typer.Option("--left")] = None,
    right: Annotated[bool, typer.Option("--right")] = False,
    title: Annotated[str | None, typer.Option("--title")] = None,
) -> None:
    from . import db

    conn = db.connect()
    if title is not None:
        if title == "home":
            typer.echo("wm dashboard")
            return
        ws = db.get_workstream(conn, title)
        typer.echo(ws.label if ws else title)
        return
    if left is not None:
        if left == "home":
            typer.echo("wm · dashboard")
            return
        ws = db.get_workstream(conn, left)
        if ws and db.unseen(conn, ws):  # tmux draws this for each terminal showing the session: you're looking
            db.mark_seen(conn, ws.key, time.time())
        if ws:
            drift = "  ⚠ drift" if ws.drift else ""
            typer.echo(f"{ws.label} · {ws.status.replace('_', ' ')}{drift}")
        else:
            typer.echo(left)
        return
    if right:
        active = db.list_workstreams(conn)
        n_need = sum(ws.status == db.NEEDS_YOU for ws in active)
        n_turn = sum(ws.status == db.YOUR_TURN for ws in active)
        parts = []
        if n_need:
            parts.append(f"#[fg=colour208,bold]⚠ {n_need} need you#[default]")
        if n_turn:
            parts.append(f"◐ {n_turn} your turn")
        typer.echo("  ".join(parts))


@app.command("next", hidden=True)
def next_(
    client: Annotated[str | None, typer.Option("--client")] = None,
    current: Annotated[str | None, typer.Option("--current")] = None,
) -> None:
    """Switch to the workstream that has waited longest for you."""
    from . import db, tmux

    conn = db.connect()
    live = tmux.sessions()
    order = {db.NEEDS_YOU: 0, db.YOUR_TURN: 1}
    candidates = sorted(
        (ws for ws in db.list_workstreams(conn) if ws.status in order and ws.key in live and ws.key != current),
        key=lambda ws: (order[ws.status], ws.status_at),
    )
    if not candidates:
        tmux.run("display-message", *(["-c", client] if client else []), "nothing needs you", check=False)
        return
    tmux.switch_client(candidates[0].key, client)


inbox_app = typer.Typer(help="Start workstreams from GitHub issues.", no_args_is_help=True,
                        context_settings={"help_option_names": ["-h", "--help"]})
app.add_typer(inbox_app, name="inbox")


@inbox_app.command("check")
def inbox_check(
    as_json: Annotated[bool, typer.Option("--json", help="Print the outcomes as a JSON list.")] = False,
) -> None:
    """One pass over your GitHub issues: start a workstream for each new one you wrote, are assigned and labelled."""
    import dataclasses
    import json

    from . import inbox_github
    from .config import load_github_inbox

    settings, problems = load_github_inbox()
    if problems:
        typer.echo("GitHub inbox is not set up correctly; run wm doctor")
        return
    if not settings.active:
        typer.echo("GitHub inbox is off")
        return
    try:
        outcomes = inbox_github.check(settings)
    except inbox_github.Busy:
        typer.echo("another check is running")
        return
    except inbox_github.GhError as e:
        typer.secho(str(e), fg="red", err=True)
        raise typer.Exit(1) from None
    if as_json:
        typer.echo(json.dumps([dataclasses.asdict(o) for o in outcomes], indent=2))
        return
    for o in outcomes:
        typer.echo(f"{o.kind} {o.url} {o.key or '-'} {o.detail}")


plugins_app = typer.Typer(
    help="List plugins, turn them on or off.", invoke_without_command=True, no_args_is_help=False,
    context_settings={"help_option_names": ["-h", "--help"]},
)
app.add_typer(plugins_app, name="plugins")


@plugins_app.callback()
def plugins_list(ctx: typer.Context) -> None:
    """With no command: list plugins."""
    if ctx.invoked_subcommand is not None:
        return
    from . import plugins

    lps = plugins.loaded()  # first, so that skipped() has the plugins that fail to load
    on = {lp.manifest.name for lp in lps}
    failed = {s.name: s.reason for s in plugins.skipped()}
    manifests, skipped = plugins.discover()
    unmounted = {name: f"not mounted: {why}" for name, why in _unmounted(manifests, lps).items()}
    rows = [(m.name, "on", m.version, unmounted.get(m.name, "")) if m.name in on
            else (m.name, "skipped", m.version, failed.get(m.name, "")) for m in manifests]
    rows += [(s.name, "off" if s.reason == "turned off" else "skipped", "", s.reason) for s in skipped]
    for name, status, version, reason in sorted(rows):
        typer.echo("  ".join(part for part in (name, status, version, reason if status != "off" else "") if part))


def _set_plugin(name: str, on: bool) -> None:
    from . import plugins
    from .plugin import PluginError

    manifests, skipped = plugins.discover()
    if name not in {m.name for m in manifests} | {s.name for s in skipped}:
        _fail(f"no plugin named '{name}'")
    try:
        plugins.set_enabled(name, on)
    except PluginError as e:
        _fail(str(e))


@plugins_app.command("on")
def plugins_on(name: str) -> None:
    """Turn a plugin on."""
    _set_plugin(name, True)


@plugins_app.command("off")
def plugins_off(name: str) -> None:
    """Turn a plugin off."""
    _set_plugin(name, False)


@app.command(hidden=True)
def dashboard() -> None:
    from .tui import run

    run()


@app.command("app-server", hidden=True)
def app_server() -> None:
    """Backend of the native macOS app: JSON lines on stdin/stdout."""
    from .server import main as serve

    serve()


def _core_commands() -> set[str]:
    """Core command names, read from what is registered on `app` without building the click tree (that costs every
    `wm` invocation, `wm hook` included, several milliseconds)."""
    commands = {c.name or c.callback.__name__.lower().replace("_", "-") for c in app.registered_commands}
    groups = {g.name or g.typer_instance.info.name for g in app.registered_groups}
    return (commands | groups) - {None}


def _cli_problem(cli: object) -> str | None:
    """Why a plugin's registered app can't be mounted, or None. Typer builds the click tree lazily, so build it here
    rather than inside `app()`, where a broken plugin would take every `wm` command down with it."""
    import typer.main

    if not isinstance(cli, typer.Typer):
        return f"api.cli was given {type(cli).__name__}, not a typer.Typer"
    try:
        typer.main.get_command(cli)
    except Exception as e:
        return f"its command line is broken: {type(e).__name__}: {e}"
    return None


def _unmounted(manifests: list, lps: list) -> dict[str, str]:
    """Why each of the loaded plugins `lps` has no `wm <command>`, by plugin name: its command is a core command's
    name, a plugin earlier by name has the same command, or its command line can't be built."""
    core = _core_commands()
    names = {lp.manifest.name for lp in lps}
    out: dict[str, str] = {}
    owner: dict[str, str] = {}
    for m in manifests:  # in name order: the first plugin with a command has it
        if not m.command:
            continue
        if m.command in core:
            why = f"command '{m.command}' is a core command"
        elif m.command in owner:
            why = f"command '{m.command}' is also the {owner[m.command]} plugin's"
        else:
            owner[m.command] = m.name
            continue
        if m.name in names:
            out[m.name] = why
    for lp in lps:
        cli = lp.api.registered.cli
        if lp.manifest.name not in out and cli is not None and (why := _cli_problem(cli)):
            out[lp.manifest.name] = why
    return out


def _mount_plugins(args: list[str]) -> None:
    """Mount plugin commands as `wm <command>`. Only what the invocation needs is imported: a core command (`ls`,
    `hook`, ...) loads nothing; `wm <command>` loads the plugin that has it (the first by name); no command or --help
    loads all, to list them."""
    if args and args[0] == "hook":  # on every tool call: as fast as it was before plugins
        return
    if args and args[0] in _core_commands():
        return
    from . import plugins
    from .plugin import PluginError

    listing = not args or args[0] in ("-h", "--help")
    manifests, _ = plugins.discover()
    if listing:
        found = plugins.loaded()
    else:
        m = next((m for m in manifests if m.command == args[0]), None)
        if m is None:
            return  # not a command: the usual "No such command"
        found = plugins.loaded(name=m.name)
        if not found:
            reason = next((s.reason for s in plugins.skipped() if s.name == m.name), "it did not load")
            raise PluginError(f"plugin {m.name} is skipped: {reason}")
    unmounted = _unmounted(manifests, found)
    for lp in found:
        command, cli = lp.manifest.command, lp.api.registered.cli
        if cli is None or not command:
            continue
        if problem := unmounted.get(lp.manifest.name):
            if listing:
                plugins.log(f"{lp.manifest.name}: not mounted: {problem}")
                continue
            raise PluginError(f"plugin {lp.manifest.name}: {problem}")
        app.add_typer(cli, name=command, rich_help_panel="Plugins")


def main() -> None:
    from .plugin import PluginError

    try:
        _mount_plugins(sys.argv[1:])
        app(prog_name="wm")  # also when run as `python -m agentmgr`, as the Mac app's wm is
    except PluginError as e:
        typer.secho(f"error: {e}", fg="red", err=True)
        sys.exit(1)


if __name__ == "__main__":
    sys.exit(main())

"""Workstream service: the only place that creates folders, worktrees, branches and sessions."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import sys
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import claudetrust, db, gitops, naming, plugins, repos, templates, tmux
from .config import Config, get_config, reserved_env_key


class WorkstreamError(RuntimeError):
    pass


class AlreadyExists(WorkstreamError):
    """`new` found a workstream already holding the external id or working on the branch; `ws` is that workstream.
    `what` completes a sentence about it: "already holds external id 'x'"."""

    def __init__(self, what: str, ws: db.Workstream):
        super().__init__(f"{ws.key} {what}")
        self.ws = ws


class BranchOnOrigin(WorkstreamError):
    """add_repo's generated branch name is already on origin and may not be this workstream's."""


# ---------------------------------------------------------------------------- helpers


def _conn():
    return db.connect()


def require(conn, key: str) -> db.Workstream:
    ws = db.get_workstream(conn, key.upper()) or db.get_workstream(conn, key)
    if not ws:
        raise WorkstreamError(f"no workstream {key!r}")
    if ws.status == db.ARCHIVED:
        raise WorkstreamError(f"workstream {ws.key} is archived")
    return ws


def resolve(conn, ref: str, archived: bool = False) -> db.Workstream:
    """Find an active (or, with `archived`, an archived) workstream by key, ticket or (partial) name."""
    ref_l = ref.lower()
    kind = "archived" if archived else "active"
    pool = [ws for ws in db.list_workstreams(conn, include_archived=archived)
            if (ws.status == db.ARCHIVED) == archived]
    for ws in pool:
        if ref_l in (ws.key.lower(), (ws.ticket or "").lower()):
            return ws
    hits = [ws for ws in pool if ws.name and ref_l in ws.name]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise WorkstreamError(f"{ref!r} is ambiguous: {', '.join(w.label for w in hits)}")
    raise WorkstreamError(f"no {kind} workstream matches {ref!r}")


def regenerate(conn, ws: db.Workstream, cfg: Config | None = None, pending_repos: list[str] | None = None):
    cfg = cfg or get_config()
    ws = db.get_workstream(conn, ws.key) or ws
    links = db.list_repos(conn, ws.key)
    sections, replacements = plugins.claude_md_parts(ws, links)
    launch = db.get_launch(conn, ws.key)
    templates.write(
        ws,
        links,
        [r.name for r in repos.discover(cfg)],
        tmux.wm_executable(),
        [str(r) for r in cfg.checkouts],
        cfg.memory_dir,
        pending_repos,
        sections,
        replacements,
        launch.deny_tools,
        launch.ask_tools,
    )
    _update_symlink(ws, cfg)


APP_WM = ".app/Contents/Resources/wm/bin/wm"  # where the Mac app keeps its wm
VOLUMES = "/Volumes/"  # where disk images mount


def _about_to_vanish(wm: str) -> bool:
    """A copy of the app on a disk image or translocated by macOS: the rule of the app's
    `ShellEnvironment.runningFromTemporaryPlace`."""
    return wm.startswith(VOLUMES) or "/AppTranslocation/" in wm


def repoint_hooks() -> list[str]:
    """Regenerate the workstreams whose hooks call a wm that is gone (the Mac app was moved, say): a hook that can't
    run blocks nothing, so their guardrails would be off. From the Mac app, also those calling a copy of it that is
    about to vanish: one on its disk image, soon ejected, or translocated by macOS. Another installed copy (a test
    build, an older install) keeps its hooks. Returns their keys; one that fails is logged to stderr and left out."""
    here = tmux.wm_executable()
    conn = _conn()
    fixed = []
    for ws in db.list_workstreams(conn):
        try:
            hooks = json.loads((ws.path / ".claude" / "settings.json").read_text())["hooks"]
            wm = shlex.split(next(iter(hooks.values()))[0]["hooks"][0]["command"])[0]
        except (OSError, ValueError, KeyError, IndexError, StopIteration):
            continue
        if not os.access(wm, os.X_OK) or (tmux.bundled() and wm != here and wm.endswith(APP_WM)
                                          and _about_to_vanish(wm)):
            try:
                regenerate(conn, ws)
            except Exception as e:  # noqa: BLE001 - it runs plugin code; one workstream mustn't leave the rest broken
                print(f"repoint hooks: {ws.key}: {type(e).__name__}: {e}", file=sys.stderr)
                continue
            fixed.append(ws.key)
    return fixed


def _update_symlink(ws: db.Workstream, cfg: Config) -> None:
    # remove stale links pointing at this folder, then create the current one
    for p in cfg.workstreams_dir.iterdir():
        if p.is_symlink() and p.resolve() == ws.path.resolve():
            p.unlink()
    link = naming.symlink_name(ws.key, ws.ticket, ws.name)
    if link:
        target = cfg.workstreams_dir / link
        if not target.exists():
            target.symlink_to(ws.path.name)


# ---------------------------------------------------------------------------- new


MAX_EXTERNAL_ID = 200


def _check_external_id(external_id: str) -> None:
    if not 0 < len(external_id) <= MAX_EXTERNAL_ID:
        raise WorkstreamError(f"the external id must be 1 to {MAX_EXTERNAL_ID} characters")


def split_repo_query(query: str) -> tuple[str, str | None]:
    repo_query, at, branch = query.partition("@")
    if at and not branch:
        raise WorkstreamError(f"{query!r} has no branch after '@'")
    return repo_query, branch or None


TASK_FILE_PROMPT = f"{templates.TASK_FILE} is written. Start on it now."

# The choices `claude --help` lists for --permission-mode (checked against Claude Code 2.1). Checked here so a typo
# fails before a workstream is made instead of killing its session; update this when claude adds or drops a mode.
PERMISSION_MODES = ("acceptEdits", "auto", "bypassPermissions", "manual", "dontAsk", "plan")


def check_permission_mode(mode: str) -> None:
    if mode not in PERMISSION_MODES:
        raise WorkstreamError(f"permission mode {mode!r} is not one of {', '.join(PERMISSION_MODES)}")


def _read_task_file(task_file: Path) -> str:
    if not task_file.is_file():
        raise WorkstreamError(f"task file {task_file} does not exist")
    try:
        return task_file.read_text(encoding="utf-8")
    except UnicodeDecodeError as e:
        raise WorkstreamError(f"task file {task_file} is not UTF-8 text") from e
    except OSError as e:
        raise WorkstreamError(f"can't read task file {task_file}: {e}") from e


def _task_file_text(text: str, key: str, ticket: str | None, name: str | None) -> str:
    if text.startswith(("---\n", "---\r\n")):
        return text
    return f"---\nkey: {key}\nticket: {ticket or ''}\nname: {name}\n---\n{text}"


def _on_branch(conn, repo_name: str, branch: str, external_id: str | None) -> None:
    """AlreadyExists if an active workstream is on the repo's branch. It also gets the caller's id, so the next call
    finds it by id; unless another workstream holds the id, when it is left where it is."""
    holder = db.find_on_branch(conn, repo_name, branch)
    if holder is None:
        return
    if external_id:
        with contextlib.suppress(db.ExternalIdTaken):
            db.add_external_id(conn, holder.key, external_id)
    raise AlreadyExists(f"is already working on {repo_name} branch {branch}", holder)


def new(ticket: str | None = None, name: str | None = None, repo_queries: list[str] | None = None,
        task: str | None = None, launch: bool = True, external_id: str | None = None,
        task_file: Path | None = None, launch_settings: db.Launch | None = None) -> db.Workstream:
    cfg = get_config()
    conn = _conn()
    split_queries = [split_repo_query(q) for q in (repo_queries or [])]
    if external_id is not None:
        _check_external_id(external_id)
    if task_file and not name:
        raise WorkstreamError("--task-file needs --name")
    if any(branch for _, branch in split_queries) and not name:
        raise WorkstreamError("a repo given as NAME@BRANCH needs --name")
    if launch_settings and launch_settings.permission_mode:
        check_permission_mode(launch_settings.permission_mode)
    # A repeat call returns the existing workstream before anything else can fail: no session tools on PATH, or a
    # repo no longer under the code roots. The branch check first takes the repo as named, then as matched below.
    if external_id and (holder := db.find_by_external_id(conn, external_id)):
        raise AlreadyExists(f"already holds external id {external_id!r}", holder)
    for repo_query, branch in split_queries:
        if branch:
            _on_branch(conn, repo_query, branch, external_id)

    # validate repos up front so a typo fails before anything is created
    available = repos.discover(cfg)
    matched = [repos.match(q, available) for q, _ in split_queries]
    branches = [branch for _, branch in split_queries]
    for repo, branch in zip(matched, branches, strict=True):
        if branch:
            _on_branch(conn, repo.name, branch, external_id)

    task_text = _read_task_file(task_file) if task_file else None
    start_prompt = task or (TASK_FILE_PROMPT if task_file else None)
    if launch_settings and launch_settings.asks_until_takeover and not launch_settings.ask_tools:
        raise WorkstreamError("--asks-until-takeover needs at least one --ask-tool")
    if launch_settings and (launch_settings.asks_until_takeover or launch_settings.away):
        launch_settings = replace(launch_settings, start_prompt=start_prompt)
    if launch:
        _check_session_tools()  # before anything is made for a session that can't start
    cfg.workstreams_dir.mkdir(parents=True, exist_ok=True)
    ticket = naming.normalize_ticket(ticket) if ticket else None
    name = naming.normalize_name(name) if name else None

    if ticket:
        _ensure_ticket_free(conn, ticket)
        key = ticket
        if db.get_workstream(conn, key):
            raise WorkstreamError(f"{key} was used by an archived workstream; pick another key")
    else:
        key = naming.auto_key(db.next_counter(conn, "ws"))
        while db.get_workstream(conn, key) or (cfg.workstreams_dir / key).exists():
            key = naming.auto_key(db.next_counter(conn, "ws"))

    folder = cfg.workstreams_dir / key
    if folder.exists():
        raise WorkstreamError(f"{folder} already exists")

    now = time.time()
    ws = db.Workstream(
        key=key, ticket=ticket, name=name, session_id=str(uuid.uuid4()), folder=str(folder),
        status=db.INTAKE, status_reason=None, status_at=now, created_at=now, archived_at=None,
    )
    folder.mkdir(parents=True)
    try:
        db.insert_workstream(conn, ws)
        if external_id:
            try:
                db.add_external_id(conn, key, external_id)
            except db.ExternalIdTaken as taken:  # another `new` with the same id got there first
                holder = db.get_workstream(conn, taken.key)
                if holder is None:
                    raise WorkstreamError(
                        f"external id {external_id!r} was taken by another workstream that no longer exists; retry"
                    ) from taken
                raise AlreadyExists(f"already holds external id {external_id!r}", holder) from taken
        if launch_settings:
            db.set_launch(conn, key, launch_settings)
        if task_text is not None:
            (folder / templates.TASK_FILE).write_text(_task_file_text(task_text, key, ticket, name), encoding="utf-8")
        pending = [r.name for r in matched]
        if name:
            for r, branch in zip(matched, branches, strict=True):
                try:
                    add_repo(key, r.name, branch=branch, allow_foreign_branch=bool(branch), conn=conn,
                             regenerate_files=False)
                except BranchOnOrigin as e:
                    branch = naming.branch_name(key, ticket, name)
                    raise WorkstreamError(
                        f"branch {branch} already exists on origin in {r.name}, perhaps someone else's, so nothing was "
                        f"created. Choose a different name, or create the workstream without {r.name} and continue "
                        f"that branch with `wm add-repo <key> {r.name} --branch {branch}` if it is yours."
                    ) from e
            pending = []
        regenerate(conn, ws, cfg, pending_repos=pending)
        if launch:
            start_session(ws, initial_prompt=start_prompt)
    except BaseException:
        _rollback_new(conn, ws)
        raise
    return db.get_workstream(conn, key)


def _ensure_ticket_free(conn, ticket: str) -> None:
    # The app's New Workstream sheet mirrors this check and the archived-key one in new() (macos/.../Sheets.swift)
    for ws in db.list_workstreams(conn):
        if ws.ticket == ticket or ws.key == ticket:
            raise WorkstreamError(f"ticket {ticket} is already used by active workstream {ws.key}")


def _rollback_new(conn, ws: db.Workstream) -> None:
    for link in db.list_repos(conn, ws.key):
        _remove_worktree(link, force=True, delete_branch=link.created_branch)
    conn.execute("DELETE FROM repos WHERE ws_key = ?", (ws.key,))
    db.delete_extra(conn, ws.key)
    conn.execute("DELETE FROM workstreams WHERE key = ?", (ws.key,))
    tmux.kill_session(ws.key)
    cfg = get_config()
    for p in cfg.workstreams_dir.iterdir():
        if p.is_symlink() and p.resolve() == ws.path.resolve():
            p.unlink()
    shutil.rmtree(ws.path, ignore_errors=True)


# The native app's first-launch example: an empty workstream, ready to archive, to show how archiving works.
EXAMPLE_KEY = "EXAMPLE-1"
EXAMPLE_TASK = """\
---
key: EXAMPLE-1
ticket: EXAMPLE-1
name: archive me
---
## Goal
Show how a finished workstream is archived. This one has no repos and no Claude session.
## Done when
- [ ] Archived from the sidebar; it then shows under Archived, where it could be restored.
"""


def is_example(ws: db.Workstream) -> bool:
    return ws.key == EXAMPLE_KEY


def new_example() -> db.Workstream | None:
    """Create the example workstream, unless it was ever created (archived counts): None then."""
    conn = _conn()
    if db.get_workstream(conn, EXAMPLE_KEY):
        return None
    ws = new(ticket=EXAMPLE_KEY, name="archive me", launch=False)
    (ws.path / templates.TASK_FILE).write_text(EXAMPLE_TASK)
    regenerate(conn, ws)  # CLAUDE.md imports TASK.md now
    return ws


# ---------------------------------------------------------------------------- takeover


TAKEN_OVER_NOTE = ("[wm] The user has joined this session, so the ask rules the workstream was started with "
                   "(`permissions.ask` in .claude/settings.json) are gone. Work with the user as in any workstream.")


ARRIVED_NOTE = ("[wm] The user has joined this session. Steps that were declined while they were away will now ask "
                "them for approval when you run them.")


def take_over(conn, ws: db.Workstream, prompt: str) -> str | None:
    """The user typed a prompt into the session. If its ask rules last only until takeover, or it was started while the
    user was away, and this is not the prompt wm started the session with, the user has taken over: drop the ask rules
    (from settings.json now and from every later regeneration) and stop declining permission prompts. Returns the note
    for Claude when that happened."""
    launch = db.get_launch(conn, ws.key)
    if not (launch.asks_until_takeover or launch.away):
        return None
    if launch.start_prompt is not None and prompt.strip() == launch.start_prompt.strip():
        return None
    if not launch.asks_until_takeover:
        db.set_launch(conn, ws.key, replace(launch, away=False, start_prompt=None))
        return ARRIVED_NOTE
    db.set_launch(conn, ws.key, replace(launch, ask_tools=[], asks_until_takeover=False, away=False,
                                        start_prompt=None))
    try:
        regenerate(conn, ws)
    except BaseException:
        db.set_launch(conn, ws.key, launch)  # settings.json still asks: the next prompt tries again
        raise
    return TAKEN_OVER_NOTE


# ---------------------------------------------------------------------------- set


_ISSUE = re.compile(r"^([\w.-]+/[\w.-]+)#(\d+)$")


def comment(key: str, body: str) -> str:
    """Post `body` on the GitHub issue the inbox started the workstream from, as recorded in its launch settings.
    The target comes from there and never from the caller or the external ids, which `wm set` can change. Returns
    what `gh` printed (the comment's URL)."""
    from . import gh

    if not body.strip():
        raise WorkstreamError("the comment is empty")
    conn = _conn()
    ws = require(conn, key)
    issue = db.get_launch(conn, ws.key).issue
    m = _ISSUE.match(issue or "")
    if m is None:
        raise WorkstreamError(f"workstream {ws.key} was not started from a GitHub issue")
    proc = gh.run(["issue", "comment", m[2], "--repo", m[1], "--body-file", "-"], stdin=body)
    if proc.returncode != 0:
        raise WorkstreamError(f"gh could not comment on {issue}: {(proc.stderr or proc.stdout).strip()}")
    return proc.stdout.strip()


def set_(key: str, name: str | None = None, ticket: str | None = None, external_id: str | None = None,
         remove_external_id: str | None = None, clear_launch: bool = False) -> tuple[db.Workstream, list[str]]:
    """Set name and/or ticket, add or remove an external id, clear the launch settings. Returns (workstream, notes).
    Without a name or ticket it works on archived workstreams too: the ids that need freeing are often the ones
    archived workstreams still hold."""
    conn = _conn()
    if name is None and ticket is None and external_id is None and remove_external_id is None and not clear_launch:
        raise WorkstreamError(
            "nothing to set: pass --name, --ticket, --external-id, --remove-external-id and/or --clear-launch")
    for given in (external_id, remove_external_id):
        if given is not None:
            _check_external_id(given)
    if external_id is not None and external_id == remove_external_id:
        raise WorkstreamError("--external-id and --remove-external-id name the same id")
    if name is None and ticket is None:
        ws = db.get_workstream(conn, key.upper()) or db.get_workstream(conn, key)
        if not ws:
            raise WorkstreamError(f"no workstream {key!r}")
    else:
        ws = require(conn, key)
    fields: dict = {}
    notes: list[str] = []
    if name is not None:
        fields["name"] = naming.normalize_name(name)
    if ticket is not None:
        t = naming.normalize_ticket(ticket)
        if t != ws.ticket:
            _ensure_ticket_free(conn, t)
        fields["ticket"] = t
    if remove_external_id is not None:
        holder = db.find_by_external_id(conn, remove_external_id)
        if holder is not None and holder.key != ws.key:
            raise WorkstreamError(f"external id {remove_external_id!r} is held by {holder.key}, not {ws.key}")
    if external_id is not None:  # the last step that can fail, so a failure leaves everything as it was
        try:
            db.add_external_id(conn, ws.key, external_id)
        except db.ExternalIdTaken as taken:
            raise WorkstreamError(f"external id {external_id!r} is already held by {taken.key}") from taken
    if remove_external_id is not None and not db.remove_external_id(conn, ws.key, remove_external_id):
        notes.append(f"{ws.key} did not hold external id {remove_external_id!r}; nothing removed")
    if clear_launch:
        db.clear_launch(conn, ws.key)
    if fields:
        links = db.list_repos(conn, ws.key)
        if links:
            notes.append(
                "branches already created keep their names: " + ", ".join(f"{r.repo}:{r.branch}" for r in links)
            )
        db.update_workstream(conn, ws.key, **fields)
    ws = db.get_workstream(conn, ws.key)
    if (fields or clear_launch) and ws.status != db.ARCHIVED:  # unarchive regenerates the files of an archived one
        regenerate(conn, ws)
    return ws, notes


def find_external(external_id: str) -> db.Workstream | None:
    return db.find_by_external_id(_conn(), external_id)


def describe_for_callers(ws: db.Workstream) -> dict:
    """What `wm find --json` prints: the workstream's ids and stored launch settings with its key and folder."""
    conn = _conn()
    return {"key": ws.key, "archived": ws.status == db.ARCHIVED, "folder": ws.folder,
            "external_ids": db.get_external_ids(conn, ws.key), "launch": db.get_launch(conn, ws.key).to_dict()}


def find_branch(repo_query: str, branch: str) -> db.Workstream | None:
    repo = repos.match(repo_query, repos.discover(get_config()))
    return db.find_on_branch(_conn(), repo.name, branch)


# ---------------------------------------------------------------------------- repos


@dataclass
class AddResult:
    link: db.RepoLink
    created_branch: bool
    notes: list[str] = field(default_factory=list)


def add_repo(key: str, query: str, branch: str | None = None, allow_foreign_branch: bool = False,
             conn=None, regenerate_files: bool = True) -> AddResult:
    cfg = get_config()
    conn = conn or _conn()
    ws = require(conn, key)
    if not ws.name:
        raise WorkstreamError(
            f"workstream {ws.key} has no name yet; run `wm set {ws.key} --name \"<3 words>\"` first "
            "(the branch name is derived from it)"
        )
    repo = repos.match(query, repos.discover(cfg))
    if any(r.repo == repo.name for r in db.list_repos(conn, ws.key)):
        raise WorkstreamError(f"{repo.name} is already attached to {ws.key}")

    notes: list[str] = []
    try:
        gitops.fetch(repo.path)
    except gitops.GitError as e:
        notes.append(f"fetch failed, using local refs: {e}")
    base = gitops.default_base(repo.path)

    if branch:
        if not allow_foreign_branch and not naming.branch_carries_id(branch, ws.key, ws.ticket):
            raise WorkstreamError(
                f"branch {branch!r} does not contain {ws.ticket or ws.key}; "
                "pass --allow-foreign-branch if this is intended"
            )
        exists_local = gitops.branch_exists(repo.path, branch)
        if not exists_local and branch not in gitops.remote_branches(repo.path):
            raise WorkstreamError(f"branch {branch!r} does not exist in {repo.name} (local or origin)")
        create_from = None
        created = False
    else:
        branch = naming.branch_name(ws.key, ws.ticket, ws.name)
        if gitops.branch_exists(repo.path, branch):
            create_from, created = None, False
            notes.append(f"reusing existing local branch {branch}")
        elif branch in gitops.remote_branches(repo.path):
            # Maybe someone else's (another developer's wm hands out the same WS-<n> keys, or a colleague used the
            # same ticket and name), maybe yours from another machine. Don't build on it unless the user decides to.
            raise BranchOnOrigin(
                f"branch {branch} already exists on origin in {repo.name}, perhaps someone else's. Ask the user: "
                f"if it is theirs to continue, run `wm add-repo {key} {repo.name} --branch {branch}`; otherwise "
                f"give the workstream a different name (`wm set {key} --name ...`) and add the repo again."
            )
        else:
            create_from, created = base, True

    if where := gitops.checked_out_at(repo.path, branch):
        raise WorkstreamError(
            f"branch {branch} is already checked out at {where}; switch that checkout to another branch first"
        )

    wt_path = ws.path / repo.name
    if wt_path.exists():
        raise WorkstreamError(f"{wt_path} already exists")
    gitops.worktree_add(repo.path, wt_path, branch, create_from=create_from)

    link = db.RepoLink(
        ws_key=ws.key, repo=repo.name, repo_path=str(repo.path), worktree_path=str(wt_path),
        branch=branch, base=base, created_branch=created, added_at=time.time(),
    )
    try:
        db.insert_repo(conn, link)
        if regenerate_files:
            regenerate(conn, ws, cfg)
    except BaseException:
        _remove_worktree(link, force=True, delete_branch=created)
        db.delete_repo(conn, ws.key, repo.name)
        raise
    return AddResult(link, created, notes)


@dataclass
class AdoptPlan:
    repo: repos.Repo
    source: Path  # checkout the work currently lives in
    source_is_main: bool
    branch: str  # branch the worktree will be on
    take_branch: bool  # True: move the source's branch; False: create `branch` from the source's HEAD
    free_to: str | None  # what the source switches to afterwards (default branch, or None = detached HEAD)
    dirty: bool
    base: str

    def describe(self) -> list[str]:
        where = "main checkout" if self.source_is_main else "worktree"
        lines = [f"{self.repo.name}: adopt work from the {where} {self.source}"]
        if self.dirty:
            lines.append("  - stash uncommitted + untracked changes there (ignored files like .env stay behind)")
        if self.take_branch:
            to = f"switch it to {self.free_to}" if self.free_to else "detach its HEAD"
            lines.append(f"  - free branch {self.branch} there ({to})")
        else:
            lines.append(f"  - create branch {self.branch} from its current commit")
        lines.append(f"  - create the worktree on {self.branch}" + (" and apply the changes" if self.dirty else ""))
        return lines


def plan_adopt(key: str, query: str, source: str | None = None, allow_foreign_branch: bool = True,
               conn=None) -> AdoptPlan:
    """Work out how to move in-progress work (a branch and/or uncommitted changes) into the workstream."""
    cfg = get_config()
    conn = conn or _conn()
    ws = require(conn, key)
    if not ws.name:
        raise WorkstreamError(f"workstream {ws.key} has no name yet; run `wm set {ws.key} --name ...` first")
    repo = repos.match(query, repos.discover(cfg))
    if any(r.repo == repo.name for r in db.list_repos(conn, ws.key)):
        raise WorkstreamError(f"{repo.name} is already attached to {ws.key}")
    src = Path(source).expanduser().resolve() if source else repo.path
    known = {wt.path.resolve() for wt in gitops.worktrees(repo.path)}
    if src not in known:
        raise WorkstreamError(f"{src} is not a checkout of {repo.name}")
    if op := gitops.operation_in_progress(src):
        raise WorkstreamError(f"a {op} is in progress in {src}; finish or abort it first")
    branch = gitops.current_branch(src)
    if branch is None:
        raise WorkstreamError(f"{src} is on a detached HEAD; check out the branch with your work first")
    for other in db.list_workstreams(conn):
        if any(r.repo == repo.name and r.branch == branch for r in db.list_repos(conn, other.key)):
            raise WorkstreamError(f"branch {branch} is already attached to workstream {other.key}")

    try:
        gitops.fetch(repo.path)
    except gitops.GitError:
        pass
    base = gitops.default_base(repo.path)
    default_local = base.removeprefix("origin/")
    dirty = gitops.is_dirty(src)
    is_main = gitops.is_main_worktree(repo.path, src)

    if branch == default_local:
        if not dirty:
            raise WorkstreamError(
                f"{src} is on {branch} with no uncommitted changes: nothing to adopt; use `wm add-repo {ws.key} "
                f"{repo.name}`"
            )
        new_branch = naming.branch_name(ws.key, ws.ticket, ws.name)
        if gitops.branch_exists(repo.path, new_branch):
            raise WorkstreamError(f"branch {new_branch} already exists in {repo.name}")
        return AdoptPlan(repo, src, is_main, new_branch, False, None, dirty, base)

    if not allow_foreign_branch and not naming.branch_carries_id(branch, ws.key, ws.ticket):
        raise WorkstreamError(f"branch {branch!r} does not contain {ws.ticket or ws.key}")
    free_to = default_local if is_main else None
    if free_to and (where := gitops.checked_out_at(repo.path, free_to)):
        raise WorkstreamError(f"can't switch {src} to {free_to}: it is checked out at {where}")
    return AdoptPlan(repo, src, is_main, branch, True, free_to, dirty, base)


def adopt(key: str, plan: AdoptPlan, conn=None, regenerate_files: bool = True) -> AddResult:
    """Execute an AdoptPlan. On failure the source checkout is put back as it was."""
    conn = conn or _conn()
    ws = require(conn, key)
    src, repo_path = plan.source, plan.repo.path
    wt_path = ws.path / plan.repo.name
    if wt_path.exists():
        raise WorkstreamError(f"{wt_path} already exists")

    stash = gitops.stash_push(src, f"wm adopt {ws.key}") if plan.dirty else None
    freed = worktree_made = False
    try:
        if plan.take_branch:
            if plan.free_to:
                gitops.git(src, "switch", "--quiet", plan.free_to)
            else:
                gitops.git(src, "switch", "--quiet", "--detach")
            freed = True
            gitops.worktree_add(repo_path, wt_path, plan.branch, create_from=None)
        else:
            head = gitops.git(src, "rev-parse", "HEAD")
            gitops.worktree_add(repo_path, wt_path, plan.branch, create_from=head)
        worktree_made = True
        if stash:
            gitops.stash_apply(wt_path, stash)
    except BaseException:
        if worktree_made:
            gitops.worktree_remove(repo_path, wt_path, force=True)
            if not plan.take_branch:
                gitops.delete_branch(repo_path, plan.branch, force=True)
        if freed:
            gitops.git(src, "switch", "--quiet", plan.branch, check=False)
        if stash:
            gitops.git(src, "stash", "apply", "--index", stash, check=False)
            gitops.stash_drop(repo_path, stash)
        raise
    if stash:
        gitops.stash_drop(repo_path, stash)

    link = db.RepoLink(
        ws_key=ws.key, repo=plan.repo.name, repo_path=str(repo_path), worktree_path=str(wt_path),
        branch=plan.branch, base=plan.base, created_branch=not plan.take_branch, added_at=time.time(),
    )
    db.insert_repo(conn, link)
    if regenerate_files:
        regenerate(conn, ws)
    notes = [f"adopted from {src}" + (" including uncommitted changes" if plan.dirty else "")]
    if plan.take_branch:
        notes.append(f"{src} is now " + (f"on {plan.free_to}" if plan.free_to else "on a detached HEAD"))
    return AddResult(link, not plan.take_branch, notes)


def _remove_worktree(link: db.RepoLink, force: bool, delete_branch: bool) -> None:
    repo_path = Path(link.repo_path)
    if Path(link.worktree_path).exists():
        gitops.worktree_remove(repo_path, Path(link.worktree_path), force=force)
    else:
        gitops.git(repo_path, "worktree", "prune", check=False)
    if delete_branch and gitops.branch_exists(repo_path, link.branch):
        gitops.delete_branch(repo_path, link.branch, force=True)


def remove_repo(key: str, repo_name: str, force: bool = False) -> None:
    """Detach a repo. Without force, only when the worktree is clean and has no commits of its own."""
    conn = _conn()
    ws = require(conn, key)
    link = next((r for r in db.list_repos(conn, ws.key) if r.repo == repo_name), None)
    if not link:
        attached = ", ".join(r.repo for r in db.list_repos(conn, ws.key)) or "none"
        raise WorkstreamError(f"{repo_name} is not attached to {ws.key} (attached: {attached})")
    st = gitops.status(Path(link.worktree_path), link.base)
    if not force and (st.dirty or st.ahead_of_base):
        raise WorkstreamError(
            f"{repo_name} has {st.summary()}; refusing to remove (use --force to discard)"
        )
    _remove_worktree(link, force=force, delete_branch=link.created_branch and st.ahead_of_base == 0)
    db.delete_repo(conn, ws.key, repo_name)
    regenerate(conn, ws)


# ---------------------------------------------------------------------------- sessions


def claude_command(ws: db.Workstream, *, resume: bool, initial_prompt: str | None = None) -> list[str]:
    cfg = get_config()
    cmd = [cfg.claude_cmd]
    cmd += ["--resume", ws.session_id] if resume else ["--session-id", ws.session_id]
    cmd += ["--name", ws.label]
    launch = db.get_launch(_conn(), ws.key)
    extra = plugins.allowed_tools(ws, db.list_repos(_conn(), ws.key))
    repo_folders = [Path(r.worktree_path).name for r in db.list_repos(_conn(), ws.key)]
    cmd += ["--allowedTools", ",".join(templates.allowed_tools(ws, cfg.memory_dir, extra, launch.issue, repo_folders))]
    # one memory for all workstreams (the default is per folder, so per workstream)
    cmd += ["--settings", json.dumps({"autoMemoryDirectory": str(cfg.memory_dir)})]
    if mode := launch.permission_mode:
        cmd += ["--permission-mode", mode]
    if cfg.remote_control:
        cmd.append(f"--remote-control={ws.label}")  # one argument: a bare flag would take the prompt below as its name
    if initial_prompt:
        cmd.append(initial_prompt)
    return cmd


def parse_env(pairs: list[str]) -> dict[str, str]:
    env: dict[str, str] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise WorkstreamError(f"--env {pair!r} must look like NAME=value")
        if reserved_env_key(key):
            raise WorkstreamError(f"--env {key} is set by wm and can't be overridden")
        env[key] = value
    return env


def claude_missing() -> str | None:
    """Why no Claude session can start, if none can: the configured command isn't there. Without this check tmux
    starts the session, the shell can't find the command and the session ends at once, with nothing said."""
    cmd = get_config().claude_cmd
    if shutil.which(cmd):
        return None
    if cmd == "claude":
        return "Claude Code isn't installed: see claude.com/claude-code"
    return f"Claude Code isn't installed: {cmd} not found"  # claude_cmd, set in config.toml or the environment


def _check_session_tools() -> None:
    if not tmux.available():
        raise WorkstreamError("tmux is not installed (brew install tmux)")
    if reason := claude_missing():
        raise WorkstreamError(reason)


def start_session(ws: db.Workstream, initial_prompt: str | None = None, resume: bool = False) -> None:
    _check_session_tools()
    if tmux.has_session(ws.key):
        return
    claudetrust.ensure_trusted(get_config().workstreams_dir, Path.home() / claudetrust.STATE_FILE_NAME)
    tmux.prune_views()  # an app view whose session was killed by an older wm still runs the previous Claude
    tmux.new_session(
        ws.key, ws.path, claude_command(ws, resume=resume, initial_prompt=initial_prompt),
        env={**db.get_launch(_conn(), ws.key).env, "AGENTMGR_WS": ws.key, "PATH": session_path()},
    )


def session_path() -> str:
    """PATH for a Claude session, with a folder holding only a `wm` link first. Sessions are told to run `wm`; when
    it isn't on PATH (the wm inside the Mac app never is), Claude goes looking for it with `find ~`, which reads Music
    and Photos and has macOS ask for access in the app's name. Only the link, not wm's own folder: that is often a
    virtualenv's bin, whose python would then shadow the one the session's repos use."""
    bin_dir = get_config().home / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    link, wm = bin_dir / "wm", tmux.wm_executable()
    if not link.is_symlink() or os.readlink(link) != wm:
        link.unlink(missing_ok=True)
        link.symlink_to(wm)
    rest = [d for d in os.environ.get("PATH", "").split(os.pathsep) if d and d != str(bin_dir)]
    return os.pathsep.join([str(bin_dir), *rest])


def session_alive(ws: db.Workstream) -> bool:
    return tmux.has_session(ws.key)


def transcript_exists(ws: db.Workstream) -> bool:
    return (Path.home() / ".claude" / "projects" / naming.claude_slug(ws.path) / f"{ws.session_id}.jsonl").exists()


def resume(key: str, initial_prompt: str | None = None) -> db.Workstream:
    conn = _conn()
    ws = require(conn, key)
    if session_alive(ws):
        return ws
    regenerate(conn, ws)  # pick up template changes made since the workstream was created
    # a session that never got a first message has no transcript; start it fresh with the same id
    start_session(ws, initial_prompt=initial_prompt, resume=transcript_exists(ws))
    db.set_status(conn, ws.key, db.YOUR_TURN, "resumed")
    return db.get_workstream(conn, ws.key)


def open_(key: str) -> None:
    conn = _conn()
    ws = require(conn, key)
    if not session_alive(ws):
        resume(ws.key)
    tmux.open_session(ws.key)


# ---------------------------------------------------------------------------- rebase


@dataclass
class RebaseStep:
    link: db.RepoLink
    behind: int = 0
    skip: str | None = None  # why this repo is left alone
    pushed_at: str | None = None  # origin/<branch> before the rebase; force-pushed with this as the lease


def rebase_plan(key: str, fetch: bool = True) -> tuple[db.Workstream, list[RebaseStep]]:
    """What `rebase` would do in each repo of the workstream."""
    conn = _conn()
    ws = require(conn, key)
    if ws.status in (db.WORKING, db.NEEDS_YOU) and session_alive(ws):
        raise WorkstreamError(f"Claude is in the middle of a task in {ws.key}; rebase when it's your turn")
    from . import gh

    prs, branch_prs = db.get_prs(conn, ws.key), db.get_branch_prs(conn, ws.key)
    steps = []
    for link in db.list_repos(conn, ws.key):
        wt, remote = Path(link.worktree_path), f"origin/{link.branch}"
        if not wt.exists():
            steps.append(RebaseStep(link, skip="worktree missing"))
            continue
        if fetch:
            try:
                gitops.fetch(Path(link.repo_path))  # the base, and the branch itself so the push lease is current
            except gitops.GitError:
                pass  # go on with what we have: a stale lease makes the push fail rather than overwrite
        st = gitops.status(wt, link.base)
        pr = prs.get(link.repo)
        pushed = gitops.ref_exists(wt, remote)
        operation = gitops.operation_in_progress(wt)
        not_pulled = gitops.count_commits(wt, f"HEAD..{remote}") if pushed else 0
        if pr and pr.state == "merged":
            skip = "PR already merged"
        elif st.branch != link.branch:
            skip = f"on {st.branch or 'detached HEAD'} instead of {link.branch}"
        elif operation:
            skip = f"{operation} in progress"
        elif not st.behind_base:
            skip = f"up to date with {link.base}"
        elif st.dirty:
            skip = f"{st.dirty} uncommitted change(s)"
        elif not_pulled:
            skip = f"{not_pulled} commit(s) on {remote} that aren't local"
        elif st.ahead_of_base and not gitops.not_landed(wt, link.base, [], gh.repo_prs(
                link, pr, branch_prs.get(link.repo, [])).landed_heads()):
            skip = f"its changes are already in {link.base}"
        else:
            skip = None
        pushed_at = gitops.git(wt, "rev-parse", remote) if pushed and not skip else None
        steps.append(RebaseStep(link, st.behind_base, skip, pushed_at))
    return ws, steps


def rebase(key: str) -> list[str]:
    """Rebase each repo that is behind its base onto it, then force-push (with lease) the branches already on
    origin. A rebase that conflicts is aborted and handed to the Claude session. Returns log lines."""
    ws, steps = rebase_plan(key, fetch=False)  # the plan shown for confirmation already fetched
    log, conflicts = [], []
    for step in steps:
        if step.skip:
            continue
        link, wt = step.link, Path(step.link.worktree_path)
        try:
            files = gitops.rebase(wt, link.base)
        except gitops.GitError as e:
            log.append(f"{link.repo}: rebase failed, nothing changed ({e})")
            continue
        if files:
            conflicts.append((link, files))
            log.append(f"{link.repo}: conflicts in {', '.join(files)}; rebase aborted, nothing changed")
            continue
        line = f"{link.repo}: rebased onto {link.base}"
        if step.pushed_at:
            try:
                gitops.force_push_with_lease(wt, link.branch, step.pushed_at)
                line += ", force-pushed"
            except gitops.GitError as e:
                line += f", but not pushed: {e}"
        log.append(line)
    if conflicts:
        log.append(_ask_claude_to_rebase(ws, conflicts))
    return log


def _ask_claude_to_rebase(ws: db.Workstream, conflicts: list[tuple[db.RepoLink, list[str]]]) -> str:
    where = "; ".join(f"{Path(link.worktree_path).name}/ onto {link.base} ({', '.join(files)})"
                      for link, files in conflicts)
    prompt = (f"[wm] Rebasing hit conflicts, so wm aborted it and nothing changed: {where}. Please rebase these "
              "branches, resolve the conflicts, run the tests, then push (--force-with-lease if already on origin).")
    if session_alive(ws):
        tmux.send_text(ws.key, prompt)
        return "asked Claude to resolve the conflicts"
    resume(ws.key, initial_prompt=prompt)
    return "resumed the session and asked Claude to resolve the conflicts"


# ---------------------------------------------------------------------------- archive


@dataclass
class RepoReport:
    link: db.RepoLink
    status: gitops.Status | None
    merged: bool  # the work reached base (gh.RepoPRs.landed)
    pr: db.PR | None  # the worktree branch's PR
    blockers: list[str]
    after_pr: int = 0  # local commits no PR carries once the branch's PR merged (gitops.not_landed)
    in_base: bool = False  # the branch's changes are in base, whatever its PR says (gitops.not_landed)
    others: list[db.PR] = field(default_factory=list)  # PRs from the workstream's other branches

    def describe_prs(self) -> str:
        from . import gh

        return gh.RepoPRs(self.link.base.removeprefix("origin/"), self.pr, self.others).describe()


def cleanup_report(key: str, refresh_prs: bool = True) -> tuple[db.Workstream, list[RepoReport]]:
    from . import gh

    conn = _conn()
    ws = require(conn, key)
    if refresh_prs:
        gh.refresh(conn, ws.key)
    prs, branch_prs = db.get_prs(conn, ws.key), db.get_branch_prs(conn, ws.key)
    reports = []
    for link in db.list_repos(conn, ws.key):
        wt = Path(link.worktree_path)
        rp = gh.repo_prs(link, prs.get(link.repo), branch_prs.get(link.repo, []))
        pr = rp.own
        if not wt.exists():
            reports.append(RepoReport(link, None, False, pr, [], others=rp.others))
            continue
        try:
            gitops.fetch(Path(link.repo_path))
        except gitops.GitError:
            pass
        st = gitops.status(wt, link.base)
        pr_merged = pr is not None and pr.state == "merged"
        in_base = not pr_merged and st.ahead_of_base > 0 and not gitops.not_landed(wt, link.base, [], rp.landed_heads())
        merged = rp.landed(st.ahead_of_base, in_base)
        after_pr = gitops.not_landed(wt, link.base, rp.open_heads(), rp.landed_heads()) if pr_merged else 0
        blockers = []
        if st.dirty:
            blockers.append(f"{st.dirty} uncommitted change(s)")
        if st.unpushed and not (pr_merged or in_base):  # its commits landed (`merged` also waits for open PRs)
            blockers.append(f"{st.unpushed} unpushed commit(s)")
        if after_pr:
            blockers.append(f"{after_pr} commit(s) made after PR #{pr.number} was merged")
        reports.append(RepoReport(link, st, merged, pr, blockers, after_pr, in_base, rp.others))
    return ws, reports


def archive(key: str, force: bool = False, delete_branches: bool = True) -> list[str]:
    """Stop the session, remove worktrees, delete safe-to-delete branches. Returns log lines."""
    conn = _conn()
    ws, reports = cleanup_report(key)
    blocked = [(r.link.repo, b) for r in reports for b in r.blockers]
    if blocked and not force:
        detail = "; ".join(f"{repo}: {b}" for repo, b in blocked)
        raise WorkstreamError(f"refusing to archive {ws.key}: {detail} (use --force to discard)")

    log = []
    tmux.kill_session(ws.key)
    plugins.on_archive(ws, [r.link for r in reports])
    for r in reports:
        no_own_commits = r.status is not None and r.status.ahead_of_base == 0
        delete = delete_branches and (r.merged or (r.link.created_branch and no_own_commits))
        _remove_worktree(r.link, force=force, delete_branch=delete)
        log.append(f"{r.link.repo}: worktree removed" + (f", branch {r.link.branch} deleted" if delete else
                                                          f", branch {r.link.branch} kept"))
    cfg = get_config()
    for p in cfg.workstreams_dir.iterdir():
        if p.is_symlink() and p.resolve() == ws.path.resolve():
            p.unlink()
    db.update_workstream(conn, ws.key, status=db.ARCHIVED, archived_at=time.time(), drift=None)
    log.append(f"{ws.key} archived; TASK.md and the conversation are kept in {ws.path}")
    return log


def unarchive(key: str) -> list[str]:
    """Bring an archived workstream back: recreate its worktrees on the same branches. Returns log lines.

    A branch that was deleted is taken from origin if it is still there, else recreated from the base branch.
    Nothing is changed unless every repo can be restored. The session is left stopped; `open` resumes it with
    the same conversation.
    """
    conn = _conn()
    ws = db.get_workstream(conn, key)
    if not ws or ws.status != db.ARCHIVED:
        raise WorkstreamError(f"{key} is not an archived workstream")
    if ws.ticket:
        _ensure_ticket_free(conn, ws.ticket)

    # plan every repo first, so a conflict fails before anything is created
    plans: list[tuple[db.RepoLink, str | None, str]] = []  # (link, create_from, log line)
    for link in db.list_repos(conn, ws.key):
        repo_path, wt_path = Path(link.repo_path), Path(link.worktree_path)
        if not (repo_path / ".git").exists():
            raise WorkstreamError(f"{link.repo}: {repo_path} is no longer a git checkout")
        if wt_path.exists():
            raise WorkstreamError(f"{link.repo}: {wt_path} already exists")
        try:
            gitops.fetch(repo_path)
        except gitops.GitError:
            pass  # restore from local refs
        if gitops.branch_exists(repo_path, link.branch):
            if where := gitops.checked_out_at(repo_path, link.branch):
                raise WorkstreamError(f"{link.repo}: branch {link.branch} is checked out at {where}")
            plans.append((link, None, f"{link.repo}: worktree restored on {link.branch}"))
        elif link.branch in gitops.remote_branches(repo_path):
            plans.append((link, None, f"{link.repo}: worktree restored on {link.branch} (from origin)"))
        else:
            base = gitops.default_base(repo_path)
            plans.append((link, base, f"{link.repo}: {link.branch} was deleted; recreated from {base}"))

    made: list[tuple[db.RepoLink, bool]] = []
    try:
        ws.path.mkdir(parents=True, exist_ok=True)
        for link, create_from, _ in plans:
            gitops.worktree_add(Path(link.repo_path), Path(link.worktree_path), link.branch,
                                create_from=create_from)
            made.append((link, create_from is not None))
    except BaseException:
        for link, created in made:
            _remove_worktree(link, force=True, delete_branch=created)
        raise

    for link, create_from, _ in plans:
        if create_from:  # a fresh branch: new base, and the workstream owns it again
            db.delete_repo(conn, ws.key, link.repo)
            db.insert_repo(conn, db.RepoLink(**{**link.__dict__, "base": create_from, "created_branch": True}))
    db.update_workstream(conn, ws.key, archived_at=None, drift=None)
    db.set_status(conn, ws.key, db.STOPPED, "unarchived")
    regenerate(conn, db.get_workstream(conn, ws.key))
    return [line for _, _, line in plans] + [f"{ws.key} restored; open it to resume the conversation"]

"""SQLite state. Written concurrently by the CLI, hooks and the dashboard."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .config import get_config

SCHEMA = """
CREATE TABLE IF NOT EXISTS workstreams (
    key           TEXT PRIMARY KEY,
    ticket        TEXT,
    name          TEXT,
    session_id    TEXT NOT NULL UNIQUE,
    folder        TEXT NOT NULL,
    status        TEXT NOT NULL,
    status_reason TEXT,
    status_at     REAL NOT NULL,
    created_at    REAL NOT NULL,
    archived_at   REAL,
    drift         TEXT
);
CREATE TABLE IF NOT EXISTS repos (
    ws_key         TEXT NOT NULL REFERENCES workstreams(key),
    repo           TEXT NOT NULL,
    repo_path      TEXT NOT NULL,
    worktree_path  TEXT NOT NULL,
    branch         TEXT NOT NULL,
    base           TEXT NOT NULL,
    created_branch INTEGER NOT NULL,
    added_at       REAL NOT NULL,
    PRIMARY KEY (ws_key, repo)
);
CREATE TABLE IF NOT EXISTS prs (
    ws_key     TEXT NOT NULL,
    repo       TEXT NOT NULL,
    number     INTEGER,
    state      TEXT,
    is_draft   INTEGER,
    review     TEXT,
    checks     TEXT,
    url        TEXT,
    fetched_at REAL NOT NULL,
    mergeable   TEXT,   -- MERGEABLE / CONFLICTING / UNKNOWN
    merge_state TEXT,   -- GitHub mergeStateStatus: CLEAN / BEHIND / BLOCKED / DIRTY / ...
    head_sha    TEXT,   -- PR head commit, to spot local commits made after a merge
    PRIMARY KEY (ws_key, repo)
);
-- Every PR from the workstream's branches in a repo: the worktree branch's (the one in prs) and those from its other
-- branches, e.g. a stack or a re-cut branch (see gh.refresh). A table of its own, rather than more rows or columns in
-- prs, so an older wm reading the same database still works.
CREATE TABLE IF NOT EXISTS branch_prs (
    ws_key      TEXT NOT NULL,
    repo        TEXT NOT NULL,
    number      INTEGER NOT NULL,
    head        TEXT NOT NULL,
    base        TEXT,
    state       TEXT NOT NULL,
    is_draft    INTEGER,
    review      TEXT,
    checks      TEXT,
    url         TEXT,
    fetched_at  REAL NOT NULL,
    mergeable   TEXT,
    merge_state TEXT,
    head_sha    TEXT,
    merged_at   REAL,
    PRIMARY KEY (ws_key, repo, number)
);
CREATE TABLE IF NOT EXISTS fetches (
    repo_path  TEXT PRIMARY KEY,
    fetched_at REAL NOT NULL,   -- last attempt
    ok_at      REAL,            -- last success
    error      TEXT
);
-- When someone last looked at a workstream's session (tmux.watched_sessions): a session waiting on you counts on the
-- app's dock badge until it is seen after it started waiting. A table of its own so an older wm still works.
CREATE TABLE IF NOT EXISTS seen (
    ws_key  TEXT PRIMARY KEY,
    seen_at REAL NOT NULL
);
-- Unattended-launch settings. A table of its own so an older wm, whose insert into workstreams lists every column,
-- still works on a database this wm has used.
CREATE TABLE IF NOT EXISTS ws_extra (
    ws_key      TEXT PRIMARY KEY REFERENCES workstreams(key),
    launch      TEXT
);
-- Callers' ids for a workstream's work (`wm new --external-id`), any number per workstream. The primary key is what
-- keeps two workstreams from holding one id, also when two callers race. Listed in rowid order, the order added.
CREATE TABLE IF NOT EXISTS external_ids (
    external_id TEXT PRIMARY KEY,
    ws_key      TEXT NOT NULL REFERENCES workstreams(key) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS counters (
    name  TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
"""

# Columns added after the first release: {table: {column: type}}, appended to existing databases on connect.
ADDED_COLUMNS = {"prs": {"mergeable": "TEXT", "merge_state": "TEXT", "head_sha": "TEXT"}}

# Status values
INTAKE = "intake"
WORKING = "working"
NEEDS_YOU = "needs_you"
YOUR_TURN = "your_turn"
STOPPED = "stopped"
ARCHIVED = "archived"


@dataclass
class Workstream:
    key: str
    ticket: str | None
    name: str | None
    session_id: str
    folder: str
    status: str
    status_reason: str | None
    status_at: float
    created_at: float
    archived_at: float | None
    drift: str | None = None

    @property
    def path(self) -> Path:
        return Path(self.folder)

    @property
    def label(self) -> str:
        """Human label: 'PROJ-313 dark mode toggle'."""
        parts = [self.ticket or self.key]
        if self.name:
            parts.append(self.name)
        return " ".join(parts)


@dataclass
class Launch:
    """`asks_until_takeover`: the ask rules hold only until the user takes the session over (the first prompt typed
    into it that is not `start_prompt`, the one wm started the session with); then they are dropped.

    `issue`: the GitHub issue (`owner/name#n`) the inbox started this workstream from. Its session may edit files in
    its repo folders and post on this issue with `wm comment` without asking.

    `away`: the user has not joined the session yet. wm's `PermissionRequest` hook declines every permission prompt,
    so the session notes the step as waiting and carries on instead of stopping. The user's first typed prompt (as
    for `asks_until_takeover`) clears it."""
    permission_mode: str | None
    env: dict[str, str]
    deny_tools: list[str]
    ask_tools: list[str]
    asks_until_takeover: bool
    start_prompt: str | None
    issue: str | None
    away: bool

    @classmethod
    def empty(cls) -> Launch:
        return cls(None, {}, [], [], False, None, None, False)

    def _fields(self) -> dict:
        return {"permission_mode": self.permission_mode, "env": self.env, "deny_tools": self.deny_tools,
                "ask_tools": self.ask_tools, "asks_until_takeover": self.asks_until_takeover, "issue": self.issue,
                "away": self.away}

    def to_json(self) -> str:
        return json.dumps({**self._fields(), "start_prompt": self.start_prompt})

    def to_dict(self) -> dict | None:
        """None when nothing is set, as for a workstream that never had launch settings."""
        if self == Launch.empty():
            return None
        return self._fields()

    @classmethod
    def from_json(cls, text: str | None) -> Launch:
        if not text:
            return cls.empty()
        data = json.loads(text)
        return cls(data.get("permission_mode"), dict(data.get("env") or {}), list(data.get("deny_tools") or []),
                   list(data.get("ask_tools") or []), bool(data.get("asks_until_takeover")), data.get("start_prompt"),
                   data.get("issue"), bool(data.get("away")))


class ExternalIdTaken(Exception):
    def __init__(self, key: str):
        super().__init__(f"external id already belongs to {key}")
        self.key = key


@dataclass
class RepoLink:
    ws_key: str
    repo: str
    repo_path: str
    worktree_path: str
    branch: str
    base: str
    created_branch: bool
    added_at: float


@dataclass
class PR:
    ws_key: str
    repo: str
    number: int | None
    state: str | None
    is_draft: bool
    review: str | None
    checks: str | None
    url: str | None
    fetched_at: float
    mergeable: str | None = None
    merge_state: str | None = None
    head_sha: str | None = None
    head: str | None = None  # head and base branch and merge time: only in branch_prs
    base: str | None = None
    merged_at: float | None = None


_local = threading.local()  # .conn: (path, connection) of this thread


def connect(path: Path | None = None) -> sqlite3.Connection:
    """This thread's connection to the state database, opened and brought up to date on first use. One per thread
    (a connection can't be shared between threads), kept open: a new one per call, closed only by the garbage
    collector, had the app server holding dozens of open files on the database. Asking for another database
    closes this thread's previous one."""
    path = Path(path or get_config().db_path)
    held = getattr(_local, "conn", None)
    if held is not None:
        if held[0] == path:
            return held[1]
        held[1].close()
        _local.conn = None
    conn = _open(path)
    _local.conn = (path, conn)
    return conn


def _open(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    _add_columns(conn)
    return conn


def _add_columns(conn: sqlite3.Connection) -> None:
    for table, columns in ADDED_COLUMNS.items():
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, kind in columns.items():
            if name not in have:
                try:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
                except sqlite3.OperationalError as e:  # another process added it first
                    if "duplicate column" not in str(e):
                        raise


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def next_counter(conn: sqlite3.Connection, name: str) -> int:
    with transaction(conn):
        conn.execute(
            "INSERT INTO counters(name, value) VALUES (?, 1) "
            "ON CONFLICT(name) DO UPDATE SET value = value + 1",
            (name,),
        )
        return conn.execute("SELECT value FROM counters WHERE name = ?", (name,)).fetchone()[0]


def _ws(row: sqlite3.Row | None) -> Workstream | None:
    return Workstream(**dict(row)) if row else None


def get_workstream(conn: sqlite3.Connection, key: str) -> Workstream | None:
    return _ws(conn.execute("SELECT * FROM workstreams WHERE key = ?", (key,)).fetchone())


def find_by_session(conn: sqlite3.Connection, session_id: str) -> Workstream | None:
    return _ws(conn.execute("SELECT * FROM workstreams WHERE session_id = ?", (session_id,)).fetchone())


def find_by_folder(conn: sqlite3.Connection, path: str) -> Workstream | None:
    """Workstream whose folder contains `path` (hooks may run from a subfolder)."""
    for ws in list_workstreams(conn, include_archived=False):
        folder = ws.folder.rstrip("/")
        if path == folder or path.startswith(folder + "/"):
            return ws
    return None


def get_external_ids(conn: sqlite3.Connection, key: str) -> list[str]:
    rows = conn.execute("SELECT external_id FROM external_ids WHERE ws_key = ? ORDER BY rowid", (key,))
    return [r["external_id"] for r in rows]


def all_external_ids(conn: sqlite3.Connection) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for r in conn.execute("SELECT ws_key, external_id FROM external_ids ORDER BY rowid"):
        out.setdefault(r["ws_key"], []).append(r["external_id"])
    return out


def find_by_external_id(conn: sqlite3.Connection, external_id: str) -> Workstream | None:
    """Archived workstreams included: an id stays taken after the workstream is archived."""
    return _ws(conn.execute(
        "SELECT w.* FROM workstreams w JOIN external_ids e ON e.ws_key = w.key WHERE e.external_id = ?",
        (external_id,)).fetchone())


def add_external_id(conn: sqlite3.Connection, key: str, external_id: str) -> None:
    """Nothing to do if `key` already holds the id; ExternalIdTaken if another workstream does."""
    try:
        conn.execute("INSERT INTO external_ids (external_id, ws_key) VALUES (?, ?)", (external_id, key))
    except sqlite3.IntegrityError as e:
        row = conn.execute("SELECT ws_key FROM external_ids WHERE external_id = ?", (external_id,)).fetchone()
        if row is None:
            raise
        if row["ws_key"] != key:
            raise ExternalIdTaken(row["ws_key"]) from e


def remove_external_id(conn: sqlite3.Connection, key: str, external_id: str) -> bool:
    """Whether `key` held the id."""
    return conn.execute("DELETE FROM external_ids WHERE ws_key = ? AND external_id = ?",
                        (key, external_id)).rowcount > 0


def get_launch(conn: sqlite3.Connection, key: str) -> Launch:
    row = conn.execute("SELECT launch FROM ws_extra WHERE ws_key = ?", (key,)).fetchone()
    return Launch.from_json(row["launch"] if row else None)


def all_launches(conn: sqlite3.Connection) -> dict[str, Launch]:
    rows = conn.execute("SELECT ws_key, launch FROM ws_extra WHERE launch IS NOT NULL")
    return {r["ws_key"]: Launch.from_json(r["launch"]) for r in rows}


def set_launch(conn: sqlite3.Connection, key: str, launch: Launch) -> None:
    conn.execute("INSERT INTO ws_extra (ws_key, launch) VALUES (?, ?) "
                 "ON CONFLICT(ws_key) DO UPDATE SET launch = excluded.launch", (key, launch.to_json()))


def clear_launch(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("UPDATE ws_extra SET launch = NULL WHERE ws_key = ?", (key,))


def delete_extra(conn: sqlite3.Connection, key: str) -> None:
    conn.execute("DELETE FROM external_ids WHERE ws_key = ?", (key,))
    conn.execute("DELETE FROM ws_extra WHERE ws_key = ?", (key,))


def find_on_branch(conn: sqlite3.Connection, repo: str, branch: str) -> Workstream | None:
    return _ws(conn.execute(
        "SELECT w.* FROM workstreams w JOIN repos r ON r.ws_key = w.key "
        "WHERE r.repo = ? AND r.branch = ? AND w.status != 'archived' ORDER BY w.created_at LIMIT 1",
        (repo, branch)).fetchone())


def list_workstreams(conn: sqlite3.Connection, include_archived: bool = False) -> list[Workstream]:
    sql = "SELECT * FROM workstreams"
    if not include_archived:
        sql += " WHERE status != 'archived'"
    return [Workstream(**dict(r)) for r in conn.execute(sql + " ORDER BY created_at")]


def insert_workstream(conn: sqlite3.Connection, ws: Workstream) -> None:
    conn.execute(
        "INSERT INTO workstreams VALUES (:key, :ticket, :name, :session_id, :folder, :status, "
        ":status_reason, :status_at, :created_at, :archived_at, :drift)",
        ws.__dict__,
    )


def update_workstream(conn: sqlite3.Connection, key: str, **fields) -> None:
    cols = ", ".join(f"{k} = :{k}" for k in fields)
    conn.execute(f"UPDATE workstreams SET {cols} WHERE key = :key", {**fields, "key": key})


def set_status(conn: sqlite3.Connection, key: str, status: str, reason: str | None = None) -> None:
    update_workstream(conn, key, status=status, status_reason=reason, status_at=time.time())


def mark_seen(conn: sqlite3.Connection, key: str, at: float) -> None:
    """Someone was looking at the session at time `at` (when it was checked, not when this runs: a wait that began
    in between must still count). Keeps the later time when two writers race."""
    conn.execute("INSERT INTO seen VALUES (?, ?) "
                 "ON CONFLICT(ws_key) DO UPDATE SET seen_at = MAX(seen_at, excluded.seen_at)", (key, at))


def seen_times(conn: sqlite3.Connection) -> dict[str, float]:
    return {r["ws_key"]: r["seen_at"] for r in conn.execute("SELECT ws_key, seen_at FROM seen")}


def unseen(conn: sqlite3.Connection, ws: Workstream) -> bool:
    """Waiting on you, and nobody has looked at the session since it started waiting."""
    if ws.status not in (NEEDS_YOU, YOUR_TURN):
        return False
    row = conn.execute("SELECT seen_at FROM seen WHERE ws_key = ?", (ws.key,)).fetchone()
    return row is None or row["seen_at"] < ws.status_at


def list_repos(conn: sqlite3.Connection, ws_key: str) -> list[RepoLink]:
    rows = conn.execute("SELECT * FROM repos WHERE ws_key = ? ORDER BY added_at", (ws_key,))
    return [RepoLink(**{**dict(r), "created_branch": bool(r["created_branch"])}) for r in rows]


def insert_repo(conn: sqlite3.Connection, link: RepoLink) -> None:
    conn.execute(
        "INSERT INTO repos VALUES (:ws_key, :repo, :repo_path, :worktree_path, :branch, :base, "
        ":created_branch, :added_at)",
        {**link.__dict__, "created_branch": int(link.created_branch)},
    )


def delete_repo(conn: sqlite3.Connection, ws_key: str, repo: str) -> None:
    conn.execute("DELETE FROM repos WHERE ws_key = ? AND repo = ?", (ws_key, repo))
    conn.execute("DELETE FROM prs WHERE ws_key = ? AND repo = ?", (ws_key, repo))
    conn.execute("DELETE FROM branch_prs WHERE ws_key = ? AND repo = ?", (ws_key, repo))


def other_branches(conn: sqlite3.Connection, ws_key: str, repo_path: str) -> set[str]:
    """Branches other workstreams have in the same repo."""
    rows = conn.execute("SELECT branch FROM repos WHERE repo_path = ? AND ws_key != ?", (repo_path, ws_key))
    return {r["branch"] for r in rows}


def upsert_pr(conn: sqlite3.Connection, pr: PR) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO prs (ws_key, repo, number, state, is_draft, review, checks, url, fetched_at, "
        "mergeable, merge_state, head_sha) VALUES (:ws_key, :repo, :number, :state, :is_draft, :review, "
        ":checks, :url, :fetched_at, :mergeable, :merge_state, :head_sha)",
        {**pr.__dict__, "is_draft": int(pr.is_draft)},
    )


def get_prs(conn: sqlite3.Connection, ws_key: str) -> dict[str, PR]:
    rows = conn.execute("SELECT * FROM prs WHERE ws_key = ?", (ws_key,))
    return {r["repo"]: PR(**{**dict(r), "is_draft": bool(r["is_draft"])}) for r in rows}


def set_branch_prs(conn: sqlite3.Connection, ws_key: str, repo: str, prs: list[PR]) -> None:
    with transaction(conn):
        conn.execute("DELETE FROM branch_prs WHERE ws_key = ? AND repo = ?", (ws_key, repo))
        conn.executemany(
            "INSERT INTO branch_prs (ws_key, repo, number, head, base, state, is_draft, review, checks, url, "
            "fetched_at, mergeable, merge_state, head_sha, merged_at) VALUES (:ws_key, :repo, :number, :head, :base, "
            ":state, :is_draft, :review, :checks, :url, :fetched_at, :mergeable, :merge_state, :head_sha, :merged_at)",
            [{**pr.__dict__, "is_draft": int(pr.is_draft)} for pr in prs],
        )


def get_branch_prs(conn: sqlite3.Connection, ws_key: str) -> dict[str, list[PR]]:
    out: dict[str, list[PR]] = {}
    for r in conn.execute("SELECT * FROM branch_prs WHERE ws_key = ? ORDER BY number", (ws_key,)):
        out.setdefault(r["repo"], []).append(PR(**{**dict(r), "is_draft": bool(r["is_draft"])}))
    return out


def record_fetch(conn: sqlite3.Connection, repo_path: str, error: str | None) -> None:
    now = time.time()
    conn.execute(
        "INSERT INTO fetches(repo_path, fetched_at, ok_at, error) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(repo_path) DO UPDATE SET fetched_at = excluded.fetched_at, error = excluded.error, "
        "ok_at = COALESCE(excluded.ok_at, fetches.ok_at)",
        (repo_path, now, None if error else now, error),
    )


def get_fetches(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    return {r["repo_path"]: r for r in conn.execute("SELECT * FROM fetches")}

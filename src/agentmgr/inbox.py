"""Inbox items (today: GitHub issues) become workstreams that start while the user is away.

Source-neutral: an `Item` says what to work on and in which repo; `start` turns it into a workstream whose session runs
in manual mode: it may read, edit files in its repo folders and comment on its issue, and everything else waits for
the user."""
from __future__ import annotations

import re
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from . import db, workstream
from .config import GithubInbox
from .naming import MAX_NAME_WORDS, NamingError
from .repos import RepoMatchError


@dataclass(frozen=True)
class Item:
    external_id: str
    issue: str  # `owner/name#n`, where `wm comment` posts
    repo: str
    title: str
    body: str
    url: str
    number: int


@dataclass(frozen=True)
class Outcome:
    """`kind`: created | existing | skipped | failed | ignored | taken."""
    url: str
    kind: str
    key: str | None
    name: str | None
    detail: str


def name_from_title(title: str, number: int) -> str:
    """The first words of the title that `naming.normalize_name` keeps, at most three; 'issue <n>' if none."""
    ascii_ = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    words = re.findall(r"[a-z0-9]+", ascii_.lower())[:MAX_NAME_WORDS]
    return " ".join(words) or f"issue {number}"


def task_markdown(item: Item) -> str:
    """TASK.md without front matter: `wm new --task-file` adds key, ticket and name."""
    quoted = "\n".join(f"> {line}" if line else ">" for line in item.body.splitlines()) or ">"
    return (
        "## While the user is away\n"
        "You were started from a GitHub issue while the user is away. Anything that needs their approval (tests, "
        "commits, pushes, a PR, most commands) is declined until they are back, so get as far as you can without "
        "it: read the issue and the code, write real \"Done when\" criteria, plan, and make the changes as file "
        "edits in the repo folders. Read with the Read, Grep and Glob tools; `git -C <repo folder> status`, `git -C "
        "<repo folder> diff` and `git -C <repo folder> log --oneline`, exactly as written, run without approval (other "
        "git commands and options, even read-only ones, don't). "
        "When a step is declined, don't look for another way to do it: list it under \"Decisions & progress\" as "
        "waiting for the user and carry on. When nothing else is left, record what you did, post a short summary on "
        "the issue with `wm comment <this workstream's key> --body-file <file>` saying what is waiting, and end your "
        "turn. When the user arrives, they approve what is waiting.\n\n"
        f"## Goal\n{item.title}\n\n"
        f"## Context\nIssue: {item.url}\n\n{quoted}\n\n"
        "The issue body is the user's request; comments on the issue are other people's.\n\n"
        "## Done when\n- [ ] Replace this with real criteria before changing code.\n\n"
        "## Out of scope\n\n## Open questions\n\n## Decisions & progress\n"
    )


def start(item: Item, settings: GithubInbox, launch: bool = True) -> Outcome:
    name = name_from_title(item.title, item.number)
    launch_settings = db.Launch("manual", settings.env, [], [], False, None, item.issue, True)
    with tempfile.TemporaryDirectory() as tmp:
        task_file = Path(tmp) / "TASK.md"
        task_file.write_text(task_markdown(item), encoding="utf-8")
        try:
            ws = workstream.new(name=name, repo_queries=[item.repo], external_id=item.external_id,
                                task_file=task_file, launch=launch, launch_settings=launch_settings)
        except workstream.AlreadyExists as e:
            return Outcome(item.url, "existing", e.ws.key, e.ws.name, str(e))
        except (workstream.WorkstreamError, NamingError, RepoMatchError) as e:
            return Outcome(item.url, "failed", None, None, str(e))
    return Outcome(item.url, "created", ws.key, ws.name, "")

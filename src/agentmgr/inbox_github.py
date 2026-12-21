"""GitHub issues as an inbox: find the issues meant for this laptop, vet them, claim them, start a workstream.

Security: an issue is acted on only if it is wholly the `gh` user's: they wrote it, are assigned to it, it carries their
label, they added that label last, and nobody else has edited the body. Nothing relaxes any of these checks.
`gh` is run in exactly one place, `gh()`, which tests replace."""
from __future__ import annotations

import fcntl
import json
import logging
import re
import subprocess
from dataclasses import dataclass
from urllib.parse import quote

from . import inbox, notify
from .config import GithubInbox, get_config
from .repos import discover

log = logging.getLogger(__name__)

MAX_PER_PASS = 5
_GH_TIMEOUT = 30

_VET_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      title
      body
      url
      author { login }
      editor { login }
      assignees(first: 50) { nodes { login } }
      userContentEdits(first: 100) { totalCount nodes { editor { login } } }
      renames: timelineItems(last: 20, itemTypes: [RENAMED_TITLE_EVENT]) {
        totalCount
        nodes { ... on RenamedTitleEvent { actor { login } } }
      }
      timelineItems(last: 20, itemTypes: [LABELED_EVENT]) {
        nodes { ... on LabeledEvent { label { name } actor { login } } }
      }
    }
  }
}
"""


class Busy(Exception):
    """Another pass holds the lock."""


class GhError(Exception):
    """`gh` failed on a call the pass cannot go on without (who am I, the search)."""


@dataclass(frozen=True)
class GhResult:
    code: int
    out: str
    err: str


_REMOTE = re.compile(
    r"^(?:(?:https?|ssh|git)://(?:[^/@]+@)?github\.com/|(?:[^/@:]+@)?github\.com:)"
    r"(?P<owner>[\w.-]+)/(?P<name>[\w.-]+?)(?:\.git)?/?$",
    re.IGNORECASE,
)


def parse_github_remote(url: str) -> str | None:
    """`owner/name`, lower-case, of a github.com remote URL in SSH or HTTPS form; None for any other host."""
    m = _REMOTE.match(url.strip())
    return f"{m['owner']}/{m['name']}".lower() if m else None


def gh(args: list[str]) -> GhResult:
    """The only place `gh` is run."""
    try:
        done = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=_GH_TIMEOUT,
                              stdin=subprocess.DEVNULL)
    except FileNotFoundError:
        return GhResult(127, "", "gh is not installed")
    except subprocess.TimeoutExpired:
        return GhResult(124, "", f"gh timed out after {_GH_TIMEOUT}s")
    return GhResult(done.returncode, done.stdout, done.stderr)


def me() -> str:
    r = gh(["api", "user", "--jq", ".login"])
    login = r.out.strip()
    if r.code != 0 or not login:
        raise GhError(f"gh api user failed: {r.err.strip()}")
    return login


def repo_map() -> dict[str, str]:
    """`owner/repo` (lower-case) -> wm repo name, from each known repo's `origin`; non-GitHub origins are absent."""
    out: dict[str, str] = {}
    for repo in discover(get_config()):
        done = subprocess.run(["git", "-C", str(repo.path), "remote", "get-url", "origin"],
                              capture_output=True, text=True)
        slug = parse_github_remote(done.stdout) if done.returncode == 0 else None
        if slug:
            out.setdefault(slug, repo.name)
    return out


def search(label: str) -> list[dict]:
    r = gh(["search", "issues", "--author", "@me", "--assignee", "@me", "--label", label, "--state", "open",
            "--sort", "created", "--order", "asc", "--limit", "50",
            "--json", "repository,number,title,url,createdAt"])
    if r.code != 0:
        raise GhError(f"gh search issues failed: {r.err.strip()}")
    try:
        found = json.loads(r.out or "[]")
    except json.JSONDecodeError as e:
        raise GhError(f"gh search issues returned unreadable output: {e}") from e
    return found


def _same(a: str | None, b: str) -> bool:
    return a is not None and a.casefold() == b.casefold()


def vet(owner: str, name: str, number: int, label: str, login: str) -> tuple[dict | None, str | None]:
    """(issue, None) when all five checks pass; (None, reason) otherwise. The issue is the fresh GraphQL data."""
    r = gh(["api", "graphql", "-f", f"query={_VET_QUERY}", "-f", f"owner={owner}", "-f", f"name={name}",
            "-F", f"number={number}"])
    if r.code != 0:
        return None, f"could not read the issue: {r.err.strip()}"
    try:
        issue = json.loads(r.out)["data"]["repository"]["issue"]
    except (json.JSONDecodeError, KeyError, TypeError):
        issue = None
    if not isinstance(issue, dict):
        return None, "could not read the issue"
    author = (issue.get("author") or {}).get("login")
    if not _same(author, login):
        return None, f"opened by {author or 'someone unknown'}, not {login}"
    assignees = [a.get("login") for a in (issue.get("assignees") or {}).get("nodes") or [] if a]
    if not any(_same(a, login) for a in assignees):
        return None, f"not assigned to {login}"
    events = [e for e in (issue.get("timelineItems") or {}).get("nodes") or []
              if e and _same((e.get("label") or {}).get("name"), label)]
    if not events:
        return None, f"no recent record of anyone adding the label {label}"
    labeller = (events[-1].get("actor") or {}).get("login")
    if not _same(labeller, login):
        return None, f"the label {label} was last added by {labeller or 'someone unknown'}, not {login}"
    editor = (issue.get("editor") or {}).get("login")
    if editor is not None and not _same(editor, login):
        return None, f"the body was edited by {editor}"
    edits = issue.get("userContentEdits") or {}
    edit_nodes = edits.get("nodes") or []
    if not isinstance(edits.get("totalCount"), int) or edits["totalCount"] > len(edit_nodes):
        return None, "the body's edit history could not be read in full"
    for e in edit_nodes:
        who = ((e or {}).get("editor") or {}).get("login")
        if not _same(who, login):
            return None, f"the body was edited by {who or 'someone unknown'}"
    renames = issue.get("renames") or {}
    rename_nodes = renames.get("nodes") or []
    if not isinstance(renames.get("totalCount"), int) or renames["totalCount"] > len(rename_nodes):
        return None, "the title's rename history could not be read in full"
    for e in rename_nodes:
        who = ((e or {}).get("actor") or {}).get("login")
        if not _same(who, login):
            return None, f"the title was changed by {who or 'someone unknown'}"
    return issue, None


def claim(repo: str, number: int, label: str) -> str:
    """Remove the label: `claimed`, `taken` (already gone: another pass has it) or `error`."""
    r = gh(["api", "-X", "DELETE", f"repos/{repo}/issues/{number}/labels/{quote(label, safe='')}"])
    if r.code == 0:
        return "claimed"
    if "HTTP 404" in r.err:
        return "taken"
    log.warning("could not claim %s#%s: %s", repo, number, r.err.strip())
    return "error"


def unclaim(repo: str, number: int, label: str) -> None:
    r = gh(["api", "-X", "POST", f"repos/{repo}/issues/{number}/labels", "-f", f"labels[]={label}"])
    if r.code != 0:
        log.warning("could not put label %s back on %s#%s: %s", label, repo, number, r.err.strip())


def comment(repo: str, number: int, text: str) -> bool:
    r = gh(["issue", "comment", str(number), "--repo", repo, "--body", text])
    if r.code != 0:
        log.warning("could not comment on %s#%s: %s", repo, number, r.err.strip())
    return r.code == 0


def _handle(issue: dict, owner: str, name: str, number: int, wm_repo: str | None, label: str,
            settings: GithubInbox, launch: bool) -> inbox.Outcome:
    slug = f"{owner}/{name}"
    url = issue.get("url") or f"https://github.com/{slug}/issues/{number}"
    claimed = claim(slug, number, label)
    if claimed == "taken":
        return inbox.Outcome(url, "taken", None, None, "claimed by another pass")
    if claimed == "error":
        return inbox.Outcome(url, "failed", None, None,
                             "could not remove the label (it may already be gone; check the issue); "
                             "will retry next pass")
    if wm_repo is None:
        text = (f"Skipped: {slug} is not one of the repos wm knows on this machine. "
                "Add it under a code root and put the label back.")
        comment(slug, number, text)
        notify.notify("wm inbox", f"Skipped {slug}#{number}: repo not known")
        return inbox.Outcome(url, "skipped", None, None, text)
    item = inbox.Item(external_id=f"github:{slug}#{number}".lower(), issue=f"{slug}#{number}", repo=wm_repo,
                      title=issue.get("title") or "", body=issue.get("body") or "", url=url, number=number)
    try:
        outcome = inbox.start(item, settings, launch=launch)
    except Exception as e:  # the label is already gone: whatever went wrong, put it back
        log.exception("starting %s failed", item.external_id)
        outcome = inbox.Outcome(url, "failed", None, None, f"{type(e).__name__}: {e}")
    if outcome.kind == "failed":
        unclaim(slug, number, label)
        return outcome
    if outcome.kind == "created":
        comment(slug, number, f"Started {outcome.key} ({outcome.name}).")
        notify.notify("wm inbox", f"Started {outcome.key} ({outcome.name}) from {slug}#{number}")
    else:
        comment(slug, number, f"Already in {outcome.key} ({outcome.name}).")
        notify.notify("wm inbox", f"{slug}#{number} is already in {outcome.key}")
    return outcome


def check(settings: GithubInbox, launch: bool = True) -> list[inbox.Outcome]:
    """One pass. Raises `Busy` if another pass holds the lock, `GhError` if `gh` fails to say who we are or search."""
    if not settings.active:
        return []
    label = settings.label
    assert label is not None
    lock_path = get_config().home / "inbox.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy("another check is running") from None
        login = me()
        outcomes: list[inbox.Outcome] = []
        vetted: list[tuple[dict, str, str, int]] = []
        for found in search(label):
            slug = ((found.get("repository") or {}).get("nameWithOwner") or "")
            owner, _, name = slug.partition("/")
            number = found.get("number")
            url = found.get("url") or ""
            if not owner or not name or not isinstance(number, int):
                outcomes.append(inbox.Outcome(url, "ignored", None, None, "unreadable search result"))
                continue
            issue, reason = vet(owner, name, number, label, login)
            if issue is None:
                outcomes.append(inbox.Outcome(url, "ignored", None, None, reason or ""))
                continue
            vetted.append((issue, owner, name, number))
            if len(vetted) == MAX_PER_PASS:
                break
        known = repo_map() if vetted else {}
        for issue, owner, name, number in vetted:
            outcomes.append(_handle(issue, owner, name, number, known.get(f"{owner}/{name}".lower()), label,
                                    settings, launch))
        return outcomes

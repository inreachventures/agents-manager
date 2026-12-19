"""What an unattended session may not do until the user arrives (`wm new --asks-until-takeover`).

`BUILTIN_ASK_TOOLS` are Claude Code permission rules. An ask rule beats an allow rule, so a rule here can't be
undone by one the user has, and a session cannot run a matching call until the user takes it over. Everything
else a session can do (read, edit, test, commit, push its own branch, open a PR) is not listed.

`gh issue comment` is held like every other write. A session comments on its own issue with `wm comment`, which
takes the target from wm's database.
"""

from __future__ import annotations

import re

GH_WRITES: dict[str, tuple[str, ...]] = {
    # `issue comment` is held too: a session comments on its own issue through `wm comment`
    "issue": ("create", "edit", "close", "reopen", "delete", "transfer", "lock", "unlock", "pin", "unpin", "develop",
              "comment"),
    "pr": ("close", "ready", "edit", "merge", "review", "comment", "reopen", "lock", "unlock", "update-branch",
           "revert"),
    "workflow": ("run", "enable", "disable"),
    "run": ("rerun", "cancel", "delete"),
    "repo": ("create", "delete", "edit", "rename", "archive", "unarchive", "fork", "sync", "deploy-key"),
    "label": ("create", "edit", "delete", "clone"),
    "cache": ("delete",),
    "project": ("create", "edit", "delete", "close", "copy", "item-add", "item-create", "item-edit", "item-delete",
                "item-archive", "field-create", "field-delete", "link", "unlink", "mark-template"),
    "ssh-key": ("add", "delete"),
    "gpg-key": ("add", "delete"),
    "codespace": ("create", "delete", "edit", "stop", "rebuild"),
    "auth": ("token",),
    "agent-task": ("create",),
}
# writes one level further down: `gh repo autolink create`
GH_NESTED_WRITES: dict[tuple[str, str], tuple[str, ...]] = {
    ("repo", "autolink"): ("create", "delete"),
}
# every subcommand, reads included; `alias` and `extension` can define or run anything
GH_ALL = ("release", "secret", "variable", "api", "gist", "alias", "extension")
DEFAULT_BRANCHES = ("main", "master")
PUSH_PREFIXES = ("git push", "git * push")  # the second covers `git -C dir push`


def _bash(command: str) -> str:
    return f"Bash({command})"


def _with_args(command: str) -> list[str]:
    """The command alone and with arguments: `Bash(x *)` may not match a bare `x`."""
    return [_bash(command), _bash(f"{command} *")]


def _gh_sub(group: str, sub: str) -> list[str]:
    """Also with flags between group and subcommand: `gh issue -R other/web close 3`."""
    return [*_with_args(f"gh {group} {sub}"), *_with_args(f"gh {group} * {sub}")]


def _gh_nested(group: str, middle: str, sub: str) -> list[str]:
    """Also with flags before either word: `gh repo -R acme/web autolink create`, `gh repo autolink -R x delete 1`."""
    rules = []
    for g in (f"gh {group}", f"gh {group} *"):
        for m in (f"{middle}", f"{middle} *"):
            rules += _with_args(f"{g} {m} {sub}")
    return rules


def _push_rules() -> list[str]:
    words = ["--all", "--mirror"]
    for branch in DEFAULT_BRANCHES:
        # the branch as an argument (`main`, `+main`, `refs/heads/main`) or as the target of a refspec (`HEAD:main`)
        for ref in (branch, f"+{branch}", f"refs/heads/{branch}", f"*:{branch}", f"*:refs/heads/{branch}"):
            words += [ref, f'"{ref}"', f"'{ref}'"]  # the shell's quotes reach the rule, which sees the command as typed
        words += [f'*:"{branch}"', f"*:'{branch}'"]
    rules = []
    for prefix in PUSH_PREFIXES:
        for word in words:
            rules += [f"{prefix} {word}", f"{prefix} {word} *", f"{prefix} * {word}", f"{prefix} * {word} *"]
    return [_bash(r) for r in rules]


def _build() -> tuple[str, ...]:
    rules = ["mcp__*"]
    for group, subs in GH_WRITES.items():
        for sub in subs:
            rules += _gh_sub(group, sub)
    for (group, middle), subs in GH_NESTED_WRITES.items():
        for sub in subs:
            rules += _gh_nested(group, middle, sub)
    for group in GH_ALL:
        rules += _with_args(f"gh {group}")
    rules += _push_rules()
    return tuple(dict.fromkeys(rules))


BUILTIN_ASK_TOOLS: tuple[str, ...] = _build()


def _glob(pattern: str) -> re.Pattern[str]:
    """`*` matches any characters, spaces included; everything else is literal, as in Claude Code rules."""
    return re.compile(".*".join(re.escape(part) for part in pattern.split("*")), re.DOTALL)


def rule_matches(rule: str, tool: str, command: str | None) -> bool:
    """Whether the permission rule applies to this tool call; a model of Claude Code's matching, for tests."""
    if rule.startswith("Bash(") and rule.endswith(")"):
        return tool == "Bash" and command is not None and _glob(rule[5:-1]).fullmatch(command) is not None
    return _glob(rule).fullmatch(tool) is not None


_REMOTE = re.compile(
    r"^(?:(?:https?|ssh|git)://(?:[^/@]+@)?github\.com/|(?:[^/@:]+@)?github\.com:)"
    r"(?P<owner>[\w.-]+)/(?P<name>[\w.-]+?)(?:\.git)?/?$",
    re.IGNORECASE,
)


def parse_github_remote(url: str) -> str | None:
    """`owner/name`, lower-case, of a github.com remote URL in SSH or HTTPS form; None for any other host."""
    m = _REMOTE.match(url.strip())
    return f"{m['owner']}/{m['name']}".lower() if m else None


_ISSUE_ID = re.compile(r"^github:([\w.-]+/[\w.-]+)#(\d+)$")


def parse_issue_id(external_id: str) -> tuple[str, int] | None:
    """`(owner/name, number)` of a `github:<owner>/<repo>#<n>` external id, or None for any other id."""
    m = _ISSUE_ID.match(external_id)
    return (m[1], int(m[2])) if m else None

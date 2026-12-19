"""What an unattended session may not do until the user arrives (`wm new --asks-until-takeover`).

`BUILTIN_ASK_TOOLS` are Claude Code permission rules. An ask rule beats an allow rule, so a rule here can't be
undone by one the user has, and a session cannot run a matching call until the user takes it over. Everything
else a session can do (read, edit, test, commit, push its own branch, open a PR) is not listed.

`gh issue comment` is deliberately not listed: it is allowed on the session's own issue only, which a rule can't
express, so `guard.check_bash` holds it instead.
"""

from __future__ import annotations

import re

GH_WRITES: dict[str, tuple[str, ...]] = {
    "issue": ("create", "edit", "close", "reopen", "delete", "transfer", "lock", "unlock", "pin", "unpin", "develop"),
    "pr": ("close", "ready", "edit", "merge", "review", "comment", "reopen", "lock", "unlock", "update-branch"),
    "workflow": ("run", "enable", "disable"),
    "run": ("rerun", "cancel", "delete"),
    "repo": ("create", "delete", "edit", "rename", "archive", "unarchive", "fork", "sync", "deploy-key"),
    "label": ("create", "edit", "delete", "clone"),
    "cache": ("delete",),
}
GH_ALL = ("release", "secret", "variable", "api", "gist")  # every subcommand, reads included
DEFAULT_BRANCHES = ("main", "master")
PUSH_PREFIXES = ("git push", "git * push")  # the second covers `git -C dir push`


def _bash(command: str) -> str:
    return f"Bash({command})"


def _with_args(command: str) -> list[str]:
    """The command alone and with arguments: `Bash(x *)` may not match a bare `x`."""
    return [_bash(command), _bash(f"{command} *")]


def _push_rules() -> list[str]:
    words = ["--all", "--mirror"]
    for branch in DEFAULT_BRANCHES:
        # the branch as an argument (`main`, `+main`, `refs/heads/main`) or as the target of a refspec (`HEAD:main`)
        words += [branch, f"+{branch}", f"refs/heads/{branch}", f"*:{branch}", f"*:refs/heads/{branch}"]
    rules = []
    for prefix in PUSH_PREFIXES:
        for word in words:
            rules += [f"{prefix} {word}", f"{prefix} {word} *", f"{prefix} * {word}", f"{prefix} * {word} *"]
    return [_bash(r) for r in rules]


def _build() -> tuple[str, ...]:
    rules = ["mcp__*"]
    for group, subs in GH_WRITES.items():
        for sub in subs:
            rules += _with_args(f"gh {group} {sub}")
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

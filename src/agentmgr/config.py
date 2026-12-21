"""Paths and user configuration."""

from __future__ import annotations

import json
import os
import re
import threading
import tomllib
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path


def _expand(p: str | Path) -> Path:
    return Path(os.path.expanduser(str(p))).resolve()


@dataclass(frozen=True)
class Config:
    home: Path
    code_roots: tuple[Path, ...]
    workstreams_dir: Path
    claude_cmd: str = "claude"
    tmux_socket: str = "agentmgr"
    extra: dict = field(default_factory=dict)
    repos: tuple[Path, ...] = ()  # single repos outside the code roots
    remote_control: bool = False  # start sessions with Claude Code's Remote Control

    @property
    def config_file(self) -> Path:
        return self.home / "config.toml"

    @property
    def checkouts(self) -> tuple[Path, ...]:
        """Where the user's own checkouts live: read-only for the agent."""
        return self.code_roots + self.repos

    @property
    def db_path(self) -> Path:
        return self.home / "state.db"

    @property
    def memory_dir(self) -> Path:
        """Claude's auto memory, shared by every workstream session."""
        return self.home / "memory"

    @property
    def plugins_dir(self) -> Path:
        return _expand(os.environ.get("AGENTMGR_PLUGINS_DIR", self.home / "plugins"))

    @property
    def tmux_conf(self) -> Path:
        return self.home / "tmux.conf"


def load_config() -> Config:
    home = _expand(os.environ.get("AGENTMGR_HOME", "~/.agents-manager"))
    data: dict = {}
    cfg_file = home / "config.toml"  # Config.config_file
    if cfg_file.exists():
        data = tomllib.loads(cfg_file.read_text())
    roots = data.get("code_roots", ["~/code"])
    if env_roots := os.environ.get("AGENTMGR_CODE_ROOTS"):
        roots = env_roots.split(os.pathsep)
    ws_dir = os.environ.get("AGENTMGR_WORKSTREAMS_DIR", data.get("workstreams_dir", "~/workstreams"))
    return Config(
        home=home,
        code_roots=tuple(_expand(r) for r in roots),
        workstreams_dir=_expand(ws_dir),
        claude_cmd=os.environ.get("AGENTMGR_CLAUDE_CMD", data.get("claude_cmd", "claude")),
        tmux_socket=os.environ.get("AGENTMGR_TMUX_SOCKET", data.get("tmux_socket", "agentmgr")),
        extra=data,
        repos=tuple(_expand(r) for r in data.get("repos", [])),
        remote_control=data.get("remote_control") is True,
    )


# The choices `claude --help` lists for --permission-mode (checked against Claude Code 2.1). Checked up front so a typo
# fails before a workstream is made instead of killing its session; update this when claude adds or drops a mode.
PERMISSION_MODES = ("acceptEdits", "auto", "bypassPermissions", "manual", "dontAsk", "plan")


def _short(path: Path) -> str:
    home = Path.home()
    return "~/" + path.relative_to(home).as_posix() if path.is_relative_to(home) and path != home else str(path)


_save_lock = threading.Lock()


def save_paths(code_roots: list[Path], repos: list[Path]) -> None:
    """Write `code_roots` and `repos` to config.toml, leaving the rest of the file (comments too) as it is."""
    _save_keys({key: json.dumps([_short(p) for p in paths])
                for key, paths in (("code_roots", code_roots), ("repos", repos))})


def save_remote_control(on: bool) -> None:
    """Write `remote_control` to config.toml, leaving the rest of the file as it is."""
    _save_keys({"remote_control": json.dumps(on)})


def _save_keys(values: dict[str, str]) -> None:
    """Set these top-level keys (name -> TOML-encoded value) in config.toml, leaving the rest of the file as it is."""
    with _save_lock:  # a read-modify-write: concurrent savers would otherwise lose each other's keys
        cfg = get_config()
        text = cfg.config_file.read_text() if cfg.config_file.exists() else ""
        lines, out, done, i = text.splitlines(), [], set(), 0
        in_table = False
        while i < len(lines):
            line = lines[i]
            if re.match(r"\s*\[[^\[]", line):  # a [table] header: only top-level keys are ours
                in_table = True
            m = re.match(r"\s*(\w+)\s*=(.*)", line)
            if m and not in_table and m.group(1) in values:
                value = m.group(2)
                if value.strip().startswith("[") and "]" not in value:  # a list over several lines
                    while i + 1 < len(lines) and "]" not in lines[i]:
                        i += 1
                out.append(f"{m.group(1)} = {values[m.group(1)]}")
                done.add(m.group(1))
            else:
                out.append(line)
            i += 1
        head = [f"{key} = {value}" for key, value in values.items() if key not in done]  # before any table
        new = "\n".join(head + out) + "\n"
        tomllib.loads(new)  # never write a file wm can't read back
        cfg.config_file.write_text(new)
        get_config.cache_clear()


_INBOX_TABLE = "github_inbox"
_MIN_INBOX_INTERVAL = 30
_MAX_LABEL = 50


@dataclass(frozen=True)
class GithubInbox:
    """The `[github_inbox]` settings: which GitHub issues may start a workstream on this machine."""

    enabled: bool
    label: str | None
    permission_mode: str
    ask_tools: list[str]
    env: dict[str, str]
    interval_seconds: int

    @property
    def active(self) -> bool:
        return self.enabled and self.label is not None


RESERVED_ENV_PREFIX = "AGENTMGR_"  # wm's own settings: AGENTMGR_HOME in a session would point its hooks at another DB


def reserved_env_key(key: str) -> bool:
    """A session environment key wm sets itself, which `--env` and the inbox's `env` may not override."""
    return key == "PATH" or key.startswith(RESERVED_ENV_PREFIX)


def _label_problem(label: str) -> str | None:
    if not label or label != label.strip():
        return "label must be non-empty, without leading or trailing whitespace"
    if "," in label or "\n" in label:
        return "label must not contain a comma or newline"
    if len(label) > _MAX_LABEL:
        return f"label must be at most {_MAX_LABEL} characters"
    return None


def load_github_inbox() -> tuple[GithubInbox, list[str]]:
    """Read `[github_inbox]` from config.toml afresh (not via the cached config) and report what is wrong with it.

    Any problem switches the inbox off: a half-understood setting must never start workstreams.
    """
    cfg_file = _expand(os.environ.get("AGENTMGR_HOME", "~/.agents-manager")) / "config.toml"
    try:
        data = tomllib.loads(cfg_file.read_text()) if cfg_file.exists() else {}
    except (tomllib.TOMLDecodeError, OSError) as e:
        data = {}
        problems = [f"config.toml is unreadable: {e}"]
    else:
        problems = []
    table = data.get(_INBOX_TABLE, {})
    if not isinstance(table, dict):
        problems.append(f"[{_INBOX_TABLE}] must be a table")
        table = {}
    enabled = table.get("enabled", False)
    label = table.get("label")
    mode = table.get("permission_mode", "auto")
    ask_tools = table.get("ask_tools", [])
    env = table.get("env", {})
    interval = table.get("interval_seconds", 120)
    if not isinstance(enabled, bool):
        problems.append("enabled must be true or false")
        enabled = False
    if label is not None:
        if not isinstance(label, str):
            problems.append("label must be a string")
            label = None
        elif bad := _label_problem(label):
            problems.append(bad)
            label = None
    if enabled and label is None and not any(p.startswith("label") for p in problems):
        problems.append("enabled needs a label")
    if mode not in PERMISSION_MODES:
        problems.append(f"permission_mode {mode!r} is not one of {', '.join(PERMISSION_MODES)}")
        mode = "auto"
    elif mode == "bypassPermissions":
        problems.append("permission_mode bypassPermissions is not allowed for the inbox: it also skips Claude Code's "
                        "protection of .claude/")
        mode = "auto"
    if not isinstance(ask_tools, list) or not all(isinstance(t, str) for t in ask_tools):
        problems.append("ask_tools must be a list of strings")
        ask_tools = []
    if not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values()):
        problems.append("env must be a table of strings")
        env = {}
    for key in [k for k in env if reserved_env_key(k)]:
        problems.append(f"env {key} is set by wm and can't be overridden")
        del env[key]
    if isinstance(interval, bool) or not isinstance(interval, int) or interval < _MIN_INBOX_INTERVAL:
        problems.append(f"interval_seconds must be a whole number of at least {_MIN_INBOX_INTERVAL}")
        interval = 120
    inbox = GithubInbox(enabled=enabled and not problems, label=label, permission_mode=mode,
                        ask_tools=list(ask_tools), env=dict(env), interval_seconds=interval)
    return inbox, problems


def save_github_inbox(enabled: bool, label: str | None) -> None:
    """Write `enabled` and `label` inside `[github_inbox]`, leaving the rest of config.toml (comments too) as it is."""
    if label is not None and (bad := _label_problem(label)):
        raise ValueError(bad)
    if enabled and label is None:
        raise ValueError("cannot enable the inbox without a label")
    values = {"enabled": json.dumps(enabled)}
    if label is not None:
        values["label"] = json.dumps(label)
    with _save_lock:
        cfg = get_config()
        text = cfg.config_file.read_text() if cfg.config_file.exists() else ""
        lines = text.splitlines()
        header = re.compile(rf"\s*\[\s*{_INBOX_TABLE}\s*\]\s*(#.*)?$")
        start = next((i for i, line in enumerate(lines) if header.match(line)), None)
        if start is None:
            table = [f"[{_INBOX_TABLE}]"] + [f"{k} = {v}" for k, v in values.items()]
            new_lines = lines + ([""] if lines else []) + table
        else:
            end = next((i for i in range(start + 1, len(lines)) if re.match(r"\s*\[", lines[i])), len(lines))
            body, done = [], set()
            for line in lines[start + 1:end]:
                m = re.match(r"\s*(\w+)\s*=", line)
                if m and m.group(1) in values:
                    if m.group(1) not in done:
                        body.append(f"{m.group(1)} = {values[m.group(1)]}")
                        done.add(m.group(1))
                elif m and m.group(1) == "label" and label is None:
                    continue  # saving without a label clears the old one
                else:
                    body.append(line)
            while body and not body[-1].strip():  # keep new keys next to the others, not after a blank gap
                body.pop()
            body += [f"{k} = {v}" for k, v in values.items() if k not in done]
            blank_after = [""] if end < len(lines) else []
            new_lines = lines[:start + 1] + body + blank_after + lines[end:]
        new = "\n".join(new_lines) + "\n"
        tomllib.loads(new)  # never write a file wm can't read back
        cfg.config_file.write_text(new)
        get_config.cache_clear()


@lru_cache(maxsize=1)
def get_config() -> Config:
    cfg = load_config()
    cfg.home.mkdir(parents=True, exist_ok=True)
    return cfg

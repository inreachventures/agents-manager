import os
import subprocess
import threading
import uuid
from pathlib import Path

import pytest

from agentmgr import config, inbox_github


def sh(cwd, *args):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def make_repo(root: Path, origins: Path, name: str) -> Path:
    """A bare 'origin' with one commit on main, cloned into the code root."""
    bare = origins / f"{name}.git"
    sh(origins, "git", "init", "-q", "--bare", "-b", "main", str(bare))
    seed = origins / f"{name}-seed"
    sh(origins, "git", "clone", "-q", str(bare), str(seed))
    (seed / "README.md").write_text(f"# {name}\n")
    sh(seed, "git", "add", ".")
    sh(seed, "git", "commit", "-q", "-m", "init")
    sh(seed, "git", "push", "-q", "origin", "HEAD:main")
    clone = root / name
    sh(root, "git", "clone", "-q", str(bare), str(clone))
    return clone


@pytest.fixture(autouse=True)
def no_github(monkeypatch):
    """No test reaches GitHub: gh "fails" unless the test replaces inbox_github.gh itself."""
    monkeypatch.setattr("agentmgr.inbox_github.gh", lambda args: inbox_github.GhResult(1, "", "gh is stubbed in tests"))
    monkeypatch.setattr("agentmgr.server._login", None)


@pytest.fixture
def tmux_socket():
    """A tmux server name of this test's own. tmux keeps its sockets in one folder per user, so the name has to differ
    between pytest-xdist workers and between test runs at the same time in other checkouts; tmp_path.name doesn't."""
    name = f"agentmgr-test-{uuid.uuid4().hex[:12]}"
    yield name
    socket = Path(os.environ.get("TMUX_TMPDIR") or "/tmp") / f"tmux-{os.getuid()}" / name
    if socket.exists():
        subprocess.run(["tmux", "-L", name, "kill-server"], capture_output=True)
        socket.unlink(missing_ok=True)  # tmux leaves the file behind


def join_threads(before: set[threading.Thread]) -> None:
    """Wait for the threads the test started, such as a Server's background loops: one still in a state push after the
    test would open the database of the next test, or the real ~/.agents-manager once HOME is restored."""
    for t in set(threading.enumerate()) - before:
        if not t.name.startswith("wm-plugin-request-"):  # a Server's plugin workers idle for ever, touching nothing
            t.join(15)
            assert not t.is_alive(), f"{t.name} outlived its test"


@pytest.fixture
def env(tmp_path, monkeypatch, tmux_socket):
    code = tmp_path / "code"
    origins = tmp_path / "origins"
    code.mkdir()
    origins.mkdir()
    (tmp_path / "userhome").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "userhome"))
    monkeypatch.setenv("AGENTMGR_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AGENTMGR_CODE_ROOTS", str(code))
    monkeypatch.setenv("AGENTMGR_WORKSTREAMS_DIR", str(tmp_path / "workstreams"))
    monkeypatch.setenv("AGENTMGR_TMUX_SOCKET", tmux_socket)
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@example.com")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@example.com")
    monkeypatch.delenv("AGENTMGR_AUX", raising=False)  # a test run from an auxiliary session is not one itself
    monkeypatch.delenv("AGENTMGR_PLUGINS_DIR", raising=False)  # plugins under the test's own home, none by default
    config.get_config.cache_clear()
    for name in ("acme-web", "acme-ml-pipeline", "release-tools"):
        make_repo(code, origins, name)
    threads = set(threading.enumerate())
    yield type("Env", (), {"code": code, "origins": origins, "root": tmp_path,
                           "workstreams": tmp_path / "workstreams"})
    join_threads(threads)
    config.get_config.cache_clear()

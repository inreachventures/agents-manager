from agentmgr import db, inbox
from agentmgr.config import GithubInbox
from agentmgr.holds import BUILTIN_ASK_TOOLS


def _settings(**kw):
    base = dict(enabled=True, label="ws-alice", permission_mode="auto", ask_tools=["Bash(rm:*)"], env={"A": "1"},
                interval_seconds=60)
    return GithubInbox(**{**base, **kw})


def _item(repo="acme-web", number=3, title="Fix the login redirect loop", body="Steps:\n\n1. log in"):
    return inbox.Item(external_id=f"github:acme/web#{number}", repo=repo, title=title, body=body,
                      url=f"https://github.com/acme/web/issues/{number}", number=number)


def test_name_from_title():
    assert inbox.name_from_title("Fix the login redirect loop", 1) == "fix the login"
    assert inbox.name_from_title("Dark-mode: toggle!", 1) == "dark mode toggle"
    assert inbox.name_from_title("🚀", 9) == "issue 9"


def test_task_markdown_quotes_the_body():
    text = inbox.task_markdown(_item(body="line one\n\nline two"))
    assert "> line one\n>\n> line two" in text
    assert "https://github.com/acme/web/issues/3" in text
    assert "comments on the issue are other people's" in text
    assert "`wm comment <this workstream's key> --body-file <file>`" in text
    assert text.startswith("## Goal\nFix the login redirect loop")
    assert "- [ ] Replace this with real criteria before changing code." in text
    assert not text.startswith("---")


def test_start_creates_with_held_rules(env):
    outcome = inbox.start(_item(), _settings(), launch=False)
    assert outcome.kind == "created" and outcome.name == "fix the login"
    conn = db.connect()
    launch = db.get_launch(conn, outcome.key)
    assert launch.asks_until_takeover and launch.permission_mode == "auto"
    assert "mcp__*" in launch.ask_tools and "Bash(rm:*)" in launch.ask_tools
    assert set(BUILTIN_ASK_TOOLS) <= set(launch.ask_tools)
    assert launch.env == {"A": "1"}
    assert db.find_by_external_id(conn, "github:acme/web#3").key == outcome.key
    ws = db.get_workstream(conn, outcome.key)
    assert "## Intake" not in (ws.path / "CLAUDE.md").read_text()
    assert "Fix the login redirect loop" in (ws.path / "TASK.md").read_text()


def test_start_twice_is_existing(env):
    first = inbox.start(_item(), _settings(), launch=False)
    second = inbox.start(_item(), _settings(), launch=False)
    assert second.kind == "existing" and second.key == first.key
    assert len(db.list_workstreams(db.connect())) == 1


def test_start_unknown_repo_fails(env):
    outcome = inbox.start(_item(repo="nope"), _settings(), launch=False)
    assert outcome.kind == "failed" and outcome.key is None and outcome.detail
    assert db.list_workstreams(db.connect()) == []

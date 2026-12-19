import fcntl
import json

import pytest

from agentmgr import config, db, inbox, inbox_github, workstream
from agentmgr.config import GithubInbox
from agentmgr.inbox_github import GhResult

from .conftest import sh

LOGIN = "alice"


def _settings(**kw):
    base = dict(enabled=True, label="ws-alice", permission_mode="auto", ask_tools=[], env={}, interval_seconds=60)
    return GithubInbox(**{**base, **kw})


def _issue(author=LOGIN, assignees=(LOGIN,), editor=None, events=((LOGIN, "ws-alice"),), title="Fix the login loop",
           body="Steps"):
    return {"title": title, "body": body, "url": "", "author": {"login": author} if author else None,
            "editor": {"login": editor} if editor else None,
            "assignees": {"nodes": [{"login": a} for a in assignees]},
            "timelineItems": {"nodes": [{"label": {"name": lab}, "actor": {"login": who}} for who, lab in events]}}


class FakeGh:
    """Replaces `inbox_github.gh`: answers by command and records every call."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.issues: dict[tuple[str, int], dict] = {}  # (owner/repo lower, number) -> graphql issue
        self.created: dict[tuple[str, int], str] = {}
        self.delete = GhResult(0, "", "")

    def add(self, slug, number, issue=None, created="2026-01-01T00:00:00Z"):
        self.issues[(slug, number)] = issue or _issue()
        self.created[(slug, number)] = created

    def kinds(self):
        out = []
        for c in self.calls:
            if c[:2] == ["api", "graphql"]:
                out.append("graphql")
            elif c[:3] == ["api", "-X", "DELETE"]:
                out.append("delete")
            elif c[:3] == ["api", "-X", "POST"]:
                out.append("post")
            elif c[:2] == ["issue", "comment"]:
                out.append("comment")
            elif c[:2] == ["search", "issues"]:
                out.append("search")
            else:
                out.append(" ".join(c[:2]))
        return out

    def comments(self):
        return [c[c.index("--body") + 1] for c in self.calls if c[:2] == ["issue", "comment"]]

    def __call__(self, args):
        self.calls.append(args)
        if args[:2] == ["api", "user"]:
            return GhResult(0, LOGIN + "\n", "")
        if args[:2] == ["search", "issues"]:
            found = sorted(self.issues, key=lambda k: self.created[k])
            return GhResult(0, json.dumps([{"repository": {"nameWithOwner": s}, "number": n, "title": "t",
                                            "url": f"https://github.com/{s}/issues/{n}",
                                            "createdAt": self.created[(s, n)]} for s, n in found]), "")
        if args[:2] == ["api", "graphql"]:
            fields = dict(a.split("=", 1) for a in args if "=" in a and not a.startswith("query="))
            key = (f"{fields['owner']}/{fields['name']}", int(fields["number"]))
            return GhResult(0, json.dumps({"data": {"repository": {"issue": self.issues[key]}}}), "")
        if args[:3] == ["api", "-X", "DELETE"]:
            return self.delete
        if args[:3] == ["api", "-X", "POST"]:
            return GhResult(0, "", "")
        if args[:2] == ["issue", "comment"]:
            return GhResult(0, "", "")
        raise AssertionError(f"unexpected gh call {args}")


@pytest.fixture
def fake(monkeypatch):
    f = FakeGh()
    monkeypatch.setattr(inbox_github, "gh", f)
    monkeypatch.setattr(inbox_github.notify, "notify", lambda *a: None)
    return f


@pytest.fixture
def web(env):
    sh(env.code / "acme-web", "git", "remote", "set-url", "origin", "git@github.com:Acme/Web.git")
    return env


def test_repo_map_ssh_and_https(env):
    sh(env.code / "acme-web", "git", "remote", "set-url", "origin", "git@github.com:Acme/Web.git")
    sh(env.code / "release-tools", "git", "remote", "set-url", "origin", "https://github.com/Acme/Tools.git")
    sh(env.code / "acme-ml-pipeline", "git", "remote", "set-url", "origin", "git@gitlab.com:acme/ml.git")
    assert inbox_github.repo_map() == {"acme/web": "acme-web", "acme/tools": "release-tools"}


def _vet(fake, issue):
    fake.issues[("acme/web", 1)] = issue
    return inbox_github.vet("acme", "web", 1, "ws-alice", LOGIN)


def test_vet_accepts_a_wholly_own_issue(fake):
    issue, reason = _vet(fake, _issue())
    assert reason is None and issue["title"] == "Fix the login loop"


def test_vet_other_author(fake):
    issue, reason = _vet(fake, _issue(author="mallory"))
    assert issue is None and "mallory" in reason


def test_vet_deleted_author(fake):
    assert _vet(fake, _issue(author=None))[0] is None


def test_vet_not_assigned(fake):
    issue, reason = _vet(fake, _issue(assignees=("bob",)))
    assert issue is None and "not assigned" in reason


def test_vet_last_labeller_decides(fake):
    issue, reason = _vet(fake, _issue(events=((LOGIN, "ws-alice"), ("mallory", "ws-alice"))))
    assert issue is None and "mallory" in reason


def test_vet_earlier_other_labeller_does_not_matter(fake):
    assert _vet(fake, _issue(events=(("mallory", "ws-alice"), (LOGIN, "ws-alice"))))[1] is None


def test_vet_other_labels_are_ignored(fake):
    issue, reason = _vet(fake, _issue(events=((LOGIN, "ws-alice"), ("mallory", "bug"))))
    assert reason is None


def test_vet_no_labeled_event(fake):
    assert _vet(fake, _issue(events=((LOGIN, "bug"),)))[0] is None


def test_vet_other_editor(fake):
    issue, reason = _vet(fake, _issue(editor="mallory"))
    assert issue is None and "edited by mallory" in reason


def test_vet_own_editor_is_fine(fake):
    assert _vet(fake, _issue(editor=LOGIN))[1] is None


def test_vet_gh_failure_is_a_reason(monkeypatch):
    monkeypatch.setattr(inbox_github, "gh", lambda a: GhResult(1, "", "boom"))
    assert inbox_github.vet("acme", "web", 1, "ws-alice", LOGIN)[0] is None


def test_claim_quotes_the_label(fake):
    assert inbox_github.claim("acme/web", 3, "ws/a b") == "claimed"
    assert fake.calls[-1] == ["api", "-X", "DELETE", "repos/acme/web/issues/3/labels/ws%2Fa%20b"]


def test_off_makes_no_gh_call(fake, env):
    assert inbox_github.check(_settings(enabled=False), launch=False) == []
    assert inbox_github.check(_settings(label=None), launch=False) == []
    assert fake.calls == []


def test_check_creates_and_comments(fake, web):
    fake.add("acme/web", 3)
    [out] = inbox_github.check(_settings(), launch=False)
    assert out.kind == "created"
    assert fake.kinds() == ["api user", "search", "graphql", "delete", "comment"]
    host = inbox_github.hostname()
    assert fake.comments() == [f"Started {out.key} ({out.name}) on {host}."]
    assert db.find_by_external_id(db.connect(), "github:acme/web#3").key == out.key


def test_claim_404_backs_off(fake, web):
    fake.add("acme/web", 3)
    fake.delete = GhResult(1, "", "gh: Label does not exist (HTTP 404)")
    [out] = inbox_github.check(_settings(), launch=False)
    assert out.kind == "taken"
    assert db.list_workstreams(db.connect()) == [] and fake.comments() == []


def test_claim_error_creates_nothing(fake, web):
    fake.add("acme/web", 3)
    fake.delete = GhResult(1, "", "network down")
    [out] = inbox_github.check(_settings(), launch=False)
    assert out.kind == "failed" and db.list_workstreams(db.connect()) == [] and fake.comments() == []


def test_failed_new_puts_label_back(fake, web, monkeypatch):
    fake.add("acme/web", 3)

    def boom(**kw):
        raise workstream.WorkstreamError("checkout broken")
    monkeypatch.setattr(workstream, "new", boom)
    [out] = inbox_github.check(_settings(), launch=False)
    assert out.kind == "failed" and "checkout broken" in out.detail
    assert fake.kinds() == ["api user", "search", "graphql", "delete", "post"]
    assert fake.calls[-1] == ["api", "-X", "POST", "repos/acme/web/issues/3/labels", "-f", "labels[]=ws-alice"]


def test_unexpected_error_in_new_puts_label_back(fake, web, monkeypatch):
    fake.add("acme/web", 3)

    def boom(**kw):
        raise RuntimeError("surprise")
    monkeypatch.setattr(workstream, "new", boom)
    [out] = inbox_github.check(_settings(), launch=False)
    assert out.kind == "failed" and fake.kinds()[-1] == "post"


def test_unknown_repo_is_skipped_with_comment(fake, web):
    fake.add("other/thing", 4)
    [out] = inbox_github.check(_settings(), launch=False)
    assert out.kind == "skipped"
    assert fake.kinds()[-2:] == ["delete", "comment"]
    assert fake.comments()[0].startswith("Skipped: other/thing is not one of the repos wm knows on ")
    assert db.list_workstreams(db.connect()) == []


def test_already_held(fake, web):
    first = inbox.start(inbox.Item("github:acme/web#3", "acme-web", "Fix it", "b", "u", 3), _settings(), launch=False)
    fake.add("acme/web", 3)
    [out] = inbox_github.check(_settings(), launch=False)
    assert out.kind == "existing"
    assert fake.comments() == [f"Already in {first.key} ({first.name})."]


def test_cap_and_order(fake, web):
    for n in range(1, 8):
        fake.add("acme/web", n, created=f"2026-01-0{n}T00:00:00Z")
    outs = inbox_github.check(_settings(), launch=False)
    assert [o.kind for o in outs] == ["created"] * 5
    assert len(db.list_workstreams(db.connect())) == 5
    assert sum(1 for c in fake.calls if c[:3] == ["api", "-X", "DELETE"]) == 5
    deleted = [c[3] for c in fake.calls if c[:3] == ["api", "-X", "DELETE"]]
    assert deleted == [f"repos/acme/web/issues/{n}/labels/ws-alice" for n in range(1, 6)]


def test_lock_refuses_second_pass(fake, web):
    lock = open(config.get_config().home / "inbox.lock", "a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with pytest.raises(inbox_github.Busy):
            inbox_github.check(_settings(), launch=False)
    finally:
        lock.close()
    assert fake.calls == []


def test_ignored_issue_is_left_alone(fake, web):
    fake.add("acme/web", 3, _issue(author="mallory"))
    [out] = inbox_github.check(_settings(), launch=False)
    assert out.kind == "ignored" and "mallory" in out.detail
    assert fake.kinds() == ["api user", "search", "graphql"]


def test_search_failure_raises(monkeypatch, web):
    monkeypatch.setattr(inbox_github, "gh", lambda a: GhResult(0, "me\n", "") if a[:2] == ["api", "user"]
                        else GhResult(1, "", "no auth"))
    with pytest.raises(inbox_github.GhError):
        inbox_github.check(_settings(), launch=False)

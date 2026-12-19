import pytest

from agentmgr import holds


def held(tool: str, command: str | None) -> bool:
    return any(holds.rule_matches(rule, tool, command) for rule in holds.BUILTIN_ASK_TOOLS)


@pytest.mark.parametrize("tool, command", [
    ("mcp__slack__read_channel", None),
    ("Bash", "gh pr merge 3 --squash"),
    ("Bash", "gh issue close 3"),
    ("Bash", "gh issue edit 3 --add-label x"),
    ("Bash", "gh api repos/a/b/issues"),
    ("Bash", "gh api"),
    ("Bash", "git push origin main"),
    ("Bash", "git push -f origin master"),
    ("Bash", "git push origin main --force"),
    ("Bash", "git push origin HEAD:main"),
    ("Bash", "git push origin x:master"),
    ("Bash", "git push origin +HEAD:refs/heads/main"),
    ("Bash", "git push main"),
    ("Bash", "git -C acme-web push origin main"),
    ("Bash", "git -C acme-web push origin HEAD:main"),
    ("Bash", "git push --all"),
    ("Bash", "git push --mirror origin"),
    ("Bash", "git push origin --all"),
    ("Bash", "gh release create v1"),
    ("Bash", "gh pr review 3 --approve"),
    ("Bash", "gh pr comment 3 -b hi"),
    ("Bash", "gh workflow run ci.yml"),
    ("Bash", "gh run rerun 9"),
    ("Bash", "gh repo delete acme/web --yes"),
    ("Bash", "gh secret set X"),
    ("Bash", "gh label create bug"),
    ("Bash", "gh cache delete 4"),
    ("Bash", "gh gist create f.txt"),
    ("Bash", "gh issue comment 3 -b x"),
    ("Bash", "gh issue -R other/web comment 7 -b x"),
    ("Bash", "gh issue -R other/web close 3"),
    ("Bash", "gh pr -R acme/web merge 3"),
    ("Bash", "gh alias set m 'pr merge'"),
    ("Bash", "gh extension install x/y"),
    ("Bash", "gh auth token"),
    ("Bash", "gh project item-add 1"),
    ("Bash", "gh ssh-key add k.pub"),
    ("Bash", "gh codespace delete -c x"),
    ("Bash", 'git push origin "main"'),
    ("Bash", "git push origin 'HEAD:main'"),
    ("Bash", 'git push origin HEAD:"master"'),
    ("Bash", "gh pr revert 3"),
    ("Bash", "gh pr -R acme/web revert 3"),
    ("Bash", "gh repo autolink create JIRA- https://x/<num>"),
    ("Bash", "gh repo -R acme/web autolink delete 4 --yes"),
    ("Bash", "gh repo autolink -R acme/web create X- https://x/<num>"),
    ("Bash", "gh agent-task create 'fix it'"),
    ("Bash", "gh agent-task -R acme/web create 'fix it'"),
])
def test_held(tool, command):
    assert held(tool, command)


@pytest.mark.parametrize("command", [
    "git push -u origin ws-7-fix",
    "git push",
    "git push origin HEAD",
    "git push origin ws-7-main-fix",
    "git push origin x:mainline",
    "git -C acme-web push -u origin ws-7-fix",
    "gh pr create --fill",
    "wm comment WS-1 --body hi",
    "gh auth status",
    "gh issue view 3",
    "gh pr view",
    "gh repo view acme/web",
    "gh repo autolink list",
    "gh agent-task list",
    "git commit -m main",
    "git commit -m 'push to main'",
])
def test_not_held(command):
    assert not held("Bash", command)


def test_rule_matching_follows_claude_code():
    assert holds.rule_matches("Bash(gh api *)", "Bash", "gh api repos/a/b")
    assert not holds.rule_matches("Bash(gh api *)", "Bash", "gh apis x")
    assert not holds.rule_matches("Bash(gh api *)", "Edit", "gh api x")
    assert not holds.rule_matches("Bash(gh api *)", "Bash", None)
    assert holds.rule_matches("mcp__*", "mcp__a__b", None)
    assert not holds.rule_matches("mcp__*", "Bash", "ls")
    # ? and [ are literal, not wildcards
    assert not holds.rule_matches("Bash(ls ?)", "Bash", "ls x")
    assert holds.rule_matches("Bash(ls [a])", "Bash", "ls [a]")


@pytest.mark.parametrize("url, repo", [
    ("git@github.com:Acme/Web.git", "acme/web"),
    ("https://github.com/acme/web", "acme/web"),
    ("https://github.com/acme/web.git", "acme/web"),
    ("https://github.com/acme/web/", "acme/web"),
    ("https://x-access-token@github.com/acme/web.git", "acme/web"),
    ("ssh://git@github.com/acme/web.git", "acme/web"),
    ("git@gitlab.com:acme/web.git", None),
    ("https://gitlab.com/acme/web", None),
    ("https://github.com.evil.example/acme/web", None),
    ("git@github.com:acme", None),
    ("/Users/x/code/web", None),
    ("", None),
])
def test_parse_github_remote(url, repo):
    assert holds.parse_github_remote(url) == repo

# wm in the terminal

Everything [Workstreams.app](../README.md) does, `wm` also does in the terminal: a dashboard of every workstream,
the Claude sessions it opens, and the commands behind both. Sessions live in `wm`'s own tmux server, so the app and
the terminal dashboard can be used side by side on the same workstreams.

![The wm dashboard: ten workstreams with their status, and the git, PR and CI state of every repo](../assets/dashboard.png)

## Install

Requires macOS, git, tmux, Claude Code, and optionally `gh` for PR and CI status.

**With the app installed**, it already carries `wm`: Settings → wm shows the command that puts it on your PATH.

**From source:**

```sh
brew install tmux
git clone https://github.com/inreachventures/agents-manager.git ~/code/agents-manager && cd ~/code/agents-manager
python3.12 -m venv .venv && .venv/bin/pip install -e .   # or: uv tool install -e .
ln -sf "$PWD/.venv/bin/wm" ~/.local/bin/wm               # Claude sessions call `wm` during intake
wm doctor                                                # checks tools, PATH and Claude folder trust
```

## Quick start

Run `wm` to open the dashboard, press `n` and describe the task in the Claude session that opens:

> "This is PROJ-313. Add a dark mode toggle: acme-api needs to store the preference and the web UI needs the
> toggle. Done when both are merged."

Claude names the workstream (`PROJ-313 dark mode toggle`), writes `TASK.md`, attaches `acme-api` and `acme-web` as
worktrees on `proj-313-dark-mode-toggle`, summarises the plan and waits for your **"go"**. Then press `C-b h` to go
back to the dashboard and get on with other work. When the PRs are merged, press `x` to archive.

## The dashboard

| Key | What it does |
|---|---|
| `n` | New workstream: a Claude session opens and you describe the task |
| `enter` | Jump into the selected workstream's Claude session |
| `a` | Attach another repo to the selected workstream |
| `r` | Resume a stopped session, in the same conversation (after a reboot, say) |
| `b` | Rebase every branch of the task that is behind its base; conflicts go to Claude |
| `x` | Archive: safety check, then stop the session and remove the worktrees |
| `v` | Show archived workstreams; `u` restores one with its worktrees and conversation |
| `p` | Refresh git, PR and CI state now |
| `q` | Leave the dashboard; sessions keep running |

Anywhere in `wm`'s tmux: `C-b h` back to the dashboard · `C-b n` next session waiting on you · `C-b d` detach.

## Commands

The dashboard and Claude both use these; `wm <command> --help` explains each.

| Command | What it does |
|---|---|
| `wm new` | Create a workstream. With no arguments you land in Claude and describe the task |
| `wm set` | Set a workstream's 3-word name and ticket id, add or remove external ids, clear launch settings |
| `wm comment` | Comment on the GitHub issue that started a workstream (its first `github:` external id): `--body TEXT` or `--body-file PATH` (`-` for stdin); see [GitHub inbox](#github-inbox) |
| `wm inbox check` | One pass over your GitHub issues, starting a workstream for each that qualifies; see [GitHub inbox](#github-inbox) |
| `wm find` | Print the workstream holding an external id, or working on a repo's branch |
| `wm add-repo` | Attach a repo: creates the worktree and branch inside the workstream folder |
| `wm remove-repo` | Detach a repo, only if it has no uncommitted changes or commits of its own (unless `--force`) |
| `wm open` | Switch to (or attach) a workstream's session; resumes it if it stopped |
| `wm resume` | Restart a stopped session with the same conversation |
| `wm archive` | Stop the session and remove the worktrees, after a safety report |
| `wm rebase` | Rebase the branches that are behind their base; ones already on origin are force-pushed with lease |
| `wm unarchive` | Restore an archived workstream: recreate its worktrees on the same branches |
| `wm ls` | List workstreams |
| `wm repos` | List (or fuzzy-match) repos under the code roots |
| `wm branches` | List the local and remote branches of a repo |
| `wm doctor` | Check the required tools |

## Creating workstreams from other tools

A script, a scheduled job or another agent can create a workstream with `wm new` and look one up
later with `wm find`. The caller gives each piece of work an external id. `wm` keeps it with the
workstream and refuses to create a second workstream for the same id.

### External ids

An id is a string of 1 to 200 characters. Use these forms so that tools and people agree:

- `github:<owner>/<repo>#<number>` for an issue or pull request, lower-case, for example `github:acme/web#12`
- `linear:<KEY-N>` for a Linear ticket, for example `linear:ACME-41`
- your own prefix for anything else, for example `acme-alerts:queue-stuck@2026-12-07`

A workstream can hold several ids, for example the alert that started it and the issue opened for
it later, but an id belongs to one workstream at most. An id stays taken after its workstream is
archived, so the same work does not get a second workstream later. To free an id, run
`wm set KEY --remove-external-id ID` on the workstream that holds it.

### `wm new` options for callers

| Option | Behaviour |
|---|---|
| `--external-id ID` | If a workstream (active or archived) already holds `ID`, nothing is created, the existing one is reported and the exit code is 0. Otherwise the workstream is created and `ID` is stored. |
| `--repo NAME@BRANCH` | Attach `NAME` on the existing branch `BRANCH`, as `wm add-repo --branch` does. If an active workstream is already on that repo and branch, nothing is created and that workstream is reported; with `--external-id`, the id is added to it unless another workstream holds it. Plain `--repo NAME` is unchanged. |
| `--task-file PATH` | Copy the file to the new workstream's `TASK.md` before `CLAUDE.md` is generated, so the session skips intake. Needs `--name`. Without `--task`, the session's first prompt is `TASK.md is written. Start on it now.`, so it starts on the task at once. |
| `--permission-mode MODE` | Passed to `claude --permission-mode`: one of `acceptEdits`, `auto`, `bypassPermissions`, `manual`, `dontAsk` or `plan`; any other value is a usage error. Stored with the workstream and used again by `resume` and `unarchive`. |
| `--env KEY=VALUE` (repeatable) | Added to the session's environment and applied again on `resume`. Values are stored in plain text in `wm`'s database, so do not put secrets in them. |
| `--deny-tool RULE` (repeatable) | Added to the workstream's `.claude/settings.json` deny rules. Deny rules hold in every permission mode, and nobody can approve them, including the user when they later work in the session. |
| `--ask-tool RULE` (repeatable) | Added to the workstream's `.claude/settings.json` ask rules. Claude Code asks before every matching call, in `auto` and `bypassPermissions` too, so an unattended session cannot run it, and a user who later works in the session can approve it. (In `dontAsk` mode Claude Code refuses a matching call instead of asking.) An unattended session that tries one waits on the prompt until someone answers, so tell it which actions to leave alone. Prefer this to `--deny-tool` for anything the user may want done once they take over, such as merging a PR. |
| `--asks-until-takeover` | The `--ask-tool` rules hold only until the user takes the session over: the first prompt typed into it other than the one `wm` started it with. Turns Claude Code starts on its own, such as a background task reporting back or a scheduled task or `/loop` wakeup firing, don't count. `wm` then removes them from the workstream's `.claude/settings.json`, which the running session reloads, and they do not come back on `resume`. The permission mode, environment and deny rules stay. Use it when the ask rules are there only to keep the unattended session off some actions, so the user is not asked before each one once they are working in it. Needs at least one `--ask-tool`. |
| `--json` | Print `{"key", "created", "archived", "folder"}` instead of prose. Python output from plugins while the workstream is made goes to stderr. Needs `--no-open` when a session starts, so a script cannot hang on `open`. |

```bash
wm new --name "queue stuck" --repo acme-web --repo acme-api@fix-retry \
  --external-id acme-alerts:queue-stuck@2026-12-07 --task-file brief.md \
  --permission-mode auto --env AWS_PROFILE=acme-readonly --deny-tool "Bash(rm *)" \
  --ask-tool "Bash(gh pr merge *)" --no-open --json
```

The session is started with the caller's environment, so the caller's `PATH` must reach `tmux` and
`claude`. A scheduled job often has a shorter `PATH` than a terminal does.

Run `wm` with a clean environment: drop the caller's own session variables and pass what the
session needs with `--env`. The tmux server copies the environment of the command that starts it,
and every session after that starts from that copy. So when a script's `wm new` is the first `wm`
command after a reboot, every later session inherits the script's environment, including the ones
the user opens from the dashboard or the app.

`--adopt` cannot be combined with `--external-id`, `--task-file`, `--permission-mode`, `--env`,
`--deny-tool`, `--ask-tool`, `--asks-until-takeover`, `--json` or a `--repo NAME@BRANCH`.

The id is checked before anything is made and stored once the workstream row exists, so of two
callers racing with the same id only one creates a workstream. The other is told the winner's key
while the winner may still be attaching repos or starting its session. If the winner then fails,
its workstream and id are removed, and the next call with that id creates the workstream afresh.

The `--permission-mode`, `--env`, `--deny-tool` and `--ask-tool` settings are kept until
`wm set KEY --clear-launch` removes them; the session started after that runs with the defaults.
With `--asks-until-takeover`, the ask rules alone go when the user takes over.

### `wm find`

```bash
wm find --external-id github:acme/web#12 --json
wm find --repo acme-web --branch ws-4-fix-retry
```

Give either `--external-id`, or `--repo` together with `--branch`. An id finds the workstream
holding it among all of that workstream's ids. It prints the workstream's key, or with `--json` an
object:

```json
{"key": "WS-4", "archived": false, "folder": "/Users/you/workstreams/WS-4",
 "external_ids": ["acme-alerts:queue-stuck@2026-12-07", "github:acme/web#12"],
 "launch": {"permission_mode": "auto", "env": {"AWS_PROFILE": "acme-readonly"}, "deny_tools": ["Bash(rm *)"],
            "ask_tools": ["Bash(gh pr merge *)"], "asks_until_takeover": false}}
```

`external_ids` lists the ids in the order they were added, and is empty when there are none.
`launch` is `null` when the workstream has no stored launch settings. A repo name is matched like in
`wm add-repo`. Archived workstreams are found by id but not by branch.

### `wm set --external-id`

`wm set KEY --external-id ID` adds an id to an existing workstream, for example one a person
started by hand. It succeeds without change if `KEY` already holds `ID`, and fails naming the holder
if another workstream does. `wm set KEY --remove-external-id ID` removes one of its ids; removing
an id it does not hold changes nothing and prints a note.
`wm set KEY --clear-launch` forgets its stored permission mode, environment, deny and ask rules. Without
`--name` or `--ticket`, these options also work on an archived workstream. `wm ls --json` shows each
workstream's `external_ids` and `launch` as `wm find --json` does. These two JSON outputs are the
only place `wm` prints stored `--env` values.

### Exit codes

| Command | 0 | 1 | 2 |
|---|---|---|---|
| `wm new` | created, or an existing workstream was reported | invalid options or a failure | usage error, including an unknown `--permission-mode` |
| `wm find` | found | nothing found (no output on stdout or stderr) | invalid options, a repo not matched or ambiguous, or any other error |
| `wm set` | set | the id is held by another workstream, or invalid input | usage error |
| `wm inbox check` | the pass ran, or the inbox is off, not set up correctly, or busy with another pass | `gh` can't identify the user, or the search fails | usage error |
| `wm comment` | posted | no such workstream, it holds no GitHub issue id, not exactly one of `--body` and `--body-file`, an unreadable body file, or `gh` failed | usage error |

A usage error is one the command line parser catches before `wm` runs: an unknown option or an
option missing its value. Every command exits 2 on one.

## GitHub inbox

`wm` can start a workstream from a GitHub issue, so you can ask for work from your phone and find a session already
at work when you get back. It is off until you turn it on, needs no credentials beyond a logged-in `gh`, and only
ever acts on issues that are wholly yours.

### Turn it on

In the app, Settings → wm → "Start workstreams from GitHub issues", or in `~/.agents-manager/config.toml`:

```toml
[github_inbox]
enabled = true
label = "ws-alice"                        # your own label; there is no default
permission_mode = "auto"                  # "auto" starts work at once; "plan" plans, then waits for you
ask_tools = ["Bash(terraform apply *)"]   # held until you take over, on top of the built-in list below
env = { AWS_PROFILE = "readonly" }        # the session's environment, as `wm new --env`; not for secrets
interval_seconds = 120                    # how often the app checks; at least 30
```

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Turns the feature on. |
| `label` | none | Your label. Required: `enabled = true` without one does nothing, and `wm doctor` says so. |
| `permission_mode` | `"auto"` | Passed to `wm new --permission-mode`; any mode it accepts except `bypassPermissions`, which also skips Claude Code's protection of `.claude/`. |
| `ask_tools` | `[]` | Extra Claude Code permission rules to hold, added to the built-in ones. |
| `env` | `{}` | Passed as `--env`, with the same rule: `PATH` and `AGENTMGR_*` keys are refused, since `wm` sets them. |
| `interval_seconds` | `120` | Time between checks while the app (or the dashboard) is running. |

A malformed value switches the inbox off until it is fixed; `wm doctor` reports it. It never guesses.

Create the label in every repo you want to use it in. The issue's repo must be one `wm` already knows (under a code
root or in `repos`, with a GitHub `origin`). `wm` never clones or touches any other repo.

### What counts as a request

An open issue is used only if all five hold:

1. you opened it,
2. it is assigned to you,
3. it carries your own label,
4. you were the one who added that label, and
5. nobody but you has ever edited its title or body.

The checks use the `gh` user, they run on every issue, and nothing relaxes them: not a public repo, not a shared one
where others can label or assign, not a setting. An issue that fails one is left alone, with no comment and no label
change; the app shows a notice saying why. If GitHub has more edits or events than one query returns, the issue is
rejected rather than guessed about.

The task is the issue's title and body. Its comments are not read.

### `wm inbox check`

One pass: finds the issues that qualify and starts a workstream for each, at most 5 per pass, oldest first.
It prints one line per issue (`created`, `existing`, `skipped`, `failed` and so on); `--json` prints them as a list.
It says so and does nothing when the feature is off, or when the settings have a problem (run `wm doctor` to see
it). It exits 1 when `gh` can't identify the user or the search fails. Only one pass
runs at a time on a machine. The app runs the same pass every `interval_seconds`, at launch and on wake, and the
terminal dashboard runs it on the same timer while it is open.

`wm` claims an issue by removing your label, then creates the workstream, so two machines signed in as you cannot
both start it. It then leaves one comment on the issue:

| Outcome | Comment |
|---|---|
| Created | `Started WS-146 (<name>).` |
| Already in a workstream, including one you opened by hand | `Already in WS-88 (<name>).` |
| Repo not known to `wm` | `Skipped: <owner>/<repo> is not one of the repos wm knows on this machine. Add it under a code root and put the label back.` |

Comments never name the machine: on a public repo that would publish it. The local notification says what happened.

If creating the workstream fails, the label goes back and the next pass retries. The app shows each distinct failure
once per run; `wm inbox check` prints it every time.

### What the session may do unattended

The session starts in the configured permission mode and works without you, but everything that reaches other people
or shared systems is held until you type into it. It can read, edit, run tests, commit, push its own branch, open a
PR and comment on its own issue. These are held, and stay held until your first message:

| Held | Rules |
|---|---|
| Every MCP tool | `mcp__*`. `wm` can't tell which tools of a connector write, so it holds all of them, reads included. |
| GitHub writes other than opening a PR | `gh` issue (including `issue comment`), PR (except `pr create`; `pr revert` included), release, workflow, run, repo (including `repo autolink create` and `delete`), secret, variable, label, cache, gist, project, ssh-key, gpg-key, codespace and agent-task write subcommands; `gh alias`, `gh extension` and `gh auth token`; all of `gh api`. |
| Any push other than to its own branch | Ask rules hold `git push` to `main` or `master`, `--all` and `--mirror`, including refspecs such as `HEAD:main`; `wm`'s guard refuses every other push that isn't the workstream's own branch (below). |

The full list is `BUILTIN_ASK_TOOLS` in `src/agentmgr/holds.py`. You can add rules with `ask_tools` but not remove
built-in ones. The hold lifts when you send the first prompt and does not return on `wm resume`; if you want the
session to read a connector before then, take it over first. Only a prompt you type counts: a background task
reporting back, a message from another session, or a scheduled task or `/loop` wakeup the session set up leaves the
hold in place.

The session comments on its issue only with `wm comment KEY --body TEXT` (or `--body-file PATH`, `-` for standard
input). It posts to the first `github:` id the workstream holds, taken from `wm`'s own records and not from the
command line, so it cannot comment elsewhere. `wm comment` works on any workstream with a GitHub issue id, and fails
on one without. While unattended, a session can't use `wm comment` with another workstream's key, and can't change
its own external ids or launch settings with `wm set`. `wm comment KEY` is pre-approved only in a workstream started
unattended, and only until you take over; after that, and in any other workstream, it prompts like anything else
sent in your name.

The held rules match command text, so `wm`'s guard (its `PreToolUse` hook) also refuses these until you take over.
It reads commands behind `{ }`, `if`, `while`, `!`, inside `$(...)` and backticks, inside `bash -c` (and the other
shells) and `eval`, and past wrappers that run another program (`env`, `sudo`, `command`, `builtin`, `exec`,
`time -p`, `nohup`, `coproc`, `nice`, `timeout`, `xargs`, `uv run` and the like):

- every `tmux` command except reads (`list-*`, `display-message`, `show-*`, `has-session`, `capture-pane` and their
  short forms): typing into its own pane would count as you taking over, and a new window or shell command would run
  outside the guard;
- `wm new`, `resume`, `open`, `unarchive`, `app-server`, `dashboard` and `next`, and `claude` by any path: each
  starts a session without holds or can type into one. Running `wm`'s own code from Python (`python -m agentmgr`,
  or any Python command naming `agentmgr`) is refused for the same reason;
- any command naming the workstream's `.claude/settings` files, which hold the rules, or `wm`'s home folder
  (`~/.agents-manager`, `$AGENTMGR_HOME`), whose database decides them. The shared memory folder inside it stays
  open;
- `gh` or `git` run by a path rather than by name, since the rules match the name; `gh` with its flags before the
  command group (`gh -R owner/repo issue close 3`, which no rule matches: put them after); `gh pr checkout`;
- `git push` other than to its own branch on a configured remote. The push names the remote by name, never a URL or
  path (`https://…`, `git@host:…`, `/…`, `./…`, `~/…`, `file:…`, or `--repo`), and names the branch
  (`git push -u origin <branch>`, `HEAD:<branch>`, `<branch>:<branch>`). A bare `git push`, `git push origin` or
  `git push origin HEAD` goes wherever git config or the current `HEAD` says, so it is refused. Never `--tags`,
  `--delete`, `--all`, `--mirror`, `--prune` or a `:ref` deletion;
- what could change where a push goes or which branch `HEAD` is on: `git -c`, `git config` changes, `git remote`
  other than listing it (`git remote`, `-v`, `show`, `get-url`), `git symbolic-ref` moving `HEAD`, and setting
  `GIT_DIR`, `GIT_WORK_TREE`, `GIT_COMMON_DIR` or any `GIT_CONFIG*` variable;
- a program named by an expansion (`$(which git) push`), which the guard can't see.

The guard also refuses `wm hook` in attended sessions: it is for Claude Code's hooks, and a session calling it could
fake your first prompt. In every session, `git checkout <branch> --` with no path after the `--` is refused like any
other branch switch.

Both the held rules and the guard read command text, so they are best-effort. They stop mistakes, and instructions
injected through something the session reads, from reaching outside; they don't stop a session set on evading them.
A script the session writes and then runs, and shell writes to git's own files (its config, `HEAD`), pass both, and
fall to Claude Code's permission mode, which in auto mode means its own checks.

### Limits

- The held rules and the guard match command text (above). A script the session writes and runs, shell writes to
  git's files, and git aliases you have already defined fall to Claude Code's permission mode.
  Treat the list as a strong default, not a sandbox.
- A collaborator with write access to a repo could rename a label you once added to one of your issues into your
  inbox label. The issue's content is still yours, but the timing of the start isn't.
- Anything that acts on GitHub as you (an app you authorised, a token) counts as you.
- `permission_mode = "bypassPermissions"` is refused for the inbox: it also skips Claude Code's protection of
  `.claude/`, where the held rules live.
- A workstream that fails to start is retried every interval. The app reports it once per run.
- A Team or Enterprise admin can turn auto mode off. Claude Code then silently starts the session in manual mode,
  and it stops at the first permission prompt. If that is you, set `permission_mode = "plan"`.
- GitHub.com only, issues only, and only through `gh`. Nothing calls into your machine; it asks GitHub.
- If the Mac is shut or asleep, the issue waits on GitHub and is picked up on wake.
- Each pass looks at no more than the 50 oldest open issues that you opened, assigned to you and gave your label.
  Newer ones wait until older ones are claimed or lose the label, and an issue left alone for failing a check keeps
  its place among the 50 until you remove the label.

`wm doctor` checks that `gh` is installed and logged in to github.com and that the config values are valid.
It pairs well with two other Settings: Remote Control, to follow and steer the session from the Claude app, and
"Open Workstreams at login", so the inbox is checked after a reboot without opening the app.

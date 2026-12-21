# Start workstreams from GitHub issues

## Why

A workstream starts at the Mac: you press `n`, or a script calls `wm new`. When you are away from the Mac and
think of work for it, there is nowhere to put the request so that the work starts without you. If the laptop is
shut at the time, nothing can start it at all.

This change lets you start a workstream by opening a GitHub issue, from the GitHub app on a phone or anywhere
else. You give the issue a label. The next time `wm` is running, it finds the issue, creates a workstream for
it with the issue's repo attached and the task written from the issue, and starts a Claude session that begins
work at once. With Remote Control on (an existing setting), you can follow and steer that session from the
Claude app.

`wm` is open source, so this must make sense for anyone who installs it, not only for one setup: off by
default, no new credentials, safe defaults for a session that runs with nobody watching, and settings that
other people will want to change.

## Goals

- An open issue that **you wrote, that is assigned to you, and that carries your own label** becomes a
  workstream, once, as soon as `wm` is running. Each user picks their label in the app's Settings (for example
  `wm-alice`), so an issue can only ever start work on its owner's laptop.
- A request made while the laptop is shut or asleep waits on GitHub and starts after the laptop wakes, within
  a couple of minutes at most.
- The issue tells you what happened, in a comment: which workstream started, or why it was skipped.
- The session starts on the work without waiting for you and **gets as far as it can without running anything**:
  it reads the issue and the code, writes the plan into TASK.md, makes the change as file edits in its own repo
  folders and comments on the issue that started it. Everything else (running a command that changes anything,
  tests, commits, pushes, PRs, every MCP tool) is noted as waiting, and you approve it when you arrive.
- Anyone can turn it on from the app's Settings or `config.toml`, and `wm doctor` says when it can't work.
- The app can open at login, so after a reboot the inbox is checked without anyone opening the app.

## Non-goals

- Sources other than GitHub issues (Slack, Linear, Apple Reminders). The step that turns a request into a
  workstream is kept separate from the GitHub code so a later source can reuse it, but there is no plugin API
  for sources yet.
- Pull requests as triggers. Only issues.
- GitHub Enterprise hosts or anything `gh` is not logged in to.
- Webhooks or any server. `wm` checks GitHub itself; nothing on the internet calls into the laptop.
- Reading issue comments as part of the task. The task is the issue's title and body.
- Closing the issue. The PR that the session opens can close it, as it would for any workstream.

## Anti-goals

- **Anyone starting a session on someone else's machine.** This is the most serious way the feature can fail.
  The request must be wholly the laptop owner's: they opened the issue, it is assigned to them, it carries
  their own label, they added that label, and nobody else has edited the body. Anything else is never acted on,
  including on public repos where anyone can open issues and on shared repos where collaborators can edit,
  label or assign. There is no setting that lets other people's issues through.
- **Cloning or touching a repo `wm` does not already know.** The issue's repo must be one of the repos under
  the code roots or in `repos`. Otherwise the issue is skipped and told why.
- **Two workstreams for one issue,** including when the app's check and a `wm inbox check` in a terminal run
  at the same time, when two Macs signed in to the same GitHub account both have it on, and when a person
  already opened a workstream for that issue by hand.
- **Repeated comments.** Each issue gets one comment from `wm`, not one per check.
- **On by default.** A fresh install never polls GitHub or starts sessions until the user turns this on.

## Approaches considered

| Approach | Trade-off | Outcome |
|---|---|---|
| **Built into `wm`: a `wm inbox check` command, run by the app-server on a timer and on wake** | Every user gets it with an update and finds it in Settings. Reuses `wm`'s GitHub code and the external ids it already has (`github:<owner>/<repo>#<n>`). One more feature in core. | **Chosen** |
| A separate plugin, installed into the plugins folder | Core stays as it is, but users must find and install it, and the plugin API would need to grow anyway for a Settings switch and open-at-login | Rejected |
| A plugin API for "inbox sources", GitHub as the first | Most general, but designs an API from one example | Rejected for now; revisit when a second source exists |
| A launchd agent that runs `wm inbox check` | Works with the app closed, but adds an install step and a second scheduler; open-at-login covers the same need with a setting | Rejected |

Where to leave the request was also weighed: Slack (needs its own app and token, the repo must be guessed from
free text, no built-in dedup), Apple Reminders (good for voice, but no reply channel, no repo, and macOS
privacy prompts from a background process) and Linear (a paid tracker many users don't have). GitHub issues
carry the repo, have a stable id that `wm` already uses, and give a reply channel and PR links for free.

## Design

### Configuration

A table in `config.toml`, off unless `enabled` is true:

```toml
[github_inbox]
enabled = true
label = "wm-alice"                    # this user's own label; no default
env = { AWS_PROFILE = "readonly" }    # the session's environment
interval_seconds = 120
```

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Turns the whole feature on. |
| `label` | none | This user's label. Required: `enabled = true` without a label is a config error that `wm doctor` reports, and nothing is checked. Set in Settings (below). A personal label keeps one user's requests apart from another's on a shared repo, and apart from an unrelated `wm` or `ws` label in someone else's repo. |
| `env` | `{}` | Passed as `--env`. For example a read-only cloud profile. Not for secrets, as with `wm new --env`. The same keys are refused: `PATH` and `AGENTMGR_*` are config problems. |
| `interval_seconds` | `120` | How often the app-server checks. Minimum 30. |

There is no permission-mode setting: every inbox session starts the same way (next section).

A missing table, or a table without `enabled = true`, means off. A malformed value is reported by `wm doctor`
and the check does nothing until it is fixed; it never falls back to a guess.

The Settings switch and label field write `enabled` and `label` only and leave the rest of the file as it is, comments included, like
`save_remote_control` does. `_save_keys` handles top-level keys today; the builder extends it to a key inside
a table, or gives this table its own saver, with the same "never write a file you can't read back" rule.

### Prepare, then wait for the user

Every inbox session starts in Claude Code's `manual` permission mode (its default mode). In that mode a tool call
runs only if it is read-only or matches an allow rule; anything else stops at a permission prompt until someone
answers it. Allow rules fail closed: a command the rules don't name waits, however it is written (`bash -c`,
`eval`, a script, a wrapper), so the session's reach doesn't depend on wm reading command text.

The session's allow rules are wm's usual ones (`wm set KEY *`, `wm add-repo KEY *`, edits to TASK.md and the
shared memory folder, plugin extras) plus, for an inbox workstream:

| Pre-approved | Rule |
|---|---|
| File edits inside the workstream's repo folders | `Edit(./<folder>/**)` for each repo folder (a repo added later with `wm add-repo` once the session is resumed: the rules are fixed when it starts) |
| Reading its repos with git | `Bash(git -C <folder> status)`, `Bash(git -C <folder> diff)` and `Bash(git -C <folder> log --oneline)`, exactly, for each repo folder |
| Comments on the issue that started it | `Bash(wm comment KEY *)` |

Claude Code refuses edits to `.git` and its own `.claude/` settings even under a matching allow rule (checked on
Claude Code 2.1.353), and wm's guard still keeps edits inside the workstream. Edited files don't run until the
user approves a command, and then the user is there.

Manual mode asks before every git command a session runs from the workstream folder, read-only ones included
(`git -C repo log`, `cd repo && git status`), because a repo's hooks and config could run code. These repos are the
user's own, so three read-only commands are pre-approved exactly as written, in the `git -C <folder>` form, and
TASK.md tells the session to use them. The rules have no trailing `*`: `git log`, `diff` and `show` take
`--output=<path>` and `--format=<text>`, which together write any file anywhere, including the repo's `.git/config`,
whose `core.fsmonitor` or `diff.external` then runs code on the next `git status` or `git diff`. Exact rules let no
option through. Claude Code still asks when an allowed command is chained with another, redirected, or holds a
command substitution; a pipe into a read-only command such as `head` runs (checked on 2.1.353). *(Added after the
trial: the first inbox session stopped at a prompt on its very first `git -C … log`. Narrowed to exact commands after
review showed the wildcard form allowed `--output` and so code execution.)*

Nothing else is pre-approved: running tests, any command that changes something, commits, pushes, PRs, `gh`
writes and every MCP tool need the user's approval.

**Declining instead of waiting.** A prompt nobody answers stops the whole session, and models reach for Bash
constantly (`find -exec cat`, `git -C … log`), so a session left at a prompt gets almost nothing done. While the
user is away, wm's `PermissionRequest` hook (registered in every workstream's settings, a no-op elsewhere)
declines each permission prompt with a message: the step needs the user's approval and they are away, don't look for
another way to do it, note it in TASK.md as waiting, carry on, and when nothing else is left post a summary with
`wm comment` and end the turn. The session then keeps working on everything else. This is a convenience layered on
`manual` mode, not the protection: if the hook fails, is missing or is fooled, Claude Code shows its prompt, and
nothing runs without the user.

"Away" is a flag in the workstream's launch settings, set by the inbox. The user's first typed prompt clears it,
by the same test as `--asks-until-takeover`: not the prompt wm started the session with, and not a turn Claude
Code sends on its own, such as a scheduled wakeup. The `UserPromptSubmit` hook can't tell those apart, so wm decides
from the transcript, where Claude Code marks a person's prompt with `origin.kind` "human", at the turn's first
permission prompt, tool call or end. Checking at the permission prompt means the first step the user asks for
reaches them rather than being declined. From then on prompts reach the user, who approves the waiting steps one by
one or switches mode (Shift+Tab). The session stays in `manual` until the user changes it, and `wm resume` starts it
in `manual` again. A turn wrongly taken for the user would only end the declining early: the session then stops at
a prompt, which is safe.

**Telling the session.** The TASK.md wm writes for an inbox issue opens with a section saying that the session
was started from an issue while the user is away, that anything needing approval waits until they're back, and
that it should get as far as it can first: read the issue and the code, write real "Done when" criteria, plan,
make the changes as file edits (reading with Claude Code's read tools and `git -C <folder>`), list each declined
step in "Decisions & progress" as waiting and carry on, and when nothing else is left post a short summary on the
issue with `wm comment` and end its turn. TASK.md is imported into the session's
context, so the instruction survives compaction.

**Commenting on its own issue.** The session may post progress and questions on its issue, so the user sees
them in the GitHub app. It does so through `wm comment KEY --body TEXT` (or `--body-file PATH`), which posts to
the issue the workstream was started from. wm records that issue in the workstream's launch settings when the
inbox creates it and takes the target from there, never from the command line or from the external ids (which
the pre-approved `wm set` can change), so the session cannot point it anywhere else. `wm set --clear-launch`, also
pre-approved, only removes the session's own pre-approvals and the declining, so later prompts wait for the user. A workstream not started from an issue gets
an error from `wm comment`. Every other way to comment (`gh issue comment`, `gh api`) prompts like any other
command.

*(Changed after review and a live trial. The first design ran inbox sessions in `auto` mode with a built-in list
of ask rules held until the user's first typed prompt, plus a guard that refused ways around them. Two
reviews kept finding commands that matched no ask rule (`bash -c`, `find -exec`, a pipe into `sh`, `wm hook`
forged through `env -S`), because ask rules fail open. The trial showed that Claude Code runs the
`UserPromptSubmit` hook for a scheduled wakeup with no field that tells it from a typed prompt, so a wakeup the
session scheduled itself counted as the user arriving, the holds lifted, and the session closed its issue and
pushed to `main`. `plan` mode was considered and rejected: on Claude Code 2.1.353 it ran non-approved commands
with "plan mode on" shown. `acceptEdits` also ran non-approved shell commands that write files. `manual` held.)*

### What counts as a request

`gh search issues --author @me --assignee @me --label <label> --state open`, across everything the `gh` user can see, with
the fields needed below (repository, number, title, body, URL, author). Then, for each result:

1. The author must be the `gh` user, and the `gh` user must be among the assignees. The search already filters
   on both; check again on the result, because these are the lines that keep other people out.
2. The label must have been added by the `gh` user: the most recent `LABELED_EVENT` for that label in the issue's
   timeline has the `gh` user as its actor. A common name like `wm` may mean something else in someone
   else's repo, and on a shared repo a collaborator can label your issue.
3. Neither the title nor the body may have been edited by anyone else, ever: every body edit in the issue's
   `userContentEdits` and every `RENAMED_TITLE_EVENT` in its timeline is by the `gh` user. If GitHub returns more
   of either than one query fetches, the issue is rejected rather than guessed about. *(Changed during the build:
   the first version checked only the last body editor, which missed retitles and an earlier edit by someone
   else.)*
4. The repository is matched against the repos `wm` knows (`repos.discover`) by the GitHub `owner/name` of each
   repo's `origin` remote, compared lower-case. Remote URLs in SSH and HTTPS form both count. A repo whose
   `origin` is not on github.com is never matched.
5. No match on 2 or 3: the issue is left alone, with no comment and no label change, and a local notice says
   why (once per issue per app-server run). No match on 4: the issue is skipped with a comment (below).

Checks 1 to 3 need fields the search does not return; one GraphQL query per candidate issue (author,
assignees, body edits, title renames, the last few labeled events) gets them all. *(Builder check: settled by the designer, not asked of the user.)*

### Turning an issue into a workstream

For a matched issue, call the same code path as
`wm new --name NAME --repo REPO --external-id github:<owner>/<repo>#<n> --task-file TASK.md --permission-mode manual --no-open`,
in-process rather than through a subprocess, with launch settings that also record the issue (above) and the
inbox's `env`.

- **External id** `github:<owner>/<repo>#<n>`, lower-case, exactly the form intake already records. If any
  workstream holds it, active or archived, nothing is created (existing `AlreadyExists` path). That covers an
  issue someone already opened a workstream for by hand.
- **Name.** Names are at most 3 words. Take the first three words of the issue title that `normalize_name`
  keeps. The TASK.md tells the session to rename the workstream with `wm set` if that name reads badly.
- **TASK.md** is written from the issue in the existing format:
  - front matter with the key placeholder `wm new` fills, no ticket, the name;
  - a first section telling the session how to work while the user is away (above);
  - **Goal**: the issue title;
  - **Context**: a link to the issue, then its body verbatim inside a quote block, and a line saying the issue
    body is the user's request and its comments are other people's;
  - **Done when**: a single unchecked item telling the session to replace it with real criteria before
    changing code;
  - empty **Out of scope**, **Open questions**, **Decisions & progress**.
- **First prompt**: `wm new`'s default for `--task-file` ("TASK.md is written. Start on it now.").
- The session gets Remote Control if the user has that setting on, like every other session. Nothing
  inbox-specific.

### Claiming the issue

Removing the label is the claim. Before creating anything, the pass removes the label with
`DELETE /repos/{owner}/{repo}/issues/{n}/labels/{label}`. GitHub answers 404 when the label is no longer on the
issue, which means another pass (another Mac, or a terminal and the app on one Mac) claimed it first: this pass
leaves the issue alone. Only the pass whose removal succeeded goes on to create the workstream and comment.
Within one Mac, the lock below already keeps passes apart; the claim is what keeps two Macs apart.
*(Builder check: settled by the designer.)*

If creating the workstream then fails, the pass puts the label back so a later pass retries, and reports the
failure as below. If removing the label fails for any other reason (no network, no rights), nothing is
created and the next pass tries again.

### Telling the issue what happened

A claimed issue gets one comment. Because the label is gone, the next search no longer finds the issue, so
there is never a second comment.

| Outcome | Comment |
|---|---|
| Created | `Started WS-146 (<name>).` |
| Already held by a workstream | `Already in WS-88 (<name>).` |
| Repo not known to wm | `Skipped: <owner>/<repo> is not one of the repos wm knows on this machine. Add it under a code root and put the label back.` |

Comments carry no hostname: on a public repo it would publish the machine's name, which often includes its owner's. The local notification on the Mac that took it says so. If the comment fails, it is lost and the
workstream still exists; that is logged and not retried.

A local macOS notification also says what happened, through the existing `notify`.

### When a workstream can't be created

Any other failure from `new` (the repo checkout is broken, `claude` is missing, a git error) puts the label
back so the next check retries. To avoid a notice every two minutes, the app shows each distinct
(issue, error) once per app-server run, via `notice`. `wm inbox check` prints every failure each time.

### Running the check

- **`wm inbox check`**: one pass. Prints one line per issue (created, existing, skipped, failed) and exits 0
  unless the search itself failed. `--json` prints a list of those outcomes. Works whether or not the app is
  running, and when the feature is off it says so and exits 0 without contacting GitHub.
- **The app-server** runs the same pass every `interval_seconds` on a thread of its own, the way plugin `every`
  jobs run, only while the feature is on. It re-reads the config each pass, so turning the switch on or off
  takes effect at the next tick without a restart.
- **On wake and at launch** the app calls an RPC that runs a pass at once. The app learns of wake from
  `NSWorkspace.didWakeNotification`. Its problems (a failed search, an issue that failed or was left alone) go
  through the same once-per-run notices as the timer's.
- **The terminal dashboard** (`wm` with no arguments) runs the same pass on the same timer while it is open, so
  a user without the app gets it too. It has no wake hook; the timer picks up within one interval of waking.
  The lock keeps it and the app-server from running a pass at the same moment. *(Builder check: settled by the
  designer.)*
- **One pass at a time** across processes: a lock file in the `wm` home, taken without blocking. A pass that
  can't take it returns at once ("another check is running").
- **No more than 5 issues per pass**, oldest first, so a mislabelled batch can't start twenty sessions at once.
  The rest wait for the next pass. The search returns at most the 50 oldest labelled issues; newer ones wait until
  older ones are claimed or unlabelled, and the docs' Limits say so.

### Open at login

Settings → wm gains "Open Workstreams at login", using `SMAppService.mainApp`. Off by default. It is
independent of the inbox: it is useful on its own, and the inbox caption in Settings points to it.

### Settings and doctor

- Settings → wm gains "Start workstreams from GitHub issues": a switch and a text field for the label. The
  field is prefilled with `wm-<gh login>` when empty (the login is looked up again after ten minutes, in case
  the user switched `gh` accounts), and the switch can't be turned on while it is empty. The
  label must be a valid GitHub label name. The caption says that only issues you wrote, assigned to you and
  labelled by you, in repos `wm` knows, are used, and that you create the label in each repo you want to use it
  in. The other keys are edited in `config.toml`; the caption says so.
- `wm doctor`, when the feature is on: `gh` present, `gh auth status` logged in to github.com, and the config
  values valid. Each problem is one line, like the plugin problems.

### Docs

- `README.md`: a short section, "Starting workstreams from your phone", with the config snippet and the
  Remote Control and open-at-login settings it pairs with.
- `docs/cli.md`: `wm inbox check`, the config table, and the comment each outcome leaves.

## Left to the builder

- Module layout. The intent is a small source-neutral piece (an inbox item with repo, external id, name,
  TASK.md text, and a way to report the outcome back) and a GitHub module that produces items and posts
  outcomes, so a second source later only adds a module.
- How to extend `_save_keys` or add a table saver.
- RPC names, Settings captions and comment wording beyond the meaning given here.
- Tests: `wm comment` posting to the issue in the launch settings, ignoring external ids, and failing without
  one; inbox sessions starting in `manual` with the repo-folder edit and git-read rules and `wm comment` allowed,
  and other workstreams without them; the `PermissionRequest` hook declining while away, not after the user's
  first typed prompt, never in other workstreams; the author, assignee, labeller and editor checks each rejecting another user; an enabled config
  with no label doing nothing; the claim backing off on a 404
  and putting the label back after a failed `new`; repo matching over SSH and HTTPS remotes and a
  non-GitHub remote; an issue already held (active, archived, by hand); no second comment on the next pass; the lock refusing a second pass; the
  5-per-pass cap; feature off makes no `gh` call; doctor lines; the config saver keeping the rest of the file.
  `gh` is called through one function that tests replace.

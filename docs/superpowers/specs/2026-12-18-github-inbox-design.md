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
  `ws-alice`), so an issue can only ever start work on its owner's laptop.
- A request made while the laptop is shut or asleep waits on GitHub and starts after the laptop wakes, within
  a couple of minutes at most.
- The issue tells you what happened, in a comment: which workstream started, or why it was skipped.
- The session starts on the work without waiting for you, but **touches nothing outside its own workstream
  until you arrive**: it can read, edit, test, commit, push its own branch, open a PR and comment on the issue
  that started it; anything else that reaches
  other people or shared systems (messages, comments, merges, releases, pushes to the default branch, every
  MCP tool) waits for you. Once you type into the session, that hold lifts. A user who prefers it can have the
  session plan and wait instead.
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
label = "ws-alice"                    # this user's own label; no default
permission_mode = "auto"              # "auto": start work at once; "plan": plan, then wait for the user
ask_tools = ["Bash(terraform apply *)"]   # added to wm's own list; held until the user takes over
env = { AWS_PROFILE = "readonly" }    # the session's environment
interval_seconds = 120
```

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Turns the whole feature on. |
| `label` | none | This user's label. Required: `enabled = true` without a label is a config error that `wm doctor` reports, and nothing is checked. Set in Settings (below). A personal label keeps one user's requests apart from another's on a shared repo, and apart from an unrelated `wm` or `ws` label in someone else's repo. |
| `permission_mode` | `"auto"` | Passed to `wm new --permission-mode`. `"auto"` starts work at once. `"plan"` makes Claude Code plan first and wait for the user to accept the plan. Any mode `wm new` accepts is allowed. Auto mode is on every plan and provider with a supported model, but a Team or Enterprise admin can turn it off, and then Claude Code silently starts the session in manual mode, where it stops at the first permission prompt. The docs say so, and say to use `"plan"` in that case. |
| `ask_tools` | `[]` | Extra rules, added to wm's built-in list (next section). |
| `env` | `{}` | Passed as `--env`. For example a read-only cloud profile. Not for secrets, as with `wm new --env`. The same keys are refused: `PATH` and `AGENTMGR_*` are config problems. |
| `interval_seconds` | `120` | How often the app-server checks. Minimum 30. |

### Hold everything outward until the user arrives

Every inbox session gets wm's built-in ask rules plus the user's `ask_tools`, always with
`--asks-until-takeover`. The unattended session cannot run a matching call; the first prompt the user types
lifts them, and they don't come back on `resume`. This is what `wm new --ask-tool --asks-until-takeover`
already supports (WS-78, WS-105, WS-115), turned into a default that suits anyone.

Only a typed prompt is a takeover. Claude Code also runs the `UserPromptSubmit` hook for turns it starts on its
own: a background task or subagent reporting back and a message from another session arrive wrapped in a tag
(`<task-notification>` and the like), and a scheduled task or `/loop` wakeup arrives with a `source` of
`schedule_wakeup` or `loop_wakeup`. A typed prompt carries no `source`, so a prompt with any `source`, including
one wm doesn't know yet, leaves the holds in place. *(Added after review: a scheduled wakeup that the session set
up itself used to count as the user arriving. The `source` values come from Claude Code 2.1.353, whose protocol
notes say they match the hook's `source`; the public hooks docs don't list the field yet.)*

| Held | Rules |
|---|---|
| Every MCP tool, every server | `mcp__*`. wm cannot know which tools of someone's connectors write, so it holds them all, reads included: an ask rule beats a more specific allow rule, so reads can't be let through one by one. |
| GitHub writes other than opening a PR | `gh` issue (including `issue comment`), PR (except `pr create`), release, workflow, run, repo, secret, variable, label, cache, gist, project, ssh-key, gpg-key and codespace write subcommands; `gh alias` and `gh extension` (both can rename a held command); `gh auth token`; all of `gh api`. Each with flags allowed between the group and the subcommand (`gh issue -R o/r close 3`). |
| Pushes that aren't the workstream's own branch | `git push` to `main` or `master` (both `git` and `git -C …` forms, refspecs such as `HEAD:main`, quoted or not), `--all`, `--mirror` |

What the session may do unattended: read anything on disk, edit, run tests, commit, push its own branch, open
a PR, comment on the issue that started it through `wm comment`, and use `wm` on its own workstream.

**Commenting on its own issue.** The session may post progress and questions on its issue, so the user sees
them in the GitHub app. It does so through `wm comment KEY --body TEXT` (or `--body-file PATH`), which posts to
the first `github:<owner>/<repo>#<n>` id the workstream holds, the one that started it. wm takes the target
from its own database, never from the command line, so the session cannot point it anywhere else. Every other
way to comment (`gh issue comment`, `gh api`) is held like any other GitHub write. `Bash(wm comment KEY *)` joins
the pre-approved tools of workstreams started unattended (whose launch settings hold rules until takeover), next to `wm set KEY *`; elsewhere it prompts like any message sent in the user's name, and wm's guard refuses `wm comment` naming another
workstream's key. A workstream with no `github:` id gets an error from `wm comment`. The command is not specific
to the inbox: any workstream holding a GitHub issue id can use it.

*(Changed during the build: an earlier design let `gh issue comment` through and had the guard parse its target.
Review showed that parsing can't match how `gh` picks a repo (`gh repo set-default`, an `upstream` remote,
flags between `issue` and `comment`, `bash -c`), so a session could comment on another repo's issue. Holding
`gh issue comment` and posting through `wm` removes that surface.)*

**Closing the ways around the hold.** Ask rules match command text, so wm's `PreToolUse` guard also refuses,
while the session is unattended (`wm hook` in attended sessions too: it would let a session fake the user's first
prompt):

- every `tmux` command except reads (`list-*`, `display-message`, `show-*`, `has-session`, `capture-pane`, their
  aliases and short forms): typing into its own pane is a takeover, and a new window, popup or shell command would
  run outside the guard;
- `wm new`, `resume`, `open`, `unarchive`, `app-server`, `dashboard` and `next`, which start a session without holds
  or can type into one; `claude` by any path (a nested session); wm's own code run from Python (`python -m
  agentmgr`, or any Python command naming `agentmgr`);
- any command naming the workstream's `.claude/settings` files, or wm's home folder (`~/.agents-manager`,
  `$AGENTMGR_HOME` or its resolved path), whose database decides the holds; only the shared memory folder inside
  it stays open;
- `gh` or `git` run by a path rather than by name (the rules match the name), `gh` with flags before the command
  group (`gh -R o/r issue close 3`, which no rule matches), and `gh pr checkout`;
- any `git push` other than to the workstream's own branch on a configured remote. A push must name the remote by
  name, never a URL or path (`https://…`, `git@host:…`, `/…`, `./…`, `~/…`, `file:…`, or `--repo`), and must name
  the branch: the branch, `HEAD:<branch>` or `<branch>:<branch>`. Never a bare `git push`, `git push origin` or
  `git push origin HEAD`, which go wherever git config or a moved `HEAD` says; never `--tags`, `--delete`,
  `--all`, `--mirror` or a `:ref` deletion;
- what changes where a push goes or which branch `HEAD` is on: `git -c`, `git config` changes, `git remote` other
  than listing it (`-v`, `show`, `get-url`), `git symbolic-ref` moving `HEAD`, a `git checkout <branch> --` with no
  path after the `--` (refused in every session, as a branch switch), and setting `GIT_DIR`, `GIT_WORK_TREE`,
  `GIT_COMMON_DIR` or `GIT_CONFIG*`;
- a program named by an expansion.

The guard reads commands behind `{ }`, `if`, `while` and `!`, inside `$(...)` and backticks, `bash -c` (and the
other shells) and `eval`, and past wrappers that run another program (`env`, `sudo`, `command`, `builtin`, `exec`,
`time -p`, `nohup`, `coproc`, `nice`, `timeout`, `xargs`, `uv run` and the like), but it is no shell parser.

The guard and the held rules are best-effort, because both read command text. They stop mistakes, and
instructions injected through what the session reads, from reaching outside; they don't stop a determined evasion.
A script the session writes and then runs, and shell writes to git's own files, fall to the permission mode (in
auto mode, its own checks). `permission_mode = "bypassPermissions"` is refused for the inbox, because it
also skips Claude Code's own protection of `.claude/`. *(Added after the final review: a session could lift
its own holds through `wm hook` or `tmux send-keys`, or sidestep them with a nested session. A later review
added the `gh` flag order, `HEAD` moves, URL pushes, `git remote`, wm's home and the wrappers.)*

The built-in list lives in one place in wm's code, with tests that each rule matches the commands it is meant
to hold, and is documented in `docs/cli.md` so a user can see what is held. A user can add rules but not remove
built-in ones; one who wants the session to read a connector before they arrive takes it over first.

A missing table, or a table without `enabled = true`, means off. A malformed value is reported by `wm doctor`
and the check does nothing until it is fixed; it never falls back to a guess.

The Settings switch and label field write `enabled` and `label` only and leave the rest of the file as it is, comments included, like
`save_remote_control` does. `_save_keys` handles top-level keys today; the builder extends it to a key inside
a table, or gives this table its own saver, with the same "never write a file you can't read back" rule.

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
`wm new --name NAME --repo REPO --external-id github:<owner>/<repo>#<n> --task-file TASK.md --permission-mode MODE --ask-tool ... --asks-until-takeover --no-open`,
in-process rather than through a subprocess.

- **External id** `github:<owner>/<repo>#<n>`, lower-case, exactly the form intake already records. If any
  workstream holds it, active or archived, nothing is created (existing `AlreadyExists` path). That covers an
  issue someone already opened a workstream for by hand.
- **Name.** Names are at most 3 words. Take the first three words of the issue title that `normalize_name`
  keeps. The TASK.md tells the session to rename the workstream with `wm set` if that name reads badly.
- **TASK.md** is written from the issue in the existing format:
  - front matter with the key placeholder `wm new` fills, no ticket, the name;
  - **Goal**: the issue title;
  - **Context**: a link to the issue, then its body verbatim inside a quote block, and a line saying the issue
    body is the user's request and its comments are other people's;
  - **Done when**: a single unchecked item telling the session to replace it with real criteria before
    changing code;
  - empty **Out of scope**, **Open questions**, **Decisions & progress**.
- **First prompt**: `wm new`'s default for `--task-file` ("TASK.md is written. Start on it now.") for `auto`.
  For `plan`, the same, since Claude Code's plan mode itself stops for approval.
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
  field is prefilled with `ws-<gh login>` when empty (the login is looked up again after ten minutes, in case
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
- The exact spelling of the built-in rules, checked against Claude Code's rule syntax so each holds the
  commands named above and none holds a push of the workstream branch, `gh pr create`, or `wm comment`.
- How to extend `_save_keys` or add a table saver.
- RPC names, Settings captions and comment wording beyond the meaning given here.
- Tests: `wm comment` posting to the workstream's first `github:` id and failing without one; the guard refusing
  `wm comment` for another key; the author, assignee, labeller and editor checks each rejecting another user; an enabled config
  with no label doing nothing; the claim backing off on a 404
  and putting the label back after a failed `new`; repo matching over SSH and HTTPS remotes and a
  non-GitHub remote; an issue already held (active, archived, by hand); no second comment on the next pass; the lock refusing a second pass; the
  5-per-pass cap; feature off makes no `gh` call; doctor lines; the config saver keeping the rest of the file.
  `gh` is called through one function that tests replace.

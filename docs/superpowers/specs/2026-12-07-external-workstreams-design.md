# Workstreams created by other tools

## Why

`wm` workstreams are started by a person: they press `n`, describe the task, and Claude does intake. Some
work is found by software instead: a monitoring agent notices a failed job, an alert routes to an owner, a
bot files an issue. Today that software can only tell the person, and the person then opens a workstream
by hand, attaches the repo and re-explains what the software already knew.

This change lets another tool create a workstream that is ready when the person arrives: repos attached,
the task written down, and a Claude session that has already started on it. The person opens it and
takes over.

Two properties matter more than anything else:

1. **One piece of work, one workstream.** A tool that runs on a schedule will see the same problem many
   times, and the person may already have opened a workstream for it by hand. The tool must be able to
   ask "is anyone already on this?" and get a reliable answer.
2. **The session can run without anyone watching.** No one is there to answer a permission prompt or an
   intake question, and the session must not stall on either.

## Goals

- A workstream can carry an **external id**. Asking `wm new` for an id that already has a workstream
  returns that workstream instead of creating another.
- A tool can ask which workstream, if any, is working on a given repo and branch, so a workstream a
  person opened by hand still blocks a duplicate.
- A person's own workstreams claim GitHub issues and PRs with the same id format a tool would use.
- A caller can hand `wm` a finished `TASK.md`, so intake is already done and Claude starts on the work.
- A caller can say how the session runs unattended: Claude's permission mode, extra environment variables,
  and tools the session must never use.
- All of this is usable from scripts: machine-readable output and exit codes that say what happened.

## Non-goals

- `wm` does not poll anything or decide what deserves a workstream. The caller decides.
- No new UI. The app and dashboard show these workstreams like any other. Showing the external id in the
  app can come later.
- No change to how a person-created workstream behaves, beyond intake recording a GitHub id when the task
  names one.

## Anti-goals

- Two workstreams for the same external id, ever, including under a race between two callers.
- A tool creating a workstream for a branch someone is already working on.
- A caller-created workstream that silently differs from a normal one once the person takes it over
  (other than the unattended settings it was created with, which persist and are visible).

## Approaches considered

| Approach | Trade-off | Outcome |
|---|---|---|
| Caller keeps its own record of which work has a workstream, and calls plain `wm new` | No wm change, but every caller re-implements the duplicate check, the record drifts from wm's own state (archived, renamed, deleted workstreams), and it can't see workstreams people opened by hand | Rejected |
| **wm stores the external id, enforces uniqueness, and answers branch lookups** | Small schema change; one place to answer "is anyone already on this?", covering hand-made workstreams too | **Chosen** |
| wm watches a drop folder for requests | Needs a background process and adds delay; the duplicate check lives in wm either way | Rejected |

## Design

### The external id

- New nullable column `workstreams.external_id TEXT`, with a **unique index** over non-null values. The
  existing `ALTER TABLE ... ADD COLUMN` migration path in `db.py` adds it.
- Any non-empty string up to 200 characters, stored exactly as given. wm does not normalise it, because
  normalising would hide a caller's inconsistency instead of exposing it.
- **One shared convention, documented in `docs/cli.md`:** a GitHub issue or PR is
  `github:<owner>/<repo>#<number>`, all lower-case. A Linear ticket is `linear:<KEY-N>`, upper-case. Any
  other source uses its own prefix (`acme-monitor:alarm:...`). Sharing the GitHub and Linear forms is what
  lets a person's workstream and a tool's request collide on purpose.
- **Archived workstreams keep their id and still count as taken.** Archiving means the person finished
  with that work. A caller that keeps seeing the same problem must not bring it back. A genuinely new
  occurrence should arrive with a new id.
- `wm set KEY --external-id ID` sets or changes it on an existing workstream (fails if another workstream
  holds `ID`). `wm set KEY --external-id ""` clears it.
- `wm ls --json` includes `external_id`.

### Intake records GitHub and Linear ids

The intake section of the generated `CLAUDE.md` gains one step: if the task is about a specific GitHub
issue or PR, or a Linear ticket, run `wm set KEY --external-id <id>` in the shared format. When a task names
several, use the one the work is mainly about. This goes in the existing intake template text, and the
`wm set KEY --external-id *` command is added to the session's pre-approved tools alongside `wm set KEY *`
(which already covers it).

### Finding who is already on something

```
wm find --external-id ID           [--json]
wm find --repo NAME --branch BRANCH [--json]
```

- `--external-id` matches active and archived workstreams.
- `--repo/--branch` matches **active** workstreams whose attached repo is on that branch (the `repos`
  table's `branch`). Repo is matched the same way `add-repo` matches it. Archived workstreams have no
  worktree, so they are not "on" a branch.
- Prints the matching key (or JSON `{"key", "archived", "folder", "external_id"}`); exit 1 if none.

### `wm new` additions

```
wm new --name "queue stuck org" --repo api --repo worker@fix-retry \
       --external-id "acme-monitor:alarm:queue-depth@2026-12-07T14:31Z" \
       --task-file /path/to/TASK.md \
       --task "TASK.md is written. Start on it now." \
       --permission-mode auto \
       --env AWS_PROFILE=readonly-bot \
       --deny-tool "mcp__crm__update_record" --ask-tool "Bash(mail send *)" \
       --no-open --json
```

| Option | Behaviour |
|---|---|
| `--external-id ID` | If a workstream (active or archived) already holds `ID`, create nothing, print it, exit 0 with `created: false`. Otherwise create as usual and store `ID`. Checked before anything is made, and enforced again by the unique index, so a lost race rolls back like any other failed `new`. |
| `--repo NAME@BRANCH` | Attach `NAME` continuing existing branch `BRANCH`, as `wm add-repo --branch` does. If an active workstream is already on that repo and branch, create nothing and return it (`created: false`), exactly like an id match. Plain `--repo NAME` is unchanged. |
| `--task-file PATH` | Copy the file to the new workstream's `TASK.md` before `CLAUDE.md` is generated, so the generated file has no intake section. Requires `--name`. |
| `--permission-mode MODE` | Passed to `claude --permission-mode`. Stored on the workstream and used again by `resume`/`unarchive`, because a session that loses it after a reboot would stall. |
| `--env KEY=VALUE` (repeatable) | Added to the session's environment. Stored and re-applied on `resume`. Not for secrets: values are stored in wm's database in plain text, and the docs say so. |
| `--deny-tool RULE` (repeatable) | Added to the workstream's `.claude/settings.json` `permissions.deny`, next to wm's own deny rules. Deny rules hold in every permission mode, so this is how a caller makes "never do X" binding instead of advisory. Nobody can approve a denied call, including the user once they take the session over. |
| `--ask-tool RULE` (repeatable) | Added to `permissions.ask`. Claude Code asks before every matching call, in `auto` and `bypassPermissions` too (`dontAsk` refuses it instead), so the unattended session cannot run it but the user can approve it once they take over. An unattended session that tries one waits on the prompt, so the caller's task should tell it to leave those actions alone. This is the right choice for actions the user means to do themselves at the end, such as merging the PR or sending the email. |
| `--asks-until-takeover` | The `--ask-tool` rules last only until the user takes the session over, which is the first prompt typed into the session other than the one wm started it with (`--task`, or the `--task-file` prompt). Turns Claude Code injects itself (`<task-notification>` when a background task or subagent finishes) arrive while the session is still unattended, so they don't count: the same rule as `hooks.typed_text`. The `UserPromptSubmit` hook then drops them from the stored settings and rewrites `settings.json`, which a running Claude Code session reloads; the permission mode, env and deny rules stay. For a caller whose ask rules only keep the unattended session off actions, and whose user should not be asked for each one once they are working in it. Without it the ask rules stay for the workstream's life. Needs at least one `--ask-tool`. |
| `--json` | Print `{"key", "created", "archived", "folder"}` instead of prose. Requires `--no-open`, so a script can't hang on `open`. |

Exit codes: 0 for created or already-exists (the caller's request is satisfied either way); non-zero
only for a real failure, with the existing rollback.

The stored settings (`permission_mode`, `env`, `deny_tools`, `ask_tools`, `asks_until_takeover`, and the
`start_prompt` that the takeover check compares against) live in one new nullable JSON column,
`workstreams.launch`, so later options don't need a migration each. `regenerate()` reads `deny_tools` and
`ask_tools` when writing `settings.json`, so the rules survive template changes.

A workstream made with `--task-file` and no repos must not show as "intake": status logic that treats
"no repos" as intake also checks for `TASK.md`.

### Running from a script

- A caller under launchd has a minimal `PATH`. `wm new` already builds the session's `PATH`
  (`session_path()`); nothing else depends on the caller's `PATH` beyond finding `tmux` and `claude`,
  which the caller's `PATH` must reach. `wm doctor` already flags either missing.
- The first `wm` call may start wm's tmux server from a launchd context. The builder confirms that a
  server started this way serves the app and dashboard normally afterwards.

### Unarchive

`unarchive` restores `external_id` and `launch` as they were. No special handling: they are columns on the
row it already restores.

## Left to the builder

- Exact CLI help text.
- Tests: the duplicate paths (id active, id archived, branch active, race via two connections),
  `--task-file` skipping intake, `launch` settings surviving `resume`, `--deny-tool` appearing in
  `settings.json`, `wm set --external-id` conflicts and clearing, `find` by each key.
- `docs/cli.md` gets a short "Creating workstreams from other tools" section with the id convention.

## Changed after review

- **Several ids per workstream.** A workstream often gets a second id later, for example an alert that
  later gets a GitHub issue. Ids live in their own table, `external_ids(external_id PRIMARY KEY, ws_key)`,
  instead of one column, and the primary key still keeps an id to one workstream, races included.
  Launch settings stay in the side table `ws_extra`, which no longer has an id column.
- **`wm set --external-id` adds** an id (no change if the workstream holds it already, an error naming
  the holder if another does), and `--remove-external-id` removes one. The empty-string clear is gone.
  A `--repo NAME@BRANCH` match adds the caller's id to the workstream on the branch.
- **`find --json` and `ls --json` report `external_ids`** (a list, in the order added) instead of
  `external_id`, and **`launch`** (the stored permission mode, env and deny rules, or `null`).
  `wm set KEY --clear-launch` removes the stored launch settings.
- `--permission-mode` only accepts the modes `claude` accepts; anything else is a usage error and
  nothing is created.

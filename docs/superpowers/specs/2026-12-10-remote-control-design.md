# Start sessions with Remote Control

## Why

A workstream that needs you can only be answered at the Mac: wm sends a macOS notification, and the session
lives in wm's tmux server. Claude Code's Remote Control lets the Claude app on a phone or in a browser
reach a running session. With it on, a "needs you" can be answered from anywhere.

Some people won't want their sessions reachable from their Claude account, so it is a setting, off by
default.

## Goals

- One setting turns Remote Control on for every session wm starts: new, resumed, unarchived, the rebase
  conflict hand-back, and sessions created by other tools (`wm new --task-file`).
- The session shows in the Claude app under the workstream's label, for example
  `WS-102 software factory review`.
- The setting lives in `config.toml` and has a switch in the app's Settings.

## Non-goals

- Restarting running sessions when the setting changes. A restart would kill a turn in progress. The
  setting takes effect at each session's next start or resume; `/remote-control` in a running session turns
  it on there.
- A per-workstream override.
- Links to the Remote Control session in notifications or the app.

## Anti-goals

- The flag eating the initial prompt. `--remote-control [name]` takes an optional value, and wm puts the
  initial prompt (intake, rebase conflicts, tool-created sessions) last on the command line. A bare
  `--remote-control` would take the prompt as the session name.

## Approaches

| Approach | Trade-off | Outcome |
|---|---|---|
| **wm adds `--remote-control=<label>` to its claude command, behind a wm setting** | One place (`claude_command()`), covers every launch, named per workstream | **Chosen** |
| Turn Remote Control on in Claude Code's own config | Applies to every Claude session on the machine, not only wm's, and wm can't name them | Rejected |
| Type `/remote-control` into each session after it starts | Racy with startup and with the initial prompt; adds a message to every conversation | Rejected |

## Design

- `config.toml` gains a top-level boolean `remote_control` (default `false`). `Config` gets a
  `remote_control: bool` field read in `load_config()`.
- `claude_command()` appends `--remote-control=<ws.label>` when it is on, as one argument so the optional
  value can't swallow the next one. The initial prompt stays the last argument.
- Saving the setting writes only that key and leaves the rest of the file, comments included, as it is,
  like `save_paths()` does. A file wm can't read back is never written.
- The app server reports the setting in `setup()` and gains an RPC to change it. The app's Settings → wm
  tab gets a switch, "Start sessions with Remote Control", with a caption saying it applies from each
  session's next start or resume.
- Docs: the config snippet in `README.md` (`docs/cli.md` has no config section).

## Left to the builder

- Exact RPC name and caption text.
- Tests: the flag present when on and absent when off, the initial prompt still last, the save keeping the
  rest of `config.toml`, and the RPC round trip.

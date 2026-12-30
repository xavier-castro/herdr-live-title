# Herdr Live Title

Names Herdr tabs and panes after the task each agent is working on. It reads the
last few user messages from the agent's own session, asks a small model for a
short task title, and renames the pane and its tab. Titles refresh when you give
the agent a new task.

## Install

```sh
herdr plugin link ~/Projects/herdr-live-title
herdr plugin action invoke herdr.live-title.restart
```

The manifest starts a daemon automatically on every Herdr server start, so
future Herdr sessions get the plugin without another step. Each Herdr session,
including a named session, gets one daemon of its own and its own state. To
update after editing the code, restart the daemon in the current session:

```sh
herdr plugin action invoke herdr.live-title.restart
```

Check what it wrote:

```sh
herdr plugin log list --plugin herdr.live-title
python3 ~/Projects/herdr-live-title/herdr-live-title.py status
tail ~/.local/state/herdr/plugins/herdr.live-title/live-title.log
```

Remove it:

```sh
herdr plugin unlink herdr.live-title
```

Stop a running daemon by passing the printed pid from `status` to `kill`.

## Behavior

- A pane with a recognised agent gets its task title as its pane label.
- Its tab gets the label of the focused agent pane, or a working agent pane when
  focus is elsewhere. Each pane keeps its own title in a split tab.
- Non-agent panes and non-agent tabs are left alone.
- A tab or pane you rename by hand is left alone until you clear that name.
- On the first start, existing labels on agent panes and tabs are replaced once.
  After that, any label that differs from the one Live Title wrote is treated as
  yours.
- When an agent exits, a label Live Title wrote is cleared.

## What drives a title

On each new user message (a session's first title appears a few seconds after
its handler is ready), Live Title sends the last three user messages plus the
current label to `pi -p` with the no-tools, no-session flags. The prompt asks for
one 2 to 5 word title of at most 32 characters, and for the current label back
when it still fits. A skill invocation is reduced to the skill name before it is
sent. No assistant output, tool results, or file contents are sent.

The default model is `deepseek/deepseek-flash:low`. Set another model with
`HERDR_LIVE_TITLE_MODEL` in the daemon's environment, then restart it.

The model sees only the recent user messages and current label. Settings live in
the environment, not in a config file, because Herdr starts plugin commands with
the server's environment.

## Agent coverage

Built-in session readers:

| Agent | How it is read |
| --- | --- |
| Pi, OMP | session JSONL path reported by Herdr |
| Claude Code | session id located under `~/.claude/projects/*/` |
| Codex | session id located under `~/.codex/sessions/` (plain or `.zst` JSONL) |
| OpenCode | `session_message` rows in `~/.local/share/opencode/opencode.db` |
| Hermes | user `messages` rows in `~/.hermes/state.db` |
| Antigravity CLI | brain `transcript.jsonl` |
| Grok | `chat_history.jsonl` under `~/.grok/sessions/` |
| Cursor | best-effort transcript lookup under `~/.cursor` |

For any other agent with a transcript path, a generic JSONL user-message
reader is used. If no user messages can be read, Herdr's own title for the
agent is used as a static fallback.

## Files

- `herdr-live-title.py`: daemon, Herdr socket client, label state, summarizer
- `readers.py`: per-agent recent-user-message readers
- `tests/`: unit tests

Run the tests with:

```sh
python3 -m unittest discover -s tests
```

The default Herdr session keeps its state and log under
`$HERDR_PLUGIN_STATE_DIR` (set by Herdr to
`~/.local/state/herdr/plugins/herdr.live-title`). Named sessions keep theirs
under `sessions/<name>-<hash>/` beside that directory.

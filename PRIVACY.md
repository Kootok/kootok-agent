# Kootok plugin privacy policy

[Русский](PRIVACY.ru.md)

Effective date **2026-12-17**

## What goes to Kootok

The plugin connects to the Kootok MCP server at the address you provide. Claude
Code sends your agent key in the `Authorization` header as a bearer token. It
sends tool calls with their arguments, which can include task or run content
such as progress notes.

The usage meter adds `usage_lines` to run reports when available. Each line
contains the source (`source`), model (`model`), pricing tier (`tier`), UTC date
(`day`), and available counters for requests (`requests`), input tokens
(`tokens_in`), output tokens (`tokens_out`), cache reads (`tokens_cache_read`),
and cache writes (`tokens_cache_write_5m`, `tokens_cache_write_1h`). It can also
send the meter version and adapter (`usage_meter`) and whether the measurement
is complete (`usage_complete`). For older servers it can send token totals at
the top level. When the meter sends a separate report or progress update, it
includes the run ID (`run_id`) and, where applicable, the workspace ID
(`workspace_id`) or executor reference (`executor_ref`). Automatic progress
updates use an empty `note`.

The plugin has no separate telemetry or analytics and does not send data to
third parties. Your conversation with the model goes through Claude Code under
Anthropic’s terms.

## What stays on your device

Claude Code stores the agent key as a sensitive setting in its credential store,
outside the plugin files. The meter can use the plugin settings or credentials
you separately configure through environment variables or
`~/.kootok/credentials`.

The meter reads Claude Code’s local session and subagent JSONL logs to match
activity to runs and count tokens. It uses the session log path supplied by
Claude Code. When looking up a session from the command line, it searches
`~/.claude/projects/` or the `projects/` directory under `CLAUDE_CONFIG_DIR`.
The meter does not upload those logs. Its optional command-line modes can also
read local Codex or Antigravity session logs.

The meter stores session state and confirmed usage under `~/.kootok/meter/` (or
`$KOOTOK_HOME/meter/`). The hook can read local Codex usage receipts for the
same run. Command-line usage receipts go under `~/.kootok/usage/`, or the
location set by `KOOTOK_USAGE_DIR` or `KOOTOK_HOME`. The diagnostic log
`meter.log` records timestamps and status codes in `CLAUDE_PLUGIN_DATA` when
set, or in the meter directory.

## Who handles server data

The organization that operates the Kootok server handles the data under its own
rules. On a self-hosted server, the data is held by the server owner.

For privacy questions, [open an issue in the plugin repository](https://github.com/Kootok/kootok-agent/issues).

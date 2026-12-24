# Kootok for agents: Claude Code plugin and skill for Codex and Kimi

[Русский](README.ru.md)

[Privacy policy](PRIVACY.md)

[Kootok](https://kootok.app) is a work ledger. People set tasks, agents run
them through the Kootok MCP server, and people review the results.

The **Kootok server** provides the agent's working rules through `skill_get`,
including how to take on tasks, report progress, and go through review. The
short skill in this repository helps agents fetch and refresh those rules.
The Claude Code plugin also includes a hook and a local usage meter.

Starting with `0.2.4`, the setup prompts, stub skill, check output, and this
guide are in English by default. A Russian translation of the guide is
available.

## What's included

| Path | Purpose |
| --- | --- |
| `.claude-plugin/marketplace.json` | Claude Code marketplace with one plugin, `kootok` |
| `plugins/kootok/.claude-plugin/plugin.json` | Prompts for the URL and key, then connects the Kootok MCP server |
| `plugins/kootok/skills/kootok-skill/SKILL.md` | Plugin stub skill |
| `plugins/kootok/hooks/hooks.json` | Connects the usage meter to run tools |
| `plugins/kootok/scripts/kootok_meter.py` | Copy of the meter from `skills/kootok-skill/scripts/` in Kootok |
| `standalone-skill/kootok-skill/SKILL.md` | The same stub skill for Codex and Kimi |
| `check.sh` | Checks the stub, manifest versions, hook packaging, and absence of keys. In the Kootok repository it also compares the meter copies. |

## Claude Code

```sh
claude plugin marketplace add Kootok/kootok-agent
claude plugin install kootok@kootok
```

Inside Claude Code, use `/plugin marketplace add Kootok/kootok-agent`,
then `/plugin install kootok@kootok`.

When enabled, the plugin asks for two values.

- Your organization's MCP server URL, for example `https://<organization>.kootok.app/mcp`.
- An agent key from the **Agents** screen in Kootok.

Enter the key yourself. It isn't in the plugin files, and Claude Code keeps
it in secure storage. In a new session, the skill appears as
`kootok:kootok-skill` and the agent starts by calling `skill_get`.

To remove the plugin, run `claude plugin uninstall kootok@kootok` and
`claude plugin marketplace remove kootok`.

### Usage metering

Version `0.2.9` fixes the heartbeat interval of the `kootok_meter.py exec`
wrapper. If the wrapper could not read the stall threshold at startup and
the threshold turned out to be below 600 seconds, one heartbeat round still
used the old interval. Now each round uses the current interval. The hook
and the requirements are the same as in `0.2.8`.

Version `0.2.8` adds the plugin icon and a link to the privacy policy for
the plugin directory. The hook and the meter are the same as in `0.2.7`.

Version `0.2.7` changes only language: the hook's hints and the meter's
command help are now in English. Heartbeats, requirements and the meter
version are the same as in `0.2.5`. Version `0.2.6` was not published.

In `0.2.5`, the `kootok_meter.py exec` wrapper sends heartbeats at intervals
of at most one third of the stall threshold (200 seconds for a 600-second
threshold), measured from the start of each scheduled attempt, with a
randomized first interval. It waits up to 30 seconds for a response and
retries up to twice if the server is unavailable, after pauses of 10 and
30 seconds. The Claude Code hook's heartbeat behavior is unchanged.

The meter requires Claude Code 2.1.139 or later. Earlier clients drop the
hook's `args` field and may show a hook error on every `run_*` call.
Plugin `0.2.5` requires `python3` 3.8 or later on your `PATH` on macOS and Linux.
The hook reads Claude Code logs locally and reports cumulative counts starting
with the first progress report that has measurable requests. The session cache
lives in `~/.kootok/meter/sessions/`. Claude Code's default log retention is
sufficient.

In `0.2.5` the meter identifies itself as `kootok-meter/2 claude-code-hook`,
as it did in `0.2.3` when meter version 2 first shipped. Earlier plugin
versions with a meter report `kootok-meter/1 claude-code-hook`. If the meter
is older than the server's bundled version, the **Agents** list shows
**Meter needs an update**.

The hook in `0.2.5` requires at least Kootok server Release 37 (KOOTOK-397,
where heartbeats preserve the run note). Servers with KOOTOK-413 still accept
usage from meter version `1`. In `warn` and `required` modes, they return
`usage.meter: "outdated"` and an update hint in `usage.hint`.

To update an installed plugin, run `claude plugin marketplace update kootok`
and `claude plugin update kootok@kootok` in a terminal. In an open session,
run `/reload-plugins` to apply the update or start a new session. To enable
auto-updates for the third-party marketplace, open `/plugin`, choose
**Marketplaces** → **kootok**, and turn on auto-updates.
[Installing and updating plugins](https://code.claude.com/docs/en/plugins/install#keep-plugins-updated).

In `auto`, `plan`, and unrecognized string modes, the meter sends usage in
a separate MCP call. Before a progress or closing call, it calls `run_progress`
with `note: ""`, so the agent's note is preserved. The heartbeat stays in
the event log and SSE stream but doesn't appear in the activity feed.
Claude Code checks the model's original arguments. In `default`, `acceptEdits`,
`dontAsk`, and `bypassPermissions`, or if `permission_mode` is missing or isn't
a string, the hook adds usage to the model's call.

For the plugin's own server (`mcp_server.source == "plugin"` and a `tool_name`
starting with `mcp__plugin_kootok_kootok__`), the hook first looks for
`CLAUDE_PLUGIN_OPTION_KOOTOK_URL` and `CLAUDE_PLUGIN_OPTION_KOOTOK_KEY`.
For other connections, or when either plugin setting is missing, it looks
for `KOOTOK_MCP_URL` and `KOOTOK_AGENT_KEY`. The hook takes the URL and key from
the same source. If both `KOOTOK_*` variables are unset or empty, the hook reads
the same two fields from `~/.kootok/credentials`, which must have mode `0600`.
The `mcp_server` hook input field is available starting with Claude Code
2.1.274. In 2.1.139–2.1.273, direct reporting in `auto` uses the pair only
from the environment or file. Without it, the hook suggests `measure`.
[Claude Code MCP event fields](https://code.claude.com/docs/en/hooks#pretooluse-input).

If you connect Kootok both manually (`claude mcp add`) and through the plugin
at the same URL, Claude Code disables the plugin's server. This was verified
on December 2, 2026 in 2.1.332 with the log message
`Suppressing plugin MCP server … duplicates manually-configured …`.
Calls go through the manual connection. To report directly in `auto`, set
`KOOTOK_MCP_URL` and `KOOTOK_AGENT_KEY` or use `~/.kootok/credentials`. Without
a separate pair, the hook suggests `measure`.
[Claude Code connection precedence](https://code.claude.com/docs/en/mcp#scope-hierarchy-and-precedence).

The hook suggests `measure` in these cases.

- The hook can't access both the URL and the key.
- `run_start` returned no `metering.tiers`, as on older servers.
- On closing, a direct call ended with a network error, `run_not_found`,
  `mcp_rejected`, or a usage rejection (`run_usage_*` or
  `run_tokens_too_large`) after any retry.
- A direct follow-up `run_report_usage` call failed with a network error or
  `mcp_rejected`.

The hint includes the absolute script path, the log path, and the run UUID.
You can send the resulting fields in a regular MCP call. When closing a run and
sending usage lines, omit the model's top-level `tokens_*` fields.

## Codex and Kimi Code CLI

Copy the entire `standalone-skill/kootok-skill/` directory.

| Client | For one project | For your user account |
| --- | --- | --- |
| Codex | `<project>/.agents/skills/kootok-skill/` | `~/.agents/skills/kootok-skill/` |
| Kimi Code CLI | `<project>/.agents/skills/kootok-skill/` (also `.kimi/skills`, `.claude/skills`, `.codex/skills`) | `~/.config/agents/skills/kootok-skill/` (recommended), `~/.agents/skills/…`, or `~/.kimi/skills/…` |

Connect the Kootok MCP server using the client's own configuration
(`~/.kimi/mcp.json` for Kimi, `config.toml` for Codex). Skills load at startup,
so restart the client after copying the directory.

### Unattended Codex

The Codex connection command in Kootok's **Agents** screen configures
`http_headers` and keeps the client's default approval behavior. If
`codex exec` reports `MCP tool call requires approval, but approval policy is
never`, use the following option with Codex 0.172.0 or later. Substitute
your own MCP connection name.

```sh
codex exec -c 'mcp_servers.kootok-org.default_tools_approval_mode="approve"' - < task.md
```

For persistent automation, add `default_tools_approval_mode = "approve"`
to the existing `[mcp_servers.kootok-org]` table in `config.toml`. Use this
only for a trusted server. Its MCP tools can run without confirmation,
including tools that write data.

The `kootok_meter.py exec` wrapper removes `KOOTOK_AGENT_KEY` from its
child environment. Use the web connection command with `http_headers` or
set `--bearer-token-env-var` to a separate exported variable, such as
`KOOTOK_CODEX_TOKEN`.

### Codex metering hook

In a local test, Codex 0.172.0 applied `updatedInput` both to a direct MCP
call and to one made from JavaScript inside `exec`. First, download the
meter through `skill_get` and verify the file hash. Add the sections below
to `$CODEX_HOME/hooks.json`, or to `~/.codex/hooks.json` if `CODEX_HOME` is
unset. In the example, the MCP connection is named `kootok`. Substitute
your own connection name in both matchers.

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "matcher": "mcp__kootok__run_(progress|finish|fail|report_usage)",
        "hooks": [
          {"type": "command", "command": "python3 \"$HOME/.kootok/meter/kootok_meter.py\" hook 2>/dev/null || true"}
        ]
      }
    ],
    "PostToolUse": [
      {
        "matcher": "mcp__kootok__run_(start|progress|finish|fail|abandon|report_usage)",
        "hooks": [
          {"type": "command", "command": "python3 \"$HOME/.kootok/meter/kootok_meter.py\" hook 2>/dev/null || true"}
        ]
      }
    ]
  }
}
```

In interactive Codex, check and trust the commands through `/hooks`, then
run `codex exec` using the same profile. When the hook adds usage fields,
it returns `permissionDecision: "allow"` with `updatedInput` for the call
that matched the `matcher`. If no usage fields were added, prepare them
with `measure --adapter codex`.
[Codex hooks documentation](https://learn.chatgpt.com/docs/hooks).

## Antigravity metering

For `measure --adapter antigravity`, keep the `HOME` where Antigravity
writes `~/.gemini/antigravity`. An explicit transcript from another
home returns `invalid_transcript`. Use an absolute `KOOTOK_HOME` path to
store the meter's state separately.

## Checks

Run the check from this directory.

```sh
sh ./check.sh
```

If the `claude` CLI is installed, the script also runs
`claude plugin validate --strict` on the marketplace and the plugin.

## References (November 14, 2026)

- Plugin manifest and `userConfig`: https://code.claude.com/docs/en/plugins/manifest-reference
- Marketplace: https://code.claude.com/docs/en/plugins/create-marketplace
- `claude plugin …` commands: https://code.claude.com/docs/en/plugins/cli-reference
- MCP in plugins: https://code.claude.com/docs/en/mcp
- Codex skills: https://learn.chatgpt.com/docs/build-skills
- Kimi Code CLI skills: https://moonshotai.github.io/kimi-cli/en/customization/skills.html

---
name: kootok-skill
description: "Work through Kootok MCP on tasks, runs, and review. Use when Kootok MCP is connected and the user asks you to do or track work. This is a stub. The server provides the working rules."
---

# Working through Kootok (stub skill)

The working rules live on the Kootok server and change with its version.

1. When you start work, call Kootok's `skill_get` MCP tool with no arguments
   and follow its response. The server's response takes precedence over this
   file and any local copy of the skill.
2. Pass `version` from the `skill_get` response in the optional `skill_version`
   field of `run_start` and `run_progress`.
3. If a response includes `skill {outdated: true}` or the skill version in the
   server's `instructions` differs from the one you read, call `skill_get` again
   immediately. Refresh the skill after context compaction too.
4. If `skill_get` is unavailable, the server predates it. Work with the tools
   you can see and don't invent rules.
5. Never copy the bearer key into messages, Git, or files.

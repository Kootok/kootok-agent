#!/bin/sh
# Check both stub copies without installing the plugin or using the network.
# The stub points to skill_get and skill_version without copying the server
# rules. Check hook packaging and behavior with and without args.
# If the claude CLI is available, also validate the marketplace and plugin.
set -eu
cd "$(dirname "$0")"
A=plugins/kootok/skills/kootok-skill/SKILL.md
B=standalone-skill/kootok-skill/SKILL.md
fail() { echo "FAIL: $*" >&2; exit 1; }
cmp -s "$A" "$B" || fail "Stub copies differ: $A and $B"
# The public repository only contains the plugin's copy of the meter.
if [ -f ../../server/cmd/skillsync/main.go ]; then
  cmp -s plugins/kootok/scripts/kootok_meter.py ../../skills/kootok-skill/scripts/kootok_meter.py \
    || fail "The plugin and skill meter copies differ"
fi
grep -q 'skill_get' "$A" || fail "The stub doesn't mention skill_get"
grep -q 'skill_version' "$A" || fail "The stub doesn't mention skill_version"
grep -q 'outdated' "$A" || fail "The stub doesn't mention outdated"
grep -q 'references/' "$A" && fail "The stub links to references/ and may contain copied rules"
[ "$(wc -l < "$A")" -le 30 ] || fail "The stub is longer than 30 lines and may contain copied rules"
if grep -rIE 'Bearer [A-Za-z0-9_-]{16,}|kootok_[a-z]+_[A-Za-z0-9]{16,}' . >/dev/null; then fail "Found what looks like a key in the package"; fi
command -v python3 >/dev/null 2>&1 || fail "Python 3 is required to check hooks.json"
python3 - <<'PY'
import json
from pathlib import Path
import subprocess
import tempfile

plugin = Path("plugins/kootok")
script = "scripts/kootok_meter.py"
script_arg = "${CLAUDE_PLUGIN_ROOT}/" + script
expected = {
    "PreToolUse": {"mcp__.*__run_(progress|finish|fail|report_usage)$"},
    "PostToolUse": {"mcp__.*__run_[a-z][a-z0-9_]*$"},
    "PostToolUseFailure": {"mcp__.*__run_[a-z][a-z0-9_]*$"},
}
try:
    manifest = json.loads((plugin / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
    marketplace = json.loads(Path(".claude-plugin/marketplace.json").read_text(encoding="utf-8"))
    if not manifest["version"] or marketplace["plugins"][0]["version"] != manifest["version"]:
        raise ValueError("The plugin and marketplace versions differ")
    hooks = json.loads((plugin / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]
    if set(hooks) != set(expected) or not (plugin / script).is_file():
        raise ValueError("Missing hooks or meter script")
    args = hooks["PreToolUse"][0]["hooks"][0]["args"]
    if (not isinstance(args, list) or len(args) != 3 or args[0] != "-c"
            or not isinstance(args[1], str) or not args[1].strip() or args[2] != script_arg):
        raise ValueError("Expected args with -c, the wrapper, and the script path")
    command = {"type": "command", "command": "python3", "args": args,
               "onFailure": "continue", "timeout": 20}
    for event, matchers in expected.items():
        entries = hooks[event]
        if len(entries) != len(matchers) or {entry["matcher"] for entry in entries} != matchers:
            raise ValueError(f"Unexpected matcher for {event}")
        if any(entry["hooks"] != [command] for entry in entries):
            raise ValueError(f"Unexpected command configuration for {event}")
    with tempfile.TemporaryDirectory() as directory:
        executable = command["command"]
        event = b'{"tool_input":{"note":"literal `touch hook-backticks` and $(touch hook-substitution)"}}'
        result = subprocess.run([executable], input=event, cwd=directory,
                                capture_output=True, check=False, timeout=10)
        if any(Path(directory).iterdir()):
            raise ValueError("The command without args executed text from JSON")
        if result.returncode or result.stdout or result.stderr:
            raise ValueError("Unexpected output or exit status from the command without args")
        args = [arg.replace("${CLAUDE_PLUGIN_ROOT}", directory) for arg in args]
        result = subprocess.run([executable, *args], input=b"{}", capture_output=True,
                                check=False, timeout=10)
        if result.returncode or result.stdout or result.stderr:
            raise ValueError("The wrapper failed when the script was absent")
except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.TimeoutExpired) as error:
    raise SystemExit("FAIL: Invalid plugin manifests, hooks/hooks.json, or meter packaging") from error
PY
if command -v claude >/dev/null 2>&1; then
  claude plugin validate . --strict
  claude plugin validate plugins/kootok --strict
else
  echo "claude not found: skipping claude plugin validate"
fi
echo "OK"

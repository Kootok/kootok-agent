#!/usr/bin/env bash
# Проверка заглушки без сети и без установки: заглушка ссылается на skill_get и
# skill_version, не копирует правила (короткая, без ссылок на references/),
# обе копии одинаковы, хук упакован и работает с args и без них.
# Если есть CLI claude, запускаем ещё и claude plugin validate.
set -euo pipefail
cd "$(dirname "$0")"
A=plugins/kootok/skills/kootok-skill/SKILL.md
B=standalone-skill/kootok-skill/SKILL.md
fail() { echo "FAIL: $*" >&2; exit 1; }
cmp -s "$A" "$B" || fail "копии заглушки разошлись: $A и $B"
# В публичной копии есть только измеритель плагина.
if [ -f ../../server/cmd/skillsync/main.go ]; then
  cmp -s plugins/kootok/scripts/kootok_meter.py ../../skills/kootok-skill/scripts/kootok_meter.py \
    || fail "копии измерителя плагина и скилла разошлись"
fi
grep -q 'skill_get' "$A" || fail "заглушка не называет skill_get"
grep -q 'skill_version' "$A" || fail "заглушка не называет skill_version"
grep -q 'outdated' "$A" || fail "заглушка не говорит про outdated"
grep -q 'references/' "$A" && fail "заглушка ссылается на references/ — это копия правил"
[ "$(wc -l < "$A")" -le 30 ] || fail "заглушка длиннее 30 строк — похоже на копию правил"
if grep -rIE 'Bearer [A-Za-z0-9_-]{16,}|kootok_[a-z]+_[A-Za-z0-9]{16,}' . >/dev/null; then fail "в папке похоже на ключ"; fi
command -v python3 >/dev/null 2>&1 || fail "для проверки hooks.json нужен Python 3"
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
        raise ValueError("версия плагина расходится с маркетплейсом")
    hooks = json.loads((plugin / "hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]
    if set(hooks) != set(expected) or not (plugin / script).is_file():
        raise ValueError("не найдены хуки или скрипт измерителя")
    args = hooks["PreToolUse"][0]["hooks"][0]["args"]
    if (not isinstance(args, list) or len(args) != 3 or args[0] != "-c"
            or not isinstance(args[1], str) or not args[1].strip() or args[2] != script_arg):
        raise ValueError("ожидались args из -c, обёртки и пути к скрипту")
    command = {"type": "command", "command": "python3", "args": args,
               "onFailure": "continue", "timeout": 20}
    for event, matchers in expected.items():
        entries = hooks[event]
        if len(entries) != len(matchers) or {entry["matcher"] for entry in entries} != matchers:
            raise ValueError(f"неверный matcher у {event}")
        if any(entry["hooks"] != [command] for entry in entries):
            raise ValueError(f"неверная конфигурация команды у {event}")
    with tempfile.TemporaryDirectory() as directory:
        executable = command["command"]
        event = b'{"tool_input":{"note":"literal `touch hook-backticks` and $(touch hook-substitution)"}}'
        result = subprocess.run([executable], input=event, cwd=directory,
                                capture_output=True, check=False, timeout=10)
        if any(Path(directory).iterdir()):
            raise ValueError("команда без args выполнила текст из JSON")
        if result.returncode or result.stdout or result.stderr:
            raise ValueError("неожиданный результат запуска команды без args")
        args = [arg.replace("${CLAUDE_PLUGIN_ROOT}", directory) for arg in args]
        result = subprocess.run([executable, *args], input=b"{}", capture_output=True,
                                check=False, timeout=10)
        if result.returncode or result.stdout or result.stderr:
            raise ValueError("сбой обёртки при отсутствии скрипта")
except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.TimeoutExpired) as error:
    raise SystemExit("FAIL: манифесты плагина, hooks/hooks.json или упаковка измерителя") from error
PY
if command -v claude >/dev/null 2>&1; then
  claude plugin validate . --strict
  claude plugin validate plugins/kootok --strict
else
  echo "claude не найден: claude plugin validate пропущен"
fi
echo "OK"

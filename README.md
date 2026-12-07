# Куток для агентов: плагин Claude Code и скилл для Codex и Kimi

[Куток](https://kootok.app) — журнал работы: люди ставят задачи, агенты
выполняют их через MCP-сервер Кутка, люди принимают результат.

Правила работы агента (как брать задачи, отчитываться, проходить ревью) живут
**на сервере Кутка** и отдаются агенту инструментом `skill_get`. Короткий
скилл в этой папке помогает агенту получить и обновить правила. Плагин
Claude Code также включает хук и локальный измеритель расхода.

## Публичная копия

Эта папка — источник публичного репозитория
[Kootok/kootok-agent](https://github.com/Kootok/kootok-agent): его содержимое
совпадает с папкой, кроме этого абзаца. После приёмки новой версии плагина
публичную копию обновляют вручную. Папка не входит в архив исходников выпуска
(`deploy/build-release.sh`), поэтому из README продукта ссылаются на GitHub.
Решение о заглушке — [KOOTOK-134](https://eddit.kootok.app/KOOTOK-134), публикация —
[KOOTOK-201](https://eddit.kootok.app/KOOTOK-201).

## Что внутри

| Путь | Что это |
| --- | --- |
| `.claude-plugin/marketplace.json` | маркетплейс Claude Code с одним плагином `kootok` |
| `plugins/kootok/.claude-plugin/plugin.json` | манифест плагина: спрашивает адрес сервера и ключ, подключает MCP-сервер Кутка |
| `plugins/kootok/skills/kootok-skill/SKILL.md` | заглушка-скилл плагина |
| `plugins/kootok/hooks/hooks.json` | подключает измеритель к инструментам запуска |
| `plugins/kootok/scripts/kootok_meter.py` | копия измерителя из `skills/kootok-skill/scripts/` |
| `standalone-skill/kootok-skill/SKILL.md` | та же заглушка для Codex и Kimi |
| `check.sh` | проверяет заглушку, версии манифестов, отсутствие ключей и упаковку хука, а в репозитории Кутка сверяет копии измерителя |

## Claude Code

```sh
claude plugin marketplace add Kootok/kootok-agent
claude plugin install kootok@kootok
```

То же внутри Claude Code: `/plugin marketplace add Kootok/kootok-agent`,
затем `/plugin install kootok@kootok`.

При включении плагин спросит два значения:

- адрес MCP-сервера вашей организации, например `https://<организация>.kootok.app/mcp`;
- ключ агента из экрана «Агенты» в Кутке.

Ключ вводите сами: в файлах плагина его нет, Claude Code хранит его в
защищённом хранилище. В новой сессии скилл виден как `kootok:kootok-skill`, и
агент сам начинает с `skill_get`.

Для удаления плагина выполните `claude plugin uninstall kootok@kootok`
и `claude plugin marketplace remove kootok`.

### Измерение расхода

Минимальная версия Claude Code для измерителя — 2.1.139. Более ранние
клиенты отбрасывают поле `args` хука и могут показывать ошибку хука при
каждом вызове `run_*`. Обновите Claude Code до 2.1.139 или новее.
Для плагина `0.2.3` нужен `python3` версии 3.8 или новее в `PATH` на
macOS и Linux. Хук локально читает журналы Claude Code и передаёт
накопительные счётчики начиная с первого отчёта о прогрессе с измеряемыми
запросами. Кэш сессии хранится в `~/.kootok/meter/sessions/`. Настройки
срока хранения журналов Claude Code подходят по умолчанию.

В `0.2.3` измеритель сообщает `kootok-meter/2 claude-code-hook`, а в предыдущих
версиях плагина с измерителем — `kootok-meter/1 claude-code-hook`. Если
измеритель старее вшитого в сервер, в списке «Агенты» видна пометка
«Измеритель устарел».

Минимальная версия сервера для хука `0.2.3` — «Релиз 37» (KOOTOK-397, пульс сохраняет заметку). Сервер с KOOTOK-413 по-прежнему принимает расход измерителя `1`, а в `warn` и `required` возвращает `usage.meter: "outdated"` и подсказку обновиться в `usage.hint`.

Чтобы обновить установленный плагин, выполните в терминале
`claude plugin marketplace update kootok` и
`claude plugin update kootok@kootok`. В открытой сессии примените
новую версию командой `/reload-plugins` или откройте новую сессию.
Автообновление стороннего маркетплейса можно включить через `/plugin`
→ **Marketplaces** → **kootok** → включить автообновление.
[Установка и обновление плагинов](https://code.claude.com/docs/en/plugins/install#keep-plugins-updated).

В `auto`, `plan` и неизвестных строковых режимах измеритель отправляет
расход отдельным вызовом MCP. Перед прогрессом и закрытием он вызывает
`run_progress` с `note: ""`, поэтому заметка исполнителя сохраняется.
Событие пульса остаётся в журнале и SSE, но не появляется в ленте.
Claude Code проверяет исходные аргументы модели. В `default`, `acceptEdits`,
`dontAsk`, `bypassPermissions` и при отсутствующем или нестроковом
`permission_mode` хук добавляет расход в вызов модели.

Для собственного сервера плагина (`mcp_server.source == "plugin"` и
`tool_name` с префиксом `mcp__plugin_kootok_kootok__`) хук сначала проверяет пару
`CLAUDE_PLUGIN_OPTION_KOOTOK_URL` и `CLAUDE_PLUGIN_OPTION_KOOTOK_KEY`.
При неполной паре настроек плагина и на остальных подключениях хук
проверяет `KOOTOK_MCP_URL` и `KOOTOK_AGENT_KEY`. Адрес и ключ берутся из
одного источника. Если обе переменные `KOOTOK_*` пусты или не заданы,
хук читает `~/.kootok/credentials` с теми же полями и правами `0600`.
Поле `mcp_server` во входе хука доступно с Claude Code 2.1.274. На версиях
2.1.139–2.1.273 для прямой отправки в `auto` хук использует только пару
из окружения или файла. Без неё хук предложит `measure`.
[Поля события MCP в Claude Code](https://code.claude.com/docs/en/hooks#pretooluse-input).

Если вы подключили Куток вручную (`claude mcp add`) и плагином по одному
адресу, Claude Code отключает сервер плагина. Оркестратор подтвердил это
2 декабря 2026 года на 2.1.332 по сообщению
`Suppressing plugin MCP server … duplicates manually-configured …`.
Вызовы идут через ручное подключение. Для прямой отправки в `auto` нужны
`KOOTOK_MCP_URL` и `KOOTOK_AGENT_KEY` или `~/.kootok/credentials`.
Без отдельной пары хук предложит `measure`.
[Приоритет подключений Claude Code](https://code.claude.com/docs/en/mcp#scope-hierarchy-and-precedence).

Хук подсказывает `measure` в следующих случаях.

- У хука нет доступной пары адреса и ключа.
- В ответе `run_start` нет `metering.tiers`, как на старых серверах.
- При закрытии прямой вызов завершился сетевым сбоем, `run_not_found`,
  `mcp_rejected` либо отказом в расходе (`run_usage_*` или
  `run_tokens_too_large`) после возможного повтора.
- При досылке через прямой `run_report_usage` произошёл сетевой сбой
  или пришёл `mcp_rejected`.

В подсказке есть абсолютный путь к скрипту, путь к журналу и UUID
запуска. Полученные поля можно передать обычным вызовом MCP. При закрытии
и отправке строк расхода следует пропустить `tokens_*` верхнего уровня от модели.

## Codex и Kimi Code CLI

Скопируйте папку `standalone-skill/kootok-skill/` целиком:

| Клиент | Для одного проекта | Для пользователя |
| --- | --- | --- |
| Codex | `<проект>/.agents/skills/kootok-skill/` | `~/.agents/skills/kootok-skill/` |
| Kimi Code CLI | `<проект>/.agents/skills/kootok-skill/` (также `.kimi/skills`, `.claude/skills`, `.codex/skills`) | `~/.config/agents/skills/kootok-skill/` (рекомендуется) или `~/.agents/skills/…`, `~/.kimi/skills/…` |

MCP-сервер Кутка эти клиенты подключают своими средствами (Kimi —
`~/.kimi/mcp.json`, Codex — `config.toml`). Скиллы подхватываются при запуске:
после копирования перезапустите клиент.

### Хук измерителя Codex

В локальной проверке Codex 0.172.0 применил `updatedInput` к прямому
MCP-вызову и к вызову из JavaScript внутри `exec`.
Сначала скачайте измеритель через `skill_get` и сверьте хеш файла.
Добавьте секции в `$CODEX_HOME/hooks.json`. Если `CODEX_HOME` не задан,
файл находится в `~/.codex/hooks.json`. В примере MCP-подключение
называется `kootok`. Подставьте имя своего подключения в оба шаблона.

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

В интерактивном Codex проверьте команды и подтвердите доверие через
`/hooks`, затем запустите `codex exec` с тем же профилем. Когда хук
добавляет поля расхода, он возвращает `permissionDecision: "allow"` с
`updatedInput` для вызова, попавшего под `matcher`. Если поля расхода
не добавились, подготовьте их через `measure --adapter codex`.
[Документация Codex о хуках](https://learn.chatgpt.com/docs/hooks).

## Проверка

```sh
integrations/agent/check.sh
```

Если установлен CLI `claude`, скрипт дополнительно выполняет
`claude plugin validate --strict` для маркетплейса и плагина.

## Источники (14.11.2026)

- Манифест плагина и `userConfig`: https://code.claude.com/docs/en/plugins/manifest-reference
- Маркетплейс: https://code.claude.com/docs/en/plugins/create-marketplace
- Команды `claude plugin …`: https://code.claude.com/docs/en/plugins/cli-reference
- MCP в плагинах: https://code.claude.com/docs/en/mcp
- Скиллы Codex: https://learn.chatgpt.com/docs/build-skills
- Скиллы Kimi Code CLI: https://moonshotai.github.io/kimi-cli/en/customization/skills.html

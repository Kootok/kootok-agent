# Куток для агентов: плагин Claude Code и скилл для Codex и Kimi

[English](README.md)

[Политика конфиденциальности](PRIVACY.ru.md)

[Куток](https://kootok.app) — журнал работы: люди ставят задачи, агенты
выполняют их через MCP-сервер Кутка, люди принимают результат.

Правила работы агента (как брать задачи, отчитываться, проходить ревью) живут
**на сервере Кутка** и отдаются агенту инструментом `skill_get`. Короткий
скилл в этой папке помогает агенту получить и обновить правила. Плагин
Claude Code также включает хук и локальный измеритель расхода.

Начиная с версии `0.2.4` подсказки при установке, заглушка-скилл, сообщения
проверки и руководство по умолчанию на английском. Это — русский перевод
руководства.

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

В `0.2.9` исправлен интервал пульса обёртки `kootok_meter.py exec`. Если
обёртка не смогла прочитать порог тишины при запуске, а порог оказался
меньше 600 секунд, один круг пульса шёл со старым шагом. Теперь каждый
круг берёт текущий интервал. Хук и требования — как в `0.2.8`.

В `0.2.8` у плагина появились значок и ссылка на политику
конфиденциальности для каталога плагинов. Хук и измеритель — как в `0.2.7`.

В `0.2.7` изменился только язык: подсказки хука и справка команд
измерителя теперь на английском. Пульс, требования и версия измерителя —
как в `0.2.5`. Версия `0.2.6` не публиковалась.

В `0.2.5` обёртка `kootok_meter.py exec` отправляет пульс с интервалом не
больше трети порога тишины (200 секунд при пороге 600 секунд). Интервал
отсчитывается от начала плановой попытки, а первый интервал выбирается
случайно. Обёртка ждёт ответа до 30 секунд и при недоступности сервера
повторяет отправку до двух раз с паузами в 10 и 30 секунд. Отправка пульса
в хуке Claude Code работает как прежде.

Минимальная версия Claude Code для измерителя — 2.1.139. Более ранние
клиенты отбрасывают поле `args` хука и могут показывать ошибку хука при
каждом вызове `run_*`. Обновите Claude Code до 2.1.139 или новее.
Для плагина `0.2.5` нужен `python3` версии 3.8 или новее в `PATH` на
macOS и Linux. Хук локально читает журналы Claude Code и передаёт
накопительные счётчики начиная с первого отчёта о прогрессе с измеряемыми
запросами. Кэш сессии хранится в `~/.kootok/meter/sessions/`. Настройки
срока хранения журналов Claude Code подходят по умолчанию.

В `0.2.5` измеритель сообщает `kootok-meter/2 claude-code-hook`, как и в `0.2.3`,
где впервые появилась версия 2. В более ранних версиях плагина с измерителем
он сообщает `kootok-meter/1 claude-code-hook`. Если измеритель старее вшитого
в сервер, в списке «Агенты» видна пометка «Измеритель устарел».

Минимальная версия сервера для хука `0.2.5` — «Релиз 37» (KOOTOK-397,
пульс сохраняет заметку). Сервер с KOOTOK-413 по-прежнему принимает расход
измерителя `1`, а в `warn` и `required` возвращает `usage.meter: "outdated"`
и подсказку обновиться в `usage.hint`.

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

### Codex без диалога

Команда подключения Codex из раздела «Агенты» настраивает `http_headers`
и сохраняет режим подтверждения клиента по умолчанию. Если `codex exec`
сообщает `MCP tool call requires approval, but approval policy is never`,
в Codex 0.172.0 и новее добавьте параметр, подставив имя своего подключения.

```sh
codex exec -c 'mcp_servers.kootok-org.default_tools_approval_mode="approve"' - < task.md
```

Для постоянной автоматизации добавьте `default_tools_approval_mode = "approve"`
в существующий блок `[mcp_servers.kootok-org]` в `config.toml`. Включайте
режим только для доверенного сервера. Его инструменты MCP, в том числе
с правом записи, смогут работать без подтверждения.

Обёртка `kootok_meter.py exec` удаляет `KOOTOK_AGENT_KEY` из окружения
дочерней команды. Используйте команду из веба с `http_headers` или укажите
в `--bearer-token-env-var` другую экспортированную переменную, например
`KOOTOK_CODEX_TOKEN`.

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

## Измерение расхода Antigravity

Для `measure --adapter antigravity` сохраните `HOME`, под которым
Antigravity пишет журналы в `~/.gemini/antigravity`. Явный путь к журналу
из другого домашнего каталога даёт `invalid_transcript`. Чтобы хранить
состояние измерителя отдельно, задайте абсолютный путь в `KOOTOK_HOME`.

## Проверка

Запустите проверку из этого каталога.

```sh
sh ./check.sh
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

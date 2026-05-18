# Bitrix24 Task Management — MCP Server

MCP-сервер для управления задачами Bitrix24 через любой MCP-совместимый клиент (Claude Code, Claude Desktop и т. п.).

## Возможности

- **Задачи** — CRUD, многокритериальный поиск, фильтрация, сортировка, пагинация
- **Жизненный цикл** — start / pause / complete / renew / defer / delegate как отдельные tools (REST endpoints `tasks.task.*`)
- **High-level операции** — `set_description` сама умеет реоткрыть закрытую задачу, обновить описание и закрыть назад; `add_accomplice` / `add_observer` без затирания существующих участников
- **Подзадачи** — список дочерних задач, экспорт дерева (BFS, до 2 000 узлов)
- **Комментарии** — чтение и добавление (BBCode)
- **Поиск** — пользователи и рабочие группы по имени
- **Сдвиг дат** — массовое смещение дедлайнов на N месяцев (с dry-run и комментарием)
- **Профиль** — ID текущего пользователя webhook

### Полный список инструментов

| Инструмент | Описание |
|---|---|
| `get_profile` | ID текущего пользователя |
| `list_tasks` | Список задач по одному фильтру с операторами (`%TITLE`, `!STATUS`, `<DEADLINE` и т. п.) |
| `find_tasks` | Многокритериальный поиск: `title_contains`, `status_in/not_in`, `responsible_id="me"`, `deadline_after/before`, и `extra_filter` для произвольных полей |
| `get_task` | Полные детали задачи по ID |
| `create_task` | Создание задачи (BBCode/HTML) |
| `update_task` | Обновление полей (принимает `dict`, не строку JSON) |
| `complete_task` | Завершить (`tasks.task.complete`) |
| `renew_task` | Реоткрыть (`tasks.task.renew`) — обязательно перед редактированием закрытой задачи |
| `defer_task` | Отложить (`tasks.task.defer`) |
| `start_task` | В работу (`tasks.task.start`) |
| `pause_task` | Приостановить (`tasks.task.pause`) |
| `delegate_task` | Перепоручить (`tasks.task.delegate`) |
| `set_description` | Обновить описание; автоматически renew → update → complete для закрытых задач |
| `assign` | Сменить `RESPONSIBLE_ID` (ярлык над `update_task`) |
| `add_accomplice` | Добавить соисполнителя без затирания списка |
| `add_observer` | Добавить наблюдателя без затирания списка |
| `list_comments` | Комментарии к задаче |
| `add_comment` | Добавить комментарий |
| `get_checklist` | Список пунктов чек-листа задачи (legacy `task.checklistitem.getlist`) |
| `complete_checklist_item` | Отметить пункт чек-листа выполненным |
| `renew_checklist_item` | Снять отметку выполнения с пункта чек-листа |
| `add_checklist_item` | Добавить пункт чек-листа (`PARENT_ID="0"` для корневого) |
| `update_checklist_item` | Обновить поля пункта (TITLE, IS_COMPLETE, IS_IMPORTANT, PARENT_ID, SORT_INDEX) |
| `delete_checklist_item` | Удалить пункт чек-листа |
| `list_child_tasks` | Дочерние задачи |
| `export_subtree` | Экспорт дерева задач в JSON-bundle |
| `shift_task_dates` | Массовый сдвиг дедлайнов |
| `find_user` | Поиск пользователя по ФИО |
| `find_workgroup` | Поиск рабочей группы по имени |

### Коды статусов задач

`TaskStatus` enum в `server.py`:

| Код | Имя                    | Описание         |
| --- | ---------------------- | ---------------- |
| 1   | NEW                    | Новая            |
| 2   | PENDING                | Ждёт выполнения  |
| 3   | IN_PROGRESS            | Выполняется      |
| 4   | SUPPOSEDLY_COMPLETED   | Ждёт контроля    |
| 5   | COMPLETED              | Завершена        |
| 6   | DEFERRED               | Отложена         |
| 7   | DECLINED               | Отклонена        |

## Стек

Python 3.12+ · [`mcp`](https://pypi.org/project/mcp/) (FastMCP) · `urllib` (stdlib, без внешних HTTP-клиентов)

Зависимости минимальные: только `mcp`. Опционально `pytest` для тестов.

## Установка

```bash
git clone https://github.com/xomyachok-shaolin/bitrix24-mcp.git
cd bitrix24-mcp
python3.12 -m venv .venv
source .venv/bin/activate
pip install mcp
# для тестов:
pip install pytest
```

## Настройка

Создайте `.env` в корне проекта:

```ini
B24_WEBHOOK_BASE=https://your-domain.bitrix24.ru/rest/<user_id>/<token>/
```

Webhook создаётся в Bitrix24: Приложения → Вебхуки → Входящий вебхук. Минимальные права: `tasks`, `sonet_group`, `user`.

## Запуск

### stdio (по умолчанию)

```bash
.venv/bin/python server.py
```

### Подключение к MCP-клиенту

#### Claude Code (глобально, для всех проектов)

```bash
claude mcp add bitrix24-tasks --scope user -- /path/to/.venv/bin/python /path/to/server.py
```

#### Через `.mcp.json` в проекте

```json
{
  "mcpServers": {
    "bitrix24-tasks": {
      "command": "/path/to/.venv/bin/python",
      "args": ["/path/to/server.py"]
    }
  }
}
```

## Поведение и нюансы

### Структурированные ответы

Все tools возвращают JSON-структуру как `dict`/`list`, не строку. Клиент получает чистый структурированный content:

```json
{"result": [{"id": "1939", "title": "...", "status": "5"}]}
```

(а не `{"result": "[\\n  {\\\"id\\\": \\\"1939\\\"...}]"}`).

### Обновление закрытой задачи

Bitrix запрещает прямой `tasks.task.update` для задач со статусом 5 (COMPLETED) — поле `action.edit = false`. Используйте либо:

- `set_description(task_id, text)` — высокоуровневый shortcut, делает renew → update → complete атомарно;
- `renew_task(task_id)` → `update_task(...)` → `complete_task(task_id)` вручную.

### Структурированные ошибки

Bitrix-ошибки выбрасываются как `BitrixError` с полями `code`, `description`, `status`. В выводе MCP-tool ошибки оборачиваются в:

```json
{"error": {"code": "ACCESS_DENIED", "description": "Нет доступа...", "status": null}}
```

### Multi-фильтры в `find_tasks`

```python
find_tasks(
    title_contains="прошивка",      # %TITLE LIKE
    status_in="2,3",                # PENDING + IN_PROGRESS
    status_not_in="5,6",            # not COMPLETED, not DEFERRED
    responsible_id="me",            # auto-resolve current user
    deadline_after="2026-01-01",
    deadline_before="2026-12-31",
    extra_filter={"!GROUP_ID": "0"},  # любой operator-prefix Bitrix REST
    limit=100,
)
```

## Тесты

```bash
.venv/bin/python -m pytest tests/
```

Тесты не требуют живого Bitrix24: используют моки `_http_call_json`.

## CLI-утилиты (legacy)

### Экспорт дерева задач

```bash
.venv/bin/python export_task_bundle.py --task-id 123 --recursive --with-comments --out bundle.json
```

### Массовый сдвиг дат

```bash
.venv/bin/python shift_task_tree_bitrix24.py --root-id 123 --months 2 --dry-run
```

### Список задач (TSV/JSON)

```bash
.venv/bin/python b24_tasks.py --scope responsible --format tsv --details
```

## Структура проекта

```
server.py                    — MCP-сервер (полный набор инструментов)
b24_tasks.py                 — обёртка над Bitrix24 REST API + BitrixError
export_task_bundle.py        — CLI: экспорт дерева задач
shift_task_tree_bitrix24.py  — CLI: массовый сдвиг дедлайнов
tests/                       — pytest-тесты с моками
```

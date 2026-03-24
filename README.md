# Bitrix24 Task Management — MCP Server

MCP-сервер для управления задачами Bitrix24 через любой MCP-совместимый клиент.

## Возможности

- **Задачи** — CRUD, фильтрация, сортировка, пагинация (до 500)
- **Подзадачи** — список дочерних задач, экспорт дерева (BFS, до 2 000 узлов)
- **Комментарии** — чтение и добавление (BBCode)
- **Поиск** — пользователи и рабочие группы по имени
- **Сдвиг дат** — массовое смещение дедлайнов на N месяцев с dry-run
- **Профиль** — получение ID текущего пользователя

### Полный список инструментов

| Инструмент | Описание |
|---|---|
| `get_profile` | ID текущего пользователя |
| `list_tasks` | Список задач с фильтрацией |
| `get_task` | Детали задачи по ID |
| `create_task` | Создание задачи |
| `update_task` | Обновление полей задачи |
| `list_child_tasks` | Дочерние задачи |
| `list_comments` | Комментарии к задаче |
| `add_comment` | Добавить комментарий |
| `export_subtree` | Экспорт дерева задач в JSON |
| `shift_task_dates` | Массовый сдвиг дат |
| `find_user` | Поиск пользователя по ФИО |
| `find_workgroup` | Поиск рабочей группы по имени |

## Стек

Python 3.12 · FastMCP · httpx · pydantic · uvicorn

## Установка

```bash
git clone https://github.com/xomyachok-shaolin/bitrix24-mcp.git
cd bitrix24-mcp
python -m venv .venv
source .venv/bin/activate
pip install mcp httpx python-dotenv
```

## Настройка

Создайте `.env` в корне проекта:

```
B24_WEBHOOK_BASE=https://your-domain.bitrix24.ru/rest/<user_id>/<token>/
```

Webhook создаётся в Bitrix24: Приложения → Вебхуки → Входящий вебхук (права: `tasks`, `sonet_group`, `user`).

## Запуск

### stdio (по умолчанию)

```bash
python server.py
```

### Подключение к MCP-клиенту

`.mcp.json`:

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

## CLI-утилиты

### Экспорт дерева задач

```bash
python export_task_bundle.py --task-id 123 --recursive --with-comments --out bundle.json
```

### Массовый сдвиг дат

```bash
python shift_task_tree_bitrix24.py --root-id 123 --months 2 --dry-run
```

## Структура проекта

```
server.py                    — MCP-сервер (14 инструментов)
b24_tasks.py                 — обёртка над Bitrix24 REST API
export_task_bundle.py        — CLI: экспорт дерева задач
shift_task_tree_bitrix24.py  — CLI: массовый сдвиг дедлайнов
```

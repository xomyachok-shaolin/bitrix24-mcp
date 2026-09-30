# Bitrix24 Task Management — MCP Server

MCP-сервер для управления задачами Bitrix24 через любой MCP-совместимый клиент (Claude Code, Claude Desktop и т. п.).

## Возможности

- **Задачи** — CRUD, многокритериальный поиск, фильтрация, сортировка, пагинация
- **Жизненный цикл** — start / pause / complete / renew / defer / delegate как отдельные tools (REST endpoints `tasks.task.*`)
- **High-level операции** — `set_description` сама умеет реоткрыть закрытую задачу, обновить описание и закрыть назад; `add_accomplice` / `add_observer` без затирания существующих участников
- **Подзадачи** — список дочерних задач, экспорт дерева (BFS, до 2 000 узлов)
- **Чат задачи** — чтение, сообщения с вложениями (GRID), файлы; отчёты с графиками — см. «Отчёты в чат задачи»
- **Комментарии** — устарело: форум задачи в интерфейсе не виден (см. CLAUDE.md)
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
| `chat_read` | Последние сообщения **чата** задачи (`im.dialog.messages.get`) — то, что видит человек |
| `chat_post` | Сообщение в чат задачи (`im.message.add`, BBCode + ATTACH); по умолчанию сухой прогон; только задачи «только 41» |
| `chat_upload` | Файл в чат задачи (`im.v2.File.upload`, откат на `im.disk.*`); по умолчанию сухой прогон; только задачи «только 41» |
| `list_comments` | **Устарело**: читает форум задачи, которого не видно в интерфейсе |
| `add_comment` | **Устарело**: пишет в невидимый форум — используйте `chat_post` |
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

Все инструменты, которые пишут в существующую задачу (`update_task`, `set_description`,
`assign`, `delegate_task`, `add_accomplice`, `add_observer`, `complete/renew/defer/start/pause_task`,
`add_comment`, инструменты чек-листа, `shift_task_dates`, `chat_post`, `chat_upload`), до записи
читают задачу и проверяют правило владельца (см. «Правила владельца — встроены в код»): задача,
где кроме 41 есть кто-то ещё, или отложенная (статус 6) — ответ `{"error": {"code": "OWNER_GUARD"}}`
и ни одной записи. `create_task` в существующую задачу не пишет и правило не проверяет.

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

Webhook создаётся в Bitrix24: Приложения → Вебхуки → Входящий вебхук. Минимальные права: `tasks`, `sonet_group`, `user`; для чата задачи — `im`, для запасной загрузки файлов через Диск — `disk`.

Адрес вебхука содержит токен: его не печатают ни CLI, ни ошибки, ни логи (вырезается как `/rest/41/***`).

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

## Отчёты в чат задачи

Портал показывает **чат задачи**, а `task.comment.add` пишет в форум, которого в
интерфейсе нет (`task.commentitem.*` к тому же отвечает успехом и ничего не делает) —
см. `CLAUDE.md`. Поэтому сообщения и отчёты идут в чат:
`im.message.add(DIALOG_ID="chat{chatId}")`, `chatId` — из `tasks.task.get`.

### Правила владельца — встроены в код

| Правило | Где |
|---|---|
| Не писать в задачу, где среди `RESPONSIBLE_ID`, `CREATED_BY`, `ACCOMPLICES`, `AUDITORS` есть не 41; не трогать статус 6. Нет поля в ответе, пустой исполнитель или постановщик, не число (`«6.0»`, `«24,40»`, `None` в списке), разные значения в разных написаниях ключа (`AUDITORS` и `auditors`) — тоже отказ; `«041»` и `«06»` читаются как 41 и 6 | `owner_only_guard` (`b24_guard.py`) — внутри каждой функции записи `b24_chat` и в каждом инструменте записи MCP, до записи |
| Исключение — только запись владельца в `grants.json` и только для чата | CLI `post … --send --allow-participants 23,24,40`: флаг выбирает запись, см. «Разрешение владельца: grants.json». В MCP исключения нет |
| Состав проверяется перед каждой записью, а не один раз | `post --send` перечитывает задачу (`tasks.task.get`) перед каждой картинкой и сообщением: состав или статус сменился посреди отправки — отказ (код 3), остальное не уходит |
| Перед записью — вопрос владельцу | всё по умолчанию — сухой прогон: `dry_run=True`, CLI без `--send` |
| Подтверждение — только чтением того же канала | `verify_posted` / сверка в `post --send` через `im.dialog.messages.get` |
| Запись без автоповтора (иначе дубли), чтение — с повтором и паузой | `JsonTransport` (`b24_transport.py`); потерянный ответ на запись → `WRITE_UNCERTAIN` |
| «Всплытие» задачи — правкой описания, заменяемым блоком | `description_block_update`: снимок → `tasks.task.update` → чтение и сверка |
| В описаниях «№N», а не «#N» | `hash_to_numero` (не трогает `[COLOR=#123456]`, якоря URL) |
| Повторный вызов инструмента MCP не дублирует запись | `chat_post` / `chat_upload` перед записью ищут такое же сообщение / файл среди последних 20 в чате; `allow_duplicate=True` — отправить всё равно |
| Чужой файл Диска в чат не прикрепляется | продолжение отката (`disk_file_id` из журнала или параметра) — только после `disk.file.get`: файл, не в корзине, в папке чата (`im.disk.folder.get`), имя и размер наши; иначе `DISK_FILE_MISMATCH` |

`CLAUDE.md` задаёт правило без исключений. Код его не ослабляет сам: без записи владельца в
`grants.json` действует ровно правило из `CLAUDE.md`. Дописать ли исключение в `CLAUDE.md` — решение
владельца; инструменты `CLAUDE.md` и `grants.json` не правят.

### Разрешение владельца: `grants.json`

Писать в чат задачи, где кроме 41 есть другие участники, можно только по записи, которую
владелец вносит сам в `grants.json` в корне репозитория (рядом с `b24_guard.py`). Инструменты
этот файл не создают и не правят; нет файла — разрешений нет.

```json
{"grants": [
  {"task": 1234, "scope": "chat", "until": "2026-10-15",
   "participants": {"ACCOMPLICES": [24], "AUDITORS": [23, 40]},
   "note": "кто и когда сказал «да», зачем"}
]}
```

- `task` — номер задачи: запись действует только на неё;
- `participants` — не-41 участники по полям `CREATED_BY` (не больше одного), `ACCOMPLICES`,
  `AUDITORS`; `RESPONSIBLE_ID` не указывают — исполнитель по разрешению только 41; 41 в списках
  не пишут;
- `until` — последний день действия включительно (`ГГГГ-ММ-ДД` или `ДД.ММ.ГГГГ`);
- `scope` — только `"chat"`: сообщения и картинки в чате; описание (`--bump`) не правится.

Отправка: `post … --send --allow-participants 24,23,40` — флаг выбирает запись и должен
назвать тот же состав. Проходит, только если для задачи ровно одна действующая запись, её
состав совпадает с флагом, в задаче исполнитель 41, а остальные поля — точно как в записи
(лишний, недостающий, сменивший роль участник — отказ); статус 6 — отказ всегда. Ошибка в
файле (не JSON, неизвестное поле, `RESPONSIBLE_ID`, 41 в списке, неверная дата) — отказ, а не
«разрешено». По разрешению в чат уходят только файлы из каталога отчёта. В выводе и в
`manifest.json → deliveries[N].permissions` — кто разрешён, по какой записи и до какого дня.
В MCP (`chat_post`, `chat_upload`) параметра разрешения нет.

### Библиотека `b24_chat`

```python
import b24_chat

transport = b24_chat.transport_from_env()      # B24_WEBHOOK_BASE или .env
task = b24_chat.get_task(transport, 1234)      # чтение
b24_chat.chat_post(transport, task, "[B]Готово[/B]")                  # план, без сети
b24_chat.chat_post(transport, task, "[B]Готово[/B]", dry_run=False)   # запись + сверка
b24_chat.file_upload(transport, task, "figures/01.png", "Рис. 1", dry_run=False)
# задача с другими участниками — по записи владельца в grants.json, файлы только из within:
b24_chat.file_upload(transport, task, "report/figures/01.png", "Рис. 1", dry_run=False,
                     allowed_participants="23,24,40", within="report")
b24_chat.chat_read(transport, b24_chat.task_chat_id(task), limit=20)
b24_chat.description_block_update(transport, task, "29.09.2026", "Отчёт в чате",
                                  snapshot_dir="snapshots", dry_run=False)
```

Сухой прогон по переданной задаче не делает ни одного сетевого запроса и
возвращает, что было бы отправлено (`would_send`, для описания — `new_description`
и заменяемый `old_block`). Ошибки — `BitrixError`-подклассы с кодом:
`OWNER_GUARD`, `LIMIT`, `WRITE_UNCERTAIN`, `PARTIAL_UPLOAD`, `DISK_FILE_MISMATCH`, `NOT_VERIFIED`,
`STALE`, …

### Отчёт: спецификация → каталог → чат

```bash
# 1. сборка (без сети): картинки, текст, вложение
.venv/bin/python b24_report.py build examples/report-example.json --out /tmp/report-39
# 2. план отправки (без сети) — показать владельцу
.venv/bin/python b24_report.py post /tmp/report-39 --task 1234
# 3. запись — только после «да»
.venv/bin/python b24_report.py post /tmp/report-39 --task 1234 --send
# задача с другими участниками — только по записи владельца в grants.json
.venv/bin/python b24_report.py post /tmp/report-39 --task 1234 --send --allow-participants 23,24,40
# то же + блок «- Последнее обновление ДД.ММ.ГГГГ -» в описании (задача «всплывёт»)
.venv/bin/python b24_report.py post /tmp/report-39 --task 1234 --send --bump
```

Каталог отчёта: `figures/NN-<тип>-<id>.png`, `message.txt` (BBCode), `attach.json`
(ATTACH с GRID), `manifest.json` (состав, sha256, журнал отправки).

Графику (matplotlib, Pillow, `dot`) в `.venv` не ставим: если в текущем питоне нет
matplotlib, `build` сам запускается в графическом питоне — `--python`, переменная
`B24_REPORT_PYTHON` или `/home/minaevas/opt/anaconda3/bin/python`. Адрес вебхука
дочернему процессу не передаётся.

Спецификация (полный пример — `examples/report-example.json`):

```json
{
  "title": "Стенд ОКР: итоги недели 39",
  "date": "29.09.2026",
  "summary": "Вводный абзац, BBCode чата",
  "facts": [{"name": "Прогонов", "value": 42}, {"name": "Отказов", "value": 2, "color": "alert"}],
  "figures": [
    {"type": "bar", "title": "Прогоны по дням", "x": ["Пн", "Вт"],
     "series": [{"name": "Успешно", "values": [8, 9]}]},
    {"type": "line", "title": "Задержка, мс", "x": ["22.09", "23.09"],
     "series": [{"name": "Медиана", "values": [11.2, 11.5]}]},
    {"type": "table", "title": "Итоги по узлам", "columns": ["Узел", "Отказов"],
     "rows": [["Камера", 0]]},
    {"type": "graphviz", "title": "Конвейер", "dot": "digraph { A -> B }"},
    {"type": "screenshot", "title": "Экран оператора", "path": "screens/operator-console.png"}
  ],
  "notes": ["Следующий шаг: задача №5103"]
}
```

- `facts` → GRID карточками (`DISPLAY=LINE`, `color`: primary / secondary / alert / base);
- `bar`/`line`/`table` → PNG и, по умолчанию, те же данные строками GRID (`DISPLAY=ROW`,
  до 20 строк; `"grid": false` — только картинка);
- `graphviz` — текст графа для `dot`; `screenshot` — готовая картинка (путь от файла
  спецификации; не-PNG переводится в PNG);
- у рисунка можно задать `id` (латиница, для имени файла) и `caption` (подпись в чате).

Отправка (`--send`): `tasks.task.get` → проверка «только 41, не статус 6» (или запись
владельца, см. выше) → сначала сообщение (`im.message.add`: `message.txt` + `attach.json`), за ним
картинки по одной (`im.v2.File.upload`, подпись: заголовок рисунка и его `caption`, без служебной
нумерации) → сверка чтением чата. Текст идёт первым: читатель идёт сверху вниз. Перед
каждым сообщением и картинкой задача перечитывается и проверяется заново. Перед отправкой
проверяется, что файлы не менялись после сборки (sha256) и лежат внутри каталога отчёта;
одновременно идёт не больше одного `post --send` на каталог (`.post.lock`).

### Журнал отправки и повторный `post`

Каждый шаг сразу пишется в `manifest.json → deliveries[<задача>]`:

| Статус | Что значит | Что сделает повторный `post --send` |
|---|---|---|
| `sent` | записано; `verified` — видно при чтении чата | пропустит |
| `failed` | портал отказал явно, ничего не записано | отправит снова |
| `uncertain` | ответ на запись потерян — могло уйти | сначала поищет в чате (по имени файла `<report_id>-…png` / тексту); нашёл — `sent`, нет — отправит |
| `partial` | запасная цепочка: файл на Диске чата, но не прикреплён | только `im.disk.file.commit`, без повторной загрузки — если запись о той же картинке (`upload_name`, `sha256`) и `disk.file.get` подтвердил файл (папка чата, имя, размер); иначе этот ID не прикрепляется, картинка грузится заново (`resume_refused` в журнале) |

Отправка останавливается на первом сбое (код выхода 4); повторный запуск продолжает
с того же места и не дублирует ушедшее. Пересборка каталога с журналом — только
с `--force`. Коды выхода: 0 — всё отправлено и видно в чате; 1 — ошибка настройки,
чтения или проверки файлов (уже отправленное — в журнале); 2 — неверные аргументы;
3 — отказ по правилу владельца; 4 — отправлено не всё или не видно в чате (см. журнал).

### Ограничения Б24 (сверено с apidocs.bitrix24.ru)

- `MESSAGE` — до 20 000 знаков: длиннее Б24 молча режет и дописывает «(...)» → отказ заранее.
- `ATTACH` — меньше 60 000 знаков в сериализованном виде, иначе `ATTACH_OVERSIZE`.
  Как меряет портал, не документировано: считаем худшее из знаков JSON и байтов
  PHP `serialize()` (кириллица — 2 байта).
- Блоки ATTACH: `MESSAGE`, `LINK`, `GRID`, `IMAGE` (только абсолютный URL — локальную
  картинку отправляйте файлом), `FILE`, `DELIMITER`. `GRID`: элементы
  `{NAME, VALUE, DISPLAY, WIDTH, COLOR_TOKEN}`, `DISPLAY` = `ROW` | `BLOCK` | `LINE`
  (`TABLE` принимается, но не выводится), у всех элементов одного GRID — одинаковый.
- BBCode в чате: `[B] [I] [U] [S] [SIZE=N] [COLOR=#hex] [CODE] [URL]`,
  картинка по прямой ссылке — `[IMG SIZE=small|medium|large]URL[/IMG]`;
  `[TABLE]` и `[LIST]` нет (списки — строками «• …», таблицы — картинкой и GRID).
- `im.v2.File.upload(dialogId, fields{name, content, message})` — `content` в base64
  без префикса `data:`, до 100 МБ; ответ `messageId`, `chatId`, `file.id`. Если портал
  отвечает «метод не найден» (`ERROR_METHOD_NOT_FOUND` и т.п.) — запасная цепочка
  `im.disk.folder.get(CHAT_ID)` → `disk.folder.uploadFile(id, data{NAME},
  fileContent=[имя, base64], generateUniqueName=true)` → `im.disk.file.commit(CHAT_ID,
  FILE_ID=[ID], MESSAGE)`.
- Файл к самой задаче (не используется инструментами): `tasks.task.files.attach(taskId,
  fileId)`, где `fileId` — ID объекта Диска, а не `FILE_ID`.

### Не проверено без портала

- есть ли на портале `im.v2.File.upload` и каким кодом портал отвечает, если нет
  (откат срабатывает на `ERROR_METHOD_NOT_FOUND`, `METHOD_NOT_FOUND`,
  `ERROR_REST_METHOD_NOT_FOUND` и на HTTP 404 «Method not found»);
- в каком виде `im.dialog.messages.get` отдаёт `text` (сырой BBCode или обработанный):
  сверка идёт прежде всего по id сообщения и id/имени файла, текст — вспомогательно;
- как портал меряет размер ATTACH (см. выше — берём с запасом);
- не меняет ли портал описание при сохранении (переводы строк, экранирование):
  сверка после записи это поймает и сошлётся на снимок;
- отдаёт ли портал в `disk.file.get` поля `TYPE`, `PARENT_ID`, `DELETED_TYPE`, `SIZE` (по
  документации — да): без любого из них продолжение отката не прикрепляет файл, а грузит заново;
- как портал отвечает на `im.disk.file.commit` с чужим ID — не проверялось: проверка идёт до
  вызова.

## Тесты

```bash
.venv/bin/python -m pytest -q
```

Тесты не требуют живого Bitrix24: используют моки `_http_call_json`, поддельный
транспорт и поддельный портал с состоянием чата (`tests/fakes.py`). `tests/conftest.py`
роняет тест при любой попытке сетевого соединения. Сборка отчёта в тестах идёт
по-настоящему (matplotlib + graphviz); если графического питона нет — эти тесты
пропускаются.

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
b24_chat.py                  — чат задачи: единая точка входа (см. «Отчёты в чат задачи»)
b24_transport.py             — JSON-транспорт (чтение с повтором, запись без), ошибки, вебхук
b24_guard.py                 — правило «только 41, не статус 6», разрешения grants.json, chatId
b24_description.py           — блок «- Последнее обновление ДД.ММ.ГГГГ -» в описании
b24_report.py                — CLI отчётов: build / post
b24_report_spec.py           — спецификация отчёта → текст (BBCode) и ATTACH (GRID)
b24_report_render.py         — картинки: matplotlib, graphviz, скриншоты
examples/report-example.json — пример спецификации отчёта
export_task_bundle.py        — CLI: экспорт дерева задач
shift_task_tree_bitrix24.py  — CLI: массовый сдвиг дедлайнов
tests/                       — pytest-тесты с моками
```

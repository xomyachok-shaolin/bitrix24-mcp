#!/usr/bin/env python3
"""Bitrix24 Task Management MCP Server.

Exposes Bitrix24 task operations as MCP tools for use with Claude Code,
Claude Desktop, or any MCP-compatible client.

Requires: B24_WEBHOOK_BASE environment variable (or .env file).

Design notes:
    - All tools return dict / list, NOT JSON strings. FastMCP serializes
      structured content automatically; double-encoding (`return json.dumps(...)`)
      makes clients parse twice.
    - update_task accepts a `dict` of fields (not a JSON string).
    - Lifecycle actions (complete/renew/defer/start/pause/delegate) are
      separate tools backed by tasks.task.<action> endpoints, which work
      even when generic tasks.task.update would be rejected (e.g. closed task).
    - find_tasks supports multi-field filters and the Bitrix REST operator
      syntax: %TITLE (LIKE), !STATUS (NOT EQUAL), <DEADLINE / >DEADLINE, etc.
    - Отчёты и сообщения — в ЧАТ задачи (chat_read / chat_post / chat_upload,
      модуль b24_chat): add_comment / list_comments работают с форумом,
      которого не видно в интерфейсе (см. CLAUDE.md). Запись в чат — только
      с dry_run=False, по умолчанию сухой прогон.
    - Правило владельца (CLAUDE.md) проверяется ДО записи в каждом инструменте,
      который пишет в существующую задачу (update/lifecycle/участники/описание/
      комментарий/чек-лист/сдвиг дат/чат): задача, где кроме 41 есть кто-то ещё,
      или отложенная (статус 6) — отказ OWNER_GUARD, ни одной записи. Исключений
      в MCP нет: запись в задачу с другими участниками — только через CLI
      b24_report.py по записи владельца в grants.json (см. README).
"""
from __future__ import annotations

import os
import sys
from enum import IntEnum
from typing import Any, Callable, Dict, List, Optional, Union

from mcp.server.fastmcp import FastMCP

import b24_chat

# -- Import existing Bitrix24 helpers ----------------------------------------
from b24_tasks import (
    BitrixError,
    _checklist_add,
    _checklist_complete,
    _checklist_delete,
    _checklist_get_list,
    _checklist_renew,
    _checklist_update,
    _complete_task,
    _create_task,
    _defer_task,
    _delegate_task,
    _find_user_id_by_full_name,
    _find_workgroup_id_by_name,
    _get_any_field,
    _get_profile_id,
    _get_task_full,
    _iter_tasks,
    _load_dotenv_if_present,
    _normalize_base,
    _pause_task,
    _renew_task,
    _start_task,
    _update_task,
    redact_webhook,
)
from export_task_bundle import (
    _collect_subtree,
    _fetch_comments,
    _list_children,
)
from shift_task_tree_bitrix24 import (
    _add_months,
    _add_task_comment,
    _collect_subtree as _collect_subtree_with_data,
    _parse_dt,
)

# -- Initialization ----------------------------------------------------------

_ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
_load_dotenv_if_present(_ENV_PATH)

_BASE: str = ""
try:
    _BASE = _normalize_base(os.environ.get("B24_WEBHOOK_BASE", ""))
except ValueError:
    print(
        "WARNING: B24_WEBHOOK_BASE not set or invalid. "
        "Tools will fail until it is configured.",
        file=sys.stderr,
    )

mcp = FastMCP("bitrix24-tasks")

DATE_FIELDS = ["DEADLINE", "START_DATE_PLAN", "END_DATE_PLAN"]


class TaskStatus(IntEnum):
    """Bitrix24 task status codes (REAL_STATUS / STATUS field).

    From Bitrix REST docs:
        1 = NEW (новая, только что создана)
        2 = PENDING (ждёт выполнения, назначена)
        3 = IN_PROGRESS (выполняется)
        4 = SUPPOSEDLY_COMPLETED (ждёт контроля постановщика)
        5 = COMPLETED (завершена)
        6 = DEFERRED (отложена)
        7 = DECLINED (отклонена)
    """

    NEW = 1
    PENDING = 2
    IN_PROGRESS = 3
    SUPPOSEDLY_COMPLETED = 4
    COMPLETED = 5
    DEFERRED = 6
    DECLINED = 7


def _require_base() -> str:
    if not _BASE:
        raise RuntimeError(
            "B24_WEBHOOK_BASE environment variable is not set or invalid. "
            "Please configure it before using Bitrix24 tools."
        )
    return _BASE


def _err_dict(exc: BaseException) -> Dict[str, Any]:
    """Convert a BitrixError (or generic exception) into a structured dict.

    Токен вебхука из описания вырезается: ответ инструмента уходит клиенту MCP.
    """
    if isinstance(exc, BitrixError):
        return {
            "error": {
                "code": exc.code,
                "description": redact_webhook(exc.description, _BASE),
                "status": exc.status,
            }
        }
    return {"error": {"code": "UNEXPECTED", "description": redact_webhook(exc, _BASE)}}


# -- Правило владельца перед записью ------------------------------------------


def _owner_task(task_id: Any) -> tuple[str, str, Dict[str, Any]]:
    """Перед записью: прочитать задачу (tasks.task.get) и проверить правило владельца.

    Возвращает (base, tid, task). В задаче есть кто-то кроме 41, она отложена
    (статус 6) или данных не хватает — GuardRefusal (OWNER_GUARD), до записи.
    """
    base = _require_base()
    tid = b24_chat.normalize_task_id(task_id)
    task = _get_task_full(base, tid)
    b24_chat.owner_only_guard(task)
    return base, tid, task


def _guarded_write(task_id: Any, write: Callable[..., Any], *args: Any) -> Any:
    """write(base, tid, *args) — только после _owner_task; отказ — {"error": …}."""
    try:
        base, tid, _ = _owner_task(task_id)
    except BitrixError as exc:
        return _err_dict(exc)
    return write(base, tid, *args)


# -- Profile -----------------------------------------------------------------


@mcp.tool()
def get_profile() -> Dict[str, Any]:
    """Get the current Bitrix24 user ID associated with the webhook.

    Useful for filter_field=RESPONSIBLE_ID/CREATED_BY without specifying value.
    """
    base = _require_base()
    user_id = _get_profile_id(base)
    return {"user_id": user_id}


# -- Task listing & search ---------------------------------------------------


@mcp.tool()
def list_tasks(
    filter_field: str = "RESPONSIBLE_ID",
    filter_value: str = "",
    fields: str = "ID,TITLE,STATUS,DEADLINE",
    order_field: str = "ID",
    order_direction: str = "desc",
    limit: int = 50,
) -> List[Dict[str, Any]]:
    """List Bitrix24 tasks with single-field filtering.

    Args:
        filter_field: Field to filter by (e.g. RESPONSIBLE_ID, CREATED_BY,
                      GROUP_ID, STATUS, PARENT_ID). Supports operator prefixes:
                      `%TITLE` (LIKE), `!STATUS` (NOT EQUAL), `<DEADLINE`, etc.
        filter_value: Value for the filter. If empty and filter_field is
                      RESPONSIBLE_ID or CREATED_BY, auto-detects current user.
        fields: Comma-separated fields to retrieve.
        order_field: Field to sort by (default: ID).
        order_direction: 'asc' or 'desc' (default: desc).
        limit: Max tasks to return (default: 50, max: 500).

    For multi-field filters use find_tasks instead.
    """
    base = _require_base()

    if not filter_value.strip():
        # Strip operator prefix to check the base field
        bare_field = filter_field.lstrip("!%<>=").upper()
        if bare_field in ("RESPONSIBLE_ID", "CREATED_BY"):
            filter_value = _get_profile_id(base)
        else:
            raise ValueError(
                f"filter_value is required when filter_field is '{filter_field}'"
            )

    select = [f.strip() for f in fields.split(",") if f.strip()]
    filter_ = {filter_field: filter_value}
    order = {order_field.upper(): order_direction.lower()}

    tasks: List[Dict[str, Any]] = []
    for t in _iter_tasks(base, filter_, select, order):
        tasks.append(t)
        if len(tasks) >= min(limit, 500):
            break
    return tasks


@mcp.tool()
def find_tasks(
    title_contains: str = "",
    status_in: str = "",
    status_not_in: str = "",
    created_by: str = "",
    responsible_id: str = "",
    group_id: str = "",
    parent_id: str = "",
    deadline_after: str = "",
    deadline_before: str = "",
    extra_filter: Optional[Dict[str, Any]] = None,
    fields: str = "ID,TITLE,STATUS,DEADLINE,RESPONSIBLE_ID,CREATED_BY,GROUP_ID,PARENT_ID",
    order_field: str = "ID",
    order_direction: str = "desc",
    limit: int = 50,
) -> List[Dict[str, Any]]:
    """Find tasks by multiple criteria. Combines simple filters into one
    Bitrix24 REST call.

    Args:
        title_contains: Substring search in TITLE (translates to %TITLE).
        status_in: Comma-separated status codes to include
                   (e.g. "2,3" = PENDING + IN_PROGRESS). See TaskStatus enum.
        status_not_in: Comma-separated status codes to exclude
                       (e.g. "5" excludes COMPLETED).
        created_by: User ID; "me" auto-resolves to current profile.
        responsible_id: User ID; "me" auto-resolves to current profile.
        group_id: Workgroup (project) ID.
        parent_id: Parent task ID — list direct children of a task.
        deadline_after: ISO date; tasks with DEADLINE >= this value.
        deadline_before: ISO date; tasks with DEADLINE <= this value.
        extra_filter: Optional dict of additional filter keys (Bitrix operator
                      syntax allowed: `!FIELD`, `<FIELD`, `>=FIELD`, `%FIELD`).
        fields: Comma-separated select fields.
        order_field, order_direction, limit: As in list_tasks.

    Status reference:
        1=NEW, 2=PENDING, 3=IN_PROGRESS, 4=SUPPOSEDLY_COMPLETED,
        5=COMPLETED, 6=DEFERRED, 7=DECLINED.
    """
    base = _require_base()

    filter_: Dict[str, Any] = {}
    if title_contains.strip():
        filter_["%TITLE"] = title_contains.strip()
    if status_in.strip():
        codes = [s.strip() for s in status_in.split(",") if s.strip()]
        if len(codes) == 1:
            filter_["STATUS"] = codes[0]
        else:
            filter_["STATUS"] = codes
    if status_not_in.strip():
        codes = [s.strip() for s in status_not_in.split(",") if s.strip()]
        if len(codes) == 1:
            filter_["!STATUS"] = codes[0]
        else:
            filter_["!STATUS"] = codes
    if created_by.strip():
        filter_["CREATED_BY"] = (
            _get_profile_id(base) if created_by.strip().lower() == "me"
            else created_by.strip()
        )
    if responsible_id.strip():
        filter_["RESPONSIBLE_ID"] = (
            _get_profile_id(base) if responsible_id.strip().lower() == "me"
            else responsible_id.strip()
        )
    if group_id.strip():
        filter_["GROUP_ID"] = group_id.strip()
    if parent_id.strip():
        filter_["PARENT_ID"] = parent_id.strip()
    if deadline_after.strip():
        filter_[">=DEADLINE"] = deadline_after.strip()
    if deadline_before.strip():
        filter_["<=DEADLINE"] = deadline_before.strip()
    if extra_filter:
        filter_.update(extra_filter)

    if not filter_:
        # Without any filter the API returns *all* tasks the webhook can see.
        # Default to RESPONSIBLE_ID=me to avoid accidental large dumps.
        filter_["RESPONSIBLE_ID"] = _get_profile_id(base)

    select = [f.strip() for f in fields.split(",") if f.strip()]
    order = {order_field.upper(): order_direction.lower()}

    tasks: List[Dict[str, Any]] = []
    for t in _iter_tasks(base, filter_, select, order):
        tasks.append(t)
        if len(tasks) >= min(limit, 500):
            break
    return tasks


@mcp.tool()
def get_task(task_id: str) -> Dict[str, Any]:
    """Get full details of a single task.

    Args:
        task_id: Numeric task ID (e.g. '1939').
    """
    base = _require_base()
    return _get_task_full(base, str(task_id).strip())


# -- Task CRUD ---------------------------------------------------------------


@mcp.tool()
def create_task(
    title: str,
    description: str = "",
    responsible_id: str = "",
    deadline: str = "",
    priority: str = "1",
    parent_id: str = "",
    group_id: str = "",
    accomplices: str = "",
    auditors: str = "",
    description_in_bbcode: bool = True,
) -> Dict[str, Any]:
    """Create a new task.

    Args:
        title: Task title (required).
        description: Task body. By default treated as BBCode (see
                     description_in_bbcode flag).
        responsible_id: Assignee user ID. Defaults to webhook owner.
        deadline: ISO date or datetime (e.g. '2026-03-15' or
                  '2026-03-15T17:00:00+03:00').
        priority: '0' (low), '1' (normal), '2' (high).
        parent_id: Parent task ID for subtasks.
        group_id: Workgroup/project ID.
        accomplices: Comma-separated user IDs of co-executors.
        auditors: Comma-separated user IDs of observers.
        description_in_bbcode: If True (default) sets DESCRIPTION_IN_BBCODE=Y
                               so [b]/[list]/etc. render correctly. Set False
                               for HTML.
    """
    base = _require_base()
    fields: Dict[str, Any] = {"TITLE": title}

    if description:
        fields["DESCRIPTION"] = description
        fields["DESCRIPTION_IN_BBCODE"] = "Y" if description_in_bbcode else "N"
    if responsible_id.strip():
        fields["RESPONSIBLE_ID"] = responsible_id.strip()
    if deadline.strip():
        fields["DEADLINE"] = deadline.strip()
    if priority.strip():
        fields["PRIORITY"] = priority.strip()
    if parent_id.strip():
        fields["PARENT_ID"] = parent_id.strip()
    if group_id.strip():
        fields["GROUP_ID"] = group_id.strip()
    if accomplices.strip():
        fields["ACCOMPLICES"] = [
            x.strip() for x in accomplices.split(",") if x.strip()
        ]
    if auditors.strip():
        fields["AUDITORS"] = [
            x.strip() for x in auditors.split(",") if x.strip()
        ]

    return _create_task(base, fields)


@mcp.tool()
def update_task(
    task_id: str,
    fields: Dict[str, Any],
) -> Dict[str, Any]:
    """Update an existing task.

    Args:
        task_id: Numeric task ID to update.
        fields: Dict of fields to update. Common fields:
            TITLE, DESCRIPTION, DEADLINE, STATUS, PRIORITY,
            RESPONSIBLE_ID, GROUP_ID, START_DATE_PLAN, END_DATE_PLAN,
            PARENT_ID, ACCOMPLICES (list), AUDITORS (list).

    Note: Closed tasks (STATUS=5) reject DESCRIPTION/TITLE updates with
    "Нет доступа к редактированию задачи". Use set_description() which
    auto-renews and closes back, or call renew_task() first.

    Правило владельца — до записи: задача с другими участниками или
    отложенная (статус 6) — {"error": {"code": "OWNER_GUARD", …}}.
    """
    return _guarded_write(task_id, _update_task, fields)


# -- Task lifecycle ----------------------------------------------------------


@mcp.tool()
def complete_task(task_id: str) -> Dict[str, Any]:
    """Mark task as completed (STATUS=5). Uses tasks.task.complete endpoint.

    Правило владельца — до записи (чужая или отложенная задача — OWNER_GUARD).
    """
    return _guarded_write(task_id, _complete_task)


@mcp.tool()
def renew_task(task_id: str) -> Dict[str, Any]:
    """Reopen a closed task. Required before editing DESCRIPTION/TITLE
    of a completed task.

    Uses tasks.task.renew endpoint. Правило владельца — до записи
    (чужая или отложенная задача — OWNER_GUARD).
    """
    return _guarded_write(task_id, _renew_task)


@mcp.tool()
def defer_task(task_id: str) -> Dict[str, Any]:
    """Mark task as deferred (STATUS=6). Uses tasks.task.defer endpoint.

    Правило владельца — до записи (чужая или уже отложенная — OWNER_GUARD).
    """
    return _guarded_write(task_id, _defer_task)


@mcp.tool()
def start_task(task_id: str) -> Dict[str, Any]:
    """Move task to IN_PROGRESS (STATUS=3). Uses tasks.task.start endpoint.

    Different from setting STATUS=2 via update_task, which sets PENDING.
    Правило владельца — до записи (чужая или отложенная задача — OWNER_GUARD).
    """
    return _guarded_write(task_id, _start_task)


@mcp.tool()
def pause_task(task_id: str) -> Dict[str, Any]:
    """Pause an in-progress task (back to PENDING).

    Uses tasks.task.pause endpoint. Правило владельца — до записи
    (чужая или отложенная задача — OWNER_GUARD).
    """
    return _guarded_write(task_id, _pause_task)


@mcp.tool()
def delegate_task(task_id: str, user_id: str) -> Dict[str, Any]:
    """Reassign a task to another user. Uses tasks.task.delegate endpoint.

    Args:
        task_id: Task ID.
        user_id: New responsible user ID.

    Правило владельца — до записи (чужая или отложенная задача — OWNER_GUARD).
    """
    return _guarded_write(task_id, _delegate_task, str(user_id).strip())


# -- High-level helpers ------------------------------------------------------


@mcp.tool()
def set_description(
    task_id: str,
    description: str,
    in_bbcode: bool = True,
) -> Dict[str, Any]:
    """Update task description, auto-handling closed tasks.

    If the task is in COMPLETED status (5), this tool will:
        1) renew the task (status → 2 PENDING),
        2) update DESCRIPTION,
        3) re-complete it (status → 5).

    For non-closed tasks just updates DESCRIPTION directly.

    Args:
        task_id: Task ID.
        description: New description text.
        in_bbcode: If True (default) sets DESCRIPTION_IN_BBCODE=Y.

    Returns:
        Dict with `task_id`, `was_closed`, and the final task state.

    Правило владельца — до записи (чужая или отложенная задача — OWNER_GUARD).
    """
    try:
        base, tid, task = _owner_task(task_id)
    except BitrixError as exc:
        return _err_dict(exc)
    status = int(_get_any_field(task, "STATUS") or 0)
    was_closed = status == int(TaskStatus.COMPLETED)

    if was_closed:
        _renew_task(base, tid)

    fields: Dict[str, Any] = {"DESCRIPTION": description}
    if in_bbcode:
        fields["DESCRIPTION_IN_BBCODE"] = "Y"
    else:
        fields["DESCRIPTION_IN_BBCODE"] = "N"

    updated = _update_task(base, tid, fields)

    if was_closed:
        _complete_task(base, tid)
        # Re-fetch final state to reflect re-completion timestamp
        updated = _get_task_full(base, tid)

    return {
        "task_id": tid,
        "was_closed": was_closed,
        "task": updated,
    }


@mcp.tool()
def assign(task_id: str, user_id: str) -> Dict[str, Any]:
    """Set RESPONSIBLE_ID on a task (alias for the common case).

    Use delegate_task if you want Bitrix24 to send the standard
    "task delegated" notification. Правило владельца — до записи
    (чужая или отложенная задача — OWNER_GUARD).
    """
    return _guarded_write(task_id, _update_task, {"RESPONSIBLE_ID": str(user_id).strip()})


def _add_member(role: str, task_id: str, user_id: str) -> Dict[str, Any]:
    """Internal: add a user to ACCOMPLICES or AUDITORS without overwriting.

    Правило владельца — до записи (чужая или отложенная задача — OWNER_GUARD).
    """
    try:
        base, tid, task = _owner_task(task_id)
    except BitrixError as exc:
        return _err_dict(exc)
    uid = str(user_id).strip()
    field_lc = role.lower()  # 'accomplices' or 'auditors'
    field_uc = role.upper()
    current = _get_any_field(task, field_uc) or _get_any_field(task, field_lc) or []
    if not isinstance(current, list):
        current = [current]
    current_str = [str(x) for x in current if x is not None]

    if uid in current_str:
        return {"task_id": tid, "field": field_uc, "added": False, "reason": "already member"}

    current_str.append(uid)
    _update_task(base, tid, {field_uc: current_str})
    return {"task_id": tid, "field": field_uc, "added": True, "members": current_str}


@mcp.tool()
def add_accomplice(task_id: str, user_id: str) -> Dict[str, Any]:
    """Add a co-executor (accomplice) to a task without overwriting existing ones."""
    return _add_member("accomplices", task_id, user_id)


@mcp.tool()
def add_observer(task_id: str, user_id: str) -> Dict[str, Any]:
    """Add an observer (auditor) to a task without overwriting existing ones."""
    return _add_member("auditors", task_id, user_id)


# -- Comments ----------------------------------------------------------------


@mcp.tool()
def list_comments(task_id: str, order: str = "ASC") -> List[Dict[str, Any]]:
    """УСТАРЕЛО: читает ФОРУМ задачи (task.commentitem.getlist), а не её чат.

    Форум в интерфейсе не виден (см. CLAUDE.md): прочитанное здесь ничего не
    говорит о том, что видит человек. Для проверки записи — chat_read.

    Args:
        task_id: Numeric task ID.
        order: 'ASC' (oldest first) or 'DESC' (newest first).
    """
    base = _require_base()
    return _fetch_comments(base, str(task_id).strip(), order=order.upper())


@mcp.tool()
def add_comment(task_id: str, message: str) -> Dict[str, Any]:
    """УСТАРЕЛО: пишет в невидимый ФОРУМ задачи — используйте chat_post.

    Портал показывает чат задачи, а комментарии уходят в форум, которого в
    интерфейсе нет; task.commentitem.add к тому же отвечает успехом и ничего
    не сохраняет (проверено 18.08.2026, см. CLAUDE.md). Правило владельца
    проверяется до записи: задача с другими участниками или отложенная
    (статус 6) — OWNER_GUARD.

    Args:
        task_id: Numeric task ID.
        message: Comment text (plain text or BBCode).
    """
    result = _guarded_write(task_id, _add_task_comment, message)
    return result if isinstance(result, dict) else {"comment_id": result}


# -- Task chat (то, что видит человек) ---------------------------------------


def _chat_transport() -> b24_chat.Transport:
    """JSON-транспорт к порталу: чтение с повтором, запись без (см. b24_transport)."""
    return b24_chat.JsonTransport(_require_base())


@mcp.tool()
def chat_read(task_id: str, limit: int = 20) -> Dict[str, Any]:
    """Прочитать последние сообщения ЧАТА задачи (im.dialog.messages.get).

    Это тот же канал, который видит человек, — единственное подтверждение
    записи (CLAUDE.md). Только чтение.

    Args:
        task_id: Numeric task ID.
        limit: Сколько последних сообщений (1–50, по умолчанию 20).
    """
    try:
        transport = _chat_transport()
        task = b24_chat.get_task(transport, task_id)
        chat_id = b24_chat.task_chat_id(task)
        return b24_chat.chat_read(transport, chat_id, limit=limit)
    except BitrixError as exc:
        return _err_dict(exc)


def _duplicate(found: Any, what: str) -> Dict[str, Any]:
    return {"error": {
        "code": "DUPLICATE",
        "description": (f"{what} уже есть среди последних сообщений чата (сообщение "
                        f"{found.get('id')}) — повторный вызов дал бы дубль. Если нужно "
                        "ещё раз — allow_duplicate=True."),
        "status": None,
    }}


@mcp.tool()
def chat_post(
    task_id: str,
    text: str,
    attach: Optional[Union[Dict[str, Any], List[Any]]] = None,
    dry_run: bool = True,
    allow_duplicate: bool = False,
) -> Dict[str, Any]:
    """Сообщение в ЧАТ задачи (im.message.add). По умолчанию — СУХОЙ ПРОГОН.

    Перед записью спросите владельца; запись — только dry_run=False.
    Отказ, если в задаче есть кто-то кроме 41 (RESPONSIBLE_ID, CREATED_BY,
    ACCOMPLICES, AUDITORS) или она отложена (статус 6); исключений здесь нет
    (задача с другими участниками — только через владельца, см. README,
    «Разрешение владельца»). Проверки: текст
    ≤ 20 000 знаков (длиннее Б24 молча режет), ATTACH < 60 000 в
    сериализованном виде, GRID — DISPLAY ROW/BLOCK/LINE (TABLE не выводится),
    одинаковый у всех элементов блока. После записи — сверка чтением чата.
    Запись не повторяется автоматически (иначе дубли).

    Args:
        task_id: Numeric task ID.
        text: Текст сообщения (BBCode чата: [B] [I] [U] [S] [COLOR] [URL] ...;
              [TABLE] и [LIST] не поддерживаются).
        attach: ATTACH — {"BLOCKS": [...]} или список блоков (MESSAGE, LINK,
                GRID, IMAGE по абсолютному URL, FILE, DELIMITER).
        dry_run: True (по умолчанию) — вернуть, что было бы отправлено.
        allow_duplicate: False (по умолчанию) — не отправлять, если такой же
                         текст уже есть среди последних 20 сообщений чата.
    """
    try:
        transport = _chat_transport()
        task = b24_chat.get_task(transport, task_id)
        plan = b24_chat.chat_post(transport, task, text, attach)  # guard и лимиты — без сети
        if dry_run:
            return plan
        found = None if allow_duplicate else b24_chat.already_in_chat(
            transport, plan["chat_id"], text=text)
        if found:
            return _duplicate(found, "Такое же сообщение")
        return b24_chat.chat_post(transport, task, text, attach, dry_run=False)
    except BitrixError as exc:
        return _err_dict(exc)


@mcp.tool()
def chat_upload(
    task_id: str,
    path: str,
    message: str = "",
    dry_run: bool = True,
    disk_file_id: Optional[int] = None,
    allow_duplicate: bool = False,
) -> Dict[str, Any]:
    """Файл в ЧАТ задачи (im.v2.File.upload). По умолчанию — СУХОЙ ПРОГОН.

    Если портал не знает im.v2.File.upload (ERROR_METHOD_NOT_FOUND) —
    откат на im.disk.folder.get → disk.folder.uploadFile → im.disk.file.commit.
    Те же правила владельца, что у chat_post (исключений нет); файл до
    100 МБ; после записи — сверка чтением чата. Запись не повторяется
    автоматически.

    Args:
        task_id: Numeric task ID.
        path: Путь к локальному файлу.
        message: Подпись к файлу (необязательно).
        dry_run: True (по умолчанию) — вернуть, что было бы отправлено.
        disk_file_id: Продолжить прерванный откат: файл уже на Диске чата
                      (ошибка PARTIAL_UPLOAD назовёт ID) — только прикрепить.
                      Перед этим disk.file.get: имя, размер и папка чата должны
                      совпасть, иначе DISK_FILE_MISMATCH и ничего не уходит.
        allow_duplicate: False (по умолчанию) — не загружать, если файл с таким
                         именем уже есть среди последних 20 сообщений чата.
    """
    try:
        transport = _chat_transport()
        task = b24_chat.get_task(transport, task_id)
        plan = b24_chat.file_upload(transport, task, path, message, disk_file_id=disk_file_id)
        if dry_run:
            return plan
        found = None if allow_duplicate else b24_chat.already_in_chat(
            transport, plan["chat_id"], file_name=plan["file"]["name"])
        if found:
            return _duplicate(found, f"Файл «{plan['file']['name']}»")
        return b24_chat.file_upload(transport, task, path, message, dry_run=False,
                                    disk_file_id=disk_file_id)
    except BitrixError as exc:
        return _err_dict(exc)


# -- Checklist items ---------------------------------------------------------
# Use `get_checklist` first to learn item IDs (e.g. 122/123/124/125 in
# task 154). Then complete/renew/update individual items. The MCP server
# returns Bitrix-shaped dicts (uppercase keys: ID, TITLE, IS_COMPLETE,
# PARENT_ID, ...).


@mcp.tool()
def get_checklist(task_id: str) -> List[Dict[str, Any]]:
    """List all checklist items of a task.

    Args:
        task_id: Numeric task ID.

    Returns:
        Flat list of items. Each item is a dict with at least:
            ID, TITLE, IS_COMPLETE ('Y'|'N'), IS_IMPORTANT ('Y'|'N'),
            PARENT_ID (str|"0" for root), SORT_INDEX.
    """
    base = _require_base()
    try:
        return _checklist_get_list(base, str(task_id).strip())
    except BitrixError as e:
        return [{"error": _err_dict(e).get("error")}]


@mcp.tool()
def complete_checklist_item(task_id: str, item_id: str) -> Dict[str, Any]:
    """Mark a checklist item as completed (IS_COMPLETE='Y').

    Args:
        task_id: Numeric task ID.
        item_id: Numeric item ID (from get_checklist).

    Правило владельца — до записи (чужая или отложенная задача — OWNER_GUARD).
    """
    return _guarded_write(task_id, _checklist_complete, str(item_id).strip())


@mcp.tool()
def renew_checklist_item(task_id: str, item_id: str) -> Dict[str, Any]:
    """Re-open a completed checklist item (IS_COMPLETE='N').

    Правило владельца — до записи (чужая или отложенная задача — OWNER_GUARD).
    """
    return _guarded_write(task_id, _checklist_renew, str(item_id).strip())


@mcp.tool()
def add_checklist_item(
    task_id: str,
    title: str,
    parent_id: str = "0",
    is_important: str = "N",
    is_complete: str = "N",
) -> Dict[str, Any]:
    """Add a new checklist item.

    Args:
        task_id: Numeric task ID.
        title: Item text.
        parent_id: '0' for top-level item, or numeric ID of a parent
                   item for nested items (e.g. sub-bullet under a group).
        is_important: 'Y' or 'N' (default 'N').
        is_complete: 'Y' or 'N' (default 'N'; useful only when seeding
                     pre-completed items, normally leave 'N').

    Правило владельца — до записи (чужая или отложенная задача — OWNER_GUARD).
    """
    fields: Dict[str, Any] = {
        "TITLE": title,
        "PARENT_ID": parent_id,
        "IS_IMPORTANT": is_important,
        "IS_COMPLETE": is_complete,
    }
    return _guarded_write(task_id, _checklist_add, fields)


@mcp.tool()
def update_checklist_item(
    task_id: str,
    item_id: str,
    title: str = "",
    is_complete: str = "",
    is_important: str = "",
    parent_id: str = "",
    sort_index: str = "",
) -> Dict[str, Any]:
    """Update one or more fields of a checklist item.

    Args:
        task_id: Numeric task ID.
        item_id: Numeric item ID.
        title: New text (omit / empty to keep current).
        is_complete: 'Y' or 'N' (omit to keep current). Prefer
                     complete_checklist_item / renew_checklist_item for
                     toggling completion.
        is_important: 'Y' or 'N'.
        parent_id: Move item to a different parent.
        sort_index: New numeric sort index as string.

    Правило владельца — до записи (чужая или отложенная задача — OWNER_GUARD).
    """
    fields: Dict[str, Any] = {}
    if title:
        fields["TITLE"] = title
    if is_complete:
        fields["IS_COMPLETE"] = is_complete
    if is_important:
        fields["IS_IMPORTANT"] = is_important
    if parent_id:
        fields["PARENT_ID"] = parent_id
    if sort_index:
        fields["SORT_INDEX"] = sort_index
    if not fields:
        return {"error": {"code": "NO_FIELDS", "description": "Nothing to update"}}
    return _guarded_write(task_id, _checklist_update, str(item_id).strip(), fields)


@mcp.tool()
def delete_checklist_item(task_id: str, item_id: str) -> Dict[str, Any]:
    """Delete a checklist item from a task.

    Правило владельца — до записи (чужая или отложенная задача — OWNER_GUARD).
    """
    return _guarded_write(task_id, _checklist_delete, str(item_id).strip())


# -- Subtree -----------------------------------------------------------------


@mcp.tool()
def list_child_tasks(parent_id: str) -> List[Dict[str, Any]]:
    """List direct children of a task.

    Returns subtasks with: ID, TITLE, STATUS, DEADLINE, RESPONSIBLE_ID,
    CREATED_BY, GROUP_ID, PARENT_ID.
    """
    base = _require_base()
    return _list_children(base, str(parent_id).strip())


@mcp.tool()
def export_subtree(
    root_id: str,
    include_comments: bool = True,
    max_nodes: int = 200,
) -> Dict[str, Any]:
    """Export a task and its subtree (BFS) as a JSON bundle.

    Args:
        root_id: Root task ID.
        include_comments: Include comments for each task (default: true).
        max_nodes: Safety cap (default: 200).
    """
    base = _require_base()
    rid = str(root_id).strip()
    task_ids = _collect_subtree(base, rid, max_nodes=max_nodes)

    bundle: Dict[str, Any] = {
        "meta": {"root_id": rid, "task_count": len(task_ids)},
        "tasks": {},
    }

    for tid in task_ids:
        task = _get_task_full(base, tid)
        comments: Optional[List[Dict[str, Any]]] = None
        if include_comments:
            comments = _fetch_comments(base, tid, order="ASC")
        bundle["tasks"][tid] = {
            "task": task,
            "comments": comments,
            "children": _list_children(base, tid),
        }

    return bundle


@mcp.tool()
def shift_task_dates(
    root_id: str,
    months: int,
    include_subtree: bool = True,
    post_comment: bool = True,
    comment_text: str = "",
    comment_on: str = "root",
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Shift DEADLINE/START_DATE_PLAN/END_DATE_PLAN by N months.

    Args:
        root_id: Root task ID.
        months: Months to shift (positive = forward, negative = back).
        include_subtree: Also shift children (default: true).
        post_comment: Add a comment per affected task (default: true).
        comment_text: Custom comment, auto-generated if empty.
        comment_on: 'root' | 'all' | 'none' (default: 'root').
        dry_run: Preview only (default: false).

    Правило владельца — до записи, по каждой задаче, которую сдвиг изменит или
    прокомментирует: хоть одна с другими участниками или отложенная (статус 6)
    — OWNER_GUARD для всего сдвига (и в сухом прогоне), ни одной записи.
    """
    base = _require_base()
    try:
        rid = b24_chat.normalize_task_id(root_id)
    except BitrixError as exc:
        return _err_dict(exc)

    if not comment_text.strip():
        direction = "вперёд" if months > 0 else "назад"
        comment_text = f"Даты сдвинуты на {abs(months)} мес. {direction}."

    select = ["ID", "TITLE", "STATUS", "DEADLINE", "START_DATE_PLAN", "END_DATE_PLAN"]

    if include_subtree:
        subtree = _collect_subtree_with_data(base, rid, select)
    else:
        tasks = list(_iter_tasks(base, {"ID": rid}, select, {"ID": "ASC"}))
        subtree = {rid: tasks[0]} if tasks else {}

    ids = sorted(subtree.keys(), key=lambda s: int(s) if s.isdigit() else s)

    updates: List[tuple] = []
    comment_targets: List[tuple] = []

    for tid in ids:
        t = subtree[tid]
        title = str(_get_any_field(t, "TITLE") or "")
        changed: Dict[str, str] = {}

        for f in DATE_FIELDS:
            raw = _get_any_field(t, f)
            dt = _parse_dt(raw)
            if dt is None:
                continue
            shifted = _add_months(dt, months)
            new_raw = shifted.isoformat()
            if new_raw != str(raw):
                changed[f] = new_raw

        if post_comment and comment_on != "none":
            should = comment_on == "all" or (comment_on == "root" and tid == rid)
            if should:
                comment_targets.append((tid, title))

        if changed:
            updates.append((tid, changed, title))

    refused = _refused_targets(base, [tid for tid, _, _ in updates]
                               + [tid for tid, _ in comment_targets])
    if refused:
        return {"error": {
            "code": "OWNER_GUARD",
            "description": ("Сдвиг не выполнен, ни одной записи: " + " ".join(refused)
                            + " Сдвиньте задачи по одной (include_subtree=False) или "
                            "спросите владельца."),
            "status": None,
        }, "root_id": rid, "dry_run": dry_run}

    result: Dict[str, Any] = {
        "root_id": rid,
        "subtree_size": len(ids),
        "tasks_with_changes": len(updates),
        "dry_run": dry_run,
        "changes": [],
        "comments_planned": len(comment_targets),
    }

    if dry_run:
        for tid, fields, title in updates:
            result["changes"].append(
                {"task_id": tid, "title": title, "fields": fields}
            )
        return result

    ok = 0
    failed = 0
    for tid, fields, title in updates:
        try:
            _update_task(base, tid, fields)
            ok += 1
            result["changes"].append(
                {"task_id": tid, "title": title, "fields": fields, "status": "ok"}
            )
        except Exception as e:
            failed += 1
            err = _err_dict(e).get("error", {})
            result["changes"].append(
                {
                    "task_id": tid,
                    "title": title,
                    "fields": fields,
                    "status": "error",
                    "error": err,
                }
            )

    comments_ok = 0
    for tid, title in comment_targets:
        try:
            _add_task_comment(base, tid, comment_text)
            comments_ok += 1
        except Exception as e:
            print(f"Comment failed for {tid}: {e}", file=sys.stderr)

    result["updates_ok"] = ok
    result["updates_failed"] = failed
    result["comments_ok"] = comments_ok
    return result


def _refused_targets(base: str, task_ids: List[str]) -> List[str]:
    """Отказы правила владельца по задачам, куда сдвиг будет писать (только чтение)."""
    refused: List[str] = []
    for tid in dict.fromkeys(task_ids):
        try:
            b24_chat.owner_only_guard(_get_task_full(base, tid))
        except BitrixError as exc:
            refused.append(redact_webhook(exc.description, _BASE))
    return refused


# -- Search ------------------------------------------------------------------


@mcp.tool()
def find_user(full_name: str) -> Dict[str, Any]:
    """Find user ID by 'Имя Фамилия' format.

    Returns {"full_name": ..., "user_id": "<id>" | null}.
    """
    base = _require_base()
    user_id = _find_user_id_by_full_name(base, full_name.strip())
    return {"full_name": full_name, "user_id": user_id}


@mcp.tool()
def find_workgroup(name: str) -> Dict[str, Any]:
    """Find workgroup (project) ID by exact name.

    Returns {"name": ..., "group_id": "<id>" | null}.
    """
    base = _require_base()
    group_id = _find_workgroup_id_by_name(base, name.strip())
    return {"name": name, "group_id": group_id}


# -- Entry point -------------------------------------------------------------

if __name__ == "__main__":
    mcp.run(transport="stdio")

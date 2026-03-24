#!/usr/bin/env python3
"""Bitrix24 Task Management MCP Server.

Exposes Bitrix24 task operations as MCP tools for use with
Claude Code, Claude Desktop, or any MCP-compatible client.

Requires: B24_WEBHOOK_BASE environment variable (or .env file).
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, List, Optional

from mcp.server.fastmcp import FastMCP

# -- Import existing Bitrix24 helpers ----------------------------------------
from b24_tasks import (
    _create_task,
    _find_user_id_by_full_name,
    _find_workgroup_id_by_name,
    _get_any_field,
    _get_profile_id,
    _get_task_full,
    _iter_tasks,
    _load_dotenv_if_present,
    _normalize_base,
    _update_task,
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


def _require_base() -> str:
    if not _BASE:
        raise RuntimeError(
            "B24_WEBHOOK_BASE environment variable is not set or invalid. "
            "Please configure it before using Bitrix24 tools."
        )
    return _BASE


# -- MCP Tools ---------------------------------------------------------------


@mcp.tool()
def get_profile() -> str:
    """Get the current Bitrix24 user profile (ID) associated with the webhook.

    Use this to discover your own user ID for filtering tasks.
    """
    base = _require_base()
    user_id = _get_profile_id(base)
    return json.dumps({"user_id": user_id}, ensure_ascii=False)


@mcp.tool()
def list_tasks(
    filter_field: str = "RESPONSIBLE_ID",
    filter_value: str = "",
    fields: str = "ID,TITLE,STATUS,DEADLINE",
    order_field: str = "ID",
    order_direction: str = "desc",
    limit: int = 50,
) -> str:
    """List Bitrix24 tasks with filtering and field selection.

    Args:
        filter_field: Field to filter by (e.g. RESPONSIBLE_ID, CREATED_BY,
                      GROUP_ID, STATUS, PARENT_ID).
        filter_value: Value for the filter. If empty and filter_field is
                      RESPONSIBLE_ID or CREATED_BY, auto-detects current user.
        fields: Comma-separated fields to retrieve. Common: ID, TITLE, STATUS,
                PRIORITY, DEADLINE, RESPONSIBLE_ID, CREATED_BY, GROUP_ID,
                PARENT_ID, DESCRIPTION, START_DATE_PLAN, END_DATE_PLAN.
        order_field: Field to sort by (default: ID).
        order_direction: 'asc' or 'desc' (default: desc).
        limit: Max tasks to return (default: 50, max: 500).
    """
    base = _require_base()

    if not filter_value.strip():
        if filter_field.upper() in ("RESPONSIBLE_ID", "CREATED_BY"):
            filter_value = _get_profile_id(base)
        else:
            raise ValueError(
                f"filter_value is required when filter_field is '{filter_field}'"
            )

    select = [f.strip() for f in fields.split(",") if f.strip()]
    filter_ = {filter_field.upper(): filter_value}
    order = {order_field.upper(): order_direction.lower()}

    tasks: List[Dict[str, Any]] = []
    for t in _iter_tasks(base, filter_, select, order):
        tasks.append(t)
        if len(tasks) >= min(limit, 500):
            break

    return json.dumps(tasks, ensure_ascii=False, indent=2)


@mcp.tool()
def get_task(task_id: str) -> str:
    """Get full details of a single Bitrix24 task by its ID.

    Args:
        task_id: The numeric task ID (e.g. '781', '1289').
    """
    base = _require_base()
    task = _get_task_full(base, task_id.strip())
    return json.dumps(task, ensure_ascii=False, indent=2)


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
) -> str:
    """Create a new task in Bitrix24.

    Args:
        title: Task title (required).
        description: Task description (HTML/BBCode supported).
        responsible_id: User ID of the assignee. Defaults to webhook owner.
        deadline: Deadline in ISO format (e.g. '2026-03-15').
        priority: '0' (low), '1' (normal), '2' (high).
        parent_id: Parent task ID (to create a subtask).
        group_id: Workgroup/project ID.
        accomplices: Comma-separated user IDs of co-executors.
        auditors: Comma-separated user IDs of observers.
    """
    base = _require_base()
    task_fields: Dict[str, Any] = {"TITLE": title}

    if description:
        task_fields["DESCRIPTION"] = description
    if responsible_id.strip():
        task_fields["RESPONSIBLE_ID"] = responsible_id.strip()
    if deadline.strip():
        task_fields["DEADLINE"] = deadline.strip()
    if priority.strip():
        task_fields["PRIORITY"] = priority.strip()
    if parent_id.strip():
        task_fields["PARENT_ID"] = parent_id.strip()
    if group_id.strip():
        task_fields["GROUP_ID"] = group_id.strip()
    if accomplices.strip():
        task_fields["ACCOMPLICES"] = [
            x.strip() for x in accomplices.split(",") if x.strip()
        ]
    if auditors.strip():
        task_fields["AUDITORS"] = [
            x.strip() for x in auditors.split(",") if x.strip()
        ]

    result = _create_task(base, task_fields)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
def update_task(task_id: str, fields_json: str) -> str:
    """Update an existing Bitrix24 task.

    Args:
        task_id: The numeric task ID to update.
        fields_json: JSON object with fields to update.
                     Example: {"DEADLINE": "2026-04-01", "PRIORITY": "2"}
                     Common fields: TITLE, DESCRIPTION, DEADLINE, STATUS,
                     PRIORITY, RESPONSIBLE_ID, GROUP_ID, START_DATE_PLAN,
                     END_DATE_PLAN, PARENT_ID.
    """
    base = _require_base()
    task_fields = json.loads(fields_json)
    result = _update_task(base, task_id.strip(), task_fields)
    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
def list_comments(task_id: str, order: str = "ASC") -> str:
    """Get all comments on a Bitrix24 task.

    Args:
        task_id: The numeric task ID.
        order: 'ASC' (oldest first) or 'DESC' (newest first).
    """
    base = _require_base()
    comments = _fetch_comments(base, task_id.strip(), order=order.upper())
    return json.dumps(comments, ensure_ascii=False, indent=2)


@mcp.tool()
def add_comment(task_id: str, message: str) -> str:
    """Add a comment to a Bitrix24 task.

    Args:
        task_id: The numeric task ID.
        message: Comment text (plain text or BBCode).
    """
    base = _require_base()
    comment_id = _add_task_comment(base, task_id.strip(), message)
    return json.dumps({"comment_id": comment_id}, ensure_ascii=False)


@mcp.tool()
def list_child_tasks(parent_id: str) -> str:
    """List direct child tasks (subtasks) of a given parent task.

    Args:
        parent_id: The numeric parent task ID.

    Returns subtasks with fields: ID, TITLE, STATUS, DEADLINE,
    RESPONSIBLE_ID, CREATED_BY, GROUP_ID, PARENT_ID.
    """
    base = _require_base()
    children = _list_children(base, parent_id.strip())
    return json.dumps(children, ensure_ascii=False, indent=2)


@mcp.tool()
def export_subtree(
    root_id: str,
    include_comments: bool = True,
    max_nodes: int = 200,
) -> str:
    """Export a task and its entire subtree (BFS) with optional comments.

    Args:
        root_id: The root task ID to start from.
        include_comments: Include comments for each task (default: true).
        max_nodes: Safety limit for subtree size (default: 200).

    Returns a JSON bundle with meta, and tasks keyed by ID
    (each with 'task', 'comments', 'children').
    """
    base = _require_base()
    task_ids = _collect_subtree(base, root_id.strip(), max_nodes=max_nodes)

    bundle: Dict[str, Any] = {
        "meta": {
            "root_id": root_id,
            "task_count": len(task_ids),
        },
        "tasks": {},
    }

    for tid in task_ids:
        task = _get_task_full(base, tid)
        comments: Optional[List[Dict[str, Any]]] = None
        if include_comments:
            comments = _fetch_comments(base, tid, order="ASC")
        children = _list_children(base, tid)
        bundle["tasks"][tid] = {
            "task": task,
            "comments": comments,
            "children": children,
        }

    return json.dumps(bundle, ensure_ascii=False, indent=2)


@mcp.tool()
def shift_task_dates(
    root_id: str,
    months: int,
    include_subtree: bool = True,
    post_comment: bool = True,
    comment_text: str = "",
    comment_on: str = "root",
    dry_run: bool = False,
) -> str:
    """Shift date fields (DEADLINE, START_DATE_PLAN, END_DATE_PLAN)
    forward or backward by N months for a task and optionally its subtree.

    Args:
        root_id: The task ID (and root of subtree if include_subtree).
        months: Months to shift. Positive = forward, negative = backward.
        include_subtree: Also shift all subtasks recursively (default: true).
        post_comment: Add a comment documenting the shift (default: true).
        comment_text: Custom comment text. If empty, auto-generated.
        comment_on: Where to comment: 'root', 'all', or 'none'.
        dry_run: Preview changes without applying (default: false).
    """
    base = _require_base()
    root_id = root_id.strip()

    if not comment_text.strip():
        direction = "вперёд" if months > 0 else "назад"
        comment_text = f"Даты сдвинуты на {abs(months)} мес. {direction}."

    select = ["ID", "TITLE", "STATUS", "DEADLINE", "START_DATE_PLAN", "END_DATE_PLAN"]

    if include_subtree:
        subtree = _collect_subtree_with_data(base, root_id, select)
    else:
        tasks = list(_iter_tasks(base, {"ID": root_id}, select, {"ID": "ASC"}))
        subtree: Dict[str, Dict[str, Any]] = {}
        if tasks:
            subtree[root_id] = tasks[0]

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
            should = comment_on == "all" or (comment_on == "root" and tid == root_id)
            if should:
                comment_targets.append((tid, title))

        if changed:
            updates.append((tid, changed, title))

    result: Dict[str, Any] = {
        "root_id": root_id,
        "subtree_size": len(ids),
        "tasks_with_changes": len(updates),
        "dry_run": dry_run,
        "changes": [],
        "comments_planned": len(comment_targets),
    }

    if dry_run:
        for tid, fields, title in updates:
            result["changes"].append({
                "task_id": tid,
                "title": title,
                "fields": fields,
            })
        return json.dumps(result, ensure_ascii=False, indent=2)

    # Apply updates
    ok = 0
    failed = 0
    for tid, fields, title in updates:
        try:
            _update_task(base, tid, fields)
            ok += 1
            result["changes"].append({
                "task_id": tid, "title": title,
                "fields": fields, "status": "ok",
            })
        except Exception as e:
            failed += 1
            result["changes"].append({
                "task_id": tid, "title": title,
                "fields": fields, "status": "error", "error": str(e),
            })

    # Post comments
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

    return json.dumps(result, ensure_ascii=False, indent=2)


@mcp.tool()
def find_user(full_name: str) -> str:
    """Find a Bitrix24 user ID by full name.

    Args:
        full_name: 'FirstName LastName' format (e.g. 'Александр Минаев').

    Returns user_id if found, null otherwise.
    """
    base = _require_base()
    user_id = _find_user_id_by_full_name(base, full_name.strip())
    return json.dumps(
        {"full_name": full_name, "user_id": user_id},
        ensure_ascii=False,
    )


@mcp.tool()
def find_workgroup(name: str) -> str:
    """Find a Bitrix24 workgroup (project) ID by its exact name.

    Args:
        name: Exact workgroup name (e.g. 'Пульт').

    Returns group_id if found, null otherwise.
    """
    base = _require_base()
    group_id = _find_workgroup_id_by_name(base, name.strip())
    return json.dumps(
        {"name": name, "group_id": group_id},
        ensure_ascii=False,
    )


# -- Entry point -------------------------------------------------------------

if __name__ == "__main__":
    mcp.run(transport="stdio")

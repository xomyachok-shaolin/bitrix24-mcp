#!/usr/bin/env python3
import argparse
from calendar import monthrange
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from b24_tasks import (
    _get_any_field,
    _http_call_json,
    _iter_tasks,
    _load_dotenv_if_present,
    _normalize_base,
    _update_task,
)

# We intentionally do NOT shift DATE_START: it is an actual start date.
DATE_FIELDS = ["DEADLINE", "START_DATE_PLAN", "END_DATE_PLAN"]


def _add_months(dt: datetime, months: int) -> datetime:
    if months == 0:
        return dt
    y = dt.year
    m0 = dt.month - 1 + months
    y += m0 // 12
    m = (m0 % 12) + 1
    d = min(dt.day, monthrange(y, m)[1])
    return dt.replace(year=y, month=m, day=d)


def _parse_dt(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    value = value.strip()
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _add_task_comment(base: str, task_id: str, message: str) -> int:
    """Add a comment to a task feed.

    We use `task.commentitem.add` because editing DESCRIPTION/DEADLINE may be locked,
    while commenting is often allowed for participants.
    """
    url = f"{base}/task.commentitem.add.json"
    # Запись — без автоповтора: потерянный ответ + повтор = дубль комментария.
    parsed = _http_call_json(
        url, {"TASKID": task_id, "FIELDS": {"POST_MESSAGE": message}}, retries=0
    )
    result = parsed.get("result")
    try:
        return int(result)
    except (TypeError, ValueError):
        raise RuntimeError(f"Unexpected comment add result: {result}")


@dataclass
class RunStats:
    total_tasks: int = 0
    tasks_with_changes: int = 0
    fields_changed: int = 0
    updates_ok: int = 0
    updates_failed: int = 0
    comments_ok: int = 0
    comments_failed: int = 0
    date_parse_failures: int = 0


def _list_children(base: str, parent_id: str, select: List[str]) -> List[Dict[str, Any]]:
    # tasks.task.list filter field for hierarchy: PARENT_ID
    # Keep select minimal to reduce payload.
    return list(
        _iter_tasks(
            base,
            filter_={"PARENT_ID": parent_id},
            select=select,
            order={"ID": "ASC"},
        )
    )


def _collect_subtree(base: str, root_id: str, select: List[str]) -> Dict[str, Dict[str, Any]]:
    by_id: Dict[str, Dict[str, Any]] = {}
    q: List[str] = [root_id]
    seen: Set[str] = set()

    while q:
        cur = q.pop(0)
        if cur in seen:
            continue
        seen.add(cur)

        # We don't have a dedicated get-by-id in this script; the update only needs date fields.
        # For root we may need DESCRIPTION, so we fetch it via list with filter ID.
        if cur not in by_id:
            items = list(
                _iter_tasks(
                    base,
                    filter_={"ID": cur},
                    select=select,
                    order={"ID": "ASC"},
                )
            )
            if items:
                by_id[cur] = items[0]

        children = _list_children(base, cur, select)
        for ch in children:
            tid = _get_any_field(ch, "ID")
            if tid is None:
                continue
            tid_s = str(tid)
            by_id.setdefault(tid_s, ch)
            q.append(tid_s)

    return by_id


def main() -> int:
    _load_dotenv_if_present()

    ap = argparse.ArgumentParser(description="Shift Bitrix24 task subtree forward by N months")
    ap.add_argument(
        "--webhook-base",
        default="",
        help="Incoming webhook base URL (or set B24_WEBHOOK_BASE in .env)",
    )
    ap.add_argument("--root-id", default="119", help="Root task ID (default: 119)")
    ap.add_argument("--months", type=int, default=2, help="Months to shift forward (default: 2)")
    ap.add_argument(
        "--comment",
        default="Перенесено на 2 месяца вперед. Подзадачи будут скорректированы в течение недели.",
        help="Comment to append",
    )
    ap.add_argument(
        "--ensure-allow-change-deadline",
        action="store_true",
        help="Try to set ALLOW_CHANGE_DEADLINE=Y on the root task before shifting (useful with admin webhook)",
    )
    ap.add_argument(
        "--comment-on",
        choices=["root", "all", "none"],
        default="root",
        help="Where to append the comment (default: root)",
    )
    ap.add_argument("--dry-run", action="store_true", help="Only show what would change")
    args = ap.parse_args()

    webhook = (args.webhook_base or "").strip()
    if not webhook:
        import os

        webhook = (os.environ.get("B24_WEBHOOK_BASE") or "").strip()

    base = _normalize_base(webhook)

    root_id = args.root_id.strip()
    months = args.months

    if args.ensure_allow_change_deadline and not args.dry_run:
        try:
            _update_task(base, root_id, {"ALLOW_CHANGE_DEADLINE": "Y"})
            print(f"Root {root_id}: ALLOW_CHANGE_DEADLINE set to Y")
        except Exception as e:
            print(f"WARN: cannot set ALLOW_CHANGE_DEADLINE on root {root_id}: {e}")

    select = ["ID", "TITLE", "STATUS", "DEADLINE", "START_DATE_PLAN", "END_DATE_PLAN", "DESCRIPTION"]

    subtree = _collect_subtree(base, root_id, select)
    ids = sorted(subtree.keys(), key=lambda s: int(s) if s.isdigit() else s)

    if root_id not in subtree:
        raise SystemExit(f"Root task id={root_id} not found (API returned nothing for filter ID)")

    stats = RunStats(total_tasks=len(ids))

    # Compute updates
    updates: List[Tuple[str, Dict[str, Any], str]] = []  # (id, fields, title)
    comment_targets: List[Tuple[str, str]] = []  # (id, title)

    for tid in ids:
        t = subtree[tid]
        title = str(_get_any_field(t, "TITLE") or "")
        changed_fields: Dict[str, Any] = {}

        for f in DATE_FIELDS:
            raw = _get_any_field(t, f)
            dt = _parse_dt(raw)
            if raw is not None and (dt is None) and str(raw).strip():
                stats.date_parse_failures += 1
            if dt is None:
                continue
            shifted = _add_months(dt, months)
            new_raw = shifted.isoformat()
            if new_raw != str(raw):
                changed_fields[f] = new_raw

        if args.comment_on != "none":
            should = args.comment_on == "all" or (args.comment_on == "root" and tid == root_id)
            if should:
                comment_targets.append((tid, title))

        if changed_fields:
            stats.tasks_with_changes += 1
            stats.fields_changed += len(changed_fields)
            updates.append((tid, changed_fields, title))

    if args.dry_run:
        print(f"Dry run: root={root_id}, subtree_size={len(ids)}")
        print(f"Tasks with changes: {stats.tasks_with_changes}")
        print(f"Fields changed: {stats.fields_changed}")
        if stats.date_parse_failures:
            print(f"Date parse failures: {stats.date_parse_failures}")
        if comment_targets:
            print(f"Would add comments: {len(comment_targets)}")
        # Show a short preview
        for tid, fields, title in updates[:20]:
            keys = ",".join(fields.keys())
            print(f"- {tid}: {title} -> {keys}")
        if len(updates) > 20:
            print(f"... and {len(updates) - 20} more")
        return 0

    # Apply updates
    for tid, fields, title in updates:
        try:
            _update_task(base, tid, fields)
            stats.updates_ok += 1
        except Exception as e:
            stats.updates_failed += 1
            print(f"ERROR updating {tid} ({title}): {e}")

    for tid, title in comment_targets:
        try:
            _add_task_comment(base, tid, args.comment)
            stats.comments_ok += 1
        except Exception as e:
            stats.comments_failed += 1
            print(f"ERROR commenting {tid} ({title}): {e}")

    print(f"OK: root={root_id}, subtree_size={len(ids)}")
    print(f"Updated: {stats.updates_ok}, failed: {stats.updates_failed}")
    if comment_targets:
        print(f"Comments: {stats.comments_ok}, failed: {stats.comments_failed}")
    print(f"Fields changed: {stats.fields_changed}")
    if stats.date_parse_failures:
        print(f"Date parse failures: {stats.date_parse_failures}")

    return 0 if (stats.updates_failed == 0 and stats.comments_failed == 0) else 3


if __name__ == "__main__":
    raise SystemExit(main())

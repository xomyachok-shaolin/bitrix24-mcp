#!/usr/bin/env python3
"""Export a Bitrix24 task (and optionally its subtree + comments) into a local JSON bundle.

This repo already contains helpers for Bitrix24 incoming webhooks; this script builds on them
to make offline analysis easier when an existing JSON export is incomplete.

Examples:
  /path/to/.venv/bin/python export_task_bundle.py --task-id 781
  /path/to/.venv/bin/python export_task_bundle.py --task-id 781 --recursive --out alga_pro_781.json

Env:
  B24_WEBHOOK_BASE  Incoming webhook base URL.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from typing import Any, Dict, List, Optional

from b24_tasks import (
    _extract_tasks_and_next,
    _get_task_full,
    _http_call_json,
    _iter_tasks,
    _load_dotenv_if_present,
    _normalize_base,
)


def _fetch_comments(base: str, task_id: str, order: str = "ASC") -> List[Dict[str, Any]]:
    """Fetch task comments via task.commentitem.getlist.

    Returns a list with fields like: ID, AUTHOR_NAME, POST_DATE, POST_MESSAGE.
    """
    url = f"{base}/task.commentitem.getlist.json"
    parsed = _http_call_json(
        url,
        {
            "TASKID": task_id,
            "arOrder": {"ID": order},
            "arFilter": {},
        },
    )
    result = parsed.get("result")
    if isinstance(result, list):
        return [c for c in result if isinstance(c, dict)]
    return []


def _list_children(base: str, parent_id: str) -> List[Dict[str, Any]]:
    select = [
        "ID",
        "TITLE",
        "STATUS",
        "DEADLINE",
        "RESPONSIBLE_ID",
        "CREATED_BY",
        "GROUP_ID",
        "PARENT_ID",
    ]
    return list(_iter_tasks(base, filter_={"PARENT_ID": parent_id}, select=select, order={"ID": "ASC"}))


def _collect_subtree(base: str, root_id: str, max_nodes: int = 2000) -> List[str]:
    """Collect IDs in a task subtree (BFS), capped to avoid accidental huge exports."""
    q: List[str] = [root_id]
    out: List[str] = []
    seen = set()

    while q:
        cur = q.pop(0)
        if cur in seen:
            continue
        seen.add(cur)
        out.append(cur)
        if len(out) >= max_nodes:
            break

        for ch in _list_children(base, cur):
            cid = ch.get("id") or ch.get("ID")
            if cid is None:
                continue
            q.append(str(cid))

    return out


def _redact_ips(text: str) -> str:
    # Conservative redaction for public reports; keeps local bundle safer.
    ip_re = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
    return ip_re.sub("<IP_REDACTED>", text)


def main() -> int:
    _load_dotenv_if_present()

    ap = argparse.ArgumentParser(description="Export Bitrix24 task + comments into JSON")
    ap.add_argument(
        "--webhook-base",
        default=os.environ.get("B24_WEBHOOK_BASE", ""),
        help="Incoming webhook base URL (or set B24_WEBHOOK_BASE in .env)",
    )
    ap.add_argument("--task-id", action="append", default=[], help="Task ID to export (repeatable)")
    ap.add_argument("--recursive", action="store_true", help="Also export the full subtree under each task")
    ap.add_argument(
        "--max-nodes",
        type=int,
        default=2000,
        help="Safety cap for recursive exports (default: 2000)",
    )
    ap.add_argument("--with-comments", action="store_true", default=True, help="Include comments (default: on)")
    ap.add_argument(
        "--redact",
        action="store_true",
        help="Redact IPv4 addresses in comment text (useful for sharing the bundle)",
    )
    ap.add_argument(
        "--out",
        default="",
        help="Output JSON file path. If omitted and one task-id is given, uses task_<ID>_bundle.json",
    )

    args = ap.parse_args()

    if not args.task_id:
        ap.error("--task-id is required")

    base = _normalize_base(args.webhook_base)

    task_ids: List[str] = [str(x).strip() for x in args.task_id if str(x).strip()]
    if not task_ids:
        ap.error("--task-id is required")

    # Expand to subtree IDs if requested
    export_ids: List[str] = []
    if args.recursive:
        for tid in task_ids:
            export_ids.extend(_collect_subtree(base, tid, max_nodes=args.max_nodes))
        # Keep stable & unique
        export_ids = list(dict.fromkeys(export_ids))
    else:
        export_ids = task_ids

    bundle: Dict[str, Any] = {
        "meta": {
            "requestedTaskIds": task_ids,
            "exportedTaskIds": export_ids,
            "recursive": bool(args.recursive),
        },
        "tasks": {},
    }

    for tid in export_ids:
        task = _get_task_full(base, tid)

        comments: Optional[List[Dict[str, Any]]] = None
        if args.with_comments:
            comments = _fetch_comments(base, tid, order="ASC")
            if args.redact and comments:
                for c in comments:
                    if "POST_MESSAGE" in c and isinstance(c["POST_MESSAGE"], str):
                        c["POST_MESSAGE"] = _redact_ips(c["POST_MESSAGE"])
                    if "POST_MESSAGE_HTML" in c and isinstance(c["POST_MESSAGE_HTML"], str):
                        c["POST_MESSAGE_HTML"] = _redact_ips(c["POST_MESSAGE_HTML"])

        bundle["tasks"][tid] = {
            "task": task,
            "comments": comments,
            "children": _list_children(base, tid),
        }

    out_path = (args.out or "").strip()
    if not out_path:
        if len(task_ids) == 1:
            out_path = f"task_{task_ids[0]}_bundle.json"
        else:
            out_path = "tasks_bundle.json"

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(bundle, f, ensure_ascii=False, indent=2)

    print(out_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

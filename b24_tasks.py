#!/usr/bin/env python3
import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.error
import urllib.request
from typing import Any, Dict, Iterable, List, Optional, Tuple

# Запись в Б24 не повторяем автоматически: ответ мог потеряться уже после того,
# как портал всё сделал, и повтор даст дубль (задача, пункт чек-листа, коммент).
_WRITE_RETRIES = 0

# Входящий вебхук: https://<портал>/rest/<user_id>/<токен>/ — токен и есть секрет.
_WEBHOOK_TOKEN_RE = re.compile(r"(/rest/\d+/)[^/\s\"'<>?#]+")


def redact_webhook(text: object, *secrets: str) -> str:
    """Вырезать токен вебхука из текста (для сообщений об ошибках и логов).

    Заменяет сегмент после /rest/<id>/ и любые явно переданные секреты на ***.
    """
    out = str(text)
    for secret in secrets:
        if secret:
            out = out.replace(secret, "***")
    return _WEBHOOK_TOKEN_RE.sub(r"\1***", out)


class BitrixError(RuntimeError):
    """Structured Bitrix24 API error.

    Attributes:
        code: Error code from Bitrix (e.g. 'ACCESS_DENIED', 'ERROR_CORE').
        description: Human-readable description (error_description).
        status: HTTP status if available.
    """

    def __init__(
        self,
        code: str,
        description: str = "",
        status: Optional[int] = None,
    ):
        self.code = code
        self.description = description
        self.status = status
        msg = f"{code}: {description}" if description else code
        if status is not None:
            msg = f"[{status}] {msg}"
        super().__init__(msg)


def _err(msg: str) -> None:
    print(msg, file=sys.stderr)


def _load_dotenv_if_present(path: str = ".env") -> None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except FileNotFoundError:
        return

    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if not key:
            continue
        os.environ.setdefault(key, value)


def _normalize_base(url: str) -> str:
    url = url.strip()
    if not url:
        raise ValueError("Empty webhook base URL")
    # Accept either full method URL or the base without method.
    # Example base: https://example.bitrix24.ru/rest/41/<token>
    url = url.rstrip("/")
    if url.endswith(".json"):
        # e.g. .../profile.json or .../tasks.task.list.json
        url = url[: url.rfind("/")]
    return url


def _http_call_json(
    url: str,
    data: Optional[Dict[str, Any]] = None,
    timeout: int = 120,
    retries: int = 3,
    retry_backoff_s: float = 1.0,
) -> Dict[str, Any]:
    try:
        if data is None:
            req = urllib.request.Request(url, method="GET")
        else:
            encoded = urllib.parse.urlencode(_flatten_params(data)).encode("utf-8")
            req = urllib.request.Request(url, data=encoded, method="POST")
            req.add_header("Content-Type", "application/x-www-form-urlencoded")
    except ValueError as e:
        # «unknown url type: '<полный адрес с токеном>'» — токен вырезаем
        raise ValueError(redact_webhook(e)) from None

    last_err: Optional[BaseException] = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", errors="replace")
            last_err = None
            break
        except urllib.error.HTTPError as e:
            # Bitrix often returns JSON body even for 4xx
            try:
                body = e.read().decode("utf-8", errors="replace")
            except Exception:
                raise
            last_err = None
            break
        except (urllib.error.URLError, TimeoutError) as e:
            last_err = e
            if attempt >= retries:
                raise
            time.sleep(retry_backoff_s * (2**attempt))

    if last_err is not None:
        raise last_err

    try:
        parsed: Dict[str, Any] = json.loads(body)
    except json.JSONDecodeError:
        # В url — токен вебхука: в текст ошибки он попадать не должен.
        raise RuntimeError(
            f"Non-JSON response from {redact_webhook(url)}: {redact_webhook(body[:300])}"
        ) from None

    # Bitrix24 style: {"result":..., "error":..., "error_description":...}
    if "error" in parsed and parsed["error"]:
        raise BitrixError(
            code=str(parsed.get("error") or ""),
            description=str(parsed.get("error_description") or ""),
        )

    return parsed


def _flatten_params(data: Dict[str, Any]) -> List[Tuple[str, str]]:
    items: List[Tuple[str, str]] = []

    def add(prefix: str, value: Any) -> None:
        if value is None:
            return
        if isinstance(value, dict):
            for k, v in value.items():
                add(f"{prefix}[{k}]", v)
        elif isinstance(value, (list, tuple)):
            for i, v in enumerate(value):
                add(f"{prefix}[{i}]", v)
        else:
            items.append((prefix, str(value)))

    for k, v in data.items():
        add(k, v)
    return items


def _get_profile_id(base: str) -> str:
    url = f"{base}/profile.json"
    parsed = _http_call_json(url)
    result = parsed.get("result") or {}
    # Observed fields: ID (string)
    user_id = result.get("ID") or result.get("Id") or result.get("id")
    if not user_id:
        raise RuntimeError(f"Cannot find user ID in profile response: keys={list(result.keys())}")
    return str(user_id)


def _extract_tasks_and_next(parsed: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Optional[int]]:
    # Different Bitrix endpoints vary slightly; support common shapes.
    result = parsed.get("result")

    tasks: List[Dict[str, Any]] = []
    next_start: Optional[int] = None

    if isinstance(result, dict):
        maybe_tasks = result.get("tasks")
        if isinstance(maybe_tasks, list):
            tasks = [t for t in maybe_tasks if isinstance(t, dict)]
        # pagination
        if result.get("next") is not None:
            try:
                next_start = int(result.get("next"))
            except (TypeError, ValueError):
                next_start = None

    elif isinstance(result, list):
        tasks = [t for t in result if isinstance(t, dict)]

    # Some responses include top-level "next"
    if next_start is None and parsed.get("next") is not None:
        try:
            next_start = int(parsed.get("next"))
        except (TypeError, ValueError):
            next_start = None

    return tasks, next_start


def _iter_tasks(base: str, filter_: Dict[str, Any], select: List[str], order: Dict[str, str]) -> Iterable[Dict[str, Any]]:
    start: Optional[int] = 0
    while True:
        payload: Dict[str, Any] = {
            "filter": filter_,
            "select": select,
            "order": order,
        }
        if start is not None:
            payload["start"] = start

        url = f"{base}/tasks.task.list.json"
        parsed = _http_call_json(url, payload)
        tasks, next_start = _extract_tasks_and_next(parsed)
        for t in tasks:
            yield t
        if next_start is None:
            break
        start = next_start


def _get_task_full(base: str, task_id: str) -> Dict[str, Any]:
    url = f"{base}/tasks.task.get.json"
    parsed = _http_call_json(url, {"taskId": task_id})
    result = parsed.get("result")
    if isinstance(result, dict):
        maybe_task = result.get("task")
        if isinstance(maybe_task, dict):
            return maybe_task
        # Some variants may return the task object directly
        if "id" in result or "ID" in result:
            return result
    raise RuntimeError(f"Unexpected tasks.task.get response for taskId={task_id}")


def _create_task(base: str, fields: Dict[str, Any]) -> Dict[str, Any]:
    """Create a new task using tasks.task.add method."""
    url = f"{base}/tasks.task.add.json"
    parsed = _http_call_json(url, {"fields": fields}, retries=_WRITE_RETRIES)
    result = parsed.get("result")
    if isinstance(result, dict):
        maybe_task = result.get("task")
        if isinstance(maybe_task, dict):
            return maybe_task
        if "id" in result or "ID" in result:
            return result
    raise RuntimeError(f"Unexpected tasks.task.add response: {result}")


def _update_task(base: str, task_id: str, fields: Dict[str, Any]) -> Dict[str, Any]:
    """Update an existing task using tasks.task.update method."""
    url = f"{base}/tasks.task.update.json"
    parsed = _http_call_json(url, {"taskId": task_id, "fields": fields}, retries=_WRITE_RETRIES)
    result = parsed.get("result")
    if isinstance(result, dict):
        # Some variants may return updated task object
        maybe_task = result.get("task")
        if isinstance(maybe_task, dict):
            return maybe_task
        return result
    if isinstance(result, (str, int, bool)):
        return {"result": result}
    raise RuntimeError(f"Unexpected tasks.task.update response: {result}")


def _task_action(base: str, action: str, task_id: str, **extra: Any) -> Dict[str, Any]:
    """Call a tasks.task.<action> endpoint that takes taskId (and optionally extras).

    Used for lifecycle endpoints: complete, renew, defer, start, pause, delegate, etc.
    Returns the parsed result dict (Bitrix sometimes returns the updated task,
    sometimes just `true`).
    """
    url = f"{base}/tasks.task.{action}.json"
    payload: Dict[str, Any] = {"taskId": task_id}
    payload.update(extra)
    parsed = _http_call_json(url, payload, retries=_WRITE_RETRIES)
    result = parsed.get("result")
    if isinstance(result, dict):
        return result
    return {"result": result}


def _complete_task(base: str, task_id: str) -> Dict[str, Any]:
    return _task_action(base, "complete", task_id)


def _renew_task(base: str, task_id: str) -> Dict[str, Any]:
    return _task_action(base, "renew", task_id)


def _defer_task(base: str, task_id: str) -> Dict[str, Any]:
    return _task_action(base, "defer", task_id)


def _start_task(base: str, task_id: str) -> Dict[str, Any]:
    return _task_action(base, "start", task_id)


def _pause_task(base: str, task_id: str) -> Dict[str, Any]:
    return _task_action(base, "pause", task_id)


def _delegate_task(base: str, task_id: str, user_id: str) -> Dict[str, Any]:
    return _task_action(base, "delegate", task_id, userId=user_id)


def _find_workgroup_id_by_name(base: str, name: str) -> Optional[str]:
    """Try to resolve Bitrix24 workgroup (sonet group) ID by its exact NAME."""
    name = name.strip()
    if not name:
        return None

    url = f"{base}/sonet_group.get.json"
    # Bitrix REST commonly accepts FILTER/ORDER keys (case-insensitive in practice)
    parsed = _http_call_json(
        url,
        {
            "FILTER": {"NAME": name},
            "ORDER": {"ID": "DESC"},
        },
    )
    result = parsed.get("result")

    groups: List[Dict[str, Any]] = []
    if isinstance(result, list):
        groups = [g for g in result if isinstance(g, dict)]
    elif isinstance(result, dict):
        # Some responses wrap list in result['GROUP'] or similar
        maybe_list = result.get("GROUP") or result.get("groups") or result.get("result")
        if isinstance(maybe_list, list):
            groups = [g for g in maybe_list if isinstance(g, dict)]

    for g in groups:
        gname = g.get("NAME") or g.get("name")
        if str(gname).strip() == name:
            gid = g.get("ID") or g.get("id")
            if gid is not None:
                return str(gid)

    return None


def _find_user_id_by_full_name(base: str, full_name: str) -> Optional[str]:
    """Resolve Bitrix24 user ID by 'Имя Фамилия' (exact match on NAME+LAST_NAME).

    Requires REST scope that allows calling user.get.
    """
    full_name = " ".join(full_name.strip().split())
    if not full_name:
        return None
    parts = full_name.split(" ")
    if len(parts) < 2:
        return None
    name = parts[0]
    last_name = " ".join(parts[1:])

    url = f"{base}/user.get.json"
    parsed = _http_call_json(
        url,
        {
            "FILTER": {"NAME": name, "LAST_NAME": last_name},
            "ORDER": {"ID": "DESC"},
        },
    )
    result = parsed.get("result")
    if isinstance(result, list):
        for u in result:
            if not isinstance(u, dict):
                continue
            uid = u.get("ID") or u.get("id")
            if uid is None:
                continue
            # Prefer exact match if present
            uname = (u.get("NAME") or "").strip()
            uln = (u.get("LAST_NAME") or "").strip()
            if uname == name and uln == last_name:
                return str(uid)
        if result:
            u0 = result[0]
            if isinstance(u0, dict) and (u0.get("ID") or u0.get("id")) is not None:
                return str(u0.get("ID") or u0.get("id"))
    return None


# -- Checklist items ---------------------------------------------------------
# Bitrix24 REST endpoints live under the *legacy* `task.checklistitem.*`
# namespace (not `tasks.task.checklistitem.*` as one might expect — that
# returns ERROR_METHOD_NOT_FOUND). Parameter names are uppercase: TASKID,
# ITEMID, FIELDS. Methods: getlist, complete, renew, add, update, delete,
# isactioncomplete.


def _checklist_get_list(base: str, task_id: str) -> List[Dict[str, Any]]:
    """Return all checklist items for a task as a flat list.

    Each item is a dict with keys: ID, TASK_ID, PARENT_ID, CREATED_BY,
    TITLE, SORT_INDEX, IS_COMPLETE ('Y'|'N'), IS_IMPORTANT, TOGGLED_BY,
    TOGGLED_DATE.
    """
    url = f"{base}/task.checklistitem.getlist.json"
    parsed = _http_call_json(url, {"TASKID": task_id})
    result = parsed.get("result", [])
    if isinstance(result, list):
        return result
    if isinstance(result, dict):
        return list(result.get("items", []) or result.values())
    return []


def _checklist_complete(base: str, task_id: str, item_id: str) -> Dict[str, Any]:
    url = f"{base}/task.checklistitem.complete.json"
    parsed = _http_call_json(
        url, {"TASKID": task_id, "ITEMID": item_id}, retries=_WRITE_RETRIES
    )
    return {"result": parsed.get("result")}


def _checklist_renew(base: str, task_id: str, item_id: str) -> Dict[str, Any]:
    url = f"{base}/task.checklistitem.renew.json"
    parsed = _http_call_json(
        url, {"TASKID": task_id, "ITEMID": item_id}, retries=_WRITE_RETRIES
    )
    return {"result": parsed.get("result")}


def _checklist_add(base: str, task_id: str, fields: Dict[str, Any]) -> Dict[str, Any]:
    """Add a checklist item. fields keys (uppercase per Bitrix):

    TITLE (str, required), PARENT_ID (str, optional - for nested items),
    SORT_INDEX (int), IS_IMPORTANT ('Y'|'N'), IS_COMPLETE ('Y'|'N').
    """
    url = f"{base}/task.checklistitem.add.json"
    parsed = _http_call_json(
        url, {"TASKID": task_id, "FIELDS": fields}, retries=_WRITE_RETRIES
    )
    return {"result": parsed.get("result")}


def _checklist_update(
    base: str, task_id: str, item_id: str, fields: Dict[str, Any]
) -> Dict[str, Any]:
    url = f"{base}/task.checklistitem.update.json"
    parsed = _http_call_json(
        url,
        {"TASKID": task_id, "ITEMID": item_id, "FIELDS": fields},
        retries=_WRITE_RETRIES,
    )
    return {"result": parsed.get("result")}


def _checklist_delete(base: str, task_id: str, item_id: str) -> Dict[str, Any]:
    url = f"{base}/task.checklistitem.delete.json"
    parsed = _http_call_json(
        url, {"TASKID": task_id, "ITEMID": item_id}, retries=_WRITE_RETRIES
    )
    return {"result": parsed.get("result")}


def _format_tsv(tasks: Iterable[Dict[str, Any]]) -> None:
    print("ID\tTITLE\tSTATUS\tDEADLINE")
    for t in tasks:
        task_id = t.get("id") or t.get("ID")
        title = t.get("title") or t.get("TITLE") or ""
        status = t.get("status") or t.get("STATUS") or ""
        deadline = t.get("deadline") or t.get("DEADLINE") or ""
        # Keep output greppable
        title_clean = str(title).replace("\t", " ").strip()
        print(f"{task_id}\t{title_clean}\t{status}\t{deadline}")


def _get_any_field(task: Dict[str, Any], name: str) -> Any:
    # Bitrix may return fields in different cases
    if name in task:
        return task.get(name)
    upper = name.upper()
    if upper in task:
        return task.get(upper)
    lower = name.lower()
    if lower in task:
        return task.get(lower)
    return None


def _format_tsv_fields(tasks: Iterable[Dict[str, Any]], fields: List[str]) -> None:
    print("\t".join(fields))
    for t in tasks:
        row: List[str] = []
        for f in fields:
            v = _get_any_field(t, f)
            if v is None:
                row.append("")
            elif isinstance(v, (dict, list)):
                row.append(json.dumps(v, ensure_ascii=False))
            else:
                row.append(str(v).replace("\t", " ").strip())
        print("\t".join(row))


def main() -> int:
    _load_dotenv_if_present()
    ap = argparse.ArgumentParser(description="List your Bitrix24 tasks via incoming webhook")
    ap.add_argument(
        "--webhook-base",
        default=os.environ.get("B24_WEBHOOK_BASE", ""),
        help="Base incoming webhook URL, e.g. https://example.bitrix24.ru/rest/41/<token> (or set B24_WEBHOOK_BASE)",
    )
    ap.add_argument(
        "--scope",
        choices=["responsible", "created"],
        default="responsible",
        help="Which tasks are considered 'mine': responsible (assigned to me) or created (created by me)",
    )
    ap.add_argument(
        "--format",
        choices=["tsv", "json"],
        default="tsv",
        help="Output format",
    )
    ap.add_argument(
        "--full",
        action="store_true",
        help="Fetch maximum task details via tasks.task.get for every task (use with --format json)",
    )
    ap.add_argument(
        "--details",
        action="store_true",
        help="Show more task fields in TSV output",
    )
    ap.add_argument(
        "--with-description",
        action="store_true",
        help="Include DESCRIPTION field (can be large)",
    )
    ap.add_argument(
        "--fields",
        default="",
        help="Comma-separated field list to select and print (overrides --details). Example: ID,TITLE,STATUS,DEADLINE,RESPONSIBLE_ID",
    )

    args = ap.parse_args()

    try:
        base = _normalize_base(args.webhook_base)
    except ValueError as e:
        _err(f"Webhook base URL is required. Set B24_WEBHOOK_BASE or pass --webhook-base. ({e})")
        return 2

    try:
        me = _get_profile_id(base)
        filter_: Dict[str, Any]
        if args.scope == "created":
            filter_ = {"CREATED_BY": me}
        else:
            filter_ = {"RESPONSIBLE_ID": me}

        if args.fields.strip():
            fields = [f.strip() for f in args.fields.split(",") if f.strip()]
        elif args.details:
            fields = [
                "ID",
                "TITLE",
                "STATUS",
                "PRIORITY",
                "DEADLINE",
                "RESPONSIBLE_ID",
                "CREATED_BY",
                "GROUP_ID",
                "CREATED_DATE",
                "CHANGED_DATE",
                "CLOSED_DATE",
                "START_DATE_PLAN",
                "END_DATE_PLAN",
            ]
        else:
            fields = ["ID", "TITLE", "STATUS", "DEADLINE"]

        if args.with_description and "DESCRIPTION" not in (f.upper() for f in fields):
            fields.append("DESCRIPTION")

        select = fields
        order = {"ID": "desc"}

        tasks_iter = list(_iter_tasks(base, filter_, select, order))

        if args.full:
            if args.format != "json":
                raise RuntimeError("--full returns a full JSON dump; run with --format json")
            full_tasks: List[Dict[str, Any]] = []
            for t in tasks_iter:
                task_id = t.get("id") or t.get("ID")
                if not task_id:
                    continue
                full_tasks.append(_get_task_full(base, str(task_id)))
            tasks_iter = full_tasks

        if args.format == "json":
            print(json.dumps(tasks_iter, ensure_ascii=False, indent=2))
        else:
            if fields == ["ID", "TITLE", "STATUS", "DEADLINE"]:
                _format_tsv(tasks_iter)
            else:
                _format_tsv_fields(tasks_iter, fields)

        return 0
    except Exception as e:
        _err(str(e))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

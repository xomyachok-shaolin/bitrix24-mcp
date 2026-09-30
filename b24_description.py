#!/usr/bin/env python3
"""Заменяемый блок «- Последнее обновление ДД.ММ.ГГГГ -» в конце описания задачи.

Зачем (CLAUDE.md): комментарий и сообщение в чате задачу не «поднимают» —
всплывает она только от правки задачи. Блок заменяемый, чтобы не копился.
Перед записью — снимок описания в локальный файл, после — чтение и сверка,
что прежний текст цел. В описаниях «№N», а не «#N»: из #N Битрикс делает теги.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date as Date, datetime
from pathlib import Path
from typing import Any, Mapping

from b24_guard import (
    MISSING, as_int, get_task, owner_only_guard, task_field, task_id_of, task_label,
)
from b24_transport import ChatError, Transport, VerificationFailed

# Заголовок с дефисами: правило владельца 30.09.2026 «без длинных тире всё, что идёт в Б24». Прежние блоки
# с «—» по-прежнему узнаются (_BLOCK_HEADER_RE) и заменяются этим.
BLOCK_HEADER = "- Последнее обновление {date} -"
# Длинные тире «—» (em) и «–» (en) в текстах для Б24 не пропускаются (то же правило владельца).
LONG_DASHES = "\u2014\u2013"
_BLOCK_HEADER_RE = re.compile(
    # Прежние блоки встречаются и в обёртке BBCode: «[b]— Последнее обновление 02.09.2026 —[/b]».
    # [/b] в конце — только при [b] в той же строке: иначе ушёл бы [/b], а [b] строкой выше
    # остался бы незакрытым.
    r"^[ \t]*(\[[bB]\][ \t]*)?[—–-]{1,2}[ \t]*Последнее обновление[ \t]+\d{2}\.\d{2}\.\d{4}[ \t]*[—–-]{1,2}"
    r"[ \t]*(?(1)(?:\[/[bB]\])?)[ \t]*$",
    re.MULTILINE,
)
# Отметка прежнего блока, за которой в той же строке идёт текст:
# «[b]— Последнее обновление 12.09.2026 —[/b] итог …». _BLOCK_HEADER_RE её не узнаёт, и новый блок
# в конце стал бы второй отметкой — такое описание не трогаем.
# Фраза «Последнее обновление 15.08.2026 сломало экспорт» — не отметка: после даты нужен её знак
# (тире, дефис, двоеточие, [b]/[/b] или конец строки).
_STRAY_HEADER_RE = re.compile(
    r"^[ \t]*(?:\[[bB]\][ \t]*)?[—–-]{0,2}[ \t]*Последнее обновление[ \t]+\d{2}\.\d{2}\.\d{4}"
    r"[ \t]*(?:[—–:-]|\[/?[bB]\]|$)",
    re.MULTILINE,
)
# «#N» → «№N»; не трогаем [COLOR=#123456], якоря URL (/#12, ?a=#1), &#123;
_HASH_NUMBER_RE = re.compile(r"(?<![\w/=&?#%])#(\d+)\b")
_CLOSED_STATUS = 5


def hash_to_numero(text: str) -> str:
    """«#N» → «№N»: из #N-упоминаний в описании Битрикс делает теги."""
    return _HASH_NUMBER_RE.sub(r"№\1", text)


def check_no_long_dashes(text: str, where: str) -> None:
    """Отказ (ChatError LONG_DASH), если в тексте для Б24 есть «—» или «–»; показывает первое место."""
    hits = [i for i, ch in enumerate(text) if ch in LONG_DASHES]
    if hits:
        i = hits[0]
        around = text[max(0, i - 25): i + 25].replace("\n", " ")
        raise ChatError(f"{where}: длинных тире {len(hits)}, первое у «{around}». Правило владельца: в Б24 "
                        "без «—» и «–»; замените двоеточием, запятой или дефисом.", code="LONG_DASH")


def format_block_date(value: Date | datetime | str) -> str:
    if isinstance(value, (Date, datetime)):
        return value.strftime("%d.%m.%Y")
    text = str(value).strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).strftime("%d.%m.%Y")
        except ValueError:
            continue
    raise ChatError(f"дата {text!r}: ожидается ДД.ММ.ГГГГ или ГГГГ-ММ-ДД", code="BAD_INPUT")


def render_block(date: Date | datetime | str, text: str) -> str:
    # \r\n → \n до проверки: перед \r «$» в _BLOCK_HEADER_RE конца строки не видит.
    body = norm_text(hash_to_numero(str(text)))
    if _BLOCK_HEADER_RE.search(body):
        raise ChatError("текст блока не должен содержать строку «- Последнее обновление … -»",
                        code="BAD_INPUT")
    check_no_long_dashes(body, "блок описания")
    header = BLOCK_HEADER.format(date=format_block_date(date))
    return f"{header}\n{body}" if body else header


def norm_text(text: str) -> str:
    """Для сравнения: переводы строк → \\n, без хвостовых пробелов и пустых краёв."""
    lines = str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines).strip()


def _split_block(description: str) -> tuple[str, str, int]:
    """(прежний текст, последний блок до конца описания, число заголовков блока)."""
    headers = list(_BLOCK_HEADER_RE.finditer(description))
    if not headers:
        return description, "", 0
    start = headers[-1].start()
    return description[:start], description[start:], len(headers)


@dataclass(frozen=True)
class DescriptionPlan:
    old_description: str
    new_description: str
    kept_text: str  # прежний текст, который обязан уцелеть (после «#N» → «№N»)
    old_block: str
    new_block: str
    hash_fixes: int
    hash_mentions_left: int

    @property
    def unchanged(self) -> bool:
        return norm_text(self.new_description) == norm_text(self.old_description)


def compose_description(
    description: str, date: Date | datetime | str, text: str, *, fix_hashes: bool = True
) -> DescriptionPlan:
    """Заменить блок в конце описания или добавить его, если блока нет.

    Блоком считается всё от последнего заголовка до конца описания; сухой
    прогон показывает old_block — ровно то, что будет заменено.
    """
    current = norm_text(description or "")
    prefix, old_block, count = _split_block(current)
    if count > 1:
        raise ChatError(f"в описании {count} блоков «Последнее обновление» — блок уже копится; "
                        "наведите порядок вручную, автоматически не трогаю.",
                        code="BLOCK_DUPLICATED")
    stray = _STRAY_HEADER_RE.search(prefix)
    if stray:
        line = prefix[stray.start():].split("\n", 1)[0].strip()
        raise ChatError(f"в прежнем тексте описания строка «{line[:90]}» похожа на старый блок "
                        "«Последнее обновление», но как блок не узнаётся (в той же строке текст); "
                        "новый блок стал бы второй отметкой. Перепишите или уберите её вручную.",
                        code="STRAY_BLOCK")
    kept = prefix.rstrip()
    mentions = len(_HASH_NUMBER_RE.findall(kept))
    if fix_hashes:
        kept = hash_to_numero(kept)
    new_block = render_block(date, text)
    return DescriptionPlan(
        old_description=current,
        new_description=f"{kept}\n\n{new_block}" if kept else new_block,
        kept_text=kept, old_block=old_block.strip(), new_block=new_block,
        hash_fixes=mentions if fix_hashes else 0,
        hash_mentions_left=0 if fix_hashes else mentions,
    )


def check_description(after: str, plan: DescriptionPlan) -> dict[str, Any]:
    """Сверка после записи: прежний текст цел, блок ровно один и он наш."""
    actual = norm_text(after)
    prefix, block, count = _split_block(actual)
    prefix_ok = norm_text(prefix) == norm_text(plan.kept_text)
    block_ok = norm_text(block) == norm_text(plan.new_block)
    return {"ok": prefix_ok and block_ok and count == 1, "prefix_intact": prefix_ok,
            "block_written": block_ok, "blocks": count,
            "exact": actual == norm_text(plan.new_description)}


def description_of(task: Mapping[str, Any]) -> str:
    value = task_field(task, "DESCRIPTION")
    if value is MISSING:
        raise ChatError(f"в данных задачи {task_label(task)} нет DESCRIPTION — "
                        "без снимка описание не трогаю", code="BAD_INPUT")
    return "" if value is None else str(value)


def save_snapshot(snapshot_dir: str | Path, task_id: str, description: str) -> Path:
    directory = Path(snapshot_dir)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    path = directory / f"task-{task_id}-description-{stamp}.txt"
    path.write_text(description, encoding="utf-8")
    return path


def _plan_view(tid: str, plan: DescriptionPlan, task: Mapping[str, Any]) -> dict[str, Any]:
    warnings = []
    if as_int(task_field(task, "STATUS")) == _CLOSED_STATUS:
        warnings.append("задача закрыта (статус 5): портал не даёт править описание закрытой "
                        "задачи — запись будет отклонена")
    if str(task_field(task, "DESCRIPTION_IN_BBCODE")).upper() == "N":
        warnings.append("описание в HTML (descriptionInBbcode=N): переносы строк блока "
                        "могут не отобразиться")
    if plan.hash_mentions_left:
        warnings.append(f"в прежнем тексте {plan.hash_mentions_left} упоминаний «#N» — "
                        "Битрикс сделает из них теги")
    return {"task_id": tid, "method": "tasks.task.update", "old_block": plan.old_block,
            "new_block": plan.new_block, "hash_fixes_in_old_text": plan.hash_fixes,
            "unchanged": plan.unchanged, "description_chars": len(plan.new_description),
            "warnings": warnings}


def description_block_update(
    transport: Transport, task: Mapping[str, Any], date: Date | datetime | str, text: str, *,
    snapshot_dir: str | Path, dry_run: bool = True, fix_hashes: bool = True,
) -> dict[str, Any]:
    """Заменить/добавить блок «- Последнее обновление ДД.ММ.ГГГГ -» в конце описания.

    Сухой прогон (по умолчанию) — без сети, по переданному task (ответ
    tasks.task.get). Запись: перечитать задачу (описание не должно было
    измениться с момента task), снимок в snapshot_dir, tasks.task.update
    (одна попытка), чтение и сверка, что прежний текст цел и блок один.
    """
    owner_only_guard(task)
    tid = task_id_of(task)
    plan = compose_description(description_of(task), date, text, fix_hashes=fix_hashes)
    view = _plan_view(tid, plan, task)
    if dry_run:
        return {"dry_run": True, **view, "new_description": plan.new_description}
    fresh = get_task(transport, tid)
    owner_only_guard(fresh)
    if norm_text(description_of(fresh)) != plan.old_description:
        raise ChatError(f"описание задачи №{tid} изменилось после снимка — повторите сухой "
                        "прогон, чтобы не затереть чужую правку", code="STALE")
    snapshot = save_snapshot(snapshot_dir, tid, description_of(fresh))
    if plan.unchanged:
        return {"dry_run": False, **view, "skipped": "описание уже такое",
                "snapshot": str(snapshot)}
    transport.call("tasks.task.update",
                   {"taskId": int(tid), "fields": {"DESCRIPTION": plan.new_description}},
                   write=True)
    check = check_description(description_of(get_task(transport, tid)), plan)
    if not check["ok"]:
        raise VerificationFailed(f"задача №{tid}: после записи описание не сходится со снимком "
                                 f"({check}); снимок прежнего описания: {snapshot}")
    return {"dry_run": False, **view, "verification": check, "snapshot": str(snapshot)}

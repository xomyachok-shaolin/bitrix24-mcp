#!/usr/bin/env python3
"""Спецификация отчёта (JSON) → проверка, текст сообщения (BBCode) и ATTACH (GRID).

Чистый Python без matplotlib: проверяется и тестируется где угодно.

Спецификация:
  title    — заголовок отчёта (обязателен);
  date     — ДД.ММ.ГГГГ или ГГГГ-ММ-ДД (по умолчанию сегодня);
  summary  — вводный абзац (BBCode чата: [B] [I] [U] [S] [SIZE] [COLOR] [CODE] [URL]);
  facts    — [{name, value, color?}] → GRID карточками (DISPLAY=LINE);
  figures  — упорядоченный список рисунков, у каждого type:
             bar | line  — {x: [...], series: [{name, values: [...]}], xlabel?, ylabel?}
             table       — {columns: [...], rows: [[...], ...]}
             graphviz    — {dot: "digraph {...}"}
             screenshot  — {path: "путь от файла спецификации"}
             общие поля: id? (a-z0-9-), title, caption?, grid? (данные ещё и в GRID;
             по умолчанию да для bar/line/table);
  notes    — [строки] → список «• …» в конце сообщения.
[TABLE] и [LIST] чат не поддерживает — таблицы идут картинкой и GRID (DISPLAY=ROW).
"""
from __future__ import annotations

import json
import re
from datetime import date as Date
from pathlib import Path
from typing import Any, Mapping, Sequence

from b24_description import check_no_long_dashes, format_block_date
from b24_tasks import BitrixError

FIGURE_TYPES = ("bar", "line", "table", "graphviz", "screenshot")
CHART_TYPES = frozenset({"bar", "line"})
GRID_TYPES = frozenset({"bar", "line", "table"})
COLOR_TOKENS = frozenset({"primary", "secondary", "alert", "base"})
MAX_FIGURES = 20
MAX_POINTS = 200
MAX_SERIES = 8  # больше категориальных цветов нет — сворачивайте хвост в «Прочее»
MAX_COLUMNS = 12
MAX_DOT_CHARS = 100_000
GRID_MAX_ROWS = 20
THOUSANDS_SEP = "\u202f"  # узкий неразрывный пробел: 1 234 567
DELIMITER_SIZE = 200
DELIMITER_COLOR = "#c6c6c6"
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")


class ReportError(RuntimeError):
    """Отчёт собрать или отправить нельзя; текст — для владельца."""


def _require(condition: object, message: str) -> None:
    if not condition:
        raise ReportError(message)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def format_value(value: Any) -> str:
    """Число по-русски: 1 234,5; None → «—»."""
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "да" if value else "нет"
    if isinstance(value, int):
        return f"{value:,}".replace(",", THOUSANDS_SEP)
    if isinstance(value, float):
        text = f"{value:,.2f}".rstrip("0").rstrip(".")
        return text.replace(",", THOUSANDS_SEP).replace(".", ",")
    return str(value)


# -- Проверка спецификации -------------------------------------------------------


def _validate_facts(facts: Any) -> None:
    _require(isinstance(facts, list), "facts — список {name, value, color?}")
    for number, fact in enumerate(facts, 1):
        _require(isinstance(fact, Mapping) and isinstance(fact.get("name"), str)
                 and fact["name"].strip(), f"facts[{number}]: нужен name (строка)")
        _require("value" in fact and (fact["value"] is None or _is_number(fact["value"])
                                      or isinstance(fact["value"], str)),
                 f"facts[{number}]: value — строка или число")
        color = fact.get("color")
        _require(color is None or color in COLOR_TOKENS,
                 f"facts[{number}]: color — одно из {', '.join(sorted(COLOR_TOKENS))}")


def _validate_chart(where: str, fig: Mapping[str, Any]) -> None:
    x: Any = fig.get("x")
    _require(isinstance(x, list) and 0 < len(x) <= MAX_POINTS,
             f"{where}: x — непустой список (до {MAX_POINTS} точек)")
    series: Any = fig.get("series")
    _require(isinstance(series, list) and 0 < len(series) <= MAX_SERIES,
             f"{where}: series — от 1 до {MAX_SERIES} рядов (больше — сверните в «Прочее» "
             "или разбейте на несколько рисунков)")
    for number, item in enumerate(series, 1):
        _require(isinstance(item, Mapping) and isinstance(item.get("name"), str),
                 f"{where}, ряд {number}: нужен name")
        values: Any = item.get("values")
        _require(isinstance(values, list) and len(values) == len(x),
                 f"{where}, ряд {number}: values — столько же значений, сколько x ({len(x)})")
        _require(all(v is None or _is_number(v) for v in values),
                 f"{where}, ряд {number}: значения — числа или null")


def _validate_table(where: str, fig: Mapping[str, Any]) -> None:
    columns: Any = fig.get("columns")
    _require(isinstance(columns, list) and 0 < len(columns) <= MAX_COLUMNS,
             f"{where}: columns — от 1 до {MAX_COLUMNS} столбцов")
    rows: Any = fig.get("rows")
    _require(isinstance(rows, list) and rows, f"{where}: rows — непустой список строк")
    for number, row in enumerate(rows, 1):
        _require(isinstance(row, list) and len(row) == len(columns),
                 f"{where}, строка {number}: ровно {len(columns)} ячеек")
        _require(all(v is None or _is_number(v) or isinstance(v, (str, bool)) for v in row),
                 f"{where}, строка {number}: ячейки — строки, числа или null")


def _validate_figure(number: int, fig: Any, base_dir: Path) -> str:
    where = f"figures[{number}]"
    _require(isinstance(fig, Mapping), f"{where}: ожидается объект")
    kind = fig.get("type")
    _require(kind in FIGURE_TYPES, f"{where}: type — одно из {', '.join(FIGURE_TYPES)}")
    _require(isinstance(fig.get("title"), str) and fig["title"].strip(), f"{where}: нужен title")
    fig_id = fig.get("id", f"fig{number:02d}")
    _require(isinstance(fig_id, str) and bool(_ID_RE.match(fig_id)),
             f"{where}: id — латиница в нижнем регистре, цифры и дефис")
    if kind in CHART_TYPES:
        _validate_chart(where, fig)
    elif kind == "table":
        _validate_table(where, fig)
    elif kind == "graphviz":
        dot = fig.get("dot")
        _require(isinstance(dot, str) and dot.strip() and len(dot) <= MAX_DOT_CHARS,
                 f"{where}: dot — текст графа graphviz (до {MAX_DOT_CHARS} знаков)")
    else:
        _require(screenshot_path(fig, base_dir).is_file(),
                 f"{where}: скриншот не найден: {fig.get('path')}")
    return fig_id


def screenshot_path(fig: Mapping[str, Any], base_dir: Path) -> Path:
    raw: Any = fig.get("path")
    _require(isinstance(raw, str) and raw.strip(), "screenshot: нужен path")
    path = Path(raw).expanduser()
    return path if path.is_absolute() else base_dir / path


def validate_spec(spec: Any, base_dir: Path) -> None:
    """Проверить спецификацию целиком; первая же ошибка — ReportError с пояснением."""
    _require(isinstance(spec, Mapping), "спецификация — JSON-объект")
    _require(isinstance(spec.get("title"), str) and spec["title"].strip(),
             "нужен title — заголовок отчёта")
    if spec.get("date") is not None:
        report_date(spec)
    _require(spec.get("summary") is None or isinstance(spec["summary"], str),
             "summary — строка")
    _validate_facts(spec.get("facts", []))
    figures = spec.get("figures", [])
    _require(isinstance(figures, list) and len(figures) <= MAX_FIGURES,
             f"figures — список (до {MAX_FIGURES} рисунков)")
    ids = [_validate_figure(n, fig, base_dir) for n, fig in enumerate(figures, 1)]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    _require(not duplicates, f"figures: повторяются id: {', '.join(duplicates)}")
    notes = spec.get("notes", [])
    _require(isinstance(notes, list) and all(isinstance(n, str) for n in notes),
             "notes — список строк")
    _require(bool(spec.get("summary") or spec.get("facts") or figures or notes),
             "отчёт пуст: нет ни summary, ни facts, ни figures, ни notes")
    for where, value in _spec_strings(spec):
        try:
            check_no_long_dashes(value, where)
        except BitrixError as exc:
            raise ReportError(exc.description) from None


def _spec_strings(spec: Mapping[str, Any]) -> Sequence[tuple[str, str]]:
    """Все тексты спецификации, которые попадут в Б24: сообщение, GRID, подписи и надписи рисунков."""
    out: list[tuple[str, str]] = [("title", spec["title"])]
    if spec.get("summary"):
        out.append(("summary", spec["summary"]))
    for n, fact in enumerate(spec.get("facts", []), 1):
        out += [(f"facts[{n}]", str(v)) for v in fact.values() if isinstance(v, (str, int, float))]
    for n, fig in enumerate(spec.get("figures", []), 1):
        for key in ("title", "caption", "xlabel", "ylabel", "dot"):
            if isinstance(fig.get(key), str):
                out.append((f"figures[{n}].{key}", fig[key]))
        out += [(f"figures[{n}].x", str(v)) for v in fig.get("x", []) or []]
        out += [(f"figures[{n}].series", str(s.get("name", ""))) for s in fig.get("series", []) or []]
        out += [(f"figures[{n}].columns", str(c)) for c in fig.get("columns", []) or []]
        out += [(f"figures[{n}].rows", str(c)) for row in fig.get("rows", []) or [] for c in row]
    out += [(f"notes[{n}]", note) for n, note in enumerate(spec.get("notes", []), 1)]
    return out


def load_spec(path: str | Path) -> dict[str, Any]:
    source = Path(path)
    try:
        spec = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ReportError(f"нет файла спецификации: {source}") from None
    except json.JSONDecodeError as exc:
        raise ReportError(f"{source}: не JSON ({exc.msg}, строка {exc.lineno})") from None
    validate_spec(spec, source.resolve().parent)
    return spec


def report_date(spec: Mapping[str, Any]) -> str:
    try:
        return format_block_date(spec.get("date") or Date.today())
    except BitrixError as exc:
        raise ReportError(f"date: {exc.description}") from None


# -- Текст сообщения и вложение ------------------------------------------------


def figure_caption(title: str, number: int, total: int, fig: Mapping[str, Any]) -> str:
    """Подпись к картинке в чате (сообщение при загрузке файла)."""
    text = f"[B]{title}[/B] · рис. {number}/{total}: {fig['title']}"
    return f"{text}\n{fig['caption']}" if fig.get("caption") else text


def compose_message(spec: Mapping[str, Any], figures: Sequence[Mapping[str, Any]]) -> str:
    lines = [f"[B]{spec['title']}[/B] · {report_date(spec)}"]
    if spec.get("summary"):
        lines += ["", str(spec["summary"]).strip()]
    if figures:
        lines += ["", f"[B]Рисунки[/B] выше, {len(figures)} шт.:"]
        lines += [f"{n}. {fig['title']}" for n, fig in enumerate(figures, 1)]
    if spec.get("notes"):
        lines += ["", "[B]Заметки[/B]"] + [f"• {note}" for note in spec["notes"]]
    return "\n".join(lines)


def _capped(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(rows) <= GRID_MAX_ROWS:
        return rows
    rest = len(rows) - GRID_MAX_ROWS
    return [*rows[:GRID_MAX_ROWS],
            {"NAME": "…", "VALUE": f"ещё {rest} — см. рисунок", "DISPLAY": "ROW"}]


def _fact_items(facts: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    items = []
    for fact in facts:
        item = {"NAME": fact["name"], "VALUE": format_value(fact["value"]), "DISPLAY": "LINE"}
        items.append({**item, "COLOR_TOKEN": fact["color"]} if fact.get("color") else item)
    return items


def _table_rows(fig: Mapping[str, Any]) -> list[dict[str, Any]]:
    columns = [str(c) for c in fig["columns"]]
    rows = []
    for row in fig["rows"]:
        rest = " · ".join(f"{c}: {format_value(v)}" for c, v in zip(columns[1:], row[1:]))
        rows.append({"NAME": format_value(row[0]), "VALUE": rest or "—", "DISPLAY": "ROW"})
    return _capped(rows)


def _chart_rows(fig: Mapping[str, Any]) -> list[dict[str, Any]]:
    series = fig["series"]
    rows = []
    for index, x in enumerate(fig["x"]):
        values = [(s["name"], s["values"][index]) for s in series]
        value = (format_value(values[0][1]) if len(values) == 1
                 else " · ".join(f"{name}: {format_value(v)}" for name, v in values))
        rows.append({"NAME": str(x), "VALUE": value, "DISPLAY": "ROW"})
    return _capped(rows)


def _delimiter() -> dict[str, Any]:
    return {"DELIMITER": {"SIZE": DELIMITER_SIZE, "COLOR": DELIMITER_COLOR}}


def compose_attach(spec: Mapping[str, Any]) -> dict[str, Any] | None:
    """ATTACH: факты карточками (LINE), данные таблиц и графиков строками (ROW)."""
    sections: list[list[dict[str, Any]]] = []
    if spec.get("facts"):
        sections.append([{"MESSAGE": "[B]Ключевые факты[/B]"},
                         {"GRID": _fact_items(spec["facts"])}])
    for number, fig in enumerate(spec.get("figures", []), 1):
        if fig["type"] not in GRID_TYPES or not fig.get("grid", True):
            continue
        rows = _table_rows(fig) if fig["type"] == "table" else _chart_rows(fig)
        sections.append([{"MESSAGE": f"[B]Рис. {number}. {fig['title']}[/B]"}, {"GRID": rows}])
    if not sections:
        return None
    blocks = [block for n, section in enumerate(sections)
              for block in ([_delimiter()] if n else []) + section]
    return {"COLOR_TOKEN": "primary", "BLOCKS": blocks}

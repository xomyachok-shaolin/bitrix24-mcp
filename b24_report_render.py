#!/usr/bin/env python3
"""Картинки для отчёта в чат задачи: bar/line/таблица (matplotlib), graphviz, скриншоты.

Импортируется только там, где есть matplotlib (графический питон, см.
b24_report.GRAPHICS_PYTHON). Палитра и оформление — эталон навыка dataviz:
светлая подложка, тонкие метки, волосяная сетка, текст — только цветами
текста, легенда при двух и более рядах, подписи значений — выборочно.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any, Mapping, Sequence

import matplotlib

matplotlib.use("Agg")  # без дисплея

import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.ticker import FuncFormatter  # noqa: E402
from matplotlib.transforms import Bbox  # noqa: E402
from PIL import Image  # noqa: E402  (идёт вместе с matplotlib)

from b24_report_spec import format_value, screenshot_path  # noqa: E402

SURFACE = "#fcfcfb"
INK = "#0b0b0b"
INK_SECONDARY = "#52514e"
INK_MUTED = "#898781"
GRIDLINE = "#e1e0d9"
BASELINE = "#c3c2b7"
# Категориальная палитра в фиксированном порядке (прошла validate_palette.js, light)
SERIES_COLORS = ("#2a78d6", "#eb6834", "#1baf7a", "#eda100",
                 "#e87ba4", "#008300", "#4a3aa7", "#e34948")
MAX_SERIES = len(SERIES_COLORS)

FONT = "DejaVu Sans"  # есть кириллица; тот же шрифт отдаём graphviz
DPI = 150
CHART_SIZE_IN = (8.0, 4.5)
BAR_MAX_PX = 36  # толщина столбца: не больше ~24 CSS px при показе в 1,5×
BAR_GAP_PT = 1.0  # зазор цвета подложки между соседними столбцами (~2 px)
LINE_WIDTH_PT = 1.6
MARKER_PT = 5.0
VALUE_LABELS_MAX_BARS = 12
END_LABELS_MAX_SERIES = 4
TICK_LABELS_MAX = 12
TITLE_PAD_LEGEND_PT = 30  # заголовок над строкой легенды
TABLE_MAX_ROWS = 60
GRAPHVIZ_TIMEOUT_S = 60
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class RenderError(RuntimeError):
    """Картинку построить не удалось (понятное описание для владельца)."""


def _style() -> dict[str, Any]:
    return {
        "font.family": FONT, "font.size": 10,
        "figure.facecolor": SURFACE, "axes.facecolor": SURFACE, "savefig.facecolor": SURFACE,
        "text.color": INK, "axes.labelcolor": INK_SECONDARY, "axes.edgecolor": BASELINE,
        "axes.titlecolor": INK, "axes.titlesize": 13, "axes.titleweight": "semibold",
        "axes.titlelocation": "left", "axes.titlepad": 14,
        "xtick.color": INK_MUTED, "ytick.color": INK_MUTED,
        "xtick.labelcolor": INK_SECONDARY, "ytick.labelcolor": INK_SECONDARY,
        "grid.color": GRIDLINE, "grid.linewidth": 0.6, "grid.linestyle": "-",
        "legend.frameon": False, "legend.fontsize": 9, "legend.labelcolor": INK_SECONDARY,
    }


def _prepare_axes(ax: Any, fig_spec: Mapping[str, Any], labels: Sequence[str]) -> None:
    has_legend = len(fig_spec.get("series") or []) >= 2
    ax.set_title(str(fig_spec.get("title") or ""), pad=TITLE_PAD_LEGEND_PT if has_legend else None)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(BASELINE)
    ax.grid(axis="y")
    ax.set_axisbelow(True)
    ax.tick_params(axis="both", length=0, pad=6)
    step = max(1, -(-len(labels) // TICK_LABELS_MAX))
    ax.set_xticks(range(0, len(labels), step), [labels[i] for i in range(0, len(labels), step)])
    if fig_spec.get("xlabel"):
        ax.set_xlabel(str(fig_spec["xlabel"]))
    if fig_spec.get("ylabel"):
        ax.set_ylabel(str(fig_spec["ylabel"]))
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: format_value(
        int(v) if float(v).is_integer() else round(v, 2))))


def _legend(ax: Any, count: int) -> None:
    if count >= 2:  # один ряд называет заголовок — рамка с одним образцом не нужна
        ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0), ncol=min(count, 4),
                  borderaxespad=0.2, handlelength=2.2, columnspacing=1.6)


def _save(fig: Any, path: Path) -> None:
    fig.savefig(path, dpi=DPI, bbox_inches="tight", pad_inches=0.25)
    plt.close(fig)


def _bar_width(ax: Any, fig: Any, categories: int, series: int) -> float:
    axes_px = ax.get_position().width * fig.get_figwidth() * DPI
    px_per_unit = axes_px / max(categories, 1)
    return min(0.8 / series, BAR_MAX_PX / px_per_unit)


def render_bar(fig_spec: Mapping[str, Any], path: Path) -> None:
    labels = [str(x) for x in fig_spec["x"]]
    series = list(fig_spec["series"])
    with plt.rc_context(_style()):
        fig, ax = plt.subplots(figsize=CHART_SIZE_IN)
        _prepare_axes(ax, fig_spec, labels)
        width = _bar_width(ax, fig, len(labels), len(series))
        offset0 = -width * (len(series) - 1) / 2
        for index, item in enumerate(series):
            values = [0 if v is None else v for v in item["values"]]
            xs = [i + offset0 + index * width for i in range(len(labels))]
            bars = ax.bar(xs, values, width, label=str(item["name"]),
                          color=SERIES_COLORS[index], edgecolor=SURFACE, linewidth=BAR_GAP_PT)
            if len(series) == 1 and len(labels) <= VALUE_LABELS_MAX_BARS:
                ax.bar_label(bars, labels=[format_value(v) for v in item["values"]],
                             padding=3, color=INK_SECONDARY, fontsize=9)
        ax.axhline(0, color=BASELINE, linewidth=0.8)
        _legend(ax, len(series))
        _save(fig, path)


def _end_labels(ax: Any, series: Sequence[Mapping[str, Any]], last_x: int) -> None:
    if len(series) > END_LABELS_MAX_SERIES:
        return
    low, high = ax.get_ylim()
    min_gap = (high - low) * 0.05
    placed: list[float] = []
    for item in series:
        last = next((v for v in reversed(item["values"]) if v is not None), None)
        if last is None or any(abs(last - y) < min_gap for y in placed):
            continue  # сталкивающиеся подписи не двигаем — их несёт легенда
        placed.append(last)
        ax.annotate(format_value(last), (last_x, last), xytext=(8, 0),
                    textcoords="offset points", va="center", color=INK_SECONDARY, fontsize=9)


def render_line(fig_spec: Mapping[str, Any], path: Path) -> None:
    labels = [str(x) for x in fig_spec["x"]]
    series = list(fig_spec["series"])
    with plt.rc_context(_style()):
        fig, ax = plt.subplots(figsize=CHART_SIZE_IN)
        _prepare_axes(ax, fig_spec, labels)
        xs = list(range(len(labels)))
        for index, item in enumerate(series):
            values = [float("nan") if v is None else v for v in item["values"]]
            ax.plot(xs, values, label=str(item["name"]), color=SERIES_COLORS[index],
                    linewidth=LINE_WIDTH_PT, solid_capstyle="round", solid_joinstyle="round",
                    marker="o", markersize=MARKER_PT, markeredgecolor=SURFACE,
                    markeredgewidth=1.0)
        ax.spines["bottom"].set_visible(False)  # ось не с нуля — хватает сетки
        ax.set_xlim(-0.5, len(labels) - 0.5 + 0.6)  # место под подписи на концах
        _end_labels(ax, series, len(labels) - 1)
        _legend(ax, len(series))
        _save(fig, path)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _style_table(table: Any, columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> None:
    numeric = [all(_is_number(r[c]) or r[c] is None for r in rows) for c in range(len(columns))]
    for (row, col), cell in table.get_celld().items():
        cell.set_facecolor(SURFACE)
        cell.visible_edges = "B"
        cell.set_edgecolor(BASELINE if row == 0 else GRIDLINE)
        cell.set_linewidth(0.8 if row == 0 else 0.5)
        cell.get_text().set_color(INK if row else INK_SECONDARY)
        cell.get_text().set_horizontalalignment("right" if numeric[col] else "left")
        cell.PAD = 0.04
        if row == 0:
            cell.get_text().set_fontweight("semibold")


def render_table(fig_spec: Mapping[str, Any], path: Path) -> None:
    columns = [str(c) for c in fig_spec["columns"]]
    rows = [list(r) for r in fig_spec["rows"]][:TABLE_MAX_ROWS]
    hidden = len(fig_spec["rows"]) - len(rows)
    cells = [[format_value(v) for v in r] for r in rows]
    if hidden:
        cells = [*cells, [f"… ещё {hidden}"] + [""] * (len(columns) - 1)]
    width = min(12.0, max(6.0, 1.6 * len(columns)))
    height = 0.9 + 0.34 * (len(cells) + 1)
    with plt.rc_context(_style()):
        fig, ax = plt.subplots(figsize=(width, height))
        ax.axis("off")
        ax.set_title(str(fig_spec.get("title") or ""))
        table = ax.table(cellText=cells, colLabels=columns, loc="upper left",
                         cellLoc="left", colLoc="left", bbox=Bbox.from_bounds(0, 0, 1, 1))
        table.auto_set_font_size(False)
        table.set_fontsize(10)
        _style_table(table, columns, rows + ([[None] * len(columns)] if hidden else []))
        _save(fig, path)


def render_graphviz(fig_spec: Mapping[str, Any], path: Path) -> None:
    dot = shutil.which("dot")
    if not dot:
        raise RenderError("graphviz: программа dot не найдена в PATH")
    command = [dot, "-Tpng", f"-Gdpi={DPI}", f"-Gbgcolor={SURFACE}", f"-Gfontname={FONT}",
               f"-Nfontname={FONT}", f"-Efontname={FONT}", "-o", str(path)]
    try:
        done = subprocess.run(command, input=str(fig_spec["dot"]).encode("utf-8"),
                              capture_output=True, timeout=GRAPHVIZ_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        raise RenderError(f"graphviz: dot не уложился в {GRAPHVIZ_TIMEOUT_S} с") from None
    if done.returncode != 0 or not path.is_file():
        details = done.stderr.decode("utf-8", errors="replace").strip()[:500]
        raise RenderError(f"graphviz «{fig_spec.get('title', '')}»: {details or 'ошибка dot'}")


def copy_screenshot(source: Path, path: Path) -> None:
    """PNG копируется как есть, остальные форматы переводятся в PNG."""
    if not source.is_file():
        raise RenderError(f"скриншот не найден: {source}")
    with source.open("rb") as handle:
        is_png = handle.read(len(PNG_SIGNATURE)) == PNG_SIGNATURE
    if is_png:
        shutil.copyfile(source, path)
        return
    try:
        with Image.open(source) as image:
            image.save(path, "PNG")
    except OSError as exc:
        raise RenderError(f"скриншот {source.name}: не удалось прочитать картинку "
                          f"({exc})") from None


_RENDERERS = {"bar": render_bar, "line": render_line, "table": render_table,
              "graphviz": render_graphviz}


def render_figure(fig_spec: Mapping[str, Any], path: Path, base_dir: Path) -> None:
    """Построить одну картинку спецификации в path (PNG)."""
    kind = fig_spec["type"]
    if kind == "screenshot":
        copy_screenshot(screenshot_path(fig_spec, base_dir), path)
        return
    renderer = _RENDERERS.get(kind)
    if renderer is None:
        raise RenderError(f"неизвестный тип рисунка: {kind!r}")
    renderer(fig_spec, path)

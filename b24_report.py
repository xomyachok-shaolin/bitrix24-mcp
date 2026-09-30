#!/usr/bin/env python3
"""Отчёт в ЧАТ задачи Битрикс24: сборка из JSON-спецификации и отправка.

Сборка (без сети; картинки — matplotlib/graphviz, графический питон — --python):
    python b24_report.py build examples/report-example.json --out /tmp/report
    → figures/*.png, message.txt (BBCode), attach.json (GRID), manifest.json

Отправка (правило владельца: перед записью — вопрос; запись только с --send):
    python b24_report.py post /tmp/report --task 1234          # только план, без сети
    python b24_report.py post /tmp/report --task 1234 --send   # запись
    python b24_report.py post /tmp/report --task 5101 --send --allow-participants 23,24,40

С --send: tasks.task.get → owner_only_guard (только 41, не статус 6) → картинки
(im.v2.File.upload, откат на im.disk.*) → сообщение (im.message.add) → сверка
чтением чата (im.dialog.messages.get). Перед КАЖДОЙ картинкой и сообщением задача
перечитывается и проверяется заново: состав поменялся посреди отправки — отказ.
Каждый шаг сразу пишется в manifest.json: повторный post не дублирует ушедшее, а
«ответ потерян» сначала ищет в чате. Вебхук — из B24_WEBHOOK_BASE или .env; токен
не печатается.

--allow-participants — выбрать разрешение владельца на задачу с другими
участниками. Само по себе ничего не разрешает: нужна запись в grants.json, которую
владелец вносит сам (номер задачи, участники по ролям, срок; см. README), и состав
в флаге должен совпасть с записью. Проходит задача, где исполнитель 41, а остальные
роли РОВНО как в записи; статус 6 — отказ всегда. Только сообщения и картинки в
чате (файлы — только из каталога отчёта): с --bump нельзя. Кто разрешён и по какой
записи — в выводе и manifest.json (deliveries[N].permissions).

Коды выхода: 0 — всё отправлено и видно в чате; 1 — ошибка настройки, чтения или
проверки файлов; 2 — неверные аргументы; 3 — отказ по правилу владельца;
4 — отправлено не всё или не видно в чате (журнал — в manifest.json).
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import logging
import os
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date as Date, datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping

import b24_chat
from b24_description import format_block_date
from b24_report_spec import (
    ReportError,
    compose_attach,
    compose_message,
    figure_caption,
    load_spec,
    report_date,
)
from b24_tasks import BitrixError, redact_webhook
from b24_transport import WEBHOOK_ENV

log = logging.getLogger(__name__)

FORMAT = "b24-report/1"
MANIFEST_FILE = "manifest.json"
MESSAGE_FILE = "message.txt"
ATTACH_FILE = "attach.json"
FIGURES_DIR = "figures"
SNAPSHOTS_DIR = "snapshots"
LOCK_FILE = ".post.lock"

GRAPHICS_PYTHON_ENV = "B24_REPORT_PYTHON"
DEFAULT_GRAPHICS_PYTHON = "/home/minaevas/opt/anaconda3/bin/python"
_NO_DELEGATE_ENV = "B24_REPORT_NO_DELEGATE"
BUILD_TIMEOUT_S = 600

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_REFUSED, EXIT_INCOMPLETE = 0, 1, 2, 3, 4
SENT, UNCERTAIN, PARTIAL, FAILED = "sent", "uncertain", "partial", "failed"

ALLOW_FLAG = "--allow-participants"
GRANTED_BY_FLAG = f"запись владельца в grants.json, выбрана флагом {ALLOW_FLAG}"
_BUMP_WITH_PERMISSION = (f"{ALLOW_FLAG} и --bump вместе нельзя: разрешение действует только на "
                         "сообщения в чате — описание задачи с другими участниками не правим")

Emit = Callable[[str], None]


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def report_path(report_dir: Path, relative: Any) -> Path:
    """Файл из manifest — только внутри каталога отчёта (иначе в чат уйдёт что угодно)."""
    root = Path(report_dir).resolve()
    path = (root / str(relative)).resolve()
    if not isinstance(relative, str) or Path(relative).is_absolute() or root not in path.parents:
        raise ReportError(f"manifest: путь {relative!r} выходит за каталог отчёта — не доверяю")
    return path


# -- Manifest ------------------------------------------------------------------


def load_manifest(report_dir: Path) -> dict[str, Any]:
    path = Path(report_dir) / MANIFEST_FILE
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ReportError(f"{report_dir}: нет {MANIFEST_FILE} — сначала build") from None
    except json.JSONDecodeError as exc:
        raise ReportError(f"{path}: повреждён ({exc.msg})") from None
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        raise ReportError(f"{path}: не манифест отчёта ({FORMAT})")
    return manifest


def save_manifest(report_dir: Path, manifest: Mapping[str, Any]) -> None:
    """Атомарно: сбой посреди записи не оставит полуфайл и не потеряет журнал отправки."""
    path = Path(report_dir) / MANIFEST_FILE
    temporary = path.with_name(f".{MANIFEST_FILE}.tmp")
    temporary.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                         encoding="utf-8")
    os.replace(temporary, path)


# -- Сборка ----------------------------------------------------------------------


def _has_graphics() -> bool:
    return all(importlib.util.find_spec(name) is not None for name in ("matplotlib", "PIL"))


def _prepare_out_dir(out_dir: Path, force: bool) -> None:
    """Не затираем чужое: каталог пуст, либо в нём наш отчёт (с журналом — только --force)."""
    if not out_dir.exists():
        out_dir.mkdir(parents=True)
        return
    manifest_path = out_dir / MANIFEST_FILE
    if not manifest_path.is_file():
        if any(out_dir.iterdir()):
            raise ReportError(f"{out_dir}: каталог не пуст и в нём нет отчёта — "
                              "укажите другой --out")
        return
    old = load_manifest(out_dir)
    if old.get("deliveries") and not force:
        raise ReportError(f"{out_dir}: этот отчёт уже отправлялся (журнал в {MANIFEST_FILE}); "
                          "пересборка потеряет журнал — другой --out или --force")
    for figure in old.get("figures", []):
        report_path(out_dir, figure.get("file")).unlink(missing_ok=True)


def _render_figures(spec: Mapping[str, Any], base_dir: Path, out_dir: Path) -> list[dict]:
    """Картинки в out_dir/figures; при сбое уже нарисованное удаляется (без полуотчёта)."""
    import b24_report_render as render  # только здесь нужен matplotlib

    figures_dir = out_dir / FIGURES_DIR
    figures_dir.mkdir(exist_ok=True)
    figures: list[dict] = []
    for number, fig in enumerate(spec.get("figures", []), 1):
        fig_id = fig.get("id", f"fig{number:02d}")
        relative = f"{FIGURES_DIR}/{number:02d}-{fig['type']}-{fig_id}.png"
        path = out_dir / relative
        try:
            render.render_figure(fig, path, base_dir)
        except (render.RenderError, ValueError, OSError) as exc:
            for created in [*(out_dir / f["file"] for f in figures), path]:
                created.unlink(missing_ok=True)
            if not any(figures_dir.iterdir()):
                figures_dir.rmdir()
            raise ReportError(f"рис. {number} «{fig['title']}»: {exc}") from None
        figures.append({"id": fig_id, "type": fig["type"], "title": fig["title"],
                        "file": relative, "bytes": path.stat().st_size, "sha256": _sha256(path)})
    return figures


def _report_id(spec: Mapping[str, Any], figures: Iterable[Mapping[str, Any]]) -> str:
    """Один и тот же отчёт — один и тот же id (по спецификации и картинкам)."""
    digest = hashlib.sha256(json.dumps(spec, ensure_ascii=False, sort_keys=True).encode())
    for figure in figures:
        digest.update(figure["sha256"].encode())
    return digest.hexdigest()[:10]


def _write_outputs(out_dir: Path, message: str, attach: Any) -> dict[str, Any]:
    try:
        sizes = b24_chat.check_message(message, attach)
    except BitrixError as exc:
        raise ReportError(f"отчёт не пройдёт ограничения чата: {exc.description}") from None
    (out_dir / MESSAGE_FILE).write_text(message, encoding="utf-8")
    (out_dir / ATTACH_FILE).write_text(json.dumps(attach, ensure_ascii=False, indent=2) + "\n",
                                       encoding="utf-8")
    blocks = len(attach["BLOCKS"]) if attach else 0
    return {"message": {"file": MESSAGE_FILE, "chars": sizes["message_chars"],
                        "sha256": _sha256(out_dir / MESSAGE_FILE)},
            "attach": {"file": ATTACH_FILE, "chars": sizes["attach_chars"], "blocks": blocks,
                       "sha256": _sha256(out_dir / ATTACH_FILE)}}


def _build_here(spec_path: Path, out_dir: Path, force: bool) -> dict[str, Any]:
    spec = load_spec(spec_path)
    _prepare_out_dir(out_dir, force)
    figures = _render_figures(spec, spec_path.parent, out_dir)
    report_id = _report_id(spec, figures)
    figures = [{**fig, "upload_name": f"{report_id}-{Path(fig['file']).name}",
                "caption": figure_caption(spec["figures"][n - 1])}
               for n, fig in enumerate(figures, 1)]
    outputs = _write_outputs(out_dir, compose_message(spec, figures), compose_attach(spec))
    manifest = {"format": FORMAT, "report_id": report_id, "title": spec["title"],
                "date": report_date(spec), "built_at": _now(), "spec": str(spec_path),
                "figures": figures, **outputs, "deliveries": {}}
    save_manifest(out_dir, manifest)
    return manifest


def _build_in_graphics_python(
    spec_path: Path, out_dir: Path, force: bool, python: str | None
) -> dict[str, Any]:
    if os.environ.get(_NO_DELEGATE_ENV):
        raise ReportError(f"в {sys.executable} нет matplotlib/Pillow — сборка невозможна")
    exe = python or os.environ.get(GRAPHICS_PYTHON_ENV) or DEFAULT_GRAPHICS_PYTHON
    if not Path(exe).is_file():
        raise ReportError(f"в {sys.executable} нет matplotlib, а графического питона {exe} нет; "
                          f"укажите его в {GRAPHICS_PYTHON_ENV} или --python")
    command = [exe, str(Path(__file__).resolve()), "build", str(spec_path), "--out", str(out_dir)]
    # сборке сеть не нужна — адрес вебхука дочернему процессу не передаём
    env = {k: v for k, v in os.environ.items() if k != WEBHOOK_ENV}
    done = subprocess.run([*command, *(["--force"] if force else [])], capture_output=True,
                          text=True, timeout=BUILD_TIMEOUT_S, check=False,
                          env={**env, _NO_DELEGATE_ENV: "1"}, cwd=Path(__file__).resolve().parent)
    if done.returncode != 0:
        details = (done.stderr or done.stdout).strip()[-800:]
        raise ReportError(f"сборка в {exe} не удалась: {details}")
    return load_manifest(out_dir)


def build_report(
    spec_path: str | Path, out_dir: str | Path, *, force: bool = False, python: str | None = None
) -> dict[str, Any]:
    """Собрать каталог отчёта. Без matplotlib в текущем питоне — сборка в графическом."""
    spec_file, target = Path(spec_path).resolve(), Path(out_dir).resolve()
    if _has_graphics():
        return _build_here(spec_file, target, force)
    return _build_in_graphics_python(spec_file, target, force, python)


# -- Отправка ----------------------------------------------------------------------


@dataclass(frozen=True)
class Item:
    key: str
    kind: str  # "figure" | "message"
    label: str
    figure: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class PostContext:
    report_dir: Path
    transport: b24_chat.Transport
    task: Mapping[str, Any]
    task_id: str
    chat_id: int
    message: str
    attach: Any
    allowed: frozenset[str] = frozenset()  # явное разрешение владельца (--allow-participants)


def plan_items(manifest: Mapping[str, Any]) -> list[Item]:
    figures = [Item(f"figure:{fig['id']}", "figure", f"рис. {n} «{fig['title']}»", fig)
               for n, fig in enumerate(manifest["figures"], 1)]
    # Текст первым, картинки за ним: читатель идёт сверху вниз и сначала должен увидеть, о чём речь.
    return [Item("message", "message", "сообщение (текст + вложение)"), *figures]


def _check_integrity(report_dir: Path, manifest: Mapping[str, Any]) -> tuple[str, Any]:
    """Отправляем ровно то, что собрали: файлы не должны меняться после build."""
    entries = [*manifest["figures"], manifest["message"], manifest["attach"]]
    for entry in entries:
        path = report_path(report_dir, entry.get("file"))
        if not path.is_file() or _sha256(path) != entry.get("sha256"):
            raise ReportError(f"{path}: файл изменён или пропал после сборки — пересоберите отчёт")
    message = report_path(report_dir, manifest["message"]["file"]).read_text(encoding="utf-8")
    attach = json.loads(report_path(report_dir, manifest["attach"]["file"]).read_text(
        encoding="utf-8"))
    return message, attach


def _delivery(manifest: Mapping[str, Any], task_id: str) -> dict[str, Any]:
    return dict(manifest.get("deliveries", {}).get(task_id) or {})


def _with_state(
    manifest: Mapping[str, Any], task_id: str, chat_id: int, key: str | None, state: Any
) -> dict[str, Any]:
    """Новый манифест с обновлённым журналом отправки (исходный не меняется)."""
    delivery = _delivery(manifest, task_id)
    items = dict(delivery.get("items", {}))
    if key is not None:
        items[key] = state
    updated = {**delivery, "task_id": task_id, "chat_id": chat_id, "items": items,
               "started_at": delivery.get("started_at") or _now(), "updated_at": _now()}
    return {**manifest, "deliveries": {**manifest.get("deliveries", {}), task_id: updated}}


def _figure_keys(item: Item) -> dict[str, Any]:
    """Чем картинка опознаётся в журнале: имя загрузки и sha256 (вместе с ID Диска)."""
    figure = item.figure or {}
    return {"upload_name": figure.get("upload_name"), "sha256": figure.get("sha256")}


def _journal_state(item: Item, state: Mapping[str, Any]) -> dict[str, Any]:
    """Состояние пункта из manifest; ID файлов — только если запись о той же картинке.

    Журнал — локальный файл: ID Диска из записи о другой сборке (или подделанной)
    не используем ни для продолжения отката, ни для поиска в чате.
    """
    clean = dict(state)
    if item.kind == "figure" and any(clean.get(key) != value
                                     for key, value in _figure_keys(item).items()):
        for key in ("disk_file_id", "file_ids"):
            clean.pop(key, None)
    return clean


def _send_item(ctx: PostContext, item: Item, state: Mapping[str, Any]) -> dict[str, Any]:
    if item.kind == "message":
        result = b24_chat.chat_post(ctx.transport, ctx.task, ctx.message, ctx.attach,
                                    dry_run=False, read_back=False,
                                    allowed_participants=ctx.allowed)
        return {"status": SENT, "message_id": result["message_id"], "sent_at": _now()}
    figure = item.figure or {}
    resume = state.get("disk_file_id") if state.get("status") == PARTIAL else None
    result = b24_chat.file_upload(
        ctx.transport, ctx.task, report_path(ctx.report_dir, figure["file"]), figure["caption"],
        dry_run=False, read_back=False, upload_name=figure["upload_name"],
        disk_file_id=resume, allowed_participants=ctx.allowed, within=ctx.report_dir)
    carried = {"resume_refused": state["resume_refused"]} if "resume_refused" in state else {}
    return {"status": SENT, "via": result["via"], "message_id": result["message_id"],
            "file_ids": result["file_ids"], "disk_file_id": result["disk_file_id"],
            "file_name": result["file_name"], **_figure_keys(item), **carried,
            "sent_at": _now()}


def _attempt(ctx: PostContext, item: Item, state: Mapping[str, Any]) -> dict[str, Any]:
    """Одна попытка записи → новое состояние пункта (ошибка записи тоже состояние).

    Продолжение отката (partial), где файл на Диске не прошёл check_disk_file, —
    отказ прикреплять этот ID и новая загрузка той же картинки.
    """
    state = _journal_state(item, state)
    try:
        try:
            return _send_item(ctx, item, state)
        except b24_chat.ChatError as exc:
            if exc.code != b24_chat.DISK_FILE_MISMATCH:
                raise
            refused = {"disk_file_id": state.get("disk_file_id"), "reason": exc.description,
                       "at": _now()}
            state = {**{k: v for k, v in state.items() if k != "disk_file_id"},
                     "status": FAILED, "resume_refused": refused}
            return _send_item(ctx, item, state)  # не partial → загрузка заново
    except b24_chat.WriteUncertain as exc:
        return {**state, "status": UNCERTAIN, "error": exc.description, "at": _now()}
    except b24_chat.PartialUpload as exc:
        return {**state, **_figure_keys(item), "status": PARTIAL,
                "disk_file_id": exc.disk_file_id, "error": exc.description, "at": _now()}
    except b24_chat.GuardRefusal:
        raise
    except BitrixError as exc:
        return {**state, "status": FAILED, "error": f"{exc.code}: {exc.description}",
                "at": _now()}


def _found_in_chat(history: Mapping[str, Any], item: Item, state: Mapping[str, Any],
                   message: str) -> Mapping[str, Any] | None:
    """Пункт с потерянным ответом: вдруг он уже в чате? Тогда повтор не нужен."""
    if item.kind == "message":
        return b24_chat.find_message(history, text=message)
    ids = [*state.get("file_ids", []), state.get("disk_file_id")]
    return b24_chat.find_message(history, file_ids=[i for i in ids if i],
                                 file_name=(item.figure or {}).get("upload_name"))


def _recover(ctx: PostContext, items: list[Item], manifest: dict, emit: Emit) -> dict:
    """Перед повтором сверить с чатом всё, что в прошлый раз ушло с потерянным ответом."""
    delivery_items = _delivery(manifest, ctx.task_id).get("items", {})
    doubtful = [item for item in items
                if delivery_items.get(item.key, {}).get("status") in (UNCERTAIN, PARTIAL)]
    if not doubtful:
        return manifest
    history = b24_chat.chat_history(ctx.transport, ctx.chat_id)
    for item in doubtful:
        state = _journal_state(item, delivery_items[item.key])
        found = _found_in_chat(history, item, state, ctx.message)
        if found:
            emit(f"  {item.label}: уже в чате (сообщение {found.get('id')}) — повтор не нужен")
            recovered = {**state, "status": SENT, "message_id": b24_chat.as_int(found.get("id")),
                         "recovered_at": _now()}
            manifest = _with_state(manifest, ctx.task_id, ctx.chat_id, item.key, recovered)
    return manifest


def _verify_all(ctx: PostContext, items: list[Item], manifest: dict) -> tuple[dict, list[str]]:
    history = b24_chat.chat_history(ctx.transport, ctx.chat_id)
    states = _delivery(manifest, ctx.task_id).get("items", {})
    missing = []
    for item in items:
        state = states[item.key]
        figure = item.figure or {}
        check = b24_chat.verify_in_history(
            history, message_id=state.get("message_id"), file_ids=state.get("file_ids", []),
            file_name=state.get("file_name") or figure.get("upload_name"),
            text=ctx.message if item.kind == "message" else None)
        if not check["verified"]:
            missing.append(item.label)
        checked = {**state, "verified": check["verified"], "verified_at": _now()}
        manifest = _with_state(manifest, ctx.task_id, ctx.chat_id, item.key, checked)
    return manifest, missing


def _refreshed(ctx: PostContext) -> PostContext:
    """Задача заново (tasks.task.get): состав или статус мог смениться посреди отправки.

    Проверка правила владельца (с тем же разрешением) идёт внутри chat_post /
    file_upload по этим свежим данным; сменился чат — стоп.
    """
    task = b24_chat.get_task(ctx.transport, ctx.task_id)
    chat_id = b24_chat.task_chat_id(task)
    if chat_id != ctx.chat_id:
        raise ReportError(f"у задачи №{ctx.task_id} сменился чат посреди отправки "
                          f"({ctx.chat_id} → {chat_id}) — остановлено, проверьте вручную")
    return replace(ctx, task=task)


def _deliver(ctx: PostContext, manifest: dict, emit: Emit) -> tuple[dict, int]:
    items = plan_items(manifest)
    manifest = _recover(ctx, items, manifest, emit)
    save_manifest(ctx.report_dir, manifest)
    for item in items:
        state = _delivery(manifest, ctx.task_id).get("items", {}).get(item.key, {})
        if state.get("status") == SENT:
            emit(f"  {item.label}: уже отправлено ранее — пропуск")
            continue
        ctx = _refreshed(ctx)
        new_state = _attempt(ctx, item, state)
        manifest = _with_state(manifest, ctx.task_id, ctx.chat_id, item.key, new_state)
        save_manifest(ctx.report_dir, manifest)
        if new_state["status"] != SENT:
            emit(f"  {item.label}: {new_state['status']} — {new_state.get('error', '')}")
            emit("Отправка остановлена; журнал — в manifest.json. Повторный post продолжит "
                 "с этого места и не продублирует уже ушедшее.")
            return manifest, EXIT_INCOMPLETE
        emit(f"  {item.label}: отправлено (сообщение {new_state.get('message_id')})")
    manifest, missing = _verify_all(ctx, items, manifest)
    save_manifest(ctx.report_dir, manifest)
    if missing:
        emit("Запись прошла, но в чате НЕ видно: " + "; ".join(missing)
             + ". Не повторяйте вслепую — посмотрите чат задачи.")
        return manifest, EXIT_INCOMPLETE
    emit("Проверено чтением чата (im.dialog.messages.get): всё на месте.")
    return manifest, EXIT_OK


def _bump_text(manifest: Mapping[str, Any]) -> str:
    return f"Отчёт «{manifest['title']}» в чате задачи ({len(manifest['figures'])} рис.)."


def _check_bump(transport: b24_chat.Transport, task: Mapping[str, Any], task_id: str,
                manifest: Mapping[str, Any], today: Date | str, report_dir: Path) -> None:
    """Блок описания — сухим прогоном ДО первой записи в чат: отказ после отправки оставил бы
    отчёт в чате без блока (STRAY_BLOCK, BLOCK_DUPLICATED видны уже по задаче с шага 0)."""
    try:
        b24_chat.description_block_update(transport, task, today, _bump_text(manifest),
                                          snapshot_dir=report_dir / SNAPSHOTS_DIR, dry_run=True)
    except BitrixError as exc:
        raise ReportError(f"описание задачи №{task_id}: {exc.code}: {exc.description} Отчёт в "
                          "чат не отправлен: наведите порядок в описании или отправьте без "
                          "--bump.") from None


def _bump(ctx: PostContext, manifest: dict, today: Date | str, emit: Emit) -> tuple[dict, int]:
    try:
        result = b24_chat.description_block_update(
            ctx.transport, ctx.task, today, _bump_text(manifest),
            snapshot_dir=ctx.report_dir / SNAPSHOTS_DIR, dry_run=False)
        state, code = {"status": SENT, "snapshot": result.get("snapshot"), "at": _now()}, EXIT_OK
        emit("  описание: блок «- Последнее обновление -» обновлён и сверен")
    except BitrixError as exc:
        state = {"status": FAILED, "error": f"{exc.code}: {exc.description}", "at": _now()}
        code = EXIT_INCOMPLETE
        emit(f"  описание: {state['error']}")
        emit("  Отчёт в чате отправлен и сверен; блок в описании не записан. Повторный post --send "
             "--bump допишет только блок.")
    delivery = {**_delivery(manifest, ctx.task_id), "bump": state}
    return {**manifest, "deliveries": {**manifest["deliveries"], ctx.task_id: delivery}}, code


def _lock_owner_alive(lock: Path) -> bool:
    try:
        pid = int(lock.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@contextmanager
def send_lock(report_dir: Path) -> Iterator[None]:
    """Один post --send на каталог: два одновременных запуска задублировали бы отправку."""
    lock = Path(report_dir) / LOCK_FILE
    try:
        handle = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        if _lock_owner_alive(lock):
            raise ReportError(f"{lock}: отправка этого отчёта уже идёт в другом процессе") from None
        lock.unlink(missing_ok=True)  # хозяин замка умер — замок ничей
        handle = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        os.write(handle, str(os.getpid()).encode("ascii"))
        os.close(handle)
        yield
    finally:
        lock.unlink(missing_ok=True)


def _check_scope(bump: bool, allowed: frozenset[str]) -> None:
    """Разрешение — только на сообщения в чате: описание такой задачи не правим."""
    if allowed and bump:
        raise ReportError(_BUMP_WITH_PERMISSION)


def send_report(
    report_dir: Path, task_id: str, transport: b24_chat.Transport, *, bump: bool = False,
    today: Date | str | None = None, emit: Emit = print,
    allowed_participants: Any = b24_chat.NO_PERMISSION,
) -> int:
    """Запись отчёта в чат задачи (вызывать только после «да» владельца).

    allowed_participants — явное разрешение владельца (флаг --allow-participants):
    задача, где кроме 41 ровно эти участники; только чат, без bump.
    """
    allowed = b24_chat.parse_participants(allowed_participants)
    _check_scope(bump, allowed)
    with send_lock(report_dir):
        return _send_locked(report_dir, task_id, transport, bump=bump, today=today,
                            allowed=allowed, emit=emit)


def _permission_text(entry: Mapping[str, Any]) -> str:
    roles = "; ".join(f"{name}: {', '.join(ids)}" for name, ids in entry["roles"].items())
    source = entry.get("grant") or {}
    until = f", по {source['until']}" if source.get("until") else ""
    return (f"кроме {b24_chat.OWNER_ID} в задаче ровно {', '.join(entry['participants'])} "
            f"({roles}) — по разрешению владельца ({entry['granted_by']}{until}); "
            f"исполнитель {b24_chat.OWNER_ID}, состав и роли совпали точно")


def _announce_guard(
    ctx: PostContext, manifest: dict, roles: Mapping[str, Any],
    grant: b24_chat.Grant | None, emit: Emit,
) -> dict:
    """Итог проверки участников — в вывод; разрешение владельца — ещё и в журнал."""
    record = b24_chat.permission_record(roles, grant)
    if not record:
        emit(f"Задача №{ctx.task_id} → чат {ctx.chat_id}: проверка участников пройдена.")
        return manifest
    entry = {**record, "granted_by": GRANTED_BY_FLAG, "at": _now()}
    emit(f"Задача №{ctx.task_id} → чат {ctx.chat_id}: {_permission_text(entry)}.")
    delivery = _delivery(manifest, ctx.task_id)
    updated = {**delivery, "permissions": [*delivery.get("permissions", []), entry]}
    return {**manifest, "deliveries": {**manifest.get("deliveries", {}), ctx.task_id: updated}}


def _send_locked(
    report_dir: Path, task_id: str, transport: b24_chat.Transport, *, bump: bool,
    today: Date | str | None, allowed: frozenset[str], emit: Emit,
) -> int:
    manifest = load_manifest(report_dir)
    message, attach = _check_integrity(report_dir, manifest)
    task = b24_chat.get_task(transport, task_id)
    roles, grant = b24_chat.check_task(task, allowed_participants=allowed)
    chat_id = b24_chat.task_chat_id(task)
    known_chat = _delivery(manifest, task_id).get("chat_id")
    if known_chat and int(known_chat) != chat_id:
        raise ReportError(f"у задачи №{task_id} сменился чат ({known_chat} → {chat_id}) — "
                          "журнал отправки не подходит, проверьте вручную")
    if bump:
        _check_bump(transport, task, task_id, manifest, today or Date.today(), report_dir)
    ctx = PostContext(report_dir, transport, task, task_id, chat_id, message, attach, allowed)
    manifest = _announce_guard(ctx, _with_state(manifest, task_id, chat_id, None, None), roles,
                               grant, emit)
    manifest, code = _deliver(ctx, manifest, emit)
    if code == EXIT_OK and bump:
        manifest, code = _bump(ctx, manifest, today or Date.today(), emit)
        save_manifest(report_dir, manifest)
    return code


def _guard_step(allowed: frozenset[str]) -> str:
    owner = b24_chat.OWNER_ID
    if not allowed:
        return f"проверка участников (только {owner}, не статус 6)"
    return (f"проверка участников: исполнитель {owner}, кроме {owner} — ровно "
            f"{', '.join(b24_chat.sort_ids(allowed))} с ролями из записи владельца "
            f"(grants.json, выбрана флагом {ALLOW_FLAG}; лишний, недостающий или другая "
            "роль — отказ), не статус 6")


def _grant_line(task_id: str, allowed: frozenset[str]) -> str:
    """Есть ли запись владельца для отправки по разрешению (без сети, только grants.json)."""
    try:
        grant = b24_chat.select_grant(task_id, allowed)
    except b24_chat.GuardRefusal as exc:
        return f"   ВНИМАНИЕ: {exc.description} Отправка с --send будет отклонена (код 3)."
    roles = "; ".join(f"{name}: {', '.join(ids)}" for name, ids in grant.roles.items())
    note = f" — {grant.note}" if grant.note else ""
    return (f"   разрешение владельца: {grant.source}, №{grant.task}: {roles}, по "
            f"{grant.until:%d.%m.%Y}{note}")


def _send_flags(bump: bool, allowed: frozenset[str]) -> str:
    flags = [" --bump"] if bump else []
    if allowed:
        flags.append(f" {ALLOW_FLAG} {','.join(b24_chat.sort_ids(allowed))}")
    return "".join(flags)


def print_plan(
    report_dir: Path, task_id: str, *, bump: bool = False, emit: Emit = print,
    allowed_participants: Any = b24_chat.NO_PERMISSION,
) -> int:
    """Сухой прогон: что будет отправлено. Ни одного сетевого запроса."""
    allowed = b24_chat.parse_participants(allowed_participants)
    _check_scope(bump, allowed)
    manifest = load_manifest(report_dir)
    _check_integrity(report_dir, manifest)
    states = _delivery(manifest, task_id).get("items", {})
    emit(f"План отправки отчёта «{manifest['title']}» ({manifest['report_id']}) в задачу "
         f"№{task_id} — СУХОЙ ПРОГОН, в сеть ничего не уходит.")
    emit(f"0. tasks.task.get({task_id}) → {_guard_step(allowed)} → chatId")
    if allowed:
        emit(_grant_line(task_id, allowed))
    emit("   перед каждой картинкой и сообщением — tasks.task.get и та же проверка заново")
    number = 0
    for number, item in enumerate(plan_items(manifest), 1):
        state = states.get(item.key, {})
        if state.get("status") == SENT:
            emit(f"{number}. уже отправлено: {item.label} (сообщение {state.get('message_id')})")
            continue
        emit(f"{number}. {_step_text(manifest, item, state)}")
        if state.get("status") in (UNCERTAIN, PARTIAL, FAILED):
            emit(f"   в прошлый раз: {state['status']} — {state.get('error', '')}; "
                 "перед повтором — поиск в чате")
    emit(f"{number + 1}. im.dialog.messages.get: сверка, что всё видно в чате")
    if bump:
        emit(f"{number + 2}. tasks.task.update: блок «- Последнее обновление ДД.ММ.ГГГГ -» "
             "в конце описания (снимок → запись → сверка прежнего текста)")
    emit(f"Отправить: {Path(sys.executable).name} b24_report.py post {report_dir} "
         f"--task {task_id} --send{_send_flags(bump, allowed)}")
    return EXIT_OK


def _step_text(manifest: Mapping[str, Any], item: Item, state: Mapping[str, Any]) -> str:
    if state.get("status") == PARTIAL:
        disk_id = _journal_state(item, state).get("disk_file_id")
        if disk_id:
            return (f"im.disk.file.commit: {item.label} — файл уже на Диске чата "
                    f"(ID {disk_id}), только прикрепить; перед этим disk.file.get — имя, "
                    "размер, папка чата (не сошлось — загрузка заново)")
        return (f"{item.label}: запись журнала об откате не про эту картинку (имя или sha256 "
                "не совпали) — ID Диска не используется, загрузка заново")
    if item.kind == "message":
        attach = manifest["attach"]
        return (f"im.message.add: текст {manifest['message']['chars']} из "
                f"{b24_chat.MESSAGE_MAX_CHARS} знаков + ATTACH {attach['chars']} "
                f"(< {b24_chat.ATTACH_MAX_CHARS}), блоков: {attach['blocks']}")
    figure = item.figure or {}
    return (f"{b24_chat.UPLOAD_V2}: {figure['file']} → «{figure['upload_name']}», "
            f"{figure['bytes'] // 1024 + 1} КБ; при «метод не найден» — "
            f"{' → '.join(b24_chat.LEGACY_UPLOAD_CHAIN)}")


# -- CLI -----------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="b24_report.py", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("build", help="собрать каталог отчёта (без сети)")
    build.add_argument("spec", help="спецификация отчёта (JSON)")
    build.add_argument("--out", required=True, help="каталог отчёта")
    build.add_argument("--force", action="store_true",
                       help="пересобрать поверх отчёта с журналом отправки")
    build.add_argument("--python", help=f"графический питон (иначе {GRAPHICS_PYTHON_ENV} "
                                        f"или {DEFAULT_GRAPHICS_PYTHON})")
    post = commands.add_parser("post", help="план отправки; с --send — запись в чат задачи")
    post.add_argument("report_dir", help="каталог, собранный командой build")
    post.add_argument("--task", required=True, help="номер задачи")
    post.add_argument("--send", action="store_true", help="ЗАПИСАТЬ (иначе только план)")
    post.add_argument("--bump", action="store_true",
                      help="после отправки обновить блок «- Последнее обновление -» в описании")
    post.add_argument("--date", help="дата блока для --bump (ДД.ММ.ГГГГ, по умолчанию сегодня)")
    post.add_argument(ALLOW_FLAG, dest="allow_participants", type=_allowed_arg,
                      default=b24_chat.NO_PERMISSION, metavar="ID,ID,…",
                      help="выбрать разрешение владельца из grants.json (его вносит сам "
                           "владелец) для задачи --task: состав в флаге = состав записи; в "
                           "задаче исполнитель 41, остальные РОВНО как в записи по ролям "
                           "(иначе и при статусе 6 — отказ); только чат, без --bump")
    return parser


def _allowed_arg(text: str) -> frozenset[str]:
    """--allow-participants 23,24,40 → frozenset; ошибка — сообщение argparse (код 2)."""
    try:
        allowed = b24_chat.parse_participants(text)
    except BitrixError as exc:
        raise argparse.ArgumentTypeError(exc.description) from None
    if not allowed:
        raise argparse.ArgumentTypeError("пустой список: без разрешения флаг не нужен")
    return allowed


def _run(args: argparse.Namespace, transport_factory: Callable[[], Any], emit: Emit) -> int:
    if args.command == "build":
        manifest = build_report(args.spec, args.out, force=args.force, python=args.python)
        emit(f"Собрано: {Path(args.out).resolve()} — {len(manifest['figures'])} рис., текст "
             f"{manifest['message']['chars']} знаков, ATTACH {manifest['attach']['chars']}")
        return EXIT_OK
    report_dir = Path(args.report_dir).resolve()
    task_id = b24_chat.normalize_task_id(args.task)
    if args.date:
        format_block_date(args.date)  # ошибка в дате — до любой записи, а не после картинок
    allowed = args.allow_participants
    if not args.send:
        return print_plan(report_dir, task_id, bump=args.bump, emit=emit,
                          allowed_participants=allowed)
    return send_report(report_dir, task_id, transport_factory(), bump=args.bump,
                       today=args.date, emit=emit, allowed_participants=allowed)


def main(
    argv: list[str] | None = None, *, transport_factory: Callable[[], Any] | None = None,
    emit: Emit = print,
) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "post" and args.allow_participants and args.bump:
        parser.error(_BUMP_WITH_PERMISSION)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")
    factory = transport_factory or b24_chat.transport_from_env
    try:
        return _run(args, factory, emit)
    except b24_chat.GuardRefusal as exc:
        print(f"ОТКАЗ: {exc.description}", file=sys.stderr)
        return EXIT_REFUSED
    except (ReportError, BitrixError, OSError, subprocess.TimeoutExpired) as exc:
        text = exc.description if isinstance(exc, BitrixError) else str(exc)
        print(f"ОШИБКА: {redact_webhook(text)}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())

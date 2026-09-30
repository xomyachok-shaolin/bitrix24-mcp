#!/usr/bin/env python3
"""Запись в ЧАТ задачи Битрикс24 по правилам владельца (см. CLAUDE.md).

Почему чат, а не комментарии: task.comment.add пишет в форум, которого нет в
интерфейсе, а task.commentitem.* отвечает успехом и ничего не делает. Человек
видит чат задачи: im.message.add(DIALOG_ID="chat{chatId}"), chatId — из
tasks.task.get. Подтверждение записи — только чтение того же канала
(im.dialog.messages.get).

Единая точка входа; реализация разложена по модулям:
  b24_transport   — JsonTransport (чтение с повтором, запись без), ошибки, вебхук;
  b24_guard       — owner_only_guard («только 41», не статус 6), task_chat_id;
  b24_description — description_block_update (блок «- Последнее обновление -»);
  b24_chat        — chat_read / chat_post / file_upload / verify_posted.

Все функции записи по умолчанию dry_run=True: возвращают, что БЫЛО БЫ
отправлено, и не делают ни одного сетевого запроса.

allowed_participants у функций записи — выбор разрешения владельца: запись
в grants.json, которую владелец вносит сам (b24_guard.load_grants); проходит
задача, где исполнитель 41, а остальные участники по ролям РОВНО как в записи.
По умолчанию пусто — только задачи «41 и больше никого». Запись по разрешению
возвращает поле permission: кто разрешён, в каких полях задачи и по какой записи.
Файлы в такой чат — только из каталога отчёта (within).
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Collection, Iterable, Mapping

from b24_description import (  # noqa: F401  (реэкспорт — публичный API модуля)
    check_no_long_dashes,
    compose_description,
    description_block_update,
    hash_to_numero,
)
from b24_guard import (  # noqa: F401
    NO_PERMISSION,
    OWNER_ID,
    Grant,
    as_int,
    as_list,
    check_task,
    dialog_id,
    get_task,
    load_grants,
    normalize_task_id,
    owner_only_guard,
    parse_participants,
    permission_fields,
    permission_record,
    select_grant,
    sort_ids,
    task_chat_id,
    task_id_of,
    user_id,
)
from b24_tasks import BitrixError
from b24_transport import (  # noqa: F401
    ChatError,
    ConfigError,
    GuardRefusal,
    JsonTransport,
    LimitExceeded,
    PartialUpload,
    Transport,
    TransportError,
    VerificationFailed,
    WriteUncertain,
    is_method_not_found,
    transport_from_env,
    webhook_base_from_env,
)

__all__ = [
    # транспорт и ошибки (b24_transport)
    "Transport", "JsonTransport", "transport_from_env", "webhook_base_from_env",
    "ChatError", "ConfigError", "GuardRefusal", "LimitExceeded", "TransportError",
    "WriteUncertain", "PartialUpload", "VerificationFailed", "is_method_not_found",
    # задача и правило владельца (b24_guard)
    "OWNER_ID", "get_task", "owner_only_guard", "check_task", "task_chat_id", "task_id_of",
    "normalize_task_id", "dialog_id", "as_int", "as_list", "user_id",
    "NO_PERMISSION", "Grant", "load_grants", "select_grant", "parse_participants",
    "permission_record", "permission_fields", "sort_ids",
    # описание задачи (b24_description)
    "description_block_update", "compose_description", "hash_to_numero",
    # чат (этот модуль)
    "MESSAGE_MAX_CHARS", "ATTACH_MAX_CHARS", "FILE_MAX_BYTES", "UPLOAD_V2",
    "LEGACY_UPLOAD_CHAIN", "check_message", "validate_attach", "attach_size",
    "coerce_attach", "chat_read", "chat_history", "find_message", "verify_in_history",
    "verify_posted", "already_in_chat", "chat_post", "file_upload", "load_upload",
    "UploadSource", "DISK_FILE_MISMATCH", "check_disk_file",
    "plain_text", "same_file_name",
]

log = logging.getLogger(__name__)

MESSAGE_MAX_CHARS = 20_000  # длиннее — Б24 молча режет и дописывает «(...)»
ATTACH_MAX_CHARS = 60_000  # сериализованный ATTACH должен быть КОРОЧЕ (ATTACH_OVERSIZE)
FILE_MAX_BYTES = 100 * 1024 * 1024  # im.v2.File.upload: не больше 100 МБ
CHAT_PAGE_LIMIT = 50  # im.dialog.messages.get: LIMIT не больше 50
VERIFY_DEPTH = 100  # сколько последних сообщений чата просматривать при сверке
DUPLICATE_DEPTH = 20  # среди скольких последних искать такое же сообщение/файл

ATTACH_BLOCK_TYPES = frozenset({"MESSAGE", "LINK", "GRID", "IMAGE", "FILE", "DELIMITER"})
GRID_DISPLAYS = frozenset({"ROW", "BLOCK", "LINE"})  # TABLE принимается, но не выводится
GRID_DEFAULT_DISPLAY = "BLOCK"

UPLOAD_V2 = "im.v2.File.upload"
LEGACY_UPLOAD_CHAIN = ("im.disk.folder.get", "disk.folder.uploadFile", "im.disk.file.commit")
DISK_FILE_MISMATCH = "DISK_FILE_MISMATCH"  # продолжение отката: файл Диска не тот
RESUME_CHECK = "disk.file.get: имя, размер и папка чата совпадают — иначе отказ"

_BBCODE_RE = re.compile(r"\[/?[A-Za-z]+(?:[= ][^\]]*)?\]")


# -- Проверка сообщения и вложения до отправки ---------------------------------


def _php_len(value: Any) -> int:
    """Длина PHP serialize(value) в байтах (так Б24 хранит параметры сообщения)."""
    if value is None:
        return 2  # N;
    if isinstance(value, bool):
        return 4  # b:1;
    if isinstance(value, int):
        return len(f"i:{value};")
    if isinstance(value, float):
        return len(f"d:{value!r};")
    if isinstance(value, str):
        size = len(value.encode("utf-8"))
        return len(f's:{size}:"";') + size
    if isinstance(value, Mapping):
        pairs = list(value.items())
    elif isinstance(value, (list, tuple)):
        pairs = list(enumerate(value))
    else:
        return _php_len(str(value))
    inner = sum(_php_key_len(key) + _php_len(item) for key, item in pairs)
    return len(f"a:{len(pairs)}:{{}}") + inner


def _php_key_len(key: Any) -> int:
    if isinstance(key, int) or (isinstance(key, str) and key.isdigit()):
        return len(f"i:{int(key)};")
    return _php_len(str(key))


def attach_size(attach: Any) -> int:
    """Размер ATTACH «в сериализованном виде».

    Как именно меряет портал, документация не говорит, поэтому берём худшее из
    двух: знаки компактного JSON и байты PHP serialize() (кириллица — 2 байта).
    Лучше отказать заранее, чем получить ATTACH_OVERSIZE после отправки картинок.
    """
    as_json = len(json.dumps(attach, ensure_ascii=False, separators=(",", ":")))
    return max(as_json, _php_len(attach))


def _attach_blocks(attach: Any) -> list[Any]:
    blocks = attach.get("BLOCKS") if isinstance(attach, Mapping) else attach
    if not isinstance(blocks, list) or not blocks:
        raise LimitExceeded("ATTACH: нужен непустой список блоков (BLOCKS)")
    return blocks


def _block_kind(number: int, block: Any) -> tuple[str, Any]:
    if not isinstance(block, Mapping) or len(block) != 1:
        raise LimitExceeded(f"ATTACH, блок {number}: ожидается объект с одним ключом — типом блока")
    ((kind, body),) = block.items()
    if kind not in ATTACH_BLOCK_TYPES:
        raise LimitExceeded(f"ATTACH, блок {number}: тип {kind!r} не поддержан; допустимы: "
                            f"{', '.join(sorted(ATTACH_BLOCK_TYPES))}")
    return kind, body


def _validate_grid(number: int, items: Any) -> None:
    if not isinstance(items, list) or not items or not all(isinstance(i, Mapping) for i in items):
        raise LimitExceeded(f"ATTACH, блок {number} (GRID): нужен непустой список элементов")
    displays = {str(item.get("DISPLAY") or GRID_DEFAULT_DISPLAY).upper() for item in items}
    if "TABLE" in displays:
        raise LimitExceeded(f"ATTACH, блок {number} (GRID): DISPLAY=TABLE не выводится "
                            "(веб его игнорирует) — используйте ROW, BLOCK или LINE")
    unknown = displays - GRID_DISPLAYS
    if unknown:
        raise LimitExceeded(f"ATTACH, блок {number} (GRID): неизвестный DISPLAY "
                            f"{', '.join(sorted(unknown))}; допустимы ROW, BLOCK, LINE")
    if len(displays) > 1:
        raise LimitExceeded(f"ATTACH, блок {number} (GRID): у всех элементов одного GRID "
                            f"должен быть одинаковый DISPLAY, а тут: {', '.join(sorted(displays))}")


def _validate_image(number: int, body: Any) -> None:
    for item in body if isinstance(body, list) else [body]:
        link = item.get("LINK") if isinstance(item, Mapping) else None
        if not isinstance(link, str) or not link.startswith(("http://", "https://")):
            raise LimitExceeded(f"ATTACH, блок {number} (IMAGE): LINK должен быть абсолютным "
                                "URL (http/https); локальную картинку отправьте file_upload")


def validate_attach(attach: Any) -> None:
    """Проверить структуру ATTACH: блоки MESSAGE/LINK/GRID/IMAGE/FILE/DELIMITER."""
    for number, block in enumerate(_attach_blocks(attach), 1):
        kind, body = _block_kind(number, block)
        if kind == "GRID":
            _validate_grid(number, body)
        elif kind == "IMAGE":
            _validate_image(number, body)


def coerce_attach(attach: Any) -> Any:
    """ATTACH можно передать объектом, списком блоков или JSON-строкой."""
    if not isinstance(attach, str):
        return attach
    try:
        return json.loads(attach)
    except json.JSONDecodeError as exc:
        raise LimitExceeded(f"ATTACH: строка не JSON ({exc.msg})") from None


def _strings(value: Any) -> Iterable[str]:
    """Все строки вложенной структуры (ATTACH): ключи не нужны — в чат уходят значения."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def check_message(text: str, attach: Any = None) -> dict[str, int]:
    """Проверить длины до отправки. Возвращает {"message_chars", "attach_chars"}."""
    if not isinstance(text, str):
        raise LimitExceeded("текст сообщения должен быть строкой")
    check_no_long_dashes(text, "текст сообщения")
    for value in _strings(attach):
        check_no_long_dashes(value, "ATTACH")
    if not text.strip() and attach is None:
        raise LimitExceeded("пустое сообщение: нет ни текста, ни ATTACH (MESSAGE_EMPTY)")
    if len(text) > MESSAGE_MAX_CHARS:
        raise LimitExceeded(f"текст {len(text)} знаков > {MESSAGE_MAX_CHARS}: Б24 молча обрежет "
                            "его и допишет «(...)». Сократите или разбейте на сообщения.")
    size = 0
    if attach is not None:
        validate_attach(attach)
        size = attach_size(attach)
        if size >= ATTACH_MAX_CHARS:
            raise LimitExceeded(f"ATTACH {size} знаков в сериализованном виде, а нужно "
                                f"меньше {ATTACH_MAX_CHARS} — портал отклонит сообщение "
                                "(ATTACH_OVERSIZE).")
    return {"message_chars": len(text), "attach_chars": size}


# -- Чтение чата и сверка ------------------------------------------------------


def chat_read(
    transport: Transport, chat_id: int, *, limit: int = 20,
    last_id: int | None = None, first_id: int | None = None,
) -> dict[str, Any]:
    """im.dialog.messages.get — тот самый канал, который видит человек."""
    params: dict[str, Any] = {"DIALOG_ID": dialog_id(chat_id),
                              "LIMIT": max(1, min(int(limit), CHAT_PAGE_LIMIT))}
    if last_id is not None:
        params["LAST_ID"] = int(last_id)
    if first_id is not None:
        params["FIRST_ID"] = int(first_id)
    result = transport.call("im.dialog.messages.get", params)
    data = result if isinstance(result, Mapping) else {}
    return {"chat_id": int(chat_id), "messages": as_list(data.get("messages")),
            "files": as_list(data.get("files")), "users": as_list(data.get("users"))}


def chat_history(
    transport: Transport, chat_id: int, *, depth: int = VERIFY_DEPTH
) -> dict[str, Any]:
    """Последние depth сообщений чата (страницами по 50, назад через LAST_ID)."""
    messages: list[Any] = []
    files: list[Any] = []
    last_id: int | None = None
    while len(messages) < depth:
        wanted = min(CHAT_PAGE_LIMIT, depth - len(messages))
        page = chat_read(transport, chat_id, limit=wanted, last_id=last_id)
        messages = [*messages, *page["messages"]]
        files = [*files, *page["files"]]
        ids = [i for i in (as_int(m.get("id")) for m in page["messages"]) if i]
        oldest = min(ids) if ids else None
        if len(page["messages"]) < wanted or oldest is None or oldest == last_id:
            break
        last_id = oldest
    return {"chat_id": int(chat_id), "messages": messages, "files": files}


def plain_text(text: str) -> str:
    """Текст без BBCode и лишних пробелов — для сравнения отправленного с прочитанным."""
    without_tags = _BBCODE_RE.sub(" ", str(text).replace("\r", ""))
    return " ".join(without_tags.split())


def _message_file_ids(message: Mapping[str, Any]) -> set[int]:
    params = message.get("params") or {}
    raw = params.get("FILE_ID") if isinstance(params, Mapping) else None
    values = as_list(raw) if isinstance(raw, (list, tuple, Mapping)) else [raw]
    return {i for i in (as_int(v) for v in values) if i}


def same_file_name(actual: Any, expected: str) -> bool:
    """Имя совпадает точно или с суффиксом « (N)» от generateUniqueName."""
    if not isinstance(actual, str) or not expected:
        return False
    stem, dot, ext = expected.rpartition(".")
    if not dot:
        stem, ext = expected, ""
    tail = rf"\.{re.escape(ext)}" if dot else ""
    return re.fullmatch(rf"{re.escape(stem)}(?: ?\(\d+\))?{tail}", actual) is not None


def _named_file_ids(history: Mapping[str, Any], file_name: str | None) -> set[int]:
    if not file_name:
        return set()
    named = (f for f in history.get("files") or []
             if isinstance(f, Mapping) and same_file_name(f.get("name"), file_name))
    return {i for i in (as_int(f.get("id")) for f in named) if i}


def find_message(
    history: Mapping[str, Any], *, message_id: int | None = None, file_ids: Iterable[int] = (),
    file_name: str | None = None, text: str | None = None,
) -> Mapping[str, Any] | None:
    """Найти сообщение: по id; иначе по id файла, по имени файла, по тексту."""
    messages = [m for m in history.get("messages") or [] if isinstance(m, Mapping)]
    if message_id:
        return next((m for m in messages if as_int(m.get("id")) == int(message_id)), None)
    for wanted in ({int(f) for f in file_ids if f}, _named_file_ids(history, file_name)):
        found = next((m for m in messages if wanted and wanted & _message_file_ids(m)), None)
        if found:
            return found
    target = plain_text(text) if text else ""
    if target:
        return next((m for m in messages if plain_text(m.get("text") or "") == target), None)
    return None


def verify_in_history(
    history: Mapping[str, Any], *, message_id: int | None = None, text: str | None = None,
    file_ids: Iterable[int] = (), file_name: str | None = None,
) -> dict[str, Any]:
    """Сверка по уже прочитанной истории чата (см. chat_history)."""
    wanted_files = [int(f) for f in file_ids if f]
    found = find_message(history, message_id=message_id, file_ids=wanted_files,
                         file_name=file_name, text=text)
    checked = len(history.get("messages") or [])
    if found is None:
        return {"verified": False, "message_id": message_id, "checked": checked,
                "reason": f"в последних {checked} сообщениях чата не найдено"}
    attached = _message_file_ids(found)
    has_file = not (wanted_files or file_name) or bool(
        attached & (set(wanted_files) | _named_file_ids(history, file_name)))
    text_ok = None if text is None else plain_text(found.get("text") or "") == plain_text(text)
    result: dict[str, Any] = {
        "verified": has_file, "message_id": as_int(found.get("id")), "checked": checked,
        "file_ids": sorted(attached), "text_matches": text_ok,
    }
    return result if has_file else {**result, "reason": "сообщение есть, но без нашего файла"}


def already_in_chat(
    transport: Transport, chat_id: int, *, text: str | None = None,
    file_name: str | None = None, depth: int = DUPLICATE_DEPTH,
) -> Mapping[str, Any] | None:
    """Такое сообщение/файл уже среди последних depth сообщений чата? (только чтение)

    Защита от дублей, когда вызов записи повторяют (клиент MCP по таймауту и т.п.).
    """
    history = chat_history(transport, chat_id, depth=depth)
    return find_message(history, text=text) if text else find_message(
        history, file_name=file_name)


def verify_posted(
    transport: Transport, chat_id: int, *, message_id: int | None = None, text: str | None = None,
    file_ids: Iterable[int] = (), file_name: str | None = None, depth: int = VERIFY_DEPTH,
) -> dict[str, Any]:
    """Прочитать чат (im.dialog.messages.get) и найти отправленное сообщение/файл."""
    history = chat_history(transport, chat_id, depth=depth)
    return verify_in_history(history, message_id=message_id, text=text,
                             file_ids=file_ids, file_name=file_name)


# -- Запись в чат ----------------------------------------------------------------


def chat_post(
    transport: Transport, task: Mapping[str, Any], text: str, attach: Any = None, *,
    dry_run: bool = True, read_back: bool = True,
    allowed_participants: Collection[Any] | str | None = NO_PERMISSION,
) -> dict[str, Any]:
    """Сообщение в чат задачи (im.message.add). По умолчанию — сухой прогон без сети.

    task — ответ tasks.task.get (нужны участники, статус и chatId).
    read_back — сразу прочитать чат и найти сообщение (подтверждение записи).
    allowed_participants — выбор разрешения владельца из grants.json (см.
    b24_guard.owner_only_guard); без записи владельца — отказ.
    """
    roles, grant = check_task(task, allowed_participants=allowed_participants)
    chat_id = task_chat_id(task)
    attach = coerce_attach(attach)
    sizes = check_message(text, attach)
    params: dict[str, Any] = {"DIALOG_ID": dialog_id(chat_id), "MESSAGE": text}
    if attach is not None:
        params["ATTACH"] = attach
    head = {"task_id": task_id_of(task), "chat_id": chat_id, **sizes,
            **permission_fields(roles, grant)}
    if dry_run:
        return {"dry_run": True, **head,
                "would_send": {"method": "im.message.add", "params": params}}
    message_id = as_int(transport.call("im.message.add", params, write=True))
    result: dict[str, Any] = {"dry_run": False, **head, "message_id": message_id}
    if read_back:
        result["verification"] = verify_posted(transport, chat_id, message_id=message_id,
                                               text=text)
    return result


@dataclass(frozen=True)
class UploadSource:
    path: Path
    name: str
    size: int
    sha256: str
    data: bytes = field(repr=False)

    def content_base64(self) -> str:
        """Base64 без префикса data:…;base64, — как требует im.v2.File.upload."""
        return base64.b64encode(self.data).decode("ascii")

    def describe(self) -> dict[str, Any]:
        return {"path": str(self.path), "name": self.name, "size": self.size,
                "sha256": self.sha256}


def load_upload(path: str | Path, name: str | None = None) -> UploadSource:
    source = Path(path).expanduser()
    if not source.is_file():
        raise ChatError(f"файл не найден: {source}", code="BAD_INPUT")
    size = source.stat().st_size
    if size > FILE_MAX_BYTES:
        raise LimitExceeded(f"файл {source.name}: {size} байт > {FILE_MAX_BYTES} (100 МБ) — "
                            "im.v2.File.upload его не примет")
    data = source.read_bytes()
    return UploadSource(path=source, name=name or source.name, size=size,
                        sha256=hashlib.sha256(data).hexdigest(), data=data)


def _upload_v2(
    transport: Transport, chat_id: int, source: UploadSource, message: str
) -> dict[str, Any]:
    fields: dict[str, Any] = {"name": source.name, "content": source.content_base64()}
    if message:
        fields["message"] = message
    result = transport.call(UPLOAD_V2, {"dialogId": dialog_id(chat_id), "fields": fields},
                            write=True)
    data = result if isinstance(result, Mapping) else {}
    raw_file = data.get("file")
    file_info: Mapping[str, Any] = raw_file if isinstance(raw_file, Mapping) else {}
    file_id = as_int(file_info.get("id"))
    return {"via": UPLOAD_V2, "message_id": as_int(data.get("messageId")),
            "file_ids": [file_id] if file_id else [], "disk_file_id": file_id,
            "file_name": file_info.get("name") or source.name}


def _chat_folder_id(transport: Transport, chat_id: int) -> int:
    folder = transport.call("im.disk.folder.get", {"CHAT_ID": chat_id})
    folder_id = as_int(folder.get("ID")) if isinstance(folder, Mapping) else None
    if not folder_id:
        raise ChatError(f"im.disk.folder.get: у чата {chat_id} нет папки на Диске",
                        code="UNEXPECTED")
    return folder_id


def check_disk_file(
    transport: Transport, chat_id: int, disk_file_id: int, source: UploadSource
) -> dict[str, Any]:
    """Перед прикреплением чужого ID (продолжение отката): файл тот, что грузили в чат?

    disk.file.get: ID тот же, это файл, не в корзине, лежит в папке чата
    (im.disk.folder.get), имя — наше (или с суффиксом « (N)»), размер — наш.
    Не сошлось или портал не отдал поле — ChatError(DISK_FILE_MISMATCH): иначе
    по подделанному журналу или опечатке в чат ушёл бы любой файл Диска.
    Только чтение.
    """
    folder_id = _chat_folder_id(transport, chat_id)
    try:
        info = transport.call("disk.file.get", {"id": disk_file_id})
    except BitrixError as exc:
        if isinstance(exc, ChatError):
            raise
        raise ChatError(f"файл Диска ID {disk_file_id}: disk.file.get ответил {exc.code} — "
                        "прикреплять не буду; загрузите файл заново", code=DISK_FILE_MISMATCH,
                        status=exc.status) from None
    data = info if isinstance(info, Mapping) else {}
    checks = [
        (as_int(data.get("ID")) == disk_file_id, f"ID {data.get('ID')!r}"),
        (str(data.get("TYPE", "")).lower() == "file", f"TYPE {data.get('TYPE')!r}, а не file"),
        (as_int(data.get("DELETED_TYPE")) == 0, f"DELETED_TYPE {data.get('DELETED_TYPE')!r} "
                                                "(в корзине?)"),
        (as_int(data.get("PARENT_ID")) == folder_id,
         f"папка {data.get('PARENT_ID')!r}, а у чата {chat_id} — {folder_id}"),
        (same_file_name(data.get("NAME"), source.name),
         f"имя {data.get('NAME')!r}, а грузили «{source.name}»"),
        (as_int(data.get("SIZE")) == source.size,
         f"размер {data.get('SIZE')!r}, а у файла {source.size} байт"),
    ]
    problems = [text for ok, text in checks if not ok]
    if problems:
        raise ChatError(f"файл Диска ID {disk_file_id} — не тот, что грузили в чат {chat_id} "
                        f"({'; '.join(problems)}): прикреплять не буду; загрузите файл заново "
                        "(без disk_file_id)", code=DISK_FILE_MISMATCH)
    return {"disk_file_id": disk_file_id, "folder_id": folder_id, "name": data.get("NAME"),
            "size": source.size}


def _legacy_disk_upload(transport: Transport, chat_id: int, source: UploadSource) -> int:
    folder_id = _chat_folder_id(transport, chat_id)
    uploaded = transport.call("disk.folder.uploadFile", {
        "id": folder_id, "data": {"NAME": source.name},
        "fileContent": [source.name, source.content_base64()], "generateUniqueName": True,
    }, write=True)
    disk_id = as_int(uploaded.get("ID")) if isinstance(uploaded, Mapping) else None
    if not disk_id:
        raise ChatError("disk.folder.uploadFile: в ответе нет ID файла", code="UNEXPECTED")
    return disk_id


def _legacy_commit(
    transport: Transport, chat_id: int, disk_id: int, message: str, name: str
) -> dict[str, Any]:
    params: dict[str, Any] = {"CHAT_ID": chat_id, "FILE_ID": [disk_id]}
    if message:
        params["MESSAGE"] = message
    try:
        result = transport.call("im.disk.file.commit", params, write=True)
    except BitrixError as exc:
        raise PartialUpload(
            f"файл уже на Диске чата (ID {disk_id}), но не прикреплён к чату: {exc}. "
            f"Повтор — только прикрепление (disk_file_id={disk_id}), без новой загрузки.",
            disk_file_id=disk_id, uncertain=isinstance(exc, WriteUncertain)) from None
    data = result if isinstance(result, Mapping) else {}
    disk_ids = [i for i in (as_int(v) for v in as_list(data.get("DISK_ID"))) if i]
    return {"via": "im.disk.file.commit", "message_id": as_int(data.get("MESSAGE_ID")),
            "file_ids": disk_ids or [disk_id], "disk_file_id": disk_id, "file_name": name}


def _upload_with_fallback(
    transport: Transport, chat_id: int, source: UploadSource, message: str,
    disk_file_id: int | None,
) -> dict[str, Any]:
    if disk_file_id is None:
        try:
            return _upload_v2(transport, chat_id, source, message)
        except BitrixError as exc:
            if not is_method_not_found(exc):
                raise
            log.info("%s недоступен на портале (%s) — откат на %s", UPLOAD_V2, exc.code,
                     " → ".join(LEGACY_UPLOAD_CHAIN))
        disk_file_id = _legacy_disk_upload(transport, chat_id, source)
    else:
        check_disk_file(transport, chat_id, disk_file_id, source)  # ID пришёл извне
    return _legacy_commit(transport, chat_id, disk_file_id, message, source.name)


def _disk_id(value: Any) -> int | None:
    if value is None:
        return None
    uid = user_id(value)  # то же правило: целое > 0, не bool, не дробь
    if uid is None:
        raise ChatError(f"disk_file_id {value!r} — не ID файла Диска", code="BAD_INPUT")
    return int(uid)


def _source_path(path: str | Path, within: str | Path | None, *, shared: bool) -> Path:
    """Путь к файлу; within — каталог, вне которого файлы не отправляются.

    В чат задачи с другими участниками (по разрешению владельца) уходят только
    файлы отчёта: без within — отказ. Симлинк наружу тоже отказ (resolve).
    """
    source = Path(path).expanduser()
    if within is None:
        if shared:
            raise GuardRefusal("в чат задачи с другими участниками (по разрешению владельца) "
                               "уходят только файлы отчёта — нужен каталог отчёта (within)")
        return source
    root = Path(within).expanduser().resolve()
    resolved = source.resolve()
    if resolved != root and root not in resolved.parents:
        raise GuardRefusal(f"файл {source} — вне каталога {root}: отправлять можно только "
                           "файлы из него")
    return resolved


def file_upload(
    transport: Transport, task: Mapping[str, Any], path: str | Path, message: str = "", *,
    dry_run: bool = True, read_back: bool = True, upload_name: str | None = None,
    disk_file_id: int | None = None,
    allowed_participants: Collection[Any] | str | None = NO_PERMISSION,
    within: str | Path | None = None,
) -> dict[str, Any]:
    """Файл в чат задачи: im.v2.File.upload, при «метод не найден» — цепочка im.disk.*.

    disk_file_id — продолжить прерванную откатную цепочку: файл уже на Диске
    чата, осталось только im.disk.file.commit (без повторной загрузки). Перед
    прикреплением — check_disk_file (имя, размер, папка чата); не сошлось —
    ChatError(DISK_FILE_MISMATCH), ничего не прикрепляется.
    allowed_participants — выбор разрешения владельца из grants.json (см.
    b24_guard.owner_only_guard). within — каталог, вне которого файлы не
    отправляются; по разрешению владельца обязателен (каталог отчёта).
    """
    roles, grant = check_task(task, allowed_participants=allowed_participants)
    chat_id = task_chat_id(task)
    resume = _disk_id(disk_file_id)
    source = load_upload(_source_path(path, within, shared=bool(roles)), upload_name)
    if message:
        check_message(message)
    head = {"task_id": task_id_of(task), "chat_id": chat_id, "file": source.describe(),
            **permission_fields(roles, grant)}
    if dry_run:
        fields = {"name": source.name, "content": f"<base64 {source.size} байт>",
                  "message": message}
        plan: dict[str, Any] = {
            "method": "im.disk.file.commit" if resume else UPLOAD_V2,
            "dialogId": dialog_id(chat_id), "fields": fields, "disk_file_id": resume,
            "fallback_on_method_not_found": list(LEGACY_UPLOAD_CHAIN)}
        if resume:
            plan["check_before_commit"] = RESUME_CHECK
        return {"dry_run": True, **head, "would_send": plan}
    uploaded = _upload_with_fallback(transport, chat_id, source, message, resume)
    result: dict[str, Any] = {"dry_run": False, **head, **uploaded}
    if read_back:
        result["verification"] = verify_posted(
            transport, chat_id, message_id=uploaded["message_id"],
            file_ids=uploaded["file_ids"], file_name=uploaded["file_name"])
    return result

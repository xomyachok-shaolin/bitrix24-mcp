#!/usr/bin/env python3
"""Чья задача и куда в ней писать: поля tasks.task.get, «только 41», chatId.

Правило владельца (CLAUDE.md): не писать в задачу, где среди RESPONSIBLE_ID,
CREATED_BY, ACCOMPLICES, AUDITORS есть не 41; не трогать отложенные (статус 6).
Проверка ДО записи; при нехватке или неразборчивости данных — отказ (задачу
считаем чужой). id и статус приводятся к числу («041» — это 41, «6.0» — не
число, отказ); поле, пришедшее в нескольких написаниях (AUDITORS и auditors)
с разными значениями, — отказ.

Исключение — только разрешение, которое владелец САМ внёс в grants.json рядом
с этим файлом (формат — load_grants): номер задачи, её не-41 участники по ролям,
срок, только чат. Инструменты этот файл не создают и не правят. Запись в
grants.json выбирается явно (allowed_participants; в CLI — флаг
--allow-participants 23,24,40) и должна совпасть с флагом. Проходит задача, где
исполнитель — 41, а остальные роли В ТОЧНОСТИ как в записи. Нет записи, срок
истёк, лишний, недостающий или сменивший роль участник — отказ; статус 6 — отказ
при любом разрешении. Без выбора (по умолчанию) — прежнее правило «только 41», и
grants.json тогда не читается.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date as Date, datetime
from pathlib import Path
from typing import Any, Collection, Iterable, Mapping

from b24_transport import ChatError, GuardRefusal, Transport

OWNER_ID = "41"
DEFERRED_STATUS = 6
KNOWN_STATUSES = range(1, 8)  # 1 новая … 5 завершена, 6 отложена, 7 отклонена
MEMBER_FIELDS = ("RESPONSIBLE_ID", "CREATED_BY", "ACCOMPLICES", "AUDITORS")
SINGLE_MEMBER_FIELDS = ("RESPONSIBLE_ID", "CREATED_BY")
GRANT_ROLE_FIELDS = ("CREATED_BY", "ACCOMPLICES", "AUDITORS")  # исполнитель — всегда владелец
GRANT_SCOPE = "chat"
GRANT_KEYS = frozenset({"task", "participants", "scope", "until", "note"})
# Разрешения владельца. Тесты подменяют путь; ни CLI, ни MCP его не меняют.
GRANTS_FILE = Path(__file__).resolve().with_name("grants.json")
NO_PERMISSION: frozenset[str] = frozenset()

MISSING = object()
_USER_ID_RE = re.compile(r"[0-9]+")
_STATUS_RE = re.compile(r"-?[0-9]+")


def _camel(name: str) -> str:
    head, *rest = name.lower().split("_")
    return head + "".join(part.capitalize() for part in rest)


def _spellings(name: str) -> tuple[str, ...]:
    return tuple(dict.fromkeys((name, _camel(name), name.lower())))


def field_values(task: Mapping[str, Any], name: str) -> list[tuple[str, Any]]:
    """Все написания поля, что есть в ответе: [(ключ, значение), …]; нет поля — [].

    tasks.task.get отдаёт ключи в camelCase, tasks.task.list — как попросили;
    словарь, собранный вручную, может содержать сразу несколько написаний.
    """
    return [(key, task[key]) for key in _spellings(name) if key in task]


def task_field(task: Mapping[str, Any], name: str) -> Any:
    """RESPONSIBLE_ID → RESPONSIBLE_ID | responsibleId | responsible_id; нет поля — MISSING.

    Берёт первое найденное написание — только для полей, от которых не зависит
    правило владельца (описание, флаг BBCode). Участники, статус, ID и chatId
    читаются всеми написаниями сразу (field_values).
    """
    found = field_values(task, name)
    return found[0][1] if found else MISSING


def as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def as_list(value: Any) -> list[Any]:
    """Список из list/tuple или значений dict (PHP-массивы иногда приходят объектом)."""
    if isinstance(value, Mapping):
        return list(value.values())
    if isinstance(value, (list, tuple)):
        return list(value)
    return []


def user_id(value: Any) -> str | None:
    """id пользователя → строка без ведущих нулей («041» → «41», 24.0 → «24»).

    Не id — None: bool, дробь, текст, пустое, ноль и отрицательное.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, float) and value.is_integer():
        number = int(value)
    elif isinstance(value, str) and _USER_ID_RE.fullmatch(value.strip()):
        number = int(value.strip())
    else:
        return None
    return str(number) if number > 0 else None


def sort_ids(ids: Iterable[str]) -> list[str]:
    """id пользователей без повторов, по возрастанию числа (23 < 40 < 139)."""
    return sorted(set(ids), key=lambda uid: (len(uid), uid))


def normalize_task_id(value: Any) -> str:
    text = "" if isinstance(value, bool) else str(value).strip()
    if not _USER_ID_RE.fullmatch(text) or int(text) <= 0:
        raise ChatError(f"номер задачи должен быть положительным числом, а не {text!r}",
                        code="BAD_INPUT")
    return str(int(text))


def task_id_of(task: Mapping[str, Any]) -> str:
    """Номер задачи из ответа; нет его или написания расходятся — ChatError(BAD_INPUT)."""
    ids = {normalize_task_id(value) for _, value in field_values(task, "ID")
           if value not in (None, "")}
    if not ids:
        raise ChatError("в данных задачи нет ID", code="BAD_INPUT")
    if len(ids) > 1:
        raise ChatError(f"в данных задачи разные ID: {', '.join(sorted(ids))}", code="BAD_INPUT")
    return ids.pop()


def task_label(task: Mapping[str, Any]) -> str:
    value = task_field(task, "ID")
    return f"№{value}" if value not in (MISSING, None, "") else "(без ID)"


def get_task(transport: Transport, task_id: Any) -> dict[str, Any]:
    """tasks.task.get — чтение (с повтором); chatId новой карточки приходит по умолчанию."""
    tid = normalize_task_id(task_id)
    result = transport.call("tasks.task.get", {"taskId": int(tid)})
    task = result.get("task") if isinstance(result, Mapping) else None
    if not isinstance(task, dict):
        raise ChatError(f"tasks.task.get({tid}): в ответе нет result.task", code="UNEXPECTED")
    return task


# -- Разбор участников и статуса ------------------------------------------------------


def _ids_of(value: Any) -> tuple[str, ...] | None:
    """Значение поля участников → отсортированные id; «» — пусто; неразборчивое — None.

    Список (или PHP-массив объектом), в котором хоть один элемент не id (None,
    «», «24,40», дробь, bool), неразборчив целиком: пропускать его нельзя.
    """
    if isinstance(value, str) and not value.strip():
        return ()
    items = as_list(value) if isinstance(value, (Mapping, list, tuple)) else [value]
    ids = [user_id(item) for item in items]
    if any(uid is None for uid in ids):
        return None
    return tuple(sort_ids(uid for uid in ids if uid is not None))


def _members(task: Mapping[str, Any], name: str, label: str) -> tuple[str, ...]:
    """Все id поля участников; нет поля, пусто (исполнитель, постановщик), мусор — отказ."""
    found = [(key, value) for key, value in field_values(task, name) if value is not None]
    if not found:
        raise GuardRefusal(f"Задача {label}: в ответе tasks.task.get нет поля {name} — "
                           "участников не проверить, запись запрещена.")
    variants: dict[tuple[str, ...], list[str]] = {}
    for key, value in found:
        ids = _ids_of(value)
        if ids is None:
            raise GuardRefusal(f"Задача {label}: в поле {name} ({key}) не id пользователей: "
                               f"{value!r} — участников не проверить, запись запрещена.")
        variants.setdefault(ids, []).append(key)
    if len(variants) > 1:
        shown = "; ".join(f"{'/'.join(keys)}: {', '.join(ids) or '—'}"
                          for ids, keys in variants.items())
        raise GuardRefusal(f"Задача {label}: поле {name} пришло в нескольких написаниях с разными "
                           f"значениями ({shown}) — не понять, кто в задаче; запись запрещена.")
    (ids,) = variants
    if name in SINGLE_MEMBER_FIELDS and not ids:
        raise GuardRefusal(f"Задача {label}: поле {name} пустое — участников не проверить, "
                           "запись запрещена.")
    return ids


def _status_code(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and _STATUS_RE.fullmatch(value.strip()):
        return int(value.strip())
    return None


def _status(task: Mapping[str, Any], name: str, label: str) -> int | None:
    """Код статуса по всем написаниям поля; нет поля — None; мусор, расхождение — отказ."""
    found = [(key, value) for key, value in field_values(task, name)
             if value is not None and str(value).strip() != ""]
    codes: dict[str, int] = {}
    for key, value in found:
        code = _status_code(value)
        if code is None:
            raise GuardRefusal(f"Задача {label}: {name} ({key}) = {value!r} — не код статуса; "
                               "не проверить, не отложена ли задача, запись запрещена.")
        codes[key] = code
    if len(set(codes.values())) > 1:
        shown = ", ".join(f"{key}={code}" for key, code in codes.items())
        raise GuardRefusal(f"Задача {label}: {name} в разных написаниях расходится ({shown}) — "
                           "запись запрещена.")
    return next(iter(codes.values()), None)


def _refuse_if_deferred(task: Mapping[str, Any], label: str) -> None:
    status = _status(task, "STATUS", label)
    if status is None:
        raise GuardRefusal(f"Задача {label}: в ответе нет STATUS — не проверить, не отложена "
                           "ли она; запись запрещена.")
    real = _status(task, "REAL_STATUS", label)
    if DEFERRED_STATUS in (status, real):
        raise GuardRefusal(f"Задача {label} отложена (статус {DEFERRED_STATUS}) — не трогать "
                           "(правило владельца, CLAUDE.md).")
    if not any(code in KNOWN_STATUSES for code in (status, real) if code is not None):
        raise GuardRefusal(f"Задача {label}: статус {status} — не из 1–7, реальный статус "
                           "неизвестен; запись запрещена.")


# -- Разрешение владельца: grants.json ------------------------------------------------


@dataclass(frozen=True)
class Grant:
    """Запись владельца в grants.json: в какую задачу, при каком составе, до какого дня."""

    task: str
    roles: Mapping[str, tuple[str, ...]]  # поле → не-41 id (только непустые поля)
    until: Date
    scope: str = GRANT_SCOPE
    note: str = ""
    source: str = ""

    @property
    def participants(self) -> frozenset[str]:
        return frozenset(uid for ids in self.roles.values() for uid in ids)

    def describe(self) -> dict[str, Any]:
        return {"task": self.task, "scope": self.scope, "until": f"{self.until:%d.%m.%Y}",
                "note": self.note, "source": self.source}


def _refuse_grants(source: Path, text: str) -> GuardRefusal:
    return GuardRefusal(f"{source.name}: {text} — разрешения владельца не проверить, "
                        "запись запрещена.")


def _grant_date(value: Any) -> Date | None:
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(str(value).strip(), fmt).date()
        except ValueError:
            continue
    return None


def _grant_roles(number: int, raw: Any, source: Path, owner_id: str) -> dict[str, tuple[str, ...]]:
    where = f"запись {number}, participants"
    if not isinstance(raw, Mapping):
        raise _refuse_grants(source, f"{where}: нужен объект {{поле: [id, …]}}")
    if "RESPONSIBLE_ID" in raw:
        raise _refuse_grants(source, f"{where}: RESPONSIBLE_ID не указывают — по разрешению пишем "
                                     f"только в задачи, где исполнитель {owner_id}")
    unknown = sorted(set(raw) - set(GRANT_ROLE_FIELDS))
    if unknown:
        raise _refuse_grants(source, f"{where}: неизвестные поля {', '.join(map(str, unknown))}; "
                                     f"допустимы {', '.join(GRANT_ROLE_FIELDS)}")
    roles: dict[str, tuple[str, ...]] = {}
    for name in GRANT_ROLE_FIELDS:
        value = raw.get(name, [])
        ids = _ids_of(value) if isinstance(value, list) else None
        if ids is None:
            raise _refuse_grants(source, f"{where}.{name}: нужен список id пользователей")
        if owner_id in ids:
            raise _refuse_grants(source, f"{where}.{name}: {owner_id} — владелец, его не указывают")
        if name in SINGLE_MEMBER_FIELDS and len(ids) > 1:
            raise _refuse_grants(source, f"{where}.{name}: у задачи один постановщик")
        if ids:
            roles[name] = ids
    if not roles:
        raise _refuse_grants(source, f"{where}: пусто — разрешать некого")
    return roles


def _grant(number: int, record: Any, source: Path, owner_id: str) -> Grant:
    if not isinstance(record, Mapping):
        raise _refuse_grants(source, f"запись {number}: нужен объект")
    unknown = sorted(set(record) - GRANT_KEYS)
    missing = sorted({"task", "participants", "scope", "until"} - set(record))
    if unknown or missing:
        problems = ([f"неизвестные поля {', '.join(map(str, unknown))}"] if unknown else []) + (
            [f"нет полей {', '.join(missing)}"] if missing else [])
        raise _refuse_grants(source, f"запись {number}: {'; '.join(problems)}")
    try:
        task = normalize_task_id(record["task"])
    except ChatError:
        raise _refuse_grants(source, f"запись {number}: task — не номер задачи") from None
    if record["scope"] != GRANT_SCOPE:
        raise _refuse_grants(source, f"запись {number}: scope {record['scope']!r} — поддержан "
                                     f"только {GRANT_SCOPE!r} (сообщения и картинки в чате)")
    until = _grant_date(record["until"])
    if until is None:
        raise _refuse_grants(source, f"запись {number}: until — дата ГГГГ-ММ-ДД или ДД.ММ.ГГГГ")
    note = record.get("note", "")
    if not isinstance(note, str):
        raise _refuse_grants(source, f"запись {number}: note — строка")
    return Grant(task=task, roles=_grant_roles(number, record["participants"], source, owner_id),
                 until=until, note=note, source=source.name)


def load_grants(path: str | Path | None = None, owner_id: str = OWNER_ID) -> list[Grant]:
    """Разрешения владельца из grants.json; нет файла — []. Ошибка в файле — отказ.

    Файл ведёт владелец своей рукой (инструменты его не создают и не правят):

        {"grants": [
          {"task": 5101, "scope": "chat", "until": "2026-10-15",
           "participants": {"ACCOMPLICES": [24], "AUDITORS": [23, 40]},
           "note": "кто и когда сказал «да»"}
        ]}

    participants — не-41 участники по полям CREATED_BY / ACCOMPLICES / AUDITORS
    (исполнитель по разрешению — только 41, его не указывают); until — последний
    день действия, включительно; scope — только "chat".
    """
    source = Path(path) if path is not None else GRANTS_FILE
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _refuse_grants(source, f"не прочитать ({type(exc).__name__})") from None
    records = raw.get("grants") if isinstance(raw, Mapping) else None
    if not isinstance(records, list):
        raise _refuse_grants(source, 'нужен объект {"grants": [...]}')
    return [_grant(number, record, source, owner_id) for number, record in enumerate(records, 1)]


def _today() -> Date:
    return Date.today()


def _roles_text(found: Iterable[tuple[str, Iterable[str]]]) -> str:
    return "; ".join(f"{name}: {', '.join(ids)}" for name, ids in found if ids)


def select_grant(
    task_id: Any, allowed: Collection[str], owner_id: str = OWNER_ID
) -> Grant:
    """Запись grants.json для задачи, выбранная разрешением allowed (составом не-41).

    Нет записи, срок истёк, действующих записей больше одной, состав записи не
    совпадает с allowed — GuardRefusal. Сеть не нужна.
    """
    tid = normalize_task_id(task_id)
    wanted = frozenset(allowed)
    mine = [grant for grant in load_grants(owner_id=owner_id) if grant.task == tid]
    name = GRANTS_FILE.name
    if not mine:
        raise GuardRefusal(f"Задача №{tid}: в {name} нет разрешения владельца для этой задачи. "
                           "Писать в задачу с другими участниками можно только по записи, "
                           "которую владелец вносит сам; без неё действует правило «только "
                           f"{owner_id}» — спросите владельца.")
    active = [grant for grant in mine if grant.until >= _today()]
    if not active:
        last = max(grant.until for grant in mine)
        raise GuardRefusal(f"Задача №{tid}: разрешение владельца в {name} действовало по "
                           f"{last:%d.%m.%Y} — срок истёк, запись запрещена.")
    if len(active) > 1:
        raise GuardRefusal(f"Задача №{tid}: в {name} действующих записей для задачи — "
                           f"{len(active)}; неоднозначно, запись запрещена (нужна одна).")
    grant = active[0]
    if grant.participants != wanted:
        raise GuardRefusal(
            f"Задача №{tid}: выбрано разрешение для {', '.join(sort_ids(wanted))}, а владелец "
            f"разрешил {', '.join(sort_ids(grant.participants))} ({_roles_text(grant.roles.items())}"
            f") — не совпадает, запись запрещена.")
    return grant


# -- Явное разрешение: разбор выбора ------------------------------------------------------


def parse_participants(value: Any, owner_id: str = OWNER_ID) -> frozenset[str]:
    """Выбор разрешения → множество id: «23,24,40», [23, "24", 40] или готовое множество.

    None, «» и [] — разрешения нет: действует прежнее правило «только 41».
    Каждый id — положительное целое и не владелец (его разрешать незачем, а
    «41» в списке — скорее опечатка). Ошибка — ChatError(BAD_INPUT), до сети.
    Само по себе множество ничего не разрешает: нужна запись владельца в
    grants.json с тем же составом (select_grant).
    """
    if value is None:
        return NO_PERMISSION
    if isinstance(value, str):
        items: list[Any] = value.split(",") if value.strip() else []
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
    else:
        items = [value]
    return frozenset(_participant_id(item, owner_id) for item in items)


def _participant_id(item: Any, owner_id: str) -> str:
    text = str(item).strip()
    if isinstance(item, bool) or not _USER_ID_RE.fullmatch(text) or int(text) <= 0:
        raise ChatError(f"разрешённые участники: {text!r} — не id пользователя "
                        "(нужны положительные числа через запятую)", code="BAD_INPUT")
    uid = str(int(text))
    if uid == owner_id:
        raise ChatError(f"разрешённые участники: {uid} — владелец задачи, его разрешать не "
                        "нужно; перечислите только других участников", code="BAD_INPUT")
    return uid


def permission_record(
    roles: Mapping[str, Iterable[str]], grant: Grant | None = None
) -> dict[str, Any]:
    """Кто разрешён, в каких полях задачи и по какой записи владельца.

    {"participants": [...], "roles": {поле: [...]}, "grant": {...}}; {} —
    разрешение не понадобилось (в задаче только владелец).
    """
    listed = {name: list(ids) for name, ids in roles.items() if ids}
    if not listed:
        return {}
    record: dict[str, Any] = {
        "participants": sort_ids(uid for ids in listed.values() for uid in ids), "roles": listed}
    if grant is not None:
        record["grant"] = grant.describe()
    return record


def permission_fields(
    roles: Mapping[str, Iterable[str]], grant: Grant | None = None
) -> dict[str, Any]:
    """{"permission": …} для результата записи по разрешению владельца; без него — {}."""
    record = permission_record(roles, grant)
    return {"permission": record} if record else {}


# -- Проверка участников и статуса ------------------------------------------------


def _refuse_strangers(label: str, found: Mapping[str, tuple[str, ...]], owner_id: str) -> None:
    problems = _roles_text(found.items())
    if problems:
        raise GuardRefusal(
            f"Задача {label}: среди участников есть не-{owner_id} ({problems}). "
            "Задача чужая — писать в неё нельзя (правило владельца, CLAUDE.md)."
        )


def _refuse_unless_granted(
    label: str, found: Mapping[str, tuple[str, ...]], grant: Grant, owner_id: str
) -> None:
    """Разрешение действует только на тот состав и те роли, для которых его дали."""
    problems = []
    if found["RESPONSIBLE_ID"]:
        problems.append(f"исполнитель не {owner_id} (RESPONSIBLE_ID: "
                        f"{', '.join(found['RESPONSIBLE_ID'])}) — по разрешению пишем только в "
                        f"задачи, где исполнитель {owner_id}")
    present = frozenset(uid for ids in found.values() for uid in ids)
    allowed = grant.participants
    problems += [f"{what}: {', '.join(sort_ids(ids))}"
                 for what, ids in (("лишние", present - allowed), ("нет в задаче", allowed - present))
                 if ids]
    problems += [f"роль {name}: разрешено {', '.join(grant.roles.get(name, ())) or '—'}, "
                 f"в задаче {', '.join(found[name]) or '—'}"
                 for name in GRANT_ROLE_FIELDS
                 if set(found[name]) != set(grant.roles.get(name, ())) and present == allowed]
    if not problems:
        return
    raise GuardRefusal(
        f"Задача {label}: участники не совпадают с разрешением владельца ({'; '.join(problems)}). "
        f"Разрешены: {', '.join(sort_ids(allowed))} ({_roles_text(grant.roles.items())}), по "
        f"{grant.until:%d.%m.%Y}; в задаче кроме {owner_id}: "
        f"{_roles_text(found.items()) or 'никого'}. Разрешение действует только при точном "
        "совпадении состава и ролей — запись запрещена."
    )


def check_task(
    task: Mapping[str, Any], owner_id: str = OWNER_ID, *,
    allowed_participants: Collection[Any] | str | None = NO_PERMISSION,
) -> tuple[dict[str, tuple[str, ...]], Grant | None]:
    """owner_only_guard + запись владельца, по которой пропущена задача (или None)."""
    label = task_label(task)
    allowed = parse_participants(allowed_participants, owner_id)
    found = {name: tuple(uid for uid in _members(task, name, label) if uid != owner_id)
             for name in MEMBER_FIELDS}
    grant = None
    if allowed:
        grant = select_grant(task_id_of(task), allowed, owner_id)
        _refuse_unless_granted(label, found, grant, owner_id)
    else:
        _refuse_strangers(label, found, owner_id)
    _refuse_if_deferred(task, label)
    return {name: ids for name, ids in found.items() if ids}, grant


def owner_only_guard(
    task: Mapping[str, Any], owner_id: str = OWNER_ID, *,
    allowed_participants: Collection[Any] | str | None = NO_PERMISSION,
) -> dict[str, tuple[str, ...]]:
    """Отказ (GuardRefusal), если в задаче есть кто-то кроме owner_id или она отложена.

    Проверяются RESPONSIBLE_ID, CREATED_BY, ACCOMPLICES, AUDITORS и STATUS
    (и REAL_STATUS, если есть). Нет поля, пустой исполнитель или постановщик,
    не число, разные значения в разных написаниях ключа — тоже отказ.

    allowed_participants — выбор разрешения владельца (см. parse_participants):
    нужна действующая запись grants.json для этой задачи с тем же составом
    (select_grant); проходит задача, где исполнитель — owner_id, а остальные
    поля В ТОЧНОСТИ как в записи. Статус 6 — отказ всегда. Пусто — прежнее
    правило. Возвращает не-owner_id участников по полям ({} — в задаче только
    владелец); permission_record превращает это в запись для журнала.
    """
    return check_task(task, owner_id, allowed_participants=allowed_participants)[0]


def task_chat_id(task: Mapping[str, Any]) -> int:
    """chatId задачи из tasks.task.get; чата нет или написания расходятся — ChatError(NO_CHAT)."""
    values = {as_int(value) for _, value in field_values(task, "CHAT_ID") if value is not None}
    if len(values) > 1:
        raise ChatError(f"У задачи {task_label(task)} chatId в разных написаниях расходится — "
                        "не понять, куда писать.", code="NO_CHAT")
    chat_id = next(iter(values), None) or 0
    if chat_id <= 0:
        raise ChatError(f"У задачи {task_label(task)} нет chatId (старая карточка задачи?) — "
                        "чата нет, писать некуда.", code="NO_CHAT")
    return chat_id


def dialog_id(chat_id: int) -> str:
    """DIALOG_ID группового чата: chat{chatId}."""
    return f"chat{int(chat_id)}"

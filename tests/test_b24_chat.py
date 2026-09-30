"""Тесты b24_chat: правила владельца, транспорт, лимиты, откат загрузки, блок описания.

Сеть не используется: FakeTransport / FakePortal / поддельный opener (см. fakes.py),
а conftest.py роняет тест при любой попытке сетевого соединения.
"""
from __future__ import annotations

import base64
import inspect
import io
import json
import sys
import traceback
import urllib.error
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import b24_chat  # noqa: E402
import b24_guard  # noqa: E402
import b24_tasks  # noqa: E402
from b24_tasks import BitrixError  # noqa: E402
from tests.fakes import (  # noqa: E402
    CHAT_ID,
    SHARED_ALLOWED,
    FakePortal,
    FakeTransport,
    NoNetworkTransport,
    grant_record,
    owner_task,
    shared_task,
)

TOKEN = "s3cr3tT0kenValue42"
BASE = f"https://portal.example.test/rest/41/{TOKEN}/"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


# -- Правило владельца -----------------------------------------------------------


class TestOwnerOnlyGuard:
    def test_owner_only_task_passes(self):
        b24_chat.owner_only_guard(owner_task())

    def test_upper_case_keys_from_task_list_pass(self):
        task = {"ID": "7", "STATUS": "3", "RESPONSIBLE_ID": "41", "CREATED_BY": "41",
                "ACCOMPLICES": [], "AUDITORS": []}
        b24_chat.owner_only_guard(task)

    @pytest.mark.parametrize("field, value, shown", [
        ("responsibleId", "23", "RESPONSIBLE_ID: 23"),
        ("createdBy", "40", "CREATED_BY: 40"),
        ("accomplices", ["41", "39"], "ACCOMPLICES: 39"),
        ("auditors", ["23", "40"], "AUDITORS: 23, 40"),
        ("auditors", {"0": "23"}, "AUDITORS: 23"),
        ("auditors", [23], "AUDITORS: 23"),
    ])
    def test_refuses_task_with_someone_else(self, field, value, shown):
        with pytest.raises(b24_chat.GuardRefusal) as exc:
            b24_chat.owner_only_guard(owner_task(**{field: value}))
        assert shown in exc.value.description
        assert "№1234" in exc.value.description
        assert exc.value.code == "OWNER_GUARD"

    @pytest.mark.parametrize("field", ["status", "realStatus"])
    def test_refuses_deferred_task(self, field):
        with pytest.raises(b24_chat.GuardRefusal, match="отложена"):
            b24_chat.owner_only_guard(owner_task(**{field: "6"}))

    @pytest.mark.parametrize("missing", ["responsibleId", "createdBy", "accomplices",
                                         "auditors", "status"])
    def test_missing_field_means_refusal(self, missing):
        task = {k: v for k, v in owner_task().items() if k != missing}
        with pytest.raises(b24_chat.GuardRefusal):
            b24_chat.owner_only_guard(task)

    def test_empty_responsible_means_refusal(self):
        with pytest.raises(b24_chat.GuardRefusal, match="пустое"):
            b24_chat.owner_only_guard(owner_task(responsibleId=""))

    def test_foreign_task_blocks_every_write_before_network(self, tmp_path):
        foreign = owner_task(auditors=["23"])
        picture = tmp_path / "a.png"
        picture.write_bytes(PNG)
        transport = NoNetworkTransport()
        writes = [
            lambda: b24_chat.chat_post(transport, foreign, "текст", dry_run=False),
            lambda: b24_chat.file_upload(transport, foreign, picture, dry_run=False),
            lambda: b24_chat.description_block_update(
                transport, foreign, "29.09.2026", "x", snapshot_dir=tmp_path, dry_run=False),
        ]
        for write in writes:
            with pytest.raises(b24_chat.GuardRefusal):
                write()
        assert transport.calls == []

    def test_chat_id_and_missing_chat(self):
        assert b24_chat.task_chat_id(owner_task()) == CHAT_ID
        with pytest.raises(b24_chat.ChatError, match="нет chatId") as exc:
            b24_chat.task_chat_id(owner_task(chatId=None))
        assert exc.value.code == "NO_CHAT"


# -- Разрешение владельца: запись в grants.json + выбор (allowed_participants) ---------

ROLES_5101 = {"ACCOMPLICES": ("24",), "AUDITORS": ("23", "40")}
RECORD_5101 = {"participants": ["23", "24", "40"],
               "roles": {"ACCOMPLICES": ["24"], "AUDITORS": ["23", "40"]}}
GRANT_INFO_5101 = {"task": "5101", "scope": "chat", "until": "31.12.2099",
                   "note": "тест: «да» владельца", "source": "grants.json"}


def _refusal(task, allowed=SHARED_ALLOWED) -> str:
    with pytest.raises(b24_chat.GuardRefusal) as exc:
        b24_chat.owner_only_guard(task, allowed_participants=allowed)
    assert exc.value.code == "OWNER_GUARD"
    return exc.value.description


class TestExplicitPermission:
    """Проходит только задача из записи владельца: исполнитель 41, роли — точно как в записи."""

    @pytest.mark.parametrize("allowed", [
        SHARED_ALLOWED, " 40, 23 ,24 ", ["23", 24, "40"], (40, 24, 23),
        frozenset({"23", "24", "40"}), "23,24,40,24", "023,24,40",
    ])
    def test_exact_match_passes_in_any_form(self, grants, allowed):
        grants(grant_record())
        roles, grant = b24_chat.check_task(shared_task(), allowed_participants=allowed)
        assert roles == ROLES_5101
        assert b24_chat.permission_record(roles) == RECORD_5101
        assert b24_chat.permission_record(roles, grant) == {**RECORD_5101,
                                                            "grant": GRANT_INFO_5101}

    def test_without_owner_record_nothing_is_permitted(self):
        """Ревью P7: состав, вынутый из текста отказа, сам по себе ничего не разрешает."""
        refusal = _refusal(shared_task(), None)
        assert "ACCOMPLICES: 24; AUDITORS: 23, 40" in refusal
        description = _refusal(shared_task(), "23,24,40")
        assert "grants.json нет разрешения владельца" in description
        assert "спросите владельца" in description

    def test_record_is_bound_to_its_task(self, grants):
        """Ревью: «23,40» не проходит на другой задаче с тем же составом (как №5103)."""
        grants(grant_record(task=5103, participants={"AUDITORS": [23, 40]}))
        task_5103 = owner_task(id="5103", auditors=["23", "40"])
        assert b24_chat.owner_only_guard(task_5103, allowed_participants="23,40")
        other = shared_task(id="1600", accomplices=[])
        assert "№1600: в grants.json нет разрешения" in _refusal(other, "23,40")

    def test_expired_record_is_refused_and_until_is_inclusive(self, grants, monkeypatch):
        grants(grant_record(until="30.09.2026"))
        monkeypatch.setattr(b24_guard, "_today", lambda: date(2026, 9, 30))
        assert b24_chat.owner_only_guard(shared_task(), allowed_participants=SHARED_ALLOWED)
        monkeypatch.setattr(b24_guard, "_today", lambda: date(2026, 10, 1))
        assert "действовало по 30.09.2026 — срок истёк" in _refusal(shared_task())

    def test_expired_record_does_not_shadow_active_one(self, grants):
        grants(grant_record(until="2020-01-01"), grant_record())
        assert b24_chat.owner_only_guard(shared_task(), allowed_participants=SHARED_ALLOWED)

    def test_two_active_records_are_ambiguous(self, grants):
        grants(grant_record(), grant_record(until="2098-01-01"))
        assert "неоднозначно" in _refusal(shared_task())

    @pytest.mark.parametrize("allowed", ["23,24", "23,24,40,55", "24"])
    def test_selection_must_equal_the_record(self, grants, allowed):
        grants(grant_record())
        description = _refusal(shared_task(), allowed)
        assert "владелец разрешил 23, 24, 40" in description
        assert "не совпадает" in description

    @pytest.mark.parametrize("overrides, needles", [
        ({"auditors": ["23", "40", "55"]}, ["лишние: 55"]),
        ({"createdBy": "55"}, ["лишние: 55", "CREATED_BY: 55"]),
        ({"auditors": ["23"]}, ["нет в задаче: 40"]),
        ({"accomplices": [], "auditors": []}, ["нет в задаче: 23, 24, 40", "никого"]),
        ({"accomplices": ["39"]}, ["лишние: 39", "нет в задаче: 24"]),
        ({"responsibleId": "55"}, ["лишние: 55", "RESPONSIBLE_ID: 55", "исполнитель не 41"]),
    ], ids=["extra", "extra-creator", "missing", "owner-only-now", "swapped",
            "foreign-responsible"])
    def test_extra_or_missing_participant_is_refused(self, grants, overrides, needles):
        grants(grant_record())
        description = _refusal(shared_task(**overrides))
        assert "№5101" in description
        assert "Разрешены: 23, 24, 40 (ACCOMPLICES: 24; AUDITORS: 23, 40)" in description
        for needle in needles:
            assert needle in description

    @pytest.mark.parametrize("overrides", [
        # ревью P1: 41 в задаче нет вовсе — исполнитель 24, постановщик 23, наблюдатель 40
        {"responsibleId": "24", "createdBy": "23", "accomplices": [], "auditors": ["40"]},
        # ревью P2: роли сменились — исполнитель 24, постановщик 41, наблюдатели 23 и 40
        {"responsibleId": "24", "accomplices": []},
    ], ids=["P1-no-owner", "P2-roles-changed"])
    def test_responsible_must_be_the_owner(self, grants, overrides):
        grants(grant_record())
        description = _refusal(shared_task(**overrides))
        assert "исполнитель не 41 (RESPONSIBLE_ID: 24)" in description

    def test_same_people_in_other_roles_are_refused(self, grants):
        grants(grant_record())
        description = _refusal(shared_task(accomplices=["23"], auditors=["24", "40"]))
        assert "роль ACCOMPLICES: разрешено 24, в задаче 23" in description
        assert "роль AUDITORS: разрешено 23, 40, в задаче 24, 40" in description

    def test_record_with_creator_passes_only_that_creator(self, grants):
        grants(grant_record(participants={"CREATED_BY": [23], "AUDITORS": [40]}))
        task = shared_task(createdBy="23", accomplices=[], auditors=["40"])
        roles = b24_chat.owner_only_guard(task, allowed_participants="23,40")
        assert roles == {"CREATED_BY": ("23",), "AUDITORS": ("40",)}
        assert "роль CREATED_BY" in _refusal(shared_task(accomplices=[], auditors=["23", "40"]),
                                               "23,40")

    @pytest.mark.parametrize("field, value", [
        ("status", "6"), ("status", 6), ("status", "06"), ("status", 6.0), ("status", " 6"),
        ("realStatus", "6"),
    ])
    def test_deferred_exact_match_is_refused(self, grants, field, value):
        grants(grant_record())
        assert "отложена" in _refusal(shared_task(**{field: value}))

    @pytest.mark.parametrize("allowed", [SHARED_ALLOWED, "23,24", "23,24,40,55", "24", None])
    def test_deferred_is_refused_with_any_permission(self, grants, allowed):
        grants(grant_record())
        with pytest.raises(b24_chat.GuardRefusal):
            b24_chat.owner_only_guard(shared_task(status="6"), allowed_participants=allowed)

    @pytest.mark.parametrize("missing, record, needle", [
        ("accomplices", {"AUDITORS": [23, 40]}, "нет поля ACCOMPLICES"),
        ("auditors", {"ACCOMPLICES": [24]}, "нет поля AUDITORS"),
        ("responsibleId", {"ACCOMPLICES": [24], "AUDITORS": [23, 40]}, "нет поля RESPONSIBLE_ID"),
        ("createdBy", {"ACCOMPLICES": [24], "AUDITORS": [23, 40]}, "нет поля CREATED_BY"),
        ("status", {"ACCOMPLICES": [24], "AUDITORS": [23, 40]}, "нет STATUS"),
    ])
    def test_missing_field_is_refused_with_permission(self, grants, missing, record, needle):
        """Ревью G9: пустое поле без ключа — не «пусто», а отказ; причина — именно в поле."""
        grants(grant_record(participants=record))
        empty = {"accomplices": [], "auditors": []}.get(missing)
        task = shared_task(**({missing: empty} if empty is not None else {}))
        allowed = ",".join(str(uid) for ids in record.values() for uid in ids)
        assert b24_chat.owner_only_guard(task, allowed_participants=allowed)
        without = {k: v for k, v in task.items() if k != missing}
        assert needle in _refusal(without, allowed)

    @pytest.mark.parametrize("field, value", [
        ("responsibleId", ""), ("responsibleId", []), ("createdBy", ""), ("createdBy", []),
    ])
    def test_empty_responsible_or_creator_is_refused_with_permission(self, grants, field, value):
        """Ревью G10."""
        grants(grant_record())
        assert "пустое" in _refusal(shared_task(**{field: value}))

    @pytest.mark.parametrize("value", [None, "", "   ", [], ()])
    def test_empty_permission_keeps_the_old_rule(self, grants, value):
        grants(grant_record())
        assert b24_chat.parse_participants(value) == frozenset()
        assert b24_chat.owner_only_guard(owner_task(), allowed_participants=value) == {}
        with pytest.raises(b24_chat.GuardRefusal, match="ACCOMPLICES: 24; AUDITORS: 23, 40"):
            b24_chat.owner_only_guard(shared_task(), allowed_participants=value)

    @pytest.mark.parametrize("value, needle", [
        ("41", "владелец"), ("23,41,40", "владелец"), ([41], "владелец"),
        ("23,x", "'x'"), ("23,,40", "''"), ("23,24,40,", "''"), ("0", "'0'"), ("-5", "'-5'"),
        ("23;24", "'23;24'"), ("²", "'²'"), ([True], "'True'"), (["23", None], "'None'"),
    ])
    def test_bad_permission_is_bad_input_before_network(self, grants, value, needle):
        grants(grant_record())
        transport = NoNetworkTransport()
        with pytest.raises(b24_chat.ChatError) as exc:
            b24_chat.chat_post(transport, shared_task(), "x", dry_run=False,
                               allowed_participants=value)
        assert exc.value.code == "BAD_INPUT"
        assert needle in exc.value.description
        assert transport.calls == []

    def test_chat_writes_with_permission_are_dry_by_default(self, grants, tmp_path):
        grants(grant_record())
        picture = tmp_path / "a.png"
        picture.write_bytes(PNG)
        transport = NoNetworkTransport()
        plans = [
            b24_chat.chat_post(transport, shared_task(), "Направления",
                               allowed_participants=SHARED_ALLOWED),
            b24_chat.file_upload(transport, shared_task(), picture, "Рис. 1",
                                 allowed_participants=SHARED_ALLOWED, within=tmp_path),
        ]
        for plan in plans:
            assert plan["dry_run"] is True
            assert plan["permission"] == {**RECORD_5101, "grant": GRANT_INFO_5101}
        assert transport.calls == []
        assert "permission" not in b24_chat.chat_post(transport, owner_task(), "x")

    def test_mismatched_permission_blocks_chat_writes_before_network(self, grants, tmp_path):
        grants(grant_record())
        picture = tmp_path / "a.png"
        picture.write_bytes(PNG)
        transport = NoNetworkTransport()
        task = shared_task(auditors=["23", "40", "55"])
        writes = [
            lambda: b24_chat.chat_post(transport, task, "x", dry_run=False,
                                       allowed_participants=SHARED_ALLOWED),
            lambda: b24_chat.file_upload(transport, task, picture, dry_run=False,
                                         allowed_participants=SHARED_ALLOWED, within=tmp_path),
        ]
        for write in writes:
            with pytest.raises(b24_chat.GuardRefusal):
                write()
        assert transport.calls == []

    def test_description_of_shared_task_is_never_edited(self, grants, tmp_path):
        """Разрешение — только на чат: у правки описания его нет вовсе."""
        grants(grant_record())
        params = inspect.signature(b24_chat.description_block_update).parameters
        assert "allowed_participants" not in params
        transport = NoNetworkTransport()
        with pytest.raises(b24_chat.GuardRefusal):
            b24_chat.description_block_update(transport, shared_task(), "29.09.2026", "x",
                                              snapshot_dir=tmp_path, dry_run=False)
        assert transport.calls == []

    def test_chat_post_with_permission_writes_once_and_verifies(self, grants):
        grants(grant_record())
        portal = FakePortal(shared_task())
        result = b24_chat.chat_post(portal, portal.task, "Направления на неделю", dry_run=False,
                                    allowed_participants=SHARED_ALLOWED)
        assert portal.writes() == ["im.message.add"]
        assert result["verification"]["verified"] is True
        assert result["permission"]["grant"]["task"] == "5101"


class TestGrantsFile:
    """grants.json ведёт владелец; ошибка в файле — отказ, а не «разрешено»."""

    @pytest.mark.parametrize("content, needle", [
        ("{не json", "не прочитать"),
        ("[]", '{"grants": [...]}'),
        ('{"grants": {}}', '{"grants": [...]}'),
        ('{"grants": [1]}', "запись 1: нужен объект"),
    ])
    def test_unreadable_file_is_refusal(self, _grants_file, content, needle):
        _grants_file.write_text(content, encoding="utf-8")
        description = _refusal(shared_task())
        assert description.startswith("grants.json:")
        assert needle in description

    @pytest.mark.parametrize("change, needle", [
        ({"participants": {"RESPONSIBLE_ID": [24], "AUDITORS": [23, 40]}},
         "RESPONSIBLE_ID не указывают"),
        ({"participants": {"ACCOMPLICES": [24, 41], "AUDITORS": [23, 40]}}, "41 — владелец"),
        ({"participants": {"CREATED_BY": [23, 24], "AUDITORS": [40]}}, "один постановщик"),
        ({"participants": {"OBSERVERS": [23]}}, "неизвестные поля OBSERVERS"),
        ({"participants": {"ACCOMPLICES": "24"}}, "нужен список id"),
        ({"participants": {"ACCOMPLICES": [24.5]}}, "нужен список id"),
        ({"participants": {"ACCOMPLICES": [True]}}, "нужен список id"),
        ({"participants": {}}, "разрешать некого"),
        ({"participants": [24]}, "нужен объект {поле: [id, …]}"),
        ({"scope": "task"}, "поддержан только 'chat'"),
        ({"until": "31.02.2026"}, "until — дата"),
        ({"until": "завтра"}, "until — дата"),
        ({"task": "5101a"}, "task — не номер задачи"),
        ({"note": 5}, "note — строка"),
        ({"granted_by": "я"}, "неизвестные поля granted_by"),
    ])
    def test_bad_record_is_refusal(self, grants, change, needle):
        grants(grant_record(**change))
        description = _refusal(shared_task())
        assert "grants.json: запись 1" in description
        assert needle in description

    def test_record_without_required_fields_is_refusal(self, grants):
        record = {k: v for k, v in grant_record().items() if k not in ("until", "scope")}
        grants(record)
        assert "нет полей scope, until" in _refusal(shared_task())

    def test_default_rule_does_not_read_the_file(self, _grants_file):
        _grants_file.write_text("{не json", encoding="utf-8")
        assert b24_chat.owner_only_guard(owner_task()) == {}


# -- Разбор полей: числа, написания ключей --------------------------------------------


class TestNormalization:
    """Ревью: статус и id — числом; разные написания одного поля — отказ."""

    @pytest.mark.parametrize("status", ["06", 6.0, " 6", "6 ", 6])
    def test_deferred_in_any_numeric_form_is_refused(self, status):
        assert "отложена" in _refusal(owner_task(status=status), None)

    @pytest.mark.parametrize("status", ["6.0", "шесть", "2,5", True, [], {"a": 1}])
    def test_unreadable_status_is_refused(self, status):
        assert "не код статуса" in _refusal(owner_task(status=status), None)

    @pytest.mark.parametrize("task", [
        owner_task(status="0"), owner_task(status="-1"), owner_task(status="9"),
        owner_task(status="-1", realStatus="0"),
    ])
    def test_unknown_status_is_refused(self, task):
        assert "реальный статус" in _refusal(task, None)

    def test_meta_status_with_real_status_passes(self):
        assert b24_chat.owner_only_guard(owner_task(status="-1", realStatus="2")) == {}
        assert "отложена" in _refusal(owner_task(status="-1", realStatus="6"), None)

    @pytest.mark.parametrize("overrides", [
        {"responsibleId": "041"}, {"createdBy": 41}, {"responsibleId": 41.0},
        {"auditors": ["041"]}, {"accomplices": {"0": "41"}},
    ])
    def test_owner_id_in_any_numeric_form_is_the_owner(self, overrides):
        assert b24_chat.owner_only_guard(owner_task(**overrides)) == {}

    @pytest.mark.parametrize("overrides", [
        {"accomplices": ["024"]}, {"accomplices": [24.0]}, {"accomplices": [" 24 "]},
        {"accomplices": 24}, {"accomplices": "24"},
    ])
    def test_participant_ids_are_numbers(self, grants, overrides):
        grants(grant_record())
        roles = b24_chat.owner_only_guard(shared_task(**overrides),
                                          allowed_participants=SHARED_ALLOWED)
        assert roles == ROLES_5101

    @pytest.mark.parametrize("overrides", [
        {"accomplices": [None]}, {"accomplices": [""]}, {"accomplices": "24,40"},
        {"accomplices": False}, {"accomplices": [24.5]}, {"auditors": ["23", "x"]},
        {"responsibleId": "41a"}, {"responsibleId": ["41", None]}, {"createdBy": True},
    ])
    def test_unreadable_participants_are_refused(self, grants, overrides):
        grants(grant_record())
        assert "не id пользователей" in _refusal(shared_task(**overrides))
        assert "не id пользователей" in _refusal(owner_task(**overrides), None)

    def test_two_spellings_with_different_values_are_refused(self):
        """Ревью P5: AUDITORS=[] и auditors=[23, 40] в одном словаре."""
        task = {**owner_task(), "AUDITORS": [], "auditors": ["23", "40"]}
        description = _refusal(task, None)
        assert "нескольких написаниях" in description
        assert "AUDITORS: —" in description and "auditors: 23, 40" in description

    def test_two_spellings_of_status_must_agree(self):
        assert "расходится" in _refusal({**owner_task(), "STATUS": "6", "status": "2"}, None)
        assert "расходится" in _refusal({**owner_task(), "STATUS": "3", "status": "2"}, None)

    def test_two_spellings_with_same_value_pass(self):
        task = {**owner_task(), "AUDITORS": ["41"], "auditors": [41], "STATUS": 2,
                "RESPONSIBLE_ID": "041"}
        assert b24_chat.owner_only_guard(task) == {}

    def test_chat_id_and_task_id_spellings_must_agree(self):
        with pytest.raises(b24_chat.ChatError) as exc:
            b24_chat.task_chat_id({**owner_task(), "CHAT_ID": 1})
        assert exc.value.code == "NO_CHAT"
        with pytest.raises(b24_chat.ChatError) as exc:
            b24_chat.task_id_of({**owner_task(), "ID": "999"})
        assert exc.value.code == "BAD_INPUT"
        assert b24_chat.task_id_of({**owner_task(), "ID": "01234"}) == "1234"


# -- Файлы в чат по разрешению — только из каталога отчёта ----------------------------


class TestUploadWithinReportDir:
    def test_shared_chat_upload_needs_report_dir(self, grants, tmp_path):
        grants(grant_record())
        picture = tmp_path / "a.png"
        picture.write_bytes(PNG)
        with pytest.raises(b24_chat.GuardRefusal, match="только файлы отчёта"):
            b24_chat.file_upload(NoNetworkTransport(), shared_task(), picture,
                                 allowed_participants=SHARED_ALLOWED)

    def test_file_outside_report_dir_is_refused(self, grants, tmp_path):
        """Ревью: с разрешением chat_upload принимал любой путь (…/.env.dummy)."""
        grants(grant_record())
        report = tmp_path / "report"
        report.mkdir()
        secret = tmp_path / "not-a-report" / ".env.dummy"
        secret.parent.mkdir()
        secret.write_text("B24_WEBHOOK_BASE=dummy")
        (report / "link.png").symlink_to(secret)
        portal = FakePortal(shared_task())
        for path in (secret, report / "link.png", report / ".." / "not-a-report" / ".env.dummy"):
            with pytest.raises(b24_chat.GuardRefusal, match="вне каталога"):
                b24_chat.file_upload(portal, portal.task, path, dry_run=False,
                                     allowed_participants=SHARED_ALLOWED, within=report)
        assert portal.writes() == []

    def test_file_inside_report_dir_is_sent(self, grants, tmp_path):
        grants(grant_record())
        picture = tmp_path / "figures" / "01.png"
        picture.parent.mkdir()
        picture.write_bytes(PNG)
        portal = FakePortal(shared_task())
        result = b24_chat.file_upload(portal, portal.task, picture, dry_run=False,
                                      allowed_participants=SHARED_ALLOWED, within=tmp_path)
        assert portal.writes() == ["im.v2.File.upload"]
        assert result["verification"]["verified"] is True

    def test_owner_only_chat_keeps_any_path(self, tmp_path):
        picture = tmp_path / "a.png"
        picture.write_bytes(PNG)
        plan = b24_chat.file_upload(NoNetworkTransport(), owner_task(), picture)
        assert plan["dry_run"] is True


# -- Продолжение отката: чужой ID Диска не прикрепляется ------------------------------


class TestDiskFileResume:
    """Ревью P8b: ID Диска из журнала/параметра проверяется disk.file.get до commit."""

    def _partial(self, tmp_path):
        picture = tmp_path / "graph.png"
        picture.write_bytes(PNG)
        portal = FakePortal(v2=False)
        portal.fail["im.disk.file.commit"] = [BitrixError("ACCESS_ERROR", "нет прав")]
        with pytest.raises(b24_chat.PartialUpload) as exc:
            b24_chat.file_upload(portal, portal.task, picture, dry_run=False)
        return portal, picture, exc.value.disk_file_id

    def test_genuine_partial_upload_is_committed_after_check(self, tmp_path):
        portal, picture, disk_id = self._partial(tmp_path)
        result = b24_chat.file_upload(portal, portal.task, picture, dry_run=False,
                                      disk_file_id=disk_id)
        assert result["verification"]["verified"] is True
        assert portal.writes() == ["im.v2.File.upload", "disk.folder.uploadFile",
                                   "im.disk.file.commit", "im.disk.file.commit"]
        methods = [method for method, _ in portal.calls]
        assert methods[-4:-1] == ["im.disk.folder.get", "disk.file.get", "im.disk.file.commit"]

    @pytest.mark.parametrize("name, size, folder, deleted, needle", [
        ("private-from-disk.xlsx", len(PNG), 555, 0, "имя 'private-from-disk.xlsx'"),
        ("graph.png", 12345, 555, 0, "размер '12345'"),
        ("graph.png", len(PNG), 777, 0, "папка '777', а у чата 7001 — 555"),
        ("graph.png", len(PNG), 555, 3, "в корзине"),
    ], ids=["foreign-name", "wrong-size", "other-folder", "in-trash"])
    def test_foreign_disk_file_is_not_attached(self, tmp_path, name, size, folder, deleted,
                                               needle):
        picture = tmp_path / "graph.png"
        picture.write_bytes(PNG)
        portal = FakePortal()
        portal.add_disk_file(424242, name, size, folder=folder, deleted=deleted)
        with pytest.raises(b24_chat.ChatError) as exc:
            b24_chat.file_upload(portal, portal.task, picture, dry_run=False,
                                 disk_file_id=424242)
        assert exc.value.code == b24_chat.DISK_FILE_MISMATCH
        assert needle in exc.value.description
        assert portal.writes() == []

    def test_unknown_disk_file_is_not_attached(self, tmp_path):
        picture = tmp_path / "graph.png"
        picture.write_bytes(PNG)
        portal = FakePortal()
        with pytest.raises(b24_chat.ChatError) as exc:
            b24_chat.file_upload(portal, portal.task, picture, dry_run=False,
                                 disk_file_id=424242)
        assert exc.value.code == b24_chat.DISK_FILE_MISMATCH
        assert "ERROR_NOT_FOUND" in exc.value.description
        assert portal.writes() == []

    def test_portal_without_size_field_is_not_trusted(self, tmp_path):
        picture = tmp_path / "graph.png"
        picture.write_bytes(PNG)
        info = {"ID": "777", "NAME": "graph.png", "TYPE": "file", "PARENT_ID": "555",
                "DELETED_TYPE": "0"}
        transport = FakeTransport({"im.disk.folder.get": {"ID": 555}, "disk.file.get": info})
        with pytest.raises(b24_chat.ChatError, match="размер None"):
            b24_chat.file_upload(transport, owner_task(), picture, dry_run=False,
                                 disk_file_id=777)
        assert transport.writes() == []

    def test_uniquified_name_passes(self, tmp_path):
        picture = tmp_path / "graph.png"
        picture.write_bytes(PNG)
        portal = FakePortal()
        portal.add_disk_file(5555, "graph (1).png", len(PNG))
        result = b24_chat.file_upload(portal, portal.task, picture, dry_run=False,
                                      disk_file_id="5555")
        assert result["via"] == "im.disk.file.commit"
        assert portal.writes() == ["im.disk.file.commit"]

    @pytest.mark.parametrize("bad", [True, 0, -3, "abc", 7.5])
    def test_bad_disk_file_id_is_bad_input_before_network(self, tmp_path, bad):
        picture = tmp_path / "graph.png"
        picture.write_bytes(PNG)
        transport = NoNetworkTransport()
        with pytest.raises(b24_chat.ChatError) as exc:
            b24_chat.file_upload(transport, owner_task(), picture, dry_run=False,
                                 disk_file_id=bad)
        assert exc.value.code == "BAD_INPUT"
        assert transport.calls == []

    def test_dry_run_names_the_check(self, tmp_path):
        picture = tmp_path / "graph.png"
        picture.write_bytes(PNG)
        plan = b24_chat.file_upload(NoNetworkTransport(), owner_task(), picture,
                                    disk_file_id=777)
        assert plan["would_send"]["method"] == "im.disk.file.commit"
        assert "disk.file.get" in plan["would_send"]["check_before_commit"]


# -- Транспорт: JSON-тело, повтор только для чтения ------------------------------


class FakeResponse:
    def __init__(self, body: bytes, status: int = 200) -> None:
        self._body = body
        self.status = status

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Opener:
    """Поддельный urlopen: исходы по очереди (последний повторяется), запросы — в журнал.

    Исход-функция вызывается на каждый запрос: у HTTPError тело читается один раз,
    поэтому ошибки с телом создаются заново.
    """

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        if callable(outcome):
            outcome = outcome()
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, FakeResponse):
            return outcome
        return FakeResponse(json.dumps(outcome).encode())


def http_error(status: int, payload) -> urllib.error.HTTPError:
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return urllib.error.HTTPError(BASE + "im.message.add", status, "err", {}, io.BytesIO(body))


def make_transport(opener: Opener, sleeps: list | None = None) -> b24_chat.JsonTransport:
    record = sleeps.append if sleeps is not None else (lambda _s: None)
    return b24_chat.JsonTransport(BASE, opener=opener, sleep=record)


class TestJsonTransport:
    def test_posts_json_body_to_method_url(self):
        opener = Opener({"result": 42})
        params = {"DIALOG_ID": "chat1", "MESSAGE": "Привет", "ATTACH": [{"MESSAGE": "x"}]}
        assert make_transport(opener).call("im.message.add", params, write=True) == 42
        request = opener.requests[0]
        assert request.full_url == f"https://portal.example.test/rest/41/{TOKEN}/im.message.add"
        assert request.get_method() == "POST"
        assert request.get_header("Content-type") == "application/json"
        assert json.loads(request.data.decode("utf-8")) == params

    def test_read_is_retried_with_pause(self):
        sleeps: list = []
        down = urllib.error.URLError("сеть лежит")
        opener = Opener(down, down, {"result": {"ok": 1}})
        assert make_transport(opener, sleeps).call("im.dialog.messages.get", {}) == {"ok": 1}
        assert len(opener.requests) == 3
        assert sleeps == [1.0, 2.0]

    def test_read_gives_up_after_retries(self):
        sleeps: list = []
        opener = Opener(urllib.error.URLError(TimeoutError("timed out")))
        with pytest.raises(b24_chat.TransportError):
            make_transport(opener, sleeps).call("tasks.task.get", {"taskId": 1})
        assert len(opener.requests) == 4
        assert sleeps == [1.0, 2.0, 4.0]

    def test_read_is_retried_on_query_limit(self):
        busy = http_error(503, {"error": "QUERY_LIMIT_EXCEEDED", "error_description": "Too many"})
        opener = Opener(busy, {"result": 5})
        assert make_transport(opener).call("tasks.task.get", {"taskId": 1}) == 5
        assert len(opener.requests) == 2

    def test_read_is_not_retried_on_access_denied(self):
        sleeps: list = []
        opener = Opener(http_error(403, {"error": "ACCESS_DENIED", "error_description": "нет"}))
        with pytest.raises(BitrixError) as exc:
            make_transport(opener, sleeps).call("tasks.task.get", {"taskId": 1})
        assert exc.value.code == "ACCESS_DENIED"
        assert len(opener.requests) == 1
        assert sleeps == []

    @pytest.mark.parametrize("outcome, error_type, code", [
        (lambda: urllib.error.URLError(TimeoutError("timed out")), b24_chat.WriteUncertain,
         "WRITE_UNCERTAIN"),
        (lambda: http_error(500, {"error": "INTERNAL_SERVER_ERROR"}), b24_chat.WriteUncertain,
         "WRITE_UNCERTAIN"),
        (lambda: http_error(502, b"<html>Bad gateway</html>"), b24_chat.WriteUncertain,
         "WRITE_UNCERTAIN"),
        (lambda: http_error(503, {"error": "QUERY_LIMIT_EXCEEDED"}), BitrixError,
         "QUERY_LIMIT_EXCEEDED"),
        (lambda: urllib.error.URLError(ConnectionRefusedError(111, "refused")),
         b24_chat.TransportError, "TRANSPORT"),
    ])
    def test_write_is_never_retried(self, outcome, error_type, code):
        sleeps: list = []
        opener = Opener(outcome, {"result": 1})
        with pytest.raises(error_type) as exc:
            make_transport(opener, sleeps).call("im.message.add", {"MESSAGE": "x"}, write=True)
        assert exc.value.code == code
        assert len(opener.requests) == 1, "запись повторилась бы — дубль"
        assert sleeps == []

    def test_refused_connection_is_marked_not_sent(self):
        opener = Opener(urllib.error.URLError(ConnectionRefusedError(111, "refused")))
        with pytest.raises(b24_chat.TransportError) as exc:
            make_transport(opener).call("im.message.add", {}, write=True)
        assert exc.value.sent is False
        assert not isinstance(exc.value, b24_chat.WriteUncertain)

    def test_bad_method_name_is_refused_before_request(self):
        opener = Opener({"result": 1})
        with pytest.raises(b24_chat.ChatError):
            make_transport(opener).call("../profile", {})
        assert opener.requests == []


# -- Вебхук не утекает -------------------------------------------------------------


def _all_text(exc: BaseException) -> str:
    return str(exc) + repr(exc) + "".join(traceback.format_exception(exc))


class TestWebhookNeverLeaks:
    @pytest.mark.parametrize("outcome", [
        lambda: urllib.error.URLError(f"не достучаться до {BASE}"),
        lambda: ValueError(f"unknown url type: {BASE}im.message.add"),
        lambda: FakeResponse(f"<html>{BASE}</html>".encode()),
        lambda: http_error(400, {"error": "INVALID", "error_description": f"плохо: {BASE}"}),
        lambda: http_error(500, f"{BASE} упал".encode()),
    ])
    @pytest.mark.parametrize("write", [False, True])
    def test_errors_have_no_token(self, outcome, write):
        transport = b24_chat.JsonTransport(BASE, opener=Opener(outcome), read_retries=1,
                                           sleep=lambda _s: None)
        with pytest.raises(BitrixError) as exc:
            transport.call("im.message.add", {"MESSAGE": "x"}, write=write)
        assert TOKEN not in _all_text(exc.value)
        assert "/rest/41/***" in str(exc.value), "адрес был в ошибке и должен быть замаскирован"

    def test_repr_has_no_token(self):
        transport = b24_chat.JsonTransport(BASE)
        assert TOKEN not in repr(transport)
        assert "/rest/41/***" in repr(transport)

    def test_legacy_non_json_error_has_no_token(self):
        response = FakeResponse(b"<html>maintenance</html>")
        with patch("b24_tasks.urllib.request.urlopen", return_value=response):
            with pytest.raises(RuntimeError, match="Non-JSON") as exc:
                b24_tasks._http_call_json(f"{BASE}profile.json")
        assert TOKEN not in _all_text(exc.value)

    def test_legacy_bad_scheme_error_has_no_token(self):
        with pytest.raises(ValueError) as exc:
            b24_tasks._http_call_json(f"portal.example.test/rest/41/{TOKEN}/profile.json")
        assert TOKEN not in _all_text(exc.value)

    def test_env_wins_over_dotenv(self, tmp_path):
        dotenv = tmp_path / ".env"
        dotenv.write_text("B24_WEBHOOK_BASE=https://other.example/rest/41/zzzzzzzz/\n")
        base = b24_chat.webhook_base_from_env({"B24_WEBHOOK_BASE": BASE}, dotenv)
        assert base == BASE.rstrip("/")

    def test_dotenv_is_read_when_env_is_empty(self, tmp_path):
        dotenv = tmp_path / ".env"
        dotenv.write_text(f"# вебхук\nexport B24_WEBHOOK_BASE='{BASE}'\n")
        assert b24_chat.webhook_base_from_env({}, dotenv) == BASE.rstrip("/")

    def test_missing_webhook_is_clear_config_error(self, tmp_path):
        with pytest.raises(b24_chat.ConfigError, match="не задан"):
            b24_chat.webhook_base_from_env({}, tmp_path / "нет.env")

    def test_malformed_webhook_value_is_not_echoed(self, tmp_path):
        with pytest.raises(b24_chat.ConfigError) as exc:
            b24_chat.webhook_base_from_env({"B24_WEBHOOK_BASE": f"ftp://x/{TOKEN}"}, None)
        assert TOKEN not in _all_text(exc.value)


class TestLegacyWritesAreNotRetried:
    """b24_tasks: запись (create/update/lifecycle/checklist) — одна попытка, чтение — с повтором."""

    def test_create_task_is_not_retried(self):
        with patch("b24_tasks.urllib.request.urlopen",
                   side_effect=urllib.error.URLError("timed out")) as urlopen, \
                patch("b24_tasks.time.sleep") as sleep:
            with pytest.raises(urllib.error.URLError):
                b24_tasks._create_task(BASE.rstrip("/"), {"TITLE": "x"})
        assert urlopen.call_count == 1
        sleep.assert_not_called()

    def test_checklist_add_is_not_retried(self):
        with patch("b24_tasks.urllib.request.urlopen",
                   side_effect=urllib.error.URLError("timed out")) as urlopen, \
                patch("b24_tasks.time.sleep"):
            with pytest.raises(urllib.error.URLError):
                b24_tasks._checklist_add(BASE.rstrip("/"), "1", {"TITLE": "x"})
        assert urlopen.call_count == 1

    def test_task_get_is_still_retried(self):
        with patch("b24_tasks.urllib.request.urlopen",
                   side_effect=urllib.error.URLError("timed out")) as urlopen, \
                patch("b24_tasks.time.sleep") as sleep:
            with pytest.raises(urllib.error.URLError):
                b24_tasks._get_task_full(BASE.rstrip("/"), "1")
        assert urlopen.call_count == 4
        assert sleep.call_count == 3


# -- Длины и структура вложения ------------------------------------------------------


def _attach_of(size: int) -> list:
    return [{"MESSAGE": "a" * size}]


class TestLimits:
    def test_message_at_limit_passes(self):
        assert b24_chat.check_message("я" * 20_000)["message_chars"] == 20_000

    def test_message_over_limit_is_refused(self):
        with pytest.raises(b24_chat.LimitExceeded, match=r"\(\.\.\.\)"):
            b24_chat.check_message("я" * 20_001)

    def test_empty_message_without_attach_is_refused(self):
        with pytest.raises(b24_chat.LimitExceeded, match="MESSAGE_EMPTY"):
            b24_chat.check_message("   ")

    def test_attach_size_is_php_serialize_bytes_when_larger(self):
        value = {"NAME": "Итог", "VALUE": 5}
        php = 'a:2:{s:4:"NAME";s:8:"Итог";s:5:"VALUE";i:5;}'
        assert b24_chat.attach_size(value) == len(php.encode("utf-8"))

    def test_attach_size_is_json_chars_when_larger(self):
        value = [1, 2, 3]  # JSON [1,2,3] = 7, serialize a:3:{i:0;i:1;...} = 30
        assert b24_chat.attach_size(value) == max(7, 30)

    def test_attach_boundary_60000(self):
        overhead = b24_chat.attach_size(_attach_of(50_000)) - 50_000
        largest = 59_999 - overhead
        assert b24_chat.attach_size(_attach_of(largest)) == 59_999
        assert b24_chat.check_message("", _attach_of(largest))["attach_chars"] == 59_999
        with pytest.raises(b24_chat.LimitExceeded, match="ATTACH_OVERSIZE"):
            b24_chat.check_message("", _attach_of(largest + 1))

    def test_oversized_attach_is_refused_before_network(self):
        transport = NoNetworkTransport()
        with pytest.raises(b24_chat.LimitExceeded):
            b24_chat.chat_post(transport, owner_task(), "x", _attach_of(60_000), dry_run=False)
        assert transport.calls == []

    @pytest.mark.parametrize("items, needle", [
        ([{"NAME": "a", "VALUE": "1", "DISPLAY": "TABLE"}], "TABLE"),
        ([{"NAME": "a", "VALUE": "1", "DISPLAY": "ROW"},
          {"NAME": "b", "VALUE": "2", "DISPLAY": "LINE"}], "одинаковый DISPLAY"),
        ([{"NAME": "a", "VALUE": "1"}, {"NAME": "b", "VALUE": "2", "DISPLAY": "ROW"}],
         "одинаковый DISPLAY"),
        ([{"NAME": "a", "VALUE": "1", "DISPLAY": "CARDS"}], "неизвестный DISPLAY"),
        ([], "непустой"),
    ])
    def test_bad_grid_is_refused(self, items, needle):
        with pytest.raises(b24_chat.LimitExceeded, match=needle):
            b24_chat.check_message("x", [{"GRID": items}])

    @pytest.mark.parametrize("attach, needle", [
        ([{"IMAGE": {"LINK": "figures/01.png"}}], "абсолютным URL"),
        ([{"IMAGE": [{"LINK": "file:///tmp/a.png"}]}], "абсолютным URL"),
        ([{"KEYBOARD": {}}], "не поддержан"),
        ([{"MESSAGE": "a", "GRID": []}], "одним ключом"),
        ({"COLOR_TOKEN": "primary"}, "BLOCKS"),
    ])
    def test_bad_blocks_are_refused(self, attach, needle):
        with pytest.raises(b24_chat.LimitExceeded, match=needle):
            b24_chat.check_message("x", attach)

    def test_full_attach_with_all_blocks_passes(self):
        attach = {"COLOR_TOKEN": "primary", "BLOCKS": [
            {"MESSAGE": "[B]Итоги[/B]"},
            {"GRID": [{"NAME": "Прогонов", "VALUE": "42", "DISPLAY": "LINE"},
                      {"NAME": "Отказов", "VALUE": "2", "DISPLAY": "LINE",
                       "COLOR_TOKEN": "alert"}]},
            {"DELIMITER": {"SIZE": 200, "COLOR": "#c6c6c6"}},
            {"LINK": {"NAME": "Задача", "LINK": "https://portal.example.test/company/"}},
            {"FILE": {"NAME": "отчёт.pdf", "LINK": "https://portal.example.test/a.pdf"}},
            {"IMAGE": {"LINK": "https://portal.example.test/a.png"}},
        ]}
        sizes = b24_chat.check_message("Отчёт", attach)
        assert 0 < sizes["attach_chars"] < b24_chat.ATTACH_MAX_CHARS

    def test_attach_json_string_is_accepted(self):
        attach = json.dumps([{"GRID": [{"NAME": "a", "VALUE": "1", "DISPLAY": "ROW"}]}])
        plan = b24_chat.chat_post(NoNetworkTransport(), owner_task(), "x", attach)
        assert plan["would_send"]["params"]["ATTACH"][0]["GRID"][0]["DISPLAY"] == "ROW"


# -- Сухой прогон — без сети -----------------------------------------------------------


class TestDryRunWithoutNetwork:
    def test_chat_post_is_dry_by_default(self):
        transport = NoNetworkTransport()
        plan = b24_chat.chat_post(transport, owner_task(), "Отчёт [B]готов[/B]")
        assert plan["dry_run"] is True
        assert plan["would_send"] == {"method": "im.message.add", "params": {
            "DIALOG_ID": f"chat{CHAT_ID}", "MESSAGE": "Отчёт [B]готов[/B]"}}
        assert transport.calls == []

    def test_file_upload_is_dry_by_default(self, tmp_path):
        picture = tmp_path / "graph.png"
        picture.write_bytes(PNG)
        transport = NoNetworkTransport()
        plan = b24_chat.file_upload(transport, owner_task(), picture, "Рис. 1")
        assert plan["dry_run"] is True
        assert plan["would_send"]["method"] == "im.v2.File.upload"
        assert plan["would_send"]["dialogId"] == f"chat{CHAT_ID}"
        assert plan["file"]["size"] == len(PNG)
        assert "base64" in plan["would_send"]["fields"]["content"]  # заглушка, не содержимое
        assert transport.calls == []

    def test_description_update_is_dry_by_default(self, tmp_path):
        transport = NoNetworkTransport()
        plan = b24_chat.description_block_update(transport, owner_task(), "29.09.2026",
                                                 "Отчёт в чате", snapshot_dir=tmp_path)
        assert plan["dry_run"] is True
        tail = "- Последнее обновление 29.09.2026 -\nОтчёт в чате"
        assert plan["new_description"].endswith(tail)
        assert transport.calls == []
        assert list(tmp_path.iterdir()) == []  # и без записи снимка


# -- Отправка и загрузка ------------------------------------------------------------------


class TestChatPostAndUpload:
    def test_chat_post_writes_once_and_reads_back(self):
        portal = FakePortal()
        result = b24_chat.chat_post(portal, portal.task, "Готово", dry_run=False)
        assert portal.writes() == ["im.message.add"]
        assert result["message_id"] == portal.messages[-1]["id"]
        assert result["verification"]["verified"] is True
        assert result["verification"]["text_matches"] is True

    def test_v2_upload_sends_plain_base64_and_verifies(self, tmp_path):
        portal = FakePortal()
        picture = tmp_path / "graph.png"
        picture.write_bytes(PNG)
        with patch.object(portal, "_im_v2_File_upload", wraps=portal._im_v2_File_upload) as v2:
            result = b24_chat.file_upload(portal, portal.task, picture, "Рис. 1", dry_run=False)
        fields = v2.call_args.args[0]["fields"]
        assert fields["content"] == base64.b64encode(PNG).decode("ascii")
        assert not fields["content"].startswith("data:")
        assert fields == {**fields, "name": "graph.png", "message": "Рис. 1"}
        assert result["via"] == "im.v2.File.upload"
        assert result["verification"]["verified"] is True
        assert portal.writes() == ["im.v2.File.upload"]

    @pytest.mark.parametrize("error", [
        BitrixError("ERROR_METHOD_NOT_FOUND", "Method not found!", 404),
        BitrixError("METHOD_NOT_FOUND", "", None),
        BitrixError("ERROR_CORE", "Method not found!", 404),
    ])
    def test_fallback_to_im_disk_when_v2_is_unknown(self, tmp_path, error):
        picture = tmp_path / "graph.png"
        picture.write_bytes(PNG)
        transport = FakeTransport({
            "im.v2.File.upload": error,
            "im.disk.folder.get": {"ID": 555},
            "disk.folder.uploadFile": {"ID": 777, "NAME": "graph.png"},
            "im.disk.file.commit": {"MESSAGE_ID": 9001, "DISK_ID": [777]},
        })
        result = b24_chat.file_upload(transport, owner_task(), picture, "Рис. 1",
                                      dry_run=False, read_back=False)
        assert transport.methods() == ["im.v2.File.upload", "im.disk.folder.get",
                                       "disk.folder.uploadFile", "im.disk.file.commit"]
        assert transport.writes() == ["im.v2.File.upload", "disk.folder.uploadFile",
                                      "im.disk.file.commit"]
        assert transport.calls[1][1] == {"CHAT_ID": CHAT_ID}
        assert transport.calls[2][1] == {
            "id": 555, "data": {"NAME": "graph.png"},
            "fileContent": ["graph.png", base64.b64encode(PNG).decode("ascii")],
            "generateUniqueName": True}
        assert transport.calls[3][1] == {"CHAT_ID": CHAT_ID, "FILE_ID": [777], "MESSAGE": "Рис. 1"}
        assert (result["via"], result["message_id"], result["file_ids"]) == (
            "im.disk.file.commit", 9001, [777])

    @pytest.mark.parametrize("error", [
        BitrixError("ACCESS_DENIED", "Access denied"),
        b24_chat.WriteUncertain("ответ потерян"),
        b24_chat.TransportError("сеть", sent=False),
    ])
    def test_no_fallback_on_other_errors(self, tmp_path, error):
        picture = tmp_path / "graph.png"
        picture.write_bytes(PNG)
        transport = FakeTransport({"im.v2.File.upload": error})
        with pytest.raises(type(error)):
            b24_chat.file_upload(transport, owner_task(), picture, dry_run=False)
        assert transport.methods() == ["im.v2.File.upload"]

    def test_failed_commit_keeps_disk_id_and_resume_only_commits(self, tmp_path):
        picture = tmp_path / "graph.png"
        picture.write_bytes(PNG)
        transport = FakeTransport({
            "im.v2.File.upload": BitrixError("ERROR_METHOD_NOT_FOUND", "Method not found!", 404),
            "im.disk.folder.get": {"ID": 555},
            "disk.folder.uploadFile": {"ID": 777, "NAME": "graph.png"},
            "im.disk.file.commit": [BitrixError("ACCESS_ERROR", "нет прав"),
                                    {"MESSAGE_ID": 9002, "DISK_ID": [777]}],
            "disk.file.get": {"ID": "777", "NAME": "graph.png", "TYPE": "file",
                              "PARENT_ID": "555", "DELETED_TYPE": "0", "SIZE": str(len(PNG))},
        })
        with pytest.raises(b24_chat.PartialUpload) as exc:
            b24_chat.file_upload(transport, owner_task(), picture, dry_run=False, read_back=False)
        assert exc.value.disk_file_id == 777
        assert exc.value.uncertain is False
        result = b24_chat.file_upload(transport, owner_task(), picture, dry_run=False,
                                      read_back=False, disk_file_id=777)
        assert result["message_id"] == 9002
        assert transport.writes().count("disk.folder.uploadFile") == 1, "файл не грузится дважды"
        assert transport.methods()[-3:] == ["im.disk.folder.get", "disk.file.get",
                                            "im.disk.file.commit"]

    def test_file_over_100_mb_is_refused_before_network(self, tmp_path):
        huge = tmp_path / "huge.bin"
        with huge.open("wb") as handle:
            handle.truncate(b24_chat.FILE_MAX_BYTES + 1)  # разреженный файл
        transport = NoNetworkTransport()
        with pytest.raises(b24_chat.LimitExceeded, match="100 МБ"):
            b24_chat.file_upload(transport, owner_task(), huge, dry_run=False)
        assert transport.calls == []


# -- Сверка чтением чата ----------------------------------------------------------------


class TestVerify:
    def test_history_pages_back_with_last_id_and_only_reads(self):
        page1 = {"messages": [{"id": i, "text": "x", "params": {}} for i in range(200, 150, -1)]}
        page2 = {"messages": [{"id": i, "text": "x", "params": {}} for i in range(150, 140, -1)]}
        transport = FakeTransport({"im.dialog.messages.get": [page1, page2]})
        history = b24_chat.chat_history(transport, CHAT_ID)
        assert len(history["messages"]) == 60
        assert transport.calls[0][1] == {"DIALOG_ID": f"chat{CHAT_ID}", "LIMIT": 50}
        assert transport.calls[1][1]["LAST_ID"] == 151
        assert transport.writes() == []

    def test_verify_by_id_and_file(self):
        history = {"messages": [{"id": 5, "text": "Рис. 1", "params": {"FILE_ID": ["77"]}}],
                   "files": [{"id": 77, "name": "a.png"}]}
        assert b24_chat.verify_in_history(history, message_id=5, file_ids=[77])["verified"]
        other = b24_chat.verify_in_history(history, message_id=5, file_ids=[78])
        assert other["verified"] is False
        assert "без нашего файла" in other["reason"]

    def test_verify_reports_missing_message(self):
        result = b24_chat.verify_in_history({"messages": []}, message_id=5)
        assert result["verified"] is False
        assert "не найдено" in result["reason"]

    def test_find_by_uniquified_file_name(self):
        history = {"messages": [{"id": 3, "text": "", "params": {"FILE_ID": [9]}}],
                   "files": [{"id": 9, "name": "abc (1).png"}]}
        assert b24_chat.find_message(history, file_name="abc.png")["id"] == 3
        assert b24_chat.find_message(history, file_name="abd.png") is None

    def test_text_match_ignores_bbcode_and_spacing(self):
        history = {"messages": [{"id": 4, "text": "[B]Итог[/B]\n  готов", "params": {}}]}
        assert b24_chat.find_message(history, text="Итог готов")["id"] == 4


# -- Описание: заменяемый блок, снимок, «#N» → «№N» -----------------------------------


class TestHashToNumero:
    @pytest.mark.parametrize("source, expected", [
        ("см. #5102, #5103.", "см. №5102, №5103."),
        ("(#2177)", "(№2177)"),
        ("[B]#12[/B]", "[B]№12[/B]"),
        ("#7 в начале", "№7 в начале"),
        ("[COLOR=#123456]x[/COLOR]", "[COLOR=#123456]x[/COLOR]"),
        ("https://x.example/page#12", "https://x.example/page#12"),
        ("&#1234;", "&#1234;"),
        ("abc#12", "abc#12"),
        ("#12abc", "#12abc"),
        ("#тег", "#тег"),
    ])
    def test_cases(self, source, expected):
        assert b24_chat.hash_to_numero(source) == expected


class TestDescriptionBlock:
    def test_block_is_appended_when_absent(self):
        plan = b24_chat.compose_description("Цель.\nПлан.", "29.09.2026", "Отчёт в чате")
        assert plan.new_description == ("Цель.\nПлан.\n\n- Последнее обновление 29.09.2026 -\n"
                                        "Отчёт в чате")
        assert plan.old_block == ""

    def test_block_is_replaced_not_accumulated(self):
        first = b24_chat.compose_description("Цель.", "2026-09-28", "Старое").new_description
        second = b24_chat.compose_description(first, "29.09.2026", "Новое")
        assert second.new_description == "Цель.\n\n- Последнее обновление 29.09.2026 -\nНовое"
        assert second.new_description.count("Последнее обновление") == 1
        assert second.old_block == "- Последнее обновление 28.09.2026 -\nСтарое"

    def test_legacy_long_dash_header_is_recognized_and_replaced(self):
        legacy = "Цель.\n\n— Последнее обновление 28.09.2026 —\nСтарое"
        plan = b24_chat.compose_description(legacy, "30.09.2026", "Новое")
        assert plan.old_block == "— Последнее обновление 28.09.2026 —\nСтарое"
        assert plan.new_description == "Цель.\n\n- Последнее обновление 30.09.2026 -\nНовое"

    def test_hand_typed_hyphen_header_is_recognized(self):
        plan = b24_chat.compose_description(
            "Цель.\r\n\r\n-- Последнее обновление 01.09.2026 --\r\nстарое", "29.09.2026", "x")
        assert plan.new_description == "Цель.\n\n- Последнее обновление 29.09.2026 -\nx"

    def test_two_blocks_are_refused(self):
        text = ("— Последнее обновление 01.09.2026 —\nа\n\nсередина\n\n"
                "— Последнее обновление 02.09.2026 —\nб")
        with pytest.raises(b24_chat.ChatError) as exc:
            b24_chat.compose_description(text, "29.09.2026", "x")
        assert exc.value.code == "BLOCK_DUPLICATED"

    def test_hashes_become_numero_in_block_and_old_text(self):
        plan = b24_chat.compose_description("Связано с #12 и #13.", "29.09.2026", "см. #5102")
        assert plan.new_description == ("Связано с №12 и №13.\n\n"
                                        "- Последнее обновление 29.09.2026 -\nсм. №5102")
        assert plan.hash_fixes == 2

    def test_keeping_hashes_is_warned_about(self, tmp_path):
        plan = b24_chat.description_block_update(
            NoNetworkTransport(), owner_task(description="Связано с #12."), "29.09.2026", "x",
            snapshot_dir=tmp_path, fix_hashes=False)
        assert "Связано с #12." in plan["new_description"]
        assert any("теги" in w for w in plan["warnings"])

    def test_header_inside_text_is_refused(self):
        with pytest.raises(b24_chat.ChatError, match="не должен содержать"):
            b24_chat.compose_description("Цель.", "29.09.2026",
                                         "— Последнее обновление 01.01.2026 —")

    def test_update_snapshots_writes_once_and_verifies(self, tmp_path):
        portal = FakePortal(owner_task(description="Цель.\nПлан."))
        result = b24_chat.description_block_update(
            portal, portal.task, "29.09.2026", "Отчёт в чате", snapshot_dir=tmp_path,
            dry_run=False)
        assert portal.writes() == ["tasks.task.update"]
        assert result["verification"]["ok"] is True
        assert result["verification"]["prefix_intact"] is True
        assert Path(result["snapshot"]).read_text(encoding="utf-8") == "Цель.\nПлан."
        assert portal.task["description"] == ("Цель.\nПлан.\n\n- Последнее обновление "
                                              "29.09.2026 -\nОтчёт в чате")

    def test_repeat_update_does_not_write_again(self, tmp_path):
        portal = FakePortal(owner_task(description="Цель."))
        for _ in range(2):
            result = b24_chat.description_block_update(
                portal, portal.task, "29.09.2026", "x", snapshot_dir=tmp_path, dry_run=False)
        assert portal.writes() == ["tasks.task.update"]
        assert result["skipped"]

    def test_damaged_old_text_after_write_is_detected(self, tmp_path):
        task = owner_task(description="Цель.\nПлан.")
        damaged = {**task, "description": "Цель.\n\n— Последнее обновление 29.09.2026 —\nx"}
        transport = FakeTransport({"tasks.task.get": [{"task": task}, {"task": damaged}],
                                   "tasks.task.update": {"task": {}}})
        with pytest.raises(b24_chat.VerificationFailed) as exc:
            b24_chat.description_block_update(transport, task, "29.09.2026", "x",
                                              snapshot_dir=tmp_path, dry_run=False)
        assert "снимок" in exc.value.description
        snapshots = list(tmp_path.iterdir())
        assert [s.read_text(encoding="utf-8") for s in snapshots] == ["Цель.\nПлан."]

    def test_accumulated_block_after_write_is_detected(self, tmp_path):
        task = owner_task(description="Цель.")
        twice = ("Цель.\n\n— Последнее обновление 28.09.2026 —\nx\n\n"
                 "— Последнее обновление 29.09.2026 —\nx")
        doubled = {**task, "description": twice}
        transport = FakeTransport({"tasks.task.get": [{"task": task}, {"task": doubled}],
                                   "tasks.task.update": {"task": {}}})
        with pytest.raises(b24_chat.VerificationFailed, match="'blocks': 2"):
            b24_chat.description_block_update(transport, task, "29.09.2026", "x",
                                              snapshot_dir=tmp_path, dry_run=False)

    def test_stale_description_is_not_overwritten(self, tmp_path):
        task = owner_task(description="Цель.")
        edited = {**task, "description": "Цель. Кто-то дописал."}
        transport = FakeTransport({"tasks.task.get": {"task": edited}})
        with pytest.raises(b24_chat.ChatError) as exc:
            b24_chat.description_block_update(transport, task, "29.09.2026", "x",
                                              snapshot_dir=tmp_path, dry_run=False)
        assert exc.value.code == "STALE"
        assert "tasks.task.update" not in transport.methods()


class TestHistoryDepth:
    def test_depth_limits_what_is_requested(self):
        page = {"messages": [{"id": i, "text": "x", "params": {}} for i in range(100, 80, -1)]}
        transport = FakeTransport({"im.dialog.messages.get": page})
        history = b24_chat.chat_history(transport, CHAT_ID, depth=20)
        assert len(history["messages"]) == 20
        assert [params["LIMIT"] for _, params, _ in transport.calls] == [20]


class TestNoLongDashes:
    """Правило владельца 30.09.2026: в том, что уходит в Б24, нет «—» и «–»."""

    @pytest.mark.parametrize("dash", ["—", "–"])
    def test_message_text_with_long_dash_is_refused(self, dash):
        with pytest.raises(b24_chat.ChatError) as err:
            b24_chat.check_message(f"Срок {dash} 09.10")
        assert err.value.code == "LONG_DASH"

    def test_attach_string_with_long_dash_is_refused(self):
        attach = [{"GRID": [{"NAME": "Фаза", "VALUE": "5 — к 06.10", "DISPLAY": "LINE"}]}]
        with pytest.raises(b24_chat.ChatError) as err:
            b24_chat.check_message("текст", attach)
        assert err.value.code == "LONG_DASH"

    def test_hyphen_and_minus_pass(self):
        assert b24_chat.check_message("Срок: 09.10, фазы 0-4, итог -5 дБ")["message_chars"] > 0

    def test_block_body_with_long_dash_is_refused(self):
        with pytest.raises(b24_chat.ChatError) as err:
            b24_chat.compose_description("Цель.", "30.09.2026", "Срок — 09.10")
        assert err.value.code == "LONG_DASH"

    def test_old_description_text_with_dashes_is_left_alone(self):
        plan = b24_chat.compose_description("Цель — старая.", "30.09.2026", "Новое")
        assert plan.new_description.startswith("Цель — старая.")


class TestLegacyWrappedBlock:
    """Прежние блоки в обёртке [b]…[/b] узнаются и заменяются, а не остаются вторым блоком."""

    @pytest.mark.parametrize("header", ["[b]— Последнее обновление 02.09.2026 —[/b]",
                                        "[B]- Последнее обновление 02.09.2026 -[/B]"])
    def test_wrapped_header_is_replaced(self, header):
        old = f"Цель.\n\n{header}\nсм. комментарий в форуме"
        plan = b24_chat.compose_description(old, "30.09.2026", "Новое")
        assert plan.old_block == f"{header}\nсм. комментарий в форуме"
        assert plan.new_description == "Цель.\n\n- Последнее обновление 30.09.2026 -\nНовое"
        assert plan.new_description.count("Последнее обновление") == 1


class TestStrayBlockHeader:
    """Отметка прежнего блока с текстом в той же строке: блоком не узнаётся,
    новый блок стал бы второй отметкой."""

    STRAY = "[b]— Последнее обновление 12.09.2026 —[/b] итог работ в чате задачи (сообщение 1)."

    @pytest.mark.parametrize("description", [
        f"Цель.\n\n{STRAY}",
        f"Цель.\n\n{STRAY}\n\n- Последнее обновление 30.09.2026 -\nНовое",
        "Цель.\nПоследнее обновление 01.09.2026: см. чат",
        "Цель.\nПоследнее обновление 01.09.2026",
        # [b] строкой выше: не заголовок (иначе [b] остался бы незакрытым), значит отметка без блока
        "Статус:\n[b]Итоги\n— Последнее обновление 02.09.2026 —[/b]\nтекст",
    ])
    def test_is_refused(self, description):
        with pytest.raises(b24_chat.ChatError) as exc:
            b24_chat.compose_description(description, "30.09.2026", "Новое")
        assert exc.value.code == "STRAY_BLOCK"
        assert "Последнее обновление" in exc.value.description

    def test_refused_before_any_write(self, tmp_path):
        portal = FakePortal(owner_task(description=f"Цель.\n\n{self.STRAY}"))
        with pytest.raises(b24_chat.ChatError, match="второй отметкой"):
            b24_chat.description_block_update(portal, portal.task, "30.09.2026", "Новое",
                                              snapshot_dir=tmp_path, dry_run=False)
        assert portal.writes() == []

    @pytest.mark.parametrize("description", [
        "Цель. См. «Последнее обновление» ниже, дата 12.09.2026.",
        "[b]Итог работ на 12.09.2026:[/b] в чате задачи (сообщение 1).",
        "Цель: откатить.\nПоследнее обновление 15.08.2026 сломало экспорт отчётов.",
        "Цель.\n- Последнее обновление 15.08.2026 прошивки сломало загрузку",
    ])
    def test_prose_is_not_refused(self, description):
        plan = b24_chat.compose_description(description, "30.09.2026", "Новое")
        assert plan.new_description == (f"{description}\n\n"
                                        "- Последнее обновление 30.09.2026 -\nНовое")


class TestBlockTextAndLegacyEdges:
    def test_wrapped_header_in_middle_plus_block_is_duplicate(self):
        text = ("Цель.\n\n[b]— Последнее обновление 02.09.2026 —[/b]\nстарое\n\n"
                "- Последнее обновление 30.09.2026 -\nновое")
        with pytest.raises(b24_chat.ChatError) as exc:
            b24_chat.compose_description(text, "30.09.2026", "x")
        assert exc.value.code == "BLOCK_DUPLICATED"

    @pytest.mark.parametrize("text", [
        "[b]- Последнее обновление 01.01.2026 -[/b]",
        "итог\r\n- Последнее обновление 01.01.2026 -\r\nещё",
        "итог\r- Последнее обновление 01.01.2026 -\rещё",
    ])
    def test_header_inside_block_text_is_refused(self, text):
        with pytest.raises(b24_chat.ChatError, match="не должен содержать"):
            b24_chat.compose_description("Цель.", "30.09.2026", text)

    def test_block_text_line_endings_are_normalized(self):
        plan = b24_chat.compose_description("Цель.", "30.09.2026", "а\r\nб  \r\nв")
        assert plan.new_description == "Цель.\n\n- Последнее обновление 30.09.2026 -\nа\nб\nв"


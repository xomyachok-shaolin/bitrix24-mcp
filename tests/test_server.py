"""Tests for server.py — verify tools are correctly defined and dispatched.

Most tests patch the b24_tasks helpers and invoke the tool functions directly;
the MCP layer (FastMCP argument validation) is exercised through
server.mcp.call_tool where it matters (see TestMcpLayer).
"""
from __future__ import annotations

import asyncio
import inspect
import os
import sys
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Provide a dummy webhook so server module loads cleanly
os.environ["B24_WEBHOOK_BASE"] = "http://example.test/rest/1/dummytoken"

import server  # noqa: E402
from b24_tasks import BitrixError  # noqa: E402
from tests.fakes import (  # noqa: E402
    SHARED_ALLOWED,
    SHARED_TASK_ID,
    FakePortal,
    grant_record,
    owner_task,
    shared_task,
)


def _call(tool_name: str, **kwargs):
    """Invoke a FastMCP-decorated tool by its registered name."""
    # FastMCP stores tools in mcp._tool_manager._tools; for portability
    # we just look at top-level module attributes that are tools.
    func = getattr(server, tool_name, None)
    if callable(func):
        return func(**kwargs)
    raise AssertionError(f"Tool not found: {tool_name}")


class TestTaskStatusEnum:
    def test_values(self):
        assert int(server.TaskStatus.NEW) == 1
        assert int(server.TaskStatus.PENDING) == 2
        assert int(server.TaskStatus.IN_PROGRESS) == 3
        assert int(server.TaskStatus.SUPPOSEDLY_COMPLETED) == 4
        assert int(server.TaskStatus.COMPLETED) == 5
        assert int(server.TaskStatus.DEFERRED) == 6
        assert int(server.TaskStatus.DECLINED) == 7


class TestFindTasksFilters:
    """Verify find_tasks builds the correct Bitrix filter dict."""

    def test_title_contains_translates_to_like(self):
        captured = {}

        def fake_iter(base, filter_, select, order):
            captured["filter"] = filter_
            return iter([])

        with patch("server._iter_tasks", side_effect=fake_iter):
            with patch("server._get_profile_id", return_value="41"):
                _call("find_tasks", title_contains="прошивка")
        assert captured["filter"]["%TITLE"] == "прошивка"

    def test_status_in_single(self):
        captured = {}
        with patch("server._iter_tasks", side_effect=lambda *a, **kw: captured.setdefault("filter", a[1]) or iter([])):
            with patch("server._get_profile_id", return_value="41"):
                _call("find_tasks", title_contains="x", status_in="3")
        assert captured["filter"]["STATUS"] == "3"

    def test_status_in_multiple_becomes_list(self):
        captured = {}
        with patch("server._iter_tasks", side_effect=lambda *a, **kw: captured.setdefault("filter", a[1]) or iter([])):
            with patch("server._get_profile_id", return_value="41"):
                _call("find_tasks", title_contains="x", status_in="2,3")
        assert captured["filter"]["STATUS"] == ["2", "3"]

    def test_status_not_in(self):
        captured = {}
        with patch("server._iter_tasks", side_effect=lambda *a, **kw: captured.setdefault("filter", a[1]) or iter([])):
            with patch("server._get_profile_id", return_value="41"):
                _call("find_tasks", title_contains="x", status_not_in="5,6")
        assert captured["filter"]["!STATUS"] == ["5", "6"]

    def test_responsible_id_me_resolves(self):
        captured = {}
        with patch("server._iter_tasks", side_effect=lambda *a, **kw: captured.setdefault("filter", a[1]) or iter([])):
            with patch("server._get_profile_id", return_value="41"):
                _call("find_tasks", responsible_id="me")
        assert captured["filter"]["RESPONSIBLE_ID"] == "41"

    def test_deadline_range(self):
        captured = {}
        with patch("server._iter_tasks", side_effect=lambda *a, **kw: captured.setdefault("filter", a[1]) or iter([])):
            with patch("server._get_profile_id", return_value="41"):
                _call(
                    "find_tasks",
                    deadline_after="2026-01-01",
                    deadline_before="2026-12-31",
                )
        assert captured["filter"][">=DEADLINE"] == "2026-01-01"
        assert captured["filter"]["<=DEADLINE"] == "2026-12-31"

    def test_extra_filter_merged(self):
        captured = {}
        with patch("server._iter_tasks", side_effect=lambda *a, **kw: captured.setdefault("filter", a[1]) or iter([])):
            with patch("server._get_profile_id", return_value="41"):
                _call(
                    "find_tasks",
                    title_contains="x",
                    extra_filter={"!GROUP_ID": "0"},
                )
        assert captured["filter"]["!GROUP_ID"] == "0"

    def test_no_filters_defaults_to_responsible_me(self):
        captured = {}
        with patch("server._iter_tasks", side_effect=lambda *a, **kw: captured.setdefault("filter", a[1]) or iter([])):
            with patch("server._get_profile_id", return_value="41"):
                _call("find_tasks")
        assert captured["filter"]["RESPONSIBLE_ID"] == "41"


class TestSetDescriptionAutoLifecycle:
    """set_description should renew → update → complete for closed tasks."""

    def test_closed_task_path(self):
        with patch("server._get_task_full") as get_task, \
             patch("server._renew_task") as renew, \
             patch("server._update_task") as update, \
             patch("server._complete_task") as complete:
            get_task.side_effect = [
                owner_task(id="1939", status="5"),   # initial fetch (+ owner guard)
                owner_task(id="1939", status="5"),   # final re-fetch
            ]
            update.return_value = {"id": "1939"}
            out = _call("set_description", task_id="1939", description="new")

        assert out["was_closed"] is True
        renew.assert_called_once_with("http://example.test/rest/1/dummytoken", "1939")
        update.assert_called_once()
        complete.assert_called_once_with("http://example.test/rest/1/dummytoken", "1939")

    def test_open_task_path(self):
        with patch("server._get_task_full") as get_task, \
             patch("server._renew_task") as renew, \
             patch("server._update_task") as update, \
             patch("server._complete_task") as complete:
            get_task.return_value = owner_task(id="100", status="2")
            update.return_value = {"id": "100"}
            out = _call("set_description", task_id="100", description="new")

        assert out["was_closed"] is False
        renew.assert_not_called()
        complete.assert_not_called()
        update.assert_called_once()


class TestAddMember:
    def test_add_observer_appends(self):
        with patch("server._get_task_full") as get_task, \
             patch("server._update_task") as update:
            get_task.return_value = owner_task(id="1", auditors=["41"])
            update.return_value = {"id": "1"}
            out = _call("add_observer", task_id="1", user_id="30")

        assert out["added"] is True
        assert out["members"] == ["41", "30"]
        update.assert_called_once()
        # second arg of _update_task is task_id, third is fields
        args, _ = update.call_args
        assert args[2]["AUDITORS"] == ["41", "30"]

    def test_add_observer_idempotent(self):
        with patch("server._get_task_full") as get_task, \
             patch("server._update_task") as update:
            get_task.return_value = owner_task(id="1", auditors=["41"])
            out = _call("add_observer", task_id="1", user_id="41")

        assert out["added"] is False
        update.assert_not_called()


class TestReturnTypes:
    """Tools must return dict/list, NOT a JSON string."""

    def test_get_profile_returns_dict(self):
        with patch("server._get_profile_id", return_value="41"):
            out = _call("get_profile")
        assert isinstance(out, dict)
        assert out == {"user_id": "41"}

    def test_list_tasks_returns_list(self):
        with patch("server._iter_tasks", return_value=iter([{"id": "1"}, {"id": "2"}])):
            with patch("server._get_profile_id", return_value="41"):
                out = _call("list_tasks")
        assert isinstance(out, list)
        assert len(out) == 2

    def test_update_task_accepts_dict(self):
        with patch("server._get_task_full", return_value=owner_task(id="1")), \
                patch("server._update_task", return_value={"id": "1"}) as update:
            out = _call("update_task", task_id="1", fields={"STATUS": "5"})
        update.assert_called_once()
        args, _ = update.call_args
        assert args[2] == {"STATUS": "5"}
        assert isinstance(out, dict)


# -- Чат задачи: chat_read / chat_post / chat_upload ---------------------------------


class TestChatTools:
    """Инструменты чата: сухой прогон по умолчанию, отказ по правилу владельца."""

    def test_chat_post_is_dry_run_by_default(self):
        portal = FakePortal()
        with patch("server._chat_transport", return_value=portal):
            out = _call("chat_post", task_id="1234", text="Отчёт готов")
        assert out["dry_run"] is True
        assert out["would_send"]["params"]["DIALOG_ID"] == "chat7001"
        assert portal.writes() == []

    def test_chat_post_writes_only_with_dry_run_false(self):
        portal = FakePortal()
        with patch("server._chat_transport", return_value=portal):
            out = _call("chat_post", task_id="1234", text="Отчёт готов", dry_run=False)
        assert portal.writes() == ["im.message.add"]
        assert out["verification"]["verified"] is True

    def test_chat_post_refuses_foreign_task(self):
        portal = FakePortal(owner_task(auditors=["23", "40"]))
        with patch("server._chat_transport", return_value=portal):
            out = _call("chat_post", task_id="1234", text="x", dry_run=False)
        assert out["error"]["code"] == "OWNER_GUARD"
        assert "AUDITORS: 23, 40" in out["error"]["description"]
        assert portal.writes() == []

    def test_chat_upload_is_dry_run_by_default(self, tmp_path):
        picture = tmp_path / "a.png"
        picture.write_bytes(b"\x89PNG\r\n\x1a\n")
        portal = FakePortal()
        with patch("server._chat_transport", return_value=portal):
            out = _call("chat_upload", task_id="1234", path=str(picture), message="Рис. 1")
        assert out["dry_run"] is True
        assert out["would_send"]["method"] == "im.v2.File.upload"
        assert portal.writes() == []

    def test_chat_read_returns_messages(self):
        portal = FakePortal()
        portal.call("im.message.add", {"MESSAGE": "Привет"}, write=True)
        with patch("server._chat_transport", return_value=portal):
            out = _call("chat_read", task_id="1234", limit=5)
        assert [m["text"] for m in out["messages"]] == ["Привет"]

    def test_repeated_chat_post_is_blocked_as_duplicate(self):
        portal = FakePortal()
        with patch("server._chat_transport", return_value=portal):
            _call("chat_post", task_id="1234", text="Отчёт готов", dry_run=False)
            again = _call("chat_post", task_id="1234", text="Отчёт готов", dry_run=False)
        assert again["error"]["code"] == "DUPLICATE"
        assert portal.writes() == ["im.message.add"]

    def test_allow_duplicate_sends_again(self):
        portal = FakePortal()
        with patch("server._chat_transport", return_value=portal):
            for _ in range(2):
                _call("chat_post", task_id="1234", text="Напоминание", dry_run=False,
                      allow_duplicate=True)
        assert portal.writes() == ["im.message.add", "im.message.add"]

    def test_repeated_chat_upload_is_blocked_as_duplicate(self, tmp_path):
        picture = tmp_path / "a.png"
        picture.write_bytes(b"\x89PNG\r\n\x1a\n")
        portal = FakePortal()
        with patch("server._chat_transport", return_value=portal):
            first = _call("chat_upload", task_id="1234", path=str(picture), dry_run=False)
            again = _call("chat_upload", task_id="1234", path=str(picture), dry_run=False)
        assert first["verification"]["verified"] is True
        assert again["error"]["code"] == "DUPLICATE"
        assert portal.writes() == ["im.v2.File.upload"]

    def test_chat_tools_report_limits_as_structured_error(self):
        with patch("server._chat_transport", return_value=FakePortal()):
            out = _call("chat_post", task_id="1234", text="я" * 20_001)
        assert out["error"]["code"] == "LIMIT"


def _picture(tmp_path: Path) -> str:
    picture = tmp_path / "a.png"
    picture.write_bytes(b"\x89PNG\r\n\x1a\n")
    return str(picture)


def _mcp(tool: str, arguments: dict):
    """Вызов через FastMCP (валидация аргументов pydantic, как у клиента MCP)."""
    _, structured = asyncio.run(server.mcp.call_tool(tool, arguments))
    return structured["result"]


class TestChatToolsHaveNoPermission:
    """Ревью: разрешение, которое вызывающий выдаёт себе сам, — в MCP его нет вовсе.

    Даже при действующей записи владельца в grants.json MCP пишет только в
    задачи «только 41»; задача с другими участниками — CLI b24_report.py.
    """

    @pytest.fixture(autouse=True)
    def _owner_grant(self, grants):
        grants(grant_record())  # запись владельца есть — MCP её всё равно не использует

    @pytest.mark.parametrize("tool", ["chat_post", "chat_upload"])
    def test_permission_is_not_in_tool_schema_or_signature(self, tool, tmp_path):
        schema = {t.name: t for t in server.mcp._tool_manager.list_tools()}[tool].parameters
        assert "allowed_participants" not in schema["properties"]
        assert "allowed_participants" not in inspect.signature(getattr(server, tool)).parameters
        what = {"text": "x"} if tool == "chat_post" else {"path": _picture(tmp_path)}
        with pytest.raises(TypeError, match="allowed_participants"):
            _call(tool, task_id=SHARED_TASK_ID, allowed_participants=SHARED_ALLOWED, **what)

    @pytest.mark.parametrize("tool", ["chat_post", "chat_upload"])
    @pytest.mark.parametrize("allowed", [SHARED_ALLOWED, [23, 24, 40], "[23,24,40]", [True]])
    def test_permission_argument_through_mcp_grants_nothing(self, tool, allowed, tmp_path):
        """Ревью P6/P7: аргумент отбрасывается FastMCP, правило «только 41» в силе."""
        portal = FakePortal(shared_task())
        what = {"text": "Отчёт"} if tool == "chat_post" else {"path": _picture(tmp_path)}
        with patch("server._chat_transport", return_value=portal):
            out = _mcp(tool, {"task_id": SHARED_TASK_ID, "dry_run": False,
                              "allowed_participants": allowed, **what})
        assert out["error"]["code"] == "OWNER_GUARD"
        assert "ACCOMPLICES: 24; AUDITORS: 23, 40" in out["error"]["description"]
        assert portal.writes() == []

    def test_refusal_text_cannot_be_turned_into_a_write(self):
        """Ревью P7: отказ → «23,24,40» из текста → повтор — всё равно отказ."""
        portal = FakePortal(shared_task())
        with patch("server._chat_transport", return_value=portal):
            first = _mcp("chat_post", {"task_id": SHARED_TASK_ID, "text": "x", "dry_run": False})
            again = _mcp("chat_post", {"task_id": SHARED_TASK_ID, "text": "x", "dry_run": False,
                                       "allowed_participants": "23,24,40"})
        assert first["error"]["code"] == again["error"]["code"] == "OWNER_GUARD"
        assert portal.writes() == []

    @pytest.mark.parametrize("tool", ["chat_post", "chat_upload"])
    def test_deferred_task_is_refused(self, tool, tmp_path):
        portal = FakePortal(owner_task(status="6"))
        what = {"text": "x"} if tool == "chat_post" else {"path": _picture(tmp_path)}
        with patch("server._chat_transport", return_value=portal):
            out = _call(tool, task_id="1234", dry_run=False, **what)
        assert out["error"]["code"] == "OWNER_GUARD"
        assert "отложена" in out["error"]["description"]
        assert portal.writes() == []

    def test_default_result_has_no_permission(self):
        with patch("server._chat_transport", return_value=FakePortal()):
            out = _call("chat_post", task_id="1234", text="x")
        assert "permission" not in out


class TestMcpLayer:
    """Через server.mcp.call_tool: те же ответы, что при прямом вызове."""

    def test_chat_post_dry_run_through_mcp(self):
        portal = FakePortal()
        with patch("server._chat_transport", return_value=portal):
            out = _mcp("chat_post", {"task_id": "1234", "text": "Отчёт готов"})
        assert out["dry_run"] is True
        assert out["would_send"]["params"]["DIALOG_ID"] == "chat7001"
        assert portal.writes() == []

    def test_foreign_disk_id_through_mcp_is_not_attached(self, tmp_path):
        """Ревью: disk_file_id у chat_upload — только после disk.file.get."""
        portal = FakePortal()
        portal.add_disk_file(424242, "private-from-disk.xlsx", 4096, folder=777)
        with patch("server._chat_transport", return_value=portal):
            out = _mcp("chat_upload", {"task_id": "1234", "path": _picture(tmp_path),
                                       "dry_run": False, "disk_file_id": "424242"})
        assert out["error"]["code"] == "DISK_FILE_MISMATCH"
        assert portal.writes() == []

    @pytest.mark.parametrize("tool, arguments", [
        ("update_task", {"fields": {"TITLE": "x"}}),
        ("add_comment", {"message": "x"}),
        ("complete_checklist_item", {"item_id": "1"}),
    ])
    def test_write_tool_through_mcp_is_guarded(self, tool, arguments):
        with ExitStack() as stack:
            stack.enter_context(patch("server._get_task_full", return_value=shared_task()))
            writes = [stack.enter_context(patch(f"server.{name}")) for name in WRITE_HELPERS]
            out = _mcp(tool, {"task_id": SHARED_TASK_ID, **arguments})
        assert out["error"]["code"] == "OWNER_GUARD"
        assert not any(mock.called for mock in writes)


# -- Правило владельца во всех инструментах записи ---------------------------------------

WRITE_HELPERS = (
    "_update_task", "_complete_task", "_renew_task", "_defer_task", "_start_task",
    "_pause_task", "_delegate_task", "_add_task_comment", "_checklist_add",
    "_checklist_update", "_checklist_delete", "_checklist_complete", "_checklist_renew",
)

# инструмент → (аргументы кроме task_id, помощник, который пишет)
WRITE_TOOLS = {
    "update_task": ({"fields": {"TITLE": "x"}}, "_update_task"),
    "set_description": ({"description": "x"}, "_update_task"),
    "assign": ({"user_id": "41"}, "_update_task"),
    "add_accomplice": ({"user_id": "24"}, "_update_task"),
    "add_observer": ({"user_id": "23"}, "_update_task"),
    "delegate_task": ({"user_id": "41"}, "_delegate_task"),
    "complete_task": ({}, "_complete_task"),
    "renew_task": ({}, "_renew_task"),
    "defer_task": ({}, "_defer_task"),
    "start_task": ({}, "_start_task"),
    "pause_task": ({}, "_pause_task"),
    "add_comment": ({"message": "x"}, "_add_task_comment"),
    "add_checklist_item": ({"title": "x"}, "_checklist_add"),
    "update_checklist_item": ({"item_id": "1", "title": "x"}, "_checklist_update"),
    "delete_checklist_item": ({"item_id": "1"}, "_checklist_delete"),
    "complete_checklist_item": ({"item_id": "1"}, "_checklist_complete"),
    "renew_checklist_item": ({"item_id": "1"}, "_checklist_renew"),
}
READ_TOOLS = {"get_profile", "list_tasks", "find_tasks", "get_task", "list_comments",
              "get_checklist", "list_child_tasks", "export_subtree", "find_user",
              "find_workgroup", "chat_read"}
# пишут, но правило проверяют сами: чат — b24_chat, сдвиг — по каждой задаче;
# create_task не пишет в существующую задачу
SELF_GUARDED_OR_NEW = {"chat_post", "chat_upload", "shift_task_dates", "create_task"}


def _run_write_tool(tool: str, task: dict):
    arguments, _ = WRITE_TOOLS[tool]
    with ExitStack() as stack:
        get_task = stack.enter_context(patch("server._get_task_full", return_value=task))
        writes = {name: stack.enter_context(patch(f"server.{name}", return_value={"ok": 1}))
                  for name in WRITE_HELPERS}
        out = _call(tool, task_id=str(task.get("id", "1234")), **arguments)
    return out, writes, get_task


class TestWriteToolsGuard:
    """Ревью: add_comment, update_task, … писали в любую задачу — теперь проверка до записи."""

    def test_every_tool_is_classified(self):
        names = {t.name for t in server.mcp._tool_manager.list_tools()}
        assert names == set(WRITE_TOOLS) | READ_TOOLS | SELF_GUARDED_OR_NEW, \
            "новый инструмент: решите, пишет ли он, и добавьте проверку владельца"

    @pytest.mark.parametrize("tool", sorted(WRITE_TOOLS))
    @pytest.mark.parametrize("task", [
        shared_task(), owner_task(status="6"), owner_task(realStatus="6"),
        owner_task(createdBy="23"), owner_task(responsibleId="24"),
        {k: v for k, v in owner_task().items() if k != "auditors"},
    ], ids=["shared", "deferred", "real-deferred", "foreign-creator", "foreign-responsible",
            "no-auditors-field"])
    def test_foreign_or_deferred_task_gets_no_write(self, tool, task):
        out, writes, _ = _run_write_tool(tool, task)
        assert out["error"]["code"] == "OWNER_GUARD"
        assert not any(mock.called for mock in writes.values()), \
            [name for name, mock in writes.items() if mock.called]

    @pytest.mark.parametrize("tool", sorted(WRITE_TOOLS))
    def test_owner_task_is_written_once(self, tool):
        out, writes, get_task = _run_write_tool(tool, owner_task())
        _, helper = WRITE_TOOLS[tool]
        assert "error" not in out
        assert writes[helper].call_count == 1
        assert get_task.call_args.args[1] == "1234", "задача прочитана до записи"
        others = [name for name, mock in writes.items() if mock.called and name != helper]
        assert others == []

    @pytest.mark.parametrize("tool", sorted(WRITE_TOOLS))
    def test_bad_task_id_is_refused_before_reading(self, tool):
        arguments, _ = WRITE_TOOLS[tool]
        with patch("server._get_task_full") as get_task:
            out = _call(tool, task_id="12a", **arguments)
        assert out["error"]["code"] == "BAD_INPUT"
        get_task.assert_not_called()

    def test_add_comment_docstring_no_longer_disclaims_the_rule(self):
        assert "НЕ проверяет" not in server.add_comment.__doc__
        assert "OWNER_GUARD" in server.add_comment.__doc__


def _subtree(*ids: str) -> dict:
    return {tid: {"ID": tid, "TITLE": f"t{tid}", "STATUS": "2",
                  "DEADLINE": "2026-09-30T19:00:00+05:00"} for tid in ids}


class TestShiftTaskDatesGuard:
    def _run(self, tasks: dict, **kwargs):
        with patch("server._collect_subtree_with_data", return_value=_subtree(*tasks)), \
                patch("server._get_task_full", side_effect=lambda _b, tid: tasks[tid]), \
                patch("server._update_task") as update, \
                patch("server._add_task_comment") as comment:
            out = _call("shift_task_dates", root_id="100", months=1, **kwargs)
        return out, update, comment

    @pytest.mark.parametrize("dry_run", [False, True])
    @pytest.mark.parametrize("child", [owner_task(id="101", status="6"),
                                       owner_task(id="101", auditors=["23"])],
                             ids=["deferred-child", "foreign-child"])
    def test_one_refused_task_stops_the_whole_shift(self, child, dry_run):
        out, update, comment = self._run({"100": owner_task(id="100"), "101": child},
                                         dry_run=dry_run)
        assert out["error"]["code"] == "OWNER_GUARD"
        assert "№101" in out["error"]["description"]
        update.assert_not_called()
        comment.assert_not_called()

    def test_foreign_root_is_refused(self):
        out, update, comment = self._run({"100": shared_task(id="100")}, include_subtree=True)
        assert out["error"]["code"] == "OWNER_GUARD"
        update.assert_not_called()
        comment.assert_not_called()

    def test_owner_tree_is_shifted(self):
        out, update, comment = self._run({"100": owner_task(id="100"),
                                          "101": owner_task(id="101")})
        assert out["updates_ok"] == 2
        assert update.call_count == 2
        comment.assert_called_once()


class TestDeprecatedCommentTools:
    def test_comment_tools_are_marked_deprecated(self):
        assert "УСТАРЕЛО" in server.add_comment.__doc__
        assert "chat_post" in server.add_comment.__doc__
        assert "УСТАРЕЛО" in server.list_comments.__doc__
        assert "chat_read" in server.list_comments.__doc__


class TestErrDictRedaction:
    def test_webhook_is_cut_from_tool_errors(self):
        leaked = RuntimeError(f"Non-JSON response from {server._BASE}/profile.json")
        out = server._err_dict(leaked)
        assert "dummytoken" not in out["error"]["description"]
        bitrix = server._err_dict(BitrixError("X", f"see {server._BASE}"))
        assert "dummytoken" not in bitrix["error"]["description"]

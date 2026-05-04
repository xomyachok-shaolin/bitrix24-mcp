"""Tests for server.py — verify tools are correctly defined and dispatched.

The MCP layer is not exercised end-to-end; we test the underlying logic
by patching the b24_tasks helpers and invoking the FunctionTool callbacks
directly.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Provide a dummy webhook so server module loads cleanly
os.environ["B24_WEBHOOK_BASE"] = "http://example.test/rest/1/dummytoken"

import server  # noqa: E402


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
                {"id": "1939", "STATUS": "5"},   # initial fetch
                {"id": "1939", "STATUS": "5"},   # final re-fetch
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
            get_task.return_value = {"id": "100", "STATUS": "2"}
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
            get_task.return_value = {"id": "1", "AUDITORS": ["10", "20"]}
            update.return_value = {"id": "1"}
            out = _call("add_observer", task_id="1", user_id="30")

        assert out["added"] is True
        assert out["members"] == ["10", "20", "30"]
        update.assert_called_once()
        # second arg of _update_task is task_id, third is fields
        args, _ = update.call_args
        assert args[2]["AUDITORS"] == ["10", "20", "30"]

    def test_add_observer_idempotent(self):
        with patch("server._get_task_full") as get_task, \
             patch("server._update_task") as update:
            get_task.return_value = {"id": "1", "AUDITORS": ["30"]}
            out = _call("add_observer", task_id="1", user_id="30")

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
        with patch("server._update_task", return_value={"id": "1"}) as update:
            out = _call("update_task", task_id="1", fields={"STATUS": "5"})
        update.assert_called_once()
        args, _ = update.call_args
        assert args[2] == {"STATUS": "5"}
        assert isinstance(out, dict)

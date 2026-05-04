"""Tests for b24_tasks helpers — pure functions and HTTP layer with mocks."""
from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from b24_tasks import (  # noqa: E402
    BitrixError,
    _extract_tasks_and_next,
    _flatten_params,
    _get_any_field,
    _http_call_json,
    _normalize_base,
)


class TestNormalizeBase:
    def test_strips_trailing_slash(self):
        assert _normalize_base("https://x.bitrix24.ru/rest/41/abc/") == \
            "https://x.bitrix24.ru/rest/41/abc"

    def test_strips_method_suffix(self):
        assert _normalize_base("https://x.bitrix24.ru/rest/41/abc/profile.json") == \
            "https://x.bitrix24.ru/rest/41/abc"

    def test_empty_url_raises(self):
        with pytest.raises(ValueError, match="Empty"):
            _normalize_base("")
        with pytest.raises(ValueError, match="Empty"):
            _normalize_base("   ")


class TestFlattenParams:
    def test_simple_dict(self):
        out = dict(_flatten_params({"a": 1, "b": "x"}))
        assert out == {"a": "1", "b": "x"}

    def test_nested_dict(self):
        out = dict(_flatten_params({"filter": {"STATUS": "5"}}))
        assert out == {"filter[STATUS]": "5"}

    def test_list_value(self):
        out = _flatten_params({"select": ["ID", "TITLE"]})
        # Order preserved
        assert out == [("select[0]", "ID"), ("select[1]", "TITLE")]

    def test_skips_none(self):
        out = dict(_flatten_params({"a": None, "b": 2}))
        assert out == {"b": "2"}

    def test_deep_nesting(self):
        out = dict(_flatten_params({"f": {"g": {"h": "x"}}}))
        assert out == {"f[g][h]": "x"}


class TestGetAnyField:
    def test_exact_match(self):
        assert _get_any_field({"TITLE": "x"}, "TITLE") == "x"

    def test_case_insensitive_upper(self):
        assert _get_any_field({"TITLE": "x"}, "title") == "x"

    def test_case_insensitive_lower(self):
        assert _get_any_field({"title": "x"}, "TITLE") == "x"

    def test_missing_returns_none(self):
        assert _get_any_field({}, "TITLE") is None


class TestExtractTasksAndNext:
    def test_dict_result_with_tasks(self):
        parsed = {"result": {"tasks": [{"id": "1"}, {"id": "2"}], "next": 50}}
        tasks, nxt = _extract_tasks_and_next(parsed)
        assert tasks == [{"id": "1"}, {"id": "2"}]
        assert nxt == 50

    def test_list_result(self):
        parsed = {"result": [{"id": "1"}]}
        tasks, nxt = _extract_tasks_and_next(parsed)
        assert tasks == [{"id": "1"}]
        assert nxt is None

    def test_top_level_next(self):
        parsed = {"result": {"tasks": []}, "next": 100}
        tasks, nxt = _extract_tasks_and_next(parsed)
        assert tasks == []
        assert nxt == 100

    def test_invalid_next_treated_as_none(self):
        parsed = {"result": {"tasks": [], "next": "not_a_number"}}
        tasks, nxt = _extract_tasks_and_next(parsed)
        assert nxt is None


class TestBitrixError:
    def test_basic(self):
        e = BitrixError("ACCESS_DENIED", "Нет доступа")
        assert e.code == "ACCESS_DENIED"
        assert e.description == "Нет доступа"
        assert "ACCESS_DENIED: Нет доступа" in str(e)

    def test_with_status(self):
        e = BitrixError("RATE_LIMIT", "Too many", status=429)
        assert "[429]" in str(e)
        assert e.status == 429

    def test_no_description(self):
        e = BitrixError("ERROR_CORE")
        assert str(e) == "ERROR_CORE"


class TestHttpCallJsonErrors:
    """Mock urlopen to verify error parsing."""

    def _make_response(self, payload):
        body = json.dumps(payload).encode("utf-8")
        m = MagicMock()
        m.__enter__ = lambda *_: m
        m.__exit__ = lambda *_: None
        m.read.return_value = body
        return m

    def test_bitrix_error_raises_typed(self):
        with patch("b24_tasks.urllib.request.urlopen") as urlopen:
            urlopen.return_value = self._make_response({
                "error": "ACCESS_DENIED",
                "error_description": "Нет доступа к редактированию задачи",
            })
            with pytest.raises(BitrixError) as exc:
                _http_call_json("http://example/rest/1/abc/profile.json")
            assert exc.value.code == "ACCESS_DENIED"
            assert "Нет доступа" in exc.value.description

    def test_success_returns_parsed(self):
        with patch("b24_tasks.urllib.request.urlopen") as urlopen:
            urlopen.return_value = self._make_response({"result": {"ID": "41"}})
            out = _http_call_json("http://example/rest/1/abc/profile.json")
            assert out == {"result": {"ID": "41"}}

    def test_non_json_response_raises(self):
        with patch("b24_tasks.urllib.request.urlopen") as urlopen:
            m = MagicMock()
            m.__enter__ = lambda *_: m
            m.__exit__ = lambda *_: None
            m.read.return_value = b"<html>nope</html>"
            urlopen.return_value = m
            with pytest.raises(RuntimeError, match="Non-JSON"):
                _http_call_json("http://example/rest/1/abc/profile.json")

"""Тесты b24_report: спецификация, сборка примера с картинками, план и отправка.

Сборка идёт по-настоящему (matplotlib + graphviz; из .venv — через графический
питон). Отправка — только на FakePortal: сеть запрещена conftest.py.
"""
from __future__ import annotations

import json
import os
import shutil
import struct
import sys
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import b24_chat  # noqa: E402
import b24_report  # noqa: E402
import b24_report_spec as spec_mod  # noqa: E402
from b24_tasks import BitrixError  # noqa: E402
from tests.fakes import (  # noqa: E402
    CHAT_ID,
    SHARED_ALLOWED,
    SHARED_TASK_ID,
    FakePortal,
    grant_record,
    owner_task,
    shared_task,
)

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "report-example.json"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
TOKEN = "s3cr3tT0kenValue42"
TASK = "1234"


def _graphics_available() -> bool:
    python = os.environ.get(b24_report.GRAPHICS_PYTHON_ENV) or b24_report.DEFAULT_GRAPHICS_PYTHON
    return b24_report._has_graphics() or Path(python).is_file()


def _png_size(path: Path) -> tuple[int, int]:
    data = path.read_bytes()
    assert data[:8] == PNG_SIGNATURE, f"{path.name}: не PNG"
    return struct.unpack(">II", data[16:24])


def _example_spec() -> dict:
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


def _no_transport():
    raise AssertionError("без --send транспорт создаваться не должен")


@pytest.fixture(scope="module")
def built_report(tmp_path_factory) -> tuple[Path, dict]:
    if not _graphics_available():
        pytest.skip("нет matplotlib ни в этом питоне, ни в графическом (B24_REPORT_PYTHON)")
    out = tmp_path_factory.mktemp("report") / "example"
    lines: list[str] = []
    code = b24_report.main(["build", str(EXAMPLE), "--out", str(out)], emit=lines.append)
    assert code == b24_report.EXIT_OK, lines
    return out, b24_report.load_manifest(out)


@pytest.fixture
def report_dir(built_report, tmp_path) -> Path:
    """Своя копия собранного отчёта на тест: отправка меняет manifest.json."""
    target = tmp_path / "report"
    shutil.copytree(built_report[0], target)
    return target


def _send(report_dir: Path, portal, *extra: str) -> tuple[int, list[str]]:
    lines: list[str] = []
    code = b24_report.main(["post", str(report_dir), "--task", TASK, "--send", *extra],
                           transport_factory=lambda: portal, emit=lines.append)
    return code, lines


def _items(report_dir: Path) -> dict:
    return b24_report.load_manifest(report_dir)["deliveries"][TASK]["items"]


# -- Спецификация и текст ----------------------------------------------------------------


class TestSpec:
    def test_example_is_valid(self):
        spec = spec_mod.load_spec(EXAMPLE)
        assert [f["type"] for f in spec["figures"]] == ["bar", "line", "table", "graphviz",
                                                        "screenshot"]

    @pytest.mark.parametrize("change, needle", [
        (lambda s: s.pop("title"), "title"),
        (lambda s: s["figures"][0]["series"][0]["values"].pop(), "столько же значений"),
        (lambda s: s["figures"][0].update(series=[{"name": str(i), "values": [1] * 5}
                                                  for i in range(9)]), "от 1 до 8"),
        (lambda s: s["figures"][1].update(id="runs"), "повторяются id"),
        (lambda s: s["figures"][1].update(id="Задержка"), "латиница"),
        (lambda s: s["figures"][2]["rows"][0].pop(), "ровно 4 ячеек"),
        (lambda s: s["figures"][4].update(path="screens/нет.png"), "скриншот не найден"),
        (lambda s: s["figures"][0].update(type="pie"), "type"),
        (lambda s: s["facts"][0].update(color="red"), "color"),
        (lambda s: s.update(date="31.02.2026"), "date"),
        (lambda s: [s.pop(k) for k in ("summary", "facts", "figures", "notes")], "отчёт пуст"),
    ])
    def test_broken_spec_is_explained(self, tmp_path, change, needle):
        spec = _example_spec()
        change(spec)
        path = tmp_path / "spec.json"
        path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
        shutil.copytree(EXAMPLE.parent / "screens", tmp_path / "screens")
        with pytest.raises(spec_mod.ReportError, match=needle):
            spec_mod.load_spec(path)

    @pytest.mark.parametrize("value, text", [
        (1234567, "1 234 567"), (12.5, "12,5"), (12.0, "12"), (-0.25, "-0,25"),
        (None, "—"), (True, "да"), ("как есть", "как есть"),
    ])
    def test_format_value(self, value, text):
        assert spec_mod.format_value(value) == text

    def test_message_lists_figures_and_notes(self):
        spec = spec_mod.load_spec(EXAMPLE)
        message = spec_mod.compose_message(spec, spec["figures"])
        assert message.startswith("[B]Стенд ОКР: итоги недели 39[/B]\n")
        assert "Ниже картинок: 5." in message and "Прогоны по дням" not in message
        assert "• Следующий шаг: прогон на ночной сцене (задача №5103)." in message
        assert "[TABLE]" not in message and "[LIST]" not in message

    def test_attach_uses_line_for_facts_and_row_for_data(self):
        attach = spec_mod.compose_attach(spec_mod.load_spec(EXAMPLE))
        grids = [b["GRID"] for b in attach["BLOCKS"] if "GRID" in b]
        assert {i["DISPLAY"] for i in grids[0]} == {"LINE"}
        assert grids[0][2] == {"NAME": "Отказов", "VALUE": "2", "DISPLAY": "LINE",
                               "COLOR_TOKEN": "alert"}
        assert all({i["DISPLAY"] for i in grid} == {"ROW"} for grid in grids[1:])
        assert {"NAME": "Классификатор", "VALUE": "Прогонов: 42 · Отказов: 2 · Задержка, мс: 5,2",
                "DISPLAY": "ROW"} in grids[3]
        assert sum("DELIMITER" in b for b in attach["BLOCKS"]) == 3
        b24_chat.check_message("x", attach)

    def test_attach_caps_long_tables_and_respects_grid_false(self):
        rows = [[f"r{i}", i] for i in range(30)]
        spec = {"title": "t", "figures": [
            {"type": "table", "title": "Длинная", "columns": ["a", "b"], "rows": rows},
            {"type": "bar", "title": "Без GRID", "grid": False, "x": ["a"],
             "series": [{"name": "s", "values": [1]}]}]}
        attach = spec_mod.compose_attach(spec)
        grid = attach["BLOCKS"][1]["GRID"]
        assert len(grid) == spec_mod.GRID_MAX_ROWS + 1
        assert grid[-1]["VALUE"] == "ещё 10 — см. рисунок"
        assert len(attach["BLOCKS"]) == 2

    def test_report_id_depends_only_on_content(self):
        figures = [{"sha256": "ab"}, {"sha256": "cd"}]
        first = b24_report._report_id({"title": "t", "a": 1}, figures)
        assert first == b24_report._report_id({"a": 1, "title": "t"}, figures)
        assert first != b24_report._report_id({"title": "t", "a": 2}, figures)
        assert first != b24_report._report_id({"title": "t", "a": 1}, figures[:1])


class TestOutDirSafety:
    def test_foreign_non_empty_dir_is_refused(self, tmp_path):
        (tmp_path / "чужое.txt").write_text("x")
        with pytest.raises(spec_mod.ReportError, match="не пуст"):
            b24_report._prepare_out_dir(tmp_path, force=False)

    def test_delivery_log_is_not_lost_without_force(self, tmp_path):
        figure = tmp_path / "figures" / "01-bar-a.png"
        figure.parent.mkdir()
        figure.write_bytes(PNG_SIGNATURE)
        manifest = {"format": b24_report.FORMAT, "figures": [{"file": "figures/01-bar-a.png"}],
                    "deliveries": {TASK: {"items": {}}}}
        b24_report.save_manifest(tmp_path, manifest)
        with pytest.raises(spec_mod.ReportError, match="--force"):
            b24_report._prepare_out_dir(tmp_path, force=False)
        b24_report._prepare_out_dir(tmp_path, force=True)
        assert not figure.exists()


# -- Сборка примера --------------------------------------------------------------------


class TestBuildExample:
    def test_all_figure_kinds_are_rendered_to_png(self, built_report):
        out, manifest = built_report
        assert [f["type"] for f in manifest["figures"]] == ["bar", "line", "table",
                                                            "graphviz", "screenshot"]
        for figure in manifest["figures"]:
            path = out / figure["file"]
            width, height = _png_size(path)
            assert width >= 300 and height >= 60, figure["file"]
            assert path.stat().st_size == figure["bytes"] > 1000
            assert b24_report._sha256(path) == figure["sha256"]
            assert figure["upload_name"] == f"{manifest['report_id']}-{path.name}"

    def test_screenshot_is_copied_unchanged(self, built_report):
        out, manifest = built_report
        shot = out / manifest["figures"][4]["file"]
        source = EXAMPLE.parent / "screens" / "operator-console.png"
        assert shot.read_bytes() == source.read_bytes()

    def test_outputs_respect_chat_limits(self, built_report):
        out, manifest = built_report
        message = (out / b24_report.MESSAGE_FILE).read_text(encoding="utf-8")
        attach = json.loads((out / b24_report.ATTACH_FILE).read_text(encoding="utf-8"))
        sizes = b24_chat.check_message(message, attach)
        assert sizes == {"message_chars": manifest["message"]["chars"],
                         "attach_chars": manifest["attach"]["chars"]}
        assert sizes["message_chars"] <= b24_chat.MESSAGE_MAX_CHARS
        assert sizes["attach_chars"] < b24_chat.ATTACH_MAX_CHARS
        displays = {i["DISPLAY"] for b in attach["BLOCKS"] if "GRID" in b for i in b["GRID"]}
        assert displays <= {"ROW", "LINE"}
        assert manifest["deliveries"] == {}
        assert manifest["figures"][0]["caption"].startswith("[B]Прогоны по дням[/B]")
        assert "рис. 1/5" not in manifest["figures"][0]["caption"]


# -- План и отправка ------------------------------------------------------------------


class TestPost:
    def test_plan_without_send_makes_no_network(self, report_dir):
        before = (report_dir / b24_report.MANIFEST_FILE).read_bytes()
        lines: list[str] = []
        code = b24_report.main(["post", str(report_dir), "--task", TASK, "--bump"],
                               transport_factory=_no_transport, emit=lines.append)
        assert code == b24_report.EXIT_OK
        text = "\n".join(lines)
        assert "СУХОЙ ПРОГОН" in text
        assert text.count("im.v2.File.upload") == 5
        assert "im.message.add" in text and "tasks.task.update" in text
        assert (report_dir / b24_report.MANIFEST_FILE).read_bytes() == before

    def test_send_uploads_posts_and_verifies(self, report_dir):
        portal = FakePortal()
        code, lines = _send(report_dir, portal)
        assert code == b24_report.EXIT_OK, lines
        assert portal.writes() == ["im.message.add"] + ["im.v2.File.upload"] * 5
        items = _items(report_dir)
        assert len(items) == 6
        assert all(s["status"] == "sent" and s["verified"] is True for s in items.values())
        message = (report_dir / b24_report.MESSAGE_FILE).read_text(encoding="utf-8")
        assert portal.messages[0]["text"] == message, "текст идёт первым"
        assert portal.messages[1]["text"].startswith("[B]Прогоны по дням[/B]")

    def test_second_send_does_not_duplicate(self, report_dir):
        portal = FakePortal()
        assert _send(report_dir, portal)[0] == b24_report.EXIT_OK
        code, lines = _send(report_dir, portal)
        assert code == b24_report.EXIT_OK
        assert len(portal.writes()) == 6
        assert sum("уже отправлено" in line for line in lines) == 6

    def test_failed_message_stops_before_pictures_then_resumes(self, report_dir):
        portal = FakePortal()
        portal.fail["im.message.add"] = [BitrixError("ACCESS_ERROR", "нет прав")]
        code, _ = _send(report_dir, portal)
        assert code == b24_report.EXIT_INCOMPLETE
        assert list(_items(report_dir)) == ["message"], "картинки без текста не уходят"
        assert _items(report_dir)["message"]["status"] == "failed"
        assert portal.writes("im.v2.File.upload") == []
        code, _ = _send(report_dir, portal)
        assert code == b24_report.EXIT_OK
        assert len(portal.writes("im.v2.File.upload")) == 5
        message = (report_dir / b24_report.MESSAGE_FILE).read_text(encoding="utf-8")
        assert [m["text"] for m in portal.messages].count(message) == 1

    def test_failed_picture_resumes_without_reposting_text(self, report_dir):
        portal = FakePortal()
        portal.fail["im.v2.File.upload"] = [None, None, BitrixError("UPLOAD_FAILED", "сбой")]
        code, _ = _send(report_dir, portal)
        assert code == b24_report.EXIT_INCOMPLETE
        statuses = [s["status"] for s in _items(report_dir).values()]
        assert statuses == ["sent", "sent", "sent", "failed"], "текст и две картинки ушли, третья упала"
        code, _ = _send(report_dir, portal)
        assert code == b24_report.EXIT_OK
        message = (report_dir / b24_report.MESSAGE_FILE).read_text(encoding="utf-8")
        assert [m["text"] for m in portal.messages].count(message) == 1, "текст второй раз не шлём"
        assert sum(1 for m in portal.messages if m["params"].get("FILE_ID")) == 5

    def test_lost_message_response_is_found_in_chat(self, report_dir):
        portal = FakePortal()
        portal.fail["im.message.add"] = ["lost"]  # сообщение ушло, ответ потерян
        assert _send(report_dir, portal)[0] == b24_report.EXIT_INCOMPLETE
        assert _items(report_dir)["message"]["status"] == "uncertain"
        code, lines = _send(report_dir, portal)
        assert code == b24_report.EXIT_OK
        assert len(portal.writes("im.message.add")) == 1, "повтор дал бы дубль"
        assert _items(report_dir)["message"]["recovered_at"]
        assert any("уже в чате" in line for line in lines)

    def test_lost_upload_response_is_found_by_file_name(self, report_dir):
        portal = FakePortal()
        portal.fail["im.v2.File.upload"] = [None, "lost"]
        assert _send(report_dir, portal)[0] == b24_report.EXIT_INCOMPLETE
        assert _send(report_dir, portal)[0] == b24_report.EXIT_OK
        assert len(portal.writes("im.v2.File.upload")) == 5
        assert all(s["verified"] for s in _items(report_dir).values())

    def test_lost_upload_not_in_chat_is_sent_again(self, report_dir):
        portal = FakePortal()
        portal.fail["im.v2.File.upload"] = [None, BitrixError("UPLOAD_FAILED", "сбой")]
        assert _send(report_dir, portal)[0] == b24_report.EXIT_INCOMPLETE
        assert _send(report_dir, portal)[0] == b24_report.EXIT_OK
        assert len(portal.messages) == 6

    def test_legacy_chain_partial_commit_resumes_with_commit_only(self, report_dir):
        portal = FakePortal(v2=False)
        portal.fail["im.disk.file.commit"] = [BitrixError("ACCESS_ERROR", "нет прав")]
        assert _send(report_dir, portal)[0] == b24_report.EXIT_INCOMPLETE
        key = f"figure:{b24_report.load_manifest(report_dir)['figures'][0]['id']}"
        first = _items(report_dir)[key]
        assert first["status"] == "partial" and first["disk_file_id"]
        assert _send(report_dir, portal)[0] == b24_report.EXIT_OK
        assert len(portal.writes("disk.folder.uploadFile")) == 5, "файл не грузится дважды"
        assert len(portal.messages) == 6
        assert [m for m, _ in portal.calls].count("disk.file.get") == 1, "ID проверен до commit"
        resumed = _items(report_dir)[key]
        assert resumed["disk_file_id"] == first["disk_file_id"]
        assert "resume_refused" not in resumed

    @pytest.mark.parametrize("task", [owner_task(auditors=["23"]), owner_task(status="6")])
    def test_guard_refusal_writes_nothing(self, report_dir, task, capsys):
        portal = FakePortal(task)
        code, _ = _send(report_dir, portal)
        assert code == b24_report.EXIT_REFUSED
        assert portal.writes() == []
        assert b24_report.load_manifest(report_dir)["deliveries"] == {}
        assert "ОТКАЗ" in capsys.readouterr().err

    def test_bump_updates_description_block_once(self, report_dir):
        portal = FakePortal(owner_task(description="Цель работ."))
        code, _ = _send(report_dir, portal, "--bump", "--date", "29.09.2026")
        assert code == b24_report.EXIT_OK
        assert portal.writes().count("tasks.task.update") == 1
        assert portal.task["description"] == (
            "Цель работ.\n\n- Последнее обновление 29.09.2026 -\n"
            "Отчёт «Стенд ОКР: итоги недели 39» в чате задачи (5 рис.).")
        assert list((report_dir / b24_report.SNAPSHOTS_DIR).iterdir())
        bump = b24_report.load_manifest(report_dir)["deliveries"][TASK]["bump"]
        assert bump["status"] == "sent"

    def test_bump_refusal_is_known_before_any_chat_write(self, report_dir, capsys):
        stray = "Цель.\n\n[b]— Последнее обновление 12.09.2026 —[/b] итог работ в чате задачи."
        portal = FakePortal(owner_task(description=stray))
        code, _ = _send(report_dir, portal, "--bump", "--date", "30.09.2026")
        assert code == b24_report.EXIT_ERROR
        assert portal.writes() == []
        err = capsys.readouterr().err
        assert "STRAY_BLOCK" in err and "не отправлен" in err
        assert not (report_dir / b24_report.SNAPSHOTS_DIR).exists()
        assert TASK not in b24_report.load_manifest(report_dir).get("deliveries", {})
        assert portal.task["description"] == stray

    def test_bump_failure_after_send_is_journaled_and_resumed(self, report_dir):
        portal = FakePortal(owner_task(description="Цель работ."))
        portal.fail["tasks.task.update"] = [BitrixError("ACCESS_ERROR", "нет прав")]
        code, lines = _send(report_dir, portal, "--bump", "--date", "30.09.2026")
        assert code == b24_report.EXIT_INCOMPLETE
        bump = b24_report.load_manifest(report_dir)["deliveries"][TASK]["bump"]
        assert bump["status"] == "failed" and "ACCESS_ERROR" in bump["error"]
        assert any("Отчёт в чате отправлен и сверен" in line for line in lines)
        assert portal.task["description"] == "Цель работ."
        code, _ = _send(report_dir, portal, "--bump", "--date", "30.09.2026")
        assert code == b24_report.EXIT_OK
        assert portal.writes().count("im.message.add") == 1
        assert portal.task["description"].endswith(
            "- Последнее обновление 30.09.2026 -\n"
            "Отчёт «Стенд ОКР: итоги недели 39» в чате задачи (5 рис.).")

    def test_modified_figure_blocks_posting(self, report_dir, capsys):
        figure = next((report_dir / b24_report.FIGURES_DIR).iterdir())
        figure.write_bytes(figure.read_bytes() + b"\x00")
        code = b24_report.main(["post", str(report_dir), "--task", TASK],
                               transport_factory=_no_transport, emit=lambda _l: None)
        assert code == b24_report.EXIT_ERROR
        assert "изменён" in capsys.readouterr().err

    def test_webhook_never_printed_or_saved(self, report_dir, capsys):
        base = f"https://portal.example.test/rest/41/{TOKEN}/"

        def opener(request, timeout=None):
            raise urllib.error.URLError(f"не достучаться до {request.full_url}")

        def factory():
            return b24_chat.JsonTransport(base, opener=opener, read_retries=0)

        lines: list[str] = []
        code = b24_report.main(["post", str(report_dir), "--task", TASK, "--send"],
                               transport_factory=factory, emit=lines.append)
        captured = capsys.readouterr()
        assert code == b24_report.EXIT_ERROR
        output = "\n".join(lines) + captured.out + captured.err
        assert "/rest/41/***" in output
        assert TOKEN not in output
        assert TOKEN not in (report_dir / b24_report.MANIFEST_FILE).read_text(encoding="utf-8")

    def test_bad_webhook_value_is_not_echoed(self, report_dir, capsys, monkeypatch):
        monkeypatch.setenv("B24_WEBHOOK_BASE", f"ftp://portal/{TOKEN}")
        code = b24_report.main(["post", str(report_dir), "--task", TASK, "--send"],
                               emit=lambda _l: None)
        captured = capsys.readouterr()
        assert code == b24_report.EXIT_ERROR
        assert "B24_WEBHOOK_BASE" in captured.err
        assert TOKEN not in captured.out + captured.err

    def test_bad_task_number_is_rejected(self, report_dir, capsys):
        code = b24_report.main(["post", str(report_dir), "--task", "12a"],
                               transport_factory=_no_transport, emit=lambda _l: None)
        assert code == b24_report.EXIT_ERROR
        assert "положительным числом" in capsys.readouterr().err


class TestPostSafety:
    """Ревью: пути из manifest, параллельные запуски, ранняя проверка даты."""

    @pytest.mark.parametrize("bad_path", ["/etc/hostname", "../outside.png",
                                          "figures/../../outside.png"])
    def test_manifest_path_outside_report_is_refused(self, report_dir, tmp_path, bad_path,
                                                     capsys):
        outside = tmp_path / "outside.png"
        outside.write_bytes(PNG_SIGNATURE)
        manifest = b24_report.load_manifest(report_dir)
        target = Path(bad_path) if bad_path.startswith("/") else outside
        figures = [{**manifest["figures"][0], "file": bad_path,
                    "sha256": b24_report._sha256(target) if target.is_file() else "x"},
                   *manifest["figures"][1:]]
        b24_report.save_manifest(report_dir, {**manifest, "figures": figures})
        portal = FakePortal()
        code, _ = _send(report_dir, portal)
        assert code == b24_report.EXIT_ERROR
        assert "выходит за каталог отчёта" in capsys.readouterr().err
        assert portal.writes() == []

    def test_concurrent_send_is_refused(self, report_dir, capsys):
        (report_dir / b24_report.LOCK_FILE).write_text(str(os.getpid()))
        portal = FakePortal()
        code, _ = _send(report_dir, portal)
        assert code == b24_report.EXIT_ERROR
        assert "уже идёт" in capsys.readouterr().err
        assert portal.writes() == []

    def test_stale_lock_is_taken_over_and_released(self, report_dir):
        lock = report_dir / b24_report.LOCK_FILE
        lock.write_text("999999999")  # такого процесса нет
        portal = FakePortal()
        assert _send(report_dir, portal)[0] == b24_report.EXIT_OK
        assert not lock.exists()

    def test_bad_bump_date_is_rejected_before_network(self, report_dir, capsys):
        code = b24_report.main(["post", str(report_dir), "--task", TASK, "--send", "--bump",
                                "--date", "31.02.2026"],
                               transport_factory=_no_transport, emit=lambda _l: None)
        assert code == b24_report.EXIT_ERROR
        assert "ДД.ММ.ГГГГ" in capsys.readouterr().err

    def test_plan_shows_commit_only_for_partial_upload(self, report_dir):
        portal = FakePortal(v2=False)
        portal.fail["im.disk.file.commit"] = [BitrixError("ACCESS_ERROR", "нет прав")]
        assert _send(report_dir, portal)[0] == b24_report.EXIT_INCOMPLETE
        lines: list[str] = []
        b24_report.main(["post", str(report_dir), "--task", TASK],
                        transport_factory=_no_transport, emit=lines.append)
        text = "\n".join(lines)
        assert "только прикрепить" in text
        assert "в прошлый раз: partial" in text


# -- Явное разрешение владельца: --allow-participants ----------------------------------

ALLOW = ("--allow-participants", SHARED_ALLOWED)
GRANT_5101 = {"participants": ["23", "24", "40"],
              "roles": {"ACCOMPLICES": ["24"], "AUDITORS": ["23", "40"]},
              "grant": {"task": "5101", "scope": "chat", "until": "31.12.2099",
                        "note": "тест: «да» владельца", "source": "grants.json"},
              "granted_by": "запись владельца в grants.json, выбрана флагом --allow-participants"}


def _post(report_dir: Path, portal, task: str, *extra: str) -> tuple[int, list[str]]:
    lines: list[str] = []
    code = b24_report.main(["post", str(report_dir), "--task", task, *extra],
                           transport_factory=lambda: portal, emit=lines.append)
    return code, lines


class TestPostWithPermission:
    """Запись владельца в grants.json + точный состав по ролям — проходит; иначе — отказ."""

    @pytest.fixture(autouse=True)
    def _owner_grant(self, grants):
        grants(grant_record())

    def test_exact_participants_are_sent_and_logged(self, report_dir):
        portal = FakePortal(shared_task())
        code, lines = _post(report_dir, portal, SHARED_TASK_ID, "--send", *ALLOW)
        assert code == b24_report.EXIT_OK, lines
        assert portal.writes() == ["im.message.add"] + ["im.v2.File.upload"] * 5
        delivery = b24_report.load_manifest(report_dir)["deliveries"][SHARED_TASK_ID]
        [grant] = delivery["permissions"]
        assert {key: grant[key] for key in GRANT_5101} == GRANT_5101
        assert grant["at"]
        assert all(s["status"] == "sent" and s["verified"] for s in delivery["items"].values())
        text = "\n".join(lines)
        assert "ровно 23, 24, 40 (ACCOMPLICES: 24; AUDITORS: 23, 40)" in text
        assert ("по разрешению владельца (запись владельца в grants.json, выбрана флагом "
                "--allow-participants, по 31.12.2099); исполнитель 41") in text
        assert all(s["upload_name"] and s["sha256"] for k, s in delivery["items"].items()
                   if k != "message")

    @pytest.mark.parametrize("task", [
        shared_task(auditors=["23", "40", "55"]),
        shared_task(auditors=["23"]),
        shared_task(accomplices=[], auditors=[]),
        shared_task(status="6"),
        shared_task(realStatus="6"),
        shared_task(status="06"),
        shared_task(responsibleId="24", accomplices=[]),
        shared_task(accomplices=["23"], auditors=["24", "40"]),
    ], ids=["extra", "missing", "owner-only-now", "status6", "real-status6", "status06",
            "responsible-not-owner", "roles-swapped"])
    def test_refusal_writes_nothing(self, report_dir, task, capsys):
        portal = FakePortal(task)
        code, _ = _post(report_dir, portal, SHARED_TASK_ID, "--send", *ALLOW)
        assert code == b24_report.EXIT_REFUSED
        assert portal.writes() == []
        assert b24_report.load_manifest(report_dir)["deliveries"] == {}
        assert "ОТКАЗ" in capsys.readouterr().err

    def test_permission_does_not_apply_to_another_task(self, report_dir, capsys):
        portal = FakePortal(owner_task(id="5102", auditors=["23", "39", "40"]))
        code, _ = _post(report_dir, portal, "5102", "--send", *ALLOW)
        assert code == b24_report.EXIT_REFUSED
        assert portal.writes() == []
        err = capsys.readouterr().err
        assert "№5102: в grants.json нет разрешения владельца" in err

    def test_shared_task_without_flag_is_refused(self, report_dir):
        portal = FakePortal(shared_task())
        code, _ = _post(report_dir, portal, SHARED_TASK_ID, "--send")
        assert code == b24_report.EXIT_REFUSED
        assert portal.writes() == []

    def test_plan_with_permission_makes_no_network(self, report_dir):
        before = (report_dir / b24_report.MANIFEST_FILE).read_bytes()
        lines: list[str] = []
        code = b24_report.main(["post", str(report_dir), "--task", SHARED_TASK_ID, *ALLOW],
                               transport_factory=_no_transport, emit=lines.append)
        assert code == b24_report.EXIT_OK
        text = "\n".join(lines)
        assert "СУХОЙ ПРОГОН" in text
        assert ("исполнитель 41, кроме 41 — ровно 23, 24, 40 с ролями из записи владельца "
                "(grants.json, выбрана флагом --allow-participants") in text
        assert ("разрешение владельца: grants.json, №5101: ACCOMPLICES: 24; AUDITORS: 23, 40, "
                "по 31.12.2099 — тест: «да» владельца") in text
        assert "перед каждой картинкой и сообщением — tasks.task.get" in text
        assert f"--task {SHARED_TASK_ID} --send --allow-participants 23,24,40" in text
        assert (report_dir / b24_report.MANIFEST_FILE).read_bytes() == before

    def test_without_owner_record_flag_permits_nothing(self, report_dir, grants, capsys):
        """Ревью P7/P10: флаг только выбирает запись владельца; нет записи — отказ."""
        grants()
        portal = FakePortal(shared_task())
        code, _ = _post(report_dir, portal, SHARED_TASK_ID, "--send", *ALLOW)
        assert code == b24_report.EXIT_REFUSED
        assert portal.writes() == []
        assert "grants.json нет разрешения владельца" in capsys.readouterr().err
        lines: list[str] = []
        code = b24_report.main(["post", str(report_dir), "--task", SHARED_TASK_ID, *ALLOW],
                               transport_factory=_no_transport, emit=lines.append)
        assert code == b24_report.EXIT_OK
        assert any(line.strip().startswith("ВНИМАНИЕ:") and "код 3" in line for line in lines)

    def test_widened_flag_does_not_widen_the_record(self, report_dir, capsys):
        """Ревью P10: в задачу добавили 55 — «--allow-participants 23,24,40,55» не проходит."""
        portal = FakePortal(shared_task(auditors=["23", "40", "55"]))
        code, _ = _post(report_dir, portal, SHARED_TASK_ID, "--send",
                        "--allow-participants", "23,24,40,55")
        assert code == b24_report.EXIT_REFUSED
        assert portal.writes() == []
        assert "владелец разрешил 23, 24, 40" in capsys.readouterr().err

    def test_record_of_another_task_does_not_apply(self, report_dir, grants, capsys):
        grants(grant_record(task=5103, participants={"AUDITORS": [23, 40]}))
        portal = FakePortal(owner_task(id="1600", auditors=["23", "40"]))
        code, _ = _post(report_dir, portal, "1600", "--send", "--allow-participants", "23,40")
        assert code == b24_report.EXIT_REFUSED
        assert portal.writes() == []
        assert "№1600: в grants.json нет разрешения" in capsys.readouterr().err

    @pytest.mark.parametrize("value", ["41", "23,41,40", "23,x", "23,,40", "", "0"])
    def test_bad_flag_value_is_usage_error(self, report_dir, value, capsys):
        with pytest.raises(SystemExit) as exc:
            b24_report.main(["post", str(report_dir), "--task", SHARED_TASK_ID, "--send",
                             "--allow-participants", value],
                            transport_factory=_no_transport, emit=lambda _l: None)
        assert exc.value.code == b24_report.EXIT_USAGE
        assert "--allow-participants" in capsys.readouterr().err

    def test_bump_with_permission_is_usage_error(self, report_dir, capsys):
        with pytest.raises(SystemExit) as exc:
            b24_report.main(["post", str(report_dir), "--task", SHARED_TASK_ID, "--send",
                             "--bump", *ALLOW],
                            transport_factory=_no_transport, emit=lambda _l: None)
        assert exc.value.code == b24_report.EXIT_USAGE
        assert "описание задачи с другими участниками не правим" in capsys.readouterr().err

    def test_library_send_with_bump_and_permission_is_refused(self, report_dir):
        portal = FakePortal(shared_task())
        with pytest.raises(spec_mod.ReportError, match="--bump"):
            b24_report.send_report(report_dir, SHARED_TASK_ID, portal, bump=True,
                                   allowed_participants=SHARED_ALLOWED, emit=lambda _l: None)
        assert portal.calls == []

    def test_resume_needs_the_permission_again(self, report_dir):
        portal = FakePortal(shared_task())
        portal.fail["im.message.add"] = [BitrixError("ACCESS_ERROR", "нет прав")]
        assert _post(report_dir, portal, SHARED_TASK_ID, "--send", *ALLOW)[0] == \
            b24_report.EXIT_INCOMPLETE
        assert _post(report_dir, portal, SHARED_TASK_ID, "--send")[0] == b24_report.EXIT_REFUSED
        assert _post(report_dir, portal, SHARED_TASK_ID, "--send", *ALLOW)[0] == b24_report.EXIT_OK
        assert len(portal.writes("im.v2.File.upload")) == 5, "картинки не грузятся повторно"
        delivery = b24_report.load_manifest(report_dir)["deliveries"][SHARED_TASK_ID]
        assert len(delivery["permissions"]) == 2, "каждый запуск с разрешением — в журнале"


# Минимальный GIF 1×1 — «скриншот» не в PNG: сборка должна перевести его в PNG.
TINY_GIF = (b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00!\xf9\x04\x01\x00"
            b"\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;")


def _spec_file(tmp_path: Path, figures: list) -> Path:
    path = tmp_path / "spec.json"
    path.write_text(json.dumps({"title": "Проверка", "figures": figures}, ensure_ascii=False),
                    encoding="utf-8")
    return path


@pytest.mark.skipif(not _graphics_available(), reason="нет графического питона")
class TestBuildErrors:
    def test_bad_dot_is_explained_and_nothing_is_left(self, tmp_path):
        spec = _spec_file(tmp_path, [
            {"type": "bar", "title": "Ок", "x": ["a"], "series": [{"name": "s", "values": [1]}]},
            {"type": "graphviz", "title": "Сломанный граф", "dot": "digraph { A -> }"},
        ])
        out = tmp_path / "out"
        with pytest.raises(spec_mod.ReportError, match="Сломанный граф") as exc:
            b24_report.build_report(spec, out)
        assert "graphviz" in str(exc.value)
        assert not out.exists() or list(out.iterdir()) == []
        fixed = _spec_file(tmp_path, [{"type": "graphviz", "title": "Граф", "dot": "digraph {A}"}])
        assert len(b24_report.build_report(fixed, out)["figures"]) == 1

    def test_non_image_screenshot_is_refused(self, tmp_path):
        (tmp_path / "shot.png").write_text("B24_WEBHOOK_BASE=https://x/rest/41/abc/")
        spec = _spec_file(tmp_path, [{"type": "screenshot", "title": "Экран",
                                      "path": "shot.png"}])
        with pytest.raises(spec_mod.ReportError, match="не удалось прочитать картинку"):
            b24_report.build_report(spec, tmp_path / "out")

    def test_non_png_screenshot_is_converted_to_png(self, tmp_path):
        (tmp_path / "shot.gif").write_bytes(TINY_GIF)
        spec = _spec_file(tmp_path, [{"type": "screenshot", "title": "Экран",
                                      "path": "shot.gif"}])
        out = tmp_path / "out"
        manifest = b24_report.build_report(spec, out)
        assert _png_size(out / manifest["figures"][0]["file"]) == (1, 1)


# -- Ревью: проверка заново перед каждым пунктом, подделанный журнал -------------------


class DriftingPortal(FakePortal):
    """После первой записи в чат (текст отчёта уходит первым) задача меняется (ревью P9)."""

    def __init__(self, task, change):
        super().__init__(task)
        self.change = change

    def _im_message_add(self, params):
        result = super()._im_message_add(params)
        self.task = {**self.task, **self.change}
        return result


class TestRecheckDuringSend:
    """Перед каждой картинкой и сообщением — tasks.task.get и та же проверка заново."""

    def test_participant_added_mid_send_stops_it(self, report_dir, grants, capsys):
        grants(grant_record())
        portal = DriftingPortal(shared_task(), {"auditors": ["23", "40", "55"]})
        code, _ = _post(report_dir, portal, SHARED_TASK_ID, "--send", *ALLOW)
        assert code == b24_report.EXIT_REFUSED
        assert portal.writes() == ["im.message.add"], "после смены состава — ни одной записи"
        assert "лишние: 55" in capsys.readouterr().err
        items = b24_report.load_manifest(report_dir)["deliveries"][SHARED_TASK_ID]["items"]
        assert [state["status"] for state in items.values()] == ["sent"]  # только текст
        portal.change, portal.task = {}, shared_task()  # состав вернули
        assert _post(report_dir, portal, SHARED_TASK_ID, "--send", *ALLOW)[0] == \
            b24_report.EXIT_OK
        assert portal.writes() == ["im.message.add"] + ["im.v2.File.upload"] * 5

    @pytest.mark.parametrize("change", [{"auditors": ["23"]}, {"status": "6"},
                                        {"responsibleId": "24"}],
                             ids=["became-foreign", "deferred", "reassigned"])
    def test_owner_task_changed_mid_send_stops_it(self, report_dir, change):
        portal = DriftingPortal(owner_task(), change)
        assert _send(report_dir, portal)[0] == b24_report.EXIT_REFUSED
        assert portal.writes() == ["im.message.add"]

    def test_task_is_read_before_every_item(self, report_dir):
        portal = FakePortal()
        assert _send(report_dir, portal)[0] == b24_report.EXIT_OK
        reads = [method for method, _ in portal.calls if method == "tasks.task.get"]
        assert len(reads) == 1 + 6, "в начале и перед каждой из 5 картинок и сообщением"

    def test_chat_changed_mid_send_stops_it(self, report_dir, capsys):
        portal = DriftingPortal(owner_task(), {"chatId": CHAT_ID + 1})
        assert _send(report_dir, portal)[0] == b24_report.EXIT_ERROR
        assert portal.writes() == ["im.message.add"]
        assert "сменился чат посреди отправки" in capsys.readouterr().err


def _forge_partial(report_dir: Path, task_id: str, **extra) -> dict:
    """manifest с подделанным пунктом «partial» и чужим ID Диска (ревью P8b)."""
    manifest = b24_report.load_manifest(report_dir)
    first = manifest["figures"][0]
    state = {"status": "partial", "disk_file_id": 424242, "error": "подделка", **extra}
    manifest["deliveries"] = {task_id: {"task_id": task_id, "chat_id": CHAT_ID,
                                        "items": {f"figure:{first['id']}": state}}}
    b24_report.save_manifest(report_dir, manifest)
    return first


class TestForgedJournal:
    """ID Диска из manifest прикрепляется только после disk.file.get: имя, размер, папка."""

    @pytest.mark.parametrize("with_keys", [False, True], ids=["bare-id", "with-name-and-sha"])
    @pytest.mark.parametrize("shared", [True, False], ids=["by-grant", "owner-only"])
    def test_foreign_disk_id_is_never_committed(self, report_dir, grants, with_keys, shared):
        grants(grant_record())
        manifest = b24_report.load_manifest(report_dir)
        figure = manifest["figures"][0]
        keys = {"upload_name": figure["upload_name"], "sha256": figure["sha256"]}
        task_id = SHARED_TASK_ID if shared else TASK
        _forge_partial(report_dir, task_id, **(keys if with_keys else {}))
        portal = FakePortal(shared_task() if shared else owner_task())
        portal.add_disk_file(424242, "private-from-disk.xlsx", 4096, folder=777)
        extra = ("--send", *ALLOW) if shared else ("--send",)
        code, lines = _post(report_dir, portal, task_id, *extra)
        assert code == b24_report.EXIT_OK, lines
        assert all(424242 not in m["params"].get("FILE_ID", []) for m in portal.messages)
        assert portal.writes() == ["im.message.add"] + ["im.v2.File.upload"] * 5
        items = b24_report.load_manifest(report_dir)["deliveries"][task_id]["items"]
        state = items[f"figure:{figure['id']}"]
        assert state["status"] == "sent" and state["disk_file_id"] != 424242
        if with_keys:  # журнал «сходится» — ловит проверка на портале
            assert state["resume_refused"]["disk_file_id"] == 424242
            assert "папка '777'" in state["resume_refused"]["reason"]
        else:  # запись не про эту картинку — ID даже не пробуем
            assert "disk.file.get" not in [method for method, _ in portal.calls]

    def test_plan_does_not_promise_foreign_disk_id(self, report_dir):
        _forge_partial(report_dir, TASK)
        lines: list[str] = []
        b24_report.main(["post", str(report_dir), "--task", TASK],
                        transport_factory=_no_transport, emit=lines.append)
        text = "\n".join(lines)
        assert "ID Диска не используется, загрузка заново" in text
        assert "424242), только прикрепить" not in text


class TestSpecNoLongDashes:
    """Спецификация с «—» или «–» в том, что уйдёт в Б24, не собирается."""

    @pytest.mark.parametrize("path, value", [
        (("summary",), "итог — ниже"),
        (("notes", 0), "шаг – далее"),
        (("figures", 0, "title"), "Прогоны — по дням"),
        (("figures", 3, "dot"), 'digraph { a [label="x — y"]; }'),
    ])
    def test_long_dash_anywhere_is_refused(self, path, value):
        spec = spec_mod.load_spec(EXAMPLE)
        target = spec
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = value
        with pytest.raises(spec_mod.ReportError, match="длинных тире"):
            spec_mod.validate_spec(spec, EXAMPLE.parent)

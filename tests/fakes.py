"""Поддельные транспорт и портал для тестов b24_chat / b24_report (без сети)."""
from __future__ import annotations

import base64
import copy
import json
import sys
from pathlib import Path
from typing import Any, Callable, Mapping

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from b24_tasks import BitrixError  # noqa: E402
from b24_transport import WriteUncertain  # noqa: E402

OWNER = "41"
CHAT_ID = 7001
CHAT_FOLDER_ID = 555  # папка чата на Диске (im.disk.folder.get)


def owner_task(**overrides: Any) -> dict[str, Any]:
    """Задача «только 41» в форме ответа tasks.task.get (ключи camelCase)."""
    task = {
        "id": "1234", "title": "Стенд ОКР", "status": "2",
        "responsibleId": OWNER, "createdBy": OWNER, "accomplices": [], "auditors": [],
        "chatId": CHAT_ID, "description": "Цель работ.\nПлан на неделю.",
        "descriptionInBbcode": "Y",
    }
    return {**task, **overrides}


SHARED_TASK_ID = "5101"
SHARED_ALLOWED = "23,24,40"


def shared_task(**overrides: Any) -> dict[str, Any]:
    """Задача с другими участниками, как №5101: исполнитель и постановщик 41,
    соисполнитель 24, наблюдатели 23 и 40."""
    return owner_task(**{"id": SHARED_TASK_ID, "accomplices": ["24"], "auditors": ["23", "40"],
                         **overrides})


def grant_record(**overrides: Any) -> dict[str, Any]:
    """Запись владельца в grants.json для №5101 (состав как у shared_task)."""
    record = {"task": int(SHARED_TASK_ID), "scope": "chat", "until": "2099-12-31",
              "participants": {"ACCOMPLICES": [24], "AUDITORS": [23, 40]},
              "note": "тест: «да» владельца"}
    return {**record, **overrides}


def write_grants(path: Path, *records: Any) -> Path:
    """grants.json с записями (как его ведёт владелец)."""
    Path(path).write_text(json.dumps({"grants": list(records)}, ensure_ascii=False),
                          encoding="utf-8")
    return Path(path)


class NoNetworkTransport:
    """Любой вызов — ошибка: для проверки «сухой прогон без сети»."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def call(self, method: str, params: Mapping[str, Any] | None = None, *,
             write: bool = False) -> Any:
        self.calls.append(method)
        raise AssertionError(f"сухой прогон не должен ходить в сеть: {method}")


class FakeTransport:
    """Ответы по имени метода: значение, исключение, callable(params) или список.

    Список отдаётся по очереди; последний элемент повторяется.
    """

    def __init__(self, responses: Mapping[str, Any] | None = None) -> None:
        self.responses = dict(responses or {})
        self.calls: list[tuple[str, dict[str, Any], bool]] = []

    def call(self, method: str, params: Mapping[str, Any] | None = None, *,
             write: bool = False) -> Any:
        self.calls.append((method, copy.deepcopy(dict(params or {})), write))
        if method not in self.responses:
            raise AssertionError(f"неожиданный вызов {method}")
        response = self.responses[method]
        if isinstance(response, list):
            response = response.pop(0) if len(response) > 1 else response[0]
        if isinstance(response, BaseException):
            raise response
        if callable(response):
            return response(params or {})
        return copy.deepcopy(response)

    def methods(self) -> list[str]:
        return [method for method, _, _ in self.calls]

    def writes(self) -> list[str]:
        return [method for method, _, write in self.calls if write]


class FakePortal:
    """Портал с состоянием чата: запись добавляет сообщения, чтение их отдаёт.

    fail[method] — очередь сбоев на ближайшие вызовы метода:
      * исключение — бросить ДО действия (запись не прошла);
      * "lost"     — действие выполнено, но ответ потерян (WriteUncertain).
    """

    def __init__(self, task: dict[str, Any] | None = None, *, v2: bool = True) -> None:
        self.task = task or owner_task()
        self.v2 = v2
        self.messages: list[dict[str, Any]] = []
        self.files: dict[int, dict[str, Any]] = {}
        self.calls: list[tuple[str, bool]] = []
        self.fail: dict[str, list[Any]] = {}
        self._ids = {"message": 70000, "file": 5000}

    # -- служебное -------------------------------------------------------------
    def _next(self, kind: str) -> int:
        self._ids[kind] += 1
        return self._ids[kind]

    def _post(self, text: str, file_ids: list[int] | None = None) -> int:
        message_id = self._next("message")
        params = {"FILE_ID": list(file_ids)} if file_ids else {}
        self.messages.append({"id": message_id, "chat_id": CHAT_ID, "author_id": 41,
                              "text": text, "params": params})
        return message_id

    def writes(self, method: str | None = None) -> list[str]:
        return [m for m, write in self.calls if write and (method is None or m == method)]

    # -- транспорт -------------------------------------------------------------
    def call(self, method: str, params: Mapping[str, Any] | None = None, *,
             write: bool = False) -> Any:
        self.calls.append((method, write))
        handler: Callable[[Mapping[str, Any]], Any] = getattr(
            self, "_" + method.replace(".", "_"))
        planned = self.fail.get(method) or []
        action = planned.pop(0) if planned else None
        if isinstance(action, BaseException):
            raise action
        result = handler(copy.deepcopy(dict(params or {})))
        if action == "lost":
            raise WriteUncertain(f"{method}: ответ потерян (тест)")
        return result

    def _tasks_task_get(self, params: Mapping[str, Any]) -> Any:
        return {"task": copy.deepcopy(self.task)}

    def _tasks_task_update(self, params: Mapping[str, Any]) -> Any:
        self.task = {**self.task, "description": params["fields"]["DESCRIPTION"]}
        return {"task": copy.deepcopy(self.task)}

    def add_disk_file(self, file_id: int, name: str, size: int, *,
                      folder: int = CHAT_FOLDER_ID, deleted: int = 0) -> None:
        """Файл на Диске портала (для проверки продолжения отката)."""
        self.files[file_id] = {"id": file_id, "chatId": CHAT_ID, "name": name,
                               "_size": size, "_folder": folder, "_deleted": deleted}

    def _im_v2_File_upload(self, params: Mapping[str, Any]) -> Any:
        if not self.v2:
            raise BitrixError("ERROR_METHOD_NOT_FOUND", "Method not found!", 404)
        fields = params["fields"]
        file_id = self._next("file")
        self.add_disk_file(file_id, fields["name"], len(base64.b64decode(fields["content"])))
        message_id = self._post(fields.get("message", ""), [file_id])
        return {"messageId": message_id, "chatId": CHAT_ID, "dialogId": f"chat{CHAT_ID}",
                "file": self._public(file_id)}

    def _public(self, file_id: int) -> dict[str, Any]:
        return {k: v for k, v in self.files[file_id].items() if not k.startswith("_")}

    def _im_disk_folder_get(self, params: Mapping[str, Any]) -> Any:
        return {"ID": CHAT_FOLDER_ID}

    def _disk_folder_uploadFile(self, params: Mapping[str, Any]) -> Any:
        file_id = self._next("file")
        name, content = params["fileContent"]
        self.add_disk_file(file_id, name, len(base64.b64decode(content)),
                           folder=int(params["id"]))
        return {"ID": file_id, "NAME": name}

    def _disk_file_get(self, params: Mapping[str, Any]) -> Any:
        info = self.files.get(int(params["id"]))
        if info is None:
            raise BitrixError("ERROR_NOT_FOUND", "Could not find entity with id", 404)
        return {"ID": str(info["id"]), "NAME": info["name"], "TYPE": "file",
                "PARENT_ID": str(info["_folder"]), "DELETED_TYPE": str(info["_deleted"]),
                "SIZE": str(info["_size"]), "STORAGE_ID": "1"}

    def _im_disk_file_commit(self, params: Mapping[str, Any]) -> Any:
        ids = [int(i) for i in params["FILE_ID"]]
        message_id = self._post(params.get("MESSAGE", ""), ids)
        return {"MESSAGE_ID": message_id, "DISK_ID": ids, "FILES": {}, "FILE_MODELS": {}}

    def _im_message_add(self, params: Mapping[str, Any]) -> Any:
        return self._post(params["MESSAGE"])

    def _im_dialog_messages_get(self, params: Mapping[str, Any]) -> Any:
        newest_first = sorted(self.messages, key=lambda m: m["id"], reverse=True)
        if params.get("LAST_ID"):
            newest_first = [m for m in newest_first if m["id"] < int(params["LAST_ID"])]
        page = newest_first[: int(params.get("LIMIT", 20))]
        used = {i for m in page for i in m["params"].get("FILE_ID", [])}
        files = [self._public(i) for i in sorted(used) if i in self.files]
        return {"chat_id": CHAT_ID, "messages": copy.deepcopy(page), "files": files, "users": []}

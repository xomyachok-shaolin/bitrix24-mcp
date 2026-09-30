#!/usr/bin/env python3
"""Транспорт REST Битрикс24 с JSON-телом и ошибки клиента чата.

Правила (CLAUDE.md и задание владельца):
  * чтение — с повтором и паузой (сеть, 5xx, QUERY_LIMIT_EXCEEDED и т.п.);
  * запись — ровно одна попытка: ответ мог потеряться уже после того, как
    портал всё сделал, и повтор даст дубль; вместо повтора — WriteUncertain;
  * адрес вебхука (https://<портал>/rest/<id>/<токен>/) — секрет: в тексты
    ошибок, логи и repr попадает только с вырезанным токеном.
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import re
import socket
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

from b24_tasks import BitrixError, _normalize_base, redact_webhook

log = logging.getLogger(__name__)

WEBHOOK_ENV = "B24_WEBHOOK_BASE"
DOTENV_PATH = Path(__file__).resolve().with_name(".env")

METHOD_NOT_FOUND_CODES = frozenset(
    {"ERROR_METHOD_NOT_FOUND", "METHOD_NOT_FOUND", "ERROR_REST_METHOD_NOT_FOUND"}
)
# Повторяемые, по https://apidocs.bitrix24.ru/error-codes.html
RETRYABLE_READ_CODES = frozenset(
    {"QUERY_LIMIT_EXCEEDED", "INTERNAL_SERVER_ERROR", "ERROR_UNEXPECTED_ANSWER",
     "OPERATION_TIME_LIMIT"}
)
# После этих кодов запись могла частично выполниться.
UNCERTAIN_WRITE_CODES = frozenset({"INTERNAL_SERVER_ERROR", "ERROR_UNEXPECTED_ANSWER"})

_METHOD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)+$")
_NOT_SENT_REASONS = (ConnectionRefusedError, socket.gaierror)
_UNCERTAIN_ADVICE = ("Запись могла пройти — НЕ повторяйте вслепую: сначала проверьте "
                     "чтением чата/задачи.")


# -- Ошибки ------------------------------------------------------------------


class ChatError(BitrixError):
    """Ошибка клиента чата: код + понятное описание (без токена вебхука).

    Наследует BitrixError, поэтому server._err_dict отдаёт её структурно:
    {"error": {"code", "description", "status"}}.
    """

    code_default = "CHAT_ERROR"

    def __init__(
        self, description: str, *, code: str | None = None, status: int | None = None
    ) -> None:
        super().__init__(code or self.code_default, description, status)


class ConfigError(ChatError):
    code_default = "CONFIG"


class GuardRefusal(ChatError):
    """Правило владельца запрещает запись в эту задачу."""

    code_default = "OWNER_GUARD"


class LimitExceeded(ChatError):
    """Сообщение/вложение/файл не пройдёт ограничения Б24."""

    code_default = "LIMIT"


class TransportError(ChatError):
    """Сеть/HTTP/не-JSON. sent=False — запрос точно не дошёл до портала."""

    code_default = "TRANSPORT"

    def __init__(self, description: str, *, sent: bool = True, status: int | None = None) -> None:
        super().__init__(description, status=status)
        self.sent = sent


class WriteUncertain(TransportError):
    """Запись могла пройти, но ответ потерян: повтор без проверки чтением = дубль."""

    code_default = "WRITE_UNCERTAIN"


class VerificationFailed(ChatError):
    code_default = "NOT_VERIFIED"


class PartialUpload(ChatError):
    """Откатная цепочка: файл уже на Диске чата, но в чат не прикреплён."""

    code_default = "PARTIAL_UPLOAD"

    def __init__(self, description: str, *, disk_file_id: int, uncertain: bool) -> None:
        super().__init__(description)
        self.disk_file_id = disk_file_id
        self.uncertain = uncertain


def is_method_not_found(exc: BaseException) -> bool:
    """Портал не знает метод (ERROR_METHOD_NOT_FOUND и т.п.) — можно откатиться."""
    return isinstance(exc, BitrixError) and not isinstance(exc, ChatError) and (
        exc.code in METHOD_NOT_FOUND_CODES
        or (exc.status == 404 and "method not found" in exc.description.lower()))


# -- Транспорт -------------------------------------------------------------------


class Transport(Protocol):
    def call(
        self, method: str, params: Mapping[str, Any] | None = None, *, write: bool = False
    ) -> Any:
        """Вызвать метод REST и вернуть поле result ответа."""


def _webhook_token(base: str) -> str:
    match = re.search(r"/rest/\d+/([^/]+)", base)
    token = match.group(1) if match else ""
    return token if len(token) >= 6 else ""


def _read_error_body(exc: urllib.error.HTTPError) -> bytes:
    try:
        return exc.read() or b""
    except (OSError, http.client.HTTPException):
        return b""


class JsonTransport:
    """REST Б24 с JSON-телом (как в примерах cURL официальной документации).

    Чтение повторяется при сетевых сбоях и кодах из RETRYABLE_READ_CODES с
    паузой backoff_s·2^n. Запись (write=True) — одна попытка: если ответ
    потерян, бросается WriteUncertain («проверьте чтением, не повторяйте»).
    """

    def __init__(
        self,
        base: str,
        *,
        timeout: float = 120.0,
        read_retries: int = 3,
        backoff_s: float = 1.0,
        opener: Callable[..., Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        try:
            self._base = _normalize_base(base)
        except ValueError:
            raise ConfigError("адрес вебхука пуст") from None
        self._token = _webhook_token(self._base)
        self._timeout = timeout
        self._read_retries = max(0, int(read_retries))
        self._backoff_s = backoff_s
        self._opener = opener
        self._sleep = sleep

    def __repr__(self) -> str:
        return f"JsonTransport(base={self.redact(self._base)!r})"

    def redact(self, text: object) -> str:
        return redact_webhook(text, self._token)

    def call(
        self, method: str, params: Mapping[str, Any] | None = None, *, write: bool = False
    ) -> Any:
        if not _METHOD_RE.match(method or ""):
            raise ChatError(f"недопустимое имя метода: {self.redact(method)!r}", code="BAD_METHOD")
        body = json.dumps(dict(params or {}), ensure_ascii=False).encode("utf-8")
        if write:
            return self._write_once(method, body)
        return self._read_with_retries(method, body)

    def _read_with_retries(self, method: str, body: bytes) -> Any:
        attempts = self._read_retries + 1
        for attempt in range(1, attempts + 1):
            try:
                return self._call_once(method, body)
            except BitrixError as exc:
                retryable = isinstance(exc, TransportError) or exc.code in RETRYABLE_READ_CODES
                if not retryable or attempt == attempts:
                    raise
                delay = self._backoff_s * (2 ** (attempt - 1))
                log.warning("%s: попытка %d/%d не удалась (%s), пауза %.1f с",
                            method, attempt, attempts, exc.code, delay)
                self._sleep(delay)
        raise AssertionError("недостижимо")

    def _write_once(self, method: str, body: bytes) -> Any:
        try:
            return self._call_once(method, body)
        except TransportError as exc:
            if not exc.sent:
                raise
            raise WriteUncertain(f"{method}: ответ на запись потерян ({exc.description}). "
                                 f"{_UNCERTAIN_ADVICE}", status=exc.status) from None
        except BitrixError as exc:
            if exc.code in UNCERTAIN_WRITE_CODES:
                raise WriteUncertain(f"{method}: портал ответил {exc.code}. {_UNCERTAIN_ADVICE}",
                                     status=exc.status) from None
            raise

    def _call_once(self, method: str, body: bytes) -> Any:
        try:
            request = urllib.request.Request(
                f"{self._base}/{method}", data=body, method="POST",
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
        except ValueError as exc:
            raise ConfigError(f"некорректный адрес вебхука: {self.redact(exc)}") from None
        opener = self._opener or urllib.request.urlopen
        try:
            with opener(request, timeout=self._timeout) as response:
                status = int(getattr(response, "status", 200) or 200)
                raw = response.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, _read_error_body(exc)
        except (OSError, http.client.HTTPException, ValueError) as exc:
            reason = getattr(exc, "reason", exc)
            sent = not isinstance(reason, _NOT_SENT_REASONS)
            raise TransportError(f"{method}: сбой сети: {self.redact(exc)}", sent=sent) from None
        return self._parse(method, status, raw)

    def _parse(self, method: str, status: int, raw: bytes) -> Any:
        text = raw.decode("utf-8", errors="replace")
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            raise TransportError(f"{method}: ответ не JSON (HTTP {status}): "
                                 f"{self.redact(text[:200])!r}", status=status) from None
        if not isinstance(parsed, dict):
            raise TransportError(f"{method}: неожиданный ответ (HTTP {status})", status=status)
        if parsed.get("error"):
            description = self.redact(parsed.get("error_description") or "")
            raise BitrixError(str(parsed["error"]), f"{method}: {description}", status)
        if status >= 400:
            raise TransportError(f"{method}: HTTP {status} без кода ошибки", status=status)
        return parsed.get("result")


# -- Адрес вебхука ------------------------------------------------------------


def read_dotenv(path: Path) -> dict[str, str]:
    """Прочитать .env без изменения os.environ и без вывода значений."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return {}
    values: dict[str, str] = {}
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        if key:
            values[key] = value.strip().strip('"').strip("'")
    return values


def webhook_base_from_env(
    environ: Mapping[str, str] | None = None, dotenv_path: Path | None = DOTENV_PATH
) -> str:
    """Адрес вебхука: из окружения B24_WEBHOOK_BASE, иначе из .env. Значение не печатается."""
    env = os.environ if environ is None else environ
    raw = (env.get(WEBHOOK_ENV) or "").strip()
    if not raw and dotenv_path is not None:
        raw = read_dotenv(dotenv_path).get(WEBHOOK_ENV, "").strip()
    if not raw:
        raise ConfigError(f"{WEBHOOK_ENV} не задан: ни в окружении, ни в .env")
    if not raw.startswith(("https://", "http://")) or "/rest/" not in raw:
        raise ConfigError(f"{WEBHOOK_ENV} не похож на входящий вебхук "
                          "(https://<портал>/rest/<id>/<токен>/); значение не показываю")
    return _normalize_base(raw)


def transport_from_env(**kwargs: Any) -> JsonTransport:
    return JsonTransport(webhook_base_from_env(), **kwargs)

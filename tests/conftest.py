"""Общая страховка тестов: ни одного сетевого соединения из процесса pytest.

К порталу Б24 тесты не ходят: всё проверяется на поддельном транспорте.
Если код по ошибке полезет в сеть, тест упадёт на connect(), а не отправит
запрос по настоящему вебхуку.
"""
from __future__ import annotations

import socket
import sys
from pathlib import Path
from typing import Any, Callable

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import b24_guard  # noqa: E402
from tests.fakes import write_grants  # noqa: E402

_NETWORK_FAMILIES = {socket.AF_INET, socket.AF_INET6}


@pytest.fixture(autouse=True)
def _grants_file(tmp_path_factory: pytest.TempPathFactory,
                 monkeypatch: pytest.MonkeyPatch) -> Path:
    """Настоящий grants.json владельца тесты не читают: у каждого теста свой, пустой."""
    path = tmp_path_factory.mktemp("grants") / "grants.json"
    monkeypatch.setattr(b24_guard, "GRANTS_FILE", path)
    return path


@pytest.fixture
def grants(_grants_file: Path) -> Callable[..., Path]:
    """grants(запись, …) — записать разрешения владельца в grants.json этого теста."""
    def write(*records: Any) -> Path:
        return write_grants(_grants_file, *records)
    return write


@pytest.fixture(autouse=True)
def _no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def guarded(real):
        def connect(self, address, *args, **kwargs):
            if self.family in _NETWORK_FAMILIES:
                raise AssertionError(f"сеть в тестах запрещена: connect({address!r})")
            return real(self, address, *args, **kwargs)
        return connect

    monkeypatch.setattr(socket.socket, "connect", guarded(real_connect))
    monkeypatch.setattr(socket.socket, "connect_ex", guarded(real_connect_ex))

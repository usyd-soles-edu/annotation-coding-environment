"""Regression checks for the packaged server and Windows bootstrap lifecycle."""

import asyncio
import importlib
import json
import sys
import socket
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from ace.app import _remove_runtime_file_for_current_runtime
from ace.services.browser_runtime import BrowserRuntimeConfig


@pytest.fixture
def smoke(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    return importlib.import_module("smoke_packaged_server")


@pytest.fixture
def clock(smoke, monkeypatch):
    now = 0.0

    def sleep(seconds):
        nonlocal now
        now += seconds

    timer = SimpleNamespace(monotonic=lambda: now, sleep=sleep)
    monkeypatch.setattr(smoke, "time", timer)
    monkeypatch.setattr(smoke, "sys", SimpleNamespace(platform="win32"))
    return timer


def test_windows_probe_tracks_original_handle_until_cleanup(smoke, clock, monkeypatch):
    kernel = Mock()
    kernel.OpenProcess.return_value = 101
    kernel.WaitForSingleObject.side_effect = [0x102, 0, 0]
    monkeypatch.setattr(smoke.ctypes, "WinDLL", lambda *a, **kw: kernel, raising=False)
    with ExitStack() as resources:
        alive = smoke.process_probe(42, resources)
        assert alive()
        kernel.OpenProcess.return_value = 202  # The PID could now identify a new process.
        assert not alive()
        assert not alive()
        kernel.OpenProcess.assert_called_once_with(0x00100000, False, 42)
        kernel.WaitForSingleObject.assert_called_with(101, 0)
        kernel.CloseHandle.assert_not_called()
    kernel.CloseHandle.assert_called_once_with(101)


def test_windows_bootstrap_can_exit_after_server(smoke, clock, tmp_path, monkeypatch):
    monkeypatch.setattr(smoke, "listener_closed", lambda port: True)
    smoke.wait_for_shutdown(tmp_path / "runtime.json", 1234, lambda: clock.monotonic() < 18)
    assert 18 <= clock.monotonic() < 19


@pytest.mark.parametrize("metadata,listener,alive,reason,limit", [
    (True, False, True, "runtime metadata still present", 15),
    (False, True, True, "listener closure unconfirmed", 15),
    (False, False, True, "packaged process still running", 30),
    (True, False, False, "runtime metadata still present", 15),
    (False, True, False, "listener closure unconfirmed", 15),
])
def test_shutdown_requirements_are_independent(
    smoke, clock, tmp_path, monkeypatch, metadata, listener, alive, reason, limit
):
    path = tmp_path / "runtime.json"
    if metadata:
        path.write_text('{"token":"private"}', encoding="utf-8")
    monkeypatch.setattr(smoke, "listener_closed", lambda port: not listener)
    with pytest.raises(RuntimeError, match=reason) as exc:
        smoke.wait_for_shutdown(path, 1234, lambda: alive)
    assert limit <= clock.monotonic() < limit + 1
    assert "private" not in str(exc.value)
    assert str(tmp_path) not in str(exc.value)


def test_no_bootstrap_extension_on_macos(smoke, clock, tmp_path, monkeypatch):
    monkeypatch.setattr(smoke.sys, "platform", "darwin")
    monkeypatch.setattr(smoke, "listener_closed", lambda port: True)
    with pytest.raises(RuntimeError, match="process still running"):
        smoke.wait_for_shutdown(tmp_path / "runtime.json", 1234, lambda: clock.monotonic() < 18)
    assert 15 <= clock.monotonic() < 16


def test_shutdown_rechecks_server_after_bootstrap_exit(smoke, clock, tmp_path, monkeypatch):
    monkeypatch.setattr(smoke, "listener_closed", lambda port: clock.monotonic() < 17)
    with pytest.raises(RuntimeError, match="listener closure unconfirmed"):
        smoke.wait_for_shutdown(tmp_path / "runtime.json", 1234, lambda: clock.monotonic() < 18)


def test_silent_listener_is_still_open(smoke):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        listener.listen()
        assert not smoke.listener_closed(port)
    assert smoke.listener_closed(port)


def test_connect_timeout_is_not_proof_of_shutdown(smoke, monkeypatch):
    def timeout(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(socket, "create_connection", timeout)
    assert not smoke.listener_closed(1234)


@pytest.mark.parametrize("operation,code", [("read_text", 32), ("unlink", 5), ("unlink", 32), ("unlink", 33)])
def test_runtime_cleanup_recovers_from_windows_lock(tmp_path, monkeypatch, operation, code):
    path = tmp_path / "runtime.json"
    path.write_text('{"token":"current"}', encoding="utf-8")
    config = BrowserRuntimeConfig(enabled=True, token="current", runtime_file=path)
    original = getattr(type(path), operation)
    calls = []

    def locked_once(self, *args, **kwargs):
        if self == path:
            calls.append(operation)
            if len(calls) == 1:
                error = PermissionError("locked")
                error.winerror = code
                raise error
        return original(self, *args, **kwargs)

    monkeypatch.setattr(type(path), operation, locked_once)
    asyncio.run(_remove_runtime_file_for_current_runtime(config))
    assert len(calls) == 2
    assert not path.exists()


def test_runtime_cleanup_rechecks_owner_after_windows_lock(tmp_path, monkeypatch):
    path = tmp_path / "runtime.json"
    path.write_text('{"token":"current"}', encoding="utf-8")
    config = BrowserRuntimeConfig(enabled=True, token="current", runtime_file=path)
    original = type(path).unlink

    def replaced(self, *args, **kwargs):
        if self == path and json.loads(path.read_text(encoding="utf-8"))["token"] == "current":
            path.write_text('{"token":"new"}', encoding="utf-8")
            error = PermissionError("locked")
            error.winerror = 32
            raise error
        return original(self, *args, **kwargs)

    monkeypatch.setattr(type(path), "unlink", replaced)
    asyncio.run(_remove_runtime_file_for_current_runtime(config))
    assert json.loads(path.read_text(encoding="utf-8")) == {"token": "new"}


@pytest.mark.parametrize("code,attempts", [(32, 6), (None, 1)])
def test_runtime_cleanup_reports_persistent_errors(tmp_path, code, attempts):
    path = tmp_path / "runtime.json"
    path.write_text('{"token":"current"}', encoding="utf-8")
    config = BrowserRuntimeConfig(enabled=True, token="current", runtime_file=path)
    error = PermissionError("locked")
    error.winerror = code
    with patch.object(type(path), "unlink", side_effect=error) as unlink, patch("ace.app.asyncio.sleep"):
        with pytest.raises(PermissionError, match="locked"):
            asyncio.run(_remove_runtime_file_for_current_runtime(config))
    assert unlink.call_count == attempts
    assert path.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows denies deletion while a reader is open")
def test_windows_shutdown_waits_for_open_reader(tmp_path):
    path = tmp_path / "runtime.json"
    path.write_text('{"token":"current"}', encoding="utf-8")
    config = BrowserRuntimeConfig(enabled=True, token="current", runtime_file=path)

    async def close_with_reader():
        with path.open(encoding="utf-8"):
            cleanup = asyncio.create_task(_remove_runtime_file_for_current_runtime(config))
            await asyncio.sleep(0)  # Let the first unlink encounter the open handle.
            assert path.exists()
            assert not cleanup.done()
        await cleanup

    asyncio.run(close_with_reader())
    assert not path.exists()

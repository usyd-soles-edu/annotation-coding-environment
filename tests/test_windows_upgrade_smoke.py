"""Upgrade diagnostics retain failures and do not require a new installer."""

import importlib
import io
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def upgrade(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    return importlib.import_module("smoke_windows_upgrade")


@pytest.mark.slow
def test_failed_child_reports_bounded_redacted_output(upgrade, tmp_path, monkeypatch):
    token = "private-test-launcher-token"
    real_popen = subprocess.Popen
    children = []
    logs = []
    script = (
        "import sys; "
        "sys.stdout.write('x' * (4 * 1024 * 1024)); sys.stdout.flush(); "
        f"sys.stderr.write('startup failed {token} END'); sys.stderr.flush(); "
        "sys.exit(7)"
    )

    def synthetic_child(_command, **kwargs):
        logs.append(kwargs["stdout"])
        process = real_popen([sys.executable, "-c", script], **kwargs)
        children.append(process)
        return process

    monkeypatch.setattr(upgrade.subprocess, "Popen", synthetic_child)
    monkeypatch.setattr(upgrade, "free_port", lambda: 65432)
    monkeypatch.setattr(upgrade.secrets, "token_urlsafe", lambda _: token)

    def not_ready(_server):
        raise RuntimeError("Not ready")

    monkeypatch.setattr(upgrade, "assert_alive", not_ready)
    try:
        with pytest.raises(RuntimeError) as failure:
            upgrade.start_server(tmp_path / "synthetic.exe", tmp_path, label="previous")
        message = str(failure.value)
        assert "previous packaged server failed during readiness" in message
        assert "7 (0x00000007)" in message
        assert "startup failed [redacted] END" in message
        assert token not in message
        assert len(message) <= upgrade.OUTPUT_TAIL_BYTES + 500
        assert children[0].poll() == 7
        assert logs[0].closed
    finally:
        for process in children:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


def test_windows_exit_status_and_empty_output(upgrade):
    message = upgrade.startup_failure(
        "previous", "readiness", 0.5, -1073741515,
        RuntimeError("Exited"), io.BytesIO(), "test-token",
    )
    assert "-1073741515 (0xC0000135)" in message
    assert "after 0.50s" in message
    assert "no output captured" in message


def test_spawn_failure_closes_output(upgrade, tmp_path, monkeypatch):
    logs = []

    def cannot_spawn(_command, **kwargs):
        logs.append(kwargs["stdout"])
        raise OSError("Cannot launch")

    monkeypatch.setattr(upgrade.subprocess, "Popen", cannot_spawn)
    monkeypatch.setattr(upgrade, "free_port", lambda: 65432)
    with pytest.raises(OSError, match="Cannot launch"):
        upgrade.start_server(tmp_path / "missing.exe", tmp_path, label="previous")
    assert logs[0].closed


@pytest.mark.parametrize("previous_only", [True, False])
def test_previous_preflight_and_full_upgrade_keep_their_checks(
    upgrade, tmp_path, monkeypatch, previous_only,
):
    monkeypatch.setattr(upgrade, "sys", SimpleNamespace(platform="win32"))
    previous = SimpleNamespace(process=SimpleNamespace(pid=1), port=1)
    current = SimpleNamespace(process=SimpleNamespace(pid=2), port=2)
    events = []
    monkeypatch.setattr(upgrade, "stage_previous_msi", lambda *args: tmp_path / "old.exe")

    def stage_current(_directory):
        assert not previous_only, "Preflight must not need a current installer"
        events.append("stage-current")
        return tmp_path / "launcher.exe", tmp_path / "new.exe"

    def start(_binary, _directory, *, label):
        events.append("start-" + label)
        return previous if label == "previous" else current

    monkeypatch.setattr(upgrade, "stage_package", stage_current)
    monkeypatch.setattr(upgrade, "start_server", start)
    monkeypatch.setattr(upgrade, "assert_alive", lambda server: events.append(("alive", server.port)))
    monkeypatch.setattr(upgrade, "stop_server", lambda server: events.append(("stop", server.port)))
    upgrade.smoke(tmp_path / "previous.msi", previous_only=previous_only)
    if previous_only:
        assert events == ["start-previous", ("stop", 1)]
    else:
        assert events == ["stage-current", "start-previous", "start-current",
                          ("alive", 1), ("alive", 2), ("stop", 2), ("stop", 1)]


def test_previous_preflight_does_not_hide_failure(upgrade, tmp_path, monkeypatch):
    monkeypatch.setattr(upgrade, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(upgrade, "stage_previous_msi", lambda *args: tmp_path / "old.exe")

    def failed_start(*args, **kwargs):
        raise RuntimeError("Previous package failed")

    monkeypatch.setattr(upgrade, "start_server", failed_start)
    with pytest.raises(RuntimeError, match="Previous package failed"):
        upgrade.smoke(tmp_path / "previous.msi", previous_only=True)


def test_shutdown_failure_still_closes_capture(upgrade, monkeypatch):
    output = io.BytesIO()
    process = SimpleNamespace(wait=lambda **kwargs: None)
    server = SimpleNamespace(process=process, opener=None, port=123, output=output)
    monkeypatch.setattr(upgrade, "request_json", lambda *a, **kw: None)
    monkeypatch.setattr(upgrade, "port_closed", lambda _: False)
    moments = iter([0, 20])
    monkeypatch.setattr(upgrade.time, "monotonic", lambda: next(moments))
    with pytest.raises(RuntimeError, match="listener remained open"):
        upgrade.stop_server(server)
    assert output.closed

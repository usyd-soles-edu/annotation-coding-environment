#!/usr/bin/env python3
"""Exercise the freshly packaged launcher and bundled server before upload.

Run after ``build_launcher_package.py`` on macOS or Windows. The child is run
without PYTHONPATH or a server-binary override so missing bundled Python,
templates, or static files fail this check. All project/runtime files are
created in a temporary directory and the runtime is shut down afterward.
"""

from __future__ import annotations

import http.cookiejar
import ctypes
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import HTTPCookieProcessor, Request, build_opener, urlopen

from ace.db.connection import create_project


ROOT = Path(__file__).resolve().parents[1]
RELEASE_DIR = ROOT / "desktop" / "launcher" / "target" / "release"


def stage_package(directory: Path) -> tuple[Path, Path]:
    """Copy/extract the distributable away from checkout fallback paths."""
    if sys.platform == "darwin":
        source = RELEASE_DIR / "ACE.app"
        if not source.is_dir():
            raise RuntimeError(f"Packaged application was not found at {source}")
        package = directory / "ACE.app"
        shutil.copytree(source, package)
        launcher = package / "Contents" / "MacOS" / "ace-launcher"
        sidecars = list((package / "Contents" / "Resources").glob(
            "ace-server-*.dist/ace-server-*"
        ))
    elif sys.platform.startswith("win"):
        installers = list(RELEASE_DIR.glob("*.msi"))
        if len(installers) != 1:
            raise RuntimeError("Expected exactly one packaged Windows MSI")
        package = directory / "extracted-msi"
        package.mkdir()
        subprocess.run(
            ["msiexec.exe", "/a", str(installers[0]), "/qn", f"TARGETDIR={package}"],
            check=True,
            timeout=180,
        )
        launchers = list(package.rglob("ace-launcher.exe"))
        sidecars = list(package.rglob("ace-server-*-windows-msvc.exe"))
        if len(launchers) != 1:
            raise RuntimeError("Extracted MSI has no unique ACE launcher")
        launcher = launchers[0]
    else:
        raise RuntimeError("Packaged smoke is supported on macOS and Windows")
    if not launcher.is_file() or len(sidecars) != 1 or not sidecars[0].is_file():
        raise RuntimeError("Packaged launcher or bundled server payload is missing")
    return launcher, sidecars[0]


def request_json(opener, url: str, *, data: dict | None = None) -> dict:
    body = urlencode(data).encode("utf-8") if data is not None else None
    request = Request(url, data=body)
    with opener.open(request, timeout=5) as response:
        return json.load(response)


def listener_closed(port: int) -> bool:
    # A stalled HTTP response is not evidence that the listener has gone.
    # Windows may take a couple of seconds to report connection refused.
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=3):
            return False
    except ConnectionRefusedError:
        return True
    except OSError:
        return False


def process_probe(pid: int, resources: ExitStack) -> Callable[[], bool]:
    """Keep the Windows bootstrap handle across quit, even if its PID is reused."""
    if not sys.platform.startswith("win"):
        def alive() -> bool:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            except PermissionError:
                pass
            return True

        return alive

    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_process = kernel32.OpenProcess
    open_process.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_process.restype = wintypes.HANDLE
    wait = kernel32.WaitForSingleObject
    wait.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    wait.restype = wintypes.DWORD
    close = kernel32.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    handle = open_process(0x00100000, False, pid)  # SYNCHRONIZE
    if not handle:
        error = ctypes.get_last_error()
        if error == 87:  # ERROR_INVALID_PARAMETER: process has exited.
            return lambda: False
        raise OSError(error, "Could not inspect packaged server process")
    resources.callback(close, handle)

    def running() -> bool:
        state = wait(handle, 0)
        if state == 0x102:  # WAIT_TIMEOUT
            return True
        if state == 0:  # WAIT_OBJECT_0
            return False
        raise OSError(ctypes.get_last_error(), "Could not wait for packaged server process")

    return running


def runtime_and_process_stopped(runtime_file: Path, port: int, alive: Callable[[], bool]) -> bool:
    return not runtime_file.exists() and not alive() and listener_closed(port)


def wait_for_shutdown(runtime_file: Path, port: int, alive: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if runtime_and_process_stopped(runtime_file, port, alive):
            return
        time.sleep(0.1)

    # The Windows launcher records Nuitka's bootstrap PID. It still has to
    # remove its extracted files after the Python server exits. Allow that
    # phase separately, only once both server checks have passed.
    if (
        sys.platform.startswith("win")
        and alive()
        and not runtime_file.exists()
        and listener_closed(port)
    ):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and alive():
            time.sleep(0.1)

    pending = []
    if runtime_file.exists():
        pending.append("runtime metadata still present")
    if not listener_closed(port):
        pending.append("listener closure unconfirmed")
    if alive():
        pending.append("packaged process still running")
    if pending:
        raise RuntimeError("Bundled runtime did not shut down cleanly: " + ", ".join(pending))


def smoke_failed_startup(sidecar: Path, directory: Path, child_env: dict[str, str]) -> None:
    """A shipped server must leave a bounded report and no running process."""
    report_path = directory / "failed-startup.json"
    runtime_file = directory / "failed-runtime.json"
    report_path.write_text("{}", encoding="utf-8")
    test_token = "private-packaged-smoke-token"
    failed = subprocess.Popen(
        [
            str(sidecar), "--port", "65536", "--launcher-token", test_token,
            "--runtime-file", str(runtime_file),
            "--startup-report", str(report_path),
        ],
        cwd=directory,
        env=child_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        failed.wait(timeout=60)
    finally:
        if failed.poll() is None:
            if sys.platform.startswith("win"):
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(failed.pid)],
                    capture_output=True, timeout=10, check=False,
                )
            else:
                failed.kill()
            failed.wait(timeout=10)

    with ExitStack() as resources:
        still_running = process_probe(failed.pid, resources)()
    if failed.returncode == 0 or still_running or runtime_file.exists():
        raise RuntimeError("Packaged server did not clean up after failed startup")
    report_text = report_path.read_text(encoding="utf-8")
    report = json.loads(report_text)
    if report != {"stage": "serve", "reason": "unexpected_error"}:
        raise RuntimeError(f"Packaged startup report was not bounded: {report!r}")
    if test_token in report_text or str(runtime_file) in report_text:
        raise RuntimeError("Packaged startup report retained launch credentials or paths")


def smoke() -> None:
    with tempfile.TemporaryDirectory(prefix="ace-packaged-smoke-") as directory, ExitStack() as resources:
        temp = Path(directory)
        launcher, sidecar = stage_package(temp)
        project = temp / "smoke.ace"
        create_project(project, "Packaged smoke").close()
        runtime_file = temp / "runtime.json"

        child_env = os.environ.copy()
        for key in ("PYTHONPATH", "PYTHONHOME", "ACE_TEST_SERVER_BINARY", "ACE_LAUNCHER_TOKEN", "ACE_RUNTIME_FILE"):
            child_env.pop(key, None)
        child_env.update({
            "ACE_TEST_RUNTIME_FILE": str(runtime_file),
            "ACE_TEST_SUPPRESS_BROWSER": "1",
            "ACE_TEST_IDLE_TIMEOUT": "60",
        })

        picker_check = subprocess.run(
            [str(sidecar), "--check-native-picker"],
            cwd=temp,
            env=child_env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        if picker_check.returncode != 0:
            raise RuntimeError(
                "Packaged server cannot load native picker runtime: "
                f"{picker_check.stderr.strip()}"
            )

        smoke_failed_startup(sidecar, temp, child_env)

        port: int | None = None
        pid: int | None = None
        alive = None
        opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        try:
            # A onefile descendant can inherit PIPE handles on Windows.
            # File-backed output lets us wait for the launcher itself, while
            # polling retains the bootloader PID if metadata later disappears.
            with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as output:
                with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as errors:
                    launched = subprocess.Popen(
                        [str(launcher), str(project)],
                        cwd=temp,
                        env=child_env,
                        stdout=output,
                        stderr=errors,
                    )
                    deadline = time.monotonic() + 90
                    while launched.poll() is None:
                        if runtime_file.is_file():
                            try:
                                observed = json.loads(runtime_file.read_text(encoding="utf-8"))
                                pid, port = int(observed["pid"]), int(observed["port"])
                            except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
                                pass
                        if time.monotonic() >= deadline:
                            launched.kill()
                            launched.wait(timeout=10)
                            raise RuntimeError("Packaged launcher timed out during startup")
                        time.sleep(0.05)
                    output.seek(0)
                    launch_stdout = output.read()
            if launched.returncode != 0:
                raise RuntimeError("Packaged launcher failed to start its bundled server")
            if not runtime_file.is_file():
                raise RuntimeError("Packaged launcher did not write runtime metadata")
            runtime = json.loads(runtime_file.read_text(encoding="utf-8"))
            pid = int(runtime["pid"])
            port = int(runtime["port"])
            token = str(runtime["token"])
            alive = process_probe(pid, resources)

            lines = launch_stdout.strip().splitlines()
            launch_url = lines[-1] if lines else ""
            parsed = urlparse(launch_url)
            query = parse_qs(parsed.query)
            if (
                parsed.scheme != "http"
                or parsed.hostname != "127.0.0.1"
                or parsed.port != port
                or parsed.path != "/launch"
                or query.get("token") != [token]
                or query.get("open") != [str(project)]
            ):
                raise RuntimeError("Packaged launcher returned an invalid launch URL")

            status_request = Request(
                f"http://127.0.0.1:{port}/api/runtime/status",
                headers={"X-ACE-Launcher-Token": token},
            )
            with urlopen(status_request, timeout=5) as response:
                status = json.load(response)
            if status.get("enabled") is not True or status.get("authenticated") is not True:
                raise RuntimeError("Bundled server did not authenticate its launcher")

            with opener.open(launch_url, timeout=10) as response:
                page = response.read().decode("utf-8")
                final_path = urlparse(response.geturl()).path
            if final_path != "/import" or "Choose your source data" not in page:
                raise RuntimeError("Bundled import template did not render for an opened project")

            base = f"http://127.0.0.1:{port}"
            for asset, marker in (
                ("/static/css/ace.css", "--ace-bg"),
                ("/static/js/bridge.js", "use strict"),
                ("/static/js/codebook_headless_tree.js", "AceHeadlessTreePreview"),
            ):
                with opener.open(base + asset, timeout=5) as response:
                    content = response.read().decode("utf-8")
                if marker not in content:
                    raise RuntimeError(f"Bundled asset failed its smoke check: {asset}")

            for asset in (
                "/static/js/Sortable.min.js",
                "/static/js/fuzzysort.min.js",
                "/static/js/codebook_headless_tree_source.js",
            ):
                try:
                    with opener.open(base + asset, timeout=5):
                        raise RuntimeError(f"Unexpected script in packaged server: {asset}")
                except HTTPError as exc:
                    exc.close()
                    if exc.code != 404:
                        raise

            heartbeat = request_json(
                opener, base + "/api/runtime/heartbeat", data={"tab_id": "packaged-smoke"}
            )
            if heartbeat.get("active_tabs") != 1:
                raise RuntimeError("Bundled runtime heartbeat did not register")
            disconnect = request_json(
                opener, base + "/api/runtime/disconnect", data={"tab_id": "packaged-smoke"}
            )
            if disconnect.get("active_tabs") != 0:
                raise RuntimeError("Bundled runtime disconnect did not unregister")
            request_json(opener, base + "/api/runtime/quit", data={})

            wait_for_shutdown(runtime_file, port, alive)
            # All three checks passed. Do not probe or signal a recycled PID.
            pid = None
            alive = None

            # A missing packaged payload must fail even if this checkout has
            # a development sidecar in desktop/launcher/resources.
            held_sidecar = temp / "held-sidecar"
            sidecar.rename(held_sidecar)
            missing_payload = subprocess.run(
                [str(launcher), str(project)],
                cwd=temp,
                env=child_env,
                capture_output=True,
                text=True,
                timeout=20,
            )
            if missing_payload.returncode == 0 or runtime_file.exists():
                raise RuntimeError("Launcher found a server outside the staged package")
        finally:
            # A failed or timed-out launcher may already have spawned the
            # server before this function read its runtime metadata.
            if alive is None and runtime_file.is_file():
                try:
                    remaining = json.loads(runtime_file.read_text(encoding="utf-8"))
                    pid = int(remaining["pid"])
                    port = int(remaining["port"])
                except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
                    pass
            if pid is not None and alive is None:
                alive = process_probe(pid, resources)
            if pid is not None and port is not None and alive is not None and alive():
                if sys.platform.startswith("win"):
                    subprocess.run(
                        ["taskkill", "/T", "/F", "/PID", str(pid)],
                        capture_output=True, timeout=10, check=False,
                    )
                else:
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass
                runtime_file.unlink(missing_ok=True)
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and not runtime_and_process_stopped(runtime_file, port, alive):
                    time.sleep(0.1)
            runtime_file.unlink(missing_ok=True)


if __name__ == "__main__":
    smoke()
    print("Packaged launcher and bundled server smoke passed")

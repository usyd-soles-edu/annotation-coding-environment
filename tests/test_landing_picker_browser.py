"""The landing page reports picker failures without treating Cancel as an error."""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import urlopen

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.slow
@pytest.mark.parametrize("engine", ["chromium", "firefox", "webkit"])
def test_open_project_picker_failure_and_cancel(engine):
    sync_api = pytest.importorskip("playwright.sync_api")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    for key in ("ACE_LAUNCHER_TOKEN", "ACE_RUNTIME_FILE", "ACE_IDLE_TIMEOUT_SECONDS"):
        env.pop(key, None)
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "ace.app:create_app", "--factory",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 8
        while True:
            try:
                with urlopen(base + "/", timeout=0.5):
                    break
            except OSError:
                if server.poll() is not None or time.monotonic() >= deadline:
                    pytest.fail("ACE test server did not start")
                time.sleep(0.05)

        with sync_api.sync_playwright() as playwright:
            try:
                browser = getattr(playwright, engine).launch()
            except sync_api.Error as exc:
                if "Executable doesn't exist" in str(exc):
                    pytest.skip(f"Playwright {engine} is not installed")
                raise
            try:
                page = browser.new_page()
                page.goto(base + "/")
                page.set_viewport_size({"width": 320, "height": 568})
                assert page.evaluate(
                    "document.documentElement.scrollWidth <= window.innerWidth"
                )
                assert page.locator("#new-project-link").is_visible()
                assert page.locator("#open-existing-btn").is_visible()
                picker = "**/api/native/pick-file"
                page.route(picker, lambda route: route.fulfill(status=503, json={"path": ""}))
                page.locator("#open-existing-btn").click()
                message = page.locator("#ace-home-message")
                page.wait_for_function(
                    "document.querySelector('#ace-home-message')?.textContent === "
                    "'Could not open the file picker. Try again.'"
                )
                assert message.get_attribute("data-kind") == "err"
                page.wait_for_function("!document.querySelector('#open-existing-btn').disabled")

                page.unroute(picker)
                page.route(picker, lambda route: route.fulfill(json={"path": ""}))
                page.locator("#open-existing-btn").click()
                page.wait_for_function("!document.querySelector('#open-existing-btn').disabled")
                assert message.text_content() == ""
                assert page.url == base + "/"

                page.unroute(picker)
                page.route(picker, lambda route: route.fulfill(json={"path": "/tmp/test.ace"}))
                pending = []
                page.route("**/api/project/open", lambda route: pending.append(route))
                with page.expect_request("**/api/project/open"):
                    page.locator("#open-existing-btn").click()
                assert page.locator("#open-existing-btn").is_disabled()
                pending[0].fulfill(status=200, body="")
                page.wait_for_function("!document.querySelector('#open-existing-btn').disabled")

                for end_event in ("blur", "dragend", "dragleave"):
                    page.evaluate("""() => {
                        const dt = new DataTransfer();
                        dt.items.add(new File(["test"], "example.ace"));
                        const enter = () => window.dispatchEvent(new DragEvent(
                            "dragenter", {dataTransfer: dt, clientX: 40, clientY: 40}
                        ));
                        enter();
                        enter();
                    }""")
                    assert page.locator("#ace-drop-overlay").is_visible()
                    page.evaluate("end => window.dispatchEvent(new DragEvent(end))", end_event)
                    assert page.locator("#ace-drop-overlay").is_hidden()

                def dispatch_drop(name, header_bytes):
                    page.evaluate(
                        """([name, bytes]) => {
                          const dt = new DataTransfer();
                          const file = new File([new Uint8Array(bytes)], name);
                          dt.items.add(file);
                          window.dispatchEvent(new DragEvent('drop', {
                            bubbles: true, cancelable: true, dataTransfer: dt,
                          }));
                        }""",
                        [name, list(header_bytes)],
                    )

                dispatch_drop("notes.txt", b"hello world")
                page.wait_for_function(
                    "document.querySelector('#ace-home-message')?.textContent?.includes('valid .ace')"
                )
                assert message.get_attribute("data-kind") == "err"

                ace_header = bytearray(72)
                ace_header[0:16] = b"SQLite format 3\x00"
                ace_header[68:72] = (0x41434500).to_bytes(4, "big")

                dispatch_drop("study.ace", ace_header)
                page.locator("#ace-drop-dialog[open]").wait_for()
                assert page.locator("#ace-drop-confirm-btn").is_hidden()
                assert page.locator("#ace-drop-pick-btn").is_visible()
                page.locator("#ace-drop-cancel-btn").click()

                page.evaluate(
                    "() => window.ACE_RECENTS.add('/Users/test/study.ace')"
                )
                page.locator("#resume-project-link").focus()
                page.evaluate("window.dispatchEvent(new Event('ace:recents-changed'))")
                assert page.evaluate("document.activeElement.id") == "resume-project-link"
                dispatch_drop("study.ace", ace_header)
                page.locator("#ace-drop-dialog[open]").wait_for()
                assert page.locator("#ace-drop-confirm-btn").is_visible()
                assert page.locator("#ace-drop-dialog-path").text_content() == "/Users/test/study.ace"
                page.locator("#ace-drop-cancel-btn").click()
                assert page.url == base + "/"
            finally:
                browser.close()
    finally:
        server.terminate()
        server.wait(timeout=5)

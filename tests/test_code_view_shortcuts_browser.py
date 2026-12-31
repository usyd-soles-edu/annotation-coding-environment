"""Browser regressions for the audit header, shortcuts and print view."""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import urlopen

import pytest

from ace.db.connection import create_project
from ace.models.annotation import add_annotation
from ace.models.codebook import add_code
from ace.models.project import list_coders
from ace.models.source import add_source


ROOT = Path(__file__).resolve().parents[1]


pytestmark = pytest.mark.slow


@pytest.fixture(params=["chromium", "firefox", "webkit"])
def audit_page(tmp_path, request):
    engine = request.param
    sync_api = pytest.importorskip("playwright.sync_api")
    path = tmp_path / "audit.ace"
    conn = create_project(str(path), "Audit shortcuts")
    coder_id = list_coders(conn)[0]["id"]
    source_id = add_source(conn, "S1", "One sentence.", "row")
    code_id = add_code(conn, "Alpha", "#AA0000")
    add_code(conn, "Beta", "#0000AA")
    add_annotation(conn, source_id, coder_id, code_id, 0, 13, "One sentence.")
    conn.close()

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "HOME": str(tmp_path)}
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
                assert page.request.post(base + "/api/project/open", form={"path": str(path)}).ok
                page.goto(f"{base}/code/{code_id}/view")

                yield page
            finally:
                browser.close()
    finally:
        server.terminate()
        server.wait(timeout=5)


def test_audit_shortcuts_button_opens_dialog_and_restores_focus(audit_page):
    page = audit_page
    opener = page.get_by_role("button", name="? Shortcuts")
    dialog = page.get_by_role("dialog", name="Coded text shortcuts")
    assert opener.is_visible()
    assert not dialog.is_visible()
    opener.focus()
    page.keyboard.press("Enter")
    assert dialog.is_visible()
    page.get_by_role("button", name="Close").click()
    assert not dialog.is_visible()
    assert opener.evaluate("el => document.activeElement === el")

    page.keyboard.press("?")
    assert dialog.is_visible()
    page.keyboard.press("Escape")
    assert not dialog.is_visible()
    assert opener.evaluate("el => document.activeElement === el")

    print_button = page.get_by_role("button", name="Print excerpts")
    assert print_button.is_visible()
    page.evaluate("window.__printCalled = false; window.print = () => { window.__printCalled = true; }")
    print_button.click()
    assert page.evaluate("window.__printCalled")
    page.emulate_media(media="print")
    assert not page.locator("#code-sidebar").is_visible()
    assert page.locator("#cv-table").is_visible()
    assert page.locator("#cv-table").evaluate(
        "el => getComputedStyle(el).overflowY"
    ) == "visible"
    assert page.locator(".cv-row").count() == 1


def test_compact_audit_hover_keeps_excerpts_in_view_but_focus_reveals_track(audit_page):
    page = audit_page
    page.set_viewport_size({"width": 800, "height": 480})
    excerpt = page.locator(".cv-row").first
    track = page.locator(".cv-track-row").first
    body = page.locator(".cv-body")
    body.evaluate("el => { el.scrollTop = el.scrollHeight; }")
    before = body.evaluate("el => el.scrollTop")
    assert before > 0
    excerpt.hover()
    assert track.evaluate("el => el.classList.contains('hovered')")
    assert body.evaluate("el => el.scrollTop") == before
    # Isolate the track reveal from the browser's own focus scrolling.
    excerpt.evaluate("row => row.focus({preventScroll: true})")
    assert body.evaluate("el => el.scrollTop") < before
    assert track.evaluate("""row => {
      const viewport = row.closest('.cv-body').getBoundingClientRect();
      const bounds = row.getBoundingClientRect();
      return bounds.top >= viewport.top - 1 && bounds.bottom <= viewport.bottom + 1;
    }""")


def test_duplicate_name_notice_keeps_review_button_reachable(audit_page):
    page = audit_page
    page.set_viewport_size({"width": 1100, "height": 768})
    page.get_by_role("button", name="Edit code details").click()
    name = page.locator("#cv-code-name")
    review = page.get_by_role("button", name="Review excerpts")
    body_top = page.locator(".cv-body").bounding_box()["y"]
    name.fill("Beta")
    name.press("Enter")
    notice = page.locator("#ace-notification-receipt")
    notice.filter(has_text="An item with that name already exists.").wait_for()
    assert page.locator(".cv-body").bounding_box()["y"] == body_top

    # Correct the draft without saving. The error still occupies its slot.
    name.fill("Alpha")
    assert notice.is_visible()
    review.click(timeout=3000)
    assert review.get_attribute("aria-pressed") == "true"


def test_slow_code_switch_keeps_name_and_loading_text_separate(audit_page):
    page = audit_page
    page.set_viewport_size({"width": 1152, "height": 768})
    pending = []
    page.route("**/api/code/*/view-data", lambda route: pending.append(route), times=1)
    body_top = page.locator(".cv-body").bounding_box()["y"]
    page.locator(".ace-ht-row--code").filter(has_text="Beta").click()
    loading = page.get_by_text("Loading code…", exact=True)
    loading.wait_for()
    title = page.locator(".cv-code-name")
    current_name = title.text_content()
    name_box = title.bounding_box()
    busy_box = loading.bounding_box()
    loading_top = page.locator(".cv-body").bounding_box()["y"]
    summary = page.locator(".cv-summary")
    showing_summary = summary.is_visible()

    # Print the excerpts still on screen, with their totals instead of progress.
    page.emulate_media(media="print")
    prints_summary = summary.is_visible()
    prints_loading = loading.is_visible()
    page.emulate_media(media="screen")

    pending[0].continue_()
    loading.wait_for(state="hidden")
    title.filter(has_text="Beta").wait_for()
    assert not showing_summary
    assert prints_summary
    assert not prints_loading
    assert summary.is_visible()
    assert current_name == "Alpha"
    assert (
        name_box["x"] + name_box["width"] <= busy_box["x"]
        or name_box["y"] + name_box["height"] <= busy_box["y"]
    )
    assert loading_top == body_top


def test_keyboard_save_keeps_focus_and_ignores_repeat_activation(audit_page):
    page = audit_page
    page.locator("#cv-mode-edit").click()
    page.locator("#cv-code-name").fill("Renamed")
    save = page.locator(".cv-save-button")
    save.focus()
    requests = []

    def hold_first_save(route):
        requests.append(route)
        if len(requests) > 1:
            route.continue_()

    page.route("**/api/codes/*", hold_first_save)
    with page.expect_request("**/api/codes/*"):
        page.keyboard.press("Space")
    focused_during_save = save.evaluate("button => button === document.activeElement")
    busy = save.is_disabled()
    page.keyboard.press("Enter")
    requests[0].continue_()
    page.locator(".cv-code-name").filter(has_text="Renamed").wait_for()
    page.locator('#cv-code-editor[aria-busy="false"]').wait_for()

    assert focused_during_save
    assert busy
    assert len(requests) == 1
    assert save.is_enabled()
    assert save.evaluate("button => button === document.activeElement")


def test_earlier_rename_does_not_take_focus_from_queued_save(audit_page):
    page = audit_page
    page.locator("#cv-mode-edit").click()
    pending = []
    page.route("**/api/codes/*", lambda route: pending.append(route))
    name = page.locator("#cv-code-name")
    name.fill("Renamed")
    with page.expect_request("**/api/codes/*"):
        name.press("Enter")

    page.locator("#cv-code-definition").fill("New definition")
    save = page.locator(".cv-save-button")
    assert save.is_enabled()
    save.focus()
    page.keyboard.press("Space")
    with page.expect_request("**/api/codes/*"):
        pending[0].continue_()
    focused_between_saves = save.evaluate("button => button === document.activeElement")
    pending[1].continue_()
    page.locator('#cv-code-editor[aria-busy="false"]').wait_for()

    assert focused_between_saves
    assert save.evaluate("button => button === document.activeElement")
    assert save.is_enabled()

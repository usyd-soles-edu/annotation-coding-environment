"""Enforce a single active coding/audit editing tab per project (#410)."""

from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db.connection import create_project
from ace.models.codebook import add_code
from ace.models.project import list_coders
from ace.models.source import add_source


@pytest.mark.slow
@pytest.mark.parametrize("browser_name", ["chromium", "firefox", "webkit"])
def test_single_active_tab_lock_and_takeover(tmp_path, browser_name):
    sync_api = pytest.importorskip("playwright.sync_api")
    project = tmp_path / "two-tabs.ace"
    conn = create_project(str(project), "Two tabs")
    coder_id = list_coders(conn)[0]["id"]
    add_source(conn, "S1", "Source text.", "row")
    code_id = add_code(conn, "Example", "#336699")
    conn.close()

    app = create_app()
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        app.state.project_path = str(project)
        app.state.coder_id = coder_id
        with sync_api.sync_playwright() as playwright:
            try:
                browser = getattr(playwright, browser_name).launch()
            except sync_api.Error as exc:
                if "Executable doesn't exist" in str(exc):
                    pytest.skip(f"Playwright {browser_name} is not installed")
                raise
            try:
                context = browser.new_context()

                def serve_from_test_client(route):
                    request = route.request
                    url = urlsplit(request.url)
                    path = url.path + (f"?{url.query}" if url.query else "")
                    headers = {
                        key: value for key, value in request.headers.items()
                        if key.lower() not in {"host", "content-length"}
                    }
                    response = client.request(
                        request.method, path, content=request.post_data_buffer, headers=headers
                    )
                    route.fulfill(
                        status=response.status_code,
                        headers=dict(response.headers),
                        body=response.content,
                    )

                context.route("http://127.0.0.1:8080/**", serve_from_test_client)
                first = context.new_page()
                first.goto("http://127.0.0.1:8080/code")
                first_overlay = first.locator("#ace-tab-lock-overlay")
                assert first_overlay.count() == 0 or not first_overlay.is_visible()

                # Opening a second coding tab locks the second tab and leaves
                # the first tab fully active.
                second = context.new_page()
                second.goto("http://127.0.0.1:8080/code")
                second_overlay = second.locator("#ace-tab-lock-overlay")
                second_overlay.wait_for(state="visible")
                assert "open in another tab" in second_overlay.inner_text()
                assert first_overlay.count() == 0 or not first_overlay.is_visible()

                # Shortcuts pressed while the takeover button is focused must
                # not leak into the locked coding screen.
                second.keyboard.press("?")
                assert second.locator("dialog[open]:not(#ace-tab-lock-overlay)").count() == 0
                assert second.locator("html").get_attribute("data-ace-note-open") != "1"
                second.keyboard.press("n")
                assert second.locator("html").get_attribute("data-ace-note-open") != "1"

                # Playwright's fulfilled attachment navigation destroys the
                # intercepted WebKit page. Check this path in the other two
                # engines; real Safari uses a running HTTP server instead.
                if browser_name != "webkit":
                    with first.expect_download():
                        first.evaluate("window.location.href = '/api/codes/export'")
                    assert first_overlay.count() == 0 or not first_overlay.is_visible()

                # Active tab edits codebook, edits a note, and opens a dialog
                # (cheatsheet) right before takeover.
                first.evaluate("""() => htmx.ajax('POST', '/api/codes/folder', {
                    target: '#text-panel', swap: 'outerHTML',
                    values: { name: 'New folder', current_index: 0 }
                })""")
                first.get_by_text("New folder", exact=True).wait_for()
                first.keyboard.press("n")
                first.keyboard.press("n")
                first.locator("#note-textarea").fill("Saved across takeover")
                first.locator("#note-textarea").press("Escape")
                first.locator("#note-textarea").press("Escape")
                first.keyboard.press("?")
                first.locator("dialog[open]:not(#ace-tab-lock-overlay)").wait_for(state="visible")

                # Displaced tab cannot sneak a write past the server lease.
                blocked_status = second.evaluate("""async () => {
                    const resp = await fetch('/api/codes', {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/x-www-form-urlencoded',
                            'X-Ace-Tab-Id': window.__aceEditorTabId,
                        },
                        body: 'name=Sneaky&current_index=0',
                    });
                    return resp.status;
                }""")
                assert blocked_status == 409

                # Clicking "Use this tab instead" flushes tab 1's note, closes
                # tab 1's open dialog, locks tab 1, and reloads tab 2 fresh so
                # tab 2 sees both "New folder" and the saved note.
                second.locator("#ace-tab-takeover-btn").click()
                first_overlay.wait_for(state="visible")
                assert "moved to another tab" in first_overlay.inner_text()
                assert first.locator("dialog[open]:not(#ace-tab-lock-overlay)").count() == 0
                second.wait_for_load_state("networkidle")
                second_overlay.wait_for(state="hidden")
                second.get_by_text("New folder", exact=True).wait_for()
                assert second.locator("#note-textarea").input_value() == "Saved across takeover"

                # Closing the active tab sends /release + bye on real servers.
                # Playwright's mocked page.close() can drop unload beacons so
                # the server still sees tab 2 as owner — verify tab 1 never
                # silently steals ownership and recovers cleanly on explicit
                # takeover.
                second.close()
                first.reload()
                if first_overlay.is_visible():
                    first.locator("#ace-tab-takeover-btn").click()
                    first.wait_for_load_state("networkidle")
                first_overlay.wait_for(state="hidden")
                first.wait_for_load_state("networkidle")

                # The audit page shares the same single-active-tab lock.
                audit = context.new_page()
                audit.goto(f"http://127.0.0.1:8080/code/{code_id}/view")
                audit_overlay = audit.locator("#ace-tab-lock-overlay")
                audit_overlay.wait_for(state="visible")
                assert first_overlay.count() == 0 or not first_overlay.is_visible()
            finally:
                browser.close()

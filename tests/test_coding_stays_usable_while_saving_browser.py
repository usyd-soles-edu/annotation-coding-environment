"""The coding screen stays clear and clickable while an action is being saved."""

from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db.connection import create_project
from ace.models.annotation import add_annotation
from ace.models.assignment import add_assignment
from ace.models.codebook import add_code
from ace.models.project import list_coders
from ace.models.source import add_source

BASE = "http://127.0.0.1:18146"


@pytest.mark.slow
@pytest.mark.parametrize("browser_name", ["chromium", "firefox", "webkit"])
@pytest.mark.parametrize("action", ["apply", "remove", "queue"])
def test_page_is_not_faded_or_blocked_while_saving(tmp_path, browser_name, action):
    sync_api = pytest.importorskip("playwright.sync_api")
    project = tmp_path / "busy.ace"
    conn = create_project(str(project), "Busy")
    coder_id = list_coders(conn)[0]["id"]
    source_id = add_source(conn, "First", "One sentence. Two sentences. Three.", "row")
    add_assignment(conn, source_id, coder_id)
    code_id = add_code(conn, "Alpha", "#1565c0")
    if action == "remove":
        add_annotation(conn, source_id, coder_id, code_id, 0, 13, "One sentence.")

    app = create_app()
    with TestClient(app, base_url=BASE) as client:
        app.state.project_path = str(project)
        app.state.coder_id = coder_id
        with sync_api.sync_playwright() as playwright:
            browser = getattr(playwright, browser_name).launch()
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                held = []
                path_held = (
                    "/api/code/apply-sentence" if action != "remove"
                    else "/api/code/delete-annotation"
                )

                def answer(route):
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

                def serve(route):
                    if urlsplit(route.request.url).path == path_held:
                        held.append(route)
                        return
                    answer(route)

                page.route(BASE + "/**", serve)
                page.goto(BASE + "/code")
                page.locator(".ace-ht-row--code").first.wait_for()
                button = page.locator(
                    f'.ace-ht-row[data-code-id="{code_id}"] .ace-ht-chip'
                    if action != "remove" else ".ace-applied-annotation-remove"
                ).first
                button.dblclick(force=True, timeout=5000)
                while not held:
                    page.wait_for_timeout(10)
                page.wait_for_timeout(300)  # Longer than the old fade.

                look = page.evaluate("""() => {
                    const style = getComputedStyle(document.body);
                    return [style.opacity, style.pointerEvents];
                }""")
                assert look == ["1", "auto"]
                page.locator(".ace-sentence").nth(1).click(timeout=2000)
                assert page.evaluate("window.__aceFocusIndex") == 1

                if action == "queue":
                    page.evaluate("""() => {
                        window.sent = [];
                        document.addEventListener("htmx:beforeRequest", e => {
                            window.sent.push(e.detail.requestConfig.path);
                        });
                        document.querySelector("#nav-flag-btn").click();
                    }""")
                    assert page.evaluate("window.sent") == []
                    with page.expect_response("**/api/code/flag", timeout=5000):
                        answer(held[0])
                    assert conn.execute("SELECT flagged FROM assignment").fetchone()[0] == 1
                    return

                # The double-click above must still count as one action.
                answer(held[0])
                page.wait_for_function("!document.body.classList.contains('htmx-request')")
                page.wait_for_timeout(200)
                assert len(held) == 1
                live = conn.execute(
                    "SELECT COUNT(*) FROM annotation WHERE deleted_at IS NULL"
                ).fetchone()[0]
                assert live == (1 if action != "remove" else 0)
            finally:
                browser.close()
    conn.close()

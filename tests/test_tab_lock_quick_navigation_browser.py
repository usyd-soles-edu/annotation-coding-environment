"""Leaving a page before its editing claim is answered must not lock the tab out."""

from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db.connection import create_project
from ace.models.codebook import add_code
from ace.models.project import list_coders
from ace.models.source import add_source

BASE = "http://127.0.0.1:18143"
CLAIM = "/api/runtime/editor-tab/claim"
RELEASE = "/api/runtime/editor-tab/release"


@pytest.mark.slow
@pytest.mark.parametrize("browser_name", ["chromium", "firefox", "webkit"])
@pytest.mark.parametrize("destination", ["reload", "review", "reload-handoff-late"])
def test_leaving_before_claim_is_answered_keeps_editing(tmp_path, browser_name, destination):
    """The old page may still be unloading when the new page starts (Firefox).

    The new page then misses the saved tab ID and is refused until the old
    page's release arrives. "reload-handoff-late" forces that order.
    """
    sync_api = pytest.importorskip("playwright.sync_api")
    project = tmp_path / "quick.ace"
    conn = create_project(str(project), "Quick navigation")
    coder_id = list_coders(conn)[0]["id"]
    add_source(conn, "First", "First source.", "row")
    code_id = add_code(conn, "Alpha", "#1565c0")
    conn.close()

    app = create_app()
    with TestClient(app, base_url=BASE) as client:
        app.state.project_path = str(project)
        app.state.coder_id = coder_id
        with sync_api.sync_playwright() as playwright:
            browser = getattr(playwright, browser_name).launch()
            try:
                context = browser.new_context()
                if destination == "reload-handoff-late":
                    context.add_init_script("""
                        let closing = false;
                        addEventListener('pagehide', () => { closing = true; }, true);
                        const setItem = Storage.prototype.setItem;
                        Storage.prototype.setItem = function (key, value) {
                            if (closing && key === 'ace-tab-handoff') return;
                            return setItem.call(this, key, value);
                        };
                        navigator.sendBeacon = () => true;
                    """)
                page = context.new_page()
                claims = []
                tab_ids = []

                def serve(route):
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
                    if url.path == CLAIM:
                        claims.append(response.json()["active"])
                        tab_ids.append(parse_qs(request.post_data)["tab_id"][0])
                        if len(claims) == 1:
                            return  # Granted by the server, but the page never hears back.
                        if claims == [True, False]:
                            # The old page's release lands just after the refusal.
                            # Sent here as Playwright does not route Firefox's beacon.
                            client.post(RELEASE, data={"tab_id": tab_ids[0], "seq": "0"})
                    route.fulfill(
                        status=response.status_code,
                        headers=dict(response.headers),
                        body=response.content,
                    )

                context.route(BASE + "/**", serve)
                with page.expect_request("**" + CLAIM):
                    page.goto(BASE + "/code")
                while not claims:
                    page.wait_for_timeout(10)
                assert claims == [True]

                with page.expect_response("**" + CLAIM):
                    if destination == "review":
                        page.goto(f"{BASE}/code/{code_id}/view")
                    else:
                        page.reload()
                if destination == "reload-handoff-late":
                    assert claims[:2] == [True, False]
                elif browser_name != "firefox":
                    assert claims[:2] == [True, True]
                for _ in range(500):
                    if claims[-1]:
                        break
                    page.wait_for_timeout(10)
                assert claims[-1] is True
                page.wait_for_function(
                    "window.__aceEditorTabId && !document.body.dataset.aceTabLocked"
                )
                page.wait_for_timeout(100)
                assert page.locator("#ace-tab-lock-overlay[open]").count() == 0

                # A genuinely different tab must still be kept out.
                other = context.new_page()
                other.goto(BASE + "/code")
                other.locator("#ace-tab-lock-overlay[open]").wait_for()
                assert page.locator("#ace-tab-lock-overlay[open]").count() == 0
            finally:
                browser.close()


@pytest.mark.slow
@pytest.mark.parametrize("browser_name", ["chromium", "firefox", "webkit"])
def test_lost_release_is_repeated_by_the_home_page(tmp_path, browser_name):
    sync_api = pytest.importorskip("playwright.sync_api")
    project = tmp_path / "home.ace"
    conn = create_project(str(project), "Home and back")
    coder_id = list_coders(conn)[0]["id"]
    add_source(conn, "First", "First source.", "row")
    conn.close()

    app = create_app()
    with TestClient(app, base_url=BASE) as client:
        app.state.project_path = str(project)
        app.state.coder_id = coder_id
        with sync_api.sync_playwright() as playwright:
            browser = getattr(playwright, browser_name).launch()
            try:
                context = browser.new_context()
                # Lose the release sent while the coding page unloads.
                context.add_init_script("""if (location.pathname === '/code') {
                    navigator.sendBeacon = () => true;
                }""")
                page = context.new_page()

                def serve(route):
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

                context.route(BASE + "/**", serve)
                with page.expect_response("**" + CLAIM):
                    page.goto(BASE + "/code")
                page.wait_for_function("!document.body.dataset.aceTabLocked")
                lease = app.state.active_editor_tabs
                assert lease.current_owner(str(project)) is not None

                page.goto(BASE + "/")
                for _ in range(200):
                    if lease.current_owner(str(project)) is None:
                        break
                    page.wait_for_timeout(10)
                with page.expect_response("**" + CLAIM) as claim:
                    page.goto(BASE + "/code")
                assert claim.value.json()["active"] is True
                page.wait_for_timeout(100)
                assert page.locator("#ace-tab-lock-overlay[open]").count() == 0

                other = context.new_page()
                other.goto(BASE + "/code")
                other.locator("#ace-tab-lock-overlay[open]").wait_for()
            finally:
                browser.close()

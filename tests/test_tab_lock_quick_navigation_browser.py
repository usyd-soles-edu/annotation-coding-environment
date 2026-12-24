"""Leaving a page before its editing claim is answered must not lock the tab out."""

from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db.connection import create_project
from ace.models.codebook import add_code
from ace.models.project import list_coders
from ace.models.source import add_source

BASE = "http://127.0.0.1:18143"
CLAIM = "/api/runtime/editor-tab/claim"


@pytest.mark.slow
@pytest.mark.parametrize("browser_name", ["chromium", "firefox", "webkit"])
@pytest.mark.parametrize("destination", ["reload", "review"])
def test_leaving_before_claim_is_answered_keeps_editing(tmp_path, browser_name, destination):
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
                page = context.new_page()
                claims = []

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
                        if len(claims) == 1:
                            return  # Granted by the server, but the page never hears back.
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
                    if destination == "reload":
                        page.reload()
                    else:
                        page.goto(f"{BASE}/code/{code_id}/view")
                assert claims == [True, True]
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

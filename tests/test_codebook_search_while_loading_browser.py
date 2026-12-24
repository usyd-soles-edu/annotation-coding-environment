"""Enter in the codebook search must not be lost while the codebook is loading."""

from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db.connection import create_project
from ace.models.codebook import list_codes
from ace.models.project import list_coders
from ace.models.source import add_source

BASE = "http://127.0.0.1:18144"


@pytest.mark.slow
@pytest.mark.parametrize("browser_name", ["chromium", "firefox", "webkit"])
@pytest.mark.parametrize("changed_mind", [False, True])
def test_enter_while_codebook_loads(tmp_path, browser_name, changed_mind):
    sync_api = pytest.importorskip("playwright.sync_api")
    project = tmp_path / "loading.ace"
    conn = create_project(str(project), "Loading codebook")
    coder_id = list_coders(conn)[0]["id"]
    add_source(conn, "First", "First source.", "row")

    app = create_app()
    with TestClient(app, base_url=BASE) as client:
        app.state.project_path = str(project)
        app.state.coder_id = coder_id
        with sync_api.sync_playwright() as playwright:
            browser = getattr(playwright, browser_name).launch()
            try:
                page = browser.new_page()
                held = []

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
                    if urlsplit(route.request.url).path == "/api/codes/tree" and not held:
                        held.append(route)  # The codebook is still loading.
                        return
                    answer(route)

                page.route(BASE + "/**", serve)
                page.goto(BASE + "/code")
                while not held:
                    page.wait_for_timeout(10)

                search = page.locator("#code-search-input")
                search.fill("Theme")
                search.press("Enter")
                if changed_mind:
                    search.fill("Them")
                answer(held[0])

                if changed_mind:
                    page.wait_for_function("window.__aceHeadlessTreePreview?.tree")
                    page.wait_for_timeout(200)
                    assert search.input_value() == "Them"
                    assert list_codes(conn) == []
                else:
                    page.locator(".ace-ht-row--code").first.wait_for(timeout=5000)
                    assert [code["name"] for code in list_codes(conn)] == ["Theme"]
                    assert search.input_value() == ""
            finally:
                browser.close()
    conn.close()

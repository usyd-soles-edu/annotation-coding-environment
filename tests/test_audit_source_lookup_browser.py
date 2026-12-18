"""Audit tables use fresh source/excerpt data after sorting and code switches."""

from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db.connection import create_project
from ace.models.annotation import add_annotation
from ace.models.codebook import add_code
from ace.models.project import list_coders
from ace.models.source import add_source


@pytest.mark.slow
@pytest.mark.parametrize("engine", ["chromium", "firefox", "webkit"])
def test_audit_source_lookup_refreshes_on_code_switch(tmp_path, engine):
    sync_api = pytest.importorskip("playwright.sync_api")
    project = tmp_path / "audit.ace"
    conn = create_project(project, "Audit lookups")
    coder = list_coders(conn)[0]["id"]
    first = add_source(conn, "First", "Alpha beta.", "row")
    second = add_source(conn, "Second", "Second excerpt.", "row")
    third = add_source(conn, "Third", "Third excerpt.", "row")
    alpha = add_code(conn, "Alpha code", "#123456")
    beta = add_code(conn, "Beta code", "#654321")
    add_annotation(conn, first, coder, alpha, 0, 5, "Alpha")
    add_annotation(conn, second, coder, alpha, 0, 14, "Second excerpt")
    add_annotation(conn, first, coder, beta, 6, 10, "beta")
    add_annotation(conn, third, coder, beta, 0, 13, "Third excerpt")
    conn.close()

    app = create_app()
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        app.state.project_path = str(project)
        app.state.coder_id = coder
        with sync_api.sync_playwright() as playwright:
            browser = getattr(playwright, engine).launch()
            try:
                page = browser.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))

                def serve(route):
                    request = route.request
                    url = urlsplit(request.url)
                    response = client.request(
                        request.method, url.path + (f"?{url.query}" if url.query else ""),
                        content=request.post_data_buffer,
                        headers={key: value for key, value in request.headers.items()
                                 if key.lower() not in {"host", "content-length"}},
                    )
                    route.fulfill(status=response.status_code,
                                  headers=dict(response.headers), body=response.content)

                page.route("http://127.0.0.1:8080/**", serve)
                page.goto(f"http://127.0.0.1:8080/code/{alpha}/view")
                excerpts = page.locator("#cv-table .cv-row .txt")
                sync_api.expect(excerpts).to_have_text(["Alpha", "Second excerpt"])
                page.get_by_role("button", name="Length", exact=True).click()
                sync_api.expect(excerpts).to_have_text(["Second excerpt", "Alpha"])
                search = page.get_by_role("searchbox", name="Filter excerpts by text")
                search.fill("Alpha")
                sync_api.expect(excerpts).to_have_text(["Alpha"])

                page.locator(f'.ace-ht-row--code[data-code-id="{beta}"]').click()
                sync_api.expect(page.locator("#code-view")).to_have_attribute("data-code-id", beta)
                sync_api.expect(search).to_have_value("")
                sync_api.expect(excerpts).to_have_text(["beta", "Third excerpt"])
                page.locator('.cv-track-row[data-src-idx="3"]').click()
                sync_api.expect(excerpts).to_have_text(["Third excerpt"])
                page.get_by_role("button", name="Clear", exact=True).click()
                sync_api.expect(excerpts).to_have_text(["beta", "Third excerpt"])

                page.locator(f'.ace-ht-row--code[data-code-id="{alpha}"]').click()
                sync_api.expect(page.locator("#code-view")).to_have_attribute("data-code-id", alpha)
                sync_api.expect(excerpts).to_have_text(["Alpha", "Second excerpt"])
                assert not errors
            finally:
                browser.close()

"""The rendered import button sends its batch receipt through HTMX."""

from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db.connection import create_project, open_project


@pytest.mark.slow
@pytest.mark.parametrize("engine", ["chromium", "firefox", "webkit"])
def test_remove_import_button_sends_its_receipt(tmp_path, monkeypatch, engine):
    sync_api = pytest.importorskip("playwright.sync_api")
    monkeypatch.setattr("ace.app._DATA_DIR", tmp_path / "settings")
    monkeypatch.setattr("ace.routes.api_project_import.remember_recent_project", lambda *a: None)
    project = tmp_path / "import.ace"
    create_project(project, "Import receipt").close()
    source = tmp_path / "source.csv"
    source.write_text("id,text\nA,Imported text.\n", encoding="utf-8")
    base = "http://127.0.0.1:8080"
    app = create_app()
    with TestClient(app, base_url=base) as client:
        client.post("/api/project/open", data={"path": str(project)})
        with sync_api.sync_playwright() as playwright:
            browser = getattr(playwright, engine).launch()
            try:
                page = browser.new_page()

                def serve(route):
                    request = route.request
                    url = urlsplit(request.url)
                    path = url.path + (f"?{url.query}" if url.query else "")
                    headers = {key: value for key, value in request.headers.items()
                               if key.lower() not in {"host", "content-length"}}
                    response = client.request(request.method, path,
                                              content=request.post_data_buffer, headers=headers)
                    route.fulfill(status=response.status_code,
                                  headers=dict(response.headers), body=response.content)

                page.route(base + "/**", serve)
                page.goto(base + "/import")
                page.evaluate("""path => new Promise(resolve => {
                    function settled(event) {
                        if (event.detail.target.id !== 'step-columns') return;
                        document.removeEventListener('htmx:afterSettle', settled);
                        showStep('step-columns');
                        resolve();
                    }
                    document.addEventListener('htmx:afterSettle', settled);
                    htmx.ajax('POST', '/api/import/file', {
                        values: {path}, target: '#step-columns', swap: 'innerHTML'
                    });
                })""", str(source))
                page.locator("#import-submit").click()
                button = page.get_by_role("button", name="Remove last import")
                button.wait_for()
                token = app.state.last_import_token
                assert token
                page.on("dialog", lambda dialog: dialog.accept())
                with page.expect_response("**/api/import/remove-last") as removed:
                    button.click()
                response = removed.value
                assert parse_qs(response.request.post_data)["removal_token"] == [token]
                assert response.status == 200
                assert app.state.last_import_token is None
            finally:
                browser.close()
    conn = open_project(project)
    try:
        assert conn.execute("SELECT COUNT(*) FROM source").fetchone()[0] == 0
    finally:
        conn.close()


@pytest.mark.slow
@pytest.mark.parametrize("engine", ["chromium", "firefox", "webkit"])
@pytest.mark.parametrize("kind", ["spreadsheet", "folder"])
def test_remove_import_button_works_as_soon_as_it_is_shown(tmp_path, monkeypatch, engine, kind):
    sync_api = pytest.importorskip("playwright.sync_api")
    monkeypatch.setattr("ace.app._DATA_DIR", tmp_path / "settings")
    monkeypatch.setattr("ace.routes.api_project_import.remember_recent_project", lambda *a: None)
    project = tmp_path / "import.ace"
    create_project(project, "Early click").close()
    if kind == "spreadsheet":
        source = tmp_path / "source.csv"
        source.write_text("id,text\nA,Imported text.\n", encoding="utf-8")
        preview, confirm = "/api/import/file", "#import-submit"
    else:
        source = tmp_path / "texts"
        source.mkdir()
        (source / "a.txt").write_text("Imported text.", encoding="utf-8")
        preview, confirm = "/api/import/folder", "[data-folder-preview-confirm] button"
    base = "http://127.0.0.1:18145"
    app = create_app()
    with TestClient(app, base_url=base) as client:
        client.post("/api/project/open", data={"path": str(project)})
        with sync_api.sync_playwright() as playwright:
            browser = getattr(playwright, engine).launch()
            try:
                page = browser.new_page()

                def serve(route):
                    request = route.request
                    url = urlsplit(request.url)
                    path = url.path + (f"?{url.query}" if url.query else "")
                    headers = {key: value for key, value in request.headers.items()
                               if key.lower() not in {"host", "content-length"}}
                    response = client.request(request.method, path,
                                              content=request.post_data_buffer, headers=headers)
                    route.fulfill(status=response.status_code,
                                  headers=dict(response.headers), body=response.content)

                page.route(base + "/**", serve)
                page.on("dialog", lambda dialog: dialog.accept())
                page.goto(base + "/import")
                page.evaluate("""([url, path]) => new Promise(resolve => {
                    document.addEventListener('htmx:afterSettle', () => {
                        showStep('step-columns');
                        resolve();
                    }, { once: true });
                    htmx.ajax('POST', url, {
                        values: {path}, target: '#step-columns', swap: 'innerHTML'
                    });
                })""", [preview, str(source)])
                # Click in the same moment that the finished step appears.
                page.evaluate("""() => {
                    const show = window.showStep;
                    window.showStep = id => {
                        show(id);
                        if (id !== 'step-done') return;
                        document.querySelector('[hx-post="/api/import/remove-last"]').click();
                    };
                }""")
                with page.expect_response("**/api/import/remove-last", timeout=5000) as removed:
                    page.locator(confirm).click()
                assert removed.value.status == 200
            finally:
                browser.close()

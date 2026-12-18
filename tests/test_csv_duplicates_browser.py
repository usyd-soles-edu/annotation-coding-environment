"""One CSV submit handles duplicates without a review step in every engine."""

from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db.connection import create_project, open_project
from ace.models.source import add_source


@pytest.mark.slow
@pytest.mark.parametrize("engine", ["chromium", "firefox", "webkit"])
@pytest.mark.parametrize("width", [1280, 800])
def test_automatic_csv_import_and_removal(tmp_path, monkeypatch, engine, width):
    sync_api = pytest.importorskip("playwright.sync_api")
    monkeypatch.setattr("ace.app._DATA_DIR", tmp_path / "settings")
    monkeypatch.setattr("ace.routes.api_project_import.remember_recent_project", lambda *a: None)
    project = tmp_path / "test.ace"
    conn = create_project(project, "Automatic CSV")
    source_id = add_source(conn, "1.0", "Café 🐨 original", "row", metadata={"group": "A"})
    conn.close()
    path = tmp_path / "responses.csv"
    path.write_text('id,text,group\n1.00,Café 🐨 original,A\n1.0,Changed <script>text</script>,A\nnew,Other,B\n', encoding="utf-8")
    base = "http://127.0.0.1:8080"
    with TestClient(create_app(), base_url=base) as client:
        client.post("/api/project/open", data={"path": str(project)})
        with sync_api.sync_playwright() as playwright:
            browser = getattr(playwright, engine).launch()
            try:
                page = browser.new_page(viewport={"width": width, "height": 900})
                errors, posts = [], []
                page.on("pageerror", lambda error: errors.append(str(error)))

                def serve(route):
                    request = route.request
                    url = urlsplit(request.url)
                    endpoint = url.path + (f"?{url.query}" if url.query else "")
                    if request.method == "POST":
                        posts.append(url.path)
                    headers = {key: value for key, value in request.headers.items()
                               if key.lower() not in {"host", "content-length"}}
                    response = client.request(request.method, endpoint, content=request.post_data_buffer, headers=headers)
                    route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

                page.route(base + "/**", serve)
                page.goto(base + "/import")
                page.evaluate("""path => new Promise(resolve => {
                    function settled(event) {
                        if (event.detail.target.id !== 'step-columns') return;
                        document.removeEventListener('htmx:afterSettle', settled);
                        showStep('step-columns'); resolve();
                    }
                    document.addEventListener('htmx:afterSettle', settled);
                    htmx.ajax('POST', '/api/import/file', {
                        values: {path}, target: '#step-columns', swap: 'innerHTML'
                    });
                })""", str(path))
                assert page.locator("[data-import-file-name]").is_visible()
                assert "responses.csv" in page.locator("[data-import-file-name]").inner_text()
                summary = page.locator("#import-form [data-import-column-summary]")
                assert "ID column: id" in summary.inner_text()
                page.locator('[data-import-text-col][value="group"]').check()
                assert "text, group" in summary.inner_text()
                page.locator('[data-import-text-col][value="group"]').uncheck()
                page.locator("#import-submit").click()
                page.get_by_text("Imported successfully", exact=False).wait_for(state="visible")
                done = page.locator("#step-done")
                assert "Skipped 1 identical response" in done.inner_text()
                assert "Added 1 separate response" in done.inner_text()
                assert "responses.csv" in done.inner_text()
                assert "Text columns: text" in done.inner_text()
                assert page.locator("#import-message").inner_text() == ""
                assert page.locator("#import-reconcile-form").count() == 0
                assert posts.count("/api/import/commit") == 1
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                page.on("dialog", lambda dialog: dialog.accept())
                with page.expect_response("**/api/import/remove-last"):
                    page.get_by_role("button", name="Remove last import").click()
                assert not errors
            finally:
                browser.close()
    conn = open_project(project)
    try:
        assert conn.execute("SELECT COUNT(*) FROM source").fetchone()[0] == 1
        assert conn.execute("SELECT display_id FROM source WHERE id=?", (source_id,)).fetchone()[0] == "1.0"
        assert conn.execute("SELECT content_text FROM source_content WHERE source_id=?", (source_id,)).fetchone()[0] == "Café 🐨 original"
    finally:
        conn.close()

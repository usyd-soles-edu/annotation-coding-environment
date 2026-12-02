"""Real HTMX matching/undo and explicit keep-separate choices in each engine."""

from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db.connection import create_project, open_project
from ace.models.source import add_source


def _activate_first_inserted_button(page, selector):
    # The next microtask can run before HTMX's default 20ms settle timer.
    # This deterministically exercises a first activation during that window,
    # without sleeping or changing the application's HTMX configuration.
    page.evaluate("""selector => {
        document.addEventListener('htmx:afterSwap', function activate(event) {
            const button = event.detail.target.querySelector(selector);
            if (!button) return;
            document.removeEventListener('htmx:afterSwap', activate);
            queueMicrotask(() => {
                window.firstInsertedButtonActivated = true;
                button.click();
            });
        });
    }""", selector)


@pytest.mark.slow
@pytest.mark.parametrize("engine", ["chromium", "firefox", "webkit"])
@pytest.mark.parametrize("action", ["match", "separate_all", "match_immediate", "separate_all_immediate"])
def test_csv_matching_flow(tmp_path, monkeypatch, engine, action):
    sync_api = pytest.importorskip("playwright.sync_api")
    monkeypatch.setattr("ace.app._DATA_DIR", tmp_path / "settings")
    monkeypatch.setattr("ace.routes.api_project_import.remember_recent_project", lambda *a: None)
    project = tmp_path / "test.ace"
    conn = create_project(project, "CSV matching")
    source_id = add_source(conn, "1.0", "Original text 🐨 — keep its coding.", "row")
    conn.close()
    csv = tmp_path / "data.csv"
    csv.write_text('id,text\n1.00,"Incoming text differs. <script>must remain text</script>"\nother,Another source\n', encoding="utf-8")
    base = "http://127.0.0.1:8080"
    with TestClient(create_app(), base_url=base) as client:
        client.post("/api/project/open", data={"path": str(project)})
        with sync_api.sync_playwright() as playwright:
            browser = getattr(playwright, engine).launch()
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                errors = []
                posts = []
                page.on("pageerror", lambda error: errors.append(str(error)))

                def serve(route):
                    request = route.request
                    url = urlsplit(request.url)
                    path = url.path + (f"?{url.query}" if url.query else "")
                    if request.method == "POST":
                        posts.append(url.path)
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
                        showStep('step-columns'); resolve();
                    }
                    document.addEventListener('htmx:afterSettle', settled);
                    htmx.ajax('POST', '/api/import/file', {
                        values: {path}, target: '#step-columns', swap: 'innerHTML'
                    });
                })""", str(csv))
                if action == "separate_all_immediate":
                    _activate_first_inserted_button(page, '[name="match_policy"][value="separate_all"]')
                page.locator("#import-submit").click()
                if action != "separate_all_immediate":
                    review = page.locator("#import-reconcile-form")
                    review.wait_for(state="visible")
                    assert "DIFFERENT existing text" in review.text_content()
                    assert page.locator("#step-done script").count() == 0
                    choice = review.locator("select[name=match_ids]")
                    assert choice.input_value() == ""
                if action.startswith("match"):
                    # A missing explicit choice must not submit or mutate anything.
                    review.get_by_role("button", name="Confirm choices and import").click()
                    assert choice.evaluate("el => !el.checkValidity()")
                    assert client.app.state.last_import_token is None
                    choice.select_option(source_id)
                    if action == "match_immediate":
                        _activate_first_inserted_button(page, '[hx-post="/api/import/undo-matches"]')
                    review.get_by_role("button", name="Confirm choices and import").click()
                    if action == "match":
                        undo = page.get_by_role("button", name="Undo label matches")
                        undo.wait_for(state="visible")
                        assert "Matched 1 existing source label" in page.locator("#step-done").inner_text()
                        undo.click()
                    page.get_by_text("Label matches undone.", exact=False).wait_for(state="visible")
                    assert posts.count("/api/import/undo-matches") == 1
                else:
                    if action == "separate_all":
                        review.get_by_role("button", name="Import all as separate sources").click()
                    page.get_by_text("Imported successfully", exact=False).wait_for(state="visible")
                    assert page.get_by_role("button", name="Undo label matches").count() == 0
                assert posts.count("/api/import/commit") == 2
                if action.endswith("_immediate"):
                    assert page.evaluate("window.firstInsertedButtonActivated === true")
                assert not errors
            finally:
                browser.close()
    conn = open_project(project)
    try:
        assert conn.execute("SELECT display_id FROM source WHERE id=?", (source_id,)).fetchone()[0] == "1.0"
        assert conn.execute("SELECT COUNT(*) FROM source").fetchone()[0] == (2 if action.startswith("match") else 3)
        assert conn.execute("SELECT content_text FROM source_content WHERE source_id=?", (source_id,)).fetchone()[0] == "Original text 🐨 — keep its coding."
    finally:
        conn.close()

"""The coding text menu keeps working after codebook edits replace the sidebar."""

from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db.connection import create_project
from ace.models.codebook import add_code
from ace.models.project import list_coders
from ace.models.source import add_source


def _style(page, name):
    return page.evaluate(
        "name => document.documentElement.style.getPropertyValue(name)", name
    )


def _assert_text_controls_work(page, size, width):
    """Drive every control once; `size` and `width` must differ from the current values."""
    menu = page.get_by_role("button", name="Coding text size and width")
    dropdown = page.locator("#coding-text-dropdown")
    menu.click()
    assert dropdown.is_visible()

    page.locator(f'[data-coding-text-size="{size}"]').click()
    assert _style(page, "--ace-coding-text-size") == f"{size}px"

    page.locator(f'[data-coding-text-width="{width}"]').click()
    assert _style(page, "--ace-coding-text-width") == width

    # One step must move one step: a doubly bound control would also pass a
    # plain "it changed" check, and a doubly bound menu would not open at all.
    slider = page.locator("#coding-text-slider")
    before = int(slider.input_value())
    slider.press("ArrowRight")
    assert int(slider.input_value()) == before + 1
    assert page.locator("#coding-text-value").inner_text() == _style(
        page, "--ace-coding-text-size"
    ).replace("px", " px")

    menu.click()
    assert dropdown.is_hidden()


@pytest.mark.slow
@pytest.mark.parametrize("browser_name", ["chromium", "firefox", "webkit"])
def test_text_controls_survive_codebook_edits(tmp_path, browser_name):
    sync_api = pytest.importorskip("playwright.sync_api")
    project = tmp_path / "text-controls.ace"
    conn = create_project(str(project), "Text controls")
    coder_id = list_coders(conn)[0]["id"]
    add_source(conn, "First", "First source.", "row")
    add_code(conn, "Alpha", "#1565c0")
    conn.close()

    app = create_app()
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        app.state.project_path = str(project)
        app.state.coder_id = coder_id
        with sync_api.sync_playwright() as playwright:
            browser = getattr(playwright, browser_name).launch()
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 800})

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

                page.route("http://127.0.0.1:8080/**", serve_from_test_client)
                page.goto("http://127.0.0.1:8080/code")
                rows = page.locator(".ace-ht-row--code")
                rows.first.wait_for()
                _assert_text_controls_work(page, 19, "88ch")

                def mark_sidebar():
                    page.evaluate(
                        "document.getElementById('code-sidebar').dataset.testOld = '1'"
                    )

                def wait_for_new_sidebar():
                    page.wait_for_function(
                        "!document.getElementById('code-sidebar').dataset.testOld"
                    )
                    page.wait_for_function(
                        "!document.querySelector('.htmx-request, .htmx-swapping, .htmx-settling')"
                    )

                # Create.
                mark_sidebar()
                page.locator("#code-search-input").fill("Beta")
                page.locator("#code-search-input").press("Enter")
                wait_for_new_sidebar()
                _assert_text_controls_work(page, 15, "64ch")

                # Delete.
                mark_sidebar()
                rows.filter(has_text="Beta").focus()
                page.keyboard.press("Delete")
                wait_for_new_sidebar()
                _assert_text_controls_work(page, 20, "112ch")

                # Undo.
                mark_sidebar()
                page.locator("#text-panel").focus()
                page.keyboard.press("z")
                wait_for_new_sidebar()
                rows.filter(has_text="Beta").wait_for()
                _assert_text_controls_work(page, 17, "72ch")
            finally:
                browser.close()

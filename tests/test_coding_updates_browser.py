"""Browser checks for local updates on the coding page."""

from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db.connection import create_project
from ace.models.annotation import add_annotation
from ace.models.codebook import add_code, add_folder
from ace.models.project import list_coders
from ace.models.source import add_source


pytestmark = pytest.mark.slow


@pytest.fixture(params=["chromium", "firefox", "webkit"])
def coding_page(tmp_path, request):
    sync_api = pytest.importorskip("playwright.sync_api")
    project = tmp_path / "coding.ace"
    with closing(create_project(str(project), "Coding")) as conn:
        coder = list_coders(conn)[0]["id"]
        source = add_source(conn, "S1", "One sentence.", "row")
        folder = add_folder(conn, "Folder")
        # IDs in existing project files can contain CSS selector punctuation.
        quoted = 'folder"1'
        conn.execute("UPDATE codebook_code SET id = ? WHERE id = ?", (quoted, folder))
        code = add_code(conn, "Alpha", "#336699", parent_id=quoted)
        add_annotation(conn, source, coder, code, 0, 3, "One")

    base = "http://127.0.0.1:8080"
    app = create_app()
    with TestClient(app, base_url=base) as client, sync_api.sync_playwright() as playwright:
        app.state.project_path = str(project)
        app.state.coder_id = coder

        def serve(route):
            req = route.request
            response = client.request(
                req.method, req.url, content=req.post_data_buffer, headers=req.headers,
            )
            route.fulfill(status=response.status_code, headers=dict(response.headers),
                          body=response.content)

        with closing(getattr(playwright, request.param).launch()) as browser:
            page = browser.new_page()
            page.set_default_timeout(5000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route(base + "/**", serve)
            page.goto(base + "/code")
            page.locator(".ace-ht-row--code").wait_for()
            yield page
            assert not errors


def test_codebook_finds_parent_with_quoted_identifier(coding_page):
    assert coding_page.locator(".ace-ht-row--code").evaluate("""row => {
      const controller = window.AceHeadlessTreePreview.getController();
      const folder = document.querySelector('.ace-ht-row--folder');
      return folder !== null && controller.parentFolderRow(row) === folder;
    }""")


def test_unrelated_fragment_skips_note_setup(coding_page):
    writes = coding_page.evaluate("""() => {
      const drawer = document.getElementById('note-drawer');
      const observer = new MutationObserver(() => {});
      observer.observe(drawer, {attributeFilter: ['aria-hidden']});
      function load(elt) {
        elt.dispatchEvent(new CustomEvent('htmx:load', {bubbles: true, detail: {elt}}));
        return observer.takeRecords().length;
      }
      const unrelated = load(document.getElementById('code-sidebar'));
      const related = load(drawer);
      const parent = load(document.getElementById('text-panel'));
      observer.disconnect();
      return [unrelated, related, parent];
    }""")
    assert writes[0] == 0
    assert writes[1] > 0
    assert writes[2] > 0


def test_leaving_applied_codes_clears_highlight_without_rescanning_rows(coding_page):
    page = coding_page
    applied = page.locator(".ace-applied-code-row")
    applied.focus()
    assert "ace-applied-row--keyboard" in applied.get_attribute("class")
    focus_after_escape, scans = page.evaluate("""() => {
      const query = document.querySelectorAll;
      let scans = 0;
      document.querySelectorAll = function(selector) {
        if (selector.includes('.ace-applied-code-row')) scans++;
        return query.call(this, selector);
      };
      try {
        document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {
          key: 'Escape', bubbles: true, cancelable: true,
        }));
        const focusAfterEscape = document.activeElement.id;
        document.getElementById('code-search-input').focus();
        window.aceOpenNoteRead();
        document.getElementById('note-textarea').focus();
        window.aceCloseNote();
        return [focusAfterEscape, scans];
      } finally {
        document.querySelectorAll = query;
      }
    }""")
    assert focus_after_escape == "text-panel"
    assert scans == 0
    assert "ace-applied-row--keyboard" not in applied.get_attribute("class")
    assert applied.get_attribute("tabindex") == "0"
    applied.focus()
    assert "ace-applied-row--keyboard" in applied.get_attribute("class")

"""Tests for agreement page and API routes."""

import csv
import json
import shutil
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db.connection import create_project
from ace.models.annotation import add_annotation
from ace.models.codebook import add_code
from ace.models.source import add_source


@pytest.fixture()
def app():
    return create_app()


@pytest.fixture()
def client(app):
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture()
def client_with_agreement_files(tmp_path):
    """Client fixture with two pre-created .ace files ready for paths-based compute."""
    path_a = _make_ace_file(
        tmp_path / "alice.ace",
        "Project A",
        "Alice",
        sources=[("S1", "The cat sat on the mat"), ("S2", "Dogs are great pets")],
        codes=[("Positive", "#00AA00"), ("Negative", "#AA0000")],
        annotations=[
            (0, 0, 0, 7, "The cat"),
            (1, 0, 0, 8, "Dogs are"),
        ],
    )
    path_b = _make_ace_file(
        tmp_path / "bob.ace",
        "Project B",
        "Bob",
        sources=[("S1", "The cat sat on the mat"), ("S2", "Dogs are great pets")],
        codes=[("Positive", "#00AA00"), ("Negative", "#AA0000")],
        annotations=[
            (0, 0, 0, 7, "The cat"),
            (1, 1, 0, 8, "Dogs are"),
        ],
    )
    app = create_app()
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c, [str(path_a), str(path_b)]


def _make_ace_file(path, project_name, coder_name, sources, codes, annotations):
    """Create a .ace file with sources, codes, and annotations.

    sources: list of (display_id, content_text)
    codes: list of (name, colour)
    annotations: list of (source_index, code_index, start, end, text)
    """
    conn = create_project(str(path), project_name)

    # Rename default coder
    conn.execute("UPDATE coder SET name = ? WHERE name = 'default'", (coder_name,))
    conn.commit()

    coder_id = conn.execute("SELECT id FROM coder").fetchone()[0]

    source_ids = []
    for display_id, content_text in sources:
        sid = add_source(conn, display_id, content_text, "row")
        source_ids.append(sid)

    code_ids = []
    for name, colour in codes:
        cid = add_code(conn, name, colour)
        code_ids.append(cid)

    for src_idx, code_idx, start, end, text in annotations:
        add_annotation(
            conn,
            source_ids[src_idx],
            coder_id,
            code_ids[code_idx],
            start,
            end,
            text,
        )

    conn.close()
    return path


@pytest.fixture()
def ace_file_a(tmp_path):
    """First .ace file with coder Alice."""
    return _make_ace_file(
        tmp_path / "alice.ace",
        "Project A",
        "Alice",
        sources=[("S1", "The cat sat on the mat"), ("S2", "Dogs are great pets")],
        codes=[("Positive", "#00AA00"), ("Negative", "#AA0000")],
        annotations=[
            (0, 0, 0, 7, "The cat"),  # S1, Positive
            (1, 0, 0, 8, "Dogs are"),  # S2, Positive
        ],
    )


@pytest.fixture()
def ace_file_b(tmp_path):
    """Second .ace file with coder Bob, same sources."""
    return _make_ace_file(
        tmp_path / "bob.ace",
        "Project B",
        "Bob",
        sources=[("S1", "The cat sat on the mat"), ("S2", "Dogs are great pets")],
        codes=[("Positive", "#00AA00"), ("Negative", "#AA0000")],
        annotations=[
            (0, 0, 0, 7, "The cat"),  # S1, Positive (same as Alice)
            (1, 1, 0, 8, "Dogs are"),  # S2, Negative (different from Alice)
        ],
    )


# ── Page renders ──────────────────────────────────────────────────────


def test_agreement_page_renders(client):
    """GET /agreement returns the agreement template."""
    resp = client.get("/agreement")
    assert resp.status_code == 200
    assert "Inter-Coder Agreement" in resp.text
    assert "agreement-results" in resp.text


def test_agreement_picker_clears_cached_results_before_file_selection(client):
    """Picking a new file set must invalidate previous exports even if cancelled."""
    resp = client.get("/agreement")
    assert resp.status_code == 200
    assert 'fetch("/api/agreement/clear"' in resp.text
    assert "clearResponse.ok" in resp.text


def test_agreement_page_reviews_selected_files_before_compute(client):
    """Selected files are previewed and editable before computation starts."""
    resp = client.get("/agreement")

    assert resp.status_code == 200
    assert '"/api/agreement/preview"' in resp.text
    assert "data-agreement-remove" in resp.text
    assert "data-agreement-compute" in resp.text
    assert "_renderAgreementPreview" in resp.text
    assert "_startAgreementCompute" in resp.text


def test_agreement_preview_renders_review_without_computing(client_with_agreement_files):
    client, paths = client_with_agreement_files

    resp = client.post("/api/agreement/preview", data={"paths": json.dumps(paths)})

    assert resp.status_code == 200
    html = resp.text
    assert "Review selected files" in html
    assert "alice.ace" in html
    assert "bob.ace" in html
    assert "2 matched codes" in html
    assert "2 matched sources" in html
    assert "2 sources" in html
    assert "2 total codes" in html
    assert "2 annotations" in html
    assert "data-agreement-compute" in html
    assert 'aria-label="Remove alice.ace"' in html

    _assert_expired_export_page(client.get("/api/agreement/export/results"))
    _assert_expired_export_page(client.get("/api/agreement/export/raw"))


def _assert_expired_export_page(resp):
    assert resp.status_code == 400
    assert resp.headers.get("content-type", "").startswith("text/html")
    assert "Agreement results expired" in resp.text
    assert 'href="/agreement"' in resp.text
    assert "Choose files again" in resp.text


def test_agreement_preview_clears_stale_exports(client_with_agreement_files):
    client, paths = client_with_agreement_files
    client.post("/api/agreement/compute", data={"paths": json.dumps(paths)})
    assert client.get("/api/agreement/export/results").status_code == 200
    assert client.get("/api/agreement/export/raw").status_code == 200

    resp = client.post("/api/agreement/preview", data={"paths": json.dumps(paths)})

    assert resp.status_code == 200
    assert "Review selected files" in resp.text
    _assert_expired_export_page(client.get("/api/agreement/export/results"))
    _assert_expired_export_page(client.get("/api/agreement/export/raw"))


def test_agreement_clear_invalidates_in_flight_compute_worker(
    client, app, ace_file_a, ace_file_b
):
    """A superseded compute worker must not repopulate stale export data."""
    import ace.routes.api as api_mod

    orig_to_thread = api_mod.asyncio.to_thread

    async def stale_to_thread(fn, *args, **kwargs):
        if getattr(fn, "__name__", "") == "_run_agreement":
            api_mod._clear_agreement_cache(app.state)
            return fn(*args, **kwargs)
        return await orig_to_thread(fn, *args, **kwargs)

    api_mod.asyncio.to_thread = stale_to_thread
    try:
        resp = client.post(
            "/api/agreement/compute",
            data={"paths": json.dumps([str(ace_file_a), str(ace_file_b)])},
        )
    finally:
        api_mod.asyncio.to_thread = orig_to_thread

    assert resp.status_code == 204
    _assert_expired_export_page(client.get("/api/agreement/export/results"))
    _assert_expired_export_page(client.get("/api/agreement/export/raw"))


def test_replaced_worker_stops_at_next_source_checkpoint(client_with_agreement_files, monkeypatch):
    from ace.services import agreement_computer as computer
    from ace.services.agreement_loader import AgreementLoader
    from ace.services.agreement_types import MatchedSource

    client, paths = client_with_agreement_files
    entered, release = threading.Event(), threading.Event()
    visited = []
    original_build = AgreementLoader.build_dataset
    original_compute = computer.compute_agreement
    old_thread = []

    def build(loader):
        dataset = original_build(loader)
        if not old_thread:
            old_thread.append(threading.get_ident())
            dataset.sources = [MatchedSource(f"extra-{i}", str(i), "text") for i in range(1000)]
        return dataset

    def compute(dataset, progress_callback=None, **kwargs):
        def checkpoint(done, stage):
            if threading.get_ident() == old_thread[0]:
                visited.append(done)
                if done == 1:
                    entered.set()
                    assert release.wait(10)
            progress_callback(done, stage)
        return original_compute(dataset, progress_callback=checkpoint, **kwargs)

    monkeypatch.setattr(AgreementLoader, "build_dataset", build)
    monkeypatch.setattr(computer, "compute_agreement", compute)
    with ThreadPoolExecutor(max_workers=1) as pool:
        old = pool.submit(client.post, "/api/agreement/compute", data={"paths": json.dumps(paths)})
        try:
            assert entered.wait(5)
            assert client.post("/api/agreement/clear").status_code == 204
            assert client.post("/api/agreement/compute", data={"paths": json.dumps(paths)}).status_code == 200
            new_dataset = client.app.state.agreement_dataset
            new_progress = client.get("/api/agreement/progress").json()
        finally:
            release.set()
        assert old.result(timeout=10).status_code == 204
    assert visited == [0, 1]
    assert client.app.state.agreement_dataset is new_dataset
    assert client.get("/api/agreement/progress").json() == new_progress
    assert new_progress["done"] and not new_progress["error"]


@pytest.mark.parametrize("phase", ["loading", "rendering"])
def test_replacement_during_load_or_render_keeps_new_results(client_with_agreement_files, monkeypatch, phase):
    from ace.routes import api_support
    from ace.services.agreement_loader import AgreementLoader

    client, paths = client_with_agreement_files
    entered, release = threading.Event(), threading.Event()
    loaders = []
    old_thread = []
    old_loads = []
    original_add = AgreementLoader.add_file
    original_render = api_support._render_agreement_results

    def wait_for_replacement():
        entered.set()
        assert release.wait(10)

    def add(loader, path):
        if not old_thread:
            old_thread.append(threading.get_ident())
        if loader not in loaders:
            loaders.append(loader)
        result = original_add(loader, path)
        if threading.get_ident() == old_thread[0]:
            old_loads.append(path)
            if phase == "loading" and len(old_loads) == 1:
                wait_for_replacement()
        return result

    def render(*args):
        if phase == "rendering" and threading.get_ident() == old_thread[0]:
            wait_for_replacement()
        return original_render(*args)

    monkeypatch.setattr(AgreementLoader, "add_file", add)
    monkeypatch.setattr(api_support, "_render_agreement_results", render)
    with ThreadPoolExecutor(max_workers=1) as pool:
        old = pool.submit(client.post, "/api/agreement/compute", data={"paths": json.dumps(paths)})
        try:
            assert entered.wait(5)
            assert client.post("/api/agreement/compute", data={"paths": json.dumps(paths)}).status_code == 200
            replacement = client.app.state.agreement_loader
            exports = [client.get(f"/api/agreement/export/{kind}").content for kind in ("raw", "results")]
        finally:
            release.set()
        assert old.result(timeout=10).status_code == 204
    assert client.app.state.agreement_loader is replacement
    assert replacement.file_count == 2
    assert [client.get(f"/api/agreement/export/{kind}").content for kind in ("raw", "results")] == exports
    if phase == "loading":
        assert old_loads == paths[:1]


def test_completed_inputs_are_collectable_and_exports_unchanged(client_with_agreement_files, monkeypatch):
    import gc
    import weakref
    from ace.services.agreement_loader import AgreementLoader

    client, paths = client_with_agreement_files
    # Capture the previous retention policy as an output reference, then run
    # the real cleanup and verify only metadata and the matched dataset remain.
    with monkeypatch.context() as patch:
        patch.setattr(AgreementLoader, "release_extracted_data", lambda self: None, raising=False)
        assert client.post("/api/agreement/compute", data={"paths": json.dumps(paths)}).status_code == 200
        expected = [client.get(f"/api/agreement/export/{kind}").content for kind in ("raw", "results")]

    class ExtractedInput(dict):
        pass

    references = []
    original = AgreementLoader._extract_file_data

    def extract(*args):
        data = ExtractedInput(original(*args))
        references.append(weakref.ref(data))
        return data

    monkeypatch.setattr(AgreementLoader, "_extract_file_data", extract)
    assert client.post("/api/agreement/compute", data={"paths": json.dumps(paths)}).status_code == 200
    gc.collect()
    assert len(references) == 2 and all(ref() is None for ref in references)
    assert not any(source.content_text for source in client.app.state.agreement_dataset.sources)
    loader = client.app.state.agreement_loader
    assert loader.file_count == 2
    assert [f["filename"] for f in loader._files] == [Path(p).name for p in paths]
    assert [client.get(f"/api/agreement/export/{kind}").content for kind in ("raw", "results")] == expected


def test_agreement_preview_uses_form_paths_contract(client_with_agreement_files):
    client, paths = client_with_agreement_files

    resp = client.post("/api/agreement/preview", json={"paths": paths})

    assert resp.status_code == 200
    assert "Invalid file paths." in resp.text


def test_agreement_preview_hides_full_paths_in_visible_rows(client_with_agreement_files):
    client, paths = client_with_agreement_files

    resp = client.post("/api/agreement/preview", data={"paths": json.dumps(paths)})

    assert resp.status_code == 200
    visible_html = resp.text.split('<script id="ace-agreement-selected-paths"', 1)[0]
    for path in paths:
        assert path not in visible_html
    assert "ace-agreement-selected-paths" in resp.text


def test_agreement_preview_escapes_file_and_coder_text(client, tmp_path):
    path_a = _make_ace_file(
        tmp_path / "alice<&quotable>.ace",
        "Project A",
        "Alice <Lead>",
        sources=[("S1", "Shared text")],
        codes=[("Positive", "#00AA00")],
        annotations=[(0, 0, 0, 6, "Shared")],
    )
    path_b = _make_ace_file(
        tmp_path / "bob.ace",
        "Project B",
        "Bob & Co",
        sources=[("S1", "Shared text")],
        codes=[("Positive", "#00AA00")],
        annotations=[(0, 0, 0, 6, "Shared")],
    )

    resp = client.post(
        "/api/agreement/preview",
        data={"paths": json.dumps([str(path_a), str(path_b)])},
    )

    assert resp.status_code == 200
    visible_html = resp.text.split('<script id="ace-agreement-selected-paths"', 1)[0]
    assert "Alice &lt;Lead&gt;" in visible_html
    assert "Bob &amp; Co" in visible_html
    assert "alice&lt;&amp;quotable&gt;.ace" in visible_html
    assert "Alice <Lead>" not in visible_html
    assert "Bob & Co" not in visible_html


def test_agreement_preview_disables_compute_for_unmatched_set(client, tmp_path):
    path_a = _make_ace_file(
        tmp_path / "alice.ace",
        "Project A",
        "Alice",
        sources=[("S1", "Alpha only")],
        codes=[("Positive", "#00AA00")],
        annotations=[(0, 0, 0, 5, "Alpha")],
    )
    path_b = _make_ace_file(
        tmp_path / "bob.ace",
        "Project B",
        "Bob",
        sources=[("S2", "Beta only")],
        codes=[("Positive", "#00AA00")],
        annotations=[(0, 0, 0, 4, "Beta")],
    )

    resp = client.post(
        "/api/agreement/preview",
        data={"paths": json.dumps([str(path_a), str(path_b)])},
    )

    assert resp.status_code == 200
    assert "These files share no source texts" in resp.text
    assert "data-agreement-compute" in resp.text
    assert "disabled" in resp.text

def test_agreement_preview_rejects_ambiguous_duplicate_texts(client, tmp_path):
    """Independently imported duplicate texts cannot be matched: show the error."""
    dup = "Identical respondent text repeated by two separate sources."
    kwargs = dict(
        sources=[("S1", dup), ("S2", dup)],
        codes=[("Positive", "#00AA00")],
        annotations=[(0, 0, 0, 9, "Identical"), (1, 0, 0, 9, "Identical")],
    )
    path_a = _make_ace_file(tmp_path / "alice.ace", "Project A", "Alice", **kwargs)
    path_b = _make_ace_file(tmp_path / "bob.ace", "Project B", "Bob", **kwargs)

    resp = client.post(
        "/api/agreement/preview",
        data={"paths": json.dumps([str(path_a), str(path_b)])},
    )

    assert resp.status_code == 200
    assert "cannot be matched" in resp.text
    assert "disabled" in resp.text



def test_agreement_preview_shows_bad_file_error_and_disables_compute(
    client, ace_file_a, tmp_path
):
    bad_path = tmp_path / "not-ace.txt"
    bad_path.write_text("not a sqlite database", encoding="utf-8")

    resp = client.post(
        "/api/agreement/preview",
        data={"paths": json.dumps([str(ace_file_a), str(bad_path)])},
    )

    assert resp.status_code == 200
    assert "alice.ace" in resp.text
    assert "not-ace.txt" in resp.text
    assert "disabled" in resp.text


# ── Compute ───────────────────────────────────────────────────────────


def test_compute(client, ace_file_a, ace_file_b):
    """Compute with paths param returns metrics results."""
    paths = json.dumps([str(ace_file_a), str(ace_file_b)])
    resp = client.post("/api/agreement/compute", data={"paths": paths})
    assert resp.status_code == 200
    assert "Krippendorff" in resp.text
    assert "Positive" in resp.text
    assert "Negative" in resp.text
    assert "Overall (pooled)" in resp.text


def test_compute_returns_new_results_html(client_with_agreement_files):
    """Compute returns new minimalist results: title bar, context, table, references."""
    client, paths = client_with_agreement_files
    resp = client.post("/api/agreement/compute", data={"paths": json.dumps(paths)})
    assert resp.status_code == 200
    html = resp.text
    assert "ace-agreement-title-bar" in html
    assert "Summary CSV" in html
    assert "Raw data CSV" in html
    assert "ace-agreement-context" in html
    assert "Overall (pooled)" in html
    assert "ace-agreement-table" in html
    assert "ace-refs" in html
    assert "Krippendorff" in html
    # Smoke tests for new elements
    assert "ace-verdict" in html
    assert "ace-status" in html
    assert "Table 1:" in html
    assert "ace-section-heading" in html


def test_excluded_sources_open_agreement_warnings(client, tmp_path):
    paths = []
    for name, extra in (("alice", "Alice only"), ("bob", "Bob only")):
        path = _make_ace_file(
            tmp_path / f"{name}.ace", "Project", name,
            sources=[("shared", "Shared source text"), ("extra", extra)],
            codes=[("Theme", "#00AA00")],
            annotations=[(0, 0, 0, 6, "Shared")],
        )
        paths.append(str(path))

    response = client.post("/api/agreement/compute", data={"paths": json.dumps(paths)})
    assert response.status_code == 200
    assert "sources match across all files" in response.text
    assert '<details class="ace-agreement-warnings" open>' in response.text


def test_results_show_coders_and_filenames_without_full_paths(client_with_agreement_files):
    client, paths = client_with_agreement_files
    resp = client.post("/api/agreement/compute", data={"paths": json.dumps(paths)})
    assert resp.status_code == 200
    assert '<div class="ace-agreement-provenance"' in resp.text
    assert "<strong>Coders:</strong> Alice, Bob" in resp.text
    assert "<strong>Files:</strong> alice.ace, bob.ace" in resp.text
    assert all(path not in resp.text for path in paths)


def test_result_provenance_escapes_coder_and_filename(client, tmp_path):
    paths = []
    for filename, coder in (
        ('alice<script>.ace', '<img src=x onerror=alert(1)>'),
        ('bob.ace', 'Bob'),
    ):
        path = _make_ace_file(
            tmp_path / filename,
            "Project",
            coder,
            sources=[("S1", "Shared text")],
            codes=[("Theme", "#00AA00")],
            annotations=[(0, 0, 0, 6, "Shared")],
        )
        paths.append(str(path))

    resp = client.post("/api/agreement/compute", data={"paths": json.dumps(paths)})
    assert resp.status_code == 200
    provenance = resp.text.split('<div class="ace-agreement-provenance">', 1)[1].split("<!-- Warnings -->", 1)[0]
    assert "&lt;img src=x onerror=alert(1)&gt;" in provenance
    assert "alice&lt;script&gt;.ace" in provenance
    assert "<script>" not in provenance
    assert "<img" not in provenance


@pytest.mark.slow
@pytest.mark.parametrize("engine", ["chromium", "firefox", "webkit"])
def test_agreement_results_support_keyboard_sort_and_row_expansion(
    client_with_agreement_files, engine,
):
    """The rendered results remain operable without a pointing device."""
    sync_api = pytest.importorskip("playwright.sync_api")
    client, paths = client_with_agreement_files
    response = client.post("/api/agreement/compute", data={"paths": json.dumps(paths)})
    assert response.status_code == 200

    with sync_api.sync_playwright() as playwright:
        try:
            browser = getattr(playwright, engine).launch()
        except sync_api.Error as exc:
            if "Executable doesn't exist" in str(exc):
                pytest.skip(f"Playwright {engine} is not installed")
            raise
        try:
            page = browser.new_page()
            page.set_content(f'<div id="agreement-results">{response.text}</div>')
            page.add_script_tag(content=client.get("/static/js/agreement_results.js").text)
            page.evaluate("aceInitAgreementResults()")
            page.add_style_tag(path=str(Path(__file__).resolve().parents[1] / "src/ace/static/css/agreement.css"))
            header = page.locator('#per-code-table th[data-sort="code"]')
            button = header.locator("button")
            rows = page.locator("#per-code-table .ace-code-row")
            original = rows.evaluate_all("rows => rows.map(row => row.dataset.codeName)")
            # A sort or reset should add the rows back to the live table in one batch.
            page.locator("#per-code-table tbody").evaluate("""body => {
              window.rowBatches = [];
              new MutationObserver(records => {
                for (const record of records) {
                  if (record.addedNodes.length) window.rowBatches.push(record.addedNodes.length);
                }
              }).observe(body, {childList: true});
              for (const row of body.querySelectorAll('.ace-code-row')) {
                row.originalDetails = row.nextElementSibling;
              }
            }""")

            button.focus()
            page.keyboard.press("Enter")
            assert header.get_attribute("aria-sort") == "ascending"
            assert rows.evaluate_all("rows => rows.map(row => row.dataset.codeName)") == sorted(original)
            assert rows.evaluate_all("rows => rows.every(r => r.nextElementSibling === r.originalDetails)")
            page.keyboard.press("Space")
            assert header.get_attribute("aria-sort") == "descending"
            assert rows.evaluate_all("rows => rows.map(row => row.dataset.codeName)") == sorted(
                original, reverse=True,
            )
            assert rows.evaluate_all("rows => rows.every(r => r.nextElementSibling === r.originalDetails)")
            page.keyboard.press("Enter")
            assert header.get_attribute("aria-sort") == "none"
            assert rows.evaluate_all("rows => rows.map(row => row.dataset.codeName)") == original
            pair_count = 2 * len(original)
            assert page.evaluate("window.rowBatches") == [
                pair_count, pair_count, page.locator("#per-code-table tbody > tr").count(),
            ]

            row = rows.first
            caret = row.locator(".ace-expand-caret")
            assert caret.is_visible()
            assert caret.get_attribute("aria-hidden") == "true"
            collapsed_transform = caret.evaluate("el => getComputedStyle(el).transform")
            row.focus()
            page.keyboard.press("Enter")
            assert row.get_attribute("aria-expanded") == "true"
            assert row.evaluate("row => row.nextElementSibling.hidden") is False
            page.wait_for_function(
                "([element, previous]) => getComputedStyle(element).transform !== previous",
                arg=[caret.element_handle(), collapsed_transform],
            )
            page.keyboard.press("Space")
            assert row.get_attribute("aria-expanded") == "false"
            assert row.evaluate("row => row.nextElementSibling.hidden") is True
        finally:
            browser.close()


@pytest.mark.slow
@pytest.mark.parametrize("engine", ["chromium", "firefox", "webkit"])
def test_agreement_fallback_shows_server_message_safely(client, engine):
    sync_api = pytest.importorskip("playwright.sync_api")
    with sync_api.sync_playwright() as playwright:
        browser = getattr(playwright, engine).launch()
        try:
            page = browser.new_page()
            page.set_content(client.get("/agreement").text)
            page.evaluate("""() => {
              window.fetch = async (url) => {
                if (url === '/api/native/pick-files') {
                  return {ok: true, json: async () => ({paths: ['a.ace', 'b.ace']})};
                }
                if (url === '/api/agreement/clear') return {ok: true};
                return new Response('Could not read <img src=x onerror=alert(1)>', {
                  status: 503, headers: {'content-type': 'text/plain'}
                });
              };
              acePickAndCompute();
            }""")
            message = page.locator("#ace-agreement-error-message")
            message.wait_for()
            assert message.text_content() == "Could not read <img src=x onerror=alert(1)>"
            assert page.locator(".ace-agreement-error img").count() == 0
        finally:
            browser.close()


def test_compute_context_bar_counts_source_identities(client, tmp_path):
    """Context bar counts identities: matched once + unmatched distinct UUIDs.

    A and B are copies holding R1+R2; C is a third copy holding only R1. The
    context bar must read "1 of 2 sources" (R1 matched, R2 one unmatched
    identity), not "1 of 3" (file entries).
    """
    base = _make_ace_file(
        tmp_path / "ctx-base.ace",
        "Base",
        "Base",
        sources=[("R1", "The cat sat on the mat"), ("R2", "Dogs are great pets")],
        codes=[("Positive", "#00AA00")],
        annotations=[],
    )
    paths = []
    for name in ("Alice", "Bob", "Carol"):
        p = tmp_path / f"ctx-{name}.ace"
        shutil.copyfile(base, p)
        paths.append(p)

    # Third copy holds only R1.
    conn = sqlite3.connect(paths[2])
    sid = conn.execute("SELECT id FROM source WHERE display_id = 'R2'").fetchone()[0]
    conn.execute("DELETE FROM source_content WHERE source_id = ?", (sid,))
    conn.execute("DELETE FROM source WHERE id = ?", (sid,))
    conn.commit()
    conn.close()

    for p, name in zip(paths, ("Alice", "Bob", "Carol")):
        conn = sqlite3.connect(p)
        conn.row_factory = sqlite3.Row
        conn.execute("UPDATE coder SET name = ?", (name,))  # base renamed its coder already
        conn.commit()
        coder_id = conn.execute("SELECT id FROM coder WHERE name = ?", (name,)).fetchone()[0]
        code_id = conn.execute(
            "SELECT id FROM codebook_code WHERE name = 'Positive'"
        ).fetchone()[0]
        row = conn.execute(
            "SELECT s.id, sc.content_text FROM source s "
            "JOIN source_content sc ON sc.source_id = s.id WHERE s.display_id = 'R1'"
        ).fetchone()
        add_annotation(conn, row["id"], coder_id, code_id, 0, 7, row["content_text"][0:7])
        conn.close()

    resp = client.post(
        "/api/agreement/compute", data={"paths": json.dumps([str(p) for p in paths])}
    )
    assert resp.status_code == 200
    assert "1 of 2 sources" in resp.text
    assert "1 of 3 sources" not in resp.text


def test_compute_insufficient_files(client, ace_file_a):
    """Computing with < 2 paths returns error HTML (returns 200 so HTMX swaps it in)."""
    paths = json.dumps([str(ace_file_a)])
    resp = client.post("/api/agreement/compute", data={"paths": paths})
    assert resp.status_code == 200
    assert "at least" in resp.text.lower()
    # Error fragment must include the Choose different files button
    assert "Choose different files" in resp.text


# ── Progress endpoint ─────────────────────────────────────────────────


def test_agreement_progress_default_shape(client):
    """GET /api/agreement/progress returns the expected shape with sensible defaults."""
    resp = client.get("/api/agreement/progress")
    assert resp.status_code == 200
    data = resp.json()
    assert set(data.keys()) == {"percent", "stage", "done", "error"}
    assert isinstance(data["percent"], int)
    assert 0 <= data["percent"] <= 100
    assert isinstance(data["stage"], str)
    assert isinstance(data["done"], bool)
    # error is null or str
    assert data["error"] is None or isinstance(data["error"], str)


def test_agreement_progress_reflects_state(client, app):
    """Progress endpoint reads app.state.agreement_progress when set."""
    app.state.agreement_progress = {
        "percent": 42,
        "stage": "Computing agreement",
        "done": False,
        "error": None,
    }
    resp = client.get("/api/agreement/progress")
    assert resp.status_code == 200
    data = resp.json()
    assert data["percent"] == 42
    assert data["stage"] == "Computing agreement"
    assert data["done"] is False
    assert data["error"] is None


def test_agreement_progress_error_variant(client, app):
    """Progress endpoint surfaces the error field."""
    app.state.agreement_progress = {
        "percent": 0,
        "stage": "",
        "done": False,
        "error": "No shared sources",
    }
    resp = client.get("/api/agreement/progress")
    data = resp.json()
    assert data["error"] == "No shared sources"
    assert data["done"] is False


def test_compute_sets_progress_done_on_success(client, ace_file_a, ace_file_b):
    """A successful compute leaves progress marked done at 100%."""
    paths = json.dumps([str(ace_file_a), str(ace_file_b)])
    resp = client.post("/api/agreement/compute", data={"paths": paths})
    assert resp.status_code == 200
    prog = client.get("/api/agreement/progress").json()
    assert prog["done"] is True
    assert prog["percent"] == 100
    assert prog["error"] is None


def test_compute_error_sets_progress_error(client, ace_file_a):
    """A failed compute (insufficient files) leaves no error in progress (rejected early)."""
    paths = json.dumps([str(ace_file_a)])
    client.post("/api/agreement/compute", data={"paths": paths})
    # Invalid input rejected before the thread runs — progress stays whatever it was.
    resp = client.get("/api/agreement/progress")
    assert resp.status_code == 200
    data = resp.json()
    assert set(data.keys()) == {"percent", "stage", "done", "error"}


def test_compute_exception_yields_error_state_not_500(client, ace_file_a, ace_file_b, app):
    """An exception inside compute_agreement is caught by the worker catch-all:
    the route returns 200 with an error fragment and agreement_progress["error"]
    is set — never a 500 that leaves the poll bar spinning forever."""
    import ace.routes.api as api_mod
    import ace.services.agreement_computer as computer_mod

    def _boom(*args, **kwargs):
        raise RuntimeError("synthetic compute failure")

    orig = computer_mod.compute_agreement
    # The route imports compute_agreement locally, so patch the source module.
    computer_mod.compute_agreement = _boom
    try:
        paths = json.dumps([str(ace_file_a), str(ace_file_b)])
        resp = client.post("/api/agreement/compute", data={"paths": paths})
    finally:
        computer_mod.compute_agreement = orig

    assert resp.status_code == 200, "expected 200 with error fragment, got 500"
    assert "Choose different files" in resp.text
    prog = client.get("/api/agreement/progress").json()
    assert prog["error"], "agreement_progress['error'] should be set on failure"
    assert prog["done"] is False


def test_compute_runs_off_thread(client, ace_file_a, ace_file_b, app):
    """Compute runs in a worker thread (asyncio.to_thread), not on the event loop.

    We instrument asyncio.to_thread so that when it is asked to run the agreement
    worker, it records the call. If the route runs compute synchronously on the
    event loop instead, the instrumented to_thread is never invoked and the test
    fails.
    """
    import asyncio

    real_to_thread = asyncio.to_thread
    calls = []

    async def spy_to_thread(fn, *args, **kwargs):
        calls.append(getattr(fn, "__name__", repr(fn)))
        return await real_to_thread(fn, *args, **kwargs)

    # Patch the asyncio.to_thread name looked up by the route module.
    import ace.routes.api as api_mod

    orig = api_mod.asyncio.to_thread
    api_mod.asyncio.to_thread = spy_to_thread
    try:
        paths = json.dumps([str(ace_file_a), str(ace_file_b)])
        resp = client.post("/api/agreement/compute", data={"paths": paths})
        assert resp.status_code == 200
    finally:
        api_mod.asyncio.to_thread = orig

    # The route must have delegated to a worker via to_thread.
    assert any(name == "_run_agreement" for name in calls), (
        f"agreement_compute did not offload to a thread (to_thread calls: {calls})"
    )


def test_compute_missing_paths(client):
    """Computing with no paths param returns an HTMX-swappable error fragment."""
    resp = client.post("/api/agreement/compute")
    assert resp.status_code == 200
    assert "Invalid file paths." in resp.text


# ── Export ────────────────────────────────────────────────────────────


def test_export_csv(client, ace_file_a, ace_file_b):
    """Export returns CSV with per-code metrics after compute."""
    paths = json.dumps([str(ace_file_a), str(ace_file_b)])
    client.post("/api/agreement/compute", data={"paths": paths})

    resp = client.get("/api/agreement/export/results")
    assert resp.status_code == 200
    assert resp.headers.get("content-type", "").startswith("text/csv")
    assert "Positive" in resp.text
    assert "Negative" in resp.text
    assert "percent_agreement" in resp.text


def test_export_summary_csv_has_metadata_and_overall(client_with_agreement_files):
    """Summary CSV includes metadata columns, n_sources column, and Overall row."""
    client, paths = client_with_agreement_files
    client.post("/api/agreement/compute", data={"paths": json.dumps(paths)})
    resp = client.get("/api/agreement/export/results")
    assert resp.status_code == 200
    reader = csv.DictReader(StringIO(resp.text))
    rows = list(reader)
    assert reader.fieldnames[:4] == ["export_date", "files", "coders", "code"]
    assert "n_sources" in reader.fieldnames
    assert "n_coded_positions" in reader.fieldnames
    assert any(row["code"] == "Overall" for row in rows)


def test_export_raw_data_csv(client_with_agreement_files):
    """Raw data CSV has correct columns and content-type."""
    client, paths = client_with_agreement_files
    client.post("/api/agreement/compute", data={"paths": json.dumps(paths)})
    resp = client.get("/api/agreement/export/raw")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/csv")
    reader = csv.DictReader(StringIO(resp.text))
    rows = list(reader)
    assert reader.fieldnames == [
        "export_date",
        "coders",
        "n_sources",
        "n_codes",
        "source_id",
        "start_offset",
        "end_offset",
        "coder_id",
        "code_name",
        "source_key",
    ]
    assert rows
    assert all(row["source_key"] for row in rows)


def test_cold_agreement_exports_show_recovery_page(client):
    _assert_expired_export_page(client.get("/api/agreement/export/results"))
    _assert_expired_export_page(client.get("/api/agreement/export/raw"))

    references = client.get("/api/agreement/export/references")
    methodology = client.get("/api/agreement/export/methodology")
    assert references.status_code == 200
    assert methodology.status_code == 200


def test_clear_agreement_cache_invalidates_cached_exports(client_with_agreement_files):
    """Clear endpoint removes old computed data before choosing a replacement set."""
    client, paths = client_with_agreement_files
    client.post("/api/agreement/compute", data={"paths": json.dumps(paths)})
    assert client.get("/api/agreement/export/results").status_code == 200
    assert client.get("/api/agreement/export/raw").status_code == 200

    resp = client.post("/api/agreement/clear")
    assert resp.status_code == 204

    assert client.get("/api/agreement/export/results").status_code == 400
    assert client.get("/api/agreement/export/raw").status_code == 400


def test_failed_agreement_compute_invalidates_cached_exports(client_with_agreement_files):
    """A failed replacement compute must not leave previous exports live."""
    client, paths = client_with_agreement_files
    client.post("/api/agreement/compute", data={"paths": json.dumps(paths)})
    assert client.get("/api/agreement/export/results").status_code == 200
    assert client.get("/api/agreement/export/raw").status_code == 200

    resp = client.post("/api/agreement/compute", data={"paths": json.dumps(paths[:1])})
    assert resp.status_code == 200
    assert "Select at least 2" in resp.text

    assert client.get("/api/agreement/export/results").status_code == 400
    assert client.get("/api/agreement/export/raw").status_code == 400


def test_missing_paths_compute_invalidates_cached_exports(client_with_agreement_files):
    """Missing form data must still clear old agreement exports."""
    client, paths = client_with_agreement_files
    client.post("/api/agreement/compute", data={"paths": json.dumps(paths)})
    assert client.get("/api/agreement/export/results").status_code == 200
    assert client.get("/api/agreement/export/raw").status_code == 200

    resp = client.post("/api/agreement/compute")
    assert resp.status_code == 200
    assert "Invalid file paths." in resp.text

    assert client.get("/api/agreement/export/results").status_code == 400
    assert client.get("/api/agreement/export/raw").status_code == 400


@pytest.fixture(params=["chromium", "firefox", "webkit"])
def agreement_browser(client_with_agreement_files, request):
    from urllib.parse import urlsplit

    sync_api = pytest.importorskip("playwright.sync_api")
    client, paths = client_with_agreement_files

    def serve(route):
        req = route.request
        path = urlsplit(req.url).path
        if path == "/api/native/pick-files":
            return route.fulfill(json={"paths": paths})
        response = client.request(
            req.method, path, content=req.post_data_buffer,
            headers={"content-type": req.headers.get("content-type", "")},
        )
        route.fulfill(status=response.status_code, body=response.content,
                      content_type=response.headers.get("content-type", "text/plain"))

    with sync_api.sync_playwright() as playwright:
        browser = getattr(playwright, request.param).launch()
        try:
            page = browser.new_page()
            page.set_default_timeout(5000)
            page.route("**/*", serve)
            page.goto("http://127.0.0.1:8080/agreement")
            yield page
        finally:
            browser.close()


@pytest.mark.slow
def test_agreement_can_retry_a_superseded_preview(
    agreement_browser, client_with_agreement_files, monkeypatch,
):
    from ace.routes import api_agreement

    page = agreement_browser
    client, _ = client_with_agreement_files
    preview = api_agreement._run_agreement_preview

    def superseded(paths):
        result = preview(paths)
        # A different window starts a comparison before this preview returns.
        assert client.post("/api/agreement/clear").status_code == 204
        return result

    with monkeypatch.context() as patch:
        patch.setattr(api_agreement, "_run_agreement_preview", superseded)
        with page.expect_response("**/api/agreement/preview") as response:
            page.locator("[data-agreement-pick-start]").click()
        assert response.value.status == 204
        page.wait_for_function(
            "document.querySelector('#agreement-results').dataset.agreementPreviewPending === 'false'"
        )
        assert page.locator("#ace-agreement-title").is_visible()
        assert "out of date" in page.locator(".ace-agreement-error").inner_text()
        assert client.app.state.agreement_fingerprints is None

    page.get_by_role("button", name="Choose files again").click()
    page.locator("[data-agreement-compute]").wait_for()
    assert page.locator("[data-agreement-compute]").is_enabled()


@pytest.mark.slow
@pytest.mark.parametrize("delayed,status", [
    ("native/pick-files", 200),
    ("agreement/clear", 204),
    ("agreement/clear", 503),
    ("agreement/preview", 503),
])
def test_back_during_file_selection_releases_only_the_old_picker(
    agreement_browser, client_with_agreement_files, delayed, status,
):
    page = agreement_browser
    _, paths = client_with_agreement_files
    page.locator("[data-agreement-pick-start]").click()
    compute = page.locator("[data-agreement-compute]")
    compute.click()
    different = page.locator("[data-agreement-pick-results]")
    different.wait_for()

    # Back restores the review while the next selection is still in flight.
    previous = []
    url = f"**/api/{delayed}"
    page.route(url, lambda route: previous.append(route), times=1)
    with page.expect_request(url):
        different.click()
    page.go_back()
    choose = page.locator("[data-agreement-choose-again]")
    choose.wait_for()
    assert choose.is_enabled()

    requests = []
    page.on("request", lambda req: requests.append(req.url.rsplit("/api/", 1)[-1]))
    current = []
    picker = "**/api/native/pick-files"
    page.route(picker, lambda route: current.append(route))
    with page.expect_request(picker):
        if delayed == "agreement/clear":
            page.keyboard.press("f")
        else:
            choose.click()

    # A late selection or error must not replace the review or unlock the new picker.
    with page.expect_response(url) as stale:
        if delayed == "native/pick-files":
            previous[0].fulfill(json={"paths": paths[::-1]})
        else:
            previous[0].fulfill(status=status)
    assert stale.value.status == status
    page.keyboard.press("f")
    assert choose.is_disabled()
    with page.expect_response("**/api/agreement/preview"):
        current[0].fulfill(json={"paths": paths})
    assert len(current) == 1
    compute.click()
    different.wait_for()
    assert requests.count("agreement/clear") == 1
    assert requests.count("agreement/preview") == 1


@pytest.mark.slow
def test_agreement_failed_comparison_stops_polling_and_restores_review(agreement_browser):
    page = agreement_browser
    picks, polls = [], []

    def record(request):
        if request.url.endswith("/api/native/pick-files"):
            picks.append(request)
        if request.url.endswith("/api/agreement/progress"):
            polls.append(request)

    page.on("request", record)
    page.route("**/api/agreement/progress", lambda route: route.fulfill(json={"percent": 10}))
    page.route("**/api/agreement/compute", lambda route: route.fulfill(status=503, body="Failed"))
    page.evaluate("() => { acePickAndCompute(); acePickAndCompute(); }")
    compute = page.locator("[data-agreement-compute]")
    compute.click()
    page.locator("#ace-agreement-progress-label.is-error").wait_for()
    assert len(picks) == 1
    assert set(page.evaluate("history.state")) == {"aceAgreement", "key", "kind"}
    count = len(polls)
    page.wait_for_timeout(850)
    assert len(polls) == count
    page.evaluate("history.back()")
    compute.wait_for()
    assert compute.is_enabled()


@pytest.mark.parametrize("change", ["none", "edit", "replace", "rollback", "legacy", "missing-trigger"])
def test_preview_reuses_only_unchanged_sources(client_with_agreement_files, monkeypatch, change):
    from ace.services.agreement_loader import AgreementLoader

    client, paths = client_with_agreement_files
    reads = []
    original = AgreementLoader._read_sources

    def track(self, conn):
        reads.append(self._preview)
        return original(self, conn)

    monkeypatch.setattr(AgreementLoader, "_read_sources", track)
    data = {"paths": json.dumps(paths)}
    if change == "legacy":
        with sqlite3.connect(paths[0]) as conn:
            conn.execute("DROP TABLE ace_cache_revision")
        conn.close()
    assert client.post("/api/agreement/preview", data=data).status_code == 200
    assert reads == [True, True]
    if change in {"edit", "rollback"}:
        conn = sqlite3.connect(paths[0])
        conn.execute("UPDATE source_content SET content_text=content_text || '!'")
        if change == "edit":
            conn.commit()
        else:
            conn.rollback()
        conn.close()
    elif change == "missing-trigger":
        with sqlite3.connect(paths[0]) as conn:
            conn.execute("DROP TRIGGER ace_track_source_content_update")
            conn.execute("UPDATE source_content SET content_text=content_text || '!'")
        conn.close()
    elif change == "replace":
        replacement = Path(paths[0]).with_suffix(".copy")
        shutil.copyfile(paths[0], replacement)
        replacement.replace(paths[0])
    result = client.post("/api/agreement/compute", data=data)
    assert result.status_code == 200
    assert reads == [True, True] + ([False] if change in {"edit", "replace", "legacy", "missing-trigger"} else [])
    assert client.app.state.agreement_fingerprints is None
    if change in {"edit", "missing-trigger"}:
        assert client.app.state.agreement_result is None
    else:
        assert client.app.state.agreement_result is not None

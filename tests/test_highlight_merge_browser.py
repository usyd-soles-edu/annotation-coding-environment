"""Browser regressions for coding highlights and linked sentences."""

from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db.connection import create_project
from ace.models.annotation import add_annotation
from ace.models.codebook import add_code
from ace.models.project import list_coders
from ace.models.source import add_source


def _serve_from_test_client(client, route):
    request = route.request
    url = urlsplit(request.url)
    path = url.path + (f"?{url.query}" if url.query else "")
    headers = {
        key: value for key, value in request.headers.items()
        if key.lower() not in {"host", "content-length"}
    }
    response = client.request(
        request.method, path, content=request.post_data_buffer, headers=headers,
    )
    route.fulfill(
        status=response.status_code,
        headers=dict(response.headers), body=response.content,
    )


@pytest.mark.slow
@pytest.mark.parametrize("engine", ["chromium", "firefox", "webkit"])
@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
def test_linked_sentence_highlight_fades_without_moving_focus(tmp_path, engine, motion):
    sync_api = pytest.importorskip("playwright.sync_api")
    project = tmp_path / "linked.ace"
    conn = create_project(str(project), "Linked highlight")
    coder_id = list_coders(conn)[0]["id"]
    text = "\n\n".join(f"Paragraph {i} has a sentence." for i in range(80))
    add_source(conn, "S1", text, "row")
    conn.close()

    app = create_app()
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        app.state.project_path = str(project)
        app.state.coder_id = coder_id
        with sync_api.sync_playwright() as playwright:
            browser = getattr(playwright, engine).launch()
            try:
                page = browser.new_page(reduced_motion=motion)
                page.route("http://127.0.0.1:8080/**",
                           lambda route: _serve_from_test_client(client, route))
                # Sample only the fade out. An entrance transition must not
                # mask a highlight that disappears in one frame.
                page.add_init_script("""document.addEventListener('DOMContentLoaded', () => {
                    const sentence = document.querySelector('.ace-flash-sentence');
                    const colours = [];
                    function sample() {
                        const colour = getComputedStyle(sentence).backgroundColor;
                        const active = sentence.classList.contains('ace-flash-sentence');
                        if (active) colours[0] = colour;
                        else if (colour !== colours.at(-1)) colours.push(colour);
                        if (active || sentence.getAnimations().length) {
                            requestAnimationFrame(sample);
                        } else {
                            window.flashColours = colours;
                        }
                    }
                    sample();
                })""")
                offset = text.index("Paragraph 60") + 3
                page.goto(f"http://127.0.0.1:8080/code?index=0&highlight={offset}")
                page.wait_for_function("window.flashColours", timeout=5000)
                colours = page.evaluate("window.flashColours")
                assert colours[0] != colours[-1]
                assert colours[-1] == "rgba(0, 0, 0, 0)"
                if motion == "reduce":
                    assert len(colours) == 2
                else:
                    assert len(colours) > 2
                focused = page.locator(".ace-sentence--focused")
                assert focused.inner_text() == "Paragraph 60 has a sentence."
                sync_api.expect(focused).to_be_in_viewport()
            finally:
                browser.close()


@pytest.mark.slow
@pytest.mark.parametrize("engine", ["chromium", "firefox", "webkit"])
def test_single_source_highlights_survive_apply_undo_redo_without_a_map(tmp_path, engine):
    sync_api = pytest.importorskip("playwright.sync_api")
    project = tmp_path / "single.ace"
    conn = create_project(str(project), "Single source")
    coder_id = list_coders(conn)[0]["id"]
    add_source(conn, "S1", "One sentence.", "row")
    code_id = add_code(conn, "Alpha", "#336699")
    conn.close()

    with TestClient(create_app(), base_url="http://127.0.0.1:8080") as client:
        client.app.state.project_path = str(project)
        client.app.state.coder_id = coder_id
        with sync_api.sync_playwright() as playwright:
            browser = getattr(playwright, engine).launch()
            try:
                page = browser.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.route("http://127.0.0.1:8080/**",
                           lambda route: _serve_from_test_client(client, route))
                page.goto("http://127.0.0.1:8080/code")
                page.locator(".ace-ht-row--code").first.wait_for()
                assert page.locator("#ace-sources-data").count() == 0
                page.locator(".ace-sentence").click()
                highlight = page.locator(f"#ace-hl-overlay rect.ace-hl-{code_id}")
                count = page.locator(f'.ace-ht-row[data-item-id="{code_id}"] .ace-ht-count')
                for key, expected in (("1", 1), ("z", 0), ("Shift+z", 1)):
                    page.keyboard.press(key)
                    sync_api.expect(count).to_have_text("1" if expected else "")
                    sync_api.expect(highlight).to_have_count(expected)
                page.reload()
                sync_api.expect(highlight).to_have_count(1)
                sync_api.expect(count).to_have_text("1")
                assert errors == []
            finally:
                browser.close()


def _highlight_geometry(tmp_path, engine, text, *, fractional_line_height=False):
    sync_api = pytest.importorskip("playwright.sync_api")
    project = tmp_path / "long-highlight.ace"
    conn = create_project(str(project), "Long highlight")
    coder_id = list_coders(conn)[0]["id"]
    source_id = add_source(conn, "S1", text, "row")
    code_id = add_code(conn, "Example", "#336699")
    add_annotation(conn, source_id, coder_id, code_id, 0, len(text), text)
    conn.close()

    app = create_app()
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        app.state.project_path = str(project)
        app.state.coder_id = coder_id
        with sync_api.sync_playwright() as playwright:
            browser = getattr(playwright, engine).launch()
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 800})

                page.route("http://127.0.0.1:8080/**",
                           lambda route: _serve_from_test_client(client, route))
                page.goto("http://127.0.0.1:8080/code")
                rects = page.locator(f"#ace-hl-overlay rect.ace-hl-{code_id}")
                page.wait_for_function(
                    "expected => document.querySelectorAll(expected).length >= 1",
                    arg=f"#ace-hl-overlay rect.ace-hl-{code_id}",
                )
                if fractional_line_height:
                    page.locator(".ace-text-body").evaluate(
                        "el => el.style.lineHeight = '35.5px'"
                    )
                    page.evaluate(
                        "() => new Promise(resolve => requestAnimationFrame(() => "
                        "requestAnimationFrame(() => requestAnimationFrame(resolve))))"
                    )
                geometry = rects.evaluate_all("""elements => elements.map(el => ({
                    y: Number(el.getAttribute('y')),
                    width: Number(el.getAttribute('width')),
                    height: Number(el.getAttribute('height')),
                    rx: Number(el.getAttribute('rx')),
                    ry: Number(el.getAttribute('ry')),
                }))""")
                return geometry
            finally:
                browser.close()


@pytest.mark.slow
@pytest.mark.parametrize("engine", ["chromium", "firefox", "webkit"])
def test_long_cross_paragraph_highlight_has_no_block_rectangles(tmp_path, engine):
    text = "\n\n".join(f"Short sentence {i}." for i in range(150))
    geometry = _highlight_geometry(tmp_path, engine, text)

    assert len(geometry) == 150
    assert all(0 < rect["width"] < 300 for rect in geometry)
    assert all(0 < rect["height"] <= 40 for rect in geometry)


@pytest.mark.slow
@pytest.mark.parametrize("engine", ["chromium", "firefox", "webkit"])
def test_wrapped_highlight_uses_uniform_rounded_bands(tmp_path, engine):
    text = ("A long sentence with enough words to wrap across the reading column. " * 5).strip()
    text += "\n\nA separate paragraph."
    geometry = _highlight_geometry(tmp_path, engine, text, fractional_line_height=True)
    heights = [rect["height"] for rect in geometry]
    gaps = [next_rect["y"] - rect["y"] - rect["height"]
            for rect, next_rect in zip(geometry, geometry[1:])]

    assert len(geometry) >= 5
    # Every line (including single-line trailing paragraph) shares a uniform compact height.
    assert max(heights) - min(heights) <= 1, heights
    assert max(heights) < 34, heights
    assert all(rect["rx"] == 2 and rect["ry"] == 2 for rect in geometry)
    # Clean breathing room between wrapped lines, larger gap at paragraph break.
    assert all(gap > 0 for gap in gaps), gaps
    assert max(gaps) > min(gaps) + 8, gaps


@pytest.mark.slow
@pytest.mark.parametrize("engine", ["chromium", "firefox", "webkit"])
def test_gutter_shows_dots_for_each_coded_sentence(tmp_path, engine):
    sync_api = pytest.importorskip("playwright.sync_api")
    project = tmp_path / "overlap-gutter.ace"
    conn = create_project(str(project), "Overlap gutter")
    coder_id = list_coders(conn)[0]["id"]
    text = (
        "First short. Second short.\n\n"
        "Overlap sentence with enough words to wrap across multiple lines inside the reading column."
    )
    source_id = add_source(conn, "S1", text, "row")
    code_a = add_code(conn, "Heat", "#2F80C1")
    code_b = add_code(conn, "Policy", "#C77800")
    add_annotation(conn, source_id, coder_id, code_a, 0, 12, "First short.")
    second_start = text.index("Second short.")
    add_annotation(conn, source_id, coder_id, code_b, second_start, second_start + 13, "Second short.")
    overlap_start = text.index("Overlap")
    add_annotation(conn, source_id, coder_id, code_a, overlap_start, len(text), text[overlap_start:])
    add_annotation(conn, source_id, coder_id, code_b, overlap_start, len(text), text[overlap_start:])
    for name in ("Cost", "Risk"):
        extra = add_code(conn, name, "#008855")
        add_annotation(conn, source_id, coder_id, extra, overlap_start, len(text), text[overlap_start:])
    conn.close()

    app = create_app()
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        app.state.project_path = str(project)
        app.state.coder_id = coder_id
        with sync_api.sync_playwright() as playwright:
            try:
                browser = getattr(playwright, engine).launch()
            except sync_api.Error as exc:
                if "Executable doesn't exist" in str(exc):
                    pytest.skip(f"Playwright {engine} is not installed")
                raise
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.route("http://127.0.0.1:8080/**",
                           lambda route: _serve_from_test_client(client, route))
                page.goto("http://127.0.0.1:8080/code")
                page.locator("#ace-overlap-gutter .ace-overlap-dots").first.wait_for()
                clusters = page.locator("#ace-overlap-gutter .ace-overlap-dots").evaluate_all(
                    """els => els.map(el => ({
                        count: el.querySelectorAll('.ace-overlap-dot').length,
                        title: el.getAttribute('title') || '',
                    }))"""
                )
                assert len(clusters) == 2
                # Two short coded sentences on line 1 merge into one dot cluster (no overlap).
                assert clusters[0]["count"] == 2
                assert "Heat" in clusters[0]["title"]
                assert "Policy" in clusters[0]["title"]
                # Wrapped multi-coded sentence renders once beside its first line.
                assert clusters[1]["count"] == 3
                assert page.locator(".ace-overlap-dots").nth(1).evaluate("""group =>
                    [...group.querySelectorAll('.ace-overlap-dot')].every(dot => {
                        const r = dot.getBoundingClientRect();
                        return document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2) === dot;
                    })""")
                assert "Heat" in clusters[1]["title"]
                assert "Policy" in clusters[1]["title"]

                first_dot = page.locator("#ace-overlap-gutter .ace-overlap-dot").first
                first_dot.hover()
                page.locator("#ace-hl-overlay rect.ace-code-preview").first.wait_for()
                assert page.locator(".ace-applied-code-row.is-code-preview").count() == 1
                page.mouse.move(0, 0)
                page.wait_for_function(
                    "document.querySelectorAll('#ace-hl-overlay rect.ace-code-preview').length === 0"
                )
            finally:
                browser.close()


@pytest.mark.slow
@pytest.mark.parametrize("engine", ["chromium", "firefox", "webkit"])
def test_dense_navigation_inserts_highlights_in_one_batch(tmp_path, engine):
    sync_api = pytest.importorskip("playwright.sync_api")
    project = tmp_path / "dense-highlights.ace"
    conn = create_project(str(project), "Dense highlights")
    coder_id = list_coders(conn)[0]["id"]
    add_source(conn, "S1", "A short uncoded source.", "row")
    sentence = "A short coded sentence. "
    text = sentence * 150
    source_id = add_source(conn, "S2", text, "row")
    code_id = add_code(conn, "Example", "#336699")
    for i in range(150):
        start = i * len(sentence)
        add_annotation(conn, source_id, coder_id, code_id,
                       start, start + 7, text[start:start + 7])
    conn.close()

    app = create_app()
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        app.state.project_path = str(project)
        app.state.coder_id = coder_id
        with sync_api.sync_playwright() as playwright:
            browser = getattr(playwright, engine).launch()
            try:
                page = browser.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))

                page.route("http://127.0.0.1:8080/**",
                           lambda route: _serve_from_test_client(client, route))
                page.goto("http://127.0.0.1:8080/code?index=0")
                page.evaluate("""() => {
                    window.__overlayWrites = [];
                    const append = Node.prototype.appendChild;
                    Node.prototype.appendChild = function (node) {
                        if (this.id === 'ace-hl-overlay') {
                            window.__overlayWrites.push({
                                type: node.nodeType,
                                children: node.childNodes.length,
                            });
                        }
                        return append.call(this, node);
                    };
                }""")

                page.evaluate("window.aceNavigate(1)")
                page.wait_for_function("""() =>
                    window.__aceCurrentIndex === 1 &&
                    !document.body.dataset.aceNavigating
                """)
                page.wait_for_function("""() =>
                    document.querySelectorAll('#ace-hl-overlay rect[data-ace-hl="1"]').length >= 150
                """)
                writes = page.evaluate("window.__overlayWrites")
                rects = page.locator('#ace-hl-overlay rect[data-ace-hl="1"]').evaluate_all(
                    "els => els.map(el => [Number(el.getAttribute('width')), Number(el.getAttribute('height'))])"
                )
                assert not errors, errors
                assert writes and all(write["type"] == 11 and write["children"] >= 150
                                      for write in writes), writes
                assert len(rects) >= 150
                assert all(width > 0 and height > 0 for width, height in rects)
            finally:
                browser.close()


@pytest.mark.slow
@pytest.mark.parametrize("engine", ["chromium", "firefox", "webkit"])
def test_paragraph_index_is_shared_and_rebuilt_for_each_overlay(tmp_path, engine):
    sync_api = pytest.importorskip("playwright.sync_api")
    project = tmp_path / "paragraph-index.ace"
    conn = create_project(str(project), "Paragraph index")
    coder_id = list_coders(conn)[0]["id"]
    text = "\n\n".join(
        (f"Paragraph {i}. " + "Café 🐨 and long wrapped text. " * 8).rstrip()
        for i in range(12)
    )
    source_id = add_source(conn, "S1", text, "row")
    add_source(conn, "S2", "Another source.\n\nFresh paragraph geometry.", "row")
    code_id = add_code(conn, "Example", "#336699")
    add_annotation(conn, source_id, coder_id, code_id, 0, len(text), text)
    for i in range(12):
        start = text.index(f"Paragraph {i}.")
        add_annotation(conn, source_id, coder_id, code_id, start, start + 80, text[start:start + 80])
    conn.close()

    # Expose the real drawing functions only in this test response. The
    # production bundle keeps these helpers private to its IIFE.
    script = (Path(__file__).parents[1] / "src/ace/static/js/bridge.js").read_text(encoding="utf-8")
    end = script.rindex("})();")
    script = script[:end] + """
      window.__testOverlays = {paint: _paintSvg, flash: _renderFlashRects,
        preview: _renderAppliedCodePreviewRects, clear: _clearAppliedCodePreview};
    """ + script[end:]

    app = create_app()
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        app.state.project_path = str(project)
        app.state.coder_id = coder_id
        with sync_api.sync_playwright() as playwright:
            browser = getattr(playwright, engine).launch()
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))

                def serve(route):
                    if urlsplit(route.request.url).path == "/static/js/bridge.js":
                        route.fulfill(status=200, content_type="application/javascript", body=script)
                    else:
                        _serve_from_test_client(client, route)

                page.route("http://127.0.0.1:8080/**", serve)
                page.goto("http://127.0.0.1:8080/code")
                page.wait_for_function("window.__testOverlays && document.querySelector('#ace-hl-overlay rect')")
                page.evaluate("""() => {
                    const original = Element.prototype.getBoundingClientRect;
                    Element.prototype.getBoundingClientRect = function () {
                        const rect = original.call(this);
                        if (!this.classList.contains('ace-para-break')) return rect;
                        return {top: rect.top, get bottom() {
                            window.__paragraphBottomReads++;
                            return rect.bottom;
                        }};
                    };
                }""")

                def inspect_overlays():
                    result = page.evaluate("""() => {
                        const annotations = JSON.parse(document.getElementById('ace-ann-data').dataset.annotations);
                        const count = document.querySelectorAll('.ace-para-break').length;
                        const geometry = selector => Array.from(document.querySelectorAll(selector), el =>
                            ['x', 'y', 'width', 'height'].map(name => Number(el.getAttribute(name))));
                        const last = document.querySelector('.ace-sentence:last-child');
                        const lastLine = Array.from(last.getClientRects()).at(-1);
                        const overlayTop = document.getElementById('ace-hl-overlay').getBoundingClientRect().top;
                        const output = {count, lastBottom: Math.floor(lastLine.bottom - overlayTop)};
                        for (const [kind, selector] of [
                            ['paint', 'rect[data-ace-hl="1"]'],
                            ['flash', 'rect.ace-flash'], ['preview', 'rect.ace-code-preview']
                        ]) {
                            window.__paragraphBottomReads = 0;
                            if (kind === 'preview') window.__testOverlays.clear();
                            window.__testOverlays[kind](annotations);
                            output[kind] = {reads: window.__paragraphBottomReads, rects: geometry(selector)};
                        }
                        return output;
                    }""")
                    assert result["count"] > 0
                    assert max(y + h for _, y, _, h in result["paint"]["rects"]) >= result["lastBottom"] - 1
                    for kind in ("paint", "flash", "preview"):
                        assert result[kind]["reads"] == result["count"], result
                        assert result[kind]["rects"] == result["paint"]["rects"]
                        assert all(width > 0 and 0 < height < 50
                                   for _, _, width, height in result[kind]["rects"])
                    return result["paint"]["rects"]

                before = inspect_overlays()
                page.set_viewport_size({"width": 1000, "height": 800})
                page.wait_for_function("document.documentElement.clientWidth === 1000")
                resized = inspect_overlays()
                assert resized != before
                page.locator("#text-panel").click(position={"x": 5, "y": 5})
                page.keyboard.press("n")
                page.wait_for_function("document.documentElement.dataset.aceNoteOpen === '1'")
                page.evaluate("() => Promise.all(document.getAnimations().map(a => a.finished))")
                notes = inspect_overlays()
                assert page.locator("#note-drawer").is_visible()
                page.evaluate("window.aceNavigate(1)")
                page.wait_for_function("window.__aceCurrentIndex === 1 && !document.body.dataset.aceNavigating")
                assert page.locator('rect[data-ace-hl="1"]').count() == 0
                page.evaluate("window.aceNavigate(0)")
                page.wait_for_function("window.__aceCurrentIndex === 0 && !document.body.dataset.aceNavigating")
                assert inspect_overlays() == notes
                assert not errors, errors
            finally:
                browser.close()

import json
import re
import shutil

import sqlite3

import pytest

from fastapi.testclient import TestClient

from ace.app import create_app

from ace.db.connection import create_project

from ace.models.annotation import AnnotationWriteBusyError

from ace.models.codebook import add_code

from ace.models.project import list_coders

from ace.models.source import add_source

@pytest.fixture()
def client_with_sources(tmp_path):
    """Create a project with 3 sources, 2 codes, and a coder."""
    app = create_app()
    db_path = tmp_path / "test.ace"
    conn = create_project(str(db_path), "Test Project")

    # create_project auto-creates a "default" coder
    coders = list_coders(conn)
    coder_id = coders[0]["id"]

    # Add sources
    add_source(conn, "S001", "First document content for coding.", "row")
    add_source(conn, "S002", "Second document with different text.", "row")
    add_source(conn, "S003", "Third document for testing purposes.", "row")

    # Add codes
    add_code(conn, "Theme A", "#BF6030")
    add_code(conn, "Theme B", "#30A64E")

    conn.close()

    with TestClient(app, raise_server_exceptions=False) as client:
        app.state.project_path = str(db_path)
        app.state.coder_id = coder_id
        yield client, coder_id


@pytest.fixture()
def client_with_sources_no_codes(tmp_path):
    """Create a project with sources and a coder, but no codes."""
    app = create_app()
    db_path = tmp_path / "test.ace"
    conn = create_project(str(db_path), "Test Project")

    coders = list_coders(conn)
    coder_id = coders[0]["id"]

    add_source(conn, "S001", "First document content for coding.", "row")
    add_source(conn, "S002", "Second document with different text.", "row")

    conn.close()

    with TestClient(app, raise_server_exceptions=False) as client:
        app.state.project_path = str(db_path)
        app.state.coder_id = coder_id
        yield client


@pytest.fixture()
def client_with_codes(tmp_path):
    """Like client_with_sources but also returns code IDs and db_path."""
    app = create_app()
    db_path = tmp_path / "test.ace"
    conn = create_project(str(db_path), "Test Project")

    coders = list_coders(conn)
    coder_id = coders[0]["id"]

    add_source(conn, "S001", "First document content for coding.", "row")
    add_source(conn, "S002", "Second document with different text.", "row")

    code_a = add_code(conn, "Theme A", "#BF6030")
    code_b = add_code(conn, "Theme B", "#30A64E")

    conn.close()

    with TestClient(app, raise_server_exceptions=False) as client:
        app.state.project_path = str(db_path)
        app.state.coder_id = coder_id
        # Visit the coding page once to auto-create assignments
        client.get("/code")
        yield client, coder_id, code_a, code_b, str(db_path)


def _count_active_annotations(client, db_path: str, source_index: int) -> int:
    """Count non-deleted annotations on the source at source_index."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        source_row = conn.execute(
            "SELECT id FROM source ORDER BY sort_order LIMIT 1 OFFSET ?",
            (source_index,),
        ).fetchone()
        assert source_row is not None, f"no source at index {source_index}"
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM annotation "
            "WHERE source_id = ? AND deleted_at IS NULL",
            (source_row["id"],),
        ).fetchone()
        return row["n"]
    finally:
        conn.close()


def _active_annotation_ranges(db_path: str, source_index: int) -> list[tuple[int, int]]:
    """Return [(start_offset, end_offset), ...] for active annotations, ordered by start."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        source_row = conn.execute(
            "SELECT id FROM source ORDER BY sort_order LIMIT 1 OFFSET ?",
            (source_index,),
        ).fetchone()
        rows = conn.execute(
            "SELECT start_offset, end_offset FROM annotation "
            "WHERE source_id = ? AND deleted_at IS NULL "
            "ORDER BY start_offset",
            (source_row["id"],),
        ).fetchall()
        return [(r["start_offset"], r["end_offset"]) for r in rows]
    finally:
        conn.close()


def _latest_id_by_name(db_path: str, name: str, kind: str) -> str:
    """Return the id of the most-recently-created row matching name+kind."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT id FROM codebook_code "
        "WHERE name = ? AND kind = ? AND deleted_at IS NULL "
        "ORDER BY created_at DESC LIMIT 1",
        (name, kind),
    ).fetchone()
    conn.close()
    assert row is not None, f"no {kind} named {name!r} found in {db_path}"
    return row["id"]


def _extract_folder_id(_html: str, name: str, db_path: str) -> str:
    """Resolve a folder's id via the database (HTML markup is Task 6)."""
    return _latest_id_by_name(db_path, name, "folder")


def _create_folder(client, name: str, db_path: str) -> str:
    """POST /api/codes/folder and return the new folder id."""
    r = client.post(
        "/api/codes/folder",
        data={"name": name, "current_index": 0},
    )
    assert r.status_code == 200, r.text
    return _latest_id_by_name(db_path, name, "folder")


def _add_test_code(
    client, name: str, db_path: str, parent_id: str | None = None,
) -> str:
    """POST /api/codes and return the new code id."""
    data = {"name": name, "current_index": 0}
    if parent_id is not None:
        data["parent_id"] = parent_id
    r = client.post("/api/codes", data=data)
    assert r.status_code == 200, r.text
    return _latest_id_by_name(db_path, name, "code")


def _sort_orders_at_root(db_path: str) -> dict[str, int]:
    """Return {code_id: sort_order} for every active code at root scope."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, sort_order FROM codebook_code "
        "WHERE deleted_at IS NULL AND parent_id IS NULL AND kind = 'code'"
    ).fetchall()
    conn.close()
    return {r["id"]: r["sort_order"] for r in rows}


def _sort_orders_in_folder(db_path: str, folder_id: str) -> dict[str, int]:
    """Return {code_id: sort_order} for every active code parented to folder."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, sort_order FROM codebook_code "
        "WHERE deleted_at IS NULL AND parent_id = ? AND kind = 'code'",
        (folder_id,),
    ).fetchall()
    conn.close()
    return {r["id"]: r["sort_order"] for r in rows}


def _code_colours(db_path: str, code_ids: list[str]) -> dict[str, str]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    placeholders = ",".join("?" * len(code_ids))
    rows = conn.execute(
        f"SELECT id, colour FROM codebook_code WHERE id IN ({placeholders})",
        code_ids,
    ).fetchall()
    conn.close()
    return {r["id"]: r["colour"] for r in rows}


@pytest.fixture()
def client_with_two_sentences(tmp_path):
    """Project with a single source containing two adjacent sentences + 1 code.

    The source text splits into exactly two sentences so the merge branch
    (apply same code to an adjacent sentence) is reachable.
    """
    app = create_app()
    db_path = tmp_path / "test.ace"
    conn = create_project(str(db_path), "Test Project")

    coders = list_coders(conn)
    coder_id = coders[0]["id"]

    add_source(conn, "S001", "First sentence here. Second sentence now.", "row")
    code_a = add_code(conn, "Theme A", "#BF6030")

    conn.close()

    with TestClient(app, raise_server_exceptions=False) as client:
        app.state.project_path = str(db_path)
        app.state.coder_id = coder_id
        client.get("/code")
        yield client, coder_id, code_a, str(db_path)


def test_sidebar_has_brand_and_nav_has_source(client_with_sources):
    """Sidebar shows the ACE wordmark strip, nav shows flag button."""
    client, _ = client_with_sources
    resp = client.get("/code")
    assert resp.status_code == 200
    html = resp.text
    assert 'class="ace-sidebar-strip"' in html
    assert 'class="ace-sidebar-strip-mark"' in html
    assert ">ACE</a>" in html
    assert 'aria-label="Toggle flag (Shift+F)"' in html


def test_annotate(client_with_codes):
    """POST /api/code/apply creates annotation and returns updated HTML."""
    client, coder_id, code_a, _, db_path = client_with_codes
    resp = client.post(
        "/api/code/apply",
        data={
            "code_id": code_a,
            "current_index": 0,
            "start_offset": 0,
            "end_offset": 5,
            "selected_text": "First",
        },
    )
    assert resp.status_code == 200
    # Annotation routes return OOB-only responses with HX-Reswap: none —
    # bridge.js refreshes highlights inside the existing #text-panel
    # without a primary swap, so the response carries no text-panel HTML.
    assert resp.headers.get("HX-Reswap") == "none"
    assert "text-panel" not in resp.text
    # OOB blobs that drive the in-place client-side update.
    assert 'id="ace-ann-data"' in resp.text
    assert 'id="ace-applied-codes-panel"' in resp.text

    # Verify annotation exists in the DB
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM annotation WHERE deleted_at IS NULL"
    ).fetchall()
    conn.close()
    assert len(rows) == 1
    assert rows[0]["selected_text"] == "First"


def test_annotation_only_response_does_not_resplit_text(client_with_codes, monkeypatch):
    client, _, code_a, _, _ = client_with_codes

    def unexpected_split(*_args, **_kwargs):
        raise AssertionError("Annotation-only response re-segmented source text")

    monkeypatch.setattr("ace.services.text_splitter.split_into_units", unexpected_split)
    resp = client.post(
        "/api/code/apply",
        data={
            "code_id": code_a,
            "current_index": 0,
            "start_offset": 0,
            "end_offset": 5,
            "selected_text": "First",
        },
    )
    assert resp.status_code == 200
    assert 'id="ace-ann-data"' in resp.text
    assert 'id="ace-applied-codes-panel"' in resp.text


def test_flag_response_does_not_resplit_text(client_with_codes, monkeypatch):
    client, _, _, _, _ = client_with_codes

    def unexpected_split(*_args, **_kwargs):
        raise AssertionError("Flag response re-segmented source text")

    monkeypatch.setattr("ace.services.text_splitter.split_into_units", unexpected_split)
    resp = client.post("/api/code/flag", data={"source_index": "0"})
    assert resp.status_code == 200
    assert resp.headers["HX-Reswap"] == "none"
    assert resp.headers["X-ACE-Flagged"] == "1"
    assert 'id="text-panel"' not in resp.text


def test_annotate_reports_retryable_write_contention(
    client_with_codes, monkeypatch
):
    client, _, code_a, _, db_path = client_with_codes

    def busy(*_args, **_kwargs):
        raise AnnotationWriteBusyError("simulated write contention")

    monkeypatch.setattr("ace.models.annotation.add_annotation_merging", busy)

    resp = client.post(
        "/api/code/apply",
        data={
            "code_id": code_a,
            "current_index": 0,
            "start_offset": 0,
            "end_offset": 5,
            "selected_text": "First",
        },
    )

    assert resp.status_code == 200
    assert resp.headers.get("HX-Reswap") == "none"
    assert "ACE is busy saving another change" in resp.text
    assert "Try applying the code again" in resp.text
    assert "ace-statusbar-event--err" in resp.text
    assert _count_active_annotations(client, db_path, 0) == 0


def test_delete_annotation(client_with_codes):
    """POST /api/code/delete-annotation soft-deletes an annotation."""
    client, coder_id, code_a, _, db_path = client_with_codes

    # First create an annotation
    client.post(
        "/api/code/apply",
        data={
            "code_id": code_a,
            "current_index": 0,
            "start_offset": 0,
            "end_offset": 5,
            "selected_text": "First",
        },
    )

    # Get the annotation ID
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    ann = conn.execute(
        "SELECT id FROM annotation WHERE deleted_at IS NULL"
    ).fetchone()
    ann_id = ann["id"]
    conn.close()

    # Delete it
    resp = client.post(
        "/api/code/delete-annotation",
        data={"annotation_id": ann_id, "current_index": 0},
    )
    assert resp.status_code == 200
    assert resp.headers.get("HX-Reswap") == "none"
    assert "text-panel" not in resp.text

    # Verify soft-deleted in DB
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    active = conn.execute(
        "SELECT * FROM annotation WHERE deleted_at IS NULL"
    ).fetchall()
    deleted = conn.execute(
        "SELECT * FROM annotation WHERE deleted_at IS NOT NULL"
    ).fetchall()
    conn.close()
    assert len(active) == 0
    assert len(deleted) == 1


def test_undo_after_annotate(client_with_codes):
    """Undo reverses the last annotation."""
    client, coder_id, code_a, _, db_path = client_with_codes

    # Create annotation
    client.post(
        "/api/code/apply",
        data={
            "code_id": code_a,
            "current_index": 0,
            "start_offset": 0,
            "end_offset": 5,
            "selected_text": "First",
        },
    )

    # Undo
    resp = client.post(
        "/api/undo",
        data={"current_index": 0},
    )
    assert resp.status_code == 200
    assert 'id="code-sidebar"' not in resp.text

    # Verify annotation is now soft-deleted
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    active = conn.execute(
        "SELECT * FROM annotation WHERE deleted_at IS NULL"
    ).fetchall()
    conn.close()
    assert len(active) == 0


def test_redo_after_undo(client_with_codes):
    """Redo restores the undone annotation."""
    client, coder_id, code_a, _, db_path = client_with_codes

    # Create annotation
    client.post(
        "/api/code/apply",
        data={
            "code_id": code_a,
            "current_index": 0,
            "start_offset": 0,
            "end_offset": 5,
            "selected_text": "First",
        },
    )

    # Undo
    client.post("/api/undo", data={"current_index": 0})

    # Redo
    resp = client.post("/api/redo", data={"current_index": 0})
    assert resp.status_code == 200

    # Verify annotation is active again
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    active = conn.execute(
        "SELECT * FROM annotation WHERE deleted_at IS NULL"
    ).fetchall()
    conn.close()
    assert len(active) == 1
    assert active[0]["selected_text"] == "First"


def test_undo_endpoint_pops_undo_stack(client_with_codes):
    """POST /api/undo runs the inverse mutation and returns 200 with OOB swap."""
    client, _coder_id, code_id, _, _db_path = client_with_codes
    # Apply a code to source 0 — record_add fires automatically inside the route
    resp = client.post("/api/code/apply", data={
        "current_index": 0, "code_id": code_id,
        "start_offset": 0, "end_offset": 5, "selected_text": "First",
    })
    assert resp.status_code == 200

    # Now undo
    resp = client.post("/api/undo", data={"current_index": 0})
    assert resp.status_code == 200
    assert 'id="ace-statusbar-event"' in resp.text
    assert 'id="ace-notification-receipt"' in resp.text
    assert "Undid add code" in resp.text


def test_same_source_annotation_undo_redo_leave_text_panel_intact(client_with_codes):
    client, _coder_id, code_id, _, _db_path = client_with_codes
    applied = client.post("/api/code/apply", data={
        "current_index": 0, "code_id": code_id,
        "start_offset": 0, "end_offset": 5, "selected_text": "First",
    })
    assert applied.status_code == 200

    for path in ("/api/undo", "/api/redo"):
        response = client.post(path, data={"current_index": 0})
        assert response.status_code == 200
        assert response.headers.get("HX-Reswap") == "none"
        assert 'id="text-panel"' not in response.text
        assert 'id="ace-ann-data"' in response.text
        assert 'id="ace-sources-data"' not in response.text
        assert 'data-source-patch-count="' in response.text


def test_undo_endpoint_empty_stack_returns_status(client_with_codes):
    """POST /api/undo on empty stack returns 'Nothing to undo' AND signals the
    client not to perform a primary swap. Without HX-Reswap=none, HTMX would
    receive an OOB-only response and replace #text-panel with empty content.
    """
    client, _coder_id, _code_id, _, _db_path = client_with_codes
    resp = client.post("/api/undo", data={"current_index": 0})
    assert resp.status_code == 200
    assert "Nothing to undo" in resp.text
    assert "ace-statusbar-event--ok-sticky" in resp.text
    assert "ace-notification-receipt--ok-sticky" in resp.text
    assert resp.headers.get("HX-Reswap") == "none"

    resp = client.post("/api/redo", data={"current_index": 0})
    assert resp.status_code == 200
    assert "Nothing to redo" in resp.text
    assert "ace-statusbar-event--ok-sticky" in resp.text
    assert "ace-notification-receipt--ok-sticky" in resp.text
    assert resp.headers.get("HX-Reswap") == "none"


def test_old_code_undo_endpoint_removed(client_with_codes):
    """POST /api/code/undo no longer exists."""
    client, _coder_id, _code_id, _, _db_path = client_with_codes
    resp = client.post("/api/code/undo", data={"current_index": 0})
    assert resp.status_code == 404


def test_undo_annotation_delete_includes_flash_script(client_with_codes):
    """Undoing an annotation_delete returns a flash OOB script targeting #ace-undo-flash.

    Locks the wire so future changes to the flash plumbing don't silently regress.
    HTMX 2.x silently drops OOB swaps whose target is missing, so this also
    indirectly guards the placeholder in coding.html.
    """
    import sqlite3 as _sqlite3

    client, _coder_id, code_id, _, db_path = client_with_codes

    # Apply a code, then look up its annotation id
    client.post("/api/code/apply", data={
        "current_index": 0, "code_id": code_id,
        "start_offset": 0, "end_offset": 5, "selected_text": "First",
    })
    conn = _sqlite3.connect(db_path)
    conn.row_factory = _sqlite3.Row
    ann_id = conn.execute(
        "SELECT id FROM annotation WHERE deleted_at IS NULL"
    ).fetchone()["id"]
    conn.close()

    # Delete the annotation (records annotation_delete on the undo stack)
    client.post("/api/code/delete-annotation", data={
        "annotation_id": ann_id, "current_index": 0,
    })

    # Undo the delete — response should include the flash OOB script
    resp = client.post("/api/undo", data={"current_index": 0})
    assert resp.status_code == 200
    assert 'id="ace-undo-flash"' in resp.text
    assert 'hx-swap-oob="outerHTML"' in resp.text
    assert "_flashAnnotation" in resp.text
    assert ann_id in resp.text


def test_undo_cross_source_includes_navigate_trigger(client_with_codes):
    """Undo of an annotation made on a different source emits HX-Trigger: ace-navigate."""
    import json as _json

    client, _coder_id, code_id, _, _db_path = client_with_codes

    # Apply on source 0
    client.post("/api/code/apply", data={
        "current_index": 0, "code_id": code_id,
        "start_offset": 0, "end_offset": 5, "selected_text": "First",
    })

    # Undo from source 1 (different) — fixture has 2 sources, so index 1 is the
    # "other" source the user has navigated to.
    resp = client.post("/api/undo", data={"current_index": 1})
    assert resp.status_code == 200
    trigger = resp.headers.get("HX-Trigger", "")
    assert "ace-navigate" in trigger
    data = _json.loads(trigger)
    assert data["ace-navigate"]["index"] == 0


def test_navigation_undo_interleaves_between_cross_source_annotations(client_with_codes):
    """Navigation should sit in the same undo sequence as coding actions."""
    import json as _json

    client, _coder_id, code_id, _, db_path = client_with_codes

    client.post("/api/code/apply", data={
        "current_index": 0, "code_id": code_id,
        "start_offset": 0, "end_offset": 5, "selected_text": "First",
    })
    nav = client.post("/api/navigation", data={"from_index": 0, "to_index": 1})
    assert nav.status_code == 204
    client.post("/api/code/apply", data={
        "current_index": 1, "code_id": code_id,
        "start_offset": 0, "end_offset": 6, "selected_text": "Second",
    })

    first = client.post("/api/undo", data={"current_index": 1})
    assert first.status_code == 200
    assert "ace-navigate" not in first.headers.get("HX-Trigger", "")

    second = client.post("/api/undo", data={"current_index": 1})
    assert second.status_code == 200
    trigger = _json.loads(second.headers.get("HX-Trigger", "{}"))
    assert trigger["ace-navigate"]["index"] == 0

    third = client.post("/api/undo", data={"current_index": 0})
    assert third.status_code == 200
    assert _count_active_annotations(client, db_path, 0) == 0
    assert _count_active_annotations(client, db_path, 1) == 0


def test_navigation_redo_replays_source_jump(client_with_codes):
    """Redo should move forward through the source navigation entry."""
    import json as _json

    client, _coder_id, _code_id, _, _db_path = client_with_codes

    assert client.post("/api/navigation", data={"from_index": 0, "to_index": 1}).status_code == 204
    undo = client.post("/api/undo", data={"current_index": 1})
    assert _json.loads(undo.headers["HX-Trigger"])["ace-navigate"]["index"] == 0

    redo = client.post("/api/redo", data={"current_index": 0})
    assert _json.loads(redo.headers["HX-Trigger"])["ace-navigate"]["index"] == 1


def test_htmx_navigation_renders_next_source_and_open_note_drawer(client_with_codes):
    client, _coder_id, _code_id, _, _db_path = client_with_codes
    response = client.post(
        "/api/navigation",
        data={
            "from_index": 0,
            "to_index": 1,
            "note_open": "true",
            "history_mode": "push",
        },
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    assert 'id="text-panel"' in response.text
    assert "Second document with different text." in response.text
    assert 'id="ace-right-inspector"' in response.text
    assert 'id="note-drawer"' in response.text
    assert 'aria-hidden="false"' in response.text
    assert 'id="note-textarea"' in response.text
    assert 'id="ace-sources-data"' in response.text
    assert 'id="code-sidebar"' not in response.text
    trigger = json.loads(response.headers["HX-Trigger"])["ace-navigate"]
    assert trigger == {
        "index": 1, "total": 2, "history": "push", "from_index": 0,
    }


def test_navigation_reuses_unchanged_source_snapshot(client_with_codes):
    client, _coder_id, _code_id, _, _db_path = client_with_codes
    page = client.get("/code")
    snapshot = re.search(r'data-snapshot-version="([0-9a-f]{64})"', page.text)
    assert snapshot is not None

    headers = {
        "HX-Request": "true",
        "X-Ace-Sources-Snapshot": snapshot.group(1),
        "X-Ace-Counts-Dirty": "1",
    }
    response = client.post(
        "/api/navigation",
        data={"from_index": 0, "to_index": 1},
        headers=headers,
    )
    assert response.status_code == 200
    assert "Second document with different text." in response.text
    assert 'id="ace-sources-data"' not in response.text
    assert 'data-count-refresh-version="1"' in response.text

    # A change in another tab must still refresh the cached project-wide grid.
    client.post("/api/code/flag", data={"source_index": 0})
    changed = client.post(
        "/api/navigation",
        data={"from_index": 1, "to_index": 0},
        headers=headers,
    )
    assert 'id="ace-sources-data"' in changed.text
    assert '"flagged": true' in changed.text
    assert re.search(r'data-snapshot-version="([0-9a-f]{64})"', changed.text).group(1) != snapshot.group(1)


def test_navigation_refreshes_only_affected_queries_after_external_commit(
    client_with_codes, monkeypatch
):
    client, coder_id, _code_id, _, db_path = client_with_codes
    from ace.routes import pages

    original = pages._global_coding_context
    scans = 0

    def counted_global_context(conn, selected_coder, project_path=None):
        nonlocal scans
        scans += 1
        return original(conn, selected_coder, project_path)

    monkeypatch.setattr(pages, "_global_coding_context", counted_global_context)
    headers = {"HX-Request": "true"}
    first = client.post(
        "/api/navigation", data={"from_index": 0, "to_index": 1}, headers=headers
    )
    second = client.post(
        "/api/navigation", data={"from_index": 1, "to_index": 0}, headers=headers
    )
    assert first.status_code == second.status_code == 200
    assert scans == 1

    # This writer represents another tab or desktop runtime. The observer
    # must notice the commit even though the current app did not perform it.
    with sqlite3.connect(db_path) as other_runtime:
        other_runtime.execute(
            "UPDATE assignment SET flagged = 1 WHERE coder_id = ? "
            "AND source_id = (SELECT source_id FROM assignment "
            "WHERE coder_id = ? ORDER BY rowid LIMIT 1)",
            (coder_id, coder_id),
        )
    third = client.post(
        "/api/navigation", data={"from_index": 0, "to_index": 1}, headers=headers
    )
    assert third.status_code == 200
    assert scans == 1
    assert '"flagged": true' in third.text
    with sqlite3.connect(db_path) as other_runtime:
        other_runtime.execute("UPDATE source SET display_id='Revised' WHERE display_id='S001'")
    fourth = client.post(
        "/api/navigation", data={"from_index": 1, "to_index": 0}, headers=headers
    )
    assert "Revised" in fourth.text
    assert scans == 2


@pytest.mark.parametrize("observer", ["navigation", "cues", "both"])
def test_navigation_cache_closes_before_standalone_project_copy(tmp_path, observer):
    project = tmp_path / "checkpoint.ace"
    conn = create_project(project, "Checkpoint")
    coder_id = list_coders(conn)[0]["id"]
    source_id = add_source(conn, "S1", "Source text.", "row")
    if observer == "cues":
        # Navigation normally creates this assignment on first visit.
        from ace.models.assignment import ensure_assignments

        ensure_assignments(conn, coder_id)
    conn.close()

    app = create_app()
    with TestClient(app) as client:
        app.state.project_path = str(project)
        app.state.coder_id = coder_id
        if observer in {"navigation", "both"}:
            navigation = client.post(
                "/api/navigation",
                data={"from_index": 0, "to_index": 0},
                headers={"HX-Request": "true"},
            )
            assert navigation.status_code == 200
        if observer in {"cues", "both"}:
            app.state.coding_context_cache.get_code_cues(str(project), "Source text")
        other_runtime = sqlite3.connect(project)
        try:
            edit = other_runtime.execute(
                "UPDATE assignment SET flagged = 1 "
                "WHERE source_id = ? AND coder_id = ?",
                (source_id, coder_id),
            )
            assert edit.rowcount == 1
            other_runtime.commit()
        finally:
            other_runtime.close()

    # The documented backup boundary is project close or graceful app exit.
    # The observer must close so a copy of the .ace file alone is current.
    copied_project = tmp_path / "standalone-copy.ace"
    shutil.copyfile(project, copied_project)
    with sqlite3.connect(copied_project) as copied:
        flagged = copied.execute(
            "SELECT flagged FROM assignment WHERE source_id = ? AND coder_id = ?",
            (source_id, coder_id),
        ).fetchone()[0]
    assert flagged == 1


def test_popstate_navigation_does_not_add_undo_entry(client_with_codes):
    client, _coder_id, _code_id, _, _db_path = client_with_codes
    response = client.post(
        "/api/navigation",
        data={"from_index": 0, "to_index": 1, "record_undo": "false", "history_mode": "none"},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    assert json.loads(response.headers["HX-Trigger"])["ace-navigate"]["history"] == "none"
    undo = client.post("/api/undo", data={"current_index": 1})
    assert "ace-navigate" not in undo.headers.get("HX-Trigger", "")


@pytest.mark.parametrize(
    ("from_index", "to_index"),
    [(-1, 0), (0, -1), (2, 0), (0, 2)],
)
def test_navigation_rejects_out_of_range_indices(
    client_with_codes, from_index, to_index
):
    client, _coder_id, _code_id, _, _db_path = client_with_codes

    resp = client.post(
        "/api/navigation",
        data={"from_index": from_index, "to_index": to_index},
    )

    assert resp.status_code == 400


def test_flag_source(client_with_sources):
    """POST /api/code/flag toggles the flagged status."""
    client, _ = client_with_sources
    # Visit /code first so assignments are auto-created
    client.get("/code")

    # Flag source 0
    resp = client.post(
        "/api/code/flag",
        data={"source_index": "0"},
    )
    assert resp.status_code == 200
    assert "flagged" in resp.text.lower()

    # Flag again to unflag
    resp = client.post(
        "/api/code/flag",
        data={"source_index": "0"},
    )
    assert resp.status_code == 200


def test_flag_source_toggle_roundtrip(client_with_codes):
    """Flagging twice returns to unflagged."""
    client, coder_id, _, _, db_path = client_with_codes

    # Flag
    client.post("/api/code/flag", data={"source_index": "0"})

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT flagged FROM assignment WHERE coder_id = ? ORDER BY rowid LIMIT 1",
        (coder_id,),
    ).fetchone()
    assert row["flagged"] == 1
    conn.close()

    # Unflag
    client.post("/api/code/flag", data={"source_index": "0"})

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT flagged FROM assignment WHERE coder_id = ? ORDER BY rowid LIMIT 1",
        (coder_id,),
    ).fetchone()
    assert row["flagged"] == 0
    conn.close()


def test_undo_does_not_set_x_ace_toast_and_announces_via_live_region(client_with_codes):
    """Undo action announces to the polite live region (and the status bar 'ok' channel)."""
    client, _coder_id, code_a, _code_b, _db_path = client_with_codes
    # Create an annotation we can undo
    client.post(
        "/api/code/apply",
        data={
            "code_id": code_a,
            "current_index": 0,
            "start_offset": 0,
            "end_offset": 5,
            "selected_text": "First",
        },
    )
    resp = client.post("/api/undo", data={"current_index": 0})
    assert resp.status_code == 200
    assert "X-ACE-Toast" not in resp.headers
    assert 'id="ace-live-region"' in resp.text
    assert "Undid add code" in resp.text


def test_flag_does_not_set_x_ace_toast_and_announces_via_live_region(client_with_codes):
    """Flag action is silent in the status bar but announces to the polite live region."""
    client, _coder_id, _code_a, _code_b, _db_path = client_with_codes
    resp = client.post("/api/code/flag", data={"source_index": "0"})
    assert resp.status_code == 200
    assert "X-ACE-Toast" not in resp.headers
    assert 'id="ace-live-region"' in resp.text
    assert "Source flagged" in resp.text


def test_counter_chip_is_static(client_with_codes):
    """Counter span stays visible but has no onclick or ⚇ glyph."""
    client, coder_id, _, _, _ = client_with_codes
    client.cookies.set("coder_id", coder_id)
    body = client.get("/code").text

    # Static text still present in flag row
    assert 'class="ace-nav-counter"' in body
    # Clickable affordance gone
    assert "aceToggleGrid" not in body
    assert "\u2687" not in body


def test_annotate_refreshes_grid(client_with_codes):
    """Annotation responses send only the changed source and code counts."""
    import re
    client, coder_id, code_a, _, _ = client_with_codes
    client.cookies.set("coder_id", coder_id)

    resp = client.post(
        "/api/code/apply",
        data={
            "code_id": code_a,
            "current_index": 0,
            "start_offset": 0,
            "end_offset": 5,
            "selected_text": "First",
        },
    )
    assert resp.status_code == 200
    # Annotation apply omits project-wide source and code payloads.
    assert 'id="code-sidebar"' not in resp.text
    assert 'id="ace-sources-data"' not in resp.text
    assert 'data-source-patch-index="0"' in resp.text
    assert 'data-source-patch-count="1"' in resp.text
    assert f'data-code-patch-id="{code_a}"' in resp.text
    assert 'data-code-patch-count="1"' in resp.text


def test_annotation_response_size_is_bounded_by_current_source(client_with_codes):
    from ace.models.assignment import ensure_assignments
    from ace.models.source import _add_source_no_commit

    client, coder_id, code_id, _, db_path = client_with_codes
    conn = sqlite3.connect(db_path)
    try:
        for index in range(300):
            _add_source_no_commit(conn, f"Extra {index:03}", "Other source.", "row")
        conn.commit()
        ensure_assignments(conn, coder_id)
    finally:
        conn.close()

    response = client.post("/api/code/apply", data={
        "code_id": code_id,
        "current_index": 0,
        "start_offset": 0,
        "end_offset": 5,
        "selected_text": "First",
    })
    assert response.status_code == 200
    assert len(response.content) < 8_000
    assert 'id="ace-sources-data"' not in response.text


def test_annotation_refreshes_global_counts_after_other_tab_edit(client_with_codes):
    client, _, code_a, _, _ = client_with_codes
    response = client.post(
        "/api/code/apply",
        data={
            "code_id": code_a,
            "current_index": 0,
            "start_offset": 0,
            "end_offset": 5,
            "selected_text": "First",
        },
        headers={"X-Ace-Counts-Dirty": "1"},
    )
    assert response.status_code == 200
    assert 'data-count-refresh-version="1"' in response.text
    assert 'id="ace-sources-data"' in response.text
    assert 'data-code-patch-id=' not in response.text
    assert 'data-source-patch-id=' not in response.text


def test_delete_refreshes_grid(client_with_codes):
    """Deleting an annotation returns OOB sources blob with decremented count."""
    import html
    import json
    import re
    client, coder_id, code_a, _, _ = client_with_codes
    client.cookies.set("coder_id", coder_id)

    # Create an annotation, then delete it
    create = client.post(
        "/api/code/apply",
        data={
            "code_id": code_a,
            "current_index": 0,
            "start_offset": 0,
            "end_offset": 5,
            "selected_text": "First",
        },
    )
    assert create.status_code == 200

    # Pull the new annotation id from the ann-data OOB blob (data-annotations attr)
    m = re.search(r'data-annotations="([^"]+)"', create.text)
    assert m, "ann-data payload missing from create response"
    payload = m.group(1).replace("&#34;", '"').replace("&quot;", '"')
    anns = json.loads(payload)
    assert anns, "ann-data was empty after apply"
    ann_id = anns[0]["id"]

    # Delete the annotation
    resp = client.post(
        "/api/code/delete-annotation",
        data={
            "annotation_id": ann_id,
            "current_index": 0,
        },
    )
    assert resp.status_code == 200, (
        f"delete returned {resp.status_code}: {resp.text[:200]}"
    )
    # Annotation delete patches only the changed counts.
    assert 'id="code-sidebar"' not in resp.text
    assert 'id="ace-sources-data"' not in resp.text
    assert 'data-source-patch-index="0"' in resp.text
    assert 'data-source-patch-count="0"' in resp.text
    assert f'data-code-patch-id="{code_a}"' in resp.text
    assert 'data-code-patch-count="0"' in resp.text


def test_coding_page_has_notification_receipt_host(client_with_sources):
    """GET /code renders a local notification receipt host, not the old header pill."""
    client, _ = client_with_sources
    r = client.get("/code?index=0")
    assert r.status_code == 200
    body = r.text

    assert 'class="ace-text-header"' in body
    assert 'id="ace-notification-receipt"' in body
    assert 'class="ace-notification-receipt"' in body
    receipt_id = body.index('id="ace-notification-receipt"')
    receipt_tag = body[body.rfind("<div", 0, receipt_id):body.index(">", receipt_id)]
    assert 'role=' not in receipt_tag
    assert 'aria-live=' not in receipt_tag
    assert 'aria-hidden=' not in receipt_tag
    assert 'id="ace-live-region"' in body
    assert 'id="ace-live-region-assertive"' in body
    assert 'id="ace-text-event-pill"' not in body
    assert "ace-text-event-row" not in body


def test_apply_same_code_overlap_merges(client_with_codes):
    """POST /api/code/apply twice with overlapping same-code ranges → 1 annotation."""
    client, _, code_a, _, db_path = client_with_codes

    r1 = client.post("/api/code/apply", data={
        "code_id": code_a, "current_index": 0,
        "start_offset": 0, "end_offset": 10, "selected_text": "First docu",
    })
    assert r1.status_code == 200

    r2 = client.post("/api/code/apply", data={
        "code_id": code_a, "current_index": 0,
        "start_offset": 5, "end_offset": 15, "selected_text": "documen",
    })
    assert r2.status_code == 200

    assert _count_active_annotations(client, db_path, 0) == 1


def test_apply_status_applied_for_new_selection(client_with_codes):
    """POST /api/code/apply emits a concise OOB status for a new span."""
    client, coder_id, code_a, _, _ = client_with_codes
    client.cookies.set("coder_id", coder_id)

    resp = client.post("/api/code/apply", data={
        "code_id": code_a, "current_index": 0,
        "start_offset": 0, "end_offset": 5, "selected_text": "First",
    })
    assert resp.status_code == 200
    body = resp.text
    # OOB status fragments present with the ok kind…
    assert 'id="ace-statusbar-event"' in body
    assert "ace-statusbar-event--ok" in body
    assert 'id="ace-notification-receipt"' in body
    assert "ace-notification-receipt--ok" in body
    assert 'id="ace-text-event-pill"' not in body
    assert "Added code" in body


def test_apply_status_merged_for_adjacent_same_code(client_with_codes):
    """Re-applying the same code to an overlapping span emits a concise merge status."""
    client, coder_id, code_a, _, _ = client_with_codes
    client.cookies.set("coder_id", coder_id)

    # First apply — a fresh span.
    r1 = client.post("/api/code/apply", data={
        "code_id": code_a, "current_index": 0,
        "start_offset": 0, "end_offset": 10, "selected_text": "First docu",
    })
    assert r1.status_code == 200
    assert "Added code" in r1.text

    # Second apply, overlapping the first → merged into one spanning row.
    r2 = client.post("/api/code/apply", data={
        "code_id": code_a, "current_index": 0,
        "start_offset": 5, "end_offset": 15, "selected_text": "documen",
    })
    assert r2.status_code == 200
    body = r2.text
    assert "Merged code" in body
    assert "ace-statusbar-event--ok" in body
    assert "ace-notification-receipt--ok" in body


def test_apply_different_code_overlap_creates_two(client_with_codes):
    """Overlap with DIFFERENT code → both annotations remain."""
    client, _, code_a, code_b, db_path = client_with_codes

    client.post("/api/code/apply", data={
        "code_id": code_a, "current_index": 0,
        "start_offset": 0, "end_offset": 10, "selected_text": "First docu",
    })
    client.post("/api/code/apply", data={
        "code_id": code_b, "current_index": 0,
        "start_offset": 5, "end_offset": 15, "selected_text": "documen",
    })

    assert _count_active_annotations(client, db_path, 0) == 2


def test_apply_merge_then_undo_restores_originals(client_with_codes):
    """After a merge, undo: originals restored, merged one gone."""
    client, _, code_a, _, db_path = client_with_codes

    # Two non-overlapping annotations first
    client.post("/api/code/apply", data={
        "code_id": code_a, "current_index": 0,
        "start_offset": 0, "end_offset": 4, "selected_text": "Firs",
    })
    client.post("/api/code/apply", data={
        "code_id": code_a, "current_index": 0,
        "start_offset": 10, "end_offset": 14, "selected_text": "cont",
    })
    assert _count_active_annotations(client, db_path, 0) == 2

    # Spanning apply merges both
    client.post("/api/code/apply", data={
        "code_id": code_a, "current_index": 0,
        "start_offset": 2, "end_offset": 13, "selected_text": "rst documen",
    })
    assert _count_active_annotations(client, db_path, 0) == 1

    # Undo → originals restored
    r = client.post("/api/undo", data={"current_index": 0})
    assert r.status_code == 200
    assert _count_active_annotations(client, db_path, 0) == 2


def test_apply_merge_then_undo_then_redo(client_with_codes):
    """Undo + redo returns to merged state. Asserts specific ranges to prove
    the right annotation survives each transition (count alone would pass even
    if undo/redo were no-ops)."""
    client, _, code_a, _, db_path = client_with_codes

    client.post("/api/code/apply", data={
        "code_id": code_a, "current_index": 0,
        "start_offset": 0, "end_offset": 10, "selected_text": "First docu",
    })
    client.post("/api/code/apply", data={
        "code_id": code_a, "current_index": 0,
        "start_offset": 5, "end_offset": 15, "selected_text": "documen",
    })
    assert _active_annotation_ranges(db_path, 0) == [(0, 15)]

    client.post("/api/undo", data={"current_index": 0})
    assert _active_annotation_ranges(db_path, 0) == [(0, 10)]

    client.post("/api/redo", data={"current_index": 0})
    assert _active_annotation_ranges(db_path, 0) == [(0, 15)]


def test_applied_codes_panel_empty_state(client_with_codes):
    """Applied-codes inspector renders an empty state before any source codes exist."""
    client, coder_id, _, _, _ = client_with_codes
    client.cookies.set("coder_id", coder_id)
    r = client.get("/code?index=0")
    body = r.text
    assert 'id="ace-applied-codes-panel"' in body
    assert 'id="ace-applied-codes-rail"' in body
    assert 'class="ace-applied-codes-rail"' in body
    assert 'data-ace-applied-toggle' in body
    assert 'aria-controls="ace-applied-codes-panel"' in body
    assert 'aria-label="0 applied codes"' in body
    assert 'No codes applied to this source.' in body
    assert 'class="ace-applied-code-row"' not in body


def test_applied_codes_panel_when_present(client_with_codes):
    """Applied-codes inspector shows the source-position timeline and code rows."""
    client, coder_id, code_a, _, _ = client_with_codes
    client.cookies.set("coder_id", coder_id)
    # Apply one code to source 0
    apply_resp = client.post(
        "/api/code/apply",
        data={
            "code_id": code_a,
            "current_index": 0,
            "start_offset": 0,
            "end_offset": 5,
            "selected_text": "First",
        },
    )
    assert apply_resp.status_code == 200
    r = client.get("/code?index=0")
    body = r.text
    assert 'id="ace-applied-codes-panel"' in body
    assert 'id="ace-applied-codes-rail"' in body
    assert 'aria-label="1 applied code"' in body
    assert 'class="ace-applied-rail-tick"' in body
    assert 'data-ace-applied-toggle' in body
    assert 'class="ace-applied-code-row"' in body
    assert 'class="ace-applied-timeline-marker"' in body
    assert 'Code positions in source' in body
    # Title appears before the first row
    title_pos = body.index('Applied codes</span>')
    row_pos = body.index('class="ace-applied-code-row"')
    assert title_pos < row_pos


def test_apply_response_refreshes_collapsed_applied_codes_rail(client_with_codes):
    """Annotation-only swaps refresh both the expanded panel and collapsed rail."""
    client, coder_id, code_a, _, _ = client_with_codes
    client.cookies.set("coder_id", coder_id)
    resp = client.post(
        "/api/code/apply",
        data={
            "code_id": code_a,
            "current_index": 0,
            "start_offset": 0,
            "end_offset": 5,
            "selected_text": "First",
        },
    )
    body = resp.text
    assert resp.status_code == 200
    assert 'id="ace-applied-codes-panel"' in body
    assert 'id="ace-applied-codes-rail"' in body
    assert 'hx-swap-oob="outerHTML"' in body
    assert 'aria-label="1 applied code"' in body


def test_annotate_sentence_add_status(client_with_codes):
    """POST /api/code/apply-sentence (new code) -> concise status fragment."""
    client, _coder_id, code_a, _code_b, _db_path = client_with_codes
    resp = client.post(
        "/api/code/apply-sentence",
        data={"code_id": code_a, "sentence_index": 0, "current_index": 0},
    )
    assert resp.status_code == 200
    assert "Added code" in resp.text
    assert 'id="ace-statusbar-event"' in resp.text
    assert "ace-statusbar-event--ok" in resp.text
    assert 'id="ace-notification-receipt"' in resp.text
    assert "ace-notification-receipt--ok" in resp.text


def test_annotate_sentence_toggle_off_status(client_with_codes):
    """Applying the same code to the same sentence again -> 'Removed' status."""
    client, _coder_id, code_a, _code_b, _db_path = client_with_codes
    # First apply (add)
    client.post(
        "/api/code/apply-sentence",
        data={"code_id": code_a, "sentence_index": 0, "current_index": 0},
    )
    # Second apply (toggle off)
    resp = client.post(
        "/api/code/apply-sentence",
        data={"code_id": code_a, "sentence_index": 0, "current_index": 0},
    )
    assert resp.status_code == 200
    assert "Removed code" in resp.text
    assert 'id="ace-statusbar-event"' in resp.text
    assert 'id="ace-notification-receipt"' in resp.text


def test_delete_sentence_status_removed_code(client_with_codes):
    """POST /api/code/delete-sentence emits the same concise remove receipt as the X shortcut."""
    client, _coder_id, code_a, _code_b, _db_path = client_with_codes
    client.post(
        "/api/code/apply-sentence",
        data={"code_id": code_a, "sentence_index": 0, "current_index": 0},
    )

    resp = client.post(
        "/api/code/delete-sentence",
        data={"sentence_index": 0, "current_index": 0},
    )

    assert resp.status_code == 200
    assert "Removed code" in resp.text
    assert 'id="ace-statusbar-event"' in resp.text
    assert 'id="ace-notification-receipt"' in resp.text


def test_delete_sentence_status_when_nothing_to_remove(client_with_codes):
    client, _coder_id, _code_a, _code_b, db_path = client_with_codes

    resp = client.post(
        "/api/code/delete-sentence",
        data={"sentence_index": 0, "current_index": 0},
        headers={"X-Ace-Counts-Dirty": "1"},
    )

    assert resp.status_code == 200
    assert "No code on this sentence" in resp.text
    assert 'id="ace-statusbar-event"' in resp.text
    assert 'id="ace-notification-receipt"' in resp.text
    assert 'id="ace-ann-data"' in resp.text
    assert 'id="ace-sources-data"' in resp.text
    assert 'data-count-refresh-version="1"' in resp.text
    assert "Z undo" not in resp.text
    assert _count_active_annotations(client, db_path, 0) == 0


def test_annotate_sentence_merge_status(client_with_two_sentences):
    """Applying a code to a sentence adjacent to an existing same-code span
    -> concise merge status."""
    client, _coder_id, code_a, _db_path = client_with_two_sentences
    # Apply to sentence 0 (add)
    client.post(
        "/api/code/apply-sentence",
        data={"code_id": code_a, "sentence_index": 0, "current_index": 0},
    )
    # Apply same code to the adjacent sentence 1 (merge)
    resp = client.post(
        "/api/code/apply-sentence",
        data={"code_id": code_a, "sentence_index": 1, "current_index": 0},
    )
    assert resp.status_code == 200
    assert "Merged code" in resp.text
    assert 'id="ace-statusbar-event"' in resp.text
    assert 'id="ace-notification-receipt"' in resp.text


def test_annotate_sentence_merge_reports_retryable_write_contention(
    client_with_two_sentences, monkeypatch
):
    client, _coder_id, code_a, db_path = client_with_two_sentences
    client.post(
        "/api/code/apply-sentence",
        data={"code_id": code_a, "sentence_index": 0, "current_index": 0},
    )
    original = _active_annotation_ranges(db_path, 0)

    def busy(*_args, **_kwargs):
        raise AnnotationWriteBusyError("simulated write contention")

    monkeypatch.setattr("ace.models.annotation.add_annotation_merging", busy)

    resp = client.post(
        "/api/code/apply-sentence",
        data={"code_id": code_a, "sentence_index": 1, "current_index": 0},
    )

    assert resp.status_code == 200
    assert resp.headers.get("HX-Reswap") == "none"
    assert "ACE is busy saving another change" in resp.text
    assert "Try applying the code again" in resp.text
    assert "ace-statusbar-event--err" in resp.text
    assert _active_annotation_ranges(db_path, 0) == original


def test_undo_after_annotate_sentence_merge_restores_original_sentence(
    client_with_two_sentences,
):
    """Undoing an adjacent sentence merge keeps the original sentence annotation."""
    client, _coder_id, code_a, db_path = client_with_two_sentences
    client.post(
        "/api/code/apply-sentence",
        data={"code_id": code_a, "sentence_index": 0, "current_index": 0},
    )
    original = _active_annotation_ranges(db_path, 0)

    client.post(
        "/api/code/apply-sentence",
        data={"code_id": code_a, "sentence_index": 1, "current_index": 0},
    )
    assert _active_annotation_ranges(db_path, 0) != original

    resp = client.post("/api/undo", data={"current_index": 0})

    assert resp.status_code == 200
    assert _active_annotation_ranges(db_path, 0) == original


def test_clamped_heading_render_and_sentence_routes_share_the_same_units(tmp_path):
    app = create_app()
    db_path = tmp_path / "heading.ace"
    conn = create_project(str(db_path), "Heading Project")
    coder_id = list_coders(conn)[0]["id"]
    title = "Question 1. Why? Really!"
    content = f"{title}\nThe complete answer."
    source_id = add_source(
        conn,
        "S001",
        content,
        "row",
        section_heading_spans=[(0, len(title))],
    )
    code_id = add_code(conn, "Theme A", "#BF6030")
    conn.close()

    with TestClient(app, raise_server_exceptions=False) as client:
        app.state.project_path = str(db_path)
        app.state.coder_id = coder_id
        page = client.get("/code?index=999")
        assert page.status_code == 200
        assert (
            'id="s-0" class="ace-sentence ace-sentence--section-heading" '
            f'data-idx="0" data-start="0" data-end="{len(title)}">{title}</span>'
            in page.text
        )

        applied = client.post(
            "/api/code/apply-sentence",
            data={"code_id": code_id, "sentence_index": 0, "current_index": 0},
        )
        assert applied.status_code == 200

        check = sqlite3.connect(db_path)
        annotation = check.execute(
            "SELECT start_offset, end_offset, selected_text "
            "FROM annotation WHERE source_id = ? AND deleted_at IS NULL",
            (source_id,),
        ).fetchone()
        check.close()
        assert annotation == (0, len(title), title)

        deleted = client.post(
            "/api/code/delete-sentence",
            data={"sentence_index": 0, "current_index": 0},
        )
        assert deleted.status_code == 200

        check = sqlite3.connect(db_path)
        active = check.execute(
            "SELECT COUNT(*) FROM annotation "
            "WHERE source_id = ? AND deleted_at IS NULL",
            (source_id,),
        ).fetchone()[0]
        check.close()
        assert active == 0


def test_malformed_stored_heading_metadata_falls_back_on_coding_page(tmp_path):
    app = create_app()
    db_path = tmp_path / "malformed-heading.ace"
    conn = create_project(str(db_path), "Heading Project")
    coder_id = list_coders(conn)[0]["id"]
    source_id = add_source(
        conn,
        "S001",
        "Question one? Question two!\nAnswer.",
        "row",
    )
    conn.execute(
        "UPDATE source_content SET section_headings_json = ? WHERE source_id = ?",
        ("[[0, 999]]", source_id),
    )
    conn.commit()
    conn.close()

    with TestClient(app, raise_server_exceptions=False) as client:
        app.state.project_path = str(db_path)
        app.state.coder_id = coder_id
        page = client.get("/code")

    assert page.status_code == 200
    assert "ace-sentence--section-heading" not in page.text
    assert 'id="s-0" class="ace-sentence"' in page.text


def test_redo_route_refuses_annotation_whose_code_was_deleted_externally(tmp_path):
    """Reproduces #362: redo refuses orphaned restore and refreshes sidebar."""
    from ace.db.connection import open_project
    from ace.models.annotation import get_annotations_for_source
    from ace.models.codebook import delete_code

    app = create_app()
    db_path = tmp_path / "redo-conflict.ace"
    conn = create_project(str(db_path), "Redo Conflict")
    coder_id = list_coders(conn)[0]["id"]
    source_id = add_source(conn, "S001", "Hello world.", "row")
    code_id = add_code(conn, "Motivation", "#336699")
    from ace.models.assignment import ensure_assignments
    ensure_assignments(conn, coder_id)
    conn.close()

    with TestClient(app) as client:
        app.state.project_path = str(db_path)
        app.state.coder_id = coder_id

        apply_resp = client.post(
            "/api/code/apply",
            data={
                "code_id": code_id,
                "current_index": 0,
                "start_offset": 0,
                "end_offset": 5,
                "selected_text": "Hello",
            },
        )
        assert apply_resp.status_code == 200

        undo_resp = client.post("/api/undo", data={"current_index": 0})
        assert undo_resp.status_code == 200

        # Instance B deletes the code directly in the shared project database.
        other_conn = open_project(str(db_path))
        try:
            delete_code(other_conn, code_id)
        finally:
            other_conn.close()

        redo_resp = client.post("/api/redo", data={"current_index": 0})
        assert redo_resp.status_code == 200
        assert "Cannot redo: this code is no longer active." in redo_resp.text
        assert 'id="code-sidebar"' in redo_resp.text
        assert "Motivation" not in redo_resp.text

    check_conn = open_project(str(db_path))
    try:
        assert get_annotations_for_source(check_conn, source_id, coder_id) == []
    finally:
        check_conn.close()


def test_colour_styles_sent_only_when_browser_palette_is_stale(client_with_codes):
    client, _, code_a, _, db_path = client_with_codes
    page = client.get("/code")
    version = re.search(r'id="code-colours" data-version="([^"]+)"', page.text)[1]
    headers = {"X-Ace-Colours": version}
    data = {"code_id": code_a, "current_index": 0, "sentence_index": 0}
    applied = client.post("/api/code/apply-sentence", data=data, headers=headers)
    assert applied.status_code == 200
    assert 'id="code-colours"' not in applied.text
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE codebook_code SET colour='#123456' WHERE id=?", (code_a,))
    removed = client.post("/api/code/apply-sentence", data=data, headers=headers)
    assert removed.status_code == 200
    assert 'id="code-colours"' in removed.text
    assert "rgba(18,52,86," in removed.text

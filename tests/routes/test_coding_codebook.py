import json
import re

import sqlite3
from pathlib import Path

import pytest

from fastapi.testclient import TestClient

from ace.app import create_app

from ace.db.connection import create_project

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


def _audit_mutation_detail(resp) -> dict:
    trigger = (
        resp.headers.get("HX-Trigger-After-Settle")
        or resp.headers.get("HX-Trigger-After-Swap")
        or resp.headers.get("HX-Trigger", "")
    )
    assert trigger, "expected HX trigger header"
    payload = json.loads(trigger)
    assert "ace:codebook-mutated" in payload
    return payload["ace:codebook-mutated"]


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


def _codebook_row(db_path: str, code_id: str) -> sqlite3.Row:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT id, name, colour, kind, parent_id, definition, deleted_at "
        "FROM codebook_code WHERE id = ?",
        (code_id,),
    ).fetchone()
    conn.close()
    assert row is not None, f"codebook row {code_id!r} not found"
    return row


def _child_code_for_folder(db_path: str, folder_id: str) -> sqlite3.Row:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT id, name, colour, kind, parent_id, definition, deleted_at "
        "FROM codebook_code WHERE parent_id = ? AND kind = 'code'",
        (folder_id,),
    ).fetchone()
    conn.close()
    assert row is not None, f"folder {folder_id!r} has no child code"
    return row


def assert_audit_codebook_response(resp):
    assert resp.status_code == 200
    assert resp.headers.get("HX-Reswap") == "none"
    assert re.search(
        r'<[^>]+id="code-sidebar"[^>]+hx-swap-oob="outerHTML"[^>]*>',
        resp.text,
    )
    assert 'data-codebook-mode="audit"' in resp.text
    assert 'id="text-panel"' not in resp.text
    assert 'id="ace-ann-data"' not in resp.text
    assert 'id="ace-sources-data"' not in resp.text


def assert_coding_full_codebook_response(resp):
    assert resp.status_code == 200
    assert 'id="text-panel"' in resp.text
    assert 'id="code-sidebar"' in resp.text
    assert 'hx-swap-oob' in resp.text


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


def test_coding_page_empty_codebook_shows_first_actions(client_with_sources_no_codes):
    """A project with sources but no codes exposes first-action buttons."""
    resp = client_with_sources_no_codes.get("/code")
    assert resp.status_code == 200
    assert "ace-headless-tree-preview--empty" in resp.text
    assert 'id="create-first-code-btn"' in resp.text
    assert 'id="empty-import-codebook-btn"' in resp.text
    assert "Create first code" in resp.text
    assert "Import codebook CSV" in resp.text
    assert "Type a code name" in resp.text
    assert "<kbd>Shift</kbd> + <kbd>Enter</kbd>" in resp.text


def test_coding_sidebar_declares_coding_mode(client_with_codes):
    """Code sidebar renders with explicit coding mode in the coding route."""
    client, *_ = client_with_codes
    resp = client.get("/code")
    assert resp.status_code == 200
    assert 'data-codebook-mode="coding"' in resp.text
    assert "Press Enter to apply" in resp.text


def test_codebook_import_preview_uses_ledger_dialog(
    client_with_sources_no_codes, tmp_path, monkeypatch
):
    import ace.models.codebook as codebook

    reads = []
    original = codebook._read_codebook_csv

    def counted_read(path, **kwargs):
        reads.append(path)
        return original(path, **kwargs)

    monkeypatch.setattr(codebook, "_read_codebook_csv", counted_read)
    csv_path = tmp_path / "codebook.csv"
    csv_path.write_text(
        "Code Label,Theme,Dictionary Definition,Colour\n"
        "Access,Equity,Barriers to using a service,#123abc\n"
    )

    resp = client_with_sources_no_codes.post(
        "/api/codes/import/preview-path",
        data={"path": str(csv_path), "current_index": 0},
    )

    assert resp.status_code == 200
    assert reads == [csv_path]
    assert "ace-codebook-import-dialog" in resp.text
    assert "ace-codebook-import-ledger" in resp.text
    assert "Import codebook" in resp.text
    assert "Select columns from your file to match ACE fields." in resp.text
    assert 'role="tablist"' in resp.text
    assert 'role="tab"' in resp.text
    assert 'role="tabpanel"' in resp.text
    assert 'id="codebook-map-name"' in resp.text
    assert 'value="Code Label" selected' in resp.text
    assert 'id="codebook-map-group"' in resp.text
    assert "Folder/group organises codes into folders." in resp.text
    assert 'value="Theme" selected' in resp.text
    assert 'id="codebook-map-definition"' in resp.text
    assert "Definition appears in the code hover popup." in resp.text
    assert 'value="Dictionary Definition" selected' in resp.text
    assert 'id="codebook-map-colour"' in resp.text
    assert 'value="Colour" selected' in resp.text
    assert "#123abc" in resp.text
    assert "Review changes" in resp.text
    assert "Skipped rows" in resp.text
    assert "Barriers to using a service" in resp.text


def test_audit_mode_codebook_import_preview_preserves_audit_context(
    client_with_codes, tmp_path
):
    client, _coder_id, code_id, _other_code_id, _db_path = client_with_codes
    csv_path = tmp_path / "codebook.csv"
    csv_path.write_text(
        "Code Label,Theme,Dictionary Definition\n"
        "Access,Equity,Barriers to using a service\n"
    )

    resp = client.post(
        "/api/codes/import/preview-path",
        data={
            "path": str(csv_path),
            "current_index": 0,
            "codebook_mode": "audit",
            "current_code_id": code_id,
        },
    )

    assert resp.status_code == 200
    assert "ace-codebook-import-dialog" in resp.text
    assert 'data-codebook-mode="audit"' in resp.text
    assert f'data-current-code-id="{code_id}"' in resp.text


def test_codebook_export_removes_temp_file(client_with_sources, tmp_path, monkeypatch):
    """The codebook export route removes its temporary CSV after serving it."""
    import tempfile

    import ace.routes.api_support as api_support

    client, _coder_id = client_with_sources
    temp_paths = []
    original_named_temporary_file = tempfile.NamedTemporaryFile

    def _named_temp_in_tmp_path(*args, **kwargs):
        kwargs["dir"] = tmp_path
        tmp = original_named_temporary_file(*args, **kwargs)
        temp_paths.append(tmp.name)
        return tmp

    monkeypatch.setattr(
        api_support.tempfile,
        "NamedTemporaryFile",
        _named_temp_in_tmp_path,
    )

    resp = client.get("/api/codes/export")

    assert resp.status_code == 200
    assert "ace:codebook-mutated" not in resp.headers.get("HX-Trigger", "")
    assert temp_paths
    assert not any(Path(path).exists() for path in temp_paths)


def test_codebook_import_preview_map_returns_definition_payload(
    client_with_sources_no_codes, tmp_path
):
    csv_path = tmp_path / "codebook.csv"
    csv_path.write_text(
        "Code Label,Theme,Dictionary Definition\n"
        "Access,Equity,Barriers to using a service\n"
    )

    resp = client_with_sources_no_codes.post(
        "/api/codes/import/preview-map",
        data={
            "path": str(csv_path),
            "name_column": "Code Label",
            "group_column": "Theme",
            "definition_column": "Dictionary Definition",
        },
    )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["new_count"] == 1
    assert "Barriers to using a service" in payload["preview_html"]
    codes = json.loads(payload["codes_json"])
    assert codes[0]["definition"] == "Barriers to using a service"
    assert codes[0]["group_name"] == "Equity"


def test_codebook_import_maps_optional_colour_column(
    client_with_sources_no_codes, tmp_path
):
    from ace.db.connection import open_project

    csv_path = tmp_path / "codebook.csv"
    csv_path.write_text("Code Label,Tint\nAccess,#123abc\n", encoding="utf-8")
    resp = client_with_sources_no_codes.post(
        "/api/codes/import/preview-map",
        data={
            "path": str(csv_path), "name_column": "Code Label",
            "group_column": "", "definition_column": "",
            "colour_column": "Tint",
        },
    )
    assert resp.status_code == 200
    payload = resp.json()
    assert "#123abc" in payload["preview_html"]
    codes = json.loads(payload["codes_json"])
    assert codes[0]["colour"] == "#123abc"

    imported = client_with_sources_no_codes.post(
        "/api/codes/import",
        data={"codes_json": payload["codes_json"], "current_index": 0},
    )
    assert imported.status_code == 200
    conn = open_project(client_with_sources_no_codes.app.state.project_path)
    try:
        row = conn.execute(
            "SELECT colour FROM codebook_code WHERE name = 'Access' AND kind = 'code'"
        ).fetchone()
        assert row["colour"] == "#123abc"
    finally:
        conn.close()


def test_codebook_import_preview_map_returns_ledger_payload(
    client_with_sources_no_codes, tmp_path
):
    csv_path = tmp_path / "codebook.csv"
    csv_path.write_text(
        "Code Label,Theme,Dictionary Definition\n"
        "Access,Equity,Barriers to using a service\n"
        ",Equity,Missing name\n"
        "Access,Equity,Duplicate\n",
        encoding="utf-8",
    )

    resp = client_with_sources_no_codes.post(
        "/api/codes/import/preview-map",
        data={
            "path": str(csv_path),
            "name_column": "Code Label",
            "group_column": "Theme",
            "definition_column": "Dictionary Definition",
        },
    )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["new_count"] == 1
    assert payload["skipped_count"] == 2
    assert payload["row_count"] == 3
    assert "preview_html" in payload
    assert "review_html" in payload
    assert "skipped_html" in payload
    assert "missing code name" not in payload["review_html"]
    assert "duplicate in this file" not in payload["review_html"]
    assert "missing code name" in payload["skipped_html"]
    assert "duplicate in this file" in payload["skipped_html"]
    codes = json.loads(payload["codes_json"])
    assert len(codes) == 1
    assert codes[0]["name"] == "Access"
    assert codes[0]["group_name"] == "Equity"
    assert payload["import_label"] == "Import 1 code"


def test_codebook_import_preview_map_disables_import_when_no_new_codes(
    client_with_codes, tmp_path
):
    client, _coder_id, _code_id, _other_code_id, _db_path = client_with_codes
    csv_path = tmp_path / "codebook.csv"
    csv_path.write_text(
        "name,group,definition\n"
        "Theme A,Existing,Already present\n",
        encoding="utf-8",
    )

    resp = client.post(
        "/api/codes/import/preview-map",
        data={
            "path": str(csv_path),
            "name_column": "name",
            "group_column": "group",
            "definition_column": "definition",
        },
    )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["new_count"] == 0
    assert payload["disabled"] is True
    assert payload["codes_json"] == "[]"
    assert payload["import_label"] == "Import 0 codes"
    assert "already in this project" in payload["review_html"]


def test_codebook_import_preview_map_respects_no_definition_selection(
    client_with_sources_no_codes, tmp_path
):
    csv_path = tmp_path / "codebook.csv"
    csv_path.write_text(
        "Code Label,Theme,Dictionary Definition\n"
        "Access,Equity,Barriers to using a service\n"
    )

    resp = client_with_sources_no_codes.post(
        "/api/codes/import/preview-map",
        data={
            "path": str(csv_path),
            "name_column": "Code Label",
            "group_column": "Theme",
            "definition_column": "",
        },
    )

    assert resp.status_code == 200
    payload = resp.json()
    assert "Barriers to using a service" not in payload["preview_html"]
    codes = json.loads(payload["codes_json"])
    assert codes[0]["definition"] is None


def test_codebook_import_route_stores_definition(client_with_sources_no_codes):
    from ace.db.connection import open_project

    codes_json = json.dumps([
        {
            "name": "Access",
            "colour": "#123456",
            "group_name": "Equity",
            "definition": "Barriers to using a service",
        }
    ])

    resp = client_with_sources_no_codes.post(
        "/api/codes/import",
        data={"codes_json": codes_json, "current_index": 0},
    )

    assert resp.status_code == 200
    conn = open_project(client_with_sources_no_codes.app.state.project_path)
    try:
        row = conn.execute(
            "SELECT definition FROM codebook_code WHERE name = 'Access'"
        ).fetchone()
    finally:
        conn.close()
    assert row["definition"] == "Barriers to using a service"


def test_codebook_import_route_undo_removes_new_folder(client_with_sources_no_codes):
    from ace.db.connection import open_project

    client = client_with_sources_no_codes
    codes_json = json.dumps([
        {"name": "Access", "colour": "#123456", "group_name": "Equity"}
    ])
    assert client.post(
        "/api/codes/import", data={"codes_json": codes_json}
    ).status_code == 200

    assert client.post("/api/undo").status_code == 200
    with open_project(client.app.state.project_path) as conn:
        assert conn.execute(
            "SELECT COUNT(*) FROM codebook_code WHERE deleted_at IS NULL"
        ).fetchone()[0] == 0

    assert client.post("/api/redo").status_code == 200
    with open_project(client.app.state.project_path) as conn:
        assert [tuple(row) for row in conn.execute(
            "SELECT name, kind FROM codebook_code "
            "WHERE deleted_at IS NULL ORDER BY sort_order"
        )] == [("Equity", "folder"), ("Access", "code")]


def test_audit_mode_codebook_import_returns_audit_safe_response(client_with_codes):
    client, _coder_id, code_id, _other_code_id, _db_path = client_with_codes
    codes_json = json.dumps([
        {
            "name": "Imported audit code",
            "colour": "#123456",
            "group_name": "Imported folder",
            "definition": "Imported during audit",
        }
    ])

    resp = client.post(
        "/api/codes/import",
        data={
            "codes_json": codes_json,
            "current_index": 0,
            "codebook_mode": "audit",
            "current_code_id": code_id,
        },
    )

    assert_audit_codebook_response(resp)
    detail = _audit_mutation_detail(resp)
    assert detail["operation"] == "post"
    assert detail["currentCodeId"] == code_id
    assert detail["auditReload"] is True
    assert len(detail["affectedCodeIds"]) == 1
    assert detail["folderListChanged"] is True


def test_audit_import_undo_redo_invalidates_folder_cache(client_with_codes):
    client, _coder_id, current_code_id, _other_code_id, db_path = client_with_codes
    codes_json = json.dumps([
        {"name": "Imported", "colour": "#123456", "group_name": "New folder"}
    ])
    assert client.post(
        "/api/codes/import",
        data={
            "codes_json": codes_json,
            "codebook_mode": "audit",
            "current_code_id": current_code_id,
        },
    ).status_code == 200
    imported_id = _latest_id_by_name(db_path, "Imported", "code")
    folder_id = _latest_id_by_name(db_path, "New folder", "folder")

    undo_resp = client.post(
        "/api/undo",
        data={"codebook_mode": "audit", "current_code_id": current_code_id},
    )
    assert_audit_codebook_response(undo_resp)
    undo_detail = _audit_mutation_detail(undo_resp)
    assert set(undo_detail["affectedCodeIds"]) == {imported_id, folder_id}
    assert undo_detail["folderListChanged"] is True
    assert undo_detail["auditReload"] is True

    redo_resp = client.post(
        "/api/redo",
        data={"codebook_mode": "audit", "current_code_id": current_code_id},
    )
    assert_audit_codebook_response(redo_resp)
    redo_detail = _audit_mutation_detail(redo_resp)
    assert set(redo_detail["affectedCodeIds"]) == {imported_id, folder_id}
    assert redo_detail["folderListChanged"] is True
    assert redo_detail["auditReload"] is True


def test_audit_import_undo_falls_back_when_viewing_imported_code(client_with_codes):
    client, _coder_id, existing_code_id, _other_code_id, db_path = client_with_codes
    codes_json = json.dumps([
        {"name": "Imported", "colour": "#123456", "group_name": "New folder"}
    ])
    assert client.post(
        "/api/codes/import",
        data={
            "codes_json": codes_json,
            "codebook_mode": "audit",
            "current_code_id": existing_code_id,
        },
    ).status_code == 200
    imported_id = _latest_id_by_name(db_path, "Imported", "code")

    undo_resp = client.post(
        "/api/undo",
        data={"codebook_mode": "audit", "current_code_id": imported_id},
    )
    assert_audit_codebook_response(undo_resp)
    detail = _audit_mutation_detail(undo_resp)
    assert detail["folderListChanged"] is True
    assert detail["fallbackCodeId"] == existing_code_id
    assert detail["auditReload"] is False


def test_audit_import_undo_redirects_if_no_code_survives(
    client_with_sources_no_codes,
):
    client = client_with_sources_no_codes
    assert client.post(
        "/api/codes/import",
        data={
            "codes_json": json.dumps([
                {"name": "Only code", "colour": "#123456"}
            ]),
            "codebook_mode": "audit",
        },
    ).status_code == 200
    imported_id = _latest_id_by_name(
        client.app.state.project_path, "Only code", "code"
    )

    undo_resp = client.post(
        "/api/undo",
        data={"codebook_mode": "audit", "current_code_id": imported_id},
    )
    assert undo_resp.status_code == 200
    assert undo_resp.headers["HX-Redirect"] == "/code"


def test_audit_import_marks_folder_list_changed_when_new_folder_created(
    client_with_codes,
):
    client, _coder_id, code_id, _other_code_id, _db_path = client_with_codes
    codes_json = json.dumps([
        {
            "name": "Imported with new folder",
            "colour": "#123456",
            "group_name": "New imported folder",
        }
    ])

    resp = client.post(
        "/api/codes/import",
        data={
            "codes_json": codes_json,
            "codebook_mode": "audit",
            "current_code_id": code_id,
        },
    )

    assert_audit_codebook_response(resp)
    detail = _audit_mutation_detail(resp)
    assert detail["folderListChanged"] is True
    assert detail["auditReload"] is True


def test_audit_import_keeps_folder_list_clean_for_existing_folder_case_insensitive(
    client_with_codes,
):
    client, _coder_id, code_id, _other_code_id, db_path = client_with_codes
    _create_folder(client, "Existing Folder", db_path)
    codes_json = json.dumps([
        {
            "name": "Imported with existing folder",
            "colour": "#123456",
            "group_name": "existing folder",
        }
    ])

    resp = client.post(
        "/api/codes/import",
        data={
            "codes_json": codes_json,
            "codebook_mode": "audit",
            "current_code_id": code_id,
        },
    )

    assert_audit_codebook_response(resp)
    detail = _audit_mutation_detail(resp)
    assert detail["folderListChanged"] is False
    assert detail["auditReload"] is True


def test_audit_import_skipped_duplicate_does_not_mark_new_group_folder_changed(
    client_with_codes,
):
    client, _coder_id, code_id, _other_code_id, _db_path = client_with_codes
    codes_json = json.dumps([
        {
            "name": "Theme A",
            "colour": "#123456",
            "group_name": "Would be new if imported",
        }
    ])

    resp = client.post(
        "/api/codes/import",
        data={
            "codes_json": codes_json,
            "codebook_mode": "audit",
            "current_code_id": code_id,
        },
    )

    assert_audit_codebook_response(resp)
    detail = _audit_mutation_detail(resp)
    assert detail["affectedCodeIds"] == []
    assert detail["folderListChanged"] is False
    assert detail["auditReload"] is False


def test_codebook_tree_route_returns_headless_tree_item_map(client_with_codes):
    """GET /api/codes/tree exposes ACE rows in a Headless Tree-friendly shape."""
    from ace.db.connection import open_project
    from ace.models.annotation import add_annotation
    from ace.models.codebook import add_code, add_folder

    client, coder_id, _code_a, _code_b, db_path = client_with_codes

    conn = open_project(db_path)
    try:
        source_id = conn.execute(
            "SELECT id FROM source ORDER BY sort_order LIMIT 1"
        ).fetchone()["id"]
        parent = add_folder(conn, "Parent folder")
        child = add_code(
            conn,
            "Nested code",
            "#123456",
            parent_id=parent,
            definition="Definition imported from a dictionary column",
        )
        add_annotation(conn, source_id, coder_id, child, 0, 5, "First")
    finally:
        conn.close()

    resp = client.get("/api/codes/tree")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["root_id"] == "root"
    assert parent in payload["items"]["root"]["children"]
    assert payload["items"][parent] == {
        "id": parent,
        "name": "Parent folder",
        "kind": "folder",
        "parent_id": None,
        "level": 1,
        "sort_order": payload["items"][parent]["sort_order"],
        "children": [child],
        "child_count": 1,
        "count": 0,
    }
    assert payload["items"][child] == {
        "id": child,
        "name": "Nested code",
        "kind": "code",
        "parent_id": parent,
        "level": 2,
        "sort_order": payload["items"][child]["sort_order"],
        "children": [],
        "child_count": 0,
        "count": 1,
        "colour": "#123456",
        "chord": None,
        "definition": "Definition imported from a dictionary column",
    }


def test_codebook_tree_route_handles_empty_codebook(client_with_sources_no_codes):
    """The JSON tree route gives the future island a stable empty state."""
    resp = client_with_sources_no_codes.get("/api/codes/tree")

    assert resp.status_code == 200
    assert resp.json() == {
        "root_id": "root",
        "items": {
            "root": {
                "id": "root",
                "name": "Root",
                "kind": "folder",
                "parent_id": None,
                "level": 0,
                "children": [],
                "child_count": 0,
                "count": 0,
            }
        },
    }


def test_sidebar_dropdown_carries_keyboard_shortcuts(client_with_sources):
    """The gear dropdown absorbs the old `?` button as its first item."""
    client, _ = client_with_sources
    resp = client.get("/code")
    assert resp.status_code == 200
    body = resp.text
    assert 'id="codebook-menu-shortcuts-btn"' in body
    assert ">Keyboard shortcuts<" in body
    # Sits at the top of the dropdown — before the import/export group.
    shortcuts_pos = body.index("codebook-menu-shortcuts-btn")
    import_pos = body.index("codebook-menu-import-btn")
    assert shortcuts_pos < import_pos


def test_code_rename_records_undo_entry(client_with_codes):
    """PUT /api/codes/{code_id} with new name records code_rename."""
    import sqlite3 as _sqlite3

    client, _coder_id, code_id, _, db_path = client_with_codes
    resp = client.put(f"/api/codes/{code_id}", data={
        "name": "RenamedCode", "current_index": 0,
    })
    assert resp.status_code == 200

    # Sanity: rename did happen
    conn = _sqlite3.connect(db_path)
    conn.row_factory = _sqlite3.Row
    row = conn.execute(
        "SELECT name FROM codebook_code WHERE id = ?", (code_id,)
    ).fetchone()
    conn.close()
    assert row["name"] == "RenamedCode"

    # Undo
    resp = client.post("/api/undo", data={"current_index": 0})
    assert resp.status_code == 200
    assert "Undid rename code" in resp.text

    # Verify the rename was undone in the DB (status bar text mentions the
    # new name in the "back to" description, so an HTML-text assertion is
    # ambiguous — go to the source of truth).
    conn = _sqlite3.connect(db_path)
    conn.row_factory = _sqlite3.Row
    row = conn.execute(
        "SELECT name FROM codebook_code WHERE id = ?", (code_id,)
    ).fetchone()
    conn.close()
    assert row["name"] == "Theme A"


def test_code_view_data_exposes_edit_metadata(client_with_codes):
    from ace.db.connection import open_project
    from ace.models.annotation import get_code_view_data
    from ace.models.codebook import add_folder

    _client, coder_id, _code_a, _code_b, db_path = client_with_codes
    conn = open_project(db_path)
    try:
        folder_a = add_folder(conn, "Methods")
        folder_b = add_folder(conn, "Outcomes")
        code_id = add_code(
            conn,
            "Defined code",
            "#123456",
            parent_id=folder_a,
            definition="Working definition",
        )

        data = get_code_view_data(conn, code_id, coder_id)
    finally:
        conn.close()

    assert data is not None
    assert data["code"] == {
        "id": code_id,
        "name": "Defined code",
        "colour": "#123456",
        "parent_id": folder_a,
        "definition": "Working definition",
    }
    assert data["folders"] == [
        {"id": folder_a, "name": "Methods"},
        {"id": folder_b, "name": "Outcomes"},
    ]


def test_code_view_data_route_exposes_edit_metadata(client_with_codes):
    from ace.db.connection import open_project
    from ace.models.codebook import add_folder

    client, _coder_id, _code_a, _code_b, db_path = client_with_codes
    conn = open_project(db_path)
    try:
        folder_id = add_folder(conn, "Audit folder")
        code_id = add_code(
            conn,
            "Route metadata",
            "#654321",
            parent_id=folder_id,
            definition="Definition via JSON route",
        )
    finally:
        conn.close()

    resp = client.get(f"/api/code/{code_id}/view-data")

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["code"]["parent_id"] == folder_id
    assert payload["code"]["definition"] == "Definition via JSON route"
    assert payload["folders"] == [{"id": folder_id, "name": "Audit folder"}]


def test_audit_mode_definition_update_records_undo_entry(client_with_codes):
    client, _coder_id, code_id, _other_code_id, db_path = client_with_codes

    resp = client.put(
        f"/api/codes/{code_id}",
        data={
            "definition": "  Updated definition  ",
            "codebook_mode": "audit",
            "current_code_id": code_id,
        },
    )

    assert_audit_codebook_response(resp)
    assert "Saved code details." in resp.text
    detail = _audit_mutation_detail(resp)
    assert detail["affectedCodeIds"] == [code_id]
    assert detail["auditReload"] is True
    assert _codebook_row(db_path, code_id)["definition"] == "Updated definition"

    undo_resp = client.post(
        "/api/undo",
        data={"codebook_mode": "audit", "current_code_id": code_id},
    )

    assert_audit_codebook_response(undo_resp)
    assert "Undid edit definition" in undo_resp.text
    assert _codebook_row(db_path, code_id)["definition"] is None

    redo_resp = client.post(
        "/api/redo",
        data={"codebook_mode": "audit", "current_code_id": code_id},
    )

    assert_audit_codebook_response(redo_resp)
    assert "Redid edit definition" in redo_resp.text
    assert _codebook_row(db_path, code_id)["definition"] == "Updated definition"


def test_audit_combined_metadata_update_is_one_undo_entry(client_with_codes):
    client, _coder_id, code_id, _other_code_id, db_path = client_with_codes
    original = _codebook_row(db_path, code_id)

    resp = client.put(
        f"/api/codes/{code_id}",
        data={
            "name": "Reviewed theme",
            "definition": "Reviewed definition",
            "codebook_mode": "audit",
            "current_code_id": code_id,
            "request_id": "metadata-test-1",
        },
    )

    assert_audit_codebook_response(resp)
    detail = _audit_mutation_detail(resp)
    assert detail["requestId"] == "metadata-test-1"
    updated = _codebook_row(db_path, code_id)
    assert (updated["name"], updated["definition"]) == (
        "Reviewed theme",
        "Reviewed definition",
    )

    undo_resp = client.post(
        "/api/undo",
        data={"codebook_mode": "audit", "current_code_id": code_id},
    )
    assert "Undid edit code details" in undo_resp.text
    undone = _codebook_row(db_path, code_id)
    assert (undone["name"], undone["definition"]) == (
        original["name"],
        original["definition"],
    )

    redo_resp = client.post(
        "/api/redo",
        data={"codebook_mode": "audit", "current_code_id": code_id},
    )
    assert "Redid edit code details" in redo_resp.text
    redone = _codebook_row(db_path, code_id)
    assert (redone["name"], redone["definition"]) == (
        "Reviewed theme",
        "Reviewed definition",
    )

def test_audit_definition_undo_invalidates_edited_code_when_viewing_another(
    client_with_codes,
):
    client, _coder_id, code_id, current_code_id, _db_path = client_with_codes

    resp = client.put(
        f"/api/codes/{code_id}",
        data={
            "definition": "Updated elsewhere",
            "codebook_mode": "audit",
            "current_code_id": current_code_id,
        },
    )

    assert_audit_codebook_response(resp)
    detail = _audit_mutation_detail(resp)
    assert detail["affectedCodeIds"] == [code_id]
    assert detail["auditReload"] is False

    undo_resp = client.post(
        "/api/undo",
        data={"codebook_mode": "audit", "current_code_id": current_code_id},
    )

    assert_audit_codebook_response(undo_resp)
    undo_detail = _audit_mutation_detail(undo_resp)
    assert undo_detail["affectedCodeIds"] == [code_id]
    assert undo_detail["auditReload"] is False

    redo_resp = client.post(
        "/api/redo",
        data={"codebook_mode": "audit", "current_code_id": current_code_id},
    )

    assert_audit_codebook_response(redo_resp)
    redo_detail = _audit_mutation_detail(redo_resp)
    assert redo_detail["affectedCodeIds"] == [code_id]
    assert redo_detail["auditReload"] is False


def test_audit_mode_empty_name_is_rejected(client_with_codes):
    client, _coder_id, code_id, _other_code_id, db_path = client_with_codes

    resp = client.put(
        f"/api/codes/{code_id}",
        data={
            "name": "",
            "codebook_mode": "audit",
            "current_code_id": code_id,
        },
    )

    assert resp.status_code == 200
    assert "Code name cannot be empty." in resp.text
    assert "ace:codebook-mutated" not in resp.headers.get("HX-Trigger-After-Settle", "")
    assert _codebook_row(db_path, code_id)["name"]


def test_audit_mode_definition_empty_string_stores_null(client_with_codes):
    from ace.db.connection import open_project
    from ace.models.codebook import update_code

    client, _coder_id, code_id, _other_code_id, db_path = client_with_codes
    conn = open_project(db_path)
    try:
        update_code(conn, code_id, definition="Original definition")
    finally:
        conn.close()

    resp = client.put(
        f"/api/codes/{code_id}",
        data={
            "definition": "   ",
            "codebook_mode": "audit",
            "current_code_id": code_id,
        },
    )

    assert_audit_codebook_response(resp)
    assert _codebook_row(db_path, code_id)["definition"] is None

    conn = open_project(db_path)
    try:
        update_code(conn, code_id, definition="Original definition")
    finally:
        conn.close()

    resp = client.put(
        f"/api/codes/{code_id}",
        data={
            "definition": "",
            "codebook_mode": "audit",
            "current_code_id": code_id,
        },
    )

    assert_audit_codebook_response(resp)
    assert _codebook_row(db_path, code_id)["definition"] is None


def test_definition_update_rejects_folder_rows(client_with_codes):
    client, _coder_id, current_code_id, _other_code_id, db_path = client_with_codes
    folder_id = _create_folder(client, "Folder without definition", db_path)

    resp = client.put(
        f"/api/codes/{folder_id}",
        data={
            "definition": "Folders should reject this",
            "codebook_mode": "audit",
            "current_code_id": current_code_id,
        },
    )

    assert resp.status_code == 200
    assert "Folders do not have definitions." in resp.text
    assert "ace-statusbar-event--err" in resp.text
    assert _codebook_row(db_path, folder_id)["definition"] is None


def test_audit_mode_create_code_returns_audit_sidebar_only(client_with_codes):
    client, _coder_id, code_id, _other_code_id, _db_path = client_with_codes
    resp = client.post(
        "/api/codes",
        data={
            "name": "Audit code",
            "current_index": 0,
            "codebook_mode": "audit",
            "current_code_id": code_id,
        },
    )
    assert_audit_codebook_response(resp)


def test_audit_mode_create_folder_returns_audit_sidebar_only(client_with_codes):
    client, _coder_id, code_id, _other_code_id, _db_path = client_with_codes
    resp = client.post(
        "/api/codes/folder",
        data={
            "name": "Audit folder",
            "current_index": 0,
            "codebook_mode": "audit",
            "current_code_id": code_id,
        },
    )
    assert_audit_codebook_response(resp)


def test_audit_mode_rename_returns_audit_sidebar_only(client_with_codes):
    client, _coder_id, code_id, _other_code_id, _db_path = client_with_codes
    resp = client.put(
        f"/api/codes/{code_id}",
        data={
            "name": "Renamed in audit",
            "current_index": 0,
            "codebook_mode": "audit",
            "current_code_id": code_id,
        },
    )
    assert_audit_codebook_response(resp)


def test_audit_rename_response_marks_current_code_reload(client_with_codes):
    client, _coder_id, code_id, _other_code_id, _db_path = client_with_codes
    resp = client.put(
        f"/api/codes/{code_id}",
        data={
            "name": "Audit renamed",
            "codebook_mode": "audit",
            "current_code_id": code_id,
        },
    )
    assert_audit_codebook_response(resp)
    detail = _audit_mutation_detail(resp)
    assert detail["mode"] == "audit"
    assert detail["operation"] == "update"
    assert detail["affectedCodeIds"] == [code_id]
    assert detail["currentCodeId"] == code_id
    assert detail["auditReload"] is True


def test_undo_code_rename_no_navigate_trigger(client_with_codes):
    """Undoing a codebook-only op (rename) must not emit ace-navigate."""
    client, _coder_id, code_id, _, _db_path = client_with_codes

    resp = client.put(f"/api/codes/{code_id}", data={
        "name": "RenamedCode", "current_index": 0,
    })
    assert resp.status_code == 200

    resp = client.post("/api/undo", data={"current_index": 0})
    assert resp.status_code == 200
    assert "ace-navigate" not in resp.headers.get("HX-Trigger", "")


def test_audit_undo_redo_code_rename_returns_audit_safe_response(client_with_codes):
    client, _coder_id, code_id, _, _db_path = client_with_codes

    resp = client.put(
        f"/api/codes/{code_id}",
        data={
            "name": "Audit undo target",
            "codebook_mode": "audit",
            "current_code_id": code_id,
        },
    )
    assert resp.status_code == 200

    undo_resp = client.post(
        "/api/undo",
        data={
            "codebook_mode": "audit",
            "current_code_id": code_id,
        },
    )
    assert_audit_codebook_response(undo_resp)
    assert "text-panel" not in undo_resp.text
    undo_detail = _audit_mutation_detail(undo_resp)
    assert undo_detail["mode"] == "audit"
    assert undo_detail["currentCodeId"] == code_id
    assert undo_detail["affectedCodeIds"] == [code_id]
    assert undo_detail["auditReload"] is True

    redo_resp = client.post(
        "/api/redo",
        data={
            "codebook_mode": "audit",
            "current_code_id": code_id,
        },
    )
    assert_audit_codebook_response(redo_resp)
    assert "text-panel" not in redo_resp.text
    redo_detail = _audit_mutation_detail(redo_resp)
    assert redo_detail["mode"] == "audit"
    assert redo_detail["currentCodeId"] == code_id
    assert redo_detail["affectedCodeIds"] == [code_id]
    assert redo_detail["auditReload"] is True


def test_undo_code_delete_restores_across_sources(client_with_codes):
    """Deleting a code with annotations on multiple sources soft-deletes them
    all; undo restores every annotation to active state."""
    import sqlite3 as _sqlite3

    client, _coder_id, code_id, _, db_path = client_with_codes

    # Apply the code on source 0 and source 1 (fixture has 2 sources).
    client.post("/api/code/apply", data={
        "current_index": 0, "code_id": code_id,
        "start_offset": 0, "end_offset": 5, "selected_text": "First",
    })
    client.post("/api/code/apply", data={
        "current_index": 1, "code_id": code_id,
        "start_offset": 0, "end_offset": 6, "selected_text": "Second",
    })

    # Sanity: 2 active annotations before delete.
    conn = _sqlite3.connect(db_path)
    conn.row_factory = _sqlite3.Row
    active = conn.execute(
        "SELECT COUNT(*) FROM annotation WHERE deleted_at IS NULL"
    ).fetchone()[0]
    conn.close()
    assert active == 2

    # Delete the code — should cascade soft-delete both annotations.
    resp = client.delete(
        f"/api/codes/{code_id}", params={"current_index": 0}
    )
    assert resp.status_code == 200

    conn = _sqlite3.connect(db_path)
    conn.row_factory = _sqlite3.Row
    active = conn.execute(
        "SELECT COUNT(*) FROM annotation WHERE deleted_at IS NULL"
    ).fetchone()[0]
    conn.close()
    assert active == 0

    # Undo — both annotations restored to active state.
    resp = client.post("/api/undo", data={"current_index": 0})
    assert resp.status_code == 200

    conn = _sqlite3.connect(db_path)
    conn.row_factory = _sqlite3.Row
    active = conn.execute(
        "SELECT id FROM annotation WHERE deleted_at IS NULL"
    ).fetchall()
    conn.close()
    assert len(active) == 2


def test_audit_mode_delete_returns_audit_sidebar_only(client_with_codes):
    client, _coder_id, code_id, _other_code_id, _db_path = client_with_codes
    resp = client.delete(
        f"/api/codes/{code_id}",
        params={
            "current_index": 0,
            "codebook_mode": "audit",
            "current_code_id": code_id,
        },
    )
    assert_audit_codebook_response(resp)


def test_audit_mode_set_parent_returns_audit_sidebar_only(client_with_codes):
    client, _coder_id, current_code_id, code_id, db_path = client_with_codes
    folder_id = _create_folder(client, "Audit parent", db_path)

    resp = client.put(
        f"/api/codes/{code_id}/parent",
        data={
            "parent_id": folder_id,
            "current_index": 0,
            "codebook_mode": "audit",
            "current_code_id": current_code_id,
        },
    )

    assert_audit_codebook_response(resp)
    detail = _audit_mutation_detail(resp)
    assert detail["operation"] == "update"
    assert detail["affectedCodeIds"] == [code_id]
    assert detail["currentCodeId"] == current_code_id
    assert detail["auditReload"] is False


def test_audit_parent_update_undo_redo_reloads_current_code(client_with_codes):
    client, _coder_id, code_id, _other_code_id, db_path = client_with_codes
    folder_id = _create_folder(client, "Audit current parent", db_path)

    resp = client.put(
        f"/api/codes/{code_id}/parent",
        data={
            "parent_id": folder_id,
            "codebook_mode": "audit",
            "current_code_id": code_id,
        },
    )

    assert_audit_codebook_response(resp)
    assert "Saved code folder." in resp.text
    detail = _audit_mutation_detail(resp)
    assert detail["affectedCodeIds"] == [code_id]
    assert detail["auditReload"] is True
    assert _codebook_row(db_path, code_id)["parent_id"] == folder_id

    undo_resp = client.post(
        "/api/undo",
        data={"codebook_mode": "audit", "current_code_id": code_id},
    )

    assert_audit_codebook_response(undo_resp)
    undo_detail = _audit_mutation_detail(undo_resp)
    assert undo_detail["affectedCodeIds"] == [code_id]
    assert undo_detail["auditReload"] is True
    assert _codebook_row(db_path, code_id)["parent_id"] is None

    redo_resp = client.post(
        "/api/redo",
        data={"codebook_mode": "audit", "current_code_id": code_id},
    )

    assert_audit_codebook_response(redo_resp)
    redo_detail = _audit_mutation_detail(redo_resp)
    assert redo_detail["affectedCodeIds"] == [code_id]
    assert redo_detail["auditReload"] is True
    assert _codebook_row(db_path, code_id)["parent_id"] == folder_id


def test_audit_mode_cut_paste_returns_audit_sidebar_only(client_with_codes):
    client, _coder_id, current_code_id, code_id, db_path = client_with_codes
    folder_id = _create_folder(client, "Audit paste", db_path)

    resp = client.post(
        "/api/codes/cut-paste",
        data={
            "code_id": code_id,
            "target_id": folder_id,
            "current_index": 0,
            "codebook_mode": "audit",
            "current_code_id": current_code_id,
        },
    )

    assert_audit_codebook_response(resp)
    detail = _audit_mutation_detail(resp)
    assert detail["operation"] == "post"
    assert detail["affectedCodeIds"] == [code_id]
    assert detail["currentCodeId"] == current_code_id
    assert detail["auditReload"] is False


def test_audit_mode_indent_promote_returns_audit_sidebar_only(client_with_codes):
    client, _coder_id, current_code_id, _code_b, db_path = client_with_codes
    above_code_id = _add_test_code(client, "Audit above", db_path)
    code_id = _add_test_code(client, "Audit below", db_path)

    resp = client.post(
        f"/api/codes/{code_id}/indent-promote",
        data={
            "above_code_id": above_code_id,
            "folder_name": "Audit wrapped",
            "current_index": 0,
            "codebook_mode": "audit",
            "current_code_id": current_code_id,
        },
    )

    assert_audit_codebook_response(resp)
    detail = _audit_mutation_detail(resp)
    assert detail["operation"] == "post"
    assert detail["affectedCodeIds"] == [above_code_id, code_id]
    assert detail["currentCodeId"] == current_code_id
    assert detail["auditReload"] is True
    assert detail["folderListChanged"] is True
    assert json.loads(resp.headers["HX-Trigger-After-Settle"])["ace:folder-wrapped"] == {
        "folder_id": _latest_id_by_name(db_path, "Audit wrapped", "folder"),
    }


def test_audit_mode_reorder_returns_audit_sidebar_only(client_with_codes):
    client, _coder_id, code_a, code_b, _db_path = client_with_codes

    resp = client.post(
        "/api/codes/reorder",
        data={
            "code_ids": json.dumps([code_b, code_a]),
            "current_index": 0,
            "codebook_mode": "audit",
            "current_code_id": code_a,
        },
    )

    assert_audit_codebook_response(resp)
    detail = _audit_mutation_detail(resp)
    assert detail["operation"] == "post"
    assert detail["affectedCodeIds"] == [code_b, code_a]
    assert detail["currentCodeId"] == code_a
    assert detail["auditReload"] is True


def test_audit_delete_current_code_returns_next_canonical_fallback(client_with_codes):
    client, _coder_id, code_a, code_b, db_path = client_with_codes

    conn = sqlite3.connect(db_path)
    try:
        code_c = add_code(conn, "Theme C", "#305FBF")
    finally:
        conn.close()

    resp = client.delete(
        f"/api/codes/{code_b}",
        params={
            "current_index": 0,
            "codebook_mode": "audit",
            "current_code_id": code_b,
        },
    )

    assert_audit_codebook_response(resp)
    detail = _audit_mutation_detail(resp)
    assert detail["operation"] == "delete"
    assert detail["currentCodeId"] == code_b
    assert detail["fallbackCodeId"] == code_c


def test_audit_delete_last_code_returns_previous_canonical_fallback(client_with_codes):
    client, _coder_id, code_a, code_b, _db_path = client_with_codes

    resp = client.delete(
        f"/api/codes/{code_b}",
        params={
            "current_index": 0,
            "codebook_mode": "audit",
            "current_code_id": code_b,
        },
    )

    assert_audit_codebook_response(resp)
    detail = _audit_mutation_detail(resp)
    assert detail["fallbackCodeId"] == code_a


def test_audit_delete_only_code_returns_no_fallback(client_with_codes):
    client, _coder_id, code_a, code_b, _db_path = client_with_codes

    first = client.delete(f"/api/codes/{code_b}", params={"current_index": 0})
    assert first.status_code == 200

    resp = client.delete(
        f"/api/codes/{code_a}",
        params={
            "current_index": 0,
            "codebook_mode": "audit",
            "current_code_id": code_a,
        },
    )

    assert_audit_codebook_response(resp)
    detail = _audit_mutation_detail(resp)
    assert detail["fallbackCodeId"] is None


def test_reorder_codes_noop_does_not_record_undo_entry(client_with_codes):
    """A POST /api/codes/reorder that doesn't change ordering must NOT
    record an undo entry. The client uses this endpoint to re-render the
    sidebar after side-channel mutations; without this guard, one user
    drag takes two undo presses to reverse.
    """
    client, coder_id, code_a, code_b, db_path = client_with_codes

    # First, do a real reorder (swap the two codes) — should record one entry.
    resp = client.post(
        "/api/codes/reorder",
        data={"code_ids": json.dumps([code_b, code_a]), "current_index": 0},
    )
    assert resp.status_code == 200
    assert 'id="code-sidebar"' in resp.text
    assert 'id="text-panel"' not in resp.text

    # Now a no-op reorder (same order) — should NOT record another entry.
    resp = client.post(
        "/api/codes/reorder",
        data={"code_ids": json.dumps([code_b, code_a]), "current_index": 0},
    )
    assert resp.status_code == 200

    # And the empty-list "refresh" pattern from _refreshSidebar — also no-op.
    resp = client.post(
        "/api/codes/reorder",
        data={"code_ids": "[]", "current_index": 0},
    )
    assert resp.status_code == 200

    # One undo should fully reverse the swap. After it, second undo says nothing.
    resp = client.post("/api/undo", data={"current_index": 0})
    assert resp.status_code == 200
    assert "Undid reorder codes" in resp.text

    resp = client.post("/api/undo", data={"current_index": 0})
    assert resp.status_code == 200
    assert "Nothing to undo" in resp.text


def test_invalid_code_name_returns_status_oob_swap(client_with_codes):
    """Code validation error returns OOB swaps into the statusbar fallback and receipt."""
    client, _coder, _a, _b, _path = client_with_codes
    # Whitespace-only name passes Form(...) presence check but fails .strip() guard
    resp = client.post("/api/codes", data={"name": "   "})
    assert resp.status_code == 200
    assert "ace-statusbar-event" in resp.text
    assert "ace-notification-receipt" in resp.text
    assert "ace-notification-receipt--err" in resp.text
    # Errors must also reach screen readers via the assertive live region.
    assert "ace-live-region-assertive" in resp.text
    assert 'id="toast"' not in resp.text


def test_annotate_rejects_folder_id(client_with_codes):
    client, coder_id, _code_a, _code_b, db_path = client_with_codes
    client.cookies.set("coder_id", coder_id)
    folder_id = _create_folder(client, "Themes", db_path)

    resp = client.post(
        "/api/code/apply",
        data={
            "code_id": folder_id,
            "current_index": 0,
            "start_offset": 0,
            "end_offset": 5,
            "selected_text": "First",
        },
    )
    assert resp.status_code == 400


def test_create_folder_route(client_with_codes):
    client, _coder_id, _a, _b, db_path = client_with_codes
    r = client.post(
        "/api/codes/folder",
        data={"name": "Themes", "current_index": 0},
    )
    assert r.status_code == 200
    assert r.headers["HX-Reswap"] == "none"
    # Folder row exists in the DB with kind='folder'
    fid = _latest_id_by_name(db_path, "Themes", "folder")
    assert fid


def test_set_parent_to_folder(client_with_codes):
    client, _coder_id, _a, _b, db_path = client_with_codes
    folder_id = _create_folder(client, "Themes", db_path)
    code_id = _add_test_code(client, "Identity", db_path)
    before_colours = _code_colours(db_path, [code_id])

    r = client.put(
        f"/api/codes/{code_id}/parent",
        data={"parent_id": folder_id, "current_index": 0},
    )
    assert_coding_full_codebook_response(r)
    assert r.headers["HX-Reswap"] == "none"

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT parent_id FROM codebook_code WHERE id = ?", (code_id,),
    ).fetchone()
    conn.close()
    assert row["parent_id"] == folder_id
    assert _code_colours(db_path, [code_id]) == before_colours


def test_set_folder_parent_to_folder(client_with_codes):
    client, _coder_id, _a, _b, db_path = client_with_codes
    outer_id = _create_folder(client, "Outer", db_path)
    inner_id = _create_folder(client, "Inner", db_path)

    r = client.put(
        f"/api/codes/{inner_id}/parent",
        data={"parent_id": outer_id, "current_index": 0},
    )
    assert r.status_code == 200, r.text

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT parent_id FROM codebook_code WHERE id = ?", (inner_id,),
    ).fetchone()
    conn.close()
    assert row["parent_id"] == outer_id


def test_set_folder_parent_to_descendant_rejected(client_with_codes):
    client, _coder_id, _a, _b, db_path = client_with_codes
    outer_id = _create_folder(client, "Outer", db_path)
    inner_id = _create_folder(client, "Inner", db_path)
    client.put(
        f"/api/codes/{inner_id}/parent",
        data={"parent_id": outer_id, "current_index": 0},
    )

    r = client.put(
        f"/api/codes/{outer_id}/parent",
        data={"parent_id": inner_id, "current_index": 0},
    )
    assert r.status_code == 400


def test_set_parent_to_root(client_with_codes):
    client, _coder_id, _a, _b, db_path = client_with_codes
    folder_id = _create_folder(client, "Themes", db_path)
    code_id = _add_test_code(client, "Identity", db_path, parent_id=folder_id)
    before_colours = _code_colours(db_path, [code_id])

    r = client.put(
        f"/api/codes/{code_id}/parent",
        data={"parent_id": "", "current_index": 0},
    )
    assert r.status_code == 200
    assert r.headers["HX-Reswap"] == "none"

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT parent_id FROM codebook_code WHERE id = ?", (code_id,),
    ).fetchone()
    conn.close()
    assert row["parent_id"] is None
    assert _code_colours(db_path, [code_id]) == before_colours


def test_set_parent_to_code_rejected(client_with_codes):
    client, _coder_id, code_a, code_b, _db_path = client_with_codes
    # Both code_a and code_b are kind='code'. Moving b under a must fail.
    r = client.put(
        f"/api/codes/{code_b}/parent",
        data={"parent_id": code_a, "current_index": 0},
    )
    assert r.status_code == 400


def test_cut_paste_moves_code(client_with_codes):
    client, _coder_id, _a, _b, db_path = client_with_codes
    folder_id = _create_folder(client, "Themes", db_path)
    code_id = _add_test_code(client, "Identity", db_path)

    r = client.post(
        "/api/codes/cut-paste",
        data={"code_id": code_id, "target_id": folder_id, "current_index": 0},
    )
    assert_coding_full_codebook_response(r)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT parent_id FROM codebook_code WHERE id = ?", (code_id,),
    ).fetchone()
    conn.close()
    assert row["parent_id"] == folder_id


def test_rename_group_route_removed(client_with_codes):
    client, *_ = client_with_codes
    r = client.put(
        "/api/codes/rename-group",
        data={"old_name": "x", "new_name": "y"},
    )
    assert r.status_code == 404


def test_indent_promote_creates_folder_and_moves_both_codes(client_with_codes):
    client, _coder_id, _a, _b, db_path = client_with_codes
    a = _add_test_code(client, "Alpha", db_path)
    b = _add_test_code(client, "Beta", db_path)
    r = client.post(
        f"/api/codes/{b}/indent-promote",
        data={
            "above_code_id": a,
            "folder_name": "Wrapped",
            "current_index": 0,
        },
    )
    assert_coding_full_codebook_response(r)

    # Folder exists; both codes parented to it.
    fid = _latest_id_by_name(db_path, "Wrapped", "folder")
    assert fid
    assert json.loads(r.headers["HX-Trigger-After-Settle"])["ace:folder-wrapped"] == {
        "folder_id": fid,
    }
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, parent_id FROM codebook_code WHERE id IN (?, ?)",
        (a, b),
    ).fetchall()
    conn.close()
    parents = {r["id"]: r["parent_id"] for r in rows}
    assert parents[a] == fid
    assert parents[b] == fid


def test_indent_promote_rolls_back_on_name_collision(client_with_codes):
    client, _coder_id, _a, _b, db_path = client_with_codes
    # Pre-create the folder name we'll collide with.
    existing = _create_folder(client, "Taken", db_path)
    a = _add_test_code(client, "Alpha", db_path)
    b = _add_test_code(client, "Beta", db_path)

    r = client.post(
        f"/api/codes/{b}/indent-promote",
        data={
            "above_code_id": a,
            "folder_name": "Taken",
            "current_index": 0,
        },
    )
    # Returns OOB status fragment (200) carrying the error message; transaction rolled back.
    assert r.status_code == 200
    assert "ace:folder-wrapped" not in r.headers.get("HX-Trigger-After-Settle", "")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, parent_id FROM codebook_code WHERE id IN (?, ?)",
        (a, b),
    ).fetchall()
    # Confirm only one folder named 'Taken' (the pre-existing one).
    folder_count = conn.execute(
        "SELECT COUNT(*) FROM codebook_code WHERE name = 'Taken' AND kind = 'folder' AND deleted_at IS NULL"
    ).fetchone()[0]
    conn.close()
    assert folder_count == 1
    parents = {r["id"]: r["parent_id"] for r in rows}
    # Both codes still at root — no half-built folder, no orphan move.
    assert parents[a] is None
    assert parents[b] is None
    assert existing  # silence unused-var lint


def test_indent_promote_invalid_above_code_id_returns_400(client_with_codes):
    client, _coder_id, _a, _b, db_path = client_with_codes
    b = _add_test_code(client, "Beta", db_path)
    r = client.post(
        f"/api/codes/{b}/indent-promote",
        data={
            "above_code_id": "does-not-exist",
            "folder_name": "Wrapped",
            "current_index": 0,
        },
    )
    assert r.status_code == 400


def test_reorder_in_scope_updates_sort_order_within_root(client_with_codes):
    """POST /api/codes/reorder-in-scope rewrites sort_order for the listed
    ids in the order they're passed (root scope = empty parent_id)."""
    client, _coder_id, a, b, db_path = client_with_codes
    cc = _add_test_code(client, "Charlie", db_path)

    # Reorder root: Charlie, Alpha (a), Bravo (b)
    r = client.post(
        "/api/codes/reorder-in-scope",
        data={
            "code_ids": json.dumps([cc, a, b]),
            "parent_id": "",
            "current_index": 0,
        },
    )
    assert r.status_code == 200, r.text

    orders = _sort_orders_at_root(db_path)
    assert orders[cc] == 0
    assert orders[a] == 1
    assert orders[b] == 2


def test_reorder_in_scope_preserves_code_colours(client_with_codes):
    client, _coder_id, a, b, db_path = client_with_codes
    cc = _add_test_code(client, "Charlie", db_path)
    before = _code_colours(db_path, [a, b, cc])

    r = client.post(
        "/api/codes/reorder-in-scope",
        data={
            "code_ids": json.dumps([cc, b, a]),
            "parent_id": "",
            "current_index": 0,
        },
    )
    assert r.status_code == 200, r.text

    assert _code_colours(db_path, [a, b, cc]) == before


def test_reorder_in_scope_returns_text_panel_and_sidebar(client_with_codes):
    """The route returns the unified `_render_full_coding_oob` shape so the
    count chips on the text panel + sidebar stay in sync."""
    client, _coder_id, a, b, _db_path = client_with_codes
    r = client.post(
        "/api/codes/reorder-in-scope",
        data={
            "code_ids": json.dumps([b, a]),
            "parent_id": "",
            "current_index": 0,
        },
    )
    assert r.status_code == 200
    # text-panel primary swap + sidebar OOB
    assert 'id="text-panel"' in r.text
    assert 'id="code-sidebar"' in r.text
    assert 'hx-swap-oob' in r.text
    assert 'class="ace-statusbar-event ace-statusbar-event--ok"' in r.text
    assert '>Saved</span>' in r.text


def test_keyboard_reorder_returns_status_without_source_fragments(client_with_codes):
    client, _coder_id, a, b, db_path = client_with_codes
    r = client.post(
        "/api/codes/reorder-in-scope",
        data={
            "code_ids": json.dumps([b, a]),
            "parent_id": "",
            "current_index": 0,
            "_ace_reorder_request_id": "1",
        },
    )
    assert r.status_code == 200
    assert r.headers["HX-Reswap"] == "none"
    assert 'class="ace-statusbar-event ace-statusbar-event--ok"' in r.text
    assert 'id="text-panel"' not in r.text
    assert 'id="ace-ann-data"' not in r.text
    assert 'id="ace-right-inspector"' not in r.text
    orders = _sort_orders_at_root(db_path)
    assert orders[b] == 0
    assert orders[a] == 1


def test_audit_mode_reorder_in_scope_returns_audit_sidebar_only(client_with_codes):
    client, _coder_id, a, b, _db_path = client_with_codes
    r = client.post(
        "/api/codes/reorder-in-scope",
        data={
            "code_ids": json.dumps([b, a]),
            "parent_id": "",
            "current_index": 0,
            "codebook_mode": "audit",
            "current_code_id": a,
        },
    )
    assert_audit_codebook_response(r)


def test_reorder_in_scope_within_folder(client_with_codes):
    """Reorder works within a folder scope — only rows under that parent
    get their sort_order updated."""
    client, _coder_id, _a, _b, db_path = client_with_codes
    folder_id = _create_folder(client, "Themes", db_path)
    x = _add_test_code(client, "FX", db_path, parent_id=folder_id)
    y = _add_test_code(client, "FY", db_path, parent_id=folder_id)
    z = _add_test_code(client, "FZ", db_path, parent_id=folder_id)

    # Reorder folder: FZ, FX, FY
    r = client.post(
        "/api/codes/reorder-in-scope",
        data={
            "code_ids": json.dumps([z, x, y]),
            "parent_id": folder_id,
            "current_index": 0,
        },
    )
    assert r.status_code == 200, r.text

    orders = _sort_orders_in_folder(db_path, folder_id)
    assert orders[z] == 0
    assert orders[x] == 1
    assert orders[y] == 2


def test_reorder_in_scope_ignores_codes_outside_scope(client_with_codes):
    """If the client sends ids that live in a different scope, the UPDATE
    is filtered to the requested parent — out-of-scope rows are untouched.

    This is defensive: a stale client (e.g. mid-drag DOM) can't accidentally
    move a code from one folder into another via the reorder endpoint.
    """
    client, _coder_id, root_a, root_b, db_path = client_with_codes
    folder_id = _create_folder(client, "Themes", db_path)
    inside = _add_test_code(client, "Inside", db_path, parent_id=folder_id)

    before_root = _sort_orders_at_root(db_path)
    before_folder = _sort_orders_in_folder(db_path, folder_id)

    # Pretend client (incorrectly) lists a root code in the folder scope.
    r = client.post(
        "/api/codes/reorder-in-scope",
        data={
            "code_ids": json.dumps([inside, root_a]),
            "parent_id": folder_id,
            "current_index": 0,
        },
    )
    assert r.status_code == 200, r.text

    after_root = _sort_orders_at_root(db_path)
    after_folder = _sort_orders_in_folder(db_path, folder_id)

    # root_a's sort_order must NOT have changed (it's still in root scope).
    assert after_root[root_a] == before_root[root_a]
    assert after_root[root_b] == before_root[root_b]
    # The in-scope row was renumbered to position 0.
    assert after_folder[inside] == 0
    # No spurious row got reparented.
    assert set(after_folder.keys()) == set(before_folder.keys())


def test_reorder_in_scope_records_undo(client_with_codes):
    """Drag-reorder must be undoable — a Z press right after a swap puts
    the codes back in their previous order. Regression guard: the route
    used to silently skip undo, so Z would either pop an unrelated entry
    or report "Nothing to undo"."""
    client, _coder_id, a, b, db_path = client_with_codes

    before = _sort_orders_at_root(db_path)

    r = client.post(
        "/api/codes/reorder-in-scope",
        data={
            "code_ids": json.dumps([b, a]),
            "parent_id": "",
            "current_index": 0,
        },
    )
    assert r.status_code == 200
    after_swap = _sort_orders_at_root(db_path)
    assert after_swap[b] < after_swap[a], "swap should put b before a"

    r = client.post("/api/undo", data={"current_index": 0})
    assert r.status_code == 200
    assert "Undid reorder codes" in r.text

    after_undo = _sort_orders_at_root(db_path)
    assert after_undo == before, "undo must restore prior sort_order"


def test_reorder_in_scope_noop_does_not_record(client_with_codes):
    """Re-saving the current order is a no-op — the undo stack stays clean
    so one user drag is one Z press, not two. Mirrors the legacy
    /codes/reorder no-op behaviour."""
    client, _coder_id, a, b, _db_path = client_with_codes

    # Real swap first to land sort_order at 0,1 (the route always renumbers
    # from 0, so the fixture's 1,2 needs to be normalised before identity
    # comparisons make sense).
    r = client.post(
        "/api/codes/reorder-in-scope",
        data={"code_ids": json.dumps([b, a]), "parent_id": "", "current_index": 0},
    )
    assert r.status_code == 200

    # Identity reorder of the new state — should NOT record an entry.
    r = client.post(
        "/api/codes/reorder-in-scope",
        data={"code_ids": json.dumps([b, a]), "parent_id": "", "current_index": 0},
    )
    assert r.status_code == 200

    # First undo reverses the swap; second says nothing — confirms the
    # identity call did not push.
    r = client.post("/api/undo", data={"current_index": 0})
    assert r.status_code == 200
    assert "Undid reorder codes" in r.text
    r = client.post("/api/undo", data={"current_index": 0})
    assert r.status_code == 200
    assert "Nothing to undo" in r.text


def test_reorder_in_scope_invalid_json_returns_oob_status(client_with_codes):
    """Malformed code_ids must not 500 — return an OOB status fragment."""
    client, *_ = client_with_codes
    r = client.post(
        "/api/codes/reorder-in-scope",
        data={
            "code_ids": "not-json",
            "parent_id": "",
            "current_index": 0,
        },
    )
    assert r.status_code == 200
    assert "Invalid code_ids format" in r.text
    assert '>Saved</span>' not in r.text


def test_create_code_palette_unaffected_by_folder_count(client_with_codes):
    """F2 — `create_code` palette index counts only code rows, not folders.

    Two scenarios with the same code-count must yield the same colour even
    when the second one has extra folders sitting between them.
    """
    from ace.db.connection import open_project
    from ace.models.codebook import next_colour

    client, _coder, _a, _b, db_path = client_with_codes

    conn = open_project(db_path)
    try:
        existing_colours = [
            r["colour"]
            for r in conn.execute(
                "SELECT colour FROM codebook_code WHERE deleted_at IS NULL AND kind = 'code'"
            ).fetchall()
        ]
    finally:
        conn.close()

    expected_colour = next_colour(len(existing_colours), existing_colours)

    r = client.post("/api/codes", data={"name": "Charlie", "current_index": 0})
    assert r.status_code == 200

    conn = open_project(db_path)
    try:
        row = conn.execute(
            "SELECT colour FROM codebook_code WHERE name = ?", ("Charlie",)
        ).fetchone()
    finally:
        conn.close()
    assert row["colour"].upper() == expected_colour.upper()

    # Create a folder, then a fourth code. With folders included in the
    # palette lookup (the bug), the colour would shift. Filtering
    # `kind = 'code'` keeps the sequence independent of folders.
    r = client.post("/api/codes/folder", data={"name": "Themes", "current_index": 0})
    assert r.status_code == 200

    colours_with_charlie = [*existing_colours, row["colour"]]
    expected_after_folder = next_colour(len(colours_with_charlie), colours_with_charlie)
    r = client.post("/api/codes", data={"name": "Delta", "current_index": 0})
    assert r.status_code == 200

    conn = open_project(db_path)
    try:
        row = conn.execute(
            "SELECT colour FROM codebook_code WHERE name = ?", ("Delta",)
        ).fetchone()
    finally:
        conn.close()
    assert row["colour"].upper() == expected_after_folder.upper()


def test_delete_code_404_on_unknown_id(client_with_codes):
    """F4 — DELETE /api/codes/{id} returns 404 for a missing id, no undo entry."""
    client, *_ = client_with_codes
    r = client.delete("/api/codes/this-id-does-not-exist", params={"current_index": 0})
    assert r.status_code == 404

    # The 404 should NOT have pushed an undo entry.
    r = client.post("/api/undo", data={"current_index": 0})
    assert r.status_code == 200
    assert "Nothing to undo" in r.text


def test_cut_paste_to_root_with_empty_target(client_with_codes):
    """F5 — POST /api/codes/cut-paste accepts target_id="" as 'paste to root'."""
    from ace.db.connection import open_project
    from ace.models.codebook import add_folder, move_code_to_parent

    client, _coder, code_a, _b, db_path = client_with_codes

    # Move Theme A into a folder so we have something to "cut back to root".
    conn = open_project(db_path)
    try:
        fid = add_folder(conn, "Themes")
        move_code_to_parent(conn, code_a, fid)
    finally:
        conn.close()

    r = client.post(
        "/api/codes/cut-paste",
        data={"code_id": code_a, "target_id": "", "current_index": 0},
    )
    assert r.status_code == 200, r.text

    conn = open_project(db_path)
    try:
        parent = conn.execute(
            "SELECT parent_id FROM codebook_code WHERE id = ?", (code_a,)
        ).fetchone()["parent_id"]
    finally:
        conn.close()
    assert parent is None, "code should be back at root scope"


def test_cut_paste_404_on_unknown_target(client_with_codes):
    """F5 sibling — non-empty target_id that doesn't exist still 404s."""
    client, _coder, code_a, _b, _db = client_with_codes
    r = client.post(
        "/api/codes/cut-paste",
        data={"code_id": code_a, "target_id": "no-such-id", "current_index": 0},
    )
    assert r.status_code == 404


def test_convert_unannotated_code_to_folder_route_records_undo(client_with_codes):
    from ace.db.connection import open_project

    client, _coder, code_a, _b, db_path = client_with_codes

    r = client.post(
        f"/api/codes/{code_a}/convert-to-folder",
        data={"current_index": 0},
    )
    assert r.status_code == 200, r.text

    conn = open_project(db_path)
    try:
        row = conn.execute(
            "SELECT kind, colour FROM codebook_code WHERE id = ?",
            (code_a,),
        ).fetchone()
    finally:
        conn.close()
    assert row["kind"] == "folder"
    assert row["colour"] == ""

    r = client.post("/api/undo", data={"current_index": 0})
    assert r.status_code == 200

    conn = open_project(db_path)
    try:
        row = conn.execute(
            "SELECT kind, colour FROM codebook_code WHERE id = ?",
            (code_a,),
        ).fetchone()
    finally:
        conn.close()
    assert row["kind"] == "code"
    assert row["colour"] == "#BF6030"


def test_convert_annotated_code_to_folder_route_preserves_annotations(client_with_codes):
    from ace.db.connection import open_project
    from ace.models.annotation import add_annotation

    client, coder_id, code_a, _b, db_path = client_with_codes

    conn = open_project(db_path)
    try:
        source_id = conn.execute("SELECT id FROM source ORDER BY display_id LIMIT 1").fetchone()["id"]
        ann_id = add_annotation(conn, source_id, coder_id, code_a, 0, 5, "First")
    finally:
        conn.close()

    r = client.post(
        f"/api/codes/{code_a}/convert-to-folder",
        data={"current_index": 0},
    )
    assert r.status_code == 200, r.text

    conn = open_project(db_path)
    try:
        parent = conn.execute(
            "SELECT kind, colour FROM codebook_code WHERE id = ?",
            (code_a,),
        ).fetchone()
        child = conn.execute(
            "SELECT id, kind, name, colour, parent_id, deleted_at "
            "FROM codebook_code WHERE parent_id = ? AND kind = 'code'",
            (code_a,),
        ).fetchone()
        ann = conn.execute(
            "SELECT code_id FROM annotation WHERE id = ?",
            (ann_id,),
        ).fetchone()
    finally:
        conn.close()

    assert parent["kind"] == "folder"
    assert parent["colour"] == ""
    assert child["name"] == "Theme A"
    assert child["colour"] == "#BF6030"
    assert child["deleted_at"] is None
    assert ann["code_id"] == child["id"]

    r = client.post("/api/undo", data={"current_index": 0})
    assert r.status_code == 200

    conn = open_project(db_path)
    try:
        parent = conn.execute(
            "SELECT kind, colour FROM codebook_code WHERE id = ?",
            (code_a,),
        ).fetchone()
        child_after_undo = conn.execute(
            "SELECT deleted_at FROM codebook_code WHERE id = ?",
            (child["id"],),
        ).fetchone()
        ann_after_undo = conn.execute(
            "SELECT code_id FROM annotation WHERE id = ?",
            (ann_id,),
        ).fetchone()
    finally:
        conn.close()
    assert parent["kind"] == "code"
    assert parent["colour"] == "#BF6030"
    assert child_after_undo["deleted_at"] is not None
    assert ann_after_undo["code_id"] == code_a

    r = client.post("/api/redo", data={"current_index": 0})
    assert r.status_code == 200

    conn = open_project(db_path)
    try:
        parent = conn.execute(
            "SELECT kind FROM codebook_code WHERE id = ?",
            (code_a,),
        ).fetchone()
        child_after_redo = conn.execute(
            "SELECT deleted_at FROM codebook_code WHERE id = ?",
            (child["id"],),
        ).fetchone()
        ann_after_redo = conn.execute(
            "SELECT code_id FROM annotation WHERE id = ?",
            (ann_id,),
        ).fetchone()
    finally:
        conn.close()
    assert parent["kind"] == "folder"
    assert child_after_redo["deleted_at"] is None
    assert ann_after_redo["code_id"] == child["id"]


def test_convert_annotated_defined_code_to_folder_moves_definition_to_child_and_undo_restores(
    client_with_codes,
):
    from ace.db.connection import open_project
    from ace.models.annotation import add_annotation

    client, coder_id, code_a, _b, db_path = client_with_codes
    conn = open_project(db_path)
    try:
        conn.execute(
            "UPDATE codebook_code SET definition = ? WHERE id = ?",
            ("Original definition", code_a),
        )
        conn.commit()
        source_id = conn.execute(
            "SELECT id FROM source ORDER BY display_id LIMIT 1"
        ).fetchone()["id"]
        ann_id = add_annotation(conn, source_id, coder_id, code_a, 0, 5, "First")
    finally:
        conn.close()

    resp = client.post(
        f"/api/codes/{code_a}/convert-to-folder",
        data={"current_index": 0},
    )

    assert resp.status_code == 200, resp.text
    parent = _codebook_row(db_path, code_a)
    child = _child_code_for_folder(db_path, code_a)
    assert parent["kind"] == "folder"
    assert parent["definition"] is None
    assert child["definition"] == "Original definition"

    undo_resp = client.post("/api/undo", data={"current_index": 0})

    assert undo_resp.status_code == 200
    parent_after_undo = _codebook_row(db_path, code_a)
    child_after_undo = _codebook_row(db_path, child["id"])
    assert parent_after_undo["kind"] == "code"
    assert parent_after_undo["definition"] == "Original definition"
    assert child_after_undo["deleted_at"] is not None

    redo_resp = client.post("/api/redo", data={"current_index": 0})

    assert redo_resp.status_code == 200
    parent_after_redo = _codebook_row(db_path, code_a)
    child_after_redo = _codebook_row(db_path, child["id"])
    assert parent_after_redo["kind"] == "folder"
    assert parent_after_redo["definition"] is None
    assert child_after_redo["deleted_at"] is None
    assert child_after_redo["definition"] == "Original definition"

    conn = open_project(db_path)
    try:
        ann = conn.execute(
            "SELECT code_id FROM annotation WHERE id = ?",
            (ann_id,),
        ).fetchone()
    finally:
        conn.close()
    assert ann["code_id"] == child["id"]


def test_convert_unannotated_defined_code_to_folder_clears_definition_and_undo_restores(
    client_with_codes,
):
    from ace.db.connection import open_project

    client, _coder_id, code_a, _b, db_path = client_with_codes
    conn = open_project(db_path)
    try:
        conn.execute(
            "UPDATE codebook_code SET definition = ? WHERE id = ?",
            ("Original definition", code_a),
        )
        conn.commit()
    finally:
        conn.close()

    resp = client.post(
        f"/api/codes/{code_a}/convert-to-folder",
        data={"current_index": 0},
    )

    assert resp.status_code == 200, resp.text
    parent = _codebook_row(db_path, code_a)
    assert parent["kind"] == "folder"
    assert parent["definition"] is None

    undo_resp = client.post("/api/undo", data={"current_index": 0})

    assert undo_resp.status_code == 200
    parent_after_undo = _codebook_row(db_path, code_a)
    assert parent_after_undo["kind"] == "code"
    assert parent_after_undo["definition"] == "Original definition"

    redo_resp = client.post("/api/redo", data={"current_index": 0})

    assert redo_resp.status_code == 200
    parent_after_redo = _codebook_row(db_path, code_a)
    assert parent_after_redo["kind"] == "folder"
    assert parent_after_redo["definition"] is None


def test_audit_convert_code_to_folder_emits_audit_reload_for_folder_list(
    client_with_codes,
):
    from ace.db.connection import open_project
    from ace.models.annotation import add_annotation

    client, coder_id, code_a, code_b, db_path = client_with_codes
    conn = open_project(db_path)
    try:
        source_id = conn.execute(
            "SELECT id FROM source ORDER BY display_id LIMIT 1"
        ).fetchone()["id"]
        add_annotation(conn, source_id, coder_id, code_a, 0, 5, "First")
    finally:
        conn.close()

    resp = client.post(
        f"/api/codes/{code_a}/convert-to-folder",
        data={
            "current_index": 0,
            "codebook_mode": "audit",
            "current_code_id": code_b,
        },
    )

    assert_audit_codebook_response(resp)
    child = _child_code_for_folder(db_path, code_a)
    detail = _audit_mutation_detail(resp)
    assert detail["operation"] == "post"
    assert detail["currentCodeId"] == code_b
    assert detail["affectedCodeIds"] == [code_a, child["id"]]
    assert detail["auditReload"] is True
    assert detail["folderListChanged"] is True
    assert detail["fallbackCodeId"] is None


def test_audit_convert_current_unannotated_only_code_has_no_reload_or_fallback(
    client_with_sources_no_codes,
):
    from ace.db.connection import open_project

    client = client_with_sources_no_codes
    db_path = client.app.state.project_path
    conn = open_project(db_path)
    try:
        code_id = add_code(conn, "Only code", "#123456")
    finally:
        conn.close()

    resp = client.post(
        f"/api/codes/{code_id}/convert-to-folder",
        data={
            "current_index": 0,
            "codebook_mode": "audit",
            "current_code_id": code_id,
        },
    )

    assert_audit_codebook_response(resp)
    detail = _audit_mutation_detail(resp)
    assert detail["affectedCodeIds"] == [code_id]
    assert detail["currentCodeId"] == code_id
    assert detail["fallbackCodeId"] is None
    assert detail["auditReload"] is False
    assert detail["folderListChanged"] is True


def test_audit_convert_undo_redo_reports_folder_list_and_fallbacks(
    client_with_codes,
):
    from ace.db.connection import open_project
    from ace.models.annotation import add_annotation

    client, coder_id, code_a, _code_b, db_path = client_with_codes
    conn = open_project(db_path)
    try:
        source_id = conn.execute(
            "SELECT id FROM source ORDER BY display_id LIMIT 1"
        ).fetchone()["id"]
        add_annotation(conn, source_id, coder_id, code_a, 0, 5, "First")
    finally:
        conn.close()

    convert_resp = client.post(
        f"/api/codes/{code_a}/convert-to-folder",
        data={
            "current_index": 0,
            "codebook_mode": "audit",
            "current_code_id": code_a,
        },
    )
    assert_audit_codebook_response(convert_resp)
    child = _child_code_for_folder(db_path, code_a)
    convert_detail = _audit_mutation_detail(convert_resp)
    assert convert_detail["fallbackCodeId"] == child["id"]

    undo_resp = client.post(
        "/api/undo",
        data={
            "codebook_mode": "audit",
            "current_code_id": child["id"],
        },
    )

    assert_audit_codebook_response(undo_resp)
    undo_detail = _audit_mutation_detail(undo_resp)
    assert undo_detail["affectedCodeIds"] == [code_a, child["id"]]
    assert undo_detail["fallbackCodeId"] == code_a
    assert undo_detail["auditReload"] is False
    assert undo_detail["folderListChanged"] is True

    redo_resp = client.post(
        "/api/redo",
        data={
            "codebook_mode": "audit",
            "current_code_id": code_a,
        },
    )

    assert_audit_codebook_response(redo_resp)
    redo_detail = _audit_mutation_detail(redo_resp)
    assert redo_detail["affectedCodeIds"] == [code_a, child["id"]]
    assert redo_detail["fallbackCodeId"] == child["id"]
    assert redo_detail["auditReload"] is False
    assert redo_detail["folderListChanged"] is True


def test_audit_create_folder_undo_redo_marks_folder_list_changed(client_with_codes):
    client, _coder_id, current_code_id, _other_code_id, db_path = client_with_codes

    create_resp = client.post(
        "/api/codes/folder",
        data={
            "name": "Undoable audit folder",
            "codebook_mode": "audit",
            "current_code_id": current_code_id,
        },
    )
    assert_audit_codebook_response(create_resp)
    folder_id = _latest_id_by_name(db_path, "Undoable audit folder", "folder")

    undo_resp = client.post(
        "/api/undo",
        data={
            "codebook_mode": "audit",
            "current_code_id": current_code_id,
        },
    )

    assert_audit_codebook_response(undo_resp)
    undo_detail = _audit_mutation_detail(undo_resp)
    assert undo_detail["affectedCodeIds"] == [folder_id]
    assert undo_detail["auditReload"] is True
    assert undo_detail["folderListChanged"] is True

    redo_resp = client.post(
        "/api/redo",
        data={
            "codebook_mode": "audit",
            "current_code_id": current_code_id,
        },
    )

    assert_audit_codebook_response(redo_resp)
    redo_detail = _audit_mutation_detail(redo_resp)
    assert redo_detail["affectedCodeIds"] == [folder_id]
    assert redo_detail["auditReload"] is True
    assert redo_detail["folderListChanged"] is True


def test_audit_delete_folder_undo_redo_marks_folder_list_changed(client_with_codes):
    client, _coder_id, current_code_id, _other_code_id, db_path = client_with_codes
    folder_id = _create_folder(client, "Deleted audit folder", db_path)

    delete_resp = client.delete(
        f"/api/codes/{folder_id}",
        params={
            "codebook_mode": "audit",
            "current_code_id": current_code_id,
        },
    )
    assert_audit_codebook_response(delete_resp)
    delete_detail = _audit_mutation_detail(delete_resp)
    assert delete_detail["folderListChanged"] is True

    undo_resp = client.post(
        "/api/undo",
        data={
            "codebook_mode": "audit",
            "current_code_id": current_code_id,
        },
    )

    assert_audit_codebook_response(undo_resp)
    undo_detail = _audit_mutation_detail(undo_resp)
    assert undo_detail["affectedCodeIds"] == [folder_id]
    assert undo_detail["auditReload"] is True
    assert undo_detail["folderListChanged"] is True

    redo_resp = client.post(
        "/api/redo",
        data={
            "codebook_mode": "audit",
            "current_code_id": current_code_id,
        },
    )

    assert_audit_codebook_response(redo_resp)
    redo_detail = _audit_mutation_detail(redo_resp)
    assert redo_detail["affectedCodeIds"] == [folder_id]
    assert redo_detail["auditReload"] is True
    assert redo_detail["folderListChanged"] is True


def test_reorder_in_scope_accepts_folder_rows(client_with_codes):
    """Nested folders require mixed code/folder sibling reorder in any scope."""
    from ace.db.connection import open_project
    from ace.models.codebook import add_folder

    client, _coder, code_a, code_b, db_path = client_with_codes

    conn = open_project(db_path)
    try:
        fid = add_folder(conn, "Themes")
        before = conn.execute(
            "SELECT sort_order FROM codebook_code WHERE id = ?", (fid,)
        ).fetchone()["sort_order"]
    finally:
        conn.close()

    # Send the folder id at index 0. The mixed-scope route should honour it.
    r = client.post(
        "/api/codes/reorder-in-scope",
        data={
            "code_ids": json.dumps([fid, code_a, code_b]),
            "parent_id": "",
            "current_index": 0,
        },
    )
    assert r.status_code == 200

    conn = open_project(db_path)
    try:
        after = conn.execute(
            "SELECT sort_order FROM codebook_code WHERE id = ?", (fid,)
        ).fetchone()["sort_order"]
    finally:
        conn.close()
    assert before != 0
    assert after == 0, "folder sort_order should be updated by reorder-in-scope"


def test_set_parent_route_respects_target_order(client_with_codes):
    """Cross-scope drag sends the destination sibling order with the parent move."""
    from ace.db.connection import open_project
    from ace.models.codebook import add_folder

    client, _coder, _code_a, _code_b, db_path = client_with_codes

    conn = open_project(db_path)
    try:
        target_folder = add_folder(conn, "Target")
        first = _add_test_code(client, "First child", db_path, parent_id=target_folder)
        second = _add_test_code(client, "Second child", db_path, parent_id=target_folder)
        moving_folder = add_folder(conn, "Moving folder")
    finally:
        conn.close()
    before_colours = _code_colours(db_path, [first, second])

    response = client.put(
        f"/api/codes/{moving_folder}/parent",
        data={
            "parent_id": target_folder,
            "target_order_ids": json.dumps([first, moving_folder, second]),
            "current_index": 0,
        },
    )
    assert response.status_code == 200
    assert response.headers["HX-Reswap"] == "none"

    conn = open_project(db_path)
    try:
        rows = conn.execute(
            "SELECT id FROM codebook_code "
            "WHERE parent_id = ? AND deleted_at IS NULL "
            "ORDER BY sort_order",
            (target_folder,),
        ).fetchall()
    finally:
        conn.close()
    assert [row["id"] for row in rows] == [first, moving_folder, second]
    assert _code_colours(db_path, [first, second]) == before_colours

    response = client.post("/api/undo", data={"current_index": 0})
    assert response.status_code == 200

    conn = open_project(db_path)
    try:
        rows = conn.execute(
            "SELECT id FROM codebook_code "
            "WHERE parent_id = ? AND deleted_at IS NULL "
            "ORDER BY sort_order",
            (target_folder,),
        ).fetchall()
        parent_after_undo = conn.execute(
            "SELECT parent_id FROM codebook_code WHERE id = ?",
            (moving_folder,),
        ).fetchone()["parent_id"]
    finally:
        conn.close()
    assert [row["id"] for row in rows] == [first, second]
    assert parent_after_undo is None

    response = client.post("/api/redo", data={"current_index": 0})
    assert response.status_code == 200

    conn = open_project(db_path)
    try:
        rows = conn.execute(
            "SELECT id FROM codebook_code "
            "WHERE parent_id = ? AND deleted_at IS NULL "
            "ORDER BY sort_order",
            (target_folder,),
        ).fetchall()
    finally:
        conn.close()
    assert [row["id"] for row in rows] == [first, moving_folder, second]


def test_codebook_preview_routes_report_duplicate_headings(
    client_with_sources_no_codes, tmp_path
):
    client = client_with_sources_no_codes
    csv_path = tmp_path / "dup-codebook.csv"
    csv_path.write_text(
        "name,definition,definition\nTheme,Important original definition,\n",
        encoding="utf-8",
    )

    preview = client.post(
        "/api/codes/import/preview-path",
        data={"path": str(csv_path)},
    )
    assert preview.status_code == 200
    assert "Duplicate column heading" in preview.text
    assert "<dialog" not in preview.text

    mapped = client.post(
        "/api/codes/import/preview-map",
        data={
            "path": str(csv_path),
            "name_column": "name",
            "definition_column": "definition",
        },
    )
    assert mapped.status_code == 200
    payload = mapped.json()
    assert payload["disabled"] is True
    assert payload["codes_json"] == "[]"
    assert "Duplicate column heading" in payload["preview_html"]

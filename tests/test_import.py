"""Tests for the import page and API routes."""

import html
import json
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from html.parser import HTMLParser
from pathlib import Path

import openpyxl
import pytest
from fastapi.testclient import TestClient

import ace.services.importer as importer
from ace.app import create_app
from ace.db.connection import create_project, open_project
from ace.models.source import add_source, get_source_content, list_sources


@pytest.fixture()
def client_with_project(tmp_path):
    """Create a .ace project, set app state, return (client, tmp_path)."""
    app = create_app()
    db_path = tmp_path / "test.ace"
    conn = create_project(str(db_path), "Test Project")
    conn.close()

    with TestClient(app, raise_server_exceptions=False) as client:
        app.state.project_path = str(db_path)
        yield client, tmp_path


def _commit_import(client, data):
    return client.post(
        "/api/import/commit",
        data={"stage_token": client.app.state.import_stage_token, **data},
    )


def test_import_page_renders(client_with_project):
    """GET /import shows import page."""
    client, _ = client_with_project
    resp = client.get("/import")
    assert resp.status_code == 200
    assert "Choose your source data" in resp.text
    assert "Import a spreadsheet" in resp.text
    assert "Import a folder" in resp.text
    assert 'class="ace-route-list"' in resp.text
    assert resp.text.count("ace-route-row") == 2


def test_import_page_uses_hidden_steps_and_live_message(client_with_project):
    client, _ = client_with_project
    resp = client.get("/import")
    assert resp.status_code == 200
    assert 'id="import-message"' in resp.text
    assert 'class="ace-wizard-title"' in resp.text
    assert 'id="step-columns" hidden' in resp.text
    assert 'id="step-done" hidden' in resp.text
    assert 'id="step-folder"' not in resp.text


def test_import_page_spreadsheet_choice_uses_native_picker(client_with_project):
    client, _ = client_with_project
    resp = client.get("/import")
    assert 'id="import-spreadsheet-button"' in resp.text
    assert 'onclick="pickAndImportFile()"' in resp.text
    assert 'onclick="pickAndImportFolder()"' in resp.text
    assert "Browse for folder" not in resp.text
    assert 'id="step-upload"' not in resp.text
    assert 'id="import-file-input"' not in resp.text


def test_import_file_path_shows_three_column_mapping(client_with_project):
    client, tmp_path = client_with_project
    csv_path = tmp_path / "sample.csv"
    csv_path.write_text(
        "student_id,reflection,feedback,age\n"
        "S103,Reflection text,Feedback text,22\n"
        "S104,Second reflection,Second feedback,23\n"
    )

    resp = client.post("/api/import/file", data={"path": str(csv_path)})

    assert resp.status_code == 200
    assert "ace-import-mapping" in resp.text
    assert "1. Source label" in resp.text
    assert "2. Text to code" in resp.text
    assert "Preview source" in resp.text
    assert "Source label" in resp.text
    assert "S103" in resp.text
    assert "reflection" in resp.text
    assert "feedback" in resp.text
    assert 'aria-label="Show another random source"' in resp.text
    assert "&#x21BB;" in resp.text


def test_slow_preview_scan_does_not_block_other_requests(client_with_project, monkeypatch):
    client, tmp_path = client_with_project
    csv_path = tmp_path / "large.csv"
    csv_path.write_text("id,text\nA,First\n", encoding="utf-8")
    started = threading.Event()
    release = threading.Event()
    original_scan = importer.scan_tabular_preview

    def held_scan(path, **kwargs):
        started.set()
        assert release.wait(5), "preview scan was not released"
        return original_scan(path, **kwargs)

    monkeypatch.setattr(importer, "scan_tabular_preview", held_scan)
    with ThreadPoolExecutor(max_workers=2) as pool:
        preview = pool.submit(client.post, "/api/import/file", data={"path": str(csv_path)})
        assert started.wait(2)
        other_request = pool.submit(client.get, "/import")
        try:
            assert other_request.result(timeout=1).status_code == 200
        except FutureTimeout:
            pytest.fail("a preview scan blocked the app's request loop")
        finally:
            release.set()
        assert preview.result(timeout=5).status_code == 200


def test_preview_scan_reports_rows_and_cancels_before_mapping(client_with_project, monkeypatch):
    client, tmp_path = client_with_project
    csv_path = tmp_path / "large.csv"
    csv_path.write_text(
        "id,text\n" + "".join(f"S{index},Response {index}\n" for index in range(600)),
        encoding="utf-8",
    )
    token = "aaaaaaaa-aaaa-4aaa-aaaa-aaaaaaaaaaaa"
    started = threading.Event()
    release = threading.Event()
    original_scan = importer.scan_tabular_preview

    def held_scan(path, **kwargs):
        report = kwargs["on_progress"]

        def hold_after_first_report(scanned):
            report(scanned)
            if scanned == 256:
                started.set()
                assert release.wait(5), "preview scan was not released"

        return original_scan(
            path, on_progress=hold_after_first_report,
            should_cancel=kwargs["should_cancel"],
        )

    monkeypatch.setattr(importer, "scan_tabular_preview", held_scan)
    with ThreadPoolExecutor(max_workers=2) as pool:
        preview = pool.submit(
            client.post, "/api/import/file",
            data={"path": str(csv_path), "preview_token": token},
        )
        assert started.wait(2)
        try:
            progress = client.get(
                "/api/import/preview-progress", params={"preview_token": token}
            )
            assert progress.status_code == 200
            assert progress.json() == {"scanned": 256, "status": "running"}
            cancelled = client.post(
                "/api/import/preview-cancel", data={"preview_token": token}
            )
            assert cancelled.status_code == 200
            assert cancelled.json() == {"scanned": 256, "status": "cancelling"}
        finally:
            release.set()
        response = preview.result(timeout=5)
    assert response.status_code == 200
    assert 'data-import-preview-cancelled="true"' in response.text
    assert client.app.state.import_stage_token is None
    assert client.get(
        "/api/import/preview-progress", params={"preview_token": token}
    ).json() == {"scanned": 256, "status": "cancelled"}


def test_late_preview_cannot_replace_a_newer_file(client_with_project, monkeypatch):
    client, tmp_path = client_with_project
    first_path = tmp_path / "first.csv"
    second_path = tmp_path / "second.csv"
    first_path.write_text("id,text\nA,First\n", encoding="utf-8")
    second_path.write_text("id,text\nB,Second\n", encoding="utf-8")
    started = threading.Event()
    release = threading.Event()
    original_scan = importer.scan_tabular_preview

    def held_first_scan(path, **kwargs):
        if path == first_path:
            started.set()
            assert release.wait(5), "first preview scan was not released"
        return original_scan(path, **kwargs)

    monkeypatch.setattr(importer, "scan_tabular_preview", held_first_scan)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(client.post, "/api/import/file", data={"path": str(first_path)})
        assert started.wait(2)
        second = pool.submit(client.post, "/api/import/file", data={"path": str(second_path)})
        try:
            second_response = second.result(timeout=2)
            assert second_response.status_code == 200
            token = client.app.state.import_stage_token
        finally:
            release.set()
        assert first.result(timeout=5).status_code == 409
    assert client.app.state.import_tmp_path == str(second_path)
    assert client.app.state.import_stage_token == token


def test_project_switch_invalidates_inflight_preview(client_with_project, monkeypatch):
    client, tmp_path = client_with_project
    csv_path = tmp_path / "first.csv"
    csv_path.write_text("id,text\nA,First\n", encoding="utf-8")
    other_project = tmp_path / "other.ace"
    create_project(str(other_project), "Other project").close()
    started = threading.Event()
    release = threading.Event()
    original_scan = importer.scan_tabular_preview

    def held_scan(path, **kwargs):
        started.set()
        assert release.wait(5), "preview scan was not released"
        return original_scan(path, **kwargs)

    monkeypatch.setattr(importer, "scan_tabular_preview", held_scan)
    with ThreadPoolExecutor(max_workers=2) as pool:
        preview = pool.submit(client.post, "/api/import/file", data={"path": str(csv_path)})
        assert started.wait(2)
        switched = pool.submit(client.post, "/api/project/open", data={"path": str(other_project)})
        try:
            assert switched.result(timeout=2).status_code == 200
        finally:
            release.set()
        assert preview.result(timeout=5).status_code == 409
    assert client.app.state.project_path == str(other_project)
    assert client.app.state.import_stage_token is None


def test_folder_selection_invalidates_inflight_spreadsheet_preview(
    client_with_project, monkeypatch
):
    client, tmp_path = client_with_project
    csv_path = tmp_path / "responses.csv"
    csv_path.write_text("id,text\nA,First\n", encoding="utf-8")
    folder = tmp_path / "responses"
    folder.mkdir()
    (folder / "one.txt").write_text("Folder source", encoding="utf-8")
    started = threading.Event()
    release = threading.Event()
    original_scan = importer.scan_tabular_preview

    def held_scan(path, **kwargs):
        started.set()
        assert release.wait(5), "spreadsheet preview was not released"
        return original_scan(path, **kwargs)

    monkeypatch.setattr(importer, "scan_tabular_preview", held_scan)
    with ThreadPoolExecutor(max_workers=2) as pool:
        spreadsheet = pool.submit(client.post, "/api/import/file", data={"path": str(csv_path)})
        assert started.wait(2)
        folder_preview = pool.submit(client.post, "/api/import/folder", data={"path": str(folder)})
        try:
            response = folder_preview.result(timeout=2)
            assert response.status_code == 200
            assert "ace-folder-preview-workspace" in response.text
        finally:
            release.set()
        assert spreadsheet.result(timeout=5).status_code == 409
    assert client.app.state.import_stage_token is None


def test_single_column_import_explains_how_to_enable_import(client_with_project):
    client, tmp_path = client_with_project
    csv_path = tmp_path / "one-column.csv"
    csv_path.write_text("response\nFirst answer\nSecond answer\n", encoding="utf-8")

    resp = client.post("/api/import/file", data={"path": str(csv_path)})

    assert resp.status_code == 200
    assert "Tick this column below to use it as coding text too." in resp.text
    assert 'id="import-submit" disabled' in resp.text
    assert 'data-import-text-col value="response"' in resp.text


def test_import_commit(client_with_project):
    """Import with selected columns creates sources."""
    client, tmp_path = client_with_project

    csv_path = tmp_path / "data.csv"
    csv_path.write_text("id,text,group\nA1,hello,ctrl\nA2,world,exp\n")

    client.post("/api/import/file", data={"path": str(csv_path)})

    # Commit the import
    resp = _commit_import(
        client,
        data={"id_column": "id", "text_columns": '["text"]'},
    )

    assert resp.status_code == 200
    assert "2 sources" in resp.text
    assert "ace-import-result" in resp.text
    assert "Import complete" in resp.text
    assert '<div class="ace-import-result-count">2 sources</div>' in resp.text
    assert "Start coding" in resp.text


def test_preview_limits_long_cells_without_truncating_import(client_with_project):
    client, tmp_path = client_with_project
    text = "界" * 5000 + "end of original"
    path = tmp_path / "long.csv"
    path.write_text(f"id,text\nA,{text}\n", encoding="utf-8")
    preview = client.post("/api/import/file", data={"path": str(path)})
    assert "end of original" not in preview.text
    assert "界" * 1000 + "…" in preview.text
    result = _commit_import(client, data={"id_column": "id", "text_columns": '["text"]'})
    assert result.status_code == 200
    conn = open_project(tmp_path / "test.ace")
    try:
        source = list_sources(conn)[0]
        assert get_source_content(conn, source["id"])["content_text"] == text
    finally:
        conn.close()


def test_csv_mapping_preview_and_commit_preserve_numeric_text(client_with_project):
    client, tmp_path = client_with_project
    csv_path = tmp_path / "verbatim.csv"
    csv_path.write_text("id,text\n1.00,1e3\n007, 2.00 \n", encoding="utf-8")

    preview = client.post("/api/import/file", data={"path": str(csv_path)})
    assert preview.status_code == 200
    payload = re.search(r'data-preview-rows="([^"]*)"', preview.text)
    rows = json.loads(html.unescape(payload.group(1)))
    assert [row["label"] for row in rows] == ["1.00", "007"]
    assert [row["values"]["text"] for row in rows] == ["1e3", " 2.00 "]
    assert 'ace-import-column-type">number<' in preview.text

    result = _commit_import(client, data={"id_column": "id", "text_columns": '["text"]'})
    assert result.status_code == 200
    assert "2 sources" in result.text
    conn = open_project(tmp_path / "test.ace")
    try:
        sources = list_sources(conn)
        assert [source["display_id"] for source in sources] == ["1.00", "007"]
        assert [get_source_content(conn, source["id"])["content_text"] for source in sources] == ["1e3", " 2.00 "]
    finally:
        conn.close()


def test_import_commit_reports_blank_source_labels(client_with_project):
    """Blank source labels are reported and the full batch is rejected."""
    client, tmp_path = client_with_project
    csv_path = tmp_path / "blank-label.csv"
    csv_path.write_text("id,text\nA1,first\n,second\n", encoding="utf-8")
    client.post("/api/import/file", data={"path": str(csv_path)})

    resp = _commit_import(
        client,
        data={"id_column": "id", "text_columns": '["text"]'},
    )

    assert resp.status_code == 200
    assert "Source labels cannot be blank." in resp.text
    conn = open_project(tmp_path / "test.ace")
    try:
        assert list_sources(conn) == []
    finally:
        conn.close()


def test_import_commit_skips_completely_blank_rows(client_with_project):
    """A wholly blank trailing row is reported as empty rather than invalid."""
    client, tmp_path = client_with_project
    csv_path = tmp_path / "blank-row.csv"
    csv_path.write_text("id,text\nA1,first\n,\n", encoding="utf-8")
    client.post("/api/import/file", data={"path": str(csv_path)})

    resp = _commit_import(
        client,
        data={"id_column": "id", "text_columns": '["text"]'},
    )

    assert resp.status_code == 200
    assert "1 source" in resp.text
    assert "Skipped 1 empty source." in resp.text
    conn = open_project(tmp_path / "test.ace")
    try:
        assert [source["display_id"] for source in list_sources(conn)] == ["A1"]
    finally:
        conn.close()


def test_import_commit_requires_text_column(client_with_project):
    """Submitting without a text column does not create empty sources."""
    client, tmp_path = client_with_project

    csv_path = tmp_path / "data.csv"
    csv_path.write_text("id,text\nA1,hello\n", encoding="utf-8")

    client.post("/api/import/file", data={"path": str(csv_path)})

    resp = _commit_import(
        client,
        data={"id_column": "id", "text_columns": ""},
    )

    assert resp.status_code == 200
    assert "Choose at least one text column." in resp.text
    conn = open_project(tmp_path / "test.ace")
    try:
        assert list_sources(conn) == []
    finally:
        conn.close()


def test_import_commit_reports_missing_id_column_plainly(client_with_project):
    client, tmp_path = client_with_project

    csv_path = tmp_path / "data.csv"
    csv_path.write_text("id,text\nA1,hello\n", encoding="utf-8")
    client.post("/api/import/file", data={"path": str(csv_path)})

    resp = _commit_import(
        client,
        data={"id_column": "missing", "text_columns": '["text"]'},
    )

    assert resp.status_code == 200
    assert "Selected source label column was not found" in resp.text
    assert "Import failed" not in resp.text
    assert "KeyError" not in resp.text
    assert "&#x27;missing&#x27;" not in resp.text


def test_import_commit_reports_missing_text_column_plainly(client_with_project):
    client, tmp_path = client_with_project

    csv_path = tmp_path / "data.csv"
    csv_path.write_text("id,text\nA1,hello\n", encoding="utf-8")
    client.post("/api/import/file", data={"path": str(csv_path)})

    resp = _commit_import(
        client,
        data={"id_column": "id", "text_columns": '["missing"]'},
    )

    assert resp.status_code == 200
    assert "Selected text column &quot;missing&quot; was not found" in resp.text
    assert "Import failed" not in resp.text
    assert "0 sources" not in resp.text


def test_import_commit_streams_rows_without_loading_a_list(client_with_project, monkeypatch):
    client, tmp_path = client_with_project

    csv_path = tmp_path / "data.csv"
    csv_path.write_text("id,text\nA1,hello\n", encoding="utf-8")
    client.post("/api/import/file", data={"path": str(csv_path)})

    from ace.services import importer

    def reject_full_read(path):
        pytest.fail("Commit must stream tabular rows")

    monkeypatch.setattr(importer, "read_tabular", reject_full_read)

    resp = _commit_import(
        client,
        data={"id_column": "id", "text_columns": '["text"]'},
    )

    assert resp.status_code == 200
    assert "1 source" in resp.text


def test_large_csv_preview_keeps_bounded_sample_and_imports_all_rows(client_with_project):
    client, tmp_path = client_with_project
    csv_path = tmp_path / "many.csv"
    csv_path.write_text(
        "id,text\n" + "".join(f"S{i},Text {i}\n" for i in range(200)),
        encoding="utf-8",
    )

    preview = client.post("/api/import/file", data={"path": str(csv_path)})
    assert preview.status_code == 200
    assert "Import 200 sources" in preview.text
    token = client.app.state.import_stage_token
    encoded = re.search(r'data-preview-rows="([^"]+)"', preview.text)
    assert encoded is not None
    sampled = json.loads(html.unescape(encoded.group(1)))
    assert len(sampled) == 20
    assert sampled[0]["label"] == "S0"

    result = _commit_import(
        client, {"id_column": "id", "text_columns": '["text"]'}
    )
    assert result.status_code == 200
    assert "200 sources" in result.text
    assert client.get(
        "/api/import/progress", params={"stage_token": token}
    ).json() == {"processed": 200, "total": 200, "status": "complete"}
    conn = open_project(str(tmp_path / "test.ace"))
    try:
        assert len(list_sources(conn)) == 200
    finally:
        conn.close()


def test_large_csv_preview_defaults_use_leading_rows(client_with_project, monkeypatch):
    client, tmp_path = client_with_project
    csv_path = tmp_path / "mixed.csv"
    csv_path.write_text(
        "id,number_or_text,coding_text\n"
        "S0,,First words\n"
        + "".join(f"S{i},42,Words {i}\n" for i in range(1, 8))
        + "".join(f"S{i},later words,Words {i}\n" for i in range(8, 40)),
        encoding="utf-8",
    )
    monkeypatch.setattr(importer.random, "randrange", lambda upper: 0)

    preview = client.post("/api/import/file", data={"path": str(csv_path)})

    assert preview.status_code == 200
    assert 'data-import-text-col value="coding_text" checked' in preview.text
    assert 'data-import-text-col value="number_or_text" checked' not in preview.text
    assert "<code>S0</code><code>S1</code><code>S2</code>" in preview.text


def test_import_progress_and_cancel_keep_project_unchanged(client_with_project, monkeypatch):
    client, tmp_path = client_with_project
    csv_path = tmp_path / "cancel.csv"
    csv_path.write_text("id,text\nA,first\nB,second\nC,third\n", encoding="utf-8")
    client.post("/api/import/file", data={"path": str(csv_path)})
    token = client.app.state.import_stage_token

    inserted = threading.Event()
    release = threading.Event()
    original_add = importer._add_source_no_commit

    def pause_after_first_insert(conn, **kwargs):
        source_id = original_add(conn, **kwargs)
        inserted.set()
        assert release.wait(timeout=5)
        return source_id

    monkeypatch.setattr(importer, "_add_source_no_commit", pause_after_first_insert)
    outcome = {}

    def submit():
        outcome["response"] = _commit_import(
            client, {"id_column": "id", "text_columns": '["text"]'}
        )

    thread = threading.Thread(target=submit)
    thread.start()
    try:
        assert inserted.wait(timeout=5)
        status = client.get("/api/import/progress", params={"stage_token": token})
        assert status.json() == {"processed": 0, "total": 3, "status": "running"}
        duplicate = _commit_import(
            client, {"id_column": "id", "text_columns": '["text"]'}
        )
        assert "An import is already running" in duplicate.text
        overwrite = client.post(
            "/api/project/create",
            data={"name": "Replacement", "path": str(tmp_path / "test.ace"), "overwrite": "true"},
        )
        assert "Wait for or cancel the current import" in overwrite.text
        assert client.post(
            "/api/import/cancel", data={"stage_token": "wrong"}
        ).status_code == 404
        cancelled = client.post(
            "/api/import/cancel", data={"stage_token": token}
        )
        assert cancelled.json()["status"] == "cancelling"
    finally:
        release.set()
        thread.join(timeout=10)

    assert not thread.is_alive()
    assert "Import cancelled. No sources were added." in outcome["response"].text
    assert client.get(
        "/api/import/progress", params={"stage_token": token}
    ).json()["status"] == "cancelled"
    conn = open_project(str(tmp_path / "test.ace"))
    try:
        assert list_sources(conn) == []
    finally:
        conn.close()


@pytest.mark.parametrize("open_method", ["post", "get"])
@pytest.mark.parametrize("return_to_original", [False, True])
def test_completed_import_does_not_publish_metadata_after_project_switch(
    client_with_project, monkeypatch, open_method, return_to_original
):
    client, tmp_path = client_with_project
    original_project = client.app.state.project_path
    other_project = tmp_path / "other.ace"
    create_project(str(other_project), "Other").close()
    csv_path = tmp_path / "switch.csv"
    csv_path.write_text("id,text\nA,first\n", encoding="utf-8")
    client.post("/api/import/file", data={"path": str(csv_path)})

    from ace.routes.api_project_import import _TabularImportJob

    committed = threading.Event()
    release = threading.Event()
    original_finish = _TabularImportJob.finish

    def pause_after_commit(job, status):
        if status == "complete":
            committed.set()
            assert release.wait(timeout=5)
        original_finish(job, status)

    monkeypatch.setattr(_TabularImportJob, "finish", pause_after_commit)
    outcome = {}

    def submit():
        outcome["response"] = _commit_import(
            client, {"id_column": "id", "text_columns": '["text"]'}
        )

    thread = threading.Thread(target=submit)
    thread.start()
    try:
        assert committed.wait(timeout=5)
        if open_method == "post":
            switched = client.post("/api/project/open", data={"path": str(other_project)})
        else:
            switched = client.get("/code", params={"open": str(other_project)})
        assert switched.status_code == 200
        assert client.app.state.project_path == str(other_project)
        if return_to_original:
            if open_method == "post":
                returned = client.post("/api/project/open", data={"path": original_project})
            else:
                returned = client.get("/code", params={"open": original_project})
            assert returned.status_code == 200
            assert client.app.state.project_path == original_project
    finally:
        release.set()
        thread.join(timeout=10)

    assert not thread.is_alive()
    assert "1 source" in outcome["response"].text
    assert getattr(client.app.state, "last_import_source_ids", None) is None
    assert client.app.state.last_import_token is None
    assert client.app.state.last_import_project_path is None
    conn = open_project(str(other_project))
    try:
        assert list_sources(conn) == []
    finally:
        conn.close()


def test_import_commit_multiple_text_columns_creates_one_source_per_row(client_with_project):
    client, tmp_path = client_with_project

    csv_path = tmp_path / "data.csv"
    csv_path.write_text(
        "id,reflection,feedback,group\n"
        "A1,Reflection one,Feedback one,ctrl\n"
        "A2,Reflection two,Feedback two,exp\n"
    )

    client.post("/api/import/file", data={"path": str(csv_path)})

    resp = _commit_import(
        client,
        data={"id_column": "id", "text_columns": '["reflection", "feedback"]'},
    )

    assert resp.status_code == 200
    assert "2 sources" in resp.text
    conn = open_project(tmp_path / "test.ace")
    try:
        sources = list_sources(conn)
        assert [source["display_id"] for source in sources] == ["A1", "A2"]
        assert sources[0]["source_column"] is None
        content = get_source_content(conn, sources[0]["id"])["content_text"]
        assert "reflection" in content
        assert "Reflection one" in content
        assert "feedback" in content
        assert "Feedback one" in content
    finally:
        conn.close()


def test_import_commit_reports_empty_rows_separately(client_with_project):
    client, tmp_path = client_with_project

    csv_path = tmp_path / "data.csv"
    csv_path.write_text(
        "id,reflection,feedback\n"
        "A1,,   \n"
        "A2,Reflection two,\n",
        encoding="utf-8",
    )

    client.post("/api/import/file", data={"path": str(csv_path)})

    resp = _commit_import(
        client,
        data={"id_column": "id", "text_columns": '["reflection", "feedback"]'},
    )

    assert resp.status_code == 200
    assert "1 source" in resp.text
    assert "Skipped 1 empty source." in resp.text
    assert "already present" not in resp.text
    conn = open_project(tmp_path / "test.ace")
    try:
        sources = list_sources(conn)
        assert [source["display_id"] for source in sources] == ["A2"]
    finally:
        conn.close()


def test_import_commit_keeps_native_file_path(client_with_project):
    client, tmp_path = client_with_project

    csv_path = tmp_path / "native.csv"
    csv_path.write_text("id,text\nA1,hello\n")
    client.post("/api/import/file", data={"path": str(csv_path)})

    resp = _commit_import(
        client,
        data={"id_column": "id", "text_columns": '["text"]'},
    )

    assert resp.status_code == 200
    assert csv_path.exists()


def test_import_commit_rejects_non_json_text_columns_payload(client_with_project):
    """Comma-joined or otherwise non-JSON payloads get the friendly error."""
    client, tmp_path = client_with_project
    csv_path = tmp_path / "data.csv"
    csv_path.write_text("id,text\nA1,hello\n")
    client.post("/api/import/file", data={"path": str(csv_path)})

    for payload in ("text", "text,more", '["text"', '{"0": "text"}', "[1, 2]"):
        resp = _commit_import(
            client,
            data={"id_column": "id", "text_columns": payload},
        )
        assert resp.status_code == 200
        assert "Choose at least one text column." in resp.text

    conn = open_project(tmp_path / "test.ace")
    try:
        assert list_sources(conn) == []
    finally:
        conn.close()


def test_import_commit_xlsx_comma_nbsp_header_end_to_end(client_with_project):
    """A header with commas and a leading NBSP survives preview and commit."""
    client, tmp_path = client_with_project

    header = (
        "\u00a0If you used another qualitative-coding tool before ACE, think of one "
        "task you did in both tools. How did you go about that task in the other "
        "tool, and how do you go about it in ACE now?"
    )
    content = "In the other tool I coded by hand; now ACE drafts the first codes."
    xlsx_path = tmp_path / "workbook.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["participant", header])
    ws.append(["P01", content])
    wb.save(xlsx_path)
    wb.close()

    preview = client.post("/api/import/file", data={"path": str(xlsx_path)})
    assert preview.status_code == 200
    assert header in preview.text
    # The default selection is serialised as a JSON array, not comma-joined text.
    assert html.escape(json.dumps([header]), quote=True) in preview.text

    resp = _commit_import(
        client,
        data={"id_column": "participant", "text_columns": json.dumps([header])},
    )
    assert resp.status_code == 200
    assert "1 source" in resp.text

    conn = open_project(tmp_path / "test.ace")
    try:
        sources = list_sources(conn)
        assert [source["display_id"] for source in sources] == ["P01"]
        stored = get_source_content(conn, sources[0]["id"])["content_text"]
        assert stored == content
    finally:
        conn.close()


def test_import_commit_xlsx_time_only_metadata_end_to_end(client_with_project):
    """An Excel time-only metadata cell previews and commits consistently."""
    from datetime import time

    client, tmp_path = client_with_project
    xlsx_path = tmp_path / "times.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["id", "text", "interview_time"])
    ws.append(["P1", "Example interview response.", time(13, 30)])
    wb.save(xlsx_path)
    wb.close()

    preview = client.post("/api/import/file", data={"path": str(xlsx_path)})
    assert preview.status_code == 200
    assert "interview_time" in preview.text

    resp = _commit_import(
        client,
        data={"id_column": "id", "text_columns": json.dumps(["text"])},
    )
    assert resp.status_code == 200
    assert "1 source" in resp.text

    conn = open_project(tmp_path / "test.ace")
    try:
        sources = list_sources(conn)
        assert [source["display_id"] for source in sources] == ["P1"]
        meta = json.loads(sources[0]["metadata_json"])
        assert meta["interview_time"] == "13:30:00"
    finally:
        conn.close()


def test_two_tabs_cannot_commit_a_replaced_file_preview(client_with_project):
    """An older mapping must never import the file staged by another tab."""
    client, tmp_path = client_with_project
    first = tmp_path / "first.csv"
    second = tmp_path / "second.csv"
    first.write_text("id,text\nA,first text\n", encoding="utf-8")
    second.write_text("id,text\nB,second text\n", encoding="utf-8")

    preview_a = client.post("/api/import/file", data={"path": str(first)})
    token_a = re.search(r'name="stage_token" value="([^"]+)"', preview_a.text)
    preview_b = client.post("/api/import/file", data={"path": str(second)})
    token_b = re.search(r'name="stage_token" value="([^"]+)"', preview_b.text)
    assert preview_a.status_code == preview_b.status_code == 200

    stale = _commit_import(
        client,
        data={
            "stage_token": token_a.group(1) if token_a else "",
            "id_column": "id",
            "text_columns": '["text"]',
        },
    )
    assert "preview is no longer current" in stale.text
    conn = open_project(tmp_path / "test.ace")
    try:
        assert list_sources(conn) == []
    finally:
        conn.close()

    assert token_b is not None
    current = _commit_import(
        client,
        data={"stage_token": token_b.group(1), "id_column": "id", "text_columns": '["text"]'},
    )
    assert "1 source" in current.text
    conn = open_project(tmp_path / "test.ace")
    try:
        assert [source["display_id"] for source in list_sources(conn)] == ["B"]
    finally:
        conn.close()


def test_tabular_import_rejects_malformed_preview_token(client_with_project):
    client, tmp_path = client_with_project
    csv_path = tmp_path / "sources.csv"
    csv_path.write_text("id,text\nA,first text\n", encoding="utf-8")
    client.post("/api/import/file", data={"path": str(csv_path)})

    malformed = client.post(
        "/api/import/commit",
        data={
            "stage_token": "é",
            "id_column": "id",
            "text_columns": '["text"]',
        },
    )
    assert malformed.status_code == 200
    assert "preview is no longer current" in malformed.text
    conn = open_project(tmp_path / "test.ace")
    try:
        assert list_sources(conn) == []
    finally:
        conn.close()


def test_tabular_preview_cannot_commit_after_project_switch(client_with_project):
    client, tmp_path = client_with_project
    csv_path = tmp_path / "sources.csv"
    csv_path.write_text("id,text\nA,first text\n", encoding="utf-8")
    preview = client.post("/api/import/file", data={"path": str(csv_path)})
    token = re.search(r'name="stage_token" value="([^"]+)"', preview.text)
    assert token is not None

    other_project = tmp_path / "other.ace"
    create_project(other_project, "Other").close()
    switched = client.post("/api/project/open", data={"path": str(other_project)})
    assert switched.status_code == 200

    stale = client.post(
        "/api/import/commit",
        data={
            "stage_token": token.group(1),
            "id_column": "id",
            "text_columns": '["text"]',
        },
    )
    assert "preview is no longer current" in stale.text
    for project in (tmp_path / "test.ace", other_project):
        conn = open_project(project)
        try:
            assert list_sources(conn) == []
        finally:
            conn.close()


def test_import_preview_returns_reviewed_workspace(client_with_project):
    """The legacy preview route now returns the reviewed Workspace, not a sample."""
    client, tmp_path = client_with_project

    folder = tmp_path / "prev"
    folder.mkdir()
    (folder / "doc.txt").write_text(
        "Preview content here.\nSecond line.", encoding="utf-8"
    )

    resp = client.get("/api/import/preview", params={"folder": str(folder)})

    assert resp.status_code == 200
    assert "ace-folder-preview-workspace" in resp.text
    assert "ace-folder-preview-toolbar" in resp.text
    assert "ace-folder-preview-source-header" in resp.text
    assert "data-folder-preview-row" in resp.text
    assert 'aria-current="true"' in resp.text
    assert "Preview content here.\nSecond line." in resp.text
    assert "Confirm to add 1 file to your project; 0 will be left out." in resp.text
    assert "Random sample" not in resp.text
    assert "Showing " not in resp.text
    assert '<details class="ace-folder-preview-exclusions">' in resp.text


def test_import_page_has_consistent_buttons(client_with_project):
    """Both import options use ace-wizard-option buttons, no dropzone."""
    client, _ = client_with_project
    resp = client.get("/import")
    assert resp.status_code == 200
    assert "ace-wizard-dropzone" not in resp.text
    assert "ace-wizard-option" in resp.text
    assert 'postFragment("/api/import/folder", { path: path }, "#step-columns")' in resp.text
    assert "data-folder-preview-row" in resp.text
    assert "data-folder-preview-confirm" in resp.text
    assert 'data-repreview-required="true"' in resp.text
    assert 'showStep("step-columns")' in resp.text


class _MarkupElements(HTMLParser):
    """Collect element tags and attributes for rendered-fragment contracts."""

    def __init__(self):
        super().__init__()
        self.elements: list[tuple[str, dict[str, str | None]]] = []

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


def _elements_with_attribute(markup: str, attribute: str) -> list[tuple[str, dict[str, str | None]]]:
    parser = _MarkupElements()
    parser.feed(markup)
    return [element for element in parser.elements if attribute in element[1]]


def test_folder_preview_canvas_display_selectors_target_only_canvas_elements(
    client_with_project,
):
    """Selection display selectors cannot resolve to per-row button metadata."""
    client, tmp_path = client_with_project
    folder = tmp_path / "display-contract"
    folder.mkdir()
    (folder / "one.txt").write_text("Short preview", encoding="utf-8")
    (folder / "two.txt").write_text("x" * 8_001, encoding="utf-8")

    preview = client.post("/api/import/folder", data={"path": str(folder)})
    assert preview.status_code == 200

    display_selectors = {
        "data-folder-preview-canvas-title": "h2",
        "data-folder-preview-canvas-meta": "span",
        "data-folder-preview-canvas-text": "pre",
        "data-folder-preview-canvas-truncated": "p",
    }
    for selector, intended_tag in display_selectors.items():
        matches = _elements_with_attribute(preview.text, selector)
        assert [tag for tag, _ in matches] == [intended_tag]

    row_elements = _elements_with_attribute(preview.text, "data-folder-preview-row")
    assert len(row_elements) == 2
    assert all(
        not set(attributes).intersection(display_selectors)
        for _, attributes in row_elements
    )

    page = client.get("/import")
    for selector in display_selectors:
        assert f'workspace.querySelector("[{selector}]")' in page.text


def test_show_step_focuses_and_announces_folder_preview_heading(client_with_project):
    """Entering the preview step focuses its heading for the live announcement."""
    client, _ = client_with_project

    page = client.get("/import")

    assert (
        'step.querySelector(".ace-wizard-title, .ace-wizard-count, '
        '.ace-folder-preview-title, .ace-import-result-count")'
    ) in page.text
    assert "title.focus();" in page.text
    assert 'setImportMessage("", "");' in page.text
    assert "live.textContent = title.textContent.trim();" in page.text


# -------------------------------------------------------------------------
# Two-phase folder import: preview (no writes) then token-backed confirm.
# -------------------------------------------------------------------------


def _extract_manifest_token(fragment: str) -> str:
    match = re.search(r'name="manifest_token" value="([^"]+)"', fragment)
    assert match, "preview fragment must carry an opaque manifest token"
    return match.group(1)


def _source_display_ids(project_path: Path) -> list[str]:
    conn = open_project(project_path)
    try:
        return [source["display_id"] for source in list_sources(conn)]
    finally:
        conn.close()


def _source_ids_by_label(project_path: Path) -> dict[str, str]:
    conn = open_project(project_path)
    try:
        return {source["display_id"]: source["id"] for source in list_sources(conn)}
    finally:
        conn.close()


def _last_import_source_ids(app) -> list[str] | None:
    """The stored last-import ids; None when never set (route-layer contract)."""
    return getattr(app.state, "last_import_source_ids", None)


def _make_mixed_folder(tmp_path: Path) -> Path:
    """Nested TXT/MD plus unsupported, hidden, hidden-dir, and FIFO entries."""
    folder = tmp_path / "texts"
    (folder / "nested").mkdir(parents=True)
    (folder / "top.txt").write_text("Top document", encoding="utf-8")
    (folder / "nested" / "kept.md").write_text("Nested markdown", encoding="utf-8")
    (folder / "image.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (folder / ".hidden.txt").write_text("hidden", encoding="utf-8")
    (folder / ".hidden-dir").mkdir()
    (folder / ".hidden-dir" / "inside.md").write_text("hidden doc", encoding="utf-8")
    if hasattr(os, "mkfifo"):
        os.mkfifo(folder / "pipe")
    return folder


def test_import_folder_preview_creates_no_sources_and_reports_totals(
    client_with_project,
):
    """Preview counts only examined regular files and never writes sources."""
    client, tmp_path = client_with_project
    folder = _make_mixed_folder(tmp_path)

    resp = client.post("/api/import/folder", data={"path": str(folder)})

    assert resp.status_code == 200
    # Three examined regular files: two reviewed ready files plus one excluded
    # unsupported file. Hidden paths and the FIFO are absent entirely.
    assert "ace-folder-preview-toolbar" in resp.text
    assert "ace-folder-preview-source-header" in resp.text
    assert resp.text.count("data-folder-preview-row") == 2
    assert 'class="ace-folder-preview-row is-selected"' in resp.text
    assert "Confirm to add 2 files to your project; 1 will be left out." in resp.text
    assert "Random sample" not in resp.text
    assert "Showing " not in resp.text
    assert "top.txt" in resp.text
    assert "nested/kept.md" in resp.text
    assert "image.png" in resp.text
    assert "Files not included (1)" in resp.text
    assert '<details class="ace-folder-preview-exclusions">' in resp.text
    assert "Not a text or Markdown file" in resp.text
    confirm_form = re.search(
        r'<form[^>]+data-folder-preview-confirm[^>]*>(.*?)</form>',
        resp.text,
        flags=re.DOTALL,
    )
    assert confirm_form
    assert re.findall(r'name="([^"]+)"', confirm_form.group(1)) == ["manifest_token"]
    assert _source_display_ids(tmp_path / "test.ace") == []


def test_import_folder_preview_opens_exclusions_when_nothing_is_importable(
    client_with_project,
):
    client, tmp_path = client_with_project
    folder = tmp_path / "unsupported"
    folder.mkdir()
    (folder / "image.png").write_bytes(b"not a text file")

    resp = client.post("/api/import/folder", data={"path": str(folder)})

    assert resp.status_code == 200
    assert "No files can be added to your project; 1 will be left out." in resp.text
    assert "Files not included (1)" in resp.text
    assert '<details class="ace-folder-preview-exclusions" open>' in resp.text
    assert "manifest_token" not in resp.text
    assert "Confirm import" not in resp.text


def test_import_folder_preview_then_confirm_creates_sources(client_with_project):
    """The ordinary journey: preview writes nothing, confirm imports the batch."""
    client, tmp_path = client_with_project
    app = client.app
    folder = tmp_path / "texts"
    folder.mkdir()
    (folder / "one.txt").write_text("First document", encoding="utf-8")
    (folder / "two.txt").write_text("Second document", encoding="utf-8")

    preview = client.post("/api/import/folder", data={"path": str(folder)})
    assert preview.status_code == 200
    assert _source_display_ids(tmp_path / "test.ace") == []
    assert _last_import_source_ids(app) is None

    token = _extract_manifest_token(preview.text)
    resp = client.post("/api/import/folder/confirm", data={"manifest_token": token})

    assert resp.status_code == 200
    assert "2 sources" in resp.text
    assert "Import complete" in resp.text
    assert "Start coding" in resp.text
    assert _source_display_ids(tmp_path / "test.ace") == ["one", "two"]


def test_import_folder_preview_accepts_file_uri_then_confirm(client_with_project):
    """Desktop dialogs may return a file:// URI; preview and confirm still work."""
    client, tmp_path = client_with_project
    folder = tmp_path / "texts with spaces"
    folder.mkdir()
    (folder / "one.txt").write_text("First document", encoding="utf-8")

    preview = client.post("/api/import/folder", data={"path": folder.as_uri()})
    assert preview.status_code == 200
    assert _source_display_ids(tmp_path / "test.ace") == []

    token = _extract_manifest_token(preview.text)
    resp = client.post("/api/import/folder/confirm", data={"manifest_token": token})

    assert resp.status_code == 200
    assert "1 source" in resp.text
    assert _source_display_ids(tmp_path / "test.ace") == ["one"]


def test_import_folder_preview_token_is_opaque(client_with_project):
    """The token carries no folder path and is an unguessable per-preview id."""
    client, tmp_path = client_with_project
    folder = tmp_path / "texts"
    folder.mkdir()
    (folder / "one.txt").write_text("First document", encoding="utf-8")

    resp = client.post("/api/import/folder", data={"path": str(folder)})
    token = _extract_manifest_token(resp.text)

    assert str(folder) not in resp.text
    assert str(folder) not in token
    assert re.fullmatch(r"[A-Za-z0-9_-]{40,}", token)
    again = client.post("/api/import/folder", data={"path": str(folder)})
    assert _extract_manifest_token(again.text) != token


def test_folder_preview_css_wraps_long_metadata_and_stacks_header():
    css = Path("src/ace/static/css/ace.css").read_text(encoding="utf-8")
    toolbar = re.search(r"\.ace-folder-preview-toolbar \{([^}]*)\}", css)
    assert toolbar and "flex-wrap: wrap" in toolbar.group(1)
    crumb = re.search(r"\.ace-folder-preview-crumb \{([^}]*)\}", css)
    assert crumb and "overflow-wrap: anywhere" in crumb.group(1)
    header = re.search(r"\.ace-folder-preview-source-header \{([^}]*)\}", css)
    assert header and "flex-wrap: wrap" in css[header.start():]
    assert ".ace-folder-preview-source-header > div { min-width: 0; }" in css
    assert "grid-template-columns: 1fr" in css


def test_folder_preview_metadata_can_shrink_and_wrap():
    css = Path("src/ace/static/css/ace.css").read_text(encoding="utf-8")

    selectors = (
        ".ace-folder-preview-crumb b",
        ".ace-folder-preview-row b,\n.ace-folder-preview-row small,\n"
        ".ace-folder-preview-exclusion b,\n.ace-folder-preview-exclusion small",
        ".ace-folder-preview-source-header > span",
    )
    for selector in selectors:
        match = re.search(re.escape(selector) + r" \{([^}]*)\}", css)
        assert match, f"missing metadata rule for {selector}"
        declarations = match.group(1)
        assert "min-width: 0" in declarations
        assert "overflow-wrap: anywhere" in declarations

    source_meta = re.search(
        r"\.ace-folder-preview-source-header > span \{([^}]*)\}", css
    )
    assert source_meta and "flex: 1 1 auto" in source_meta.group(1)


def test_import_folder_confirm_excludes_files_added_after_preview(client_with_project):
    """Confirmation imports the saved manifest, never a fresh folder scan."""
    client, tmp_path = client_with_project
    folder = tmp_path / "texts"
    folder.mkdir()
    (folder / "one.txt").write_text("First document", encoding="utf-8")

    preview = client.post("/api/import/folder", data={"path": str(folder)})
    token = _extract_manifest_token(preview.text)

    (folder / "late.txt").write_text("Added after preview", encoding="utf-8")

    resp = client.post("/api/import/folder/confirm", data={"manifest_token": token})

    assert resp.status_code == 200
    assert "Import complete" in resp.text
    assert _source_display_ids(tmp_path / "test.ace") == ["one"]


@pytest.mark.parametrize(
    ("mutation", "expected_detail"),
    [
        ("changed", "file changed since preview"),
        ("deleted", "file is missing"),
        ("unreadable", "file could not be read (PermissionError)"),
    ],
)
def test_import_folder_confirm_requires_repreview_and_writes_nothing(
    client_with_project, monkeypatch, mutation, expected_detail
):
    """Changed, deleted, and unreadable ready files refuse with zero writes."""
    client, tmp_path = client_with_project
    app = client.app
    folder = tmp_path / "texts"
    folder.mkdir()
    (folder / "one.txt").write_text("First document", encoding="utf-8")
    (folder / "two.txt").write_text("Second document", encoding="utf-8")

    preview = client.post("/api/import/folder", data={"path": str(folder)})
    token = _extract_manifest_token(preview.text)

    if mutation == "changed":
        (folder / "one.txt").write_text("Rewritten after preview", encoding="utf-8")
    elif mutation == "deleted":
        (folder / "one.txt").unlink()
    else:

        def failing_read(path, saved_fingerprint):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(importer, "_read_validated_ready_bytes", failing_read)

    resp = client.post("/api/import/folder/confirm", data={"manifest_token": token})

    assert resp.status_code == 200
    assert 'data-repreview-required="true"' in resp.text
    assert "one.txt" in resp.text
    assert expected_detail in resp.text
    assert "Preview the folder again" in resp.text
    assert "Choose folder again" in resp.text
    assert "Import complete" not in resp.text
    assert "Added " not in resp.text
    assert _source_display_ids(tmp_path / "test.ace") == []
    assert _last_import_source_ids(app) is None


def test_import_folder_confirm_unknown_or_blank_token_requires_new_preview(
    client_with_project,
):
    client, tmp_path = client_with_project
    for token_value in ("bogus-token", ""):
        resp = client.post(
            "/api/import/folder/confirm", data={"manifest_token": token_value}
        )
        assert resp.status_code == 200
        assert 'data-repreview-required="true"' in resp.text
        assert "Import complete" not in resp.text
    assert _source_display_ids(tmp_path / "test.ace") == []


def test_import_folder_confirm_expired_token_requires_new_preview(client_with_project):
    client, tmp_path = client_with_project
    # A zero TTL makes every manifest expire the moment it is saved.
    client.app.state.folder_import_manifests.ttl_seconds = 0.0

    folder = tmp_path / "texts"
    folder.mkdir()
    (folder / "one.txt").write_text("First document", encoding="utf-8")
    preview = client.post("/api/import/folder", data={"path": str(folder)})
    token = _extract_manifest_token(preview.text)

    resp = client.post("/api/import/folder/confirm", data={"manifest_token": token})

    assert 'data-repreview-required="true"' in resp.text
    assert "Import complete" not in resp.text
    assert _source_display_ids(tmp_path / "test.ace") == []


def test_import_folder_confirm_consumed_token_requires_new_preview(client_with_project):
    client, tmp_path = client_with_project
    folder = tmp_path / "texts"
    folder.mkdir()
    (folder / "one.txt").write_text("First document", encoding="utf-8")

    preview = client.post("/api/import/folder", data={"path": str(folder)})
    token = _extract_manifest_token(preview.text)

    first = client.post("/api/import/folder/confirm", data={"manifest_token": token})
    assert "Import complete" in first.text

    second = client.post("/api/import/folder/confirm", data={"manifest_token": token})
    assert 'data-repreview-required="true"' in second.text
    assert "Import complete" not in second.text
    # The first confirmation imported exactly once; the replay imports nothing.
    assert _source_display_ids(tmp_path / "test.ace") == ["one"]


def test_import_folder_confirm_insert_failure_keeps_last_import_untouched(
    client_with_project,
):
    """A failing batch rolls back fully and never publishes last-import ids."""
    client, tmp_path = client_with_project
    app = client.app

    conn = open_project(tmp_path / "test.ace")
    try:
        conn.execute(
            "CREATE TRIGGER abort_second_source BEFORE INSERT ON source "
            "WHEN NEW.display_id = 'two' "
            "BEGIN SELECT RAISE(ABORT, 'blocked'); END"
        )
        conn.commit()
    finally:
        conn.close()

    folder = tmp_path / "texts"
    folder.mkdir()
    (folder / "one.txt").write_text("First document", encoding="utf-8")
    (folder / "two.txt").write_text("Second document", encoding="utf-8")
    preview = client.post("/api/import/folder", data={"path": str(folder)})
    token = _extract_manifest_token(preview.text)

    app.state.last_import_source_ids = ["sentinel-id"]
    resp = client.post("/api/import/folder/confirm", data={"manifest_token": token})

    assert resp.status_code == 200
    assert 'data-repreview-required="true"' in resp.text
    assert "Import complete" not in resp.text
    assert _source_display_ids(tmp_path / "test.ace") == []
    assert app.state.last_import_source_ids == ["sentinel-id"]


def test_import_folder_confirm_sets_last_import_and_retains_duplicate_accounting(
    client_with_project,
):
    """Success stores exactly the created ids; reviewed duplicates stay counted."""
    client, tmp_path = client_with_project
    app = client.app
    project_path = tmp_path / "test.ace"

    conn = open_project(project_path)
    try:
        add_source(
            conn, display_id="dup", content_text="Existing text", source_type="file"
        )
    finally:
        conn.close()

    folder = tmp_path / "texts"
    folder.mkdir()
    (folder / "dup.txt").write_text("Duplicate label", encoding="utf-8")
    (folder / "one.txt").write_text("First document", encoding="utf-8")

    preview = client.post("/api/import/folder", data={"path": str(folder)})
    token = _extract_manifest_token(preview.text)

    resp = client.post("/api/import/folder/confirm", data={"manifest_token": token})

    assert resp.status_code == 200
    assert "1 source" in resp.text
    assert "Skipped 1 source with a label already in use in this project." in resp.text
    assert _source_display_ids(project_path) == ["dup", "one"]
    assert app.state.last_import_source_ids == [
        _source_ids_by_label(project_path)["one"]
    ]


def test_import_folder_confirm_retains_empty_file_accounting(client_with_project):
    """Empty files stay skipped in the confirmed result and last-import ids."""
    client, tmp_path = client_with_project
    app = client.app
    project_path = tmp_path / "test.ace"
    folder = tmp_path / "texts"
    folder.mkdir()
    (folder / "empty.txt").write_text("", encoding="utf-8")
    (folder / "filled.txt").write_text("Some text", encoding="utf-8")

    preview = client.post("/api/import/folder", data={"path": str(folder)})
    token = _extract_manifest_token(preview.text)

    resp = client.post("/api/import/folder/confirm", data={"manifest_token": token})

    assert resp.status_code == 200
    assert "1 source" in resp.text
    assert "Skipped 1 empty source." in resp.text
    assert "already present" not in resp.text
    assert _source_display_ids(project_path) == ["filled"]
    assert app.state.last_import_source_ids == [
        _source_ids_by_label(project_path)["filled"]
    ]


def test_project_create_clears_saved_folder_import_manifests(client_with_project):
    """Changing projects drops saved manifests and the last-import record."""
    client, tmp_path = client_with_project
    app = client.app
    folder = tmp_path / "texts"
    folder.mkdir()
    (folder / "one.txt").write_text("First document", encoding="utf-8")

    preview = client.post("/api/import/folder", data={"path": str(folder)})
    token = _extract_manifest_token(preview.text)

    app.state.last_import_source_ids = ["sentinel-id"]
    other = tmp_path / "other.ace"
    created = client.post(
        "/api/project/create",
        data={"name": "Other", "path": str(other)},
    )
    assert created.status_code == 200
    assert app.state.last_import_source_ids is None

    confirm = client.post("/api/import/folder/confirm", data={"manifest_token": token})
    assert 'data-repreview-required="true"' in confirm.text
    assert "Import complete" not in confirm.text

    conn = open_project(other)
    try:
        assert list_sources(conn) == []
    finally:
        conn.close()


def _make_other_project(tmp_path: Path, with_source: bool = False) -> Path:
    """A second .ace project to switch to, optionally seeded with a source."""
    other = tmp_path / "other.ace"
    conn = create_project(str(other), "Other")
    try:
        if with_source:
            add_source(
                conn, display_id="seed", content_text="Seed text", source_type="file"
            )
    finally:
        conn.close()
    return other


def test_project_open_clears_saved_folder_import_manifests(client_with_project):
    """Switching via /api/project/open refuses tokens previewed in the old project."""
    client, tmp_path = client_with_project
    app = client.app
    folder = tmp_path / "texts"
    folder.mkdir()
    (folder / "one.txt").write_text("First document", encoding="utf-8")

    preview = client.post("/api/import/folder", data={"path": str(folder)})
    token = _extract_manifest_token(preview.text)

    other = _make_other_project(tmp_path)
    opened = client.post("/api/project/open", data={"path": str(other)})

    assert opened.status_code == 200
    assert opened.headers["hx-redirect"] == "/import"
    assert app.state.project_path == str(other)

    confirm = client.post("/api/import/folder/confirm", data={"manifest_token": token})
    assert 'data-repreview-required="true"' in confirm.text
    assert "Import complete" not in confirm.text

    conn = open_project(other)
    try:
        assert list_sources(conn) == []
    finally:
        conn.close()

    # The switch must not break the flow: a fresh preview confirms normally.
    fresh = client.post("/api/import/folder", data={"path": str(folder)})
    fresh_token = _extract_manifest_token(fresh.text)
    ok = client.post("/api/import/folder/confirm", data={"manifest_token": fresh_token})
    assert "Import complete" in ok.text
    assert _source_display_ids(other) == ["one"]


def test_coding_page_open_clears_saved_folder_import_manifests(client_with_project):
    """Switching via /code?open= refuses tokens previewed in the old project."""
    client, tmp_path = client_with_project
    app = client.app
    folder = tmp_path / "texts"
    folder.mkdir()
    (folder / "one.txt").write_text("First document", encoding="utf-8")

    preview = client.post("/api/import/folder", data={"path": str(folder)})
    token = _extract_manifest_token(preview.text)

    other = _make_other_project(tmp_path, with_source=True)
    opened = client.get("/code", params={"open": str(other)})

    assert opened.status_code == 200
    assert app.state.project_path == str(other)

    confirm = client.post("/api/import/folder/confirm", data={"manifest_token": token})
    assert 'data-repreview-required="true"' in confirm.text
    assert "Import complete" not in confirm.text

    conn = open_project(other)
    try:
        assert [source["display_id"] for source in list_sources(conn)] == ["seed"]
    finally:
        conn.close()


def test_failed_project_open_keeps_saved_folder_import_manifests(client_with_project):
    """Only a successful switch drops manifests — a failed open stays in A."""
    client, tmp_path = client_with_project
    folder = tmp_path / "texts"
    folder.mkdir()
    (folder / "one.txt").write_text("First document", encoding="utf-8")

    preview = client.post("/api/import/folder", data={"path": str(folder)})
    token = _extract_manifest_token(preview.text)

    refused = client.post(
        "/api/project/open", data={"path": str(tmp_path / "missing.ace")}
    )
    assert refused.status_code == 200
    assert client.app.state.project_path == str(tmp_path / "test.ace")

    confirm = client.post("/api/import/folder/confirm", data={"manifest_token": token})
    assert "Import complete" in confirm.text
    assert _source_display_ids(tmp_path / "test.ace") == ["one"]


def test_import_remove_last_deletes_stored_sources(client_with_project):
    """POST /api/import/remove-last deletes the stored source ids + dependents,
    clears the stored ids, and reloads the page."""
    client, tmp_path = client_with_project
    app = client.app

    # Insert two sources directly and store their ids as the "last import".
    from ace.db.connection import open_project
    conn = open_project(tmp_path / "test.ace")
    try:
        conn.execute(
            "INSERT INTO source (id, display_id, source_type, source_column, "
            "filename, metadata_json, sort_order, created_at) "
            "VALUES ('s1', 'A', 'file', NULL, 'a.txt', NULL, 1, '2026-01-01T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO source (id, display_id, source_type, source_column, "
            "filename, metadata_json, sort_order, created_at) "
            "VALUES ('s2', 'B', 'file', NULL, 'b.txt', NULL, 2, '2026-01-01T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO source_content (source_id, content_text, content_hash) "
            "VALUES ('s1', 'text a', 'x'), ('s2', 'text b', 'y')"
        )
        conn.commit()
    finally:
        conn.close()

    app.state.last_import_source_ids = ["s1", "s2"]
    app.state.last_import_project_path = app.state.project_path
    app.state.last_import_token = "test-import"

    resp = client.post("/api/import/remove-last", data={"removal_token": "test-import"})
    assert resp.status_code == 200
    assert "Removed the last import." in resp.text
    assert resp.headers.get("HX-Refresh") == "true"
    # Stored ids cleared — a second call reports nothing to remove.
    assert app.state.last_import_source_ids is None

    conn = open_project(tmp_path / "test.ace")
    try:
        assert conn.execute("SELECT COUNT(*) FROM source").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM source_content").fetchone()[0] == 0
    finally:
        conn.close()

    resp = client.post("/api/import/remove-last")
    assert resp.status_code == 200
    assert "No import to remove." in resp.text


def test_import_remove_last_reports_annotations_also_removed(client_with_project):
    """When the removed import had annotations, the status notes how many went."""
    client, tmp_path = client_with_project
    app = client.app

    from ace.db.connection import open_project
    conn = open_project(tmp_path / "test.ace")
    try:
        conn.execute(
            "INSERT INTO source (id, display_id, source_type, source_column, "
            "filename, metadata_json, sort_order, created_at) "
            "VALUES ('s1', 'A', 'file', NULL, 'a.txt', NULL, 1, '2026-01-01T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO source_content (source_id, content_text, content_hash) "
            "VALUES ('s1', 'text a', 'x')"
        )
        # A code + coder + annotation on the imported source.
        conn.execute(
            "INSERT INTO coder (id, name) VALUES ('c1', 'alice')"
        )
        conn.execute(
            "INSERT INTO codebook_code (id, name, colour, kind, parent_id, sort_order, created_at) "
            "VALUES ('code1', 'Joy', '#ff0000', 'code', NULL, 1, '2026-01-01T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO assignment (id, source_id, coder_id, assigned_at, updated_at) "
            "VALUES ('asg1', 's1', 'c1', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO annotation (id, source_id, coder_id, code_id, start_offset, "
            "end_offset, selected_text, created_at, updated_at) "
            "VALUES ('ann1', 's1', 'c1', 'code1', 0, 4, 'text', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')"
        )
        conn.commit()
    finally:
        conn.close()

    app.state.last_import_source_ids = ["s1"]
    app.state.last_import_project_path = app.state.project_path
    app.state.last_import_token = "test-import"

    resp = client.post("/api/import/remove-last", data={"removal_token": "test-import"})
    assert resp.status_code == 200
    assert "1 annotation also removed." in resp.text
    assert resp.headers.get("HX-Refresh") == "true"


def test_import_remove_last_with_no_stored_ids(client_with_project):
    """With no prior import stored, the route returns the error status."""
    client, _ = client_with_project
    app = client.app
    app.state.last_import_source_ids = None

    resp = client.post("/api/import/remove-last")
    assert resp.status_code == 200
    assert "No import to remove." in resp.text


# -------------------------------------------------------------------------
# PR #123 review findings
# -------------------------------------------------------------------------


# Finding (1): File-type label — _folder_file_kind_label
# -------------------------------------------------------------------------

def test_folder_file_kind_label_markdown_extensions():
    """_folder_file_kind_label returns 'Markdown file' for .md and .markdown."""
    from ace.routes.api_support import _folder_file_kind_label

    assert _folder_file_kind_label("readme.md") == "Markdown file"
    assert _folder_file_kind_label("notes.markdown") == "Markdown file"
    assert _folder_file_kind_label("nested/doc.MD") == "Markdown file"
    assert _folder_file_kind_label("nested/doc.MARKDOWN") == "Markdown file"


def test_folder_file_kind_label_text_files():
    """_folder_file_kind_label returns 'Text file' for .txt and any other extension."""
    from ace.routes.api_support import _folder_file_kind_label

    assert _folder_file_kind_label("doc.txt") == "Text file"
    assert _folder_file_kind_label("doc.TXT") == "Text file"
    assert _folder_file_kind_label("doc.csv") == "Text file"
    assert _folder_file_kind_label("no_extension") == "Text file"


def test_folder_preview_row_meta_uses_file_kind_label_for_md(client_with_project):
    """Row small-text and canvas meta show 'Markdown file' for .md entries."""
    client, tmp_path = client_with_project
    folder = tmp_path / "mixed-kinds"
    folder.mkdir()
    (folder / "readme.md").write_text("Markdown content", encoding="utf-8")
    (folder / "prose.txt").write_text("Plain text content", encoding="utf-8")

    resp = client.post("/api/import/folder", data={"path": str(folder)})

    assert resp.status_code == 200
    # The .md file should show 'Markdown file' on both surfaces
    assert "Markdown file" in resp.text
    # The .txt file should show 'Text file' on the initial canvas (it's selected first
    # or the md file canvas meta shows Markdown file)
    assert "Text file" in resp.text


def test_folder_preview_initial_canvas_meta_reflects_file_kind(client_with_project):
    """First selected file canvas meta string includes the correct file-type label."""
    client, tmp_path = client_with_project
    folder = tmp_path / "md-only"
    folder.mkdir()
    (folder / "alpha.md").write_text("Markdown document", encoding="utf-8")

    resp = client.post("/api/import/folder", data={"path": str(folder)})

    assert resp.status_code == 200
    # Canvas meta for initial selection must contain 'Markdown file'
    assert "Markdown file" in resp.text
    assert "Text file" not in resp.text


# Finding (2): Lazy bounded preview — no inline content on rows; GET endpoint
# -------------------------------------------------------------------------

def test_folder_preview_rows_have_no_inline_content_attribute(client_with_project):
    """Row buttons must not carry data-folder-preview-content or -truncated."""
    client, tmp_path = client_with_project
    folder = tmp_path / "lazy-preview"
    folder.mkdir()
    (folder / "short.txt").write_text("Short content", encoding="utf-8")
    (folder / "long.txt").write_text("x" * 9_000, encoding="utf-8")

    resp = client.post("/api/import/folder", data={"path": str(folder)})

    assert resp.status_code == 200
    assert "data-folder-preview-content" not in resp.text
    assert "data-folder-preview-truncated" not in resp.text


def test_preview_file_route_returns_bounded_content(client_with_project):
    """GET /api/import/folder/preview-file returns {content, truncated} for ready path."""
    client, tmp_path = client_with_project
    folder = tmp_path / "lazy-fetch"
    folder.mkdir()
    long_text = "y" * 9_000
    (folder / "big.txt").write_text(long_text, encoding="utf-8")

    preview = client.post("/api/import/folder", data={"path": str(folder)})
    token = _extract_manifest_token(preview.text)

    resp = client.get(
        "/api/import/folder/preview-file",
        params={"manifest_token": token, "path": "big.txt"},
    )

    assert resp.status_code == 200
    data = resp.json()
    assert "content" in data
    assert "truncated" in data
    assert data["truncated"] is True
    assert len(data["content"]) <= 8_000
    manifest = client.app.state.folder_import_manifests.peek(token)
    assert len(manifest.ready_entries[0].content_text) <= 8_000
    result = client.post("/api/import/folder/confirm", data={"manifest_token": token})
    assert result.status_code == 200
    conn = open_project(tmp_path / "test.ace")
    try:
        source = list_sources(conn)[0]
        assert get_source_content(conn, source["id"])["content_text"] == long_text
    finally:
        conn.close()


def test_preview_file_route_short_file_not_truncated(client_with_project):
    """GET /api/import/folder/preview-file: short file has truncated=False."""
    client, tmp_path = client_with_project
    folder = tmp_path / "lazy-short"
    folder.mkdir()
    (folder / "small.txt").write_text("Hello world", encoding="utf-8")

    preview = client.post("/api/import/folder", data={"path": str(folder)})
    token = _extract_manifest_token(preview.text)

    resp = client.get(
        "/api/import/folder/preview-file",
        params={"manifest_token": token, "path": "small.txt"},
    )

    assert resp.status_code == 200
    data = resp.json()
    assert data["content"] == "Hello world"
    assert data["truncated"] is False


def test_preview_file_route_unknown_token_refused(client_with_project):
    """GET /api/import/folder/preview-file: unknown token → 404 JSON."""
    client, _ = client_with_project

    resp = client.get(
        "/api/import/folder/preview-file",
        params={"manifest_token": "bogus-token", "path": "any.txt"},
    )

    assert resp.status_code == 404
    assert resp.headers.get("content-type", "").startswith("application/json")


def test_preview_file_route_expired_token_refused(client_with_project):
    """GET /api/import/folder/preview-file: expired token → 404 JSON."""
    client, tmp_path = client_with_project
    client.app.state.folder_import_manifests.ttl_seconds = 0.0

    folder = tmp_path / "expired-lazy"
    folder.mkdir()
    (folder / "doc.txt").write_text("Content", encoding="utf-8")

    preview = client.post("/api/import/folder", data={"path": str(folder)})
    token = _extract_manifest_token(preview.text)

    resp = client.get(
        "/api/import/folder/preview-file",
        params={"manifest_token": token, "path": "doc.txt"},
    )

    assert resp.status_code == 404


def test_preview_file_route_non_ready_path_refused(client_with_project):
    """GET /api/import/folder/preview-file: path not in ready entries → 404."""
    client, tmp_path = client_with_project
    folder = tmp_path / "non-ready"
    folder.mkdir()
    (folder / "ok.txt").write_text("Good content", encoding="utf-8")

    preview = client.post("/api/import/folder", data={"path": str(folder)})
    token = _extract_manifest_token(preview.text)

    resp = client.get(
        "/api/import/folder/preview-file",
        params={"manifest_token": token, "path": "nonexistent.txt"},
    )

    assert resp.status_code == 404


def test_peek_does_not_consume_token_confirm_still_works(client_with_project):
    """Several peek calls do not consume the token; confirm still imports once."""
    client, tmp_path = client_with_project
    folder = tmp_path / "peek-test"
    folder.mkdir()
    (folder / "doc.txt").write_text("Document content", encoding="utf-8")

    preview = client.post("/api/import/folder", data={"path": str(folder)})
    token = _extract_manifest_token(preview.text)

    # Several peek calls via the preview-file route
    for _ in range(3):
        peek = client.get(
            "/api/import/folder/preview-file",
            params={"manifest_token": token, "path": "doc.txt"},
        )
        assert peek.status_code == 200

    # Token is still live; confirm should import successfully
    confirm = client.post("/api/import/folder/confirm", data={"manifest_token": token})
    assert "Import complete" in confirm.text
    assert _source_display_ids(tmp_path / "test.ace") == ["doc"]

    # Token now consumed; second confirm fails
    second = client.post("/api/import/folder/confirm", data={"manifest_token": token})
    assert 'data-repreview-required="true"' in second.text


# Finding (3)+(4): Duplicate wording
# -------------------------------------------------------------------------

def test_folder_preview_status_label_duplicate_is_label_already_in_use(
    client_with_project,
):
    """Duplicate category shows 'Label already in use' in the exclusions panel."""
    client, tmp_path = client_with_project
    project_path = tmp_path / "test.ace"

    conn = open_project(project_path)
    try:
        add_source(conn, display_id="dup", content_text="Existing", source_type="file")
    finally:
        conn.close()

    folder = tmp_path / "dup-check"
    folder.mkdir()
    (folder / "dup.txt").write_text("Duplicate label text", encoding="utf-8")
    (folder / "ok.txt").write_text("New file text", encoding="utf-8")

    resp = client.post("/api/import/folder", data={"path": str(folder)})

    assert resp.status_code == 200
    assert "Label already in use" in resp.text
    assert "Already in this project" not in resp.text


def test_folder_import_completed_uses_label_already_in_use_phrasing(
    client_with_project,
):
    """Confirmed folder import skipped-duplicate notice says 'label already in use'."""
    client, tmp_path = client_with_project
    project_path = tmp_path / "test.ace"

    conn = open_project(project_path)
    try:
        add_source(conn, display_id="dup", content_text="Existing", source_type="file")
    finally:
        conn.close()

    folder = tmp_path / "dup-confirm"
    folder.mkdir()
    (folder / "dup.txt").write_text("Duplicate label text", encoding="utf-8")
    (folder / "new.txt").write_text("New file text", encoding="utf-8")

    preview = client.post("/api/import/folder", data={"path": str(folder)})
    token = _extract_manifest_token(preview.text)

    resp = client.post("/api/import/folder/confirm", data={"manifest_token": token})

    assert resp.status_code == 200
    # The skipped-duplicate notice must use 'label already in use' phrasing
    assert "label already in use" in resp.text.lower()
    assert "already present in this project" not in resp.text


def test_switch_during_folder_scan_cannot_publish_old_preview(client_with_project, monkeypatch):
    client, tmp_path = client_with_project
    folder = tmp_path / "texts"
    folder.mkdir()
    (folder / "one.txt").write_text("First document", encoding="utf-8")
    other = _make_other_project(tmp_path)
    old = client.app.state.project_path
    client.app.state.undo_managers[old] = object()
    scanning = threading.Event()
    release = threading.Event()
    original = importer.build_folder_import_preview

    def delayed_scan(*args):
        scanning.set()
        assert release.wait(10)
        return original(*args)

    monkeypatch.setattr(importer, "build_folder_import_preview", delayed_scan)
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = pool.submit(client.post, "/api/import/folder", data={"path": str(folder)})
        try:
            assert scanning.wait(5)
            opened = pool.submit(client.post, "/api/project/open", data={"path": str(other)})
            assert opened.result(timeout=5).headers["hx-redirect"] == "/import"
            assert old not in client.app.state.undo_managers
        finally:
            release.set()
        response = pending.result(timeout=5)
    assert response.status_code == 409
    assert "manifest_token" not in response.text
    assert _source_display_ids(other) == []

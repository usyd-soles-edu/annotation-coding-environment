"""Matching review receipts are stage/project scoped and safe to undo."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db.connection import create_project, open_project
from ace.models.source import add_source
from ace.services.importer import import_csv


@pytest.fixture
def staged(tmp_path, monkeypatch):
    monkeypatch.setattr("ace.app._DATA_DIR", tmp_path / "settings")
    monkeypatch.setattr("ace.routes.api_project_import.remember_recent_project", lambda *a: None)
    path = tmp_path / "test.ace"
    conn = create_project(path, "Matching")
    source = add_source(conn, "1.0", "Old <script>text</script> 🐨", "row")
    conn.close()
    csv = tmp_path / "input.csv"
    csv.write_text('id,text\n1.00,"New <img src=x onerror=alert(1)> text"\nother,New source\n', encoding="utf-8")
    with TestClient(create_app()) as client:
        client.post("/api/project/open", data={"path": str(path)})
        assert client.post("/api/import/file", data={"path": str(csv)}).status_code == 200
        fields = {"stage_token": client.app.state.import_stage_token,
                  "id_column": "id", "text_columns": json.dumps(["text"])}
        response = client.post("/api/import/commit", data=fields)
        assert "Review possible source matches" in response.text
        fields["match_token"] = client.app.state.import_match_review[1]
        yield client, path, csv, source, fields, response


def label(path, source):
    conn = open_project(path)
    try:
        return conn.execute("SELECT display_id FROM source WHERE id=?", (source,)).fetchone()[0]
    finally:
        conn.close()


def test_review_escapes_text_and_waits_for_explicit_choice(staged):
    client, path, csv, source, fields, response = staged
    assert "&lt;script&gt;" in response.text
    assert "&lt;img" in response.text and "<img" not in response.text
    assert "DIFFERENT existing text" in response.text
    assert "until ACE closes" in response.text
    assert label(path, source) == "1.0"
    assert client.app.state.last_import_token is None
    assert "Choose how" in client.post("/api/import/commit", data=fields).text
    assert label(path, source) == "1.0"


def test_confirm_records_one_undo_entry_and_button_only_reverts_labels(staged):
    client, path, csv, source, fields, _ = staged
    response = client.post("/api/import/commit", data={**fields, "match_ids": [source]})
    assert "Undo label matches" in response.text
    assert "Matched 1 existing source label" in response.text
    manager = client.app.state.undo_managers[str(path)]
    assert len(manager.undo_stack) == 1  # callback + awaiting route must not double-push
    token = client.app.state.last_import_token
    assert label(path, source) == "1.00"
    assert client.app.state.import_match_review is None
    assert "no longer current" in client.post("/api/import/commit", data={**fields, "match_ids": [source]}).text
    assert "cannot be undone" in client.post("/api/import/undo-matches", data={"match_token": "bad"}).text
    result = client.post("/api/import/undo-matches", data={"match_token": token})
    assert "Label matches undone" in result.text
    assert label(path, source) == "1.0"
    conn = open_project(path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM source").fetchone()[0] == 2
        assert conn.execute("SELECT display_id FROM source WHERE id != ?", (source,)).fetchone()[0] == "other"
    finally:
        conn.close()
    redo = client.post("/api/redo")
    assert redo.status_code == 200 and label(path, source) == "1.00"


@pytest.mark.parametrize("change", ["columns", "file", "project", "token", "source", "stage"])
def test_stale_choices_do_not_write(staged, tmp_path, change):
    client, path, csv, source, fields, _ = staged
    fields = {**fields, "match_ids": [source]}
    if change == "columns":
        fields["text_columns"] = json.dumps(["id"])
    elif change == "file":
        csv.write_text("id,text\n1.00,New file content\n", encoding="utf-8")
    elif change == "project":
        other = tmp_path / "other.ace"
        create_project(other, "Other").close()
        client.post("/api/project/open", data={"path": str(other)})
    elif change == "token":
        fields["match_token"] = "stale"
    elif change == "source":
        conn = open_project(path)
        conn.execute("UPDATE source_content SET content_text='New stored text' WHERE source_id=?", (source,))
        conn.commit()
        conn.close()
    else:
        client.post("/api/import/file", data={"path": str(csv)})
    response = client.post("/api/import/commit", data=fields)
    assert "ace-statusbar-event--err" in response.text
    assert label(path, source) == "1.0"
    conn = open_project(path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM source").fetchone()[0] == 1
    finally:
        conn.close()


def test_keep_all_separate_is_an_explicit_no_match_action(staged):
    client, path, csv, source, fields, _ = staged
    response = client.post("/api/import/commit", data={**fields, "match_policy": "separate_all"})
    assert "Imported successfully" in response.text and "Undo label matches" not in response.text
    assert label(path, source) == "1.0"
    conn = open_project(path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM source").fetchone()[0] == 3
    finally:
        conn.close()


def test_cancel_rolls_back_labels_and_new_sources(staged, monkeypatch):
    client, path, csv, source, fields, _ = staged
    reached = threading.Event()
    release = threading.Event()

    def held_import(*args, **kwargs):
        progress = kwargs["on_progress"]
        def pause(processed):
            progress(processed)
            if processed == 1:
                reached.set()
                assert release.wait(5)
        return import_csv(*args, **{**kwargs, "on_progress": pause})

    monkeypatch.setattr("ace.services.importer.import_csv", held_import)
    with ThreadPoolExecutor() as pool:
        request = pool.submit(client.post, "/api/import/commit", data={**fields, "match_ids": [source]})
        assert reached.wait(3)
        try:
            cancelled = client.post("/api/import/cancel", data={"stage_token": fields["stage_token"]})
            assert cancelled.status_code == 200
        finally:
            release.set()
        assert "Import cancelled" in request.result(timeout=5).text
    assert label(path, source) == "1.0"
    assert not client.app.state.undo_managers[str(path)].undo_stack


def test_project_switch_after_commit_retains_undo_in_original_project(staged, tmp_path, monkeypatch):
    client, path, csv, source, fields, _ = staged
    reached = threading.Event()
    release = threading.Event()
    def held_after_commit(*args, **kwargs):
        result = import_csv(*args, **kwargs)
        reached.set()
        assert release.wait(5)
        return result
    monkeypatch.setattr("ace.services.importer.import_csv", held_after_commit)
    other = tmp_path / "other.ace"
    create_project(other, "Other").close()
    with ThreadPoolExecutor() as pool:
        request = pool.submit(client.post, "/api/import/commit", data={**fields, "match_ids": [source]})
        assert reached.wait(3)
        try:
            client.post("/api/project/open", data={"path": str(other)})
        finally:
            release.set()
        assert "previous project" in request.result(timeout=5).text
    assert client.app.state.last_import_token is None
    assert len(client.app.state.undo_managers[str(path)].undo_stack) == 1
    client.post("/api/project/open", data={"path": str(path)})
    assert "Undid" in client.post("/api/undo").text
    assert label(path, source) == "1.0"


def test_label_undo_redo_refreshes_audit_labels(staged):
    client, path, csv, source, fields, _ = staged
    client.post("/api/import/commit", data={**fields, "match_ids": [source]})
    response = client.post("/api/undo", data={"codebook_mode": "audit"})
    assert response.headers.get("hx-refresh") == "true"
    assert label(path, source) == "1.0"
    response = client.post("/api/redo", data={"codebook_mode": "audit"})
    assert response.headers.get("hx-refresh") == "true"
    assert label(path, source) == "1.00"

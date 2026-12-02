"""The CSV route imports once, reports row identity and removes only added rows."""

import json

from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db.connection import create_project, open_project
from ace.models.assignment import ensure_assignments
from ace.models.project import list_coders
from ace.models.source import add_source


def test_automatic_csv_result_and_removal_preserve_existing_rows(tmp_path, monkeypatch):
    monkeypatch.setattr("ace.app._DATA_DIR", tmp_path / "settings")
    monkeypatch.setattr("ace.routes.api_project_import.remember_recent_project", lambda *a: None)
    project = tmp_path / "project.ace"
    conn = create_project(project, "Automatic CSV")
    original = add_source(conn, "1.0", "Original", "row", metadata={"group": "A"})
    ensure_assignments(conn, list_coders(conn)[0]["id"])
    before = {table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table}")]
              for table in ("source", "source_content", "assignment")}
    conn.close()
    path = tmp_path / "responses<&>.csv"
    path.write_text('id,text,group\n1.00,Original,A\n1.0,Changed,A\nnew,Other,B\n', encoding="utf-8")
    with TestClient(create_app()) as client:
        client.post("/api/project/open", data={"path": str(project)})
        preview = client.post("/api/import/file", data={"path": str(path)})
        assert "responses&lt;&amp;&gt;.csv" in preview.text
        fields = {"stage_token": client.app.state.import_stage_token, "id_column": "id", "text_columns": json.dumps(["text"])}
        response = client.post("/api/import/commit", data=fields)
        assert response.status_code == 200
        assert "2 sources" in response.text
        assert "Skipped 1 identical response" in response.text
        assert "Added 1 separate response" in response.text
        assert "responses&lt;&amp;&gt;.csv" in response.text
        assert "ID column: id" in response.text and "Text columns: text" in response.text
        assert "import-reconcile-form" not in response.text
        assert "Undo label matches" not in response.text
        assert "no longer current" in client.post("/api/import/commit", data=fields).text
        conn = open_project(project)
        try:
            assert conn.execute("SELECT COUNT(*) FROM source").fetchone()[0] == 3
            assert conn.execute("SELECT display_id FROM source WHERE id=?", (original,)).fetchone()[0] == "1.0"
        finally:
            conn.close()
        result = client.post("/api/import/remove-last", data={"removal_token": client.app.state.last_import_token})
        assert result.status_code == 200
        assert client.post("/api/import/undo-matches").status_code == 404
    conn = open_project(project)
    try:
        after = {table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table}")] for table in before}
        assert after == before
    finally:
        conn.close()

"""A removal button may delete only the import that produced that button."""

import json
import re
import sqlite3
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db.connection import create_project, open_project
from ace.models.annotation import add_annotation
from ace.models.codebook import add_code
from ace.models.project import list_coders
from ace.models.source_note import upsert_note


@pytest.fixture
def project_client(tmp_path, monkeypatch):
    monkeypatch.setattr("ace.app._DATA_DIR", tmp_path / "settings")
    monkeypatch.setattr("ace.routes.api_project_import.remember_recent_project", lambda *a: None)
    monkeypatch.setattr("ace.routes.pages.remember_recent_project", lambda *a: None)
    project = tmp_path / "first.ace"
    create_project(project, "First").close()
    with TestClient(create_app()) as client:
        assert client.post("/api/project/open", data={"path": str(project)}).status_code == 200
        yield client, project, tmp_path


def _import(client, root, name, kind):
    if kind == "folder":
        folder = root / name
        folder.mkdir()
        (folder / f"{name}.txt").write_text("Imported source text.", encoding="utf-8")
        preview = client.post("/api/import/folder", data={"path": str(folder)})
        manifest = re.search(r'name="manifest_token" value="([^"]+)"', preview.text).group(1)
        response = client.post("/api/import/folder/confirm", data={"manifest_token": manifest})
    else:
        path = root / f"{name}.csv"
        path.write_text(f"id,text\n{name},Imported source text.\n", encoding="utf-8")
        assert client.post("/api/import/file", data={"path": str(path)}).status_code == 200
        response = client.post("/api/import/commit", data={
            "stage_token": client.app.state.import_stage_token,
            "id_column": "id", "text_columns": json.dumps(["text"]),
        })
    assert response.status_code == 200
    assert "Import complete" in response.text

    class ReceiptParser(HTMLParser):
        token = ""

        def handle_starttag(self, tag, attrs):
            values = dict(attrs)
            if values.get("hx-post") == "/api/import/remove-last":
                self.token = json.loads(values.get("hx-vals", "{}")).get("removal_token", "")

    parser = ReceiptParser()
    parser.feed(response.text)
    return parser.token


def _copy_project(source, destination):
    with sqlite3.connect(source) as original, sqlite3.connect(destination) as copied:
        original.backup(copied)


def _counts(path):
    with sqlite3.connect(path) as conn:
        return tuple(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                     for table in ("source", "annotation", "source_note"))


def _open(client, path, method):
    if method == "post":
        response = client.post("/api/project/open", data={"path": str(path)})
    else:
        response = client.get("/code", params={"open": str(path)})
    assert response.status_code == 200
    assert client.app.state.project_path == str(path)


@pytest.mark.parametrize("kind", ["folder", "csv"])
@pytest.mark.parametrize("open_method", ["post", "get"])
def test_old_button_cannot_remove_a_copied_project(project_client, kind, open_method):
    client, first, root = project_client
    token = _import(client, root, "first-source", kind)
    conn = open_project(first)
    try:
        coder = list_coders(conn)[0]["id"]
        source = conn.execute("SELECT id FROM source").fetchone()[0]
        code = add_code(conn, "Theme", "#112233")
        add_annotation(conn, source, coder, code, 0, 8, "Imported")
        upsert_note(conn, source, coder, "Keep this note")
    finally:
        conn.close()
    second = root / "copy.ace"
    _copy_project(first, second)
    _open(client, second, open_method)
    response = client.post("/api/import/remove-last", data={"removal_token": token})
    assert "Removed the last import." not in response.text
    assert _counts(first) == (1, 1, 1)
    assert _counts(second) == (1, 1, 1)


@pytest.mark.parametrize("switch_project", [False, True])
@pytest.mark.parametrize("kind", ["folder", "csv"])
def test_old_button_cannot_remove_a_newer_batch(project_client, switch_project, kind):
    client, first, root = project_client
    old_token = _import(client, root, "old-source", kind)
    current = first
    if switch_project:
        current = root / "copy.ace"
        _copy_project(first, current)
        _open(client, current, "post")
    new_token = _import(client, root, "new-source", kind)
    assert old_token and new_token and old_token != new_token
    assert new_token == client.app.state.last_import_token
    stale = client.post("/api/import/remove-last", data={"removal_token": old_token})
    assert "no longer available" in stale.text
    assert _counts(current)[0] == 2
    removed = client.post("/api/import/remove-last", data={"removal_token": new_token})
    assert "Removed the last import." in removed.text
    assert _counts(current)[0] == 1
    assert client.app.state.last_import_token is None
    assert client.app.state.last_import_project_path is None


def test_missing_receipt_cannot_remove_an_import(project_client):
    client, project, root = project_client
    _import(client, root, "source", "folder")
    response = client.post("/api/import/remove-last")
    assert "no longer available" in response.text
    assert _counts(project)[0] == 1


def test_refused_project_open_preserves_valid_removal(project_client):
    client, project, root = project_client
    token = _import(client, root, "source", "folder")
    client.post("/api/project/open", data={"path": str(root / "missing.ace")})
    response = client.post("/api/import/remove-last", data={"removal_token": token})
    assert "Removed the last import." in response.text
    assert _counts(project)[0] == 0

"""Shared source positions are scoped to a project file and coder."""

import os
import shutil
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db.connection import checkpoint_and_close, create_project
from ace.models.codebook import add_code
from ace.models.project import list_coders
from ace.models.source import add_source
from ace.routes import runtime
from ace.services.shared_source_position import SharedSourcePositionStore, position_key


def test_store_scopes_copies_and_preserves_newer_positions(tmp_path):
    first = tmp_path / "first.ace"
    copy = tmp_path / "copy.ace"
    first.touch()
    shutil.copyfile(first, copy)
    key = position_key(str(first), "same-project-id", "same-coder")
    assert key != position_key(str(copy), "same-project-id", "same-coder")
    assert key != position_key(str(first), "same-project-id", "other-coder")

    store = SharedSourcePositionStore(tmp_path / "runtime.json")
    assert store.read(key) is None
    assert store.set(key, "source-a", migrate=True)["applied"] is True
    assert store.set(key, "source-b")["revision"] == 2
    assert store.set(key, "stale-source", migrate=True) == {
        "applied": False, "source_id": "source-b", "revision": 2,
    }
    assert store.read(key) == {"source_id": "source-b", "revision": 2}
    if os.name != "nt":
        assert store.path.stat().st_mode & 0o777 == 0o600


def test_authenticated_runtimes_share_only_the_same_project_position(tmp_path):
    project_path = tmp_path / "project.ace"
    copy_path = tmp_path / "copy.ace"
    conn = create_project(str(project_path), "Project")
    coder_id = list_coders(conn)[0]["id"]
    add_source(conn, "A", "First source.", "row")
    add_source(conn, "B", "Second source.", "row")
    checkpoint_and_close(conn)
    shutil.copy2(project_path, copy_path)
    key = position_key(str(project_path), _project_id(project_path), coder_id)

    with ExitStack() as stack:
        clients = []
        for port, token in ((18121, "source-a"), (18122, "source-b")):
            env = {
                "ACE_LAUNCHER_TOKEN": token,
                "ACE_RUNTIME_FILE": str(tmp_path / f"runtime-{port}.json"),
                "ACE_IDLE_TIMEOUT_SECONDS": "300",
            }
            with patch.dict(os.environ, env, clear=False):
                clients.append(stack.enter_context(TestClient(
                    create_app(), base_url=f"http://127.0.0.1:{port}"
                )))

        first, second = clients
        first.get("/launch?token=source-a")
        second.get("/launch?token=source-b")
        first.get("/code", params={"open": str(project_path)})
        second.get("/code", params={"open": str(project_path)})

        # A stale page cannot write into a different project after the runtime
        # changes its active project.
        assert first.post("/api/runtime/source-position", json={
            "project_key": "x" * 64, "source_index": 1,
        }).status_code == 409
        saved = first.post("/api/runtime/source-position", json={
            "project_key": key, "source_index": 1,
        })
        assert saved.status_code == 200
        assert saved.json()["source_id"]
        assert "Second source." in second.get("/code").text
        assert "First source." in second.get("/code?index=0").text

        second.get("/code", params={"open": str(copy_path)})
        assert "First source." in second.get("/code").text
        assert second.post("/api/runtime/source-position", json={
            "project_key": key, "source_index": 1,
        }).status_code == 409

        store = SharedSourcePositionStore(tmp_path / "runtime-18121.json")
        store.set(key, "removed-source")
        assert "First source." in first.get("/code").text
        assert store.read(key)["source_id"] != "removed-source"


def _project_id(path):
    from ace.db.connection import open_project
    from ace.models.project import get_project

    conn = open_project(path)
    try:
        return get_project(conn)["id"]
    finally:
        conn.close()


def test_delayed_position_lookup_leaves_edits_in_standalone_copy(tmp_path, monkeypatch):
    first, second = tmp_path / "first.ace", tmp_path / "second.ace"
    with closing(create_project(first, "First")) as conn:
        coder = list_coders(conn)[0]["id"]
        source = add_source(conn, "S1", "First source.", "row")
        code = add_code(conn, "Example", "#123456")
    create_project(second, "Second").close()
    key = position_key(str(first), _project_id(first), coder)
    reading, release = threading.Event(), threading.Event()
    lookup = runtime.get_source_id_at_index

    def delayed_lookup(conn, coder_id, index):
        result = lookup(conn, coder_id, index)
        reading.set()
        assert release.wait(10)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("UPDATE project SET name=name WHERE 0")
        return result

    monkeypatch.setattr(runtime, "get_source_id_at_index", delayed_lookup)
    monkeypatch.setenv("ACE_LAUNCHER_TOKEN", "test-position")
    monkeypatch.setenv("ACE_RUNTIME_FILE", str(tmp_path / "runtime.json"))
    with TestClient(create_app()) as client, ThreadPoolExecutor(1) as pool:
        client.get("/launch?token=test-position")
        page = client.get("/code", params={"open": str(first), "legacy_resume": True})
        assert page.status_code == 200
        pending = pool.submit(client.post, "/api/runtime/source-position", json={
            "project_key": key, "source_index": 0, "migrate": True,
        })
        try:
            assert reading.wait(5)
            saved = client.post("/api/code/apply", data={
                "code_id": code, "source_id": source, "current_index": 0,
                "start_offset": 0, "end_offset": 5, "selected_text": "First",
            })
            assert saved.status_code == 200
            switched = client.post("/api/project/open", data={"path": str(second)})
            assert switched.headers["hx-redirect"] == "/import"
        finally:
            release.set()
        assert pending.result(5).json()["source_id"] == source

        # Copy just the main file before any new connection can checkpoint it.
        copy = tmp_path / "standalone.ace"
        shutil.copyfile(first, copy)
        with closing(sqlite3.connect(copy)) as reader:
            assert reader.execute("SELECT selected_text FROM annotation").fetchall() == [("First",)]

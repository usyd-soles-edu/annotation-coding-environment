"""Project work stays ordered without blocking unrelated ASGI requests."""

import shutil
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest
from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db import connection
from ace.models import assignment
from ace.models.codebook import add_code
from ace.models.project import list_coders
from ace.models.source import add_source


def _project(path):
    with closing(connection.create_project(path, path.stem)) as conn:
        coder = list_coders(conn)[0]["id"]
        source = add_source(conn, "One", "A source.", "row")
        assignment.ensure_assignments(conn, coder)
        code = add_code(conn, "Alpha", "#aa3355")
        return coder, source, code


def _queue_during_open(client, monkeypatch, path, next_request, *, by_link=False, on_queued=None):
    """Hold the first open until the next request has reached the worker queue."""
    started, release, queued = threading.Event(), threading.Event(), threading.Event()
    original = connection.open_project
    worker = client.app.state.project_worker
    run = worker.run

    def paused(target):
        started.set()
        assert release.wait(10)
        return original(target)

    async def tracked(*args, **kwargs):
        if started.is_set():
            queued.set()
        return await run(*args, **kwargs)

    monkeypatch.setattr(connection, "open_project", paused)
    monkeypatch.setattr(worker, "run", tracked)
    with ThreadPoolExecutor(3) as pool:
        if by_link:
            switch = pool.submit(client.get, "/code", params={"open": str(path)})
        else:
            switch = pool.submit(client.post, "/api/project/open", data={"path": str(path)})
        try:
            assert started.wait(3)
            pending = pool.submit(next_request)
            assert queued.wait(3)
            if on_queued is not None:
                on_queued()
            progress = pool.submit(client.get, "/api/import/progress")
            assert progress.result(3).json() == {"error": "Import job not found"}
            assert not pending.done()
        finally:
            release.set()
        assert switch.result(5).status_code == 200
        return pending.result(5)


@pytest.mark.parametrize("action", ["edit", "current-page", "overwrite"])
def test_switch_keeps_loop_responsive_and_rejects_stale_requests(tmp_path, monkeypatch, action):
    first, second = tmp_path / "first.ace", tmp_path / "second.ace"
    coder, _, _ = _project(first)
    _project(second)
    with TestClient(create_app()) as client:
        client.app.state.project_path, client.app.state.coder_id = str(first), coder

        def stale_request():
            if action == "current-page":
                return client.get("/code")
            if action == "overwrite":
                return client.post("/api/project/create", data={
                    "path": str(second), "name": "Replacement", "overwrite": True,
                })
            return client.post("/api/code/flag")

        response = _queue_during_open(client, monkeypatch, second, stale_request)
        assert response.status_code == 409
        assert client.app.state.project_path == str(second)
    for path in (first, second):
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("SELECT name FROM project").fetchone() == (path.stem,)
            assert conn.execute("SELECT flagged FROM assignment").fetchone() == (0,)


@pytest.mark.parametrize("action", ["open", "link", "create"])
def test_explicit_project_selection_waits_its_turn(tmp_path, monkeypatch, action):
    first, second = tmp_path / "first.ace", tmp_path / "second.ace"
    _project(first)
    if action != "create":
        _project(second)
    with TestClient(create_app()) as client:
        def select_second():
            if action == "link":
                return client.get("/code", params={"open": str(second)})
            if action == "create":
                return client.post("/api/project/create", data={"path": str(second), "name": "Next"})
            return client.post("/api/project/open", data={"path": str(second)})

        result = _queue_during_open(client, monkeypatch, first, select_second)
        assert result.status_code == 200
        assert client.app.state.project_path == str(second)


@pytest.mark.parametrize("by_link", [False, True])
@pytest.mark.parametrize("replace", [False, True])
def test_queued_edit_requires_the_same_file_on_reopen(tmp_path, monkeypatch, by_link, replace):
    path = tmp_path / "current.ace"
    _project(path)
    with TestClient(create_app()) as client:
        assert client.post("/api/project/open", data={"path": str(path)}).status_code == 200
        if replace:
            # A restored copy has the same path, coder and project IDs.
            replacement = tmp_path / "restored.ace"
            shutil.copyfile(path, replacement)
            replacement.replace(path)
        edit = _queue_during_open(
            client, monkeypatch, path, lambda: client.post("/api/code/flag"), by_link=by_link,
        )
        assert edit.status_code == (409 if replace else 200)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT flagged FROM assignment").fetchone() == (int(not replace),)


def test_reopen_rechecks_queued_edits_after_another_tab_takes_over(tmp_path, monkeypatch):
    path = tmp_path / "current.ace"
    _project(path)
    claim = "/api/runtime/editor-tab/claim"
    with TestClient(create_app()) as client:
        client.post("/api/project/open", data={"path": str(path)})
        assert client.post(claim, data={"tab_id": "tab-a"}).json()["active"]

        def take_over():
            result = client.post(claim, data={"tab_id": "tab-b", "force": True})
            assert result.json()["owner"] == "tab-b"

        edit = _queue_during_open(
            client, monkeypatch, path,
            lambda: client.post("/api/code/flag", headers={"X-Ace-Tab-Id": "tab-a"}),
            on_queued=take_over,
        )
        assert edit.status_code == 409
        assert edit.headers["X-Ace-Tab-Displaced"] == "1"
        assert edit.headers["HX-Reswap"] == "none"
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT flagged FROM assignment").fetchone() == (0,)


@pytest.mark.parametrize("action", ["switch", "reopen", "close"])
def test_delayed_cues_cannot_reopen_a_closed_project(tmp_path, monkeypatch, action):
    first, second = tmp_path / "first.ace", tmp_path / "second.ace"
    coder, _, _ = _project(first)
    _project(second)
    started, release = threading.Event(), threading.Event()
    with TestClient(create_app()) as client, ThreadPoolExecutor(1) as pool:
        state = client.app.state
        state.project_path, state.coder_id = str(first), coder
        cache = state.coding_context_cache
        lookup = cache.get_code_cues

        def delayed(*args, **kwargs):
            started.set()
            assert release.wait(10)
            return lookup(*args, **kwargs)

        # Pause before the detached job starts, as if it were queued behind
        # another lookup. Closing must invalidate even a job that has not run.
        monkeypatch.setattr(cache, "get_code_cues", delayed)
        pending = pool.submit(client.post, "/api/code-cues", json={"text": "Alpha"})
        try:
            assert started.wait(5)
            if action == "close":
                cache.close()
            else:
                target = second if action == "switch" else first
                response = client.post("/api/project/open", data={"path": str(target)})
                assert response.status_code == 200
        finally:
            release.set()
        response = pending.result(timeout=5)
        assert response.status_code == 200
        assert response.json()["cues"] == []

        # Another runtime's last write must reach the standalone .ace file
        # even while our runtime is still alive.
        with closing(sqlite3.connect(first)) as writer:
            writer.execute("UPDATE project SET name='Later edit'")
            writer.commit()
        copy = tmp_path / "copy.ace"
        shutil.copyfile(first, copy)
        with closing(sqlite3.connect(copy)) as reader:
            assert reader.execute("SELECT name FROM project").fetchone() == ("Later edit",)
        assert cache._cue_observer is None
        if action != "close":
            assert client.post("/api/code-cues", json={"text": "Alpha"}).json()["cues"]


def test_failed_write_rolls_back_before_reusing_connection(tmp_path, monkeypatch):
    path = tmp_path / "retry.ace"
    coder, _, _ = _project(path)
    original = assignment.set_flagged
    connections = []

    def edit(conn, *args):
        connections.append(conn)
        if len(connections) == 1:
            conn.execute("UPDATE assignment SET flagged=1")
            raise RuntimeError("simulated interruption")
        return original(conn, *args)

    monkeypatch.setattr(assignment, "set_flagged", edit)
    with TestClient(create_app(), raise_server_exceptions=False) as client:
        client.app.state.project_path, client.app.state.coder_id = str(path), coder
        assert client.post("/api/code/flag").status_code == 500
        assert client.post("/api/code/flag").headers["X-ACE-Flagged"] == "1"
        assert connections[0] is connections[1]
    assert client.app.state.project_worker._conn is None
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT flagged FROM assignment").fetchone() == (1,)


@pytest.mark.parametrize("kind", ["note", "flag", "annotation"])
def test_navigation_reuses_unaffected_summaries(tmp_path, monkeypatch, kind):
    from ace.routes import pages

    path = tmp_path / "summary.ace"
    coder, source, code = _project(path)
    with TestClient(create_app()) as client:
        client.app.state.project_path, client.app.state.coder_id = str(path), coder

        def navigate():
            return client.post("/api/navigation", data={"from_index": 0, "to_index": 0},
                               headers={"HX-Request": "true"})

        assert navigate().status_code == 200
        if kind == "note":
            response = client.put(f"/api/source-note/{source}", data={"note_text": "Review"})
        elif kind == "flag":
            response = client.post("/api/code/flag")
        else:
            response = client.post("/api/code/apply", data={
                "code_id": code, "source_id": source, "start_offset": 0, "end_offset": 1,
                "selected_text": "A", "current_index": 0,
            })
        assert response.status_code == 200

        def unexpected(*args):
            pytest.fail("Navigation queried an unchanged part of the project")

        for query, affected in (
            ("list_codes_with_tree", "codes"), ("get_assignments_for_coder", "flag"),
            ("source_ids_with_notes", "note"), ("get_annotation_counts_by_code", "annotation"),
            ("get_annotation_counts_by_source", "annotation"),
        ):
            if affected != kind:
                monkeypatch.setattr(pages, query, unexpected)
        updated = navigate()
        assert updated.status_code == 200
        assert {"note": '"note": true', "flag": '"flagged": true',
                "annotation": '"count": 1'}[kind] in updated.text

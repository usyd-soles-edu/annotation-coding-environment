"""Project creation must never clean up a different creator's file."""

import sqlite3
import threading
from pathlib import Path

import pytest

from ace.db.connection import create_project, open_project


def test_concurrent_creation_preserves_the_successful_project(tmp_path, monkeypatch):
    path = tmp_path / "shared.ace"
    checked = threading.Barrier(2)
    first_done = threading.Event()
    original_exists = Path.exists
    original_connect = sqlite3.connect
    outcomes = {}

    def synchronised_exists(candidate):
        exists = original_exists(candidate)
        if candidate == path and threading.current_thread().name in {"first", "second"}:
            checked.wait(timeout=5)
        return exists

    def ordered_connect(*args, **kwargs):
        if threading.current_thread().name == "second":
            assert first_done.wait(timeout=5)
        return original_connect(*args, **kwargs)

    def create(name):
        try:
            conn = create_project(path, name)
            conn.close()
            outcomes[name] = "created"
        except Exception as exc:
            outcomes[name] = type(exc)
        finally:
            if name == "first":
                first_done.set()

    # On the old implementation both creators pass exists() before either
    # connects. An exclusive reservation needs no such preliminary check.
    monkeypatch.setattr(Path, "exists", synchronised_exists)
    monkeypatch.setattr("ace.db.connection.sqlite3.connect", ordered_connect)
    workers = [threading.Thread(target=create, args=(name,), name=name)
               for name in ("first", "second")]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)
    assert all(not worker.is_alive() for worker in workers)
    winners = [name for name, outcome in outcomes.items() if outcome == "created"]
    assert len(winners) == 1, outcomes
    assert list(outcomes.values()).count(FileExistsError) == 1, outcomes
    conn = open_project(path)
    try:
        assert conn.execute("SELECT name FROM project").fetchone()[0] == winners[0]
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()


def test_failed_creation_does_not_remove_a_replacement_file(tmp_path, monkeypatch):
    path = tmp_path / "replaced.ace"
    replacement = b"another creator's file"

    def fail_after_replacement(_conn):
        path.rename(tmp_path / "original.ace")
        path.write_bytes(replacement)
        raise sqlite3.OperationalError("creation interrupted")

    monkeypatch.setattr("ace.db.connection.create_schema", fail_after_replacement)
    with pytest.raises(sqlite3.OperationalError, match="creation interrupted"):
        create_project(path, "Original")
    assert path.read_bytes() == replacement


def test_connection_failure_cleans_the_reserved_file(tmp_path, monkeypatch):
    path = tmp_path / "failed.ace"

    def fail_connect(*args, **kwargs):
        raise sqlite3.OperationalError("connection unavailable")

    monkeypatch.setattr("ace.db.connection.sqlite3.connect", fail_connect)
    with pytest.raises(sqlite3.OperationalError, match="connection unavailable"):
        create_project(path, "Failed")
    assert not path.exists()


def test_cleanup_cannot_delete_a_retrying_creators_sidecars(tmp_path, monkeypatch):
    from ace.db.schema import create_schema

    path = tmp_path / "retry.ace"
    original_unlink = Path.unlink
    retry_connections = []
    attempts = 0

    def fail_first_schema(conn):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise sqlite3.OperationalError("first attempt failed")
        create_schema(conn)

    def retry_when_name_is_released(candidate, *args, **kwargs):
        result = original_unlink(candidate, *args, **kwargs)
        if candidate == path and not retry_connections:
            retry_connections.append(create_project(path, "Retry"))
        return result

    monkeypatch.setattr("ace.db.connection.create_schema", fail_first_schema)
    monkeypatch.setattr(Path, "unlink", retry_when_name_is_released)
    try:
        with pytest.raises(sqlite3.OperationalError, match="first attempt failed"):
            create_project(path, "First")
        assert len(retry_connections) == 1
        assert path.with_name(f"{path.name}-wal").exists()
        assert path.with_name(f"{path.name}-shm").exists()
        assert retry_connections[0].execute("SELECT name FROM project").fetchone()[0] == "Retry"
    finally:
        for conn in retry_connections:
            conn.close()

"""Tests for project create/open API routes."""

import os
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db.connection import create_project, open_project
from ace.db.schema import SCHEMA_VERSION
from ace.models.project import list_coders
from ace.models.source import add_source


@pytest.fixture()
def app():
    return create_app()


@pytest.fixture()
def client(app):
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


@pytest.fixture()
def tmp_project(tmp_path):
    """Create a valid .ace project file, close the connection, return the path."""
    db_path = tmp_path / "existing.ace"
    conn = create_project(str(db_path), "Existing")
    conn.close()
    return db_path


def _replacement_temp_files(project_path: Path) -> list[Path]:
    return list(project_path.parent.glob(f".{project_path.name}.*.tmp*"))


def _replacement_sidecar_backups(project_path: Path) -> list[Path]:
    return list(project_path.parent.glob(f".{project_path.name}-*.bak"))


def _seed_project_state(app, project_path: Path, upload_path: Path) -> None:
    app.state.project_path = str(project_path)
    app.state.undo_managers[str(project_path)] = object()
    app.state.last_import_source_ids = ["old-source"]
    app.state.import_tmp_path = str(upload_path)
    app.state.import_tmp_cleanup = True
    app.state.import_source_name = "old.csv"


# ── Create ──────────────────────────────────────────────────────────────


def test_landing_project_actions_are_keyboard_named(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert '<a id="new-project-link"' in resp.text
    assert 'href="/new-project"' in resp.text
    assert "<button" in resp.text and "Open project" in resp.text
    assert 'id="open-existing-btn"' in resp.text
    assert 'id="open-existing-btn" class="ace-home-action"' in resp.text
    assert 'type="button" aria-keyshortcuts="o"' in resp.text
    assert 'id="open-existing-btn"' in resp.text and "disabled" not in resp.text.split('id="open-existing-btn"', 1)[1].split(">", 1)[0]
    assert '<span class="ace-home-action-label">Open project</span>' in resp.text
    assert 'id="new-project-link" class="ace-home-action"' in resp.text
    assert 'aria-keyshortcuts="n"' in resp.text
    assert '<span class="ace-home-action-label">New project</span>' in resp.text
    assert 'id="resume-link"' in resp.text
    assert "ace-home-section--resume" in resp.text
    assert "Quick resume" in resp.text
    assert 'id="tools-title" class="ace-home-section-title">Tools</h2>' in resp.text
    assert 'aria-keyshortcuts="a"' in resp.text
    assert 'href="https://usyd-soles-edu.github.io/annotation-coding-environment/"' in resp.text
    assert 'target="_blank"' in resp.text
    assert 'rel="noopener noreferrer"' in resp.text
    assert 'aria-label="User guide, opens in a new tab"' in resp.text
    assert '<span class="ace-home-tool-label">User guide</span>' in resp.text
    assert '<kbd class="ace-home-kbd" aria-hidden="true">n</kbd>' in resp.text
    assert '<kbd class="ace-home-kbd" aria-hidden="true">o</kbd>' in resp.text
    assert '<kbd class="ace-home-kbd" aria-hidden="true">a</kbd>' in resp.text
    assert 'class="ace-home-version"' in resp.text
    assert 'id="ace-home-message"' in resp.text
    assert 'id="new-project-form"' not in resp.text
    assert "Cloud-synced folders" not in resp.text


def test_landing_omits_removed_helper_copy(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert "Create a project, import source text, then mark passages with codes." not in resp.text
    assert "New to ACE? Choose New project and import your source text." not in resp.text
    assert "Compare coding in two or more coded .ace projects." not in resp.text


def test_pick_save_appends_ace_extension(client, monkeypatch):
    import subprocess
    from ace.routes import api_project_import

    monkeypatch.setattr(api_project_import.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        api_project_import,
        "_run_osascript",
        lambda _script: subprocess.CompletedProcess(
            args=["osascript"], returncode=0, stdout="/tmp/My Study\n", stderr=""
        ),
    )
    resp = client.post("/api/native/pick-save")
    assert resp.status_code == 200
    assert resp.json() == {"path": "/tmp/My Study.ace", "confirmed_overwrite": False}


def test_pick_save_exact_ace_marks_confirmed_overwrite(client, monkeypatch):
    import subprocess
    from ace.routes import api_project_import

    monkeypatch.setattr(api_project_import.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        api_project_import,
        "_run_osascript",
        lambda _script: subprocess.CompletedProcess(
            args=["osascript"], returncode=0, stdout="/tmp/My Study.ace\n", stderr=""
        ),
    )
    resp = client.post("/api/native/pick-save")
    assert resp.status_code == 200
    assert resp.json() == {"path": "/tmp/My Study.ace", "confirmed_overwrite": True}

    monkeypatch.setattr(
        api_project_import,
        "_run_osascript",
        lambda _script: subprocess.CompletedProcess(
            args=["osascript"], returncode=0, stdout="/tmp/My Study.ACE\n", stderr=""
        ),
    )
    resp = client.post("/api/native/pick-save")
    assert resp.status_code == 200
    assert resp.json() == {"path": "/tmp/My Study.ace", "confirmed_overwrite": False}


def test_pick_save_cancel_returns_empty_path(client, monkeypatch):
    import subprocess
    from ace.routes import api_project_import

    monkeypatch.setattr(api_project_import.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(
        api_project_import,
        "_run_osascript",
        lambda _script: subprocess.CompletedProcess(
            args=["osascript"], returncode=1, stdout="", stderr="User canceled. (-128)"
        ),
    )
    resp = client.post("/api/native/pick-save")
    assert resp.status_code == 200
    assert resp.json() == {"path": "", "confirmed_overwrite": False}


def test_new_project_page_is_minimal_and_keyboard_named(client):
    resp = client.get("/new-project")
    assert resp.status_code == 200
    assert '<main class="ace-task-page ace-task-page--narrow">' in resp.text
    assert 'href="/" class="ace-back" aria-keyshortcuts="Escape"' in resp.text
    assert '<h1 id="new-project-title" class="ace-task-title">New project</h1>' in resp.text
    assert 'id="new-project-form"' in resp.text
    assert 'id="new-project-input"' in resp.text
    assert 'id="choose-project-folder-btn"' in resp.text
    assert 'id="create-project-btn"' in resp.text
    assert 'id="ace-task-message"' in resp.text
    assert "Annotation Coding Environment" not in resp.text.split('<main class="ace-task-page', 1)[1]


def test_agreement_page_has_task_landmarks_and_progress_state(client):
    resp = client.get("/agreement")
    assert resp.status_code == 200
    assert '<main class="ace-agreement-page">' in resp.text
    assert 'id="ace-agreement-title" class="ace-agreement-title" tabindex="-1"' in resp.text
    assert "data-agreement-pick-start" in resp.text
    assert 'id="ace-agreement-progress-fill"' in resp.text
    assert 'role="progressbar"' in resp.text
    assert 'aria-valuemin="0"' in resp.text
    assert 'aria-valuemax="100"' in resp.text
    assert 'aria-valuenow="0"' in resp.text


def test_create_project(client, tmp_path):
    """POST /api/project/create creates .ace file and redirects."""
    path = str(tmp_path / "new.ace")
    resp = client.post("/api/project/create", data={"name": "Test", "path": path})
    assert Path(path).exists()
    assert "hx-redirect" in resp.headers or "HX-Redirect" in resp.headers


def test_create_project_accepts_file_uri(client, tmp_path):
    """Desktop file pickers may return file:// URIs."""
    path = tmp_path / "native folder" / "new.ace"
    path.parent.mkdir()

    resp = client.post(
        "/api/project/create",
        data={"name": "Test", "path": path.as_uri()},
    )

    assert path.exists()
    assert "hx-redirect" in resp.headers or "HX-Redirect" in resp.headers


def test_create_project_rejects_path_segments_in_name(client, tmp_path):
    """Project names must not be able to escape the chosen folder."""
    selected_folder = tmp_path / "selected"
    selected_folder.mkdir()
    outside = tmp_path / "evil.ace"

    resp = client.post(
        "/api/project/create",
        data={"name": "../evil", "path": str(selected_folder / "../evil.ace")},
    )

    assert resp.status_code == 200
    assert not outside.exists()
    assert "Use a project name without" in resp.text
    assert "unable to open database file" not in resp.text


def test_create_project_rejects_reserved_filename_chars(client, tmp_path):
    path = tmp_path / "bad:name.ace"

    resp = client.post(
        "/api/project/create",
        data={"name": "bad:name", "path": str(path)},
    )

    assert resp.status_code == 200
    assert not path.exists()
    assert "Use a project name without" in resp.text
    assert "embedded null byte" not in resp.text


def test_create_project_overwrite_dialog(client, tmp_project):
    """Existing file shows overwrite dialog."""
    resp = client.post(
        "/api/project/create", data={"name": "Test", "path": str(tmp_project)}
    )
    assert "overwrite" in resp.text.lower() or "already exists" in resp.text.lower()


def test_create_project_existing_returns_overwrite_dialog(client, tmp_project):
    resp = client.post(
        "/api/project/create",
        data={"name": "Existing", "path": str(tmp_project)},
    )
    assert resp.status_code == 200
    assert 'id="project-overwrite-dialog"' in resp.text
    assert "<dialog" in resp.text
    assert 'aria-modal="true"' in resp.text
    assert "A project already exists here" in resp.text
    assert "Overwrite project" in resp.text
    assert str(tmp_project.name) in resp.text
    assert 'name="overwrite"' in resp.text
    assert 'value="true"' in resp.text
    assert "project-overwrite-panel" not in resp.text


def test_create_project_overwrite_confirmed(client, app, tmp_project, tmp_path):
    """Overwrite=true atomically replaces the project and clears stale state."""
    upload_path = tmp_path / "old-upload.csv"
    upload_path.write_text("old", encoding="utf-8")
    wal_path = tmp_project.with_name(f"{tmp_project.name}-wal")
    shm_path = tmp_project.with_name(f"{tmp_project.name}-shm")
    wal_path.write_bytes(b"stale wal")
    shm_path.write_bytes(b"stale shm")
    _seed_project_state(app, tmp_project, upload_path)

    resp = client.post(
        "/api/project/create",
        data={"name": "Test", "path": str(tmp_project), "overwrite": "true"},
    )

    assert tmp_project.exists()
    assert "hx-redirect" in resp.headers or "HX-Redirect" in resp.headers
    conn = open_project(tmp_project)
    assert conn.execute("SELECT name FROM project").fetchone()["name"] == "Test"
    conn.close()
    assert str(tmp_project) not in app.state.undo_managers
    assert app.state.last_import_source_ids is None
    assert app.state.import_tmp_path is None
    assert app.state.import_tmp_cleanup is True
    assert app.state.import_source_name is None
    assert not upload_path.exists()
    assert _replacement_temp_files(tmp_project) == []
    assert not wal_path.exists()
    assert not shm_path.exists()
    assert _replacement_sidecar_backups(tmp_project) == []


def test_overwrite_closes_navigation_observer_before_replacing_project(
    client, app, tmp_project, monkeypatch
):
    conn = open_project(tmp_project)
    coder_id = list_coders(conn)[0]["id"]
    add_source(conn, "S1", "One source.", "row")
    conn.close()
    app.state.project_path = str(tmp_project)
    app.state.coder_id = coder_id
    navigation = client.post(
        "/api/navigation",
        data={"from_index": 0, "to_index": 0},
        headers={"HX-Request": "true"},
    )
    assert navigation.status_code == 200
    assert app.state.coding_context_cache._observer is not None

    from ace.routes import api_project_import

    real_quarantine = api_project_import._quarantine_sqlite_sidecars

    def checked_quarantine(path):
        assert app.state.coding_context_cache._observer is None
        return real_quarantine(path)

    monkeypatch.setattr(
        "ace.routes.api_project_import._quarantine_sqlite_sidecars",
        checked_quarantine,
    )
    real_replace = os.replace

    def checked_replace(source, target):
        if Path(target) == tmp_project:
            assert app.state.coding_context_cache._observer is None
        real_replace(source, target)

    monkeypatch.setattr("ace.routes.api_project_import.os.replace", checked_replace)
    replacement = client.post(
        "/api/project/create",
        data={"name": "Replacement", "path": str(tmp_project), "overwrite": "true"},
    )
    assert replacement.status_code == 200
    assert app.state.coding_context_cache._observer is None


def test_create_project_overwrite_preserves_original_when_creation_fails(
    client, app, tmp_project, tmp_path, monkeypatch
):
    original = tmp_project.read_bytes()
    upload_path = tmp_path / "old-upload.csv"
    upload_path.write_text("old", encoding="utf-8")
    _seed_project_state(app, tmp_project, upload_path)

    def fail_create(*_args, **_kwargs):
        raise OSError("simulated disk failure")

    monkeypatch.setattr("ace.db.connection.create_project", fail_create)

    resp = client.post(
        "/api/project/create",
        data={"name": "Test", "path": str(tmp_project), "overwrite": "true"},
    )

    assert "Could not create that project" in resp.text
    assert tmp_project.read_bytes() == original
    assert _replacement_temp_files(tmp_project) == []
    assert str(tmp_project) in app.state.undo_managers
    assert app.state.last_import_source_ids == ["old-source"]
    assert app.state.import_tmp_path == str(upload_path)
    assert upload_path.exists()


def test_create_project_overwrite_cleans_partial_replacement_on_failure(
    client, tmp_project, monkeypatch
):
    original = tmp_project.read_bytes()

    def create_then_fail(path, name, description=None, coder_name="default"):
        conn = create_project(path, name, description, coder_name)
        conn.close()
        raise OSError("simulated post-create failure")

    monkeypatch.setattr("ace.db.connection.create_project", create_then_fail)

    resp = client.post(
        "/api/project/create",
        data={"name": "Test", "path": str(tmp_project), "overwrite": "true"},
    )

    assert "Could not create that project" in resp.text
    assert tmp_project.read_bytes() == original
    assert _replacement_temp_files(tmp_project) == []


def test_create_project_overwrite_preserves_original_when_replace_fails(
    client, tmp_project, monkeypatch
):
    original = tmp_project.read_bytes()
    wal_path = tmp_project.with_name(f"{tmp_project.name}-wal")
    shm_path = tmp_project.with_name(f"{tmp_project.name}-shm")
    wal_path.write_bytes(b"original wal")
    shm_path.write_bytes(b"original shm")
    real_replace = os.replace

    def fail_replace(source, target):
        if Path(target) == tmp_project:
            raise OSError("simulated replace failure")
        real_replace(source, target)

    monkeypatch.setattr("ace.routes.api_project_import.os.replace", fail_replace)

    resp = client.post(
        "/api/project/create",
        data={"name": "Test", "path": str(tmp_project), "overwrite": "true"},
    )

    assert "Could not create that project" in resp.text
    assert tmp_project.read_bytes() == original
    assert wal_path.read_bytes() == b"original wal"
    assert shm_path.read_bytes() == b"original shm"
    assert _replacement_temp_files(tmp_project) == []
    assert _replacement_sidecar_backups(tmp_project) == []


# ── Open ────────────────────────────────────────────────────────────────


def test_open_project(client, tmp_project):
    """POST /api/project/open sets state and redirects."""
    resp = client.post("/api/project/open", data={"path": str(tmp_project)})
    assert "hx-redirect" in resp.headers or "HX-Redirect" in resp.headers


def test_open_project_accepts_file_uri(client, tmp_project):
    """Desktop file pickers may return file:// URIs for existing projects."""
    resp = client.post("/api/project/open", data={"path": tmp_project.as_uri()})
    assert "hx-redirect" in resp.headers or "HX-Redirect" in resp.headers


def test_open_project_redirects_to_import(client, tmp_project):
    """Project with no sources redirects to /import."""
    resp = client.post("/api/project/open", data={"path": str(tmp_project)})
    redirect = resp.headers.get("HX-Redirect") or resp.headers.get("hx-redirect")
    assert redirect == "/import"


def test_open_invalid_file(client, tmp_path):
    """Non-.ace file returns error toast, not 500."""
    bad = tmp_path / "bad.ace"
    bad.write_text("not a database")
    resp = client.post("/api/project/open", data={"path": str(bad)})
    assert resp.status_code == 200  # toast error, not 500
    assert "Could not open that project" in resp.text
    assert "file is not a database" not in resp.text


def test_open_newer_project_tells_user_to_update(client, tmp_project):
    conn = sqlite3.connect(str(tmp_project))
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.commit()
    conn.close()

    resp = client.post("/api/project/open", data={"path": str(tmp_project)})

    assert resp.status_code == 200
    assert "newer version of ACE" in resp.text
    assert "Update ACE" in resp.text


def test_create_project_with_coder_name(client, tmp_path):
    """POST /api/project/create stores the provided coder name."""
    path = str(tmp_path / "named.ace")
    resp = client.post(
        "/api/project/create",
        data={"name": "Test", "path": path, "coder_name": "Alice"},
    )
    assert Path(path).exists()
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    coder = conn.execute("SELECT name FROM coder LIMIT 1").fetchone()
    conn.close()
    assert coder["name"] == "Alice"


def test_open_missing_file(client, tmp_path):
    """Missing file returns error toast."""
    resp = client.post(
        "/api/project/open", data={"path": str(tmp_path / "gone.ace")}
    )
    assert resp.status_code == 200
    assert "Could not open that project" in resp.text
    assert "not found" not in resp.text.lower()

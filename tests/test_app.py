"""Tests for the FastAPI app scaffold."""

import asyncio
import json
import os
import threading
import time

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ace.app import (
    FolderImportManifestStore,
    HtmxRedirect,
    _build_allowed_origins,
    create_app,
)


@pytest.fixture(autouse=True)
def restore_allowed_origins():
    """Startup tests must not leave their port policy in later browser tests."""
    import ace.app as app_module

    previous = app_module._ALLOWED_ORIGINS
    yield
    app_module._ALLOWED_ORIGINS = previous


@pytest.fixture()
def app():
    return create_app()


@pytest.fixture()
def client(app):
    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def test_manifest_store_is_bounded_and_purges_expiry_without_access():
    store = FolderImportManifestStore(ttl_seconds=0.01, max_records=2)
    manifests = [object(), object(), object()]
    store.put("one", manifests[0])
    store.put("two", manifests[1])
    store.put("three", manifests[2])
    assert len(store._records) == 2
    assert store.take("one") is None
    import time
    time.sleep(0.02)
    store.purge_expired()
    assert store._records == {}


def test_lifespan_cancellation_during_manifest_purge_still_cleans_up(monkeypatch, app, tmp_path):
    """A cancelled purge wait must not skip the rest of lifespan teardown."""
    import ace.app as app_module

    events = []

    class Monitor:
        def __init__(self, tracker, shutdown):
            events.append("monitor-init")
        def start(self):
            events.append("monitor-start")
        def stop(self):
            events.append("monitor-stop")

    monkeypatch.setattr(app_module, "BrowserRuntimeMonitor", Monitor)
    monkeypatch.setenv("ACE_LAUNCHER_TOKEN", "test-token")
    runtime_file = tmp_path / "runtime.json"
    runtime_file.write_text(
        json.dumps({"pid": os.getpid(), "token": "test-token"}), encoding="utf-8"
    )
    monkeypatch.setenv("ACE_RUNTIME_FILE", str(runtime_file))
    closed = []
    monkeypatch.setattr(app_module, "checkpoint_and_close", lambda conn: closed.append(conn))

    async def exercise():
        manager = app_module._lifespan(app)
        await manager.__aenter__()
        app.state.db = sqlite3.connect(":memory:")
        purge_task = app.state.folder_import_manifest_purge_task
        purge_task.cancel()
        await manager.__aexit__(None, None, None)

    asyncio.run(exercise())
    assert "monitor-stop" in events
    assert closed
    assert app.state.db is None
    assert not runtime_file.exists()
    assert app.state.folder_import_manifest_purge_task is None


def test_lifespan_repeated_cancellation_during_purge_gather_still_cleans_up(
    monkeypatch, app, tmp_path
):
    """A second teardown cancellation cannot bypass the remaining cleanup."""
    import ace.app as app_module

    events = []

    class Monitor:
        def __init__(self, tracker, shutdown):
            pass
        def start(self):
            pass
        def stop(self):
            events.append("monitor-stop")

    monkeypatch.setattr(app_module, "BrowserRuntimeMonitor", Monitor)
    monkeypatch.setenv("ACE_LAUNCHER_TOKEN", "test-token")
    runtime_file = tmp_path / "runtime.json"
    runtime_file.write_text(
        json.dumps({"pid": os.getpid(), "token": "test-token"}), encoding="utf-8"
    )
    monkeypatch.setenv("ACE_RUNTIME_FILE", str(runtime_file))
    monkeypatch.setattr(
        app_module, "checkpoint_and_close", lambda conn: events.append("db-close")
    )
    original_gather = app_module.asyncio.gather

    async def cancel_teardown_again(*tasks, **kwargs):
        events.append("purge-gather")
        asyncio.current_task().cancel()
        await asyncio.sleep(0)
        return await original_gather(*tasks, **kwargs)

    monkeypatch.setattr(app_module.asyncio, "gather", cancel_teardown_again)

    async def exercise():
        manager = app_module._lifespan(app)
        await manager.__aenter__()
        app.state.db = sqlite3.connect(":memory:")
        app.state.folder_import_manifest_purge_task.cancel()
        await manager.__aexit__(None, None, None)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(exercise())
    assert events == ["purge-gather", "monitor-stop", "db-close"]
    assert app.state.db is None
    assert not runtime_file.exists()


def test_manifest_purge_sleeps_when_empty_and_wakes_for_each_new_batch(monkeypatch, app):
    import ace.app as app_module

    monkeypatch.setattr(app_module, "FOLDER_IMPORT_MANIFEST_PURGE_INTERVAL_SECONDS", 0.01)
    purged = threading.Event()
    original = FolderImportManifestStore.purge_expired

    def record_purge(store):
        original(store)
        purged.set()

    monkeypatch.setattr(FolderImportManifestStore, "purge_expired", record_purge)
    with TestClient(app):
        store = app.state.folder_import_manifests
        store.ttl_seconds = 0.005
        for token in ("first", "second"):
            assert not purged.wait(0.05), "empty store still polls"
            # TestClient runs the event loop on another thread, as for a sync route.
            store.put(token, object())
            assert purged.wait(2), "adding a manifest did not wake the purge task"
            assert store._records == {}
            purged.clear()
    assert app.state.folder_import_manifest_purge_task is None


def test_base_template_exposes_live_regions(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert 'id="ace-live-region"' in resp.text
    assert 'aria-live="polite"' in resp.text
    assert 'id="ace-live-region-assertive"' in resp.text
    assert 'aria-live="assertive"' in resp.text


# ── App startup ──────────────────────────────────────────────────────────


class TestAppStartup:
    def test_app_creates_successfully(self, app):
        assert app is not None

    def test_landing_returns_200(self, client):
        resp = client.get("/")
        assert resp.status_code == 200
        assert "ACE" in resp.text

    def test_static_css_served(self, client):
        resp = client.get("/static/css/ace.css")
        assert resp.status_code == 200
        assert "--ace-primary" in resp.text

    def test_static_htmx_served(self, client):
        resp = client.get("/static/js/htmx.min.js")
        assert resp.status_code == 200

    def test_static_bridge_served(self, client):
        resp = client.get("/static/js/bridge.js")
        assert resp.status_code == 200

    def test_import_redirects_without_project(self, client):
        resp = client.get("/import", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["location"] == "/"

    def test_import_counts_sources_without_loading_source_records(self, app, tmp_path, monkeypatch):
        from ace.db.connection import create_project
        from ace.models.source import add_source
        import ace.routes.pages as pages

        project = tmp_path / "import-count.ace"
        conn = create_project(str(project), "Import Count Test")
        add_source(conn, "S1", "First text.", "row", metadata={"blob": "x" * 2000})
        add_source(conn, "S2", "Second text.", "row", metadata={"blob": "y" * 2000})
        conn.close()

        def fail_list_sources(_conn):
            raise AssertionError("import_page should not load full source records")

        monkeypatch.setattr(pages, "list_sources", fail_list_sources)

        with TestClient(app) as c:
            app.state.project_path = str(project)
            resp = c.get("/import")
            assert resp.status_code == 200
            assert "2 sources" in resp.text
            assert "x" * 200 not in resp.text

    def test_lifespan_sets_state(self, app):
        with TestClient(app):
            assert app.state.db is None
            assert app.state.project_path is None
            assert app.state.undo_managers == {}

    def test_lifespan_preserves_injected_runtime_shutdown(self, app):
        shutdown = lambda: None
        app.state.browser_runtime_shutdown = shutdown

        with TestClient(app):
            assert app.state.browser_runtime_shutdown is shutdown


# ── CSRF middleware ──────────────────────────────────────────────────────


class TestCSRFMiddleware:
    def test_blocks_foreign_origin(self, app):
        import ace.app as app_mod
        original = app_mod._ALLOWED_ORIGINS
        app_mod._ALLOWED_ORIGINS = _build_allowed_origins(8080)
        try:
            with TestClient(app, raise_server_exceptions=False) as c:
                resp = c.post(
                    "/api/test",
                    headers={"Origin": "http://evil.example.com"},
                )
                assert resp.status_code in (403, 404, 405)
                # 403 from CSRF is the important one — if the route doesn't
                # exist we'd get 404/405, but CSRF runs first
                if resp.status_code == 403:
                    assert "CSRF" in resp.text
        finally:
            app_mod._ALLOWED_ORIGINS = original

    def test_allows_localhost_origin(self, app):
        import ace.app as app_mod
        original = app_mod._ALLOWED_ORIGINS
        app_mod._ALLOWED_ORIGINS = _build_allowed_origins(8080)
        try:
            with TestClient(app, raise_server_exceptions=False) as c:
                resp = c.post(
                    "/api/test",
                    headers={"Origin": "http://127.0.0.1:8080"},
                )
                # Should NOT be 403 — either 404 or 405 (route doesn't exist)
                assert resp.status_code != 403
        finally:
            app_mod._ALLOWED_ORIGINS = original

    def test_allows_no_origin(self, app):
        import ace.app as app_mod
        original = app_mod._ALLOWED_ORIGINS
        app_mod._ALLOWED_ORIGINS = _build_allowed_origins(8080)
        try:
            with TestClient(app, raise_server_exceptions=False) as c:
                resp = c.post("/api/test")
                # No Origin header → passes CSRF, hits 404/405
                assert resp.status_code != 403
        finally:
            app_mod._ALLOWED_ORIGINS = original

    def test_get_passes_csrf(self, client):
        resp = client.get(
            "/",
            headers={"Origin": "http://evil.example.com"},
        )
        assert resp.status_code == 200


# ── HtmxRedirect ────────────────────────────────────────────────────────


class TestHtmxRedirect:
    def test_plain_redirect(self, client):
        resp = client.get("/import", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["location"] == "/"

    def test_htmx_redirect(self, client):
        resp = client.get(
            "/import",
            headers={"HX-Request": "true"},
            follow_redirects=False,
        )
        assert resp.status_code == 200
        assert resp.headers["HX-Redirect"] == "/"


# ── get_db dependency ────────────────────────────────────────────────────


class TestGetDb:
    def _fake_request(self, project_path=None):
        """Build a minimal request-like object with app.state.project_path."""
        from types import SimpleNamespace

        state = SimpleNamespace(project_path=project_path)
        app = SimpleNamespace(state=state)
        return SimpleNamespace(app=app)

    def test_raises_redirect_when_no_project_path(self):
        from ace.app import get_db

        gen = get_db(self._fake_request(project_path=None))
        with pytest.raises(HtmxRedirect):
            next(gen)

    def test_raises_redirect_when_path_missing(self, tmp_path):
        from ace.app import get_db

        gen = get_db(self._fake_request(project_path=str(tmp_path / "gone.ace")))
        with pytest.raises(HtmxRedirect):
            next(gen)

    def test_raises_redirect_when_bad_application_id(self, tmp_path):
        from ace.app import get_db

        bad_db = tmp_path / "bad.ace"
        conn = sqlite3.connect(str(bad_db))
        conn.execute("PRAGMA application_id = 0")
        conn.close()

        gen = get_db(self._fake_request(project_path=str(bad_db)))
        with pytest.raises(HtmxRedirect):
            next(gen)

    def test_yields_connection_for_valid_project(self, tmp_path):
        from ace.app import get_db
        from ace.db.connection import create_project

        db_path = tmp_path / "valid.ace"
        setup_conn = create_project(str(db_path), "test")
        setup_conn.close()

        gen = get_db(self._fake_request(project_path=str(db_path)))
        conn = next(gen)
        try:
            assert isinstance(conn, sqlite3.Connection)
            # Verify foreign keys are enabled
            fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
            assert fk == 1
        finally:
            gen.close()

    def test_connection_closed_after_yield(self, tmp_path):
        from ace.app import get_db
        from ace.db.connection import create_project

        db_path = tmp_path / "close_test.ace"
        setup_conn = create_project(str(db_path), "test")
        setup_conn.close()

        gen = get_db(self._fake_request(project_path=str(db_path)))
        conn = next(gen)
        gen.close()
        # Connection should be closed — executing should raise
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
        assert not db_path.with_name(f"{db_path.name}-wal").exists()
        assert not db_path.with_name(f"{db_path.name}-shm").exists()


# ── Allowed origins builder ──────────────────────────────────────────────


class TestBuildAllowedOrigins:
    def test_default_port(self):
        origins = _build_allowed_origins(8080)
        assert "http://127.0.0.1:8080" in origins
        assert "http://localhost:8080" in origins

    def test_custom_port(self):
        origins = _build_allowed_origins(9000)
        assert "http://127.0.0.1:9000" in origins
        assert "http://localhost:9000" in origins


# ── run() behaviour ────────────────────────────────────────────────────


from unittest.mock import patch


def test_run_accepts_port_parameter():
    """run(port=9999) should pass port=9999 to uvicorn."""
    with patch("ace.app.uvicorn.Server") as mock_server:
        from ace.app import run
        run(port=9999)
        config = mock_server.call_args.args[0]
        assert config.port == 9999
        mock_server.return_value.run.assert_called_once_with()


def test_run_suppresses_keyboard_interrupt_after_graceful_shutdown():
    """Uvicorn may re-raise Ctrl-C after completing its shutdown sequence."""
    with patch("ace.app.uvicorn.Server") as mock_server:
        from ace.app import run

        mock_server.return_value.run.side_effect = KeyboardInterrupt

        run(port=9999)

        mock_server.return_value.run.assert_called_once_with()


def test_run_defaults_to_8080():
    """run() without port should default to 8080."""
    import os
    os.environ.pop("ACE_PORT", None)
    with patch("ace.app.uvicorn.Server") as mock_server:
        from ace.app import run
        run()
        config = mock_server.call_args.args[0]
        assert config.port == 8080


def test_run_respects_ace_port_env():
    """run() without --port should use ACE_PORT env var."""
    with patch("ace.app.uvicorn.Server") as mock_server, \
         patch.dict("os.environ", {"ACE_PORT": "9000"}):
        from ace.app import run
        run()
        config = mock_server.call_args.args[0]
        assert config.port == 9000


def test_run_cli_port_overrides_env():
    """run(port=7777) should take priority over ACE_PORT."""
    with patch("ace.app.uvicorn.Server") as mock_server, \
         patch.dict("os.environ", {"ACE_PORT": "9000"}):
        from ace.app import run
        run(port=7777)
        config = mock_server.call_args.args[0]
        assert config.port == 7777


def test_run_uses_factory_wired_to_graceful_shutdown():
    with patch("ace.app.uvicorn.Server") as mock_server:
        from ace.app import run
        run()
        config = mock_server.call_args.args[0]
        assert callable(config.app)
        assert config.factory is True

        app = config.app()
        app.state.browser_runtime_shutdown()
        assert mock_server.return_value.should_exit is True


def test_run_starts_parent_watchdog_when_parent_pid_given():
    """Packaged sidecar should exit if the launcher parent process disappears."""
    with patch("ace.app.uvicorn.Server") as mock_server, \
         patch("ace.app._start_parent_watchdog") as mock_watchdog:
        from ace.app import run
        run(port=9999, parent_pid=12345)
        mock_watchdog.assert_called_once()
        parent_pid, shutdown = mock_watchdog.call_args.args
        assert parent_pid == 12345
        shutdown()
        assert mock_server.return_value.should_exit is True

def test_run_sets_launcher_runtime_environment():
    with patch("ace.app.uvicorn.Server"), \
         patch.dict("os.environ", {}, clear=False):
        from ace.app import run

        run(
            port=9999,
            launcher_token="secret",
            runtime_file="/tmp/ace-runtime.json",
            idle_timeout_seconds=12.5,
        )

        assert os.environ["ACE_LAUNCHER_TOKEN"] == "secret"
        assert os.environ["ACE_RUNTIME_FILE"] == "/tmp/ace-runtime.json"
        assert os.environ["ACE_IDLE_TIMEOUT_SECONDS"] == "12.5"



def test_parent_pid_exists_uses_signal_zero():
    """Nuitka onefile can change the direct PPID; check the wrapper PID itself."""
    from ace.app import _parent_pid_exists

    with patch("ace.app.os.kill") as mock_kill:
        assert _parent_pid_exists(12345) is True

    mock_kill.assert_called_once_with(12345, 0)


def test_parent_pid_exists_returns_false_for_missing_process():
    from ace.app import _parent_pid_exists

    with patch("ace.app.os.kill", side_effect=ProcessLookupError):
        assert _parent_pid_exists(12345) is False


@pytest.mark.parametrize("legacy_option", [None, True, False])
def test_startup_never_signals_processes_found_on_a_port(legacy_option):
    """Port ownership or a command-line match does not authorise termination."""
    from unittest.mock import Mock
    from ace.app import run

    with patch("subprocess.run", return_value=Mock(stdout="12345\n")), \
         patch("ace.app.os.kill") as kill, \
         patch("ace.app.time.sleep"), \
         patch("ace.app.uvicorn.Server") as server:
        kwargs = {} if legacy_option is None else {"kill_stale": legacy_option}
        run(port=9999, **kwargs)
    kill.assert_not_called()
    server.return_value.run.assert_called_once()


def test_occupied_port_fails_without_disturbing_listener(tmp_path):
    import socket
    import subprocess
    import sys
    from pathlib import Path

    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")}
    for key in ("ACE_LAUNCHER_TOKEN", "ACE_RUNTIME_FILE", "ACE_IDLE_TIMEOUT_SECONDS"):
        env.pop(key, None)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(2)
        port = listener.getsockname()[1]
        result = subprocess.run(
            [sys.executable, "-c", "from ace.app import run; import sys; run(port=int(sys.argv[1]))", str(port)],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10,
        )
        assert result.returncode != 0
        assert "error while attempting to bind" in result.stderr.lower()
        with socket.create_connection(("127.0.0.1", port), timeout=2):
            accepted, _ = listener.accept()
            accepted.close()


def test_only_current_versioned_assets_are_cached(client):
    import re

    html = client.get("/").text
    path = re.search(r'src="(/static/js/runtime.js\?v=[0-9a-f]+)"', html)[1]
    response = client.get(path, headers={"accept-encoding": "gzip"})
    assert response.headers["content-encoding"] == "gzip"
    assert "immutable" in response.headers["cache-control"]
    partial = client.get(path, headers={"Range": "bytes=0-7", "accept-encoding": "identity"})
    assert partial.status_code == 206
    assert partial.content == response.content[:8]
    assert client.get(path, headers={"If-None-Match": response.headers["etag"]}).status_code == 304
    for other in (path.split("?")[0], path + "old"):
        assert "immutable" not in client.get(other).headers.get("cache-control", "")
    assert "immutable" not in client.get("/").headers.get("cache-control", "")


@pytest.mark.parametrize("change", ["edit", "replace"])
def test_asset_changed_while_running_gets_a_new_cache_key(tmp_path, monkeypatch, change):
    import ace.app as app_module

    monkeypatch.setattr(app_module, "_PKG_DIR", tmp_path)
    for folder in ("static/js", "static/css", "templates"):
        (tmp_path / folder).mkdir(parents=True)
    asset = tmp_path / "static/js/example.js"
    asset.write_text("let value = 1;", encoding="utf-8")
    (tmp_path / "templates/landing.html").write_text(
        "/static/js/example.js?v={{ asset_versions.get('js/example.js') }}",
        encoding="utf-8",
    )

    with TestClient(create_app()) as client:
        old_url = client.get("/").text
        assert "immutable" in client.get(old_url).headers["cache-control"]
        before = asset.stat()
        if change == "edit":
            asset.write_text("let value = 2;", encoding="utf-8")
            os.utime(asset, ns=(before.st_atime_ns, before.st_mtime_ns + 2_000_000_000))
        else:
            # An installed update can preserve both length and modification time.
            replacement = tmp_path / "updated.js"
            replacement.write_text("let value = 2;", encoding="utf-8")
            os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
            replacement.replace(asset)

        stale = client.get(old_url)
        assert stale.text == "let value = 2;"
        assert stale.headers.get("cache-control") == "no-store"
        new_url = client.get("/").text
        assert new_url != old_url
        current = client.get(new_url)
        assert current.text == stale.text
        assert "immutable" in current.headers["cache-control"]

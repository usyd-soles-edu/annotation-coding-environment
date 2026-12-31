"""FastAPI application factory for ACE."""

import asyncio
import hashlib
import json
import os
import secrets
import signal
import sqlite3
import threading
import time
from collections.abc import AsyncGenerator, Callable, Generator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import uvicorn
from fastapi import Depends, FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles
from jinja2_fragments.fastapi import Jinja2Blocks
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import FileResponse

if TYPE_CHECKING:
    from ace.services.importer import FolderImportManifest

from ace.db.connection import checkpoint_and_close
from ace.db.schema import ACE_APPLICATION_ID
from ace.services.active_tab import ActiveEditorTabLease
from ace.services.browser_runtime import (
    BrowserRuntimeConfig,
    BrowserRuntimeMonitor,
    BrowserSessionTracker,
)
from ace.services.coding_context_cache import CodingContextCache
from ace.services.project_worker import ProjectWorker
from ace.services.shared_recent_project import SharedRecentProjectStore
from ace.services.shared_preferences import SharedPreferencesStore
from ace.services.shared_source_position import SharedSourcePositionStore

_DATA_DIR = Path.home() / ".ace"
_PKG_DIR = Path(__file__).parent


# ---------------------------------------------------------------------------
# HtmxRedirect — raised inside get_db or routes to redirect via HTMX
# ---------------------------------------------------------------------------


class HtmxRedirect(Exception):
    """Raise to redirect the client (works for both HTMX and plain requests)."""

    def __init__(self, url: str) -> None:
        self.url = url


def _htmx_redirect_handler(request: Request, exc: HtmxRedirect) -> Response:
    """Return an HX-Redirect header for HTMX requests, else a 302."""
    if request.headers.get("HX-Request"):
        return Response(
            status_code=200,
            headers={"HX-Redirect": exc.url},
        )
    return Response(
        status_code=302,
        headers={"Location": exc.url},
    )


# ---------------------------------------------------------------------------
# CSRF middleware
# ---------------------------------------------------------------------------

_ALLOWED_ORIGINS: frozenset[str] | None = None


def _build_allowed_origins(port: int) -> frozenset[str]:
    return frozenset(
        f"{scheme}://{host}:{port}"
        for scheme in ("http",)
        for host in ("127.0.0.1", "localhost")
    )


class _CSRFMiddleware:
    """Reject mutating requests whose Origin header doesn't match localhost."""

    _SAFE_METHODS = frozenset(("GET", "HEAD", "OPTIONS", "TRACE"))

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        if request.method not in self._SAFE_METHODS:
            origin = request.headers.get("origin")
            allowed = _ALLOWED_ORIGINS or _build_allowed_origins(
                int(scope.get("server", ("", 8080))[1])
            )
            if origin is not None and origin not in allowed:
                response = Response("CSRF origin rejected", status_code=403)
                await response(scope, receive, send)
                return

        await self.app(scope, receive, send)


class _EditorTabGuardMiddleware:
    """Reject coding/codebook/note writes from displaced browser tabs.

    Only enforced when the request carries ``X-Ace-Tab-Id`` so direct API
    calls and automated route tests continue to work without tab claims.
    """

    _SAFE_METHODS = frozenset(("GET", "HEAD", "OPTIONS", "TRACE"))
    _GUARDED_EXACT = frozenset((
        "/api/codes",
        "/api/undo",
        "/api/redo",
        "/api/navigation",
    ))
    _GUARDED_PREFIXES = (
        "/api/code/",
        "/api/codes/",
        "/api/source-note/",
    )

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        scope["ace.project_generation"] = scope["app"].state.project_worker.generation
        if request.method not in self._SAFE_METHODS:
            path = request.url.path
            guarded = (
                path in self._GUARDED_EXACT
                or any(path.startswith(prefix) for prefix in self._GUARDED_PREFIXES)
            )
            tab_id = request.headers.get("x-ace-tab-id", "").strip()
            if guarded and tab_id:
                scope["ace.guarded_tab"] = tab_id
                app_state = scope["app"].state
                lease = getattr(app_state, "active_editor_tabs", None)
                project_path = getattr(app_state, "project_path", None)
                if (
                    lease is not None
                    and project_path
                    and not lease.is_allowed(project_path, tab_id)
                ):
                    response = Response(
                        content=json.dumps(
                            {"detail": "Editing moved to another tab."}
                        ),
                        status_code=409,
                        media_type="application/json",
                        headers={
                            "HX-Reswap": "none",
                            "X-Ace-Tab-Displaced": "1",
                        },
                    )
                    await response(scope, receive, send)
                    return

        await self.app(scope, receive, send)


# ---------------------------------------------------------------------------
# get_db dependency
# ---------------------------------------------------------------------------


def get_db(request: Request) -> Generator[sqlite3.Connection, None, None]:
    """Borrow the worker connection or open a dedicated one outside the worker.

    Both paths check the application ID and enable foreign keys and WAL mode.

    Raises HtmxRedirect("/") if no project is set, the path doesn't exist,
    or the file is not a valid ACE database.
    """
    project_path: str | None = getattr(request.app.state, "project_path", None)
    if project_path is None:
        raise HtmxRedirect("/")

    path = Path(project_path)
    if not path.exists():
        raise HtmxRedirect("/")

    worker = getattr(request.app.state, "project_worker", None)
    if worker and worker.owns_thread:
        with worker.connection(path) as conn:
            yield conn
        return

    conn = sqlite3.connect(str(path))
    try:
        conn.row_factory = sqlite3.Row
        app_id = conn.execute("PRAGMA application_id").fetchone()[0]
        if app_id != ACE_APPLICATION_ID:
            raise HtmxRedirect("/")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        yield conn
    finally:
        conn.close()


DbDep = Annotated[sqlite3.Connection, Depends(get_db)]


# ---------------------------------------------------------------------------
# Folder-import manifest store
# ---------------------------------------------------------------------------

# Reviewed folder-import manifests are short-lived by design: long enough to
# check a preview, short enough that a stale token can never confirm an old
# batch. Expiry is rechecked on every take.
FOLDER_IMPORT_MANIFEST_TTL_SECONDS = 600.0
FOLDER_IMPORT_MANIFEST_MAX_RECORDS = 256
FOLDER_IMPORT_MANIFEST_PURGE_INTERVAL_SECONDS = 1.0


class FolderImportManifestStore:
    """Process-local store of reviewed folder-import manifests.

    Manifests are addressed by opaque, unguessable tokens and expire
    ``ttl_seconds`` after they are saved. They live only in process memory:
    never in the project database, a session cookie, or an HTTP response.
    Tokens are single-use — ``take`` pops the record — so consumed tokens
    behave exactly like unknown or expired ones and require a new preview.
    """

    def __init__(
        self,
        ttl_seconds: float = FOLDER_IMPORT_MANIFEST_TTL_SECONDS,
        max_records: int = FOLDER_IMPORT_MANIFEST_MAX_RECORDS,
        *,
        on_first_record: Callable[[], None] | None = None,
    ) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_records = max_records
        self._on_first_record = on_first_record
        self._lock = threading.Lock()
        self._records: dict[str, tuple["FolderImportManifest", float]] = {}

    def has_records(self) -> bool:
        with self._lock:
            return bool(self._records)

    def put(self, token: str, manifest: "FolderImportManifest") -> None:
        """Save one manifest under ``token`` with a fresh expiry."""
        with self._lock:
            self._purge_expired()
            if self.max_records <= 0:
                return
            was_empty = not self._records
            while len(self._records) >= self.max_records:
                oldest = min(self._records, key=lambda key: self._records[key][1])
                del self._records[oldest]
            self._records[token] = (manifest, time.monotonic() + self.ttl_seconds)
        if was_empty and self._on_first_record is not None:
            self._on_first_record()

    def peek(self, token: str) -> "FolderImportManifest | None":
        """Return the live manifest for ``token`` without consuming it.

        Like ``take`` it checks expiry, so an expired token returns None.
        Unlike ``take`` it leaves the record in place so ``take`` still works
        for the confirm step after any number of peek calls.
        """
        with self._lock:
            record = self._records.get(token)
            if record is None:
                return None
            manifest, expires_at = record
            if time.monotonic() >= expires_at:
                self._records.pop(token, None)
                return None
            return manifest

    def take(self, token: str) -> "FolderImportManifest | None":
        """Pop the live manifest for ``token``; None when unknown or expired.

        Expiry is checked before the manifest is used, so an expired token
        is indistinguishable from an unknown one: both need a new preview.
        """
        with self._lock:
            record = self._records.pop(token, None)
            if record is None:
                return None
            manifest, expires_at = record
            if time.monotonic() >= expires_at:
                return None
            return manifest

    def clear(self) -> None:
        """Drop every saved manifest (the project changed)."""
        with self._lock:
            self._records.clear()

    def purge_expired(self) -> None:
        """Remove expired records without requiring a token operation."""
        with self._lock:
            self._purge_expired()

    def _purge_expired(self) -> None:
        now = time.monotonic()
        expired = [
            token
            for token, (_, expires_at) in self._records.items()
            if now >= expires_at
        ]
        for token in expired:
            self._records.pop(token, None)


# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------


async def _purge_folder_import_manifests(
    store: FolderImportManifestStore,
    stop: asyncio.Event,
    wake: asyncio.Event,
) -> None:
    while not stop.is_set():
        # Clear before checking under the store lock so a concurrent put
        # either leaves a visible record or wakes the idle worker.
        wake.clear()
        if not store.has_records():
            await wake.wait()
            continue
        try:
            await asyncio.wait_for(
                stop.wait(), timeout=FOLDER_IMPORT_MANIFEST_PURGE_INTERVAL_SECONDS
            )
        except asyncio.TimeoutError:
            store.purge_expired()


def _runtime_config_from_env() -> BrowserRuntimeConfig:
    token = os.environ.get("ACE_LAUNCHER_TOKEN", "")
    runtime_file = os.environ.get("ACE_RUNTIME_FILE")
    idle_timeout = os.environ.get("ACE_IDLE_TIMEOUT_SECONDS")
    return BrowserRuntimeConfig(
        enabled=bool(token),
        token=token,
        runtime_file=Path(runtime_file) if runtime_file else None,
        idle_timeout_seconds=float(idle_timeout) if idle_timeout else 300.0,
    )


def _sigterm_handler(signum, frame):
    raise KeyboardInterrupt


def _install_sigterm_handler() -> None:
    try:
        signal.signal(signal.SIGTERM, _sigterm_handler)
    except ValueError:
        # Signal handlers can only be installed from the main thread. Tests may
        # exercise lifespan from a worker thread; packaged ACE runs on main.
        pass


def _request_process_shutdown() -> None:
    os.kill(os.getpid(), signal.SIGTERM)


async def _remove_runtime_file_for_current_runtime(config: BrowserRuntimeConfig) -> None:
    path = config.runtime_file
    if path is None or not config.enabled or not config.token:
        return
    # A Windows reader can briefly deny sharing or deletion. Re-read on
    # every attempt in case another launch has taken over during the wait.
    for delay in (0.05, 0.1, 0.2, 0.4, 0.8, None):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            # Nuitka's bootstrap and Python child have different PIDs.
            if not isinstance(data, dict) or data.get("token") != config.token:
                return
            path.unlink()
            return
        except (FileNotFoundError, json.JSONDecodeError):
            return
        except OSError as exc:
            if delay is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
            await asyncio.sleep(delay)


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    runtime_shutdown = getattr(
        app.state,
        "browser_runtime_shutdown",
        _request_process_shutdown,
    )
    _DATA_DIR.mkdir(exist_ok=True)
    app.state.db = None
    app.state.project_path = None
    app.state.last_import_source_ids = None
    app.state.last_import_project_path = None
    app.state.last_import_token = None
    app.state.undo_managers = {}
    loop = asyncio.get_running_loop()
    manifest_purge_wake = asyncio.Event()
    app.state.folder_import_manifests = FolderImportManifestStore(
        FOLDER_IMPORT_MANIFEST_TTL_SECONDS,
        on_first_record=lambda: loop.call_soon_threadsafe(manifest_purge_wake.set),
    )
    manifest_purge_stop = asyncio.Event()
    app.state.folder_import_manifest_purge_stop = manifest_purge_stop
    app.state.folder_import_manifest_purge_task = asyncio.create_task(
        _purge_folder_import_manifests(
            app.state.folder_import_manifests, manifest_purge_stop, manifest_purge_wake
        )
    )
    app.state.active_editor_tabs = ActiveEditorTabLease()
    app.state.coding_context_cache = CodingContextCache()
    app.state.project_worker = ProjectWorker()
    app.state.browser_runtime_config = _runtime_config_from_env()
    runtime_file = app.state.browser_runtime_config.runtime_file
    app.state.shared_recent_project_store = (
        SharedRecentProjectStore(runtime_file)
        if app.state.browser_runtime_config.enabled and runtime_file is not None
        else None
    )
    app.state.shared_preferences_store = (
        SharedPreferencesStore(runtime_file)
        if app.state.browser_runtime_config.enabled and runtime_file is not None
        else None
    )
    app.state.shared_source_position_store = (
        SharedSourcePositionStore(runtime_file)
        if app.state.browser_runtime_config.enabled and runtime_file is not None
        else None
    )
    app.state.browser_runtime = None
    app.state.browser_runtime_monitor = None
    app.state.browser_runtime_shutdown = runtime_shutdown
    if app.state.browser_runtime_config.enabled:
        _install_sigterm_handler()
        tracker = BrowserSessionTracker(app.state.browser_runtime_config)
        app.state.browser_runtime = tracker
        monitor = BrowserRuntimeMonitor(
            tracker,
            lambda: app.state.browser_runtime_shutdown(),
        )
        app.state.browser_runtime_monitor = monitor
        monitor.start()
    try:
        yield
    finally:
        try:
            manifest_purge_stop.set()
            manifest_purge_wake.set()
            purge_task = getattr(app.state, "folder_import_manifest_purge_task", None)
            if purge_task is not None:
                # Shield the worker from cancellation of lifespan teardown, then
                # consume a worker cancellation without skipping later cleanup.
                try:
                    await asyncio.shield(purge_task)
                except asyncio.CancelledError:
                    await asyncio.gather(purge_task, return_exceptions=True)
                finally:
                    app.state.folder_import_manifest_purge_task = None
        finally:
            monitor: BrowserRuntimeMonitor | None = getattr(
                app.state,
                "browser_runtime_monitor",
                None,
            )
            if monitor is not None:
                monitor.stop()
                app.state.browser_runtime_monitor = None
            await app.state.project_worker.shutdown()
            app.state.coding_context_cache.close()
            conn: sqlite3.Connection | None = getattr(app.state, "db", None)
            if conn is not None:
                checkpoint_and_close(conn)
                app.state.db = None
            await _remove_runtime_file_for_current_runtime(app.state.browser_runtime_config)


# ---------------------------------------------------------------------------
# Application factory
# ---------------------------------------------------------------------------


def _asset_version(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


class _AssetVersions:
    """Give templates a fresh URL after a live edit or in-place upgrade."""

    def __init__(self, directory: Path) -> None:
        self.files = {
            file.relative_to(directory).as_posix(): file
            for folder in ("css", "js")
            for file in (directory / folder).iterdir()
            if file.suffix in {".css", ".js"}
        }
        self._cache: dict[str, tuple[tuple[int, ...], str]] = {}

    def get(self, name: str, default: str | None = None) -> str | None:
        file = self.files.get(name)
        if file is None:
            return default
        try:
            stat = file.stat()
            stamp = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
            cached = self._cache.get(name)
            if cached and cached[0] == stamp:
                return cached[1]
            version = _asset_version(file.read_bytes())
        except OSError:
            return default
        self._cache[name] = stamp, version
        return version


class _VersionedAssets(StaticFiles):
    """Only mark a response immutable when the bytes match the requested URL."""

    def __init__(self, directory: Path) -> None:
        super().__init__(directory=str(directory))
        self.versions = _AssetVersions(directory)

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        query = scope.get("query_string", b"")
        if (
            not isinstance(response, FileResponse)
            or scope["method"] != "GET"
            or not query.startswith(b"v=")
            or "range" in Request(scope).headers
            or Path(path).as_posix() not in self.versions.files
        ):
            return response

        # FileResponse opens the path later. Hash and serve the same bytes so
        # a replacement between the stat and the read cannot poison the cache.
        data = await asyncio.to_thread(Path(response.path).read_bytes)
        if query == f"v={_asset_version(data)}".encode():
            response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Length"] = str(len(data))
        return Response(data, headers=response.headers)


def create_app() -> FastAPI:
    app = FastAPI(lifespan=_lifespan)

    # Exception handlers
    app.add_exception_handler(HtmxRedirect, _htmx_redirect_handler)

    # Middleware (applied bottom-up: CSRF runs first, then tab guard, then session)
    # Cookies are shared across localhost ports. Each process needs a distinct
    # name as well as a distinct signing key. Use a browser-session cookie.
    app.add_middleware(
        SessionMiddleware,
        secret_key=secrets.token_hex(32),
        session_cookie=f"ace_session_{secrets.token_hex(16)}",
        max_age=None,
    )
    app.add_middleware(_EditorTabGuardMiddleware)
    app.add_middleware(_CSRFMiddleware)

    # Static files
    assets = _VersionedAssets(_PKG_DIR / "static")
    app.mount("/static", GZipMiddleware(assets, minimum_size=1024, compresslevel=3), name="static")

    # Templates
    app.state.templates = Jinja2Blocks(directory=str(_PKG_DIR / "templates"))
    app.state.templates.env.globals["asset_versions"] = assets.versions

    # Routes
    from ace.routes.api import router as api_router
    from ace.routes.pages import router as pages_router
    from ace.routes.runtime import router as runtime_router

    app.include_router(runtime_router)
    app.include_router(pages_router)
    app.include_router(api_router)

    return app


# ---------------------------------------------------------------------------
# Server management
# ---------------------------------------------------------------------------


def _start_parent_watchdog(
    parent_pid: int,
    shutdown: Callable[[], None] = _request_process_shutdown,
) -> None:
    """Terminate the sidecar if its parent launcher process disappears."""
    if parent_pid <= 1:
        return

    def _watch_parent() -> None:
        while True:
            time.sleep(1)
            if not _parent_pid_exists(parent_pid):
                shutdown()
                return

    threading.Thread(target=_watch_parent, daemon=True).start()


def _parent_pid_exists(parent_pid: int) -> bool:
    try:
        os.kill(parent_pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def run(
    port: int | None = None,
    parent_pid: int | None = None,
    *,
    launcher_token: str | None = None,
    runtime_file: str | None = None,
    idle_timeout_seconds: float | None = None,
    kill_stale: bool = True,
) -> None:
    if port is None:
        port = int(os.environ.get("ACE_PORT", "8080"))
    if launcher_token:
        os.environ["ACE_LAUNCHER_TOKEN"] = launcher_token
    if runtime_file:
        os.environ["ACE_RUNTIME_FILE"] = runtime_file
    if idle_timeout_seconds is not None:
        os.environ["ACE_IDLE_TIMEOUT_SECONDS"] = str(idle_timeout_seconds)
    global _ALLOWED_ORIGINS
    _ALLOWED_ORIGINS = _build_allowed_origins(port)
    # Retain the legacy keyword for launcher compatibility. Startup never
    # terminates other processes; uvicorn reports an occupied port normally.
    # Nuitka's onefile bootloader may not forward SIGTERM to the Python
    # process cleanly. Explicitly convert SIGTERM to KeyboardInterrupt so
    # uvicorn runs its graceful shutdown path (close connections, run
    # lifespan shutdown, release the SQLite database).
    _install_sigterm_handler()
    server: uvicorn.Server

    def _request_server_shutdown() -> None:
        server.should_exit = True

    def _app_factory() -> FastAPI:
        app = create_app()
        app.state.browser_runtime_shutdown = _request_server_shutdown
        return app

    config = uvicorn.Config(
        _app_factory,
        factory=True,
        host="127.0.0.1",
        port=port,
        log_level="info",
    )
    server = uvicorn.Server(config)
    if parent_pid is not None:
        _start_parent_watchdog(parent_pid, _request_server_shutdown)
    try:
        server.run()
    except KeyboardInterrupt:
        # Uvicorn can re-raise a captured shutdown signal after its graceful
        # shutdown completes. Ctrl-C and the packaged SIGTERM path are expected.
        pass

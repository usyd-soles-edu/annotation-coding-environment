"""Ordered project work outside the ASGI event loop."""

import asyncio
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context
from functools import partial, wraps
from pathlib import Path

from fastapi import HTTPException

from ace.db.schema import ACE_APPLICATION_ID
from ace.db.uri import existing_database_uri


class ProjectWorker:
    """One owner for project edits, undo history and a reusable SQLite handle."""

    def __init__(self):
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ace-project")
        self._thread = None
        self._conn = None
        self._identity = None
        self.generation = 0

    async def run(self, request, operation, /, *args, selects_project=False, **kwargs):
        # Keep queue order even if a client disconnects during a running commit.
        context = copy_context()
        expected = request.scope.get("ace.project_generation", self.generation)

        def invoke():
            self._thread = threading.get_ident()
            # Explicit opens choose their own destination. Edits, imports and
            # requests for the current page still belong to the original file.
            if not selects_project and expected != self.generation:
                raise HTTPException(409, "The project changed. Reload before trying again.")
            tab = request.scope.get("ace.guarded_tab")
            state = request.app.state
            if tab and state.project_path and not state.active_editor_tabs.is_allowed(
                state.project_path, tab
            ):
                raise HTTPException(409, "Editing moved to another tab.", headers={
                    "HX-Reswap": "none", "X-Ace-Tab-Displaced": "1",
                })
            return context.run(operation, *args, **kwargs)

        return await asyncio.get_running_loop().run_in_executor(self._executor, invoke)

    @property
    def owns_thread(self):
        return self._thread == threading.get_ident()

    def close_connection(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None
            self._identity = None

    async def shutdown(self):
        try:
            await asyncio.get_running_loop().run_in_executor(self._executor, self.close_connection)
        finally:
            self._executor.shutdown(wait=True)

    @contextmanager
    def connection(self, path):
        path = Path(path)
        stat = path.stat()
        identity = (path, stat.st_dev, stat.st_ino)
        if self._identity != identity:
            self.close_connection()
            conn = sqlite3.connect(existing_database_uri(path, readonly=False), uri=True)
            try:
                conn.row_factory = sqlite3.Row
                if conn.execute("PRAGMA application_id").fetchone()[0] != ACE_APPLICATION_ID:
                    from ace.app import HtmxRedirect
                    raise HtmxRedirect("/")
                conn.execute("PRAGMA foreign_keys = ON")
                conn.execute("PRAGMA journal_mode = WAL")
            except BaseException:
                conn.close()
                raise
            self._conn, self._identity = conn, identity
        try:
            yield self._conn
        finally:
            # An early return or failed edit must never leak into the next save.
            if self._conn.in_transaction:
                self._conn.rollback()


def project_operation(operation=None, *, selects_project=None):
    """Decide whether an operation selects a project from FastAPI's parsed arguments."""
    if operation is None:
        return partial(project_operation, selects_project=selects_project)

    @wraps(operation)
    async def dispatch(*args, **kwargs):
        request = kwargs["request"] if "request" in kwargs else args[0]
        selecting = selects_project is not None and selects_project(kwargs)
        return await request.app.state.project_worker.run(
            request, operation, *args, selects_project=selecting, **kwargs,
        )

    return dispatch

"""Private per-user SQLite files shared between launcher sessions."""

import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ace.db.uri import existing_database_uri


class SharedStore:
    """Initialise each file once, keeping connections local to each request."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._ready_file: tuple[int, int] | None = None
        self._setup_lock = threading.Lock()

    def _setup(self, conn: sqlite3.Connection) -> None:
        raise NotImplementedError

    def _ensure_ready(self) -> None:
        with self._setup_lock:
            try:
                stat = self.path.stat()
            except FileNotFoundError:
                self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                try:
                    fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                except FileExistsError:
                    pass
                else:
                    os.close(fd)
                stat = self.path.stat()
            identity = stat.st_dev, stat.st_ino
            if self._ready_file == identity and stat.st_size:
                return
            conn = sqlite3.connect(existing_database_uri(self.path, readonly=False), uri=True, timeout=5)
            try:
                with conn:
                    self._setup(conn)
                self._ready_file = identity
            finally:
                conn.close()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        self._ensure_ready()
        # Avoid creating a replacement with default permissions if the file
        # disappears between initialisation and this operation.
        conn = sqlite3.connect(existing_database_uri(self.path, readonly=False), uri=True, timeout=5)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

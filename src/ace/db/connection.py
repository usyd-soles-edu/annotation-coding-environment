"""Connection manager for ACE project files."""

import logging
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from ace.db.migrations import NewerSchemaVersionError, check_and_migrate
from ace.db.schema import ACE_APPLICATION_ID, SCHEMA_VERSION, create_schema, ensure_lookup_indexes
from ace.models.project import add_coder

_LOG = logging.getLogger(__name__)


def create_project(
    path: str | Path, name: str, description: str | None = None,
    coder_name: str = "default",
) -> sqlite3.Connection:
    """Create a new .ace project file with schema and initial project row.

    Returns an open connection in WAL mode with foreign keys enabled.
    """
    path = Path(path)
    # Reserve the name atomically. A separate exists() check lets two
    # creators open the same database, then one can delete the other's file
    # while cleaning up its failed initialisation.
    with path.open("xb") as reserved:
        file_stat = os.fstat(reserved.fileno())
        file_identity = (file_stat.st_dev, file_stat.st_ino)

    conn = None
    try:
        conn = sqlite3.connect(str(path))
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        create_schema(conn)

        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO project (id, name, description, file_role, created_at, updated_at) "
            "VALUES (?, ?, ?, 'manager', ?, ?)",
            (uuid.uuid4().hex, name, description, now, now),
        )
        conn.commit()

        add_coder(conn, coder_name)
        return conn
    except Exception:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
        try:
            current_stat = path.stat()
            still_owned = (current_stat.st_dev, current_stat.st_ino) == file_identity
        except OSError:
            still_owned = False
        if still_owned:
            for candidate in (
                path.with_name(f"{path.name}-wal"),
                path.with_name(f"{path.name}-shm"),
                # Keep the name reserved until its sidecars are gone, so a
                # retrying creator cannot lose its new WAL to this cleanup.
                path,
            ):
                try:
                    candidate.unlink(missing_ok=True)
                except OSError:
                    pass
        raise


def _maintain_lookup_indexes(conn: sqlite3.Connection) -> None:
    """Allow a current project to open when optional setup cannot take a write lock."""
    try:
        with conn:
            # SQLite does not implicitly begin a transaction for DDL. Keep the
            # index changes and revision triggers together, including on failure.
            conn.execute("BEGIN")
            ensure_lookup_indexes(conn)
    except sqlite3.OperationalError as exc:
        # Extended SQLite result codes share the low byte of the primary code.
        code = getattr(exc, "sqlite_errorcode", 0) & 0xff
        if code not in (sqlite3.SQLITE_READONLY, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        _LOG.debug("Deferring optional project indexes until a writable open: %s", exc)


def open_project(path: str | Path) -> sqlite3.Connection:
    """Open an existing .ace project file.

    Validates the application_id, enables foreign keys, and uses WAL mode.
    Raises ValueError if the file is not a valid ACE project.
    """
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Project file not found: {path}")

    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row

    try:
        app_id = conn.execute("PRAGMA application_id").fetchone()[0]
        if app_id != ACE_APPLICATION_ID:
            raise ValueError(
                f"Not a valid ACE project file (application_id={app_id:#x}, "
                f"expected {ACE_APPLICATION_ID:#x})"
            )

        conn.execute("PRAGMA foreign_keys = ON")
        file_version = conn.execute("PRAGMA user_version").fetchone()[0]
        if file_version > SCHEMA_VERSION:
            raise NewerSchemaVersionError(file_version, SCHEMA_VERSION)
        conn.execute("PRAGMA journal_mode = WAL")
        check_and_migrate(conn)
        _maintain_lookup_indexes(conn)
    except Exception:
        conn.close()
        raise

    return conn


def checkpoint_and_close(conn: sqlite3.Connection) -> None:
    """WAL checkpoint, switch to DELETE journal mode, then close."""
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.close()

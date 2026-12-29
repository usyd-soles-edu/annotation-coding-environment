"""Optional cache revisions maintained in the same transaction as each write."""

import sqlite3

# Separate source text from assignment flags and annotation counts. A restored
# copy can share a counter value with a different edit, so use opaque tokens.
_GROUPS = {
    "metadata": ("project", "coder"),
    "sources": ("source", "source_content"),
    "assignments": ("assignment",),
    "notes": ("source_note",),
    "annotations": ("annotation",),
    "codes": ("codebook_code",),
}
_EVENTS = ("INSERT", "UPDATE", "DELETE")
_TRIGGERS = {
    f"ace_track_{table}_{event.lower()}": (scope, table, event)
    for scope, group in _GROUPS.items() for table in group for event in _EVENTS
}


def _installed(conn):
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND name GLOB 'ace_track_*'"
    )}


def ensure_revisions(conn: sqlite3.Connection, tables: set[str]) -> None:
    """Install once for complete projects. Older builds can still write normally."""
    if not all(table in tables for group in _GROUPS.values() for table in group):
        return
    existing = _installed(conn)
    with conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS ace_cache_revision (
            scope TEXT PRIMARY KEY, token BLOB NOT NULL
        ) WITHOUT ROWID""")
        existing_groups = {row[0] for row in conn.execute("SELECT scope FROM ace_cache_revision")}
        restored = set()
        for name, (scope, table, event) in _TRIGGERS.items():
            # Replace a missing revision, or invalidate the group once when
            # restoring triggers after a period with untracked writes.
            if (name not in existing or scope not in existing_groups) and scope not in restored:
                conn.execute(
                    "INSERT OR REPLACE INTO ace_cache_revision VALUES (?, randomblob(16))",
                    (scope,),
                )
                restored.add(scope)
            if name in existing:
                continue
            conn.execute(f"""CREATE TRIGGER IF NOT EXISTS {name}
                AFTER {event} ON {table} BEGIN
                UPDATE ace_cache_revision SET token=randomblob(16) WHERE scope='{scope}';
                END""")


def revisions(conn: sqlite3.Connection) -> dict[str, bytes] | None:
    """Return None for old or incomplete files, requiring a fresh read."""
    if not _TRIGGERS.keys() <= _installed(conn) or not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ace_cache_revision'"
    ).fetchone():
        return None
    result = dict(conn.execute("SELECT scope, token FROM ace_cache_revision"))
    return result if result.keys() == _GROUPS.keys() else None

"""SQLite URIs for existing files, including Windows network paths."""

from pathlib import Path


def existing_database_uri(path: Path, *, readonly: bool) -> str:
    uri = path.resolve().as_uri()
    # SQLite's default builds reject non-local URI authorities. Keep a Windows
    # UNC server in the path instead, retaining as_uri's percent-encoding.
    if uri.startswith("file://") and not uri.startswith("file:///"):
        uri = "file:////" + uri[len("file://"):]
    return uri + ("?mode=ro" if readonly else "?mode=rw")

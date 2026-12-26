"""Import sources from CSV/Excel files and text file folders."""

import csv
import hashlib
import os
import random
import sqlite3
import stat
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import date, time, timedelta
from pathlib import Path
from types import MappingProxyType

from ace.models.assignment import _ensure_assignments_no_commit
from ace.models.source import _add_source_no_commit, _next_source_sort_order
from ace.services.csv_limits import (
    ensure_csv_field_size_limit,
    translate_csv_error,
)

_CSV_ENCODINGS = ("utf-8", "cp1252", "latin-1")
# Keep at most eight million preview characters per manifest. Confirmation
# checks the full fingerprint and imports the original bytes from disk.
_FOLDER_PREVIEW_CHARS = 8000
_FOLDER_PREVIEW_BUDGET = 8_000_000
_TEXT_EXTENSIONS = ("*.txt", "*.md")


@dataclass(frozen=True)
class ImportResult:
    created: int
    duplicate_skipped: int
    empty_skipped: int
    created_ids: list[str]
    changed_id_created: int = 0

    def __iter__(self):
        yield self.created
        yield self.duplicate_skipped
        yield self.created_ids


class ImportCancelled(Exception):
    """An import stopped before commit; the current transaction is rolled back."""


@dataclass(frozen=True)
class _SourceCandidate:
    display_id: str
    content_text: str
    source_type: str
    filename: str | None = None
    source_column: str | None = None
    metadata: dict | None = None
    section_heading_spans: list[tuple[int, int]] | None = None
    empty: bool = False


def existing_display_ids(conn: sqlite3.Connection) -> set[str]:
    """Return the set of display_ids already present in the source table."""
    return {row[0] for row in conn.execute("SELECT display_id FROM source")}


def import_csv(
    conn: sqlite3.Connection,
    path: str | Path,
    id_column: str,
    text_columns: list[str],
    tabular_data: tuple[list[dict], list[str]] | None = None,
    on_progress: Callable[[int], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> ImportResult:
    """Import rows from a CSV or Excel file as sources.

    Each row becomes one source. When multiple text columns are selected,
    their values are combined as labelled sections in source order.
    Non-ID/non-text columns are stored as metadata_json. CSV labels and coding
    text retain their original strings; only CSV metadata is coerced to numbers
    (or None for empty cells). Excel retains its native cell value types.

    CSV rows are skipped only when their ID (ignoring redundant decimal zeros),
    text, sections and metadata match an existing row. Changed rows are added
    separately. Excel retains label-only duplicate detection. Returns
    ``(created, skipped, created_ids)`` where ``created_ids`` is the list of
    new source ids (used by the 'Remove last import' button).
    """
    path = Path(path)
    if tabular_data is None:
        with stream_tabular(path) as (columns, rows):
            return _import_tabular_rows(
                conn, path, rows, columns, id_column, text_columns,
                on_progress, should_cancel,
            )
    rows, columns = tabular_data
    return _import_tabular_rows(
        conn, path, rows, columns, id_column, text_columns,
        on_progress, should_cancel,
    )


def _import_tabular_rows(
    conn: sqlite3.Connection,
    path: Path,
    rows: Iterable[dict],
    columns: list[str],
    id_column: str,
    text_columns: list[str],
    on_progress: Callable[[int], None] | None,
    should_cancel: Callable[[], bool] | None,
) -> ImportResult:
    if id_column not in columns:
        raise ValueError(
            "Selected source label column was not found. Choose a column from the file."
        )
    for column in text_columns:
        if column not in columns:
            raise ValueError(
                f'Selected text column "{column}" was not found. '
                "Choose text columns from the file."
            )
    meta_columns = [c for c in columns if c != id_column and c not in text_columns]

    def candidates() -> Iterable[_SourceCandidate | None]:
        for row in rows:
            raw_display_id = row[id_column]
            has_selected_text = _row_has_selected_text(row, text_columns)
            if not has_selected_text and _is_blank_value(raw_display_id):
                yield None
                continue
            display_id = _validated_display_id(raw_display_id)
            metadata = (
                {
                    c: _coerce_value(row[c])
                    if path.suffix.lower() != ".xlsx" and isinstance(row[c], str)
                    else row[c]
                    for c in meta_columns
                }
                if meta_columns and has_selected_text
                else None
            )
            if has_selected_text:
                content_text, section_heading_spans = _combine_text_columns(
                    row, text_columns
                )
            else:
                content_text, section_heading_spans = "", None

            yield _SourceCandidate(
                display_id=display_id,
                content_text=content_text,
                source_type="row",
                filename=path.name,
                source_column=None,
                metadata=metadata,
                section_heading_spans=section_heading_spans,
                empty=not has_selected_text,
            )

    return _insert_candidates(
        conn, candidates(), on_progress=on_progress, should_cancel=should_cancel,
        compare_csv_rows=path.suffix.lower() == ".csv",
    )


def _row_has_selected_text(row: dict, text_columns: list[str]) -> bool:
    return any(
        value is not None and str(value).strip() != ""
        for value in (row.get(col) for col in text_columns)
    )


def _combine_text_columns(
    row: dict,
    text_columns: list[str],
) -> tuple[str, list[tuple[int, int]]]:
    if len(text_columns) == 1:
        value = row[text_columns[0]]
        return ("" if value is None else str(value)), []

    parts: list[str] = []
    heading_spans: list[tuple[int, int]] = []
    offset = 0
    for index, col in enumerate(text_columns):
        if index:
            parts.append("\n\n")
            offset += 2

        title = str(col)
        heading_start = offset
        parts.append(title)
        offset += len(title)
        if title:
            heading_spans.append((heading_start, offset))

        value = row[col]
        text = "" if value is None else str(value)
        parts.extend(("\n", text))
        offset += 1 + len(text)

    return "".join(parts), heading_spans


def _list_text_files(folder: Path) -> list[Path]:
    """Return regular text files (.txt, .md) in folder, sorted by name."""
    files = []
    for pattern in _TEXT_EXTENSIONS:
        files.extend(p for p in folder.glob(pattern) if p.is_file())
    files.sort(key=lambda p: p.name)
    return files


def import_text_files(
    conn: sqlite3.Connection,
    folder: str | Path,
) -> ImportResult:
    """Import text files (.txt, .md) from a folder as sources.

    Each file becomes one source with ``display_id`` = filename stem. Files
    whose stem already exists in the ``source`` table are skipped (the
    existing text is preserved). Returns ``(created, skipped, created_ids)``
    where ``created_ids`` is the list of new source ids (used by the
    'Remove last import' button).
    """
    candidates: list[_SourceCandidate] = []
    for txt_path in _list_text_files(Path(folder)):
        display_id = _validated_display_id(txt_path.stem)
        content = _read_text_file(txt_path)
        candidates.append(
            _SourceCandidate(
                display_id=display_id,
                content_text=content,
                source_type="file",
                filename=txt_path.name,
                empty=not content.strip(),
            )
        )

    return _insert_candidates(conn, candidates)


# ---------------------------------------------------------------------------
# Folder import preview seams: recursive scan, classification, manifest.
#
# These seams only observe the folder and existing source labels. They never
# write to SQLite and never sample randomly; the confirmation path is the
# sole mutation route for the folder-import workflow.
# ---------------------------------------------------------------------------

FOLDER_CATEGORY_READY = "supported-ready"
FOLDER_CATEGORY_UNSUPPORTED = "unsupported"
FOLDER_CATEGORY_UNREADABLE = "unreadable"
FOLDER_CATEGORY_EMPTY = "empty"
FOLDER_CATEGORY_DUPLICATE = "duplicate"

_FOLDER_CATEGORIES = (
    FOLDER_CATEGORY_READY,
    FOLDER_CATEGORY_UNSUPPORTED,
    FOLDER_CATEGORY_UNREADABLE,
    FOLDER_CATEGORY_EMPTY,
    FOLDER_CATEGORY_DUPLICATE,
)

_FOLDER_SUPPORTED_SUFFIXES = frozenset({".txt", ".md"})


@dataclass(frozen=True)
class FolderImportFingerprint:
    """Immutable identity of a ready file as it was at preview time.

    Content hash plus size and mtime_ns lets confirmation detect files that
    were edited in place; the filesystem identity (device, inode) additionally
    detects replacements that preserve size and mtime.
    """

    content_sha256: str
    size: int
    mtime_ns: int
    device: int
    inode: int


@dataclass(frozen=True)
class FolderImportEntry:
    """One examined regular folder file, classified into exactly one category.

    Hidden paths and non-regular entries are rejected before totals and never
    become entries. ``content_text`` and ``fingerprint`` are populated only
    for ready entries; ``detail`` carries a short, path-free reason for the
    non-importable categories.
    """

    relative_path: str
    display_id: str
    category: str
    content_text: str = ""
    fingerprint: FolderImportFingerprint | None = None
    detail: str | None = None
    preview_truncated: bool = False


@dataclass(frozen=True)
class FolderImportManifest:
    """Saved snapshot of one reviewed folder preview.

    Confirmation consumes this manifest and must never rescan the folder:
    files added after the preview are excluded from the confirmed batch.
    """

    folder: str
    entries: tuple[FolderImportEntry, ...]

    @property
    def ready_entries(self) -> tuple[FolderImportEntry, ...]:
        return tuple(
            entry
            for entry in self.entries
            if entry.category == FOLDER_CATEGORY_READY
        )

    @property
    def counts(self) -> Mapping[str, int]:
        """Derived, read-only category counts over the immutable entries."""
        return MappingProxyType(count_folder_import_categories(self.entries))


@dataclass(frozen=True)
class FolderImportPreview:
    """User-facing aggregate over one saved folder-import manifest.

    Aggregates derive from the manifest's immutable entries, so they cannot
    drift from the reviewed data nor be mutated after the preview.
    """

    manifest: FolderImportManifest

    @property
    def total_files(self) -> int:
        return len(self.manifest.entries)

    @property
    def counts(self) -> Mapping[str, int]:
        return self.manifest.counts


@dataclass(frozen=True)
class FolderImportRepreviewRequired:
    """Refused folder-import confirmation; a new preview is required.

    Returned by ``confirm_folder_import`` when a saved ready entry no longer
    matches the folder at confirmation time — changed, deleted, unreadable,
    or saved content that cannot be verified. No database writes have
    occurred. ``detail`` is a short, path-free reason; ``relative_path``
    identifies the offending reviewed entry.
    """

    relative_path: str
    detail: str


class _RevalidationFailed(Exception):
    """Internal signal: one saved ready entry failed confirmation revalidation.

    ``detail`` is a short, path-free reason carried into the
    ``FolderImportRepreviewRequired`` result.
    """

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def count_folder_import_categories(
    entries: Iterable[FolderImportEntry],
) -> dict[str, int]:
    """Count entries per category; all five categories are always present."""
    counts = dict.fromkeys(_FOLDER_CATEGORIES, 0)
    for entry in entries:
        counts[entry.category] += 1
    return counts


def _is_hidden_component(name: str) -> bool:
    """Dot-prefixed names are hidden and excluded from the entire scan."""
    return name.startswith(".")


def _is_regular_file(path: Path) -> bool:
    """True only for true regular files: symlinks, FIFOs, devices fail."""
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def _iter_regular_folder_files(folder: Path) -> list[Path]:
    """Recursively list regular, non-hidden files under ``folder``.

    Ordered deterministically by POSIX-style relative path. Hidden files,
    hidden directory subtrees, and every non-regular entry (symlinks, FIFOs,
    devices, directories themselves) are rejected before totals.
    """
    found: list[Path] = []
    for root, dir_names, file_names in os.walk(folder, followlinks=False):
        dir_names[:] = sorted(
            name for name in dir_names if not _is_hidden_component(name)
        )
        for name in file_names:
            if _is_hidden_component(name):
                continue
            candidate = Path(root) / name
            if _is_regular_file(candidate):
                found.append(candidate)
    found.sort(key=lambda path: path.relative_to(folder).as_posix())
    return found


def _is_supported_folder_file(path: Path) -> bool:
    """Recognise supported suffixes case-insensitively (.txt, .md, .TXT, .MD)."""
    return path.suffix.lower() in _FOLDER_SUPPORTED_SUFFIXES


def _read_folder_file_bytes(path: Path) -> bytes:
    """Read one candidate without blocking on a raced non-regular path."""
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise OSError("file is not a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or (
            opened.st_dev,
            opened.st_ino,
        ) != (before.st_dev, before.st_ino):
            raise OSError("file was replaced during preview")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, _READY_READ_CHUNK)
            if not chunk:
                break
            chunks.append(chunk)
        after = path.lstat()
        if not stat.S_ISREG(after.st_mode) or (
            after.st_dev,
            after.st_ino,
        ) != (opened.st_dev, opened.st_ino):
            raise OSError("file was replaced during preview")
        return b"".join(chunks)
    finally:
        os.close(fd)


def _fingerprint_from_stat(
    data: bytes,
    stat_result: os.stat_result,
) -> FolderImportFingerprint:
    """Fingerprint content bytes plus identity metadata already captured."""
    return FolderImportFingerprint(
        content_sha256=hashlib.sha256(data).hexdigest(),
        size=stat_result.st_size,
        mtime_ns=stat_result.st_mtime_ns,
        device=stat_result.st_dev,
        inode=stat_result.st_ino,
    )


def _fingerprint_bytes(path: Path, data: bytes) -> FolderImportFingerprint:
    """Fingerprint raw content bytes plus immutable identity metadata."""
    return _fingerprint_from_stat(data, path.lstat())


def _unreadable_detail(exc: Exception) -> str:
    """Short, path-free reason for an unreadable classification."""
    if isinstance(exc, UnicodeDecodeError):
        return "file is not valid UTF-8"
    return f"file could not be read ({type(exc).__name__})"


def _classify_folder_file(
    path: Path,
    relative_path: str,
    existing_ids: set[str],
) -> FolderImportEntry:
    """Classify one examined regular file into exactly one category.

    Precedence matches confirmed import accounting: unsupported is decided
    before reading, then unreadable, duplicate, empty, and finally ready.
    ``existing_ids`` covers database labels plus display IDs already claimed
    by ready entries earlier in the same deterministic scan, so later
    same-label files classify duplicate exactly as confirmation skips them.
    """
    display_id = path.stem
    if not _is_supported_folder_file(path):
        return FolderImportEntry(
            relative_path=relative_path,
            display_id=display_id,
            category=FOLDER_CATEGORY_UNSUPPORTED,
            detail=f"unsupported suffix '{path.suffix.lower()}'",
        )
    try:
        data = _read_folder_file_bytes(path)
        text = data.decode("utf-8")
        fingerprint = _fingerprint_bytes(path, data)
    except (OSError, UnicodeDecodeError) as exc:
        return FolderImportEntry(
            relative_path=relative_path,
            display_id=display_id,
            category=FOLDER_CATEGORY_UNREADABLE,
            detail=_unreadable_detail(exc),
        )
    if display_id in existing_ids:
        return FolderImportEntry(
            relative_path=relative_path,
            display_id=display_id,
            category=FOLDER_CATEGORY_DUPLICATE,
            detail="label already exists",
        )
    if not text.strip():
        return FolderImportEntry(
            relative_path=relative_path,
            display_id=display_id,
            category=FOLDER_CATEGORY_EMPTY,
            detail="file has no text content",
        )
    return FolderImportEntry(
        relative_path=relative_path,
        display_id=display_id,
        category=FOLDER_CATEGORY_READY,
        content_text=text,
        fingerprint=fingerprint,
    )


def build_folder_import_preview(
    folder: str | Path,
    existing_ids: set[str],
) -> FolderImportPreview:
    """Classify every examined regular file under ``folder`` without side effects.

    Pure seam: reads the filesystem and the supplied existing-label set only;
    never touches SQLite and never samples randomly. Duplicate comparison is
    against ``existing_ids`` plus labels claimed earlier in this scan, so only
    the first entry per display ID (deterministic relative-path order)
    classifies ready and later collisions classify duplicate — matching
    confirmed import accounting.
    """
    folder = Path(folder)
    claimed_ids = set(existing_ids)
    entries: list[FolderImportEntry] = []
    paths = _iter_regular_folder_files(folder)
    preview_limit = min(_FOLDER_PREVIEW_CHARS, _FOLDER_PREVIEW_BUDGET // max(1, len(paths)))
    for path in paths:
        entry = _classify_folder_file(
            path,
            path.relative_to(folder).as_posix(),
            claimed_ids,
        )
        if entry.category == FOLDER_CATEGORY_READY:
            claimed_ids.add(entry.display_id)
            if len(entry.content_text) > preview_limit:
                entry = replace(entry, content_text=entry.content_text[:preview_limit].rstrip(),
                                preview_truncated=True)
        entries.append(entry)
    manifest = FolderImportManifest(folder=str(folder), entries=tuple(entries))
    return FolderImportPreview(manifest=manifest)


def preview_folder_import(
    conn: sqlite3.Connection,
    folder: str | Path,
) -> FolderImportPreview:
    """Build a read-only preview manifest for one folder import.

    Reads existing source labels to classify duplicates but performs no
    database writes and opens no import transaction.
    """
    existing_ids = existing_display_ids(conn)
    return build_folder_import_preview(folder, existing_ids)


def confirm_folder_import(
    conn: sqlite3.Connection,
    manifest: FolderImportManifest,
) -> ImportResult | FolderImportRepreviewRequired:
    """Revalidate a saved manifest's ready files, then import them atomically.

    Iterates only the manifest's supported-ready entries — the folder is never
    rescanned, so files added after the preview cannot join the batch. Each
    ready file is fresh-read and its fingerprint compared before any
    transaction begins; a changed, deleted, unreadable, or unverifiable ready
    file returns ``FolderImportRepreviewRequired`` with no writes and no
    insertion attempt. Validated candidates are inserted through the single
    ``BEGIN IMMEDIATE`` batch in ``_insert_candidates``, which keeps duplicate
    detection inside the transaction and rolls back on every exception.

    Each ready path has its current filesystem type and identity checked
    before any content read, so a path replaced by a FIFO (or any
    non-regular file) is refused without opening a blocking read; the read
    descriptor itself is opened ``O_NONBLOCK`` and fstat-verified so a
    replacement racing the validation cannot hang or misattribute content.
    After the read, the open descriptor's metadata and the path's current
    type/identity are revalidated against the saved fingerprint, so a
    mutation or replacement racing the read returns re-preview-required
    instead of accepting stale bytes.

    Confirmed accounting preserves the reviewed manifest: manifest-level
    duplicate and empty counts are carried into the result, and any label
    claimed by another source between preview and commit is still skipped
    inside the transaction. Unavailable or expired manifest tokens are a
    route-layer concern and are rejected the same way (re-preview required).
    """
    candidates: list[_SourceCandidate] = []
    for entry in manifest.ready_entries:
        if entry.fingerprint is None:
            return FolderImportRepreviewRequired(
                relative_path=entry.relative_path,
                detail="saved file content is unavailable",
            )
        path = Path(manifest.folder) / entry.relative_path
        try:
            data, fingerprint = _read_validated_ready_bytes(
                path, entry.fingerprint
            )
            text = data.decode("utf-8")
        except FileNotFoundError:
            return FolderImportRepreviewRequired(
                relative_path=entry.relative_path,
                detail="file is missing",
            )
        except _RevalidationFailed as exc:
            return FolderImportRepreviewRequired(
                relative_path=entry.relative_path,
                detail=exc.detail,
            )
        except (OSError, UnicodeDecodeError) as exc:
            return FolderImportRepreviewRequired(
                relative_path=entry.relative_path,
                detail=_unreadable_detail(exc),
            )
        if fingerprint != entry.fingerprint:
            return FolderImportRepreviewRequired(
                relative_path=entry.relative_path,
                detail="file changed since preview",
            )
        candidates.append(
            _SourceCandidate(
                display_id=entry.display_id,
                content_text=text,
                source_type="file",
                filename=path.name,
                empty=not text.strip(),
            )
        )

    result = _insert_candidates(
        conn,
        candidates,
        empty_skipped=manifest.counts[FOLDER_CATEGORY_EMPTY],
    )
    return ImportResult(
        created=result.created,
        duplicate_skipped=(
            result.duplicate_skipped + manifest.counts[FOLDER_CATEGORY_DUPLICATE]
        ),
        empty_skipped=result.empty_skipped,
        created_ids=result.created_ids,
    )


_READY_READ_CHUNK = 1 << 20


def _read_validated_ready_bytes(
    path: Path,
    saved_fingerprint: FolderImportFingerprint,
) -> tuple[bytes, FolderImportFingerprint]:
    """Fresh-read one saved ready path without ever blocking on a replacement.

    Validates the path's current filesystem type and identity *before* any
    content read: a missing file raises ``FileNotFoundError``, and anything
    that is not a regular file — or whose device, inode, size, or mtime no
    longer matches ``saved_fingerprint`` — raises ``_RevalidationFailed``.
    The read descriptor is opened ``O_NONBLOCK``, so a path swapped to a FIFO
    after that validation cannot block the caller, and the opened descriptor
    is fstat-verified against the pre-open identity.

    After the read completes, both the open descriptor and the current path
    are revalidated against ``saved_fingerprint``: a file mutated in place
    mid-read fails the descriptor's size/mtime check, and a path swapped to
    another inode (or a non-regular file) while its old inode was still open
    fails the path identity check. Only a path that is still the reviewed
    regular file both before and after the read yields content.
    """
    stat_result = path.lstat()
    if not stat.S_ISREG(stat_result.st_mode):
        raise _RevalidationFailed("file is not a regular file")
    if (
        stat_result.st_dev,
        stat_result.st_ino,
        stat_result.st_size,
        stat_result.st_mtime_ns,
    ) != (
        saved_fingerprint.device,
        saved_fingerprint.inode,
        saved_fingerprint.size,
        saved_fingerprint.mtime_ns,
    ):
        raise _RevalidationFailed("file changed since preview")

    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise _RevalidationFailed(_unreadable_detail(exc)) from exc
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode) or (
            opened.st_dev,
            opened.st_ino,
        ) != (stat_result.st_dev, stat_result.st_ino):
            raise _RevalidationFailed("file changed since preview")
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, _READY_READ_CHUNK)
            if not chunk:
                break
            chunks.append(chunk)
        # Revalidate after the read: the bytes on the descriptor and the file
        # at the path must both still match the saved fingerprint, so a
        # mutation or replacement racing the read is never accepted.
        opened_after = os.fstat(fd)
        if not stat.S_ISREG(opened_after.st_mode) or (
            opened_after.st_dev,
            opened_after.st_ino,
            opened_after.st_size,
            opened_after.st_mtime_ns,
        ) != (
            saved_fingerprint.device,
            saved_fingerprint.inode,
            saved_fingerprint.size,
            saved_fingerprint.mtime_ns,
        ):
            raise _RevalidationFailed("file changed since preview")
        current = path.lstat()
        if not stat.S_ISREG(current.st_mode):
            raise _RevalidationFailed("file is not a regular file")
        if (current.st_dev, current.st_ino) != (
            saved_fingerprint.device,
            saved_fingerprint.inode,
        ):
            raise _RevalidationFailed("file changed since preview")
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise _RevalidationFailed(_unreadable_detail(exc)) from exc
    finally:
        os.close(fd)
    data = b"".join(chunks)
    return data, _fingerprint_from_stat(data, opened_after)


def _is_blank_value(value: object) -> bool:
    return value is None or not str(value).strip()


def _validated_display_id(value: object) -> str:
    """Return a source label, rejecting missing and whitespace-only values."""
    if _is_blank_value(value):
        raise ValueError("Source labels cannot be blank.")
    return str(value)


def _insert_candidates(
    conn: sqlite3.Connection,
    candidates: Iterable[_SourceCandidate | None],
    empty_skipped: int = 0,
    *,
    on_progress: Callable[[int], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    compare_csv_rows: bool = False,
) -> ImportResult:
    """Insert one prepared import batch atomically in candidate order."""
    if conn.in_transaction:
        raise sqlite3.OperationalError(
            "Cannot import sources inside an existing transaction."
        )

    created_ids: list[str] = []
    duplicate_skipped = 0
    changed_id_created = 0
    processed = 0
    transaction_started = False

    def check_cancel() -> None:
        if should_cancel is not None and should_cancel():
            raise ImportCancelled

    try:
        conn.execute("BEGIN IMMEDIATE")
        transaction_started = True
        if compare_csv_rows:
            from ace.services.csv_duplicates import CSVRowIndex
            csv_index = CSVRowIndex(conn, check_cancel)
            existing = set()
        else:
            csv_index = None
            existing = existing_display_ids(conn)
        # BEGIN IMMEDIATE holds the writer lock for this entire batch, so no
        # other import can take these positions before the commit.
        next_order = _next_source_sort_order(conn)
        for candidate in candidates:
            check_cancel()
            processed += 1
            identical = changed = False
            if csv_index is not None and candidate is not None and not candidate.empty:
                identical, changed = csv_index.classify(
                    candidate.display_id, candidate.content_text,
                    candidate.section_heading_spans, candidate.metadata,
                )
            if candidate is None:
                empty_skipped += 1
            elif identical or (csv_index is None and candidate.display_id in existing):
                duplicate_skipped += 1
            elif candidate.empty:
                empty_skipped += 1
            else:
                created_ids.append(
                    _add_source_no_commit(
                        conn,
                        display_id=candidate.display_id,
                        content_text=candidate.content_text,
                        source_type=candidate.source_type,
                        filename=candidate.filename,
                        source_column=candidate.source_column,
                        metadata=candidate.metadata,
                        section_heading_spans=candidate.section_heading_spans,
                        sort_order=next_order,
                    )
                )
                if csv_index is None:
                    existing.add(candidate.display_id)
                changed_id_created += changed
                next_order += 1
            if on_progress is not None:
                on_progress(processed)
        if should_cancel is not None and should_cancel():
            raise ImportCancelled
        _ensure_assignments_no_commit(conn)
        if should_cancel is not None and should_cancel():
            raise ImportCancelled
        conn.commit()
    except Exception:
        if transaction_started:
            conn.rollback()
        raise
    return ImportResult(
        len(created_ids), duplicate_skipped, empty_skipped, created_ids, changed_id_created
    )


def read_tabular(path: Path) -> tuple[list[dict], list[str]]:
    """Read a CSV or Excel file, returning (rows as dicts, column names)."""
    with stream_tabular(path) as (columns, rows):
        return list(rows), columns


def scan_tabular_preview(
    path: Path, limit: int = 20, *,
    on_progress: Callable[[int], None] | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> tuple[int, list[dict], list[dict], list[str], list[str]]:
    """Count rows with a fixed inference prefix and bounded random sample."""
    if limit < 1:
        raise ValueError("Preview limit must be positive")
    sample: list[dict] = []
    leading: list[dict] = []
    example_labels: list[str] = []
    seen_labels: set[str] = set()
    with stream_tabular(path, should_cancel=should_cancel) as (columns, rows):
        row_count = 0
        for row in rows:
            row_count += 1
            if row_count % 256 == 0:
                if should_cancel is not None and should_cancel():
                    raise ImportCancelled
                if on_progress is not None:
                    on_progress(row_count)
            if len(leading) < 8:
                leading.append(row)
            if columns and len(example_labels) < 3:
                value = row.get(columns[0])
                label = "" if value is None else str(value)
                if label and label not in seen_labels:
                    seen_labels.add(label)
                    example_labels.append(label)
            if row_count <= limit:
                sample.append(row)
            else:
                slot = random.randrange(row_count - 1) + 1
                if slot < limit:
                    sample[slot] = row
    if should_cancel is not None and should_cancel():
        raise ImportCancelled
    if on_progress is not None:
        on_progress(row_count)
    return row_count, leading, sample, example_labels, columns


def _validate_column_headings(columns: list[str]) -> None:
    seen: set[str] = set()
    for column in columns:
        if column in seen:
            raise ValueError(
                f"Duplicate column heading {column!r}. "
                "Give each column a unique heading and try again."
            )
        seen.add(column)


def _csv_encoding(
    path: Path, should_cancel: Callable[[], bool] | None = None
) -> str:
    """Find an encoding using bounded reads, including late invalid UTF-8."""
    for encoding in _CSV_ENCODINGS:
        try:
            with open(path, newline="", encoding=encoding) as f:
                while True:
                    if should_cancel is not None and should_cancel():
                        raise ImportCancelled
                    if not f.read(65536):
                        break
            return encoding
        except UnicodeDecodeError:
            continue

    raise UnicodeDecodeError(
        "multi", b"", 0, 1, f"Could not decode {path} with utf-8, cp1252, or latin-1"
    )


def _format_excel_timedelta(value: timedelta) -> str:
    """Format an elapsed Excel duration like ``[h]:mm:ss``."""
    total_seconds = value.days * 86400 + value.seconds
    sign = "-" if total_seconds < 0 else ""
    if total_seconds < 0:
        if value.microseconds:
            total_seconds = -total_seconds - 1
            microseconds = 1_000_000 - value.microseconds
        else:
            total_seconds = -total_seconds
            microseconds = 0
    else:
        microseconds = value.microseconds
    hours, rem = divmod(total_seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    if microseconds:
        frac = f"{microseconds:06d}".rstrip("0")
        return f"{sign}{hours:02d}:{minutes:02d}:{seconds:02d}.{frac}"
    return f"{sign}{hours:02d}:{minutes:02d}:{seconds:02d}"


def _normalise_excel_cell_value(
    value: object, *, column: str, row_number: int
) -> object:
    """Convert supported openpyxl cell values into JSON-safe values."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (date, time)):
        # datetime is a subclass of date, so this covers date, time, and datetime.
        return value.isoformat()
    if isinstance(value, timedelta):
        return _format_excel_timedelta(value)
    raise ValueError(
        f"Unsupported Excel value in column {column!r} (row {row_number}): "
        f"{type(value).__name__}."
    )


@contextmanager
def stream_tabular(
    path: Path, *, should_cancel: Callable[[], bool] | None = None
):
    """Yield headings and rows without retaining the spreadsheet in memory."""
    if path.suffix.lower() == ".xlsx":
        import openpyxl

        wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
        try:
            ws = wb.active
            # Stale dimension metadata can hide populated rows.
            ws.reset_dimensions()
            row_iter = ws.iter_rows()
            header_cells = next(row_iter)
            columns = [
                str(cell.value) if cell.value is not None else f"col_{i}"
                for i, cell in enumerate(header_cells)
            ]
            _validate_column_headings(columns)

            def excel_rows():
                for row_number, row_cells in enumerate(row_iter, start=2):
                    row = dict.fromkeys(columns)
                    for col_name, cell in zip(columns, row_cells):
                        row[col_name] = _normalise_excel_cell_value(
                            cell.value, column=col_name, row_number=row_number
                        )
                    yield row

            yield columns, excel_rows()
        finally:
            wb.close()
        return

    ensure_csv_field_size_limit()
    with open(path, newline="", encoding=_csv_encoding(path, should_cancel)) as f:
        reader = csv.DictReader(f)
        try:
            columns = list(reader.fieldnames or [])
        except csv.Error as exc:
            raise translate_csv_error(exc) from exc
        _validate_column_headings(columns)

        def csv_rows():
            try:
                for row in reader:
                    if None in row:
                        raise ValueError(
                            f"CSV row ending at line {reader.line_num} has more fields than column headings. "
                            "Check the headings and quote any commas inside values."
                        )
                    yield row
            except csv.Error as exc:
                raise translate_csv_error(exc) from exc

        yield columns, csv_rows()


def _read_text_file(path: Path) -> str:
    """Read a text file with multi-encoding fallback."""
    for encoding in _CSV_ENCODINGS:
        try:
            return path.read_text(encoding=encoding)
        except UnicodeDecodeError:
            continue

    raise UnicodeDecodeError(
        "multi", b"", 0, 1, f"Could not decode {path} with utf-8, cp1252, or latin-1"
    )


def _coerce_value(value: str):
    """Coerce a CSV string value to int, float, or leave as string.

    Empty strings become None.
    """
    if value == "":
        return None
    try:
        int_val = int(value)
        # Avoid converting "07" to 7 — preserve as string if leading zero
        if value != str(int_val):
            return value
        return int_val
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        pass
    return value

"""Explicit, reversible CSV source-label matching; numeric equality is a hint only."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable

_MAX_ROWS = 100
_MAX_OPTIONS = 20
_NUMERIC_LABEL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?\Z")
_STALE = "The file or project changed since matching was reviewed. Choose the file again."


def _numeric_key(label: str) -> Decimal | None:
    # Exact decimal values avoid rounding distinct large integer labels together.
    if len(label) > 256 or not _NUMERIC_LABEL.fullmatch(label):
        return None
    try:
        value = Decimal(label)
        return value if value.is_finite() and abs(value.adjusted()) <= 1000 else None
    except InvalidOperation:
        return None


def _text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _excerpt(text: str) -> str:
    return text[:200] + ("…" if len(text) > 200 else "")


def _check_cancel(should_cancel: Callable[[], bool] | None) -> None:
    if should_cancel is not None and should_cancel():
        from ace.services.importer import ImportCancelled
        raise ImportCancelled


def file_fingerprint(path: Path, should_cancel=None) -> tuple[int, int, str]:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        before = path.stat()
        while chunk := source.read(128 * 1024):
            _check_cancel(should_cancel)
            digest.update(chunk)
        after = path.stat()
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns
    ):
        raise ValueError(_STALE)
    return after.st_dev, after.st_ino, digest.hexdigest()


def project_identity(conn: sqlite3.Connection) -> tuple[str, int, int]:
    project_id = conn.execute("SELECT id FROM project").fetchone()[0]
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    stat = Path(path).stat()
    return project_id, stat.st_dev, stat.st_ino


@dataclass(frozen=True)
class ExistingLabel:
    source_id: str
    label: str
    text_digest: str
    excerpt: str
    blocked: str = ""


@dataclass(frozen=True)
class IncomingLabel:
    label: str
    text_digest: str
    excerpt: str
    options: tuple[ExistingLabel, ...]
    differing_rows: bool = False
    too_many_options: bool = False


@dataclass(frozen=True)
class CSVMatchReview:
    path: Path
    fingerprint: tuple[int, int, str]
    project: tuple[str, int, int]
    id_column: str
    text_columns: tuple[str, ...]
    rows: tuple[IncomingLabel, ...]
    truncated: bool


@dataclass(frozen=True)
class LabelMatch:
    source_id: str
    old_label: str
    new_label: str
    text_digest: str


@dataclass(frozen=True)
class ConfirmedCSVMatches:
    review: CSVMatchReview
    matches: tuple[LabelMatch, ...]


def review_csv_matches(conn: sqlite3.Connection, path: Path, id_column: str, text_columns: list[str],
                       *, should_cancel=None, on_progress=None) -> CSVMatchReview | None:
    """Stream input; retain at most 100 candidates and bounded text excerpts."""
    from ace.services.importer import (
        _combine_text_columns, _is_blank_value, _row_has_selected_text,
        _validated_display_id, stream_tabular,
    )
    if path.suffix.lower() != ".csv":
        return None
    existing_labels = Counter()
    by_number = defaultdict(list)
    for source in conn.execute("SELECT id, display_id, source_type FROM source"):
        existing_labels[source["display_id"]] += 1
        key = _numeric_key(source["display_id"])
        if key is not None and source["source_type"] == "row":
            by_number[key].append((source["id"], source["display_id"]))
    if not by_number:
        return None
    before = file_fingerprint(path, should_cancel)
    candidates = {}
    old_labels_in_file = set()
    option_cache = {}
    truncated = False
    with stream_tabular(path, should_cancel=should_cancel) as (columns, rows):
        if id_column not in columns or any(col not in columns for col in text_columns):
            raise ValueError("Selected columns were not found. Choose columns from the file.")
        for index, row in enumerate(rows, 1):
            _check_cancel(should_cancel)
            if on_progress is not None:
                on_progress(index)
            value = row[id_column]
            has_text = _row_has_selected_text(row, text_columns)
            if not has_text and _is_blank_value(value):
                continue
            label = _validated_display_id(value)
            if label in existing_labels:
                old_labels_in_file.add(label)
                continue
            possible = by_number.get(_numeric_key(label), ()) if has_text else ()
            if not possible:
                continue
            if label not in candidates and len(candidates) >= _MAX_ROWS:
                truncated = True
                continue
            text, _headings = _combine_text_columns(row, text_columns)
            digest = _text_digest(text)
            if label in candidates:
                previous = candidates[label]
                if previous.text_digest != digest:
                    candidates[label] = replace(previous, differing_rows=True)
                continue
            options = []
            for source_id, old_label in possible[:_MAX_OPTIONS]:
                if source_id not in option_cache:
                    old_text = conn.execute(
                        "SELECT content_text FROM source_content WHERE source_id = ?", (source_id,)
                    ).fetchone()[0]
                    option_cache[source_id] = ExistingLabel(
                        source_id, old_label, _text_digest(old_text), _excerpt(old_text),
                    )
                options.append(option_cache[source_id])
            candidates[label] = IncomingLabel(
                label, digest, _excerpt(text), tuple(options),
                too_many_options=len(possible) > _MAX_OPTIONS,
            )
    if not candidates:
        return None
    if before != file_fingerprint(path, should_cancel):
        raise ValueError(_STALE)
    reviewed = tuple(replace(row, options=tuple(
        replace(option, blocked=(
            "This label also occurs in the CSV." if option.label in old_labels_in_file
            else "More than one existing source uses this label." if existing_labels[option.label] > 1
            else ""
        )) for option in row.options
    )) for row in candidates.values())
    return CSVMatchReview(path, before, project_identity(conn), id_column,
                          tuple(text_columns), reviewed, truncated)


def confirm_csv_matches(review: CSVMatchReview, choices: list[str], *,
                        separate_all: bool = False) -> ConfirmedCSVMatches:
    if separate_all:
        return ConfirmedCSVMatches(review, ())
    if review.truncated:
        raise ValueError("Import these rows separately, or split the CSV to review at most 100 possible matches.")
    if len(choices) != len(review.rows) or any(not choice for choice in choices):
        raise ValueError("Choose how to import every possible match.")
    matches = []
    selected = set()
    for row, choice in zip(review.rows, choices):
        if choice == "separate":
            continue
        option = next((item for item in row.options if item.source_id == choice), None)
        if option is None or option.blocked or row.differing_rows or row.too_many_options:
            raise ValueError("That match is unsafe. Import this label separately or review a smaller CSV.")
        if choice in selected:
            raise ValueError("Two incoming labels cannot match the same existing source.")
        selected.add(choice)
        matches.append(LabelMatch(choice, option.label, row.label, option.text_digest))
    return ConfirmedCSVMatches(review, tuple(matches))


def validate_review_file(confirmed: ConfirmedCSVMatches, should_cancel=None) -> None:
    if file_fingerprint(confirmed.review.path, should_cancel) != confirmed.review.fingerprint:
        raise ValueError(_STALE)


def apply_matches_no_commit(conn: sqlite3.Connection, confirmed: ConfirmedCSVMatches) -> None:
    """Called only within the import transaction; validate everything before writes."""
    if not conn.in_transaction or project_identity(conn) != confirmed.review.project:
        raise ValueError(_STALE)
    for match in confirmed.matches:
        source = conn.execute(
            "SELECT s.display_id, c.content_text FROM source s "
            "JOIN source_content c ON c.source_id = s.id WHERE s.id = ?",
            (match.source_id,),
        ).fetchone()
        if (source is None or source["display_id"] != match.old_label
                or _text_digest(source["content_text"]) != match.text_digest
                or conn.execute("SELECT 1 FROM source WHERE display_id = ?", (match.new_label,)).fetchone()):
            raise ValueError(_STALE)
    for match in confirmed.matches:
        conn.execute("UPDATE source SET display_id = ? WHERE id = ?", (match.new_label, match.source_id))


def replay_label_matches(conn: sqlite3.Connection, matches: list[dict], *, reverse: bool) -> None:
    """Undo/redo only label changes, refusing stale writes and label collisions."""
    if conn.in_transaction:
        raise ValueError("Cannot change source labels inside another transaction.")
    try:
        conn.execute("BEGIN IMMEDIATE")
        updates = []
        for match in matches:
            expected = match["new_label"] if reverse else match["old_label"]
            replacement = match["old_label"] if reverse else match["new_label"]
            source = conn.execute("SELECT display_id FROM source WHERE id = ?", (match["source_id"],)).fetchone()
            if (source is None or source[0] != expected or conn.execute(
                "SELECT 1 FROM source WHERE display_id = ? AND id != ?",
                (replacement, match["source_id"]),
            ).fetchone()):
                raise ValueError("Source labels have changed or a label is now in use. No matches were changed.")
            updates.append((replacement, match["source_id"]))
        conn.executemany("UPDATE source SET display_id = ? WHERE id = ?", updates)
        conn.commit()
    except Exception:
        conn.rollback()
        raise

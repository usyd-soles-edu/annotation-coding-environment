"""CRUD operations for annotation table."""

import re
import sqlite3
import uuid
from collections import OrderedDict
from datetime import datetime, timezone

_SENTENCE_END_RE = re.compile(r'[.!?…]["\')\]”’»]*$')


class AnnotationWriteBusyError(RuntimeError):
    """Raised when an annotation merge cannot acquire SQLite's write lock."""


class AnnotationRestoreConflictError(ValueError):
    """Raised when an annotation cannot be restored because it or its code is gone."""


def _begin_immediate(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if _is_sqlite_lock_contention(exc):
            raise AnnotationWriteBusyError(
                "annotation write lock is busy"
            ) from exc
        raise


def _assert_annotation_restorable(
    conn: sqlite3.Connection, annotation_id: str
) -> None:
    row = conn.execute(
        "SELECT code_id FROM annotation WHERE id = ?",
        (annotation_id,),
    ).fetchone()
    if row is None:
        raise AnnotationRestoreConflictError("this annotation no longer exists.")
    try:
        _assert_code_is_active_leaf(conn, row["code_id"])
    except ValueError as exc:
        raise AnnotationRestoreConflictError("this code is no longer active.") from exc


def _is_sqlite_lock_contention(exc: sqlite3.OperationalError) -> bool:
    error_code = getattr(exc, "sqlite_errorcode", None)
    if error_code is None:
        return False
    return error_code & 0xFF in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}


def _assert_code_is_active_leaf(conn: sqlite3.Connection, code_id: str) -> None:
    row = conn.execute(
        "SELECT kind FROM codebook_code WHERE id = ? AND deleted_at IS NULL",
        (code_id,),
    ).fetchone()
    if row is None or row["kind"] != "code":
        raise ValueError("annotation code_id must reference an active code")


def add_annotation(
    conn: sqlite3.Connection,
    source_id: str,
    coder_id: str,
    code_id: str,
    start_offset: int,
    end_offset: int,
    selected_text: str,
    memo: str | None = None,
    w3c_selector_json: str | None = None,
) -> str:
    _assert_code_is_active_leaf(conn, code_id)
    now = datetime.now(timezone.utc).isoformat()
    annotation_id = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO annotation "
        "(id, source_id, coder_id, code_id, start_offset, end_offset, selected_text, memo, w3c_selector_json, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (annotation_id, source_id, coder_id, code_id, start_offset, end_offset, selected_text, memo, w3c_selector_json, now, now),
    )
    conn.commit()
    return annotation_id


def get_annotations_for_source(
    conn: sqlite3.Connection,
    source_id: str,
    coder_id: str | None = None,
    *,
    offsets_only: bool = False,
) -> list[sqlite3.Row]:
    fields = "id, code_id, start_offset, end_offset" if offsets_only else "*"
    sql = f"SELECT {fields} FROM annotation WHERE source_id = ? AND deleted_at IS NULL"
    params: tuple = (source_id,)
    if coder_id is not None:
        sql += " AND coder_id = ?"
        params += (coder_id,)
    sql += " ORDER BY start_offset"
    return conn.execute(sql, params).fetchall()


def get_annotations_for_code(
    conn: sqlite3.Connection,
    code_id: str,
    coder_id: str | None = None,
) -> list[sqlite3.Row]:
    """Return all non-deleted annotations for a code across all sources.

    Results include source.display_id and are ordered by
    source.sort_order then annotation.start_offset.
    """
    sql = (
        "SELECT a.*, s.display_id, s.sort_order "
        "FROM annotation a JOIN source s ON a.source_id = s.id "
        "WHERE a.code_id = ? AND a.deleted_at IS NULL"
    )
    params: tuple = (code_id,)
    if coder_id is not None:
        sql += " AND a.coder_id = ?"
        params += (coder_id,)
    sql += " ORDER BY s.sort_order, a.start_offset"
    return conn.execute(sql, params).fetchall()


def list_annotations(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM annotation WHERE deleted_at IS NULL"
    ).fetchall()


def delete_annotation(conn: sqlite3.Connection, annotation_id: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "UPDATE annotation SET deleted_at = ? WHERE id = ?",
        (now, annotation_id),
    )
    conn.commit()


def undelete_annotation(conn: sqlite3.Connection, annotation_id: str) -> None:
    _begin_immediate(conn)
    try:
        _assert_annotation_restorable(conn, annotation_id)
        conn.execute(
            "UPDATE annotation SET deleted_at = NULL WHERE id = ?",
            (annotation_id,),
        )
        conn.commit()
    except sqlite3.OperationalError as exc:
        conn.rollback()
        if _is_sqlite_lock_contention(exc):
            raise AnnotationWriteBusyError(
                "annotation write lock is busy"
            ) from exc
        raise
    except Exception:
        conn.rollback()
        raise


def get_annotation_counts_by_source(conn: sqlite3.Connection, coder_id: str | None = None) -> dict[str, int]:
    """Return {source_id: count} of non-deleted annotations."""
    if coder_id is not None:
        rows = conn.execute(
            "SELECT source_id, COUNT(*) AS cnt FROM annotation "
            "WHERE deleted_at IS NULL AND coder_id = ? GROUP BY source_id",
            (coder_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT source_id, COUNT(*) AS cnt FROM annotation "
            "WHERE deleted_at IS NULL GROUP BY source_id",
        ).fetchall()
    return {r["source_id"]: r["cnt"] for r in rows}


def get_annotation_counts_by_code(conn: sqlite3.Connection, coder_id: str | None = None) -> dict[str, int]:
    """Return {code_id: count} of non-deleted annotations."""
    if coder_id is not None:
        rows = conn.execute(
            "SELECT code_id, COUNT(*) AS cnt FROM annotation "
            "WHERE deleted_at IS NULL AND coder_id = ? GROUP BY code_id",
            (coder_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT code_id, COUNT(*) AS cnt FROM annotation "
            "WHERE deleted_at IS NULL GROUP BY code_id",
        ).fetchall()
    return {r["code_id"]: r["cnt"] for r in rows}


def compact_deleted(conn: sqlite3.Connection) -> int:
    cursor = conn.execute("DELETE FROM annotation WHERE deleted_at IS NOT NULL")
    conn.commit()
    return cursor.rowcount


def add_annotation_merging(
    conn: sqlite3.Connection,
    source_id: str,
    coder_id: str,
    code_id: str,
    start_offset: int,
    end_offset: int,
    selected_text: str,
) -> tuple[str, list[str]]:
    """Create an annotation, merging any existing same-code annotations that
    overlap or touch the new range.

    Returns (new_annotation_id, replaced_ids). replaced_ids is the list of
    soft-deleted annotation ids merged into the new one; empty if no merge.

    Overlap-or-touch: existing.end_offset >= new.start_offset AND
    existing.start_offset <= new.end_offset. Only same code_id + coder_id +
    not-soft-deleted annotations are merged.

    For merges, selected_text is re-sliced from source.content_text for the
    full union range. Caller does not need to pass the union text.

    Atomic: all soft-deletes + insert run in one transaction; rollback on error.
    """
    _begin_immediate(conn)

    try:
        _assert_code_is_active_leaf(conn, code_id)
        candidates = conn.execute(
            "SELECT id, start_offset, end_offset FROM annotation "
            "WHERE source_id = ? AND coder_id = ? AND code_id = ? "
            "AND deleted_at IS NULL",
            (source_id, coder_id, code_id),
        ).fetchall()

        overlapping = [
            r for r in candidates
            if r["end_offset"] >= start_offset and r["start_offset"] <= end_offset
        ]
        non_overlapping = [
            r for r in candidates
            if not (r["end_offset"] >= start_offset and r["start_offset"] <= end_offset)
        ]

        source_text: str | None = None
        if non_overlapping:
            source_row = conn.execute(
                "SELECT content_text FROM source_content WHERE source_id = ?",
                (source_id,),
            ).fetchone()
            if source_row is None:
                raise ValueError(f"source {source_id} not found")
            source_text = source_row["content_text"]
            for r in non_overlapping:
                if r["end_offset"] < start_offset:
                    left_end = r["end_offset"]
                    gap = source_text[left_end:start_offset]
                    left_text = source_text[r["start_offset"]:left_end]
                else:
                    left_end = end_offset
                    gap = source_text[left_end:r["start_offset"]]
                    left_text = source_text[start_offset:left_end]
                # Merge same-code sentences separated only by inline horizontal
                # whitespace (spaces/tabs) after sentence-ending punctuation;
                # keep separate words in a sentence and paragraph breaks separate.
                if (
                    gap
                    and all(ch in " \t" for ch in gap)
                    and _SENTENCE_END_RE.search(left_text)
                ):
                    overlapping.append(r)

        now = datetime.now(timezone.utc).isoformat()
        new_id = uuid.uuid4().hex
        replaced_ids = [r["id"] for r in overlapping]

        union_start = start_offset
        union_end = end_offset
        annotation_text = selected_text
        if overlapping:
            union_start = min(
                start_offset, *(r["start_offset"] for r in overlapping)
            )
            union_end = max(
                end_offset, *(r["end_offset"] for r in overlapping)
            )
            if source_text is None:
                source_row = conn.execute(
                    "SELECT content_text FROM source_content WHERE source_id = ?",
                    (source_id,),
                ).fetchone()
                if source_row is None:
                    raise ValueError(f"source {source_id} not found")
                source_text = source_row["content_text"]
            annotation_text = source_text[union_start:union_end]

        for rid in replaced_ids:
            conn.execute(
                "UPDATE annotation SET deleted_at = ? WHERE id = ?",
                (now, rid),
            )
        conn.execute(
            "INSERT INTO annotation "
            "(id, source_id, coder_id, code_id, start_offset, end_offset, "
            "selected_text, memo, w3c_selector_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)",
            (
                new_id,
                source_id,
                coder_id,
                code_id,
                union_start,
                union_end,
                annotation_text,
                now,
                now,
            ),
        )
        conn.commit()
    except sqlite3.OperationalError as exc:
        conn.rollback()
        if _is_sqlite_lock_contention(exc):
            raise AnnotationWriteBusyError(
                "annotation write lock is busy"
            ) from exc
        raise
    except Exception:
        conn.rollback()
        raise

    return new_id, replaced_ids


def reverse_merge_add(
    conn: sqlite3.Connection,
    merged_id: str,
    replaced_ids: list[str],
) -> None:
    """Atomically reverse a merge-add: soft-delete the merged row and
    undelete each replaced original, in a single transaction.

    Used by the /api/undo route. The per-call delete_annotation /
    undelete_annotation helpers each commit independently, which would
    leave the DB in a partially-undone state if an error occurred
    mid-sequence. This function commits once.
    """
    now = datetime.now(timezone.utc).isoformat()
    _begin_immediate(conn)
    try:
        for rid in replaced_ids:
            _assert_annotation_restorable(conn, rid)
        conn.execute(
            "UPDATE annotation SET deleted_at = ? WHERE id = ?",
            (now, merged_id),
        )
        for rid in replaced_ids:
            conn.execute(
                "UPDATE annotation SET deleted_at = NULL WHERE id = ?",
                (rid,),
            )
        conn.commit()
    except sqlite3.OperationalError as exc:
        conn.rollback()
        if _is_sqlite_lock_contention(exc):
            raise AnnotationWriteBusyError(
                "annotation write lock is busy"
            ) from exc
        raise
    except Exception:
        conn.rollback()
        raise


def replay_merge_add(
    conn: sqlite3.Connection,
    merged_id: str,
    replaced_ids: list[str],
) -> None:
    """Atomically replay a previously-undone merge-add: undelete the merged
    row and soft-delete each original again, in a single transaction.

    Used by the /api/redo route. See reverse_merge_add for the
    atomicity rationale.
    """
    now = datetime.now(timezone.utc).isoformat()
    _begin_immediate(conn)
    try:
        _assert_annotation_restorable(conn, merged_id)
        conn.execute(
            "UPDATE annotation SET deleted_at = NULL WHERE id = ?",
            (merged_id,),
        )
        for rid in replaced_ids:
            conn.execute(
                "UPDATE annotation SET deleted_at = ? WHERE id = ?",
                (now, rid),
            )
        conn.commit()
    except sqlite3.OperationalError as exc:
        conn.rollback()
        if _is_sqlite_lock_contention(exc):
            raise AnnotationWriteBusyError(
                "annotation write lock is busy"
            ) from exc
        raise
    except Exception:
        conn.rollback()
        raise


def get_code_view_data(
    conn: sqlite3.Connection,
    code_id: str,
    coder_id: str,
) -> dict | None:
    """Return everything the /code/{id}/view page needs in one pass.

    Computes each relevant source's text length once via SQL LENGTH().
    Returns None if the code doesn't exist in the codebook.
    """
    code_row = conn.execute(
        "SELECT id, name, colour, parent_id, definition FROM codebook_code "
        "WHERE id = ? AND kind = 'code' AND deleted_at IS NULL",
        (code_id,),
    ).fetchone()
    if code_row is None:
        return None

    total_sources = conn.execute("SELECT COUNT(*) FROM source").fetchone()[0]
    folders = [
        {"id": r["id"], "name": r["name"]}
        for r in conn.execute(
            "SELECT id, name FROM codebook_code "
            "WHERE deleted_at IS NULL AND kind = 'folder' "
            "ORDER BY sort_order"
        ).fetchall()
    ]

    # GROUP BY keeps LENGTH at one evaluation per relevant source instead of
    # letting SQLite flatten the expression into the per-annotation join.
    rows = conn.execute(
        """
        WITH source_lengths AS (
            SELECT sc.source_id, LENGTH(sc.content_text) AS source_length
            FROM source_content sc
            WHERE sc.source_id IN (
                SELECT source_id FROM annotation
                WHERE code_id = ? AND coder_id = ? AND deleted_at IS NULL
            )
            GROUP BY sc.source_id
        )
        SELECT a.id           AS ann_id,
               a.start_offset AS start_offset,
               a.end_offset   AS end_offset,
               a.selected_text AS selected_text,
               s.id           AS source_id,
               s.display_id   AS display_id,
               s.sort_order   AS sort_order,
               sl.source_length AS source_length
        FROM annotation a
        JOIN source s         ON a.source_id = s.id
        JOIN source_lengths sl ON sl.source_id = s.id
        WHERE a.code_id = ?
          AND a.coder_id = ?
          AND a.deleted_at IS NULL
        ORDER BY s.sort_order, a.start_offset
        """,
        (code_id, coder_id, code_id, coder_id),
    ).fetchall()

    groups: OrderedDict = OrderedDict()
    for r in rows:
        sid = r["source_id"]
        if sid not in groups:
            groups[sid] = {
                "idx": r["sort_order"],  # source's 1-based project sort_order (see source.add_source)
                "display_id": r["display_id"],
                "name": r["display_id"],
                "count": 0,
                "excerpts": [],
            }
        src_entry = groups[sid]
        src_entry["count"] += 1
        src_length = r["source_length"] or 1
        pos_pct = 100.0 * r["start_offset"] / src_length
        width_pct = 100.0 * (r["end_offset"] - r["start_offset"]) / src_length
        src_entry["excerpts"].append({
            "id": r["ann_id"],
            "start": r["start_offset"],
            "end": r["end_offset"],
            "pos_pct": round(pos_pct, 3),
            "width_pct": round(width_pct, 3),
            "text": r["selected_text"] or "",
        })

    sources = list(groups.values())

    return {
        "code": {
            "id": code_row["id"],
            "name": code_row["name"],
            "colour": code_row["colour"],
            "parent_id": code_row["parent_id"],
            "definition": code_row["definition"],
        },
        "folders": folders,
        "stats": {
            "excerpts": len(rows),
            "sources_with_hits": len(groups),
            "total_sources": total_sources,
        },
        "sources": sources,
    }

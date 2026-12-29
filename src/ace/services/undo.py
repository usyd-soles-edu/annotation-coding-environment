"""Project-scoped global undo/redo manager.

Stacks live in app.state.undo_managers[project_path] (one per open project).
In-memory only; lost on app exit.

Each entry is a typed UndoEntry. Each op has a (undo_handler, redo_handler)
pair registered in `_HANDLERS`. Handlers take the full UndoEntry (so the
flag-toggle handler can read `entry.source_id` without it being duplicated
into the payload) and return `(description, flash_annotation_id | None)`.

Descriptions are computed at undo/redo time so they reflect current entity
names — if a code was renamed since the op was recorded, the description
uses the current name.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ace.models.codebook import code_name as _code_name
from typing import Callable, Literal

logger = logging.getLogger(__name__)


OpType = Literal[
    "annotation_add",
    "annotation_delete",
    "annotation_merge_add",
    "code_add",
    "code_delete",
    "code_rename",
    "code_recolour",
    "code_definition_update",
    "code_metadata_update",
    "code_reorder",
    "flag_toggle",
    "codebook_import",
    "source_navigation",
    # NEW for v7 folder model:
    "code_create_folder",
    "code_move_parent",
    "code_indent_promote_to_folder",
    "code_delete_folder_cascade",
    "code_convert_to_folder",
]

CODEBOOK_OPS = frozenset({
    "code_add",
    "code_delete",
    "code_rename",
    "code_recolour",
    "code_definition_update",
    "code_metadata_update",
    "code_reorder",
    "codebook_import",
    "code_create_folder",
    "code_move_parent",
    "code_indent_promote_to_folder",
    "code_delete_folder_cascade",
    "code_convert_to_folder",
})


@dataclass
class UndoEntry:
    op: OpType
    source_id: str | None = None
    payload: dict = field(default_factory=dict)


HandlerResult = tuple[str, str | None]
Handler = Callable[["object", UndoEntry], HandlerResult]


class UndoManager:
    MAX_HISTORY = 500

    def __init__(self) -> None:
        self.undo_stack: list[UndoEntry] = []
        self.redo_stack: list[UndoEntry] = []

    def _push(self, entry: UndoEntry) -> None:
        self.undo_stack.append(entry)
        if len(self.undo_stack) > self.MAX_HISTORY:
            del self.undo_stack[:-self.MAX_HISTORY]
        self.redo_stack.clear()

    def record_add(self, source_id: str, annotation_id: str) -> None:
        self._push(UndoEntry(
            op="annotation_add",
            source_id=source_id,
            payload={"annotation_id": annotation_id},
        ))

    def record_delete(self, source_id: str, annotation_id: str) -> None:
        self._push(UndoEntry(
            op="annotation_delete",
            source_id=source_id,
            payload={"annotation_id": annotation_id},
        ))

    def record_merge_add(
        self, source_id: str, new_annotation_id: str, replaced_ids: list[str]
    ) -> None:
        self._push(UndoEntry(
            op="annotation_merge_add",
            source_id=source_id,
            payload={
                "annotation_id": new_annotation_id,
                "replaced_ids": list(replaced_ids),
            },
        ))

    def record_code_add(self, code_id: str) -> None:
        self._push(UndoEntry(op="code_add", payload={"code_id": code_id}))

    def record_code_delete(
        self,
        code_id: str,
        affected_annotation_ids: list[str],
        prev_parent_id: str | None = None,
        prev_sort_order: int = 0,
        children_lifted_ids: list[str] | None = None,
    ) -> None:
        self._push(UndoEntry(
            op="code_delete",
            payload={
                "code_id": code_id,
                "affected_annotation_ids": list(affected_annotation_ids),
                "prev_parent_id": prev_parent_id,
                "prev_sort_order": prev_sort_order,
                "children_lifted_ids": list(children_lifted_ids or []),
            },
        ))

    def record_code_rename(self, code_id: str, prev_name: str, new_name: str) -> None:
        self._push(UndoEntry(
            op="code_rename",
            payload={"code_id": code_id, "prev_name": prev_name, "new_name": new_name},
        ))

    def record_code_recolour(self, code_id: str, prev_colour: str, new_colour: str) -> None:
        self._push(UndoEntry(
            op="code_recolour",
            payload={"code_id": code_id, "prev_colour": prev_colour, "new_colour": new_colour},
        ))

    def record_code_definition_update(
        self,
        code_id: str,
        prev_definition: str | None,
        new_definition: str | None,
    ) -> None:
        self._push(UndoEntry(
            op="code_definition_update",
            payload={
                "code_id": code_id,
                "prev_definition": prev_definition,
                "new_definition": new_definition,
            },
        ))

    def record_code_metadata_update(
        self,
        code_id: str,
        prev_name: str,
        new_name: str,
        prev_definition: str | None,
        new_definition: str | None,
    ) -> None:
        self._push(UndoEntry(
            op="code_metadata_update",
            payload={
                "code_id": code_id,
                "prev_name": prev_name,
                "new_name": new_name,
                "prev_definition": prev_definition,
                "new_definition": new_definition,
            },
        ))

    def record_code_convert_to_folder(
        self,
        code_id: str,
        prev_colour: str,
        prev_chord: str | None,
        prev_definition: str | None,
        child_code_id: str | None,
        annotation_ids: list[str],
    ) -> None:
        self._push(UndoEntry(
            op="code_convert_to_folder",
            payload={
                "code_id": code_id,
                "prev_colour": prev_colour,
                "prev_chord": prev_chord,
                "prev_definition": prev_definition,
                "child_code_id": child_code_id,
                "annotation_ids": list(annotation_ids),
            },
        ))

    def record_code_reorder(
        self, prev: list[tuple[str, int]], new: list[tuple[str, int]]
    ) -> None:
        self._push(UndoEntry(
            op="code_reorder",
            payload={"prev": list(prev), "new": list(new)},
        ))

    def record_flag_toggle(self, source_id: str, coder_id: str, prev_flagged: bool) -> None:
        # coder_id is captured so the inverse hits the same coder's row even
        # in a project with multiple coders assigned to the same source.
        self._push(UndoEntry(
            op="flag_toggle",
            source_id=source_id,
            payload={"coder_id": coder_id, "prev_flagged": bool(prev_flagged)},
        ))

    def record_navigation(self, from_source_id: str, to_source_id: str) -> None:
        self._push(UndoEntry(
            op="source_navigation",
            source_id=to_source_id,
            payload={"from_source_id": from_source_id, "to_source_id": to_source_id},
        ))

    def record_codebook_import(
        self, imported_code_ids: list[str], created_folder_ids: list[str]
    ) -> None:
        self._push(UndoEntry(
            op="codebook_import",
            payload={
                "imported_code_ids": list(imported_code_ids),
                "created_folder_ids": list(created_folder_ids),
            },
        ))

    def record_create_folder(self, folder_id: str) -> None:
        self._push(UndoEntry(
            op="code_create_folder",
            payload={"folder_id": folder_id},
        ))

    def record_move_parent(
        self,
        code_id: str,
        prev_parent_id: str | None,
        new_parent_id: str | None,
        prev_source_ordering: list[tuple[str, int]],
        prev_dest_ordering: list[tuple[str, int]],
        new_source_ordering: list[tuple[str, int]] | None = None,
        new_dest_ordering: list[tuple[str, int]] | None = None,
    ) -> None:
        """Record a parent change.

        Both source-scope and dest-scope orderings are snapshotted in full
        so undo can restore sibling sort_orders that move_code_to_parent
        renumbered when it placed the moved code at MAX(sort_order)+1.

        `prev_source_ordering` / `prev_dest_ordering` — list of (id, sort_order)
        pairs captured BEFORE the move.
        """
        self._push(UndoEntry(
            op="code_move_parent",
            payload={
                "code_id": code_id,
                "prev_parent_id": prev_parent_id,
                "new_parent_id": new_parent_id,
                "prev_source_ordering": list(prev_source_ordering),
                "prev_dest_ordering": list(prev_dest_ordering),
                "new_source_ordering": list(new_source_ordering or []),
                "new_dest_ordering": list(new_dest_ordering or []),
            },
        ))

    def record_indent_promote_to_folder(
        self,
        folder_id: str,
        code_ids: list[str],
        prev_sort_orders: list[int],
        prev_parent_id: str | None = None,
    ) -> None:
        self._push(UndoEntry(
            op="code_indent_promote_to_folder",
            payload={
                "folder_id": folder_id,
                "code_ids": list(code_ids),
                "prev_sort_orders": list(prev_sort_orders),
                "prev_parent_id": prev_parent_id,
            },
        ))

    def record_delete_folder_cascade(
        self,
        folder_id: str,
        child_ids: list[str],
        annotation_ids: list[str],
    ) -> None:
        self._push(UndoEntry(
            op="code_delete_folder_cascade",
            payload={
                "folder_id": folder_id,
                "child_ids": list(child_ids),
                "annotation_ids": list(annotation_ids),
            },
        ))

    def can_undo(self) -> bool:
        return bool(self.undo_stack)

    def can_redo(self) -> bool:
        return bool(self.redo_stack)

    def _replay(self, conn, entry: UndoEntry, direction: int) -> dict:
        from ace.models.annotation import AnnotationRestoreConflictError
        from ace.models.codebook_invariants import InvariantError

        try:
            handler = _HANDLERS[entry.op][direction]
            description, flash_id = handler(conn, entry)
        except (AnnotationRestoreConflictError, InvariantError):
            # Drop stale entries whose annotation or code is permanently gone
            # so they don't block earlier valid entries on the stack.
            logger.warning("%s skipped stale %s entry",
                           "undo" if direction == 0 else "redo", entry.op)
            raise
        except Exception:
            # Re-push so the user can retry after fixing whatever went wrong.
            (self.undo_stack if direction == 0 else self.redo_stack).append(entry)
            logger.exception("%s handler for %s failed",
                             "undo" if direction == 0 else "redo", entry.op)
            raise
        prefix = "Undone" if direction == 0 else "Redone"
        return {
            "operation": entry.op,
            "annotation_id": (
                entry.payload.get("annotation_id")
                if entry.op in {"annotation_add", "annotation_delete", "annotation_merge_add"}
                else None
            ),
            "description": f"{prefix}: {description}",
            "notification": _notification_for(entry.op, direction),
            "source_id": entry.source_id,
            "flash_annotation_id": flash_id,
            "codebook_changed": entry.op in CODEBOOK_OPS,
            "codebook_op": entry.op if entry.op in CODEBOOK_OPS else None,
            "codebook_payload": dict(entry.payload) if entry.op in CODEBOOK_OPS else {},
            "undo_direction": direction,
        }

    def undo(self, conn) -> dict | None:
        if not self.undo_stack:
            return None
        entry = self.undo_stack.pop()
        result = self._replay(conn, entry, direction=0)
        self.redo_stack.append(entry)
        return result

    def redo(self, conn) -> dict | None:
        if not self.redo_stack:
            return None
        entry = self.redo_stack.pop()
        result = self._replay(conn, entry, direction=1)
        self.undo_stack.append(entry)
        return result


# ---------------------------------------------------------------------------
# Description helpers (run at replay time, reflect current entity names)
# ---------------------------------------------------------------------------


def _source_display_id(conn, source_id: str) -> str:
    row = conn.execute(
        "SELECT display_id FROM source WHERE id = ?", (source_id,)
    ).fetchone()
    return row["display_id"] if row else "(unknown source)"


def _annotation_code_and_source(conn, annotation_id: str) -> tuple[str, str]:
    row = conn.execute(
        "SELECT code_id, source_id FROM annotation WHERE id = ?",
        (annotation_id,),
    ).fetchone()
    if not row:
        return "(unknown code)", "(unknown source)"
    return _code_name(conn, row["code_id"]), _source_display_id(conn, row["source_id"])


# ---------------------------------------------------------------------------
# Op handlers — each returns (description, flash_annotation_id_or_None).
# Flash_id is set only when the op restored an annotation (so the client
# can briefly highlight it after the swap settles).
# ---------------------------------------------------------------------------


def _undo_annotation_add(conn, entry):
    from ace.models.annotation import delete_annotation
    code_name, src = _annotation_code_and_source(conn, entry.payload["annotation_id"])
    delete_annotation(conn, entry.payload["annotation_id"])
    return f"applied '{code_name}' on {src}", None


def _redo_annotation_add(conn, entry):
    from ace.models.annotation import undelete_annotation
    undelete_annotation(conn, entry.payload["annotation_id"])
    code_name, src = _annotation_code_and_source(conn, entry.payload["annotation_id"])
    return f"applied '{code_name}' on {src}", entry.payload["annotation_id"]


def _undo_annotation_delete(conn, entry):
    from ace.models.annotation import undelete_annotation
    undelete_annotation(conn, entry.payload["annotation_id"])
    code_name, src = _annotation_code_and_source(conn, entry.payload["annotation_id"])
    return f"removed '{code_name}' from {src}", entry.payload["annotation_id"]


def _redo_annotation_delete(conn, entry):
    from ace.models.annotation import delete_annotation
    code_name, src = _annotation_code_and_source(conn, entry.payload["annotation_id"])
    delete_annotation(conn, entry.payload["annotation_id"])
    return f"removed '{code_name}' from {src}", None


def _undo_annotation_merge_add(conn, entry):
    from ace.models.annotation import reverse_merge_add
    code_name, src = _annotation_code_and_source(conn, entry.payload["annotation_id"])
    reverse_merge_add(conn, entry.payload["annotation_id"], entry.payload["replaced_ids"])
    return f"merged annotations on {src} (code '{code_name}')", None


def _redo_annotation_merge_add(conn, entry):
    from ace.models.annotation import replay_merge_add
    replay_merge_add(conn, entry.payload["annotation_id"], entry.payload["replaced_ids"])
    code_name, src = _annotation_code_and_source(conn, entry.payload["annotation_id"])
    return f"merged annotations on {src} (code '{code_name}')", entry.payload["annotation_id"]


def _undo_code_add(conn, entry):
    from ace.models.codebook import delete_code
    code_name = _code_name(conn, entry.payload["code_id"])
    # Linear-undo invariant: any annotations made with this code are later
    # entries on the stack and have already been undone, so the cascade is
    # a no-op.
    delete_code(conn, entry.payload["code_id"])
    return f"added code '{code_name}'", None


def _redo_code_add(conn, entry):
    from ace.models.codebook import restore_code
    restore_code(conn, entry.payload["code_id"], [])
    code_name = _code_name(conn, entry.payload["code_id"])
    return f"added code '{code_name}'", None


def _undo_code_delete(conn, entry):
    from ace.models.codebook import _PARENT_UNSET, restore_code
    affected = entry.payload["affected_annotation_ids"]
    children_lifted = entry.payload.get("children_lifted_ids", [])
    prev_parent = (
        entry.payload["prev_parent_id"]
        if "prev_parent_id" in entry.payload
        else _PARENT_UNSET
    )
    prev_sort_order = entry.payload.get("prev_sort_order")
    restore_code(
        conn,
        entry.payload["code_id"],
        affected,
        children_lifted,
        parent_id=prev_parent,
        sort_order=prev_sort_order,
    )
    code_name = _code_name(conn, entry.payload["code_id"])
    suffix = f" ({len(affected)} annotations restored)" if affected else ""
    flash_id = affected[0] if affected else None
    return f"deleted '{code_name}'{suffix}", flash_id


def _redo_code_delete(conn, entry):
    from ace.models.codebook import delete_code
    code_name = _code_name(conn, entry.payload["code_id"])
    # delete_code now returns (annotation_ids, children_lifted_ids); we
    # discard both because the recorded payload matches the linear-undo
    # state at the time the entry was first pushed.
    delete_code(conn, entry.payload["code_id"])
    return f"deleted '{code_name}'", None


def _set_code_field(conn, code_id: str, column: str, value) -> None:
    # column is always a hard-coded literal from the call site below — not
    # user input — so f-string interpolation is safe here.
    conn.execute(f"UPDATE codebook_code SET {column} = ? WHERE id = ?", (value, code_id))
    conn.commit()


def _undo_code_rename(conn, entry):
    _set_code_field(conn, entry.payload["code_id"], "name", entry.payload["prev_name"])
    return f"renamed '{entry.payload['new_name']}' back to '{entry.payload['prev_name']}'", None


def _redo_code_rename(conn, entry):
    _set_code_field(conn, entry.payload["code_id"], "name", entry.payload["new_name"])
    return f"renamed '{entry.payload['prev_name']}' to '{entry.payload['new_name']}'", None


def _undo_code_recolour(conn, entry):
    _set_code_field(conn, entry.payload["code_id"], "colour", entry.payload["prev_colour"])
    return f"code '{_code_name(conn, entry.payload['code_id'])}' colour reverted", None


def _redo_code_recolour(conn, entry):
    _set_code_field(conn, entry.payload["code_id"], "colour", entry.payload["new_colour"])
    return f"code '{_code_name(conn, entry.payload['code_id'])}' recoloured", None


def _undo_code_definition_update(conn, entry):
    _set_code_field(
        conn,
        entry.payload["code_id"],
        "definition",
        entry.payload.get("prev_definition"),
    )
    return f"definition for '{_code_name(conn, entry.payload['code_id'])}'", None


def _redo_code_definition_update(conn, entry):
    _set_code_field(
        conn,
        entry.payload["code_id"],
        "definition",
        entry.payload.get("new_definition"),
    )
    return f"definition for '{_code_name(conn, entry.payload['code_id'])}'", None


def _set_code_metadata(conn, entry, *, use_new: bool) -> None:
    p = entry.payload
    prefix = "new" if use_new else "prev"
    try:
        conn.execute(
            "UPDATE codebook_code SET name = ?, definition = ? WHERE id = ?",
            (p[f"{prefix}_name"], p.get(f"{prefix}_definition"), p["code_id"]),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _undo_code_metadata_update(conn, entry):
    _set_code_metadata(conn, entry, use_new=False)
    return f"details for '{entry.payload['prev_name']}'", None


def _redo_code_metadata_update(conn, entry):
    _set_code_metadata(conn, entry, use_new=True)
    return f"details for '{entry.payload['new_name']}'", None


def _move_annotations_to_code(
    conn,
    annotation_ids: list[str],
    code_id: str,
) -> None:
    if not annotation_ids:
        return
    placeholders = ",".join("?" * len(annotation_ids))
    conn.execute(
        f"UPDATE annotation SET code_id = ? WHERE id IN ({placeholders})",
        [code_id, *annotation_ids],
    )


def _undo_code_convert_to_folder(conn, entry):
    p = entry.payload
    now = datetime.now(timezone.utc).isoformat()
    try:
        if p["child_code_id"] is not None:
            conn.execute(
                "UPDATE codebook_code SET deleted_at = ? WHERE id = ?",
                (now, p["child_code_id"]),
            )
        conn.execute(
            "UPDATE codebook_code "
            "SET kind = 'code', colour = ?, chord = ?, definition = ? "
            "WHERE id = ?",
            (
                p["prev_colour"],
                p.get("prev_chord"),
                p.get("prev_definition"),
                p["code_id"],
            ),
        )
        _move_annotations_to_code(conn, p["annotation_ids"], p["code_id"])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return f"converted '{_code_name(conn, p['code_id'])}' to folder", None


def _redo_code_convert_to_folder(conn, entry):
    p = entry.payload
    try:
        conn.execute(
            "UPDATE codebook_code "
            "SET kind = 'folder', colour = '', chord = NULL, definition = NULL "
            "WHERE id = ?",
            (p["code_id"],),
        )
        if p["child_code_id"] is not None:
            conn.execute(
                "UPDATE codebook_code SET deleted_at = NULL, definition = ? WHERE id = ?",
                (p.get("prev_definition"), p["child_code_id"]),
            )
            _move_annotations_to_code(conn, p["annotation_ids"], p["child_code_id"])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return "converted code to folder", None


def _apply_reorder(conn, ordering: list[tuple[str, int]]) -> None:
    try:
        for code_id, sort_order in ordering:
            conn.execute(
                "UPDATE codebook_code SET sort_order = ? WHERE id = ?",
                (sort_order, code_id),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def _undo_code_reorder(conn, entry):
    _apply_reorder(conn, entry.payload["prev"])
    return "code order", None


def _redo_code_reorder(conn, entry):
    _apply_reorder(conn, entry.payload["new"])
    return "code order", None


def _set_flag(conn, source_id: str, coder_id: str, flagged: bool) -> str:
    from ace.models.assignment import set_flagged
    set_flagged(conn, source_id, coder_id, flagged)
    return _source_display_id(conn, source_id)


def _undo_flag_toggle(conn, entry):
    src = _set_flag(
        conn, entry.source_id, entry.payload["coder_id"], entry.payload["prev_flagged"]
    )
    return f"flag on {src}", None


def _redo_flag_toggle(conn, entry):
    src = _set_flag(
        conn, entry.source_id, entry.payload["coder_id"], not entry.payload["prev_flagged"]
    )
    return f"flag on {src}", None


def _undo_source_navigation(conn, entry):
    entry.source_id = entry.payload["from_source_id"]
    src = _source_display_id(conn, entry.source_id)
    return f"navigation to {src}", None


def _redo_source_navigation(conn, entry):
    entry.source_id = entry.payload["to_source_id"]
    src = _source_display_id(conn, entry.source_id)
    return f"navigation to {src}", None


def _undo_codebook_import(conn, entry):
    from ace.models.codebook import _delete_code_no_commit
    ids = entry.payload["imported_code_ids"]
    try:
        conn.execute("BEGIN IMMEDIATE")
        for cid in ids:
            # Linear undo guarantees there are no annotations on freshly
            # imported codes. Delete codes before their new parent folders.
            _delete_code_no_commit(conn, cid)
        for fid in reversed(entry.payload["created_folder_ids"]):
            _delete_code_no_commit(conn, fid)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    n = len(ids)
    return f"imported {n} code{'s' if n != 1 else ''}", None


def _redo_codebook_import(conn, entry):
    from ace.models.codebook import _restore_code_no_commit
    ids = entry.payload["imported_code_ids"]
    try:
        conn.execute("BEGIN IMMEDIATE")
        for fid in entry.payload["created_folder_ids"]:
            _restore_code_no_commit(conn, fid, [])
        for cid in ids:
            _restore_code_no_commit(conn, cid, [])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    n = len(ids)
    return f"imported {n} code{'s' if n != 1 else ''}", None


# ---------------------------------------------------------------------------
# Folder-tree op handlers (v7).
# ---------------------------------------------------------------------------


def _undo_create_folder(conn, entry):
    fid = entry.payload["folder_id"]
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("UPDATE codebook_code SET deleted_at = ? WHERE id = ?", (now, fid))
    conn.commit()
    name = conn.execute("SELECT name FROM codebook_code WHERE id = ?", (fid,)).fetchone()
    return (f"Removed folder {name[0]!r}" if name else "Removed folder", None)


def _redo_create_folder(conn, entry):
    from ace.models.codebook import restore_code
    fid = entry.payload["folder_id"]
    restore_code(conn, fid, [])
    name = conn.execute("SELECT name FROM codebook_code WHERE id = ?", (fid,)).fetchone()
    return (f"Restored folder {name[0]!r}" if name else "Restored folder", None)


def _undo_move_parent(conn, entry):
    """Restore parent_id AND every sibling's sort_order in both scopes.

    Wrapped in BEGIN IMMEDIATE + invariant checks so stale moves after edits
    in another ACE instance cannot introduce cycles or mutate deleted rows.
    """
    from ace.models.codebook_invariants import (
        InvariantError,
        assert_no_cycle,
        assert_parent_is_folder_or_root,
    )
    p = entry.payload
    conn.execute("BEGIN IMMEDIATE")
    try:
        active = conn.execute(
            "SELECT 1 FROM codebook_code WHERE id = ? AND deleted_at IS NULL",
            (p["code_id"],),
        ).fetchone()
        if active is None:
            raise InvariantError("item no longer exists")
        assert_parent_is_folder_or_root(conn, p["prev_parent_id"])
        assert_no_cycle(conn, p["code_id"], p["prev_parent_id"])
        # Restore moved code's parent_id (sort_order is restored via the
        # source-ordering update below).
        conn.execute(
            "UPDATE codebook_code SET parent_id = ? WHERE id = ?",
            (p["prev_parent_id"], p["code_id"]),
        )
        # Restore source-scope ordering (siblings move_code_to_parent renumbered)
        for cid, sort_order in p["prev_source_ordering"]:
            conn.execute(
                "UPDATE codebook_code SET sort_order = ? WHERE id = ?",
                (sort_order, cid),
            )
        # Restore destination-scope ordering (siblings shifted by the inserted code)
        for cid, sort_order in p["prev_dest_ordering"]:
            conn.execute(
                "UPDATE codebook_code SET sort_order = ? WHERE id = ?",
                (sort_order, cid),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return ("Moved code back", None)


def _redo_move_parent(conn, entry):
    from ace.models.codebook import _move_code_to_parent_no_commit
    from ace.models.codebook_invariants import InvariantError
    p = entry.payload
    conn.execute("BEGIN IMMEDIATE")
    try:
        active = conn.execute(
            "SELECT 1 FROM codebook_code WHERE id = ? AND deleted_at IS NULL",
            (p["code_id"],),
        ).fetchone()
        if active is None:
            raise InvariantError("item no longer exists")
        _move_code_to_parent_no_commit(conn, p["code_id"], p["new_parent_id"])
        for cid, sort_order in p.get("new_source_ordering", []):
            conn.execute(
                "UPDATE codebook_code SET sort_order = ? WHERE id = ?",
                (sort_order, cid),
            )
        for cid, sort_order in p.get("new_dest_ordering", []):
            conn.execute(
                "UPDATE codebook_code SET sort_order = ? WHERE id = ?",
                (sort_order, cid),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return ("Moved code", None)


def _undo_indent_promote_to_folder(conn, entry):
    """Soft-delete the auto-created folder and lift both codes back to their
    previous parent scope with their original sort_orders."""
    from ace.models.codebook_invariants import (
        assert_no_cycle,
        assert_parent_is_folder_or_root,
    )
    p = entry.payload
    prev_parent_id = p.get("prev_parent_id")
    now = datetime.now(timezone.utc).isoformat()
    conn.execute("BEGIN IMMEDIATE")
    try:
        assert_parent_is_folder_or_root(conn, prev_parent_id)
        for cid in p["code_ids"]:
            active = conn.execute(
                "SELECT 1 FROM codebook_code WHERE id = ? AND deleted_at IS NULL",
                (cid,),
            ).fetchone()
            if active is not None:
                assert_no_cycle(conn, cid, prev_parent_id)
        conn.execute(
            "UPDATE codebook_code SET deleted_at = ? WHERE id = ?",
            (now, p["folder_id"]),
        )
        for cid, prev_sort in zip(p["code_ids"], p["prev_sort_orders"]):
            conn.execute(
                "UPDATE codebook_code SET parent_id = ?, sort_order = ? "
                "WHERE id = ? AND deleted_at IS NULL",
                (prev_parent_id, prev_sort, cid),
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return ("Removed new folder", None)


def _redo_indent_promote_to_folder(conn, entry):
    """Re-create the folder grouping in a single atomic transaction."""
    from ace.models.codebook import (
        _move_code_to_parent_no_commit,
        _restore_code_no_commit,
    )
    from ace.models.codebook_invariants import InvariantError
    p = entry.payload
    conn.execute("BEGIN IMMEDIATE")
    try:
        _restore_code_no_commit(conn, p["folder_id"], [])
        for cid in p["code_ids"]:
            active = conn.execute(
                "SELECT 1 FROM codebook_code WHERE id = ? AND deleted_at IS NULL",
                (cid,),
            ).fetchone()
            if active is None:
                raise InvariantError("item no longer exists")
            _move_code_to_parent_no_commit(conn, cid, p["folder_id"])
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return ("Re-grouped", None)


def _undo_delete_folder_cascade(conn, entry):
    """Restore the folder and re-link children. restore_code handles
    its own try/rollback internally."""
    from ace.models.codebook import restore_code
    p = entry.payload
    restore_code(
        conn,
        code_id=p["folder_id"],
        annotation_ids=p["annotation_ids"],
        children_lifted_ids=p["child_ids"],
    )
    return ("Restored folder", None)


def _redo_delete_folder_cascade(conn, entry):
    from ace.models.codebook import delete_code
    p = entry.payload
    delete_code(conn, p["folder_id"])
    return ("Deleted folder", None)


_NOTIFICATION_LABELS: dict[OpType, str] = {
    "annotation_add": "add code",
    "annotation_delete": "remove code",
    "annotation_merge_add": "merge code",
    "code_add": "add code",
    "code_delete": "delete code",
    "code_rename": "rename code",
    "code_recolour": "change colour",
    "code_definition_update": "edit definition",
    "code_metadata_update": "edit code details",
    "code_convert_to_folder": "convert code",
    "code_reorder": "reorder codes",
    "flag_toggle": "toggle flag",
    "source_navigation": "navigate",
    "codebook_import": "import codebook",
    "code_create_folder": "add folder",
    "code_move_parent": "move code",
    "code_indent_promote_to_folder": "add folder",
    "code_delete_folder_cascade": "delete folder",
}


def _notification_for(op: OpType, direction: int) -> str:
    prefix = "Undid" if direction == 0 else "Redid"
    return f"{prefix} {_NOTIFICATION_LABELS.get(op, 'action')}"


# Single registry of (undo, redo) handler pairs, keyed by op type. Adding a
# new op is one entry here plus one record_* method on UndoManager.
_HANDLERS: dict[OpType, tuple[Handler, Handler]] = {
    "annotation_add":                (_undo_annotation_add,              _redo_annotation_add),
    "annotation_delete":             (_undo_annotation_delete,           _redo_annotation_delete),
    "annotation_merge_add":          (_undo_annotation_merge_add,        _redo_annotation_merge_add),
    "code_add":                      (_undo_code_add,                    _redo_code_add),
    "code_delete":                   (_undo_code_delete,                 _redo_code_delete),
    "code_rename":                   (_undo_code_rename,                 _redo_code_rename),
    "code_recolour":                 (_undo_code_recolour,               _redo_code_recolour),
    "code_definition_update":        (_undo_code_definition_update,      _redo_code_definition_update),
    "code_metadata_update":          (_undo_code_metadata_update,        _redo_code_metadata_update),
    "code_convert_to_folder":        (_undo_code_convert_to_folder,      _redo_code_convert_to_folder),
    "code_reorder":                  (_undo_code_reorder,                _redo_code_reorder),
    "flag_toggle":                   (_undo_flag_toggle,                 _redo_flag_toggle),
    "source_navigation":             (_undo_source_navigation,           _redo_source_navigation),
    "codebook_import":               (_undo_codebook_import,             _redo_codebook_import),
    "code_create_folder":            (_undo_create_folder,               _redo_create_folder),
    "code_move_parent":              (_undo_move_parent,                 _redo_move_parent),
    "code_indent_promote_to_folder": (_undo_indent_promote_to_folder,    _redo_indent_promote_to_folder),
    "code_delete_folder_cascade":    (_undo_delete_folder_cascade,       _redo_delete_folder_cascade),
}

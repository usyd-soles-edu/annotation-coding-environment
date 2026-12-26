"""API routes — JSON/HTMX fragment responses."""

from __future__ import annotations

import asyncio
import json

from fastapi import (
    APIRouter,
    Form,
    HTTPException,
    Request,
)
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    Response,
)

from ace.models.annotation import (
    AnnotationRestoreConflictError,
    AnnotationWriteBusyError,
)
from ace.models.codebook_invariants import InvariantError
from ace.services.shared_source_position import remember_source_position


from ace.services.project_worker import project_operation

router = APIRouter(prefix="/api")

from ace.routes.api_support import (
    _annotation_only_response,
    _build_undo_response,
    _csv_download,
    _get_undo_manager,
    _oob_announce,
    _oob_status,
    _oob_status_undo,
    _project_db,
    _render_full_coding_oob,
    _require_coder,
    _resolve_source_id,
    _with_headers,
    logger,
)


def _annotation_busy_response() -> Response:
    return _with_headers(
        _oob_status(
            "ACE is busy saving another change. Try applying the code again.",
            "err",
        ),
        {"HX-Reswap": "none"},
    )


@router.post("/code/apply")
@project_operation
def annotate(
    request: Request,
    code_id: str = Form(...),
    current_index: int = Form(default=0),
    start_offset: int = Form(default=-1),
    end_offset: int = Form(default=-1),
    selected_text: str = Form(default=""),
):
    """Create an annotation and return updated text panel + annotation list."""
    from ace.models.annotation import AnnotationWriteBusyError, add_annotation_merging

    coder_id = _require_coder(request)

    # If no selection provided, ignore
    if start_offset < 0 or end_offset < 0 or not selected_text:
        return HTMLResponse("", status_code=400)

    with _project_db(request) as conn:
        source_id = _resolve_source_id(conn, coder_id, current_index)
        if source_id is None:
            return HTMLResponse("", status_code=400)
        source_row = conn.execute(
            "SELECT content_text FROM source_content WHERE source_id = ?",
            (source_id,),
        ).fetchone()
        if (
            source_row is None
            or end_offset <= start_offset
            or end_offset > len(source_row["content_text"])
        ):
            return HTMLResponse("", status_code=400)
        # The DOM inserts layout whitespace between sentence spans. Use the
        # validated source slice as the annotation's canonical selected text.
        selected_text = source_row["content_text"][start_offset:end_offset]

        try:
            ann_id, replaced_ids = add_annotation_merging(
                conn, source_id, coder_id, code_id,
                start_offset, end_offset, selected_text,
            )
        except AnnotationWriteBusyError:
            logger.warning("Annotation apply could not acquire the project write lock")
            return _annotation_busy_response()
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        # Record for undo — compound if any existing annotations were merged
        undo = _get_undo_manager(request)
        if replaced_ids:
            undo.record_merge_add(source_id, ann_id, replaced_ids)
        else:
            undo.record_add(source_id, ann_id)

        if replaced_ids:
            status_msg = "Merged code"
        else:
            status_msg = "Added code"
        status_html = _oob_status(status_msg, "ok").body.decode()

        return _annotation_only_response(
            request, conn, coder_id, current_index, ann_id, extra=status_html,
            source_snapshot=(source_id, source_row["content_text"]),
        )


@router.post("/code/delete-annotation")
@project_operation
def delete_annotation_route(
    request: Request,
    annotation_id: str = Form(...),
    current_index: int = Form(default=0),
):
    """Soft-delete an annotation and return updated HTML."""
    from ace.models.annotation import delete_annotation

    coder_id = _require_coder(request)

    with _project_db(request) as conn:
        # Look up source_id from the annotation before deleting
        ann_row = conn.execute(
            "SELECT source_id FROM annotation WHERE id = ?",
            (annotation_id,),
        ).fetchone()
        if ann_row is None:
            return HTMLResponse("", status_code=404)

        source_id = ann_row["source_id"]
        delete_annotation(conn, annotation_id)

        # Record for undo
        undo = _get_undo_manager(request)
        undo.record_delete(source_id, annotation_id)

        return _annotation_only_response(
            request,
            conn,
            coder_id,
            current_index,
            annotation_id,
            _oob_status_undo("Removed code"),
        )


def _undo_conflict_response(
    request: Request,
    conn,
    coder_id: str,
    current_index: int,
    *,
    codebook_mode: str,
    message: str,
) -> Response:
    if codebook_mode == "coding":
        status_html = _oob_status(message, "err").body.decode()
        return HTMLResponse(
            _render_full_coding_oob(
                request, conn, coder_id, current_index, include_sidebar=True,
            ) + status_html
        )
    return _with_headers(_oob_status(message, "err"), {"HX-Reswap": "none"})


@router.post("/undo")
@project_operation
def undo_route(
    request: Request,
    current_index: int = Form(default=0),
    codebook_mode: str = Form(default="coding"),
    current_code_id: str | None = Form(default=None),
):
    """Pop the top entry from the global undo stack and replay its inverse."""
    coder_id = _require_coder(request)

    with _project_db(request) as conn:
        mgr = _get_undo_manager(request)

        # OOB-only responses (no #text-panel content) — tell HTMX to skip the
        # primary swap; otherwise it would replace the text panel with empty.
        no_swap = {"HX-Reswap": "none"}

        if not mgr.can_undo():
            return _with_headers(_oob_status("Nothing to undo", "ok-sticky"), no_swap)

        try:
            result = mgr.undo(conn)
        except AnnotationRestoreConflictError as exc:
            return _undo_conflict_response(
                request, conn, coder_id, current_index,
                codebook_mode=codebook_mode,
                message=f"Cannot undo: {exc}",
            )
        except InvariantError:
            return _undo_conflict_response(
                request, conn, coder_id, current_index,
                codebook_mode=codebook_mode,
                message="Cannot undo: the folder hierarchy changed in another window.",
            )
        except AnnotationWriteBusyError:
            return _with_headers(
                _oob_status("Another window is updating this project. Try again.", "err"),
                no_swap,
            )
        except Exception:
            logger.exception("Undo failed")
            return _with_headers(_oob_status("Undo failed", "err"), no_swap)

        return _build_undo_response(
            request,
            conn,
            coder_id,
            current_index,
            result,
            codebook_mode=codebook_mode,
            current_code_id=current_code_id,
        )


@router.post("/redo")
@project_operation
def redo_route(
    request: Request,
    current_index: int = Form(default=0),
    codebook_mode: str = Form(default="coding"),
    current_code_id: str | None = Form(default=None),
):
    """Pop the top entry from the global redo stack and replay it forward."""
    coder_id = _require_coder(request)

    with _project_db(request) as conn:
        mgr = _get_undo_manager(request)

        no_swap = {"HX-Reswap": "none"}

        if not mgr.can_redo():
            return _with_headers(_oob_status("Nothing to redo", "ok-sticky"), no_swap)

        try:
            result = mgr.redo(conn)
        except AnnotationRestoreConflictError as exc:
            return _undo_conflict_response(
                request, conn, coder_id, current_index,
                codebook_mode=codebook_mode,
                message=f"Cannot redo: {exc}",
            )
        except InvariantError:
            return _undo_conflict_response(
                request, conn, coder_id, current_index,
                codebook_mode=codebook_mode,
                message="Cannot redo: the folder hierarchy changed in another window.",
            )
        except AnnotationWriteBusyError:
            return _with_headers(
                _oob_status("Another window is updating this project. Try again.", "err"),
                no_swap,
            )
        except Exception:
            logger.exception("Redo failed")
            return _with_headers(_oob_status("Redo failed", "err"), no_swap)

        return _build_undo_response(
            request,
            conn,
            coder_id,
            current_index,
            result,
            codebook_mode=codebook_mode,
            current_code_id=current_code_id,
        )


@router.post("/navigation")
@project_operation
def navigation_route(
    request: Request,
    from_index: int = Form(...),
    to_index: int = Form(...),
    note_open: bool = Form(default=False),
    record_undo: bool = Form(default=True),
    history_mode: str = Form(default="push"),
):
    """Record navigation and render the next source for HTMX callers."""
    from ace.routes.pages import _coding_summary, _global_coding_context

    coder_id = _require_coder(request)
    if history_mode not in {"push", "none"}:
        raise HTTPException(status_code=400, detail="invalid navigation history mode")

    with _project_db(request) as conn:
        project_path = request.app.state.project_path
        global_context = request.app.state.coding_context_cache.get(
            project_path,
            coder_id,
            lambda: _global_coding_context(conn, coder_id, project_path),
            refresh=lambda previous, changed: _coding_summary(
                conn, coder_id, previous["total_sources"], previous, changed,
            ),
        )
        assignments = global_context["assignments"]
        if (
            from_index < 0
            or to_index < 0
            or from_index >= len(assignments)
            or to_index >= len(assignments)
        ):
            raise HTTPException(status_code=400, detail="source index out of range")

        if record_undo and from_index != to_index:
            _get_undo_manager(request).record_navigation(
                assignments[from_index]["source_id"],
                assignments[to_index]["source_id"],
            )

        if request.headers.get("HX-Request") == "true":
            content = _render_full_coding_oob(
                request, conn, coder_id, to_index,
                include_sidebar=False,
                open_note_drawer=note_open,
                client_source_snapshot=request.headers.get("x-ace-sources-snapshot"),
                global_context=global_context,
            )
            remember_source_position(
                request, conn, coder_id, assignments[to_index]["source_id"]
            )
            trigger = {"ace-navigate": {
                "index": to_index,
                "total": len(assignments),
                "history": history_mode,
                "from_index": from_index,
            }}
            return HTMLResponse(content, headers={
                "HX-Trigger": json.dumps(trigger),
                "HX-Retarget": "#text-panel",
            })

        remember_source_position(
            request, conn, coder_id, assignments[to_index]["source_id"]
        )

    return Response(status_code=204)


@router.post("/code-cues")
async def code_cues_route(request: Request):
    """Return ranked codebook cues for the focused sentence."""
    _require_coder(request)
    project_path = getattr(request.app.state, "project_path", None)
    if not project_path:
        raise HTTPException(status_code=400, detail="No project is open.")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid code-cue request")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid code-cue request")

    try:
        request_id = int(payload.get("request_id", 0))
        current_index = int(payload.get("current_index", 0))
        sentence_index = int(payload.get("sentence_index", -1))
        start = int(payload.get("start", -1))
        end = int(payload.get("end", -1))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Invalid code-cue identity")
    text = str(payload.get("text", ""))

    state = request.app.state
    cache = state.coding_context_cache
    # Capture the generation between project operations, never partway through
    # a switch or overwrite. Ranking stays off the project worker so edits
    # need not wait for the wording index to be built.
    generation = await state.project_worker.run(request, lambda: cache.cue_generation)
    cues = await asyncio.to_thread(
        cache.get_code_cues, project_path, text, generation=generation,
    )
    if generation != cache.cue_generation:
        cues = []

    return JSONResponse({
        "request_id": request_id,
        "current_index": current_index,
        "sentence_index": sentence_index,
        "start": start,
        "end": end,
        "cues": cues,
    })


@router.post("/code/flag")
@project_operation
def flag_route(
    request: Request,
    source_index: int = Form(default=0),
):
    """Toggle the flagged status of the current source."""
    from ace.models.assignment import get_assignment_at_index, set_flagged

    coder_id = _require_coder(request)

    with _project_db(request) as conn:
        assignment = get_assignment_at_index(conn, coder_id, source_index)
        if assignment is None:
            return HTMLResponse("", status_code=400)

        source_id = assignment["source_id"]
        prev_flagged = bool(assignment["flagged"])
        new_flagged = not prev_flagged
        set_flagged(conn, source_id, coder_id, new_flagged)
        _get_undo_manager(request).record_flag_toggle(source_id, coder_id, prev_flagged)

        msg = "Source flagged" if new_flagged else "Source unflagged"
        return HTMLResponse(_oob_announce(msg), headers={
            "X-ACE-Flagged": "1" if new_flagged else "0",
            "HX-Reswap": "none",
        })


@router.get("/source-note/{source_id}")
@project_operation
def get_source_note(request: Request, source_id: str):
    """Return the current coder's note text for this source (empty if none)."""
    from ace.models.source_note import get_note

    coder_id = _require_coder(request)

    with _project_db(request) as conn:
        row = conn.execute("SELECT id FROM source WHERE id = ?", (source_id,)).fetchone()
        if row is None:
            return JSONResponse({"error": "source not found"}, status_code=404)
        text = get_note(conn, source_id, coder_id) or ""
        return JSONResponse({"note_text": text})


@router.put("/source-note/{source_id}")
@project_operation
def put_source_note(
    request: Request,
    source_id: str,
    note_text: str = Form(default=""),
):
    """Upsert (or delete via empty text) the current coder's note for a source.

    Returns a minimal JSON response (no HTMX swap) so the save doesn't
    interfere with the SVG highlight overlay. The JS caller updates the
    pill state client-side.
    """
    from ace.models.assignment import has_assignment
    from ace.models.source_note import get_note, upsert_note

    coder_id = _require_coder(request)

    with _project_db(request) as conn:
        if not has_assignment(conn, source_id, coder_id):
            return JSONResponse({"ok": False}, status_code=404)

        deleted = not note_text.strip() and get_note(conn, source_id, coder_id) is not None
        upsert_note(conn, source_id, coder_id, note_text)

        return JSONResponse({
            "ok": True,
            "has_note": bool(note_text.strip()),
            "deleted": deleted,
            "promoted": False,
        })


@router.head("/export/notes")
@project_operation
def export_notes_count_route(request: Request):
    """Report the current coder's note count without starting a download."""
    from ace.models.source_note import count_notes_for_export

    coder_id = _require_coder(request)
    with _project_db(request) as conn:
        count = count_notes_for_export(conn, coder_id)
    return Response(headers={"X-ACE-Notes-Count": str(count)})


@router.get("/export/notes")
async def export_notes_route(request: Request):
    """Export all source notes for the current coder as a CSV download."""
    from ace.services.notes_exporter import export_notes_csv

    coder_id = _require_coder(request)
    return await _csv_download(
        request,
        "notes",
        lambda conn, path: export_notes_csv(conn, coder_id, path),
    )


@router.post("/code/apply-sentence")
@project_operation
def annotate_sentence(
    request: Request,
    code_id: str = Form(...),
    sentence_index: int = Form(...),
    current_index: int = Form(default=0),
):
    """Apply a code to a sentence with auto-merge.

    If the same code already exists on this sentence, toggle it off.
    If an adjacent sentence already has the same code, expand that
    annotation to include this sentence (merge) instead of creating a new row.
    Otherwise, add a new annotation alongside any existing codes.
    """
    from ace.models.annotation import (
        add_annotation, delete_annotation, get_annotations_for_source,
    )
    from ace.models.source import decode_section_heading_spans, get_source_content

    coder_id = _require_coder(request)

    with _project_db(request) as conn:
        source_id = _resolve_source_id(conn, coder_id, current_index)
        if source_id is None:
            return HTMLResponse("", status_code=400)

        content_row = get_source_content(conn, source_id)
        if not content_row:
            return HTMLResponse("", status_code=400)

        source_text = content_row["content_text"]
        section_heading_spans = decode_section_heading_spans(
            source_text, content_row["section_headings_json"]
        )
        units = request.app.state.coding_context_cache.get_sentence_units(
            request.app.state.project_path, source_id, source_text, section_heading_spans,
        )
        if sentence_index < 0 or sentence_index >= len(units):
            return HTMLResponse("", status_code=400)

        unit = units[sentence_index]
        start = unit["start_offset"]
        end = unit["end_offset"]

        # Check if this exact code already exists on this sentence (toggle)
        existing = get_annotations_for_source(conn, source_id, coder_id, offsets_only=True)
        existing_same_code = None
        for ann in existing:
            if ann["start_offset"] < end and ann["end_offset"] > start:
                if ann["code_id"] == code_id:
                    existing_same_code = ann
                    break

        undo = _get_undo_manager(request)
        status_msg = ""

        if existing_same_code:
            # Toggle off: remove this specific code
            ann_id = existing_same_code["id"]
            delete_annotation(conn, ann_id)
            undo.record_delete(source_id, ann_id)
            status_msg = "Removed code"
        else:
            # Auto-merge: check if adjacent sentence already has the same code
            neighbour = None
            for ann in existing:
                if ann["code_id"] != code_id:
                    continue
                # Adjacent = annotation ends where this sentence starts (within 5 chars gap)
                # or annotation starts where this sentence ends
                gap_before = start - ann["end_offset"]
                gap_after = ann["start_offset"] - end
                if 0 <= gap_before <= 5 or 0 <= gap_after <= 5:
                    neighbour = ann
                    break

            if neighbour:
                # Replace adjacent same-code rows with a merged annotation so
                # undo can restore the original row instead of deleting it.
                new_start = min(neighbour["start_offset"], start)
                new_end = max(neighbour["end_offset"], end)
                new_text = source_text[new_start:new_end]
                from ace.models.annotation import (
                    AnnotationWriteBusyError,
                    add_annotation_merging,
                )
                try:
                    ann_id, replaced_ids = add_annotation_merging(
                        conn, source_id, coder_id, code_id,
                        new_start, new_end, new_text,
                    )
                except AnnotationWriteBusyError:
                    logger.warning(
                        "Sentence annotation merge could not acquire the project write lock"
                    )
                    return _annotation_busy_response()
                undo.record_merge_add(source_id, ann_id, replaced_ids)
                status_msg = "Merged code"
            else:
                try:
                    ann_id = add_annotation(
                        conn, source_id, coder_id, code_id,
                        start, end, unit["text"],
                    )
                except ValueError as e:
                    raise HTTPException(status_code=400, detail=str(e))
                undo.record_add(source_id, ann_id)
                status_msg = "Added code"

        status_html = _oob_status(status_msg, "ok").body.decode()
        return _annotation_only_response(
            request, conn, coder_id, current_index, ann_id, extra=status_html,
            source_snapshot=(source_id, source_text),
        )


@router.post("/code/delete-sentence")
@project_operation
def delete_sentence_annotations(
    request: Request,
    sentence_index: int = Form(...),
    current_index: int = Form(default=0),
):
    """Delete the most recently applied annotation on a focused sentence (X key).

    Press X multiple times to remove codes one by one (last-applied first).
    """
    from ace.models.annotation import delete_annotation
    from ace.models.source import decode_section_heading_spans, get_source_content

    coder_id = _require_coder(request)

    with _project_db(request) as conn:
        source_id = _resolve_source_id(conn, coder_id, current_index)
        if source_id is None:
            return HTMLResponse("", status_code=400)

        content_row = get_source_content(conn, source_id)
        if not content_row:
            return HTMLResponse("", status_code=400)

        source_text = content_row["content_text"]
        section_heading_spans = decode_section_heading_spans(
            source_text, content_row["section_headings_json"]
        )
        units = request.app.state.coding_context_cache.get_sentence_units(
            request.app.state.project_path, source_id, source_text, section_heading_spans,
        )
        if sentence_index < 0 or sentence_index >= len(units):
            return HTMLResponse("", status_code=400)

        unit = units[sentence_index]
        start = unit["start_offset"]
        end = unit["end_offset"]

        # Find most recently created annotation overlapping this sentence
        most_recent = conn.execute(
            "SELECT id FROM annotation "
            "WHERE source_id = ? AND coder_id = ? AND deleted_at IS NULL "
            "AND start_offset < ? AND end_offset > ? "
            "ORDER BY created_at DESC LIMIT 1",
            (source_id, coder_id, end, start),
        ).fetchone()

        undo = _get_undo_manager(request)
        if most_recent:
            delete_annotation(conn, most_recent["id"])
            undo.record_delete(source_id, most_recent["id"])

        extra = (
            _oob_status_undo("Removed code")
            if most_recent
            else _oob_status("No code on this sentence", "ok").body.decode()
        )
        return _annotation_only_response(
            request, conn, coder_id, current_index,
            most_recent["id"] if most_recent else None, extra,
            source_snapshot=(source_id, source_text),
        )

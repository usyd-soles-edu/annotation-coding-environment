"""API routes — JSON/HTMX fragment responses."""

from __future__ import annotations

import asyncio
import html
import json
import os
import platform
import re
import secrets
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import (
    APIRouter,
    Form,
    Query,
    Request,
)
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    Response,
)
from ace.services.shared_recent_project import remember_recent_project

if TYPE_CHECKING:
    from ace.services.importer import FolderImportManifest, FolderImportPreview


router = APIRouter(prefix="/api")

_INVALID_PROJECT_NAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_PROJECT_NAME_ERROR = (
    'Use a project name without / \\ : * ? " < > | or control characters.'
)


def _validate_project_name(name: str) -> str | None:
    cleaned = name.strip().removesuffix(".ace").strip()
    if not cleaned or cleaned in {".", ".."}:
        return _PROJECT_NAME_ERROR
    if _INVALID_PROJECT_NAME_RE.search(cleaned):
        return _PROJECT_NAME_ERROR
    if any(part in {".", ".."} for part in Path(cleaned).parts):
        return _PROJECT_NAME_ERROR
    return None


def _friendly_import_error() -> str:
    return "Import failed. Check the selected file and try again."


def _parse_import_text_columns(value: str) -> list[str]:
    """Parse the JSON-encoded ``text_columns`` form field.

    Accepts only a JSON array of strings and preserves each string
    codepoint-for-codepoint, because row dictionaries key on the exact
    workbook headers. Any other payload — empty, malformed, non-array, or
    containing non-string items — yields ``[]`` so the caller can return
    the friendly choose-columns error.
    """
    try:
        parsed = json.loads(value)
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    if not all(isinstance(column, str) for column in parsed):
        return []
    return parsed


class _TabularImportJob:
    """Progress for the one active tabular import in this local app."""

    def __init__(self, token: str, project_path: str, total: int) -> None:
        self.token = token
        self.project_path = project_path
        self.total = total
        self.cancel = threading.Event()
        self.discard_upload = threading.Event()
        self.done = threading.Event()
        self._lock = threading.Lock()
        self._processed = 0
        self._status = "running"

    def set_processed(self, processed: int) -> None:
        with self._lock:
            self._processed = processed

    def finish(self, status: str) -> None:
        with self._lock:
            self._status = status
        self.done.set()

    def snapshot(self) -> dict:
        with self._lock:
            processed = self._processed
            status = self._status
        if status == "running" and self.cancel.is_set():
            status = "cancelling"
        return {"processed": processed, "total": self.total, "status": status}


def _sqlite_sidecar_paths(path: Path) -> tuple[Path, Path]:
    return (
        path.with_name(f"{path.name}-wal"),
        path.with_name(f"{path.name}-shm"),
    )


def _remove_temporary_project(path: Path) -> None:
    for candidate in (path, *_sqlite_sidecar_paths(path)):
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove temporary project file at %s", candidate)


def _quarantine_sqlite_sidecars(path: Path) -> list[tuple[Path, Path]]:
    quarantined: list[tuple[Path, Path]] = []
    token = uuid.uuid4().hex
    try:
        for sidecar in _sqlite_sidecar_paths(path):
            if not sidecar.exists():
                continue
            quarantine = sidecar.with_name(f".{sidecar.name}.{token}.bak")
            os.replace(sidecar, quarantine)
            quarantined.append((sidecar, quarantine))
    except OSError:
        _restore_quarantined_sidecars(quarantined)
        raise
    return quarantined


def _restore_quarantined_sidecars(
    quarantined: list[tuple[Path, Path]],
) -> None:
    errors: list[OSError] = []
    for sidecar, quarantine in reversed(quarantined):
        try:
            os.replace(quarantine, sidecar)
        except OSError as exc:
            logger.exception("Could not restore SQLite sidecar at %s", sidecar)
            errors.append(exc)
    if errors:
        raise errors[0]


def _discard_quarantined_sidecars(
    quarantined: list[tuple[Path, Path]],
) -> None:
    for _sidecar, quarantine in quarantined:
        try:
            quarantine.unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove quarantined SQLite sidecar at %s", quarantine)


def _clear_folder_import_manifests(request: Request) -> None:
    """Drop every saved folder-import preview manifest.

    Manifests are only valid for the project that was current when their
    preview was made, so every successful project switch must clear the
    store BEFORE the new project is published — confirmation imports into
    the current database, and an old token must never confirm a batch
    previewed for a different project.
    """
    manifest_store = getattr(request.app.state, "folder_import_manifests", None)
    if manifest_store is not None:
        manifest_store.clear()


def _clear_tabular_import_stage(request: Request) -> None:
    """Invalidate a file preview and remove only app-owned temporary uploads."""
    request.app.state.import_preview_request_id = None
    preview_job = getattr(request.app.state, "tabular_preview_job", None)
    if preview_job is not None and not preview_job.done.is_set():
        preview_job.cancel.set()
    job = getattr(request.app.state, "tabular_import_job", None)
    defer_upload_cleanup = (
        job is not None
        and not job.done.is_set()
        and job.token == getattr(request.app.state, "import_stage_token", None)
    )
    if defer_upload_cleanup:
        job.cancel.set()
        job.discard_upload.set()
    import_tmp_path = getattr(request.app.state, "import_tmp_path", None)
    if (
        import_tmp_path
        and getattr(request.app.state, "import_tmp_cleanup", True)
        and not defer_upload_cleanup
    ):
        try:
            Path(import_tmp_path).unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove stale import file at %s", import_tmp_path)
    request.app.state.import_tmp_path = None
    request.app.state.import_tmp_cleanup = True
    request.app.state.import_source_name = None
    request.app.state.import_stage_token = None
    request.app.state.import_stage_project_path = None
    request.app.state.import_stage_row_count = None
    request.app.state.import_match_review = None


def _clear_last_import(request: Request) -> None:
    request.app.state.last_import_source_ids = None
    request.app.state.last_import_project_path = None
    request.app.state.last_import_token = None


def _remember_last_import(
    request: Request, project_path: str, source_ids: list[str], token: str,
) -> None:
    request.app.state.last_import_source_ids = list(source_ids)
    request.app.state.last_import_project_path = project_path
    request.app.state.last_import_token = token


def _clear_project_import_state(request: Request) -> None:
    _clear_last_import(request)
    _clear_folder_import_manifests(request)
    _clear_tabular_import_stage(request)


def _clear_project_transient_state(request: Request, project_path: str) -> None:
    request.app.state.coding_context_cache.close()
    request.app.state.undo_managers.pop(project_path, None)
    _clear_project_import_state(request)


from ace.routes.api_support import (
    _accept_to_filetypes,
    _accept_to_types,
    _codebook_import_payload,
    _codebook_mapping_select,
    _csv_download,
    _folder_import_completed_fragment,
    _folder_import_preview_workspace_fragment,
    _folder_repreview_required_fragment,
    _import_result_fragment,
    _get_undo_manager,
    _native_selection_path,
    _normalise_codebook_mapping_column,
    _oob_status,
    _parse_tabular_for_mapping,
    _project_db,
    _require_coder,
    _run_osascript,
    _tk_pick_file,
    _tk_pick_files,
    _tk_pick_folder,
    _with_headers,
    logger,
)


@router.post("/native/pick-file")
async def pick_file(accept: str | None = Form(default=None)):
    """Open a native file picker and return the selected path."""
    if platform.system() == "Darwin":
        type_filter = _accept_to_types(accept)
        script = f'POSIX path of (choose file{type_filter})'
        result = await asyncio.to_thread(_run_osascript, script)
        if result.returncode != 0:
            if "(-128)" in result.stderr:
                return JSONResponse({"path": ""})
            logger.warning("Native file picker failed (exit code %s)", result.returncode)
            return JSONResponse({"path": ""}, status_code=503)
        path = result.stdout.strip()
    else:
        filetypes = _accept_to_filetypes(accept)
        path = await asyncio.to_thread(_tk_pick_file, filetypes)
    return JSONResponse({"path": path})


@router.post("/native/pick-folder")
async def pick_folder():
    """Open a native folder picker and return the selected path."""
    if platform.system() == "Darwin":
        script = 'POSIX path of (choose folder)'
        result = await asyncio.to_thread(_run_osascript, script)
        path = result.stdout.strip() if result.returncode == 0 else ""
    else:
        path = await asyncio.to_thread(_tk_pick_folder)
    return JSONResponse({"path": path})


@router.post("/native/pick-files")
async def pick_files(accept: str | None = Form(default=None)):
    """Open a native file picker (multiple selection) and return paths."""
    if platform.system() == "Darwin":
        type_filter = _accept_to_types(accept)
        script = (
            f'set theFiles to (choose file{type_filter}'
            f' with multiple selections allowed)\n'
            f'set output to ""\n'
            f'repeat with f in theFiles\n'
            f'  set output to output & POSIX path of f & linefeed\n'
            f'end repeat\n'
            f'return output'
        )
        result = await asyncio.to_thread(_run_osascript, script)
        paths = [p for p in result.stdout.strip().split("\n") if p] if result.returncode == 0 else []
    else:
        filetypes = _accept_to_filetypes(accept)
        paths = await asyncio.to_thread(_tk_pick_files, filetypes)
    return JSONResponse({"paths": paths})


@router.post("/project/create")
async def project_create(
    request: Request,
    name: str = Form(...),
    path: str = Form(...),
    overwrite: bool = Form(default=False),
    coder_name: str = Form(default="default"),
):
    """Create a new .ace project file."""
    from ace.db.connection import checkpoint_and_close, create_project, open_project
    from ace.models.project import list_coders

    name_error = _validate_project_name(name)
    if name_error:
        return _oob_status(name_error)

    file_path = _native_selection_path(path)

    # Ensure the path ends with .ace
    if file_path.suffix != ".ace":
        file_path = file_path.with_suffix(".ace")

    active_job = getattr(request.app.state, "tabular_import_job", None)
    if (
        overwrite
        and active_job is not None
        and not active_job.done.is_set()
        and Path(active_job.project_path).resolve() == file_path.resolve()
    ):
        return _oob_status(
            "Wait for or cancel the current import before replacing this project."
        )

    temporary_path: Path | None = None
    conn: sqlite3.Connection | None = None
    validation_conn: sqlite3.Connection | None = None
    quarantined_sidecars: list[tuple[Path, Path]] = []
    try:
        if file_path.exists() and not overwrite:
            file_name = html.escape(file_path.name)
            return HTMLResponse(
                '<dialog id="project-overwrite-dialog" '
                'class="ace-dialog ace-project-overwrite-dialog" '
                'aria-modal="true" aria-labelledby="project-overwrite-title" '
                'aria-describedby="project-overwrite-description">'
                '<h3 id="project-overwrite-title">A project already exists here</h3>'
                f'<p id="project-overwrite-description"><strong>{file_name}</strong> '
                "is already in this folder. Choose another location, or replace "
                "the existing project file.</p>"
                '<div class="ace-project-overwrite-note">'
                "Replacing this file will delete the existing ACE project at this path."
                "</div>"
                '<div class="ace-home-form-actions">'
                '<button type="button" class="ace-btn" onclick="window._aceChooseAnotherFolder()">Choose another folder</button>'
                '<button type="button" class="ace-btn ace-btn--danger" '
                'name="overwrite" value="true" onclick="window._aceConfirmOverwrite()">Overwrite project</button>'
                "</div>"
                "</dialog>"
            )

        create_path = file_path
        if file_path.exists() and overwrite:
            temporary_path = file_path.with_name(
                f".{file_path.name}.{uuid.uuid4().hex}.tmp"
            )
            create_path = temporary_path

        conn = create_project(str(create_path), name, coder_name=coder_name)
        coders = list_coders(conn)
        coder_id = coders[0]["id"] if coders else None

        if temporary_path is not None:
            checkpoint_and_close(conn)
            conn = None
            validation_conn = open_project(temporary_path)
            checkpoint_and_close(validation_conn)
            validation_conn = None
            # On Windows the observer can keep the old database's WAL sidecars
            # locked, so close it before quarantining any replacement files.
            request.app.state.coding_context_cache.close()
            quarantined_sidecars = _quarantine_sqlite_sidecars(file_path)
            try:
                os.replace(temporary_path, file_path)
            except OSError:
                _restore_quarantined_sidecars(quarantined_sidecars)
                quarantined_sidecars = []
                raise
            temporary_path = None
            _discard_quarantined_sidecars(quarantined_sidecars)
            quarantined_sidecars = []
        else:
            conn.close()
            conn = None

        project_path = str(file_path)
        _clear_project_transient_state(request, project_path)
        request.app.state.project_path = project_path
        if coder_id:
            request.app.state.coder_id = coder_id
        request.app.state.active_projects.add(project_path)
        remember_recent_project(request, project_path)

        return Response(
            status_code=200,
            headers={"HX-Redirect": "/import"},
        )
    except Exception:
        logger.exception("Failed to create project at %s", file_path)
        return _oob_status(
            "Could not create that project. Check the name, location, and file permissions."
        )
    finally:
        if conn is not None:
            conn.close()
        if validation_conn is not None:
            validation_conn.close()
        if temporary_path is not None:
            _remove_temporary_project(temporary_path)


@router.post("/project/open")
async def project_open(request: Request, path: str = Form(...)):
    """Open an existing .ace project file."""
    from ace.db.connection import open_project
    from ace.db.migrations import NewerSchemaVersionError
    from ace.models.project import list_coders
    from ace.models.source import list_sources

    file_path = _native_selection_path(path)
    try:
        conn = open_project(str(file_path))
    except NewerSchemaVersionError:
        logger.warning("Project at %s requires a newer ACE version", file_path)
        return _oob_status(
            "This project was created by a newer version of ACE. "
            "Update ACE to open it."
        )
    except (ValueError, FileNotFoundError, sqlite3.DatabaseError):
        logger.exception("Failed to open project at %s", file_path)
        return _oob_status(
            "Could not open that project. Choose a valid .ace file."
        )

    try:
        coders = list_coders(conn)
        coder_id = coders[0]["id"] if coders else None
        sources = list_sources(conn)
    finally:
        conn.close()

    _clear_project_import_state(request)
    request.app.state.coding_context_cache.close()
    request.app.state.project_path = str(file_path)
    if coder_id:
        request.app.state.coder_id = coder_id
    request.app.state.active_projects.add(str(file_path))
    remember_recent_project(request, str(file_path))

    redirect = "/code" if sources else "/import"
    return Response(
        status_code=200,
        headers={"HX-Redirect": redirect},
    )


@router.post("/import/file")
async def import_file_path(
    request: Request,
    path: str = Form(...),
    preview_token: str = Form(default=""),
):
    """Parse a CSV/Excel file chosen by the native picker."""
    file_path = _native_selection_path(path)
    if not file_path.exists() or file_path.suffix.lower() not in {".csv", ".xlsx"}:
        return _oob_status("Choose a CSV or Excel file.")
    active_job = getattr(request.app.state, "tabular_import_job", None)
    if active_job is not None and not active_job.done.is_set():
        return _oob_status("An import is already running. Wait or cancel it first.")
    _clear_tabular_import_stage(request)
    return await _parse_tabular_for_mapping(
        request, file_path, cleanup=False, filename=file_path.name,
        preview_token=preview_token,
    )


@router.get("/import/preview-progress")
async def import_preview_progress(request: Request, preview_token: str = Query(default="")):
    job = getattr(request.app.state, "tabular_preview_job", None)
    if not job or not preview_token or job.token != preview_token:
        return JSONResponse({"error": "Preview job not found"}, status_code=404)
    return JSONResponse(job.snapshot())


@router.post("/import/preview-cancel")
async def import_preview_cancel(request: Request, preview_token: str = Form(default="")):
    job = getattr(request.app.state, "tabular_preview_job", None)
    if not job or not preview_token or job.token != preview_token:
        return JSONResponse({"error": "Preview job not found"}, status_code=404)
    if not job.done.is_set():
        job.cancel.set()
    return JSONResponse(job.snapshot())


@router.post("/import/commit")
async def import_commit(
    request: Request,
    id_column: str = Form(default=""),
    text_columns: str = Form(default=""),
    stage_token: str = Form(default=""),
    match_token: str = Form(default=""),
    match_ids: list[str] = Form(default=[]),
    match_policy: str = Form(default=""),
):
    """Commit the uploaded file: import selected columns as sources."""
    from ace.db.connection import open_project
    from ace.services.importer import ImportCancelled, import_csv
    from ace.services.csv_reconciliation import (
        CSVMatchReview, confirm_csv_matches, review_csv_matches,
    )

    tmp_path = getattr(request.app.state, "import_tmp_path", None)
    current_token = getattr(request.app.state, "import_stage_token", None)
    staged_project = getattr(request.app.state, "import_stage_project_path", None)
    current_project = getattr(request.app.state, "project_path", None)
    if (
        not stage_token
        or not stage_token.isascii()
        or not current_token
        or not secrets.compare_digest(stage_token, current_token)
        or not staged_project
        or staged_project != current_project
    ):
        return _oob_status("This import preview is no longer current. Choose the file again.")
    if tmp_path is None or not Path(tmp_path).exists():
        return _oob_status("No uploaded file found. Please upload again.")

    if not id_column.strip():
        return _oob_status("Choose a source label column.")
    text_col_list = _parse_import_text_columns(text_columns)
    if not text_col_list:
        return _oob_status("Choose at least one text column.")

    active_job = getattr(request.app.state, "tabular_import_job", None)
    if active_job is not None and not active_job.done.is_set():
        return _oob_status("An import is already running. Wait or cancel it first.")
    reconciliation = None
    if match_policy not in {"", "separate_all"}:
        return _oob_status("Choose a valid matching action.")
    if match_token:
        saved = getattr(request.app.state, "import_match_review", None)
        if (not saved or saved[0] != stage_token or not match_token.isascii()
                or not secrets.compare_digest(saved[1], match_token)):
            return _oob_status("These matches are no longer current. Review the file again.")
        review = saved[2]
        if review.id_column != id_column or review.text_columns != tuple(text_col_list):
            return _oob_status("The import columns changed. Review the matches again.")
        try:
            reconciliation = confirm_csv_matches(
                review, match_ids, separate_all=match_policy == "separate_all",
            )
        except ValueError as exc:
            return _oob_status(str(exc))
    elif match_ids or match_policy:
        return _oob_status("Review the file before choosing matches.")
    matching_undo_manager = (
        _get_undo_manager(request) if reconciliation and reconciliation.matches else None
    )
    job = _TabularImportJob(
        stage_token, str(current_project),
        int(getattr(request.app.state, "import_stage_row_count", 0) or 0),
    )
    request.app.state.tabular_import_job = job
    source_name = getattr(request.app.state, "import_source_name", None)
    cleanup_upload = getattr(request.app.state, "import_tmp_cleanup", True)

    def run_import():
        try:
            conn = open_project(current_project)
            try:
                if reconciliation is None:
                    review = review_csv_matches(
                        conn, Path(tmp_path), id_column, text_col_list,
                        on_progress=job.set_processed,
                        should_cancel=job.cancel.is_set,
                    )
                    if review is not None:
                        job.finish("review")
                        return review
                kwargs = {} if reconciliation is None else {"reconciliation": reconciliation}
                result = import_csv(
                    conn, tmp_path, id_column, text_col_list,
                    on_progress=job.set_processed,
                    should_cancel=job.cancel.is_set,
                    **kwargs,
                )
            finally:
                conn.close()
            job.finish("complete")
            return result
        except ImportCancelled:
            job.finish("cancelled")
            raise
        except BaseException:
            job.finish("failed")
            raise
        finally:
            if job.discard_upload.is_set() and cleanup_upload:
                try:
                    Path(tmp_path).unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not remove cancelled import file at %s", tmp_path)

    # The done callback and awaiting route may both publish the completion.
    # Keep one immutable receipt for this batch, including its returned button.
    removal_token = uuid.uuid4().hex
    published = False

    def publish_completed_import(task: asyncio.Task) -> None:
        nonlocal published
        try:
            finished = task.result()
        except BaseException:
            return
        if published or isinstance(finished, CSVMatchReview):
            return
        published = True
        if finished.matched_labels and matching_undo_manager is not None:
            # Record even if another project opened after commit; reopening this
            # project retains its existing session undo history.
            matching_undo_manager.record_source_labels_match(
                finished.matched_labels, removal_token, reconciliation.review.project,
            )
        if (
            request.app.state.project_path == current_project
            and request.app.state.import_stage_token == stage_token
        ):
            _remember_last_import(
                request, current_project, finished.created_ids, removal_token,
            )

    worker_task = asyncio.create_task(asyncio.to_thread(run_import))
    worker_task.add_done_callback(publish_completed_import)
    try:
        result = await asyncio.shield(worker_task)
        publish_completed_import(worker_task)
        if isinstance(result, CSVMatchReview):
            if (request.app.state.project_path != current_project
                    or request.app.state.import_stage_token != stage_token):
                return _oob_status("This import preview is no longer current. Choose the file again.")
            review_token = secrets.token_urlsafe(24)
            request.app.state.import_match_review = (stage_token, review_token, result)
            template = request.app.state.templates.env.get_template("_csv_matches.html")
            # This new step has no transition to settle. Bind its controls
            # synchronously so a first activation cannot precede HTMX setup.
            return HTMLResponse(template.render(
                review=result, stage_token=stage_token, match_token=review_token,
                text_columns_json=json.dumps(text_col_list),
            ), headers={"HX-Reswap": "innerHTML settle:0"})
        count, skipped, _ = result
    except asyncio.CancelledError:
        job.cancel.set()
        raise
    except ImportCancelled:
        return HTMLResponse(
            '<span data-import-cancelled="true">Import cancelled. No sources were added.</span>',
            headers={"HX-Reswap": "none"},
        )
    except ValueError as exc:
        return _oob_status(str(exc))
    except Exception:
        return _oob_status(_friendly_import_error())

    if reconciliation is not None and (
        request.app.state.project_path != current_project
        or request.app.state.import_stage_token != stage_token
    ):
        return _oob_status("The import finished in the previous project. Reopen it to inspect or undo its label matches.")

    # Clean up upload temp files. Native picker paths belong to the user.
    if request.app.state.import_stage_token == stage_token:
        _clear_tabular_import_stage(request)

    count_label = f'{count} source{"s" if count != 1 else ""}'
    return HTMLResponse(
        _import_result_fragment(
            count_label,
            source_name,
            skipped=skipped,
            empty_skipped=result.empty_skipped,
            removal_token=removal_token,
            matched_labels=len(result.matched_labels),
        ),
        # Match results expose Undo immediately; initialise it in the swap.
        headers={"HX-Reswap": "innerHTML settle:0"} if reconciliation is not None else None,
    )


@router.post("/import/undo-matches")
async def undo_import_matches(request: Request, match_token: str = Form(default="")):
    manager = _get_undo_manager(request)
    entry = manager.undo_stack[-1] if manager.undo_stack else None
    if (entry is None or entry.op != "source_labels_match" or not match_token
            or not match_token.isascii()
            or not secrets.compare_digest(entry.payload["token"], match_token)):
        return _oob_status("These matches cannot be undone here. Undo any later changes from the coding page first.")
    try:
        with _project_db(request) as conn:
            manager.undo(conn)
    except ValueError as exc:
        return _oob_status(str(exc))
    return HTMLResponse('<p id="csv-match-result">Label matches undone. New sources and existing text were kept. '
                        'You can redo the matches from the coding page.</p>')


@router.get("/import/progress")
async def import_progress(request: Request, stage_token: str = Query(default="")):
    job = getattr(request.app.state, "tabular_import_job", None)
    if not job or not stage_token or job.token != stage_token:
        return JSONResponse({"error": "Import job not found"}, status_code=404)
    return JSONResponse(job.snapshot())


@router.post("/import/cancel")
async def import_cancel(request: Request, stage_token: str = Form(default="")):
    job = getattr(request.app.state, "tabular_import_job", None)
    if not job or not stage_token or job.token != stage_token:
        return JSONResponse({"error": "Import job not found"}, status_code=404)
    if not job.done.is_set():
        job.cancel.set()
    return JSONResponse(job.snapshot())


@router.post("/import/folder")
async def import_folder(
    request: Request,
    path: str = Form(...),
):
    """Preview .txt/.md files in a folder and save a confirmation manifest.

    Phase one of the two-phase folder import: classify the folder, store the
    manifest server-side under an opaque single-use token, and return the
    reviewed preview. No database writes happen on this route — only
    POST /api/import/folder/confirm imports, and it confirms the saved
    manifest exactly rather than rescanning the folder.
    """
    from ace.app import get_db
    from ace.services.importer import preview_folder_import

    folder = _native_selection_path(path)
    if not folder.is_dir():
        return _oob_status("Invalid folder path.")

    active_job = getattr(request.app.state, "tabular_import_job", None)
    if active_job is not None and not active_job.done.is_set():
        return _oob_status("An import is already running. Wait or cancel it first.")
    _clear_tabular_import_stage(request)

    db_gen = get_db(request)
    conn = next(db_gen)
    try:
        preview = preview_folder_import(conn, folder)
    except Exception:
        return _oob_status(_friendly_import_error())
    finally:
        db_gen.close()

    token = secrets.token_urlsafe(32)
    manifest_store = getattr(request.app.state, "folder_import_manifests", None)
    if manifest_store is not None:
        manifest_store.put(token, preview.manifest)
    return HTMLResponse(_folder_import_preview_workspace_fragment(preview, token))


def _take_folder_import_manifest(
    request: Request,
    token: str,
) -> "FolderImportManifest | None":
    """Pop the live manifest for ``token``; None for missing or expired.

    The store applies its expiry policy before the manifest is used, so an
    expired token behaves exactly like an unknown one: a new preview is
    required. Popping also makes every token single-use.
    """
    manifest_store = getattr(request.app.state, "folder_import_manifests", None)
    if manifest_store is None or not token:
        return None
    return manifest_store.take(token)


@router.post("/import/folder/confirm")
async def import_folder_confirm(
    request: Request,
    manifest_token: str = Form(default=""),
):
    """Import the reviewed folder manifest addressed by ``manifest_token``.

    Phase two of the two-phase folder import. The token is consumed on use;
    missing, expired, and already-consumed tokens all get the same
    re-preview-required response. The service revalidates every saved ready
    file before its single atomic transaction, so a refused confirmation
    writes nothing, and ``last_import_source_ids`` is set only after a
    successful commit, with exactly the ids that commit created.
    """
    from ace.app import get_db
    from ace.services.importer import (
        FolderImportRepreviewRequired,
        confirm_folder_import,
    )

    manifest = _take_folder_import_manifest(request, manifest_token)
    if manifest is None:
        return HTMLResponse(
            _folder_repreview_required_fragment(
                "This folder preview is no longer available."
            )
        )

    db_gen = get_db(request)
    conn = next(db_gen)
    try:
        result = confirm_folder_import(conn, manifest)
    except Exception:
        logger.exception("Folder-import confirmation failed; manifest discarded")
        return HTMLResponse(
            _folder_repreview_required_fragment(
                "The folder could not be imported as previewed."
            )
        )
    finally:
        db_gen.close()

    if isinstance(result, FolderImportRepreviewRequired):
        return HTMLResponse(
            _folder_repreview_required_fragment(
                f"{result.relative_path}: {result.detail}"
            )
        )

    # Remember the last import's source ids so the 'Remove last import'
    # button can delete them directly (imports are NOT on the undo stack).
    # Success-only: assigned after the service commits, with exactly the
    # created ids — preview, expiry, rejection, and rollback never touch it.
    removal_token = uuid.uuid4().hex
    _remember_last_import(
        request, request.app.state.project_path, result.created_ids, removal_token,
    )

    return HTMLResponse(
        _folder_import_completed_fragment(
            result, Path(manifest.folder).name, removal_token=removal_token,
        )
    )


@router.post("/import/remove-last")
async def import_remove_last(
    request: Request, removal_token: str = Form(default=""),
):
    """Remove the most recent source import's sources directly.

    Imports are not on the undo stack (that risked silent data loss when Z
    bumped against later annotations/notes/flags). Instead the last import's
    source ids are stored on app state and this button deletes them — plus
    any annotations made on them since — then reloads the wizard. Not
    reversible.
    """
    ids = list(getattr(request.app.state, "last_import_source_ids", None) or [])
    if not ids:
        return _oob_status("No import to remove.", "err")
    project_path = request.app.state.project_path
    if (
        not removal_token
        or removal_token != request.app.state.last_import_token
        or project_path != request.app.state.last_import_project_path
    ):
        return _oob_status("That import is no longer available to remove.", "err")
    try:
        with _project_db(request, project_path=project_path) as conn:
            placeholders = ",".join("?" * len(ids))
            # Count only live annotations for the user-facing message (what
            # they'd lose); the DELETE below also clears soft-deleted rows.
            n_ann = conn.execute(
                f"SELECT COUNT(*) FROM annotation WHERE source_id IN ({placeholders}) "
                "AND deleted_at IS NULL",
                ids,
            ).fetchone()[0]
            # No ON DELETE CASCADE in the schema, so clear each dependent
            # table explicitly (one batched DELETE each) before the sources.
            conn.execute(f"DELETE FROM annotation WHERE source_id IN ({placeholders})", ids)
            conn.execute(f"DELETE FROM source_note WHERE source_id IN ({placeholders})", ids)
            conn.execute(f"DELETE FROM assignment WHERE source_id IN ({placeholders})", ids)
            conn.execute(f"DELETE FROM source_content WHERE source_id IN ({placeholders})", ids)
            conn.execute(f"DELETE FROM source WHERE id IN ({placeholders})", ids)
            conn.commit()
        _clear_last_import(request)
        msg = "Removed the last import."
        if n_ann:
            msg += f" · {n_ann} annotation{'s' if n_ann != 1 else ''} also removed."
        return _with_headers(_oob_status(msg, "ok"), {"HX-Refresh": "true"})
    except Exception:
        logger.exception("remove-last import failed")
        return _oob_status("Could not remove the last import.", "err")


@router.get("/import/folder/preview-file")
async def import_folder_preview_file(
    request: Request,
    manifest_token: str = Query(default=""),
    path: str = Query(default=""),
) -> JSONResponse:
    """Return bounded JSON preview content for one ready file in a folder manifest.

    Uses ``peek`` (not ``take``) so the manifest remains available for the
    confirm step.  Only paths that are exactly a ready entry's ``relative_path``
    are served; any other path — including unknown or expired tokens — returns
    a 404 JSON response so the caller can show a re-preview prompt.
    """
    from ace.routes.api_support import _folder_preview_content

    manifest_store = getattr(request.app.state, "folder_import_manifests", None)
    manifest = None
    if manifest_store is not None and manifest_token:
        manifest = manifest_store.peek(manifest_token)

    if manifest is None:
        return JSONResponse(
            {"error": "Preview not available. Please choose the folder again."},
            status_code=404,
        )

    # Only serve paths that appear in ready entries; refuse everything else.
    ready_map = {entry.relative_path: entry for entry in manifest.ready_entries}
    entry = ready_map.get(path)
    if entry is None:
        return JSONResponse(
            {"error": "File not available for preview."},
            status_code=404,
        )

    content, truncated = _folder_preview_content(entry.content_text)
    return JSONResponse({"content": content, "truncated": truncated})


@router.get("/import/preview")
async def import_preview(request: Request, folder: str = Query(...)):
    """Return the reviewed Workspace for a directly requested folder preview."""
    from ace.services.importer import preview_folder_import

    folder_path = _native_selection_path(folder)
    if not folder_path.is_dir():
        return HTMLResponse('<p style="color:var(--ace-text-muted)">Invalid folder.</p>')

    with _project_db(request) as conn:
        preview = preview_folder_import(conn, folder_path)
    token = secrets.token_urlsafe(32)
    manifest_store = getattr(request.app.state, "folder_import_manifests", None)
    if manifest_store is not None:
        manifest_store.put(token, preview.manifest)
    return HTMLResponse(_folder_import_preview_workspace_fragment(preview, token))


@router.get("/export/annotations")
async def export_annotations(request: Request, merge_adjacent: bool = Query(False)):
    """Export all annotations as CSV download."""
    from ace.services.exporter import export_annotations_csv

    suffix = "annotations_merged" if merge_adjacent else "annotations"
    return await _csv_download(
        request, suffix,
        lambda conn, path: export_annotations_csv(conn, path, merge_adjacent=merge_adjacent),
    )


@router.post("/codes/import/preview-path")
async def import_codebook_preview_path(
    request: Request,
    path: str = Form(...),
    current_index: int = Form(default=0),
    codebook_mode: str = Form(default="coding"),
    current_code_id: str | None = Form(default=None),
):
    """Preview a codebook CSV from a local file path (native file picker flow)."""
    from ace.models.codebook import inspect_codebook_csv

    coder_id = _require_coder(request)

    file_path = Path(path)
    if file_path.suffix.lower() != ".csv":
        return _oob_status("Please select a valid CSV file.")

    try:
        with _project_db(request) as conn:
            inspection = inspect_codebook_csv(file_path)
            columns = inspection["columns"]
            detected = inspection["detected"]
            payload = _codebook_import_payload(
                conn,
                file_path,
                detected.get("name"),
                detected.get("group"),
                detected.get("definition"),
                detected.get("colour"),
            )
    except Exception:
        return _oob_status("Could not parse that codebook CSV. Check the columns and try again.")

    filename = html.escape(file_path.name)
    safe_path = html.escape(str(file_path))
    codes_json_escaped = html.escape(payload["codes_json"])
    safe_mode = html.escape(codebook_mode)
    safe_current_code_id = html.escape(current_code_id or "")

    dialog_html = (
        '<dialog class="ace-dialog ace-import-dialog ace-codebook-import-dialog ace-codebook-import-ledger" '
        f'data-csv-path="{safe_path}" data-current-index="{current_index}" '
        'aria-labelledby="codebook-import-title" aria-describedby="codebook-import-help">'
        '<header class="ace-codebook-import-head">'
        '<div>'
        '<h2 id="codebook-import-title" class="ace-import-dialog-title" tabindex="-1">Import codebook</h2>'
        f'<span class="ace-import-dialog-sub" data-codebook-import-summary>{filename} · {html.escape(payload["summary"])}</span>'
        '</div>'
        '<div class="ace-codebook-import-tabs" role="tablist" aria-label="Import steps">'
        '<button type="button" id="codebook-import-tab-match" role="tab" '
        'data-codebook-import-view="match" aria-selected="true" tabindex="0" '
        'aria-controls="codebook-import-panel-match">Match</button>'
        '<button type="button" id="codebook-import-tab-review" role="tab" '
        'data-codebook-import-view="review" aria-selected="false" tabindex="-1" '
        'aria-controls="codebook-import-panel-review">Review</button>'
        '<button type="button" id="codebook-import-tab-skipped" role="tab" '
        'data-codebook-import-view="skipped" aria-selected="false" tabindex="-1" '
        'aria-controls="codebook-import-panel-skipped">Skipped</button>'
        '</div>'
        '</header>'
        '<div class="ace-codebook-import-body">'
        '<aside class="ace-codebook-import-map" id="codebook-import-help">'
        '<p class="ace-codebook-import-kicker">Match columns</p>'
        '<p>Select columns from your file to match ACE fields.</p>'
        f'{_codebook_mapping_select(field_id="codebook-map-name", label="Code name", columns=columns, selected=detected.get("name"))}'
        f'{_codebook_mapping_select(field_id="codebook-map-group", label="Folder/group", columns=columns, selected=detected.get("group"), optional=True)}'
        '<p>Folder/group organises codes into folders.</p>'
        f'{_codebook_mapping_select(field_id="codebook-map-definition", label="Definition", columns=columns, selected=detected.get("definition"), optional=True)}'
        '<p>Definition appears in the code hover popup.</p>'
        f'{_codebook_mapping_select(field_id="codebook-map-colour", label="Colour", columns=columns, selected=detected.get("colour"), optional=True)}'
        '</aside>'
        '<section id="codebook-import-panel-match" class="ace-codebook-import-panel is-active" '
        'data-codebook-import-panel="match" role="tabpanel" '
        'aria-labelledby="codebook-import-tab-match">'
        '<div class="ace-codebook-import-panel-head"><h3>File preview</h3>'
        f'<span data-codebook-import-counts role="status" aria-live="polite" aria-atomic="true">{html.escape(payload["summary"])}</span></div>'
        f'<div id="codebook-import-preview" class="ace-codebook-import-preview-list">{payload["preview_html"]}</div>'
        '</section>'
        '<section id="codebook-import-panel-review" class="ace-codebook-import-panel" '
        'data-codebook-import-panel="review" role="tabpanel" hidden '
        'aria-labelledby="codebook-import-tab-review">'
        '<div class="ace-codebook-import-panel-head"><h3>Review changes</h3><span>New and existing codes</span></div>'
        f'<div id="codebook-import-review" class="ace-codebook-import-preview-list">{payload["review_html"]}</div>'
        '</section>'
        '<section id="codebook-import-panel-skipped" class="ace-codebook-import-panel" '
        'data-codebook-import-panel="skipped" role="tabpanel" hidden '
        'aria-labelledby="codebook-import-tab-skipped">'
        '<div class="ace-codebook-import-panel-head"><h3>Skipped rows</h3><span>Invalid rows only</span></div>'
        f'<div id="codebook-import-skipped" class="ace-codebook-import-preview-list">{payload["skipped_html"]}</div>'
        '</section>'
        '</div>'
        '<footer class="ace-import-actions">'
        '<span class="ace-codebook-import-action-note">Import can be undone.</span>'
        '<button type="button" class="ace-btn" onclick="this.closest(\'dialog\').close()">Cancel</button>'
        f'<button type="button" class="ace-btn ace-btn--primary" '
        f'id="codebook-import-commit" onclick="aceImportFromPreview(this)" '
        f'data-codes="{codes_json_escaped}" data-current-index="{current_index}"'
        f' data-codebook-mode="{safe_mode}" data-current-code-id="{safe_current_code_id}"'
        f'{" disabled" if payload["disabled"] else ""}>'
        f'{html.escape(payload["import_label"])}</button>'
        '</footer></dialog>'
    )

    return HTMLResponse(dialog_html)


@router.post("/codes/import/preview-map")
async def import_codebook_preview_map(
    request: Request,
    path: str = Form(...),
    name_column: str = Form(default=""),
    group_column: str = Form(default=""),
    definition_column: str = Form(default=""),
    colour_column: str = Form(default=""),
):
    """Refresh codebook import preview after the user changes column mapping."""
    _require_coder(request)

    file_path = Path(path)
    try:
        with _project_db(request) as conn:
            payload = _codebook_import_payload(
                conn,
                file_path,
                _normalise_codebook_mapping_column(name_column),
                group_column,
                definition_column,
                colour_column,
            )
    except Exception:
        return JSONResponse(
            {
                "preview_html": (
                    '<div class="ace-codebook-import-empty">'
                    'Could not preview CSV. Check the columns and try again.</div>'
                ),
                "review_html": (
                    '<div class="ace-codebook-import-empty">'
                    'Could not preview CSV. Check the columns and try again.</div>'
                ),
                "skipped_html": (
                    '<div class="ace-codebook-import-empty">'
                    'Could not preview CSV. Check the columns and try again.</div>'
                ),
                "codes_json": "[]",
                "new_count": 0,
                "exists_count": 0,
                "skipped_count": 0,
                "row_count": 0,
                "summary": "Preview failed",
                "import_label": "Import 0 codes",
                "disabled": True,
            }
        )
    return JSONResponse(payload)

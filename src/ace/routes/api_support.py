"""API routes — JSON/HTMX fragment responses."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import platform
import re
import secrets
import sqlite3
import subprocess
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import (
    unquote,
    urlparse,
)

from fastapi import (
    HTTPException,
    Request,
)
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    Response,
)

from ace import __version__


logger = logging.getLogger(__name__)


_AGREEMENT_STALE = object()
_AGREEMENT_STATE_LOCK = threading.Lock()


class _AgreementCancelled(Exception):
    """A comparison was replaced while its worker was running."""


class _TemporaryCsvResponse(FileResponse):
    """Remove an export file after sending, including send failures."""

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            Path(self.path).unlink(missing_ok=True)


def _require_coder(request: Request) -> str:
    """Return coder_id from app state; raise HTTP 400 if not set.

    Used by every route that mutates coder-owned state. The single
    remaining caller that wants Optional semantics (the `codes`
    listing route) reads `request.app.state.coder_id` directly.

    The detail is plain English so the client's htmx:beforeSwap
    listener can surface it in the status bar (HTMX drops 4xx bodies
    by default; we parse the JSON and show it).
    """
    cid = getattr(request.app.state, "coder_id", None)
    if cid is None:
        raise HTTPException(
            status_code=400,
            detail="No coder is selected — open a project from the home page.",
        )
    return cid


def _safe_filename(name: str) -> str:
    """Sanitise a string for use in HTTP Content-Disposition filename.

    HTTP header values are ASCII/latin-1 only, and the filename attribute
    is vulnerable to header injection via CR/LF and parsing ambiguity from
    quotes/semicolons/backslashes. Collapses everything except alphanum,
    dot, dash, underscore, and space into underscores.
    """
    return re.sub(r"[^A-Za-z0-9._\- ]", "_", name)


def _accept_to_types(accept: str | None) -> str:
    """Convert an accept filter like ".ace,.csv" to osascript type list."""
    if not accept:
        return ""
    extensions = [ext.lstrip(".").strip() for ext in accept.split(",") if ext.strip()]
    if not extensions:
        return ""
    quoted = ", ".join(f'"{e}"' for e in extensions)
    return f" of type {{{quoted}}}"


def _accept_to_filetypes(accept: str | None) -> list[tuple[str, str]]:
    """Convert an accept filter like ".ace,.csv" to tkinter filetypes."""
    if not accept:
        return []
    extensions = [ext.strip() for ext in accept.split(",") if ext.strip()]
    types = []
    for ext in extensions:
        ext = ext if ext.startswith(".") else f".{ext}"
        types.append((f"{ext.lstrip('.')} files", f"*{ext}"))
    return types


def _run_osascript(script: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["osascript", "-e", script],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _tk_root():
    """Create a hidden topmost tkinter root for file dialogs."""
    import tkinter as tk
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    return root


def _tk_pick_file(filetypes: list[tuple[str, str]] | None = None) -> str:
    from tkinter import filedialog
    root = _tk_root()
    path = filedialog.askopenfilename(filetypes=filetypes or [])
    root.destroy()
    return path or ""


def _tk_pick_folder() -> str:
    from tkinter import filedialog
    root = _tk_root()
    path = filedialog.askdirectory()
    root.destroy()
    return path or ""


def _tk_pick_files(filetypes: list[tuple[str, str]] | None = None) -> list[str]:
    from tkinter import filedialog
    root = _tk_root()
    paths = filedialog.askopenfilenames(filetypes=filetypes or [])
    root.destroy()
    return list(paths)


def _tk_pick_save_file(default_name: str = "Untitled.ace") -> str:
    from tkinter import filedialog
    root = _tk_root()
    path = filedialog.asksaveasfilename(
        title="Create ACE project",
        defaultextension=".ace",
        filetypes=[("ACE project", "*.ace")],
        initialfile=default_name,
        confirmoverwrite=True,
    )
    root.destroy()
    return path or ""


def check_native_picker_runtime() -> None:
    """Confirm the packaged process can load its platform's picker runtime."""
    if platform.system() == "Darwin":
        result = _run_osascript("return 1", timeout=10)
        if result.returncode != 0 or result.stdout.strip() != "1":
            raise RuntimeError("AppleScript picker runtime is unavailable")
    else:
        root = _tk_root()
        root.destroy()


def _import_done_actions(*, include_back: bool = False, removal_token: str = "") -> str:
    import_more = (
        '<button class="ace-wizard-link ace-wizard-link--inline" type="button" '
        'onclick="showStep(\'step-choose\')">Import more data</button>'
    )
    remove_last = (
        '<button class="ace-wizard-link ace-wizard-link--inline" type="button" '
        'hx-post="/api/import/remove-last" hx-swap="none" '
        f'hx-vals="{html.escape(json.dumps({"removal_token": removal_token}), quote=True)}" '
        'hx-confirm="Remove the most recent import? This can’t be undone — any coding on those sources is deleted." '
        'title="Remove the most recent import">Remove last import</button>'
    )
    if include_back:
        return (
            '<div class="ace-import-result-actions">'
            '<button class="ace-btn" type="button" onclick="showStep(\'step-choose\')">Back</button>'
            '<a href="/code" class="ace-btn ace-btn--primary ace-import-start">Start coding</a>'
            f"{import_more}"
            "</div>"
            f'<div class="ace-import-result-actions ace-import-result-actions--secondary">'
            f"{remove_last}"
            "</div>"
        )
    return (
        '<div class="ace-import-result-actions">'
        '<a href="/code" class="ace-btn ace-btn--primary ace-import-start">Start coding</a>'
        "</div>"
        '<div class="ace-import-result-actions ace-import-result-actions--secondary">'
        f"{import_more}"
        f"{remove_last}"
        "</div>"
    )


def _skipped_html(n: int, unit: str) -> str:
    """Render the 'skipped duplicates' notice (empty string when n == 0)."""
    if not n:
        return ""
    plural = "" if n == 1 else "s"
    return (f'<p class="ace-import-result-skipped">Skipped {n} {unit}{plural} '
            f"already present in this project.</p>")


def _empty_skipped_html(n: int, unit: str) -> str:
    """Render the 'skipped empty sources' notice (empty string when n == 0)."""
    if not n:
        return ""
    plural = "" if n == 1 else "s"
    return (
        f'<p class="ace-import-result-skipped">Skipped {n} empty {unit}{plural}.</p>'
    )


def _import_result_fragment(
    count_label: str,
    source_label: str | None = None,
    *,
    skipped: int = 0,
    empty_skipped: int = 0,
    removal_token: str = "",
    csv_rows: bool = False,
    changed_id_created: int = 0,
    id_column: str = "",
    text_columns: list[str] | None = None,
) -> str:
    source_html = ""
    if source_label:
        source_html = (
            " from "
            f'<span class="ace-import-result-meta">{html.escape(source_label)}</span>'
        )
    skipped_html = _skipped_html(skipped, "source")
    if csv_rows and skipped:
        skipped_html = (
            f'<p class="ace-import-result-skipped">Skipped {skipped} identical '
            f'response{"s" if skipped != 1 else ""} already present in this project.</p>'
        )
    changed_html = ""
    if changed_id_created:
        changed_html = (
            f'<p>Added {changed_id_created} separate response{"s" if changed_id_created != 1 else ""} '
            'with an ID already in use because their data differs.</p>'
        )
    columns_html = ""
    if id_column and text_columns:
        columns_html = (
            '<p class="ace-import-file-meta" data-import-column-summary>'
            f'ID column: {html.escape(id_column)} · Text columns: '
            f'{html.escape(", ".join(text_columns))}</p>'
        )
    empty_skipped_html = _empty_skipped_html(empty_skipped, "source")
    return (
        '<div class="ace-import-result">'
        '<div class="ace-import-result-top">'
        '<span class="ace-wizard-crumb">Import complete</span>'
        "</div>"
        f'<div class="ace-import-result-count">{html.escape(count_label)}</div>'
        f"<p>Imported successfully{source_html}</p>"
        f"{columns_html}"
        f"{skipped_html}"
        f"{changed_html}"
        f"{empty_skipped_html}"
        f"{_import_done_actions(removal_token=removal_token)}"
        "</div>"
    )


def _folder_file_kind_label(relative_path: str) -> str:
    """Return 'Markdown file' for .md/.markdown paths, else 'Text file'."""
    suffix = Path(relative_path).suffix.lower()
    if suffix in {".md", ".markdown"}:
        return "Markdown file"
    return "Text file"


def _folder_preview_status_labels() -> dict[str, str]:
    """Return the visible category labels for a reviewed folder manifest."""
    from ace.services.importer import (
        FOLDER_CATEGORY_DUPLICATE,
        FOLDER_CATEGORY_EMPTY,
        FOLDER_CATEGORY_READY,
        FOLDER_CATEGORY_UNREADABLE,
        FOLDER_CATEGORY_UNSUPPORTED,
    )

    return {
        FOLDER_CATEGORY_READY: "Ready to import",
        FOLDER_CATEGORY_UNSUPPORTED: "Not a text or Markdown file",
        FOLDER_CATEGORY_UNREADABLE: "Could not be read",
        FOLDER_CATEGORY_EMPTY: "No text in this file",
        FOLDER_CATEGORY_DUPLICATE: "Label already in use",
    }


def _folder_preview_outcome(ready_count: int, excluded_count: int) -> str:
    ready_unit = "file" if ready_count == 1 else "files"
    if ready_count:
        return (
            f"Confirm to add {ready_count} {ready_unit} to your project; "
            f"{excluded_count} will be left out."
        )
    return f"No files can be added to your project; {excluded_count} will be left out."


def _folder_exclusion_summary(counts: dict[str, int], labels: dict[str, str]) -> str:
    parts = []
    for category, label in labels.items():
        if category == "supported-ready" or not counts[category]:
            continue
        count = counts[category]
        parts.append(f"{count} {label.lower()}")
    if not parts:
        return "All reviewed files can be added."
    return "; ".join(parts) + "."


def _folder_import_preview_workspace_fragment(
    preview,
    manifest_token: str,
    *,
    has_error: bool = False,
) -> str:
    """Render the bounded reviewed-folder Workspace fragment.

    Only the opaque token is included in a form field. Relative paths and file
    text are escaped before rendering or serialising into DOM data attributes.
    """
    from ace.services.importer import FOLDER_CATEGORY_READY

    manifest = preview.manifest
    counts = dict(manifest.counts)
    labels = _folder_preview_status_labels()
    ready_entries = manifest.ready_entries
    ready_count = len(ready_entries)
    excluded_entries = [
        entry for entry in manifest.entries if entry.category != FOLDER_CATEGORY_READY
    ]
    excluded_count = len(excluded_entries)
    folder_name = Path(manifest.folder).name

    if ready_entries:
        selected = ready_entries[0]
        selected_content, selected_truncated = selected.content_text, selected.preview_truncated
        ready_rows = []
        for index, entry in enumerate(ready_entries):
            kind_label = _folder_file_kind_label(entry.relative_path)
            selected_class = " is-selected" if index == 0 else ""
            current = ' aria-current="true"' if index == 0 else ""
            ready_rows.append(
                f'<button class="ace-folder-preview-row{selected_class}" type="button" '
                'data-folder-preview-row '
                f'data-folder-preview-name="{html.escape(entry.relative_path, quote=True)}" '
                f'data-folder-preview-meta="{html.escape(entry.relative_path + " · " + kind_label, quote=True)}" '
                f'data-folder-preview-path="{html.escape(entry.relative_path, quote=True)}"{current}>'
                f'<b>{html.escape(Path(entry.relative_path).name)}</b>'
                f'<small>{html.escape(entry.relative_path)} · {html.escape(labels[entry.category])}</small>'
                "</button>"
            )
        rows_html = "".join(ready_rows)
        source_header = html.escape(selected.relative_path)
        selected_kind_label = _folder_file_kind_label(selected.relative_path)
        source_meta = html.escape(f"{selected.relative_path} · {selected_kind_label}")
        canvas_text = html.escape(selected_content)
        truncated_html = (
            '<p class="ace-folder-preview-truncated" data-folder-preview-canvas-truncated>'
            "Preview shows the beginning of this file.</p>"
            if selected_truncated
            else '<p class="ace-folder-preview-truncated" data-folder-preview-canvas-truncated hidden>'
            "Preview shows the beginning of this file.</p>"
        )
        confirm_form = (
            '<form class="ace-folder-preview-confirm" data-folder-preview-confirm '
            'hx-post="/api/import/folder/confirm" hx-target="#step-done" hx-swap="innerHTML settle:0ms">'
            '<input type="hidden" name="manifest_token" '
            f'value="{html.escape(manifest_token, quote=True)}">'
            '<input type="hidden" data-folder-preview-token '
            f'value="{html.escape(manifest_token, quote=True)}">'
            '<button type="submit" class="ace-btn ace-btn--primary">Confirm import</button>'
            "</form>"
        )
    else:
        rows_html = '<p class="ace-folder-preview-empty">No files are ready to import.</p>'
        source_header = "No importable file"
        source_meta = "Review the files not included below."
        canvas_text = "There is no file available to preview."
        truncated_html = ""
        confirm_form = ""

    exclusion_rows = "".join(
        '<p class="ace-folder-preview-exclusion">'
        f'<b>{html.escape(Path(entry.relative_path).name)}</b>'
        f'<small>{html.escape(entry.relative_path)} · '
        f'{html.escape(labels[entry.category])}'
        + (f' — {html.escape(entry.detail)}' if entry.detail else "")
        + "</small></p>"
        for entry in excluded_entries
    ) or '<p class="ace-folder-preview-exclusion-summary">All reviewed files are ready to import.</p>'
    disclosure_open = " open" if has_error or not ready_entries else ""

    return (
        '<div class="ace-folder-preview-workspace" data-folder-import-preview>'
        '<header class="ace-folder-preview-titlebar">'
        '<span aria-hidden="true"></span>'
        '<span>Import folder — ACE</span><span aria-hidden="true"></span>'
        "</header>"
        '<header class="ace-folder-preview-toolbar">'
        '<nav class="ace-folder-preview-crumb" aria-label="Location">'
        '<span>Import folder</span><span aria-hidden="true">›</span>'
        f'<b>{html.escape(folder_name)}</b></nav>'
        '<div class="ace-folder-preview-toolbar-actions">'
        '<button class="ace-btn" type="button" onclick="showStep(\'step-choose\')">Choose another folder</button>'
        f"{confirm_form}</div></header>"
        '<div class="ace-folder-preview-panes">'
        '<section class="ace-folder-preview-list-pane" aria-label="Files that will be added">'
        '<header class="ace-folder-preview-list-head">'
        '<h1 class="ace-folder-preview-title" tabindex="-1">Add files to this project</h1>'
        f'<p class="ace-folder-preview-outcome">{html.escape(_folder_preview_outcome(ready_count, excluded_count))}</p>'
        "</header>"
        f'<div class="ace-folder-preview-list">{rows_html}</div></section>'
        '<section class="ace-folder-preview-canvas" aria-label="Selected file preview">'
        '<header class="ace-folder-preview-source-header"><div>'
        '<p>Previewing</p>'
        f'<h2 data-folder-preview-canvas-title>{source_header}</h2></div>'
        f'<span data-folder-preview-canvas-meta>{source_meta}</span></header>'
        '<div class="ace-folder-preview-reading" tabindex="0">'
        f'<pre data-folder-preview-canvas-text>{canvas_text}</pre>{truncated_html}'
        "</div></section></div>"
        f'<details class="ace-folder-preview-exclusions"{disclosure_open}>'
        f'<summary>Files not included ({excluded_count})</summary>'
        f'<p class="ace-folder-preview-exclusions-summary">{html.escape(_folder_exclusion_summary(counts, labels))}</p>'
        f'<div class="ace-folder-preview-exclusion-list">{exclusion_rows}</div>'
        "</details></div>"
    )


def _folder_repreview_required_fragment(reason: str) -> str:
    """Render a non-successful confirmation outcome that requires a new preview."""
    return (
        '<div class="ace-folder-repreview" data-repreview-required="true" role="alert">'
        '<span class="ace-wizard-crumb">Folder import</span>'
        '<h1 class="ace-wizard-title" tabindex="-1">Preview the folder again</h1>'
        f'<p>{html.escape(reason)} The files were not imported.</p>'
        '<button class="ace-btn ace-btn--primary" type="button" '
        "onclick=\"showStep('step-choose')\">Choose folder again</button>"
        "</div>"
    )


def _folder_duplicate_skipped_html(n: int) -> str:
    """Render the folder-import 'skipped label already in use' notice.

    Uses 'label already in use' phrasing rather than the generic 'already
    present in this project' so the wording matches the preview exclusion label.
    """
    if not n:
        return ""
    return (
        f'<p class="ace-import-result-skipped">Skipped {n} {"source" if n == 1 else "sources"} '
        f"with a label already in use in this project.</p>"
    )


def _folder_import_completed_fragment(
    result, folder_name: str, *, removal_token: str = "",
) -> str:
    """Render the successful, completed state for a confirmed folder manifest."""
    source_unit = "source" if result.created == 1 else "sources"
    skipped = _folder_duplicate_skipped_html(result.duplicate_skipped)
    empty_skipped = _empty_skipped_html(result.empty_skipped, "source")
    return (
        '<div class="ace-folder-import-complete">'
        '<span class="ace-wizard-crumb">Folder import</span>'
        '<h1 class="ace-wizard-title" tabindex="-1">Import complete</h1>'
        f'<p class="ace-folder-import-complete-summary">Added {result.created} {source_unit} '
        f'to your project from <span>{html.escape(folder_name)}</span>.</p>'
        f"{skipped}{empty_skipped}"
        f"{_import_done_actions(include_back=True, removal_token=removal_token)}"
        "</div>"
    )


def _oob_announce(message: str, assertive: bool = False) -> str:
    """Return an OOB-swap fragment that writes to an ARIA live region.

    Screen readers announce polite by default; pass assertive=True for errors
    that should interrupt the user's flow. Returns a string fragment that a
    caller can concatenate to their existing HTML response body.
    """
    escaped = html.escape(message)
    target_id = "ace-live-region-assertive" if assertive else "ace-live-region"
    role = 'role="alert" ' if assertive else ""
    aria = "assertive" if assertive else "polite"
    return (
        f'<div {role}aria-live="{aria}" class="ace-sr-only" '
        f'id="{target_id}" hx-swap-oob="innerHTML">{escaped}</div>'
    )


def _with_headers(response: HTMLResponse, headers: dict[str, str]) -> HTMLResponse:
    """Mutate-and-return: merge headers onto an existing HTMLResponse."""
    for k, v in headers.items():
        response.headers[k] = v
    return response


def _receipt_fragment(inner: str, kind: str) -> str:
    return (
        f'<div class="ace-notification-receipt ace-notification-receipt--{kind}" '
        'id="ace-notification-receipt" '
        'hx-swap-oob="outerHTML">' + inner + "</div>"
    )


def _oob_status_undo(message: str) -> str:
    """OOB-swap status with an inline [Z] undo keycap — for soft-delete actions.

    Returns the raw HTML string (not HTMLResponse) so callers can concatenate
    it with other OOB fragments before wrapping. Emits the global statusbar
    fallback, the coding-view receipt, and an ARIA announcement. Keycap is a
    real button so mouse users have a click target; pressing Z on the keyboard
    fires the same /api/undo path via bridge.js.
    """
    escaped = html.escape(message)
    inner = (
        f'<span class="ace-statusbar-undo-msg">{escaped}</span>'
        '<span class="ace-statusbar-undo-spacer" aria-hidden="true"></span>'
        '<button type="button" class="ace-statusbar-undo" '
        'data-ace-undo-affordance="1" aria-label="Undo last action" '
        'aria-keyshortcuts="Z">'
        '<span class="ace-statusbar-undo-keycap" aria-hidden="true">Z</span>'
        '<span>Undo</span>'
        '</button>'
    )
    status_fragment = (
        '<span class="ace-statusbar-event ace-statusbar-event--undo" '
        'id="ace-statusbar-event" hx-swap-oob="outerHTML">' + inner + '</span>'
    )
    receipt_fragment = _receipt_fragment(inner, "undo")
    announce = _oob_announce(message, assertive=False)
    return status_fragment + receipt_fragment + announce


def _oob_status(message: str, kind: str = "err") -> HTMLResponse:
    """Return OOB-swap fragments that set the event channel on all pages.

    Emits three fragments:
      1. Statusbar event span (visible on /, /import, /agreement — hidden by
         CSS on /code but still DOM-present).
      2. Coding notification receipt (only exists on /code — HTMX silently drops
         the fragment on other pages).
      3. ARIA live region, the sole automatic announcer on the coding page.
         Errors use its assertive variant.

    kind is "err" for sticky errors, "ok" for 2-second ephemeral success,
    or "ok-sticky" for neutral feedback that stays until another message.
    """
    escaped = html.escape(message)
    status_fragment = (
        f'<span class="ace-statusbar-event ace-statusbar-event--{kind}" '
        f'id="ace-statusbar-event" hx-swap-oob="outerHTML">{escaped}</span>'
    )
    receipt_fragment = _receipt_fragment(escaped, kind)
    # Assertive region for errors (sticky), polite for ok (ephemeral).
    announce = _oob_announce(message, assertive=(kind == "err"))
    # This response has no primary content. Keep the current HTMX target
    # intact while applying its out-of-band status and announcement fragments.
    return HTMLResponse(
        status_fragment + receipt_fragment + announce,
        headers={"HX-Reswap": "none"},
    )


def _native_selection_path(value: str) -> Path:
    """Accept native picker paths returned as POSIX paths or file:// URIs."""
    parsed = urlparse(value)
    if parsed.scheme == "file":
        path = unquote(parsed.path)
        if re.match(r"^/[A-Za-z]:/", path):
            path = path[1:]
        return Path(path)
    return Path(value)


class _TabularPreviewJob:
    """Progress and cancellation for the current spreadsheet preview scan."""

    def __init__(self, token: str, project_path: str | None) -> None:
        self.token = token
        self.project_path = project_path
        self.cancel = threading.Event()
        self.done = threading.Event()
        self._lock = threading.Lock()
        self._scanned = 0
        self._status = "running"

    def set_scanned(self, scanned: int) -> None:
        with self._lock:
            self._scanned = scanned

    def finish(self, status: str) -> None:
        with self._lock:
            self._status = status
        self.done.set()

    def snapshot(self) -> dict:
        with self._lock:
            scanned = self._scanned
            status = self._status
        if status == "running" and self.cancel.is_set():
            status = "cancelling"
        return {"scanned": scanned, "status": status}


async def _parse_tabular_for_mapping(
    request: Request, path: Path, *, cleanup: bool, filename: str,
    preview_token: str = "",
) -> HTMLResponse:
    from ace.services.importer import ImportCancelled, scan_tabular_preview

    app_state = request.app.state
    project_path = getattr(app_state, "project_path", None)
    request_id = (
        preview_token if re.fullmatch(r"[0-9a-fA-F-]{36}", preview_token)
        else secrets.token_urlsafe(16)
    )
    job = _TabularPreviewJob(request_id, project_path)
    app_state.import_preview_request_id = request_id
    app_state.tabular_preview_job = job

    def is_current() -> bool:
        return (
            app_state.import_preview_request_id == request_id
            and app_state.project_path == project_path
        )

    def stale_response() -> HTMLResponse:
        if cleanup:
            path.unlink(missing_ok=True)
        return HTMLResponse(
            "This file preview is no longer current. Choose the file again.",
            status_code=409,
        )

    def run_scan():
        try:
            result = scan_tabular_preview(
                path, on_progress=job.set_scanned,
                should_cancel=job.cancel.is_set,
            )
            job.finish("complete")
            return result
        except ImportCancelled:
            job.finish("cancelled")
            raise
        except BaseException:
            job.finish("failed")
            raise

    worker_task = asyncio.create_task(asyncio.to_thread(run_scan))
    try:
        row_count, leading, sampled, example_labels, columns = await asyncio.shield(
            worker_task
        )
    except asyncio.CancelledError:
        job.cancel.set()
        if is_current():
            app_state.import_preview_request_id = None
        raise
    except ImportCancelled:
        if not is_current():
            return stale_response()
        app_state.import_preview_request_id = None
        return HTMLResponse(
            '<div data-import-preview-cancelled="true"></div>',
            headers={"HX-Reswap": "none"},
        )
    except Exception as e:
        if not is_current():
            return stale_response()
        app_state.import_preview_request_id = None
        if cleanup:
            path.unlink(missing_ok=True)
        return _oob_status(f"Could not parse file: {e}")

    def publish():
        if not is_current():
            return stale_response()
        active_job = getattr(app_state, "tabular_import_job", None)
        if active_job is not None and not active_job.done.is_set():
            app_state.import_preview_request_id = None
            if cleanup:
                path.unlink(missing_ok=True)
            return _oob_status("An import is already running. Wait or cancel it first.")

        app_state.import_tmp_path = str(path)
        app_state.import_tmp_cleanup = cleanup
        app_state.import_source_name = filename
        app_state.import_stage_project_path = project_path
        stage_token = secrets.token_urlsafe(24)
        app_state.import_stage_token = stage_token
        app_state.import_stage_row_count = row_count
        return HTMLResponse(
            _build_import_mapping_fragment(
                filename, leading, sampled, example_labels, columns, stage_token, row_count
            )
        )

    try:
        return await app_state.project_worker.run(request, publish)
    except HTTPException as exc:
        if exc.status_code != 409:
            raise
        return stale_response()


def _infer_import_column_type(rows: list[dict], col_name: str) -> str:
    for row in rows[:8]:
        value = row.get(col_name)
        if value is None or value == "":
            continue
        if isinstance(value, (int, float)):
            return "number"
        try:
            float(str(value))
            return "number"
        except (TypeError, ValueError):
            return "text"
    return "text"


def _sample_values(rows: list[dict], col_name: str) -> str:
    vals = []
    for row in rows[:3]:
        value = row.get(col_name)
        sample = "NA" if value is None else str(value)
        if len(sample) > 30:
            sample = sample[:28] + "\u2026"
        vals.append(sample)
    return ", ".join(vals)


def _default_import_columns(rows: list[dict], columns: list[str]) -> tuple[str, list[str]]:
    if not columns:
        return "", []
    id_col = columns[0]
    text_cols = [
        col for col in columns[1:]
        if _infer_import_column_type(rows, col) == "text"
    ][:2]
    if not text_cols and len(columns) > 1:
        text_cols = [columns[1]]
    return id_col, text_cols


def _preview_value(value: object) -> str:
    """Only shorten the displayed sample. Imports read the original staged file."""
    text = "" if value is None else str(value)
    return text if len(text) <= 1000 else text[:1000] + "…"


def _row_value(row: dict, col: str) -> str:
    return _preview_value(row.get(col))


def _build_import_mapping_fragment(
    filename: str,
    leading_rows: list[dict],
    sampled_rows: list[dict],
    example_labels: list[str],
    columns: list[str],
    stage_token: str,
    row_count: int,
) -> str:
    safe_filename = html.escape(filename)
    n_rows = row_count
    n_cols = len(columns)
    id_col, text_cols = _default_import_columns(leading_rows, columns)
    first_row = leading_rows[0] if leading_rows else {}
    source_label = _row_value(first_row, id_col) if id_col else ""
    if not source_label:
        source_label = "Row 1" if leading_rows else "No rows"

    preview_payload = [
        {
            "label": _row_value(row, id_col) if id_col else f"Row {i + 1}",
            "values": {col: _row_value(row, col) for col in columns},
        }
        for i, row in enumerate(sampled_rows)
    ]
    preview_data = html.escape(json.dumps(preview_payload), quote=True)
    selected_text_value = json.dumps(text_cols)

    id_options = []
    for col in columns:
        esc_col = html.escape(str(col))
        selected = " selected" if col == id_col else ""
        id_options.append(f'<option value="{esc_col}"{selected}>{esc_col}</option>')

    examples = [f"<code>{html.escape(_preview_value(label))}</code>" for label in example_labels]
    examples_html = "".join(examples) or "<code>No labels yet</code>"

    column_rows = []
    selected_text_set = set(text_cols)
    for col in columns:
        esc_col = html.escape(str(col))
        col_type = _infer_import_column_type(leading_rows, col)
        sample = html.escape(_sample_values(leading_rows, col))
        checked = " checked" if col in selected_text_set else ""
        selected_class = " is-selected" if checked else ""
        column_rows.append(
            f'<label class="ace-import-column-row{selected_class}">'
            f'<input type="checkbox" data-import-text-col value="{esc_col}"{checked}>'
            f"<code>{esc_col}</code>"
            f'<span class="ace-import-column-type">{html.escape(col_type)}</span>'
            f'<span class="ace-import-column-sample">{sample}</span>'
            "</label>"
        )
    column_rows_html = "".join(column_rows)

    preview_fields = []
    for col in text_cols:
        preview_fields.append(
            '<article class="ace-import-sample-field">'
            f"<header><b>{html.escape(str(col))}</b></header>"
            f"<p>{html.escape(_row_value(first_row, col))}</p>"
            "</article>"
        )
    preview_fields_html = "".join(preview_fields) or (
        '<article class="ace-import-sample-field">'
        "<p>Select at least one text column to preview source text.</p>"
        "</article>"
    )

    import_label = f"Import {n_rows:,} source{'s' if n_rows != 1 else ''}"
    text_step_hint = (
        "Tick this column below to use it as coding text too."
        if n_cols == 1 else "Choose text columns."
    )

    return f"""
    <h1 class="ace-wizard-title" tabindex="-1">Choose source labels and coding text</h1>
    <form id="import-form" class="ace-import-mapping" hx-post="/api/import/commit" hx-target="#step-done" hx-swap="innerHTML settle:0ms"
          hx-on::after-request="window.handleImportCommit(event)">
      <p class="ace-import-file-meta" data-import-file-name>{safe_filename} · {n_rows:,} rows x {n_cols:,} columns</p>
      <p class="ace-import-file-meta" data-import-column-summary>ID column: {html.escape(str(id_col))} · Text columns: {html.escape(', '.join(text_cols))}</p>
      <input type="hidden" name="stage_token" value="{stage_token}">
      <div id="import-preview-data" data-preview-rows="{preview_data}" hidden></div>
      <div class="ace-import-mapping-grid">
        <section class="ace-import-card ace-import-card--source">
          <div class="ace-import-card-head">
            <strong>1. Source label</strong>
            <span>Names each source.</span>
          </div>
          <div class="ace-import-card-body">
            <label class="ace-import-field">
              <span>Column</span>
              <select id="import-id-choice" name="id_column_choice">
                {''.join(id_options)}
              </select>
            </label>
            <div class="ace-import-examples">
              <span>Example labels</span>
              {examples_html}
            </div>
          </div>
        </section>
        <section class="ace-import-card ace-import-card--text">
          <div class="ace-import-card-head">
            <strong>2. Text to code</strong>
            <span>{text_step_hint}</span>
          </div>
          <div class="ace-import-toolbar">
            <input class="ace-import-search" value="" placeholder="Filter columns" aria-label="Filter columns">
            <span class="ace-import-summary">{n_cols:,} columns</span>
          </div>
          <div class="ace-import-column-list" tabindex="0" aria-label="Candidate text columns">
            {column_rows_html}
          </div>
          <div class="ace-import-card-foot">
            <span>Selected</span>
            <strong data-import-selected-count>{len(text_cols)}</strong>
          </div>
        </section>
        <section class="ace-import-preview-card">
          <div class="ace-import-preview-head">
            <div>
              <strong>Preview source</strong>
              <span data-import-preview-meta>row 1 · {len(text_cols)} column{'s' if len(text_cols) != 1 else ''}</span>
            </div>
            <button class="ace-folder-import-refresh" type="button" data-import-preview-refresh
                    aria-label="Show another random source">&#x21BB;</button>
          </div>
          <div class="ace-import-source-meta">
            <span>Source label</span>
            <code data-import-preview-label>{html.escape(source_label)}</code>
          </div>
          <div class="ace-import-preview-scroll" tabindex="0" aria-label="Preview selected source">
            {preview_fields_html}
          </div>
        </section>
      </div>
      <input type="hidden" name="id_column" id="import-id-col" value="{html.escape(str(id_col), quote=True)}">
      <input type="hidden" name="text_columns" id="import-text-cols" value="{html.escape(selected_text_value, quote=True)}">
      <div class="ace-import-actions">
        <button class="ace-btn" type="button" data-import-back onclick="showStep('step-choose')">Back</button>
        <button type="submit" class="ace-btn ace-btn--primary" id="import-submit"{' disabled' if not (id_col and text_cols) else ''}>{import_label}</button>
      </div>
      <div class="ace-import-progress" id="import-progress" hidden>
        <label for="import-progress-bar">Importing sources</label>
        <progress id="import-progress-bar" max="{max(n_rows, 1)}" value="0"></progress>
        <p data-import-progress-text role="status" aria-live="polite">0 of {n_rows:,} rows processed</p>
        <button class="ace-btn" type="button" data-import-cancel>Cancel import</button>
      </div>
    </form>
    """


async def _csv_download(
    request: Request,
    suffix: str,
    write_csv,
    download_name: str | None = None,
) -> Response:
    """Capture the project and prepare its CSV using a worker-owned connection."""
    from datetime import datetime

    from ace.models.project import get_project

    project_path = request.app.state.project_path

    def write_project_csv(output_path):
        with _project_db(request, project_path=project_path) as conn:
            project_name = get_project(conn)["name"]
            write_csv(conn, output_path)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M")
        return download_name or f"{project_name}_{suffix}_{timestamp}.csv"

    return await _temporary_csv_download(write_project_csv)



async def _temporary_csv_download(write_csv) -> Response:
    """Run a path writer returning a filename, then stream and clean its CSV."""
    ownership_lock = threading.Lock()
    abandoned = False
    prepared_path: Path | None = None

    def prepare() -> tuple[Path, str]:
        nonlocal prepared_path
        tmp_path: Path | None = None
        try:
            tmp = tempfile.NamedTemporaryFile(
                mode="w", suffix=".csv", delete=False, encoding="utf-8"
            )
            tmp_path = Path(tmp.name)
            tmp.close()
            filename = write_csv(tmp_path)
        except BaseException:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)
            raise
        assert tmp_path is not None
        with ownership_lock:
            if abandoned:
                tmp_path.unlink(missing_ok=True)
            else:
                prepared_path = tmp_path
        return tmp_path, filename

    prepare_task = asyncio.create_task(asyncio.to_thread(prepare))
    try:
        tmp_path, filename = await asyncio.shield(prepare_task)
    except asyncio.CancelledError:
        # Hand ownership back to the worker. Its cleanup survives repeated
        # cancellation and even shutdown of the request's event loop.
        with ownership_lock:
            abandoned = True
            orphan = prepared_path
        if orphan is not None:
            orphan.unlink(missing_ok=True)
        raise
    try:
        filename = _safe_filename(filename)
        return _TemporaryCsvResponse(
            tmp_path,
            media_type="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _get_undo_manager(request: Request):
    """Get or create the UndoManager for the current project."""
    from ace.services.undo import UndoManager

    project_path = request.app.state.project_path
    managers = request.app.state.undo_managers
    if project_path not in managers:
        managers[project_path] = UndoManager()
    return managers[project_path]


@contextmanager
def _project_db(
    request: Request, project_path: str | Path | None = None,
) -> Iterator[sqlite3.Connection]:
    """Reuse the worker handle. Background jobs own separate connections."""
    worker = getattr(request.app.state, "project_worker", None)
    if worker and worker.owns_thread:
        with worker.connection(project_path or request.app.state.project_path) as conn:
            yield conn
        return
    conn = sqlite3.connect(
        project_path if project_path is not None else request.app.state.project_path
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    try:
        yield conn
    finally:
        conn.close()


def _hex_to_rgb(hex_col: str) -> tuple[int, int, int]:
    return int(hex_col[1:3], 16), int(hex_col[3:5], 16), int(hex_col[5:7], 16)


def _inject_oob(html: str, element_id: str) -> str:
    return html.replace(f'id="{element_id}"', f'id="{element_id}" hx-swap-oob="outerHTML"', 1)


def _render_colour_style_oob(codes: list[dict], client_version: str = "") -> str:
    """Generate <style> block with per-code CSS classes and SVG rect fill rules.

    Emits three rules per code:
    - .ace-code-{cid}: background-color for sidebar dots and bottom chip colours
    - rect.ace-hl-{cid}: fill for annotation highlight rects in the SVG overlay
    - rect.ace-flash-{cid}: fill for temporary chip-click flash rects
    """
    from ace.models.codebook import colour_version

    version = colour_version(codes)
    if version == client_version:
        return ""
    parts = []
    for code in codes:
        # Folders carry colour='' (NOT NULL column); skip them — only kind='code'
        # rows ever paint annotation rects or sidebar dots.
        if code.get("kind") == "folder" or not code.get("colour"):
            continue
        r, g, b = _hex_to_rgb(code["colour"])
        cid = code["id"]
        parts.append(
            f".ace-code-{cid} {{"
            f" background-color: rgba({r},{g},{b},var(--ace-annotation-alpha)); }}"
        )
        parts.append(
            f"rect.ace-hl-{cid} {{"
            f" fill: rgba({r},{g},{b},0.30); }}"
        )
        parts.append(
            f"rect.ace-flash-{cid} {{"
            f" fill: rgba({r},{g},{b},0.70); }}"
        )
    return f'<style id="code-colours" data-version="{version}" hx-swap-oob="outerHTML">{chr(10).join(parts)}</style>'


def _render_ann_data_oob(ctx: dict) -> str:
    """Generate OOB div with annotation data for the SVG highlight overlay."""
    ann_json = ctx.get("annotation_highlights_json", "[]")
    code_counts_json = ctx.get("code_counts_json")
    if code_counts_json is None:
        code_counts_json = html.escape(json.dumps(ctx.get("code_counts_by_id", {})))
    patch = ctx.get("count_patch")
    patch_attrs = ""
    if patch:
        patch_attrs = (
            f' data-code-patch-id="{html.escape(patch["code_id"], quote=True)}"'
            f' data-code-patch-count="{patch["code_count"]}"'
            f' data-source-patch-id="{html.escape(patch["source_id"], quote=True)}"'
            f' data-source-patch-index="{patch["source_index"]}"'
            f' data-source-patch-count="{patch["source_count"]}"'
        )
    refresh_version = ctx.get("count_refresh_version")
    if refresh_version:
        patch_attrs += f' data-count-refresh-version="{refresh_version}"'
    return (
        '<div id="ace-ann-data" class="ace-hidden" '
        f'data-annotations="{ann_json}" '
        f'data-code-counts="{code_counts_json}" '
        f'{patch_attrs} '
        'hx-swap-oob="outerHTML"></div>'
    )


def _render_sources_data_oob(ctx: dict) -> str:
    """Emit an OOB-swap <script> blob with the sources_json payload so the
    client's sparkline + tile grid can re-render after an annotation change.
    """
    # Inside <script type="application/json"> HTML character refs are NOT decoded,
    # so html.escape would break JSON.parse at runtime. Use JSON \uXXXX escapes
    # for < > & — still valid JSON, can't terminate the tag early.
    payload = (
        json.dumps(ctx.get("sources_json", []))
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    return (
        '<script id="ace-sources-data" type="application/json" '
        f'data-snapshot-version="{ctx["sources_snapshot_version"]}" '
        f'hx-swap-oob="outerHTML">{payload}</script>'
    )


def _render_full_coding_oob(
    request: Request,
    conn,
    coder_id: str,
    target_index: int,
    include_sidebar: bool = True,
    open_note_drawer: bool = False,
    client_source_snapshot: str | None = None,
    global_context: dict | None = None,
) -> str:
    """Render all coding swap zones with text-panel as the primary target.

    `include_sidebar=False` is for navigate/flag/undo paths where the
    sidebar's structure is unchanged — bridge.js's _syncCodeCounts patches
    the per-row count chips from the global count payload in #ace-ann-data so
    the aside doesn't need to be torn down and rebuilt on every action.
    """
    from ace.routes.pages import _coding_context
    from jinja2_fragments import render_block

    templates = request.app.state.templates
    project_path = request.app.state.project_path
    ctx = _coding_context(
        conn, coder_id, target_index, project_path=project_path,
        global_context=global_context,
        sentence_cache=request.app.state.coding_context_cache,
    )
    ctx["request"] = request
    ctx["open_note_drawer"] = open_note_drawer
    refresh_version = request.headers.get("x-ace-counts-dirty", "")
    if re.fullmatch(r"[1-9][0-9]{0,11}", refresh_version):
        ctx["count_refresh_version"] = refresh_version

    parts = [render_block(templates.env, "coding.html", "text_panel", ctx)]
    inspector_html = render_block(templates.env, "coding.html", "right_inspector", ctx)
    parts.append(_inject_oob(inspector_html, "ace-right-inspector"))
    if include_sidebar:
        ctx["sidebar_payload"] = _codebook_tree_payload(ctx["tree_codes"], ctx["code_counts_by_id"])
        block_html = render_block(templates.env, "coding.html", "code_sidebar", ctx)
        parts.append(_inject_oob(block_html, "code-sidebar"))
    parts.append(_render_colour_style_oob(ctx["codes"], request.headers.get("x-ace-colours", "")))
    parts.append(_render_ann_data_oob(ctx))
    if client_source_snapshot != ctx["sources_snapshot_version"]:
        parts.append(_render_sources_data_oob(ctx))
    return "".join(parts)


def _request_codebook_mode(request: Request, explicit: str | None = None) -> str:
    mode = explicit or request.query_params.get("codebook_mode")
    return mode if mode in {"coding", "audit", "readonly"} else "coding"


def _codebook_mutation_operation(request: Request) -> str:
    path = request.url.path.rstrip("/")
    code_id = request.path_params.get("code_id")
    method = request.method.upper()
    if method == "PUT" and code_id:
        return "update"
    if method == "DELETE" and code_id:
        return "delete"
    if method == "POST" and path.endswith("/codes/folder"):
        return "create-folder"
    if method == "POST" and path.endswith("/codes"):
        return "create"
    return method.lower()


def _audit_codebook_mutation_detail(
    request: Request,
    *,
    affected_code_ids: list[str] | None = None,
    current_code_id: str | None = None,
    fallback_code_id: str | None = None,
    audit_reload: bool | None = None,
    folder_list_changed: bool = False,
    request_id: str | None = None,
) -> dict[str, object]:
    operation = _codebook_mutation_operation(request)
    if affected_code_ids is None:
        affected_code_ids = []
        code_id = request.path_params.get("code_id")
        if code_id:
            affected_code_ids.append(str(code_id))
    should_reload_current = audit_reload
    if should_reload_current is None:
        should_reload_current = (
            current_code_id is not None
            and current_code_id in affected_code_ids
            and operation != "delete"
        )
    return {
        "mode": "audit",
        "operation": operation,
        "affectedCodeIds": affected_code_ids,
        "currentCodeId": current_code_id,
        "auditReload": should_reload_current,
        "fallbackCodeId": fallback_code_id,
        "folderListChanged": folder_list_changed,
        "requestId": request_id,
    }


def _fallback_code_after_delete(conn, deleted_code_id: str) -> str | None:
    from ace.models.codebook import list_codes_with_tree

    ordered_code_ids = [
        str(node["id"])
        for node in list_codes_with_tree(conn)
        if node.get("kind") == "code"
    ]
    if not ordered_code_ids:
        return None
    if deleted_code_id not in ordered_code_ids:
        return ordered_code_ids[0]

    idx = ordered_code_ids.index(deleted_code_id)
    if idx + 1 < len(ordered_code_ids):
        return ordered_code_ids[idx + 1]
    if idx > 0:
        return ordered_code_ids[idx - 1]
    return None


def _merge_hx_trigger(
    headers: dict[str, str] | None,
    event_name: str,
    detail: dict[str, object],
    header_name: str = "HX-Trigger",
) -> dict[str, str]:
    merged = dict(headers or {})
    payload: dict[str, object]
    current = merged.get(header_name)
    if current:
        try:
            payload = json.loads(current)
        except json.JSONDecodeError:
            payload = {}
    else:
        payload = {}
    payload[event_name] = detail
    merged[header_name] = json.dumps(payload)
    return merged


def _render_audit_code_sidebar(
    request: Request,
    conn,
    coder_id: str,
    current_code_id: str | None = None,
) -> str:
    from ace.models.annotation import get_annotation_counts_by_code
    from ace.models.codebook import list_codes_with_tree
    from jinja2_fragments import render_block

    templates = request.app.state.templates
    project_path = request.app.state.project_path
    ctx = {
        "request": request,
        "version": __version__,
        "project_file_stem": Path(project_path).stem if project_path else "",
        "tree_codes": list_codes_with_tree(conn),
        "code_counts_by_id": get_annotation_counts_by_code(conn, coder_id),
        "codebook_mode": "audit",
        "current_code_id": current_code_id,
    }
    ctx["sidebar_payload"] = _codebook_tree_payload(ctx["tree_codes"], ctx["code_counts_by_id"])
    return render_block(templates.env, "code_view.html", "code_sidebar", ctx)


def _render_codebook_mutation_response(
    request: Request,
    conn,
    coder_id: str,
    *,
    current_index: int,
    sidebar_only: bool = False,
    mode: str = "coding",
    current_code_id: str | None = None,
    affected_code_ids: list[str] | None = None,
    fallback_code_id: str | None = None,
    audit_reload: bool | None = None,
    folder_list_changed: bool = False,
    request_id: str | None = None,
    status_html: str = "",
    headers: dict[str, str] | None = None,
) -> HTMLResponse:
    resolved_mode = _request_codebook_mode(request, explicit=mode)
    if resolved_mode == "audit":
        content = _inject_oob(
            _render_audit_code_sidebar(
                request,
                conn,
                coder_id,
                current_code_id=current_code_id,
            ),
            "code-sidebar",
        )
        audit_headers = _merge_hx_trigger(
            headers,
            "ace:codebook-mutated",
            _audit_codebook_mutation_detail(
                request,
                affected_code_ids=affected_code_ids,
                current_code_id=current_code_id,
                fallback_code_id=fallback_code_id,
                audit_reload=audit_reload,
                folder_list_changed=folder_list_changed,
                request_id=request_id,
            ),
            header_name="HX-Trigger-After-Settle",
        )
        content += status_html
        audit_headers["HX-Reswap"] = "none"
        return HTMLResponse(content, headers=audit_headers)

    render = _render_code_sidebar if sidebar_only else _render_full_coding_oob
    return HTMLResponse(render(request, conn, coder_id, current_index) + status_html, headers=headers)


def _annotation_only_response(
    request: Request,
    conn,
    coder_id: str,
    target_index: int,
    annotation_id: str | None,
    extra: str = "",
    *,
    source_snapshot: tuple[str, str] | None = None,
) -> HTMLResponse:
    """OOB-only response for routes that don't change source text or codes.

    Returns applied-codes panel and current-source annotations only. The
    client patches one code count and one source count from indexed queries.
    HX-Reswap: none leaves the existing #text-panel intact.
    """
    from ace.models.source import get_source_content
    from ace.routes.pages import _coding_context, _source_annotation_context
    from jinja2_fragments import render_block

    annotation = (
        conn.execute(
            "SELECT source_id, code_id FROM annotation WHERE id = ?", (annotation_id,),
        ).fetchone()
        if annotation_id else None
    )
    if annotation_id and annotation is None:
        raise HTTPException(status_code=404, detail="Annotation not found")
    templates = request.app.state.templates
    refresh_version = request.headers.get("x-ace-counts-dirty", "")
    valid_refresh = bool(re.fullmatch(r"[1-9][0-9]{0,11}", refresh_version))
    full_refresh = annotation is None or valid_refresh
    if full_refresh:
        ctx = _coding_context(
            conn, coder_id, target_index,
            project_path=request.app.state.project_path,
            render_sentences=False,
        )
        if valid_refresh:
            ctx["count_refresh_version"] = refresh_version
    else:
        source_id = annotation["source_id"]
        code_id = annotation["code_id"]
        if source_snapshot and source_snapshot[0] == source_id:
            source_text = source_snapshot[1]
        else:
            content = get_source_content(conn, source_id)
            source_text = content["content_text"] if content else ""
        ctx = _source_annotation_context(
            conn, coder_id, source_id, source_text, (),
            render_sentences=False,
        )
        ctx["count_patch"] = {
            "code_id": code_id,
            "code_count": conn.execute(
                "SELECT COUNT(*) FROM annotation "
                "WHERE coder_id = ? AND code_id = ? AND deleted_at IS NULL",
                (coder_id, code_id),
            ).fetchone()[0],
            "source_id": source_id,
            "source_index": target_index,
            "source_count": conn.execute(
                "SELECT COUNT(*) FROM annotation "
                "WHERE coder_id = ? AND source_id = ? AND deleted_at IS NULL",
                (coder_id, source_id),
            ).fetchone()[0],
        }
    ctx["request"] = request

    applied_html = render_block(templates.env, "coding.html", "applied_codes_panel", ctx)
    applied_rail_html = render_block(templates.env, "coding.html", "applied_codes_rail", ctx)
    parts = [
        _inject_oob(applied_html, "ace-applied-codes-panel"),
        _inject_oob(applied_rail_html, "ace-applied-codes-rail"),
        _render_colour_style_oob(ctx["codes"], request.headers.get("x-ace-colours", "")),
        _render_ann_data_oob(ctx),
    ]
    if full_refresh:
        parts.append(_render_sources_data_oob(ctx))
    return HTMLResponse("".join(parts) + extra, headers={"HX-Reswap": "none"})


def _resolve_source_id(conn, coder_id: str, current_index: int) -> str | None:
    """Get the source_id for the given assignment index."""
    from ace.models.assignment import get_source_id_at_index

    return get_source_id_at_index(conn, coder_id, current_index)


def _audit_undo_codebook_mutation_kwargs(
    conn,
    result: dict,
    current_code_id: str | None,
) -> dict[str, object]:
    op = result.get("codebook_op")
    payload = result.get("codebook_payload") or {}
    direction = result.get("undo_direction")
    payload_code_id = payload.get("code_id")
    affected_code_ids: list[str] | None = (
        [payload_code_id]
        if payload_code_id
        else ([current_code_id] if current_code_id else None)
    )
    fallback_code_id: str | None = None
    audit_reload: bool | None = None
    folder_list_changed = False
    current_code_deleted = False

    if op == "codebook_import":
        imported_code_ids = list(payload.get("imported_code_ids") or [])
        created_folder_ids = list(payload.get("created_folder_ids") or [])
        affected_code_ids = [*imported_code_ids, *created_folder_ids]
        folder_list_changed = bool(created_folder_ids)
        audit_reload = bool(current_code_id)
        if direction == 0 and current_code_id in imported_code_ids:
            current_code_deleted = True
            fallback_code_id = _fallback_code_after_delete(conn, current_code_id)
            audit_reload = False
    elif op == "code_convert_to_folder":
        code_id = payload.get("code_id")
        child_code_id = payload.get("child_code_id")
        affected_code_ids = [cid for cid in [code_id, child_code_id] if cid]
        folder_list_changed = True
        if current_code_id == child_code_id and direction == 0:
            fallback_code_id = code_id
            audit_reload = False
        elif current_code_id == code_id and direction == 1:
            fallback_code_id = child_code_id or _fallback_code_after_delete(conn, code_id)
            audit_reload = False
        elif current_code_id:
            audit_reload = True
    elif op == "code_create_folder":
        folder_id = payload.get("folder_id")
        affected_code_ids = [folder_id] if folder_id else affected_code_ids
        folder_list_changed = True
        audit_reload = bool(current_code_id)
    elif op == "code_delete_folder_cascade":
        folder_id = payload.get("folder_id")
        child_ids = list(payload.get("child_ids") or [])
        affected_code_ids = [cid for cid in [folder_id, *child_ids] if cid]
        folder_list_changed = True
        audit_reload = bool(current_code_id)
    elif op == "code_indent_promote_to_folder":
        folder_id = payload.get("folder_id")
        code_ids = list(payload.get("code_ids") or [])
        affected_code_ids = [cid for cid in [folder_id, *code_ids] if cid]
        folder_list_changed = True
        audit_reload = bool(current_code_id)
    elif op == "code_rename":
        code_id = payload.get("code_id")
        if code_id:
            affected_code_ids = [code_id]
            row = conn.execute(
                "SELECT kind FROM codebook_code WHERE id = ?",
                (code_id,),
            ).fetchone()
            if row is not None and row["kind"] == "folder":
                folder_list_changed = True
                audit_reload = bool(current_code_id)

    return {
        "affected_code_ids": affected_code_ids,
        "fallback_code_id": fallback_code_id,
        "audit_reload": audit_reload,
        "folder_list_changed": folder_list_changed,
        "current_code_deleted": current_code_deleted,
    }


def _build_undo_response(
    request: Request,
    conn,
    coder_id: str,
    current_index: int,
    result: dict,
    *,
    codebook_mode: str = "coding",
    current_code_id: str | None = None,
) -> HTMLResponse:
    """Assemble the HTMX swap, status bar, optional navigate trigger, and flash hint.

    Used by both `/api/undo` and `/api/redo` after the manager has run the
    inverse mutation. `result` is the dict returned from
    `UndoManager.undo(conn)` / `redo(conn)`:
        {
            "description": str,
            "notification": str,
            "source_id": str | None,
            "flash_annotation_id": str | None,
            "codebook_changed": bool,
        }
    """
    from ace.models.assignment import assignment_position

    description = result["description"]
    notification = result.get("notification", description)
    source_id = result["source_id"]
    flash_id = result["flash_annotation_id"]
    mode = _request_codebook_mode(request, explicit=codebook_mode)

    # Determine target_index: stay where the user is unless the op was
    # bound to a different source than the one currently visible.
    target_index = current_index
    headers: dict = {}
    same_source = False

    if source_id is not None:
        position = assignment_position(conn, coder_id, source_id)
        idx = position["position"] if position is not None else None
        if idx is None:
            suffix = " (source no longer assigned)"
            description += suffix
            notification += suffix
        elif idx != current_index:
            target_index = idx
            from ace.services.shared_source_position import remember_source_position
            remember_source_position(request, conn, coder_id, source_id)
            headers["HX-Trigger"] = json.dumps(
                {"ace-navigate": {"index": target_index, "total": position["total"]}}
            )
        else:
            same_source = True

    if mode == "audit" and result.get("codebook_changed", True):
        status_html = _oob_status(notification, "ok").body.decode()
        mutation_kwargs = _audit_undo_codebook_mutation_kwargs(
            conn,
            result,
            current_code_id,
        )
        if mutation_kwargs["current_code_deleted"] and not mutation_kwargs["fallback_code_id"]:
            return HTMLResponse("", headers={"HX-Redirect": "/code"})
        return _render_codebook_mutation_response(
            request,
            conn,
            coder_id,
            current_index=current_index,
            mode=mode,
            current_code_id=current_code_id,
            affected_code_ids=mutation_kwargs["affected_code_ids"],
            fallback_code_id=mutation_kwargs["fallback_code_id"],
            audit_reload=mutation_kwargs["audit_reload"],
            folder_list_changed=mutation_kwargs["folder_list_changed"],
            status_html=status_html,
            headers=headers,
        )

    # _oob_status returns an HTMLResponse — extract its body to concat as a string.
    # It already emits an _oob_announce internally, so no separate announce call here.
    status_html = _oob_status(notification, "ok").body.decode()
    flash_html = ""
    if flash_id is not None:
        # One-shot inline script that defers to bridge.js after settle. The
        # OOB swap replaces any previous flash hint on the page so multiple
        # consecutive undo/redo ops cleanly chain.
        flash_html = (
            f'<script id="ace-undo-flash" hx-swap-oob="outerHTML">'
            f'window.addEventListener("htmx:afterSettle",function(e){{'
            f'if(window._flashAnnotation)window._flashAnnotation({json.dumps(flash_id)});'
            f'}},{{once:true}});</script>'
        )

    if (mode == "coding" and same_source and result.get("operation") in {
        "annotation_add", "annotation_delete", "annotation_merge_add",
    }):
        return _annotation_only_response(
            request, conn, coder_id, target_index, result["annotation_id"],
            extra=status_html + flash_html,
        )

    content = _render_full_coding_oob(
        request,
        conn,
        coder_id,
        target_index,
        include_sidebar=result.get("codebook_changed", True),
    )
    content += status_html + flash_html

    return HTMLResponse(content, headers=headers)


def _render_code_sidebar(request: Request, conn, coder_id: str, current_index: int) -> str:
    """Render just the code sidebar block."""
    from ace.routes.pages import _global_coding_context
    from jinja2_fragments import render_block

    templates = request.app.state.templates
    project_path = request.app.state.project_path
    ctx = _global_coding_context(conn, coder_id, project_path=project_path)
    ctx["sidebar_payload"] = _codebook_tree_payload(ctx["tree_codes"], ctx["code_counts_by_id"])
    ctx["request"] = request
    return render_block(templates.env, "coding.html", "code_sidebar", ctx)


def _codebook_tree_payload(
    tree_codes: list[dict],
    code_counts_by_id: dict[str, int],
) -> dict:
    """Return Headless Tree-friendly codebook data.

    The current sidebar renderer consumes nested Jinja rows. The Headless Tree
    adapter wants a stable item map: `root.children` gives top-level order and
    each item carries its direct child ids. Keep this translation server-side
    so the future tree island does not need to scrape sidebar DOM.
    """
    root_nodes = tree_codes[0].get("root_nodes", []) if tree_codes else []
    items = {
        "root": {
            "id": "root",
            "name": "Root",
            "kind": "folder",
            "parent_id": None,
            "level": 0,
            "children": [],
            "child_count": len(root_nodes),
            "count": 0,
        }
    }
    visited: set[str] = set()

    def visit(node: dict, parent_id: str) -> None:
        node_id = str(node["id"])
        if node_id in visited:
            return
        visited.add(node_id)

        children = node.get("children") or []
        child_ids = [str(child["id"]) for child in children]
        kind = str(node.get("kind", "code"))
        item = {
            "id": node_id,
            "name": str(node.get("name", "")),
            "kind": kind,
            "parent_id": None if parent_id == "root" else parent_id,
            "level": int(node.get("level", 1)),
            "sort_order": int(node.get("sort_order", 0)),
            "children": [],
            "child_count": len(child_ids) if kind == "folder" else 0,
            "count": int(code_counts_by_id.get(node_id, 0)) if kind == "code" else 0,
        }
        if kind == "code":
            item["colour"] = str(node.get("colour", ""))
            item["chord"] = node.get("chord")
            item["definition"] = node.get("definition") or ""
        items[node_id] = item
        items[parent_id]["children"].append(node_id)

        for child in children:
            visit(child, node_id)

    for root_node in root_nodes:
        visit(root_node, "root")

    return {
        "root_id": "root",
        "items": items,
    }


def _scope_ordering(conn, scope_parent_id: str | None) -> list[tuple[str, int]]:
    """Snapshot (id, sort_order) for every active row in the given scope.

    `scope_parent_id` is None for root scope, else a folder id. Used by the
    parent-move and cut-paste routes to capture pre-move state for undo.
    """
    rows = conn.execute(
        "SELECT id, sort_order FROM codebook_code "
        "WHERE deleted_at IS NULL "
        "AND ((? IS NULL AND parent_id IS NULL) OR parent_id = ?)",
        (scope_parent_id, scope_parent_id),
    ).fetchall()
    return [(r["id"], r["sort_order"]) for r in rows]


def _normalise_codebook_mapping_column(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value if value else None


def _codebook_mapping_select(
    *,
    field_id: str,
    label: str,
    columns: list[str],
    selected: str | None,
    optional: bool = False,
) -> str:
    options = []
    if optional:
        options.append(
            '<option value=""'
            f'{" selected" if selected is None else ""}>None</option>'
        )
    for column in columns:
        safe = html.escape(column)
        options.append(
            f'<option value="{safe}"'
            f'{" selected" if column == selected else ""}>{safe}</option>'
        )
    return (
        '<label class="ace-codebook-import-field">'
        f'<span>{html.escape(label)}</span>'
        f'<select id="{field_id}" class="ace-codebook-import-select" '
        f'data-codebook-import-map>{"".join(options)}</select>'
        '</label>'
    )


def _codebook_import_status_label(row: dict) -> str:
    if row["status"] == "new":
        return "+"
    return "x"


def _render_codebook_import_mapping_preview(ledger: dict, limit: int = 5) -> str:
    rows = ledger["rows"][:limit]
    if not rows:
        return (
            '<div class="ace-codebook-import-empty">'
            'No rows found in this file.</div>'
        )

    parts = []
    for row in rows:
        name = row["name"] or "(blank)"
        folder_path = row.get("folder_path")
        folder = (
            " \u203a ".join(folder_path)
            if folder_path
            else (row.get("group_name") or "No folder/group")
        )
        definition = row.get("definition") or "No definition"
        colour = row.get("colour") or "No colour"
        reason = row.get("reason") or (
            f'will add code in {folder}' if row["status"] == "new" else row["status"]
        )
        parts.append(
            '<div class="ace-codebook-import-preview-line">'
            f'<span class="ace-codebook-import-rownum">{row["row_number"]}</span>'
            '<span class="ace-codebook-import-line-main">'
            f'<span><b>Code name</b> {html.escape(name)}</span>'
            f'<span><b>Folder/group</b> {html.escape(folder)}</span>'
            f'<span><b>Definition</b> {html.escape(definition)}</span>'
            f'<span><b>Colour</b> {html.escape(colour)}</span>'
            f'<em>{html.escape(reason)}</em>'
            '</span></div>'
        )
    return "".join(parts)


def _render_codebook_import_review(ledger: dict, limit: int = 12) -> str:
    rows = [
        row for row in ledger["rows"]
        if row["status"] in {"new", "existing"}
    ][:limit]
    if not rows:
        return (
            '<div class="ace-codebook-import-empty">'
            'No new or existing codes to review.</div>'
        )

    parts = []
    for row in rows:
        marker = _codebook_import_status_label(row)
        name = row["name"] or f'Row {row["row_number"]}'
        folder_path = row.get("folder_path")
        folder = (
            " \u203a ".join(folder_path)
            if folder_path
            else (row.get("group_name") or "root")
        )
        note = row.get("reason") or f'row {row["row_number"]}'
        parts.append(
            f'<div class="ace-codebook-import-review-row ace-codebook-import-review-row--{html.escape(row["status"])}">'
            f'<span class="ace-codebook-import-mark">{html.escape(marker)}</span>'
            '<span class="ace-codebook-import-review-main">'
            f'<strong>{html.escape(name)}</strong>'
            f'<span>{html.escape(folder)}</span>'
            '</span>'
            f'<span class="ace-codebook-import-review-note">{html.escape(note)}</span>'
            '</div>'
        )
    return "".join(parts)


def _render_codebook_import_skipped(ledger: dict) -> str:
    skipped = [row for row in ledger["rows"] if row["status"] == "skipped"]
    if not skipped:
        return (
            '<div class="ace-codebook-import-empty">'
            'No skipped rows.</div>'
        )

    parts = []
    for row in skipped:
        name = row["name"] or f'Row {row["row_number"]}'
        parts.append(
            '<div class="ace-codebook-import-skipped-row">'
            f'<span class="ace-codebook-import-rownum">row {row["row_number"]}</span>'
            '<span class="ace-codebook-import-review-main">'
            f'<strong>{html.escape(name)}</strong>'
            f'<span>{html.escape(row["reason"])}</span>'
            '</span>'
            '</div>'
        )
    return "".join(parts)


def _codebook_import_payload(
    conn: sqlite3.Connection,
    path: Path,
    name_column: str | None,
    group_column: str | None,
    definition_column: str | None,
    colour_column: str | None,
    *,
    parsed: tuple[list[str], list[dict]] | None = None,
) -> dict:
    from ace.models.codebook import preview_codebook_csv_ledger

    if not name_column:
        return {
            "preview_html": (
                '<div class="ace-codebook-import-empty">'
                'Choose the column that contains code names.</div>'
            ),
            "review_html": (
                '<div class="ace-codebook-import-empty">'
                'Choose a code-name column to continue.</div>'
            ),
            "skipped_html": (
                '<div class="ace-codebook-import-empty">'
                'Choose a code-name column to continue.</div>'
            ),
            "codes_json": "[]",
            "new_count": 0,
            "exists_count": 0,
            "skipped_count": 0,
            "row_count": 0,
            "summary": "No code column selected",
            "import_label": "Import 0 codes",
            "disabled": True,
        }

    ledger = preview_codebook_csv_ledger(
        conn,
        path,
        name_column=name_column,
        group_column=group_column,
        definition_column=definition_column,
        colour_column=colour_column,
        parsed=parsed,
    )
    codes_for_import = ledger["importable"]
    new_count = ledger["counts"]["new"]
    exists_count = ledger["counts"]["existing"]
    skipped_count = ledger["counts"]["skipped"]
    row_count = ledger["counts"]["rows"]
    summary_parts = [f"{new_count} new"]
    if exists_count:
        summary_parts.append(f"{exists_count} existing")
    if skipped_count:
        summary_parts.append(f"{skipped_count} skipped")
    summary = " · ".join(summary_parts)
    import_label = f'Import {new_count} code{"s" if new_count != 1 else ""}'
    return {
        "preview_html": _render_codebook_import_mapping_preview(ledger),
        "review_html": _render_codebook_import_review(ledger),
        "skipped_html": _render_codebook_import_skipped(ledger),
        "codes_json": json.dumps(codes_for_import),
        "new_count": new_count,
        "exists_count": exists_count,
        "skipped_count": skipped_count,
        "row_count": row_count,
        "summary": summary,
        "import_label": import_label,
        "disabled": new_count == 0,
    }


def _agreement_error(message: str) -> str:
    return (
        '<h1 class="ace-agreement-title">Inter-Coder Agreement</h1>'
        '<div class="ace-agreement-error">'
        f'<p>{html.escape(message)}</p>'
        '<button class="ace-agreement-choose-btn" onclick="acePickAndCompute()">Choose different files</button>'
        '</div>'
    )


def _agreement_fmt(val: float | None, decimals: int = 2, is_pct: bool = False) -> str:
    if val is None:
        return "\u2013"
    if is_pct:
        return f"{val * 100:.1f}"
    return f"{val:.{decimals}f}"


def _render_agreement_results(result, dataset, loader, jinja_env) -> str:
    from ace.services.agreement_verdict import classify_code, classify_overall

    n_coders = result.n_coders

    # Context-bar totals: matched identities once, unmatched by distinct
    # source ID (same counting as the loader's validation warnings).
    matches, _ = loader._match_sources()
    total_sources = loader._total_source_identities(matches)
    all_code_names = set()
    for fd in loader._file_data:
        all_code_names |= {info["name"] for info in fd["codes"].values()}

    # Build per-code verdicts
    code_verdicts = {
        name: classify_code(m) for name, m in result.per_code.items()
    }

    # Sort codes in codebook order (by sort_order from MatchedCode)
    code_order = {c.name: c for c in dataset.codes}
    per_code_sorted = sorted(
        result.per_code.items(),
        key=lambda item: code_order[item[0]].sort_order if item[0] in code_order else 0,
    )

    # Build group structure for template (with 1-based index)
    code_groups = []
    current_group = None
    code_idx = 1
    for name, metrics in per_code_sorted:
        mc = code_order.get(name)
        group = mc.group_name if mc else None
        if group != current_group:
            code_groups.append({"type": "group", "name": group})
            current_group = group
        code_groups.append({
            "type": "code",
            "name": name,
            "metrics": metrics,
            "verdict": code_verdicts[name],
            "index": code_idx,
        })
        code_idx += 1

    # Build code index for verdict text (1-based)
    code_index = {
        item["name"]: item["index"]
        for item in code_groups
        if item["type"] == "code"
    }

    # Overall verdict (needs code_index for large codebooks)
    verdict = classify_overall(result, code_verdicts, code_index)

    # Pairwise (3+ coders)
    pairwise_sorted = []
    if n_coders >= 3 and result.pairwise:
        coder_labels = {c.id: c.label for c in dataset.coders}
        for (cid_a, cid_b), pm in sorted(
            result.pairwise.items(),
            key=lambda x: x[1].gwets_ac1 if x[1].gwets_ac1 is not None else -1,
        ):
            label = (
                f"{coder_labels.get(cid_a, cid_a)} \u2194 "
                f"{coder_labels.get(cid_b, cid_b)}"
            )
            pairwise_sorted.append((label, pm, classify_code(pm, pairwise=True)))

    status_rank = {"grey": 0, "red": 1, "amber": 2, "green": 3}
    pairwise_below_overall = [
        (label, pair_verdict.status)
        for label, _metrics, pair_verdict in pairwise_sorted
        if status_rank[pair_verdict.colour] < status_rank[verdict.colour]
    ]

    # Table numbering
    table_per_code = 1
    table_pairwise = 2 if pairwise_sorted else None
    table_full = 3 if pairwise_sorted else 2

    # Overall verdict for overall row — apply the same no-assessed-codes guard
    # as the summary card so pooled rows never endorse unassessable codebooks.
    overall_verdict = classify_code(result.overall)
    if (
        code_verdicts
        and all(v.colour == "grey" for v in code_verdicts.values())
        and overall_verdict.colour != "grey"
    ):
        from ace.services.agreement_verdict import CodeVerdict, _unassessed_summary

        n_unused = sum(1 for v in code_verdicts.values() if v.status == "not used")
        n_insufficient = sum(
            1 for v in code_verdicts.values() if v.status == "insufficient"
        )
        overall_verdict = CodeVerdict(
            status="insufficient",
            colour="grey",
            paradox=False,
            guidance=(
                f"None of the {len(code_verdicts)} codes has enough coded data "
                f"for an individual verdict ({_unassessed_summary(n_unused, n_insufficient)}). "
                "Pooling across codes cannot substitute for coded evidence."
            ),
            metadata_line=overall_verdict.metadata_line,
        )

    tmpl = jinja_env.get_template("agreement_results.html")
    return tmpl.render(
        n_coders=n_coders,
        n_sources=result.n_sources,
        n_codes=result.n_codes,
        provenance=[(coder.label, Path(coder.source_file).name) for coder in dataset.coders],
        total_sources=total_sources,
        total_codes=len(all_code_names),
        warnings=dataset.warnings,
        verdict=verdict,
        code_groups=code_groups,
        code_verdicts=code_verdicts,
        per_code_sorted=per_code_sorted,
        overall=result.overall,
        overall_verdict=overall_verdict,
        pairwise_sorted=pairwise_sorted,
        pairwise_below_overall=pairwise_below_overall,
        kappa_header="Cohen \u03ba" if n_coders == 2 else "Fleiss \u03ba",
        fmt=_agreement_fmt,
        table_per_code=table_per_code,
        table_pairwise=table_pairwise,
        table_full=table_full,
    )


def _agreement_progress(percent: int, stage: str, *, done: bool = False, error: str | None = None) -> dict:
    """Build the agreement-compute progress dict stored on app.state."""
    return {"percent": percent, "stage": stage, "done": done, "error": error}


def _agreement_generation(state) -> int:
    return int(getattr(state, "agreement_generation", 0) or 0)


def _clear_agreement_cache(state) -> int:
    """Drop cached agreement data so exports cannot serve stale results."""
    with _AGREEMENT_STATE_LOCK:
        state.agreement_generation = _agreement_generation(state) + 1
        state.agreement_fingerprints = None
        state.agreement_loader = None
        state.agreement_dataset = None
        state.agreement_result = None
        state.agreement_progress = _agreement_progress(0, "")
        return state.agreement_generation


def _agreement_is_current(state, generation: int) -> bool:
    with _AGREEMENT_STATE_LOCK:
        return _agreement_generation(state) == generation


def _publish_agreement(state, generation: int, **values) -> None:
    """Publish only to the owning generation, atomically with replacement."""
    with _AGREEMENT_STATE_LOCK:
        if _agreement_generation(state) != generation:
            raise _AgreementCancelled
        for key, value in values.items():
            setattr(state, key, value)


def _agreement_snapshot(state):
    """Capture one completed comparison before an export yields to a worker."""
    with _AGREEMENT_STATE_LOCK:
        return tuple(getattr(state, name, None) for name in (
            "agreement_loader", "agreement_dataset", "agreement_result",
        ))


def _parse_agreement_paths(paths: str | None) -> tuple[list[str] | None, str | None]:
    try:
        path_list = json.loads(paths)
    except (json.JSONDecodeError, TypeError):
        return None, "Invalid file paths."

    if not isinstance(path_list, list) or not all(isinstance(p, str) and p for p in path_list):
        return None, "Invalid file paths."

    if len(path_list) < 2:
        return None, "Select at least 2 .ace files."

    return path_list, None


def _run_agreement_preview(path_list: list[str]) -> dict:
    from ace.services.agreement_loader import AgreementLoader

    loader = AgreementLoader(preview=True)
    files = []

    for p in path_list:
        path = Path(p)
        try:
            info = loader.add_file(path)
        except Exception as exc:
            logger.warning("agreement preview could not load %s: %s", path, exc)
            files.append({
                "path": str(path),
                "filename": path.name,
                "coder_names": [],
                "source_count": 0,
                "annotation_count": 0,
                "code_count": 0,
                "warnings": [],
                "error": f"Cannot open '{path.name}': {exc}",
            })
            continue

        if info.get("error"):
            files.append({
                "path": str(path),
                "filename": path.name,
                "coder_names": [],
                "source_count": 0,
                "annotation_count": 0,
                "code_count": 0,
                "warnings": [],
                "error": info["error"],
            })
            continue

        info["code_count"] = len(loader._file_data[-1]["codes"])
        files.append(info)

    file_errors = any(f.get("error") for f in files)
    validation = {
        "valid": False,
        "error": "Select at least 2 valid .ace files.",
        "warnings": [],
    }
    if len(loader._file_data) >= 2:
        try:
            validation = loader.validate()
        except Exception:
            logger.exception("agreement preview validation failed")
            validation = {
                "valid": False,
                "error": "Cannot preview agreement. Check that the files have shared sources and codes.",
                "warnings": [],
            }

    if file_errors:
        validation = {
            **validation,
            "valid": False,
            "error": "Remove files with errors before computing agreement.",
        }

    return {
        "files": files,
        "fingerprints": loader.fingerprints if validation.get("valid") else None,
        "valid": bool(validation.get("valid")),
        "error": validation.get("error"),
        "warnings": validation.get("warnings", []),
        "matched_sources": validation.get("matched_sources"),
        "matched_codes": validation.get("matched_codes"),
        "n_coders": validation.get("n_coders"),
    }


def _render_agreement_preview(preview: dict, jinja_env) -> str:
    tmpl = jinja_env.get_template("agreement_review.html")
    return tmpl.render(
        files=preview["files"],
        paths=[f["path"] for f in preview["files"]],
        valid=preview["valid"],
        error=preview["error"],
        warnings=preview["warnings"],
        matched_sources=preview["matched_sources"],
        matched_codes=preview["matched_codes"],
        n_coders=preview["n_coders"],
    )


def _run_agreement(path_list, state, jinja_env, generation: int, fingerprints=None):
    """Worker-thread entry point: load files, build dataset, compute, render.

    Writes progress to ``state.agreement_progress``. Returns the rendered
    results HTML, or ``None`` on a handled error (progress.error set).

    The whole worker body is wrapped in a catch-all ``try/except`` so that
    any escape from the load/build/compute/render pipeline is converted into
    the standard failure state — the progress bar never spins forever on a
    500. Note: ``percent`` is unreliable when ``error`` is set (reviewer I3);
    readers should branch on ``error`` first.
    """
    from ace.services.agreement_loader import AgreementLoader
    from ace.services.agreement_computer import compute_agreement

    def check_cancelled():
        if not _agreement_is_current(state, generation):
            raise _AgreementCancelled

    def _fail(message):
        try:
            _publish_agreement(state, generation,
                               agreement_progress=_agreement_progress(0, "", error=message))
        except _AgreementCancelled:
            return _AGREEMENT_STALE
        return None

    loader = None
    try:
        check_cancelled()
        loader = AgreementLoader(fingerprints=fingerprints or {})
        for p in path_list:
            check_cancelled()
            result = loader.add_file(p)
            check_cancelled()
            if result.get("error"):
                return _fail(f"Error loading {Path(p).name}: {result['error']}")

        _publish_agreement(state, generation,
                           agreement_progress=_agreement_progress(5, "Building dataset"))

        try:
            dataset = loader.build_dataset()
        except Exception:
            return _fail(
                "Cannot compute agreement. Check that the files have shared sources and codes."
            )

        check_cancelled()
        if not dataset.sources:
            return _fail("No shared sources found across the selected files.")

        total = max(1, len(dataset.sources))

        def cb(done, stage):
            # Scale the per-source callback (0..total) into 10..99 so the bar
            # doesn't leap to 100% before the (cheap) rendering step.
            pct = 10 + int(done * 89 / total)
            _publish_agreement(state, generation,
                               agreement_progress=_agreement_progress(min(99, pct), stage))

        result = compute_agreement(dataset, progress_callback=cb, cancel_check=check_cancelled)

        check_cancelled()
        html_out = _render_agreement_results(result, dataset, loader, jinja_env)
        # Downloads use labels and offsets. Release the text before publishing.
        for source in dataset.sources:
            source.content_text = ""
        _publish_agreement(
            state, generation, agreement_loader=loader, agreement_dataset=dataset,
            agreement_result=result,
            agreement_progress=_agreement_progress(100, "Rendering results", done=True),
        )
        return html_out
    except _AgreementCancelled:
        return _AGREEMENT_STALE
    except Exception:
        if not _agreement_is_current(state, generation):
            return _AGREEMENT_STALE
        logger.exception("agreement compute failed")
        return _fail("Agreement could not be computed.")
    finally:
        if loader is not None:
            loader.release_extracted_data()

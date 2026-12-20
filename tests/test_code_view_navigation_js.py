"""Controlled response tests for audit-view navigation race handling."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_audit_navigation_ignores_superseded_responses():
    script = Path(__file__).parent / "js" / "code_view_navigation.cjs"
    result = subprocess.run(
        ["node", str(script)], capture_output=True, text=True, timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_audit_source_lookup_scales_and_refreshes():
    script = Path(__file__).parent / "js" / "code_view_source_lookup.cjs"
    result = subprocess.run(
        ["node", str(script)], capture_output=True, text=True, timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_audit_track_reorder_indexes_rows_once():
    script = Path(__file__).parent / "js" / "code_view_track_reorder.cjs"
    result = subprocess.run(
        ["node", str(script)], capture_output=True, text=True, timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_audit_editor_preserves_edits_typed_during_pending_save():
    script = Path(__file__).parent / "js" / "code_view_pending_save_draft.cjs"
    result = subprocess.run(
        ["node", str(script)], capture_output=True, text=True, timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

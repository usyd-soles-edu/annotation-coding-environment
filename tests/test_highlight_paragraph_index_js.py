"""Deterministic geometry and work-count checks for paragraph indexing."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_highlight_paragraph_index_preserves_geometry_and_scales():
    script = Path(__file__).parent / "js" / "highlight_paragraph_index.cjs"
    result = subprocess.run(
        ["node", str(script)], capture_output=True, text=True, timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

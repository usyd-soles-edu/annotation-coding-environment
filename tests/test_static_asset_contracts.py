import runpy
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("triple", [
    "aarch64-apple-darwin",
    "x86_64-apple-darwin",
    "x86_64-pc-windows-msvc",
    "x86_64-unknown-linux-gnu",
])
def test_wheel_and_sidecar_omit_unused_scripts_and_ship_the_built_tree(triple, tmp_path):
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    wheel = config["tool"]["hatch"]["build"]["targets"]["wheel"]
    excluded = set(wheel.get("exclude", []))
    assert {
        "src/ace/static/js/Sortable.min.js",
        "src/ace/static/js/fuzzysort.min.js",
        "src/ace/static/js/codebook_headless_tree_source.js",
    } <= excluded
    assert "src/ace/static/js/codebook_headless_tree.js" not in excluded

    command = runpy.run_path(str(ROOT / "scripts/build_sidecar.py"))["_nuitka_command"]
    args = command(triple, tmp_path, "ace-server")
    assert "--include-data-dir=src/ace/static=ace/static" in args
    prefix = "--noinclude-data-files="
    assert {arg.removeprefix(prefix) for arg in args if arg.startswith(prefix)} == {
        path.removeprefix("src/") for path in excluded if path.startswith("src/ace/static/")
    }


def test_apple_silicon_avoids_downloaded_intel_ccache(monkeypatch, tmp_path):
    command = runpy.run_path(str(ROOT / "scripts/build_sidecar.py"))["_nuitka_command"]
    monkeypatch.delenv("NUITKA_CCACHE_BINARY", raising=False)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    flag = "--disable-cache=ccache"
    assert flag in command("aarch64-apple-darwin", tmp_path, "ace-server")
    assert flag not in command("x86_64-apple-darwin", tmp_path, "ace-server")
    monkeypatch.setenv("NUITKA_CCACHE_BINARY", "/opt/bin/ccache")
    assert flag not in command("aarch64-apple-darwin", tmp_path, "ace-server")
    monkeypatch.delenv("NUITKA_CCACHE_BINARY")
    monkeypatch.setattr(shutil, "which", lambda name: "/opt/bin/ccache")
    assert flag not in command("aarch64-apple-darwin", tmp_path, "ace-server")


def test_headless_tree_distribution_matches_source():
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts" / "check_headless_tree_sync.py"),
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_base_template_loads_notes_module_before_bridge():
    base = (ROOT / "src" / "ace" / "templates" / "base.html").read_text(
        encoding="utf-8"
    )
    notes_idx = base.index("/static/js/ace_notes.js")
    bridge_idx = base.index("/static/js/bridge.js")
    assert notes_idx < bridge_idx


def test_notes_module_exposes_lifecycle_contract():
    notes = (ROOT / "src" / "ace" / "static" / "js" / "ace_notes.js").read_text(
        encoding="utf-8"
    )
    assert "window.aceInitNotes = aceInitNotes" in notes
    assert 'document.addEventListener("htmx:load"' in notes


def test_notes_module_exposes_drawer_state_contract():
    notes = (ROOT / "src" / "ace" / "static" / "js" / "ace_notes.js").read_text(
        encoding="utf-8"
    )
    assert "window.aceIsNoteDrawerOpen = _isDrawerOpen" in notes


def test_coding_keyboard_module_loads_before_bridge():
    base = (ROOT / "src" / "ace" / "templates" / "base.html").read_text(
        encoding="utf-8"
    )
    keyboard_idx = base.index("/static/js/coding_keyboard.js")
    bridge_idx = base.index("/static/js/bridge.js")
    assert keyboard_idx < bridge_idx


def test_source_horizontal_sentence_aliases_removed():
    bridge = (ROOT / "src" / "ace" / "static" / "js" / "bridge.js").read_text(
        encoding="utf-8"
    )
    assert "Aliases for ↑ / ↓" not in bridge
    assert "sentencesR" not in bridge
    assert "sentencesL" not in bridge


def test_bridge_no_longer_describes_codebook_slash_commands():
    bridge = (ROOT / "src" / "ace" / "static" / "js" / "bridge.js").read_text(
        encoding="utf-8"
    )
    assert "slash commands" not in bridge.lower()


def test_headless_tree_controller_exposes_mode_policy_contract():
    tree_source = (
        ROOT / "src" / "ace" / "static" / "js" / "codebook_headless_tree_source.js"
    ).read_text(encoding="utf-8")

    assert "const MODE_POLICIES = Object.freeze" in tree_source
    assert "getMode: currentCodebookMode" in tree_source
    assert "modePolicy: function () { return { ...modePolicy() }; }" in tree_source
    assert "isCodingMode" in tree_source
    assert "isAuditMode" in tree_source
    assert "isReadonlyMode" in tree_source


def test_headless_tree_create_actions_follow_codebook_editing_policy():
    tree_source = (
        ROOT / "src" / "ace" / "static" / "js" / "codebook_headless_tree_source.js"
    ).read_text(encoding="utf-8")

    assert "codebookEditingDisabled() || firstVisibleCodeItem()" in tree_source
    assert "codeApplicationDisabled() || firstVisibleCodeItem()" not in tree_source

import re
import sqlite3

import pytest

from ace.db.connection import create_project
from ace.models.annotation import add_annotation, delete_annotation
from ace.models.assignment import add_assignment
from ace.models.codebook import (
    add_code,
    add_folder,
    compute_codebook_hash,
    delete_code,
    export_codebook_to_csv,
    import_codebook_from_csv,
    import_selected_codes,
    inspect_codebook_csv,
    list_codes,
    move_code_to_parent,
    next_colour,
    preview_codebook_csv,
    preview_codebook_csv_ledger,
    restore_code,
    update_code,
)
from ace.models.project import add_coder
from ace.models.source import add_source

def _filter_codes(rows):
    """Return only kind='code' rows from a list_codes() result."""
    return [r for r in rows if r["kind"] == "code"]


def _resolve_group_name(conn, code_id):
    """Look up the parent folder's name for a code, or None if at root."""
    row = conn.execute(
        """
        SELECT f.name
        FROM codebook_code c
        LEFT JOIN codebook_code f
               ON f.id = c.parent_id AND f.kind = 'folder'
        WHERE c.id = ?
        """,
        (code_id,),
    ).fetchone()
    return row[0] if row and row[0] else None


def test_add_code(tmp_db):
    conn = create_project(tmp_db, "Test")
    cid = add_code(conn, "Theme A", "#FF0000")
    assert isinstance(cid, str)
    assert len(cid) == 32
    row = conn.execute("SELECT * FROM codebook_code WHERE id = ?", (cid,)).fetchone()
    assert row["name"] == "Theme A"
    assert row["colour"] == "#FF0000"


def test_add_duplicate_name_raises(tmp_db):
    conn = create_project(tmp_db, "Test")
    add_code(conn, "Theme A", "#FF0000")
    with pytest.raises(sqlite3.IntegrityError):
        add_code(conn, "Theme A", "#00FF00")


def test_update_code(tmp_db):
    conn = create_project(tmp_db, "Test")
    cid = add_code(conn, "Theme A", "#FF0000")
    update_code(conn, cid, name="Theme B", colour="#00FF00")
    row = conn.execute("SELECT * FROM codebook_code WHERE id = ?", (cid,)).fetchone()
    assert row["name"] == "Theme B"
    assert row["colour"] == "#00FF00"


def test_delete_code_soft_deletes_row(tmp_db):
    """delete_code is now a soft-delete: row remains, deleted_at is set."""
    conn = create_project(tmp_db, "Test")
    cid = add_code(conn, "Theme A", "#FF0000")
    annotations, children = delete_code(conn, cid)

    # Returns a tuple (no annotations and no children for a leaf code)
    assert annotations == []
    assert children == []

    # Row still exists, but deleted_at is populated
    row = conn.execute("SELECT * FROM codebook_code WHERE id = ?", (cid,)).fetchone()
    assert row is not None
    assert row["deleted_at"] is not None

    # list_codes filters out soft-deleted entries
    assert list_codes(conn) == []


def test_delete_code_soft_deletes_code_and_annotations(tmp_db):
    """delete_code soft-deletes code and all its active annotations, returning their IDs."""
    conn = create_project(tmp_db, "Test")
    coder_id = add_coder(conn, "alice")
    src1 = add_source(conn, "src1", "hello world", "file", filename="src1.txt")
    src2 = add_source(conn, "src2", "test data", "file", filename="src2.txt")
    add_assignment(conn, src1, coder_id)
    add_assignment(conn, src2, coder_id)

    code_id = add_code(conn, "Frustration", "#FF0000")
    a1 = add_annotation(conn, src1, coder_id, code_id, 0, 5, "hello")
    a2 = add_annotation(conn, src2, coder_id, code_id, 0, 4, "test")

    annotations, children = delete_code(conn, code_id)

    assert sorted(annotations) == sorted([a1, a2])
    assert children == []

    # Code is soft-deleted (row remains, deleted_at set)
    row = conn.execute(
        "SELECT deleted_at FROM codebook_code WHERE id = ?", (code_id,)
    ).fetchone()
    assert row is not None
    assert row["deleted_at"] is not None

    # Both annotations are soft-deleted
    for ann_id in (a1, a2):
        ann = conn.execute(
            "SELECT deleted_at FROM annotation WHERE id = ?", (ann_id,)
        ).fetchone()
        assert ann["deleted_at"] is not None

    # list_codes filters out soft-deleted
    assert list_codes(conn) == []


def test_delete_code_only_soft_deletes_active_annotations(tmp_db):
    """If an annotation is already soft-deleted, delete_code should NOT include it in returned IDs."""
    conn = create_project(tmp_db, "Test")
    coder_id = add_coder(conn, "alice")
    src1 = add_source(conn, "src1", "hello world", "file", filename="src1.txt")
    add_assignment(conn, src1, coder_id)

    code_id = add_code(conn, "Theme A", "#FF0000")
    a_active = add_annotation(conn, src1, coder_id, code_id, 0, 5, "hello")
    a_already_deleted = add_annotation(conn, src1, coder_id, code_id, 6, 11, "world")
    delete_annotation(conn, a_already_deleted)

    annotations, children = delete_code(conn, code_id)

    # Only the previously-active annotation is in the returned list
    assert annotations == [a_active]
    assert children == []


def test_restore_code_clears_deleted_at(tmp_db):
    """restore_code clears deleted_at on the code and the listed annotations atomically."""
    conn = create_project(tmp_db, "Test")
    coder_id = add_coder(conn, "alice")
    src1 = add_source(conn, "src1", "hello world", "file", filename="src1.txt")
    add_assignment(conn, src1, coder_id)

    code_id = add_code(conn, "Joy", "#00FF00")
    a1 = add_annotation(conn, src1, coder_id, code_id, 0, 5, "hello")
    annotations, _children = delete_code(conn, code_id)
    assert annotations == [a1]

    restore_code(conn, code_id, annotations)

    rows = list_codes(conn)
    assert len(rows) == 1
    assert rows[0]["id"] == code_id

    ann = conn.execute(
        "SELECT deleted_at FROM annotation WHERE id = ?", (a1,)
    ).fetchone()
    assert ann["deleted_at"] is None


def test_restore_code_with_no_annotations(tmp_db):
    """restore_code works when the affected list is empty (code with no annotations)."""
    conn = create_project(tmp_db, "Test")
    cid = add_code(conn, "Lonely", "#123456")
    annotations, _children = delete_code(conn, cid)
    assert annotations == []

    restore_code(conn, cid, annotations)
    codes = list_codes(conn)
    assert len(codes) == 1
    assert codes[0]["id"] == cid


def test_codebook_hash_deterministic(tmp_db):
    conn = create_project(tmp_db, "Test")
    add_code(conn, "Theme A", "#FF0000")
    add_code(conn, "Theme B", "#00FF00")
    h1 = compute_codebook_hash(conn)
    h2 = compute_codebook_hash(conn)
    assert h1 == h2
    assert len(h1) == 64


def test_import_codebook_from_csv(tmp_db, tmp_path):
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text(
        "name,colour\n"
        "Theme A,#FF0000\n"
        "Theme B,#00FF00\n"
    )
    count = import_codebook_from_csv(conn, csv_path)
    assert count == 2
    codes = _filter_codes(list_codes(conn))
    assert len(codes) == 2
    assert codes[0]["name"] == "Theme A"
    assert codes[1]["name"] == "Theme B"


def test_import_csv_optional_colour(tmp_db, tmp_path):
    """Import CSV with no colour column — colours auto-assigned."""
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text("name,description\nAlpha,First\nBeta,Second\n")
    count = import_codebook_from_csv(conn, csv_path)
    assert count == 2
    codes = _filter_codes(list_codes(conn))
    assert all(re.match(r"^#[0-9A-F]{6}$", c["colour"]) for c in codes)


def test_import_csv_skips_empty_names(tmp_db, tmp_path):
    """Rows with empty name are skipped."""
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text("name,colour\nAlpha,#FF0000\n,#00FF00\n  ,#0000FF\n")
    count = import_codebook_from_csv(conn, csv_path)
    assert count == 1


def test_import_csv_dedup_names(tmp_db, tmp_path):
    """Duplicate names in CSV: keep first, skip subsequent."""
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text("name,colour\nAlpha,#FF0000\nAlpha,#00FF00\nBeta,#0000FF\n")
    count = import_codebook_from_csv(conn, csv_path)
    assert count == 2
    codes = _filter_codes(list_codes(conn))
    assert codes[0]["name"] == "Alpha"  # first occurrence kept
    assert codes[1]["name"] == "Beta"


def test_import_csv_uses_valid_colours_and_skips_invalid_rows(tmp_db, tmp_path):
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text("name,colour\nAlpha,#123abc\nBeta,\nGamma,red\n")
    ledger = preview_codebook_csv_ledger(conn, csv_path)
    assert [row["status"] for row in ledger["rows"]] == ["new", "new", "skipped"]
    assert ledger["rows"][2]["reason"] == "invalid colour (use #RRGGBB)"
    assert [row["colour"] for row in ledger["importable"]] == ["#123abc", next_colour(1)]
    count = import_codebook_from_csv(conn, csv_path)
    assert count == 2
    codes = _filter_codes(list_codes(conn))
    assert [(code["name"], code["colour"]) for code in codes] == [
        ("Alpha", "#123abc"), ("Beta", next_colour(1))
    ]


def test_colour_column_can_be_left_unmapped(tmp_db, tmp_path):
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text("name,colour\nAlpha,red\n", encoding="utf-8")
    preview = preview_codebook_csv(conn, csv_path, colour_column="")
    assert preview[0]["colour"] == next_colour(0)


def test_import_csv_atomic_rollback(tmp_db, tmp_path):
    """Import is atomic — raises ValueError if no name column."""
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text("colour\n#FF0000\n#00FF00\n")
    with pytest.raises(ValueError, match="name"):
        import_codebook_from_csv(conn, csv_path)
    assert list_codes(conn) == []


def test_import_csv_utf8_bom(tmp_db, tmp_path):
    """Handle UTF-8 BOM from Excel exports."""
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_bytes(b"\xef\xbb\xbfname,colour\nAlpha,#FF0000\n")
    count = import_codebook_from_csv(conn, csv_path)
    assert count == 1
    codes = _filter_codes(list_codes(conn))
    assert codes[0]["name"] == "Alpha"


def test_import_csv_latin1_encoding(tmp_db, tmp_path):
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_bytes("name,group,definition\nCafé,Theme,Définition\n".encode("latin-1"))

    count = import_codebook_from_csv(conn, csv_path)

    assert count == 1
    codes = _filter_codes(list_codes(conn))
    assert codes[0]["name"] == "Café"


def test_import_csv_cp1252_preferred_before_latin1(tmp_db, tmp_path):
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_bytes(
        "name,definition\n".encode("ascii")
        + "Smart quote,Student said \u201cyes\u201d\n".encode("cp1252")
    )

    count = import_codebook_from_csv(conn, csv_path)

    assert count == 1
    code = _filter_codes(list_codes(conn))[0]
    assert code["definition"] == "Student said \u201cyes\u201d"
    assert "\x93" not in code["definition"]
    assert "\x94" not in code["definition"]


def test_inspect_codebook_csv_latin1_encoding(tmp_db, tmp_path):
    csv_path = tmp_path / "codes.csv"
    csv_path.write_bytes(
        "Nom du café,Groupe,Définition\nCafé,Thème,Texte\n".encode("latin-1")
    )

    inspected = inspect_codebook_csv(csv_path)

    assert inspected["columns"] == ["Nom du café", "Groupe", "Définition"]
    assert inspected["sample_rows"][0]["Nom du café"] == "Café"


def test_inspect_codebook_csv_reads_only_sample_rows(monkeypatch, tmp_path):
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text("name\nAlpha\nBeta\n", encoding="utf-8")

    class FailingAfterFirstRow:
        fieldnames = ["name"]

        def __iter__(self):
            yield {"name": "Alpha"}
            raise AssertionError("read past requested sample")

    monkeypatch.setattr(
        "ace.models.codebook.csv.DictReader", lambda _file: FailingAfterFirstRow()
    )

    inspected = inspect_codebook_csv(csv_path, sample_limit=1)

    assert inspected["sample_rows"] == [{"name": "Alpha"}]


def test_preview_codebook_csv_ledger_latin1_encoding(tmp_db, tmp_path):
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_bytes("name,group,definition\nCafé,Thème,Texte\n".encode("latin-1"))

    ledger = preview_codebook_csv_ledger(conn, csv_path)

    assert ledger["importable"][0]["name"] == "Café"
    assert ledger["importable"][0]["group_name"] == "Thème"


def test_preview_marks_existing_codes(tmp_db, tmp_path):
    """Preview marks codes that already exist in the project."""
    conn = create_project(tmp_db, "Test")
    add_code(conn, "Alpha", "#FF0000")

    csv_path = tmp_path / "codes.csv"
    csv_path.write_text("name\nAlpha\nBeta\n")

    preview = preview_codebook_csv(conn, csv_path)
    assert len(preview) == 2
    assert preview[0]["name"] == "Alpha"
    assert preview[0]["exists"] is True
    assert preview[1]["name"] == "Beta"
    assert preview[1]["exists"] is False


def test_preview_empty_csv(tmp_db, tmp_path):
    """Preview of CSV with only header returns empty list."""
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text("name,colour\n")

    preview = preview_codebook_csv(conn, csv_path)
    assert preview == []


def test_preview_no_existing_codes(tmp_db, tmp_path):
    """Preview with no codes in DB marks all as not existing."""
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text("name,colour\nAlpha,#FF0000\nBeta,#00FF00\n")

    preview = preview_codebook_csv(conn, csv_path)
    assert all(not p["exists"] for p in preview)


def test_inspect_codebook_csv_detects_flexible_columns(tmp_db, tmp_path):
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text(
        "Code Label,Theme,Dictionary Definition\n"
        "Access,Equity,Barriers to using a service\n"
    )

    inspected = inspect_codebook_csv(csv_path)

    assert inspected["detected"] == {
        "name": "Code Label",
        "group": "Theme",
        "definition": "Dictionary Definition",
        "colour": None,
    }
    assert inspected["columns"] == ["Code Label", "Theme", "Dictionary Definition"]


def test_preview_codebook_csv_accepts_selected_columns(tmp_db, tmp_path):
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text(
        "Code Label,Theme,Dictionary Definition\n"
        "Access,Equity,Barriers to using a service\n"
    )

    preview = preview_codebook_csv(
        conn,
        csv_path,
        name_column="Code Label",
        group_column="Theme",
        definition_column="Dictionary Definition",
    )

    assert preview[0]["name"] == "Access"
    assert preview[0]["group_name"] == "Equity"
    assert preview[0]["definition"] == "Barriers to using a service"
    assert preview[0]["exists"] is False


def test_preview_codebook_csv_ledger_reports_add_existing_and_skipped(tmp_db, tmp_path):
    conn = create_project(tmp_db, "Test")
    add_code(conn, "Existing", "#111111")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text(
        "name,group,definition\n"
        "New Code,Workflow,Imported definition\n"
        "Existing,Workflow,Should not update\n"
        ",Workflow,Missing name\n"
        "New Code,Workflow,Duplicate row\n",
        encoding="utf-8",
    )

    ledger = preview_codebook_csv_ledger(
        conn,
        csv_path,
        name_column="name",
        group_column="group",
        definition_column="definition",
    )

    assert ledger["row_count"] == 4
    assert ledger["fieldnames"] == ["name", "group", "definition"]
    assert [row["status"] for row in ledger["rows"]] == [
        "new",
        "existing",
        "skipped",
        "skipped",
    ]
    assert ledger["rows"][0]["name"] == "New Code"
    assert ledger["rows"][0]["group_name"] == "Workflow"
    assert ledger["rows"][0]["definition"] == "Imported definition"
    assert ledger["rows"][0]["row_number"] == 2
    assert ledger["rows"][1]["reason"] == "already in this project"
    assert ledger["rows"][2]["reason"] == "missing code name"
    assert ledger["rows"][3]["reason"] == "duplicate in this file"
    assert [row["name"] for row in ledger["importable"]] == ["New Code"]
    assert ledger["counts"] == {
        "rows": 4,
        "new": 1,
        "existing": 1,
        "skipped": 2,
    }


def test_preview_codebook_csv_ledger_handles_short_rows(tmp_db, tmp_path):
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text(
        "name,group,definition\n"
        "New Code\n"
        ",Workflow\n",
        encoding="utf-8",
    )

    ledger = preview_codebook_csv_ledger(
        conn,
        csv_path,
        name_column="name",
        group_column="group",
        definition_column="definition",
    )
    legacy_preview = preview_codebook_csv(
        conn,
        csv_path,
        name_column="name",
        group_column="group",
        definition_column="definition",
    )

    assert ledger["rows"][0]["status"] == "new"
    assert ledger["rows"][0]["group_name"] is None
    assert ledger["rows"][0]["definition"] is None
    assert ledger["rows"][1]["status"] == "skipped"
    assert ledger["rows"][1]["reason"] == "missing code name"
    assert legacy_preview[0]["name"] == "New Code"


def test_preview_codebook_csv_ledger_preserves_colour_sequence(tmp_db, tmp_path):
    conn = create_project(tmp_db, "Test")
    add_code(conn, "Existing", "#111111")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text(
        "name\n"
        "Existing\n"
        "New Code\n",
        encoding="utf-8",
    )

    legacy_preview = preview_codebook_csv(conn, csv_path)
    ledger = preview_codebook_csv_ledger(conn, csv_path)

    assert legacy_preview[1]["name"] == "New Code"
    assert ledger["importable"][0]["name"] == "New Code"
    assert ledger["importable"][0]["colour"] == legacy_preview[1]["colour"]


def test_preview_codebook_csv_still_returns_existing_shape(tmp_db, tmp_path):
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text(
        "name,group,definition\nAlpha,Theme,Definition\n", encoding="utf-8"
    )

    preview = preview_codebook_csv(conn, csv_path)

    assert preview == [
        {
            "name": "Alpha",
            "colour": preview[0]["colour"],
            "group_name": "Theme",
            "definition": "Definition",
            "exists": False,
        }
    ]


def test_export_codebook_to_csv(tmp_db, tmp_path):
    conn = create_project(tmp_db, "Test")
    add_code(conn, "Alpha", "#FF0000")
    add_code(conn, "Beta", "#00FF00")
    out = tmp_path / "out.csv"
    count = export_codebook_to_csv(conn, out)
    assert count == 2
    content = out.read_text()
    assert "name,group,definition" in content
    assert "Alpha," in content
    assert "Beta," in content


def test_import_selected_codes(tmp_db):
    """Import a list of codes into an empty project."""
    conn = create_project(tmp_db, "Test")
    codes_to_import = [
        {"name": "Alpha", "colour": "#FF0000"},
        {"name": "Beta", "colour": "#00FF00"},
    ]
    inserted = import_selected_codes(conn, codes_to_import)
    assert len(inserted.code_ids) == 2
    assert inserted.created_folder_ids == []
    assert all(isinstance(cid, str) for cid in inserted.code_ids)
    codes = _filter_codes(list_codes(conn))
    assert len(codes) == 2
    assert codes[0]["name"] == "Alpha"
    assert codes[1]["name"] == "Beta"
    # Inserted IDs match what's now in the DB
    assert {c["id"] for c in codes} == set(inserted.code_ids)


def test_import_selected_codes_stores_definition(tmp_db):
    conn = create_project(tmp_db, "Test")
    inserted = import_selected_codes(
        conn,
        [
            {
                "name": "Access",
                "colour": "#FF0000",
                "definition": "Barriers to using a service",
            }
        ],
    )

    row = conn.execute(
        "SELECT definition FROM codebook_code WHERE id = ?", (inserted.code_ids[0],)
    ).fetchone()
    assert row["definition"] == "Barriers to using a service"


def test_import_selected_appends_sort_order(tmp_db):
    """Imported codes get sort_order after existing max."""
    conn = create_project(tmp_db, "Test")
    add_code(conn, "Existing", "#999999")  # sort_order = 1

    codes_to_import = [{"name": "New", "colour": "#FF0000"}]
    import_selected_codes(conn, codes_to_import)

    codes = _filter_codes(list_codes(conn))
    assert len(codes) == 2
    assert codes[0]["name"] == "Existing"
    assert codes[0]["sort_order"] == 1
    assert codes[1]["name"] == "New"
    assert codes[1]["sort_order"] == 2


def test_import_selected_skips_existing(tmp_db):
    """Codes whose name already exists in DB are skipped (safety net)."""
    conn = create_project(tmp_db, "Test")
    add_code(conn, "Alpha", "#FF0000")

    codes_to_import = [
        {"name": "Alpha", "colour": "#00FF00"},  # exists — skip
        {"name": "Beta", "colour": "#0000FF"},    # new — insert
    ]
    inserted = import_selected_codes(conn, codes_to_import)
    assert len(inserted.code_ids) == 1
    codes = _filter_codes(list_codes(conn))
    assert len(codes) == 2
    assert codes[0]["colour"] == "#FF0000"  # original colour kept


def test_import_selected_empty_list(tmp_db):
    """Empty list returns [], no DB changes."""
    conn = create_project(tmp_db, "Test")
    inserted = import_selected_codes(conn, [])
    assert inserted.code_ids == []
    assert inserted.created_folder_ids == []
    assert list_codes(conn) == []


def test_add_code_with_parent(tmp_db):
    """add_code accepts optional parent_id pointing to a folder."""
    conn = create_project(tmp_db, "Test")
    fid = add_folder(conn, "Emotions")
    cid = add_code(conn, "Happy", "#FF0000", parent_id=fid)
    row = conn.execute("SELECT parent_id FROM codebook_code WHERE id = ?", (cid,)).fetchone()
    assert row["parent_id"] == fid


def test_add_code_without_parent(tmp_db):
    """add_code without parent_id stores NULL."""
    conn = create_project(tmp_db, "Test")
    cid = add_code(conn, "Happy", "#FF0000")
    row = conn.execute("SELECT parent_id FROM codebook_code WHERE id = ?", (cid,)).fetchone()
    assert row["parent_id"] is None


def test_move_code_to_parent_sets_folder(tmp_db):
    """move_code_to_parent attaches a code under a folder."""
    conn = create_project(tmp_db, "Test")
    cid = add_code(conn, "Happy", "#FF0000")
    fid = add_folder(conn, "Emotions")
    move_code_to_parent(conn, cid, fid)
    row = conn.execute("SELECT parent_id FROM codebook_code WHERE id = ?", (cid,)).fetchone()
    assert row["parent_id"] == fid


def test_move_code_to_parent_clears_to_root(tmp_db):
    """move_code_to_parent(None) lifts a code back to root."""
    conn = create_project(tmp_db, "Test")
    fid = add_folder(conn, "Emotions")
    cid = add_code(conn, "Happy", "#FF0000", parent_id=fid)
    move_code_to_parent(conn, cid, None)
    row = conn.execute("SELECT parent_id FROM codebook_code WHERE id = ?", (cid,)).fetchone()
    assert row["parent_id"] is None


def test_codebook_hash_includes_parent(tmp_db):
    """Hash changes when a code's parent_id changes."""
    conn = create_project(tmp_db, "Test")
    cid = add_code(conn, "Happy", "#FF0000")
    fid = add_folder(conn, "Emotions")
    h1 = compute_codebook_hash(conn)
    move_code_to_parent(conn, cid, fid)
    h2 = compute_codebook_hash(conn)
    assert h1 != h2


def test_codebook_hash_excludes_sort_order(tmp_db):
    """Reorders should NOT change the hash (per amendments §3.5.7)."""
    from ace.models.codebook import reorder_codes
    conn = create_project(tmp_db, "Test")
    a = add_code(conn, "Alpha", "#FF0000")
    b = add_code(conn, "Beta", "#00FF00")
    h1 = compute_codebook_hash(conn)
    # Swap order — should not affect hash.
    reorder_codes(conn, [b, a])
    h2 = compute_codebook_hash(conn)
    assert h1 == h2


def test_parse_csv_with_group_column(tmp_db, tmp_path):
    """CSV with name + group columns creates parent folders and links codes."""
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text("name,group\nHappy,Emotions\nSad,Emotions\nIdentity,Themes\n")
    count = import_codebook_from_csv(conn, csv_path)
    assert count == 3
    codes = _filter_codes(list_codes(conn))
    by_name = {c["name"]: c for c in codes}
    assert _resolve_group_name(conn, by_name["Happy"]["id"]) == "Emotions"
    assert _resolve_group_name(conn, by_name["Sad"]["id"]) == "Emotions"
    assert _resolve_group_name(conn, by_name["Identity"]["id"]) == "Themes"


def test_parse_csv_strips_group_whitespace(tmp_db, tmp_path):
    """Group names have whitespace stripped, casing preserved."""
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text("name,group\nHappy,  Emotions  \nSad,ICR Codes\n")
    import_codebook_from_csv(conn, csv_path)
    codes = _filter_codes(list_codes(conn))
    by_name = {c["name"]: c for c in codes}
    assert _resolve_group_name(conn, by_name["Happy"]["id"]) == "Emotions"
    assert _resolve_group_name(conn, by_name["Sad"]["id"]) == "ICR Codes"


def test_parse_csv_empty_group_is_null(tmp_db, tmp_path):
    """Empty group value in CSV leaves the code at root (no parent folder)."""
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text("name,group\nHappy,Emotions\nUngrouped,\n")
    import_codebook_from_csv(conn, csv_path)
    codes = _filter_codes(list_codes(conn))
    by_name = {c["name"]: c for c in codes}
    assert _resolve_group_name(conn, by_name["Happy"]["id"]) == "Emotions"
    assert _resolve_group_name(conn, by_name["Ungrouped"]["id"]) is None
    assert by_name["Ungrouped"]["parent_id"] is None


def test_parse_csv_colour_column_ignored(tmp_db, tmp_path):
    """Old CSV with colour column — colour ignored, auto-assigned, group used."""
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text("name,colour,group\nHappy,#FF0000,Emotions\n")
    import_codebook_from_csv(conn, csv_path)
    codes = _filter_codes(list_codes(conn))
    assert _resolve_group_name(conn, codes[0]["id"]) == "Emotions"


def test_parse_csv_duplicate_names_different_groups(tmp_db, tmp_path):
    """Same code name in different groups — first kept, second skipped."""
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text("name,group\nHappy,Emotions\nHappy,Wellbeing\nSad,Emotions\n")
    count = import_codebook_from_csv(conn, csv_path)
    assert count == 2
    codes = _filter_codes(list_codes(conn))
    assert len(codes) == 2
    by_name = {c["name"]: c for c in codes}
    assert "Happy" in by_name
    assert _resolve_group_name(conn, by_name["Happy"]["id"]) == "Emotions"


def test_parse_csv_reuses_existing_folder(tmp_db, tmp_path):
    """If a folder by the same name already exists, the import reuses it."""
    conn = create_project(tmp_db, "Test")
    fid = add_folder(conn, "Emotions")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text("name,group\nHappy,Emotions\nSad,Emotions\n")
    import_codebook_from_csv(conn, csv_path)
    folders = conn.execute(
        "SELECT id, name FROM codebook_code "
        "WHERE kind='folder' AND deleted_at IS NULL"
    ).fetchall()
    assert len(folders) == 1
    assert folders[0]["id"] == fid


def test_preview_includes_group_name(tmp_db, tmp_path):
    """preview_codebook_csv includes group_name in output."""
    conn = create_project(tmp_db, "Test")
    csv_path = tmp_path / "codes.csv"
    csv_path.write_text("name,group\nHappy,Emotions\nSad,Emotions\n")
    preview = preview_codebook_csv(conn, csv_path)
    assert preview[0]["group_name"] == "Emotions"
    assert preview[1]["group_name"] == "Emotions"


def test_import_selected_with_group(tmp_db):
    """import_selected_codes converts group_name into a parent folder."""
    conn = create_project(tmp_db, "Test")
    codes = [
        {"name": "Happy", "colour": "#FF0000", "group_name": "Emotions"},
        {"name": "Identity", "colour": "#00FF00", "group_name": "Themes"},
    ]
    inserted = import_selected_codes(conn, codes)
    assert _resolve_group_name(conn, inserted.code_ids[0]) == "Emotions"
    assert _resolve_group_name(conn, inserted.code_ids[1]) == "Themes"
    assert len(inserted.created_folder_ids) == 2


def test_export_csv_includes_group(tmp_db, tmp_path):
    """Exported codebook preserves group, definition and colour."""
    conn = create_project(tmp_db, "Test")
    fid = add_folder(conn, "Emotions")
    add_code(conn, "Happy", "#FF0000", parent_id=fid, definition="Positive affect")
    add_code(conn, "Ungrouped", "#00FF00")
    out = tmp_path / "out.csv"
    export_codebook_to_csv(conn, out)
    content = out.read_text()
    assert "name,group,definition,colour" in content
    assert "Happy,Emotions,Positive affect,#FF0000" in content
    assert "Ungrouped,,,#00FF00" in content


def test_round_trip_export_then_import_is_idempotent(tmp_path):
    """Round-trip test: export → wipe → import preserves the tree shape."""
    db = tmp_path / "rt.ace"
    conn = create_project(db, "Test")
    fid = add_folder(conn, "Themes")
    add_code(conn, "Identity", "#D55E00", parent_id=fid, definition="How participants describe self or group membership")
    add_code(conn, "Trust", "#0072B2")  # root

    csv_path = tmp_path / "exported.csv"
    export_codebook_to_csv(conn, csv_path)

    # Wipe the codebook. parent_id has ON DELETE SET NULL so the bulk DELETE
    # is fine; nothing else references codebook_code in this test.
    conn.execute("DELETE FROM codebook_code")
    conn.commit()

    import_codebook_from_csv(conn, csv_path)

    folders = conn.execute(
        "SELECT name FROM codebook_code "
        "WHERE kind='folder' AND deleted_at IS NULL"
    ).fetchall()
    assert [r["name"] for r in folders] == ["Themes"]

    codes = _filter_codes(list_codes(conn))
    by_name = {c["name"]: c for c in codes}
    assert set(by_name) == {"Identity", "Trust"}
    assert _resolve_group_name(conn, by_name["Identity"]["id"]) == "Themes"
    assert _resolve_group_name(conn, by_name["Trust"]["id"]) is None
    assert by_name["Identity"]["definition"] == "How participants describe self or group membership"
    assert by_name["Identity"]["colour"] == "#D55E00"
    assert by_name["Trust"]["colour"] == "#0072B2"
    conn.close()


# ---------------------------------------------------------------------------
# F6 — sort_order collision in CSV import
# ---------------------------------------------------------------------------


def test_import_selected_codes_no_sort_order_collision_when_folders_created(tmp_db):
    """Mid-loop folder creation must not collide with later code sort_orders.

    Bug: pre-fix the loop precomputed `max_order` once and used
    `max_order + i + 1` for codes, while `_ensure_folder` stamped the
    folder with `MAX(sort_order) + 1`. After the first folder insert the
    folder grabbed the same slot the next code was about to take.
    """
    conn = create_project(tmp_db, "Test")
    add_code(conn, "Existing", "#999999")  # baseline sort_order=1
    codes = [
        {"name": "Happy", "colour": "#FF0000", "group_name": "Emotions"},
        {"name": "Sad", "colour": "#00FF00", "group_name": "Emotions"},  # reuses folder
        {"name": "Identity", "colour": "#0000FF", "group_name": "Themes"},  # NEW folder mid-loop
        {"name": "Trust", "colour": "#FFFF00", "group_name": "Themes"},
    ]
    import_selected_codes(conn, codes)

    rows = conn.execute(
        "SELECT name, sort_order FROM codebook_code "
        "WHERE deleted_at IS NULL ORDER BY sort_order"
    ).fetchall()
    sort_orders = [r["sort_order"] for r in rows]
    # All sort_orders must be unique — collision would put two rows on
    # the same slot and the visible order would depend on insertion order
    # / id rather than the user-intended sequence.
    assert len(sort_orders) == len(set(sort_orders)), (
        f"duplicate sort_order in {[(r['name'], r['sort_order']) for r in rows]}"
    )


def test_import_codebook_from_csv_no_sort_order_collision(tmp_path):
    """Same collision check for the CSV file path."""
    db = tmp_path / "rt.ace"
    conn = create_project(db, "Test")
    add_code(conn, "Existing", "#999999")

    csv_path = tmp_path / "in.csv"
    csv_path.write_text(
        "name,colour,group\n"
        "Happy,#FF0000,Emotions\n"
        "Sad,#00FF00,Emotions\n"
        "Identity,#0000FF,Themes\n"
        "Trust,#FFFF00,Themes\n",
        encoding="utf-8",
    )
    import_codebook_from_csv(conn, csv_path)

    rows = conn.execute(
        "SELECT name, sort_order FROM codebook_code "
        "WHERE deleted_at IS NULL ORDER BY sort_order"
    ).fetchall()
    sort_orders = [r["sort_order"] for r in rows]
    assert len(sort_orders) == len(set(sort_orders)), (
        f"duplicate sort_order in {[(r['name'], r['sort_order']) for r in rows]}"
    )
    conn.close()


@pytest.mark.parametrize(
    "header",
    [
        "name,definition,definition",
        "name,Definition,definition",
        "name,definition, definition ",
        "\ufeffname,name",
        "name,definition,,",
    ],
)
def test_codebook_csv_rejects_duplicate_headings_without_mutating_project(tmp_path, header):
    from ace.models.codebook import inspect_codebook_csv, preview_codebook_csv_ledger

    db = tmp_path / "dup.ace"
    conn = create_project(db, "Test")
    csv_path = tmp_path / "dup.csv"
    csv_path.write_text(f"{header}\nTheme,Important original definition,\n", encoding="utf-8")
    try:
        with pytest.raises(ValueError, match="Duplicate column heading"):
            inspect_codebook_csv(csv_path)
        with pytest.raises(ValueError, match="Duplicate column heading"):
            preview_codebook_csv_ledger(conn, csv_path)
        with pytest.raises(ValueError, match="Duplicate column heading"):
            import_codebook_from_csv(conn, csv_path)
        assert list_codes(conn) == []
    finally:
        conn.close()


def test_codebook_csv_round_trips_153k_definition_and_translates_csv_error(
    tmp_path, monkeypatch
):
    """Issue #365: exported 153k-char definitions reimport cleanly."""
    import csv as _csv

    from ace.models import codebook as codebook_mod
    from ace.models.codebook import export_codebook_to_csv

    long_def = "d" * 153_000
    src_conn = create_project(tmp_path / "src.ace", "Source")
    add_code(src_conn, "LongDef", "#336699", definition=long_def)
    csv_path = tmp_path / "codebook-long.csv"
    assert export_codebook_to_csv(src_conn, csv_path) == 1
    src_conn.close()

    dst_conn = create_project(tmp_path / "dst.ace", "Dest")
    try:
        assert import_codebook_from_csv(dst_conn, csv_path) == 1
        row = dst_conn.execute(
            "SELECT definition FROM codebook_code WHERE name = 'LongDef'"
        ).fetchone()
        assert row["definition"] == long_def
    finally:
        dst_conn.close()

    class RaisingReader:
        def __init__(self, *_args, **_kwargs):
            pass

        @property
        def fieldnames(self):
            raise _csv.Error("field larger than field limit (131072)")

    monkeypatch.setattr(codebook_mod.csv, "DictReader", RaisingReader)
    with pytest.raises(ValueError, match="maximum supported field size"):
        codebook_mod.inspect_codebook_csv(csv_path)


def test_export_reimport_nested_folders_preserves_hierarchy_and_punctuation(tmp_path):
    """Issue #364: nested folders round-trip cleanly via folder_path JSON array."""
    from ace.models.codebook import export_codebook_to_csv

    src_db = tmp_path / "src.ace"
    src_conn = create_project(src_db, "Source")
    outer = add_folder(src_conn, 'Outer / \\ > , "A"')
    inner = add_folder(src_conn, "Inner", parent_id=outer)
    add_code(
        src_conn,
        "Theme",
        "#336699",
        parent_id=inner,
        definition="Line 1,\nLine 2 \"quoted\".",
    )
    add_code(src_conn, "RootCode", "#993366")

    csv_path = tmp_path / "nested.csv"
    assert export_codebook_to_csv(src_conn, csv_path) == 2
    src_conn.close()

    dst_db = tmp_path / "dst.ace"
    dst_conn = create_project(dst_db, "Dest")
    try:
        assert import_codebook_from_csv(dst_conn, csv_path) == 2
        rows = {
            r["name"]: r
            for r in dst_conn.execute(
                "SELECT id, name, kind, parent_id, definition FROM codebook_code "
                "WHERE deleted_at IS NULL"
            ).fetchall()
        }
        assert set(rows) == {'Outer / \\ > , "A"', "Inner", "Theme", "RootCode"}
        assert rows['Outer / \\ > , "A"']["parent_id"] is None
        assert rows["Inner"]["parent_id"] == rows['Outer / \\ > , "A"']["id"]
        assert rows["Theme"]["parent_id"] == rows["Inner"]["id"]
        assert rows["Theme"]["definition"] == 'Line 1,\nLine 2 "quoted".'
        assert rows["RootCode"]["parent_id"] is None
    finally:
        dst_conn.close()


def test_export_flat_codebook_omits_folder_path_column(tmp_path):
    from ace.models.codebook import export_codebook_to_csv

    conn = create_project(tmp_path / "flat.ace", "Flat")
    folder = add_folder(conn, "Top")
    add_code(conn, "Theme", "#336699", parent_id=folder)
    csv_path = tmp_path / "flat.csv"
    try:
        export_codebook_to_csv(conn, csv_path)
        header = csv_path.read_text(encoding="utf-8").splitlines()[0]
        assert header == "name,group,definition,colour"
    finally:
        conn.close()


def test_codebook_csv_plain_group_not_json_parsed_and_invalid_folder_path_skipped(tmp_path):
    from ace.models.codebook import preview_codebook_csv_ledger

    conn = create_project(tmp_path / "plain.ace", "Plain")
    try:
        plain_csv = tmp_path / "plain.csv"
        plain_csv.write_text('name,group\nTheme,"[""foo""]"\nOther,A / B\n', encoding="utf-8")
        ledger = preview_codebook_csv_ledger(conn, plain_csv)
        assert [r["folder_path"] for r in ledger["importable"]] == [['["foo"]'], ["A / B"]]

        bad_csv = tmp_path / "bad.csv"
        bad_csv.write_text(
            'name,folder_path\n'
            'BadJson,not-json\n'
            'Repeat,"[""A"",""A""]"\n'
            'BlankSeg,"[""A"","" ""]"\n'
            'Valid,"[""Outer"",""Inner""]"\n',
            encoding="utf-8",
        )
        bad_ledger = preview_codebook_csv_ledger(conn, bad_csv)
        statuses = {r["name"]: (r["status"], r["reason"]) for r in bad_ledger["rows"]}
        assert statuses["BadJson"] == ("skipped", "invalid folder path")
        assert statuses["Repeat"] == ("skipped", "invalid folder path")
        assert statuses["BlankSeg"] == ("skipped", "invalid folder path")
        assert statuses["Valid"][0] == "new"
    finally:
        conn.close()


def test_nested_import_reuses_existing_folder_without_reparenting_and_survives_undo_redo(tmp_path):
    from ace.models.codebook import import_selected_codes
    from ace.services.undo import UndoManager

    conn = create_project(tmp_path / "existing.ace", "Existing")
    try:
        # Existing folder under Other stays under Other when referenced by another path.
        other = add_folder(conn, "Other")
        existing_inner = add_folder(conn, "ExistingInner", parent_id=other)
        result_reuse = import_selected_codes(conn, [{
            "name": "ReusedTheme",
            "colour": "#336699",
            "folder_path": ["NewOuter", "ExistingInner"],
        }])
        assert result_reuse.code_ids
        inner_parent = conn.execute(
            "SELECT parent_id FROM codebook_code WHERE id = ?", (existing_inner,)
        ).fetchone()["parent_id"]
        assert inner_parent == other

        # Undo -> Redo preserves freshly imported nested folder hierarchy.
        mgr = UndoManager()
        result_nested = import_selected_codes(conn, [{
            "name": "NestedTheme",
            "colour": "#993366",
            "folder_path": ["FreshOuter", "FreshInner"],
        }])
        mgr.record_codebook_import(
            result_nested.code_ids, result_nested.created_folder_ids
        )
        mgr.undo(conn)
        mgr.redo(conn)
        rows = {
            r["name"]: r
            for r in conn.execute(
                "SELECT id, name, parent_id FROM codebook_code WHERE deleted_at IS NULL"
            ).fetchall()
        }
        assert rows["FreshOuter"]["parent_id"] is None
        assert rows["FreshInner"]["parent_id"] == rows["FreshOuter"]["id"]
        assert rows["NestedTheme"]["parent_id"] == rows["FreshInner"]["id"]
    finally:
        conn.close()


def test_export_codebook_csv_supports_more_than_707_active_codes(tmp_path):
    """CSV export must not fail when keyboard chord slots (676) are exhausted."""
    from ace.models.codebook import export_codebook_to_csv

    conn = create_project(tmp_path / "large.ace", "Large")
    try:
        conn.executemany(
            "INSERT INTO codebook_code (id, name, colour, sort_order, kind, created_at) "
            "VALUES (?, ?, '#336699', ?, 'code', '2026-01-01T00:00:00+00:00')",
            [(f"c{i}", f"Code {i}", i) for i in range(710)],
        )
        conn.commit()
        csv_path = tmp_path / "large.csv"
        assert export_codebook_to_csv(conn, csv_path) == 710
    finally:
        conn.close()

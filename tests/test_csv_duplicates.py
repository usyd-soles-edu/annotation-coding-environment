"""CSV identity includes the complete stored row, not just its display label."""

import csv

import pytest

from ace.db.connection import create_project
from ace.models.source import add_source
from ace.models.annotation import add_annotation
from ace.models.assignment import ensure_assignments, set_flagged
from ace.models.codebook import add_code
from ace.models.project import list_coders
from ace.models.source_note import upsert_note
from ace.services.importer import ImportCancelled, import_csv, import_text_files


def write_csv(path, rows, columns=("id", "text", "group")):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(columns)
        writer.writerows(rows)


@pytest.fixture
def project(tmp_path):
    conn = create_project(tmp_path / "test.ace", "CSV identity")
    try:
        yield conn
    finally:
        conn.close()


@pytest.mark.parametrize("old,new", [("1", "1.00"), ("1.0", "1"), ("1.00", "1.0"),
                                       ("1.20", "1.2"), ("001.0", "001"), ("-1.0", "-1")])
def test_equivalent_ids_with_identical_rows_are_skipped(project, tmp_path, old, new):
    original = add_source(project, old, "Café 🐨", "row", metadata={"group": "A"})
    before = dict(project.execute("SELECT * FROM source WHERE id=?", (original,)).fetchone())
    path = tmp_path / "renamed.csv"
    write_csv(path, [(new, "Café 🐨", "A")])
    result = import_csv(project, path, "id", ["text"])
    assert (result.created, result.duplicate_skipped) == (0, 1)
    assert dict(project.execute("SELECT * FROM source WHERE id=?", (original,)).fetchone()) == before


def test_changed_rows_and_batch_repeats_are_classified_by_all_data(project, tmp_path):
    add_source(project, "1.0", "Original", "row", metadata={"group": "A"})
    path = tmp_path / "updated.csv"
    write_csv(path, [("1.00", "Original", "A"), ("1", "Changed", "A"),
                     ("1.0", "Original", "B"), ("1.00", "Changed", "A"),
                     ("2", "Original", "A")])
    result = import_csv(project, path, "id", ["text"])
    assert (result.created, result.duplicate_skipped, result.changed_id_created) == (3, 2, 2)
    repeated = import_csv(project, path, "id", ["text"])
    assert (repeated.created, repeated.duplicate_skipped, repeated.changed_id_created) == (0, 5, 0)
    assert project.execute("SELECT COUNT(*) FROM source").fetchone()[0] == 4


def test_renaming_csv_does_not_create_duplicate_responses(project, tmp_path):
    first = tmp_path / "original.csv"
    write_csv(first, [("1.0", "Text", "A"), ("1.0", "Text", "A")])
    result = import_csv(project, first, "id", ["text"])
    assert (result.created, result.duplicate_skipped) == (1, 1)
    renamed = tmp_path / "renamed.csv"
    first.rename(renamed)
    result = import_csv(project, renamed, "id", ["text"])
    assert (result.created, result.duplicate_skipped) == (0, 2)
    assert project.execute("SELECT filename FROM source").fetchone()[0] == "original.csv"


@pytest.mark.parametrize("old,new", [("1.2", "1.8"), ("001", "1"), ("001.0", "1"),
                                       ("1e0", "1"), (" 1.0 ", "1.0"), ("+1", "1"),
                                       ("9007199254740992.0", "9007199254740993")])
def test_other_id_differences_remain_significant(project, tmp_path, old, new):
    add_source(project, old, "Text", "row", metadata={"group": "A"})
    path = tmp_path / "distinct.csv"
    write_csv(path, [(new, "Text", "A")])
    result = import_csv(project, path, "id", ["text"])
    assert (result.created, result.duplicate_skipped, result.changed_id_created) == (1, 0, 0)
    assert project.execute("SELECT display_id FROM source ORDER BY sort_order").fetchall()[-1][0] == new


@pytest.mark.parametrize("changed", ["café 🐨", "Café 🐨 ", "Café\n🐨", "Cafe\u0301 🐨"])
def test_text_comparison_does_not_trim_or_normalise(project, tmp_path, changed):
    add_source(project, "1", "Café 🐨", "row", metadata={"group": "A"})
    path = tmp_path / "text.csv"
    write_csv(path, [("1.0", changed, "A")])
    result = import_csv(project, path, "id", ["text"])
    assert (result.created, result.changed_id_created) == (1, 1)
    assert project.execute("SELECT content_text FROM source_content WHERE source_id=?", (result.created_ids[0],)).fetchone()[0] == changed


def test_metadata_order_ignored_but_names_values_and_missing_columns_matter(project, tmp_path):
    add_source(project, "1.0", "Text", "row", metadata={"b": "B", "a": 1.0})
    path = tmp_path / "metadata.csv"
    write_csv(path, [("1.00", "Text", "1.00", "B")], ("id", "text", "a", "b"))
    assert import_csv(project, path, "id", ["text"]).duplicate_skipped == 1
    write_csv(path, [("1.00", "Text", "1.00", "C")], ("id", "text", "a", "b"))
    assert import_csv(project, path, "id", ["text"]).changed_id_created == 1
    write_csv(path, [("1.00", "Text", "1.00", "B")], ("id", "text", "a", "renamed"))
    assert import_csv(project, path, "id", ["text"]).changed_id_created == 1
    write_csv(path, [("1.00", "Text", "1.00")], ("id", "text", "a"))
    assert import_csv(project, path, "id", ["text"]).changed_id_created == 1


def test_multiple_text_columns_and_section_structure(project, tmp_path):
    path = tmp_path / "sections.csv"
    write_csv(path, [("1", "One", "Two")], ("id", "first", "second"))
    original = import_csv(project, path, "id", ["first", "second"])
    write_csv(path, [("1.00", "One", "Two")], ("id", "first", "second"))
    assert import_csv(project, path, "id", ["first", "second"]).duplicate_skipped == 1
    # Same flattened text without its section boundaries is a separate response.
    text = project.execute("SELECT content_text FROM source_content WHERE source_id=?", (original.created_ids[0],)).fetchone()[0]
    write_csv(path, [("1.0", text)], ("id", "text"))
    assert import_csv(project, path, "id", ["text"]).changed_id_created == 1


def original_rows(conn):
    return {table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table}")]
            for table in ("source", "source_content", "annotation", "source_note", "assignment")}


def test_coding_notes_flags_and_original_source_rows_are_preserved(project, tmp_path):
    source = add_source(project, "1.0", "Text 🐨", "row", metadata={"group": "A"})
    coder = list_coders(project)[0]["id"]
    code = add_code(project, "Theme", "#336699")
    add_annotation(project, source, coder, code, 0, 4, "Text", memo="Keep memo")
    upsert_note(project, source, coder, "Keep note 🐨")
    ensure_assignments(project, coder)
    set_flagged(project, source, coder, True)
    before = original_rows(project)
    path = tmp_path / "preserve.csv"
    write_csv(path, [("1.00", "Text 🐨", "A"), ("1.0", "Changed", "A")])
    result = import_csv(project, path, "id", ["text"])
    assert (result.created, result.duplicate_skipped, result.changed_id_created) == (1, 1, 1)
    after = original_rows(project)
    for table, rows in before.items():
        assert all(row in after[table] for row in rows), table
    assert after["annotation"] == before["annotation"]
    assert after["source_note"] == before["source_note"]


def test_lookup_reads_only_relevant_rows_once(project, tmp_path):
    for label in ["1.0", "1.00", "unrelated"]:
        add_source(project, label, "Text", "row", metadata={"group": "A"})
    statements = []
    project.set_trace_callback(statements.append)
    path = tmp_path / "repeat.csv"
    write_csv(path, [("1", "Text", "A")] * 30 + [("new", "Text", "A")])
    result = import_csv(project, path, "id", ["text"])
    project.set_trace_callback(None)
    assert (result.created, result.duplicate_skipped) == (1, 30)
    payload_reads = [query for query in statements if "SELECT c.content_text" in query]
    assert len(payload_reads) == 2


def test_cancel_rolls_back_changed_rows_and_allows_retry(project, tmp_path):
    add_source(project, "1.0", "Original", "row", metadata={"group": "A"})
    ensure_assignments(project, list_coders(project)[0]["id"])
    before = original_rows(project)
    path = tmp_path / "cancel.csv"
    write_csv(path, [("1.00", "Original", "A"), ("1", "Changed", "A"), ("new", "Other", "A")])
    progress = []
    with pytest.raises(ImportCancelled):
        import_csv(project, path, "id", ["text"], on_progress=progress.append,
                   should_cancel=lambda: bool(progress and progress[-1] == 2))
    assert original_rows(project) == before
    assert not project.in_transaction
    assert import_csv(project, path, "id", ["text"]).created == 2


def test_excel_and_folder_imports_keep_their_existing_policy(project, tmp_path):
    from openpyxl import Workbook
    add_source(project, "1.0", "Original", "row")
    book = Workbook()
    book.active.append(["id", "text"])
    book.active.append(["1.0", "Changed"])
    book.active.append(["1.00", "Original"])
    path = tmp_path / "input.xlsx"
    book.save(path)
    book.close()
    result = import_csv(project, path, "id", ["text"])
    assert (result.created, result.duplicate_skipped, result.changed_id_created) == (1, 1, 0)
    folder = tmp_path / "texts"
    folder.mkdir()
    (folder / "1.0.txt").write_text("Changed again", encoding="utf-8")
    assert import_text_files(project, folder).duplicate_skipped == 1

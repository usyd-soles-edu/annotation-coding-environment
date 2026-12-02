"""Explicit choices preserve source identity; label-only matching is reversible."""

import csv

import pytest

from ace.db.connection import create_project
from ace.models.annotation import add_annotation
from ace.models.assignment import ensure_assignments, set_flagged
from ace.models.codebook import add_code
from ace.models.project import list_coders
from ace.models.source import add_source
from ace.models.source_note import upsert_note
from ace.services.csv_reconciliation import (
    confirm_csv_matches, project_identity, review_csv_matches,
)
from ace.services.importer import ImportCancelled, import_csv
from ace.services.undo import UndoManager


@pytest.fixture
def project(tmp_path):
    conn = create_project(tmp_path / "test.ace", "Matching")
    try:
        yield conn
    finally:
        conn.close()


def write_csv(tmp_path, rows):
    path = tmp_path / "input.csv"
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["id", "text"])
        writer.writerows(rows)
    return path


def snapshot(conn, source_id):
    return {table: [tuple(row) for row in conn.execute(
        f"SELECT * FROM {table} WHERE {column} = ? ORDER BY rowid", (source_id,),
    )] for table, column in (
        ("source_content", "source_id"), ("annotation", "source_id"),
        ("assignment", "source_id"), ("source_note", "source_id"),
    )}


@pytest.mark.parametrize("annotated", [False, True])
@pytest.mark.parametrize("new_text", ["1.0", "1.00", "Café 🐨\nchanged text"])
def test_match_repeat_import_and_undo_preserve_everything_except_label(project, tmp_path, annotated, new_text):
    source = add_source(project, "1.0", "1.0", "row", metadata={"retain": True})
    coder = list_coders(project)[0]["id"]
    ensure_assignments(project, coder)
    set_flagged(project, source, coder, True)
    if annotated:
        code = add_code(project, "Theme", "#224466")
        add_annotation(project, source, coder, code, 0, 3, "1.0", memo="Keep memo")
        upsert_note(project, source, coder, "Keep note 🐨")
    before = snapshot(project, source)
    source_before = dict(project.execute("SELECT * FROM source WHERE id=?", (source,)).fetchone())
    path = write_csv(tmp_path, [("1.00", new_text)])
    review = review_csv_matches(project, path, "id", ["text"])
    assert len(review.rows) == 1
    assert project.execute("SELECT display_id FROM source WHERE id=?", (source,)).fetchone()[0] == "1.0"
    confirmed = confirm_csv_matches(review, [source])
    result = import_csv(project, path, "id", ["text"], reconciliation=confirmed)
    assert result.created == 0 and result.duplicate_skipped == 1
    assert len(result.matched_labels) == 1
    after = dict(project.execute("SELECT * FROM source WHERE id=?", (source,)).fetchone())
    assert after == {**source_before, "display_id": "1.00"}
    assert snapshot(project, source) == before
    assert review_csv_matches(project, path, "id", ["text"]) is None
    assert import_csv(project, path, "id", ["text"]).created == 0
    write_csv(tmp_path, [("1.00", "Yet another incoming revision")])
    assert import_csv(project, path, "id", ["text"]).duplicate_skipped == 1
    assert snapshot(project, source) == before
    manager = UndoManager()
    manager.record_source_labels_match(result.matched_labels, "receipt", project_identity(project))
    assert manager.undo(project)["operation"] == "source_labels_match"
    assert dict(project.execute("SELECT * FROM source WHERE id=?", (source,)).fetchone()) == source_before
    assert snapshot(project, source) == before
    manager.redo(project)
    assert project.execute("SELECT display_id FROM source WHERE id=?", (source,)).fetchone()[0] == "1.00"
    assert snapshot(project, source) == before


def test_keep_separate_and_large_integer_labels_are_not_implicitly_equated(project, tmp_path):
    source = add_source(project, "1.0", "Old", "row")
    add_source(project, "9007199254740992", "First integer", "row")
    path = write_csv(tmp_path, [("1.00", "Different source"), ("9007199254740993", "Second integer")])
    review = review_csv_matches(project, path, "id", ["text"])
    assert [row.label for row in review.rows] == ["1.00"]
    confirmed = confirm_csv_matches(review, ["separate"])
    result = import_csv(project, path, "id", ["text"], reconciliation=confirmed)
    assert result.created == 2 and result.matched_labels == []
    assert project.execute("SELECT display_id FROM source WHERE id=?", (source,)).fetchone()[0] == "1.0"


def test_multiple_candidates_require_one_explicit_selection(project, tmp_path):
    first = add_source(project, "1.0", "First", "row")
    second = add_source(project, "1.00", "Second", "row")
    path = write_csv(tmp_path, [("1.000", "Incoming")])
    review = review_csv_matches(project, path, "id", ["text"])
    assert {option.source_id for option in review.rows[0].options} == {first, second}
    for choices in ([], [""], ["missing"], [first, second]):
        with pytest.raises(ValueError):
            confirm_csv_matches(review, choices)
    result = import_csv(project, path, "id", ["text"], reconciliation=confirm_csv_matches(review, [second]))
    assert result.created == 0
    assert dict(project.execute("SELECT id, display_id FROM source").fetchall()) == {first: "1.0", second: "1.000"}


@pytest.mark.parametrize("case", ["same_target", "old_label_in_file", "duplicate_stored_label", "differing_repeated_text"])
def test_unsafe_selections_refused_but_separate_is_available(project, tmp_path, case):
    source = add_source(project, "1.0", "Old", "row")
    rows = [("1.00", "New")]
    if case == "same_target":
        rows.append(("1.000", "Another"))
    elif case == "old_label_in_file":
        rows.append(("1.0", "Original"))
    elif case == "duplicate_stored_label":
        add_source(project, "1.0", "Other source", "row")
    else:
        rows.append(("1.00", "Another text"))
    path = write_csv(tmp_path, rows)
    review = review_csv_matches(project, path, "id", ["text"])
    with pytest.raises(ValueError):
        confirm_csv_matches(review, [source] * len(review.rows))
    confirmed = confirm_csv_matches(review, [], separate_all=True)
    assert not confirmed.matches
    assert import_csv(project, path, "id", ["text"], reconciliation=confirmed).created >= 1


@pytest.mark.parametrize("mutation", ["file", "label", "text", "collision", "other_project", "columns"])
def test_stale_review_refused_without_partial_writes(project, tmp_path, mutation):
    source = add_source(project, "1.0", "Old", "row")
    path = write_csv(tmp_path, [("1.00", "New"), ("unrelated", "New source")])
    review = review_csv_matches(project, path, "id", ["text"])
    confirmed = confirm_csv_matches(review, [source])
    if mutation == "file":
        write_csv(tmp_path, [("1.00", "Changed after review")])
    elif mutation == "label":
        project.execute("UPDATE source SET display_id='1.0000' WHERE id=?", (source,))
    elif mutation == "text":
        project.execute("UPDATE source_content SET content_text='Changed after review' WHERE source_id=?", (source,))
    elif mutation == "collision":
        add_source(project, "1.00", "Already present", "row")
    elif mutation == "other_project":
        project.execute("UPDATE project SET id='replacement'")
    project.commit()
    before = list(project.iterdump())
    with pytest.raises(ValueError):
        import_csv(project, path, "id", ["id"] if mutation == "columns" else ["text"], reconciliation=confirmed)
    assert list(project.iterdump()) == before


@pytest.mark.parametrize("failure", ["cancel", "invalid_later_row", "file_changed_during_import"])
def test_matching_and_insertion_roll_back_together(project, tmp_path, failure):
    source = add_source(project, "1.0", "Old", "row")
    path = write_csv(tmp_path, [("1.00", "New"), ("other", "Other")])
    review = review_csv_matches(project, path, "id", ["text"])
    confirmed = confirm_csv_matches(review, [source])
    before = list(project.iterdump())
    cancelled = False

    def progress(count):
        nonlocal cancelled
        if count == 1:
            if failure == "cancel":
                cancelled = True
            elif failure == "invalid_later_row":
                raise ValueError("Later row failed")
            else:
                path.write_text("id,text\n1.00,Changed during import\n", encoding="utf-8")

    with pytest.raises((ValueError, ImportCancelled)):
        import_csv(project, path, "id", ["text"], reconciliation=confirmed,
                   on_progress=progress, should_cancel=lambda: cancelled)
    assert list(project.iterdump()) == before


@pytest.mark.parametrize("direction", ["undo", "redo"])
def test_undo_redo_collision_refuses_entire_batch_and_keeps_history(project, tmp_path, direction):
    first = add_source(project, "1.0", "First", "row")
    second = add_source(project, "2.0", "Second", "row")
    path = write_csv(tmp_path, [("1.00", "First"), ("2.00", "Second")])
    review = review_csv_matches(project, path, "id", ["text"])
    result = import_csv(project, path, "id", ["text"], reconciliation=confirm_csv_matches(review, [first, second]))
    manager = UndoManager()
    manager.record_source_labels_match(result.matched_labels, "receipt", review.project)
    if direction == "redo":
        manager.undo(project)
    add_source(project, "2.0" if direction == "undo" else "2.00", "Conflict", "row")
    before = list(project.iterdump())
    with pytest.raises(ValueError, match="now in use"):
        getattr(manager, direction)(project)
    assert list(project.iterdump()) == before
    assert len(getattr(manager, direction + "_stack")) == 1


def test_review_retains_bounded_excerpts_and_offers_bulk_separate(project, tmp_path):
    for number in range(105):
        add_source(project, f"{number}.0", "Old " * 1000, "row")
    path = write_csv(tmp_path, [(f"{number}.00", "New " * 1000) for number in range(105)])
    review = review_csv_matches(project, path, "id", ["text"])
    assert review.truncated and len(review.rows) == 100
    assert max(len(row.excerpt) for row in review.rows) == 201
    assert max(len(option.excerpt) for row in review.rows for option in row.options) == 201
    with pytest.raises(ValueError, match="100"):
        confirm_csv_matches(review, ["separate"] * 100)
    result = import_csv(project, path, "id", ["text"], reconciliation=confirm_csv_matches(review, [], separate_all=True))
    assert result.created == 105

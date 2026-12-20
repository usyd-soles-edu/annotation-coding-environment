import sqlite3
import threading

import pytest

from ace.db.connection import create_project, open_project
from ace.db.schema import create_schema
from ace.models.annotation import (
    add_annotation,
    compact_deleted,
    delete_annotation,
    get_annotations_for_source,
    get_code_view_data,
    list_annotations,
    undelete_annotation,
)
from ace.models.codebook import add_code
from ace.models.project import add_coder
from ace.models.source import add_source


def _setup(conn):
    """Create parent rows needed for annotations."""
    source_id = add_source(conn, "S001", "Some text content here", "file")
    coder_id = add_coder(conn, "Alice")
    code_id = add_code(conn, "Theme A", "#FF0000")
    return source_id, coder_id, code_id


def test_add_annotation(tmp_db):
    conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(conn)
    aid = add_annotation(conn, source_id, coder_id, code_id, 0, 4, "Some")
    assert isinstance(aid, str)
    assert len(aid) == 32
    row = conn.execute("SELECT * FROM annotation WHERE id = ?", (aid,)).fetchone()
    assert row["start_offset"] == 0
    assert row["end_offset"] == 4
    assert row["selected_text"] == "Some"


def test_list_annotations_excludes_deleted(tmp_db):
    conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(conn)
    aid1 = add_annotation(conn, source_id, coder_id, code_id, 0, 4, "Some")
    aid2 = add_annotation(conn, source_id, coder_id, code_id, 5, 9, "text")
    delete_annotation(conn, aid1)
    rows = list_annotations(conn)
    assert len(rows) == 1
    assert rows[0]["id"] == aid2


def test_delete_annotation_is_soft_delete(tmp_db):
    conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(conn)
    aid = add_annotation(conn, source_id, coder_id, code_id, 0, 4, "Some")
    delete_annotation(conn, aid)
    row = conn.execute("SELECT * FROM annotation WHERE id = ?", (aid,)).fetchone()
    assert row is not None
    assert row["deleted_at"] is not None


def test_compact_deleted_removes_rows(tmp_db):
    conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(conn)
    aid1 = add_annotation(conn, source_id, coder_id, code_id, 0, 4, "Some")
    aid2 = add_annotation(conn, source_id, coder_id, code_id, 5, 9, "text")
    delete_annotation(conn, aid1)
    count = compact_deleted(conn)
    assert count == 1
    row = conn.execute("SELECT * FROM annotation WHERE id = ?", (aid1,)).fetchone()
    assert row is None
    row2 = conn.execute("SELECT * FROM annotation WHERE id = ?", (aid2,)).fetchone()
    assert row2 is not None


def test_get_annotations_for_source(tmp_db):
    conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(conn)
    add_annotation(conn, source_id, coder_id, code_id, 5, 9, "text")
    add_annotation(conn, source_id, coder_id, code_id, 0, 4, "Some")
    rows = get_annotations_for_source(conn, source_id)
    assert len(rows) == 2
    assert rows[0]["start_offset"] < rows[1]["start_offset"]


def test_get_annotations_for_source_filters_by_coder(tmp_db):
    conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(conn)
    coder2_id = add_coder(conn, "Bob")
    add_annotation(conn, source_id, coder_id, code_id, 0, 4, "Some")
    add_annotation(conn, source_id, coder2_id, code_id, 5, 9, "text")
    rows = get_annotations_for_source(conn, source_id, coder_id=coder_id)
    assert len(rows) == 1
    assert rows[0]["coder_id"] == coder_id


def test_undelete_annotation(tmp_db):
    conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(conn)
    aid = add_annotation(conn, source_id, coder_id, code_id, 0, 4, "Some")
    delete_annotation(conn, aid)
    assert len(get_annotations_for_source(conn, source_id)) == 0
    undelete_annotation(conn, aid)
    rows = get_annotations_for_source(conn, source_id)
    assert len(rows) == 1
    assert rows[0]["id"] == aid


# --- get_annotations_for_code ---

from ace.models.annotation import get_annotations_for_code
from ace.models.project import list_coders


def test_get_annotations_for_code(tmp_path):
    """Returns annotations across sources for a given code."""
    db_path = tmp_path / "test.ace"
    conn = create_project(db_path, "test")
    coder_id = list_coders(conn)[0]["id"]

    s1 = add_source(conn, "Doc1", "First source text here.", "row")
    s2 = add_source(conn, "Doc2", "Second source text here.", "row")
    code_a = add_code(conn, "Theme A", "#BF6030")
    code_b = add_code(conn, "Theme B", "#30A64E")

    add_annotation(conn, s1, coder_id, code_a, 0, 5, "First")
    add_annotation(conn, s2, coder_id, code_a, 0, 6, "Second")
    add_annotation(conn, s1, coder_id, code_b, 6, 12, "source")

    rows = get_annotations_for_code(conn, code_a, coder_id)
    assert len(rows) == 2
    assert rows[0]["display_id"] == "Doc1"
    assert rows[1]["display_id"] == "Doc2"
    assert rows[0]["selected_text"] == "First"
    conn.close()


def test_get_annotations_for_code_excludes_deleted(tmp_path):
    """Soft-deleted annotations are excluded."""
    db_path = tmp_path / "test.ace"
    conn = create_project(db_path, "test")
    coder_id = list_coders(conn)[0]["id"]

    s1 = add_source(conn, "Doc1", "Text.", "row")
    code_a = add_code(conn, "Theme A", "#BF6030")
    ann_id = add_annotation(conn, s1, coder_id, code_a, 0, 4, "Text")
    delete_annotation(conn, ann_id)

    rows = get_annotations_for_code(conn, code_a, coder_id)
    assert len(rows) == 0
    conn.close()


def test_get_annotations_for_code_empty(tmp_path):
    """Returns empty list when code has no annotations."""
    db_path = tmp_path / "test.ace"
    conn = create_project(db_path, "test")
    coder_id = list_coders(conn)[0]["id"]
    code_a = add_code(conn, "Theme A", "#BF6030")

    rows = get_annotations_for_code(conn, code_a, coder_id)
    assert len(rows) == 0
    conn.close()


# ----------------------------------------------------------------------
# add_annotation_merging — overlap detection + union merge on apply
# ----------------------------------------------------------------------

from ace.models.annotation import (
    AnnotationWriteBusyError,
    add_annotation_merging,
    replay_merge_add,
    reverse_merge_add,
)


class _CoordinatedConnection(sqlite3.Connection):
    call_started: threading.Event | None = None
    begin_attempted: threading.Event | None = None
    overlap_reached: threading.Event | None = None
    release_overlap: threading.Event | None = None

    def execute(self, sql, parameters=(), /):
        if self.call_started is not None:
            self.call_started.set()

        statement = " ".join(sql.split())
        if statement == "BEGIN IMMEDIATE" and self.begin_attempted is not None:
            self.begin_attempted.set()
        if statement.startswith(
            "SELECT id, start_offset, end_offset FROM annotation"
        ):
            if self.overlap_reached is not None:
                self.overlap_reached.set()
            if self.release_overlap is not None:
                if not self.release_overlap.wait(timeout=5):
                    raise TimeoutError("timed out coordinating overlap query")

        return super().execute(sql, parameters)


def _open_coordinated_connection(path):
    conn = sqlite3.connect(
        str(path),
        timeout=2,
        check_same_thread=False,
        factory=_CoordinatedConnection,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def test_merging_no_overlap_creates_new_annotation(tmp_db):
    conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(conn)

    new_id, replaced = add_annotation_merging(
        conn, source_id, coder_id, code_id, 0, 4, "Some",
    )
    assert isinstance(new_id, str)
    assert replaced == []
    rows = get_annotations_for_source(conn, source_id, coder_id)
    assert len(rows) == 1
    assert rows[0]["start_offset"] == 0 and rows[0]["end_offset"] == 4


def test_merging_exact_duplicate_range(tmp_db):
    conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(conn)
    old_id = add_annotation(conn, source_id, coder_id, code_id, 0, 4, "Some")

    new_id, replaced = add_annotation_merging(
        conn, source_id, coder_id, code_id, 0, 4, "Some",
    )
    assert new_id != old_id
    assert replaced == [old_id]
    rows = get_annotations_for_source(conn, source_id, coder_id)
    assert len(rows) == 1
    assert rows[0]["id"] == new_id
    assert rows[0]["start_offset"] == 0 and rows[0]["end_offset"] == 4


def test_merging_new_inside_existing(tmp_db):
    conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(conn)
    old_id = add_annotation(conn, source_id, coder_id, code_id, 0, 15, "Some text conte")

    new_id, replaced = add_annotation_merging(
        conn, source_id, coder_id, code_id, 5, 9, "text",
    )
    assert replaced == [old_id]
    rows = get_annotations_for_source(conn, source_id, coder_id)
    assert len(rows) == 1
    assert rows[0]["start_offset"] == 0 and rows[0]["end_offset"] == 15


def test_merging_existing_inside_new(tmp_db):
    conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(conn)
    old_id = add_annotation(conn, source_id, coder_id, code_id, 5, 9, "text")

    new_id, replaced = add_annotation_merging(
        conn, source_id, coder_id, code_id, 0, 15, "Some text conte",
    )
    assert replaced == [old_id]
    rows = get_annotations_for_source(conn, source_id, coder_id)
    assert len(rows) == 1
    assert rows[0]["start_offset"] == 0 and rows[0]["end_offset"] == 15


def test_merging_touching_boundary(tmp_db):
    conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(conn)
    old_id = add_annotation(conn, source_id, coder_id, code_id, 0, 10, "Some text ")

    new_id, replaced = add_annotation_merging(
        conn, source_id, coder_id, code_id, 10, 20, "content he",
    )
    assert replaced == [old_id]
    rows = get_annotations_for_source(conn, source_id, coder_id)
    assert len(rows) == 1
    assert rows[0]["start_offset"] == 0 and rows[0]["end_offset"] == 20


def test_merging_inline_whitespace_between_sentences(tmp_db):
    conn = create_project(tmp_db, "Test")
    source_id = add_source(conn, "S1", "First sentence. Second sentence.", "row")
    coder_id = list_coders(conn)[0]["id"]
    code_id = add_code(conn, "Theme A", "#FF0000")
    old_id = add_annotation(conn, source_id, coder_id, code_id, 0, 15, "First sentence.")

    # Space at index 15 separates sentence 1 and sentence 2 (matches pySBD offsets).
    new_id, replaced = add_annotation_merging(
        conn, source_id, coder_id, code_id, 16, 32, "Second sentence.",
    )
    assert replaced == [old_id]
    rows = get_annotations_for_source(conn, source_id, coder_id)
    assert len(rows) == 1
    assert rows[0]["start_offset"] == 0 and rows[0]["end_offset"] == 32
    assert rows[0]["selected_text"] == "First sentence. Second sentence."


def test_merging_does_not_cross_paragraph_break(tmp_db):
    conn = create_project(tmp_db, "Test")
    source_id = add_source(conn, "S1", "First paragraph.\n\nSecond paragraph.", "row")
    coder_id = list_coders(conn)[0]["id"]
    code_id = add_code(conn, "Theme A", "#FF0000")
    add_annotation(conn, source_id, coder_id, code_id, 0, 16, "First paragraph.")

    _new_id, replaced = add_annotation_merging(
        conn, source_id, coder_id, code_id, 18, 35, "Second paragraph.",
    )
    assert replaced == []
    rows = get_annotations_for_source(conn, source_id, coder_id)
    assert len(rows) == 2


def test_merging_does_not_merge_separate_words_in_same_sentence(tmp_db):
    conn = create_project(tmp_db, "Test")
    source_id = add_source(conn, "S1", "Another sentence.", "row")
    coder_id = list_coders(conn)[0]["id"]
    code_id = add_code(conn, "Theme A", "#FF0000")
    add_annotation(conn, source_id, coder_id, code_id, 0, 7, "Another")

    _new_id, replaced = add_annotation_merging(
        conn, source_id, coder_id, code_id, 8, 16, "sentence",
    )
    assert replaced == []
    rows = get_annotations_for_source(conn, source_id, coder_id)
    assert len(rows) == 2


def test_merging_multiple_disjoint_annotations(tmp_db):
    conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(conn)
    old1 = add_annotation(conn, source_id, coder_id, code_id, 0, 4, "Some")
    old2 = add_annotation(conn, source_id, coder_id, code_id, 10, 17, "content")

    new_id, replaced = add_annotation_merging(
        conn, source_id, coder_id, code_id, 2, 15, "me text conten",
    )
    assert set(replaced) == {old1, old2}
    rows = get_annotations_for_source(conn, source_id, coder_id)
    assert len(rows) == 1
    assert rows[0]["start_offset"] == 0 and rows[0]["end_offset"] == 17


def test_merging_different_code_untouched(tmp_db):
    conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(conn)
    other_code_id = add_code(conn, "Theme B", "#00FF00")
    other_id = add_annotation(conn, source_id, coder_id, other_code_id, 0, 10, "Some text ")

    new_id, replaced = add_annotation_merging(
        conn, source_id, coder_id, code_id, 5, 15, "text conten",
    )
    assert replaced == []
    rows = get_annotations_for_source(conn, source_id, coder_id)
    assert len(rows) == 2
    code_ids = {r["code_id"] for r in rows}
    assert code_ids == {code_id, other_code_id}


def test_merging_different_coder_untouched(tmp_db):
    conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(conn)
    other_coder = add_coder(conn, "Bob")
    bobs_id = add_annotation(conn, source_id, other_coder, code_id, 0, 10, "Some text ")

    new_id, replaced = add_annotation_merging(
        conn, source_id, coder_id, code_id, 5, 15, "text conten",
    )
    assert replaced == []
    bobs_row = conn.execute(
        "SELECT * FROM annotation WHERE id = ? AND deleted_at IS NULL", (bobs_id,)
    ).fetchone()
    assert bobs_row is not None


def test_merging_ignores_soft_deleted(tmp_db):
    conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(conn)
    old_id = add_annotation(conn, source_id, coder_id, code_id, 0, 10, "Some text ")
    delete_annotation(conn, old_id)

    new_id, replaced = add_annotation_merging(
        conn, source_id, coder_id, code_id, 5, 15, "text conten",
    )
    assert replaced == []
    rows = get_annotations_for_source(conn, source_id, coder_id)
    assert len(rows) == 1
    assert rows[0]["start_offset"] == 5 and rows[0]["end_offset"] == 15


@pytest.mark.parametrize(
    ("first_range", "second_range", "expected_range"),
    [
        ((1, 5), (1, 5), (1, 5)),
        ((1, 6), (4, 10), (1, 10)),
    ],
)
def test_merging_serialises_concurrent_overlap_decisions(
    tmp_db, first_range, second_range, expected_range
):
    setup_conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(setup_conn)
    setup_conn.close()

    first_overlap = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()
    second_begin_attempted = threading.Event()

    first_conn = _open_coordinated_connection(tmp_db)
    first_conn.overlap_reached = first_overlap
    first_conn.release_overlap = release_first

    second_conn = _open_coordinated_connection(tmp_db)
    second_conn.call_started = second_started
    second_conn.begin_attempted = second_begin_attempted

    source_text = "Some text content here"
    results = {}
    errors = []

    def apply(label, conn, offsets):
        start, end = offsets
        try:
            results[label] = add_annotation_merging(
                conn,
                source_id,
                coder_id,
                code_id,
                start,
                end,
                source_text[start:end],
            )
        except Exception as exc:
            errors.append(exc)

    first_thread = threading.Thread(
        target=apply, args=("first", first_conn, first_range)
    )
    second_thread = threading.Thread(
        target=apply, args=("second", second_conn, second_range)
    )

    serialised = False
    try:
        first_thread.start()
        assert first_overlap.wait(timeout=5)
        second_thread.start()
        assert second_started.wait(timeout=5)
        serialised = second_begin_attempted.wait(timeout=5)
    finally:
        release_first.set()
        first_thread.join(timeout=5)
        if second_thread.ident is not None:
            second_thread.join(timeout=5)
        first_conn.close()
        second_conn.close()

    assert serialised, "the second merge decision did not wait on a write transaction"
    assert not first_thread.is_alive()
    assert not second_thread.is_alive()
    assert errors == []

    first_id, first_replaced = results["first"]
    merged_id, merged_replaced = results["second"]
    assert first_replaced == []
    assert merged_replaced == [first_id]

    check_conn = open_project(tmp_db)
    active = get_annotations_for_source(check_conn, source_id, coder_id)
    assert [(row["start_offset"], row["end_offset"]) for row in active] == [
        expected_range
    ]
    assert active[0]["id"] == merged_id
    assert active[0]["selected_text"] == source_text[slice(*expected_range)]

    reverse_merge_add(check_conn, merged_id, merged_replaced)
    assert [
        row["id"] for row in get_annotations_for_source(check_conn, source_id, coder_id)
    ] == [first_id]

    replay_merge_add(check_conn, merged_id, merged_replaced)
    assert [
        row["id"] for row in get_annotations_for_source(check_conn, source_id, coder_id)
    ] == [merged_id]
    check_conn.close()


def test_merging_translates_write_lock_contention(tmp_db):
    setup_conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(setup_conn)
    setup_conn.close()

    blocker = sqlite3.connect(str(tmp_db), timeout=0)
    blocker.execute("BEGIN IMMEDIATE")

    contender = sqlite3.connect(str(tmp_db), timeout=0)
    contender.row_factory = sqlite3.Row
    try:
        with pytest.raises(AnnotationWriteBusyError):
            add_annotation_merging(
                contender,
                source_id,
                coder_id,
                code_id,
                0,
                4,
                "Some",
            )
    finally:
        contender.close()
        blocker.rollback()
        blocker.close()


# ----------------------------------------------------------------------
# reverse_merge_add / replay_merge_add — atomic undo/redo of merge-add
# ----------------------------------------------------------------------

def test_reverse_merge_add_restores_originals_and_deletes_merged(tmp_db):
    """Reversing a merge: merged row becomes soft-deleted, originals undeleted."""
    conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(conn)
    # Simulate a merge-add having happened: two originals are soft-deleted,
    # one merged row is active
    old1 = add_annotation(conn, source_id, coder_id, code_id, 0, 4, "Some")
    old2 = add_annotation(conn, source_id, coder_id, code_id, 10, 14, "cont")
    delete_annotation(conn, old1)
    delete_annotation(conn, old2)
    merged = add_annotation(conn, source_id, coder_id, code_id, 0, 14, "Some text con")

    reverse_merge_add(conn, merged, [old1, old2])

    # Merged row gone, originals restored
    active = get_annotations_for_source(conn, source_id, coder_id)
    ids = {r["id"] for r in active}
    assert ids == {old1, old2}
    merged_row = conn.execute(
        "SELECT deleted_at FROM annotation WHERE id = ?", (merged,)
    ).fetchone()
    assert merged_row["deleted_at"] is not None


def test_replay_merge_add_re_merges(tmp_db):
    """Replaying a merge: merged row restored, originals re-deleted."""
    conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(conn)
    # After an undo of merge-add: two originals active, merged row soft-deleted
    old1 = add_annotation(conn, source_id, coder_id, code_id, 0, 4, "Some")
    old2 = add_annotation(conn, source_id, coder_id, code_id, 10, 14, "cont")
    merged = add_annotation(conn, source_id, coder_id, code_id, 0, 14, "Some text con")
    delete_annotation(conn, merged)

    replay_merge_add(conn, merged, [old1, old2])

    active = get_annotations_for_source(conn, source_id, coder_id)
    ids = {r["id"] for r in active}
    assert ids == {merged}
    for orig in (old1, old2):
        row = conn.execute(
            "SELECT deleted_at FROM annotation WHERE id = ?", (orig,)
        ).fetchone()
        assert row["deleted_at"] is not None


def test_restore_paths_refuse_deleted_code_and_missing_annotation(tmp_db):
    from ace.models.annotation import AnnotationRestoreConflictError
    from ace.models.codebook import delete_code

    conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(conn)
    old1 = add_annotation(conn, source_id, coder_id, code_id, 0, 4, "Some")
    merged = add_annotation(conn, source_id, coder_id, code_id, 0, 9, "Some text")
    delete_annotation(conn, old1)
    delete_annotation(conn, merged)
    delete_code(conn, code_id)

    with pytest.raises(AnnotationRestoreConflictError, match="no longer active"):
        undelete_annotation(conn, old1)
    with pytest.raises(AnnotationRestoreConflictError, match="no longer active"):
        reverse_merge_add(conn, merged, [old1])
    with pytest.raises(AnnotationRestoreConflictError, match="no longer active"):
        replay_merge_add(conn, merged, [old1])
    assert get_annotations_for_source(conn, source_id, coder_id) == []

    # Missing/purged row also raises AnnotationRestoreConflictError.
    with pytest.raises(AnnotationRestoreConflictError, match="no longer exists"):
        undelete_annotation(conn, "does-not-exist")
    conn.close()


def test_reverse_merge_add_rolls_back_when_replaced_row_is_missing(tmp_db):
    from ace.models.annotation import AnnotationRestoreConflictError

    conn = create_project(tmp_db, "Test")
    source_id, coder_id, code_id = _setup(conn)
    old1 = add_annotation(conn, source_id, coder_id, code_id, 0, 4, "Some")
    merged = add_annotation(conn, source_id, coder_id, code_id, 0, 9, "Some text")
    delete_annotation(conn, old1)
    compact_deleted(conn)

    with pytest.raises(AnnotationRestoreConflictError, match="no longer exists"):
        reverse_merge_add(conn, merged, [old1])
    active = get_annotations_for_source(conn, source_id, coder_id)
    assert [r["id"] for r in active] == [merged]
    conn.close()


# ----------------------------------------------------------------------
# get_code_view_data — page data helper
# ----------------------------------------------------------------------


def _fresh_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    create_schema(conn)
    return conn


def test_get_code_view_data_returns_none_for_unknown_code():
    conn = _fresh_conn()
    assert get_code_view_data(conn, "does-not-exist", "coder-1") is None


@pytest.mark.parametrize("count", [10, 40])
def test_code_view_measures_each_relevant_source_once(count):
    conn = _fresh_conn()
    coder = add_coder(conn, "Primary")
    other_coder = add_coder(conn, "Other")
    code = add_code(conn, "Selected", "#123456")
    other_code = add_code(conn, "Other", "#654321")
    texts = ["é 🐍 " * 100, "Other. " * 100 + "\0trailing text"]
    for index, text in enumerate(texts):
        source = add_source(conn, f"S{index}", text, "row")
        for start in range(count):
            add_annotation(conn, source, coder, code, start, start + 1, text[start])
    for reason in ("unused", "other code", "other coder", "deleted"):
        source = add_source(conn, reason, reason * 100, "row")
        if reason != "unused":
            annotation = add_annotation(
                conn, source, other_coder if reason == "other coder" else coder,
                other_code if reason == "other code" else code, 0, 1, reason[0],
            )
            if reason == "deleted":
                delete_annotation(conn, annotation)
    expected = get_code_view_data(conn, code, coder)
    measured = []

    def counted_length(text):
        measured.append(text)
        # Match SQLite's Unicode character count and embedded-NUL semantics.
        return len(text.split("\0", 1)[0])

    conn.create_function("length", 1, counted_length)
    try:
        assert get_code_view_data(conn, code, coder) == expected
        assert sorted(measured) == sorted(texts)
    finally:
        conn.close()


def test_get_code_view_data_shape_and_stats():
    conn = _fresh_conn()

    coder = add_coder(conn, "alice")
    s1 = add_source(conn, "S001", "a" * 100, "row")
    s2 = add_source(conn, "S002", "b" * 200, "row")
    add_source(conn, "S003", "c" * 50, "row")  # no annotations → excluded
    code = add_code(conn, "Theme A", "#123456")

    add_annotation(conn, s1, coder, code, 0, 10, "aaaaaaaaaa")
    add_annotation(conn, s1, coder, code, 20, 25, "aaaaa")
    add_annotation(conn, s2, coder, code, 100, 120, "bbbbbbbbbbbbbbbbbbbb")

    data = get_code_view_data(conn, code, coder)

    assert data["code"] == {
        "id": code,
        "name": "Theme A",
        "colour": "#123456",
        "parent_id": None,
        "definition": None,
    }
    assert data["stats"] == {"excerpts": 3, "sources_with_hits": 2, "total_sources": 3}
    assert len(data["sources"]) == 2
    # Source idxes match their 1-based sort_order; S003 has no hits so only S001+S002 appear
    idxes = sorted(s["idx"] for s in data["sources"])
    assert idxes == [1, 2]
    s1_entry = next(s for s in data["sources"] if s["display_id"] == "S001")
    assert s1_entry["count"] == 2
    assert s1_entry["idx"] == 1  # S001 is the first source added, sort_order == 1
    assert len(s1_entry["excerpts"]) == 2
    # First excerpt: start 0/100 = 0.0%, width 10/100 = 10.0%
    assert s1_entry["excerpts"][0]["pos_pct"] == pytest.approx(0.0)
    assert s1_entry["excerpts"][0]["width_pct"] == pytest.approx(10.0)
    assert s1_entry["excerpts"][0]["text"] == "aaaaaaaaaa"
    # Sorted by start_offset
    assert s1_entry["excerpts"][0]["start"] == 0
    assert s1_entry["excerpts"][1]["start"] == 20


def test_get_code_view_data_excludes_soft_deleted():
    conn = _fresh_conn()

    coder = add_coder(conn, "alice")
    src = add_source(conn, "S001", "x" * 100, "row")
    code = add_code(conn, "Theme", "#111111")
    ann1 = add_annotation(conn, src, coder, code, 0, 10, "xxxxxxxxxx")
    ann2 = add_annotation(conn, src, coder, code, 20, 30, "xxxxxxxxxx")
    delete_annotation(conn, ann2)

    data = get_code_view_data(conn, code, coder)
    assert data["stats"]["excerpts"] == 1
    assert len(data["sources"][0]["excerpts"]) == 1
    assert data["sources"][0]["excerpts"][0]["id"] == ann1


def test_get_code_view_data_filters_by_coder():
    """Only the requested coder's annotations are returned."""
    conn = _fresh_conn()

    alice = add_coder(conn, "alice")
    bob = add_coder(conn, "bob")
    src = add_source(conn, "S001", "x" * 100, "row")
    code = add_code(conn, "Theme", "#111111")
    add_annotation(conn, src, alice, code, 0, 10, "xxxxxxxxxx")
    add_annotation(conn, src, bob, code, 20, 30, "xxxxxxxxxx")

    data = get_code_view_data(conn, code, alice)
    assert data["stats"]["excerpts"] == 1

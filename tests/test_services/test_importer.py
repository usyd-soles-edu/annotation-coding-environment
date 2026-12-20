import csv
import hashlib
import json
import os
import re
import sqlite3
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import openpyxl
import pytest

import ace.services.importer as importer
from ace.db.connection import create_project
from ace.db.connection import open_project
from ace.models.source import (
    decode_section_heading_spans,
    get_source_content,
    list_sources,
)
from ace.services.importer import (
    build_folder_import_preview,
    confirm_folder_import,
    FolderImportRepreviewRequired,
    ImportCancelled,
    ImportResult,
    import_csv,
    import_text_files,
    preview_folder_import,
    read_tabular,
)
from ace.models.source import add_source


@pytest.mark.parametrize("count", [100, 400])
def test_batch_import_reads_source_order_once(tmp_db, tmp_path, count):
    conn = create_project(tmp_db, "Batch ordering")
    add_source(conn, "Existing", "Keep me", "row")
    conn.execute("UPDATE source SET sort_order = 30")
    conn.commit()
    path = tmp_path / "batch.csv"
    path.write_text("id,text\nExisting,Keep me\nEmpty,\n" +
                    "".join(f"S{i},Text {i}\n" for i in range(count)), encoding="utf-8")
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        result = import_csv(conn, path, "id", ["text"])
        sources = list_sources(conn)
        assert result.created == count
        assert result.duplicate_skipped == result.empty_skipped == 1
        assert [r["display_id"] for r in sources] == ["Existing"] + [f"S{i}" for i in range(count)]
        assert [r["sort_order"] for r in sources] == list(range(30, 31 + count))
        order_scans = [sql for sql in statements if "MAX(sort_order)" in sql]
        assert len(order_scans) == 1
        assert conn.execute("SELECT COUNT(*) FROM assignment").fetchone()[0] == count + 1
    finally:
        conn.close()


def test_import_csv_creates_sources(tmp_db, sample_csv):
    conn = create_project(tmp_db, "test")
    count, _skipped, _ids = import_csv(conn, sample_csv, id_column="participant_id", text_columns=["reflection"])
    assert count == 3
    sources = list_sources(conn)
    assert len(sources) == 3
    assert sources[0]["display_id"] == "P001"
    assert sources[0]["source_type"] == "row"
    assert get_source_content(conn, sources[0]["id"])["section_headings_json"] is None
    conn.close()


def test_import_csv_stores_metadata(tmp_db, sample_csv):
    conn = create_project(tmp_db, "test")
    import_csv(conn, sample_csv, id_column="participant_id", text_columns=["reflection"])
    sources = list_sources(conn)
    meta = json.loads(sources[0]["metadata_json"])
    assert meta["age"] == 22
    conn.close()


@pytest.mark.parametrize("value", ["1.00", "1e3", "007", " 1.00 ", "  words  "])
def test_csv_preserves_selected_labels_and_text(tmp_path, tmp_db, value):
    path = tmp_path / "verbatim.csv"
    with path.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(["id", "text", "score", "empty", "group"])
        writer.writerow([value, value, "1.00", "", "007"])
    rows, columns = read_tabular(path)
    assert rows[0]["id"] == value
    assert rows[0]["text"] == value
    conn = create_project(tmp_db, "test")
    try:
        import_csv(conn, path, "id", ["text"], tabular_data=(rows, columns))
        source = list_sources(conn)[0]
        content = get_source_content(conn, source["id"])
        assert source["display_id"] == value
        assert content["content_text"] == value
        assert content["content_hash"] == hashlib.sha256(value.encode("utf-8")).hexdigest()
        assert json.loads(source["metadata_json"]) == {"score": 1.0, "empty": None, "group": "007"}
    finally:
        conn.close()


def test_import_csv_content_hash(tmp_db, sample_csv):
    conn = create_project(tmp_db, "test")
    import_csv(conn, sample_csv, id_column="participant_id", text_columns=["reflection"])
    sources = list_sources(conn)
    content_row = get_source_content(conn, sources[0]["id"])
    content_hash = content_row["content_hash"]
    assert len(content_hash) == 64
    assert all(c in "0123456789abcdef" for c in content_hash)
    conn.close()


def test_import_csv_multi_column(tmp_path, tmp_db):
    csv_path = tmp_path / "multi.csv"
    csv_path.write_text(
        "id,question1,question2,group\n"
        "S1,Answer A,Answer X,control\n"
        "S2,Answer B,Answer Y,treatment\n"
    )
    conn = create_project(tmp_db, "test")
    count, _skipped, _ids = import_csv(conn, csv_path, id_column="id", text_columns=["question1", "question2"])
    assert count == 2
    sources = list_sources(conn)
    assert len(sources) == 2
    assert [s["display_id"] for s in sources] == ["S1", "S2"]
    content_row = get_source_content(conn, sources[0]["id"])
    expected_content = "question1\nAnswer A\n\nquestion2\nAnswer X"
    assert content_row["content_text"] == expected_content
    assert content_row["content_hash"] == hashlib.sha256(
        expected_content.encode()
    ).hexdigest()
    spans = decode_section_heading_spans(
        expected_content, content_row["section_headings_json"]
    )
    assert spans == ((0, 9), (20, 29))
    assert [expected_content[start:end] for start, end in spans] == [
        "question1",
        "question2",
    ]
    assert sources[0]["source_column"] is None
    conn.close()


def test_import_text_files(tmp_path, tmp_db):
    folder = tmp_path / "texts"
    folder.mkdir()
    (folder / "file1.txt").write_text("Hello world")
    (folder / "file2.txt").write_text("Goodbye world")
    conn = create_project(tmp_db, "test")
    count, _skipped, _ids = import_text_files(conn, folder)
    assert count == 2
    sources = list_sources(conn)
    assert len(sources) == 2
    display_ids = sorted(s["display_id"] for s in sources)
    assert display_ids == ["file1", "file2"]
    assert all(s["source_type"] == "file" for s in sources)
    assert all(
        get_source_content(conn, source["id"])["section_headings_json"] is None
        for source in sources
    )
    conn.close()


def test_import_csv_two_rows(tmp_path):
    """Import a 2-row CSV and verify count and display_ids."""
    csv_path = tmp_path / "two.csv"
    csv_path.write_text("id,text\nA1,hello\nA2,world\n")
    db_path = tmp_path / "two.ace"
    conn = create_project(db_path, "test")
    count, _skipped, _ids = import_csv(conn, csv_path, id_column="id", text_columns=["text"])
    assert count == 2
    sources = list_sources(conn)
    assert [s["display_id"] for s in sources] == ["A1", "A2"]
    conn.close()


def test_import_csv_multi_text_columns(tmp_path):
    """Multi-text-column import combines selected columns into each row source."""
    csv_path = tmp_path / "multi_text.csv"
    csv_path.write_text("id,q1,q2\nR1,ans1,ans2\nR2,ans3,ans4\n")
    db_path = tmp_path / "multi_text.ace"
    conn = create_project(db_path, "test")
    count, _skipped, _ids = import_csv(conn, csv_path, id_column="id", text_columns=["q1", "q2"])
    assert count == 2
    sources = list_sources(conn)
    assert [s["display_id"] for s in sources] == ["R1", "R2"]
    content = get_source_content(conn, sources[0]["id"])["content_text"]
    assert "q1" in content
    assert "ans1" in content
    assert "q2" in content
    assert "ans2" in content
    assert sources[0]["source_column"] is None
    conn.close()


def test_import_csv_skips_blank_text_rows(tmp_path):
    """Rows with no selected text are not imported as empty sources."""
    csv_path = tmp_path / "blank_rows.csv"
    csv_path.write_text("id,text\nblank,\nspaces,   \nfilled,hello\n")
    db_path = tmp_path / "blank_rows.ace"
    conn = create_project(db_path, "test")

    try:
        result = import_csv(conn, csv_path, id_column="id", text_columns=["text"])

        created, duplicate_skipped, ids = result
        assert (created, duplicate_skipped, result.empty_skipped) == (1, 0, 2)
        assert len(ids) == 1
        sources = list_sources(conn)
        assert [s["display_id"] for s in sources] == ["filled"]
        assert get_source_content(conn, sources[0]["id"])["content_text"] == "hello"
    finally:
        conn.close()


def test_import_csv_skips_multi_column_rows_when_all_selected_text_is_blank(tmp_path):
    """Multi-column labels must not make all-blank responses codable."""
    csv_path = tmp_path / "blank_multi_rows.csv"
    csv_path.write_text(
        "id,q1,q2\n"
        "blank,,   \n"
        "partial,answer,   \n"
        "filled,answer,more\n"
    )
    db_path = tmp_path / "blank_multi_rows.ace"
    conn = create_project(db_path, "test")

    try:
        result = import_csv(conn, csv_path, id_column="id", text_columns=["q1", "q2"])

        created, duplicate_skipped, _ids = result
        assert (created, duplicate_skipped, result.empty_skipped) == (2, 0, 1)
        sources = list_sources(conn)
        assert [s["display_id"] for s in sources] == ["partial", "filled"]
        content_row = get_source_content(conn, sources[0]["id"])
        content = content_row["content_text"]
        spans = decode_section_heading_spans(
            content, content_row["section_headings_json"]
        )
        assert [content[start:end] for start, end in spans] == ["q1", "q2"]
        assert content == "q1\nanswer\n\nq2\n   "
    finally:
        conn.close()


def test_import_xlsx(tmp_path):
    """Create an .xlsx with openpyxl and verify import."""
    xlsx_path = tmp_path / "data.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["id", "response", "follow_up", "score"])
    ws.append(["X1", "Good stuff", "Anything else?", 85])
    ws.append(["X2", "Needs work", "More detail.", 62])
    wb.save(xlsx_path)
    wb.close()

    db_path = tmp_path / "xlsx.ace"
    conn = create_project(db_path, "test")
    count, _skipped, _ids = import_csv(
        conn,
        xlsx_path,
        id_column="id",
        text_columns=["response", "follow_up"],
    )
    assert count == 2
    sources = list_sources(conn)
    assert sources[0]["display_id"] == "X1"
    assert sources[1]["display_id"] == "X2"
    meta = json.loads(sources[0]["metadata_json"])
    assert meta["score"] == 85
    content_row = get_source_content(conn, sources[0]["id"])
    spans = decode_section_heading_spans(
        content_row["content_text"], content_row["section_headings_json"]
    )
    assert [
        content_row["content_text"][start:end] for start, end in spans
    ] == ["response", "follow_up"]
    conn.close()


def test_import_xlsx_normalises_time_date_datetime_and_duration_metadata(tmp_path):
    """Supported Excel temporal metadata types serialise cleanly as JSON."""
    from datetime import date, datetime, time, timedelta

    from ace.services.importer import _normalise_excel_cell_value, stream_tabular

    xlsx_path = tmp_path / "temporal.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["id", "text", "t_only", "dt", "elapsed"])
    ws.append(["P1", "Example interview response.", time(13, 30), datetime(2026, 5, 4, 9, 15), timedelta(hours=26, minutes=30)])
    ws.append(["P2", "Second response.", time(8, 5, 45), datetime(2026, 5, 5, 10, 0), timedelta(seconds=90, microseconds=500000)])
    wb.save(xlsx_path)
    wb.close()

    # Check direct date-only and negative timedelta normalisation as well.
    assert _normalise_excel_cell_value(date(2026, 5, 4), column="d", row_number=2) == "2026-05-04"
    assert _normalise_excel_cell_value(-timedelta(minutes=1, seconds=30, microseconds=250000), column="d", row_number=2) == "-00:01:30.25"
    with pytest.raises(ValueError, match=r"column 'weird' \(row 3\): object"):
        _normalise_excel_cell_value(object(), column="weird", row_number=3)

    with stream_tabular(xlsx_path) as (_cols, rows):
        parsed = list(rows)
    assert parsed[0]["t_only"] == "13:30:00"
    assert parsed[0]["dt"] == "2026-05-04T09:15:00"
    assert parsed[0]["elapsed"] == "26:30:00"
    assert parsed[1]["elapsed"] == "00:01:30.5"

    db_path = tmp_path / "temporal.ace"
    conn = create_project(db_path, "test")
    try:
        count, _skipped, _ids = import_csv(
            conn, xlsx_path, id_column="id", text_columns=["text"],
        )
        assert count == 2
        meta = json.loads(list_sources(conn)[0]["metadata_json"])
        assert meta == {
            "t_only": "13:30:00",
            "dt": "2026-05-04T09:15:00",
            "elapsed": "26:30:00",
        }
    finally:
        conn.close()


def test_read_tabular_reads_past_stale_dimension_metadata(tmp_path, tmp_db):
    """Stale <dimension> metadata must not hide columns; ragged rows keep keys."""
    xlsx_path = tmp_path / "stale-dim.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["id", "response", "score"])
    ws.append(["S1", "First response", 90])
    ws.append(["S2", "Second response", 75])
    # Ragged final row: "score" cell genuinely omitted from the sheet XML.
    ws.append(["S3", "Trailing omitted"])
    wb.save(xlsx_path)
    wb.close()

    # Rewrite only the worksheet XML dimension metadata to a falsely narrow
    # range, mimicking producers (e.g. Microsoft Forms) with stale dimensions.
    tampered_path = tmp_path / "stale-dim-tampered.xlsx"
    with zipfile.ZipFile(xlsx_path) as zin, zipfile.ZipFile(
        tampered_path, "w", zipfile.ZIP_DEFLATED
    ) as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                xml = data.decode("utf-8")
                xml, replaced = re.subn(
                    r'<dimension ref="[^"]+"\s*/>',
                    '<dimension ref="A1:A2"/>',
                    xml,
                    count=1,
                )
                assert replaced == 1
                data = xml.encode("utf-8")
            zout.writestr(item, data)

    rows, columns = read_tabular(tampered_path)
    assert columns == ["id", "response", "score"]
    assert rows == [
        {"id": "S1", "response": "First response", "score": 90},
        {"id": "S2", "response": "Second response", "score": 75},
        {"id": "S3", "response": "Trailing omitted", "score": None},
    ]

    conn = create_project(tmp_db, "test")
    count, _skipped, _ids = import_csv(
        conn, tampered_path, id_column="id", text_columns=["response"]
    )
    assert count == 3
    sources = list_sources(conn)
    assert [s["display_id"] for s in sources] == ["S1", "S2", "S3"]
    assert json.loads(sources[0]["metadata_json"])["score"] == 90
    assert json.loads(sources[2]["metadata_json"]) == {"score": None}
    conn.close()


def test_import_text_files_two(tmp_path):
    """Create 2 .txt files in tmp_path and verify import."""
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "alpha.txt").write_text("Alpha content")
    (folder / "beta.txt").write_text("Beta content")

    db_path = tmp_path / "txt.ace"
    conn = create_project(db_path, "test")
    count, _skipped, _ids = import_text_files(conn, folder)
    assert count == 2
    sources = list_sources(conn)
    display_ids = sorted(s["display_id"] for s in sources)
    assert display_ids == ["alpha", "beta"]
    content = get_source_content(conn, sources[0]["id"])
    assert content["content_text"] in ("Alpha content", "Beta content")
    conn.close()


def test_import_text_files_md(tmp_path):
    """Markdown files are imported alongside .txt files."""
    folder = tmp_path / "mixed"
    folder.mkdir()
    (folder / "notes.md").write_text("# Markdown content")
    (folder / "readme.txt").write_text("Plain text")
    (folder / "data.csv").write_text("id,text\n1,ignore")  # should be skipped

    db_path = tmp_path / "mixed.ace"
    conn = create_project(db_path, "test")
    count, _skipped, _ids = import_text_files(conn, folder)
    assert count == 2
    sources = list_sources(conn)
    display_ids = sorted(s["display_id"] for s in sources)
    assert display_ids == ["notes", "readme"]
    assert all(s["source_type"] == "file" for s in sources)
    conn.close()


def test_import_csv_skips_duplicate_display_ids(tmp_path):
    """Re-importing the same CSV skips rows whose display_id already exists."""
    csv_path = tmp_path / "dup.csv"
    csv_path.write_text("id,text\nA,first\nB,second\n")
    db_path = tmp_path / "dup.ace"
    conn = create_project(db_path, "test")

    try:
        # First import: both rows created, none skipped.
        created, skipped, ids = import_csv(
            conn, csv_path, id_column="id", text_columns=["text"]
        )
        assert (created, skipped) == (2, 0)
        assert len(ids) == 2
        # Each created id resolves to a real source.
        by_id = {s["id"]: s for s in list_sources(conn)}
        assert {by_id[i]["display_id"] for i in ids} == {"A", "B"}

        # Re-import the same file: nothing new, both rows skipped.
        created, skipped, ids = import_csv(
            conn, csv_path, id_column="id", text_columns=["text"]
        )
        assert (created, skipped) == (0, 2)
        assert ids == []

        # No duplicate rows, original text intact.
        sources = list_sources(conn)
        assert len(sources) == 2
        by_id = {s["display_id"]: s for s in sources}
        assert by_id["A"]["display_id"] == "A"
        assert by_id["B"]["display_id"] == "B"
        assert get_source_content(conn, by_id["A"]["id"])["content_text"] == "first"
        assert get_source_content(conn, by_id["B"]["id"])["content_text"] == "second"
    finally:
        conn.close()


def test_import_csv_preserves_changed_rows_as_separate_sources(tmp_path):
    """A reused ID with changed data adds a source without replacing old text."""
    csv_a = tmp_path / "a.csv"
    csv_a.write_text("id,text\nA,first\nB,second\n")
    csv_b = tmp_path / "b.csv"
    csv_b.write_text("id,text\nB,second-updated\nC,third\n")
    db_path = tmp_path / "mixed.ace"
    conn = create_project(db_path, "test")

    try:
        import_csv(conn, csv_a, id_column="id", text_columns=["text"])
        created, skipped, _ids = import_csv(
            conn, csv_b, id_column="id", text_columns=["text"]
        )

        assert (created, skipped) == (2, 0)
        sources = list_sources(conn)
        assert [s["display_id"] for s in sources] == ["A", "B", "B", "C"]
        assert [get_source_content(conn, s["id"])["content_text"] for s in sources] == [
            "first", "second", "second-updated", "third"
        ]
    finally:
        conn.close()


def test_import_csv_keeps_distinct_rows_with_the_same_id(tmp_path):
    """Same-ID rows only count as duplicates if their remaining data matches."""
    csv_path = tmp_path / "intra.csv"
    csv_path.write_text("id,text\nA,first\nA,second\n")
    db_path = tmp_path / "intra.ace"
    conn = create_project(db_path, "test")

    try:
        created, skipped, _ids = import_csv(
            conn, csv_path, id_column="id", text_columns=["text"]
        )

        assert (created, skipped) == (2, 0)
        sources = list_sources(conn)
        assert len(sources) == 2
        assert [s["display_id"] for s in sources] == ["A", "A"]
        assert [get_source_content(conn, s["id"])["content_text"] for s in sources] == ["first", "second"]
    finally:
        conn.close()


def test_import_csv_rolls_back_batch_when_later_source_fails(tmp_path):
    """A failed row must not leave earlier rows from the batch persisted."""
    csv_path = tmp_path / "rollback.csv"
    csv_path.write_text("id,text\nA,first\nB,second\n", encoding="utf-8")
    conn = create_project(tmp_path / "rollback.ace", "test")
    conn.execute(
        """
        CREATE TRIGGER fail_second_import_source
        BEFORE INSERT ON source
        WHEN NEW.display_id = 'B'
        BEGIN
            SELECT RAISE(ABORT, 'injected import failure');
        END
        """
    )
    conn.commit()

    try:
        with pytest.raises(Exception, match="injected import failure"):
            import_csv(conn, csv_path, id_column="id", text_columns=["text"])

        assert list_sources(conn) == []
        assert not conn.in_transaction
    finally:
        conn.close()


@pytest.mark.parametrize("cancel_after", [2, 3])
def test_import_csv_cancel_rolls_back_every_source(tmp_path, cancel_after):
    csv_path = tmp_path / "cancel.csv"
    csv_path.write_text("id,text\nA,first\nB,second\nC,third\n", encoding="utf-8")
    conn = create_project(tmp_path / "cancel.ace", "test")
    processed = 0

    def on_progress(count):
        nonlocal processed
        processed = count

    try:
        with pytest.raises(ImportCancelled):
            import_csv(
                conn, csv_path, id_column="id", text_columns=["text"],
                on_progress=on_progress,
                should_cancel=lambda: processed >= cancel_after,
            )
        assert processed == cancel_after
        assert list_sources(conn) == []
        assert not conn.in_transaction
    finally:
        conn.close()


@pytest.mark.parametrize("display_id", [None, "", "   "])
def test_import_csv_rejects_blank_source_labels(tmp_path, display_id):
    """Missing and whitespace-only labels must fail before any rows are inserted."""
    conn = create_project(tmp_path / "blank-label.ace", "test")
    tabular_data = ([{"id": display_id, "text": "hello"}], ["id", "text"])

    try:
        with pytest.raises(ValueError, match="Source labels cannot be blank"):
            import_csv(
                conn,
                tmp_path / "blank-label.csv",
                id_column="id",
                text_columns=["text"],
                tabular_data=tabular_data,
            )

        assert list_sources(conn) == []
    finally:
        conn.close()


def test_import_csv_skips_completely_blank_rows(tmp_path):
    """A blank trailing spreadsheet row remains an empty skipped source."""
    conn = create_project(tmp_path / "blank-row.ace", "test")
    tabular_data = (
        [
            {"id": "A", "text": "hello"},
            {"id": None, "text": None},
        ],
        ["id", "text"],
    )

    try:
        result = import_csv(
            conn,
            tmp_path / "blank-row.xlsx",
            id_column="id",
            text_columns=["text"],
            tabular_data=tabular_data,
        )

        assert (result.created, result.duplicate_skipped, result.empty_skipped) == (
            1,
            0,
            1,
        )
        assert [source["display_id"] for source in list_sources(conn)] == ["A"]
    finally:
        conn.close()


def test_import_csv_serialises_duplicate_checks_across_connections(
    tmp_path, monkeypatch
):
    """Concurrent batches must agree which one created a shared label."""
    csv_path = tmp_path / "concurrent.csv"
    csv_path.write_text("id,text\nA,hello\n", encoding="utf-8")
    db_path = tmp_path / "concurrent.ace"
    conn = create_project(db_path, "test")
    conn.close()

    barrier = threading.Barrier(2)
    original_insert_candidates = importer._insert_candidates

    def synchronised_insert(conn, candidates, empty_skipped=0, **kwargs):
        barrier.wait(timeout=5)
        return original_insert_candidates(
            conn, candidates, empty_skipped=empty_skipped, **kwargs
        )

    monkeypatch.setattr(importer, "_insert_candidates", synchronised_insert)

    def run_import():
        worker_conn = open_project(db_path)
        try:
            return import_csv(
                worker_conn,
                csv_path,
                id_column="id",
                text_columns=["text"],
            )
        finally:
            worker_conn.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(run_import) for _ in range(2)]
        imported = [future.result(timeout=10) for future in futures]

    assert sorted(
        (
            result.created,
            result.duplicate_skipped,
            len(result.created_ids),
            result.empty_skipped,
        )
        for result in imported
    ) == [(0, 1, 0, 0), (1, 0, 1, 0)]

    conn = open_project(db_path)
    try:
        assert [source["display_id"] for source in list_sources(conn)] == ["A"]
    finally:
        conn.close()


def test_import_csv_does_not_rollback_an_existing_transaction(tmp_path):
    """Reject nested imports without rolling back caller-owned changes."""
    csv_path = tmp_path / "nested.csv"
    csv_path.write_text("id,text\nA,hello\n", encoding="utf-8")
    conn = create_project(tmp_path / "nested.ace", "test")
    conn.execute("UPDATE project SET name = 'Uncommitted'")

    try:
        with pytest.raises(
            sqlite3.OperationalError,
            match="Cannot import sources inside an existing transaction",
        ):
            import_csv(conn, csv_path, id_column="id", text_columns=["text"])

        assert conn.in_transaction
        assert conn.execute("SELECT name FROM project").fetchone()[0] == "Uncommitted"
        assert list_sources(conn) == []
    finally:
        conn.rollback()
        conn.close()


def test_import_text_files_skips_duplicate_display_ids(tmp_path):
    """Re-importing the same folder skips files whose stem already exists."""
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "one.txt").write_text("First document")
    (folder / "two.txt").write_text("Second document")
    db_path = tmp_path / "docs.ace"
    conn = create_project(db_path, "test")

    try:
        created, skipped, ids = import_text_files(conn, folder)
        assert (created, skipped) == (2, 0)
        # The created ids map to the imported files in order.
        by_id = {s["id"]: s for s in list_sources(conn)}
        assert [by_id[i]["display_id"] for i in ids] == ["one", "two"]

        created, skipped, ids = import_text_files(conn, folder)
        assert (created, skipped) == (0, 2)
        assert ids == []

        sources = {s["display_id"]: s for s in list_sources(conn)}
        assert set(sources) == {"one", "two"}
        assert (
            get_source_content(conn, sources["one"]["id"])["content_text"]
            == "First document"
        )
    finally:
        conn.close()


def test_import_text_files_rolls_back_batch_when_later_source_fails(tmp_path):
    """A failed file must not leave earlier files from the batch persisted."""
    folder = tmp_path / "rollback-files"
    folder.mkdir()
    (folder / "alpha.txt").write_text("Alpha", encoding="utf-8")
    (folder / "beta.txt").write_text("Beta", encoding="utf-8")
    conn = create_project(tmp_path / "rollback-files.ace", "test")
    conn.execute(
        """
        CREATE TRIGGER fail_second_import_file
        BEFORE INSERT ON source
        WHEN NEW.display_id = 'beta'
        BEGIN
            SELECT RAISE(ABORT, 'injected import failure');
        END
        """
    )
    conn.commit()

    try:
        with pytest.raises(Exception, match="injected import failure"):
            import_text_files(conn, folder)

        assert list_sources(conn) == []
        assert not conn.in_transaction
    finally:
        conn.close()


def test_import_text_files_skips_empty_files(tmp_path):
    """Empty and whitespace-only text files are skipped, not imported."""
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "empty.txt").write_text("")
    (folder / "spaces.md").write_text("   \n")
    (folder / "filled.txt").write_text("First document")
    db_path = tmp_path / "docs.ace"
    conn = create_project(db_path, "test")

    try:
        result = import_text_files(conn, folder)

        created, duplicate_skipped, ids = result
        assert (created, duplicate_skipped, result.empty_skipped) == (1, 0, 2)
        assert len(ids) == 1
        sources = list_sources(conn)
        assert [s["display_id"] for s in sources] == ["filled"]
        assert (
            get_source_content(conn, sources[0]["id"])["content_text"]
            == "First document"
        )
    finally:
        conn.close()


def test_import_csv_latin1(tmp_path):
    """Write bytes with a latin-1 char and verify decoding fallback."""
    csv_path = tmp_path / "latin1.csv"
    # \xe9 is 'e' with acute accent in latin-1, invalid in utf-8
    csv_path.write_bytes(b"id,text\nL1,caf\xe9\n")

    db_path = tmp_path / "latin1.ace"
    conn = create_project(db_path, "test")
    count, _skipped, _ids = import_csv(conn, csv_path, id_column="id", text_columns=["text"])
    assert count == 1
    sources = list_sources(conn)
    assert sources[0]["display_id"] == "L1"
    content = get_source_content(conn, sources[0]["id"])
    assert content["content_text"] == "caf\u00e9"
    conn.close()


# ---------------------------------------------------------------------------
# Folder import preview seams: recursive scan, classification, manifest.
#
# These cover the read-only preview contract. Confirmation revalidation and
# atomic insertion behaviour is covered in the section below.
# ---------------------------------------------------------------------------


def _build_folder_import_tree(tmp_path: Path) -> Path:
    """Create the standard preview fixture tree used by classification tests.

    Examined regular candidates: top.txt, nested/kept.md, image.png.
    Everything else (hidden file, hidden directory subtree, plain directory,
    directory carrying a supported suffix) must be rejected before totals.
    """
    folder = tmp_path / "import-tree"
    folder.mkdir()
    (folder / "top.txt").write_text("Top-level text", encoding="utf-8")
    nested = folder / "nested"
    nested.mkdir()
    (nested / "kept.md").write_text("# Kept markdown", encoding="utf-8")
    (folder / "image.png").write_bytes(b"\x89PNG fake image bytes")
    (folder / ".hidden.txt").write_text("hidden top-level", encoding="utf-8")
    hidden_dir = folder / ".hidden-dir"
    hidden_dir.mkdir()
    (hidden_dir / "inside.md").write_text("hidden nested", encoding="utf-8")
    (folder / "plain-dir").mkdir()
    (folder / "folder.txt").mkdir()  # directory carrying a supported suffix
    return folder


def _add_posix_non_regular_entries(folder: Path) -> None:
    """Add a file symlink, a directory symlink, and a FIFO under ``folder``."""
    (folder / "link-to-top.txt").symlink_to(folder / "top.txt")
    (folder / "linked-dir").symlink_to(folder / "nested")
    os.mkfifo(folder / "pipe.txt")


def test_folder_import_recursive_discovers_nested_supported_files(tmp_path):
    """Nested TXT/MD candidates are found recursively in deterministic order."""
    folder = _build_folder_import_tree(tmp_path)

    preview = build_folder_import_preview(folder, existing_ids=set())

    ready_entries = preview.manifest.ready_entries
    assert [entry.relative_path for entry in ready_entries] == [
        "nested/kept.md",
        "top.txt",
    ]
    assert [entry.display_id for entry in ready_entries] == ["kept", "top"]
    contents = {entry.display_id: entry.content_text for entry in ready_entries}
    assert contents["top"] == "Top-level text"
    assert contents["kept"] == "# Kept markdown"
    assert all(entry.fingerprint is not None for entry in ready_entries)


def test_folder_import_classification_excludes_hidden_paths_and_directories(tmp_path):
    """Hidden files, hidden subtrees, and directories never become entries."""
    folder = _build_folder_import_tree(tmp_path)

    preview = build_folder_import_preview(folder, existing_ids=set())

    all_paths = {entry.relative_path for entry in preview.manifest.entries}
    assert ".hidden.txt" not in all_paths
    assert ".hidden-dir/inside.md" not in all_paths
    assert "plain-dir" not in all_paths
    assert "folder.txt" not in all_paths  # directory despite supported suffix
    unsupported = [
        entry
        for entry in preview.manifest.entries
        if entry.category == "unsupported"
    ]
    assert [entry.relative_path for entry in unsupported] == ["image.png"]


@pytest.mark.skipif(os.name != "posix", reason="symlinks and FIFOs require POSIX")
def test_folder_import_classification_treats_non_regular_entries_as_excluded(tmp_path):
    """Symlinks (even to supported files) and FIFOs are not candidates."""
    folder = _build_folder_import_tree(tmp_path)
    _add_posix_non_regular_entries(folder)

    preview = build_folder_import_preview(folder, existing_ids=set())

    all_paths = {entry.relative_path for entry in preview.manifest.entries}
    assert "link-to-top.txt" not in all_paths
    assert "pipe.txt" not in all_paths
    # The symlinked directory must not be recursed into: kept.md appears once.
    kept_paths = [
        entry.relative_path
        for entry in preview.manifest.entries
        if entry.display_id == "kept"
    ]
    assert kept_paths == ["nested/kept.md"]


def test_folder_import_hidden_paths_do_not_affect_totals(tmp_path):
    """Totals cover examined regular files only; hidden paths add nothing."""
    folder = _build_folder_import_tree(tmp_path)

    preview = build_folder_import_preview(folder, existing_ids=set())

    assert preview.total_files == 3  # top.txt, nested/kept.md, image.png
    assert preview.counts == {
        "supported-ready": 2,
        "unsupported": 1,
        "unreadable": 0,
        "empty": 0,
        "duplicate": 0,
    }


def test_folder_import_classification_counts_each_regular_file_once(tmp_path):
    """Every examined regular file lands in exactly one of the five categories."""
    folder = _build_folder_import_tree(tmp_path)

    preview = build_folder_import_preview(folder, existing_ids={"kept"})

    assert sum(preview.counts.values()) == preview.total_files
    assert preview.counts == {
        "supported-ready": 1,  # top.txt
        "unsupported": 1,  # image.png
        "unreadable": 0,
        "empty": 0,
        "duplicate": 1,  # nested/kept.md matches the supplied existing label
    }
    categories = {
        entry.relative_path: entry.category for entry in preview.manifest.entries
    }
    assert categories == {
        "top.txt": "supported-ready",
        "nested/kept.md": "duplicate",
        "image.png": "unsupported",
    }


def test_folder_import_classification_reads_utf8_empty_and_unreadable(
    tmp_path, monkeypatch
):
    """Reads use UTF-8; read/decode failures classify without raising."""
    folder = tmp_path / "readability"
    folder.mkdir()
    (folder / "good.txt").write_text("caf\u00e9 unicode", encoding="utf-8")
    (folder / "empty.txt").write_text("", encoding="utf-8")
    (folder / "blank.md").write_text("   \n\t", encoding="utf-8")
    (folder / "binary.md").write_bytes(b"\xff\xfe\x00bad")

    preview = build_folder_import_preview(folder, existing_ids=set())

    by_path = {entry.relative_path: entry for entry in preview.manifest.entries}
    assert by_path["good.txt"].category == "supported-ready"
    assert by_path["good.txt"].content_text == "caf\u00e9 unicode"
    assert by_path["empty.txt"].category == "empty"
    assert by_path["blank.md"].category == "empty"
    assert by_path["binary.md"].category == "unreadable"

    # Ready fingerprints pin content bytes plus immutable identity metadata.
    good_path = folder / "good.txt"
    fingerprint = by_path["good.txt"].fingerprint
    assert fingerprint is not None
    assert fingerprint.content_sha256 == hashlib.sha256(
        good_path.read_bytes()
    ).hexdigest()
    assert fingerprint.size == good_path.stat().st_size
    assert fingerprint.mtime_ns == good_path.stat().st_mtime_ns
    assert fingerprint.device == good_path.stat().st_dev
    assert fingerprint.inode == good_path.stat().st_ino

    # A read failure after listing (permissions revoked, etc.) stays inside
    # the preview: every entry classifies as unreadable, none raises.
    def broken_reader(path):
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(importer, "_read_folder_file_bytes", broken_reader)
    failed_preview = build_folder_import_preview(folder, existing_ids=set())
    assert {entry.category for entry in failed_preview.manifest.entries} == {
        "unreadable"
    }
    assert all(entry.fingerprint is None for entry in failed_preview.manifest.entries)


def test_folder_import_in_batch_display_id_collisions_classify_one_ready(tmp_path):
    """Same display ID from several files yields one ready entry, rest duplicate.

    Mirrors confirmed import accounting (``_insert_candidates``): the first
    entry per label in deterministic relative-path order classifies ready and
    claims the label; later collisions classify duplicate even when empty, and
    empty entries claim nothing.
    """
    folder = tmp_path / "collide"
    (folder / "docs").mkdir(parents=True)
    (folder / "deep" / "notes").mkdir(parents=True)
    (folder / "report.md").write_text("root report", encoding="utf-8")
    (folder / "docs" / "report.txt").write_text("nested report", encoding="utf-8")
    (folder / "deep" / "notes" / "report.md").write_text(
        "deep report", encoding="utf-8"
    )
    # Extension variants collide on the same stem.
    (folder / "guide.TXT").write_text("upper guide", encoding="utf-8")
    (folder / "guide.md").write_text("lower guide", encoding="utf-8")
    # A ready file claims its label: the later empty twin is a duplicate.
    (folder / "taken.md").write_text("taken content", encoding="utf-8")
    (folder / "taken.txt").write_text("", encoding="utf-8")
    # An empty file claims nothing: the later filled twin stays ready.
    (folder / "dup.md").write_text("", encoding="utf-8")
    (folder / "dup.txt").write_text("filled", encoding="utf-8")
    (folder / "blank.md").write_text("", encoding="utf-8")
    (folder / "blank.txt").write_text("   \n", encoding="utf-8")
    (folder / "unique.txt").write_text("unique", encoding="utf-8")

    preview = build_folder_import_preview(folder, existing_ids=set())

    categories = {
        entry.relative_path: entry.category for entry in preview.manifest.entries
    }
    assert categories == {
        "blank.md": "empty",
        "blank.txt": "empty",
        "deep/notes/report.md": "supported-ready",
        "docs/report.txt": "duplicate",
        "dup.md": "empty",
        "dup.txt": "supported-ready",
        "guide.TXT": "supported-ready",
        "guide.md": "duplicate",
        "report.md": "duplicate",
        "taken.md": "supported-ready",
        "taken.txt": "duplicate",
        "unique.txt": "supported-ready",
    }
    assert preview.counts == {
        "supported-ready": 5,
        "unsupported": 0,
        "unreadable": 0,
        "empty": 3,
        "duplicate": 4,
    }
    assert sum(preview.counts.values()) == preview.total_files == 12


def test_folder_import_preview_counts_are_immutable_and_derived(tmp_path):
    """Counts derive from the immutable entries and reject external mutation."""
    folder = _build_folder_import_tree(tmp_path)

    preview = build_folder_import_preview(folder, existing_ids=set())

    assert preview.counts == preview.manifest.counts
    assert preview.total_files == len(preview.manifest.entries) == 3
    with pytest.raises(TypeError):
        preview.counts["supported-ready"] = 99
    with pytest.raises(TypeError):
        preview.manifest.counts["unsupported"] = 99


def test_folder_import_fingerprint_includes_filesystem_identity(tmp_path):
    """Fingerprints pin device/inode alongside content, size, and mtime."""
    folder = tmp_path / "fingerprint"
    folder.mkdir()
    path = folder / "note.txt"
    path.write_text("original", encoding="utf-8")

    preview = build_folder_import_preview(folder, existing_ids=set())
    fingerprint = preview.manifest.ready_entries[0].fingerprint

    stat_result = path.lstat()
    assert fingerprint is not None
    assert fingerprint.content_sha256 == hashlib.sha256(
        path.read_bytes()
    ).hexdigest()
    assert fingerprint.size == stat_result.st_size
    assert fingerprint.mtime_ns == stat_result.st_mtime_ns
    assert fingerprint.device == stat_result.st_dev
    assert fingerprint.inode == stat_result.st_ino
    # An untouched file keeps a stable fingerprint across previews.
    again = build_folder_import_preview(folder, existing_ids=set())
    assert again.manifest.ready_entries[0].fingerprint == fingerprint


def test_folder_import_fingerprint_detects_metadata_preserving_replacement(tmp_path):
    """Replacement is detected even when size and mtime are preserved.

    Two replacement shapes must both change the fingerprint: an in-place
    rewrite with same-length bytes and a restored mtime (content changes), and
    identical content moved into place under a fresh inode (identity changes).
    """
    folder = tmp_path / "replacement"
    folder.mkdir()
    path = folder / "note.txt"
    path.write_bytes(b"original-bytes")

    fingerprint = build_folder_import_preview(
        folder, existing_ids=set()
    ).manifest.ready_entries[0].fingerprint
    assert fingerprint is not None

    # In-place same-length rewrite with the original mtime restored.
    original_stat = path.lstat()
    path.write_bytes(b"REPLACED-bytes")
    os.utime(path, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    rewritten = build_folder_import_preview(folder, existing_ids=set())
    rewritten_fp = rewritten.manifest.ready_entries[0].fingerprint
    assert rewritten_fp is not None
    assert rewritten_fp.size == fingerprint.size
    assert rewritten_fp.mtime_ns == fingerprint.mtime_ns
    assert rewritten_fp.content_sha256 != fingerprint.content_sha256
    assert rewritten_fp != fingerprint

    # Identical content restored via a fresh inode, mtime restored again.
    fresh_stat = path.lstat()
    swap = folder / "swap.tmp"
    swap.write_bytes(b"original-bytes")
    os.replace(swap, path)
    os.utime(path, ns=(fresh_stat.st_atime_ns, fresh_stat.st_mtime_ns))
    swapped_stat = path.lstat()
    if swapped_stat.st_ino == fresh_stat.st_ino:
        pytest.skip("filesystem reused the inode; identity change unobservable")
    restored = build_folder_import_preview(folder, existing_ids=set())
    restored_fp = restored.manifest.ready_entries[0].fingerprint
    assert restored_fp is not None
    assert restored_fp.content_sha256 == fingerprint.content_sha256
    assert restored_fp.size == fingerprint.size
    assert restored_fp.mtime_ns == fingerprint.mtime_ns
    assert restored_fp.inode != fingerprint.inode
    assert restored_fp != fingerprint


def test_folder_import_classification_recognises_uppercase_suffixes(tmp_path):
    """Suffix matching is case-insensitive: .TXT and .MD are supported."""
    folder = tmp_path / "uppercase"
    folder.mkdir()
    (folder / "UPPER.TXT").write_text("Upper", encoding="utf-8")
    (folder / "Notes.MD").write_text("# Notes", encoding="utf-8")
    (folder / "photo.PNG").write_bytes(b"\x89PNG")

    preview = build_folder_import_preview(folder, existing_ids=set())

    assert [entry.display_id for entry in preview.manifest.ready_entries] == [
        "Notes",
        "UPPER",
    ]
    assert preview.counts["unsupported"] == 1


def test_folder_import_preview_performs_no_database_writes(tmp_path, tmp_db):
    """Previewing must not create sources or leave a transaction open."""
    folder = _build_folder_import_tree(tmp_path)
    conn = create_project(tmp_path / "preview.ace", "test")

    try:
        before = list_sources(conn)
        preview = preview_folder_import(conn, folder)

        assert list_sources(conn) == before
        assert not conn.in_transaction
        by_path = {entry.relative_path: entry for entry in preview.manifest.entries}
        assert by_path["nested/kept.md"].category == "supported-ready"
    finally:
        conn.close()


def test_folder_import_duplicate_against_live_database_labels(tmp_path, tmp_db):
    """Duplicate classification reads current labels without mutating them."""
    folder = tmp_path / "dup-tree"
    folder.mkdir()
    (folder / "new.txt").write_text("New content", encoding="utf-8")
    (folder / "taken.md").write_text("Taken content", encoding="utf-8")
    conn = create_project(tmp_path / "dup.ace", "test")

    try:
        add_source(
            conn,
            display_id="taken",
            content_text="Existing source",
            source_type="file",
        )

        preview = preview_folder_import(conn, folder)

        by_path = {entry.relative_path: entry for entry in preview.manifest.entries}
        assert by_path["taken.md"].category == "duplicate"
        assert by_path["new.txt"].category == "supported-ready"
        assert preview.counts["duplicate"] == 1
        assert len(list_sources(conn)) == 1  # preview added nothing
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Folder import confirmation: revalidate saved ready entries, then insert
# the validated batch through one atomic transaction.
# ---------------------------------------------------------------------------


def _build_confirm_tree(tmp_path: Path) -> Path:
    """Create a two-ready-file folder (one nested) for confirmation tests."""
    folder = tmp_path / "confirm-tree"
    folder.mkdir()
    (folder / "alpha.txt").write_text("Alpha content", encoding="utf-8")
    nested = folder / "nested"
    nested.mkdir()
    (nested / "beta.md").write_text("Beta content", encoding="utf-8")
    return folder


def _spy_on_insert_candidates(monkeypatch) -> list:
    """Replace the insertion seam with a recorder; return the call log."""
    calls: list = []
    monkeypatch.setattr(
        importer,
        "_insert_candidates",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )
    return calls


def test_folder_import_confirm_requires_repreview_when_ready_file_modified(
    tmp_path, monkeypatch
):
    """A ready file edited after preview aborts confirmation before any write."""
    folder = tmp_path / "modified"
    folder.mkdir()
    (folder / "alpha.txt").write_text("Alpha content", encoding="utf-8")
    (folder / "beta.txt").write_text("Beta content", encoding="utf-8")
    conn = create_project(tmp_path / "modified.ace", "test")

    try:
        preview = preview_folder_import(conn, folder)
        assert preview.counts["supported-ready"] == 2
        (folder / "alpha.txt").write_text("Alpha content changed", encoding="utf-8")
        insert_calls = _spy_on_insert_candidates(monkeypatch)

        result = confirm_folder_import(conn, preview.manifest)

        assert isinstance(result, FolderImportRepreviewRequired)
        assert result.relative_path == "alpha.txt"
        assert list_sources(conn) == []
        assert not conn.in_transaction
        assert insert_calls == []
    finally:
        conn.close()


def test_folder_import_confirm_requires_repreview_when_ready_file_deleted(
    tmp_path, monkeypatch
):
    """A ready file removed after preview aborts confirmation before any write."""
    folder = tmp_path / "deleted"
    folder.mkdir()
    (folder / "alpha.txt").write_text("Alpha content", encoding="utf-8")
    (folder / "beta.txt").write_text("Beta content", encoding="utf-8")
    conn = create_project(tmp_path / "deleted.ace", "test")

    try:
        preview = preview_folder_import(conn, folder)
        assert preview.counts["supported-ready"] == 2
        (folder / "alpha.txt").unlink()
        insert_calls = _spy_on_insert_candidates(monkeypatch)

        result = confirm_folder_import(conn, preview.manifest)

        assert isinstance(result, FolderImportRepreviewRequired)
        assert result.relative_path == "alpha.txt"
        assert list_sources(conn) == []
        assert not conn.in_transaction
        assert insert_calls == []
    finally:
        conn.close()


def test_folder_import_confirm_requires_repreview_when_fresh_read_fails(
    tmp_path, monkeypatch
):
    """A ready file that no longer reads aborts confirmation before any write."""
    folder = _build_confirm_tree(tmp_path)
    conn = create_project(tmp_path / "unreadable.ace", "test")

    try:
        preview = preview_folder_import(conn, folder)
        assert preview.counts["supported-ready"] == 2

        def broken_reader(path, saved_fingerprint):
            raise OSError(13, "Permission denied")

        monkeypatch.setattr(
            importer, "_read_validated_ready_bytes", broken_reader
        )
        insert_calls = _spy_on_insert_candidates(monkeypatch)

        result = confirm_folder_import(conn, preview.manifest)

        assert isinstance(result, FolderImportRepreviewRequired)
        assert result.relative_path == "alpha.txt"
        assert result.detail == "file could not be read (PermissionError)"
        assert list_sources(conn) == []
        assert not conn.in_transaction
        assert insert_calls == []
    finally:
        conn.close()


@pytest.mark.skipif(
    not hasattr(os, "mkfifo"),
    reason="POSIX FIFOs unavailable on this platform",
)
def test_folder_import_confirm_requires_repreview_when_ready_file_replaced_by_fifo(
    tmp_path, monkeypatch
):
    """A ready path swapped to a FIFO aborts promptly, unread and uninserted.

    Regression: confirmation must validate the path's file type before any
    content read — opening a FIFO replacement for a blocking read would hang
    forever with no writer. A live timeout guard fails instead of hanging if
    the implementation ever blocks.
    """
    folder = _build_confirm_tree(tmp_path)
    conn = create_project(tmp_path / "fifo.ace", "test")

    try:
        preview = preview_folder_import(conn, folder)
        assert preview.counts["supported-ready"] == 2

        victim = folder / "alpha.txt"
        victim.unlink()
        os.mkfifo(victim)
        insert_calls = _spy_on_insert_candidates(monkeypatch)

        outcome: dict = {}

        def _confirm():
            try:
                outcome["result"] = confirm_folder_import(conn, preview.manifest)
            except BaseException as exc:  # surfaced on the main thread below
                outcome["error"] = exc

        reader = threading.Thread(target=_confirm, daemon=True, name="confirm-fifo")
        reader.start()
        reader.join(timeout=10)
        if reader.is_alive():
            pytest.fail(
                "confirm_folder_import blocked on a FIFO replacement; it must "
                "validate the file type before any content read"
            )

        result = outcome.get("result", outcome.get("error"))
        assert isinstance(result, FolderImportRepreviewRequired)
        assert result.relative_path == "alpha.txt"
        assert result.detail == "file is not a regular file"
        assert list_sources(conn) == []
        assert not conn.in_transaction
        assert insert_calls == []
    finally:
        conn.close()


@pytest.mark.skipif(
    not hasattr(os, "mkfifo"),
    reason="POSIX FIFOs unavailable on this platform",
)
def test_folder_import_preview_replacement_by_fifo_returns_unreadable_promptly(
    tmp_path, monkeypatch
):
    """Preview must not block when an enumerated file becomes a FIFO before read."""
    folder = tmp_path / "texts"
    folder.mkdir()
    victim = folder / "victim.txt"
    victim.write_text("content", encoding="utf-8")

    original_reader = importer._read_folder_file_bytes

    def replace_then_read(path):
        path.unlink()
        os.mkfifo(path)
        return original_reader(path)

    monkeypatch.setattr(importer, "_read_folder_file_bytes", replace_then_read)
    outcome: dict = {}

    def _preview():
        try:
            outcome["result"] = build_folder_import_preview(folder, set())
        except BaseException as exc:
            outcome["error"] = exc

    reader = threading.Thread(target=_preview, daemon=True, name="preview-fifo")
    reader.start()
    reader.join(timeout=2)
    if reader.is_alive():
        pytest.fail("build_folder_import_preview blocked reading a FIFO replacement")

    result = outcome.get("result", outcome.get("error"))
    assert result.manifest.entries[0].category == "unreadable"


def test_folder_import_confirm_requires_repreview_when_path_replaced_during_read(
    tmp_path, monkeypatch
):
    """A ready path swapped mid-read must re-preview, not import stale bytes.

    Regression: the descriptor is opened and fstat-verified before the read,
    so a replacement landing between that check and the read is only caught
    by revalidating the path after the read. The injected ``os.read`` hook
    swaps the path to a new inode with different content while the old inode
    is still open — without the post-read check the old bytes plus the
    pre-read stat match the saved fingerprint and the stale content would be
    imported.
    """
    folder = _build_confirm_tree(tmp_path)
    conn = create_project(tmp_path / "midread-swap.ace", "test")

    try:
        preview = preview_folder_import(conn, folder)
        assert preview.counts["supported-ready"] == 2

        victim = folder / "alpha.txt"
        real_read = os.read
        hooked = {"swapped": False}

        def hooked_read(fd, nbytes):
            if not hooked["swapped"]:
                hooked["swapped"] = True
                victim.unlink()
                victim.write_text("Replaced during read", encoding="utf-8")
            return real_read(fd, nbytes)

        monkeypatch.setattr(os, "read", hooked_read)
        insert_calls = _spy_on_insert_candidates(monkeypatch)

        result = confirm_folder_import(conn, preview.manifest)

        assert hooked["swapped"]
        assert isinstance(result, FolderImportRepreviewRequired)
        assert result.relative_path == "alpha.txt"
        assert result.detail == "file changed since preview"
        assert list_sources(conn) == []
        assert not conn.in_transaction
        assert insert_calls == []
    finally:
        conn.close()


def test_folder_import_confirm_requires_repreview_when_file_mutated_during_read(
    tmp_path, monkeypatch
):
    """In-place metadata-only mutation during the read forces re-preview.

    Regression: rewriting a ready file with identical bytes mid-read keeps
    content, size, and inode stable, so only the post-read descriptor
    revalidation (size/mtime against the saved fingerprint) can catch it.
    Without that check the stale pre-read stat plus unchanged bytes would be
    accepted and imported.
    """
    folder = _build_confirm_tree(tmp_path)
    conn = create_project(tmp_path / "midread-mutate.ace", "test")

    try:
        preview = preview_folder_import(conn, folder)
        assert preview.counts["supported-ready"] == 2
        saved = preview.manifest.ready_entries[0].fingerprint
        assert saved is not None

        victim = folder / "alpha.txt"
        original = victim.read_text(encoding="utf-8")
        real_read = os.read
        hooked = {"touched": False, "mtime_advanced": False}

        def hooked_read(fd, nbytes):
            if not hooked["touched"]:
                hooked["touched"] = True
                fd_write = os.open(victim, os.O_WRONLY | os.O_TRUNC)
                try:
                    os.write(fd_write, original.encode("utf-8"))
                finally:
                    os.close(fd_write)
                hooked["mtime_advanced"] = (
                    victim.stat().st_mtime_ns != saved.mtime_ns
                )
            return real_read(fd, nbytes)

        monkeypatch.setattr(os, "read", hooked_read)
        insert_calls = _spy_on_insert_candidates(monkeypatch)

        result = confirm_folder_import(conn, preview.manifest)

        assert hooked["mtime_advanced"]
        assert isinstance(result, FolderImportRepreviewRequired)
        assert result.relative_path == "alpha.txt"
        assert result.detail == "file changed since preview"
        assert list_sources(conn) == []
        assert not conn.in_transaction
        assert insert_calls == []
    finally:
        conn.close()


def test_folder_import_confirm_excludes_files_added_after_preview(tmp_path):
    """Confirmation imports the saved manifest only; later files never join."""

    folder = _build_confirm_tree(tmp_path)
    conn = create_project(tmp_path / "added.ace", "test")

    try:
        preview = preview_folder_import(conn, folder)
        assert preview.counts["supported-ready"] == 2
        (folder / "gamma.txt").write_text("Late arrival", encoding="utf-8")

        result = confirm_folder_import(conn, preview.manifest)

        assert isinstance(result, ImportResult)
        assert result.created == 2
        sources = list_sources(conn)
        assert {s["display_id"] for s in sources} == {"alpha", "beta"}
        assert len(result.created_ids) == 2
        assert not conn.in_transaction
    finally:
        conn.close()


def test_folder_import_confirm_rolls_back_batch_when_second_source_fails(tmp_path):
    """An insertion failure mid-batch rolls back the whole confirmed batch."""
    folder = _build_confirm_tree(tmp_path)
    conn = create_project(tmp_path / "confirm-rollback.ace", "test")
    conn.execute(
        """
        CREATE TRIGGER fail_second_confirm_source
        BEFORE INSERT ON source
        WHEN NEW.display_id = 'beta'
        BEGIN
            SELECT RAISE(ABORT, 'injected import failure');
        END
        """
    )
    conn.commit()

    try:
        preview = preview_folder_import(conn, folder)

        with pytest.raises(Exception, match="injected import failure"):
            confirm_folder_import(conn, preview.manifest)

        assert list_sources(conn) == []
        assert not conn.in_transaction
    finally:
        conn.close()


def test_folder_import_confirm_preserves_preview_accounting(tmp_path):
    """Confirmed counts match the reviewed manifest; IDs are committed ones."""
    folder = tmp_path / "accounting"
    folder.mkdir()
    (folder / "taken.md").write_text("Taken content", encoding="utf-8")
    (folder / "empty.txt").write_text("", encoding="utf-8")
    (folder / "alpha.txt").write_text("Alpha content", encoding="utf-8")
    (folder / "beta.md").write_text("Beta content", encoding="utf-8")
    conn = create_project(tmp_path / "accounting.ace", "test")

    try:
        add_source(
            conn,
            display_id="taken",
            content_text="Existing source",
            source_type="file",
        )
        preview = preview_folder_import(conn, folder)
        assert preview.counts == {
            "supported-ready": 2,
            "unsupported": 0,
            "unreadable": 0,
            "empty": 1,
            "duplicate": 1,
        }

        result = confirm_folder_import(conn, preview.manifest)

        assert isinstance(result, ImportResult)
        assert (
            result.created,
            result.duplicate_skipped,
            result.empty_skipped,
        ) == (
            preview.counts["supported-ready"],
            preview.counts["duplicate"],
            preview.counts["empty"],
        )
        sources = list_sources(conn)
        by_label = {s["display_id"]: s for s in sources}
        assert set(by_label) == {"taken", "alpha", "beta"}
        assert (
            get_source_content(conn, by_label["taken"]["id"])["content_text"]
            == "Existing source"
        )
        assert set(result.created_ids) == {
            by_label["alpha"]["id"],
            by_label["beta"]["id"],
        }
        assert not conn.in_transaction
    finally:
        conn.close()


def test_import_csv_accepts_147k_field_and_translates_field_limit_error(
    tmp_path, monkeypatch
):
    """Issue #365: source CSV accepts >131,072-char fields and explains over-limit errors."""
    import csv as _csv

    from ace.services import importer as importer_mod
    from ace.services.csv_limits import translate_csv_error

    long_text = "a" * 147_000
    csv_path = tmp_path / "long-transcript.csv"
    csv_path.write_text(f"id,text\nP1,{long_text}\n", encoding="utf-8")

    conn = create_project(tmp_path / "long.ace", "Long")
    try:
        count, _skipped, _ids = import_csv(
            conn, csv_path, id_column="id", text_columns=["text"],
        )
        assert count == 1
        sid = list_sources(conn)[0]["id"]
        assert len(get_source_content(conn, sid)["content_text"]) == 147_000
    finally:
        conn.close()

    # Over-limit csv.Error surfaces as a clear ValueError naming the limit.
    err = translate_csv_error(_csv.Error("field larger than field limit (10485760)"))
    assert isinstance(err, ValueError)
    assert "10,485,760 characters" in str(err)

    class RaisingReader:
        def __init__(self, *_args, **_kwargs):
            pass

        @property
        def fieldnames(self):
            raise _csv.Error("field larger than field limit (131072)")

    monkeypatch.setattr(importer_mod.csv, "DictReader", RaisingReader)
    with pytest.raises(ValueError, match="maximum supported field size"):
        with importer_mod.stream_tabular(csv_path) as (_cols, rows):
            list(rows)

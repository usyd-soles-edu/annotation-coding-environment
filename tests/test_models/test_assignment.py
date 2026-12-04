"""Tests for the assignment model."""

import sqlite3

import pytest

from ace.db.connection import create_project
from ace.models.assignment import (
    add_assignment,
    get_assignments_for_coder,
    set_flagged,
)
from ace.models.project import list_coders
from ace.models.source import add_source


@pytest.mark.parametrize("count", [100, 400])
def test_source_index_lookup_materialises_only_the_requested_assignment(tmp_db, count):
    from ace.models.assignment import ensure_assignments
    from ace.routes.api_support import _resolve_source_id

    conn = create_project(tmp_db, "Lookup")
    coder = list_coders(conn)[0]["id"]
    sources = [add_source(conn, f"S{i}", "Text.", "row") for i in range(count)]
    ensure_assignments(conn, coder)
    returned = []

    def rows(cursor, values):
        row = sqlite3.Row(cursor, values)
        returned.append(row)
        return row

    conn.row_factory = rows
    try:
        assert _resolve_source_id(conn, coder, count - 1) == sources[-1]
        assert len(returned) <= 1
        assert _resolve_source_id(conn, coder, -1) is None
        assert _resolve_source_id(conn, coder, count) is None
        assert _resolve_source_id(conn, coder, 10**100) is None
        assert _resolve_source_id(conn, "missing-coder", 0) is None
    finally:
        conn.close()


def test_source_index_lookup_matches_full_order_and_external_changes(tmp_db):
    from ace.db.connection import open_project
    from ace.routes.api_support import _resolve_source_id

    conn = create_project(tmp_db, "Lookup ordering")
    coder = list_coders(conn)[0]["id"]
    sources = [add_source(conn, f"S{i}", "Text.", "row") for i in range(5)]
    for source in reversed(sources):
        add_assignment(conn, source, coder)
    try:
        def check_order():
            expected = [r["source_id"] for r in get_assignments_for_coder(conn, coder)]
            assert [_resolve_source_id(conn, coder, i) for i in range(len(expected))] == expected
            assert _resolve_source_id(conn, coder, len(expected)) is None

        check_order()
        other = open_project(tmp_db)
        try:
            other.execute("UPDATE source SET sort_order = 1 WHERE id != ?", (sources[-1],))
            other.execute("DELETE FROM assignment WHERE source_id = ?", (sources[1],))
            other.commit()
            check_order()  # Includes tied sort orders and an assignment removed by another window.
        finally:
            other.close()
    finally:
        conn.close()


@pytest.mark.parametrize("count", [10, 100])
def test_source_index_matches_display_order_after_statistics_change(tmp_db, count):
    from ace.models.assignment import get_source_id_at_index

    conn = create_project(tmp_db, "Tied source order")
    coder = list_coders(conn)[0]["id"]
    sources = [add_source(conn, f"S{i}", "Text.", "row") for i in range(count)]
    conn.execute("UPDATE source SET sort_order = 1")
    conn.commit()
    # Assignment insertion order deliberately differs from source order.
    for source in reversed(sources):
        add_assignment(conn, source, coder)
    try:
        for refresh_statistics in (False, True):
            if refresh_statistics:
                conn.execute("ANALYZE")
            displayed = [row["source_id"] for row in get_assignments_for_coder(conn, coder)]
            resolved = [get_source_id_at_index(conn, coder, i) for i in range(count)]
            assert resolved == displayed
        assert displayed == sources
    finally:
        conn.close()


def _setup(conn):
    s1 = add_source(conn, "S001", "First source text.", "row")
    coders = list_coders(conn)
    coder_id = coders[0]["id"]
    return s1, coder_id


def test_add_assignment_defaults_flagged_to_zero(tmp_db):
    conn = create_project(tmp_db, "Test")
    s1, coder_id = _setup(conn)
    add_assignment(conn, s1, coder_id)
    rows = get_assignments_for_coder(conn, coder_id)
    assert len(rows) == 1
    assert rows[0]["flagged"] == 0


def test_set_flagged_writes_flagged_and_updated_at(tmp_db):
    conn = create_project(tmp_db, "Test")
    s1, coder_id = _setup(conn)
    add_assignment(conn, s1, coder_id)

    initial = get_assignments_for_coder(conn, coder_id)[0]
    initial_updated_at = initial["updated_at"]

    set_flagged(conn, s1, coder_id, True)
    rows = get_assignments_for_coder(conn, coder_id)
    assert rows[0]["flagged"] == 1
    # updated_at should have been bumped
    assert rows[0]["updated_at"] >= initial_updated_at

    set_flagged(conn, s1, coder_id, False)
    rows = get_assignments_for_coder(conn, coder_id)
    assert rows[0]["flagged"] == 0


def test_set_flagged_only_affects_matching_row(tmp_db):
    conn = create_project(tmp_db, "Test")
    s1, coder_id = _setup(conn)
    s2 = add_source(conn, "S002", "Second source text.", "row")
    add_assignment(conn, s1, coder_id)
    add_assignment(conn, s2, coder_id)

    set_flagged(conn, s1, coder_id, True)
    rows = {r["source_id"]: r["flagged"] for r in get_assignments_for_coder(conn, coder_id)}
    assert rows[s1] == 1
    assert rows[s2] == 0

"""The coding view reuses unchanged source segmentation without stale offsets."""

from fastapi.testclient import TestClient

from ace.app import create_app
from ace.db.connection import create_project
from ace.models.assignment import _ensure_assignments_no_commit
from ace.models.project import list_coders
from ace.models.source import _add_source_no_commit
from ace.models.annotation import get_annotations_for_source
from ace.models.codebook import add_code
from ace.services import coding_context_cache
from ace.services.coding_context_cache import CodingContextCache
from ace.services import text_splitter


def test_sentence_cache_tracks_text_headings_and_project(tmp_path, monkeypatch):
    first_project = tmp_path / "first.ace"
    second_project = tmp_path / "second.ace"
    create_project(str(first_project), "First").close()
    create_project(str(second_project), "Second").close()
    text = "First sentence. Second sentence. " * 40
    calls = []
    original = text_splitter.split_into_units

    def counted(value, headings):
        calls.append((value, headings))
        return original(value, headings)

    monkeypatch.setattr(text_splitter, "split_into_units", counted)
    cache = CodingContextCache()
    try:
        units = cache.get_sentence_units(str(first_project), "source", text, ())
        units[0]["text"] = "changed by caller"
        assert cache.get_sentence_units(str(first_project), "source", text, ())[0]["text"] == "First sentence."
        assert len(calls) == 1

        changed_text = text.replace("First", "Other", 1)
        assert cache.get_sentence_units(str(first_project), "source", changed_text, ())[0]["text"] == "Other sentence."
        assert len(calls) == 2

        heading = ((0, 15),)
        assert cache.get_sentence_units(str(first_project), "source", text, heading)[0]["type"] == "heading"
        assert len(calls) == 3

        cache.get_sentence_units(str(second_project), "source", text, ())
        cache.get_sentence_units(str(first_project), "source", text, ())
        assert len(calls) == 5
        cache.close()
        cache.get_sentence_units(str(first_project), "source", text, ())
        assert len(calls) == 6
    finally:
        cache.close()


def test_sentence_cache_has_a_size_limit(tmp_path, monkeypatch):
    project = tmp_path / "limited.ace"
    create_project(str(project), "Limited").close()
    monkeypatch.setattr(coding_context_cache, "_MAX_SENTENCE_CHARS", 250_000)
    monkeypatch.setattr(coding_context_cache, "_MAX_SENTENCE_UNITS", 10_000)
    cache = CodingContextCache()
    try:
        for index in range(5):
            text = f"- {index}" + "x" * 69_997
            cache.get_sentence_units(str(project), f"source-{index}", text, ())
        assert cache._sentence_chars <= 250_000
        assert len(cache._sentence_units) <= 3
        for index in range(5):
            text = "- item\n" * 3000 + f"- item {index}"
            cache.get_sentence_units(str(project), f"list-{index}", text, ())
        assert cache._sentence_unit_count <= 10_000
        assert len(cache._sentence_units) <= 3
    finally:
        cache.close()


def test_sentence_cache_keeps_a_long_transcript_working_set(tmp_path, monkeypatch):
    project = tmp_path / "transcripts.ace"
    create_project(str(project), "Transcripts").close()
    sentence = "A substantial interview response with enough detail to form one clear sentence. "
    texts = [f"Opening {index}. " + sentence * 600 for index in range(19)]
    calls = 0

    def counted(value, headings):
        nonlocal calls
        calls += 1
        return [
            {"text": value[:1], "start_offset": index, "end_offset": index + 1,
             "type": "sentence"}
            for index in range(600)
        ]

    monkeypatch.setattr(text_splitter, "split_into_units", counted)
    cache = CodingContextCache()
    try:
        for index, text in enumerate(texts):
            cache.get_sentence_units(str(project), f"source-{index}", text, ())
        for index, text in enumerate(texts):
            cache.get_sentence_units(str(project), f"source-{index}", text, ())
        assert calls == len(texts)
        assert cache._sentence_chars == sum(len(text) for text in texts)
        assert cache._sentence_unit_count == 19 * 600
        assert cache._sentence_chars <= coding_context_cache._MAX_SENTENCE_CHARS
        assert cache._sentence_unit_count <= coding_context_cache._MAX_SENTENCE_UNITS

        for index in range(19, 24):
            cache.get_sentence_units(
                str(project), f"source-{index}", f"Opening {index}. " + sentence * 600, ()
            )
        assert cache._sentence_chars <= coding_context_cache._MAX_SENTENCE_CHARS
        assert cache._sentence_unit_count <= coding_context_cache._MAX_SENTENCE_UNITS
        assert len(cache._sentence_units) < 24
    finally:
        cache.close()


def test_sentence_cache_discards_replaced_project(tmp_path, monkeypatch):
    project = tmp_path / "project.ace"
    replacement = tmp_path / "replacement.ace"
    create_project(str(project), "Original").close()
    create_project(str(replacement), "Replacement").close()
    text = "A source sentence. " * 80
    calls = []
    original = text_splitter.split_into_units

    def counted(value, headings):
        calls.append(value)
        return original(value, headings)

    monkeypatch.setattr(text_splitter, "split_into_units", counted)
    cache = CodingContextCache()
    try:
        cache.get_sentence_units(str(project), "source", text, ())
        replacement.replace(project)
        cache.get_sentence_units(str(project), "source", text, ())
        assert len(calls) == 2
    finally:
        cache.close()


def test_navigation_reuses_sentence_units_for_a_revisited_source(tmp_path, monkeypatch):
    project = tmp_path / "navigation.ace"
    conn = create_project(str(project), "Navigation")
    coder_id = list_coders(conn)[0]["id"]
    _add_source_no_commit(conn, "Short", "Short source.", "row")
    long_text = "A longer source sentence. " * 100
    _add_source_no_commit(conn, "Long", long_text, "row")
    _ensure_assignments_no_commit(conn, coder_id)
    conn.commit()
    conn.close()

    calls = []
    original = text_splitter.split_into_units

    def counted(value, headings):
        if value == long_text:
            calls.append(value)
        return original(value, headings)

    monkeypatch.setattr(text_splitter, "split_into_units", counted)
    app = create_app()
    with TestClient(app) as client:
        app.state.project_path = str(project)
        app.state.coder_id = coder_id
        assert client.get("/code?index=0").status_code == 200
        for start, end in ((0, 1), (1, 0), (0, 1)):
            response = client.post(
                "/api/navigation",
                data={"from_index": start, "to_index": end},
                headers={"HX-Request": "true"},
            )
            assert response.status_code == 200
        assert len(calls) == 1


def test_sentence_actions_share_cached_segmentation(tmp_path, monkeypatch):
    project = tmp_path / "actions.ace"
    conn = create_project(project, "Sentence actions")
    coder_id = list_coders(conn)[0]["id"]
    text = "First sentence. Second sentence. " * 40
    source_id = _add_source_no_commit(conn, "Long", text, "row")
    code_id = add_code(conn, "Theme", "#123456")
    _ensure_assignments_no_commit(conn, coder_id)
    conn.commit()
    expected = text_splitter.split_into_units(text, ())
    calls = []
    original = text_splitter.split_into_units

    def counted(value, headings):
        calls.append((value, headings))
        return original(value, headings)

    monkeypatch.setattr(text_splitter, "split_into_units", counted)
    app = create_app()
    try:
        with TestClient(app) as client:
            app.state.project_path = str(project)
            app.state.coder_id = coder_id
            assert client.get("/code").status_code == 200

            def action(path, sentence=0):
                response = client.post(path, data={
                    "code_id": code_id, "sentence_index": sentence, "current_index": 0,
                })
                assert response.status_code == 200

            def spans():
                return [(a["start_offset"], a["end_offset"]) for a in
                        get_annotations_for_source(conn, source_id, coder_id)]

            first = (expected[0]["start_offset"], expected[0]["end_offset"])
            merged = (expected[0]["start_offset"], expected[1]["end_offset"])
            action("/api/code/apply-sentence")
            assert spans() == [first]
            action("/api/code/apply-sentence", 1)
            assert spans() == [merged]
            action("/api/undo")
            assert spans() == [first]
            action("/api/redo")
            assert spans() == [merged]
            action("/api/code/delete-sentence", 1)
            assert spans() == []
            action("/api/undo")
            assert spans() == [merged]
            action("/api/code/apply-sentence")  # Toggle the merged code off.
            assert spans() == []
            assert len(calls) == 1
    finally:
        conn.close()


def test_sentence_actions_refresh_after_external_content_changes(tmp_path, monkeypatch):
    project = tmp_path / "changed.ace"
    conn = create_project(project, "Changed source")
    coder_id = list_coders(conn)[0]["id"]
    text = "First. Second. " * 100
    source_id = _add_source_no_commit(conn, "Long", text, "row")
    code_id = add_code(conn, "Theme", "#123456")
    _ensure_assignments_no_commit(conn, coder_id)
    conn.commit()
    calls = []
    original = text_splitter.split_into_units

    def counted(value, headings):
        calls.append((value, headings))
        return original(value, headings)

    monkeypatch.setattr(text_splitter, "split_into_units", counted)
    app = create_app()
    try:
        with TestClient(app) as client:
            app.state.project_path = str(project)
            app.state.coder_id = coder_id
            assert client.get("/code").status_code == 200
            changed = text.replace("First", "Other", 1)
            conn.execute("UPDATE source_content SET content_text = ? WHERE source_id = ?",
                         (changed, source_id))
            conn.commit()
            payload = {"code_id": code_id, "sentence_index": 0, "current_index": 0}
            assert client.post("/api/code/apply-sentence", data=payload).status_code == 200
            row = get_annotations_for_source(conn, source_id, coder_id)[0]
            assert changed[row["start_offset"]:row["end_offset"]] == "Other."
            assert client.post("/api/code/delete-sentence", data=payload).status_code == 200
            assert get_annotations_for_source(conn, source_id, coder_id) == []
            conn.execute(
                "UPDATE source_content SET section_headings_json = '[[0, 14]]' WHERE source_id = ?",
                (source_id,),
            )
            conn.commit()
            assert client.post("/api/code/apply-sentence", data=payload).status_code == 200
            row = get_annotations_for_source(conn, source_id, coder_id)[0]
            assert (row["start_offset"], row["end_offset"]) == (0, 14)
            assert len(calls) == 3  # Original, changed text, changed headings.
    finally:
        conn.close()

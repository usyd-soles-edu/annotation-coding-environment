"""Tests for sentence-based text rendering (no highlight markup)."""

import random
import re

import pytest

from ace.services.coding_render import render_sentence_text


def test_coded_states_match_overlap_reference_for_varied_ranges():
    rng = random.Random(342)
    for _ in range(100):
        units = [
            {"text": "é 🐍 < &", "type": rng.choice(["prose", "list", "heading"]),
             "start_offset": start, "end_offset": start + rng.randrange(1, 20)}
            for start in (rng.randrange(200) for _ in range(30))
        ]
        annotations = [
            {"start_offset": start, "end_offset": start + rng.randrange(1, 50)}
            for start in (rng.randrange(250) for _ in range(rng.randrange(50)))
        ]
        rendered = render_sentence_text(units, annotations, {})
        classes = re.findall(r'<span id="s-\d+" class="([^"]+)"', rendered)
        expected = [any(a["start_offset"] < u["end_offset"] and
                        a["end_offset"] > u["start_offset"] for a in annotations)
                    for u in units]
        assert ["ace-sentence--coded" in c.split() for c in classes] == expected
        assert rendered.count("é 🐍 &lt; &amp;") == len(units)


@pytest.mark.parametrize("size", [100, 400])
def test_render_reads_annotation_bounds_once_not_per_sentence(size):
    reads = 0

    class CountedAnnotation(dict):
        def __getitem__(self, key):
            nonlocal reads
            reads += 1
            return super().__getitem__(key)

    units = [{"text": "Text.", "type": "prose", "start_offset": i * 10,
              "end_offset": i * 10 + 5} for i in range(size)]
    # Annotations beyond these sentences force the old nested scan to visit
    # every annotation, rather than finding an early match.
    annotations = [CountedAnnotation(start_offset=(size + i) * 10,
                                     end_offset=(size + i) * 10 + 5)
                   for i in range(size)]
    assert "ace-sentence--coded" not in render_sentence_text(units, annotations, {})
    assert reads <= 4 * size


def test_empty_units():
    assert render_sentence_text([], [], {}) == ""


def test_single_uncoded_sentence():
    units = [{"text": "Hello world.", "type": "prose", "start_offset": 0, "end_offset": 12}]
    html = render_sentence_text(units, [], {})
    assert 'class="ace-sentence"' in html
    assert 'data-idx="0"' in html
    assert "Hello world." in html


def test_coded_sentence_has_coded_class():
    units = [{"text": "Hello.", "type": "prose", "start_offset": 0, "end_offset": 6}]
    annotations = [{"id": "a1", "code_id": "c1", "start_offset": 0, "end_offset": 6}]
    codes_by_id = {"c1": {"id": "c1", "name": "Greeting", "colour": "#e53935"}}
    html = render_sentence_text(units, annotations, codes_by_id)
    assert "ace-sentence--coded" in html
    assert "<mark" not in html


def test_uncoded_sentence_no_coded_class():
    units = [{"text": "Hello.", "type": "prose", "start_offset": 0, "end_offset": 6}]
    html = render_sentence_text(units, [], {})
    assert "ace-sentence--coded" not in html


def test_list_item_class():
    units = [{"text": "- Item one", "type": "list", "start_offset": 0, "end_offset": 10}]
    html = render_sentence_text(units, [], {})
    assert "ace-sentence--list" in html


def test_paragraph_break_between_types():
    units = [
        {"text": "Prose.", "type": "prose", "start_offset": 0, "end_offset": 6},
        {"text": "- List", "type": "list", "start_offset": 8, "end_offset": 14},
    ]
    html = render_sentence_text(units, [], {})
    assert "ace-para-break" in html


def test_paragraph_break_blank_line():
    units = [
        {"text": "First.", "type": "prose", "start_offset": 0, "end_offset": 6},
        {"text": "Second.", "type": "prose", "start_offset": 8, "end_offset": 15},
    ]
    html = render_sentence_text(units, [], {})
    assert "ace-para-break" in html


def test_no_paragraph_break_same_line():
    units = [
        {"text": "First.", "type": "prose", "start_offset": 0, "end_offset": 6},
        {"text": "Second.", "type": "prose", "start_offset": 7, "end_offset": 14},
    ]
    html = render_sentence_text(units, [], {})
    assert "ace-para-break" not in html


def test_sentence_id_attribute():
    units = [{"text": "Hello.", "type": "prose", "start_offset": 0, "end_offset": 6}]
    html = render_sentence_text(units, [], {})
    assert 'id="s-0"' in html


def test_html_escaping():
    units = [{"text": "A < B & C > D", "type": "prose", "start_offset": 0, "end_offset": 13}]
    html = render_sentence_text(units, [], {})
    assert "A &lt; B &amp; C &gt; D" in html


def test_data_start_end_attributes():
    units = [{"text": "Hello.", "type": "prose", "start_offset": 5, "end_offset": 11}]
    html = render_sentence_text(units, [], {})
    assert 'data-start="5"' in html
    assert 'data-end="11"' in html


def test_no_mark_elements_with_annotations():
    """Annotations produce ace-sentence--coded class but no <mark> elements."""
    units = [{"text": "Hello.", "type": "prose", "start_offset": 0, "end_offset": 6}]
    annotations = [
        {"id": "a1", "code_id": "c1", "start_offset": 0, "end_offset": 6},
        {"id": "a2", "code_id": "c2", "start_offset": 0, "end_offset": 6},
    ]
    codes_by_id = {
        "c1": {"id": "c1", "name": "Red", "colour": "#e53935"},
        "c2": {"id": "c2", "name": "Blue", "colour": "#1e88e5"},
    }
    html = render_sentence_text(units, annotations, codes_by_id)
    assert "ace-sentence--coded" in html
    assert "<mark" not in html
    assert "rgba(" not in html


def test_partial_annotation_no_mark():
    """Custom selection within a sentence: no <mark>, just ace-sentence--coded."""
    units = [{"text": "Hello world.", "type": "prose", "start_offset": 0, "end_offset": 12}]
    annotations = [{"id": "a1", "code_id": "c1", "start_offset": 6, "end_offset": 11}]
    codes_by_id = {"c1": {"id": "c1", "name": "Test", "colour": "#43a047"}}
    html = render_sentence_text(units, annotations, codes_by_id)
    assert "ace-sentence--coded" in html
    assert "<mark" not in html


def test_heading_keeps_sentence_contract_and_adds_heading_class():
    units = [
        {
            "text": "Q < 1?",
            "type": "heading",
            "start_offset": 4,
            "end_offset": 10,
        },
        {
            "text": "Answer.",
            "type": "prose",
            "start_offset": 11,
            "end_offset": 18,
        },
    ]
    annotations = [
        {"id": "a1", "code_id": "c1", "start_offset": 4, "end_offset": 10}
    ]

    rendered = render_sentence_text(units, annotations, {})

    assert (
        'id="s-0" class="ace-sentence ace-sentence--section-heading '
        'ace-sentence--coded" data-idx="0" data-start="4" data-end="10"'
        in rendered
    )
    assert "Q &lt; 1?" in rendered
    assert '<span class="ace-para-break"></span>' in rendered



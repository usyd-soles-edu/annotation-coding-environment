"""Annotation text rendering — shared by coding.py and coding_actions.py."""

import html
from bisect import bisect_left
from itertools import accumulate


def render_sentence_text(
    units: list[dict],
    annotations: list[dict],
    codes_by_id: dict,
) -> str:
    """Render source text as sentence spans (navigation only).

    Highlights are painted client-side via the SVG overlay (``_paintSvg`` in
    ``bridge.js``). This function only adds the ``ace-sentence--coded`` class
    when at least one annotation overlaps the sentence.
    """
    if not units:
        return ""

    bounds = sorted((a["start_offset"], a["end_offset"]) for a in annotations)
    starts = [start for start, _ in bounds]
    # The furthest end before a sentence's end detects any overlap, including
    # nested annotations, without scanning every annotation for each sentence.
    furthest_ends = list(accumulate((end for _, end in bounds), max))
    parts: list[str] = []

    for i, unit in enumerate(units):
        if _is_para_break(i, units):
            parts.append('<span class="ace-para-break"></span>')

        s = unit["start_offset"]
        e = unit["end_offset"]

        classes = ["ace-sentence"]
        if unit["type"] == "heading":
            classes.append("ace-sentence--section-heading")
        elif unit["type"] == "list":
            classes.append("ace-sentence--list")
        annotation_index = bisect_left(starts, e) - 1
        if annotation_index >= 0 and furthest_ends[annotation_index] > s:
            classes.append("ace-sentence--coded")

        cls = " ".join(classes)
        inner = html.escape(unit["text"])
        parts.append(
            f'<span id="s-{i}" class="{cls}" data-idx="{i}" '
            f'data-start="{s}" data-end="{e}">{inner}</span> '
        )

    return "".join(parts)


def _is_para_break(idx: int, units: list[dict]) -> bool:
    """Check if there should be a paragraph break before unit at idx."""
    if idx == 0:
        return False
    prev = units[idx - 1]
    curr = units[idx]
    if prev["type"] != curr["type"]:
        return True
    if curr["start_offset"] - prev["end_offset"] > 1:
        return True
    return False



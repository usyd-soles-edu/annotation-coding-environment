"""Tests for agreement_verdict module."""

import pytest
from types import SimpleNamespace
from jinja2 import Environment, FileSystemLoader, select_autoescape

from ace.routes.api_support import _render_agreement_results
from ace.services.agreement_types import AgreementDataset, AgreementResult, CodeMetrics, CoderInfo, MatchedCode
from ace.services.agreement_verdict import (
    CodeVerdict,
    OverallVerdict,
    VerdictCodeList,
    classify_code,
    classify_overall,
)


def _make_metrics(
    ac1: float | None = 0.85,
    alpha: float | None = 0.80,
    agree: float = 0.90,
    n_positions: int = 200,
    n_sources: int = 5,
    cohens_kappa: float | None = 0.80,
    congers_kappa: float | None = 0.80,
    brennan_prediger: float | None = 0.80,
) -> CodeMetrics:
    return CodeMetrics(
        percent_agreement=agree,
        n_positions=n_positions,
        n_sources=n_sources,
        cohens_kappa=cohens_kappa,
        krippendorffs_alpha=alpha,
        fleiss_kappa=None,
        congers_kappa=congers_kappa,
        gwets_ac1=ac1,
        brennan_prediger=brennan_prediger,
    )


def _make_result(
    overall_ac1: float | None,
    per_code_ac1s: dict[str, float | None],
) -> tuple[AgreementResult, dict[str, CodeVerdict]]:
    """Build a minimal AgreementResult and classify per-code verdicts."""
    per_code: dict[str, CodeMetrics] = {}
    for name, ac1 in per_code_ac1s.items():
        per_code[name] = _make_metrics(ac1=ac1)

    overall = _make_metrics(ac1=overall_ac1)

    result = AgreementResult(
        overall=overall,
        per_code=per_code,
        per_source={},
        pairwise={},
        n_coders=2,
        n_sources=5,
        n_codes=len(per_code),
    )
    code_verdicts = {name: classify_code(m) for name, m in per_code.items()}
    return result, code_verdicts


def _code_lists(verdict: OverallVerdict) -> list[VerdictCodeList]:
    return [part for part in verdict.paragraphs if isinstance(part, VerdictCodeList)]


# --- classify_code tests ---


def test_reliable_code():
    m = _make_metrics(ac1=0.91)
    v = classify_code(m)
    assert v.status == "reliable"
    assert v.colour == "green"
    assert v.paradox is False


def test_tentative_code():
    m = _make_metrics(ac1=0.72)
    v = classify_code(m)
    assert v.status == "tentative"
    assert v.colour == "amber"


def test_unreliable_code():
    m = _make_metrics(ac1=0.41)
    v = classify_code(m)
    assert v.status == "unreliable"
    assert v.colour == "red"


def test_insufficient_data():
    m = _make_metrics(ac1=0.90, n_positions=30)
    v = classify_code(m)
    assert v.status == "insufficient"
    assert v.colour == "grey"
    assert "30 coded positions" in v.guidance
    assert "50" in v.guidance


def test_pairwise_insufficient_data_names_position_threshold():
    m = _make_metrics(ac1=0.90, n_positions=12)
    v = classify_code(m, pairwise=True)
    assert v.status == "insufficient"
    assert "12 coded positions" in v.guidance
    assert "50" in v.guidance


def test_paradox_detected():
    # AC1 >= 0.70, alpha < 0.60, agree >= 0.85 → paradox
    m = _make_metrics(ac1=0.88, alpha=0.41, agree=0.93)
    v = classify_code(m)
    assert v.paradox is True
    assert v.status == "reliable"
    assert "artefact" in v.guidance


def test_no_paradox_when_ac1_low():
    # AC1 < 0.70 → paradox condition not met even with high agree and low alpha
    m = _make_metrics(ac1=0.55, alpha=0.30, agree=0.86)
    v = classify_code(m)
    assert v.paradox is False


def test_ac1_none_falls_to_insufficient():
    m = _make_metrics(ac1=None)
    v = classify_code(m)
    assert v.status == "insufficient"
    assert v.colour == "grey"


# --- classify_overall tests ---


def test_overall_green_all_reliable():
    result, verdicts = _make_result(0.88, {"Code A": 0.85, "Code B": 0.90})
    ov = classify_overall(result, verdicts)
    assert ov.colour == "green"
    assert "strong" in ov.paragraphs[0].lower()


def test_overall_green_with_amber():
    result, verdicts = _make_result(0.82, {"Code A": 0.85, "Code B": 0.70})
    ov = classify_overall(result, verdicts)
    assert ov.colour == "green"
    assert _code_lists(ov) == [
        VerdictCodeList(names=["Code B"], colour="amber", indices=[], use_indices=False)
    ]


def test_overall_green_with_red_names_red_code():
    result, verdicts = _make_result(0.82, {"Code A": 0.85, "Code B": 0.40})
    ov = classify_overall(result, verdicts)
    assert ov.colour == "green"
    assert _code_lists(ov) == [
        VerdictCodeList(names=["Code B"], colour="red", indices=[], use_indices=False)
    ]
    assert any("red" in p.lower() for p in ov.paragraphs if isinstance(p, str))


def test_overall_many_problem_codes_use_table_indices():
    names = [f"Code {i}" for i in range(1, 8)]
    result, verdicts = _make_result(
        0.82,
        {name: 0.70 for name in names},
    )
    ov = classify_overall(
        result,
        verdicts,
        code_index={name: index for index, name in enumerate(names, start=1)},
    )
    assert _code_lists(ov) == [
        VerdictCodeList(
            names=names,
            colour="amber",
            indices=[1, 2, 3, 4, 5, 6, 7],
            use_indices=True,
        )
    ]


def test_overall_code_names_are_structured_not_html():
    raw_name = '<script>alert("x")</script>'
    result, verdicts = _make_result(0.65, {"Code A": 0.85, raw_name: 0.40})
    ov = classify_overall(result, verdicts)
    assert _code_lists(ov) == [
        VerdictCodeList(names=[raw_name], colour="red", indices=[], use_indices=False)
    ]
    assert not any("<script" in p for p in ov.paragraphs if isinstance(p, str))


def test_template_escapes_verdict_code_names():
    raw_name = '<script>alert("x")</script>'
    result, verdicts = _make_result(0.65, {"Code A": 0.85, raw_name: 0.40})
    verdict = classify_overall(result, verdicts)
    env = Environment(
        loader=FileSystemLoader("src/ace/templates"),
        autoescape=select_autoescape(["html"]),
    )
    template = env.get_template("agreement_results.html")

    html = template.render(
        n_coders=2,
        n_sources=1,
        total_sources=1,
        n_codes=1,
        total_codes=1,
        warnings=[],
        verdict=verdict,
        code_groups=[],
        overall=result.overall,
        overall_verdict=classify_code(result.overall),
        pairwise_sorted=[],
        kappa_header="Cohen \u03ba",
        fmt=lambda val, decimals=2, is_pct=False: "\u2013" if val is None else f"{val:.2f}",
        table_per_code=1,
        table_pairwise=None,
        table_full=2,
    )

    assert raw_name not in html
    assert "&lt;script&gt;" in html
    assert ("&quot;x&quot;" in html) or ("&#34;x&#34;" in html)


def test_overall_amber_no_reds():
    result, verdicts = _make_result(0.65, {"Code A": 0.85, "Code B": 0.70})
    ov = classify_overall(result, verdicts)
    assert ov.colour == "amber"
    assert not any(
        "red" in p.lower() and "flagged" in p.lower()
        for p in ov.paragraphs
        if isinstance(p, str)
    )


def test_overall_amber_with_reds():
    result, verdicts = _make_result(0.65, {"Code A": 0.85, "Code B": 0.70, "Code C": 0.40})
    ov = classify_overall(result, verdicts)
    assert ov.colour == "amber"
    assert _code_lists(ov) == [
        VerdictCodeList(names=["Code C"], colour="red", indices=[], use_indices=False)
    ]


def test_overall_red():
    result, verdicts = _make_result(0.40, {"Code A": 0.38, "Code B": 0.42})
    ov = classify_overall(result, verdicts)
    assert ov.colour == "red"
    assert any("revision" in p.lower() or "revise" in p.lower() for p in ov.paragraphs)


def test_overall_grey():
    result, verdicts = _make_result(None, {"Code A": 0.85})
    ov = classify_overall(result, verdicts)
    assert ov.colour == "grey"


def test_overall_card_uses_same_minimum_data_rule_as_overall_row():
    result, verdicts = _make_result(0.90, {"Code A": 0.90})
    result.overall.n_positions = 30

    assert classify_overall(result, verdicts).colour == "grey"
    assert classify_code(result.overall).colour == "grey"


def test_results_explain_ac1_and_flag_pair_below_pooled_status():
    result = AgreementResult(
        overall=_make_metrics(ac1=0.86),
        per_code={"Code A": _make_metrics(ac1=0.86)},
        per_source={},
        pairwise={
            ("a", "b"): _make_metrics(ac1=0.90),
            ("a", "c"): _make_metrics(ac1=0.42),
            ("b", "c"): _make_metrics(ac1=0.87),
        },
        n_coders=3,
        n_sources=1,
        n_codes=1,
    )
    dataset = AgreementDataset(
        sources=[],
        coders=[
            CoderInfo("a", "Alice", "a.ace"),
            CoderInfo("b", "Bob", "b.ace"),
            CoderInfo("c", '<script>alert("x")</script>', "c.ace"),
        ],
        codes=[MatchedCode("Code A")],
        annotations=[],
        warnings=[],
    )
    loader = SimpleNamespace(
        _match_sources=lambda: ([], []),
        _total_source_identities=lambda matches: 1,
        _file_data=[{"codes": {1: {"name": "Code A"}}}],
    )
    env = Environment(
        loader=FileSystemLoader("src/ace/templates"),
        autoescape=select_autoescape(["html"]),
    )

    html = _render_agreement_results(result, dataset, loader, env)

    assert "1 of 3 coder pairs has" in html
    assert "Alice ↔" in html
    assert "(unreliable)" in html
    assert '<a href="#ace-pairwise-comparison">' in html
    assert "How status is set:" in html
    assert "reliable at 0.80 or above" in html
    assert "Status uses AC1" in html
    assert "Each row pools all codes for one coder pair" in html
    assert '<script>alert("x")</script>' not in html
    assert "&lt;script&gt;" in html

    result.pairwise[("a", "c")] = _make_metrics(ac1=0.86)
    html_with_reliable_pairs = _render_agreement_results(result, dataset, loader, env)
    assert "Pairwise check:" not in html_with_reliable_pairs


def test_overall_table_row_matches_no_assessed_codes_guard():
    """Two 30-char codes pool to 60, but neither code is individually assessable."""
    from ace.services.agreement_computer import compute_agreement
    from ace.services.agreement_types import MatchedAnnotation, MatchedSource

    dataset = AgreementDataset(
        sources=[MatchedSource("s1", "S1", "x" * 100)],
        coders=[CoderInfo("a", "Alice", "a.ace"), CoderInfo("b", "Bob", "b.ace")],
        codes=[MatchedCode("A", {"a", "b"}), MatchedCode("B", {"a", "b"})],
        annotations=[
            MatchedAnnotation("s1", "a", "A", 0, 30),
            MatchedAnnotation("s1", "b", "A", 0, 30),
            MatchedAnnotation("s1", "a", "B", 30, 60),
            MatchedAnnotation("s1", "b", "B", 30, 60),
        ],
        warnings=[],
    )
    result = compute_agreement(dataset)
    assert result.overall.n_coded_positions == 60
    loader = SimpleNamespace(
        _match_sources=lambda: ([], []),
        _total_source_identities=lambda matches: 1,
        _file_data=[{"codes": {1: {"name": "A"}, 2: {"name": "B"}}}],
    )
    env = Environment(
        loader=FileSystemLoader("src/ace/templates"),
        autoescape=select_autoescape(["html"]),
    )
    html = _render_agreement_results(result, dataset, loader, env)
    assert "Not enough data" in html
    assert "Pooling across codes cannot substitute for coded evidence" in html
    assert "ace-status-green" not in html
    overall_slice = html.split("Overall (pooled)", 1)[1].split("</tr>", 1)[0]
    assert "ace-status-grey" in overall_slice
    assert "Insufficient" in overall_slice


def test_unused_and_rare_codes_do_not_receive_reliable_verdict():
    from ace.services.agreement_computer import compute_agreement
    from ace.services.agreement_types import MatchedAnnotation, MatchedSource

    dataset = AgreementDataset(
        sources=[MatchedSource("s1", "S1", "x" * 100)],
        coders=[CoderInfo("a", "Alice", "a.ace"), CoderInfo("b", "Bob", "b.ace")],
        codes=[
            MatchedCode("Used", {"a", "b"}),
            MatchedCode("Rare", {"a", "b"}),
            MatchedCode("Unused", {"a", "b"}),
        ],
        annotations=[
            MatchedAnnotation("s1", "a", "Used", 0, 100),
            MatchedAnnotation("s1", "b", "Used", 0, 100),
            MatchedAnnotation("s1", "a", "Rare", 0, 1),
            MatchedAnnotation("s1", "b", "Rare", 0, 1),
        ],
        warnings=[],
    )
    result = compute_agreement(dataset)
    verdicts = {name: classify_code(m) for name, m in result.per_code.items()}

    assert verdicts["Used"].status == "reliable"
    assert verdicts["Rare"].status == "insufficient"
    assert verdicts["Rare"].colour == "grey"
    assert "1 coded positions (out of 100 compared positions)" in verdicts["Rare"].guidance
    assert verdicts["Unused"].status == "not used"
    assert verdicts["Unused"].colour == "grey"
    assert "shared absence only" in verdicts["Unused"].guidance
    assert "0 of 100 positions coded" in verdicts["Unused"].metadata_line

    overall = classify_overall(result, verdicts)
    assert overall.colour == "green"
    text = " ".join(p for p in overall.paragraphs if isinstance(p, str))
    assert "1 assessed code" in text
    assert "1 not used, 1 insufficient" in text
    assert "across all codes" not in text


def test_overall_refuses_strong_agreement_when_every_code_is_insufficient():
    from ace.services.agreement_computer import compute_agreement
    from ace.services.agreement_types import MatchedAnnotation, MatchedSource

    code_names = [f"C{i}" for i in range(100)]
    dataset = AgreementDataset(
        sources=[MatchedSource("s1", "S1", "x" * 100)],
        coders=[CoderInfo("a", "Alice", "a.ace"), CoderInfo("b", "Bob", "b.ace")],
        codes=[MatchedCode(name, {"a", "b"}) for name in code_names],
        annotations=[
            MatchedAnnotation("s1", "a", "C0", 0, 1),
            MatchedAnnotation("s1", "b", "C0", 0, 1),
        ],
        warnings=[],
    )
    result = compute_agreement(dataset)
    verdicts = {name: classify_code(m) for name, m in result.per_code.items()}

    assert result.overall.n_positions == 100
    assert result.overall.n_coded_positions == 1
    assert all(v.colour == "grey" for v in verdicts.values())
    assert classify_code(result.overall).status == "insufficient"
    overall = classify_overall(result, verdicts)
    assert overall.colour == "grey"
    assert overall.title == "Not enough data"


def test_pairwise_uses_coded_position_minimum():
    metrics = _make_metrics(ac1=1.0, n_positions=100)
    metrics.n_coded_positions = 1
    verdict = classify_code(metrics, pairwise=True)
    assert verdict.status == "insufficient"
    assert verdict.colour == "grey"


def test_overall_amber_without_amber_or_red_codes_omits_empty_list():
    result = AgreementResult(
        overall=_make_metrics(ac1=0.70, n_positions=120),
        per_code={"A": _make_metrics(ac1=0.90, n_positions=60)},
        per_source={},
        pairwise={},
        n_coders=2,
        n_sources=1,
        n_codes=1,
    )
    verdicts = {"A": classify_code(result.per_code["A"])}
    overall = classify_overall(result, verdicts)
    assert overall.colour == "amber"
    assert _code_lists(overall) == []

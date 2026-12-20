"""Verdict logic for agreement results.

Classifies per-code metrics into status/colour/guidance using Gwet's AC1
as the primary metric. Detects the prevalence paradox (Feinstein & Cicchetti, 1990).
"""

from __future__ import annotations

from dataclasses import dataclass

from ace.services.agreement_types import AgreementResult, CodeMetrics

_MIN_POSITIONS = 50

# AC1 thresholds
_RELIABLE = 0.80
_TENTATIVE = 0.60

# Paradox detection thresholds
_PARADOX_AGREE = 0.85
_PARADOX_ALPHA = 0.60
_PARADOX_AC1 = 0.70

_CODE_COLOURS = {
    "reliable": "green",
    "tentative": "amber",
    "unreliable": "red",
    "insufficient": "grey",
    "not used": "grey",
}


@dataclass
class CodeVerdict:
    status: str  # "reliable", "tentative", "unreliable", "insufficient", "not used"
    colour: str  # "green", "amber", "red", "grey"
    paradox: bool
    guidance: str
    metadata_line: str  # remaining metrics as compact string


@dataclass
class VerdictCodeList:
    names: list[str]
    colour: str  # "amber" or "red"
    indices: list[int]
    use_indices: bool


@dataclass
class OverallVerdict:
    colour: str  # "green", "amber", "red", "grey"
    title: str
    paragraphs: list[str | VerdictCodeList]


def _fmt(val: float | None) -> str:
    """Format a float as '0.41' or an en-dash if None."""
    if val is None:
        return "\u2013"
    return f"{val:.2f}"


def _pct(val: float) -> str:
    """Format a float as a percentage string like '93%'."""
    return f"{round(val * 100)}%"


def _meta_line(m: CodeMetrics, paradox: bool = False, pairwise: bool = False) -> str:
    """Compact metadata line with key metrics."""
    kappa_val = m.cohens_kappa if m.cohens_kappa is not None else m.fleiss_kappa
    parts = [
        f"Kappa {_fmt(kappa_val)}",
        f"Conger {_fmt(m.congers_kappa)}",
        f"B-P {_fmt(m.brennan_prediger)}",
    ]
    if m.n_coded_positions is not None:
        parts.append(f"{m.n_coded_positions} of {m.n_positions} positions coded")
    if not pairwise:
        parts.append(f"{m.n_sources} sources")
    return " \u00b7 ".join(parts)


def _is_paradox(m: CodeMetrics) -> bool:
    """True when the prevalence paradox is detected.

    Requires all three conditions:
    - percent_agreement >= 0.85
    - krippendorffs_alpha < 0.60
    - gwets_ac1 >= 0.70
    Returns False if any metric needed for the check is None.
    """
    if m.krippendorffs_alpha is None or m.gwets_ac1 is None:
        return False
    return (
        m.percent_agreement >= _PARADOX_AGREE
        and m.krippendorffs_alpha < _PARADOX_ALPHA
        and m.gwets_ac1 >= _PARADOX_AC1
    )


def _status_for_metrics(m: CodeMetrics) -> str:
    if m.n_coded_positions == 0:
        return "not used"
    evidence = m.n_coded_positions if m.n_coded_positions is not None else m.n_positions
    if evidence < _MIN_POSITIONS or m.gwets_ac1 is None:
        return "insufficient"
    if m.gwets_ac1 >= _RELIABLE:
        return "reliable"
    if m.gwets_ac1 >= _TENTATIVE:
        return "tentative"
    return "unreliable"


def _paradox_guidance(m: CodeMetrics, *, pairwise: bool) -> str:
    paradox_intro = (
        "This is a known statistical phenomenon called the prevalence "
        "paradox (Feinstein & Cicchetti, 1990), where alpha and kappa "
        "underestimate agreement when a code is applied to only a small "
        "fraction of the text. "
    )
    evidence = (
        f"AC1 ({_fmt(m.gwets_ac1)}) and % Agreement ({_pct(m.percent_agreement)}) "
        "both indicate strong agreement."
    )
    if pairwise:
        return f"Alpha looks low, but this is a statistical artefact. {paradox_intro}{evidence}"
    return (
        "Alpha looks low for this code, but this is a statistical artefact. "
        f"{paradox_intro}{evidence} No action needed \u2014 focus revision efforts "
        "on other codes."
    )


def _guidance_for_code(
    status: str,
    m: CodeMetrics,
    *,
    paradox: bool,
    pairwise: bool,
) -> str:
    if status == "not used":
        if pairwise:
            return (
                "This coder pair did not apply any code in the compared sources. "
                "Agreement reflects shared absence only and does not validate "
                "coding consistency."
            )
        return (
            "No coder applied this code in the compared sources. Agreement "
            "reflects shared absence only and does not validate the code "
            "definition."
        )
    if status == "insufficient":
        subject = "This coder pair" if pairwise else "This code"
        if m.n_coded_positions is not None:
            return (
                f"{subject} has {m.n_coded_positions} coded positions (out of "
                f"{m.n_positions} compared positions); ACE needs at least "
                f"{_MIN_POSITIONS} coded positions before the agreement verdict "
                "is meaningful."
            )
        return (
            f"{subject} has {m.n_positions} coded positions; ACE needs at least "
            f"{_MIN_POSITIONS} before the agreement verdict is meaningful."
        )
    if status == "reliable":
        if paradox:
            return _paradox_guidance(m, pairwise=pairwise)
        return (
            "This pair agrees strongly across all codes."
            if pairwise
            else "Agreement is strong. This code can be used with confidence."
        )
    if status == "tentative":
        return (
            "This pair shows moderate agreement. A calibration session between "
            "these two coders may help align their interpretations."
            if pairwise
            else "Agreement is moderate but not yet strong. Discuss borderline cases with "
            "your team \u2014 the code definition may need tighter boundaries."
        )
    return (
        "This pair disagrees substantially. Review specific examples where "
        "they diverged and discuss the differences."
        if pairwise
        else "Coders disagree on when to apply this code. Review the code definition "
        "with your team, discuss concrete examples, and re-code a sample."
    )


def classify_code(m: CodeMetrics, *, pairwise: bool = False) -> CodeVerdict:
    """Classify metrics into a verdict.

    When *pairwise* is True, guidance text refers to the coder pair
    rather than a code definition.
    """
    status = _status_for_metrics(m)
    colour = _CODE_COLOURS[status]
    paradox = status == "reliable" and _is_paradox(m)
    guidance = _guidance_for_code(
        status,
        m,
        paradox=paradox,
        pairwise=pairwise,
    )

    return CodeVerdict(
        status=status,
        colour=colour,
        paradox=paradox,
        guidance=guidance,
        metadata_line=_meta_line(m, paradox=paradox, pairwise=pairwise),
    )


_MAX_INLINE_CODES = 6


def _code_list(
    names: list[str],
    colour: str,
    code_index: dict[str, int],
) -> VerdictCodeList:
    indices: list[int] = []
    if len(names) > _MAX_INLINE_CODES:
        indices = sorted(code_index[n] for n in names if n in code_index)
    return VerdictCodeList(
        names=names,
        colour=colour,
        indices=indices,
        use_indices=bool(indices),
    )


def _card_colour_for_ac1(ac1: float) -> str:
    if ac1 >= _RELIABLE:
        return "green"
    if ac1 >= _TENTATIVE:
        return "amber"
    return "red"


def _verdict(
    colour: str,
    title: str,
    *paragraphs: str | VerdictCodeList,
) -> OverallVerdict:
    return OverallVerdict(colour=colour, title=title, paragraphs=list(paragraphs))


def _names_with_colour(
    code_verdicts: dict[str, CodeVerdict],
    colour: str,
) -> list[str]:
    return [name for name, verdict in code_verdicts.items() if verdict.colour == colour]


def _unassessed_summary(n_unused: int, n_insufficient: int) -> str:
    parts: list[str] = []
    if n_unused:
        parts.append(f"{n_unused} not used")
    if n_insufficient:
        parts.append(f"{n_insufficient} insufficient")
    return ", ".join(parts)


def _unassessed_paragraph(n_unused: int, n_insufficient: int) -> str | None:
    total = n_unused + n_insufficient
    if total == 0:
        return None
    word = "code" if total == 1 else "codes"
    verb = "has" if total == 1 else "have"
    return (
        f"{total} {word} {verb} too little coded data to assess "
        f"({_unassessed_summary(n_unused, n_insufficient)})."
    )


def classify_overall(
    result: AgreementResult,
    code_verdicts: dict[str, CodeVerdict],
    code_index: dict[str, int] | None = None,
) -> OverallVerdict:
    """Classify the overall agreement result into a verdict card.

    *code_index* maps code name → row number in the per-code table (1-based).
    Used when there are many problematic codes to reference by index.
    """
    if code_index is None:
        code_index = {}

    overall_ac1 = result.overall.gwets_ac1
    overall_evidence = (
        result.overall.n_coded_positions
        if result.overall.n_coded_positions is not None
        else result.overall.n_positions
    )
    n_unused = sum(1 for v in code_verdicts.values() if v.status == "not used")
    n_insufficient = sum(1 for v in code_verdicts.values() if v.status == "insufficient")
    unassessed_count = n_unused + n_insufficient
    assessed_count = len(code_verdicts) - unassessed_count

    # Apply the same minimum-data rule as the overall table row and each code.
    if (
        overall_ac1 is None
        or overall_evidence < _MIN_POSITIONS
        or (code_verdicts and assessed_count == 0)
    ):
        if overall_evidence == 0:
            return _verdict(
                "grey",
                "Not enough data",
                "No coder applied any code in the compared sources. Agreement "
                "reflects shared absence only and does not validate the codebook.",
            )
        if code_verdicts and assessed_count == 0:
            return _verdict(
                "grey",
                "Not enough data",
                f"None of the {len(code_verdicts)} codes has enough coded data "
                f"for an individual verdict ({_unassessed_summary(n_unused, n_insufficient)}). "
                "Pooling across codes cannot substitute for coded evidence — "
                "annotate more shared sources, then try again.",
            )
        return _verdict(
            "grey",
            "Not enough data",
            "There is not enough coded data to assess agreement. Ensure both coders "
            "have annotated at least two shared sources with the same codebook, "
            "then try again.",
        )

    card_colour = _card_colour_for_ac1(overall_ac1)
    amber_names = _names_with_colour(code_verdicts, "amber")
    red_names = _names_with_colour(code_verdicts, "red")
    unassessed_note = _unassessed_paragraph(n_unused, n_insufficient)
    extra = (unassessed_note,) if unassessed_note else ()

    if card_colour == "green":
        if not amber_names and not red_names:
            if unassessed_count > 0:
                code_word = "code" if assessed_count == 1 else "codes"
                return _verdict(
                    "green",
                    "Strong agreement",
                    f"Agreement is strong across the {assessed_count} assessed {code_word}.",
                    *extra,
                )
            return _verdict(
                "green",
                "Strong agreement",
                "Agreement is strong across all codes. Your codebook is working "
                "well and you can divide the remaining coding work between coders.",
            )
        if red_names:
            code_list = _code_list(red_names, "red", code_index)
            return _verdict(
                "green",
                "Strong agreement",
                "Agreement is strong overall, but the following codes are flagged "
                "in red. Review them before using their coded data in analysis.",
                code_list,
                *extra,
            )
        code_list = _code_list(amber_names, "amber", code_index)
        return _verdict(
            "green",
            "Strong agreement",
            "Agreement is strong overall. Most codes show strong agreement, "
            "but the following fall in the tentative range. Review their "
            "definitions and boundary cases with your team.",
            code_list,
            *extra,
        )

    if card_colour == "amber":
        if not red_names:
            if not amber_names:
                return _verdict(
                    "amber",
                    "Tentative agreement",
                    "Overall agreement is moderate. Review definitions and "
                    "boundary cases with your team before dividing the remaining work.",
                    *extra,
                )
            code_list = _code_list(amber_names, "amber", code_index)
            return _verdict(
                "amber",
                "Tentative agreement",
                "Most codes show strong agreement, but some fall in the tentative "
                "range. Review the definitions and boundary cases for the following "
                "with your team before dividing the remaining work.",
                code_list,
                *extra,
            )
        code_list = _code_list(red_names, "red", code_index)
        return _verdict(
            "amber",
            "Tentative agreement",
            "Overall agreement is moderate. Codes in the tentative range can "
            "support preliminary findings, but those flagged in red should be "
            "revised before their data are used in analysis. Focus your next "
            "calibration session on:",
            code_list,
            *extra,
        )

    # card_colour == "red"
    return _verdict(
        "red",
        "Low agreement",
        "Agreement is low across most codes. The codebook needs revision before "
        "the data can be used for analysis.",
        "We recommend: (1) meet to discuss where and why you disagreed on specific "
        "examples, (2) revise definitions based on that discussion, "
        "(3) independently code 2\u20133 shared sources, then re-run this check.",
        *extra,
    )

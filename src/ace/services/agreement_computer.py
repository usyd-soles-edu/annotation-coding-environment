"""Computes inter-coder agreement metrics from an AgreementDataset.

Pure Python — no numpy, scipy, or pandas required.
"""

import math
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence

from ace.services.agreement_types import (
    AgreementDataset,
    AgreementResult,
    CodeMetrics,
)


def _build_sparse_counts(
    dataset: AgreementDataset,
    coder_ids: Sequence[str],
    code_names: Sequence[str],
    progress_callback=None,
    *,
    cancel_check=None,
) -> tuple[dict[str, Counter[int]], dict[str, Counter[int]], dict[str, set[str]]]:
    """Build per-code/per-source bitmask counts and per-code source sets."""
    coder_bit = {cid: bit for bit, cid in enumerate(coder_ids)}
    code_index = {name: i for i, name in enumerate(code_names)}
    source_by_key = {s.source_key: s for s in dataset.sources}

    code_source_sets: dict[str, set[str]] = {name: set() for name in code_names}

    annotations_by_source: dict[str, list] = defaultdict(list)
    for ann_i, ann in enumerate(dataset.annotations):
        if cancel_check and ann_i % 1024 == 0:
            cancel_check()
        if ann.source_key not in source_by_key:
            continue
        if ann.coder_id not in coder_bit:
            continue
        if ann.code_name not in code_index:
            continue
        annotations_by_source[ann.source_key].append(ann)

    per_code_counts: dict[str, Counter[int]] = {name: Counter() for name in code_names}
    per_source_counts: dict[str, Counter[int]] = {}
    # Keep the original first-position order of masks. Floating-point metric
    # reductions must retain that order, including the all-absent mask.
    code_first: dict[str, dict[int, int]] = {name: {} for name in code_names}
    code_ends: dict[str, int] = {}

    total_coded_width = 0
    n_sources = len(dataset.sources)
    for src_i, source in enumerate(dataset.sources, start=1):
        if progress_callback:
            progress_callback(src_i, f"Computing agreement · {src_i} of {n_sources} sources")
        text_len = source.content_length if source.content_length is not None else len(source.content_text)
        if text_len == 0:
            continue

        events: dict[int, list[tuple[int, int, int]]] = defaultdict(list)
        for ann_i, ann in enumerate(annotations_by_source.get(source.source_key, [])):
            if cancel_check and ann_i % 1024 == 0:
                cancel_check()
            start = max(0, min(ann.start_offset, text_len))
            end = max(0, min(ann.end_offset, text_len))
            if end <= start:
                continue
            code_source_sets[ann.code_name].add(source.source_key)
            events[start].append((1, code_index[ann.code_name], coder_bit[ann.coder_id]))
            events[end].append((-1, code_index[ann.code_name], coder_bit[ann.coder_id]))

        if not events:
            continue

        # Only changed, present code/coder masks need work at an endpoint.
        # Absent-code counts are derived from the union of coded positions.
        active: dict[tuple[int, int], int] = {}
        current_masks: dict[int, int] = {}
        # Positions within the concatenated coded regions, excluding gaps.
        mask_starts: dict[int, int] = {}
        coded_width = 0
        per_source = per_source_counts.setdefault(source.source_key, Counter())
        source_first: dict[int, tuple[int, int]] = {}
        source_ends: dict[int, int] = {}

        prev_pos: int | None = None
        for event_i, pos in enumerate(sorted(events)):
            if cancel_check and event_i % 1024 == 0:
                cancel_check()
            if prev_pos is not None and current_masks:
                coded_width += pos - prev_pos

            for change_i, (delta, code_idx, bit) in enumerate(events[pos]):
                if cancel_check and change_i and change_i % 1024 == 0:
                    cancel_check()
                key = (code_idx, bit)
                before = active.get(key, 0)
                after = before + delta
                if after:
                    active[key] = after
                else:
                    del active[key]
                old_mask = current_masks.get(code_idx, 0)
                new_mask = old_mask
                if before == 0 and after > 0:
                    new_mask |= 1 << bit
                elif before > 0 and after == 0:
                    new_mask &= ~(1 << bit)
                if new_mask == old_mask:
                    continue

                if old_mask:
                    start = mask_starts[code_idx]
                    width = coded_width - start
                    if width:
                        name = code_names[code_idx]
                        global_start = total_coded_width + start
                        prior_end = code_ends.get(name, 0)
                        if global_start > prior_end:
                            code_first[name].setdefault(0, prior_end)
                        code_first[name].setdefault(old_mask, global_start)
                        code_ends[name] = total_coded_width + coded_width
                        per_code_counts[name][old_mask] += width
                        per_source[old_mask] += width
                        first = (start, code_idx)
                        source_first[old_mask] = min(source_first.get(old_mask, first), first)
                        prior_end = source_ends.get(code_idx, 0)
                        if start > prior_end:
                            gap = (prior_end, code_idx)
                            source_first[0] = min(source_first.get(0, gap), gap)
                        source_ends[code_idx] = coded_width
                if new_mask:
                    current_masks[code_idx] = new_mask
                    mask_starts[code_idx] = coded_width
                else:
                    del current_masks[code_idx]
                    del mask_starts[code_idx]

            prev_pos = pos

        total_coded_width += coded_width
        absent_width = coded_width * len(code_names) - sum(per_source.values())
        if absent_width:
            per_source[0] = absent_width
            for code_idx, end in source_ends.items():
                if end < coded_width:
                    gap = (end, code_idx)
                    source_first[0] = min(source_first.get(0, gap), gap)
            if len(source_ends) < len(code_names):
                missing = next(i for i in range(len(code_names)) if i not in source_ends)
                gap = (0, missing)
                source_first[0] = min(source_first.get(0, gap), gap)
        per_source_counts[source.source_key] = Counter({
            mask: per_source[mask] for mask in sorted(per_source, key=source_first.__getitem__)
        })

    for name, counts in per_code_counts.items():
        if cancel_check:
            cancel_check()
        absent_width = total_coded_width - sum(counts.values())
        if absent_width:
            counts[0] = absent_width
            code_first[name].setdefault(0, code_ends.get(name, 0))
        per_code_counts[name] = Counter({
            mask: counts[mask] for mask in sorted(counts, key=code_first[name].__getitem__)
        })

    return per_code_counts, per_source_counts, code_source_sets


def compute_agreement(
    dataset: AgreementDataset,
    progress_callback=None,
    *,
    cancel_check=None,
) -> AgreementResult:
    """Compute all agreement metrics from a matched dataset.

    ``progress_callback`` is an optional ``Callable[[done, stage], None]``
    invoked during the expensive per-source counting loop. It is pure
    synchronous code and must not block on I/O. ``cancel_check`` may raise
    to stop work between bounded counting chunks and metric calculations.
    """
    if cancel_check:
        cancel_check()
    if not dataset.annotations or not dataset.sources or not dataset.codes:
        empty = CodeMetrics(percent_agreement=0.0, n_positions=0)
        return AgreementResult(
            overall=empty,
            per_code={},
            per_source={},
            pairwise={},
            n_coders=len(dataset.coders),
            n_sources=0,
            n_codes=0,
        )

    coder_ids = [c.id for c in dataset.coders]
    code_names = [c.name for c in dataset.codes]

    if progress_callback:
        progress_callback(0, "Counting annotation overlaps")

    per_code_counts, per_source_counts, code_source_sets = _build_sparse_counts(
        dataset,
        coder_ids,
        code_names,
        progress_callback=progress_callback,
        cancel_check=cancel_check,
    )

    # Compute per-code metrics
    per_code_results: dict[str, CodeMetrics] = {}
    for cn in code_names:
        if cancel_check:
            cancel_check()
        metrics = _compute_metrics_from_counts(per_code_counts[cn], coder_ids)
        metrics.n_sources = len(code_source_sets[cn])
        per_code_results[cn] = metrics

    # Compute per-source metrics
    per_source_results: dict[str, CodeMetrics] = {}
    for src_key, counts in per_source_counts.items():
        if cancel_check:
            cancel_check()
        per_source_results[src_key] = _compute_metrics_from_counts(counts, coder_ids)

    # Compute overall (pooled across all codes)
    pooled_counts: Counter[int] = Counter()
    for cn in code_names:
        if cancel_check:
            cancel_check()
        pooled_counts.update(per_code_counts[cn])
    overall = _compute_metrics_from_counts(pooled_counts, coder_ids)
    overall.n_sources = len(dataset.sources)

    # Compute pairwise
    pairwise = _compute_pairwise_from_counts(per_code_counts, coder_ids, cancel_check=cancel_check)

    return AgreementResult(
        overall=overall,
        per_code=per_code_results,
        per_source=per_source_results,
        pairwise=pairwise,
        n_coders=len(dataset.coders),
        n_sources=len(per_source_counts),
        n_codes=len(code_names),
    )


def _counts_to_rating_patterns(
    counts: Mapping[int | tuple[int, ...], int],
    n_coders: int,
) -> Counter[tuple[int, ...]]:
    pattern_counts: Counter[tuple[int, ...]] = Counter()
    for key, count in counts.items():
        if count <= 0:
            continue
        if isinstance(key, int):
            pattern = tuple((key >> bit) & 1 for bit in range(n_coders))
        else:
            pattern = tuple(key)
        pattern_counts[pattern] += count
    return pattern_counts


def _compute_metrics_from_counts(
    counts: Mapping[int | tuple[int, ...], int],
    coder_ids: Sequence[str],
) -> CodeMetrics:
    """Compute all metrics from counted coder rating patterns."""
    pattern_counts = _counts_to_rating_patterns(counts, len(coder_ids))
    n_units = sum(pattern_counts.values())
    if n_units == 0:
        return CodeMetrics(percent_agreement=0.0, n_positions=0, n_coded_positions=0)

    n_coded = sum(
        count for ratings, count in pattern_counts.items() if any(ratings)
    )
    n_coders = len(coder_ids)
    cohens_k = _cohens_kappa_from_counts(pattern_counts, n_units) if n_coders == 2 else None

    return CodeMetrics(
        percent_agreement=_percent_agreement_from_counts(pattern_counts, n_units, n_coders),
        n_positions=n_units,
        n_coded_positions=n_coded,
        cohens_kappa=cohens_k,
        krippendorffs_alpha=_krippendorffs_alpha_from_counts(pattern_counts),
        fleiss_kappa=_fleiss_kappa_from_counts(pattern_counts, n_units, n_coders),
        congers_kappa=_congers_kappa_from_counts(pattern_counts, n_units, n_coders),
        gwets_ac1=_gwets_ac1_from_counts(pattern_counts, n_units, n_coders),
        brennan_prediger=_brennan_prediger_from_counts(pattern_counts, n_units, n_coders),
    )


def _categories_from_counts(counts: Mapping[tuple[int, ...], int]) -> list[int]:
    categories: set[int] = set()
    for ratings, count in counts.items():
        if count > 0:
            categories.update(ratings)
    return sorted(categories)


def _mask_category_counts(ratings: tuple[int, ...], categories: Sequence[int]) -> list[int]:
    return [sum(1 for rating in ratings if rating == category) for category in categories]


def _percent_agreement_from_counts(
    counts: Mapping[tuple[int, ...], int],
    n_units: int,
    n_coders: int,
) -> float:
    if n_coders < 2:
        return 0.0

    pair_agrees = []
    for i in range(n_coders):
        for j in range(i + 1, n_coders):
            agree = sum(
                count
                for ratings, count in counts.items()
                if count > 0 and ratings[i] == ratings[j]
            ) / n_units
            pair_agrees.append(agree)
    return sum(pair_agrees) / len(pair_agrees) if pair_agrees else 0.0


def _cohens_kappa_from_counts(
    counts: Mapping[tuple[int, ...], int],
    n_units: int,
) -> float | None:
    if n_units == 0:
        return None

    a11 = a10 = a01 = a00 = 0
    for ratings, count in counts.items():
        if count <= 0:
            continue
        if ratings[0] and ratings[1]:
            a11 += count
        elif ratings[0] and not ratings[1]:
            a10 += count
        elif not ratings[0] and ratings[1]:
            a01 += count
        else:
            a00 += count

    po = (a11 + a00) / n_units
    pe = ((a11 + a10) * (a11 + a01) + (a01 + a00) * (a10 + a00)) / (n_units * n_units)
    if pe == 1.0:
        return 1.0 if po == 1.0 else 0.0

    kappa = (po - pe) / (1 - pe)
    if math.isnan(kappa):
        all_same = all(ratings[0] == ratings[1] for ratings, count in counts.items() if count > 0)
        return 1.0 if all_same else None
    return kappa


def _krippendorffs_alpha_from_counts(counts: Mapping[tuple[int, ...], int]) -> float | None:
    """Krippendorff's alpha for nominal data from counted rating patterns."""
    n_units = sum(count for count in counts.values() if count > 0)
    if n_units == 0:
        return None

    if all(len(set(ratings)) <= 1 for ratings, count in counts.items() if count > 0):
        return 1.0

    categories = _categories_from_counts(counts)
    cat_idx = {c: i for i, c in enumerate(categories)}
    q = len(categories)
    coincidence = [[0.0] * q for _ in range(q)]

    for ratings, count in counts.items():
        if count <= 0:
            continue
        n_r = len(ratings)
        if n_r < 2:
            continue
        weight = count / (n_r - 1)
        for i in range(n_r):
            for j in range(n_r):
                if i != j:
                    ci = cat_idx[ratings[i]]
                    cj = cat_idx[ratings[j]]
                    coincidence[ci][cj] += weight

    n_total = sum(sum(row) for row in coincidence)
    if n_total == 0:
        return None
    marginals = [sum(coincidence[c]) for c in range(q)]

    do = 0.0
    for c in range(q):
        for k in range(q):
            if c != k:
                do += coincidence[c][k]
    do /= n_total

    de = 0.0
    for c in range(q):
        for k in range(q):
            if c != k:
                de += marginals[c] * marginals[k]
    de /= (n_total * (n_total - 1))

    if de == 0:
        return 1.0
    alpha = 1.0 - do / de
    return None if math.isnan(alpha) else alpha


def _observed_agreement_from_counts(
    counts: Mapping[tuple[int, ...], int],
    n_units: int,
    n_coders: int,
    categories: Sequence[int],
) -> float:
    """Pairwise observed agreement from counted rating patterns."""
    if n_units == 0 or n_coders < 2:
        return 0.0

    po_sum = 0.0
    denom = n_coders * (n_coders - 1)
    for ratings, count in counts.items():
        if count <= 0:
            continue
        rating_counts = _mask_category_counts(ratings, categories)
        s = sum(category_count * (category_count - 1) for category_count in rating_counts)
        po_sum += count * (s / denom)
    return po_sum / n_units


def _fleiss_kappa_from_counts(
    counts: Mapping[tuple[int, ...], int],
    n_units: int,
    n_coders: int,
) -> float | None:
    if n_units == 0 or n_coders < 2:
        return None

    categories = _categories_from_counts(counts)
    q = len(categories)
    if q == 0:
        return None

    po = _observed_agreement_from_counts(counts, n_units, n_coders, categories)
    pe = 0.0
    for category in categories:
        category_total = sum(
            count * ratings.count(category)
            for ratings, count in counts.items()
            if count > 0
        )
        pj = category_total / (n_units * n_coders)
        pe += pj * pj

    if pe == 1.0:
        return 1.0 if po == 1.0 else 0.0
    return (po - pe) / (1 - pe)


def _congers_kappa_from_counts(
    counts: Mapping[tuple[int, ...], int],
    n_units: int,
    n_coders: int,
) -> float | None:
    if n_units == 0 or n_coders < 2:
        return None

    categories = _categories_from_counts(counts)
    q = len(categories)
    if q == 0:
        return None

    po = _observed_agreement_from_counts(counts, n_units, n_coders, categories)

    rater_props = []
    for coder_idx in range(n_coders):
        props = [0.0] * q
        for category_idx, category in enumerate(categories):
            props[category_idx] = sum(
                count
                for ratings, count in counts.items()
                if count > 0 and ratings[coder_idx] == category
            ) / n_units
        rater_props.append(props)

    pe = 0.0
    for j in range(q):
        s = sum(rater_props[r][j] for r in range(n_coders))
        pe += s * s - sum(rater_props[r][j] ** 2 for r in range(n_coders))
    pe /= n_coders * (n_coders - 1)

    if pe == 1.0:
        return 1.0 if po == 1.0 else 0.0
    return (po - pe) / (1 - pe)


def _gwets_ac1_from_counts(
    counts: Mapping[tuple[int, ...], int],
    n_units: int,
    n_coders: int,
) -> float | None:
    if n_units == 0 or n_coders < 2:
        return None

    categories = _categories_from_counts(counts)
    q = len(categories)
    if q == 0:
        return None

    po = _observed_agreement_from_counts(counts, n_units, n_coders, categories)
    marginals = []
    for category in categories:
        category_total = sum(
            count * ratings.count(category)
            for ratings, count in counts.items()
            if count > 0
        )
        marginals.append(category_total / (n_units * n_coders))

    pe = sum(p * (1 - p) for p in marginals) / (q - 1) if q > 1 else 0.0

    if pe == 1.0:
        return 1.0 if po == 1.0 else 0.0
    return (po - pe) / (1 - pe)


def _brennan_prediger_from_counts(
    counts: Mapping[tuple[int, ...], int],
    n_units: int,
    n_coders: int,
) -> float | None:
    if n_units == 0 or n_coders < 2:
        return None

    categories = _categories_from_counts(counts)
    q = len(categories)
    if q == 0:
        return None

    po = _observed_agreement_from_counts(counts, n_units, n_coders, categories)
    pe = 1.0 / q
    if pe == 1.0:
        return 1.0 if po == 1.0 else 0.0
    return (po - pe) / (1 - pe)


# ---------------------------------------------------------------------------
# Cohen's kappa (2 raters)
# ---------------------------------------------------------------------------


def _cohens_kappa(y1: list, y2: list) -> float | None:
    """Cohen's kappa for two binary raters."""
    n = len(y1)
    if n == 0:
        return None
    a11 = a10 = a01 = a00 = 0
    for i in range(n):
        if y1[i] and y2[i]:
            a11 += 1
        elif y1[i] and not y2[i]:
            a10 += 1
        elif not y1[i] and y2[i]:
            a01 += 1
        else:
            a00 += 1
    po = (a11 + a00) / n
    pe = ((a11 + a10) * (a11 + a01) + (a01 + a00) * (a10 + a00)) / (n * n)
    if pe == 1.0:
        return 1.0 if po == 1.0 else 0.0
    return (po - pe) / (1 - pe)


# ---------------------------------------------------------------------------
# Pairwise
# ---------------------------------------------------------------------------


def _collapse_counts_to_pair(
    counts: Mapping[int, int],
    left_bit: int,
    right_bit: int,
) -> Counter[int]:
    pair_counts: Counter[int] = Counter()
    for mask, count in counts.items():
        pair_mask = 0
        if (mask >> left_bit) & 1:
            pair_mask |= 0b01
        if (mask >> right_bit) & 1:
            pair_mask |= 0b10
        pair_counts[pair_mask] += count
    return pair_counts


def _compute_pairwise_from_counts(
    per_code_counts: dict[str, Counter[int]],
    coder_ids: Sequence[str],
    *,
    cancel_check=None,
) -> dict[tuple[str, str], "CodeMetrics"]:
    """Compute full CodeMetrics for each coder pair from pooled sparse counts."""
    pairwise: dict[tuple[str, str], CodeMetrics] = {}

    for i in range(len(coder_ids)):
        for j in range(i + 1, len(coder_ids)):
            cid_i, cid_j = coder_ids[i], coder_ids[j]
            pair_counts: Counter[int] = Counter()
            for counts in per_code_counts.values():
                if cancel_check:
                    cancel_check()
                pair_counts.update(_collapse_counts_to_pair(counts, i, j))
            pairwise[(cid_i, cid_j)] = _compute_metrics_from_counts(
                pair_counts,
                [cid_i, cid_j],
            )

    return pairwise

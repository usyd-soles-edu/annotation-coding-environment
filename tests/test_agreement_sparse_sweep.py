"""Sparse counting matches a character-wise oracle without visiting absent codes."""

from collections import Counter
from dataclasses import asdict
import random

import pytest

from ace.services import agreement_computer as computer
from ace.services.agreement_types import (
    AgreementDataset, CoderInfo, MatchedAnnotation, MatchedCode, MatchedSource,
)


def _character_counts(dataset, coder_ids, code_names, **_kwargs):
    per_code = {name: Counter() for name in code_names}
    per_source = {}
    source_sets = {name: set() for name in code_names}
    for source in dataset.sources:
        rows = []
        for position in range(len(source.content_text)):
            masks = {}
            for name in code_names:
                masks[name] = sum(1 << bit for bit, coder in enumerate(coder_ids) if any(
                    ann.source_key == source.source_key and ann.coder_id == coder
                    and ann.code_name == name and ann.start_offset <= position < ann.end_offset
                    for ann in dataset.annotations
                ))
                if masks[name]:
                    source_sets[name].add(source.source_key)
            if any(masks.values()):
                rows.append(masks)
        if rows:
            counts = per_source[source.source_key] = Counter()
            for masks in rows:
                for name, mask in masks.items():
                    per_code[name][mask] += 1
                    counts[mask] += 1
    return per_code, per_source, source_sets


def test_sparse_sweep_matches_character_counts_and_all_metrics(monkeypatch):
    rng = random.Random(333)
    for _ in range(80):
        sources = [MatchedSource(f"s{i}", f"S{i}", "é🐨x" * rng.randrange(9))
                   for i in range(3)]
        coders = [CoderInfo(f"c{i}", f"Coder {i}", f"{i}.ace") for i in range(rng.randrange(2, 6))]
        codes = [MatchedCode(f"Code {i}") for i in range(rng.randrange(1, 6))]
        annotations = [MatchedAnnotation(
            rng.choice([s.source_key for s in sources] + ["missing-source"]),
            rng.choice([c.id for c in coders] + ["missing-coder"]),
            rng.choice([c.name for c in codes] + ["missing-code"]),
            rng.randrange(-5, 30), rng.randrange(-5, 30),
        ) for _ in range(45)]
        # Include duplicate, clipped, reversed, zero-width and overlapping spans.
        annotations += annotations[:5]
        dataset = AgreementDataset(sources, coders, codes, annotations, [])
        coder_ids, code_names = [c.id for c in coders], [c.name for c in codes]
        expected_counts = _character_counts(dataset, coder_ids, code_names)
        actual_counts = computer._build_sparse_counts(dataset, coder_ids, code_names)
        assert actual_counts == expected_counts
        for actual_group, expected_group in zip(actual_counts[:2], expected_counts[:2]):
            assert {key: list(value.items()) for key, value in actual_group.items()} == {
                key: list(value.items()) for key, value in expected_group.items()
            }
        progress = []
        actual = computer.compute_agreement(dataset, progress_callback=lambda *args: progress.append(args))
        assert [p[0] for p in progress] == [0, 1, 2, 3]
        with monkeypatch.context() as patch:
            patch.setattr(computer, "_build_sparse_counts", _character_counts)
            expected = computer.compute_agreement(dataset)
        assert asdict(actual) == asdict(expected)


@pytest.mark.parametrize("size", [100, 400])
def test_sparse_sweep_counts_absence_once_instead_of_per_span(monkeypatch, size):
    writes = 0

    class CountedCounter(Counter):
        def __setitem__(self, key, value):
            nonlocal writes
            writes += 1
            super().__setitem__(key, value)

    dataset = AgreementDataset(
        [MatchedSource("s", "S", "x" * size)],
        [CoderInfo("a", "A", "a.ace"), CoderInfo("b", "B", "b.ace")],
        [MatchedCode(str(i)) for i in range(size)],
        [MatchedAnnotation("s", "a", str(i), i, i + 1) for i in range(size)], [],
    )
    monkeypatch.setattr(computer, "Counter", CountedCounter)
    per_code, per_source, _ = computer._build_sparse_counts(
        dataset, ["a", "b"], [c.name for c in dataset.codes],
    )
    assert all(counts == {1: 1, 0: size - 1} for counts in per_code.values())
    assert per_source == {"s": {1: size, 0: size * (size - 1)}}
    assert writes <= 4 * size, f"{size} sparse annotations required {writes} counter writes"


def test_cancellation_interrupts_a_single_large_source_at_a_bounded_checkpoint():
    reads = 0

    class ObservedAnnotation(MatchedAnnotation):
        def __getattribute__(self, name):
            nonlocal reads
            if name == "start_offset":
                reads += 1
            return super().__getattribute__(name)

    class Cancelled(Exception):
        pass

    def cancel_check():
        if reads >= 10:
            raise Cancelled

    dataset = AgreementDataset(
        [MatchedSource("s", "S", "x" * 5000)],
        [CoderInfo("a", "A", "a"), CoderInfo("b", "B", "b")],
        [MatchedCode("Code")],
        [ObservedAnnotation("s", "a", "Code", i, i + 1) for i in range(5000)], [],
    )
    with pytest.raises(Cancelled):
        computer.compute_agreement(dataset, cancel_check=cancel_check)
    assert 10 <= reads <= 1024


def test_cancellation_interrupts_metric_calculations(monkeypatch):
    computed = []
    original = computer._compute_metrics_from_counts

    class Cancelled(Exception):
        pass

    def calculate(*args):
        computed.append(True)
        return original(*args)

    def cancel_check():
        if computed:
            raise Cancelled

    dataset = AgreementDataset(
        [MatchedSource("s", "S", "text")],
        [CoderInfo("a", "A", "a"), CoderInfo("b", "B", "b")],
        [MatchedCode(str(i)) for i in range(100)],
        [MatchedAnnotation("s", "a", "0", 0, 4)], [],
    )
    monkeypatch.setattr(computer, "_compute_metrics_from_counts", calculate)
    with pytest.raises(Cancelled):
        computer.compute_agreement(dataset, cancel_check=cancel_check)
    assert len(computed) == 1

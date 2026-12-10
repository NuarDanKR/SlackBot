"""B-106 golden eval 채점 — 원문과 대조해 셀 수 있는 것만 잰다."""

from __future__ import annotations

import json

from tybot import summary_eval as ev

EVIDENCE = [
    "아파트 분양 418세대 계약 완료",
    "합계 612세대, 계약률 87.5%",
    "기성금 3억 2천만원은 2026-12-15 지급 예정",
]


def test_numbers_not_in_the_source_are_counted_as_invented():
    got = ev.score("합계 612세대, 지급일 12월 20일, 9억원 추가", EVIDENCE)

    assert got.invented_amounts == 1  # 9억
    assert got.invented_dates == 1  # 12-20
    assert not got.clean


def test_a_faithful_summary_is_clean_and_uses_the_total_row():
    got = ev.score("합계 612세대, 계약률 87.5%. 12월 15일 지급 예정", EVIDENCE)

    assert got.clean
    assert got.total_row == "total"
    assert got.date_recall == 1.0


def test_a_subtotal_without_the_total_is_flagged():
    assert ev.score("418세대 계약", EVIDENCE).total_row == "subtotal_only"


def test_sections_are_detected_from_markers():
    assert ev.score("*결정* … *미해결* … 위험요인", EVIDENCE).sections == [
        "decision",
        "open",
        "risk",
    ]


def test_the_sampler_skips_dm_and_records_without_coordinates(tmp_path):
    base = {
        "intent_kind": "summary",
        "reason": "answered",
        "final_responder": "hermes",
        "workspace": "tec",
        "channel_id": "C1",
        "question": "q",
        "answer": "a",
        "evidence_refs": [{"channel_id": "C1"}],
    }
    rows = [
        base,
        {**base, "channel_type": "im"},
        {**base, "evidence_refs": []},
        {**base, "final_responder": "master-interim"},
        {**base, "intent_kind": "search"},
    ]
    (tmp_path / "qa-2026-12.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows), encoding="utf-8"
    )

    assert len(list(ev.hermes_summaries(tmp_path))) == 1


def _row(**side):
    score = {
        "invented_amounts": 0,
        "invented_dates": 0,
        "amount_recall": 0.8,
        "date_recall": 0.9,
        "total_row": "total",
    }
    return ev.Comparison(
        record_id="r",
        workspace="tec",
        refs_requested=4,
        refs_reopened=4,
        hermes=dict(score),
        internal={**score, **side},
        internal_calls=1,
        internal_cost_usd=0.01,
        internal_elapsed_ms=900,
        internal_model="m",
        internal_refs_out=4,
        hermes_cost_usd=0.02,
        hermes_elapsed_ms=1500,
        hermes_model="h",
    )


def test_the_cutover_gate_passes_only_when_internal_is_not_worse():
    assert ev.passes(ev.aggregate([_row()])) == (True, [])
    ok, why = ev.passes(ev.aggregate([_row(invented_amounts=1)]))
    assert not ok and "internal_invented_numbers_or_dates" in why
    ok, why = ev.passes(ev.aggregate([_row(amount_recall=0.5)]))
    assert not ok and "amount_recall_below_hermes" in why
    assert ev.passes(ev.aggregate([])) == (False, ["no_samples"])


def test_the_cutover_gate_requires_the_promised_number_of_real_comparisons():
    summary = ev.aggregate([_row()])

    assert ev.passes(summary, min_compared=1) == (True, [])
    ok, why = ev.passes(summary, min_compared=30)

    assert not ok
    assert why == ["insufficient_compared_samples"]


def test_the_report_carries_no_bodies():
    """질문·원문·요약 본문은 결과에 들어가지 않는다."""
    payload = json.dumps(ev.aggregate([_row()]), ensure_ascii=False)
    for field in ("question", "answer", "text"):
        assert f'"{field}"' not in payload

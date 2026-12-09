"""B-108 — 부분 근거 답변을 기록에서 구분한다.

답변 프롬프트 규칙 4 는 「근거가 일부만 있으면 그 부분은 답하고, 나머지만 끝에
『원문에서 확인되지 않음: …』 으로 밝히라」 고 한다. 그 답은 실패도 완전한 답도 아니다.
`reason` 은 `answered` 그대로 두고(출처·Canvas·피드백 흐름이 같다) `coverage` 로 나눈다.
"""

from __future__ import annotations

from tybot import answer as answer_module
from tybot.answer import PARTIAL_MARK, Answer
from tybot.audit import QARecord
from tybot.console import answer_records


def _ans(text: str, reason: str = "answered") -> Answer:
    return Answer(text, [], None, 0.0, 3, reason)


def test_the_mark_is_the_one_the_prompt_asks_for():
    assert f'"{PARTIAL_MARK}: …"' in answer_module.SYSTEM_PROMPT


def test_coverage_splits_full_and_partial_answers():
    assert _ans("영업이익 목표는 325억입니다.").coverage == "full"
    assert _ans(f"영업이익 목표는 325억입니다.\n{PARTIAL_MARK}: 부채비율").coverage == "partial"
    for reason in ("no_hits", "advice", "error", "no_access"):
        assert _ans(f"{PARTIAL_MARK}", reason).coverage == ""


def test_the_record_carries_coverage_and_old_rows_default_to_empty():
    rec = QARecord.build(
        workspace="mgmt", channel="#c", channel_id="C1", user="U1", user_name="u",
        question="q", intent_kind="question", intent_source="rule", reason="answered",
        hits=1, scope="", citations=[], model=None, cost_usd=0.0, elapsed_ms=1, answer="a",
        coverage="partial",
    )
    assert rec.coverage == "partial"
    assert QARecord.__dataclass_fields__["coverage"].default == ""


def test_console_rows_and_summary_show_partial_answers():
    rows = [
        {"reason": "answered", "hits": 2, "coverage": "partial"},
        {"reason": "answered", "hits": 2, "coverage": "full"},
        {"reason": "answered", "hits": 2},  # B-108 이전 기록
    ]
    assert answer_records.summary(rows)["partial"] == 1
    listed = answer_records.summaries(rows, [])
    assert [r["coverage"] for r in listed] == ["partial", "full", ""]
    assert answer_records.detail(rows[0], [])["coverage"] == "partial"


def test_the_slack_record_passes_coverage():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "src/tybot/slack/pilot.py").read_text(
        encoding="utf-8"
    )
    assert 'coverage=(ans.coverage if ans else "")' in src

"""B-108 P1-3 — 부분 답변과 「근거 없음」 문구.

- 확인한 내용이 있으면 첫 줄이 포괄 「근거를 찾지 못했습니다」 가 아니다
- 「원문에서 확인되지 않음」 같은 고정 면책 문구를 모든 부분 답변에 강제하지 않는다
- 빠진 것이 중요하면 맨 끝 한 줄 `미확인 항목: …`, 범위가 애매하면 `확인 질문: …`
- 기록은 `outcome`(answered · answered_partial · clarify · no_hits)으로 나눈다 — 하위호환
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from test_live_answer_candidates import _ctx, _engine, _write

from tybot import answer_quality
from tybot.answer import (
    CONFIRM_MARK,
    PARTIAL_MARK,
    SCOPE_ASK,
    SYSTEM_PROMPT,
    Answer,
    _strip_blanket_lead,
    clarification_text,
)
from tybot.audit import QALog, QARecord

ROOT = Path(__file__).resolve().parents[1]


def _ans(text: str, reason: str = "answered", **kw) -> Answer:
    return Answer(text, [], None, 0.0, 3, reason, **kw)


# --- 프롬프트 -----------------------------------------------------------------------


def test_the_prompt_no_longer_forces_a_fixed_disclaimer():
    assert "원문에서 확인되지 않음" not in SYSTEM_PROMPT
    assert "모든 답에 붙이는 면책 문구가 아니다" in SYSTEM_PROMPT
    assert f'"{PARTIAL_MARK}: …"' in SYSTEM_PROMPT
    assert f'"{CONFIRM_MARK} …"' in SYSTEM_PROMPT
    assert "관련 내용이 하나도 없을 때만" in SYSTEM_PROMPT


# --- 첫 줄의 포괄 문장 ---------------------------------------------------------------


def test_a_blanket_first_sentence_is_dropped_when_content_follows():
    text = (
        "아카이브에서 근거를 찾지 못했습니다. 다만 11월 회의록에는 기성금 12억으로 적혀 있습니다."
    )
    assert _strip_blanket_lead(text) == "11월 회의록에는 기성금 12억으로 적혀 있습니다."
    assert _strip_blanket_lead(
        "해당 근거를 찾지 못했습니다.\n• 영업이익 목표: 325억 (2026-01-05)"
    ).startswith("• 영업이익")


def test_a_blanket_only_answer_is_left_alone_and_counted_as_no_hits():
    text = "아카이브에서 근거를 찾지 못했습니다."
    assert _strip_blanket_lead(text) == text
    assert _ans(text).outcome == "no_hits"


def test_an_ordinary_answer_is_untouched():
    text = "영업이익 목표는 325억입니다. 근거를 찾지 못했습니다라는 말은 없습니다."
    assert _strip_blanket_lead(text) == text


def test_the_master_answer_starts_with_what_was_found(tmp_path):
    from tybot.gateway.base import LLMResponse

    _write(tmp_path, "기성금 12억 확정")
    eng, fake = _engine(tmp_path, None)
    fake.complete = lambda spec, messages, **kw: LLMResponse(
        "아카이브에서 근거를 찾지 못했습니다. 다만 기성금은 12억으로 확정됐습니다.\n"
        f"{PARTIAL_MARK}: 12월 집행률",
        spec.model,
        "anthropic",
        10,
        10,
        0.0,
    )
    ans = eng.answer("기성금과 12월 집행률", _ctx(), terms=["기성금"])
    assert ans.text.startswith("기성금은 12억으로 확정됐습니다.")
    assert ans.coverage == "partial" and ans.outcome == "answered_partial"


# --- 부분·되물음 판정 ---------------------------------------------------------------


def test_outcomes():
    assert _ans("영업이익은 325억입니다.").outcome == "answered"
    assert _ans(f"영업이익은 325억입니다.\n{PARTIAL_MARK}: 부채비율").outcome == "answered_partial"
    # 옛 표시도 부분 답변이다(전문 봇·옛 프롬프트).
    assert _ans("325억입니다.\n원문에서 확인되지 않음: 부채비율").coverage == "partial"
    assert _ans("325억입니다.", missing_items=["부채비율"]).outcome == "answered_partial"
    assert _ans("어느 현장인가요?", "clarify").outcome == "clarify"
    assert _ans(f"찾지 못했습니다.\n\n{SCOPE_ASK}", "no_hits").outcome == "no_hits"
    assert _ans("초대하세요", "channel_no_archive").outcome == "no_hits"
    assert _ans("판단입니다", "advice").outcome == "answered"
    assert _ans("오류", "error").outcome == "error"


def test_a_confirm_line_is_a_partial_answer_awaiting_the_scope():
    text = f"2026년 기준 영업이익 목표는 325억입니다.\n{CONFIRM_MARK} 2025년 기준도 필요하신가요?"
    ans = _ans(text)
    assert ans.coverage == "partial" and ans.awaiting_clarification
    assert clarification_text(text) == f"{CONFIRM_MARK} 2025년 기준도 필요하신가요?"
    assert not _ans("325억입니다.").awaiting_clarification


def test_the_resume_context_carries_only_the_ask_line(tmp_path):
    log = QALog(tmp_path, write_md=False)
    body = "가" * 400
    log.write(
        QARecord.build(
            workspace="mgmt",
            channel="#c",
            channel_id="C1",
            user="U1",
            user_name="u",
            question="영업이익 목표",
            intent_kind="search",
            intent_source="llm",
            reason="answered",
            hits=3,
            scope="",
            citations=[],
            model=None,
            cost_usd=0.0,
            elapsed_ms=1,
            thread_ts="111.1",
            awaiting_clarification=True,
            answer=f"{body}\n{CONFIRM_MARK} 어느 해 기준인가요?",
        )
    )
    (turn,) = log.context_for_thread("mgmt", "C1", "111.1")
    assert turn["clarification_question"] == f"{CONFIRM_MARK} 어느 해 기준인가요?"


# --- 여러 하위질문 중 일부만 찾았을 때 ------------------------------------------------


def test_missing_sub_questions_fold_into_one_last_line():
    from tybot.slack.pilot import _fold_missing_tasks

    found = _ans("A 는 12억입니다.")
    missing = _ans("「B」에 해당하는 원문을 아카이브에서 찾지 못했습니다.", "no_hits")
    sections = ["B 못 찾음 블록", "A 는 12억입니다.\n\n출처: …"]
    got = _fold_missing_tasks(sections, [(0, "B 현황 알려줘", missing), (1, "A 알려줘", found)])
    kept, base = got
    assert kept[0].startswith("A 는 12억")  # 첫 줄이 「찾지 못했습니다」 가 아니다
    assert kept[-1] == f"{PARTIAL_MARK}: 「B 현황 알려줘」 — 원문에서 찾지 못함"
    assert base is found and base.outcome == "answered_partial" and base.reason == "answered"


def test_nothing_folds_when_all_or_nothing_was_found():
    from tybot.slack.pilot import _fold_missing_tasks

    a, b = _ans("A"), _ans("B")
    assert _fold_missing_tasks(["A", "B"], [(0, "a", a), (1, "b", b)]) is None
    x, y = _ans("x", "no_hits"), _ans("y", "no_hits")
    assert _fold_missing_tasks(["x", "y"], [(0, "x", x), (1, "y", y)]) is None
    # 수집·권한 안내는 사람이 할 일이 달라 접지 않는다.
    z = _ans("초대하세요", "no_access")
    assert _fold_missing_tasks(["A", "z"], [(0, "a", a), (1, "z", z)]) is None


# --- 기록·집계 -----------------------------------------------------------------------


def test_the_record_has_outcome_and_live_numbers_with_safe_defaults():
    fields = QARecord.__dataclass_fields__
    assert fields["outcome"].default == ""
    assert fields["live_used"].default == 0 and fields["live_hit"].default is False
    src = (ROOT / "src/tybot/slack/pilot.py").read_text(encoding="utf-8")
    assert 'outcome=(ans.outcome if ans else ""),' in src
    assert "live_stats=live_stats()," in src
    assert "begin_live_trail()" in src


def _qa(tmp_path, rows):
    (tmp_path / "qa-2026-12.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8"
    )


def test_weekly_counts_outcomes_and_stays_compatible(tmp_path):
    ts = "2026-12-09T10:00:00+09:00"
    _qa(
        tmp_path,
        [
            {"ts": ts, "reason": "answered", "outcome": "answered", "hits": 2},
            {"ts": ts, "reason": "answered", "outcome": "answered_partial", "hits": 2},
            {"ts": ts, "reason": "answered", "coverage": "partial", "hits": 2},  # 옛 기록
            {"ts": ts, "reason": "answered_partial", "hits": 2},  # 새 reason 이 와도
            {"ts": ts, "reason": "answered", "outcome": "no_hits", "hits": 2},  # 포괄 문장뿐
            {"ts": ts, "reason": "clarify", "outcome": "clarify", "hits": 0},
            {"ts": ts, "reason": "no_hits", "outcome": "no_hits", "hits": 0},
        ],
    )
    (week,) = answer_quality.weekly(tmp_path, weeks=1, today=date(2026, 12, 10))
    assert week["questions"] == 7
    assert week["answered"] == 4 and week["partial"] == 3
    assert week["clarify"] == 1 and week["noEvidence"] == 2


def test_weekly_sums_live_lookups(tmp_path):
    ts = "2026-12-09T10:00:00+09:00"
    stat = {
        "mode": "question",
        "read": 50,
        "eligible": 12,
        "candidates": 3,
        "chars": 300,
        "est_tokens": 200,
        "ms": 40,
    }
    _qa(
        tmp_path,
        [
            {
                "ts": ts,
                "reason": "answered",
                "live_stats": [stat],
                "live_used": 2,
                "live_hit": True,
            },
            {"ts": ts, "reason": "answered", "live_stats": [stat], "live_used": 0},
            {"ts": ts, "reason": "answered"},  # 옛 기록 · DM
        ],
    )
    (week,) = answer_quality.weekly(tmp_path, weeks=1, today=date(2026, 12, 10))
    assert week["live"] == {
        "lookups": 2,
        "hits": 1,
        "read": 100,
        "candidates": 6,
        "used": 2,
        "estTokens": 400,
    }
    assert week["rates"]["liveHit"] == 50.0

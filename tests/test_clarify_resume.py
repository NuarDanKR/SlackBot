"""B-108 — 근거 0건이면 범위를 되묻고, 사람이 답하면 원래 질문을 잇는다.

「찾지 못했습니다」 로 닫으면 사람은 다시 처음부터 묻는다. 그래서 0건 답변 끝에
대상·기간을 되묻고(`SCOPE_ASK`), 그 문답을 기록에 표지(`awaiting_clarification`)로 남긴다.
다음 턴 분해기는 그 표지를 보고 짧은 답(「작년 11월」)을 원래 질문의 범위 보충으로 읽는다.

재개 저장소를 따로 두지 않는다 — 같은 스레드·DM 의 문답 기록이 이미 그 자리다.
되물음 문장은 봇 출력이므로 **지칭 해석 전용**으로만 싣는다(원칙 1).
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from tybot import intent
from tybot.answer import SCOPE_ASK, Answer, AnswerEngine
from tybot.audit import QALog, QARecord
from tybot.slack.pilot import WorkspaceBot


def _ans(text: str, reason: str) -> Answer:
    return Answer(text, [], None, 0.0, 0, reason)


def _ctx(*, in_channel: bool) -> SimpleNamespace:
    return SimpleNamespace(in_channel=in_channel, permission_unverified=False)


def test_a_clarify_outcome_and_a_scope_ask_both_mean_awaiting():
    assert _ans("어느 현장 말씀이세요?", "clarify").awaiting_clarification
    assert _ans(f"찾지 못했습니다.\n\n{SCOPE_ASK}", "no_hits").awaiting_clarification
    assert not _ans("찾지 못했습니다.", "no_hits").awaiting_clarification
    assert not _ans("영업이익은 325억입니다.", "answered").awaiting_clarification


def test_zero_hits_over_readable_documents_asks_for_scope():
    """문서는 있는데 걸린 줄이 없다 — 낱말이 어긋났을 수 있으니 범위를 되묻는다."""
    dm = AnswerEngine._no_evidence(None, _ctx(in_channel=False), had_documents=True)
    ch = AnswerEngine._no_evidence(None, _ctx(in_channel=True), had_documents=True)
    assert dm.reason == ch.reason == "no_hits"
    assert dm.awaiting_clarification and ch.awaiting_clarification


def test_no_documents_at_all_does_not_ask_for_scope():
    """읽을 문서가 없으면 범위를 좁혀도 찾을 것이 없다 — 수집·권한 안내가 맞다."""
    dm = AnswerEngine._no_evidence(None, _ctx(in_channel=False), had_documents=False)
    ch = AnswerEngine._no_evidence(None, _ctx(in_channel=True), had_documents=False)
    assert not dm.awaiting_clarification and not ch.awaiting_clarification


def _write(log: QALog, **kw) -> None:
    base = dict(
        workspace="mgmt",
        channel="#c",
        channel_id="C1",
        user="U1",
        user_name="u",
        intent_kind="search",
        intent_source="llm",
        hits=0,
        scope="",
        citations=[],
        model=None,
        cost_usd=0.0,
        elapsed_ms=1,
        thread_ts="111.1",
    )
    base.update(kw)
    log.write(QARecord.build(**base))


def test_the_thread_context_carries_the_mark_and_the_bot_question(tmp_path):
    log = QALog(tmp_path, write_md=False)
    _write(
        log,
        question="기성금 정산 결과",
        reason="no_hits",
        answer=f"찾지 못했습니다.\n\n{SCOPE_ASK}",
        awaiting_clarification=True,
    )
    (turn,) = log.context_for_thread("mgmt", "C1", "111.1")
    assert turn["question"] == "기성금 정산 결과"
    assert turn["awaiting_clarification"] is True
    assert SCOPE_ASK in turn["clarification_question"]


def test_an_old_clarify_record_without_the_field_is_still_marked(tmp_path):
    row = {
        "ts": "2026-12-09T10:00:00+09:00",
        "workspace": "mgmt",
        "channel_id": "C1",
        "thread_ts": "111.1",
        "question": "그 파일",
        "reason": "clarify",
        "answer": "어느 파일을 말씀하시는지 확정하지 못했습니다.",
    }
    (tmp_path / "qa-2026-12.jsonl").write_text(
        json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (turn,) = QALog(tmp_path, write_md=False).context_for_thread("mgmt", "C1", "111.1")
    assert turn["awaiting_clarification"] is True


def test_an_ordinary_answer_is_not_marked(tmp_path):
    log = QALog(tmp_path, write_md=False)
    _write(log, question="자금 현황", reason="answered", answer="325억입니다.")
    (turn,) = log.context_for_thread("mgmt", "C1", "111.1")
    assert "awaiting_clarification" not in turn


def test_the_planner_context_labels_the_bot_question_as_reference_only():
    text = WorkspaceBot._thread_conversation_context(
        [
            {
                "question": "기성금 정산 결과",
                "awaiting_clarification": True,
                "clarification_question": "어느 현장인지 알려 주세요.",
            }
        ]
    )
    assert "이전 질문: 기성금 정산 결과" in text
    assert "봇이 범위를 되물음" in text
    assert "봇 되물음(지칭 해석 전용): 어느 현장인지 알려 주세요." in text


def test_the_planner_is_told_to_join_a_short_reply_to_the_asked_question():
    assert "봇이 범위를 되물음" in intent.PLANNER_PROMPT
    assert "`reference_mode`는 `none`" in intent.PLANNER_PROMPT

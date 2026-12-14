"""B-113 단계 B — 「첨부에 있을 텐데 확인해줘」 는 기능 질문이 아니라 재탐색 요청이다.

재현(운영): 「첨부파일중에 해당 관련 내용이 있을텐데 확인해서 알려줄래?」 가 40자 이하·물음표·
「첨부」 때문에 `is_source_capability` 에 걸려 도움말(읽는 범위 안내)이 나갔다. 사람은 직전 답이
첨부를 빠뜨렸다고 정정한 것이다. 규칙 폴백·분해기 양쪽에서 재탐색으로 읽고, 직전 업무 질문의
대상·기준월을 그대로 이어받아 실제 첨부를 다시 찾는다. 합성 데이터만 쓴다.
"""

from __future__ import annotations

import pytest

from tests.test_attachment_cues import (  # noqa: F401 - autouse 변환 fixture 를 함께 쓴다
    GOLD,
    PDF_ID,
    QUESTION,
    TERMS,
    _assert_pdf_reached_the_model,
    _bodies,
    _channel_ctx,
    _engine,
    _events,
    _isolated,
    _live,
    _model_input,
)
from tests.test_plan import FakeRouter, _tasks
from tybot import attachment_lane_eval as lane_eval
from tybot import channel_context
from tybot.archive import files
from tybot.archive.convert import ConvertError
from tybot.intent import Intent, classify_by_rule, is_attachment_recheck, plan

RECHECKS = (
    "첨부파일중에 해당 관련 내용이 있을텐데 확인해서 알려줄래?",
    "그 파일 다시 봐",
    "표 아래에 있어",
    "첨부에 있을 텐데 확인해줘",
)
CAPABILITY = ("첨부도 읽을 수 있어?", "캔버스도 읽어?", "그럼 채널에 있는 폴더는?")


@pytest.mark.parametrize("text", RECHECKS)
def test_recheck_requests_are_not_capability_questions(text):
    got = classify_by_rule(text)
    assert is_attachment_recheck(text)
    assert got.kind != "help" and not got.asks_about_our_sources


@pytest.mark.parametrize("text", CAPABILITY)
def test_real_capability_questions_still_get_the_scope_answer(text):
    got = classify_by_rule(text)
    assert not is_attachment_recheck(text)
    assert got.kind == "help" and got.asks_about_our_sources


def test_the_planner_reading_a_recheck_as_capability_is_corrected():
    text = RECHECKS[0]
    router = FakeRouter(
        [_tasks({"kind": "help", "question": text, "asks_about_our_sources": True})]
    )

    (task,) = plan(text, router, conversation_context="이전 질문")

    assert task.kind == "search" and not task.asks_about_our_sources


def test_the_planner_keeps_a_real_capability_question():
    text = CAPABILITY[0]
    router = FakeRouter(
        [_tasks({"kind": "help", "question": text, "asks_about_our_sources": True})]
    )

    (task,) = plan(text, router)

    assert task.kind == "help" and task.asks_about_our_sources


def _turns() -> list[dict]:
    return [
        {"question": "다른 주제 질문", "intent_kind": "search", "subject_terms": ["다른"]},
        {
            "question": QUESTION,
            "intent_kind": "search",
            "subject_terms": list(TERMS),
            "record_id": "qa-2",
        },
    ]


@pytest.mark.parametrize(
    "task",
    [
        Intent("search", question=RECHECKS[0], terms=["첨부파일", "관련"]),
        Intent("help", question=RECHECKS[0], asks_about_our_sources=True),
    ],
)
def test_recheck_restores_the_previous_question_target_and_month(task):
    tasks, changed = channel_context.recheck_tasks([task], _turns(), RECHECKS[0])

    assert changed == 1
    (restored,) = tasks
    assert restored.question == QUESTION and restored.terms == TERMS
    assert restored.kind == "search" and not restored.asks_about_our_sources
    assert restored.reference_mode == "none"  # 이전 답 범위가 아니라 새로 찾는다


def test_a_capability_question_is_not_rewritten():
    task = Intent("help", question=CAPABILITY[0], asks_about_our_sources=True)
    tasks, changed = channel_context.recheck_tasks([task], _turns(), CAPABILITY[0])
    assert changed == 0 and tasks == [task]


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
def test_recheck_searches_the_attachment_again_and_reaches_the_model(tmp_path, config):
    archive = _live(tmp_path, _events())
    _store, engine, capture = _engine(archive, config)
    (task,), _ = channel_context.recheck_tasks(
        [Intent("search", question=RECHECKS[0])], _turns(), RECHECKS[0]
    )

    ans = engine.respond(task.question, _channel_ctx(), task)

    _assert_pdf_reached_the_model(ans, _model_input(capture))


def test_a_failed_conversion_is_reported_not_called_missing(tmp_path, monkeypatch):
    """재탐색에서 찾은 파일이 변환 실패면 「자료 없음」 이 아니라 그 파일과 상태를 밝힌다."""
    archive = _live(tmp_path, _events())

    # 같은 PDF 를 다시 올렸는데 이번엔 변환이 실패했다고 하자 — 새 파일 ID.
    def broken(filetype, raw):
        raise ConvertError("변환 실패(합성)")

    monkeypatch.setattr(files, "convert", broken)
    from tests.test_rhwp_converter_flow import _human_hwp, _slack_file
    from tests.test_rhwp_converter_flow import _live as live_more

    failed_name = "O 공사팀 업무보고 취합본(2026.12월말 기준)_합성장상.pdf"
    live_more(
        tmp_path,
        [
            _human_hwp(
                ts="1796700900.000100",
                text="12월분",
                files=[_slack_file("F0CUEFAIL01", failed_name, "pdf")],
            )
        ],
    )
    _store, engine, capture = _engine(archive, "tybot")

    ans = engine.answer("합성장상 2026년 12월 기준 업무보고 내용을 정리해", _channel_ctx())

    assert failed_name in ans.text and "변환 실패" in ans.text
    assert not any(
        GOLD[0] in ln for ln in _model_input(capture)
    )  # 11월 본문으로 대신 답하지 않는다
    assert not any(PDF_ID in r.document_path for r in ans.evidence_refs)


@pytest.mark.parametrize("planned", [
    Intent("help", question=RECHECKS[0], asks_about_our_sources=True),  # 분해기가 기능으로 읽음
    Intent("search", question=RECHECKS[0], terms=["첨부파일"]),  # 규칙 폴백
])
def test_the_bot_turns_a_recheck_into_the_previous_question(tmp_path, monkeypatch, planned):
    """WorkspaceBot 경로 — 분해기 결과가 어느 쪽이든 직전 업무 질문으로 다시 찾는다."""
    monkeypatch.delenv("TYBOT_MASTER_V2_WORKSPACES", raising=False)
    from tests.test_channel_root_context import (
        FakeEngine,
        _answered,
        _bot,
        _handle,
        _write,
    )
    from tybot.audit import QALog

    log = QALog(tmp_path, write_md=False)
    _write(log, question=QUESTION, subject_terms=list(TERMS))
    engine = FakeEngine([planned], [_answered("A")])

    _handle(_bot(engine, log), RECHECKS[0])

    assert engine.asked == [QUESTION]


def test_a_planner_resolved_target_is_respected():
    """분해기가 이미 대상을 풀었으면(파일 이름 주제어) 이전 질문으로 덮어쓰지 않는다."""
    task = Intent("search", question="가정산서.pdf 다시 확인해줘", terms=["가정산서.pdf"])
    tasks, changed = channel_context.recheck_tasks([task], _turns(), "처리 안 된 문서도 다시 확인해줘")
    assert changed == 0 and tasks == [task]

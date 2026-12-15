"""B-113 3-3 — 답변이 첨부의 **수집 상태**를 가른다(「자료 없음」 오판 방지).

권한 있는 최신 첨부 후보를 찾았지만 본문이 근거가 못 된 경우를 고정 코드로 나눈다.

| 코드 | 사람 낱말 |
|---|---|
| `rhwp_pending` | rhwp 변환 대기(HWP/HWPX 의 PDF 가 아직 없음) |
| `conversion_failed` | 변환 실패 |
| `partial` | 일부만 변환 — 확인 n/m쪽 · 미확인 k쪽(읽힌 쪽은 근거로 싣는다) |
| `indexed_miss` | 변환 완료·검색 누락 |
| `no_evidence` | 확인된 자료 없음(후보 자체가 없다 — 상태를 지어내지 않는다) |
| `status_unknown` | 상태 확인 불가 |

QA `lane_stats.fileTrace` 에 후보·모델 입력·최종 출처 파일 ID 와 제외 코드가 남는지도 본다.
합성 데이터만 쓴다(실제 현장명·파일 ID 없음).
"""

from __future__ import annotations

import pytest

from tests.test_attachment_cues import (  # noqa: F401 - autouse 변환 fixture 를 함께 쓴다
    GOLD,
    PDF_ID,
    QUESTION,
    _bodies,
    _channel_ctx,
    _engine,
    _events,
    _isolated,
    _live,
    _model_input,
)
from tests.test_rhwp_converter_flow import CHANNEL_ID, PrivateClient, _human_hwp, _slack_file
from tybot import attachment_lane_eval as lane_eval
from tybot import attachment_review, evidence_lanes
from tybot.access import RequestContext
from tybot.archive import convert as conv
from tybot.archive import files

PARTIAL_ID = "F0STPART001"
PARTIAL_NAME = "O 공사팀 공정보고(2026.11월말 기준)_합성안동.pdf"
PARTIAL_Q = "합성안동 2026년 11월 공정보고 내용을 정리해"
#: 4쪽 중 1~3쪽만 읽혔다. 4쪽은 못 읽었다(스캔).
PARTIAL_BODY = [
    "[1쪽]",
    "O 공사팀 공정보고 2026.11.30 기준",
    "[2쪽]",
    "| 토공 | 80.0% | 78.5% |",
    "[3쪽]",
    "| 가시설 | 60.0% | 61.2% |",
]
PARTIAL_GOLD = ("| 토공 | 80.0% | 78.5% |", "| 가시설 | 60.0% | 61.2% |")
HWPX_ID = "F0STHWPX001"
HWPX_NAME = "O 공사팀 업무보고(2026.11월말 기준)_합성포항.hwpx"
HWPX_Q = "합성포항 2026년 11월 업무보고 내용을 정리해"


@pytest.fixture
def partial_convert(monkeypatch):
    real = files.convert

    def fake(filetype, raw):
        if raw.decode().split(":", 1)[1] == PARTIAL_NAME:
            conv._record("page", total=4, converted=3, missing=(4,))
            return list(PARTIAL_BODY)
        return real(filetype, raw)

    monkeypatch.setattr(files, "convert", fake)


def _with(events: list[dict]) -> list[dict]:
    return [
        *events,
        _human_hwp(
            ts="1796600950.000100",
            text="공정보고",
            files=[_slack_file(PARTIAL_ID, PARTIAL_NAME, "pdf")],
        ),
        _human_hwp(
            ts="1796600960.000100", text="업무보고", files=[_slack_file(HWPX_ID, HWPX_NAME, "hwpx")]
        ),
    ]


def _ask(archive, config, question, ctx=None):
    _store, engine, capture = _engine(archive, config)
    evidence_lanes.begin_lane_trail()
    ans = engine.answer(question, ctx or _channel_ctx())
    trail = evidence_lanes.with_file_sources(evidence_lanes.lane_trail(), ans.evidence_refs)
    return ans, _model_input(capture), trail


def _trace(trail) -> dict:
    traces = [t[evidence_lanes.FILE_TRACE] for t in trail if evidence_lanes.FILE_TRACE in t]
    assert traces, trail
    return traces[-1]


# --- 부분 변환: 읽힌 쪽은 근거, 못 읽은 쪽은 밝힌다 -------------------------------------


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
def test_a_partly_read_pdf_answers_from_read_pages_and_names_the_missing_page(
    tmp_path, partial_convert, config
):
    archive = _live(tmp_path, _with(_events()))
    meta = next(archive.glob(f"tyit/*/staging/{PARTIAL_ID}/metadata.json")).read_text("utf-8")
    assert '"coverage_state": "partial"' in meta  # 시험 전제: 4쪽 중 3쪽만 읽힘

    ans, lines, trail = _ask(archive, config, PARTIAL_Q)

    # 모델 입력에 읽힌 쪽의 정답 줄이 있고, 출처가 그 PDF 정본이다.
    for gold in PARTIAL_GOLD:
        assert any(gold in ln for ln in lines), (gold, lines[:10])
    assert any(f"/attachments/{PARTIAL_ID}/" in r.document_path for r in ans.evidence_refs)
    # 못 읽은 쪽을 밝힌다 — 「자료 없음」 이 아니다.
    assert "일부만 변환 — 확인 3/4쪽 · 미확인 4쪽" in ans.text
    trace = _trace(trail)
    assert PARTIAL_ID in trace["candidates"] and PARTIAL_ID in trace["input"]
    assert PARTIAL_ID in trace["sources"]


def test_the_partly_read_pdf_stays_hidden_from_someone_who_cannot_see_the_channel(
    tmp_path, partial_convert
):
    archive = _live(tmp_path, _with(_events()), client=PrivateClient())
    # 같은 채널 사람은 본다(대조) — 권한 밖 사람만 못 본다.
    _ans, inside, _t = _ask(archive, "tybot", PARTIAL_Q)
    assert any(PARTIAL_GOLD[0] in ln for ln in inside)
    outsider = RequestContext(workspace="tyit", channels=frozenset({"#다른채널"}))

    ans, lines, trail = _ask(archive, "tybot", PARTIAL_Q, ctx=outsider)

    assert not any(gold in ln for gold in PARTIAL_GOLD for ln in lines)
    assert PARTIAL_NAME not in ans.text and "합성안동" not in "".join(lines)
    assert all(
        PARTIAL_ID not in t.get(evidence_lanes.FILE_TRACE, {}).get("candidates", []) for t in trail
    )


# --- rhwp PDF 가 아직 없는 HWPX -------------------------------------------------------


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
def test_an_hwpx_without_its_rhwp_pdf_is_reported_as_waiting(tmp_path, config):
    archive = _live(tmp_path, _with(_events()))

    ans, _lines, trail = _ask(archive, config, HWPX_Q)

    assert f"{HWPX_NAME}: rhwp 변환 대기" in ans.text or (
        HWPX_NAME in ans.text and "rhwp 변환 대기" in ans.text
    )
    assert not any(HWPX_ID in r.document_path for r in ans.evidence_refs)
    trace = _trace(trail)
    assert {"fileId": HWPX_ID, "code": "rhwp_pending"} in trace["excluded"]


# --- 변환 완료·검색 누락 ----------------------------------------------------------------


def test_a_converted_target_missing_from_the_model_input_is_named_not_called_absent(
    tmp_path, monkeypatch
):
    archive = _live(tmp_path, _events())
    real = evidence_lanes.arrange

    def lossy(*args, **kwargs):
        got = real(*args, **kwargs)
        got.hits[:] = [
            h
            for h in got.hits
            if f"/attachments/{PDF_ID}/" not in str(h.doc.path).replace("\\", "/")
        ]
        return got

    monkeypatch.setattr(evidence_lanes, "arrange", lossy)

    ans, lines, trail = _ask(archive, "tybot", QUESTION)

    assert not any(GOLD[0] in ln for ln in lines)
    assert "변환 완료·검색 누락" in ans.text
    assert {"fileId": PDF_ID, "code": "indexed_miss"} in _trace(trail)["excluded"]


# --- 상태 확인 불가 · 확인된 자료 없음 ------------------------------------------------------


def test_an_unreadable_status_is_not_called_no_material(tmp_path, monkeypatch):
    archive = _live(tmp_path, _events())

    def broken(*_a, **_k):
        raise OSError("staging unavailable")

    monkeypatch.setattr(attachment_review, "scan", broken)

    ans, _lines, _trail = _ask(archive, "tybot", "합성장상 2026년 12월 기준 업무보고 내용을 정리해")

    assert "상태 확인 불가" in ans.text


def test_a_question_with_no_matching_file_does_not_invent_a_state(tmp_path):
    archive = _live(tmp_path, _events())

    ans, _lines, trail = _ask(archive, "tybot", "없는현장 2026년 11월 업무보고 내용을 정리해")

    for label in ("변환 실패", "변환 대기", "일부만 변환", "검색 누락", "상태 확인 불가"):
        assert label not in ans.text
    trace = _trace(trail)
    assert trace["excluded"] == []


def test_the_status_codes_are_fixed_words():
    for code in (
        "indexed_miss",
        "status_unknown",
        "no_evidence",
        "partial",
        "rhwp_pending",
        "conversion_failed",
    ):
        assert code in evidence_lanes.UNRESOLVED_LABELS
    assert evidence_lanes.UNRESOLVED_LABELS["no_evidence"] == "확인된 자료 없음"


def test_the_console_keeps_only_ids_and_codes_from_the_file_trace():
    from tybot.console.answer_records import lane_stats

    row = {
        "lane_stats": [
            {
                "fileTrace": {
                    "candidates": ["F0STPART001", "합성안동.pdf"],
                    "input": ["F0STPART001"],
                    "sources": ["F0STPART001", "<script>"],
                    "excluded": [
                        {"fileId": "F0STHWPX001", "code": "rhwp_pending"},
                        {"fileId": "F0X1", "code": "본문 있음"},
                    ],
                }
            }
        ]
    }

    (clean,) = lane_stats(row)

    assert clean["fileTrace"] == {
        "candidates": ["F0STPART001"],
        "input": ["F0STPART001"],
        "sources": ["F0STPART001"],
        "excluded": [{"fileId": "F0STHWPX001", "code": "rhwp_pending"}],
        "unverified": [],
    }
    assert CHANNEL_ID  # 시험 자료 채널(합성)


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
def test_a_page_transcribed_by_pdf_vision_is_not_called_unread(
    tmp_path, partial_convert, monkeypatch, config
):
    """4쪽을 PDF Vision 이 전사해 근거에 붙였으면 「미확인 4쪽」 이라 말하지 않는다(f1dace3 이후)."""
    from tybot import pdf_vision_guide
    from tybot.archive import attachment_reader
    from tybot.archive.store import RawLine

    archive = _live(tmp_path, _with(_events()))
    (doc,) = attachment_reader.iter_partial(archive, [], {("tyit", CHANNEL_ID, PARTIAL_ID)})
    page_doc = attachment_reader.as_archive_doc(doc, archive)
    vision_line = "[AI 문서 전사·파생 · PDF 4쪽] | 흙막이 | 20.0% | 19.5% |"
    vision = pdf_vision_guide.VisionPageHit(
        doc=page_doc,
        line=RawLine(ts="2026-12-07 10:00", speaker=PARTIAL_NAME, text=vision_line,
                     lineno=9001, source_path=page_doc.path),
        score=1.0, file_id=PARTIAL_ID, page_number=4, pdf_name=PARTIAL_NAME,
        revision_id="rev-synthetic",
    )
    monkeypatch.setattr(pdf_vision_guide, "expand", lambda *_a, **_k: [vision])

    ans, lines, _trail = _ask(archive, config, PARTIAL_Q)

    assert any(vision_line in ln for ln in lines)
    assert any(PARTIAL_GOLD[0] in ln for ln in lines)
    assert "일부만 변환 — 확인 4/4쪽 · AI 문서 전사 4쪽" in ans.text
    assert "미확인 4쪽" not in ans.text


def test_the_partial_label_counts_transcribed_pages_as_read():
    coverage = {"total": 4, "converted": 2, "unit": "page", "missing": [3, 4], "unverified": [2]}

    assert evidence_lanes.partial_label(coverage) == (
        "일부만 변환 — 확인 2/4쪽 · 미확인 3, 4쪽 · 그림 미해독 2쪽"
    )
    assert evidence_lanes.partial_label(coverage, {4, 9}) == (
        "일부만 변환 — 확인 3/4쪽 · 미확인 3쪽 · 그림 미해독 2쪽 · AI 문서 전사 4쪽"
    )

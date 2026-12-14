"""운영 사례 B — 파일명을 말하지 않는 질문이 rhwp PDF 본문을 찾는가(B-111 2단계, 검색 결함).

운영 좌표·본문은 쓰지 않는다. 합성 현장 「합성장상」 — 사람이 `합성장상.hwp` 를 올리고 승인된 rhwp
앱이 그 **스레드에** `합성장상.pdf` 를 올린다. 질문 「합성장상 현장의 2026년 11월 기준 업무보고 내용을
정리해」 에는 `.hwp`·`.pdf` 가 없고, 정답(금월 실적·차월 계획·안전 항목)은 PDF 본문에만 있으며 질문
낱말을 하나도 갖지 않는다. 같은 낱말의 채팅이 30줄 있다.

수정 전에는 파일 이름만 질문 낱말에 맞은 본문 줄이 `filename_only_match` 로 첫머리 세 줄만 남아,
모델은 제목만 받았다(`test_without_the_stem_rule_the_report_body_was_dropped` 가 그 재현이다).
복구 경로(소급 연결·targeted backfill)는 `test_rhwp_converter_flow.py`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_rhwp_converter_flow import (  # noqa: F401 - autouse 격리 fixture 를 함께 쓴다
    _ctx,
    _human_hwp,
    _isolated,
    _live,
    _rhwp_pdf,
    _slack_file,
)
from tybot import attachment_lane_eval as lane_eval
from tybot import evidence_lanes, file_cues
from tybot.archive import files
from tybot.archive.store import ArchiveStore

HWP_ID = "F0SITEHWP01"
PDF_ID = "F0SITEPDF01"
HWP_TS = "1790070000.000100"
PDF_TS = "1790070090.000100"
QUESTION = "합성장상 현장의 2026년 11월 기준 업무보고 내용을 정리해"
#: 업무보고 본문. 질문 낱말(합성장상·2026년·11월·업무보고)은 제목·기준 줄에만 있다.
REPORT = [
    "합성장상 공공주택 신축공사 월간 업무보고",
    "보고기준: 2026년 11월",
    "1. 금월 실적",
    "가. 지하 2층 골조 타설 완료",
    "나. 타워크레인 2호기 설치",
    "2. 차월 계획",
    "가. 지상 1층 슬래브 거푸집 설치",
    "3. 안전",
    "가. 무재해 210일 달성",
]
#: 질문 낱말을 하나도 갖지 않는 정답 줄 — 이것이 모델에 가야 「내용 정리」 가 된다.
GOLD = ("골조 타설", "타워크레인 2호기", "슬래브 거푸집", "무재해 210일")


@pytest.fixture(autouse=True)
def _report_body(monkeypatch):
    def fake_convert(filetype, raw):
        assert filetype == "pdf", filetype  # HWP 는 위임이다
        return list(REPORT)

    monkeypatch.setattr(files, "convert", fake_convert)


def _hwp(**over) -> dict:
    base = {
        "ts": HWP_TS,
        "text": "합성장상 11월 업무보고 올립니다",
        "files": [_slack_file(HWP_ID, "합성장상.hwp", "hwp")],
    }
    return _human_hwp(**(base | over))


def _pdf(**over) -> dict:
    base = {
        "ts": PDF_TS,
        "thread_ts": HWP_TS,
        "files": [_slack_file(PDF_ID, "합성장상.pdf", "pdf")],
    }
    return _rhwp_pdf(**(base | over))


def _chats(n: int = 30) -> list[dict]:
    out = []
    for i in range(n):
        event = _human_hwp(
            ts=f"17900702{i:02d}.000100",
            files=[],
            text=f"합성장상 현장 2026년 11월 업무보고 확인 부탁드립니다 {i}",
        )
        event.pop("subtype")
        event.pop("files")
        out.append(event)
    return out


def _evidence(archive: Path, question: str = QUESTION, *, config: str = "tybot", index: str = ""):
    store = ArchiveStore(archive)
    engine, capture = lane_eval._engine(store, config)
    ctx = _ctx()
    evidence_lanes.begin_lane_trail()
    with lane_eval._simulated_index(store, ctx, index):
        if index == "chat_only":
            engine._exhaustive_max_lines = 0
        answer = engine.answer(question, ctx)
    trail = evidence_lanes.lane_trail()
    return answer, lane_eval._evidence_lines(capture), trail[-1] if trail else {}


def _assert_pdf_answer(answer, lines) -> None:
    for gold in GOLD:
        assert any(gold in ln for ln in lines), gold
    # 첨부 lane 이 채팅보다 먼저, 첫 근거는 PDF 정본이다.
    assert lane_eval._speaker(lines[0]) == "합성장상.pdf"
    # HWP 원본은 근거가 아니다.
    assert not any(lane_eval._speaker(ln) == "합성장상.hwp" for ln in lines)
    paths = {ref.document_path for ref in answer.evidence_refs}
    assert any(PDF_ID in p for p in paths)
    assert not any(HWP_ID in p for p in paths)


# --- 3절 검색 결함 — 파일명을 말하지 않는 질문 --------------------------------------


def test_the_question_names_no_file_and_still_plans_attachment_first():
    plan = evidence_lanes.plan_for(QUESTION)
    assert plan.named == () and plan.priority == evidence_lanes.PRIORITY_ATTACHMENT
    assert plan.digest is True


def test_planner_terms_cannot_invent_an_implied_file(monkeypatch):
    """지목은 사용자 문장에 있어야 한다. 모델 검색어는 파일을 새로 지목하지 못한다."""

    hit = object()
    monkeypatch.setattr(evidence_lanes, "hit_kind", lambda _hit: "attachment")
    monkeypatch.setattr(evidence_lanes, "file_name", lambda _hit: "합성장상.pdf")

    assert evidence_lanes.implied_files("업무보고를 정리해", [hit], ["합성장상"]) == ()
    assert evidence_lanes.implied_files("합성장상 업무보고를 정리해", [hit], []) == (
        "합성장상.pdf",
    )


@pytest.mark.parametrize("config", lane_eval.CONFIGS)
def test_1_collected_pdf_body_reaches_the_model_before_chat(tmp_path, config):
    """정상 수집·추출된 rhwp PDF. 본문 줄은 질문 낱말이 없어도 「내용 정리」 근거로 간다(9: 두 봇 같은 엔진)."""
    archive = _live(tmp_path, [_hwp(), _pdf(), *_chats()])

    answer, lines, stats = _evidence(archive, config=config)

    _assert_pdf_answer(answer, lines)
    assert stats["namedImplied"] == 1 and stats["priority"] == "attachment"


def test_without_the_stem_rule_the_report_body_was_dropped(tmp_path, monkeypatch):
    """재현: 이름 줄기 지목이 없으면(수정 전) 본문 줄은 「파일 이름만 맞음」 으로 빠졌다."""
    archive = _live(tmp_path, [_hwp(), _pdf(), *_chats()])
    monkeypatch.setattr(evidence_lanes, "implied_files", lambda *_a, **_k: ())
    # 파일 단서 지목(B-113)도 끈다 — 이 시험은 「지목이 없으면」 의 재현이다.
    monkeypatch.setattr(file_cues, "match", lambda *_a, **_k: file_cues.CueMatch())

    _answer, lines, stats = _evidence(archive)

    assert not all(any(gold in ln for ln in lines) for gold in GOLD)
    assert stats["attachmentRejectedByReason"].get("filename_only_match", 0) >= 1


def test_2_extracted_but_unindexed_pdf_is_read_from_the_file(tmp_path):
    """색인에는 채팅만 있고 PDF 정본은 빠졌다 — 첨부 lane 이 파일에서 보완한다."""
    archive = _live(tmp_path, [_hwp(), _pdf(), *_chats()])

    answer, lines, stats = _evidence(archive, index="chat_only")

    _assert_pdf_answer(answer, lines)
    assert stats["attachmentIndexMissing"] >= 1
    assert stats["attachmentFallbackScanned"] >= 1

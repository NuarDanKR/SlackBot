"""B-111 P1 — 콘솔 API `laneStats` 계약(웹 콘솔 작업 보드 WC-31).

콘솔 화면은 `GET /api/answer-records/{key}` 의 `laneStats` 를 그린다. 여기서 고정하는 것은
**칸 이름과 값의 모양**이다 — 숫자·고정 낱말·「코드 → 건수」 사전만 지나가고, 본문·파일명·질문은
API 에 실리지 않는다. 칸 이름을 바꾸면 화면이 조용히 빈칸을 그린다.
"""

from __future__ import annotations

import pytest

from tybot import attachment_lane_eval as lane_eval
from tybot import evidence_lanes
from tybot.console import answer_records

SUITE = lane_eval.load_cases()
CASES = {case["id"]: case for case in SUITE["cases"]}

#: 답변·조언·후속 경로의 lane 한 건이 늘 싣는 칸(WC-31 표).
SEARCH_FIELDS = {
    "path",
    "reopen",
    "priority",
    "attachmentCandidates",
    "chatCandidates",
    "liveCandidates",
    "attachmentSelected",
    "chatSelected",
    "liveSelected",
    "digestSelected",
    "currentQuestionAttachmentSelected",
    "namedAttachmentSelected",
    "inputAttachmentLines",
    "inputChatLines",
    "searchAttachmentMs",
    "searchChatMs",
    "laneMs",
    "expandMs",
    "arrangeMs",
    "attachmentDocsRead",
    "attachmentFallbackScanned",
    "attachmentIndexMissing",
    "attachmentIndexUnknown",
    "attachmentInventoryFiles",
    "tableExpandedLines",
    "attachmentRejectedByReason",
    "namedDocsRead",
    "namedUnresolved",
    "namedUnresolvedByReason",
}
#: 기간 요약 한 건이 싣는 칸.
SUMMARY_FIELDS = {
    "path",
    "reopen",
    "priority",
    "attachmentCandidates",
    "chatCandidates",
    "attachmentSelected",
    "chatSelected",
    "inputAttachmentLines",
    "inputChatLines",
    "tableExpandedLines",
    "attachmentWindowMatch",
    "attachmentWindowHead",
    "attachmentBlocks",
    "chatBlocks",
    "attachmentBlocksOmitted",
    "chatBlocksOmitted",
    "laneMs",
}


@pytest.fixture(autouse=True)
def _no_database(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)


def _trail(tmp_path, case_id: str) -> list[dict]:
    lane_eval.run_case(SUITE, CASES[case_id], root=tmp_path)
    return evidence_lanes.lane_trail()


@pytest.mark.parametrize(
    ("case_id", "paths"),
    [
        ("numeric-chat-flood", ["answer"]),
        ("advice-attachment-evidence", ["advise"]),
        ("followup-keeps-prior-attachment", ["answer", "followup", "scoped"]),
    ],
)
def test_every_search_path_carries_the_console_fields(tmp_path, case_id, paths):
    trail = _trail(tmp_path, case_id)
    assert [t["path"] for t in trail] == paths
    for stats in trail:
        if stats["reopen"]:
            continue  # 다시 연 근거는 검색을 하지 않는다 — 검색 칸이 없을 수 있다
        assert set(stats) >= SEARCH_FIELDS, SEARCH_FIELDS - set(stats)


def test_summary_carries_the_console_fields(tmp_path):
    trail = _trail(tmp_path, "summary-table-vs-chat")
    assert trail[-1]["path"] == "summarize"
    assert set(trail[-1]) >= SUMMARY_FIELDS, SUMMARY_FIELDS - set(trail[-1])


def test_api_detail_passes_lane_numbers_and_path_words_but_drops_text(tmp_path):
    trail = _trail(tmp_path, "followup-keeps-prior-attachment")
    leaked = dict(trail[0], leak="가상 본문 문장", fileName="가상.pdf")
    row = {"lane_stats": [leaked, *trail[1:]], "question": "q", "answer": "a"}
    detail = answer_records.detail(row, [], show_body=False)

    shown = detail["laneStats"]
    assert [item["path"] for item in shown] == ["answer", "followup", "scoped"]
    assert "leak" not in shown[0] and "fileName" not in shown[0]
    for item in shown:
        for key, value in item.items():
            assert isinstance(key, str)
            assert isinstance(value, int | str | dict), key
            if isinstance(value, str):
                assert value in evidence_lanes.PATHS | {"attachment", "chat", "balanced"}
            if key == "fileTrace":
                # B-113: 파일 ID(Slack 좌표) 목록과 고정 제외 코드만 — 이름·본문 없음.
                _assert_file_trace(value)
            elif isinstance(value, dict):
                assert all(isinstance(n, int) for n in value.values())


def test_named_unresolved_reasons_are_codes_not_labels():
    from tybot.answer import _lane_stats
    from tybot.archive.store import NamedAttachments

    named = NamedAttachments(
        unresolved=[("가.hwp", "변환 실패"), ("나.pdf", "변환 대기"), ("다.hwp", "새 이유")]
    )
    stats = _lane_stats(None, named, {}, started=0)
    assert stats["namedUnresolved"] == 3
    assert stats["namedUnresolvedByReason"] == {
        "conversion_failed": 1,
        "conversion_pending": 1,
        "other": 1,
    }
    shown = answer_records.lane_stats({"lane_stats": [stats]})[0]
    assert shown["namedUnresolvedByReason"] == stats["namedUnresolvedByReason"]


def _assert_file_trace(value) -> None:
    import re

    from tybot import file_cues

    assert set(value) == {"candidates", "modelInput", "cited", "excluded"}
    for name in ("candidates", "modelInput", "cited"):
        assert all(re.fullmatch(r"[A-Z0-9]{6,24}", v) for v in value[name]), value[name]
    assert all(re.fullmatch(r"[A-Z0-9]{6,24}", k) for k in value["excluded"])
    assert set(value["excluded"].values()) <= file_cues.EXCLUDE_CODES


def test_file_trace_drops_anything_but_file_ids_and_fixed_codes():
    row = {
        "lane_stats": [
            {
                "path": "answer",
                "fileTrace": {
                    "candidates": ["F0AAAA0001", "보고서.pdf", 3],
                    "modelInput": ["F0AAAA0001"],
                    "cited": ["F0AAAA0001", "../etc"],
                    "excluded": {"F0BBBB0001": "not_latest_period", "이름.pdf": "x", "F0C": "본문"},
                },
            }
        ]
    }
    (item,) = answer_records.lane_stats(row)
    assert item["fileTrace"] == {
        "candidates": ["F0AAAA0001"],
        "modelInput": ["F0AAAA0001"],
        "cited": ["F0AAAA0001"],
        "excluded": {"F0BBBB0001": "not_latest_period"},
    }

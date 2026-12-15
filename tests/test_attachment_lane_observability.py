"""B-111 근거 lane 관측 — QA 기록·콘솔·주간 집계에 **숫자만** 남는가.

lane 판정마다 `evidence_lanes.note_lanes` 가 한 건을 남기고(`lane_trail`), Slack 런타임이
질문마다 메모장을 열어 QA 기록 `lane_stats` 에 싣는다. 본문·파일명·질문이 섞이면 감사 기록이
원문 사본이 된다.
"""

from __future__ import annotations

from pathlib import Path


def test_qa_record_carries_lane_stats_and_the_console_keeps_numbers_only():
    from tybot.audit import QARecord
    from tybot.console import answer_records

    record = QARecord.build(
        workspace="w", channel="c", channel_id="C1", user="u", user_name="n", question="q",
        intent_kind="search", intent_source="llm", reason="answered", hits=1, scope="-",
        elapsed_ms=1, answer="a",
        lane_stats=[{"priority": "attachment", "attachmentSelected": 3,
                     "attachmentRejectedByReason": {"over_budget": 2}}],
    )
    row = {
        "lane_stats": [
            {**record.lane_stats[0], "leak": "가상 본문 문장", "flag": True, "neg": -1},
            "not a dict",
        ]
    }
    shown = answer_records.lane_stats(row)
    assert shown == [
        {"priority": "attachment", "attachmentSelected": 3,
         "attachmentRejectedByReason": {"over_budget": 2}}
    ]
    assert answer_records.lane_stats({}) == []


def test_weekly_quality_sums_lane_numbers_and_attachment_input_rate():
    from datetime import date

    from tybot.answer_quality import WeekRow as Week

    week = Week(date(2026, 12, 7))
    week.add({"reason": "answered", "lane_stats": [
        {"attachmentSelected": 4, "chatSelected": 6, "inputAttachmentLines": 8,
         "inputChatLines": 2, "attachmentFallbackScanned": 1, "tableExpandedLines": 5},
    ]})
    week.add({"reason": "answered"})  # 옛 기록 — 칸이 없다
    lanes = week.to_json()["lanes"]
    assert lanes["questions"] == 1
    assert lanes["attachmentSelected"] == 4 and lanes["tableExpandedLines"] == 5
    assert lanes["attachmentInputRate"] == 80.0


def test_the_pilot_opens_and_records_the_lane_trail():
    source = (Path(__file__).resolve().parents[1] / "src/tybot/slack/pilot.py").read_text(
        encoding="utf-8"
    )
    assert "begin_lane_trail()" in source
    # 답이 나간 기록은 최종 출처 파일 ID 를 `fileTrace.sources` 에 채운다(B-113 3-3).
    assert source.count("lane_stats=lane_trail(),") == 1
    assert source.count("lane_stats=with_file_sources(lane_trail(),") == 1

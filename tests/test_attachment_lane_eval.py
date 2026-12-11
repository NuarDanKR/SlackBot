"""B-111 첨부 우선 lane 회귀 평가 세트 — 평가 함수 자체가 무엇을 세는지 고정한다.

사례는 운영 문제 패킷의 **모양**만 합성한 것이다(`tests/fixtures/attachment_lane_eval/`).
평가 결과는 숫자뿐이어야 한다 — 질문·본문이 결과에 실리면 평가 기록이 원문 사본이 된다.
"""

from __future__ import annotations

from tybot import attachment_lane_eval as lane_eval
from tybot import evidence_lanes


def test_the_case_table_covers_every_packet_shape():
    suite = lane_eval.load_cases()
    ids = {case["id"] for case in suite["cases"]}
    assert {
        "numeric-chat-flood",
        "index-chat-only",
        "named-hwp-vs-filename-chat",
        "long-table-row-total",
        "whole-table-ranking",
        "conversation-chat-first",
    } <= ids
    for case in suite["cases"]:
        # 미확인 사유를 보는 사례(rhwp 대기·실패 등)는 근거가 없는 것이 정답이다.
        assert case["gold"] or case.get("expect_unresolved"), case["id"]
        bodies = [line for spec in case["attachments"] for line in lane_eval.attachment_body(spec)]
        # 사진 사례의 정답은 AI 전사 줄이다(사진 길잡이가 돌려주는 것으로 흉내 낸다).
        bodies += list((case.get("vision") or {}).get("lines") or ())
        # 정답 줄은 합성 첨부 본문에 실제로 있어야 한다 — 없으면 선택률이 늘 0 이다.
        for gold in case["gold"]:
            assert any(gold in line for line in bodies), (case["id"], gold)


def test_a_case_run_reports_numbers_only(tmp_path):
    suite = lane_eval.load_cases()
    case = suite["cases"][0]
    result = lane_eval.run_case(suite, case, root=tmp_path)

    assert result.input_lines == result.attachment_lines + result.chat_lines > 0
    assert 0 <= result.gold_found <= result.gold_total
    row = lane_eval.as_rows([result])[0]
    text_values = [v for v in row.values() if isinstance(v, str)]
    # 문자열은 사례 ID·설정·종류 코드뿐이다.
    assert set(text_values) <= {case["id"], "tybot", "attachment", "chat", "none"} | set(
        evidence_lanes.PATHS
    )


def test_summary_counts_selection_rate_and_time():
    rows = [
        lane_eval.CaseResult("a", "tybot", 10, 6, 4, 2, 2, 0, 0, "attachment", 12),
        lane_eval.CaseResult("b", "tybot", 10, 0, 10, 2, 0, 1, 1, "chat", 8),
    ]
    summary = lane_eval.summarize(rows)
    assert summary["attachmentGoldRate"] == 0.5
    assert summary["casesAllGold"] == 1
    assert summary["attachmentFirst"] == 1
    assert summary["totalMs"] == 20


def test_every_packet_shape_puts_the_right_lane_first_with_all_gold_lines(tmp_path):
    """B-111 이후의 기준선. 바뀌면 lane 계약이 깨진 것이다(전후 수치는 BACKLOG B-111)."""
    suite = lane_eval.load_cases()
    for config in lane_eval.CONFIGS:
        for index, case in enumerate(suite["cases"]):
            result = lane_eval.run_case(
                suite, case, config=config, root=tmp_path / f"{config}-{index}"
            )
            assert result.gold_found == result.gold_total, (config, case["id"])
            assert result.gold_chat_found == result.gold_chat_total, (config, case["id"])
            expected = case.get("first") or (
                "chat" if case["priority"] == "chat" else "attachment"
            )
            if expected != "any":
                assert result.first_kind == expected, (config, case["id"])
            assert result.lane_stats["priority"] == case["priority"], (config, case["id"])
            # B-111 2단계: 낡은 판·권한 밖 본문은 없고, 미확인 사유는 기대한 코드 그대로.
            assert result.stale_found == 0, (config, case["id"])
            assert result.forbidden_found == 0, (config, case["id"])
            assert result.unresolved_correct == result.unresolved_checked, (config, case["id"])


def test_rhwp_revision_and_acl_shapes_are_in_the_case_table():
    """B-111 2단계 rhwp 실제 경로·최신 revision·권한 밖 같은 이름·후속 질문 사례."""
    ids = {case["id"] for case in lane_eval.load_cases()["cases"]}
    assert {
        "rhwp-hwp-named-to-pdf",
        "rhwp-named-followup",
        "rhwp-pending",
        "rhwp-pdf-failed",
        "rhwp-pdf-partial",
        "rhwp-link-ambiguous",
        "latest-revision-and-deleted-old-file",
        "acl-hidden-same-name",
    } <= ids


def test_summary_reports_latest_revision_and_unresolved_accuracy():
    base = ("tybot", 10, 6, 4, 1, 1, 0, 0, "attachment", 5)
    rows = [
        lane_eval.CaseResult("a", *base, stale_total=2, stale_found=0),
        lane_eval.CaseResult("b", *base, stale_total=1, stale_found=1),
        lane_eval.CaseResult("c", *base, unresolved_checked=1, unresolved_correct=1),
        lane_eval.CaseResult("d", *base, unresolved_checked=1, unresolved_correct=0),
        lane_eval.CaseResult("e", *base, forbidden_total=1, forbidden_found=1),
    ]
    summary = lane_eval.summarize(rows)
    assert summary["latestRevisionRate"] == 0.5
    assert summary["unresolvedReasonAccuracy"] == 0.5
    assert summary["forbiddenLeaks"] == 1
    # 해당 사례가 없으면 0% 가 아니라 모른다.
    assert lane_eval.summarize(rows[:1][:0] or [lane_eval.CaseResult("z", *base)])[
        "unresolvedReasonAccuracy"
    ] is None


def test_stage_two_cases_cover_every_answer_path_and_report_per_path(tmp_path):
    """B-111 2단계 — 요약·조언·후속(scoped·widen)·Vision 사례. 경로별 숫자가 결과에 실린다."""
    suite = lane_eval.load_cases()
    ids = {case["id"] for case in suite["cases"]}
    assert {
        "followup-table-reformat",
        "vision-over-local-ocr",
        "summary-table-vs-chat",
        "advice-attachment-evidence",
        "followup-keeps-prior-attachment",
    } <= ids
    results = [
        lane_eval.run_case(suite, case, root=tmp_path / case["id"])
        for case in suite["cases"]
        if case.get("path") or case.get("vision")
    ]
    assert all(r.forbidden_found == 0 for r in results)
    summary = lane_eval.summarize(results)
    assert set(summary["byPath"]) == {"answer", "advise", "summarize", "scoped", "followup"}
    assert all(row["casesAllGold"] == row["cases"] for row in summary["byPath"].values())
    assert isinstance(summary["attachmentFallbackScanned"], int)

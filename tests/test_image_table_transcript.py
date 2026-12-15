"""이미지 속 표를 **표마다** 보존한다 (2026-12-15, 주간업무 이미지 사례).

모든 자료는 합성이다. 실제 사내 이미지·Slack 원문은 넣지 않는다.

거는 것:
1. 좌우 두 표는 독립된 제목·헤더·행·단위로 남는다. 왼쪽 예산 표의 행에 오른쪽
   「경영: 4개 채널, 17건 보고」 가 붙으면 실패다
2. 하위 표·병합 셀 소속·읽을 수 없는 셀·열 수가 다른 행(대응 불명)을 결합하지 않는다
3. 저장 본문(투영)은 표 경계 줄을 물고, 검색 근거 → 답변 모델 입력까지 그대로 간다
4. 옛 판 전사의 위험 모양은 본문 없이 사유 코드로만 판정된다
5. 판을 올려도 옛 판으로 끝난 사진은 자동 배치의 후보로 돌아오지 않는다
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import test_image_transcript_e2e as e2e

from tybot import answer as answer_module
from tybot import image_guide
from tybot.archive import image_description as idesc
from tybot.archive import image_transcript as itx
from tybot.archive.store import ArchiveStore

BUDGET = {
    "id": "T1",
    "title": "전산 유지보수비 예산",
    "unit": "백만원",
    "position": "left",
    "header": ["항목", "예산", "집행"],
    "rows": [
        ["서버 유지보수", "120", "80"],
        ["네트워크 유지보수", "60", "-"],
        ["소계", "180", ""],
    ],
}
USAGE = {
    "id": "T2",
    "title": "팀별 최근 1주일 사용량",
    "position": "right",
    "header": ["팀", "사용량"],
    "rows": [["경영", "4개 채널, 17건 보고"], ["토목", "3개 채널, 9건 보고"]],
}
#: 옛 판 계약에서 모델이 좌우 표를 같은 높이끼리 가로질러 읽은 응답(재현 자료).
CROSSED_LINES = [
    "주간업무 보고",
    "전산 유지보수비 예산 | 팀별 최근 1주일 사용량",
    "항목 | 예산 | 집행 | 비고",
    "서버 유지보수 | 120 | 80 | 경영: 4개 채널, 17건 보고",
    "네트워크 유지보수 | 60 | 45 | 토목: 3개 채널, 9건 보고",
]


def _transcript(*tables, lines=("주간업무 보고",), uncertainty=()):
    return {
        "present": True,
        "lines": list(lines),
        "tables": [dict(t) for t in tables],
        "uncertainty": list(uncertainty),
    }


def _model(transcript) -> str:
    return json.dumps(
        {
            "describable": True,
            "description": "사무실 화면캡처 도표가 보인다.",
            "tags": ["화면캡처", "도표"],
            "uncertainty": [],
            "transcript": transcript,
        },
        ensure_ascii=False,
    )


def _budget_rows(lines) -> list[str]:
    return [line for line in lines if "서버 유지보수" in line or "네트워크 유지보수" in line]


# --- 1. 프롬프트 계약 ----------------------------------------------------------


def test_prompt_contract_separates_tables_and_bumps_the_revision():
    prompt = idesc.SYSTEM_PROMPT
    assert idesc.PROMPT_REVISION == "2026-12-15.1"
    assert "2026-11-26.1" in idesc.EQUIVALENT_PROMPT_REVISIONS
    assert "표가 둘 이상이면 각각 별도 항목" in prompt
    assert "같은 높이에 있다고 같은 행이 아닙니다" in prompt
    assert "`parent`" in prompt and '"tables": [{"id": "T1"' in prompt
    assert "[대응 불명]" in prompt and "table_alignment_unclear" in prompt
    assert "`notes` 에 한 줄로" in prompt  # 병합 셀이 걸친 행·열
    assert "#T" not in prompt


# --- 2. 파서·투영 --------------------------------------------------------------


def test_left_and_right_tables_stay_independent():
    parsed = itx.parse_transcript(_transcript(BUDGET, USAGE))

    assert parsed.status == itx.STATUS_TRANSCRIBED
    assert [t.title for t in parsed.tables] == ["전산 유지보수비 예산", "팀별 최근 1주일 사용량"]
    budget, usage = parsed.tables
    assert budget.header == ("항목", "예산", "집행") and budget.unit == "백만원"
    assert usage.header == ("팀", "사용량")
    for row in _budget_rows(parsed.lines):
        assert "경영" not in row and "토목" not in row
    assert parsed.lines == (
        "주간업무 보고",
        "[표 1] 전산 유지보수비 예산 · 단위: 백만원 · 위치: 왼쪽",
        "| 항목 | 예산 | 집행 |",
        "| --- | --- | --- |",
        "| 서버 유지보수 | 120 | 80 |",
        "| 네트워크 유지보수 | 60 | - |",
        "| 소계 | 180 |  |",  # 빈 칸은 빈 칸, 대시는 대시 — 합계를 채우지 않는다
        "[표 2] 팀별 최근 1주일 사용량 · 위치: 오른쪽",
        "| 팀 | 사용량 |",
        "| --- | --- |",
        "| 경영 | 4개 채널, 17건 보고 |",
        "| 토목 | 3개 채널, 9건 보고 |",
    )
    assert itx.parse_projection("\n".join(parsed.lines))[0].rows == budget.rows


def test_a_nested_table_names_its_parent_and_a_merged_cell_note_is_kept():
    nested = {
        "id": "T2",
        "title": "서버 세부",
        "parent": "T1",
        "header": ["구분", "1분기-금액", "2분기-금액"],
        "rows": [["DB", "30", "[읽을 수 없음]"], ["WEB", "30", "25"]],
        "notes": ["「서버 유지보수」 병합 셀은 DB·WEB 행에 걸침"],
    }
    parsed = itx.parse_transcript(_transcript(BUDGET, nested))

    assert parsed.tables[1].parent == 1
    assert "[표 2] 서버 세부 · 위치: 표 1 안의 하위 표" in parsed.lines
    assert "[표 2 주석] 「서버 유지보수」 병합 셀은 DB·WEB 행에 걸침" in parsed.lines
    assert "| 구분 | 1분기-금액 | 2분기-금액 |" in parsed.lines  # 병합 헤더는 펼친 열 이름
    assert "partial_text" in parsed.uncertainty
    assert parsed.status == itx.STATUS_UNCERTAIN


def test_a_row_with_a_different_cell_count_is_not_merged_into_the_table():
    """어느 열에 붙는지 모르는 셀을 헤더 열에 맞춰 넣지 않는다."""
    broken = dict(BUDGET, rows=[["서버 유지보수", "120", "80", "경영: 4개 채널, 17건 보고"]])
    parsed = itx.parse_transcript(_transcript(broken))

    assert parsed.tables[0].rows == ()
    assert parsed.tables[0].misaligned == (
        ("서버 유지보수", "120", "80", "경영: 4개 채널, 17건 보고"),
    )
    assert "table_alignment_unclear" in parsed.uncertainty
    table_rows = [line for line in parsed.lines if line.startswith("| ")]
    assert all("경영" not in line for line in table_rows)
    assert (
        "[표 1 열 대응 불명 행] 서버 유지보수 · 120 · 80 · 경영: 4개 채널, 17건 보고"
        in parsed.lines
    )


def test_an_unaligned_cell_is_marked_not_borrowed_from_another_table():
    unsure = dict(BUDGET, rows=[["서버 유지보수", "120", itx.CELL_UNALIGNED]])
    parsed = itx.parse_transcript(_transcript(unsure, USAGE))
    assert "| 서버 유지보수 | 120 | [대응 불명] |" in parsed.lines
    assert parsed.uncertainty == ("table_alignment_unclear",)


def test_an_unknown_parent_is_a_boundary_doubt_not_an_invented_nesting():
    parsed = itx.parse_transcript(_transcript(dict(USAGE, parent="T9")))
    assert parsed.tables[0].parent == 0
    assert "table_boundary_unclear" in parsed.uncertainty


@pytest.mark.parametrize(
    "tables, code",
    [
        ([{"header": "항목"}], itx.ERROR_INVALID),
        ([{"header": ["a"], "rows": [[1]]}], itx.ERROR_INVALID),
        ([dict(BUDGET)] * (itx.MAX_TABLES + 1), itx.ERROR_TOO_LONG),
        ([{"header": ["a"], "rows": [["x" * (itx.MAX_CELL_CHARS + 1)]]}], itx.ERROR_TOO_LONG),
        ([{"header": ["a"], "rows": [["1"]] * (itx.MAX_TABLE_ROWS + 1)}], itx.ERROR_TOO_LONG),
        ("표", itx.ERROR_INVALID),
    ],
)
def test_malformed_or_oversized_tables_are_dropped_not_truncated(tables, code):
    parsed = itx.parse_transcript(
        {"present": True, "lines": ["제목"], "tables": tables, "uncertainty": []}
    )
    assert parsed.status == itx.STATUS_FAILED and parsed.error_code == code


def test_an_old_lines_only_response_is_parsed_as_before():
    parsed = itx.parse_transcript(
        {"present": True, "lines": ["항목 | 예산", "서버 | 120"], "uncertainty": []}
    )
    assert parsed.tables == () and parsed.lines == ("항목 | 예산", "서버 | 120")


def test_table_cells_are_masked_before_storage_like_any_line():
    contact = dict(USAGE, rows=[["경영", "담당 010-1234-5678"]])
    decision = itx.guard_transcript(itx.parse_transcript(_transcript(contact)))
    assert decision.storable
    assert "010-1234-5678" not in decision.body
    assert "[표 1] 팀별 최근 1주일 사용량" in decision.body


# --- 3. 저장 → 검색 → 답변 모델 입력 -------------------------------------------


def _evidence_for(transcript, tmp_path: Path, query: str):
    result = e2e._describe(e2e._Resp(_model(transcript)))
    _, ledger = e2e._publish(result)
    (stored,) = ledger.inserts("archiver_image_transcript_revision")
    root = tmp_path / "archive"
    e2e._archive(root)
    hits = image_guide.expand(
        ArchiveStore(root), e2e._ctx(), query, conn=e2e._EntryConn(e2e._entries_from(ledger))
    )
    return stored[13], answer_module._evidence_block(hits)


def test_the_model_input_keeps_each_table_with_its_own_title_and_header(tmp_path):
    body, block = _evidence_for(
        _transcript(BUDGET, USAGE), tmp_path, "전산 유지보수비 예산 경영 사용량"
    )
    for text in (body, block):
        lines = text.splitlines()
        for row in _budget_rows(lines):
            assert "경영" not in row, row
        budget_at = lines.index("[표 1] 전산 유지보수비 예산 · 단위: 백만원 · 위치: 왼쪽")
        usage_at = lines.index("[표 2] 팀별 최근 1주일 사용량 · 위치: 오른쪽")
        assert lines[budget_at + 1] == "| 항목 | 예산 | 집행 |"
        assert lines[usage_at + 1] == "| 팀 | 사용량 |"
        server = lines.index("| 서버 유지보수 | 120 | 80 |")
        manage = lines.index("| 경영 | 4개 채널, 17건 보고 |")
        assert budget_at < server < usage_at < manage


def test_the_crossed_old_response_is_what_breaks_the_rows(tmp_path):
    """수정 전 실패 증거를 고정한다 — 옛 계약의 가로지른 응답은 그대로 모델에 간다."""
    old = {"present": True, "lines": CROSSED_LINES, "uncertainty": []}
    _, block = _evidence_for(old, tmp_path, "전산 유지보수비 예산 경영")
    row = next(line for line in block.splitlines() if line.startswith("서버 유지보수"))
    assert "경영: 4개 채널, 17건 보고" in row  # 구조가 처음 깨지는 곳은 Vision 응답이다
    assert "[표 " not in block
    assert set(itx.table_risk_codes("\n".join(CROSSED_LINES))) >= {
        itx.RISK_CELL_COUNT_MISMATCH,
        itx.RISK_KEY_VALUE_CELL,
        itx.RISK_MULTI_TITLE_ROW,
    }


# --- 4. 옛 판 위험 판정 --------------------------------------------------------


def test_risk_codes_separate_suspect_old_tables_from_plain_old_tables():
    plain = "\n".join(["전산 유지보수비 예산", "항목 | 예산", "서버 | 120", "네트워크 | 60"])
    assert itx.table_risk_codes(plain) == (itx.RISK_NO_BOUNDARY,)
    assert not set(itx.table_risk_codes(plain)) & itx.REPROCESS_CODES
    assert itx.table_risk_codes("안전제일 출입금지") == ()
    new = itx.parse_transcript(_transcript(BUDGET, USAGE))
    assert itx.table_risk_codes("\n".join(new.lines)) == ()

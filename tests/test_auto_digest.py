"""B-107 자동 digest — 섹션 요약과 항목별 원문 좌표.

사람 승인 없이 digest 를 근거로 쓴다(CLAUDE.md 원칙 1, 2026-12-08 오너 결정). 이 파일이 지키는 것:

- 섹션 항목은 **자기가 가리키는 줄**에 있는 숫자만 쓴다. 다른 줄의 숫자를 끌어오면 버린다
- 가리키는 줄이 없는(좌표를 잃은) 항목은 버린다 — 근거가 될 수 없다
- 저장 때 줄 번호가 원문 좌표(`EvidenceRef`)로 바뀌고, 그 좌표는 현재 권한으로 다시 열린다
- 대상은 수집 중인 전 채널이다
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

from tybot import channel_digest as cd
from tybot import channel_digest_batch as batch
from tybot import channel_digest_build as build
from tybot.archive import attachment_doc, writer
from tybot.evidence_refs import ARCHIVE_LINE, AttachmentRef, EvidenceRef

ROOT = Path(__file__).resolve().parents[1]
WS, CH, CHANNEL = "mgmt", "C0PLAN0001", "#팀-기획_abb110-경영계획수립"


def _ref(n: int) -> EvidenceRef:
    return EvidenceRef(
        kind=ARCHIVE_LINE,
        workspace=WS,
        channel_id=CH,
        document_path="workspaces/mgmt/channels/C0PLAN0001__x/raw/2026-11-10.md",
        line_no=n,
        source_ts=f"10:0{n}",
        content_hash=f"{n}" * 64,
    )


DAY = cd.DayInput(
    workspace=WS,
    channel_id=CH,
    channel=CHANNEL,
    day=date(2026, 11, 10),
    lines=(
        "2026-11-10 10:00 담당자: 기성금 3억 2천만원 청구 완료",
        "2026-11-10 10:05 담당자: 지급일은 12월 15일 예정",
    ),
    attachments=(("계획.pdf", "영업이익 325억 이상, 부채비율 200% 이하"),),
    line_refs=(_ref(1), _ref(2)),
    attachment_refs=(AttachmentRef(workspace=WS, channel_id=CH, file_id="F0PLAN0001"),),
)
SOURCE = cd.render_input(DAY).text


def _out(sections, body="기성금 청구와 경영목표 자료"):
    return json.dumps({"body": body, "terms": ["기성"], "sections": sections}, ensure_ascii=False)


# --- 입력 번호 ------------------------------------------------------------------


def test_input_lines_are_numbered_and_labels_never_count_as_source_numbers():
    assert "[L1] 2026-11-10 10:00" in SOURCE and "[A1] [첨부: 계획.pdf]" in SOURCE
    # `L2` 의 2 가 「입력에 있는 숫자」 로 새면 지어낸 「2」 가 통과한다.
    assert "2" not in build._numbers("[L2] [A1]")


def test_collected_lines_carry_their_archive_coordinates(tmp_path):
    writer.ingest(
        tmp_path,
        workspace=WS,
        channel=CHANNEL,
        channel_id=CH,
        acl=[CHANNEL],
        messages=[
            writer.IncomingMessage(datetime(2026, 11, 10, 1, 0, tzinfo=UTC), "담당자", "공유")
        ],
    )
    ts = str(datetime(2026, 11, 10, 2, 0, tzinfo=UTC).timestamp())
    doc = attachment_doc.AttachmentDoc(
        workspace=WS,
        channel_id=CH,
        channel=CHANNEL,
        file_id="F0PLAN0001",
        name="a.pdf",
        revision="rev1",
        visibility="private",
        acl=frozenset({CHANNEL}),
        text="본문",
        conversion_state=attachment_doc.CONVERTED,
        message_ts=ts,
        filetype="pdf",
        sha256="a" * 64,
        staged_at="2026-11-01T00:00:00+00:00",
    )
    path = tmp_path / doc.relative_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(attachment_doc.render(doc), encoding="utf-8")

    (day,) = cd.collect_channel_days(tmp_path, WS, CH)
    assert len(day.line_refs) == len(day.lines) == 1
    ref = day.line_refs[0]
    assert ref.kind == ARCHIVE_LINE and ref.workspace == WS and ref.channel_id == CH
    assert ref.document_path == day.source_files[0].path and ref.line_no > 0
    assert len(ref.content_hash) == 64
    assert day.attachment_refs == (AttachmentRef(WS, CH, "F0PLAN0001"),)


# --- 섹션 검사 ------------------------------------------------------------------


def test_an_item_keeps_numbers_from_the_lines_it_points_at():
    draft, code = build.check_output(
        _out({"figures": [{"text": "기성금 3억 2천만원 청구 완료", "lines": ["L1"]}]}), SOURCE, DAY
    )
    assert code == ""
    assert draft.sections["figures"][0].refs == ("L1",)
    assert draft.dropped_items == ()


def test_an_item_borrowing_a_number_from_another_line_is_dropped():
    """좌표는 L2 인데 숫자는 L1 에서 왔다 — 좌표는 맞고 사실이 틀린 항목이 된다."""
    draft, code = build.check_output(
        _out({"schedule": [{"text": "12월 15일 3억 지급", "lines": ["L2"]}]}), SOURCE, DAY
    )
    assert code == "" and "schedule" not in draft.sections
    assert draft.dropped_items == (build.DROP_NUMBER,)


def test_an_item_without_valid_coordinates_is_dropped():
    raw = _out(
        {
            "important": [
                {"text": "경영목표 공유", "lines": []},
                {"text": "경영목표 공유", "lines": ["L9"]},  # 없는 줄
                {"text": "경영목표 공유", "lines": ["X1"]},
                {"text": "경영목표 공유", "lines": ["A1"]},
            ]
        }
    )
    draft, code = build.check_output(raw, SOURCE, DAY)
    assert code == ""
    assert [i.refs for i in draft.sections["important"]] == [("A1",)]
    assert draft.dropped_items == (build.DROP_NO_REF,) * 3


def test_a_bad_section_never_sinks_the_whole_day():
    draft, code = build.check_output(_out({"risks": "문자열"}), SOURCE, DAY)
    assert code == "" and draft.sections == {} and draft.dropped_items == (build.DROP_SHAPE,)


def test_personal_identifiers_in_items_are_masked():
    day = cd.DayInput(
        workspace=WS,
        channel_id=CH,
        channel=CHANNEL,
        day=date(2026, 11, 10),
        lines=("10:00 담당자: 연락처 010-1234-5678 로 회신",),
        line_refs=(_ref(1),),
    )
    src = cd.render_input(day).text
    draft, _ = build.check_output(
        _out(
            {"issues": [{"text": "010-1234-5678 로 회신 요청", "lines": ["L1"]}]}, body="회신 요청"
        ),
        src,
        day,
    )
    assert all("1234-5678" not in i.text for i in draft.sections.get("issues", ()))


def test_the_prompt_asks_for_coordinates_and_source_numbers_only():
    for phrase in ("lines", "그 항목이 가리키는 줄", "합계", "스캔본 OCR"):
        assert phrase in build.SYSTEM_PROMPT


# --- 저장 -----------------------------------------------------------------------


def test_sections_are_saved_with_original_coordinates_not_line_numbers():
    draft, _ = build.check_output(
        _out(
            {
                "figures": [{"text": "기성금 3억 2천만원 청구 완료", "lines": ["L1"]}],
                "important": [{"text": "영업이익 325억 이상 목표", "lines": ["A1"]}],
            }
        ),
        SOURCE,
        DAY,
    )
    saved = build.sections_json(DAY, draft)
    assert saved["figures"][0]["refs"] == [_ref(1).to_json()]
    assert saved["important"][0]["refs"] == [
        {"kind": "attachment", "workspace": WS, "channel_id": CH, "file_id": "F0PLAN0001"}
    ]
    assert "L1" not in json.dumps(saved)


class _Cursor:
    def __init__(self, log, rows=()):
        self.log, self.rows = log, rows

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.log.append((" ".join(sql.split()), params))

    def fetchall(self):
        return list(self.rows)


def test_save_records_sections_tokens_and_cost():
    log = []
    conn = SimpleNamespace(cursor=lambda: _Cursor(log))
    draft, _ = build.check_output(
        _out({"figures": [{"text": "기성금 3억 2천만원 청구 완료", "lines": ["L1"]}]}), SOURCE, DAY
    )
    outcome = build.Outcome(
        draft=draft,
        model="m",
        provider="anthropic",
        cost_usd=0.0123456789,
        input_tokens=1500,
        output_tokens=300,
    )
    build.save(conn, DAY, outcome, model="m")
    (insert, params), _stale = log
    assert "sections, input_tokens, output_tokens, cost_usd" in insert
    assert json.loads(params[12])["figures"][0]["refs"][0]["line_no"] == 1
    assert params[13:] == (1500, 300, 0.012346)


def test_generate_passes_usage_through():
    class Router:
        def complete(self, messages, **kw):
            return SimpleNamespace(
                text=_out({}),
                model="m",
                provider="p",
                cost_usd=0.01,
                input_tokens=1200,
                output_tokens=200,
            )

    got = build.generate(DAY, Router(), model="m")
    assert (got.input_tokens, got.output_tokens) == (1200, 200)


# --- 대상 · 스키마 ----------------------------------------------------------------


def test_the_default_scope_is_every_active_channel():
    log = []
    rows = [{"workspace": "mgmt", "channel_id": "C1"}]
    conn = SimpleNamespace(cursor=lambda: _Cursor(log, rows))
    assert batch.source_channels(conn) == [("mgmt", "C1")]
    assert "FROM archive_channel_mode WHERE mode = 'active'" in log[0][0]
    # 봇 이름을 주면 옛 범위(근거 채널)다.
    log.clear()
    batch.source_channels(conn, "vipbot")
    assert "FROM bot_source_channel" in log[0][0]


def test_the_schema_extends_the_digest_table_after_it_exists():
    apply = (ROOT / "deploy/apply-schema.sh").read_text(encoding="utf-8")
    order = [
        line.split()[0]
        for line in apply.splitlines()
        if line.strip().endswith(".sql") or ".sql " in line
    ]
    assert order.index("auto_digest_schema.sql") > order.index("channel_day_digest_schema.sql")
    assert order.index("auto_digest_schema.sql") > order.index("archiving_schema.sql")
    sql = (ROOT / "deploy/sql/auto_digest_schema.sql").read_text(encoding="utf-8")
    for column in (
        "sections jsonb",
        "input_tokens integer",
        "output_tokens integer",
        "cost_usd numeric",
    ):
        assert f"ADD COLUMN IF NOT EXISTS {column}" in sql
    assert (
        "GRANT SELECT (workspace, channel_id, mode) ON archive_channel_mode TO tybot_digest" in sql
    )


def test_the_prompt_revision_changed_so_old_index_rows_are_rebuilt():
    assert cd.PROMPT_REVISION >= "2026-12-09"

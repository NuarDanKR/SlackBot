"""일일 digest 의 첨부 다루기 (2026-12-17).

- 첨부 표시 줄의 크기·형식·링크·ID 는 입력에서 걷는다 — 「파일 크기 103KB」 항목의 원인
- 본문이 있는 첨부는 `→ 본문 [A n]` 으로 잇는다
- HWP/HWPX 본문은 확정된 rhwp PDF 정본에서만, 원본을 공유한 날에 묶는다(B-113)
- 첨부 규칙 판은 첨부가 있는 날의 지문에만 든다(첨부 없는 날은 다시 만들지 않는다)
- 파일 메타데이터 항목은 버린다
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime
from pathlib import Path

from tybot import channel_digest as cd
from tybot import channel_digest_build as build
from tybot import channel_week_digest as week
from tybot import org_report as rep
from tybot.archive import attachment_doc, writer

WS, CH, CHANNEL = "mgmt", "C0PLAN0001", "#팀-기획_abb110-경영계획수립"
HWP_ID, PDF_ID, APP_ID = "F0HWP00001", "F0PDF00001", "A0RHWP0001"

# 2026-11-10 23:30 KST 에 원본을 올리고, rhwp PDF 는 KST 자정을 넘겨 00:10 에 온다.
HWP_AT = datetime(2026, 11, 10, 14, 30, tzinfo=UTC)
PDF_AT = datetime(2026, 11, 10, 15, 10, tzinfo=UTC)


def _marker(name: str, filetype: str, kb: int, fid: str) -> str:
    return f"[첨부:변환앱위임] {name} ({filetype}, {kb}KB) · <https://example.invalid/f|원본 파일> · id:{fid}"


def _ingest(root: Path, when: datetime, text: str) -> None:
    writer.ingest(
        root,
        workspace=WS,
        channel=CHANNEL,
        channel_id=CH,
        acl=[CHANNEL],
        messages=[writer.IncomingMessage(when, "담당자", text)],
    )


def _canonical(
    root: Path, *, file_id: str, name: str, text: str, when: datetime, filetype: str = "pdf"
) -> None:
    doc = attachment_doc.AttachmentDoc(
        workspace=WS,
        channel_id=CH,
        channel=CHANNEL,
        file_id=file_id,
        name=name,
        revision="rev1",
        visibility="private",
        acl=frozenset({CHANNEL}),
        text=text,
        conversion_state=attachment_doc.CONVERTED,
        message_ts=str(when.timestamp()),
        filetype=filetype,
        sha256="c" * 64,
        staged_at="2026-11-11T00:00:00+00:00",
    )
    path = root / doc.relative_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(attachment_doc.render(doc), encoding="utf-8")


def _staging(root: Path, file_id: str, meta: dict) -> None:
    base = root.parent / "staging" / "workspaces" / WS / "channels" / CH / "attachments" / file_id
    base.mkdir(parents=True, exist_ok=True)
    (base / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")


def _rhwp_world(tmp_path: Path, *, linked: bool = True) -> Path:
    root = tmp_path / "archive"
    _ingest(root, HWP_AT, _marker("규정안.hwpx", "hwpx", 103, HWP_ID))
    _canonical(
        root,
        file_id=PDF_ID,
        name="규정안.pdf",
        text="제1조 목적 조직 운영 기준 제2조 정원 12명",
        when=PDF_AT,
    )
    if linked:
        _staging(
            root,
            HWP_ID,
            {
                "name": "규정안.hwpx",
                "filetype": "hwpx",
                "error_code": "delegated_to_converter_app",
                "origin_message_ts": str(HWP_AT.timestamp()),
            },
        )
        _staging(
            root,
            PDF_ID,
            {
                "name": "규정안.pdf",
                "filetype": "pdf",
                "origin_message_ts": str(PDF_AT.timestamp()),
                "converter_origin": {"app_id": APP_ID, "approved": True},
            },
        )
    return root


def test_attachment_marker_loses_size_type_link_and_id(tmp_path):
    root = tmp_path / "archive"
    _ingest(root, HWP_AT, "자료 공유 " + _marker("규정안.hwpx", "hwpx", 103, HWP_ID))
    (day,) = cd.collect_channel_days(root, WS, CH)
    (line,) = day.lines
    assert "[첨부:변환앱위임] 규정안.hwpx" in line
    assert "103KB" not in line and "id:" not in line and "원본 파일" not in line
    assert "→ 본문" not in line  # 본문 정본이 없다 — 이름까지만
    # 원문 좌표는 원래 줄로 만든 것이라 그대로다(원칙 1 조건 1).
    assert day.line_refs[0].content_hash


def test_linked_rhwp_pdf_is_the_hwpx_body_on_the_day_it_was_shared(tmp_path):
    root = _rhwp_world(tmp_path)
    days = {d.day: d for d in cd.collect_channel_days(root, WS, CH)}
    day = days[date(2026, 11, 10)]  # PDF 는 11-11 KST 에 왔지만 원본을 공유한 날에 묶인다
    assert date(2026, 11, 11) not in days
    assert [a.file_id for a in day.source_attachments] == [PDF_ID]
    ((label, text),) = day.attachments
    assert label == "규정안.pdf — 규정안.hwpx 의 변환본" and text.startswith("제1조 목적")
    assert day.lines[0].endswith("→ 본문 [A1]")
    rendered = cd.render_input(day).text
    assert (
        "[A1] [첨부: 규정안.pdf — 규정안.hwpx 의 변환본]" in rendered
        and "제2조 정원 12명" in rendered
    )
    assert day.attachment_refs[0].file_id == PDF_ID  # 항목 좌표는 PDF 정본


def test_without_a_confirmed_relation_pdf_stays_on_its_own_day(tmp_path):
    root = _rhwp_world(tmp_path, linked=False)
    days = {d.day: d for d in cd.collect_channel_days(root, WS, CH)}
    assert "→ 본문" not in days[date(2026, 11, 10)].lines[0]  # 이름만으로 잇지 않는다
    assert [a.file_id for a in days[date(2026, 11, 11)].source_attachments] == [PDF_ID]


def test_hwp_canonical_is_never_digest_input(tmp_path):
    root = tmp_path / "archive"
    _ingest(root, HWP_AT, _marker("옛문서.hwp", "hwp", 20, "F0OLDHWP01"))
    _canonical(
        root,
        file_id="F0OLDHWP01",
        name="옛문서.hwp",
        text="옛 직접 변환 본문",
        when=HWP_AT,
        filetype="hwp",
    )
    (day,) = cd.collect_channel_days(root, WS, CH)
    assert day.attachments == () and day.source_attachments == ()


def test_attachment_text_is_capped_per_file_and_per_day(tmp_path, monkeypatch):
    monkeypatch.setattr(cd, "ATTACHMENT_EXCERPT_CHARS", 50)
    monkeypatch.setattr(cd, "ATTACHMENTS_DAY_MAX_CHARS", 80)
    root = tmp_path / "archive"
    _ingest(root, HWP_AT, "공유")
    for i in range(3):
        _canonical(
            root,
            file_id=f"F0CAP0000{i}",
            name=f"문서{i}.pdf",
            text="가" * 100,
            when=datetime(2026, 11, 10, 1, i, tzinfo=UTC),
        )
    (day,) = cd.collect_channel_days(root, WS, CH)
    assert [len(t) for _, t in day.attachments] == [50, 30, 0]
    assert len(day.source_attachments) == 3  # 지문에는 셋 다 든다


def _old_revision(day: cd.DayInput, model: str) -> str:
    """2026-12-09.1 판의 지문 식 그대로."""
    payload = {
        "workspace": day.workspace,
        "channel_id": day.channel_id,
        "day": day.day.isoformat(),
        "files": sorted((f.path, f.sha256) for f in day.source_files),
        "attachments": sorted((a.file_id, a.revision, a.sha256) for a in day.source_attachments),
        "prompt": cd.PROMPT_REVISION,
        "model": model,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def test_only_days_with_attachments_get_a_new_fingerprint(tmp_path):
    root = tmp_path / "archive"
    _ingest(root, datetime(2026, 11, 9, 1, 0, tzinfo=UTC), "첨부 없는 날")
    _ingest(root, HWP_AT, _marker("규정안.hwpx", "hwpx", 103, HWP_ID))
    plain, attached = cd.collect_channel_days(root, WS, CH)
    assert not cd.has_attachments(plain) and cd.has_attachments(attached)
    assert cd.revision(plain, model="m") == _old_revision(plain, "m")  # 다시 만들지 않는다
    assert cd.revision(attached, model="m") != _old_revision(attached, "m")
    assert cd.prompt_label(plain) == cd.PROMPT_REVISION
    assert cd.prompt_label(attached).endswith(f"+att:{cd.ATTACHMENT_RULES_REVISION}")


def test_week_merge_renumbers_attachment_marks(tmp_path):
    root = tmp_path / "archive"
    for d, fid in ((10, "F0WEEK0001"), (11, "F0WEEK0002")):
        when = datetime(2026, 11, d, 1, 0, tzinfo=UTC)
        _ingest(root, when, f"[첨부:변환] 보고{d}.pdf (pdf, 5KB) · id:{fid}")
        _canonical(root, file_id=fid, name=f"보고{d}.pdf", text=f"본문 {d}", when=when)
    days = cd.collect_channel_days(root, WS, CH)
    assert [d.lines[0].rsplit(" ", 1)[-1] for d in days] == ["[A1]", "[A1]"]
    merged = week.merge_week(days, date(2026, 11, 9))
    assert merged.lines[1].endswith("→ 본문 [A2]") and merged.attachments[1][1] == "본문 11"


DAY = cd.DayInput(
    workspace=WS,
    channel_id=CH,
    channel=CHANNEL,
    day=date(2026, 12, 15),
    lines=(
        "10:00 담당자: [첨부:변환앱위임] 규정안.hwpx → 본문 [A1]",
        "10:05 담당자: 서버 용량 2TB 증설 예정",
    ),
    attachments=(("규정안.pdf — 규정안.hwpx 의 변환본", "제2조 정원 12명"),),
    line_refs=(),
)


def _sections(items):
    return json.dumps({"body": "규정안 공유", "terms": [], "sections": items}, ensure_ascii=False)


def test_file_metadata_items_are_dropped_but_business_figures_stay():
    raw = _sections(
        {
            "figures": [
                {"text": "규정안.hwpx 파일 크기 103KB", "lines": ["L1"]},
                {"text": "규정안 정원 12명", "lines": ["A1", "L1"]},
                {"text": "서버 용량 2TB 증설 예정", "lines": ["L2"]},
            ],
            "important": [
                {"text": "문서 형식 hwpx (MIME application/haansofthwpx)", "lines": ["L1"]}
            ],
        }
    )
    draft, code = build.check_output(raw, cd.render_input(DAY).text, DAY)
    assert code == ""
    assert [i.text for i in draft.sections["figures"]] == [
        "규정안 정원 12명",
        "서버 용량 2TB 증설 예정",
    ]
    assert "important" not in draft.sections
    assert draft.dropped_items.count(build.DROP_FILE_META) == 2


def test_prompt_tells_the_model_to_summarize_documents_not_files():
    assert "→ 본문 [A번호]" in build.SYSTEM_PROMPT
    assert "파일 크기·용량·확장자·파일 형식·MIME" in build.SYSTEM_PROMPT
    assert "14. 같은 일이" in week.WEEK_PROMPT and "12. 파일 크기" in week.WEEK_PROMPT


def test_report_marks_items_that_rest_on_an_attachment():
    block = {
        "workspace": WS,
        "channelId": CH,
        "label": "[기획팀]경영계획수립",
        "items": [
            {
                "title": "중요사항",
                "text": "규정안 정원 12명",
                "day": "",
                "refs": [
                    {"kind": "attachment", "workspace": WS, "channel_id": CH, "file_id": PDF_ID}
                ],
            },
            {
                "title": "일정",
                "text": "검토 회의",
                "day": "2026-12-15",
                "refs": [{"kind": "archive_line", "document_path": "x/2026-12-15.md"}],
            },
        ],
    }
    text = rep.render_block(block)
    assert "규정안 정원 12명 (📎첨부 문서)" in text
    # 일일 보고는 항목 끝 날짜를 달지 않는다(2026-12-23) — 주간만 짧게 `12-15`
    assert "• [일정] 검토 회의\n" in text
    assert "검토 회의 (12-15)" in rep.render_block(block, kind="weekly")
    assert text.rstrip().endswith("📄채널 기록(2026-12-15), 📎첨부 문서")

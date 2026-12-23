"""출처의 첨부 표시 → 실제 원본 파일 링크 (2026-12-23 사용자 보고).

거는 것:
- 첨부를 근거로 문 digest 항목은 `📎<파일 permalink|파일 이름>` 으로 보인다(아이콘만 X)
- 파일 permalink 가 없으면 그 첨부가 붙었던 메시지 링크, 둘 다 없으면 옛 표시(`📎첨부 문서`)
- 링크 글자는 escape(`&<>`)·`|` 치환·PII 가림. Slack 밖 URL 은 링크로 쓰지 않는다
- HWP 는 링크하지 않는다(B-113 — rhwp PDF 가 정본)
- 다른 채널 좌표는 그 블록 채널 권한으로 거른 적이 없으므로 링크하지 않는다
- 일반 답변: 첨부 정본을 근거로 쓰면 출처에 원본 파일 링크. 채널 원문의 `[첨부:…] · id:F…` 줄도 링크

모든 이름·ID 는 합성 값이다.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from tybot import file_link
from tybot import org_report as rep
from tybot.answer import ATTACHMENT_RE, _attachment_source_links
from tybot.archive import attachment_doc
from tybot.archive import attachment_reader as reader
from tybot.archive.store import ArchiveDoc, RawLine, SearchHit

WS, CH = "mgmt", "C0SYN1"
PERMALINK = "https://example-ws.slack.com/files/U0SYN/F0SYN1/plan.pdf"


def canonical(root: Path, **over) -> attachment_doc.AttachmentDoc:
    base = {
        "workspace": WS,
        "channel_id": CH,
        "channel": "#팀-기획_abb110-경영계획수립",
        "file_id": "F0SYN1",
        "name": "사업계획(안).pdf",
        "revision": "rev000000001",
        "visibility": "private",
        "acl": frozenset({"#팀-기획_abb110-경영계획수립"}),
        "text": "합성 본문 한 줄",
        "conversion_state": attachment_doc.CONVERTED,
        "message_ts": "1765700000.000100",
        "permalink": PERMALINK,
        "filetype": "pdf",
        "sha256": "a" * 64,
        "staged_at": "2026-12-22T01:00:00+00:00",
    }
    doc = attachment_doc.AttachmentDoc(**(base | over))
    path = root / doc.relative_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(attachment_doc.render(doc), encoding="utf-8")
    return doc


def aref(file_id="F0SYN1", channel=CH, workspace=WS) -> dict:
    return {"kind": "attachment", "workspace": workspace, "channel_id": channel, "file_id": file_id}


# --- 링크 모양 ----------------------------------------------------------------


def test_link_text_is_escaped_and_cannot_break_the_link():
    got = file_link.render("a|b<c>&d.pdf", PERMALINK)
    assert got == f"📎<{PERMALINK}|a¦b&lt;c&gt;&amp;d.pdf>"


def test_only_slack_urls_become_links():
    assert file_link.render("x.pdf", "https://evil.example.com/files/F1") == ""
    assert file_link.render("x.pdf", "javascript:alert(1)") == ""
    assert file_link.render("x.pdf", "https://a.slack.com/files/F1|<!channel>") == ""


def test_message_link_is_the_fallback_and_hwp_is_never_linked():
    assert (
        file_link.best_link(
            name="a.pdf",
            filetype="pdf",
            permalink="",
            channel_id=CH,
            message_ts="1765700000.000100",
        )
        == f"https://slack.com/archives/{CH}/p1765700000000100"
    )
    assert (
        file_link.best_link(
            name="a.pdf", filetype="pdf", permalink="", channel_id=CH, message_ts=""
        )
        == ""
    )
    assert (
        file_link.best_link(
            name="a.hwp", filetype="hwp", permalink=PERMALINK, channel_id=CH, message_ts=""
        )
        == ""
    )


# --- 정본 좌표 → 링크 -----------------------------------------------------------


def test_lookup_reads_the_current_canonical(tmp_path):
    canonical(tmp_path)
    got = file_link.lookup(tmp_path, WS, CH, "F0SYN1")
    assert got == file_link.FileLink("사업계획(안).pdf", PERMALINK)
    # 정본이 없으면 링크 없음 — 지어내지 않는다
    assert file_link.lookup(tmp_path, WS, CH, "F0NONE") is None


def test_lookup_without_permalink_uses_the_message_and_skips_hwp(tmp_path):
    canonical(tmp_path, file_id="F0SYN2", permalink="")
    canonical(tmp_path, file_id="F0SYN3", name="옛 보고.hwp", filetype="hwp")
    assert file_link.lookup(tmp_path, WS, CH, "F0SYN2").url == (
        f"https://slack.com/archives/{CH}/p1765700000000100"
    )
    assert file_link.lookup(tmp_path, WS, CH, "F0SYN3") is None


def test_refs_of_another_channel_are_not_linked(tmp_path):
    canonical(tmp_path)
    canonical(tmp_path, channel_id="C0OTHER", file_id="F0SYN9")
    got = file_link.links_for_refs(
        tmp_path, [aref(), aref("F0SYN9", "C0OTHER")], workspace=WS, channel_id=CH
    )
    assert got == [{"name": "사업계획(안).pdf", "url": PERMALINK}]


# --- 보고 그리기 ------------------------------------------------------------------


class _Cur:
    def __init__(self, rows):
        self.rows = rows

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, *a):
        pass

    def fetchall(self):
        return self.rows


class _Conn:
    def __init__(self, rows):
        self.rows = rows

    def cursor(self):
        return _Cur(self.rows)


def _row(refs):
    return {
        "id": "d1",
        "workspace": WS,
        "channel_id": CH,
        "sections": {"achievements": [{"text": "사업계획 초안 완료", "refs": refs}]},
    }


def test_assemble_with_root_carries_file_links_and_render_links_them(tmp_path):
    canonical(tmp_path)
    channel = rep.OrgChannel(WS, CH, "[기획팀]경영계획수립", "ABB110")
    blocks, _ = rep.assemble(
        _Conn([_row([aref()])]), "daily", date(2026, 12, 22), [channel], root=tmp_path
    )
    item = blocks[0]["items"][0]
    assert item["files"] == [{"name": "사업계획(안).pdf", "url": PERMALINK}]
    text = rep.render_block(blocks[0])
    link = f"📎<{PERMALINK}|사업계획(안).pdf>"
    assert "사업계획 초안 완료 (📎" in text or link in text
    item_line, source_line = text.splitlines()[2], text.splitlines()[-1]
    assert link in item_line and link in source_line
    assert "📎첨부 문서" not in text


def test_old_items_without_coordinates_keep_the_plain_mark(tmp_path):
    channel = rep.OrgChannel(WS, CH, "[기획팀]경영계획수립", "ABB110")
    # 정본이 없다(옛 항목·삭제) — 링크 없이 옛 표시
    blocks, _ = rep.assemble(
        _Conn([_row([aref()])]), "daily", date(2026, 12, 22), [channel], root=tmp_path
    )
    assert "files" not in blocks[0]["items"][0]
    text = rep.render_block(blocks[0])
    assert "📎첨부 문서" in text and "<https://" not in text
    # root 없이 만든(배포 전) 블록도 같다
    blocks, _ = rep.assemble(_Conn([_row([aref()])]), "daily", date(2026, 12, 22), [channel])
    assert "📎첨부 문서" in rep.render_block(blocks[0])


def test_render_block_indents_items_under_the_channel():
    block = {
        "label": "[기획팀]경영계획수립",
        "channelId": CH,
        "items": [{"title": "성과", "text": "초안 완료", "day": "2026-12-22", "refs": [{}]}],
    }
    lines = rep.render_block(block, depth=1).strip("\n").splitlines()
    assert lines[0] == f"{rep.INDENT}*[기획팀]경영계획수립*"
    assert lines[1].startswith(rep.INDENT * 2 + "• [성과] 초안 완료")
    assert lines[2].startswith(rep.INDENT * 2 + "출처: ")


# --- 일반 답변 ------------------------------------------------------------------


def test_an_answer_that_used_a_canonical_attachment_links_the_original_file(tmp_path):
    doc = canonical(tmp_path)
    archived = reader.as_archive_doc(doc, tmp_path)
    assert archived.file_link == PERMALINK and archived.file_name == "사업계획(안).pdf"
    hit = SearchHit(archived, archived.raw_lines[0], 10)
    assert _attachment_source_links([hit, hit]) == [f"📎<{PERMALINK}|사업계획(안).pdf>"]


def test_a_canonical_without_any_coordinate_adds_no_link(tmp_path):
    doc = canonical(tmp_path, permalink="", message_ts="")
    archived = reader.as_archive_doc(doc, tmp_path)
    hit = SearchHit(archived, archived.raw_lines[0], 10)
    assert _attachment_source_links([hit]) == []


def test_new_archive_lines_with_a_file_id_tail_still_give_the_link(tmp_path):
    """`describe()` 는 2026-10 부터 끝에 ` · id:F…` 를 붙인다 — 정규식이 그 꼬리에서 실패했다."""
    line = "[첨부:변환] 보고서.xlsx (xlsx, 10KB) · <https://example.slack.com/files/F1|원본 파일> · id:F1"
    m = ATTACHMENT_RE.match(line)
    assert m and m.group("name") == "보고서.xlsx"
    marker = RawLine("2026-12-22 09:00", "사용자", line, 1)
    extracted = RawLine("2026-12-22 09:00", "사용자", "[첨부추출:보고서.xlsx] 합성 3억", 2)
    doc = ArchiveDoc(
        tmp_path / "doc.md",
        WS,
        "#업무",
        "private",
        frozenset({"#업무"}),
        frozenset(),
        None,
        channel_id=CH,
        raw_lines=[marker, extracted],
    )
    links = _attachment_source_links([SearchHit(doc, extracted, 10)])
    assert links == ["📎<https://example.slack.com/files/F1|보고서.xlsx>"]

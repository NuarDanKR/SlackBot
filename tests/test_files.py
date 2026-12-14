"""첨부 처리 — 텍스트만 본문 수집, 나머지는 목록만."""
from __future__ import annotations

import io
from unittest.mock import patch

import pytest

from tybot.archive.files import (
    DownloadError,
    SlackFile,
    bounded_file_lines,
    collection_excluded,
    download_bytes,
    download_text,
    file_lines,
)


def _f(name, filetype, size=2048, mime=""):
    return {
        "id": "F1",
        "name": name,
        "filetype": filetype,
        "size": size,
        "mimetype": mime,
        "url_private_download": "https://files.slack.com/x",
    }


class _Resp(io.BytesIO):
    def __init__(self, data: bytes, ctype: str = "text/plain"):
        super().__init__(data)
        self.headers = {"Content-Type": ctype}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def test_unconvertible_types_are_listed_only():
    """도면·이미지·압축 파일은 다운로드조차 하지 않고 목록만 남긴다.

    구형 엑셀(xls)은 2026-11-09 부터 변환 대상이라 이 목록에서 뺐다.
    """
    lines, warns = file_lines(
        [_f("도면.dwg", "dwg"), _f("사진.bmp", "bmp"), _f("묶음.zip", "zip")], "xoxb-t"
    )
    assert len(lines) == 3 and warns == []
    assert all("[첨부:미변환]" in ln for ln in lines)


def test_text_file_body_is_collected():
    payload = "첫 줄\n두 번째 줄\n".encode()
    with patch("tybot.archive.files.urlopen", return_value=_Resp(payload)):
        lines, warns = file_lines([_f("메모.txt", "txt")], "xoxb-t")
    assert warns == []
    assert lines[0].startswith("[첨부:본문 수집] 메모.txt")
    assert "[첨부본문:메모.txt] 첫 줄" in lines
    assert "[첨부본문:메모.txt] 두 번째 줄" in lines


def test_login_html_is_detected_as_failure():
    """files:read 가 없으면 Slack 은 로그인 페이지를 200 으로 준다 - 조용히 넘기면 안 된다."""
    html = b"<!DOCTYPE html>\n<html>login</html>"
    with patch("tybot.archive.files.urlopen", return_value=_Resp(html, "text/html")):
        lines, warns = file_lines([_f("메모.txt", "txt")], "xoxb-t")
    assert len(warns) == 1 and "files:read" in warns[0]
    assert lines == [lines[0]]  # 목록 줄은 남고 본문은 안 들어간다


def test_no_token_warns_without_crashing():
    lines, warns = file_lines([_f("메모.txt", "txt")], None)
    assert len(lines) == 1 and "토큰이 없어" in warns[0]


def test_document_is_converted_and_tagged():
    """업무 문서는 변환해서 넣고, 자동 변환본임을 표시한다."""
    from openpyxl import Workbook

    wb = Workbook()
    wb.active.title = "기성"
    wb.active.append(["항목", "금액"])
    wb.active.append(["김해외동 기성금", "3억 2천만원"])
    buf = io.BytesIO()
    wb.save(buf)

    with patch("tybot.archive.files.download_bytes", return_value=buf.getvalue()):
        lines, warns = file_lines([_f("원가.xlsx", "xlsx")], "xoxb-t")
    assert warns == []
    assert "[첨부:변환]" in lines[0]
    assert any(ln == "[첨부추출:원가.xlsx] [시트] 기성" for ln in lines)
    assert any("김해외동 기성금" in ln and "3억 2천만원" in ln for ln in lines)


def test_slack_binary_hwp_uses_the_filename_extension():
    file = SlackFile.from_event(_f("보고서.hwp", "binary"))

    assert file.filetype == "hwp"
    # 형식은 확장자로 바로잡지만 수집·변환 대상은 아니다(B-113).
    assert not file.is_convertible
    assert collection_excluded(file.filetype, file.name)


def test_failed_conversion_still_leaves_a_trace():
    """변환 실패해도 목록 줄은 남는다 - 「변환하지 못한 것」이 색인에 보이게."""
    with patch("tybot.archive.files.download_bytes", return_value=b"not a real xlsx"):
        lines, warns = file_lines([_f("깨진.xlsx", "xlsx")], "xoxb-t")
    assert len(lines) == 1 and "[첨부:미변환]" in lines[0]
    assert len(warns) == 1


def test_large_document_remains_convertible_without_a_size_limit():
    huge = _f("대용량.xlsx", "xlsx", size=50 * 1024 * 1024)
    file = SlackFile.from_event(huge)

    assert file.is_convertible


def test_a_21mb_field_presentation_is_convertible():
    file = SlackFile.from_event(_f("현황보고.pptx", "pptx", size=21_456 * 1024))

    assert file.is_convertible


def test_document_download_without_a_limit_reads_the_complete_response():
    payload = b"x" * 1024
    file = SlackFile.from_event(_f("large.pptx", "pptx", size=len(payload)))

    with patch("tybot.archive.files.urlopen", return_value=_Resp(payload)):
        assert download_bytes(file, "xoxb-t") == payload


def test_bounded_question_reader_enforces_actual_response_bytes():
    payload = b"x" * 6

    with patch("tybot.archive.files.urlopen", return_value=_Resp(payload)):
        got = bounded_file_lines(
            [_f("report.txt", "txt", size=1)],
            "xoxb-t",
            max_file_bytes=4,
            max_total_bytes=8,
        )

    assert got.lines == ()
    assert got.file_ids == ()
    assert got.limit_code == "file_size_exceeded"


def test_bounded_question_reader_counts_actual_bytes_across_files():
    payloads = [_Resp(b"abc"), _Resp(b"def")]

    with patch("tybot.archive.files.urlopen", side_effect=payloads):
        got = bounded_file_lines(
            [_f("one.txt", "txt", size=1), _f("two.txt", "txt", size=1)],
            "xoxb-t",
            max_file_bytes=5,
            max_total_bytes=5,
        )

    assert got.lines == ()
    assert got.file_ids == ()
    assert got.limit_code == "file_total_exceeded"


def test_limited_download_still_protects_non_document_callers():
    payload = b"x" * 11
    file = SlackFile.from_event(_f("canvas.txt", "txt", size=len(payload)))

    with patch("tybot.archive.files.urlopen", return_value=_Resp(payload)):
        with pytest.raises(DownloadError, match="제한 초과"):
            download_bytes(file, "xoxb-t", 10)


def test_long_text_folds_the_middle_not_the_tail(monkeypatch):
    """예전에는 앞 200줄만 남겼다. csv 의 합계는 마지막 줄에 있다."""
    import tybot.archive.files as fl

    monkeypatch.setattr(fl, "MAX_TEXT_LINES", 10)
    monkeypatch.setattr(fl, "TEXT_FOLD_HEAD", 4)
    monkeypatch.setattr(fl, "TEXT_FOLD_TAIL", 3)
    payload = (("줄" + chr(10)) * 500 + "합계,19000").encode()

    with patch("tybot.archive.files.urlopen", return_value=_Resp(payload)):
        body = download_text(SlackFile.from_event(_f("큰파일.csv", "csv")), "xoxb-t")

    assert "가운데" in body and "생략" in body
    assert body.splitlines()[-1] == "합계,19000", "합계가 잘려 나갔다"


def test_missing_url_raises():
    f = SlackFile.from_event({"id": "F", "name": "x.txt", "filetype": "txt", "size": 1})
    try:
        download_text(f, "xoxb-t")
    except DownloadError as e:
        assert "다운로드 URL 없음" in str(e)
    else:
        raise AssertionError("예외가 나야 한다")


def test_one_bad_attachment_does_not_block_others():
    def side_effect(req, timeout=0):
        if "bad" in req.full_url:
            raise OSError("네트워크 오류")
        return _Resp(b"ok line\n")

    good = _f("좋음.txt", "txt")
    bad = _f("나쁨.txt", "txt")
    bad["url_private_download"] = "https://files.slack.com/bad"
    with patch("tybot.archive.files.urlopen", side_effect=side_effect):
        lines, warns = file_lines([bad, good], "xoxb-t")
    assert len(warns) == 1
    assert any(ln == "[첨부본문:좋음.txt] ok line" for ln in lines)

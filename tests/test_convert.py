"""문서 변환 — 실제 파일을 만들어 검증한다(모킹 아님)."""
from __future__ import annotations

import io
import sys
import types
import zipfile

import pytest

from tybot.archive import convert as cv
from tybot.archive.convert import ConvertError, can_convert, convert


@pytest.fixture
def without_external_converters(monkeypatch):
    """Keep basic-parser tests independent of tools installed on the test host."""

    def unavailable(*_args, **_kwargs):
        raise cv.ExternalConverterUnavailable("test fixture")

    monkeypatch.setattr(cv, "kordoc_lines", unavailable)
    monkeypatch.setattr(cv, "office_pdf_lines", unavailable)


def test_xlsx_keeps_sheet_and_row_structure():
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "기성내역"
    ws.append(["현장", "금액", "비고"])
    ws.append(["김해외동", "3억 2천만원", ""])
    ws2 = wb.create_sheet("요약")
    ws2.append(["합계", "3억 2천만원"])
    buf = io.BytesIO()
    wb.save(buf)

    lines = convert("xlsx", buf.getvalue())
    assert "[시트] 기성내역" in lines
    assert "| 현장 | 금액 | 비고 |" in lines
    assert "| --- | --- | --- |" in lines
    assert "| 김해외동 | 3억 2천만원 |  |" in lines
    assert "[시트] 요약" in lines  # 시트가 여러 개면 모두 나온다


def test_docx_paragraphs_and_tables(without_external_converters):
    import docx

    d = docx.Document()
    d.add_paragraph("착공일은 2026-03-01 이다")
    tbl = d.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "항목"
    tbl.cell(0, 1).text = "값"
    tbl.cell(1, 0).text = "기성금"
    tbl.cell(1, 1).text = "3억"
    buf = io.BytesIO()
    d.save(buf)

    lines = convert("docx", buf.getvalue())
    assert "착공일은 2026-03-01 이다" in lines
    assert "[표 1]" in lines
    assert "| 항목 | 값 |" in lines
    assert "| --- | --- |" in lines
    assert "| 기성금 | 3억 |" in lines


def test_pdf_layout_rows_become_a_markdown_table_but_prose_does_not():
    text = """태영건설 연도별 실적 추이

구 분        '25년        '26년(e)
매 출 액     19,012       13,810
영업 이익                  329

이 문장은  두 칸이 있어도 표의 연속 행이 아닙니다.
"""

    lines = cv._layout_markdown_lines(text)

    assert "태영건설 연도별 실적 추이" in lines
    assert "| 구 분 | '25년 | '26년(e) |" in lines
    assert "| --- | --- | --- |" in lines
    assert "| 매 출 액 | 19,012 | 13,810 |" in lines
    assert "| 영업 이익 |  | 329 |" in lines
    assert "이 문장은  두 칸이 있어도 표의 연속 행이 아닙니다." in lines


def test_markdown_table_escapes_pipes_and_keeps_empty_columns():
    assert cv._markdown_table([["항목", "", "비고"], ["A|B", "3", ""]]) == [
        "| 항목 |  | 비고 |",
        "| --- | --- | --- |",
        "| A\\|B | 3 |  |",
    ]


def test_pdf_requests_layout_preserving_text(monkeypatch):
    seen = []

    class Page:
        def extract_text(self, *, extraction_mode=None):
            seen.append(extraction_mode)
            return ("항목        금액\n매출        13,810\n" * 10)

    class Reader:
        is_encrypted = False

        def __init__(self, _stream):
            self.pages = [Page()]

    monkeypatch.setitem(sys.modules, "pypdf", types.SimpleNamespace(PdfReader=Reader))

    lines = convert("pdf", b"pdf")

    assert seen == ["layout"]
    assert "| 항목 | 금액 |" in lines


def test_pptx_slides(without_external_converters):
    from pptx import Presentation

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])
    slide.shapes.title.text = "주간 보고"
    buf = io.BytesIO()
    prs.save(buf)

    lines = convert("pptx", buf.getvalue())
    assert "[슬라이드 1]" in lines
    assert "주간 보고" in lines


def test_pdf_without_text_layer_is_refused(without_external_converters):
    """스캔본은 변환하지 않는다 - OCR 오류가 사실처럼 굳는 걸 막는다."""
    from pypdf import PdfWriter

    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    w.write(buf)

    with pytest.raises(ConvertError, match="텍스트 레이어 없음"):
        convert("pdf", buf.getvalue())


def test_hwpx_text_extraction():
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<hml xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph">'
        "<p><hp:t>착공 지연 사유</hp:t></p><p><hp:t>자재 수급 문제</hp:t></p></hml>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Contents/section0.xml", xml)
    # HWP/HWPX 는 수집 경로에서 변환하지 않는다(오너 결정 2026-12-14, B-113) — 입구가 막는다.
    with pytest.raises(ConvertError):
        convert("hwpx", buf.getvalue())
    # 형식 처리기 자체는 남아 있다(격리 워커·과거 정본 재검증용).
    lines = cv.convert_local("hwpx", buf.getvalue())
    assert any("착공 지연 사유" in ln for ln in lines)
    assert any("자재 수급 문제" in ln for ln in lines)


def test_hwpx_billion_laughs_is_refused(without_external_converters):
    """사용자가 올린 XML 이므로 엔티티 폭탄을 막아야 한다."""
    bomb = (
        '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
        '<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">'
        ']><hml><p><t>&lol2;</t></p></hml>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("Contents/section0.xml", bomb)
    # defusedxml 이 엔티티 선언 자체를 거부한다 → 텍스트를 못 찾고 실패
    with pytest.raises(ConvertError):
        convert("hwpx", buf.getvalue())


def test_old_hwp_binary_is_routed_to_the_external_converter(monkeypatch):
    import tybot.archive.convert as cv

    monkeypatch.setattr(cv, "kordoc_lines", lambda data, suffix: [f"{suffix}:{len(data)}"])

    # 수집 경로에서는 변환하지 않는다(B-113). 처리기는 격리 워커 입구(`convert_local`)에 남는다.
    assert not can_convert("hwp")
    with pytest.raises(ConvertError):
        convert("hwp", b"\xd0\xcf\x11\xe0binary")
    assert cv.convert_local("hwp", b"\xd0\xcf\x11\xe0binary") == ["hwp:10"]


def test_empty_file_refused():
    with pytest.raises(ConvertError, match="빈 파일"):
        convert("xlsx", b"")


def test_convertible_set():
    for ext in (
        "xlsx", "xlsm", "xls", "xlsb", "docx", "doc", "pptx", "ppt", "pdf",
        "png", "jpg", "jpeg", "webp",
    ):
        assert can_convert(ext)
    # xls·xlsb 는 2026-11-09 부터 LibreOffice → xlsx 경로로 변환한다.
    # HWP/HWPX 는 수집하지 않는다(B-113) — 근거는 rhwp PDF 다.
    for ext in ("gif", "dwg", "zip", "hwp", "hwpx"):
        assert not can_convert(ext)


def test_image_uses_local_ocr(monkeypatch):
    monkeypatch.setattr(
        cv,
        "kordoc_lines",
        lambda data, suffix, *, force_ocr=False: [f"{suffix}:{len(data)}:{force_ocr}"],
    )

    assert convert("png", b"image") == ["png:5:True"]


def test_large_sheet_folds_the_middle_not_the_tail(monkeypatch):
    """예전에는 앞 400줄만 남기고 뒤를 버렸다(2026-09-07 이전).

    표의 합계는 **뒤에** 있어서, 그러면 정작 사람이 묻는 값이 사라진다. 그런데도
    답변은 정상적으로 나가므로 「숫자를 못 읽는다」 로만 보였다.
    """
    from openpyxl import Workbook

    import tybot.archive.convert as cv

    monkeypatch.setattr(cv, "MAX_LINES", 10)
    monkeypatch.setattr(cv, "FOLD_HEAD", 4)
    monkeypatch.setattr(cv, "FOLD_TAIL", 3)
    wb = Workbook()
    for i in range(600):
        wb.active.append([f"행 {i}"])
    wb.active.append(["합계"])
    buf = io.BytesIO()
    wb.save(buf)

    lines = convert("xlsx", buf.getvalue())

    assert len(lines) <= 4 + 1 + 3 + 1  # 머리 + 접기표시 + 꼬리 + 시트머리
    assert any("가운데" in ln and "생략" in ln for ln in lines)
    assert any("합계" in line for line in lines[-3:]), f"합계가 잘려 나갔다: {lines[-3:]}"

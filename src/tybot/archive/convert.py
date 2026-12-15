"""첨부 문서 → 텍스트 변환.

실사용자가 올리는 건 xlsx·pdf·한글·워드·PPT 다. 개발자 텍스트 파일만 수집하면
맥락의 대부분을 놓친다. 그래서 변환한다 — 단 아래 규칙을 지킨다.

## 규칙
1. **변환본은 원문 라인으로 들어가되 `[첨부추출:파일명]` 로 표시한다.**
   사람이 "이건 자동 변환된 텍스트"임을 항상 알 수 있어야 한다.
2. **표는 구조를 살려 옮긴다**(시트명·행 단위). 요약·정리하지 않는다 — 그건 LLM 이 할 일이다.
3. **변환 실패는 조용히 넘기지 않는다.** 목록 줄은 남기고 경고를 올린다.
4. **OCR 결과는 변환 안내로 표시한다.** 금액·날짜·조문은 원본 확인이 필요하다.
   OCR 은 **쪽마다** 돌린다 — 문서를 통째로 돌리면 본문이 나와도 어느 쪽이
   읽혔는지 알 수 없고, 그 순간 「본문이 있다」 가 「다 읽었다」 로 둔갑한다.
5. 외부 변환기가 없으면 기본 파서로 내리거나 미변환 처리하고 경고를 남긴다.

## 지원
| 형식 | 방법 | 비고 |
|---|---|---|
| xlsx/xlsm | Hermes 유래 openpyxl 렌더러 | 표시값·표·시트·마스킹 메타 |
| xls/xlsb | LibreOffice 로 xlsx 변환 → xlsx 렌더러 | PDF 렌더 대신 표 구조 보존 |
| docx | kordoc, python-docx 폴백 | 문단 + 표 |
| pptx/ppt | LibreOffice PDF + kordoc | 시각 배치·이미지 OCR, 기본 텍스트 폴백 |
| pdf | pypdf + kordoc OCR | 글자 없는 쪽만 **쪽별로** OCR, 쪽 단위 coverage |
| hwpx | kordoc, 안전 XML 폴백 | 표·배치 우선, XML은 텍스트 폴백 |
| hwp(구형 바이너리) | kordoc | 미설치 시 명시적 실패 |
| png/jpg/jpeg/webp | kordoc OCR | 검색용 텍스트 + PII 검사 |
| 기타 이미지·도면 | 미변환 | 원본 흔적만 보존 |

## XML 안전
hwpx 는 사용자가 올린 zip 안의 XML 이다. 표준 파서는 외부 엔티티(XXE)와
엔티티 폭탄(billion laughs)에 취약하므로 `defusedxml` 로만 파싱한다.
없으면 변환하지 않는다(fail closed).
"""
from __future__ import annotations

import contextlib
import contextvars
import io
import logging
import os
import re
import zipfile
from dataclasses import dataclass

from . import pdf_page_images
from .external_convert import (
    ExternalConversionError,
    ExternalConverterUnavailable,
    failure_details,
    kordoc_lines,
    office_pdf_lines,
    office_to_xlsx,
    xlsx_lines,
)

logger = logging.getLogger("tybot.convert")


def _limit(name: str, default: int = 0) -> int:
    """상한 환경변수. **`0` 은 무제한이다.**

    기본이 무제한인 이유는 변환 손실이 되돌릴 수 없기 때문이다. 운영에서 한
    파일이 서버를 넘어뜨리면 그때 값을 건다 — 미리 걸어 두면 평소에 조용히
    자료가 사라지고, 사라진 줄도 모른다.
    """
    import os

    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        logger.warning("%s 값을 읽지 못해 무제한으로 둔다: %r", name, raw[:20])
        return 0


# 파일 하나에서 가져올 줄 수 상한.
#
# 400 이던 것을 올렸다(2026-09-07). 가정산서 같은 표는 수천 행이고 **뒤에 합계가
# 있어서**, 앞 400줄만 남으면 정작 필요한 값이 빠진다. 그런데도 답변은 정상적으로
# 나가므로 「숫자를 못 읽는다」 로만 보인다.
#
# 올려도 답변 프롬프트가 커지지 않는다 — 근거로 들어가는 것은 **검색이 고른 줄**
# 뿐이다(`AnswerEngine._max_hits`). 상한을 올리는 값은 「검색이 그 행을 찾을 수
# 있게 하는 것」 이고, 비용은 아카이브 크기와 색인이다.
# **변환 단계에서는 자르지 않는다**(2026-09-14 오너 결정).
#
# 여기서 자르면 **아카이브에 영구히 없어진다.** 답변 단계의 상한
# (`AnswerEngine._max_hits`·`MAX_EVIDENCE_CHARS`)과는 다르다 — 그쪽은 요청마다
# 다시 고르므로 손실이 아니고, 여기는 한 번 버리면 원본을 다시 올리기 전에는
# 되돌릴 수 없다.
#
# 회사 파일은 크다. 1,000행이 넘는 시트, 수백 쪽짜리 보고서가 보통이고, 그것을
# 잘라 넣으면 "봇이 숫자를 못 읽는다" 로 나타난다 — 실제로 그랬다.
#
# 상한은 **비상용으로만** 남긴다. `0` 이 기본이고 그 뜻은 무제한이다. 한 파일이
# 서버를 넘어뜨리는 상황이 실제로 생기면 그때 환경변수로 건다.
MAX_LINES = _limit("TYBOT_CONVERT_MAX_LINES")
# 줄 수와 별개로 문자 수도 묶는다. 한 셀에 긴 메모가 든 파일은 줄 수가 적어도
# 아카이브를 잡아먹는다. 텍스트 파일 상한(`files.MAX_TEXT_BYTES`)과 자릿수를 맞춘다.
MAX_TOTAL_CHARS = _limit("TYBOT_CONVERT_MAX_CHARS")
# 접을 때 남길 머리와 꼬리. **꼬리를 남기는 것이 핵심이다** — 표의 합계가 거기 있다.
FOLD_HEAD = _limit("TYBOT_CONVERT_FOLD_HEAD")
FOLD_TAIL = _limit("TYBOT_CONVERT_FOLD_TAIL")
# 셀 한 칸 길이. 긴 메모가 든 칸을 자르면 **그 칸의 뒷부분이 영영 없어진다.**
MAX_CELL = _limit("TYBOT_CONVERT_MAX_CELL")

# 한 PDF 에서 OCR 로 다시 읽어 볼 쪽 수 상한.
#
# 여기만 기본이 무제한이 아니다. 쪽별 OCR 은 비용이 쪽수에 비례하고, 쪽마다
# 외부 변환기 호출 하나에 120초 상한이 걸린다 — 500쪽 스캔본 하나가 변환기를
# 반나절 붙들 수 있다. 그래서 상한을 둔다.
#
# 다른 상한과 달리 **조용히 사라지지 않는다.** 상한에 걸린 쪽은 미확인으로
# 세고 `ocr_page_limit_reached` 플래그를 세운다 — 사람이 보고 올릴 수 있다.
# `0` 은 무제한이다.
MAX_PDF_OCR_PAGES = _limit("TYBOT_PDF_OCR_MAX_PAGES", 50)

# 텍스트 레이어에서 뽑은 글자가 이보다 적으면 스캔본일 수 있다고 본다.
# 머리글·쪽번호만 텍스트로 들어간 스캔 문서가 이 자리에 온다.
MIN_PDF_TEXT_CHARS = 200

CONVERTIBLE = {
    "xlsx", "xlsm", "xls", "xlsb", "docx", "doc", "pptx", "ppt", "pdf", "hwpx", "hwp",
}

#: 변환 로직의 판. **출력이 달라지는 변경마다 올린다.**
#:
#: 이 값이 정본 revision 에 들어간다(`attachment_doc.revision_for`). 안 올리면
#: 더 나은 변환기로 다시 읽어도 **같은 경로에 덮어쓰게** 되고, 그 변환본을 인용한
#: 답변의 출처를 눌렀을 때 인용된 문장이 없다.
CONVERTER_VERSION = "2"

#: 형식별 판 덮어쓰기. **그 형식의 출력이 실제로 달라졌을 때만** 적는다.
#:
#: 전역 판을 올리면 아무것도 안 바뀐 xlsx·docx 정본까지 한꺼번에 옛 판이 되고,
#: 재변환 큐가 멀쩡한 첨부 전부를 다시 읽는다. 바뀐 형식만 올린다.
#:
#: - `pdf` 3: 쪽별 OCR 로 처리 범위를 검증한다(2026-10-15). 같은 파일에서 나오는
#:   줄도 coverage 도 판 2 와 다르므로 **판 2 의 정본을 덮으면 안 된다.**
#: - `pdf` 4: 글자가 있는 쪽의 큰 이미지도 미해독으로 기록한다. 같은 본문이어도
#:   완료 여부가 달라져 정본을 같은 revision 에 덮어쓸 수 없다.
_FORMAT_CONVERTER_VERSIONS = {"pdf": "4"}


def converter_version(filetype: str) -> str:
    """이 형식 변환기의 판. 형식별 덮어쓰기가 없으면 전역 판이다."""
    return _FORMAT_CONVERTER_VERSIONS.get((filetype or "").strip().lower(), CONVERTER_VERSION)


def config_snapshot(filetype: str = "") -> dict:
    """출력을 바꾸는 설정들. **revision 에 들어간다.**

    상한을 올리면 같은 파일에서 더 많은 줄이 나온다 — 그건 다른 변환본이다.
    설정을 revision 에서 빼면 그 차이가 같은 경로에 겹쳐 쓰이고, 옛 답변의
    출처가 조용히 달라진다.

    한 형식에만 듣는 설정은 **그 형식일 때만** 넣는다. 전역에 넣으면 그 값을
    건드린 적도 없는 형식의 config 해시까지 달라져, 멀쩡한 정본이 옛 판이 된다.
    """
    snapshot = {
        "max_lines": MAX_LINES,
        "max_total_chars": MAX_TOTAL_CHARS,
        "fold_head": FOLD_HEAD,
        "fold_tail": FOLD_TAIL,
        "max_cell": MAX_CELL,
    }
    if (filetype or "").strip().lower() == "pdf":
        snapshot["pdf_ocr_max_pages"] = MAX_PDF_OCR_PAGES
    return snapshot


def converter_name(filetype: str, flags=()) -> str:
    """어떤 변환기가 읽었나. **폴백은 다른 변환기다.**

    폴백은 정밀 변환과 동등하지 않다(설계 §6) — 글자는 나와도 도형·이미지 안의
    값은 안 나온다. 같은 이름으로 두면 나중에 정밀 변환이 성공했을 때 그 결과가
    폴백 결과와 같은 revision 이 되어 덮어쓴다.
    """
    kind = (filetype or "").strip().lower() or "unknown"
    return f"{kind}:fallback" if FALLBACK_CONVERTER in set(flags) else f"{kind}:primary"


def conversion_stamp(filetype: str, coverage=None, *, produced: bool) -> dict:
    """metadata 에 적을 **변환기 신원과 변환 시각.**

    최초 수집(`files.stage_attachments`)과 재변환(`drain_conversion_queue`·
    `convert_staged_attachments`)이 **같은 함수를 쓴다.** 한쪽만 적으면 재변환한
    첨부의 revision 이 옛 신원으로 계산되어 **같은 경로에 겹쳐 쓰이려 하고**,
    그 순간 writer 가 거절하거나(지금) 덮어쓴다(전에). 둘 다 사람이 모른다.

    `produced` 는 본문이 나왔나다. 안 나왔으면 변환 시각을 적지 않는다 — 실패한
    시도를 「이때 변환됨」 으로 적으면 최신 판정이 실패 쪽으로 기운다.
    """
    from datetime import UTC, datetime

    flags = tuple(getattr(coverage, "flags", ()) or ())
    stamp = {
        "converter_name": converter_name(filetype, flags),
        "converter_version": converter_version(filetype),
        "converter_config": config_snapshot(filetype),
    }
    if produced:
        stamp["converted_at"] = datetime.now(UTC).isoformat(timespec="seconds")
    return stamp


class ConvertError(RuntimeError):
    """변환 실패. 목록 줄은 남기고 경고로 올린다.

    `detail_code` 는 세부 원인 고정 코드(`external_convert.DETAIL_CODES`)다. 큐 재시도 정책의
    열쇠(`error_code`)는 바꾸지 않고 진단에만 쓴다(B-113 야간 점검).
    """

    def __init__(self, *args, detail_code: str = "") -> None:
        super().__init__(*args)
        self.detail_code = detail_code


def _clip(s: object) -> str:
    t = str(s).replace("\r", " ").replace("\n", " ").strip()
    if not MAX_CELL or len(t) <= MAX_CELL:
        return t
    _record("", flag=CELL_TRUNCATED)
    return t[:MAX_CELL] + "…"


def _markdown_cell(value: object) -> str:
    """Markdown 표 한 칸. 열 구분 문자는 본문으로 보존한다."""
    return _clip(value).replace("|", r"\|")


def _markdown_table(rows: list[list[str]]) -> list[str]:
    """구조가 확인된 행을 유효한 Markdown 표로 만든다."""
    if not rows:
        return []
    width = max(len(row) for row in rows)
    if width < 2:
        return [_markdown_cell(row[0]) for row in rows if row]

    def line(row: list[str]) -> str:
        padded = [*row, *([""] * (width - len(row)))]
        return "| " + " | ".join(_markdown_cell(value) for value in padded) + " |"

    return [line(rows[0]), line(["---"] * width), *(line(row) for row in rows[1:])]


def _layout_cells(line: str) -> list[tuple[int, str]] | None:
    """PDF 위치 보존 텍스트에서 열 간격이 분명한 행만 고른다."""
    if not line.strip() or line.lstrip().startswith("|"):
        return None
    cells = [
        (match.start(), match.group(0).strip())
        for match in re.finditer(r"\S(?:.*?\S)?(?=\s{2,}|$)", line.rstrip())
    ]
    if len(cells) < 2:
        return None
    return cells


def _layout_table(block: list[tuple[str, list[tuple[int, str]]]]) -> list[str]:
    """좌표가 비슷한 셀을 같은 열에 놓고 빈 중간 열을 보존한다."""
    anchors = [start for start, _text in max((cells for _raw, cells in block), key=len)]
    rows: list[list[str]] = []
    for _raw, cells in block:
        row = [""] * len(anchors)
        for start, text in cells:
            available = [i for i, value in enumerate(row) if not value]
            if not available:
                row.append(text)
                continue
            index = min(available, key=lambda i: abs(anchors[i] - start))
            row[index] = text
        rows.append(row)
    return _markdown_table(rows)


def _layout_markdown_lines(text: str) -> list[str]:
    """연속된 PDF 표 행만 Markdown 표로 바꾼다.

    후보가 한 행뿐이면 일반 문장일 수 있으므로 원문을 그대로 둔다.
    """
    out: list[str] = []
    block: list[tuple[str, list[tuple[int, str]]]] = []

    def flush() -> None:
        if len(block) >= 2:
            out.extend(_layout_table(block))
        else:
            out.extend(raw.strip() for raw, _cells in block if raw.strip())
        block.clear()

    for raw in text.splitlines():
        cells = _layout_cells(raw)
        if cells is not None:
            block.append((raw, cells))
            continue
        flush()
        if raw.strip():
            out.append(raw.strip())
    flush()
    return out


def _html_tables_to_markdown(lines: list[str]) -> list[str]:
    """정밀 XLSX 변환기의 HTML 표를 Markdown 표로 바꾼다."""
    from html.parser import HTMLParser

    class TableParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self.rows: list[list[str]] = []
            self.row: list[str] = []
            self.cell: list[str] | None = None

        def handle_starttag(self, tag: str, _attrs) -> None:
            if tag in {"td", "th"}:
                self.cell = []

        def handle_data(self, data: str) -> None:
            if self.cell is not None:
                self.cell.append(data)

        def handle_endtag(self, tag: str) -> None:
            if tag in {"td", "th"} and self.cell is not None:
                self.row.append("".join(self.cell).strip())
                self.cell = None
            elif tag == "tr" and self.row:
                self.rows.append(self.row)
                self.row = []

    out: list[str] = []
    table: list[str] = []
    for line in lines:
        if line.strip() == "<table>":
            table = [line]
            continue
        if table:
            table.append(line)
            if line.strip() == "</table>":
                parser = TableParser()
                parser.feed("\n".join(table))
                out.extend(_markdown_table(parser.rows))
                table = []
            continue
        out.append(line)
    # 닫히지 않은 표를 조용히 버리지 않는다. 변환기 출력 그대로 남겨 조사한다.
    out.extend(table)
    return out


def _finish(lines: list[str]) -> list[str]:
    """상한을 넘으면 **가운데를 접는다.** 뒤를 자르지 않는다.

    표는 머리(헤더)와 꼬리(합계)가 둘 다 필요하다. 앞에서 잘라 내면 헤더는 남고
    합계가 사라지는데, 사람이 묻는 값은 대개 합계다.
    """
    lines = [ln for ln in lines if ln.strip()]
    total = len(lines)
    if MAX_LINES and total > MAX_LINES:
        # 접은 것도 **덜 읽은 것**이다. 어느 형식이든 여기를 지나므로
        # 한 자리에서 남긴다.
        _record("", flag=LINE_LIMIT_REACHED)
        dropped = total - FOLD_HEAD - FOLD_TAIL
        lines = [
            *lines[:FOLD_HEAD],
            f"…(가운데 {dropped}줄 생략, 총 {total}줄)",
            *lines[-FOLD_TAIL:],
        ]

    # 문자 수 상한. **기본은 무제한** — 걸면 뒤가 통째로 사라진다.
    if not MAX_TOTAL_CHARS:
        return lines
    used = 0
    head: list[str] = []
    for line in lines:
        if used + len(line) > MAX_TOTAL_CHARS:
            _record("", flag=CHAR_LIMIT_REACHED)
            head.append(f"…(문자 수 상한 {MAX_TOTAL_CHARS:,}자 도달, 이후 생략)")
            break
        head.append(line)
        used += len(line)
    return head


def _sheet_rows(wb) -> dict[str, tuple[list[tuple[int, list[str]]], int]]:
    """시트별로 (남긴 행, 전체 행 수).

    **기본은 전부 남긴다**(2026-09-14). 상한을 걸면 그 시트의 가운데가 아카이브에
    영영 없어지고, 사람이 묻는 값이 하필 거기 있으면 「자료가 없다」 로 답한다.

    상한을 걸었을 때만 머리와 꼬리를 남긴다. **꼬리가 핵심이다** — 표의 합계가
    거기 있다. 앞에서 상한에 걸려 멈추면 합계를 아예 못 읽는다(2026-09-07 실측).

    행마다 절대 위치를 함께 준다 — 수식 폴백이 같은 칸끼리 맞추려면 위치가 필요하다.
    빈 셀은 빈 문자열로 남겨 자리를 지킨다.
    """
    from collections import deque

    out: dict[str, tuple[list[tuple[int, list[str]]], int]] = {}
    for ws in wb.worksheets:
        head: list[tuple[int, list[str]]] = []
        # `maxlen=0` 은 **전부 버린다.** 무제한을 0 으로 쓰는 우리 규칙과 뜻이
        # 정반대라, 상한이 없을 때는 큐를 쓰지 않는다.
        tail: deque[tuple[int, list[str]]] | None = (
            deque(maxlen=FOLD_TAIL) if FOLD_TAIL else None
        )
        total = 0
        for index, row in enumerate(ws.iter_rows(values_only=True)):
            cells = [_clip(c) if c is not None else "" for c in row]
            if not any(cells):
                continue
            total += 1
            if not FOLD_HEAD or len(head) < FOLD_HEAD:
                head.append((index, cells))
            elif tail is not None:
                tail.append((index, cells))
        picked = head
        if tail:
            last = head[-1][0] if head else -1
            picked = head + [item for item in tail if item[0] > last]
        out[ws.title] = (picked, total)
    return out

def _xlsx_basic(data: bytes) -> list[str]:
    """엑셀 → 텍스트. **수식이 있는 칸을 비워 두지 않는다.**

    `data_only=True` 는 openpyxl 이 **저장 시 캐시된 값**을 준다. 파일이 계산 없이
    저장됐으면(스크립트 생성·일부 도구) 그 값이 `None` 이고, 그러면 합계 행이
    이름만 남는다 — `합계 | | ` 가 아니라 그냥 `합계` 로. 실제로 그랬다(2026-09-07):
    금액과 비율이 통째로 사라져 「표 인식 실패」 로 보였다.

    그래서 값이 빈 칸이 있으면 **수식을 한 번 더 읽어** 그 자리에 넣는다.
    `=SUM(B2:B120)` 은 값이 아니지만, 무엇을 계산하는 칸인지는 알려 준다 —
    빈칸보다 낫고, 값처럼 보이지도 않는다.

    값이 충분히 나온 파일은 두 번째 읽기를 하지 않는다(평소에는 비용이 없다).
    """
    try:
        from openpyxl import load_workbook
    except ImportError as e:
        raise ConvertError(
            "openpyxl 미설치 - pip install openpyxl", detail_code="dependency_missing"
        ) from e

    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        values = _sheet_rows(wb)
        has_macro = bool(getattr(wb, "vba_archive", None))
    finally:
        wb.close()

    blanks = sum(
        1
        for rows, _ in values.values()
        for _, row in rows
        for cell in row
        if not cell
    )
    formulas: dict[str, list[list[str]]] = {}
    if blanks:
        wb2 = load_workbook(io.BytesIO(data), read_only=True, data_only=False)
        try:
            formulas = _sheet_rows(wb2)
        finally:
            wb2.close()

    out: list[str] = []
    # **시트와 행을 센다.** 가운데를 접은 표는 「전부 읽었다」 가 아니다 —
    # 사람이 묻는 값이 하필 접힌 자리에 있으면 「자료가 없다」 로 답하게 된다.
    _record("sheet", total=len(values), converted=len(values))
    for title, (rows, total) in values.items():
        if total > len(rows):
            _record("", flag=ROW_LIMIT_REACHED)
        out.append(f"[시트] {title}")
        source = dict(formulas.get(title, ([], 0))[0])
        shown = 0
        previous = -1
        table_rows: list[list[str]] = []
        for index, row in rows:
            if FOLD_HEAD and previous >= 0 and index > previous + 1 and shown >= FOLD_HEAD:
                # 가운데를 접었다는 사실을 그 자리에 남긴다. 뒤에 오는 것이 꼬리다.
                out.extend(_markdown_table(table_rows))
                table_rows.clear()
                out.append(f"…(가운데 {total - len(rows)}줄 생략, 총 {total}줄)")
            previous = index
            shown += 1
            raw_row = source.get(index, [])
            cells: list[str] = []
            for j, cell in enumerate(row):
                if cell:
                    cells.append(cell)
                    continue
                raw = raw_row[j] if j < len(raw_row) else ""
                # 수식만 채운다. 원래 빈 칸은 그대로 비워 둔다.
                if raw.startswith("="):
                    cells.append(raw)
                else:
                    cells.append("")
            while cells and not cells[-1]:
                cells.pop()
            if cells:
                table_rows.append(cells)
        out.extend(_markdown_table(table_rows))
    if has_macro:
        # **매크로 코드는 넣지 않는다.** 코드는 사실이 아니고, 근거로 쓰이면
        # 「그렇게 계산하기로 되어 있다」 를 「그렇게 계산됐다」 로 읽게 된다.
        # 있다는 사실만 남긴다 — 사람이 원본을 봐야 한다는 신호다.
        out.append("[안내] 이 파일에는 매크로가 있습니다. 계산 로직은 원본을 확인하세요.")
    return _finish(out)


def _xlsx(data: bytes) -> list[str]:
    """Use the Hermes-derived renderer; retain the old parser as an explicit fallback."""
    try:
        return _finish(_html_tables_to_markdown(xlsx_lines(data)))
    except (ExternalConverterUnavailable, ExternalConversionError) as exc:
        logger.warning("Excel 정밀 변환기를 쓰지 못해 기본 변환으로 전환: %s", exc)
        return [f"[변환 안내] 정밀 표 변환 미사용: {exc}", *_xlsx_basic(data)]

def _docx_basic(data: bytes) -> list[str]:
    try:
        import docx
    except ImportError as e:
        raise ConvertError(
            "python-docx 미설치 - pip install python-docx", detail_code="dependency_missing"
        ) from e

    d = docx.Document(io.BytesIO(data))
    out = [_clip(p.text) for p in d.paragraphs if p.text.strip()]
    for ti, table in enumerate(d.tables, 1):
        out.append(f"[표 {ti}]")
        rows = [[_clip(c.text) for c in row.cells] for row in table.rows]
        out.extend(_markdown_table([row for row in rows if any(row)]))
    return _finish(out)


def _pptx_basic(data: bytes) -> list[str]:
    try:
        from pptx import Presentation
    except ImportError as e:
        raise ConvertError(
            "python-pptx 미설치 - pip install python-pptx", detail_code="dependency_missing"
        ) from e

    prs = Presentation(io.BytesIO(data))
    out: list[str] = []
    slides = list(prs.slides)
    empty: list[int] = []
    for i, slide in enumerate(slides, 1):
        before = len(out)
        out.append(f"[슬라이드 {i}]")
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False):
                for p in shape.text_frame.paragraphs:
                    txt = "".join(r.text for r in p.runs).strip()
                    if txt:
                        out.append(_clip(txt))
            if getattr(shape, "has_table", False):
                rows = [[_clip(c.text) for c in row.cells] for row in shape.table.rows]
                out.extend(_markdown_table([row for row in rows if any(row)]))
        if len(out) == before + 1:
            # 머리줄만 남았다 = 글자를 하나도 못 읽었다. **그림만 있는
            # 슬라이드는 읽은 것으로 세지 않는다** — 그 그림이 표일 수 있다.
            empty.append(i)
    _record(
        "slide",
        total=len(slides),
        converted=len(slides) - len(empty),
        missing=tuple(empty),
    )
    return _finish(out)


def _docx(data: bytes) -> list[str]:
    try:
        return _finish(kordoc_lines(data, "docx"))
    except (ExternalConverterUnavailable, ExternalConversionError) as exc:
        logger.warning("DOCX 정밀 변환기를 쓰지 못해 기본 변환으로 전환: %s", exc)
        _record("", flag=FALLBACK_CONVERTER)
        return [f"[변환 안내] 문서 내 이미지 미해석: {exc}", *_docx_basic(data)]


def _pptx(data: bytes) -> list[str]:
    try:
        return _finish(office_pdf_lines(data, "pptx"))
    except (ExternalConverterUnavailable, ExternalConversionError) as exc:
        logger.warning("PPTX 시각 변환기를 쓰지 못해 기본 변환으로 전환: %s", exc)
        # 폴백은 정밀 변환과 **동등하지 않다**(설계 §6). 글자는 나와도 도형·
        # 이미지 안의 값은 안 나온다 — 그걸 성공으로 닫으면 사람은 전부 본 줄 안다.
        _record("", flag=FALLBACK_CONVERTER)
        return [f"[변환 안내] 슬라이드 이미지·도형 미해석: {exc}", *_pptx_basic(data)]


#: kordoc 이 OCR 결과 맨 위에 붙이는 안내. 쪽마다 부르면 쪽마다 붙으므로
#: 떼어 내고 문서 맨 위에 한 번만 남긴다.
OCR_NOTICE = "[변환 안내] OCR 사용 - 금액·날짜·조문은 원본 확인 필요"


def _pdf_text_layer(reader) -> tuple[dict[int, list[str]], list[int]]:
    """쪽마다 텍스트 레이어를 읽는다. `(쪽번호→줄, 글자를 못 얻은 쪽)`.

    한 쪽이 실패해도 전체를 막지 않는 것은 맞지만, 그 사실을 아무 데도 안 남기면
    3쪽만 읽은 10쪽 문서가 「성공」 이 된다.
    """
    text: dict[int, list[str]] = {}
    unread: list[int] = []
    for number, page in enumerate(reader.pages, 1):
        try:
            try:
                raw = page.extract_text(extraction_mode="layout") or ""
            except TypeError:
                # 구형 pypdf 에서는 위치 보존 모드가 없다. 기존 텍스트 추출로
                # 내리되, 없는 열 위치를 추측해 만들지는 않는다.
                raw = page.extract_text() or ""
        except Exception:  # noqa: BLE001 - 한 페이지 실패가 전체를 막지 않는다
            unread.append(number)
            continue
        lines = _layout_markdown_lines(raw)
        if lines:
            text[number] = lines
        else:
            # 글자가 없는 쪽. 그림만 있는 쪽일 수도, 추출이 실패한 것일 수도
            # 있다 — **어느 쪽인지 모르므로 읽었다고 세지 않는다.**
            unread.append(number)
    return text, unread


def _ocr_pdf_page(reader, number: int) -> list[str]:
    """그 쪽만 떼어 내 OCR 한다.

    **문서를 통째로 OCR 하면 어느 쪽이 읽혔는지 알 수 없다.** 2,543자가 나왔다는
    사실은 3쪽을 다 읽었다는 뜻이 아니다. 그걸 성공으로 닫으면 사람은 안 읽힌
    쪽까지 본 줄 알고, 거기 없는 내용을 「없다」 고 답하게 된다 — 서버에서 실제로
    기본 추출 0/3쪽 · OCR 본문 2,543자가 함께 나왔다(2026-10-15).
    """
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_page(reader.pages[number - 1])
    buf = io.BytesIO()
    writer.write(buf)
    lines = kordoc_lines(buf.getvalue(), "pdf", force_ocr=True)
    return [line for line in lines if line.strip() != OCR_NOTICE]


def _pdf(data: bytes) -> list[str]:
    try:
        from pypdf import PdfReader
    except ImportError as e:
        raise ConvertError("pypdf 미설치 - pip install pypdf", detail_code="dependency_missing") from e

    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception as e:
        raise ConvertError("PDF 구조를 읽지 못했다", detail_code="pdf_unreadable") from e
    if getattr(reader, "is_encrypted", False):
        raise ConvertError("암호가 걸린 PDF - 변환하지 않음", detail_code="pdf_encrypted")

    total_pages = len(reader.pages)
    text, unread = _pdf_text_layer(reader)

    # 문서 전체 글자가 너무 적으면 텍스트 레이어가 머리글뿐인 스캔본일 수 있다.
    # 그때는 글자가 나온 쪽도 다시 본다 — 단 **쪽 단위로** 본다.
    extracted_chars = sum(len(line) for lines in text.values() for line in lines)
    thin = extracted_chars < MIN_PDF_TEXT_CHARS
    targets = sorted(set(unread) | (set(text) if thin else set()))
    required_ocr = set(targets)
    over_limit: list[int] = []
    if MAX_PDF_OCR_PAGES and len(targets) > MAX_PDF_OCR_PAGES:
        targets, over_limit = targets[:MAX_PDF_OCR_PAGES], targets[MAX_PDF_OCR_PAGES:]

    ocr: dict[int, list[str]] = {}
    ocr_unavailable = ""
    for number in targets:
        try:
            lines = _ocr_pdf_page(reader, number)
        except ExternalConverterUnavailable as exc:
            # 변환기가 이 서버에 없다. 남은 쪽도 결과가 같으므로 더 부르지 않는다.
            ocr_unavailable = str(exc)
            break
        except Exception as exc:  # noqa: BLE001 - 한 쪽 실패가 전체를 막지 않는다
            logger.warning("PDF %d쪽 OCR 실패 code=%s", number, failure_details(exc)[0])
            continue
        if lines:
            ocr[number] = lines

    # **글자가 나온 쪽도 그림을 센다.** 문단 두 줄이 나왔다는 이유로 스캔해 붙인
    # 표가 있는 쪽을 「다 읽음」 으로 닫으면, 그 표는 아무 데도 안 남고 그 쪽은
    # 다시 보지도 않는다(B-80).
    #
    # OCR 을 돌린 쪽은 여기서 빼지 않는다 — OCR 이 그림 안의 글자를 읽었는지는
    # 그 결과가 비었는지로만 알 수 있고, 표 구조는 어차피 못 살린다.
    census = pdf_page_images.inspect(data)
    scan_failed = [
        number for number in range(1, total_pages + 1)
        if number not in census or not census[number].inspected
    ]

    out: list[str] = []
    read_pages: list[int] = []
    missing_pages: list[int] = []
    unverified_pages: list[int] = []
    for number in range(1, total_pages + 1):
        # OCR 을 돌린 쪽은 OCR 결과를 쓴다. 실패했으면 텍스트 레이어가 남는다.
        lines = ocr.get(number) or text.get(number) or []
        if not lines:
            missing_pages.append(number)
            continue
        out.append(f"[{number}쪽]")
        out.extend(lines)
        # 표시 줄만 있는 쪽은 **읽은 쪽이 아니다**(설계 §5). 줄 자체는 남긴다.
        verified = _has_body(lines) and (
            number not in required_ocr or _has_body(ocr.get(number) or [])
        )
        if not verified:
            missing_pages.append(number)
            continue
        if pdf_page_images.image_heavy(census.get(number) or pdf_page_images.PageImages(number)):
            # 글자는 읽었다. **그림 안은 모른다** — 읽은 쪽으로 세지 않는다.
            unverified_pages.append(number)
            continue
        read_pages.append(number)

    _record(
        "page",
        total=total_pages,
        converted=len(read_pages),
        missing=tuple(missing_pages),
        unverified=tuple(unverified_pages),
    )
    if unverified_pages:
        _record("", flag=IMAGE_CONTENT_UNREAD)
    if scan_failed:
        # 조사를 못 한 쪽이 있다. **「그림이 없다」 고 말할 수 없다.**
        _record("", flag=IMAGE_SCAN_FAILED)
    if ocr_unavailable:
        # 다시 봐야 할 쪽이 있는데 OCR 을 못 썼다. 읽은 것이 원본의 전부라고
        # 말할 수 없다.
        _record("", flag=OCR_UNAVAILABLE)
    if over_limit:
        _record("", flag=OCR_PAGE_LIMIT_REACHED)

    if not out:
        if ocr_unavailable:
            raise ConvertError(
                f"텍스트 레이어 없음 - OCR 변환기 미설치: {ocr_unavailable}",
                detail_code="ocr_unavailable",
            )
        raise ConvertError(
            "스캔 PDF OCR 실패: 어느 쪽에서도 본문을 얻지 못했다", detail_code="no_text_extracted"
        )

    # 안내 줄은 본문이 있을 때만 붙인다 — 안내만 남으면 그것이 본문으로 보인다.
    if over_limit:
        out.insert(0, f"[변환 안내] OCR 상한 {MAX_PDF_OCR_PAGES}쪽 도달 - {len(over_limit)}쪽 미시도")
    if ocr_unavailable:
        out.insert(0, f"[변환 안내] 이미지 본문 OCR 미사용: {ocr_unavailable}")
    if unverified_pages:
        shown = ", ".join(str(n) for n in unverified_pages[:8])
        more = f" 외 {len(unverified_pages) - 8}" if len(unverified_pages) > 8 else ""
        out.insert(0, f"[변환 안내] 그림 안을 읽지 못한 쪽: {shown}{more}")
    if ocr:
        out.insert(0, OCR_NOTICE)
    return _finish(out)


HWPX_TEXT_TAGS = ("t", "char")


def _hwpx_basic(data: bytes) -> list[str]:
    """hwpx 는 zip + XML 이다. 텍스트 노드만 순서대로 뽑는다.

    파싱은 defusedxml 로만 한다 - 사용자가 올린 XML 이므로 XXE·엔티티 폭탄 대상이다.
    """
    try:
        from defusedxml.common import DefusedXmlException
        from defusedxml.ElementTree import ParseError, fromstring
    except ImportError as e:
        raise ConvertError(
            "defusedxml 미설치 - 사용자 XML 을 표준 파서로 열지 않는다. pip install defusedxml",
            detail_code="dependency_missing",
        ) from e

    out: list[str] = []
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = [n for n in z.namelist() if n.startswith("Contents/") and n.endswith(".xml")]
            if not names:
                raise ConvertError("hwpx 구조가 예상과 다르다", detail_code="structure_invalid")
            for name in sorted(names):
                try:
                    root = fromstring(z.read(name))
                except ParseError:
                    continue
                except DefusedXmlException as e:
                    # 외부 엔티티·엔티티 폭탄 등. 방어했다는 사실을 남기고 파일 전체를 거부한다.
                    logger.warning("악성 XML 구조 감지 - 변환 거부: %s", e)
                    raise ConvertError(
                        f"안전하지 않은 XML 구조: {e.__class__.__name__}",
                        detail_code="structure_invalid",
                    ) from e
                buf: list[str] = []
                for el in root.iter():
                    tag = el.tag.rsplit("}", 1)[-1]
                    if tag in HWPX_TEXT_TAGS and el.text and el.text.strip():
                        buf.append(el.text.strip())
                if buf:
                    joined = re.sub(r"\s{2,}", " ", " ".join(buf))
                    out.extend(_clip(ln) for ln in joined.split("\n"))
    except zipfile.BadZipFile as e:
        raise ConvertError(
            "hwpx 파일이 손상됐거나 구형 hwp 형식", detail_code="structure_invalid"
        ) from e
    if not out:
        raise ConvertError("hwpx 에서 텍스트를 찾지 못했다", detail_code="no_text_extracted")
    return _finish(out)


def _hwpx(data: bytes) -> list[str]:
    try:
        return _finish(kordoc_lines(data, "hwpx"))
    except (ExternalConverterUnavailable, ExternalConversionError) as exc:
        logger.warning("HWPX 정밀 변환기를 쓰지 못해 기본 변환으로 전환: %s", exc)
        _record("", flag=FALLBACK_CONVERTER)
        return [f"[변환 안내] HWPX 표·배치 단순화: {exc}", *_hwpx_basic(data)]


def _hwp(data: bytes) -> list[str]:
    try:
        return _finish(kordoc_lines(data, "hwp"))
    except (ExternalConverterUnavailable, ExternalConversionError) as exc:
        raise ConvertError(f"HWP 변환 실패: {exc}") from exc


def _image(data: bytes, suffix: str) -> list[str]:
    """이미지의 글자를 로컬 OCR로 추출한다.

    원본 이미지는 검색 아카이브에 넣지 않는다. 이 결과가 writer의 PII 검사를
    통과한 뒤에만 검색과 시각 질의 경로에서 사용할 수 있다.
    """
    try:
        return _finish(kordoc_lines(data, suffix, force_ocr=True))
    except (ExternalConverterUnavailable, ExternalConversionError) as exc:
        raise ConvertError(f"이미지 OCR 실패: {exc}") from exc


def _legacy_spreadsheet(data: bytes, suffix: str) -> list[str]:
    """구형 엑셀(xls·xlsb) — LibreOffice 로 xlsx 로 옮긴 뒤 xlsx 변환기로 읽는다.

    2026-11-06 첨부 진단: 자금팀 연간자금수지(.xlsb)·수금계획(.xls) 등이 「미지원」 으로
    남아 답변 근거가 되지 못했다. PDF 로 렌더하면 열이 쪽 경계에서 잘리므로 표 구조를
    살리는 xlsx 경로를 탄다.
    """
    try:
        converted = office_to_xlsx(data, suffix)
    except (ExternalConverterUnavailable, ExternalConversionError) as exc:
        raise ConvertError(f"{suffix.upper()} 변환 실패: {exc}") from exc
    return [f"[변환 안내] {suffix.upper()} 를 xlsx 로 옮겨 읽었습니다", *_xlsx(converted)]


def _legacy_office(data: bytes, suffix: str) -> list[str]:
    try:
        return _finish(office_pdf_lines(data, suffix))
    except (ExternalConverterUnavailable, ExternalConversionError) as exc:
        raise ConvertError(f"{suffix.upper()} 변환 실패: {exc}") from exc


_HANDLERS = {
    "xlsx": _xlsx, "xlsm": _xlsx,
    "xls": lambda data: _legacy_spreadsheet(data, "xls"),
    "xlsb": lambda data: _legacy_spreadsheet(data, "xlsb"),
    "docx": _docx, "doc": lambda data: _legacy_office(data, "doc"),
    "pptx": _pptx, "ppt": lambda data: _legacy_office(data, "ppt"),
    "pdf": _pdf,
    "hwpx": _hwpx, "hwp": _hwp,
    "png": lambda data: _image(data, "png"),
    "jpg": lambda data: _image(data, "jpg"),
    "jpeg": lambda data: _image(data, "jpeg"),
    "webp": lambda data: _image(data, "webp"),
}


# --- 얼마나 읽었나 (B-45 §5·§6) ----------------------------------------------
#
# **「본문이 나왔다」 와 「다 읽었다」 는 다르다.** 10쪽 PDF 에서 3쪽만 읽혀도 지금은
# 성공이고, 그 답에 우리 출처가 붙는다. 사람은 전부 본 줄 안다.
#
# 모르는 개수는 `None` 이다. **0 이나 100% 로 만들지 않는다** — 모르는 것을 안다고
# 적으면 그 숫자는 더 이상 근거가 아니다. 외부 변환기가 상세를 안 주면 `None` 이고,
# 그때는 `partial` 도 `succeeded` 도 단정하지 않는다.
_coverage: contextvars.ContextVar[Coverage | None] = contextvars.ContextVar(
    "tybot_convert_coverage", default=None
)

SUCCEEDED = "succeeded"
PARTIAL = "partial"
UNKNOWN = "unknown"

# 품질 플래그. 숫자로 표현 못 하는 손실을 이름으로 남긴다.
ROW_LIMIT_REACHED = "row_limit_reached"
LINE_LIMIT_REACHED = "line_limit_reached"
CELL_TRUNCATED = "cell_truncated"
CHAR_LIMIT_REACHED = "char_limit_reached"
# 정밀 변환기를 못 써서 기본 파서로 내려갔다. **동등하지 않다**(설계 §6) —
# 글자는 나와도 표·도형·이미지 안의 값은 안 나온다.
FALLBACK_CONVERTER = "fallback_converter"
# 렌더 과정에서 단위(슬라이드·쪽)가 줄었다. 원본에 있던 것이 산출물에 없다.
RENDER_LOST_UNITS = "render_lost_units"
OCR_UNAVAILABLE = "ocr_unavailable"
# 쪽별 OCR 상한에 걸려 **시도조차 못 한 쪽**이 있다. 읽을 수 없는 쪽과 다르다 —
# 상한을 올리거나 다시 돌리면 읽힐 수 있다.
OCR_PAGE_LIMIT_REACHED = "ocr_page_limit_reached"
# 글자는 나왔는데 그 쪽에 **큰 그림이 있어 그 안을 모른다.**
#
# 스캔해 붙인 표가 여기 들어온다. 전에는 문단 두 줄이 나왔다는 이유로 그 쪽이
# 「다 읽음」 이었고, 표는 아무 데도 안 남았다 — 그리고 그 쪽은 닫혀 있어서
# 다시 보지도 않았다(B-80 혼합 쪽).
IMAGE_CONTENT_UNREAD = "image_content_unread"
# 이미지 조사 자체가 실패했다. **「그림이 없다」 와 다르다.**
IMAGE_SCAN_FAILED = "image_scan_failed"
TITLE_ONLY = "title_only"


@dataclass
class Coverage:
    """이번 변환이 원본의 얼마를 읽었나.

    `unit` 은 세는 단위다(`page`·`sheet`). 셀 수 없는 형식에서는 빈 문자열이고
    개수도 `None` 이다 — HWP 처럼 외부 도구가 상세를 안 주는 경우다.
    """

    unit: str = ""
    total: int | None = None
    converted: int | None = None
    # 못 읽은 단위 번호. **본문은 넣지 않는다** — 좌표만이다.
    missing: tuple[int, ...] = ()
    # 글자는 읽었는데 **그 쪽의 그림 안을 모르는** 단위 번호.
    #
    # `missing` 과 다른 갈래다. 저쪽은 「아무것도 못 얻었다」 이고 이쪽은
    # 「얻은 것이 전부가 아니다」 다. 섞으면 사람이 할 일이 달라지는데 같아
    # 보이고, 무엇보다 **본문이 나온 쪽을 못 읽은 쪽으로 세면** 그 쪽 내용이
    # 답변에서 빠진다.
    unverified: tuple[int, ...] = ()
    flags: tuple[str, ...] = ()

    def note(self, flag: str) -> None:
        if flag not in self.flags:
            self.flags = (*self.flags, flag)

    @property
    def state(self) -> str:
        """`succeeded` · `partial` · `unknown`.

        플래그만 있어도 `partial` 이다 — 행 상한에 걸린 시트는 숫자로는 전부
        읽은 것처럼 보이지만 실제로는 잘렸다.
        """
        if self.missing or self.unverified or self.flags:
            return PARTIAL
        if self.total is None or self.converted is None:
            return UNKNOWN
        return SUCCEEDED if self.converted >= self.total else PARTIAL

    def summary(self) -> str:
        """사람에게 보일 한 줄. 모르면 모른다고 쓴다."""
        if self.total is None or self.converted is None:
            return "확인 범위 미상" if self.flags else ""
        unit = {"page": "쪽", "sheet": "시트"}.get(self.unit, "개")
        line = f"확인 {self.converted}/{self.total}{unit}"
        if self.missing:
            shown = ", ".join(str(n) for n in self.missing[:8])
            more = f" 외 {len(self.missing) - 8}" if len(self.missing) > 8 else ""
            line += f" · 미확인 {shown}{more}{unit}"
        if self.unverified:
            shown = ", ".join(str(n) for n in self.unverified[:8])
            more = f" 외 {len(self.unverified) - 8}" if len(self.unverified) > 8 else ""
            line += f" · 그림 미해독 {shown}{more}{unit}"
        return line

    def to_json(self) -> dict:
        """metadata 에 실을 모양. 모르는 값은 `null` 로 남는다."""
        return {
            "coverage_unit": self.unit or None,
            "coverage_total": self.total,
            "coverage_converted": self.converted,
            "missing_units": list(self.missing[:50]),
            # 그림 안을 못 읽은 쪽. 진단용 앞 50개이며 전체 Vision 작업 목록은 아니다.
            "unverified_units": list(self.unverified[:50]),
            "quality_flags": list(self.flags),
            "coverage_state": self.state,
        }


def current_coverage() -> Coverage | None:
    """지금 변환의 coverage. 변환 밖에서는 `None`."""
    return _coverage.get()


def _record(unit: str, *, total: int | None = None, converted: int | None = None,
            missing=(), unverified=(), flag: str = "") -> None:
    """변환 함수들이 부르는 기록 자리. 수집 중이 아니면 아무 일도 안 한다."""
    cov = _coverage.get()
    if cov is None:
        return
    if unit:
        cov.unit = unit
    if total is not None:
        cov.total = total
    if converted is not None:
        cov.converted = converted
    if missing:
        cov.missing = tuple(dict.fromkeys((*cov.missing, *missing)))
    if unverified:
        cov.unverified = tuple(dict.fromkeys((*cov.unverified, *unverified)))
    if flag:
        cov.note(flag)


@contextlib.contextmanager
def collect_coverage():
    """이 블록 안의 변환이 얼마나 읽었는지 모은다.

    **호출부가 `convert()` 를 그대로 부를 수 있게** 하는 이음매다. 호출부를
    `convert_with_coverage()` 로 바꾸면 그 함수를 갈아 끼우던 테스트가 조용히
    무력해진다 — 실제로 그랬다(`test_image_is_ocr_converted_...`).
    """
    cov = Coverage()
    token = _coverage.set(cov)
    try:
        yield cov
    finally:
        _coverage.reset(token)


def convert_with_coverage(filetype: str, data: bytes) -> tuple[list[str], Coverage]:
    """변환 + **얼마나 읽었는지**.

    `convert()` 의 반환형(`list[str]`)을 바꾸지 않는 이유는 호출부가 여럿이고,
    그중 하나라도 놓치면 조용히 깨지기 때문이다. 필요한 쪽만 이 함수를 쓴다.
    """
    with collect_coverage() as cov:
        lines = convert(filetype, data)
    if lines and not _has_body(lines):
        # 제목만 있고 본문이 없다. **성공이 아니다**(설계 §5).
        cov.note(TITLE_ONLY)
    return lines, cov


# 구조 표시 줄. 이것만 있으면 본문을 읽은 것이 아니다.
_MARKER_PREFIXES = ("[", "#")


def _has_body(lines: list[str]) -> bool:
    return any(
        line.strip() and not line.strip().startswith(_MARKER_PREFIXES)
        for line in lines
    )


def can_convert(filetype: str) -> bool:
    """TYBot 이 이 형식을 변환하는가.

    HWP 는 지정된 변환 앱(rhwp)이 있으면 **TYBot 이 변환하지 않는다** — 앱이 올린
    PDF 가 원문 첨부로 들어온다(2026-11-09 오너 결정). 수집·소급 변환·재처리 큐·
    질문 첨부가 모두 이 함수로 판정하므로 여기 한 곳에서 막는다.

    위임 상태를 **모를 때도** 변환하지 않는다(B-89 후속). DB 가 안 보이는 순간을
    「꺼짐」 으로 읽으면 같은 문서가 rhwp PDF 와 두 벌의 근거가 된다.
    """
    kind = filetype.lower()
    if not has_handler(kind):
        return False
    from .converter_bots import direct_conversion_allowed

    return direct_conversion_allowed(kind)


def has_handler(filetype: str) -> bool:
    """이 형식의 변환기가 있는가. **정책은 보지 않는다** — 격리 변환 워커용.

    워커는 DB 에 닿지 않는 별도 계정이다. 정책 판정은 작업을 넘기는 쪽
    (`convert`)이 이미 했다. 워커가 다시 판정하면 DB 가 없어 늘 「모름」 이 된다.
    """
    return str(filetype or "").lower() in _HANDLERS


def _require_direct_conversion(filetype: str) -> None:
    """위임 대상(HWP/HWPX)을 직접 변환해도 되는지 **변환 입구에서** 한 번 더 본다.

    `can_convert` 만으로는 재처리 큐·소급 스크립트처럼 그 판정을 거치지 않고 바로
    `convert` 를 부르는 경로를 막지 못한다. 막힌 작업은 큐에서 `held` 로 남는다 —
    파일 문제가 아니라 정책 확인이 필요한 일이다.
    """
    from .converter_bots import (
        DELEGATED_CODE,
        POLICY_UNKNOWN_CODE,
        delegation_state,
        direct_conversion_allowed,
    )

    if direct_conversion_allowed(filetype):
        return
    on = delegation_state() == "on"
    code = DELEGATED_CODE if on else POLICY_UNKNOWN_CODE
    detail = (
        "변환 앱(rhwp)에 위임된 형식이라 직접 변환하지 않습니다"
        if on else "변환 정책(rhwp 위임 여부)을 확인할 수 없어 직접 변환하지 않습니다"
    )
    raise ConvertError(detail, detail_code="hwp_excluded") from ExternalConversionError(
        detail, code=code, retryable=False
    )


def convert(filetype: str, data: bytes) -> list[str]:
    """확장자별 변환. 실패는 ConvertError 로 올린다."""
    fn = _HANDLERS.get(filetype.lower())
    if fn is None:
        raise ConvertError(f"'{filetype}' 은 변환 대상이 아니다", detail_code="unsupported_type")
    _require_direct_conversion(filetype)
    if not data:
        raise ConvertError("빈 파일", detail_code="empty_file")
    if os.getenv("TYBOT_CONVERT_SPOOL"):
        from pathlib import Path

        from .conversion_worker import request

        try:
            return request(Path(os.environ["TYBOT_CONVERT_SPOOL"]), filetype.lower(), data)
        except ExternalConversionError as exc:
            raise ConvertError(str(exc)) from exc
    return convert_local(filetype, data)


def convert_local(filetype: str, data: bytes) -> list[str]:
    """Worker entry point; never routes back into the spool client."""
    fn = _HANDLERS.get(filetype.lower())
    if fn is None or not data:
        raise ConvertError(
            "Unsupported or empty document",
            detail_code="unsupported_type" if fn is None else "empty_file",
        )
    return fn(data)

"""사진 속 글자의 **AI 텍스트 인식(OCR 전사)** — 설명과 다른 파생 revision (B-81 후속).

## 설명과 왜 나누나

설명(`image_description`)은 「무엇이 찍혔나」 를 찾는 데 쓰는 짧은 범주 문장이다.
전사는 「사진에 무슨 글자가 있나」 다. 둘을 한 칸에 섞으면 세 가지가 함께 깨진다.

1. **안전 기준이 다르다.** 설명에는 숫자·식별자가 하나도 들어가면 안 되고(색인이
   PII 통로가 된다), 전사에는 숫자가 들어가는 것이 정상이다 — 대신 마스킹을 거친다.
   한 칸이면 설명의 기준으로 전사가 다 버려지거나, 전사의 기준으로 설명이 느슨해진다.
2. **출처가 다르다.** 전사는 원본 글자를 옮긴 것이라 로컬 OCR 과 같은 축이고,
   설명은 모델의 관찰이다. 어느 쪽에서 나온 말인지 섞이면 되돌릴 수 없다.
3. **불확실성이 다르다.** 「흐려서 글자를 못 읽었다」 와 「사람이 보인다」 는 다른 일이다.

그래서 전사는 **별도 표**(`archiver_image_transcript_revision`)에 **별도 라벨**
`[AI 텍스트 인식·검색용]` 으로 남는다. 설명 표에는 한 글자도 들어가지 않는다.

## 로컬 OCR 이 먼저다

수집 시 로컬 OCR(kordoc)이 늘 먼저 돈다(`convert.py` 의 png/jpg/webp 경로). 이 전사는
그 결과를 **바꾸지 않는다.** 모델이 실패·timeout·무료 한도 소진이면 전사 revision 이
안 생길 뿐이고, 검색은 원래대로 로컬 OCR 줄을 본다.

## 저장 전 검사

1. 형식 — 줄 수·줄 길이·전체 길이 상한. **넘으면 자르지 않고 버린다**(잘린 전사는
   반쪽 문장이 색인에 남는다)
2. 마스킹 — 줄마다 `sensitive_mask` (원칙 5: 가린 뒤 보관)
3. 최종 관문 — 마스킹 뒤 `pii_screen.screen_document` 가 막으면 저장하지 않는다
   (등록부·명단처럼 **문서 자체가 민감물**인 경우)
4. 설명 누출 — 전사 글자가 설명 문장에 섞였으면 설명을 보류한다
   (`description_quotes_transcript`). 판정은 `image_description_output_guard` 가 한다

## 표는 표마다 따로 받는다 (2026-12-15)

한 이미지에 표가 둘 이상이면(좌우·상하 배치, 표 안의 하위 표) 줄 목록(`lines`)만으로는
**어느 셀이 어느 표의 것인지** 남지 않는다. 모델이 좌우 두 표를 같은 높이끼리 가로질러
읽으면 「예산 표의 행 | 오른쪽 표의 팀 사용량」 이 한 줄이 되고, 파서·저장·검색은 그 줄을
그대로 옮길 뿐이라 답변에서 처음 드러난다(주간업무 이미지 사례).

그래서 표는 `transcript.tables[]` 로 **표마다 제목·단위·위치·헤더·행**을 따로 받는다.
`lines` 는 표 밖의 글자만 담고, 저장 본문은 하위호환 투영(`project_lines`)이다 —
표마다 `[표 n] 제목 · 단위 · 위치` 경계 줄 + Markdown 표. 검색·답변·알림은 예전처럼
본문 줄을 읽으면 되고, 행은 늘 자기 표의 경계 줄과 헤더 아래에 있다.

- 열 수가 헤더와 다른 행은 **표 안에 넣지 않는다.** 어느 열에 붙는지 모르는 셀을 다른
  열·다른 표의 값과 결합하지 않는다 — 표 아래 `[표 n 열 대응 불명 행]` 으로 따로 둔다
- 모델이 대응을 확신하지 못한 셀은 `[대응 불명]` 으로 받는다. 둘 다 `table_alignment_unclear`
- DB 스키마는 바꾸지 않는다. 투영은 Markdown 이라 `parse_projection` 으로 표를 되읽는다
"""

from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass

logger = logging.getLogger(__name__)

LABEL = "[AI 텍스트 인식·검색용]"

STATUS_ABSENT = "absent"
STATUS_TRANSCRIBED = "transcribed"
STATUS_UNCERTAIN = "uncertain"
STATUS_FAILED = "failed"

#: 줄·길이 상한. 프롬프트에는 더 작게 적어 여유를 둔다.
MAX_LINES = 200
MAX_LINE_CHARS = 300
MAX_TOTAL_CHARS = 8000
PROMPT_MAX_LINES = 150

#: 전사 불확실성 코드. 설명의 코드와 **다른 목록**이다 — 할 일이 다르다.
UNCERTAINTY_CODES = frozenset(
    {
        "partial_text",  # 일부만 읽혔다
        "handwriting",  # 손글씨라 틀렸을 수 있다
        "low_resolution",
        "blurred",
        "skewed",  # 기울거나 곡면이라 줄 순서가 불확실
        "occluded",
        "plate_redacted",  # 차량 번호를 옮기지 않고 가렸다
        "table_alignment_unclear",  # 어느 행·열(어느 표)에 속하는지 확실하지 않은 셀이 있다
        "table_boundary_unclear",  # 표가 어디서 끝나고 다음 표가 시작하는지 불확실
    }
)
MAX_UNCERTAINTY = 6

#: 표 상한. 넘으면 **자르지 않고 버린다**(줄 상한과 같은 이유).
MAX_TABLES = 10
MAX_COLUMNS = 24
MAX_TABLE_ROWS = 120
MAX_CELL_CHARS = 120
MAX_TABLE_NOTES = 5
#: 모델이 대응 관계를 확신하지 못한 셀. 프롬프트와 같은 글자다.
CELL_UNALIGNED = "[대응 불명]"
CELL_UNREADABLE = "[읽을 수 없음]"
#: 표 위치. 모델에는 영문 코드로 받고 투영에는 사람이 읽는 말로 쓴다.
POSITIONS = {
    "left": "왼쪽",
    "right": "오른쪽",
    "top": "위",
    "bottom": "아래",
    "center": "가운데",
    "full": "전체",
}
#: 투영의 표 경계 줄. 검색·미리보기가 이 모양으로 표를 되읽는다.
TABLE_MARK = "[표 "
_BOUNDARY_RE = re.compile(r"^\[표 (?P<n>\d{1,2})\](?P<rest>.*)$")

ERROR_INVALID = "transcript_invalid"
ERROR_TOO_LONG = "transcript_too_long"
ERROR_EMPTY = "transcript_empty"

CODE_PII_BLOCKED = "transcript_pii_blocked"
CODE_MASKED = "transcript_masked"
CODE_LEAK = "description_quotes_transcript"

#: 설명에 전사가 섞였다고 보는 최소 길이(공백 제외 글자). 짧으면 「안전」 「출입」 같은
#: 일반 낱말이 우연히 겹친다. 8글자 이상이 같은 순서로 나오면 옮겨 적은 것으로 본다.
LEAK_WINDOW = 8


@dataclass(frozen=True)
class TranscriptTable:
    """이미지 속 표 하나. **다른 표의 셀은 들어오지 않는다.**

    `misaligned` 는 열 수가 헤더와 달라 어느 열에 붙는지 모르는 행이다 — 표 본문에
    넣지 않고 따로 투영한다. `parent` 는 이 표를 담은 표의 번호(0 = 최상위)다.
    """

    number: int
    title: str = ""
    unit: str = ""
    position: str = ""
    parent: int = 0
    header: tuple[str, ...] = ()
    rows: tuple[tuple[str, ...], ...] = ()
    notes: tuple[str, ...] = ()
    misaligned: tuple[tuple[str, ...], ...] = ()


@dataclass(frozen=True)
class ImageTranscript:
    """모델이 돌려준 전사. **고치지 않은 기록**이다 — 저장 판정은 따로 만든다.

    `lines` 는 저장·검색에 쓰는 **투영된 줄**이다. 표가 있으면 표 밖 글자 줄 뒤에 표마다
    경계 줄과 Markdown 표가 붙는다(`project_lines`). 표 구조는 `tables` 에 그대로 있다.
    """

    status: str = STATUS_ABSENT
    lines: tuple[str, ...] = ()
    uncertainty: tuple[str, ...] = ()
    error_code: str = ""
    tables: tuple[TranscriptTable, ...] = ()

    @property
    def present(self) -> bool:
        return self.status in (STATUS_TRANSCRIBED, STATUS_UNCERTAIN) and bool(self.lines)


@dataclass(frozen=True)
class TranscriptDecision:
    """저장 판정. `storable` 이면 `body` 는 **마스킹이 끝난** 줄들이다."""

    storable: bool
    status: str = ""
    body: str = ""
    line_count: int = 0
    masked_count: int = 0
    uncertainty: tuple[str, ...] = ()
    codes: tuple[str, ...] = ()


def _clean(value) -> str:
    return " ".join(unicodedata.normalize("NFC", str(value)).split())


def parse_transcript(value) -> ImageTranscript:
    """모델 JSON 의 `transcript` 칸을 읽는다. **예외를 내지 않는다.**

    칸이 없으면 `absent` 다(옛 판 응답). 형식이 틀리면 `failed` 로 닫고 설명은
    따로 판정한다 — 전사가 틀렸다고 설명까지 버릴 이유는 없다.
    """
    if value is None:
        return ImageTranscript()
    if not isinstance(value, dict):
        return ImageTranscript(status=STATUS_FAILED, error_code=ERROR_INVALID)
    present = value.get("present")
    lines = value.get("lines", [])
    uncertainty = value.get("uncertainty", [])
    raw_tables = value.get("tables", [])
    if (
        type(present) is not bool
        or not isinstance(lines, list)
        or not isinstance(uncertainty, list)
        or not isinstance(raw_tables, list)
    ):
        return ImageTranscript(status=STATUS_FAILED, error_code=ERROR_INVALID)
    codes: list[str] = []
    for item in uncertainty:
        code = str(item).strip()
        if code in UNCERTAINTY_CODES and code not in codes:
            codes.append(code)
        if len(codes) >= MAX_UNCERTAINTY:
            break
    if not present:
        return ImageTranscript(uncertainty=tuple(codes))
    if any(not isinstance(item, str) for item in lines):
        return ImageTranscript(status=STATUS_FAILED, error_code=ERROR_INVALID)
    cleaned = [_clean(item) for item in lines]
    cleaned = [item for item in cleaned if item]
    if len(raw_tables) > MAX_TABLES:
        return ImageTranscript(status=STATUS_FAILED, error_code=ERROR_TOO_LONG)
    try:
        tables, table_codes = _parse_tables(raw_tables)
    except _TableError as exc:
        return ImageTranscript(status=STATUS_FAILED, error_code=exc.code)
    for code in table_codes:
        if code not in codes and len(codes) < MAX_UNCERTAINTY:
            codes.append(code)
    if not cleaned and not tables:
        # 「글자가 있다」 면서 한 줄도 없으면 아무것도 알려 주지 않은 것이다.
        return ImageTranscript(status=STATUS_FAILED, error_code=ERROR_EMPTY)
    if any(len(item) > MAX_LINE_CHARS for item in cleaned):
        return ImageTranscript(status=STATUS_FAILED, error_code=ERROR_TOO_LONG)
    projected = project_lines(cleaned, tables)
    if len(projected) > MAX_LINES or sum(len(item) for item in projected) > MAX_TOTAL_CHARS:
        # **자르지 않고 버린다.** 상한을 넘겼다는 것은 규칙을 안 지켰다는 뜻이다.
        return ImageTranscript(status=STATUS_FAILED, error_code=ERROR_TOO_LONG)
    return ImageTranscript(
        status=STATUS_UNCERTAIN if codes else STATUS_TRANSCRIBED,
        lines=tuple(projected),
        uncertainty=tuple(codes),
        tables=tables,
    )


class _TableError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _cell(value) -> str:
    """셀 하나. 빈 칸은 빈 칸으로 남긴다(빈 셀·대시 구분 보존)."""
    if not isinstance(value, str):
        raise _TableError(ERROR_INVALID)
    text = _clean(value)
    if len(text) > MAX_CELL_CHARS:
        raise _TableError(ERROR_TOO_LONG)
    return text


def _short_text(value, *, limit: int = MAX_LINE_CHARS) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise _TableError(ERROR_INVALID)
    text = _clean(value)
    if len(text) > limit:
        raise _TableError(ERROR_TOO_LONG)
    return text


def _parse_tables(raw_tables: list) -> tuple[tuple[TranscriptTable, ...], tuple[str, ...]]:
    """`transcript.tables` → 표 목록과 불확실성 코드. 형식이 틀리면 `_TableError`.

    **셀을 옮기거나 채우지 않는다.** 열 수가 헤더와 다른 행은 `misaligned` 로 따로 두고,
    부모 표를 모르는 하위 표는 최상위로 두되 경계가 불확실하다고 남긴다.
    """
    ids: dict[str, int] = {}
    for index, item in enumerate(raw_tables, start=1):
        if not isinstance(item, dict):
            raise _TableError(ERROR_INVALID)
        key = item.get("id", "")
        if key is not None and not isinstance(key, str | int):
            raise _TableError(ERROR_INVALID)
        key = str(key or "").strip()
        if key and key not in ids:
            ids[key] = index
    tables: list[TranscriptTable] = []
    codes: list[str] = []

    def flag(code: str) -> None:
        if code not in codes:
            codes.append(code)

    for number, item in enumerate(raw_tables, start=1):
        header_raw = item.get("header", [])
        rows_raw = item.get("rows", [])
        notes_raw = item.get("notes", [])
        if (
            not isinstance(header_raw, list)
            or not isinstance(rows_raw, list)
            or not isinstance(notes_raw, list)
            or any(not isinstance(row, list) for row in rows_raw)
        ):
            raise _TableError(ERROR_INVALID)
        if (
            len(header_raw) > MAX_COLUMNS
            or len(rows_raw) > MAX_TABLE_ROWS
            or len(notes_raw) > MAX_TABLE_NOTES
            or any(len(row) > MAX_COLUMNS for row in rows_raw)
        ):
            raise _TableError(ERROR_TOO_LONG)
        header = tuple(_cell(cell) for cell in header_raw)
        rows: list[tuple[str, ...]] = []
        misaligned: list[tuple[str, ...]] = []
        for row_raw in rows_raw:
            row = tuple(_cell(cell) for cell in row_raw)
            if not any(row):
                continue
            if CELL_UNALIGNED in row:
                flag("table_alignment_unclear")
            if header and len(row) != len(header):
                # 어느 열에 붙는지 모른다. 헤더 열에 맞춰 넣으면 다른 열의 값이 된다.
                misaligned.append(row)
                flag("table_alignment_unclear")
            else:
                rows.append(row)
        if not header and rows:
            # 헤더 없는 표는 첫 행을 헤더로 삼지 않는다 — 그 행이 데이터일 수 있다.
            width = len(rows[0])
            misaligned.extend(row for row in rows if len(row) != width)
            rows = [row for row in rows if len(row) == width]
            if misaligned:
                flag("table_alignment_unclear")
        if CELL_UNALIGNED in header:
            flag("table_alignment_unclear")
        if CELL_UNREADABLE in header or any(CELL_UNREADABLE in row for row in rows):
            flag("partial_text")
        parent_key = item.get("parent", "")
        if parent_key is not None and not isinstance(parent_key, str | int):
            raise _TableError(ERROR_INVALID)
        parent_key = str(parent_key or "").strip()
        parent = ids.get(parent_key, 0) if parent_key else 0
        if parent_key and (parent == 0 or parent == number):
            parent = 0
            flag("table_boundary_unclear")
        position = item.get("position", "")
        if position is not None and not isinstance(position, str):
            raise _TableError(ERROR_INVALID)
        position = str(position or "").strip().lower()
        notes = tuple(note for note in (_short_text(n) for n in notes_raw) if note)
        table = TranscriptTable(
            number=number,
            title=_short_text(item.get("title")),
            unit=_short_text(item.get("unit")),
            position=POSITIONS.get(position, ""),
            parent=parent,
            header=header,
            rows=tuple(rows),
            notes=notes,
            misaligned=tuple(misaligned),
        )
        if not (table.header or table.rows or table.misaligned or table.title):
            continue
        tables.append(table)
    return tuple(tables), tuple(codes)


def _md_cell(text: str) -> str:
    return text.replace("|", "\\|")


def _md_row(cells) -> str:
    return "| " + " | ".join(_md_cell(cell) for cell in cells) + " |"


def table_boundary(table: TranscriptTable) -> str:
    """`[표 n] 제목 · 단위: … · 위치: …` — 행 후보가 자기 표의 문맥을 물고 다니는 줄."""
    parts = [f"{TABLE_MARK}{table.number}]"]
    if table.title:
        parts.append(f" {table.title}")
    extra = []
    if table.unit:
        extra.append(f"단위: {table.unit}")
    if table.parent:
        extra.append(f"위치: 표 {table.parent} 안의 하위 표")
    elif table.position:
        extra.append(f"위치: {table.position}")
    if extra:
        parts.append(" · " + " · ".join(extra))
    return "".join(parts)


def project_lines(text_lines, tables) -> list[str]:
    """저장·검색용 **하위호환 투영.** 표 밖 글자 줄 → 표마다 경계 줄 + Markdown 표.

    표 사이에는 늘 경계 줄이 있어 두 표의 행이 한 Markdown 표로 이어지지 않는다
    (`content_retrieval` 의 표 헤더 상속도 경계 줄에서 끊긴다).
    """
    out = [str(line) for line in text_lines]
    for table in tables:
        out.append(table_boundary(table))
        width = len(table.header) or (len(table.rows[0]) if table.rows else 0)
        if table.header:
            out.append(_md_row(table.header))
            out.append(_md_row(["---"] * width))
        elif table.rows:
            # 헤더가 보이지 않는 표. 헤더 자리를 만들어 내지 않고 비워 둔다.
            out.append(_md_row([""] * width))
            out.append(_md_row(["---"] * width))
        out.extend(_md_row(row) for row in table.rows)
        out.extend(
            f"[표 {table.number} 열 대응 불명 행] " + " · ".join(row) for row in table.misaligned
        )
        out.extend(f"[표 {table.number} 주석] {note}" for note in table.notes)
    return out


def _split_md_row(line: str) -> list[str]:
    marker = "\x00PIPE\x00"
    inner = line.strip().replace("\\|", marker)
    if inner.startswith("|"):
        inner = inner[1:]
    if inner.endswith("|"):
        inner = inner[:-1]
    return [cell.strip().replace(marker, "|") for cell in inner.split("|")]


_MD_SEPARATOR_RE = re.compile(r"^\|\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|$")


def parse_projection(body: str) -> tuple[TranscriptTable, ...]:
    """저장된 투영 본문에서 표를 되읽는다(미리보기·시험용). 경계 줄이 없으면 빈 값."""
    tables: list[TranscriptTable] = []
    current: dict | None = None

    def close() -> None:
        if current is not None:
            tables.append(
                TranscriptTable(
                    number=current["number"],
                    title=current["title"],
                    header=tuple(current["header"]),
                    rows=tuple(tuple(r) for r in current["rows"]),
                )
            )

    for raw in (body or "").splitlines():
        line = raw.strip()
        found = _BOUNDARY_RE.match(line)
        if found:
            close()
            rest = found.group("rest").strip()
            current = {
                "number": int(found.group("n")),
                "title": rest.split(" · ", 1)[0].strip(),
                "header": [],
                "rows": [],
                "separator": False,
            }
            continue
        if current is None or not line.startswith("|"):
            continue
        if _MD_SEPARATOR_RE.match(line):
            current["separator"] = True
            continue
        cells = _split_md_row(line)
        if not current["separator"]:
            current["header"] = cells
        else:
            current["rows"].append(cells)
    close()
    return tuple(tables)


#: 과거 전사(표 경계 표시 이전)의 위험 판정 코드. 본문 없이 이 코드만 밖으로 나간다.
RISK_CELL_COUNT_MISMATCH = "cell_count_mismatch"
RISK_KEY_VALUE_CELL = "key_value_cell_in_row"
RISK_MULTI_TITLE_ROW = "multiple_titles_in_one_row"
RISK_NO_BOUNDARY = "table_without_boundary"
RISK_CODES = (
    RISK_CELL_COUNT_MISMATCH,
    RISK_KEY_VALUE_CELL,
    RISK_MULTI_TITLE_ROW,
    RISK_NO_BOUNDARY,
)
#: 재처리 대상으로 고르는 코드. 경계 표시만 없는 옛 표(`table_without_boundary`)는
#: 행·열이 맞았을 수 있어 **자동으로 고르지 않는다** — 파일을 지목할 때만 보낸다.
REPROCESS_CODES = frozenset({RISK_CELL_COUNT_MISMATCH, RISK_KEY_VALUE_CELL, RISK_MULTI_TITLE_ROW})
_PIPE_LINE_RE = re.compile(r"\S\s*\|\s*\S")
_KEY_VALUE_CELL_RE = re.compile(r"^[가-힣A-Za-z]{1,12}\s*:\s*\S")
_HAS_DIGIT_RE = re.compile(r"\d")


def table_risk_codes(body: str) -> tuple[str, ...]:
    """저장된 전사 본문이 **표가 섞였을 수 있는** 모양인가. 사유 코드만 돌려준다.

    규칙(본문은 밖으로 나가지 않는다):

    - `table_without_boundary` — ` | ` 로 나눈 줄이 2줄 이상 이어지는데 `[표 n]` 경계가 없다
      (2026-12-15 이전 판 전사의 표)
    - `cell_count_mismatch` — 이어진 ` | ` 줄 덩어리 안에서 셀 수가 첫 줄(헤더)과 다르다
    - `key_value_cell_in_row` — 숫자 셀이 있는 행의 셀이 `이름: 값` 꼴이다. 옆 표의
      항목(「경영: 4개 채널, 17건」)이 같은 행에 붙은 전형이다. 헤더에 `:` 가 없을 때만
    - `multiple_titles_in_one_row` — 덩어리 첫 줄 바로 앞 줄이 ` | ` 로 나뉜 제목 줄이고
      그 셀 수가 헤더와 다르다(좌우 표 제목 두 개가 한 줄에 붙은 모양)

    새 판(경계 표시가 있는) 전사는 Markdown 표라 마지막 셋에 걸리지 않는다.
    """
    lines = [line.strip() for line in (body or "").splitlines() if line.strip()]
    if any(_BOUNDARY_RE.match(line) for line in lines):
        return ()
    codes: list[str] = []

    def flag(code: str) -> None:
        if code not in codes:
            codes.append(code)

    blocks: list[list[list[str]]] = []
    current: list[list[str]] = []
    for line in lines:
        if _PIPE_LINE_RE.search(line) and "|" in line:
            current.append(
                _split_md_row(line)
                if line.startswith("|")
                else [cell.strip() for cell in line.split("|")]
            )
            continue
        if current:
            blocks.append(current)
        current = []
    if current:
        blocks.append(current)
    for block in blocks:
        if len(block) < 2:
            continue
        flag(RISK_NO_BOUNDARY)
        rows = [row for row in block if not all(re.fullmatch(r":?-{3,}:?", c or "-") for c in row)]
        if len(rows) < 2:
            continue
        widths = [len(row) for row in rows]
        header = rows[0]
        # 첫 줄이 다른 너비이고 그 아래가 한 너비로 맞으면 첫 줄은 좌우 표 제목이 붙은 줄이다.
        body_rows = rows[1:]
        if len(header) != len(body_rows[0]) and len({len(r) for r in body_rows}) == 1:
            flag(RISK_MULTI_TITLE_ROW)
            header = body_rows[0]
            body_rows = body_rows[1:]
        if len(set(widths)) > 1:
            flag(RISK_CELL_COUNT_MISMATCH)
        if not any(":" in cell for cell in header):
            for row in body_rows:
                if any(_HAS_DIGIT_RE.search(c) for c in row[:-1]) and any(
                    _KEY_VALUE_CELL_RE.match(c) for c in row[1:]
                ):
                    flag(RISK_KEY_VALUE_CELL)
                    break
    return tuple(code for code in RISK_CODES if code in codes)


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFC", text or "")).lower()


def leaks_into(description: str, transcript: ImageTranscript | None) -> bool:
    """설명 문장에 전사 글자가 옮겨 적혔나.

    전사의 각 줄에서 공백을 뺀 `LEAK_WINDOW` 글자 조각이 설명(공백 제외)에 그대로
    나오면 옮겨 적은 것으로 본다. 판정만 하고 **어느 조각인지는 돌려주지 않는다**
    (그 조각이 로그로 새면 막으려던 자리 밖으로 나간다).
    """
    if not transcript or not transcript.present or not description:
        return False
    target = _compact(description)
    if len(target) < LEAK_WINDOW:
        return False
    for line in transcript.lines:
        compact = _compact(line)
        for start in range(0, max(0, len(compact) - LEAK_WINDOW) + 1):
            window = compact[start : start + LEAK_WINDOW]
            if len(window) == LEAK_WINDOW and window in target:
                return True
    return False


def guard_transcript(
    transcript: ImageTranscript | None, *, filename: str = ""
) -> TranscriptDecision:
    """전사를 저장해도 되나. **마스킹 → 최종 관문** 순서로 본다.

    마스킹은 줄이 완성된 뒤 한 번 더 보는 구조와 같다(원칙 5). 마스킹이 못 가린 모양이
    남았거나 문서 자체가 민감물이면 저장하지 않는다 — 버린 사실은 코드로만 남긴다.
    """
    if not transcript or not transcript.present:
        return TranscriptDecision(storable=False)
    from ..pii_screen import screen_document, screen_line
    from ..sensitive_mask import mask_sensitive

    masked_lines: list[str] = []
    masked = 0
    for line in transcript.lines:
        result = mask_sensitive(line)
        masked_lines.append(result.text)
        if result.text != line:
            masked += 1
    body = "\n".join(masked_lines)
    # 차량 번호 전사는 계속 금지다(2026-11-20 오너 결정 5). 프롬프트는 `[번호판]` 으로
    # 적으라고 하지만 부탁이지 보장이 아니다 — 번호판 모양이 남으면 전사를 저장하지 않는다.
    from .image_description_output_guard import _PLATE_RE

    if any(_PLATE_RE.search(line) for line in masked_lines):
        logger.info("image_transcript_guard plate lines=%d", len(masked_lines))
        return TranscriptDecision(storable=False, codes=(CODE_PII_BLOCKED,))
    screened = screen_document(body, filename=filename)
    if screened.blocked or any(screen_line(line) for line in masked_lines):
        logger.info("image_transcript_guard blocked lines=%d", len(masked_lines))
        return TranscriptDecision(storable=False, codes=(CODE_PII_BLOCKED,))
    codes = (CODE_MASKED,) if masked else ()
    return TranscriptDecision(
        storable=True,
        status=transcript.status,
        body=body,
        line_count=len(masked_lines),
        masked_count=masked,
        uncertainty=transcript.uncertainty,
        codes=codes,
    )


__all__ = [
    "CELL_UNALIGNED",
    "CELL_UNREADABLE",
    "CODE_LEAK",
    "CODE_MASKED",
    "CODE_PII_BLOCKED",
    "ERROR_EMPTY",
    "ERROR_INVALID",
    "ERROR_TOO_LONG",
    "LABEL",
    "LEAK_WINDOW",
    "MAX_LINES",
    "MAX_LINE_CHARS",
    "MAX_TABLES",
    "MAX_TOTAL_CHARS",
    "PROMPT_MAX_LINES",
    "REPROCESS_CODES",
    "RISK_CODES",
    "STATUS_ABSENT",
    "STATUS_FAILED",
    "STATUS_TRANSCRIBED",
    "STATUS_UNCERTAIN",
    "UNCERTAINTY_CODES",
    "ImageTranscript",
    "TranscriptDecision",
    "TranscriptTable",
    "guard_transcript",
    "leaks_into",
    "parse_projection",
    "parse_transcript",
    "project_lines",
    "table_boundary",
    "table_risk_codes",
]

"""digest 숫자·날짜 대조 — 「원문에 있는 숫자만」 을 **표기 차이에 흔들리지 않게** 본다.

CLAUDE.md 원칙 1(digest 조건 2): digest 의 숫자·날짜는 원문에 있는 것만 쓴다. 이 모듈은
그 규칙을 느슨하게 하지 않는다 — 원문에 없는 값은 여전히 걸린다. 바꾼 것은 **같은 값을
같은 값으로 알아보는 것**이다(2026-12-23, 자동 digest 대량 거절).

전에는 정규식이 잡은 글자 그대로를 비교했다. 그래서 원문에 있는 값도 떨어졌다.

- 원문 줄 머리 `2026-12-22 10:00` 의 날짜를 digest 가 `12월 22일` 로 쓰면 `22일` ≠ `22`
- `1,200 억원`(띄어 씀) ↔ `1,200억원`, `1,500.`(문장 끝 마침표) ↔ `1,500`, `5억` ↔ `5억원`
- 표 머리 `(단위: 억원)` 아래의 `1,200` 을 digest 가 `1,200억원` 으로 쓰는 경우

값은 `(수, 단위)` 열쇠로 바꿔 비교한다.

- 수: 쉼표·끝 마침표를 걷고, 앞자리 0 과 소수 끝 0 을 걷는다(`09` = `9`, `1.50` = `1.5`)
- 단위: 크기(`조·억·천만·백만·만·천`)·`원`·`%`·`개월`·`년`·`월`·`일`. `억원` = `억`
- 원문의 날짜 표기(`2026-12-22`·`2026.12.22`·`12/22`·`12.22(화)`)는 `년·월·일` 열쇠도 낸다
- 원문 연도 `2027년` ↔ `27년` 은 같은 해다
- 원문에 `단위: 억원` 이 적혀 있으면 그 글의 단위 없는 수는 그 단위로도 읽는다

digest 쪽 판정:

- 단위 있는 값은 원문에 **같은 (수, 단위)** 가 있어야 한다 — `5억` 원문에 `5조` 는 걸린다
- 단위 없는 값은 원문 어딘가에 그 수가 있으면 된다(단위를 붙인 값보다 약한 주장이다)
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

#: 숫자 덩어리. `channel_digest_build._NUMBER_RE`(= `summary_review.NUMBER_RE`)와 앞부분이 같다.
_CORE_RE = re.compile(r"(?<![가-힣A-Za-z])\d[\d,.]*")
#: 숫자 바로 뒤 단위. 크기·원·% 는 한 칸 띄어 써도 같은 값이다(`1,200 억원`).
_UNIT_RE = re.compile(
    r"\s?(?P<mag>조|천억|백억|십억|억|천만|백만|십만|만|천)(?P<won>\s?원)?"
    r"|\s?(?P<cur>원|%|퍼센트)"
    r"|(?P<cal>개월|년|월|일)"
    # 셈 단위·외화. 모르는 단위를 「단위 없음」 으로 읽으면 `410억` 원문이 `410세대`·`410달러`
    # 를 받쳐 준다 — 그래서 흔한 것은 이름을 붙여 같은 단위끼리만 맞춘다(붙여 쓴 것만).
    r"|(?P<oth>달러|유로|위안|세대|가구|명|건|개|층|톤|평|㎡|㎥|회|시간|분|대)"
)
#: 원문 날짜 표기 → 년·월·일 열쇠.
_DATE_YMD = re.compile(r"(?<![\d.,])(\d{4}|\d{2})[-./](\d{1,2})[-./](\d{1,2})(?![\d])")
_DATE_MD_SLASH = re.compile(r"(?<![\d./,])(\d{1,2})/(\d{1,2})(?![\d/])")
_DATE_MD_DOT = re.compile(r"(?<![\d.,])(\d{1,2})\.(\d{1,2})\.?\s*\(")
#: 표·문서 머리의 단위 선언 `(단위: 억원)`·`단위:백만원`·`[단위 : 원]`.
#: 공백은 한 자리에서만 먹고 길이를 묶는다 — 겹치는 `\s*` 셋은 긴 공백에서 되돌아가기가 폭발한다.
_DECLARED = re.compile(
    r"단위[ \t\u3000]{0,4}(?:[:：][ \t\u3000]{0,4})?"
    r"(?:(조|천억|백억|십억|억|천만|백만|십만|만|천)[ \t\u3000]{0,4})?원"
)


def _norm_core(raw: str) -> str:
    core = raw.rstrip(".,").replace(",", "")
    if not core:
        return ""
    if core.count(".") > 1:
        return core  # 2026.12.22 같은 날짜 덩어리 — 날짜 열쇠가 따로 나온다
    if "." in core:
        try:
            value = Decimal(core).normalize()
        except InvalidOperation:
            return core
        text = format(value, "f")
        return text.rstrip("0").rstrip(".") if "." in text else text
    return core.lstrip("0") or "0"


def _norm_unit(match: re.Match | None) -> str:
    if match is None:
        return ""
    if match.group("mag"):
        return match.group("mag")
    cur = match.group("cur")
    if cur:
        return "%" if cur == "퍼센트" else cur
    return match.group("cal") or match.group("oth") or ""


def _iter_keys(text: str):
    """`(시작, 수, 단위)` 를 글 순서대로. 날짜 덩어리는 연·월·일 수로 나눈다(단위 없음)."""
    for m in _CORE_RE.finditer(text):
        core = _norm_core(m.group(0))
        if not core:
            continue
        if core.count(".") > 1:
            # `2026.12.22` — 날짜 덩어리는 연·월·일 수로 나눠 본다(단위 없는 값).
            for part in core.split("."):
                if part:
                    yield m.start(), _norm_core(part), ""
            continue
        yield m.start(), core, _norm_unit(_UNIT_RE.match(text, m.end()))


def keys(text: str) -> set[tuple[str, str]]:
    """글 안의 숫자를 `(수, 단위)` 열쇠로. digest 쪽에 쓴다(날짜 확장 없음)."""
    return {(core, unit) for _pos, core, unit in _iter_keys(text or "")}


def _year_keys(core: str) -> set[tuple[str, str]]:
    out = {(core, "년")}
    if len(core) == 2:
        out.add((f"20{core}", "년"))
    elif len(core) == 4 and core.startswith("20"):
        out.add((core[2:], "년"))
    return out


def _date_keys(year: str | None, month: str, day: str) -> set[tuple[str, str]]:
    m, d = _norm_core(month), _norm_core(day)
    if not (1 <= int(m) <= 12 and 1 <= int(d) <= 31):
        return set()
    out = {(m, "월"), (d, "일"), (m, ""), (d, "")}
    if year:
        y = _norm_core(year)
        out |= _year_keys(y) | {(y, "")}
    return out


#: 입력 안 첨부 블록의 머리(`[A3] [첨부: …]`). 단위 선언은 그 블록 안에서만 쓴다.
_SEGMENT = re.compile(r"(?m)^(?=\[A\d{1,5}\] )")


#: 시각 `10:00` — 단위 선언이 붙으면 안 되는 수.
_TIME = re.compile(r"(?<!\d)\d{1,2}:\d{2}(?::\d{2})?(?!\d)")


def source_keys(text: str, *, attachment: bool | None = None) -> set[tuple[str, str]]:
    """원문 쪽 열쇠. 날짜 표기·연도 두 자리·단위 선언까지 펼친다.

    단위 선언(`단위: 억원`)은 **첨부 본문** 에서만, 그 선언 **뒤** 에 실제로 적힌 단위 없는
    수에만, 다음 선언이 나오기 전까지 붙인다. 날짜·시각에서 나온 수는 빼 둔다 —
    대화 줄의 「3번 안건」 이나 `10:00` 이 억원이 되지 않게.

    `attachment=None` 이면 하루 입력 전체로 보고 `[A n]` 블록만 첨부로 친다.
    항목 하나의 근거(`L3`·`A1`)를 넘길 때는 호출자가 첨부인지 알려 준다.
    """
    text = text or ""
    if attachment is not None:
        return _segment_keys(text, attachment)
    out: set[tuple[str, str]] = set()
    for segment in _SEGMENT.split(text):
        out |= _segment_keys(segment, segment.startswith("[A"))
    return out


def _date_spans(text: str) -> list[tuple[int, int]]:
    spans = []
    for pattern in (_DATE_YMD, _DATE_MD_SLASH, _DATE_MD_DOT, _TIME):
        spans += [m.span() for m in pattern.finditer(text)]
    return spans


def _segment_keys(text: str, attachment: bool) -> set[tuple[str, str]]:
    found = list(_iter_keys(text))
    out = {(core, unit) for _pos, core, unit in found}
    for _pos, core, unit in found:
        if unit == "년":
            out |= _year_keys(core)
    if attachment:
        decls = [(d.start(), d.group(1) or "원") for d in _DECLARED.finditer(text)]
        if decls:
            spans = _date_spans(text)
            for pos, core, unit in found:
                if unit or any(a <= pos < b for a, b in spans):
                    continue
                current = [u for start, u in decls if start < pos]
                if current:
                    out.add((core, current[-1]))
    for m in _DATE_YMD.finditer(text):
        out |= _date_keys(m.group(1), m.group(2), m.group(3))
    for pattern in (_DATE_MD_SLASH, _DATE_MD_DOT):
        for m in pattern.finditer(text):
            out |= _date_keys(None, m.group(1), m.group(2))
    return out


def unsupported(text: str, allowed: set[tuple[str, str]]) -> set[tuple[str, str]]:
    """digest 글의 숫자 중 원문 열쇠(`allowed`)로 받쳐지지 않는 것."""
    cores = {core for core, _unit in allowed}
    out = set()
    for core, unit in keys(text):
        if unit == "":
            if core not in cores:
                out.add((core, unit))
        elif (core, unit) not in allowed:
            out.add((core, unit))
    return out


def shape(key: tuple[str, str]) -> str:
    """진단용 모양 — 숫자는 `9` 로 가린다(`(1200, 억)` → `9999억`). 값은 남기지 않는다."""
    core, unit = key
    return re.sub(r"\d", "9", core) + unit


__all__ = ["keys", "shape", "source_keys", "unsupported"]

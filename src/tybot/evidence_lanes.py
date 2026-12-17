"""근거 lane — 첨부 본문과 채팅을 **따로 모으고 따로 줄 세운 뒤** 질문 유형에 맞게 합친다(B-111).

## 왜 lane 인가

예전에는 채팅 원문과 첨부 본문이 한 순위표에서 점수·최신순으로 섰다. 사람은 보고서를
올리면서 「주간보고 올렸습니다 공정률 확인 부탁」 처럼 **질문과 같은 낱말**을 채팅에 쓰고,
보고서의 정답 행(「| 공정률 | 45.0% | 43.2% |」)은 낱말 하나만 맞는다. 그래서 같은 낱말의
채팅 수십 줄이 근거 자리를 다 채우고, 답이 든 첨부는 모델에 가지 못했다. 모델은 「원문에
수치가 없다」 고 답했고, 사람은 올린 파일을 봇이 못 읽는다고 받아들였다.

lane 은 **권한을 넓히지 않는다.** 여기 들어오는 후보는 전부 `ArchiveStore` 가 요청자의
현재 권한(`visible_docs`)으로 이미 거른 것이다. 이 모듈은 고르고 줄 세우기만 한다.

## 순서 계약

| 자리 | 무엇 | 상한 |
|---|---|---|
| 1 | 이번 질문에 직접 붙인 파일(질문 첨부) | 상한 밖 — 빠지면 안 되는 입력 |
| 2 | 질문이 이름으로 지목한 파일의 본문 | 근거 상한 안 |
| 3 | 우선 lane — 파일·표·금액 질문은 첨부, 대화·발언 질문은 채팅 | 남은 자리 |
| 4 | 나머지 lane — 채팅(첨부 우선일 때) / 첨부(채팅 우선일 때, 최소 몫 보장) | 남은 자리 |
| 5 | 실시간 대화(B-108) | 기존 상한 그대로 |

첨부 lane 안에서는 문서끼리 묶고, 문서 안에서는 Vision 전사가 먼저, 그다음 **원래 줄 순서**다.
표의 행이 헤더와 떨어져 섞이면 모델은 그 숫자가 어느 열인지 모른다.

## 구조 구간 다시 열기

일치한 한 줄만 보내지 않는다. 같은 문서에서 Markdown 표면 표 제목·헤더·구분선·일치 행과
양옆 행·합계 행을, 조항·회의록이면 가장 가까운 제목과 양옆 문단을 함께 연다.
「전체·모두·비교·순위·표로」 요청이면 관련 표를 통째로(행 상한 안에서) 연다. 추가 LLM
호출은 없다 — 전부 결정적 규칙이다.

## 관측

QA 기록 `lane_stats` 에 숫자만 남긴다(`lane_trail()`). 본문·파일명·질문은 싣지 않는다.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .archive.attachment_reader import is_attachment_doc
from .archive.store import SearchHit

# --- 질문 유형 ----------------------------------------------------------------

PRIORITY_ATTACHMENT = "attachment"
PRIORITY_CHAT = "chat"
PRIORITY_BALANCED = "balanced"

#: 파일·문서를 가리키는 강한 낱말. 있으면 대화 낱말이 함께 있어도 첨부가 먼저다
#: (「회의에서 말한 보고서 금액」 은 보고서를 보라는 뜻이다).
_STRONG_ATTACHMENT = re.compile(
    r"파일|첨부|보고서|계약서?|협약서?|조항|합계|총액|금액|도면|시방|회의록|"
    r"(?<![발대])표(?=로|에서|에|를|만|\s|$|\?)|일정표|현황표|"
    r"pdf|hwpx?|xlsx?|xlsm|csv|docx?|pptx?|엑셀|시트|문서",
    re.IGNORECASE,
)
#: 대화를 가리키는 낱말.
_CHAT = re.compile(
    r"대화|논의|발언|말했|말한|말씀|얘기|이야기|채팅|메시지|메세지|누가|언급|"
    r"뭐라고|의견|댓글|스레드|최근\s*(?:글|소식)"
)
#: 수치·자료를 묻는 약한 낱말 — 대화 낱말이 없을 때만 첨부를 앞세운다.
_WEAK_ATTACHMENT = re.compile(
    r"수치|숫자|얼마|몇\s*(?:%|퍼센트|억|원)|비율|[률율](?![가-힣])|원가|공정률|억|만원|"
    r"단가|물량|실적|계획|현황|자료|내용|기준|규정"
)
#: 표를 통째로 원하는 요청.
_WHOLE = re.compile(
    r"전체|모두|전부|모든|다\s*보여|비교|순위|정렬|큰\s*순|랭킹|top\s*\d*|표로|목록|리스트|일람",
    re.IGNORECASE,
)

#: 질문이 이름으로 지목한 파일. 확장자가 붙은 낱말, 또는 「」·“”·"" 로 감싼 이름.
_FILE_EXT = r"pdf|hwpx?|xlsx?|xlsm|csv|docx?|pptx?|png|jpe?g|webp|txt"
_NAMED_FILE = re.compile(
    rf"([^\s「」『』\"“”'<>|,]+\.(?:{_FILE_EXT}))(?![A-Za-z0-9])", re.IGNORECASE
)
_QUOTED = re.compile(r"[「『“\"]([^」』”\"]{2,80})[」』”\"]")


#: 문서 **내용**을 정리·요약하라는 요청. 지목한 문서면 일치 줄만이 아니라 첫머리(제목·개요·
#: 본문 앞부분)를 함께 연다 — 「안산장상 업무보고 내용을 정리해」 의 본문 줄은 대개 질문 낱말을
#: 하나도 갖지 않는다(운영 사례 B, 2026-12-14).
_DIGEST = re.compile(r"정리|요약|개요|내용|브리핑|간추|훑어")


@dataclass(frozen=True)
class LanePlan:
    """질문 하나의 lane 판정. 코드가 정한다(모델에게 묻지 않는다)."""

    priority: str = PRIORITY_BALANCED
    whole: bool = False
    named: tuple[str, ...] = ()
    #: `named` 가 확장자·따옴표 없이 **파일 이름 줄기**로 가리킨 것인가(`implied_files`).
    implied: bool = False
    #: 내용 정리·요약 요청인가(`_DIGEST`). 지목 문서의 첫머리를 함께 연다.
    digest: bool = False


def plan_for(question: str, terms=None) -> LanePlan:
    """질문 문장(과 분해기 핵심어)으로 우선 lane·표 전체 요청·지목 파일을 정한다."""
    text = " ".join([str(question or ""), *[str(t) for t in terms or () if t]])
    named = named_files(text)
    if named or _STRONG_ATTACHMENT.search(text):
        priority = PRIORITY_ATTACHMENT
    elif _CHAT.search(text):
        priority = PRIORITY_CHAT
    elif _WEAK_ATTACHMENT.search(text):
        priority = PRIORITY_ATTACHMENT
    else:
        priority = PRIORITY_BALANCED
    return LanePlan(
        priority=priority,
        whole=bool(_WHOLE.search(text)),
        named=named,
        digest=bool(_DIGEST.search(text)),
    )


#: 이름 줄기로 지목했다고 볼 최소 길이(공백 제거 뒤 글자 수). 「보고」 같은 두 글자는 아무
#: 문서에나 맞는다.
IMPLIED_MIN_STEM = 3
#: 이름 줄기로 지목한 파일이 이보다 많으면 지목으로 보지 않는다 — 어느 문서인지 모르는 것이다.
IMPLIED_MAX_FILES = 3


def _stem_key(name: str) -> str:
    import unicodedata

    return unicodedata.normalize("NFC", _norm(Path(str(name or "")).stem))


def implied_files(question: str, hits, terms=None) -> tuple[str, ...]:
    """확장자 없이 **파일 이름 줄기**로 가리킨 첨부(운영 사례 B).

    「안산장상 현장의 11월 업무보고 내용을 정리해」 는 `안산장상.pdf` 를 가리킨다. 이름에
    확장자가 없어 `named_files` 는 못 잡고, 본문 줄은 질문 낱말을 거의 갖지 않으므로
    파일 이름만 맞은 줄은 `_drop_filename_only` 가 첫머리 세 줄만 남긴다 — 모델은 제목만
    받고 「내용을 확인할 수 없다」 고 답한다.

    `hits` 는 요청자의 현재 권한으로 이미 거른 후보(`SearchLanes.attachments`)다. 여기서
    새 문서를 열지 않는다 — 그 후보의 파일 칸 이름만 본다. 줄기(공백 제거·소문자·NFC)가
    `IMPLIED_MIN_STEM` 자 이상이고 숫자만이 아니며 **사용자의 질문 문장**(공백 제거)에 통째로
    들어 있을 때만
    지목이다. 그런 파일이 `IMPLIED_MAX_FILES` 를 넘으면 지목으로 보지 않는다(임의로 고르지
    않는다). `terms` 는 호출 호환용일 뿐 이 판정에는 쓰지 않는다. 분해기가 만든 검색어로
    사용자가 말하지 않은 파일을 지목할 수 없게 하는 결정적 규칙이다.
    """
    import unicodedata

    del terms
    compact = unicodedata.normalize("NFC", _norm(question))
    if not compact:
        return ()
    found: dict[str, None] = {}
    for hit in hits or ():
        if hit_kind(hit) != "attachment":
            continue
        name = file_name(hit)
        stem = _stem_key(name)
        if len(stem) < IMPLIED_MIN_STEM or stem.isdigit() or stem not in compact:
            continue
        found.setdefault(name, None)
    if not found or len(found) > IMPLIED_MAX_FILES:
        return ()
    return tuple(found)


def _norm(name: str) -> str:
    return re.sub(r"\s+", "", str(name or "")).lower()


def named_files(text: str) -> tuple[str, ...]:
    """질문이 지목한 파일 이름(정규화 전 표기 그대로, 중복 제거)."""
    out: list[str] = []
    for match in _NAMED_FILE.finditer(text or ""):
        out.append(match.group(1))
    for match in _QUOTED.finditer(text or ""):
        value = match.group(1).strip()
        if value and value not in out:
            out.append(value)
    return tuple(dict.fromkeys(out))


def name_matches(named: str, file_name: str) -> bool:
    """지목한 이름이 이 파일인가. 확장자가 있으면 정확히, 없으면 이름 줄기로 본다."""
    want, have = _norm(named), _norm(file_name)
    if not want or not have:
        return False
    if want == have:
        return True
    want_stem, have_stem = Path(want).stem, Path(have).stem
    if Path(want).suffix:
        return want_stem == have_stem and Path(want).suffix == Path(have).suffix
    return len(want) >= 4 and (want == have_stem or want in have_stem)


#: 변환 앱(rhwp) PDF 로 별칭을 여는 원본 형식. **이 둘뿐이다** — 예산.xlsx ↔ 예산.pdf,
#: 협약서.docx ↔ 협약서.pdf 처럼 다른 형식끼리는 이름이 같아도 다른 문서다.
RHWP_SOURCE_SUFFIXES = frozenset({".hwp", ".hwpx"})


def alias_matches(named: str, file_name: str, source_name: str) -> bool:
    """「보고서.hwp」 로 지목한 것이 rhwp 가 올린 「보고서.pdf」 정본인가(B-111 2단계).

    `source_name` 은 **확정된** rhwp 관계의 원본 HWP 이름이다(`archive.rhwp_link`). 관계가
    없으면 빈 문자열이고, 그러면 언제나 거짓이다 — 확장자만 바꿔 맞히는 별칭은 없다.
    """
    want, have, source = _norm(named), _norm(file_name), _norm(source_name)
    if not want or not have or not source:
        return False
    if Path(want).suffix not in RHWP_SOURCE_SUFFIXES or Path(source).suffix not in RHWP_SOURCE_SUFFIXES:
        return False
    if Path(have).suffix != ".pdf":
        return False
    return name_matches(named, source_name)


# --- 줄 종류 ------------------------------------------------------------------

#: 채팅 원문에 남은 **업로드 안내**(`archive/files.py` 의 `[첨부:상태] 이름 (종류, 크기)`).
#: 파일명만 적혀 있어 파일 질문의 낱말을 잘 맞히지만 본문이 아니다.
_FILE_NOTICE = re.compile(r"^\s*\[첨부:[^\]]*\]")
_FILENAME_ONLY = re.compile(rf"^\s*\S+\.(?:{_FILE_EXT})\s*$", re.IGNORECASE)
#: 옛 raw 에 박힌 첨부 본문(`attachment_doc.LEGACY_LINE` 과 같은 모양).
_LEGACY_BODY = re.compile(r"^\[(첨부추출|첨부본문):[^\]]+\]")


def is_file_notice(hit: SearchHit) -> bool:
    """파일 업로드 안내·파일명만 있는 채팅 줄. 첨부 본문으로 세지 않는다."""
    text = hit.line.text or ""
    return bool(_FILE_NOTICE.match(text) or _FILENAME_ONLY.match(text))


def is_vision(hit: SearchHit) -> bool:
    """AI 전사 줄(이미지 전사·PDF 쪽 전사). 같은 원본의 로컬 OCR 보다 앞선다."""
    from .image_guide import VISION_TRANSCRIPT_LABEL

    if getattr(hit, "revision_id", ""):
        return True
    return (hit.line.text or "").startswith(VISION_TRANSCRIPT_LABEL)


def hit_kind(hit: SearchHit) -> str:
    """`attachment` · `chat` · `live`. 경로로 판정한다(`attachment_reader.is_attachment_doc`)."""
    if getattr(hit, "is_live", False):
        return "live"
    if is_attachment_doc(hit.doc) or getattr(hit, "revision_id", ""):
        return "attachment"
    if _LEGACY_BODY.match(hit.line.text or ""):
        return "attachment"
    return "chat"


def hit_key(hit: SearchHit) -> tuple:
    """근거 줄 하나의 정체 — 실제 파일·줄 번호·(전사면) revision."""
    return _key(hit)


def _key(hit: SearchHit) -> tuple:
    # 실시간 대화는 파일 좌표가 없다(줄 번호가 다 같다) — 메시지 ts 로 가른다.
    return (
        str(hit.line.source_path or hit.doc.path),
        hit.line.lineno,
        str(getattr(hit, "revision_id", "") or ""),
        str(hit.line.message_ts or "") if getattr(hit, "is_live", False) else "",
    )


def _doc_key(hit: SearchHit) -> str:
    return str(hit.line.source_path or hit.doc.path)


def file_name(hit: SearchHit) -> str:
    """첨부 정본 줄의 파일 이름(`attachment_reader.as_archive_doc` 가 발화자 칸에 둔다)."""
    return str(getattr(hit, "pdf_name", "") or hit.line.speaker or "")


# --- 구조 구간 ----------------------------------------------------------------

_TABLE_ROW = re.compile(r"^\s*\|")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_TOTAL = re.compile(r"합\s*계|총\s*계|소\s*계|누\s*계|총\s*액|합\s*산|\btotal\b", re.IGNORECASE)
_HEADING = re.compile(
    r"^\s*(?:#{1,6}\s|제\s*\d+\s*(?:조|장|절)|\d+(?:\.\d+)*[.)]\s|[가-하][.)]\s|"
    r"[■□◆◇▶○●※【]|시트\s*:|\[[^\]]{1,40}\]\s*$)"
)

#: 일치 줄 하나가 여는 표 행 수(양옆). 헤더·구분선·합계는 따로 더한다.
TABLE_NEIGHBORS = 1
#: 문단 문서(협약서·회의록)에서 일치 줄 양옆으로 여는 줄 수.
PARAGRAPH_NEIGHBORS = 2
#: 제목을 찾으러 거슬러 올라가는 줄 수.
HEADING_LOOKBACK = 12
#: 「전체·순위·표로」 요청에서 표 하나를 통째로 여는 행 상한. 넘으면 일치 행 주변 창으로 자른다.
WHOLE_TABLE_MAX_ROWS = 80
#: 문서 하나가 구조 구간으로 더하는 줄 상한(일반 / 표 전체 요청).
DOC_EXPAND_MAX = 24
DOC_EXPAND_MAX_WHOLE = 100
#: 질문 하나의 구조 구간 총상한 — 줄 수와 글자 수. 전문 봇 근거 상한
#: (`specialist_adapters.MAX_EVIDENCE_CHARS` = 40,000)의 절반 남짓을 넘지 않는다.
EXPAND_MAX_LINES = 160
EXPAND_MAX_CHARS = 24_000


def _table_block(lines, pos: int) -> tuple[int, int]:
    """`pos` 가 든 표의 [시작, 끝] 위치. 줄 번호가 끊기면(빈 줄) 다른 표다."""
    start = pos
    while (
        start > 0
        and _TABLE_ROW.match(lines[start - 1].text or "")
        and lines[start].lineno - lines[start - 1].lineno == 1
    ):
        start -= 1
    end = pos
    while (
        end + 1 < len(lines)
        and _TABLE_ROW.match(lines[end + 1].text or "")
        and lines[end + 1].lineno - lines[end].lineno == 1
    ):
        end += 1
    return start, end


def _heading_before(lines, pos: int) -> int | None:
    for back in range(pos - 1, max(-1, pos - 1 - HEADING_LOOKBACK), -1):
        text = lines[back].text or ""
        if _TABLE_ROW.match(text):
            continue
        if _HEADING.match(text):
            return back
    return None


def _table_positions(lines, start: int, end: int, matched: set[int], whole: bool) -> list[int]:
    """표 하나에서 보낼 줄 위치 — 제목·헤더·구분선·일치 행(양옆)·합계, 또는 표 전체."""
    out: set[int] = {start}  # 헤더
    if start + 1 <= end and _TABLE_SEP.match(lines[start + 1].text or ""):
        out.add(start + 1)
    if (
        start > 0
        and not _TABLE_ROW.match(lines[start - 1].text or "")
        and (lines[start].lineno - lines[start - 1].lineno <= 2)
    ):
        out.add(start - 1)  # 표 바로 위 제목 줄
    heading = _heading_before(lines, start)
    if heading is not None:
        out.add(heading)
    rows = end - start + 1
    # A metric-only question can match just the header ("못 받은 돈" ->
    # "미수금"). Returning header + separator alone contains no answer.
    # Open a bounded table window when no specific data row was matched.
    header_end = start + int(start + 1 <= end and bool(_TABLE_SEP.match(lines[start + 1].text or "")))
    if matched and all(pos <= header_end for pos in matched):
        if rows <= WHOLE_TABLE_MAX_ROWS:
            whole = True
        else:
            out.update(range(header_end + 1, min(end + 1, header_end + 1 + TABLE_NEIGHBORS)))
    if whole and rows <= WHOLE_TABLE_MAX_ROWS:
        out.update(range(start, end + 1))
        return sorted(out)
    if whole:
        # 너무 크면 일치 행 주변 창으로 나눈다. 헤더는 이미 들어 있어 행-열 관계가 남는다.
        span = max(1, WHOLE_TABLE_MAX_ROWS // max(1, len(matched) or 1) // 2)
    else:
        span = TABLE_NEIGHBORS
    for pos in matched:
        out.update(range(max(start, pos - span), min(end, pos + span) + 1))
    for pos in range(start, end + 1):
        if _TOTAL.search(lines[pos].text or ""):
            out.add(pos)
    return sorted(out)


def _paragraph_positions(lines, pos: int, whole: bool) -> list[int]:
    out = set(
        range(max(0, pos - PARAGRAPH_NEIGHBORS), min(len(lines), pos + PARAGRAPH_NEIGHBORS + 1))
    )
    heading = _heading_before(lines, pos) if not _HEADING.match(lines[pos].text or "") else pos
    if heading is not None:
        out.add(heading)
    if whole:
        # 제목 바로 밑의 표를 가리킨 요청(「수주 현황 전체 표로」)이면 그 표를 연다.
        for ahead in range(pos + 1, min(len(lines), pos + 4)):
            if _TABLE_ROW.match(lines[ahead].text or ""):
                start, end = _table_block(lines, ahead)
                out.update(_table_positions(lines, start, end, set(), True))
                break
    return sorted(out)


def expand_structure(hits: list[SearchHit], *, whole: bool) -> tuple[list[SearchHit], int]:
    """첨부 일치 줄마다 같은 문서의 구조 구간을 더해 **문서별·원래 줄 순서**로 돌려준다.

    돌려주는 둘째 값은 새로 더한 줄 수(`tableExpandedLines`). 입력 순서로 문서 순서를 정하고,
    문서 안에서는 Vision 전사 → 원래 줄 순서다.
    """
    groups: dict[str, list[SearchHit]] = {}
    for hit in hits:
        groups.setdefault(_doc_key(hit), []).append(hit)
    out: list[SearchHit] = []
    added = 0
    added_chars = 0
    for group in groups.values():
        vision = [h for h in group if is_vision(h)]
        local = [h for h in group if not is_vision(h)]
        if not local or not is_attachment_doc(local[0].doc):
            # 옛 raw 의 `[첨부추출:…]` 줄은 채팅 문서 안에 있다 — 양옆은 남의 발언이다.
            out.extend([*vision, *local])
            continue
        doc = local[0].doc
        lines = sorted(
            (ln for ln in doc.raw_lines if _doc_key(SearchHit(doc, ln, 0)) == _doc_key(local[0])),
            key=lambda ln: ln.lineno,
        )
        position = {ln.lineno: i for i, ln in enumerate(lines)}
        matched = [position[h.line.lineno] for h in local if h.line.lineno in position]
        wanted: set[int] = set(matched)
        expansion_priority: dict[int, int] = {}
        cap = DOC_EXPAND_MAX_WHOLE if whole else DOC_EXPAND_MAX
        tables: dict[tuple[int, int], set[int]] = {}
        for rank, pos in enumerate(matched):
            if _TABLE_ROW.match(lines[pos].text or ""):
                tables.setdefault(_table_block(lines, pos), set()).add(pos)
            else:
                positions = _paragraph_positions(lines, pos, whole)
                wanted.update(positions)
                for extra_pos in positions:
                    expansion_priority.setdefault(extra_pos, rank)
        for (start, end), rows in tables.items():
            positions = _table_positions(lines, start, end, rows, whole)
            wanted.update(positions)
            rank = min(matched.index(pos) for pos in rows)
            for extra_pos in positions:
                expansion_priority[extra_pos] = min(expansion_priority.get(extra_pos, rank), rank)
        score = max(h.score for h in local)
        existing = {h.line.lineno for h in local}
        extra = 0
        ordered: list[SearchHit] = []
        by_lineno = {h.line.lineno: h for h in local}
        # Allocate the bounded expansion to the best matching section first.
        # Reading from the document beginning used to exhaust the budget on
        # weak earlier tables before a strongly matching late table was opened.
        for pos in sorted(wanted, key=lambda p: (expansion_priority.get(p, len(matched)), p)):
            line = lines[pos]
            if line.lineno in existing:
                ordered.append(by_lineno[line.lineno])
                continue
            cost = len(line.text or "")
            if extra >= cap or added >= EXPAND_MAX_LINES or added_chars + cost > EXPAND_MAX_CHARS:
                continue
            ordered.append(SearchHit(doc=doc, line=line, score=score))
            extra += 1
            added += 1
            added_chars += cost
        # 원래 순서에 없던 일치 줄(줄 목록에서 못 찾은 것)은 뒤에 그대로 둔다.
        missing = [h for h in local if h.line.lineno not in position]
        ordered.sort(key=lambda hit: hit.line.lineno)
        out.extend([*vision, *ordered, *missing])
    return out, added


# --- 기간 요약의 첨부 몫 ------------------------------------------------------------

#: 기간 요약에서 첨부 문서 하나가 「일치 줄」 로 여는 줄 수(상한의 몫). 나머지는 구조 구간이다.
SUMMARY_MATCH_SHARE = 3
#: 일치 줄이 없을 때 첫머리 뒤에 따로 남기는 합계 행 수.
SUMMARY_TOTAL_ROWS = 4


def attachment_window(doc, lines, *, query: str, cap: int, whole: bool = False):
    """기간 요약에서 **첨부 문서 하나**가 받는 줄(B-111). `(줄 — 원래 순서, 더한 구조 줄 수, 방식)`.

    채널 대화는 최근 `cap` 줄(꼬리)을 받는다. 첨부에 같은 규칙을 쓰면 긴 표의 **꼬리**만 남아
    제목·헤더가 빠지고, 모델은 숫자가 어느 열인지 모른다. 첨부는 시각이 한 값이라 「최근」 이
    뜻이 없다. 그래서

    - `all` — 상한 안이면 전부
    - `match` — 질문 낱말이 본문에 맞으면 그 줄과 구조 구간(제목·헤더·구분선·이웃 행·합계)
    - `head` — 안 맞으면 첫머리(제목·개요·표 헤더)와 합계 행

    결정적 규칙이다(LLM 없음). 권한 판정은 하지 않는다 — `doc` 는 이미 보이는 문서다.
    """
    from . import search_index

    lines = list(lines)
    cap = max(1, int(cap))
    if len(lines) <= cap:
        return lines, 0, "all"
    tokens = search_index.tokens_of(query) if query else []
    scored = []
    if tokens:
        for line in lines:
            score = search_index.score_line(tokens, query, "", line.text or "")
            if score:
                scored.append(SearchHit(doc=doc, line=line, score=score))
    if scored:
        scored.sort(key=lambda h: (-h.score, h.line.lineno))
        matched = scored[: max(1, cap // SUMMARY_MATCH_SHARE)]
        expanded, _added = expand_structure(matched, whole=whole)
        keep = {h.line.lineno for h in matched}
        for hit in expanded:
            if len(keep) >= cap:
                break
            keep.add(hit.line.lineno)
        return [ln for ln in lines if ln.lineno in keep], max(0, len(keep) - len(matched)), "match"
    totals = [ln for ln in lines if _TOTAL.search(ln.text or "")][:SUMMARY_TOTAL_ROWS]
    head_room = max(1, cap - len(totals))
    keep = {ln.lineno for ln in lines[:head_room]} | {ln.lineno for ln in totals}
    return [ln for ln in lines if ln.lineno in keep], 0, "head"


def budget_blocks(parts, kinds, *, budget: int, priority: str):
    """요약 근거 블록을 글자 예산 안에서 고른다 — **lane 별 몫**을 먼저 보장한다(B-111).

    `parts` 는 `(블록, 출처, 줄)` 목록, `kinds` 는 블록마다 `attachment`·`chat`. 우선 lane 이
    예산을 다 먹지 않게 상대 lane 에 몫(첨부 우선이면 채팅 1/8, 아니면 첨부 1/4)을 떼어 둔다 —
    예전에는 채널 문서가 앞에 있어 첨부 블록이 늘 먼저 「한도 초과」 로 빠졌다. 몫을 못 쓰면
    남은 자리는 다시 원래 순서로 채운다. 돌려주는 것은 `(고른 위치, 뺀 위치)` — 원래 순서다.
    """
    primary = "attachment" if priority == PRIORITY_ATTACHMENT else "chat"
    other = "chat" if primary == "attachment" else "attachment"
    reserve_share = 8 if primary == "attachment" else 4
    has_other = any(k == other for k in kinds)
    reserve = budget // reserve_share if has_other else 0
    chosen: set[int] = set()
    used = 0

    def size(index: int) -> int:
        return len(parts[index][0]) + (2 if chosen else 0)

    def take(index: int, limit: int) -> None:
        nonlocal used
        cost = size(index)
        if used + cost <= limit:
            chosen.add(index)
            used += cost

    order = list(range(len(parts)))
    for index in order:
        if kinds[index] == primary:
            take(index, budget - reserve)
    for index in order:
        if kinds[index] == other:
            take(index, budget)
    for index in order:
        if index not in chosen:
            take(index, budget)
    picked = [i for i in order if i in chosen]
    omitted = [i for i in order if i not in chosen]
    return picked, omitted


# --- 합치기 -------------------------------------------------------------------


#: 관측용 답변 경로 이름(`arrange(path=…)`, QA `lane_stats[].path`). 고정 낱말이다.
PATH_ANSWER = "answer"
PATH_ADVISE = "advise"
PATH_SUMMARIZE = "summarize"
PATH_FOLLOWUP = "followup"
PATH_SCOPED = "scoped"
PATHS = frozenset({PATH_ANSWER, PATH_ADVISE, PATH_SUMMARIZE, PATH_FOLLOWUP, PATH_SCOPED})


def _grouped(hits: list[SearchHit]) -> list[SearchHit]:
    """문서가 처음 나온 순서대로 묶고, 문서 안은 Vision 전사 → 원래 줄 순서(재개방용)."""
    groups: dict[str, list[SearchHit]] = {}
    for hit in hits:
        groups.setdefault(_doc_key(hit), []).append(hit)
    out: list[SearchHit] = []
    for group in groups.values():
        out.extend(sorted(group, key=lambda h: (not is_vision(h), h.line.lineno)))
    return out


def is_question_attachment(hit: SearchHit) -> bool:
    """이번 질문에 붙여 올린 파일에서 만든 임시 근거 줄(`pilot._question_file_hits`)."""
    doc = hit.doc
    return doc.channel_id is None and Path(str(doc.path)).name == "__question_attachment__.txt"


@dataclass
class Arranged:
    hits: list[SearchHit]
    stats: dict = field(default_factory=dict)


def _ranked(hits: list[SearchHit], body: dict | None = None) -> list[SearchHit]:
    """본문 점수 → 점수 → 최근순(`ArchiveStore._rank` 와 같은 뼈대). 시각 없는 줄은 뒤로."""
    out = list(hits)
    out.sort(key=lambda h: h.line.ts or "", reverse=True)
    out.sort(key=lambda h: -int(h.score or 0))
    if body is not None:
        out.sort(key=lambda h: -body.get(_key(h), 0))
    return out


#: 파일 **이름만** 질문 낱말에 맞은 첨부에서 남기는 첫머리 줄 수(제목·개요).
#:
#: 첨부 줄의 발화자 칸은 파일 이름이라(`attachment_reader.as_archive_doc`), 이름이 질문 낱말을
#: 가지면 본문 모든 줄이 같은 점수로 맞는다. 그대로 두면 60행 표의 아무 행이나 근거 자리를
#: 채우고 정작 일치한 행·합계는 밀린다. 이름이 맞았다는 사실은 「이 문서가 관련 있다」 까지만
#: 말한다 — 그래서 첫머리만 남기고, 본문이 맞은 줄이 먼저 선다.
FILENAME_ONLY_OPENING = 3


def _body_scores(hits: list[SearchHit], query: str) -> dict:
    """파일 이름을 제외한 본문·절 제목·표 헤더 점수. 전사 줄은 본문 그대로 센다."""
    from . import search_index

    tokens = search_index.tokens_of(query)
    if not tokens:
        return {}
    scores = {
        _key(h): search_index.score_line(tokens, query, "", h.line.text or "") for h in hits
    }
    # The store and the final lane ranking must use the same section context.
    # Otherwise header-inherited hits are discarded as filename-only matches.
    from .content_retrieval import scored_lines

    groups: dict[str, list[SearchHit]] = {}
    for hit in hits:
        if is_attachment_doc(hit.doc) and not is_vision(hit):
            groups.setdefault(_doc_key(hit), []).append(hit)
    for group in groups.values():
        wanted = {h.line.lineno: _key(h) for h in group}
        for line, score in scored_lines(group[0].doc, query, tokens):
            if line.lineno in wanted:
                scores[wanted[line.lineno]] = score
    return scores


def _drop_filename_only(hits: list[SearchHit], body: dict, rejected: Counter) -> list[SearchHit]:
    """본문이 안 맞고 파일 이름만 맞은 줄은 문서마다 첫머리 몇 줄만 남긴다."""
    if not body:
        return hits
    opening: dict[str, list[int]] = {}
    for hit in hits:
        if not body.get(_key(hit)) and not is_vision(hit):
            opening.setdefault(_doc_key(hit), []).append(hit.line.lineno)
    keep_lines = {
        doc: set(sorted(linenos)[:FILENAME_ONLY_OPENING]) for doc, linenos in opening.items()
    }
    out = []
    for hit in hits:
        kept = body.get(_key(hit)) or is_vision(hit)
        if kept or hit.line.lineno in keep_lines.get(_doc_key(hit), ()):
            out.append(hit)
        else:
            rejected["filename_only_match"] += 1
    return out


def _pick(lane: list[SearchHit], slots: int, per_document: int) -> list[SearchHit]:
    """순서를 지킨 채 문서마다 `per_document` 줄까지 먼저, 남은 자리는 나머지로."""
    if slots <= 0:
        return []
    if per_document <= 0 or len(lane) <= slots:
        return lane[:slots]
    counts: Counter = Counter()
    first, rest = [], []
    for hit in lane:
        key = _doc_key(hit)
        if counts[key] < per_document:
            counts[key] += 1
            first.append(hit)
        else:
            rest.append(hit)
    return (first + rest)[:slots]


def _semantic_mix(lexical, semantic):
    """Keep the first three lexical matches, then admit one revalidated vector hit.

    The source score and coordinates are untouched. Candidate admission is
    bounded upstream; lexical fallback order is identical when vectors are empty.
    """
    left = list(lexical)
    existing = {_key(hit) for hit in left}
    semantic = [hit for hit in semantic if _key(hit) not in existing]
    out = []
    for hit in semantic:
        out.extend(left[:3])
        del left[:3]
        out.append(hit)
    return [*out, *left]


def arrange(
    question: str,
    hits,
    *,
    limit: int,
    plan: LanePlan | None = None,
    seed=(),
    lanes=None,
    named_hits=(),
    semantic_hits=(),
    digest_keys=frozenset(),
    per_document: int = 0,
    terms=None,
    query: str = "",
    reopen: bool = False,
    path: str = PATH_ANSWER,
) -> Arranged:
    """후보를 lane 별로 나눠 질문 유형대로 다시 줄 세운다. **권한 판정은 하지 않는다.**

    `hits` 는 기존 검색·길잡이·질문 첨부·실시간을 합친 목록이다. `lanes` 는 저장소가 lane
    별로 따로 줄 세운 후보(`ArchiveStore.search_lanes`)라 섞인 순위표에서 밀린 첨부가 여기
    남아 있다. 둘 다 요청자의 현재 권한으로 이미 거른 것이다.

    `reopen=True` 는 **다시 연 원문 좌표**(후속 질문의 `EvidenceRef`·이전 근거)를 줄 세울
    때다. 그 줄들은 이전 답이 이미 고르고 구조 구간까지 연 것이라 다시 고르지 않는다 —
    파일 이름만 맞은 줄 덜기·구조 구간 더하기·점수 재정렬을 하지 않고, 들어온 순서를 지킨 채
    lane 순서(질문 첨부 → 지목 파일 → 우선 lane → 나머지)와 Vision 우선만 적용한다.
    「방금 파일 표로 다시」 처럼 새 낱말이 본문에 안 맞는 질문에서 표 헤더·합계가 빠지지 않게다.

    `path` 는 관측용 고정 낱말(`PATHS`)이다 — 어느 답변 경로가 lane 을 거쳤는지 센다.
    """
    started = time.perf_counter_ns()
    plan = plan or plan_for(question, terms)
    limit = max(1, int(limit))
    seen: set = set()
    seed_keys = {_key(h) for h in seed or ()}
    lexical_keys = {
        _key(hit)
        for source in (
            hits or (), named_hits or (),
            getattr(lanes, "attachments", ()) or (), getattr(lanes, "chat", ()) or (),
        ) for hit in source
    }
    pool: list[SearchHit] = []
    for source in (
        seed or (),
        named_hits or (),
        hits or (),
        getattr(lanes, "attachments", ()) or (),
        getattr(lanes, "chat", ()) or (),
        semantic_hits or (),
    ):
        for hit in source:
            key = _key(hit)
            if key in seen:
                continue
            seen.add(key)
            pool.append(hit)

    # 같은 이미지에 AI 전사가 있으면 그 이미지의 로컬 OCR 줄은 뺀다(`_with_image_guide` 와 같은 규칙).
    from .image_guide import VISION_TRANSCRIPT_LABEL

    transcript_docs = {
        str(h.doc.path) for h in pool if (h.line.text or "").startswith(VISION_TRANSCRIPT_LABEL)
    }
    rejected: Counter = Counter()
    named_keys = {_key(h) for h in named_hits or ()}
    semantic_keys = {_key(h) for h in semantic_hits or ()}
    semantic_only_keys = semantic_keys - lexical_keys
    current: list[SearchHit] = []
    named: list[SearchHit] = []
    attachments: list[SearchHit] = []
    digest: list[SearchHit] = []
    chat: list[SearchHit] = []
    live: list[SearchHit] = []
    for hit in pool:
        key = _key(hit)
        if key in seed_keys:
            current.append(hit)
            continue
        kind = hit_kind(hit)
        if kind == "live":
            live.append(hit)
            continue
        if kind == "attachment":
            if str(hit.doc.path) in transcript_docs and not is_vision(hit):
                rejected["ocr_superseded_by_vision"] += 1
                continue
            # 지목 파일 본문은 저장소가 이름(과 확정된 rhwp 별칭)으로 고른 것이다. 파일 칸
            # 이름이 질문 표기와 달라도(보고서.hwp → 보고서.pdf) 그 자리에 선다.
            if key in named_keys or (
                plan.named and any(name_matches(n, file_name(hit)) for n in plan.named)
            ):
                named.append(hit)
            else:
                attachments.append(hit)
            continue
        if key in digest_keys:
            digest.append(hit)
        else:
            chat.append(hit)

    if reopen:
        # 이미 고른 줄이다 — 덜거나 다시 매기지 않고 문서끼리만 묶는다.
        attachments = _grouped(attachments)
        named = _grouped(named)
    else:
        body = _body_scores([*attachments, *named], query or question)
        # Revalidated semantic hits need not share words with the question.
        # A lexical-only test here would silently discard the entire vector lane.
        vectors = [h for h in attachments if _key(h) in semantic_only_keys]
        lexical = [h for h in attachments if _key(h) not in semantic_only_keys]
        protected = [h for h in lexical if _key(h) in semantic_keys]
        lexical = [h for h in lexical if _key(h) not in semantic_keys]
        attachments = _semantic_mix(
            _ranked([*_drop_filename_only(lexical, body, rejected), *protected], body), vectors
        )
        # 저장소가 이름으로 골라 연 줄(`named_hits` — 일치 줄과, 정리 요청이면 첫머리)은 덜지
        # 않는다. 그 문서를 보라는 것이 질문이고, 첫머리는 본문이 질문 낱말을 안 가져도
        # 내용을 정리할 수 있게 일부러 연 것이다. 그 밖의 줄(이름만 맞은 일반 후보)만 던다.
        chosen = [h for h in named if _key(h) in named_keys]
        named = [
            *_ranked(chosen, body),
            *_ranked(
                _drop_filename_only([h for h in named if _key(h) not in named_keys], body, rejected),
                body,
            ),
        ]
    if plan.priority != PRIORITY_CHAT:
        # 파일 질문에서 업로드 안내 줄은 맨 뒤 — 파일명만 맞힌 줄이 본문 자리를 먹지 않게.
        chat.sort(key=is_file_notice)
    chat_pool = [*digest, *chat] if plan.priority != PRIORITY_CHAT else [*chat, *digest]
    if semantic_keys and not reopen:
        chat_pool = _semantic_mix(
            [h for h in chat_pool if _key(h) not in semantic_only_keys],
            [h for h in chat_pool if _key(h) in semantic_only_keys],
        )

    named_pick = _pick(named, limit, per_document)
    remaining = max(0, limit - len(named_pick))
    if plan.priority == PRIORITY_CHAT:
        att_floor = min(len(attachments), max(2, limit // 4), remaining)
        chat_pick = _pick(chat_pool, remaining - att_floor, 0)
        att_pick = _pick(attachments, remaining - len(chat_pick), per_document)
    elif plan.priority == PRIORITY_ATTACHMENT:
        chat_floor = min(len(chat_pool), limit // 8, remaining)
        att_pick = _pick(attachments, remaining - chat_floor, per_document)
        chat_pick = _pick(chat_pool, remaining - len(att_pick), 0)
    else:
        att_floor = min(len(attachments), limit // 4, remaining)
        chat_floor = min(len(chat_pool), limit // 4, remaining - att_floor)
        att_pick = _pick(attachments, att_floor, per_document)
        chat_pick = chat_pool[:chat_floor]
        taken = {_key(h) for h in (*att_pick, *chat_pick)}
        rest = _ranked(
            [h for h in (*attachments, *chat_pool) if _key(h) not in taken]
        )[: max(0, remaining - len(att_pick) - len(chat_pick))]
        rest_keys = {_key(h) for h in rest}
        # 몫을 채운 뒤 남은 자리는 두 lane 을 한 순위로. lane 안 순서는 그대로 둔다.
        att_pick += [h for h in attachments if _key(h) in rest_keys]
        chat_pick += [h for h in chat_pool if _key(h) in rest_keys]
    rejected["over_budget"] += (len(attachments) - len(att_pick)) + (len(named) - len(named_pick))

    expand_started = time.perf_counter_ns()
    if reopen:
        named_out, named_added = _grouped(named_pick), 0
        att_out, att_added = _grouped(att_pick), 0
    else:
        named_out, named_added = expand_structure(named_pick, whole=plan.whole)
        att_out, att_added = expand_structure(att_pick, whole=plan.whole)
    expand_ms = (time.perf_counter_ns() - expand_started) // 1_000_000

    if plan.priority == PRIORITY_CHAT:
        ordered = [*current, *named_out, *chat_pick, *live, *att_out]
    else:
        ordered = [*current, *named_out, *att_out, *chat_pick, *live]

    stats = {
        "path": path if path in PATHS else PATH_ANSWER,
        "reopen": int(bool(reopen)),
        "priority": plan.priority,
        "whole": int(plan.whole),
        "named": len(plan.named),
        # 확장자 없이 이름 줄기로 가리킨 파일 수(운영 사례 B). `named` 에 포함된다.
        "namedImplied": len(plan.named) if plan.implied else 0,
        "semanticSelected": sum(1 for h in ordered if _key(h) in semantic_keys),
        "attachmentCandidates": len(attachments) + len(named),
        "chatCandidates": len(chat) + len(digest),
        "liveCandidates": len(live),
        "attachmentSelected": len(att_pick) + len(named_pick),
        "chatSelected": len(chat_pick),
        "liveSelected": len(live),
        "digestSelected": sum(1 for h in chat_pick if _key(h) in digest_keys),
        "currentQuestionAttachmentSelected": sum(
            1 for h in current if getattr(h.doc, "channel_id", None) is None
        ),
        "namedAttachmentSelected": len(named_pick),
        "tableExpandedLines": named_added + att_added,
        "attachmentRejectedByReason": dict(sorted(rejected.items())) if rejected else {},
        "inputAttachmentLines": sum(1 for h in ordered if hit_kind(h) == "attachment"),
        "inputChatLines": sum(1 for h in ordered if hit_kind(h) != "attachment"),
        "expandMs": expand_ms,
        "arrangeMs": (time.perf_counter_ns() - started) // 1_000_000,
    }
    return Arranged(hits=ordered, stats=stats)


# --- 지목했지만 본문을 못 쓴 파일 ---------------------------------------------------

#: 지목한 파일을 근거로 못 쓴 이유 — 사람이 할 일이 다르므로 섞지 않는다.
#: 변환 실패는 원본 확인·재변환, 대기는 기다림, 일부 변환은 원본에서 나머지 확인,
#: 본문 없음은 변환은 끝났지만 근거로 쓸 글자가 없다(빈 문서·삭제된 메시지·스캔본).
UNRESOLVED_LABELS = {
    "conversion_failed": "변환 실패",
    "conversion_pending": "변환 대기",
    "partial": "일부만 변환",
    "empty_body": "본문 없음",
    # rhwp 위임 HWP(B-111 2단계). 실패가 아니다 — 사람이 고칠 것이 없거나(대기) 다르다(연결).
    "rhwp_pending": "rhwp 변환 대기",
    "rhwp_link_ambiguous": "변환 PDF 연결 미확인",
    # 답변의 수집 상태(B-113 3-3). 권한 있는 최신 첨부를 찾았지만 근거 줄이 못 된 경우를 가른다.
    "indexed_miss": "변환 완료·검색 누락",
    "status_unknown": "상태 확인 불가",
    "no_evidence": "확인된 자료 없음",
}
_FAILED_STATES = frozenset(
    {"failed", "blocked", "unsupported", "download_or_extract_failed"}
)
_PENDING_STATES = frozenset({"pending", "pending_review", "unknown", ""})


def partial_label(coverage: dict, transcribed=()) -> str:
    """부분 변환 표시 — 「일부만 변환 — 확인 3/4쪽 · 미확인 4쪽」(B-113 3-3).

    `transcribed` 는 **이번 근거에 붙은** PDF Vision 전사 쪽 번호다(`pdf_vision_guide`). 그 쪽은
    읽은 쪽으로 세고 미확인·그림 미해독 목록에서 뺀다 — 근거에 그 쪽 본문이 있는데 「미확인」 이라
    말하면 사람은 그 쪽을 다시 열어 본다. 모르는 값이면 기본 낱말만.
    """
    head = UNRESOLVED_LABELS["partial"]
    total, converted = coverage.get("total"), coverage.get("converted")
    if total is None or converted is None:
        return head
    unit = {"page": "쪽", "sheet": "시트"}.get(str(coverage.get("unit") or ""), "개")
    done = {int(p) for p in transcribed or ()}
    missing = [n for n in coverage.get("missing") or () if n not in done]
    unverified = [n for n in coverage.get("unverified") or () if n not in done]
    gained = len(done & {*(coverage.get("missing") or ()), *(coverage.get("unverified") or ())})
    read = min(int(total), int(converted) + gained)

    def _pages(values) -> str:
        shown = ", ".join(str(n) for n in values[:8])
        return shown + (f" 외 {len(values) - 8}" if len(values) > 8 else "")

    note = f"확인 {read}/{total}{unit}"
    if missing:
        note += f" · 미확인 {_pages(missing)}{unit}"
    if unverified:
        note += f" · 그림 미해독 {_pages(unverified)}{unit}"
    used = sorted(done & {*(coverage.get("missing") or ()), *(coverage.get("unverified") or ())})
    if used:
        note += f" · AI 문서 전사 {_pages(used)}{unit}"
    return f"{head} — {note}"


def unresolved_code(state: str) -> str:
    state = str(state or "")
    if state in _FAILED_STATES:
        return "conversion_failed"
    if state == "partial":
        return "partial"
    if state in _PENDING_STATES:
        return "conversion_pending"
    return "empty_body"


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _effective_code(item, relations) -> str:
    """지목 파일 하나의 미확인 사유 코드. rhwp 위임 원본은 **연결된 PDF 의 상태**로 본다.

    위임 원본의 staging 상태는 `unsupported` 다. 그대로 읽으면 「변환 실패」 가 되는데,
    실패가 아니다 — 변환은 rhwp 가 하고 근거는 그 PDF 다(B-111 2단계).
    """
    from .archive import rhwp_link

    if not rhwp_link.is_delegated(item):
        return unresolved_code(getattr(item, "conversion_state", ""))
    link = relations.of_hwp(item)
    if link is None or link.state == rhwp_link.WAITING:
        return "rhwp_pending"
    if link.state != rhwp_link.LINKED or link.other is None:
        return "rhwp_link_ambiguous"
    return unresolved_code(getattr(link.other, "conversion_state", ""))


def unresolved_named_codes(
    root, names, found, scopes, *, removed=frozenset(), staged=None
) -> list[tuple[str, str]]:
    """지목했지만 본문을 근거로 못 쓴 파일과 그 이유 **코드**(`UNRESOLVED_LABELS` 의 키).

    **보이는 채널(`scopes` = {(workspace, channel_id)})의 첨부만 본다.** 권한 밖에 같은 이름이
    있다는 사실도 알려 주지 않는다(원칙 3). 보이는 곳에 그런 파일이 없으면 아무 말도 하지
    않는다 — 「없는 파일」 을 「변환 실패」 로 만들면 사람이 엉뚱한 것을 고친다.

    삭제된 메시지에 붙은 파일은 없는 파일이다(`removed`). `staged` 를 주면 staging 을 다시
    훑지 않는다(같은 질문에서 rhwp 별칭을 판정하느라 이미 읽은 것).
    """
    missing = [n for n in names or () if n and n not in set(found or ())]
    if not missing:
        return []
    from .archive import rhwp_link

    if staged is None:
        from . import attachment_review

        try:
            staged = attachment_review.scan(root)
        except Exception:  # noqa: BLE001 - 표시 한 줄이 답변을 막지 않는다
            return []
    items = [
        item for item in rhwp_link.visible(staged, scopes)
        if not rhwp_link.is_removed(item, removed)
    ]
    relations = None
    out: list[tuple[str, str]] = []
    for name in missing:
        matched = [item for item in items if name_matches(name, str(item.name or ""))]
        if not matched:
            continue
        if relations is None:
            relations = rhwp_link.resolve(items, removed=removed)
        # 최신은 Slack 메시지 시각으로 본다(없으면 staging 시각). 한 번의 수집이 여러 파일을
        # 같은 초에 staging 하므로 staging 시각만으로는 다시 올린 판을 가르지 못한다.
        latest = max(
            matched,
            key=lambda item: (
                rhwp_link.moment(item) or _EPOCH,
                str(getattr(item, "staged_at", "") or ""),
            ),
        )
        out.append((name, _effective_code(latest, relations)))
    return out


def unresolved_named(
    root, names, found, scopes, *, removed=frozenset(), staged=None
) -> list[tuple[str, str]]:
    """`unresolved_named_codes` 의 사람 낱말판 — 답변 끝 `미확인 항목:` 줄에 쓴다."""
    return [
        (name, UNRESOLVED_LABELS[code])
        for name, code in unresolved_named_codes(
            root, names, found, scopes, removed=removed, staged=staged
        )
    ]


# --- 관측 ---------------------------------------------------------------------

#: 질문 하나에서 lane 판정이 몇 번 돌았나(하위질문마다 한 번). 상한은 검색 경로와 같다.
_LANE_TRAIL_MAX = 8
_lane_trail: ContextVar[list[dict] | None] = ContextVar("tybot_lane_trail", default=None)


def begin_lane_trail() -> None:
    """이 질문의 lane 숫자 메모장을 새로 연다. 부르지 않은 호출(배치·콘솔)은 모으지 않는다."""
    _lane_trail.set([])


def lane_trail() -> list[dict]:
    return [dict(item) for item in (_lane_trail.get() or [])]


def note_lanes(stats: dict) -> None:
    trail = _lane_trail.get()
    if trail is None or len(trail) >= _LANE_TRAIL_MAX:
        return
    trail.append(dict(stats))


def annotate_last(path: str, extra: dict) -> None:
    """방금 남긴 `path` 기록에 키를 더한다(예: 호출 뒤에야 아는 `inputBudget`). 없으면 새로 남긴다."""
    trail = _lane_trail.get()
    if trail is None:
        return
    if trail and trail[-1].get("path") == path:
        trail[-1].update(extra)
        return
    note_lanes({"path": path, **extra})


# --- 파일 추적(QA `lane_stats.fileTrace`, B-113 3-3) ---------------------------------
#
# 계약: lane 기록 한 건마다 `fileTrace` 사전 하나. **파일 ID 와 고정 코드뿐**이다(이름·본문 없음).
#   candidates : 단서·지목·상태 진단이 후보로 본 파일 ID(요청자 권한으로 이미 거른 것)
#   input      : 이번 모델 입력(`<원문>`)에 줄이 들어간 첨부 파일 ID(들어간 순서)
#   sources    : 최종 답변 출처(EvidenceRef)의 첨부 파일 ID — 답이 나간 뒤 `with_file_sources`
#   excluded   : [{"fileId": ID, "code": 고정 코드}] — 후보였지만 입력에 못 든 이유
#                (`UNRESOLVED_LABELS` 키 · `same_name_other_file`)
#   unverified : 「주의」 — 입력에 **들어간** 파일 탭 복구본 중 공유 상태 확인이 없거나 오래된 것
#                (`file_freshness`). 제외가 아니다. 답변 본문에는 아무것도 붙이지 않는다
FILE_TRACE = "fileTrace"
EXCLUDED_SAME_NAME = "same_name_other_file"
CAUTION_FRESHNESS = "freshness_unverified"


def file_trace(candidates=(), inputs=(), excluded=(), unverified=()) -> dict:
    """`fileTrace` 한 건. 중복은 첫 자리만 남긴다."""
    seen: set[tuple[str, str]] = set()
    rows = []
    for file_id, code in excluded or ():
        if file_id and code and (file_id, code) not in seen:
            seen.add((file_id, code))
            rows.append({"fileId": str(file_id), "code": str(code)})
    return {
        "candidates": list(dict.fromkeys(str(f) for f in candidates or () if f)),
        "input": list(dict.fromkeys(str(f) for f in inputs or () if f)),
        "sources": [],
        "excluded": rows,
        "unverified": list(dict.fromkeys(str(f) for f in unverified or () if f)),
    }


def ref_file_id(ref) -> str:
    """EvidenceRef 의 첨부 파일 ID(`…/attachments/<F>/<rev>.md`). 첨부가 아니면 빈 값."""
    parts = str(getattr(ref, "document_path", "") or "").replace("\\", "/").split("/")
    if "attachments" in parts:
        index = parts.index("attachments")
        if index + 1 < len(parts) - 1:
            return parts[index + 1]
    return ""


def with_file_sources(trail: list[dict], refs) -> list[dict]:
    """답이 나간 뒤 최종 출처 파일 ID 를 `fileTrace.sources` 에 채운다(모든 lane 기록에 같은 값)."""
    sources = list(dict.fromkeys(f for f in (ref_file_id(r) for r in refs or ()) if f))
    out = []
    for item in trail or ():
        item = dict(item)
        if isinstance(item.get(FILE_TRACE), dict):
            item[FILE_TRACE] = {**item[FILE_TRACE], "sources": sources}
        out.append(item)
    return out

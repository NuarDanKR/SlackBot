"""파일 이름을 몰라도 **질문과 파일명에 공통인 단서**로 첨부를 지목한다(B-113).

운영 사례(2026-12-14): 「○○ 현장의 2026년 11월 기준 업무보고 내용을 정리해」 의 대상은
`O 공사팀 업무보고 취합본(2026.11월말 기준)_○○.pdf` 였다. 사용자는 긴 파일 이름을 말하지
않는다. `evidence_lanes.implied_files` 는 **파일 이름 줄기 전체**가 질문에 있어야 지목하므로
이 파일을 못 잡았고, 본문에는 현장명이 반복되지 않아 본문 점수로는 같은 채널의 다른 보고서
(본문에 「2026년 11월」 이 적힌 미수금 보고서 등)에 밀려 근거 자리에서 잘렸다.

## 규칙(결정적, 모델 호출 없음)

단서는 세 종류다.

- **식별어** — 파일명 낱말 중 일반어(`GENERIC`)가 아닌 것(현장명·사업명·고유명사). 질문에
  있어야 한다. 3자 이상은 질문 안 어디에 있어도(공백 무시), 2자는 질문 낱말과 정확히 같을 때만
- **문서 종류** — 업무보고·보고서·회의록·현황 같은 낱말이 파일명과 질문 양쪽에 있다
- **기준월** — 「2026.11월말 / 2026년 11월 / 2026-11 / 26년 11월」 을 같은 (연, 월)로 본다.
  파일명에 없으면 본문 첫머리에서 찾는다. 질문과 **다른 달**이면 그 파일은 후보가 아니다

지목하려면 식별어가 **하나 이상**이고 단서가 **둘 이상**이어야 한다. 「업무보고」·「2026」·
「11월」 같은 일반 단서만으로는 어떤 파일도 확정하지 않는다. 가장 높은 점수의 파일 이름이
하나면 지목, 둘 이상이면 **모호** — 고르지 않고 후보(파일명·채널·날짜)를 보여 주며 되묻는다
(`clarify.ask`). 후보가 `MAX_AMBIGUOUS` 를 넘거나 질문이 여러 문서를 원하면(전체·비교) 지목도
되물음도 하지 않는다 — 그건 한 파일을 가리킨 질문이 아니다.

## 경계

- **권한은 여기서 판정하지 않는다.** 후보는 `ArchiveStore.attachment_files` 가 요청자의 현재
  권한·최신 판·삭제 거름으로 이미 고른 것이다. 권한 밖 파일은 이름조차 여기 오지 않는다
- 파일명은 **후보 식별**에만 쓴다. 답변의 사실은 지목한 파일의 본문 줄에서만 나온다
- 기준월(문서가 다루는 달)과 업로드 날짜는 다르다. 업로드 날짜로 기준월을 추정하지 않는다
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))

#: 파일을 가리키지 못하는 일반어. 문서 종류·기간·조직 단위·판 표시. **식별어가 아니다.**
GENERIC = frozenset(
    {
        "보고",
        "보고서",
        "업무보고",
        "주간보고",
        "월간보고",
        "일일보고",
        "주간",
        "월간",
        "일일",
        "월보",
        "주보",
        "취합",
        "취합본",
        "기준",
        "기준일",
        "월말",
        "월초",
        "현황",
        "현황표",
        "자료",
        "내용",
        "파일",
        "첨부",
        "문서",
        "최종",
        "최종본",
        "수정",
        "수정본",
        "초안",
        "회의",
        "회의록",
        "공사",
        "공사팀",
        "현장",
        "본부",
        "계획",
        "실적",
        "정리",
        "요약",
        "사본",
        "양식",
        "붙임",
        "별첨",
        "송부",
        "제출",
        "검토",
        "결과",
        "결과보고",
        "보고자료",
        "업무",
        "금월",
        "차월",
        "전월",
        "당월",
        "익월",
        "년",
        "월",
        "말",
        "팀",
        "final",
        "rev",
        "ver",
        "copy",
        "pdf",
        "hwp",
        "hwpx",
        "xlsx",
        "docx",
        "pptx",
    }
)
#: 문서 종류 낱말 — 파일명과 질문 **양쪽에** 있으면 단서 하나.
DOC_TYPES = (
    "업무보고",
    "주간보고",
    "월간보고",
    "일일보고",
    "결과보고",
    "보고서",
    "회의록",
    "현황",
    "계획",
    "실적",
    "월보",
    "주보",
    "취합본",
    "보고",
)
#: 파일명 낱말에 붙은 문서 종류 꼬리(「미수금보고서」 → 식별어 「미수금」).
_TYPE_SUFFIXES = tuple(sorted({*DOC_TYPES, "보고서", "현황표"}, key=len, reverse=True))
#: 모호할 때 보여 줄 후보 상한. 넘으면 한 파일을 가리킨 질문이 아니다 — 되묻지 않는다.
MAX_AMBIGUOUS = 5
#: 본문 첫머리에서 기준월을 찾는 줄 수(파일명에 기준월이 없을 때만).
OPENING_LINES = 12

_YM4 = re.compile(r"(?<!\d)(20\d{2})\s*(?:년\s*|[.\-/]\s*)(\d{1,2})(?!\d)")
_YM2 = re.compile(r"(?<![\d.])(\d{2})\s*년\s*(\d{1,2})\s*월")
_MONTH = re.compile(r"(?<![\d.])(\d{1,2})\s*월")
_WORD = re.compile(r"[가-힣]+|[a-z]+")
#: 여러 문서를 원하는 질문 — 한 파일을 지목하지 않는다.
_MANY = re.compile(r"전체|모두|전부|모든|비교|목록|리스트|각\s*현장|현장별|파일들|자료들")


def _nfc(text: str) -> str:
    return unicodedata.normalize("NFC", str(text or "")).lower()


def periods(text: str) -> frozenset[tuple[int, int]]:
    """글에 적힌 (연, 월). 연 없이 월만 있으면 `(0, 월)`. 「2026.11.30」 은 (2026, 11)."""
    value = _nfc(text)
    found: set[tuple[int, int]] = set()
    spans: list[tuple[int, int]] = []
    for pattern, century in ((_YM4, 0), (_YM2, 2000)):
        for m in pattern.finditer(value):
            year, month = int(m.group(1)) + century, int(m.group(2))
            if 1 <= month <= 12:
                found.add((year, month))
                spans.append(m.span())
    for m in _MONTH.finditer(value):
        if any(a <= m.start() < b for a, b in spans):
            continue
        month = int(m.group(1))
        if 1 <= month <= 12 and not any(fm == month for _y, fm in found):
            found.add((0, month))
    return frozenset(found)


def _strip_periods(text: str) -> str:
    value = _nfc(text)
    for pattern in (_YM4, _YM2, _MONTH):
        value = pattern.sub(" ", value)
    return value


def _identifiers(name: str) -> tuple[str, ...]:
    """파일 이름의 식별어 — 일반어·문서 종류 꼬리·기간을 뺀 낱말."""
    stem = Path(_nfc(name)).stem if Path(_nfc(name)).suffix else _nfc(name)
    out: list[str] = []
    for word in _WORD.findall(_strip_periods(stem)):
        for suffix in _TYPE_SUFFIXES:
            if word.endswith(suffix) and len(word) - len(suffix) >= 2:
                word = word[: -len(suffix)]
                break
        if len(word) < 2 or word in GENERIC:
            continue
        out.append(word)
    return tuple(dict.fromkeys(out))


def _period_match(want, have) -> bool | None:
    """질문 기간과 파일 기간이 맞나. 어느 쪽이든 모르면 `None`(판정 안 함)."""
    if not want or not have:
        return None
    for wy, wm in want:
        for hy, hm in have:
            if wm == hm and (not wy or not hy or wy == hy):
                return True
    return False


def _label(period) -> str:
    year, month = period
    return f"{year}년 {month}월" if year else f"{month}월"


@dataclass(frozen=True)
class FileCandidate:
    """요청자가 지금 볼 수 있는 첨부 하나(최신 판). 본문은 첫머리 몇 줄만."""

    name: str
    channel: str = ""
    workspace: str = ""
    channel_id: str = ""
    file_id: str = ""
    #: Slack 에 올라온 날(KST). 기준월이 아니다 — 후보를 구분하는 표시에만 쓴다.
    uploaded: str = ""
    opening: tuple[str, ...] = ()

    @property
    def key(self) -> tuple[str, str, str]:
        """문서의 **정체성** — 워크스페이스·채널 ID·파일 ID. 이름이 같아도 다른 문서다."""
        return (self.workspace, self.channel_id, self.file_id)

    def choice(self) -> str:
        from .channels import source_label

        bits = [b for b in (source_label(self.channel) if self.channel else "", self.uploaded) if b]
        return f"{self.name} — {' · '.join(bits)}" if bits else self.name


def uploaded_day(message_ts: str) -> str:
    """Slack 메시지 ts → KST 날짜. 모르면 빈 값."""
    try:
        return datetime.fromtimestamp(float(message_ts), tz=UTC).astimezone(KST).date().isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return ""


@dataclass
class CueMatch:
    """단서 판정 결과. `names` 가 있으면 지목, `choices` 가 있으면 되물음."""

    #: 지목한 문서 **하나**(정체성 그대로). 본문은 이 좌표로만 연다 — 이름으로 다시 찾지 않는다.
    selected: tuple[FileCandidate, ...] = ()
    choices: tuple[FileCandidate, ...] = ()
    #: 후보가 `MAX_AMBIGUOUS` 를 넘어 목록 대신 물어볼 **부족한 단서**(현장·채널·기준월·문서 종류).
    narrow: tuple[str, ...] = ()
    #: `narrow` 일 때 같은 점수의 (볼 수 있는) 후보 수. 이름은 싣지 않는다.
    too_many: int = 0
    #: 기준월 표기가 파일명과 본문에서 다른 지목 파일 — `(파일명, 사람 낱말)`.
    notes: list[tuple[str, str]] = field(default_factory=list)
    #: 관측용 숫자(파일명·질문 없음).
    stats: dict = field(default_factory=dict)

    @property
    def names(self) -> tuple[str, ...]:
        """지목한 문서의 표시 이름(관측·미확인 표시용). 본문 조회 열쇠가 아니다 — `keys` 다."""
        return tuple(c.name for c in self.selected)

    @property
    def keys(self) -> frozenset[tuple[str, str, str]]:
        return frozenset(c.key for c in self.selected)

    @property
    def ambiguous(self) -> bool:
        return bool(self.choices or self.narrow)


def worth_trying(question: str) -> bool:
    """질문에 기간·문서 종류 단서가 하나라도 있나. 없으면 파일 목록을 읽지 않는다(지목 불가)."""
    q = _nfc(question)
    compact = re.sub(r"\s+", "", q)
    return bool(compact) and (bool(periods(q)) or any(t in compact for t in DOC_TYPES))


def match(question: str, candidates) -> CueMatch:
    """질문 단서로 후보 첨부 중 하나를 지목하거나, 모호하면 되물을 후보를 돌려준다."""
    from . import search_index

    q = _nfc(question)
    compact = re.sub(r"\s+", "", q)
    if not compact or _MANY.search(q):
        return CueMatch(stats={"cueCandidates": 0})
    q_words = set(search_index.tokens_of(_strip_periods(q)))
    q_periods = periods(q)
    q_types = {t for t in DOC_TYPES if t in compact}
    scored: list[tuple[int, FileCandidate, list[tuple[str, str]]]] = []
    seen = 0
    for cand in candidates or ():
        seen += 1
        ids = _identifiers(cand.name)
        hits = [w for w in ids if (len(w) >= 3 and w in compact) or w in q_words]
        if not hits:
            continue
        name_periods = periods(Path(cand.name).stem)
        body_periods = periods("\n".join(cand.opening[:OPENING_LINES]))
        notes: list[tuple[str, str]] = []
        file_periods = name_periods or body_periods
        if name_periods and body_periods and _period_match(name_periods, body_periods) is False:
            notes.append(
                (
                    cand.name,
                    "기준월 표기 불일치(파일명 "
                    + ", ".join(sorted(map(_label, name_periods)))
                    + " · 본문 "
                    + ", ".join(sorted(map(_label, body_periods)))
                    + ")",
                )
            )
            file_periods = name_periods | body_periods
        agreed = _period_match(q_periods, file_periods)
        if agreed is False:
            continue  # 다른 달의 같은 현장 보고서
        name_compact = re.sub(r"\s+", "", _nfc(cand.name))
        typed = any(t in name_compact for t in q_types)
        cues = len(hits) + int(bool(agreed)) + int(typed)
        if cues < 2:
            continue
        score = 3 * len(hits) + 2 * int(bool(agreed)) + int(typed)
        scored.append((score, cand, notes))
    stats = {"cueCandidates": seen, "cueMatched": len(scored)}
    if not scored:
        return CueMatch(stats=stats)
    top = max(score for score, _c, _n in scored)
    best: dict[tuple[str, str, str], tuple[FileCandidate, list]] = {}
    for score, cand, notes in scored:
        # 정체성(워크스페이스·채널·파일 ID)으로 묶는다. 이름이 같아도 다른 채널·다른 파일이면
        # 다른 문서다 — 이름으로 합치면 한 번의 지목으로 두 문서가 함께 열린다.
        if score == top:
            best.setdefault(cand.key, (cand, notes))
    if len(best) == 1:
        ((cand, notes),) = best.values()
        return CueMatch(selected=(cand,), notes=list(dict.fromkeys(notes)), stats=stats)
    if len(best) > MAX_AMBIGUOUS:
        # 목록을 다 보여 줄 수 없다. 일반 검색으로 조용히 돌아가지 않고 **부족한 단서**를 묻는다.
        cands = [c for c, _n in best.values()]
        missing: list[str] = []
        if len({c.channel_id for c in cands}) > 1:
            missing.append("채널")
        if not q_periods:
            missing.append("기준월")
        if not q_types:
            missing.append("문서 종류")
        if not missing:
            missing.append("현장·사업명 또는 파일 이름 일부")
        return CueMatch(
            narrow=tuple(missing),
            too_many=len(best),
            stats={**stats, "cueTooMany": len(best)},
        )
    ordered = sorted((c for c, _n in best.values()), key=lambda c: c.uploaded, reverse=True)
    return CueMatch(choices=tuple(ordered), stats={**stats, "cueAmbiguous": len(ordered)})


#: 되물음 문구 — 공통 함수(`clarify.ask`)에 넘긴다. 경로마다 복제하지 않는다.
AMBIGUOUS_LEAD = (
    "질문에 맞는 파일이 여럿이라 임의로 고르지 않고 여쭙니다. 볼 수 있는 후보는 다음과 같습니다."
)
AMBIGUOUS_QUESTION = "어느 파일을 말씀하시는지 파일 이름이나 날짜를 알려 주세요."


def _labels(choices) -> list[str]:
    """후보 표시. 이름·채널·날짜가 같으면 파일 ID 끝자리로 구분한다(다른 문서임을 보이게)."""
    plain = [c.choice() for c in choices]
    counts = {label: plain.count(label) for label in plain}
    return [
        f"{label} · 파일 …{c.file_id[-4:]}" if counts[label] > 1 and c.file_id else label
        for label, c in zip(plain, choices, strict=True)
    ]


def clarify_text(result: CueMatch) -> str:
    """모호할 때의 되물음 — 공통 `clarify.ask`. 후보가 많으면 목록 대신 부족한 단서를 묻는다."""
    from . import clarify

    if result.narrow:
        wanted = "·".join(result.narrow)
        return clarify.ask(
            f"질문에 맞는 파일이 {result.too_many}개라 임의로 고르지 않고 범위를 여쭙니다.",
            (),
            f"{wanted}을(를) 알려 주시면 그 범위로 다시 찾습니다.",
        )
    return clarify.ask(AMBIGUOUS_LEAD, _labels(result.choices), AMBIGUOUS_QUESTION)


__all__ = [
    "AMBIGUOUS_LEAD",
    "AMBIGUOUS_QUESTION",
    "GENERIC",
    "MAX_AMBIGUOUS",
    "CueMatch",
    "FileCandidate",
    "clarify_text",
    "match",
    "periods",
    "uploaded_day",
    "worth_trying",
]

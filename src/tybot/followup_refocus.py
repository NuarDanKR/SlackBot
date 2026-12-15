"""후속 질문이 **다른 문서**를 가리키면 이전 좌표 재개방으로 끝내지 않고 새로 찾는다(B-113 · B-108).

## 운영 사례(2026-12-15)

같은 스레드에서 「○○ 현장 업무보고 정리해」 에 답한 뒤 「해당 현장의 금년도 지난월 업무보고」 를
물었다. 후속 질문 경로(`AnswerEngine._respond_scoped`)는 이전 답의 원문 좌표 40개만 다시 열었다
(요약 의도는 `summarize(evidence_hits=…)`, 사실 질문은 `_widen_followup` 이 이전 근거를 앞에 두고
새 검색은 「해당 현장」 이 누구인지 모른 채 돌았다). 그래서 새 업무보고(지난달 판)는 근거 자리에
들어오지 않았다.

## 충돌 지점과 판정

B-108 의 「좁힌 후속은 넓히지 않는다」 는 **같은 문서를 다시 보는** 후속(「방금 그 표로」·「그 문서
다시」)을 위한 규칙이다. 이 질문은 같은 대상의 **다른 문서**(문서 종류가 바뀌었거나 기준월이
바뀜)를 원한다. 다른 문서를 이전 문서 안에서 찾으면 「없다」 가 정답처럼 보인다.

그래서 코드가 판정한다(모델 호출 없음).

- 이번 질문에 문서 종류(`file_cues.doc_types`)나 기준월(`file_cues.question_periods`, 질문 시점 KST)
  단서가 있고, 그것이 **이전 질문·이전 근거 파일명의 단서와 다르면** → 새 검색
- 단서가 없거나 같으면 → 예전처럼 이전 좌표 안에서(B-108 그대로)

새 검색에서 이전 질문은 **대상(현장·사업명) 식별에만** 쓴다. 대상 낱말은 사용자가 이전에 쓴 질문
문장과, 현재 권한으로 다시 연 이전 근거의 **파일명·채널명**이 함께 가진 식별어다. 이전 답변
문장(봇 출력)은 쓰지 않는다(원칙 1). 새 검색은 요청자의 현재 권한으로 처음부터 돈다 — 이전에
보였다는 사실이 지금 보여도 된다는 뜻이 아니다(원칙 3).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from . import file_cues

#: 「해당 현장의」 처럼 대상을 가리키는 말. 대상 낱말로 바꿔 쓴다.
_REFERENT_RE = re.compile(
    r"(?<![가-힣])(?:해당|그|이|위|앞의|같은|동일한?|방금\s*그)\s*"
    r"(현장|사업장|사업|공사|프로젝트|팀|조직)"
)
#: 상대 기준월 표현(연도 낱말 포함) — 질문 시점 KST 의 (연, 월) 표시로 바꿔 쓴다.
_RELATIVE_PERIOD_RE = re.compile(
    r"(?:(?<![가-힣])(?:재작년|전전년|작년|지난\s*해|전년도?|올해|금년도?|당해(?:\s*연도)?|"
    r"이번\s*해)\s*(?:의\s*)?)?"
    r"(?:(?<![가-힣])(?:지난\s*달|지난\s*월|저번\s*달|전\s*월(?!세|\s*대비)|직전\s*월|이번\s*달|"
    r"금월|당월)|(?<![\d.])\d{1,2}\s*월)"
)
_YEAR_ONLY_RE = re.compile(
    r"(?<![가-힣])(?:재작년|전전년|작년|지난\s*해|전년도?|올해|금년도?|당해(?:\s*연도)?|이번\s*해)"
)

#: 요청 표현 꼬리(「정리해·알려줘·볼까」). 대상 낱말이 아니다.
_REQUEST_TAIL = re.compile(r"(해|줘|요|까|며|고|니|나|지)$")

#: `Refocus.reason` 고정 코드.
REASON_DOC_TYPE = "doc_type_changed"
REASON_PERIOD = "period_changed"
REASON_BOTH = "doc_type_and_period_changed"
#: 다시 찾은 답의 `context_resolution`.
RESOLUTION = "refocused_new_document"


@dataclass(frozen=True)
class Refocus:
    """새로 찾을 질문. `question` 은 대상·기준월을 채운 사람 말이다(검색·단서 판정 입력)."""

    question: str
    reason: str
    target: tuple[str, ...] = ()
    period: tuple[int, int] | None = None
    doc_types: frozenset[str] = field(default_factory=frozenset)

    @property
    def terms(self) -> list[str]:
        words = [*self.target]
        if self.period is not None:
            words.append(period_label(self.period))
        words.extend(sorted(self.doc_types))
        return list(dict.fromkeys(w for w in words if w))

    def lead(self) -> str:
        """답 머리 한 줄 — 이전 근거 밖에서 새로 찾았다는 사실을 숨기지 않는다."""
        what = " ".join(
            w
            for w in (
                period_label(self.period) if self.period else "",
                "·".join(sorted(self.doc_types)),
            )
            if w
        )
        who = f"직전 질문의 대상({', '.join(self.target)})을 이어받아 " if self.target else ""
        return f"{who}「{what or '요청하신 문서'}」를 현재 열람 권한 범위에서 새로 찾았습니다."


def period_label(period: tuple[int, int]) -> str:
    year, month = period
    return f"{year}년 {month}월" if year else f"{month}월"


def _hit_names(hits) -> list[str]:
    from . import evidence_lanes

    names: list[str] = []
    for hit in hits or ():
        try:
            if evidence_lanes.hit_kind(hit) != "attachment":
                continue
            name = evidence_lanes.file_name(hit)
        except Exception:  # noqa: BLE001 - 모양이 다른 줄은 단서가 아니다
            continue
        if name and name not in names:
            names.append(name)
    return names


def _channel_names(hits) -> list[str]:
    out: list[str] = []
    for hit in hits or ():
        channel = str(getattr(getattr(hit, "doc", None), "channel", "") or "")
        if channel and channel not in out:
            out.append(channel)
    return out


def _target(prior_questions, hits, question: str) -> tuple[str, ...]:
    """이전 질문(사용자 문장)과 이전 근거 파일명·채널명이 **함께** 가진 식별어."""
    from . import search_index
    from .intent import REFERENCE_STOPWORDS, STOPWORDS

    asked = "\n".join(str(q or "") for q in prior_questions or ())
    asked_compact = re.sub(r"\s+", "", file_cues._nfc(asked))
    if not asked_compact:
        return ()
    names = _hit_names(hits)
    places = "\n".join([*names, *_channel_names(hits)])
    places_compact = re.sub(r"\s+", "", file_cues._nfc(places))
    asked_words = set(search_index.tokens_of(file_cues._strip_periods(asked)))
    now_compact = re.sub(r"\s+", "", file_cues._nfc(question))
    found: list[str] = []
    # 1) 이전 근거 파일명의 식별어 중 사용자가 이전 질문에 쓴 것
    for name in names:
        for word in file_cues._identifiers(name):
            if (len(word) >= 3 and word in asked_compact) or word in asked_words:
                found.append(word)
    # 2) 이전 질문 낱말 중 이전 근거 파일명·채널명에도 있는 것(파일명이 현장명을 안 가질 때)
    for word in search_index.tokens_of(file_cues._strip_periods(asked)):
        if len(word) < 2 or word in file_cues.GENERIC or word in STOPWORDS:
            continue
        if word in REFERENCE_STOPWORDS or file_cues.doc_types(word):
            continue
        if word in places_compact:
            found.append(word)
        elif not places_compact and len(word) >= 3 and not _REQUEST_TAIL.search(word):
            # 이전 근거를 지금 하나도 다시 열지 못했다(삭제·권한). 대상은 사용자가 쓴 낱말뿐이다.
            found.append(word)
    # 이미 이번 질문에 적힌 대상은 다시 붙이지 않는다.
    return tuple(w for w in dict.fromkeys(found) if w not in now_compact)[:3]


def _bare(question: str) -> bool:
    """대상·기준월·문서 종류 말고는 묻는 것이 없나(「해당 현장의 지난월 업무보고」).

    그런 질문은 그 문서의 **내용**을 원한다. 일치 줄만 열면 제목 몇 줄만 모델에 간다.
    """
    from . import search_index
    from .intent import REFERENCE_STOPWORDS, STOPWORDS

    text = _YEAR_ONLY_RE.sub(" ", _RELATIVE_PERIOD_RE.sub(" ", str(question or "")))
    text = _REFERENT_RE.sub(" ", file_cues._strip_periods(text))
    for word in search_index.tokens_of(text):
        if word in file_cues.GENERIC or word in STOPWORDS or word in REFERENCE_STOPWORDS:
            continue
        if file_cues.doc_types(word) or word in {"해당", "것", "거", "자료"}:
            continue
        return False
    return True


def _rewrite(question: str, target, period, *, relative: bool, carry_type: str = "") -> str:
    text = str(question or "").strip()
    if carry_type:
        # 「해당 현장 지난달 것」 처럼 문서 종류를 생략하면 이전 질문의 종류를 잇는다.
        text = f"{text} {carry_type}"
    if target:
        joined = " ".join(target)
        text, n = _REFERENT_RE.subn(lambda m: f"{joined} {m.group(1)}", text, count=1)
        if not n:
            text = f"{joined} {text}"
    if period is not None and relative:
        label = period_label(period)
        text, n = _RELATIVE_PERIOD_RE.subn(label, text, count=1)
        if not n:
            text = f"{text} {label}"
        text = _YEAR_ONLY_RE.sub("", text)
    return re.sub(r"\s{2,}", " ", text).strip()


def decide(
    question: str,
    *,
    prior_questions=(),
    prior_hits=(),
    at: datetime | None = None,
) -> Refocus | None:
    """이 후속 질문이 이전 근거와 **다른 문서**를 원하면 새로 찾을 질문을 돌려준다. 아니면 `None`.

    `prior_questions` 는 이어 가는 문답의 **사용자 질문 원문**, `prior_hits` 는 그 문답의 원문 좌표를
    현재 권한으로 다시 연 줄이다(`ThreadFollowupResolver`). 봇 답변 문장은 받지 않는다.
    """
    q = str(question or "")
    new_types = file_cues.doc_types(q)
    new_periods = file_cues.question_periods(q, at)
    if not new_types and not new_periods:
        return None
    asked = "\n".join(str(p or "") for p in prior_questions or ())
    if not asked.strip():
        # 무엇과 달라졌는지 모른다 — 판정하지 않는다(이전 경로 그대로).
        return None
    # 이전 단서는 **사용자가 이전에 물은 문장**에서 읽는다. 이전 근거 파일명에는 검색이 함께
    # 끌어온 다른 달·다른 현장 파일도 섞여 있어, 그 기준월을 「이미 본 달」 로 세면 안 된다.
    prior_types = file_cues.doc_types(asked)
    if not prior_types:
        prior_types = file_cues.doc_types("\n".join(_hit_names(prior_hits)))
    prior_periods: set = set()
    for text in prior_questions or ():
        prior_periods |= file_cues.question_periods(str(text or ""), at)
    type_changed = bool(new_types) and not (new_types & prior_types)
    period_changed = (
        bool(new_periods)
        and file_cues._period_match(new_periods, frozenset(prior_periods)) is not True
    )
    if not type_changed and not period_changed:
        return None
    reason = (
        REASON_BOTH
        if type_changed and period_changed
        else REASON_DOC_TYPE
        if type_changed
        else REASON_PERIOD
    )
    dated = sorted(p for p in new_periods if p[0])
    period = dated[-1] if len(dated) == 1 else None
    relative = bool(file_cues.question_periods(q, at) != file_cues.periods(q))
    target = _target(prior_questions, prior_hits, q)
    carry = "" if new_types else " ".join(sorted(prior_types))
    rewritten = _rewrite(q, target, period, relative=relative, carry_type=carry)
    if _bare(q):
        rewritten = f"{rewritten} 내용"
    return Refocus(
        question=rewritten,
        reason=reason,
        target=target,
        period=period,
        doc_types=new_types or prior_types,
    )


__all__ = ["RESOLUTION", "Refocus", "decide", "period_label"]

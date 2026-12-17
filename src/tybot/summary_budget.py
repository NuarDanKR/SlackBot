"""기간 요약의 근거 예산 — 채널마다 **고르게** 줄인다(앞에서부터 자르지 않는다).

2026-12-17 VIPBot 「최근 1주일 … top 10」 이 1,127,030 토큰으로 모델 한도(1,000,000)를 넘었다.
`AnswerEngine.summarize()` 의 공통(internal) 경로는 보이는 채널마다 최근 `max_lines_per_channel`
줄을 모아 **상한 없이** 한 호출에 실었다(첨부 표 줄은 한 줄이 수 KB 다). 전문 봇 경로에는
글자 예산(`budget_blocks`)이 있었지만 앞에서부터 담는 방식이라, 여기에 그대로 쓰면 뒤쪽
채널이 통째로 빠진다.

## 규칙(결정적, LLM 없음)

- 크기는 `gateway.input_budget.text_upper_bound`(UTF-8 바이트 = 토큰 상한)로 잰다. 글자 수가
  아니다. 계획이 이 상한 안이면 게이트웨이 관문을 반드시 지난다.
- **물 채우기(water-filling)** — 모든 블록에 같은 상한 `c` 를 주고, `c` 보다 작은 블록은
  통째로 둔다. 큰 블록만 `c` 까지 줄인다. 한 채널이 예산을 독식하지 못한다.
- 줄이는 방향: 채널 대화는 **최근 줄**(꼬리), 첨부는 **앞쪽**(제목·표 머리 — 이미
  `attachment_window` 가 질문에 맞는 구간을 골라 두었다).
- 블록 수가 너무 많아 블록당 몫이 `MIN_PART_BYTES` 보다 작으면, 최근 활동이 늦은 블록부터
  뺀다(빼는 건수는 확인 범위에 밝힌다).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from .gateway.input_budget import text_upper_bound

#: 공통 요약 근거의 기본 상한(토큰 상한 = UTF-8 바이트). 한국어 기준 실제 토큰은 이 값의
#: 1/3~1/2 쯤이다. 운영에서 `TYBOT_SUMMARY_EVIDENCE_TOKENS` 로 바꾼다(모델 한도가 더 작으면 그쪽).
DEFAULT_EVIDENCE_TOKENS = 400_000
EVIDENCE_TOKENS_ENV = "TYBOT_SUMMARY_EVIDENCE_TOKENS"
#: 블록 하나가 받는 최소 몫. 이보다 작으면 머리줄만 남아 근거 구실을 못 한다.
MIN_PART_BYTES = 800
#: 시스템 프롬프트·질문·지시문 밖의 여유(틀·마커).
PROMPT_SLACK_BYTES = 4_000

_DATE_SUFFIX = re.compile(r"\((\d{4}-\d{2}-\d{2})\)$")


def evidence_cap(environ=None) -> int:
    raw = (os.environ if environ is None else environ).get(EVIDENCE_TOKENS_ENV, "")
    try:
        value = int(str(raw).strip())
    except ValueError:
        return DEFAULT_EVIDENCE_TOKENS
    return value if value > 0 else DEFAULT_EVIDENCE_TOKENS


@dataclass
class FitResult:
    parts: list = field(default_factory=list)
    kinds: list = field(default_factory=list)
    budget: int = 0
    used: int = 0
    total: int = 0
    trimmed_parts: int = 0
    omitted_parts: int = 0
    omitted_lines: int = 0
    omitted_titles: list = field(default_factory=list)

    def stats(self) -> dict:
        return {
            "evidenceBudget": int(self.budget),
            "evidenceBound": int(self.used),
            "evidenceBoundBefore": int(self.total),
            "trimmedParts": int(self.trimmed_parts),
            "omittedParts": int(self.omitted_parts),
            "omittedLines": int(self.omitted_lines),
        }


def _size(block: str) -> int:
    return text_upper_bound(block) + 2  # 블록 사이 빈 줄


def _latest(hits) -> str:
    return max((str(getattr(h.line, "ts", "") or "") for h in hits), default="")


def _trim(part, kind: str, cap: int):
    """블록 하나를 `cap` 바이트 안으로. 줄 수가 블록 본문과 다르면 자르지 않고 `None`."""
    block, citations, hits = part
    head, _, body = block.partition("\n")
    lines = body.split("\n") if body else []
    if len(lines) != len(hits):
        return None
    room = cap - _size(head)
    order = range(len(lines) - 1, -1, -1) if kind != "attachment" else range(len(lines))
    keep: list[int] = []
    for i in order:
        cost = text_upper_bound(lines[i]) + 1
        if cost > room:
            break
        room -= cost
        keep.append(i)
    if not keep:
        return None
    keep.sort()
    kept_hits = [hits[i] for i in keep]
    dates = {str(getattr(h.line, "ts", "") or "").split(" ")[0] for h in kept_hits}
    kept_citations = [
        c for c in citations if not (m := _DATE_SUFFIX.search(c)) or m.group(1) in dates
    ]
    new_block = head + "\n" + "\n".join(lines[i] for i in keep)
    return (new_block, kept_citations, kept_hits), len(lines) - len(keep)


def fit_parts(parts, kinds, budget: int) -> FitResult:
    """`(블록, 출처, 줄)` 목록을 `budget`(토큰 상한) 안으로 고르게 줄인다. 원래 순서를 지킨다."""
    from .answer import _block_title

    parts = list(parts)
    kinds = list(kinds)
    sizes = [_size(p[0]) for p in parts]
    total = sum(sizes)
    result = FitResult(budget=max(0, int(budget)), total=total)
    if total <= result.budget:
        result.parts, result.kinds, result.used = parts, kinds, total
        return result
    # 블록당 몫이 너무 작으면 최근 활동이 늦은 블록부터 뺀다.
    alive = list(range(len(parts)))
    if alive and result.budget // len(alive) < MIN_PART_BYTES:
        slots = max(1, result.budget // MIN_PART_BYTES)
        ranked = sorted(alive, key=lambda i: _latest(parts[i][2]), reverse=True)
        keep = set(ranked[:slots])
        for i in alive:
            if i not in keep:
                result.omitted_parts += 1
                result.omitted_lines += len(parts[i][2])
                result.omitted_titles.append(_block_title(parts[i][0]))
        alive = [i for i in alive if i in keep]
    # 물 채우기: sum(min(size, c)) <= budget 인 가장 큰 c.
    lo, hi = 0, max((sizes[i] for i in alive), default=0)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if sum(min(sizes[i], mid) for i in alive) <= result.budget:
            lo = mid
        else:
            hi = mid - 1
    cap = lo
    out_parts, out_kinds, used = [], [], 0
    for i in alive:
        if sizes[i] <= cap:
            out_parts.append(parts[i])
            out_kinds.append(kinds[i])
            used += sizes[i]
            continue
        trimmed = _trim(parts[i], kinds[i], cap)
        if trimmed is None:
            result.omitted_parts += 1
            result.omitted_lines += len(parts[i][2])
            result.omitted_titles.append(_block_title(parts[i][0]))
            continue
        part, dropped = trimmed
        result.trimmed_parts += 1
        result.omitted_lines += dropped
        out_parts.append(part)
        out_kinds.append(kinds[i])
        used += _size(part[0])
    result.parts, result.kinds, result.used = out_parts, out_kinds, used
    return result


def coverage_line(fit: FitResult) -> str:
    """확인 범위에 붙일 한 줄. 줄인 것이 없으면 빈 문자열."""
    if not fit.trimmed_parts and not fit.omitted_parts:
        return ""
    bits = []
    if fit.trimmed_parts:
        bits.append(f"{fit.trimmed_parts}개 채널·문서에서 줄 일부")
    if fit.omitted_parts:
        bits.append(f"{fit.omitted_parts}개 채널·문서 전체")
    return f"- 입력 한도로 이번 답변에서 뺀 원문: {', '.join(bits)} (줄 {fit.omitted_lines}개)"


def with_line(coverage: str, line: str) -> str:
    """확인 범위 블록에 한 줄을 더한다. 블록이 없으면 새로 연다."""
    if not line:
        return coverage
    if not coverage:
        return "*확인 범위*\n" + line
    return f"{coverage}\n{line}"


__all__ = [
    "DEFAULT_EVIDENCE_TOKENS",
    "EVIDENCE_TOKENS_ENV",
    "FitResult",
    "coverage_line",
    "evidence_cap",
    "fit_parts",
    "with_line",
]

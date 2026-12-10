"""요약 golden eval — Hermes 요약과 내부 요약을 **같은 원문**으로 비교한다 (B-106).

## 무엇과 무엇을 비교하나

QA 로그에는 Hermes 가 낸 요약 답변과, 그 답변이 읽은 **원문 좌표**(`evidence_refs`)가
남아 있다. 그 좌표를 지금 다시 열어 같은 질문으로 내부 경로(`summary_engine=internal`)
요약을 만든다. 그러면:

- Hermes 를 다시 부르지 않는다 — 운영 중인 RPC·소켓과 다투지 않는다
- 두 요약의 입력이 같다 — 차이가 모델·프롬프트에서만 나온다

## 무엇을 재나

사람이 읽어 판정하지 않고 **원문과 대조해 셀 수 있는 것**만 잰다.

- 원문에 없는 숫자·날짜를 지어냈는가(`invented_*`) — **0 이어야 한다**
- 원문의 금액·날짜를 얼마나 옮겼나(`*_recall`) — 참고값
- 표 합계: 원문에 합계 행이 있으면 그 값을 썼는가, 소계만 썼는가
- 분류: 결정·진행·미해결 / 성과·현안·문제점·위험요인 표지가 있는가
- 발언자: 원문 발언자 이름을 지어내지 않았는가
- 원문 좌표를 몇 개 물고 나왔나, 모델 호출 수·비용·지연

## 남기지 않는 것

결과에는 **수치와 좌표 개수만** 든다. 질문·원문·두 요약 본문은 어디에도 쓰지 않는다
(QA 로그에 이미 있는 것을 사본으로 늘리지 않는다). DM 기록은 본인 전용이라 표본에서
뺀다(DM 작업공간 결정).
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field
from pathlib import Path

#: 금액·수량. 단위가 붙은 수만 센다 — 맨 숫자(목록 번호·연도)는 잡음이 많다.
_AMOUNT_RE = re.compile(
    r"(\d[\d,]*(?:\.\d+)?)\s*(억|천만|백만|만|천|원|%|퍼센트|세대|건|명|호|㎡|평|개월|일분)"
)
_DATE_RES = (
    re.compile(r"(\d{4})[-./](\d{1,2})[-./](\d{1,2})"),
    re.compile(r"(\d{1,2})월\s*(\d{1,2})일"),
)
_TOTAL_RE = re.compile(r"합계|총계|총\s*합|전체\s*합")
_SECTION_WORDS = {
    "decision": ("결정", "확정", "합의"),
    "progress": ("진행", "진척"),
    "open": ("미해결", "대기", "미결"),
    "result": ("성과", "완료"),
    "issue": ("현안",),
    "problem": ("문제",),
    "risk": ("위험", "리스크"),
}


def _norm_number(raw: str) -> str:
    return raw.replace(",", "").rstrip("0").rstrip(".") if "." in raw else raw.replace(",", "")


def amounts(text: str) -> set[str]:
    return {f"{_norm_number(n)}{u}" for n, u in _AMOUNT_RE.findall(text or "")}


def dates(text: str) -> set[str]:
    found: set[str] = set()
    for m in _DATE_RES[0].finditer(text or ""):
        found.add(f"{int(m.group(2))}-{int(m.group(3))}")
    for m in _DATE_RES[1].finditer(text or ""):
        found.add(f"{int(m.group(1))}-{int(m.group(2))}")
    return found


def total_values(evidence_lines: Iterable[str]) -> set[str]:
    """원문 중 합계·총계 줄의 금액들."""
    out: set[str] = set()
    for line in evidence_lines:
        if _TOTAL_RE.search(line):
            out |= amounts(line)
    return out


def sections(text: str) -> list[str]:
    return sorted(k for k, words in _SECTION_WORDS.items() if any(w in (text or "") for w in words))


@dataclass
class Score:
    invented_amounts: int
    invented_dates: int
    amount_recall: float | None
    date_recall: float | None
    total_row: str  # none | total | subtotal_only | omitted
    sections: list[str]
    speakers_named: int
    chars: int

    @property
    def clean(self) -> bool:
        return self.invented_amounts == 0 and self.invented_dates == 0


def score(output: str, evidence_lines: list[str], speakers: Iterable[str] = ()) -> Score:
    evidence = "\n".join(evidence_lines)
    ev_amounts, ev_dates = amounts(evidence), dates(evidence)
    out_amounts, out_dates = amounts(output), dates(output)
    totals = total_values(evidence_lines)
    if not totals:
        total_row = "none"
    elif out_amounts & totals:
        total_row = "total"
    elif out_amounts & ev_amounts:
        total_row = "subtotal_only"
    else:
        total_row = "omitted"
    names = {s for s in speakers if s}
    return Score(
        invented_amounts=len(out_amounts - ev_amounts),
        invented_dates=len(out_dates - ev_dates),
        amount_recall=(len(out_amounts & ev_amounts) / len(ev_amounts)) if ev_amounts else None,
        date_recall=(len(out_dates & ev_dates) / len(ev_dates)) if ev_dates else None,
        total_row=total_row,
        sections=sections(output),
        speakers_named=sum(1 for n in names if n in (output or "")),
        chars=len(output or ""),
    )


# --- 표본 ---------------------------------------------------------------------------


@dataclass
class Sample:
    record_id: str
    workspace: str
    channel_id: str
    question: str
    answer: str
    evidence_refs: list[dict]
    model: str
    cost_usd: float
    elapsed_ms: int


def hermes_summaries(qa_dir: Path, *, responder: str = "hermes") -> Iterator[Sample]:
    """QA 로그에서 Hermes 가 답한 **채널** 요약만. DM·좌표 없는 구형 기록은 뺀다."""
    for path in sorted(Path(qa_dir).glob("qa-*.jsonl"), reverse=True):
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get("intent_kind") != "summary" or row.get("reason") != "answered":
                    continue
                if str(row.get("final_responder") or "") != responder:
                    continue
                if row.get("channel_type") == "im" or not row.get("evidence_refs"):
                    continue
                yield Sample(
                    record_id=str(row.get("record_id") or ""),
                    workspace=str(row.get("workspace") or ""),
                    channel_id=str(row.get("channel_id") or ""),
                    question=str(row.get("question") or ""),
                    answer=str(row.get("answer") or ""),
                    evidence_refs=list(row.get("evidence_refs") or []),
                    model=str(row.get("model") or ""),
                    cost_usd=float(row.get("cost_usd") or 0.0),
                    elapsed_ms=int(row.get("elapsed_ms") or 0),
                )


# --- 비교 ---------------------------------------------------------------------------


@dataclass
class Comparison:
    record_id: str
    workspace: str
    refs_requested: int
    refs_reopened: int
    hermes: dict
    internal: dict
    internal_calls: int
    internal_cost_usd: float
    internal_elapsed_ms: int
    internal_model: str
    internal_refs_out: int
    hermes_cost_usd: float
    hermes_elapsed_ms: int
    hermes_model: str
    skipped: str = ""
    notes: list[str] = field(default_factory=list)


class _CountingRouter:
    """라우터 호출 수를 센다. 나머지는 그대로 넘긴다."""

    def __init__(self, router) -> None:
        self._router = router
        self.calls = 0

    def complete(self, *args, **kwargs):
        self.calls += 1
        return self._router.complete(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._router, name)


def compare(sample: Sample, *, store, engine_factory) -> Comparison:
    """표본 하나. `engine_factory(router_wrapper_fn)` 는 internal 엔진과 감싼 라우터를 준다."""
    from .access import RequestContext
    from .evidence_refs import refs_from_json

    refs = refs_from_json(sample.evidence_refs)
    ctx = RequestContext(workspace=sample.workspace, role="exec")
    hits, _codes = store.resolve_refs(refs, ctx)
    base = Comparison(
        record_id=sample.record_id,
        workspace=sample.workspace,
        refs_requested=len(refs),
        refs_reopened=len(hits),
        hermes={},
        internal={},
        internal_calls=0,
        internal_cost_usd=0.0,
        internal_elapsed_ms=0,
        internal_model="",
        internal_refs_out=0,
        hermes_cost_usd=sample.cost_usd,
        hermes_elapsed_ms=sample.elapsed_ms,
        hermes_model=sample.model,
    )
    if not hits:
        base.skipped = "refs_not_reopened"
        return base
    lines = [str(h.line.text or "") for h in hits]
    speakers = {str(h.line.speaker or "") for h in hits}
    engine, counter = engine_factory()
    started = time.monotonic()
    answer = engine.summarize(ctx, question=sample.question, evidence_hits=hits)
    base.internal_elapsed_ms = int((time.monotonic() - started) * 1000)
    base.internal_calls = counter.calls
    base.internal_cost_usd = float(answer.cost_usd or 0.0)
    base.internal_model = str(answer.model or "")
    base.internal_refs_out = len(answer.evidence_refs or [])
    if answer.reason != "answered":
        base.skipped = f"internal_{answer.reason}"
        return base
    base.hermes = asdict(score(sample.answer, lines, speakers))
    base.internal = asdict(score(answer.text, lines, speakers))
    return base


def aggregate(rows: list[Comparison]) -> dict:
    done = [r for r in rows if not r.skipped]

    def mean(values):
        values = [v for v in values if v is not None]
        return round(sum(values) / len(values), 4) if values else None

    def side(key: str) -> dict:
        scores = [getattr(r, key) for r in done]
        return {
            "clean_rate": mean(
                [
                    1.0 if s["invented_amounts"] == 0 and s["invented_dates"] == 0 else 0.0
                    for s in scores
                ]
            ),
            "invented_amounts": sum(s["invented_amounts"] for s in scores),
            "invented_dates": sum(s["invented_dates"] for s in scores),
            "amount_recall": mean([s["amount_recall"] for s in scores]),
            "date_recall": mean([s["date_recall"] for s in scores]),
            "total_row_subtotal_only": sum(1 for s in scores if s["total_row"] == "subtotal_only"),
        }

    return {
        "samples": len(rows),
        "compared": len(done),
        "skipped": {
            k: sum(1 for r in rows if r.skipped == k)
            for k in sorted({r.skipped for r in rows if r.skipped})
        },
        "hermes": side("hermes"),
        "internal": side("internal"),
        "internal_calls_per_sample": mean([r.internal_calls for r in done]),
        "cost_usd": {
            "hermes": round(sum(r.hermes_cost_usd for r in done), 4),
            "internal": round(sum(r.internal_cost_usd for r in done), 4),
        },
        "elapsed_ms_mean": {
            "hermes": mean([r.hermes_elapsed_ms for r in done]),
            "internal": mean([r.internal_elapsed_ms for r in done]),
        },
        "refs_reopen_rate": mean(
            [r.refs_reopened / r.refs_requested for r in rows if r.refs_requested]
        ),
    }


def passes(summary: dict, *, min_compared: int = 1) -> tuple[bool, list[str]]:
    """절체 기준(설계 §B). 내부 요약이 Hermes 보다 나쁘면 넘기지 않는다.

    ``min_compared`` 는 **실제로 원문 좌표를 다시 열어 양쪽을 비교한 표본 수**다. QA 행을
    읽은 수(`samples`)가 아니다. 좌표 소실 등으로 대부분 건너뛴 실행이 한 건만 비교하고
    절체를 통과하는 일을 막는다.
    """
    why: list[str] = []
    inner, herm = summary["internal"], summary["hermes"]
    if summary["compared"] == 0:
        return False, ["no_samples"]
    if summary["compared"] < max(1, int(min_compared)):
        why.append("insufficient_compared_samples")
    if inner["invented_amounts"] or inner["invented_dates"]:
        why.append("internal_invented_numbers_or_dates")
    if (inner["amount_recall"] or 0) < (herm["amount_recall"] or 0) - 0.05:
        why.append("amount_recall_below_hermes")
    if (inner["date_recall"] or 0) < (herm["date_recall"] or 0) - 0.05:
        why.append("date_recall_below_hermes")
    if inner["total_row_subtotal_only"] > herm["total_row_subtotal_only"]:
        why.append("more_subtotal_only_than_hermes")
    return not why, why


__all__ = [
    "Comparison",
    "Sample",
    "Score",
    "aggregate",
    "amounts",
    "compare",
    "dates",
    "hermes_summaries",
    "passes",
    "score",
]

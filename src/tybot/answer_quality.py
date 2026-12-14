"""주별 답변 품질·비용 지표(F). 질문·답변 본문을 읽지 않고 **결말 코드와 숫자만** 센다.

「요즘 답이 잘 안 된다」 는 말을 숫자로 바꾸는 자리다. 같은 말이라도 원인은 셋 중 하나다.

- **근거를 못 찾았다**(`no_hits` 등) — 수집이 멈췄거나, 낱말이 어긋났거나, 요약 길잡이가 없다
- **전문 봇이 못 했다**(`specialist_unavailable`) — Hermes 장애·초대 빠짐·시간 초과
- **답은 했는데 틀렸다** — 결말 코드로는 안 보인다. 👎·「근거 못 찾음」 피드백으로 본다

주마다 이 셋의 비율과 지연·비용, 그리고 **요약 길잡이(승인 요약·digest)가 실제로 근거를
보탠 비율**을 같이 보인다. 길잡이 비율은 B-108 이후 기록부터 잡힌다(그 전 기록은 0).

결말은 기록의 `outcome`(B-108 P1-3: answered · answered_partial · clarify · no_hits)이 있으면
그것으로, 없으면(옛 기록) `reason`·`coverage` 로 나눈다. `answered_partial` 은 `answered` 묶음에
들고 `partial` 로도 센다 — 화면의 「답함」 수가 기록 판에 따라 달라지지 않게.
실시간 조회(B-108 P1-4)는 `live_stats`·`live_used` 숫자만 합친다(옛 기록은 0).

입력은 QA 감사기록(`qa-YYYY-MM.jsonl`)과 피드백 원장(`feedback-YYYY-MM.jsonl`)이다.
DB 를 쓰지 않는다 — 콘솔과 서버 진단 스크립트가 같은 함수를 부른다.
"""

from __future__ import annotations

import contextlib
import json
import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

logger = logging.getLogger("tybot.answer_quality")

KST = timezone(timedelta(hours=9))

#: 업무 질문이 아닌 의도. 품질 분모에서 뺀다(인사·도움말·상태·피드백·수집 명령).
NON_BUSINESS_KINDS = frozenset(
    {"smalltalk", "help", "status", "feedback", "ingest", "ingest_all", "memory"}
)
#: 근거를 못 찾은 결말.
NO_EVIDENCE = frozenset(
    {"no_hits", "no_access", "channel_no_archive", "evidence_insufficient", "permission_unverified"}
)
ANSWERED = frozenset({"answered", "advice", "answered_partial"})
#: `QARecord.outcome` 값 중 집계가 따로 보는 것(B-108 P1-3).
OUTCOME_PARTIAL = "answered_partial"
OUTCOME_NO_HITS = "no_hits"
OUTCOME_CLARIFY = "clarify"
#: 검색 경로에 남는 길잡이 표지(`archive.store._note_search_path`).
GUIDE_MARKS = ("approved_guide", "digest_guide")
MAX_WEEKS = 26


def week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


@dataclass
class WeekRow:
    week: date
    questions: int = 0
    answered: int = 0
    partial: int = 0
    no_evidence: int = 0
    specialist_failed: int = 0
    clarify: int = 0
    search_budget: int = 0
    error: int = 0
    other: int = 0
    zero_hits: int = 0
    guided: int = 0
    # 실시간 조회(B-108 P1-4) — 조회한 질문 수, 답에 쓰인 질문 수와 숫자 합계.
    live_lookups: int = 0
    live_hits: int = 0
    live_read: int = 0
    live_candidates: int = 0
    live_used: int = 0
    live_est_tokens: int = 0
    # 근거 lane(B-111) — lane 숫자가 남은 질문 수와 합계. 옛 기록은 0 이다.
    lane_questions: int = 0
    lane_totals: Counter = field(default_factory=Counter)
    # 채널 root 문맥(운영 사례 A) — 채널 문맥을 받은 질문 수, 실은 문답 합계, 다시 찾은 질문 합계.
    channel_context_questions: int = 0
    channel_context_turns: int = 0
    retried_prior_questions: int = 0
    cost_usd: float = 0.0
    elapsed: list = field(default_factory=list)
    reasons: Counter = field(default_factory=Counter)
    specialist_errors: Counter = field(default_factory=Counter)
    feedback: Counter = field(default_factory=Counter)

    def add(self, row: dict) -> None:
        reason = str(row.get("reason") or "")
        outcome = str(row.get("outcome") or "")
        self.questions += 1
        self.reasons[reason] += 1
        self._add_live(row)
        self._add_lanes(row)
        self._add_channel_context(row)
        if outcome == OUTCOME_NO_HITS and reason in ANSWERED:
            # 근거 답변 모양이지만 문장이 「근거를 찾지 못했습니다」 뿐이었다.
            self.no_evidence += 1
        elif reason in ANSWERED:
            self.answered += 1
            if (
                row.get("coverage") == "partial"
                or outcome == OUTCOME_PARTIAL
                or reason == OUTCOME_PARTIAL
            ):
                self.partial += 1
        elif reason in NO_EVIDENCE:
            self.no_evidence += 1
        elif reason == "specialist_unavailable":
            self.specialist_failed += 1
        elif reason == "clarify":
            self.clarify += 1
        elif reason == "search_budget":
            self.search_budget += 1
        elif reason == "error":
            self.error += 1
        else:
            self.other += 1
        code = str(row.get("specialist_error_code") or "")
        if code:
            self.specialist_errors[code] += 1
        try:
            hits = int(row.get("hits") or 0)
        except (TypeError, ValueError):
            hits = 0
        if hits == 0:
            self.zero_hits += 1
        path = [str(p) for p in (row.get("search_path") or [])]
        if any(mark in path for mark in GUIDE_MARKS):
            self.guided += 1
        with contextlib.suppress(TypeError, ValueError):
            self.cost_usd += float(row.get("cost_usd") or 0.0)
        try:
            ms = int(row.get("elapsed_ms") or 0)
        except (TypeError, ValueError):
            ms = 0
        if ms > 0:
            self.elapsed.append(ms)

    def _add_live(self, row: dict) -> None:
        stats = [item for item in (row.get("live_stats") or []) if isinstance(item, dict)]
        if not stats:
            return
        self.live_lookups += 1
        for item in stats:
            for attr, key in (
                ("live_read", "read"),
                ("live_candidates", "candidates"),
                ("live_est_tokens", "est_tokens"),
            ):
                with contextlib.suppress(TypeError, ValueError):
                    setattr(self, attr, getattr(self, attr) + max(0, int(item.get(key) or 0)))
        used = 0
        with contextlib.suppress(TypeError, ValueError):
            used = max(0, int(row.get("live_used") or 0))
        self.live_used += used
        if used or row.get("live_hit"):
            self.live_hits += 1

    def _add_channel_context(self, row: dict) -> None:
        if row.get("context_scope") != "channel":
            return
        self.channel_context_questions += 1
        for attr, key in (
            ("channel_context_turns", "channel_context_turns"),
            ("retried_prior_questions", "retried_prior_questions"),
        ):
            value = row.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                setattr(self, attr, getattr(self, attr) + value)

    #: 주간 합계로 보는 lane 숫자(QA 기록 `lane_stats` 의 키).
    LANE_KEYS = (
        "semanticCandidates",
        "semanticReopened",
        "semanticSelected",
        "attachmentCandidates",
        "chatCandidates",
        "attachmentSelected",
        "chatSelected",
        "currentQuestionAttachmentSelected",
        "namedAttachmentSelected",
        "attachmentFallbackScanned",
        "tableExpandedLines",
        "inputAttachmentLines",
        "inputChatLines",
    )

    def _add_lanes(self, row: dict) -> None:
        stats = [item for item in (row.get("lane_stats") or []) if isinstance(item, dict)]
        if not stats:
            return
        self.lane_questions += 1
        for item in stats:
            for key in self.LANE_KEYS:
                value = item.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    self.lane_totals[key] += value

    @staticmethod
    def _pct(part: int, whole: int) -> float:
        return round(100.0 * part / whole, 1) if whole else 0.0

    def _quantile(self, q: float) -> int:
        if not self.elapsed:
            return 0
        values = sorted(self.elapsed)
        return int(values[min(len(values) - 1, int(q * (len(values) - 1) + 0.5))])

    def to_json(self) -> dict:
        n = self.questions
        return {
            "week": self.week.isoformat(),
            "questions": n,
            "answered": self.answered,
            "partial": self.partial,
            "noEvidence": self.no_evidence,
            "specialistFailed": self.specialist_failed,
            "clarify": self.clarify,
            "searchBudget": self.search_budget,
            "error": self.error,
            "other": self.other,
            "zeroHits": self.zero_hits,
            "guided": self.guided,
            "rates": {
                "answered": self._pct(self.answered, n),
                "noEvidence": self._pct(self.no_evidence, n),
                "specialistFailed": self._pct(self.specialist_failed, n),
                "zeroHits": self._pct(self.zero_hits, n),
                "guided": self._pct(self.guided, n),
                # 실시간 조회한 질문 중 답에 실시간 대화가 쓰인 비율.
                "liveHit": self._pct(self.live_hits, self.live_lookups),
            },
            # 근거 lane(B-111). 모델 입력 근거 중 첨부 비율이 이 주의 「첨부 선택률」 이다.
            "lanes": {
                "questions": self.lane_questions,
                **{key: int(self.lane_totals.get(key, 0)) for key in self.LANE_KEYS},
                "attachmentInputRate": self._pct(
                    self.lane_totals.get("inputAttachmentLines", 0),
                    self.lane_totals.get("inputAttachmentLines", 0)
                    + self.lane_totals.get("inputChatLines", 0),
                ),
            },
            # 채널 root 문맥(운영 사례 A). 옛 기록은 0 이다.
            "channelContext": {
                "questions": self.channel_context_questions,
                "turns": self.channel_context_turns,
                "retried": self.retried_prior_questions,
            },
            "live": {
                "lookups": self.live_lookups,
                "hits": self.live_hits,
                "read": self.live_read,
                "candidates": self.live_candidates,
                "used": self.live_used,
                "estTokens": self.live_est_tokens,
            },
            "costUsd": round(self.cost_usd, 4),
            "latencyMs": {"p50": self._quantile(0.5), "p90": self._quantile(0.9)},
            "topSpecialistErrors": dict(self.specialist_errors.most_common(5)),
            "reasons": dict(self.reasons.most_common()),
            "feedback": {
                "positive": int(self.feedback.get("positive", 0)),
                "negative": int(self.feedback.get("negative", 0)),
                "missing": int(self.feedback.get("missing", 0)),
                "correction": int(self.feedback.get("correction", 0)),
            },
        }


def _months(start: date, end: date) -> list[str]:
    out, cur = [], date(start.year, start.month, 1)
    while cur <= end:
        out.append(f"{cur.year:04d}-{cur.month:02d}")
        cur = date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1)
    return out


def _rows(root: Path, prefix: str, months: list[str]):
    for month in months:
        path = root / f"{prefix}-{month}.jsonl"
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            logger.warning("품질 지표: %s 를 읽지 못함 %s", path.name, exc)
            continue
        for line in text.splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                yield row


def _day(value) -> date | None:
    try:
        stamp = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=KST)
    return stamp.astimezone(KST).date()


def weekly(
    qa_root: Path | str,
    *,
    weeks: int = 8,
    workspaces: frozenset[str] | None = None,
    today: date | None = None,
) -> list[dict]:
    """최근 `weeks` 주(이번 주 포함, 최신 주가 마지막). `workspaces` 를 주면 그 워크스페이스만."""
    root = Path(qa_root)
    weeks = max(1, min(int(weeks), MAX_WEEKS))
    today = today or datetime.now(KST).date()
    last = week_start(today)
    first = last - timedelta(days=7 * (weeks - 1))
    table = {
        first + timedelta(days=7 * i): WeekRow(first + timedelta(days=7 * i)) for i in range(weeks)
    }
    months = _months(first, today)
    allowed = None if workspaces is None else {w.lower() for w in workspaces}

    def keep(row: dict) -> date | None:
        if allowed is not None and str(row.get("workspace") or "").lower() not in allowed:
            return None
        day = _day(row.get("ts") or row.get("at"))
        if day is None or day < first or day > today:
            return None
        return week_start(day)

    for row in _rows(root, "qa", months):
        if str(row.get("intent_kind") or "") in NON_BUSINESS_KINDS:
            continue
        week = keep(row)
        if week is not None:
            table[week].add(row)
    for row in _rows(root, "feedback", months):
        week = keep(row)
        if week is None:
            continue
        kind = str(row.get("kind") or "")
        action = str(row.get("action") or "")
        if action in ("added", "submitted"):
            table[week].feedback[kind] += 1
        elif action == "removed":
            table[week].feedback[kind] -= 1
    return [table[k].to_json() for k in sorted(table)]


__all__ = ["GUIDE_MARKS", "MAX_WEEKS", "NON_BUSINESS_KINDS", "week_start", "weekly"]

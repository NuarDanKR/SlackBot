"""digest 실행 원장 · 예산 원장 · 소급 큐 (B-107 2단계).

설계: `docs/design/shared-runtime-auto-digest.md` §E·F.

## 예산은 풀로 나눈다

질문 답변(`interactive`), digest·소급(`batch`), 조직장 보고(`report`)는 하루 상한을 **따로**
갖는다. 소급을 크게 걸어 둔 날 오후에 질문 답변이 비용 상한으로 멈추면, 사람은 그것을 봇 고장으로
읽는다. 배치는 자기 풀 상한에 닿으면 남은 일을 `deferred_budget` 으로 넘기고 멈춘다 — 실패가
아니라 다음 회차의 일이다.

상한의 정본은 `model_budget_policy` 표이고, 행이 없으면 코드 기본값(`DEFAULT_CAPS`)이다. 배치
풀은 기존 `TYBOT_DIGEST_DAILY_LIMIT_USD` 를 기본값으로 이어 받는다.

## 실행은 한 번에 하나

밤 타이머와 콘솔의 「지금 실행」 이 겹치면 같은 날을 두 번 만들고 비용도 두 번 든다. 세션 advisory
lock 하나로 막는다 — 잡지 못하면 실행하지 않고 그렇다고 적는다.

## 원장에는 숫자만

본문·질문·원문은 어느 표에도 쓰지 않는다. 거절·버림 사유는 고정 낱말 코드다.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta

POOLS = ("interactive", "batch", "report")
#: 풀별 기본 일일 상한(USD). 정책 행이 없을 때만 쓴다.
DEFAULT_CAPS = {"interactive": 20.0, "batch": 5.0, "report": 5.0}
BATCH_CAP_ENV = "TYBOT_DIGEST_DAILY_LIMIT_USD"

RUN_LOCK_KEY = "tybot:digest-run"
#: 한 번 소급 요청에 넣을 수 있는 채널×날짜 상한. 넘으면 나눠서 넣는다.
MAX_BACKFILL_JOBS = 20_000
#: 한 번 요청에서 고를 수 있는 기간(일).
MAX_BACKFILL_DAYS = 400

PENDING = ("queued", "deferred_budget")


def _rows(cur) -> list:
    return list(cur.fetchall())


def _value(row, key, index=0):
    return row[key] if isinstance(row, dict) else row[index]


# --- 예산 ----------------------------------------------------------------------


def default_cap(pool: str) -> float:
    if pool == "batch":
        raw = os.getenv(BATCH_CAP_ENV, "").strip()
        try:
            return float(raw) if raw else DEFAULT_CAPS["batch"]
        except ValueError:
            return DEFAULT_CAPS["batch"]
    return DEFAULT_CAPS[pool]


def cap(connection, pool: str) -> float:
    with connection.cursor() as cur:
        cur.execute("SELECT daily_cap_usd FROM model_budget_policy WHERE pool = %s", (pool,))
        row = cur.fetchone()
    return float(_value(row, "daily_cap_usd")) if row else default_cap(pool)


def spent(connection, pool: str, day: date) -> float:
    with connection.cursor() as cur:
        cur.execute(
            "SELECT coalesce(sum(cost_usd), 0) AS s FROM model_budget_ledger"
            " WHERE day = %s AND pool = %s",
            (day, pool),
        )
        row = cur.fetchone()
    return float(_value(row, "s"))


def record_spend(
    connection, *, day: date, pool: str, workspace: str, cost_usd: float, calls: int = 1
) -> None:
    """원장에 더한다. `calls` 는 모아 적을 때(대화형 기록기) 호출 수다."""
    with connection.cursor() as cur:
        cur.execute(
            "INSERT INTO model_budget_ledger (day, pool, workspace, calls, cost_usd)"
            " VALUES (%s, %s, %s, %s, %s)"
            " ON CONFLICT (day, pool, workspace) DO UPDATE SET"
            " calls = model_budget_ledger.calls + EXCLUDED.calls,"
            " cost_usd = model_budget_ledger.cost_usd + EXCLUDED.cost_usd, updated_at = now()",
            (day, pool, workspace, max(int(calls), 1), round(max(float(cost_usd), 0.0), 6)),
        )


@dataclass
class Budget:
    """한 실행이 쓰는 예산. 호출 **전에** 묻고, 호출 **뒤에** 적는다.

    `allows()` 는 지금까지 쓴 것 + 이번 호출 추정치가 상한 안인지 본다. 추정치를 빼고 보면
    상한 바로 아래에서 비싼 호출 하나가 상한을 넘는다.
    """

    connection: object
    day: date
    pool: str = "batch"
    limit: float = 0.0
    used: float = 0.0

    @classmethod
    def load(cls, connection, day: date, pool: str = "batch") -> Budget:
        return cls(connection, day, pool, cap(connection, pool), spent(connection, pool, day))

    def allows(self, estimate_usd: float) -> bool:
        return self.used + max(float(estimate_usd), 0.0) <= self.limit

    def spend(self, workspace: str, cost_usd: float) -> None:
        self.used += max(float(cost_usd), 0.0)
        record_spend(
            self.connection, day=self.day, pool=self.pool, workspace=workspace, cost_usd=cost_usd
        )


def estimate_call_usd(model: str, input_chars: int, *, output_tokens: int) -> float:
    """호출 한 번의 비용 추정. 모델 단가 × (입력 글자/1.5 토큰 + 출력 상한)."""
    from .gateway.router import DEFAULT_REGISTRY

    spec = DEFAULT_REGISTRY.get(model)
    if spec is None:
        return 0.0
    return float(spec.cost(int(input_chars / 1.5), int(output_tokens)))


# --- 실행 원장 -------------------------------------------------------------------


def try_lock(connection) -> bool:
    """실행 잠금(세션). 잡지 못하면 다른 실행이 돌고 있다."""
    with connection.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(hashtext(%s)) AS ok", (RUN_LOCK_KEY,))
        row = cur.fetchone()
    return bool(_value(row, "ok"))


def unlock(connection) -> None:
    with connection.cursor() as cur:
        cur.execute("SELECT pg_advisory_unlock(hashtext(%s))", (RUN_LOCK_KEY,))


def start_run(
    connection,
    *,
    kind: str,
    actor: str,
    since: date | None,
    until: date | None,
    channels: int,
    planned_calls: int,
) -> int:
    with connection.cursor() as cur:
        cur.execute(
            "INSERT INTO digest_run (kind, actor, since_day, until_day, channels, planned_calls)"
            " VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (kind, actor, since, until, channels, planned_calls),
        )
        row = cur.fetchone()
    connection.commit()
    return int(_value(row, "id"))


def finish_run(connection, run_id: int, stats, *, state: str, error_code: str = "") -> None:
    data = stats.to_json()
    with connection.cursor() as cur:
        cur.execute(
            "UPDATE digest_run SET made = %s, unchanged = %s, rejected = %s::jsonb,"
            " dropped_items = %s::jsonb, skipped_over_cap = %s, deferred_budget = %s,"
            " input_tokens = %s, output_tokens = %s, cost_usd = %s, state = %s,"
            " error_code = %s, finished_at = now() WHERE id = %s",
            (
                data["made"],
                data.get("unchanged", 0),
                json.dumps(data["rejected"]),
                json.dumps(data.get("dropped_items", {})),
                data["skipped_over_cap"],
                data.get("deferred_budget", 0),
                data.get("input_tokens", 0),
                data.get("output_tokens", 0),
                data["cost_usd"],
                state,
                error_code,
                run_id,
            ),
        )
    connection.commit()


# --- 소급 큐 ---------------------------------------------------------------------


def backfill_days(since: date, until: date) -> list[date]:
    """요청 기간의 날짜. **최신 날짜부터** — 사람이 먼저 찾는 것은 최근이다."""
    if since > until:
        raise ValueError("since > until")
    span = (until - since).days + 1
    if span > MAX_BACKFILL_DAYS:
        raise ValueError(f"기간은 {MAX_BACKFILL_DAYS}일까지입니다")
    return [until - timedelta(days=i) for i in range(span)]


def enqueue_backfill(
    connection,
    channels: Iterable[tuple[str, str]],
    *,
    since: date,
    until: date,
    actor: str,
) -> int:
    """채널×날짜를 큐에 넣는다. 이미 있는 행은 다시 대기로 돌린다(완료·변경 없음 포함 — 다시
    볼 때 지문이 같으면 호출 없이 `unchanged` 로 끝난다). 넣은(바꾼) 행 수를 돌려준다."""
    days = backfill_days(since, until)
    pairs = list(dict.fromkeys(channels))
    if len(pairs) * len(days) > MAX_BACKFILL_JOBS:
        raise ValueError(f"한 번에 {MAX_BACKFILL_JOBS}건까지입니다")
    count = 0
    with connection.cursor() as cur:
        for workspace, channel_id in pairs:
            for day in days:
                cur.execute(
                    "INSERT INTO digest_backfill_job (workspace, channel_id, day, requested_by)"
                    " VALUES (%s, %s, %s, %s)"
                    " ON CONFLICT (workspace, channel_id, day) DO UPDATE SET"
                    " state = 'queued', error_code = '', requested_by = EXCLUDED.requested_by,"
                    " updated_at = now() WHERE digest_backfill_job.state <> 'queued'",
                    (workspace, channel_id, day, actor),
                )
                count += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    connection.commit()
    return count


def enqueue_days(connection, items: Iterable[tuple[str, str, date]], *, actor: str) -> int:
    """(워크스페이스, 채널, 날짜) 목록을 한 트랜잭션으로 넣는다. 콘솔 견적의 「만들 날」 용."""
    rows = list(dict.fromkeys(items))
    if len(rows) > MAX_BACKFILL_JOBS:
        raise ValueError(f"한 번에 {MAX_BACKFILL_JOBS}건까지입니다")
    count = 0
    with connection.cursor() as cur:
        for workspace, channel_id, day in rows:
            cur.execute(
                "INSERT INTO digest_backfill_job (workspace, channel_id, day, requested_by)"
                " VALUES (%s, %s, %s, %s)"
                " ON CONFLICT (workspace, channel_id, day) DO UPDATE SET"
                " state = 'queued', error_code = '', requested_by = EXCLUDED.requested_by,"
                " updated_at = now() WHERE digest_backfill_job.state <> 'queued'",
                (workspace, channel_id, day, actor),
            )
            count += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    connection.commit()
    return count


def pending_jobs(connection, *, limit: int) -> list[dict]:
    """처리할 작업. 최신 날짜부터, 대기와 예산 이월을 같이."""
    with connection.cursor() as cur:
        cur.execute(
            "SELECT id, workspace, channel_id, day FROM digest_backfill_job"
            " WHERE state IN ('queued', 'deferred_budget')"
            " ORDER BY day DESC, workspace, channel_id LIMIT %s",
            (int(limit),),
        )
        rows = _rows(cur)
    return [
        dict(r)
        if isinstance(r, dict)
        else {"id": r[0], "workspace": r[1], "channel_id": r[2], "day": r[3]}
        for r in rows
    ]


def mark_job(
    connection, job_id: int, *, state: str, run_id: int | None, error_code: str = ""
) -> None:
    with connection.cursor() as cur:
        cur.execute(
            "UPDATE digest_backfill_job SET state = %s, error_code = %s, run_id = %s,"
            " attempts = attempts + 1, updated_at = now() WHERE id = %s",
            (state, error_code[:64], run_id, job_id),
        )


def queue_counts(connection) -> dict[str, int]:
    with connection.cursor() as cur:
        cur.execute("SELECT state, count(*) AS n FROM digest_backfill_job GROUP BY state")
        rows = _rows(cur)
    return {str(_value(r, "state")): int(_value(r, "n", 1)) for r in rows}


__all__ = [
    "DEFAULT_CAPS",
    "MAX_BACKFILL_DAYS",
    "MAX_BACKFILL_JOBS",
    "POOLS",
    "Budget",
    "backfill_days",
    "cap",
    "default_cap",
    "enqueue_backfill",
    "enqueue_days",
    "estimate_call_usd",
    "finish_run",
    "mark_job",
    "pending_jobs",
    "queue_counts",
    "record_spend",
    "spent",
    "start_run",
    "try_lock",
    "unlock",
]

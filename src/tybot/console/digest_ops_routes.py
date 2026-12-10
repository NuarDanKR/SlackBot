"""콘솔 「자동 요약」 운영 API — 실행 이력·예산·소급 (B-107 2단계).

설계: `docs/design/shared-runtime-auto-digest.md` §E·F,
화면 계약: `docs/design/console-workspacebot-redesign.md` §5.2·5.3·5.4.

CLAUDE.md 「운영 기능은 콘솔에」 — 소급은 비용이 든다. 그래서:

- **먼저 센다.** `estimate` 는 아무것도 쓰지 않고 채널·날짜·호출 수·추정 비용을 돌려준다
- `apply` 는 견적에서 본 호출 수(`expectedCalls`)를 같이 보내야 한다. 서버가 다시 센 값이 더
  크면 409 — 사이에 원문이 늘었으면 사람이 다시 봐야 한다
- `apply` 는 **큐에 넣기만** 한다. 실제 호출은 밤 타이머(또는 「지금 실행」)가 예산 풀 상한
  안에서 최신 날짜부터 한다. 상한을 넘는 분량은 `deferred_budget` 으로 다음 밤에 이어진다
- 쓰기는 전체 워크스페이스 관리자만, 실행자·사유·범위를 감사 기록에 남긴다
- 본문은 어디에도 나가지 않는다. 수량·토큰·비용·고정 코드뿐이다
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .. import digest_jobs
from .auth import ConsoleUser

logger = logging.getLogger(__name__)


class RangeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: 비우면 수집 중인 전 채널(권한 안). 채널 ID 목록이면 그것만.
    channels: list[str] = Field(default_factory=list, max_length=2000)
    since: date
    until: date


class ApplyBody(RangeBody):
    expectedCalls: int = Field(ge=0)
    reason: str = Field(min_length=1, max_length=500)


class CancelBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=500)


class BudgetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dailyCapUsd: float = Field(ge=0, le=10_000)
    reason: str = Field(min_length=1, max_length=500)


def _master():
    import psycopg

    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        raise HTTPException(status_code=503, detail="DATABASE_URL 이 없습니다.")
    try:
        return psycopg.connect(url, row_factory=psycopg.rows.dict_row)
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="DB 에 접속하지 못했습니다.") from None


def _archive() -> str:
    root = os.getenv("ARCHIVE_DIR", "").strip()
    if not root or not Path(root).is_dir():
        raise HTTPException(status_code=503, detail="ARCHIVE_DIR 이 없습니다.")
    return root


def _num(value) -> float:
    return float(value) if isinstance(value, Decimal | int | float) else 0.0


def _iso(value) -> str | None:
    return value.isoformat() if hasattr(value, "isoformat") else None


_DAY_STATUS_SQL = """SELECT m.workspace, m.channel_id,
       count(d.id) FILTER (WHERE d.stale_at IS NULL) AS current,
       count(d.id) FILTER (WHERE d.stale_at IS NOT NULL) AS stale,
       max(d.day) FILTER (WHERE d.stale_at IS NULL) AS latest_day,
       max(d.created_at) AS latest_created
  FROM archive_channel_mode m
  LEFT JOIN channel_day_digest d
    ON d.workspace = m.workspace AND d.channel_id = m.channel_id
 WHERE m.mode = 'active' {where}
 GROUP BY m.workspace, m.channel_id
 ORDER BY m.workspace, m.channel_id"""

_WEEK_STATUS_SQL = """SELECT workspace, channel_id, max(week_start) AS latest_week,
       count(*) AS weeks
  FROM channel_week_digest
 WHERE stale_at IS NULL {where}
 GROUP BY workspace, channel_id"""


def channel_status(conn, workspaces: list[str] | None) -> tuple[list[dict], str]:
    """수집 중(active) 전 채널의 일일·주간 digest 현황. 본문은 싣지 않는다.

    `workspaces` 가 `None` 이면 전체, 목록이면 그 워크스페이스만(부분 관리자).
    주간 표가 아직 없는 설치(스키마 미적용)도 일일 현황은 보인다 — 오류 코드는 `weekError`.
    """
    where, params = "", ()
    if workspaces is not None:
        where, params = "AND m.workspace = ANY(%s)", (list(workspaces),)
    with conn.cursor() as cur:
        cur.execute(_DAY_STATUS_SQL.format(where=where), params)
        days = cur.fetchall()
    weeks: dict = {}
    week_error = ""
    try:
        with conn.cursor() as cur:
            cur.execute(
                _WEEK_STATUS_SQL.format(where=where.replace("m.workspace", "workspace")), params
            )
            for r in cur.fetchall():
                weeks[(r["workspace"], r["channel_id"])] = r
    except Exception as exc:  # noqa: BLE001 - 주간 표가 없어도 일일은 보인다
        conn.rollback()
        week_error = type(exc).__name__
    rows = []
    for r in days:
        w = weeks.get((r["workspace"], r["channel_id"])) or {}
        rows.append(
            {
                "workspace": r["workspace"],
                "channelId": r["channel_id"],
                "current": int(r["current"] or 0),
                "stale": int(r["stale"] or 0),
                "latestDay": _iso(r["latest_day"]),
                "latestCreated": _iso(r["latest_created"]),
                "weeks": int(w.get("weeks") or 0),
                "latestWeek": _iso(w.get("latest_week")),
            }
        )
    return rows, week_error


def scope(conn, body: RangeBody, user: ConsoleUser) -> list[tuple[str, str]]:
    """대상 채널. 수집 중(active)인 채널 안에서만, 관리자 권한 안에서만."""
    from .. import channel_digest_batch as batch

    if body.since > body.until:
        raise HTTPException(status_code=422, detail="시작일이 종료일보다 늦습니다.")
    if (body.until - body.since).days + 1 > digest_jobs.MAX_BACKFILL_DAYS:
        raise HTTPException(
            status_code=422, detail=f"기간은 {digest_jobs.MAX_BACKFILL_DAYS}일까지입니다."
        )
    allowed = batch.source_channels(conn, batch.ACTIVE_SCOPE)
    if not user.all_workspaces:
        mine = set(getattr(user, "workspaces", ()) or ())
        allowed = [c for c in allowed if c[0] in mine]
    if not body.channels:
        return allowed
    wanted = set(body.channels)
    picked = [c for c in allowed if c[1] in wanted]
    if {c for _, c in picked} != wanted:
        # 대상 밖 채널을 조용히 빼면 사람이 고른 범위와 실행 범위가 갈린다.
        raise HTTPException(
            status_code=422, detail="수집 중이 아니거나 권한 밖인 채널이 섞여 있습니다."
        )
    return picked


def estimate(conn, root: str, picked, body: RangeBody) -> tuple[dict, list]:
    """세기만 한다. 돌려주는 두 번째 값은 만들 (채널, 날짜) 목록."""
    from .. import channel_digest, channel_digest_build
    from .. import channel_digest_batch as batch

    plan = batch.plan(conn, root, picked, since=body.since, until=body.until)
    cost = sum(
        digest_jobs.estimate_call_usd(
            batch.DIGEST_MODEL,
            len(channel_digest.render_input(day).text),
            output_tokens=channel_digest_build.MAX_OUTPUT_TOKENS,
        )
        for day in plan.todo
    )
    cap = digest_jobs.cap(conn, "batch")
    out = {
        "since": body.since.isoformat(),
        "until": body.until.isoformat(),
        **plan.to_json(),
        "model": batch.DIGEST_MODEL,
        # 출력 상한으로 셌으므로 실제보다 크게 나온다(위로 어림).
        "estCostUsd": round(cost, 4),
        "dailyCapUsd": cap,
        "nightsToFinish": int(-(-cost // cap)) if cap > 0 else None,
    }
    return out, [(d.workspace, d.channel_id, d.day) for d in plan.todo]


def build_router(
    *,
    current_user: Callable,
    require_admin: Callable[[ConsoleUser], None],
    check_write_request: Callable[[Request], None],
    audit_event: Callable[..., None],
    connect: Callable | None = None,
    archive: Callable[[], str] | None = None,
) -> APIRouter:
    router = APIRouter()
    user_dependency = Depends(current_user)
    open_db = connect or _master
    archive_root = archive or _archive

    def _writer(user: ConsoleUser, request: Request) -> None:
        require_admin(user)
        check_write_request(request)
        if not user.all_workspaces:
            raise HTTPException(
                status_code=403, detail="전체 워크스페이스 관리자만 실행할 수 있습니다."
            )

    def _global_reader(user: ConsoleUser) -> None:
        """실행 원장·예산·소급 큐는 워크스페이스를 가리지 않는 전체 집계다.

        워크스페이스 관리자에게 보이면 다른 워크스페이스의 실행 수량·비용과 실행자
        이메일이 새어 나간다. 표에 워크스페이스 열이 없으므로 걸러 보일 수도 없다.
        """
        require_admin(user)
        if not user.all_workspaces:
            raise HTTPException(
                status_code=403, detail="전체 워크스페이스 관리자만 볼 수 있습니다."
            )

    def _audit(user: ConsoleUser, action: str, target: str, metadata: dict) -> None:
        try:
            audit_event(
                actor=user.email,
                category="operations",
                action=action,
                target_type="digest",
                target_id=target,
                outcome="succeeded",
                metadata=metadata,
            )
        except Exception:  # noqa: BLE001 - 감사 실패가 작업을 되돌리지는 못한다
            logger.warning("digest 감사 기록 실패 action=%s", action)

    @router.get("/api/digest/runs")
    def runs(user: ConsoleUser = user_dependency) -> dict:
        _global_reader(user)
        with open_db() as conn, conn.cursor() as cur:
            try:
                cur.execute(
                    "SELECT id, kind, actor, since_day, until_day, channels, planned_calls, made,"
                    " unchanged, rejected, dropped_items, skipped_over_cap, deferred_budget,"
                    " input_tokens, output_tokens, cost_usd, state, error_code, started_at,"
                    " finished_at FROM digest_run ORDER BY started_at DESC LIMIT 50"
                )
                rows = cur.fetchall()
            except Exception as exc:  # noqa: BLE001 - 스키마 미적용도 화면은 뜬다
                return {"runs": [], "error": type(exc).__name__}
        return {
            "error": "",
            "runs": [
                {
                    "id": r["id"],
                    "kind": r["kind"],
                    "actor": r["actor"],
                    "since": _iso(r["since_day"]),
                    "until": _iso(r["until_day"]),
                    "channels": r["channels"],
                    "plannedCalls": r["planned_calls"],
                    "made": r["made"],
                    "unchanged": r["unchanged"],
                    "rejected": r["rejected"] or {},
                    "droppedItems": r["dropped_items"] or {},
                    "skippedOverCap": r["skipped_over_cap"],
                    "deferredBudget": r["deferred_budget"],
                    "inputTokens": int(r["input_tokens"]),
                    "outputTokens": int(r["output_tokens"]),
                    "costUsd": _num(r["cost_usd"]),
                    "state": r["state"],
                    "errorCode": r["error_code"],
                    "startedAt": _iso(r["started_at"]),
                    "finishedAt": _iso(r["finished_at"]),
                }
                for r in rows
            ],
        }

    @router.get("/api/digest/health")
    def health(days: int = 7, user: ConsoleUser = user_dependency) -> dict:
        """서버 진단(`scripts/diag_digest.py`)과 같은 숫자. 전 워크스페이스 집계라 전체 관리자만.

        마지막 성공 시각·채널 처리/원문 없음/미완·소급 잔량·비용·캐시 적중률·stale 수. 본문 없음.
        """
        _global_reader(user)
        if not 1 <= days <= 90:
            raise HTTPException(status_code=422, detail="days 는 1~90 입니다.")
        from .. import digest_health
        from ..channel_digest_batch import today_kst

        root = os.getenv("ARCHIVE_DIR", "").strip()
        root = root if root and Path(root).is_dir() else None
        with open_db() as conn:
            return digest_health.snapshot(conn, root, today=today_kst(), days=days)

    @router.get("/api/digest/channels")
    def channels(user: ConsoleUser = user_dependency) -> dict:
        """수집 중 전 채널의 자동 요약 현황. 부분 관리자는 자기 워크스페이스만 본다."""
        require_admin(user)
        mine = None if user.all_workspaces else sorted(user.workspaces or ())
        with open_db() as conn:
            try:
                rows, week_error = channel_status(conn, mine)
            except Exception as exc:  # noqa: BLE001 - 스키마 미적용도 화면은 뜬다
                return {"channels": [], "error": type(exc).__name__, "weekError": ""}
        return {"channels": rows, "error": "", "weekError": week_error}

    @router.get("/api/digest/budget")
    def budget(user: ConsoleUser = user_dependency) -> dict:
        _global_reader(user)
        from ..channel_digest_batch import today_kst

        today = today_kst()
        with open_db() as conn:
            try:
                pots = [
                    {
                        "pool": pool,
                        "dailyCapUsd": digest_jobs.cap(conn, pool),
                        "spentTodayUsd": round(digest_jobs.spent(conn, pool, today), 4),
                        "default": digest_jobs.default_cap(pool),
                    }
                    for pool in digest_jobs.POOLS
                ]
            except Exception as exc:  # noqa: BLE001
                return {"pools": [], "error": type(exc).__name__}
        return {
            "day": today.isoformat(),
            "pools": pots,
            "error": "",
            # 대화형 풀은 아직 답변 경로가 이 원장에 쓰지 않는다 — 상한은 기존 CostGuard 가 본다.
            "note": "interactive 풀은 봇의 질문 답변 지출이다(30초마다 모아 적는다). 상한은 워크스페이스 비용 한도가 건다.",
        }

    @router.put("/api/digest/budget/{pool}")
    def put_budget(
        pool: str, body: BudgetBody, request: Request, user: ConsoleUser = user_dependency
    ) -> dict:
        _writer(user, request)
        if pool not in digest_jobs.POOLS:
            raise HTTPException(status_code=404, detail="없는 예산 풀입니다.")
        with open_db() as conn, conn.cursor() as cur:
            cur.execute(
                "INSERT INTO model_budget_policy (pool, daily_cap_usd, updated_by, reason)"
                " VALUES (%s, %s, %s, %s) ON CONFLICT (pool) DO UPDATE SET"
                " daily_cap_usd = EXCLUDED.daily_cap_usd, updated_by = EXCLUDED.updated_by,"
                " reason = EXCLUDED.reason, updated_at = now()",
                (pool, round(body.dailyCapUsd, 2), user.email, body.reason),
            )
            conn.commit()
        _audit(user, "budget_cap_change", pool, {"dailyCapUsd": round(body.dailyCapUsd, 2)})
        return {"pool": pool, "dailyCapUsd": round(body.dailyCapUsd, 2)}

    @router.get("/api/digest/backfill")
    def queue(user: ConsoleUser = user_dependency) -> dict:
        _global_reader(user)
        with open_db() as conn:
            try:
                return {"counts": digest_jobs.queue_counts(conn), "error": ""}
            except Exception as exc:  # noqa: BLE001
                return {"counts": {}, "error": type(exc).__name__}

    @router.post("/api/digest/backfill/estimate")
    def post_estimate(
        body: RangeBody, request: Request, user: ConsoleUser = user_dependency
    ) -> dict:
        require_admin(user)
        check_write_request(request)
        with open_db() as conn:
            picked = scope(conn, body, user)
            counted, _ = estimate(conn, archive_root(), picked, body)
        return counted

    @router.post("/api/digest/backfill/apply")
    def post_apply(body: ApplyBody, request: Request, user: ConsoleUser = user_dependency) -> dict:
        _writer(user, request)
        with open_db() as conn:
            picked = scope(conn, body, user)
            counted, todo = estimate(conn, archive_root(), picked, body)
            if counted["calls"] > body.expectedCalls:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"견적 뒤 분량이 늘었습니다({body.expectedCalls} → {counted['calls']}). "
                        "다시 견적하세요."
                    ),
                )
            # 만들 날만 넣는다. 지문이 같은 날·빈 날은 큐에 들어갈 이유가 없다.
            queued = digest_jobs.enqueue_days(conn, todo, actor=user.email)
        _audit(
            user,
            "digest_backfill_enqueue",
            f"{body.since}..{body.until}",
            {
                "channels": len(picked),
                "calls": counted["calls"],
                "queued": queued,
                "estCostUsd": counted["estCostUsd"],
                "reason": body.reason[:500],
            },
        )
        return {
            **counted,
            "queued": queued,
            "note": "밤 실행이 최신 날짜부터 예산 안에서 처리합니다. 넘는 분량은 다음 밤으로 이어집니다.",
        }

    @router.post("/api/digest/backfill/cancel")
    def post_cancel(
        body: CancelBody, request: Request, user: ConsoleUser = user_dependency
    ) -> dict:
        _writer(user, request)
        with open_db() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE digest_backfill_job SET state = 'cancelled', updated_at = now()"
                " WHERE state IN ('queued', 'deferred_budget')"
            )
            cancelled = cur.rowcount or 0
            conn.commit()
        _audit(
            user,
            "digest_backfill_cancel",
            "queue",
            {"cancelled": cancelled, "reason": body.reason[:500]},
        )
        return {"cancelled": cancelled}

    return router


__all__ = [
    "ApplyBody",
    "BudgetBody",
    "CancelBody",
    "RangeBody",
    "build_router",
    "estimate",
    "scope",
]

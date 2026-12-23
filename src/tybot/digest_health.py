"""자동 digest 운영 현황 — 숫자만 (B-107 P0-4).

서버 진단(`scripts/diag_digest.py`)과 콘솔(`GET /api/digest/health`)이 **같은 함수**를 쓴다.
두 곳이 따로 세면 「콘솔은 괜찮은데 서버는 멈췄다」 가 생긴다.

무엇을 보나:

- 최근 일일(`nightly`)·당일 보고 확정(`report_day`)·소급·수동 실행의 마지막 성공·마지막 상태
- 가장 최근에 만든 일일·주간 digest 시각
- 어제(밤 배치가 마지막으로 다룬 날) 기준 채널 수 — 처리됨 · 원문 없음(건너뜀) · 미완
  (원문은 있는데 현재 digest 가 없음 = 거절·예산 이월·상한·아직 안 돎)
- 소급 큐 잔량(대기 + 예산 이월)
- 최근 N일 비용·토큰, **지문 일치로 호출을 생략한 비율**(캐시 적중률)
- stale digest 수 — 원문이 바뀌어 근거에서 빠졌는데 아직 새 판이 없는 (채널, 날·주)

본문·채널 이름·사람 이름은 읽지도 돌려주지도 않는다. 채널은 개수로만 센다.
"""

from __future__ import annotations

import contextlib
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

#: 원장 종류. 표에 없는 종류도 그대로 보인다.
RUN_KINDS = ("nightly", "report_day", "backfill", "manual")

_LAST_SUCCESS = """SELECT kind, max(finished_at) AS at FROM digest_run
 WHERE state = 'done' AND finished_at IS NOT NULL GROUP BY kind"""

_LAST_RUN = """SELECT DISTINCT ON (kind) kind, state, error_code, finished_at FROM digest_run
 WHERE finished_at IS NOT NULL ORDER BY kind, finished_at DESC"""

_WINDOW_RUNS = """SELECT kind, state, made, unchanged, rejected, deferred_budget, skipped_over_cap,
       input_tokens, output_tokens, cost_usd
  FROM digest_run WHERE started_at >= %s"""

_LEDGER = """SELECT pool, coalesce(sum(cost_usd), 0) AS cost, coalesce(sum(calls), 0) AS calls
  FROM model_budget_ledger WHERE day >= %s GROUP BY pool"""

_DAY_LATEST = """SELECT max(created_at) AS created, max(day) AS day FROM channel_day_digest
 WHERE stale_at IS NULL"""

_WEEK_LATEST = """SELECT max(created_at) AS created, max(week_start) AS week FROM channel_week_digest
 WHERE stale_at IS NULL"""

#: stale 인데 같은 (채널, 날)에 현재 판이 없는 것 — 근거에서 빠진 채 다시 만들기를 기다린다.
_STALE_WAITING = """SELECT count(*) AS n FROM (
  SELECT 1 FROM {table} GROUP BY workspace, channel_id, {key}
  HAVING bool_and(stale_at IS NOT NULL)) t"""

_STALE_ROWS = "SELECT count(*) AS n FROM {table} WHERE stale_at IS NOT NULL"

_DAY_CURRENT = """SELECT workspace, channel_id FROM channel_day_digest
 WHERE stale_at IS NULL AND day = %s"""


def _get(row, key, index=0):
    if row is None:
        return None
    return row[key] if isinstance(row, dict) else row[index]


def _num(value) -> float:
    return float(value) if isinstance(value, Decimal | int | float) else 0.0


def _iso(value) -> str | None:
    return value.isoformat() if hasattr(value, "isoformat") else None


def _one(conn, sql: str, params=()):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()


def _all(conn, sql: str, params=()) -> list:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return list(cur.fetchall())


def _safe(conn, fn, errors: list[str], label: str):
    """표 하나가 없어도(스키마 미적용) 나머지는 보인다. 오류는 고정 코드로만 남긴다."""
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001
        with contextlib.suppress(Exception):
            conn.rollback()
        errors.append(f"{label}:{type(exc).__name__}")
        return None


def raw_day_exists(root: Path | str, workspace: str, channel_id: str, day: date) -> bool:
    """그 채널에 그날 일자 원문 파일이 있나. 파일 이름만 본다(읽지 않는다)."""
    root = Path(root)
    name = f"{day.isoformat()}.md"
    patterns = (
        f"workspaces/{workspace}/channels/{channel_id}__*/raw/{name}",
        f"{workspace}/{channel_id}__*/archive/raw/{name}",
    )
    return any(next(iter(root.glob(p)), None) is not None for p in patterns)


def run_totals(rows) -> dict:
    """실행 원장 행들을 더한다. 캐시 적중률 = 지문이 같아 부르지 않은 날 / 볼 날 전체."""
    made = unchanged = rejected = deferred = over_cap = 0
    in_tok = out_tok = 0
    cost = 0.0
    states: dict[str, int] = {}
    by_code: dict[str, int] = {}
    for r in rows:
        made += int(_get(r, "made", 2) or 0)
        unchanged += int(_get(r, "unchanged", 3) or 0)
        rej = _get(r, "rejected", 4) or {}
        if isinstance(rej, dict):
            rejected += sum(int(v or 0) for v in rej.values())
            for code, n in rej.items():
                by_code[str(code)] = by_code.get(str(code), 0) + int(n or 0)
        deferred += int(_get(r, "deferred_budget", 5) or 0)
        over_cap += int(_get(r, "skipped_over_cap", 6) or 0)
        in_tok += int(_get(r, "input_tokens", 7) or 0)
        out_tok += int(_get(r, "output_tokens", 8) or 0)
        cost += _num(_get(r, "cost_usd", 9))
        state = str(_get(r, "state", 1) or "")
        states[state] = states.get(state, 0) + 1
    looked = made + unchanged + rejected
    return {
        "runs": sum(states.values()),
        "runStates": states,
        "made": made,
        "unchanged": unchanged,
        "rejected": rejected,
        # 거절 사유별 수와 거절률(2026-12-23). 거절은 실행 실패가 아니라 정상 회차 안의 일이라
        # 종료 코드로는 안 보인다 — 여기서 보인다. 분모는 모델을 부른 수(만듦 + 거절).
        "rejectedByCode": dict(sorted(by_code.items(), key=lambda kv: (-kv[1], kv[0]))),
        "rejectRate": round(rejected / (made + rejected), 4) if made + rejected else None,
        "deferredBudget": deferred,
        "skippedOverCap": over_cap,
        "inputTokens": in_tok,
        "outputTokens": out_tok,
        "costUsd": round(cost, 4),
        # 지문 일치로 모델 호출을 생략한 비율. 볼 날이 없으면 None(0% 와 다르다).
        "cacheHitRate": round(unchanged / looked, 4) if looked else None,
    }


def channel_counts(conn, root, active: list[tuple[str, str]], day: date) -> dict:
    """그날 기준 채널 수. 처리됨(현재 digest 있음) · 원문 없음 · 미완(원문은 있는데 digest 없음)."""
    current = {
        (_get(r, "workspace", 0), _get(r, "channel_id", 1))
        for r in _all(conn, _DAY_CURRENT, (day,))
    }
    done = no_source = pending = 0
    for key in active:
        if key in current:
            done += 1
        elif root is None or not raw_day_exists(root, key[0], key[1], day):
            no_source += 1
        else:
            pending += 1
    return {
        "day": day.isoformat(),
        "active": len(active),
        "processed": done,
        "skippedNoSource": no_source,
        "pending": pending,
        # 원문 파일을 보지 못하면(ARCHIVE_DIR 없음) 「원문 없음」 과 「미완」 을 가르지 못한다.
        "sourceChecked": root is not None,
    }


def snapshot(conn, root=None, *, today: date, days: int = 7) -> dict:
    """운영 숫자 묶음. `conn` 은 읽기만 한다(Master 로 충분 — 모두 SELECT 권한이 있다)."""
    from . import channel_digest_batch as batch
    from . import digest_jobs

    errors: list[str] = []
    since = today - timedelta(days=days)
    out: dict = {"today": today.isoformat(), "windowDays": days}

    last_ok = _safe(conn, lambda: _all(conn, _LAST_SUCCESS), errors, "runs") or []
    last = _safe(conn, lambda: _all(conn, _LAST_RUN), errors, "runs") or []
    ok_at = {_get(r, "kind", 0): _get(r, "at", 1) for r in last_ok}
    runs = {}
    for kind in sorted(set(RUN_KINDS) | set(ok_at) | {_get(r, "kind", 0) for r in last}):
        row = next((r for r in last if _get(r, "kind", 0) == kind), None)
        runs[kind] = {
            "lastSuccessAt": _iso(ok_at.get(kind)),
            "lastFinishedAt": _iso(_get(row, "finished_at", 3)),
            "lastState": _get(row, "state", 1) or "",
            "lastErrorCode": _get(row, "error_code", 2) or "",
        }
    out["runs"] = runs

    window = _safe(conn, lambda: _all(conn, _WINDOW_RUNS, (since,)), errors, "window")
    out["window"] = run_totals(window or [])

    ledger = _safe(conn, lambda: _all(conn, _LEDGER, (since,)), errors, "ledger") or []
    out["ledger"] = {
        str(_get(r, "pool", 0)): {
            "costUsd": round(_num(_get(r, "cost", 1)), 4),
            "calls": int(_get(r, "calls", 2) or 0),
        }
        for r in ledger
    }
    budget = _safe(
        conn,
        lambda: {
            "pool": "batch",
            "capUsd": digest_jobs.cap(conn, "batch"),
            "spentTodayUsd": round(digest_jobs.spent(conn, "batch", today), 4),
        },
        errors,
        "budget",
    )
    out["batchBudget"] = budget or {}

    day_latest = _safe(conn, lambda: _one(conn, _DAY_LATEST), errors, "day")
    week_latest = _safe(conn, lambda: _one(conn, _WEEK_LATEST), errors, "week")
    out["latest"] = {
        "dailyCreatedAt": _iso(_get(day_latest, "created", 0)),
        "dailyDay": _iso(_get(day_latest, "day", 1)),
        "weeklyCreatedAt": _iso(_get(week_latest, "created", 0)),
        "weeklyWeek": _iso(_get(week_latest, "week", 1)),
    }

    queue = _safe(conn, lambda: digest_jobs.queue_counts(conn), errors, "backfill") or {}
    out["backfill"] = {
        "remaining": int(queue.get("queued", 0)) + int(queue.get("deferred_budget", 0)),
        "counts": queue,
    }

    stale = {}
    for name, table, key in (
        ("daily", "channel_day_digest", "day"),
        ("weekly", "channel_week_digest", "week_start"),
    ):
        waiting = _safe(
            conn,
            lambda t=table, k=key: _one(conn, _STALE_WAITING.format(table=t, key=k)),
            errors,
            f"stale_{name}",
        )
        rows = _safe(
            conn,
            lambda t=table: _one(conn, _STALE_ROWS.format(table=t)),
            errors,
            f"stale_{name}",
        )
        stale[name] = {
            "waiting": int(_get(waiting, "n", 0) or 0),
            "staleRows": int(_get(rows, "n", 0) or 0),
        }
    out["stale"] = stale

    active = _safe(conn, lambda: batch.active_channels(conn), errors, "channels")
    if active is not None:
        counted = _safe(
            conn,
            lambda: channel_counts(conn, root, active, today - timedelta(days=1)),
            errors,
            "channels",
        )
        out["channels"] = counted or {}
    else:
        out["channels"] = {}
    out["errors"] = errors
    return out


__all__ = ["RUN_KINDS", "channel_counts", "raw_day_exists", "run_totals", "snapshot"]

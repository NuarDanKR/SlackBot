"""DB-owned daily VIPBot ceiling, refreshed without restarting the shared runtime."""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from decimal import Decimal

log = logging.getLogger(__name__)


def _connect():
    import psycopg
    from psycopg.rows import dict_row

    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("database_unavailable")
    return psycopg.connect(url, row_factory=dict_row, connect_timeout=3)


def read() -> dict | None:
    """Return the canonical row, or None before the first console save."""
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT daily_limit_usd, revision, updated_at FROM vipbot_budget_policy WHERE singleton = true")
        row = cur.fetchone()
    return dict(row) if row else None


def save(*, limit: Decimal, expected_revision: int, actor: str, reason: str) -> dict:
    if not limit.is_finite() or limit <= 0 or limit > 10000 or limit.as_tuple().exponent < -2:
        raise ValueError("invalid_limit")
    if not actor.strip() or not reason.strip():
        raise ValueError("actor_and_reason_required")
    with _connect() as conn, conn.cursor() as cur:
        # The advisory lock also serializes the first insert, when there is no row to lock.
        cur.execute("SELECT pg_advisory_xact_lock(83972016)")
        cur.execute("SELECT revision, daily_limit_usd FROM vipbot_budget_policy WHERE singleton = true FOR UPDATE")
        old = cur.fetchone()
        revision = int(old["revision"]) if old else 0
        if revision != expected_revision:
            raise ValueError("revision_conflict")
        cur.execute(
            """INSERT INTO vipbot_budget_policy (singleton, daily_limit_usd, revision, updated_by)
               VALUES (true, %s, %s, %s)
               ON CONFLICT (singleton) DO UPDATE SET daily_limit_usd = EXCLUDED.daily_limit_usd,
                   revision = EXCLUDED.revision, updated_by = EXCLUDED.updated_by, updated_at = now()
               RETURNING daily_limit_usd, revision, updated_at""",
            (limit, revision + 1, actor.strip()),
        )
        result = dict(cur.fetchone())
        cur.execute(
            """INSERT INTO vipbot_budget_policy_audit
               (old_limit_usd, new_limit_usd, revision, actor, reason)
               VALUES (%s, %s, %s, %s, %s)""",
            (old["daily_limit_usd"] if old else None, limit, revision + 1, actor.strip(), reason.strip()),
        )
    return result


class LiveLimit:
    """Keep the last valid cap during a brief DB outage; never interpret errors as unlimited."""

    def __init__(self, fallback: float, *, refresh_seconds: float = 15) -> None:
        if not math.isfinite(fallback) or fallback <= 0:
            raise ValueError("invalid_fallback_limit")
        self._value = fallback
        self._refresh_seconds = refresh_seconds
        self._until = 0.0
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            now = time.monotonic()
            if now >= self._until:
                try:
                    row = read()
                    if row is not None:
                        candidate = float(row["daily_limit_usd"])
                        if not math.isfinite(candidate) or candidate <= 0:
                            raise ValueError("invalid_database_limit")
                        self._value = candidate
                except Exception as exc:  # noqa: BLE001 - retain last known safe ceiling
                    log.warning("VIPBot 비용 상한 DB 조회 실패; 마지막 상한 유지: %s", type(exc).__name__)
                self._until = now + self._refresh_seconds
            return self._value

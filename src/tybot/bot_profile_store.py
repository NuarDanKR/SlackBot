"""봇 profile 정본 — DB 판 원장·적용·런타임 로드 (B-105 2단계).

## 무엇이 어디에 있나

| 표 | 쓰는 쪽 | 뜻 |
|---|---|---|
| `bot_profile_revision` | 콘솔 | 저장한 판(append-only). 저장은 「적용」 이 아니다 |
| `bot_profile_rollout` | 콘솔 | 봇마다 지금 런타임이 읽을 판. 0 = 코드의 기본 profile |
| `bot_profile_runtime` | 봇 프로세스 | 기동 때 **실제로** 읽은 판과 실패 코드 |

「적용」 과 「반영」 은 다르다. 적용은 표의 값이고, 반영은 재시작한 프로세스가 그 값을
읽은 것이다. 콘솔은 둘을 따로 보여 준다 — 같은 칸에 적으면 재시작 전 화면이 거짓말을 한다.

## 런타임이 DB 에서 받는 것은 아직 둘뿐이다

엔진은 봇당 하나이고, 근거 정책·프롬프트·Slack 연결·hook 은 지금 코드가 배선한다.
DB 값이 그것을 바꾼다고 적어 두고 실제로는 무시하면, 화면은 「적용됨」 인데 봇은 그대로다.
그래서 **실제로 배선된 칸만** 바꿀 수 있게 한다(`RUNTIME_MUTABLE`). 나머지 칸이 기본
profile 과 다르면 적용을 거절한다(`runtime-field-fixed`). 배선이 늘면 이 목록이 는다.

런타임이 만드는 봇은 `RUNTIME_BOTS` 뿐이다. 다른 key 는 초안까지만 저장된다
(`runtime-unsupported`) — 새 봇을 공유 런타임에 올리는 일은 B-105 다음 단계다.

## 모르면 기본값으로, 그러나 그렇다고 적는다

DB 를 못 읽거나 판이 검증을 못 통과하면 런타임은 기본 profile 로 뜬다. 봇이 멈추는 것보다
낫다. 대신 `bot_profile_runtime.load_ok = false` 와 고정 낱말 코드를 남겨, 콘솔이 「적용한
판이 반영되지 않았다」 고 보이게 한다.
"""

from __future__ import annotations

import copy
import logging
import os
from collections.abc import Mapping
from dataclasses import dataclass

from . import bot_profile
from .bot_profile import BotProfile, BotProfileError

log = logging.getLogger(__name__)

REVISION_TABLE = "bot_profile_revision"
ROLLOUT_TABLE = "bot_profile_rollout"
ROLLOUT_AUDIT_TABLE = "bot_profile_rollout_audit"
RUNTIME_TABLE = "bot_profile_runtime"

#: 공유 런타임이 실제로 만드는 봇.
RUNTIME_BOTS = frozenset({"tybot", "vipbot"})

#: 런타임이 DB 판에서 실제로 받는 칸(점 경로). 여기 없는 칸은 기본 profile 과 같아야 한다.
RUNTIME_MUTABLE = ("summary_engine", "models.summary")

# 고정 낱말 — `bot_profile_runtime.load_error` 와 API 응답에 그대로 쓴다.
DB_UNCONFIGURED = "db_unconfigured"
DB_UNAVAILABLE = "db_unavailable"
TABLE_MISSING = "table_missing"
REVISION_MISSING = "revision_missing"

CONNECT_TIMEOUT_SECONDS = 5
MAX_REASON = 500


class StoreUnavailable(RuntimeError):
    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        super().__init__(f"{reason}: {detail}" if detail else reason)


class StoreConflict(RuntimeError):
    """다른 변경이 먼저 저장됐다. 새로 읽고 다시 하라."""


# ---------------------------------------------------------------------------
# 순수 규칙
# ---------------------------------------------------------------------------


def _get(data: Mapping, path: str):
    node = data
    for part in path.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return None
        node = node[part]
    return node


def _builtin_raw(key: str) -> dict:
    return copy.deepcopy({"tybot": bot_profile.TYBOT, "vipbot": bot_profile.VIPBOT}[key])


def _normalized(raw: Mapping) -> dict:
    """비교용. 검증을 통과한 dict 에서 기본값이 있는 칸을 채운다."""
    profile = bot_profile.validate(raw)
    return {
        "slack_connection": profile.slack_connection,
        "models.judge": profile.judge_model,
        "models.answer": profile.answer_model,
        "models.summary": profile.summary_model,
        "evidence_policy": profile.evidence_policy,
        "prompts.set": profile.prompt_set,
        "delivery.private_answers": profile.private_answers,
        "delivery.prefer_canvas": profile.prefer_canvas,
        "capabilities": sorted(profile.capabilities),
        "cost.pool": profile.cost_pool,
        "cost.daily_limit_usd": profile.daily_limit_usd,
        "report_perspective": profile.report_perspective,
        "hooks": list(profile.hooks),
        "summary_engine": profile.summary_engine,
        "display_name": profile.display_name,
    }


def check_runtime_fit(raw: Mapping) -> BotProfile:
    """이 판을 **런타임에 적용**할 수 있나. 검증 + 배선된 칸만 달라야 한다.

    `display_name` 은 화면 이름이라 런타임 동작과 무관하다 — 달라도 된다.
    """
    profile = bot_profile.validate(raw)
    if profile.key not in RUNTIME_BOTS:
        raise BotProfileError("runtime-unsupported", profile.key)
    got = _normalized(raw)
    base = _normalized(_builtin_raw(profile.key))
    fixed = sorted(
        name
        for name in got
        if name not in RUNTIME_MUTABLE and name != "display_name" and got[name] != base[name]
    )
    if fixed:
        raise BotProfileError("runtime-field-fixed", ", ".join(fixed))
    return profile


def effective_raw(key: str, body: Mapping | None) -> dict:
    """런타임이 쓸 dict. 기본 profile 위에 **배선된 칸만** 덮는다.

    적용 때 이미 `check_runtime_fit` 을 거쳤어도 여기서 한 번 더 좁힌다 — 표를 손으로
    고친 행이 배선되지 않은 칸을 바꾸지 못하게.
    """
    out = _builtin_raw(key)
    if body:
        out["summary_engine"] = body.get("summary_engine", out["summary_engine"])
        summary = _get(body, "models.summary")
        if summary is not None:
            out["models"]["summary"] = summary
        if body.get("display_name"):
            out["display_name"] = body["display_name"]
    return out


def catalog(models: frozenset[str] | None = None) -> dict:
    """화면이 고를 수 있는 값 전부. 화면은 목록을 따로 들지 않는다."""
    if models is None:
        from .gateway.router import DEFAULT_REGISTRY

        models = frozenset(DEFAULT_REGISTRY)
    return {
        "schema": bot_profile.SCHEMA,
        "models": sorted(models),
        "capabilities": sorted(bot_profile.CAPABILITIES),
        "prompt_sets": sorted(bot_profile.PROMPT_SETS),
        "hooks": sorted(bot_profile.HOOKS),
        "slack_connections": list(bot_profile.SLACK_CONNECTIONS),
        "evidence_policies": list(bot_profile.EVIDENCE_POLICIES),
        "report_perspectives": list(bot_profile.REPORT_PERSPECTIVES),
        "summary_engines": list(bot_profile.SUMMARY_ENGINES),
        "delivery_keys": sorted(bot_profile.DELIVERY_KEYS),
        "cost_pools": list(bot_profile.COST_POOLS),
        "runtime_bots": sorted(RUNTIME_BOTS),
        "runtime_mutable": list(RUNTIME_MUTABLE),
        "error_codes": sorted(ERROR_CODES),
    }


#: 화면이 라벨을 붙이는 거절 코드 전부. 늘리면 console-web 에 알린다.
ERROR_CODES = frozenset(
    {
        "independent-runtime-denied",
        "unknown-key",
        "missing-key",
        "invalid-type",
        "invalid-value",
        "model-not-registered",
        "unknown-capability",
        "hook-not-registered",
        "schema-mismatch",
        "runtime-unsupported",
        "runtime-field-fixed",
        "key-mismatch",
        "revision-missing",
    }
)


# ---------------------------------------------------------------------------
# DB
# ---------------------------------------------------------------------------


def _connect():
    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        raise StoreUnavailable(DB_UNCONFIGURED)
    try:
        import psycopg
    except ImportError as exc:  # pragma: no cover - 배포 환경에는 있다
        raise StoreUnavailable(DB_UNAVAILABLE, "psycopg") from exc
    try:
        return psycopg.connect(
            url, row_factory=psycopg.rows.dict_row, connect_timeout=CONNECT_TIMEOUT_SECONDS
        )
    except Exception as exc:
        raise StoreUnavailable(DB_UNAVAILABLE, type(exc).__name__) from exc


def _is_undefined_table(exc: BaseException) -> bool:
    return getattr(exc, "sqlstate", None) == "42P01" or type(exc).__name__ == "UndefinedTable"


class _Conn:
    """연결을 받았으면 그대로, 아니면 열고 닫는다. DB 오류는 `StoreUnavailable`."""

    def __init__(self, conn) -> None:
        self._given = conn
        self.conn = None

    def __enter__(self):
        self.conn = self._given if self._given is not None else _connect()
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if self._given is None and self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                log.debug("profile DB 연결을 닫지 못했습니다", exc_info=True)
        if exc is None or isinstance(exc, StoreUnavailable | StoreConflict | BotProfileError):
            return False
        if _is_undefined_table(exc):
            raise StoreUnavailable(TABLE_MISSING) from exc
        if type(exc).__module__.startswith("psycopg"):
            raise StoreUnavailable(DB_UNAVAILABLE, type(exc).__name__) from exc
        return False


def _reason(text: str) -> str:
    note = str(text or "").strip()
    if not note:
        raise BotProfileError("invalid-value", "reason")
    return note[:MAX_REASON]


def _actor(text: str) -> str:
    actor = str(text or "").strip()
    if not actor:
        raise BotProfileError("invalid-value", "actor")
    return actor


def latest_revision(key: str, conn=None) -> int:
    with _Conn(conn) as c:
        row = c.execute(
            f"SELECT coalesce(max(revision), 0) AS n FROM {REVISION_TABLE} WHERE bot_key = %s",
            (key,),
        ).fetchone()
    return int(row["n"])


def save_draft(
    raw: Mapping, *, key: str, actor: str, reason: str, expected_latest: int, conn=None
) -> int:
    """새 판을 저장한다(적용 아님). 돌려주는 값은 새 판 번호.

    `expected_latest` 는 화면이 본 마지막 판(없으면 0). 다르면 `StoreConflict`.
    """
    profile = bot_profile.validate(raw)
    if profile.key != key:
        raise BotProfileError("key-mismatch", f"{profile.key} != {key}")
    actor, note = _actor(actor), _reason(reason)
    from psycopg.types.json import Jsonb

    with _Conn(conn) as c, c.transaction():
        # 같은 봇의 동시 저장을 줄 세운다. 판 번호는 max+1 이라 경합하면 PK 가 막지만,
        # 그 실패를 「DB 장애」 가 아니라 「먼저 저장됨」 으로 보이게 한다.
        c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"bot_profile:{key}",))
        row = c.execute(
            f"SELECT coalesce(max(revision), 0) AS n FROM {REVISION_TABLE} WHERE bot_key = %s",
            (key,),
        ).fetchone()
        current = int(row["n"])
        if current != int(expected_latest):
            raise StoreConflict(f"다른 판이 먼저 저장됐습니다(현재 {current}).")
        revision = current + 1
        c.execute(
            f"INSERT INTO {REVISION_TABLE} (bot_key, revision, body, created_by, reason)"
            f" VALUES (%s, %s, %s, %s, %s)",
            (key, revision, Jsonb(dict(raw)), actor, note),
        )
    return revision


def _rollout_row(c, key: str, *, lock: bool = False) -> dict | None:
    sql = (
        f"SELECT active_revision, version, updated_by, updated_at FROM {ROLLOUT_TABLE}"
        f" WHERE bot_key = %s"
    )
    row = c.execute(sql + (" FOR UPDATE" if lock else ""), (key,)).fetchone()
    return dict(row) if row else None


def set_active(
    key: str,
    *,
    revision: int,
    action: str,
    actor: str,
    reason: str,
    expected_active: int,
    conn=None,
) -> dict:
    """적용(`rollout`) 또는 되돌리기(`rollback`). 0 = 기본 profile 로 되돌림.

    `expected_active` 는 화면이 본 적용 판. 다르면 `StoreConflict`.
    반영은 봇 재시작 뒤다 — 이 함수는 표만 바꾼다.
    """
    if action not in ("rollout", "rollback"):
        raise ValueError(action)
    if key not in RUNTIME_BOTS:
        raise BotProfileError("runtime-unsupported", key)
    actor, note = _actor(actor), _reason(reason)
    target = int(revision)
    if target < 0 or (action == "rollout" and target == 0):
        raise BotProfileError("invalid-value", "revision")
    with _Conn(conn) as c, c.transaction():
        if target > 0:
            row = c.execute(
                f"SELECT body FROM {REVISION_TABLE} WHERE bot_key = %s AND revision = %s",
                (key, target),
            ).fetchone()
            if not row:
                raise BotProfileError("revision-missing", str(target))
            check_runtime_fit(row["body"])
        current = _rollout_row(c, key, lock=True)
        active = int(current["active_revision"]) if current else 0
        if active != int(expected_active):
            raise StoreConflict(f"다른 적용이 먼저 저장됐습니다(현재 {active}).")
        if current:
            saved = c.execute(
                f"UPDATE {ROLLOUT_TABLE} SET active_revision = %s, version = version + 1,"
                f" updated_by = %s, updated_at = now() WHERE bot_key = %s"
                f" RETURNING active_revision, version, updated_by, updated_at",
                (target, actor, key),
            ).fetchone()
        else:
            saved = c.execute(
                f"INSERT INTO {ROLLOUT_TABLE} (bot_key, active_revision, version, updated_by)"
                f" VALUES (%s, %s, 1, %s) ON CONFLICT (bot_key) DO NOTHING"
                f" RETURNING active_revision, version, updated_by, updated_at",
                (key, target, actor),
            ).fetchone()
            if not saved:
                raise StoreConflict("다른 적용이 먼저 저장됐습니다.")
        c.execute(
            f"INSERT INTO {ROLLOUT_AUDIT_TABLE}"
            f" (bot_key, action, from_revision, to_revision, actor, reason)"
            f" VALUES (%s, %s, %s, %s, %s, %s)",
            (key, action, active, target, actor, note),
        )
    return dict(saved)


def revisions(key: str, *, limit: int = 50, conn=None) -> list[dict]:
    with _Conn(conn) as c:
        rows = c.execute(
            f"SELECT revision, body, created_by, reason, created_at FROM {REVISION_TABLE}"
            f" WHERE bot_key = %s ORDER BY revision DESC LIMIT %s",
            (key, int(limit)),
        ).fetchall()
    return [dict(r) for r in rows]


def rollout_history(key: str, *, limit: int = 50, conn=None) -> list[dict]:
    with _Conn(conn) as c:
        rows = c.execute(
            f"SELECT action, from_revision, to_revision, actor, reason, recorded_at"
            f" FROM {ROLLOUT_AUDIT_TABLE} WHERE bot_key = %s ORDER BY id DESC LIMIT %s",
            (key, int(limit)),
        ).fetchall()
    return [dict(r) for r in rows]


def state(conn=None) -> dict[str, dict]:
    """봇마다 마지막 판·적용 판·런타임 로드 상태. 목록 화면 한 번에."""
    with _Conn(conn) as c:
        latest = c.execute(
            f"SELECT DISTINCT ON (bot_key) bot_key, revision, body, created_by, created_at"
            f" FROM {REVISION_TABLE} ORDER BY bot_key, revision DESC"
        ).fetchall()
        rollouts = c.execute(
            f"SELECT bot_key, active_revision, version, updated_by, updated_at FROM {ROLLOUT_TABLE}"
        ).fetchall()
        runtime = c.execute(
            f"SELECT bot_key, loaded_revision, load_ok, load_error, loaded_at FROM {RUNTIME_TABLE}"
        ).fetchall()
    out: dict[str, dict] = {}
    for row in latest:
        out.setdefault(row["bot_key"], {})["latest"] = dict(row)
    for row in rollouts:
        out.setdefault(row["bot_key"], {})["rollout"] = dict(row)
    for row in runtime:
        out.setdefault(row["bot_key"], {})["runtime"] = dict(row)
    return out


# ---------------------------------------------------------------------------
# 런타임 로드
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Loaded:
    profile: BotProfile
    revision: int
    ok: bool
    error: str = ""


_LOADED: dict[str, Loaded] = {}


def _read_active(key: str, conn=None) -> tuple[int, Mapping | None]:
    with _Conn(conn) as c:
        row = c.execute(
            f"SELECT r.active_revision, v.body FROM {ROLLOUT_TABLE} r"
            f" LEFT JOIN {REVISION_TABLE} v"
            f"   ON v.bot_key = r.bot_key AND v.revision = r.active_revision"
            f" WHERE r.bot_key = %s",
            (key,),
        ).fetchone()
    if not row or int(row["active_revision"]) == 0:
        return 0, None
    if row["body"] is None:
        raise BotProfileError("revision-missing", str(row["active_revision"]))
    return int(row["active_revision"]), row["body"]


def load(key: str, *, read=None, record=None) -> Loaded:
    """런타임 기동 때 한 번. 실패해도 기본 profile 로 뜨고 그 사실을 남긴다."""
    read = read or _read_active
    record = record if record is not None else record_runtime
    builtin = bot_profile.builtin(key)
    try:
        revision, body = read(key)
        if body is None:
            loaded = Loaded(builtin, 0, True)
        else:
            check_runtime_fit(body)
            loaded = Loaded(bot_profile.validate(effective_raw(key, body)), revision, True)
    except StoreUnavailable as exc:
        # 표가 아직 없으면(스키마 미적용) 기본 profile 이 정답이다 — 실패로 적지 않는다.
        # DB 가 아예 없는 설치(개발 PC·단위 시험)도 같다.
        ok = exc.reason in (TABLE_MISSING, DB_UNCONFIGURED)
        loaded = Loaded(builtin, 0, ok, "" if ok else exc.reason)
    except BotProfileError as exc:
        loaded = Loaded(builtin, 0, False, exc.code)
    except Exception as exc:  # noqa: BLE001 - 봇 기동을 막지 않는다
        log.warning("profile 로드 실패 key=%s: %s", key, type(exc).__name__)
        loaded = Loaded(builtin, 0, False, DB_UNAVAILABLE)
    _LOADED[key] = loaded
    log.info(
        "profile key=%s revision=%d ok=%s error=%s summary_engine=%s",
        key,
        loaded.revision,
        loaded.ok,
        loaded.error or "-",
        loaded.profile.summary_engine,
    )
    try:
        record(key, loaded)
    except Exception as exc:  # noqa: BLE001 - 기록 실패가 기동을 막지 않는다
        log.warning("profile 로드 기록 실패 key=%s: %s", key, type(exc).__name__)
    return loaded


def loaded(key: str) -> BotProfile:
    """이 프로세스가 기동 때 읽은 profile. 아직 안 읽었으면 기본 profile."""
    hit = _LOADED.get(key)
    return hit.profile if hit else bot_profile.builtin(key)


def clear_loaded() -> None:
    _LOADED.clear()


def record_runtime(key: str, loaded: Loaded, conn=None) -> None:
    try:
        with _Conn(conn) as c, c.transaction():
            c.execute(
                f"INSERT INTO {RUNTIME_TABLE} (bot_key, loaded_revision, load_ok, load_error)"
                f" VALUES (%s, %s, %s, %s)"
                f" ON CONFLICT (bot_key) DO UPDATE SET loaded_revision = EXCLUDED.loaded_revision,"
                f" load_ok = EXCLUDED.load_ok, load_error = EXCLUDED.load_error, loaded_at = now()",
                (key, loaded.revision, loaded.ok, loaded.error),
            )
    except StoreUnavailable as exc:
        if exc.reason in (TABLE_MISSING, DB_UNCONFIGURED):
            return
        raise


__all__ = [
    "ERROR_CODES",
    "RUNTIME_BOTS",
    "RUNTIME_MUTABLE",
    "Loaded",
    "StoreConflict",
    "StoreUnavailable",
    "catalog",
    "check_runtime_fit",
    "effective_raw",
    "load",
    "loaded",
    "revisions",
    "rollout_history",
    "save_draft",
    "set_active",
    "state",
]

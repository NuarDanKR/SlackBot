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

위 규칙은 **코드에 기본 profile 이 있는 봇**(`RUNTIME_BOTS` = tybot·vipbot) 의 것이다.

## 새 봇 — 기본 profile 이 없는 공유 런타임 봇 (B-105 P0-2, 2026-12-10)

tybot·vipbot 이 아닌 key 는 **적용된 DB 판이 곧 profile** 이다(되돌아갈 코드 기본값이 없다).
공유 런타임(`slack/pilot.build_bots` → `profile_bots`)이 기동 때 그 판을 읽어 같은 프로세스·
같은 `ArchiveStore`·같은 LLM gateway 비용 장부 위에 `WorkspaceBot` 변형으로 만든다.
그래서 런타임이 **배선한 칸만** 고를 수 있다(`check_generic_fit`):

- 바꿀 수 있는 것: 표시 이름·모델 세 칸·근거 정책(기존 둘 중 하나)·프롬프트 묶음·전달·
  capability(`operational` 제외)·hook·`summary_engine=internal`
- 고정: `slack_connection=bot_connection`(워크스페이스 연결은 TYBot 몫), `summary_engine`
  은 `internal` 만(Hermes 요약은 퇴역), `report_perspective=none`(보고는 보고 잡 몫),
  `cost.daily_limit_usd` 없음(상한은 공유 gateway 의 것 — 봇별 장부를 따로 두지 않는다),
  `operational` 없음(운영 소유자는 워크스페이스당 TYBot 하나)
- 다른 런타임의 카탈로그 key(`RESERVED_KEYS`)는 profile 봇이 될 수 없다 — 같은 Slack 앱
  연결을 두 프로세스가 열게 된다

판 0(되돌리기)·판 없음 = **만들지 않는다**. 만들지 못하면 그 봇만 빠지고 TYBot 기동은
계속된다 — 사유는 `bot_profile_runtime.load_error` 의 고정 낱말(`RUNTIME_FAILURE_CODES`).

## 옛 `specialist` 판은 조용히 덮지 않는다 (B-106 P0-1, 2026-12-10)

Hermes 요약 런타임은 폐지됐고 기본 profile 은 `summary_engine=internal` 이다. 그런데 DB 에
`specialist` 판이 **명시적으로** 적용돼 있으면 그것은 사람이 고른 값(되돌리기일 수도 있다)이다.
런타임은 그 값을 그대로 읽되 `bot_profile_runtime.load_error = legacy_specialist_rollout`
(`load_ok` 는 참 — 기동은 정상)으로 남기고, 콘솔·`/채널 상태` 가 같은 낱말로 보인다.
옮기는 것은 배포 절차의 멱등 CLI 다::

    python -m tybot.bot_profile_store --migrate-internal           # dry-run(기본)
    python -m tybot.bot_profile_store --migrate-internal --apply   # 새 internal 판 append + 적용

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

#: 코드에 기본 profile 이 있는 봇(판 0 = 코드 기본값으로 돈다).
RUNTIME_BOTS = frozenset({"tybot", "vipbot"})

#: 공유 런타임 profile 봇이 될 수 없는 key. 다른 런타임이 같은 key 로 Slack 앱 연결
#: (`bot_connection.bot_key`)을 쓴다 — profile 봇으로 만들면 같은 앱 토큰으로 Socket Mode
#: 가 두 번 열려 이벤트가 갈린다. 카탈로그 확인(`profile_bots`)이 한 번 더 막는다.
RESERVED_KEYS = frozenset({"master", "archiver", "hermes", "rhwp"})

#: 새 profile 봇에서 런타임이 받지 않는 값 → 고정해야 하는 값.
GENERIC_FIXED = {
    "slack_connection": "bot_connection",
    "summary_engine": "internal",
    "report_perspective": "none",
    "cost.daily_limit_usd": None,
}

#: 새 profile 봇이 가질 수 없는 capability.
GENERIC_DENIED_CAPABILITIES = frozenset({"operational"})

#: 런타임이 DB 판에서 실제로 받는 칸(점 경로). 여기 없는 칸은 기본 profile 과 같아야 한다.
RUNTIME_MUTABLE = ("summary_engine", "models.summary")

# 고정 낱말 — `bot_profile_runtime.load_error` 와 API 응답에 그대로 쓴다.
DB_UNCONFIGURED = "db_unconfigured"
DB_UNAVAILABLE = "db_unavailable"
TABLE_MISSING = "table_missing"
REVISION_MISSING = "revision_missing"
#: 경고(실패 아님). 적용된 DB 판이 퇴역한 `summary_engine=specialist` 다(B-106).
LEGACY_SPECIALIST_ROLLOUT = "legacy_specialist_rollout"

#: 화면이 라벨을 붙이는 경고 낱말. 거절 코드(`ERROR_CODES`)와 따로 둔다 — 거절이 아니다.
WARNING_CODES = frozenset({LEGACY_SPECIALIST_ROLLOUT})

# 새 profile 봇을 **만들지 못한** 사유(B-105 P0-2). `bot_profile_runtime.load_error` 에 적는다.
#: 검증된·켜진 `bot_connection` 이 한 곳도 없다(또는 관리 워크스페이스 밖뿐이다).
CONNECTION_MISSING = "connection-missing"
#: 연결은 있는데 TYBot·VIPBot·다른 profile 봇과 같은 토큰이다. 그 워크스페이스는 뺀다.
CONNECTION_DUPLICATE = "connection-duplicate"
#: 연결 목록이나 토큰을 읽지 못했다(DB·복호화).
CONNECTION_UNAVAILABLE = "connection-unavailable"
#: `bot_catalog` 에 공유 런타임 봇(orchestrator·Slack 연결 가능·active)으로 없다.
CATALOG_NOT_SHARED_RUNTIME = "catalog-not-shared-runtime"
#: `evidence_policy=vip_access` 인데 `bot_access.BOTS` 에 key 가 없다 — 권한 판정이 늘 거절.
EVIDENCE_POLICY_UNREGISTERED = "evidence-policy-unregistered"
#: 그 밖의 구성 실패(예외 종류는 로그에만).
RUNTIME_BUILD_FAILED = "runtime-build-failed"

#: 「profile 은 읽었지만 봇을 만들지 못함」 낱말. 연결 계열은 화면이 「연결 없음」 으로 묶는다.
RUNTIME_FAILURE_CODES = frozenset(
    {
        CONNECTION_MISSING,
        CONNECTION_DUPLICATE,
        CONNECTION_UNAVAILABLE,
        CATALOG_NOT_SHARED_RUNTIME,
        EVIDENCE_POLICY_UNREGISTERED,
        RUNTIME_BUILD_FAILED,
    }
)
CONNECTION_CODES = frozenset({CONNECTION_MISSING, CONNECTION_DUPLICATE, CONNECTION_UNAVAILABLE})

#: 마이그레이션 CLI 가 남기는 실행자·사유(감사 기록). 사람이 실행해도 같은 값이 남는다 —
#: 누가 쳤는지는 `--actor` 로 덮어쓴다.
MIGRATE_ACTOR = "deploy:migrate-internal"
MIGRATE_REASON = "B-106 P0-1: Hermes 요약 런타임 폐지 — summary_engine=internal 로 이관"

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
        if profile.key in RESERVED_KEYS:
            raise BotProfileError("runtime-unsupported", profile.key)
        return check_generic_fit(raw)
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


def runtime_supported(key: str) -> bool:
    """이 key 의 판을 공유 런타임에 **적용할 수 있나**(값 검사 전, key 만 본다)."""
    if key in RUNTIME_BOTS:
        return True
    return bool(bot_profile.KEY_RE.fullmatch(str(key or ""))) and key not in RESERVED_KEYS


def check_generic_fit(raw: Mapping) -> BotProfile:
    """기본 profile 이 없는 새 봇의 판을 런타임이 **그대로** 받을 수 있나(B-105 P0-2).

    배선되지 않은 칸이 고정값과 다르면 `runtime-field-fixed` — 화면에 「적용됨」 인데
    봇은 그 값을 무시하는 상태를 만들지 않는다. 근거 정책은 기존 둘 중 하나만
    (`bot_profile.EVIDENCE_POLICIES`) — 새 정책은 없다.
    """
    profile = bot_profile.validate(raw)
    if profile.key in RUNTIME_BOTS or profile.key in RESERVED_KEYS:
        raise BotProfileError("runtime-unsupported", profile.key)
    got = _normalized(raw)
    fixed = sorted(name for name, value in GENERIC_FIXED.items() if got[name] != value)
    denied = sorted(profile.capabilities & GENERIC_DENIED_CAPABILITIES)
    fixed += [f"capabilities.{name}" for name in denied]
    if fixed:
        raise BotProfileError("runtime-field-fixed", ", ".join(fixed))
    return profile


def generic_fit_rules() -> dict:
    """화면이 새 봇 판을 그리기 전에 읽는 고정 칸. 화면은 목록을 따로 들지 않는다."""
    return {
        "fixed": dict(GENERIC_FIXED),
        "deniedCapabilities": sorted(GENERIC_DENIED_CAPABILITIES),
        "reservedKeys": sorted(RUNTIME_BOTS | RESERVED_KEYS),
    }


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
        # B-105 P0-2: 기본 profile 이 없는 새 봇의 고정 칸.
        "generic_runtime": generic_fit_rules(),
        "error_codes": sorted(ERROR_CODES),
        "warning_codes": sorted(WARNING_CODES),
        "runtime_failure_codes": sorted(RUNTIME_FAILURE_CODES),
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
        "repository-import-required",
        "separation-required",
        "repository-tag-already-submitted",
        "repository-source-required",
        "repository-source-invalid",
        "repository-source-hash-mismatch",
        "repository-version-or-key-mismatch",
        "repository-prompt-path",
        "repository-prompt-too-large",
        "repository-prompt-empty",
        "repository-manifest-too-large",
        "repository-cases-too-large",
        "repository-cases-invalid",
        "repository-sensitive-content",
        # B-114 업무 코드
        "business-handler-path",
        "business-capability-not-available",
        "business-source-required",
        "business-files-invalid",
        "business-dependencies-unsupported",
        "business-cases-invalid",
        "business-build-required",
        "business-approval-required",
    }
    | RUNTIME_FAILURE_CODES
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
    raw: Mapping, *, key: str, actor: str, reason: str, expected_latest: int, conn=None,
    repository_import: bool = False,
) -> int:
    """새 판을 저장한다(적용 아님). 돌려주는 값은 새 판 번호.

    `expected_latest` 는 화면이 본 마지막 판(없으면 0). 다르면 `StoreConflict`.
    """
    if ("source" in raw or "answer" in (raw.get("prompts") or {})) and not repository_import:
        raise BotProfileError("repository-import-required")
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
        if repository_import:
            previous = c.execute(
                f"SELECT 1 FROM {REVISION_TABLE} WHERE bot_key=%s"
                " AND body->'source'->>'tag'=%s",
                (key, raw["source"]["tag"]),
            ).fetchone()
            if previous:
                raise BotProfileError("repository-tag-already-submitted")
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
    if not runtime_supported(key):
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
            if row["body"].get("source"):
                from .console.specialist_runtime_store import RuntimeStoreError, check_separation

                author = c.execute(
                    f"SELECT created_by FROM {REVISION_TABLE} WHERE bot_key=%s AND revision=%s",
                    (key, target),
                ).fetchone()
                try:
                    check_separation(str(author["created_by"]), actor)
                except RuntimeStoreError:
                    raise BotProfileError("separation-required") from None
            if row["body"].get("business"):
                # 승인·되돌리기 모두 그 판의 업무 코드가 검역한 파일로 빌드된 뒤에만.
                from . import business_store

                business_store.require_built(c, key, target, row["body"])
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
    #: 런타임이 쓸 profile. 기본 profile 이 있는 봇은 늘 있다. 새 profile 봇은 적용 판이
    #: 없거나(판 0) 읽지 못하면 `None` — 만들지 않는다.
    profile: BotProfile | None
    revision: int
    ok: bool
    error: str = ""
    #: 기동은 정상이지만 사람이 봐야 하는 것(`WARNING_CODES`). 실패가 아니다.
    warning: str = ""

    @property
    def status_code(self) -> str:
        """`bot_profile_runtime.load_error` 에 적는 낱말. 실패가 경고보다 먼저다."""
        return self.error or self.warning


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


def _legacy_warning(profile: BotProfile, revision: int) -> str:
    """DB 판이 명시적으로 퇴역한 Hermes 요약 경로를 골랐나(B-106)."""
    if revision > 0 and profile.summary_engine == "specialist":
        return LEGACY_SPECIALIST_ROLLOUT
    return ""


def resolve(key: str, *, read=None) -> Loaded:
    """적용된 판을 읽어 런타임이 쓸 profile 을 만든다. **기록·캐시하지 않는다.**

    실패해도 기본 profile 을 돌려준다 — 봇이 멈추는 것보다 낫다. 대신 `ok`/`error` 로 적는다.
    """
    read = read or _read_active
    builtin = bot_profile.builtin(key)
    try:
        revision, body = read(key)
        if body is None:
            return Loaded(builtin, 0, True)
        check_runtime_fit(body)
        profile = bot_profile.validate(effective_raw(key, body))
        return Loaded(profile, revision, True, warning=_legacy_warning(profile, revision))
    except StoreUnavailable as exc:
        # 표가 아직 없으면(스키마 미적용) 기본 profile 이 정답이다 — 실패로 적지 않는다.
        # DB 가 아예 없는 설치(개발 PC·단위 시험)도 같다.
        ok = exc.reason in (TABLE_MISSING, DB_UNCONFIGURED)
        return Loaded(builtin, 0, ok, "" if ok else exc.reason)
    except BotProfileError as exc:
        return Loaded(builtin, 0, False, exc.code)
    except Exception as exc:  # noqa: BLE001 - 봇 기동을 막지 않는다
        log.warning("profile 로드 실패 key=%s: %s", key, type(exc).__name__)
        return Loaded(builtin, 0, False, DB_UNAVAILABLE)


def load(key: str, *, read=None, record=None) -> Loaded:
    """런타임 기동 때 한 번. 실패해도 기본 profile 로 뜨고 그 사실을 남긴다."""
    record = record if record is not None else record_runtime
    loaded = resolve(key, read=read)
    _LOADED[key] = loaded
    log.info(
        "profile key=%s revision=%d ok=%s error=%s summary_engine=%s",
        key,
        loaded.revision,
        loaded.ok,
        loaded.status_code or "-",
        loaded.profile.summary_engine,
    )
    if loaded.warning == LEGACY_SPECIALIST_ROLLOUT:
        log.warning(
            "profile key=%s revision=%d 이 퇴역한 summary_engine=specialist 입니다(Hermes 요약)."
            " 배포 절차: python -m tybot.bot_profile_store --migrate-internal --apply",
            key,
            loaded.revision,
        )
    try:
        record(key, loaded)
    except Exception as exc:  # noqa: BLE001 - 기록 실패가 기동을 막지 않는다
        log.warning("profile 로드 기록 실패 key=%s: %s", key, type(exc).__name__)
    return loaded


def resolve_generic(key: str, *, read=None) -> Loaded:
    """기본 profile 이 없는 새 봇(B-105 P0-2). 적용 판이 곧 profile 이다. 기록하지 않는다.

    판 0·판 없음은 실패가 아니라 「만들지 않음」(`profile=None`, `ok=True`). 읽지 못하거나
    검증·적용 검사를 못 통과하면 `profile=None`, `ok=False` + 고정 낱말 — 되돌아갈
    기본값이 없으니 **그 봇만** 뜨지 않는다.
    """
    read = read or _read_active
    # 읽은 판 번호는 실패에도 남긴다 — 화면이 「적용 판을 읽었지만 거절됨」 과 「재시작 대기」
    # 를 가를 수 있게(`loaded_revision == active_revision` + 실패 코드).
    revision = 0
    try:
        if not runtime_supported(key):
            raise BotProfileError("runtime-unsupported", key)
        revision, body = read(key)
        if body is None:
            return Loaded(None, 0, True)
        profile = check_generic_fit(body)
        if profile.key != key:
            raise BotProfileError("key-mismatch", f"{profile.key} != {key}")
        return Loaded(profile, revision, True)
    except StoreUnavailable as exc:
        ok = exc.reason in (TABLE_MISSING, DB_UNCONFIGURED)
        return Loaded(None, 0, ok, "" if ok else exc.reason)
    except BotProfileError as exc:
        return Loaded(None, revision, False, exc.code)
    except Exception as exc:  # noqa: BLE001 - 한 봇의 실패가 기동을 막지 않는다
        log.warning("profile 로드 실패 key=%s: %s", key, type(exc).__name__)
        return Loaded(None, 0, False, DB_UNAVAILABLE)


def profile_bot_keys(conn=None) -> list[str]:
    """공유 런타임이 기동 때 살펴볼 새 profile 봇 key(기본 profile 봇 제외).

    적용 표에 있는 key 와, 지난 기동에서 런타임 기록을 남긴 key 다 — 판 0 으로 되돌린
    봇도 들어와야 「지금은 만들지 않음」 으로 기록을 고칠 수 있다(옛 「생성됨」 이 남지 않게).
    """
    with _Conn(conn) as c:
        rows = c.execute(
            f"SELECT bot_key FROM {ROLLOUT_TABLE} UNION SELECT bot_key FROM {RUNTIME_TABLE}"
        ).fetchall()
    return sorted({str(r["bot_key"]) for r in rows} - RUNTIME_BOTS)


def current(key: str, *, read=None) -> Loaded:
    """이 프로세스가 기동 때 읽은 것. 안 읽은 프로세스(콘솔·배치)는 DB 에서 지금 값을 본다.

    `/채널 상태`·필수 앱 초대 배치가 봇과 **같은 판**을 보게 한다 — 배치가 코드 기본값만
    보면, DB 에 남은 옛 판과 어긋난 채 Hermes 를 넣거나 뺀다.
    """
    hit = _LOADED.get(key)
    return hit if hit is not None else resolve(key, read=read)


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
                (key, loaded.revision, loaded.ok, loaded.status_code),
            )
    except StoreUnavailable as exc:
        if exc.reason in (TABLE_MISSING, DB_UNCONFIGURED):
            return
        raise


# ---------------------------------------------------------------------------
# B-106 P0-1 — 옛 `specialist` 판을 `internal` 로 옮긴다(배포 절차, 멱등)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MigrationStep:
    key: str
    #: `none`(적용 판 0 — 기본 profile 이 이미 internal) · `internal`(이미 옮겨짐)
    #: · `migrate`(옮길 것) · `migrated`(이번에 옮김)
    action: str
    active_revision: int
    new_revision: int = 0


def _plan_one(c, key: str) -> tuple[MigrationStep, dict | None, int]:
    rollout = _rollout_row(c, key, lock=True)
    active = int(rollout["active_revision"]) if rollout else 0
    if active == 0:
        return MigrationStep(key, "none", 0), None, 0
    row = c.execute(
        f"SELECT body FROM {REVISION_TABLE} WHERE bot_key = %s AND revision = %s",
        (key, active),
    ).fetchone()
    if not row:
        raise BotProfileError("revision-missing", f"{key}:{active}")
    body = dict(row["body"])
    if bot_profile.validate(effective_raw(key, body)).summary_engine != "specialist":
        return MigrationStep(key, "internal", active), None, 0
    latest = c.execute(
        f"SELECT coalesce(max(revision), 0) AS n FROM {REVISION_TABLE} WHERE bot_key = %s",
        (key,),
    ).fetchone()
    new_body = copy.deepcopy(body)
    new_body["summary_engine"] = "internal"
    # 적용 전에 검사한다 — 옮긴 판이 적용 거절되면 판만 쌓이고 적용은 안 된다.
    check_runtime_fit(new_body)
    latest_n = int(latest["n"])
    return MigrationStep(key, "migrate", active, latest_n + 1), new_body, latest_n


def migrate_internal(
    *,
    apply: bool = False,
    actor: str = MIGRATE_ACTOR,
    reason: str = MIGRATE_REASON,
    keys=None,
    conn=None,
) -> list[MigrationStep]:
    """적용된 판이 `summary_engine=specialist` 인 봇을 `internal` 로 옮긴다.

    - **멱등**: 이미 internal 이거나 적용 판이 0 이면 아무것도 쓰지 않는다
    - 옛 판을 고치지 않는다. 그 판을 복사해 `summary_engine` 만 바꾼 **새 판을 append** 하고
      적용한다(`bot_profile_revision`·`bot_profile_rollout_audit` 에 실행자·사유가 남는다).
      되돌리기는 콘솔에서 옛 판으로 rollback 하면 된다
    - `apply=False`(기본)는 읽기만 한다
    - 반영은 재시작 뒤다(`tybot.service`)
    """
    targets = sorted(keys or RUNTIME_BOTS)
    actor, note = _actor(actor), _reason(reason)
    out: list[MigrationStep] = []
    with _Conn(conn) as c, c.transaction():
        for key in targets:
            if key not in RUNTIME_BOTS:
                raise BotProfileError("runtime-unsupported", key)
            c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"bot_profile:{key}",))
            step, body, latest = _plan_one(c, key)
            if step.action != "migrate" or not apply:
                out.append(step)
                continue
            revision = save_draft(
                body, key=key, actor=actor, reason=note, expected_latest=latest, conn=c
            )
            set_active(
                key,
                revision=revision,
                action="rollout",
                actor=actor,
                reason=note,
                expected_active=step.active_revision,
                conn=c,
            )
            out.append(MigrationStep(key, "migrated", step.active_revision, revision))
    return out


#: 이전이 끝났다고 볼 수 있는 결과. `migrate`(남음)·오류가 있으면 Hermes RPC 를 끄지 않는다.
MIGRATION_DONE = frozenset({"none", "internal", "migrated"})
#: 재시작 뒤 반드시 내부 요약으로 떠 있어야 하는 봇. VIPBot 은 연결이 있을 때만 뜨므로,
#: 재시작 뒤 기록을 남겼으면 같은 기준으로 본다(`verify_runtime`).
VERIFY_REQUIRED = ("tybot",)


def migration_complete(steps) -> bool:
    return all(step.action in MIGRATION_DONE for step in steps)


def verify_runtime(*, since, required=VERIFY_REQUIRED, conn=None) -> dict:
    """재시작한 봇이 **`since` 뒤에** profile 을 읽었고, 그 판이 내부 요약인지 본다.

    배포가 Hermes RPC 를 끄기 전 마지막 관문이다(B-106). 하나라도 아니면 `ok=False` —
    호출자는 Hermes 를 살려 두고 배포를 실패로 끝낸다. 판정 코드는 고정 낱말이다:
    `ok` · `not_loaded`(기록 없음·재시작 전 기록) · `load_failed` · `legacy_specialist` ·
    `specialist_engine` · `revision_missing`.
    """
    out: list[dict] = []
    with _Conn(conn) as c:
        rows = c.execute(
            f"SELECT bot_key, loaded_revision, load_ok, load_error, loaded_at >= %s AS fresh"
            f" FROM {RUNTIME_TABLE}",
            (since,),
        ).fetchall()
        by_key = {str(r["bot_key"]): r for r in rows}
        keys = sorted(set(required) | {k for k, r in by_key.items() if r["fresh"]})
        for key in keys:
            row = by_key.get(key)
            if row is None or not row["fresh"]:
                state = "not_loaded"
            elif not row["load_ok"]:
                state = "load_failed"
            elif row["load_error"] == LEGACY_SPECIALIST_ROLLOUT:
                state = "legacy_specialist"
            else:
                state = _loaded_engine_state(c, key, int(row["loaded_revision"]))
            out.append({"key": key, "state": state})
    return {"ok": bool(out) and all(b["state"] == "ok" for b in out), "bots": out}


def _loaded_engine_state(c, key: str, revision: int) -> str:
    if revision == 0:
        try:
            engine = bot_profile.builtin(key).summary_engine
        except KeyError:
            return "revision_missing"
        return "ok" if engine == "internal" else "specialist_engine"
    row = c.execute(
        f"SELECT body FROM {REVISION_TABLE} WHERE bot_key = %s AND revision = %s",
        (key, revision),
    ).fetchone()
    if not row:
        return "revision_missing"
    engine = bot_profile.validate(effective_raw(key, dict(row["body"]))).summary_engine
    return "ok" if engine == "internal" else "specialist_engine"


def _main(argv=None) -> int:
    import argparse
    import json
    import sys

    parser = argparse.ArgumentParser(
        prog="python -m tybot.bot_profile_store",
        description="봇 profile 정본 운영 명령(B-105·B-106).",
    )
    parser.add_argument(
        "--migrate-internal",
        action="store_true",
        help="적용 판이 summary_engine=specialist 인 봇을 internal 새 판으로 옮긴다",
    )
    parser.add_argument("--apply", action="store_true", help="실제로 쓴다(없으면 dry-run)")
    parser.add_argument("--actor", default=MIGRATE_ACTOR)
    parser.add_argument("--reason", default=MIGRATE_REASON)
    parser.add_argument(
        "--require-internal",
        action="store_true",
        help="옮긴 뒤 남은 migrate 가 있으면 종료 코드 3(배포가 Hermes RPC 를 끄지 않는다)",
    )
    parser.add_argument(
        "--verify-runtime",
        action="store_true",
        help="재시작 뒤 봇이 내부 요약 profile 을 읽었는지 본다(--since 필요). 아니면 종료 코드 3",
    )
    parser.add_argument("--since", help="재시작 직전 시각(ISO 8601, 시간대 포함)")
    args = parser.parse_args(argv)
    if not (args.migrate_internal or args.verify_runtime):
        parser.print_help()
        return 2

    from .envfile import load_env_file

    load_env_file()
    if args.verify_runtime:
        if not args.since:
            print("실패: --verify-runtime 에는 --since 가 필요합니다", file=sys.stderr)
            return 2
        try:
            result = verify_runtime(since=args.since)
        except StoreUnavailable as exc:
            # 기록을 못 읽으면 내부 요약으로 떴는지 모른다 — 막는 쪽(Hermes 를 살려 둔다).
            print(json.dumps({"ok": False, "bots": [], "note": exc.reason}))
            return 3
        print(json.dumps(result, ensure_ascii=False))
        return 0 if result["ok"] else 3
    try:
        steps = migrate_internal(apply=args.apply, actor=args.actor, reason=args.reason)
    except StoreUnavailable as exc:
        if exc.reason in (TABLE_MISSING, DB_UNCONFIGURED):
            # 표가 없으면 DB 판도 없다 — 기본 profile(internal)이 돈다. 할 일이 없다.
            print(json.dumps({"apply": args.apply, "steps": [], "note": exc.reason}))
            return 0
        print(f"실패: {exc.reason}", file=sys.stderr)
        return 1
    except (BotProfileError, StoreConflict) as exc:
        print(f"실패: {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "apply": args.apply,
                "steps": [step.__dict__ for step in steps],
                "restart_needed": any(step.action == "migrated" for step in steps),
            },
            ensure_ascii=False,
        )
    )
    if not args.apply and any(step.action == "migrate" for step in steps):
        print("dry-run 이었습니다. 옮기려면 --apply 를 붙여 다시 실행하세요.", file=sys.stderr)
    if args.require_internal and not migration_complete(steps):
        print("실패: 내부 요약으로 옮기지 못한 봇이 남았습니다", file=sys.stderr)
        return 3
    return 0


__all__ = [
    "CONNECTION_CODES",
    "ERROR_CODES",
    "GENERIC_FIXED",
    "LEGACY_SPECIALIST_ROLLOUT",
    "RESERVED_KEYS",
    "RUNTIME_BOTS",
    "RUNTIME_FAILURE_CODES",
    "RUNTIME_MUTABLE",
    "WARNING_CODES",
    "Loaded",
    "MigrationStep",
    "StoreConflict",
    "StoreUnavailable",
    "catalog",
    "check_generic_fit",
    "check_runtime_fit",
    "current",
    "effective_raw",
    "generic_fit_rules",
    "load",
    "loaded",
    "migrate_internal",
    "profile_bot_keys",
    "resolve",
    "resolve_generic",
    "revisions",
    "rollout_history",
    "runtime_supported",
    "save_draft",
    "set_active",
    "state",
]


if __name__ == "__main__":
    raise SystemExit(_main())

"""B-114 업무 코드 빌드·실행 상태와 호출 기록(DB). 결과 본문·사번은 두지 않는다.

| 표 | 무엇 |
|---|---|
| `bot_business_build` | 제출한 판마다 검역한 소스 묶음(불변)·빌드 상태·이미지 digest |
| `bot_business_runtime` | 봇마다 켬/끔, 배포한 판·digest, 상태·health, 호출 서명 키(암호문) |
| `bot_business_call` | 호출 메타데이터(소요·크기·결말). 질문·결과 본문·사번은 없다 |

빌드: `queued → building → built | build_failed`.
실행: `pending → deploying → running | failed`, 끄면 `disabled`, 적용 판에 업무 코드가 없으면
`stopped`. 바꾸는 쪽은 실행기(`console.business_executor`)와 콘솔 켬/끔뿐이다.
"""
from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from . import bot_profile_store as profile_store
from .bot_profile import BotProfileError

log = logging.getLogger(__name__)

BUILD_TABLE = "bot_business_build"
RUNTIME_TABLE = "bot_business_runtime"
CALL_TABLE = "bot_business_call"
BINDING_TABLE = "bot_business_binding"
#: 연결 하나에 고를 수 있는 워크스페이스 수와 이름 형식.
MAX_BINDING_WORKSPACES = 20
WORKSPACE_RE = r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}"
BUILD_STATES = ("queued", "building", "built", "build_failed")
RUNTIME_STATES = ("pending", "deploying", "running", "failed", "stopped", "disabled")


class ScopeRefused(Exception):
    """연결된(또는 새로 연결할) 워크스페이스 중 하나라도 요청자의 관리 범위 밖이다."""


#: 워크스페이스 하나를 관리할 수 있는지 답하는 판정(콘솔의 ``ConsoleUser.may_see``).
Scope = Callable[[str], bool]


def _lock_binding(c, key: str, scope: Scope | None, extra: Sequence[str] = ()) -> dict | None:
    """연결 행을 잠그고 **현재 연결**과 ``extra`` 의 워크스페이스가 모두 범위 안인지 본다.

    검사와 변경을 같은 트랜잭션에서 하기 위해서다 — 검사한 뒤 다른 요청이 연결을 바꿔
    (TOCTOU) 남의 워크스페이스 연결을 끊거나 덮어쓰지 못한다. 행이 아직 없을 때도
    두 요청이 동시에 만들지 못하도록 봇 키 단위 advisory 잠금을 먼저 건다.
    끊긴 연결(enabled=false)은 현재 연결이 아니다.
    """
    c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"{BINDING_TABLE}:{key}",))
    row = c.execute(
        f"SELECT workspaces, enabled FROM {BINDING_TABLE} WHERE bot_key=%s FOR UPDATE",
        (key,),
    ).fetchone()
    if scope is not None:
        current = list(row["workspaces"] or []) if row and row["enabled"] else []
        if not all(scope(w) for w in [*current, *extra]):
            raise ScopeRefused(key)
    return dict(row) if row else None


@dataclass(frozen=True)
class Deployment:
    """TYBot 이 호출 전에 보는 실행 상태."""

    enabled: bool
    state: str
    health: str
    revision: int
    image_digest: str
    business_sha256: str
    hmac_ciphertext: bytes | None

    @property
    def ready(self) -> bool:
        return self.enabled and self.state == "running" and self.health == "ok"


def queue_build(conn, *, key: str, revision: int, raw: Mapping, snapshot: bytes,
                actor: str) -> int:
    """제출 판의 빌드를 줄 세운다. 같은 트랜잭션에서 판 저장과 함께 부른다."""
    source, business = raw["source"], raw["business"]
    row = conn.execute(
        f"INSERT INTO {BUILD_TABLE} (bot_key, revision, source_commit, business_sha256,"
        " version, snapshot, snapshot_sha256, created_by) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)"
        " RETURNING id",
        (key, int(revision), source["commit"], business["sha256"],
         str(source["tag"]).removeprefix("v"), snapshot,
         hashlib.sha256(snapshot).hexdigest(), actor),
    ).fetchone()
    return int(row["id"])


def require_built(c, key: str, revision: int, body: Mapping) -> None:
    """승인·되돌리기 전에: 이 판의 업무 코드가 **검역한 그 파일로** 빌드됐나."""
    row = c.execute(
        f"SELECT state, business_sha256, source_commit FROM {BUILD_TABLE}"
        " WHERE bot_key=%s AND revision=%s",
        (key, int(revision)),
    ).fetchone()
    business = body.get("business") or {}
    source = body.get("source") or {}
    if (
        not row
        or row["state"] != "built"
        or row["business_sha256"] != business.get("sha256")
        or row["source_commit"] != source.get("commit")
    ):
        raise BotProfileError("business-build-required", str(revision))


def builds(key: str, *, limit: int = 20, conn=None) -> list[dict]:
    with profile_store._Conn(conn) as c:
        rows = c.execute(
            f"SELECT id, revision, version, business_sha256, state, attempts, image_digest,"
            f" error_code, created_by, created_at, updated_at FROM {BUILD_TABLE}"
            " WHERE bot_key=%s ORDER BY revision DESC LIMIT %s",
            (key, int(limit)),
        ).fetchall()
    return [dict(r) for r in rows]


def runtime(key: str, conn=None) -> dict | None:
    with profile_store._Conn(conn) as c:
        row = c.execute(
            f"SELECT enabled, state, health, deployed_revision, deployed_digest, error_code,"
            f" checked_at, updated_by, updated_at FROM {RUNTIME_TABLE} WHERE bot_key=%s",
            (key,),
        ).fetchone()
    return dict(row) if row else None


def set_enabled(key: str, *, enabled: bool, actor: str, conn=None,
                scope: Scope | None = None) -> dict:
    """관리자 켬/끔. 끄면 TYBot 은 다음 질문부터 부르지 않고, 실행기가 컨테이너를 멈춘다.

    ``scope`` 를 주면 현재 TYBot 연결의 워크스페이스가 모두 그 범위 안일 때만 바꾼다.
    """
    with profile_store._Conn(conn) as c, c.transaction():
        _lock_binding(c, key, scope)
        row = c.execute(
            f"INSERT INTO {RUNTIME_TABLE} (bot_key, enabled, state, updated_by)"
            " VALUES (%s, %s, %s, %s) ON CONFLICT (bot_key) DO UPDATE SET"
            " enabled=excluded.enabled, state=excluded.state,"
            " updated_by=excluded.updated_by, updated_at=now() RETURNING enabled, state",
            (key, enabled, "pending" if enabled else "disabled", actor),
        ).fetchone()
    return dict(row)


def read_deployment(key: str, conn=None) -> Deployment | None:
    with profile_store._Conn(conn) as c:
        row = c.execute(
            f"SELECT r.enabled, r.state, r.health, r.deployed_revision, r.deployed_digest,"
            f" r.hmac_ciphertext, b.business_sha256 FROM {RUNTIME_TABLE} r"
            f" LEFT JOIN {BUILD_TABLE} b ON b.bot_key = r.bot_key"
            " AND b.revision = r.deployed_revision AND b.image_digest = r.deployed_digest"
            " WHERE r.bot_key=%s",
            (key,),
        ).fetchone()
    if not row:
        return None
    secret = row["hmac_ciphertext"]
    return Deployment(
        enabled=bool(row["enabled"]),
        state=str(row["state"]),
        health=str(row["health"]),
        revision=int(row["deployed_revision"] or 0),
        image_digest=str(row["deployed_digest"] or ""),
        business_sha256=str(row["business_sha256"] or ""),
        hmac_ciphertext=bytes(secret) if secret else None,
    )


def record_call(audit: Mapping, conn=None) -> None:
    """호출 한 건의 메타데이터. 질문·결과·사번은 받지도 않는다."""
    with profile_store._Conn(conn) as c, c.transaction():
        c.execute(
            f"INSERT INTO {CALL_TABLE} (request_id, bot_key, revision, outcome, error_code,"
            " elapsed_ms, result_bytes, masked) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (audit["request_id"], audit["bot"], int(audit["revision"]), audit["status"],
             audit["error_code"], int(audit["elapsed_ms"]), int(audit["result_bytes"]),
             bool(audit["masked"])),
        )


def recent_calls(key: str, *, limit: int = 20, conn=None) -> list[dict]:
    with profile_store._Conn(conn) as c:
        rows = c.execute(
            f"SELECT request_id, revision, outcome, error_code, elapsed_ms, result_bytes,"
            f" masked, recorded_at FROM {CALL_TABLE} WHERE bot_key=%s ORDER BY id DESC LIMIT %s",
            (key, int(limit)),
        ).fetchall()
    return [dict(r) for r in rows]


def binding(key: str, conn=None) -> dict | None:
    with profile_store._Conn(conn) as c:
        row = c.execute(
            f"SELECT bot_key, workspaces, enabled, updated_by, updated_at FROM {BINDING_TABLE}"
            " WHERE bot_key=%s",
            (key,),
        ).fetchone()
    return dict(row) if row else None


def bind_tybot(key: str, *, workspaces: list[str], actor: str, conn=None,
               scope: Scope | None = None) -> dict:
    """승인된 업무 코드를 TYBot(본 봇)에 연결한다. 적용 판에 업무 코드가 있어야 한다.

    ``scope`` 를 주면 **현재 연결**과 **새 연결**의 워크스페이스가 모두 범위 안이어야 한다.
    """
    import re

    from . import bot_profile

    chosen = sorted(set(workspaces))
    if not chosen or len(chosen) > MAX_BINDING_WORKSPACES \
            or not all(re.fullmatch(WORKSPACE_RE, w) for w in chosen):
        raise BotProfileError("invalid-value", "workspaces")
    with profile_store._Conn(conn) as c, c.transaction():
        _lock_binding(c, key, scope, chosen)
        row = c.execute(
            "SELECT v.body FROM bot_profile_rollout o JOIN bot_profile_revision v"
            " ON v.bot_key = o.bot_key AND v.revision = o.active_revision WHERE o.bot_key=%s",
            (key,),
        ).fetchone()
        if not row or bot_profile.validate(row["body"]).business is None:
            raise BotProfileError("business-approval-required", key)
        saved = c.execute(
            f"INSERT INTO {BINDING_TABLE} (bot_key, workspaces, enabled, updated_by)"
            " VALUES (%s, %s, true, %s) ON CONFLICT (bot_key) DO UPDATE SET"
            " workspaces=excluded.workspaces, enabled=true, updated_by=excluded.updated_by,"
            " updated_at=now() RETURNING bot_key, workspaces, enabled",
            (key, chosen, actor),
        ).fetchone()
    return dict(saved)


def unbind_tybot(key: str, *, actor: str, conn=None, scope: Scope | None = None) -> None:
    with profile_store._Conn(conn) as c, c.transaction():
        _lock_binding(c, key, scope)
        c.execute(
            f"UPDATE {BINDING_TABLE} SET enabled=false, updated_by=%s, updated_at=now()"
            " WHERE bot_key=%s",
            (actor, key),
        )


def active_bindings(conn=None) -> list:
    """TYBot 이 부를 연결. 판 본문을 다시 검증해(출처 해시) 통과한 것만 돌려준다."""
    from . import bot_profile
    from .business_code import Binding

    try:
        with profile_store._Conn(conn) as c:
            rows = c.execute(
                f"SELECT b.bot_key, b.workspaces, o.active_revision, v.body FROM {BINDING_TABLE} b"
                " JOIN bot_profile_rollout o ON o.bot_key = b.bot_key"
                " JOIN bot_profile_revision v ON v.bot_key = b.bot_key"
                " AND v.revision = o.active_revision WHERE b.enabled ORDER BY b.bot_key",
            ).fetchall()
    except profile_store.StoreUnavailable as exc:
        if exc.reason in (profile_store.TABLE_MISSING, profile_store.DB_UNCONFIGURED):
            return []
        raise
    out = []
    for row in rows:
        try:
            profile = bot_profile.validate(row["body"])
        except BotProfileError as exc:
            log.error("업무 코드 연결 판 검증 실패 bot=%s code=%s", row["bot_key"], exc.code)
            continue
        if profile.business is None:
            continue
        out.append(Binding(profile.key, int(row["active_revision"]), profile.business,
                           frozenset(row["workspaces"] or ())))
    return out

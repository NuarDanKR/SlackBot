"""봇 profile 콘솔 라우트 (B-105 2단계).

공유 런타임 위의 봇은 profile 로만 다르다. 이 화면은 profile 을 검증·저장·적용·되돌리고,
런타임이 **실제로** 무엇을 읽었는지 보여 준다. 정본 규칙은 `tybot.bot_profile_store`.

## 저장·적용·반영은 서로 다르다

- 저장(`PUT draft`) — 새 판이 원장에 쌓인다. 봇은 그대로다
- 적용(`rollout`/`rollback`) — 런타임이 다음 기동 때 읽을 판을 바꾼다
- 반영 — 봇이 재시작해 그 판을 읽었다(`load`). 그 전까지 `rollout.state` 는
  `pending_restart` 다

## 거절 모양

고정 코드 거절은 `{code, blockers}` 다(console-web `ApiRefusal`). 검증 거절은
`blockers=[detail]` 에 어느 칸인지를 싣는다. 본문·토큰은 싣지 않는다 — profile 에는
애초에 시크릿이 없다(검증기가 거절한다).

## 새 봇 — 공유 런타임 profile 봇 (B-105 P0-2)

tybot·vipbot 이 아닌 key 도 적용하면 공유 런타임이 다음 기동에 만든다. 목록의 각 행은
`runtime` 칸으로 **실제로 만들어졌는지**를 따로 보인다(`created` · `no_connection` ·
`failed` · `pending_restart` · `not_created` …). 카탈로그 등록(`POST …/{key}/catalog`)은
Slack 연결(`bot_connection`)을 만들기 위한 정체성 행만 넣는다 — 켜는 것이 아니다.

## 쓰기는 전체 워크스페이스 관리자만

profile 은 그 봇이 도는 **모든 워크스페이스**의 동작을 바꾼다. 일부만 보는 관리자가
바꾸면 자기가 못 보는 곳을 바꾸는 것이 된다(원칙 3).
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Mapping
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .. import bot_profile, vip_budget_policy
from .. import bot_profile_store as store
from ..bot_profile import BotProfileError
from .auth import ConsoleUser

logger = logging.getLogger(__name__)


class ValidateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile: dict


class DraftBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    profile: dict
    #: 화면이 본 마지막 판(없으면 0). 다르면 409.
    expectedRevision: int = Field(ge=0)
    reason: str = Field(min_length=1, max_length=store.MAX_REASON)


class CatalogBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    displayName: str = Field(min_length=1, max_length=60)
    ownerTeam: str = Field(default="", max_length=60)
    reason: str = Field(min_length=1, max_length=store.MAX_REASON)


class ActiveBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: 적용할 판. 되돌리기에서 0 = 코드의 기본 profile.
    revision: int = Field(ge=0)
    #: 화면이 본 적용 판. 다르면 409.
    expectedActive: int = Field(ge=0)
    reason: str = Field(min_length=1, max_length=store.MAX_REASON)


class VipBudgetBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dailyLimitUsd: Decimal = Field(gt=0, le=10000, decimal_places=2)
    expectedRevision: int = Field(ge=0)
    reason: str = Field(min_length=1, max_length=store.MAX_REASON)


def _refuse(status: int, code: str, *blockers: str) -> HTTPException:
    return HTTPException(
        status_code=status, detail={"code": code, "blockers": [b for b in blockers if b]}
    )


def _iso(value) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value or "")


def _builtin_raw(key: str) -> dict | None:
    return {"tybot": bot_profile.TYBOT, "vipbot": bot_profile.VIPBOT}.get(key)


def _runtime_view(key: str, active: int, runtime: Mapping | None) -> dict:
    """런타임이 이 봇을 **실제로** 어떻게 했나(B-105 P0-2). 적용(`rollout`)과 따로 본다.

    - 기본 profile 봇(tybot·vipbot): `kind=builtin`. 만들지는 연결 규칙이 정하고, 여기서는
      profile 을 읽었는지만 말한다 — `loaded` · `load_failed` · `unknown`
    - 새 profile 봇: `kind=profile` — `created` · `no_connection`(연결 계열 코드) ·
      `failed`(그 밖의 코드) · `pending_restart`(적용 판과 읽은 판이 다름) ·
      `not_created`(적용 판 없음) · `unknown`(기록 없음)
    - 쓸 수 없는 key: `kind=reserved`, `state=unsupported`
    """
    loaded = int(runtime["loaded_revision"]) if runtime else None
    code = str((runtime.get("load_error") or "") if runtime else "")
    ok = bool(runtime.get("load_ok")) if runtime else None
    if key in store.RUNTIME_BOTS:
        state = "unknown" if runtime is None else ("loaded" if ok else "load_failed")
        return {"kind": "builtin", "state": state, "code": code}
    if not store.runtime_supported(key):
        return {"kind": "reserved", "state": "unsupported", "code": "runtime-unsupported"}
    if active == 0 and (loaded in (None, 0)):
        state = "not_created" if not code else "failed"
    elif loaded != active:
        state = "pending_restart"
    elif code in store.CONNECTION_CODES:
        state = "no_connection"
    elif code or not ok:
        state = "failed"
    else:
        state = "created"
    return {"kind": "profile", "state": state, "code": code}


def record(key: str, row: Mapping, *, bodies: Mapping[tuple[str, int], Mapping]) -> dict:
    """봇 하나의 `ProfileRecord`. `row` 는 `store.state()` 의 한 항목."""
    rollout = row.get("rollout") or {}
    latest = row.get("latest") or {}
    runtime = row.get("runtime")
    active = int(rollout.get("active_revision") or 0)
    default = _builtin_raw(key)
    # 「기본」 은 코드에 기본 profile 이 있는 봇이 아직 DB 판을 쓰지 않는 상태다.
    # 기본 profile 이 없는 새 봇은 판 0 이어도 기본이 아니다 — 적용된 판이 없을 뿐이다.
    builtin = active == 0 and default is not None
    profile = default if active == 0 else bodies.get((key, active))
    if active == 0 and profile is None:
        # 기본 profile 이 없는 봇(새 봇)은 적용된 판이 없다 — 마지막 판을 보여 준다.
        profile = latest.get("body")
    loaded_revision = int(runtime["loaded_revision"]) if runtime else None
    runtime_error = str((runtime["load_error"] or "") if runtime else "")
    if not store.runtime_supported(key) or (key not in store.RUNTIME_BOTS and active == 0):
        # 쓸 수 없는 key, 또는 적용된 판이 없는 새 봇. 새 봇을 판 0 으로 되돌린 뒤 재시작
        # 전이면 런타임은 아직 옛 판으로 돈다 — 그건 `runtime.state` 가 말한다.
        state = (
            "pending_restart"
            if store.runtime_supported(key) and loaded_revision not in (None, 0)
            else "draft"
        )
    elif loaded_revision is None and active == 0:
        # 바꾼 적 없는 봇은 런타임 기록이 없어도 기본 profile 로 돈다 — 기다릴 재시작이 없다.
        state = "active"
    elif loaded_revision != active:
        state = "pending_restart"
    else:
        state = "active"
    # 퇴역한 Hermes 요약 경로(B-106 P0-1). 적용 판이 그것이거나, 런타임이 그렇게 읽었다.
    # 조용히 덮지 않는다 — 화면이 보여 주고 사람이 `--migrate-internal` 이나 새 판으로 옮긴다.
    warnings = []
    legacy = (
        active > 0
        and isinstance(profile, Mapping)
        and profile.get("summary_engine", bot_profile.DEFAULT_SUMMARY_ENGINE) == "specialist"
    ) or runtime_error == store.LEGACY_SPECIALIST_ROLLOUT
    if legacy:
        warnings.append(store.LEGACY_SPECIALIST_ROLLOUT)
    out = {
        "key": key,
        "profile": profile,
        "warnings": warnings,
        "revision": active,
        "builtin": builtin,
        "latestRevision": int(latest.get("revision") or 0),
        "runtimeSupported": store.runtime_supported(key),
        # B-105 P0-2: 런타임이 실제로 만들었나. 적용(`rollout`)·로드(`load`)와 다른 질문이다.
        "runtime": _runtime_view(key, active, runtime),
        "rollout": {
            "state": state,
            # 워크스페이스 단위 적용은 아직 없다 — 엔진이 봇당 하나다. 빈 목록 = 전체.
            "workspaces": [],
            "version": int(rollout.get("version") or 0),
            "updatedBy": rollout.get("updated_by") or "",
            "updatedAt": _iso(rollout.get("updated_at")),
        },
        "load": {
            "ok": bool(runtime["load_ok"]) if runtime else None,
            # 경고 낱말(`WARNING_CODES`)은 실패가 아니다 — `error` 가 아니라 `warning` 에 싣는다.
            "error": runtime_error if runtime_error not in store.WARNING_CODES else "",
            "warning": runtime_error if runtime_error in store.WARNING_CODES else "",
            "revision": loaded_revision,
            "loadedAt": _iso(runtime["loaded_at"]) if runtime else "",
        },
    }
    return out


def build_router(
    *,
    current_user: Callable,
    require_admin: Callable[[ConsoleUser], None],
    check_write_request: Callable[[Request], None],
    audit_event: Callable[..., None],
    state=None,
    revisions=None,
    rollout_history=None,
    save_draft=None,
    set_active=None,
    register_catalog=None,
    models: frozenset[str] | None = None,
) -> APIRouter:
    router = APIRouter()
    user_dependency = Depends(current_user)
    read_state = state or store.state
    read_revisions = revisions or store.revisions
    read_rollouts = rollout_history or store.rollout_history
    do_save = save_draft or store.save_draft
    do_set = set_active or store.set_active
    if register_catalog is None:

        def register_catalog(key: str, **kwargs) -> dict:
            from .bot_admin import register_profile_bot

            return register_profile_bot(key, **kwargs)

    def _writer(user: ConsoleUser, request: Request) -> None:
        require_admin(user)
        check_write_request(request)
        if not user.all_workspaces:
            raise HTTPException(
                status_code=403, detail="전체 워크스페이스 권한이 있는 관리자만 바꿀 수 있습니다."
            )

    def _unavailable(exc: store.StoreUnavailable) -> HTTPException:
        return _refuse(503, "profile-store-unavailable", exc.reason)

    def _records() -> list[dict]:
        try:
            rows = read_state()
        except store.StoreUnavailable as exc:
            if exc.reason != store.TABLE_MISSING:
                raise _unavailable(exc) from None
            rows = {}
        keys = sorted(set(rows) | set(bot_profile.BUILTIN))
        bodies: dict[tuple[str, int], Mapping] = {}
        for key in keys:
            active = int(((rows.get(key) or {}).get("rollout") or {}).get("active_revision") or 0)
            if active:
                for rev in read_revisions(key, limit=200):
                    if int(rev["revision"]) == active:
                        bodies[(key, active)] = rev["body"]
                        break
        return [record(k, rows.get(k) or {}, bodies=bodies) for k in keys]

    def _audit(user: ConsoleUser, action: str, key: str, metadata: dict) -> bool:
        try:
            audit_event(
                actor=user.email,
                category="environment",
                action=action,
                target_type="bot_profile",
                target_id=key,
                outcome="succeeded",
                metadata=metadata,
            )
            return True
        except Exception:  # noqa: BLE001 - 감사 실패가 저장을 되돌리지는 못한다
            return False

    @router.get("/api/bot-profiles")
    def list_profiles(user: ConsoleUser = user_dependency) -> dict:
        require_admin(user)
        return {"profiles": _records()}

    @router.get("/api/bot-profiles/catalog")
    def get_catalog(user: ConsoleUser = user_dependency) -> dict:
        require_admin(user)
        return store.catalog(models)

    @router.get("/api/bot-profiles/vipbot/daily-budget")
    def get_vip_budget(user: ConsoleUser = user_dependency) -> dict:
        require_admin(user)
        try:
            row = vip_budget_policy.read()
        except Exception as exc:  # noqa: BLE001 - no budget displayed as a successful read
            raise _refuse(503, "vip-budget-unavailable", type(exc).__name__) from None
        if row is None:
            legacy = os.getenv("VIPBOT_DAILY_LIMIT_USD", "").strip()
            try:
                fallback = float(legacy)
            except ValueError:
                fallback = None
            return {"source": "legacy", "dailyLimitUsd": fallback,
                    "revision": 0}
        return {"source": "db", "dailyLimitUsd": float(row["daily_limit_usd"]),
                "revision": int(row["revision"]), "updatedAt": _iso(row["updated_at"])}

    @router.put("/api/bot-profiles/vipbot/daily-budget")
    def put_vip_budget(body: VipBudgetBody, request: Request,
                       user: ConsoleUser = user_dependency) -> dict:
        _writer(user, request)
        try:
            row = vip_budget_policy.save(limit=body.dailyLimitUsd,
                                         expected_revision=body.expectedRevision,
                                         actor=user.email, reason=body.reason)
        except ValueError as exc:
            code = str(exc)
            raise _refuse(409 if code == "revision_conflict" else 422, code) from None
        except Exception as exc:  # noqa: BLE001 - DB errors must not report success
            raise _refuse(503, "vip-budget-unavailable", type(exc).__name__) from None
        return {"source": "db", "dailyLimitUsd": float(row["daily_limit_usd"]),
                "revision": int(row["revision"]), "effectiveWithinSeconds": 15}

    @router.post("/api/bot-profiles/validate")
    def validate_profile(body: ValidateBody, user: ConsoleUser = user_dependency) -> dict:
        # 읽기 전용 검사다. 저장하지 않으므로 CSRF 를 요구하지 않는다.
        require_admin(user)
        try:
            profile = bot_profile.validate(body.profile, models=models)
        except BotProfileError as exc:
            return {"ok": False, "code": exc.code, "detail": exc.detail}
        runtime = {"ok": True, "code": "", "detail": ""}
        if store.runtime_supported(profile.key):
            try:
                store.check_runtime_fit(body.profile)
            except BotProfileError as exc:
                runtime = {"ok": False, "code": exc.code, "detail": exc.detail}
        else:
            runtime = {"ok": False, "code": "runtime-unsupported", "detail": profile.key}
        # `ok` 는 저장 가능, `runtime.ok` 는 적용 가능.
        return {"ok": True, "runtime": runtime}

    @router.get("/api/bot-profiles/{key}")
    def get_profile(key: str, user: ConsoleUser = user_dependency) -> dict:
        require_admin(user)
        found = next((r for r in _records() if r["key"] == key), None)
        if found is None:
            raise _refuse(404, "profile-not-found", key)
        if found["latestRevision"] > found["revision"]:
            latest = read_revisions(key, limit=1)
            if latest:
                found["draft"] = {
                    "profile": latest[0]["body"],
                    "revision": int(latest[0]["revision"]),
                }
        return found

    @router.get("/api/bot-profiles/{key}/revisions")
    def list_revisions(key: str, user: ConsoleUser = user_dependency) -> dict:
        require_admin(user)
        try:
            revs = read_revisions(key, limit=50)
            rolls = read_rollouts(key, limit=50)
            rows = read_state().get(key) or {}
        except store.StoreUnavailable as exc:
            if exc.reason != store.TABLE_MISSING:
                raise _unavailable(exc) from None
            revs, rolls, rows = [], [], {}
        active = int((rows.get("rollout") or {}).get("active_revision") or 0)
        ever = {int(r["to_revision"]) for r in rolls}
        return {
            "revisions": [
                {
                    "revision": int(r["revision"]),
                    "state": "active"
                    if int(r["revision"]) == active
                    else ("rolled_back" if int(r["revision"]) in ever else "draft"),
                    "profile": r["body"],
                    "createdBy": r["created_by"],
                    "createdAt": _iso(r["created_at"]),
                    "reason": r["reason"],
                }
                for r in revs
            ],
            "rollouts": [
                {
                    "action": r["action"],
                    "fromRevision": int(r["from_revision"]),
                    "toRevision": int(r["to_revision"]),
                    "actor": r["actor"],
                    "reason": r["reason"],
                    "recordedAt": _iso(r["recorded_at"]),
                }
                for r in rolls
            ],
        }

    @router.put("/api/bot-profiles/{key}/draft")
    def put_draft(
        key: str, body: DraftBody, request: Request, user: ConsoleUser = user_dependency
    ) -> dict:
        _writer(user, request)
        try:
            revision = do_save(
                body.profile,
                key=key,
                actor=user.email,
                reason=body.reason,
                expected_latest=body.expectedRevision,
            )
        except BotProfileError as exc:
            raise _refuse(422, exc.code, exc.detail) from None
        except store.StoreConflict as exc:
            raise _refuse(409, "profile-conflict", str(exc)) from None
        except store.StoreUnavailable as exc:
            raise _unavailable(exc) from None
        logger.warning("profile 저장 — actor=%s key=%s revision=%s", user.email, key, revision)
        audited = _audit(user, "profile_draft", key, {"revision": revision})
        return {"key": key, "revision": revision, "audited": audited}

    def _activate(key: str, body: ActiveBody, user: ConsoleUser, action: str) -> dict:
        try:
            saved = do_set(
                key,
                revision=body.revision,
                action=action,
                actor=user.email,
                reason=body.reason,
                expected_active=body.expectedActive,
            )
        except BotProfileError as exc:
            raise _refuse(422, exc.code, exc.detail) from None
        except store.StoreConflict as exc:
            raise _refuse(409, "profile-conflict", str(exc)) from None
        except store.StoreUnavailable as exc:
            raise _unavailable(exc) from None
        logger.warning(
            "profile %s — actor=%s key=%s %s→%s",
            action,
            user.email,
            key,
            body.expectedActive,
            body.revision,
        )
        audited = _audit(
            user,
            f"profile_{action}",
            key,
            {"fromRevision": body.expectedActive, "toRevision": body.revision},
        )
        return {
            "key": key,
            "revision": int(saved["active_revision"]),
            "version": int(saved["version"]),
            "audited": audited,
            "restartNote": "적용한 판은 봇을 재시작한 뒤 반영됩니다. 반영 여부는 load 칸에서 확인합니다.",
        }

    @router.post("/api/bot-profiles/{key}/catalog")
    def post_catalog(
        key: str, body: CatalogBody, request: Request, user: ConsoleUser = user_dependency
    ) -> dict:
        """새 profile 봇을 카탈로그에 올린다 — Slack 연결을 저장할 수 있게. 켜지 않는다."""
        _writer(user, request)
        from .bot_admin import Actor, BotAdminRefused

        try:
            detail = register_catalog(
                key,
                display_name=body.displayName,
                owner_team=body.ownerTeam,
                actor=Actor(user.email, body.reason),
            )
        except BotAdminRefused as exc:
            raise _refuse(422, "profile-catalog-refused", str(exc)) from None
        logger.warning("profile 봇 카탈로그 등록 — actor=%s key=%s", user.email, key)
        audited = _audit(user, "profile_catalog", key, {"category": "orchestrator"})
        return {"key": key, "bot": detail, "audited": audited}

    @router.post("/api/bot-profiles/{key}/rollout")
    def post_rollout(
        key: str, body: ActiveBody, request: Request, user: ConsoleUser = user_dependency
    ) -> dict:
        _writer(user, request)
        return _activate(key, body, user, "rollout")

    @router.post("/api/bot-profiles/{key}/rollback")
    def post_rollback(
        key: str, body: ActiveBody, request: Request, user: ConsoleUser = user_dependency
    ) -> dict:
        _writer(user, request)
        return _activate(key, body, user, "rollback")

    return router


__all__ = ["ActiveBody", "CatalogBody", "DraftBody", "ValidateBody", "build_router", "record"]

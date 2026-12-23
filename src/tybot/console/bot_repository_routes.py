"""B-114 소유자 한정 저장소 연결·태그 검역·profile 판 제출."""
from __future__ import annotations

import logging
import subprocess
import tempfile
import threading
from pathlib import Path

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .. import bot_profile_store as store
from .. import bot_repository as repository
from .. import business_store
from ..bot_profile import KEY_RE, BotProfileError
from .auth import ConsoleUser
from .bot_admin import BotAdminRefused, _normalize_repository
from .bot_executor import ExecutorError, clone_tag
from .business_executor import executor_ready
from .workspace_store import WorkspaceStoreError, _fernet

log = logging.getLogger(__name__)
FETCH_SLOTS = threading.BoundedSemaphore(4)
#: 봇 소유만으로는 부족하다 — 연결을 바꾸는 사람은 **현재 연결된 워크스페이스 전부**(bind 는
#: 새 대상까지)를 관리할 수 있어야 한다. 검사는 저장소가 연결 행을 잠근 같은 트랜잭션에서 한다.
SCOPE_REFUSED = "이 봇이 연결된 워크스페이스 중 관리 권한이 없는 곳이 있습니다."


class ConnectBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=2, max_length=32)
    repositoryUrl: str = Field(min_length=1, max_length=300)
    repositoryPrivate: bool = False
    reason: str = Field(min_length=1, max_length=500)


class SubmitBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tag: str = Field(min_length=1, max_length=100)
    expectedRevision: int = Field(ge=0)
    reason: str = Field(min_length=1, max_length=500)


class SwitchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1, max_length=500)


class BindBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workspaces: list[str] = Field(min_length=1, max_length=20)
    reason: str = Field(min_length=1, max_length=500)


def contract() -> dict:
    """화면에 보이는 **서버의 실제 계약**. 값은 코드 상수에서 온다(화면이 따로 들지 않는다)."""
    from .. import bot_profile as profile
    from .. import business_code, business_runner

    return {
        "contract": business_runner.CONTRACT,
        "requestSchema": business_runner.REQUEST_SCHEMA,
        "resultSchema": business_runner.RESULT_SCHEMA,
        "handler": profile.BUSINESS_HANDLER,
        "runtimes": list(profile.BUSINESS_RUNTIMES),
        "capabilities": sorted(profile.BUSINESS_CAPABILITIES),
        "reservedCapabilities": sorted(profile.BUSINESS_RESERVED),
        "statuses": list(business_runner.STATUSES),
        "maxTimeoutSeconds": profile.BUSINESS_TIMEOUT_MAX,
        "maxResultBytes": profile.BUSINESS_RESULT_MAX,
        "maxRequestBytes": business_runner.MAX_REQUEST_BYTES,
        "concurrency": business_code.CONCURRENCY,
        "network": "none",
        "employeeId": "확인된 사번을 기본 전달(모델 입력·로그에는 넣지 않음)",
        "resultRetention": "본문 미보존 — 호출 메타데이터만 기록",
    }


def _iso(value) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value or "")


def owned(key: str, user: ConsoleUser) -> dict:
    with store._Conn(None) as conn:
        row = conn.execute(
            "SELECT * FROM bot_profile_repository WHERE bot_key=%s", (key,)
        ).fetchone()
    if row is None:
        raise HTTPException(404, "저장소가 연결된 봇이 없습니다.")
    if not user.is_admin and row["owner_email"].lower() != user.email.lower():
        raise HTTPException(403, "본인이 담당하는 봇만 볼 수 있습니다.")
    return dict(row)


def build_router(*, current_user, check_write_request, audit_event):
    def storage_guard():
        try:
            yield
        except (store.StoreUnavailable, WorkspaceStoreError, InvalidToken):
            raise HTTPException(503, "저장소 DB 또는 암호화 설정을 확인하세요.") from None

    router = APIRouter(dependencies=[Depends(storage_guard)])
    dependency = Depends(current_user)

    def developer(user):
        if not user.may_manage_bot:
            raise HTTPException(403, "개발자 권한이 필요합니다.")

    @router.get("/api/bot-profiles/template.zip")
    def template(user: ConsoleUser = dependency):
        developer(user)
        try:
            data = repository.template_zip()
        except OSError:
            raise HTTPException(503, "서버에 개발 템플릿 파일이 없습니다. 배포 상태를 확인하세요.") from None
        return Response(data, media_type="application/zip", headers={
            "Content-Disposition": 'attachment; filename="tybot-profile.zip"',
            "Cache-Control": "no-store",
        })

    @router.get("/api/bot-repositories")
    def listing(user: ConsoleUser = dependency):
        developer(user)
        with store._Conn(None) as conn:
            rows = conn.execute(
                "SELECT bot_key, owner_email, repository_url, repository_private FROM bot_profile_repository"
                + ("" if user.is_admin else " WHERE lower(owner_email)=lower(%s)"),
                () if user.is_admin else (user.email,),
            ).fetchall()
        return {"repositories": [dict(r) for r in rows]}

    @router.post("/api/bot-repositories")
    def connect(body: ConnectBody, request: Request, user: ConsoleUser = dependency):
        developer(user)
        check_write_request(request)
        if not body.reason.strip():
            raise HTTPException(422, "연결 사유를 적어 주세요.")
        if not KEY_RE.fullmatch(body.key) or not store.runtime_supported(body.key) \
                or body.key in store.RUNTIME_BOTS:
            raise HTTPException(422, "새 봇 키를 확인하세요.")
        try:
            repository_url = _normalize_repository(body.repositoryUrl)
        except BotAdminRefused:
            raise HTTPException(422, "GitHub HTTPS 저장소 주소를 확인하세요.") from None
        with store._Conn(None) as conn, conn.transaction():
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"bot_profile:{body.key}",))
            exists = conn.execute(
                "SELECT 1 FROM bot_profile_repository WHERE bot_key=%s UNION ALL "
                "SELECT 1 FROM bot_profile_revision WHERE bot_key=%s UNION ALL "
                "SELECT 1 FROM bot_catalog WHERE key=%s",
                (body.key, body.key, body.key),
            ).fetchone()
            if exists:
                raise HTTPException(409, "이미 등록된 봇 키입니다.")
            conn.execute(
                "INSERT INTO bot_profile_repository"
                " (bot_key, owner_email, repository_url, repository_private)"
                " VALUES (%s,%s,%s,%s)",
                (body.key, user.email.lower(), repository_url, body.repositoryPrivate),
            )
        audit_event(actor=user.email, category="environment", action="bot_repository_connect",
                    target_type="bot_profile", target_id=body.key, outcome="succeeded",
                    metadata={"reason": body.reason})
        return {"key": body.key}

    @router.post("/api/bot-repositories/{key}/submit")
    def submit(key: str, body: SubmitBody, request: Request, user: ConsoleUser = dependency):
        developer(user)
        check_write_request(request)
        registration = owned(key, user)
        if not repository.TAG.fullmatch(body.tag):
            raise HTTPException(422, "태그는 v0.1.0 형식이어야 합니다.")
        if not FETCH_SLOTS.acquire(blocking=False):
            raise HTTPException(429, "저장소 검사 4건이 진행 중입니다. 잠시 후 다시 제출하세요.")
        try:
            private_key = None
            if registration["repository_private"]:
                encrypted = registration.get("deploy_key_ciphertext")
                if not encrypted:
                    raise HTTPException(422, "읽기 전용 Deploy key를 등록하세요.")
                private_key = _fernet().decrypt(bytes(encrypted))
            with tempfile.TemporaryDirectory(prefix="tybot-profile-") as directory:
                root = Path(directory) / "source"
                commit = clone_tag(
                    registration["repository_url"], body.tag, root, private_key=private_key,
                    require_tag=True,
                )
                raw = repository.inspect(root, key=key, repo=registration["repository_url"],
                                         tag=body.tag, commit=commit)
                packed = repository.snapshot(root) if raw.get("business") else None
            if packed is None:
                revision = store.save_draft(
                    raw, key=key, actor=user.email, reason=body.reason,
                    expected_latest=body.expectedRevision, repository_import=True,
                )
            else:
                # 판과 빌드 대기를 한 트랜잭션에. 판만 있고 빌드가 없는 상태를 만들지 않는다.
                with store._Conn(None) as conn, conn.transaction():
                    revision = store.save_draft(
                        raw, key=key, actor=user.email, reason=body.reason,
                        expected_latest=body.expectedRevision, repository_import=True,
                        conn=conn,
                    )
                    business_store.queue_build(conn, key=key, revision=revision, raw=raw,
                                               snapshot=packed, actor=user.email)
        except store.StoreConflict:
            raise HTTPException(409, "새 판이 먼저 제출됐습니다. 목록을 새로 불러오세요.") from None
        except (BotProfileError, ExecutorError, ValueError, OSError, subprocess.TimeoutExpired,
                WorkspaceStoreError) as exc:
            log.warning("profile tag refused key=%s error=%s", key, type(exc).__name__)
            raise HTTPException(422, getattr(exc, "code", "repository-inspection-failed")) from None
        finally:
            FETCH_SLOTS.release()
        audit_event(actor=user.email, category="environment", action="bot_repository_submit",
                    target_type="bot_profile", target_id=key, outcome="succeeded",
                    metadata={"revision": revision, "commit": commit, "tag": body.tag})
        checks = ["manifest", "prompt", "cases-format", "runtime-fit"]
        if packed is not None:
            checks += ["business-files", "business-cases-format"]
        return {"key": key, "revision": revision, "source": raw["source"],
                "checks": checks,
                "state": "build_queued" if packed is not None else "awaiting_admin"}

    @router.get("/api/bot-repositories/{key}")
    def detail(key: str, user: ConsoleUser = dependency):
        developer(user)
        registration = owned(key, user)
        revisions = store.revisions(key)
        state = store.state().get(key) or {}
        loaded = state.get("runtime") or {}
        try:
            builds = business_store.builds(key)
            runtime = business_store.runtime(key)
            calls = business_store.recent_calls(key, limit=10)
            bound = business_store.binding(key)
        except store.StoreUnavailable as exc:
            if exc.reason != store.TABLE_MISSING:
                raise
            builds, runtime, calls, bound = [], None, [], None
        return {
            "repository": {k: registration.get(k) for k in (
                "bot_key", "owner_email", "repository_url", "repository_private", "deploy_public_key",
            )},
            "revisions": [
                {"revision": int(r["revision"]), "profile": r["body"],
                 "createdBy": r["created_by"], "reason": r["reason"]}
                for r in revisions
            ],
            "activeRevision": int((state.get("rollout") or {}).get("active_revision") or 0),
            "loadedRevision": int(loaded.get("loaded_revision") or 0),
            "builds": [
                {"revision": int(b["revision"]), "version": b["version"], "state": b["state"],
                 "attempts": int(b["attempts"]), "imageDigest": b["image_digest"] or "",
                 "businessSha256": b["business_sha256"], "errorCode": b["error_code"] or "",
                 "updatedAt": _iso(b["updated_at"])}
                for b in builds
            ],
            "runtime": None if runtime is None else {
                "enabled": bool(runtime["enabled"]), "state": runtime["state"],
                "health": runtime["health"],
                "deployedRevision": int(runtime["deployed_revision"] or 0),
                "deployedDigest": runtime["deployed_digest"] or "",
                "errorCode": runtime["error_code"] or "",
                "checkedAt": _iso(runtime["checked_at"]) if runtime["checked_at"] else "",
            },
            "calls": [
                {"outcome": c["outcome"], "errorCode": c["error_code"],
                 "elapsedMs": int(c["elapsed_ms"]), "resultBytes": int(c["result_bytes"]),
                 "masked": bool(c["masked"]), "revision": int(c["revision"]),
                 "recordedAt": _iso(c["recorded_at"])}
                for c in calls
            ],
            "executorReady": executor_ready(),
            "contract": contract(),
            "tybotBinding": None if not bound else {
                "enabled": bool(bound["enabled"]), "workspaces": list(bound["workspaces"] or []),
                "updatedBy": bound["updated_by"], "updatedAt": _iso(bound["updated_at"]),
            },
        }

    def _switch(key: str, body: SwitchBody, request: Request, user: ConsoleUser, enabled: bool):
        if not user.is_admin:
            raise HTTPException(403, "관리자만 업무 코드를 켜고 끌 수 있습니다.")
        check_write_request(request)
        owned(key, user)
        if not body.reason.strip():
            raise HTTPException(422, "사유를 적어 주세요.")
        try:
            saved = business_store.set_enabled(key, enabled=enabled, actor=user.email,
                                               scope=user.may_see)
        except business_store.ScopeRefused:
            raise HTTPException(403, SCOPE_REFUSED) from None
        audit_event(actor=user.email, category="environment",
                    action="bot_business_enable" if enabled else "bot_business_disable",
                    target_type="bot_profile", target_id=key, outcome="succeeded",
                    metadata={"reason": body.reason})
        return {"key": key, "enabled": bool(saved["enabled"]), "state": saved["state"]}

    @router.post("/api/bot-repositories/{key}/business/disable")
    def disable(key: str, body: SwitchBody, request: Request, user: ConsoleUser = dependency):
        """즉시 멈춤. TYBot 은 상태를 10초 안에 다시 읽고 부르지 않는다. 컨테이너는 실행기가 멈춘다."""
        return _switch(key, body, request, user, False)

    @router.post("/api/bot-repositories/{key}/business/enable")
    def enable(key: str, body: SwitchBody, request: Request, user: ConsoleUser = dependency):
        return _switch(key, body, request, user, True)

    @router.post("/api/bot-repositories/{key}/business/tybot")
    def bind(key: str, body: BindBody, request: Request, user: ConsoleUser = dependency):
        """승인된 업무 코드를 TYBot 평소 답변 입구에 연결한다. Slack 앱을 따로 만들지 않는다."""
        if not user.is_admin:
            raise HTTPException(403, "관리자만 TYBot 에 연결할 수 있습니다.")
        check_write_request(request)
        owned(key, user)
        if not all(user.may_see(w) for w in body.workspaces):
            raise HTTPException(403, "관리 권한이 있는 워크스페이스만 고를 수 있습니다.")
        try:
            saved = business_store.bind_tybot(key, workspaces=body.workspaces, actor=user.email,
                                              scope=user.may_see)
        except business_store.ScopeRefused:
            raise HTTPException(403, SCOPE_REFUSED) from None
        except BotProfileError as exc:
            raise HTTPException(422, exc.code) from None
        audit_event(actor=user.email, category="environment", action="bot_business_bind_tybot",
                    target_type="bot_profile", target_id=key, outcome="succeeded",
                    metadata={"reason": body.reason, "workspaces": list(saved["workspaces"])})
        return {"key": key, "workspaces": list(saved["workspaces"]), "enabled": True}

    @router.post("/api/bot-repositories/{key}/business/tybot/unbind")
    def unbind(key: str, body: SwitchBody, request: Request, user: ConsoleUser = dependency):
        if not user.is_admin:
            raise HTTPException(403, "관리자만 TYBot 연결을 끊을 수 있습니다.")
        check_write_request(request)
        owned(key, user)
        try:
            business_store.unbind_tybot(key, actor=user.email, scope=user.may_see)
        except business_store.ScopeRefused:
            raise HTTPException(403, SCOPE_REFUSED) from None
        audit_event(actor=user.email, category="environment", action="bot_business_unbind_tybot",
                    target_type="bot_profile", target_id=key, outcome="succeeded",
                    metadata={"reason": body.reason})
        return {"key": key, "enabled": False}

    @router.post("/api/bot-repositories/{key}/deploy-key")
    def deploy_key(key: str, request: Request, user: ConsoleUser = dependency):
        developer(user)
        check_write_request(request)
        registration = owned(key, user)
        if not registration["repository_private"]:
            raise HTTPException(422, "비공개 저장소만 읽기 열쇠를 사용합니다.")
        from .bot_versions import _generate_keypair

        with store._Conn(None) as conn, conn.transaction():
            row = conn.execute(
                "SELECT deploy_public_key FROM bot_profile_repository WHERE bot_key=%s FOR UPDATE",
                (key,),
            ).fetchone()
            public = row["deploy_public_key"]
            if not public:
                public, _fingerprint, private = _generate_keypair(f"tybot-profile-{key}")
                conn.execute(
                    "UPDATE bot_profile_repository SET deploy_key_ciphertext=%s,"
                    " deploy_public_key=%s WHERE bot_key=%s",
                    (_fernet().encrypt(private), public, key),
                )
        audit_event(actor=user.email, category="environment", action="bot_repository_key",
                    target_type="bot_profile", target_id=key, outcome="succeeded", metadata={})
        return {"publicKey": public}

    return router

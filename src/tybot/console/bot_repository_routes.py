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
from ..bot_profile import KEY_RE, BotProfileError
from .auth import ConsoleUser
from .bot_admin import BotAdminRefused, _normalize_repository
from .bot_executor import ExecutorError, clone_tag
from .workspace_store import WorkspaceStoreError, _fernet

log = logging.getLogger(__name__)
FETCH_SLOTS = threading.BoundedSemaphore(4)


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
            revision = store.save_draft(
                raw, key=key, actor=user.email, reason=body.reason,
                expected_latest=body.expectedRevision, repository_import=True,
            )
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
        return {"key": key, "revision": revision, "source": raw["source"],
                "checks": ["manifest", "prompt", "cases-format", "runtime-fit"],
                "state": "awaiting_admin"}

    @router.get("/api/bot-repositories/{key}")
    def detail(key: str, user: ConsoleUser = dependency):
        developer(user)
        registration = owned(key, user)
        revisions = store.revisions(key)
        state = store.state().get(key) or {}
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
        }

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

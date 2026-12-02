"""콘솔 API — 봇 관리 (`/api/bots` · `/api/workspaces/{ws}/bot-connections` · `bot-routes`).

설계: `docs/design/workspace-service-console-redesign.md` §7 (2026-09-28)
판단: `bot_admin` · 저장소: `bot_repo`

## 왜 `app.py` 가 아니라 여기 있나

`license_routes` 가 남긴 선례를 따른다. `app.py` 는 3000줄이 넘고, 새 기능을 거기
쌓으면 충돌 지점이 한 파일에 몰린다. 로그인·권한·CSRF·감사 기록은 `app.py` 의
것을 그대로 빌려 쓴다 — 여기서 새로 만들면 규칙이 두 벌이 되고, 한쪽만 고치는 날
이 화면만 느슨해진다.

## 이 API 가 하지 않는 것

- **평문 토큰을 돌려주지 않는다.** 나가는 것은 mask 뿐이다(§7.5)
- **연결을 저장했다고 수집을 켜지 않는다.** 채널 `active` 와 writer 인수는
  `archiving_admin` 과 release gate 가 계속 소유한다(§9)
- **옛 endpoint 를 지우지 않는다.** `/api/workspaces/{key}/archiving/services/*` 는
  `ArchivingPanel` 이 아직 부른다. 호출부가 사라진 뒤에 지운다(§7.4)

## 오류 코드

| 무엇 | 코드 |
|---|---|
| 토큰 형식·모르는 봇·전문 봇이 아닌 내부 route·나쁜 health 로 active | `422` |
| 다른 Team ID · 같은 Bot User ID | `409` |
| Slack 일시 장애 | `503` (저장 여부를 문구에 적는다) |
"""
from __future__ import annotations

import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from ..managed_env import request_restart
from . import bot_admin
from .app import (
    _audit_event,
    _check_write_request,
    _require_admin,
    _require_developer,
    current_user,
)
from .auth import ConsoleUser
from .workspace_store import WorkspaceStoreError

logger = logging.getLogger("tybot.console.api")
router = APIRouter()
User = Annotated[ConsoleUser, Depends(current_user)]

#: 409 로 내보낼 신원 충돌 문구. 나머지 거절은 422 다(§7.5).
CONFLICT_MARKERS = ("다른 워크스페이스", "봇 사용자")


def _actor(user: ConsoleUser, reason: str) -> bot_admin.Actor:
    try:
        return bot_admin.Actor(user.email, reason)
    except bot_admin.BotAdminRefused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _refused(exc: Exception) -> HTTPException:
    """거절을 HTTP 로. **예외 문구에 비밀값이 없다**(`bot_admin` 이 mask 만 든다)."""
    if isinstance(exc, bot_admin.IdentityConflict):
        return HTTPException(status_code=409, detail=str(exc))
    return HTTPException(status_code=422, detail=str(exc))


class SlackConnectionBody(BaseModel):
    botToken: str = ""
    appToken: str = ""
    note: str = ""
    reason: str = Field(min_length=1)


class ConnectionStateBody(BaseModel):
    state: Literal["disabled", "retired"]
    reason: str = Field(min_length=1)


class ManifestAttestationBody(BaseModel):
    manifestId: str = Field(min_length=1, max_length=120)
    sha256: str = Field(min_length=64, max_length=64, pattern=r"^[0-9a-f]{64}$")
    reason: str = Field(min_length=1)


class RegistrationBody(BaseModel):
    key: str = Field(min_length=2, max_length=32)
    displayName: str = Field(min_length=1, max_length=60)
    runtimeKind: Literal["master_dependent", "independent"]
    developerEmail: str = Field(min_length=3, max_length=200)
    repositoryUrl: str = Field(min_length=1, max_length=300)
    repositoryPrivate: bool = False
    targetWorkspaces: list[str] = Field(min_length=1, max_length=50)
    ownerTeam: str = Field(default="", max_length=60)
    description: str = Field(default="", max_length=500)
    reason: str = Field(min_length=1)


class RouteBody(BaseModel):
    mode: Literal["disabled", "shadow", "active"]
    fallbackBotKey: str = "master"
    reason: str = Field(min_length=1)


# ---------------------------------------------------------------------------
# 읽기
# ---------------------------------------------------------------------------

@router.get("/api/bots")
def get_bots(user: User) -> dict:
    """봇 목록. **Hermes 는 한 번만 나온다** — 연결을 배열로 든다."""
    _require_admin(user)
    try:
        return bot_admin.bots()
    except WorkspaceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _active_developers() -> list[dict]:
    """담당 개발자로 고를 수 있는 사람 — **활성 콘솔 사용자**.

    게스트도 넣는다. 역할은 봇 담당과 별개이고, 개발자 역할을 주는 일은
    콘솔 사용자 관리의 몫이다.
    """
    from .account_store import AccountStoreError, list_users

    try:
        rows = list_users()
    except AccountStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return [
        {"email": str(row["email"]).lower(), "name": row.get("name") or "",
         "role": row.get("role") or ""}
        for row in rows if row.get("active")
    ]


@router.get("/api/bot-developers")
def get_bot_developers(user: User) -> dict:
    """봇 추가 화면의 담당 개발자 목록. 이메일·이름·역할만 나간다."""
    _require_developer(user)
    rows = _active_developers()
    if not user.is_admin:
        rows = [row for row in rows if row["email"] == user.email.lower()]
    return {"developers": rows}


@router.get("/api/bot-registration-workspaces")
def get_bot_registration_workspaces(user: User) -> dict:
    """봇 추가에서 고를 수 있는 최소 워크스페이스 목록.

    관리자용 `/api/workspaces` 는 토큰 mask·비용 설정까지 담으므로 개발자에게 재사용하지
    않는다. 개발자는 자기 콘솔 계정에 배정된 key·label만 본다.
    """
    from . import workspace_store

    _require_developer(user)
    try:
        rows = workspace_store.list_workspaces()
    except WorkspaceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {
        "workspaces": [
            {"key": str(row["key"]), "label": str(row.get("label") or row["key"])}
            for row in rows
            if user.is_admin or user.may_see(str(row["key"]))
        ]
    }


@router.post("/api/bots")
def post_bot(body: RegistrationBody, request: Request, user: User) -> dict:
    """새 봇을 **등록만** 한다. 연결·배포는 켜지 않는다.

    Slack 연결은 워크스페이스 연결 탭의 신원 검사를, Master 호출은 배정·런타임
    승인을 따로 거친다.
    """
    _require_developer(user)
    _check_write_request(request)
    if not user.is_admin:
        if body.developerEmail.strip().lower() != user.email.lower():
            raise HTTPException(status_code=403, detail="개발자는 자신을 담당자로만 등록할 수 있습니다.")
        outside = sorted({key for key in body.targetWorkspaces if not user.may_see(key)})
        if outside:
            raise HTTPException(
                status_code=403,
                detail="담당 워크스페이스 밖에는 봇을 등록할 수 없습니다.",
            )
    actor = _actor(user, body.reason)
    known = (
        {row["email"] for row in _active_developers()}
        if user.is_admin else {user.email.lower()}
    )
    try:
        detail = bot_admin.register_bot(
            bot_admin.Registration(
                key=body.key, display_name=body.displayName,
                runtime_kind=body.runtimeKind, developer_email=body.developerEmail,
                repository_url=body.repositoryUrl,
                repository_private=body.repositoryPrivate,
                target_workspaces=tuple(body.targetWorkspaces),
                owner_team=body.ownerTeam, description=body.description,
            ),
            actor=actor, known_developers=known,
        )
    except bot_admin.BotAdminRefused as exc:
        status = 409 if "이미 있는 봇 키" in str(exc) else 422
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    except WorkspaceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    _audit_event(
        actor=user.email, category="workspace", action="bot_registration",
        target_type="bot_catalog", target_id=detail["key"], workspace="",
        outcome="succeeded",
        metadata={"reason": body.reason, "runtimeKind": body.runtimeKind},
    )
    return detail


# ---------------------------------------------------------------------------
# 2단계 — 버전 제출 · 읽기 열쇠 (관리자 또는 그 봇의 담당 개발자)
# ---------------------------------------------------------------------------

class VersionBody(BaseModel):
    releaseRef: str = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=1)


class ReasonBody(BaseModel):
    reason: str = Field(min_length=1)


def _viewer(user: ConsoleUser):
    from . import bot_versions

    _require_developer(user)
    return bot_versions.Viewer(email=user.email, is_admin=user.is_admin)


def _version_call(fn):
    """버전 API 의 거절을 HTTP 로. 권한은 403, 판단 거절은 422, 저장소는 503."""
    from . import specialist_runtime_store

    try:
        return fn()
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except bot_admin.BotAdminRefused as exc:
        status = 404 if "등록한 봇이 아닙니다" in str(exc) else 422
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    except (WorkspaceStoreError, specialist_runtime_store.RuntimeStoreError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/api/my-bots")
def get_my_bots(user: User) -> dict:
    """내가 담당 개발자인 봇. 개발자는 봇 목록(관리자 전용) 대신 이것을 본다."""
    from . import bot_versions

    viewer = _viewer(user)
    return {"bots": _version_call(lambda: bot_versions.my_bots(viewer, bot_versions.default_repo()))}


@router.get("/api/bots/{bot_key}/versions")
def get_bot_versions(bot_key: str, user: User) -> dict:
    from . import bot_versions

    viewer = _viewer(user)
    key = bot_key.strip().lower()
    return _version_call(
        lambda: bot_versions.versions(key, viewer=viewer, repo=bot_versions.default_repo())
    )


@router.post("/api/bots/{bot_key}/versions")
def post_bot_version(bot_key: str, body: VersionBody, request: Request, user: User) -> dict:
    """태그 하나를 제출한다. **가져오지도 빌드하지도 않는다**(3단계)."""
    from . import bot_versions

    viewer = _viewer(user)
    _check_write_request(request)
    key = bot_key.strip().lower()
    actor = _actor(user, body.reason)
    result = _version_call(lambda: bot_versions.submit_version(
        key, body.releaseRef.strip(), viewer=viewer, actor=actor,
        repo=bot_versions.default_repo(),
    ))
    _audit_event(
        actor=user.email, category="specialist-runtime", action="bot_version_submit",
        target_type="specialist-source", target_id=str(result["sourceId"]), workspace="",
        outcome="requested", metadata={"bot": key, "releaseRef": result["releaseRef"]},
    )
    return result


@router.post("/api/bots/{bot_key}/builds/{build_id}/deploy")
def post_bot_deploy_request(
    bot_key: str, build_id: int, body: ReasonBody, request: Request, user: User,
) -> dict:
    """빌드를 시험 실행 대기로 올린다(담당자·관리자). **켜지 않는다** — 승인이 따로다."""
    from . import bot_versions

    viewer = _viewer(user)
    _check_write_request(request)
    key = bot_key.strip().lower()
    actor = _actor(user, body.reason)
    result = _version_call(lambda: bot_versions.request_deploy(
        key, build_id, viewer=viewer, actor=actor, repo=bot_versions.default_repo(),
    ))
    _audit_event(
        actor=user.email, category="specialist-runtime", action="bot_deploy_request",
        target_type="specialist-deployment", target_id=str(result["deploymentId"]),
        workspace="", outcome="requested", metadata={"bot": key, "buildId": build_id},
    )
    return result


@router.post("/api/bots/{bot_key}/deployments/{deployment_id}/approve")
def post_bot_deploy_approve(
    bot_key: str, deployment_id: int, body: ReasonBody, request: Request, user: User,
) -> dict:
    """시험 실행을 통과한 배포를 운영으로. **관리자 · 요청자와 다른 사람.**"""
    from . import bot_versions

    viewer = _viewer(user)
    _check_write_request(request)
    key = bot_key.strip().lower()
    actor = _actor(user, body.reason)
    result = _version_call(lambda: bot_versions.approve_deploy(
        key, deployment_id, viewer=viewer, actor=actor, repo=bot_versions.default_repo(),
    ))
    _audit_event(
        actor=user.email, category="specialist-runtime", action="bot_deploy_approve",
        target_type="specialist-deployment", target_id=str(deployment_id),
        workspace="", outcome="succeeded", metadata={"bot": key},
    )
    return result


@router.post("/api/bots/{bot_key}/stop")
def post_bot_stop(bot_key: str, body: ReasonBody, request: Request, user: User) -> dict:
    """운영 중인 배포를 내린다(담당자·관리자). 실행기가 다음 차례에 컨테이너를 멈춘다."""
    from . import bot_versions

    viewer = _viewer(user)
    _check_write_request(request)
    key = bot_key.strip().lower()
    actor = _actor(user, body.reason)
    result = _version_call(lambda: bot_versions.stop(
        key, viewer=viewer, actor=actor, repo=bot_versions.default_repo(),
    ))
    _audit_event(
        actor=user.email, category="specialist-runtime", action="bot_stop",
        target_type="specialist", target_id=key, workspace="", outcome="succeeded",
        metadata={"reason": body.reason},
    )
    return result


@router.get("/api/bot-template.zip")
def get_bot_template(user: User, key: str = "") -> Response:
    """봇 기본 뼈대 ZIP. `key` 를 주면 그 봇의 키·이름으로 채운다(관리자·담당 개발자)."""
    from . import bot_template, bot_versions

    viewer = _viewer(user)
    bot = None
    wanted = key.strip().lower()
    if wanted:
        repo = bot_versions.default_repo()

        def lookup() -> dict:
            registration = bot_versions._registration(repo, wanted)
            bot_versions.require_owner(viewer, registration)
            description = str(registration.get("description") or "").strip()
            name = str(registration.get("display_name") or wanted)
            return {
                "key": wanted,
                "name": name,
                "domain": description or name,
                "runtime_kind": str(registration.get("runtime_kind") or "master_dependent"),
            }

        bot = _version_call(lookup)
    try:
        filename, data = bot_template.build_zip(bot)
    except bot_template.TemplateMissing as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return Response(
        content=data,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


class MasterLinkBody(BaseModel):
    workspaces: list[str] = Field(default_factory=list, max_length=50)
    reason: str = Field(min_length=1)


@router.post("/api/bots/{bot_key}/master-link")
def post_bot_master_link(bot_key: str, body: MasterLinkBody, request: Request, user: User) -> dict:
    """Master 가 이 봇을 부를 워크스페이스(관리자). 빈 목록이면 끈다."""
    from . import bot_versions

    viewer = _viewer(user)
    _check_write_request(request)
    key = bot_key.strip().lower()
    actor = _actor(user, body.reason)
    result = _version_call(lambda: bot_versions.set_master_link(
        key, body.workspaces, viewer=viewer, actor=actor, repo=bot_versions.default_repo(),
    ))
    _audit_event(
        actor=user.email, category="specialist-runtime", action="bot_master_link",
        target_type="specialist", target_id=key, workspace="", outcome="succeeded",
        metadata={"workspaces": result["workspaces"], "reason": body.reason},
    )
    return result


@router.post("/api/bots/{bot_key}/deploy-key")
def post_bot_deploy_key(bot_key: str, body: ReasonBody, request: Request, user: User) -> dict:
    """비공개 저장소 읽기 열쇠를 만들거나 바꾼다. **공개 키만 돌려준다.**"""
    from . import bot_versions

    viewer = _viewer(user)
    _check_write_request(request)
    key = bot_key.strip().lower()
    actor = _actor(user, body.reason)
    result = _version_call(lambda: bot_versions.issue_deploy_key(
        key, viewer=viewer, actor=actor, repo=bot_versions.default_repo(),
    ))
    _audit_event(
        actor=user.email, category="specialist-runtime", action="bot_deploy_key",
        target_type="bot_repository_key", target_id=key, workspace="",
        outcome="succeeded",
        metadata={"fingerprint": result["deployKey"]["fingerprint"],
                  "replaced": result["replacedFingerprint"]},
    )
    return result


@router.get("/api/bots/{bot_key}")
def get_bot(bot_key: str, user: User) -> dict:
    _require_admin(user)
    try:
        return bot_admin.bot_detail(bot_key.strip().lower())
    except bot_admin.BotAdminRefused as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except WorkspaceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/api/workspaces/{workspace}/bot-connections")
def get_workspace_connections(workspace: str, user: User) -> dict:
    """한 워크스페이스의 Slack 직접 연결과 Master 내부 호출을 **함께** 준다."""
    _require_admin(user)
    try:
        return bot_admin.workspace_connections(workspace.strip().lower())
    except WorkspaceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/api/workspaces/{workspace}/bot-routes")
def get_workspace_routes(workspace: str, user: User) -> dict:
    _require_admin(user)
    try:
        return bot_admin.workspace_routes(workspace.strip().lower())
    except WorkspaceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/api/bot-audit")
def get_bot_audit(user: User, workspace: str = "", limit: int = 100) -> dict:
    """연결·라우트 변경 이력. 옛 서비스 표 기록도 같은 줄기로 보인다."""
    _require_admin(user)
    try:
        return bot_admin.audit(workspace.strip().lower(), limit)
    except WorkspaceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/api/bot-migration-check")
def get_migration_check(user: User, workspace: str = "") -> dict:
    """옛 표와 새 표가 같은 말을 하나. **읽기만 한다**(§5.5).

    이관을 「했다」 로 믿고 넘어가면 한 워크스페이스만 안 옮겨진 채 남는다. 그건
    오류가 아니라 **그 워크스페이스에서만 봇이 안 뜨는** 상태로 나타난다.
    """
    _require_admin(user)
    try:
        return bot_admin.legacy_diff(workspace.strip().lower())
    except WorkspaceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# 쓰기 — Slack 연결
# ---------------------------------------------------------------------------

@router.put("/api/workspaces/{workspace}/bot-connections/{bot_key}/slack")
def put_slack_connection(
    workspace: str, bot_key: str, body: SlackConnectionBody, request: Request, user: User,
) -> dict:
    """토큰 쌍을 저장하고 같은 요청에서 Slack 연결을 확인한다.

    응답에는 mask 만 있다. 연결 확인은 별도 사용자 절차가 아니라 등록의 일부지만,
    collector 시작은 여전히 별도 동작이다.
    """
    _require_admin(user)
    _check_write_request(request)
    key, bot = workspace.strip().lower(), bot_key.strip().lower()
    actor = _actor(user, body.reason)
    try:
        bot_admin.save_slack_connection(
            key, bot,
            actor=actor,
            bot_token=body.botToken.strip(),
            app_token=body.appToken.strip(),
            note=body.note.strip(),
        )
    except bot_admin.BotAdminRefused as exc:
        raise _refused(exc) from exc
    except WorkspaceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    _audit_event(
        actor=user.email, category="workspace", action="bot_connection_token",
        target_type="bot_connection", target_id=f"{bot}/slack_socket",
        workspace=key, outcome="succeeded", metadata={"reason": body.reason},
    )
    from . import bot_identity

    try:
        problem = bot_identity.verify_connection(key, bot, actor=actor)
    except bot_identity.SlackUnavailable as exc:
        # 저장은 그대로다. 「저장이 안 됐나」 를 사람이 다시 묻지 않게 적는다.
        raise HTTPException(
            status_code=503,
            detail=f"{exc} 토큰은 저장됐지만 연결은 활성화하지 않았습니다. 다시 등록하세요.",
        ) from exc
    except bot_admin.BotAdminRefused as exc:
        raise _refused(exc) from exc
    except WorkspaceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    if problem:
        _audit_event(
            actor=user.email, category="workspace", action="bot_connection_identity",
            target_type="bot_connection", target_id=f"{bot}/slack_socket",
            workspace=key, outcome="refused", metadata={"reason": body.reason},
        )
        status = 409 if any(mark in problem for mark in CONFLICT_MARKERS) else 422
        raise HTTPException(
            status_code=status,
            detail=f"토큰은 저장됐지만 Slack 연결 확인에 실패했습니다: {problem}",
        )
    _audit_event(
        actor=user.email, category="workspace", action="bot_connection_identity",
        target_type="bot_connection", target_id=f"{bot}/slack_socket",
        workspace=key, outcome="succeeded", metadata={"reason": body.reason},
    )
    if bot == "vipbot":
        try:
            request_restart(user.email, [f"BOT_CONNECTION:{key}:vipbot"])
        except OSError as exc:
            logger.exception("VIPBot 연결 저장 후 재시작 요청 실패")
            raise HTTPException(
                status_code=503,
                detail=(
                    "VIPBot 연결은 활성화됐지만 봇 재시작을 요청하지 못했습니다. "
                    "TYBot 서비스를 한 번 재시작하세요."
                ),
            ) from exc
    return bot_admin.workspace_connections(key)


@router.post("/api/workspaces/{workspace}/bot-connections/{bot_key}/slack/state")
def set_slack_connection_state(
    workspace: str, bot_key: str, body: ConnectionStateBody, request: Request, user: User,
) -> dict:
    """연결을 끄거나 그만 쓴다. **런타임은 안 건드린다.**

    PF 직접 연결을 중지해도 Hermes 런타임과 Master 내부 호출은 그대로 돈다(§0).
    """
    _require_admin(user)
    _check_write_request(request)
    key, bot = workspace.strip().lower(), bot_key.strip().lower()
    try:
        bot_admin.set_connection_state(
            key, bot, body.state, actor=_actor(user, body.reason),
        )
    except bot_admin.BotAdminRefused as exc:
        raise _refused(exc) from exc
    except WorkspaceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    _audit_event(
        actor=user.email, category="workspace", action="bot_connection_state",
        target_type="bot_connection", target_id=f"{bot}/slack_socket",
        workspace=key, outcome="succeeded",
        metadata={"reason": body.reason, "state": body.state},
    )
    if bot == "vipbot":
        try:
            request_restart(user.email, [f"BOT_CONNECTION:{key}:vipbot"])
        except OSError as exc:
            logger.exception("VIPBot 연결 상태 저장 후 재시작 요청 실패")
            raise HTTPException(
                status_code=503,
                detail=(
                    "VIPBot 연결 상태는 저장됐지만 봇 재시작을 요청하지 못했습니다. "
                    "TYBot 서비스를 한 번 재시작하세요."
                ),
            ) from exc
    return bot_admin.workspace_connections(key)


@router.put("/api/workspaces/{workspace}/bot-connections/{bot_key}/slack/manifest-attestation")
def put_manifest_attestation(
    workspace: str, bot_key: str, body: ManifestAttestationBody,
    request: Request, user: User,
) -> dict:
    """관리자가 **정본 hash 와 Slack 설정을 대조했다**고 적는다(§6.2).

    `auth.test` 성공만으로 Manifest 가 일치한다고 표시하지 않는다. 신원은 「이 토큰이
    누구인가」 이고 Manifest 는 「그 앱이 무슨 권한을 갖고 있나」 다 — 다른 질문이다.
    """
    _require_admin(user)
    _check_write_request(request)
    key, bot = workspace.strip().lower(), bot_key.strip().lower()
    from . import bot_manifest

    try:
        bot_manifest.attest(
            key, bot, manifest_id=body.manifestId, sha256=body.sha256,
            actor=_actor(user, body.reason),
        )
    except bot_admin.BotAdminRefused as exc:
        raise _refused(exc) from exc
    except WorkspaceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    _audit_event(
        actor=user.email, category="workspace", action="bot_manifest_attestation",
        target_type="bot_connection", target_id=f"{bot}/slack_socket",
        workspace=key, outcome="succeeded",
        metadata={"reason": body.reason, "manifestId": body.manifestId},
    )
    return bot_admin.workspace_connections(key)


@router.get("/api/bot-manifests/{manifest_id:path}")
def get_manifest_detail(manifest_id: str, user: User) -> dict:
    """정본 하나의 **내용과 hash.** 설치할 때 그대로 붙여 넣는 값이다.

    별도 탭을 찾아가야만 설치 파일을 볼 수 있으면, 사람은 화면 밖에서 파일을
    구해 온다 — 그 순간 무엇을 붙여 넣었는지 아무도 모른다.

    `manifest_id` 는 catalog 에 있는 값만 받는다. 경로를 받지 않으므로 탈출할
    자리가 없다. **보기는 대조가 아니다** — 대조 기록은 별도 동작이다(§4.2).
    """
    _require_admin(user)
    from . import bot_manifest

    try:
        return bot_manifest.detail(manifest_id.strip())
    except bot_admin.BotAdminRefused as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/api/bot-manifests")
def get_manifests(user: User) -> dict:
    """정본 Manifest 목록과 hash. **파일에서 직접 센다.**

    DB 에 적어 두면 파일이 바뀌어도 그 값이 남고, 그때 화면은 「대조했다」 를
    옛 hash 기준으로 보여 준다.
    """
    _require_admin(user)
    from . import bot_manifest

    return bot_manifest.catalog()


# ---------------------------------------------------------------------------
# 쓰기 — Master 내부 호출 라우트
# ---------------------------------------------------------------------------

@router.put("/api/workspaces/{workspace}/bot-routes/{bot_key}")
def put_route(
    workspace: str, bot_key: str, body: RouteBody, request: Request, user: User,
) -> dict:
    """내부 호출을 끄거나, 그림자로 돌리거나, 실제로 쓴다.

    `active` 는 런타임이 건강할 때만. `shadow` 는 사용자에게 결과를 전달하지
    않으므로 막지 않는다(§7.3).
    """
    _require_admin(user)
    _check_write_request(request)
    key, bot = workspace.strip().lower(), bot_key.strip().lower()
    try:
        bot_admin.set_route(
            key, bot, body.mode,
            actor=_actor(user, body.reason),
            fallback_bot_key=body.fallbackBotKey.strip().lower() or "master",
        )
    except bot_admin.BotAdminRefused as exc:
        raise _refused(exc) from exc
    except WorkspaceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    _audit_event(
        actor=user.email, category="workspace", action="bot_route_mode",
        target_type="specialist_route", target_id=bot, workspace=key,
        outcome="succeeded", metadata={"reason": body.reason, "mode": body.mode},
    )
    return bot_admin.workspace_routes(key)

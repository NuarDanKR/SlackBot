"""관리 콘솔 API.

실행:
    uvicorn tybot.console.app:app --host 127.0.0.1 --port 8787

## 보안 전제
- 기본 바인딩은 루프백이다. 외부 노출 경로와 접근 통제는 아직 결정되지 않았다.
- 그래도 사용자 식별은 한다 — 누가 승인했고 누가 원문을 열었는지 남겨야 하기 때문이다(`auth.py`).
- 응답에 담지 않는 것: 사용자 질문·답변 본문, 시크릿 원문.
- 아카이브 원문 본문은 **관리자에게만**, 그리고 **열람 기록을 남기며** 내려보낸다.

환경설정 쓰기는 admin 전용 허용 목록만 제공한다. 원문·시크릿·임의 파일 편집 경로는 없다.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .. import answer_issues, answer_status, deploy_request, heartbeat
from ..archive.store import ArchiveStore
from ..feedback import FeedbackLog
from ..managed_env import request_restart
from . import (
    account_store,
    answer_records,
    archiving_admin,
    audit_store,
    channel_admin,
    collection_jobs,
    deploy_approval_store,
    env_settings,
    health,
    image_description_admin,
    llm_secret_store,
    password_issue,
    reader,
    review_jobs,
    rule_test,
    service_logs,
    specialist_git,
    specialist_runtime_store,
    specialist_source,
    specialist_store,
    specialist_zip,
    summary_review_store,
    supervisor_admin,
    timer_manager,
    workspace_service_identity,
    workspace_service_store,
    workspace_store,
)
from .auth import (
    ROLES,
    SESSION_COOKIE,
    SESSION_HOURS,
    AuthConfigurationError,
    Authenticator,
    AuthError,
    ConsoleUser,
)

logger = logging.getLogger("tybot.console.api")
KST = timezone(timedelta(hours=9))


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    """뜨기 전에 계정 저장소를 확인한다.

    DB 계정이 없거나 DB 가 끊겼으면 **시작하지 않는다.** 그대로 뜨면 로그인 화면은
    나오는데 아무도 못 들어가는 상태가 되고, 원인은 요청이 올 때까지 드러나지 않는다.

    `@app.on_event("startup")` 대신 이걸 쓴다 — 그쪽은 FastAPI 가 폐기 예고한
    방식이라 배포할 때마다 경고가 찍힌다. 로그가 지저분하면 사람이 로그를 안 본다.
    """
    authenticator()
    yield


app = FastAPI(
    title="TYBot 관리 콘솔 API",
    version="0.1.0",
    # 개발·운영 점검용 문서 페이지. 외부 노출 경로를 정할 때 접근 제한도 함께 검토한다.
    docs_url="/api/docs",
    openapi_url="/api/openapi.json",
    lifespan=lifespan,
)

_auth: Authenticator | None = None
_store: ArchiveStore | None = None


def authenticator() -> Authenticator:
    """설정을 프로세스 수명 동안 한 번만 읽는다. 테스트는 이 의존성을 갈아끼운다."""
    global _auth
    if _auth is None:
        _auth = Authenticator()
    return _auth


def store() -> ArchiveStore:
    global _store
    if _store is None:
        _store = ArchiveStore(reader.archive_dir())
    return _store


def reset_state() -> None:
    """테스트에서 환경변수를 바꾼 뒤 캐시를 비운다."""
    global _auth, _store
    _auth = None
    _store = None


def current_user(
    # Depends 로 받아야 테스트에서 `dependency_overrides` 로 갈아끼울 수 있다.
    # 함수 안에서 authenticator() 를 직접 부르면 오버라이드가 무시된다.
    auth: Annotated[Authenticator, Depends(authenticator)],
    tybot_console: Annotated[str | None, Cookie()] = None,
    x_forwarded_email: Annotated[str | None, Header()] = None,
) -> ConsoleUser:
    try:
        return auth.identify(session=tybot_console, forwarded_email=x_forwarded_email)
    except AuthError as e:
        raise HTTPException(status_code=401, detail=str(e)) from e


class LoginBody(BaseModel):
    email: str
    password: str


class EnvSettingsBody(BaseModel):
    realtimeIngest: bool
    autojoinChannels: bool
    replyInThread: bool
    includeRetiredChannels: bool | None = None
    defaultModel: str | None = None
    toolBudgetSeconds: int | None = None


class ConsoleAccountBody(BaseModel):
    email: str
    name: str
    role: Literal["guest", "developer", "admin"]
    active: bool = True
    workspaces: list[str] = Field(default_factory=list)
    password: str | None = None


class TimerActionBody(BaseModel):
    unit: str
    action: Literal["enable", "disable", "run", "schedule"]
    preset: str | None = None


class WorkspaceBody(BaseModel):
    label: str
    role: Literal["root", "member"] = "member"
    state: Literal["enabled", "disabled"] = "enabled"
    limitUsd: float = Field(default=2, ge=0, le=10000)
    readable: list[str] = Field(default_factory=list)
    botToken: str | None = None
    appToken: str | None = None


class DeployRequestBody(BaseModel):
    workspace: str
    reason: str


class DeployDecisionBody(BaseModel):
    decision: Literal["approve", "reject"]
    note: str = ""


class SpecialistProposalBody(BaseModel):
    key: str
    name: str
    domain: str
    adapter: str
    state: Literal["draft", "enabled", "disabled"] = "draft"
    version: str = ""
    contractVersion: str = "v1"
    workspaces: list[str] = Field(default_factory=list)
    # 이 전문가가 쓸 모델. 비면 게이트웨이 기본값 —
    # 간단한 분야에 무거운 모델을 쓸 이유가 없다.
    model: str = Field(default="", max_length=64)
    # 라우터가 읽는 설명. 질문마다 프롬프트에 실리므로 짧게 묶는다.
    routingHint: str = Field(default="", max_length=300)
    # 이 전문가를 부를 최소 신뢰도. 오답의 값이 분야마다 다르다.
    minConfidence: float = Field(default=0.6, ge=0.0, le=1.0)
    # 답변 규칙. 비면 저장소의 프롬프트 파일을 쓴다.
    rules: str = Field(default="", max_length=8000)
    repositoryUrl: str = Field(default="", max_length=300)
    releaseRef: str = Field(default="", max_length=100)
    sourceCommit: str = Field(default="", max_length=40)
    artifactHashes: dict[str, str] = Field(default_factory=dict)
    sourceType: Literal["manual", "git", "zip"] = "manual"
    sourceName: str = Field(default="", max_length=150)
    bundleSha256: str = Field(default="", max_length=64)
    uploadReceipt: str = Field(default="", max_length=200)
    ruleTestId: str = Field(default="", max_length=36)


class SpecialistImportBody(BaseModel):
    repositoryUrl: str = Field(min_length=1, max_length=300)
    release: str = Field(default="latest", min_length=1, max_length=100)


class ChannelOwnerBody(BaseModel):
    """채널 담당자 일괄 지정."""

    owner: str = Field(min_length=1, max_length=40)
    channels: list[str] = Field(min_length=1, max_length=500)  # "워크스페이스:채널ID"
    # 기존 담당자는 그 채널을 만든 실제 요청자일 수 있다. 덮으려면 명시해야 한다.
    overwrite: bool = False


class ChannelCollectionJobBody(BaseModel):
    """콘솔에서 시작하는 고정된 채널 수집 작업."""

    mode: Literal["files", "history"]
    channels: list[str] = Field(min_length=1, max_length=500)


class ChannelReviewJobBody(BaseModel):
    """콘솔에서 즉시 실행하는 요약 검토 DM. 채널은 여러 개 고를 수 있다."""

    channels: list[str] = Field(default_factory=list, max_length=20)
    # 옛 화면 호환. 새 화면은 `channels` 를 보낸다.
    channel: str = Field(default="", max_length=80)
    # 오늘 이미 보낸 검토자에게 다시 보낸다. 운영자가 명시적으로 켠 회차만이다.
    resend: bool = False
    # 이미 수집된 과거 원문으로 검토 후보를 소급 생성한다(B-58).
    backfill: bool = False
    since: str = Field(default="", max_length=10)
    rounds: int = Field(default=0, ge=0, le=50)
    resume: bool = False
    estimate: bool = False
    # LLM 을 부르지 않고 이미 만들어 둔 후보만 다시 보낸다(B-59).
    deliverOnly: bool = False
    # 아무에게도 보내지 않고 후보만 만든다(B-62). 검토자 없는 채널도 대상이다.
    generateOnly: bool = False

    def targets(self) -> list[str]:
        picked = [value for value in [*self.channels, self.channel] if value.strip()]
        return list(dict.fromkeys(picked))


class SpecialistDecisionBody(BaseModel):
    note: str = Field(default="", max_length=500)


class SpecialistRuleTestBody(BaseModel):
    workspace: str = Field(min_length=1, max_length=40)
    question: str = Field(min_length=1, max_length=2000)
    draftRules: str = Field(default="", max_length=8000)


def _audit_event(**kwargs) -> None:
    """Record an audit event without exposing operational writes to DB rollout races."""
    try:
        audit_store.record(**kwargs)
    except audit_store.AuditStoreError:
        logger.exception("통합 감사 기록 실패")


@app.post("/api/login")
def login(
    body: LoginBody,
    response: Response,
    auth: Annotated[Authenticator, Depends(authenticator)],
) -> dict:
    """회사 이메일·비밀번호로 로그인하고 세션 쿠키를 받는다.

    쿠키를 쓰는 이유: 화면이 토큰을 들고 있으면 localStorage 에 남고, 화면 스크립트가
    읽을 수 있는 값이 된다. HttpOnly 쿠키는 스크립트가 읽지 못한다.
    `SameSite=strict` 로 두어 다른 사이트에서 이 콘솔로 요청을 보낼 수 없게 한다.
    """
    # 아이디는 사번 또는 회사 이메일. 계정의 열쇠는 이메일이므로 먼저 이메일로 바꾼다.
    email = password_issue.login_email(body.email)
    # 임시 비밀번호 계정은 세션을 주지 않고 「먼저 바꾸라」 를 돌려준다(password_issue).
    # DB 를 못 보면 보통 로그인으로 간다 — 임시 계정은 인증 목록에 없으므로 열리지 않는다.
    try:
        password_issue.temp_login(email, body.password)
    except password_issue.PasswordError as e:
        code = str(e)
        if code == "bad_password":
            logger.warning("로그인 실패(임시 비밀번호) — 이메일 %r", body.email)
            raise HTTPException(
                status_code=401, detail="아이디 또는 비밀번호가 맞지 않습니다."
            ) from e
        if code != "database_unavailable":
            raise HTTPException(status_code=password_issue.CODES.get(code, 401), detail=code) from e
    except Exception:
        logger.exception("임시 비밀번호 상태 확인 실패 — 보통 로그인으로 진행")
    try:
        session = auth.login(email, body.password)
    except AuthError as e:
        logger.warning("로그인 실패 — 아이디 %r", body.email)
        raise HTTPException(status_code=401, detail=str(e)) from e

    response.set_cookie(
        SESSION_COOKIE,
        session,
        max_age=SESSION_HOURS * 3600,
        httponly=True,
        samesite="strict",
        # 기본 구성은 http 이므로 secure 를 강제하지 않는다.
        # HTTPS 를 붙이면 CONSOLE_COOKIE_SECURE=1 로 켠다.
        secure=os.getenv("CONSOLE_COOKIE_SECURE", "").strip().lower() in ("1", "true", "yes"),
        path="/",
    )
    user = auth.account_by_email(email)
    assert user is not None  # login() 이 성공했으면 반드시 있다
    logger.info("로그인 — %s", user.user.email)
    return _me(user.user)


@app.post("/api/logout")
def logout(response: Response) -> dict:
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


class PasswordChangeBody(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    currentPassword: str = Field(min_length=1, max_length=200)
    newPassword: str = Field(min_length=1, max_length=200)


@app.post("/api/password/change")
def change_password(
    body: PasswordChangeBody,
    request: Request,
    auth: Annotated[Authenticator, Depends(authenticator)],
) -> dict:
    """지금 비밀번호(임시 포함)로 새 비밀번호를 정한다. 로그인 전에도 부른다(첫 로그인).

    세션이 없어도 되는 대신 지금 비밀번호를 반드시 받는다. 임시 비밀번호는 틀린 횟수가
    쌓이고 5번이면 잠긴다.
    """
    _check_write_request(request)
    try:
        result = password_issue.change(
            password_issue.login_email(body.email), body.currentPassword, body.newPassword
        )
    except password_issue.PasswordError as e:
        code = str(e)
        if code == "bad_password":
            raise HTTPException(
                status_code=401, detail="아이디 또는 비밀번호가 맞지 않습니다."
            ) from e
        raise HTTPException(status_code=password_issue.CODES.get(code, 422), detail=code) from e
    try:
        auth.reload()
    except AuthConfigurationError:
        logger.exception("비밀번호 변경 후 계정 재조회 실패")
    _audit_event(
        actor=result["email"],
        category="console-user",
        action="password-change",
        target_type="console-user",
        target_id=result["email"],
        outcome="succeeded",
        metadata={},
    )
    return {"ok": True}


User = Annotated[ConsoleUser, Depends(current_user)]


def _visible(user: ConsoleUser, rows: list[dict], key: str = "workspace") -> list[dict]:
    """담당자는 자기 워크스페이스만 본다. 필터는 **응답을 만들기 전에** 건다."""
    if user.all_workspaces:
        return rows
    return [r for r in rows if user.may_see(str(r.get(key, "")))]


# ---------------------------------------------------------------------------
# 읽기 엔드포인트
# ---------------------------------------------------------------------------


def _me(user: ConsoleUser) -> dict:
    return {
        "name": user.display(),
        "email": user.email,
        "role": user.role,
        "workspaces": sorted(user.workspaces),
        "allWorkspaces": user.all_workspaces,
    }


@app.get("/api/me")
def me(user: User) -> dict:
    return _me(user)


@app.get("/api/status")
def status(user: User) -> dict:
    """Workspace collection and today's answer health."""
    rows = _workspace_runtime_status(user)
    return {"workspaces": rows}


@app.get("/api/usage")
def usage(
    user: User,
    start: date | None = None,
    end: date | None = None,
) -> dict:
    """API 사용량. 담당자에게는 자기 워크스페이스 몫만 보인다.

    범위를 여기서 걸러내지 않고 `reader` 에 넘긴다. 응답을 만든 뒤 목록만 걸러내면
    시간대별·모델별·기준선 같은 합계에 다른 워크스페이스 값이 남는다.
    """
    period_start, period_end = _report_period(start, end)
    return reader.usage_snapshot(
        None if user.all_workspaces else user.workspaces,
        start_date=period_start,
        end_date=period_end,
    )


@app.get("/api/capabilities")
def capabilities(user: User) -> dict:
    """Features are advertised only when their backend contract exists."""
    return {
        "specialists": user.may_manage_bot and specialist_store.is_ready(),
        "approvedSummaries": False,
        # 회차 스키마가 올라간 설치에서만 화면을 연다. 없는데 켜면 빈 표가 보이고
        # 사람은 「검토가 하나도 없다」 로 읽는다(B-50).
        "summaryReview": summary_review_store.is_ready(),
    }


def _scoped_health(user: ConsoleUser, *, include_text: bool = False) -> dict:
    return health.report(
        allowed=None if user.all_workspaces else user.workspaces,
        store=store(),
        include_text=include_text and user.is_admin,
    )


def _report_period(start: date | None, end: date | None) -> tuple[date, date]:
    today = reader._now().date()
    period_start = start or today
    period_end = end or today
    if period_start > period_end:
        raise HTTPException(status_code=422, detail="시작일은 종료일보다 늦을 수 없습니다.")
    if period_end > today:
        raise HTTPException(status_code=422, detail="미래 날짜는 조회할 수 없습니다.")
    if (period_end - period_start).days >= 366:
        raise HTTPException(status_code=422, detail="조회 기간은 최대 366일입니다.")
    return period_start, period_end


def _workspace_runtime_status(user: ConsoleUser) -> list[dict]:
    """Collection and today's answer health, scoped before aggregation."""
    workspaces = _visible(user, reader.workspace_status(store()), key="key")
    visible_keys = {str(row["key"]) for row in workspaces}
    today = reader._now().date().isoformat()
    by_workspace: dict[str, list[dict]] = {key: [] for key in visible_keys}
    for record in reader._read_qa_records(1):
        key = str(record.get("workspace") or "")
        if key in visible_keys and str(record.get("ts") or "")[:10] == today:
            by_workspace[key].append(record)

    enriched: list[dict] = []
    for workspace in workspaces:
        records = by_workspace[str(workspace["key"])]
        errors = sum(1 for row in records if answer_status.answer_failed(row))
        no_hits = sum(
            1
            for row in records
            if int(row.get("hits") or 0) == 0 and not answer_status.answer_failed(row)
        )
        slow = sum(1 for row in records if int(row.get("elapsed_ms") or 0) > health.SLOW_MS)
        if not records:
            answer_health = "unknown"
            error_health = "unknown"
        elif errors:
            answer_health = "bad"
            error_health = "bad"
        else:
            answer_health = "watch" if no_hits or slow else "ok"
            error_health = "ok"
        enriched.append(
            {
                **workspace,
                "answersToday": len(records),
                "answerErrorsToday": errors,
                "noHitAnswersToday": no_hits,
                "slowAnswersToday": slow,
                "lastAnsweredAt": max(
                    (str(row.get("ts") or "") for row in records),
                    default=None,
                ),
                "answerHealth": answer_health,
                "errorHealth": error_health,
            }
        )
    return enriched


@app.get("/api/dashboards/collection")
def collection_dashboard(user: User) -> dict:
    workspaces = _workspace_runtime_status(user)
    return {
        "documents": sum(int(row.get("docs") or 0) for row in workspaces),
        "rawLines": sum(int(row.get("rawLines") or 0) for row in workspaces),
        "stalled": [row for row in workspaces if row.get("health") == "stalled"],
        "brokenDocuments": sum(int(row.get("brokenDocs") or 0) for row in workspaces),
        "uninvitedChannels": sum(int(row.get("uninvitedChannels") or 0) for row in workspaces),
        "workspaces": workspaces,
        "summaryReview": summary_review_store.health(
            None if user.all_workspaces else list(user.workspaces)
        ),
    }


@app.get("/api/dashboards/answers")
def answers_dashboard(
    user: User,
    start: date | None = None,
    end: date | None = None,
) -> dict:
    period_start, period_end = _report_period(start, end)
    usage_data = reader.usage_snapshot(
        None if user.all_workspaces else user.workspaces,
        start_date=period_start,
        end_date=period_end,
    )
    report = _scoped_health(user)
    answers = usage_data["answerSummary"]
    feedback = report["sections"]["feedback"]
    specialist_calls: list[dict] = []
    with contextlib.suppress(specialist_store.SpecialistStoreError):
        specialist_calls = specialist_store.list_calls(
            allowed=None if user.all_workspaces else user.workspaces,
            limit=500,
        )
        specialist_calls = [
            row
            for row in specialist_calls
            if period_start.isoformat() <= str(row.get("at") or "")[:10] <= period_end.isoformat()
        ]
    return {
        "today": usage_data["asOf"][:10],
        "periodStart": usage_data["periodStart"],
        "periodEnd": usage_data["periodEnd"],
        "isToday": usage_data["isToday"],
        "calls": usage_data["calls"],
        "callsToday": usage_data["callsToday"],
        "spentUsd": usage_data["spentUsd"],
        "limitUsd": usage_data["limitUsd"],
        "answers": {key: value for key, value in answers.items() if key != "problems"},
        "feedback": {
            key: value
            for key, value in feedback.items()
            if key not in {"items", "contributors", "problems"}
        },
        "specialists": {
            "calls": len(specialist_calls),
            "success": sum(1 for row in specialist_calls if row.get("result") == "success"),
            "fallback": sum(1 for row in specialist_calls if row.get("result") == "fallback"),
        },
    }


@app.get("/api/dashboards/operations")
def operations_dashboard(user: User) -> dict:
    _require_developer(user)
    report = _scoped_health(user)
    specialist_errors = 0
    with contextlib.suppress(specialist_store.SpecialistStoreError):
        specialist_errors = sum(
            1
            for row in specialist_store.list_specialists()
            if row.get("health") == "error" or row.get("state") == "error"
        )
    timer_rows = []
    if user.is_admin:
        with contextlib.suppress(timer_manager.TimerManagerError):
            timer_rows = timer_manager.snapshot()
    deployment_state = deploy_request.console_status()
    return {
        "slack": report["sections"]["bot"],
        "commands": report["sections"]["commands"],
        "disabledTimers": sum(1 for row in timer_rows if not row.get("enabled")),
        "deployment": deployment_state,
        "specialistErrors": specialist_errors,
    }


@app.get("/api/answer-issues/export")
def export_answer_issues(
    user: User,
    days: Annotated[int, Query(ge=1, le=90)] = 7,
    workspace: Annotated[str, Query(max_length=40)] = "",
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
) -> Response:
    """문제 후보와 피드백을 Markdown 한 장으로 묶어 **브라우저로 내려보낸다.**

    ## 왜 이 버튼이 필요한가
    같은 보고서를 서버에서 만드는 CLI 가 이미 있다. 그런데 그 파일을 쓰려면 서버에
    들어가 FTP 로 꺼내 와야 했다 — 그 몇 걸음 때문에 **실제로는 아무도 안 꺼냈다.**
    문제를 모아 두고 아무도 읽지 않는 상태가 제일 나쁘다.

    ## 담기는 것
    **사내 질문·답변 원문과 피드백 원문이 들어간다.** 그래서
    - 관리자만 누를 수 있다. 화면에서 한 건씩 보는 것과 달리 이건 **통째로** 나간다
    - 범위가 좁혀진 관리자는 자기 워크스페이스 기록만 받는다. 범위는 보고서를
      만들기 전에(행을 고르는 자리에서) 건다 — 만든 뒤 목록만 걸러내면 분포 표와
      합계에 남의 워크스페이스가 그대로 남는다
    - 누가 언제 무엇을 받았는지 감사 기록에 남는다. 되돌릴 수 없는 반출이다
    """
    _require_admin(user)
    scope = workspace.strip().lower()
    if scope and not user.may_see(scope):
        raise HTTPException(status_code=403, detail="이 워크스페이스를 볼 권한이 없습니다.")
    allowed = None if user.all_workspaces else set(user.workspaces)

    generated_at = datetime.now(answer_issues.KST)
    try:
        report = answer_issues.build_report(
            reader.qa_log_dir(),
            days=days,
            workspace=scope,
            limit=limit,
            now=generated_at,
            allowed=allowed,
        )
    except (OSError, ValueError) as e:
        logger.exception("답변 문제 패킷 생성 실패")
        raise HTTPException(status_code=503, detail=f"문제 패킷을 만들지 못했습니다: {e}") from e

    name = answer_issues.report_filename(generated_at=generated_at, workspace=scope)
    _audit_event(
        actor=user.email,
        category="answer",
        action="export-issue-packet",
        target_type="qa-log",
        target_id=name,
        workspace=scope,
        outcome="succeeded",
        metadata={"days": days, "limit": limit, "bytes": len(report.encode("utf-8"))},
    )
    logger.warning(
        "답변 문제 패킷 반출 actor=%s days=%s workspace=%s bytes=%d",
        user.email,
        days,
        scope or "전체",
        len(report.encode("utf-8")),
    )
    return Response(
        content=report.encode("utf-8"),
        media_type="text/markdown; charset=utf-8",
        headers={
            # 파일명에 ASCII 만 쓴다 — 한글이 들어가면 브라우저마다 깨진다.
            "Content-Disposition": f'attachment; filename="{name}"',
            "Cache-Control": "no-store, private",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/dashboards/console")
def console_dashboard(user: User) -> dict:
    _require_admin(user)
    try:
        users = account_store.list_users()
    except account_store.AccountStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    try:
        requests = specialist_store.list_requests()
    except specialist_store.SpecialistStoreError:
        requests = []
    events = audit_store.list_events(qa_log_dir=reader.qa_log_dir(), limit=20)
    return {
        "users": len(users),
        "admins": sum(1 for row in users if row.get("role") == "admin" and row.get("active")),
        "pendingApprovals": sum(1 for row in requests if row.get("state") == "awaiting_approval"),
        "recentAudit": events[:10],
    }


@app.get("/api/questions")
def questions(
    user: User,
    workspace: str = "",
    result: str = "",
    start: date | None = None,
    end: date | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> dict:
    _require_developer(user)
    period_start, period_end = _report_period(start, end)
    rows = reader.usage_snapshot(
        None if user.all_workspaces else user.workspaces,
        start_date=period_start,
        end_date=period_end,
    )["recent"]
    if workspace:
        rows = [row for row in rows if row.get("workspace") == workspace]
    if result:
        rows = [row for row in rows if row.get("reason") == result or row.get("intent") == result]
    return {
        "today": reader._now().date().isoformat(),
        "periodStart": period_start.isoformat(),
        "periodEnd": period_end.isoformat(),
        "questions": rows[:limit],
    }


@app.get("/api/answer-records")
def list_answer_records(
    user: User,
    start: date | None = None,
    end: date | None = None,
    workspace: str = "",
    result: str = "",
    asker: str = "",
    bot: str = "",
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> dict:
    """답변 현황과 원본 목록 메타데이터. `bot` 으로 TYBot·VIPBot 을 가른다.

    관리자는 전체를 보고, 그 외 사용자는 본인 질문과 자신이 지정된 검토 채널만 본다.
    질문·답변 본문은 목록에 절대 싣지 않는다.
    """
    if start is None and end is None:
        end = reader._now().date()
        start = end - timedelta(days=6)
    period_start, period_end = _report_period(start, end)
    rows, scope = answer_records.visible_records(
        user,
        start=period_start,
        end=period_end,
        workspace=workspace,
        result=result,
        asker=asker,
        bot=bot.strip().lower()[:40],
    )
    feedback = answer_records.feedback_rows(max(1, (reader._now().date() - period_start).days + 1))
    if result == "feedback":
        feedback_ids = {
            str(item.get("qa_record_id") or "")
            for item in feedback
            if item.get("action") in {"added", "submitted"}
        }
        rows = [row for row in rows if str(row.get("record_id") or "") in feedback_ids]
    return {
        "today": reader._now().date().isoformat(),
        "periodStart": period_start.isoformat(),
        "periodEnd": period_end.isoformat(),
        "view": "all" if user.is_admin else "reviewer",
        "identityLinked": user.is_admin or bool(scope.own_users),
        "summary": answer_records.summary(rows),
        "records": answer_records.summaries(rows[:limit], feedback),
    }


@app.get("/api/answer-records/{record_key}")
def answer_record_detail(record_key: str, response: Response, user: User) -> dict:
    """질문·답변 한 건을 명시적으로 열고 열람 사실을 남긴다."""
    if not re.fullmatch(r"[0-9a-f]{24,64}", record_key):
        raise HTTPException(status_code=422, detail="질문·답변 기록 식별자가 올바르지 않습니다.")
    row, _scope = answer_records.find_visible(user, record_key)
    if row is None:
        raise HTTPException(status_code=404, detail="열람할 수 있는 질문·답변 기록이 없습니다.")
    # VIPBot 질문은 질문한 본인만 본문을 본다. 그 외에는 처리 기록만.
    show_body = answer_records.body_visible(row, user)
    _audit_event(
        actor=user.email,
        category="answer-record",
        action="read",
        target_type="qa-record",
        target_id=record_key,
        workspace=str(row.get("workspace") or ""),
        outcome="succeeded",
        metadata={"viewer": "admin" if user.is_admin else "reviewer", "body": show_body},
    )
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"
    return answer_records.detail(row, answer_records.feedback_rows(), show_body=show_body)


@app.get("/api/diagnostics/archive")
def archive_diagnostics(user: User) -> dict:
    from ..attachment_review import PII_REFUSED, public_failure_reason, scan

    report = _scoped_health(user)
    failed = [
        item
        for item in scan(reader.archive_dir())
        if item.conversion_failed or item.status == PII_REFUSED
    ]
    if not user.all_workspaces:
        failed = [item for item in failed if item.workspace in user.workspaces]
    failed.sort(key=lambda item: item.staged_at, reverse=True)
    retries = _retry_states(failed[:200])
    section = dict(report["sections"]["archive"])
    section["attachmentFailures"] = len(failed)
    section["failedAttachments"] = [
        {
            "workspace": item.workspace,
            "channelId": item.channel_id,
            "fileId": item.file_id,
            "name": item.name,
            "filetype": item.filetype,
            "status": item.status,
            "reason": public_failure_reason(item),
            "originalState": item.original_state,
            "conversionState": item.conversion_state,
            "errorCode": item.error_code,
            "retryable": item.retryable,
            "permalink": item.permalink,
            "stagedAt": item.staged_at,
            # 재처리 큐가 아는 것. **없으면 `null` 이다** — 빈 문자열로 두면
            # 「큐에 없음」 과 「큐를 못 읽음」 이 같아 보인다.
            **_retry_fields(retries.get((item.workspace, item.channel_id, item.file_id))),
            "previewable": user.is_admin and _attachment_preview_type(item.object_path) is not None,
        }
        for item in failed[:200]
    ]
    section["nightlyRecheck"] = _nightly_recheck(user)
    return {"checkedAt": report["checkedAt"], "section": section}


def _nightly_recheck(user) -> dict | None:
    """마지막 새벽 변환 재점검 지표 (B-89). **전체 워크스페이스 권한만** 본다.

    지표는 워크스페이스를 가로지른 합계다. 일부 워크스페이스만 보는 사람에게
    보여 주면 볼 수 없는 워크스페이스의 실패·위임 건수가 함께 드러난다.
    아직 돈 적이 없으면 `null` — 「0건」 과 「모른다」 를 섞지 않는다.
    """
    if not user.all_workspaces:
        return None
    from ..conversion_recheck import read_report

    return read_report(reader.archive_dir())


class AttachmentReprocessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workspace: str = Field(min_length=1, max_length=80)
    channel_id: str = Field(min_length=1, max_length=80)
    file_id: str = Field(min_length=1, max_length=160)


class RevisionLineBackfillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workspace: str = Field(min_length=1, max_length=80)
    channel_id: str = Field(default="", max_length=80)
    apply: bool = False


@app.post("/api/diagnostics/archive/revision-lines")
def archive_revision_lines(
    payload: RevisionLineBackfillRequest,
    request: Request,
    user: User,
) -> dict:
    """수정된 메시지의 **파일 줄 해시**를 채운다(2026-12-01). 기본은 세기만 한다.

    여러 줄이거나 민감정보를 가린 수정본은 원문 해시와 파일 줄이 맞지 않아 근거에서
    빠졌다. 콘솔에서 범위(워크스페이스·채널)를 고르고, 먼저 센 뒤 실행한다.
    결과에는 좌표와 개수만 든다 — 본문은 내보내지 않는다.
    """
    from ..archive import revision_line_backfill as backfill

    _require_admin(user)
    _check_write_request(request)
    workspace = payload.workspace.strip().lower()
    if not user.may_see(workspace):
        raise HTTPException(status_code=403, detail="이 워크스페이스를 관리할 권한이 없습니다.")
    channel_id = payload.channel_id.strip()
    try:
        plan = backfill.scan(store(), workspace=workspace, channel_id=channel_id)
        written = backfill.apply(plan, actor=user.email) if payload.apply else 0
    except backfill.LineTableMissing as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except workspace_store.WorkspaceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:  # DB 장애는 사람이 읽을 문장으로
        logger.exception("revision 줄 해시 보정 실패 workspace=%s", workspace)
        raise HTTPException(status_code=503, detail="revision 표를 읽지 못했습니다.") from exc
    summary = plan.summary()
    if payload.apply:
        _audit_event(
            actor=user.email,
            category="archive",
            action="revision-line-backfill",
            target_type="channel" if channel_id else "workspace",
            target_id=channel_id or workspace,
            workspace=workspace,
            outcome="succeeded",
            metadata={
                "mismatched": summary["mismatched"],
                "fixable": summary["fixable"],
                "unresolved": summary["unresolved"],
                "written": written,
            },
        )
    return {**summary, "applied": payload.apply, "written": written}


@app.post("/api/diagnostics/archive/reprocess")
def archive_attachment_reprocess(
    payload: AttachmentReprocessRequest,
    request: Request,
    user: User,
) -> dict:
    """Queue one exact retained attachment for an administrator-requested retry."""
    from .. import conversion_queue
    from ..attachment_review import PII_REFUSED, scan

    _require_admin(user)
    _check_write_request(request)
    if not user.may_see(payload.workspace):
        raise HTTPException(status_code=403, detail="이 워크스페이스를 관리할 권한이 없습니다.")
    matches = [
        item
        for item in scan(reader.archive_dir())
        if item.workspace == payload.workspace
        and item.channel_id == payload.channel_id
        and item.file_id == payload.file_id
    ]
    if len(matches) != 1:
        raise HTTPException(status_code=404, detail="재처리할 첨부를 찾지 못했습니다.")
    item = matches[0]
    if item.status == PII_REFUSED:
        raise HTTPException(
            status_code=409, detail="민감정보 정책으로 제외된 파일은 재처리할 수 없습니다."
        )
    if not item.conversion_failed:
        raise HTTPException(
            status_code=409, detail="현재 변환 실패 상태인 첨부만 재처리할 수 있습니다."
        )
    if item.object_path is None or not item.object_path.is_file():
        raise HTTPException(status_code=409, detail="보존된 원본이 없어 재처리할 수 없습니다.")
    try:
        digest = item.sha256 or hashlib.sha256(item.object_path.read_bytes()).hexdigest()
        job_id = conversion_queue.enqueue(
            workspace=item.workspace,
            channel_id=item.channel_id,
            file_id=item.file_id,
            original_sha256=digest,
            error_code=item.error_code or "reprocess_requested",
            retryable=True,
            force=True,
        )
    except (OSError, conversion_queue.QueueUnavailable) as exc:
        logger.warning(
            "첨부 재처리 요청 실패 workspace=%s channel=%s file=%s: %s",
            item.workspace,
            item.channel_id,
            item.file_id,
            exc,
        )
        raise HTTPException(status_code=503, detail="재처리 큐를 사용할 수 없습니다.") from exc
    if job_id is None:
        raise HTTPException(
            status_code=409, detail="이 첨부는 재처리 정책상 큐에 넣을 수 없습니다."
        )
    _audit_event(
        actor=user.email,
        category="attachment",
        action="request-reprocess",
        target_type="attachment",
        target_id=f"{item.workspace}:{item.channel_id}:{item.file_id}",
        workspace=item.workspace,
        outcome="requested",
        metadata={"job_id": job_id, "previous_error_code": item.error_code or "unknown"},
    )
    return {"ok": True, "jobId": job_id, "state": "queued"}


def _retry_states(items) -> dict[tuple[str, str, str], dict]:
    """이 첨부들의 재처리 상태를 한 번에 읽는다.

    파일마다 DB 를 열면 200건짜리 화면이 연결 200개를 만든다. 큐를 못 읽어도
    **화면은 떠야 한다** — 재처리 상태 하나 때문에 진단 전체가 막히면, 정작
    보려던 실패 목록을 못 본다.
    """
    if not items:
        return {}
    try:
        from ..conversion_queue import pending_for
    except Exception:  # noqa: BLE001 - 큐 모듈이 없어도 화면은 뜬다
        return {}
    out: dict[tuple[str, str, str], dict] = {}
    for item in items:
        try:
            got = pending_for(item.workspace, item.channel_id, item.file_id)
        except Exception as exc:  # noqa: BLE001 - 큐 장애가 진단을 막지 않는다
            logger.warning("재처리 상태를 읽지 못했습니다: %s", exc)
            return out
        if got:
            out[(item.workspace, item.channel_id, item.file_id)] = got
    return out


def _retry_fields(row: dict | None) -> dict:
    if not row:
        return {"retryState": None, "retryAttempts": None, "nextRetryAt": None}
    return {
        # `held` 는 환경 문제이고 `failed` 는 그 파일을 포기한 것이다. 화면에서도
        # 갈라 보여야 사람이 무엇을 할지 안다.
        "retryState": str(row.get("state") or ""),
        "retryAttempts": int(row.get("attempt_count") or 0),
        "nextRetryAt": (
            row["next_attempt_at"].isoformat()
            if row.get("next_attempt_at") and hasattr(row["next_attempt_at"], "isoformat")
            else None
        ),
    }


def _attachment_preview_type(path: Path | None) -> str | None:
    """Return a browser-safe image type after checking both suffix and file signature."""
    if path is None:
        return None
    expected = {
        ".png": ("image/png", (b"\x89PNG\r\n\x1a\n",)),
        ".jpg": ("image/jpeg", (b"\xff\xd8\xff",)),
        ".jpeg": ("image/jpeg", (b"\xff\xd8\xff",)),
        ".webp": ("image/webp", (b"RIFF",)),
        ".gif": ("image/gif", (b"GIF87a", b"GIF89a")),
    }.get(path.suffix.lower())
    if expected is None:
        return None
    try:
        with path.open("rb") as stream:
            header = stream.read(12)
    except OSError:
        return None
    media_type, signatures = expected
    if not any(header.startswith(signature) for signature in signatures):
        return None
    if media_type == "image/webp" and header[8:12] != b"WEBP":
        return None
    return media_type


@app.get("/api/diagnostics/archive/attachment-preview")
def archive_attachment_preview(
    user: User,
    workspace: Annotated[str, Query(min_length=1, max_length=80)],
    channel_id: Annotated[str, Query(min_length=1, max_length=80)],
    file_id: Annotated[str, Query(min_length=1, max_length=160)],
) -> Response:
    """Explicitly show one quarantined image to an administrator and audit the read."""
    from ..attachment_review import PII_REFUSED, scan

    _require_admin(user)
    if not user.may_see(workspace):
        raise HTTPException(status_code=403, detail="이 워크스페이스를 볼 권한이 없습니다.")
    matches = [
        item
        for item in scan(reader.archive_dir())
        if item.workspace == workspace
        and item.channel_id == channel_id
        and item.file_id == file_id
        and (item.conversion_failed or item.status == PII_REFUSED)
    ]
    if len(matches) != 1 or matches[0].object_path is None:
        raise HTTPException(status_code=404, detail="확인할 격리 이미지를 찾지 못했습니다.")
    item = matches[0]
    path = item.object_path.resolve()
    objects_root = (reader.archive_dir().parent / "objects").resolve()
    if not path.is_relative_to(objects_root):
        logger.warning(
            "첨부 미리보기 경로 거절 workspace=%s channel=%s file=%s",
            workspace,
            channel_id,
            file_id,
        )
        raise HTTPException(status_code=404, detail="확인할 격리 이미지를 찾지 못했습니다.")
    media_type = _attachment_preview_type(path)
    if media_type is None:
        raise HTTPException(
            status_code=415, detail="콘솔에서 미리 볼 수 있는 이미지 형식이 아닙니다."
        )
    _audit_event(
        actor=user.email,
        category="attachment",
        action="preview-quarantined-image",
        target_type="slack-file",
        target_id=item.file_id,
        workspace=item.workspace,
        outcome="succeeded",
        metadata={"channel": item.channel_id, "status": item.status},
    )
    return FileResponse(
        path,
        media_type=media_type,
        headers={
            "Cache-Control": "no-store, private",
            "Pragma": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


@app.get("/api/diagnostics/answers")
def answer_diagnostics(user: User) -> dict:
    _require_developer(user)
    report = _scoped_health(user)
    return {"checkedAt": report["checkedAt"], "section": report["sections"]["answers"]}


@app.get("/api/diagnostics/answers/evidence")
def answer_diagnostic_evidence(
    user: User,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
) -> dict:
    """품질 집계의 원인이 된 질문 문장과 출처를 관리자에게만 보여준다.

    질문 본문은 업무 내용을 포함하므로 일반 품질 API에는 절대 섞지 않는다. 관리자가 명시적으로
    상세 보기를 눌렀을 때만 내려주고, 열람 사실은 본문 없이 감사 기록에 남긴다.
    """
    _require_admin(user)
    rows = reader._read_qa_records(7)
    if not user.all_workspaces:
        rows = [row for row in rows if str(row.get("workspace", "")) in user.workspaces]
    rows.sort(key=lambda row: str(row.get("ts", "")), reverse=True)
    notable = [
        row
        for row in rows
        if str(row.get("error") or "").strip()
        or int(row.get("hits") or 0) == 0
        or int(row.get("elapsed_ms") or 0) > health.SLOW_MS
    ][:limit]
    _audit_event(
        actor=user.email,
        category="answer-quality",
        action="read-evidence",
        target_type="qa-records",
        target_id="recent-notable",
        outcome="succeeded",
        metadata={"count": len(notable)},
    )
    return {
        "items": [
            {
                "at": row.get("ts", ""),
                "workspace": row.get("workspace", ""),
                "question": row.get("question", ""),
                "reason": (
                    "error"
                    if str(row.get("error") or "").strip()
                    else "no_hits"
                    if int(row.get("hits") or 0) == 0
                    else "slow"
                ),
                "hits": int(row.get("hits") or 0),
                "citations": list(row.get("citations") or []),
                "model": row.get("model") or "-",
                "elapsedMs": int(row.get("elapsed_ms") or 0),
                "error": row.get("error") or "",
            }
            for row in notable
        ]
    }


@app.get("/api/diagnostics/slack")
def slack_diagnostics(user: User) -> dict:
    _require_developer(user)
    report = _scoped_health(user)
    return {
        "checkedAt": report["checkedAt"],
        "bot": report["sections"]["bot"],
        "commands": report["sections"]["commands"],
    }


@app.get("/api/diagnostics/commands")
def command_diagnostics(user: User) -> dict:
    """Command registration diagnostics without duplicated workspace health."""
    _require_developer(user)
    report = _scoped_health(user)
    return {
        "checkedAt": report["checkedAt"],
        "section": report["sections"]["commands"],
    }


@app.get("/api/feedback")
def feedback_report(user: User) -> dict:
    _require_developer(user)
    report = _scoped_health(user, include_text=True)
    return {"checkedAt": report["checkedAt"], "section": report["sections"]["feedback"]}


def _deployed_prompt_version(adapter: str) -> str:
    """지금 서버에 깔린 계약 파일의 버전. 못 읽으면 빈 문자열.

    읽기 실패가 화면을 막지 않는다 — 버전 하나 때문에 전문 봇 목록이 통째로
    안 뜨면 그게 더 나쁘다.
    """
    try:
        from ..specialist_adapters import prompt_version

        return prompt_version(adapter)
    except Exception:  # noqa: BLE001 - 표시값 하나가 화면을 막지 않는다
        return ""


def _contract_field(row: dict, name: str) -> str:
    """계약 파일 프론트매터 값. 못 읽으면 빈 문자열."""
    try:
        from ..specialist_adapters import contract_meta

        return str(contract_meta(str(row.get("adapter") or "")).get(name) or "")
    except Exception:  # noqa: BLE001 - 표시값 하나가 화면을 막지 않는다
        return ""


def _contract_capabilities(row: dict) -> list[str]:
    raw = _contract_field(row, "capabilities")
    return [part.strip() for part in raw.replace(";", ",").split(",") if part.strip()]


def _specialist_response(row: dict) -> dict:
    return {
        "key": row["key"],
        "name": row["name"],
        "domain": row["domain"],
        "adapter": row["adapter"],
        "adapterAvailable": bool(row.get("adapterAvailable")),
        "state": row["state"],
        "version": row.get("version") or "",
        # **승인 버전과 실제 배포된 계약 버전을 나란히 보인다.**
        #
        # `specialist_bot.version` 은 「승인한 것」 이고 `deployedVersion` 은
        # 「지금 파일에 있는 것」 이다. 둘이 갈리면 승인 밖에서 프롬프트가 바뀐
        # 것이고, 그건 오류 없이 지나간다 — 설계가 나란히 보이라고 한 이유다
        # (specialist-deployment.md §버전은 응답과 승인 기록을 대조한다).
        #
        # `prompt_version()` 은 만들어 두고 아무도 안 읽던 함수다. 만들고 안
        # 잇는 것이 우리가 가장 자주 겪은 고장이다.
        "deployedVersion": _deployed_prompt_version(str(row.get("adapter") or "")),
        # **선언한 실행 방식과 계약이 말하는 실행 방식을 나란히 보인다.**
        #
        # DB 는 `tools` 인데 실제로는 `prompt` 로 돌던 일이 있었다(2026-09-13).
        # 오류가 나지 않아서 몇 주 동안 아무도 몰랐다. 둘을 같은 화면에 두면
        # 갈린 순간이 눈에 보인다.
        "executionMode": row.get("execution_mode") or "prompt",
        "contractExecutionMode": _contract_field(row, "execution_mode"),
        "capabilities": _contract_capabilities(row),
        "supportsVisual": _contract_field(row, "visual").lower() in ("yes", "true", "1"),
        # 규칙이 **어디서** 오는가. DB 규칙이 파일 계약보다 우선하므로, 파일만
        # 고치고 안 바뀌는 상황을 화면에서 구별할 수 있어야 한다.
        "rulesSource": "console" if (row.get("rules") or "").strip() else "file",
        "contractVersion": row.get("contract_version") or "v1",
        "health": row.get("health") or "unknown",
        "errorCode": row.get("error_code") or "",
        "lastCheckedAt": row.get("last_checked_at"),
        "workspaces": list(row.get("workspaces") or []),
        "model": row.get("model") or "",
        "routingHint": row.get("routing_hint") or "",
        "minConfidence": float(row.get("min_confidence") or 0.6),
        # 규칙 본문은 목록에 담지 않는다 — 8000자가 표마다 실리면 화면이 무거워진다.
        # 편집 화면이 상세 조회로 따로 받는다.
        "hasRules": bool((row.get("rules") or "").strip()),
        "rulesVersion": int(row.get("rules_version") or 0),
        "repositoryUrl": row.get("repository_url") or "",
        "releaseRef": row.get("release_ref") or "",
        "sourceCommit": row.get("source_commit") or "",
        "artifactHashes": dict(row.get("artifact_hashes") or {}),
        "sourceType": row.get("source_type") or "manual",
        "sourceName": row.get("source_name") or "",
        "bundleSha256": row.get("bundle_sha256") or "",
        "updatedAt": row.get("updated_at"),
        "updatedBy": row.get("updated_by") or "-",
    }


def _specialist_request_response(row: dict) -> dict:
    return {
        "id": str(row["id"]),
        "specialist": row["specialist"],
        "proposal": row.get("proposal") or {},
        "checks": row.get("checks") or [],
        "requester": row["requester"],
        "requestedAt": row["requested_at"],
        "state": row["state"],
        "approver": row.get("approver"),
        "decidedAt": row.get("decided_at"),
        "note": row.get("note") or "",
        "ruleTest": row.get("rule_test"),
    }


def _visible_specialists(user: ConsoleUser, rows: list[dict]) -> list[dict]:
    if user.all_workspaces:
        return rows
    return [row for row in rows if set(row.get("workspaces") or []) & set(user.workspaces)]


def _visible_specialist_requests(user: ConsoleUser, rows: list[dict]) -> list[dict]:
    if user.all_workspaces:
        return rows
    return [
        row
        for row in rows
        if set((row.get("proposal") or {}).get("workspaces") or []) & set(user.workspaces)
    ]


@app.get("/api/models")
def models(user: User) -> dict:
    """쓸 수 있는 모델. **레지스트리가 사실이다.**

    화면이 목록을 따로 들고 있으면, 레지스트리에 없는 모델을 고를 수 있게 되고
    그건 저장할 때가 아니라 **질문할 때** 실패한다(UnknownModel → 마스터 폴백).
    실패가 조용해서 "전문가가 왜 안 답하나" 로만 보인다.

    프로바이더 키가 없는 모델은 `usable=false` 로 표시한다 — 목록에서 빼지 않는다.
    빼 버리면 "왜 안 보이나" 를 알 길이 없다.
    """
    _require_developer(user)
    from ..gateway.router import DEFAULT_REGISTRY

    configured = set()
    try:
        for row in llm_secret_store.list_secrets():
            if row.get("enabled") or row.get("inEnv"):
                configured.add(str(row["provider"]))
    except workspace_store.WorkspaceStoreError:
        # 키 상태를 못 읽어도 목록은 보여야 한다.
        configured = set()

    out = []
    seen: set[str] = set()
    for key, spec in DEFAULT_REGISTRY.items():
        # 옛 표기(날짜 꼬리)는 같은 모델을 가리키므로 한 번만 보인다.
        if spec.model in seen:
            continue
        seen.add(spec.model)
        out.append(
            {
                "model": key,
                "provider": spec.provider,
                "inputPer1M": spec.input_price_per_mtok,
                "outputPer1M": spec.output_price_per_mtok,
                "maxSensitivity": spec.max_sensitivity.value,
                "usable": spec.provider in configured,
            }
        )
    out.sort(key=lambda row: (row["provider"], row["inputPer1M"]))
    return {"models": out}


@app.get("/api/summary-review/rounds")
def summary_review_rounds(user: User) -> dict:
    """요약 검토 회차 현황(B-50).

    **본문·정정사항을 내려보내지 않는다.** 상태·수치·Canvas 링크만이다 —
    정정은 검토자가 쓴 판단이고, 관리자 화면이 근거의 사본이 되면 안 된다.
    """
    try:
        workspaces = None if user.all_workspaces else list(user.workspaces)
        rows = summary_review_store.rounds(workspaces)
        schedule = summary_review_store.schedule(workspaces)
    except summary_review_store.SummaryReviewStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {
        "rounds": rows,
        "schedule": schedule,
        # 사람이 손대야 하는 회차. 자동 재생성은 하지 않는다(설계 §5).
        "ambiguous": [r for r in rows if r["state"] == "ambiguous"],
    }


@app.get("/api/specialists")
def specialists(user: User) -> dict:
    _require_developer(user)
    try:
        rows = specialist_store.list_specialists()
        requests = specialist_store.list_requests()
    except specialist_store.SpecialistStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {
        "specialists": [_specialist_response(row) for row in _visible_specialists(user, rows)],
        "requests": [
            _specialist_request_response(row)
            for row in _visible_specialist_requests(user, requests)
        ],
        "adapters": specialist_store.adapters(),
    }


@app.get("/api/specialists/{key}")
def specialist(key: str, user: User) -> dict:
    _require_developer(user)
    try:
        row = specialist_store.get_specialist(key)
    except specialist_store.SpecialistStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if row is None:
        raise HTTPException(status_code=404, detail="전문 봇을 찾을 수 없습니다.")
    if not _visible_specialists(user, [row]):
        raise HTTPException(status_code=403, detail="이 전문 봇을 볼 권한이 없습니다.")
    # 상세 조회에서만 규칙 본문을 준다. 편집 화면이 이것을 받아 고친다.
    detail = _specialist_response(row)
    detail["rules"] = row.get("rules") or ""
    return detail


@app.post("/api/specialists/{key}/rule-test")
def test_specialist_rules(
    key: str,
    body: SpecialistRuleTestBody,
    request: Request,
    user: User,
) -> dict:
    """Run deployed and draft rules with the actor's Slack ACL, without archiving."""
    _require_developer(user)
    _check_write_request(request)
    workspace = body.workspace.strip().lower()
    if not user.may_see(workspace):
        raise HTTPException(status_code=403, detail="담당 워크스페이스만 시험할 수 있습니다.")
    try:
        row = specialist_store.get_specialist(key)
        if row is None:
            raise HTTPException(status_code=404, detail="전문 봇을 찾을 수 없습니다.")
        if not _visible_specialists(user, [row]):
            raise HTTPException(status_code=403, detail="이 전문 봇을 시험할 권한이 없습니다.")
        result = rule_test.run(
            row,
            draft_rules=body.draftRules,
            question=body.question,
            workspace=workspace,
            actor=user.email,
        )
        saved = specialist_store.save_rule_test(result)
    except HTTPException:
        raise
    except (rule_test.RuleTestError, specialist_store.SpecialistStoreError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _audit_event(
        actor=user.email,
        category="specialist",
        action="rule-test",
        target_type="specialist",
        target_id=key,
        workspace=workspace,
        outcome="completed",
        metadata={
            "reason": "rule_test",
            "testId": saved.get("id"),
            "currentStatus": (saved.get("current") or {}).get("status"),
            "draftStatus": (saved.get("draft") or {}).get("status"),
        },
    )
    return {"ruleTest": saved}


@app.post("/api/specialists/import-preview")
def import_specialist_release(
    body: SpecialistImportBody,
    request: Request,
    user: User,
) -> dict:
    """Read and validate an immutable prompt contract without executing repository code."""
    _require_developer(user)
    _check_write_request(request)
    try:
        imported = specialist_git.import_release(body.repositoryUrl, body.release)
    except specialist_git.SpecialistGitError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if imported["adapter"] not in specialist_store.ALLOWED_ADAPTERS:
        raise HTTPException(
            status_code=422,
            detail="TYBot 코드에 등록되지 않은 전문 봇 어댑터입니다.",
        )
    _audit_event(
        actor=user.email,
        category="specialist",
        action="release-preview",
        target_type="specialist",
        target_id=imported["key"],
        outcome="succeeded",
        metadata={
            "repository": imported["repositoryUrl"],
            "release": imported["releaseRef"],
            "commit": imported["sourceCommit"],
        },
    )
    return imported


@app.post("/api/specialists/import-upload")
async def import_specialist_upload(
    request: Request,
    user: User,
    filename: Annotated[str | None, Header(alias="X-TYBot-Filename")] = None,
) -> dict:
    """Validate a small contract-only ZIP without extracting it to the filesystem."""
    _require_developer(user)
    _check_write_request(request)
    if request.headers.get("content-type", "").split(";", 1)[0].lower() != "application/zip":
        raise HTTPException(status_code=415, detail="application/zip 파일만 업로드할 수 있습니다.")
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > specialist_zip.MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail="계약 ZIP은 2MB를 넘을 수 없습니다.")
        content.extend(chunk)
    try:
        imported = specialist_zip.import_bundle(bytes(content), filename or "")
    except specialist_zip.SpecialistZipError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if imported["adapter"] not in specialist_store.ALLOWED_ADAPTERS:
        raise HTTPException(
            status_code=422,
            detail="TYBot 코드에 등록되지 않은 전문 봇 어댑터입니다.",
        )
    imported["uploadReceipt"] = specialist_zip.issue_receipt(imported, user.email)
    _audit_event(
        actor=user.email,
        category="specialist",
        action="bundle-preview",
        target_type="specialist",
        target_id=imported["key"],
        outcome="succeeded",
        metadata={"filename": imported["sourceName"], "sha256": imported["bundleSha256"]},
    )
    return imported


@app.get("/api/specialist-calls")
def specialist_calls(
    user: User,
    specialist: str = "",
    result: str = "",
    bot: str = "",
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> dict:
    """봇 분류 상태 — 질문마다 어느 봇이 받았고 전문 봇을 불렀는지.

    전문 봇 호출(`specialist_call`)에 **직접 답한 질문**(감사기록)을 합쳐 시각순으로 준다.
    `bot` 으로 TYBot·VIPBot 을, `result=direct` 로 직접 답한 질문만 가른다.
    """
    _require_developer(user)
    specialist_key = specialist.strip().lower()
    result_key = result.strip().lower()
    bot_key = bot.strip().lower()[:40]
    allowed = None if user.all_workspaces else user.workspaces
    rows: list[dict] = []
    if result_key != answer_records.DIRECT_RESULT:
        try:
            rows = specialist_store.list_calls(
                allowed=allowed,
                specialist=specialist_key,
                result=result_key,
                bot=bot_key,
                limit=limit,
            )
        except specialist_store.SpecialistStoreError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
    calls = [
        {
            "id": str(row["id"]),
            "at": row["at"],
            "workspace": row["workspace"],
            "specialist": row["specialist"],
            "routingReason": row["routing_reason"],
            "confidence": float(row["confidence"]) if row["confidence"] is not None else None,
            "result": row["result"],
            "elapsedMs": row["elapsed_ms"],
            "costUsd": float(row["cost_usd"]),
            "errorCode": row["error_code"],
            "qaRecordKey": str(row.get("qa_record_id") or ""),
            "decisionId": str(row.get("decision_id") or ""),
            "taskIndex": int(row.get("task_index") or 0),
            "taskKind": str(row.get("task_kind") or ""),
            "requiredCapability": str(row.get("required_capability") or ""),
            # 빈 값은 봇을 남기기 전 기록이다(또는 Slack 밖에서 부른 호출).
            "bot": str(row.get("bot") or ""),
            "answerResult": "",
        }
        for row in rows
    ]
    if not specialist_key and result_key in ("", answer_records.DIRECT_RESULT):
        called = {call["qaRecordKey"] for call in calls if call["qaRecordKey"]}
        try:
            # 전문 봇 호출 쪽 기록이 비어 있는 오래된 질문에는 그 호출의 봇을 모른다.
            # 직접 답한 질문의 봇은 감사기록 폴더가 정답이다.
            calls.extend(
                answer_records.direct_answer_rows(
                    exclude_keys=called,
                    allowed=allowed,
                    bot=bot_key,
                    limit=limit,
                )
            )
        except OSError as exc:
            logger.warning("직접 답변 기록을 읽지 못했습니다: %s", exc)
        calls.sort(key=lambda call: _sort_at(call["at"]), reverse=True)
        calls = calls[:limit]
    return {"calls": calls}


def _sort_at(value: object) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@app.post("/api/specialists/requests")
def create_specialist_request(
    body: SpecialistProposalBody,
    request: Request,
    user: User,
) -> dict:
    _require_developer(user)
    _check_write_request(request)
    requested_workspaces = set(body.workspaces)
    if not user.all_workspaces and (
        not requested_workspaces or not requested_workspaces <= set(user.workspaces)
    ):
        raise HTTPException(
            status_code=403,
            detail="담당 워크스페이스 범위의 전문 봇만 요청할 수 있습니다.",
        )
    proposal = body.model_dump()
    if body.sourceType == "zip":
        if not specialist_zip.verify_receipt(proposal, user.email, body.uploadReceipt):
            raise HTTPException(
                status_code=422,
                detail="ZIP 검증 영수증이 만료됐거나 내용이 변경됐습니다. 파일을 다시 올리세요.",
            )
    elif body.repositoryUrl:
        try:
            imported = specialist_git.import_release(body.repositoryUrl, body.releaseRef)
        except specialist_git.SpecialistGitError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        protected = (
            "repositoryUrl",
            "releaseRef",
            "sourceCommit",
            "artifactHashes",
            "sourceType",
            "sourceName",
            "bundleSha256",
            "key",
            "name",
            "domain",
            "adapter",
            "version",
            "contractVersion",
            "rules",
        )
        if any(proposal.get(field) != imported.get(field) for field in protected):
            raise HTTPException(
                status_code=422,
                detail="가져온 릴리스가 미리보기와 다릅니다. 다시 가져온 뒤 요청하세요.",
            )
        proposal.update({field: imported[field] for field in protected})
    proposal.pop("uploadReceipt", None)
    try:
        request_id = specialist_store.create_request(actor=user.email, proposal=proposal)
        rows = specialist_store.list_requests()
    except specialist_store.SpecialistStoreError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _audit_event(
        actor=user.email,
        category="specialist",
        action="change-request",
        target_type="specialist",
        target_id=body.key,
        outcome="requested",
        metadata={"requestId": request_id, "state": body.state, "adapter": body.adapter},
    )
    return {
        "requests": [
            _specialist_request_response(row) for row in _visible_specialist_requests(user, rows)
        ]
    }


@app.post("/api/specialists/requests/{request_id}/{decision}")
def decide_specialist_request(
    request_id: int,
    decision: Literal["approve", "reject"],
    body: SpecialistDecisionBody,
    request: Request,
    user: User,
) -> dict:
    _require_admin(user)
    _check_write_request(request)
    # 자기 요청을 자기가 처리했는지 **기록에 남긴다.** 막지 않기로 한 이상, 나중에
    # 「이건 왜 통과됐나」 를 답할 수 있어야 한다. 못 읽어도 결정은 막지 않는다 —
    # 기록 실패가 운영을 멈추면 사람은 기록을 끄는 쪽을 택한다.
    self_decided = False
    try:
        pending = next(
            (r for r in specialist_store.list_requests() if r.get("id") == request_id),
            None,
        )
        self_decided = bool(
            pending and str(pending.get("requester") or "").lower() == user.email.lower()
        )
    except specialist_store.SpecialistStoreError:
        logger.warning("요청자 확인 실패 request=%s", request_id)
    try:
        specialist_store.decide_request(
            request_id=request_id,
            actor=user.email,
            decision=decision,
            note=body.note,
            # 관리자는 자기 요청도 처리할 수 있다(2026-09-14 오너 결정).
            #
            # 개발자와 승인자를 나누는 것이 원칙이지만, **관리자는 서버에 들어가
            # SQL 을 칠 수 있다.** 콘솔에서 막으면 그쪽으로 도는 길만 열리고 그쪽은
            # 기록이 남지 않는다. 막는 대신 남긴다 — 아래 감사 기록과 store 로그에
            # 누가 자기 것을 처리했는지 찍힌다.
            #
            # 개발자(`developer`)는 그대로 다른 사람의 승인을 받는다.
            allow_self=user.is_admin,
        )
        rows = specialist_store.list_specialists()
        requests = specialist_store.list_requests()
    except specialist_store.SpecialistStoreError as exc:
        _audit_event(
            actor=user.email,
            category="specialist",
            action=decision,
            target_type="specialist-request",
            target_id=str(request_id),
            outcome="failed",
        )
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _audit_event(
        actor=user.email,
        category="specialist",
        action=decision,
        target_type="specialist-request",
        target_id=str(request_id),
        outcome="succeeded",
        metadata={"selfDecided": self_decided},
    )
    return {
        "specialists": [_specialist_response(row) for row in rows],
        "requests": [_specialist_request_response(row) for row in requests],
        "adapters": specialist_store.adapters(),
    }


# ===========================================================================
# 전문 봇 2단계 — 실행형 런타임
# ===========================================================================
#
# 설계: docs/design/specialist-runtime-v2.md §콘솔 API와 권한
#
# **1단계 API 와 경로를 분리한다.** `/api/specialists/*` 는 프롬프트 계약이고
# 여기는 격리 실행이다. 상한도 검사도 다르므로, 같은 경로에 얹으면 한쪽 완화가
# 다른 쪽을 조용히 넓힌다.
#
# **콘솔은 아무것도 실행하지 않는다.** Podman 을 부르지 않고 systemd 를 만지지
# 않는다. 여기서 하는 일은 DB 에 상태를 남기는 것까지고, 실제 빌드·기동은 고정된
# root helper 가 한다(`deploy/tybot-specialist-build`, `-deploy`).


class RuntimeGitBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=2, max_length=32)
    repositoryUrl: str = Field(min_length=1, max_length=300)
    releaseRef: str = Field(min_length=1, max_length=100)


class RuntimeNoteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str = Field(default="", max_length=500)


def _require_runtime_ready() -> None:
    if not specialist_runtime_store.is_ready():
        raise HTTPException(
            status_code=503,
            detail="실행형 런타임 스키마가 아직 적용되지 않았습니다"
            "(deploy/sql/specialist_runtime_schema.sql).",
        )


def _runtime_scope(user: ConsoleUser, key: str) -> None:
    """제출·승인·조회 **모든 단계**에서 워크스페이스 범위를 다시 본다.

    한 번만 보면, 범위 밖 전문가의 배포를 나중에 활성화·롤백할 수 있다.
    """
    if user.all_workspaces:
        return
    try:
        row = specialist_store.get_specialist(key)
    except specialist_store.SpecialistStoreError:
        row = None
    allowed = set(user.workspaces)
    scope = set((row or {}).get("workspaces") or [])
    if not scope or not scope <= allowed:
        raise HTTPException(
            status_code=403, detail="담당 워크스페이스의 전문 봇만 다룰 수 있습니다."
        )


@app.get("/api/specialist-runtime")
def specialist_runtime_overview(user: User, key: str = "") -> dict:
    """실행형 현황. 게스트는 상태와 비민감 버전만 본다."""
    if not user.may_manage_bot:
        raise HTTPException(status_code=403, detail="권한이 없습니다.")
    _require_runtime_ready()
    specialist = key.strip()
    if specialist:
        _runtime_scope(user, specialist)
    try:
        sources = specialist_runtime_store.list_sources(specialist)
        deployments = specialist_runtime_store.list_deployments(specialist)
    except specialist_runtime_store.RuntimeStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {"sources": sources, "deployments": deployments}


@app.post("/api/specialist-runtime/sources/git")
def submit_runtime_git_source(body: RuntimeGitBody, request: Request, user: User) -> dict:
    """공개 Git 태그를 제출한다. **체크아웃하지 않는다** — 형식만 본다."""
    _require_developer(user)
    _check_write_request(request)
    _require_runtime_ready()
    _runtime_scope(user, body.key)
    try:
        url, ref = specialist_source.validate_git_source(body.repositoryUrl, body.releaseRef)
        source_id = specialist_runtime_store.create_source(
            specialist=body.key,
            source_type="git",
            submitted_by=user.email,
            repository_url=url,
            release_ref=ref,
        )
    except (specialist_source.SourceError, specialist_runtime_store.RuntimeStoreError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _audit_event(
        actor=user.email,
        category="specialist-runtime",
        action="submit-git",
        target_type="specialist-source",
        target_id=str(source_id),
        outcome="requested",
        metadata={"specialist": body.key, "releaseRef": ref},
    )
    return {"sourceId": source_id, "repositoryUrl": url, "releaseRef": ref}


@app.post("/api/specialist-runtime/sources/upload")
async def submit_runtime_zip_source(
    request: Request,
    user: User,
    key: Annotated[str, Header(alias="X-TYBot-Specialist")],
    filename: Annotated[str | None, Header(alias="X-TYBot-Filename")] = None,
) -> dict:
    """소스 ZIP 을 검역에 넣는다. **압축을 풀지 않는다.**

    콘솔이 풀면 경로 탈출·심볼릭 링크·압축 폭탄이 콘솔이 쓸 수 있는 모든 곳에
    닿는다. 여기서는 색인만 읽고 원본 바이트를 UUID 이름으로 저장한다.
    """
    _require_developer(user)
    _check_write_request(request)
    _require_runtime_ready()
    _runtime_scope(user, key)
    if request.headers.get("content-type", "").split(";", 1)[0].lower() != "application/zip":
        raise HTTPException(status_code=415, detail="application/zip 만 업로드할 수 있습니다.")
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > specialist_source.MAX_UPLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"소스 ZIP 은 "
                f"{specialist_source.MAX_UPLOAD_BYTES // (1024 * 1024)}MB 를 "
                "넘을 수 없습니다.",
            )
        content.extend(chunk)
    try:
        bundle = specialist_source.inspect_zip(bytes(content), filename or "")
        if bundle.manifest.key != key:
            raise specialist_source.SourceError(
                f"매니페스트 key({bundle.manifest.key})가 요청과 다릅니다."
            )
        # 검역은 `/var/lib/tybot` 아래다. **콘솔 작업 디렉터리에 두지 않는다** —
        # 배포가 그 경로를 지우거나 덮을 수 있고, 그러면 제출물이 조용히 사라진다.
        quarantine_key = specialist_source.store(bytes(content), heartbeat.state_dir())
        source_id = specialist_runtime_store.create_source(
            specialist=key,
            source_type="zip",
            submitted_by=user.email,
            source_name=filename or "",
            bundle_sha256=bundle.bundle_sha256,
            quarantine_key=quarantine_key,
        )
    except (specialist_source.SourceError, specialist_runtime_store.RuntimeStoreError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _audit_event(
        actor=user.email,
        category="specialist-runtime",
        action="submit-zip",
        target_type="specialist-source",
        target_id=str(source_id),
        outcome="requested",
        # **파일 내용도 검역 경로도 남기지 않는다.** 해시와 수치뿐이다.
        metadata={
            "specialist": key,
            "sha256": bundle.bundle_sha256,
            "entries": bundle.entries,
            "version": bundle.manifest.version,
        },
    )
    return {
        "sourceId": source_id,
        "bundleSha256": bundle.bundle_sha256,
        "entries": bundle.entries,
        "version": bundle.manifest.version,
        "runtime": bundle.manifest.runtime,
    }


@app.post("/api/specialist-runtime/deployments/{deployment_id}/activate")
def activate_runtime_deployment(
    deployment_id: int, body: RuntimeNoteBody, request: Request, user: User
) -> dict:
    """standby 후보를 active 로. **요청자와 승인자가 달라야 한다.**"""
    _require_admin(user)
    _check_write_request(request)
    _require_runtime_ready()
    try:
        rows = specialist_runtime_store.list_deployments()
        row = next((r for r in rows if int(r["id"]) == deployment_id), None)
        if row is None:
            raise HTTPException(status_code=404, detail="배포 기록을 찾지 못했습니다.")
        _runtime_scope(user, str(row["specialist"]))
        specialist_runtime_store.check_separation(str(row["deployed_by"]), user.email)
        specialist_runtime_store.activate(deployment_id, actor=user.email)
    except specialist_runtime_store.RuntimeStoreError as exc:
        _audit_event(
            actor=user.email,
            category="specialist-runtime",
            action="activate",
            target_type="specialist-deployment",
            target_id=str(deployment_id),
            outcome="failed",
        )
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _audit_event(
        actor=user.email,
        category="specialist-runtime",
        action="activate",
        target_type="specialist-deployment",
        target_id=str(deployment_id),
        outcome="succeeded",
        metadata={"specialist": row["specialist"], "digest": row["image_digest"]},
    )
    return {"deployments": specialist_runtime_store.list_deployments()}


@app.post("/api/specialist-runtime/specialists/{key}/disable")
def disable_runtime_specialist(
    key: str, body: RuntimeNoteBody, request: Request, user: User
) -> dict:
    """라우팅을 즉시 닫는다. **컨테이너 정리를 기다리지 않는다.**

    남의 코드가 이상하게 답할 때 기다릴 수 있는 시간은 몇 분이 아니라 몇 초다.
    """
    _require_admin(user)
    _check_write_request(request)
    _require_runtime_ready()
    _runtime_scope(user, key)
    try:
        specialist_runtime_store.disable(key, actor=user.email)
    except specialist_runtime_store.RuntimeStoreError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _audit_event(
        actor=user.email,
        category="specialist-runtime",
        action="disable",
        target_type="specialist",
        target_id=key,
        outcome="succeeded",
        metadata={"note": body.note[:200]},
    )
    return {"deployments": specialist_runtime_store.list_deployments(key)}


@app.post("/api/specialist-runtime/specialists/{key}/rollback")
def rollback_runtime_specialist(
    key: str, body: RuntimeNoteBody, request: Request, user: User
) -> dict:
    """직전 승인 digest 로 되돌린다. 되돌릴 곳이 없으면 **그 사실을 말한다.**"""
    _require_admin(user)
    _check_write_request(request)
    _require_runtime_ready()
    _runtime_scope(user, key)
    try:
        target = specialist_runtime_store.rollback_target(key)
        if target is None:
            raise HTTPException(
                status_code=422,
                detail="되돌릴 이전 승인 배포가 없습니다.",
            )
        new_id = specialist_runtime_store.create_deployment(
            specialist=key, build_id=int(target["build_id"]), deployed_by=user.email
        )
    except specialist_runtime_store.RuntimeStoreError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _audit_event(
        actor=user.email,
        category="specialist-runtime",
        action="rollback",
        target_type="specialist",
        target_id=key,
        outcome="requested",
        metadata={"digest": target["image_digest"], "deploymentId": new_id},
    )
    return {
        "deploymentId": new_id,
        "imageDigest": target["image_digest"],
        "deployments": specialist_runtime_store.list_deployments(key),
    }


@app.get("/api/audit-events")
def audit_events(
    user: User,
    category: str = "",
    workspace: str = "",
    actor: str = "",
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> dict:
    _require_admin(user)
    return {
        "events": audit_store.list_events(
            qa_log_dir=reader.qa_log_dir(),
            category=category.strip(),
            workspace=workspace.strip(),
            actor=actor.strip(),
            limit=limit,
        )
    }


@app.get("/api/collected")
def collected(user: User) -> dict:
    """수집 문서 목록. 본문은 담지 않는다."""
    return {"docs": _visible(user, reader.collected_docs(store()))}


@app.get("/api/collected/content")
def collected_content(
    user: User,
    path: Annotated[str, Query(description="아카이브 기준 상대 경로")],
) -> dict:
    """수집 문서 원문.

    관리자에게만 내려보내고, **열람 사실을 기록으로 남긴다.** 이 문서들은 Slack 채널
    구성원만 볼 수 있던 대화라, 콘솔에서 조용히 열리는 경로를 만들면 채널 권한이 무의미해진다.
    """
    if not user.is_admin:
        raise HTTPException(
            status_code=403,
            detail="대화 원문은 관리자만 열 수 있습니다. 내용 확인이 필요하면 해당 Slack 채널에서 확인해 주세요.",
        )
    try:
        content = reader.read_document(path)
    except reader.NotFound as e:
        raise HTTPException(status_code=404, detail=str(e)) from e

    record_read(user, path)
    return {"path": path, "content": content}


@app.get("/api/collected/audit")
def collected_audit(user: User) -> dict:
    """원문 열람 기록. 관리자만 본다."""
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="관리자만 볼 수 있습니다.")
    return {"entries": read_audit_entries()}


@app.get("/api/harness")
def harness(user: User) -> dict:
    """봇 규칙 문서 목록과 내용."""
    _require_developer(user)
    return {"files": _visible(user, reader.harness_files())}


def _require_admin(user: ConsoleUser) -> None:
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="관리자만 환경변수 설정을 볼 수 있습니다.")


def _require_developer(user: ConsoleUser) -> None:
    if not user.may_manage_bot:
        raise HTTPException(status_code=403, detail="개발자 또는 관리자 권한이 필요합니다.")


def _check_write_request(request: Request) -> None:
    """쿠키 인증 쓰기 요청의 CSRF를 검사한다."""
    if request.headers.get("x-tybot-csrf") != "1":
        raise HTTPException(status_code=403, detail="CSRF 확인 헤더가 없습니다.")

    origin = (request.headers.get("origin") or "").rstrip("/")
    same_origin = f"{request.url.scheme}://{request.headers.get('host', '')}".rstrip("/")
    allowed = {
        value.strip().rstrip("/")
        for value in (os.getenv("CONSOLE_ALLOWED_ORIGINS") or "").split(",")
        if value.strip()
    }
    # **거절 사유를 말한다.** 전에는 「허용되지 않은 화면」 한 줄이었고, 그걸로는
    # 무엇을 어디에 넣어야 하는지 알 수 없었다.
    #
    # 2026-10-12 에 nginx 를 앞에 두자 모든 쓰기가 403 이 됐다. 두 번 헤맸다 —
    # nginx 가 `$host` 로 **포트를 떼는 것**, 그리고 CONSOLE_ALLOWED_ORIGINS 에
    # 콜론을 하나 더 친 오타(`::8788`). 받은 값과 기대한 값을 보여 줬으면 그
    # 자리에서 끝났을 일이다.
    #
    # Origin 은 **그 클라이언트가 보낸 자기 값**이라 돌려줘도 새는 것이 없다.
    # 허용 목록의 내용은 돌려주지 않는다 — 내부 호스트 이름이 드러난다.
    if not origin:
        raise HTTPException(
            status_code=403,
            detail="변경 요청에 Origin 헤더가 없습니다. 브라우저에서 보낸 요청이 맞는지 확인하세요.",
        )
    if origin != same_origin and origin not in allowed:
        raise HTTPException(
            status_code=403,
            detail=(
                f"허용되지 않은 화면에서 보낸 변경 요청입니다. 받은 Origin: {origin} · "
                f"이 서버가 기대한 값: {same_origin}. 리버스 프록시를 앞에 두었다면 "
                "nginx 가 `proxy_set_header Host $http_host` 로 포트까지 넘기게 하거나, "
                "CONSOLE_ALLOWED_ORIGINS 에 그 주소를 더하세요."
            ),
        )


@app.get("/api/env-settings")
def get_env_settings(user: User) -> dict:
    _require_admin(user)
    return env_settings.snapshot()


@app.put("/api/env-settings")
def put_env_settings(
    body: EnvSettingsBody,
    request: Request,
    user: User,
) -> dict:
    _require_admin(user)
    _check_write_request(request)
    try:
        result, changed = env_settings.save(body.model_dump(), actor=user.display())
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except OSError as e:
        logger.error("환경변수 설정 저장 실패: %s", e)
        raise HTTPException(
            status_code=500, detail="환경변수 설정 파일을 저장하지 못했습니다."
        ) from e

    try:
        env_settings.audit_change(user.display(), user.email, changed, "applied")
    except OSError as e:
        logger.error("환경변수 설정 감사 로그 실패: %s", e)
    logger.warning("환경변수 설정 변경 — actor=%s changed=%s", user.email, changed)
    _audit_event(
        actor=user.email,
        category="environment",
        action="change",
        target_type="settings",
        target_id="console-managed.env",
        outcome="succeeded",
        metadata={"changed": changed},
    )
    return {**result, "changed": changed}


# ---------------------------------------------------------------------------
# 워크스페이스 관리 — admin 전용, 시크릿 원문은 응답하지 않는다
# ---------------------------------------------------------------------------


def _env_token_keys() -> set[str]:
    """Slack 토큰이 환경변수에 있는 워크스페이스.

    레지스트리 이전에 만든 워크스페이스는 토큰이 /etc/tybot/tybot.env 에 있다.
    그걸 그냥 "미등록" 으로 보이면 **동작 중인 봇이 고장난 것처럼 읽힌다.**
    어디에 있는지를 말한다.
    """
    from ..workspaces import env_suffix

    keys: set[str] = set()
    configured = [
        key.strip().lower() for key in (os.getenv("WORKSPACES") or "").split(",") if key.strip()
    ]
    for key in configured:
        suffix = env_suffix(key)
        if (
            os.getenv(f"SLACK_BOT_TOKEN_{suffix}", "").strip()
            and os.getenv(f"SLACK_APP_TOKEN_{suffix}", "").strip()
        ):
            keys.add(key)
    if os.getenv("SLACK_BOT_TOKEN", "").strip() and os.getenv("SLACK_APP_TOKEN", "").strip():
        keys.add(os.getenv("PILOT_WORKSPACE", "pilot").lower())
    return keys


def _workspace_response(row: dict, env_keys: set[str] | None = None) -> dict:
    env_keys = env_keys or set()
    in_env = str(row["key"]).lower() in env_keys
    missing = "환경변수 사용" if in_env else "미등록"
    return {
        "key": row["key"],
        "label": row["label"],
        "role": row["role"],
        "state": row["state"],
        "error": row.get("error"),
        "limitUsd": float(row["limit_usd"]),
        "readable": list(row.get("readable") or []),
        "botTokenMask": row.get("bot_token_mask") or missing,
        "appTokenMask": row.get("app_token_mask") or missing,
        "secretUpdatedAt": row.get("secret_updated_at"),
        "secretUpdatedBy": row.get("secret_updated_by") or "-",
        "archivePath": row["archive_path"],
        "createdAt": row["created_at"],
        "createdBy": row["created_by"],
        # DB 토큰이 아직 없고 환경변수 대체 토큰이 있으면 이전 동작을 안내한다.
        "tokenInEnv": in_env and not row.get("bot_token_mask"),
    }


@app.get("/api/workspaces")
def get_workspaces(user: User) -> dict:
    _require_admin(user)
    try:
        rows = workspace_store.list_workspaces()
    except workspace_store.WorkspaceStoreError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    env_keys = _env_token_keys()
    # 상한은 두 겹이다. 워크스페이스 칸만 보여 주면, 전체 상한에서 막히는 날
    # **화면에 있는 정보만으로는 원인에 닿을 수 없다**(2026-09-15).
    budget = reader.cost_budget({row["key"]: row["limit_usd"] for row in rows})
    return {
        "workspaces": [_workspace_response(row, env_keys) for row in rows],
        "budget": budget,
    }


def _needs_restart(before: dict | None, body: WorkspaceBody) -> bool:
    """이 변경에 봇 재시작이 필요한가.

    **상한만 바꿨으면 필요 없다.** 봇이 60초 TTL 로 DB 에서 다시 읽는다
    (`gateway/budget.py`). 그런데도 매번 재시작을 걸면, 상한 한 칸 고치자고 답변이
    끊기고 — 사람은 그걸 알기 때문에 **상한을 안 고친다.**

    나머지(토큰·등급·상태·표시 이름·열람 대상)는 기동 시 한 번 읽는 값이라 필요하다.
    **모르면 필요한 쪽으로 친다** — 안 해도 될 재시작보다 안 먹는 설정이 나쁘다.
    """
    if before is None:
        return True
    if body.botToken or body.appToken:
        return True
    return (
        str(before.get("label") or "") != body.label
        or str(before.get("role") or "") != body.role
        or str(before.get("state") or "") != body.state
        or sorted(str(v).lower() for v in (before.get("readable") or []))
        != sorted(v.strip().lower() for v in (body.readable or []))
    )


@app.put("/api/workspaces/{key}")
def put_workspace(key: str, body: WorkspaceBody, request: Request, user: User) -> dict:
    _require_admin(user)
    _check_write_request(request)
    restart_needed = True
    try:
        # 바꾸기 전 모습을 먼저 본다. 무엇이 달라졌는지 알아야 재시작이 필요한지
        # 판단할 수 있다. 못 읽으면 필요한 쪽으로 친다.
        try:
            before = next(
                (
                    r
                    for r in workspace_store.list_workspaces()
                    if str(r["key"]).lower() == key.strip().lower()
                ),
                None,
            )
        except workspace_store.WorkspaceStoreError:
            before = None
        workspace_store.save_workspace(
            actor=user.email,
            key=key,
            label=body.label,
            role=body.role,
            state=body.state,
            limit_usd=body.limitUsd,
            readable=body.readable,
            bot_token=body.botToken,
            app_token=body.appToken,
        )
        restart_needed = _needs_restart(before, body)
        if restart_needed:
            request_restart(user.email, [f"WORKSPACE_REGISTRY:{key.strip().lower()}"])
        rows = workspace_store.list_workspaces()
    except workspace_store.WorkspaceStoreError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except OSError as e:
        logger.exception("워크스페이스 저장 후 재시작 요청 실패")
        raise HTTPException(
            status_code=503,
            detail="워크스페이스는 저장됐지만 봇 재시작을 요청하지 못했습니다.",
        ) from e
    logger.warning("워크스페이스 변경 — actor=%s workspace=%s", user.email, key)
    _audit_event(
        actor=user.email,
        category="workspace",
        action="save",
        target_type="workspace",
        target_id=key.strip().lower(),
        workspace=key.strip().lower(),
        outcome="succeeded",
        metadata={"role": body.role, "state": body.state},
    )
    env_keys = _env_token_keys()
    return {
        "workspaces": [_workspace_response(row, env_keys) for row in rows],
        "budget": reader.cost_budget({row["key"]: row["limit_usd"] for row in rows}),
        "restartPending": restart_needed,
    }


# ---------------------------------------------------------------------------
# Archiving Bot 운영 — 2026-09-25 오너 결정 §5·§6·§10
#
# 화면이 바꾸는 것은 **설정뿐**이다. 수집·쓰기는 봇이 하고, 봇은 이 설정을 읽는다.
# 그래서 여기서 실수해도 원문이 즉시 바뀌지는 않는다 — 다만 그 다음 수집부터
# 바뀌므로, 사유 없이는 못 바꾸게 하고 전부 감사에 남긴다.
# ---------------------------------------------------------------------------


class ChannelModeBody(BaseModel):
    # `shadow` 는 받지 않는다(B-99 2단계 D2·D6). 옛 행에 남은 값은 읽기 전용 과거값이다.
    mode: Literal["off", "active", "paused"]
    # **사유는 선택이 아니다.** 기본값을 두면 전부 그 기본값으로 남고,
    # 그건 기록이 아니다.
    reason: str = Field(min_length=1)
    cutoverTs: str = ""


class FeatureFlagBody(BaseModel):
    name: str = Field(min_length=1)
    enabled: bool
    reason: str = Field(min_length=1)
    scope: Literal["global", "workspace", "channel"] = "global"
    scopeKey: str = ""


class RetentionBody(BaseModel):
    name: str = Field(min_length=1)
    # `None` 은 「아직 안 정함」 이다. `0` 과 다르다 — 0 으로 두면 기록이 생기자마자
    # 사라져 감사 계약이 성립하지 않는다.
    days: int | None = Field(default=None, ge=1)
    reason: str = Field(min_length=1)


class WorkspaceServiceBody(BaseModel):
    botToken: str = ""
    appToken: str = ""
    note: str = ""
    reason: str = Field(min_length=1)


class WorkspaceServiceVerifyBody(BaseModel):
    reason: str = Field(min_length=1)


@app.get("/api/archiver/image-description/policy")
def get_image_description_policy(
    workspace: Annotated[str, Query(min_length=1, max_length=40)],
    user: User,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> dict:
    """이미지 설명 정책·무료 모델·작업 상태. 원본과 설명 본문은 반환하지 않는다."""
    _require_admin(user)
    key = workspace.strip().lower()
    if not user.may_see(key):
        raise HTTPException(status_code=403, detail="이 워크스페이스를 볼 수 없습니다.")
    try:
        return image_description_admin.snapshot(key, limit=limit)
    except image_description_admin.ImageDescriptionAdminError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


class ImageNoticeResendBody(BaseModel):
    workspace: str = Field(min_length=1, max_length=40)
    channelId: str = Field(min_length=9, max_length=32)
    messageTs: str = Field(min_length=3, max_length=32)
    fileId: str = Field(min_length=9, max_length=32)


@app.post("/api/archiver/image-description/notices/resend")
def post_image_notice_resend(body: ImageNoticeResendBody, request: Request, user: User) -> dict:
    """B-100 — 전달 실패한 이미지 상태 댓글을 다시 보낸다. 범위는 이미지 하나다."""
    _require_admin(user)
    _check_write_request(request)
    key = body.workspace.strip().lower()
    if not user.may_see(key):
        raise HTTPException(status_code=403, detail="이 워크스페이스를 볼 수 없습니다.")
    try:
        queued = image_description_admin.resend_notice(
            key, body.channelId, body.messageTs, body.fileId
        )
    except image_description_admin.ImageDescriptionAdminError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if not queued:
        raise HTTPException(status_code=409, detail="다시 보낼 상태가 아닙니다.")
    _audit_event(
        actor=user.email,
        category="image-description",
        action="image_notice_resend",
        target_type="image",
        target_id=body.fileId,
        workspace=key,
        outcome="succeeded",
        metadata={"channel": body.channelId},
    )
    return {"queued": True}


#: B-102 재처리 거절 코드 → 사람이 읽을 말. 코드는 DB 함수가 정한다.
_IMAGE_RETRY_REFUSED = {
    "not_failed": "실패한 이미지만 재처리할 수 있습니다.",
    "already_pending": "이미 재처리 대기 중입니다.",
    "limit_reached": "이 이미지는 재처리 한도(2회)를 모두 썼습니다.",
    "not_found": "상태 댓글 행을 찾지 못했습니다.",
}


@app.post("/api/archiver/image-description/notices/retry")
def post_image_notice_retry(body: ImageNoticeResendBody, request: Request, user: User) -> dict:
    """B-102 — 실패한 이미지 하나를 Vision 재처리 대기로 세운다. 모델은 다음 배치가 부른다."""
    _require_admin(user)
    _check_write_request(request)
    key = body.workspace.strip().lower()
    if not user.may_see(key):
        raise HTTPException(status_code=403, detail="이 워크스페이스를 볼 수 없습니다.")
    try:
        result = image_description_admin.request_retry(
            key, body.channelId, body.messageTs, body.fileId, requested_by=user.email
        )
    except image_description_admin.ImageDescriptionAdminError as exc:
        status = 422 if str(exc) == "invalid_request" else 503
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    if not result.requested:
        raise HTTPException(
            status_code=409,
            detail=_IMAGE_RETRY_REFUSED.get(result.code, "재처리할 수 없습니다."),
        )
    _audit_event(
        actor=user.email,
        category="image-description",
        action="image_description_retry_request",
        target_type="image",
        target_id=body.fileId,
        workspace=key,
        outcome="succeeded",
        metadata={"channel": body.channelId, "generation": result.generation},
    )
    return {"requested": True, "generation": result.generation}


#: WC-34 표 재처리 거절 코드 중 사람이 범위를 고쳐야 하는 것(422). 나머지는 503.
_TABLE_REPROCESS_INVALID = frozenset(
    {
        "workspace_invalid",
        "channel_required",
        "channel_invalid",
        "file_invalid",
        "actor_invalid",
        "too_many_files",
        "daily_calls_insufficient",
        "daily_calls_unconfigured",
    }
)


@app.get("/api/archiver/image-description/table-reprocess")
def get_image_table_reprocess(workspace: str, user: User, channelId: str = "") -> dict:
    """WC-34 — 표가 섞였을 수 있는 옛 이미지 전사. 읽기 전용, 파일 ID·사유 코드·개수만."""
    _require_admin(user)
    key = workspace.strip().lower()
    if not user.may_see(key):
        raise HTTPException(status_code=403, detail="이 워크스페이스를 볼 수 없습니다.")
    try:
        return image_description_admin.table_reprocess_preview(key, channelId)
    except image_description_admin.ImageDescriptionAdminError as exc:
        status = 422 if str(exc) in _TABLE_REPROCESS_INVALID else 503
        raise HTTPException(status_code=status, detail=str(exc)) from exc


class ImageTableReprocessBody(BaseModel):
    workspace: str = Field(min_length=1, max_length=40)
    channelId: str = Field(min_length=9, max_length=32)
    fileIds: list[str] = Field(default_factory=list, max_length=20)
    apply: bool = False


@app.post("/api/archiver/image-description/table-reprocess")
def post_image_table_reprocess(
    body: ImageTableReprocessBody, request: Request, user: User
) -> dict:
    """WC-34 — 채널 범위의 위험 이미지만 재처리 대기로 세운다. apply=false 면 분량만 센다."""
    _require_admin(user)
    _check_write_request(request)
    key = body.workspace.strip().lower()
    if not user.may_see(key):
        raise HTTPException(status_code=403, detail="이 워크스페이스를 볼 수 없습니다.")
    try:
        plan = image_description_admin.table_reprocess_request(
            key,
            body.channelId,
            file_ids=body.fileIds,
            apply=body.apply,
            requested_by=user.email,
        )
    except image_description_admin.ImageDescriptionAdminError as exc:
        status = 422 if str(exc) in _TABLE_REPROCESS_INVALID else 503
        raise HTTPException(status_code=status, detail=str(exc)) from exc
    if plan.applied:
        _audit_event(
            actor=user.email,
            category="image-description",
            action="image_table_reprocess_request",
            target_type="channel",
            target_id=body.channelId,
            workspace=key,
            outcome="succeeded",
            metadata={"files": len(plan.selected), "source": "console"},
        )
    return plan.to_json()


@app.get("/api/workspaces/{key}/archiving")
def get_workspace_archiving(key: str, user: User) -> dict:
    """상세 화면이 쓰는 것 전부. **한 번에** 준다.

    화면이 따로 여러 번 부르면 보는 순간의 상태가 서로 다른 시각의 것이 되고,
    그때 사람은 자기가 누른 것이 안 먹었다고 생각해 한 번 더 누른다.
    """
    _require_admin(user)
    try:
        return archiving_admin.workspace_detail(key.strip().lower())
    except workspace_store.WorkspaceStoreError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e


@app.put("/api/workspaces/{key}/archiving/services/{service}")
def put_workspace_service(
    key: str,
    service: Literal["master", "archiver", "hermes_direct"],
    body: WorkspaceServiceBody,
    request: Request,
    user: User,
) -> dict:
    """Store a service token pair; responses contain masks only."""
    _require_admin(user)
    _check_write_request(request)
    workspace = key.strip().lower()
    bot_token = body.botToken.strip()
    app_token = body.appToken.strip()
    if not bot_token or not app_token:
        raise HTTPException(status_code=422, detail="봇 토큰과 앱 토큰을 함께 입력하세요.")
    try:
        workspace_service_store.save_service(
            workspace,
            service,
            actor=user.email,
            bot_token=bot_token,
            app_token=app_token,
            note=body.note.strip() or body.reason,
        )
    except workspace_store.WorkspaceStoreError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _audit_event(
        actor=user.email,
        category="workspace",
        action="workspace_service_token",
        target_type="service",
        target_id=service,
        workspace=workspace,
        outcome="succeeded",
        metadata={"reason": body.reason},
    )
    return archiving_admin.workspace_detail(workspace)


@app.put("/api/workspaces/{key}/archiving/services/{service}/verify")
def verify_workspace_service(
    key: str,
    service: Literal["master", "archiver", "hermes_direct"],
    body: WorkspaceServiceVerifyBody,
    request: Request,
    user: User,
) -> dict:
    """Verify the stored bot/app token pair and persist its Slack identity."""
    _require_admin(user)
    _check_write_request(request)
    workspace = key.strip().lower()
    try:
        problem = workspace_service_identity.verify_service(workspace, service, actor=user.email)
    except workspace_store.WorkspaceStoreError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if problem:
        raise HTTPException(status_code=422, detail=problem)
    _audit_event(
        actor=user.email,
        category="workspace",
        action="workspace_service_identity",
        target_type="service",
        target_id=service,
        workspace=workspace,
        outcome="succeeded",
        metadata={"reason": body.reason},
    )
    return archiving_admin.workspace_detail(workspace)


@app.put("/api/workspaces/{key}/archiving/channels/{channel_id}")
def put_channel_mode(
    key: str, channel_id: str, body: ChannelModeBody, request: Request, user: User
) -> dict:
    """채널 모드. `active` 는 스키마 검증 전까지 막힌다(오너 결정 §10)."""
    _require_admin(user)
    _check_write_request(request)
    workspace = key.strip().lower()
    try:
        after = archiving_admin.set_channel_mode(
            workspace,
            channel_id.strip(),
            body.mode,
            archiving_admin.Actor(user.email, body.reason),
            cutover_ts=body.cutoverTs.strip(),
        )
    except archiving_admin.AdminRefused as e:
        # 422 다. 서버가 고장난 것이 아니라 **규칙이 막은 것**이고, 화면은 그
        # 사유를 사람에게 그대로 보여 줘야 한다.
        raise HTTPException(status_code=422, detail=str(e)) from e
    except workspace_store.WorkspaceStoreError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    _audit_event(
        actor=user.email,
        category="workspace",
        action="archiving_channel_mode",
        target_type="channel",
        target_id=channel_id.strip(),
        workspace=workspace,
        outcome="succeeded",
        metadata={"mode": str(after.mode), "writerOwner": str(after.writer_owner)},
    )
    return archiving_admin.workspace_detail(workspace)


class CollectionHoldBody(BaseModel):
    hold: bool
    reason: str = Field(min_length=1)


@app.put("/api/workspaces/{key}/archiving/channels/{channel_id}/hold")
def put_collection_hold(
    key: str,
    channel_id: str,
    body: CollectionHoldBody,
    request: Request,
    user: User,
) -> dict:
    """그 채널 수집을 끄거나 켠다. **채널 목록은 초대가 정한다.**

    콘솔이 줄 수 있는 조작은 「그래도 이 채널은 빼 줘」 라는 예외뿐이다. 목록에
    넣고 빼는 손잡이를 다시 만들면 초대와 목록이 또 갈린다(2026-09-29).
    """
    _require_admin(user)
    _check_write_request(request)
    workspace = key.strip().lower()
    try:
        detail = archiving_admin.set_collection_hold(
            workspace,
            channel_id.strip(),
            body.hold,
            actor=archiving_admin.Actor(user.email, body.reason),
        )
    except archiving_admin.AdminRefused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except workspace_store.WorkspaceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    _audit_event(
        actor=user.email,
        category="workspace",
        action="channel_collection_hold",
        target_type="channel",
        target_id=channel_id,
        workspace=workspace,
        outcome="succeeded",
        metadata={"reason": body.reason, "hold": body.hold},
    )
    return detail


@app.put("/api/workspaces/{key}/archiving/flags")
def put_feature_flag(key: str, body: FeatureFlagBody, request: Request, user: User) -> dict:
    _require_admin(user)
    _check_write_request(request)
    workspace = key.strip().lower()
    try:
        archiving_admin.set_feature_flag(
            body.name.strip(),
            body.enabled,
            archiving_admin.Actor(user.email, body.reason),
            scope=body.scope,
            scope_key=body.scopeKey.strip(),
            workspace_context=workspace,
        )
    except archiving_admin.AdminRefused as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except workspace_store.WorkspaceStoreError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    _audit_event(
        actor=user.email,
        category="workspace",
        action="archiving_flag",
        target_type="flag",
        target_id=body.name.strip(),
        workspace=workspace,
        outcome="succeeded",
        metadata={"enabled": body.enabled, "scope": body.scope},
    )
    return archiving_admin.workspace_detail(workspace)


@app.put("/api/workspaces/{key}/archiving/retention")
def put_retention(key: str, body: RetentionBody, request: Request, user: User) -> dict:
    _require_admin(user)
    _check_write_request(request)
    workspace = key.strip().lower()
    try:
        archiving_admin.set_retention(
            body.name.strip(),
            body.days,
            archiving_admin.Actor(user.email, body.reason),
        )
    except archiving_admin.AdminRefused as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except workspace_store.WorkspaceStoreError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    _audit_event(
        actor=user.email,
        category="workspace",
        action="archiving_retention",
        target_type="retention",
        target_id=body.name.strip(),
        workspace=workspace,
        outcome="succeeded",
        metadata={"days": body.days},
    )
    return archiving_admin.workspace_detail(workspace)


# ---------------------------------------------------------------------------
# Archiver supervisor 운영 — 희망 상태와 소급 수집
#
# 여기서 프로세스를 멈추거나 Slack 을 읽지 않는다. 콘솔이 하는 일은 **적는 것**이고,
# supervisor 가 그것을 읽어 움직인다(작업지시서 §3.1·§8).
# ---------------------------------------------------------------------------


class ArchiverDesiredBody(BaseModel):
    # `shadow` 는 받지 않는다(B-99 2단계). 수집은 운영 쓰기(`live`) 하나뿐이다.
    mode: Literal["off", "live"]
    reason: str = Field(min_length=1)


class BackfillRequestBody(BaseModel):
    channelId: str = ""
    fromTs: str = ""
    toTs: str = ""
    dryRun: bool = True
    # B-113: `messages`(메시지 기록 + 그 기간에 올라온 파일 탭 파일) · `channel_files`(메시지
    # 없이 채널 파일 탭만 보는 명시적 파일 복구). 다른 값은 규칙이 422 로 막는다.
    kind: str = "messages"
    reason: str = Field(min_length=1)


class FileRecheckBody(BaseModel):
    enabled: bool = True
    freshnessDays: int = 30
    reason: str = Field(min_length=1)


class BackfillCancelBody(BaseModel):
    reason: str = Field(min_length=1)


@app.get("/api/workspaces/{key}/archiver/runtime")
def get_archiver_runtime(key: str, user: User) -> dict:
    """희망 상태·관측 상태·cursor·최근 소급 작업을 **한 번에** 준다."""
    _require_admin(user)
    try:
        return supervisor_admin.runtime_detail(key.strip().lower())
    except workspace_store.WorkspaceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.put("/api/workspaces/{key}/archiver/desired")
def put_archiver_desired(
    key: str,
    body: ArchiverDesiredBody,
    request: Request,
    user: User,
) -> dict:
    """수집 희망 상태를 적는다. **프로세스는 여기서 멈추지 않는다.**

    응답의 `runtimeEffect` 를 화면이 그대로 보여 준다. 「적용됐다」 로 보이면 사람은
    확인하지 않고 떠나고, 안 멈춘 worker 를 아무도 안 본다.
    """
    _require_admin(user)
    _check_write_request(request)
    workspace = key.strip().lower()
    try:
        detail = supervisor_admin.set_desired_mode(
            workspace,
            body.mode,
            supervisor_admin.Actor(user.email, body.reason),
        )
    except supervisor_admin.AdminRefused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except workspace_store.WorkspaceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    _audit_event(
        actor=user.email,
        category="workspace",
        action="archiver_desired_mode",
        target_type="workspace",
        target_id=workspace,
        workspace=workspace,
        outcome="succeeded",
        metadata={"mode": body.mode, "reason": body.reason},
    )
    return detail


@app.post("/api/workspaces/{key}/archiver/backfill")
def post_archiver_backfill(
    key: str,
    body: BackfillRequestBody,
    request: Request,
    user: User,
) -> dict:
    """소급 수집을 줄 세운다. 실제 수집은 supervisor 가 한다.

    미리보기(`dryRun`)가 먼저다. 세어 보지 않고 걸면 분량을 모른 채 rate limit 에
    걸리고, 중간에 멈춘 것과 다 된 것을 구분할 수 없다.
    """
    _require_admin(user)
    _check_write_request(request)
    workspace = key.strip().lower()
    try:
        result = supervisor_admin.request_backfill(
            workspace,
            supervisor_admin.Actor(user.email, body.reason),
            channel_id=body.channelId,
            from_ts=body.fromTs,
            to_ts=body.toTs,
            dry_run=body.dryRun,
            kind=body.kind,
        )
    except supervisor_admin.AdminRefused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except workspace_store.WorkspaceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    _audit_event(
        actor=user.email,
        category="workspace",
        action="archiver_backfill",
        target_type="channel",
        target_id=body.channelId or "(전체)",
        workspace=workspace,
        outcome="succeeded",
        metadata={
            "dryRun": body.dryRun,
            "kind": body.kind,
            "fromTs": body.fromTs,
            "toTs": body.toTs,
            "reason": body.reason,
        },
    )
    return result


@app.put("/api/workspaces/{key}/archiver/file-recheck")
def put_archiver_file_recheck(
    key: str,
    body: FileRecheckBody,
    request: Request,
    user: User,
) -> dict:
    """파일 탭 복구본 야간 재확인(B-113) — 켬/끔과 확인 주기(일). 파일 목록만 조회한다."""
    _require_admin(user)
    _check_write_request(request)
    workspace = key.strip().lower()
    try:
        detail = supervisor_admin.set_file_recheck(
            workspace,
            body.enabled,
            body.freshnessDays,
            supervisor_admin.Actor(user.email, body.reason),
        )
    except supervisor_admin.AdminRefused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except workspace_store.WorkspaceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    _audit_event(
        actor=user.email,
        category="workspace",
        action="archiver_file_recheck",
        target_type="workspace",
        target_id=workspace,
        workspace=workspace,
        outcome="succeeded",
        metadata={
            "enabled": body.enabled,
            "freshnessDays": body.freshnessDays,
            "reason": body.reason,
        },
    )
    return detail


@app.put("/api/workspaces/{key}/archiver/backfill/{job_id}/cancel")
def put_archiver_backfill_cancel(
    key: str,
    job_id: int,
    body: BackfillCancelBody,
    request: Request,
    user: User,
) -> dict:
    """아직 시작하지 않은 요청만 거둔다."""
    _require_admin(user)
    _check_write_request(request)
    workspace = key.strip().lower()
    try:
        detail = supervisor_admin.cancel_backfill(
            workspace,
            job_id,
            supervisor_admin.Actor(user.email, body.reason),
        )
    except supervisor_admin.AdminRefused as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except workspace_store.WorkspaceStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    _audit_event(
        actor=user.email,
        category="workspace",
        action="archiver_backfill_cancel",
        target_type="job",
        target_id=str(job_id),
        workspace=workspace,
        outcome="succeeded",
        metadata={"reason": body.reason},
    )
    return detail


# ---------------------------------------------------------------------------
# 콘솔 사용자 관리 — admin 전용
# ---------------------------------------------------------------------------


@app.get("/api/console-users")
def console_users(user: User) -> dict:
    _require_admin(user)
    try:
        rows = account_store.list_users()
    except account_store.AccountStoreError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    return {"users": rows, "roles": list(ROLES)}


@app.put("/api/console-users")
def put_console_user(
    body: ConsoleAccountBody,
    request: Request,
    user: User,
    auth: Annotated[Authenticator, Depends(authenticator)],
) -> dict:
    _require_admin(user)
    _check_write_request(request)
    try:
        account_store.save_user(
            actor_email=user.email,
            email=body.email,
            name=body.name,
            role=body.role,
            active=body.active,
            workspaces=body.workspaces,
            password=body.password,
        )
        auth.reload()
    except account_store.AccountStoreError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    except AuthConfigurationError as e:
        logger.error("콘솔 사용자 저장 후 인증 계정 재조회 실패: %s", e)
        raise HTTPException(
            status_code=503,
            detail="계정은 저장됐지만 현재 프로세스에 다시 읽지 못했습니다. 콘솔을 재시작해 주세요.",
        ) from e
    logger.warning(
        "콘솔 사용자 변경 — actor=%s target=%s role=%s active=%s",
        user.email,
        body.email.strip().lower(),
        body.role,
        body.active,
    )
    _audit_event(
        actor=user.email,
        category="console-user",
        action="save",
        target_type="console-user",
        target_id=body.email.strip().lower(),
        outcome="succeeded",
        metadata={"role": body.role, "active": body.active},
    )
    return {"ok": True}


class LlmSecretBody(BaseModel):
    provider: str
    key: str = Field(default="", max_length=400)
    enabled: bool = True


@app.get("/api/llm-secrets")
def get_llm_secrets(user: User) -> dict:
    """LLM 키 상태. **가린 값만 나간다 — 복호화해서 돌려주는 길은 없다.**"""
    _require_admin(user)
    try:
        return {"secrets": llm_secret_store.list_secrets()}
    except workspace_store.WorkspaceStoreError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e


@app.put("/api/llm-secrets")
def put_llm_secret(body: LlmSecretBody, request: Request, user: User) -> dict:
    """키를 등록·교체하거나 사용을 중지한다.

    삭제는 없다. 지우면 언제 무엇을 쓰고 있었는지가 사라진다.
    """
    _require_admin(user)
    _check_write_request(request)
    try:
        if body.key.strip():
            llm_secret_store.save_secret(body.provider, body.key, actor=user.email)
        else:
            llm_secret_store.set_enabled(body.provider, body.enabled, actor=user.email)
        secrets = llm_secret_store.list_secrets()
    except workspace_store.WorkspaceStoreError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    # 키 값은 절대 로그에 남기지 않는다. 무엇을 했는지만 남긴다.
    logger.warning(
        "LLM 키 변경 — actor=%s provider=%s action=%s",
        user.email,
        body.provider,
        "rotate" if body.key.strip() else ("enable" if body.enabled else "disable"),
    )
    _audit_event(
        actor=user.email,
        category="llm",
        action="rotate" if body.key.strip() else "state-change",
        target_type="llm-provider",
        target_id=body.provider,
        outcome="succeeded",
        metadata={"enabled": body.enabled},
    )
    return {"secrets": secrets}


@app.get("/api/health-report")
def health_report(user: User) -> dict:
    """헬스 체크 — 봇이 "돌고는 있는데 제 일을 못 하는" 상태를 드러낸다.

    아래 `/api/health` 는 프로세스가 살아 있는지만 답하는 무인증 확인용이고,
    이쪽은 수집·답변 품질·명령 정합·피드백까지 본다. 담당자에게는 자기 워크스페이스
    몫만 보인다 — 범위는 `health.report` 안에서 거른다(합계가 섞이지 않게).
    """
    _require_developer(user)
    return health.report(
        allowed=None if user.all_workspaces else user.workspaces,
        store=store(),
        # 신고 본문에는 업무 내용이 들어 있다. 관리자에게만 보낸다.
        include_text=user.role == "admin",
    )


class FeedbackHandledBody(BaseModel):
    note: str = Field(default="", max_length=500)


@app.put("/api/health-report/feedback/{event_id}/handled")
def mark_feedback_handled(
    event_id: str,
    body: FeedbackHandledBody,
    request: Request,
    user: User,
) -> dict:
    """신고를 처리했다고 표시한다.

    신고가 봇에 반영됐는지 아무도 알 수 없던 것이 문제였다. 정정을 받아도 누가
    무엇을 고쳤는지 남는 곳이 없어, 같은 신고를 두 번 보거나 아무도 안 봤다.

    **신고를 고치거나 지우지 않는다.** 같은 append-only 로그에 한 줄을 더 쌓는다.
    """
    _require_admin(user)
    _check_write_request(request)
    if not re.fullmatch(r"[0-9a-f]{12}", event_id):
        raise HTTPException(status_code=422, detail="피드백 식별자가 올바르지 않습니다.")
    try:
        FeedbackLog(reader.qa_log_dir()).resolve(
            target=event_id,
            actor=user.email,
            note=body.note,
        )
    except OSError as e:
        logger.exception("피드백 처리 표시 실패")
        raise HTTPException(status_code=500, detail="처리 표시를 남기지 못했습니다.") from e
    logger.warning("피드백 처리 표시 — actor=%s event=%s", user.email, event_id)
    _audit_event(
        actor=user.email,
        category="feedback",
        action="handled",
        target_type="feedback",
        target_id=event_id,
        outcome="succeeded",
    )
    return health.report(
        allowed=None if user.all_workspaces else user.workspaces,
        store=store(),
        include_text=user.role == "admin",
    )


@app.get("/api/service-logs")
def service_log_entries(
    user: User,
    level: Annotated[str, Query(pattern="^(info|warning|error)$")] = "info",
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> dict:
    _require_developer(user)
    try:
        entries = service_logs.read(level=level, limit=limit)
    except service_logs.ServiceLogError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    return {"level": level.lower(), "entries": entries}


# ---------------------------------------------------------------------------
# 배치 관리 — admin 전용, 고정된 TYBot 타이머만
# ---------------------------------------------------------------------------


@app.get("/api/timers")
def timers(user: User) -> dict:
    _require_admin(user)
    try:
        return {"timers": timer_manager.snapshot()}
    except timer_manager.TimerManagerError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e


@app.put("/api/timers/action")
def timer_action(body: TimerActionBody, request: Request, user: User) -> dict:
    _require_admin(user)
    _check_write_request(request)
    try:
        rows = timer_manager.apply(body.unit, body.action, body.preset)
    except timer_manager.TimerManagerError as e:
        try:
            timer_manager.audit(
                user.display(), user.email, body.unit, body.action, body.preset, "failed"
            )
        except OSError:
            logger.exception("배치 작업 실패 감사 로그 기록 실패")
        raise HTTPException(status_code=422, detail=str(e)) from e
    try:
        timer_manager.audit(
            user.display(), user.email, body.unit, body.action, body.preset, "applied"
        )
    except OSError:
        logger.exception("배치 작업 감사 로그 기록 실패")
    logger.warning(
        "배치 작업 변경 — actor=%s unit=%s action=%s preset=%s",
        user.email,
        body.unit,
        body.action,
        body.preset,
    )
    _audit_event(
        actor=user.email,
        category="timer",
        action=body.action,
        target_type="systemd-timer",
        target_id=body.unit,
        outcome="succeeded",
        metadata={"preset": body.preset},
    )
    return {"timers": rows}


# ---------------------------------------------------------------------------
# 배포 관리 — admin은 요청만 만들고 root path 유닛이 update.sh를 실행한다
# ---------------------------------------------------------------------------


@app.get("/api/deployment")
def deployment(user: User) -> dict:
    _require_developer(user)
    return deploy_request.console_status()


class DirectDeployBody(BaseModel):
    """`bot` = 봇 배포(봇·콘솔 재시작), `console` = 콘솔 배포(콘솔만 재시작).

    콘솔 배포는 바뀐 파일이 전부 콘솔 전용일 때만 서버가 진행한다
    (`scripts/deploy_scope.py`). 봇 코드가 섞여 있으면 운영을 바꾸지 않고 거절한다.
    """

    scope: Literal["bot", "console"] = "bot"


@app.put("/api/deployment/request")
def request_deployment(request: Request, user: User, body: DirectDeployBody | None = None) -> dict:
    """관리자의 직접 배포. 승인 절차를 거치지 않는다.

    승인 절차는 **개발자가 올린 코드를 다른 사람이 본다**는 데 뜻이 있다.
    서버에 root 로 들어가 `update.sh` 를 칠 수 있는 관리자에게 같은 절차를
    강제하면, 콘솔을 놔두고 SSH 로 도는 길만 열린다 — 그쪽은 기록도 안 남는다.
    막는 대신 남긴다: 실행자를 배포 상태와 감사 로그에 기록한다.

    개발자(role=developer)는 여전히 요청→승인을 거친다.
    """
    _require_admin(user)
    _check_write_request(request)
    try:
        scope = "console" if body is not None and body.scope == "console" else "all"
        result = deploy_request.request_deploy(
            user.email,
            note="관리자 직접 배포(콘솔만)" if scope == "console" else "관리자 직접 배포",
            scope=scope,
        )
    except OSError as e:
        logger.exception("배포 요청 파일 기록 실패")
        raise HTTPException(status_code=500, detail="배포 요청을 기록하지 못했습니다.") from e
    if not result.get("ok"):
        raise HTTPException(status_code=409, detail=str(result.get("reason") or "배포 요청 거절"))
    logger.warning("관리자 직접 배포 — actor=%s scope=%s (승인 절차 없음)", user.email, scope)
    _audit_event(
        actor=user.email,
        category="deployment",
        action="direct-deploy-console" if scope == "console" else "direct-deploy",
        target_type="deployment",
        target_id=str(result.get("request_id") or "current"),
        outcome="requested",
        metadata={"scope": scope},
    )
    return deploy_request.console_status()


def _deploy_request_response(row: dict) -> dict:
    return {
        "id": row["id"],
        "workspace": row["workspace"],
        "workspaceLabel": row["workspace_label"],
        "requester": row["requester"],
        "requestedAt": row["requested_at"],
        "repo": row["repo"],
        "branch": row["branch"],
        "commit": row["commit_sha"],
        "commitTitle": row["commit_title"],
        "author": row["author"],
        "fastForward": row["fast_forward"],
        "filesChanged": row.get("files") or [],
        "checks": row.get("checks") or [],
        "state": row["state"],
        "approvalExpiresAt": row.get("approval_expires_at"),
        "approver": row.get("approver"),
        "decidedAt": row.get("decided_at"),
    }


@app.get("/api/deploy-requests")
def get_deploy_requests(user: User) -> dict:
    _require_developer(user)
    try:
        rows = deploy_approval_store.list_requests(
            None if user.all_workspaces else set(user.workspaces)
        )
    except deploy_approval_store.DeployApprovalError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    return {"requests": [_deploy_request_response(row) for row in rows]}


@app.put("/api/deploy-requests")
def create_deploy_request(body: DeployRequestBody, request: Request, user: User) -> dict:
    _require_developer(user)
    _check_write_request(request)
    if not user.all_workspaces and not user.may_see(body.workspace):
        raise HTTPException(
            status_code=403, detail="담당 워크스페이스만 배포를 요청할 수 있습니다."
        )
    try:
        request_id = deploy_approval_store.create_request(
            workspace=body.workspace,
            requester=user.email,
            reason=body.reason,
        )
        rows = deploy_approval_store.list_requests(
            None if user.all_workspaces else set(user.workspaces)
        )
    except deploy_approval_store.DeployApprovalError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    logger.warning(
        "배포 승인 요청 등록 — actor=%s workspace=%s request=%s",
        user.email,
        body.workspace,
        request_id,
    )
    _audit_event(
        actor=user.email,
        category="deployment",
        action="request",
        target_type="deploy-request",
        target_id=str(request_id),
        workspace=body.workspace,
        outcome="requested",
    )
    return {"requests": [_deploy_request_response(row) for row in rows]}


@app.put("/api/deploy-requests/{request_id}/decision")
def decide_deploy_request(
    request_id: int,
    body: DeployDecisionBody,
    request: Request,
    user: User,
) -> dict:
    _require_admin(user)
    _check_write_request(request)
    try:
        decision = deploy_approval_store.decide_request(
            request_id=request_id,
            approver=user.email,
            decision=body.decision,
            note=body.note,
            # 위와 같은 이유. 반려는 누구나 자기 것을 할 수 있고, 승인만 관리자
            # 예외다.
            allow_self=user.is_admin,
        )
        if decision["approved"]:
            result = deploy_request.request_deploy(
                user.email,
                note=f"승인된 배포 요청 #{request_id}",
                approval_id=request_id,
            )
            if not result.get("ok"):
                deploy_approval_store.restore_awaiting(request_id)
                raise deploy_approval_store.DeployApprovalError(
                    str(result.get("reason") or "배포 실행 요청을 만들지 못했습니다.")
                )
        rows = deploy_approval_store.list_requests(None)
    except deploy_approval_store.DeployApprovalError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    logger.warning(
        "배포 요청 결정 — actor=%s request=%s decision=%s",
        user.email,
        request_id,
        body.decision,
    )
    _audit_event(
        actor=user.email,
        category="deployment",
        action=body.decision,
        target_type="deploy-request",
        target_id=str(request_id),
        outcome="succeeded",
    )
    return {"requests": [_deploy_request_response(row) for row in rows]}


#: 이 프로세스가 뜬 시각. 재시작 때마다 새로 잡힌다.
_STARTED_AT = datetime.now(KST).isoformat(timespec="seconds")


def _deployed_commit() -> str:
    """이 프로세스가 돌리는 **배포 커밋**. 못 읽으면 빈 문자열.

    빈 값을 「최신」 으로 읽으면 안 된다 — 모르는 것과 맞는 것은 다르다.
    """
    base = os.getenv("TYBOT_APP_DIR", "").strip() or "/opt/tybot"
    try:
        return (Path(base) / ".deployed-commit").read_text(encoding="utf-8").strip()[:7]
    except OSError:
        return ""


@app.get("/api/health")
def health_probe() -> dict:
    """인증 없이 열어 두는 확인용 엔드포인트. 상태만 알려 주고 내용은 담지 않는다.

    **무엇이 응답하고 있는지**를 함께 말한다.

    2026-10-12 에 nginx 가 손으로 띄운 5일 된 프로세스를 가리키고 있었다. 배포는
    성공으로 끝났고 파일도 새것이었는데 화면은 옛 코드였다. 아무 오류도 안 났고,
    찾는 데 서버에 들어가 `ps` 를 봐야 했다.

    응답한 프로세스가 자기 커밋·기동 시각·PID 를 말하면 그 한 번이 필요 없다.
    시크릿은 아니다 — 커밋 해시는 공개 저장소 좌표이고, PID 는 그 호스트 안의 값이다.
    """
    return {
        "ok": True,
        "at": datetime.now(KST).isoformat(timespec="seconds"),
        "deployedCommit": _deployed_commit(),
        "startedAt": _STARTED_AT,
        "pid": os.getpid(),
    }


# ---------------------------------------------------------------------------
# Slack 앱 매니페스트 — 저장소 파일을 그대로 내려보낸다
# ---------------------------------------------------------------------------

# 경로는 `reader` 가 갖는다. 이 모듈을 import 하면 FastAPI 가 따라오는데,
# 헬스 체크는 콘솔이 없는 서버에서도 매니페스트를 읽어야 한다.
manifest_path = reader.manifest_path


@app.get("/api/manifest")
def manifest(user: User) -> dict:
    """설치 안내 화면이 보여줄 매니페스트를 **파일에서 직접** 읽어 준다.

    예전에는 같은 내용이 화면 코드(`SetupGuide.tsx`)에 상수로 박혀 있었다. 기능을 더해
    스코프나 이벤트가 늘 때마다 두 곳을 함께 고쳐야 했고, 한쪽만 고치면 **이 화면을 보고
    만든 앱에 권한이 빠져 봇이 오류 없이 반쪽만 동작했다.** 파일 하나를 진실로 삼는다.

    내용에 시크릿은 없다(설치 템플릿). 그래도 스코프 구성이 드러나므로 로그인은 요구한다.
    """
    _require_developer(user)
    path = manifest_path()
    try:
        content = path.read_text(encoding="utf-8")
    except OSError as e:
        logger.error("매니페스트를 읽지 못했습니다: %s (%s)", path, e)
        raise HTTPException(
            status_code=503,
            detail=(
                "매니페스트 파일을 읽지 못했습니다. 저장소의 "
                "docs/pilot/slack-app-manifest.yaml 이 배포본에 포함됐는지 확인하세요."
            ),
        ) from e

    stat = path.stat()
    return {
        "content": content,
        "path": str(path),
        # 화면에서 '언제 것인지' 를 보여주면, 배포가 안 된 상태를 사람이 바로 알아챈다.
        "updated_at": datetime.fromtimestamp(stat.st_mtime, KST).isoformat(timespec="seconds"),
        "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest()[:12],
    }


# ---------------------------------------------------------------------------
# 원문 열람 기록 — 콘솔에서 지울 수 없어야 한다
# ---------------------------------------------------------------------------


def audit_path() -> Path:
    return reader.qa_log_dir() / "archive-read.jsonl"


def record_read(user: ConsoleUser, path: str) -> None:
    """append only. 기록 실패는 로그로 남기되 열람을 막지는 않는다."""
    entry = {
        "at": datetime.now(KST).isoformat(timespec="seconds"),
        "actor": user.display(),
        "email": user.email,
        "path": path,
    }
    try:
        target = audit_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as e:
        logger.error("원문 열람 기록 실패 (%s): %s", path, e)
    logger.info("원문 열람 — %s (%s) %s", user.display(), user.email, path)
    _audit_event(
        actor=user.email,
        category="archive",
        action="read",
        target_type="document",
        target_id=path,
        outcome="succeeded",
    )


def read_audit_entries(limit: int = 100) -> list[dict]:
    try:
        lines = audit_path().read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out: list[dict] = []
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------------------
# 정적 파일 — 빌드된 콘솔 화면을 같은 프로세스에서 서빙한다(선택)
# ---------------------------------------------------------------------------


def mount_frontend() -> None:
    """`CONSOLE_DIST` 가 가리키는 폴더를 `/` 에 붙인다.

    별도 웹서버를 두지 않아도 되게 하는 편의 기능이다. 값이 없으면 API 만 돈다.
    """
    dist = os.getenv("CONSOLE_DIST")
    if not dist:
        return
    root = Path(dist)
    if not (root / "index.html").exists():
        logger.warning("CONSOLE_DIST 에 index.html 이 없습니다: %s", root)
        return

    from fastapi.staticfiles import StaticFiles

    app.mount("/", StaticFiles(directory=str(root), html=True), name="console")
    logger.info("콘솔 화면을 함께 서빙합니다: %s", root)


@app.exception_handler(AuthError)
def _auth_error(_request, exc: AuthError) -> JSONResponse:
    return JSONResponse(status_code=401, content={"detail": str(exc)})


# ===========================================================================
# 채널 관리 — 담당자를 한 화면에서 정한다
# ===========================================================================
#
# 설계: docs/design/console-channel-admin.md
#
# 옛날에 만든 채널은 담당자가 없어 `/채널 수정` 이 안 된다. 담당자가 없으면 검토자도
# 못 정하고, 그러면 요약 검토 DM도 안 간다. Slack 에서 채널마다 명령을 치게 하면
# 수십 개를 하나씩 돌아야 해서 아무도 안 한다.
@app.get("/api/channels")
def channel_admin_rows(user: User, period: int | None = None) -> dict:
    """채널 표. 관리자만 본다 — 채널 목록 자체가 조직 구조를 드러낸다(원칙 3).

    `period`(7·30)를 주면 수집량·답변 수를 최근 그 일수로 센다. 없으면 전체.
    """
    _require_admin(user)
    if period is not None and period not in channel_admin.PERIODS:
        raise HTTPException(status_code=422, detail="period 는 7 또는 30 입니다.")
    try:
        rows, totals = channel_admin.snapshot(period=period)
    except Exception as exc:  # 어느 조각이 없는지 사람에게 말한다
        raise HTTPException(
            status_code=503,
            detail=f"채널 목록을 만들지 못했습니다: {exc}",
        ) from exc
    return {
        "summary": totals,
        "rows": [row.to_json() for row in rows],
        "period": period,
        # 담당자로 고를 수 있는 사람. 아무 문자열이나 받으면 오타가 그대로 저장되고,
        # 그 채널은 계속 아무도 못 고친다.
        "candidates": channel_admin.owner_candidates(),
    }


@app.post("/api/channels/owner")
def set_channel_owner(body: ChannelOwnerBody, request: Request, user: User) -> dict:
    _require_admin(user)
    _check_write_request(request)

    targets: list[tuple[str, str, str]] = []
    names = channel_admin.channel_names()
    for raw in body.channels:
        workspace, _, channel_id = str(raw).partition(":")
        if not workspace or not channel_id:
            raise HTTPException(status_code=422, detail=f"채널 형식이 올바르지 않습니다: {raw}")
        targets.append((workspace, channel_id, names.get((workspace, channel_id), channel_id)))

    if not channel_admin.is_known_user(body.owner):
        raise HTTPException(
            status_code=422,
            detail="사번과 연결된 Slack 사용자만 담당자로 지정할 수 있습니다.",
        )

    try:
        result = channel_admin.assign_owner(
            channel_admin.owner_store(),
            targets,
            body.owner,
            actor=user.email,
            overwrite=body.overwrite,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:  # 잠금 충돌 등
        _audit_event(
            actor=user.email,
            category="channel",
            action="set-owner",
            target_type="channel",
            target_id=str(len(targets)),
            outcome="failed",
        )
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    _audit_event(
        actor=user.email,
        category="channel",
        action="set-owner",
        target_type="channel",
        target_id=body.owner,
        outcome="succeeded",
        metadata={
            "changed": len(result.changed),
            "skipped": len(result.skipped),
            "overwrite": body.overwrite,
        },
    )
    rows, totals = channel_admin.snapshot()
    return {
        "result": result.to_json(),
        "summary": totals,
        "rows": [row.to_json() for row in rows],
    }


@app.get("/api/channels/collection-jobs/latest")
def latest_channel_collection_job(user: User) -> dict:
    _require_admin(user)
    return {"job": collection_jobs.latest()}


@app.post("/api/channels/collection-jobs", status_code=202)
def start_channel_collection_job(
    body: ChannelCollectionJobBody, request: Request, user: User
) -> dict:
    """선택한 실제 채널에 대해 파일 또는 과거 전체 수집을 시작한다."""
    _require_admin(user)
    _check_write_request(request)

    rows, _totals = channel_admin.snapshot()
    known = {(row.workspace, row.channel_id) for row in rows if row.workspace and row.channel_id}
    targets: list[tuple[str, str]] = []
    for raw in body.channels:
        workspace, separator, channel_id = str(raw).partition(":")
        target = (workspace, channel_id)
        if not separator or target not in known:
            raise HTTPException(status_code=422, detail=f"관리 대상이 아닌 채널입니다: {raw}")
        targets.append(target)

    try:
        job = collection_jobs.start(body.mode, targets, actor=user.email)
    except collection_jobs.CollectionJobError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    _audit_event(
        actor=user.email,
        category="collection",
        action="channel-files" if body.mode == "files" else "channel-history",
        target_type="channel",
        target_id=str(job["id"]),
        outcome="requested",
        metadata={"target_count": len(set(targets))},
    )
    return {"job": job}


@app.get("/api/channels/review-jobs/latest")
def latest_channel_review_job(user: User) -> dict:
    _require_admin(user)
    return {"job": review_jobs.latest()}


@app.post("/api/channels/review-jobs", status_code=202)
def start_channel_review_job(body: ChannelReviewJobBody, request: Request, user: User) -> dict:
    """선택한 채널들의 예약 시각을 우회해 요약 검토를 실행한다."""
    _require_admin(user)
    _check_write_request(request)

    picked = body.targets()
    if not picked:
        raise HTTPException(status_code=422, detail="실행할 채널을 선택하세요.")
    rows, _totals = channel_admin.snapshot()
    index = {(row.workspace, row.channel_id): row for row in rows}
    targets: list[tuple[str, str]] = []
    for value in picked:
        workspace, separator, channel_id = value.partition(":")
        target = index.get((workspace, channel_id))
        if not separator or target is None:
            raise HTTPException(status_code=422, detail=f"관리 대상이 아닌 채널입니다: {value}")
        # 후보만 만드는 회차는 검토자가 없어도 돈다 — 그게 이 모드의 목적이다.
        # 검토자 지정은 채널마다 업무 협의라 몇 주가 걸리고, 그동안 생성까지
        # 멈춰 있을 이유가 없다(B-62).
        if not target.reviewers and not body.generateOnly:
            raise HTTPException(
                status_code=422,
                detail=f"활성 요약 검토자가 없는 채널입니다: {target.channel or value}",
            )
        targets.append((workspace, channel_id))
    try:
        job = review_jobs.start(
            targets,
            actor=user.email,
            resend=body.resend,
            backfill=body.backfill,
            since=body.since,
            rounds=body.rounds,
            resume=body.resume,
            estimate=body.estimate,
            deliver_only=body.deliverOnly,
            generate_only=body.generateOnly,
        )
    except review_jobs.ReviewJobError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    _audit_event(
        actor=user.email,
        category="review",
        action=(
            "generate-only"
            if body.generateOnly
            else "backfill"
            if body.backfill
            else "redeliver"
            if body.deliverOnly
            else "send-now"
        ),
        target_type="channel",
        target_id=",".join(f"{ws}:{ch}" for ws, ch in targets),
        outcome="requested",
        metadata={
            "target_count": len(targets),
            "resend": body.resend,
            "backfill": body.backfill,
            "since": body.since,
            "estimate": body.estimate,
            "generate_only": body.generateOnly,
        },
    )
    return {"job": job}


# [라이선스 현황 추가] 라우트는 license_routes.py 에 있다. 이 파일을 덜 고치려고 등록만 여기서 한다.
from . import license_routes  # noqa: E402 - 위 함수들이 정의된 뒤에 불러야 한다

app.include_router(license_routes.router)

# [봇 관리] 라우트는 bot_routes.py 에 있다. 같은 이유로 등록만 여기서 한다.
from . import bot_routes  # noqa: E402 - 위 함수들이 정의된 뒤에 불러야 한다

app.include_router(bot_routes.router)

# B-81 image safety decisions are isolated from the read-only status route.
from . import image_description_clearance_routes  # noqa: E402

image_description_clearance_router = image_description_clearance_routes.build_router(
    current_user=current_user,
    require_admin=_require_admin,
    check_write_request=_check_write_request,
    audit_event=_audit_event,
)
app.include_router(image_description_clearance_router)

# B-81 정책 변경도 같은 이유로 분리한다. 읽기 전용 상태 라우트와 한 파일에 두면
# 쓰기 보호를 한 군데 빠뜨렸을 때 읽기 경로를 보며 검사한다고 믿게 된다.
from . import image_description_policy_routes  # noqa: E402

image_description_policy_router = image_description_policy_routes.build_router(
    current_user=current_user,
    require_admin=_require_admin,
    check_write_request=_check_write_request,
    audit_event=_audit_event,
)
app.include_router(image_description_policy_router)

# B-101 비용 가드가 끈 Vision 무료 카탈로그를 콘솔에서 다시 켠다(전체 워크스페이스 관리자).
from . import image_catalog_reverify  # noqa: E402

image_catalog_reverify_router = image_catalog_reverify.build_router(
    current_user=current_user,
    require_admin=_require_admin,
    check_write_request=_check_write_request,
    audit_event=_audit_event,
)
app.include_router(image_catalog_reverify_router)

# B-80 PDF 쪽 Vision 전사 — 정책·요금표·예산과 현황. 정산 근거(요금표)를 콘솔에서 고친다.
from . import pdf_vision_routes  # noqa: E402

pdf_vision_router = pdf_vision_routes.build_router(
    current_user=current_user,
    require_admin=_require_admin,
    check_write_request=_check_write_request,
    audit_event=_audit_event,
)
app.include_router(pdf_vision_router)

# 사람이 남긴 사실 정정(2026-11-20) — 원문 권한자 모두에게 보이므로 관리자가 보고 철회한다.
from . import fact_correction_routes  # noqa: E402

fact_correction_router = fact_correction_routes.build_router(
    current_user=current_user,
    require_admin=_require_admin,
    check_write_request=_check_write_request,
    audit_event=_audit_event,
)
app.include_router(fact_correction_router)

# B-81 Vision provider API 키는 전용 DB에 암호화하고 mask만 조회한다.
from . import image_description_secret_routes  # noqa: E402

image_description_secret_router = image_description_secret_routes.build_router(
    current_user=current_user,
    require_admin=_require_admin,
    check_write_request=_check_write_request,
    audit_event=_audit_event,
)
app.include_router(image_description_secret_router)

# B-12 임베딩 색인 운영(모델 등록·워크스페이스 승인·현황). 쓰기 보호와 감사는
# 이미지 설명 정책과 같은 방식으로 주입한다 — 순환 import 를 피한다.
from . import embedding_routes  # noqa: E402

embedding_router = embedding_routes.build_router(
    current_user=current_user,
    require_admin=_require_admin,
    check_write_request=_check_write_request,
    audit_event=_audit_event,
)
app.include_router(embedding_router)

# B-89 후속: 변환 런타임 정책(rhwp 앱 ID·야간 재점검 숫자)의 DB 정본. admin 전용,
# 저장은 전체 워크스페이스 관리자만. 같은 방식으로 의존성을 주입한다.
from . import conversion_policy_routes  # noqa: E402

conversion_policy_router = conversion_policy_routes.build_router(
    current_user=current_user,
    require_admin=_require_admin,
    check_write_request=_check_write_request,
    audit_event=_audit_event,
)
app.include_router(conversion_policy_router)

# B-107 2단계: 자동 요약 실행 이력·예산 풀·소급 큐. 소급은 견적 → 큐에 넣기, 실행은 밤 타이머.
from . import digest_ops_routes  # noqa: E402

app.include_router(
    digest_ops_routes.build_router(
        current_user=current_user,
        require_admin=_require_admin,
        check_write_request=_check_write_request,
        audit_event=_audit_event,
    )
)

# B-109: 조직장 자동 보고 — 정책(켜짐·시각)과 전달 현황. 전체 관리자만.
from . import org_report_routes  # noqa: E402

app.include_router(
    org_report_routes.build_router(
        current_user=current_user,
        require_admin=_require_admin,
        check_write_request=_check_write_request,
        audit_event=_audit_event,
    )
)

# B-110: VIPBot 관점 보고(CEO·CFO·본부장) — 관점 켜기·받는 사람 지정. 전체 관리자만.
from . import perspective_report_routes  # noqa: E402

app.include_router(
    perspective_report_routes.build_router(
        current_user=current_user,
        require_admin=_require_admin,
        check_write_request=_check_write_request,
        audit_event=_audit_event,
    )
)

# B-105 2단계: 봇 profile 판 원장·적용·되돌리기·런타임 반영 상태. 쓰기는 전체 관리자만.
from . import bot_repository_routes  # noqa: E402

app.include_router(bot_repository_routes.build_router(
    current_user=current_user, check_write_request=_check_write_request, audit_event=_audit_event,
))

from . import bot_profile_routes  # noqa: E402

app.include_router(
    bot_profile_routes.build_router(
        current_user=current_user,
        require_admin=_require_admin,
        check_write_request=_check_write_request,
        audit_event=_audit_event,
    )
)

# B-93 2단계: 채널×일 검색 다이제스트 현황·분량 미리보기·소급. 본문은 내보내지 않는다.
from . import channel_digest_routes  # noqa: E402

app.include_router(
    channel_digest_routes.build_router(
        current_user=current_user,
        require_admin=_require_admin,
        check_write_request=_check_write_request,
        audit_event=_audit_event,
    )
)

# F: 주별 답변 품질 지표 — 결말 비율·근거 0건·전문 봇 실패·길잡이·피드백 수. 본문 없음.
from . import quality_routes  # noqa: E402

app.include_router(
    quality_routes.build_router(
        current_user=current_user,
        require_admin=_require_admin,
        qa_dir=reader.qa_log_dir,
        vip_qa_dir=reader.vip_qa_log_dir,
    )
)

# 사용자 목록 · 봇 사용 권한(vipbot 등). admin 전용.
from . import user_access_routes  # noqa: E402

user_access_router = user_access_routes.build_router(
    current_user=current_user,
    require_admin=_require_admin,
    check_write_request=_check_write_request,
    audit_event=_audit_event,
    reload_accounts=lambda: authenticator().reload(),
)
app.include_router(user_access_router)

# 정적 `/` 마운트는 모든 `/api/*` 라우트보다 반드시 뒤에 둔다. Starlette는 등록
# 순서대로 라우트를 찾으므로 앞에 두면 이후 API가 정적 파일의 404로 가로채진다.
mount_frontend()

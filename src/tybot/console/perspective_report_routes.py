"""콘솔 「관점 보고」 API (B-110 — VIPBot CEO·CFO·본부장·조직장·팀별 중요사항 보고).

CLAUDE.md 「운영 기능은 콘솔에」 — 누가 CEO·CFO 인지, 어느 관점을 켤지를 서버 SQL 로만 정하면
아무도 못 켠다. 시각·요일은 조직장 보고 정책(`/api/org-reports/policy`)을 따른다.

- **전체 워크스페이스 관리자만.** 바꾸기는 사유와 함께 감사 기록에 남는다
- 기본은 꺼짐. 켜도 받는 사람이 **VIPBot 사용 권한**이 없으면 보내지 않는다 — 그 상태를
  사번별 판정 코드로 보인다(이름은 싣지 않는다)
- 보고 목록·재전송은 조직장 보고 화면을 그대로 쓴다(`orgCode` 가 `view:…`)
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .auth import ConsoleUser
from .org_report_routes import _iso, _master

logger = logging.getLogger(__name__)

EMP_NO_MAX = 20


class PolicyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    kinds: list[str] = Field(min_length=1, max_length=2)
    reason: str = Field(min_length=1, max_length=500)


class RecipientsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    empNos: list[str] = Field(max_length=EMP_NO_MAX)
    reason: str = Field(min_length=1, max_length=500)


def build_router(
    *,
    current_user: Callable,
    require_admin: Callable[[ConsoleUser], None],
    check_write_request: Callable[[Request], None],
    audit_event: Callable[..., None],
    connect: Callable | None = None,
) -> APIRouter:
    from .. import bot_access
    from ..exec_team_report import SECTION_TITLES  # digest 섹션 + 팀별 「비고」
    from ..perspective_report import PERSPECTIVES, org_names

    router = APIRouter()
    user_dependency = Depends(current_user)
    open_db = connect or _master

    def _full_admin(user: ConsoleUser) -> None:
        require_admin(user)
        if not user.all_workspaces:
            raise HTTPException(
                status_code=403, detail="전체 워크스페이스 관리자만 볼 수 있습니다."
            )

    def _audit(user: ConsoleUser, action: str, target: str, metadata: dict) -> None:
        try:
            audit_event(
                actor=user.email,
                category="operations",
                action=action,
                target_type="perspective_report",
                target_id=target,
                outcome="succeeded",
                metadata=metadata,
            )
        except Exception:  # noqa: BLE001 - 감사 실패가 변경을 되돌리지는 못한다
            logger.warning("관점 보고 감사 기록 실패 action=%s target=%s", action, target)

    @router.get("/api/perspective-reports")
    def overview(user: ConsoleUser = user_dependency) -> dict:
        """관점마다 묶는 조직·섹션·정책·받는 사람(사번과 VIPBot 판정 코드)."""
        _full_admin(user)
        with open_db() as conn:
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT perspective, enabled, kinds, updated_by, reason, updated_at"
                        " FROM perspective_policy"
                    )
                    policy = {r["perspective"]: r for r in cur.fetchall()}
                    cur.execute(
                        "SELECT perspective, emp_no FROM perspective_recipient"
                        " ORDER BY perspective, emp_no"
                    )
                    designated: dict[str, list[str]] = {}
                    for r in cur.fetchall():
                        designated.setdefault(r["perspective"], []).append(str(r["emp_no"]))
            except Exception as exc:  # noqa: BLE001 - 스키마 미적용도 화면은 뜬다
                conn.rollback()
                return {"perspectives": [], "error": type(exc).__name__}
            names = org_names(conn, {o for p in PERSPECTIVES.values() for o in p.orgs})
            out = []
            for key, p in PERSPECTIVES.items():
                row = policy.get(key) or {}
                recipients = [
                    {
                        "empNo": emp,
                        "vipbot": bot_access.decide_for_emp(conn, bot="vipbot", emp_no=emp).code,
                    }
                    for emp in designated.get(key, [])
                ]
                out.append(
                    {
                        "key": key,
                        "title": p.title,
                        "perOrg": p.per_org,
                        "designated": p.designated,
                        # exec_teams: 받는 사람 = VIPBot 사용 권한자 전원(지정 목록을 쓰지 않는다)
                        "grantees": p.grantees,
                        # org_head: 조직장 보고 대상 조직 전부(코드 상수가 아니다) · VIPBot 권한 '공통'
                        "dynamic": p.dynamic,
                        # exec_teams: VIP 근거 채널의 전 팀을 팀별 4칸으로(조직 목록이 상수가 아니다)
                        "teams": p.teams,
                        "orgs": [
                            {"code": o, "name": names.get(o, ""), "active": o in names}
                            for o in p.orgs
                        ],
                        "sections": [{"key": s, "title": SECTION_TITLES[s]} for s in p.sections],
                        "enabled": bool(row.get("enabled")),
                        "kinds": list(row.get("kinds") or []),
                        "updatedBy": row.get("updated_by", ""),
                        "reason": row.get("reason", ""),
                        "updatedAt": _iso(row.get("updated_at")),
                        "recipients": recipients,
                    }
                )
        return {"perspectives": out, "error": ""}

    @router.get("/api/perspective-reports/exec-teams/status")
    def exec_teams_status(kind: str, date: str = "", user: ConsoleUser = user_dependency) -> dict:
        """팀별 중요사항 한 기간의 단계별 상태(2026-12-24) — `scripts/diag_exec_teams.py` 와 같은 함수.

        정책·digest 준비(VIP 근거 채널 수량)·보고 행·전달 상태·감시 기록·판정 코드. **읽기만 한다.**
        수량·고정 코드·시각뿐이다 — 이름·사번·Slack ID·채널 이름·본문 없음.
        """
        import datetime as dt
        import os

        from .. import exec_team_watch as watch
        from ..channel_digest import KST
        from ..report_funnel import TIMERS, _vip_workspaces

        _full_admin(user)
        if kind not in ("daily", "weekly"):
            raise HTTPException(status_code=422, detail="kind 는 daily·weekly 입니다.")
        try:
            day = dt.date.fromisoformat(date) if date else None
        except ValueError:
            raise HTTPException(status_code=422, detail="date 는 YYYY-MM-DD 입니다.") from None
        timers = None
        try:
            from . import timer_manager

            timers = {
                row["unit"]: {"enabled": bool(row["enabled"])}
                for row in timer_manager.snapshot()
                if row["unit"] in TIMERS
            }
        except Exception as exc:  # noqa: BLE001 - 타이머를 못 읽어도 나머지 단계는 보인다
            logger.info("팀별 중요사항 상태: 타이머를 읽지 못함 err=%s", type(exc).__name__)
        now = dt.datetime.now(KST)
        start = watch.period_start(kind, now, day)
        archive = os.getenv("ARCHIVE_DIR", "").strip()
        with open_db() as conn:
            got = watch.status(
                conn, archive, kind, start, now, vip_workspaces=_vip_workspaces(), timers=timers
            )
            conn.rollback()
        return got

    @router.put("/api/perspective-reports/{key}/policy")
    def put_policy(
        key: str, body: PolicyBody, request: Request, user: ConsoleUser = user_dependency
    ) -> dict:
        _full_admin(user)
        check_write_request(request)
        if key not in PERSPECTIVES:
            raise HTTPException(status_code=404, detail="없는 관점입니다.")
        kinds = sorted(set(body.kinds))
        if not set(kinds) <= {"daily", "weekly"}:
            raise HTTPException(status_code=422, detail="종류는 daily·weekly 만 됩니다.")
        with open_db() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE perspective_policy SET enabled = %s, kinds = %s, updated_by = %s,"
                " reason = %s, updated_at = now() WHERE perspective = %s",
                (body.enabled, kinds, user.email, body.reason, key),
            )
            if cur.rowcount != 1:
                conn.rollback()
                raise HTTPException(
                    status_code=503,
                    detail="관점 정책 행이 없습니다. 서버에 perspective_report_schema.sql 을 적용하세요.",
                )
            conn.commit()
        _audit(
            user,
            "perspective_report_policy",
            key,
            {"enabled": body.enabled, "kinds": kinds, "reason": body.reason[:500]},
        )
        return {"key": key, "enabled": body.enabled, "kinds": kinds}

    @router.put("/api/perspective-reports/{key}/recipients")
    def put_recipients(
        key: str, body: RecipientsBody, request: Request, user: ConsoleUser = user_dependency
    ) -> dict:
        """CEO·CFO 받는 사람을 사번 목록으로 **통째로 바꾼다.**

        본부장·조직장은 '공통' 규칙, 팀별 중요사항은 VIPBot 사용자 전원이라 지정하지 않는다."""
        _full_admin(user)
        check_write_request(request)
        p = PERSPECTIVES.get(key)
        if p is None:
            raise HTTPException(status_code=404, detail="없는 관점입니다.")
        if p.grantees:
            raise HTTPException(
                status_code=422,
                detail="팀별 중요사항은 VIPBot 사용자 전원이 받습니다. 따로 지정하지 않습니다.",
            )
        if not p.designated:
            raise HTTPException(
                status_code=422,
                detail="본부장·조직장 관점은 그 조직 '공통' 인원이 받습니다. 지정하지 않습니다.",
            )
        emp_nos = sorted({e.strip() for e in body.empNos if e.strip()})
        with open_db() as conn:
            with conn.cursor() as cur:
                if emp_nos:
                    cur.execute(
                        "SELECT emp_no FROM employee WHERE emp_no = ANY(%s) AND active", (emp_nos,)
                    )
                    known = {str(r["emp_no"]) for r in cur.fetchall()}
                    unknown = [e for e in emp_nos if e not in known]
                    if unknown:
                        raise HTTPException(
                            status_code=422,
                            detail=f"재직 중인 사번이 아닙니다: {', '.join(unknown)}",
                        )
                cur.execute("DELETE FROM perspective_recipient WHERE perspective = %s", (key,))
                for emp in emp_nos:
                    cur.execute(
                        "INSERT INTO perspective_recipient (perspective, emp_no, updated_by, reason)"
                        " VALUES (%s, %s, %s, %s)",
                        (key, emp, user.email, body.reason),
                    )
            conn.commit()
            status = {
                e: bot_access.decide_for_emp(conn, bot="vipbot", emp_no=e).code for e in emp_nos
            }
        _audit(
            user,
            "perspective_report_recipients",
            key,
            {"empNos": emp_nos, "reason": body.reason[:500]},
        )
        return {"key": key, "recipients": [{"empNo": e, "vipbot": status[e]} for e in emp_nos]}

    return router


__all__ = ["build_router"]

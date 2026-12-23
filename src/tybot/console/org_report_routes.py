"""콘솔 「조직장 보고」 API (B-109).

CLAUDE.md 「운영 기능은 콘솔에」 — 보고 일정을 켜고 끄는 자리가 서버 SQL 뿐이면 아무도
못 켠다. 그래서 정책(켜짐·시각·요일)은 여기서 바꾼다. 타이머는 정책을 읽기만 한다.

- 정책 기본값은 꺼짐. 켜기·끄기·시각 변경은 **전체 워크스페이스 관리자만**, 사유와 함께
  감사 기록에 남는다
- 현황은 **수량만** 보인다(조직 코드·채널 수·항목 수·전달 상태). 보고 본문·받는 사람 이름은
  나가지 않는다 — 본문은 받는 사람마다 권한으로 걸러 DM 으로만 간다
- 조직 보고는 전 워크스페이스를 가로지르므로 조회도 전체 관리자만이다
- 재전송은 **이미 만든 보고를 다시 보낼 차례로 돌리는 것**이다. 모델을 부르지 않고 본문도
  새로 만들지 않는다. 보낼 때 받는 사람의 **그때 권한**으로 다시 거른다(`send_due`).
  이미 받은 사람(`sent`)에게는 다시 보내지 않는다 — 같은 DM 이 두 번 간다
- 시험 발송(`POST /api/org-reports/test-send`)은 지정한 Slack 사용자에게만, 전달 행 없이,
  실제와 같은 권한으로 보낸다. 미리보기(`mode=preview`)로 먼저 센다
"""

from __future__ import annotations

import datetime as dt
import logging
import os
from collections.abc import Callable
from datetime import datetime, time
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .auth import ConsoleUser

logger = logging.getLogger(__name__)


#: 재전송으로 되돌릴 수 있는 전달 상태. `sent`·`queued`·`cancelled` 는 대상이 아니다.
RESENDABLE = ("failed", "empty")


class ResendBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=500)


class PolicyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    localTime: time
    weekday: int | None = Field(default=None, ge=1, le=7)
    #: 일일 보고 요일(ISO, 1=월). 없으면 지금 값 유지(행에 없으면 기본 화~금).
    weekdays: list[int] | None = Field(default=None, min_length=1, max_length=7)
    reason: str = Field(min_length=1, max_length=500)


class TestSendBody(BaseModel):
    """시험 발송 범위 — 무엇을 누구에게 보낼지 전부 명시한다(CLAUDE.md: 비용 드는 동작은 범위 명시)."""

    __test__ = False  # pytest 가 시험 클래스로 모으지 않게
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    workspace: str = Field(min_length=1, max_length=40)
    slackUsers: list[str] = Field(min_length=1, max_length=5)
    kind: Literal["daily", "weekly"]
    #: 없으면 실제 회차와 같은 기간(일일=전날, 주간=끝난 주).
    day: dt.date | None = Field(default=None, alias="date")
    #: 없으면 digest 가 있는 대상 조직 앞 `maxOrgs` 곳.
    orgs: list[str] | None = Field(default=None, max_length=10)
    maxOrgs: int = Field(default=3, ge=1, le=10)
    bots: list[Literal["tybot", "vipbot"]] = Field(default=["tybot", "vipbot"], min_length=1)
    #: VIPBot 보고 종류. exec_teams = 팀별 중요사항(VIP 근거 채널 전 팀, VIPBot 만, `orgs` 없이).
    view: Literal["org_head", "exec_teams"] = "org_head"
    #: preview = 수량·사유만(보내지 않음, LLM 호출 수 추정), send = 실제 DM.
    mode: Literal["preview", "send"]
    reason: str = Field(min_length=1, max_length=500)


def _now() -> datetime:
    from ..channel_digest import KST

    return datetime.now(KST)


def _master():
    import psycopg

    url = os.getenv("DATABASE_URL", "").strip()
    if not url:
        raise HTTPException(status_code=503, detail="DATABASE_URL 이 없습니다.")
    try:
        return psycopg.connect(url, row_factory=psycopg.rows.dict_row)
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="DB 에 접속하지 못했습니다.") from None


def _iso(value) -> str | None:
    return value.isoformat() if hasattr(value, "isoformat") else None


_REPORTS_SQL = """SELECT r.id, r.org_code, r.kind, r.period_start, r.channel_count, r.item_count,
       r.created_at,
       count(d.id) FILTER (WHERE d.status = 'sent') AS sent,
       count(d.id) FILTER (WHERE d.status = 'queued') AS queued,
       count(d.id) FILTER (WHERE d.status = 'empty') AS empty,
       count(d.id) FILTER (WHERE d.status = 'failed') AS failed
  FROM org_report r
  LEFT JOIN org_report_delivery d ON d.report_id = r.id
 GROUP BY r.id
 ORDER BY r.period_start DESC, r.org_code
 LIMIT 200"""


def build_router(
    *,
    current_user: Callable,
    require_admin: Callable[[ConsoleUser], None],
    check_write_request: Callable[[Request], None],
    audit_event: Callable[..., None],
    connect: Callable | None = None,
) -> APIRouter:
    router = APIRouter()
    user_dependency = Depends(current_user)
    open_db = connect or _master

    def _full_admin(user: ConsoleUser) -> None:
        require_admin(user)
        if not user.all_workspaces:
            raise HTTPException(
                status_code=403, detail="전체 워크스페이스 관리자만 볼 수 있습니다."
            )

    @router.get("/api/org-reports/policy")
    def get_policy(user: ConsoleUser = user_dependency) -> dict:
        _full_admin(user)
        from .. import org_report

        with open_db() as conn:
            try:
                # 일일 요일(weekdays)은 2026-12-16 에 더한 열이다. 스키마 적용 전이면 기본 화~금.
                rows = org_report.load_policy(conn)
                with conn.cursor() as cur:
                    cur.execute("SELECT kind, updated_by, reason FROM report_policy")
                    meta = {r["kind"]: r for r in cur.fetchall()}
            except Exception as exc:  # noqa: BLE001 - 스키마 미적용도 화면은 뜬다
                return {"policies": [], "error": type(exc).__name__}
        rows = [{**rows[k], **meta.get(k, {})} for k in sorted(rows)]
        return {
            "error": "",
            "policies": [
                {
                    "kind": r["kind"],
                    "enabled": bool(r["enabled"]),
                    "localTime": r["local_time"].strftime("%H:%M"),
                    "weekday": r["weekday"],
                    "weekdays": (
                        list(org_report.daily_weekdays(r)) if r["kind"] == "daily" else None
                    ),
                    "updatedBy": r.get("updated_by", ""),
                    "reason": r.get("reason", ""),
                    "updatedAt": _iso(r.get("updated_at")),
                }
                for r in rows
            ],
        }

    @router.put("/api/org-reports/policy/{kind}")
    def put_policy(
        kind: str, body: PolicyBody, request: Request, user: ConsoleUser = user_dependency
    ) -> dict:
        _full_admin(user)
        check_write_request(request)
        if kind not in ("daily", "weekly"):
            raise HTTPException(status_code=404, detail="없는 보고 종류입니다.")
        if kind == "weekly" and body.weekday is None:
            raise HTTPException(status_code=422, detail="주간 보고는 요일이 필요합니다.")
        weekday = body.weekday if kind == "weekly" else None
        weekdays = None
        if kind == "daily" and body.weekdays is not None:
            weekdays = sorted(set(body.weekdays))
            if not all(1 <= d <= 7 for d in weekdays):
                raise HTTPException(status_code=422, detail="요일은 1(월)~7(일)입니다.")
        with open_db() as conn, conn.cursor() as cur:
            # 일일 요일은 보낸 때만 바꾼다(없으면 지금 값). 주간 행은 요일 목록을 갖지 않는다.
            cur.execute(
                "UPDATE report_policy SET enabled = %s, local_time = %s, weekday = %s,"
                " weekdays = CASE WHEN kind = 'daily' THEN COALESCE(%s::smallint[], weekdays)"
                " ELSE NULL END,"
                " updated_by = %s, reason = %s, updated_at = now() WHERE kind = %s",
                (body.enabled, body.localTime, weekday, weekdays, user.email, body.reason, kind),
            )
            if cur.rowcount != 1:
                # 정책 행이 없다(스키마 일부만 적용). 바꾼 것이 없는데 성공·감사로 남기면
                # 사람은 켜진 줄 안다.
                conn.rollback()
                raise HTTPException(
                    status_code=503,
                    detail="보고 정책 행이 없습니다. 서버에 org_report_schema.sql 을 적용하세요.",
                )
            conn.commit()
        try:
            audit_event(
                actor=user.email,
                category="operations",
                action="org_report_policy",
                target_type="org_report",
                target_id=kind,
                outcome="succeeded",
                metadata={
                    "enabled": body.enabled,
                    "localTime": body.localTime.strftime("%H:%M"),
                    "weekday": weekday,
                    "weekdays": weekdays,
                    "reason": body.reason[:500],
                },
            )
        except Exception:  # noqa: BLE001 - 감사 실패가 변경을 되돌리지는 못한다
            logger.warning("조직장 보고 정책 감사 기록 실패 kind=%s", kind)
        return {
            "kind": kind,
            "enabled": body.enabled,
            "localTime": body.localTime.strftime("%H:%M"),
            "weekday": weekday,
            "weekdays": weekdays,
        }

    @router.get("/api/org-reports")
    def reports(user: ConsoleUser = user_dependency) -> dict:
        """최근 보고와 전달 상태 수량. 본문·받는 사람은 싣지 않는다."""
        _full_admin(user)
        with open_db() as conn, conn.cursor() as cur:
            try:
                cur.execute(_REPORTS_SQL)
                rows = cur.fetchall()
            except Exception as exc:  # noqa: BLE001
                return {"reports": [], "error": type(exc).__name__}
        return {
            "error": "",
            "reports": [
                {
                    "id": r["id"],
                    "orgCode": r["org_code"],
                    "kind": r["kind"],
                    "periodStart": _iso(r["period_start"]),
                    "channels": int(r["channel_count"]),
                    "items": int(r["item_count"]),
                    "createdAt": _iso(r["created_at"]),
                    "deliveries": {
                        "sent": int(r["sent"] or 0),
                        "queued": int(r["queued"] or 0),
                        "empty": int(r["empty"] or 0),
                        "failed": int(r["failed"] or 0),
                    },
                }
                for r in rows
            ],
        }

    @router.post("/api/org-reports/{report_id}/resend")
    def resend(
        report_id: str, body: ResendBody, request: Request, user: ConsoleUser = user_dependency
    ) -> dict:
        """실패·빈 전달을 다시 보낼 차례로 돌린다(B-109). 다음 타이머 회차(5분 안)에 나간다.

        조직장 Slack 매핑을 고쳤거나 채널 멤버십이 바뀐 뒤 쓴다. 보낼 때 다시 권한으로
        거르므로 여전히 볼 블록이 없으면 또 `empty` 가 된다.
        """
        _full_admin(user)
        check_write_request(request)
        with open_db() as conn, conn.cursor() as cur:
            cur.execute("SELECT id FROM org_report WHERE id = %s", (report_id,))
            if cur.fetchone() is None:
                raise HTTPException(status_code=404, detail="없는 보고입니다.")
            cur.execute(
                "UPDATE org_report_delivery SET status = 'queued', attempts = 0,"
                " next_attempt_at = now(), error_code = '', updated_at = now()"
                " WHERE report_id = %s AND status = ANY(%s)",
                (report_id, list(RESENDABLE)),
            )
            requeued = int(cur.rowcount or 0)
            conn.commit()
        try:
            audit_event(
                actor=user.email,
                category="operations",
                action="org_report_resend",
                target_type="org_report",
                target_id=report_id,
                outcome="succeeded",
                metadata={"requeued": requeued, "reason": body.reason[:500]},
            )
        except Exception:  # noqa: BLE001 - 감사 실패가 변경을 되돌리지는 못한다
            logger.warning("조직장 보고 재전송 감사 기록 실패 report=%s", report_id)
        return {
            "reportId": report_id,
            "requeued": requeued,
            "note": "다음 보고 타이머 회차(5분 안)에 받는 사람의 현재 권한으로 다시 걸러 보냅니다.",
        }

    @router.post("/api/org-reports/test-send")
    def test_send(body: TestSendBody, request: Request, user: ConsoleUser = user_dependency) -> dict:
        """보고 DM 시험 발송(2026-12-17) — 지정한 Slack 사용자에게만.

        조직장 보고(TYBot)와 조직장 관점(VIPBot)을 고른 조직·기간으로 만들어 지정한 사람에게만
        보낸다. 정책·타이머와 무관하고, **전달 행을 쓰지 않아** 실제 조직장 발송을 막지 않는다.
        권한은 실제 발송과 같다 — 매핑·VIPBot 권한·채널 멤버십·VIP 근거 채널·stale.
        `preview` 는 보내지 않고 사람·조직·봇별 결과와 머리 요약(LLM) 호출 수만 센다.
        응답에 본문은 없다.
        """
        _full_admin(user)
        check_write_request(request)
        from .. import report_test_send as ts

        problem = ts.validate(body.workspace, body.slackUsers)
        if problem:
            raise HTTPException(status_code=422, detail=problem)
        if body.view == "exec_teams" and body.orgs:
            raise HTTPException(
                status_code=422, detail="팀별 중요사항은 VIP 근거 채널의 전 팀을 보냅니다(orgs 없이)."
            )
        dry_run = body.mode == "preview"
        bots = ("vipbot",) if body.view == "exec_teams" else tuple(dict.fromkeys(body.bots))
        tybot, vip = ts.clients_for(body.workspace, bots)
        archive = os.getenv("ARCHIVE_DIR", "").strip()
        with open_db() as conn:
            result = ts.run(
                conn,
                archive,
                workspace=body.workspace,
                slack_users=body.slackUsers,
                kind=body.kind,
                now=_now(),
                day=body.day,
                orgs=body.orgs or None,
                bots=bots,
                max_orgs=body.maxOrgs,
                tybot_client=tybot,
                vip_client=vip,
                dry_run=dry_run,
                view=body.view,
            )
            if dry_run:
                conn.rollback()
        try:
            audit_event(
                actor=user.email,
                category="operations",
                action="org_report_test_send",
                target_type="org_report",
                target_id=f"{body.kind}:{result['periodStart']}",
                outcome="succeeded",
                metadata={
                    "mode": body.mode,
                    "view": body.view,
                    "workspace": body.workspace,
                    "slackUsers": list(body.slackUsers),
                    "orgs": [o["code"] for o in result["orgs"]],
                    "bots": list(bots),
                    "sent": result["totals"].get("sent", 0),
                    "totals": result["totals"],
                    "reason": body.reason[:500],
                },
            )
        except Exception:  # noqa: BLE001 - 감사 실패가 발송을 되돌리지는 못한다
            logger.warning("조직장 보고 시험 발송 감사 기록 실패")
        return result

    @router.get("/api/org-reports/funnel")
    def funnel(user: ConsoleUser = user_dependency) -> dict:
        """TYBot·VIPBot × 일일·주간 보고의 단계별 수량과 미발송 사유(2026-12-16).

        타이머 → 정책 → 받는 사람 → 조직 채널 → digest → 본부장 인계 → 전달 큐 → Slack DM.
        **읽기만 한다** — 정책을 켜거나 큐에 넣거나 Slack·모델을 부르지 않는다. 수량과 고정
        사유 코드(`reasons` 표)만 싣고 사람 이름·사번·본문은 싣지 않는다.
        """
        _full_admin(user)
        from .. import report_funnel

        timers = None
        try:
            from . import timer_manager

            timers = {
                row["unit"]: {"enabled": bool(row["enabled"])}
                for row in timer_manager.snapshot()
                if row["unit"] in report_funnel.TIMERS
            }
        except Exception as exc:  # noqa: BLE001 - 타이머를 못 읽어도 나머지 단계는 보인다
            logger.info("보고 단계 현황: 타이머 상태를 읽지 못함 err=%s", type(exc).__name__)
        archive = os.getenv("ARCHIVE_DIR", "").strip()
        with open_db() as conn:
            return report_funnel.funnel(
                conn, archive, timers=timers, vip_workspaces=True, tybot_workspaces=True
            )

    @router.get("/api/org-reports/targets")
    def target_summary(user: ConsoleUser = user_dependency) -> dict:
        """보낼 수 있는 조직 수와 조직장 매핑 상태. 이름은 싣지 않는다."""
        _full_admin(user)
        from .. import org_report

        with open_db() as conn:
            try:
                found = org_report.targets(conn)
            except Exception as exc:  # noqa: BLE001
                return {"orgs": 0, "recipients": 0, "error": type(exc).__name__}
        # 조직장 보고는 VIPBot 관점 보고와 무관하게 늘 간다(2026-12-16 오너 결정 — 둘 다 받는다).
        return {
            "error": "",
            "orgs": len(found),
            "recipients": sum(len(org_report.one_per_person(t.recipients)) for t in found),
            "byKind": {
                kind: sum(1 for t in found if t.kind == kind) for kind in org_report.TARGET_KINDS
            },
        }

    return router


__all__ = ["RESENDABLE", "PolicyBody", "ResendBody", "TestSendBody", "build_router"]

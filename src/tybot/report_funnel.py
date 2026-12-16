"""조직장(TYBot)·관점(VIPBot) 일일·주간 보고의 단계별 현황과 미발송 사유 (2026-12-16).

「보고 DM 이 안 왔다」 를 서버 SQL 없이 콘솔에서 가르기 위한 것이다(CLAUDE.md 「운영 기능은
콘솔에」). 같은 함수를 `python -m tybot.org_report --dry-run` 과 `scripts/diag_report_dm.py` 가
부른다.

```text
타이머 → 정책 → 받는 사람 → 조직 채널 → digest → (본부장 인계) → 전달 큐 → Slack DM
```

지키는 선:

- **읽기만 한다.** 정책을 켜거나 큐에 넣거나 Slack·모델을 부르지 않는다
- 결과는 **수량과 고정 사유 코드뿐**이다. 사람 이름·사번·Slack ID·보고 본문을 싣지 않는다
  (조직 코드는 조직 단위 사유를 가리키는 데만 쓴다)
- 계획과 **같은 함수**로 센다(`org_report.targets`·`org_channels`·`due_kinds`,
  `perspective_report.units`·`hq_handover`). 따로 세면 화면과 실제가 갈린다
"""

from __future__ import annotations

import logging
from datetime import date, datetime

from . import org_report as rep
from .channel_digest import KST
from .orgsearch import OWN_COMPANY_CODE

logger = logging.getLogger("tybot.report_funnel")

REPORT_TIMER = "tybot-org-report.timer"
DIGEST_TIMER = "tybot-channel-digest.timer"
ORG_SYNC_TIMER = "tybot-org-sync.timer"
TIMERS = (REPORT_TIMER, DIGEST_TIMER, ORG_SYNC_TIMER)

#: 사유 코드 → 화면 문구. 코드는 고정이다(콘솔·진단 스크립트·시험이 같은 값을 본다).
REASONS: dict[str, str] = {
    "timer_off": "보고 타이머 꺼짐(tybot-org-report.timer)",
    "digest_timer_off": "자동 요약 타이머 꺼짐(tybot-channel-digest.timer) — 보고 재료가 멈춤",
    "org_sync_timer_off": "조직·인사 동기화 타이머 꺼짐 — 조직장 변경이 늦게 반영됨",
    "timer_unknown": "타이머 상태를 읽지 못함",
    "policy_off": "정책 꺼짐",
    "kind_off": "관점 정책에서 이 종류(일일·주간)가 꺼짐",
    "not_due": "오늘 정한 시각 전(또는 주간 요일 전)",
    "catchup": "놓친 주간 보고 보충 회차(정한 요일이 지난 같은 주)",
    "catchup_blocked": "정한 시각 뒤에 켠 정책 — 이번 주는 보충하지 않음",
    "no_manager": "조직에 '공통'(조직장) 재직자 없음",
    "no_recipient_mapping": "조직장 Slack 매핑(user_identity) 없음",
    "no_tybot_workspace": "조직장 Slack 매핑이 TYBot 연결 워크스페이스에 없음",
    "no_recipient": "받는 사람 없음(CEO·CFO 지정 없음 또는 VIPBot 워크스페이스 매핑 없음)",
    "no_channel": "조직 채널 없음(채널명 규칙·수집 대상 확인)",
    "digest_missing": "그 기간 digest 없음",
    "digest_not_finalized": "당일 digest 확정 기록 없음",
    "digest_failed": "당일 digest 확정 실패",
    "digest_pending": "주간 digest 아직 안 끝남(밤 실행 전·실행 중) — 보고 보류",
    "digest_incomplete": "주간 digest 미완(예산 이월·실패) — 하루 유예 동안 보고 보류",
    "digest_partial": "유예가 지나 있는 digest 로 보냄(일부 채널이 빠질 수 있음)",
    "vip_no_client": "VIPBot 이 연결된 워크스페이스 없음",
    "vip_unverified": "VIPBot 연결 목록을 확인하지 못함 — 본부장은 조직장 보고로 감",
    "vip_kind_off": "본부장 관점에서 이 종류가 꺼짐 — 조직장 보고로 감",
    "vip_org_inactive": "본부 조직이 비활성",
    "vip_no_recipient": "VIPBot 워크스페이스에 본부장 Slack 매핑 없음 — 조직장 보고로 감",
    "vip_no_grant": "VIPBot 사용 권한 없음·만료·퇴직",
    "vip_no_source": "VIP 근거 채널에 실을 블록 없음",
    "vip_failed": "VIPBot 발송 실패 — 조직장 보고로 대체",
    "vip_empty": "VIPBot 발송 때 볼 블록 0 — 조직장 보고로 대체",
    "vip_ready": "본부장 — VIPBot 관점 보고로 넘김",
    "vip_sent": "본부장 — VIPBot 관점 보고를 받음",
    "vip_pending": "본부장 — VIPBot 관점 보고 발송 대기",
    "queued": "발송 대기(다음 회차·재시도)",
    "empty": "받는 사람이 볼 수 있는 채널 블록 없음(empty)",
    "slack_failed": "Slack 발송 실패(영구)",
    "superseded": "새 판으로 대체된 대기 전달",
    "check_failed": "단계 확인 중 오류",
}

#: 보고가 못 나가는 사유(나머지는 참고·경고).
BLOCKING = frozenset(
    {
        "timer_off",
        "policy_off",
        "kind_off",
        "not_due",
        "catchup_blocked",
        "digest_pending",
        "digest_incomplete",
        "vip_no_client",
        "check_failed",
    }
)


def _count(bag: dict, code: str, n: int = 1) -> None:
    if n:
        bag[code] = bag.get(code, 0) + n


def _timer_reasons(timers: dict | None) -> tuple[dict, list[str]]:
    """타이머 상태(unit → {enabled, active})와 사유. 모르면 `timer_unknown`."""
    if timers is None:
        return {}, ["timer_unknown"]
    out, reasons = {}, []
    for unit in TIMERS:
        row = timers.get(unit)
        out[unit] = None if row is None else {"enabled": bool(row.get("enabled"))}
    for unit, code in (
        (REPORT_TIMER, "timer_off"),
        (DIGEST_TIMER, "digest_timer_off"),
        (ORG_SYNC_TIMER, "org_sync_timer_off"),
    ):
        row = out.get(unit)
        if row is None:
            reasons.append("timer_unknown")
        elif not row["enabled"]:
            reasons.append(code)
    return out, sorted(set(reasons))


def _tree(conn) -> dict[str, list[str]]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT code, parent_code FROM org_unit WHERE active AND company_code = %s",
            (OWN_COMPANY_CODE,),
        )
        rows = cur.fetchall()
    children: dict[str, list[str]] = {}
    for r in rows:
        parent = str(r.get("parent_code") or "").upper()
        code = str(r["code"]).upper()
        children.setdefault(parent, []).append(code)
        children.setdefault(code, [])
    return children


def _scope(children: dict[str, list[str]], org: str) -> set[str]:
    """`org_report.org_scope` 와 같은 범위(활성 태영 조직의 하위 트리)를 한 번 읽은 표로 센다."""
    org = org.upper()
    if org not in children:
        return set()
    out, stack = set(), [org]
    while stack:
        code = stack.pop()
        if code in out:
            continue
        out.add(code)
        stack.extend(children.get(code, ()))
    return out


_MANAGERS_SQL = """SELECT o.code,
       count(e.emp_no) AS managers,
       count(e.emp_no) FILTER (
           WHERE NOT EXISTS (SELECT 1 FROM user_identity i WHERE i.emp_no = e.emp_no)
       ) AS unmapped
  FROM org_unit o
  LEFT JOIN employee e ON e.org_code = o.code AND e.active AND e.position = %s
 WHERE o.active AND o.kind = ANY(%s) AND o.company_code = %s
 GROUP BY o.code"""

_DIGESTED = {
    "daily": "SELECT workspace, channel_id FROM channel_day_digest WHERE stale_at IS NULL AND day = %s",
    "weekly": "SELECT workspace, channel_id FROM channel_week_digest"
    " WHERE stale_at IS NULL AND week_start = %s",
}

_DELIVERIES_SQL = """SELECT r.org_code, d.channel, d.status, d.error_code, count(*) AS n
  FROM org_report_delivery d JOIN org_report r ON r.id = d.report_id
 WHERE r.kind = %s AND r.period_start = %s
 GROUP BY r.org_code, d.channel, d.status, d.error_code"""

_REPORT_DAY_SQL = """SELECT state FROM digest_run
 WHERE kind = 'report_day' AND since_day = %s AND until_day = %s
 ORDER BY id DESC LIMIT 1"""


def _digested(conn, kind: str, start: date) -> set[tuple[str, str]]:
    with conn.cursor() as cur:
        cur.execute(_DIGESTED[kind], (start,))
        return {(str(r["workspace"]), str(r["channel_id"])) for r in cur.fetchall()}


def _deliveries(conn, kind: str, start: date, channel: str, view: bool) -> dict:
    """그 기간 전달 상태·오류 코드 수. 받는 사람은 싣지 않는다."""
    with conn.cursor() as cur:
        cur.execute(_DELIVERIES_SQL, (kind, start))
        rows = cur.fetchall()
    status: dict[str, int] = {}
    errors: dict[str, int] = {}
    for r in rows:
        if str(r["channel"]) != channel:
            continue
        if str(r["org_code"]).startswith("view:") != view:
            continue
        n = int(r["n"] or 0)
        _count(status, str(r["status"]), n)
        code = str(r.get("error_code") or "")
        if code:
            _count(errors, code, n)
    return {"status": dict(sorted(status.items())), "errors": dict(sorted(errors.items()))}


def _delivery_reasons(got: dict, reasons: dict) -> None:
    status = got["status"]
    _count(reasons, "queued", status.get("queued", 0))
    _count(reasons, "empty", status.get("empty", 0))
    _count(reasons, "slack_failed", status.get("failed", 0))
    _count(reasons, "superseded", got["errors"].get("superseded", 0))


def _first_blocking(reasons: dict, ignore=()) -> str:
    for code in reasons:
        if code in BLOCKING and code not in ignore:
            return code
    return ""


def _schedule(policy_row: dict | None, kind: str, now: datetime, enabled: bool) -> list[str]:
    """정책·시각 단계 사유. 켜짐은 `enabled` 로 받는다(관점 보고는 관점 정책이 정한다)."""
    if not enabled:
        return ["policy_off"]
    row = {**(policy_row or {}), "enabled": True}
    if kind == "weekly" and rep.is_catchup(row, now):
        if rep.due_kinds({"weekly": row}, now):
            return ["catchup"]
        return ["catchup_blocked"]
    if kind not in rep.due_kinds({kind: row}, now):
        return ["not_due"]
    return []


def _digest_reasons(conn, kind: str, start: date, now: datetime, policy: dict) -> list[str]:
    if kind == "weekly":
        state = rep.weekly_digest_state(
            conn, start, now, rep.weekly_slot(policy.get("weekly"), now)
        )
        return [state] if state in rep.WEEKLY_HOLD or state == "digest_partial" else []
    with conn.cursor() as cur:
        cur.execute(_REPORT_DAY_SQL, (start, start))
        row = cur.fetchone()
    if row is None:
        return ["digest_not_finalized"]
    return ["digest_failed"] if str(row["state"]) == "failed" else []


def tybot_pipeline(conn, root, kind: str, now: datetime, *, policy, ctx: dict) -> dict:
    """조직장 보고 한 종류의 단계별 수량과 사유."""
    start = rep.period_of(kind, now.astimezone(KST).date())
    reasons: dict[str, int] = {}
    stages: dict[str, dict] = {}
    for code in ctx["timer_reasons"]:
        _count(reasons, code)
    row = policy.get(kind) or {}
    for code in _schedule(row, kind, now, bool(row.get("enabled"))):
        _count(reasons, code)
    stages["policy"] = {
        "enabled": bool(row.get("enabled")),
        "due": kind in rep.due_kinds(policy, now),
    }

    managers = ctx["managers"]
    targets = ctx["targets"]
    _count(reasons, "no_manager", sum(1 for m in managers.values() if not m["managers"]))
    _count(
        reasons,
        "no_recipient_mapping",
        sum(1 for m in managers.values() if m["managers"] and m["managers"] == m["unmapped"]),
    )
    people = {
        t.org_code: rep.one_per_person(t.recipients, ctx["tybot_workspaces"]) for t in targets
    }
    _count(
        reasons,
        "no_tybot_workspace",
        sum(len({r.emp_no for r in t.recipients}) - len(people[t.org_code]) for t in targets),
    )
    stages["recipients"] = {
        "orgs": len(managers),
        "targets": len(targets),
        "recipients": sum(len(v) for v in people.values()),
    }

    digested = _digested(conn, kind, start)
    with_channels = with_digest = 0
    for t in targets:
        scope = _scope(ctx["tree"], t.org_code)
        mine = [c for c in ctx["channels"] if c.org_code in scope]
        if not mine:
            continue
        with_channels += 1
        if any((c.workspace, c.channel_id) in digested for c in mine):
            with_digest += 1
    _count(reasons, "no_channel", len(targets) - with_channels)
    _count(reasons, "digest_missing", with_channels - with_digest)
    if kind in rep.due_kinds(policy, now):
        for code in _digest_reasons(conn, kind, start, now, policy):
            _count(reasons, code)
    stages["channels"] = {"orgChannels": len(ctx["channels"]), "targetsWithChannels": with_channels}
    stages["digest"] = {"digestedChannels": len(digested), "targetsWithDigest": with_digest}

    from . import perspective_report as pr

    handover = pr.hq_handover(
        conn, kind, start, vip_workspaces=ctx["vip_workspaces"], channels=ctx["channels"], now=now
    )
    hand: dict[str, int] = {}
    for org, decision in handover.items():
        for rec in people.get(org, ()):
            _count(hand, decision.code(rec.emp_no))
    for code, n in hand.items():
        _count(reasons, code, n)
    stages["handover"] = dict(sorted(hand.items()))

    got = _deliveries(conn, kind, start, "slack", view=False)
    _delivery_reasons(got, reasons)
    stages["deliveries"] = got
    return {
        "bot": "tybot",
        "kind": kind,
        "periodStart": start.isoformat(),
        "stages": stages,
        "reasons": reasons,
        # 본부장 인계 사유(vip_*)는 조직장 보고를 막지 않는다 — 넘기지 못하면 조직장 보고가 간다
        "blocked": _first_blocking(reasons, ignore=hand),
    }


def vipbot_pipeline(conn, root, kind: str, now: datetime, *, policy, ctx: dict) -> dict:
    """관점 보고 한 종류의 단계별 수량과 사유(관점마다 받는 사람·권한·근거 채널)."""
    from . import bot_access
    from . import perspective_report as pr

    start = rep.period_of(kind, now.astimezone(KST).date())
    reasons: dict[str, int] = {}
    stages: dict[str, dict] = {}
    for code in ctx["timer_reasons"]:
        _count(reasons, code)
    views = ctx["view_policy"]
    if kind == "weekly":
        views = pr.catchup_policy(views, policy, now)
    enabled = [k for k, p in views.items() if p.get("enabled")]
    wanted = [k for k in enabled if kind in views[k].get("kinds", [])]
    for code in _schedule(policy.get(kind), kind, now, bool(enabled)):
        _count(reasons, code)
    if enabled and not wanted:
        _count(reasons, "kind_off")
    vip_workspaces = ctx["vip_workspaces"]
    if wanted and not vip_workspaces:
        _count(reasons, "vip_no_client")
    stages["policy"] = {"enabled": sorted(enabled), "wanted": sorted(wanted)}

    digested = _digested(conn, kind, start)
    sources = bot_access.source_channels(conn, bot=pr.BOT) if wanted else frozenset()
    per_view = {}
    for key in wanted:
        view = pr.PERSPECTIVES[key]
        units = pr.units(conn, view, vip_workspaces or [])
        unit_rows = []
        for unit in units:
            scope: set[str] = set()
            for org in unit.orgs:
                scope |= _scope(ctx["tree"], org)
            mine = [c for c in ctx["channels"] if c.org_code in scope]
            dig = [c for c in mine if (c.workspace, c.channel_id) in digested]
            src = [c for c in dig if (c.workspace, c.channel_id) in sources]
            grants: dict[str, int] = {}
            for rec in unit.recipients:
                code = bot_access.decide_for_emp(conn, bot=pr.BOT, emp_no=rec.emp_no).code
                _count(grants, "allowed" if code == bot_access.ALLOWED else "vip_no_grant")
            if not scope:
                _count(reasons, "vip_org_inactive")
            elif not unit.recipients:
                _count(reasons, "no_recipient")
            elif not mine:
                _count(reasons, "no_channel")
            elif not dig:
                _count(reasons, "digest_missing")
            elif not src:
                _count(reasons, "vip_no_source")
            _count(reasons, "vip_no_grant", grants.get("vip_no_grant", 0))
            unit_rows.append(
                {
                    "code": unit.code,
                    "recipients": len(unit.recipients),
                    "grants": grants,
                    "channels": len(mine),
                    "digested": len(dig),
                    "sourceChannels": len(src),
                }
            )
        per_view[key] = unit_rows
    if wanted and kind in pr.due_kinds(policy, views, now):
        for code in _digest_reasons(conn, kind, start, now, policy):
            _count(reasons, code)
    stages["views"] = per_view
    got = _deliveries(conn, kind, start, pr.DELIVERY_CHANNEL, view=True)
    _delivery_reasons(got, reasons)
    stages["deliveries"] = got
    return {
        "bot": "vipbot",
        "kind": kind,
        "periodStart": start.isoformat(),
        "stages": stages,
        "reasons": reasons,
        "blocked": _first_blocking(reasons),
    }


def _vip_workspaces() -> list[str] | None:
    """VIPBot 이 연결된 워크스페이스(메타데이터만 — 토큰을 풀지 않는다). 못 읽으면 None."""
    try:
        from .console.bot_identity import runtime_workspaces

        return list(runtime_workspaces("vipbot"))
    except Exception as exc:  # noqa: BLE001
        logger.info("VIPBot 연결 목록을 읽지 못함 err=%s", type(exc).__name__)
        return None


def _tybot_workspaces() -> list[str] | None:
    """TYBot 이 연결된 워크스페이스 키. 못 읽으면 None(매핑 워크스페이스 검사를 하지 않는다)."""
    try:
        from .workspaces import load_workspaces

        return sorted(c.key for c in load_workspaces())
    except Exception as exc:  # noqa: BLE001
        logger.info("워크스페이스 목록을 읽지 못함 err=%s", type(exc).__name__)
        return None


def funnel(
    conn,
    root,
    now: datetime | None = None,
    *,
    timers: dict | None = None,
    vip_workspaces: list[str] | bool | None = True,
    tybot_workspaces: list[str] | bool | None = None,
    active=None,
) -> dict:
    """네 갈래(TYBot·VIPBot × 일일·주간) 단계별 수량과 사유. 읽기만 한다.

    `timers`: unit → {"enabled": bool}. 모르면 None(`timer_unknown`).
    `vip_workspaces`: True 면 연결 목록을 직접 읽는다(토큰은 풀지 않는다).
    `tybot_workspaces`: True 면 워크스페이스 설정에서 키만 읽는다. None 이면 검사하지 않는다.
    """
    from . import channel_digest_batch as batch
    from . import perspective_report as pr

    now = now or datetime.now(KST)
    if vip_workspaces is True:
        vip_workspaces = _vip_workspaces()
    if tybot_workspaces is True:
        tybot_workspaces = _tybot_workspaces()
    timer_state, timer_reasons = _timer_reasons(timers)
    out: dict = {
        "now": now.astimezone(KST).isoformat(timespec="minutes"),
        "timers": timer_state,
        "vipWorkspaces": None if vip_workspaces is None else len(vip_workspaces),
        "tybotWorkspaces": None if tybot_workspaces is None else len(tybot_workspaces),
        "pipelines": [],
        "reasons": REASONS,
        "error": "",
    }
    try:
        policy = rep.load_policy(conn)
        try:
            view_policy = pr.load_policy(conn)
        except Exception:  # noqa: BLE001 - 관점 스키마 미적용
            conn.rollback()
            view_policy = {}
        with conn.cursor() as cur:
            cur.execute(
                _MANAGERS_SQL, (rep.MANAGER_POSITION, list(rep.TARGET_KINDS), OWN_COMPANY_CODE)
            )
            managers = {
                str(r["code"]): {
                    "managers": int(r["managers"] or 0),
                    "unmapped": int(r["unmapped"] or 0),
                }
                for r in cur.fetchall()
            }
        active = batch.active_channels(conn) if active is None else active
        ctx = {
            "timer_reasons": timer_reasons,
            "tree": _tree(conn),
            "targets": rep.targets(conn),
            "managers": managers,
            "channels": rep.org_channels(conn, root, active),
            "vip_workspaces": vip_workspaces,
            "tybot_workspaces": tybot_workspaces,
            "view_policy": view_policy,
        }
    except Exception as exc:  # noqa: BLE001 - 스키마 미적용·DB 오류도 화면은 뜬다
        conn.rollback()
        out["error"] = type(exc).__name__
        return out
    for kind in rep.KINDS:
        for build in (tybot_pipeline, vipbot_pipeline):
            try:
                out["pipelines"].append(build(conn, root, kind, now, policy=policy, ctx=ctx))
            except Exception as exc:  # noqa: BLE001 - 한 갈래 오류가 다른 갈래를 가리지 않는다
                conn.rollback()
                out["pipelines"].append(
                    {
                        "bot": "tybot" if build is tybot_pipeline else "vipbot",
                        "kind": kind,
                        "stages": {},
                        "reasons": {"check_failed": 1},
                        "blocked": "check_failed",
                        "error": type(exc).__name__,
                    }
                )
    return out


__all__ = ["BLOCKING", "REASONS", "funnel", "tybot_pipeline", "vipbot_pipeline"]

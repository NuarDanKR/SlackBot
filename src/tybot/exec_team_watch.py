"""VIPBot 「팀별 중요사항」(exec_teams)이 조용히 빠지지 않게 — 보충·감시·진단 (2026-12-24).

오너 우려(2026-12-24): 경영진 24명 보고가 안 가는 길은 (1) 보고 자체가 안 만들어진 것, (2) 만들었는데
못 보낸 것이다. (1) 이 더 크다 — 전에는 어느 쪽도 **아무 소리 없이** 끝났다(`_plan_teams` 의
`empty_orgs`, 보류 뒤 유예, 근거 채널 digest 일부 누락은 로그 숫자 하나뿐이었다).

```text
보고 회차(5분) ── ensure_digests ──▶ VIP 근거 채널 중 「원문은 있는데 그 기간 digest 가 없는」 채널만
                  (보고를 만들기 전)       기간마다 한 번 보충(batch 예산 풀·전용 DSN·호출 상한)
               └─ check(마감 뒤) ──▶ report_watch(기간마다 한 행, 고정 코드·수량) ──▶ 새 코드면
                                        콘솔 관리자에게 TYBot DM(코드·수량·기간·진단 명령뿐)
진단: status() — scripts/diag_exec_teams.py · GET /api/perspective-reports/exec-teams/status
```

지키는 선:

- **보충은 같은 batch 경로다.** `channel_digest_batch.plan/run`·`channel_week_digest.run_weekly`,
  전용 DSN(`tybot_digest_runtime`), 같은 라우터·비용 파일, **batch 예산 풀**(오늘 몫), 실행 잠금.
  밤 실행이 돌고 있으면(잠금) 건너뛰고 다음 회차에 본다. 원장(`digest_run`)에 `report_day`·
  `vip-topup` 한 행 — 기간마다 한 번(실패만 `TOPUP_MAX_FAILED` 번까지)
- 보충 대상은 **VIP 근거 채널 중 보고에 자리가 있는 것**(`exec_team_report.place`)뿐이고, 그 기간
  보고(`org_report`)가 이미 있으면 하지 않는다 — 보낸 뒤 만든 digest 는 그 보고에 실리지 않는다
- 알림·기록·진단에는 **수량과 고정 코드, 기간뿐**이다. 보고 본문·채널 이름·Slack ID·사람 이름·
  사번을 싣지 않는다(CLAUDE.md 원칙 5·「DB·로그에 본문·이름 없음」)
- 알림은 **새 코드만, 기간마다 한 번**이다(`report_watch.alerted_codes`). 받는 사람은 콘솔 관리자
  (`console_user.role='admin'`) 중 TYBot 이 연결된 워크스페이스에 Slack 매핑이 있는 사람 — 새 앱·
  새 env 가 없다(임시 비밀번호 DM 과 같은 매핑). 못 보내면 그 사실을 같은 행에 남기고 다음 회차에 다시
- 관점 정책이 꺼져 있거나 그 종류가 꺼져 있으면 감시하지 않는다(운영자가 끈 것이다)
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from . import org_report as rep
from .channel_digest import KST

logger = logging.getLogger("tybot.exec_team_watch")

VIEW = "exec_teams"
REPORT_CODE = "view:exec_teams"
DELIVERY_CHANNEL = "vipbot"

#: 정한 시각 + 이만큼이 지나도 보고가 다 나가지 않았으면 알린다. 일일 보류 유예(3시간)·전달 재시도
#: (5·10·20·40분)가 끝난 뒤다. 주간은 보류 유예가 하루라 그 사이에 먼저 알린다(월 11:00).
ALERT_AFTER = {"daily": timedelta(hours=3, minutes=30), "weekly": timedelta(hours=3, minutes=30)}

#: 보충 실행 원장 — 종류는 기존 `report_day`(보고 경로가 만든 digest)를 쓰고 실행자로 가른다.
TOPUP_RUN_KIND = "report_day"
TOPUP_ACTOR = "vip-topup"
TOPUP_POOL = "batch"
#: 보충 한 번의 호출 상한. 밤 실행이 빠뜨린 VIP 채널만이라 작다.
TOPUP_MAX_CALLS = {"daily": 60, "weekly": 40}
#: 보충이 실패(`failed`)하면 같은 기간에 이만큼까지 다시 한다.
TOPUP_MAX_FAILED = 3

#: 코드 → 사람이 읽는 문구(알림·진단·콘솔이 같은 값을 쓴다).
CODES: dict[str, str] = {
    "no_schedule": "보고 시각 정책(report_policy) 행·시각이 없음 — 이 종류는 영영 안 감",
    "run_error": "보고 회차가 오류로 끝남(journalctl -u tybot-org-report)",
    "digest_pending": "밤 digest 가 아직 안 끝남(실행 전·실행 중·타이머 꺼짐) — 보고 보류",
    "digest_incomplete": "밤 digest 미완(예산 이월·실패) — 보고 보류(유예 일일 3시간·주간 1일)",
    "vip_no_client": "VIPBot 이 연결된 워크스페이스 없음 — 계획하지 않음",
    "no_recipient": "받는 사람 없음(VIPBot 권한자 중 VIPBot 워크스페이스 Slack 매핑 0)",
    "no_source_channels": "VIP 근거 채널 등록 0(또는 못 읽음)",
    "no_items": "VIP 근거 채널 전 팀에 그 기간 digest 항목 0 — 보고를 만들지 않음",
    "not_generated": "보고 행이 없음(원인 미상 — 진단 명령으로 단계 확인)",
    "no_delivery": "보고는 있는데 전달 행 0",
    "delivery_failed": "Slack 발송 영구 실패 있음(오류 코드는 진단에)",
    "delivery_pending": "마감까지 발송 대기·재시도 중인 전달 있음",
    "delivery_empty": "보낸 것 없이 전부 empty(받는 사람에게 보일 항목 0)",
    "digest_missing_some": "원문은 있는데 그 기간 digest 가 없는 VIP 근거 채널 있음(그 팀은 「내용 없음」)",
}

DIAG_COMMAND = (
    "sudo -u tybot env TYBOT_ENV_FILE=/etc/tybot/tybot.env /opt/tybot/.venv/bin/python"
    " /opt/tybot/scripts/diag_exec_teams.py --kind {kind} --date {date}"
)

KIND_LABELS = {"daily": "일일", "weekly": "주간"}


# ---------------------------------------------------------------------------
# 기간·정책
# ---------------------------------------------------------------------------


def period_start(kind: str, now: datetime, period: date | None = None) -> date:
    """보고 기간 시작일. `period` 를 주면 그 날(주간은 그 주 월요일)."""
    if period is None:
        return rep.period_of(kind, now.astimezone(KST).date())
    if kind == "weekly":
        from .channel_week_digest import week_start

        return week_start(period)
    return period


def period_days(kind: str, start: date) -> list[date]:
    return [start + timedelta(days=i) for i in range(7 if kind == "weekly" else 1)]


def view_policy(conn) -> dict | None:
    """exec_teams 관점 정책. 꺼져 있거나 못 읽으면 None."""
    from . import perspective_report as pr

    try:
        got = pr.load_policy(conn).get(VIEW)
    except Exception:  # noqa: BLE001 - 관점 스키마 미적용
        conn.rollback()
        return None
    return got if got and got.get("enabled") else None


# ---------------------------------------------------------------------------
# 준비 상태 — VIP 근거 채널의 그 기간 digest
# ---------------------------------------------------------------------------

_DIGESTED = {
    "daily": "SELECT workspace, channel_id FROM channel_day_digest WHERE stale_at IS NULL AND day = %s",
    "weekly": "SELECT workspace, channel_id FROM channel_week_digest"
    " WHERE stale_at IS NULL AND week_start = %s",
}


def has_raw(root, workspace: str, channel_id: str, days: list[date]) -> bool:
    """그 기간에 일자 원문 파일이 있나(파일 이름만 — `digest_health.raw_day_exists`)."""
    from .digest_health import raw_day_exists

    if not root:
        return False
    return any(raw_day_exists(root, workspace, channel_id, d) for d in days)


@dataclass
class Readiness:
    """수량뿐이다. `missing` 은 보충에만 쓰고 밖으로 내보내지 않는다(`to_json` 은 수만)."""

    sources: int = 0
    placed: int = 0
    active: int = 0
    with_raw: int = 0
    with_digest: int = 0
    missing: list = field(default_factory=list)
    teams: int = 0
    teams_with_items: int = 0

    def to_json(self) -> dict:
        return {
            "sourceChannels": self.sources,
            "placedChannels": self.placed,
            "activeChannels": self.active,
            "withRaw": self.with_raw,
            "withDigest": self.with_digest,
            "missingDigest": len(self.missing),
            "teams": self.teams,
            "teamsWithItems": self.teams_with_items,
        }


def readiness(conn, root, kind: str, start: date, *, sources=None, active=None) -> Readiness:
    """VIP 근거 채널(보고에 자리가 있는 것)의 그 기간 digest 준비 수량. 보고와 같은 함수로 센다."""
    from . import bot_access
    from . import channel_digest_batch as batch
    from . import exec_team_report as teams

    sources = (
        bot_access.source_channels(conn, bot="vipbot") if sources is None else frozenset(sources)
    )
    active = batch.active_channels(conn) if active is None else active
    out = Readiness(sources=len(sources))
    if not sources:
        return out
    placed = teams.place(conn, root, sources, active)
    out.placed = len(placed)
    with conn.cursor() as cur:
        cur.execute(_DIGESTED[kind], (start,))
        digested = {(str(r["workspace"]), str(r["channel_id"])) for r in cur.fetchall()}
    days = period_days(kind, start)
    for key, (r, _team) in sorted(placed.items()):
        if not r.active:
            continue
        out.active += 1
        raw = has_raw(root, r.workspace, r.channel_id, days)
        out.with_raw += raw
        if key in digested:
            out.with_digest += 1
        elif raw:
            out.missing.append(key)
    blocks, _used = teams.collect(conn, root, kind, start, sources, active=active)
    cells: dict[str, bool] = {}
    for b in blocks:
        code = str(b.get("teamCode") or "")
        cells[code] = cells.get(code, False) or bool(b.get("items"))
    out.teams = len(cells)
    out.teams_with_items = sum(cells.values())
    return out


_REPORTS_SQL = """SELECT id, item_count, channel_count, created_at FROM org_report
 WHERE org_code = %s AND kind = %s AND period_start = %s ORDER BY created_at DESC"""

_DELIVERY_SQL = """SELECT d.status, d.error_code, count(*) AS n
  FROM org_report_delivery d JOIN org_report r ON r.id = d.report_id
 WHERE r.org_code = %s AND r.kind = %s AND r.period_start = %s AND d.channel = %s
 GROUP BY d.status, d.error_code"""


def reports(conn, kind: str, start: date) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(_REPORTS_SQL, (REPORT_CODE, kind, start))
        return list(cur.fetchall())


def deliveries(conn, kind: str, start: date) -> dict:
    """전달 상태·오류 코드별 수. 받는 사람은 싣지 않는다."""
    with conn.cursor() as cur:
        cur.execute(_DELIVERY_SQL, (REPORT_CODE, kind, start, DELIVERY_CHANNEL))
        rows = cur.fetchall()
    status: dict[str, int] = {}
    errors: dict[str, int] = {}
    for r in rows:
        n = int(r["n"] or 0)
        status[str(r["status"])] = status.get(str(r["status"]), 0) + n
        code = str(r.get("error_code") or "")
        if code:
            errors[code] = errors.get(code, 0) + n
    return {"status": dict(sorted(status.items())), "errors": dict(sorted(errors.items()))}


# ---------------------------------------------------------------------------
# 보충 — 보고를 만들기 전에 빠진 VIP 채널 digest 만
# ---------------------------------------------------------------------------

_TOPUP_STATES = """SELECT state FROM digest_run
 WHERE kind = %s AND actor = %s AND since_day = %s AND until_day = %s AND state <> 'running'
 ORDER BY id DESC"""


def topup_done(dconn, kind: str, start: date) -> str:
    """그 기간 보충을 이미 했으면 마지막 상태, 아니면 빈 값(실패는 몇 번까지 다시)."""
    end = period_days(kind, start)[-1]
    with dconn.cursor() as cur:
        cur.execute(_TOPUP_STATES, (TOPUP_RUN_KIND, TOPUP_ACTOR, start, end))
        states = [str(r["state"] if isinstance(r, dict) else r[0]) for r in cur.fetchall()]
    if not states:
        return ""
    if states[0] == "failed" and states.count("failed") < TOPUP_MAX_FAILED:
        return ""
    return states[0]


def _digest_connect():
    import psycopg

    from . import channel_digest_batch as batch

    return psycopg.connect(batch.resolve_dsn(), row_factory=psycopg.rows.dict_row)


def _default_router():
    from .report_day_digest import default_router

    return default_router()


def topup(
    root,
    kind: str,
    start: date,
    missing: list,
    *,
    now: datetime,
    connect=None,
    router_factory=None,
) -> dict:
    """빠진 VIP 채널의 그 기간 digest 를 만든다. 결과는 숫자와 상태 코드뿐이다.

    `state`: `none`(빠진 채널 없음) · `already`(이 기간 이미 함) · `busy`(다른 digest 실행 중 —
    다음 회차) · `no_dsn`·`db_unreachable`(만들 수 없음 — 있는 digest 로 간다) · `done`·
    `deferred_budget`·`failed`(이번에 함, 원장 한 행).
    """
    from . import channel_digest_batch as batch
    from . import digest_jobs

    if not missing:
        return {"state": "none", "calls": 0}
    try:
        dconn = (connect or _digest_connect)()
    except batch.DigestDsnError as exc:
        logger.warning("VIP digest 보충 건너뜀 code=%s", exc.code)
        return {"state": "no_dsn", "code": exc.code, "calls": 0}
    except Exception as exc:  # noqa: BLE001
        logger.warning("VIP digest 보충 DB 접속 실패 code=%s", type(exc).__name__)
        return {"state": "db_unreachable", "calls": 0}
    router_factory = router_factory or _default_router
    end = period_days(kind, start)[-1]
    with dconn:
        got = topup_done(dconn, kind, start)
        if got:
            return {"state": "already", "previous": got, "calls": 0}
        if not digest_jobs.try_lock(dconn):
            return {"state": "busy", "calls": 0}
        try:
            got = topup_done(dconn, kind, start)  # 잠금을 기다리는 사이 다른 회차가 끝냈을 수 있다
            if got:
                return {"state": "already", "previous": got, "calls": 0}
            budget = digest_jobs.Budget.load(dconn, now.astimezone(KST).date(), TOPUP_POOL)
            the_plan = None
            planned = len(missing)
            if kind == "daily":
                the_plan = batch.plan(dconn, root, missing, since=start, until=start)
                planned = the_plan.calls
            run_id = digest_jobs.start_run(
                dconn,
                kind=TOPUP_RUN_KIND,
                actor=TOPUP_ACTOR,
                since=start,
                until=end,
                channels=len(missing),
                planned_calls=planned,
            )
            stats, state, error = batch.RunStats(), "done", ""
            try:
                if the_plan is not None:
                    if the_plan.calls:
                        stats = batch.run(
                            dconn,
                            the_plan,
                            router_factory(),
                            max_calls=TOPUP_MAX_CALLS[kind],
                            budget=budget,
                        )
                else:
                    from . import channel_week_digest as week

                    stats = week.run_weekly(
                        dconn,
                        root,
                        router_factory(),
                        channels=list(missing),
                        starts=[start],
                        model=batch.DIGEST_MODEL,
                        max_calls=TOPUP_MAX_CALLS[kind],
                        budget=budget,
                        stats=stats,
                    )
                if stats.deferred_budget:
                    state = "deferred_budget"
            except Exception as exc:  # noqa: BLE001 - 보고는 있는 digest 로 간다
                dconn.rollback()
                state, error = "failed", type(exc).__name__.lower()[:64]
                logger.warning("VIP digest 보충 실패 code=%s", error)
            finally:
                digest_jobs.finish_run(dconn, run_id, stats, state=state, error_code=error)
            return {
                "state": state,
                "calls": planned,
                "made": stats.made,
                "rejected": sum(stats.rejected.values()),
                "deferredBudget": stats.deferred_budget,
                "skippedOverCap": stats.skipped_over_cap,
            }
        finally:
            digest_jobs.unlock(dconn)


def ensure_digests(
    conn,
    root,
    now: datetime,
    kinds: list[str],
    states: dict[str, str],
    *,
    period: date | None = None,
    topup_fn=None,
) -> tuple[dict, list[str]]:
    """보고 회차가 VIPBot 보고를 계획하기 **전에** 부른다. (종류별 결과, 보류를 풀 종류).

    - exec_teams 가 꺼져 있거나 그 종류가 아니면 아무것도 안 한다
    - 그 기간 보고가 이미 있으면 안 한다(보낸 뒤 만든 digest 는 실리지 않는다)
    - 원문은 있는데 digest 가 없는 VIP 근거 채널이 있으면 기간마다 한 번 보충한다
    - 밤 digest 를 기다리는 보류(`digest_pending`·`digest_incomplete`) 중이라도 VIP 근거 채널이
      **전부** 준비됐으면(빠진 것 0, digest 1개 이상) VIPBot 보고의 보류를 푼다 — 나머지 채널을
      기다릴 까닭이 없다. 밤 실행이 아예 안 돌았을 때(타이머 꺼짐·실패) 경영진 보고를 살리는 길이다
    """
    policy = view_policy(conn)
    if policy is None:
        return {}, []
    out: dict = {}
    released: list[str] = []
    for kind in kinds:
        if kind not in (policy.get("kinds") or []):
            continue
        start = period_start(kind, now, period)
        if reports(conn, kind, start):
            continue
        ready = readiness(conn, root, kind, start)
        before = len(ready.missing)
        result = {"state": "none", "calls": 0}
        if ready.missing:
            result = (topup_fn or topup)(root, kind, start, list(ready.missing), now=now)
            if result.get("made"):
                ready = readiness(conn, root, kind, start)
        state = states.get(kind, "")
        if state in rep.DIGEST_HOLD and not ready.missing and ready.with_digest:
            released.append(kind)
            result = {**result, "released": state}
        out[kind] = {"missingBefore": before, "missingAfter": len(ready.missing), **result}
        if before:
            logger.info(
                "VIP digest 보충 kind=%s period=%s %s",
                kind,
                start.isoformat(),
                json.dumps(out[kind], ensure_ascii=False, sort_keys=True),
            )
    return out, released


# ---------------------------------------------------------------------------
# 판정 — 그 기간 보고가 만들어지고 다 나갔나
# ---------------------------------------------------------------------------


def evaluate(
    conn,
    root,
    kind: str,
    start: date,
    now: datetime,
    *,
    slot: datetime | None,
    vip_workspaces: list[str] | None,
    error: str = "",
) -> tuple[list[str], dict]:
    """(고정 코드 목록, 수량). 코드가 없으면 보고가 만들어져 다 나갔고 빠진 채널도 없다."""
    from . import perspective_report as pr

    codes: list[str] = []
    counts: dict = {}
    if error:
        codes.append("run_error")
    rows = reports(conn, kind, start)
    counts["reports"] = len(rows)
    if rows:
        counts["items"] = int(rows[0].get("item_count") or 0)
        got = deliveries(conn, kind, start)
        status = got["status"]
        counts["deliveries"] = status
        if got["errors"]:
            counts["errors"] = got["errors"]
        live = {k: v for k, v in status.items() if k != "cancelled"}
        if not live:
            codes.append("no_delivery")
        if status.get("failed"):
            codes.append("delivery_failed")
        if status.get("queued"):
            codes.append("delivery_pending")
        if live and not status.get("sent") and set(live) == {"empty"}:
            codes.append("delivery_empty")
        ready = readiness(conn, root, kind, start)
        counts["readiness"] = ready.to_json()
        if ready.missing:
            codes.append("digest_missing_some")
        return codes, counts
    state = rep.digest_state(conn, kind, start, now, slot)
    counts["digestState"] = state
    if state in rep.DIGEST_HOLD:
        codes.append(state)
    elif vip_workspaces is not None and not vip_workspaces:
        codes.append("vip_no_client")
    else:
        people = (
            pr.recipients(conn, pr.PERSPECTIVES[VIEW], vip_workspaces)
            if vip_workspaces is not None
            else None
        )
        if people is not None:
            counts["recipients"] = len(people)
        if people is not None and not people:
            codes.append("no_recipient")
        else:
            ready = readiness(conn, root, kind, start)
            counts["readiness"] = ready.to_json()
            if not ready.sources:
                codes.append("no_source_channels")
            elif not ready.teams_with_items:
                codes.append("no_items")
            else:
                codes.append("not_generated")
    return codes, counts


# ---------------------------------------------------------------------------
# 기록·알림
# ---------------------------------------------------------------------------

_UPSERT = """INSERT INTO report_watch (perspective, kind, period_start, codes, counts, checked_at)
VALUES (%s, %s, %s, %s, %s::jsonb, now())
ON CONFLICT (perspective, kind, period_start) DO UPDATE
   SET codes = EXCLUDED.codes, counts = EXCLUDED.counts, checked_at = now()
RETURNING alerted_codes"""

_MARK_ALERT = """UPDATE report_watch
   SET alerted_codes = CASE WHEN %s THEN
           ARRAY(SELECT DISTINCT unnest(alerted_codes || %s::text[])) ELSE alerted_codes END,
       alerted_at = CASE WHEN %s THEN now() ELSE alerted_at END,
       alert_result = %s
 WHERE perspective = %s AND kind = %s AND period_start = %s"""

_WATCH_ROW = """SELECT codes, counts, checked_at, alerted_codes, alerted_at, alert_result
  FROM report_watch WHERE perspective = %s AND kind = %s AND period_start = %s"""

#: 콘솔 관리자(전 워크스페이스) 중 TYBot 워크스페이스에 Slack 매핑이 있는 재직자 — 사람마다 하나.
#: 임시 비밀번호 DM(`console.password_issue`)과 같은 계정 → 사번 → Slack 매핑이다.
_OPERATORS_SQL = """SELECT DISTINCT ON (u.email) ui.workspace, ui.slack_user
  FROM console_user u
  JOIN employee e ON e.emp_no = u.emp_no
                  OR (u.emp_no IS NULL AND lower(btrim(e.email)) = lower(u.email))
  JOIN user_identity ui ON ui.emp_no = e.emp_no
 WHERE u.active AND u.role = 'admin' AND e.active AND ui.workspace = ANY(%s)
 ORDER BY u.email, ui.workspace"""


def operators(conn, workspaces: list[str]) -> list[tuple[str, str]]:
    """(워크스페이스, Slack 사용자). 로그·기록에 싣지 않는다."""
    if not workspaces:
        return []
    with conn.cursor() as cur:
        cur.execute(_OPERATORS_SQL, (sorted(workspaces),))
        return [(str(r["workspace"]), str(r["slack_user"])) for r in cur.fetchall()]


def alert_text(kind: str, start: date, codes: list[str], counts: dict) -> str:
    """운영자 알림 본문 — 코드·수량·기간·진단 명령뿐(보고 본문·이름·ID 없음)."""
    lines = [
        f"⚠️ [TYBot 운영 알림] VIPBot 팀별 중요사항 {KIND_LABELS.get(kind, kind)} 보고"
        f" (기간 {start.isoformat()}) 확인 필요",
    ]
    lines += [f"• `{c}` — {CODES.get(c, c)}" for c in codes]
    ready = counts.get("readiness") or {}
    facts = []
    if ready:
        facts.append(
            f"VIP 근거 채널 {ready.get('sourceChannels', 0)} · 원문 있음 {ready.get('withRaw', 0)}"
            f" · digest 있음 {ready.get('withDigest', 0)} · 빠짐 {ready.get('missingDigest', 0)}"
            f" · 항목 있는 팀 {ready.get('teamsWithItems', 0)}/{ready.get('teams', 0)}"
        )
    if "recipients" in counts:
        facts.append(f"받는 사람 {counts['recipients']}")
    if counts.get("deliveries"):
        facts.append(
            "전달 " + " · ".join(f"{k} {v}" for k, v in sorted(counts["deliveries"].items()))
        )
    if counts.get("digestState"):
        facts.append(f"digest 상태 {counts['digestState']}")
    if facts:
        lines.append("수치: " + " / ".join(facts))
    lines.append("진단(서버): " + DIAG_COMMAND.format(kind=kind, date=start.isoformat()))
    return "\n".join(lines)


def notify(conn, clients: dict, text: str) -> str:
    """콘솔 관리자에게 TYBot DM. 결과 코드: `sent:N` · `no_client` · `no_operator` · `failed:<코드>`."""
    if not clients:
        return "no_client"
    people = operators(conn, list(clients))
    if not people:
        return "no_operator"
    sent, last = 0, ""
    for workspace, user in people:
        try:
            client = clients[workspace]
            opened = client.conversations_open(users=user)
            dm = (opened.get("channel") or {}).get("id")
            client.chat_postMessage(channel=dm, text=text, unfurl_links=False, unfurl_media=False)
            sent += 1
        except Exception as exc:  # noqa: BLE001 - 한 사람 실패가 다른 사람을 막지 않는다
            last = rep._code(exc)
    if sent:
        return f"sent:{sent}"
    return f"failed:{last or 'unknown'}"[:64]


def record(conn, kind: str, start: date, codes: list[str], counts: dict) -> list[str] | None:
    """기간 한 행에 지금 코드·수량을 남긴다. 이미 알린 코드 목록을 돌려준다(표가 없으면 None)."""
    try:
        with conn.cursor() as cur:
            cur.execute(
                _UPSERT,
                (
                    VIEW,
                    kind,
                    start,
                    list(codes),
                    json.dumps(counts, ensure_ascii=False, default=str),
                ),
            )
            row = cur.fetchone() or {}
        conn.commit()
    except Exception as exc:  # noqa: BLE001 - 스키마 미적용: 알림 중복을 막을 수 없어 알리지 않는다
        conn.rollback()
        logger.warning("보고 감시 기록 실패 code=%s", type(exc).__name__)
        return None
    return [str(c) for c in row.get("alerted_codes") or ()]


#: 마감 뒤 다시 판정하는 간격. 주간은 일요일까지 보므로 회차(5분)마다 원문을 훑지 않는다.
RECHECK_EVERY = timedelta(minutes=30)


def checked_recently(conn, kind: str, start: date, now: datetime) -> bool:
    """이 기간을 `RECHECK_EVERY` 안에 판정했나. 못 읽으면(표 없음) 아니라고 본다."""
    try:
        with conn.cursor() as cur:
            cur.execute(_WATCH_ROW, (VIEW, kind, start))
            row = cur.fetchone()
    except Exception:  # noqa: BLE001
        conn.rollback()
        return False
    at = (row or {}).get("checked_at")
    if at is None:
        return False
    if getattr(at, "tzinfo", None) is None:
        at = at.replace(tzinfo=KST)
    return now - at < RECHECK_EVERY


def mark_alert(conn, kind: str, start: date, codes: list[str], result: str) -> None:
    ok = result.startswith("sent:")
    with conn.cursor() as cur:
        cur.execute(_MARK_ALERT, (ok, list(codes), ok, result[:64], VIEW, kind, start))
    conn.commit()


def check(
    conn,
    root,
    now: datetime,
    *,
    clients: dict,
    vip_workspaces=None,
    error: str = "",
) -> list[dict]:
    """보고 회차 뒤에 부른다. 마감이 지난(오류면 정한 시각이 지난) 이번 기간을 판정·기록·알린다.

    `vip_workspaces`: 목록, 모르면 None, 또는 목록을 돌려주는 함수(필요할 때만 부른다).
    돌려주는 것: 종류마다 {kind, periodStart, codes, alerted} — 로그용(수량·코드뿐).
    """
    policy = view_policy(conn)
    if policy is None:
        return []
    report_policy = rep.load_policy(conn)
    out = []
    for kind in rep.KINDS:
        if kind not in (policy.get("kinds") or []):
            continue
        p = report_policy.get(kind)
        start = period_start(kind, now)
        slot = rep.report_slot(kind, p, now)
        if not p or p.get("local_time") is None:
            codes, counts = ["no_schedule"], {}
        else:
            if slot is None:
                continue  # 오늘은 이 종류의 보고 날이 아니다
            if kind == "weekly" and not rep.enabled_before(policy.get("updated_at"), slot):
                continue  # 정한 시각 뒤에 켰다 — 이번 주는 보충하지 않는다(다음 주부터)
            deadline = slot if error else slot + ALERT_AFTER[kind]
            if now < deadline:
                continue
            if not error and checked_recently(conn, kind, start, now):
                continue  # 판정은 원문 파일을 훑는다 — 5분마다가 아니라 `RECHECK_EVERY` 마다
            workspaces = vip_workspaces() if callable(vip_workspaces) else vip_workspaces
            codes, counts = evaluate(
                conn, root, kind, start, now, slot=slot, vip_workspaces=workspaces, error=error
            )
        alerted = record(conn, kind, start, codes, counts)
        row = {"kind": kind, "periodStart": start.isoformat(), "codes": codes}
        if codes:
            logger.warning(
                "VIPBot 팀별 중요사항 확인 필요 kind=%s period=%s codes=%s",
                kind,
                start.isoformat(),
                ",".join(codes),
            )
        new = [c for c in codes if alerted is not None and c not in alerted]
        if new:
            result = notify(conn, clients, alert_text(kind, start, codes, counts))
            try:
                mark_alert(conn, kind, start, new, result)
            except Exception as exc:  # noqa: BLE001
                conn.rollback()
                logger.warning("보고 감시 알림 기록 실패 code=%s", type(exc).__name__)
            row["alert"] = result
            if not result.startswith("sent:"):
                logger.warning("보고 감시 알림을 보내지 못함 result=%s", result)
        out.append(row)
    return out


# ---------------------------------------------------------------------------
# 진단 — 단계별 상태(읽기만)
# ---------------------------------------------------------------------------

_NIGHTLY_RUNS = """SELECT kind, actor, state, error_code, made, rejected, deferred_budget,
       skipped_over_cap, started_at, finished_at
  FROM digest_run
 WHERE started_at >= %s AND started_at < %s
   AND (kind = 'nightly' OR (kind = %s AND actor = %s))
 ORDER BY id DESC LIMIT 20"""

_GRANTEES_TOTAL = """SELECT count(DISTINCT a.emp_no) AS n
  FROM bot_access a JOIN employee e ON e.emp_no = a.emp_no AND e.active
 WHERE a.bot = %s AND a.revoked_at IS NULL AND (a.expires_at IS NULL OR a.expires_at > now())"""


def _rejected_total(value) -> int:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return 0
    if isinstance(value, dict):
        return sum(int(v or 0) for v in value.values())
    return 0


def _iso(value) -> str | None:
    if hasattr(value, "astimezone"):
        return value.astimezone(KST).isoformat(timespec="minutes")
    return value.isoformat() if hasattr(value, "isoformat") else None


def status(
    conn,
    root,
    kind: str,
    start: date,
    now: datetime,
    *,
    vip_workspaces: list[str] | None,
    timers: dict | None = None,
) -> dict:
    """그 기간 exec_teams 보고의 단계별 상태. **읽기만 한다** — 수량·코드·시각뿐."""
    from . import perspective_report as pr

    steps: dict = {}
    if timers is not None:
        steps["timers"] = timers
    try:
        views = pr.load_policy(conn)
    except Exception:  # noqa: BLE001
        conn.rollback()
        views = {}
    vp = views.get(VIEW) or {}
    report_policy = rep.load_policy(conn)
    p = report_policy.get(kind) or {}
    slot = None
    if p:
        # 이 기간의 보고 회차 시각 — 일일은 기간 다음 날, 주간은 기간 다음 주 월요일 기준
        when = datetime.combine(
            start + timedelta(days=7 if kind == "weekly" else 1), datetime.min.time(), tzinfo=KST
        ) + timedelta(hours=12)
        slot = rep.report_slot(kind, p, when)
    steps["policy"] = {
        "viewEnabled": bool(vp.get("enabled")),
        "viewKinds": list(vp.get("kinds") or []),
        "viewUpdatedAt": _iso(vp.get("updated_at")),
        "schedule": bool(p and p.get("local_time") is not None),
        "slot": _iso(slot),
        "catchupBlocked": bool(
            kind == "weekly"
            and slot is not None
            and not rep.enabled_before(vp.get("updated_at"), slot)
        ),
        "dueNow": kind in pr.due_kinds(report_policy, {VIEW: vp} if vp else {}, now)
        and start == period_start(kind, now),
    }
    period_end = datetime.combine(
        period_days(kind, start)[-1] + timedelta(days=1), datetime.min.time(), tzinfo=KST
    )
    try:
        with conn.cursor() as cur:
            cur.execute(
                _NIGHTLY_RUNS,
                (period_end, period_end + timedelta(days=8), TOPUP_RUN_KIND, TOPUP_ACTOR),
            )
            runs = [
                {
                    "kind": "vip-topup" if r["kind"] != "nightly" else "nightly",
                    "state": str(r["state"]),
                    "error": str(r.get("error_code") or ""),
                    "made": int(r.get("made") or 0),
                    "rejected": _rejected_total(r.get("rejected")),
                    "deferredBudget": int(r.get("deferred_budget") or 0),
                    "skippedOverCap": int(r.get("skipped_over_cap") or 0),
                    "startedAt": _iso(r.get("started_at")),
                    "finishedAt": _iso(r.get("finished_at")),
                }
                for r in cur.fetchall()
            ]
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        runs = [{"error": type(exc).__name__}]
    steps["digest"] = {
        "state": rep.digest_state(conn, kind, start, now, slot),
        "runs": runs,
    }
    steps["readiness"] = readiness(conn, root, kind, start).to_json()
    try:
        with conn.cursor() as cur:
            cur.execute(_GRANTEES_TOTAL, (pr.BOT,))
            grantees = int((cur.fetchone() or {}).get("n") or 0)
    except Exception:  # noqa: BLE001
        conn.rollback()
        grantees = None
    steps["recipients"] = {
        "vipbotUsers": grantees,
        "vipWorkspaces": None if vip_workspaces is None else len(vip_workspaces),
        "mappedRecipients": (
            None
            if vip_workspaces is None
            else len(pr.recipients(conn, pr.PERSPECTIVES[VIEW], vip_workspaces))
        ),
    }
    rows = reports(conn, kind, start)
    steps["report"] = {
        "rows": len(rows),
        "items": int(rows[0].get("item_count") or 0) if rows else 0,
        "channels": int(rows[0].get("channel_count") or 0) if rows else 0,
        "createdAt": _iso(rows[0].get("created_at")) if rows else None,
    }
    steps["deliveries"] = deliveries(conn, kind, start)
    try:
        with conn.cursor() as cur:
            cur.execute(_WATCH_ROW, (VIEW, kind, start))
            w = cur.fetchone()
        steps["watch"] = (
            {
                "codes": list(w.get("codes") or []),
                "checkedAt": _iso(w.get("checked_at")),
                "alertedCodes": list(w.get("alerted_codes") or []),
                "alertedAt": _iso(w.get("alerted_at")),
                "alertResult": str(w.get("alert_result") or ""),
            }
            if w
            else None
        )
    except Exception:  # noqa: BLE001 - 스키마 미적용
        conn.rollback()
        steps["watch"] = None
    codes, _counts = evaluate(
        conn, root, kind, start, now, slot=slot, vip_workspaces=vip_workspaces
    )
    return {
        "view": VIEW,
        "kind": kind,
        "periodStart": start.isoformat(),
        "now": now.astimezone(KST).isoformat(timespec="minutes"),
        "steps": steps,
        "codes": codes,
        "labels": {c: CODES.get(c, c) for c in codes},
    }


def status_lines(got: dict) -> list[str]:
    """`status` 를 사람이 읽는 줄로. 수량·코드뿐."""
    s = got["steps"]
    pol = s["policy"]
    lines = [
        f"VIPBot 팀별 중요사항 {KIND_LABELS.get(got['kind'], got['kind'])} · 기간 {got['periodStart']}"
        f" · 지금 {got['now']}",
    ]
    if "timers" in s:
        lines.append(
            "[타이머] "
            + " · ".join(
                f"{u}={'켜짐' if (v or {}).get('enabled') else '꺼짐/모름'}"
                for u, v in sorted(s["timers"].items())
            )
        )
    lines.append(
        f"[정책] exec_teams {'켜짐' if pol['viewEnabled'] else '꺼짐'} 종류={pol['viewKinds']}"
        f" · 시각 정책 {'있음' if pol['schedule'] else '없음'} · 회차 {pol['slot']}"
        f" · 지금 대상 {'예' if pol['dueNow'] else '아니오'}"
        + (" · 보충 막힘(정한 시각 뒤에 켬)" if pol["catchupBlocked"] else "")
    )
    dg = s["digest"]
    lines.append(f"[digest] 상태 {dg['state']} · 실행 {len(dg['runs'])}건")
    for r in dg["runs"][:6]:
        if "error" in r and "state" not in r:
            lines.append(f"  실행 원장을 읽지 못함 {r['error']}")
            continue
        lines.append(
            f"  {r['kind']} {r['state']}{('(' + r['error'] + ')') if r['error'] else ''}"
            f" 만듦 {r['made']} 거절 {r['rejected']} 예산이월 {r['deferredBudget']}"
            f" 상한미룸 {r['skippedOverCap']} 시작 {r['startedAt']}"
        )
    rd = s["readiness"]
    lines.append(
        f"[VIP 근거 채널] 등록 {rd['sourceChannels']} · 보고 자리 {rd['placedChannels']}"
        f" · 수집 중 {rd['activeChannels']} · 원문 있음 {rd['withRaw']} · digest 있음 {rd['withDigest']}"
        f" · 빠짐 {rd['missingDigest']} · 항목 있는 팀 {rd['teamsWithItems']}/{rd['teams']}"
    )
    rc = s["recipients"]
    lines.append(
        f"[받는 사람] VIPBot 사용자 {rc['vipbotUsers']} · VIPBot 워크스페이스 {rc['vipWorkspaces']}"
        f" · Slack 매핑된 받는 사람 {rc['mappedRecipients']}"
    )
    rp = s["report"]
    lines.append(
        f"[보고] 행 {rp['rows']} · 항목 {rp['items']} · 채널 블록 {rp['channels']}"
        f" · 만든 시각 {rp['createdAt']}"
    )
    dv = s["deliveries"]
    lines.append(
        "[전달] "
        + (" · ".join(f"{k} {v}" for k, v in dv["status"].items()) or "없음")
        + (f" · 오류 {dv['errors']}" if dv["errors"] else "")
    )
    w = s.get("watch")
    lines.append(
        "[감시] "
        + (
            f"코드 {w['codes']} · 알림 {w['alertedCodes']} {w['alertedAt']} ({w['alertResult']})"
            if w
            else "기록 없음(마감 전이거나 감시 대상 아님)"
        )
    )
    if got["codes"]:
        lines.append("판정:")
        lines += [f"  {c} — {got['labels'][c]}" for c in got["codes"]]
    else:
        lines.append("판정: 이상 없음(보고 있음·전달 완료·빠진 채널 없음)")
    return lines


__all__ = [
    "ALERT_AFTER",
    "CODES",
    "Readiness",
    "alert_text",
    "check",
    "ensure_digests",
    "evaluate",
    "readiness",
    "status",
    "status_lines",
    "topup",
]

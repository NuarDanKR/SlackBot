"""17시 일일 보고 직전에 「당일」 digest 를 확정한다 (B-109 P1-1, 2026-12-10).

> **2026-12-16 오너 결정으로 보고 경로에서 쓰지 않는다.** 일일 보고가 화~금 07:30 「전날」 로
> 바뀌어 전날 digest 는 밤 04:10 정규 digest 가 만든다(`org_report.period_of`·`digest_state`).
> 코드는 당일 보고로 되돌릴 때를 위해 남긴다 — `org_report` 는 이 모듈을 부르지 않는다.

일일 보고는 전날이 아니라 **그날 00:00 ~ 보고 실행 시각** 을 다룬다. 밤 배치(04:10)는 아직
끝나지 않은 오늘을 만들지 않으므로(`channel_digest_batch.nightly_window`), 보고가 돌기 직전에
그날 digest 를 이 모듈이 만든다.

지키는 선:

- **같은 batch 경로다.** 계획·실행은 `channel_digest_batch.plan/run`, 전용 DSN
  (`tybot_digest_runtime`), 같은 라우터·비용 파일, 예산은 **batch 풀**이다. 보고가 만드는
  digest 라고 다른 프롬프트·다른 표·다른 풀을 쓰지 않는다
- **대상은 보고 대상 조직의 채널뿐**이다. 일일 조직장 보고가 켜져 있으면 그 조직(본부면 하위
  조직까지), 일일 관점 보고가 켜져 있으면 그 관점의 조직. 수집 중 전 채널이 아니다
- **하루 한 번 확정한다.** 확정 실행은 `digest_run(kind='report_day', since_day=그날)` 한 행으로
  남고, 그 행이 끝나 있으면 같은 날 다시 돌아도 확정을 건너뛴다(모델 호출 0). 행이 없더라도
  지문이 같은 날은 `plan()` 이 건너뛴다. 보고·전달은 `org_report.plan` 이 멱등이라 DM 도
  다시 가지 않는다
- 다른 digest 실행이 잠금을 쥐고 있으면(`busy`) 이번 회차는 일일 보고를 미룬다 — 확정 전
  digest 로 보고를 만들지 않는다. 5분 뒤 회차가 다시 본다
- 예산(batch 풀)이 바닥나면 만든 데까지만 확정하고(`deferred_budget`) 보고는 그대로 간다.
  못 만든 채널은 그 보고에 없다. 원문 검색은 예산 풀과 무관하게 계속된다

**17시 이후에 들어온 원문 (정책).** 이 보고에 싣지 않고, 보고를 다시 보내지도 않는다.
다음 날 밤 정규 digest 가 그날을 「어제」 로 다시 보고, 일자 파일 지문이 바뀌었으면 새 판을
만들면서 당일 판(보고에 쓰인 것)을 `stale_at`·`source_changed` 로 내린다
(`channel_digest_build.save`). 그 뒤 검색 길잡이는 새 판을 쓴다. 이미 보낸 보고는 그대로다 —
같은 기간을 받은 사람에게는 다시 넣지 않는다(`org_report.queue_delivery`). 아직 못 보낸 전달은
보내는 순간 stale 블록을 뺀다(`org_report.current_blocks`).
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from datetime import date
from pathlib import Path

from . import channel_digest_batch as batch
from . import digest_jobs

logger = logging.getLogger("tybot.report_day_digest")

#: 원장(`digest_run.kind`)에 남는 종류. 하루 한 행이 「확정했다」 표지다.
RUN_KIND = "report_day"
RUN_ACTOR = "org-report"
#: 확정 한 번의 호출 상한. 보고 대상 조직 채널만이라 밤 배치보다 작다.
DEFAULT_MAX_CALLS = 300
#: 보고가 쓰는 예산 풀. 밤 배치·소급과 같은 batch 다(대화형 몫을 건드리지 않는다).
POOL = "batch"

#: 확정이 실패(`failed`)하면 같은 날 이만큼까지 다시 한다. 그 사이 일일 보고는 미룬다.
MAX_FINALIZE_ATTEMPTS = 3

_FINALIZED = """SELECT state FROM digest_run
 WHERE kind = %s AND since_day = %s AND until_day = %s AND state <> 'running'
 ORDER BY id DESC"""


# ---------------------------------------------------------------------------
# 대상
# ---------------------------------------------------------------------------


def report_orgs(conn, *, org_daily: bool, perspective_keys=()) -> set[str]:
    """일일 보고가 다룰 조직 코드. 조직장 보고 대상 전부 + 관점 보고 조직.

    조직장 보고는 VIPBot 관점 보고와 무관하게 늘 가므로(2026-12-16) 본부를 빼지 않는다.
    """
    from . import org_report as rep
    from . import perspective_report as pr

    out: set[str] = set()
    if org_daily:
        out.update(t.org_code for t in rep.targets(conn))
    for key in perspective_keys:
        view = pr.PERSPECTIVES.get(key)
        if view is not None:
            out.update(view.orgs)
    return out


def report_channels(conn, root, orgs: set[str], *, active=None) -> list[tuple[str, str]]:
    """그 조직들(하위 조직 포함)의 수집 중 채널. `(workspace, channel_id)` 정렬."""
    from . import org_report as rep

    if not orgs:
        return []
    scope: set[str] = set()
    for org in sorted(orgs):
        scope |= rep.org_scope(conn, org)
    active = batch.active_channels(conn) if active is None else active
    return sorted(
        {
            (c.workspace, c.channel_id)
            for c in rep.org_channels(conn, root, active)
            if c.org_code in scope
        }
    )


# ---------------------------------------------------------------------------
# 확정
# ---------------------------------------------------------------------------


def _states(dconn, day: date) -> list[str]:
    with dconn.cursor() as cur:
        cur.execute(_FINALIZED, (RUN_KIND, day, day))
        rows = cur.fetchall()
    return [str(r["state"] if isinstance(r, dict) else r[0]) for r in rows]


def finalized(dconn, day: date) -> str:
    """그날 확정이 끝났으면 그 상태(done·deferred_budget·failed), 아니면 빈 값.

    마지막이 `failed` 이고 실패 횟수가 `MAX_FINALIZE_ATTEMPTS` 보다 적으면 끝나지 않은 것으로
    본다 — 전에는 한 번 실패하면 그날 확정을 다시 하지 않아 일일 보고가 빈 채로 끝났다.
    """
    states = _states(dconn, day)
    if not states:
        return ""
    if states[0] == "failed" and states.count("failed") < MAX_FINALIZE_ATTEMPTS:
        return ""
    return states[0]


def default_router():
    state = os.getenv("STATE_DIR", "/var/lib/tybot")
    return batch.build_router(cost_state_path=str(Path(state) / "channel-digest-cost.json"))


def finalize(
    dconn,
    root,
    channels: list[tuple[str, str]],
    *,
    day: date,
    router_factory: Callable = default_router,
    max_calls: int = DEFAULT_MAX_CALLS,
) -> dict:
    """그날(00:00 ~ 지금) 채널 digest 를 만든다. 결과는 숫자뿐이다.

    `state`:
      - `already` — 그날 이미 확정했다(호출 0)
      - `busy` — 다른 digest 실행이 돌고 있다. 보고를 미룬다
      - `done` · `deferred_budget` · `failed` — 이번에 확정했다(원장에 한 행)
    """
    if not channels:
        return {"state": "no_channels", "calls": 0}
    got = finalized(dconn, day)
    if got:
        return {"state": "already", "previous": got, "calls": 0}
    if not digest_jobs.try_lock(dconn):
        return {"state": "busy", "calls": 0}
    try:
        got = finalized(dconn, day)  # 잠금을 기다리는 사이 다른 회차가 끝냈을 수 있다
        if got:
            return {"state": "already", "previous": got, "calls": 0}
        the_plan = batch.plan(dconn, root, channels, since=day, until=day)
        budget = digest_jobs.Budget.load(dconn, day, POOL)
        run_id = digest_jobs.start_run(
            dconn,
            kind=RUN_KIND,
            actor=RUN_ACTOR,
            since=day,
            until=day,
            channels=len(channels),
            planned_calls=the_plan.calls,
        )
        stats, state, error = batch.RunStats(unchanged=the_plan.unchanged), "done", ""
        try:
            if the_plan.calls:
                stats = batch.run(
                    dconn, the_plan, router_factory(), max_calls=max_calls, budget=budget
                )
            if stats.deferred_budget:
                state = "deferred_budget"
        except Exception as exc:  # noqa: BLE001 - 보고는 있는 digest 로 간다
            dconn.rollback()
            state, error = "failed", type(exc).__name__.lower()[:64]
            logger.warning("당일 digest 확정 실패 code=%s", error)
        finally:
            digest_jobs.finish_run(dconn, run_id, stats, state=state, error_code=error)
        out = {"state": state, "runId": run_id, "calls": the_plan.calls, **stats.to_json()}
        if state == "failed":
            # 남은 기회가 있으면 다음 회차가 다시 확정한다.
            out["retry"] = _states(dconn, day).count("failed") < MAX_FINALIZE_ATTEMPTS
        return out
    finally:
        digest_jobs.unlock(dconn)


def finalize_for_report(conn, root, day: date, *, org_daily: bool, perspective_keys=()) -> dict:
    """`org_report.main` 이 일일 보고를 계획하기 전에 부른다. Master 연결로 대상을 정하고,
    전용 DSN 으로 만든다. DSN 이 없거나 DB 에 못 붙으면 확정 없이 보고가 간다(있는 digest 로)."""
    orgs = report_orgs(conn, org_daily=org_daily, perspective_keys=perspective_keys)
    channels = report_channels(conn, root, orgs)
    if not channels:
        return {"state": "no_channels", "calls": 0}
    try:
        dsn = batch.resolve_dsn()
    except batch.DigestDsnError as exc:
        logger.warning("당일 digest 확정 건너뜀 code=%s", exc.code)
        return {"state": "no_dsn", "code": exc.code, "calls": 0}
    import psycopg

    try:
        dconn = psycopg.connect(dsn, row_factory=psycopg.rows.dict_row)
    except Exception as exc:  # noqa: BLE001
        logger.warning("당일 digest DB 접속 실패 code=%s", type(exc).__name__)
        return {"state": "db_unreachable", "calls": 0}
    with dconn:
        return finalize(dconn, root, channels, day=day)


__all__ = [
    "DEFAULT_MAX_CALLS",
    "MAX_FINALIZE_ATTEMPTS",
    "POOL",
    "RUN_KIND",
    "finalize",
    "finalize_for_report",
    "finalized",
    "report_channels",
    "report_orgs",
]

"""VIPBot 「팀별 중요사항」 이 조용히 빠지지 않게 — 보충·감시·진단 (2026-12-24 오너 우려).

거는 것:
- 보고를 만들기 전에 원문은 있는데 digest 가 없는 VIP 근거 채널만 기간마다 한 번 보충한다
  (보고가 이미 있으면 안 한다). VIP 채널이 다 준비됐으면 밤 digest 보류를 VIPBot 보고만 푼다
- 마감(정한 시각 + 3시간 30분) 뒤 그 기간 보고가 안 만들어졌거나 다 안 나갔으면 고정 코드로
  `report_watch` 에 남기고 콘솔 관리자에게 TYBot DM — 코드·수량·기간뿐, 같은 코드는 한 번만
- 회차가 오류로 죽으면 정한 시각부터 바로 알린다
- 진단(CLI·콘솔)은 수량·코드뿐 — 채널 이름·Slack ID·본문 없음
- 수동 실행: `--bot vipbot` 은 TYBot 조직장 보고를 계획하지 않고, `--kind` 강제 주간은 보충 규칙을
  적용하지 않고, `--date` 는 그 기간을 다시 만든다
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from report_scenario import Slack, later, tick, view
from test_exec_team_report import CHANNELS, dig, full_digests, posts, teams_world, whole
from test_report_dm_delivery import TUESDAY, YESTERDAY

from tybot import channel_digest_batch as batch
from tybot import exec_team_watch as watch
from tybot import org_report as rep
from tybot.channel_digest import KST

ROOT = Path(__file__).resolve().parents[1]
DEADLINE = datetime(2026, 12, 15, 11, 5, tzinfo=KST)  # 화 07:30 + 3시간 30분 뒤


def _raw_everywhere(monkeypatch, channels=None):
    """보고에 자리가 있는 채널에 그 기간 원문이 있다고 본다(파일 대신)."""
    allowed = None if channels is None else set(channels)
    monkeypatch.setattr(
        watch,
        "has_raw",
        lambda root, ws, ch, days: allowed is None or ch in allowed,
    )


def _fake_topup(db, calls: list, *, text="보충된 현안", state="done"):
    def topup(root, kind, start, missing, *, now):
        calls.append((kind, start, sorted(missing)))
        if state == "done":
            for _ws, ch in missing:
                dig(db, ch, {"issues": [f"{text} {ch}"]}, period=start, kind=kind)
        return {
            "state": state,
            "calls": len(missing),
            "made": len(missing) if state == "done" else 0,
        }

    return topup


# =============================================================================
# 보충 — 보고 전에 빠진 VIP 채널만
# =============================================================================


def _all_but(db, missing: str):
    full_digests(db)
    for did in [k for k, d in db.digests.items() if d["ch"] == missing]:
        del db.digests[did]


def test_a_vip_channel_missing_its_digest_is_topped_up_before_the_report(monkeypatch):
    db = teams_world(monkeypatch)
    _all_but(db, "C310")
    _raw_everywhere(monkeypatch)
    calls: list = []
    monkeypatch.setattr(watch, "topup", _fake_topup(db, calls))
    vip = Slack()
    got = tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    assert calls == [("daily", YESTERDAY, [("mgmt", "C310")])]
    assert got["vipTopup"]["daily"]["missingBefore"] == 1
    assert got["vipTopup"]["daily"]["missingAfter"] == 0
    assert "보충된 현안 C310" in whole(vip, "XE1")
    # 보고가 생긴 뒤에는 다시 보충하지 않는다
    tick(db, later(TUESDAY, 5), tybot={}, vip={"exec": vip})
    assert len(calls) == 1


def test_no_topup_when_every_vip_channel_has_its_digest(monkeypatch):
    db = teams_world(monkeypatch)
    full_digests(db)
    _raw_everywhere(monkeypatch)
    calls: list = []
    monkeypatch.setattr(watch, "topup", _fake_topup(db, calls))
    got = tick(db, TUESDAY, tybot={}, vip={"exec": Slack()})
    assert calls == [] and got["vipTopup"]["daily"]["state"] == "none"


def test_vip_report_is_released_from_the_digest_hold_when_vip_channels_are_ready(monkeypatch):
    """밤 실행이 아예 안 돌았다(타이머 꺼짐) — 전에는 유예까지 보류, 유예 뒤엔 있는 것으로."""
    db = teams_world(monkeypatch)
    _all_but(db, "C310")
    db.runs.clear()  # 밤 digest 실행 없음 → digest_pending
    _raw_everywhere(monkeypatch)
    calls: list = []
    monkeypatch.setattr(watch, "topup", _fake_topup(db, calls))
    vip = Slack()
    got = tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    assert got["digest"]["daily"] == "digest_pending"
    assert got["vipTopup"]["daily"]["released"] == "digest_pending"
    assert len(posts(vip, "XE1")) == 3 and "보충된 현안 C310" in whole(vip, "XE1")


def test_the_hold_stays_while_a_vip_channel_is_still_missing(monkeypatch):
    db = teams_world(monkeypatch)
    _all_but(db, "C310")
    db.runs.clear()
    _raw_everywhere(monkeypatch)
    calls: list = []
    monkeypatch.setattr(watch, "topup", _fake_topup(db, calls, state="busy"))
    vip = Slack()
    got = tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    assert "released" not in got["vipTopup"]["daily"] and vip.posts == []


def test_topup_runs_once_per_period_on_the_digest_role_and_batch_pool(monkeypatch):
    from tybot import digest_jobs

    runs: list = []
    built: list = []

    class Cur:
        def __init__(self, conn):
            self.conn, self.rows = conn, []

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=()):
            assert "digest_run" in sql and params[:2] == ("report_day", "vip-topup")
            self.rows = [{"state": s} for s in reversed(runs)]

        def fetchall(self):
            return list(self.rows)

    class DConn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def cursor(self):
            return Cur(self)

        def commit(self):
            pass

        def rollback(self):
            pass

    budgets: list = []
    monkeypatch.setattr(digest_jobs, "try_lock", lambda c: True)
    monkeypatch.setattr(digest_jobs, "unlock", lambda c: None)
    monkeypatch.setattr(
        digest_jobs.Budget,
        "load",
        classmethod(lambda cls, c, day, pool: budgets.append((day, pool))),
    )
    monkeypatch.setattr(
        digest_jobs, "start_run", lambda c, **kw: runs.append("running") or len(runs)
    )
    monkeypatch.setattr(
        digest_jobs,
        "finish_run",
        lambda c, rid, stats, *, state, error_code="": runs.__setitem__(rid - 1, state),
    )
    plan = batch.Plan(todo=["d"])
    monkeypatch.setattr(batch, "plan", lambda *a, **k: built.append(("plan", a[2], k)) or plan)

    def run(conn, the_plan, router, *, max_calls, budget):
        built.append(("run", max_calls))
        return batch.RunStats(made=1)

    monkeypatch.setattr(batch, "run", run)
    now = datetime(2026, 12, 15, 7, 35, tzinfo=KST)
    missing = [("mgmt", "C310")]
    got = watch.topup(
        "/a", "daily", YESTERDAY, missing, now=now, connect=DConn, router_factory=object
    )
    assert got["state"] == "done" and got["made"] == 1
    assert budgets == [(date(2026, 12, 15), "batch")]  # 오늘 몫의 batch 풀
    assert built[0] == ("plan", missing, {"since": YESTERDAY, "until": YESTERDAY})
    assert built[1] == ("run", watch.TOPUP_MAX_CALLS["daily"])
    again = watch.topup(
        "/a", "daily", YESTERDAY, missing, now=now, connect=DConn, router_factory=object
    )
    assert again == {"state": "already", "previous": "done", "calls": 0}
    # 잠금을 못 잡으면(밤 실행 중) 원장 없이 다음 회차로
    runs.clear()
    monkeypatch.setattr(digest_jobs, "try_lock", lambda c: False)
    busy = watch.topup(
        "/a", "daily", YESTERDAY, missing, now=now, connect=DConn, router_factory=object
    )
    assert busy["state"] == "busy" and runs == []


def test_topup_without_the_digest_dsn_lets_the_report_go_with_what_exists():
    def no_dsn():
        raise batch.DigestDsnError("digest_database_missing")

    got = watch.topup("/a", "daily", YESTERDAY, [("mgmt", "C1")], now=TUESDAY, connect=no_dsn)
    assert got == {"state": "no_dsn", "code": "digest_database_missing", "calls": 0}


# =============================================================================
# 감시 — 마감 뒤 판정·기록·운영자 알림
# =============================================================================


def _check(db, at, *, tybot, error="", vip_workspaces=("exec",)):
    db.now = at
    return watch.check(
        db, "/archive", at, clients=tybot, vip_workspaces=list(vip_workspaces), error=error
    )


def _no_ids(text: str) -> None:
    for (_ws, ch), name in CHANNELS.items():
        assert ch not in text and name not in text
    for user in ("XE1", "XE2", "UT1", "UH1"):  # Slack ID
        assert user not in text
    for emp in ("E1", "E2", "T1", "H1"):  # 사번
        assert f'"{emp}"' not in text and f" {emp} " not in text


def test_a_period_with_no_items_is_recorded_and_operators_are_told_once(monkeypatch):
    db = teams_world(monkeypatch)
    db.nightly(later(TUESDAY, -195))
    db.admins = {"T1"}  # 콘솔 관리자 — TYBot 워크스페이스(mgmt) 매핑이 있다
    vip, ops = Slack(), Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    assert vip.posts == [] and db.reports == {}
    # 마감 전에는 아무것도 하지 않는다
    assert _check(db, later(TUESDAY, 60), tybot={"mgmt": ops}) == [] and db.watch == {}
    got = _check(db, DEADLINE, tybot={"mgmt": ops})
    assert got[0]["codes"] == ["no_items"] and got[0]["alert"] == "sent:1"
    ((dm, text),) = ops.posts
    assert dm == "D-UT1" and "`no_items`" in text and "2026-12-14" in text
    assert "diag_exec_teams.py --kind daily --date 2026-12-14" in text
    _no_ids(text)
    row = db.watch[("exec_teams", "daily", YESTERDAY)]
    assert row["codes"] == ["no_items"] and row["alerted_codes"] == ["no_items"]
    assert (
        row["counts"]["readiness"]["teams"] >= 5
        and row["counts"]["readiness"]["teamsWithItems"] == 0
    )
    # 다음 판정 — 같은 코드는 다시 알리지 않는다
    _check(db, later(DEADLINE, 35), tybot={"mgmt": ops})
    assert len(ops.posts) == 1


def test_a_held_report_past_the_deadline_names_the_digest_state(monkeypatch):
    db = teams_world(monkeypatch)
    full_digests(db)
    db.runs.clear()
    db.nightly(later(TUESDAY, -195), state="deferred_budget")
    db.admins = {"T1"}
    ops = Slack()
    got = _check(
        db,
        datetime(2026, 12, 15, 10, 0, tzinfo=KST) + timedelta(hours=1, minutes=5),
        tybot={"mgmt": ops},
    )
    # 11:05 은 일일 유예(10:30) 뒤라 digest_partial — 보류가 아니라 「만들어졌어야 하는데 없다」
    assert got[0]["codes"] == ["not_generated"]
    db2 = teams_world(monkeypatch, views={"exec_teams": ["weekly"]})
    db2.nightly(datetime(2026, 12, 14, 4, 20, tzinfo=KST), state="deferred_budget")
    db2.admins = {"T1"}
    monday_deadline = datetime(2026, 12, 14, 11, 5, tzinfo=KST)
    got = _check(db2, monday_deadline, tybot={"mgmt": ops})
    assert got[0]["codes"] == ["digest_incomplete"]  # 주간 유예는 하루 — 그 전에 먼저 알린다


def test_a_report_that_went_out_to_everyone_is_ok_and_not_alerted(monkeypatch):
    db = teams_world(monkeypatch)
    full_digests(db)
    db.admins = {"T1"}
    vip, ops = Slack(), Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    got = _check(db, DEADLINE, tybot={"mgmt": ops})
    assert got[0]["codes"] == [] and ops.posts == []
    assert db.watch[("exec_teams", "daily", YESTERDAY)]["codes"] == []


def test_failed_and_partial_deliveries_and_missing_vip_digests_are_named(monkeypatch):
    db = teams_world(monkeypatch)
    _all_but(db, "C310")
    db.admins = {"T1"}
    monkeypatch.setattr(watch, "topup", _fake_topup(db, [], state="deferred_budget"))
    _raw_everywhere(monkeypatch)
    vip = Slack(fail="user_not_found")
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    ops = Slack()
    got = _check(db, DEADLINE, tybot={"mgmt": ops})
    assert got[0]["codes"] == ["delivery_failed", "digest_missing_some"]
    (text,) = [t for _d, t in ops.posts]
    assert "빠짐 1" in text and "failed 2" in text
    _no_ids(text)


def test_a_crashed_run_is_alerted_from_the_slot_without_waiting(monkeypatch):
    db = teams_world(monkeypatch)
    db.admins = {"T1"}
    ops = Slack()
    assert (
        _check(db, datetime(2026, 12, 15, 7, 0, tzinfo=KST), tybot={"mgmt": ops}, error="X") == []
    )
    got = _check(db, TUESDAY, tybot={"mgmt": ops}, error="OperationalError")
    assert "run_error" in got[0]["codes"] and len(ops.posts) == 1


def test_no_operator_mapping_is_recorded_and_retried(monkeypatch):
    db = teams_world(monkeypatch)
    db.nightly(later(TUESDAY, -195))
    got = _check(db, DEADLINE, tybot={"mgmt": Slack()})
    assert got[0]["alert"] == "no_operator"
    row = db.watch[("exec_teams", "daily", YESTERDAY)]
    assert row["alerted_codes"] == [] and row["alert_result"] == "no_operator"
    db.admins = {"T1"}
    ops = Slack()
    _check(db, later(DEADLINE, 5), tybot={"mgmt": ops})
    assert ops.posts == []  # 30분 안에는 다시 판정하지 않는다
    _check(db, later(DEADLINE, 35), tybot={"mgmt": ops})
    assert len(ops.posts) == 1


def test_nothing_is_watched_when_the_view_or_kind_is_off(monkeypatch):
    db = teams_world(monkeypatch, views={})
    assert _check(db, DEADLINE, tybot={"mgmt": Slack()}) == []
    db = teams_world(monkeypatch, views={"exec_teams": ["weekly"]})
    # 주간은 정한 요일(월)이 지난 같은 주에도 본다(보충 회차) — 화요일에도 지난주 주간이 없으면 알린다
    assert _check(db, DEADLINE, tybot={"mgmt": Slack()})[0]["codes"] == ["no_items"]
    # 주간을 이번 주 시각 뒤에 켰으면 이번 주는 보충하지 않는다(다음 주부터)
    db.view_policy["exec_teams"] = view(True, ["weekly"], datetime(2026, 12, 15, 9, 0, tzinfo=KST))
    assert _check(db, DEADLINE, tybot={"mgmt": Slack()}) == []


def test_a_missing_schedule_row_is_its_own_code(monkeypatch):
    db = teams_world(monkeypatch)
    del db.report_policy["daily"]
    got = _check(db, DEADLINE, tybot={})
    assert got[0]["codes"] == ["no_schedule"] and got[0]["alert"] == "no_client"


# =============================================================================
# 진단 — 수량·코드뿐
# =============================================================================


def test_status_counts_each_step_without_names_or_ids(monkeypatch):
    db = teams_world(monkeypatch)
    _all_but(db, "C310")
    _raw_everywhere(monkeypatch)
    monkeypatch.setattr(watch, "topup", _fake_topup(db, [], state="busy"))
    tick(db, TUESDAY, tybot={}, vip={"exec": Slack()})
    db.now = DEADLINE
    got = watch.status(
        db,
        "/archive",
        "daily",
        YESTERDAY,
        DEADLINE,
        vip_workspaces=["exec"],
        timers={"tybot-org-report.timer": {"enabled": True}},
    )
    s = got["steps"]
    assert s["policy"]["viewEnabled"] and s["policy"]["slot"].startswith("2026-12-15T07:30")
    assert s["readiness"]["missingDigest"] == 1 and s["readiness"]["withDigest"] == 6
    assert s["recipients"]["mappedRecipients"] == 2 and s["recipients"]["vipbotUsers"] == 2
    assert s["report"]["rows"] == 1 and s["deliveries"]["status"] == {"sent": 2}
    assert got["codes"] == ["digest_missing_some"]
    dumped = json.dumps(got, ensure_ascii=False, default=str)
    _no_ids(dumped)
    lines = "\n".join(watch.status_lines(got))
    assert "빠짐 1" in lines and "digest_missing_some" in lines
    _no_ids(lines)


def test_console_status_route_is_full_admin_only(monkeypatch):
    from fastapi import HTTPException
    from test_perspective_report import _routes, _user

    from tybot import report_funnel

    db = teams_world(monkeypatch)
    full_digests(db)

    class Ctx:
        def __enter__(self):
            return db

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(report_funnel, "_vip_workspaces", lambda: ["exec"])
    endpoints, _ = _routes(Ctx())
    get = endpoints[("GET", "/api/perspective-reports/exec-teams/status")]
    with pytest.raises(HTTPException) as caught:
        get(kind="daily", date="2026-12-14", user=_user(False))
    assert caught.value.status_code == 403
    with pytest.raises(HTTPException):
        get(kind="hourly", date="", user=_user())
    got = get(kind="daily", date="2026-12-14", user=_user())
    assert got["periodStart"] == "2026-12-14" and got["steps"]["readiness"]["teams"] >= 5


# =============================================================================
# 수동 실행 — VIPBot 만 · 지난 기간 · 강제 주간
# =============================================================================


def test_cli_date_needs_kind_and_real_runs_only_take_bot_vipbot():
    with pytest.raises(SystemExit):
        rep.main(["--date", "2026-12-14"])
    with pytest.raises(SystemExit):
        rep.main(["--kind", "daily", "--bot", "tybot"])


def test_vipbot_only_forced_run_does_not_message_org_heads(monkeypatch):
    db = teams_world(monkeypatch)
    full_digests(db)
    slack, vip = Slack(member={c for _w, c in CHANNELS}), Slack()
    db.now = TUESDAY
    got = rep.run_once(
        db,
        "/archive",
        TUESDAY,
        clients={"mgmt": slack},
        vip_clients={"exec": vip},
        forced="daily",
        tybot=False,
    )
    assert got["reason"] == "tybot_skipped" and slack.posts == []
    assert len(posts(vip, "XE1")) == 3
    assert {c for c, _e, _s in db.statuses()} == {"vipbot"}


def test_forced_weekly_ignores_the_catchup_rule_and_takes_a_past_period(monkeypatch):
    db = teams_world(monkeypatch, views={"exec_teams": ["weekly"]})
    week = date(2026, 11, 30)
    dig(db, "C110", {"issues": ["지난 주간 현안"]}, period=week, kind="weekly")
    thursday = datetime(2026, 12, 17, 15, 0, tzinfo=KST)
    # 수요일에 켰다 — 예약 회차는 이번 주(12-07 주)를 보충하지 않는다
    db.view_policy["exec_teams"] = view(True, ["weekly"], datetime(2026, 12, 16, 9, 0, tzinfo=KST))
    vip = Slack()
    tick(db, thursday, tybot={}, vip={"exec": vip})
    assert vip.posts == []
    got = rep.run_once(
        db,
        "/archive",
        thursday,
        clients={},
        vip_clients={"exec": vip},
        forced="weekly",
        tybot=False,
        period=date(2026, 12, 2),  # 주 안의 아무 날 → 그 주 월요일
    )
    assert got["reason"] == "tybot_skipped"
    assert {r["period_start"] for r in db.reports.values()} == {week}
    assert "지난 주간 현안" in whole(vip, "XE1")


def test_report_watch_schema_holds_codes_and_counts_only():
    sql = (ROOT / "deploy/sql/perspective_report_schema.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS report_watch" in sql
    assert "PRIMARY KEY (perspective, kind, period_start)" in sql
    assert "GRANT SELECT, INSERT, UPDATE ON report_watch TO tyslackai" in sql
    block = sql.split("CREATE TABLE IF NOT EXISTS report_watch", 1)[1].split(");", 1)[0]
    assert (
        "slack_user" not in block and "emp_no" not in block and "text NOT NULL DEFAULT ''" in block
    )


def test_a_crashed_run_logs_only_type_sqlstate_and_frames():
    """회차 오류 로그에 예외 메시지(psycopg DETAIL 의 사번·Slack ID 등)를 싣지 않는다."""

    class Boom(Exception):
        sqlstate = "23505"

    def inner():
        raise Boom("DETAIL: Key (emp_no)=(E-SECRET-1) already exists")

    try:
        inner()
    except Boom as exc:
        at = rep._frames(exc)
    assert "inner" in at and "test_exec_team_watch.py:" in at
    assert "E-SECRET-1" not in at and "DETAIL" not in at
    src = (ROOT / "src/tybot/org_report.py").read_text(encoding="utf-8")
    body = src[src.index("def main(argv") :]
    assert "logger.exception(" not in body
    assert 'getattr(exc, "sqlstate", "")' in body

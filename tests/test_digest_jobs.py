"""B-107 2단계 — digest 실행 원장·예산 풀·소급 큐·콘솔 API.

지키는 것:
- 배치는 자기 예산 풀(batch) 상한 안에서만 부른다. 닿으면 멈추고 남은 일은 `deferred_budget`
- 소급은 최신 날짜부터, 지문이 같거나 원문이 없는 날은 호출 0회
- 콘솔 소급은 견적 → 큐에 넣기. 견적 뒤 분량이 늘면 409, 대상 밖 채널은 422
- 원장·응답에 본문이 없다
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from tybot import channel_digest as cd
from tybot import channel_digest_batch as batch
from tybot import channel_digest_build as build
from tybot import digest_jobs

ROOT = Path(__file__).resolve().parents[1]
WS, CH = "mgmt", "C0PLAN0001"


def _day(d: int, text="기성금 청구") -> cd.DayInput:
    return cd.DayInput(
        workspace=WS,
        channel_id=CH,
        channel="#c",
        day=date(2026, 11, d),
        lines=(f"10:00 담당자: {text}",),
    )


class _Ledger:
    """예산 원장 대역 — record_spend 만 센다."""

    def __init__(self):
        self.spent = []

    def cursor(self):
        ledger = self

        class _C:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=None):
                ledger.spent.append(params)

        return _C()

    def commit(self):
        pass


# --- 예산 ----------------------------------------------------------------------


def test_the_budget_counts_the_estimate_before_calling():
    budget = digest_jobs.Budget(_Ledger(), date(2026, 12, 9), "batch", limit=1.0, used=0.95)
    assert budget.allows(0.04) and not budget.allows(0.06)
    budget.spend(WS, 0.04)
    assert budget.used == pytest.approx(0.99)
    assert budget.connection.spent[0][:3] == (date(2026, 12, 9), "batch", WS)


def test_the_batch_cap_default_follows_the_old_env(monkeypatch):
    monkeypatch.setenv(digest_jobs.BATCH_CAP_ENV, "7.5")
    assert digest_jobs.default_cap("batch") == 7.5
    monkeypatch.setenv(digest_jobs.BATCH_CAP_ENV, "x")
    assert digest_jobs.default_cap("batch") == digest_jobs.DEFAULT_CAPS["batch"]


def test_a_call_estimate_uses_the_model_price():
    cheap = digest_jobs.estimate_call_usd("claude-haiku-4-5", 6000, output_tokens=2000)
    dear = digest_jobs.estimate_call_usd("claude-opus-5-5", 6000, output_tokens=2000)
    assert 0 < cheap < dear
    assert digest_jobs.estimate_call_usd("unknown-model", 6000, output_tokens=2000) == 0.0


class _Router:
    def __init__(self):
        self.calls = 0

    def complete(self, messages, **kw):
        self.calls += 1
        return SimpleNamespace(
            text=json.dumps({"body": "기성금 청구", "terms": []}, ensure_ascii=False),
            model="m",
            provider="p",
            cost_usd=0.4,
            input_tokens=100,
            output_tokens=10,
        )


class _Conn:
    def commit(self):
        pass

    def rollback(self):
        pass


def test_the_run_stops_at_the_pool_cap_and_defers_the_rest(monkeypatch):
    monkeypatch.setattr(build, "save", lambda *a, **k: "id")
    monkeypatch.setattr(digest_jobs, "estimate_call_usd", lambda *a, **k: 0.4)
    plan = batch.Plan(todo=[_day(1), _day(2), _day(3), _day(4)])
    budget = digest_jobs.Budget(_Ledger(), date(2026, 12, 9), "batch", limit=1.0, used=0.0)
    router = _Router()

    stats = batch.run(_Conn(), plan, router, model="m", budget=budget)

    assert router.calls == 2  # 0.4 + 0.4 = 0.8, 다음 0.4 는 1.2 > 1.0
    assert stats.made == 2 and stats.deferred_budget == 2
    assert stats.to_json()["deferred_budget"] == 2


# --- 소급 큐 --------------------------------------------------------------------


def test_backfill_days_are_newest_first_and_bounded():
    assert digest_jobs.backfill_days(date(2026, 11, 1), date(2026, 11, 3)) == [
        date(2026, 11, 3),
        date(2026, 11, 2),
        date(2026, 11, 1),
    ]
    with pytest.raises(ValueError):
        digest_jobs.backfill_days(date(2025, 1, 1), date(2026, 11, 3))
    with pytest.raises(ValueError):
        digest_jobs.backfill_days(date(2026, 11, 3), date(2026, 11, 1))


def test_backfill_skips_unchanged_and_empty_days_without_calling(monkeypatch):
    jobs = [
        {"id": 1, "workspace": WS, "channel_id": CH, "day": date(2026, 11, 3)},
        {"id": 2, "workspace": WS, "channel_id": CH, "day": date(2026, 11, 2)},
        {"id": 3, "workspace": WS, "channel_id": CH, "day": date(2026, 11, 1)},
        {"id": 4, "workspace": WS, "channel_id": "C0GONE", "day": date(2026, 11, 1)},
    ]
    marks = {}
    monkeypatch.setattr(digest_jobs, "pending_jobs", lambda conn, limit: jobs)
    monkeypatch.setattr(
        digest_jobs,
        "mark_job",
        lambda conn, job_id, *, state, run_id, error_code="": marks.__setitem__(job_id, state),
    )
    days = [_day(3), _day(2)]  # 11-01 은 원문이 없다
    monkeypatch.setattr(cd, "collect_channel_days", lambda root, ws, ch: days)
    monkeypatch.setattr(
        build,
        "current_revisions",
        lambda conn, ws, ch: {date(2026, 11, 2): cd.revision(_day(2), model="m")},
    )
    monkeypatch.setattr(build, "save", lambda *a, **k: "id")
    router = _Router()

    stats = batch.run_backfill(_Conn(), "root", router, run_id=9, model="m", allowed={(WS, CH)})

    assert marks == {1: "done", 2: "unchanged", 3: "empty", 4: "cancelled"}
    assert router.calls == 1 and stats.made == 1 and stats.unchanged == 1
    # 만든 날·이미 현재인 날의 주만 주간 소급 대상이다. 빈 날·범위 밖 채널은 아니다.
    assert stats.backfill_weeks == {(WS, CH): {date(2026, 11, 2)}}


def test_backfill_leaves_jobs_for_the_next_night_when_the_budget_runs_out(monkeypatch):
    jobs = [
        {"id": i, "workspace": WS, "channel_id": CH, "day": date(2026, 11, i)} for i in (3, 2, 1)
    ]
    marks = {}
    monkeypatch.setattr(digest_jobs, "pending_jobs", lambda conn, limit: jobs)
    monkeypatch.setattr(
        digest_jobs,
        "mark_job",
        lambda conn, job_id, *, state, run_id, error_code="": marks.__setitem__(job_id, state),
    )
    monkeypatch.setattr(
        cd, "collect_channel_days", lambda root, ws, ch: [_day(3), _day(2), _day(1)]
    )
    monkeypatch.setattr(build, "current_revisions", lambda conn, ws, ch: {})
    monkeypatch.setattr(build, "save", lambda *a, **k: "id")
    monkeypatch.setattr(digest_jobs, "estimate_call_usd", lambda *a, **k: 0.4)
    budget = digest_jobs.Budget(_Ledger(), date(2026, 12, 9), "batch", limit=0.5, used=0.0)

    stats = batch.run_backfill(_Conn(), "root", _Router(), run_id=1, model="m", budget=budget)

    assert marks == {3: "done", 2: "deferred_budget"}  # 1 은 queued 그대로 — 다음 밤
    assert stats.deferred_budget == 1
    assert stats.backfill_weeks == {(WS, CH): {date(2026, 11, 2)}}  # 이월된 날은 세지 않음


# --- 스키마 · 타이머 ---------------------------------------------------------------


def test_the_ledgers_are_guarded_and_not_seeded():
    sql = (ROOT / "deploy/sql/auto_digest_schema.sql").read_text(encoding="utf-8")
    for table in (
        "digest_run",
        "model_budget_ledger",
        "model_budget_policy",
        "digest_backfill_job",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql
        assert f"INSERT INTO {table}" not in sql
    # 콘솔은 큐에 넣고 state 만 바꾼다. 결과 칸(run_id·attempts)은 배치 몫이다.
    assert "GRANT UPDATE (state, updated_at) ON digest_backfill_job TO tyslackai" in sql
    assert "GRANT SELECT ON digest_run, model_budget_ledger TO tyslackai" in sql
    assert "GRANT SELECT ON model_budget_policy TO tybot_digest" in sql


def test_the_nightly_timer_also_drains_the_backfill_queue():
    unit = (ROOT / "deploy/tybot-channel-digest.service").read_text(encoding="utf-8")
    assert "--apply --backfill" in unit


def test_weekly_backfill_only_takes_finished_weeks_newest_first():
    from tybot import channel_week_digest as week

    today = date(2026, 12, 10)  # 목요일 — 이번 주(12-07)는 아직 진행 중
    weeks = {date(2026, 12, 7), date(2026, 11, 2), date(2026, 11, 30), date(2026, 11, 23)}
    assert week.backfill_starts(weeks, today) == [
        date(2026, 11, 30), date(2026, 11, 23), date(2026, 11, 2)
    ]


def test_the_nightly_run_backfills_weeks_only_for_backfilled_channels():
    cli = (ROOT / "scripts/build_channel_digests.py").read_text(encoding="utf-8")
    assert "stats.backfill_weeks.items()" in cli
    assert "channels=[key], starts=starts" in cli


# --- 콘솔 API -------------------------------------------------------------------


def _user(*, role="admin", all_workspaces=True, workspaces=("mgmt",)):
    from tybot.console.auth import ConsoleUser

    return ConsoleUser(
        email="owner@taeyoung.com",
        name="운영자",
        role=role,
        workspaces=frozenset(workspaces),
        all_workspaces=all_workspaces,
    )


def _request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "https",
            "path": "/",
            "headers": [
                (b"host", b"console.example"),
                (b"origin", b"https://console.example"),
                (b"x-tybot-csrf", b"1"),
            ],
            "server": ("console.example", 443),
            "client": ("127.0.0.1", 1),
        }
    )


class _DB:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _routes(monkeypatch, *, channels, todo):
    from tybot.console import app as console_app
    from tybot.console import digest_ops_routes as routes

    monkeypatch.setattr(batch, "source_channels", lambda conn, scope: list(channels))
    monkeypatch.setattr(
        batch,
        "plan",
        lambda conn, root, picked, since, until: batch.Plan(
            channels=len(picked), todo=[d for d in todo if (d.workspace, d.channel_id) in picked]
        ),
    )
    monkeypatch.setattr(digest_jobs, "cap", lambda conn, pool: 5.0)
    queued = []
    monkeypatch.setattr(
        digest_jobs,
        "enqueue_days",
        lambda conn, items, actor: queued.extend(items) or len(list(items)),
    )
    audited = []
    router = routes.build_router(
        current_user=console_app.current_user,
        require_admin=console_app._require_admin,
        check_write_request=console_app._check_write_request,
        audit_event=lambda **kw: audited.append(kw),
        connect=_DB,
        archive=lambda: "root",
    )
    endpoints = {(next(iter(r.methods)), r.path): r.endpoint for r in router.routes}
    return endpoints, queued, audited


def test_estimate_counts_without_writing(monkeypatch):
    from tybot.console.digest_ops_routes import RangeBody

    endpoints, queued, _ = _routes(monkeypatch, channels=[(WS, CH)], todo=[_day(3), _day(2)])
    got = endpoints[("POST", "/api/digest/backfill/estimate")](
        body=RangeBody(since=date(2026, 11, 1), until=date(2026, 11, 3)),
        request=_request(),
        user=_user(),
    )
    assert got["calls"] == 2 and got["estCostUsd"] > 0 and got["dailyCapUsd"] == 5.0
    assert queued == []
    assert "기성금" not in json.dumps(got, ensure_ascii=False)


def test_apply_enqueues_only_days_to_make_and_refuses_growth(monkeypatch):
    from tybot.console.digest_ops_routes import ApplyBody

    endpoints, queued, audited = _routes(monkeypatch, channels=[(WS, CH)], todo=[_day(3), _day(2)])
    apply = endpoints[("POST", "/api/digest/backfill/apply")]
    with pytest.raises(HTTPException) as caught:
        apply(
            body=ApplyBody(
                since=date(2026, 11, 1), until=date(2026, 11, 3), expectedCalls=1, reason="r"
            ),
            request=_request(),
            user=_user(),
        )
    assert caught.value.status_code == 409 and queued == []

    got = apply(
        body=ApplyBody(
            since=date(2026, 11, 1), until=date(2026, 11, 3), expectedCalls=2, reason="소급"
        ),
        request=_request(),
        user=_user(),
    )
    assert got["queued"] == 2
    assert queued == [(WS, CH, date(2026, 11, 3)), (WS, CH, date(2026, 11, 2))]
    assert audited[0]["action"] == "digest_backfill_enqueue"


def test_channels_outside_the_active_scope_are_refused(monkeypatch):
    from tybot.console.digest_ops_routes import RangeBody

    endpoints, _, _ = _routes(monkeypatch, channels=[(WS, CH)], todo=[])
    with pytest.raises(HTTPException) as caught:
        endpoints[("POST", "/api/digest/backfill/estimate")](
            body=RangeBody(
                channels=[CH, "C0OTHER"], since=date(2026, 11, 1), until=date(2026, 11, 1)
            ),
            request=_request(),
            user=_user(),
        )
    assert caught.value.status_code == 422


def test_a_partial_admin_only_sees_their_workspaces_and_cannot_write(monkeypatch):
    from tybot.console.digest_ops_routes import ApplyBody, RangeBody

    endpoints, _, _ = _routes(
        monkeypatch, channels=[(WS, CH), ("other", "C0OTHER")], todo=[_day(3)]
    )
    got = endpoints[("POST", "/api/digest/backfill/estimate")](
        body=RangeBody(since=date(2026, 11, 1), until=date(2026, 11, 3)),
        request=_request(),
        user=_user(all_workspaces=False),
    )
    assert got["channels"] == 1
    with pytest.raises(HTTPException) as caught:
        endpoints[("POST", "/api/digest/backfill/apply")](
            body=ApplyBody(
                since=date(2026, 11, 1), until=date(2026, 11, 3), expectedCalls=1, reason="r"
            ),
            request=_request(),
            user=_user(all_workspaces=False),
        )
    assert caught.value.status_code == 403


def test_global_ledgers_are_hidden_from_partial_admins(monkeypatch):
    """원장·예산·큐는 워크스페이스 열이 없는 전체 집계다 — 실행자 이메일도 들어 있다."""
    endpoints, _, _ = _routes(monkeypatch, channels=[], todo=[])
    for path in ("/api/digest/runs", "/api/digest/budget", "/api/digest/backfill"):
        with pytest.raises(HTTPException) as caught:
            endpoints[("GET", path)](user=_user(all_workspaces=False))
        assert caught.value.status_code == 403, path


def test_unknown_budget_pool_is_404(monkeypatch):
    from tybot.console.digest_ops_routes import BudgetBody

    endpoints, _, _ = _routes(monkeypatch, channels=[], todo=[])
    with pytest.raises(HTTPException) as caught:
        endpoints[("PUT", "/api/digest/budget/{pool}")](
            pool="gpu", body=BudgetBody(dailyCapUsd=1, reason="r"), request=_request(), user=_user()
        )
    assert caught.value.status_code == 404


# --- active 전 채널 현황 (B-107) ------------------------------------------------------


class _StatusConn:
    def __init__(self, days, weeks=None, week_boom=None):
        self.days, self.weeks, self.week_boom = days, weeks or [], week_boom
        self.sql, self.rolled_back = [], False

    def cursor(self):
        conn = self

        class C:
            def __init__(self):
                self.rows = []

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=()):
                conn.sql.append((" ".join(sql.split()), params))
                if "channel_week_digest" in sql:
                    if conn.week_boom:
                        raise conn.week_boom
                    self.rows = conn.weeks
                else:
                    self.rows = conn.days

            def fetchall(self):
                return list(self.rows)

        return C()

    def rollback(self):
        self.rolled_back = True


_DAY_ROW = {
    "workspace": WS, "channel_id": CH, "current": 3, "stale": 1,
    "latest_day": date(2026, 11, 10), "latest_created": None,
}


def test_channel_status_covers_active_channels_with_weekly_counts():
    from tybot.console.digest_ops_routes import channel_status

    conn = _StatusConn(
        [_DAY_ROW],
        weeks=[{"workspace": WS, "channel_id": CH, "weeks": 2, "latest_week": date(2026, 11, 9)}],
    )
    rows, week_error = channel_status(conn, None)
    assert week_error == ""
    assert rows == [
        {
            "workspace": WS, "channelId": CH, "current": 3, "stale": 1,
            "latestDay": "2026-11-10", "latestCreated": None, "weeks": 2,
            "latestWeek": "2026-11-09",
        }
    ]
    assert "FROM archive_channel_mode m" in conn.sql[0][0]
    assert "m.mode = 'active'" in conn.sql[0][0]
    assert "body" not in conn.sql[0][0] and "body" not in conn.sql[1][0]


def test_channel_status_is_scoped_for_partial_admins():
    from tybot.console.digest_ops_routes import channel_status

    conn = _StatusConn([_DAY_ROW])
    channel_status(conn, ["mgmt"])
    (day_sql, day_params), (week_sql, week_params) = conn.sql
    assert "AND m.workspace = ANY(%s)" in day_sql and day_params == (["mgmt"],)
    assert "AND workspace = ANY(%s)" in week_sql and week_params == (["mgmt"],)


def test_a_missing_week_table_still_shows_daily_status():
    from tybot.console.digest_ops_routes import channel_status

    conn = _StatusConn([_DAY_ROW], week_boom=RuntimeError("no table"))
    rows, week_error = channel_status(conn, None)
    assert week_error == "RuntimeError" and conn.rolled_back
    assert rows[0]["weeks"] == 0 and rows[0]["latestWeek"] is None


def test_the_channels_endpoint_passes_the_admin_scope(monkeypatch):
    from tybot.console import digest_ops_routes as routes

    seen = []
    monkeypatch.setattr(routes, "channel_status", lambda conn, ws: seen.append(ws) or ([], ""))
    endpoints, _, _ = _routes(monkeypatch, channels=[], todo=[])
    endpoints[("GET", "/api/digest/channels")](user=_user())
    endpoints[("GET", "/api/digest/channels")](user=_user(all_workspaces=False))
    assert seen == [None, ["mgmt"]]

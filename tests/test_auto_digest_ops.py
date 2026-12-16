"""자동 digest 를 기본 운영으로(P0-4). 당일 일일 보고는 test_report_day_digest.py.

거는 것:
- 배포는 스키마 적용 뒤, 전용 DSN 이 있을 때 자동 요약 타이머를 **처음 한 번** 켠다.
  다시 배포해도 중복 실행·중복 digest 가 없다(oneshot·advisory lock·지문 같으면 호출 0)
- 일일·주간·소급·당일 확정은 batch 예산 풀만 쓴다
- batch 풀이 바닥나도 원문 검색은 계속되고 digest 만 다음 회차로 넘어간다
- 운영 숫자(서버 진단 = 콘솔 `/api/digest/health`)에는 본문이 없다
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from tybot import channel_digest as cd
from tybot import channel_digest_batch as batch
from tybot import channel_digest_build as build
from tybot import digest_jobs
from tybot.archive import writer
from tybot.channel_digest import KST

ROOT = Path(__file__).resolve().parents[1]
WS, CH = "mgmt", "C0PLAN0001"
CHANNEL = "#팀-기획_abb110-사업계획"
TODAY = date(2026, 12, 10)


def _text(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8").replace("\r\n", "\n")


def _ingest(root: Path, when: datetime, text: str) -> None:
    writer.ingest(
        root,
        workspace=WS,
        channel=CHANNEL,
        channel_id=CH,
        acl=["#x"],
        messages=[writer.IncomingMessage(when, "담당", text)],
    )


class _Router:
    def __init__(self):
        self.calls = 0

    def complete(self, messages, **kw):
        self.calls += 1
        return SimpleNamespace(
            text=json.dumps({"body": "부채비율 논의", "terms": ["재무"]}, ensure_ascii=False),
            model="m",
            provider="p",
            cost_usd=0.01,
            input_tokens=100,
            output_tokens=10,
        )


class _DigestDb:
    """digest 표·원장·잠금 대역. 저장은 (채널, 날) → 지문 으로 기억한다."""

    def __init__(self, *, locked=False):
        self.revisions: dict = {}
        self.ledger: list = []
        self.runs: list = []
        self.locked = locked
        self.unlocks = 0

    # 연결 흉내 — channel_digest_build.current_revisions 가 부른다
    def cursor(self):
        db = self

        class C:
            rows: list = []  # noqa: RUF012 - 시험 대역

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=()):
                flat = " ".join(sql.split())
                self.rows = []
                if flat.startswith("SELECT day, revision FROM channel_day_digest"):
                    ws, ch = params
                    self.rows = [
                        {"day": d, "revision": r}
                        for (w, c, d), r in db.revisions.items()
                        if (w, c) == (ws, ch)
                    ]
                elif flat.startswith("INSERT INTO model_budget_ledger"):
                    db.ledger.append(params)
                elif flat.startswith("SELECT state FROM digest_run"):
                    self.rows = [  # 원장 질의와 같이 최근 것부터
                        {"state": r["state"]}
                        for r in reversed(db.runs)
                        if r["kind"] == params[0]
                        and r["since"] == params[1]
                        and r["state"] != "running"
                    ]

            def fetchall(self):
                return list(self.rows)

            def fetchone(self):
                return self.rows[0] if self.rows else None

        return C()

    def commit(self):
        pass

    def rollback(self):
        pass


@pytest.fixture
def digest_db(monkeypatch):
    db = _DigestDb()

    def save(conn, day, outcome, *, model):
        db.revisions[(day.workspace, day.channel_id, day.day)] = cd.revision(day, model=model)
        return "id"

    def start_run(conn, *, kind, actor, since, until, channels, planned_calls):
        db.runs.append({"kind": kind, "since": since, "state": "running", "planned": planned_calls})
        return len(db.runs)

    def finish_run(conn, run_id, stats, *, state, error_code=""):
        db.runs[run_id - 1].update(state=state, made=stats.made, unchanged=stats.unchanged)

    def try_lock(conn):
        return not db.locked

    def unlock(conn):
        db.unlocks += 1

    monkeypatch.setattr(build, "save", save)
    monkeypatch.setattr(digest_jobs, "start_run", start_run)
    monkeypatch.setattr(digest_jobs, "finish_run", finish_run)
    monkeypatch.setattr(digest_jobs, "try_lock", try_lock)
    monkeypatch.setattr(digest_jobs, "unlock", unlock)
    monkeypatch.setattr(
        digest_jobs.Budget,
        "load",
        classmethod(lambda cls, conn, day, pool="batch": cls(conn, day, pool, 5.0, 0.0)),
    )
    return db


# --- P0-1 배포·멱등 ------------------------------------------------------------------


def test_update_enables_the_digest_timer_once_after_the_schema_and_only_with_a_dsn():
    update = _text("deploy/update.sh")
    enable = update.index('systemctl enable --now "$DIGEST_TIMER"')
    assert update.index('bash "$APP/deploy/apply-schema.sh"') < enable
    assert "DIGEST_TIMER=tybot-channel-digest.timer" in update
    # 전용 DSN 이 없으면 켜지 않는다(매일 밤 DSN 오류로 끝나는 타이머를 켜지 않는다)
    assert update.index('elif [[ ! -f "$DIGEST_DSN_FILE" ]]') < enable
    # 처음 한 번 — 표지가 있으면 운영자가 끈 것을 되살리지 않는다
    assert update.index('if [[ -e "$DIGEST_DEFAULT_MARK" ]]') < enable
    assert "date '+%F %T' > \"$DIGEST_DEFAULT_MARK\"" in update
    # 콘솔 전용 배포(봇 타이머를 건드리지 않음)는 이 줄에 닿기 전에 끝난다
    assert update.index('if [[ "$SCOPE" == "console" ]]') < enable


def test_reruns_cannot_overlap():
    service = _text("deploy/tybot-channel-digest.service")
    assert "Type=oneshot" in service  # 도는 동안 타이머가 다시 띄우지 않는다
    cli = _text("scripts/build_channel_digests.py")
    assert "digest_jobs.try_lock(conn)" in cli and "EXIT_BUSY" in cli
    assert "pg_try_advisory_lock" in _text("src/tybot/digest_jobs.py")


def test_the_digest_timer_is_listed_in_the_console():
    from tybot.console import timer_manager

    meta = timer_manager.TIMERS["tybot-channel-digest.timer"]
    assert "기본으로 켜져" in meta["description"]
    assert timer_manager.FIXED_LABELS[meta["default"]] == "매일 04:10(고정)"


def test_a_second_run_with_the_same_source_calls_no_model(tmp_path, digest_db):
    _ingest(tmp_path, datetime(2026, 12, 8, 1, tzinfo=UTC), "부채비율 9")
    _ingest(tmp_path, datetime(2026, 12, 9, 1, tzinfo=UTC), "부채비율 10")
    since, until = batch.nightly_window(TODAY)
    router = _Router()
    first = batch.plan(digest_db, tmp_path, [(WS, CH)], since=since, until=until)
    stats = batch.run(digest_db, first, router)
    assert router.calls == 2 and stats.made == 2

    again = batch.plan(digest_db, tmp_path, [(WS, CH)], since=since, until=until)
    assert again.calls == 0 and again.unchanged == 2
    assert batch.run(digest_db, again, router).made == 0
    assert router.calls == 2  # 재배포·재실행이 같은 날을 다시 부르지 않는다


# --- P0-2 예산 풀 ------------------------------------------------------------------


def test_daily_weekly_and_backfill_spend_only_the_batch_pool(tmp_path, digest_db, monkeypatch):
    from tybot import channel_week_digest as week

    _ingest(tmp_path, datetime(2026, 12, 1, 1, tzinfo=UTC), "부채비율 1")
    _ingest(tmp_path, datetime(2026, 12, 2, 1, tzinfo=UTC), "부채비율 2")
    budget = digest_jobs.Budget(digest_db, TODAY, "batch", limit=5.0)
    router = _Router()

    the_plan = batch.plan(
        digest_db, tmp_path, [(WS, CH)], since=date(2026, 12, 2), until=date(2026, 12, 2)
    )
    stats = batch.run(digest_db, the_plan, router, budget=budget)

    monkeypatch.setattr(
        digest_jobs,
        "pending_jobs",
        lambda conn, limit: [
            {"id": 1, "workspace": WS, "channel_id": CH, "day": date(2026, 12, 1)}
        ],
    )
    monkeypatch.setattr(digest_jobs, "mark_job", lambda *a, **k: None)
    stats = batch.run_backfill(digest_db, tmp_path, router, run_id=1, budget=budget, stats=stats)

    monkeypatch.setattr(week, "save", lambda *a, **k: "wid")
    monkeypatch.setattr(week, "current_revisions", lambda *a, **k: {})
    stats = week.run_weekly(
        digest_db,
        tmp_path,
        router,
        channels=[(WS, CH)],
        starts=[date(2026, 11, 30)],
        model=batch.DIGEST_MODEL,
        max_calls=10,
        budget=budget,
        stats=stats,
    )
    assert router.calls >= 3
    pools = {params[1] for params in digest_db.ledger}
    assert pools == {"batch"}, pools


def test_every_batch_entry_point_loads_the_batch_pool():
    cli = _text("scripts/build_channel_digests.py")
    assert 'digest_jobs.Budget.load(conn, batch.today_kst(), "batch")' in cli
    assert '"interactive"' not in cli and '"report"' not in cli


# --- P0-3 예산 소진 ------------------------------------------------------------------


def test_an_exhausted_batch_pool_defers_digests_but_search_keeps_working(tmp_path, digest_db):
    from tybot.access import RequestContext
    from tybot.archive.store import ArchiveStore

    _ingest(tmp_path, datetime(2026, 12, 9, 1, tzinfo=UTC), "부채비율 180% 보고")
    budget = digest_jobs.Budget(digest_db, TODAY, "batch", limit=1.0, used=1.0)  # 소진
    router = _Router()
    the_plan = batch.plan(
        digest_db, tmp_path, [(WS, CH)], since=date(2026, 12, 9), until=date(2026, 12, 9)
    )

    stats = batch.run(digest_db, the_plan, router, budget=budget)

    assert router.calls == 0 and stats.made == 0 and stats.deferred_budget == 1
    assert digest_db.revisions == {}  # 다음 회차가 같은 날을 다시 본다(지문 기록 없음)
    again = batch.plan(
        digest_db, tmp_path, [(WS, CH)], since=date(2026, 12, 9), until=date(2026, 12, 9)
    )
    assert again.calls == 1
    # 원문 검색은 예산 풀과 무관하다
    hits = ArchiveStore(tmp_path).search("부채비율", RequestContext(workspace=WS, role="exec"))
    assert hits and "180%" in hits[0].line.text


def test_the_answer_path_never_reads_the_batch_budget():
    for path in ("src/tybot/answer.py", "src/tybot/archive/store.py", "src/tybot/digest_guide.py"):
        text = _text(path)
        assert "digest_jobs" not in text and "Budget.load" not in text, path


# --- P0-4 운영 숫자 ------------------------------------------------------------------


class _HealthConn:
    def __init__(self, answers):
        self.answers, self.rolled_back = answers, 0

    def cursor(self):
        conn = self

        class C:
            rows: list = []  # noqa: RUF012 - 시험 대역

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql, params=()):
                flat = " ".join(sql.split())
                self.rows = []
                for key, rows in conn.answers.items():
                    if key in flat:
                        if isinstance(rows, Exception):
                            raise rows
                        self.rows = rows
                        return

            def fetchall(self):
                return list(self.rows)

            def fetchone(self):
                return self.rows[0] if self.rows else None

        return C()

    def rollback(self):
        self.rolled_back += 1


def _health_conn():
    at = datetime(2026, 12, 10, 4, 20, tzinfo=KST)
    return _HealthConn(
        {
            "WHERE state = 'done' AND finished_at IS NOT NULL": [
                {"kind": "nightly", "at": at},
                {"kind": "report_day", "at": at},
            ],
            "SELECT DISTINCT ON (kind)": [
                {"kind": "nightly", "state": "deferred_budget", "error_code": "", "finished_at": at}
            ],
            "FROM digest_run WHERE started_at": [
                {
                    "kind": "nightly",
                    "state": "done",
                    "made": 3,
                    "unchanged": 6,
                    "rejected": {"digest_shape": 1},
                    "deferred_budget": 2,
                    "skipped_over_cap": 0,
                    "input_tokens": 900,
                    "output_tokens": 90,
                    "cost_usd": 0.03,
                },
            ],
            "FROM model_budget_ledger WHERE day >=": [{"pool": "batch", "cost": 0.03, "calls": 4}],
            "SELECT daily_cap_usd FROM model_budget_policy": [],
            "SELECT coalesce(sum(cost_usd), 0) AS s": [{"s": 0.01}],
            'FROM channel_day_digest WHERE stale_at IS NULL"': [],
            "max(day) AS day FROM channel_day_digest": [{"created": at, "day": date(2026, 12, 9)}],
            "FROM channel_week_digest WHERE stale_at IS NULL": RuntimeError("no table"),
            "FROM digest_backfill_job GROUP BY state": [
                {"state": "queued", "n": 5},
                {"state": "deferred_budget", "n": 2},
                {"state": "done", "n": 9},
            ],
            "HAVING bool_and(stale_at IS NOT NULL)": [{"n": 1}],
            "AS n FROM channel_day_digest WHERE stale_at IS NOT NULL": [{"n": 4}],
            "FROM archive_channel_mode": [
                {"workspace": WS, "channel_id": CH},
                {"workspace": WS, "channel_id": "C0EMPTY"},
                {"workspace": WS, "channel_id": "C0LATE"},
            ],
            "WHERE stale_at IS NULL AND day = %s": [{"workspace": WS, "channel_id": CH}],
        }
    )


def test_health_counts_numbers_only(tmp_path, monkeypatch):
    from tybot import digest_health

    late = tmp_path / "workspaces" / WS / "channels" / "C0LATE__x" / "raw"
    late.mkdir(parents=True)
    (late / "2026-12-09.md").write_text("원문 본문", encoding="utf-8")
    monkeypatch.setenv(digest_jobs.BATCH_CAP_ENV, "5")

    snap = digest_health.snapshot(_health_conn(), tmp_path, today=TODAY, days=7)

    assert snap["runs"]["nightly"]["lastSuccessAt"].startswith("2026-12-10T04:20")
    assert snap["runs"]["nightly"]["lastState"] == "deferred_budget"
    assert snap["runs"]["backfill"]["lastSuccessAt"] is None
    assert snap["channels"] == {
        "day": "2026-12-09",
        "active": 3,
        "processed": 1,
        "skippedNoSource": 1,
        "pending": 1,
        "sourceChecked": True,
    }
    w = snap["window"]
    assert (w["made"], w["unchanged"], w["rejected"], w["deferredBudget"]) == (3, 6, 1, 2)
    assert w["cacheHitRate"] == 0.6  # 6 / (3 + 6 + 1)
    assert snap["backfill"]["remaining"] == 7
    assert snap["batchBudget"] == {"pool": "batch", "capUsd": 5.0, "spentTodayUsd": 0.01}
    assert snap["stale"]["daily"] == {"waiting": 1, "staleRows": 4}
    assert snap["latest"]["weeklyCreatedAt"] is None and "week:RuntimeError" in snap["errors"]
    assert "원문 본문" not in json.dumps(snap, ensure_ascii=False, default=str)


def test_no_lookups_means_no_cache_rate_not_zero():
    from tybot import digest_health

    assert digest_health.run_totals([])["cacheHitRate"] is None


def test_console_health_is_for_full_admins_and_matches_the_diag(monkeypatch):
    from fastapi import HTTPException

    from tybot import digest_health
    from tybot.console import app as console_app
    from tybot.console import digest_ops_routes as routes
    from tybot.console.auth import ConsoleUser

    class _Db:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    seen = {}
    monkeypatch.setattr(
        digest_health,
        "snapshot",
        lambda conn, root, *, today, days: seen.update(days=days) or {"window": {}},
    )
    router = routes.build_router(
        current_user=console_app.current_user,
        require_admin=console_app._require_admin,
        check_write_request=lambda r: None,
        audit_event=lambda **kw: None,
        connect=_Db,
    )
    health = {(next(iter(r.methods)), r.path): r.endpoint for r in router.routes}[
        ("GET", "/api/digest/health")
    ]

    def user(all_ws):
        return ConsoleUser(
            email="a@example.com",
            name="운영",
            role="admin",
            workspaces=frozenset({WS}),
            all_workspaces=all_ws,
        )

    with pytest.raises(HTTPException) as caught:
        health(days=7, user=user(False))
    assert caught.value.status_code == 403
    assert health(days=14, user=user(True)) == {"window": {}} and seen["days"] == 14
    diag = _text("scripts/diag_digest.py")
    assert "digest_health.snapshot(" in diag

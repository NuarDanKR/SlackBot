"""17시 일일 보고를 「당일 현재까지」 로 (P1-1, 2026-12-10).

거는 것:
- 일일 보고 기간은 **오늘**(00:00 ~ 보고 시각), 주간은 직전에 끝난 주 그대로
- 보고 직전에 그날 digest 를 같은 batch 경로·batch 풀로 **하루 한 번** 확정한다. 같은 날 다시
  돌면 모델 호출 0. 다른 실행이 잠금을 쥐면 그 회차는 일일을 미룬다
- 17시 이후 원문은 다음 날 밤 정규 digest 가 그날을 다시 만들며(당일 판 stale) 보고는 다시
  보내지 않는다
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from types import SimpleNamespace

from test_auto_digest_ops import CH, TODAY, WS, _ingest, _Router, _text
from test_auto_digest_ops import digest_db as digest_db

from tybot import channel_digest_batch as batch
from tybot import channel_digest_build as build
from tybot import digest_jobs
from tybot import org_report as rep
from tybot import report_day_digest as rdd
from tybot.channel_digest import KST


def test_the_report_finalizes_on_the_batch_pool():
    assert rdd.POOL == "batch"
    assert "Budget.load(dconn, day, POOL)" in _text("src/tybot/report_day_digest.py")


def test_daily_is_today_and_weekly_is_the_last_finished_week():
    assert rep.period_of("daily", TODAY) == TODAY
    assert rep.period_of("weekly", date(2026, 12, 14)) == date(2026, 12, 7)  # 월 07:30
    head = rep.report_head("기획", "daily", TODAY)
    assert "일일 보고 · 2026-12-10" in head and "당일" in head


def test_finalize_makes_today_once_on_the_batch_path(tmp_path, digest_db):
    _ingest(tmp_path, datetime(2026, 12, 10, 1, tzinfo=UTC), "부채비율 오늘")  # 10:00 KST
    router = _Router()

    first = rdd.finalize(digest_db, tmp_path, [(WS, CH)], day=TODAY, router_factory=lambda: router)
    assert first["state"] == "done" and first["made"] == 1 and router.calls == 1
    assert digest_db.runs[0]["kind"] == "report_day" and digest_db.runs[0]["since"] == TODAY
    assert {p[1] for p in digest_db.ledger} == {"batch"}

    # 5분 뒤 회차: 그날 확정이 끝났으므로 모델도 잠금도 부르지 않는다
    again = rdd.finalize(digest_db, tmp_path, [(WS, CH)], day=TODAY, router_factory=lambda: router)
    assert again == {"state": "already", "previous": "done", "calls": 0}
    assert router.calls == 1 and digest_db.unlocks == 1


def test_finalize_without_a_marker_still_skips_an_unchanged_day(tmp_path, digest_db):
    _ingest(tmp_path, datetime(2026, 12, 10, 1, tzinfo=UTC), "부채비율 오늘")
    router = _Router()
    rdd.finalize(digest_db, tmp_path, [(WS, CH)], day=TODAY, router_factory=lambda: router)
    digest_db.runs.clear()  # 원장 표지가 없어도(예: 수동으로 지움) 지문이 같으면 호출 0
    got = rdd.finalize(digest_db, tmp_path, [(WS, CH)], day=TODAY, router_factory=lambda: router)
    assert got["state"] == "done" and got["calls"] == 0 and router.calls == 1


def test_a_busy_lock_holds_the_daily_report(tmp_path, digest_db):
    digest_db.locked = True
    got = rdd.finalize(digest_db, tmp_path, [(WS, CH)], day=TODAY, router_factory=_Router)
    assert got["state"] == "busy" and digest_db.runs == []


def test_an_exhausted_pool_still_lets_the_report_go(tmp_path, digest_db, monkeypatch):
    _ingest(tmp_path, datetime(2026, 12, 10, 1, tzinfo=UTC), "부채비율 오늘")
    monkeypatch.setattr(
        digest_jobs.Budget,
        "load",
        classmethod(lambda cls, conn, day, pool="batch": cls(conn, day, pool, 0.0, 0.0)),
    )
    router = _Router()
    got = rdd.finalize(digest_db, tmp_path, [(WS, CH)], day=TODAY, router_factory=lambda: router)
    assert got["state"] == "deferred_budget" and router.calls == 0
    assert digest_db.runs[0]["state"] == "deferred_budget"  # 표지 — 오늘은 다시 시도하지 않는다


def _policy(daily=True, weekly=False):
    return {
        "daily": {"enabled": daily, "local_time": time(17, 0), "weekday": None},
        "weekly": {"enabled": weekly, "local_time": time(7, 30), "weekday": 1},
    }


def test_prepare_daily_finalizes_before_planning_and_holds_when_busy(monkeypatch):
    from tybot import perspective_report as pr

    monkeypatch.setattr(
        pr,
        "load_policy",
        lambda conn: {
            "ceo": {"enabled": True, "kinds": ["daily"]},
            "cfo": {"enabled": False, "kinds": ["daily"]},
            "hq_head": {"enabled": True, "kinds": ["weekly"]},
        },
    )
    monkeypatch.setattr(rep, "load_policy", lambda conn: _policy())
    now = datetime(2026, 12, 10, 17, 0, tzinfo=KST)
    calls = []

    def finalize(conn, root, day, *, org_daily, perspective_keys):
        calls.append((day, org_daily, list(perspective_keys)))
        return {"state": "done"}

    kinds, views = rep.prepare_daily(SimpleNamespace(), "/a", now, ["daily"], finalize=finalize)
    # 목요일 — 본부장 주간은 놓친 주간 보고 보충 회차라 관점 종류에 같이 든다(2026-12-16)
    assert (kinds, views) == (["daily"], ["daily", "weekly"])
    assert calls == [(TODAY, True, ["ceo"])]  # 일일이 켜진 관점만 확정 대상

    kinds, views = rep.prepare_daily(
        SimpleNamespace(), "/a", now, ["daily"], finalize=lambda *a, **k: {"state": "busy"}
    )
    assert (kinds, views) == ([], ["weekly"])  # 확정 전 digest 로 일일 보고를 만들지 않는다

    # 확정이 실패했고 다시 할 기회가 남았으면 일일을 미룬다 — 기회가 끝났으면 있는 것으로 보낸다
    retry = rep.prepare_daily(
        SimpleNamespace(), "/a", now, ["daily"],
        finalize=lambda *a, **k: {"state": "failed", "retry": True},
    )
    assert retry == ([], ["weekly"])
    spent = rep.prepare_daily(
        SimpleNamespace(), "/a", now, ["daily"],
        finalize=lambda *a, **k: {"state": "failed", "retry": False},
    )
    assert spent == (["daily"], ["daily", "weekly"])


def test_weekly_alone_never_finalizes_today(monkeypatch):
    from tybot import perspective_report as pr

    monkeypatch.setattr(pr, "load_policy", lambda conn: {})
    called = []
    kinds, views = rep.prepare_daily(
        SimpleNamespace(),
        "/a",
        datetime(2026, 12, 14, 7, 30, tzinfo=KST),
        ["weekly"],
        finalize=lambda *a, **k: called.append(1) or {"state": "done"},
    )
    assert kinds == ["weekly"] and views == [] and called == []


def test_report_channels_are_only_the_target_orgs(monkeypatch):
    names = {"C1": "#팀-기획_abb110-사업계획", "C2": "#팀-회계_abb210-결산", "C3": "자유"}
    monkeypatch.setattr(rep, "channel_name", lambda root, ws, ch: names[ch])
    monkeypatch.setattr(rep, "org_scope", lambda conn, org: {org})
    got = rdd.report_channels(None, "/a", {"ABB110"}, active=[(WS, "C1"), (WS, "C2"), (WS, "C3")])
    assert got == [(WS, "C1")]
    assert rdd.report_channels(None, "/a", set(), active=[(WS, "C1")]) == []


def test_after_five_pm_the_next_night_remakes_the_day_and_the_report_is_not_resent(
    tmp_path, digest_db, monkeypatch
):
    """정책: 17시 이후 원문 → 다음 날 밤 정규 digest 가 그날을 새로 만들고 당일 판은 stale.
    보고는 다시 보내지 않는다."""
    _ingest(tmp_path, datetime(2026, 12, 10, 1, tzinfo=UTC), "부채비율 오전")  # 10:00 KST
    router = _Router()
    rdd.finalize(digest_db, tmp_path, [(WS, CH)], day=TODAY, router_factory=lambda: router)
    at_report = digest_db.revisions[(WS, CH, TODAY)]

    _ingest(tmp_path, datetime(2026, 12, 10, 9, 30, tzinfo=UTC), "부채비율 저녁")  # 18:30 KST
    # 같은 날 저녁 회차는 확정을 다시 하지 않는다 — 17시 이후 원문은 이 보고에 없다
    assert (
        rdd.finalize(digest_db, tmp_path, [(WS, CH)], day=TODAY, router_factory=lambda: router)[
            "state"
        ]
        == "already"
    )
    assert router.calls == 1

    # 다음 날 04:10 밤 배치: 어제(=보고 날)를 범위에 넣고, 지문이 바뀌어 새 판을 만든다
    tomorrow = date(2026, 12, 11)
    since, until = batch.nightly_window(tomorrow)
    assert since <= TODAY <= until
    nightly = batch.plan(digest_db, tmp_path, [(WS, CH)], since=since, until=until)
    assert [d.day for d in nightly.todo] == [TODAY]
    batch.run(digest_db, nightly, router)
    assert router.calls == 2 and digest_db.revisions[(WS, CH, TODAY)] != at_report
    # 새 판 저장이 같은 날의 이전 판(보고에 쓰인 것)을 stale 로 내린다
    assert "AND revision <> %s AND stale_at IS NULL" in build._MARK_STALE
    assert "source_changed" in _text("src/tybot/channel_digest_build.py")

    # 그날 보고를 받은 조직장에게 다시 넣지 않는다 — 다음 날 새벽엔 일일이 due 도 아니다
    assert rep.due_kinds(_policy(), datetime(2026, 12, 11, 4, 20, tzinfo=KST)) == []
    assert "if any(r[\"status\"] == \"sent\" for r in rows)" in _text("src/tybot/org_report.py")


def test_a_failed_finalize_is_retried_a_few_times_the_same_day(tmp_path, digest_db, monkeypatch):
    """확정 실패 한 번으로 그날 일일 보고가 빈 채로 끝나지 않는다(전에는 `failed` 가 확정 표지)."""
    _ingest(tmp_path, datetime(2026, 12, 10, 1, tzinfo=UTC), "부채비율 오늘")

    class Boom:
        calls = 0

        def complete(self, *a, **k):
            raise RuntimeError("gateway down")

    def broken_run(*a, **k):
        raise RuntimeError("gateway down")

    monkeypatch.setattr(batch, "run", broken_run)
    states = []
    for _ in range(rdd.MAX_FINALIZE_ATTEMPTS + 1):
        got = rdd.finalize(digest_db, tmp_path, [(WS, CH)], day=TODAY, router_factory=Boom)
        states.append((got["state"], got.get("retry")))
    assert states[: rdd.MAX_FINALIZE_ATTEMPTS] == [("failed", True)] * (
        rdd.MAX_FINALIZE_ATTEMPTS - 1
    ) + [("failed", False)]
    assert states[-1] == ("already", None)  # 기회를 다 쓰면 더 부르지 않는다

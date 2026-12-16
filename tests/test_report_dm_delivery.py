"""TYBot(조직장)·VIPBot(관점) 일일·주간 보고 DM 회귀 시험 (2026-12-16 미발송 조사).

갈래마다(TYBot 일일·주간, VIPBot 일일·주간) 거는 것:
- 정상 발송 · 정책 꺼짐 · 받는 사람 없음 · digest 지연 · 놓친 회차 보충 · 본부장 인계 실패 · 중복 방지

`org_report.run_once`(타이머 한 회차)를 상태가 남는 대역 DB 로 여러 번 돌린다(`report_scenario`).
새 런타임·Hermes·모델 호출 없이 기존 정책 표와 타이머 회차만 쓴다.
"""

from __future__ import annotations

from datetime import date, datetime, time

import pytest
from report_scenario import Db, Slack, install, later, policy, tick, view

from tybot import report_funnel
from tybot.channel_digest import KST

DAY = date(2026, 12, 15)  # 화요일
DAILY_AT = datetime(2026, 12, 15, 17, 5, tzinfo=KST)
WEEK = date(2026, 12, 7)  # 끝난 주(월)
MONDAY = datetime(2026, 12, 14, 7, 35, tzinfo=KST)
NIGHTLY_DONE = datetime(2026, 12, 14, 4, 20, tzinfo=KST)


def _period(kind: str) -> date:
    return DAY if kind == "daily" else WEEK


def _at(kind: str) -> datetime:
    return DAILY_AT if kind == "daily" else MONDAY


def world(monkeypatch, *, tybot=(), views=None, grants=("E1", "H1"), designated=("E1",)):
    """팀(기획팀·조직장 T1)·본부(토목본부·본부장 H1)·CEO 지정(E1). 정책은 모두 꺼진 채 시작."""
    db = Db(now=DAILY_AT)
    db.report_policy = {
        "daily": policy("daily" in tybot, time(17)),
        "weekly": policy("weekly" in tybot, time(7, 30), 1),
    }
    db.view_policy = {k: view(False, ["weekly"]) for k in ("ceo", "cfo", "hq_head")}
    for key, kinds in (views or {}).items():
        db.view_policy[key] = view(True, kinds)
    db.employees = {
        "T1": {"org": "ABB110", "position": "공통"},
        "H1": {"org": "ABB300", "position": "공통"},
        "E1": {"org": "ABB110", "position": "팀원"},
    }
    db.identities = [
        ("T1", "mgmt", "UT1"),
        ("H1", "mgmt", "UH1"),
        ("H1", "exec", "XH1"),
        ("E1", "exec", "XE1"),
    ]
    db.designated = {"ceo": list(designated)}
    db.grants = set(grants)
    db.sources = {("mgmt", "C110"), ("mgmt", "C111"), ("mgmt", "C340")}
    install(monkeypatch, db)
    return db


def digests(db: Db, kind: str, channels=("C110", "C111", "C340")) -> None:
    for ch in channels:
        db.add_digest(kind, "mgmt", ch, _period(kind), f"{ch} 공정 현안")
    if kind == "weekly":
        db.nightly(NIGHTLY_DONE)


def _posts(client: Slack, user: str) -> list[str]:
    return [text for dm, text in client.posts if dm == f"D-{user}"]


# =============================================================================
# TYBot 조직장 보고 — 일일·주간
# =============================================================================


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_tybot_normal_send_reaches_the_manager_once(monkeypatch, kind):
    db = world(monkeypatch, tybot=(kind,))
    digests(db, kind)
    slack = Slack()
    tick(db, _at(kind), tybot={"mgmt": slack}, vip={})
    tick(db, later(_at(kind), 5), tybot={"mgmt": slack}, vip={})  # 다음 회차 — 다시 안 간다
    assert len(_posts(slack, "UT1")) == 1 and len(_posts(slack, "UH1")) == 1
    assert "C110 공정 현안" in _posts(slack, "UT1")[0]


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_tybot_policy_off_sends_nothing_and_says_why(monkeypatch, kind):
    db = world(monkeypatch, tybot=())
    digests(db, kind)
    slack = Slack()
    got = tick(db, _at(kind), tybot={"mgmt": slack}, vip={})
    assert slack.posts == [] and db.deliveries == [] and got["reason"] == "policy_off"
    lane = _lane(db, "tybot", kind)
    assert lane["blocked"] == "policy_off"


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_tybot_manager_without_slack_mapping_is_counted_not_sent(monkeypatch, kind):
    db = world(monkeypatch, tybot=(kind,))
    db.identities = [i for i in db.identities if i[0] != "T1"]
    digests(db, kind)
    slack = Slack()
    tick(db, _at(kind), tybot={"mgmt": slack}, vip={})
    assert _posts(slack, "UT1") == []
    assert _lane(db, "tybot", kind)["reasons"].get("no_recipient_mapping") == 1


def test_tybot_daily_waits_for_a_failed_finalize_and_sends_the_whole_day(monkeypatch):
    """당일 digest 확정이 실패하면 미룬다 — 일부 채널만 확정된 판으로 보내면 나머지가 영영 빠진다."""
    db = world(monkeypatch, tybot=("daily",))
    digests(db, "daily", channels=("C110",))  # 실패 전에 하나만 만들어졌다
    slack = Slack()
    tick(
        db,
        DAILY_AT,
        tybot={"mgmt": slack},
        vip={},
        finalize=lambda *a, **k: {"state": "failed", "retry": True},
    )
    assert slack.posts == []
    digests(db, "daily", channels=("C111",))  # 다음 회차에 확정이 끝났다
    tick(db, later(DAILY_AT, 5), tybot={"mgmt": slack}, vip={})
    (text,) = _posts(slack, "UT1")
    assert "C110 공정 현안" in text and "C111 공정 현안" in text


def test_tybot_weekly_waits_for_the_nightly_digest_before_sending(monkeypatch):
    """월 07:30 에 밤 digest 가 아직 돌고 있으면 미룬다(전에는 일부 채널 판으로 보내고 끝났다)."""
    db = world(monkeypatch, tybot=("weekly",))
    db.add_digest("weekly", "mgmt", "C110", WEEK, "C110 공정 현안")
    db.runs.append({"kind": "nightly", "state": "running", "started_at": NIGHTLY_DONE})
    slack = Slack()
    got = tick(db, MONDAY, tybot={"mgmt": slack}, vip={})
    assert slack.posts == [] and got["weeklyDigest"] == "digest_pending"
    db.add_digest("weekly", "mgmt", "C111", WEEK, "C111 공정 현안")
    db.runs[-1]["state"] = "done"
    tick(db, later(MONDAY, 60), tybot={"mgmt": slack}, vip={})
    (text,) = _posts(slack, "UT1")
    assert "C110 공정 현안" in text and "C111 공정 현안" in text


def test_tybot_weekly_missed_on_monday_is_caught_up_on_tuesday_once(monkeypatch):
    """월요일 회차가 통째로 돌지 않았다(타이머·서버 장애) → 화요일 회차가 지난주 보고를 보충한다."""
    db = world(monkeypatch, tybot=("weekly",))
    digests(db, "weekly")
    slack = Slack()
    tuesday = datetime(2026, 12, 15, 9, 0, tzinfo=KST)
    tick(db, tuesday, tybot={"mgmt": slack}, vip={})
    tick(db, datetime(2026, 12, 16, 9, 0, tzinfo=KST), tybot={"mgmt": slack}, vip={})
    (text,) = _posts(slack, "UT1")
    assert "2026-12-07 주" in text
    assert {r["report_id"] for r in db.deliveries if r["emp"] == "T1"} and all(
        db.reports[r["report_id"]]["period_start"] == WEEK for r in db.deliveries
    )


def test_tybot_weekly_catch_up_stops_at_the_last_finished_week(monkeypatch):
    """보충 상한은 직전 주 하나 — 다음 주 월요일이 되면 그 전 주는 더 보충하지 않는다."""
    db = world(monkeypatch, tybot=("weekly",))
    digests(db, "weekly")
    slack = Slack()
    next_monday_early = datetime(2026, 12, 21, 7, 0, tzinfo=KST)  # 정한 시각 전
    tick(db, next_monday_early, tybot={"mgmt": slack}, vip={})
    assert slack.posts == []


def test_tybot_weekly_turned_on_mid_week_does_not_back_send_last_week(monkeypatch):
    db = world(monkeypatch, tybot=("weekly",))
    db.report_policy["weekly"]["updated_at"] = datetime(2026, 12, 16, 10, 0, tzinfo=KST)  # 수요일
    digests(db, "weekly")
    slack = Slack()
    tick(db, datetime(2026, 12, 17, 9, 0, tzinfo=KST), tybot={"mgmt": slack}, vip={})
    assert slack.posts == []
    assert (
        _lane(db, "tybot", "weekly", datetime(2026, 12, 17, 9, 0, tzinfo=KST))["blocked"]
        == "catchup_blocked"
    )


def test_tybot_daily_missed_day_is_not_back_sent_next_day(monkeypatch):
    """일일은 당일 보고다. 하루를 놓쳐도 다음 날 전날 보고를 보내지 않는다(그날 저녁까지만 재시도)."""
    db = world(monkeypatch, tybot=("daily",))
    digests(db, "daily")  # 12-15 digest
    db.add_digest("daily", "mgmt", "C110", date(2026, 12, 16), "16일 현안")
    slack = Slack()
    tick(db, datetime(2026, 12, 16, 17, 5, tzinfo=KST), tybot={"mgmt": slack}, vip={})
    (text,) = _posts(slack, "UT1")
    assert "2026-12-16" in text and "C111 공정 현안" not in text


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_tybot_queued_old_revision_is_superseded_not_sent_twice(monkeypatch, kind):
    """재시도 대기 중에 판이 바뀌면 옛 판은 내리고 새 판 한 통만 간다(전에는 두 통)."""
    db = world(monkeypatch, tybot=(kind,))
    digests(db, kind, channels=("C110",))
    flaky = Slack(fail="ratelimited")
    tick(db, _at(kind), tybot={"mgmt": flaky}, vip={})
    assert [s for c, e, s in db.statuses("slack") if e == "T1"] == ["queued"]
    db.add_digest(kind, "mgmt", "C111", _period(kind), "C111 추가")  # 새 판
    ok = Slack()
    for d in db.deliveries:
        d["next_attempt_at"] = _at(kind)  # 재시도 시각 도래
    tick(db, later(_at(kind), 10), tybot={"mgmt": ok}, vip={})
    assert len(_posts(ok, "UT1")) == 1
    assert sorted(s for c, e, s in db.statuses("slack") if e == "T1") == ["cancelled", "sent"]


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_tybot_empty_does_not_block_a_later_revision_with_visible_blocks(monkeypatch, kind):
    """볼 블록이 없어 `empty` 였던 사람도 새 판에서 볼 채널이 생기면 받는다(받은 것이 아니다)."""
    db = world(monkeypatch, tybot=(kind,))
    digests(db, kind, channels=("C111",))
    slack = Slack(member=("C110",))
    tick(db, _at(kind), tybot={"mgmt": slack}, vip={})
    assert slack.posts == []
    db.add_digest(kind, "mgmt", "C110", _period(kind), "C110 새 현안")
    tick(db, later(_at(kind), 5), tybot={"mgmt": slack}, vip={})
    assert len(_posts(slack, "UT1")) == 1


# =============================================================================
# 본부장 인계 — VIPBot 이 못 하면 TYBot 이 보낸다, 둘 다 보내지 않는다
# =============================================================================


def test_hq_daily_still_goes_by_tybot_when_the_hq_view_is_weekly_only(monkeypatch):
    """본부장 관점이 주간만 켜져 있으면 본부장 일일은 조직장 보고가 맡는다(전에는 아무도 안 보냈다)."""
    db = world(monkeypatch, tybot=("daily",), views={"hq_head": ["weekly"]})
    digests(db, "daily")
    slack, vip = Slack(), Slack()
    tick(db, DAILY_AT, tybot={"mgmt": slack}, vip={"exec": vip})
    assert len(_posts(slack, "UH1")) == 1 and vip.posts == []


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_hq_head_gets_only_the_vip_report_when_vipbot_can_send(monkeypatch, kind):
    db = world(monkeypatch, tybot=(kind,), views={"hq_head": [kind]})
    digests(db, kind)
    slack, vip = Slack(), Slack()
    for minutes in (0, 5, 10):
        tick(db, later(_at(kind), minutes), tybot={"mgmt": slack}, vip={"exec": vip})
    assert _posts(slack, "UH1") == [] and len(_posts(vip, "XH1")) == 1
    assert len(_posts(slack, "UT1")) == 1  # 팀 조직장은 그대로


@pytest.mark.parametrize(
    "case",
    ["no_grant", "no_vip_client", "no_vip_mapping", "no_source"],
)
@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_hq_head_falls_back_to_tybot_when_vipbot_cannot_send(monkeypatch, kind, case):
    db = world(monkeypatch, tybot=(kind,), views={"hq_head": [kind]})
    digests(db, kind)
    vip_clients = {"exec": Slack()}
    if case == "no_grant":
        db.grants.discard("H1")
    elif case == "no_vip_client":
        vip_clients = {}
    elif case == "no_vip_mapping":
        db.identities = [i for i in db.identities if i != ("H1", "exec", "XH1")]
    else:
        db.sources = {("mgmt", "C110")}  # 토목본부 채널(C340)은 VIP 근거가 아니다
    slack = Slack()
    tick(db, _at(kind), tybot={"mgmt": slack}, vip=vip_clients)
    tick(db, later(_at(kind), 5), tybot={"mgmt": slack}, vip=vip_clients)
    assert len(_posts(slack, "UH1")) == 1
    assert all(_posts(c, "XH1") == [] for c in vip_clients.values())


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_hq_head_gets_tybot_after_a_vip_send_fails_and_never_both(monkeypatch, kind):
    """VIPBot 이 보내다 영구 실패하면 다음 회차에 조직장 보고가 간다. 그 뒤 VIPBot 은 다시 안 넣는다."""
    db = world(monkeypatch, tybot=(kind,), views={"hq_head": [kind]})
    digests(db, kind)
    slack, vip = Slack(), Slack(fail="user_not_found")
    tick(db, _at(kind), tybot={"mgmt": slack}, vip={"exec": vip})
    assert _posts(slack, "UH1") == []  # 첫 회차는 VIPBot 몫
    assert [s for c, e, s in db.statuses("vipbot") if e == "H1"] == ["failed"]
    vip.fail = ""
    db.add_digest(kind, "mgmt", "C340", _period(kind), "새 판")  # 판이 바뀌어도
    for minutes in (5, 10):
        tick(db, later(_at(kind), minutes), tybot={"mgmt": slack}, vip={"exec": vip})
    assert len(_posts(slack, "UH1")) == 1 and _posts(vip, "XH1") == []


# =============================================================================
# VIPBot 관점 보고 — 일일·주간
# =============================================================================


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_vip_normal_send_reaches_the_designated_ceo_once(monkeypatch, kind):
    db = world(monkeypatch, views={"ceo": [kind]})
    digests(db, kind)
    vip = Slack()
    for minutes in (0, 5):
        tick(db, later(_at(kind), minutes), tybot={}, vip={"exec": vip})
    (text,) = _posts(vip, "XE1")
    assert "CEO 관점" in text and "C110 공정 현안" in text


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_vip_policy_off_or_kind_off_sends_nothing(monkeypatch, kind):
    other = "weekly" if kind == "daily" else "daily"
    db = world(monkeypatch, views={"ceo": [other]})
    digests(db, kind)
    vip = Slack()
    tick(db, _at(kind), tybot={}, vip={"exec": vip})
    assert _posts(vip, "XE1") == []
    assert _lane(db, "vipbot", kind)["reasons"].get("kind_off") == 1
    db.view_policy["ceo"]["enabled"] = False
    assert _lane(db, "vipbot", kind)["blocked"] == "policy_off"


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_vip_without_a_designated_recipient_is_counted(monkeypatch, kind):
    db = world(monkeypatch, views={"ceo": [kind]}, designated=())
    digests(db, kind)
    got = tick(db, _at(kind), tybot={}, vip={"exec": Slack()})
    assert got["views"]["planned"][kind]["noRecipient"] == 1
    assert _lane(db, "vipbot", kind)["reasons"].get("no_recipient") == 1


def test_vip_without_a_vipbot_connection_says_so(monkeypatch):
    db = world(monkeypatch, views={"ceo": ["weekly"]})
    digests(db, "weekly")
    got = tick(db, MONDAY, tybot={}, vip={})
    assert got["views"]["reason"] == "vip_no_client"
    assert _lane(db, "vipbot", "weekly", vip_workspaces=[])["blocked"] == "vip_no_client"


def test_vip_daily_waits_for_a_busy_finalize(monkeypatch):
    db = world(monkeypatch, views={"ceo": ["daily"]})
    digests(db, "daily")
    vip = Slack()
    tick(db, DAILY_AT, tybot={}, vip={"exec": vip}, finalize=lambda *a, **k: {"state": "busy"})
    assert vip.posts == []
    tick(db, later(DAILY_AT, 5), tybot={}, vip={"exec": vip})
    assert len(_posts(vip, "XE1")) == 1


def test_vip_weekly_waits_for_the_nightly_digest(monkeypatch):
    db = world(monkeypatch, views={"ceo": ["weekly"]})
    db.add_digest("weekly", "mgmt", "C110", WEEK, "C110 공정 현안")
    vip = Slack()
    tick(db, MONDAY, tybot={}, vip={"exec": vip})
    assert vip.posts == []
    db.nightly(later(NIGHTLY_DONE, 200))
    tick(db, later(MONDAY, 120), tybot={}, vip={"exec": vip})
    assert len(_posts(vip, "XE1")) == 1


def test_vip_weekly_missed_on_monday_is_caught_up_once(monkeypatch):
    db = world(monkeypatch, views={"ceo": ["weekly"]})
    digests(db, "weekly")
    vip = Slack()
    for day in (15, 16, 18):
        tick(db, datetime(2026, 12, day, 9, 0, tzinfo=KST), tybot={}, vip={"exec": vip})
    (text,) = _posts(vip, "XE1")
    assert "2026-12-07 주" in text


def test_vip_weekly_view_turned_on_mid_week_is_not_back_sent(monkeypatch):
    db = world(monkeypatch, views={"ceo": ["weekly"]})
    db.view_policy["ceo"]["updated_at"] = datetime(2026, 12, 16, 10, 0, tzinfo=KST)
    digests(db, "weekly")
    vip = Slack()
    tick(db, datetime(2026, 12, 17, 9, 0, tzinfo=KST), tybot={}, vip={"exec": vip})
    assert vip.posts == []


def test_vip_hq_weekly_view_turned_on_mid_week_leaves_the_hq_to_tybot(monkeypatch):
    """보충하지 않는 관점을 「VIPBot 이 보낼 것」 으로 보고 넘기면 아무도 못 받는다."""
    db = world(monkeypatch, tybot=("weekly",), views={"hq_head": ["weekly"]})
    db.view_policy["hq_head"]["updated_at"] = datetime(2026, 12, 16, 10, 0, tzinfo=KST)
    digests(db, "weekly")
    slack, vip = Slack(), Slack()
    tick(db, datetime(2026, 12, 17, 9, 0, tzinfo=KST), tybot={"mgmt": slack}, vip={"exec": vip})
    assert len(_posts(slack, "UH1")) == 1 and vip.posts == []


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_vip_recipient_without_grant_gets_nothing(monkeypatch, kind):
    db = world(monkeypatch, views={"ceo": [kind]}, grants=())
    digests(db, kind)
    vip = Slack()
    tick(db, _at(kind), tybot={}, vip={"exec": vip})
    assert vip.posts == []
    assert [s for c, e, s in db.statuses("vipbot")] == ["failed"]
    assert _lane(db, "vipbot", kind)["reasons"].get("vip_no_grant") == 1


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_vip_slack_failure_is_reported_by_code(monkeypatch, kind):
    db = world(monkeypatch, views={"ceo": [kind]})
    digests(db, kind)
    tick(db, _at(kind), tybot={}, vip={"exec": Slack(fail="account_inactive")})
    lane = _lane(db, "vipbot", kind)
    assert lane["reasons"].get("slack_failed") == 1
    assert lane["stages"]["deliveries"]["errors"] == {"account_inactive": 1}


# =============================================================================
# 단계 현황(콘솔·진단 스크립트)
# =============================================================================


def _lane(db: Db, bot: str, kind: str, now: datetime | None = None, *, vip_workspaces=("exec",)):
    got = report_funnel.funnel(
        db,
        "/archive",
        now or _at(kind),
        timers={u: {"enabled": True} for u in report_funnel.TIMERS},
        vip_workspaces=list(vip_workspaces),
    )
    assert got["error"] == ""
    return next(p for p in got["pipelines"] if p["bot"] == bot and p["kind"] == kind)


def test_funnel_names_an_off_timer_and_carries_no_people(monkeypatch):
    db = world(monkeypatch, tybot=("daily",))
    digests(db, "daily")
    got = report_funnel.funnel(
        db,
        "/archive",
        DAILY_AT,
        timers={
            report_funnel.REPORT_TIMER: {"enabled": False},
            report_funnel.DIGEST_TIMER: {"enabled": True},
            report_funnel.ORG_SYNC_TIMER: {"enabled": True},
        },
        vip_workspaces=["exec"],
    )
    lane = next(p for p in got["pipelines"] if p["bot"] == "tybot" and p["kind"] == "daily")
    assert lane["blocked"] == "timer_off"
    text = repr(got["pipelines"])
    for secret in ("T1", "H1", "E1", "UT1", "XE1", "공정 현안"):
        assert secret not in text
    assert set(got["reasons"]) >= set(report_funnel.BLOCKING)


def test_funnel_without_timer_state_says_unknown(monkeypatch):
    db = world(monkeypatch, tybot=("daily",))
    got = report_funnel.funnel(db, "/archive", DAILY_AT, timers=None, vip_workspaces=["exec"])
    lane = next(p for p in got["pipelines"] if p["bot"] == "tybot" and p["kind"] == "daily")
    assert lane["reasons"].get("timer_unknown") == 1


def test_funnel_shows_missing_digest_and_handover_decisions(monkeypatch):
    db = world(monkeypatch, tybot=("daily",), views={"hq_head": ["daily"]})
    db.grants.discard("H1")
    digests(db, "daily", channels=("C340",))
    lane = _lane(db, "tybot", "daily")
    assert lane["reasons"].get("digest_missing") == 1  # 기획팀 채널에 digest 없음
    assert lane["stages"]["handover"] == {"vip_no_grant": 1}


def test_funnel_reports_the_weekly_digest_hold(monkeypatch):
    db = world(monkeypatch, tybot=("weekly",))
    lane = _lane(db, "tybot", "weekly")
    assert lane["blocked"] == "digest_pending"


def test_console_funnel_is_full_admin_only_and_reads_timer_state(monkeypatch):
    from contextlib import contextmanager

    from fastapi import HTTPException

    from tybot.console import app as console_app
    from tybot.console import org_report_routes as routes
    from tybot.console import timer_manager
    from tybot.console.auth import ConsoleUser

    db = world(monkeypatch, tybot=("daily",))
    monkeypatch.setattr(
        timer_manager,
        "snapshot",
        lambda: [
            {"unit": "tybot-org-report.timer", "enabled": False},
            {"unit": "tybot-channel-digest.timer", "enabled": True},
            {"unit": "tybot-org-sync.timer", "enabled": True},
            {"unit": "tybot-collect.timer", "enabled": True},
        ],
    )
    monkeypatch.setattr(report_funnel, "_vip_workspaces", lambda: ["exec"])
    monkeypatch.setattr(report_funnel, "_tybot_workspaces", lambda: ["mgmt"])

    @contextmanager
    def connect():
        yield db

    router = routes.build_router(
        current_user=console_app.current_user, require_admin=console_app._require_admin,
        check_write_request=lambda request: None, audit_event=lambda **kw: None, connect=connect,
    )
    get = next(r.endpoint for r in router.routes if r.path == "/api/org-reports/funnel")

    def user(all_workspaces):
        return ConsoleUser(email="owner@example.com", name="운영자", role="admin",
                           workspaces=frozenset({"mgmt"}), all_workspaces=all_workspaces)

    with pytest.raises(HTTPException) as caught:
        get(user=user(False))
    assert caught.value.status_code == 403
    got = get(user=user(True))
    lane = next(p for p in got["pipelines"] if p["bot"] == "tybot" and p["kind"] == "daily")
    assert lane["blocked"] == "timer_off"
    assert got["timers"]["tybot-org-report.timer"] == {"enabled": False}
    assert not any(s.startswith(("INSERT", "UPDATE", "DELETE")) for s in db.log)  # 읽기만


def test_tybot_lane_is_not_blocked_by_a_failed_hq_handover(monkeypatch):
    """VIPBot 이 없으면 본부장은 조직장 보고로 간다 — 조직장 갈래의 막힘이 아니다."""
    db = world(monkeypatch, tybot=("daily",), views={"hq_head": ["daily"]})
    digests(db, "daily")
    lane = _lane(db, "tybot", "daily", vip_workspaces=[])
    assert lane["stages"]["handover"] == {"vip_no_client": 1} and lane["blocked"] == ""


def test_deploy_never_turns_the_report_timers_back_on():
    """운영자가 꺼 둔 보고·조직 동기화 타이머를 배포가 다시 켜지 않는다(자동 요약만 처음 한 번)."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    update = (root / "deploy/update.sh").read_text(encoding="utf-8")
    for unit in ("tybot-org-report", "tybot-org-sync"):
        assert f"enable --now {unit}" not in update and f"enable {unit}" not in update
    install = (root / "deploy/install.sh").read_text(encoding="utf-8")
    assert "enable --now tybot-org-report" not in install
    # 정책 기본값은 꺼짐 그대로 — 스키마 재적용이 켠 정책을 덮지 않는다(ON CONFLICT DO NOTHING)
    org = (root / "deploy/sql/org_report_schema.sql").read_text(encoding="utf-8")
    view = (root / "deploy/sql/perspective_report_schema.sql").read_text(encoding="utf-8")
    assert "('daily', false, '17:00', NULL), ('weekly', false, '07:30', 1)" in org
    assert org.count("ON CONFLICT (kind) DO NOTHING") == 1
    assert "ON CONFLICT (perspective) DO NOTHING" in view

"""TYBot(조직장)·VIPBot(관점) 일일·주간 보고 DM 회귀 시험 (2026-12-16 미발송 조사·오너 결정).

오너 결정(2026-12-16):
- 일정 — 월 07:30 = 주간(직전 완료 주), 화~금 07:30 = 일간(전날 하루분, KST). 토·일 없음
- TYBot 조직장 보고 = 조직 '공통' 인원에게 채널별 요약. VIPBot 권한이 있는 '공통' 인원은 VIPBot
  조직장 관점(org_head) 조직별 요약도 받는다 — **둘 다** 받는다(12-10 「본부장은 한 통」 폐기)
- CEO·CFO·본부장 관점은 그대로

`org_report.run_once`(타이머 한 회차)를 상태가 남는 대역 DB 로 여러 번 돌린다(`report_scenario`).
새 런타임·Hermes·모델 호출 없이 기존 정책 표와 타이머 회차만 쓴다.
"""

from __future__ import annotations

from datetime import date, datetime, time

import pytest
from report_scenario import Db, Slack, install, later, policy, tick, view

from tybot import report_funnel
from tybot.channel_digest import KST

TUESDAY = datetime(2026, 12, 15, 7, 35, tzinfo=KST)
YESTERDAY = date(2026, 12, 14)  # 화요일 일간의 기간(월요일 하루)
MONDAY = datetime(2026, 12, 14, 7, 35, tzinfo=KST)
WEEK = date(2026, 12, 7)  # 월요일 주간의 기간(끝난 주)


def _period(kind: str) -> date:
    return YESTERDAY if kind == "daily" else WEEK


def _at(kind: str) -> datetime:
    return TUESDAY if kind == "daily" else MONDAY


def _nightly_for(kind: str) -> datetime:
    """그 기간이 끝난 뒤의 밤 digest 실행(04:20)."""
    return later(_at(kind), -195)


def world(monkeypatch, *, tybot=(), views=None, grants=("E1",), designated=("E1",)):
    """팀(기획팀·조직장 T1)·본부(토목본부·본부장 H1)·CEO 지정(E1). 정책은 모두 꺼진 채 시작.

    T1·H1 은 TYBot(mgmt)·VIPBot(exec) 워크스페이스에 모두 매핑돼 있다. VIPBot 권한은 `grants`.
    """
    db = Db(now=TUESDAY)
    db.report_policy = {
        "daily": policy("daily" in tybot, time(7, 30), weekdays=[2, 3, 4, 5]),
        "weekly": policy("weekly" in tybot, time(7, 30), 1),
    }
    db.view_policy = {k: view(False, ["weekly"]) for k in ("ceo", "cfo", "hq_head", "org_head")}
    for key, kinds in (views or {}).items():
        db.view_policy[key] = view(True, kinds)
    db.employees = {
        "T1": {"org": "ABB110", "position": "공통"},
        "H1": {"org": "ABB300", "position": "공통"},
        "E1": {"org": "ABB110", "position": "팀원"},
    }
    db.identities = [
        ("T1", "mgmt", "UT1"),
        ("T1", "exec", "XT1"),
        ("H1", "mgmt", "UH1"),
        ("H1", "exec", "XH1"),
        ("E1", "exec", "XE1"),
    ]
    db.designated = {"ceo": list(designated)}
    db.grants = set(grants)
    db.sources = {("mgmt", "C110"), ("mgmt", "C111"), ("mgmt", "C340")}
    install(monkeypatch, db)
    return db


def digests(db: Db, kind: str, channels=("C110", "C111", "C340"), *, period=None, nightly=True):
    for ch in channels:
        db.add_digest(kind, "mgmt", ch, period or _period(kind), f"{ch} 공정 현안")
    if nightly:
        db.nightly(_nightly_for(kind))


def _posts(client: Slack, user: str) -> list[str]:
    return [text for dm, text in client.posts if dm == f"D-{user}"]


# =============================================================================
# 일정 — 월 07:30 주간, 화~금 07:30 일간(전날), 토·일 없음
# =============================================================================


@pytest.mark.parametrize("day", [15, 16, 17, 18])  # 화~금
def test_tybot_daily_goes_tue_to_fri_at_0730_with_the_previous_day(monkeypatch, day):
    db = world(monkeypatch, tybot=("daily",))
    at = datetime(2026, 12, day, 7, 35, tzinfo=KST)
    prev = date(2026, 12, day - 1)
    digests(db, "daily", period=prev, nightly=False)
    db.nightly(datetime(2026, 12, day, 4, 20, tzinfo=KST))
    slack = Slack()
    tick(db, later(at, -10), tybot={"mgmt": slack}, vip={})  # 07:25 — 시각 전
    assert slack.posts == []
    tick(db, at, tybot={"mgmt": slack}, vip={})
    (text,) = _posts(slack, "UT1")
    assert f"일일 보고 · {prev.isoformat()} (전날)" in text


@pytest.mark.parametrize("day", [14, 19, 20])  # 월·토·일
def test_tybot_daily_is_not_sent_on_monday_or_the_weekend(monkeypatch, day):
    db = world(monkeypatch, tybot=("daily",))
    at = datetime(2026, 12, day, 9, 0, tzinfo=KST)
    digests(db, "daily", period=date(2026, 12, day - 1), nightly=False)
    db.nightly(datetime(2026, 12, day, 4, 20, tzinfo=KST))
    slack = Slack()
    got = tick(db, at, tybot={"mgmt": slack}, vip={})
    assert slack.posts == [] and got["reason"] == "not_due"


def test_monday_0730_sends_the_weekly_and_no_daily(monkeypatch):
    db = world(monkeypatch, tybot=("daily", "weekly"))
    digests(db, "weekly")
    digests(db, "daily", period=date(2026, 12, 13), nightly=False)  # 일요일 하루분(있어도 안 감)
    slack = Slack()
    got = tick(db, MONDAY, tybot={"mgmt": slack}, vip={})
    (text,) = _posts(slack, "UT1")
    assert "주간 보고 · 2026-12-07 주" in text and list(got["planned"]) == ["weekly"]


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_tybot_normal_send_reaches_every_manager_once(monkeypatch, kind):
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
    assert _lane(db, "tybot", kind)["blocked"] == "policy_off"


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_tybot_manager_without_slack_mapping_is_counted_not_sent(monkeypatch, kind):
    db = world(monkeypatch, tybot=(kind,))
    db.identities = [i for i in db.identities if i[0] != "T1"]
    digests(db, kind)
    slack = Slack()
    tick(db, _at(kind), tybot={"mgmt": slack}, vip={})
    assert _posts(slack, "UT1") == []
    assert _lane(db, "tybot", kind)["reasons"].get("no_recipient_mapping") == 1


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_report_waits_for_the_nightly_digest_then_sends_the_whole_period(monkeypatch, kind):
    """07:30 에 밤 digest 가 아직 돌고 있으면 미룬다 — 일부 채널 판으로 보내면 나머지가 영영 빠진다."""
    db = world(monkeypatch, tybot=(kind,))
    digests(db, kind, channels=("C110",), nightly=False)
    db.runs.append({"kind": "nightly", "state": "running", "started_at": _nightly_for(kind)})
    slack = Slack()
    got = tick(db, _at(kind), tybot={"mgmt": slack}, vip={})
    assert slack.posts == [] and got["digest"][kind] == "digest_pending"
    digests(db, kind, channels=("C111",), nightly=False)
    db.runs[-1]["state"] = "done"
    tick(db, later(_at(kind), 60), tybot={"mgmt": slack}, vip={})
    (text,) = _posts(slack, "UT1")
    assert "C110 공정 현안" in text and "C111 공정 현안" in text


def test_daily_digest_never_ready_goes_after_the_grace_with_what_exists(monkeypatch):
    db = world(monkeypatch, tybot=("daily",))
    digests(db, "daily", channels=("C110",), nightly=False)
    db.runs.append(
        {"kind": "nightly", "state": "deferred_budget", "started_at": _nightly_for("daily")}
    )
    slack = Slack()
    tick(db, TUESDAY, tybot={"mgmt": slack}, vip={})
    assert slack.posts == []
    got = tick(db, later(TUESDAY, 185), tybot={"mgmt": slack}, vip={})  # 유예 3시간 뒤
    assert got["digest"]["daily"] == "digest_partial" and len(_posts(slack, "UT1")) == 1


def test_missed_tuesday_slot_is_caught_up_the_same_day_but_not_the_next(monkeypatch):
    """화 07:30 회차가 돌지 않았다 → 화요일 안 보충, 수요일에는 월요일분을 보내지 않는다."""
    db = world(monkeypatch, tybot=("daily",))
    digests(db, "daily")  # 월요일분 + 화 04:20 밤 실행
    slack = Slack()
    tick(db, datetime(2026, 12, 15, 15, 0, tzinfo=KST), tybot={"mgmt": slack}, vip={})
    assert len(_posts(slack, "UT1")) == 1

    db2 = world(monkeypatch, tybot=("daily",))
    digests(db2, "daily")  # 월요일분은 있지만 화요일 회차는 끝내 돌지 않았다
    db2.nightly(datetime(2026, 12, 16, 4, 20, tzinfo=KST))  # 화요일분은 없음
    slack2 = Slack()
    tick(db2, datetime(2026, 12, 16, 7, 35, tzinfo=KST), tybot={"mgmt": slack2}, vip={})
    assert slack2.posts == [] and db2.deliveries == []


def test_tybot_weekly_missed_on_monday_is_caught_up_on_tuesday_once(monkeypatch):
    db = world(monkeypatch, tybot=("weekly",))
    digests(db, "weekly")
    slack = Slack()
    tick(db, datetime(2026, 12, 15, 9, 0, tzinfo=KST), tybot={"mgmt": slack}, vip={})
    tick(db, datetime(2026, 12, 16, 9, 0, tzinfo=KST), tybot={"mgmt": slack}, vip={})
    (text,) = _posts(slack, "UT1")
    assert "2026-12-07 주" in text


def test_tybot_weekly_catch_up_stops_at_the_last_finished_week(monkeypatch):
    db = world(monkeypatch, tybot=("weekly",))
    digests(db, "weekly")
    slack = Slack()
    tick(db, datetime(2026, 12, 21, 7, 0, tzinfo=KST), tybot={"mgmt": slack}, vip={})
    assert slack.posts == []


def test_tybot_weekly_turned_on_mid_week_does_not_back_send_last_week(monkeypatch):
    db = world(monkeypatch, tybot=("weekly",))
    db.report_policy["weekly"]["updated_at"] = datetime(2026, 12, 16, 10, 0, tzinfo=KST)
    digests(db, "weekly")
    slack = Slack()
    thursday = datetime(2026, 12, 17, 9, 0, tzinfo=KST)
    tick(db, thursday, tybot={"mgmt": slack}, vip={})
    assert slack.posts == []
    assert _lane(db, "tybot", "weekly", thursday)["blocked"] == "catchup_blocked"


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_tybot_queued_old_revision_is_superseded_not_sent_twice(monkeypatch, kind):
    db = world(monkeypatch, tybot=(kind,))
    digests(db, kind, channels=("C110",))
    tick(db, _at(kind), tybot={"mgmt": Slack(fail="ratelimited")}, vip={})
    assert [s for c, e, s in db.statuses("slack") if e == "T1"] == ["queued"]
    db.add_digest(kind, "mgmt", "C111", _period(kind), "C111 추가")  # 새 판
    ok = Slack()
    for d in db.deliveries:
        d["next_attempt_at"] = _at(kind)
    tick(db, later(_at(kind), 10), tybot={"mgmt": ok}, vip={})
    assert len(_posts(ok, "UT1")) == 1
    assert sorted(s for c, e, s in db.statuses("slack") if e == "T1") == ["cancelled", "sent"]


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_tybot_empty_does_not_block_a_later_revision_with_visible_blocks(monkeypatch, kind):
    db = world(monkeypatch, tybot=(kind,))
    digests(db, kind, channels=("C111",))
    slack = Slack(member=("C110",))
    tick(db, _at(kind), tybot={"mgmt": slack}, vip={})
    assert slack.posts == []
    db.add_digest(kind, "mgmt", "C110", _period(kind), "C110 새 현안")
    tick(db, later(_at(kind), 5), tybot={"mgmt": slack}, vip={})
    assert len(_posts(slack, "UT1")) == 1


# =============================================================================
# VIPBot 조직장 관점(org_head) — VIPBot 권한 '공통' 조직장은 두 통(slack + vipbot)
# =============================================================================


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_vip_granted_manager_gets_both_tybot_and_vipbot_org_summary(monkeypatch, kind):
    db = world(monkeypatch, tybot=(kind,), views={"org_head": [kind]}, grants=("T1",))
    digests(db, kind)
    slack, vip = Slack(), Slack()
    for minutes in (0, 5, 10):  # 여러 회차 — 경로마다 한 통
        tick(db, later(_at(kind), minutes), tybot={"mgmt": slack}, vip={"exec": vip})
    assert len(_posts(slack, "UT1")) == 1
    (text,) = _posts(vip, "XT1")
    assert "기획팀 조직장 관점" in text and "C110 공정 현안" in text and "C111 공정 현안" in text
    # 권한 없는 본부장(H1)은 TYBot 한 통만
    assert len(_posts(slack, "UH1")) == 1 and _posts(vip, "XH1") == []
    assert sorted(db.statuses()) == [
        ("slack", "H1", "sent"),
        ("slack", "T1", "sent"),
        ("vipbot", "T1", "sent"),
    ]


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_org_head_summary_covers_the_whole_subtree(monkeypatch, kind):
    db = world(monkeypatch, views={"org_head": [kind]}, grants=("H1",))
    digests(db, kind)
    vip = Slack()
    tick(db, _at(kind), tybot={}, vip={"exec": vip})
    (text,) = _posts(vip, "XH1")
    assert "토목본부 조직장 관점" in text and "C340 공정 현안" in text and "C110" not in text


@pytest.mark.parametrize("case", ["no_grant", "no_vip_mapping", "no_source", "no_vip_client"])
def test_org_head_without_vip_ability_leaves_only_the_tybot_report(monkeypatch, case):
    db = world(monkeypatch, tybot=("daily",), views={"org_head": ["daily"]}, grants=("T1",))
    digests(db, "daily")
    vip_clients = {"exec": Slack()}
    if case == "no_grant":
        db.grants.clear()
    elif case == "no_vip_mapping":
        db.identities = [i for i in db.identities if i != ("T1", "exec", "XT1")]
    elif case == "no_source":
        db.sources = set()
    else:
        vip_clients = {}
    slack = Slack()
    tick(db, TUESDAY, tybot={"mgmt": slack}, vip=vip_clients)
    assert len(_posts(slack, "UT1")) == 1
    assert all(_posts(c, "XT1") == [] for c in vip_clients.values())


def test_org_head_leaves_an_hq_to_the_hq_head_view_when_both_are_on(monkeypatch):
    """같은 종류로 본부장 관점이 켜져 있으면 본부는 본부장 관점 한 통 — VIPBot 두 통이 아니다."""
    db = world(
        monkeypatch,
        tybot=("weekly",),
        views={"org_head": ["weekly"], "hq_head": ["weekly"]},
        grants=("H1", "T1"),
    )
    digests(db, "weekly")
    slack, vip = Slack(), Slack()
    tick(db, MONDAY, tybot={"mgmt": slack}, vip={"exec": vip})
    (vip_text,) = _posts(vip, "XH1")
    assert "토목본부 본부장 관점" in vip_text
    assert len(_posts(slack, "UH1")) == 1  # TYBot 채널별 보고는 그대로
    assert len(_posts(vip, "XT1")) == 1  # 팀 조직장은 조직장 관점


# =============================================================================
# CEO·CFO·본부장 관점 — 기존 동작 유지(시각만 새 일정)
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
def test_hq_head_view_and_tybot_report_both_reach_the_hq_head(monkeypatch, kind):
    """12-10 「본부장은 한 통」 폐기 — 본부장 관점이 켜져도 조직장 보고(TYBot)는 그대로 간다."""
    db = world(monkeypatch, tybot=(kind,), views={"hq_head": [kind]}, grants=("H1",))
    digests(db, kind)
    slack, vip = Slack(), Slack()
    for minutes in (0, 5):
        tick(db, later(_at(kind), minutes), tybot={"mgmt": slack}, vip={"exec": vip})
    assert len(_posts(slack, "UH1")) == 1 and len(_posts(vip, "XH1")) == 1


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


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_vip_waits_for_the_nightly_digest(monkeypatch, kind):
    db = world(monkeypatch, views={"ceo": [kind]})
    digests(db, kind, nightly=False)
    vip = Slack()
    tick(db, _at(kind), tybot={}, vip={"exec": vip})
    assert vip.posts == []
    db.nightly(later(_at(kind), 30))
    tick(db, later(_at(kind), 60), tybot={}, vip={"exec": vip})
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
    db = world(monkeypatch, tybot=("daily",), views={"org_head": ["daily"]}, grants=("T1",))
    digests(db, "daily")
    got = report_funnel.funnel(
        db,
        "/archive",
        TUESDAY,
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
    for secret in ("T1", "H1", "E1", "UT1", "XE1", "XT1", "공정 현안"):
        assert secret not in text
    assert set(got["reasons"]) >= set(report_funnel.BLOCKING)


def test_funnel_without_timer_state_says_unknown(monkeypatch):
    db = world(monkeypatch, tybot=("daily",))
    got = report_funnel.funnel(db, "/archive", TUESDAY, timers=None, vip_workspaces=["exec"])
    lane = next(p for p in got["pipelines"] if p["bot"] == "tybot" and p["kind"] == "daily")
    assert lane["reasons"].get("timer_unknown") == 1


def test_funnel_shows_missing_digest_and_org_head_grants(monkeypatch):
    db = world(monkeypatch, tybot=("daily",), views={"org_head": ["daily"]}, grants=("T1",))
    digests(db, "daily", channels=("C340",))
    lane = _lane(db, "tybot", "daily")
    assert lane["reasons"].get("digest_missing") == 1  # 기획팀 채널에 digest 없음
    vip = _lane(db, "vipbot", "daily")
    units = {u["code"]: u for u in vip["stages"]["views"]["org_head"]}
    assert units["view:org_head:ABB110"]["grants"] == {"allowed": 1}
    assert units["view:org_head:ABB300"]["grants"] == {"vip_no_grant": 1}


@pytest.mark.parametrize("kind", ["daily", "weekly"])
def test_funnel_reports_the_digest_hold(monkeypatch, kind):
    db = world(monkeypatch, tybot=(kind,))
    assert _lane(db, "tybot", kind)["blocked"] == "digest_pending"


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
        current_user=console_app.current_user,
        require_admin=console_app._require_admin,
        check_write_request=lambda request: None,
        audit_event=lambda **kw: None,
        connect=connect,
    )
    get = next(r.endpoint for r in router.routes if r.path == "/api/org-reports/funnel")

    def user(all_workspaces):
        return ConsoleUser(
            email="owner@example.com",
            name="운영자",
            role="admin",
            workspaces=frozenset({"mgmt"}),
            all_workspaces=all_workspaces,
        )

    with pytest.raises(HTTPException) as caught:
        get(user=user(False))
    assert caught.value.status_code == 403
    got = get(user=user(True))
    lane = next(p for p in got["pipelines"] if p["bot"] == "tybot" and p["kind"] == "daily")
    assert lane["blocked"] == "timer_off"
    assert got["timers"]["tybot-org-report.timer"] == {"enabled": False}
    assert not any(s.startswith(("INSERT", "UPDATE", "DELETE")) for s in db.log)  # 읽기만


def test_deploy_never_turns_the_report_timers_back_on_and_keeps_operator_values():
    """운영자가 꺼 둔 보고·조직 동기화 타이머를 배포가 다시 켜지 않는다. 스키마 재적용은 정책 행의
    켜짐·시각을 덮지 않는다(새 열 weekdays 만 빈 일일 행에 기본값)."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    update = (root / "deploy/update.sh").read_text(encoding="utf-8")
    for unit in ("tybot-org-report", "tybot-org-sync"):
        assert f"enable --now {unit}" not in update and f"enable {unit}" not in update
    install = (root / "deploy/install.sh").read_text(encoding="utf-8")
    assert "enable --now tybot-org-report" not in install
    org = (root / "deploy/sql/org_report_schema.sql").read_text(encoding="utf-8")
    view_sql = (root / "deploy/sql/perspective_report_schema.sql").read_text(encoding="utf-8")
    assert (
        "('daily', false, '07:30', NULL, '{2,3,4,5}'), ('weekly', false, '07:30', 1, NULL)" in org
    )
    assert org.count("ON CONFLICT (kind) DO NOTHING") == 1
    assert (
        "UPDATE report_policy SET weekdays = '{2,3,4,5}' WHERE kind = 'daily' AND weekdays IS NULL"
        in org
    )
    assert "UPDATE report_policy SET enabled" not in org and "SET local_time" not in org
    assert "VALUES ('org_head', ARRAY['daily', 'weekly']::text[])" in view_sql
    assert "VALUES ('exec_teams', ARRAY['daily', 'weekly']::text[])" in view_sql
    # ceo·cfo·hq_head · org_head · exec_teams(2026-12-23) — 모두 「없으면 넣기」 뿐, 덮지 않는다
    assert view_sql.count("ON CONFLICT (perspective) DO NOTHING") == 3
    assert "UPDATE perspective_policy" not in view_sql

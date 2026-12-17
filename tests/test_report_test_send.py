"""보고 DM 시험 발송(2026-12-17) — 지정한 사람에게만, 전달 행 없이, 권한은 그대로.

조직장에게 가기 전에 운영자가 보고를 직접 받아 본다. 지키는 것:
- 지정한 Slack 사용자에게만 간다. 조직장에게는 가지 않는다
- `org_report_delivery` 행을 쓰지 않는다 — 뒤의 실제 발송을 막거나 대체하지 않는다
- 권한(TYBot 채널 멤버십 · VIPBot 권한·근거 채널 · stale)은 실제 발송과 같다. 매핑·권한이
  없으면 보내지 않고 사유 코드만 낸다
- 미리보기(dry-run)는 아무 것도 보내지도 쓰지도 않는다

대역은 `report_scenario`(상태가 남는 작은 DB·Slack). 사람 이름·실제 ID 는 쓰지 않는다.
"""

from __future__ import annotations

from datetime import date, time

import pytest
from report_scenario import Slack, policy, tick
from test_report_dm_delivery import TUESDAY, YESTERDAY, digests, world

from tybot import org_report as rep
from tybot import report_test_send as ts


def _tester_world(monkeypatch, **kw):
    """world + 시험 받는 사람 E1(팀원, mgmt 매핑 UE1). E1 은 조직장이 아니다."""
    db = world(monkeypatch, **kw)
    db.identities.append(("E1", "mgmt", "UE1"))
    return db


def _run(db, *, users=("UE1",), tybot=None, vip=None, dry_run=False, orgs=("ABB110",), **kw):
    return ts.run(
        db,
        "/archive",
        workspace="mgmt",
        slack_users=list(users),
        kind=kw.pop("kind", "daily"),
        now=TUESDAY,
        orgs=list(orgs) if orgs else None,
        tybot_client=tybot,
        vip_client=vip,
        dry_run=dry_run,
        **kw,
    )


def _status(got, user, bot):
    return [
        (r["org"], r["status"], r["code"])
        for r in got["results"]
        if r["user"] == user and r["bot"] == bot
    ]


def test_test_send_reaches_only_the_named_user_and_writes_no_delivery(monkeypatch):
    db = _tester_world(monkeypatch, grants=("E1",))
    digests(db, "daily")
    tybot, vip = Slack(), Slack()
    got = _run(db, tybot=tybot, vip=vip)
    assert got["periodStart"] == YESTERDAY.isoformat()  # 실제 회차와 같은 기간(전날)
    assert {dm for dm, _ in tybot.posts} == {"D-UE1"} and {dm for dm, _ in vip.posts} == {"D-UE1"}
    (text,) = [t for _, t in tybot.posts]
    assert text.startswith("🧪 [시험] 조직장 보고 미리보기 · 기획팀 · 2026-12-14 하루")
    assert "C110 공정 현안" in text and "C340" not in text  # 기획팀 채널만
    (vtext,) = [t for _, t in vip.posts]
    assert vtext.startswith("🧪 [시험] 조직장 관점(VIPBot) 미리보기 · 기획팀")
    assert db.deliveries == []  # 전달 행 없음 — 실제 발송을 막지 않는다
    assert _status(got, "UE1", "tybot") == [("ABB110", "sent", "")]
    assert got["totals"] == {"sent": 2}


def test_a_real_run_after_the_test_still_sends_to_managers(monkeypatch):
    db = _tester_world(monkeypatch, grants=("E1", "T1"), views={"org_head": ["daily"]})
    digests(db, "daily")
    _run(db, tybot=Slack(), vip=Slack())
    # 시험 뒤 정책을 켜고 실제 회차 — 조직장은 평소대로 받는다(같은 보고 id 를 재사용해도)
    db.report_policy["daily"] = policy(True, time(7, 30), weekdays=[2, 3, 4, 5])
    tybot, vip = Slack(), Slack()
    tick(db, TUESDAY, tybot={"mgmt": tybot}, vip={"mgmt": vip})
    assert any(dm == "D-UT1" for dm, _ in tybot.posts)
    assert any(dm == "D-UT1" for dm, _ in vip.posts)  # org_head 관점도
    assert not any(dm == "D-UE1" for dm, _ in tybot.posts + vip.posts)
    assert "[시험]" not in "".join(t for _, t in tybot.posts + vip.posts)


def test_dry_run_sends_and_writes_nothing(monkeypatch):
    db = _tester_world(monkeypatch, grants=("E1",))
    digests(db, "daily")
    tybot, vip = Slack(), Slack()
    got = _run(db, tybot=tybot, vip=vip, dry_run=True)
    assert tybot.posts == [] and vip.posts == []
    assert db.reports == {} and db.deliveries == []
    assert got["totals"] == {"would_send": 2} and got["summaryCalls"] == 1
    assert not any(s.startswith(("INSERT", "UPDATE")) for s in db.log)


def test_an_unmapped_user_gets_nothing(monkeypatch):
    db = _tester_world(monkeypatch)
    digests(db, "daily")
    tybot, vip = Slack(), Slack()
    got = _run(db, users=("UNOBODY",), tybot=tybot, vip=vip)
    assert tybot.posts == [] and vip.posts == []
    assert got["users"] == [{"user": "UNOBODY", "mapped": False, "code": "no_recipient_mapping"}]
    assert {r["code"] for r in got["results"]} == {"no_recipient_mapping"}


def test_an_inactive_employee_gets_nothing(monkeypatch):
    db = _tester_world(monkeypatch)
    db.employees["E1"]["active"] = False
    digests(db, "daily")
    tybot = Slack()
    got = _run(db, tybot=tybot, bots=("tybot",))
    assert tybot.posts == [] and _status(got, "UE1", "tybot") == [
        ("ABB110", "skipped", "inactive_employee")
    ]


def test_no_vipbot_grant_means_no_vipbot_dm_but_tybot_acl_still_applies(monkeypatch):
    db = _tester_world(monkeypatch, grants=())
    digests(db, "daily")
    tybot, vip = Slack(member={"C111"}), Slack()
    got = _run(db, tybot=tybot, vip=vip)
    assert vip.posts == []
    assert _status(got, "UE1", "vipbot") == [("ABB110", "skipped", "vip_no_grant:no_grant")]
    (text,) = [t for _, t in tybot.posts]
    assert "C111 공정 현안" in text and "C110 공정 현안" not in text  # 멤버인 채널만


def test_channel_acl_and_vip_sources_and_stale_are_the_real_gates(monkeypatch):
    db = _tester_world(monkeypatch, grants=("E1",))
    digests(db, "daily")
    db.sources = set()  # VIP 근거 채널 없음
    got = _run(db, tybot=Slack(member=()), vip=Slack())
    assert _status(got, "UE1", "tybot") == [("ABB110", "skipped", "empty")]
    assert _status(got, "UE1", "vipbot") == [("ABB110", "skipped", "vip_no_source")]
    for d in db.digests.values():
        d["stale"] = True
    got = _run(db, tybot=Slack(), vip=Slack())
    assert _status(got, "UE1", "tybot") == [("ABB110", "skipped", "digest_missing")]


def test_missing_clients_are_reported(monkeypatch):
    db = _tester_world(monkeypatch, grants=("E1",))
    digests(db, "daily")
    got = _run(db, tybot=None, vip=None)
    assert _status(got, "UE1", "tybot") == [("ABB110", "skipped", "no_client")]
    assert _status(got, "UE1", "vipbot") == [("ABB110", "skipped", "vip_no_client")]


def test_without_org_it_picks_targets_with_digests_and_lists_them(monkeypatch):
    db = _tester_world(monkeypatch)
    digests(db, "daily", channels=("C340",))  # 토목본부(하위 현장팀)만 digest 가 있다
    tybot = Slack(member={"C340"})
    got = _run(db, orgs=None, tybot=tybot, bots=("tybot",), max_orgs=1)
    assert [p["code"] for p in got["candidates"]] == ["ABB300"]
    assert [p["code"] for p in got["orgs"]] == ["ABB300"]
    assert {dm for dm, _ in tybot.posts} == {"D-UE1"}
    lines = "\n".join(ts.format_lines(got))
    assert "ABB300 토목본부" in lines and "--org" in lines


def test_unknown_org_and_date_override(monkeypatch):
    db = _tester_world(monkeypatch)
    digests(db, "daily", period=date(2026, 12, 10), nightly=False)
    got = _run(
        db, orgs=("abb110", "ZZZ999"), tybot=Slack(), bots=("tybot",), day=date(2026, 12, 10)
    )
    assert got["periodStart"] == "2026-12-10"
    assert [(p["code"], p["reason"]) for p in got["orgs"]] == [
        ("ABB110", ""),
        ("ZZZ999", "org_inactive"),
    ]
    assert ts.period_for("weekly", TUESDAY.date(), date(2026, 12, 10)) == date(2026, 12, 7)


def test_input_validation():
    assert ts.validate("tyit", ["U0ABC123"]) == ""
    assert ts.validate("tyit", []) and ts.validate("TY IT", ["U0ABC123"])
    assert ts.validate("tyit", ["not-an-id"])
    assert ts.validate("tyit", [f"U0ABC{i:03d}" for i in range(6)])


def test_cli_refuses_org_without_test_to():
    with pytest.raises(SystemExit):
        rep.main(["--org", "ABB110"])
    with pytest.raises(SystemExit):
        rep.main(["--test-to", "U0ABC123"])  # 워크스페이스 없음


# --- 실제 --kind daily 가 0통일 때 로그가 까닭을 말한다 ------------------------------


def test_a_forced_daily_without_digests_explains_why_nothing_went(monkeypatch):
    db = _tester_world(monkeypatch)
    got = rep.run_once(
        db, "/archive", TUESDAY, clients={"mgmt": Slack()}, vip_clients={}, forced="daily"
    )
    assert got["periods"] == {"daily": YESTERDAY.isoformat()}
    lines = rep.explain(got)
    assert any("digest 항목 없음" in line and "2026-12-14" in line for line in lines)


def test_an_already_sent_period_is_counted_not_silent(monkeypatch):
    db = _tester_world(monkeypatch)
    digests(db, "daily")
    clients = {"mgmt": Slack()}
    rep.run_once(db, "/archive", TUESDAY, clients=clients, vip_clients={}, forced="daily")
    again = rep.run_once(db, "/archive", TUESDAY, clients=clients, vip_clients={}, forced="daily")
    assert again["planned"]["daily"]["skipped"] == {"already_sent": 2}
    assert any("already_sent=2" in line for line in rep.explain(again))


def test_empty_for_members_is_explained(monkeypatch):
    db = _tester_world(monkeypatch)
    digests(db, "daily")
    got = rep.run_once(
        db, "/archive", TUESDAY, clients={"mgmt": Slack(member=())}, vip_clients={}, forced="daily"
    )
    assert any("empty" in line for line in rep.explain(got))


# --- 콘솔 ------------------------------------------------------------------------


def _console(db, monkeypatch, clients=(None, None)):
    from contextlib import contextmanager

    from tybot.console import app as console_app
    from tybot.console import org_report_routes as routes

    @contextmanager
    def connect():
        yield db

    audits = []
    monkeypatch.setattr(ts, "clients_for", lambda ws, bots: clients)
    router = routes.build_router(
        current_user=console_app.current_user,
        require_admin=console_app._require_admin,
        check_write_request=lambda request: None,
        audit_event=lambda **kw: audits.append(kw),
        connect=connect,
    )
    endpoints = {(next(iter(r.methods)), r.path): r.endpoint for r in router.routes}
    return endpoints[("POST", "/api/org-reports/test-send")], audits


def _admin(all_workspaces=True):
    from tybot.console.auth import ConsoleUser

    return ConsoleUser(
        email="owner@example.com",
        name="운영자",
        role="admin",
        workspaces=frozenset({"mgmt"}),
        all_workspaces=all_workspaces,
    )


def test_console_preview_then_send_is_full_admin_and_audited(monkeypatch):
    from fastapi import HTTPException

    from tybot.console.org_report_routes import TestSendBody

    db = _tester_world(monkeypatch, grants=("E1",))
    digests(db, "daily")
    from tybot.console import org_report_routes as routes

    monkeypatch.setattr(routes, "_now", lambda: TUESDAY)
    tybot, vip = Slack(), Slack()
    post, audits = _console(db, monkeypatch, (tybot, vip))
    body = TestSendBody(
        workspace="mgmt",
        slackUsers=["UE1"],
        kind="daily",
        orgs=["ABB110"],
        mode="preview",
        reason="미리 보기",
    )
    with pytest.raises(HTTPException) as caught:
        post(body=body, request=None, user=_admin(False))
    assert caught.value.status_code == 403
    got = post(body=body, request=None, user=_admin())
    assert got["dryRun"] is True and tybot.posts == [] and got["totals"] == {"would_send": 2}
    sent = post(body=body.model_copy(update={"mode": "send"}), request=None, user=_admin())
    assert sent["totals"] == {"sent": 2} and db.deliveries == []
    assert [a["action"] for a in audits] == ["org_report_test_send"] * 2
    assert audits[1]["metadata"]["mode"] == "send" and audits[1]["metadata"]["sent"] == 2


def test_console_rejects_bad_scope(monkeypatch):
    from fastapi import HTTPException
    from pydantic import ValidationError

    from tybot.console.org_report_routes import TestSendBody

    db = _tester_world(monkeypatch)
    post, _ = _console(db, monkeypatch)
    with pytest.raises(HTTPException) as caught:
        post(
            body=TestSendBody(
                workspace="mgmt", slackUsers=["bad"], kind="daily", mode="preview", reason="r"
            ),
            request=None,
            user=_admin(),
        )
    assert caught.value.status_code == 422
    with pytest.raises(ValidationError):
        TestSendBody(workspace="mgmt", slackUsers=["UE1"], kind="daily", mode="blast", reason="r")

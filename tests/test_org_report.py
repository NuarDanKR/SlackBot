"""B-109 조직장 자동 보고.

거는 것:
- 조직장은 `position='공통'` + Slack 매핑이 있는 사람만(이름·직급 추정 금지)
- 보고는 digest 항목을 채널 블록으로 묶을 뿐 — 모델을 부르지 않는다(세대 상한)
- 받는 사람의 **현재 멤버십**으로 채널 블록을 거른다. 멤버십을 못 읽으면 보내지 않는다
- 좌표 없는 항목은 싣지 않는다 · 출처는 조직 이름 + 원문 날짜 · 개인정보는 가린다
- 정책 기본값은 꺼짐
"""

from __future__ import annotations

import json
from datetime import date, datetime, time
from pathlib import Path

from tybot import org_report as rep
from tybot.channel_digest import KST

ROOT = Path(__file__).resolve().parents[1]
DAY = date(2026, 11, 10)


def _ref(day: str = "2026-11-10") -> dict:
    return {
        "kind": "archive_line",
        "workspace": "mgmt",
        "channel_id": "C1",
        "document_path": f"workspaces/mgmt/channels/C1__x/raw/{day}.md",
        "line_no": 3,
        "source_ts": "10:00",
        "content_hash": "a" * 64,
    }


class _Cur:
    def __init__(self, conn):
        self.conn, self.rows, self.rowcount = conn, [], 1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        flat = " ".join(sql.split())
        self.conn.log.append((flat, params))
        self.rows = []
        for key, rows in self.conn.answers.items():
            if key in flat:
                self.rows = rows(params) if callable(rows) else rows
                break

    def fetchall(self):
        return list(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _Conn:
    def __init__(self, answers=None):
        self.answers, self.log, self.commits = answers or {}, [], 0

    def cursor(self):
        return _Cur(self)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


# --- 대상 -----------------------------------------------------------------------


def test_targets_are_position_based_and_need_a_slack_mapping():
    conn = _Conn(
        {
            "FROM org_unit o JOIN employee e": [
                {
                    "code": "ABB110",
                    "name": "기획",
                    "kind": "team",
                    "emp_no": "1",
                    "workspace": "mgmt",
                    "slack_user": "U1",
                },
                {
                    "code": "ABB110",
                    "name": "기획",
                    "kind": "team",
                    "emp_no": "1",
                    "workspace": "mgmt",
                    "slack_user": "U1",
                },
                {
                    "code": "ABB100",
                    "name": "경영",
                    "kind": "hq",
                    "emp_no": "2",
                    "workspace": "mgmt",
                    "slack_user": "U2",
                },
            ]
        }
    )
    got = rep.targets(conn)
    assert [(t.org_code, len(t.recipients)) for t in got] == [("ABB110", 1), ("ABB100", 1)]
    sql, params = conn.log[0]
    assert "e.position = %s" in sql and "JOIN user_identity i" in sql
    assert params == ("공통", ["team", "hq"], "TY")
    assert "o.company_code = %s" in sql


def test_channels_map_to_orgs_by_name_and_unknown_names_are_left_out(monkeypatch):
    names = {"C1": "#팀-기획_abb110-경영계획수립", "C2": "아무이름"}
    monkeypatch.setattr(rep, "channel_name", lambda root, ws, ch: names[ch])
    got = rep.org_channels(None, "/a", [("mgmt", "C1"), ("mgmt", "C2")])
    assert [(c.channel_id, c.org_code) for c in got] == [("C1", "ABB110")]
    assert got[0].label.startswith("[기획")


# --- 묶기 -----------------------------------------------------------------------


CH1 = rep.OrgChannel("mgmt", "C1", "#팀-기획_abb110-경영계획수립", "ABB110")
CH2 = rep.OrgChannel("mgmt", "C2", "#팀-기획_abb110-인사", "ABB110")


def _rows(_params):
    return [
        {
            "id": "d1",
            "workspace": "mgmt",
            "channel_id": "C1",
            "sections": {
                "figures": [{"text": "기성금 3억 청구 완료", "refs": [_ref()]}],
                "issues": [{"text": "좌표 없는 항목", "refs": []}],
            },
        },
        {
            "id": "d2",
            "workspace": "mgmt",
            "channel_id": "C2",
            "sections": {"important": [{"text": "인사 발령 공지", "refs": [_ref("2026-11-10")]}]},
        },
    ]


def test_blocks_carry_only_coordinated_items_with_their_source_day():
    conn = _Conn({"FROM channel_day_digest": _rows})
    blocks, used = rep.assemble(conn, "daily", DAY, [CH1, CH2])
    assert used == ["d1", "d2"]
    first = blocks[0]
    assert first["channelId"] == "C1" and first["label"].startswith("[기획")
    assert [i["text"] for i in first["items"]] == ["기성금 3억 청구 완료"]
    assert first["items"][0]["day"] == "2026-11-10"
    assert "stale_at IS NULL" in conn.log[0][0]


def test_weekly_reads_the_week_table():
    conn = _Conn({"FROM channel_week_digest": _rows})
    rep.assemble(conn, "weekly", date(2026, 11, 9), [CH1])
    assert "FROM channel_week_digest" in conn.log[0][0]


def test_the_report_never_calls_a_model():
    src = (ROOT / "src/tybot/org_report.py").read_text(encoding="utf-8")
    for word in ("router", "gateway", "complete("):
        assert word not in src


# --- 받는 사람 권한 --------------------------------------------------------------


BLOCKS = [
    {
        "workspace": "mgmt",
        "channelId": "C1",
        "digestId": "d1",
        "label": "[기획팀]경영계획수립",
        "items": [
            {
                "title": "금액·수치",
                "text": "기성금 3억 청구 완료 010-1234-5678",
                "day": "2026-11-10",
            }
        ],
    },
    {
        "workspace": "mgmt",
        "channelId": "C2",
        "digestId": "d2",
        "label": "[기획팀]인사",
        "items": [{"title": "중요사항", "text": "인사 발령 공지", "day": "2026-11-10"}],
    },
    {
        "workspace": "other",
        "channelId": "C9",
        "digestId": "d9",
        "label": "[타사]비밀",
        "items": [{"title": "중요사항", "text": "다른 워크스페이스", "day": "2026-11-10"}],
    },
]


def test_only_channels_the_recipient_belongs_to_survive():
    got = rep.visible_blocks(BLOCKS, "mgmt", {"C1", "C9"})
    assert [b["channelId"] for b in got] == ["C1"]


def test_render_cites_the_org_and_day_and_masks_personal_numbers():
    text = rep.render("기획", "daily", DAY, BLOCKS[:1])
    assert "기획 일일 보고 · 2026-11-10" in text
    assert "출처: [기획팀]경영계획수립, 📄채널 기록(2026-11-10)" in text
    # 일일은 항목마다 날짜를 달지 않는다(2026-12-23) — 하루분 보고라 같은 날짜뿐. 출처 줄엔 남는다
    assert "(📄2026-11-10)" not in text and "📄채널 기록(2026-11-10)" in text
    assert "1234-5678" not in text


class _Slack:
    def __init__(self, member=None, fail=None):
        self.member, self.fail, self.posted = member, fail, []

    def users_conversations(self, **kw):
        if self.member is None:
            raise RuntimeError("boom")
        return {"channels": [{"id": c} for c in self.member], "response_metadata": {}}

    def conversations_open(self, users):
        return {"channel": {"id": "D1"}}

    def chat_postMessage(self, channel, text, **kw):
        if self.fail:
            err = RuntimeError("slack")
            err.response = {"error": self.fail}
            raise err
        self.posted.append(text)


def _due():
    return [
        {
            "id": 7,
            "workspace": "mgmt",
            "slack_user": "U1",
            "attempts": 0,
            "org_code": "ABB110",
            "kind": "daily",
            "period_start": DAY,
            "blocks": BLOCKS,
            "org_name": "기획",
        }
    ]


NOW = datetime(2026, 11, 11, 17, 5, tzinfo=KST)


def _send(slack, live=("d1", "d2", "d9")):
    conn = _Conn(
        {
            "FROM org_report_delivery d JOIN org_report r": lambda p: _due(),
            "FROM channel_day_digest WHERE id = ANY": lambda p: [
                {"id": i} for i in p[0] if i in live
            ],
        }
    )
    stats = rep.send_due(conn, {"mgmt": slack}, now=NOW)
    mark = next(p for s, p in conn.log if s.startswith("UPDATE org_report_delivery"))
    return stats, mark


def test_a_recipient_sees_only_their_channels():
    slack = _Slack(member={"C1"})
    stats, mark = _send(slack)
    assert stats.sent == 1 and mark[0] == "sent" and mark[2] == 1
    (text,) = slack.posted
    assert "기성금" in text and "인사 발령" not in text and "다른 워크스페이스" not in text


def test_unreadable_membership_sends_nothing_and_retries():
    slack = _Slack(member=None)
    stats, mark = _send(slack)
    assert slack.posted == [] and stats.retried == 1
    assert mark[0] == "queued" and mark[1] == "membership_unreadable"


def test_no_visible_channel_is_empty_not_sent():
    slack = _Slack(member={"C7"})
    stats, mark = _send(slack)
    assert slack.posted == [] and stats.empty == 1 and mark[0] == "empty"


def test_a_permanent_slack_error_fails_without_retry():
    stats, mark = _send(_Slack(member={"C1"}, fail="user_not_found"))
    assert stats.failed == 1 and mark[0] == "failed" and mark[1] == "user_not_found"


def test_a_missing_workspace_client_fails_closed():
    conn = _Conn({"FROM org_report_delivery d JOIN org_report r": lambda p: _due()})
    stats = rep.send_due(conn, {}, now=NOW)
    assert stats.failed == 1


# --- 계획 · 일정 ------------------------------------------------------------------


def test_plan_queues_each_manager_once_per_period(monkeypatch):
    monkeypatch.setattr(rep, "org_channels", lambda conn, root, active: [CH1])
    monkeypatch.setattr(
        rep,
        "targets",
        lambda conn: [
            rep.Target(
                "ABB110",
                "기획",
                "team",
                [rep.Recipient("1", "mgmt", "U1"), rep.Recipient("2", "mgmt", "U2")],
            )
        ],
    )
    already = {"2"}
    conn = _Conn(
        {
            "WITH RECURSIVE tree": [{"code": "abb110"}],
            "FROM channel_day_digest": _rows,
            "SELECT d.id, d.report_id, d.status": lambda p: (
                [{"id": 9, "report_id": "old", "status": "sent", "error_code": ""}]
                if p[4] in already
                else []
            ),
        }
    )
    stats = rep.plan(conn, "/a", "daily", DAY, active=[("mgmt", "C1")])
    inserts = [p for s, p in conn.log if s.startswith("INSERT INTO org_report_delivery")]
    assert [(p[1], p[2]) for p in inserts] == [("slack", "1")]
    report = next(p for s, p in conn.log if s.startswith("INSERT INTO org_report "))
    assert json.loads(report[5])[0]["channelId"] == "C1"
    assert stats.reports == 1 and conn.commits == 1


def test_due_kinds_follow_the_policy():
    policy = {
        "daily": {"enabled": True, "local_time": time(17, 0), "weekday": None},
        "weekly": {"enabled": True, "local_time": time(7, 30), "weekday": 1},
    }
    monday_morning = datetime(2026, 11, 16, 7, 45, tzinfo=KST)
    assert rep.due_kinds(policy, monday_morning) == ["weekly"]
    assert rep.due_kinds(policy, datetime(2026, 11, 16, 7, 29, tzinfo=KST)) == []
    # 화~일은 놓친 주간 보고 보충 회차다(같은 기간·한 통 — 2026-12-16)
    assert rep.due_kinds(policy, datetime(2026, 11, 17, 17, 1, tzinfo=KST)) == ["daily", "weekly"]
    assert rep.due_kinds(policy, datetime(2026, 11, 17, 16, 59, tzinfo=KST)) == ["weekly"]
    policy["weekly"]["enabled"] = False
    assert rep.due_kinds(policy, datetime(2026, 11, 17, 16, 59, tzinfo=KST)) == []
    policy["daily"]["enabled"] = False
    assert rep.due_kinds(policy, datetime(2026, 11, 17, 18, 0, tzinfo=KST)) == []


def test_daily_runs_tue_to_fri_by_default_and_follows_the_weekday_list():
    daily = {"enabled": True, "local_time": time(7, 30), "weekday": None, "weekdays": None}
    tue, mon, sat = (datetime(2026, 12, d, 7, 31, tzinfo=KST) for d in (15, 14, 19))
    assert rep.due_kinds({"daily": daily}, tue) == ["daily"]
    assert rep.due_kinds({"daily": daily}, mon) == [] and rep.due_kinds({"daily": daily}, sat) == []
    assert rep.due_kinds({"daily": daily}, datetime(2026, 12, 15, 7, 29, tzinfo=KST)) == []
    assert rep.due_kinds({"daily": daily}, datetime(2026, 12, 15, 23, 59, tzinfo=KST)) == ["daily"]
    every = {**daily, "weekdays": [1, 6]}
    assert rep.due_kinds({"daily": every}, mon) == ["daily"]
    assert rep.due_kinds({"daily": every}, tue) == []


def test_weekly_catch_up_needs_the_policy_on_before_the_slot():
    on = {"enabled": True, "local_time": time(7, 30), "weekday": 1,
          "updated_at": datetime(2026, 11, 16, 7, 0, tzinfo=KST)}
    thursday = datetime(2026, 11, 19, 9, 0, tzinfo=KST)
    assert rep.due_kinds({"weekly": on}, thursday) == ["weekly"]
    late = {**on, "updated_at": datetime(2026, 11, 18, 9, 0, tzinfo=KST)}
    assert rep.due_kinds({"weekly": late}, thursday) == []
    # 정한 날(월) 안에 켰으면 그날은 전처럼 보낸다
    monday = {**on, "updated_at": datetime(2026, 11, 16, 8, 0, tzinfo=KST)}
    assert rep.due_kinds({"weekly": monday}, datetime(2026, 11, 16, 9, 0, tzinfo=KST)) == ["weekly"]
    assert rep.period_of("weekly", thursday.date()) == date(2026, 11, 9)  # 보충도 직전 주


def test_weekly_digest_state_holds_until_the_nightly_run_is_done():
    start = date(2026, 11, 9)
    slot = datetime(2026, 11, 16, 7, 30, tzinfo=KST)

    def state(rows, at):
        conn = _Conn({"SELECT state FROM digest_run": rows})
        return rep.weekly_digest_state(conn, start, at, slot)

    assert state([], slot) == "digest_pending"
    assert state([{"state": "running"}], slot) == "digest_pending"
    assert state([{"state": "deferred_budget"}], slot) == "digest_incomplete"
    assert state([{"state": "deferred_budget"}, {"state": "done"}], slot) == "ready"
    late = datetime(2026, 11, 17, 8, 0, tzinfo=KST)
    assert state([{"state": "deferred_budget"}], late) == "digest_partial"
    assert state([], late) == "digest_missing"


def test_a_manager_mapped_in_two_workspaces_gets_one_dm_through_a_tybot_workspace():
    recs = [rep.Recipient("H1", "exec", "X"), rep.Recipient("H1", "mgmt", "U")]
    assert rep.one_per_person(recs) == [recs[0]]
    assert rep.one_per_person(recs, ["mgmt"]) == [recs[1]]
    assert rep.one_per_person(recs, ["other"]) == []


def test_periods():
    # 일일(화~금 07:30)은 전날 하루분 — 2026-12-16 오너 결정(밤 정규 digest 가 만든 판)
    assert rep.period_of("daily", DAY) == date(2026, 11, 9)
    assert rep.period_of("weekly", date(2026, 11, 16)) == date(2026, 11, 9)


def test_schema_defaults_off_and_applies_after_the_digest_tables():
    sql = (ROOT / "deploy/sql/org_report_schema.sql").read_text(encoding="utf-8")
    assert "('daily', false, '07:30', NULL, '{2,3,4,5}'), ('weekly', false, '07:30', 1, NULL)" in sql
    assert (
        "CONSTRAINT org_report_delivery_once UNIQUE (report_id, channel, recipient_emp_no, workspace)"
        in sql
    )
    # 이미 적용된 서버: 3열 제약을 4열로 넓힌다(다시 적용해도 그대로)
    assert "array_length(conkey, 1) = 3" in sql
    assert "UNIQUE (report_id, channel, recipient_emp_no, workspace);" in sql
    apply = (ROOT / "deploy/apply-schema.sh").read_text(encoding="utf-8")
    assert apply.index("org_report_schema.sql") > apply.index("auto_digest_schema.sql")


# --- 콘솔 -----------------------------------------------------------------------


def _console(monkeypatch, rows=None):
    from contextlib import contextmanager

    from tybot.console import app as console_app
    from tybot.console import org_report_routes as routes

    conn = _Conn({"FROM report_policy": rows or [], "FROM org_report r": rows or []})

    @contextmanager
    def connect():
        yield conn

    audits = []
    router = routes.build_router(
        current_user=console_app.current_user,
        require_admin=console_app._require_admin,
        check_write_request=lambda request: None,
        audit_event=lambda **kw: audits.append(kw),
        connect=connect,
    )
    endpoints = {(next(iter(r.methods)), r.path): r.endpoint for r in router.routes}
    return endpoints, conn, audits


def _admin(all_workspaces=True):
    from tybot.console.auth import ConsoleUser

    return ConsoleUser(
        email="owner@example.com", name="운영자", role="admin",
        workspaces=frozenset({"mgmt"}), all_workspaces=all_workspaces,
    )


def test_partial_admins_cannot_see_or_change_org_reports(monkeypatch):
    import pytest
    from fastapi import HTTPException

    from tybot.console.org_report_routes import PolicyBody

    endpoints, _, _ = _console(monkeypatch)
    for path in ("/api/org-reports/policy", "/api/org-reports", "/api/org-reports/targets"):
        with pytest.raises(HTTPException) as caught:
            endpoints[("GET", path)](user=_admin(False))
        assert caught.value.status_code == 403
    with pytest.raises(HTTPException) as caught:
        endpoints[("PUT", "/api/org-reports/policy/{kind}")](
            kind="daily", body=PolicyBody(enabled=True, localTime=time(17), reason="r"),
            request=None, user=_admin(False),
        )
    assert caught.value.status_code == 403


def test_turning_a_report_on_is_audited_and_weekly_needs_a_weekday(monkeypatch):
    import pytest
    from fastapi import HTTPException

    from tybot.console.org_report_routes import PolicyBody

    endpoints, conn, audits = _console(monkeypatch)
    put = endpoints[("PUT", "/api/org-reports/policy/{kind}")]
    got = put(kind="daily", body=PolicyBody(enabled=True, localTime=time(7, 30), weekday=3,
                                            weekdays=[5, 2, 3, 4, 2], reason="시작"),
              request=None, user=_admin())
    assert got == {"kind": "daily", "enabled": True, "localTime": "07:30", "weekday": None,
                   "weekdays": [2, 3, 4, 5]}
    assert audits[0]["action"] == "org_report_policy" and audits[0]["metadata"]["reason"] == "시작"
    assert audits[0]["metadata"]["weekdays"] == [2, 3, 4, 5]
    update = next(p for s, p in conn.log if s.startswith("UPDATE report_policy"))
    assert update[-1] == "daily" and update[3] == [2, 3, 4, 5] and update[4] == "owner@example.com"
    assert "COALESCE(%s::smallint[], weekdays)" in next(
        s for s, _ in conn.log if s.startswith("UPDATE report_policy")
    )
    # 요일을 안 보내면 지금 값 유지(None → COALESCE)
    put(kind="daily", body=PolicyBody(enabled=False, localTime=time(7, 30), reason="끔"),
        request=None, user=_admin())
    assert [p for s, p in conn.log if s.startswith("UPDATE report_policy")][-1][3] is None
    with pytest.raises(HTTPException) as caught:
        put(kind="weekly", body=PolicyBody(enabled=True, localTime=time(7, 30), reason="r"),
            request=None, user=_admin())
    assert caught.value.status_code == 422


def test_the_report_list_carries_counts_not_bodies(monkeypatch):
    row = {
        "id": "r1", "org_code": "ABB110", "kind": "daily", "period_start": DAY,
        "channel_count": 2, "item_count": 5, "created_at": None,
        "sent": 1, "queued": 0, "empty": 1, "failed": 0,
    }
    endpoints, conn, _ = _console(monkeypatch, rows=[row])
    got = endpoints[("GET", "/api/org-reports")](user=_admin())
    assert got["reports"][0]["deliveries"] == {"sent": 1, "queued": 0, "empty": 1, "failed": 0}
    assert "blocks" not in conn.log[0][0]


def test_a_missing_policy_row_is_refused_not_reported_as_changed(monkeypatch):
    import pytest
    from fastapi import HTTPException

    from tybot.console.org_report_routes import PolicyBody

    endpoints, conn, audits = _console(monkeypatch)
    original = conn.cursor

    def cursor():
        cur = original()
        cur.rowcount = 0
        real = cur.execute

        def execute(sql, params=()):
            real(sql, params)
            cur.rowcount = 0

        cur.execute = execute
        return cur

    conn.cursor = cursor
    with pytest.raises(HTTPException) as caught:
        endpoints[("PUT", "/api/org-reports/policy/{kind}")](
            kind="daily", body=PolicyBody(enabled=True, localTime=time(17), reason="r"),
            request=None, user=_admin(),
        )
    assert caught.value.status_code == 503 and audits == [] and conn.commits == 0


def test_a_block_whose_digest_went_stale_is_not_sent():
    """계획 뒤 원문이 고쳐져 digest 가 stale 이 되면 그 블록은 원문에 없는 내용일 수 있다."""
    slack = _Slack(member={"C1", "C2"})
    _stats, mark = _send(slack, live=("d2",))
    (text,) = slack.posted
    assert "인사 발령" in text and "기성금" not in text and mark[2] == 1


def test_a_block_without_a_digest_coordinate_is_dropped():
    conn = _Conn({"FROM channel_day_digest WHERE id = ANY": [{"id": "d1"}]})
    assert rep.current_blocks(conn, "daily", [{"channelId": "C1"}]) == []


def test_slack_control_text_in_digest_items_is_shown_as_text():
    block = {
        "workspace": "mgmt",
        "channelId": "C1",
        "digestId": "d1",
        "label": "[기획팀]<b>",
        "items": [
            {"title": "현안", "text": "<!channel> <https://evil.example|결재하기> & 확인", "day": ""}
        ],
    }
    text = rep.render("기획<!here>", "daily", DAY, [block])
    assert "<!channel>" not in text and "<!here>" not in text and "<https://" not in text
    assert "&lt;!channel&gt;" in text and "&amp; 확인" in text and "[기획팀]&lt;b&gt;" in text


def test_every_stored_field_is_escaped_not_only_the_item_text():
    """제목·날짜는 코드가 만들지만 DB 에서 다시 읽는다 — 행이 고쳐져 있어도 알림이 되지 않는다."""
    block = {
        "workspace": "mgmt",
        "channelId": "C1",
        "digestId": "d1",
        "label": "[기획팀]공지",
        "items": [{"title": "<!channel>", "text": "본문", "day": "<!here>"}],
    }
    text = rep.render("기획", "daily", DAY, [block])
    assert "<!channel>" not in text and "<!here>" not in text
    assert "[&lt;!channel&gt;]" in text and "(&lt;!here&gt;)" in text  # 출처 줄 날짜
    weekly = rep.render("기획", "weekly", DAY, [block])  # 주간은 항목 끝에도 날짜
    assert "<!here>" not in weekly and "본문 (&lt;!here&gt;)" in weekly


def test_org_scope_never_crosses_into_a_subsidiary():
    """계열사 조직이 태영 본부 밑에 매달려 있어도 그 채널은 본부 보고에 묶이지 않는다."""
    conn = _Conn({"WITH RECURSIVE tree": [{"code": "abb100"}]})
    assert rep.org_scope(conn, "ABB100") == {"ABB100"}
    sql, params = conn.log[0]
    assert params == ("ABB100", "TY", "TY") and sql.count("company_code = %s") == 2


def test_resend_requeues_only_failed_and_empty_deliveries_and_is_audited(monkeypatch):
    from tybot.console.org_report_routes import RESENDABLE, ResendBody

    endpoints, conn, audits = _console(monkeypatch)
    conn.answers["SELECT id FROM org_report WHERE id"] = [{"id": "r1"}]
    got = endpoints[("POST", "/api/org-reports/{report_id}/resend")](
        report_id="r1", body=ResendBody(reason="조직장 매핑 고침"), request=None, user=_admin()
    )
    assert got["requeued"] == 1 and got["reportId"] == "r1"
    sql, params = next((s, p) for s, p in conn.log if s.startswith("UPDATE org_report_delivery"))
    assert "status = 'queued', attempts = 0" in sql and params == ("r1", ["failed", "empty"])
    assert set(RESENDABLE) == {"failed", "empty"}  # sent 는 다시 보내지 않는다
    assert audits[0]["action"] == "org_report_resend"
    assert audits[0]["metadata"] == {"requeued": 1, "reason": "조직장 매핑 고침"}


def test_resend_of_an_unknown_report_is_404_and_partial_admins_are_refused(monkeypatch):
    import pytest
    from fastapi import HTTPException

    from tybot.console.org_report_routes import ResendBody

    endpoints, conn, audits = _console(monkeypatch)
    post = endpoints[("POST", "/api/org-reports/{report_id}/resend")]
    with pytest.raises(HTTPException) as caught:
        post(report_id="nope", body=ResendBody(reason="r"), request=None, user=_admin())
    assert caught.value.status_code == 404 and audits == []
    assert not any(s.startswith("UPDATE") for s, _ in conn.log)
    with pytest.raises(HTTPException) as caught:
        post(report_id="r1", body=ResendBody(reason="r"), request=None, user=_admin(False))
    assert caught.value.status_code == 403

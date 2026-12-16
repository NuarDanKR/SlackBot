"""B-110 VIPBot 관점 보고(CEO·CFO·본부장).

거는 것(2026-12-10 오너 결정):
- 기획·프로젝트금융·법무 → CEO, 회계·자금 → CFO, 토목·건축·투자사업본부 → 각 본부장
- 받는 사람은 관점 주인: CEO·CFO 는 콘솔 지정 사번, 본부장은 본부 '공통'
- LLM 없이 digest 항목을 고르고 순서만 바꾼다(세대 상한)
- 보내는 순간 VIPBot 사용 권한 + VIP 근거 채널로 거른다. 조직장 보고 발송기는 이 행을 안 읽는다
- 기본은 꺼짐. 시각은 조직장 보고 정책을 따르되 그 켜짐과는 무관
"""

from __future__ import annotations

from datetime import date, datetime, time
from pathlib import Path

import pytest

from tybot import bot_access
from tybot import org_report as rep
from tybot import perspective_report as pr
from tybot.channel_digest import KST

ROOT = Path(__file__).resolve().parents[1]
WEEK = date(2026, 11, 30)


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

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _item(section: str, text: str) -> dict:
    return {
        "section": section,
        "title": rep.SECTION_TITLES[section],
        "text": text,
        "day": "2026-12-01",
        "refs": [{"kind": "archive_line"}],
    }


def _block(ws: str, ch: str, *items) -> dict:
    return {
        "workspace": ws,
        "channelId": ch,
        "digestId": f"d-{ch}",
        "label": f"[팀]{ch}",
        "items": list(items),
    }


# --- 결정 고정 ---------------------------------------------------------------------


def test_the_owner_mapping_is_fixed_by_org_code():
    assert pr.PERSPECTIVES["ceo"].orgs == ("ABB110", "N12001", "ABB270")
    assert pr.PERSPECTIVES["cfo"].orgs == ("ABB210", "ABB220")
    hq = pr.PERSPECTIVES["hq_head"]
    assert hq.orgs == ("ABB300", "ABB500", "ABB1300") and hq.per_org and not hq.designated
    for p in pr.PERSPECTIVES.values():
        assert set(p.sections) <= set(rep.SECTION_TITLES)
        assert {"achievements", "issues", "problems", "risks"} <= set(p.sections)


def test_view_codes_round_trip():
    assert pr.parse_view(pr.view_code("ceo")) == ("ceo", "")
    assert pr.parse_view(pr.view_code("hq_head", "ABB300")) == ("hq_head", "ABB300")
    assert pr.parse_view("ABB110") is None and pr.parse_view("view:nope") is None


def test_the_view_uses_the_common_gateway_never_hermes():
    """머리 요약만 모델을 부르고, 그것도 공통 gateway 다(Hermes·전문 봇 경로 없음)."""
    for name in ("perspective_report.py", "perspective_summary.py"):
        src = (ROOT / "src/tybot" / name).read_text(encoding="utf-8")
        for word in ("specialist", "hermes", "Hermes", "AnswerEngine"):
            assert word not in src.replace("Hermes 를 부르지 않는다", "").replace(
                "Hermes 가 아니다", ""
            ), (name, word)
    report = (ROOT / "src/tybot/perspective_report.py").read_text(encoding="utf-8")
    assert "complete(" not in report  # 보고 조립 자체는 모델을 부르지 않는다


# --- 관점으로 고르기 ---------------------------------------------------------------


def test_shape_keeps_perspective_sections_in_perspective_order():
    blocks = [
        _block(
            "mgmt", "C1", _item("achievements", "a"), _item("schedule", "s"), _item("risks", "r")
        ),
        _block("mgmt", "C2", _item("schedule", "only schedule")),
    ]
    got = pr.shape(blocks, pr.PERSPECTIVES["ceo"], "ABB110", "기획팀")
    assert len(got) == 1  # 관점 섹션이 없는 블록은 뺀다
    assert [i["section"] for i in got[0]["items"]] == ["risks", "achievements"]
    assert got[0]["orgCode"] == "ABB110" and got[0]["orgName"] == "기획팀"
    cfo = pr.shape(
        [_block("mgmt", "C1", _item("risks", "r"), _item("figures", "f"))],
        pr.PERSPECTIVES["cfo"],
        "ABB210",
        "회계팀",
    )
    assert [i["section"] for i in cfo[0]["items"]] == ["figures", "risks"]


# --- 계획 ------------------------------------------------------------------------


def _plan_conn(heads=None):
    return _Conn(
        {
            "FROM perspective_recipient r": [
                {"emp_no": "E1", "workspace": "exec", "slack_user": "U1"},
                {"emp_no": "E1", "workspace": "exec2", "slack_user": "U9"},
            ],
            "FROM org_unit o JOIN employee e": heads
            or [{"emp_no": "H1", "workspace": "exec", "slack_user": "U2"}],
            "SELECT code, name FROM org_unit": [
                {"code": "ABB110", "name": "기획팀"},
                {"code": "ABB270", "name": "법무팀"},
                {"code": "ABB300", "name": "토목본부"},
                {"code": "ABB500", "name": "건축본부"},
            ],
        }
    )


@pytest.fixture
def stub_assembly(monkeypatch):
    monkeypatch.setattr(
        rep,
        "org_channels",
        lambda conn, root, active: [
            rep.OrgChannel("mgmt", "C110", "#팀-기획", "ABB110"),
            rep.OrgChannel("mgmt", "C270", "#팀-법무", "ABB270"),
            rep.OrgChannel("mgmt", "C340", "#팀-토목현장", "ABB340"),
        ],
    )
    monkeypatch.setattr(
        rep, "org_scope", lambda conn, org: {org, "ABB340"} if org == "ABB300" else {org}
    )

    def assemble(conn, kind, start, channels):
        blocks = [
            _block(c.workspace, c.channel_id, _item("risks", "r"), _item("schedule", "s"))
            for c in channels
        ]
        return blocks, [b["digestId"] for b in blocks]

    monkeypatch.setattr(rep, "assemble", assemble)


def test_nothing_is_planned_while_every_perspective_is_off(stub_assembly):
    conn = _plan_conn()
    stats = pr.plan(conn, "/a", "weekly", WEEK, vip_workspaces=["exec"], policy={}, active=[])
    assert stats.reports == 0 and not any("INSERT" in s for s, _ in conn.log)


def test_ceo_view_bundles_its_teams_and_queues_a_vipbot_delivery(stub_assembly):
    conn = _plan_conn()
    policy = {"ceo": {"enabled": True, "kinds": ["weekly"]}}
    stats = pr.plan(conn, "/a", "weekly", WEEK, vip_workspaces=["exec"], policy=policy, active=[])
    assert stats.reports == 1 and stats.deliveries == 1  # 같은 사번은 한 번만
    report = next(p for s, p in conn.log if s.startswith("INSERT INTO org_report ("))
    assert report[1] == "view:ceo"
    import json

    blocks = json.loads(report[5])
    assert [b["orgName"] for b in blocks] == ["기획팀", "법무팀"]  # 비활성·없는 N12001 은 빠진다
    assert all(i["section"] == "risks" for b in blocks for i in b["items"])
    delivery = next(p for s, p in conn.log if s.startswith("INSERT INTO org_report_delivery"))
    assert delivery[1] == "vipbot" and delivery[2] == "E1"
    designated = next(p for s, p in conn.log if "FROM perspective_recipient r" in s)
    assert designated == ("ceo", ["exec"])  # VIPBot 워크스페이스의 매핑만


def test_daily_is_not_planned_when_only_weekly_is_on(stub_assembly):
    conn = _plan_conn()
    stats = pr.plan(
        conn,
        "/a",
        "daily",
        WEEK,
        vip_workspaces=["exec"],
        policy={"ceo": {"enabled": True, "kinds": ["weekly"]}},
        active=[],
    )
    assert stats.reports == 0


def test_hq_head_views_are_per_hq_and_go_to_the_hq_common_member(stub_assembly):
    conn = _plan_conn()
    pr.plan(
        conn,
        "/a",
        "weekly",
        WEEK,
        vip_workspaces=["exec"],
        policy={"hq_head": {"enabled": True, "kinds": ["weekly"]}},
        active=[],
    )
    codes = [p[1] for s, p in conn.log if s.startswith("INSERT INTO org_report (")]
    assert codes == ["view:hq_head:ABB300"]  # 건축본부는 채널 블록이 없고 투자본부는 비활성
    head_sql = [p for s, p in conn.log if "e.position = %s" in s]
    assert head_sql[0][:3] == ("공통", "ABB300", "TY")


def test_nobody_to_receive_means_no_report(stub_assembly):
    conn = _plan_conn()
    conn.answers["FROM perspective_recipient r"] = []
    stats = pr.plan(
        conn,
        "/a",
        "weekly",
        WEEK,
        vip_workspaces=["exec"],
        policy={"ceo": {"enabled": True, "kinds": ["weekly"]}},
        active=[],
    )
    assert stats.reports == 0


def test_timing_follows_the_org_report_clock_but_not_its_switch():
    report_policy = {
        "daily": {"enabled": False, "local_time": time(17), "weekday": None},
        "weekly": {"enabled": False, "local_time": time(7, 30), "weekday": 1},
    }
    monday = datetime(2026, 12, 7, 8, 0, tzinfo=KST)
    on = {"ceo": {"enabled": True, "kinds": ["weekly"]}}
    assert pr.due_kinds(report_policy, on, monday) == ["weekly"]
    assert (
        pr.due_kinds(report_policy, {"ceo": {"enabled": False, "kinds": ["weekly"]}}, monday) == []
    )
    assert pr.due_kinds(report_policy, on, datetime(2026, 12, 7, 7, 0, tzinfo=KST)) == []
    # 화~일은 놓친 주간 보고 보충 회차(2026-12-16). 관점마다 켠 시각은 catchup_policy 가 본다
    assert pr.due_kinds(report_policy, on, datetime(2026, 12, 8, 8, 0, tzinfo=KST)) == ["weekly"]
    late = {"ceo": {"enabled": True, "kinds": ["weekly"],
                    "updated_at": datetime(2026, 12, 8, 9, 0, tzinfo=KST)}}
    got = pr.catchup_policy(late, report_policy, datetime(2026, 12, 9, 8, 0, tzinfo=KST))
    assert got["ceo"]["kinds"] == []
    assert pr.catchup_policy(late, report_policy, monday) == late  # 정한 날은 전처럼


# --- 보내기 ----------------------------------------------------------------------


class _Client:
    def __init__(self):
        self.posts = []

    def conversations_open(self, users):
        return {"channel": {"id": "D1"}}

    def chat_postMessage(self, **kw):
        self.posts.append(kw)


def _send_conn(blocks):
    return _Conn(
        {
            "WHERE d.status = 'queued' AND d.channel = %s": [
                {
                    "id": 1,
                    "workspace": "exec",
                    "slack_user": "U1",
                    "attempts": 0,
                    "org_code": "view:ceo",
                    "kind": "weekly",
                    "period_start": WEEK,
                    "blocks": blocks,
                }
            ],
            "FROM bot_source_channel": [{"workspace": "mgmt", "channel_id": "C110"}],
            "SELECT code, name FROM org_unit": [],
            "FROM channel_week_digest WHERE id = ANY": [{"id": "d-C110"}, {"id": "d-C270"}],
        }
    )


def _blocks():
    a = _block("mgmt", "C110", _item("risks", "공사비 <!channel> 상승"))
    b = _block("mgmt", "C270", _item("risks", "소송"))
    a.update(orgCode="ABB110", orgName="기획팀")
    b.update(orgCode="ABB270", orgName="법무팀")
    return [a, b]


def test_send_filters_to_vip_source_channels_and_escapes(monkeypatch):
    monkeypatch.setattr(
        bot_access, "may_use_bot", lambda conn, **kw: bot_access.Decision(True, "allowed", "E1")
    )
    conn = _send_conn(_blocks())
    client = _Client()
    stats = pr.send_due(conn, {"exec": client})
    assert stats.sent == 1
    text = client.posts[0]["text"]
    assert "CEO 관점 주간 보고" in text and "━ *기획팀*" in text
    assert "법무팀" not in text  # VIP 근거 채널이 아니다
    assert "<!channel>" not in text and "&lt;!channel&gt;" in text
    mark = next(p for s, p in conn.log if s.startswith("UPDATE org_report_delivery"))
    assert mark[0] == "sent" and mark[2] == 1


def test_a_recipient_without_vipbot_access_gets_nothing(monkeypatch):
    monkeypatch.setattr(
        bot_access, "may_use_bot", lambda conn, **kw: bot_access.Decision(False, "no_grant")
    )
    conn = _send_conn(_blocks())
    client = _Client()
    stats = pr.send_due(conn, {"exec": client})
    assert stats.failed == 1 and client.posts == []
    mark = next(p for s, p in conn.log if s.startswith("UPDATE org_report_delivery"))
    assert mark[:2] == ("failed", "no_grant")


def test_org_report_sender_never_reads_vipbot_rows():
    assert "d.channel = 'slack'" in " ".join(rep._DUE.split())


def test_the_nightly_org_report_job_runs_the_views():
    src = (ROOT / "src/tybot/org_report.py").read_text(encoding="utf-8")
    assert "perspective_report.run(" in src


def test_run_skips_when_the_schema_is_missing():
    class Broken(_Conn):
        def cursor(self):
            raise RuntimeError("relation perspective_policy does not exist")

    assert pr.run(Broken(), "/a", datetime(2026, 12, 7, 8, tzinfo=KST)) == {
        "skipped": "policy_unreadable"
    }


# --- 스키마 ----------------------------------------------------------------------


def test_schema_defaults_off_adds_the_vipbot_route_and_applies_after_org_report():
    sql = (ROOT / "deploy/sql/perspective_report_schema.sql").read_text(encoding="utf-8")
    assert "enabled      boolean NOT NULL DEFAULT false" in sql
    assert "CHECK (channel IN ('slack', 'email', 'vipbot'))" in sql
    assert "perspective IN ('ceo', 'cfo')" in sql  # 본부장은 지정하지 않는다
    apply = (ROOT / "deploy/apply-schema.sh").read_text(encoding="utf-8")
    assert apply.index("perspective_report_schema.sql") > apply.index("org_report_schema.sql")


# --- 콘솔 ------------------------------------------------------------------------


def _user(all_workspaces=True):
    from tybot.console.auth import ConsoleUser

    return ConsoleUser(
        email="owner@example.com",
        name="운영자",
        role="admin",
        workspaces=frozenset({"mgmt"}),
        all_workspaces=all_workspaces,
    )


def _routes(conn):
    from tybot.console import perspective_report_routes as routes
    from tybot.console.app import _require_admin

    audits = []
    router = routes.build_router(
        current_user=lambda: None,
        require_admin=_require_admin,
        check_write_request=lambda request: None,
        audit_event=lambda **kw: audits.append(kw),
        connect=lambda: conn,
    )
    return {(next(iter(r.methods)), r.path): r.endpoint for r in router.routes}, audits


def test_console_is_full_admin_only_and_hq_heads_are_not_designated():
    from fastapi import HTTPException

    from tybot.console.perspective_report_routes import RecipientsBody

    endpoints, _ = _routes(_Conn())
    with pytest.raises(HTTPException) as caught:
        endpoints[("GET", "/api/perspective-reports")](user=_user(False))
    assert caught.value.status_code == 403
    with pytest.raises(HTTPException) as caught:
        endpoints[("PUT", "/api/perspective-reports/{key}/recipients")](
            key="hq_head", body=RecipientsBody(empNos=["1"], reason="r"), request=None, user=_user()
        )
    assert caught.value.status_code == 422


def test_designating_unknown_employees_is_refused_and_valid_ones_are_audited(monkeypatch):
    from fastapi import HTTPException

    from tybot.console.perspective_report_routes import PolicyBody, RecipientsBody

    monkeypatch.setattr(
        bot_access, "decide_for_emp", lambda conn, **kw: bot_access.Decision(False, "no_grant")
    )
    conn = _Conn({"SELECT emp_no FROM employee": [{"emp_no": "E1"}]})
    endpoints, audits = _routes(conn)
    put = endpoints[("PUT", "/api/perspective-reports/{key}/recipients")]
    with pytest.raises(HTTPException) as caught:
        put(
            key="ceo",
            body=RecipientsBody(empNos=["E1", "E9"], reason="r"),
            request=None,
            user=_user(),
        )
    assert caught.value.status_code == 422
    got = put(
        key="ceo", body=RecipientsBody(empNos=["E1"], reason="CEO 지정"), request=None, user=_user()
    )
    assert got["recipients"] == [{"empNo": "E1", "vipbot": "no_grant"}]  # 권한 없음이 바로 보인다
    assert audits[-1]["action"] == "perspective_report_recipients"
    policy = endpoints[("PUT", "/api/perspective-reports/{key}/policy")](
        key="cfo",
        body=PolicyBody(enabled=True, kinds=["weekly", "weekly"], reason="시작"),
        request=None,
        user=_user(),
    )
    assert policy == {"key": "cfo", "enabled": True, "kinds": ["weekly"]}


def test_console_registers_the_routes():
    src = (ROOT / "src/tybot/console/app.py").read_text(encoding="utf-8")
    assert "perspective_report_routes.build_router(" in src


# --- 본부장은 한 통 · 자기 본부 하위만 (2026-12-10 오너 결정) ---------------------------


def _org_report_conn(hq_on: bool):
    return _Conn(
        {
            "FROM perspective_policy": [{"perspective": "hq_head", "enabled": hq_on, "kinds": ["weekly"]}],
            "FROM org_unit o JOIN employee e": [
                {"code": "ABB300", "name": "토목본부", "kind": "hq", "emp_no": "H1", "workspace": "mgmt",
                 "slack_user": "U1"},
                {"code": "ABB110", "name": "기획팀", "kind": "team", "emp_no": "T1", "workspace": "mgmt",
                 "slack_user": "U2"},
            ],
        }
    )


@pytest.mark.parametrize(
    "hq_on, vip, expected",
    [
        (True, "ready", ["ABB110"]),  # VIPBot 이 보낼 수 있다 → 본부장은 VIPBot 한 통
        (True, "unknown", ["ABB110", "ABB300"]),  # VIPBot 연결을 모른다 → 조직장 보고가 맡는다
        (False, "ready", ["ABB110", "ABB300"]),
    ],
)
def test_org_report_skips_hqs_whose_head_gets_the_view(stub_assembly, monkeypatch, hq_on, vip, expected):
    monkeypatch.setattr(
        bot_access, "decide_for_emp", lambda conn, **kw: bot_access.Decision(True, "allowed")
    )
    monkeypatch.setattr(
        bot_access, "source_channels", lambda conn, **kw: frozenset({("mgmt", "C340")})
    )
    monkeypatch.setattr(rep, "current_blocks", lambda conn, kind, blocks: blocks)
    conn = _org_report_conn(hq_on)
    conn.answers["SELECT code, name FROM org_unit"] = [{"code": "ABB300", "name": "토목본부"}]
    # 본부장 질의(_HEAD_SQL)가 대상 질의보다 먼저 맞도록 앞에 둔다
    conn.answers = {
        "WHERE o.code = %s": [{"emp_no": "H1", "workspace": "exec", "slack_user": "X1"}],
        **conn.answers,
    }
    rep.plan(conn, "/a", "weekly", WEEK, active=[],
             vip_workspaces=["exec"] if vip == "ready" else None)
    codes = [p[1] for s, p in conn.log if s.startswith("INSERT INTO org_report (")]
    assert sorted(codes) == expected


def test_org_report_still_runs_when_the_view_schema_is_missing(stub_assembly, monkeypatch):
    def broken(conn):
        raise RuntimeError("relation perspective_policy does not exist")

    monkeypatch.setattr(pr, "load_policy", broken)
    conn = _org_report_conn(True)
    rep.plan(conn, "/a", "weekly", WEEK, active=[])
    codes = [p[1] for s, p in conn.log if s.startswith("INSERT INTO org_report (")]
    assert "ABB300" in codes


def test_an_hq_view_holds_only_its_own_subtree(monkeypatch):
    """토목본부 보고에 건축본부 하위 채널이 섞이지 않는다 — 범위는 그 본부의 하위 조직뿐."""
    monkeypatch.setattr(rep, "org_channels", lambda conn, root, active: [
        rep.OrgChannel("mgmt", "C340", "#팀-토목현장", "ABB340"),  # 토목본부 하위
        rep.OrgChannel("mgmt", "C540", "#팀-건축현장", "ABB540"),  # 건축본부 하위
    ])
    trees = {"ABB300": {"ABB300", "ABB340"}, "ABB500": {"ABB500", "ABB540"}, "ABB1300": {"ABB1300"}}
    monkeypatch.setattr(rep, "org_scope", lambda conn, org: trees[org])
    seen = {}

    def assemble(conn, kind, start, channels):
        blocks = [_block(c.workspace, c.channel_id, _item("issues", "i")) for c in channels]
        return blocks, [b["digestId"] for b in blocks]

    monkeypatch.setattr(rep, "assemble", assemble)
    conn = _plan_conn()
    pr.plan(conn, "/a", "weekly", WEEK, vip_workspaces=["exec"],
            policy={"hq_head": {"enabled": True, "kinds": ["weekly"]}}, active=[])
    import json

    for s, p in conn.log:
        if s.startswith("INSERT INTO org_report ("):
            seen[p[1]] = [b["channelId"] for b in json.loads(p[5])]
    assert seen == {"view:hq_head:ABB300": ["C340"], "view:hq_head:ABB500": ["C540"]}


@pytest.mark.parametrize("hq_on", [True, False])
def test_org_report_target_count_matches_what_the_plan_sends(hq_on):
    """조직장 보고 켜기 확인 창의 「조직 N곳」 이 실제 계획과 같아야 한다."""
    from tybot.console import org_report_routes
    from tybot.console.app import _require_admin

    conn = _org_report_conn(hq_on)
    router = org_report_routes.build_router(
        current_user=lambda: None, require_admin=_require_admin,
        check_write_request=lambda request: None, audit_event=lambda **kw: None, connect=lambda: conn,
    )
    get = next(r.endpoint for r in router.routes if r.path == "/api/org-reports/targets")
    got = get(user=_user())
    if hq_on:
        assert got["orgs"] == 1 and got["handedOver"] == {"orgs": 1, "recipients": 1, "orgCodes": ["ABB300"]}
    else:
        assert got["orgs"] == 2 and got["handedOver"]["orgs"] == 0

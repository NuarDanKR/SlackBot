"""VIPBot 「팀별 중요사항」(exec_teams) — 2026-12-23 사용자 결정.

거는 것:
- 지정한 경영진 전원에게 VIP 근거 채널의 **전 팀**을 팀별 4칸(성과·현안·문제점·위험요인)으로.
  칸이 비면 「특이사항 없음」. 채널 구분은 칸 끝 출처에만. 새 요약(LLM) 없음
- 팀 묶기: 채널 조직에서 위로 가장 가까운 팀, 팀보다 본부를 먼저 만나면 본부 칸. 태영 활성 조직만
- 보내는 순간 VIPBot 권한·근거 채널·stale 로 다시 거른다(원칙 3)
- 길면 팀 경계에서 여러 통(1/n). 중간 실패 뒤 재시도는 남은 팀만(「이어서」) — 같은 팀 두 번 없음
- 정책 기본 꺼짐. 시험 발송(--view exec_teams)은 전달 행 없이, VIPBot 미연결이면 연결 목록 안내
- TYBot 조직장 보고는 그대로

실제 Slack 으로 나갈 본문(chat_postMessage text)을 대역 Slack 으로 받아 칸 구조를 검사한다.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path

import pytest
from report_scenario import Slack, later, tick
from test_report_dm_delivery import TUESDAY, YESTERDAY, world

from tybot import exec_team_report as teams
from tybot import org_report as rep
from tybot import perspective_report as pr
from tybot import report_test_send as ts
from tybot.channel_digest import KST

ROOT = Path(__file__).resolve().parents[1]

#: 조직 — 경영본부(기획팀) · 토목본부(사업팀·현장팀, 현장팀 아래 현장) · 투자사업본부 · 계열사 · 폐지 팀.
ORGS = {
    "ABB100": {"name": "경영본부", "kind": "hq", "parent": ""},
    "ABB110": {"name": "기획팀", "kind": "team", "parent": "ABB100"},
    "ABB300": {"name": "토목본부", "kind": "hq", "parent": ""},
    "ABB310": {"name": "토목사업팀", "kind": "team", "parent": "ABB300"},
    "ABB340": {"name": "토목현장팀", "kind": "team", "parent": "ABB300"},
    "180182": {"name": "김해외동현장", "kind": "site", "parent": "ABB340"},
    "ABB1300": {"name": "투자사업본부", "kind": "hq", "parent": ""},
    "SUB011": {"name": "계열팀", "kind": "team", "parent": "", "company": "SUB01"},
    "ABB999": {"name": "폐지팀", "kind": "team", "parent": "ABB300", "active": False},
}
CHANNELS = {
    ("mgmt", "C110"): "#팀-기획_abb110-경영계획수립",
    ("mgmt", "C111"): "#팀-기획_abb110-인사",
    ("mgmt", "C300"): "#본부-토목_abb300-공지",
    ("mgmt", "C310"): "#팀-토목사업_abb310-주간보고",
    ("mgmt", "C340"): "#팀-토목현장_abb340-공정회의",
    ("mgmt", "C182"): "#현장-김해외동_180182-채팅방",
    ("mgmt", "C1300"): "#본부-투자사업_abb1300-공지",
    ("mgmt", "CSUB"): "#팀-계열_sub011-공지",
    ("mgmt", "C999"): "#팀-폐지_abb999-공지",
}
CELL_ORDER = ["기획팀", "토목본부", "토목사업팀", "토목현장팀", "투자사업본부"]


def teams_world(monkeypatch, *, grants=("E1", "E2"), designated=("E1", "E2"), views=None):
    db = world(
        monkeypatch,
        views={"exec_teams": ["daily"]} if views is None else views,
        grants=grants,
        designated=(),
    )
    db.orgs, db.channels = dict(ORGS), dict(CHANNELS)
    db.employees.update({"E2": {"org": "ABB300", "position": "팀원"}})
    db.identities.append(("E2", "exec", "XE2"))
    db.designated = {"exec_teams": list(designated)}
    db.sources = set(CHANNELS)  # 계열·폐지 채널도 근거로 등록돼 있다 — 그래도 실리면 안 된다
    return db


def dig(db, ch, sections: dict, *, period: date = YESTERDAY, kind="daily", attach=False):
    ref = {
        "kind": "attachment" if attach else "archive_line",
        "workspace": "mgmt",
        "channel_id": ch,
        "document_path": f"workspaces/mgmt/channels/{ch}__x/raw/{period.isoformat()}.md",
        "line_no": 1,
    }
    did = f"{kind}-{ch}-{period.isoformat()}-{len(db.digests)}"
    db.digests[did] = {
        "table": "channel_day_digest" if kind == "daily" else "channel_week_digest",
        "ws": "mgmt",
        "ch": ch,
        "period": period,
        "sections": {k: [{"text": t, "refs": [ref]} for t in v] for k, v in sections.items()},
        "stale": False,
    }
    return did


def full_digests(db):
    dig(db, "C110", {"achievements": ["사업계획 초안 완료"], "schedule": ["임원회의 12/20"]})
    dig(db, "C111", {"risks": ["인력 이탈 <!channel> 우려"]})
    dig(db, "C300", {"issues": ["본부 공지 — 안전점검 일정"]})
    dig(db, "C310", {"problems": ["입찰 서류 누락"]})
    dig(db, "C340", {"issues": ["공정률 62%"], "important": ["중요 칸은 4칸이 아니다"]})
    dig(db, "C182", {"risks": ["우기 토사 유출 위험"], "achievements": ["가설 완료"]})
    dig(db, "C1300", {"achievements": ["PF 약정 체결"]})
    dig(db, "CSUB", {"risks": ["계열사 자료"]})
    dig(db, "C999", {"risks": ["폐지 팀 자료"]})
    db.nightly(later(TUESDAY, -195))


def posts(slack: Slack, user: str) -> list[str]:
    return [text for dm, text in slack.posts if dm == f"D-{user}"]


def flat(text: str) -> str:
    """들여쓰기(em space)를 걷은 본문 — 칸 안 구조를 줄 머리로 검사한다."""
    return "\n".join(line.lstrip(rep.INDENT) for line in text.split("\n"))


def tree(text: str) -> list[tuple[str, str, str]]:
    """본문 → [(본부, 칸 이름, 칸 본문)]. 본부는 「■ *본부*」, 칸은 그 아래 「━ *팀*」.

    본부 칸 자신은 「━ *본부 직속*」 으로 보이고, 이름은 그 본부 이름으로 돌려준다.
    """
    out: list[list] = []
    hq = ""
    for line in text.split("\n"):
        bare = line.lstrip(rep.INDENT)
        if line.startswith("■ *"):
            hq = line[3:].split("*", 1)[0]
            continue
        if bare.startswith("━ *"):
            name = bare[3:].split("*", 1)[0]
            out.append([hq, hq if name == "본부 직속" else name, bare])
            continue
        if out and line.strip() and not line.startswith("■"):
            out[-1][2] += "\n" + bare
    return [tuple(x) for x in out]


def cells(text: str) -> dict[str, str]:
    """본문 → {팀 이름: 칸 본문(들여쓰기 걷음)}. 칸 본문은 「━ *이름*」 줄로 시작한다."""
    return {name: body for _hq, name, body in tree(text)}


def cell_names(text: str) -> list[str]:
    return [name for _hq, name, _body in tree(text)]


# =============================================================================
# 모양 — 팀별 4칸
# =============================================================================


def test_each_team_gets_four_fixed_cells_and_empty_ones_say_so(monkeypatch):
    db = teams_world(monkeypatch)
    full_digests(db)
    vip = Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    (text,) = posts(vip, "XE1")
    assert text.startswith("📋 팀별 중요사항 일일 보고 · 2026-12-14 (전날)")
    got = cells(text)
    assert list(got) == CELL_ORDER
    plan = got["기획팀"]
    # 4칸이 이 순서로, 빈 칸은 「특이사항 없음」
    heads = re.findall(r"^\*(성과|현안|문제점|위험요인)\*", plan, flags=re.M)
    assert heads == ["성과", "현안", "문제점", "위험요인"]
    assert "*현안* 특이사항 없음" in plan and "*문제점* 특이사항 없음" in plan
    # 일일 보고는 항목 끝 날짜를 달지 않는다(2026-12-23 사용자 결정) — 출처 줄에는 원문 날짜
    assert "\n• 사업계획 초안 완료\n" in plan and "(📄2026-12-14)" not in plan.split("\n출처: ")[0]
    # 두 채널(경영계획수립·인사)이 한 칸에 합쳐지고, 채널 구분은 출처 줄에만
    assert "인력 이탈 &lt;!channel&gt; 우려" in plan and "<!channel>" not in text
    body, source = plan.rstrip().rsplit("\n출처: ", 1)
    assert "[기획팀]" not in body
    assert source == "[기획팀]경영계획수립(📄2026-12-14), [기획팀]인사(📄2026-12-14)"
    # 4칸이 아닌 섹션(일정·중요사항)은 싣지 않는다 — 새 칸을 만들지 않는다
    assert "임원회의" not in text and "중요 칸은" not in text
    # 머리: 위험·문제가 있는 팀을 이름·건수로(코드가 센 것)
    assert (
        "위험요인·문제점이 있는 팀: 기획팀(위험 1), 토목사업팀(문제 1), 토목현장팀(위험 1)" in text
    )


def test_a_site_channel_rolls_up_to_its_team_and_hq_channels_are_hq_cells(monkeypatch):
    db = teams_world(monkeypatch)
    full_digests(db)
    vip = Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    got = cells(posts(vip, "XE1")[0])
    site = got["토목현장팀"]
    # 트리 — 팀은 본부 머리 아래에 한 번씩, 본부 이름을 팀 줄마다 되풀이하지 않는다
    placed = {name: hq for hq, name, _b in tree(posts(vip, "XE1")[0])}
    assert placed["토목현장팀"] == placed["토목사업팀"] == "토목본부"
    assert placed["기획팀"] == "경영본부"
    assert "· 토목본부" not in site and site.startswith("━ *토목현장팀*")
    assert "• 우기 토사 유출 위험" in site and "• 공정률 62%" in site and "• 가설 완료" in site
    assert "[180182]김해외동-채팅방(📄2026-12-14)" in site.rsplit("\n출처: ", 1)[1]
    assert got["토목본부"].startswith("━ *본부 직속*")
    assert got["투자사업본부"].startswith("━ *본부 직속*")
    text = posts(vip, "XE1")[0]
    assert text.count("■ *토목본부*") == 1 and text.count("■ *경영본부*") == 1
    assert "김해외동현장" not in got  # 현장은 칸이 아니다


def test_team_of_rules():
    tree = {
        c: teams.Node(c, o["name"], o["kind"], o["parent"])
        for c, o in ORGS.items()
        if o.get("active", True) and o.get("company", "TY") == "TY"
    }
    assert teams.team_of("180182", tree).code == "ABB340"
    assert teams.team_of("ABB340", tree).hq == "토목본부"
    assert teams.team_of("ABB300", tree).kind == "hq"
    assert teams.team_of("abb110", tree).path == ("ABB100", "ABB110")
    assert teams.team_of("SUB011", tree) is None and teams.team_of("ABB999", tree) is None
    # 팀·본부가 없는 외톨이 현장은 자기 자신이 칸
    lone = {"X1": teams.Node("X1", "외딴현장", "site", "")}
    assert teams.team_of("X1", lone).name == "외딴현장"
    # 순환 부모에서도 멈춘다
    loop = {"A": teams.Node("A", "a", "site", "B"), "B": teams.Node("B", "b", "site", "A")}
    assert teams.team_of("A", loop) is not None
    assert teams.order_key(("ABB300",)) < teams.order_key(("ABB1300",))


def test_only_vip_source_channels_of_taeyoung_active_orgs_are_included(monkeypatch):
    db = teams_world(monkeypatch)
    db.sources -= {("mgmt", "C310")}  # 토목사업팀 채널은 근거 채널이 아니다
    full_digests(db)
    vip = Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    (text,) = posts(vip, "XE1")
    assert "토목사업팀" not in text and "입찰 서류" not in text
    assert "계열" not in text and "폐지" not in text


def test_every_designated_executive_gets_the_whole_report_once(monkeypatch):
    db = teams_world(monkeypatch)
    full_digests(db)
    vip = Slack()
    for minutes in (0, 5, 10):
        tick(db, later(TUESDAY, minutes), tybot={}, vip={"exec": vip})
    assert len(posts(vip, "XE1")) == 1 and len(posts(vip, "XE2")) == 1
    assert posts(vip, "XE1") == posts(vip, "XE2")
    assert sorted(e for _c, e, s in db.statuses("vipbot") if s == "sent") == ["E1", "E2"]
    (report,) = [r for r in db.reports.values() if r["org_code"] == "view:exec_teams"]
    assert {b["teamCode"] for b in report["blocks"]} == {
        "ABB110",
        "ABB300",
        "ABB310",
        "ABB340",
        "ABB1300",
    }


def test_no_llm_summary_is_made_for_the_team_report(monkeypatch):
    calls = []
    db = teams_world(monkeypatch)
    monkeypatch.setattr(pr, "make_summarizer", lambda *a, **k: lambda *x: calls.append(x))
    full_digests(db)
    vip = Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    assert posts(vip, "XE1") and calls == []
    src = (ROOT / "src/tybot/exec_team_report.py").read_text(encoding="utf-8")
    assert "complete(" not in src and "perspective_summary" not in src


# =============================================================================
# 권한·stale — 보내는 순간 다시
# =============================================================================


def _plan(db):
    return pr.plan(
        db,
        "/archive",
        "daily",
        YESTERDAY,
        vip_workspaces=["exec"],
        policy={"exec_teams": {"enabled": True, "kinds": ["daily"]}},
    )


def test_a_recipient_without_vipbot_access_gets_nothing(monkeypatch):
    db = teams_world(monkeypatch, grants=("E2",))
    full_digests(db)
    vip = Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    assert posts(vip, "XE1") == [] and len(posts(vip, "XE2")) == 1
    assert ("vipbot", "E1", "failed") in db.statuses("vipbot")


def test_a_grant_revoked_after_planning_stops_the_send(monkeypatch):
    db = teams_world(monkeypatch)
    full_digests(db)
    assert _plan(db).deliveries == 2
    db.grants.discard("E1")
    vip = Slack()
    pr.send_due(db, {"exec": vip}, now=TUESDAY)
    assert posts(vip, "XE1") == [] and len(posts(vip, "XE2")) == 1


def test_stale_and_unregistered_blocks_are_dropped_when_sending(monkeypatch):
    db = teams_world(monkeypatch)
    full_digests(db)
    _plan(db)
    stale = next(i for i, d in db.digests.items() if d["ch"] == "C1300")
    db.digests[stale]["stale"] = True  # 원문이 고쳐졌다
    db.sources.discard(("mgmt", "C300"))  # 근거 채널 해제
    vip = Slack()
    pr.send_due(db, {"exec": vip}, now=TUESDAY)
    names = cell_names(posts(vip, "XE1")[0])
    assert names == ["기획팀", "토목사업팀", "토목현장팀"]


def test_nothing_visible_is_empty_not_sent(monkeypatch):
    db = teams_world(monkeypatch)
    full_digests(db)
    _plan(db)
    db.sources.clear()
    vip = Slack()
    stats = pr.send_due(db, {"exec": vip}, now=TUESDAY)
    assert stats.empty == 2 and vip.posts == []


# =============================================================================
# 여러 통
# =============================================================================


def many_teams(db, n=14, items=3, size=120):
    for i in range(n):
        code = f"ABB{400 + i}"
        db.orgs[code] = {"name": f"시험{i:02d}팀", "kind": "team", "parent": "ABB300"}
        db.channels[("mgmt", f"CT{i}")] = f"#팀-시험{i:02d}_{code.lower()}-주간보고"
        db.sources.add(("mgmt", f"CT{i}"))
        text = lambda k: f"{k} " + "가" * size  # noqa: E731
        dig(
            db,
            f"CT{i}",
            {
                "achievements": [text(f"성과{i}-{j}") for j in range(items)],
                "risks": [text(f"위험{i}-{j}") for j in range(items)],
            },
        )
    db.nightly(later(TUESDAY, -195))


def test_a_long_report_is_split_at_team_boundaries_and_numbered(monkeypatch):
    db = teams_world(monkeypatch)
    many_teams(db)
    vip = Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    got = posts(vip, "XE1")
    n = len(got)
    assert n >= 3
    for i, text in enumerate(got, 1):
        assert len(text) <= rep.MESSAGE_MAX_CHARS
        assert text.split("\n", 1)[0].endswith(f"({i}/{n})")
        # 통마다 칸이 온전하다 — 칸 머리 수만큼 출처 줄과 4칸 제목이 있다
        names = cell_names(text)
        assert names and flat(text).count("\n출처: ") == len(names)
        assert flat(text).count("\n*위험요인*") == len(names)
    names = [name for text in got for name in cell_names(text)]
    assert names == [f"시험{i:02d}팀" for i in range(14)]  # 한 번씩, 트리 순
    assert "위험요인·문제점이 있는 팀" in got[0] and "위험요인·문제점" not in got[1]
    assert all("…(길어서 줄였습니다" not in t for t in got)  # 잘라 버리지 않는다


class FlakySlack(Slack):
    """`fail_at` 번째 chat_postMessage 에서 한 번 일시 오류."""

    def __init__(self, fail_at: int, code="ratelimited"):
        super().__init__()
        self.calls, self.fail_at, self.code = 0, fail_at, code

    def chat_postMessage(self, channel, text, **kw):
        self.calls += 1
        if self.calls == self.fail_at:
            err = RuntimeError("slack")
            err.response = {"error": self.code}
            raise err
        self.posts.append((channel, text))


def test_a_retry_after_a_partial_failure_sends_only_the_remaining_teams(monkeypatch):
    db = teams_world(monkeypatch, designated=("E1",))
    many_teams(db)
    vip = FlakySlack(fail_at=2)
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    first = posts(vip, "XE1")
    assert len(first) == 1
    (delivery,) = [d for d in db.deliveries if d["channel"] == "vipbot"]
    assert delivery["status"] == "queued" and delivery["error_code"] == "ratelimited"
    assert delivery["sent_units"]  # 보낸 통의 팀이 적혔다
    # 같은 회차를 곧바로 다시 돌려도(재시도 시각 전) 아무것도 안 간다
    tick(db, later(TUESDAY, 1), tybot={}, vip={"exec": vip})
    assert len(posts(vip, "XE1")) == 1
    tick(db, later(TUESDAY, 10), tybot={}, vip={"exec": vip})
    tick(db, later(TUESDAY, 20), tybot={}, vip={"exec": vip})
    got = posts(vip, "XE1")
    names = [name for text in got for name in cell_names(text)]
    assert names == [f"시험{i:02d}팀" for i in range(14)]  # 빠짐도 겹침도 없다
    assert all("(이어서 " in t.split("\n", 1)[0] for t in got[1:])
    assert delivery["status"] == "sent"


def test_a_single_huge_team_cell_is_trimmed_with_a_count(monkeypatch):
    db = teams_world(monkeypatch)
    many_teams(db, n=1, items=40, size=150)
    vip = Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    (text,) = posts(vip, "XE1")
    assert len(text) <= rep.MESSAGE_MAX_CHARS
    assert re.search(r"• 외 \d+건", text)
    assert flat(text).count("\n*성과*") == 1 and flat(text).count("\n*위험요인*") == 1


# =============================================================================
# 정책·스키마
# =============================================================================


def test_the_view_is_off_by_default_and_designated(monkeypatch):
    view = pr.PERSPECTIVES["exec_teams"]
    assert view.designated and view.teams and not view.per_org and not view.dynamic
    assert view.sections == teams.SECTIONS == ("achievements", "issues", "problems", "risks")
    sql = (ROOT / "deploy/sql/perspective_report_schema.sql").read_text(encoding="utf-8")
    assert "VALUES ('exec_teams', ARRAY['daily', 'weekly']::text[])" in sql
    assert "CHECK (perspective IN ('ceo', 'cfo', 'exec_teams'))" in sql
    assert "ADD COLUMN IF NOT EXISTS sent_units text[] NOT NULL DEFAULT ARRAY[]::text[]" in sql
    # 정책 제약은 한 자리 — 재적용 때 좁은 제약이 이미 있는 exec_teams 행과 부딪치지 않게
    assert sql.count("ADD CONSTRAINT perspective_policy_perspective_check") == 1
    assert "'org_head', 'exec_teams'))" in sql
    db = teams_world(monkeypatch, views={})
    full_digests(db)
    vip = Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    assert vip.posts == [] and db.reports == {}


def test_weekly_uses_the_weekly_digest_on_monday(monkeypatch):
    db = teams_world(monkeypatch, views={"exec_teams": ["weekly"]})
    week = date(2026, 12, 7)
    dig(db, "C110", {"issues": ["주간 현안"]}, period=week, kind="weekly")
    monday = datetime(2026, 12, 14, 7, 35, tzinfo=KST)
    db.nightly(later(monday, -195))
    vip = Slack()
    tick(db, monday, tybot={}, vip={"exec": vip})
    (text,) = posts(vip, "XE1")
    assert text.startswith("📋 팀별 중요사항 주간 보고 · 2026-12-07 주") and "주간 현안" in text
    # 주간은 항목마다 원문 날짜가 다를 수 있어 짧게(`12-07`, 이모지 없이) 남긴다
    assert "• 주간 현안 (12-07)" in text


def test_tybot_org_report_is_unchanged_when_the_team_view_is_on(monkeypatch):
    """TYBot 조직장 보고는 채널별 그대로 — 팀별 보고와 무관하게 조직장에게 간다."""
    db = teams_world(monkeypatch)
    db.report_policy["daily"]["enabled"] = True
    full_digests(db)
    slack, vip = Slack(member=set(c for _w, c in CHANNELS)), Slack()
    tick(db, TUESDAY, tybot={"mgmt": slack}, vip={"exec": vip})
    (manager,) = posts(slack, "UT1")  # 기획팀 조직장
    assert "📋 기획팀 일일 보고" in manager and "*[기획팀]경영계획수립*" in manager
    assert "특이사항 없음" not in manager
    assert len(posts(vip, "XE1")) == 1
    assert {c for c, _e, _s in db.statuses()} == {"slack", "vipbot"}


def test_the_funnel_counts_the_team_view_without_org_constants(monkeypatch):
    from tybot import report_funnel

    db = teams_world(monkeypatch)
    full_digests(db)
    got = report_funnel.funnel(
        db,
        "/archive",
        TUESDAY,
        timers={u: {"enabled": True} for u in report_funnel.TIMERS},
        vip_workspaces=["exec"],
    )
    lane = next(p for p in got["pipelines"] if p["bot"] == "vipbot" and p["kind"] == "daily")
    (unit,) = lane["stages"]["views"]["exec_teams"]
    assert unit["code"] == "view:exec_teams" and unit["recipients"] == 2
    assert unit["sourceChannels"] >= 5 and "vip_org_inactive" not in lane["reasons"]


# =============================================================================
# 시험 발송
# =============================================================================


def _test_run(db, *, vip, dry_run, users=("XE1",), **kw):
    return ts.run(
        db,
        "/archive",
        workspace="exec",
        slack_users=list(users),
        kind="daily",
        now=TUESDAY,
        vip_client=vip,
        dry_run=dry_run,
        view="exec_teams",
        **kw,
    )


def test_test_send_dry_run_counts_parts_and_sends_nothing(monkeypatch):
    db = teams_world(monkeypatch)
    many_teams(db)
    vip = Slack()
    got = _test_run(db, vip=vip, dry_run=True)
    (row,) = got["results"]
    assert row["status"] == "would_send" and row["parts"] >= 3
    assert vip.posts == [] and db.deliveries == [] and db.reports == {}
    assert got["bots"] == ["vipbot"] and len(got["teams"]) == 14


def test_test_send_posts_the_same_parts_with_a_test_head_and_no_delivery(monkeypatch):
    db = teams_world(monkeypatch)
    full_digests(db)
    vip = Slack()
    got = _test_run(db, vip=vip, dry_run=False)
    assert got["totals"] == {"sent": 1}
    (text,) = posts(vip, "XE1")
    assert text.startswith("🧪 [시험] 팀별 중요사항(VIPBot) 미리보기")
    assert cell_names(text) == CELL_ORDER
    assert db.deliveries == [] and db.reports == {}
    lines = "\n".join(ts.format_lines(got))
    assert "보고=팀별 중요사항(exec_teams)" in lines and "ABB340 토목현장팀" in lines


def test_test_send_without_a_vipbot_connection_names_the_connected_workspaces(monkeypatch):
    """사용자가 tyit 로 시험했더니 TYBot 만 왔다 — VIPBot 은 그 워크스페이스에 없었다."""
    db = teams_world(monkeypatch)
    full_digests(db)
    monkeypatch.setattr(ts, "_vip_workspaces", lambda: ["exec", "vipws"])
    got = _test_run(db, vip=None, dry_run=False)
    assert got["results"][0]["code"] == "vip_no_client"
    assert got["vipWorkspaces"] == ["exec", "vipws"]
    lines = "\n".join(ts.format_lines(got))
    assert "VIPBot 이 exec 에 연결돼 있지 않습니다. VIPBot 연결 워크스페이스: exec, vipws" in lines
    # 조직장 관점(org_head) 시험에도 같은 안내 — tyit 에 매핑된 사람, VIPBot 은 tyit 에 없음
    db.identities.append(("E1", "tyit", "UE1T"))
    old = ts.run(
        db,
        "/archive",
        workspace="tyit",
        slack_users=["UE1T"],
        kind="daily",
        now=TUESDAY,
        orgs=["ABB110"],
        bots=("vipbot",),
        vip_client=None,
        dry_run=True,
        vip_workspaces=["exec"],
    )
    assert [r["code"] for r in old["results"]] == ["vip_no_client"]
    assert "VIPBot 연결 워크스페이스: exec" in "\n".join(ts.format_lines(old))


def test_test_send_gates_grant_and_sources(monkeypatch):
    db = teams_world(monkeypatch, grants=())
    full_digests(db)
    got = _test_run(db, vip=Slack(), dry_run=True)
    assert got["results"][0]["code"] == "vip_no_grant:no_grant"
    db.grants.add("E1")
    db.sources.clear()
    got = _test_run(db, vip=Slack(), dry_run=True)
    assert got["results"][0]["code"] == "vip_no_source_registered"


def test_cli_view_options(monkeypatch):
    with pytest.raises(SystemExit):
        rep.main(["--view", "exec_teams"])  # 시험 발송에서만
    with pytest.raises(SystemExit):
        rep.main(
            [
                "--test-to",
                "U1A",
                "--test-workspace",
                "tyit",
                "--view",
                "exec_teams",
                "--bot",
                "tybot",
            ]
        )
    with pytest.raises(SystemExit):
        rep.main(
            [
                "--test-to",
                "U1A",
                "--test-workspace",
                "tyit",
                "--view",
                "exec_teams",
                "--org",
                "ABB110",
            ]
        )


# =============================================================================
# 콘솔
# =============================================================================


def test_console_test_send_accepts_the_view_and_refuses_orgs(monkeypatch):
    from fastapi import HTTPException
    from test_report_test_send import _admin, _console

    from tybot.console import org_report_routes as routes
    from tybot.console.org_report_routes import TestSendBody

    db = teams_world(monkeypatch, grants=("E1", "E2", "E3"))
    db.employees["E3"] = {"org": "ABB110", "position": "팀원"}
    db.identities.append(("E3", "exec", "UE3"))  # 콘솔은 Slack ID 형식(U…)을 검사한다
    full_digests(db)
    monkeypatch.setattr(routes, "_now", lambda: TUESDAY)
    vip = Slack()
    post, audits = _console(db, monkeypatch, (None, vip))
    body = TestSendBody(
        workspace="exec",
        slackUsers=["UE3"],
        kind="daily",
        view="exec_teams",
        mode="send",
        reason="팀별 미리 보기",
    )
    got = post(body=body, request=None, user=_admin())
    assert got["totals"] == {"sent": 1} and len(posts(vip, "UE3")) == 1
    assert audits[-1]["metadata"]["view"] == "exec_teams"
    with pytest.raises(HTTPException) as caught:
        post(body=body.model_copy(update={"orgs": ["ABB110"]}), request=None, user=_admin())
    assert caught.value.status_code == 422


def test_console_lists_the_view_and_allows_designating_recipients(monkeypatch):
    from test_perspective_report import _Conn, _routes, _user

    from tybot import bot_access
    from tybot.console.perspective_report_routes import RecipientsBody

    monkeypatch.setattr(
        bot_access, "decide_for_emp", lambda conn, **kw: bot_access.Decision(True, "allowed")
    )
    conn = _Conn({"SELECT emp_no FROM employee": [{"emp_no": "E1"}, {"emp_no": "E2"}]})
    endpoints, _audits = _routes(conn)
    got = endpoints[("PUT", "/api/perspective-reports/{key}/recipients")](
        key="exec_teams",
        body=RecipientsBody(empNos=["E1", "E2"], reason="경영진 지정"),
        request=None,
        user=_user(),
    )
    assert [r["empNo"] for r in got["recipients"]] == ["E1", "E2"]
    listed = endpoints[("GET", "/api/perspective-reports")](user=_user())
    view = next(p for p in listed["perspectives"] if p["key"] == "exec_teams")
    assert view["teams"] and view["designated"] and view["title"] == "팀별 중요사항"


# =============================================================================
# 트리·첨부 링크 (2026-12-23 사용자 보고)
# =============================================================================


def test_a_split_inside_one_hq_repeats_the_hq_head_as_a_continuation(monkeypatch):
    db = teams_world(monkeypatch)
    many_teams(db)  # 14팀 모두 토목본부 아래
    vip = Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    got = posts(vip, "XE1")
    assert len(got) >= 3
    assert got[0].count("■ *토목본부*") == 1 and "(이어서)" not in got[0]
    for text in got[1:]:
        # 통 머리 바로 다음 칸 앞에 같은 본부 머리가 「이어서」 로 다시 온다
        assert "\n■ *토목본부* (이어서)\n" in text
        assert text.count("■ *") == 1
    # 팀 줄은 본부 아래 한 칸, 섹션 두 칸, 항목 세 칸
    assert f"\n{rep.INDENT}━ *시험00팀*\n{rep.INDENT * 2}*성과*\n{rep.INDENT * 3}• 성과0-0" in got[0]


def _canonical(root: Path, ch: str, file_id: str, name: str, permalink: str):
    from tybot.archive import attachment_doc

    label = CHANNELS[("mgmt", ch)]
    doc = attachment_doc.AttachmentDoc(
        workspace="mgmt",
        channel_id=ch,
        channel=label,
        file_id=file_id,
        name=name,
        revision="rev000000001",
        visibility="private",
        acl=frozenset({label}),
        text="합성 본문",
        conversion_state=attachment_doc.CONVERTED,
        message_ts="1765700000.000100",
        permalink=permalink,
        filetype=name.rsplit(".", 1)[-1],
        sha256="b" * 64,
        staged_at="2026-12-14T01:00:00+00:00",
    )
    path = root / doc.relative_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(attachment_doc.render(doc), encoding="utf-8")


def _dig_file(db, ch, section, text, file_id):
    ref = {"kind": "attachment", "workspace": "mgmt", "channel_id": ch, "file_id": file_id}
    did = f"daily-{ch}-file-{len(db.digests)}"
    db.digests[did] = {
        "table": "channel_day_digest",
        "ws": "mgmt",
        "ch": ch,
        "period": YESTERDAY,
        "sections": {section: [{"text": text, "refs": [ref]}]},
        "stale": False,
    }
    return did


def test_attachment_items_link_the_original_file(monkeypatch, tmp_path):
    db = teams_world(monkeypatch)
    url = "https://example-ws.slack.com/files/U0SYN/F0SYN1/plan.pdf"
    _canonical(tmp_path, "C110", "F0SYN1", "사업계획|<안>.pdf", url)
    _canonical(tmp_path, "C340", "F0SYN2", "공정표.pdf", "")  # permalink 없음 → 메시지 링크
    _dig_file(db, "C110", "achievements", "사업계획 초안 완료", "F0SYN1")
    _dig_file(db, "C340", "issues", "공정률 62%", "F0SYN2")
    _dig_file(db, "C310", "problems", "입찰 서류 누락", "F0GONE")  # 정본 없음 → 옛 표시
    db.nightly(later(TUESDAY, -195))
    pr.plan(
        db,
        tmp_path,
        "daily",
        YESTERDAY,
        vip_workspaces=["exec"],
        policy={"exec_teams": {"enabled": True, "kinds": ["daily"]}},
    )
    vip = Slack()
    pr.send_due(db, {"exec": vip}, now=TUESDAY)
    (text,) = posts(vip, "XE1")
    got = cells(text)
    plan = f"📎<{url}|사업계획¦&lt;안&gt;.pdf>"
    # 첨부 좌표만 문 항목은 원문 날짜가 없다(날짜는 원문 줄 좌표에서 온다)
    assert f"• 사업계획 초안 완료 ({plan})" in got["기획팀"]
    assert got["기획팀"].rstrip().endswith(f", {plan}")  # 출처 줄에도
    msg = "📎<https://slack.com/archives/C340/p1765700000000100|공정표.pdf>"
    assert msg in got["토목현장팀"]
    assert "• 입찰 서류 누락 (📎첨부 문서)" in got["토목사업팀"]


def test_a_stale_or_unregistered_source_takes_its_file_link_with_it(monkeypatch, tmp_path):
    db = teams_world(monkeypatch)
    url = "https://example-ws.slack.com/files/U0SYN/F0SYN1/plan.pdf"
    _canonical(tmp_path, "C110", "F0SYN1", "사업계획.pdf", url)
    _canonical(tmp_path, "C340", "F0SYN2", "공정표.pdf", url.replace("F0SYN1", "F0SYN2"))
    stale = _dig_file(db, "C110", "achievements", "사업계획 초안 완료", "F0SYN1")
    _dig_file(db, "C340", "issues", "공정률 62%", "F0SYN2")
    _dig_file(db, "C310", "issues", "입찰 공고", "F0NONE")
    db.nightly(later(TUESDAY, -195))
    pr.plan(
        db,
        tmp_path,
        "daily",
        YESTERDAY,
        vip_workspaces=["exec"],
        policy={"exec_teams": {"enabled": True, "kinds": ["daily"]}},
    )
    db.digests[stale]["stale"] = True  # 원문이 고쳐졌다
    db.sources.discard(("mgmt", "C340"))  # 근거 채널 해제
    vip = Slack()
    pr.send_due(db, {"exec": vip}, now=TUESDAY)
    (text,) = posts(vip, "XE1")
    assert "F0SYN1" not in text and "F0SYN2" not in text
    assert cell_names(text) == ["토목사업팀"]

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
    # 2026-12-24: 받는 사람 = VIPBot 권한자 전원. `designated` 는 시험에서 권한자를 좁히는 데만 쓴다.
    db.grants = set(grants) & set(designated)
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


def whole(slack: Slack, user: str) -> str:
    """한 사람이 받은 통들(본부마다 한 통)의 글 대체본을 이어 붙인 보고 전체."""
    return "\n\n".join(posts(slack, user))


def tables(slack: Slack, user: str) -> list[list[dict]]:
    """한 사람이 받은 통마다 블록 목록."""
    return [blocks for dm, blocks in slack.blocks if dm == f"D-{user}"]


def table_rows(blocks: list[dict]) -> list[list[str]]:
    """통 하나의 표 → 행마다 칸 글자(머리 행 포함)."""
    (table,) = [b for b in blocks if b["type"] == "table"]
    return [[c["text"] for c in row] for row in table["rows"]]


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
    text = whole(vip, "XE1")
    assert text.startswith("📋 팀별 일일 요약 · 2026-12-14(월)")
    got = cells(text)
    assert list(got) == CELL_ORDER
    plan = got["기획팀"]
    # 4칸이 이 순서로, 빈 칸은 「특이사항 없음」
    heads = re.findall(r"^\*(성과|현안|확인필요|문제점|위험요인)\*", plan, flags=re.M)
    # 옛 digest(확인필요 섹션 없음)도 그대로 — 칸은 「특이사항 없음」
    assert heads == ["성과", "현안", "문제점", "위험요인", "확인필요"]
    assert "*확인필요* 특이사항 없음" in plan
    assert "*문제점* 특이사항 없음" in plan
    # 일일 보고는 항목 끝 날짜를 달지 않는다(2026-12-23 사용자 결정)
    assert "\n• 사업계획 초안 완료\n" in plan and "2026-12-14" not in plan
    # 두 채널(경영계획수립·인사)이 한 칸에 합쳐지고, 채널 구분은 본문에 없다
    assert "인력 이탈 &lt;!channel&gt; 우려" in plan and "<!channel>" not in text
    assert "[기획팀]" not in text
    # 팀 칸으로 분류되지 않은 섹션(일정·중요사항)은 현안 칸에 — 빠지지 않는다, 비고 칸은 없다(2026-12-31)
    assert "• 임원회의 12/20" in plan.split("*현안*", 1)[1].split("*문제점*")[0]
    civil = got["토목현장팀"].split("*현안*", 1)[1].split("*문제점*")[0]
    assert civil.index("• 공정률 62%") < civil.index("• 중요 칸은 4칸이 아니다")  # 원래 현안이 먼저
    assert "비고" not in text


def test_no_source_line_no_attachment_and_a_title_only_head(monkeypatch):
    """2026-12-23 사용자 결정 — 출처 줄·첨부 표시 없음, 머리는 제목 한 줄. 근거 좌표는 보고 행에."""
    db = teams_world(monkeypatch)
    full_digests(db)
    _dig_file(db, "C110", "issues", "첨부 근거 현안", "F0SYN9")
    vip = Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    text = whole(vip, "XE1")
    assert "출처" not in text and "📎" not in text and "📄" not in text and "F0SYN9" not in text
    assert "• 첨부 근거 현안\n" in text  # 항목은 남고 표시만 없다
    first, second, *_rest = text.split("\n")
    assert first == "📋 팀별 일일 요약 · 2026-12-14(월)"
    assert second == ""  # 둘째 줄부터 바로 트리(빈 줄 · 본부 머리)
    for gone in ("조직장에게 가는", "봇이 VIPBot", "위험요인·문제점이 있는 팀", "적힌 팀 없음"):
        assert gone not in text
    # 근거 좌표는 전달 기록(보고 블록)에 그대로 남는다 — 그리기만 뺐다
    (report,) = [r for r in db.reports.values() if r["org_code"] == "view:exec_teams"]
    refs = [ref for b in report["blocks"] for i in b["items"] for ref in i["refs"]]
    assert {
        "kind": "attachment",
        "workspace": "mgmt",
        "channel_id": "C110",
        "file_id": "F0SYN9",
    } in refs
    assert all(b.get("digestId") for b in report["blocks"] if b["items"])


def test_a_site_channel_rolls_up_to_its_team_and_hq_channels_are_hq_cells(monkeypatch):
    db = teams_world(monkeypatch)
    full_digests(db)
    vip = Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    got = cells(whole(vip, "XE1"))
    site = got["토목현장팀"]
    # 트리 — 팀은 본부 머리 아래에 한 번씩, 본부 이름을 팀 줄마다 되풀이하지 않는다
    placed = {name: hq for hq, name, _b in tree(whole(vip, "XE1"))}
    assert placed["토목현장팀"] == placed["토목사업팀"] == "토목본부"
    assert placed["기획팀"] == "경영본부"
    assert "· 토목본부" not in site and site.startswith("━ *토목현장팀*")
    assert "• 우기 토사 유출 위험" in site and "• 공정률 62%" in site and "• 가설 완료" in site
    assert got["토목본부"].startswith("━ *본부 직속*")
    assert got["투자사업본부"].startswith("━ *본부 직속*")
    text = whole(vip, "XE1")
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
    text = whole(vip, "XE1")
    assert "토목사업팀" not in text and "입찰 서류" not in text
    assert "계열" not in text and "폐지" not in text


def test_every_designated_executive_gets_the_whole_report_once(monkeypatch):
    db = teams_world(monkeypatch)
    full_digests(db)
    vip = Slack()
    for minutes in (0, 5, 10):
        tick(db, later(TUESDAY, minutes), tybot={}, vip={"exec": vip})
    # 본부마다 한 통 — 경영본부·토목본부·투자사업본부
    assert len(posts(vip, "XE1")) == len(posts(vip, "XE2")) == 3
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
    assert posts(vip, "XE1") == [] and len(posts(vip, "XE2")) == 3
    # 권한자 전원이 받는 사람이라 권한 없는 E1 은 계획에도 없다
    assert [s for s in db.statuses("vipbot") if s[1] == "E1"] == []


def test_every_vipbot_user_receives_without_designation(monkeypatch):
    """2026-12-24 오너 결정 — 받는 사람 = 콘솔의 VIPBot 사용자 전원. 지정 목록은 보지 않는다."""
    db = teams_world(monkeypatch)
    db.designated = {"exec_teams": []}
    full_digests(db)
    assert _plan(db).deliveries == 2
    db.grants.add("E3")  # 새 VIPBot 사용자 — Slack 매핑이 없으면 받을 곳이 없다
    db.employees["E3"] = {"org": "ABB110", "position": "팀원"}
    assert pr.recipients(db, pr.PERSPECTIVES["exec_teams"], ["exec"]) == [
        rep.Recipient("E1", "exec", "XE1"),
        rep.Recipient("E2", "exec", "XE2"),
    ]
    db.identities.append(("E3", "exec", "XE3"))
    assert [r.emp_no for r in pr.recipients(db, pr.PERSPECTIVES["exec_teams"], ["exec"])] == [
        "E1",
        "E2",
        "E3",
    ]


def test_a_grant_revoked_after_planning_stops_the_send(monkeypatch):
    db = teams_world(monkeypatch)
    full_digests(db)
    assert _plan(db).deliveries == 2
    db.grants.discard("E1")
    vip = Slack()
    pr.send_due(db, {"exec": vip}, now=TUESDAY)
    assert posts(vip, "XE1") == [] and len(posts(vip, "XE2")) == 3


def test_stale_and_unregistered_blocks_are_dropped_when_sending(monkeypatch):
    db = teams_world(monkeypatch)
    full_digests(db)
    _plan(db)
    stale = next(i for i, d in db.digests.items() if d["ch"] == "C1300")
    db.digests[stale]["stale"] = True  # 원문이 고쳐졌다
    db.sources.discard(("mgmt", "C300"))  # 근거 채널 해제
    vip = Slack()
    pr.send_due(db, {"exec": vip}, now=TUESDAY)
    got = cells(whole(vip, "XE1"))
    # 근거 채널에서 빠진 본부 공지(토목본부)는 자리도 없다. stale 이 된 투자사업본부는 근거 채널이라
    # 팀은 남되 항목 없이 「내용 없음」
    assert list(got) == ["기획팀", "토목사업팀", "토목현장팀", "투자사업본부"]
    assert got["투자사업본부"] == "━ *본부 직속*\n내용 없음"
    assert "PF 약정" not in whole(vip, "XE1")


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
    db.sources -= set(CHANNELS)  # 시험 팀만 근거 채널 — 기본 팀이 「내용 없음」 으로 끼지 않게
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


def _names_in_tables(got: list[list[dict]]) -> list[str]:
    """표 첫 칸(팀)에 적힌 이름들 — 빈 칸(이어지는 행)은 뺀다."""
    return [r[0] for blocks in got for r in table_rows(blocks)[1:] if r[0].strip()]


def _contents(got: list[list[dict]]) -> list[str]:
    return [r[2] for blocks in got for r in table_rows(blocks)[1:]]


def _assert_table_limits(got: list[list[dict]]) -> None:
    for blocks in got:
        rows = table_rows(blocks)
        assert rows[0] == ["팀", "구분", "내용"]
        assert len(rows) <= teams.TABLE_MAX_ROWS
        assert sum(len(c) for r in rows for c in r) <= teams.TABLE_MAX_CHARS
        assert all(len(r) == 3 and all(c for c in r) for r in rows)  # 빈 문자열 칸 없음
        assert sum(1 for b in blocks if b["type"] == "table") == 1


def test_a_long_hq_is_split_into_table_messages_at_team_boundaries(monkeypatch):
    db = teams_world(monkeypatch)
    many_teams(db)  # 14팀 모두 토목본부 아래 — 표 한 통의 글자 한도를 넘는다
    vip = Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    got, blocks = posts(vip, "XE1"), tables(vip, "XE1")
    assert len(got) == len(blocks) >= 2
    _assert_table_limits(blocks)
    # 제목은 첫 통에만, 통 번호 「(1/n)」 없음. 이어지는 통은 본부 머리 「(이어서)」
    assert got[0].startswith("📋 팀별 일일 요약 · 2026-12-14(월)\n\n■ *토목본부*\n")
    assert blocks[0][0] == {
        "type": "header",
        "text": {"type": "plain_text", "text": "📋 팀별 일일 요약 · 2026-12-14(월)"},
    }
    for text, bl in zip(got[1:], blocks[1:], strict=True):
        assert text.startswith("■ *토목본부* (이어서)\n") and "📋" not in text
        assert bl[0] == {
            "type": "section",
            "text": {"type": "mrkdwn", "text": "■ *토목본부* (이어서)"},
        }
    assert not any(re.search(r"\(\d+/\d+\)", t) for t in got)
    # 팀은 한 번씩, 트리 순 — 팀 경계에서만 나눴다(칸 안 「(이어서)」 없음)
    want = [f"시험{i:02d}팀" for i in range(14)]
    assert _names_in_tables(blocks) == want
    assert [n for t in got for n in cell_names(t)] == want
    # 항목은 하나도 빠지지 않는다 — 「외 N건」 없음
    contents = _contents(blocks)
    for i in range(14):
        for j in range(3):
            assert sum(c.startswith(f"성과{i}-{j} ") for c in contents) == 1
            assert sum(c.startswith(f"위험{i}-{j} ") for c in contents) == 1
    assert "외 " not in "\n".join(got)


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
        super().chat_postMessage(channel, text, **kw)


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
    assert _names_in_tables(tables(vip, "XE1")) == [f"시험{i:02d}팀" for i in range(14)]
    # 다시 보낸 통에는 제목이 없고, 이미 일부가 간 본부는 「(이어서)」
    assert sum("📋" in t for t in got) == 1
    assert all(t.startswith("■ *토목본부* (이어서)") for t in got[1:])
    assert delivery["status"] == "sent"


def _huge(db, items=40, size=150):
    many_teams(db, n=1, items=items, size=size)  # 시험00팀 — 성과·위험 각 40건
    db.orgs["ABB401"] = {"name": "뒤팀", "kind": "team", "parent": "ABB300"}
    db.channels[("mgmt", "CBACK")] = "#팀-뒤_abb401-주간보고"
    db.sources.add(("mgmt", "CBACK"))
    dig(db, "CBACK", {"issues": ["뒤팀 현안"]})


def _items_of(texts: list[str]) -> list[str]:
    return [
        ln.lstrip(rep.INDENT)
        for t in texts
        for ln in t.split("\n")
        if ln.lstrip(rep.INDENT).startswith("• ")
    ]


def test_a_single_huge_team_cell_is_split_inside_at_item_boundaries(monkeypatch):
    db = teams_world(monkeypatch, designated=("E1",))
    _huge(db)  # 80건 × 150자 — 표 한 통의 글자 한도를 혼자 넘는다
    vip = Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    got, blocks = posts(vip, "XE1"), tables(vip, "XE1")
    assert len(got) >= 2
    _assert_table_limits(blocks)
    # 다 싣는다 — 줄이지 않고, 같은 항목이 두 번 가지 않는다(표·글 대체본 모두)
    want = [f"성과0-{j} " for j in range(40)] + [f"위험0-{j} " for j in range(40)]
    items = [c for c in _contents(blocks) if c.startswith(("성과", "위험"))]
    assert [x.split("가", 1)[0] for x in items] == want
    assert all(x.endswith("가" * 150) for x in items)
    assert [x[2:].split("가", 1)[0] for x in _items_of(got) if "뒤팀" not in x] == want
    # 이어지는 통은 팀 칸 「(이어서)」, 섹션 중간이면 구분 칸도 「(이어서)」
    for bl in blocks[1:]:
        first = table_rows(bl)[1]
        if first[0].startswith("시험00팀"):
            assert first[0] == "시험00팀 (이어서)"
            assert first[1] in ("성과 (이어서)", "위험요인 (이어서)", "현안", "문제점", "위험요인")
    assert any("━ *시험00팀* (이어서)" in t for t in got[1:])
    # 큰 팀 뒤의 팀은 그 뒤에 온다
    assert _names_in_tables(blocks)[-1] == "뒤팀" and "• 뒤팀 현안" in got[-1]


def test_a_table_never_exceeds_the_row_limit(monkeypatch):
    db = teams_world(monkeypatch, designated=("E1",))
    _huge(db, items=70, size=5)  # 짧은 항목 140건 — 글자가 아니라 행 한도(100)에 걸린다
    vip = Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    blocks = tables(vip, "XE1")
    assert len(blocks) >= 2 and len(table_rows(blocks[0])) == teams.TABLE_MAX_ROWS
    _assert_table_limits(blocks)
    assert len([c for c in _contents(blocks) if c.startswith(("성과", "위험"))]) == 140


def test_a_retry_resumes_inside_a_split_team_without_repeating_items(monkeypatch):
    db = teams_world(monkeypatch, designated=("E1",))
    _huge(db)
    vip = FlakySlack(fail_at=2)
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    (delivery,) = [d for d in db.deliveries if d["channel"] == "vipbot"]
    assert delivery["status"] == "queued"
    # Canvas 를 못 만드는 워크스페이스(대역 기본) — 표 메시지 대체 사유가 먼저 적힌다
    assert delivery["sent_units"][0] == "@fallback:canvas_disabled"
    assert teams.table_units(delivery["sent_units"])[0].startswith("ABB400#")
    tick(db, later(TUESDAY, 10), tybot={}, vip={"exec": vip})
    for minutes in (20, 40, 80, 160):
        tick(db, later(TUESDAY, minutes), tybot={}, vip={"exec": vip})
    got = posts(vip, "XE1")
    assert delivery["status"] == "sent"
    items = [c for c in _contents(tables(vip, "XE1")) if c != teams.EMPTY_CELL]
    assert len(items) == len(set(items)) == 81  # 빠짐도 겹침도 없다
    assert "━ *시험00팀* (이어서)" in got[1] and "📋" not in got[1]


def test_report_titles_name_the_period_and_weekday():
    assert teams.report_title("daily", date(2026, 12, 22)) == "📋 팀별 일일 요약 · 2026-12-22(화)"
    assert (
        teams.report_title("weekly", date(2026, 12, 14))
        == "📋 팀별 주간 요약 · 2026-12-14(월)~12-20(일)"
    )
    assert teams.report_title("weekly", date(2026, 12, 28)).endswith("2026-12-28(월)~01-03(일)")


def test_one_table_message_per_hq_with_team_rows(monkeypatch):
    db = teams_world(monkeypatch)
    full_digests(db)
    vip = Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    got, blocks = posts(vip, "XE1"), tables(vip, "XE1")
    assert [t.split("\n")[0] for t in got[1:]] == ["■ *토목본부*", "■ *투자사업본부*"]
    assert [b["type"] for b in blocks[0]] == ["header", "section", "table"]
    assert [b["type"] for b in blocks[1]] == ["section", "table"]
    _assert_table_limits(blocks)
    blank = teams.BLANK
    assert table_rows(blocks[0]) == [
        ["팀", "구분", "내용"],
        ["기획팀", "성과", "사업계획 초안 완료"],
        [blank, "현안", "임원회의 12/20"],
        [blank, "문제점", "특이사항 없음"],
        [blank, "위험요인", "인력 이탈 <!channel> 우려"],
        [blank, "확인필요", "특이사항 없음"],
    ]
    civil = table_rows(blocks[1])
    assert civil[1] == ["본부 직속", "성과", "특이사항 없음"]
    assert ["토목현장팀", "성과", "가설 완료"] in civil
    assert [blank, "현안", "공정률 62%"] in civil
    assert any(r[2] == "중요 칸은 4칸이 아니다" for r in civil)  # 중요사항도 현안 칸에(빠지지 않는다)
    # 표 열 설정 — 세 열 모두 줄바꿈
    (table,) = [b for b in blocks[1] if b["type"] == "table"]
    assert table["column_settings"] == [{"is_wrapped": True}] * 3
    # 글 대체본은 그 본부 칸만, mrkdwn 트리 그대로
    assert cell_names(got[1]) == ["토목본부", "토목사업팀", "토목현장팀"]
    assert "&lt;!channel&gt;" in got[0] and "<!channel>" not in got[0]


def test_an_empty_team_is_one_row_saying_no_content(monkeypatch):
    db = teams_world(monkeypatch)
    full_digests(db)
    stale = next(i for i, d in db.digests.items() if d["ch"] == "C1300")
    db.digests[stale]["stale"] = True
    _plan(db)
    vip = Slack()
    pr.send_due(db, {"exec": vip}, now=TUESDAY)
    last = table_rows(tables(vip, "XE1")[-1])
    assert last == [["팀", "구분", "내용"], ["본부 직속", "—", "내용 없음"]]


def test_a_rejected_table_is_resent_as_text_and_nothing_is_lost(monkeypatch, caplog):
    db = teams_world(monkeypatch, designated=("E1",))
    full_digests(db)
    normal = Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": normal})
    db2 = teams_world(monkeypatch, designated=("E1",))
    full_digests(db2)
    vip = Slack(reject_blocks="invalid_blocks")
    with caplog.at_level("WARNING"):
        tick(db2, TUESDAY, tybot={}, vip={"exec": vip})
    assert vip.blocks == [] and posts(vip, "XE1") == posts(normal, "XE1")
    assert teams.TABLE_REJECTED in caplog.text and "invalid_blocks" in caplog.text
    (delivery,) = [d for d in db2.deliveries if d["channel"] == "vipbot"]
    assert delivery["status"] == "sent"


def test_a_rejected_long_table_falls_back_to_texts_within_the_message_limit(monkeypatch):
    db = teams_world(monkeypatch, designated=("E1",))
    _huge(db)
    vip = Slack(reject_blocks="invalid_blocks")
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    got = posts(vip, "XE1")
    assert all(len(t) <= rep.MESSAGE_MAX_CHARS for t in got)
    assert len(_items_of(got)) == len(set(_items_of(got))) == 81


# =============================================================================
# 근거 채널 팀은 늘 보인다 · 채널 → 팀 대체 경로 (2026-12-23 사용자 보고)
# =============================================================================

#: 합성 조직 — 채널명에 코드가 없거나 옛 모양인 팀들.
EXTRA_ORGS = {
    "ABB120": {"name": "시험금융팀", "kind": "team", "parent": "ABB100"},
    "ABB130": {"name": "정보팀", "kind": "team", "parent": "ABB100"},
    "ABB140": {"name": "경영기획팀", "kind": "team", "parent": "ABB100"},
}


def test_org_of_name_fallbacks():
    tree = {
        c: teams.Node(c, o["name"], o["kind"], o["parent"])
        for c, o in {**ORGS, **EXTRA_ORGS}.items()
        if o.get("active", True) and o.get("company", "TY") == "TY"
    }
    f = teams.org_of_name
    assert f("#팀-기획_abb110-경영계획수립", tree) == ("ABB110", teams.BY_RULE, "")
    # 옛 모양(괄호 코드) — 규칙 밖이지만 이름 속 코드가 조직표에 있다
    assert f("#팀_정보(ABB130)_공지", tree) == ("ABB130", teams.BY_CODE, "")
    # 코드 없는 이름 — 조직표의 팀 이름(끝말 뗀 조각 포함)
    assert f("시험금융팀-공지", tree) == ("ABB120", teams.BY_ORG_NAME, "")
    assert f("#팀_정보_주간회의", tree) == ("ABB130", teams.BY_ORG_NAME, "")
    # 더 긴 이름이 이긴다(경영기획팀 ⊃ 기획팀)
    assert f("경영기획팀_회의록", tree) == ("ABB140", teams.BY_ORG_NAME, "")
    # 연도 숫자는 코드가 아니다
    assert f("2026 시험금융팀 회의", tree) == ("ABB120", teams.BY_ORG_NAME, "")
    # 조직표에 없는 코드(오타)는 싣지 않는다 — 이름으로 짐작하지도 않는다
    assert f("#팀-정보_abb13-공지", tree) == ("", "", teams.CODE_NOT_IN_CHART)
    assert f("#팀_정보(ABB1399)_공지", tree) == ("", "", teams.CODE_NOT_IN_CHART)
    assert f("정보팀-시험금융팀-협업", tree) == ("", "", teams.AMBIGUOUS)
    assert f("잡담방", tree) == ("", "", teams.NO_CODE)
    assert f("", tree) == ("", "", teams.NO_NAME)


def test_every_vip_source_team_appears_even_without_items(monkeypatch):
    db = teams_world(monkeypatch)
    db.orgs.update(EXTRA_ORGS)
    # ① 아카이브 이름에 코드가 없다(조직표의 팀 이름으로)  ② 수집 중이 아니라 아카이브 이름이 없고
    # 등록 이름만 있다(옛 괄호 코드)  ③ 코드 오타 — 싣지 않는다
    db.channels[("other", "CFIN")] = "시험금융팀-공지"
    db.sources |= {("other", "CFIN"), ("other", "CINFO"), ("other", "CTYPO")}
    db.source_names = {
        ("other", "CINFO"): "#팀_정보(ABB130)_공지",
        ("other", "CTYPO"): "#팀-오타_abb12x9-공지",
    }
    full_digests(db)
    dig(db, "CFIN", {"issues": ["금융 현안"]})
    db.digests[next(reversed(db.digests))]["ws"] = "other"
    for ref in db.digests[next(reversed(db.digests))]["sections"]["issues"][0]["refs"]:
        ref["workspace"] = "other"
    vip = Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    text = whole(vip, "XE1")
    got = cells(text)
    placed = {name: hq for hq, name, _b in tree(text)}
    assert list(got) == ["기획팀", "시험금융팀", "정보팀", *CELL_ORDER[1:]]
    assert placed["시험금융팀"] == placed["정보팀"] == "경영본부"
    assert "• 금융 현안" in got["시험금융팀"]
    # 항목 없는 팀은 4칸 대신 「내용 없음」 한 줄(팀 아래 한 칸 들여)
    assert got["정보팀"] == "━ *정보팀*\n내용 없음"
    assert f"\n{rep.INDENT}━ *정보팀*\n{rep.INDENT * 2}내용 없음" in text
    assert "오타" not in text and "ABB12X9" not in text


def _project_channels(db):
    """조직 코드·조직 이름이 없는 근거 채널 — 채널 이름이 곧 프로젝트 이름(합성)."""
    db.channels[("pfws", "CPJ1")] = "#가상역세권개발"
    db.channels[("pfws", "CPJ2")] = "가상물류센터PF"
    db.sources |= {("pfws", "CPJ1"), ("pfws", "CPJ2")}
    did = dig(db, "CPJ1", {"issues": ["대주단 회신 대기"], "risks": ["금리 변동"]})
    db.digests[did]["ws"] = "pfws"
    for refs in db.digests[did]["sections"].values():
        for item in refs:
            for ref in item["refs"]:
                ref["workspace"] = "pfws"
    db.workspaces = {"pfws": "가상PF"}


def test_channels_without_an_org_are_shown_per_channel_after_the_hqs(monkeypatch):
    """2026-12-24 오너 결정 — 조직에 안 묶이는 근거 채널은 채널 이름(프로젝트 이름) 그대로 한 행씩."""
    db = teams_world(monkeypatch)
    db.channels[("mgmt", "CTYPO")] = "#팀-오타_abb12x9-공지"  # 오타 코드 — 여전히 빼는 채널
    db.sources.add(("mgmt", "CTYPO"))
    _project_channels(db)
    full_digests(db)
    vip = Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    got, blocks = posts(vip, "XE1"), tables(vip, "XE1")
    # 본부 메시지들 다음, 워크스페이스 표시 이름 머리로 한 통
    assert [t.split("\n")[0] for t in got[1:]] == ["■ *토목본부*", "■ *투자사업본부*", "■ *가상PF*"]
    last = got[-1]
    assert cells(last) == {
        "가상물류센터PF": "━ *가상물류센터PF*\n내용 없음",
        "가상역세권개발": "━ *가상역세권개발*\n*성과* 특이사항 없음\n*현안*\n• 대주단 회신 대기"
        "\n*문제점* 특이사항 없음\n*위험요인*\n• 금리 변동\n*확인필요* 특이사항 없음",
    }
    rows = table_rows(blocks[-1])
    assert rows[1] == ["가상물류센터PF", "—", "내용 없음"]
    assert ["가상역세권개발", "성과", "특이사항 없음"] in rows
    assert [teams.BLANK, "현안", "대주단 회신 대기"] in rows
    # 채널 ID·규칙 설명·안내 문구는 보이지 않는다. 오타 코드 채널은 여전히 없다
    joined = "\n".join(got) + repr(blocks)
    for gone in ("CPJ1", "CPJ2", "pfws", "#가상", "조직 코드", "미분류", "채널별", "오타"):
        assert gone not in joined
    # 워크스페이스 표시 이름이 없으면 키
    db.workspaces = {}
    (report,) = [r for r in db.reports.values() if r["org_code"] == "view:exec_teams"]
    blocks2, _used = teams.collect(db, "/archive", "daily", YESTERDAY, db.sources)
    assert {b["teamHq"] for b in blocks2 if b["teamKind"] == teams.CHANNEL} == {"pfws"}
    assert [b["teamName"] for b in report["blocks"] if b["teamKind"] == teams.CHANNEL] == [
        "가상역세권개발",
        "가상물류센터PF",
    ]


def test_the_project_finance_workspace_group_is_titled_as_a_team(monkeypatch):
    """2026-12-24 오너 결정 — 프로젝트금융 워크스페이스 묶음만 「프로젝트금융팀」 으로 부른다."""
    db = teams_world(monkeypatch)
    _project_channels(db)
    db.workspaces = {"pfws": "프로젝트금융"}
    blocks, _used = teams.collect(db, "/archive", "daily", YESTERDAY, db.sources)
    assert {b["teamHq"] for b in blocks if b["teamKind"] == teams.CHANNEL} == {"프로젝트금융팀"}
    db.workspaces = {"pfws": "다른PF"}
    blocks, _used = teams.collect(db, "/archive", "daily", YESTERDAY, db.sources)
    assert {b["teamHq"] for b in blocks if b["teamKind"] == teams.CHANNEL} == {"다른PF"}


def test_summary_channels_are_left_out_of_daily_and_weekly_reports(monkeypatch):
    """2026-12-24 오너 결정 — `…_정기업데이트` 는 그 워크스페이스를 이미 요약한 채널이라 싣지 않는다."""
    assert teams.is_summary_channel("#가상PF_정기업데이트")
    assert teams.is_summary_channel("팀-기획_abb110-정기업데이트")
    assert not teams.is_summary_channel("#가상역세권개발")
    assert not teams.is_summary_channel("#정기업데이트_자료실")
    db = teams_world(monkeypatch)
    _project_channels(db)
    db.channels[("pfws", "CPJS")] = "#가상PF_정기업데이트"
    db.sources.add(("pfws", "CPJS"))
    did = dig(db, "CPJS", {"issues": ["이미 요약된 내용"]})
    db.digests[did]["ws"] = "pfws"
    for kind in ("daily", "weekly"):
        blocks, used = teams.collect(db, "/archive", kind, YESTERDAY, db.sources)
        assert all(b["channelId"] != "CPJS" for b in blocks)
        assert did not in used
    assert "가상역세권개발" in {b.get("teamName") for b in blocks}


def test_mapping_check_script_lists_unmapped_channels_without_names(monkeypatch):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "vip_team_mapping_check", ROOT / "scripts/vip_team_mapping_check.py"
    )
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    src = (ROOT / "scripts/vip_team_mapping_check.py").read_text(encoding="utf-8")
    assert "from tybot.envfile import load_env_file" in src and "load_env_file()" in src
    db = teams_world(monkeypatch)
    db.orgs.update(EXTRA_ORGS)
    db.channels[("other", "CFIN")] = "시험금융팀-공지"
    db.sources |= {("other", "CFIN"), ("other", "CINFO"), ("other", "CTYPO"), ("other", "CNONE")}
    db.source_names = {
        ("other", "CINFO"): "#팀_정보(ABB130)_공지",
        ("other", "CTYPO"): "#팀-오타_abb12x9-공지",
    }
    got = script.build(db, "/archive")
    assert got["sources"] == 13 and got["mapped"] == 9 and got["unmapped"] == 4
    assert got["byHow"] == {"code": 1, "org_name": 1, "rule": 7}
    assert got["byReason"] == {"code_not_in_chart": 3, "no_name": 1}
    unmapped = {r["channelId"]: r for r in got["unmappedChannels"]}
    assert unmapped["CTYPO"]["codes"] == ["ABB12X9"] and not unmapped["CTYPO"]["active"]
    assert unmapped["CSUB"]["codes"] == ["SUB011"]  # 계열사 — 태영 조직표 밖
    assert unmapped["CNONE"]["reason"] == "no_name"
    lines = script.format_lines(got)
    joined = "\n".join(lines)
    assert lines[0] == (
        "VIP 근거 채널 13개 · 수집 중 10개 · 팀에 묶임 9개 · 채널별로 표시 0개 · 못 묶음 4개"
    )
    assert "  other:CTYPO code_not_in_chart 코드=ABB12X9 (수집 중 아님)" in lines
    assert "  ABB130 채널 1 수집 중 0 — 수집 중인 채널 없음(늘 「내용 없음」)" in lines
    assert "  other:CINFO code 조직=ABB130 팀=ABB130 (수집 중 아님)" in lines
    # 채널 이름·팀 이름은 내지 않는다
    for name in ("시험금융팀", "정보", "오타", "기획", "공지", "#"):
        assert name not in joined
    # 이름에 조직 코드·조직 이름이 없는 채널은 못 묶은 채널이 아니라 「채널별로 표시」
    _project_channels(db)
    got = script.build(db, "/archive")
    assert got["perChannel"] == 2 and got["unmapped"] == 4 and "no_code" not in got["byReason"]
    lines = script.format_lines(got)
    assert "  pfws:CPJ1 채널별로 표시" in lines
    assert "  pfws:CPJ2 채널별로 표시" in lines
    assert not any("pfws" in ln and "no_code" in ln for ln in lines)
    assert "가상" not in "\n".join(lines)


def test_review_findings_go_to_the_check_cell_at_the_bottom(monkeypatch):
    """2026-12-24 오너 결정 — 문서 간 수치 불일치 같은 검토 지적은 현안이 아니라 확인필요(맨 아래)."""
    db = teams_world(monkeypatch)
    db.report_policy["daily"]["enabled"] = True
    dig(
        db,
        "C110",
        {
            "issues": ["임원회의 안건 확정 대기"],
            "check": ["개선계획 문서 본문과 별첨의 부채비율 수치 불일치"],
            "problems": ["입력 양식 누락"],
        },
    )
    db.nightly(later(TUESDAY, -195))
    slack, vip = Slack(member=set(c for _w, c in CHANNELS)), Slack()
    tick(db, TUESDAY, tybot={"mgmt": slack}, vip={"exec": vip})
    plan = cells(whole(vip, "XE1"))["기획팀"]
    heads = re.findall(r"^\*(\S+)\*", plan, flags=re.M)
    assert heads == ["성과", "현안", "문제점", "위험요인", "확인필요"]
    issues = plan.split("*현안*", 1)[1].split("*문제점*", 1)[0]
    check = plan.split("*확인필요*", 1)[1]
    assert "임원회의" in issues and "불일치" not in issues
    assert "• 개선계획 문서 본문과 별첨의 부채비율 수치 불일치" in check
    # TYBot 조직장 보고에는 같은 이름으로 보인다(섹션 표시 그대로)
    (manager,) = posts(slack, "UT1")
    assert "• [확인필요] 개선계획 문서 본문과 별첨의 부채비율 수치 불일치" in manager
    assert manager.index("[현안]") < manager.index("[문제점]") < manager.index("[확인필요]")


def test_a_period_without_any_item_is_not_sent(monkeypatch):
    db = teams_world(monkeypatch)
    db.nightly(later(TUESDAY, -195))
    vip = Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    assert vip.posts == [] and not [r for r in db.reports.values()]


# =============================================================================
# 정책·스키마
# =============================================================================


def test_the_view_is_off_by_default_and_goes_to_vipbot_users(monkeypatch):
    view = pr.PERSPECTIVES["exec_teams"]
    assert view.grantees and not view.designated
    assert view.teams and not view.per_org and not view.dynamic
    assert (
        view.sections == teams.SECTIONS == ("achievements", "issues", "problems", "risks", "check")
    )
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
    text = whole(vip, "XE1")
    assert text.startswith("📋 팀별 주간 요약 · 2026-12-07(월)~12-13(일)\n") and "주간 현안" in text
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
    assert len(posts(vip, "XE1")) == 3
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
    assert row["status"] == "would_send" and row["delivery"] == "canvas"
    assert vip.posts == [] and db.deliveries == [] and db.reports == {}
    assert got["bots"] == ["vipbot"] and len(got["teams"]) == 14


def test_test_send_looks_exactly_like_the_real_send_and_writes_no_delivery(monkeypatch):
    """2026-12-24 오너 결정 — 시험 발송도 실제와 똑같이: [시험]·통 번호 없음, 본부마다 표 한 통."""
    db = teams_world(monkeypatch)
    full_digests(db)
    vip = Slack()
    got = _test_run(db, vip=vip, dry_run=False)
    assert got["totals"] == {"sent": 1} and got["results"][0]["parts"] == 3
    texts = posts(vip, "XE1")
    first, second, third, *_ = texts[0].split("\n")
    assert first == "📋 팀별 일일 요약 · 2026-12-14(월)"
    assert second == "" and third == "■ *경영본부*"
    joined = "\n\n".join(texts)
    for gone in ("🧪", "[시험]", "미리보기", "(1/", "조직장에게 가는", "출처", "📎"):
        assert gone not in joined
    assert cell_names(joined) == CELL_ORDER
    assert len(tables(vip, "XE1")) == 3
    # 실제 발송과 같은 통
    real = Slack()
    db2 = teams_world(monkeypatch, designated=("E1",))
    full_digests(db2)
    tick(db2, TUESDAY, tybot={}, vip={"exec": real})
    assert posts(real, "XE1") == texts and tables(real, "XE1") == tables(vip, "XE1")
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

    db = teams_world(monkeypatch, grants=("E1", "E2", "E3"), designated=("E1", "E2", "E3"))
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
    assert got["totals"] == {"sent": 1} and len(posts(vip, "UE3")) == 3
    assert audits[-1]["metadata"]["view"] == "exec_teams"
    with pytest.raises(HTTPException) as caught:
        post(body=body.model_copy(update={"orgs": ["ABB110"]}), request=None, user=_admin())
    assert caught.value.status_code == 422


def test_console_lists_the_view_and_refuses_designating_recipients(monkeypatch):
    from test_perspective_report import _Conn, _routes, _user

    from tybot import bot_access
    from tybot.console.perspective_report_routes import RecipientsBody

    monkeypatch.setattr(
        bot_access, "decide_for_emp", lambda conn, **kw: bot_access.Decision(True, "allowed")
    )
    conn = _Conn({"SELECT emp_no FROM employee": [{"emp_no": "E1"}, {"emp_no": "E2"}]})
    endpoints, _audits = _routes(conn)
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as caught:
        endpoints[("PUT", "/api/perspective-reports/{key}/recipients")](
            key="exec_teams",
            body=RecipientsBody(empNos=["E1", "E2"], reason="경영진 지정"),
            request=None,
            user=_user(),
        )
    assert caught.value.status_code == 422 and "VIPBot 사용자 전원" in caught.value.detail
    listed = endpoints[("GET", "/api/perspective-reports")](user=_user())
    view = next(p for p in listed["perspectives"] if p["key"] == "exec_teams")
    assert view["teams"] and view["grantees"] and not view["designated"]
    assert view["title"] == "팀별 중요사항"


# =============================================================================
# 트리·첨부 링크 (2026-12-23 사용자 보고)
# =============================================================================


def test_the_text_fallback_keeps_the_tree_indentation(monkeypatch):
    db = teams_world(monkeypatch)
    many_teams(db)  # 14팀 모두 토목본부 아래
    vip = Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    got = posts(vip, "XE1")
    assert got[0].count("■ *토목본부*") == 1 and "(이어서)" not in got[0]
    for text in got[1:]:
        assert text.count("■ *") == 1
    # 팀 줄은 본부 아래 한 칸, 섹션 두 칸, 항목 세 칸
    assert (
        f"\n{rep.INDENT}━ *시험00팀*\n{rep.INDENT * 2}*성과*\n{rep.INDENT * 3}• 성과0-0" in got[0]
    )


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


def test_attachment_items_carry_no_file_link_or_mark(monkeypatch, tmp_path):
    """2026-12-23 사용자 결정 — 다른 워크스페이스 파일은 열리지 않아 첨부 링크·표시를 싣지 않는다."""
    db = teams_world(monkeypatch)
    url = "https://example-ws.slack.com/files/U0SYN/F0SYN1/plan.pdf"
    _canonical(tmp_path, "C110", "F0SYN1", "사업계획|<안>.pdf", url)
    _canonical(tmp_path, "C340", "F0SYN2", "공정표.pdf", "")  # permalink 없음
    _dig_file(db, "C110", "achievements", "사업계획 초안 완료", "F0SYN1")
    _dig_file(db, "C340", "issues", "공정률 62%", "F0SYN2")
    _dig_file(db, "C310", "problems", "입찰 서류 누락", "F0GONE")  # 정본 없음
    _canonical(tmp_path, "C340", "F0SYN3", "안전점검표.pdf", "")
    _dig_file(db, "C340", "risks", "안전점검표 상 추락 위험 2건", "F0SYN3")  # 이름이 이미 문장에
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
    text = whole(vip, "XE1")
    got = cells(text)
    # 링크·첨부 표시는 없지만 문서 이름은 맥락으로 앞에 붙는다(2026-12-31 사용자 요청)
    assert any(ln.startswith("• 「사업계획") and ln.endswith("」 사업계획 초안 완료") for ln in got["기획팀"].split("\n"))
    assert "• 「공정표」 공정률 62%" in got["토목현장팀"].split("\n")
    assert "• 입찰 서류 누락" in got["토목사업팀"].split("\n")  # 정본을 못 찾으면 그대로
    assert "• 안전점검표 상 추락 위험 2건" in got["토목현장팀"].split("\n")  # 이미 이름이 있으면 그대로
    for gone in ("📎", "http", ".pdf", "첨부 문서", "출처"):
        assert gone not in text


def test_a_stale_or_unregistered_source_drops_its_items(monkeypatch, tmp_path):
    db = teams_world(monkeypatch)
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
    text = whole(vip, "XE1")
    assert "사업계획" not in text and "공정률" not in text
    got = cells(text)
    # 근거 채널에서 빠진 공정회의 채널의 항목은 없고, 남은 현장 채널 덕에 팀은 「내용 없음」 으로 남는다
    assert got["토목현장팀"] == "━ *토목현장팀*\n내용 없음"
    db.sources.discard(("mgmt", "C182"))
    (report,) = [r for r in db.reports.values() if r["org_code"] == "view:exec_teams"]
    live = teams.live_blocks(db, "daily", report["blocks"], db.sources)
    again = "\n\n".join(m.text for m in teams.render_messages("daily", YESTERDAY, live))
    assert "토목현장팀" not in cells(again)  # 근거 채널이 하나도 없으면 자리도 없다
    assert got["기획팀"] == "━ *기획팀*\n내용 없음"  # stale — 항목만 빠진다
    assert "• 입찰 공고" in got["토목사업팀"]


def test_a_user_with_accounts_in_two_vip_workspaces_gets_one_each(monkeypatch):
    """2026-12-24 오너 결정 — 계정 있는 VIPBot 워크스페이스마다 한 통. 다시 돌려도 더 가지 않는다."""
    db = teams_world(monkeypatch)
    db.identities.append(("E1", "exec2", "YE1"))
    full_digests(db)
    a, b = Slack(), Slack()
    tick(db, TUESDAY, tybot={}, vip={"exec": a, "exec2": b})
    assert posts(a, "XE1") and posts(b, "YE1")
    assert posts(a, "XE2") and not posts(b, "XE2")  # E2 는 exec 에만 계정이 있다
    sent = sorted((d["emp"], d["workspace"]) for d in db.deliveries if d["status"] == "sent")
    assert sent == [("E1", "exec"), ("E1", "exec2"), ("E2", "exec")]
    tick(db, TUESDAY, tybot={}, vip={"exec": a, "exec2": b})
    assert len([d for d in db.deliveries if d["status"] == "sent"]) == 3

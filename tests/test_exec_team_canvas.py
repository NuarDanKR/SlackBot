"""VIPBot 「팀별 중요사항」 Canvas — 2026-12-24 오너 결정(표 메시지 여러 통은 읽기 어렵다).

거는 것:
- 받는 사람마다 Canvas 한 장(제목 = 보고 제목) + DM 한 줄(제목 · Canvas 열기), 권한은 그 사람만(read)
- 본문: `## ■ 본부`(조직 트리 순) ▸ `### 팀` ▸ `| 구분 | 내용 |` 표, 확인필요 맨 아래, 항목 없는 팀은
  「내용 없음」, 빈 칸은 「특이사항 없음」, 워크스페이스 프로젝트 묶음은 본부 뒤. 출처·채널 ID·규칙 설명 없음
- Canvas 만들기·권한 실패 → 표 메시지로 대체(내용 그대로), 고정 코드 `exec_teams_canvas_failed`
- 재시도는 두 번째 Canvas 를 만들지 않는다. Canvas 는 있고 DM 만 실패했으면 DM 만 다시
- 시험 발송은 실제와 똑같은 Canvas·DM
- 만든 Canvas 는 수집에서 빠진다(원칙 1 조건 5)

데이터는 전부 합성이다.
"""

from __future__ import annotations

import re
from datetime import date

import pytest
from report_scenario import Slack, later, tick
from test_exec_team_report import (
    _project_channels,
    _test_run,
    dig,
    full_digests,
    posts,
    tables,
    teams_world,
)
from test_report_dm_delivery import TUESDAY, YESTERDAY

from tybot import canvas_answer
from tybot import exec_team_report as teams
from tybot import perspective_report as pr
from tybot.archive.canvas import is_generated_canvas


@pytest.fixture(autouse=True)
def _state_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("STATE_DIR", str(tmp_path))


TITLE = teams.report_title("daily", YESTERDAY)


def _link(cid: str) -> str:
    return f"https://slack.example/docs/{cid}"


def _dm(cid: str, title: str = TITLE) -> str:
    return f"{title} — <{_link(cid)}|Canvas 열기>"


def _headings(md: str, level: str) -> list[str]:
    return [line[len(level) + 1 :] for line in md.split("\n") if line.startswith(level + " ")]


def _table_after(md: str, heading: str) -> list[list[str]]:
    """`### heading` 바로 아래 표 → 행마다 [구분, 내용](머리·구분선 제외)."""
    lines = md.split("\n")
    i = lines.index(f"### {heading}") + 2  # 제목 줄 뒤 빈 줄
    rows = []
    while i < len(lines) and lines[i].startswith("|"):
        cells = [c.strip() for c in re.split(r"(?<!\\)\|", lines[i].strip())[1:-1]]
        rows.append(cells)
        i += 1
    return rows[2:]


def _delivery(db):
    (d,) = [d for d in db.deliveries if d["channel"] == "vipbot" and d["slack_user"] == "XE1"]
    return d


def test_each_recipient_gets_one_canvas_and_one_dm_line(monkeypatch):
    db = teams_world(monkeypatch)
    _project_channels(db)
    full_digests(db)
    vip = Slack(canvas=True)
    for minutes in (0, 5, 10):
        tick(db, later(TUESDAY, minutes), tybot={}, vip={"exec": vip})
    # 받는 사람마다 한 장(내용이 받는 사람별로 걸러지므로 나눠 쓰지 않는다)
    assert [c["title"] for c in vip.canvases] == [TITLE, TITLE]
    assert sorted(vip.grants) == [("F001", "XE1"), ("F002", "XE2")] or sorted(vip.grants) == [
        ("F001", "XE2"),
        ("F002", "XE1"),
    ]
    for user in ("XE1", "XE2"):
        (cid,) = [c for c, u in vip.grants if u == user]
        assert posts(vip, user) == [_dm(cid)]
        assert tables(vip, user) == []  # 표 메시지는 가지 않는다
    assert vip.canvases[0]["markdown"] == vip.canvases[1]["markdown"]
    d = _delivery(db)
    assert d["status"] == "sent" and d["error_code"] == ""
    (cid,) = [c for c, u in vip.grants if u == "XE1"]
    units = d["sent_units"]
    assert units[:2] == [f"@canvas:{cid}", f"@link:{_link(cid)}"]
    assert units[2].startswith("@hash:") and units[3:] == [f"@dm:{cid}", "@granted"]
    # 생성 Canvas 기록 — 수집 제외의 한 겹
    assert canvas_answer.is_generated(cid)


def test_canvas_markdown_layout(monkeypatch):
    db = teams_world(monkeypatch, designated=("E1",))
    db.channels[("mgmt", "CTYPO")] = "#팀-오타_abb12x9-공지"
    db.sources.add(("mgmt", "CTYPO"))
    _project_channels(db)
    full_digests(db)
    dig(db, "C340", {"check": ["별첨 수치 대조 필요"], "issues": ["자재 단가 상승"]})
    vip = Slack(canvas=True)
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    (canvas,) = vip.canvases
    md = canvas["markdown"]
    # 첫 블록은 생성 문서 표식, 본문 H1 없음(Slack 이 Canvas 제목을 따로 보여 준다)
    assert md.startswith(teams.CANVAS_NOTICE + "\n\n")
    assert canvas_answer.REPORT_DISCLAIMER_MARK in md.split("\n")[0]
    assert _headings(md, "#") == []
    # 머리 문구 한 줄뿐 — 원문 우선 문장·본부 목차 줄 없음(2026-12-24 오너 결정)
    assert teams.CANVAS_NOTICE.startswith("> VIPBot이 각 팀별 내용을 수집하여 자동 생성한 보고서입니다.")
    assert "월요일에는 지난주 주간 요약, 화~금요일에는 전날 일일 요약" in teams.CANVAS_NOTICE
    assert "\n" not in teams.CANVAS_NOTICE
    assert "원문이 우선" not in md
    assert " · " not in md.split("## ")[0]
    assert md.split("\n")[2] == "## ■ 경영본부"
    assert _headings(md, "##") == ["■ 경영본부", "■ 토목본부", "■ 투자사업본부", "■ 가상PF"]
    names = _headings(md, "###")
    assert names == [
        "기획팀",
        "본부 직속",
        "토목사업팀",
        "토목현장팀",
        "본부 직속",
        "가상물류센터PF",
        "가상역세권개발",
    ]
    # 팀 표 — 구분 여섯 줄(비고 포함), 확인필요 맨 아래, 빈 칸은 특이사항 없음, 여러 항목은 <br> 로 이은 • 글 줄(목록 아님 — 열 너비)
    rows = _table_after(md, "토목현장팀")
    assert [r[0] for r in rows] == [
        "**성과**",
        "**현안**",
        "**문제점**",
        "**위험요인**",
        "**비고**",
        "**확인필요**",
    ]
    assert rows[0][1] == "가설 완료"
    assert rows[1][1] == "• 공정률 62%<br>• 자재 단가 상승"
    assert rows[2][1] == teams.EMPTY_CELL
    # 팀 칸으로 분류되지 않은 digest 항목(중요사항·일정 등)은 비고(2026-12-31 사용자 결정)
    assert rows[4][1] == "중요 칸은 4칸이 아니다"
    assert rows[5][1] == "별첨 수치 대조 필요"
    assert _table_after(md, "기획팀")[4] == ["**비고**", "임원회의 12/20"]
    assert "| 구분 | 내용 |" in md
    # 항목 없는 프로젝트는 표 없이 「내용 없음」
    lines = md.split("\n")
    i = lines.index("### 가상물류센터PF")
    assert lines[i + 1 : i + 3] == ["", teams.EMPTY_TEAM]
    # escape — Slack 특수 표기·표 구분자가 구조를 깨지 않는다. 일일은 날짜 없음
    assert "인력 이탈 \\<!channel\\> 우려" in md
    assert "(12-" not in md
    # 출처·첨부·채널 ID·워크스페이스 키·규칙 설명·시험 표시 없음
    for gone in (
        "출처",
        "📎",
        "CPJ1",
        "pfws",
        "C340",
        "조직 코드",
        "미분류",
        "[시험]",
        "오타",
        "계열사 자료",
        "폐지 팀 자료",
    ):
        assert gone not in md
    # 표 하나는 300칸 아래(머리 포함 7행 × 2열)
    assert all(len(_table_after(md, n)) <= 6 for n in set(names) - {"가상물류센터PF"})


def test_weekly_items_keep_their_short_date():
    block = {
        "teamCode": "ABB110",
        "teamName": "기획팀",
        "teamKind": "team",
        "teamHq": "경영본부",
        "teamPath": ["ABB100", "ABB110"],
        "items": [
            {"section": "issues", "text": "주간 현안 | 파이프", "day": "2026-12-17"},
            {"section": "issues", "text": "*굵게 아님*", "day": "2026-12-18"},
        ],
    }
    md = teams.canvas_markdown("weekly", [block])
    assert "| **현안** | • 주간 현안 \\| 파이프 (12-17)<br>• \\*굵게 아님\\* (12-18) |" in md
    assert teams.canvas_markdown("weekly", [{**block, "items": []}]) == ""


def test_canvas_failure_falls_back_to_the_table_messages(monkeypatch, caplog):
    db = teams_world(monkeypatch, designated=("E1",))
    full_digests(db)
    vip = Slack()  # Canvas 를 못 만드는 워크스페이스(canvas_disabled)
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    got = posts(vip, "XE1")
    assert len(got) == 3 and got[0].startswith(TITLE + "\n")  # 본부마다 표 한 통, 첫 통에 제목
    assert len(tables(vip, "XE1")) == 3
    assert "exec_teams_canvas_failed slack=canvas_disabled" in caplog.text
    d = _delivery(db)
    assert d["status"] == "sent"
    assert d["error_code"] == "exec_teams_canvas_failed:canvas_disabled"
    assert d["sent_units"][0] == "@fallback:canvas_disabled"


def test_grant_failure_falls_back_without_a_second_canvas(monkeypatch, caplog):
    db = teams_world(monkeypatch, designated=("E1",))
    full_digests(db)
    vip = Slack(canvas=True, grant_fail="failed_to_update_user_ids")
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    got = posts(vip, "XE1")
    # Canvas 링크 한 줄은 이미 갔고, 열 수 없으니 표 메시지로 내용을 보낸다
    assert got[0] == _dm("F001") and len(got) == 4 and len(tables(vip, "XE1")) == 3
    assert "exec_teams_canvas_failed slack=failed_to_update_user_ids" in caplog.text
    d = _delivery(db)
    assert d["status"] == "sent"
    assert d["error_code"] == "exec_teams_canvas_failed:failed_to_update_user_ids"
    assert len(vip.canvases) == 1


class DmFlaky(Slack):
    """첫 chat_postMessage(Canvas 링크 DM)만 일시 오류."""

    def __init__(self, **kw):
        super().__init__(canvas=True, **kw)
        self.calls = 0

    def chat_postMessage(self, channel, text, **kw):
        self.calls += 1
        if self.calls == 1:
            raise self._error("ratelimited")
        super().chat_postMessage(channel, text, **kw)


def test_a_retry_after_a_failed_dm_resends_only_the_dm(monkeypatch):
    db = teams_world(monkeypatch, designated=("E1",))
    full_digests(db)
    vip = DmFlaky()
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    d = _delivery(db)
    assert d["status"] == "queued" and d["error_code"] == "ratelimited"
    assert d["sent_units"][:2] == ["@canvas:F001", f"@link:{_link('F001')}"]
    assert len(d["sent_units"]) == 3 and d["sent_units"][2].startswith("@hash:")
    assert vip.grants == [] and posts(vip, "XE1") == []
    for minutes in (1, 10, 20):
        tick(db, later(TUESDAY, minutes), tybot={}, vip={"exec": vip})
    assert len(vip.canvases) == 1  # 두 번째 Canvas 없음
    assert posts(vip, "XE1") == [_dm("F001")] and vip.grants == [("F001", "XE1")]
    assert d["status"] == "sent" and d["error_code"] == ""


def test_a_permanent_dm_error_fails_without_more_canvases(monkeypatch):
    db = teams_world(monkeypatch, designated=("E1",))
    full_digests(db)
    vip = Slack(canvas=True, fail="user_not_found")
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    d = _delivery(db)
    assert d["status"] == "failed" and d["error_code"] == "user_not_found"
    assert len(vip.canvases) == 1


def test_an_already_granted_row_sends_nothing_again(monkeypatch):
    db = teams_world(monkeypatch, designated=("E1",))
    full_digests(db)
    plan = pr.plan(
        db,
        "/archive",
        "daily",
        YESTERDAY,
        vip_workspaces=["exec"],
        policy={"exec_teams": {"enabled": True, "kinds": ["daily"]}},
    )
    assert plan.deliveries == 1
    d = _delivery(db)
    d["sent_units"] = ["@canvas:F009", f"@link:{_link('F009')}", "@dm", "@granted"]
    vip = Slack(canvas=True)
    pr.send_due(db, {"exec": vip}, now=TUESDAY)
    assert vip.canvases == [] and vip.posts == [] and d["status"] == "sent"


def test_test_send_makes_the_same_canvas_and_dm_as_the_real_send(monkeypatch):
    db = teams_world(monkeypatch)
    full_digests(db)
    test = Slack(canvas=True)
    got = _test_run(db, vip=test, dry_run=False)
    (row,) = got["results"]
    assert row["status"] == "sent" and row["delivery"] == "canvas"
    assert db.deliveries == [] and db.reports == {}
    real = Slack(canvas=True)
    db2 = teams_world(monkeypatch, designated=("E1",))
    full_digests(db2)
    tick(db2, TUESDAY, tybot={}, vip={"exec": real})
    assert [(c["title"], c["markdown"]) for c in test.canvases] == [
        (c["title"], c["markdown"]) for c in real.canvases
    ]
    assert posts(test, "XE1") == posts(real, "XE1") == [_dm("F001")]
    assert test.grants == real.grants == [("F001", "XE1")]
    lines = "\n".join(teams_lines(got))
    assert "Canvas 1장 + DM 1줄" in lines and "[시험]" not in test.canvases[0]["markdown"]
    # 시험에서도 Canvas 실패는 표 메시지로, 사유가 보인다
    fallback = _test_run(db, vip=Slack(), dry_run=False)
    (row,) = fallback["results"]
    assert row["status"] == "sent" and row["delivery"] == "exec_teams_canvas_failed:canvas_disabled"
    assert "Canvas 실패(canvas_disabled) → 표 메시지로 대체" in "\n".join(teams_lines(fallback))


def teams_lines(result):
    from tybot import report_test_send as ts

    return ts.format_lines(result)


def test_report_canvases_are_excluded_from_collection():
    for kind, start in (("daily", date(2026, 12, 22)), ("weekly", date(2026, 12, 14))):
        assert is_generated_canvas(teams.report_title(kind, start))
    assert is_generated_canvas("사람 문서", body=teams.CANVAS_NOTICE + "\n\n## ■ 경영본부")
    assert not is_generated_canvas("📋 팀 회의록")


def test_too_large_canvas_falls_back(monkeypatch):
    monkeypatch.setattr(teams, "CANVAS_MAX_BYTES", 100)
    db = teams_world(monkeypatch, designated=("E1",))
    full_digests(db)
    vip = Slack(canvas=True)
    tick(db, TUESDAY, tybot={}, vip={"exec": vip})
    assert vip.canvases == [] and len(tables(vip, "XE1")) == 3
    assert _delivery(db)["error_code"] == "exec_teams_canvas_failed:too_large"


def test_a_retry_never_reuses_a_canvas_built_from_content_no_longer_visible(monkeypatch):
    """보안: 만든 뒤 DM 이 실패하고 그사이 권한·원문이 바뀌면, 옛 Canvas 에 링크·권한을 주지 않는다."""
    from tybot import exec_team_report as et

    made, deleted, grants, dms = [], [], [], []

    def create(client, body, **kw):
        cid = f"F{len(made) + 1:03d}"
        made.append((cid, body))
        return type("Made", (), {"canvas_id": cid, "permalink": f"https://slack.example/docs/{cid}"})()

    class Client:
        fail_dm = True

        def chat_postMessage(self, channel, text, **kw):
            if self.fail_dm:
                self.fail_dm = False
                raise RuntimeError("ratelimited")
            dms.append(text)

        def canvases_delete(self, canvas_id):
            deleted.append(canvas_id)

    monkeypatch.setattr(et, "canvas_markdown", lambda kind, blocks: "\n".join(blocks))
    monkeypatch.setattr(canvas_answer, "create", create)
    monkeypatch.setattr(canvas_answer, "grant_user", lambda c, cid, u: grants.append((cid, u)))
    units: list[str] = []
    kw = dict(kind="daily", start=YESTERDAY, slack_user="XE1", workspace="exec", ref="r1",
              record=units.extend)
    client = Client()
    first = et.send_canvas(client, "D1", blocks=["기획팀 비밀 현안"], done=(), **kw)
    assert first[0] == "error" and grants == [] and dms == []
    # 그사이 받는 사람이 그 채널 권한을 잃어 지금 블록이 달라졌다
    second = et.send_canvas(client, "D1", blocks=["자금팀 현안"], done=tuple(units), **kw)
    assert second == ("sent", "")
    assert deleted == ["F001"]
    assert grants == [("F002", "XE1")]
    assert len(dms) == 1 and "F002" in dms[0] and "F001" not in dms[0]


def test_a_retry_with_unchanged_content_reuses_the_canvas(monkeypatch):
    from tybot import exec_team_report as et

    made, grants = [], []

    def create(client, body, **kw):
        made.append(body)
        return type("Made", (), {"canvas_id": "F001", "permalink": "https://slack.example/docs/F001"})()

    class Client:
        calls = 0

        def chat_postMessage(self, channel, text, **kw):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("ratelimited")

        def canvases_delete(self, canvas_id):
            raise AssertionError("같은 본문이면 지우지 않는다")

    monkeypatch.setattr(et, "canvas_markdown", lambda kind, blocks: "\n".join(blocks))
    monkeypatch.setattr(canvas_answer, "create", create)
    monkeypatch.setattr(canvas_answer, "grant_user", lambda c, cid, u: grants.append((cid, u)))
    units: list[str] = []
    kw = dict(kind="daily", start=YESTERDAY, slack_user="XE1", workspace="exec", ref="r1",
              record=units.extend)
    client = Client()
    et.send_canvas(client, "D1", blocks=["같은 내용"], done=(), **kw)
    assert et.send_canvas(client, "D1", blocks=["같은 내용"], done=tuple(units), **kw) == ("sent", "")
    assert len(made) == 1 and grants == [("F001", "XE1")]

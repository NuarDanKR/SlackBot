"""B-110 2단계 — 관점 머리 요약(LLM). 원칙 1 조건 4 의 오너 예외(2026-12-10).

거는 것:
- 문장마다 digest 항목 번호를 인용해야 하고, 숫자·날짜·조직명은 인용 항목 안에 있어야 한다
- 받는 사람에게 안 보이는(VIP 근거 아님·stale) 블록을 인용한 문장은 빠진다
- 같은 입력이면 다시 부르지 않는다 · 예산이 없으면 저장하지 않고 미룬다 · 실패는 저장한다
- 실패·예산 소진이면 조립만 간다(fallback) · 출처는 인용 항목의 조직·원문 날짜
"""

from __future__ import annotations

import json
from datetime import date, datetime

from tybot import perspective_report as pr
from tybot import perspective_summary as ps
from tybot.channel_digest import KST

WEEK = date(2026, 11, 30)


def _item(section, text, day="2026-12-01"):
    return {
        "section": section,
        "title": section,
        "text": text,
        "day": day,
        "refs": [{"kind": "archive_line"}],
    }


def _blocks():
    return [
        {
            "workspace": "mgmt",
            "channelId": "C110",
            "digestId": "d1",
            "label": "[기획팀]경영계획",
            "orgCode": "ABB110",
            "orgName": "기획팀",
            "items": [
                _item("risks", "공사비 12억원 증가 우려"),
                _item("issues", "12월 5일 이사회 상정"),
            ],
        },
        {
            "workspace": "mgmt",
            "channelId": "C270",
            "digestId": "d2",
            "label": "[법무팀]소송",
            "orgCode": "ABB270",
            "orgName": "법무팀",
            "items": [_item("risks", "하도급 소송 3건 계류")],
        },
    ]


NAMES = {"기획팀", "법무팀", "회계팀"}


def _check(lines):
    blocks = _blocks()
    _, index = ps.numbered(blocks)
    return ps.check(json.dumps({"lines": lines}, ensure_ascii=False), blocks, index, NAMES)


# --- 가드 ------------------------------------------------------------------------


def test_numbered_input_gives_each_item_an_id_and_masks():
    body, index = ps.numbered(_blocks())
    assert index == {"I1": (0, 0), "I2": (0, 1), "I3": (1, 0)}
    assert "[I3] (법무팀" in body


def test_a_grounded_line_is_kept_with_its_item_positions():
    got = _check(
        [{"text": "기획팀 공사비 12억원 증가 우려, 12월 5일 이사회 상정", "items": ["I1", "I2"]}]
    )
    assert got.code == "" and got.lines[0].items == ((0, 0), (0, 1))


def test_numbers_not_in_cited_items_drop_the_line():
    got = _check([{"text": "공사비 15억원 증가", "items": ["I1"]}])
    assert got.lines == [] and got.code == "summary_empty" and got.dropped == 1


def test_a_number_from_an_uncited_item_is_not_allowed():
    got = _check([{"text": "소송 3건 계류", "items": ["I1"]}])  # 3건은 I3 에 있다
    assert got.lines == []


def test_an_uncited_org_name_drops_the_line():
    got = _check([{"text": "법무팀 공사비 증가 우려", "items": ["I1"]}])
    assert got.lines == []
    ok = _check([{"text": "법무팀 하도급 소송 계류", "items": ["I3"]}])
    assert len(ok.lines) == 1


def test_lines_without_items_or_bad_shape_are_dropped():
    assert _check([{"text": "근거 없는 문장", "items": []}]).lines == []
    assert _check([{"text": "번호 틀림", "items": ["I99", "X1"]}]).lines == []
    blocks = _blocks()
    _, index = ps.numbered(blocks)
    assert ps.check("not json", blocks, index, NAMES).code == "summary_shape"


def test_line_count_is_capped():
    many = [{"text": "하도급 소송 계류", "items": ["I3"]}] * 20
    assert len(_check(many).lines) == ps.MAX_LINES


# --- 수신자별 거름 · 출처 -----------------------------------------------------------


def test_a_line_citing_a_hidden_block_is_removed_for_that_recipient():
    blocks = _blocks()
    lines = [ps.Line("기획 위험", ((0, 0),)), ps.Line("기획·법무 위험", ((0, 0), (1, 0)))]
    only_planning = [blocks[0]]
    assert [ln.text for ln in ps.visible_lines(lines, blocks, only_planning)] == ["기획 위험"]
    assert len(ps.visible_lines(lines, blocks, blocks)) == 2


def test_rendered_lines_cite_the_source_org_and_day_not_the_sentence():
    blocks = _blocks()
    text = ps.render_lines([ps.Line("하도급 <!channel> 소송 계류", ((1, 0),))], blocks)
    assert "[법무팀]소송 📄2026-12-01" in text
    assert "<!channel>" not in text and "&lt;!channel&gt;" in text
    assert ps.render_lines([], blocks) == ""


# --- 한 번만 · 예산 · 실패 ----------------------------------------------------------


class _Cur:
    def __init__(self, conn):
        self.conn, self.rows = conn, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        flat = " ".join(sql.split())
        self.conn.log.append((flat, params))
        self.rows = []
        if flat.startswith("SELECT lines, code FROM perspective_summary"):
            row = self.conn.saved.get(params[0])
            self.rows = [row] if row else []
        elif flat.startswith("INSERT INTO perspective_summary"):
            self.conn.saved.setdefault(
                params[0], {"lines": json.loads(params[4]), "code": params[5]}
            )

    def fetchone(self):
        return self.rows[0] if self.rows else None


class _Conn:
    def __init__(self):
        self.saved, self.log = {}, []

    def cursor(self):
        return _Cur(self)

    def commit(self):
        pass

    def rollback(self):
        pass


class _Budget:
    def __init__(self, ok=True):
        self.ok, self.spent = ok, []

    def allows(self, estimate):
        return self.ok

    def spend(self, workspace, usd):
        self.spent.append((workspace, usd))


class _Router:
    def __init__(self, text):
        self.text, self.calls = text, 0

    def complete(self, messages, **kw):
        from tybot.gateway.base import LLMResponse

        self.calls += 1
        if isinstance(self.text, Exception):
            raise self.text
        return LLMResponse(self.text, kw["model"], "anthropic", 100, 50, 0.002)


GOOD = json.dumps(
    {"lines": [{"text": "하도급 소송 3건 계류", "items": ["I3"]}]}, ensure_ascii=False
)


def _ensure(conn, router, budget, key="k1"):
    return ps.ensure(
        conn,
        lambda: router,
        key=key,
        report_id="r1",
        perspective="ceo",
        blocks=_blocks(),
        model="claude-haiku-4-5-20251001",
        org_names=NAMES,
        budget=budget,
    )


def test_same_input_is_generated_once_and_spend_goes_to_the_report_pool_ledger():
    conn, router, budget = _Conn(), _Router(GOOD), _Budget()
    assert _ensure(conn, router, budget) == "ok"
    assert _ensure(conn, router, budget) == "cached"
    assert router.calls == 1 and budget.spent == [("ceo", 0.002)]
    lines, code = ps.load(conn, "k1")
    assert code == "" and lines[0].items == ((1, 0),)


def test_no_budget_defers_without_saving_so_a_later_run_retries():
    conn, router = _Conn(), _Router(GOOD)
    assert _ensure(conn, router, _Budget(ok=False)) == "budget_deferred"
    assert router.calls == 0 and ps.load(conn, "k1") is None
    assert _ensure(conn, router, _Budget()) == "ok"


def test_a_model_failure_is_saved_so_the_same_input_is_not_paid_twice():
    conn, router = _Conn(), _Router(RuntimeError("boom"))
    assert _ensure(conn, router, _Budget()) == "summary_llm_RuntimeError"
    assert _ensure(conn, router, _Budget()) == "cached" and router.calls == 1
    assert ps.load(conn, "k1")[0] == []


def test_cache_key_changes_with_prompt_revision_input_and_period(monkeypatch):
    base = ps.cache_key("rev", "view:ceo", "2026-11-30")
    assert base != ps.cache_key("rev2", "view:ceo", "2026-11-30")
    assert base != ps.cache_key("rev", "view:cfo", "2026-11-30")
    assert base != ps.cache_key("rev", "view:ceo", "2026-12-07")
    monkeypatch.setattr(ps, "PROMPT_REVISION", "v2")
    assert base != ps.cache_key("rev", "view:ceo", "2026-11-30")


# --- 보고와 연결 -------------------------------------------------------------------


class _Client:
    def __init__(self):
        self.posts = []

    def conversations_open(self, users):
        return {"channel": {"id": "D1"}}

    def chat_postMessage(self, **kw):
        self.posts.append(kw)


class _SendConn(_Conn):
    def __init__(self, blocks, saved=None, sources=(("mgmt", "C110"), ("mgmt", "C270"))):
        super().__init__()
        self.blocks, self.sources = blocks, sources
        if saved:
            self.saved.update(saved)

    def cursor(self):
        conn = self

        class C(_Cur):
            def execute(self, sql, params=()):
                flat = " ".join(sql.split())
                if "d.channel = %s" in flat and "FROM org_report_delivery d" in flat:
                    self.rows = [
                        {
                            "id": 1,
                            "workspace": "exec",
                            "slack_user": "U1",
                            "attempts": 0,
                            "org_code": "view:ceo",
                            "kind": "weekly",
                            "period_start": WEEK,
                            "blocks": conn.blocks,
                            "report_revision": "rev1",
                        }
                    ]
                    return
                if "FROM bot_source_channel" in flat:
                    self.rows = [{"workspace": w, "channel_id": c} for w, c in conn.sources]
                    return
                if "WHERE id = ANY" in flat:
                    self.rows = [{"id": "d1"}, {"id": "d2"}]
                    return
                if flat.startswith("SELECT code, name FROM org_unit"):
                    self.rows = []
                    return
                super().execute(sql, params)

            def fetchall(self):
                return list(self.rows)

        return C(conn)


def _allow(monkeypatch):
    from tybot import bot_access

    monkeypatch.setattr(
        bot_access, "may_use_bot", lambda conn, **kw: bot_access.Decision(True, "allowed", "E1")
    )


def test_send_puts_the_summary_first_and_hides_lines_on_hidden_channels(monkeypatch):
    _allow(monkeypatch)
    key = ps.cache_key("rev1", "view:ceo", WEEK.isoformat())
    saved = {
        key: {
            "code": "",
            "lines": [
                {"text": "기획 공사비 12억원 증가 우려", "items": [[0, 0]]},
                {"text": "법무 하도급 소송 3건 계류", "items": [[1, 0]]},
            ],
        }
    }
    conn = _SendConn(_blocks(), saved, sources=(("mgmt", "C110"),))  # 법무 채널은 VIP 근거가 아님
    client = _Client()
    assert pr.send_due(conn, {"exec": client}).sent == 1
    text = client.posts[0]["text"]
    assert text.index("*핵심 요약*") < text.index("━ *기획팀*")
    assert "공사비 12억원" in text and "소송 3건" not in text


def test_without_a_summary_the_assembled_report_still_goes(monkeypatch):
    _allow(monkeypatch)
    conn = _SendConn(_blocks())
    client = _Client()
    assert pr.send_due(conn, {"exec": client}).sent == 1
    assert "*핵심 요약*" not in client.posts[0]["text"] and "━ *법무팀*" in client.posts[0]["text"]


def test_plan_asks_for_a_summary_per_report(monkeypatch):
    from tybot import org_report as rep

    monkeypatch.setattr(
        rep,
        "org_channels",
        lambda conn, root, active: [rep.OrgChannel("mgmt", "C110", "#팀-기획", "ABB110")],
    )
    monkeypatch.setattr(rep, "org_scope", lambda conn, org: {org})
    monkeypatch.setattr(
        rep,
        "assemble",
        lambda conn, kind, start, chs, root=None: (
            [
                {
                    "workspace": "mgmt",
                    "channelId": c.channel_id,
                    "digestId": "d1",
                    "label": "x",
                    "items": [_item("risks", "r")],
                }
                for c in chs
            ],
            ["d1"],
        ),
    )

    class Conn(_Conn):
        def cursor(self):
            conn = self

            class C(_Cur):
                def execute(self, sql, params=()):
                    flat = " ".join(sql.split())
                    conn.log.append((flat, params))
                    self.rowcount = 1
                    self.rows = []
                    if "FROM perspective_recipient r" in flat:
                        self.rows = [{"emp_no": "E1", "workspace": "exec", "slack_user": "U1"}]
                    elif flat.startswith("SELECT code, name FROM org_unit"):
                        self.rows = [{"code": "ABB110", "name": "기획팀"}]

                def fetchall(self):
                    return list(self.rows)

            return C(conn)

    seen = []
    pr.plan(
        Conn(),
        "/a",
        "weekly",
        WEEK,
        vip_workspaces=["exec"],
        policy={"ceo": {"enabled": True, "kinds": ["weekly"]}},
        active=[],
        summarizer=lambda unit, rev, rid, start, blocks, names: (
            seen.append((unit.code, start, names)) or "ok"
        ),
    )
    assert seen == [("view:ceo", WEEK, {"기획팀"})]


def test_run_reports_summary_outcomes(monkeypatch):
    from tybot import org_report as rep

    seen = {}

    def fake_plan(*args, **kwargs):
        seen["summarizer"] = kwargs["summarizer"]
        return rep.PlanStats()

    monkeypatch.setattr(pr, "load_policy", lambda conn: {"ceo": {"enabled": True, "kinds": ["weekly"]}})
    monkeypatch.setattr(pr, "plan", fake_plan)
    monkeypatch.setattr(rep, "load_policy", lambda conn: {})  # 주간 보충 판단용 조직장 시각
    monkeypatch.setattr(pr, "send_due", lambda *a, **kw: rep.SendStats())
    monkeypatch.setattr(pr, "make_summarizer", lambda conn, now, counts: lambda *a: "ok")
    out = pr.run(object(), "/a", datetime(2026, 12, 7, 8, tzinfo=KST), kinds=["weekly"], clients={"exec": 1})
    assert out["summaries"] == {} and seen["summarizer"] is not None
    off = pr.run(object(), "/a", datetime(2026, 12, 7, 8, tzinfo=KST), kinds=["weekly"],
                 clients={"exec": 1}, summarize=False)
    assert off["planned"] == {"weekly": rep.PlanStats().to_json()}

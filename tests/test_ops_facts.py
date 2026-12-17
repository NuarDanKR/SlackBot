"""운영 사례 2026-12-17 14:34 — 「VIPBot과 DM 가능한 인원은 누구인가?」.

예전 답: Slack 원문만 검색해 「명단이 없다」. 원인(코드로 확인):

1. 의도 종류(`intent.KINDS`)에 운영 사실 질의가 없었다 — status 는 「봇 자신의 연결·수집」 이라
   분해기·규칙 모두 이 질문을 search 로 보냈다
2. search 는 `engine.respond` → 아카이브·실시간 검색뿐이다. 권한 명단은 원문이 아니라 DB 에 있다

고친 뒤의 계약(`tybot.ops_facts`):

- 봇을 가리키는 운영 사실 질문은 `ops_fact` — 정본 DB 고정 질의로 답한다(아카이브 검색 없음)
- 「권한 부여」·「지금 DM 사용 가능」·「보고 DM 수신자」 를 가른다. 모호하면 되묻는다
- 판정은 `bot_access.decide_for_emp`·`may_use_bot` 을 **호출**한다
- 타인 명단은 콘솔에 지정된 유효한 VIPBot 권한자 + DM 에서만. 그 밖은 본인 상태·인원 수
- DB 오류·연결 확인 실패는 「확인하지 못함」 — 0명이 아니다
"""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tybot import bot_access, intent, ops_facts
from tybot.access import RequestContext
from tybot.answer import Answer
from tybot.audit import CONFIRM_MARK, QALog
from tybot.slack.pilot import WorkspaceBot

QUESTION = "VIPBot과 DM 가능한 인원은 누구인가?"
NOW = datetime(2026, 12, 17, 5, 34, tzinfo=UTC)  # 14:34 KST
VIP_WS = ["tyexec"]


@pytest.fixture(autouse=True)
def _default_master_path(monkeypatch):
    monkeypatch.delenv("TYBOT_MASTER_V2_WORKSPACES", raising=False)


# --- 가짜 정본 DB: 고정 질의만 안다 -----------------------------------------------


class FakeDB:
    """`bot_access`·`ops_facts` 의 고정 질의만 흉내 낸다. 모르는 SQL 은 실패시킨다."""

    def __init__(self):
        future = datetime.now(UTC) + timedelta(days=30)
        past = datetime.now(UTC) - timedelta(days=1)
        self.employees = {
            "E1": {"name": "가나다", "active": True},  # 권한 유효 · 매핑 있음 → allowed
            "E2": {"name": "라마바", "active": True},  # 권한 만료 → expired
            "E3": {"name": "사아자", "active": False},  # 퇴직 · 권한 줄 남음 → inactive_employee
            "E4": {"name": "차카타", "active": True},  # 회수 → 명단 밖(no_grant)
            "E5": {"name": "파하가", "active": True},  # 권한 유효 · VIP 매핑 없음 → no_identity
            "E6": {"name": "나다라", "active": True},  # 권한 없음 · 매핑 있음
        }
        self.grants = [
            {"id": 1, "emp_no": "E1", "expires_at": future, "revoked_at": None},
            {"id": 2, "emp_no": "E2", "expires_at": past, "revoked_at": None},
            {"id": 3, "emp_no": "E3", "expires_at": None, "revoked_at": None},
            {"id": 4, "emp_no": "E4", "expires_at": None, "revoked_at": past},
            {"id": 5, "emp_no": "E5", "expires_at": None, "revoked_at": None},
        ]
        self.identities = [
            {"workspace": "tyexec", "slack_user": "UE1", "emp_no": "E1"},
            {"workspace": "tyexec", "slack_user": "UE2", "emp_no": "E2"},
            {"workspace": "tyexec", "slack_user": "UE3", "emp_no": "E3"},
            {"workspace": "tyexec", "slack_user": "UE4", "emp_no": "E4"},
            {"workspace": "tyexec", "slack_user": "UE6", "emp_no": "E6"},
            {"workspace": "tyit", "slack_user": "UT5", "emp_no": "E5"},
            {"workspace": "tyit", "slack_user": "UT1", "emp_no": "E1"},
        ]
        self.sources = [{"workspace": "tyexec", "channel_id": "C-EXEC"}]
        self.fail_on: str = ""
        self.queries: list[str] = []

    @contextlib.contextmanager
    def connect(self):
        yield self

    def cursor(self):
        return FakeCursor(self)


class FakeCursor:
    def __init__(self, db: FakeDB):
        self.db = db
        self.rows: list = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        db = self.db
        db.queries.append(sql)
        if db.fail_on and db.fail_on in sql:
            raise RuntimeError("db down")
        p = params or {}
        if sql == bot_access.GRANT_SQL:
            emp = db.employees.get(p["emp_no"])
            if emp is None:
                self.rows = []
                return
            g = next(
                (g for g in db.grants if g["emp_no"] == p["emp_no"] and g["revoked_at"] is None),
                None,
            )
            live = g is not None and (
                g["expires_at"] is None or g["expires_at"] > datetime.now(UTC)
            )
            self.rows = [
                {
                    "emp_no": p["emp_no"],
                    "active": emp["active"],
                    "grant_id": g["id"] if g else None,
                    "expires_at": g["expires_at"] if g else None,
                    "live": live,
                }
            ]
        elif sql == bot_access.IDENTITY_SQL:
            self.rows = [
                {"emp_no": i["emp_no"]}
                for i in db.identities
                if i["workspace"] == p["workspace"] and i["slack_user"] == p["slack_user"]
            ]
        elif sql == bot_access.SOURCE_SQL:
            self.rows = list(db.sources)
        elif sql == ops_facts.GRANTEES_SQL:
            emps = sorted({g["emp_no"] for g in db.grants if g["revoked_at"] is None})
            self.rows = [{"emp_no": e, "name": db.employees[e]["name"]} for e in emps]
        elif sql == ops_facts.IDENTITIES_SQL:
            self.rows = [
                dict(i)
                for i in db.identities
                if i["workspace"] in p["workspaces"] and i["emp_no"] in p["emp_nos"]
            ]
        elif sql == ops_facts.NAMES_SQL:
            self.rows = [
                {"emp_no": e, "name": db.employees[e]["name"]}
                for e in p["emp_nos"]
                if e in db.employees
            ]
        else:  # 고정 질의 밖 — 임의 SQL 은 없다
            raise AssertionError(f"unexpected SQL: {sql[:60]}")

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


def _answer(
    db,
    question=QUESTION,
    *,
    user="UE1",
    workspace="tyexec",
    admin=False,
    private=True,
    workspaces=lambda bot: list(VIP_WS),
    current_bot="vipbot",
):
    return ops_facts.answer(
        question,
        connect=db.connect,
        workspace=workspace,
        slack_user=user,
        current_bot=current_bot,
        private_place=private,
        now=NOW,
        workspaces_fn=workspaces,
        admin_check=lambda conn, **kw: admin,
    )


# --- 1. 분류: 원 질문은 운영 사실 질의다 --------------------------------------------


def test_repro_original_question_is_ops_fact_not_archive_search():
    """예전에는 규칙·분해기 모두 search 였다(→ 아카이브 검색 → 「명단이 없다」)."""
    assert "ops_fact" in intent.KINDS
    assert intent.classify_by_rule(QUESTION).kind == "ops_fact"
    tasks = intent.plan(QUESTION, None)
    assert [t.kind for t in tasks] == ["ops_fact"]
    assert "ops_fact" in intent.SELF_KINDS


def test_rule_routes_before_llm_even_on_master_v2():
    """규칙으로 확정한다 — 분해기를 부르지 않는다(LLM 이 search 로 보낸 것이 사고였다)."""

    class Boom:
        def complete(self, *a, **k):  # pragma: no cover - 불리면 실패
            raise AssertionError("planner must not run")

    tasks = intent.plan(QUESTION, Boom(), allow_rule_fallback=False)
    assert [t.kind for t in tasks] == ["ops_fact"]


@pytest.mark.parametrize(
    "text",
    [
        "VIP봇 쓸 수 있는 사람 누구야?",
        "vipbot 권한 부여된 사람 명단 알려줘",
        "VIPBot 보고 DM 받는 사람 누구야?",
        "VIPBot 나도 쓸 수 있어?",
        "VIPBot 어느 워크스페이스에 연결돼 있어?",
    ],
)
def test_ops_fact_variants(text):
    assert intent.classify_by_rule(text).kind == "ops_fact"


@pytest.mark.parametrize(
    "text",
    [
        "법무팀 결재 권한 누구야?",
        "김해외동 기성금 얼마야",
        "로봇 장비 사용 가능한 사람 누구야?",
        "이번주 토목본부 현황 요약해줘",
    ],
)
def test_business_questions_stay_on_archive_path(text):
    assert intent.classify_by_rule(text).kind != "ops_fact"
    assert all(t.kind != "ops_fact" for t in intent.plan(text, None))


class _Router:
    def __init__(self, payload):
        self.payload = payload

    def complete(self, messages, **kw):
        return SimpleNamespace(
            text=self.payload, model="m", stop_reason="end_turn", input_tokens=1, output_tokens=1
        )


def test_llm_planner_ops_fact_needs_a_bot_word():
    """분해기가 ops_fact 를 골라도 봇을 가리키는 말이 없으면 아카이브로 되돌린다."""
    payload = '{"tasks": [{"kind": "ops_fact", "question": "법무팀 결재 권한자 명단", "terms": ["법무팀"]}]}'
    tasks = intent.plan("법무팀 결재 권한자 명단과 위임 규정 정리", _Router(payload))
    assert [t.kind for t in tasks] == ["search"]


def test_llm_planner_search_on_bot_access_clause_goes_to_ops_fact():
    """복합 질문에서 분해기가 운영 사실 조각을 search 로 보내도 코드가 정본으로 돌린다."""
    payload = (
        '{"tasks": [{"kind": "search", "question": "VIPBot DM 가능한 사람은 누구야", "terms": ["VIPBot"]},'
        ' {"kind": "search", "question": "김해외동 기성금 얼마야", "terms": ["김해외동", "기성금"]}]}'
    )
    tasks = intent.plan(
        "VIPBot DM 가능한 사람은 누구야? 그리고 김해외동 기성금 얼마야?", _Router(payload)
    )
    assert [t.kind for t in tasks] == ["ops_fact", "search"]


# --- 2. 세 가지 의미 · 모호하면 되묻기 ---------------------------------------------


@pytest.mark.parametrize(
    "text,meaning",
    [
        (QUESTION, ops_facts.USABLE_NOW),
        ("VIPBot 지금 쓸 수 있는 사람 누구야?", ops_facts.USABLE_NOW),
        ("VIPBot 권한이 부여된 사람은?", ops_facts.GRANTED),
        ("VIPBot 보고 DM 수신자 누구야?", ops_facts.REPORT_RECIPIENT),
        ("VIPBot 대상자 명단 줘", ""),
    ],
)
def test_three_meanings_are_distinct(text, meaning):
    query = ops_facts.parse(text, current_bot="tybot")
    assert query is not None and query.bot == "vipbot"
    assert query.meaning == meaning


def test_ambiguous_question_asks_back_with_three_meanings():
    reply = _answer(FakeDB(), "VIPBot 대상자 명단 줘")
    assert reply.strip().splitlines()[-1].startswith(CONFIRM_MARK)
    for title in ops_facts.MEANING_TITLES.values():
        assert title in reply


def test_answer_states_as_of_kst_workspace_and_codes():
    reply = _answer(FakeDB(), admin=True)
    assert "조회 기준 2026-12-17 14:34 KST" in reply
    assert "`tyexec`" in reply
    assert "`allowed`" in reply and "`no_identity`" in reply
    assert ops_facts.DISTINCTION in reply  # 차이를 짧게 밝힌다
    assert reply.strip().splitlines()[-1].startswith("출처: 운영 DB")


# --- 3. decide_for_emp·may_use_bot 과 결과 일치 ------------------------------------


def test_granted_matches_decide_for_emp_for_every_case():
    db = FakeDB()
    people = {p.emp_no: p.code for p in ops_facts.granted(db, bot="vipbot")}
    assert "E4" not in people  # 회수된 줄은 권한 명단 밖
    assert "E6" not in people  # 권한 줄 없음
    for emp_no, code in people.items():
        assert code == bot_access.decide_for_emp(db, bot="vipbot", emp_no=emp_no).code
    assert people == {
        "E1": bot_access.ALLOWED,
        "E2": bot_access.EXPIRED,
        "E3": bot_access.INACTIVE_EMPLOYEE,
        "E5": bot_access.ALLOWED,
    }


def test_usable_now_matches_may_use_bot_per_workspace():
    db = FakeDB()
    rows = ops_facts.usable_now(db, bot="vipbot", workspaces=["tyexec", "tyit"])
    by = {(p.workspace, p.emp_no): p.code for p in rows}
    for ident in db.identities:
        key = (ident["workspace"], ident["emp_no"])
        if key in by:
            expected = bot_access.may_use_bot(
                db, bot="vipbot", workspace=ident["workspace"], slack_user=ident["slack_user"]
            ).code
            assert by[key] == expected
    assert by[("tyexec", "E5")] == bot_access.NO_IDENTITY  # 매핑 없음
    assert by[("tyit", "E5")] == bot_access.ALLOWED
    allowed = {k for k, v in by.items() if v == bot_access.ALLOWED}
    assert allowed == {("tyexec", "E1"), ("tyit", "E1"), ("tyit", "E5")}
    # 권한 없는 사람(E6)은 매핑이 있어도 명단에 들지 않는다
    assert all(emp != "E6" for _ws, emp in by)


def test_usable_now_only_counts_connected_vip_workspaces():
    reply = _answer(FakeDB(), admin=True)  # VIPBot 연결은 tyexec 뿐
    assert "`tyexec` — 사용 가능 1명" in reply
    assert "`tyit`" not in reply


def test_no_sources_is_not_reported_as_usable():
    db = FakeDB()
    db.sources = []
    reply = _answer(db, admin=True)
    assert "사용 가능 0명" in reply  # 인원은 세되
    assert "근거 채널" in reply and "실제 인원은 다를 수 있습니다" in reply


# --- 4. 공개 범위: 관리자 vs 일반 사용자 ---------------------------------------------


def test_admin_in_dm_sees_names():
    reply = _answer(FakeDB(), admin=True, private=True)
    assert "가나다(E1)" in reply
    assert ops_facts.ROSTER_NOTICE not in reply


def test_regular_user_sees_only_counts_and_own_status():
    reply = _answer(FakeDB(), user="UE1", admin=False)
    for name in ("가나다", "라마바", "사아자", "파하가", "E2", "E3", "E5"):
        assert name not in reply
    assert "사용 가능 1명" in reply
    assert "회원님 상태:" in reply and "`allowed`" in reply
    assert ops_facts.ROSTER_NOTICE in reply


def test_admin_in_channel_does_not_get_names():
    reply = _answer(FakeDB(), admin=True, private=False)
    assert "가나다" not in reply and ops_facts.ROSTER_NOTICE in reply


def test_default_admin_check_uses_vipbot_grant():
    """실제 경로도 콘솔 VIPBot 권한으로 판정한다."""
    db = FakeDB()
    assert ops_facts.roster_admin(db, workspace="tyexec", slack_user="UE1") is True
    for user in ("UE2", "UE3", "UE4", "UE6", "UNKNOWN"):
        assert ops_facts.roster_admin(db, workspace="tyexec", slack_user=user) is False
    reply = ops_facts.answer(
        QUESTION,
        connect=db.connect,
        workspace="tyexec",
        slack_user="UE1",
        current_bot="vipbot",
        private_place=True,
        now=NOW,
        workspaces_fn=lambda bot: list(VIP_WS),
    )
    assert "가나다(E1)" in reply


def test_default_roster_stays_private_and_fails_closed():
    db = FakeDB()
    params = dict(
        connect=db.connect, workspace="tyexec", current_bot="vipbot",
        now=NOW, workspaces_fn=lambda bot: list(VIP_WS),
    )
    channel_reply = ops_facts.answer(
        QUESTION, slack_user="UE1", private_place=False, **params
    )
    assert "가나다(E1)" not in channel_reply
    revoked_reply = ops_facts.answer(
        QUESTION, slack_user="UE4", private_place=True, **params
    )
    assert "가나다(E1)" not in revoked_reply
    db.fail_on = "FROM user_identity"
    failed_reply = ops_facts.answer(
        QUESTION, slack_user="UE1", private_place=True, **params
    )
    assert "가나다(E1)" not in failed_reply


def test_own_status_for_user_without_grant():
    reply = _answer(FakeDB(), user="UE6", admin=False)
    assert "회원님 상태: 권한 권한 없음 `no_grant`" in reply


# --- 5. 실패는 0명이 아니다 -----------------------------------------------------------


def _assert_unavailable(reply: str):
    assert "확인하지 못했습니다" in reply
    assert "0명이라는 뜻이 아닙니다" in reply
    assert "사용 가능 0명" not in reply and "유효한 권한 0명" not in reply


def test_db_unavailable_is_not_zero():
    @contextlib.contextmanager
    def none():
        yield None

    reply = ops_facts.answer(
        QUESTION,
        connect=none,
        workspace="tyexec",
        slack_user="UE1",
        current_bot="vipbot",
        private_place=True,
        now=NOW,
        workspaces_fn=lambda bot: list(VIP_WS),
    )
    _assert_unavailable(reply)
    assert "db_unavailable" in reply


def test_query_failure_is_not_zero():
    db = FakeDB()
    db.fail_on = "FROM bot_access a"
    _assert_unavailable(_answer(db, admin=True))


def test_connection_check_failure_is_not_zero():
    def boom(bot):
        raise RuntimeError("repo down")

    reply = _answer(FakeDB(), admin=True, workspaces=boom)
    _assert_unavailable(reply)
    assert "connection_unknown" in reply


def test_granted_list_does_not_depend_on_connection_lookup():
    def boom(bot):
        raise RuntimeError("repo down")

    reply = _answer(FakeDB(), "VIPBot 권한이 부여된 사람은?", admin=True, workspaces=boom)
    assert "유효한 권한 2명 / 회수되지 않은 권한 줄 4명" in reply
    assert "실제 인원은 다를 수 있습니다" not in reply


def test_per_user_check_failure_marks_partial():
    db = FakeDB()
    db.fail_on = "FROM user_identity\n WHERE workspace = %(workspace)s"  # may_use_bot 안 질의
    reply = _answer(db, admin=True)
    assert "`check_failed`" in reply
    assert "실제 인원은 다를 수 있습니다" in reply


def test_logs_carry_only_counts_and_codes(caplog):
    caplog.set_level("INFO", logger="tybot.ops_facts")
    _answer(FakeDB(), admin=True)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "ops_fact topic=bot_access" in text and "result=ok" in text
    for secret in ("가나다", "E1", "UE1"):
        assert secret not in text


# --- 6. 보고 DM 수신자 — 보고 코드를 읽기만 한다 ----------------------------------


def test_report_recipients_reuse_perspective_units(monkeypatch):
    from tybot import org_report as rep
    from tybot import perspective_report as pr

    monkeypatch.setattr(
        pr,
        "load_policy",
        lambda conn: {
            "ceo": {"enabled": True, "kinds": ["daily"]},
            "cfo": {"enabled": False, "kinds": ["daily"]},
        },
    )
    seen = []

    def fake_units(conn, perspective, workspaces):
        seen.append((perspective.key, tuple(workspaces)))
        return [
            pr.Unit(
                perspective,
                "view:ceo",
                ["ABB110"],
                [rep.Recipient("E1", "tyexec", "UE1"), rep.Recipient("E6", "tyexec", "UE6")],
            )
        ]

    monkeypatch.setattr(pr, "units", fake_units)
    reply = _answer(FakeDB(), "VIPBot 보고 DM 수신자 누구야?", admin=True)
    assert seen == [("ceo", ("tyexec",))]  # 켜진 관점만, VIPBot 연결 워크스페이스로
    assert "CEO 관점 — 지정 2명 / 그중 VIPBot 권한 유효 1명" in reply
    assert "나다라(E6) · 권한 없음 `no_grant`" in reply


# --- 7. TYBot·VIPBot 공통 경로 ----------------------------------------------------


class _Engine:
    def __init__(self):
        self.router = None
        self.asked: list[str] = []

    def plan(self, text, **kw):
        return intent.plan(text, None)

    def respond(self, question, ctx, intent_, **kw):  # 아카이브 경로 — 불리면 안 된다
        self.asked.append(question)
        return Answer("아카이브 답", ["[전산팀]공지"], "m", 0.0, 1, "answered")

    def model_info(self):
        return "m"

    def spent_today(self):
        return 0.0


def _bot(tmp_path, *, vip: bool):
    bot = WorkspaceBot.__new__(WorkspaceBot)
    bot.workspace = "tyexec" if vip else "tyit"
    bot.bot_name = "vipbot" if vip else "tybot"
    bot.engine = _Engine()
    bot.qa_log = QALog(tmp_path, write_md=False)
    bot.reply_in_thread = False
    bot._chan_cache = {}
    bot.path_problems = {}
    bot._user_name = lambda client, uid: "사용자"
    bot._bot_users = {}
    bot.store = Mock(docs=lambda: [], broken=lambda: [], root=Path("/tmp/archive"))
    bot._started = datetime.now(UTC)
    bot._last_ingest_at = None
    bot._ingested = 0
    bot.archive_dir = "/tmp/archive"
    bot.exec_users = set()
    bot.cfg = SimpleNamespace(label="L", is_root=False, readable=frozenset(), bot_token="x")
    bot.realtime = not vip
    bot.autojoin = not vip
    bot.operational_owner = not vip
    bot.private_answers = vip
    bot._question_transform = lambda q: q
    if vip:
        bot._request_context_resolver = lambda _c, user: RequestContext(
            workspace="tyexec", user_id=user, evidence_sources=frozenset({("tyexec", "C-EXEC")})
        )
    else:
        bot._request_context_resolver = None
        bot._context = lambda client, uid: RequestContext(workspace="tyit", user_id=uid)
    return bot


@pytest.mark.parametrize("vip", [False, True])
def test_common_pilot_path_answers_from_db_not_archive(tmp_path, monkeypatch, vip):
    db = FakeDB()
    monkeypatch.setattr("tybot.slack.pilot.db_connect", db.connect)
    monkeypatch.setattr("tybot.console.bot_identity.runtime_workspaces", lambda bot: list(VIP_WS))
    bot = _bot(tmp_path, vip=vip)
    client = Mock()
    client.conversations_open.return_value = {"channel": {"id": "D-U"}}
    client.chat_postMessage.return_value = {"ts": "9.0"}
    sent: list[dict] = []
    user = "UE1" if vip else "UT1"
    payload = {"text": QUESTION, "user": user, "channel": "D-U", "ts": "5.0", "channel_type": "im"}
    bot._handle(payload, client, lambda **kw: sent.append(kw) or {"ts": "9.0"}, in_channel=False)
    text = "\n".join(str(m.get("text") or "") for m in sent) + "\n".join(
        str(c.kwargs.get("text") or "") for c in client.chat_postMessage.call_args_list
    )
    assert bot.engine.asked == []  # 아카이브 검색으로 가지 않는다
    assert "지금 VIPBot DM 을 쓸 수 있는 사람" in text
    assert "KST" in text
    assert "명단이 없" not in text
    assert "가나다(E1)" in text  # 콘솔 VIPBot 권한자는 개인 DM에서 명단을 본다


def test_tybot_question_about_tybot_is_not_a_roster():
    reply = _answer(FakeDB(), "TYBot 쓸 수 있는 사람 누구야?", current_bot="tybot")
    assert "bot_access" in reply and "명단이 없습니다" in reply

"""B-107 F — 대화형 지출이 예산 원장 `interactive` 풀에 들어간다.

배치는 스스로 원장에 적지만 질문 답변은 길이 없어서 콘솔 예산 화면의 대화형 풀이
늘 0 이었다. 봇 라우터의 비용 기록 훅이 호출마다 기록기를 부르고, 기록기는 모아서
주기적으로 적는다 — 답변 경로에서 DB 를 열지 않는다.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date
from pathlib import Path

from tybot.budget_ledger import SpendRecorder
from tybot.gateway.cost import CostGuard

ROOT = Path(__file__).resolve().parents[1]
DAY = date(2026, 12, 10)


class _Cur:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=()):
        if self.conn.fail_on and params and params[2] == self.conn.fail_on:
            raise RuntimeError("db down")
        self.conn.log.append((" ".join(sql.split()), params))


class _Conn:
    def __init__(self, fail_on=""):
        self.log, self.fail_on = [], fail_on

    def cursor(self):
        return _Cur(self)


def _connect(conn):
    @contextmanager
    def connect():
        yield conn

    return connect


def test_calls_are_summed_per_workspace_and_written_once_per_flush():
    conn = _Conn()
    rec = SpendRecorder(_connect(conn), today=lambda: DAY)
    rec("TYIT", 0.01)
    rec("tyit", 0.02)
    rec("mgmt", 0.5)
    assert conn.log == []  # 답변 경로에서는 DB 를 열지 않는다

    assert rec.flush() == 2
    rows = {p[2]: p for _, p in conn.log}
    assert rows["tyit"][:4] == (DAY, "interactive", "tyit", 2)
    assert abs(rows["tyit"][4] - 0.03) < 1e-9
    assert rows["mgmt"][3] == 1
    assert "calls = model_budget_ledger.calls + EXCLUDED.calls" in conn.log[0][0]
    assert rec.flush() == 0  # 다 적었으면 다음 회차는 빈손


def test_a_failed_slot_is_kept_and_a_written_slot_is_not_written_twice():
    conn = _Conn(fail_on="mgmt")
    rec = SpendRecorder(_connect(conn), today=lambda: DAY)
    rec("tyit", 0.01)
    rec("mgmt", 0.5)
    assert rec.flush() == 1
    conn.fail_on = ""
    conn.log.clear()
    assert rec.flush() == 1
    assert [p[2] for _, p in conn.log] == ["mgmt"]


def test_no_database_keeps_everything_for_later():
    rec = SpendRecorder(_connect(None), today=lambda: DAY)
    rec("tyit", 0.01)
    assert rec.flush() == 0
    conn = _Conn()
    rec._connect = _connect(conn)
    assert rec.flush() == 1


def test_the_cost_guard_reports_every_recorded_call():
    seen = []
    guard = CostGuard(10.0, on_record=lambda ws, usd: seen.append((ws, usd)))
    guard.record(0.2, workspace="TYIT")
    assert seen == [("tyit", 0.2)]


def test_a_broken_hook_does_not_break_cost_tracking():
    def boom(ws, usd):
        raise RuntimeError("ledger down")

    guard = CostGuard(10.0, on_record=boom)
    guard.record(0.2, workspace="tyit")
    assert guard.spent_today == 0.2


def test_only_the_bot_routers_get_the_hook_not_the_batch_router():
    pilot = (ROOT / "src/tybot/slack/pilot.py").read_text(encoding="utf-8")
    assert "on_spend=spend_recorder" in pilot
    batch = (ROOT / "src/tybot/channel_digest_batch.py").read_text(encoding="utf-8")
    assert "on_spend" not in batch  # 배치는 스스로 batch 풀에 적는다 — 두 번 세지 않는다


def test_the_bot_role_may_add_to_the_ledger_but_not_move_rows():
    sql = (ROOT / "deploy/sql/auto_digest_schema.sql").read_text(encoding="utf-8")
    assert "GRANT INSERT ON model_budget_ledger TO tyslackai" in sql
    assert "GRANT UPDATE (calls, cost_usd, updated_at) ON model_budget_ledger TO tyslackai" in sql
    assert "DELETE ON model_budget_ledger TO tyslackai" not in sql

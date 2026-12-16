"""보조 이메일 — 진짜 PostgreSQL 에서. TYBOT_SCHEMA_TEST_DSN 이 있을 때만 돈다.

임시 스키마 하나를 만들고 끝나면 지운다. 운영 DB 에는 붙지 않는다.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from tybot import bot_access, identity
from tybot.console import user_directory as store

ROOT = Path(__file__).resolve().parents[1]
DSN = os.environ.get("TYBOT_SCHEMA_TEST_DSN", "").strip()
pytestmark = pytest.mark.skipif(not DSN, reason="TYBOT_SCHEMA_TEST_DSN 없음: 실DB 미검증")

SEED = """
INSERT INTO org_unit (code, name, kind) VALUES ('EXEC', '경영진', 'hq');
INSERT INTO employee (emp_no, name, email, org_code, position, active) VALUES
  ('E1', '김임원', 'exec1@ty.co.kr', 'EXEC', '전무', true),
  ('E2', '박임원', 'exec2@ty.co.kr', 'EXEC', '상무', true),
  ('E3', '이퇴직', 'gone@ty.co.kr', 'EXEC', '상무', false);
INSERT INTO user_identity (workspace, slack_user, emp_no, verified_by) VALUES
  ('mgmt', 'UE1', 'E1', 'email_match');
"""


@pytest.fixture
def connect():
    sys.path.insert(0, str(ROOT / "scripts"))
    from verify_schema_isolated import operational_db_refusal

    assert not operational_db_refusal(DSN), "격리 DB 가 아니면 돌지 않는다"
    import psycopg
    from psycopg import sql
    from psycopg.rows import dict_row

    name = "alt_email_test_" + uuid4().hex
    conns = []

    def _connect():
        conn = psycopg.connect(DSN, row_factory=dict_row)
        conn.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(name)))
        conns.append(conn)
        return conn

    with psycopg.connect(DSN, autocommit=True) as owner:
        owner.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
        try:
            with _connect() as conn:
                for f in ("index_schema.sql", "console_schema.sql", "bot_access_schema.sql",
                          "console_account_sync_schema.sql", "console_password_schema.sql",
                          "employee_alt_email_schema.sql", "employee_alt_email_schema.sql"):
                    conn.execute((ROOT / "deploy/sql" / f).read_text(encoding="utf-8"))
                conn.execute(SEED)
            yield _connect
        finally:
            for conn in conns:
                conn.close()
            owner.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))


class Slack:
    def __init__(self, email):
        self.email = email

    def users_info(self, **kw):
        return {"user": {"profile": {"email": self.email}}}


def _ensure(connect, ws, user, email):
    with connect() as conn:
        return identity.ensure(conn, Slack(email), workspace=ws, slack_user=user)


def _add(connect, emp_no="E1", email="WKim@Gmail.com", reason="tec 개인 메일 가입"):
    return store.add_alt_email(emp_no=emp_no, email=email, reason=reason,
                               actor="Admin@ty.co.kr", connect=connect)


def test_alt_email_links_gmail_account_and_vip_grant_then_works(connect):
    assert _ensure(connect, "tec", "U9", "wkim@gmail.com") is None     # 등록 전: no_identity
    row = _add(connect)
    assert row["hint"] == "wk***@gmail.com" and row["state"] == "active"
    store.grant(store.GrantRequest(bot="vipbot", emp_no="E1", reason="임원",
                                   actor="admin@ty.co.kr"), connect=connect)
    assert _ensure(connect, "tec", "U9", " wkim@gmail.com") == "E1"
    with connect() as conn:
        assert bot_access.may_use_bot(conn, bot="vipbot", workspace="tec",
                                      slack_user="U9").allowed
        stored = conn.execute("SELECT * FROM employee_alt_email").fetchall()
        via = conn.execute("SELECT verified_by FROM user_identity WHERE slack_user='U9'"
                           ).fetchone()["verified_by"]
    assert via == "alt_email"
    assert "gmail" not in repr([{k: v for k, v in r.items() if k != "email_hint"}
                                for r in stored]).lower()


def test_people_list_shows_hint(connect):
    _add(connect)
    people = {p["empNo"]: p for p in store.list_people(view="all", connect=connect)["people"]}
    assert [a["hint"] for a in people["E1"]["altEmails"]] == ["wk***@gmail.com"]
    assert people["E2"]["altEmails"] == []


@pytest.mark.parametrize("emp_no,email,code", [
    ("E2", "exec1@ty.co.kr", "alt_email_is_company"),
    ("E3", "x@gmail.com", "employee_inactive"),
    ("NOPE", "x@gmail.com", "employee_not_found"),
])
def test_refusals(connect, emp_no, email, code):
    with pytest.raises(store.UserDirectoryError, match=code):
        _add(connect, emp_no=emp_no, email=email)


def test_one_address_one_person_and_limit(connect):
    _add(connect)
    with pytest.raises(store.UserDirectoryError, match="alt_email_taken"):
        _add(connect, emp_no="E2", email="wkim@gmail.com")
    _add(connect, email="b@gmail.com")
    _add(connect, email="c@gmail.com")
    with pytest.raises(store.UserDirectoryError, match="alt_email_limit"):
        _add(connect, email="d@gmail.com")


def test_remove_unlinks_alt_mappings_only_and_keeps_history(connect):
    row = _add(connect)
    assert _ensure(connect, "tec", "U9", "wkim@gmail.com") == "E1"
    removed = store.remove_alt_email(row["id"], reason="퇴사 계정 정리", actor="a@ty.co.kr",
                                     connect=connect)
    assert removed["state"] == "removed" and removed["unlinked"] == ["tec"]
    with connect() as conn:
        left = conn.execute("SELECT workspace FROM user_identity WHERE emp_no='E1'").fetchall()
    assert [r["workspace"] for r in left] == ["mgmt"]          # 회사 메일 매핑은 그대로
    assert _ensure(connect, "tec", "U9", "wkim@gmail.com") is None
    with pytest.raises(store.UserDirectoryError, match="alt_email_removed"):
        store.remove_alt_email(row["id"], reason="r", actor="a", connect=connect)
    history = store.list_alt_emails(emp_no="E1", connect=connect)
    assert history["altEmails"] == [] and len(history["history"]) == 1
    _add(connect)                                              # 해제 뒤 다시 등록할 수 있다


def test_manual_mapping_is_not_overwritten_by_alt_email(connect):
    with connect() as conn:
        conn.execute("INSERT INTO user_identity (workspace, slack_user, emp_no, verified_by)"
                     " VALUES ('tec', 'U9', 'E2', 'manual')")
    _add(connect)
    assert _ensure(connect, "tec", "U9", "wkim@gmail.com") == "E2"

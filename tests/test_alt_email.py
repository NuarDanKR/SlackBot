"""보조 이메일 — 개인 메일로 가입한 Slack 계정을 사번에 잇는다 (2026-12-16).

DB 없이 도는 것만 여기. 실 PostgreSQL 검증은 `test_alt_email_db.py`.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from tybot.console import user_directory as store

ROOT = Path(__file__).resolve().parents[1]


def _never():
    raise AssertionError("DB 에 가면 안 된다")


@pytest.mark.parametrize("email", ["", "no-at-sign", "a@b", "a b@c.com", "@gmail.com"])
def test_bad_address_is_refused_before_db(email):
    with pytest.raises(store.UserDirectoryError, match="alt_email_invalid"):
        store.add_alt_email(emp_no="E1", email=email, reason="r", actor="a@x", connect=_never)


def test_blank_reason_and_bad_id_are_refused_before_db():
    with pytest.raises(store.UserDirectoryError, match="invalid_request"):
        store.add_alt_email(emp_no="E1", email="a@gmail.com", reason=" ", actor="a@x",
                            connect=_never)
    with pytest.raises(store.UserDirectoryError, match="invalid_request"):
        store.remove_alt_email(0, reason="r", actor="a@x", connect=_never)


def test_new_codes_have_status():
    for code in ("alt_email_invalid", "alt_email_is_company", "alt_email_taken",
                 "alt_email_limit", "alt_email_not_found", "alt_email_removed",
                 "identity_in_use"):
        assert code in store.CODES


def test_schema_stores_no_plaintext_and_is_applied_after_employee():
    sql = (ROOT / "deploy/sql/employee_alt_email_schema.sql").read_text(encoding="utf-8")
    table = sql.split("CREATE TABLE IF NOT EXISTS employee_alt_email", 1)[1].split(");", 1)[0]
    assert "email_hash" in table and "email_hint" in table
    assert "\n    email " not in table and "email text" not in table
    assert "employee_alt_email_one_open" in sql and "WHERE removed_at IS NULL" in sql
    assert "'alt_email'" in sql
    files = (ROOT / "deploy/apply-schema.sh").read_text(encoding="utf-8")
    assert files.index("index_schema.sql") < files.index("employee_alt_email_schema.sql")
    index = (ROOT / "deploy/sql/index_schema.sql").read_text(encoding="utf-8")
    assert "'alt_email'" in index


def _endpoints(audit):
    from fastapi import HTTPException

    from tybot.console import app as console_app
    from tybot.console import user_access_routes as routes

    def no_csrf(request):
        if request is None:
            raise HTTPException(status_code=403, detail="csrf")

    router = routes.build_router(current_user=console_app.current_user,
                                 require_admin=console_app._require_admin,
                                 check_write_request=no_csrf, audit_event=audit)
    return {(next(iter(r.methods)), r.path): r.endpoint for r in router.routes}


def _user(role):
    from tybot.console.auth import ConsoleUser

    return ConsoleUser(email="who@ty.co.kr", name="", role=role, all_workspaces=role == "admin")


def test_routes_are_registered():
    from tybot.console.app import user_access_router

    paths = {(m, r.path) for r in user_access_router.routes for m in r.methods}
    assert paths >= {("GET", "/api/people/{emp_no}/alt-emails"),
                     ("POST", "/api/people/{emp_no}/alt-emails"),
                     ("POST", "/api/alt-emails/{alt_id}/remove")}


@pytest.mark.parametrize("role", ["guest", "developer"])
def test_non_admin_is_refused(role):
    from fastapi import HTTPException

    from tybot.console.user_access_routes import AltEmailBody, RevokeBody

    ep = _endpoints(lambda **kw: None)
    calls = [
        lambda: ep[("GET", "/api/people/{emp_no}/alt-emails")]("E1", user=_user(role)),
        lambda: ep[("POST", "/api/people/{emp_no}/alt-emails")](
            "E1", AltEmailBody(email="a@gmail.com", reason="r"), object(), user=_user(role)),
        lambda: ep[("POST", "/api/alt-emails/{alt_id}/remove")](
            1, RevokeBody(reason="r"), object(), user=_user(role)),
    ]
    for call in calls:
        with pytest.raises(HTTPException) as info:
            call()
        assert info.value.status_code == 403


def test_add_is_audited_without_plaintext_and_errors_map(monkeypatch):
    from fastapi import HTTPException

    from tybot.console.user_access_routes import AltEmailBody, RevokeBody

    audits = []
    ep = _endpoints(lambda **kw: audits.append(kw))
    row = {"id": 7, "empNo": "E1", "hint": "wk***@gmail.com"}
    monkeypatch.setattr(store, "add_alt_email", lambda **kw: row)
    assert ep[("POST", "/api/people/{emp_no}/alt-emails")](
        "E1", AltEmailBody(email="wkim@gmail.com", reason="tec 가입 메일"), object(),
        user=_user("admin")) is row
    assert audits[0]["action"] == "alt-email-add"
    assert "wkim@gmail.com" not in repr(audits[0])

    def refuse(*a, **kw):
        raise store.UserDirectoryError("identity_in_use")

    monkeypatch.setattr(store, "remove_alt_email", refuse)
    with pytest.raises(HTTPException) as info:
        ep[("POST", "/api/alt-emails/{alt_id}/remove")](
            7, RevokeBody(reason="r"), object(), user=_user("admin"))
    assert info.value.status_code == 409 and info.value.detail == "identity_in_use"
    assert len(audits) == 1

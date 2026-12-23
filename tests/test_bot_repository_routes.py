"""B-114 개발자 제출·타인 접근·관리자 검토 경계."""
from contextlib import nullcontext

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tybot.console import bot_repository_routes as routes
from tybot.console.auth import ConsoleUser


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    identity = {"user": ConsoleUser("owner@example.test", "가짜 개발자", "developer")}
    app.include_router(routes.build_router(
        current_user=lambda: identity["user"],
        check_write_request=lambda request: None,
        audit_event=lambda **kwargs: None,
    ))
    return TestClient(app), identity


def test_developer_downloads_shared_template_guest_is_denied(client):
    api, identity = client
    response = api.get("/api/bot-profiles/template.zip")
    assert response.status_code == 200
    assert response.content.startswith(b"PK")
    identity["user"] = ConsoleUser("guest@example.test", "가짜 게스트", "guest")
    assert api.get("/api/bot-profiles/template.zip").status_code == 403


def test_owner_check_refuses_other_developer(monkeypatch):
    class Database:
        def execute(self, *args):
            return self

        def fetchone(self):
            return {"owner_email": "other@example.test", "bot_key": "example-bot"}

    monkeypatch.setattr(routes.store, "_Conn", lambda _: nullcontext(Database()))
    with pytest.raises(Exception) as exc:
        routes.owned("example-bot", ConsoleUser("owner@example.test", "", "developer"))
    assert exc.value.status_code == 403


def test_invalid_tag_never_fetches_remote(client, monkeypatch):
    api, _identity = client
    monkeypatch.setattr(routes, "owned", lambda *args: {"repository_url": "unused"})
    monkeypatch.setattr(routes, "clone_tag", lambda *args, **kwargs: pytest.fail("fetch called"))
    response = api.post("/api/bot-repositories/example-bot/submit", json={
        "tag": "main", "expectedRevision": 0, "reason": "가짜 시험",
    })
    assert response.status_code == 422


def test_connection_normalizes_the_git_clone_url(client, monkeypatch):
    api, _identity = client

    class Database:
        saved = None

        def transaction(self):
            return nullcontext()

        def execute(self, sql, params):
            if sql.startswith("INSERT"):
                self.saved = params
            return self

        def fetchone(self):
            return None

    db = Database()
    monkeypatch.setattr(routes.store, "_Conn", lambda _: nullcontext(db))
    response = api.post("/api/bot-repositories", json={
        "key": "fake-bot", "repositoryUrl": "https://github.com/example/test-bot.git/",
        "reason": "가짜 시험",
    })
    assert response.status_code == 200, response.text
    assert db.saved[2] == "https://github.com/example/test-bot"


def test_submission_only_saves_pending_revision(client, monkeypatch):
    api, _identity = client
    monkeypatch.setattr(routes, "owned", lambda *args: {
        "repository_url": "https://github.com/example/test-bot", "repository_private": False,
    })
    monkeypatch.setattr(routes, "clone_tag", lambda *args, **kwargs: "a" * 40)
    raw = {"source": {"tag": "v0.1.0", "commit": "a" * 40}}
    monkeypatch.setattr(routes.repository, "inspect", lambda *args, **kwargs: raw)
    calls = []

    def save(body, **kwargs):
        calls.append(kwargs)
        return 1

    monkeypatch.setattr(routes.store, "save_draft", save)
    monkeypatch.setattr(routes.store, "set_active", lambda *args, **kwargs: pytest.fail("activated"))
    response = api.post("/api/bot-repositories/example-bot/submit", json={
        "tag": "v0.1.0", "expectedRevision": 0, "reason": "가짜 시험",
    })
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "awaiting_admin"
    assert calls[0]["repository_import"] is True


class _Tx:
    def transaction(self):
        return nullcontext()


def test_business_submission_saves_revision_and_build_in_one_transaction(client, monkeypatch):
    api, _identity = client
    monkeypatch.setattr(routes, "owned", lambda *args: {
        "repository_url": "https://github.com/example/test-bot", "repository_private": False,
    })
    monkeypatch.setattr(routes, "clone_tag", lambda *args, **kwargs: "a" * 40)
    raw = {"source": {"tag": "v0.1.0", "commit": "a" * 40}, "business": {"sha256": "b" * 64}}
    monkeypatch.setattr(routes.repository, "inspect", lambda *args, **kwargs: raw)
    monkeypatch.setattr(routes.repository, "snapshot", lambda root: b"packed")
    conn = _Tx()
    monkeypatch.setattr(routes.store, "_Conn", lambda _: nullcontext(conn))
    seen = {}

    def save(body, **kwargs):
        seen["save"] = kwargs["conn"]
        return 4

    def queue(c, **kwargs):
        seen["queue"] = (c, kwargs["revision"], kwargs["snapshot"], kwargs["actor"])

    monkeypatch.setattr(routes.store, "save_draft", save)
    monkeypatch.setattr(routes.business_store, "queue_build", queue)
    response = api.post("/api/bot-repositories/example-bot/submit", json={
        "tag": "v0.1.0", "expectedRevision": 3, "reason": "가짜 시험",
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["state"] == "build_queued" and "business-files" in body["checks"]
    assert seen["save"] is conn and seen["queue"] == (conn, 4, b"packed", "owner@example.test")


def test_developer_cannot_disable_or_enable_business_code(client, monkeypatch):
    api, _identity = client
    monkeypatch.setattr(routes.business_store, "set_enabled",
                        lambda *args, **kwargs: pytest.fail("developer switched"))
    for action in ("disable", "enable"):
        response = api.post(f"/api/bot-repositories/example-bot/business/{action}",
                            json={"reason": "가짜 시험"})
        assert response.status_code == 403


def test_admin_disable_is_audited(monkeypatch):
    events = []
    app = FastAPI()
    app.include_router(routes.build_router(
        current_user=lambda: ConsoleUser("admin@example.test", "가짜 관리자", "admin"),
        check_write_request=lambda request: None,
        audit_event=lambda **kwargs: events.append(kwargs),
    ))
    monkeypatch.setattr(routes, "owned", lambda *args: {"bot_key": "example-bot"})
    calls = []
    monkeypatch.setattr(routes.business_store, "set_enabled",
                        lambda key, **kwargs: calls.append((key, kwargs)) or
                        {"enabled": kwargs["enabled"], "state": "disabled"})
    response = TestClient(app).post("/api/bot-repositories/example-bot/business/disable",
                                    json={"reason": "가짜 장애 대응"})
    assert response.status_code == 200, response.text
    scope = calls[0][1].pop("scope")
    assert calls == [("example-bot", {"enabled": False, "actor": "admin@example.test"})]
    assert callable(scope)
    assert events[0]["action"] == "bot_business_disable"


def test_contract_shown_in_the_console_comes_from_server_constants():
    from tybot import bot_profile, business_runner

    shown = routes.contract()
    assert shown["requestSchema"] == business_runner.REQUEST_SCHEMA
    assert shown["resultSchema"] == business_runner.RESULT_SCHEMA
    assert shown["handler"] == bot_profile.BUSINESS_HANDLER
    assert shown["network"] == "none"
    assert shown["maxResultBytes"] == bot_profile.BUSINESS_RESULT_MAX


def _admin_app(events, *, workspaces=frozenset({"ws"}), all_workspaces=False):
    app = FastAPI()
    app.include_router(routes.build_router(
        current_user=lambda: ConsoleUser("admin@example.test", "가짜 관리자", "admin",
                                         workspaces=workspaces, all_workspaces=all_workspaces),
        check_write_request=lambda request: None,
        audit_event=lambda **kwargs: events.append(kwargs),
    ))
    return TestClient(app)


def test_admin_connects_approved_code_to_tybot_without_a_slack_app(monkeypatch):
    events, saved = [], []
    monkeypatch.setattr(routes, "owned", lambda *args: {"bot_key": "example-bot"})
    monkeypatch.setattr(routes.business_store, "bind_tybot", lambda key, **kw: saved.append(
        (key, kw)) or {"workspaces": kw["workspaces"]})
    response = _admin_app(events).post("/api/bot-repositories/example-bot/business/tybot",
                                       json={"workspaces": ["ws"], "reason": "가짜 연결"})
    assert response.status_code == 200, response.text
    scope = saved[0][1].pop("scope")
    assert saved == [("example-bot", {"workspaces": ["ws"], "actor": "admin@example.test"})]
    assert scope("ws") and not scope("other")
    assert events[0]["action"] == "bot_business_bind_tybot"


def test_binding_is_limited_to_workspaces_the_admin_manages(monkeypatch):
    monkeypatch.setattr(routes, "owned", lambda *args: {"bot_key": "example-bot"})
    monkeypatch.setattr(routes.business_store, "bind_tybot",
                        lambda *args, **kwargs: pytest.fail("bound"))
    response = _admin_app([]).post("/api/bot-repositories/example-bot/business/tybot",
                                   json={"workspaces": ["other"], "reason": "가짜"})
    assert response.status_code == 403


def test_unapproved_code_cannot_be_connected(monkeypatch):
    from tybot.bot_profile import BotProfileError

    monkeypatch.setattr(routes, "owned", lambda *args: {"bot_key": "example-bot"})

    def refuse(*args, **kwargs):
        raise BotProfileError("business-approval-required")

    monkeypatch.setattr(routes.business_store, "bind_tybot", refuse)
    response = _admin_app([]).post("/api/bot-repositories/example-bot/business/tybot",
                                   json={"workspaces": ["ws"], "reason": "가짜"})
    assert response.status_code == 422
    assert response.json()["detail"] == "business-approval-required"


def test_developer_cannot_connect_code_to_tybot(client, monkeypatch):
    api, _identity = client
    monkeypatch.setattr(routes.business_store, "bind_tybot",
                        lambda *args, **kwargs: pytest.fail("bound"))
    response = api.post("/api/bot-repositories/example-bot/business/tybot",
                        json={"workspaces": ["ws"], "reason": "가짜"})
    assert response.status_code == 403


class _BindingDb:
    """연결 표 하나만 흉내 내는 가짜 DB. 저장소 함수(잠금·검사·변경)를 실제로 돌린다."""

    def __init__(self, workspaces, *, enabled=True):
        self.binding = None if workspaces is None else {
            "workspaces": list(workspaces), "enabled": enabled}
        self.runtime = {"enabled": True}
        self.sql = []
        self._row = None

    def transaction(self):
        return nullcontext()

    def execute(self, sql, params=()):
        self.sql.append(sql)
        self._row = None
        if "bot_business_binding" in sql and sql.lstrip().startswith("SELECT workspaces"):
            self._row = dict(self.binding) if self.binding else None
        elif "bot_profile_rollout" in sql:
            self._row = {"body": {}}
        elif sql.startswith("INSERT INTO bot_business_binding"):
            self.binding = {"workspaces": list(params[1]), "enabled": True}
            self._row = {"bot_key": params[0], **self.binding}
        elif sql.startswith("UPDATE bot_business_binding"):
            if self.binding:
                self.binding["enabled"] = False
        elif sql.startswith("INSERT INTO bot_business_runtime"):
            self.runtime = {"enabled": params[1]}
            self._row = {"enabled": params[1], "state": params[2]}
        return self

    def fetchone(self):
        return self._row


@pytest.fixture
def binding_db(monkeypatch):
    from types import SimpleNamespace

    from tybot import bot_profile

    def make(workspaces, *, enabled=True):
        db = _BindingDb(workspaces, enabled=enabled)
        monkeypatch.setattr(routes.business_store.profile_store, "_Conn",
                            lambda _conn: nullcontext(db))
        return db

    monkeypatch.setattr(routes, "owned", lambda *args: {"bot_key": "example-bot"})
    monkeypatch.setattr(bot_profile, "validate", lambda body: SimpleNamespace(business=object()))
    return make


def _scoped(events, workspaces, *, all_workspaces=False):
    return _admin_app(events, workspaces=frozenset(workspaces), all_workspaces=all_workspaces)


@pytest.mark.parametrize("path,body", [
    ("business/tybot", {"workspaces": ["ws"], "reason": "가짜"}),
    ("business/tybot/unbind", {"reason": "가짜"}),
    ("business/disable", {"reason": "가짜"}),
    ("business/enable", {"reason": "가짜"}),
])
def test_partial_admin_cannot_change_a_binding_in_another_workspace(binding_db, path, body):
    """IDOR: ws 만 관리하는 사람이 other 에 연결된 봇의 연결·켬끔을 바꾸지 못한다."""
    db = binding_db(["other"])
    db.runtime = {"enabled": path != "business/enable"}
    before = (dict(db.binding), dict(db.runtime))
    events = []
    response = _scoped(events, {"ws"}).post(f"/api/bot-repositories/example-bot/{path}", json=body)
    assert response.status_code == 403, response.text
    assert (db.binding, db.runtime) == before
    assert events == []


@pytest.mark.parametrize("path,body", [
    ("business/tybot", {"workspaces": ["ws"], "reason": "가짜"}),
    ("business/tybot/unbind", {"reason": "가짜"}),
    ("business/disable", {"reason": "가짜"}),
])
def test_partially_overlapping_binding_is_refused(binding_db, path, body):
    db = binding_db(["ws", "other"])
    before = (dict(db.binding), dict(db.runtime))
    response = _scoped([], {"ws"}).post(f"/api/bot-repositories/example-bot/{path}", json=body)
    assert response.status_code == 403, response.text
    assert (db.binding, db.runtime) == before


def test_new_binding_target_outside_scope_is_refused(binding_db):
    db = binding_db(["ws"])
    response = _scoped([], {"ws"}).post("/api/bot-repositories/example-bot/business/tybot",
                                        json={"workspaces": ["ws", "other"], "reason": "가짜"})
    assert response.status_code == 403
    assert db.binding == {"workspaces": ["ws"], "enabled": True}


def test_partial_admin_manages_bindings_in_own_workspace(binding_db):
    db = binding_db(["ws"])
    events = []
    api = _scoped(events, {"ws", "ws2"})
    assert api.post("/api/bot-repositories/example-bot/business/tybot",
                    json={"workspaces": ["ws2"], "reason": "가짜"}).status_code == 200
    assert db.binding == {"workspaces": ["ws2"], "enabled": True}
    assert api.post("/api/bot-repositories/example-bot/business/disable",
                    json={"reason": "가짜"}).status_code == 200
    assert db.runtime == {"enabled": False}
    assert api.post("/api/bot-repositories/example-bot/business/tybot/unbind",
                    json={"reason": "가짜"}).status_code == 200
    assert db.binding["enabled"] is False
    assert [e["action"] for e in events] == [
        "bot_business_bind_tybot", "bot_business_disable", "bot_business_unbind_tybot"]
    # 끊긴 연결은 현재 연결이 아니다 — 다른 관리자가 자기 워크스페이스로 다시 연결할 수 있다.
    assert _scoped([], {"other"}).post("/api/bot-repositories/example-bot/business/tybot",
                                       json={"workspaces": ["other"], "reason": "가짜"}
                                       ).status_code == 200


def test_full_admin_changes_any_binding(binding_db):
    db = binding_db(["a", "b"])
    api = _scoped([], set(), all_workspaces=True)
    for path, body in (("business/tybot", {"workspaces": ["c"], "reason": "가짜"}),
                       ("business/disable", {"reason": "가짜"}),
                       ("business/tybot/unbind", {"reason": "가짜"})):
        assert api.post(f"/api/bot-repositories/example-bot/{path}", json=body).status_code == 200
    assert db.binding == {"workspaces": ["c"], "enabled": False}


def test_scope_check_locks_the_binding_row_in_the_same_transaction(binding_db):
    db = binding_db(["ws"])
    _scoped([], {"ws"}).post("/api/bot-repositories/example-bot/business/tybot/unbind",
                             json={"reason": "가짜"})
    locked = [i for i, s in enumerate(db.sql) if "FOR UPDATE" in s]
    changed = [i for i, s in enumerate(db.sql) if s.startswith("UPDATE bot_business_binding")]
    assert locked and changed and locked[0] < changed[0]
    assert any("pg_advisory_xact_lock" in s for s in db.sql[:locked[0]])

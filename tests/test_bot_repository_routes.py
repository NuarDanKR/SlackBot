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

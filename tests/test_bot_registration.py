"""봇 등록 — **등록은 기록이지 켜는 것이 아니다.**

결정: 2026-12-02 오너 지시. 설계: `docs/design/bot-registration.md`

여기서 막는 것.

1. **등록과 함께 무언가 켜지는 것.** 연결·라우트·런타임은 각자의 검사를 거친다
2. **실행 형태와 연결 가능성이 어긋나는 것.** Master 종속 봇이 Slack 에 직접
   붙을 수 있으면 우리가 권한을 판정할 자리가 사라진다
3. **토큰이 붙은 저장소 주소가 저장되는 것.** DB·감사·화면에 남는다
4. **이미 있는 봇을 덮는 것.** 조용히 넘기면 화면은 「등록됐다」 고 말한다
5. **콘솔에 없는 사람을 담당 개발자로 적는 것.** 배포를 요청할 사람이 없다
6. **guest·CSRF 없이 쓰는 것.** 개발자는 자기 계정·담당 워크스페이스로만 등록한다

가짜 저장소를 쓴다(`fake_bot_repo`).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip("httpx", reason="fastapi TestClient 가 httpx 를 쓴다")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_bot_repo import FakeBotRepo
from fastapi.testclient import TestClient
from test_console_api import env, guest, member, owner  # noqa: F401

from tybot.console import (
    account_store,
    bot_routes,  # noqa: F401  라우터 등록
)
from tybot.console import app as console_app
from tybot.console import bot_admin as admin

DEV = "dev.one@example.com"
LOGIN_DEV = "sh.kim@taeyoung.com"
REPO_URL = "https://github.com/example-org/tybot-legal-bot"


@pytest.fixture
def repo() -> FakeBotRepo:
    store = FakeBotRepo()
    store.given_bot("master", category="orchestrator", slack_connectable=True,
                    internally_invokable=False, display_name="TYBot Master")
    store.given_bot("hermes", category="specialist", slack_connectable=True,
                    internally_invokable=True, display_name="Hermes")
    return store


@pytest.fixture
def actor() -> admin.Actor:
    return admin.Actor("admin@example.com", "법무팀 전문 봇 개발 시작")


def _request(**over) -> admin.Registration:
    values = {
        "key": "legal", "display_name": "법무 봇", "runtime_kind": "master_dependent",
        "developer_email": DEV, "repository_url": REPO_URL, "repository_private": False,
        "target_workspaces": ("mgmt",), "owner_team": "법무팀", "description": "",
    }
    values.update(over)
    return admin.Registration(**values)


def _register(repo, actor, **over) -> dict:
    return admin.register_bot(
        _request(**over), actor=actor, known_developers={DEV}, repo=repo,
    )


# --- 등록 ---------------------------------------------------------------------

def test_a_registered_bot_appears_with_its_registration(repo, actor):
    detail = _register(repo, actor)

    assert detail["key"] == "legal"
    assert detail["category"] == "specialist"
    assert detail["registration"]["developerEmail"] == DEV
    assert detail["registration"]["repositoryUrl"] == REPO_URL
    assert detail["registration"]["targetWorkspaces"] == ["mgmt"]


def test_registering_turns_nothing_on(repo, actor):
    """**이 시험이 이 기능의 경계다.** 등록만으로 연결·라우트·런타임이 생기지 않는다."""
    _register(repo, actor, runtime_kind="master_dependent")

    detail = admin.bot_detail("legal", repo)
    assert detail["bindings"] == []
    assert detail["runtime"] is None
    assert repo.connections() == []
    assert repo.routes() == []


def test_initial_bots_have_no_registration(repo):
    """master·hermes 처럼 SQL 로 심은 봇은 등록 행이 없다. 없는 값을 지어내지 않는다."""
    rows = {row["key"]: row for row in admin.bots(repo)["bots"]}
    assert rows["master"]["registration"] is None


def test_a_master_dependent_bot_connects_only_through_master(repo, actor):
    """Master 종속 봇은 Slack 에 직접 붙지 않는다 — 권한 판정 자리를 지킨다."""
    detail = _register(repo, actor, runtime_kind="master_dependent")

    assert (detail["slackConnectable"], detail["internallyInvokable"]) == (False, True)


def test_an_independent_runtime_can_no_longer_be_registered(repo, actor):
    """B-105: 봇별 독립 런타임은 새로 만들지 않는다. 등록 단계에서 막고 아무것도 남기지 않는다."""
    with pytest.raises(admin.BotAdminRefused, match="독립 실행 봇은 더 이상 등록하지 않습니다"):
        _register(repo, actor, runtime_kind="independent")

    assert all(row["key"] != "legal" for row in admin.bots(repo)["bots"])


def test_a_master_dependent_bot_cannot_get_slack_tokens(repo, actor):
    _register(repo, actor, runtime_kind="master_dependent")

    with pytest.raises(admin.BotAdminRefused, match="Slack 에 직접 붙지 않습니다"):
        admin.save_slack_connection(
            "mgmt", "legal", actor=actor,
            bot_token="xoxb-" + "1" * 30, app_token="xapp-" + "2" * 30, repo=repo,
        )


def test_registration_is_audited_without_secrets(repo, actor):
    _register(repo, actor, repository_private=True)

    entry = repo.audit_rows[-1]
    assert entry["subject"] == "bot_registration"
    assert entry["reason"] == actor.reason
    assert "(private)" in entry["new_value"]


# --- 거절 ---------------------------------------------------------------------

def test_an_existing_key_is_not_overwritten(repo, actor):
    with pytest.raises(admin.BotAdminRefused, match="이미 있는 봇 키"):
        _register(repo, actor, key="hermes")

    assert [row["key"] for row in repo.catalog()].count("hermes") == 1
    assert repo.registrations() == []


@pytest.mark.parametrize("url", [
    "https://x-access-token:SECRETVALUE@github.com/example-org/bot",
    "https://github.com/example-org/bot?token=SECRETVALUE",
    "http://github.com/example-org/bot",
    "https://gitlab.com/example-org/bot",
    "git@github.com:example-org/bot.git",
])
def test_repository_urls_with_credentials_or_other_hosts_are_refused(repo, actor, url):
    """거절 문구에도 입력값을 다시 싣지 않는다 — 토큰이 화면·로그로 돌아간다."""
    with pytest.raises(admin.BotAdminRefused) as caught:
        _register(repo, actor, repository_url=url)

    assert "SECRETVALUE" not in str(caught.value)
    assert repo.registrations() == []


def test_a_git_suffix_is_normalized(repo, actor):
    detail = _register(repo, actor, repository_url=REPO_URL + ".git")

    assert detail["registration"]["repositoryUrl"] == REPO_URL


def test_the_developer_must_be_an_active_console_user(repo, actor):
    with pytest.raises(admin.BotAdminRefused, match="활성 콘솔 사용자"):
        _register(repo, actor, developer_email="stranger@example.com")


@pytest.mark.parametrize("key", ["-bot", "1bot", "a", "bot_name", "x" * 33, "법무"])
def test_bad_keys_are_refused(repo, actor, key):
    with pytest.raises(admin.BotAdminRefused, match="봇 키"):
        _register(repo, actor, key=key)


def test_keys_are_lowercased(repo, actor):
    assert _register(repo, actor, key=" Legal ")["key"] == "legal"


def test_unknown_workspaces_are_refused(repo, actor):
    with pytest.raises(admin.BotAdminRefused, match="없는 워크스페이스"):
        _register(repo, actor, target_workspaces=("mgmt", "nowhere"))


def test_at_least_one_workspace_is_required(repo, actor):
    with pytest.raises(admin.BotAdminRefused, match="워크스페이스를 하나 이상"):
        _register(repo, actor, target_workspaces=())


def test_unknown_runtime_kind_is_refused(repo, actor):
    with pytest.raises(admin.BotAdminRefused, match="실행 형태"):
        _register(repo, actor, runtime_kind="docker")


# --- HTTP 계약 ------------------------------------------------------------------

CSRF = {"X-TYBot-CSRF": "1", "Origin": "http://testserver"}
BODY = {
    "key": "legal", "displayName": "법무 봇", "runtimeKind": "master_dependent",
    "developerEmail": DEV, "repositoryUrl": REPO_URL, "repositoryPrivate": False,
    "targetWorkspaces": ["mgmt"], "ownerTeam": "법무팀", "reason": "법무 봇 개발 시작",
}


@pytest.fixture
def client(request):
    request.getfixturevalue("env")
    return TestClient(console_app.app)


@pytest.fixture
def api_repo(monkeypatch, repo) -> FakeBotRepo:
    monkeypatch.setattr(admin, "default_repo", lambda: repo)
    monkeypatch.setattr(account_store, "list_users", lambda: [
        {"email": DEV, "name": "개발자", "role": "developer", "active": True},
        {"email": LOGIN_DEV, "name": "김개발", "role": "developer", "active": True},
        {"email": "gone@example.com", "name": "퇴사자", "role": "developer", "active": False},
    ])
    repo.workspace_rows.add("fin")
    return repo


def test_guest_cannot_register(client, api_repo):
    response = client.post("/api/bots", json=BODY, headers={**guest(client), **CSRF})
    assert response.status_code == 403
    assert api_repo.registrations() == []


def test_developer_registers_self_inside_own_workspace(client, api_repo):
    body = {**BODY, "developerEmail": LOGIN_DEV, "targetWorkspaces": ["fin"]}
    response = client.post("/api/bots", json=body, headers={**member(client), **CSRF})

    assert response.status_code == 200, response.text
    assert response.json()["registration"]["developerEmail"] == LOGIN_DEV


def test_developer_cannot_assign_another_person_or_workspace(client, api_repo):
    other = client.post("/api/bots", json=BODY, headers={**member(client), **CSRF})
    assert other.status_code == 403
    outside = client.post(
        "/api/bots",
        json={**BODY, "key": "tax", "developerEmail": LOGIN_DEV,
              "targetWorkspaces": ["mgmt"]},
        headers={**member(client), **CSRF},
    )
    assert outside.status_code == 403


def test_registering_needs_csrf(client, api_repo):
    response = client.post("/api/bots", json=BODY, headers=owner(client))

    assert response.status_code == 403
    assert api_repo.registrations() == []


def test_admin_registers_a_bot(client, api_repo):
    response = client.post("/api/bots", json=BODY, headers={**owner(client), **CSRF})

    assert response.status_code == 200, response.text
    assert response.json()["registration"]["developerEmail"] == DEV
    listed = client.get("/api/bots", headers=owner(client)).json()["bots"]
    assert "legal" in [row["key"] for row in listed]


def test_a_duplicate_key_is_a_conflict(client, api_repo):
    response = client.post(
        "/api/bots", json={**BODY, "key": "hermes"}, headers={**owner(client), **CSRF},
    )

    assert response.status_code == 409


def test_an_inactive_developer_is_refused(client, api_repo):
    response = client.post(
        "/api/bots", json={**BODY, "developerEmail": "gone@example.com"},
        headers={**owner(client), **CSRF},
    )

    assert response.status_code == 422


def test_developer_list_is_self_only_and_admin_sees_active_users(client, api_repo):
    mine = client.get("/api/bot-developers", headers=member(client)).json()["developers"]
    assert [row["email"] for row in mine] == [LOGIN_DEV]

    rows = client.get("/api/bot-developers", headers=owner(client)).json()["developers"]
    assert [row["email"] for row in rows] == [DEV, LOGIN_DEV]
    assert set(rows[0]) == {"email", "name", "role"}


def test_registration_workspace_list_is_scoped_for_developer(client, api_repo, monkeypatch):
    from tybot.console import workspace_store

    monkeypatch.setattr(workspace_store, "list_workspaces", lambda: [
        {"key": "fin", "label": "재무"},
        {"key": "mgmt", "label": "경영"},
    ])

    mine = client.get("/api/bot-registration-workspaces", headers=member(client))
    assert mine.status_code == 200
    assert mine.json() == {"workspaces": [{"key": "fin", "label": "재무"}]}
    all_rows = client.get("/api/bot-registration-workspaces", headers=owner(client))
    assert [row["key"] for row in all_rows.json()["workspaces"]] == ["fin", "mgmt"]
    assert client.get("/api/bot-registration-workspaces", headers=guest(client)).status_code == 403

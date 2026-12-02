"""봇 버전 제출 · 비공개 저장소 읽기 열쇠 — 봇 등록 2단계.

결정: 2026-12-02 오너 지시. 설계: `docs/design/bot-registration.md` §2단계

여기서 막는 것.

1. **남의 봇에 버전을 넣는 것.** 관리자 또는 그 봇의 담당 개발자만
2. **제출 때 저장소 주소를 바꾸는 것.** 등록한 주소만 쓴다
3. **움직이는 ref·같은 태그 재제출.** 승인한 것과 빌드하는 것이 갈린다
4. **비공개 저장소를 열쇠 없이 제출하는 것.** 빌드가 조용히 실패한다
5. **개인 키가 나가는 것.** 공개 키와 지문만
6. **제출이 무언가를 실행하는 것.** `specialist_source` 한 행뿐이다
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip("httpx", reason="fastapi TestClient 가 httpx 를 쓴다")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi.testclient import TestClient
from test_console_api import env, guest, member, owner  # noqa: F401

from tybot.console import app as console_app
from tybot.console import (
    bot_admin,
    bot_routes,  # noqa: F401  라우터 등록
    bot_versions,
)

DEV = "sh.kim@taeyoung.com"  # test_console_api 의 developer 계정
CSRF = {"X-TYBot-CSRF": "1", "Origin": "http://testserver"}


class FakeVersionRepo:
    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}
        self.keys: dict[str, dict] = {}
        self.audit_rows: list[dict] = []

    def given(self, key: str, *, private: bool = False, developer: str = DEV) -> None:
        self.rows[key] = {
            "bot_key": key, "display_name": key.title(), "runtime_kind": "independent",
            "developer_email": developer,
            "repository_url": f"https://github.com/example-org/{key}",
            "repository_private": private, "target_workspaces": ["mgmt"],
        }

    def registration(self, bot_key):
        return self.rows.get(bot_key)

    def registrations_for(self, developer_email):
        return [r for r in self.rows.values() if r["developer_email"] == developer_email]

    def deploy_key(self, bot_key):
        row = self.keys.get(bot_key)
        return {k: v for k, v in row.items() if k != "private_ciphertext"} if row else None

    def save_deploy_key(self, row):
        self.keys[row["bot_key"]] = {**row, "created_at": None}

    def add_audit(self, row):
        self.audit_rows.append(row)

    def master_link(self, bot_key):
        return getattr(self, "links", {}).get(bot_key, {"enabled": False, "workspaces": []})

    def save_master_link(self, row, workspaces):
        self.links = getattr(self, "links", {})
        self.saved_link = (row, list(workspaces))
        self.links[row["key"]] = {"enabled": row["state"] == "enabled", "workspaces": list(workspaces)}


class FakeStore:
    def __init__(self) -> None:
        self.sources: list[dict] = []

    def is_ready(self):
        return True

    def list_sources(self, key):
        return [s for s in self.sources if s["specialist"] == key]

    def list_builds(self, key):
        return []

    def list_deployments(self, key):
        return []

    def create_source(self, **row):
        row["id"] = len(self.sources) + 1
        row.setdefault("status", "uploaded")
        self.sources.append(row)
        return row["id"]


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setenv("WORKSPACE_SECRET_KEY", Fernet.generate_key().decode("ascii"))


@pytest.fixture
def repo() -> FakeVersionRepo:
    store = FakeVersionRepo()
    store.given("legal")
    store.given("secretbot", private=True)
    return store


@pytest.fixture
def store() -> FakeStore:
    return FakeStore()


ADMIN = bot_versions.Viewer(email="admin@example.com", is_admin=True)
OWNER = bot_versions.Viewer(email=DEV, is_admin=False)
STRANGER = bot_versions.Viewer(email="other@example.com", is_admin=False)


def _actor():
    return bot_admin.Actor("someone@example.com", "새 버전")


# --- 버전 제출 -------------------------------------------------------------------

def test_the_owner_submits_a_tag_from_the_registered_repository(repo, store):
    got = bot_versions.submit_version(
        "legal", "v1.0.0", viewer=OWNER, actor=_actor(), repo=repo, store=store,
    )

    assert got["releaseRef"] == "v1.0.0"
    assert store.sources[0]["repository_url"] == "https://github.com/example-org/legal"
    assert store.sources[0]["source_type"] == "git"
    assert repo.audit_rows[-1]["new_value"] == "v1.0.0"


def test_a_stranger_cannot_submit(repo, store):
    with pytest.raises(PermissionError):
        bot_versions.submit_version(
            "legal", "v1.0.0", viewer=STRANGER, actor=_actor(), repo=repo, store=store,
        )
    assert store.sources == []


def test_an_admin_can_submit_for_any_bot(repo, store):
    bot_versions.submit_version("legal", "v1.0.0", viewer=ADMIN, actor=_actor(), repo=repo, store=store)

    assert len(store.sources) == 1


@pytest.mark.parametrize("ref", ["main", "latest", "HEAD", "feature/x", "v1"])
def test_moving_refs_are_refused(repo, store, ref):
    with pytest.raises(bot_admin.BotAdminRefused):
        bot_versions.submit_version("legal", ref, viewer=OWNER, actor=_actor(), repo=repo, store=store)


def test_the_same_tag_twice_is_refused(repo, store):
    bot_versions.submit_version("legal", "v1.0.0", viewer=OWNER, actor=_actor(), repo=repo, store=store)

    with pytest.raises(bot_admin.BotAdminRefused, match="이미 제출한 버전"):
        bot_versions.submit_version("legal", "v1.0.0", viewer=OWNER, actor=_actor(), repo=repo, store=store)


def test_a_private_repository_needs_a_deploy_key_first(repo, store):
    with pytest.raises(bot_admin.BotAdminRefused, match="읽기 열쇠"):
        bot_versions.submit_version(
            "secretbot", "v1.0.0", viewer=OWNER, actor=_actor(), repo=repo, store=store,
        )

    bot_versions.issue_deploy_key("secretbot", viewer=OWNER, actor=_actor(), repo=repo)
    bot_versions.submit_version("secretbot", "v1.0.0", viewer=OWNER, actor=_actor(), repo=repo, store=store)
    assert len(store.sources) == 1


def test_an_unregistered_bot_is_refused(repo, store):
    with pytest.raises(bot_admin.BotAdminRefused, match="등록한 봇이 아닙니다"):
        bot_versions.submit_version("hermes", "v1.0.0", viewer=ADMIN, actor=_actor(), repo=repo, store=store)


# --- 읽기 열쇠 -------------------------------------------------------------------

def test_a_deploy_key_shows_only_the_public_half(repo):
    got = bot_versions.issue_deploy_key("secretbot", viewer=OWNER, actor=_actor(), repo=repo)

    key = got["deployKey"]
    assert key["publicKey"].startswith("ssh-ed25519 ")
    assert key["publicKey"].endswith(" tybot-secretbot")
    assert key["fingerprint"].startswith("SHA256:")
    assert "PRIVATE" not in str(got)
    # 저장은 암호문이다 — 평문 개인 키가 저장소에 들어가지 않는다.
    stored = repo.keys["secretbot"]["private_ciphertext"]
    assert b"PRIVATE KEY" not in stored


def test_rotating_a_key_reports_the_old_fingerprint(repo):
    first = bot_versions.issue_deploy_key("secretbot", viewer=OWNER, actor=_actor(), repo=repo)
    second = bot_versions.issue_deploy_key("secretbot", viewer=OWNER, actor=_actor(), repo=repo)

    assert second["replacedFingerprint"] == first["deployKey"]["fingerprint"]
    assert second["deployKey"]["fingerprint"] != first["deployKey"]["fingerprint"]
    assert repo.audit_rows[-1]["old_value"] == first["deployKey"]["fingerprint"]


def test_a_public_repository_gets_no_key(repo):
    with pytest.raises(bot_admin.BotAdminRefused, match="공개 저장소"):
        bot_versions.issue_deploy_key("legal", viewer=OWNER, actor=_actor(), repo=repo)


def test_a_stranger_cannot_issue_a_key(repo):
    with pytest.raises(PermissionError):
        bot_versions.issue_deploy_key("secretbot", viewer=STRANGER, actor=_actor(), repo=repo)


def test_the_module_has_no_way_to_decrypt():
    import inspect

    source = inspect.getsource(bot_versions)
    assert ".decrypt(" not in source


# --- 읽기 ------------------------------------------------------------------------

def test_versions_say_the_executor_is_not_wired_yet(repo, store):
    """3단계 전까지 제출물은 대기에 머문다. 화면이 그것을 말하게 서버가 준다."""
    got = bot_versions.versions("legal", viewer=OWNER, repo=repo, store=store)

    assert got["executorReady"] is False
    assert got["deployKey"] is None


def test_my_bots_lists_only_mine(repo):
    repo.given("tax", developer="other@example.com")

    keys = [row["key"] for row in bot_versions.my_bots(OWNER, repo)]
    assert keys == ["legal", "secretbot"]


# --- HTTP ------------------------------------------------------------------------

@pytest.fixture
def client(request):
    request.getfixturevalue("env")
    return TestClient(console_app.app)


@pytest.fixture
def wired(monkeypatch, repo, store):
    monkeypatch.setattr(bot_versions, "default_repo", lambda: repo)
    for name in ("is_ready", "list_sources", "list_builds", "list_deployments", "create_source"):
        monkeypatch.setattr(bot_versions.runtime_store, name, getattr(store, name))
    return repo


def test_http_developer_submits_for_own_bot(client, wired, store):
    response = client.post(
        "/api/bots/legal/versions", json={"releaseRef": "v0.1.0", "reason": "첫 버전"},
        headers={**member(client), **CSRF},
    )

    assert response.status_code == 200, response.text
    assert store.sources[0]["submitted_by"] == DEV


def test_http_guest_cannot_touch_versions(client, wired):
    assert client.get("/api/bots/legal/versions", headers=guest(client)).status_code == 403
    assert client.get("/api/my-bots", headers=guest(client)).status_code == 403


def test_http_version_submit_needs_csrf(client, wired, store):
    response = client.post(
        "/api/bots/legal/versions", json={"releaseRef": "v0.1.0", "reason": "첫 버전"},
        headers=member(client),
    )

    assert response.status_code == 403
    assert store.sources == []


def test_http_developer_cannot_touch_someone_elses_bot(client, wired, store):
    wired.given("tax", developer="other@example.com")

    response = client.post(
        "/api/bots/tax/versions", json={"releaseRef": "v0.1.0", "reason": "x"},
        headers={**member(client), **CSRF},
    )

    assert response.status_code == 403
    assert store.sources == []


def test_http_deploy_key_returns_public_key_only(client, wired):
    response = client.post(
        "/api/bots/secretbot/deploy-key", json={"reason": "비공개 저장소"},
        headers={**member(client), **CSRF},
    )

    assert response.status_code == 200, response.text
    assert "PRIVATE" not in response.text
    assert response.json()["deployKey"]["publicKey"].startswith("ssh-ed25519 ")


def test_http_my_bots(client, wired):
    rows = client.get("/api/my-bots", headers=member(client)).json()["bots"]

    assert {row["key"] for row in rows} == {"legal", "secretbot"}

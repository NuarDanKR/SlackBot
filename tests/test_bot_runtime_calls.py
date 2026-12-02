"""Master → 독립 실행 봇 호출(B-38 실행 경로)과 봇 기본 뼈대 내려받기.

결정: 2026-12-02 오너 지시. 설계: `docs/design/bot-registration.md` §4단계·§템플릿

여기서 막는 것.

1. **선언(http)과 실제가 갈리는 것** — http 봇이 프롬프트로 조용히 내려가지 않는다
2. **근거 없이 부르는 것** — 봇이 자기 기억으로 답한다
3. **서명·버전이 어긋난 답을 쓰는 것** — 전부 Master 폴백
4. **돌지 않는 봇·범위 밖 워크스페이스에 연결하는 것**, 관리자 아닌 사람이 연결하는 것
5. **템플릿이 서버 규격과 갈리는 것**, 남의 봇 이름으로 채워 받는 것
"""
from __future__ import annotations

import io
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("httpx", reason="fastapi TestClient 가 httpx 를 쓴다")

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fastapi.testclient import TestClient
from test_bot_versions import DEV, FakeVersionRepo
from test_console_api import env, guest, member, owner  # noqa: F401

from tybot import specialist_http as http
from tybot import specialist_wire as wire
from tybot.console import app as console_app
from tybot.console import (
    bot_admin,
    bot_routes,  # noqa: F401  라우터 등록
    bot_template,
    bot_versions,
)
from tybot.specialist_contract import AuthorizedEvidence, SpecialistRequest
from tybot.specialist_runtime_adapter import RuntimeAdapterError, RuntimeSpecialist

ROOT = Path(__file__).resolve().parents[1]
SECRET = b"s" * 32


def _evidence(*texts):
    return tuple(
        AuthorizedEvidence.from_acl_filter(workspace="mgmt", text=t, authorization_id="auth-1")
        for t in texts
    )


class Runtime:
    """템플릿 서버와 같은 규격으로 답하는 가짜 런타임. 실제 서버 코드를 그대로 쓴다."""

    def __init__(self, *, version="1.0.0", text=None, tamper=False) -> None:
        sys.path.insert(0, str(ROOT / "templates" / "tybot-bot" / "service" / "src"))
        from tybot_bot import wire as bot

        self.bot = bot
        self.nonces = bot.NonceCache()
        self.version = version
        self.text = text
        self.tamper = tamper
        self.calls = 0

    def post(self, path, body, headers, *, timeout_s):
        self.calls += 1
        bot = self.bot
        bot.verify_request(SECRET, method="POST", path=path, headers=headers, body=body,
                           nonces=self.nonces)
        req = bot.parse_request(body)
        text = self.text or f"근거에 따르면 {req.evidence[0].text}"
        out = bot.build_response(req, text=text, evidence_ids=[req.evidence[0].id],
                                 version=self.version)
        signature = bot.response_signature(SECRET, request_id=req.request_id, body=out)
        if self.tamper:
            signature = "0" * 64
        return http.HttpReply(200, out, {"x-tybot-signature": signature})


def _adapter(runtime, key="legal-a"):
    return RuntimeSpecialist(key, transport=runtime, settings=lambda k: (SECRET, "1.0.0"))


# --- http 어댑터 -----------------------------------------------------------------

def test_master_gets_the_runtime_answer():
    adapter = _adapter(Runtime())

    got = adapter.complete(SpecialistRequest(question="상태?", evidence=_evidence("검토 중이다.")))

    assert "검토 중이다." in got
    assert "출처" not in got


def test_no_evidence_means_no_call():
    runtime = Runtime()
    with pytest.raises(RuntimeAdapterError, match="no-evidence"):
        _adapter(runtime).complete(
            SpecialistRequest(question="상태?", evidence=(), allow_empty_evidence=True)
        )
    assert runtime.calls == 0


def test_a_version_other_than_the_approved_one_is_refused():
    with pytest.raises(RuntimeAdapterError, match="invalid-output"):
        _adapter(Runtime(version="9.9.9"), key="legal-b").complete(
            SpecialistRequest(question="상태?", evidence=_evidence("검토 중이다."))
        )


def test_a_bad_signature_is_refused():
    with pytest.raises(RuntimeAdapterError, match="bad-signature"):
        _adapter(Runtime(tamper=True), key="legal-c").complete(
            SpecialistRequest(question="상태?", evidence=_evidence("검토 중이다."))
        )


def test_an_answer_with_a_source_line_never_leaves_the_runtime():
    """템플릿 서버는 출처가 붙은 답을 보내기 전에 막는다 → 오류 → Master 폴백."""
    with pytest.raises(Exception):
        _adapter(Runtime(text="답입니다. 출처: 어딘가"), key="legal-d").complete(
            SpecialistRequest(question="상태?", evidence=_evidence("검토 중이다."))
        )


def test_repeated_failures_open_the_circuit():
    runtime = Runtime(tamper=True)
    adapter = _adapter(runtime, key="legal-e")
    request = SpecialistRequest(question="상태?", evidence=_evidence("검토 중이다."))
    for _ in range(3):
        with pytest.raises(RuntimeAdapterError):
            adapter.complete(request)

    with pytest.raises(RuntimeAdapterError, match="circuit-open"):
        adapter.complete(request)
    assert runtime.calls == 3


def test_the_request_carries_only_question_and_evidence():
    seen = {}

    class Spy(Runtime):
        def post(self, path, body, headers, *, timeout_s):
            seen["body"] = body
            return super().post(path, body, headers, timeout_s=timeout_s)

    _adapter(Spy(), key="legal-f").complete(
        SpecialistRequest(question="상태?", evidence=_evidence("검토 중이다."))
    )

    import json

    payload = json.loads(seen["body"])
    assert set(payload) == {"schema", "request_id", "authorization_id", "workspace",
                            "question", "evidence", "limits"}
    assert payload["schema"] == wire.SCHEMA_REQUEST


# --- Master 연결 ------------------------------------------------------------------

class Store:
    def __init__(self, deployments):
        self.deployments = deployments

    def list_deployments(self, key):
        return self.deployments


ACTIVE = [{"id": 1, "state": "active", "health": "ok", "release_ref": "v1.0.0"}]
ADMIN = bot_versions.Viewer(email="admin@example.com", is_admin=True)
OWNER = bot_versions.Viewer(email=DEV, is_admin=False)


def _actor():
    return bot_admin.Actor("admin@example.com", "법무팀 시범 연결")


@pytest.fixture
def repo():
    store = FakeVersionRepo()
    store.given("legal")
    store.rows["legal"]["target_workspaces"] = ["mgmt", "tyit"]
    store.rows["legal"]["description"] = "계약서 검토"
    return store


def test_admin_links_a_running_bot_to_chosen_workspaces(repo):
    got = bot_versions.set_master_link("legal", ["mgmt"], viewer=ADMIN, actor=_actor(),
                                       repo=repo, store=Store(ACTIVE))

    assert got == {"workspaces": ["mgmt"]}
    row, workspaces = repo.saved_link
    assert row["state"] == "enabled" and row["version"] == "1.0.0"
    assert row["routing_hint"] == "계약서 검토"
    assert workspaces == ["mgmt"]


def test_a_bot_not_running_cannot_be_linked(repo):
    with pytest.raises(bot_admin.BotAdminRefused, match="실행 중인 배포"):
        bot_versions.set_master_link("legal", ["mgmt"], viewer=ADMIN, actor=_actor(),
                                     repo=repo, store=Store([]))


def test_workspaces_outside_the_registration_are_refused(repo):
    with pytest.raises(bot_admin.BotAdminRefused, match="범위 밖"):
        bot_versions.set_master_link("legal", ["civil"], viewer=ADMIN, actor=_actor(),
                                     repo=repo, store=Store(ACTIVE))


def test_only_admins_link(repo):
    with pytest.raises(PermissionError):
        bot_versions.set_master_link("legal", ["mgmt"], viewer=OWNER, actor=_actor(),
                                     repo=repo, store=Store(ACTIVE))


def test_an_empty_list_turns_the_link_off_even_when_stopped(repo):
    got = bot_versions.set_master_link("legal", [], viewer=ADMIN, actor=_actor(),
                                       repo=repo, store=Store([]))

    assert got == {"workspaces": []}
    assert repo.saved_link[0]["state"] == "disabled"


def test_the_link_sql_never_takes_over_another_bot():
    """같은 key 의 프롬프트형 전문 봇(Hermes 등)이 있으면 덮지 않는다."""
    import inspect

    source = inspect.getsource(bot_versions.PostgresVersionRepo.save_master_link)
    assert "WHERE specialist_bot.execution_mode = 'http'" in source


# --- 템플릿 -----------------------------------------------------------------------

def _names(data: bytes) -> list[str]:
    return zipfile.ZipFile(io.BytesIO(data)).namelist()


def test_the_template_zip_has_the_skeleton():
    name, data = bot_template.build_zip()

    assert name == "tybot-bot-template.zip"
    names = _names(data)
    for required in ("tybot-specialist.toml", "service/src/tybot_bot/server.py",
                     "service/src/tybot_bot/answer.py", "service/tybot-specialist.independent.toml",
                     "AGENTS.md", "CLAUDE.md", "README.md"):
        assert f"tybot-bot-template/{required}" in names
    assert not any("__pycache__" in n for n in names)


def test_the_zip_is_reproducible():
    assert bot_template.build_zip()[1] == bot_template.build_zip()[1]


def test_a_registered_bot_gets_its_own_key_in_both_manifests():
    from tybot.console.specialist_source import parse_manifest

    name, data = bot_template.build_zip({"key": "legal", "name": "법무 봇", "domain": "계약서 검토"})
    archive = zipfile.ZipFile(io.BytesIO(data))

    assert name == "tybot-bot-legal.zip"
    v2 = archive.read("tybot-bot-legal/service/tybot-specialist.independent.toml")
    manifest = parse_manifest(v2)
    assert (manifest.key, manifest.name, manifest.domain) == ("legal", "법무 봇", "계약서 검토")
    v1 = archive.read("tybot-bot-legal/tybot-specialist.toml").decode("utf-8")
    assert 'key = "legal"' in v1


def test_an_independent_bot_gets_the_v2_manifest_at_the_repository_root():
    import tomllib

    _name, data = bot_template.build_zip({
        "key": "legal", "name": "법무 봇", "domain": "계약서 검토",
        "runtime_kind": "independent",
    })
    archive = zipfile.ZipFile(io.BytesIO(data))
    root_manifest = archive.read("tybot-bot-legal/tybot-specialist.toml")

    parsed = tomllib.loads(root_manifest.decode("utf-8"))
    assert parsed["schema"] == "tybot-specialist/v2"
    assert parsed["key"] == "legal"


def test_the_independent_template_validator_accepts_its_v2_manifest(tmp_path):
    _name, data = bot_template.build_zip({
        "key": "legal", "name": "법무 봇", "domain": "계약서 검토",
        "runtime_kind": "independent",
    })
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        archive.extractall(tmp_path)

    result = subprocess.run(
        [sys.executable, "scripts/validate_contract.py"],
        cwd=tmp_path / "tybot-bot-legal",
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_quotes_in_a_name_cannot_break_the_manifest():
    text = bot_template.personalize('name = "x"\n', key="k", name='a" \nruntime = "x', domain="d")

    import tomllib

    assert tomllib.loads(text)["name"].startswith('a"')


def test_the_template_speaks_the_wire_master_uses():
    """템플릿의 규격 상수가 Master 와 같아야 한다. 갈리면 모든 답이 버려진다."""
    sys.path.insert(0, str(ROOT / "templates" / "tybot-bot" / "service" / "src"))
    from tybot_bot import wire as bot

    for name in ("SCHEMA_REQUEST", "SCHEMA_RESPONSE", "CONTRACT_VERSION", "HEALTH_PATH",
                 "COMPLETE_PATH", "MAX_REQUEST_BYTES", "MAX_RESPONSE_BYTES", "CLOCK_SKEW_SECONDS"):
        assert getattr(bot, name) == getattr(wire, name), name
    assert set(bot.ERROR_CODES) == set(wire.ERROR_CODES)


# --- HTTP ------------------------------------------------------------------------

@pytest.fixture
def client(request):
    request.getfixturevalue("env")
    return TestClient(console_app.app)


def test_http_developers_download_the_template(client, monkeypatch, repo):
    monkeypatch.setattr(bot_versions, "default_repo", lambda: repo)

    response = client.get("/api/bot-template.zip", headers=member(client))
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert "tybot-bot-template.zip" in response.headers["content-disposition"]

    mine = client.get("/api/bot-template.zip?key=legal", headers=member(client))
    assert mine.status_code == 200
    assert "tybot-bot-legal.zip" in mine.headers["content-disposition"]


def test_http_a_guest_cannot_download(client):
    assert client.get("/api/bot-template.zip", headers=guest(client)).status_code == 403


def test_http_someone_elses_bot_is_not_filled_in(client, monkeypatch, repo):
    repo.given("tax", developer="other@example.com")
    monkeypatch.setattr(bot_versions, "default_repo", lambda: repo)

    response = client.get("/api/bot-template.zip?key=tax", headers=member(client))

    assert response.status_code == 403

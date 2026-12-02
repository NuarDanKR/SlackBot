"""봇 배포 실행기 — 봇 등록 3단계.

결정: 2026-12-02 오너 지시. 설계: `docs/design/bot-registration.md` §3단계

여기서 막는 것.

1. **저장소 밖을 읽는 트리**(심볼릭 링크·서브모듈)와 들어오면 안 되는 파일(.env·키)
2. **등록과 다른 봇·태그와 다른 버전**을 빌드하는 것
3. **root 가 받을 지시 파일에 형식 밖의 값**이 실리는 것
4. **형식이 어긋난 결과**를 추측해서 DB 에 적는 것
5. **시험 실행을 통과하지 않은 배포**를 켜는 것, 요청자가 스스로 승인하는 것
6. root 쪽 스크립트가 **tybot 이 쓸 수 있는 Python 을 root 로** 돌리는 것

Git·Podman·systemd 는 부르지 않는다. 가져오기는 가짜 함수, DB 는 가짜 저장소다.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from tybot.console import bot_admin, bot_executor, bot_versions

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "deploy" / "tybot-bot-executor"
COMMIT = "a" * 40
DIGEST = "sha256:" + "b" * 64
SBOM = "c" * 64

V2 = """\
schema = "tybot-specialist/v2"
key = "legal"
name = "법무 봇"
domain = "법무"
release_type = "http-service"
contract_version = "v2"
version = "1.0.0"
runtime = "python312"
entrypoint = ["python", "-m", "tybot_bot.server"]
health_path = "/v1/health"
complete_path = "/v1/complete"
network_profile = "none"
"""


def _tree(root: Path, manifest: str = V2, **files: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "tybot-specialist.toml").write_text(manifest, encoding="utf-8")
    (root / "service" / "src" / "tybot_bot").mkdir(parents=True)
    (root / "service" / "src" / "tybot_bot" / "server.py").write_text("pass\n")
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    return root


# --- 트리 검사 ---------------------------------------------------------------------


def test_a_clean_tree_passes(tmp_path):
    bot_executor.check_tree(_tree(tmp_path / "src"))


@pytest.mark.parametrize(
    "name",
    [".env", ".env.local", "id_ed25519", "certs/server.pem", "node_modules/x/index.js", ".npmrc"],
)
def test_forbidden_files_are_refused(tmp_path, name):
    root = _tree(tmp_path / "src", **{name: "x"})

    with pytest.raises(bot_executor.ExecutorError) as caught:
        bot_executor.check_tree(root)
    assert caught.value.code == "forbidden-file"


def test_submodules_are_refused(tmp_path):
    root = _tree(tmp_path / "src", **{".gitmodules": "[submodule]"})

    with pytest.raises(bot_executor.ExecutorError, match="submodule"):
        bot_executor.check_tree(root)


def test_a_symlink_is_refused(tmp_path):
    """링크를 따라가면 빌드가 저장소 밖(호스트)의 파일을 읽는다."""
    root = _tree(tmp_path / "src")
    try:
        os.symlink("/etc/passwd", root / "leak")
    except (OSError, NotImplementedError):
        pytest.skip("이 OS 에서 심볼릭 링크를 만들 수 없다")

    with pytest.raises(bot_executor.ExecutorError) as caught:
        bot_executor.check_tree(root)
    assert caught.value.code == "symlink-denied"


# --- 매니페스트 ---------------------------------------------------------------------


def test_an_independent_bot_matches_its_key_and_tag(tmp_path):
    got = bot_executor.inspect_independent(_tree(tmp_path / "src"), bot_key="legal", tag="v1.0.0")

    assert (got.runtime, got.network_profile, got.version) == ("python312", "none", "1.0.0")


def test_another_bots_manifest_is_refused(tmp_path):
    with pytest.raises(bot_executor.ExecutorError) as caught:
        bot_executor.inspect_independent(_tree(tmp_path / "src"), bot_key="tax", tag="v1.0.0")
    assert caught.value.code == "manifest-key-mismatch"


def test_a_tag_that_differs_from_the_version_is_refused(tmp_path):
    with pytest.raises(bot_executor.ExecutorError) as caught:
        bot_executor.inspect_independent(_tree(tmp_path / "src"), bot_key="legal", tag="v1.0.1")
    assert caught.value.code == "version-mismatch"


def test_loose_requirements_are_refused(tmp_path):
    root = _tree(tmp_path / "src", **{"requirements.txt": "requests>=2\n"})

    with pytest.raises(bot_executor.ExecutorError) as caught:
        bot_executor.inspect_independent(root, bot_key="legal", tag="v1.0.0")
    assert caught.value.code == "requirements-invalid"


def test_a_master_dependent_contract_is_checked(tmp_path):
    template = ROOT / "templates" / "specialist-bot"
    root = tmp_path / "src"
    shutil.copytree(template, root)
    bot_executor.inspect_contract(root, tag="v0.1.0")

    with pytest.raises(bot_executor.ExecutorError) as caught:
        bot_executor.inspect_contract(root, tag="v9.9.9")
    assert caught.value.code == "contract-invalid"


# --- 지시 · 결과 ----------------------------------------------------------------------


def test_a_job_carries_only_known_well_formed_fields(tmp_path):
    path = bot_executor.write_job(
        tmp_path,
        "build-7",
        {
            "action": "build",
            "key": "legal",
            "id": "7",
            "dir": "src-3",
            "network": "none",
        },
    )

    assert path.read_text(encoding="ascii") == (
        "action=build\nkey=legal\nid=7\ndir=src-3\nnetwork=none\n"
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("key", "../etc"),
        ("dir", "/etc"),
        ("dir", "src-1;rm"),
        ("digest", "sha256:zz"),
        ("network", "host"),
        ("command", "x"),
    ],
)
def test_a_job_with_a_bad_value_is_not_written(tmp_path, field, value):
    fields = {"action": "build", "key": "legal", "id": "7", field: value}

    with pytest.raises(ValueError):
        bot_executor.write_job(tmp_path, "build-7", fields)
    assert not list(tmp_path.glob("*.job"))


def test_results_are_parsed_strictly():
    rows = bot_executor.parse_results(
        f"build 7 image_ready {DIGEST} {SBOM} none\n"
        "build 8 build_failed - - test-failed\n"
        "stage 9 ok\n"
        "stage 10 error - - smoke-failed\n"
        "rm -rf / \n"
        "build x image_ready\n"
    )

    assert [(r["action"], r["id"], r["status"]) for r in rows] == [
        ("build", "7", "image_ready"),
        ("build", "8", "build_failed"),
        ("stage", "9", "ok"),
        ("stage", "10", "error"),
    ]
    assert rows[0]["digest"] == DIGEST and rows[0]["code"] == "none"
    assert rows[3]["code"] == "smoke-failed"


# --- prepare · record -------------------------------------------------------------------


class FakeRepo:
    def __init__(self) -> None:
        self.sources: list[dict] = []
        self.stages: list[dict] = []
        self.desired: list[dict] = []
        self.keys: dict[str, bytes] = {}

    def pending_sources(self, limit):
        return self.sources[:limit]

    def deploy_key(self, key):
        return self.keys.get(key)

    def pending_stages(self):
        return self.stages

    def desired_runtime(self):
        return self.desired


class FakeStore:
    RuntimeStoreError = RuntimeError

    def __init__(self) -> None:
        self.status: dict[int, tuple] = {}
        self.builds: list[dict] = []
        self.finished: list[tuple] = []
        self.health: dict[int, tuple] = {}
        self.secrets: list[dict] = []

    def set_source_status(self, source_id, status, *, error_code="", source_commit=""):
        self.status[source_id] = (status, error_code, source_commit)

    def create_build(self, *, source_id, runtime):
        self.builds.append({"source_id": source_id, "runtime": runtime})
        return 100 + len(self.builds)

    def finish_build(self, build_id, **kw):
        self.finished.append((build_id, kw))

    def set_health(self, deployment_id, *, health, error_code=""):
        self.health[deployment_id] = (health, error_code)

    def put_secret(self, **row):
        self.secrets.append(row)

    def mask(self, value):
        return value[:4] + "…"


def _source(**over):
    row = {
        "id": 1,
        "specialist": "legal",
        "release_ref": "v1.0.0",
        "repository_url": "https://github.com/example-org/legal",
        "repository_private": False,
        "runtime_kind": "independent",
    }
    row.update(over)
    return row


@pytest.fixture(autouse=True)
def secret_key(monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setenv("WORKSPACE_SECRET_KEY", Fernet.generate_key().decode("ascii"))


def _fetcher(manifest: str = V2, **files):
    calls = []

    def fetch(url, tag, dest, *, private_key=None):
        calls.append((url, tag, private_key))
        _tree(dest, manifest, **files)
        return COMMIT

    fetch.calls = calls
    return fetch


def test_prepare_turns_a_submission_into_a_build_job(tmp_path):
    repo, st, fetch = FakeRepo(), FakeStore(), _fetcher()
    repo.sources = [_source()]

    bot_executor.prepare(repo, tmp_path, st=st, fetch=fetch)

    assert st.status[1] == ("source_verified", "", COMMIT)
    assert st.builds == [{"source_id": 1, "runtime": "python312"}]
    job = (tmp_path / "build-101.job").read_text(encoding="ascii")
    assert "key=legal\n" in job and "dir=src-1\n" in job
    assert (tmp_path / "src-1" / "tybot-specialist.toml").exists()


def test_prepare_rejects_a_bad_tree_with_a_short_code(tmp_path):
    repo, st = FakeRepo(), FakeStore()
    repo.sources = [_source()]

    bot_executor.prepare(repo, tmp_path, st=st, fetch=_fetcher(**{".env": "SECRET=1"}))

    assert st.status[1] == ("source_rejected", "forbidden-file", "")
    assert st.builds == []
    assert not (tmp_path / "src-1").exists()


def test_a_private_repository_without_a_key_is_rejected(tmp_path):
    repo, st, fetch = FakeRepo(), FakeStore(), _fetcher()
    repo.sources = [_source(repository_private=True)]

    bot_executor.prepare(repo, tmp_path, st=st, fetch=fetch)

    assert st.status[1][:2] == ("source_rejected", "deploy-key-missing")
    assert fetch.calls == []


def test_a_private_repository_is_fetched_with_its_key(tmp_path):
    repo, st, fetch = FakeRepo(), FakeStore(), _fetcher()
    repo.sources = [_source(repository_private=True)]
    repo.keys["legal"] = b"-----KEY-----"

    bot_executor.prepare(repo, tmp_path, st=st, fetch=fetch)

    assert fetch.calls[0][2] == b"-----KEY-----"
    assert st.status[1][0] == "source_verified"


def test_a_master_dependent_submission_is_verified_without_a_build(tmp_path):
    template = ROOT / "templates" / "specialist-bot"
    repo, st = FakeRepo(), FakeStore()
    repo.sources = [_source(runtime_kind="master_dependent", release_ref="v0.1.0")]

    def fetch(url, tag, dest, *, private_key=None):
        shutil.copytree(template, dest)
        return COMMIT

    bot_executor.prepare(repo, tmp_path, st=st, fetch=fetch)

    assert st.status[1][0] == "source_verified"
    assert st.builds == []
    assert not list(tmp_path.glob("*.job"))


def test_prepare_writes_a_stage_job_with_a_fresh_secret(tmp_path):
    repo, st = FakeRepo(), FakeStore()
    repo.stages = [
        {
            "id": 5,
            "specialist": "legal",
            "image_digest": DIGEST,
            "checks": [{"id": "network_profile", "detail": "anthropic-only"}],
        }
    ]

    bot_executor.prepare(repo, tmp_path, st=st)

    job = (tmp_path / "stage-5.job").read_text(encoding="ascii")
    assert f"digest={DIGEST}\n" in job and "network=anthropic-only\n" in job
    secret = (tmp_path / "secret-legal-5").read_text(encoding="ascii")
    assert len(secret) == 64
    # DB 에는 암호문만.
    assert secret not in st.secrets[0]["ciphertext"]
    if os.name != "nt":
        assert (tmp_path / "secret-legal-5").stat().st_mode & 0o777 == 0o600


def test_a_pending_stage_job_is_not_written_twice(tmp_path):
    repo, st = FakeRepo(), FakeStore()
    repo.stages = [{"id": 5, "specialist": "legal", "image_digest": DIGEST, "checks": []}]

    bot_executor.prepare(repo, tmp_path, st=st)
    bot_executor.prepare(repo, tmp_path, st=st)

    assert len(st.secrets) == 1


def test_desired_lists_only_registered_independent_bots(tmp_path):
    repo, st = FakeRepo(), FakeStore()
    repo.desired = [
        {"bot_key": "legal", "image_digest": DIGEST, "checks": []},
        {"bot_key": "tax", "image_digest": "", "checks": []},
    ]

    bot_executor.prepare(repo, tmp_path, st=st)

    assert (tmp_path / "desired").read_text(encoding="ascii") == (
        f"legal {DIGEST} none\ntax - none\n"
    )


def test_record_writes_results_and_a_heartbeat(tmp_path):
    st = FakeStore()
    results = tmp_path / "results-1"
    results.write_text(
        f"build 7 image_ready {DIGEST} {SBOM} anthropic-only\n"
        "build 8 build_failed - - test-failed\n"
        "stage 9 ok\nstage 10 error - - smoke-failed\n",
        encoding="ascii",
    )

    assert bot_executor.record(results, st=st, spool=tmp_path) == 4
    assert st.finished[0][1]["image_digest"] == DIGEST
    assert st.finished[0][1]["checks"][0]["detail"] == "anthropic-only"
    assert st.finished[1][1]["error_code"] == "test-failed"
    assert st.health == {9: ("ok", ""), 10: ("error", "smoke-failed")}
    assert not results.exists()
    assert bot_executor.executor_ready(tmp_path)


def test_without_a_heartbeat_the_executor_is_not_ready(tmp_path):
    assert bot_executor.executor_ready(tmp_path) is False


# --- 배포 요청 · 승인 · 중지 ---------------------------------------------------------------


class VersionRepo:
    def __init__(self) -> None:
        self.audit_rows: list[dict] = []
        self.rows = {
            "legal": {
                "bot_key": "legal",
                "runtime_kind": "independent",
                "developer_email": "dev@example.com",
                "repository_url": "https://github.com/example-org/legal",
                "repository_private": False,
            },
            "rules": {
                "bot_key": "rules",
                "runtime_kind": "master_dependent",
                "developer_email": "dev@example.com",
                "repository_url": "https://github.com/example-org/rules",
                "repository_private": False,
            },
        }

    def registration(self, key):
        return self.rows.get(key)

    def add_audit(self, row):
        self.audit_rows.append(row)


class DeployStore:
    RuntimeStoreError = RuntimeError

    def __init__(self) -> None:
        self.deployments: list[dict] = []
        self.activated: list[int] = []
        self.disabled: list[str] = []

    def list_deployments(self, key):
        return [d for d in self.deployments if d["specialist"] == key]

    def create_deployment(self, *, specialist, build_id, deployed_by):
        row = {
            "id": len(self.deployments) + 1,
            "specialist": specialist,
            "state": "standby",
            "health": "unknown",
            "deployed_by": deployed_by,
            "build_id": build_id,
        }
        self.deployments.append(row)
        return row["id"]

    def check_separation(self, requester, approver):
        from tybot.console.specialist_runtime_store import check_separation

        check_separation(requester, approver)

    def activate(self, deployment_id, *, actor):
        self.activated.append(deployment_id)

    def disable(self, key, *, actor):
        self.disabled.append(key)


DEV = bot_versions.Viewer(email="dev@example.com", is_admin=False)
ADMIN = bot_versions.Viewer(email="admin@example.com", is_admin=True)


def _act(name="dev@example.com"):
    return bot_admin.Actor(name, "배포")


def test_the_owner_requests_a_deploy_and_nothing_turns_on():
    repo, st = VersionRepo(), DeployStore()

    bot_versions.request_deploy("legal", 101, viewer=DEV, actor=_act(), repo=repo, store=st)

    assert st.deployments[0]["state"] == "standby"
    assert st.activated == []


def test_a_master_dependent_bot_has_no_server_deploy():
    with pytest.raises(bot_admin.BotAdminRefused, match="Master 종속"):
        bot_versions.request_deploy(
            "rules", 1, viewer=DEV, actor=_act(), repo=VersionRepo(), store=DeployStore()
        )


def test_a_second_pending_request_is_refused():
    repo, st = VersionRepo(), DeployStore()
    bot_versions.request_deploy("legal", 101, viewer=DEV, actor=_act(), repo=repo, store=st)

    with pytest.raises(bot_admin.BotAdminRefused, match="이미"):
        bot_versions.request_deploy("legal", 102, viewer=DEV, actor=_act(), repo=repo, store=st)


def test_only_a_passed_smoke_can_be_approved():
    repo, st = VersionRepo(), DeployStore()
    bot_versions.request_deploy("legal", 101, viewer=DEV, actor=_act(), repo=repo, store=st)

    with pytest.raises(bot_admin.BotAdminRefused, match="시험 실행"):
        bot_versions.approve_deploy(
            "legal", 1, viewer=ADMIN, actor=_act("admin@example.com"), repo=repo, store=st
        )

    st.deployments[0]["health"] = "ok"
    bot_versions.approve_deploy(
        "legal", 1, viewer=ADMIN, actor=_act("admin@example.com"), repo=repo, store=st
    )
    assert st.activated == [1]


def test_a_developer_cannot_approve():
    repo, st = VersionRepo(), DeployStore()
    bot_versions.request_deploy("legal", 101, viewer=DEV, actor=_act(), repo=repo, store=st)
    st.deployments[0]["health"] = "ok"

    with pytest.raises(PermissionError):
        bot_versions.approve_deploy("legal", 1, viewer=DEV, actor=_act(), repo=repo, store=st)


def test_the_requester_cannot_approve_their_own_deploy():
    repo, st = VersionRepo(), DeployStore()
    bot_versions.request_deploy(
        "legal", 101, viewer=ADMIN, actor=_act("admin@example.com"), repo=repo, store=st
    )
    st.deployments[0]["health"] = "ok"

    with pytest.raises(bot_admin.BotAdminRefused, match="스스로"):
        bot_versions.approve_deploy(
            "legal", 1, viewer=ADMIN, actor=_act("admin@example.com"), repo=repo, store=st
        )
    assert st.activated == []


def test_the_owner_can_stop_their_bot():
    st = DeployStore()

    bot_versions.stop("legal", viewer=DEV, actor=_act(), repo=VersionRepo(), store=st)

    assert st.disabled == ["legal"]


# --- root 쪽 스크립트 ---------------------------------------------------------------------


def _code(path: Path) -> list[str]:
    return [
        line
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def test_root_never_runs_python_as_root():
    """`$PY` 는 runuser 로 tybot 에 내려간 함수(as_tybot) 안에서만 불린다."""
    lines = _code(HELPER)
    py_lines = [line for line in lines if '"$PY"' in line]

    assert py_lines, "Python 을 부르는 줄이 없다"
    as_tybot = "\n".join(lines)
    start = as_tybot.index("as_tybot() {")
    body = as_tybot[start : as_tybot.index("}", start)]
    assert "runuser -u tybot" in body
    for line in py_lines:
        assert line in body, f"as_tybot 밖에서 Python 을 부른다: {line}"


def test_root_copies_sources_without_following_links():
    script = HELPER.read_text(encoding="utf-8")

    assert "cp -RP" in script
    assert "-type l" in script


def test_root_never_writes_or_chowns_inside_the_spool():
    """spool 은 tybot 소유 디렉터리 아래다. 이름을 링크로 바꿔 두면 root 가 링크 끝을
    덮어쓰거나 넘겨준다(2026-12-02 보안 검토). 결과는 root 전용 RUN_DIR 에서 모으고,
    spool 로 넘기는 것은 tybot 권한의 O_EXCL 쓰기다."""
    code = "\n".join(_code(HELPER))

    assert 'RESULTS=$(mktemp "$RUN_DIR/' in code
    assert 'chown tybot:tybot "$FINAL"' not in code
    assert 'mv "$RESULTS"' not in code
    assert 'runuser -u tybot -- /usr/bin/dd of="$FINAL" conv=excl' in code
    # 있는 spool 에 install -o tybot 을 하면 링크 끝의 소유자가 바뀐다.
    assert 'install -o tybot -g tybot -d -m 0700 "$SPOOL"' not in code
    assert 'chown -h tybot:tybot "$SPOOL"' in code


def test_root_reads_the_secret_as_tybot_and_writes_it_relative():
    """확인 뒤 복사하는 틈에 링크로 바꿔치기하면 root 파일을 빼낼 수 있었다."""
    code = "\n".join(_code(HELPER))

    assert 'runuser -u tybot -- /usr/bin/cat -- "$secret_src"' in code
    assert 'install -o root -g root -m 0600 "$secret_src"' not in code
    body = code[code.index("install_secret() {") : code.index("do_stage() {")]
    assert 'cd -P -- "$SECRETS"' in body
    assert '"$(pwd -P)" == "$SECRETS"' in body
    assert '"$SECRETS/' not in body  # 들어간 뒤에는 상대 경로만


def test_root_only_calls_fixed_helpers():
    script = HELPER.read_text(encoding="utf-8")

    assert "BUILD=/usr/local/libexec/tybot-specialist-build" in script
    assert "DEPLOY=/usr/local/libexec/tybot-specialist-deploy" in script
    for forbidden in ("eval ", "podman ", "bash -c", "sh -c"):
        assert forbidden not in "\n".join(_code(HELPER)), forbidden


def test_the_executor_is_installed_and_its_timer_listed():
    install = (ROOT / "deploy" / "install.sh").read_text(encoding="utf-8")

    assert '-o root -g root -m 0755 "$APP_DIR/deploy/tybot-bot-executor"' in install
    assert "tybot-bot-executor)" in install  # TIMERS 목록 — 켜는 것은 사람이 한다

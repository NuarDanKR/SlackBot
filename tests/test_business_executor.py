"""B-114 업무 코드 실행기(권한 없는 절반) — 불변 묶음·멱등·되돌리기·끄기."""
import hashlib
import io
import shutil
import tarfile

import pytest

from tybot import bot_repository
from tybot.bot_profile import BotProfileError
from tybot.console import business_executor as executor

DIGEST_1 = "sha256:" + "1" * 64
DIGEST_2 = "sha256:" + "2" * 64


@pytest.fixture
def packed(tmp_path):
    root = tmp_path / "repo"
    shutil.copytree(bot_repository.TEMPLATE, root)
    data = bot_repository.snapshot(root)
    sha = bot_repository.business_sha(bot_repository.business_files(root))
    return data, sha


class FakeRepo:
    """DB 대역. 조건부 UPDATE 를 흉내 낸다 — building 인 빌드만 끝난다."""

    def __init__(self, data=b"", sha=""):
        self.builds = {}
        if data:
            self.builds[7] = {"id": 7, "bot_key": "example-bot", "revision": 1, "version": "0.1.0",
                              "business_sha256": sha, "snapshot": data,
                              "snapshot_sha256": hashlib.sha256(data).hexdigest(),
                              "state": "queued", "digest": ""}
        self.active = 0
        self.enabled = True
        self.runtime = {"state": "pending", "deployed": (0, "")}
        self.deploy_requests = []

    def expire_builds(self):
        return 0

    def claim_builds(self, limit):
        out = []
        for row in self.builds.values():
            if row["state"] == "queued" and len(out) < limit:
                row["state"] = "building"
                out.append(dict(row))
        return out

    def finish_build(self, build_id, *, digest, code):
        row = self.builds[build_id]
        if row["state"] != "building":
            return False
        row["state"], row["digest"], row["code"] = ("built" if digest else "build_failed",
                                                    digest, code)
        return True

    def desired(self):
        row = next((b for b in self.builds.values()
                    if b["revision"] == self.active and b["state"] == "built"), None)
        return [{"bot_key": "example-bot", "enabled": self.enabled, "revision": self.active,
                 "image_digest": row["digest"] if row else None,
                 "business_sha256": row["business_sha256"] if row else None,
                 "version": row["version"] if row else None}]

    def prepare_deploy(self, key, *, revision, digest):
        if self.runtime["state"] == "running" and self.runtime["deployed"] == (revision, digest):
            return ""
        self.deploy_requests.append((revision, digest))
        self.runtime["state"] = "deploying"
        return "fake-secret"

    def finish_deploy(self, key, *, revision, status, digest, code):
        if status == "running":
            self.runtime = {"state": "running", "deployed": (revision, digest)}
        elif status == "stopped":
            self.runtime = {"state": "stopped" if self.enabled else "disabled", "deployed": (0, "")}
        else:
            self.runtime["state"] = "failed"
        return True


def results(spool, text):
    path = spool / "results-1"
    path.write_text(text, encoding="ascii")
    return path


def test_build_is_staged_from_the_immutable_snapshot_once(tmp_path, packed):
    data, sha = packed
    repo, spool = FakeRepo(data, sha), tmp_path / "spool"
    summary = executor.prepare(repo, spool)
    assert summary["claimed"] == 1
    job = (spool / "build-7.job").read_text(encoding="ascii")
    assert f"sha={sha}\n" in job and "dir=bsrc-7\n" in job and "version=0.1.0\n" in job
    assert (spool / "bsrc-7" / "business" / "handler.py").is_file()
    # 두 번째 차례는 같은 빌드를 다시 집지 않는다.
    assert executor.prepare(repo, spool)["claimed"] == 0


def test_build_results_are_idempotent(tmp_path, packed):
    data, sha = packed
    repo, spool = FakeRepo(data, sha), tmp_path / "spool"
    executor.prepare(repo, spool)
    line = f"build 7 built {DIGEST_1}\n"
    assert executor.record(results(spool, line), repo, spool=spool) == 1
    assert executor.record(results(spool, line), repo, spool=spool) == 0
    assert repo.builds[7]["state"] == "built" and repo.builds[7]["digest"] == DIGEST_1
    assert (spool / "last-run").exists()
    assert executor.executor_ready(spool)


def test_tampered_snapshot_is_rejected_before_any_build(tmp_path, packed):
    data, _sha = packed
    repo = FakeRepo(data, "e" * 64)  # 승인 화면의 해시와 묶음이 다르다
    assert executor.prepare(repo, tmp_path / "spool")["rejected"] == 1
    assert repo.builds[7]["state"] == "build_failed"
    assert repo.builds[7]["code"] == "repository-source-hash-mismatch"
    assert not (tmp_path / "spool" / "build-7.job").exists()


def test_snapshot_cannot_escape_its_directory(tmp_path):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as tar:
        info = tarfile.TarInfo("business/../../escape.py")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    with pytest.raises(BotProfileError, match="business-files-invalid"):
        bot_repository.extract_snapshot(output.getvalue(), tmp_path / "out")
    assert not (tmp_path / "escape.py").exists()


def test_only_the_approved_build_is_deployed_and_rollback_follows_the_active_revision(
        tmp_path, packed):
    data, sha = packed
    repo, spool = FakeRepo(data, sha), tmp_path / "spool"
    repo.builds[7].update(state="built", digest=DIGEST_1)
    repo.builds[8] = {**repo.builds[7], "id": 8, "revision": 2, "version": "0.2.0",
                      "digest": DIGEST_2}
    # 승인 전: 멈춤 줄만.
    executor.prepare(repo, spool)
    assert (spool / "desired").read_text(encoding="ascii") == "example-bot - 0 - -\n"
    # 판 2 승인 → 판 2 digest 배포, 서명 키 한 부.
    repo.active = 2
    executor.prepare(repo, spool)
    assert (spool / "desired").read_text(encoding="ascii") == (
        f"example-bot {DIGEST_2} 2 {sha} 0.2.0\n")
    assert (spool / "tsecret-example-bot").read_text(encoding="ascii") == "fake-secret"
    executor.record(results(spool, f"deploy example-bot 2 running {DIGEST_2}\n"), repo, spool=spool)
    assert repo.runtime == {"state": "running", "deployed": (2, DIGEST_2)}
    # 이미 그대로면 다시 배포 요청하지 않는다.
    executor.prepare(repo, spool)
    assert repo.deploy_requests == [(2, DIGEST_2)]
    # 되돌리기(판 1) → 판 1 digest 로.
    repo.active = 1
    executor.prepare(repo, spool)
    assert repo.deploy_requests[-1] == (1, DIGEST_1)
    assert f"example-bot {DIGEST_1} 1 " in (spool / "desired").read_text(encoding="ascii")


def test_disable_stops_the_container(tmp_path, packed):
    data, sha = packed
    repo, spool = FakeRepo(data, sha), tmp_path / "spool"
    repo.builds[7].update(state="built", digest=DIGEST_1)
    repo.active, repo.enabled = 1, False
    executor.prepare(repo, spool)
    assert (spool / "desired").read_text(encoding="ascii") == "example-bot - 0 - -\n"
    executor.record(results(spool, "deploy example-bot 0 stopped\n"), repo, spool=spool)
    assert repo.runtime["state"] == "disabled"


def test_malformed_result_lines_are_dropped():
    rows = executor.parse_results(
        f"build 7 built {DIGEST_1}\nbuild 7 built sha256:zz\ndeploy Bad 1 running -\n"
        "rm -rf /\ndeploy example-bot 3 failed - health-failed\n")
    assert [r.get("build_id") or r.get("key") for r in rows] == ["7", "example-bot"]
    assert rows[1]["deploy_code"] == "health-failed"


def test_job_values_are_validated():
    with pytest.raises(ValueError):
        executor.write_job(None, "build-1", {"action": "build", "key": "x;rm"})

"""봇 배포 실행기 — 봇 등록 3단계의 **권한 없는 절반**.

설계: `docs/design/bot-registration.md` §3단계 (2026-12-02 오너 결정)

## 왜 둘로 나누나

    root 셸 도우미 (deploy/tybot-bot-executor, 1분마다)
      ├─ runuser -u tybot -- python -m tybot.console.bot_executor prepare
      │     DB 를 읽고 Git 을 가져와 검사한 뒤, **작업 지시 파일**만 spool 에 쓴다
      ├─ 지시 파일을 검증하고 고정 helper 를 정해진 인자로 부른다
      │     tybot-specialist-build <key> <dir> · tybot-specialist-deploy stage|reconcile|disable
      └─ runuser -u tybot -- python -m tybot.console.bot_executor record <결과 파일>

DB·Fernet 키·Git 은 `tybot` 이 다루고, Podman·systemd 는 root 가 다룬다. root 는
`tybot` 이 쓸 수 있는 코드를 root 로 실행하지 않는다 — 실행하면 콘솔 프로세스 하나가
뚫리는 것이 곧 root 가 된다. 지시 파일은 root 쪽에서 **신뢰하지 않는 입력**으로 다시
검사한다.

## 이 모듈이 하지 않는 것

- Podman·systemd 를 부르지 않는다
- 저장소 코드를 실행하지 않는다. `git clone` 은 체크아웃만 한다(훅 끔, 서브모듈 안 받음)
- 이미 돌고 있는 다른 전문 봇(Hermes 등)을 건드리지 않는다 — **콘솔에서 등록한 봇만** 본다
"""
from __future__ import annotations

import argparse
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import specialist_runtime_store as store
from .specialist_source import (
    FORBIDDEN_DIRS,
    FORBIDDEN_NAMES,
    FORBIDDEN_SUFFIXES,
    MANIFEST_NAME,
    MAX_ENTRIES,
    MAX_UNCOMPRESSED_BYTES,
    PYTHON_REQUIREMENTS,
    SourceError,
    check_python_requirements,
    parse_manifest,
)
from .workspace_store import _connect, _fernet

log = logging.getLogger("tybot.console.bot_executor")

DEFAULT_SPOOL = "/var/lib/tybot/bot-executor"
#: 실행기가 최근에 돌았다고 보는 시간. 화면의 「실행기 동작 중」 기준이다.
HEARTBEAT_FRESH_SECONDS = 5 * 60
#: 한 번에 가져올 제출물 수. 빌드 한 번이 몇 분이라 많이 잡으면 타이머가 겹친다.
BATCH = 3

KEY_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
OWNER_REPO_RE = re.compile(r"^https://github\.com/([A-Za-z0-9][A-Za-z0-9._-]*)/([A-Za-z0-9][A-Za-z0-9._-]*)$")

#: GitHub 의 SSH 호스트 키(ed25519). **고정한다** — 처음 본 키를 믿으면(TOFU) 첫 연결을
#: 가로챈 쪽이 우리 읽기 열쇠로 남의 코드를 내려준다. GitHub 가 키를 바꾸면 여기를 고친다:
#: https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints
GITHUB_KNOWN_HOST = (
    "github.com ssh-ed25519 "
    "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
)


class ExecutorError(RuntimeError):
    """제출물을 받을 수 없다. `code` 는 화면에 나가는 짧은 오류 코드다."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code


def spool_dir() -> Path:
    return Path(os.environ.get("TYBOT_BOT_SPOOL", DEFAULT_SPOOL))


def heartbeat_age(spool: Path | None = None) -> float | None:
    """마지막 실행 뒤 몇 초. 한 번도 안 돌았으면 None."""
    path = (spool or spool_dir()) / "last-run"
    try:
        return max(0.0, time.time() - path.stat().st_mtime)
    except OSError:
        return None


def executor_ready(spool: Path | None = None) -> bool:
    age = heartbeat_age(spool)
    return age is not None and age <= HEARTBEAT_FRESH_SECONDS


# --- 가져오기 ---------------------------------------------------------------------

def _git_env(home: str, ssh_command: str = "") -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": home,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        "LANG": "C.UTF-8",
    }
    for key in ("HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy"):
        if value := os.environ.get(key):
            env[key] = value
    if ssh_command:
        env["GIT_SSH_COMMAND"] = ssh_command
    return env


def clone_tag(
    repository_url: str,
    tag: str,
    dest: Path,
    *,
    private_key: bytes | None = None,
    run: Callable = subprocess.run,
    require_tag: bool = False,
) -> str:
    """태그 하나를 `dest` 로 가져오고 **커밋 SHA** 를 돌려준다. `.git` 은 지운다."""
    match = OWNER_REPO_RE.fullmatch(repository_url)
    if not match:
        raise ExecutorError("repository-invalid")
    owner, repo = match.groups()
    with tempfile.TemporaryDirectory(prefix="tybot-git-") as home:
        ssh = ""
        url = f"https://github.com/{owner}/{repo}.git"
        if private_key is not None:
            key_path = Path(home) / "deploy_key"
            hosts = Path(home) / "known_hosts"
            fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(private_key)
            hosts.write_text(GITHUB_KNOWN_HOST + "\n", encoding="ascii")
            ssh = (
                f"ssh -i {key_path} -o IdentitiesOnly=yes -o BatchMode=yes"
                f" -o StrictHostKeyChecking=yes -o UserKnownHostsFile={hosts}"
                " -o GlobalKnownHostsFile=/dev/null"
            )
            url = f"git@github.com:{owner}/{repo}.git"
        env = _git_env(home, ssh)
        base = ["git", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
                "-c", "protocol.file.allow=never", "-c", "core.fsmonitor=false"]
        result = run(
            [*base, "clone", "--quiet", "--depth", "1", "--branch", tag,
             "--no-recurse-submodules", "--single-branch", url, str(dest)],
            env=env, capture_output=True, text=True, timeout=180, check=False,
        )
        if result.returncode != 0:
            raise ExecutorError("fetch-failed", (result.stderr or "").strip()[-300:])
        if require_tag:
            tag_ref = run(
                [*base, "-C", str(dest), "rev-parse", "--verify",
                 f"refs/tags/{tag}^{{commit}}"],
                env=env, capture_output=True, text=True, timeout=30, check=False,
            )
            if tag_ref.returncode != 0:
                raise ExecutorError("tag-required")
        head = run(
            [*base, "-C", str(dest), "rev-parse", "HEAD^{commit}"],
            env=env, capture_output=True, text=True, timeout=30, check=False,
        )
        commit = (head.stdout or "").strip()
        if head.returncode != 0 or not COMMIT_RE.fullmatch(commit):
            raise ExecutorError("commit-unknown")
        if require_tag and (tag_ref.stdout or "").strip() != commit:
            raise ExecutorError("tag-commit-mismatch")
    shutil.rmtree(dest / ".git", ignore_errors=True)
    return commit


def check_tree(root: Path) -> None:
    """가져온 트리 검사. ZIP 검역(`specialist_source.inspect_zip`)과 같은 기준이다."""
    if (root / ".gitmodules").exists():
        raise ExecutorError("submodule-denied")
    total = 0
    for entries, path in enumerate(root.rglob("*"), start=1):
        if entries > MAX_ENTRIES:
            raise ExecutorError("too-many-files")
        if path.is_symlink():
            # 링크를 따라가면 빌드가 저장소 밖(호스트)의 파일을 읽는다.
            raise ExecutorError("symlink-denied")
        rel = path.relative_to(root)
        if any(part in FORBIDDEN_DIRS for part in rel.parts):
            raise ExecutorError("forbidden-file")
        name = path.name
        if name in FORBIDDEN_NAMES or name.lower().endswith(FORBIDDEN_SUFFIXES) \
                or name == ".env" or name.startswith(".env."):
            raise ExecutorError("forbidden-file")
        if path.is_file():
            total += path.stat().st_size
            if total > MAX_UNCOMPRESSED_BYTES:
                raise ExecutorError("too-large")


@dataclass(frozen=True)
class Inspected:
    runtime: str
    network_profile: str
    version: str


def inspect_independent(root: Path, *, bot_key: str, tag: str) -> Inspected:
    """독립 실행 봇의 v2 매니페스트. key·버전이 등록·태그와 맞아야 한다."""
    manifest_path = root / MANIFEST_NAME
    if not manifest_path.is_file():
        raise ExecutorError("manifest-missing")
    try:
        manifest = parse_manifest(manifest_path.read_bytes())
    except SourceError as exc:
        raise ExecutorError("manifest-invalid", str(exc)) from exc
    if manifest.key != bot_key:
        raise ExecutorError("manifest-key-mismatch")
    if tag.removeprefix("v") != manifest.version:
        # 태그와 매니페스트 버전이 다르면 승인한 버전과 응답 버전이 갈린다.
        raise ExecutorError("version-mismatch")
    if manifest.runtime == "python312":
        requirements = root / PYTHON_REQUIREMENTS
        if requirements.is_file():
            try:
                check_python_requirements(requirements.read_bytes())
            except SourceError as exc:
                raise ExecutorError("requirements-invalid", str(exc)) from exc
    elif not (root / "package-lock.json").is_file():
        raise ExecutorError("lockfile-missing")
    return Inspected(manifest.runtime, manifest.network_profile, manifest.version)


def inspect_contract(root: Path, *, tag: str) -> None:
    """Master 종속 봇의 v1 계약. 저장소 코드를 실행하지 않고 선언된 파일만 읽는다."""
    from .specialist_git import SpecialistGitError, validate_contract

    manifest_path = root / MANIFEST_NAME
    if not manifest_path.is_file():
        raise ExecutorError("manifest-missing")

    def read(relative: str) -> bytes:
        path = (root / relative).resolve()
        if root.resolve() not in path.parents or not path.is_file():
            raise SpecialistGitError(f"계약 파일이 없습니다: {relative}")
        return path.read_bytes()

    try:
        validate_contract(manifest_path.read_bytes(), read, expected_ref=tag)
    except SpecialistGitError as exc:
        raise ExecutorError("contract-invalid", str(exc)) from exc


# --- 작업 지시 파일 ----------------------------------------------------------------
#
# 한 줄에 `이름=값`. root 쪽이 bash 로 읽고 **값마다 정규식으로 다시 검사**한다.
# JSON 을 쓰지 않는 이유: root 쪽에 파서를 들이면 그 파서가 공격면이 된다.

JOB_FIELDS = {
    "action": re.compile(r"^(build|stage)$"),
    "key": KEY_RE,
    "id": re.compile(r"^[0-9]{1,12}$"),
    "dir": re.compile(r"^src-[0-9]{1,12}$"),
    "digest": DIGEST_RE,
    "network": re.compile(r"^(none|anthropic-only)$"),
    "secret": re.compile(r"^secret-[a-z][a-z0-9-]{1,31}-[0-9]{1,12}$"),
}


def write_job(spool: Path, name: str, fields: dict[str, str]) -> Path:
    for key, value in fields.items():
        pattern = JOB_FIELDS.get(key)
        if pattern is None or not pattern.fullmatch(value):
            raise ValueError(f"작업 지시 값이 형식에 맞지 않습니다: {key}")
    path = spool / f"{name}.job"
    tmp = spool / f".{name}.job.new"
    tmp.write_text("".join(f"{k}={v}\n" for k, v in fields.items()), encoding="ascii")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    return path


RESULT_RE = re.compile(
    r"^(?P<action>build|stage) (?P<id>[0-9]{1,12}) (?P<status>[a-z_]{1,20})"
    r"(?: (?P<digest>sha256:[0-9a-f]{64}|-))?(?: (?P<sbom>[0-9a-f]{64}|-))?"
    r"(?: (?P<code>[a-z0-9-]{1,40}))?$"
)


def parse_results(text: str) -> list[dict]:
    """root 가 쓴 결과. 형식이 어긋난 줄은 **버린다**(로그만) — 추측해서 적지 않는다."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        match = RESULT_RE.fullmatch(line)
        if not match:
            log.warning("결과 줄 형식이 어긋나 버립니다")
            continue
        out.append({k: (v if v not in (None, "-") else "") for k, v in match.groupdict().items()})
    return out


# --- DB ---------------------------------------------------------------------------

class ExecutorRepo:
    """실행기가 읽고 쓰는 것. **콘솔에서 등록한 봇만** 고른다."""

    def _rows(self, sql: str, params: tuple = ()) -> list[dict]:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]

    def pending_sources(self, limit: int) -> list[dict]:
        return self._rows(
            """
            SELECT s.id, s.specialist, s.release_ref, r.repository_url,
                   r.repository_private, r.runtime_kind
              FROM specialist_source s
              JOIN bot_registration r ON r.bot_key = s.specialist
             WHERE s.status = 'uploaded' AND s.source_type = 'git'
             ORDER BY s.id LIMIT %s
            """,
            (limit,),
        )

    def deploy_key(self, bot_key: str) -> bytes | None:
        rows = self._rows(
            "SELECT private_ciphertext FROM bot_repository_key WHERE bot_key = %s", (bot_key,),
        )
        if not rows:
            return None
        return _fernet().decrypt(bytes(rows[0]["private_ciphertext"]))

    def pending_stages(self) -> list[dict]:
        return self._rows(
            """
            SELECT d.id, d.specialist, b.image_digest, b.checks
              FROM specialist_deployment d
              JOIN specialist_build b ON b.id = d.build_id
              JOIN bot_registration r ON r.bot_key = d.specialist
             WHERE d.state = 'standby' AND d.health = 'unknown'
               AND r.runtime_kind = 'independent'
             ORDER BY d.id
            """
        )

    def desired_runtime(self) -> list[dict]:
        """등록한 독립 실행 봇마다 **지금 돌아야 하는 digest** (없으면 빈 값 = 멈춤)."""
        return self._rows(
            """
            SELECT r.bot_key, coalesce(b.image_digest, '') AS image_digest,
                   coalesce(b.checks, '[]'::jsonb) AS checks
              FROM bot_registration r
              JOIN bot_catalog c ON c.key = r.bot_key
              LEFT JOIN specialist_deployment d
                     ON d.specialist = r.bot_key AND d.state = 'active'
              LEFT JOIN specialist_build b ON b.id = d.build_id
             WHERE r.runtime_kind = 'independent'
             ORDER BY r.bot_key
            """
        )


def _network_from_checks(checks) -> str:
    for row in checks or []:
        if isinstance(row, dict) and row.get("id") == "network_profile":
            value = str(row.get("detail") or "")
            if value in ("none", "anthropic-only"):
                return value
    return "none"


# --- prepare ------------------------------------------------------------------------

def prepare(repo: ExecutorRepo, spool: Path, *, st=store, fetch=clone_tag) -> dict:
    """할 일을 찾아 지시 파일을 쓴다. 돌려주는 값은 건수 요약(로그용)."""
    spool.mkdir(mode=0o700, parents=True, exist_ok=True)
    summary = {"fetched": 0, "rejected": 0, "verified": 0, "stages": 0}

    for row in repo.pending_sources(BATCH):
        source_id = int(row["id"])
        key = str(row["specialist"])
        tag = str(row["release_ref"])
        dest = spool / f"src-{source_id}"
        shutil.rmtree(dest, ignore_errors=True)
        try:
            private = repo.deploy_key(key) if row.get("repository_private") else None
            if row.get("repository_private") and private is None:
                raise ExecutorError("deploy-key-missing")
            commit = fetch(str(row["repository_url"]), tag, dest, private_key=private)
            check_tree(dest)
            if row.get("runtime_kind") == "independent":
                found = inspect_independent(dest, bot_key=key, tag=tag)
                st.set_source_status(source_id, "source_verified", source_commit=commit)
                build_id = st.create_build(source_id=source_id, runtime=found.runtime)
                write_job(spool, f"build-{build_id}", {
                    "action": "build", "key": key, "id": str(build_id),
                    "dir": dest.name, "network": found.network_profile,
                })
                summary["fetched"] += 1
            else:
                inspect_contract(dest, tag=tag)
                st.set_source_status(source_id, "source_verified", source_commit=commit)
                shutil.rmtree(dest, ignore_errors=True)
                summary["verified"] += 1
        except ExecutorError as exc:
            log.warning("제출물 %s 거절: %s", source_id, exc.code)
            st.set_source_status(source_id, "source_rejected", error_code=exc.code)
            shutil.rmtree(dest, ignore_errors=True)
            summary["rejected"] += 1

    for row in repo.pending_stages():
        deployment_id = int(row["id"])
        key = str(row["specialist"])
        name = f"stage-{deployment_id}"
        if (spool / f"{name}.job").exists():
            continue  # 지난번 지시를 root 가 아직 처리하지 않았다
        digest = str(row["image_digest"] or "")
        if not DIGEST_RE.fullmatch(digest):
            st.set_health(deployment_id, health="error", error_code="digest-missing")
            continue
        # 배포마다 서명 키를 새로 만든다. DB 에는 암호문(Master 용), spool 에는 root 가
        # 옮겨 갈 평문 한 부(0600). root 가 옮기면 지운다.
        secret = secrets.token_hex(32)
        st.put_secret(
            specialist=key, kind="hmac",
            ciphertext=_fernet().encrypt(secret.encode()).decode("ascii"),
            mask_value=st.mask(secret), actor="bot-executor",
        )
        secret_name = f"secret-{key}-{deployment_id}"
        fd = os.open(spool / secret_name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as handle:
            handle.write(secret)
        write_job(spool, name, {
            "action": "stage", "key": key, "id": str(deployment_id), "digest": digest,
            "network": _network_from_checks(row.get("checks")), "secret": secret_name,
        })
        summary["stages"] += 1

    # 지금 돌아야 하는 것. root 가 이 목록으로 reconcile/disable 한다.
    lines = []
    for row in repo.desired_runtime():
        key = str(row["bot_key"])
        digest = str(row.get("image_digest") or "")
        if not KEY_RE.fullmatch(key) or (digest and not DIGEST_RE.fullmatch(digest)):
            continue
        lines.append(f"{key} {digest or '-'} {_network_from_checks(row.get('checks'))}\n")
    tmp = spool / ".desired.new"
    tmp.write_text("".join(lines), encoding="ascii")
    tmp.replace(spool / "desired")
    return summary


# --- record -------------------------------------------------------------------------

def record(results_path: Path, *, st=store, spool: Path | None = None) -> int:
    """root 가 쓴 결과를 DB 에 옮긴다. 옮긴 건수."""
    rows = parse_results(results_path.read_text(encoding="ascii", errors="replace"))
    done = 0
    for row in rows:
        item_id = int(row["id"])
        try:
            if row["action"] == "build":
                if row["status"] == "image_ready" and row["digest"]:
                    checks = [{"id": "network_profile", "state": "pass",
                               "detail": row["code"] or "none"}]
                    st.finish_build(item_id, status="image_ready", image_digest=row["digest"],
                                    sbom_sha256=row["sbom"], checks=checks)
                else:
                    st.finish_build(item_id, status="build_failed",
                                    error_code=row["code"] or "build-failed")
            else:
                if row["status"] == "ok":
                    st.set_health(item_id, health="ok")
                else:
                    st.set_health(item_id, health="error", error_code=row["code"] or "smoke-failed")
            done += 1
        except store.RuntimeStoreError as exc:
            log.warning("결과 %s %s 를 기록하지 못했습니다: %s", row["action"], item_id, exc)
    results_path.unlink(missing_ok=True)
    heartbeat = (spool or spool_dir()) / "last-run"
    heartbeat.touch()
    return done


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tybot.console.bot_executor")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("prepare")
    rec = sub.add_parser("record")
    rec.add_argument("results")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    spool = spool_dir()
    if args.command == "prepare":
        summary = prepare(ExecutorRepo(), spool)
        log.info("prepare %s", summary)
        return 0
    path = Path(args.results).resolve()
    if path.parent != spool.resolve():
        log.error("결과 파일은 spool 안에 있어야 합니다")
        return 2
    log.info("record %d", record(path, spool=spool))
    return 0


if __name__ == "__main__":
    sys.exit(main())

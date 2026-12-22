"""B-114 업무 코드 실행기 — **권한 없는 절반**(tybot 권한).

root helper(`deploy/tybot-business-executor`, 1분마다)가 runuser 로 부른다. 구조는 B-104
실행기(`bot_executor`)와 같다 — DB·Fernet 은 여기, Podman·systemd 는 고정 root helper.

    prepare   빌드 대기 판을 한 번에 BATCH 건 집어, 제출 때 검역해 저장한 **불변 소스 묶음**을
              spool 에 풀고 지시 파일을 쓴다. 적용 판·켬/끔으로 `desired` 목록을 쓴다.
    record    root 가 쓴 결과 줄을 DB 에 옮긴다. 같은 결과를 두 번 옮겨도 상태는 한 번만 바뀐다.

Git 을 다시 가져오지 않는다 — 태그는 옮겨질 수 있다. 빌드하는 것은 검역한 바로 그 묶음이다.
DB 값은 지시 파일·desired 에 **정규식을 통과한 값만** 들어가고, root 쪽이 한 번 더 검사한다.
"""
from __future__ import annotations

import argparse
import hashlib
import logging
import os
import re
import secrets
import shutil
import sys
import tarfile
import time
from pathlib import Path

from .. import bot_profile_store as profile_store
from ..bot_profile import BotProfileError
from ..bot_repository import business_files, business_sha, extract_snapshot

log = logging.getLogger("tybot.console.business_executor")

DEFAULT_SPOOL = "/var/lib/tybot/business-executor"
HEARTBEAT_FRESH_SECONDS = 5 * 60
#: 한 번에 집는 빌드 수. 빌드 한 번이 몇 분이라 많이 잡으면 타이머가 겹친다.
BATCH = 2
MAX_ATTEMPTS = 3
#: building 으로 이만큼 머물면 root 쪽이 죽은 것으로 보고 실패 처리한다.
BUILD_STALE_MINUTES = 120

KEY_RE = re.compile(r"^[a-z][a-z0-9-]{1,31}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
JOB_FIELDS = {
    "action": re.compile(r"^build$"),
    "key": KEY_RE,
    "id": re.compile(r"^[0-9]{1,12}$"),
    "dir": re.compile(r"^bsrc-[0-9]{1,12}$"),
    "version": VERSION_RE,
    "sha": SHA_RE,
}
RESULT_RE = re.compile(
    r"^(?:build (?P<build_id>[0-9]{1,12}) (?P<build_status>built|failed)"
    r" (?P<digest>sha256:[0-9a-f]{64}|-)(?: (?P<build_code>[a-z0-9-]{1,40}))?"
    r"|deploy (?P<key>[a-z][a-z0-9-]{1,31}) (?P<revision>[0-9]{1,9})"
    r" (?P<deploy_status>running|failed|stopped)(?: (?P<deployed>sha256:[0-9a-f]{64}|-))?"
    r"(?: (?P<deploy_code>[a-z0-9-]{1,40}))?)$"
)


def spool_dir() -> Path:
    return Path(os.environ.get("TYBOT_BUSINESS_SPOOL", DEFAULT_SPOOL))


def executor_ready(spool: Path | None = None) -> bool:
    """실행기가 최근에 돌았나. 화면의 「실행기 동작 중」 기준이다."""
    try:
        age = time.time() - ((spool or spool_dir()) / "last-run").stat().st_mtime
    except OSError:
        return False
    return 0 <= age <= HEARTBEAT_FRESH_SECONDS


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


def write_secret(spool: Path, key: str, secret: str) -> Path:
    """root 가 옮겨 갈 서명 키 평문 한 부(0600). root 가 옮기면 지운다."""
    path = spool / f"tsecret-{key}"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(secret)
    return path


def parse_results(text: str) -> list[dict]:
    """root 가 쓴 결과. 형식이 어긋난 줄은 **버린다** — 추측해서 적지 않는다."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        match = RESULT_RE.fullmatch(line)
        if not match:
            log.warning("결과 줄 형식이 어긋나 버립니다")
            continue
        out.append({k: v for k, v in match.groupdict().items() if v not in (None, "-")})
    return out


class BusinessRepo:
    """실행기가 읽고 쓰는 DB. 상태 전이는 **조건부 UPDATE** 라 같은 결과를 두 번 옮겨도 안전하다."""

    def expire_builds(self) -> int:
        with profile_store._Conn(None) as c, c.transaction():
            rows = c.execute(
                "UPDATE bot_business_build SET state='build_failed', error_code='build-timeout',"
                " updated_at=now() WHERE state='building'"
                " AND updated_at < now() - make_interval(mins => %s) RETURNING id",
                (BUILD_STALE_MINUTES,),
            ).fetchall()
        return len(rows)

    def claim_builds(self, limit: int) -> list[dict]:
        """queued → building. 다른 실행기와 겹쳐도 한 건은 한 번만 집힌다(SKIP LOCKED)."""
        with profile_store._Conn(None) as c, c.transaction():
            rows = c.execute(
                "UPDATE bot_business_build SET state=%s, attempts=attempts+1, error_code=NULL,"
                " updated_at=now() WHERE id IN (SELECT id FROM bot_business_build"
                " WHERE state=%s AND attempts < %s ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED)"
                " RETURNING id, bot_key, revision, version, business_sha256, snapshot,"
                " snapshot_sha256",
                ("building", "queued", MAX_ATTEMPTS, int(limit)),
            ).fetchall()
        return [dict(r) for r in rows]

    def finish_build(self, build_id: int, *, digest: str, code: str) -> bool:
        """building 인 것만 끝낸다. 이미 끝난 빌드의 결과를 다시 옮기면 False."""
        with profile_store._Conn(None) as c, c.transaction():
            row = c.execute(
                "UPDATE bot_business_build SET state=%s, image_digest=%s, error_code=%s,"
                " updated_at=now() WHERE id=%s AND state=%s RETURNING id",
                ("built" if digest else "build_failed", digest or None,
                 None if digest else (code or "build-failed"), int(build_id), "building"),
            ).fetchone()
        return row is not None

    def desired(self) -> list[dict]:
        """업무 코드 빌드가 있는 봇마다: 적용 판의 **빌드된** digest 와 켬/끔."""
        with profile_store._Conn(None) as c:
            rows = c.execute(
                "SELECT k.bot_key, coalesce(r.enabled, true) AS enabled,"
                " coalesce(o.active_revision, 0) AS revision, b.image_digest,"
                " b.business_sha256, b.version"
                " FROM (SELECT DISTINCT bot_key FROM bot_business_build) k"
                " LEFT JOIN bot_profile_rollout o ON o.bot_key = k.bot_key"
                " LEFT JOIN bot_business_build b ON b.bot_key = k.bot_key"
                " AND b.revision = o.active_revision AND b.state = %s"
                " LEFT JOIN bot_business_runtime r ON r.bot_key = k.bot_key"
                " ORDER BY k.bot_key",
                ("built",),
            ).fetchall()
        return [dict(r) for r in rows]

    def prepare_deploy(self, key: str, *, revision: int, digest: str) -> str:
        """배포가 필요하면 deploying 으로 두고 서명 키 평문을 돌려준다. 이미 그대로면 빈 값."""
        from .workspace_store import _fernet

        with profile_store._Conn(None) as c, c.transaction():
            c.execute(
                "INSERT INTO bot_business_runtime (bot_key) VALUES (%s)"
                " ON CONFLICT (bot_key) DO NOTHING",
                (key,),
            )
            row = c.execute(
                "SELECT state, health, deployed_revision, deployed_digest, hmac_ciphertext"
                " FROM bot_business_runtime WHERE bot_key=%s FOR UPDATE",
                (key,),
            ).fetchone()
            fernet = _fernet()
            ciphertext = row["hmac_ciphertext"]
            fresh = not ciphertext
            if fresh:
                secret = secrets.token_hex(32)
                ciphertext = fernet.encrypt(secret.encode("ascii"))
            else:
                secret = fernet.decrypt(bytes(ciphertext)).decode("ascii")
            current = (
                row["state"] == "running" and row["health"] == "ok"
                and int(row["deployed_revision"] or 0) == int(revision)
                and row["deployed_digest"] == digest
            )
            if current and not fresh:
                return ""
            c.execute(
                "UPDATE bot_business_runtime SET state=%s, target_revision=%s, target_digest=%s,"
                " hmac_ciphertext=%s, updated_at=now() WHERE bot_key=%s",
                ("deploying", int(revision), digest, ciphertext, key),
            )
        return secret

    def finish_deploy(self, key: str, *, revision: int, status: str, digest: str,
                      code: str) -> bool:
        with profile_store._Conn(None) as c, c.transaction():
            if status == "running":
                row = c.execute(
                    "UPDATE bot_business_runtime SET state=%s, health=%s, deployed_revision=%s,"
                    " deployed_digest=%s, error_code=NULL, checked_at=now()"
                    " WHERE bot_key=%s AND enabled AND target_digest=%s RETURNING bot_key",
                    ("running", "ok", int(revision), digest, key, digest),
                ).fetchone()
            elif status == "failed":
                row = c.execute(
                    "UPDATE bot_business_runtime SET state=%s, health=%s, error_code=%s,"
                    " checked_at=now() WHERE bot_key=%s AND enabled RETURNING bot_key",
                    ("failed", "error", code or "deploy-failed", key),
                ).fetchone()
            else:
                row = c.execute(
                    "UPDATE bot_business_runtime SET state=CASE WHEN enabled THEN %s ELSE %s END,"
                    " health=%s, deployed_revision=0, deployed_digest=NULL, checked_at=now()"
                    " WHERE bot_key=%s RETURNING bot_key",
                    ("stopped", "disabled", "unknown", key),
                ).fetchone()
        return row is not None


def _stage_build(repo, spool: Path, row: dict) -> bool:
    build_id, key = int(row["id"]), str(row["bot_key"])
    dest = spool / f"bsrc-{build_id}"
    shutil.rmtree(dest, ignore_errors=True)
    try:
        data = bytes(row["snapshot"])
        if hashlib.sha256(data).hexdigest() != row["snapshot_sha256"]:
            raise BotProfileError("business-files-invalid")
        extract_snapshot(data, dest)
        # 묶음 안의 업무 코드가 승인 화면에 보인 해시와 같은지 다시 본다.
        if business_sha(business_files(dest)) != row["business_sha256"]:
            raise BotProfileError("repository-source-hash-mismatch")
        write_job(spool, f"build-{build_id}", {
            "action": "build", "key": key, "id": str(build_id), "dir": dest.name,
            "version": str(row["version"]), "sha": str(row["business_sha256"]),
        })
        return True
    except (BotProfileError, OSError, ValueError, tarfile.TarError) as exc:
        code = getattr(exc, "code", "business-files-invalid")
        log.warning("업무 코드 빌드 %s 거절: %s", build_id, code)
        repo.finish_build(build_id, digest="", code=code)
        shutil.rmtree(dest, ignore_errors=True)
        return False


def prepare(repo, spool: Path) -> dict:
    """할 일을 찾아 지시 파일·desired 를 쓴다. 돌려주는 값은 건수 요약(로그용)."""
    spool.mkdir(mode=0o700, parents=True, exist_ok=True)
    summary = {"expired": repo.expire_builds(), "claimed": 0, "rejected": 0, "deploys": 0}
    for row in repo.claim_builds(BATCH):
        summary["claimed" if _stage_build(repo, spool, row) else "rejected"] += 1

    # 지금 돌아야 하는 것: "<key> <digest> <revision> <sha> <version>" 또는 "<key> - 0 - -"(멈춤).
    lines = []
    for row in repo.desired():
        key = str(row["bot_key"])
        if not KEY_RE.fullmatch(key):
            continue
        digest = str(row.get("image_digest") or "")
        revision = int(row.get("revision") or 0)
        sha = str(row.get("business_sha256") or "")
        version = str(row.get("version") or "")
        if not (row.get("enabled", True) and revision and DIGEST_RE.fullmatch(digest)
                and SHA_RE.fullmatch(sha) and VERSION_RE.fullmatch(version)):
            lines.append(f"{key} - 0 - -\n")
            continue
        secret = repo.prepare_deploy(key, revision=revision, digest=digest)
        if secret:
            write_secret(spool, key, secret)
            summary["deploys"] += 1
        lines.append(f"{key} {digest} {revision} {sha} {version}\n")
    tmp = spool / ".desired.new"
    tmp.write_text("".join(lines), encoding="ascii")
    tmp.replace(spool / "desired")
    return summary


def record(results_path: Path, repo, *, spool: Path | None = None) -> int:
    """root 가 쓴 결과를 DB 에 옮긴다. 실제로 상태를 바꾼 건수."""
    rows = parse_results(results_path.read_text(encoding="ascii", errors="replace"))
    done = 0
    for row in rows:
        try:
            if "build_id" in row:
                built = row["build_status"] == "built" and "digest" in row
                changed = repo.finish_build(
                    int(row["build_id"]), digest=row["digest"] if built else "",
                    code="" if built else row.get("build_code", "build-failed"),
                )
            else:
                changed = repo.finish_deploy(
                    row["key"], revision=int(row["revision"]), status=row["deploy_status"],
                    digest=row.get("deployed", ""), code=row.get("deploy_code", ""),
                )
            done += int(bool(changed))
        except profile_store.StoreUnavailable as exc:
            log.warning("결과를 기록하지 못했습니다: %s", exc.reason)
    results_path.unlink(missing_ok=True)
    ((spool or spool_dir()) / "last-run").touch()
    return done


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tybot.console.business_executor")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("prepare")
    rec = sub.add_parser("record")
    rec.add_argument("results")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    from ..envfile import load_env_file

    load_env_file()
    spool = spool_dir()
    if args.command == "prepare":
        log.info("prepare %s", prepare(BusinessRepo(), spool))
        return 0
    path = Path(args.results).resolve()
    if path.parent != spool.resolve():
        log.error("결과 파일은 spool 안에 있어야 합니다")
        return 2
    log.info("record %d", record(path, BusinessRepo(), spool=spool))
    return 0


if __name__ == "__main__":
    sys.exit(main())

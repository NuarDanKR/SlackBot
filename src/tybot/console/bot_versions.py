"""봇 버전 제출과 비공개 저장소 읽기 열쇠 — 봇 등록 2단계.

설계: `docs/design/bot-registration.md` §2단계 (2026-12-02 오너 결정)

## 누가 하나

**관리자, 또는 그 봇의 담당 개발자.** 남의 봇에 버전을 넣을 수 있으면, 승인 전이라도
남의 이름으로 빌드 대기열에 코드를 올릴 수 있다.

## 저장소 주소를 받지 않는다

버전 제출은 **태그만** 받는다. 주소는 등록할 때 정한 것을 쓴다. 제출 때마다 주소를
받으면, 등록·승인한 저장소와 실제로 빌드하는 저장소가 달라질 수 있다.

## 여기서 하지 않는 것

- **가져오거나 빌드하지 않는다.** 제출은 `specialist_source` 한 행이다. 실제 가져오기·
  빌드는 3단계의 root helper 가 한다. 그래서 화면은 「제출됨 · 처리 대기」 로만 말한다
- **개인 키를 돌려주지 않는다.** 복호화 함수가 이 파일에 없다
"""
from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from typing import Protocol

from . import specialist_runtime_store as runtime_store
from .bot_admin import Actor, BotAdminRefused
from .specialist_source import SourceError, validate_git_source
from .workspace_store import _connect, _fernet

SUBJECT = "bot_registration"


class VersionRepo(Protocol):
    def registration(self, bot_key: str) -> dict | None: ...
    def registrations_for(self, developer_email: str) -> list[dict]: ...
    def deploy_key(self, bot_key: str) -> dict | None: ...
    def save_deploy_key(self, row: dict) -> None: ...
    def add_audit(self, row: dict) -> None: ...


@dataclass(frozen=True)
class Viewer:
    email: str
    is_admin: bool


def _registration(repo: VersionRepo, bot_key: str) -> dict:
    row = repo.registration(bot_key)
    if row is None:
        raise BotAdminRefused(f"콘솔에서 등록한 봇이 아닙니다: {bot_key}")
    return row


def require_owner(viewer: Viewer, registration: dict) -> None:
    """관리자이거나 그 봇의 담당 개발자여야 한다."""
    if viewer.is_admin:
        return
    if viewer.email.strip().lower() != str(registration.get("developer_email") or "").lower():
        raise PermissionError("이 봇의 담당 개발자만 다룰 수 있습니다.")


# --- 읽기 열쇠 -------------------------------------------------------------------

def _generate_keypair(comment: str) -> tuple[str, str, bytes]:
    """`(공개 키, 지문, 개인 키 OpenSSH 바이트)`. ed25519 — 짧고, 옛 알고리즘 협상이 없다."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    )
    public_raw = key.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH,
    ).decode("ascii")
    blob = base64.b64decode(public_raw.split()[1])
    fingerprint = "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")
    return f"{public_raw} {comment}", fingerprint, private


def _key_view(row: dict | None) -> dict | None:
    if row is None:
        return None
    return {
        "publicKey": row.get("public_key") or "",
        "fingerprint": row.get("fingerprint") or "",
        "createdBy": row.get("created_by") or "",
        "createdAt": row.get("created_at"),
    }


def issue_deploy_key(bot_key: str, *, viewer: Viewer, actor: Actor, repo: VersionRepo) -> dict:
    """읽기 열쇠를 만들거나 바꾼다. **공개 키만 돌려준다.**"""
    registration = _registration(repo, bot_key)
    require_owner(viewer, registration)
    if not registration.get("repository_private"):
        raise BotAdminRefused(
            "공개 저장소는 읽기 열쇠가 필요 없습니다. 비공개 저장소일 때만 만듭니다."
        )
    previous = repo.deploy_key(bot_key)
    public_key, fingerprint, private = _generate_keypair(f"tybot-{bot_key}")
    repo.save_deploy_key({
        "bot_key": bot_key, "public_key": public_key, "fingerprint": fingerprint,
        "private_ciphertext": _fernet().encrypt(private), "created_by": actor.name,
    })
    repo.add_audit({
        "actor": actor.name, "subject": SUBJECT, "workspace": "",
        "field": f"bot.{bot_key}.deploy_key",
        "old_value": (previous or {}).get("fingerprint") or "",
        "new_value": fingerprint, "reason": actor.reason,
    })
    return {
        "deployKey": _key_view(repo.deploy_key(bot_key)),
        "replacedFingerprint": (previous or {}).get("fingerprint") or "",
    }


# --- 버전 ---------------------------------------------------------------------

def submit_version(
    bot_key: str, release_ref: str, *, viewer: Viewer, actor: Actor, repo: VersionRepo,
    store=runtime_store,
) -> dict:
    """태그 하나를 제출한다. **가져오지도 빌드하지도 않는다.**"""
    registration = _registration(repo, bot_key)
    require_owner(viewer, registration)
    try:
        url, ref = validate_git_source(str(registration["repository_url"]), release_ref)
    except SourceError as exc:
        raise BotAdminRefused(str(exc)) from exc
    if registration.get("repository_private") and repo.deploy_key(bot_key) is None:
        raise BotAdminRefused(
            "비공개 저장소입니다. 읽기 열쇠를 먼저 만들고 GitHub 저장소의 Deploy key 로 등록하세요."
        )
    if not store.is_ready():
        raise BotAdminRefused("실행형 런타임 스키마가 아직 적용되지 않았습니다.")
    if any(str(row.get("release_ref")) == ref for row in store.list_sources(bot_key)):
        # 같은 태그를 두 번 받으면 빌드가 두 번 돌고, 어느 쪽을 승인했는지 갈린다.
        raise BotAdminRefused(f"이미 제출한 버전입니다: {ref}. 고쳤다면 새 태그를 붙이세요.")
    source_id = store.create_source(
        specialist=bot_key, source_type="git", submitted_by=actor.name,
        repository_url=url, release_ref=ref,
    )
    repo.add_audit({
        "actor": actor.name, "subject": SUBJECT, "workspace": "",
        "field": f"bot.{bot_key}.version", "old_value": "", "new_value": ref,
        "reason": actor.reason,
    })
    return {"sourceId": source_id, "releaseRef": ref}


def versions(bot_key: str, *, viewer: Viewer, repo: VersionRepo, store=runtime_store) -> dict:
    """한 봇의 제출·빌드·배포 기록과 읽기 열쇠(공개 키만)."""
    registration = _registration(repo, bot_key)
    require_owner(viewer, registration)
    ready = store.is_ready()
    return {
        "botKey": bot_key,
        "runtimeKind": registration.get("runtime_kind"),
        "repositoryUrl": registration.get("repository_url") or "",
        "repositoryPrivate": bool(registration.get("repository_private")),
        "deployKey": _key_view(repo.deploy_key(bot_key)),
        "runtimeReady": ready,
        # 3단계(가져오기·빌드 실행기)가 붙기 전까지 제출물은 대기에 머문다.
        # 화면이 그 사실을 말하게 서버가 같이 준다.
        "executorReady": False,
        "sources": [_source_view(r) for r in store.list_sources(bot_key)] if ready else [],
        "builds": [_build_view(r) for r in store.list_builds(bot_key)] if ready else [],
        "deployments": [_deployment_view(r) for r in store.list_deployments(bot_key)]
        if ready else [],
    }


def my_bots(viewer: Viewer, repo: VersionRepo) -> list[dict]:
    """담당 개발자로 지정된 봇들. 관리자도 **자기 것만** 본다 — 전체는 봇 목록에 있다."""
    return [
        {
            "key": str(row["bot_key"]),
            "displayName": row.get("display_name") or str(row["bot_key"]),
            "runtimeKind": row.get("runtime_kind"),
            "repositoryUrl": row.get("repository_url") or "",
            "repositoryPrivate": bool(row.get("repository_private")),
            "targetWorkspaces": list(row.get("target_workspaces") or []),
        }
        for row in repo.registrations_for(viewer.email.strip().lower())
    ]


def _source_view(row: dict) -> dict:
    return {
        "id": row.get("id"), "releaseRef": row.get("release_ref") or "",
        "sourceCommit": row.get("source_commit") or "", "status": row.get("status"),
        "errorCode": row.get("error_code") or "", "submittedBy": row.get("submitted_by") or "",
        "submittedAt": row.get("submitted_at"),
    }


def _build_view(row: dict) -> dict:
    return {
        "id": row.get("id"), "sourceId": row.get("source_id"),
        "releaseRef": row.get("release_ref") or "", "runtime": row.get("runtime") or "",
        "status": row.get("status"), "imageDigest": row.get("image_digest") or "",
        "errorCode": row.get("error_code") or "", "startedAt": row.get("started_at"),
        "finishedAt": row.get("finished_at"),
    }


def _deployment_view(row: dict) -> dict:
    return {
        "id": row.get("id"), "state": row.get("state"), "health": row.get("health"),
        "releaseRef": row.get("release_ref") or "", "imageDigest": row.get("image_digest") or "",
        "deployedBy": row.get("deployed_by") or "", "deployedAt": row.get("deployed_at"),
    }


# --- 저장소 --------------------------------------------------------------------

class PostgresVersionRepo:
    def _rows(self, sql: str, params: tuple) -> list[dict]:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(sql, params)
            return [dict(row) for row in cur.fetchall()]

    def registration(self, bot_key: str) -> dict | None:
        rows = self._rows(
            """
            SELECT r.*, c.display_name FROM bot_registration r
              JOIN bot_catalog c ON c.key = r.bot_key
             WHERE r.bot_key = %s
            """,
            (bot_key,),
        )
        return rows[0] if rows else None

    def registrations_for(self, developer_email: str) -> list[dict]:
        return self._rows(
            """
            SELECT r.*, c.display_name FROM bot_registration r
              JOIN bot_catalog c ON c.key = r.bot_key
             WHERE lower(r.developer_email) = %s AND c.state = 'active'
             ORDER BY r.bot_key
            """,
            (developer_email,),
        )

    def deploy_key(self, bot_key: str) -> dict | None:
        # **암호문을 고르지 않는다.** 고르지 않으면 실수로도 나갈 수 없다.
        rows = self._rows(
            "SELECT bot_key, public_key, fingerprint, created_by, created_at"
            "  FROM bot_repository_key WHERE bot_key = %s",
            (bot_key,),
        )
        return rows[0] if rows else None

    def save_deploy_key(self, row: dict) -> None:
        with _connect() as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO bot_repository_key
                    (bot_key, public_key, fingerprint, private_ciphertext, created_by)
                VALUES (%(bot_key)s, %(public_key)s, %(fingerprint)s,
                        %(private_ciphertext)s, %(created_by)s)
                ON CONFLICT (bot_key) DO UPDATE
                   SET public_key = EXCLUDED.public_key,
                       fingerprint = EXCLUDED.fingerprint,
                       private_ciphertext = EXCLUDED.private_ciphertext,
                       created_by = EXCLUDED.created_by,
                       created_at = now()
                """,
                row,
            )

    def add_audit(self, row: dict) -> None:
        from .bot_repo import PostgresBotRepo

        PostgresBotRepo().add_audit(row)


def default_repo() -> PostgresVersionRepo:
    return PostgresVersionRepo()

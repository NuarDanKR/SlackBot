"""B-81 이미지 설명의 영속 정책·승인·1회 dispatch·파생 revision 저장소.

전용 psycopg connection은 autocommit + dict_row여야 한다. 모델 I/O 동안 DB
transaction을 잡지 않는다. 수집기나 Master의 DSN으로 이 저장소를 열지 않는다.
"""
from __future__ import annotations

import hashlib
import json
import re
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from tybot.gateway.base import Sensitivity

from .image_description import (
    ERROR_MODEL_ERROR,
    ERROR_MODEL_TIMEOUT,
    STATUS_FAILED,
    ImageDescription,
    ImageInput,
)
from .image_description_clearance import SafetyAssessment
from .image_description_output_guard import guard_index_write
from .image_description_policy import (
    ImageDescriptionApproval,
    ImageDescriptionDispatch,
    ImageDescriptionPolicy,
    preflight_image_description,
)
from .image_model_catalog import FreeQuotaState, ImageModelCatalogEntry
from .image_transcript import guard_transcript
from .vision_sensitivity import request_sensitivity

CONFIG_KEYS = frozenset({
    "model",
    "provider",
    "region",
    "sensitivity",
    "catalog_verification_ttl_seconds",
    "max_image_bytes",
    "max_output_tokens",
    "timeout_seconds",
    "max_concurrency",
    "daily_calls",
})


class ImageDescriptionDenied(RuntimeError):
    """본문·시크릿을 포함하지 않는 운영 제어 코드."""


@dataclass(frozen=True)
class ImageDescriptionGrant:
    dispatch: ImageDescriptionDispatch
    model: str
    provider: str
    sensitivity: Sensitivity
    max_output_tokens: int
    timeout_seconds: float


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, default=str)


def _catalog_snapshot(entry: ImageModelCatalogEntry) -> dict:
    """JSON 원장용 비민감 사실. set/datetime을 임의 문자열 한 덩어리로 만들지 않는다."""
    return {
        "model": entry.model,
        "provider": entry.provider,
        "supports_vision": entry.supports_vision,
        "zero_cost_verified": entry.zero_cost_verified,
        "verified_at": entry.verified_at.isoformat() if entry.verified_at else None,
        "verification_revision": entry.verification_revision,
        "max_sensitivity": entry.max_sensitivity.value,
        "allowed_regions": sorted(entry.allowed_regions),
        "credential_ready": entry.credential_ready,
        "quota_state": entry.quota_state.value,
        "quota_remaining": entry.quota_remaining,
        "quota_resets_at": entry.quota_resets_at.isoformat() if entry.quota_resets_at else None,
    }


def _money(value: object) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ImageDescriptionDenied("invalid_cost")
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ImageDescriptionDenied("invalid_cost") from exc
    if not amount.is_finite() or amount < 0:
        raise ImageDescriptionDenied("invalid_cost")
    return amount


def approval_scope(approval: ImageDescriptionApproval) -> dict:
    data = asdict(approval)
    for key in ("approval_id", "expires_at", "revoked"):
        data.pop(key)
    return data


def policy_scope(image: ImageInput, policy, prompt_revision: str) -> dict:
    """승인 없는 dispatch 의 scope. **`approval_scope` 와 같은 키**다.

    키가 같아야 `dispatch_identity` 가 옛 승인 작업과 같은 원본을 같은 작업으로 본다 —
    승인 경로와 정책 경로가 같은 bytes 를 두 번 보내지 않는다.
    """
    return {
        "workspace": image.workspace,
        "channel": image.channel,
        "file_id": image.file_id,
        "original_sha256": image.original_sha256,
        "policy_revision": policy.revision,
        "prompt_revision": prompt_revision,
        "model": policy.model,
        "provider": policy.provider,
    }


#: 사람이 요청할 수 있는 재처리 회차 상한(B-102). 스키마 CHECK·요청 함수와 같은 값이다.
MAX_RETRY_GENERATION = 2


def dispatch_identity(
    scope: dict,
    *,
    max_output_tokens: int | None = None,
    catalog_verification_revision: str | None = None,
    retry_generation: int = 0,
) -> str:
    """승인 갱신·정책 저장만으로 같은 bytes를 다시 보내지 않는다.

    `retry_generation` 은 사람이 요청한 재처리 회차(B-102)다. 0 이면 키를 넣지 않는다 —
    넣으면 이미 끝난 모든 이미지의 식별값이 바뀌어 한꺼번에 다시 나간다.
    """
    stable = {key: value for key, value in scope.items() if key != "policy_revision"}
    if max_output_tokens is not None:
        stable["max_output_tokens"] = max_output_tokens
    if catalog_verification_revision is not None:
        stable["catalog_verification_revision"] = catalog_verification_revision
    if retry_generation:
        stable["retry_generation"] = retry_generation
    body = json.dumps(stable, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


class ImageDescriptionStore:
    def __init__(self, connection) -> None:
        self.connection = connection

    @contextmanager
    def _transaction(self):
        if not self.connection.autocommit or self.connection.info.transaction_status != 0:
            raise ImageDescriptionDenied("connection_not_idle_autocommit")
        with self.connection.transaction():
            yield

    @staticmethod
    def _lock(cur):
        cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        cur.execute(
            "SELECT * FROM archiver_image_description_policy WHERE workspace='' FOR UPDATE"
        )
        row = cur.fetchone()
        if not row:
            raise ImageDescriptionDenied("policy_unavailable")
        return row

    def save_policy(
        self,
        workspace: str,
        *,
        expected_revision: str | None,
        enabled: bool,
        config: dict,
        actor: str,
    ) -> str:
        if type(enabled) is not bool or not actor or set(config) - CONFIG_KEYS:
            raise ImageDescriptionDenied("policy_invalid")
        encoded = _json(config)
        with self._transaction(), self.connection.cursor() as cur:
            self._lock(cur)
            cur.execute(
                "SELECT revision FROM archiver_image_description_policy WHERE workspace=%s",
                (workspace,),
            )
            row = cur.fetchone()
            if (row["revision"] if row else None) != expected_revision:
                raise ImageDescriptionDenied("policy_conflict")
            revision = uuid4().hex
            cur.execute(
                """INSERT INTO archiver_image_description_policy_audit
                (workspace,revision,enabled,config,updated_by) VALUES (%s,%s,%s,%s::jsonb,%s)""",
                (workspace, revision, enabled, encoded, actor),
            )
            cur.execute(
                """INSERT INTO archiver_image_description_policy
                (workspace,revision,enabled,config,updated_by) VALUES (%s,%s,%s,%s::jsonb,%s)
                ON CONFLICT (workspace) DO UPDATE SET revision=EXCLUDED.revision,
                enabled=EXCLUDED.enabled, config=EXCLUDED.config,
                updated_by=EXCLUDED.updated_by, updated_at=now()""",
                (workspace, revision, enabled, encoded, actor),
            )
            return revision

    def save_catalog(
        self,
        entry: ImageModelCatalogEntry,
        *,
        expected_revision: str | None,
        actor: str,
    ) -> None:
        if not actor:
            raise ImageDescriptionDenied("actor_required")
        with self._transaction(), self.connection.cursor() as cur:
            self._lock(cur)
            cur.execute(
                """SELECT verification_revision FROM archiver_image_model_catalog
                WHERE provider=%s AND model=%s FOR UPDATE""",
                (entry.provider, entry.model),
            )
            row = cur.fetchone()
            if (row["verification_revision"] if row else None) != expected_revision:
                raise ImageDescriptionDenied("catalog_conflict")
            cur.execute(
                """INSERT INTO archiver_image_model_catalog
                (provider,model,supports_vision,zero_cost_verified,verified_at,
                 verification_revision,max_sensitivity,allowed_regions,credential_ready,
                 quota_state,quota_remaining,quota_resets_at,updated_by)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (provider,model) DO UPDATE SET
                supports_vision=EXCLUDED.supports_vision,
                zero_cost_verified=EXCLUDED.zero_cost_verified,
                verified_at=EXCLUDED.verified_at,
                verification_revision=EXCLUDED.verification_revision,
                max_sensitivity=EXCLUDED.max_sensitivity,
                allowed_regions=EXCLUDED.allowed_regions,
                credential_ready=EXCLUDED.credential_ready,
                quota_state=EXCLUDED.quota_state,
                quota_remaining=EXCLUDED.quota_remaining,
                quota_resets_at=EXCLUDED.quota_resets_at,
                updated_by=EXCLUDED.updated_by,updated_at=now()""",
                (
                    entry.provider,
                    entry.model,
                    entry.supports_vision,
                    entry.zero_cost_verified,
                    entry.verified_at,
                    entry.verification_revision,
                    entry.max_sensitivity.value,
                    sorted(entry.allowed_regions),
                    entry.credential_ready,
                    entry.quota_state.value,
                    entry.quota_remaining,
                    entry.quota_resets_at,
                    actor,
                ),
            )

    @staticmethod
    def _catalog_entry(row) -> ImageModelCatalogEntry:
        return ImageModelCatalogEntry(
            model=row["model"],
            provider=row["provider"],
            supports_vision=row["supports_vision"],
            zero_cost_verified=row["zero_cost_verified"],
            verified_at=row["verified_at"],
            verification_revision=row["verification_revision"],
            max_sensitivity=Sensitivity(row["max_sensitivity"]),
            allowed_regions=frozenset(row["allowed_regions"]),
            credential_ready=row["credential_ready"],
            quota_state=FreeQuotaState(row["quota_state"]),
            quota_remaining=row["quota_remaining"],
            quota_resets_at=row["quota_resets_at"],
        )

    @staticmethod
    def _effective(cur, global_row, workspace: str):
        cur.execute(
            "SELECT * FROM archiver_image_description_policy WHERE workspace=%s",
            (workspace,),
        )
        local = cur.fetchone()
        if not local or not workspace:
            raise ImageDescriptionDenied("policy_unavailable")
        config = global_row["config"] | local["config"]
        try:
            policy = ImageDescriptionPolicy(
                workspace=workspace,
                revision=global_row["revision"] + ":" + local["revision"],
                enabled=global_row["enabled"],
                workspace_enabled=local["enabled"],
                model=config["model"],
                provider=config["provider"],
                region=config["region"],
                sensitivity=Sensitivity(config["sensitivity"]),
                catalog_verification_ttl_seconds=config["catalog_verification_ttl_seconds"],
                max_image_bytes=config["max_image_bytes"],
                max_output_tokens=config["max_output_tokens"],
                timeout_seconds=config["timeout_seconds"],
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ImageDescriptionDenied("policy_invalid") from exc
        return policy, config, local

    @staticmethod
    def _catalog(cur, policy: ImageDescriptionPolicy) -> ImageModelCatalogEntry:
        cur.execute(
            """SELECT * FROM archiver_image_model_catalog
            WHERE provider=%s AND model=%s""",
            (policy.provider, policy.model),
        )
        row = cur.fetchone()
        if not row:
            raise ImageDescriptionDenied("catalog_unavailable")
        return ImageDescriptionStore._catalog_entry(row)

    def effective_policy(self, workspace: str):
        with self._transaction(), self.connection.cursor() as cur:
            global_row = self._lock(cur)
            policy, config, local = self._effective(cur, global_row, workspace)
            sources = {
                key: "workspace" if key in local["config"] else "global" for key in config
            }
            return policy, config, sources

    def indexed_sources(
        self,
        workspace: str,
        *,
        prompt_revision: str,
        channel_id: str = "",
        equivalent: tuple[str, ...] = (),
    ) -> frozenset[tuple[str, str, str]]:
        """현재 프롬프트로 파생 revision이 생긴 원본 좌표.

        설명 본문을 보류한 revision도 포함한다. 사람 검토 대상으로 이미 기록된
        사진을 자동 배치가 다시 모델에 보내면 보류가 재전송 통로가 된다.

        프롬프트 판이 바뀌면 과거 좌표는 완료로 보지 않는다. 그렇지 않으면 표 전사
        규칙을 고쳐도 이미 처리된 사진은 영원히 옛 전사에 머문다. 새 판은 별도
        revision으로 쌓이며 원문과 옛 감사 기록을 덮어쓰지 않는다.

        `equivalent` 는 이 판과 같은 일을 끝낸 것으로 보는 옛 판이다(2026-12-15 표 전사).
        판을 올렸다고 아카이브 전체를 다시 보내지 않게 한다 — 다시 볼 사진은 사람이
        범위를 정해 재처리 요청으로 보낸다(`image_table_reprocess`).
        """
        if not workspace or not prompt_revision:
            raise ImageDescriptionDenied("workspace_required")
        with self._transaction(), self.connection.cursor() as cur:
            revisions = tuple(dict.fromkeys((prompt_revision, *(equivalent or ()))))
            if len(revisions) == 1:
                params: tuple = (workspace, prompt_revision)
                where = "workspace=%s AND prompt_revision=%s"
            else:
                params = (workspace, list(revisions))
                where = "workspace=%s AND prompt_revision = ANY(%s)"
            if channel_id:
                where += " AND channel_id=%s"
                params = (*params, channel_id)
            # 전사 revision 만 생긴 원본도 「이미 처리함」 이다 (B-81 후속). 한쪽 표만 보면
            # 전사만 남은 사진을 자동 배치가 다시 모델에 보낸다.
            cur.execute(
                "SELECT workspace,channel_id,original_sha256 "
                "FROM archiver_image_description_revision WHERE " + where
                + " UNION SELECT workspace,channel_id,original_sha256 "
                "FROM archiver_image_transcript_revision WHERE " + where,
                params + params,
            )
            return frozenset(
                (
                    str(row["workspace"]),
                    str(row["channel_id"]),
                    str(row["original_sha256"]),
                )
                for row in cur.fetchall()
            )

    def approve(
        self,
        approval: ImageDescriptionApproval,
        *,
        actor: str,
        reason: str,
    ) -> None:
        if (
            not actor
            or not actor.strip()
            or actor != actor.strip()
            or not reason
            or not reason.strip()
            or approval.revoked
            or not approval.approval_id
        ):
            raise ImageDescriptionDenied("approval_invalid")
        with self._transaction(), self.connection.cursor() as cur:
            global_row = self._lock(cur)
            policy, _, _ = self._effective(cur, global_row, approval.workspace)
            if (
                approval.policy_revision,
                approval.model,
                approval.provider,
            ) != (policy.revision, policy.model, policy.provider):
                raise ImageDescriptionDenied("approval_scope_mismatch")
            cur.execute(
                """INSERT INTO archiver_image_description_approval
                (id,workspace,scope,expires_at,approved_by,reason)
                VALUES (%s,%s,%s::jsonb,%s,%s,%s)""",
                (
                    approval.approval_id,
                    approval.workspace,
                    _json(approval_scope(approval)),
                    approval.expires_at,
                    actor,
                    reason.strip(),
                ),
            )

    def active_approval_id(
        self,
        *,
        workspace: str,
        channel: str,
        file_id: str,
        original_sha256: str,
        provider: str,
        model: str,
        policy_revision: str,
        prompt_revision: str,
    ) -> str:
        """현재 외부 전송 경로와 정확히 결속된 유효 승인 ID."""
        values = (
            workspace,
            channel,
            file_id,
            original_sha256,
            provider,
            model,
            policy_revision,
            prompt_revision,
        )
        if any(not isinstance(value, str) or not value for value in values):
            raise ImageDescriptionDenied("approval_scope_invalid")
        with self._transaction(), self.connection.cursor() as cur:
            self._lock(cur)
            cur.execute(
                """SELECT id FROM archiver_image_description_approval
                WHERE workspace=%s AND scope->>'channel'=%s
                  AND scope->>'file_id'=%s AND scope->>'original_sha256'=%s
                  AND scope->>'provider'=%s AND scope->>'model'=%s
                  AND scope->>'policy_revision'=%s
                  AND scope->>'prompt_revision'=%s
                  AND revoked_at IS NULL AND expires_at > clock_timestamp()
                ORDER BY created_at DESC,id DESC LIMIT 1""",
                values,
            )
            row = cur.fetchone()
            return str(row["id"]) if row else ""

    def revoke(
        self,
        approval_id: str,
        *,
        workspace: str,
        actor: str,
        reason: str,
    ) -> None:
        if any(
            not isinstance(value, str) or not value.strip() or value != value.strip()
            for value in (approval_id, workspace, actor, reason)
        ):
            raise ImageDescriptionDenied("approval_revoke_invalid")
        with self._transaction(), self.connection.cursor() as cur:
            self._lock(cur)
            cur.execute(
                """UPDATE archiver_image_description_approval
                SET revoked_at=now(),revoked_by=%s,revoke_reason=%s
                WHERE id=%s AND workspace=%s AND revoked_at IS NULL RETURNING id""",
                (actor, reason, approval_id, workspace),
            )
            if not cur.fetchone():
                raise ImageDescriptionDenied("approval_not_active")
            # 전송 여부가 모호한 dispatching/unknown은 취소하거나 quota를 돌려주지 않는다.
            cur.execute(
                """UPDATE archiver_image_description_job
                SET state='cancelled',finished_at=now()
                WHERE approval_id=%s AND workspace=%s AND state='reserved'""",
                (approval_id, workspace),
            )

    def save_clearance(
        self,
        clearance_id: str,
        assessment: SafetyAssessment,
        *,
        reason: str,
        actor: str,
    ) -> None:
        """사진 하나의 사람 안전 판정을 append-only 원장에 남긴다."""
        scope = (
            assessment.workspace,
            assessment.channel_id,
            assessment.file_id,
            assessment.provider,
            assessment.model,
            assessment.policy_revision,
            assessment.visibility,
        )
        if (
            not isinstance(clearance_id, str)
            or not clearance_id.strip()
            or clearance_id != clearance_id.strip()
            or not isinstance(actor, str)
            or not actor.strip()
            or actor != actor.strip()
            or not isinstance(reason, str)
            or not reason.strip()
            or any(
                not isinstance(value, str) or not value.strip() or value != value.strip()
                for value in scope
            )
            or not isinstance(assessment.original_sha256, str)
            or re.fullmatch(r"[a-f0-9]{64}", assessment.original_sha256) is None
            or not isinstance(assessment.acl, (set, frozenset))
            or assessment.assessed_by != actor
            or assessment.revoked is not False
            or type(assessment.pii_cleared) is not bool
            or not isinstance(assessment.assessed_at, datetime)
            or not isinstance(assessment.expires_at, datetime)
            or assessment.assessed_at.utcoffset() is None
            or assessment.expires_at.utcoffset() is None
            or assessment.expires_at <= assessment.assessed_at
            or not assessment.acl
        ):
            raise ImageDescriptionDenied("clearance_invalid")
        with self._transaction(), self.connection.cursor() as cur:
            self._lock(cur)
            cur.execute(
                """INSERT INTO archiver_image_description_clearance
                (id,workspace,channel_id,file_id,original_sha256,provider,model,
                 policy_revision,visibility,acl,pii_cleared,assessed_by,assessed_at,
                 expires_at,reason)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (
                    clearance_id,
                    assessment.workspace,
                    assessment.channel_id,
                    assessment.file_id,
                    assessment.original_sha256,
                    assessment.provider,
                    assessment.model,
                    assessment.policy_revision,
                    assessment.visibility,
                    sorted(assessment.acl),
                    assessment.pii_cleared,
                    actor,
                    assessment.assessed_at,
                    assessment.expires_at,
                    reason.strip(),
                ),
            )

    def active_clearance(
        self,
        *,
        workspace: str,
        channel_id: str,
        file_id: str,
        original_sha256: str,
        provider: str,
        model: str,
        policy_revision: str,
    ) -> SafetyAssessment | None:
        """정확한 원본·외부 경로·정책에 묶인 현재 판정만 읽는다."""
        values = (
            workspace,
            channel_id,
            file_id,
            original_sha256,
            provider,
            model,
            policy_revision,
        )
        if any(not isinstance(value, str) or not value for value in values):
            raise ImageDescriptionDenied("clearance_scope_invalid")
        with self._transaction(), self.connection.cursor() as cur:
            self._lock(cur)
            cur.execute(
                """SELECT * FROM archiver_image_description_clearance
                WHERE workspace=%s AND channel_id=%s AND file_id=%s
                  AND original_sha256=%s AND provider=%s AND model=%s
                  AND policy_revision=%s AND revoked_at IS NULL
                  AND expires_at > clock_timestamp()
                ORDER BY assessed_at DESC,created_at DESC LIMIT 1""",
                values,
            )
            row = cur.fetchone()
            if not row:
                return None
            return SafetyAssessment(
                workspace=row["workspace"],
                channel_id=row["channel_id"],
                file_id=row["file_id"],
                original_sha256=row["original_sha256"],
                provider=row["provider"],
                model=row["model"],
                policy_revision=row["policy_revision"],
                visibility=row["visibility"],
                acl=frozenset(row["acl"]),
                assessed_by=row["assessed_by"],
                assessed_at=row["assessed_at"],
                expires_at=row["expires_at"],
                pii_cleared=row["pii_cleared"],
                revoked=False,
            )

    def revoke_clearance(
        self,
        clearance_id: str,
        *,
        workspace: str,
        actor: str,
        reason: str,
    ) -> None:
        if (
            not isinstance(clearance_id, str)
            or not clearance_id.strip()
            or clearance_id != clearance_id.strip()
            or not isinstance(workspace, str)
            or not workspace.strip()
            or workspace != workspace.strip()
            or not isinstance(actor, str)
            or not actor.strip()
            or actor != actor.strip()
            or not isinstance(reason, str)
            or not reason.strip()
        ):
            raise ImageDescriptionDenied("clearance_revoke_invalid")
        with self._transaction(), self.connection.cursor() as cur:
            self._lock(cur)
            cur.execute(
                """UPDATE archiver_image_description_clearance
                SET revoked_at=now(),revoked_by=%s,revoke_reason=%s
                WHERE id=%s AND workspace=%s AND revoked_at IS NULL RETURNING id""",
                (actor, reason.strip(), clearance_id, workspace),
            )
            if not cur.fetchone():
                raise ImageDescriptionDenied("clearance_not_active")

    @staticmethod
    def _approval(cur, approval_id: str) -> ImageDescriptionApproval:
        cur.execute(
            "SELECT * FROM archiver_image_description_approval WHERE id=%s",
            (approval_id,),
        )
        row = cur.fetchone()
        if not row:
            raise ImageDescriptionDenied("approval_missing")
        return ImageDescriptionApproval(
            approval_id=approval_id,
            expires_at=row["expires_at"],
            revoked=row["revoked_at"] is not None,
            **row["scope"],
        )

    @staticmethod
    def _receipt(job) -> ImageDescriptionDispatch:
        return ImageDescriptionDispatch(
            dispatch_id=job["id"],
            approval_id=job["approval_id"] or "",
            max_output_tokens=job["max_output_tokens"],
            expires_at=job["expires_at"],
            active=job["state"] == "reserved",
            **job["scope"],
        )

    @staticmethod
    def _checks(checks: dict) -> dict:
        # 빠진 사실은 닫힌 쪽으로 읽는다. 이미지 정책 경로는 `pii_blocked=False` 를
        # **명시해서** 넘긴다(2026-11-20 오너 결정) — 키가 빠진 것과 같지 않다.
        return {
            key: checks.get(key, key in ("pii_blocked", "bot_generated"))
            for key in ("source_verified", "access_verified", "pii_blocked", "bot_generated")
        }

    def reserve(
        self,
        image: ImageInput,
        *,
        approval_id: str = "",
        prompt_revision: str,
        expires_at: datetime,
        checks: dict,
        retry_generation: int = 0,
    ) -> ImageDescriptionDispatch:
        if type(retry_generation) is not int or not 0 <= retry_generation <= MAX_RETRY_GENERATION:
            raise ImageDescriptionDenied("retry_generation_invalid")
        with self._transaction(), self.connection.cursor() as cur:
            global_row = self._lock(cur)
            cur.execute("SELECT clock_timestamp() AS now")
            now = cur.fetchone()["now"]
            policy, config, _ = self._effective(cur, global_row, image.workspace)
            catalog = self._catalog(cur, policy)
            # 건별 승인은 선택이다(2026-11-20). 없으면 정책 판에 결속된 dispatch 다.
            approval = self._approval(cur, approval_id) if approval_id else None
            verdict = preflight_image_description(
                image,
                policy=policy,
                catalog=catalog,
                approval=approval,
                dispatch=None,
                prompt_revision=prompt_revision,
                now=now,
                **self._checks(checks),
            )
            if verdict.code != "dispatch_unavailable":
                raise ImageDescriptionDenied(verdict.code)
            if (
                expires_at.utcoffset() is None
                or not now < expires_at
                or (approval is not None and expires_at > approval.expires_at)
            ):
                raise ImageDescriptionDenied("dispatch_expiry_invalid")

            scope = (
                approval_scope(approval)
                if approval is not None
                else policy_scope(image, policy, prompt_revision)
            ) | {"image_sha256": hashlib.sha256(image.image).hexdigest()}
            identity = dispatch_identity(
                scope,
                max_output_tokens=policy.max_output_tokens,
                catalog_verification_revision=catalog.verification_revision,
                retry_generation=retry_generation,
            )
            if retry_generation:
                # 사람이 요청한 회차만 쓴다. 요청 행을 잠가 두 배치가 같은 요청을 둘 다
                # 소비하지 못하게 한다(아래 INSERT 뒤 같은 트랜잭션에서 닫는다).
                cur.execute(
                    """SELECT generation FROM image_description_retry
                    WHERE workspace=%s AND channel_id=%s AND file_id=%s
                      AND generation=%s AND job_id='' FOR UPDATE""",
                    (image.workspace, image.channel, image.file_id, retry_generation),
                )
                if not cur.fetchone():
                    raise ImageDescriptionDenied("retry_not_pending")
            cur.execute(
                "SELECT id FROM archiver_image_description_job WHERE identity_sha256=%s",
                (identity,),
            )
            if cur.fetchone():
                raise ImageDescriptionDenied("duplicate_job")
            caps = (global_row["config"].get("max_concurrency"), config.get("max_concurrency"))
            if any(type(cap) is not int or cap <= 0 for cap in caps):
                raise ImageDescriptionDenied("concurrency_unconfigured")
            cur.execute(
                """SELECT workspace,count(*) AS active FROM archiver_image_description_job
                WHERE state IN ('reserved','dispatching','unknown') GROUP BY workspace"""
            )
            active = {row["workspace"]: row["active"] for row in cur.fetchall()}
            if sum(active.values()) >= caps[0] or active.get(image.workspace, 0) >= caps[1]:
                raise ImageDescriptionDenied("concurrency_exceeded")

            limits = (global_row["config"].get("daily_calls"), config.get("daily_calls"))
            if any(type(limit) is not int or limit <= 0 for limit in limits):
                raise ImageDescriptionDenied("daily_calls_unconfigured")
            cur.execute(
                """SELECT workspace,count(*) AS calls FROM archiver_image_description_job
                WHERE (created_at AT TIME ZONE 'Asia/Seoul')::date =
                      (clock_timestamp() AT TIME ZONE 'Asia/Seoul')::date
                GROUP BY workspace"""
            )
            calls = {row["workspace"]: row["calls"] for row in cur.fetchall()}
            if sum(calls.values()) >= limits[0] or calls.get(image.workspace, 0) >= limits[1]:
                raise ImageDescriptionDenied("daily_calls_exceeded")
            if catalog.quota_remaining is not None:
                cur.execute(
                    """SELECT count(*) AS used FROM archiver_image_description_job
                    WHERE (catalog_snapshot->>'provider')=%s
                      AND (catalog_snapshot->>'model')=%s AND created_at >= %s""",
                    (catalog.provider, catalog.model, catalog.verified_at),
                )
                if cur.fetchone()["used"] >= catalog.quota_remaining:
                    raise ImageDescriptionDenied("quota_exhausted")

            job_id = uuid4().hex
            cur.execute(
                """INSERT INTO archiver_image_description_job
                (id,identity_sha256,approval_id,workspace,policy_revision,prompt_revision,
                 scope,policy_snapshot,catalog_snapshot,max_output_tokens,state,expires_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s,'reserved',%s)
                RETURNING *""",
                (
                    job_id,
                    identity,
                    approval_id or None,
                    image.workspace,
                    policy.revision,
                    prompt_revision,
                    _json(scope),
                    _json({"effective": config, "global": global_row["config"]}),
                    _json(_catalog_snapshot(catalog)),
                    policy.max_output_tokens,
                    expires_at,
                ),
            )
            job = cur.fetchone()
            if retry_generation:
                cur.execute(
                    """UPDATE image_description_retry SET job_id=%s, consumed_at=now()
                    WHERE workspace=%s AND channel_id=%s AND file_id=%s
                      AND generation=%s AND job_id=''""",
                    (job_id, image.workspace, image.channel, image.file_id, retry_generation),
                )
            return self._receipt(job)

    def pending_retries(self, workspace: str) -> dict[tuple[str, str], int]:
        """사람이 요청했고 아직 예약되지 않은 재처리(B-102). (채널, 파일) → 회차.

        표가 없는 서버(스키마 미적용)에서는 빈 값이다 — 재처리만 없고 배치는 그대로 돈다.
        """
        with self._transaction(), self.connection.cursor() as cur:
            cur.execute("SELECT to_regclass('public.image_description_retry') AS t")
            if not (cur.fetchone() or {}).get("t"):
                return {}
            cur.execute(
                """SELECT channel_id, file_id, generation FROM image_description_retry
                WHERE workspace=%s AND job_id=''""",
                (workspace,),
            )
            return {
                (str(row["channel_id"]), str(row["file_id"])): int(row["generation"])
                for row in cur.fetchall()
            }

    def begin_dispatch(
        self,
        job_id: str,
        image: ImageInput,
        *,
        checks: dict,
    ) -> ImageDescriptionGrant:
        with self._transaction(), self.connection.cursor() as cur:
            global_row = self._lock(cur)
            cur.execute(
                """SELECT *,clock_timestamp() AS now FROM archiver_image_description_job
                WHERE id=%s FOR UPDATE""",
                (job_id,),
            )
            job = cur.fetchone()
            if not job or job["state"] != "reserved":
                raise ImageDescriptionDenied("job_not_reserved")
            policy, _, _ = self._effective(cur, global_row, job["workspace"])
            catalog = self._catalog(cur, policy)
            receipt = self._receipt(job)
            verdict = preflight_image_description(
                image,
                policy=policy,
                catalog=catalog,
                approval=(
                    self._approval(cur, job["approval_id"]) if job["approval_id"] else None
                ),
                dispatch=receipt,
                prompt_revision=job["prompt_revision"],
                now=job["now"],
                **self._checks(checks),
            )
            if not verdict.ready:
                raise ImageDescriptionDenied(verdict.code)
            cur.execute(
                """UPDATE archiver_image_description_job
                SET state='dispatching',dispatched_at=now() WHERE id=%s""",
                (job_id,),
            )
            return ImageDescriptionGrant(
                dispatch=receipt,
                model=policy.model,
                provider=policy.provider,
                # 계약 값으로 넘긴다 — 운영 Router 의 모델 상한과 같은 값이다(2026-11-19).
                sensitivity=request_sensitivity(policy.sensitivity),
                max_output_tokens=policy.max_output_tokens,
                timeout_seconds=float(policy.timeout_seconds),
            )

    def finish_and_publish(self, job_id: str, result: ImageDescription) -> str:
        """안전 게이트 뒤 파생 revision만 저장한다. 모델 원문 응답은 저장하지 않는다."""
        decision = guard_index_write(result)
        with self._transaction(), self.connection.cursor() as cur:
            self._lock(cur)
            cur.execute(
                "SELECT * FROM archiver_image_description_job WHERE id=%s FOR UPDATE",
                (job_id,),
            )
            job = cur.fetchone()
            if not job or job["state"] != "dispatching":
                raise ImageDescriptionDenied("job_not_dispatched")
            scope = job["scope"]
            if (
                result.workspace,
                result.channel,
                result.file_id,
                result.original_sha256,
                result.prompt_revision,
            ) != (
                scope["workspace"],
                scope["channel"],
                scope["file_id"],
                scope["original_sha256"],
                job["prompt_revision"],
            ):
                raise ImageDescriptionDenied("result_scope_mismatch")

            usage = result.usage
            expected_identity = (
                job["catalog_snapshot"]["model"],
                job["catalog_snapshot"]["provider"],
            )
            # A transport exception has no provider receipt, so it must not claim
            # an actual provider.  It is still a terminal failed call: the dispatch
            # was committed before the request, and retrying could charge twice.
            # Keep the useful failure code. A request that failed before a
            # provider receipt is evidence of temporary transport failure, not
            # evidence that an owner-approved free/unlimited catalog entry
            # changed. The exact dispatch remains terminal to avoid a duplicate
            # call, but later sources may use the catalog again.
            unreceipted_transport_failure = (
                result.status == STATUS_FAILED
                and result.error_code in {ERROR_MODEL_TIMEOUT, ERROR_MODEL_ERROR}
                and usage.model == expected_identity[0]
                and not usage.provider
                and usage.input_tokens is None
                and usage.output_tokens is None
                and usage.cost_usd is None
                and not result.description
                and not result.tags
                and not result.uncertainty
            )
            if bool(usage.model) != bool(usage.provider) and not unreceipted_transport_failure:
                raise ImageDescriptionDenied("result_identity_invalid")
            if decision.storable and (usage.model, usage.provider) != expected_identity:
                raise ImageDescriptionDenied("result_identity_invalid")
            for value in (usage.input_tokens, usage.output_tokens):
                if value is not None and (type(value) is not int or value < 0):
                    raise ImageDescriptionDenied("invalid_usage")
            actual_usd = _money(usage.cost_usd)
            cost_code = (
                ""
                if unreceipted_transport_failure
                else "cost_unverified"
                if actual_usd is None
                else "unexpected_charge"
                if actual_usd > 0
                else ""
            )
            publish = decision.storable and not cost_code
            state = (
                decision.index_status
                if publish
                else "failed" if result.status == "failed"
                else "blocked"
            )
            codes = (
                tuple(filter(None, (result.error_code, cost_code)))
                if unreceipted_transport_failure
                else (cost_code,)
                if cost_code
                else tuple(
                    dict.fromkeys(filter(None, (result.error_code, *decision.codes)))
                )
                if result.status == STATUS_FAILED
                else decision.codes
                if decision.storable
                else decision.codes or ((result.error_code or "unsafe_output"),)
            )
            revision_id = ""
            if publish:
                revision_id = uuid4().hex
                cur.execute(
                    """INSERT INTO archiver_image_description_revision
                    (id,identity_sha256,job_id,workspace,channel_id,file_id,original_sha256,
                     image_sha256,prompt_revision,model,provider,status,guard_verdict,
                     guard_codes,description,tags,uncertainty)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (
                        revision_id,
                        job["identity_sha256"],
                        job_id,
                        result.workspace,
                        result.channel,
                        result.file_id,
                        result.original_sha256,
                        scope["image_sha256"],
                        result.prompt_revision,
                        job["catalog_snapshot"]["model"],
                        job["catalog_snapshot"]["provider"],
                        decision.index_status,
                        decision.verdict,
                        list(decision.codes),
                        decision.description,
                        list(decision.tags),
                        list(decision.uncertainty),
                    ),
                )
                self._project(
                    cur, job, result,
                    kind="description",
                    revision_id=revision_id,
                    status=decision.index_status,
                    body=" ".join(
                        part for part in (decision.description, " ".join(decision.tags)) if part
                    ),
                    uncertainty=decision.uncertainty,
                )
                self._publish_transcript(cur, job, scope, result, revision_id)
            if cost_code:
                # 한 건만 막고 다음 사진을 또 보내면 「무료라서 켠 기능」이 계속 과금된다.
                # 사람이 카탈로그를 다시 검증하기 전까지 같은 모델을 fail-closed 한다.
                cur.execute(
                    """UPDATE archiver_image_model_catalog
                    SET zero_cost_verified=false,quota_state='unknown',quota_remaining=NULL,
                        updated_by='runtime-cost-guard',updated_at=now()
                    WHERE provider=%s AND model=%s""",
                    (expected_identity[1], expected_identity[0]),
                )
            cur.execute(
                """UPDATE archiver_image_description_job SET state=%s,error_code=%s,
                actual_model=%s,actual_provider=%s,input_tokens=%s,output_tokens=%s,
                actual_usd=%s,finished_at=now() WHERE id=%s""",
                (
                    state,
                    ",".join(codes),
                    usage.model if usage.provider else None,
                    usage.provider or None,
                    usage.input_tokens,
                    usage.output_tokens,
                    actual_usd,
                    job_id,
                ),
            )
            return revision_id

    @staticmethod
    def _publish_transcript(cur, job, scope, result: ImageDescription, description_id: str) -> str:
        """같은 호출의 **OCR 전사**를 설명과 다른 표·라벨로 저장한다 (B-81 후속).

        설명 revision 이 저장될 때만 부른다 — 개인정보 모양으로 막힌 응답의 전사는 믿을
        근거가 없다. 설명에 숫자만 걸려 설명이 보류된 응답은 저장된다(전사가 그 숫자의
        자리다). 전사는 마스킹 뒤 최종 관문을 지난 줄만 들어간다(`guard_transcript`).
        provenance 는 설명과 같은 job·원본 좌표·provider/model/prompt 판을 그대로 문다.
        """
        decision = guard_transcript(result.transcript)
        if not decision.storable:
            return ""
        transcript_id = uuid4().hex
        identity = hashlib.sha256(
            (str(job["identity_sha256"]) + ":transcript").encode("utf-8")
        ).hexdigest()
        cur.execute(
            """INSERT INTO archiver_image_transcript_revision
            (id,identity_sha256,job_id,description_revision_id,workspace,channel_id,file_id,
             original_sha256,image_sha256,prompt_revision,model,provider,status,body,
             line_count,masked_count,uncertainty,guard_codes)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                transcript_id,
                identity,
                job["id"],
                description_id,
                result.workspace,
                result.channel,
                result.file_id,
                result.original_sha256,
                scope["image_sha256"],
                result.prompt_revision,
                job["catalog_snapshot"]["model"],
                job["catalog_snapshot"]["provider"],
                decision.status,
                decision.body,
                decision.line_count,
                decision.masked_count,
                list(decision.uncertainty),
                list(decision.codes),
            ),
        )
        ImageDescriptionStore._project(
            cur, job, result,
            kind="transcript",
            revision_id=transcript_id,
            status=decision.status,
            body=decision.body,
            uncertainty=decision.uncertainty,
        )
        return transcript_id

    @staticmethod
    def _project(cur, job, result: ImageDescription, *, kind: str, revision_id: str,
                 status: str, body: str, uncertainty) -> None:
        """Master 가 읽는 **검색 투영**에 한 줄을 더한다 (B-81 후속).

        Vision 원장(job·scope·카탈로그)은 Master 에 열지 않는다. 여기 들어가는 것은
        안전 판정을 이미 지난 검색 텍스트와 원본 좌표·provenance 뿐이다. 설명이 보류돼
        태그도 없으면 넣지 않는다 — 찾을 말이 없는 줄은 검색에 쓸모가 없다.
        """
        from .image_transcript import LABEL as TRANSCRIPT_LABEL

        text = (body or "").strip()
        if not text:
            return
        cur.execute(
            """INSERT INTO image_search_entry
            (id,kind,revision_id,workspace,channel_id,file_id,original_sha256,provider,
             model,prompt_revision,status,label,body,uncertainty)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                uuid4().hex,
                kind,
                revision_id,
                result.workspace,
                result.channel,
                result.file_id,
                result.original_sha256,
                job["catalog_snapshot"]["provider"],
                job["catalog_snapshot"]["model"],
                result.prompt_revision,
                status,
                "[AI 이미지 설명·검색용]" if kind == "description" else TRANSCRIPT_LABEL,
                text,
                list(uncertainty),
            ),
        )

    def mark_unknown(self, job_id: str, *, code: str = "result_unknown") -> None:
        if not re.fullmatch(r"[a-z0-9_]+", code or ""):
            raise ImageDescriptionDenied("invalid_error_code")
        with self._transaction(), self.connection.cursor() as cur:
            self._lock(cur)
            cur.execute(
                """UPDATE archiver_image_description_job
                SET state='unknown',error_code=%s,finished_at=now()
                WHERE id=%s AND state='dispatching' RETURNING id""",
                (code, job_id),
            )
            if not cur.fetchone():
                raise ImageDescriptionDenied("job_not_dispatched")

    def finish_without_call(self, job_id: str, *, code: str) -> None:
        """dispatch commit 뒤에도 외부 호출 전에 닫힌 경우. 전송 0회가 확정이다."""
        if not re.fullmatch(r"[a-z0-9_]+", code or ""):
            raise ImageDescriptionDenied("invalid_error_code")
        with self._transaction(), self.connection.cursor() as cur:
            self._lock(cur)
            cur.execute(
                """UPDATE archiver_image_description_job
                SET state='blocked',error_code=%s,finished_at=now()
                WHERE id=%s AND state='dispatching' RETURNING id""",
                (code, job_id),
            )
            if not cur.fetchone():
                raise ImageDescriptionDenied("job_not_dispatched")

    def cancel(self, job_id: str) -> None:
        with self._transaction(), self.connection.cursor() as cur:
            self._lock(cur)
            cur.execute(
                """UPDATE archiver_image_description_job
                SET state='cancelled',finished_at=now()
                WHERE id=%s AND state='reserved' RETURNING id""",
                (job_id,),
            )
            if not cur.fetchone():
                raise ImageDescriptionDenied("job_not_reserved")

    def reconcile_stale_dispatches(self, *, older_than_seconds: int) -> tuple[str, ...]:
        """오래된 dispatching을 `unknown`으로 닫는다. **재시도 가능 상태가 아니다.**"""
        if type(older_than_seconds) is not int or older_than_seconds <= 0:
            raise ImageDescriptionDenied("invalid_reconcile_age")
        with self._transaction(), self.connection.cursor() as cur:
            self._lock(cur)
            cur.execute(
                """UPDATE archiver_image_description_job
                SET state='unknown',error_code='dispatch_stale',finished_at=now()
                WHERE state='dispatching' AND dispatched_at <
                      clock_timestamp() - make_interval(secs => %s)
                RETURNING id""",
                (older_than_seconds,),
            )
            return tuple(str(row["id"]) for row in cur.fetchall())

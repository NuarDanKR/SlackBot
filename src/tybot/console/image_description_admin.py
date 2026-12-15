"""B-81 이미지 설명 운영 현황의 본문 없는 콘솔 조회 경계."""
from __future__ import annotations

import re
from datetime import timedelta

from ..archive import image_status_notice as notices
from ..archive.image_description_store import ImageDescriptionDenied, ImageDescriptionStore
from .vision_dsn import VisionDsnError, resolve_vision_database_url

_CODE = re.compile(r"^[a-z0-9_]*$")


class ImageDescriptionAdminError(RuntimeError):
    """시크릿·DB 예외 본문을 포함하지 않는 콘솔 오류."""


def _connect():
    # 일반 `DATABASE_URL` 로 내려가지 않는다. 폴백이 있으면 전용 계정을 만든
    # 의미가 없고, 그 사실은 화면이 정상으로 보이는 동안 드러나지 않는다.
    try:
        url = resolve_vision_database_url()
    except VisionDsnError as exc:
        # 원인 예외를 끊는다 — 그 문자열에 경로가 들어 있다.
        raise ImageDescriptionAdminError(exc.code) from None
    try:
        import psycopg

        return psycopg.connect(
            url,
            autocommit=True,
            row_factory=psycopg.rows.dict_row,
        )
    except Exception as exc:
        raise ImageDescriptionAdminError("vision_database_unavailable") from exc


def _safe_code(value: object) -> str:
    code = str(value or "")
    return code if _CODE.fullmatch(code) else "status_unavailable"


def _policy_response(policy, config: dict, sources: dict) -> dict:
    return {
        "revision": policy.revision,
        "globalEnabled": policy.enabled,
        "workspaceEnabled": policy.workspace_enabled,
        "effectiveEnabled": policy.enabled and policy.workspace_enabled,
        "provider": policy.provider,
        "model": policy.model,
        "region": policy.region,
        "sensitivity": policy.sensitivity.value,
        "maxImageBytes": policy.max_image_bytes,
        "maxOutputTokens": policy.max_output_tokens,
        "timeoutSeconds": policy.timeout_seconds,
        "catalogVerificationTtlSeconds": policy.catalog_verification_ttl_seconds,
        "dailyCalls": config.get("daily_calls") if type(config.get("daily_calls")) is int else None,
        "maxConcurrency": (
            config.get("max_concurrency")
            if type(config.get("max_concurrency")) is int else None
        ),
        "sources": dict(sources),
        "configuredKeys": sorted(config),
        # Worker service is not installed yet. Unknown must not look applied.
        "workerAppliedRevision": None,
        "applicationState": "not_configured",
    }


#: 이 안으로 들어오면 「곧 만료」. 만료되면 Vision 이 소리 없이 전부 멈추므로
#: 사람이 미리 알아야 한다(2026-11-30 tyit, 기간 1일이라 다음 날 다시 멈춤).
EXPIRY_WARN_SECONDS = 3 * 86_400


def catalog_expiry(policy_response: dict, catalog: list[dict], sources: dict, now) -> dict:
    """정책이 고른 모델의 무료 확인이 언제 끝나는가. `evaluate_free_vision_model` 과 같은 기준.

    상태: `ok` · `soon`(3일 안) · `expired`(`verification_stale`) · `unverified`(무료 미확인·
    검증 시각 없음·미래 시각) · `missing`(카탈로그에 그 모델이 없음).
    """
    provider, model = policy_response.get("provider"), policy_response.get("model")
    ttl = policy_response.get("catalogVerificationTtlSeconds")
    out = {
        "provider": provider,
        "model": model,
        "ttlSeconds": ttl,
        "ttlSource": sources.get("catalog_verification_ttl_seconds", ""),
        "verifiedAt": None,
        "expiresAt": None,
        "secondsLeft": None,
        "state": "missing",
    }
    row = next(
        (r for r in catalog if r.get("provider") == provider and r.get("model") == model),
        None,
    )
    if row is None:
        return out
    verified_at = row.get("verifiedAt")
    out["verifiedAt"] = verified_at
    if (
        not row.get("zeroCostVerified")
        or verified_at is None
        or type(ttl) not in (int, float)
        or ttl <= 0
        or verified_at > now
    ):
        out["state"] = "unverified"
        return out
    expires_at = verified_at + timedelta(seconds=ttl)
    left = (expires_at - now).total_seconds()
    out["expiresAt"] = expires_at
    out["secondsLeft"] = int(left)
    if left < 0:
        out["state"] = "expired"
    elif left <= EXPIRY_WARN_SECONDS:
        out["state"] = "soon"
    else:
        out["state"] = "ok"
    return out


def _catalog_response(row: dict) -> dict:
    return {
        "provider": row["provider"],
        "model": row["model"],
        "supportsVision": row["supports_vision"],
        "zeroCostVerified": row["zero_cost_verified"],
        "verifiedAt": row["verified_at"],
        "verificationRevision": row["verification_revision"],
        "maxSensitivity": row["max_sensitivity"],
        "allowedRegions": list(row["allowed_regions"]),
        "credentialReady": row["credential_ready"],
        "quotaState": row["quota_state"],
        "quotaRemaining": row["quota_remaining"],
        "quotaResetsAt": row["quota_resets_at"],
        # 누가 마지막으로 바꿨나 — `runtime-cost-guard` 면 비용 가드가 끈 것이다(B-101).
        "updatedBy": row.get("updated_by") or "",
        "updatedAt": row["updated_at"],
    }


def _job_response(row: dict) -> dict:
    return {
        "id": row["id"],
        "state": row["state"],
        "errorCode": _safe_code(row.get("error_code")),
        "policyRevision": row["policy_revision"],
        "promptRevision": row["prompt_revision"],
        "channelId": row["channel_id"],
        "fileId": row["file_id"],
        "originalSha256Mask": row["original_sha256_mask"],
        "actualModel": row["actual_model"],
        "actualProvider": row["actual_provider"],
        "inputTokens": row["input_tokens"],
        "outputTokens": row["output_tokens"],
        "actualUsd": row["actual_usd"],
        "createdAt": row["created_at"],
        "dispatchedAt": row["dispatched_at"],
        "finishedAt": row["finished_at"],
        "expiresAt": row["expires_at"],
    }


def snapshot(workspace: str, *, limit: int = 50, connect=None) -> dict:
    """정책·카탈로그·작업 좌표만 반환한다. 설명/원본/시크릿은 조회하지 않는다."""
    workspace = workspace.strip().lower()
    if not workspace or type(limit) is not int or not 1 <= limit <= 200:
        raise ImageDescriptionAdminError("invalid_request")
    connector = connect or _connect
    try:
        with connector() as conn:
            policy, config, sources = ImageDescriptionStore(conn).effective_policy(workspace)
            with conn.cursor() as cur:
                cur.execute("SELECT clock_timestamp() AS generated_at")
                generated_at = cur.fetchone()["generated_at"]
                cur.execute(
                    """SELECT provider,model,supports_vision,zero_cost_verified,
                              verified_at,verification_revision,max_sensitivity,
                              allowed_regions,credential_ready,quota_state,
                              quota_remaining,quota_resets_at,updated_by,updated_at
                         FROM archiver_image_model_catalog
                        ORDER BY provider,model"""
                )
                catalog = [_catalog_response(dict(row)) for row in cur.fetchall()]
                cur.execute(
                    """SELECT id,state,error_code,policy_revision,prompt_revision,
                              scope->>'channel' AS channel_id,
                              scope->>'file_id' AS file_id,
                              left(scope->>'original_sha256',12) AS original_sha256_mask,
                              actual_model,actual_provider,input_tokens,output_tokens,
                              CASE WHEN actual_usd IS NULL THEN NULL
                                   ELSE actual_usd::text END AS actual_usd,
                              created_at,dispatched_at,finished_at,expires_at
                         FROM archiver_image_description_job
                        WHERE workspace=%s
                        ORDER BY created_at DESC LIMIT %s""",
                    (workspace, limit),
                )
                jobs = [_job_response(dict(row)) for row in cur.fetchall()]
                cur.execute(
                    """SELECT
                         (SELECT count(*) FROM archiver_image_description_approval
                           WHERE workspace=%s AND revoked_at IS NULL
                             AND expires_at > clock_timestamp()) AS active_approvals,
                         (SELECT count(*) FROM archiver_image_description_clearance
                           WHERE workspace=%s AND revoked_at IS NULL
                             AND expires_at > clock_timestamp()) AS active_clearances""",
                    (workspace, workspace),
                )
                counts = dict(cur.fetchone())
            # B-100 상태 댓글. 표가 아직 없는 서버(스키마 미적용)에서도 나머지 현황은 보인다.
            try:
                notice_rows = [
                    notices.console_row(row)
                    for row in notices.PostgresNoticeRepo(conn).recent(workspace, limit=limit)
                ]
                notice_error = ""
            except Exception:  # noqa: BLE001 - 본문 없는 코드로만 알린다
                notice_rows, notice_error = [], "notice_status_unavailable"
    except ImageDescriptionDenied as exc:
        code = _safe_code(exc.args[0] if exc.args else "")
        raise ImageDescriptionAdminError(code or "policy_unavailable") from exc
    except ImageDescriptionAdminError:
        raise
    except Exception as exc:
        raise ImageDescriptionAdminError("vision_status_unavailable") from exc

    policy_response = _policy_response(policy, config, sources)
    return {
        "workspace": workspace,
        "generatedAt": generated_at,
        "policy": policy_response,
        "catalogExpiry": catalog_expiry(policy_response, catalog, sources, generated_at),
        "catalog": catalog,
        "jobs": jobs,
        "notices": notice_rows,
        "noticesError": notice_error,
        "counts": {
            "activeApprovals": int(counts["active_approvals"]),
            "activeClearances": int(counts["active_clearances"]),
        },
    }


def resend_notice(
    workspace: str, channel_id: str, message_ts: str, file_id: str, *, connect=None
) -> bool:
    """전달 실패한 상태 댓글을 다시 보낼 대기열로 되돌린다. Vision 은 다시 부르지 않는다."""
    try:
        key = notices.NoticeKey(workspace.strip().lower(), channel_id, message_ts, file_id)
    except notices.NoticeError as exc:
        raise ImageDescriptionAdminError("invalid_request") from exc
    connector = connect or _connect
    try:
        with connector() as conn:
            return notices.PostgresNoticeRepo(conn).resend(key)
    except ImageDescriptionAdminError:
        raise
    except Exception as exc:
        raise ImageDescriptionAdminError("notice_status_unavailable") from exc


def request_retry(
    workspace: str,
    channel_id: str,
    message_ts: str,
    file_id: str,
    *,
    requested_by: str,
    connect=None,
):
    """B-102 — 실패한 이미지 하나를 Vision 재처리 대기로 세운다. 모델은 부르지 않는다.

    Slack 「재처리」 답글과 같은 DB 함수다. 판정(실패한 이미지만·한도 2회·대기 중복)도
    함수가 한다. 다음 15분 배치가 권한·비용·무료 한도를 전부 다시 본 뒤에 보낸다.
    """
    from ..archive import image_description_retry as retry

    connector = connect or _connect
    try:
        with connector() as conn:
            results = retry.request_retry(
                conn,
                workspace=workspace.strip().lower(),
                channel_id=channel_id,
                message_ts=message_ts,
                file_id=file_id,
                source="console",
                requested_by=requested_by,
            )
    except retry.RetryRequestError as exc:
        raise ImageDescriptionAdminError("invalid_request") from exc
    except ImageDescriptionAdminError:
        raise
    except Exception as exc:
        raise ImageDescriptionAdminError("retry_unavailable") from exc
    if not results:
        return retry.RetryResult(file_id=file_id, code="not_found", generation=0)
    return results[0]


def table_reprocess_preview(workspace: str, channel_id: str = "", *, connect=None) -> dict:
    """표가 섞였을 수 있는 옛 이미지 전사 — 읽기 전용, 본문 없음(WC-34)."""
    from ..archive import image_table_reprocess as reprocess

    connector = connect or _connect
    try:
        with connector() as conn:
            items = reprocess.preview(conn, workspace.strip().lower(), channel_id=channel_id)
    except reprocess.ReprocessError as exc:
        raise ImageDescriptionAdminError(str(exc)) from None
    except ImageDescriptionAdminError:
        raise
    except Exception as exc:
        raise ImageDescriptionAdminError("table_reprocess_unavailable") from exc
    return {"summary": reprocess.summary(items), "items": [item.to_json() for item in items]}


def table_reprocess_request(
    workspace: str,
    channel_id: str,
    *,
    file_ids=(),
    apply: bool = False,
    requested_by: str = "",
    connect=None,
):
    """그 채널의 위험 이미지만 B-102 재처리 대기로 세운다. 기본 dry-run, 모델은 부르지 않는다."""
    from ..archive import image_table_reprocess as reprocess

    connector = connect or _connect
    try:
        with connector() as conn:
            return reprocess.request(
                conn,
                workspace.strip().lower(),
                channel_id,
                file_ids=file_ids,
                actor=requested_by,
                apply=apply,
            )
    except reprocess.ReprocessError as exc:
        raise ImageDescriptionAdminError(str(exc)) from None
    except ImageDescriptionAdminError:
        raise
    except Exception as exc:
        raise ImageDescriptionAdminError("table_reprocess_unavailable") from exc


__all__ = [
    "ImageDescriptionAdminError",
    "request_retry",
    "resend_notice",
    "snapshot",
    "table_reprocess_preview",
    "table_reprocess_request",
]

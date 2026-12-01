"""Append message revision coordinates without storing message bodies in PostgreSQL."""
from __future__ import annotations

import hashlib
import logging

from ..console.workspace_store import _connect

log = logging.getLogger(__name__)


def body_digest(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest() if body else ""


def record_revision(
    *,
    workspace: str,
    channel_id: str,
    message_ts: str,
    kind: str,
    body: str,
    edited_ts: str = "",
    author_id: str = "",
    doc_path: str = "",
    previous_body: str = "",
    line_body: str = "",
) -> int:
    """Append one idempotent revision and return its number.

    `line_body` 는 같은 본문이 **파일에 남은 모양**(`writer.stored_text`)이다.
    주면 그 해시를 `archive_message_revision_line` 에 함께 남긴다 — reader 는
    파일 줄을 이 값과도 맞춰 본다.
    """
    digest = body_digest(body)
    with _connect() as conn, conn.cursor() as cur:
        revision_no = _append(
            cur, workspace=workspace, channel_id=channel_id, message_ts=message_ts,
            kind=kind, digest=digest, edited_ts=edited_ts, author_id=author_id,
            doc_path=doc_path, previous_body=previous_body,
        )
        record_line(
            cur, workspace=workspace, channel_id=channel_id, message_ts=message_ts,
            revision_no=revision_no, line_body=line_body,
        )
        return revision_no


def record_line(
    cur, *, workspace: str, channel_id: str, message_ts: str, revision_no: int,
    line_body: str = "", line_sha256: str = "", source: str = "ingest",
    recorded_by: str = "",
) -> bool:
    """revision 하나의 **파일 줄 해시**를 남긴다. 이미 있으면 그대로 둔다.

    실패해도 revision 기록을 무르지 않는다(SAVEPOINT). 표가 아직 없는 서버
    (스키마 적용 전)에서 수집이 멈추면 원문을 잃는다 — 그쪽이 더 나쁘다.
    그때 reader 는 예전처럼 `body_sha256` 만으로 맞춰 본다.
    """
    digest = line_sha256 or body_digest(line_body)
    if not digest:
        return False
    cur.execute("SAVEPOINT revision_line")
    try:
        cur.execute(
            """
            INSERT INTO archive_message_revision_line
                (workspace, channel_id, message_ts, revision_no, line_sha256,
                 source, recorded_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING
            """,
            (workspace, channel_id, message_ts, revision_no, digest, source, recorded_by),
        )
    except Exception:  # noqa: BLE001 - revision itself is already recorded
        cur.execute("ROLLBACK TO SAVEPOINT revision_line")
        log.warning("revision 줄 해시를 남기지 못했다 ws=%s ts=%s", workspace, message_ts)
        return False
    cur.execute("RELEASE SAVEPOINT revision_line")
    return True


def _append(
    cur, *, workspace: str, channel_id: str, message_ts: str, kind: str, digest: str,
    edited_ts: str, author_id: str, doc_path: str, previous_body: str,
) -> int:
    cur.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
        (f"{workspace}\x1f{channel_id}", message_ts),
    )
    cur.execute(
        """
        SELECT revision_no, kind, edited_ts, body_sha256
          FROM archive_message_revision
         WHERE workspace = %s AND channel_id = %s AND message_ts = %s
         ORDER BY revision_no DESC LIMIT 1
        """,
        (workspace, channel_id, message_ts),
    )
    latest = cur.fetchone()
    if latest and (
        str(latest["kind"]) == kind
        and str(latest["edited_ts"] or "") == edited_ts
        and str(latest["body_sha256"] or "") == digest
    ):
        return int(latest["revision_no"])
    if latest and kind == "create":
        if str(latest["kind"]) in ("create", "change") and str(latest["body_sha256"] or "") == digest:
            return int(latest["revision_no"])
        raise ValueError("existing archive revision conflicts with Slack create snapshot")

    next_no = int(latest["revision_no"]) + 1 if latest else 1
    if latest is None and kind != "create":
        cur.execute(
            """
            INSERT INTO archive_message_revision
                (workspace, channel_id, message_ts, revision_no, kind,
                 author_id, body_sha256, doc_path)
            VALUES (%s, %s, %s, 1, 'create', %s, %s, %s)
            """,
            (
                workspace,
                channel_id,
                message_ts,
                author_id,
                body_digest(previous_body),
                doc_path,
            ),
        )
        next_no = 2

    cur.execute(
        """
        INSERT INTO archive_message_revision
            (workspace, channel_id, message_ts, revision_no, kind, edited_ts,
             author_id, body_sha256, doc_path)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            workspace,
            channel_id,
            message_ts,
            next_no,
            kind,
            edited_ts,
            author_id,
            digest,
            doc_path,
        ),
    )
    return next_no

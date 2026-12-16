"""콘솔 「사용자」 화면의 저장소 — 사람 목록과 봇 사용 권한.

사람 한 줄 = 사번 하나. 그 사람의 Slack 계정(워크스페이스별), 콘솔 계정, 봇 권한을
한 줄에 모은다. 판정 규칙은 여기서 다시 만들지 않고 `tybot.bot_access` 를 부른다.

## 하지 않는 것
- **사번 매핑을 만들거나 고치지 않는다.** `user_identity` 는 봇이 이메일로 검증해
  만든다(`identity.py`). 콘솔이 손으로 붙이면 근거 없는 매핑이 생긴다.
  콘솔이 할 수 있는 것은 **보조 이메일 등록**(`employee_alt_email`)까지다 — 회사 메일이
  아닌 주소로 가입한 Slack 계정도 봇이 그 주소로 검증해 잇게 한다. 해제할 때만
  그 사람의 `alt_email` 매핑을 지운다(남기면 해제가 효과가 없다).
- **권한 줄을 지우지 않는다.** 회수만 한다(`revoked_*`).
- **조직·직책 단위 부여는 없다.** 사람 단위만(설계 결정 2026-11-03).

## 오류
`UserDirectoryError` 의 문자열은 코드다(`CODES`). 화면이 문구로 바꾼다. 예외 본문에
DB 메시지를 싣지 않는다 — 접속 문자열이 섞일 수 있다.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime

from .. import bot_access


class UserDirectoryError(RuntimeError):
    """요청을 적용할 수 없다. 문자열은 `CODES` 중 하나."""


#: 코드 → HTTP 상태. 라우트가 이 표로 바꾼다.
CODES: dict[str, int] = {
    "invalid_request": 422,
    "unknown_bot": 422,
    "expires_in_past": 422,
    "employee_not_found": 404,
    "employee_inactive": 422,
    "grant_not_found": 404,
    "already_granted": 409,
    "already_revoked": 409,
    "alt_email_invalid": 422,
    "alt_email_is_company": 409,
    "alt_email_taken": 409,
    "alt_email_limit": 409,
    "alt_email_not_found": 404,
    "alt_email_removed": 409,
    "identity_in_use": 409,
    "database_unavailable": 503,
}

VIEWS = ("slack", "granted", "all")
MAX_LIMIT = 200


def _connect():
    url = os.getenv("DATABASE_URL")
    if not url:
        raise UserDirectoryError("database_unavailable")
    try:
        import psycopg

        return psycopg.connect(url, row_factory=psycopg.rows.dict_row)
    except Exception as exc:
        raise UserDirectoryError("database_unavailable") from exc


def _text(value: str | None, *, limit: int) -> str:
    text = (value or "").strip()
    if not text or len(text) > limit:
        raise UserDirectoryError("invalid_request")
    return text


def _bot(bot: str) -> str:
    bot = (bot or "").strip().lower()
    if bot not in bot_access.BOTS:
        raise UserDirectoryError("unknown_bot")
    return bot


# ---------------------------------------------------------------------------
# 목록
# ---------------------------------------------------------------------------

_PEOPLE_FILTER = {
    "slack": """e.emp_no IN (SELECT ui.emp_no FROM user_identity ui
                              WHERE ui.emp_no IS NOT NULL
                                AND (%(ws)s::text IS NULL OR ui.workspace = %(ws)s))""",
    "granted": """e.emp_no IN (SELECT a.emp_no FROM bot_access a
                                WHERE a.revoked_at IS NULL
                                  AND (%(bot)s::text IS NULL OR a.bot = %(bot)s))""",
    "all": "e.active",
}

#: 콘솔 계정 상태 — 화면 필터와 같은 말
ACCOUNT_STATES = ("none", "unissued", "temp", "set", "stopped")

# 탭(view) + 워크스페이스까지가 「바탕」, 조직·계정 상태·VIP·검색어는 그 위의 거르기다.
# 거르기 목록(조직 선택지)은 바탕으로만 센다 — 조직을 고르면 다른 조직이 선택지에서 사라지면 안 된다.
_BASE_SQL = """
SELECT e.emp_no, e.name, e.email, e.position, e.active, e.org_code,
       o.name AS org_name,
       CASE WHEN acc.email IS NULL THEN 'none'
            WHEN NOT acc.active THEN 'stopped'
            WHEN acc.must_change_password THEN 'temp'
            WHEN coalesce(acc.password_hash, '') <> '' THEN 'set'
            ELSE 'unissued' END AS account_state,
       EXISTS (SELECT 1 FROM bot_access a
                WHERE a.emp_no = e.emp_no AND a.revoked_at IS NULL
                  AND a.bot = coalesce(%(bot)s::text, 'vipbot')
                  AND (a.expires_at IS NULL OR a.expires_at > now())) AS has_bot
  FROM employee e
  LEFT JOIN org_unit o ON o.code = e.org_code
  LEFT JOIN LATERAL (
       SELECT cu.email, cu.active, cu.must_change_password, cu.password_hash
         FROM console_user cu
        WHERE e.email IS NOT NULL AND lower(cu.email) = lower(btrim(e.email))
        LIMIT 1) acc ON true
 WHERE {filter}
   AND (%(ws)s::text IS NULL OR EXISTS (SELECT 1 FROM user_identity ui
                                          WHERE ui.emp_no = e.emp_no AND ui.workspace = %(ws)s))
"""

_FACETS_SQL = """
WITH base AS (""" + _BASE_SQL + """)
SELECT org_code, org_name, count(*) AS n FROM base
 GROUP BY org_code, org_name ORDER BY org_name NULLS LAST
"""

_WORKSPACES_SQL = """
SELECT ui.workspace, coalesce(w.label, ui.workspace) AS label, count(DISTINCT ui.emp_no) AS n
  FROM user_identity ui LEFT JOIN workspace w ON w.key = ui.workspace
 WHERE ui.emp_no IS NOT NULL
 GROUP BY ui.workspace, w.label ORDER BY ui.workspace
"""

_PEOPLE_SQL = """
WITH people AS (""" + _BASE_SQL + """)
SELECT p.*,
       count(*) OVER () AS total,
       coalesce((
           SELECT json_agg(json_build_object(
                      'workspace', ui.workspace, 'slackUser', ui.slack_user,
                      'verifiedBy', ui.verified_by, 'verifiedAt', ui.verified_at,
                      -- NULL: 아직 계정 동기화가 읽지 않음. false: Slack 에서 지워짐
                      'live', sp.active)
                  ORDER BY ui.workspace)
             FROM user_identity ui
             LEFT JOIN slack_presence sp
                    ON sp.workspace = ui.workspace AND sp.slack_user = ui.slack_user
            WHERE ui.emp_no = p.emp_no), '[]') AS slack,
       (SELECT json_build_object('email', cu.email, 'role', cu.role,
                                 'active', cu.active, 'lastSeen', cu.last_seen,
                                 'managed', cu.managed_by IS NOT NULL,
                                 'stoppedAt', cu.stopped_at, 'stopReason', cu.stop_reason,
                                 -- none: 비밀번호 미발급 · temp: 임시 발급(변경 전) · set: 사용 중
                                 'password', CASE WHEN cu.must_change_password THEN 'temp'
                                                  WHEN coalesce(cu.password_hash, '') <> '' THEN 'set'
                                                  ELSE 'none' END,
                                 'tempExpiresAt', cu.temp_expires_at)
          FROM console_user cu
         WHERE p.email IS NOT NULL AND lower(cu.email) = lower(btrim(p.email))
         LIMIT 1) AS console,
       coalesce((
           SELECT json_agg(json_build_object(
                      'id', a.id, 'bot', a.bot, 'grantedAt', a.granted_at,
                      'grantedBy', a.granted_by, 'expiresAt', a.expires_at,
                      'reason', a.reason,
                      'live', a.expires_at IS NULL OR a.expires_at > now())
                  ORDER BY a.bot)
             FROM bot_access a
            WHERE a.emp_no = p.emp_no AND a.revoked_at IS NULL), '[]') AS grants,
       coalesce((
           SELECT json_agg(json_build_object(
                      'id', x.id, 'hint', x.email_hint, 'reason', x.reason,
                      'addedBy', x.added_by, 'addedAt', x.added_at)
                  ORDER BY x.added_at)
             FROM employee_alt_email x
            WHERE x.emp_no = p.emp_no AND x.removed_at IS NULL), '[]') AS alt_emails
  FROM people p
 WHERE (%(org)s::text IS NULL OR p.org_code = %(org)s)
   AND (%(acct)s::text IS NULL OR p.account_state = %(acct)s)
   AND (%(vip)s::text IS NULL OR p.has_bot = (%(vip)s = 'yes'))
   AND (%(q)s::text IS NULL
        OR p.name ILIKE %(like)s OR p.emp_no ILIKE %(like)s
        OR coalesce(p.email, '') ILIKE %(like)s
        OR coalesce(p.org_name, '') ILIKE %(like)s)
 ORDER BY p.active DESC, p.org_name NULLS LAST, p.name, p.emp_no
 LIMIT %(limit)s OFFSET %(offset)s
"""

_UNMAPPED_SQL = """
SELECT count(*) AS n FROM user_identity
 WHERE emp_no IS NULL AND (%(ws)s::text IS NULL OR workspace = %(ws)s)
"""


def _person(row: dict) -> dict:
    return {
        "empNo": row["emp_no"],
        "name": row["name"],
        "email": row["email"],
        "position": row["position"],
        "active": row["active"],
        "orgCode": row["org_code"],
        "orgName": row["org_name"],
        "slack": row["slack"] or [],
        "console": row["console"],
        "grants": row["grants"] or [],
        "altEmails": row.get("alt_emails") or [],
    }


def list_people(
    *,
    view: str = "slack",
    q: str | None = None,
    workspace: str | None = None,
    bot: str | None = None,
    org: str | None = None,
    account: str | None = None,
    vip: str | None = None,
    limit: int = 50,
    offset: int = 0,
    connect=None,
) -> dict:
    """사람 목록. `view`: slack(Slack 사용자) · granted(권한 있는 사람) · all(재직자 전체).

    거르기: `workspace` · `org`(조직 코드) · `account`(콘솔 계정 상태 `ACCOUNT_STATES`) ·
    `vip`(yes·no — `bot` 권한이 살아 있나) · `q`(이름·사번·이메일·조직 글자).
    응답의 `facets` 는 화면 선택지(워크스페이스·조직)다.
    """
    org = (org or "").strip() or None
    account = (account or "").strip() or None
    vip = (vip or "").strip() or None
    if (view not in VIEWS or not 1 <= limit <= MAX_LIMIT or offset < 0
            or (account is not None and account not in ACCOUNT_STATES)
            or (vip is not None and vip not in ("yes", "no"))
            or (org is not None and len(org) > 40)):
        raise UserDirectoryError("invalid_request")
    q = (q or "").strip() or None
    if q is not None and len(q) > 80:
        raise UserDirectoryError("invalid_request")
    workspace = (workspace or "").strip().lower() or None
    if bot is not None:
        bot = _bot(bot)
    params = {
        "q": q,
        "like": f"%{q}%" if q else None,
        "ws": workspace,
        "bot": bot,
        "org": org,
        "acct": account,
        "vip": vip,
        "limit": limit,
        "offset": offset,
    }
    try:
        with (connect or _connect)() as conn, conn.cursor() as cur:
            cur.execute(_PEOPLE_SQL.format(filter=_PEOPLE_FILTER[view]), params)
            rows = [dict(r) for r in cur.fetchall()]
            cur.execute(_UNMAPPED_SQL, params)
            unmapped = int(cur.fetchone()["n"])
            cur.execute(_FACETS_SQL.format(filter=_PEOPLE_FILTER[view]), params)
            orgs = [{"code": r["org_code"], "name": r["org_name"], "count": int(r["n"])}
                    for r in cur.fetchall() if r["org_code"]]
            cur.execute(_WORKSPACES_SQL)
            workspaces = [{"key": r["workspace"], "label": r["label"], "count": int(r["n"])}
                          for r in cur.fetchall()]
    except UserDirectoryError:
        raise
    except Exception as exc:
        raise UserDirectoryError("database_unavailable") from exc
    return {
        "view": view,
        "total": int(rows[0]["total"]) if rows else 0,
        "limit": limit,
        "offset": offset,
        "people": [_person(r) for r in rows],
        # 사번을 못 찾은 Slack 계정 수. 이 사람들은 목록에 없고, 권한도 받을 수 없다.
        "unmappedSlack": unmapped,
        "bots": [{"key": k, "label": v} for k, v in bot_access.BOTS.items()],
        "facets": {"workspaces": workspaces, "orgs": orgs},
    }


# ---------------------------------------------------------------------------
# 권한 이력
# ---------------------------------------------------------------------------

_GRANT_COLUMNS = """
a.id, a.bot, a.emp_no, e.name, o.name AS org_name, e.position,
a.reason, a.granted_by, a.granted_at, a.expires_at,
a.revoked_at, a.revoked_by, a.revoke_reason
"""


def _grant(row: dict) -> dict:
    now = datetime.now(UTC)
    if row["revoked_at"] is not None:
        state = "revoked"
    elif row["expires_at"] is not None and row["expires_at"] <= now:
        state = "expired"
    else:
        state = "active"
    return {
        "id": row["id"],
        "bot": row["bot"],
        "empNo": row["emp_no"],
        "name": row.get("name"),
        "orgName": row.get("org_name"),
        "position": row.get("position"),
        "reason": row["reason"],
        "grantedBy": row["granted_by"],
        "grantedAt": row["granted_at"],
        "expiresAt": row["expires_at"],
        "revokedAt": row["revoked_at"],
        "revokedBy": row["revoked_by"],
        "revokeReason": row["revoke_reason"],
        "state": state,
    }


def list_grants(*, bot: str, emp_no: str | None = None, limit: int = 200,
                connect=None) -> dict:
    """한 봇의 부여·회수 이력(최근 순). 회수된 줄도 나온다."""
    bot = _bot(bot)
    if not 1 <= limit <= 500:
        raise UserDirectoryError("invalid_request")
    try:
        with (connect or _connect)() as conn, conn.cursor() as cur:
            cur.execute(
                f"""SELECT {_GRANT_COLUMNS}
                      FROM bot_access a
                      JOIN employee e ON e.emp_no = a.emp_no
                      LEFT JOIN org_unit o ON o.code = e.org_code
                     WHERE a.bot = %s AND (%s::text IS NULL OR a.emp_no = %s)
                     ORDER BY coalesce(a.revoked_at, a.granted_at) DESC, a.id DESC
                     LIMIT %s""",
                (bot, emp_no, emp_no, limit),
            )
            rows = [_grant(dict(r)) for r in cur.fetchall()]
    except UserDirectoryError:
        raise
    except Exception as exc:
        raise UserDirectoryError("database_unavailable") from exc
    return {"bot": bot, "grants": rows}


# ---------------------------------------------------------------------------
# 부여 · 회수
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class GrantRequest:
    bot: str
    emp_no: str
    reason: str
    actor: str
    expires_at: datetime | None = None


def grant(request: GrantRequest, *, connect=None) -> dict:
    """권한을 준다. 이미 살아 있는 권한이 있으면 `already_granted`.

    만료된 열린 줄은 같은 트랜잭션에서 회수(「만료 후 다시 부여」)하고 새 줄을 만든다 —
    열린 줄은 사람·봇마다 하나라는 인덱스를 지키면서 이력을 남긴다.
    """
    bot = _bot(request.bot)
    emp_no = _text(request.emp_no, limit=40)
    reason = _text(request.reason, limit=500)
    actor = _text(request.actor, limit=200).lower()
    expires_at = request.expires_at
    if expires_at is not None:
        if expires_at.tzinfo is None:
            raise UserDirectoryError("invalid_request")
        if expires_at <= datetime.now(UTC):
            raise UserDirectoryError("expires_in_past")
    try:
        with (connect or _connect)() as conn, conn.cursor() as cur:
            cur.execute("SELECT active FROM employee WHERE emp_no = %s FOR SHARE", (emp_no,))
            emp = cur.fetchone()
            if emp is None:
                raise UserDirectoryError("employee_not_found")
            if not emp["active"]:
                raise UserDirectoryError("employee_inactive")
            cur.execute(
                """SELECT id, (expires_at IS NULL OR expires_at > now()) AS live
                     FROM bot_access
                    WHERE bot = %s AND emp_no = %s AND revoked_at IS NULL
                    FOR UPDATE""",
                (bot, emp_no),
            )
            open_row = cur.fetchone()
            if open_row is not None:
                if open_row["live"]:
                    raise UserDirectoryError("already_granted")
                cur.execute(
                    """UPDATE bot_access
                          SET revoked_at = now(), revoked_by = %s,
                              revoke_reason = '만료 후 다시 부여'
                        WHERE id = %s""",
                    (actor, open_row["id"]),
                )
            cur.execute(
                """INSERT INTO bot_access (bot, emp_no, reason, granted_by, expires_at)
                   VALUES (%s, %s, %s, %s, %s)
                   RETURNING id""",
                (bot, emp_no, reason, actor, expires_at),
            )
            new_id = cur.fetchone()["id"]
            cur.execute(
                f"""SELECT {_GRANT_COLUMNS}
                      FROM bot_access a JOIN employee e ON e.emp_no = a.emp_no
                      LEFT JOIN org_unit o ON o.code = e.org_code
                     WHERE a.id = %s""",
                (new_id,),
            )
            return _grant(dict(cur.fetchone()))
    except UserDirectoryError:
        raise
    except Exception as exc:
        if exc.__class__.__name__ == "UniqueViolation":
            # 같은 사람에게 두 관리자가 동시에 준 경우. 하나만 남는다.
            raise UserDirectoryError("already_granted") from exc
        raise UserDirectoryError("database_unavailable") from exc


def revoke(grant_id: int, *, reason: str, actor: str, connect=None) -> dict:
    """권한을 거둔다. 줄은 남는다."""
    if type(grant_id) is not int or grant_id <= 0:
        raise UserDirectoryError("invalid_request")
    reason = _text(reason, limit=500)
    actor = _text(actor, limit=200).lower()
    try:
        with (connect or _connect)() as conn, conn.cursor() as cur:
            cur.execute("SELECT revoked_at FROM bot_access WHERE id = %s FOR UPDATE",
                        (grant_id,))
            row = cur.fetchone()
            if row is None:
                raise UserDirectoryError("grant_not_found")
            if row["revoked_at"] is not None:
                raise UserDirectoryError("already_revoked")
            cur.execute(
                """UPDATE bot_access
                      SET revoked_at = now(), revoked_by = %s, revoke_reason = %s
                    WHERE id = %s""",
                (actor, reason, grant_id),
            )
            cur.execute(
                f"""SELECT {_GRANT_COLUMNS}
                      FROM bot_access a JOIN employee e ON e.emp_no = a.emp_no
                      LEFT JOIN org_unit o ON o.code = e.org_code
                     WHERE a.id = %s""",
                (grant_id,),
            )
            return _grant(dict(cur.fetchone()))
    except UserDirectoryError:
        raise
    except Exception as exc:
        raise UserDirectoryError("database_unavailable") from exc


# ---------------------------------------------------------------------------
# 확인 — 봇이 실제로 내릴 판정을 그대로 보여 준다
# ---------------------------------------------------------------------------

def check(*, bot: str, emp_no: str | None = None, workspace: str | None = None,
          slack_user: str | None = None, connect=None) -> dict:
    """사번 또는 (워크스페이스, Slack 사용자)로 판정한다. 봇과 같은 함수를 쓴다."""
    bot = _bot(bot)
    emp_no = (emp_no or "").strip() or None
    workspace = (workspace or "").strip().lower() or None
    slack_user = (slack_user or "").strip() or None
    if (emp_no is None) == (workspace is None or slack_user is None):
        raise UserDirectoryError("invalid_request")
    try:
        with (connect or _connect)() as conn:
            if emp_no is not None:
                decision = bot_access.decide_for_emp(conn, bot=bot, emp_no=emp_no)
            else:
                decision = bot_access.may_use_bot(
                    conn, bot=bot, workspace=workspace, slack_user=slack_user)
    except Exception as exc:
        raise UserDirectoryError("database_unavailable") from exc
    return {
        "bot": bot,
        "allowed": decision.allowed,
        "code": decision.code,
        "empNo": decision.emp_no,
        "grantId": decision.grant_id,
        "expiresAt": decision.expires_at,
    }


# ---------------------------------------------------------------------------
# 근거 채널 — 봇이 어느 채널 자료로 답하나
# ---------------------------------------------------------------------------

_CHANNEL_ID = re.compile(r"^[CG][A-Z0-9]{6,}$")
_WORKSPACE = re.compile(r"^[a-z][a-z0-9-]{1,23}$")


def _channels(items: list[dict], *, limit: int = 300) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    seen = set()
    for item in items or []:
        ws = str(item.get("workspace") or "").strip().lower()
        ch = str(item.get("channelId") or "").strip().upper()
        name = str(item.get("name") or "").strip()[:200]
        if not _WORKSPACE.fullmatch(ws) or not _CHANNEL_ID.fullmatch(ch):
            raise UserDirectoryError("invalid_request")
        if (ws, ch) not in seen:
            seen.add((ws, ch))
            out.append((ws, ch, name))
    if not out or len(out) > limit:
        raise UserDirectoryError("invalid_request")
    return out


def _source(row: dict) -> dict:
    return {
        "id": row["id"], "bot": row["bot"], "workspace": row["workspace"],
        "channelId": row["channel_id"], "name": row["channel_name"], "reason": row["reason"],
        "addedBy": row["added_by"], "addedAt": row["added_at"],
        "removedAt": row["removed_at"], "removedBy": row["removed_by"],
        "removeReason": row["remove_reason"],
    }


def list_sources(*, bot: str, connect=None) -> dict:
    """근거 채널(지금 열린 것)과 등록·해제 이력(최근 순)."""
    bot = _bot(bot)
    try:
        with (connect or _connect)() as conn, conn.cursor() as cur:
            cur.execute("""SELECT * FROM bot_source_channel WHERE bot = %s
                            ORDER BY coalesce(removed_at, added_at) DESC, id DESC LIMIT 500""",
                        (bot,))
            rows = [_source(dict(r)) for r in cur.fetchall()]
    except UserDirectoryError:
        raise
    except Exception as exc:
        raise UserDirectoryError("database_unavailable") from exc
    active = sorted((r for r in rows if r["removedAt"] is None),
                    key=lambda r: (r["workspace"], r["name"] or r["channelId"]))
    return {"bot": bot, "channels": active, "history": rows}


def add_sources(*, bot: str, channels: list[dict], reason: str, actor: str,
                connect=None) -> dict:
    """채널을 근거로 등록한다. 이미 등록된 채널은 건너뛰고 센다."""
    bot = _bot(bot)
    items = _channels(channels)
    reason = _text(reason, limit=500)
    actor = _text(actor, limit=200).lower()
    added, already = [], []
    try:
        with (connect or _connect)() as conn, conn.cursor() as cur:
            for ws, ch, name in items:
                cur.execute(
                    """INSERT INTO bot_source_channel (bot, workspace, channel_id, channel_name,
                                                       reason, added_by)
                       VALUES (%s, %s, %s, %s, %s, %s)
                       ON CONFLICT (bot, workspace, channel_id) WHERE removed_at IS NULL
                       DO NOTHING RETURNING id""",
                    (bot, ws, ch, name, reason, actor),
                )
                (added if cur.fetchone() else already).append(f"{ws}:{ch}")
    except UserDirectoryError:
        raise
    except Exception as exc:
        raise UserDirectoryError("database_unavailable") from exc
    return {"bot": bot, "added": added, "already": already}


def remove_sources(*, bot: str, channels: list[dict], reason: str, actor: str,
                   connect=None) -> dict:
    """채널을 근거에서 해제한다. 줄은 남는다. 등록되지 않은 채널은 건너뛰고 센다."""
    bot = _bot(bot)
    items = _channels(channels)
    reason = _text(reason, limit=500)
    actor = _text(actor, limit=200).lower()
    removed, missing = [], []
    try:
        with (connect or _connect)() as conn, conn.cursor() as cur:
            for ws, ch, _name in items:
                cur.execute(
                    """UPDATE bot_source_channel
                          SET removed_at = now(), removed_by = %s, remove_reason = %s
                        WHERE bot = %s AND workspace = %s AND channel_id = %s
                          AND removed_at IS NULL RETURNING id""",
                    (actor, reason, bot, ws, ch),
                )
                (removed if cur.fetchone() else missing).append(f"{ws}:{ch}")
    except UserDirectoryError:
        raise
    except Exception as exc:
        raise UserDirectoryError("database_unavailable") from exc
    return {"bot": bot, "removed": removed, "missing": missing}


# ---------------------------------------------------------------------------
# 보조 이메일 — 회사 메일이 아닌 주소로 가입한 Slack 계정을 잇는다
# ---------------------------------------------------------------------------
#
# 평문은 저장하지 않는다. 대조용 해시와 화면용 가린 주소만(`identity.email_hash`·
# `email_hint`). 응답·감사 기록에도 평문을 싣지 않는다.

_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]+$")
#: 한 사람에게 열어 둘 수 있는 보조 이메일 수
MAX_ALT_EMAILS = 3


def _alt_email(row: dict) -> dict:
    return {
        "id": row["id"], "empNo": row["emp_no"], "hint": row["email_hint"],
        "reason": row["reason"], "addedBy": row["added_by"], "addedAt": row["added_at"],
        "removedAt": row["removed_at"], "removedBy": row["removed_by"],
        "removeReason": row["remove_reason"],
        "state": "removed" if row["removed_at"] is not None else "active",
    }


def list_alt_emails(*, emp_no: str, connect=None) -> dict:
    """한 사람의 보조 이메일 — 열린 것과 이력(최근 순)."""
    emp_no = _text(emp_no, limit=40)
    try:
        with (connect or _connect)() as conn, conn.cursor() as cur:
            cur.execute("""SELECT * FROM employee_alt_email WHERE emp_no = %s
                            ORDER BY coalesce(removed_at, added_at) DESC, id DESC LIMIT 100""",
                        (emp_no,))
            rows = [_alt_email(dict(r)) for r in cur.fetchall()]
    except UserDirectoryError:
        raise
    except Exception as exc:
        raise UserDirectoryError("database_unavailable") from exc
    return {"empNo": emp_no, "altEmails": [r for r in rows if r["state"] == "active"],
            "history": rows}


def add_alt_email(*, emp_no: str, email: str, reason: str, actor: str,
                  connect=None) -> dict:
    """보조 이메일을 등록한다. 봇은 다음 사용(또는 계정 동기화) 때 이 주소로 잇는다."""
    from .. import identity

    emp_no = _text(emp_no, limit=40)
    address = identity.normalize_email(email)
    if not _EMAIL.fullmatch(address) or len(address) > 200:
        raise UserDirectoryError("alt_email_invalid")
    reason = _text(reason, limit=500)
    actor = _text(actor, limit=200).lower()
    digest, hint = identity.email_hash(address), identity.email_hint(address)
    try:
        with (connect or _connect)() as conn, conn.cursor() as cur:
            cur.execute("SELECT active FROM employee WHERE emp_no = %s FOR SHARE", (emp_no,))
            emp = cur.fetchone()
            if emp is None:
                raise UserDirectoryError("employee_not_found")
            if not emp["active"]:
                raise UserDirectoryError("employee_inactive")
            # 누군가의 회사 메일이면 이미 그 사람에게 이어진다. 보조로 두 번 걸면
            # 한 주소가 두 사번을 가리켜 아무에게도 안 이어진다.
            cur.execute("""SELECT 1 FROM employee
                            WHERE email IS NOT NULL AND lower(btrim(email)) = %s LIMIT 1""",
                        (address,))
            if cur.fetchone() is not None:
                raise UserDirectoryError("alt_email_is_company")
            cur.execute("""SELECT emp_no FROM employee_alt_email
                            WHERE email_hash = %s AND removed_at IS NULL""", (digest,))
            if cur.fetchone() is not None:
                raise UserDirectoryError("alt_email_taken")
            cur.execute("""SELECT count(*) AS n FROM employee_alt_email
                            WHERE emp_no = %s AND removed_at IS NULL""", (emp_no,))
            if int(cur.fetchone()["n"]) >= MAX_ALT_EMAILS:
                raise UserDirectoryError("alt_email_limit")
            cur.execute(
                """INSERT INTO employee_alt_email (emp_no, email_hash, email_hint, reason, added_by)
                   VALUES (%s, %s, %s, %s, %s) RETURNING *""",
                (emp_no, digest, hint, reason, actor),
            )
            return _alt_email(dict(cur.fetchone()))
    except UserDirectoryError:
        raise
    except Exception as exc:
        if exc.__class__.__name__ == "UniqueViolation":
            raise UserDirectoryError("alt_email_taken") from exc
        raise UserDirectoryError("database_unavailable") from exc


def remove_alt_email(alt_id: int, *, reason: str, actor: str, connect=None) -> dict:
    """보조 이메일을 해제한다. 줄은 남고, 그 사람의 `alt_email` 매핑은 지운다.

    다른 보조 이메일이 남아 있으면 그 주소로 가입한 계정은 다음 사용 때 다시 이어진다.
    일정 DM 수신 설정이 그 매핑을 물고 있으면 `identity_in_use` 로 거절한다 — 설정을
    조용히 지우지 않는다.
    """
    if type(alt_id) is not int or alt_id <= 0:
        raise UserDirectoryError("invalid_request")
    reason = _text(reason, limit=500)
    actor = _text(actor, limit=200).lower()
    try:
        with (connect or _connect)() as conn, conn.cursor() as cur:
            cur.execute("SELECT * FROM employee_alt_email WHERE id = %s FOR UPDATE", (alt_id,))
            row = cur.fetchone()
            if row is None:
                raise UserDirectoryError("alt_email_not_found")
            if row["removed_at"] is not None:
                raise UserDirectoryError("alt_email_removed")
            cur.execute(
                """UPDATE employee_alt_email
                      SET removed_at = now(), removed_by = %s, remove_reason = %s
                    WHERE id = %s RETURNING *""",
                (actor, reason, alt_id),
            )
            result = _alt_email(dict(cur.fetchone()))
            cur.execute(
                """DELETE FROM user_identity
                    WHERE emp_no = %s AND verified_by = 'alt_email'
                RETURNING workspace""",
                (row["emp_no"],),
            )
            result["unlinked"] = sorted(r["workspace"] for r in cur.fetchall())
            return result
    except UserDirectoryError:
        raise
    except Exception as exc:
        if exc.__class__.__name__ == "ForeignKeyViolation":
            raise UserDirectoryError("identity_in_use") from exc
        raise UserDirectoryError("database_unavailable") from exc


__all__ = [
    "CODES",
    "MAX_ALT_EMAILS",
    "VIEWS",
    "GrantRequest",
    "UserDirectoryError",
    "add_alt_email",
    "add_sources",
    "check",
    "grant",
    "list_alt_emails",
    "list_grants",
    "list_people",
    "list_sources",
    "remove_alt_email",
    "remove_sources",
    "revoke",
]

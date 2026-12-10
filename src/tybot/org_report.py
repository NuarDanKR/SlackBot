"""조직장 일일·주간 자동 보고 (B-109).

설계: `docs/design/shared-runtime-auto-digest.md` §I · 스키마 `deploy/sql/org_report_schema.sql`.

```text
report_policy(켜짐·시각) ─▶ 대상 조직(org_unit.kind team|hq) ─▶ 조직장(employee.position='공통')
                                    │                                  └▶ user_identity(Slack)
                                    ▼
          조직(본부면 하위 조직까지) 채널 ─▶ 그 기간 digest 섹션 항목 ─▶ org_report(채널 블록)
                                                                            │
                     받는 사람의 **현재 Slack 멤버십**으로 채널 블록을 거른다 ◀┘ ─▶ DM
```

지키는 선:

- **새로 요약하지 않는다.** 보고는 digest 항목(숫자·좌표·PII 검사 통과)을 채널 블록으로 묶은
  것이다. 모델 호출이 없으니 세대가 늘지 않고(원칙 1 조건 4) 재전송도 공짜다
- 여러 채널을 모은 보고라서 **받는 사람마다 채널 블록을 다시 거른다**(원칙 3). 판정은 보내는
  순간의 Slack 멤버십 — 그 채널 사람이 아니면 그 블록은 없다. 멤버십을 못 읽으면 보내지 않는다
- 항목마다 원문 날짜를, 블록마다 사람이 부르는 조직 이름(`channels.source_label`)을 붙인다(원칙 2)
- 조직장은 이름·직급 문자열로 추정하지 않는다. `position='공통'`(2026-12-08 오너 결정)과
  `user_identity` 매핑이 있는 사람만이다
- 일정 정본은 DB(`report_policy`)다. **기본은 꺼짐** — 운영자가 콘솔에서 켠다
- DB·로그에 보고 본문·사람 이름을 남기지 않는다. 오류는 고정 코드만
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from .channel_digest import KST

# 보고는 태영건설 조직에만 간다(2026-12-09 오너 결정 — 계열사·SPC 제외). 회사 코드는
# 조직 선택과 같은 상수를 쓴다 — 두 곳이 갈리면 「우리 조직」 이 둘이 된다.
from .orgsearch import OWN_COMPANY_CODE

logger = logging.getLogger("tybot.org_report")

KINDS = ("daily", "weekly")
#: 「조직장」 을 가리키는 직위 값(2026-12-08 오너 결정). manager_emp_no 는 절반이 비어 쓰지 않는다.
MANAGER_POSITION = "공통"
TARGET_KINDS = ("team", "hq")
SECTION_TITLES = {
    "important": "중요사항",
    "achievements": "성과",
    "issues": "현안",
    "problems": "문제점",
    "risks": "위험요인",
    "schedule": "일정",
    "figures": "금액·수치",
}
#: 한 블록(채널)에 싣는 항목 상한. 넘는 것은 개수만 밝힌다.
BLOCK_ITEMS_MAX = 12
#: Slack 메시지 하나의 본문 상한(여유를 둔다).
MESSAGE_MAX_CHARS = 3_500
MAX_ATTEMPTS = 5


# ---------------------------------------------------------------------------
# 대상
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Recipient:
    emp_no: str
    workspace: str
    slack_user: str


@dataclass
class Target:
    org_code: str
    org_name: str
    kind: str
    recipients: list[Recipient] = field(default_factory=list)


_TARGETS_SQL = """SELECT o.code, o.name, o.kind, e.emp_no, i.workspace, i.slack_user
  FROM org_unit o
  JOIN employee e ON e.org_code = o.code AND e.active AND e.position = %s
  JOIN user_identity i ON i.emp_no = e.emp_no
 WHERE o.active AND o.kind = ANY(%s) AND o.company_code = %s
 ORDER BY o.code, e.emp_no, i.workspace"""

_SCOPE_SQL = """WITH RECURSIVE tree(code) AS (
    SELECT code FROM org_unit WHERE code = %s AND active AND company_code = %s
    UNION
    SELECT o.code FROM org_unit o JOIN tree t ON o.parent_code = t.code
     WHERE o.active AND o.company_code = %s
)
SELECT code FROM tree"""


def targets(conn) -> list[Target]:
    """보고를 받을 조직과 조직장. Slack 매핑이 없는 조직장은 보낼 곳이 없어 빠진다."""
    with conn.cursor() as cur:
        cur.execute(_TARGETS_SQL, (MANAGER_POSITION, list(TARGET_KINDS), OWN_COMPANY_CODE))
        rows = cur.fetchall()
    out: dict[str, Target] = {}
    for r in rows:
        t = out.setdefault(r["code"], Target(r["code"], r["name"], r["kind"]))
        rec = Recipient(r["emp_no"], r["workspace"], r["slack_user"])
        if rec not in t.recipients:
            t.recipients.append(rec)
    return list(out.values())


def org_scope(conn, org_code: str) -> set[str]:
    """그 조직과 하위 조직 코드(대문자). 본부 보고는 소속 팀 채널까지 묶는다."""
    with conn.cursor() as cur:
        cur.execute(_SCOPE_SQL, (org_code, OWN_COMPANY_CODE, OWN_COMPANY_CODE))
        return {str(r["code"]).upper() for r in cur.fetchall()}


# ---------------------------------------------------------------------------
# 채널 → 조직
# ---------------------------------------------------------------------------


def channel_name(root: Path | str, workspace: str, channel_id: str) -> str:
    """아카이브 원문 머리의 채널 이름. 못 찾으면 빈 값(그 채널은 조직에 묶이지 않는다)."""
    from . import channel_digest as cd
    from .archive.store import load_doc

    for path in reversed(cd._raw_files(Path(root), workspace, channel_id)):
        try:
            doc = load_doc(path)
        except Exception:  # noqa: BLE001 - 깨진 파일 하나가 보고 전체를 막지 않는다
            continue
        if doc.workspace == workspace and (doc.channel_id or "") == channel_id and doc.channel:
            return doc.channel
    return ""


@dataclass(frozen=True)
class OrgChannel:
    workspace: str
    channel_id: str
    name: str
    org_code: str

    @property
    def label(self) -> str:
        from .channels import source_label

        return source_label(self.name)


def org_channels(conn, root, active: list[tuple[str, str]]) -> list[OrgChannel]:
    """수집 중인 채널마다 이름에서 조직 코드를 읽는다. 규칙 밖 이름은 어느 조직에도 안 묶인다."""
    from .channels import parse

    out = []
    for workspace, channel_id in active:
        name = channel_name(root, workspace, channel_id)
        spec = parse(name) if name else None
        if spec is None:
            continue
        out.append(OrgChannel(workspace, channel_id, name, spec.org_code.upper()))
    return out


# ---------------------------------------------------------------------------
# 묶기
# ---------------------------------------------------------------------------


def period_of(kind: str, today: date) -> date:
    """보고 기간 시작일. 일일 = **오늘**, 주간 = 끝난 최근 주의 월요일.

    일일(17시)은 그날 00:00 ~ 보고 실행 시각을 다룬다(2026-12-10, P1-1). 그날 digest 는 보고
    직전에 `report_day_digest.finalize_for_report` 가 확정한다 — 밤 배치는 끝나지 않은 오늘을
    만들지 않는다. 17시 이후 원문은 다음 날 밤 정규 digest 가 그날을 다시 만들 때 들어가고
    (당일 판은 stale), 이 보고는 다시 보내지 않는다(`report_day_digest` 머리말의 정책).
    주간(월 07:30)은 직전에 끝난 주 그대로다.
    """
    if kind == "daily":
        return today
    from .channel_week_digest import last_complete_week

    return last_complete_week(today)


_DAY_ROWS = """SELECT id, workspace, channel_id, sections FROM channel_day_digest
 WHERE stale_at IS NULL AND day = %s
   AND (workspace, channel_id) IN (SELECT * FROM unnest(%s::text[], %s::text[]))"""

_WEEK_ROWS = """SELECT id, workspace, channel_id, sections FROM channel_week_digest
 WHERE stale_at IS NULL AND week_start = %s
   AND (workspace, channel_id) IN (SELECT * FROM unnest(%s::text[], %s::text[]))"""


def _item_day(refs) -> str:
    for ref in refs or ():
        path = str((ref or {}).get("document_path") or "")
        stem = path.rsplit("/", 1)[-1].removesuffix(".md")
        try:
            return date.fromisoformat(stem).isoformat()
        except ValueError:
            continue
    return ""


def assemble(conn, kind: str, start: date, channels: list[OrgChannel]) -> tuple[list[dict], list]:
    """채널 블록과 넣은 digest 행 id. 항목이 없는 채널은 블록을 만들지 않는다."""
    if not channels:
        return [], []
    by_key = {(c.workspace, c.channel_id): c for c in channels}
    sql = _DAY_ROWS if kind == "daily" else _WEEK_ROWS
    with conn.cursor() as cur:
        cur.execute(sql, (start, [c.workspace for c in channels], [c.channel_id for c in channels]))
        rows = cur.fetchall()
    blocks, used = [], []
    for row in sorted(rows, key=lambda r: (r["workspace"], r["channel_id"])):
        ch = by_key.get((row["workspace"], row["channel_id"]))
        sections = row.get("sections") or {}
        if ch is None or not isinstance(sections, dict):
            continue
        items = []
        for key, title in SECTION_TITLES.items():
            for item in sections.get(key) or ():
                if not isinstance(item, dict) or not item.get("refs"):
                    continue  # 좌표를 잃은 항목은 근거가 아니다(조건 1)
                items.append(
                    {
                        "section": key,
                        "title": title,
                        "text": str(item.get("text") or ""),
                        "day": _item_day(item.get("refs")),
                        "refs": item["refs"],
                    }
                )
        if not items:
            continue
        used.append(row["id"])
        blocks.append(
            {
                "workspace": ch.workspace,
                "channelId": ch.channel_id,
                # 보내는 순간 이 행이 아직 현재인지 다시 본다(원문 수정 → stale → 블록 제외).
                "digestId": row["id"],
                "label": ch.label,
                "items": items,
            }
        )
    return blocks, used


def report_revision(org_code: str, kind: str, start: date, used: list) -> str:
    raw = json.dumps([org_code, kind, start.isoformat(), sorted(used)], ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def report_id(org_code: str, kind: str, start: date, revision: str) -> str:
    key = f"{org_code}|{kind}|{start.isoformat()}|{revision}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]


_INSERT_REPORT = """INSERT INTO org_report
    (id, org_code, kind, period_start, report_revision, blocks, channel_count, item_count)
    VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s)
    ON CONFLICT (id) DO NOTHING"""

_INSERT_DELIVERY = """INSERT INTO org_report_delivery
    (report_id, channel, recipient_emp_no, workspace, slack_user)
    VALUES (%s, 'slack', %s, %s, %s)
    ON CONFLICT (report_id, channel, recipient_emp_no) DO NOTHING"""

_ALREADY = """SELECT 1 FROM org_report_delivery d JOIN org_report r ON r.id = d.report_id
 WHERE r.org_code = %s AND r.kind = %s AND r.period_start = %s
   AND d.recipient_emp_no = %s AND d.status IN ('sent', 'empty') LIMIT 1"""


@dataclass
class PlanStats:
    orgs: int = 0
    reports: int = 0
    deliveries: int = 0
    empty_orgs: int = 0

    def to_json(self) -> dict:
        return {
            "orgs": self.orgs,
            "reports": self.reports,
            "deliveries": self.deliveries,
            "emptyOrgs": self.empty_orgs,
        }


def view_owned_orgs(conn) -> frozenset[str]:
    """본부장 관점 보고(B-110)가 켜져 있으면 그 본부들. 조직장 보고는 그 본부를 건너뛴다.

    본부장에게 DM 이 두 통(조직장 보고 · 관점 보고) 가지 않게 한다. 관점 정책을 읽지 못하면
    (스키마 미적용) 빈 집합 — 조직장 보고가 전처럼 간다. 꺼진 것을 켜진 것으로 읽으면 본부장은
    아무 보고도 못 받는다.
    """
    from . import perspective_report as pr

    try:
        policy = pr.load_policy(conn)
    except Exception:  # noqa: BLE001
        conn.rollback()
        return frozenset()
    if not (policy.get("hq_head") or {}).get("enabled"):
        return frozenset()
    return frozenset(pr.PERSPECTIVES["hq_head"].orgs)


def plan(conn, root, kind: str, start: date, *, active=None) -> PlanStats:
    """조직마다 보고를 만들고(없으면) 받는 사람마다 전달을 큐에 넣는다. 멱등이다.

    이미 그 기간 보고를 받은 사람에게는 다시 넣지 않는다 — 원문이 바뀌어 지문이 달라져도
    같은 기간을 두 번 보내지 않는다(재전송은 콘솔에서 명시적으로).
    """
    from . import channel_digest_batch as batch

    if kind not in KINDS:
        raise ValueError(kind)
    stats = PlanStats()
    active = batch.active_channels(conn) if active is None else active
    channels = org_channels(conn, root, active)
    handed_over = view_owned_orgs(conn)
    for target in targets(conn):
        if target.org_code in handed_over:
            continue  # 본부장은 VIPBot 관점 보고 한 통만 받는다(B-110, 2026-12-10 오너 결정)
        stats.orgs += 1
        scope = org_scope(conn, target.org_code)
        mine = [c for c in channels if c.org_code in scope]
        blocks, used = assemble(conn, kind, start, mine)
        if not blocks:
            stats.empty_orgs += 1
            continue
        rev = report_revision(target.org_code, kind, start, used)
        rid = report_id(target.org_code, kind, start, rev)
        with conn.cursor() as cur:
            cur.execute(
                _INSERT_REPORT,
                (
                    rid,
                    target.org_code,
                    kind,
                    start,
                    rev,
                    json.dumps(blocks, ensure_ascii=False),
                    len(blocks),
                    sum(len(b["items"]) for b in blocks),
                ),
            )
            stats.reports += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            for rec in target.recipients:
                cur.execute(_ALREADY, (target.org_code, kind, start, rec.emp_no))
                if cur.fetchone():
                    continue
                cur.execute(_INSERT_DELIVERY, (rid, rec.emp_no, rec.workspace, rec.slack_user))
                stats.deliveries += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        conn.commit()
    return stats


# ---------------------------------------------------------------------------
# 보내기
# ---------------------------------------------------------------------------


def member_channels(client, slack_user: str) -> set[str] | None:
    """받는 사람이 **지금** 속한 채널 ID. 못 읽으면 `None` — 보내지 않는다(막는 쪽이 기본)."""
    out: set[str] = set()
    cursor = ""
    try:
        while True:
            got = client.users_conversations(
                user=slack_user,
                types="public_channel,private_channel",
                exclude_archived=True,
                limit=1000,
                cursor=cursor or None,
            )
            out.update(str(c.get("id") or "") for c in got.get("channels") or ())
            cursor = str((got.get("response_metadata") or {}).get("next_cursor") or "")
            if not cursor:
                return out
    except Exception as exc:  # noqa: BLE001
        logger.warning("멤버십 조회 실패 code=%s", type(exc).__name__)
        return None


def visible_blocks(blocks: list[dict], workspace: str, channels: set[str]) -> list[dict]:
    """받는 사람이 속한 채널 블록만. 다른 워크스페이스 블록은 그 워크스페이스 멤버십을 모르므로 뺀다."""
    return [b for b in blocks if b.get("workspace") == workspace and b.get("channelId") in channels]


def slack_escape(text: str) -> str:
    """Slack 제어 문자를 글자로 바꾼다. digest 문장에 `<!channel>`·`<http://…|링크>` 가 있어도
    알림·위장 링크가 되지 않는다(원문은 사람이 쓴 것이라 무엇이든 들어 있을 수 있다)."""
    return str(text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_block(block: dict) -> str:
    """채널 블록 하나. 항목은 digest 문장 그대로, 끝에 출처(조직 이름·원문 날짜)."""
    from .sensitive_mask import mask_sensitive

    items = block.get("items") or []
    label = slack_escape(block.get("label") or block.get("channelId"))
    lines = [f"\n*{label}*"]
    for item in items[:BLOCK_ITEMS_MAX]:
        # 저장된 블록을 다시 읽어 그린다 — 코드가 만든 칸(제목·날짜)도 글자로 바꾼다.
        day = f" (📄{slack_escape(item['day'])})" if item.get("day") else ""
        title = slack_escape(item.get("title"))
        lines.append(
            f"• [{title}] {slack_escape(mask_sensitive(str(item.get('text') or '')).text)}{day}"
        )
    if len(items) > BLOCK_ITEMS_MAX:
        lines.append(f"• 외 {len(items) - BLOCK_ITEMS_MAX}건")
    days = sorted({i["day"] for i in items if i.get("day")})
    span = days[0] if len(days) == 1 else (f"{days[0]}~{days[-1]}" if days else "")
    span = slack_escape(span)
    lines.append(f"출처: {label}" + (f", 📄채널 기록({span})" if span else ""))
    return "\n".join(lines)


def report_head(title: str, kind: str, start: date) -> str:
    title = slack_escape(title)
    if kind == "daily":
        # 당일 보고 — 보고 시각 이후 대화는 다음 날 밤 정리에 들어가고, 이 보고는 다시 안 간다.
        return f"📋 {title} 일일 보고 · {start.isoformat()} (당일, 보고 시각까지)"
    return f"📋 {title} 주간 보고 · {start.isoformat()} 주"


def clip(text: str) -> str:
    if len(text) <= MESSAGE_MAX_CHARS:
        return text
    return (
        text[: MESSAGE_MAX_CHARS - 40].rstrip()
        + "\n…(길어서 줄였습니다. 콘솔에서 전체를 볼 수 있습니다)"
    )


def render(org_name: str, kind: str, start: date, blocks: list[dict]) -> str:
    """Slack 본문. 머리 · 안내 한 줄 · 채널 블록들."""
    parts = [
        report_head(org_name, kind, start),
        "봇이 채널 기록을 자동으로 정리했습니다. 숫자·날짜는 원문을 따릅니다.",
    ]
    parts.extend(render_block(block) for block in blocks)
    return clip("\n".join(parts))


@dataclass
class SendStats:
    sent: int = 0
    empty: int = 0
    retried: int = 0
    failed: int = 0

    def to_json(self) -> dict:
        return {
            "sent": self.sent,
            "empty": self.empty,
            "retried": self.retried,
            "failed": self.failed,
        }


_DUE = """SELECT d.id, d.workspace, d.slack_user, d.attempts, r.org_code, r.kind,
       r.period_start, r.blocks, o.name AS org_name
  FROM org_report_delivery d
  JOIN org_report r ON r.id = d.report_id
  LEFT JOIN org_unit o ON o.code = r.org_code
 WHERE d.status = 'queued' AND d.channel = 'slack' AND d.next_attempt_at <= now()
 ORDER BY d.id
 LIMIT %s
 FOR UPDATE OF d SKIP LOCKED"""

_MARK = """UPDATE org_report_delivery
   SET status = %s, attempts = attempts + 1, error_code = %s, shown_channels = %s,
       sent_at = CASE WHEN %s = 'sent' THEN now() ELSE sent_at END,
       next_attempt_at = %s, updated_at = now()
 WHERE id = %s"""

#: 다시 해도 안 되는 Slack 오류.
PERMANENT = frozenset(
    {"user_not_found", "account_inactive", "not_allowed_token_type", "missing_scope", "no_client"}
)


def _code(exc: Exception) -> str:
    resp = getattr(exc, "response", None)
    code = ""
    if resp is not None:
        try:
            code = str(resp.get("error") or "")
        except Exception:  # noqa: BLE001
            code = ""
    return (code or type(exc).__name__.lower())[:64]


def current_blocks(conn, kind: str, blocks: list[dict]) -> list[dict]:
    """digest 행이 아직 현재(stale 아님)인 블록만. digest 좌표가 없는 블록은 뺀다(막는 쪽).

    보고는 계획 때 만들어 두고 나중에 보낸다. 그 사이 원문이 고쳐지거나 지워져 digest 가
    stale 이 되면, 그 블록은 이제 원문에 없는 내용일 수 있다(원칙 1 조건 3).
    """
    ids = [str(b.get("digestId") or "") for b in blocks if b.get("digestId")]
    if not ids:
        return []
    table = "channel_day_digest" if kind == "daily" else "channel_week_digest"
    with conn.cursor() as cur:
        cur.execute(f"SELECT id FROM {table} WHERE id = ANY(%s) AND stale_at IS NULL", (ids,))
        live = {r["id"] for r in cur.fetchall()}
    return [b for b in blocks if b.get("digestId") in live]


def send_due(conn, clients: dict, *, limit: int = 50, now: datetime | None = None) -> SendStats:
    """큐에 있는 전달을 보낸다. 한 건마다 커밋한다."""
    now = now or datetime.now(KST)
    stats = SendStats()
    with conn.cursor() as cur:
        cur.execute(_DUE, (limit,))
        rows = cur.fetchall()
    for row in rows:
        client = clients.get(row["workspace"])
        status, code, shown, retry_at = "failed", "", 0, now
        if client is None:
            code = "no_client"
        else:
            channels = member_channels(client, row["slack_user"])
            if channels is None:
                status, code = "queued", "membership_unreadable"
            else:
                blocks = visible_blocks(row["blocks"] or [], row["workspace"], channels)
                blocks = current_blocks(conn, row["kind"], blocks)
                shown = len(blocks)
                if not blocks:
                    status = "empty"
                else:
                    text = render(
                        row["org_name"] or row["org_code"], row["kind"], row["period_start"], blocks
                    )
                    try:
                        opened = client.conversations_open(users=row["slack_user"])
                        dm = (opened.get("channel") or {}).get("id")
                        client.chat_postMessage(
                            channel=dm, text=text, unfurl_links=False, unfurl_media=False
                        )
                        status = "sent"
                    except Exception as exc:  # noqa: BLE001
                        code = _code(exc)
                        status = "failed" if code in PERMANENT else "queued"
        if status == "queued":
            if int(row["attempts"]) + 1 >= MAX_ATTEMPTS:
                status = "failed"
            else:
                retry_at = now + timedelta(minutes=5 * (2 ** int(row["attempts"])))
        with conn.cursor() as cur:
            cur.execute(_MARK, (status, code, shown, status, retry_at, row["id"]))
        conn.commit()
        if status == "sent":
            stats.sent += 1
        elif status == "empty":
            stats.empty += 1
        elif status == "queued":
            stats.retried += 1
        else:
            stats.failed += 1
    return stats


# ---------------------------------------------------------------------------
# 일정
# ---------------------------------------------------------------------------


def load_policy(conn) -> dict[str, dict]:
    with conn.cursor() as cur:
        cur.execute("SELECT kind, enabled, local_time, weekday FROM report_policy")
        return {r["kind"]: dict(r) for r in cur.fetchall()}


def due_kinds(policy: dict[str, dict], now: datetime) -> list[str]:
    """지금 만들 보고 종류. 그날(주간은 그 요일) 정한 시각이 지났으면 대상이다.

    시각이 지난 뒤 몇 번을 돌아도 괜찮다 — 보고·전달이 멱등이라 두 번 보내지 않는다.
    """
    local = now.astimezone(KST)
    out = []
    for kind in KINDS:
        p = policy.get(kind)
        if not p or not p.get("enabled"):
            continue
        if kind == "weekly" and local.isoweekday() != int(p.get("weekday") or 0):
            continue
        if local.time() >= p["local_time"]:
            out.append(kind)
    return out


def prepare_daily(
    conn, root, now: datetime, kinds: list[str], *, forced: str | None = None, finalize=None
) -> tuple[list[str], list[str]]:
    """일일 보고를 계획하기 **전에** 당일 digest 를 확정한다(P1-1).

    돌려주는 것: (조직장 보고 종류, 관점 보고 종류). 다른 digest 실행이 잠금을 쥐고 있어
    확정하지 못하면(`busy`) 두 쪽 모두에서 일일을 뺀다 — 확정 전 digest 로 보고를 만들지
    않고 다음 회차(5분 뒤)가 다시 본다. 확정은 하루 한 번이라 그 뒤 회차는 모델을 부르지 않는다.
    """
    from . import perspective_report as pr
    from . import report_day_digest as rdd

    try:
        view_policy = pr.load_policy(conn)
    except Exception:  # noqa: BLE001 - 관점 스키마 미적용이면 조직장 보고만
        conn.rollback()
        view_policy = {}
    enabled = {k: p for k, p in view_policy.items() if p.get("enabled")}
    if forced:
        view_kinds = [forced] if enabled else []
    elif enabled:
        view_kinds = pr.due_kinds(load_policy(conn), view_policy, now)
    else:
        view_kinds = []
    daily_views = (
        sorted(k for k, p in enabled.items() if "daily" in p.get("kinds", []))
        if "daily" in view_kinds
        else []
    )
    org_daily = "daily" in kinds
    if not (org_daily or daily_views):
        return list(kinds), view_kinds
    result = (finalize or rdd.finalize_for_report)(
        conn, root, now.date(), org_daily=org_daily, perspective_keys=daily_views
    )
    logger.info("당일 digest 확정 %s", result)
    if result.get("state") == "busy":
        return [k for k in kinds if k != "daily"], [k for k in view_kinds if k != "daily"]
    return list(kinds), view_kinds


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="조직장 자동 보고(정책이 켜진 것만)")
    ap.add_argument("--dry-run", action="store_true", help="대상·보고 수만 센다(쓰지 않음)")
    ap.add_argument("--kind", choices=KINDS, help="정책·시각과 무관하게 이 종류만 계획한다")
    ap.add_argument("--limit", type=int, default=50)
    args = ap.parse_args(argv)
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"), format="%(message)s")

    from .envfile import load_env_file

    load_env_file()
    url = os.getenv("DATABASE_URL", "").strip()
    archive = os.getenv("ARCHIVE_DIR", "").strip()
    if not url or not archive:
        logger.error("DATABASE_URL·ARCHIVE_DIR 이 필요합니다.")
        return 2

    import psycopg

    from .schedule_dm import build_clients
    from .workspaces import ConfigError, load_workspaces

    now = datetime.now(KST)
    with psycopg.connect(url, row_factory=psycopg.rows.dict_row) as conn:
        kinds = [args.kind] if args.kind else due_kinds(load_policy(conn), now)
        if args.dry_run:
            for t in targets(conn):
                logger.info("대상 org=%s recipients=%d", t.org_code, len(t.recipients))
            logger.info("만들 종류=%s", ",".join(kinds) or "-")
            conn.rollback()
            return 0
        # 일일은 당일 digest 를 먼저 확정한다(같은 batch 경로·batch 예산, 하루 한 번).
        kinds, view_kinds = prepare_daily(conn, archive, now, kinds, forced=args.kind)
        for kind in kinds:
            stats = plan(conn, archive, kind, period_of(kind, now.date()))
            logger.info("보고 계획 kind=%s %s", kind, stats.to_json())
        try:
            clients = build_clients(load_workspaces())
        except ConfigError as exc:
            logger.error("워크스페이스 설정 오류: %s", exc)
            return 2
        result = send_due(conn, clients, limit=args.limit, now=now)
        # B-110: VIPBot 관점 보고(CEO·CFO·본부장). 관점 정책이 꺼져 있으면 아무것도 안 한다.
        from . import perspective_report

        views = perspective_report.run(conn, archive, now, kinds=view_kinds, limit=args.limit)
    logger.info("보고 발송 %s", result.to_json())
    logger.info("관점 보고 %s", views)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

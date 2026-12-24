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
    "check": "확인필요",  # 맨 아래(2026-12-24 오너 결정)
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


def one_per_person(recipients: list[Recipient], workspaces=None) -> list[Recipient]:
    """사번마다 한 사람. `workspaces` 를 주면 그 안의 매핑만(첫 것). 같은 사람에게 두 통 없다."""
    allowed = None if workspaces is None else set(workspaces)
    out: dict[str, Recipient] = {}
    for rec in recipients:
        if allowed is not None and rec.workspace not in allowed:
            continue
        out.setdefault(rec.emp_no, rec)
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
    """보고 기간 시작일. 일일 = **전날**, 주간 = 끝난 최근 주의 월요일.

    2026-12-16 오너 결정: 월 07:30 = 주간(직전 완료 주), 화~금 07:30 = 일간(전날 하루분, KST).
    전날 digest 는 밤 04:10 정규 digest(`tybot-channel-digest`)가 만든다 — 보고가 따로 확정하지
    않는다(옛 17시 당일 확정 `report_day_digest` 는 보고 경로에서 쓰지 않는다). 금요일 하루분은
    월요일 주간이 덮는다.
    """
    if kind == "daily":
        return today - timedelta(days=1)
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


def assemble(
    conn, kind: str, start: date, channels: list[OrgChannel], *, root=None
) -> tuple[list[dict], list]:
    """채널 블록과 넣은 digest 행 id. 항목이 없는 채널은 블록을 만들지 않는다.

    `root`(아카이브 뿌리)를 주면 첨부 좌표를 문 항목에 원본 파일 링크(`files`)를 단다
    (`file_link` — 저장된 좌표로만, 그 블록 채널의 첨부만). 못 찾으면 달지 않고 옛 표시로 그린다.
    """
    from . import file_link

    if not channels:
        return [], []
    by_key = {(c.workspace, c.channel_id): c for c in channels}
    sql = _DAY_ROWS if kind == "daily" else _WEEK_ROWS
    with conn.cursor() as cur:
        cur.execute(sql, (start, [c.workspace for c in channels], [c.channel_id for c in channels]))
        rows = cur.fetchall()
    blocks, used = [], []
    link_cache: dict = {}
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
                entry = {
                    "section": key,
                    "title": title,
                    "text": str(item.get("text") or ""),
                    "day": _item_day(item.get("refs")),
                    "refs": item["refs"],
                }
                if root is not None and _from_attachment(entry):
                    files = file_link.links_for_refs(
                        root,
                        item["refs"],
                        workspace=ch.workspace,
                        channel_id=ch.channel_id,
                        cache=link_cache,
                    )
                    if files:
                        entry["files"] = files
                items.append(entry)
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

_INSERT_ANY_DELIVERY = """INSERT INTO org_report_delivery
    (report_id, channel, recipient_emp_no, workspace, slack_user)
    VALUES (%s, %s, %s, %s, %s)
    ON CONFLICT (report_id, channel, recipient_emp_no, workspace) DO NOTHING"""

#: 같은 (조직, 종류, 기간, 경로, 받는 사람, 워크스페이스)의 전달 — 판(revision)이 달라도 한 기간이다.
#: 워크스페이스까지 보는 까닭: 팀별 중요사항은 한 사람이 계정 있는 VIPBot 워크스페이스마다 한 통씩
#: 받는다(2026-12-24 오너 결정). 다른 보고는 받는 사람을 사번마다 하나로 줄인 뒤 넣으므로 같다.
_PERIOD_DELIVERIES = """SELECT d.id, d.report_id, d.status, d.error_code
  FROM org_report_delivery d JOIN org_report r ON r.id = d.report_id
 WHERE r.org_code = %s AND r.kind = %s AND r.period_start = %s AND d.channel = %s
   AND d.recipient_emp_no = %s AND d.workspace = %s
 ORDER BY d.id"""

_SUPERSEDE = """UPDATE org_report_delivery
   SET status = 'cancelled', error_code = 'superseded', updated_at = now()
 WHERE id = ANY(%s) AND status = 'queued'"""


def period_deliveries(
    conn, org_code: str, kind: str, start: date, channel: str, emp_no: str, workspace: str
):
    """그 기간·받는 사람(워크스페이스별)의 전달 행(상태·오류 코드). 본문은 읽지 않는다."""
    with conn.cursor() as cur:
        cur.execute(_PERIOD_DELIVERIES, (org_code, kind, start, channel, emp_no, workspace))
        return list(cur.fetchall())


def queue_delivery(
    conn,
    report_id_: str,
    org_code: str,
    kind: str,
    start: date,
    channel: str,
    rec: Recipient,
    skipped: dict | None = None,
) -> int:
    """받는 사람·기간마다 **한 통만** 큐에 넣는다. 넣었으면 1.

    - 그 기간에 이미 `sent` 가 있으면 넣지 않는다 — 원문이 바뀌어 판이 달라져도 같은 기간을
      두 번 보내지 않는다(재전송은 콘솔에서 명시적으로)
    - 같은 판에 이미 행이 있으면(상태 무관) 그대로 둔다 — UNIQUE 와 같은 뜻
    - 다른 판의 `queued` 가 남아 있으면 `cancelled`(superseded) 로 내리고 새 판을 넣는다.
      두 판이 모두 큐에 있으면 같은 기간 DM 이 두 통 간다(2026-12-16 결함)
    - `empty`·`failed` 는 받은 것이 아니다. 새 판에서 볼 블록이 생겼으면 다시 넣는다
      (전에는 `empty` 가 그 기간을 영원히 막았다)

    `skipped` 를 주면 넣지 않은 까닭을 센다(`already_sent`·`already_<상태>`) — 「계획은 됐는데
    0 통」 이 로그에서 설명되게 한다.
    """
    rows = period_deliveries(conn, org_code, kind, start, channel, rec.emp_no, rec.workspace)
    why = ""
    if any(r["status"] == "sent" for r in rows):
        why = "already_sent"
    else:
        same = [r for r in rows if r["report_id"] == report_id_]
        if same:
            why = f"already_{same[0]['status']}"
    if why:
        if skipped is not None:
            skipped[why] = skipped.get(why, 0) + 1
        return 0
    old = [r["id"] for r in rows if r["status"] == "queued"]
    with conn.cursor() as cur:
        if old:
            cur.execute(_SUPERSEDE, (old,))
        cur.execute(
            _INSERT_ANY_DELIVERY, (report_id_, channel, rec.emp_no, rec.workspace, rec.slack_user)
        )
        return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0


@dataclass
class PlanStats:
    orgs: int = 0
    reports: int = 0
    deliveries: int = 0
    empty_orgs: int = 0
    #: 받는 사람이 없어 만들지 않은 단위(관점 보고).
    no_recipient: int = 0
    #: 큐에 넣지 않은 받는 사람의 사유별 수(예: 조직장 보고가 이미 간 본부장).
    skipped: dict = field(default_factory=dict)

    def to_json(self) -> dict:
        out = {
            "orgs": self.orgs,
            "reports": self.reports,
            "deliveries": self.deliveries,
            "emptyOrgs": self.empty_orgs,
        }
        if self.no_recipient:
            out["noRecipient"] = self.no_recipient
        if self.skipped:
            out["skipped"] = dict(sorted(self.skipped.items()))
        return out


def plan(
    conn,
    root,
    kind: str,
    start: date,
    *,
    active=None,
    workspaces: list[str] | None = None,
) -> PlanStats:
    """조직마다 보고를 만들고(없으면) 받는 사람마다 전달을 큐에 넣는다. 멱등이다.

    이미 그 기간 보고를 받은 사람에게는 다시 넣지 않는다(`queue_delivery`).

    조직장 보고는 VIPBot 관점 보고와 **무관하게 늘** 보낸다(2026-12-16 오너 결정 — VIPBot 권한이
    있는 조직장은 VIPBot 조직별 요약도 받아 둘 다 받는다). 12-10 「본부장은 한 통」은 폐기했다.
    중복 방지는 같은 전달 경로(slack)·같은 받는 사람·같은 기간 단위다.

    `workspaces`(TYBot 이 연결된 워크스페이스)를 주면 받는 사람마다 그 안의 Slack 매핑 하나로
    보낸다. 여러 워크스페이스에 매핑된 사람은 워크스페이스 이름순 첫 매핑으로 큐에 들어가는데,
    그곳에 TYBot 이 없으면 `no_client` 로 영구 실패했다(2026-12-16 결함).
    """
    from . import channel_digest_batch as batch

    if kind not in KINDS:
        raise ValueError(kind)
    stats = PlanStats()
    active = batch.active_channels(conn) if active is None else active
    channels = org_channels(conn, root, active)
    for target in targets(conn):
        recipients = one_per_person(target.recipients, workspaces)
        missing = len({r.emp_no for r in target.recipients}) - len(recipients)
        if missing:
            stats.skipped["no_tybot_workspace"] = stats.skipped.get("no_tybot_workspace", 0) + missing
        if not recipients:
            continue
        stats.orgs += 1
        scope = org_scope(conn, target.org_code)
        mine = [c for c in channels if c.org_code in scope]
        blocks, used = assemble(conn, kind, start, mine, root=root)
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
        for rec in recipients:
            stats.deliveries += queue_delivery(
                conn, rid, target.org_code, kind, start, "slack", rec, stats.skipped
            )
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


def _from_attachment(item: dict) -> bool:
    """첨부 정본 좌표(`{"kind": "attachment", …}`)를 문 항목인가."""
    return any(
        isinstance(ref, dict) and ref.get("kind") == "attachment" for ref in item.get("refs") or ()
    )


#: 위계 들여쓰기 한 칸 — em space(U+2003). Slack 은 줄 앞 일반 공백을 앱·모바일에서 다르게
#: 다루지만 em space 는 글자라 어디서나 같은 폭으로 남는다. 인용(`>`)은 한 단계뿐이라 쓰지 않는다.
INDENT = "\u2003"
#: 항목 줄 하나에 링크로 적는 첨부 파일 수.
ITEM_FILES_MAX = 2
#: 출처 줄에 링크로 적는 첨부 파일 수.
SOURCE_FILES_MAX = 3


def attachment_marks(item: dict) -> list[str]:
    """첨부를 근거로 문 항목의 표시 — 원본 파일 링크(`📎<링크|이름>`). 링크가 없으면 옛 표시."""
    from . import file_link

    if not _from_attachment(item):
        return []
    return file_link.render_many(item.get("files"), limit=ITEM_FILES_MAX) or [
        file_link.PLAIN_MARK
    ]


def source_attachments(items) -> list[str]:
    """출처 줄의 첨부 — 링크가 있는 파일은 링크로, 링크를 못 만든 첨부 항목이 있으면 옛 표시 하나."""
    from . import file_link

    cited = [i for i in items if _from_attachment(i)]
    if not cited:
        return []
    marks = file_link.render_many(
        [f for i in cited for f in (i.get("files") or ())], limit=SOURCE_FILES_MAX
    )
    if any(not file_link.render_many(i.get("files"), limit=1) for i in cited):
        marks.append(file_link.PLAIN_MARK)
    return marks


def item_day_mark(item: dict, kind: str) -> list[str]:
    """항목 끝 날짜 표시. **일일은 없다** — 보고 전체가 그 하루분이라 항목마다 같은 날짜가 붙으면
    읽을 것만 늘린다(2026-12-23 사용자 결정). 주간은 항목마다 원문 날짜가 달라 무엇이 언제
    있었는지가 정보이므로 짧게 `12-17` 만 남긴다(이모지 없이). 출처 줄의 날짜·링크는 그대로다(원칙 2).
    """
    day = str(item.get("day") or "")
    if kind == "daily" or not day:
        return []
    short = day[5:] if len(day) == 10 and day[4] == "-" else day
    return [slack_escape(short)]


def render_block(block: dict, depth: int = 0, kind: str = "daily") -> str:
    """채널 블록 하나. 항목은 digest 문장 그대로, 끝에 출처(조직 이름·원문 날짜·첨부 링크).

    `depth` 는 위계 깊이다 — 채널 이름이 그 깊이, 항목·출처가 한 칸 더 안쪽(`INDENT`).
    """
    from .sensitive_mask import mask_sensitive

    pad = INDENT * max(0, depth)
    inner = pad + INDENT
    items = block.get("items") or []
    label = slack_escape(block.get("label") or block.get("channelId"))
    lines = [f"\n{pad}*{label}*"]
    for item in items[:BLOCK_ITEMS_MAX]:
        # 저장된 블록을 다시 읽어 그린다 — 코드가 만든 칸(제목·날짜)도 글자로 바꾼다.
        marks = item_day_mark(item, kind)
        marks.extend(attachment_marks(item))
        day = f" ({' · '.join(marks)})" if marks else ""
        title = slack_escape(item.get("title"))
        lines.append(
            f"{inner}• [{title}] "
            f"{slack_escape(mask_sensitive(str(item.get('text') or '')).text)}{day}"
        )
    if len(items) > BLOCK_ITEMS_MAX:
        lines.append(f"{inner}• 외 {len(items) - BLOCK_ITEMS_MAX}건")
    days = sorted({i["day"] for i in items if i.get("day")})
    span = days[0] if len(days) == 1 else (f"{days[0]}~{days[-1]}" if days else "")
    span = slack_escape(span)
    tail = source_attachments(items)
    lines.append(
        f"{inner}출처: {label}"
        + (f", 📄채널 기록({span})" if span else "")
        + "".join(f", {m}" for m in tail)
    )
    return "\n".join(lines)


def report_head(title: str, kind: str, start: date) -> str:
    title = slack_escape(title)
    if kind == "daily":
        # 전날 하루분(밤 정규 digest 가 만든 판) — 2026-12-16 오너 결정.
        return f"📋 {title} 일일 보고 · {start.isoformat()} (전날)"
    return f"📋 {title} 주간 보고 · {start.isoformat()} 주"


def clip(text: str) -> str:
    if len(text) <= MESSAGE_MAX_CHARS:
        return text
    return (
        text[: MESSAGE_MAX_CHARS - 40].rstrip()
        + "\n…(길어서 줄였습니다. 콘솔에서 전체를 볼 수 있습니다)"
    )


def render(
    org_name: str, kind: str, start: date, blocks: list[dict], *, head: str = ""
) -> str:
    """Slack 본문. 머리 · 안내 한 줄 · 채널 블록들. `head` 를 주면 머리를 바꾼다(시험 발송)."""
    parts = [
        head or report_head(org_name, kind, start),
        "봇이 채널 기록을 자동으로 정리했습니다. 숫자·날짜는 원문을 따릅니다.",
    ]
    parts.extend(render_block(block, kind=kind) for block in blocks)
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


#: 일일 보고 요일 기본값(ISO, 1=월) — 화~금(2026-12-16 오너 결정). 월요일은 주간이 덮는다.
DAILY_WEEKDAYS = (2, 3, 4, 5)


def load_policy(conn) -> dict[str, dict]:
    """보고 정책. `weekdays` 열이 아직 없으면(스키마 적용 전 회차) 일일 기본 요일로 읽는다."""
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT kind, enabled, local_time, weekday, weekdays, updated_at FROM report_policy"
            )
            return {r["kind"]: dict(r) for r in cur.fetchall()}
    except Exception:  # noqa: BLE001 - 열 추가 전: 옛 열만 읽는다
        conn.rollback()
    with conn.cursor() as cur:
        cur.execute("SELECT kind, enabled, local_time, weekday, updated_at FROM report_policy")
        return {r["kind"]: {**dict(r), "weekdays": None} for r in cur.fetchall()}


def daily_weekdays(p: dict | None) -> tuple[int, ...]:
    got = (p or {}).get("weekdays")
    try:
        days = tuple(sorted({int(d) for d in got or () if 1 <= int(d) <= 7}))
    except (TypeError, ValueError):
        days = ()
    return days or DAILY_WEEKDAYS


def weekly_slot(p: dict | None, now: datetime) -> datetime | None:
    """이번 ISO 주(월~일)의 주간 보고 시각(KST). 요일·시각이 없으면 None."""
    if not p or p.get("local_time") is None:
        return None
    try:
        weekday = int(p.get("weekday") or 0)
    except (TypeError, ValueError):
        return None
    if not 1 <= weekday <= 7:
        return None
    local = now.astimezone(KST)
    day = local.date() - timedelta(days=local.isoweekday() - weekday)
    return datetime.combine(day, p["local_time"], tzinfo=KST)


def daily_slot(p: dict | None, now: datetime) -> datetime | None:
    """오늘의 일일 보고 시각(KST). 오늘이 일일 요일(기본 화~금)이 아니면 None."""
    if not p or p.get("local_time") is None:
        return None
    local = now.astimezone(KST)
    if local.isoweekday() not in daily_weekdays(p):
        return None
    return datetime.combine(local.date(), p["local_time"], tzinfo=KST)


def report_slot(kind: str, p: dict | None, now: datetime) -> datetime | None:
    return weekly_slot(p, now) if kind == "weekly" else daily_slot(p, now)


def is_catchup(p: dict | None, now: datetime) -> bool:
    """정한 요일이 지난 같은 주의 회차인가 — 놓친 주간 보고를 보충하는 회차."""
    slot = weekly_slot(p, now)
    return slot is not None and now.astimezone(KST).date() > slot.date()


def enabled_before(updated_at, slot: datetime | None) -> bool:
    """정책이 이번 주 보고 시각 **전부터** 지금 값이었나. 모르면(값 없음) 그렇다고 본다.

    보충은 「켜져 있었는데 못 보낸 것」 만이다. 목요일에 켠 주간 정책이 지난주 보고를 바로
    보내면 운영자가 예상하지 못한 DM 이 된다 — 그 주는 다음 정한 요일부터다.
    """
    if updated_at is None or slot is None:
        return True
    if getattr(updated_at, "tzinfo", None) is None:
        updated_at = updated_at.replace(tzinfo=KST)
    return updated_at <= slot


def due_kinds(policy: dict[str, dict], now: datetime) -> list[str]:
    """지금 만들 보고 종류(2026-12-16 오너 결정: 월 07:30 주간, 화~금 07:30 일간).

    - 일일: 오늘이 일일 요일(`weekdays`, 기본 화~금)이고 정한 시각이 지났으면 그날 자정까지 대상.
      기간은 전날이라 놓친 회차(예: 화 07:30 실패)는 **그날 안에만** 보충되고 다음 날로 넘지 않는다
    - 주간: 정한 요일·시각부터 그 주 일요일까지 대상(놓친 주간 보고 보충). 기간은 끝난 최근 주
      하나(`period_of`). 정한 요일이 지난 뒤의 보충 회차는 그 시각 전부터 켜져 있었을 때만
    시각이 지난 뒤 몇 번을 돌아도 괜찮다 — 받는 사람·기간마다 한 통(`queue_delivery`).
    """
    local = now.astimezone(KST)
    out = []
    for kind in KINDS:
        p = policy.get(kind)
        if not p or not p.get("enabled"):
            continue
        slot = report_slot(kind, p, now)
        if slot is None or local < slot:
            continue
        if kind == "weekly" and is_catchup(p, now) and not enabled_before(p.get("updated_at"), slot):
            continue
        out.append(kind)
    return out


#: 보고를 미루는 digest 상태. 나머지(ready·digest_partial·digest_missing·unknown)는 보낸다.
DIGEST_HOLD = frozenset({"digest_pending", "digest_incomplete"})
WEEKLY_HOLD = DIGEST_HOLD
#: 정한 시각에서 이만큼 지나도 밤 digest 가 끝나지 않으면 있는 digest 로 보낸다(미완 표시).
#: 일일은 그날 안에 보내야 하므로 짧게, 주간은 하루.
DIGEST_GRACE = {"daily": timedelta(hours=3), "weekly": timedelta(days=1)}
WEEKLY_GRACE = DIGEST_GRACE["weekly"]

_NIGHTLY_SINCE = """SELECT state FROM digest_run
 WHERE kind = 'nightly' AND started_at >= %s
 ORDER BY id DESC"""


def digest_state(conn, kind: str, start: date, now: datetime, slot: datetime | None) -> str:
    """보고 기간(start 일·주)의 digest 가 준비됐나.

    일일(전날)·주간(끝난 주) digest 는 밤 digest 실행(`tybot-channel-digest`, 04:10)이 만든다.
    기간이 끝난 뒤(다음 날·다음 월요일 00:00 KST 이후) 시작한 밤 실행 중 `done` 이 하나라도 있으면
    준비됐다. 없으면 정한 시각 + `DIGEST_GRACE` 까지 미룬다 — 일부 채널만 만든 digest 로 보내면
    같은 기간을 다시 보내지 않으므로 나머지가 영영 빠진다. 그 뒤에는 있는 것으로 보낸다.
    """
    length = timedelta(days=7 if kind == "weekly" else 1)
    period_end = datetime.combine(start + length, datetime.min.time(), tzinfo=KST)
    try:
        with conn.cursor() as cur:
            cur.execute(_NIGHTLY_SINCE, (period_end,))
            states = [str(r["state"]) for r in cur.fetchall()]
    except Exception:  # noqa: BLE001 - 원장을 못 읽으면 있는 digest 로 보낸다
        conn.rollback()
        return "unknown"
    if "done" in states:
        return "ready"
    if slot is not None and now >= slot + DIGEST_GRACE[kind]:
        return "digest_partial" if states else "digest_missing"
    if not states or states[0] == "running":
        return "digest_pending"
    return "digest_incomplete"


def weekly_digest_state(conn, start: date, now: datetime, slot: datetime | None) -> str:
    return digest_state(conn, "weekly", start, now, slot)


def prepare_periods(
    conn, now: datetime, kinds: list[str], view_kinds: list[str], *, policy=None, forced=None
) -> tuple[list[str], list[str], dict[str, str]]:
    """계획하기 전에 그 기간 digest 가 준비됐는지 본다. 안 됐으면 그 종류를 두 쪽 모두 미룬다.

    돌려주는 것: (조직장 보고 종류, 관점 보고 종류, 종류별 상태 코드). `--kind` 로 직접 돌리면
    운영자가 정한 것이라 미루지 않는다.
    """
    kinds, view_kinds, states = list(kinds), list(view_kinds), {}
    wanted = [k for k in KINDS if k in kinds or k in view_kinds]
    if not wanted:
        return kinds, view_kinds, states
    if forced:
        return kinds, view_kinds, {k: "forced" for k in wanted}
    policy = load_policy(conn) if policy is None else policy
    for kind in wanted:
        start = period_of(kind, now.astimezone(KST).date())
        state = digest_state(conn, kind, start, now, report_slot(kind, policy.get(kind), now))
        states[kind] = state
        if state in DIGEST_HOLD:
            kinds = [k for k in kinds if k != kind]
            view_kinds = [k for k in view_kinds if k != kind]
    return kinds, view_kinds, states


def view_kinds_due(conn, policy: dict, now: datetime, forced: str | None = None) -> list[str]:
    """관점 보고(VIPBot) 종류. 시각·요일은 조직장 정책을 따르되 켜짐은 관점 정책이 정한다."""
    from . import perspective_report as pr

    try:
        view_policy = pr.load_policy(conn)
    except Exception:  # noqa: BLE001 - 관점 스키마 미적용이면 조직장 보고만
        conn.rollback()
        return []
    if not any(p.get("enabled") for p in view_policy.values()):
        return []
    if forced:
        return [forced]
    return pr.due_kinds(policy, view_policy, now)


def run_once(
    conn,
    archive,
    now: datetime,
    *,
    clients: dict,
    vip_clients=None,
    forced: str | None = None,
    limit: int = 50,
    period: date | None = None,
    tybot: bool = True,
    ensure: bool = True,
) -> dict:
    """타이머 한 회차: 정책 → digest 준비 확인 → 계획 → 발송(조직장 TYBot, 관점 VIPBot).

    `vip_clients` 가 None 이면 관점 정책이 켜져 있을 때만 VIPBot 클라이언트를 만든다.
    결과는 수량과 고정 사유 코드뿐이다(로그·콘솔용).

    운영자 수동 실행(`--kind`)용 인자 — `period` 는 기간 시작일을 바꾸고(지난 기간 다시 만들기,
    주간은 그 주 월요일로), `tybot=False` 면 TYBot 조직장 보고를 계획하지 않는다(VIPBot 만).
    `--kind` 는 정책과 무관하게 돌아서, 조직장 보고가 꺼져 있어도 전 조직장에게 DM 이 갔다.

    VIPBot 팀별 중요사항(exec_teams)은 계획 전에 빠진 VIP 근거 채널 digest 를 기간마다 한 번
    보충하고(`exec_team_watch.ensure_digests`), VIP 채널이 다 준비됐으면 밤 digest 보류를 푼다.
    """
    from . import perspective_report

    policy = load_policy(conn)
    kinds = ([forced] if forced else due_kinds(policy, now)) if tybot else []
    view_kinds = view_kinds_due(conn, policy, now, forced)
    out: dict = {}
    if not kinds:
        out["reason"] = (
            "tybot_skipped"
            if not tybot
            else "not_due"
            if any((p or {}).get("enabled") for p in policy.values())
            else "policy_off"
        )
    due_views = list(view_kinds)
    kinds, view_kinds, states = prepare_periods(
        conn, now, kinds, view_kinds, policy=policy, forced=forced
    )
    if states:
        out["digest"] = states
    if ensure and due_views:
        from . import exec_team_watch

        try:
            topped, released = exec_team_watch.ensure_digests(
                conn, archive, now, due_views, states, period=period
            )
        except Exception as exc:  # noqa: BLE001 - 보충 실패가 보고를 막지 않는다(있는 digest 로)
            conn.rollback()
            logger.warning("VIP digest 보충 단계 오류 code=%s", type(exc).__name__)
            topped, released = {"error": type(exc).__name__}, []
        if topped:
            out["vipTopup"] = topped
        view_kinds += [k for k in released if k not in view_kinds]
    vip = perspective_report.clients_if_enabled(conn) if vip_clients is None else vip_clients
    planned, periods = {}, {}
    for kind in kinds:
        start = _start(kind, now, period)
        periods[kind] = start.isoformat()
        stats = plan(conn, archive, kind, start, workspaces=sorted(clients))
        planned[kind] = stats.to_json()
    out["planned"] = planned
    if periods:
        # 일일은 **전날**이다. 「오늘 것을 보냈는데 안 왔다」 를 가르려면 기간이 로그에 있어야 한다.
        out["periods"] = periods
    if not clients:
        out["tybotClients"] = 0
    out["sent"] = send_due(conn, clients, limit=limit, now=now).to_json()
    # 관점 정책이 꺼져 있으면 아무것도 안 한다.
    out["views"] = perspective_report.run(
        conn,
        archive,
        now,
        kinds=view_kinds,
        limit=limit,
        clients=vip,
        period=_start(view_kinds[0], now, period) if period and view_kinds else None,
        forced=bool(forced),
    )
    return out


def _start(kind: str, now: datetime, period: date | None) -> date:
    """기간 시작일 — `period` 가 없으면 실제 회차와 같다(일일 = 전날, 주간 = 끝난 주 월요일)."""
    from .exec_team_watch import period_start

    return period_start(kind, now, period)


def explain(result: dict) -> list[str]:
    """조직장 보고(TYBot)가 한 통도 안 나간 회차의 까닭(사람이 읽는 문장). 나갔으면 빈 목록.

    2026-12-17: `--kind daily` 로 돌렸는데 아무 것도 안 왔다는 보고가 있었다. 결과 JSON 의
    수량만으로는 「digest 가 없어 보고를 안 만들었다」(emptyOrgs)와 「보고는 만들었는데 볼 채널이
    없다」(empty)와 「이미 보낸 기간」(already_sent)이 한눈에 갈리지 않는다.
    """
    sent = result.get("sent") or {}
    if sent.get("sent"):
        return []
    out = []
    if result.get("reason"):
        out.append(f"정책 단계: {result['reason']}")
    for kind, state in (result.get("digest") or {}).items():
        if state in DIGEST_HOLD:
            out.append(f"{kind}: digest 준비 안 됨({state}) — 보고를 미룸")
    if result.get("tybotClients") == 0:
        out.append("TYBot 워크스페이스 클라이언트가 하나도 없음(토큰 설정 확인)")
    periods = result.get("periods") or {}
    for kind, stats in (result.get("planned") or {}).items():
        period = periods.get(kind, "?")
        orgs, empty = int(stats.get("orgs") or 0), int(stats.get("emptyOrgs") or 0)
        if not orgs:
            out.append(f"{kind}({period}): 받을 조직장이 TYBot 워크스페이스에 없음")
        elif empty == orgs:
            out.append(
                f"{kind}({period}): 대상 조직 {orgs}곳 모두 그 기간 digest 항목 없음 — 보고를 만들지 않음"
            )
        else:
            out.append(
                f"{kind}({period}): 보고 {orgs - empty}곳·새 전달 {stats.get('deliveries', 0)}건"
                f"(digest 없음 {empty}곳)"
            )
        for code, n in sorted((stats.get("skipped") or {}).items()):
            out.append(f"  넣지 않음 {code}={n}")
    if sent.get("empty"):
        out.append(f"받는 사람이 볼 채널 블록 없음(empty) {sent['empty']}건 — 조직장이 그 채널 멤버가 아님")
    if sent.get("failed"):
        out.append(f"Slack 발송 실패 {sent['failed']}건(콘솔 보고 목록의 오류 코드)")
    if sent.get("retried"):
        out.append(f"재시도 대기 {sent['retried']}건")
    return out


def _frames(exc: BaseException, limit: int = 6) -> str:
    """예외 위치만(파일:줄 함수) — 메시지·지역 값 없이. 마지막 몇 단계."""
    import traceback

    tb = traceback.extract_tb(exc.__traceback__)[-limit:]
    return " < ".join(f"{Path(f.filename).name}:{f.lineno} {f.name}" for f in reversed(tb))


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(
        description="조직장 자동 보고(정책이 켜진 것만) · --test-to 로 지정 사용자에게 시험 발송"
    )
    ap.add_argument(
        "--dry-run", action="store_true", help="단계별 수량·미발송 사유만 센다(쓰지 않음)"
    )
    ap.add_argument("--kind", choices=KINDS, help="정책·시각과 무관하게 이 종류만 계획한다")
    ap.add_argument("--limit", type=int, default=50)
    test = ap.add_argument_group(
        "시험 발송", "지정한 Slack 사용자에게만 보고를 DM 한다(전달 행·정책 변경 없음, 권한은 그대로)"
    )
    test.add_argument(
        "--test-to", action="append", default=[], metavar="SLACK_ID", help="받을 Slack 사용자 ID"
    )
    test.add_argument("--test-workspace", default="", help="그 사용자의 워크스페이스 키")
    test.add_argument(
        "--org", action="append", default=[], metavar="CODE", help="조직 코드(없으면 앞 몇 곳)"
    )
    test.add_argument(
        "--date",
        type=date.fromisoformat,
        help="기간(일일=그날, 주간=그 주). 없으면 실제 회차와 같음. --kind 와 함께면 그 기간을 실제로"
        " 다시 계획·발송(이미 받은 사람에게는 다시 안 감)",
    )
    test.add_argument(
        "--bot",
        choices=("tybot", "vipbot", "both"),
        default="both",
        help="시험 발송 봇. 실제 회차에서는 vipbot 만 — TYBot 조직장 보고를 계획하지 않는다",
    )
    test.add_argument(
        "--view",
        choices=("org_head", "exec_teams"),
        default="org_head",
        help="VIPBot 보고 종류: org_head=조직장 관점(조직별) · exec_teams=팀별 중요사항(VIP 근거 채널 전 팀)",
    )
    test.add_argument("--max-orgs", type=int, default=3)
    ap.add_argument(
        "--vip-sources",
        action="store_true",
        help="읽기 전용 진단: VIP 근거 채널 등록과 --org 조직 채널의 포함 여부",
    )
    args = ap.parse_args(argv)
    if args.test_to or args.test_workspace:
        if not (args.test_to and args.test_workspace):
            ap.error("--test-to 와 --test-workspace 를 함께 주세요.")
    elif args.org and not args.vip_sources:
        ap.error("--org 는 시험 발송(--test-to)·--vip-sources 에서만 씁니다.")
    elif args.date and not args.kind:
        ap.error("--date 는 --kind 와 함께(그 기간 다시 만들기) 또는 시험 발송(--test-to)에서 씁니다.")
    elif args.bot == "tybot":
        ap.error("실제 회차의 --bot 은 vipbot(VIPBot 보고만)만 씁니다. 조직장 보고만은 지원하지 않습니다.")
    elif args.view != "org_head":
        ap.error("--view 는 시험 발송(--test-to)에서만 씁니다.")
    if args.view == "exec_teams":
        if args.bot == "tybot":
            ap.error("--view exec_teams 는 VIPBot 보고입니다(--bot vipbot).")
        if args.org:
            ap.error("--view exec_teams 는 VIP 근거 채널의 전 팀을 보냅니다(--org 없이).")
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
    if args.vip_sources:
        from . import report_test_send as ts

        with psycopg.connect(url, row_factory=psycopg.rows.dict_row) as conn:
            got = ts.vip_source_report(conn, archive, args.org or None)
            conn.rollback()
        for line in ts.vip_source_lines(got):
            print(line)
        return 0
    if args.test_to:
        return _test_main(args, url, archive, now)
    with psycopg.connect(url, row_factory=psycopg.rows.dict_row) as conn:
        if args.dry_run:
            # 단계별 수량과 미발송 사유만 센다(쓰지 않음, Slack·모델 호출 없음).
            from . import report_funnel

            got = report_funnel.funnel(conn, archive, now)
            got.pop("reasons", None)
            logger.info("%s", json.dumps(got, ensure_ascii=False, sort_keys=True))
            conn.rollback()
            return 0
        try:
            clients = build_clients(load_workspaces())
        except ConfigError as exc:
            logger.error("워크스페이스 설정 오류: %s", exc)
            return 2
        error, result = "", None
        try:
            result = run_once(
                conn,
                archive,
                now,
                clients=clients,
                forced=args.kind,
                limit=args.limit,
                period=args.date,
                tybot=args.bot != "vipbot",
            )
        except Exception as exc:  # noqa: BLE001 - 감시가 「회차가 죽었다」 를 남기고 알린 뒤 exit 1
            conn.rollback()
            error = type(exc).__name__
            # 예외 메시지는 싣지 않는다 — psycopg 오류의 DETAIL 에 사번·Slack ID 같은 값이 실린다.
            logger.error(
                "보고 회차 오류 code=%s sqlstate=%s at=%s",
                error,
                getattr(exc, "sqlstate", "") or "-",
                _frames(exc),
            )
        if result is not None:
            logger.info("보고 회차 %s", json.dumps(result, ensure_ascii=False, sort_keys=True))
            for line in explain(result):
                logger.info("보낸 조직장 보고 0통 — %s", line)
        _watch(conn, archive, now, clients, error)
    return 1 if error else 0


def _watch(conn, archive, now: datetime, clients: dict, error: str) -> None:
    """VIPBot 팀별 중요사항 감시(`exec_team_watch.check`). 감시 오류가 회차 결과를 바꾸지 않는다."""
    from . import exec_team_watch
    from .report_funnel import _vip_workspaces

    try:
        got = exec_team_watch.check(
            conn, archive, now, clients=clients, vip_workspaces=_vip_workspaces, error=error
        )
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        logger.warning("보고 감시 오류 code=%s", type(exc).__name__)
        return
    for row in got:
        if row.get("codes"):
            logger.info("보고 감시 %s", json.dumps(row, ensure_ascii=False, sort_keys=True))


def _test_main(args, url: str, archive: str, now: datetime) -> int:
    """`--test-to` 시험 발송. 정책·타이머와 무관하게 돌고 전달 행을 쓰지 않는다."""
    import psycopg

    from . import report_test_send as ts

    problem = ts.validate(args.test_workspace, args.test_to)
    if problem:
        logger.error("%s", problem)
        return 2
    kind = args.kind or "daily"
    bots = ts.BOTS if args.bot == "both" else (args.bot,)
    if args.view == "exec_teams":
        bots = ("vipbot",)
    tybot, vip = ts.clients_for(args.test_workspace, bots)
    with psycopg.connect(url, row_factory=psycopg.rows.dict_row) as conn:
        result = ts.run(
            conn,
            archive,
            workspace=args.test_workspace,
            slack_users=args.test_to,
            kind=kind,
            now=now,
            day=args.date,
            orgs=args.org or None,
            bots=bots,
            max_orgs=args.max_orgs,
            tybot_client=tybot,
            vip_client=vip,
            dry_run=args.dry_run,
            view=args.view,
        )
        if args.dry_run:
            conn.rollback()
    for line in ts.format_lines(result):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

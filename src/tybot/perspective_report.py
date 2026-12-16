"""VIPBot 관점 보고 — 본사 팀별 중요사항을 CEO·CFO·본부장 관점으로 묶어 DM 한다(B-110).

2026-12-10 오너 결정:

- 기획팀·프로젝트금융팀·법무팀 → **CEO 관점**, 회계팀·자금팀 → **CFO 관점**,
  토목·건축·투자사업본부 → **각 본부장 관점**
- 받는 사람은 **관점 주인**이다. CEO·CFO 는 콘솔에서 사번으로 지정하고, 본부장은 그 본부
  소속 `employee.position = '공통'` 인 사람이다(조직장 판정과 같은 규칙)
- **LLM 없이 조립한다.** 관점은 채널 digest 항목(성과·현안·문제점·위험요인 …)을 **고르고
  순서를 바꾸는 것**이다. 다시 요약하면 3세대·다채널 생성물이 되어 원칙 1 조건 4 를 어긴다

```text
perspective_policy(켜짐·종류) ─▶ 관점별 조직(코드 상수) ─▶ 조직(본부면 하위까지) 채널
        └▶ 받는 사람(CEO·CFO 지정 / 본부 '공통')        ─▶ 그 기간 digest 항목(관점 섹션만·관점 순서)
                                                          ─▶ org_report(org_code='view:…') ─▶ 전달(channel='vipbot')
보내는 순간: VIPBot 사용 권한(bot_access) + VIP 근거 채널(bot_source_channel)로 블록을 거른다 ─▶ VIPBot DM
```

권한은 VIPBot 답변과 **같은 두 문**이다(`vip_access`). 받는 사람이 VIPBot 을 못 쓰면 보내지
않고, VIP 근거 채널이 아닌 블록은 싣지 않는다. 판정은 보내는 순간에 다시 한다(원칙 3).

보고·전달 행은 조직장 보고(B-109) 표를 같이 쓴다 — 콘솔의 보고 목록·재전송이 그대로 된다.
전달 경로(`channel`)가 `vipbot` 이라 조직장 보고 발송기는 이 행을 건드리지 않는다.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from . import org_report as rep
from .channel_digest import KST
from .orgsearch import OWN_COMPANY_CODE

logger = logging.getLogger("tybot.perspective_report")

BOT = "vipbot"
DELIVERY_CHANNEL = "vipbot"
VIEW_PREFIX = "view:"


@dataclass(frozen=True)
class Perspective:
    key: str
    title: str
    #: 묶는 조직 코드. `per_org` 이면 조직마다 따로 보고(본부장), 아니면 한 보고에 묶는다.
    orgs: tuple[str, ...]
    #: 싣는 digest 섹션과 그 순서(`org_report.SECTION_TITLES` 의 키).
    sections: tuple[str, ...]
    per_org: bool = False
    #: 받는 사람을 콘솔 지정(`perspective_recipient`)으로 정하나. 아니면 그 조직의 '공통'.
    designated: bool = True


#: 2026-12-10 오너 결정. 조직 코드는 `org_unit.code`(태영건설). 이름이 아니라 코드로 묶는다 —
#: 조직 이름은 바뀌어도 코드는 남는다. 비활성 조직은 계획 때 빠진다.
PERSPECTIVES: dict[str, Perspective] = {
    "ceo": Perspective(
        "ceo",
        "CEO 관점",
        orgs=("ABB110", "N12001", "ABB270"),  # 기획팀 · 프로젝트금융팀 · 법무팀
        sections=("important", "risks", "problems", "issues", "achievements"),
    ),
    "cfo": Perspective(
        "cfo",
        "CFO 관점",
        orgs=("ABB210", "ABB220"),  # 회계팀 · 자금팀
        sections=("figures", "risks", "problems", "issues", "achievements", "important"),
    ),
    "hq_head": Perspective(
        "hq_head",
        "본부장 관점",
        orgs=("ABB300", "ABB500", "ABB1300"),  # 토목본부 · 건축본부 · 투자사업본부
        sections=("achievements", "issues", "problems", "risks", "important"),
        per_org=True,
        designated=False,
    ),
}


def view_code(perspective: str, org_code: str = "") -> str:
    return f"{VIEW_PREFIX}{perspective}" + (f":{org_code}" if org_code else "")


def parse_view(code: str) -> tuple[str, str] | None:
    """`view:ceo` → ("ceo", ""), `view:hq_head:ABB300` → ("hq_head", "ABB300"). 아니면 None."""
    if not str(code or "").startswith(VIEW_PREFIX):
        return None
    key, _, org = code[len(VIEW_PREFIX) :].partition(":")
    return (key, org) if key in PERSPECTIVES else None


# ---------------------------------------------------------------------------
# 정책·받는 사람
# ---------------------------------------------------------------------------


def load_policy(conn) -> dict[str, dict]:
    """관점마다 켜짐·종류. 행이 없으면 꺼짐(막는 쪽이 기본)."""
    with conn.cursor() as cur:
        cur.execute("SELECT perspective, enabled, kinds, updated_at FROM perspective_policy")
        rows = cur.fetchall()
    out = {}
    for r in rows:
        kinds = [k for k in (r.get("kinds") or []) if k in rep.KINDS]
        out[str(r["perspective"])] = {
            "enabled": bool(r.get("enabled")),
            "kinds": kinds,
            "updated_at": r.get("updated_at"),
        }
    return out


def catchup_policy(policy: dict[str, dict], report_policy: dict[str, dict], now: datetime):
    """주간 보충 회차(정한 요일이 지난 같은 주)면 그 시각 뒤에 켠 관점은 뺀다.

    조직장 보고의 `org_report.due_kinds` 와 같은 규칙을 관점마다 적용한다. 본부장 인계 판단
    (`hq_handover`)도 이 정책을 써야 「VIPBot 이 보낼 것」 으로 보고 넘겼는데 VIPBot 은 안 보내는
    경우가 생기지 않는다.
    """
    weekly = (report_policy or {}).get("weekly")
    if not rep.is_catchup(weekly, now):
        return policy
    slot = rep.weekly_slot(weekly, now)
    return {
        key: (
            p
            if rep.enabled_before(p.get("updated_at"), slot)
            else {**p, "kinds": [k for k in p.get("kinds", []) if k != "weekly"]}
        )
        for key, p in policy.items()
    }


_DESIGNATED_SQL = """SELECT r.emp_no, i.workspace, i.slack_user
  FROM perspective_recipient r
  JOIN employee e ON e.emp_no = r.emp_no AND e.active
  JOIN user_identity i ON i.emp_no = r.emp_no
 WHERE r.perspective = %s AND i.workspace = ANY(%s)
 ORDER BY r.emp_no, i.workspace"""

_HEAD_SQL = """SELECT e.emp_no, i.workspace, i.slack_user
  FROM org_unit o
  JOIN employee e ON e.org_code = o.code AND e.active AND e.position = %s
  JOIN user_identity i ON i.emp_no = e.emp_no
 WHERE o.code = %s AND o.active AND o.company_code = %s AND i.workspace = ANY(%s)
 ORDER BY e.emp_no, i.workspace"""


def _recipients(rows) -> list[rep.Recipient]:
    """사번마다 VIPBot 워크스페이스의 Slack 매핑 하나. 같은 사람에게 두 번 보내지 않는다."""
    out: dict[str, rep.Recipient] = {}
    for r in rows:
        out.setdefault(
            str(r["emp_no"]), rep.Recipient(str(r["emp_no"]), r["workspace"], r["slack_user"])
        )
    return list(out.values())


def recipients(
    conn, perspective: Perspective, vip_workspaces: list[str], org_code: str = ""
) -> list[rep.Recipient]:
    with conn.cursor() as cur:
        if perspective.designated:
            cur.execute(_DESIGNATED_SQL, (perspective.key, list(vip_workspaces)))
        else:
            cur.execute(
                _HEAD_SQL, (rep.MANAGER_POSITION, org_code, OWN_COMPANY_CODE, list(vip_workspaces))
            )
        return _recipients(cur.fetchall())


def org_names(conn, codes) -> dict[str, str]:
    """활성 태영건설 조직의 이름. 비활성·계열사 코드는 빠진다."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT code, name FROM org_unit WHERE code = ANY(%s) AND active AND company_code = %s",
            (list(codes), OWN_COMPANY_CODE),
        )
        return {str(r["code"]).upper(): str(r["name"]) for r in cur.fetchall()}


# ---------------------------------------------------------------------------
# 묶기
# ---------------------------------------------------------------------------


def shape(blocks: list[dict], perspective: Perspective, org_code: str, org_name: str) -> list[dict]:
    """조직장 보고 블록에서 관점 섹션만 남기고 관점 순서로 세운다. 항목이 없는 블록은 뺀다."""
    order = {key: i for i, key in enumerate(perspective.sections)}
    out = []
    for block in blocks:
        items = [i for i in block.get("items") or () if i.get("section") in order]
        if not items:
            continue
        items.sort(key=lambda i: order[i["section"]])  # 안정 정렬 — 섹션 안 순서는 digest 그대로
        out.append({**block, "items": items, "orgCode": org_code, "orgName": org_name})
    return out


@dataclass
class Unit:
    """보고 한 건 — 묶을 조직들과 받는 사람."""

    perspective: Perspective
    code: str
    orgs: list[str]
    recipients: list[rep.Recipient] = field(default_factory=list)


def units(conn, perspective: Perspective, vip_workspaces: list[str]) -> list[Unit]:
    if perspective.per_org:
        return [
            Unit(
                perspective,
                view_code(perspective.key, org),
                [org],
                recipients(conn, perspective, vip_workspaces, org),
            )
            for org in perspective.orgs
        ]
    return [
        Unit(
            perspective,
            view_code(perspective.key),
            list(perspective.orgs),
            recipients(conn, perspective, vip_workspaces),
        )
    ]


def plan(
    conn,
    root,
    kind: str,
    start: date,
    *,
    vip_workspaces: list[str],
    policy=None,
    active=None,
    summarizer=None,
) -> rep.PlanStats:
    """켜진 관점마다 보고를 만들고 받는 사람마다 전달을 큐에 넣는다. 멱등이다.

    `summarizer(unit, revision, report_id, start, blocks, org_names)` 를 주면 보고마다 관점 머리
    요약을 만든다(`perspective_summary.ensure` — 같은 입력이면 다시 부르지 않는다). 실패해도
    보고·전달은 그대로 — 보낼 때 요약이 없으면 조립만 간다.
    """
    from . import channel_digest_batch as batch

    if kind not in rep.KINDS:
        raise ValueError(kind)
    stats = rep.PlanStats()
    policy = load_policy(conn) if policy is None else policy
    wanted = [
        p
        for key, p in PERSPECTIVES.items()
        if (policy.get(key) or {}).get("enabled")
        and kind in (policy.get(key) or {}).get("kinds", [])
    ]
    if not wanted or not vip_workspaces:
        return stats
    active = batch.active_channels(conn) if active is None else active
    channels = rep.org_channels(conn, root, active)
    names = org_names(conn, {o for p in wanted for o in p.orgs})
    for perspective in wanted:
        for unit in units(conn, perspective, vip_workspaces):
            stats.orgs += 1
            if not any(org in names for org in unit.orgs):
                stats.skipped["org_inactive"] = stats.skipped.get("org_inactive", 0) + 1
                continue  # 묶을 조직이 모두 비활성·없음(예: 아직 없는 본부 코드)
            if not unit.recipients:
                stats.no_recipient += 1
                continue  # 받을 사람이 없으면 만들지 않는다(콘솔 「단계 현황」 이 사유를 보인다)
            blocks, used = [], []
            for org in unit.orgs:
                if org not in names:
                    continue
                scope = rep.org_scope(conn, org)
                mine = [c for c in channels if c.org_code in scope]
                got, ids = rep.assemble(conn, kind, start, mine)
                blocks.extend(shape(got, perspective, org, names[org]))
                used.extend(ids)
            if not blocks:
                stats.empty_orgs += 1
                continue
            rev, rid = _store(conn, unit, kind, start, blocks, used, stats)
            conn.commit()
            if summarizer is not None:
                summarizer(unit, rev, rid, start, blocks, set(names.values()))
    return stats


def _tybot_has(conn, unit: Unit, kind: str, start: date, emp_no: str) -> bool:
    """본부장 관점 보고 받는 사람에게 그 본부 조직장 보고(TYBot)가 이미 큐에 있거나 갔나.

    VIPBot 이 못 해 조직장 보고로 넘어간(`hq_handover` 대체) 사람에게 VIPBot 이 뒤늦게 또
    보내면 같은 기간 DM 이 두 통이다.
    """
    if not unit.perspective.per_org or len(unit.orgs) != 1:
        return False
    rows = rep.period_deliveries(conn, unit.orgs[0], kind, start, "slack", emp_no)
    return any(r["status"] in ("sent", "queued") for r in rows)


def _store(
    conn, unit: Unit, kind: str, start: date, blocks, used, stats: rep.PlanStats
) -> tuple[str, str]:
    rev = rep.report_revision(unit.code, kind, start, used)
    rid = rep.report_id(unit.code, kind, start, rev)
    with conn.cursor() as cur:
        cur.execute(
            rep._INSERT_REPORT,
            (
                rid,
                unit.code,
                kind,
                start,
                rev,
                json.dumps(blocks, ensure_ascii=False),
                len(blocks),
                sum(len(b["items"]) for b in blocks),
            ),
        )
        stats.reports += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    for rec in unit.recipients:
        if _tybot_has(conn, unit, kind, start, rec.emp_no):
            stats.skipped["tybot_delivered"] = stats.skipped.get("tybot_delivered", 0) + 1
            continue
        stats.deliveries += rep.queue_delivery(
            conn, rid, unit.code, kind, start, DELIVERY_CHANNEL, rec
        )
    return rev, rid


# ---------------------------------------------------------------------------
# 본부장 인계(B-110) — VIPBot 이 실제로 보낼 수 있을 때만 조직장 보고를 넘긴다
# ---------------------------------------------------------------------------

#: 넘긴다 — VIPBot 이 보낼 수 있다 / 이미 보냈다 / 큐에 있다(보내는 중).
HANDOVER_READY = "vip_ready"
HANDOVER_SENT = "vip_sent"
HANDOVER_PENDING = "vip_pending"
HANDOVER_SKIP = frozenset({HANDOVER_READY, HANDOVER_SENT, HANDOVER_PENDING})
#: 넘기지 않는다(조직장 보고가 간다) — 사유 코드.
HANDOVER_KIND_OFF = "vip_kind_off"  # 본부장 관점은 켜졌지만 이 종류(일일·주간)는 꺼짐
HANDOVER_UNVERIFIED = "vip_unverified"  # VIPBot 연결 목록을 받지 못해 확인 불가
HANDOVER_NO_CLIENT = "vip_no_client"  # VIPBot 이 연결된 워크스페이스가 없다
HANDOVER_ORG_INACTIVE = "vip_org_inactive"
HANDOVER_NO_RECIPIENT = "vip_no_recipient"  # VIPBot 워크스페이스에 그 사람 Slack 매핑이 없다
HANDOVER_NO_GRANT = "vip_no_grant"  # VIPBot 사용 권한 없음·만료·퇴직
HANDOVER_NO_SOURCE = "vip_no_source"  # VIP 근거 채널에 실을 블록이 없다
HANDOVER_FAILED = "vip_failed"  # VIPBot 으로 보냈는데 영구 실패
HANDOVER_EMPTY = "vip_empty"  # VIPBot 으로 보낼 때 볼 블록이 0


@dataclass
class HqHandover:
    """본부 하나의 인계 판단. 사번별 코드, 없으면 `default`."""

    default: str
    by_emp: dict[str, str] = field(default_factory=dict)

    def code(self, emp_no: str) -> str:
        return self.by_emp.get(emp_no, self.default)


def hq_handover(
    conn,
    kind: str,
    start: date,
    *,
    vip_workspaces: list[str] | None,
    channels: list | None = None,
    now: datetime | None = None,
    policy: dict | None = None,
) -> dict[str, HqHandover]:
    """본부장 관점 보고 후보 본부마다 사번별로 「VIPBot 에 넘길지」 를 정한다.

    본부장 관점이 꺼져 있으면 빈 dict — 조직장 보고가 전처럼 간다(인계 대상 아님).
    VIPBot 쪽이 실제로 보낼 수 있는지는 **비용 없이 볼 수 있는 것만** 본다: 종류 켜짐, VIPBot
    연결 워크스페이스, 그 워크스페이스의 Slack 매핑('공통'), VIPBot 사용 권한(`bot_access`),
    그 기간 본부 블록 중 VIP 근거 채널에 실을 것(stale 제외), 그리고 이미 보낸 VIPBot 전달 상태.
    보내는 순간의 권한·근거 재검사(`send_due`)는 그대로다 — 여기서 통과해도 거기서 막히면
    `vip_failed`·`vip_empty` 가 되어 다음 회차에 조직장 보고가 간다.
    """
    from . import bot_access

    try:
        policy = load_policy(conn) if policy is None else policy
        if now is not None and kind == "weekly":
            policy = catchup_policy(policy, rep.load_policy(conn), now)
    except Exception:  # noqa: BLE001 - 관점 스키마 미적용이면 인계 없음(조직장 보고가 간다)
        conn.rollback()
        return {}
    hq = policy.get("hq_head") or {}
    view = PERSPECTIVES["hq_head"]
    if not hq.get("enabled"):
        return {}
    if kind not in hq.get("kinds", []):
        return {org: HqHandover(HANDOVER_KIND_OFF) for org in view.orgs}
    if vip_workspaces is None:
        return {org: HqHandover(HANDOVER_UNVERIFIED) for org in view.orgs}
    if not vip_workspaces:
        return {org: HqHandover(HANDOVER_NO_CLIENT) for org in view.orgs}
    names = org_names(conn, view.orgs)
    sources = None
    out: dict[str, HqHandover] = {}
    for org in view.orgs:
        if org not in names:
            out[org] = HqHandover(HANDOVER_ORG_INACTIVE)
            continue
        decision = HqHandover(HANDOVER_NO_RECIPIENT)
        out[org] = decision
        visible = None
        for rec in recipients(conn, view, vip_workspaces, org):
            rows = rep.period_deliveries(
                conn, view_code(view.key, org), kind, start, DELIVERY_CHANNEL, rec.emp_no
            )
            statuses = {str(r["status"]) for r in rows}
            if "sent" in statuses:
                decision.by_emp[rec.emp_no] = HANDOVER_SENT
                continue
            if "queued" in statuses:
                decision.by_emp[rec.emp_no] = HANDOVER_PENDING
                continue
            if "failed" in statuses:
                decision.by_emp[rec.emp_no] = HANDOVER_FAILED
                continue
            if "empty" in statuses:
                decision.by_emp[rec.emp_no] = HANDOVER_EMPTY
                continue
            if not bot_access.decide_for_emp(conn, bot=BOT, emp_no=rec.emp_no).allowed:
                decision.by_emp[rec.emp_no] = HANDOVER_NO_GRANT
                continue
            if visible is None:
                if sources is None:
                    sources = bot_access.source_channels(conn, bot=BOT)
                visible = _vip_visible(conn, kind, start, org, names[org], channels, sources)
            decision.by_emp[rec.emp_no] = HANDOVER_READY if visible else HANDOVER_NO_SOURCE
    return out


def _vip_visible(conn, kind, start, org, name, channels, sources) -> int:
    """그 본부의 그 기간 블록 중 VIPBot 이 실을 수 있는 수(관점 섹션·근거 채널·stale 제외)."""
    if not sources:
        return 0
    scope = rep.org_scope(conn, org)
    mine = [c for c in channels or () if c.org_code in scope]
    got, _ids = rep.assemble(conn, kind, start, mine)
    shaped = shape(got, PERSPECTIVES["hq_head"], org, name)
    return len(rep.current_blocks(conn, kind, visible_blocks(shaped, sources)))


# ---------------------------------------------------------------------------
# 보내기
# ---------------------------------------------------------------------------


def title_of(org_code: str, org_names_by_code: dict[str, str] | None = None) -> str:
    parsed = parse_view(org_code)
    if parsed is None:
        return org_code
    key, org = parsed
    title = PERSPECTIVES[key].title
    if org:
        return f"{(org_names_by_code or {}).get(org, org)} {title}"
    return title


def render(title: str, kind: str, start: date, blocks: list[dict], *, summary: str = "") -> str:
    """조직마다 머리를 달고 채널 블록을 그린다. 블록 그리기는 조직장 보고와 같은 함수다.

    `summary` 는 받는 사람에게 보이는 문장만 남긴 관점 머리 요약이다(없으면 조립만).
    """
    parts = [
        rep.report_head(title, kind, start),
        "봇이 팀 채널 기록을 자동으로 정리했습니다. 숫자·날짜는 원문을 따릅니다.",
    ]
    if summary:
        parts.append("\n" + summary)
    current = None
    for block in blocks:
        name = str(block.get("orgName") or block.get("orgCode") or "")
        if name != current:
            parts.append(f"\n━ *{rep.slack_escape(name)}*")
            current = name
        parts.append(rep.render_block(block))
    return rep.clip("\n".join(parts))


def due_kinds(report_policy: dict[str, dict], policy: dict[str, dict], now: datetime) -> list[str]:
    """지금 만들 종류. 시각·요일은 조직장 보고 정책(`report_policy`)을 따르되 **켜짐은 보지 않는다**
    — CEO 보고를 받으려고 전 조직장 보고를 켜야 하면 안 된다. 켜짐은 관점 정책이 정한다."""
    wanted = {k for p in policy.values() if p.get("enabled") for k in p.get("kinds", [])}
    # 보충 회차의 「켠 시각」 판단은 관점마다 한다(`catchup_policy`). 조직장 정책을 언제 바꿨는지는
    # 관점 보고와 무관하다.
    forced = {
        k: {**v, "enabled": True, "updated_at": None}
        for k, v in report_policy.items()
        if k in wanted
    }
    return rep.due_kinds(forced, now)


def visible_blocks(blocks: list[dict], sources: frozenset[tuple[str, str]]) -> list[dict]:
    """VIP 근거 채널인 블록만. 근거 채널 목록이 비면 아무것도 싣지 않는다."""
    return [b for b in blocks if (b.get("workspace"), b.get("channelId")) in sources]


_DUE = """SELECT d.id, d.workspace, d.slack_user, d.attempts, r.org_code, r.kind,
       r.period_start, r.blocks, r.report_revision
  FROM org_report_delivery d
  JOIN org_report r ON r.id = d.report_id
 WHERE d.status = 'queued' AND d.channel = %s AND d.next_attempt_at <= now()
 ORDER BY d.id
 LIMIT %s
 FOR UPDATE OF d SKIP LOCKED"""

#: 다시 해도 안 되는 거절 — VIPBot 권한이 없거나 회수됐다.
PERMANENT = rep.PERMANENT | {
    "no_grant",
    "expired",
    "inactive_employee",
    "unknown_employee",
    "no_identity",
}


def _summary_for(conn, row: dict, stored: list[dict], shown: list[dict]) -> str:
    """이 수신자에게 보이는 문장만 남긴 머리 요약. 없거나 못 읽으면 빈 값(조립만 간다)."""
    from . import perspective_summary as ps

    key = ps.cache_key(
        str(row.get("report_revision") or ""), row["org_code"], row["period_start"].isoformat()
    )
    try:
        got = ps.load(conn, key)
    except Exception:  # noqa: BLE001 - 표가 없으면(스키마 미적용) 요약 없이
        conn.rollback()
        return ""
    if got is None:
        return ""
    lines, _code = got
    return ps.render_lines(ps.visible_lines(lines, stored, shown), stored)


def send_due(conn, clients: dict, *, limit: int = 50, now: datetime | None = None) -> rep.SendStats:
    """VIPBot 전달 큐를 보낸다. 받는 사람 권한·근거 채널을 보내는 순간 다시 본다."""
    from . import bot_access

    now = now or datetime.now(KST)
    stats = rep.SendStats()
    with conn.cursor() as cur:
        cur.execute(_DUE, (DELIVERY_CHANNEL, limit))
        rows = cur.fetchall()
    sources = bot_access.source_channels(conn, bot=BOT) if rows else frozenset()
    names = org_names(conn, {o for p in PERSPECTIVES.values() for o in p.orgs}) if rows else {}
    for row in rows:
        client = clients.get(row["workspace"])
        status, code, shown, retry_at = "failed", "", 0, now
        decision = bot_access.may_use_bot(
            conn, bot=BOT, workspace=row["workspace"], slack_user=row["slack_user"]
        )
        if client is None:
            code = "no_client"
        elif not decision.allowed:
            code = decision.code
            status = "failed" if code in PERMANENT else "queued"
        else:
            stored = row["blocks"] or []
            blocks = visible_blocks(stored, sources)
            blocks = rep.current_blocks(conn, row["kind"], blocks)
            shown = len(blocks)
            if not blocks:
                status = "empty"
            else:
                text = render(
                    title_of(row["org_code"], names),
                    row["kind"],
                    row["period_start"],
                    blocks,
                    summary=_summary_for(conn, row, stored, blocks),
                )
                try:
                    opened = client.conversations_open(users=row["slack_user"])
                    dm = (opened.get("channel") or {}).get("id")
                    client.chat_postMessage(
                        channel=dm, text=text, unfurl_links=False, unfurl_media=False
                    )
                    status = "sent"
                except Exception as exc:  # noqa: BLE001
                    code = rep._code(exc)
                    status = "failed" if code in PERMANENT else "queued"
        if status == "queued":
            if int(row["attempts"]) + 1 >= rep.MAX_ATTEMPTS:
                status = "failed"
            else:
                retry_at = now + timedelta(minutes=5 * (2 ** int(row["attempts"])))
        with conn.cursor() as cur:
            cur.execute(rep._MARK, (status, code, shown, status, retry_at, row["id"]))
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


def vip_clients() -> dict:
    """VIPBot 이 연결된 워크스페이스 → Slack 클라이언트. 실패한 워크스페이스만 빠진다."""
    from slack_sdk import WebClient

    from .console.bot_identity import runtime_tokens, runtime_workspaces

    out = {}
    try:
        workspaces = runtime_workspaces(BOT)
    except Exception as exc:  # noqa: BLE001
        logger.warning("VIPBot 연결 목록을 읽지 못함 err=%s", type(exc).__name__)
        return out
    for workspace in workspaces:
        try:
            bot_token, _app = runtime_tokens(workspace, BOT)
        except Exception as exc:  # noqa: BLE001
            logger.warning("VIPBot 토큰을 읽지 못함 ws=%s err=%s", workspace, type(exc).__name__)
            continue
        out[workspace] = WebClient(token=bot_token)
    return out


def clients_if_enabled(conn) -> dict:
    """관점 정책이 하나라도 켜져 있으면 VIPBot 클라이언트, 아니면 빈 dict(토큰을 읽지 않는다)."""
    try:
        policy = load_policy(conn)
    except Exception:  # noqa: BLE001 - 스키마 미적용
        conn.rollback()
        return {}
    if not any(p.get("enabled") for p in policy.values()):
        return {}
    return vip_clients()


def run(
    conn,
    archive,
    now: datetime,
    *,
    kinds: list[str] | None = None,
    limit: int = 50,
    clients=None,
    summarize: bool = True,
) -> dict:
    """`org_report.main` 이 조직장 보고 뒤에 부른다. 관점 정책이 모두 꺼져 있으면 아무것도 안 한다.

    결과에는 수량과 고정 사유 코드만 싣는다: `policy_unreadable`·`policy_off`(꺼짐),
    `not_due`(시각 전·종류 없음), `vip_no_client`(VIPBot 연결 워크스페이스 없음 — 계획하지 않음).
    """
    try:
        policy = load_policy(conn)
    except Exception as exc:  # noqa: BLE001 - 스키마 미적용이면 조직장 보고만 돈다
        conn.rollback()
        logger.info("관점 보고 정책을 읽지 못함 err=%s", type(exc).__name__)
        return {"skipped": "policy_unreadable"}
    if not any(p.get("enabled") for p in policy.values()):
        return {"skipped": "policy_off"}
    report_policy = rep.load_policy(conn)
    if kinds is None:
        kinds = due_kinds(report_policy, policy, now)
    clients = vip_clients() if clients is None else clients
    vip_workspaces = sorted(clients)
    planned = {}
    summaries: dict[str, int] = {}
    summarizer = make_summarizer(conn, now, summaries) if summarize and kinds else None
    for kind in kinds:
        stats = plan(
            conn,
            archive,
            kind,
            rep.period_of(kind, now.date()),
            vip_workspaces=vip_workspaces,
            policy=catchup_policy(policy, report_policy, now) if kind == "weekly" else policy,
            summarizer=summarizer,
        )
        planned[kind] = stats.to_json()
    sent = send_due(conn, clients, limit=limit, now=now)
    out = {"planned": planned, "summaries": summaries, "sent": sent.to_json()}
    if not kinds:
        out["reason"] = "not_due"
    elif not vip_workspaces:
        out["reason"] = "vip_no_client"
        logger.warning("관점 보고를 계획하지 못함 reason=vip_no_client")
    return out


def _summary_model() -> str:
    """관점 머리 요약 모델. digest 와 같은 등급(공통 gateway) — Hermes 가 아니다."""
    from .channel_digest_batch import DIGEST_MODEL

    return DIGEST_MODEL


def make_summarizer(conn, now: datetime, counts: dict[str, int], *, router_factory=None):
    """보고마다 머리 요약을 한 번 만든다. 예산은 `report` 풀. 실패는 코드로만 센다."""
    import os

    from . import perspective_summary as ps
    from .digest_jobs import Budget

    budget = Budget.load(conn, now.date(), pool=ps.POOL)
    holder: dict = {}

    def factory():
        if "router" not in holder:
            if router_factory is not None:
                holder["router"] = router_factory()
            else:
                from .channel_digest_batch import build_router

                state = os.path.join(os.getenv("QA_LOG_DIR", "./qa-log"), "report-cost-state.json")
                holder["router"] = build_router(cost_state_path=state)
        return holder["router"]

    def summarize(unit: Unit, revision: str, report_id: str, start: date, blocks, names) -> str:
        key = ps.cache_key(revision, unit.code, start.isoformat())
        try:
            code = ps.ensure(
                conn,
                factory,
                key=key,
                report_id=report_id,
                perspective=unit.perspective.key,
                blocks=blocks,
                model=_summary_model(),
                org_names=set(names),
                budget=budget,
            )
            conn.commit()
        except Exception as exc:  # noqa: BLE001 - 요약 실패가 보고를 막지 않는다
            conn.rollback()
            logger.warning("관점 요약 실패 code=%s", type(exc).__name__)
            code = "summary_error"
        counts[code] = counts.get(code, 0) + 1
        return code

    return summarize


__all__ = [
    "DELIVERY_CHANNEL",
    "HANDOVER_SKIP",
    "PERSPECTIVES",
    "HqHandover",
    "Perspective",
    "catchup_policy",
    "clients_if_enabled",
    "hq_handover",
    "load_policy",
    "parse_view",
    "plan",
    "render",
    "run",
    "send_due",
    "shape",
    "title_of",
    "view_code",
]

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

2026-12-16 오너 결정 — **조직장 관점(`org_head`)**: 조직장 보고 대상 조직(team·hq) 전부에 대해,
그 조직 '공통' 인원 중 **VIPBot 권한**이 있고 VIPBot 워크스페이스 매핑이 있는 사람에게 자기
조직(하위 포함) 범위 조직별 요약을 보낸다. 조직장 보고(TYBot, 채널별)와 **둘 다** 받는다 —
12-10 「본부장은 한 통」은 폐기했다. 본부장 관점(`hq_head`)이 같은 종류로 켜져 있으면 그 본부는
본부장 관점이 맡고 조직장 관점은 건너뛴다(같은 사람에게 VIPBot 두 통 방지).

2026-12-23 사용자 결정 — **팀별 중요사항(`exec_teams`)**: VIPBot 근거 채널로 등록된 모든 팀을 팀별
칸(성과·현안·문제점·위험요인·확인필요)으로 묶어 받는 사람마다 Canvas 한 장으로 보낸다. LLM 없이 조립만
한다(머리 요약 없음) — `exec_team_report`. 2026-12-24 오너 결정: 받는 사람은 콘솔에서 설정한 **VIPBot
사용자 전원**(`bot_access`)이다 — 따로 지정하지 않는다.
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
    #: 묶는 조직을 상수가 아니라 조직장 보고 대상(`org_report.targets`)에서 읽나(org_head).
    dynamic: bool = False
    #: VIP 근거 채널의 모든 팀을 팀별 칸으로 묶나(exec_teams — `exec_team_report`). 머리 요약 없음.
    teams: bool = False
    #: 받는 사람이 VIPBot 사용 권한자 전원인가(콘솔 「VIPBot 사용자」 — `bot_access`). 지정·'공통' 아님.
    grantees: bool = False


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
    # 2026-12-16 오너 결정: 조직장 보고 대상 조직 전부, VIPBot 권한 '공통' 조직장에게 자기 조직 범위.
    "org_head": Perspective(
        "org_head",
        "조직장 관점",
        orgs=(),
        sections=(
            "important",
            "achievements",
            "issues",
            "problems",
            "risks",
            "schedule",
            "figures",
            "check",
        ),
        per_org=True,
        designated=False,
        dynamic=True,
    ),
    # 2026-12-23 사용자 결정: VIP 근거 채널의 전 팀을 팀별 칸으로. 받는 사람은 VIPBot 사용자 전원.
    # 2026-12-24: 확인필요(검토·대조 지적) 칸은 맨 아래(오너 결정).
    # 2026-12-31: 위 칸으로 분류되지 않은 항목은 「비고」(note) 칸 — 확인필요 바로 위(사용자 결정).
    "exec_teams": Perspective(
        "exec_teams",
        "팀별 중요사항",
        orgs=(),
        sections=("achievements", "issues", "problems", "risks", "note", "check"),
        teams=True,
        # 2026-12-24 오너 결정: 받는 사람 = 콘솔에서 설정한 VIPBot 사용자 전원(따로 지정하지 않는다).
        designated=False,
        grantees=True,
    ),
}


def view_code(perspective: str, org_code: str = "") -> str:
    return f"{VIEW_PREFIX}{perspective}" + (f":{org_code}" if org_code else "")


def parse_view(code: str) -> tuple[str, str] | None:
    """`view:ceo` → ("ceo", ""), `view:hq_head:ABB300` → ("hq_head", "ABB300"). 아니면 None.

    `view:org_head:ABB110` → ("org_head", "ABB110")."""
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

    조직장 보고의 `org_report.due_kinds` 와 같은 규칙을 관점마다 적용한다.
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

#: VIPBot 사용 권한이 살아 있는 재직자 — `bot_access.GRANT_SQL` 과 같은 판정(회수·만료 제외).
#: 보내는 순간 `decide_for_emp` 로 한 번 더 거른다.
_GRANTEES_SQL = """SELECT a.emp_no, i.workspace, i.slack_user
  FROM bot_access a
  JOIN employee e ON e.emp_no = a.emp_no AND e.active
  JOIN user_identity i ON i.emp_no = a.emp_no
 WHERE a.bot = %s AND a.revoked_at IS NULL AND (a.expires_at IS NULL OR a.expires_at > now())
   AND i.workspace = ANY(%s)
 ORDER BY a.emp_no, i.workspace"""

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
        if perspective.grantees:
            # 2026-12-24 오너 결정: 계정 있는 VIPBot 워크스페이스마다 한 통 — 사번으로 줄이지 않는다.
            cur.execute(_GRANTEES_SQL, (BOT, list(vip_workspaces)))
            return [
                rep.Recipient(str(r["emp_no"]), r["workspace"], r["slack_user"])
                for r in cur.fetchall()
            ]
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
    if perspective.dynamic:
        # 조직장 보고와 같은 대상·같은 '공통' 판정. 한 질의로 읽고 VIPBot 워크스페이스 매핑만 남긴다.
        allowed = set(vip_workspaces)
        return [
            Unit(
                perspective,
                view_code(perspective.key, t.org_code),
                [t.org_code],
                rep.one_per_person([r for r in t.recipients if r.workspace in allowed]),
            )
            for t in rep.targets(conn)
        ]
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
    from . import bot_access

    active = batch.active_channels(conn) if active is None else active
    channels = rep.org_channels(conn, root, active)
    by_hq = {o for p in wanted if p.key == "hq_head" for o in p.orgs}
    planned = [(p, units(conn, p, vip_workspaces)) for p in wanted]
    names = org_names(conn, {o for _p, us in planned for u in us for o in u.orgs})
    for perspective, unit_list in planned:
        for unit in unit_list:
            stats.orgs += 1
            if perspective.teams:
                _plan_teams(conn, root, unit, kind, start, active, stats)
                continue
            if not any(org in names for org in unit.orgs):
                stats.skipped["org_inactive"] = stats.skipped.get("org_inactive", 0) + 1
                continue  # 묶을 조직이 모두 비활성·없음(예: 아직 없는 본부 코드)
            if perspective.dynamic and unit.orgs[0] in by_hq:
                stats.skipped["hq_head_view"] = stats.skipped.get("hq_head_view", 0) + 1
                continue  # 본부장 관점이 같은 종류로 켜져 있으면 그 본부는 본부장 관점이 맡는다
            if perspective.dynamic:
                # 조직장 관점은 VIPBot 권한자만 받는다(오너 결정). 보내는 순간에도 다시 본다.
                allowed = [
                    r
                    for r in unit.recipients
                    if bot_access.decide_for_emp(conn, bot=BOT, emp_no=r.emp_no).allowed
                ]
                denied = len(unit.recipients) - len(allowed)
                if denied:
                    stats.skipped["no_grant"] = stats.skipped.get("no_grant", 0) + denied
                unit.recipients = allowed
            if not unit.recipients:
                stats.no_recipient += 1
                continue  # 받을 사람이 없으면 만들지 않는다(콘솔 「단계 현황」 이 사유를 보인다)
            blocks, used = [], []
            for org in unit.orgs:
                if org not in names:
                    continue
                scope = rep.org_scope(conn, org)
                mine = [c for c in channels if c.org_code in scope]
                got, ids = rep.assemble(conn, kind, start, mine, root=root)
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


def _plan_teams(conn, root, unit: Unit, kind: str, start: date, active, stats) -> None:
    """팀별 중요사항 — VIP 근거 채널 전 팀의 블록을 한 보고로. 머리 요약(LLM)은 만들지 않는다."""
    from . import bot_access
    from . import exec_team_report as teams

    if not unit.recipients:
        stats.no_recipient += 1
        return
    sources = bot_access.source_channels(conn, bot=BOT)
    blocks, used = teams.collect(conn, root, kind, start, sources, active=active)
    if not teams.has_items(blocks):
        # 근거 채널 팀이 있어도 그 기간 항목이 하나도 없으면 보내지 않는다 — 전 팀 「내용 없음」 은
        # 보고가 아니라 digest 가 아직 안 돈 것일 수 있다.
        stats.empty_orgs += 1
        return
    _store(conn, unit, kind, start, blocks, used, stats)
    conn.commit()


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
        stats.deliveries += rep.queue_delivery(
            conn, rid, unit.code, kind, start, DELIVERY_CHANNEL, rec, stats.skipped
        )
    return rev, rid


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


def render(
    title: str, kind: str, start: date, blocks: list[dict], *, summary: str = "", head: str = ""
) -> str:
    """조직마다 머리를 달고 채널 블록을 그린다. 블록 그리기는 조직장 보고와 같은 함수다.

    `summary` 는 받는 사람에게 보이는 문장만 남긴 관점 머리 요약이다(없으면 조립만).
    `head` 를 주면 머리를 바꾼다(시험 발송).
    """
    parts = [
        head or rep.report_head(title, kind, start),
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
        # 조직 → 채널 → 항목 위계. 채널은 조직 아래 한 칸, 항목은 두 칸(`rep.INDENT`).
        parts.append(rep.render_block(block, depth=1, kind=kind))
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
    codes = {o for p in PERSPECTIVES.values() for o in p.orgs}
    codes |= {(parse_view(r["org_code"]) or ("", ""))[1] for r in rows} - {""}
    names = org_names(conn, codes) if rows else {}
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
            if (parse_view(row["org_code"]) or ("", ""))[0] == "exec_teams":
                from . import exec_team_report as teams

                # 항목 없는 팀 자리는 남기고(「내용 없음」), stale 블록은 자리로 바꾼다
                blocks = teams.live_blocks(conn, row["kind"], stored, sources)
                shown = sum(1 for b in blocks if b.get("items"))
                status, code = _send_teams(conn, client, row, blocks)
            else:
                blocks = visible_blocks(stored, sources)
                blocks = rep.current_blocks(conn, row["kind"], blocks)
                shown = len(blocks)
                status, code = _send_view(conn, client, row, stored, blocks, names)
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


def _send_view(conn, client, row: dict, stored, blocks, names) -> tuple[str, str]:
    """관점 보고 한 통(CEO·CFO·조직장). (상태, 오류 코드)."""
    if not blocks:
        return "empty", ""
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
        client.chat_postMessage(channel=dm, text=text, unfurl_links=False, unfurl_media=False)
    except Exception as exc:  # noqa: BLE001
        code = rep._code(exc)
        return ("failed" if code in PERMANENT else "queued"), code
    return "sent", ""


_SENT_UNITS = "SELECT sent_units FROM org_report_delivery WHERE id = %s"
#: 여러 통을 보내는 동안 다른 회차가 같은 행을 집지 않게 미룬다. 끝나면 `_MARK` 가 덮는다.
_LEASE = """UPDATE org_report_delivery
   SET next_attempt_at = now() + interval '15 minutes', updated_at = now()
 WHERE id = %s"""
_ADD_SENT = """UPDATE org_report_delivery
   SET sent_units = sent_units || %s::text[], updated_at = now()
 WHERE id = %s"""


def _send_teams(conn, client, row: dict, blocks: list[dict]) -> tuple[str, str]:
    """팀별 중요사항 — 받는 사람마다 Canvas 한 장 + DM 한 줄(2026-12-24 오너 결정). (상태, 오류 코드).

    진행은 `sent_units` 에 바로바로 적고 커밋한다(`exec_team_report.send_canvas`): Canvas ID·링크 →
    DM → 권한. 다시 시도하면 적힌 Canvas 를 쓰고(두 번째 Canvas 없음) DM 이 안 갔으면 DM 만 다시 보낸다.

    Canvas 를 못 만들었거나 권한을 못 주면 `@fallback:코드` 를 적고 예전 표 메시지(본부마다 표 한 통,
    `render_messages`)로 보낸다 — 내용을 잃지 않는다. 그 회차는 다시 Canvas 를 만들지 않고, 표 메시지가
    중간에 끊기면 지금처럼 남은 칸만 「이어서」 보낸다. 표로 다 보냈으면 `sent` 에 오류 코드
    `exec_teams_canvas_failed:<Slack 코드>` 를 남겨 전달 기록에서 대체 사유가 보이게 한다.
    그 사이 권한·근거 채널이 바뀌어 항목이 없으면 이미 간 것이 있으면 `sent`, 처음부터 없으면 `empty`.
    """
    from . import exec_team_report as teams

    with conn.cursor() as cur:
        cur.execute(_SENT_UNITS, (row["id"],))
        got = cur.fetchone() or {}
    done = [str(u) for u in got.get("sent_units") or ()]
    if not teams.has_items(blocks):
        return ("sent" if done else "empty"), ""
    with conn.cursor() as cur:
        cur.execute(_LEASE, (row["id"],))
    conn.commit()
    try:
        opened = client.conversations_open(users=row["slack_user"])
        dm = (opened.get("channel") or {}).get("id")
    except Exception as exc:  # noqa: BLE001
        code = rep._code(exc)
        return ("failed" if code in PERMANENT else "queued"), code

    def record(units: list[str]) -> None:
        with conn.cursor() as cur:
            cur.execute(_ADD_SENT, (list(units), row["id"]))
        conn.commit()

    reason = teams.canvas_fallback(done)
    if not reason:
        outcome, code = teams.send_canvas(
            client,
            dm,
            kind=row["kind"],
            start=row["period_start"],
            blocks=blocks,
            slack_user=row["slack_user"],
            workspace=row["workspace"],
            ref=f"exec-teams:{row['id']}",
            done=done,
            record=record,
        )
        if outcome == "sent":
            return "sent", ""
        if outcome == "error":
            return ("failed" if code in PERMANENT else "queued"), code
        reason = code
    skip = teams.table_units(done)
    messages = teams.render_messages(row["kind"], row["period_start"], blocks, skip=skip)
    tables: dict = {}
    for message in messages:
        code = teams.post_message(client, dm, message, tables=tables)
        if code:
            return ("failed" if code in PERMANENT else "queued"), code
        record(message.units)
    return "sent", f"{teams.CANVAS_FAILED}:{reason}"[:64]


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
    period: date | None = None,
    forced: bool = False,
) -> dict:
    """`org_report.main` 이 조직장 보고 뒤에 부른다. 관점 정책이 모두 꺼져 있으면 아무것도 안 한다.

    결과에는 수량과 고정 사유 코드만 싣는다: `policy_unreadable`·`policy_off`(꺼짐),
    `not_due`(시각 전·종류 없음), `vip_no_client`(VIPBot 연결 워크스페이스 없음 — 계획하지 않음).

    `forced`(운영자가 `--kind` 로 직접 돌림)면 주간 보충 규칙(`catchup_policy` — 정한 시각 뒤에 켠
    관점은 그 주를 건너뜀)을 적용하지 않는다. 운영자가 그 주를 보내라고 한 것이다. `period` 는 기간
    시작일(일일 = 그날, 주간 = 그 주 월요일)을 바꾼다 — 지난 기간을 다시 만들 때만 쓴다.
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
            period or rep.period_of(kind, now.astimezone(KST).date()),
            vip_workspaces=vip_workspaces,
            policy=(
                catchup_policy(policy, report_policy, now)
                if kind == "weekly" and not forced
                else policy
            ),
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
    "PERSPECTIVES",
    "Perspective",
    "catchup_policy",
    "clients_if_enabled",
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

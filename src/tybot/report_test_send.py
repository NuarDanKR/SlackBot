"""보고 DM 시험 발송 — 조직장에게 가기 전에 지정한 Slack 사용자에게만 보고를 보내 본다 (2026-12-17).

조직장 보고(TYBot, 채널별)와 VIPBot 조직장 관점(`org_head`) 보고를 고른 조직·종류·기간으로
만들어 **지정한 사람에게만** DM 한다. 정책·타이머가 꺼져 있어도 돈다(그것을 보려는 것이다).

```text
--test-to(Slack ID) ─▶ user_identity(그 워크스페이스) ─▶ 사번(재직)
조직(--org 또는 digest 있는 대상 조직 앞 N개) ─▶ 그 기간 digest 블록(`org_report.assemble`)
        TYBot  : 받는 사람의 현재 Slack 멤버십 ─▶ 보이는 채널 블록 ─▶ stale 제외 ─▶ DM
        VIPBot : VIPBot 권한(bot_access) ─▶ VIP 근거 채널 ─▶ stale 제외 ─▶ (머리 요약) ─▶ DM
```

지키는 선:

- **실제 전달 상태를 건드리지 않는다.** `org_report_delivery` 행을 쓰지 않으므로 뒤의 실제
  발송(조직장)을 막거나 대체하지 않는다. 정책·타이머도 바꾸지 않는다
- 권한은 실제 발송과 **같은 함수**로 거른다(원칙 3). 매핑이 없거나 권한이 없으면 그 사람에게
  그 부분을 보내지 않고 사유 코드만 낸다. 시험이라고 ACL 을 우회하지 않는다
- 조직장 관점 머리 요약(LLM)은 실제 계획과 **같은 키**로 만든다 — 그래서 실제 회차가 다시
  부르지 않고 재사용한다. 요약 표는 FK 로 `org_report` 행이 필요해 그 행(실제 계획이 만들
  것과 같은 id, `ON CONFLICT DO NOTHING`)만 쓴다. 전달 행은 없다. 요약은 DM 전용이다(B-110)
- DM 머리에 「[시험]」 을 단다. 결과는 사람·조직·봇별 상태와 고정 사유 코드뿐 — 본문 없음

2026-12-23: `view="exec_teams"`(CLI `--view exec_teams`) 는 VIPBot 「팀별 중요사항」 — VIP 근거
채널의 전 팀을 팀별 칸으로, 실제 발송과 같은 여러 통 나누기로 보낸다(조직 선택 없음, TYBot 없음).
VIPBot 이 그 워크스페이스에 연결돼 있지 않으면(`vip_no_client`) VIPBot 이 연결된 워크스페이스
목록(키만 — 토큰을 읽지 않는다)을 함께 낸다. 사용자가 tyit 로 시험했는데 TYBot 만 온 까닭이다.

2026-12-24 오너 결정: 팀별 중요사항 시험은 **실제 발송과 똑같이** 보낸다 — 「[시험]」·통 번호 없이
`📋 팀별 주간 요약 · …` 제목, 본부마다 표 한 통. 조직장 보고·조직장 관점 시험의 「[시험]」 은 그대로.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from . import org_report as rep
from .channel_digest import KST

logger = logging.getLogger("tybot.report_test_send")

BOTS = ("tybot", "vipbot")
#: VIPBot 시험 보고 종류 — 조직장 관점(조직별, 기본)·팀별 중요사항(전 팀).
VIEWS = ("org_head", "exec_teams")
#: 조직을 고르지 않았을 때 보낼 조직 수 상한(목록은 전부 보여 준다).
DEFAULT_MAX_ORGS = 3
MAX_ORGS = 10
MAX_USERS = 5
SLACK_USER_RE = re.compile(r"^[UW][A-Z0-9]{2,20}$")
WORKSPACE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")

#: 이 모듈이 내는 사유 코드(나머지는 `report_funnel.REASONS` 와 같은 코드).
REASONS = {
    "would_send": "보낼 수 있음(미리보기 — 보내지 않음)",
    "sent": "시험 DM 보냄",
    "no_recipient_mapping": "그 워크스페이스에 이 Slack 사용자의 사번 매핑(user_identity) 없음",
    "inactive_employee": "매핑된 사번이 재직자가 아님",
    "org_inactive": "조직 코드가 활성 태영건설 조직이 아님",
    "no_channel": "조직 채널 없음(채널명 규칙·수집 대상 확인)",
    "digest_missing": "그 기간 digest 없음",
    "no_client": "TYBot 이 그 워크스페이스에 연결돼 있지 않음",
    "membership_unreadable": "받는 사람의 Slack 채널 멤버십을 읽지 못함(보내지 않음)",
    "empty": "받는 사람이 볼 수 있는 채널 블록 없음(멤버가 아닌 채널·stale)",
    "vip_no_client": "VIPBot 이 그 워크스페이스에 연결돼 있지 않음(연결된 워크스페이스로 다시 시험)",
    "vip_no_grant": "VIPBot 사용 권한 없음·만료·퇴직",
    "vip_no_source": "VIP 근거 채널에 실을 블록 없음",
    "vip_no_source_registered": "VIP 근거 채널(bot_source_channel, vipbot)이 하나도 등록돼 있지 않음",
    "slack_failed": "Slack 발송 실패",
}


def period_for(kind: str, today: date, override: date | None = None) -> date:
    """실제 회차와 같은 기간(`org_report.period_of`). `override` 는 일일=그날, 주간=그 주 월요일."""
    if override is None:
        return rep.period_of(kind, today)
    if kind == "weekly":
        return override - timedelta(days=override.weekday())
    return override


def period_label(kind: str, start: date) -> str:
    return f"{start.isoformat()} 하루" if kind == "daily" else f"{start.isoformat()} 주"


def test_title(what: str, org_name: str, kind: str, start: date) -> str:
    """시험 DM 첫 줄 — 시험임을 밝힌다."""
    return f"🧪 [시험] {what} 미리보기 · {rep.slack_escape(org_name)} · {period_label(kind, start)}"


def test_head(what: str, org_name: str, kind: str, start: date) -> str:
    """DM 머리 — 시험임을 첫 줄에 밝히고 둘째 줄에 실제 보고가 아님을 적는다."""
    return (
        test_title(what, org_name, kind, start) + "\n"
        "_조직장에게 가는 실제 보고가 아닙니다. 받는 분의 권한으로 거른 내용만 실었습니다._"
    )


# ---------------------------------------------------------------------------
# 받는 사람
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Tester:
    slack_user: str
    emp_no: str = ""
    #: 빈 값이면 매핑된 재직자. 아니면 `no_recipient_mapping`·`inactive_employee`.
    code: str = ""


_TESTER_SQL = """SELECT i.emp_no, e.active
  FROM user_identity i LEFT JOIN employee e ON e.emp_no = i.emp_no
 WHERE i.workspace = %s AND i.slack_user = %s AND i.emp_no IS NOT NULL"""


def resolve_testers(conn, workspace: str, slack_users: list[str]) -> list[Tester]:
    """Slack 사용자 → 사번. `bot_access.may_use_bot` 과 같은 규칙 — 매핑이 정확히 하나여야 한다."""
    out = []
    for user in dict.fromkeys(slack_users):
        with conn.cursor() as cur:
            cur.execute(_TESTER_SQL, (workspace, user))
            rows = cur.fetchall()
        if len(rows) != 1:
            out.append(Tester(user, "", "no_recipient_mapping"))
        elif not rows[0].get("active"):
            out.append(Tester(user, str(rows[0]["emp_no"]), "inactive_employee"))
        else:
            out.append(Tester(user, str(rows[0]["emp_no"])))
    return out


# ---------------------------------------------------------------------------
# 조직
# ---------------------------------------------------------------------------


@dataclass
class OrgPreview:
    code: str
    name: str
    blocks: list[dict] = field(default_factory=list)
    used: list = field(default_factory=list)
    #: 빈 값이면 블록이 있다. 아니면 `org_inactive`·`no_channel`·`digest_missing`.
    reason: str = ""
    #: 조직(하위 포함) 범위의 수집 중 채널(`OrgChannel`). 진단용 — 등록됐는데 digest 가 없는 채널을 가린다.
    channels: list = field(default_factory=list)

    def to_json(self) -> dict:
        return {
            "code": self.code,
            "name": self.name,
            "channels": len(self.blocks),
            "items": sum(len(b.get("items") or ()) for b in self.blocks),
            "reason": self.reason,
        }


def _preview(
    conn, code: str, name: str, kind: str, start: date, channels, root=None
) -> OrgPreview:
    scope = rep.org_scope(conn, code)
    mine = [c for c in channels if c.org_code in scope]
    if not mine:
        return OrgPreview(code, name, reason="no_channel")
    blocks, used = rep.assemble(conn, kind, start, mine, root=root)
    return OrgPreview(code, name, blocks, used, "" if blocks else "digest_missing", mine)


def collect_orgs(
    conn, root, kind: str, start: date, orgs: list[str] | None, *, active=None
) -> tuple[list[OrgPreview], list[OrgPreview]]:
    """(보낼 조직, 후보 전체). `orgs` 를 주면 그 조직만(대상 조직이 아니어도 활성 태영 조직이면).

    안 주면 조직장 보고 대상(`org_report.targets`) 중 그 기간 블록이 있는 조직이 후보다.
    """
    from . import channel_digest_batch as batch
    from . import perspective_report as pr

    active = batch.active_channels(conn) if active is None else active
    channels = rep.org_channels(conn, root, active)
    if orgs:
        codes = list(dict.fromkeys(o.strip().upper() for o in orgs if o.strip()))
        names = pr.org_names(conn, codes)
        out = [
            _preview(conn, c, names[c], kind, start, channels, root)
            if c in names
            else OrgPreview(c, c, reason="org_inactive")
            for c in codes
        ]
        return out, out
    found = [
        _preview(conn, t.org_code, t.org_name, kind, start, channels, root)
        for t in rep.targets(conn)
    ]
    return [p for p in found if not p.reason], [p for p in found if not p.reason]


def rank_by_membership(previews: list[OrgPreview], workspace: str, member: set[str] | None):
    """시험 받는 사람이 볼 수 있는 블록이 많은 조직을 앞에. 멤버십을 모르면 코드 순서 그대로."""
    if not member:
        return sorted(previews, key=lambda p: p.code)
    return sorted(
        previews,
        key=lambda p: (-len(rep.visible_blocks(p.blocks, workspace, member)), p.code),
    )


# ---------------------------------------------------------------------------
# 보내기
# ---------------------------------------------------------------------------


def _post(client, slack_user: str, text: str) -> str:
    """보냈으면 빈 값, 아니면 Slack 오류 코드."""
    try:
        opened = client.conversations_open(users=slack_user)
        dm = (opened.get("channel") or {}).get("id")
        client.chat_postMessage(channel=dm, text=text, unfurl_links=False, unfurl_media=False)
        return ""
    except Exception as exc:  # noqa: BLE001
        return rep._code(exc)


def _row(user: str, org: OrgPreview, bot: str, status: str, code: str = "", blocks: int = 0):
    out = {"user": user, "org": org.code, "bot": bot, "status": status, "code": code}
    if blocks:
        out["blocks"] = blocks
    return out


def _tybot_one(
    conn,
    client,
    tester: Tester,
    org: OrgPreview,
    workspace,
    kind,
    start,
    dry_run,
    member_cache: dict,
) -> dict:
    """조직장 보고(TYBot) 한 통. 거르기는 `org_report.send_due` 와 같다."""
    if tester.code:
        return _row(tester.slack_user, org, "tybot", "skipped", tester.code)
    if org.reason:
        return _row(tester.slack_user, org, "tybot", "skipped", org.reason)
    if client is None:
        return _row(tester.slack_user, org, "tybot", "skipped", "no_client")
    if tester.slack_user not in member_cache:
        member_cache[tester.slack_user] = rep.member_channels(client, tester.slack_user)
    channels = member_cache[tester.slack_user]
    if channels is None:
        return _row(tester.slack_user, org, "tybot", "skipped", "membership_unreadable")
    blocks = rep.current_blocks(conn, kind, rep.visible_blocks(org.blocks, workspace, channels))
    if not blocks:
        return _row(tester.slack_user, org, "tybot", "skipped", "empty")
    if dry_run:
        return _row(tester.slack_user, org, "tybot", "would_send", blocks=len(blocks))
    text = rep.clip(
        rep.render(
            org.name, kind, start, blocks, head=test_head("조직장 보고", org.name, kind, start)
        )
    )
    code = _post(client, tester.slack_user, text)
    if code:
        return _row(tester.slack_user, org, "tybot", "failed", "slack_failed:" + code)
    return _row(tester.slack_user, org, "tybot", "sent", blocks=len(blocks))


class _Summaries:
    """조직마다 org_head 머리 요약을 한 번만(실제 계획과 같은 키). 미리보기면 만들지 않는다."""

    def __init__(self, conn, now: datetime, counts: dict, factory=None):
        self.conn, self.now, self.counts, self.factory = conn, now, counts, factory
        self._summarizer = None
        self._done: set[str] = set()

    def ensure(
        self, org: OrgPreview, shaped: list[dict], kind: str, start: date
    ) -> tuple[str, str]:
        """(cache_key, report_revision). 요약을 만들거나(없으면) 있는 것을 쓴다."""
        from . import perspective_report as pr
        from . import perspective_summary as ps

        view = pr.PERSPECTIVES["org_head"]
        code = pr.view_code(view.key, org.code)
        rev = rep.report_revision(code, kind, start, org.used)
        key = ps.cache_key(rev, code, start.isoformat())
        if code in self._done:
            return key, rev
        self._done.add(code)
        try:
            cached = ps.load(self.conn, key) is not None
        except Exception:  # noqa: BLE001 - 요약 표가 없으면 조립만
            self.conn.rollback()
            self.counts["summary_unreadable"] = self.counts.get("summary_unreadable", 0) + 1
            return key, rev
        if cached:
            self.counts["cached"] = self.counts.get("cached", 0) + 1
            return key, rev
        rid = rep.report_id(code, kind, start, rev)
        try:
            # 요약 표의 FK 대상. 실제 계획이 만들 행과 같은 id·같은 블록이다 — 전달 행은 넣지 않는다.
            with self.conn.cursor() as cur:
                cur.execute(
                    rep._INSERT_REPORT,
                    (
                        rid,
                        code,
                        kind,
                        start,
                        rev,
                        _json(shaped),
                        len(shaped),
                        sum(len(b["items"]) for b in shaped),
                    ),
                )
            self.conn.commit()
        except Exception as exc:  # noqa: BLE001
            self.conn.rollback()
            logger.warning("시험 발송: 보고 행 저장 실패 err=%s", type(exc).__name__)
            self.counts["summary_error"] = self.counts.get("summary_error", 0) + 1
            return key, rev
        if self._summarizer is None:
            kw = {"router_factory": self.factory} if self.factory is not None else {}
            self._summarizer = pr.make_summarizer(self.conn, self.now, self.counts, **kw)
        if self._summarizer is not None:
            self._summarizer(pr.Unit(view, code, [org.code]), rev, rid, start, shaped, {org.name})
        return key, rev


def _json(blocks) -> str:
    import json

    return json.dumps(blocks, ensure_ascii=False)


def _summary_text(conn, key: str, stored: list[dict], shown: list[dict]) -> str:
    from . import perspective_summary as ps

    try:
        got = ps.load(conn, key)
    except Exception:  # noqa: BLE001
        conn.rollback()
        return ""
    if got is None:
        return ""
    lines, _code = got
    return ps.render_lines(ps.visible_lines(lines, stored, shown), stored)


def _vip_one(
    conn,
    client,
    tester: Tester,
    org: OrgPreview,
    workspace,
    kind,
    start,
    dry_run,
    sources,
    summaries: _Summaries | None,
) -> dict:
    """VIPBot 조직장 관점 한 통. 거르기는 `perspective_report.send_due` 와 같다."""
    from . import bot_access
    from . import perspective_report as pr

    if tester.code:
        return _row(tester.slack_user, org, "vipbot", "skipped", tester.code)
    if org.reason:
        return _row(tester.slack_user, org, "vipbot", "skipped", org.reason)
    if client is None:
        return _row(tester.slack_user, org, "vipbot", "skipped", "vip_no_client")
    decision = bot_access.may_use_bot(
        conn, bot=pr.BOT, workspace=workspace, slack_user=tester.slack_user
    )
    if not decision.allowed:
        return _row(tester.slack_user, org, "vipbot", "skipped", f"vip_no_grant:{decision.code}")
    shaped = pr.shape(org.blocks, pr.PERSPECTIVES["org_head"], org.code, org.name)
    visible = pr.visible_blocks(shaped, sources)
    if not visible:
        return _row(tester.slack_user, org, "vipbot", "skipped", "vip_no_source")
    blocks = rep.current_blocks(conn, kind, visible)
    if not blocks:
        return _row(tester.slack_user, org, "vipbot", "skipped", "empty")
    if dry_run:
        return _row(tester.slack_user, org, "vipbot", "would_send", blocks=len(blocks))
    summary = ""
    if summaries is not None:
        key, _rev = summaries.ensure(org, shaped, kind, start)
        summary = _summary_text(conn, key, shaped, blocks)
    title = f"{org.name} {pr.PERSPECTIVES['org_head'].title}"
    text = pr.render(
        title,
        kind,
        start,
        blocks,
        summary=summary,
        head=test_head("조직장 관점(VIPBot)", org.name, kind, start),
    )
    code = _post(client, tester.slack_user, text)
    if code:
        return _row(tester.slack_user, org, "vipbot", "failed", "slack_failed:" + code)
    return _row(tester.slack_user, org, "vipbot", "sent", blocks=len(blocks))


def _vip_summary_calls(conn, orgs: list[OrgPreview], kind: str, start: date, rows) -> int:
    """미리보기: 실제 보내면 새로 부를 머리 요약(LLM) 수 — VIPBot 이 보낼 조직 중 캐시 없는 것."""
    from . import perspective_report as pr
    from . import perspective_summary as ps

    wanted = {r["org"] for r in rows if r["bot"] == "vipbot" and r["status"] == "would_send"}
    calls = 0
    for org in orgs:
        if org.code not in wanted:
            continue
        code = pr.view_code("org_head", org.code)
        key = ps.cache_key(
            rep.report_revision(code, kind, start, org.used), code, start.isoformat()
        )
        try:
            calls += ps.load(conn, key) is None
        except Exception:  # noqa: BLE001
            conn.rollback()
    return calls


def not_source(blocks: list[dict], sources) -> list[dict]:
    """VIP 근거 채널이 아니라서 VIPBot 보고에서 빠지는 채널 블록 — 운영자가 무엇을 등록할지 알게.

    채널 표시 이름·워크스페이스·채널 ID 만 낸다(본문 없음). 같은 채널 ID 가 **다른 워크스페이스
    키로** 등록돼 있으면 그 키를 함께 낸다 — 근거 판정은 (워크스페이스, 채널) 쌍이라 그 등록은
    이 채널을 열지 않는다(원칙 4: 워크스페이스를 넘겨 짐작하지 않는다).
    """
    by_channel: dict[str, set[str]] = {}
    for ws, ch in sources or ():
        by_channel.setdefault(ch, set()).add(ws)
    out = []
    for b in blocks:
        key = (b.get("workspace"), b.get("channelId"))
        if key in (sources or ()):
            continue
        out.append(
            {
                "workspace": key[0],
                "channelId": key[1],
                "label": b.get("label") or key[1],
                "elsewhere": sorted(by_channel.get(key[1], set()) - {key[0]}),
            }
        )
    return out


def block_sources(org: OrgPreview, blocks: list[dict], sources) -> dict:
    """한 조직의 VIP 근거 판정 진단 — 블록마다 (워크스페이스, 채널 ID)와 근거 여부, 그리고 근거로
    등록됐지만 그 기간 digest 블록이 없는 조직 채널. 이름·좌표뿐이다(본문 없음)."""
    shown = {(b.get("workspace"), b.get("channelId")) for b in blocks}
    return {
        "blocks": [
            {
                "workspace": b.get("workspace"),
                "channelId": b.get("channelId"),
                "label": b.get("label") or b.get("channelId"),
                "items": len(b.get("items") or ()),
                "source": (b.get("workspace"), b.get("channelId")) in (sources or ()),
            }
            for b in blocks
        ],
        "registeredNoDigest": [
            {"workspace": c.workspace, "channelId": c.channel_id, "label": c.label}
            for c in org.channels
            if (c.workspace, c.channel_id) in (sources or ())
            and (c.workspace, c.channel_id) not in shown
        ],
    }


def source_counts(sources) -> dict[str, int]:
    """워크스페이스별 VIP 근거 채널 수."""
    out: dict[str, int] = {}
    for ws, _ch in sources or ():
        out[ws] = out.get(ws, 0) + 1
    return dict(sorted(out.items()))


def run(
    conn,
    root,
    *,
    workspace: str,
    slack_users: list[str],
    kind: str,
    now: datetime,
    day: date | None = None,
    orgs: list[str] | None = None,
    bots=BOTS,
    max_orgs: int = DEFAULT_MAX_ORGS,
    tybot_client=None,
    vip_client=None,
    dry_run: bool = True,
    summarize: bool = True,
    router_factory=None,
    active=None,
    view: str = "org_head",
    vip_workspaces: list[str] | None = None,
) -> dict:
    """시험 발송 한 번. `dry_run` 이면 Slack 멤버십만 읽고 보내지 않는다(DB·모델 쓰기 없음).

    결과: 기간·digest 상태·조직 목록·(사람, 조직, 봇)별 상태와 사유 코드. 본문은 싣지 않는다.
    `view="exec_teams"` 는 VIPBot 팀별 중요사항(조직 선택·TYBot 없음). `vip_workspaces` 는 VIPBot 이
    연결된 워크스페이스 키(안 주면 VIPBot 클라이언트가 없을 때만 연결 목록을 읽는다).
    """
    from . import bot_access
    from . import perspective_report as pr

    if kind not in rep.KINDS:
        raise ValueError(kind)
    if view not in VIEWS:
        raise ValueError(view)
    bots = ("vipbot",) if view == "exec_teams" else tuple(b for b in BOTS if b in bots)
    start = period_for(kind, now.astimezone(KST).date(), day)
    out: dict = {
        "workspace": workspace,
        "kind": kind,
        "view": view,
        "periodStart": start.isoformat(),
        "dryRun": dry_run,
        "bots": list(bots),
        "digestState": rep.digest_state(conn, kind, start, now, None),
        "reasons": REASONS,
    }
    testers = resolve_testers(conn, workspace, slack_users)
    out["users"] = [{"user": t.slack_user, "mapped": not t.code, "code": t.code} for t in testers]
    if "vipbot" in bots and vip_client is None:
        known = _vip_workspaces() if vip_workspaces is None else list(vip_workspaces)
        # 토큰을 읽지 않는 연결 목록 — 「VIPBot 이 이 워크스페이스에 없다」 를 바로잡을 자리를 알린다.
        out["vipWorkspaces"] = None if known is None else sorted(known)
    if view == "exec_teams":
        return _exec_teams_run(conn, root, out, testers, kind, start, vip_client, dry_run, active)
    chosen, candidates = collect_orgs(conn, root, kind, start, orgs, active=active)
    member_cache: dict = {}
    if not orgs:
        member: set[str] = set()
        if tybot_client is not None:
            for t in testers:
                if not t.code:
                    member_cache[t.slack_user] = rep.member_channels(tybot_client, t.slack_user)
                    member |= member_cache[t.slack_user] or set()
        candidates = rank_by_membership(candidates, workspace, member)
        chosen = candidates[: max(1, min(max_orgs, MAX_ORGS))]
        out["candidates"] = [p.to_json() for p in candidates]
    out["orgs"] = [p.to_json() for p in chosen]

    sources = bot_access.source_channels(conn, bot=pr.BOT) if "vipbot" in bots else frozenset()
    counts: dict[str, int] = {}
    summaries = (
        _Summaries(conn, now, counts, router_factory)
        if summarize and not dry_run and "vipbot" in bots
        else None
    )
    if "vipbot" in bots:
        out["vipSources"] = source_counts(sources)
        excluded, diag = {}, {}
        for org in chosen:
            shaped = pr.shape(org.blocks, pr.PERSPECTIVES["org_head"], org.code, org.name)
            missing = not_source(shaped, sources)
            if missing:
                excluded[org.code] = missing
            diag[org.code] = block_sources(org, shaped, sources)
        out["vipExcluded"] = excluded
        out["vipBlocks"] = diag
    rows = []
    for org in chosen:
        for tester in testers:
            if "tybot" in bots:
                rows.append(
                    _tybot_one(
                        conn,
                        tybot_client,
                        tester,
                        org,
                        workspace,
                        kind,
                        start,
                        dry_run,
                        member_cache,
                    )
                )
            if "vipbot" in bots:
                rows.append(
                    _vip_one(
                        conn,
                        vip_client,
                        tester,
                        org,
                        workspace,
                        kind,
                        start,
                        dry_run,
                        sources,
                        summaries,
                    )
                )
    out["results"] = rows
    totals: dict[str, int] = {}
    for r in rows:
        totals[r["status"]] = totals.get(r["status"], 0) + 1
    out["totals"] = totals
    if dry_run and "vipbot" in bots and summarize:
        out["summaryCalls"] = _vip_summary_calls(conn, chosen, kind, start, rows)
    if counts:
        out["summaries"] = counts
    return out


def _vip_workspaces() -> list[str] | None:
    """VIPBot 이 연결된 워크스페이스 키. 메타데이터만 읽는다(토큰을 풀지 않는다). 못 읽으면 None."""
    try:
        from .console.bot_identity import runtime_workspaces

        return list(runtime_workspaces("vipbot"))
    except Exception as exc:  # noqa: BLE001
        logger.info("시험 발송: VIPBot 연결 목록을 읽지 못함 err=%s", type(exc).__name__)
        return None


def _exec_teams_run(
    conn, root, out: dict, testers, kind: str, start: date, client, dry_run: bool, active
) -> dict:
    """VIPBot 팀별 중요사항 시험 — 거르기·나누기는 `perspective_report.send_due` 와 같다."""
    from . import bot_access
    from . import exec_team_report as teams
    from . import perspective_report as pr

    sources = bot_access.source_channels(conn, bot=pr.BOT)
    out["vipSources"] = source_counts(sources)
    blocks, _used = teams.collect(conn, root, kind, start, sources, active=active)
    out["teams"] = [
        {
            "code": c.code,
            "name": c.name,
            "channels": len(c.blocks),
            "items": sum(len(b.get("items") or ()) for b in c.blocks),
        }
        for c in teams.group(blocks)
    ]
    out["orgs"] = []
    org = OrgPreview(pr.view_code(teams.KEY), teams.TITLE)
    rows = []
    for tester in testers:
        row = _exec_teams_one(conn, client, tester, org, out, kind, start, blocks, dry_run, sources)
        rows.append(row)
    out["results"] = rows
    totals: dict[str, int] = {}
    for r in rows:
        totals[r["status"]] = totals.get(r["status"], 0) + 1
    out["totals"] = totals
    return out


def _exec_teams_one(conn, client, tester, org, out, kind, start, blocks, dry_run, sources) -> dict:
    from . import bot_access
    from . import exec_team_report as teams
    from . import perspective_report as pr

    if tester.code:
        return _row(tester.slack_user, org, "vipbot", "skipped", tester.code)
    if client is None:
        return _row(tester.slack_user, org, "vipbot", "skipped", "vip_no_client")
    decision = bot_access.may_use_bot(
        conn, bot=pr.BOT, workspace=out["workspace"], slack_user=tester.slack_user
    )
    if not decision.allowed:
        return _row(tester.slack_user, org, "vipbot", "skipped", f"vip_no_grant:{decision.code}")
    if not sources:
        return _row(tester.slack_user, org, "vipbot", "skipped", "vip_no_source_registered")
    # 실제 전달과 같은 거르기 — 근거 채널만, stale 은 항목 없는 자리로(그 팀은 「내용 없음」)
    visible = teams.live_blocks(conn, kind, blocks, sources)
    if not teams.has_items(visible):
        return _row(tester.slack_user, org, "vipbot", "skipped", "vip_no_source")
    # 실제 보고와 똑같이 보낸다(2026-12-24 오너 결정) — [시험] 표시 없음, Canvas 한 장 + DM 한 줄,
    # Canvas 가 실패하면 실제와 같은 표 메시지 대체(`perspective_report._send_teams` 와 같은 함수)
    messages = teams.render_messages(kind, start, visible)
    if dry_run:
        got = _row(tester.slack_user, org, "vipbot", "would_send", blocks=len(visible))
        got["delivery"] = "canvas"
        return got
    try:
        opened = client.conversations_open(users=tester.slack_user)
        dm = (opened.get("channel") or {}).get("id")
    except Exception as exc:  # noqa: BLE001
        return _row(tester.slack_user, org, "vipbot", "failed", "slack_failed:" + rep._code(exc))
    outcome, code = teams.send_canvas(
        client,
        dm,
        kind=kind,
        start=start,
        blocks=visible,
        slack_user=tester.slack_user,
        workspace=out["workspace"],
        ref="exec-teams:test",
    )
    if outcome == "sent":
        got = _row(tester.slack_user, org, "vipbot", "sent", blocks=len(visible))
        got["delivery"] = "canvas"
        return got
    if outcome == "error":
        return _row(tester.slack_user, org, "vipbot", "failed", "slack_failed:" + code)
    tables: dict = {}
    for sent, message in enumerate(messages):
        failed = teams.post_message(client, dm, message, tables=tables)
        if failed:
            got = _row(tester.slack_user, org, "vipbot", "failed", "slack_failed:" + failed)
            got["parts"], got["partsSent"] = len(messages), sent
            got["delivery"] = f"{teams.CANVAS_FAILED}:{code}"
            return got
    got = _row(tester.slack_user, org, "vipbot", "sent", blocks=len(visible))
    got["parts"] = len(messages)
    got["delivery"] = f"{teams.CANVAS_FAILED}:{code}"
    if tables.get("off"):
        got["table"] = teams.TABLE_REJECTED + ":" + str(tables["off"])
    return got


def _label(root, workspace: str, channel_id: str) -> str:
    from .channels import source_label

    try:
        name = rep.channel_name(root, workspace, channel_id)
    except Exception:  # noqa: BLE001 - 이름을 몰라도 좌표는 낸다
        return ""
    return source_label(name) if name else ""


def vip_source_report(conn, root, orgs: list[str] | None = None, *, active=None) -> dict:
    """읽기 전용 진단 — VIP 근거 채널 등록(워크스페이스별)과, 조직마다 그 채널이 들어 있는지.

    쓰지 않는다. 채널 표시 이름·워크스페이스·채널 ID·등록 여부만 낸다(본문·사람 없음).
    """
    from . import bot_access
    from . import channel_digest_batch as batch
    from . import perspective_report as pr

    sources = bot_access.source_channels(conn, bot=pr.BOT)
    out: dict = {"counts": source_counts(sources), "orgs": []}
    active = batch.active_channels(conn) if active is None else active
    names = {(c.workspace, c.channel_id): c for c in rep.org_channels(conn, root, active)}
    out["registered"] = [
        {
            "workspace": ws,
            "channelId": ch,
            "label": names[(ws, ch)].label if (ws, ch) in names else _label(root, ws, ch),
            "active": (ws, ch) in set(active),
        }
        for ws, ch in sorted(sources)
    ]
    codes = list(dict.fromkeys(o.strip().upper() for o in orgs or () if o.strip()))
    by_channel: dict[str, set[str]] = {}
    for ws, ch in sources:
        by_channel.setdefault(ch, set()).add(ws)
    for code in codes:
        scope = rep.org_scope(conn, code)
        rows = []
        for c in sorted(names.values(), key=lambda c: (c.workspace, c.channel_id)):
            if c.org_code not in scope:
                continue
            rows.append(
                {
                    "workspace": c.workspace,
                    "channelId": c.channel_id,
                    "label": c.label,
                    "source": (c.workspace, c.channel_id) in sources,
                    "elsewhere": sorted(by_channel.get(c.channel_id, set()) - {c.workspace}),
                }
            )
        out["orgs"].append({"code": code, "channels": rows})
    return out


def vip_source_lines(report: dict) -> list[str]:
    counts = report["counts"]
    lines = [
        "VIP 근거 채널(vipbot, 해제 안 된 것): "
        + (", ".join(f"{ws} {n}개" for ws, n in counts.items()) if counts else "없음")
    ]
    for r in report["registered"]:
        tail = "" if r["active"] else " (수집 중 아님 — digest 가 만들어지지 않음)"
        lines.append(f"  {r['workspace']}:{r['channelId']} [{r['label'] or '?'}]{tail}")
    for org in report["orgs"]:
        rows = org["channels"]
        inside = sum(1 for r in rows if r["source"])
        lines.append(f"조직 {org['code']}: 수집 중인 조직 채널 {len(rows)}개 중 VIP 근거 {inside}개")
        for r in rows:
            mark = "근거" if r["source"] else "근거 아님"
            extra = (
                f" — 같은 채널 ID 가 {', '.join(r['elsewhere'])} 로 등록됨(워크스페이스가 달라 안 열림)"
                if r["elsewhere"]
                else ""
            )
            lines.append(f"  [{r['label']}] {r['workspace']}:{r['channelId']} {mark}{extra}")
    return lines


def format_lines(result: dict) -> list[str]:
    """CLI 출력. 운영자가 좁힐 수 있게 후보 조직 목록과 줄마다 사유를 보인다."""
    view = result.get("view", "org_head")
    lines = [
        f"시험 발송 {'미리보기(보내지 않음)' if result['dryRun'] else '실행'} · "
        f"ws={result['workspace']} · {result['kind']} 기간 {result['periodStart']} · "
        f"digest={result['digestState']} · 봇={','.join(result['bots'])}"
        + (" · 보고=팀별 중요사항(exec_teams)" if view == "exec_teams" else ""),
    ]
    for u in result["users"]:
        lines.append(f"  받는 사람 {u['user']}: " + ("매핑됨" if u["mapped"] else u["code"]))
    if view == "exec_teams":
        got = result.get("teams") or []
        filled = sum(1 for t in got if t["items"])
        lines.append(
            f"  VIP 근거 채널이 있는 팀 {len(got)}곳(그 기간 항목이 있는 팀 {filled}곳, "
            "나머지는 「내용 없음」):"
        )
        for t in got:
            lines.append(f"    {t['code']} {t['name']} 채널 {t['channels']} 항목 {t['items']}")
    elif "candidates" in result:
        lines.append(
            f"  digest 있는 대상 조직 {len(result['candidates'])}곳 (앞 {len(result['orgs'])}곳만 "
            "보냄 — --org 로 좁히세요):"
        )
        for p in result["candidates"]:
            lines.append(f"    {p['code']} {p['name']} 채널 {p['channels']} 항목 {p['items']}")
    else:
        for p in result["orgs"]:
            lines.append(
                f"  조직 {p['code']} {p['name']} 채널 {p['channels']} 항목 {p['items']}"
                + (f" — {p['reason']}" if p["reason"] else "")
            )
    if not result["orgs"] and view != "exec_teams":
        lines.append(
            "  보낼 조직 없음 — 그 기간 digest 가 있는 대상 조직이 없습니다(digest_missing)."
        )
    for r in result["results"]:
        extra = f" 블록 {r['blocks']}" if r.get("blocks") else ""
        if r.get("parts"):
            extra += f" · {r['parts']}통" + (
                f"(보낸 {r['partsSent']}통)" if "partsSent" in r else ""
            )
        delivery = str(r.get("delivery") or "")
        if delivery == "canvas":
            extra += " · Canvas 1장 + DM 1줄"
        elif delivery:
            extra += f" · Canvas 실패({delivery.partition(':')[2]}) → 표 메시지로 대체"
        code = f" ({r['code']})" if r["code"] else ""
        lines.append(f"  {r['user']} · {r['org']} · {r['bot']}: {r['status']}{code}{extra}")
    if "vipSources" in result:
        counts = result["vipSources"]
        lines.append(
            "  VIP 근거 채널(bot_source_channel, vipbot): "
            + (", ".join(f"{ws} {n}개" for ws, n in counts.items()) if counts else "없음")
        )
        for code, got in (result.get("vipBlocks") or {}).items():
            lines.append(f"  {code} 블록별 VIP 근거 판정 (워크스페이스:채널 ID):")
            for b in got["blocks"]:
                mark = "근거" if b["source"] else "근거 아님"
                lines.append(
                    f"    [{b['label']}] {b['workspace']}:{b['channelId']} 항목 {b['items']} — {mark}"
                )
            for c in got["registeredNoDigest"]:
                lines.append(
                    f"    [{c['label']}] {c['workspace']}:{c['channelId']} — 근거로 등록됐지만 "
                    "그 기간 digest 블록 없음"
                )
        for code, missing in (result.get("vipExcluded") or {}).items():
            lines.append(f"  {code} 에서 VIP 근거가 아니라 VIPBot 보고에서 빠지는 채널 {len(missing)}개:")
            for m in missing:
                extra = (
                    f" — 같은 채널 ID 가 다른 워크스페이스({', '.join(m['elsewhere'])})로 등록됨"
                    if m["elsewhere"]
                    else ""
                )
                lines.append(f"    [{m['label']}] {m['workspace']}:{m['channelId']}{extra}")
        if result.get("vipExcluded"):
            lines.append(
                "  → 콘솔의 VIPBot 근거 채널 등록(/api/bot-sources, bot=vipbot)에 위 (워크스페이스, 채널)을 "
                "넣으면 실립니다."
            )
    if any(r["code"] == "vip_no_client" for r in result["results"]):
        known = result.get("vipWorkspaces")
        if known is None:
            lines.append(
                f"  → VIPBot 이 {result['workspace']} 에 연결돼 있지 않습니다"
                "(VIPBot 연결 목록을 읽지 못함 — 콘솔 봇 연결 화면 확인)."
            )
        else:
            lines.append(
                f"  → VIPBot 이 {result['workspace']} 에 연결돼 있지 않습니다. VIPBot 연결 워크스페이스: "
                + (", ".join(known) if known else "없음")
                + " — --test-workspace 를 그중 하나로, --test-to 를 그 워크스페이스의 Slack ID 로 "
                "다시 시험하세요."
            )
    lines.append(f"  합계 {result['totals']}")
    if "summaryCalls" in result:
        lines.append(f"  실제 발송 시 조직장 관점 머리 요약(LLM) 호출 {result['summaryCalls']}회")
    if result.get("summaries"):
        lines.append(f"  머리 요약 {result['summaries']}")
    return lines


def validate(workspace: str, slack_users: list[str]) -> str:
    """잘못된 입력이면 사유 문구, 아니면 빈 값."""
    if not WORKSPACE_RE.match(workspace or ""):
        return "워크스페이스 키가 올바르지 않습니다."
    if not slack_users or len(slack_users) > MAX_USERS:
        return f"받는 사람(Slack ID)은 1~{MAX_USERS}명입니다."
    bad = [u for u in slack_users if not SLACK_USER_RE.match(u)]
    if bad:
        return "Slack 사용자 ID 형식이 아닙니다(U… 또는 W…)."
    return ""


def clients_for(workspace: str, bots) -> tuple[object | None, object | None]:
    """(TYBot 클라이언트, VIPBot 클라이언트). 그 워크스페이스에 연결이 없으면 None."""
    tybot = vip = None
    if "tybot" in bots:
        try:
            from .schedule_dm import build_clients
            from .workspaces import load_workspaces

            tybot = build_clients(load_workspaces()).get(workspace)
        except Exception as exc:  # noqa: BLE001
            logger.warning("시험 발송: TYBot 클라이언트를 만들지 못함 err=%s", type(exc).__name__)
    if "vipbot" in bots:
        from . import perspective_report as pr

        vip = pr.vip_clients().get(workspace)
    return tybot, vip


__all__ = [
    "BOTS",
    "REASONS",
    "VIEWS",
    "Tester",
    "block_sources",
    "clients_for",
    "collect_orgs",
    "format_lines",
    "not_source",
    "period_for",
    "resolve_testers",
    "run",
    "source_counts",
    "validate",
    "vip_source_lines",
    "vip_source_report",
]

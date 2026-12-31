"""VIPBot 「팀별 중요사항」 — 지정한 경영진에게 VIP 근거 채널의 팀 digest 를 팀별 칸으로 (2026-12-23).

2026-12-23 사용자 결정:

- VIPBot 보고가 TYBot 보고보다 중요하다. VIPBot 은 **팀별로 중요사항을** 보낸다
- 모양은 **팀별 칸 고정** — 팀마다 `성과 · 현안 · 확인필요 · 문제점 · 위험요인`
  (확인필요는 2026-12-24 — 원문에 적힌 검토·대조 지적, digest 가 `check` 섹션으로 가른다). 칸에 항목이 없으면
  「특이사항 없음」. 채널 구분은 본문에 두지 않는다
- 받는 사람은 **콘솔에서 지정한 경영진 전원**(`perspective_recipient`, 관점 `exec_teams`),
  범위는 **VIPBot 근거 채널로 등록된 모든 팀**

**새 요약이 아니다.** 항목 문장은 digest 항목 그대로(마스킹·escape)이고, 코드는 팀으로 묶고
칸에 나눠 담을 뿐이다 — 원칙 1 조건 4 의 관점 머리 요약 예외(B-110)를 넓히지 않는다.

```text
VIP 근거 채널 ─▶ 채널 조직(`resolve`) ─▶ 팀(가장 가까운 team, 없으면 그 위 hq)
        ─▶ digest 블록(팀 칸 섹션만, 수집 중 채널) + 항목 없는 팀 자리 ─▶ org_report(view:exec_teams)
보내는 순간: VIPBot 권한 · 근거 채널 · stale 로 다시 거른다 ─▶ 받는 사람마다 Canvas 한 장 + DM 한 줄
                                                       (실패하면 본부마다 표 한 통)
```

2026-12-24 오너 결정(표 메시지를 읽어 본 뒤) — **받는 사람마다 Canvas 한 장**, DM 은 제목과 링크 한 줄
(`send_canvas`·`canvas_markdown`). Canvas 제목은 보고 제목 그대로, 본문은 `## ■ 본부` ▸ `### 팀` ▸
`| 구분 | 내용 |` 표. Canvas 를 만들거나 권한을 주지 못하면 아래 표 메시지가 그대로 대체 경로다
(고정 코드 `exec_teams_canvas_failed`). 만든 Canvas 는 생성 문서로 기록해 수집하지 않는다(원칙 1 조건 5).

팀 묶기 규칙(`team_of`):

1. 채널 조직이 활성 태영건설 조직이 아니면 싣지 않는다
2. 그 조직에서 위로 올라가며 처음 만나는 `kind='team'` 이 팀 칸이다(현장·프로젝트는 위 팀으로)
3. 팀보다 `kind='hq'` 를 먼저 만나면(본부 직속 채널·본부 직속 현장) 그 **본부 이름**이 칸이다
4. 둘 다 없으면 채널 조직 자신이 칸이다
5. 칸 순서는 조직 트리 순 — 뿌리부터의 코드 경로를 자연 순서(ABB300 < ABB1300)로 비교한다.
   본부 칸이 그 하위 팀보다 앞에 온다. **위험·문제가 있는 팀을 앞으로 올리지 않는다** — 날마다
   같은 자리에 같은 팀이 있어야 찾는다

대체 경로 모양(2026-12-24 오너 결정 — 표 블록): **본부마다 한 통, 그 통에 Slack 표 하나**(`팀 | 구분 | 내용`).
팀 이름은 그 팀 첫 행에만, 구분(섹션 제목)은 섹션 첫 행에만 적고 항목은 한 행씩이다(칸 안 줄바꿈이
렌더되는지 문서에 없어 쓰지 않는다). 항목 없는 팀은 `팀 | — | 내용 없음` 한 행, 빈 섹션은
`특이사항 없음`. 본부 칸 자신은 「본부 직속」. 제목은 보고 첫 통에만 —
`📋 팀별 주간 요약 · 2026-12-14(월)~12-20(일)` / `📋 팀별 일일 요약 · 2026-12-22(화)`(`report_title`).
시험 발송도 똑같다(「[시험]」·통 번호 없음).

표 한도(https://docs.slack.dev/reference/block-kit/blocks/table-block): 100행·20열, 한 메시지 표 칸
글자 합 10,000자. 넘으면 **칸 경계에서**, 칸 하나가 혼자 넘으면 **행(항목) 경계에서** 같은 본부의
다음 통으로 나누고 머리에 `■ 본부 (이어서)`, 첫 행 팀 칸에 `팀 (이어서)`(섹션 중간이면 구분 칸도).
통마다 글 대체본(`text`, 예전 mrkdwn 트리 — 팀 한 칸·섹션 두 칸·항목 세 칸 em space 들여쓰기)을 함께
싣는다. Slack 이 표를 거절하면(`invalid_blocks` 등) 고정 코드 `exec_teams_table_rejected` 를 남기고
그 통을 글로 다시 보낸다 — 내용을 잃지 않는다(`post_message`). 보낸 칸은 전달 행
(`org_report_delivery.sent_units`)에 통마다 적어(칸 중간까지 간 팀은 `코드#보낸 행 수`), 중간에 실패해
다시 보낼 때 이미 보낸 것을 다시 보내지 않는다(제목 없이 「이어서」).

2026-12-24 오너 결정 — 이름에 조직 코드도 조직표의 팀·본부 이름도 없는 근거 채널(`NO_CODE`, 지금은
tec 워크스페이스의 프로젝트 채널)은 버리지 않고 **채널 하나가 한 칸**이다. 행 이름은 채널의 원래
이름(앞 `#` 만 뗀다 — 채널 이름이 곧 프로젝트 이름), 본부 메시지들 뒤에 워크스페이스 표시 이름
머리로 한 통씩. 워크스페이스 이름을 코드에 적지 않고, 보고에 규칙 설명 문구를 싣지 않는다.
조직표에 없는 코드(`CODE_NOT_IN_CHART`, 잘못 만든 채널)는 지금처럼 싣지 않는다.

2026-12-23 사용자 결정(시험 발송 뒤):

- **첨부 링크·출처 줄을 싣지 않는다.** VIPBot 은 다른 워크스페이스 자료를 모으므로 받는 사람이 그
  파일·채널을 열 수 없다. 근거 좌표(`refs`)는 저장된 블록(`org_report.blocks`)에 그대로 남고,
  받는 사람별 VIPBot 권한·근거 채널·stale 거르기도 그대로다(원칙 2 의 이 보고 한정 예외)
- **머리는 제목 한 줄뿐** — 안내 문구·「위험요인·문제점이 있는 팀」 줄을 싣지 않는다
- **「외 N건」 없이 다 싣는다** — 길면 위 규칙대로 같은 본부의 다음 통
- **VIP 근거 채널이 있는 팀은 늘 보인다** — 그 기간 항목이 없으면 `━ 팀` 아래 `내용 없음` 한 줄.
  채널 → 팀은 `resolve` 가 정한다: 채널명 규칙(`channels.parse`) → 이름 속 조직 코드 → 조직표의
  팀·본부 이름. 이름은 아카이브 원문 머리, 없으면 근거 채널 등록 때 적힌 이름
  (`bot_source_channel.channel_name`). 조직표에 없는 코드(오타)는 싣지 않는다
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta

from . import org_report as rep
from .orgsearch import OWN_COMPANY_CODE

KEY = "exec_teams"
TITLE = "팀별 중요사항"
#: 팀 칸 — 순서 고정(사용자 결정 2026-12-23, 확인필요는 2026-12-24 추가).
SECTIONS = ("achievements", "issues", "problems", "risks", "check")
#: 위 칸으로 분류되지 않은 digest 항목(중요사항·일정·금액·수치 등)이 들어가는 칸. digest 가 그
#: 항목을 성과·현안 등으로 나누지 않았다고 보고에서 통째로 빠지면 그 팀은 기록이 있는데도
#: 「내용 없음」 으로 보인다. 처음엔 「비고」 칸을 따로 뒀으나 현안과 구별되지 않아 현안에 합친다
#: (2026-12-31 사용자 결정). 원래 섹션은 항목의 `digestSection` 에 남는다.
OTHER_TO = "issues"
SECTION_TITLES = rep.SECTION_TITLES
EMPTY_CELL = "특이사항 없음"
#: 그 기간 항목이 하나도 없는 팀(VIP 근거 채널은 있다) — 칸들 대신 이 한 줄.
EMPTY_TEAM = "내용 없음"
#: 항목 문장 하나의 최대 글자 수. digest 문장은 이보다 훨씬 짧다 — 통 하나를 넘는 문장을 막는
#: 마지막 수단일 뿐 「외 N건」 같은 줄이기가 아니다.
ITEM_TEXT_HARD_MAX = 1_500
#: 칸 중간까지 보낸 팀의 `sent_units` 표시 — `코드#보낸 덩어리 수`.
PARTIAL = "#"
#: 조직에 안 묶이는 근거 채널의 칸 종류 — 채널 하나가 한 칸(행 이름은 채널의 원래 이름).
CHANNEL = "channel"


# ---------------------------------------------------------------------------
# 조직 트리 → 팀
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Node:
    code: str
    name: str
    kind: str
    parent: str


@dataclass(frozen=True)
class Team:
    code: str
    name: str
    #: 칸 조직의 종류(`team`·`hq`, 둘 다 없으면 채널 조직 자신의 종류).
    kind: str
    #: 칸이 팀이면 그 위 본부 이름(없으면 빈 값). 칸이 본부 자신이면 빈 값.
    hq: str
    #: 뿌리부터 칸까지 조직 코드 — 정렬 열쇠.
    path: tuple[str, ...]


_TREE_SQL = """SELECT code, name, kind, parent_code FROM org_unit
 WHERE active AND company_code = %s"""


def team_tree(conn) -> dict[str, Node]:
    """활성 태영건설 조직 전부(코드 대문자). 계열사·비활성은 없다 — 그 채널은 싣지 않는다."""
    with conn.cursor() as cur:
        cur.execute(_TREE_SQL, (OWN_COMPANY_CODE,))
        rows = cur.fetchall()
    return {
        str(r["code"]).upper(): Node(
            str(r["code"]).upper(),
            str(r["name"] or ""),
            str(r["kind"] or ""),
            str(r.get("parent_code") or "").upper(),
        )
        for r in rows
    }


def _ancestors(code: str, tree: dict[str, Node]) -> list[Node]:
    """그 조직부터 뿌리까지(자신 포함). 트리 밖 부모·순환에서 멈춘다."""
    out, seen = [], set()
    while code and code in tree and code not in seen:
        seen.add(code)
        node = tree[code]
        out.append(node)
        code = node.parent
    return out


def team_of(org_code: str, tree: dict[str, Node]) -> Team | None:
    """채널 조직 → 팀 칸. 규칙은 모듈 설명 1~4."""
    chain = _ancestors(str(org_code or "").upper(), tree)
    if not chain:
        return None
    cell = chain[0]
    for node in chain:
        if node.kind in ("team", "hq"):
            cell = node
            break
    above = chain[chain.index(cell) + 1 :]
    hq = "" if cell.kind == "hq" else next((n.name for n in above if n.kind == "hq"), "")
    path = tuple(n.code for n in reversed(chain[chain.index(cell) :]))
    return Team(cell.code, cell.name, cell.kind, hq, path)


def _natural(code: str) -> tuple:
    """ABB300 < ABB1300 — 숫자 부분은 수로 비교한다."""
    return tuple(int(p) if p.isdigit() else p for p in re.split(r"(\d+)", code) if p)


def order_key(path) -> tuple:
    return tuple(_natural(c) for c in path or ())


# ---------------------------------------------------------------------------
# 채널 → 조직 (2026-12-23 — 근거 채널이 있는 팀은 늘 보인다)
# ---------------------------------------------------------------------------

#: 이름 속 조직 코드처럼 생긴 토큰 — 영문 뒤 숫자(`ABB155`) 또는 다섯 자리 이상 숫자(현장 `180182`).
#: 연도(`2026`)·분기(`4Q`) 같은 말은 코드로 보지 않는다.
_CODE_LIKE = re.compile(r"^(?:[A-Z]{1,5}\d{2,}|\d{5,})$")
_TOKEN = re.compile(r"[0-9A-Za-z]+")
_SEGMENT = re.compile(r"[-_#()\[\]\s·.,/]+")
#: 조직 이름 끝말 — 채널명에는 `전산` 처럼 끝말 없이 적는 일이 많다.
_ORG_SUFFIXES = ("팀", "본부", "실")

#: 못 묶은 사유 — 진단(`scripts/vip_team_mapping_check.py`)이 그대로 센다.
NO_NAME = "no_name"  # 아카이브 원문도 등록 이름도 없다
NO_CODE = "no_code"  # 이름에 조직 코드도 조직표의 팀·본부 이름도 없다
CODE_NOT_IN_CHART = "code_not_in_chart"  # 코드가 활성 태영 조직표에 없다(오타 등) — 싣지 않는다
AMBIGUOUS = "ambiguous"  # 코드·이름이 둘 이상의 조직에 맞는다

#: 묶은 방법.
BY_RULE = "rule"  # 채널명 규칙(`channels.parse`)
BY_CODE = "code"  # 규칙 밖 이름 속 조직 코드
BY_ORG_NAME = "org_name"  # 조직표의 팀·본부 이름

_REGISTERED_SQL = """SELECT workspace, channel_id, channel_name FROM bot_source_channel
 WHERE bot = %s AND removed_at IS NULL"""


@dataclass(frozen=True)
class Resolved:
    workspace: str
    channel_id: str
    #: 묶는 데 쓴 이름(못 묶었으면 마지막으로 본 이름). 진단은 이것을 내보내지 않는다.
    name: str
    org_code: str
    team: Team | None
    #: 묶은 방법(`BY_*`) — 못 묶었으면 빈 값.
    how: str
    #: 못 묶은 사유(`NO_NAME` 등) — 묶었으면 빈 값.
    reason: str
    #: 수집 중(`archive_channel_mode.mode='active'`)인가. 아니면 digest 가 없어 늘 「내용 없음」.
    active: bool
    #: 못 묶었을 때 이름들 속 코드처럼 생긴 것 — 진단용(오타 코드를 보인다).
    codes: tuple[str, ...] = ()


def registered_names(conn, bot: str = "vipbot") -> dict[tuple[str, str], str]:
    """근거 채널 등록 때 적힌 채널 이름. 못 읽으면 빈 dict(아카이브 이름만 쓴다)."""
    try:
        with conn.cursor() as cur:
            cur.execute(_REGISTERED_SQL, (bot,))
            rows = cur.fetchall()
    except Exception:  # noqa: BLE001 - 보조 이름일 뿐이다
        return {}
    return {
        (str(r["workspace"]), str(r["channel_id"])): str(r.get("channel_name") or "") for r in rows
    }


def _by_org_name(name: str, tree: dict[str, Node]) -> tuple[str, str]:
    """조직표의 팀·본부 이름으로. (코드, 사유). 같은 이름이 둘이거나 둘 이상 맞으면 묶지 않는다.

    `경영기획팀` 이 맞으면 그 안의 `기획팀` 은 버린다(더 긴 이름이 이긴다). 끝말을 뗀 이름
    (`전산`)은 채널명 조각 하나와 통째로 같을 때만 맞는다 — 글자 일부가 우연히 겹치지 않게.
    """
    text = name.lstrip("#")
    segments = {s for s in _SEGMENT.split(text) if s}
    hits: dict[str, set[str]] = {}
    for node in tree.values():
        if node.kind not in ("team", "hq") or len(node.name) < 2:
            continue
        matched = node.name in text
        if not matched:
            for suffix in _ORG_SUFFIXES:
                stem = node.name.removesuffix(suffix)
                if stem != node.name and len(stem) >= 2 and stem in segments:
                    matched = True
                    break
        if matched:
            hits.setdefault(node.name, set()).add(node.code)
    names = [n for n in hits if not any(n != m and n in m for m in hits)]
    codes = {c for n in names for c in hits[n]}
    if not codes:
        return "", NO_CODE
    if len(codes) > 1:
        return "", AMBIGUOUS
    return next(iter(codes)), ""


def name_codes(name: str) -> list[str]:
    """이름 속 조직 코드처럼 생긴 것(대문자) — 진단이 「조직표에 없는 코드」 를 보일 때 쓴다."""
    from .channels import parse

    spec = parse(name or "")
    if spec is not None:
        return [spec.org_code.upper()]
    tokens = [t.upper() for t in _TOKEN.findall(name or "")]
    return list(dict.fromkeys(t for t in tokens if _CODE_LIKE.match(t)))


def org_of_name(name: str, tree: dict[str, Node]) -> tuple[str, str, str]:
    """채널 이름 → (조직 코드, 묶은 방법, 못 묶은 사유). 하드코딩한 팀 이름·코드는 없다."""
    from .channels import parse

    name = (name or "").strip()
    if not name:
        return "", "", NO_NAME
    spec = parse(name)
    if spec is not None:
        code = spec.org_code.upper()
        return (code, BY_RULE, "") if code in tree else ("", "", CODE_NOT_IN_CHART)
    tokens = [t.upper() for t in _TOKEN.findall(name)]
    looks = [t for t in tokens if _CODE_LIKE.match(t)]
    known = list(dict.fromkeys(t for t in looks if t in tree))
    if len(known) == 1:
        return known[0], BY_CODE, ""
    if len(known) > 1:
        return "", "", AMBIGUOUS
    if looks:
        return "", "", CODE_NOT_IN_CHART  # 오타 코드 — 이름으로 짐작하지 않는다(사용자 결정)
    code, reason = _by_org_name(name, tree)
    return (code, BY_ORG_NAME, "") if code else ("", "", reason)


#: 사유가 여럿일 때 사람에게 먼저 보일 것 — 고칠 수 있는 구체적인 것부터.
_REASON_ORDER = (CODE_NOT_IN_CHART, AMBIGUOUS, NO_CODE, NO_NAME)


def resolve(
    conn, root, sources, active, tree: dict[str, Node], *, registered=None
) -> list[Resolved]:
    """VIP 근거 채널마다 팀. 이름은 아카이브 원문 머리 → 근거 채널 등록 이름 순으로 본다."""
    registered = registered_names(conn) if registered is None else registered
    active = set(active or ())
    out = []
    for ws, ch in sorted(sources or ()):
        names = []
        try:
            names.append(rep.channel_name(root, ws, ch) if root is not None else "")
        except Exception:  # noqa: BLE001 - 아카이브를 못 읽어도 등록 이름이 있다
            names.append("")
        names.append(registered.get((ws, ch), ""))
        names = list(dict.fromkeys(n.strip() for n in names if n and n.strip()))
        found, reasons, last = None, [], ""
        for name in names:
            last = name
            code, how, reason = org_of_name(name, tree)
            if code:
                found = (name, code, how)
                break
            reasons.append(reason)
        if found:
            name, code, how = found
            out.append(
                Resolved(ws, ch, name, code, team_of(code, tree), how, "", (ws, ch) in active)
            )
            continue
        reason = next((r for r in _REASON_ORDER if r in reasons), NO_NAME)
        codes = tuple(dict.fromkeys(c for n in names for c in name_codes(n)))
        out.append(Resolved(ws, ch, last, "", None, "", reason, (ws, ch) in active, codes))
    return out


# ---------------------------------------------------------------------------
# 계획 — 블록 모으기
# ---------------------------------------------------------------------------


def _team_fields(team: Team) -> dict:
    return {
        "orgCode": team.code,
        "orgName": team.name,
        "teamCode": team.code,
        "teamName": team.name,
        "teamKind": team.kind,
        "teamHq": team.hq,
        "teamPath": list(team.path),
    }


_WORKSPACE_LABELS_SQL = "SELECT key, label FROM workspace"


def workspace_labels(conn) -> dict[str, str]:
    """워크스페이스 표시 이름(콘솔 레지스트리). 못 읽으면 빈 dict — 키를 그대로 쓴다."""
    try:
        if hasattr(conn, "transaction"):
            with conn.transaction(), conn.cursor() as cur:
                cur.execute(_WORKSPACE_LABELS_SQL)
                rows = cur.fetchall()
        else:
            with conn.cursor() as cur:
                cur.execute(_WORKSPACE_LABELS_SQL)
                rows = cur.fetchall()
    except Exception:  # noqa: BLE001 - 표시 이름일 뿐이다
        return {}
    return {str(r["key"]): str(r.get("label") or r["key"]).strip() for r in rows or ()}


#: 보고에서 빼는 채널의 업무명 — 그 워크스페이스 내용을 사람이 이미 요약해 올리는 채널이라 실으면
#: 같은 내용이 두 번 나온다(2026-12-24 오너 결정). 채널명 마지막 `_`·`-` 뒤 업무명으로 본다.
SUMMARY_TASKS = frozenset({"정기업데이트"})


def is_summary_channel(name: str) -> bool:
    """`…_정기업데이트` 처럼 요약을 다시 올리는 채널인가(팀별 중요사항 일일·주간 모두에서 뺀다)."""
    task = re.split(r"[_-]", str(name or "").strip().lstrip("#"))[-1].strip()
    return task in SUMMARY_TASKS


def channel_title(name: str) -> str:
    """채널 칸의 행 이름 — 채널의 원래 이름(앞 `#` 만 뗀다). 규칙에 맞는 이름이면 출처 이름."""
    from .channels import source_label

    return source_label(name).lstrip("#").strip()


#: 채널 칸 묶음 머리 예외 — 워크스페이스 표시 이름을 보고에서만 바꿔 부른다(2026-12-24 오너 결정:
#: 프로젝트금융 워크스페이스는 「프로젝트금융팀」 으로. 이 하나만 예외라 코드에 둔다).
GROUP_TITLES = {"프로젝트금융": "프로젝트금융팀"}


def channel_team(r: Resolved, labels: dict[str, str]) -> Team:
    """조직에 안 묶이는 근거 채널(이름에 조직 코드·조직 이름이 없다) — 채널 하나가 한 칸.

    2026-12-24 오너 결정: 그런 채널은 채널 이름이 곧 프로젝트 이름이다(지금은 tec 워크스페이스).
    버리지 않고 채널별로 싣고, 워크스페이스 표시 이름 아래 묶는다. 워크스페이스 이름을 코드에
    적지 않는다 — 규칙(`NO_CODE`)으로 정한다. 보고에 이 규칙을 설명하는 문구는 싣지 않는다.
    """
    name = channel_title(r.name) or r.channel_id
    group = labels.get(r.workspace) or r.workspace
    group = GROUP_TITLES.get(group, group)
    return Team(f"{r.workspace}:{r.channel_id}", name, CHANNEL, group, (r.workspace, r.channel_id))


def place(conn, root, sources, active) -> dict[tuple[str, str], tuple[Resolved, Team]]:
    """보고에 자리가 있는 근거 채널 → (판정, 칸). `collect` 와 진단·보충(`exec_team_watch`)이
    같은 함수로 센다 — 따로 세면 「몇 채널이 빠졌나」 가 실제 보고와 갈린다.

    요약을 다시 올리는 채널(`_정기업데이트`)·조직표에 없는 코드·계열사·비활성 조직 채널은 없다.
    """
    sources = frozenset(sources or ())
    if not sources:
        return {}
    got_all = [
        r
        for r in resolve(conn, root, sources, active, team_tree(conn))
        if not is_summary_channel(r.name)
    ]
    loose = [r for r in got_all if r.team is None and r.reason == NO_CODE]
    labels = workspace_labels(conn) if loose else {}
    placed = {(r.workspace, r.channel_id): (r, r.team) for r in got_all if r.team}
    for r in loose:
        placed[(r.workspace, r.channel_id)] = (r, channel_team(r, labels))
    return placed


def collect(conn, root, kind: str, start: date, sources, *, active=None) -> tuple[list[dict], list]:
    """VIP 근거 채널의 그 기간 digest 블록(팀 칸 섹션만)에 팀 표시를 단다. (블록, 넣은 digest id).

    항목이 없는 근거 채널(수집 중이 아니거나 그 기간 기록이 없다)도 **항목 없는 자리 블록**
    (`items: []`)으로 남긴다 — 그 팀이 「내용 없음」 으로 보이게. 이름에 조직 코드도 조직 이름도
    없는 채널(`NO_CODE`)은 채널 하나가 한 칸이다(`channel_team`). 조직표에 없는 코드(오타)·
    계열사·비활성 조직 채널은 싣지 않는다. 보내는 순간에 근거 채널·stale 을 다시 거른다.
    """
    from . import channel_digest_batch as batch

    active = batch.active_channels(conn) if active is None else active
    placed = place(conn, root, sources, active)
    if not placed:
        return [], []
    mine = [
        rep.OrgChannel(r.workspace, r.channel_id, r.name, r.org_code)
        for r, _team in placed.values()
        if r.active
    ]
    got, _used = rep.assemble(conn, kind, start, mine, root=root)
    order = {key: i for i, key in enumerate(SECTIONS)}
    blocks, used, filled = [], [], set()
    for block in got:
        items = [_to_column(i, order) for i in block.get("items") or () if i.get("section")]
        if not items:
            continue
        # 안정 정렬 — 섹션 안 순서는 digest 그대로, 다른 섹션에서 옮겨 온 항목은 그 칸 원래 항목 뒤에
        items.sort(key=lambda i: (order[i["section"]], "digestSection" in i))
        key = (block["workspace"], block["channelId"])
        blocks.append({**block, "items": items, **_team_fields(placed[key][1])})
        used.append(block["digestId"])
        filled.add(key)
    for key, (r, team) in placed.items():
        if key in filled:
            continue
        blocks.append(
            {
                "workspace": r.workspace,
                "channelId": r.channel_id,
                "label": rep.OrgChannel(r.workspace, r.channel_id, r.name, r.org_code).label,
                "items": [],
                **_team_fields(team),
            }
        )
    blocks.sort(
        key=lambda b: (
            b.get("teamKind") == CHANNEL,
            order_key(b["teamPath"]) if b.get("teamKind") != CHANNEL else (),
            b["workspace"],
            b["channelId"],
        )
    )
    return blocks, used


def _to_column(item: dict, order: dict) -> dict:
    """팀 칸에 없는 섹션의 항목은 현안 칸으로 — 원래 섹션은 `digestSection` 에 남긴다."""
    if item["section"] in order:
        return item
    return {**item, "section": OTHER_TO, "title": SECTION_TITLES[OTHER_TO], "digestSection": item["section"]}


def has_items(blocks) -> bool:
    return any(b.get("items") for b in blocks or ())


def live_blocks(conn, kind: str, blocks: list[dict], sources) -> list[dict]:
    """보내는 순간의 블록 — 지금도 VIP 근거 채널인 것만, digest 가 stale 이 된 블록은 항목을 뺀
    자리 블록으로(그 팀은 「내용 없음」). 근거 채널에서 빠진 채널은 자리도 없다(원칙 3)."""
    sources = frozenset(sources or ())
    shown = [b for b in blocks or () if (b.get("workspace"), b.get("channelId")) in sources]
    live = {id(b) for b in rep.current_blocks(conn, kind, [b for b in shown if b.get("items")])}
    out = []
    for b in shown:
        if not b.get("items") or id(b) in live:
            out.append(b)
        else:
            out.append({k: v for k, v in b.items() if k != "digestId"} | {"items": []})
    return out


# ---------------------------------------------------------------------------
# 그리기
# ---------------------------------------------------------------------------


@dataclass
class Cell:
    code: str
    name: str
    kind: str
    hq: str
    path: tuple
    blocks: list


def group(blocks: list[dict]) -> list[Cell]:
    """팀마다 한 칸. 채널이 여럿이면 항목을 합친다. 순서는 조직 트리 순."""
    cells: dict[str, Cell] = {}
    for b in blocks:
        code = str(b.get("teamCode") or b.get("orgCode") or b.get("channelId"))
        cell = cells.get(code)
        if cell is None:
            cell = cells[code] = Cell(
                code,
                str(b.get("teamName") or b.get("orgName") or code),
                str(b.get("teamKind") or ""),
                str(b.get("teamHq") or ""),
                tuple(b.get("teamPath") or (code,)),
                [],
            )
        cell.blocks.append(b)
    return sorted(cells.values(), key=_cell_order)


def _cell_order(cell: Cell) -> tuple:
    """본부·팀 칸은 조직 트리 순, 채널 칸은 그 뒤 워크스페이스 이름·채널 이름 순."""
    if cell.kind == CHANNEL:
        return (1, (), cell.hq, cell.name, cell.code)
    return (0, order_key(cell.path), "", "", cell.code)


def _items(cell: Cell, section: str) -> list[dict]:
    """한 섹션의 항목 — 채널 순서대로, 같은 문장은 한 번만."""
    out, seen = [], set()
    for b in cell.blocks:
        for item in b.get("items") or ():
            if item.get("section") != section:
                continue
            text = " ".join(str(item.get("text") or "").split())
            if text in seen:
                continue
            seen.add(text)
            out.append(item)
    # 다른 섹션에서 옮겨 온 항목(digestSection)은 여러 채널을 합쳐도 그 칸 원래 항목 뒤에
    out.sort(key=lambda i: "digestSection" in i)
    return out


def _item_text(item: dict, kind: str = "daily") -> tuple[str, str]:
    """항목 문장(마스킹·길이 상한, escape 전)과 끝 날짜 표시. 주간만 짧은 원문 날짜(`12-17`)."""
    from .sensitive_mask import mask_sensitive

    text = mask_sensitive(str(item.get("text") or "")).text
    doc = _doc_name(item, text)
    if doc:
        text = f"「{doc}」 {text}"
    if len(text) > ITEM_TEXT_HARD_MAX:
        text = text[: ITEM_TEXT_HARD_MAX - 1].rstrip() + "…"
    marks = rep.item_day_mark(item, kind)  # 일일은 날짜 없음, 주간은 `12-17`
    return text, (f" ({' · '.join(marks)})" if marks else "")


def _doc_name(item: dict, text: str) -> str:
    """첨부에서 나온 항목이 문서 이름을 밝히지 않았으면 그 이름(확장자 뺀 것)을 앞에 붙일 이름.

    링크는 싣지 않는다(2026-12-23) — 이름만 맥락으로 단다(2026-12-31 사용자 요청: 「갑은 …」 처럼
    무슨 문서인지 모르는 문장). 이름은 digest 가 문 첨부 좌표에서 찾은 정본 이름뿐이다.
    문장에 이미 그 이름이 있으면 붙이지 않는다. 문서가 여럿이면 첫 문서만.
    """
    from .sensitive_mask import mask_sensitive

    for f in item.get("files") or ():
        name = str((f or {}).get("name") or "").strip() if isinstance(f, dict) else ""
        stem = re.sub(r"\.[A-Za-z0-9]{1,5}$", "", name).strip()
        if not stem:
            continue
        stem = mask_sensitive(stem).text
        squash = "".join(stem.split())
        return "" if squash and squash in "".join(text.split()) else stem
    return ""


def _item_line(item: dict, pad: str = "", kind: str = "daily") -> str:
    """항목 한 줄(mrkdwn) — digest 문장 그대로(마스킹·escape).

    첨부 링크·표시는 달지 않는다(2026-12-23 사용자 결정 — 다른 워크스페이스 파일은 열리지 않는다).
    """
    text, tail = _item_text(item, kind)
    return f"{pad}• {rep.slack_escape(text)}{tail}"


def hq_of(cell: Cell) -> str:
    """칸이 놓일 본부 이름 — 본부 칸은 자기 자신, 팀·채널 칸은 그 위 묶음(본부·워크스페이스)."""
    return cell.name if cell.kind == "hq" else cell.hq


def group_of(cell: Cell) -> tuple[bool, str]:
    """메시지 묶음 — (채널 칸인가, 본부·워크스페이스 이름). 본부 묶음이 먼저다."""
    return cell.kind == CHANNEL, hq_of(cell)


def hq_head(name: str, *, cont: bool = False) -> str:
    return f"■ *{rep.slack_escape(name)}*" + (" (이어서)" if cont else "")


def _pads(cell: Cell) -> tuple[str, str, str]:
    """(팀 줄, 섹션 줄, 항목 줄) 들여쓰기. 본부 아래 칸은 한 칸 더 들어간다."""
    pad = rep.INDENT if hq_of(cell) else ""
    return pad, pad + rep.INDENT, pad + rep.INDENT * 2


def cell_label(cell: Cell) -> str:
    """칸 이름(escape 전) — 본부 칸 자신은 「본부 직속」."""
    return "본부 직속" if cell.kind == "hq" else cell.name


def team_head(cell: Cell, *, cont: bool = False) -> str:
    pad, _sec, _item = _pads(cell)
    return f"{pad}━ *{rep.slack_escape(cell_label(cell))}*" + (" (이어서)" if cont else "")


@dataclass(frozen=True)
class Chunk:
    """칸 안에서 나눌 수 있는 가장 작은 덩어리 = 표 한 행 — 항목 한가운데는 자르지 않는다."""

    section: str
    #: 섹션 제목 줄로 시작하나. 아니면(섹션 둘째 항목부터) 이어 받는 통에 제목을 다시 단다.
    opens: bool
    #: 글 대체본(mrkdwn) 줄.
    text: str
    #: 표 행의 「구분」(섹션 제목, 항목 없는 팀은 `—`)·「내용」 칸(escape 전 평문).
    label: str = ""
    plain: str = ""


def chunks(cell: Cell, kind: str = "daily") -> list[Chunk]:
    """칸 본문(팀 줄 뒤) 덩어리 = 표 행. 항목이 하나도 없으면 「내용 없음」 한 줄.

    섹션 제목은 첫 항목과 한 덩어리다 — 제목만 앞 통 끝에 남지 않게.
    """
    _pad, sec, pad = _pads(cell)
    filled = {s: _items(cell, s) for s in SECTIONS}
    if not any(filled.values()):
        return [Chunk("", True, f"{sec}{EMPTY_TEAM}", "—", EMPTY_TEAM)]
    out = []
    for section in SECTIONS:
        title = SECTION_TITLES[section]
        items = filled[section]
        if not items:
            out.append(Chunk(section, True, f"{sec}*{title}* {EMPTY_CELL}", title, EMPTY_CELL))
            continue
        for n, item in enumerate(items):
            text, tail = _item_text(item, kind)
            line = f"{pad}• {rep.slack_escape(text)}{tail}"
            if n == 0:
                line = f"{sec}*{title}*\n{line}"
            out.append(Chunk(section, n == 0, line, title, text + tail))
    return out


def section_cont(cell: Cell, section: str) -> str:
    _pad, sec, _item = _pads(cell)
    return f"{sec}*{SECTION_TITLES[section]}* (이어서)"


def render_cell(cell: Cell, kind: str = "daily") -> str:
    """칸 하나 — 트리 모양(본부 ■ ▸ 팀 ━ ▸ 섹션 ▸ 항목). 본부 머리는 `render_messages` 가 단다."""
    return "\n".join([team_head(cell), *(c.text for c in chunks(cell, kind))])


def _progress(skip) -> tuple[set[str], dict[str, int]]:
    """`sent_units` → (다 보낸 칸, 칸 중간까지 보낸 칸 → 보낸 행 수)."""
    done, partial = set(), {}
    for unit in skip or ():
        code, sep, count = str(unit).partition(PARTIAL)
        if not sep:
            done.add(code)
        elif count.isdigit():
            partial[code] = max(partial.get(code, 0), int(count))
    return done, partial


# ---------------------------------------------------------------------------
# 제목 · 표 메시지 (2026-12-24 오너 결정 — 본부마다 표 한 통)
# ---------------------------------------------------------------------------

_WEEKDAYS = "월화수목금토일"


def _day(d: date, *, year: bool = True) -> str:
    text = d.isoformat() if year else d.strftime("%m-%d")
    return f"{text}({_WEEKDAYS[d.weekday()]})"


def report_title(kind: str, start: date) -> str:
    """보고 제목 — 시험 발송도 같다. `start` 는 KST 날짜(일일=그날, 주간=그 주 월요일)."""
    if kind == "weekly":
        end = start + timedelta(days=6)
        return f"📋 팀별 주간 요약 · {_day(start)}~{_day(end, year=False)}"
    return f"📋 팀별 일일 요약 · {_day(start)}"


#: Slack 표 블록 한도(https://docs.slack.dev/reference/block-kit/blocks/table-block, 2026-12-24 확인):
#: 표 하나 100행(머리 행 포함)·20열, 한 메시지의 모든 표 칸 글자 합 10,000자.
TABLE_MAX_ROWS = 100
TABLE_MAX_CHARS = 10_000
#: 칸 글자 합 예산 — 한도보다 여유를 둔다(Slack 이 세는 방식이 우리와 조금 달라도 넘지 않게).
TABLE_CHAR_BUDGET = 9_000
COLUMNS = ("팀", "구분", "내용")
#: 빈 칸 — 빈 문자열이 허용되는지 문서에 없어 공백 한 글자(em space)를 넣는다.
BLANK = rep.INDENT
#: 표를 Slack 이 거절했을 때 남기는 고정 코드(그 통은 글 대체본으로 다시 보낸다).
TABLE_REJECTED = "exec_teams_table_rejected"
#: 표 자체를 받지 않는 오류 — 이것이면 글로 다시 보낸다. 다른 오류(속도 제한 등)는 재시도로.
_TABLE_ERRORS = frozenset({"invalid_blocks", "invalid_blocks_format", "invalid_arguments"})


@dataclass
class Message:
    """보낼 한 통 — 본부(또는 워크스페이스) 하나의 표. 길면 같은 묶음이 「(이어서)」 로 여러 통."""

    #: 글 대체본(mrkdwn) — 알림·표를 못 그리는 곳에 보이고, 표가 거절되면 이것을 보낸다.
    text: str
    blocks: list[dict]
    #: 이 통에 실린 칸 표시 — 다 실은 칸은 코드, 칸 중간까지면 `코드#행 수`(`sent_units`).
    units: list[str]
    group: str


def _cell(text: str) -> dict:
    return {"type": "raw_text", "text": text or BLANK}


def _row_chars(row: list[str]) -> int:
    return sum(len(x) for x in row)


@dataclass
class _Part:
    cell: Cell
    rows: list[Chunk]
    cont: bool


def _table_rows(part: _Part) -> list[list[str]]:
    out = []
    for n, chunk in enumerate(part.rows):
        team = ""
        label = chunk.label if chunk.opens else ""
        if n == 0:
            team = cell_label(part.cell) + (" (이어서)" if part.cont else "")
            if part.cont and not chunk.opens:
                label = f"{chunk.label} (이어서)"
        out.append([team, label, chunk.plain])
    return out


def _message(title: str, head: str, parts: list[_Part], units: list[str], name: str) -> Message:
    lines = [title, ""] if title else []
    if head:
        lines.append(head)
    rows = [list(COLUMNS)]
    for i, part in enumerate(parts):
        if i or not head:
            lines.append("")
        lines.append(team_head(part.cell, cont=part.cont))
        if part.cont and part.rows and not part.rows[0].opens:
            lines.append(section_cont(part.cell, part.rows[0].section))
        lines.extend(c.text for c in part.rows)
        rows.extend(_table_rows(part))
    blocks: list[dict] = []
    if title:
        blocks.append({"type": "header", "text": {"type": "plain_text", "text": title}})
    if head:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": head}})
    blocks.append(
        {
            "type": "table",
            "column_settings": [{"is_wrapped": True}] * len(COLUMNS),
            "rows": [[_cell(x) for x in row] for row in rows],
        }
    )
    text = "\n".join(lines).strip("\n")
    return Message(text, blocks, list(units), name)


class _Packer:
    """한 묶음(본부·워크스페이스)을 표 한도 안의 통들로 채운다."""

    def __init__(self, out: list[Message], name: str, cont: bool, title: str):
        self.out, self.name, self.cont, self.title = out, name, cont, title
        self.parts: list[_Part] = []
        self.units: list[str] = []
        self.rows = 0
        self.chars = _row_chars(list(COLUMNS))

    def fits(self, rows: int, chars: int) -> bool:
        return self.rows + rows <= TABLE_MAX_ROWS - 1 and self.chars + chars <= TABLE_CHAR_BUDGET

    def flush(self) -> None:
        if not self.parts:
            return
        head = hq_head(self.name, cont=self.cont) if self.name else ""
        self.out.append(_message(self.title, head, self.parts, self.units, self.name))
        self.title, self.cont = "", True
        self.parts, self.units = [], []
        self.rows, self.chars = 0, _row_chars(list(COLUMNS))


def _part_chars(part: _Part) -> int:
    return sum(_row_chars(r) for r in _table_rows(part))


def render_messages(kind: str, start: date, blocks: list[dict], *, skip=()) -> list[Message]:
    """보낼 통들 — 본부마다 표 한 통(조직 트리 순), 그 뒤 워크스페이스 묶음(채널 칸). 항목이
    하나도 없으면 빈 목록.

    제목은 보고의 첫 통에만 단다. `skip` 은 이미 보낸 칸 표시(`sent_units`)다 — 다시 보낼 때는 남은
    칸만, 제목 없이 보내고, 이미 일부가 간 묶음은 머리에 「(이어서)」 를 단다. 표 한도(행·글자)를
    넘으면 칸 경계에서, 칸 하나가 혼자 넘으면 행(항목) 경계에서 같은 묶음의 다음 통으로 나눈다.
    """
    cells = group(blocks)
    if not any(_items(c, s) for c in cells for s in SECTIONS):
        return []
    done, partial = _progress(skip)
    started = {group_of(c) for c in cells if c.code in done or c.code in partial}
    title = "" if skip else report_title(kind, start)
    groups: list[tuple[tuple[bool, str], list[Cell]]] = []
    for cell in cells:
        if cell.code in done:
            continue
        key = group_of(cell)
        if groups and groups[-1][0] == key:
            groups[-1][1].append(cell)
        else:
            groups.append((key, [cell]))
    out: list[Message] = []
    for key, members in groups:
        pack = _Packer(out, key[1], key in started, title)
        for cell in members:
            body = chunks(cell, kind)
            sent = min(partial.get(cell.code, 0), len(body) - 1)
            whole = _Part(cell, body[sent:], sent > 0)
            size = _part_chars(whole)
            if pack.parts and not pack.fits(len(whole.rows), size):
                pack.flush()  # 칸 경계에서 다음 통
            if pack.fits(len(whole.rows), size):
                pack.parts.append(whole)
                pack.units.append(cell.code)
                pack.rows += len(whole.rows)
                pack.chars += size
                continue
            # 칸 하나가 혼자 한 통을 넘는다 — 행(항목) 경계에서 나눈다
            count, part = sent, _Part(cell, [], sent > 0)
            pack.parts.append(part)
            for chunk in whole.rows:
                before = _part_chars(part)
                after = _part_chars(_Part(cell, [*part.rows, chunk], part.cont))
                if part.rows and not pack.fits(1, after - before):
                    pack.units.append(f"{cell.code}{PARTIAL}{count}")
                    pack.flush()
                    part = _Part(cell, [], True)
                    pack.parts.append(part)
                    before, after = 0, _part_chars(_Part(cell, [chunk], True))
                part.rows.append(chunk)
                pack.rows += 1
                pack.chars += after - before
                count += 1
            pack.units.append(cell.code)
        pack.flush()
        title = pack.title
    return out


def _split_text(text: str, limit: int) -> list[str]:
    """글 대체본을 줄 경계에서 `limit` 이하 덩어리로(표가 거절됐을 때만)."""
    out, cur = [], ""
    for line in text.split("\n"):
        if cur and len(cur) + 1 + len(line) > limit:
            out.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        out.append(cur)
    return out


def post_message(client, channel: str, message: Message, *, tables: dict | None = None) -> str:
    """한 통을 보낸다 — 표 블록 + 글 대체본. 보냈으면 빈 값, 아니면 Slack 오류 코드(예외 아님).

    Slack 이 표를 거절하면(`invalid_blocks` 등) 고정 코드로 남기고 그 통을 글 대체본으로 다시 보낸다
    — 내용을 잃지 않는다. `tables` 를 넘기면 거절 뒤 같은 받는 사람의 다음 통은 곧장 글로 보낸다.
    """
    import logging

    tables = {} if tables is None else tables
    if not tables.get("off"):
        try:
            client.chat_postMessage(
                channel=channel,
                text=message.text,
                blocks=message.blocks,
                unfurl_links=False,
                unfurl_media=False,
            )
            return ""
        except Exception as exc:  # noqa: BLE001
            code = rep._code(exc)
            if code not in _TABLE_ERRORS:
                return code
            logging.getLogger(__name__).warning("%s slack=%s", TABLE_REJECTED, code)
            tables["off"] = code
    for piece in _split_text(message.text, rep.MESSAGE_MAX_CHARS):
        try:
            client.chat_postMessage(
                channel=channel, text=piece, unfurl_links=False, unfurl_media=False
            )
        except Exception as exc:  # noqa: BLE001
            return rep._code(exc)
    return ""


# ---------------------------------------------------------------------------
# Canvas 한 장 (2026-12-24 오너 결정 — 표 메시지 여러 통은 읽기 어렵다)
# ---------------------------------------------------------------------------
#
# 받는 사람마다 Canvas 한 장 + DM 한 줄(제목 · Canvas 열기). 내용이 받는 사람별로 걸러지므로
# (VIPBot 권한·근거 채널·stale) **한 장을 여럿이 나눠 보지 않는다.** 만들기·권한이 실패하면
# 위 표 메시지(`render_messages`)로 보내 내용을 잃지 않는다.
#
# Canvas Markdown 근거(https://docs.slack.dev/surfaces/canvases ·
# https://docs.slack.dev/reference/methods/canvases.create, 2026-12-24 확인):
# - 제목 h1~h3, 구분선(`---`), Markdown 표 — 표 하나 300칸(`canvas_answer._split_large_tables`),
#   본문 1 MiB(`CANVAS_MAX_BYTES`)
# - 표 칸 안 목록은 문서 예시대로 `<br>` 뒤 `- ` (「Items:<br>- Apple<br>- Banana」)
# - 본문 H1 은 쓰지 않는다 — Slack 이 Canvas 제목을 따로 보여 줘 두 번 보인다(`canvas_answer.markdown`)
# - `canvases.access.set(user_ids)` 는 그 사람에게 Canvas 를 **먼저 보낸 뒤**여야 한다 → 만들기 ▸ DM ▸ 권한

#: Canvas 를 못 만들었거나 권한을 못 줘 표 메시지로 보냈을 때의 고정 코드(로그·전달 행 `error_code`).
CANVAS_FAILED = "exec_teams_canvas_failed"
#: Slack 문서상 `document_content` 상한(1 MiB). 넘으면 만들지 않고 표 메시지로.
CANVAS_MAX_BYTES = 1_048_576
#: 첫 블록 — 생성 문서 표식(수집 제외, 원칙 1 조건 5). `canvas_answer.REPORT_DISCLAIMER_MARK` 를 담는다.
CANVAS_NOTICE = (
    "> VIPBot이 각 팀별 내용을 수집하여 자동 생성한 보고서입니다. "
    "매주 월요일에는 지난주 주간 요약, 화~금요일에는 전날 일일 요약이 발송됩니다."
)
#: `sent_units` 의 Canvas 진행 표시 — 칸 코드와 섞이지 않게 `@` 로 시작한다.
U_CANVAS = "@canvas:"
U_LINK = "@link:"
U_DM = "@dm:"  # + Canvas ID — 그 Canvas 의 링크를 보냈다
U_HASH = "@hash:"  # + 그 Canvas 본문의 해시 — 재시도 때 지금 권한으로 만든 본문과 같은지
U_GRANTED = "@granted"
U_FALLBACK = "@fallback:"
#: Canvas 표의 머리 행.
CANVAS_COLUMNS = ("구분", "내용")

_MD_SPECIAL = re.compile(r"([\\`*_\[\]<>|~#])")


def _md(text: str) -> str:
    """Canvas Markdown 한 줄 — 줄바꿈은 공백, 구조 문자는 escape(표 `|`·굵게 `*`·링크 `[]`·`<…>`)."""
    return _MD_SPECIAL.sub(r"\\\1", " ".join(str(text or "").split()))


def _canvas_content(items: list[dict], kind: str) -> str:
    texts = []
    for item in items:
        text, tail = _item_text(item, kind)
        texts.append(_md(text + tail))
    if len(texts) == 1:
        return texts[0]
    # Markdown 목록(`- a<br>- b`)이 아니라 `•` 글 줄 — Slack Canvas 는 목록 칸을 열 너비 계산에 넣지 않아
    # 표가 반반으로 접힌다. 일반 글이면 내용 열이 글 길이만큼 넓어진다(2026-12-24 운영 확인).
    return "<br>".join(f"• {t}" for t in texts)


def _canvas_cell(cell: Cell, kind: str) -> list[str]:
    out = [f"### {_md(cell_label(cell))}", ""]
    filled = {s: _items(cell, s) for s in SECTIONS}
    if not any(filled.values()):
        return [*out, EMPTY_TEAM]
    out += [f"| {' | '.join(CANVAS_COLUMNS)} |", "| --- | --- |"]
    for section in SECTIONS:
        title = SECTION_TITLES[section]
        content = _canvas_content(filled[section], kind) if filled[section] else EMPTY_CELL
        out.append(f"| **{title}** | {content} |")
    return out


def _groups(cells: list[Cell]) -> list[tuple[tuple[bool, str], list[Cell]]]:
    out: list[tuple[tuple[bool, str], list[Cell]]] = []
    for cell in cells:
        key = group_of(cell)
        if out and out[-1][0] == key:
            out[-1][1].append(cell)
        else:
            out.append((key, [cell]))
    return out


def canvas_markdown(kind: str, blocks: list[dict]) -> str:
    """받는 사람 한 명의 Canvas 본문(제목·첫 블록 표식 제외). 항목이 하나도 없으면 빈 값.

    본부(조직 트리 순) ▸ 워크스페이스 묶음(채널 칸) 마다 `## ■ 이름`, 팀(프로젝트)마다 `### 팀` 과
    `| 구분 | 내용 |` 표(성과·현안·문제점·위험요인·확인필요 — 확인필요는 맨 아래). 항목이 없는 팀은
    표 없이 「내용 없음」, 빈 칸은 「특이사항 없음」. 주간 항목만 `(12-17)`. 출처·첨부·채널 ID·규칙
    설명은 싣지 않는다(2026-12-23·24 오너 결정).
    """
    cells = group(blocks)
    if not any(_items(c, s) for c in cells for s in SECTIONS):
        return ""
    groups = _groups(cells)
    lines: list[str] = []
    for n, ((_ch, name), members) in enumerate(groups):
        if n or lines:
            lines += ["---", ""]
        if name:
            lines += [f"## ■ {_md(name)}", ""]
        for cell in members:
            lines += [*_canvas_cell(cell, kind), ""]
    return "\n".join(lines).strip() + "\n"


def canvas_dm_text(title: str, permalink: str) -> str:
    """Canvas 를 알리는 DM 한 줄 — 제목과 링크뿐."""
    return f"{rep.slack_escape(title)} — <{permalink}|Canvas 열기>"


def _unit_value(done, prefix: str) -> str:
    """가장 나중에 적힌 값 — Canvas 를 다시 만들었으면 새 것이 뒤에 붙는다."""
    found = ""
    for unit in done or ():
        if str(unit).startswith(prefix):
            found = str(unit)[len(prefix) :]
    return found


def _body_hash(body: str) -> str:
    import hashlib

    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:32]


def canvas_fallback(done) -> str:
    """이미 표 메시지로 돌아선 회차면 그 사유 코드(다시 Canvas 를 만들지 않는다)."""
    return _unit_value(done, U_FALLBACK)


def table_units(done) -> list[str]:
    """`sent_units` 중 표 메시지 칸 표시만(Canvas 진행 표시 `@…` 제외)."""
    return [str(u) for u in done or () if not str(u).startswith("@")]


def send_canvas(
    client,
    dm: str,
    *,
    kind: str,
    start: date,
    blocks: list[dict],
    slack_user: str,
    workspace: str,
    ref: str,
    done=(),
    record=None,
) -> tuple[str, str]:
    """Canvas 한 장 + DM 한 줄. (결과, 코드) — 결과는 `sent`·`fallback`(코드=Canvas 실패 사유,
    호출자가 표 메시지로 보낸다)·`error`(코드=DM 오류, 재시도하면 DM 만 다시 보낸다).

    `done` 은 지난 시도의 `sent_units`, `record(units)` 는 진행 표시를 바로 적는 함수다. Canvas 를
    만들었으면 ID·링크를 적어 두므로 다시 시도해도 **두 번째 Canvas 를 만들지 않는다.**
    """
    import logging

    from . import canvas_answer

    record = record or (lambda units: None)
    if U_GRANTED in (done or ()):
        return "sent", ""
    title = report_title(kind, start)
    canvas_id, link = _unit_value(done, U_CANVAS), _unit_value(done, U_LINK)
    # 본문은 **지금** 권한·근거 채널·stale 로 거른 블록으로 만든다. 지난 시도에서 만든 Canvas 가
    # 지금 본문과 다르면(그사이 권한 회수·원문 수정) 그 Canvas 를 링크·권한 부여에 쓰지 않는다.
    body = canvas_markdown(kind, blocks)
    digest = _body_hash(body)
    if canvas_id and _unit_value(done, U_HASH) != digest:
        try:
            client.canvases_delete(canvas_id=canvas_id)
        except Exception as exc:  # noqa: BLE001 - 아직 권한을 주지 않은 Canvas 라 남아도 열 수 없다
            logging.getLogger(__name__).warning(
                "%s stale_canvas_delete slack=%s", CANVAS_FAILED, rep._code(exc)
            )
        canvas_id = link = ""

    def fallback(code: str) -> tuple[str, str]:
        logging.getLogger(__name__).warning("%s slack=%s", CANVAS_FAILED, code)
        record([U_FALLBACK + code])
        return "fallback", code

    if not canvas_id or not link:
        if len((CANVAS_NOTICE + "\n\n" + body).encode("utf-8")) > CANVAS_MAX_BYTES:
            return fallback("too_large")
        try:
            made = canvas_answer.create(
                client,
                body,
                title=title,
                bot_name="vipbot",
                provenance={"workspace": workspace, "channel_id": dm, "qa_record_id": ref},
                mrkdwn=False,
                notice=CANVAS_NOTICE,
            )
        except Exception as exc:  # noqa: BLE001 - 어떤 오류든 내용은 표 메시지로
            return fallback(rep._code(exc))
        canvas_id, link = made.canvas_id, made.permalink
        record([U_CANVAS + canvas_id, U_LINK + link, U_HASH + digest])
        done = ()  # 새 Canvas — 앞 Canvas 의 DM 표시는 이 Canvas 에 해당하지 않는다
    if U_DM + canvas_id not in (done or ()):
        try:
            client.chat_postMessage(channel=dm, text=canvas_dm_text(title, link))
        except Exception as exc:  # noqa: BLE001
            return "error", rep._code(exc)
        record([U_DM + canvas_id])
    try:
        # Slack 은 그 사람에게 Canvas 를 먼저 보낸 뒤에야 사용자 권한을 준다(문서·`slack.pilot`)
        canvas_answer.grant_user(client, canvas_id, slack_user)
    except Exception as exc:  # noqa: BLE001 - 열 수 없는 링크만 남기지 않는다
        return fallback(rep._code(exc))
    record([U_GRANTED])
    return "sent", ""


__all__ = [
    "CANVAS_FAILED",
    "CHANNEL",
    "COLUMNS",
    "EMPTY_CELL",
    "EMPTY_TEAM",
    "KEY",
    "SECTIONS",
    "TABLE_REJECTED",
    "TITLE",
    "Message",
    "Resolved",
    "Team",
    "canvas_dm_text",
    "canvas_fallback",
    "canvas_markdown",
    "chunks",
    "collect",
    "group",
    "group_of",
    "has_items",
    "hq_head",
    "hq_of",
    "live_blocks",
    "name_codes",
    "order_key",
    "org_of_name",
    "post_message",
    "registered_names",
    "render_cell",
    "render_messages",
    "report_title",
    "resolve",
    "send_canvas",
    "table_units",
    "team_of",
    "team_tree",
    "workspace_labels",
]

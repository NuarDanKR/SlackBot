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
보내는 순간: VIPBot 권한 · 근거 채널 · stale 로 다시 거른다 ─▶ 팀 경계에서 여러 통(1/n)
```

팀 묶기 규칙(`team_of`):

1. 채널 조직이 활성 태영건설 조직이 아니면 싣지 않는다
2. 그 조직에서 위로 올라가며 처음 만나는 `kind='team'` 이 팀 칸이다(현장·프로젝트는 위 팀으로)
3. 팀보다 `kind='hq'` 를 먼저 만나면(본부 직속 채널·본부 직속 현장) 그 **본부 이름**이 칸이다
4. 둘 다 없으면 채널 조직 자신이 칸이다
5. 칸 순서는 조직 트리 순 — 뿌리부터의 코드 경로를 자연 순서(ABB300 < ABB1300)로 비교한다.
   본부 칸이 그 하위 팀보다 앞에 온다. **위험·문제가 있는 팀을 앞으로 올리지 않는다** — 날마다
   같은 자리에 같은 팀이 있어야 찾는다

모양(2026-12-23 사용자 보고 반영): 조직 트리대로 **본부 머리(`■ 본부`) 한 번, 그 아래 팀(`━ 팀`)**.
본부 칸 자신은 그 본부 아래 「본부 직속」 으로 먼저 온다. 위계는 em space(`org_report.INDENT`)로
들여쓴다 — 팀 한 칸, 섹션 두 칸, 항목 세 칸. 팀 사이는 빈 줄.

여러 통 규칙(`render_parts`): Slack 본문 상한(`org_report.MESSAGE_MAX_CHARS`)을 넘으면 잘라 버리지
않고 **팀 경계에서** 나눠 `(1/3)` 처럼 번호를 단다. 같은 본부가 다음 통으로 이어지면 그 통 첫머리에
`■ 본부 (이어서)`. 한 팀 칸이 혼자 상한을 넘으면 칸 안 **섹션·항목 경계에서**(항목 한가운데는 자르지
않는다) 나누고 다음 통에 `■ 본부 (이어서)`·`━ 팀 (이어서)`(섹션 중간이면 섹션 제목 `(이어서)`)를 다시
단다. 보낸 팀은 전달 행(`org_report_delivery.sent_units`)에 통마다 적어(칸 중간까지 간 팀은
`코드#보낸 덩어리 수`), 중간에 실패해 다시 보낼 때 이미 보낸 것을 다시 보내지 않는다(「이어서」).
통 수 상한은 두지 않는다 — 다 싣는 것이 사용자 결정이고, Slack 속도 제한에 걸리면 그 자리에서
멈췄다가 재시도가 「이어서」 보낸다.

2026-12-23 사용자 결정(시험 발송 뒤):

- **첨부 링크·출처 줄을 싣지 않는다.** VIPBot 은 다른 워크스페이스 자료를 모으므로 받는 사람이 그
  파일·채널을 열 수 없다. 근거 좌표(`refs`)는 저장된 블록(`org_report.blocks`)에 그대로 남고,
  받는 사람별 VIPBot 권한·근거 채널·stale 거르기도 그대로다(원칙 2 의 이 보고 한정 예외)
- **머리는 제목 한 줄뿐** — 안내 문구·「위험요인·문제점이 있는 팀」 줄을 싣지 않는다
- **「외 N건」 없이 다 싣는다** — 길면 위 규칙대로 여러 통
- **VIP 근거 채널이 있는 팀은 늘 보인다** — 그 기간 항목이 없으면 `━ 팀` 아래 `내용 없음` 한 줄.
  채널 → 팀은 `resolve` 가 정한다: 채널명 규칙(`channels.parse`) → 이름 속 조직 코드 → 조직표의
  팀·본부 이름. 이름은 아카이브 원문 머리, 없으면 근거 채널 등록 때 적힌 이름
  (`bot_source_channel.channel_name`). 조직표에 없는 코드(오타)는 싣지 않는다
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from . import org_report as rep
from .orgsearch import OWN_COMPANY_CODE

KEY = "exec_teams"
TITLE = "팀별 중요사항"
#: 팀 칸 — 순서 고정(사용자 결정 2026-12-23, 확인필요는 2026-12-24 추가).
SECTIONS = ("achievements", "issues", "problems", "risks", "check")
EMPTY_CELL = "특이사항 없음"
#: 그 기간 항목이 하나도 없는 팀(VIP 근거 채널은 있다) — 칸들 대신 이 한 줄.
EMPTY_TEAM = "내용 없음"
#: 항목 문장 하나의 최대 글자 수. digest 문장은 이보다 훨씬 짧다 — 통 하나를 넘는 문장을 막는
#: 마지막 수단일 뿐 「외 N건」 같은 줄이기가 아니다.
ITEM_TEXT_HARD_MAX = 1_500
#: 통 머리 뒤 번호(「(이어서 12/12)」) 자리.
MARKER_RESERVE = 20
#: 칸 중간까지 보낸 팀의 `sent_units` 표시 — `코드#보낸 덩어리 수`.
PARTIAL = "#"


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


def collect(conn, root, kind: str, start: date, sources, *, active=None) -> tuple[list[dict], list]:
    """VIP 근거 채널의 그 기간 digest 블록(팀 칸 섹션만)에 팀 표시를 단다. (블록, 넣은 digest id).

    항목이 없는 근거 채널(수집 중이 아니거나 그 기간 기록이 없다)도 **항목 없는 자리 블록**
    (`items: []`)으로 남긴다 — 그 팀이 「내용 없음」 으로 보이게. 태영 조직에 안 묶이는 채널은
    싣지 않는다. 보내는 순간에 근거 채널·stale 을 다시 거른다(`live_blocks`).
    """
    from . import channel_digest_batch as batch

    active = batch.active_channels(conn) if active is None else active
    sources = frozenset(sources or ())
    if not sources:
        return [], []
    resolved = [r for r in resolve(conn, root, sources, active, team_tree(conn)) if r.team]
    if not resolved:
        return [], []
    teams = {(r.workspace, r.channel_id): r for r in resolved}
    mine = [
        rep.OrgChannel(r.workspace, r.channel_id, r.name, r.org_code) for r in resolved if r.active
    ]
    got, _used = rep.assemble(conn, kind, start, mine, root=root)
    order = {key: i for i, key in enumerate(SECTIONS)}
    blocks, used, filled = [], [], set()
    for block in got:
        items = [i for i in block.get("items") or () if i.get("section") in order]
        if not items:
            continue
        items.sort(key=lambda i: order[i["section"]])  # 안정 정렬 — 섹션 안 순서는 digest 그대로
        key = (block["workspace"], block["channelId"])
        blocks.append({**block, "items": items, **_team_fields(teams[key].team)})
        used.append(block["digestId"])
        filled.add(key)
    for r in resolved:
        key = (r.workspace, r.channel_id)
        if key in filled:
            continue
        blocks.append(
            {
                "workspace": r.workspace,
                "channelId": r.channel_id,
                "label": rep.OrgChannel(r.workspace, r.channel_id, r.name, r.org_code).label,
                "items": [],
                **_team_fields(r.team),
            }
        )
    blocks.sort(key=lambda b: (order_key(b["teamPath"]), b["workspace"], b["channelId"]))
    return blocks, used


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
    return sorted(cells.values(), key=lambda c: (order_key(c.path), c.code))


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
    return out


def _item_line(item: dict, pad: str = "", kind: str = "daily") -> str:
    """항목 한 줄 — digest 문장 그대로(마스킹·escape). 주간만 짧은 원문 날짜(`12-17`).

    첨부 링크·표시는 달지 않는다(2026-12-23 사용자 결정 — 다른 워크스페이스 파일은 열리지 않는다).
    """
    from .sensitive_mask import mask_sensitive

    text = mask_sensitive(str(item.get("text") or "")).text
    if len(text) > ITEM_TEXT_HARD_MAX:
        text = text[: ITEM_TEXT_HARD_MAX - 1].rstrip() + "…"
    marks = rep.item_day_mark(item, kind)  # 일일은 날짜 없음, 주간은 `12-17`
    tail = f" ({' · '.join(marks)})" if marks else ""
    return f"{pad}• {rep.slack_escape(text)}{tail}"


def hq_of(cell: Cell) -> str:
    """칸이 놓일 본부 이름 — 본부 칸은 자기 자신, 팀 칸은 그 위 본부. 없으면 빈 값(본부 없이 맨 위)."""
    return cell.name if cell.kind == "hq" else cell.hq


def hq_head(name: str, *, cont: bool = False) -> str:
    return f"■ *{rep.slack_escape(name)}*" + (" (이어서)" if cont else "")


def _pads(cell: Cell) -> tuple[str, str, str]:
    """(팀 줄, 섹션 줄, 항목 줄) 들여쓰기. 본부 아래 칸은 한 칸 더 들어간다."""
    pad = rep.INDENT if hq_of(cell) else ""
    return pad, pad + rep.INDENT, pad + rep.INDENT * 2


def team_head(cell: Cell, *, cont: bool = False) -> str:
    pad, _sec, _item = _pads(cell)
    name = "본부 직속" if cell.kind == "hq" else rep.slack_escape(cell.name)
    return f"{pad}━ *{name}*" + (" (이어서)" if cont else "")


@dataclass(frozen=True)
class Chunk:
    """칸 안에서 나눌 수 있는 가장 작은 덩어리 — 항목 한가운데는 자르지 않는다."""

    section: str
    #: 섹션 제목 줄로 시작하나. 아니면(섹션 둘째 항목부터) 이어 받는 통에 제목을 다시 단다.
    opens: bool
    text: str


def chunks(cell: Cell, kind: str = "daily") -> list[Chunk]:
    """칸 본문(팀 줄 뒤) 덩어리. 항목이 하나도 없으면 「내용 없음」 한 줄.

    섹션 제목은 첫 항목과 한 덩어리다 — 제목만 앞 통 끝에 남지 않게.
    """
    _pad, sec, item = _pads(cell)
    filled = {s: _items(cell, s) for s in SECTIONS}
    if not any(filled.values()):
        return [Chunk("", True, f"{sec}{EMPTY_TEAM}")]
    out = []
    for section in SECTIONS:
        title = rep.SECTION_TITLES[section]
        items = filled[section]
        if not items:
            out.append(Chunk(section, True, f"{sec}*{title}* {EMPTY_CELL}"))
            continue
        out.append(Chunk(section, True, f"{sec}*{title}*\n{_item_line(items[0], item, kind)}"))
        out.extend(Chunk(section, False, _item_line(i, item, kind)) for i in items[1:])
    return out


def section_cont(cell: Cell, section: str) -> str:
    _pad, sec, _item = _pads(cell)
    return f"{sec}*{rep.SECTION_TITLES[section]}* (이어서)"


def render_cell(cell: Cell, kind: str = "daily") -> str:
    """칸 하나 — 트리 모양(본부 ■ ▸ 팀 ━ ▸ 섹션 ▸ 항목). 본부 머리는 `render_parts` 가 단다.

    본부 아래 칸은 한 칸(`rep.INDENT`) 들어가고, 본부 칸 자신은 「본부 직속」 으로 보인다.
    본부가 없는 칸은 들여쓰지 않는다. 항목은 줄이지 않고 다 싣는다.
    """
    return "\n".join([team_head(cell), *(c.text for c in chunks(cell, kind))])


def _mark(head: str, marker: str) -> str:
    if not marker:
        return head
    first, sep, rest = head.partition("\n")
    return f"{first} {marker}{sep}{rest}"


def _progress(skip) -> tuple[set[str], dict[str, int]]:
    """`sent_units` → (다 보낸 팀, 칸 중간까지 보낸 팀 → 보낸 덩어리 수)."""
    done, partial = set(), {}
    for unit in skip or ():
        code, sep, count = str(unit).partition(PARTIAL)
        if not sep:
            done.add(code)
        elif count.isdigit():
            partial[code] = max(partial.get(code, 0), int(count))
    return done, partial


def render_parts(
    kind: str,
    start: date,
    blocks: list[dict],
    *,
    head: str = "",
    skip=(),
    title: str = TITLE,
) -> list[tuple[str, list[str]]]:
    """보낼 통들 — `[(본문, 그 통에 실린 팀 표시)]`. 항목이 하나도 없으면 빈 목록.

    팀 표시는 다 실은 팀은 코드, 칸 중간까지 실은 팀은 `코드#덩어리 수` 다. `skip` 은 이미 보낸
    표시다(다시 보내기 — 「이어서」). `head` 를 주면 첫 줄 머리를 바꾼다. 머리는 제목 한 줄뿐이다.
    """
    cells = group(blocks)
    if not any(_items(c, s) for c in cells for s in SECTIONS):
        return []
    done, partial = _progress(skip)
    resumed = bool(skip)
    cells = [c for c in cells if c.code not in done]
    if not cells:
        return []
    base = (head or rep.report_head(title, kind, start)).split("\n", 1)[0]
    room = rep.MESSAGE_MAX_CHARS - MARKER_RESERVE

    packs: list[dict] = []

    def open_pack() -> dict:
        pack = {"lines": [base], "units": [], "size": len(base), "hq": None}
        packs.append(pack)
        return pack

    def add(pack: dict, lines: list[str]) -> None:
        pack["lines"].extend(lines)
        pack["size"] += sum(len(x) + 1 for x in lines)

    def lead(pack: dict, cell: Cell, *, cont: bool) -> list[str]:
        """칸 앞 줄 — 본부가 바뀌면(또는 통 첫 칸이면) 본부 머리, 아니면 빈 줄 하나."""
        hq = hq_of(cell)
        if hq and hq != pack["hq"]:
            previous = packs[-2]["hq"] if len(packs) > 1 and not pack["units"] else None
            return ["", hq_head(hq, cont=cont or (not pack["units"] and hq == previous))]
        return [""]

    def cost(lines: list[str]) -> int:
        return sum(len(x) + 1 for x in lines)

    pack = open_pack()
    for cell in cells:
        sent = partial.get(cell.code, 0)
        body = chunks(cell, kind)
        sent = min(sent, len(body) - 1) if sent else 0
        rest = body[sent:]
        cont = sent > 0
        first = [team_head(cell, cont=cont)]
        if cont and not rest[0].opens:
            first.append(section_cont(cell, rest[0].section))
        whole = first + [c.text for c in rest]
        if pack["units"] and pack["size"] + cost(lead(pack, cell, cont=False) + whole) > room:
            pack = open_pack()  # 팀 경계에서 다음 통
        lines = lead(pack, cell, cont=cont) + whole
        if pack["size"] + cost(lines) <= room:
            add(pack, lines)
            pack["units"].append(cell.code)
            pack["hq"] = hq_of(cell)
            continue
        # 한 팀 칸이 혼자 한 통을 넘는다 — 섹션·항목 경계에서 나눈다
        add(pack, lead(pack, cell, cont=cont) + first)
        pack["hq"] = hq_of(cell)
        count = sent
        for n, chunk in enumerate(rest):
            if n and pack["size"] + len(chunk.text) + 1 > room:
                pack["units"].append(f"{cell.code}{PARTIAL}{count}")
                pack = open_pack()
                again = [*lead(pack, cell, cont=True), team_head(cell, cont=True)]
                if not chunk.opens:
                    again.append(section_cont(cell, chunk.section))
                add(pack, again)
                pack["hq"] = hq_of(cell)
            add(pack, [chunk.text])
            count += 1
        pack["units"].append(cell.code)
    packs = [p for p in packs if p["units"]]
    total = len(packs)
    out = []
    for i, p in enumerate(packs, 1):
        if total == 1 and not resumed:
            marker = ""
        else:
            marker = f"({'이어서 ' if resumed else ''}{i}/{total})"
        lines = [_mark(p["lines"][0], marker), *p["lines"][1:]]
        out.append(("\n".join(lines), list(p["units"])))
    return out


__all__ = [
    "EMPTY_CELL",
    "EMPTY_TEAM",
    "KEY",
    "SECTIONS",
    "TITLE",
    "Resolved",
    "Team",
    "chunks",
    "collect",
    "group",
    "has_items",
    "hq_head",
    "hq_of",
    "live_blocks",
    "name_codes",
    "order_key",
    "org_of_name",
    "registered_names",
    "render_cell",
    "render_parts",
    "resolve",
    "team_of",
    "team_tree",
]

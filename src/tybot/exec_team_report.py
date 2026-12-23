"""VIPBot 「팀별 중요사항」 — 지정한 경영진에게 VIP 근거 채널의 팀 digest 를 팀별 4칸으로 (2026-12-23).

2026-12-23 사용자 결정:

- VIPBot 보고가 TYBot 보고보다 중요하다. VIPBot 은 **팀별로 중요사항을** 보낸다
- 모양은 **팀별 4칸 고정** — 팀마다 `성과 · 현안 · 문제점 · 위험요인`. 칸에 항목이 없으면
  「특이사항 없음」. 채널 구분은 본문에 두지 않고 팀 칸 끝 출처에만(조직 이름·원문 날짜)
- 받는 사람은 **콘솔에서 지정한 경영진 전원**(`perspective_recipient`, 관점 `exec_teams`),
  범위는 **VIPBot 근거 채널로 등록된 모든 팀**

**새 요약이 아니다.** 항목 문장은 digest 항목 그대로(마스킹·escape)이고, 코드는 팀으로 묶고
칸에 나눠 담을 뿐이다 — 원칙 1 조건 4 의 관점 머리 요약 예외(B-110)를 넓히지 않는다.

```text
수집 중 채널 ─▶ VIP 근거 채널만 ─▶ 채널명 조직 코드 ─▶ 팀(가장 가까운 team, 없으면 그 위 hq)
        ─▶ digest 블록(4칸 섹션만) + 팀 표시 ─▶ org_report(view:exec_teams) ─▶ 전달(vipbot)
보내는 순간: VIPBot 권한 · 근거 채널 · stale 로 다시 거른다 ─▶ 팀 경계에서 여러 통(1/n)
```

팀 묶기 규칙(`team_of`):

1. 채널 조직이 활성 태영건설 조직이 아니면 싣지 않는다
2. 그 조직에서 위로 올라가며 처음 만나는 `kind='team'` 이 팀 칸이다(현장·프로젝트는 위 팀으로)
3. 팀보다 `kind='hq'` 를 먼저 만나면(본부 직속 채널·본부 직속 현장) 그 **본부 이름**이 칸이다
4. 둘 다 없으면 채널 조직 자신이 칸이다
5. 칸 순서는 조직 트리 순 — 뿌리부터의 코드 경로를 자연 순서(ABB300 < ABB1300)로 비교한다.
   본부 칸이 그 하위 팀보다 앞에 온다. **위험·문제가 있는 팀을 앞으로 올리지 않는다** — 날마다
   같은 자리에 같은 팀이 있어야 찾는다. 대신 첫 통 머리에 위험요인·문제점이 있는 팀을 이름과
   건수로 한 줄 적는다(코드가 센 수, 새 문장 없음)

모양(2026-12-23 사용자 보고 반영): 조직 트리대로 **본부 머리(`■ 본부`) 한 번, 그 아래 팀(`━ 팀`)**.
본부 칸 자신은 그 본부 아래 「본부 직속」 으로 먼저 온다. 위계는 em space(`org_report.INDENT`)로
들여쓴다 — 팀 한 칸, 섹션 두 칸, 항목 세 칸. 팀 사이는 빈 줄. 첨부를 근거로 문 항목은 원본 파일
링크(`📎<링크|파일 이름>`, `file_link`)를 달고, 링크를 만들 좌표가 없으면 옛 표시(`📎첨부 문서`).

여러 통 규칙(`render_parts`): Slack 본문 상한(`org_report.MESSAGE_MAX_CHARS`)을 넘으면 잘라 버리지
않고 **팀 경계에서** 나눠 `(1/3)` 처럼 번호를 단다. 한 팀 칸이 혼자 상한을 넘으면 칸 안 섹션별
항목 수를 줄이고 「외 N건」. 같은 본부가 다음 통으로 이어지면 그 통 첫머리에 `■ 본부 (이어서)`. 보낸 팀은 전달 행(`org_report_delivery.sent_units`)에 통마다 적어,
중간에 실패해 다시 보낼 때 이미 보낸 팀을 다시 보내지 않는다(「이어서」).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from . import org_report as rep
from .orgsearch import OWN_COMPANY_CODE

KEY = "exec_teams"
TITLE = "팀별 중요사항"
#: 팀 칸 4칸 — 순서 고정(사용자 결정 2026-12-23).
SECTIONS = ("achievements", "issues", "problems", "risks")
EMPTY_CELL = "특이사항 없음"
#: 섹션 하나에 기본으로 싣는 항목 수. 칸이 상한을 넘으면 더 줄인다.
SECTION_ITEMS_MAX = 6
#: 줄여도 칸이 넘을 때 항목 문장 하나의 최대 글자 수(마지막 수단).
ITEM_TEXT_MAX = 160
#: 칸 끝 출처에 이름을 적는 채널 수 상한. 넘으면 「외 N개 채널」.
SOURCE_LABELS_MAX = 8
#: 머리 「위험·문제 있는 팀」 줄에 적는 팀 수 상한.
INDEX_TEAMS_MAX = 10
#: 머리(첫 통의 제목·안내·색인 줄)에 남겨 두는 자리. 칸 하나는 이 자리를 뺀 크기를 넘지 않는다.
HEAD_RESERVE = 800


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
# 계획 — 블록 모으기
# ---------------------------------------------------------------------------


def collect(conn, root, kind: str, start: date, sources, *, active=None) -> tuple[list[dict], list]:
    """VIP 근거 채널의 그 기간 digest 블록(4칸 섹션만)에 팀 표시를 단다. (블록, 넣은 digest id).

    근거 채널이 아니거나 태영 조직에 안 묶이는 채널은 처음부터 싣지 않는다. 보내는 순간에 근거
    채널·stale 을 다시 거른다(`perspective_report.send_due`).
    """
    from . import channel_digest_batch as batch

    active = batch.active_channels(conn) if active is None else active
    sources = frozenset(sources or ())
    channels = [
        c for c in rep.org_channels(conn, root, active) if (c.workspace, c.channel_id) in sources
    ]
    if not channels:
        return [], []
    tree = team_tree(conn)
    teams = {}
    for c in channels:
        team = team_of(c.org_code, tree)
        if team is not None:
            teams[(c.workspace, c.channel_id)] = team
    mine = [c for c in channels if (c.workspace, c.channel_id) in teams]
    got, _used = rep.assemble(conn, kind, start, mine, root=root)
    order = {key: i for i, key in enumerate(SECTIONS)}
    blocks, used = [], []
    for block in got:
        items = [i for i in block.get("items") or () if i.get("section") in order]
        if not items:
            continue
        items.sort(key=lambda i: order[i["section"]])  # 안정 정렬 — 섹션 안 순서는 digest 그대로
        team = teams[(block["workspace"], block["channelId"])]
        blocks.append(
            {
                **block,
                "items": items,
                "orgCode": team.code,
                "orgName": team.name,
                "teamCode": team.code,
                "teamName": team.name,
                "teamKind": team.kind,
                "teamHq": team.hq,
                "teamPath": list(team.path),
            }
        )
        used.append(block["digestId"])
    blocks.sort(key=lambda b: (order_key(b["teamPath"]), b["workspace"], b["channelId"]))
    return blocks, used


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


def _item_line(item: dict, text_max: int | None, pad: str = "", kind: str = "daily") -> str:
    from .sensitive_mask import mask_sensitive

    text = mask_sensitive(str(item.get("text") or "")).text
    if text_max is not None and len(text) > text_max:
        text = text[: text_max - 1].rstrip() + "…"
    marks = rep.item_day_mark(item, kind)  # 일일은 날짜 없음, 주간은 `12-17`
    marks.extend(rep.attachment_marks(item))  # 원본 파일 링크, 없으면 옛 표시
    tail = f" ({' · '.join(marks)})" if marks else ""
    return f"{pad}• {rep.slack_escape(text)}{tail}"


def _sources(cell: Cell, pad: str = "") -> str:
    """칸 끝 출처 — 채널마다 사람이 부르는 조직 이름과 원문 날짜(`render_block` 과 같은 원칙),
    끝에 근거 첨부의 원본 파일 링크."""
    labels = []
    cited = []
    for b in cell.blocks:
        items = [i for i in b.get("items") or () if i.get("section") in SECTIONS]
        days = sorted({i["day"] for i in items if i.get("day")})
        span = days[0] if len(days) == 1 else (f"{days[0]}~{days[-1]}" if days else "")
        label = rep.slack_escape(b.get("label") or b.get("channelId"))
        labels.append(label + (f"(📄{rep.slack_escape(span)})" if span else ""))
        cited.extend(items)
    shown = labels[:SOURCE_LABELS_MAX]
    if len(labels) > SOURCE_LABELS_MAX:
        shown.append(f"외 {len(labels) - SOURCE_LABELS_MAX}개 채널")
    shown.extend(rep.source_attachments(cited))
    return f"{pad}출처: " + ", ".join(shown)


def hq_of(cell: Cell) -> str:
    """칸이 놓일 본부 이름 — 본부 칸은 자기 자신, 팀 칸은 그 위 본부. 없으면 빈 값(본부 없이 맨 위)."""
    return cell.name if cell.kind == "hq" else cell.hq


def hq_head(name: str, *, cont: bool = False) -> str:
    return f"■ *{rep.slack_escape(name)}*" + (" (이어서)" if cont else "")


def render_cell(
    cell: Cell,
    limit: int = SECTION_ITEMS_MAX,
    text_max: int | None = None,
    kind: str = "daily",
) -> str:
    """칸 하나 — 트리 모양(본부 ■ ▸ 팀 ━ ▸ 섹션 ▸ 항목). 본부 머리는 `render_parts` 가 단다.

    본부 아래 칸은 한 칸(`rep.INDENT`) 들어가고, 본부 칸 자신은 「본부 직속」 으로 보인다.
    본부가 없는 칸은 들여쓰지 않는다.
    """
    pad = rep.INDENT if hq_of(cell) else ""
    sec, item = pad + rep.INDENT, pad + rep.INDENT * 2
    name = "본부 직속" if cell.kind == "hq" else rep.slack_escape(cell.name)
    lines = [f"{pad}━ *{name}*"]
    for section in SECTIONS:
        title = rep.SECTION_TITLES[section]
        items = _items(cell, section)
        if not items:
            lines.append(f"{sec}*{title}* {EMPTY_CELL}")
            continue
        lines.append(f"{sec}*{title}*")
        lines.extend(_item_line(i, text_max, item, kind) for i in items[:limit])
        if len(items) > limit:
            lines.append(f"{item}• 외 {len(items) - limit}건")
    lines.append(_sources(cell, sec))
    return "\n".join(lines)


def fit_cell(cell: Cell, budget: int, kind: str = "daily") -> str:
    """칸 하나를 `budget` 안에. 섹션별 항목 수를 줄이고(「외 N건」), 그래도 넘으면 문장을 줄인다."""
    for limit in range(SECTION_ITEMS_MAX, 0, -1):
        text = render_cell(cell, limit, kind=kind)
        if len(text) <= budget:
            return text
    for text_max in (ITEM_TEXT_MAX, 80, 40):
        text = render_cell(cell, 1, text_max, kind)
        if len(text) <= budget:
            return text
    return text[: budget - 1] + "…"  # 출처 이름만 수십 개인 칸 — 마지막 수단


def risk_index(cells: list[Cell]) -> str:
    """첫 통 머리 한 줄 — 위험요인·문제점이 있는 팀과 건수. 코드가 센 수뿐(새 문장 없음)."""
    flagged = []
    for cell in cells:
        risks, problems = len(_items(cell, "risks")), len(_items(cell, "problems"))
        if risks or problems:
            parts = ([f"위험 {risks}"] if risks else []) + (
                [f"문제 {problems}"] if problems else []
            )
            flagged.append(f"{rep.slack_escape(cell.name)}({'·'.join(parts)})")
    if not flagged:
        return "위험요인·문제점이 적힌 팀 없음"
    shown = flagged[:INDEX_TEAMS_MAX]
    if len(flagged) > INDEX_TEAMS_MAX:
        shown.append(f"외 {len(flagged) - INDEX_TEAMS_MAX}팀")
    return "위험요인·문제점이 있는 팀: " + ", ".join(shown)


INTRO = (
    "봇이 VIPBot 근거 채널의 팀 기록(digest)을 팀별 4칸으로 모았습니다 — 새로 요약하지 않았습니다. "
    "숫자·날짜는 원문을 따릅니다."
)


def _mark(head: str, marker: str) -> str:
    if not marker:
        return head
    first, sep, rest = head.partition("\n")
    return f"{first} {marker}{sep}{rest}"


def render_parts(
    kind: str,
    start: date,
    blocks: list[dict],
    *,
    head: str = "",
    skip=(),
    title: str = TITLE,
) -> list[tuple[str, list[str]]]:
    """보낼 통들 — `[(본문, 그 통에 실린 팀 코드)]`. 없으면 빈 목록.

    `skip` 은 이미 보낸 팀 코드다(다시 보내기 — 「이어서」). `head` 를 주면 첫 줄 머리를 바꾼다.
    """
    cells = group(blocks)
    resumed = bool(skip)
    cells = [c for c in cells if c.code not in set(skip or ())]
    if not cells:
        return []
    base = head or rep.report_head(title, kind, start)
    first_head = base if resumed else "\n".join([base, INTRO, risk_index(cells)])
    budget = rep.MESSAGE_MAX_CHARS - HEAD_RESERVE
    room = rep.MESSAGE_MAX_CHARS - 20  # 번호 「(이어서 12/12)」 자리
    units = [(fit_cell(c, budget, kind), c.code, hq_of(c)) for c in cells]
    # 통 나누기 — 팀 경계에서만. 칸 하나의 값 = 빈 줄 + 칸, 본부가 바뀌면(또는 통의 첫 칸이면)
    # 본부 머리 줄도 센다(이어서 표시까지 넉넉히).
    packs: list[list[tuple[str, str, str]]] = [[]]
    size, last = len(first_head), None
    for text, code, hq in units:
        cost = 2 + len(text) + ((3 + len(hq_head(hq, cont=True))) if hq and hq != last else 0)
        if packs[-1] and size + cost > room:
            packs.append([])
            size, last = len(base), None
            cost = 2 + len(text) + ((3 + len(hq_head(hq, cont=True))) if hq else 0)
        packs[-1].append((text, code, hq))
        size += cost
        last = hq
    total = len(packs)
    out = []
    previous = None  # 앞 통의 마지막 칸이 놓인 본부
    for i, pack in enumerate(packs, 1):
        if total == 1 and not resumed:
            marker = ""
        else:
            marker = f"({'이어서 ' if resumed else ''}{i}/{total})"
        lines = [_mark(first_head if i == 1 else base, marker)]
        current = None
        for n, (text, _code, hq) in enumerate(pack):
            if hq and hq != current:
                # 본부 머리 — 같은 본부가 앞 통에서 이어지면 「(이어서)」
                lines.extend(["", hq_head(hq, cont=n == 0 and hq == previous)])
            elif n or not hq:
                lines.append("")  # 팀 사이 빈 줄
            lines.append(text)
            current = hq
        previous = pack[-1][2]
        out.append(("\n".join(lines), [c for _t, c, _h in pack]))
    return out


__all__ = [
    "EMPTY_CELL",
    "KEY",
    "SECTIONS",
    "TITLE",
    "Team",
    "collect",
    "fit_cell",
    "group",
    "hq_head",
    "hq_of",
    "order_key",
    "render_cell",
    "render_parts",
    "risk_index",
    "team_of",
    "team_tree",
]

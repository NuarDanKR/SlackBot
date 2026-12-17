"""「최근 N일 핵심 사안 top 10」 — digest 로 **채널별 후보를 작게** 고르고, 원문으로 다시 확인해 쓴다.

## 왜 따로 두나

2026-12-17 14:18 VIPBot 「최근 1주일 자료에서 토목본부장 관점의 핵심 사안 top 10을 표로 정리」
가 `prompt is too long: 1127030 tokens > 1000000` 으로 실패했다. 기간 요약은 보이는 모든 채널의
최근 원문을 한 호출에 실었고, 순위 질문도 같은 길을 탔다. 근거를 앞에서부터 잘라 맞추면 한도는
지키지만 **뒤쪽 채널은 후보조차 못 된다** — top 10 이 「앞쪽 채널 top 10」 이 된다.

## 흐름(LLM 은 마지막 한 번 — 입력 재계획·출력 재시도로 많아야 3번)

```text
보이는 채널(현재 ACL) ─▶ 일일·주간 digest 항목(stale 아님, 기간 안) ─▶ 채널마다 상위 K건(결정적 점수)
                    └▶ digest 가 없는 채널: 그 채널 기간 원문에서 상위 2줄(제한된 원문 보완)
─▶ 중복 합침(원문 좌표 공유·낱말 겹침) ─▶ 채널당 상한을 둔 후보 목록
─▶ 후보 좌표를 **지금 권한·지금 지문**으로 다시 연다(`ArchiveStore.resolve_refs`) — 못 열면 뺀다
─▶ 원문 줄만 모델에 준다(digest 문장은 고르는 데만 쓴다) ─▶ 표 + [[C_n]] ─▶ 출처는 원문 좌표
```

- 관점(「토목본부장」 등)은 `perspective_report.PERSPECTIVES` 의 섹션 순서를 **읽기만** 한다.
  B-110 관점 보고 예외(다채널 3세대 머리 요약)와 다르다 — 이것은 질문에 대한 답변이고, 사실·숫자는
  원문 줄에서만 나온다(원칙 1·2·7).
- digest 는 후보를 **고르는 길잡이**다. 항목 문장은 모델 입력에 싣지 않는다.
- 처리 범위(기간·채널 수·digest/원문 보완/자료 없음/상한으로 생략·재확인 실패)는 코드가 세어
  답변 끝 「확인 범위」 와 QA(`lane_stats[].rankedSummary`)에 남긴다.
- 입력 한도 초과(`InputBudgetExceeded`)가 나도 같은 입력을 다시 보내지 않는다 — 후보 수와
  후보당 줄을 절반으로 줄여 **한 번만** 다시 계획한다.
"""

from __future__ import annotations

import contextlib
import logging
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .evidence_refs import ARCHIVE_LINE, EvidenceRef, ref_from_hit, refs_from_json
from .gateway.base import InputBudgetExceeded, Message
from .gateway.input_budget import text_upper_bound

logger = logging.getLogger("tybot.ranked_summary")

#: 순위 질문으로 받는 N 의 범위.
MIN_TOP = 3
MAX_TOP = 20
#: 순위 질문으로 받는 최대 기간(일). 더 길면 기존 기간 요약 경로가 맡는다.
MAX_DAYS = 31
#: 채널 하나가 내는 digest 후보 수.
PER_CHANNEL_CANDIDATES = 3
#: 원문 보완: 한 채널에서 고르는 줄 수 / 보완하는 채널 상한.
RAW_LINES_PER_CHANNEL = 2
RAW_CHANNELS_MAX = 40
#: digest 를 읽는 채널 상한(처리 범위 상한). 넘는 채널은 「상한으로 생략」 으로 센다.
DIGEST_CHANNELS_MAX = 400
#: 최종 후보 목록에서 한 채널이 차지하는 자리 상한.
PER_CHANNEL_FINAL = 2
#: 후보 하나에 싣는 원문 줄 · 줄 하나의 최대 바이트(넘으면 표시하고 줄인다).
LINES_PER_CANDIDATE = 6
LINE_MAX_BYTES = 900
#: 모델에 주는 후보 원문 전체의 상한(토큰 상한 = UTF-8 바이트).
EVIDENCE_BYTES = 80_000
#: 후보 하나가 다시 여는 좌표 상한.
REFS_PER_CANDIDATE = 8
#: 같은 사안으로 볼 낱말 겹침(Jaccard).
DUP_JACCARD = 0.6

_TOP_RE = re.compile(
    r"(?:top|탑|톱|상위)\s*-?\s*(\d{1,2})(?!\d)"
    r"|(\d{1,2})\s*(?:대|가지|건|개|선)\s*(?:핵심|주요|중요)?\s*"
    r"(?:사안|이슈|현안|과제|사항|리스크|뉴스|안건|포인트)"
    r"|(?:핵심|주요|중요)\s*(?:사안|이슈|현안|과제|사항|안건)\s*(\d{1,2})\s*(?:가지|건|개|선)?",
    re.IGNORECASE,
)
#: 중요도 낱말(결정적 점수). 하나당 가점, 상한 3.
SIGNAL_WORDS = (
    "지연",
    "리스크",
    "위험",
    "문제",
    "이슈",
    "현안",
    "협의",
    "승인",
    "결재",
    "계약",
    "착공",
    "준공",
    "손실",
    "손익",
    "클레임",
    "민원",
    "사고",
    "안전",
    "중대",
    "공정",
    "원가",
    "수주",
    "입찰",
    "변경",
    "증액",
    "감액",
    "미수",
    "분쟁",
    "소송",
    "지급",
    "기성",
    "정산",
    "부족",
    "초과",
    "긴급",
    "확정",
    "보고",
    "결정",
    "합의",
    "중단",
    "재개",
    "벌점",
    "과징",
    "감사",
    "점검",
)
_DIGIT = re.compile(r"\d")
_TS = re.compile(r"^\d{4}-\d{2}-\d{2}")
#: 관점 이름 → (perspective_report 키, 조직 코드, 조직 낱말). 섹션 순서는 PERSPECTIVES 에서 읽는다.
_PERSPECTIVE_WORDS = (
    (re.compile(r"토목\s*본부장"), "hq_head", "ABB300", "토목"),
    (re.compile(r"건축\s*본부장"), "hq_head", "ABB500", "건축"),
    (re.compile(r"투자\s*사업\s*본부장"), "hq_head", "ABB1300", "투자"),
    (re.compile(r"\bCFO\b|재무\s*(?:책임자|임원)", re.IGNORECASE), "cfo", "", ""),
    (re.compile(r"\bCEO\b|대표\s*이사|사장\s*관점", re.IGNORECASE), "ceo", "", ""),
)
DEFAULT_SECTIONS = ("important", "risks", "problems", "issues", "achievements")


@dataclass(frozen=True)
class RankedRequest:
    top_n: int


@dataclass(frozen=True)
class View:
    """관점 — 섹션 가중 순서와 조직 단서. 관점이 없으면 기본 순서."""

    title: str
    sections: tuple[str, ...]
    org_code: str = ""
    org_word: str = ""


@dataclass(frozen=True)
class DigestItem:
    workspace: str
    channel_id: str
    day: str
    section: str
    text: str
    refs: tuple
    weekly: bool = False


@dataclass
class Candidate:
    workspace: str
    channel_id: str
    channel: str
    day: str
    section: str
    text: str  # 고르기·합치기에만 쓴다. 모델 입력에 싣지 않는다
    refs: list
    score: float
    origin: str  # daily · weekly · raw
    hits: list = field(default_factory=list)
    channels: set = field(default_factory=set)
    tokens: frozenset = frozenset()

    @property
    def channel_key(self) -> tuple[str, str]:
        return (self.workspace, self.channel_id)


@dataclass
class Stats:
    period_start: str = ""
    period_end: str = ""
    days: int = 0
    channels_visible: int = 0
    channels_digest: int = 0
    channels_raw: int = 0
    channels_empty: int = 0
    channels_skipped: int = 0
    digest_items: int = 0
    digest_available: bool = True
    candidates: int = 0
    merged: int = 0
    shortlisted: int = 0
    verified: int = 0
    dropped_unverified: int = 0
    final: int = 0
    llm_calls: int = 0
    replans: int = 0
    ms: int = 0

    def to_json(self) -> dict:
        return {
            "periodStart": self.period_start,
            "periodEnd": self.period_end,
            "days": self.days,
            "channelsVisible": self.channels_visible,
            "channelsDigest": self.channels_digest,
            "channelsRaw": self.channels_raw,
            "channelsEmpty": self.channels_empty,
            "channelsSkipped": self.channels_skipped,
            "digestItems": self.digest_items,
            "digestAvailable": int(self.digest_available),
            "candidates": self.candidates,
            "merged": self.merged,
            "shortlisted": self.shortlisted,
            "verified": self.verified,
            "droppedUnverified": self.dropped_unverified,
            "final": self.final,
            "llmCalls": self.llm_calls,
            "replans": self.replans,
            "ms": self.ms,
        }


# --- 질문 해석 -------------------------------------------------------------------


def parse(question: str) -> RankedRequest | None:
    """「top 10」·「핵심 사안 10가지」·「10대 이슈」 꼴이면 N. 아니면 `None`."""
    match = _TOP_RE.search(question or "")
    if not match:
        return None
    number = next((int(g) for g in match.groups() if g), 0)
    if not MIN_TOP <= number <= MAX_TOP:
        return None
    return RankedRequest(number)


def view_for(question: str) -> View:
    """질문의 관점. `PERSPECTIVES` 를 읽기만 한다(관점 보고 정의를 바꾸지 않는다)."""
    from .perspective_report import PERSPECTIVES

    for pattern, key, org_code, word in _PERSPECTIVE_WORDS:
        if pattern.search(question or ""):
            perspective = PERSPECTIVES.get(key)
            if perspective is None:
                break
            title = f"{word}본부장 관점" if word else perspective.title
            return View(title, tuple(perspective.sections), org_code, word)
    return View("", DEFAULT_SECTIONS)


# --- digest 읽기 -----------------------------------------------------------------

_DAY_SQL = """SELECT workspace, channel_id, day::text AS day, sections, false AS weekly
  FROM channel_day_digest
 WHERE stale_at IS NULL AND day >= %(start)s::date
   AND (workspace, channel_id) IN (SELECT * FROM unnest(%(ws)s::text[], %(ch)s::text[]))"""
_WEEK_SQL = """SELECT workspace, channel_id, week_start::text AS day, sections, true AS weekly
  FROM channel_week_digest
 WHERE stale_at IS NULL AND week_start >= (%(start)s::date - 6)
   AND (workspace, channel_id) IN (SELECT * FROM unnest(%(ws)s::text[], %(ch)s::text[]))"""


def items_from_rows(rows: Iterable[dict]) -> list[DigestItem]:
    """digest 행 → 항목. 원문 줄 좌표가 하나도 없는 항목은 버린다(좌표 잃은 digest 는 근거 아님)."""
    out: list[DigestItem] = []
    for row in rows:
        sections = row.get("sections")
        if not isinstance(sections, dict):
            continue
        for section, items in sections.items():
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                refs = tuple(r for r in refs_from_json(item.get("refs")) if r.kind == ARCHIVE_LINE)
                text = str(item.get("text") or "").strip()
                if not refs or not text:
                    continue
                out.append(
                    DigestItem(
                        str(row.get("workspace") or ""),
                        str(row.get("channel_id") or ""),
                        str(row.get("day") or ""),
                        str(section),
                        text,
                        refs,
                        bool(row.get("weekly")),
                    )
                )
    return out


def db_digest_items(pairs, start: str) -> list[DigestItem] | None:
    """보이는 채널의 현재(stale 아님) 일일·주간 digest 항목. DB 가 없으면 `None`(원문 보완만)."""
    from .digest_guide import _connect

    pairs = sorted({(str(w), str(c)) for w, c in pairs if w and c})
    if not pairs:
        return []
    conn = _connect()
    if conn is None:
        return None
    params = {"start": start, "ws": [w for w, _ in pairs], "ch": [c for _, c in pairs]}
    rows: list[dict] = []
    try:
        with conn.cursor() as cur:
            for sql in (_DAY_SQL, _WEEK_SQL):
                try:
                    cur.execute(sql, params)
                    rows.extend(cur.fetchall())
                except Exception as exc:  # noqa: BLE001 - 표가 없는 설치
                    logger.info("digest 조회 실패: %s", type(exc).__name__)
                    with contextlib.suppress(Exception):
                        conn.rollback()
    finally:
        with contextlib.suppress(Exception):
            conn.close()
    return items_from_rows(rows)


# --- 점수·후보 --------------------------------------------------------------------


def _tokens(text: str) -> frozenset:
    from .search_index import tokens_of

    return frozenset(t for t in tokens_of(text) if len(t) >= 2)


def _signal(text: str) -> float:
    hits = sum(1 for w in SIGNAL_WORDS if w in text)
    return min(3, hits) + (1.5 if _DIGIT.search(text) else 0.0)


def _section_weight(section: str, view: View) -> float:
    if section in view.sections:
        return 2.0 * (len(view.sections) - view.sections.index(section))
    return 0.5


def _recency(day: str, start: str, end: str) -> float:
    if not day or not start or not end or end <= start:
        return 0.0
    from datetime import date

    try:
        d0, d1, d = (date.fromisoformat(x[:10]) for x in (start, end, day))
    except ValueError:
        return 0.0
    span = max(1, (d1 - d0).days)
    return max(0.0, min(1.0, (d - d0).days / span))


def _org_bonus(doc, view: View, text: str) -> float:
    if not view.org_code and not view.org_word:
        return 0.0
    code = str(getattr(doc, "org_code", "") or "").upper()
    name = f"{getattr(doc, 'org_name', '') or ''} {getattr(doc, 'channel', '') or ''}"
    if view.org_code and code == view.org_code.upper():
        return 3.0
    if view.org_word and (view.org_word in name):
        return 3.0
    return 1.0 if view.org_word and view.org_word in text else 0.0


def digest_candidates(items, docs_by_channel, view: View, start: str, end: str) -> list[Candidate]:
    out: list[Candidate] = []
    by_channel: dict[tuple[str, str], list[Candidate]] = {}
    for item in items:
        doc = docs_by_channel.get((item.workspace, item.channel_id))
        if doc is None:
            continue  # 지금 못 보는 채널 — 행이 있어도 쓰지 않는다
        score = (
            _section_weight(item.section, view)
            + _signal(item.text)
            + _org_bonus(doc, view, item.text)
            + _recency(item.day, start, end)
            + (1.0 if item.weekly else 0.0)
            + 0.3 * min(3, len(item.refs))
        )
        cand = Candidate(
            item.workspace,
            item.channel_id,
            str(doc.channel),
            item.day,
            item.section,
            item.text,
            list(item.refs)[:REFS_PER_CANDIDATE],
            score,
            "weekly" if item.weekly else "daily",
            channels={(item.workspace, item.channel_id)},
            tokens=_tokens(item.text),
        )
        by_channel.setdefault(cand.channel_key, []).append(cand)
    for cands in by_channel.values():
        cands.sort(key=lambda c: (-c.score, c.day))
        out.extend(cands[:PER_CHANNEL_CANDIDATES])
    return out


def raw_candidates(docs, view: View, start: str, end: str, root) -> list[Candidate]:
    """digest 가 없는 채널의 **제한된 원문 보완** — 채널마다 기간 원문에서 상위 몇 줄."""
    from .archive.store import SearchHit

    out: list[Candidate] = []
    for doc, lines in docs:
        scored = []
        for line in lines:
            text = str(line.text or "")
            if len(text.strip()) < 15:
                continue
            day = str(line.ts or "")[:10]
            score = _signal(text) + _org_bonus(doc, view, text) + _recency(day, start, end)
            scored.append((score, line))
        scored.sort(key=lambda pair: (-pair[0], pair[1].lineno))
        for score, line in scored[:RAW_LINES_PER_CHANNEL]:
            hit = SearchHit(doc=doc, line=line, score=1)
            ref = ref_from_hit(hit, root)
            cand = Candidate(
                str(doc.workspace),
                str(doc.channel_id or ""),
                str(doc.channel),
                str(line.ts or "")[:10],
                "raw",
                str(line.text or ""),
                [ref] if ref is not None else [],
                score,
                "raw",
                hits=[hit],
                channels={(str(doc.workspace), str(doc.channel_id or ""))},
                tokens=_tokens(str(line.text or "")),
            )
            out.append(cand)
    return out


def _ref_key(ref) -> tuple[str, str]:
    return (str(getattr(ref, "document_path", "")), str(getattr(ref, "content_hash", "")))


def merge_duplicates(cands: list[Candidate]) -> tuple[list[Candidate], int]:
    """같은 사안을 하나로. 원문 좌표를 공유하거나 낱말이 많이 겹치면 같은 사안이다."""
    ordered = sorted(cands, key=lambda c: -c.score)
    kept: list[Candidate] = []
    merged = 0
    for cand in ordered:
        keys = {_ref_key(r) for r in cand.refs}
        twin = None
        for other in kept:
            if keys & {_ref_key(r) for r in other.refs}:
                twin = other
                break
            # 낱말 겹침은 **같은 채널 안에서만** 본다. 「공정 지연 리스크」 같은 흔한 말로 다른
            # 팀의 사안을 합치면 한 채널이 여러 채널 몫을 가져가 대표성이 깨진다. 채널을 넘는
            # 중복은 같은 원문 좌표를 가리킬 때만 합친다(위).
            union = cand.tokens | other.tokens
            if (
                cand.channel_key == other.channel_key
                and union
                and len(cand.tokens & other.tokens) / len(union) >= DUP_JACCARD
            ):
                twin = other
                break
        if twin is None:
            kept.append(cand)
            continue
        merged += 1
        # 여러 날·여러 채널에서 거듭 나온 사안은 중요도가 높다. 좌표는 합친다.
        twin.score += 0.5
        seen = {_ref_key(r) for r in twin.refs}
        for ref in cand.refs:
            if _ref_key(ref) not in seen and len(twin.refs) < REFS_PER_CANDIDATE:
                twin.refs.append(ref)
                seen.add(_ref_key(ref))
        for hit in cand.hits:
            if hit not in twin.hits:
                twin.hits.append(hit)
        twin.channels |= cand.channels
    return kept, merged


def diverse(cands: list[Candidate], size: int, *, per_channel: int = PER_CHANNEL_FINAL) -> list:
    """점수 순으로 고르되 한 채널이 `per_channel` 자리를 넘지 않게. 모자라면 상한을 푼다."""
    ordered = sorted(cands, key=lambda c: -c.score)
    picked: list[Candidate] = []
    count: dict[tuple[str, str], int] = {}
    for cand in ordered:
        if len(picked) >= size:
            break
        if count.get(cand.channel_key, 0) >= per_channel:
            continue
        picked.append(cand)
        count[cand.channel_key] = count.get(cand.channel_key, 0) + 1
    if len(picked) < size:
        for cand in ordered:
            if len(picked) >= size:
                break
            if cand not in picked:
                picked.append(cand)
    return picked


def verify(store, ctx, cands: list[Candidate], root) -> tuple[list[Candidate], int]:
    """후보의 원문 좌표를 **지금 권한·지금 지문**으로 다시 연다. 못 연 후보는 뺀다.

    원문 보완 후보는 방금 보이는 문서에서 읽은 줄이라 그대로 둔다. digest 후보는 한 번의
    `resolve_refs` 로 묶어 연다(채널 수만큼 권한 계산을 되풀이하지 않는다).
    """
    pending = [c for c in cands if c.origin != "raw"]
    refs: list[EvidenceRef] = []
    seen: set = set()
    for cand in pending:
        for ref in cand.refs:
            key = _ref_key(ref)
            if key not in seen:
                seen.add(key)
                refs.append(ref)
    by_key: dict[tuple[str, str], object] = {}
    if refs:
        try:
            hits, dropped = store.resolve_refs(refs, ctx)
        except Exception as exc:  # noqa: BLE001 - 재확인 실패는 후보를 빼는 쪽으로
            logger.warning("top 후보 좌표 재확인 실패: %s", type(exc).__name__)
            hits, dropped = [], ["resolve_failed"]
        if dropped:
            logger.info("top 후보 좌표 일부를 버렸다 codes=%s", ",".join(dropped))
        for hit in hits:
            ref = ref_from_hit(hit, root)
            if ref is not None:
                by_key[_ref_key(ref)] = hit
    out: list[Candidate] = []
    lost = 0
    for cand in cands:
        if cand.origin == "raw":
            out.append(cand)
            continue
        found = [by_key[_ref_key(r)] for r in cand.refs if _ref_key(r) in by_key]
        if not found:
            lost += 1
            continue
        cand.hits = found
        out.append(cand)
    return out, lost


# --- 모델 입력 -------------------------------------------------------------------


def _line_text(hit) -> str:
    text = f"[{hit.line.ts}] {hit.line.speaker}: {hit.line.text}"
    raw = text.encode("utf-8")
    if len(raw) <= LINE_MAX_BYTES:
        return text
    return raw[:LINE_MAX_BYTES].decode("utf-8", errors="ignore") + " …(줄임)"


def evidence_blocks(cands: list[Candidate], ctx, *, budget: int, lines: int) -> list[str]:
    """후보마다 원문 줄 블록. digest 문장은 넣지 않는다. 전체가 `budget` 바이트 안이다."""
    from .channels import source_label

    share = max(400, budget // max(1, len(cands)))
    blocks: list[str] = []
    for i, cand in enumerate(cands, 1):
        ws = "" if cand.workspace == ctx.workspace else f" ({cand.workspace})"
        head = f"### [C_{i}] {source_label(cand.channel)}{ws} · {cand.day}"
        body: list[str] = []
        room = share - text_upper_bound(head) - 2
        ordered = sorted(cand.hits, key=lambda h: (str(h.line.ts or ""), h.line.lineno))
        for hit in ordered[:lines]:
            row = _line_text(hit)
            cost = text_upper_bound(row) + 1
            if cost > room:
                break
            room -= cost
            body.append(row)
        if body:
            blocks.append(head + "\n" + "\n".join(body))
        else:
            blocks.append(head + "\n" + _line_text(ordered[0])[: max(80, share // 4)])
    return blocks


def prompt(question: str, view: View, top_n: int, blocks: list[str]) -> str:
    focus = (
        f"관점: {view.title} — 다음 순서로 비중을 두세요: "
        + ", ".join(_section_titles(view.sections))
        if view.title
        else "관점: 경영 판단에 영향이 큰 순서"
    )
    return (
        "<원문>\n" + "\n\n".join(blocks) + "\n</원문>\n\n"
        f"질문: {question}\n\n"
        f"{focus}\n"
        f"위 후보(C_번호) 가운데 가장 중요한 {top_n}건을 골라 순위를 매겨 Markdown 표로 쓰세요. "
        "열: 순위 | 사안 | 핵심 내용 | 조직 | 날짜. 같은 사안이 여러 후보에 있으면 한 행으로 합치세요. "
        "각 행 끝 칸에 그 행이 근거로 쓴 후보 표시 [[C_번호]]를 붙이세요. "
        "숫자·날짜·조직명은 위 원문에 있는 것만 쓰고, 원문에 없는 값을 계산하거나 지어내지 마세요. "
        f"근거가 있는 후보가 {top_n}건보다 적으면 있는 만큼만 쓰고 표 아래에 그 사실을 한 줄로 밝히세요."
    )


def _section_titles(sections) -> list[str]:
    from .org_report import SECTION_TITLES

    return [SECTION_TITLES.get(s, s) for s in sections]


def coverage(stats: Stats) -> str:
    """확인 범위 — 코드가 센 사실. 모델에게 쓰게 하지 않는다."""
    lines = [
        "*확인 범위*",
        f"- 기간: {stats.period_start} ~ {stats.period_end} (최근 {stats.days}일)",
    ]
    channel_bits = [
        f"볼 수 있는 채널 {stats.channels_visible}개 중 일일·주간 요약 사용 {stats.channels_digest}개",
        f"원문 보완 {stats.channels_raw}개",
        f"기간 자료 없음 {stats.channels_empty}개",
    ]
    if stats.channels_skipped:
        channel_bits.append(f"처리 상한으로 보지 못한 채널 {stats.channels_skipped}개")
    lines.append("- 채널: " + " · ".join(channel_bits))
    if not stats.digest_available:
        lines.append("- 일일·주간 요약을 읽지 못해 원문 보완만으로 후보를 골랐습니다.")
    lines.append(
        f"- 후보 {stats.candidates}건 → 중복 합침 {stats.merged}건 → 원문 재확인 {stats.verified}건"
        + (
            f" (현재 권한·최신 원문으로 확인하지 못해 뺀 후보 {stats.dropped_unverified}건)"
            if stats.dropped_unverified
            else ""
        )
    )
    return "\n".join(lines)


# --- 실행 ------------------------------------------------------------------------


@dataclass
class Outcome:
    text: str
    used: list  # 근거로 쓴 후보
    pool: list  # 모델에 보낸 후보
    model: str | None
    cost: float
    stats: Stats
    error: str = ""
    input_estimate: dict = field(default_factory=dict)


def run(
    *,
    store,
    router,
    ctx,
    question: str,
    request: RankedRequest,
    days: int,
    cutoff: str,
    end: str,
    visible_docs,
    system_prompt: str,
    model: str | None,
    sensitivity,
    max_tokens: int,
    digest_reader: Callable | None,
    table_directive: Callable[[str], str] = lambda p: p,
) -> Outcome:
    """순위 요약 한 번. 모델 호출은 많아야 3번(입력 재계획 1번 + 빈 본문·잘림 재시도 1번)."""
    started = time.perf_counter()
    root = Path(store.root)
    view = view_for(question)
    stats = Stats(period_start=cutoff, period_end=end, days=days)

    # 1. 채널 — 지금 보이는 문서만(호출부가 현재 ACL 로 거른 목록).
    channels: dict[tuple[str, str], object] = {}
    lines_by_channel: dict[tuple[str, str], list] = {}
    for doc in visible_docs:
        key = (str(doc.workspace), str(doc.channel_id or doc.channel))
        recent = [
            ln
            for ln in doc.raw_lines
            if _TS.match(ln.ts or "") and (not cutoff or ln.ts[:10] >= cutoff)
        ]
        channels.setdefault(key, doc)
        if recent:
            lines_by_channel.setdefault(key, []).append((doc, recent))
    stats.channels_visible = len(channels)
    channel_docs = {k: d for k, d in channels.items() if getattr(d, "channel_id", None)}

    # 2. digest 항목(보이는 채널만, 상한 안).
    active = sorted(
        channel_docs,
        key=lambda k: -sum(len(lines) for _d, lines in lines_by_channel.get(k, [])),
    )
    if len(active) > DIGEST_CHANNELS_MAX:
        stats.channels_skipped += len(active) - DIGEST_CHANNELS_MAX
        active = active[:DIGEST_CHANNELS_MAX]
    items: list[DigestItem] | None = []
    if digest_reader is not None and active:
        try:
            items = digest_reader(active, cutoff)
        except Exception as exc:  # noqa: BLE001 - digest 없이 원문 보완으로
            logger.warning("digest 항목을 읽지 못했습니다: %s", type(exc).__name__)
            items = None
    if items is None:
        stats.digest_available = False
        items = []
    allowed = set(active)
    items = [i for i in items if (i.workspace, i.channel_id) in allowed]
    stats.digest_items = len(items)
    cands = digest_candidates(items, channel_docs, view, cutoff, end)
    with_digest = {c.channel_key for c in cands}
    stats.channels_digest = len(with_digest)

    # 3. digest 가 없는 채널은 제한된 원문 보완.
    lacking = [k for k in channels if k not in with_digest and k in lines_by_channel]
    lacking.sort(key=lambda k: -sum(len(lines) for _d, lines in lines_by_channel[k]))
    if len(lacking) > RAW_CHANNELS_MAX:
        stats.channels_skipped += len(lacking) - RAW_CHANNELS_MAX
        lacking = lacking[:RAW_CHANNELS_MAX]
    raw = raw_candidates(
        [pair for k in lacking for pair in lines_by_channel[k]], view, cutoff, end, root
    )
    stats.channels_raw = len({c.channel_key for c in raw})
    stats.channels_empty = sum(
        1 for k in channels if k not in with_digest and k not in lines_by_channel
    )
    cands.extend(raw)
    stats.candidates = len(cands)

    # 4. 중복 합침 → 채널 다양성을 지킨 목록 → 원문 재확인.
    cands, stats.merged = merge_duplicates(cands)
    pool_size = min(len(cands), request.top_n + max(3, request.top_n // 2))
    shortlist = diverse(cands, min(len(cands), pool_size * 2))
    stats.shortlisted = len(shortlist)
    verified, stats.dropped_unverified = verify(store, ctx, shortlist, root)
    stats.verified = len(verified)
    pool = diverse(verified, pool_size)
    if not pool:
        stats.ms = round((time.perf_counter() - started) * 1000)
        return Outcome("", [], [], None, 0.0, stats, error="no_candidates")

    # 5. 한 번 쓴다. 입력 한도에 걸리면 **더 좁게** 한 번만 다시 계획한다.
    budget, lines = EVIDENCE_BYTES, LINES_PER_CANDIDATE
    cost = 0.0
    resp = None
    last_bound = None
    for attempt in range(2):
        blocks = evidence_blocks(pool, ctx, budget=budget, lines=lines)
        user = table_directive(prompt(question, view, request.top_n, blocks))
        messages = [Message("system", system_prompt), Message("user", user)]
        bound = sum(text_upper_bound(m.content) for m in messages)
        if last_bound is not None and bound >= last_bound:
            break  # 더 작아지지 않는 재시도는 하지 않는다
        last_bound = bound
        try:
            stats.llm_calls += 1
            resp = router.complete(
                messages, model=model, sensitivity=sensitivity, max_tokens=max_tokens
            )
            break
        except InputBudgetExceeded as exc:
            logger.warning(
                "top 요약 입력 한도 초과 attempt=%d tokens=%d limit=%d — 범위를 줄여 재계획",
                attempt + 1,
                exc.input_tokens,
                exc.limit,
            )
            stats.replans += 1
            pool = pool[: max(1, len(pool) // 2)]
            budget, lines = budget // 2, max(1, lines // 2)
            resp = None
    stats.final = len(pool)
    stats.ms = round((time.perf_counter() - started) * 1000)
    if resp is None:
        return Outcome("", [], pool, model, cost, stats, error="input-too-large")
    cost += float(resp.cost_usd or 0.0)
    # 출력 쪽 실패(빈 본문·길이 한도)는 **같은 작은 입력**에 짧게 쓰라는 지시를 더해 한 번만
    # 다시 묻는다. 입력은 이미 예산 안이다 — 입력 초과의 재시도와는 다르다.
    retry_note = ""
    if not resp.text.strip():
        retry_note = (
            "\n\n답변 본문을 간결하게 작성하세요. 원문에서 확인된 범위만큼 제시하고, "
            "출처에 없는 내용은 추가하지 마세요."
        )
    elif resp.stop_reason == "max_tokens":
        retry_note = (
            "\n\n직전 응답이 길이 한도로 잘렸습니다. 각 행을 두 문장 이내로 줄이고 표를 끝까지 "
            "완결하세요. [[C_번호]] 표시도 남기세요."
        )
    if retry_note:
        try:
            stats.llm_calls += 1
            again = router.complete(
                [messages[0], Message("user", messages[1].content + retry_note)],
                model=model, sensitivity=sensitivity, max_tokens=max_tokens,
            )
            cost += float(again.cost_usd or 0.0)
            if again.text.strip():
                resp = again
        except InputBudgetExceeded:
            logger.warning("top 요약 출력 재시도가 입력 한도에 걸렸습니다")
        except Exception as exc:  # noqa: BLE001 - 재시도 실패는 첫 응답으로 판단
            logger.warning("top 요약 출력 재시도 실패: %s", type(exc).__name__)
    stats.ms = round((time.perf_counter() - started) * 1000)
    if not resp.text.strip():
        return Outcome("", [], pool, resp.model, cost, stats, error="empty_output")
    marker = re.compile(r"\[\[C_(\d+)\]\]")
    used_idx = sorted(
        {
            int(m.group(1)) - 1
            for m in marker.finditer(resp.text)
            if 1 <= int(m.group(1)) <= len(pool)
        }
    )
    text = marker.sub("", resp.text).strip()
    return Outcome(
        text,
        [pool[i] for i in used_idx],
        pool,
        resp.model,
        cost,
        stats,
        input_estimate={
            "model": resp.model,
            "inputTokens": int(getattr(resp, "input_estimate_tokens", 0) or 0),
            "inputLimit": int(getattr(resp, "input_limit_tokens", 0) or 0),
            "method": str(getattr(resp, "input_estimate_method", "") or ""),
            "outputReserve": int(max_tokens),
            "replans": stats.replans,
        },
    )


__all__ = [
    "Candidate",
    "DigestItem",
    "Outcome",
    "RankedRequest",
    "Stats",
    "View",
    "coverage",
    "db_digest_items",
    "items_from_rows",
    "merge_duplicates",
    "parse",
    "run",
    "view_for",
]

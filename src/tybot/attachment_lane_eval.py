"""첨부 우선 검색 lane 회귀 평가(B-111). 합성 아카이브로 「모델에 무엇이 먼저 갔나」 를 센다.

운영 문제 패킷은 저장소에 들어올 수 없다(사내 질문·답변 원문). 그래서 그 패킷이 보인
**모양**만 합성 사례로 옮겼다 — 같은 낱말의 채팅이 첨부 본문을 밀어낸 수치 질문, 색인에서
빠진 첨부, 파일명만 반복하는 채팅 줄, 헤더·합계와 떨어진 표 행, 「전체·순위」 요청, 대화 질문.
사례 표는 `tests/fixtures/attachment_lane_eval/cases.json` 이다.

평가는 **공개 경로만** 쓴다 — `AnswerEngine.answer()` 를 가짜 모델로 부르고, 모델이 받은
`<원문>` 블록을 센다. 그래서 같은 함수가 lane 도입 전 코드에서도 돈다(전후 비교).

결과는 숫자뿐이다: 모델 입력의 첨부/채팅 근거 수, 정답 줄(gold) 선택률, 첫 근거의 종류,
걸린 시간. 질문·본문은 결과에 싣지 않는다.

## 경로(B-111 2단계)

사례의 `path` 가 어느 공개 경로로 부를지 정한다 — 모든 답변 경로가 같은 lane 정책을 쓰는지
본다.

| path | 부르는 것 |
|---|---|
| `answer`(기본) | `AnswerEngine.answer()` |
| `advise` | `AnswerEngine.advise()` — 판단 질문의 사내 사실 근거 |
| `summarize` | `AnswerEngine.summarize()` — 기간 요약(채널 대화는 꼬리, 첨부는 구조 구간·첫머리) |
| `scoped` | `prior_question` 으로 한 번 답한 뒤 그 답의 `EvidenceRef` 를 현재 권한으로 다시 열어 |
|  | `answer(evidence_hits=…)` — 「방금 파일 표로 다시」 |
| `followup` | 위와 같이 다시 연 근거에 `_widen_followup`(새 낱말 재검색)을 더해 `answer` |

`vision` 이 있으면 그 첨부(이미지)의 AI 전사 줄을 사진 길잡이가 돌려준 것처럼 넣는다 — 같은
이미지의 로컬 OCR 줄(`forbidden`)이 모델에 가면 안 된다.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

#: 사례 표 기본 위치(저장소 기준).
DEFAULT_CASES = (
    Path(__file__).resolve().parents[2]
    / "tests"
    / "fixtures"
    / "attachment_lane_eval"
    / "cases.json"
)

#: 평가가 흉내 내는 봇 설정. 운영 값(`profile_bots`)과 같은 상수를 쓴다.
CONFIGS = ("tybot", "vipbot")


@dataclass
class CaseResult:
    case_id: str
    config: str
    input_lines: int
    attachment_lines: int
    chat_lines: int
    gold_total: int
    gold_found: int
    gold_chat_total: int
    gold_chat_found: int
    first_kind: str
    elapsed_ms: int
    lane_stats: dict[str, Any] = field(default_factory=dict)
    # --- B-111 2단계(rhwp·revision·ACL). 숫자만 — 사례가 그 칸을 안 쓰면 0 이다.
    #: 낡은 판·삭제된 파일 본문(`stale`)이 모델 입력에 든 수. 0 이어야 최신 판만 골랐다.
    stale_total: int = 0
    stale_found: int = 0
    #: 권한 밖 같은 이름 파일 본문(`forbidden`)이 모델 입력·답변에 든 수. 늘 0 이어야 한다.
    forbidden_total: int = 0
    forbidden_found: int = 0
    #: 미확인 사유(`expect_unresolved`)를 기대한 사례면 1, 그 코드가 정확히 맞았으면 1.
    unresolved_checked: int = 0
    unresolved_correct: int = 0
    path: str = "answer"
    search_attachment_ms: int = 0
    attachment_fallback_scanned: int = 0

    @property
    def attachment_selected(self) -> bool:
        return self.gold_total > 0 and self.gold_found == self.gold_total


def load_cases(path: Path | str | None = None) -> dict:
    return json.loads(Path(path or DEFAULT_CASES).read_text(encoding="utf-8"))


def _table_lines(table: dict) -> list[str]:
    lines = [table["title"], table["header"], "|" + "---|" * (table["header"].count("|") - 1)]
    special = {int(k): v for k, v in (table.get("special") or {}).items()}
    for n in range(1, int(table["rows"]) + 1):
        lines.append(special.get(n) or table["row"].format(n=n, d=n % 8 + 1))
    if table.get("total"):
        lines.append(table["total"])
    return lines


def attachment_body(spec: dict) -> list[str]:
    """사례의 첨부 본문 줄. 표 사양이면 행을 펼친다."""
    if "table" in spec:
        return _table_lines(spec["table"])
    return list(spec.get("body") or ())


def build_archive(root: Path, suite: dict, case: dict):
    """사례 하나의 합성 아카이브를 `root` 에 쓴다. `(store, ctx)` 를 돌려준다."""
    from .access import RequestContext
    from .archive import attachment_doc, writer
    from .archive.store import ArchiveStore

    workspace, channel, channel_id = suite["workspace"], suite["channel"], suite["channel_id"]
    base = datetime(2026, 11, 2, tzinfo=UTC)
    chat = case.get("chat") or {}
    messages = [
        writer.IncomingMessage(
            base + timedelta(minutes=i),
            f"담당자{i % 5}",
            chat["template"].format(i=i),
            source_ts=f"1793000000.{i:06d}",
        )
        for i in range(int(chat.get("count") or 0))
    ]
    if messages:
        writer.ingest(
            root,
            workspace=workspace,
            channel=channel,
            channel_id=channel_id,
            acl=[channel],
            messages=messages,
        )
    deleted = [str(ts) for ts in case.get("deleted") or ()]
    if deleted:
        # 삭제 표시 줄(`revision_reader.DELETE_MARKERS`). DB 없이도 그 메시지의 첨부가 빠진다.
        writer.ingest(
            root,
            workspace=workspace,
            channel=channel,
            channel_id=channel_id,
            acl=[channel],
            messages=[
                writer.IncomingMessage(
                    base + timedelta(hours=1, minutes=i), "담당자0", "[삭제됨]", source_ts=ts
                )
                for i, ts in enumerate(deleted)
            ],
        )
    for index, spec in enumerate(case.get("attachments") or ()):
        # 다른 채널(권한 밖) 첨부는 그 채널 ACL 만 갖는다.
        own_channel = spec.get("channel", channel)
        doc = attachment_doc.AttachmentDoc(
            workspace=workspace,
            channel_id=spec.get("channel_id", channel_id),
            channel=own_channel,
            file_id=spec["file_id"],
            name=spec["name"],
            revision=spec.get("revision", f"r{index + 1:02d}"),
            visibility="private",
            acl=frozenset({own_channel}),
            text="\n".join(attachment_body(spec)),
            conversion_state=spec.get("state", attachment_doc.CONVERTED),
            message_ts=spec.get("message_ts", f"1792000000.{index:06d}"),
            filetype=Path(spec["name"]).suffix.lstrip("."),
            sha256="e" * 64,
            staged_at="2026-11-01T00:00:00+00:00",
            converted_at=spec.get("converted_at", "2026-11-01T00:10:00+00:00"),
        )
        path = root / doc.relative_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(attachment_doc.render(doc), encoding="utf-8")
    for spec in case.get("staging") or ():
        write_staging(root, suite, spec)
    store = ArchiveStore(root)
    ctx = RequestContext(workspace=workspace, channels=frozenset({channel}))
    return store, ctx


def write_staging(root: Path, suite: dict, spec: dict) -> Path:
    """사례의 staging metadata 한 장(rhwp 위임 HWP·변환 앱 PDF·실패 상태).

    채널 폴더 안(`<ws>/<channel_id>__eval/staging/`)에 쓴다 — `attachment_review.scan` 이
    읽는 자리이고, 사례마다 루트가 달라 서로 섞이지 않는다. 본문은 쓰지 않는다.
    """
    from .archive import rhwp_link

    channel_id = spec.get("channel_id", suite["channel_id"])
    folder = root / suite["workspace"] / f"{channel_id}__eval" / "staging" / spec["file_id"]
    folder.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {
        "schema_version": 1,
        "slack_file_id": spec["file_id"],
        "name": spec["name"],
        "filetype": Path(spec["name"]).suffix.lstrip(".").lower(),
        "status": spec.get("status", "converted"),
        "conversion_state": spec.get("conversion_state", "succeeded"),
        "error_code": spec.get("error_code", ""),
        "staged_at": spec.get("staged_at", "2026-11-01T00:00:00+00:00"),
        "origin_message_ts": spec["message_ts"],
    }
    if spec.get("converter_app_id"):
        meta[rhwp_link.ORIGIN_KEY] = {
            "schema": 1,
            "app_id": spec["converter_app_id"],
            "approved": spec.get("approved", True),
            "policy_state": "db",
        }
    path = folder / "metadata.json"
    path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


class _Capture:
    """모델 호출을 받아 두기만 하는 가짜 공급자."""

    name = "anthropic"

    def __init__(self) -> None:
        self.calls: list = []

    def complete(self, spec, messages, *, max_tokens=1024, temperature=0.0):
        from .gateway.base import LLMResponse

        self.calls.append(list(messages))
        body = "평가용 답변"
        if "[SOURCE_1]" in messages[-1].content:
            body += " [[SOURCE_1]]"
        return LLMResponse(body, spec.model, self.name, 10, 5, 0.0)


def _engine(store, config: str):
    from . import answer as answer_module
    from .gateway.base import ModelSpec, Sensitivity
    from .gateway.cost import CostGuard
    from .gateway.router import Router

    capture = _Capture()
    router = Router(
        providers={"anthropic": capture},
        registry={
            "claude-sonnet-5": ModelSpec(
                "claude-sonnet-5", "anthropic", 3.0, 15.0, Sensitivity.CONFIDENTIAL
            )
        },
        cost_guard=CostGuard(100.0),
    )
    if config == "vipbot":
        options = dict(
            max_hits=answer_module.VIP_MAX_HITS,
            exhaustive_search=True,
            per_document_hits=answer_module.VIP_PER_DOCUMENT_HITS,
        )
    else:
        options = dict(
            max_hits=answer_module.BOT_MAX_HITS,
            per_document_hits=answer_module.BOT_PER_DOCUMENT_HITS,
            exhaustive_max_lines=answer_module.DEFAULT_EXHAUSTIVE_MAX_LINES,
            focus_terms=True,
        )
    engine = answer_module.AnswerEngine(
        store, router, allow_master_business_answers=True, **options
    )
    return engine, capture


@contextlib.contextmanager
def _no_database() -> Iterator[None]:
    """DB 없이 돈다 — 색인·Vision·digest 길잡이가 운영 DB 에 붙지 않게."""
    saved = os.environ.pop("DATABASE_URL", None)
    try:
        yield
    finally:
        if saved is not None:
            os.environ["DATABASE_URL"] = saved


@contextlib.contextmanager
def _simulated_index(store, ctx, mode: str) -> Iterator[None]:
    """`chat_only` — 색인에는 채팅 줄만 있고 첨부 정본은 빠진 상태를 흉내 낸다."""
    from . import search_index

    if mode != "chat_only":
        yield
        return
    rels = {}
    rows = []
    for doc in store._visible_channel_docs(ctx):
        for line in doc.raw_lines:
            path = search_index.rel_path(line.source_path or doc.path, store.root)
            rels[path] = rels.get(path, 0) + 1
            rows.append((path, line))

    def candidates(query, _channels, *_a, **_k):
        tokens = search_index.tokens_of(query)
        return [
            search_index.Candidate(doc_path=path, line_no=line.lineno, spoken_at=line.ts)
            for path, line in rows
            if search_index.score_line(tokens, query, line.speaker, line.text)
        ]

    saved = {
        name: getattr(search_index, name)
        for name in ("candidates", "indexed_counts", "attachment_candidates")
        if hasattr(search_index, name)
    }
    search_index.candidates = candidates
    search_index.indexed_counts = lambda paths: {p: rels[p] for p in paths if p in rels}
    if "attachment_candidates" in saved:
        search_index.attachment_candidates = lambda *_a, **_k: []
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(search_index, name, value)


@contextlib.contextmanager
def _vision(store, ctx, case: dict) -> Iterator[None]:
    """사례의 `vision` — 사진 길잡이가 그 이미지의 AI 전사 줄을 돌려준 것처럼 한다(DB 없음)."""
    from . import image_guide
    from .archive import attachment_reader
    from .archive.store import RawLine, SearchHit

    spec = case.get("vision")
    if not spec:
        yield
        return
    target = case["attachments"][int(spec.get("attachment", 0))]["name"]
    doc = next(
        d
        for d in attachment_reader.archive_docs(store.root, store.visible_channel_docs(ctx))
        if d.raw_lines and d.raw_lines[0].speaker == target
    )
    hits = [
        SearchHit(
            doc,
            RawLine(
                doc.raw_lines[0].ts,
                target,
                f"{image_guide.VISION_TRANSCRIPT_LABEL} {text}",
                9000 + index,
                doc.path,
            ),
            3,
        )
        for index, text in enumerate(spec["lines"])
    ]
    saved = image_guide.expand
    image_guide.expand = lambda *_a, **_k: list(hits)
    try:
        yield
    finally:
        image_guide.expand = saved


def _call(engine, case: dict, ctx, store, config: str) -> object:
    """사례의 경로(`path`)대로 공개 경로를 부른다."""
    from .intent import Intent

    path = case.get("path", "answer")
    terms = list(case.get("terms") or ()) or None
    if path == "advise":
        return engine.advise(case["question"], ctx, terms=terms)
    if path == "summarize":
        return engine.summarize(ctx, days=36500, question=case["question"], terms=None)
    if path in ("scoped", "followup"):
        prior = engine.answer(
            case["prior_question"], ctx, terms=list(case.get("prior_terms") or ()) or None
        )
        hits, _dropped = store.resolve_refs(prior.evidence_refs, ctx)
        if path == "followup":
            intent = Intent("search", terms=list(terms or []), question=case["question"])
            hits = engine._widen_followup(case["question"], ctx, intent, hits)
        return engine.answer(case["question"], ctx, terms=terms, evidence_hits=hits)
    return engine.answer(case["question"], ctx, terms=terms)


def _evidence_lines(capture: _Capture) -> list[str]:
    if not capture.calls:
        return []
    content = capture.calls[-1][-1].content
    if isinstance(content, list):
        content = next((b.get("text", "") for b in content if b.get("type") == "text"), "")
    text = str(content)
    start, end = text.find("<원문>\n"), text.find("\n</원문>")
    if start < 0 or end < 0:
        return []
    # 요약 블록 머리(`### 채널 …`)는 근거 줄이 아니다.
    return [
        ln
        for ln in text[start + len("<원문>\n") : end].splitlines()
        if ln.strip() and not ln.startswith("### ")
    ]


def _speaker(line: str) -> str:
    """근거 줄의 발화자 칸. 답변 근거는 `[시각] (채널) 발화자: 본문`, 요약 근거는
    `[시각] 발화자: 본문` 이다."""
    if ") " in line.split(": ", 1)[0]:
        _, _, rest = line.partition(") ")
    else:
        _, _, rest = line.partition("] ")
    speaker, _, _ = rest.partition(": ")
    return speaker


def run_case(
    suite: dict, case: dict, *, config: str = "tybot", root: Path | None = None
) -> CaseResult:
    """사례 하나를 돌려 숫자만 돌려준다."""
    with contextlib.ExitStack() as stack:
        if root is None:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(_no_database())
        store, ctx = build_archive(root, suite, case)
        engine, capture = _engine(store, config)
        if case.get("index") == "chat_only" and config == "tybot":
            # 색인 경로를 쓰게 전수 탐색을 끈다(운영 대규모 범위와 같은 길).
            engine._exhaustive_max_lines = 0
        stack.enter_context(_simulated_index(store, ctx, case.get("index", "")))
        stack.enter_context(_vision(store, ctx, case))
        lane_stats: dict[str, Any] = {}
        trail: list[dict] = []
        try:
            from . import evidence_lanes  # lane 도입 뒤에만 있다

            evidence_lanes.begin_lane_trail()
        except ImportError:
            evidence_lanes = None
        started = time.perf_counter()
        answer = _call(engine, case, ctx, store, config)
        elapsed = round((time.perf_counter() - started) * 1000)
        if evidence_lanes is not None:
            trail = evidence_lanes.lane_trail()
            lane_stats = trail[-1] if trail else {}
    names = {spec["name"] for spec in case.get("attachments") or ()}
    lines = _evidence_lines(capture)
    stale = list(case.get("stale") or ())
    forbidden = list(case.get("forbidden") or ())
    seen = [*lines, str(getattr(answer, "text", "") or "")]
    expected_unresolved = case.get("expect_unresolved")
    got_unresolved = dict(lane_stats.get("namedUnresolvedByCode") or {})
    kinds = ["attachment" if _speaker(ln) in names else "chat" for ln in lines]
    gold = list(case.get("gold") or ())
    gold_chat = list(case.get("gold_chat") or ())
    attachment_text = [ln for ln, kind in zip(lines, kinds, strict=True) if kind == "attachment"]
    chat_text = [ln for ln, kind in zip(lines, kinds, strict=True) if kind == "chat"]
    return CaseResult(
        case_id=case["id"],
        config=config,
        input_lines=len(lines),
        attachment_lines=kinds.count("attachment"),
        chat_lines=kinds.count("chat"),
        gold_total=len(gold),
        gold_found=sum(1 for g in gold if any(g in ln for ln in attachment_text)),
        gold_chat_total=len(gold_chat),
        gold_chat_found=sum(1 for g in gold_chat if any(g in ln for ln in chat_text)),
        first_kind=kinds[0] if kinds else "none",
        elapsed_ms=elapsed,
        lane_stats=lane_stats,
        stale_total=len(stale),
        stale_found=sum(1 for s in stale if any(s in ln for ln in seen)),
        forbidden_total=len(forbidden),
        forbidden_found=sum(1 for s in forbidden if any(s in ln for ln in seen)),
        unresolved_checked=int(expected_unresolved is not None),
        unresolved_correct=int(
            expected_unresolved is not None
            and got_unresolved == dict(Counter(code for _, code in expected_unresolved))
        ),
        path=case.get("path", "answer"),
        # 질문 하나에서 검색이 여러 번 돌 수 있다(후속 질문: 이전 답 + 재검색) — 합친다.
        search_attachment_ms=sum(int(t.get("searchAttachmentMs", 0) or 0) for t in trail),
        attachment_fallback_scanned=sum(
            int(t.get("attachmentFallbackScanned", 0) or 0) for t in trail
        ),
    )


def run_suite(path: Path | str | None = None, *, configs=CONFIGS) -> list[CaseResult]:
    suite = load_cases(path)
    return [run_case(suite, case, config=config) for config in configs for case in suite["cases"]]


def summarize(results: list[CaseResult]) -> dict[str, Any]:
    """사례 묶음의 합계 — 후보 수·첨부 선택률·첫 근거·시간."""
    if not results:
        return {"cases": 0}
    gold_total = sum(r.gold_total for r in results)
    by_path: dict[str, list[CaseResult]] = {}
    for r in results:
        by_path.setdefault(r.path, []).append(r)
    return {
        "byPath": {
            path: {
                "cases": len(rows),
                "casesAllGold": sum(1 for r in rows if r.attachment_selected),
                "forbiddenFound": sum(r.forbidden_found for r in rows),
                "searchAttachmentMs": sum(r.search_attachment_ms for r in rows),
                "attachmentFallbackScanned": sum(r.attachment_fallback_scanned for r in rows),
                "meanMs": round(sum(r.elapsed_ms for r in rows) / len(rows), 1),
            }
            for path, rows in sorted(by_path.items())
        },
        "forbiddenFound": sum(r.forbidden_found for r in results),
        "searchAttachmentMs": sum(r.search_attachment_ms for r in results),
        "attachmentFallbackScanned": sum(r.attachment_fallback_scanned for r in results),
        "cases": len(results),
        "meanInputLines": round(sum(r.input_lines for r in results) / len(results), 1),
        "meanAttachmentLines": round(sum(r.attachment_lines for r in results) / len(results), 1),
        "meanChatLines": round(sum(r.chat_lines for r in results) / len(results), 1),
        "attachmentGoldRate": round(sum(r.gold_found for r in results) / gold_total, 3)
        if gold_total
        else 0.0,
        "casesAllGold": sum(1 for r in results if r.attachment_selected),
        "attachmentFirst": sum(1 for r in results if r.first_kind == "attachment"),
        "totalMs": sum(r.elapsed_ms for r in results),
        "meanMs": round(sum(r.elapsed_ms for r in results) / len(results), 1),
        # B-111 2단계. 해당 칸을 쓴 사례만 센다 — 없으면 None(0% 가 아니다).
        "latestRevisionRate": _rate(
            sum(1 for r in results if r.stale_total and not r.stale_found and r.attachment_selected),
            sum(1 for r in results if r.stale_total),
        ),
        "unresolvedReasonAccuracy": _rate(
            sum(r.unresolved_correct for r in results),
            sum(r.unresolved_checked for r in results),
        ),
        "forbiddenLeaks": sum(r.forbidden_found for r in results),
    }


def _rate(hit: int, total: int) -> float | None:
    return round(hit / total, 3) if total else None


def as_rows(results: list[CaseResult]) -> list[dict[str, Any]]:
    return [{k: v for k, v in asdict(r).items() if k != "lane_stats"} for r in results]

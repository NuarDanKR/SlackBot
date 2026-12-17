"""VIPBot 대량 요약 입력 초과(2026-12-17 14:18) 회귀 — 호출 전 예산, top 10 후보 선별, 재계획.

운영 사례: 「최근 1주일 자료에서 토목본부장 관점의 핵심 사안 top 10을 표로 정리」 →
`prompt is too long: 1127030 tokens > 1000000 maximum` 400, 원문·요청 ID 가 답변에 노출.

가짜 provider 는 실제 provider 처럼 **한도를 넘는 입력을 400 으로 거절**한다(요청 ID 포함 문구).
고치기 전 코드는 이 400 을 그대로 올려 시험이 실패한다.
"""

from __future__ import annotations

import datetime as dt
import re
import time

import pytest

from tybot import evidence_lanes
from tybot.access import RequestContext
from tybot.answer import AnswerEngine
from tybot.archive.store import ArchiveStore, SearchHit
from tybot.evidence_refs import ref_from_hit
from tybot.gateway.base import LLMResponse, ModelSpec, Sensitivity
from tybot.gateway.cost import CostGuard
from tybot.gateway.router import Router

TODAY = dt.date.today()
MODEL = "claude-test-1m"
#: 시험용 문맥 창. 운영(1M)을 줄인 모형이다 — 비율과 규칙은 같다.
WINDOW = 120_000
REQUEST_ID = "req_011CTESTREQUESTID9"


class TooLong(Exception):
    """Anthropic SDK 의 400 모양(상태 코드 + 요청 ID 가 든 문구)."""

    status_code = 400

    def __init__(self, tokens: int, limit: int):
        super().__init__(
            f"Error code: 400 - {{'type': 'error', 'error': {{'type': 'invalid_request_error', "
            f"'message': 'prompt is too long: {tokens} tokens > {limit} maximum'}}, "
            f"'request_id': '{REQUEST_ID}'}}"
        )


class StrictProvider:
    """한도를 넘으면 400. 실제 토큰은 `글자 수`로 흉내 낸다(한국어 ≈ 글자당 1토큰)."""

    name = "anthropic"

    def __init__(self, *, reject_first: int = 0, text: str | None = None):
        self.calls: list[list] = []
        self.counted = 0
        self.reject_first = reject_first
        self.text = text

    @staticmethod
    def tokens(messages) -> int:
        return sum(len(m.content) for m in messages) + 50

    def count_tokens(self, spec, messages, **_kw) -> int:
        self.counted += 1
        return self.tokens(messages)

    def complete(self, spec, messages, *, max_tokens=1024, temperature=0.0, **_kw):
        self.calls.append(list(messages))
        tokens = self.tokens(messages)
        if len(self.calls) <= self.reject_first or tokens + max_tokens > spec.max_input_tokens:
            raise TooLong(tokens, spec.max_input_tokens)
        content = messages[-1].content
        if self.text is not None:
            return LLMResponse(self.text, spec.model, self.name, tokens, 100, 0.01)
        ids = sorted(set(re.findall(r"\[(?:SOURCE|C)_(\d+)\]", content)), key=int)
        marker = "C" if "[C_" in content else "SOURCE"
        rows = "\n".join(
            f"| {n} | 사안 {n} | 내용 | 조직 | 날짜 | [[{marker}_{n}]] |" for n in ids[:10]
        )
        return LLMResponse(
            "| 순위 | 사안 | 핵심 내용 | 조직 | 날짜 | 근거 |\n|---|---|---|---|---|---|\n" + rows,
            spec.model,
            self.name,
            tokens,
            100,
            0.01,
        )


def _router(provider, *, window: int = WINDOW) -> Router:
    return Router(
        providers={"anthropic": provider},
        registry={
            MODEL: ModelSpec(
                MODEL,
                "anthropic",
                4.0,
                20.0,
                Sensitivity.CONFIDENTIAL,
                supports_sampling=False,
                max_input_tokens=window,
            )
        },
        cost_guard=CostGuard(1000.0),
        default_model=MODEL,
    )


def _doc(ws: str, channel: str, cid: str, lines) -> str:
    body = "\n".join(f"> [{ts}] {who}: {what}" for ts, who, what in lines)
    return (
        "---\n"
        f"workspace: {ws}\n"
        f'channel: "{channel}"\n'
        f"channel_id: {cid}\n"
        "visibility: private\n"
        f"acl: [{channel}]\n"
        f"doc_count: {len(lines)}\n"
        "last_ingested: 2026-12-17T09:00+09:00\n"
        "---\n\n"
        "## 원문 (자동 취합, 편집 금지)\n" + body + "\n"
    )


TEAMS = ("토목", "건축", "자금", "회계", "기획", "법무", "안전", "공무", "견적", "설계")


def _archive(tmp_path, *, workspaces=3, channels=12, lines=60, long_every=4):
    """여러 워크스페이스 × 채널. 4줄마다 3KB 짜리 표 줄(긴 첨부 전사 모양)이 섞인다."""
    allowed = set()
    for w in range(workspaces):
        ws = f"ws{w}"
        base = tmp_path / "channels" / ws
        base.mkdir(parents=True)
        for c in range(channels):
            team = TEAMS[c % len(TEAMS)]
            name = f"#팀_{team}{w}{c}(ABB{300 + c})_주간보고"
            cid = f"C{w}{c:03d}"
            rows = []
            for i in range(lines):
                day = TODAY - dt.timedelta(days=i % 6)
                text = f"{team}{w}-{c} 공정 현황 {i}번 보고 기성 {i}억 협의 지연 여부 확인"
                if i % long_every == 0:
                    text += " | 표 " + " | ".join(f"항목{k} {k * 3}백만원" for k in range(180))
                rows.append((f"{day} {9 + i % 9:02d}:{i % 60:02d}", f"담당{c}", text))
            (base / f"{cid}.md").write_text(_doc(ws, name, cid, rows), encoding="utf-8")
            allowed.add((ws, cid))
    return allowed


def _vip_ctx(allowed) -> RequestContext:
    return RequestContext(workspace="vip", evidence_sources=frozenset(allowed))


def _engine(tmp_path, provider, *, digest_reader=None, window: int = WINDOW, **kw):
    return AnswerEngine(
        ArchiveStore(tmp_path),
        _router(provider, window=window),
        summary_engine="internal",
        summary_model=MODEL,
        max_lines_per_channel=60,
        digest_reader=digest_reader or (lambda pairs, start: None),
        **kw,
    )


VIP_QUESTION = "최근 1주일 자료에서 토목본부장 관점의 핵심 사안 top 10을 표로 정리"


# ---------------------------------------------------------------------------
# 1. 게이트웨이 관문(모든 complete 호출 공통)
# ---------------------------------------------------------------------------


def _msgs(text: str):
    from tybot.gateway.base import Message

    return [Message("system", "지시"), Message("user", text)]


def test_gateway_blocks_oversized_input_before_the_provider_call():
    from tybot.gateway.base import InputBudgetExceeded

    provider = StrictProvider()
    router = _router(provider, window=10_000)
    with pytest.raises(InputBudgetExceeded) as err:
        router.complete(_msgs("가" * 12_000), max_tokens=1000)
    assert provider.calls == [], "넘는 입력은 provider 에 보내지 않는다"
    assert provider.counted == 1, "바이트 상한이 넘으면 provider 계산으로 확인한다"
    assert err.value.method == "count_tokens"


def test_gateway_trusts_count_tokens_when_the_byte_bound_is_loose():
    provider = StrictProvider()
    router = _router(provider, window=10_000)
    resp = router.complete(_msgs("가" * 5_000), max_tokens=1000)  # 15KB 상한, 실제 ~5K
    assert resp.input_estimate_method == "count_tokens"
    assert resp.input_estimate_tokens <= resp.input_limit_tokens
    assert len(provider.calls) == 1


def test_gateway_small_input_needs_no_count_call():
    provider = StrictProvider()
    resp = _router(provider).complete(_msgs("짧은 질문"), max_tokens=1000)
    assert provider.counted == 0
    assert resp.input_estimate_method == "utf8_bound"


def test_gateway_output_reserve_is_part_of_the_window():
    from tybot.gateway.base import InputBudgetExceeded

    provider = StrictProvider()
    router = _router(provider, window=10_000)
    router.complete(_msgs("a" * 6_000), max_tokens=1_000)
    with pytest.raises(InputBudgetExceeded):
        router.complete(_msgs("a" * 6_000), max_tokens=5_000)


def test_gateway_without_a_counter_fails_closed():
    from tybot.gateway.base import InputBudgetExceeded

    class NoCounter(StrictProvider):
        count_tokens = None

    provider = NoCounter()
    with pytest.raises(InputBudgetExceeded) as err:
        _router(provider, window=10_000).complete(_msgs("가" * 5_000), max_tokens=1000)
    assert err.value.method == "utf8_bound"
    assert provider.calls == []


def test_provider_too_long_400_becomes_a_fixed_code_without_request_id():
    from tybot.failures import failure_message
    from tybot.gateway.base import InputBudgetExceeded

    provider = StrictProvider(reject_first=1)
    with pytest.raises(InputBudgetExceeded) as err:
        _router(provider).complete(_msgs("질문"), max_tokens=100)
    shown = failure_message(err.value)
    assert "input-too-large" in shown
    assert "prompt is too long" not in shown and REQUEST_ID not in shown
    # 관문 밖에서 올라온 원 예외도 사용자에게는 코드만 간다.
    raw = failure_message(TooLong(1127030, 1000000))
    assert "prompt is too long" not in raw and REQUEST_ID not in raw and "1127030" not in raw


# ---------------------------------------------------------------------------
# 2. 공통 기간 요약 — 근거 예산(모든 채널 대표) · 재계획
# ---------------------------------------------------------------------------


def _assert_within_window(provider, router_window=WINDOW, reserve=16_000):
    """**최종 모델 입력 캡처**: 보낸 모든 호출의 입력이 한도 − 출력 예약 안이다."""
    assert provider.calls, "모델 호출이 있어야 한다"
    for messages in provider.calls:
        bound = sum(len(m.content.encode("utf-8")) for m in messages)
        assert bound + reserve <= router_window, (bound, router_window)


def test_large_period_summary_stays_within_the_model_limit_and_keeps_every_channel(tmp_path):
    allowed = _archive(tmp_path)
    provider = StrictProvider()
    engine = _engine(tmp_path, provider)

    ans = engine.summarize(_vip_ctx(allowed), days=7, question="최근 1주일 진행 상황 정리해줘")

    assert ans.reason == "answered", ans.text
    _assert_within_window(provider)
    prompt = provider.calls[-1][1].content
    for ws, cid in allowed:
        team_tag = f"{ws[-1]}{int(cid[-3:])}("
        assert team_tag in prompt, f"{ws}/{cid} 채널이 근거에서 통째로 빠졌다(앞에서부터 자름)"
    assert "입력 한도로 이번 답변에서 뺀 원문" in ans.text


def test_general_summary_replans_smaller_when_the_provider_rejects(tmp_path):
    allowed = _archive(tmp_path, workspaces=1, channels=6, lines=20)
    provider = StrictProvider(reject_first=1)
    engine = _engine(tmp_path, provider)

    ans = engine.summarize(_vip_ctx(allowed), days=7, question="최근 진행 상황 정리")

    assert ans.reason == "answered"
    assert len(provider.calls) == 2
    first, second = (sum(len(m.content) for m in call) for call in provider.calls)
    assert second < first, "재시도는 이전보다 작은 입력이어야 한다"


def test_general_summary_gives_up_with_a_fixed_code_not_the_raw_400(tmp_path):
    allowed = _archive(tmp_path, workspaces=1, channels=4, lines=10)
    provider = StrictProvider(reject_first=99)
    engine = _engine(tmp_path, provider)

    ans = engine.summarize(_vip_ctx(allowed), days=7, question="최근 진행 상황 정리")

    assert ans.reason == "error"
    assert "input-too-large" in ans.text
    assert "prompt is too long" not in ans.text and REQUEST_ID not in ans.text
    sizes = [sum(len(m.content) for m in call) for call in provider.calls]
    assert sizes == sorted(sizes, reverse=True) and len(set(sizes)) == len(sizes)
    assert len(provider.calls) <= 3


# ---------------------------------------------------------------------------
# 3. top 10 — digest 후보 선별 · 대표성 · 중복 · ACL · 삭제 · 비용
# ---------------------------------------------------------------------------


class Digest:
    """채널별 일일·주간 digest 항목을 원문 줄 좌표로 만든다(DB 대신)."""

    def __init__(self, store, ctx_all):
        self.store = store
        self.ctx_all = ctx_all
        self.calls = 0

    def items_for(self, docs, *, dominant: str, hidden: str, edited: str):
        from tybot.ranked_summary import DigestItem

        items = []
        for doc in docs:
            refs = [
                ref_from_hit(SearchHit(doc=doc, line=line, score=1), self.store.root)
                for line in doc.raw_lines
            ]
            key = (doc.workspace, doc.channel_id)
            count = 40 if doc.channel_id == dominant else 2
            for i in range(count):
                ref = refs[i % len(refs)]
                text = f"DIGEST요약문장-{doc.channel_id}-{i} 공정 지연 리스크 {i}억"
                if doc.channel_id == dominant:
                    text = f"DIGEST요약문장 독식 채널 지연 리스크 클레임 손실 {i}억 {i}건"
                items.append(DigestItem(key[0], key[1], str(TODAY), "risks", text, (ref,)))
            if doc.channel_id == edited:
                from dataclasses import replace

                stale = replace(refs[0], content_hash="0" * 64)
                items.append(
                    DigestItem(
                        key[0],
                        key[1],
                        str(TODAY),
                        "important",
                        "DIGEST수정된원문 최우선 리스크 손실 클레임 999억",
                        (stale,),
                    )
                )
        # 같은 사안이 일일 3회 + 주간 1회 반복(같은 좌표) — 한 행이어야 한다.
        first = docs[0]
        ref = ref_from_hit(SearchHit(doc=first, line=first.raw_lines[0], score=1), self.store.root)
        for day in range(3):
            items.append(
                DigestItem(
                    first.workspace,
                    first.channel_id,
                    str(TODAY - dt.timedelta(days=day)),
                    "issues",
                    "DIGEST반복사안 공정 지연 협의 리스크",
                    (ref,),
                )
            )
        items.append(
            DigestItem(
                first.workspace,
                first.channel_id,
                str(TODAY),
                "issues",
                "DIGEST반복사안 공정 지연 협의 리스크",
                (ref,),
                weekly=True,
            )
        )
        # 지금 못 보는 채널의 항목 — 읽는 쪽이 걸러야 한다.
        items.append(
            DigestItem(
                "ws0", hidden, str(TODAY), "risks", "DIGEST숨은채널 비밀 리스크 손실 1000억", (ref,)
            )
        )
        return items


def _top10_setup(tmp_path, *, workspaces=3, channels=10):
    allowed = _archive(tmp_path, workspaces=workspaces, channels=channels, lines=40)
    hidden = "C0001"
    visible = {pair for pair in allowed if pair[1] != hidden}
    store = ArchiveStore(tmp_path)
    all_docs = store.visible_docs(_vip_ctx(allowed))
    docs = [d for d in all_docs if (d.workspace, d.channel_id) in visible]
    digest = Digest(store, _vip_ctx(allowed))
    items = digest.items_for(docs, dominant="C1002", hidden=hidden, edited="C2003")
    seen_pairs = []

    def reader(pairs, start):
        seen_pairs.append(set(pairs))
        return items

    first_line = docs[0].raw_lines[0].text[:30]
    return visible, hidden, reader, seen_pairs, first_line


def _candidate_blocks(prompt: str) -> list[str]:
    return re.findall(r"### \[C_\d+\] [^\n]*\n(?:(?!### ).*\n?)*", prompt)


def test_vip_top10_case_stays_within_budget_and_uses_digest_candidates(tmp_path):
    visible, hidden, reader, seen_pairs, first_line = _top10_setup(tmp_path)
    provider = StrictProvider()
    engine = _engine(tmp_path, provider, digest_reader=reader)
    lane_before = evidence_lanes.begin_lane_trail()  # noqa: F841 - 메모장 열기
    started = time.perf_counter()

    ans = engine.summarize(_vip_ctx(visible), days=7, question=VIP_QUESTION)

    elapsed = time.perf_counter() - started
    assert ans.reason == "answered", ans.text
    # 비용·지연 상한: 모델 호출 한 번, 입력은 순위 요약 근거 상한 안.
    assert len(provider.calls) == 1
    _assert_within_window(provider)
    prompt = provider.calls[0][1].content
    assert len(prompt.encode("utf-8")) <= 80_000 + 4_000
    assert elapsed < 10
    # digest 문장은 모델 입력에 싣지 않는다 — 원문 줄만.
    assert "DIGEST" not in prompt
    blocks = _candidate_blocks(prompt)
    assert 10 <= len(blocks) <= 15
    # 대표성: 한 채널이 후보를 독식하지 않는다(채널당 2자리).
    per_channel = {}
    for block in blocks:
        head = block.split("\n", 1)[0]
        per_channel[head.split(" · ")[0].split("] ", 1)[1]] = (
            per_channel.get(head.split(" · ")[0].split("] ", 1)[1], 0) + 1
        )
    assert max(per_channel.values()) <= 2, per_channel
    assert len(per_channel) >= 6
    # 지금 못 보는 채널은 digest 를 읽을 때부터 묻지 않고, 후보에도 없다.
    assert all(("ws0", hidden) not in pairs for pairs in seen_pairs)
    assert "건축0-1 공정" not in prompt
    # 수정·삭제된 원문을 가리킨 digest 항목은 재확인에서 빠진다(999억 은 원문에 없다).
    assert "999억" not in prompt
    # 같은 사안(일일 3 + 주간 1) 은 한 후보.
    assert sum(1 for b in blocks if first_line in b) <= 1
    # 확인 범위와 출처(원문 좌표).
    assert "*확인 범위*" in ans.text and "볼 수 있는 채널" in ans.text
    assert ans.citations
    assert ans.evidence_refs
    trail = evidence_lanes.lane_trail()
    ranked = [t for t in trail if "rankedSummary" in t]
    assert ranked and ranked[0]["rankedSummary"]["llmCalls"] == 1
    assert ranked[0]["rankedSummary"]["droppedUnverified"] >= 1
    assert ranked[0]["inputBudget"]["inputTokens"] <= ranked[0]["inputBudget"]["inputLimit"]


def test_top10_without_digest_db_falls_back_to_bounded_raw_lines(tmp_path):
    allowed = _archive(tmp_path, workspaces=2, channels=8, lines=40)
    provider = StrictProvider()
    engine = _engine(tmp_path, provider, digest_reader=lambda pairs, start: None)

    ans = engine.summarize(_vip_ctx(allowed), days=7, question=VIP_QUESTION)

    assert ans.reason == "answered"
    assert len(provider.calls) == 1
    _assert_within_window(provider)
    assert "원문 보완만으로" in ans.text
    blocks = _candidate_blocks(provider.calls[0][1].content)
    heads = [b.split("\n", 1)[0].split(" · ")[0] for b in blocks]
    assert max(heads.count(h) for h in heads) <= 2


def test_top10_replan_sends_a_strictly_smaller_input(tmp_path):
    visible, _hidden, reader, _, _ = _top10_setup(tmp_path, workspaces=2, channels=6)
    provider = StrictProvider(reject_first=1)
    engine = _engine(tmp_path, provider, digest_reader=reader)

    ans = engine.summarize(_vip_ctx(visible), days=7, question=VIP_QUESTION)

    assert ans.reason == "answered"
    assert len(provider.calls) == 2
    first, second = (sum(len(m.content) for m in call) for call in provider.calls)
    assert second < first


def test_top10_input_too_large_again_answers_with_scope_and_fixed_code(tmp_path):
    visible, _hidden, reader, _, _ = _top10_setup(tmp_path, workspaces=2, channels=6)
    provider = StrictProvider(reject_first=99)
    engine = _engine(tmp_path, provider, digest_reader=reader)

    ans = engine.summarize(_vip_ctx(visible), days=7, question=VIP_QUESTION)

    assert ans.reason == "error"
    assert "input-too-large" in ans.text and "*확인 범위*" in ans.text
    assert "prompt is too long" not in ans.text and REQUEST_ID not in ans.text
    assert len(provider.calls) == 2
    first, second = (sum(len(m.content) for m in call) for call in provider.calls)
    assert second < first


@pytest.mark.parametrize("bot", ["tybot", "vipbot"])
def test_top10_path_is_shared_by_tybot_and_vipbot(tmp_path, bot):
    allowed = _archive(tmp_path, workspaces=1, channels=8, lines=20)
    provider = StrictProvider()
    engine = _engine(tmp_path, provider)
    ctx = _vip_ctx(allowed) if bot == "vipbot" else RequestContext(workspace="ws0", role="exec")

    ans = engine.summarize(ctx, days=7, question="최근 1주일 핵심 사안 10건을 정리해줘")

    assert ans.reason == "answered"
    assert "### [C_1]" in provider.calls[0][1].content
    assert "*확인 범위*" in ans.text


def test_ranked_parse_and_view():
    from tybot.ranked_summary import parse, view_for

    assert parse(VIP_QUESTION).top_n == 10
    assert parse("핵심 사안 5가지 알려줘").top_n == 5
    assert parse("10대 이슈 정리").top_n == 10
    assert parse("최근 진행 상황 정리") is None
    assert parse("top 100 보여줘") is None
    view = view_for(VIP_QUESTION)
    assert view.org_code == "ABB300" and view.sections[0] == "achievements"

"""B-106 — 요약은 봇 profile 의 `summary_engine` 이 고른 한 경로로만 간다.

`internal` 이면 Hermes(전문 봇)를 **한 번도 부르지 않고** 공통 엔진이 쓴다.
B-106 P0-1(2026-12-10)부터 TYBot·VIPBot 기본 profile 이 `internal` 이다 — Hermes 요약
런타임 폐지. `specialist` 는 DB 에 명시적으로 남은 옛 판뿐이고 `legacy_specialist_rollout`
으로 드러난다(`tests/test_hermes_summary_retired.py`).
"""

from __future__ import annotations

import datetime as dt
import inspect

import pytest

from tybot.access import RequestContext
from tybot.answer import SUMMARY_PROMPT, AnswerEngine
from tybot.archive.store import ArchiveStore
from tybot.gateway.base import LLMResponse, ModelSpec, Sensitivity
from tybot.gateway.cost import CostGuard
from tybot.gateway.router import Router

TODAY = dt.date.today()


def _doc(channel: str, line: str) -> str:
    return (
        "---\n"
        "workspace: pilot\n"
        f'channel: "{channel}"\n'
        "visibility: private\n"
        f"acl: [{channel}]\n"
        "doc_count: 1\n"
        "last_ingested: 2026-12-08T17:00+09:00\n"
        "---\n\n"
        "## 요약 (사람이 관리, 봇은 수정 금지)\n-\n\n"
        "## 원문 (자동 취합, 편집 금지)\n"
        f"> [{TODAY} 09:15] 홍길동: {line}\n"
    )


class FakeProvider:
    name = "anthropic"

    def __init__(self):
        self.models: list[str] = []

    def complete(self, spec, messages, *, max_tokens=1024, temperature=0.0):
        self.models.append(spec.model)
        return LLMResponse("정리 결과 [[SOURCE_1]]", spec.model, self.name, 500, 100, 0.005)


class Hermes:
    """전문 봇 훅 자리. 불리면 센다 — internal 에서는 0이어야 한다."""

    def __init__(self):
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        return None


def _engine(tmp_path, **kw):
    base = tmp_path / "channels" / "pilot"
    base.mkdir(parents=True)
    (base / "자금.md").write_text(
        _doc("#팀_자금(ABB540)_주간보고", "김해외동 기성금 3억 2천만원 청구 완료"),
        encoding="utf-8",
    )
    fake = FakeProvider()
    registry = {
        name: ModelSpec(name, "anthropic", 2.0, 10.0, Sensitivity.CONFIDENTIAL)
        for name in ("claude-sonnet-5", "claude-sonnet-5-5")
    }
    router = Router(
        providers={"anthropic": fake},
        registry=registry,
        cost_guard=CostGuard(10.0),
        default_model="claude-sonnet-5",
    )
    hermes = Hermes()
    engine = AnswerEngine(ArchiveStore(tmp_path), router, specialist=hermes, **kw)
    return engine, fake, hermes


def _exec() -> RequestContext:
    return RequestContext(workspace="pilot", role="exec")


def test_internal_summary_never_calls_the_specialist(tmp_path):
    engine, fake, hermes = _engine(
        tmp_path, summary_engine="internal", summary_model="claude-sonnet-5-5"
    )

    answer = engine.summarize(_exec(), days=7)

    assert hermes.calls == 0, "internal 인데 Hermes 를 불렀다"
    assert answer.reason == "answered"
    assert fake.models == ["claude-sonnet-5-5"], "요약 모델은 profile 의 summary_model"
    assert "출처:" in answer.to_slack()


def test_internal_summary_lists_only_sources_used_in_answer(tmp_path):
    engine, fake, _ = _engine(tmp_path, summary_engine="internal")
    base = tmp_path / "channels" / "pilot"
    (base / "second.md").write_text(
        _doc("#다른팀_회의", "다른 보고서의 별도 내용"), encoding="utf-8"
    )
    prompts = []

    def cited_reply(spec, messages, *, max_tokens=1024, temperature=0.0):
        prompts.append(messages[-1].content)
        return LLMResponse(
            "김해외동 기성금 3억 2천만원 회수 완료 [[SOURCE_1]]",
            spec.model, fake.name, 500, 100, 0.005,
        )

    fake.complete = cited_reply
    answer = engine.summarize(_exec(), days=7)

    assert answer.reason == "answered"
    assert "[[SOURCE_" not in answer.to_slack()
    assert len(answer.citations) == 1
    assert "second.md" in answer.citations[0]
    assert "주간보고" not in answer.to_slack()
    assert "[SOURCE_1]" in prompts[0] and "[SOURCE_2]" in prompts[0]


def test_summary_without_source_markers_keeps_the_answer_but_omits_sources(tmp_path):
    engine, fake, _ = _engine(tmp_path, summary_engine="internal")
    fake.complete = lambda spec, messages, **kw: LLMResponse(
        "확인된 진행 상황입니다.", spec.model, fake.name, 500, 100, 0.005
    )

    answer = engine.summarize(_exec(), days=7)

    assert answer.reason == "answered"
    assert answer.text == "확인된 진행 상황입니다."
    assert answer.citations == []


def test_vip_summary_has_room_for_ten_items_and_follows_requested_order(tmp_path):
    engine, fake, _ = _engine(
        tmp_path, summary_engine="internal", max_output_tokens=1800,
    )
    calls = []

    def reply(spec, messages, *, max_tokens=1024, temperature=0.0):
        calls.append((messages, max_tokens))
        return LLMResponse(
            "확인된 핵심 사안 [[SOURCE_1]]", spec.model, fake.name, 500, 100, 0.005
        )

    fake.complete = reply
    answer = engine.summarize(
        _exec(), days=7, question="경영 핵심 사안 10건을 중요도순으로 정리해줘"
    )

    assert answer.reason == "answered"
    assert calls[0][1] >= 16000
    assert "채널별 정리를 요청한 경우에만" in calls[0][0][0].content
    assert "금액·기한" in calls[0][0][0].content


def test_nonempty_truncated_summary_retries_for_a_complete_answer(tmp_path):
    engine, fake, _ = _engine(tmp_path, summary_engine="internal")
    calls = []

    def reply(spec, messages, *, max_tokens=1024, temperature=0.0):
        calls.append(messages[-1].content)
        if len(calls) == 1:
            return LLMResponse(
                "1. 진행 중인", spec.model, fake.name, 500, max_tokens, 0.005,
                stop_reason="max_tokens",
            )
        return LLMResponse(
            "1. 진행 중인 현장은 3건입니다. [[SOURCE_1]]",
            spec.model, fake.name, 500, 100, 0.005,
        )

    fake.complete = reply
    answer = engine.summarize(_exec(), days=7, question="핵심 현장 10건 정리해줘")

    assert answer.reason == "answered"
    assert answer.text == "1. 진행 중인 현장은 3건입니다."
    assert len(calls) == 2
    assert answer.cost_usd == pytest.approx(0.01)


def test_empty_model_output_is_not_reported_as_an_answer_or_canvas(tmp_path):
    engine, fake, _ = _engine(tmp_path, summary_engine="internal")
    calls = []

    def empty_response(spec, messages, *, max_tokens=1024, temperature=0.0):
        calls.append(messages)
        return LLMResponse("", spec.model, fake.name, 500, max_tokens, 0.005,
                           stop_reason="max_tokens")

    fake.complete = empty_response

    answer = engine.summarize(_exec(), days=7, question="핵심 사안 10건을 정리해줘")

    assert answer.reason == "error"
    assert "본문을 생성하지 못했습니다" in answer.text
    assert not answer.citations
    assert len(calls) == 2


def test_empty_summary_output_retries_once_with_the_same_sources(tmp_path):
    engine, fake, _ = _engine(tmp_path, summary_engine="internal")
    prompts = []

    def reply_after_empty(spec, messages, *, max_tokens=1024, temperature=0.0):
        prompts.append(messages[-1].content)
        text = "" if len(prompts) == 1 else "근거에 있는 기성금 3억 2천만원 [[SOURCE_1]]"
        return LLMResponse(text, spec.model, fake.name, 500, 100, 0.005)

    fake.complete = reply_after_empty

    answer = engine.summarize(_exec(), days=7, question="핵심 사안을 정리해줘")

    assert answer.reason == "answered"
    assert "기성금 3억 2천만원" in answer.text
    assert answer.cost_usd == pytest.approx(0.01)
    assert len(prompts) == 2
    assert "기성금 3억 2천만원" in prompts[0]
    assert prompts[1].startswith(prompts[0])


def test_internal_summary_does_not_wait_for_the_master_rollout_gate(tmp_path):
    """옛 관문(TYBOT_MASTER_V2_WORKSPACES)은 전문 봇 실패 뒤의 길이었다. internal 은 정해진 길이다."""
    engine, fake, _ = _engine(
        tmp_path, summary_engine="internal", allow_master_business_answers=False
    )

    assert engine.summarize(_exec(), days=7).reason == "answered"
    assert len(fake.models) == 1


def test_the_engine_still_honours_an_explicit_specialist_choice(tmp_path):
    """엔진 자체는 `specialist` 를 받으면 전문 봇을 먼저 부른다 — 옛 판으로 되돌릴 때의 길.

    운영 기본값은 엔진이 아니라 profile 이 정한다(아래 시험).
    """
    engine, _, hermes = _engine(tmp_path, summary_engine="specialist")

    engine.summarize(_exec(), days=7)

    assert hermes.calls == 1


@pytest.mark.parametrize("key", ["tybot", "vipbot"])
def test_both_running_bots_summarize_internally_by_default(key):
    """B-106 P0-1: DB 판이 없거나 판 0 인 서버도 Hermes 를 부르지 않는다."""
    from tybot import bot_profile_store
    from tybot.bot_profile import builtin

    assert builtin(key).summary_engine == "internal"
    loaded = bot_profile_store.resolve(key, read=lambda _key: (0, None))
    assert loaded.profile.summary_engine == "internal"
    assert loaded.warning == ""


def test_an_unknown_summary_engine_is_refused(tmp_path):
    with pytest.raises(ValueError):
        _engine(tmp_path, summary_engine="hermes-rpc")


def test_the_common_summary_prompt_carries_the_hermes_preservation_rules():
    """Hermes 를 끄면서 그 규칙까지 잃으면 표 소계가 대표값처럼 나간다."""
    for rule in ("합계(총계) 행의 값", "단위와 기준 시점", "문서를 우선하되", "스캔본 OCR"):
        assert rule in SUMMARY_PROMPT, rule


def test_both_bots_take_their_summary_path_from_their_profile():
    from tybot import vip_workspace
    from tybot.slack import pilot

    source = inspect.getsource(pilot.build_bots)
    assert "summary_engine=tybot_profile.summary_engine" in source
    assert "summary_engine=vip_bot_profile.summary_engine" in source
    assert "summary_engine=summary_engine" in inspect.getsource(vip_workspace.build_engine)


def test_an_internal_summary_makes_zero_hermes_rpc_calls_through_the_real_hook(
    tmp_path, monkeypatch
):
    """운영 훅(`pilot.specialist_hook`)을 그대로 끼워도 **RPC 는 0건**이다.

    가짜 훅만 세면, 운영 배선이 다른 길로 Hermes 를 부르는 것을 놓친다.
    전문 봇 호출의 유일한 출구인 `specialist_router.serve` 를 센다.
    """
    from tybot import specialist_router
    from tybot.slack import pilot

    served = []
    monkeypatch.setattr(
        specialist_router, "serve", lambda *a, **k: served.append(1) or None
    )
    from tybot.bot_profile import builtin

    tybot = builtin("tybot")
    engine, _fake, _ = _engine(
        tmp_path, summary_engine=tybot.summary_engine, summary_model=tybot.summary_model
    )
    engine._specialist = pilot.specialist_hook(
        engine._router, store=engine._store, specialist_model=pilot.TYBOT_SPECIALIST_MODEL
    )

    answer = engine.summarize(_exec(), days=7)

    assert served == [], "internal 인데 Hermes RPC 를 불렀다"
    assert answer.reason == "answered"
    assert _fake.models == [tybot.summary_model]


def test_the_vipbot_summary_makes_zero_hermes_rpc_calls_through_the_real_hook(
    tmp_path, monkeypatch
):
    """VIPBot 도 따로 센다 — 엔진을 만드는 길(`vip_workspace.build_engine`)이 다르다.

    운영과 같은 모양으로 만든다: 기본 profile 의 `summary_engine`·`summary_model`, 운영 훅
    `pilot.specialist_hook`(VIP 전문 봇 모델), VIP 프롬프트. 공유 출구 `specialist_router.serve`
    가 한 번이라도 불리면 Hermes RPC 가 나간 것이다.
    """
    from tybot import specialist_router, vip_workspace
    from tybot.bot_profile import builtin
    from tybot.slack import pilot
    from tybot.vip_profile import load_profile

    served = []
    monkeypatch.setattr(
        specialist_router, "serve", lambda *a, **k: served.append(1) or None
    )
    base = tmp_path / "channels" / "pilot"
    base.mkdir(parents=True)
    (base / "자금.md").write_text(
        _doc("#팀_자금(ABB540)_주간보고", "김해외동 기성금 3억 2천만원 청구 완료"),
        encoding="utf-8",
    )
    fake = FakeProvider()
    registry = {
        name: ModelSpec(name, "anthropic", 4.0, 20.0, Sensitivity.CONFIDENTIAL)
        for name in ("claude-opus-5-5", "claude-sonnet-5-5")
    }
    monkeypatch.setattr(
        vip_workspace.Router,
        "from_default_registry",
        lambda **kw: Router(
            providers={"anthropic": fake},
            registry=registry,
            cost_guard=CostGuard(10.0),
            default_model=kw["default_model"],
        ),
    )
    vip = builtin("vipbot")
    profile = load_profile({"VIPBOT_MODEL": "claude-opus-5-5", "VIPBOT_DAILY_LIMIT_USD": "5"})
    store = ArchiveStore(tmp_path)
    engine = vip_workspace.build_engine(
        store=store,
        profile=profile,
        summary_engine=vip.summary_engine,
        summary_model=vip.summary_model,
        specialist_factory=lambda vip_router: pilot.specialist_hook(
            vip_router, store=store, specialist_model=pilot.VIP_SPECIALIST_MODEL
        ),
    )

    answer = engine.summarize(_exec(), days=7)

    assert vip.summary_engine == "internal"
    assert served == [], "VIPBot internal 인데 Hermes RPC 를 불렀다"
    assert answer.reason == "answered"
    assert fake.models == [vip.summary_model], "VIPBot 요약 모델은 profile 의 summary_model"


@pytest.mark.parametrize("bot_key", ["tybot", "vipbot"])
@pytest.mark.parametrize("request_kind", ["answer", "advise"])
def test_shared_bots_answer_internal_questions_without_hermes(
    tmp_path, monkeypatch, bot_key, request_kind
):
    from tybot import specialist_router
    from tybot.bot_profile import builtin
    from tybot.slack import pilot

    profile = builtin(bot_key)
    engine, fake, _ = _engine(
        tmp_path,
        summary_engine=profile.summary_engine,
        summary_model=profile.summary_model,
        allow_master_business_answers=True,
    )
    def forbidden_serve(*args, **kwargs):
        raise AssertionError("internal document request reached specialist RPC")

    monkeypatch.setattr(specialist_router, "serve", forbidden_serve)
    engine._specialist = pilot.specialist_hook(
        engine._router,
        store=engine._store,
        internal_document_answers=True,
    )

    if request_kind == "answer":
        result = engine.answer("기성금은 얼마인가?", _exec(), terms=["기성금"])
        assert result.reason == "answered"
        assert result.hit_count > 0
    else:
        result = engine.advise("기성금 검토 방향을 제안해줘", _exec(), terms=["기성금"])
        assert result.reason == "advice"
    assert fake.models, "the bot's own model must produce the answer"


def test_vip_ceo_priorities_reach_its_internal_summary_without_a_specialist(
    tmp_path, monkeypatch
):
    from tybot import specialist_router
    from tybot.intent import Intent
    from tybot.master_planner import CONSTRUCTION, from_intents
    from tybot.slack import pilot

    question = (
        "슬랙에 최근 1주일간 등록된 자료들에서 태영건설의 현재 문제점을 "
        "CEO관점에서 반드시 해결할 사안 top 10으로 정리해줘"
    )
    intent = Intent("summary", question=question,
                    required_capability="construction_analysis", days=7)
    task = from_intents([intent], text=question).tasks[0]
    assert task.required_capability == CONSTRUCTION
    engine, fake, _ = _engine(
        tmp_path, summary_engine="internal", summary_model="claude-sonnet-5-5",
        allow_master_business_answers=True,
    )
    monkeypatch.setattr(
        specialist_router, "serve",
        lambda *args, **kwargs: specialist_router.SpecialistOutcome(
            specialist_router.NO_CAPABILITY,
            error_code="no-specialist-for:construction_analysis",
        ),
    )
    engine._specialist = pilot.specialist_hook(
        engine._router, store=engine._store, internal_document_answers=True,
    )

    answer = engine.respond(question, _exec(), intent, task=task)

    assert answer.reason == "answered"
    assert "정리 결과" in answer.text
    assert fake.models == ["claude-sonnet-5-5"]


def test_shared_runtime_never_selects_retired_hermes_but_keeps_other_specialists(
    monkeypatch,
):
    from types import SimpleNamespace

    from tybot import specialist_router as sr
    from tybot.master_planner import INTERNAL_QA, LEGAL

    def specialist(key, domain):
        return sr.Specialist(key, key, domain, "", "", "", 0.0)

    monkeypatch.setattr(
        sr, "available", lambda workspace: [specialist("hermes", "internal"), specialist("legal", "legal")]
    )
    attempted = []
    monkeypatch.setattr(
        sr, "_run_one", lambda chosen, **kw: (attempted.append(chosen.key) or None, "test-failure", "")
    )
    common = dict(workspace="tyit", evidence=[], router=None, authorization_id="tyit:member",
                  excluded_specialists=frozenset({"hermes"}))
    factual = SimpleNamespace(required_capability=INTERNAL_QA, suggested_specialist="hermes",
                              routing_confidence=1.0, question="문서 질문")
    outcome = sr.serve(factual, **common)
    assert outcome.status == sr.NO_CAPABILITY
    assert attempted == []

    legal = SimpleNamespace(required_capability=LEGAL, suggested_specialist="legal",
                            routing_confidence=1.0, question="법률 질문")
    sr.serve(legal, **common)
    assert attempted == ["legal"]


def test_internal_answer_with_no_evidence_reports_no_hits_without_retired_rpc(
    tmp_path, monkeypatch
):
    from tybot import specialist_router
    from tybot.slack import pilot

    engine, fake, _ = _engine(
        tmp_path, summary_engine="internal", allow_master_business_answers=True
    )
    monkeypatch.setattr(
        specialist_router, "serve",
        lambda *args, **kwargs: pytest.fail("retired RPC was called"),
    )
    engine._specialist = pilot.specialist_hook(
        engine._router, store=engine._store, internal_document_answers=True
    )

    answer = engine.answer("존재하지 않는 프로젝트 코드 ZXQ999", _exec(), terms=["ZXQ999"])
    assert answer.reason == "no_hits"
    assert fake.models == []


def test_planner_roster_hides_retired_hermes(monkeypatch):
    from types import SimpleNamespace

    from tybot import specialist_router
    from tybot.slack import pilot

    bot = object.__new__(pilot.WorkspaceBot)
    bot.workspace = "tyit"
    monkeypatch.setattr(pilot, "master_v2_enabled", lambda workspace: False)
    monkeypatch.setattr(
        specialist_router,
        "available",
        lambda workspace: [
            SimpleNamespace(key="hermes"), SimpleNamespace(key="legal")
        ],
    )

    assert [item.key for item in bot._specialist_roster()] == ["legal"]


def test_missing_legal_specialist_keeps_fallback_code(monkeypatch):
    from types import SimpleNamespace

    from tybot import specialist_router as sr
    from tybot.master_planner import LEGAL
    from tybot.slack import pilot

    monkeypatch.setattr(
        sr, "serve",
        lambda *args, **kwargs: sr.SpecialistOutcome(
            sr.NO_CAPABILITY, error_code=f"no-specialist-for:{LEGAL}"
        ),
    )
    task = SimpleNamespace(required_capability=LEGAL, decision_id="")
    ctx = SimpleNamespace(workspace="tyit", role="member")

    outcome = pilot.specialist_hook(None, internal_document_answers=True)(
        task, ctx, ""
    )
    assert outcome.error_code == f"no-specialist-for:{LEGAL}"


@pytest.mark.parametrize("error_code", [
    "no-specialist-registered", "no-specialist-for:construction_analysis",
])
def test_missing_specialist_falls_back_to_grounded_shared_answer(
    tmp_path, monkeypatch, error_code
):
    from types import SimpleNamespace

    from tybot import specialist_router as sr
    from tybot.slack import pilot

    engine, fake, _ = _engine(
        tmp_path, summary_engine="internal", allow_master_business_answers=True,
    )
    monkeypatch.setattr(
        sr, "serve", lambda *args, **kwargs: sr.SpecialistOutcome(
            sr.NO_CAPABILITY, error_code=error_code,
        ),
    )
    engine._specialist = pilot.specialist_hook(
        engine._router, store=engine._store, internal_document_answers=True,
    )
    task = SimpleNamespace(required_capability="construction_analysis", decision_id="")
    answer = engine.answer("기성금은 얼마야?", _exec(), terms=["기성금"], task=task)

    assert answer.reason == "answered"
    assert answer.citations
    assert fake.models


@pytest.mark.parametrize("error_code", [
    "transport", "registry-unavailable", "acl-source-violation",
])
def test_specialist_failure_does_not_fall_back_to_shared_answer(
    tmp_path, monkeypatch, error_code
):
    from types import SimpleNamespace

    from tybot import specialist_router as sr
    from tybot.slack import pilot

    engine, fake, _ = _engine(
        tmp_path, summary_engine="internal", allow_master_business_answers=True,
    )
    monkeypatch.setattr(
        sr, "serve", lambda *args, **kwargs: sr.SpecialistOutcome(
            sr.UNAVAILABLE, error_code=error_code,
        ),
    )
    engine._specialist = pilot.specialist_hook(
        engine._router, store=engine._store, internal_document_answers=True,
    )
    task = SimpleNamespace(required_capability="construction_analysis", decision_id="")
    answer = engine.answer("기성금은 얼마야?", _exec(), terms=["기성금"], task=task)

    assert answer.reason != "answered"
    assert not fake.models

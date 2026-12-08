"""B-106 — 요약은 봇 profile 의 `summary_engine` 이 고른 한 경로로만 간다.

`internal` 이면 Hermes(전문 봇)를 **한 번도 부르지 않고** 공통 엔진이 쓴다.
`specialist` 는 현행 — 절체 전 기본값이고, 되돌릴 때의 값이다.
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
        return LLMResponse("정리 결과", spec.model, self.name, 500, 100, 0.005)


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


def test_internal_summary_does_not_wait_for_the_master_rollout_gate(tmp_path):
    """옛 관문(TYBOT_MASTER_V2_WORKSPACES)은 전문 봇 실패 뒤의 길이었다. internal 은 정해진 길이다."""
    engine, fake, _ = _engine(
        tmp_path, summary_engine="internal", allow_master_business_answers=False
    )

    assert engine.summarize(_exec(), days=7).reason == "answered"
    assert len(fake.models) == 1


def test_the_specialist_engine_is_still_the_default(tmp_path):
    """절체 전에는 동작이 바뀌지 않는다 — 전문 봇이 먼저 불린다."""
    engine, _, hermes = _engine(tmp_path)

    engine.summarize(_exec(), days=7)

    assert hermes.calls == 1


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
    engine, _fake, _ = _engine(
        tmp_path, summary_engine="internal", summary_model="claude-sonnet-5-5"
    )
    engine._specialist = pilot.specialist_hook(engine._router, store=engine._store)

    answer = engine.summarize(_exec(), days=7)

    assert served == [], "internal 인데 Hermes RPC 를 불렀다"
    assert answer.reason == "answered"

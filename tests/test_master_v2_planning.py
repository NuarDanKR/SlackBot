from types import SimpleNamespace

import pytest

from tybot.failures import failure_message
from tybot.gateway.cost import CostLimitExceeded
from tybot.intent import PlanningUnavailable, plan


class BrokenRouter:
    def complete(self, *args, **kwargs):
        raise RuntimeError("provider unavailable")


class InvalidRouter:
    def complete(self, *args, **kwargs):
        return SimpleNamespace(text="not json", model="test", cost_usd=0.0)


class RecoveringVipRouter:
    def __init__(self):
        self.models = []

    def complete(self, *args, model=None, **kwargs):
        self.models.append(model)
        if model == "claude-sonnet-5-5":
            raise RuntimeError("provider unavailable")
        return SimpleNamespace(
            text='{"tasks":[{"kind":"summary","question":"최근 1주일 경영 핵심 사안 10개"}]}',
            model=model,
            cost_usd=0.0,
        )


def test_vip_planner_recovers_with_cheaper_model_without_rule_fallback():
    router = RecoveringVipRouter()

    tasks = plan(
        "최근 1주일간 슬랙에 올라온 경영 핵심 사안 10가지를 뽑아서 알려줘",
        router,
        planner_model="claude-sonnet-5-5",
        allow_rule_fallback=False,
    )

    assert router.models == ["claude-sonnet-5-5", "claude-haiku-4-5-20251001"]
    assert len(tasks) == 1
    assert tasks[0].kind == "summary"
    assert tasks[0].source == "llm"
    assert tasks[0].planner_model == "claude-haiku-4-5-20251001"


def test_vip_planner_recovers_from_invalid_primary_output():
    class InvalidPrimary(RecoveringVipRouter):
        def complete(self, *args, model=None, **kwargs):
            if model == "claude-sonnet-5-5":
                self.models.append(model)
                return SimpleNamespace(text="not json", model=model, cost_usd=0.0)
            return super().complete(*args, model=model, **kwargs)

    router = InvalidPrimary()
    tasks = plan(
        "최근 1주일간 슬랙에 올라온 경영 핵심 사안 10가지를 뽑아서 알려줘",
        router,
        planner_model="claude-sonnet-5-5",
        allow_rule_fallback=False,
    )

    assert router.models == ["claude-sonnet-5-5", "claude-haiku-4-5-20251001"]
    assert tasks[0].kind == "summary"
    assert tasks[0].planner_model == "claude-haiku-4-5-20251001"


def test_budget_exhaustion_is_not_reported_as_planning_failure():
    class ExhaustedRouter:
        def __init__(self):
            self.calls = 0

        def complete(self, *args, **kwargs):
            self.calls += 1
            raise CostLimitExceeded("전체 일별 비용 상한 초과")

    router = ExhaustedRouter()
    with pytest.raises(CostLimitExceeded) as error:
        plan(
            "최근 1주일간 경영 핵심 사안 10개를 알려줘",
            router,
            planner_model="claude-sonnet-5-5",
            allow_rule_fallback=False,
        )

    assert router.calls == 1
    assert "일별 비용 상한 초과" in failure_message(error.value)


def test_master_v2_does_not_use_rules_without_a_router():
    with pytest.raises(PlanningUnavailable):
        plan("이번주 요약해줘", None, allow_rule_fallback=False)


def test_master_v2_does_not_use_rules_when_the_model_call_fails():
    with pytest.raises(PlanningUnavailable):
        plan("이번주 요약해줘", BrokenRouter(), allow_rule_fallback=False)


def test_master_v2_does_not_use_rules_for_invalid_model_output():
    with pytest.raises(PlanningUnavailable):
        plan("이번주 요약해줘", InvalidRouter(), allow_rule_fallback=False)


def test_legacy_workspaces_keep_the_existing_rule_fallback():
    assert plan("이번주 요약해줘", BrokenRouter())[0].source == "regex"


def test_planning_failure_message_does_not_expose_provider_details():
    shown = failure_message(PlanningUnavailable("secret upstream detail"))

    assert "분류할 수 없어" in shown
    assert "secret" not in shown

from concurrent.futures import ThreadPoolExecutor

import pytest

from tybot.embedding_gateway import EmbeddingBinding
from tybot.gateway.base import ProviderTimeout
from tybot.gateway.cost import CostGuard, CostLimitExceeded
from tybot.gateway.embedding import ProviderEmbeddings
from tybot.gateway.router import Router


class Provider:
    name = "openai"

    def __init__(self, fail=False):
        self.calls = 0
        self.fail = fail

    def embed(self, model, texts, *, timeout_seconds=None):
        self.calls += 1
        assert timeout_seconds == 3.0
        if self.fail:
            raise ProviderTimeout("no response")
        return ProviderEmbeddings("openai", "test", ((0.1, 0.2, 0.3),), input_tokens=2)


def _call(router, **over):
    return router.embed_search_query(
        "합성 질문입니다", binding=EmbeddingBinding("m1", "openai", "test", 3,
                                                   input_price_per_mtok=1.0),
        policy_revision="query:test:r1", workspace="test", max_usd=over.get("max_usd", 0.001),
    )


def test_query_cost_uses_the_existing_router_ledger(monkeypatch):
    from tybot.gateway.providers import openai_embeddings

    provider = Provider()
    monkeypatch.setattr(openai_embeddings, "build_embedding_providers", lambda: {"openai": provider})
    recorded = []
    guard = CostGuard(1.0, on_record=lambda workspace, usd: recorded.append((workspace, usd)))
    router = Router(providers={}, registry={}, cost_guard=guard)
    _call(router)
    assert provider.calls == 1
    assert guard.spent_today == pytest.approx(0.000002)
    assert guard.spent_by_workspace()["test"] == pytest.approx(0.000002)
    assert len(recorded) == 1
    assert recorded[0][1] == pytest.approx(0.000002)


@pytest.mark.parametrize("daily,max_usd", [(0.0, 0.001), (1.0, 0.0000001)])
def test_budget_refusal_makes_no_provider_call(monkeypatch, daily, max_usd):
    from tybot.gateway.providers import openai_embeddings

    provider = Provider()
    monkeypatch.setattr(openai_embeddings, "build_embedding_providers", lambda: {"openai": provider})
    router = Router(providers={}, registry={}, cost_guard=CostGuard(daily))
    with pytest.raises(CostLimitExceeded):
        _call(router, max_usd=max_usd)
    assert provider.calls == 0


def test_concurrent_reservations_cannot_both_pass_the_daily_limit():
    guard = CostGuard(0.1)

    def reserve(_):
        try:
            guard.reserve(0.08, workspace="test")
            return True
        except CostLimitExceeded:
            return False

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(reserve, range(2))) == [False, True]
    assert guard.spent_today == pytest.approx(0.08)


def test_uncertain_transport_failure_keeps_the_envelope_charged(monkeypatch):
    from tybot.gateway.providers import openai_embeddings

    provider = Provider(fail=True)
    monkeypatch.setattr(openai_embeddings, "build_embedding_providers", lambda: {"openai": provider})
    guard = CostGuard(1.0)
    router = Router(providers={}, registry={}, cost_guard=guard)
    with pytest.raises(Exception, match="embedding_call_timeout"):
        _call(router)
    assert provider.calls == 1
    assert guard.spent_today > 0

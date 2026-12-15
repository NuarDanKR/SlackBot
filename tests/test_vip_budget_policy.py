from decimal import Decimal

import pytest

from tybot import vip_budget_policy, vip_profile
from tybot.gateway.cost import CostGuard, CostLimitExceeded


def test_live_ceiling_changes_without_restarting_router(monkeypatch):
    row = {"daily_limit_usd": Decimal("5.00")}
    monkeypatch.setattr(vip_budget_policy, "read", lambda: row)
    limit = vip_budget_policy.LiveLimit(5, refresh_seconds=0)
    guard = CostGuard(5, total_limit_provider=limit)
    guard.record(5.78)
    with pytest.raises(CostLimitExceeded):
        guard.check(0.02)
    row["daily_limit_usd"] = Decimal("20.00")
    guard.check(0.02)
    row["daily_limit_usd"] = Decimal("5.00")
    with pytest.raises(CostLimitExceeded):
        guard.check(0.02)


def test_database_outage_keeps_last_valid_ceiling(monkeypatch):
    monkeypatch.setattr(vip_budget_policy, "read", lambda: {"daily_limit_usd": Decimal("12")})
    limit = vip_budget_policy.LiveLimit(5, refresh_seconds=0)
    assert limit() == 12
    def unavailable():
        raise OSError("database down")
    monkeypatch.setattr(vip_budget_policy, "read", unavailable)
    assert limit() == 12


def test_profile_prefers_database_and_can_start_without_legacy_env(monkeypatch):
    monkeypatch.setenv("VIPBOT_DAILY_LIMIT_USD", "5")
    monkeypatch.setattr(vip_budget_policy, "read", lambda: {"daily_limit_usd": Decimal("20")})
    assert vip_profile.load_profile().daily_limit_usd == 20
    monkeypatch.delenv("VIPBOT_DAILY_LIMIT_USD")
    assert vip_profile.load_profile().daily_limit_usd == 20

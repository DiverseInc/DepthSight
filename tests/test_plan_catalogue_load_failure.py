# tests/test_plan_catalogue_load_failure.py
"""A plan catalogue that fails to load must NEVER grant unlimited quota.

Before this fix, `PlansConfig._load_config` swallowed a read or parse failure
and left the catalogue EMPTY. An empty catalogue answers every plan key with
`{"permissions": [], "quotas": {}}`, and an undefined quota is UNLIMITED:
`QuotaManager._check_standard_quotas` returns None (api/quota_manager.py:89-91)
which `check_and_consume` treats as "unlimited" (api/quota_manager.py:46-47),
and `check_usage_quota` lets a None limit straight through
(api/dependencies.py:99-102). One unreadable api/plans_config.yml therefore gave
EVERY user unlimited quota.

The fix serves a hardcoded catalogue that mirrors the FREE plan while the
config cannot be read, and logs the failure loudly.

Deliberately NOT changed here: an unknown plan key while the catalogue loads
normally. That fail-open belongs to PR #72, which is HELD because two
production accounts use a plan key that is not in the catalogue. The tests
below pin that behaviour so this change cannot quietly close it.
"""

import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

import api.quota_manager as quota_manager_module
from api import plans as plans_module
from api.plans import (
    _FALLBACK_BLOCK_RESTRICTIONS,
    _FALLBACK_FREE_PLAN,
    PlansConfig,
)
from api.quota_manager import QuotaManager

REAL_CONFIG = Path(__file__).resolve().parent.parent / "api" / "plans_config.yml"

# Keys a real account might carry, including the two production keys that are
# not in the catalogue.
PLAN_KEYS = ("free", "standard", "pro", "institutional", "a-plan-we-never-sold")

GOOD_YAML = """
plans:
  free:
    name: "Free"
    price_usd: 0
    active: true
    permissions:
      - run_backtest
    quotas:
      use_ai_assistant_per_day: 10
  standard:
    name: "Standard"
    price_usd: 30
    active: true
    permissions:
      - run_backtest
    quotas:
      use_ai_assistant_per_day: 20
""".strip()


def _degraded(tmp_path) -> PlansConfig:
    """A PlansConfig whose config file does not exist -> catalogue load failed."""
    return PlansConfig(tmp_path / "missing.yml")


class _StubRedis:
    """Enough Redis for QuotaManager._check_standard_quotas."""

    def __init__(self):
        self.store = {}

    async def get(self, key):
        return self.store.get(key)

    async def incr(self, key):
        self.store[key] = int(self.store.get(key, 0)) + 1
        return self.store[key]

    async def expire(self, key, ttl):
        return True


class _EmptyCatalogue:
    """The defect this file exists to prevent, kept as a control."""

    def get_plan(self, plan_name):
        return {"permissions": [], "quotas": {}}


class TestNormalLoadIsUnchanged:
    """Guardrail: a catalogue that loads normally must behave exactly as before."""

    def test_the_real_catalogue_still_loads_every_tier(self):
        cfg = PlansConfig(REAL_CONFIG)
        assert set(cfg.get_all_plans()) == {"free", "standard", "pro"}
        assert cfg._degraded is False

    def test_a_fresh_load_equals_the_shipped_module_catalogue(self):
        cfg = PlansConfig(REAL_CONFIG)
        shipped = plans_module.plans_config
        assert cfg.get_all_plans() == shipped.get_all_plans()
        assert cfg.get_billing_config() == shipped.get_billing_config()
        assert cfg.get_billing_mode() == shipped.get_billing_mode()
        assert cfg.get_block_restrictions() == shipped.get_block_restrictions()
        assert cfg.get_referral_bonus_config() == shipped.get_referral_bonus_config()
        assert cfg.get_affiliate_config() == shipped.get_affiliate_config()
        assert (
            cfg.get_registration_trial_config()
            == shipped.get_registration_trial_config()
        )

    def test_prices_permissions_and_quotas_are_untouched(self):
        cfg = PlansConfig(REAL_CONFIG)
        assert cfg.get_effective_plan_price("free") == 0
        assert cfg.get_effective_plan_price("standard") == 30
        assert cfg.get_effective_plan_price("pro") == 100
        assert cfg.get_plan("standard")["quotas"]["run_vector_backtest_per_day"] == 50
        assert cfg.get_plan("pro")["quotas"]["run_vector_backtest_per_day"] == -1
        assert cfg.get_plan("free")["quotas"]["use_ai_assistant_per_day"] == 10
        assert "run_genetic_search" in cfg.get_plan("pro")["permissions"]
        assert cfg.get_plan("standard")["limits"]["max_live_strategies"] == 10

    def test_an_unknown_plan_key_still_fails_open_when_the_catalogue_loads(self):
        """PR #72 owns this behaviour and is HELD -- this change must not touch it."""
        cfg = PlansConfig(REAL_CONFIG)
        for key in ("institutional", "legacy-vip", "a-plan-we-never-sold", ""):
            assert cfg.get_plan(key) == {"permissions": [], "quotas": {}}


class TestAFailedLoadNeverFailsOpen:
    """The defect: a load failure used to leave an empty catalogue = unlimited."""

    def test_a_missing_config_file_does_not_leave_an_empty_catalogue(self, tmp_path):
        cfg = _degraded(tmp_path)
        assert cfg.get_all_plans() != {}, "an empty catalogue is the fail-open"
        assert set(cfg.get_all_plans()) == {"free"}

    def test_a_malformed_config_file_does_not_leave_an_empty_catalogue(
        self, tmp_path
    ):
        path = tmp_path / "broken.yml"
        path.write_text("plans:\n  free: [unclosed\n", encoding="utf-8")
        cfg = PlansConfig(path)
        assert cfg.get_all_plans() != {}, "an empty catalogue is the fail-open"
        assert set(cfg.get_all_plans()) == {"free"}

    def test_no_plan_key_resolves_to_an_empty_quota_set(self, tmp_path):
        cfg = _degraded(tmp_path)
        for key in PLAN_KEYS:
            quotas = cfg.get_plan(key)["quotas"]
            assert quotas, f"{key}: an empty quota set is UNLIMITED"

    def test_no_plan_key_gets_an_undefined_or_unlimited_quota(self, tmp_path):
        cfg = _degraded(tmp_path)
        for key in PLAN_KEYS:
            quotas = cfg.get_plan(key)["quotas"]
            for quota_key, value in quotas.items():
                assert value is not None, f"{key}.{quota_key} is undefined"
                assert value != -1, f"{key}.{quota_key} is UNLIMITED"
                assert value >= 0
            # The two live enforcement paths read exactly these keys.
            assert quotas.get("use_ai_assistant_per_day") is not None
            assert quotas.get("run_vector_backtest_per_day") is not None
            assert quotas.get("run_kline_backtest_per_day") is not None

    async def test_the_quota_manager_sees_a_defined_quota(self, tmp_path, monkeypatch):
        cfg = _degraded(tmp_path)
        monkeypatch.setattr(quota_manager_module, "plans_config", cfg)
        qm = QuotaManager(SimpleNamespace(plan="pro", id=1), _StubRedis(), None)

        assert qm.plan["quotas"]["use_ai_assistant_per_day"] == 10
        for _ in range(10):
            assert await qm._check_standard_quotas("use_ai_assistant") is True
        assert await qm._check_standard_quotas("use_ai_assistant") is False

    async def test_the_empty_catalogue_this_replaces_really_was_unlimited(
        self, monkeypatch
    ):
        """Control: proves the assertion above detects the fail-open it replaced."""
        monkeypatch.setattr(quota_manager_module, "plans_config", _EmptyCatalogue())
        qm = QuotaManager(SimpleNamespace(plan="pro", id=1), _StubRedis(), None)
        # None -> check_and_consume treats the feature as unlimited.
        assert await qm._check_standard_quotas("use_ai_assistant") is None

    def test_the_failure_is_logged_loudly(self, tmp_path, caplog):
        with caplog.at_level(logging.ERROR, logger="api.plans"):
            _degraded(tmp_path)
        assert any(
            "PLANS CATALOGUE DEGRADED" in record.getMessage()
            for record in caplog.records
        ), [record.getMessage() for record in caplog.records]


class TestTheFallbackGrantsNoMoreThanTheFreeTier:
    @pytest.fixture
    def real_free(self):
        return PlansConfig(REAL_CONFIG).get_plan("free")

    def test_every_degraded_plan_grants_the_free_tier_and_nothing_more(
        self, tmp_path, real_free
    ):
        cfg = _degraded(tmp_path)
        for key in PLAN_KEYS:
            plan = cfg.get_plan(key)
            assert set(plan["permissions"]) <= set(real_free["permissions"])
            assert set(plan["allowed_symbols"]) <= set(real_free["allowed_symbols"])
            for quota_key, value in plan["quotas"].items():
                assert real_free["quotas"].get(quota_key) == value
            for limit_key, value in plan["limits"].items():
                assert real_free["limits"].get(limit_key) == value
            assert plan["price_usd"] == 0

    def test_the_hardcoded_fallback_still_matches_the_real_free_plan(self, real_free):
        """The copy cannot drift into granting more than plans_config.yml's free."""
        assert _FALLBACK_FREE_PLAN["quotas"] == real_free["quotas"]
        assert _FALLBACK_FREE_PLAN["permissions"] == real_free["permissions"]
        assert _FALLBACK_FREE_PLAN["limits"] == real_free["limits"]
        assert _FALLBACK_FREE_PLAN["allowed_symbols"] == real_free["allowed_symbols"]
        assert _FALLBACK_FREE_PLAN["price_usd"] == real_free["price_usd"] == 0

    def test_pro_blocks_stay_restricted_while_degraded(self, tmp_path):
        real = PlansConfig(REAL_CONFIG).get_block_restrictions()
        assert _FALLBACK_BLOCK_RESTRICTIONS == real
        assert _degraded(tmp_path).get_block_restrictions() == real

    def test_no_paid_plan_can_be_bought_while_degraded(self, tmp_path):
        cfg = _degraded(tmp_path)
        # api/routes/payments.py:93 refuses a plan that is not active, and an
        # unknown key prices at $0 -- so it must not be sellable.
        for key in ("standard", "pro", "institutional", "a-plan-we-never-sold"):
            assert cfg.get_plan(key)["active"] is False
        assert cfg.get_plan("free")["active"] is True

    def test_no_trial_and_no_bonus_while_degraded(self, tmp_path):
        cfg = _degraded(tmp_path)
        trial = cfg.get_registration_trial_config()
        assert trial["enabled"] is False
        assert trial["days"] == 0
        assert cfg.get_referral_bonus_config() == {}
        assert cfg.get_affiliate_config() == {}


class TestDegradedModeRecoversAndNeverDowngrades:
    def test_a_reload_failure_keeps_the_last_good_catalogue(self, tmp_path):
        path = tmp_path / "plans.yml"
        path.write_text(GOOD_YAML, encoding="utf-8")
        cfg = PlansConfig(path)
        before = cfg.get_all_plans()
        assert set(before) == {"free", "standard"}

        path.write_text("plans: [unclosed\n", encoding="utf-8")
        cfg._load_config(force=True)

        assert cfg.get_all_plans() == before, "a transient read error downgraded users"
        assert cfg._degraded is False

    def test_degraded_mode_recovers_when_the_config_loads_again(self, tmp_path):
        path = tmp_path / "plans.yml"
        cfg = PlansConfig(path)
        assert cfg._degraded is True

        path.write_text(GOOD_YAML, encoding="utf-8")

        assert set(cfg.get_all_plans()) == {"free", "standard"}
        assert cfg.get_plan("standard")["quotas"]["use_ai_assistant_per_day"] == 20
        assert cfg._degraded is False

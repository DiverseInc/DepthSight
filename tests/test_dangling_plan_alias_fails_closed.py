# tests/test_dangling_plan_alias_fails_closed.py
"""A plan alias whose TARGET is not in the catalogue must fail closed -- and
must never be reported as a tier.

The defect this file exists for
-------------------------------
api/plans.py resolves a plan-key alias in `get_plan()` BEFORE the unknown-key
branch, and `get_effective_plan_key()` reports the tier a plan name really
resolves to. Before the fix, `get_effective_plan_key()` returned the RAW key
when the alias's TARGET was missing from the catalogue, while `get_plan()` for
that same key fell through to the fail-closed branch (no permissions, no
quotas).

So the account read path (api/routes/account.py) reported a tier the customer
does not have -- "premium" -- while the enforcement path (api/quota_manager.py
and api/dependencies.py, which both read `get_plan(user.plan)`) granted that
account nothing at all. The customer is told one thing and given another:
the one direction this product cannot afford.

`premium -> free` is healthy today, but the alias map lives in a config file
(api/plans_config.yml), so a future edit can dangle it. These tests pin the
behaviour that must hold either way:

  * a dangling alias reports the tier that is APPLIED (the unknown tier), not
    the raw alias key;
  * the account read path presents no plan name for a key that grants nothing;
  * a dangling alias still gets NO permissions and DENIED quotas -- PR #72's
    fail-closed invariant holds for it too;
  * the healthy `premium -> free` path is untouched: it still reports `free`,
    still free-sized, still not denied, and its account payload is still
    identical to a real free account's;
  * an unknown, non-aliased key still fails closed.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

import api.quota_manager as quota_manager_module
from api.plans import CONFIG_FILE_PATH, PlansConfig, plans_config
from api.quota_manager import QuotaManager


CATALOG_PATH = Path(CONFIG_FILE_PATH)

# A catalogue whose alias map points at a plan that is NOT in the catalogue:
# a DANGLING alias. `premium -> free` is healthy; this is the same machinery
# with one entry edited, and it must fail closed.
DANGLING_CONFIG = """
plans:
  free:
    name: "Free"
    price_usd: 0
    active: true
    description: "Basic capabilities."
    permissions:
      - run_backtest
      - use_ai_assistant
    quotas:
      run_vector_backtest_per_day: 20
      use_ai_assistant_per_day: 10
    limits:
      max_live_strategies: 1
plan_aliases:
  ghost: tier-that-is-not-in-the-catalogue
""".strip()


def _catalog() -> dict:
    with open(CATALOG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _catalog_plans() -> dict:
    return _catalog().get("plans", {})


def _dangling_config(tmp_path) -> PlansConfig:
    """A catalogue with one dangling alias (`ghost` -> a plan that is absent)."""
    path = tmp_path / "plans.yml"
    path.write_text(DANGLING_CONFIG, encoding="utf-8")
    return PlansConfig(path)


class _StubRedis:
    """Enough Redis for QuotaManager._check_standard_quotas."""

    def __init__(self):
        self.store: dict = {}

    async def get(self, key):
        return self.store.get(key)

    async def incr(self, key):
        self.store[key] = int(self.store.get(key, 0)) + 1
        return self.store[key]

    async def expire(self, key, ttl):
        return True


@pytest.fixture(autouse=True)
def no_bonus_by_default(mocker):
    """No referral/affiliate bonus is available unless a test says so."""
    return mocker.patch(
        "api.quota_manager.crud.get_and_consume_bonus",
        new_callable=AsyncMock,
        return_value=False,
    )


class TestADanglingAliasReportsTheTierThatIsApplied:
    """The reported tier must be the tier that is actually applied."""

    def test_a_dangling_alias_reports_the_unknown_tier_not_the_raw_key(self, tmp_path):
        cfg = _dangling_config(tmp_path)

        reported = cfg.get_effective_plan_key("ghost")

        assert reported == "unknown"
        assert reported != "ghost", (
            "the raw alias key is not a tier: reporting it tells the customer "
            "one thing and grants them another"
        )

    def test_the_reported_tier_is_the_tier_that_is_applied(self, tmp_path):
        cfg = _dangling_config(tmp_path)

        reported = cfg.get_effective_plan_key("ghost")

        assert cfg.get_plan(reported) == cfg.get_plan("ghost")
        assert reported != "ghost"

    def test_the_unknown_tier_grants_nothing(self, tmp_path):
        cfg = _dangling_config(tmp_path)

        assert cfg.get_plan("unknown") == {"permissions": [], "quotas": {}}

    def test_the_unknown_tier_cannot_be_bought(self, tmp_path):
        cfg = _dangling_config(tmp_path)

        assert "unknown" not in cfg.get_all_plans()
        assert cfg.get_effective_plan_price("unknown") == 0.0


class TestADanglingAliasStillFailsClosed:
    """PR #72's invariant holds for a dangling alias too."""

    def test_a_dangling_alias_grants_no_permissions(self, tmp_path):
        cfg = _dangling_config(tmp_path)

        plan = cfg.get_plan("ghost")

        assert plan["permissions"] == []
        assert plan["quotas"] == {}

    async def test_a_dangling_alias_is_denied_every_quota(self, tmp_path, monkeypatch):
        cfg = _dangling_config(tmp_path)
        monkeypatch.setattr(quota_manager_module, "plans_config", cfg)

        qm = QuotaManager(
            SimpleNamespace(id=4242, plan="ghost"), _StubRedis(), object()
        )

        for feature in ("use_ai_assistant", "run_vector_backtest", "train_model"):
            assert await qm.check_and_consume(feature) is False, feature

    def test_a_dangling_alias_is_not_sellable(self, tmp_path):
        cfg = _dangling_config(tmp_path)

        assert "ghost" not in cfg.get_all_plans()
        assert cfg.get_effective_plan_price("ghost") == 0.0


class TestTheAccountReadPathForADanglingAlias:
    """The app's own read path, not just the config."""

    async def test_the_account_read_path_presents_no_plan_name_for_a_dangling_alias(
        self, tmp_path, monkeypatch
    ):
        from api.routes import account as account_module

        cfg = _dangling_config(tmp_path)
        monkeypatch.setattr(account_module, "plans_config", cfg)
        monkeypatch.setattr(
            account_module.crud,
            "get_user_bonuses",
            AsyncMock(return_value=[]),
        )
        redis_client = SimpleNamespace(get=AsyncMock(return_value=None))
        user = SimpleNamespace(id=11, plan="ghost", plan_expires_at=None)

        response = await account_module.get_account_status(
            current_user=user, redis_client=redis_client, db=object()
        )
        data = response.data

        assert data.plan_name == "unknown"
        assert data.plan_name != "ghost"
        assert data.quotas == [], "a key that grants nothing has no quotas"

    async def test_the_dangling_account_is_not_free_sized(self, tmp_path, monkeypatch):
        """The unknown tier is not the free tier: it grants nothing."""
        from api.routes import account as account_module

        cfg = _dangling_config(tmp_path)
        monkeypatch.setattr(account_module, "plans_config", cfg)
        monkeypatch.setattr(
            account_module.crud,
            "get_user_bonuses",
            AsyncMock(return_value=[]),
        )
        redis_client = SimpleNamespace(get=AsyncMock(return_value=None))

        async def _status(plan: str):
            user = SimpleNamespace(id=11, plan=plan, plan_expires_at=None)
            response = await account_module.get_account_status(
                current_user=user, redis_client=redis_client, db=object()
            )
            return response.data

        ghost_account = await _status("ghost")
        free_account = await _status("free")

        assert ghost_account.plan_name != free_account.plan_name
        assert free_account.plan_name == "free"
        assert ghost_account.quotas == []
        assert free_account.quotas != []


class TestTheHealthyPremiumAliasIsUnaffected:
    """`premium -> free` must keep working exactly as PR #80 established."""

    def test_premium_still_resolves_to_the_free_key(self):
        assert plans_config.get_effective_plan_key("premium") == "free"

    def test_premium_still_resolves_to_the_free_plan_entry(self):
        assert plans_config.get_plan("premium") == _catalog_plans()["free"]

    def test_premium_is_still_free_sized(self):
        quotas = plans_config.get_plan("premium")["quotas"]

        assert quotas["run_vector_backtest_per_day"] == 20
        assert quotas["use_ai_assistant_per_day"] == 10
        assert -1 not in quotas.values()

    async def test_a_premium_account_is_still_not_denied(self):
        qm = QuotaManager(
            SimpleNamespace(id=4242, plan="premium"), _StubRedis(), object()
        )

        assert await qm.check_and_consume("use_ai_assistant") is True

    async def test_the_premium_and_free_account_payloads_are_identical(self, mocker):
        from api.routes.account import get_account_status

        mocker.patch(
            "api.routes.account.crud.get_user_bonuses",
            new_callable=AsyncMock,
            return_value=[],
        )
        redis_client = SimpleNamespace(get=AsyncMock(return_value=None))

        async def _status(plan: str):
            user = SimpleNamespace(id=11, plan=plan, plan_expires_at=None)
            response = await get_account_status(
                current_user=user, redis_client=redis_client, db=object()
            )
            return response.data

        premium_account = await _status("premium")
        free_account = await _status("free")

        assert premium_account.plan_name == free_account.plan_name == "free"
        assert premium_account.quotas == free_account.quotas


class TestAnUnknownNonAliasedKeyStillFailsClosed:
    """PR #72's invariant survives for a key that is not in the catalogue."""

    def test_enterprise_still_grants_nothing(self):
        assert plans_config.get_plan("enterprise") == {"permissions": [], "quotas": {}}

    async def test_enterprise_is_still_denied(self):
        qm = QuotaManager(
            SimpleNamespace(id=4242, plan="enterprise"), _StubRedis(), object()
        )

        for feature in ("use_ai_assistant", "run_vector_backtest", "train_model"):
            assert await qm.check_and_consume(feature) is False, feature

    def test_enterprise_reports_the_unknown_tier(self):
        # The tier reported must be the tier that is APPLIED, and an unknown
        # key applies the fail-closed tier -- so the raw key is not reported.
        assert plans_config.get_effective_plan_key("enterprise") == "unknown"

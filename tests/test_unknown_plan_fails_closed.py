# tests/test_unknown_plan_fails_closed.py
"""An unknown plan key, and an undefined quota key, must not grant UNLIMITED use.

Before this fix:
  * `PlansConfig.get_plan` (api/plans.py) resolved an unknown plan key to
    `{"permissions": [], "quotas": {}}`, and
  * `QuotaManager.check_and_consume` (api/quota_manager.py) treated "no quota
    key defined for this feature" as UNLIMITED.

Together those two meant a user row carrying a plan key that is not in
plans_config.yml got no permissions but unlimited quota of everything.

These tests pin BOTH halves of that fail-open, and pin that no defined plan
(free / standard / pro) changed in price, permissions or quotas.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from api.plans import CONFIG_FILE_PATH, build_plan_catalog, plans_config
from api.quota_manager import QuotaManager


CATALOG_PATH = Path(CONFIG_FILE_PATH)


def _catalog_plans() -> dict:
    with open(CATALOG_PATH, "r", encoding="utf-8") as f:
        return (yaml.safe_load(f) or {}).get("plans", {})


def _quota_manager(plan_key: str, redis_client=None, db=None) -> QuotaManager:
    user = SimpleNamespace(id=4242, plan=plan_key)
    if redis_client is None:
        redis_client = SimpleNamespace(
            get=AsyncMock(return_value=None),
            incr=AsyncMock(return_value=1),
            expire=AsyncMock(return_value=True),
        )
    return QuotaManager(user, redis_client, db if db is not None else object())


@pytest.fixture(autouse=True)
def no_bonus_by_default(mocker):
    """No referral/affiliate bonus is available unless a test says so."""
    return mocker.patch(
        "api.quota_manager.crud.get_and_consume_bonus",
        new_callable=AsyncMock,
        return_value=False,
    )


class TestNoDefinedPlanChanged:
    """The fix must not move a single number for a plan that IS in the catalogue."""

    def test_every_defined_plan_resolves_to_its_catalogue_entry(self):
        catalog = _catalog_plans()

        for key, expected in catalog.items():
            resolved = plans_config.get_plan(key)
            assert resolved == expected, f"Plan '{key}' no longer matches plans_config.yml"

    def test_the_catalogue_still_holds_exactly_the_same_three_plans(self):
        assert set(_catalog_plans()) == {"free", "standard", "pro"}
        assert set(plans_config.get_all_plans()) == {"free", "standard", "pro"}

    def test_defined_plan_prices_are_unchanged(self):
        assert plans_config.get_effective_plan_price("free") == 0.0
        assert plans_config.get_effective_plan_price("standard") == 30.0
        assert plans_config.get_effective_plan_price("pro") == 100.0

    @pytest.mark.parametrize(
        "plan_key, expected_ai_quota, expected_backtest_quota",
        [
            ("free", 10, 20),
            ("standard", 20, 50),
            ("pro", 50, -1),
        ],
    )
    def test_defined_plan_quotas_are_unchanged(
        self, plan_key, expected_ai_quota, expected_backtest_quota
    ):
        quotas = plans_config.get_plan(plan_key)["quotas"]
        assert quotas["use_ai_assistant_per_day"] == expected_ai_quota
        assert quotas["run_vector_backtest_per_day"] == expected_backtest_quota

    def test_defined_plan_permissions_are_unchanged(self):
        for key, expected in _catalog_plans().items():
            assert plans_config.get_plan(key)["permissions"] == expected["permissions"]

    def test_the_public_catalog_is_unchanged(self):
        catalog = build_plan_catalog()
        assert [p["key"] for p in catalog["plans"]] == ["free", "standard", "pro"]
        assert [p["price_usd"] for p in catalog["plans"]] == [0.0, 30.0, 100.0]


class TestDefinedPlanBehaviourIsUnchanged:
    """A defined plan still consumes its quota exactly as before."""

    async def test_a_defined_quota_still_allows_and_consumes(self):
        redis_client = SimpleNamespace(
            get=AsyncMock(return_value=None),
            incr=AsyncMock(return_value=1),
            expire=AsyncMock(return_value=True),
        )
        qm = _quota_manager("free", redis_client=redis_client)

        assert await qm.check_and_consume("use_ai_assistant") is True
        redis_client.incr.assert_awaited_once()

    async def test_an_exhausted_defined_quota_still_denies(self):
        redis_client = SimpleNamespace(
            get=AsyncMock(return_value="10"),  # free allows 10 per day
            incr=AsyncMock(return_value=11),
            expire=AsyncMock(return_value=True),
        )
        qm = _quota_manager("free", redis_client=redis_client)

        assert await qm.check_and_consume("use_ai_assistant") is False
        redis_client.incr.assert_not_awaited()

    async def test_an_explicitly_unlimited_defined_quota_is_still_unlimited(self):
        # pro has run_vector_backtest_per_day: -1, which means unlimited.
        redis_client = SimpleNamespace(
            get=AsyncMock(return_value="9999"),
            incr=AsyncMock(return_value=10000),
            expire=AsyncMock(return_value=True),
        )
        qm = _quota_manager("pro", redis_client=redis_client)

        assert await qm.check_and_consume("run_vector_backtest") is True
        redis_client.incr.assert_not_awaited()


class TestUnknownPlanKeyFailsClosed:
    """A plan key that is not in the catalogue grants nothing."""

    def test_an_unknown_plan_resolves_to_no_permissions_and_no_quotas(self, caplog):
        with caplog.at_level("WARNING"):
            resolved = plans_config.get_plan("enterprise")

        assert resolved == {"permissions": [], "quotas": {}}
        assert any("Unknown plan key" in record.getMessage() for record in caplog.records)

    def test_the_fallback_cannot_be_mutated_by_a_caller(self):
        first = plans_config.get_plan("enterprise")
        first["quotas"]["use_ai_assistant_per_day"] = -1

        assert plans_config.get_plan("enterprise") == {"permissions": [], "quotas": {}}

    async def test_an_unknown_plan_key_is_not_unlimited(self):
        redis_client = SimpleNamespace(
            get=AsyncMock(return_value=None),
            incr=AsyncMock(return_value=1),
            expire=AsyncMock(return_value=True),
        )
        qm = _quota_manager("enterprise", redis_client=redis_client)

        assert await qm.check_and_consume("use_ai_assistant") is False
        redis_client.incr.assert_not_awaited()

    async def test_an_unknown_plan_key_is_not_unlimited_for_any_feature(self):
        qm = _quota_manager("institutional")

        for feature in (
            "use_ai_assistant",
            "run_vector_backtest",
            "run_kline_backtest",
            "train_model",
        ):
            assert await qm.check_and_consume(feature) is False, feature


class TestUndefinedQuotaKeyIsNotUnlimited:
    """A feature a defined plan never mentions is not automatically free."""

    async def test_an_undefined_quota_key_on_a_defined_plan_denies(self):
        # `run_backtest` has no *_per_day / _per_week / _per_month quota key in
        # ANY plan in plans_config.yml.
        qm = _quota_manager("free")

        assert await qm.check_and_consume("run_backtest") is False

    async def test_a_bonus_is_still_honoured_when_no_standard_quota_exists(
        self, no_bonus_by_default
    ):
        """Closing the fail-open must not delete the bonus path."""
        no_bonus_by_default.return_value = True
        db = SimpleNamespace(commit=AsyncMock())
        qm = _quota_manager("free", db=db)

        assert await qm.check_and_consume("run_backtest") is True
        db.commit.assert_awaited_once()

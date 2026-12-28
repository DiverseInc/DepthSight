# tests/test_premium_plan_resolves_to_free.py
"""The `premium` plan key must resolve to the FREE tier -- exactly the free
tier's permissions, quotas and limits, and nothing more.

`premium` is not a published tier: the catalogue in api/plans_config.yml is
free / standard / pro, and `User.plan` (api/models.py:33) is an unconstrained
String column, so a user row can carry any key at all. Two live accounts
(ids 11 and 14) carry `premium`.

Since PR #72 an unknown plan key resolves to "no permissions and no quotas"
(api/plans.py) and an undefined quota key is DENIED (api/quota_manager.py), so
those two accounts are refused every quota-gated feature: AI Assistant, vector
backtest, kline backtest, model training -- all of it. The owner's decision
(2026-12-26) is to map them to the free tier instead.

These tests pin that:
  * `premium` resolves to the free tier's plan entry, field for field;
  * a user whose plan is `premium` is NOT fail-closed-denied, and is NOT
    unlimited -- they get the free tier's 20 vector backtests/day and 10 AI
    Assistant queries/day, and no more;
  * the published catalogue is untouched: still free / standard / pro, still
    $0 / $30 / $100, and the public pricing page still shows three plans;
  * every OTHER unknown key still fails closed (PR #72's invariant);
  * the app's own account read path reports the free tier for such an account.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from api.plans import CONFIG_FILE_PATH, build_plan_catalog, plans_config
from api.quota_manager import QuotaManager


CATALOG_PATH = Path(CONFIG_FILE_PATH)


def _catalog() -> dict:
    with open(CATALOG_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _catalog_plans() -> dict:
    return _catalog().get("plans", {})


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


class TestPremiumResolvesToTheFreeTier:
    """`premium` is an alias, not a tier: it resolves to the free plan."""

    def test_premium_resolves_to_the_free_plan_entry(self):
        assert plans_config.get_plan("premium") == _catalog_plans()["free"]

    def test_premium_is_not_the_fail_closed_empty_plan(self):
        assert plans_config.get_plan("premium") != {"permissions": [], "quotas": {}}

    def test_premium_grants_exactly_the_free_permissions(self):
        assert plans_config.get_plan("premium")["permissions"] == (
            _catalog_plans()["free"]["permissions"]
        )
        assert "run_backtest" in plans_config.get_plan("premium")["permissions"]
        assert "use_ai_assistant" in plans_config.get_plan("premium")["permissions"]

    def test_premium_grants_exactly_the_free_quotas(self):
        quotas = plans_config.get_plan("premium")["quotas"]

        assert quotas == _catalog_plans()["free"]["quotas"]
        assert quotas["run_vector_backtest_per_day"] == 20
        assert quotas["use_ai_assistant_per_day"] == 10

    def test_premium_carries_exactly_the_free_limits(self):
        assert plans_config.get_plan("premium")["limits"] == (
            _catalog_plans()["free"]["limits"]
        )

    def test_the_alias_table_holds_only_premium_to_free(self):
        assert _catalog().get("plan_aliases") == {"premium": "free"}


class TestAPremiumAccountIsNeitherDeniedNorUnlimited:
    """The whole point: the account is usable, and it is free-sized."""

    async def test_a_premium_user_may_use_the_ai_assistant(self):
        redis_client = SimpleNamespace(
            get=AsyncMock(return_value=None),
            incr=AsyncMock(return_value=1),
            expire=AsyncMock(return_value=True),
        )
        qm = _quota_manager("premium", redis_client=redis_client)

        assert await qm.check_and_consume("use_ai_assistant") is True
        redis_client.incr.assert_awaited_once()

    async def test_a_premium_user_may_run_a_vector_backtest(self):
        redis_client = SimpleNamespace(
            get=AsyncMock(return_value=None),
            incr=AsyncMock(return_value=1),
            expire=AsyncMock(return_value=True),
        )
        qm = _quota_manager("premium", redis_client=redis_client)

        assert await qm.check_and_consume("run_vector_backtest") is True

    async def test_a_premium_user_is_still_throttled_by_the_free_quota(self):
        # free allows 20 vector backtests per day; the 21st is denied.
        redis_client = SimpleNamespace(
            get=AsyncMock(return_value="20"),
            incr=AsyncMock(return_value=21),
            expire=AsyncMock(return_value=True),
        )
        qm = _quota_manager("premium", redis_client=redis_client)

        assert await qm.check_and_consume("run_vector_backtest") is False
        redis_client.incr.assert_not_awaited()

    async def test_a_premium_user_is_not_unlimited(self):
        quotas = plans_config.get_plan("premium")["quotas"]

        assert quotas["run_vector_backtest_per_day"] == 20
        assert quotas["use_ai_assistant_per_day"] == 10
        assert -1 not in quotas.values()

    async def test_a_premium_user_is_denied_what_free_denies(self):
        # `train_model_per_month` is 0 on the free tier, so it is refused --
        # an alias is not a grant.
        qm = _quota_manager("premium")

        assert await qm.check_and_consume("train_model") is False


class TestThePublishedCatalogueIsUnchanged:
    """An alias adds no tier, no price and no published plan."""

    def test_the_catalogue_still_holds_exactly_three_plans(self):
        assert set(_catalog_plans()) == {"free", "standard", "pro"}
        assert set(plans_config.get_all_plans()) == {"free", "standard", "pro"}

    def test_the_prices_are_unchanged(self):
        assert plans_config.get_effective_plan_price("free") == 0.0
        assert plans_config.get_effective_plan_price("standard") == 30.0
        assert plans_config.get_effective_plan_price("pro") == 100.0

    def test_the_public_catalog_is_unchanged(self):
        catalog = build_plan_catalog()

        assert [p["key"] for p in catalog["plans"]] == ["free", "standard", "pro"]
        assert [p["price_usd"] for p in catalog["plans"]] == [0.0, 30.0, 100.0]

    def test_a_premium_key_is_not_for_sale(self):
        # An alias is not a purchasable plan: it is not in the catalogue, so
        # the signup/purchase paths still reject it.
        assert "premium" not in plans_config.get_all_plans()
        assert plans_config.get_effective_plan_price("premium") == 0.0


class TestTheAliasIsNotAPurchasableTier:
    """An alias resolves entitlements. It must never become something to buy."""

    async def test_a_premium_payment_is_refused(self):
        from fastapi import HTTPException

        from api import schemas
        from api.routes.payments import create_payment

        request = schemas.CreatePaymentRequest(plan_name="premium")
        user = SimpleNamespace(id=11, plan="free")

        with pytest.raises(HTTPException) as exc:
            await create_payment(request=request, db=object(), current_user=user)

        assert exc.value.status_code == 400

    async def test_a_premium_payment_is_refused_before_any_payment_is_created(
        self, mocker
    ):
        from fastapi import HTTPException

        from api import schemas
        from api.routes.payments import create_payment

        create = mocker.patch(
            "api.routes.payments.crud.create_payment", new_callable=AsyncMock
        )
        request = schemas.CreatePaymentRequest(plan_name="premium")
        user = SimpleNamespace(id=11, plan="free")

        with pytest.raises(HTTPException) as exc:
            await create_payment(request=request, db=object(), current_user=user)

        assert exc.value.status_code == 400
        create.assert_not_awaited()

    def test_the_signup_path_refuses_a_premium_plan(self):
        # api/routes/auth.py:417 admits a signup plan only if it is in the
        # published catalogue, and `premium` is not.
        assert "premium" not in plans_config.get_all_plans()


class TestOtherUnknownKeysStillFailClosed:
    """PR #72's invariant survives: only `premium` is aliased."""

    def test_another_unknown_key_still_resolves_to_nothing(self):
        assert plans_config.get_plan("enterprise") == {"permissions": [], "quotas": {}}

    async def test_another_unknown_key_is_still_denied(self):
        qm = _quota_manager("enterprise")

        for feature in ("use_ai_assistant", "run_vector_backtest", "train_model"):
            assert await qm.check_and_consume(feature) is False, feature


class TestTheEffectivePlanKey:
    """What the app reports is the tier the customer is actually on."""

    def test_premium_resolves_to_the_free_key(self):
        assert plans_config.get_effective_plan_key("premium") == "free"

    def test_a_catalogue_key_resolves_to_itself(self):
        for key in ("free", "standard", "pro"):
            assert plans_config.get_effective_plan_key(key) == key

    def test_an_unknown_key_resolves_to_the_unknown_tier(self):
        # The tier reported must be the tier that is APPLIED. An unknown key
        # applies the fail-closed tier (no permissions, no quotas), so it is
        # reported as the unknown tier -- never as the raw key, which is not
        # a tier at all and would tell the customer one thing while the
        # enforcement path grants them another.
        assert plans_config.get_effective_plan_key("enterprise") == "unknown"


class TestTheAccountReadPath:
    """The app's own read path, not just the config."""

    async def test_the_account_status_reports_the_free_tier_for_a_premium_account(
        self, mocker
    ):
        from api.routes.account import get_account_status

        mocker.patch(
            "api.routes.account.crud.get_user_bonuses",
            new_callable=AsyncMock,
            return_value=[],
        )
        redis_client = SimpleNamespace(get=AsyncMock(return_value=None))
        user = SimpleNamespace(id=11, plan="premium", plan_expires_at=None)

        response = await get_account_status(
            current_user=user, redis_client=redis_client, db=object()
        )
        data = response.data

        assert data.plan_name == "free"

        limits = {quota.name: quota.limit for quota in data.quotas}
        assert limits["run_vector_backtest_per_day"] == 20
        assert limits["use_ai_assistant_per_day"] == 10
        assert all(limit != -1 for limit in limits.values()), "must not be unlimited"
        assert set(limits) == set(_catalog_plans()["free"]["quotas"])

    async def test_the_account_status_of_a_real_free_account_is_identical(
        self, mocker
    ):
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

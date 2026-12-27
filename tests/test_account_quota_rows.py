# tests/test_account_quota_rows.py
"""A customer must not be shown a quota their own tier forbids.

THE DEFECT THIS PINS
--------------------
`GET /api/v1/account/status` publishes one row per quota of the customer's
tier, and BOTH clients read that one payload:

  * the web Account page -- frontend/src/pages/Account.tsx:243-261 renders
    `accountStatus.quotas` as "label -- used / limit" plus a progress bar;
  * the PWA profile screen -- pwa/screens/ProfileScreen.tsx:519-526 renders
    the same rows.

A quota whose limit is 0 is FORBIDDEN on that tier, not "you may use none of
them":

  * api/quota_manager.py:89-90 -- `if limit == 0: return False  # Feature is
    forbidden`;
  * api/dependencies.py:110 -- `current_usage >= limit` is true on the very
    first request, so the first call is already answered with a 429.

So the row "Portfolio backtests per day -- 0 / 0" on the account page of a
Standard or Professional customer advertised a capability that customer can
never use -- the same defect as the portfolio backtest advertisement the
owner took down on 2026-11-04 (vault section 27) -- and it renders a NaN
progress bar, because (used / limit) * 100 is NaN when the limit is 0.

WHAT THIS TEST DOES
-------------------
It pins three things:

  (a) a row whose limit is 0 is NOT published, on any tier;
  (b) a row whose limit is NOT 0 still is, with its used / limit / period
      intact, and the counter buckets it is counted in are unchanged;
  (c) the ENTITLEMENT behind all of this is untouched: api/plans_config.yml
      is byte-identical to the deployed commit, the run_portfolio_backtest
      permission is still granted to the paid tiers, the portfolio quota is
      still 0 on every tier, and the public catalogue still publishes no
      portfolio backtest label.

WHERE THE RULE LIVES
--------------------
The rows are built by `build_quota_rows()` in api/plans.py, which the account
route calls. It lives there so ONE decision serves both clients, and so this
file can test the rule without the web stack: it imports nothing but yaml.
"""
import asyncio
import hashlib
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from api.plans import build_plan_catalog, build_quota_rows, plans_config

REPO_ROOT = Path(__file__).resolve().parents[1]
PLANS_CONFIG = REPO_ROOT / "api" / "plans_config.yml"
ACCOUNT_ROUTE = REPO_ROOT / "api" / "routes" / "account.py"

# The deployed build the entitlement is pinned to.
DEPLOYED_COMMIT = "c599731"

# The sha256 of api/plans_config.yml AS COMMITTED at that commit
# (`git cat-file blob c599731:api/plans_config.yml`). The line endings are
# normalised before the hash is taken, because git's `* text=auto` (see
# .gitattributes) checks the file out as CRLF on Windows and as LF in CI: it
# is the same content either way, and this is the hash of that content.
DEPLOYED_PLANS_CONFIG_SHA256 = (
    "a1283b9757b2d835e650ea73eb76f97338ddd24e41bfac3feeef558bf4a77932"
)

# The quota and the permission of the feature the owner took off sale.
PORTFOLIO_QUOTA = "run_portfolio_backtest_per_day"
PORTFOLIO_PERMISSION = "run_portfolio_backtest"

# Every tier the catalogue sells.
TIERS = ("free", "standard", "pro")

# A Saturday, so the week bucket is the Monday before it.
NOW = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
DAY_BUCKET = "2026-12-26"
WEEK_BUCKET = "2026-12-21"
MONTH_BUCKET = "2026-12"


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def _rows(quotas, counter=None, now=NOW):
    """The published rows for a set of quotas, and what they were counted in.

    `counter` answers a usage lookup: {(quota_key, bucket): used}.
    """
    asked: list[tuple[str, str]] = []

    async def usage_lookup(quota_key: str, bucket: str) -> int:
        asked.append((quota_key, bucket))
        return int((counter or {}).get((quota_key, bucket), 0))

    rows = asyncio.run(
        build_quota_rows(quotas, now=now, usage_lookup=usage_lookup)
    )
    return rows, asked


def _published(quotas) -> list[tuple[str, int, str]]:
    """The published rows as (name, limit, period)."""
    return [(row["name"], row["limit"], row["period"]) for row in _rows(quotas)[0]]


def _git_blob(rev: str) -> bytes | None:
    """The bytes of a git object, or None when it is not in this checkout."""
    try:
        proc = subprocess.run(
            ["git", "cat-file", "blob", rev],
            cwd=REPO_ROOT,
            capture_output=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


# --------------------------------------------------------------------------
# (a) a zero-limit row is not published
# --------------------------------------------------------------------------
class TestAZeroLimitQuotaRowIsNotPublished:
    def test_no_tier_publishes_a_row_with_a_zero_limit(self):
        """A limit of 0 is FORBIDDEN on that tier, so it is not a row."""
        for tier in TIERS:
            quotas = plans_config.get_plan(tier).get("quotas", {})
            for row in _rows(quotas)[0]:
                assert row["limit"] != 0, (
                    f"the {tier} tier publishes {row['name']} with the limit 0: "
                    "a limit of 0 means the feature is forbidden on that tier "
                    "(api/quota_manager.py:89-90), so the row advertises a "
                    "capability the customer can never use"
                )

    def test_the_portfolio_backtest_row_is_gone_from_every_tier(self):
        """The row that started this: "Portfolio backtests per day -- 0 / 0"."""
        for tier in TIERS:
            quotas = plans_config.get_plan(tier).get("quotas", {})
            names = [row["name"] for row in _rows(quotas)[0]]
            assert PORTFOLIO_QUOTA not in names, (
                f"the {tier} tier still publishes the {PORTFOLIO_QUOTA} row"
            )

    def test_the_free_tier_publishes_exactly_its_two_meters(self):
        quotas = plans_config.get_plan("free").get("quotas", {})
        assert _published(quotas) == [
            ("run_vector_backtest_per_day", 20, "day"),
            ("use_ai_assistant_per_day", 10, "day"),
        ]

    def test_the_standard_tier_publishes_exactly_its_two_meters(self):
        quotas = plans_config.get_plan("standard").get("quotas", {})
        assert _published(quotas) == [
            ("run_vector_backtest_per_day", 50, "day"),
            ("use_ai_assistant_per_day", 20, "day"),
        ]

    def test_the_professional_tier_publishes_its_seven_meters(self):
        quotas = plans_config.get_plan("pro").get("quotas", {})
        assert _published(quotas) == [
            ("run_vector_backtest_per_day", -1, "day"),
            ("run_kline_backtest_per_day", -1, "day"),
            ("use_ai_assistant_per_day", 50, "day"),
            ("run_optimization_per_month", 50, "month"),
            ("run_genetic_search_per_month", 10, "month"),
            ("generate_dataset_per_month", 30, "month"),
            ("train_model_per_month", 15, "month"),
        ]

    def test_a_quota_raised_above_zero_is_published_again(self):
        """The rule is about the VALUE, not about the feature.

        When the portfolio backtest ships with a real allowance, its row has
        to come back -- the fix must not have blacklisted the key.
        """
        rows, _ = _rows({PORTFOLIO_QUOTA: 5})
        assert rows == [
            {"name": PORTFOLIO_QUOTA, "used": 0, "limit": 5, "period": "day"}
        ]

    def test_a_quota_without_a_period_is_not_published(self):
        """Unchanged from before: only quotas with a period are counted."""
        assert _rows({"some_bonus": 3})[0] == []

    def test_the_account_route_publishes_the_rows_this_builder_builds(self):
        """The rule has to be the seam, not a copy of it.

        A grep is a weak check, but it is the one that catches the failure
        this file exists for: the route building its own rows again, with
        the zero-limit row back.
        """
        source = ACCOUNT_ROUTE.read_text(encoding="utf-8")
        assert "build_quota_rows" in source, (
            "the account route no longer publishes the rows built by "
            "api/plans.py build_quota_rows()"
        )
        assert "quotas_config.items()" not in source, (
            "the account route builds its own quota rows again, so the "
            "zero-limit rule is not the seam any more"
        )


# --------------------------------------------------------------------------
# (b) a non-zero row is still published, with used / limit / period intact
# --------------------------------------------------------------------------
class TestANonZeroQuotaRowIsStillPublished:
    def test_the_free_tier_keeps_its_vector_and_ai_meters(self):
        quotas = plans_config.get_plan("free").get("quotas", {})
        rows, asked = _rows(
            quotas, counter={("run_vector_backtest_per_day", DAY_BUCKET): 7}
        )
        assert rows == [
            {
                "name": "run_vector_backtest_per_day",
                "used": 7,
                "limit": 20,
                "period": "day",
            },
            {
                "name": "use_ai_assistant_per_day",
                "used": 0,
                "limit": 10,
                "period": "day",
            },
        ]
        assert asked == [
            ("run_vector_backtest_per_day", DAY_BUCKET),
            ("use_ai_assistant_per_day", DAY_BUCKET),
        ]

    def test_the_professional_tier_keeps_its_unlimited_meters(self):
        """A limit of -1 means UNLIMITED: it is not a zero and it stays."""
        quotas = plans_config.get_plan("pro").get("quotas", {})
        rows, _ = _rows(quotas)
        unlimited = [row for row in rows if row["limit"] == -1]
        assert [row["name"] for row in unlimited] == [
            "run_vector_backtest_per_day",
            "run_kline_backtest_per_day",
        ]

    def test_the_counter_buckets_are_unchanged(self):
        """Day, week and month counters reset on the same boundaries."""
        rows, asked = _rows({"a_per_day": 1, "b_per_week": 2, "c_per_month": 3})
        assert asked == [
            ("a_per_day", DAY_BUCKET),
            ("b_per_week", WEEK_BUCKET),
            ("c_per_month", MONTH_BUCKET),
        ]
        assert [row["period"] for row in rows] == ["day", "week", "month"]

    def test_a_zero_limit_row_is_not_counted_at_all(self):
        """A hidden row must not cost a counter read either."""
        rows, asked = _rows({PORTFOLIO_QUOTA: 0, "run_vector_backtest_per_day": 20})
        assert asked == [("run_vector_backtest_per_day", DAY_BUCKET)]
        assert [row["name"] for row in rows] == ["run_vector_backtest_per_day"]


# --------------------------------------------------------------------------
# (c) the entitlement is untouched
# --------------------------------------------------------------------------
class TestTheEntitlementIsUntouched:
    def test_the_plan_config_is_byte_identical_to_the_deployed_commit(self):
        """The file the deployed build runs on, unchanged."""
        raw = PLANS_CONFIG.read_bytes()
        digest = hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest()
        assert digest == DEPLOYED_PLANS_CONFIG_SHA256, (
            "api/plans_config.yml changed: only what is PUBLISHED may change, "
            "not a price, a plan, a permission, a quota or an entitlement"
        )

    def test_the_plan_config_is_the_same_blob_git_has(self):
        """The same check against git itself, where the history is there."""
        blob = _git_blob(f"{DEPLOYED_COMMIT}:api/plans_config.yml")
        if blob is None:
            pytest.skip(
                "this checkout does not carry the deployed commit "
                "(CI checks out shallow)"
            )
        assert blob == PLANS_CONFIG.read_bytes().replace(b"\r\n", b"\n")

    def test_the_portfolio_permission_is_still_granted_to_the_paid_tiers(self):
        """The entitlement stays exactly as it is: only the ADVERTISEMENT goes."""
        for tier, holds in (("free", False), ("standard", True), ("pro", True)):
            permissions = plans_config.get_plan(tier).get("permissions", [])
            assert (PORTFOLIO_PERMISSION in permissions) is holds, (
                f"the {tier} tier "
                f"{'holds' if holds else 'does not hold'} the "
                f"{PORTFOLIO_PERMISSION} permission: only what is PUBLISHED "
                "may change, the entitlement stays as it is"
            )

    def test_the_portfolio_quota_is_still_zero_on_every_tier(self):
        for tier in TIERS:
            quotas = plans_config.get_plan(tier).get("quotas", {})
            assert quotas[PORTFOLIO_QUOTA] == 0, (
                f"{tier}.{PORTFOLIO_QUOTA} is "
                f"{quotas[PORTFOLIO_QUOTA]}: the quota stays 0 on every tier, "
                "only the row that shows it is gone"
            )

    def test_the_catalogue_still_publishes_no_portfolio_backtest_label(self):
        """The public catalogue stays quiet about the feature (PR #81)."""
        labels = [
            entitlement["label"]
            for plan in build_plan_catalog()["plans"]
            for entitlement in plan["entitlements"]
        ]
        offenders = [label for label in labels if "portfolio backtest" in label.lower()]
        assert offenders == [], (
            f"the catalogue publishes {offenders}: the feature is not built, "
            "so it must not be named on any tier"
        )

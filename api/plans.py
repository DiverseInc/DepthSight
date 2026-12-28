# api/plans.py
import copy
import logging
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

# What a plan key that is NOT in the catalogue resolves to.
#
# Fail CLOSED: no permissions and no quotas. This dict deliberately has exactly
# the same keys it has always had, so every existing caller keeps working --
# `api/routes/payments.py` still answers 400 for an unknown plan because
# `active` is absent. What used to make this fail OPEN was downstream:
# `QuotaManager` read an undefined quota key as "unlimited". That is fixed in
# `api/quota_manager.py`; do not re-introduce an implicit unlimited here.
_UNKNOWN_PLAN: dict = {"permissions": [], "quotas": {}}

# The tier REPORTED for a plan key that resolves to NOTHING.
#
# `get_effective_plan_key()` must report the tier `get_plan()` actually
# applies. A key that is in no catalogue -- an unknown key, or an alias whose
# target is not in the catalogue -- applies the fail-closed plan above, so it
# is reported as this tier and NEVER as the raw key. The raw key is not a
# tier: reporting it tells the customer one thing ("premium") while the
# enforcement path grants them another (no permissions, no quotas), which is
# the read-path lie this tier exists to prevent.
#
# It is not a catalogue entry, so it can never be bought (api/routes/
# payments.py refuses any key that is not a published tier) and it can never
# be granted: `get_plan()` below refuses it even if a plan is ever published
# under this name.
_UNKNOWN_PLAN_KEY = "unknown"

# --- Emergency catalogue ---------------------------------------------------
#
# If api/plans_config.yml cannot be read or parsed, the catalogue used to stay
# EMPTY. An empty catalogue is a fail-OPEN: get_plan() then answers every plan
# key with {"permissions": [], "quotas": {}}, and an undefined quota is
# UNLIMITED (api/quota_manager.py:64-91 returns None, which check_and_consume
# treats as "unlimited"; api/dependencies.py:99-102 lets a None limit straight
# through). One unreadable config file would therefore have handed EVERY user
# unlimited quota.
#
# So a load failure now serves this hardcoded catalogue, which mirrors the
# FREE plan in api/plans_config.yml and grants nothing above it. It is a floor
# used only while the config cannot be read -- the site stays up and nobody
# gets more than the free tier.
#
# tests/test_plan_catalogue_load_failure.py pins every value below against the
# real api/plans_config.yml, so this copy cannot drift into granting more than
# the free tier without a test going red.
_MISSING = object()

_FALLBACK_FREE_PLAN = {
    "name": "Free",
    "price_usd": 0,
    "active": True,
    "description": "Basic capabilities and standard strategy blocks.",
    "permissions": [
        "view_dashboard",
        "run_backtest",
        "view_strategies",
        "use_ai_assistant",
    ],
    "allowed_symbols": [
        "0GUSDT",
        "ADAUSDT",
        "AIAUSDT",
        "AVNTUSDT",
        "BTCUSDT",
        "COAIUSDT",
        "DASHUSDT",
        "DOGEUSDT",
        "ETHUSDT",
        "EVAAUSDT",
        "FARTCOINUSDT",
        "HIFIUSDT",
        "HYPEUSDT",
        "IPUSDT",
        "JELLYJELLYUSDT",
        "LINKUSDT",
        "MYXUSDT",
        "PUMPUSDT",
        "SOLUSDT",
        "SOONUSDT",
        "TRUTHUSDT",
    ],
    "quotas": {
        "run_vector_backtest_per_day": 20,
        "run_kline_backtest_per_day": 0,
        "use_ai_assistant_per_day": 10,
        "run_portfolio_backtest_per_day": 0,
        "run_optimization_per_month": 0,
        "run_genetic_search_per_month": 0,
        "generate_dataset_per_month": 0,
        "train_model_per_month": 0,
    },
    "limits": {
        "allow_real_trading": False,
        "max_live_strategies": 0,
        "allow_intracandle_triggers": False,
        "max_backtest_duration_days": 90,
        "celery_task_priority": 9,
        "max_concurrent_tasks": 1,
        "allow_free_bybit_trading": True,
        "max_free_bybit_live_strategies": 5,
    },
}

# Without these, a degraded process would read every strategy block as
# unrestricted (api/dependencies.py:183-190) -- PRO blocks included, which is
# more than the free tier grants.
_FALLBACK_BLOCK_RESTRICTIONS = {
    "pro_only": [
        "btc_state_filter",
        "correlation",
        "open_interest",
        "tape_condition",
        "order_book_zone_condition",
        "l2_microstructure",
        "conditional_exit",
    ],
    "kline_only": [
        "senior_tf_confluence",
        "tape_condition",
        "tape_analysis",
        "order_book_zone_condition",
        "order_book_zone",
        "l2_microstructure",
        "l2_microstructure_check",
        "trailing_stop",
        "conditional_exit",
    ],
}


def _degraded_plan_for_unknown_key() -> dict:
    """What an unrecognised plan key is worth while the catalogue is unreadable.

    The free tier's grants and nothing more -- never the empty plan, whose
    undefined quotas read as UNLIMITED. `active: False` keeps
    api/routes/payments.py:93 from selling a paid tier at the $0 an unknown key
    prices at (get_effective_plan_price).
    """
    plan = copy.deepcopy(_FALLBACK_FREE_PLAN)
    plan["active"] = False
    return plan


class PlansConfig:
    def __init__(self, config_path: Path):
        self._config_path = Path(config_path)
        self._plans = {}
        self._plan_aliases = {}
        self._billing = {}
        self._referral_program = {}
        self._affiliate_program = {}
        self._block_restrictions = {}
        self._registration_trial = {}
        self._last_mtime_ns = -1
        self._degraded = False
        self._load_config(force=True)

    def _get_config_mtime_ns(self) -> int:
        return self._config_path.stat().st_mtime_ns

    def _load_config(self, force: bool = False) -> None:
        try:
            current_mtime_ns = self._get_config_mtime_ns()
            if not force and current_mtime_ns == self._last_mtime_ns:
                return

            with open(self._config_path, "r", encoding="utf-8") as f:
                config = yaml.safe_load(f) or {}

            self._plans = config.get("plans", {})
            self._plan_aliases = self._read_plan_aliases(config)
            self._billing = config.get("billing", {})
            self._referral_program = config.get("referral_program", {})
            self._affiliate_program = config.get("affiliate_program", {})
            self._block_restrictions = config.get("block_restrictions", {})
            self._registration_trial = config.get("registration_trial", {})
            self._last_mtime_ns = current_mtime_ns
            self._degraded = False

            if self._plans:
                logger.info(
                    f"Successfully loaded {len(self._plans)} plans from {self._config_path}"
                )
            else:
                logger.warning(
                    f"Plans config file loaded from {self._config_path}, but no plans were found inside."
                )

            if self._referral_program:
                logger.info(
                    f"Successfully loaded referral program config from {self._config_path}"
                )
            else:
                logger.warning(
                    f"Referral program config not found in {self._config_path}."
                )
        except FileNotFoundError:
            logger.error(
                f"FATAL: Plans config file not found at path: {self._config_path}"
            )
            self._enter_degraded_mode("plans config file not found")
        except Exception as e:
            logger.error(
                f"Error loading or parsing plans config file: {e}", exc_info=True
            )
            self._enter_degraded_mode(f"plans config could not be loaded: {e!r}")

    def _enter_degraded_mode(self, reason: str) -> None:
        """Never serve an EMPTY plan catalogue.

        An empty catalogue is the fail-open described at the top of this
        module: every plan key resolves to {"permissions": [], "quotas": {}}
        and an undefined quota is UNLIMITED. So when the config cannot be read
        and there is no catalogue to fall back on, serve the hardcoded
        free-tier catalogue instead -- loudly.

        A catalogue that was already loaded successfully is KEPT: a transient
        read error on a reload must not downgrade paying customers.
        """
        if self._degraded:
            # Already serving the fallback; the caller has logged the error.
            return

        if self._plans:
            logger.error(
                "PLANS CATALOGUE RELOAD FAILED (%s). Keeping the last "
                "successfully loaded catalogue from %s -- no plan changes.",
                reason,
                self._config_path,
            )
            return

        self._plans = {"free": copy.deepcopy(_FALLBACK_FREE_PLAN)}
        self._block_restrictions = copy.deepcopy(_FALLBACK_BLOCK_RESTRICTIONS)
        self._degraded = True
        logger.error(
            "PLANS CATALOGUE DEGRADED (%s): %s could not be read, so the "
            "hardcoded FREE-tier catalogue is now in use. Every plan resolves "
            "to the free tier, nothing is unlimited, and no paid plan can be "
            "purchased until the config loads again. NO user receives more "
            "than the free tier.",
            reason,
            self._config_path,
        )

    def _reload_if_changed(self) -> None:
        self._load_config(force=False)

    def _read_plan_aliases(self, config: dict) -> dict:
        """The plan-key aliases declared in the config file.

        A malformed alias table is ignored rather than fatal: an alias that
        cannot be read must not take the catalogue down with it.
        """
        raw = config.get("plan_aliases", {}) or {}
        if not isinstance(raw, dict):
            logger.warning(
                "plan_aliases in %s is not a mapping; ignoring it.",
                self._config_path,
            )
            return {}
        return {str(key): str(value) for key, value in raw.items()}

    def get_plan(self, plan_name: str) -> dict:
        self._reload_if_changed()
        # The unknown tier is never a catalogue entry: a plan published under
        # that name must not turn the fail-closed tier into a grant.
        plan = (
            _MISSING
            if plan_name == _UNKNOWN_PLAN_KEY
            else self._plans.get(plan_name, _MISSING)
        )
        if plan is not _MISSING:
            return plan
        # An ALIASED key is not a tier of its own: it resolves to the tier it
        # points at (`premium` -> `free`). Without this map, a key that is in
        # no catalogue fell through to the fail-closed branch below, and since
        # PR #72 that denies every quota-gated feature to the accounts that
        # carry it.
        alias_target = self._plan_aliases.get(plan_name)
        if alias_target is not None:
            aliased_plan = self._plans.get(alias_target, _MISSING)
            if aliased_plan is not _MISSING:
                logger.info(
                    "Plan key '%s' is aliased to '%s' and resolves to that plan.",
                    plan_name,
                    alias_target,
                )
                return aliased_plan
            logger.warning(
                "Plan key '%s' is aliased to '%s', which is not in the "
                "catalogue. Resolving to no permissions and no quotas.",
                plan_name,
                alias_target,
            )
        if self._degraded:
            # The catalogue could not be read, so this key is unknown AND we
            # cannot know what it is worth. Grant the free tier, never the
            # empty plan -- an undefined quota is UNLIMITED.
            return _degraded_plan_for_unknown_key()
        # An unknown plan key is a data problem, not a grant. Log it so the
        # operator can see it, and hand back the fail-closed fallback.
        logger.warning(
            "Unknown plan key '%s' requested from %s. Resolving to no "
            "permissions and no quotas.",
            plan_name,
            self._config_path,
        )
        # A deep copy, so a caller cannot mutate the shared fallback.
        return copy.deepcopy(_UNKNOWN_PLAN)

    def get_all_plans(self) -> dict:
        self._reload_if_changed()
        return self._plans

    def get_effective_plan_key(self, plan_name: str) -> str:
        """The catalogue key a plan name really resolves to.

        An aliased key (`premium` -> `free`) resolves to the tier it points at,
        so the app reports the tier the customer is actually on rather than a
        key that is not a published tier at all.

        A key that resolves to NOTHING -- an unknown key, or an alias whose
        target is not in the catalogue -- reports the unknown tier
        (`_UNKNOWN_PLAN_KEY`) and never the raw key. The raw key is not a
        tier: the account read path would report it as one while the
        enforcement path grants that account nothing, and the customer is told
        one thing and given another.

        While the catalogue is unreadable every key applies the free tier, so
        every key reports the free tier.
        """
        self._reload_if_changed()
        if plan_name in self._plans:
            return plan_name
        alias_target = self._plan_aliases.get(plan_name)
        if alias_target is not None:
            if alias_target in self._plans:
                return alias_target
            # A DANGLING alias: get_plan() falls through to the fail-closed
            # unknown tier for this key, so report that tier -- not the raw
            # alias key, which grants nothing.
            logger.warning(
                "Plan key '%s' is aliased to '%s', which is not in the "
                "catalogue. Reporting the unknown tier.",
                plan_name,
                alias_target,
            )
            return _UNKNOWN_PLAN_KEY
        if self._degraded:
            # The catalogue could not be read, so every key applies the free
            # tier (see _enter_degraded_mode). Report the tier that is
            # applied, not the raw key.
            return "free"
        return _UNKNOWN_PLAN_KEY

    def get_billing_config(self) -> dict:
        self._reload_if_changed()
        return self._billing

    def get_billing_mode(self) -> str:
        self._reload_if_changed()
        mode = str(self._billing.get("mode", "monthly")).lower()
        return mode if mode in {"monthly", "lifetime"} else "monthly"

    def get_plan_billing(self, plan_name: str, mode: str | None = None) -> dict:
        self._reload_if_changed()
        selected_mode = mode or self.get_billing_mode()
        plan = self._plans.get(plan_name, {})
        return plan.get("billing", {}).get(selected_mode, {})

    def get_effective_plan_price(self, plan_name: str) -> float:
        self._reload_if_changed()
        mode_billing = self.get_plan_billing(plan_name)
        plan = self._plans.get(plan_name, {})
        return float(mode_billing.get("price_usd", plan.get("price_usd", 0)))

    def get_lifetime_reservation_ttl_seconds(self) -> int:
        self._reload_if_changed()
        lifetime_config = self._billing.get("lifetime", {})
        return int(lifetime_config.get("reservation_ttl_seconds", 900))

    def get_referral_bonus_config(self) -> dict:
        self._reload_if_changed()
        return self._referral_program

    def get_affiliate_config(self) -> dict:
        self._reload_if_changed()
        return self._affiliate_program

    def get_block_restrictions(self) -> dict:
        self._reload_if_changed()
        return self._block_restrictions

    def get_registration_trial_config(self) -> dict:
        self._reload_if_changed()
        config = self._registration_trial or {}

        try:
            days = int(config.get("days", 0))
        except (TypeError, ValueError):
            # Fail CLOSED. A malformed value used to fall back to 7 days,
            # which silently granted a paid trial nobody promised. A trial is
            # free product: if the number cannot be read, there is no trial.
            logger.warning(
                "Invalid registration_trial.days value in %s. Treating it as 0 "
                "(no trial).",
                self._config_path,
            )
            days = 0

        return {
            "enabled": bool(config.get("enabled", False)),
            "plan": str(config.get("plan", "standard") or "standard"),
            "days": max(days, 0),
        }


CONFIG_FILE_PATH = Path(__file__).parent / "plans_config.yml"

plans_config = PlansConfig(CONFIG_FILE_PATH)


# --- Public plan catalog ---------------------------------------------------
#
# The marketing pricing page and the in-app billing page MUST never disagree
# about what a tier contains. Both are served from this one builder, which
# reads plans_config.yml, so there is exactly one source of truth and a tier
# cannot drift away from what the backend actually grants.
#
# Everything the page shows about a tier is DERIVED from the machine-readable
# `quotas`, `permissions` and `limits` in plans_config.yml -- never from the
# free-text `features` copy, which is written by hand and can (and did) drift.

# quota key -> (subject, period) used to build the entitlement sentence.
_QUOTA_ENTITLEMENTS = (
    ("run_vector_backtest_per_day", "backtest", "day"),
    ("run_kline_backtest_per_day", "kline backtest", "day"),
    ("use_ai_assistant_per_day", "AI Assistant query", "day"),
    ("run_portfolio_backtest_per_day", "portfolio backtest", "day"),
    ("run_optimization_per_month", "optimization run", "month"),
    ("run_genetic_search_per_month", "genetic search", "month"),
    ("generate_dataset_per_month", "dataset generation", "month"),
    ("train_model_per_month", "model training", "month"),
)

# permission -> what the customer calls that capability.
_PERMISSION_LABELS = {
    "run_backtest": "Strategy backtesting",
    "run_portfolio_backtest": "Portfolio backtesting",
    "run_optimization": "Strategy optimization",
    "run_genetic_search": "Genetic strategy search",
    "run_simulation": "Portfolio simulation",
    "generate_dataset": "Dataset generation",
    "train_model": "ML Model Laboratory",
    "save_strategy_config": "Saved strategies",
    "use_ai_assistant": "AI Assistant",
}

# Plans that are allowed to use the `pro_only` strategy blocks.
# Mirrors api/ai_assistant.py and api/dependencies.py.
_PRO_BLOCK_PLANS = ("pro", "institutional")


def _pluralise(subject: str, count: int) -> str:
    if count == 1:
        return subject
    if subject.endswith("y"):
        return f"{subject[:-1]}ies"
    if subject.endswith(("ch", "sh", "s", "x")):
        return f"{subject}es"
    return f"{subject}s"


def _quota_sentence(subject: str, period: str, value: int) -> str:
    if value == -1:
        return f"Unlimited {subject}s"
    return f"{value} {_pluralise(subject, value)} per {period}"


def _duration_sentence(days: int) -> str:
    if days == -1:
        return "Unlimited backtest history"
    if days >= 365:
        years = days / 365
        if years == int(years):
            return f"{int(years)}-year backtest history"
        return f"{days}-day backtest history"
    return f"{days}-day backtest history"


def derive_entitlements(
    plan_key: str, plan_config: dict, all_plans: dict | None = None
) -> list[dict]:
    """Build the list of things this tier does and does not include.

    Returns a list of `{"code", "label", "included"}` entries. `included` is
    False for a capability the tier genuinely lacks -- the pricing page shows
    those under "Not included" rather than quietly omitting them.
    """
    quotas = plan_config.get("quotas", {}) or {}
    permissions = list(plan_config.get("permissions", []) or [])
    limits = plan_config.get("limits", {}) or {}
    all_plans = all_plans or {}

    entries: list[dict] = []

    # Quotas: what is included, and what another tier offers but this one does not.
    for quota_key, subject, period in _QUOTA_ENTITLEMENTS:
        value = quotas.get(quota_key, 0)
        code = quota_key.replace("_per_", "_")
        if value and value != -1:
            entries.append(
                {
                    "code": code,
                    "label": _quota_sentence(subject, period, int(value)),
                    "included": True,
                }
            )
        elif value == -1:
            entries.append(
                {"code": code, "label": _quota_sentence(subject, period, -1), "included": True}
            )
        else:
            offered_elsewhere = any(
                (other.get("quotas", {}) or {}).get(quota_key, 0) not in (0, None)
                for other in all_plans.values()
                if other is not plan_config
            )
            if offered_elsewhere:
                entries.append(
                    {
                        "code": code,
                        "label": f"{_pluralise(subject, 2).capitalize()}",
                        "included": False,
                    }
                )

    # Capabilities expressed as permissions.
    for permission, label in _PERMISSION_LABELS.items():
        code = f"permission_{permission}"
        if permission in permissions:
            if permission == "use_ai_assistant":
                # The AI Assistant quota is already shown above; don't repeat it.
                continue
            entries.append({"code": code, "label": label, "included": True})
        else:
            offered_elsewhere = any(
                permission in (other.get("permissions", []) or [])
                for other in all_plans.values()
            )
            if offered_elsewhere:
                entries.append({"code": code, "label": label, "included": False})

    # Live trading + how many strategies it allows.
    #
    # A tier can be allowed to trade live in two different ways, and the
    # catalog has to tell them apart:
    #
    #   * `allow_real_trading` -- live trading on every venue the platform
    #     routes to;
    #   * `allow_free_bybit_trading` -- live trading, but on Bybit ONLY. The
    #     enforcement is real: api/routes/strategies.py:541-549 answers any
    #     other venue with a 403, and api/depthsight_api.py:638-641 caps the
    #     tier at `max_free_bybit_live_strategies` live strategies.
    #
    # Before this branch existed, a Bybit-only tier was published as "Live
    # trading: not included", which is false -- and the public pricing page
    # renders the not-included entries under the heading "Not included"
    # (frontend/src/components/marketing/Pricing.tsx:104-119).
    if limits.get("allow_real_trading"):
        entries.append(
            {"code": "live_trading", "label": "Live trading on OKX, Binance, Bybit", "included": True}
        )
    elif limits.get("allow_free_bybit_trading"):
        entries.append(
            {"code": "live_trading", "label": "Live trading on Bybit", "included": True}
        )
    else:
        entries.append({"code": "live_trading", "label": "Live trading", "included": False})

    max_live = int(limits.get("max_live_strategies", 0) or 0)
    if max_live > 0:
        entries.append(
            {
                "code": "live_strategies",
                "label": f"{max_live} live trading strategies",
                "included": True,
            }
        )
    elif limits.get("allow_free_bybit_trading"):
        # The Bybit-only tier's own cap. The default is 1 because that is the
        # cap the enforcement uses when the limit is absent
        # (api/depthsight_api.py:641); the number is never written here.
        bybit_max_live = int(limits.get("max_free_bybit_live_strategies", 1) or 0)
        if bybit_max_live > 0:
            entries.append(
                {
                    "code": "live_strategies",
                    "label": f"{bybit_max_live} live trading strategies on Bybit",
                    "included": True,
                }
            )
        else:
            entries.append(
                {"code": "live_strategies", "label": "Live trading strategies", "included": False}
            )
    else:
        entries.append(
            {"code": "live_strategies", "label": "Live trading strategies", "included": False}
        )

    # Backtest history window.
    max_days = int(limits.get("max_backtest_duration_days", 0) or 0)
    if max_days > 0 or max_days == -1:
        entries.append(
            {
                "code": "history",
                "label": _duration_sentence(max_days),
                "included": True,
            }
        )

    # PRO strategy blocks.
    has_pro_blocks = plan_key in _PRO_BLOCK_PLANS
    entries.append(
        {
            "code": "pro_blocks",
            "label": "PRO blocks (Tape, Book, Open Interest)",
            "included": has_pro_blocks,
        }
    )

    # Standard strategy blocks are available on every tier.
    entries.append(
        {"code": "standard_blocks", "label": "Standard blocks (Logic, Indicators, Proximity)", "included": True}
    )

    # Paper trading: available wherever the plan can trade at all.
    entries.append(
        {
            "code": "paper_trading",
            "label": "Paper trading",
            "included": True,
        }
    )

    return entries


def build_plan_catalog(include_inactive: bool = False) -> dict:
    """Build the full plan catalog used by BOTH the pricing page and billing.

    Returns:
        {
          "plans": [ ... one entry per plan ... ],
          "trial": {"enabled", "days", "plan", "active"},
          "billing_mode": "monthly" | "lifetime",
        }

    `trial.active` is the important field: a registration trial only exists
    when it is enabled AND lasts more than zero days. The pricing page uses
    it to decide whether it may promise a trial at all.
    """
    all_plans = plans_config.get_all_plans()
    billing_mode = plans_config.get_billing_mode()
    trial_config = plans_config.get_registration_trial_config()

    plan_entries = []
    for key, config in all_plans.items():
        if not include_inactive and not config.get("active", False):
            continue

        plan_billing = config.get("billing", {}) or {}
        effective_price = plans_config.get_effective_plan_price(key)

        plan_entries.append(
            {
                "key": key,
                "name": config.get("name", "Unnamed Plan"),
                "description": config.get("description", ""),
                "price_usd": effective_price,
                "active": bool(config.get("active", False)),
                "billing_mode": billing_mode,
                "billing": {
                    "monthly": plan_billing.get("monthly", {}) or {},
                    "lifetime": plan_billing.get("lifetime", {}) or {},
                },
                # Kept for the in-app billing modal. The marketing page does NOT
                # use this copy -- it uses the derived entitlements below.
                "features": config.get("features", []) or [],
                "quotas": config.get("quotas", {}) or {},
                "permissions": config.get("permissions", []) or [],
                "limits": config.get("limits", {}) or {},
                "entitlements": derive_entitlements(key, config, all_plans),
            }
        )

    return {
        "plans": plan_entries,
        "trial": {
            "enabled": bool(trial_config.get("enabled", False)),
            "days": int(trial_config.get("days", 0) or 0),
            "plan": trial_config.get("plan"),
            # A trial with zero days is not a trial: the backend gives a new
            # account the `free` plan (see api/crud.py create_user).
            "active": bool(trial_config.get("enabled", False))
            and int(trial_config.get("days", 0) or 0) > 0,
        },
        "billing_mode": billing_mode,
    }

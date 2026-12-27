# api/rate_limit.py
#
# ONE limiter, ONE table of NAMED limits -- shared by every route that has one.
#
# WHY THIS EXISTS
# ---------------
# The limiter used to live in `api/depthsight_api.py`, and `api/routes/auth.py`
# carried its own `MockLimiter` instead of the real one. A `MockLimiter.limit()`
# returns the function unchanged, so EVERY route decorated with it ran with NO
# rate limit at all -- including the login route at `/api/v1/auth/token` and
# the register route at `/api/v1/register`.
#
# The real limiter cannot simply be imported from `api.depthsight_api` into
# `api.routes.auth`: `depthsight_api` imports `routes.auth` while it is still
# being imported, so a module-level `from ..depthsight_api import limiter`
# inside `routes/auth.py` would read a module that has not defined `limiter`
# yet. The limiter therefore lives HERE, in a module that neither of them
# imports, and both import it from here. There is exactly ONE limiter
# instance in the process, so there is exactly ONE bucket per (client, route)
# and one switch (`limiter.enabled`) that turns the whole thing on or off.
#
# The client key is `api.rate_limit_key.get_trusted_client_ip`: the REAL
# customer address, never a header the customer controls unless a trusted
# proxy asserted it. See that module for the details.

import os

from slowapi import Limiter

from .rate_limit_key import get_trusted_client_ip

# --- Where the counters live ----------------------------------------------
# Redis in production (so every worker counts against the same bucket), and
# in-memory in the test suite. The Redis connection details are read from the
# same source the API's own Redis clients use (`bot_module.config`); they are
# read again here because this module must not import `api.depthsight_api`
# (see the header).
try:
    from bot_module import config as bot_config
except ImportError:
    # Stub if run standalone
    class MockConfig:
        REDIS_HOST, REDIS_PORT, REDIS_DB = "localhost", 6379, 0

    bot_config = MockConfig()

REDIS_HOST = getattr(bot_config, "REDIS_HOST", "localhost")
REDIS_PORT = getattr(bot_config, "REDIS_PORT", 6379)
REDIS_USERNAME = getattr(bot_config, "REDIS_USERNAME", None)
REDIS_PASSWORD = getattr(bot_config, "REDIS_PASSWORD", None)

_redis_auth_str = ""
if REDIS_PASSWORD:
    _redis_auth_str = (
        f"{REDIS_USERNAME}:{REDIS_PASSWORD}@"
        if REDIS_USERNAME
        else f":{REDIS_PASSWORD}@"
    )
RATE_LIMIT_REDIS_URL = os.getenv(
    "RATE_LIMIT_REDIS_URL", f"redis://{_redis_auth_str}{REDIS_HOST}:{REDIS_PORT}/1"
)

TESTING = os.getenv("TESTING", "false").lower() == "true"
RATELIMIT_ENABLED = (
    os.getenv("RATELIMIT_ENABLED", "true").lower() != "false"
)  # DISABLED FOR LOAD TEST

# Limits for different endpoints. Overridden in tests.
#
# A route asks for a NAME here, never a value. `get_limit_value("5/hour")`
# looks up the key "5/hour", misses, and returns the generic default -- so
# the route silently ran on the default while the entry that was meant for it
# was never consulted.
LIMITS_CONFIG = {
    "backtest": "100/hour",
    "genetic": "10/hour",
    "login": "5/minute",
    "default": "600/minute",
    "hub_feedback": "5/hour",
    "hub_topics": "10/hour",
    "hub_like": "60/minute",
    "hub_comments": "30/minute",
    "hub_messages": "30/minute",
    # The register route's own declared limit. The route used to carry the
    # literal "3/minute" with the comment "Protection against mass bot
    # registration", but it asked for that VALUE where a NAME belongs, so the
    # lookup missed and the route ran on the generic default (600/minute):
    # the declared protection was not in effect. The VALUE is not new -- it is
    # the one this repository already declared for this route.
    "register": "3/minute",
    # The refresh route's own declared limit, for the same reason: the route
    # carried the literal "10/minute" where a NAME belongs.
    "refresh": "10/minute",
}


def get_limit_value(limit_name: str) -> str:
    """Returns limit by name or stub for tests."""
    is_testing = os.getenv("TESTING", "false").lower() == "true"
    if is_testing:
        # For quota testing, low limits can be selectively enabled via env or mock
        test_limit = os.getenv(f"TEST_LIMIT_{limit_name.upper()}")
        return test_limit if test_limit else "10000/hour"

    return LIMITS_CONFIG.get(limit_name, LIMITS_CONFIG["default"])


def get_login_limit_value() -> str:
    """
    The rate limit of the login routes, resolved from LIMITS_CONFIG.

    The route used to ask for ``get_limit_value("5/hour")`` -- a VALUE where a
    NAME belongs. The lookup missed, so the route silently ran on the generic
    default ("600/minute") instead of the named login limit, and the named
    "login" entry in LIMITS_CONFIG was never consulted by anything.

    The limit is now NAMED, so it is the value LIMITS_CONFIG defines for this
    route, and it cannot fall back to the default by accident. It is resolved
    per request so the test suite's ``TEST_LIMIT_LOGIN`` override reaches it.
    """
    return get_limit_value("login")


def get_refresh_limit_value() -> str:
    """
    The rate limit of the refresh route, resolved from LIMITS_CONFIG.

    Same defect as the login route: the route asked for
    ``get_limit_value("10/minute")`` -- a VALUE where a NAME belongs -- so the
    lookup missed and the route ran on the generic default. The named
    "refresh" entry carries the value this repository already declared.
    """
    return get_limit_value("refresh")


def get_register_limit_value() -> str:
    """
    The rate limit of the register route, resolved from LIMITS_CONFIG.

    Same defect as the login route: the route asked for
    ``get_limit_value("3/minute")`` -- a VALUE where a NAME belongs -- so the
    lookup missed and the "Protection against mass bot registration" the
    route declares was not in effect: the route ran on the generic default.
    The named "register" entry carries the value this repository already
    declared.
    """
    return get_limit_value("register")


if TESTING:
    limiter = Limiter(
        key_func=get_trusted_client_ip,
        storage_uri="memory://",
        default_limits=["10000/hour"],
        enabled=RATELIMIT_ENABLED,
    )
else:
    limiter = Limiter(
        key_func=get_trusted_client_ip,
        storage_uri=RATE_LIMIT_REDIS_URL,
        default_limits=[get_limit_value("default")],
        enabled=RATELIMIT_ENABLED,
    )

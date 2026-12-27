# tests/test_named_rate_limits_are_enforced.py
#
# The three auth routes a customer's first contact with the API goes through
# must run on a NAMED limit -- and on the limit this repository declares.
#
# THE DEFECTS THIS FILE DEFENDS
# ------------------------------
# 1. `/api/v1/auth/token` -- the SECOND login path -- carried a `MockLimiter`.
#    `MockLimiter.limit()` returns the function unchanged, so the route ran
#    with NO rate limit at all: a brute-force path with nothing in the way.
#    (The frontend logs in through `/api/v1/token`, which PR #82 fixed; this
#    second path was left unthrottled.)
#
# 2. `/api/v1/refresh` and `/api/v1/register` asked for a VALUE where a NAME
#    belongs: `get_limit_value("10/minute")` and `get_limit_value("3/minute")`.
#    The lookup missed, so both routes silently ran on the generic default
#    (600/minute) instead of the limits the repository declares. The register
#    route's declared "3/minute -- Protection against mass bot registration"
#    was therefore NOT IN EFFECT: mass bot registration was possible.
#
# 3. WHICH handler answers matters. `/api/v1/refresh` and `/api/v1/register`
#    are declared TWICE: once in `api/routes/auth.py` (on `auth_root_router`,
#    which `api/depthsight_api.py` includes into its own `/api/v1` router) and
#    once in `api/depthsight_api.py` itself. The route included FIRST is the
#    one that answers, so the live refresh and register routes are the
#    `api/routes/auth.py` ones -- the ones that had the `MockLimiter`. Both
#    copies are limited here, so the route is limited whichever copy answers.
#
# Every behavioural test in this file can go red. Run it against the pre-fix
# code (`git checkout HEAD -- api/routes/auth.py api/depthsight_api.py`, with
# this file and `api/rate_limit.py` left in place) and it fails.

from contextlib import contextmanager

import pytest
from limits.storage import MemoryStorage

from api import depthsight_api
from api import routes
from api.rate_limit import (
    LIMITS_CONFIG,
    get_limit_value,
    get_login_limit_value,
    get_refresh_limit_value,
    get_register_limit_value,
    limiter,
)
from api.rate_limit_key import get_trusted_client_ip

# The endpoint keys slowapi registers a route's limit under:
# "<module>.<function>".
AUTH_TOKEN_ENDPOINT = "api.routes.auth.login_for_access_token"
AUTH_REFRESH_ENDPOINT = "api.routes.auth.refresh_access_token"
AUTH_REGISTER_ENDPOINT = "api.routes.auth.register_user"
API_TOKEN_ENDPOINT = "api.depthsight_api.login_for_access_token"
API_REFRESH_ENDPOINT = "api.depthsight_api.refresh_access_token"
API_REGISTER_ENDPOINT = "api.depthsight_api.register_user"

# Three different customers, each on its own address. In the test suite the
# peer address is httpx's default ("127.0.0.1"), which the trusted-proxy set
# covers, so the client address comes from X-Forwarded-For exactly as it does
# behind Caddy.
CLIENT_A = "203.0.113.10"
CLIENT_B = "203.0.113.11"
CLIENT_C = "203.0.113.12"
CLIENT_D = "203.0.113.13"


def _proxy_headers(client_ip: str) -> dict:
    """The headers the proxy sends: the client address in X-Forwarded-For."""
    return {"X-Forwarded-For": client_ip}


def _limit_amount(limit: str) -> int:
    """How many requests a limit string allows ("5/minute" -> 5)."""
    return int(limit.replace(" ", "").split("/")[0])


@contextmanager
def _limiter_counting_from_zero():
    """
    The limiter ON, counting from zero, for the length of the block.

    The counters live in the limiter's storage, so a fresh store is what makes
    one test's attempts invisible to the next one. Without it a test that
    burns a bucket would leave the next test starting already throttled.
    """
    was_enabled = limiter.enabled
    original_storage = limiter._storage
    original_strategy_storage = limiter._limiter.storage

    fresh = MemoryStorage()
    limiter.enabled = True
    limiter._storage = fresh
    limiter._limiter.storage = fresh
    try:
        yield
    finally:
        limiter.enabled = was_enabled
        limiter._storage = original_storage
        limiter._limiter.storage = original_strategy_storage


@pytest.fixture
def login_limited(monkeypatch):
    """The login routes with a small, test-only limit."""
    monkeypatch.setenv("TEST_LIMIT_LOGIN", "2/minute")
    with _limiter_counting_from_zero():
        yield


@pytest.fixture
def register_limited(monkeypatch):
    """The register route with the limit it declares: 3 per minute."""
    monkeypatch.setenv("TEST_LIMIT_REGISTER", "3/minute")
    with _limiter_counting_from_zero():
        yield


@pytest.fixture
def refresh_limited(monkeypatch):
    """The refresh route with a small, test-only limit."""
    monkeypatch.setenv("TEST_LIMIT_REFRESH", "2/minute")
    with _limiter_counting_from_zero():
        yield


def _register_payload(username: str) -> dict:
    return {
        "username": username,
        "email": f"{username}@example.net",
        "password": "Str0ng-Passw0rd!",
    }


# --- (i) a normal login still works -------------------------------------


async def test_a_normal_login_on_the_auth_token_route_succeeds(
    test_client, pro_user, login_limited
):
    """(i) A legitimate customer logs in on /api/v1/auth/token -- no 429."""
    response = await test_client.post(
        "/api/v1/auth/token",
        data={"username": pro_user.username, "password": "password"},
        headers=_proxy_headers(CLIENT_A),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["token"]["access_token"]
    assert body["token"]["token_type"] == "bearer"
    assert body["user"]["username"] == pro_user.username


# --- (ii) the route is throttled -----------------------------------------


async def test_the_auth_token_route_is_throttled(
    test_client, pro_user, login_limited
):
    """(ii) N+1 attempts from ONE client get a 429."""
    credentials = {"username": pro_user.username, "password": "password"}

    for _ in range(2):
        allowed = await test_client.post(
            "/api/v1/auth/token",
            data=credentials,
            headers=_proxy_headers(CLIENT_A),
        )
        assert allowed.status_code == 200, allowed.text

    refused = await test_client.post(
        "/api/v1/auth/token",
        data=credentials,
        headers=_proxy_headers(CLIENT_A),
    )

    assert refused.status_code == 429, refused.text


# --- (iii) two customers do not share a bucket ---------------------------


async def test_two_customers_do_not_share_a_bucket_on_the_auth_token_route(
    test_client, pro_user, login_limited
):
    """(iii) The abusive client is throttled; a different customer is not."""
    credentials = {"username": pro_user.username, "password": "password"}

    for _ in range(2):
        allowed = await test_client.post(
            "/api/v1/auth/token",
            data=credentials,
            headers=_proxy_headers(CLIENT_A),
        )
        assert allowed.status_code == 200, allowed.text

    refused = await test_client.post(
        "/api/v1/auth/token",
        data=credentials,
        headers=_proxy_headers(CLIENT_A),
    )
    assert refused.status_code == 429, refused.text

    other = await test_client.post(
        "/api/v1/auth/token",
        data=credentials,
        headers=_proxy_headers(CLIENT_B),
    )
    assert other.status_code == 200, other.text


# --- (iv) the register route enforces its declared limit -----------------


async def test_the_register_route_enforces_its_declared_limit(
    test_client, register_limited, mocker
):
    """
    (iv) The register route refuses the abusive client at attempt 4.

    The limit is the one the repository declares -- "3/minute -- Protection
    against mass bot registration" -- and a DIFFERENT customer can still
    register while the abusive one is being refused.
    """
    # The confirmation email has nowhere to go in the test suite, and the
    # route answers 503 when the mail service is down. Stubbing the sender
    # keeps the route on its real production path.
    mocker.patch("api.email_utils.send_email", return_value=True)

    for index in range(3):
        allowed = await test_client.post(
            "/api/v1/register",
            json=_register_payload(f"bot-registration-{index}"),
            headers=_proxy_headers(CLIENT_A),
        )
        assert allowed.status_code == 200, allowed.text

    refused = await test_client.post(
        "/api/v1/register",
        json=_register_payload("bot-registration-3"),
        headers=_proxy_headers(CLIENT_A),
    )
    assert refused.status_code == 429, refused.text

    other = await test_client.post(
        "/api/v1/register",
        json=_register_payload("honest-registration"),
        headers=_proxy_headers(CLIENT_B),
    )
    assert other.status_code == 200, other.text


# --- (v) a forged forwarded header cannot buy a fresh bucket -------------


async def test_a_forged_forwarded_header_cannot_create_a_fresh_bucket(
    test_client, pro_user, login_limited, monkeypatch
):
    """
    (v) With no trusted proxy, a client cannot choose its own bucket.

    The peer is NOT a trusted proxy here, so the peer's own address IS the
    client address and any X-Forwarded-For the client sends is ignored. Every
    attempt therefore lands in the SAME bucket, even though each one carried a
    different forged address.
    """
    monkeypatch.setenv("TRUSTED_PROXY_CIDRS", "10.10.10.0/24")

    credentials = {"username": pro_user.username, "password": "password"}

    for index in range(2):
        allowed = await test_client.post(
            "/api/v1/auth/token",
            data=credentials,
            headers=_proxy_headers(f"198.51.100.{index}"),
        )
        assert allowed.status_code == 200, allowed.text

    refused = await test_client.post(
        "/api/v1/auth/token",
        data=credentials,
        headers=_proxy_headers("198.51.100.99"),
    )

    assert refused.status_code == 429, refused.text


# --- (vi) the refresh route is throttled ---------------------------------


async def test_the_refresh_route_is_throttled_on_its_named_limit(
    test_client, refresh_limited
):
    """
    (vi) The refresh route runs on its own named limit.

    The token in these requests is not valid, so the route answers 401 -- but
    the limiter counts the ATTEMPT, and the attempt over the limit is
    refused with a 429 before the token is ever looked at.
    """
    payload = {"refresh_token": "not-a-real-refresh-token"}

    for _ in range(2):
        allowed = await test_client.post(
            "/api/v1/refresh",
            json=payload,
            headers=_proxy_headers(CLIENT_C),
        )
        assert allowed.status_code == 401, allowed.text

    refused = await test_client.post(
        "/api/v1/refresh",
        json=payload,
        headers=_proxy_headers(CLIENT_C),
    )

    assert refused.status_code == 429, refused.text


# --- (vii) the route contracts are unchanged -----------------------------


async def test_the_route_contracts_are_unchanged(
    test_client, pro_user, login_limited, mocker
):
    """
    (vii) The throttle on the new route looks exactly like the one the
    repository already had.

    `/api/v1/token` was already rate limited (PR #82), so it is the
    reference contract: the same status, the same body, the same headers. If
    the new route's refusal looked different from the one customers already
    receive, that would be a change of contract, not a rate limit.
    """
    mocker.patch("api.email_utils.send_email", return_value=True)
    credentials = {"username": pro_user.username, "password": "password"}

    success = await test_client.post(
        "/api/v1/auth/token",
        data=credentials,
        headers=_proxy_headers(CLIENT_D),
    )
    assert success.status_code == 200, success.text
    body = success.json()
    assert set(body) == {"token", "user"}, body
    assert set(body["token"]) == {
        "access_token",
        "refresh_token",
        "token_type",
    }, body["token"]

    # The reference route's refusal, for the route that was already limited.
    for _ in range(2):
        await test_client.post(
            "/api/v1/token", data=credentials, headers=_proxy_headers(CLIENT_C)
        )
    reference = await test_client.post(
        "/api/v1/token", data=credentials, headers=_proxy_headers(CLIENT_C)
    )
    assert reference.status_code == 429, reference.text

    for _ in range(2):
        await test_client.post(
            "/api/v1/auth/token",
            data=credentials,
            headers=_proxy_headers(CLIENT_D),
        )
    refused = await test_client.post(
        "/api/v1/auth/token",
        data=credentials,
        headers=_proxy_headers(CLIENT_D),
    )
    assert refused.status_code == 429, refused.text

    assert refused.status_code == reference.status_code
    assert set(refused.json()) == set(reference.json()) == {"error"}
    assert refused.json()["error"].startswith("Rate limit exceeded")
    assert refused.json()["error"].split(":")[0] == (
        reference.json()["error"].split(":")[0]
    )
    assert sorted(refused.headers.keys()) == sorted(reference.headers.keys())


async def test_the_register_route_keeps_its_success_contract(
    test_client, register_limited, mocker
):
    """(vii) A successful registration answers exactly what it used to."""
    mocker.patch("api.email_utils.send_email", return_value=True)

    response = await test_client.post(
        "/api/v1/register",
        json=_register_payload("contract-check"),
        headers=_proxy_headers(CLIENT_A),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"data"}, body
    assert set(body["data"]) == {"message", "requires_confirmation"}, body["data"]


# --- the named limits themselves -----------------------------------------


def test_the_auth_token_route_runs_on_the_named_login_limit(monkeypatch):
    """(ii) The route's limit is the NAMED one, not the generic default."""
    monkeypatch.setenv("TESTING", "false")

    groups = limiter._dynamic_route_limits.get(AUTH_TOKEN_ENDPOINT)
    assert groups, "the /api/v1/auth/token route has no named rate limit"

    limits = list(groups[0])
    assert limits, "the route's rate limit did not resolve"
    assert limits[0].limit.amount == _limit_amount(LIMITS_CONFIG["login"])
    assert limits[0].limit.amount != _limit_amount(LIMITS_CONFIG["default"])


def test_the_register_route_runs_on_the_limit_this_repository_declares(
    monkeypatch,
):
    """
    (iv) The register route runs on "3/minute", the declared protection.

    The repository's own comment on the route says "Protection against mass
    bot registration"; the value it names is 3 per minute.
    """
    monkeypatch.setenv("TESTING", "false")

    assert LIMITS_CONFIG["register"] == "3/minute"

    groups = limiter._dynamic_route_limits.get(AUTH_REGISTER_ENDPOINT)
    assert groups, "the /api/v1/register route has no named rate limit"

    limits = list(groups[0])
    assert limits, "the route's rate limit did not resolve"
    assert limits[0].limit.amount == _limit_amount(LIMITS_CONFIG["register"])
    assert limits[0].limit.amount != _limit_amount(LIMITS_CONFIG["default"])


def test_the_refresh_route_runs_on_the_limit_this_repository_declares(
    monkeypatch,
):
    """(vi) The refresh route runs on "10/minute", the declared limit."""
    monkeypatch.setenv("TESTING", "false")

    assert LIMITS_CONFIG["refresh"] == "10/minute"

    groups = limiter._dynamic_route_limits.get(AUTH_REFRESH_ENDPOINT)
    assert groups, "the /api/v1/refresh route has no named rate limit"

    limits = list(groups[0])
    assert limits, "the route's rate limit did not resolve"
    assert limits[0].limit.amount == _limit_amount(LIMITS_CONFIG["refresh"])
    assert limits[0].limit.amount != _limit_amount(LIMITS_CONFIG["default"])


def test_both_copies_of_the_refresh_and_register_routes_are_limited(
    monkeypatch,
):
    """
    The routes are declared twice; whichever copy answers must be limited.

    `api/routes/auth.py` and `api/depthsight_api.py` each declare a
    `/refresh` and a `/register` route at the same path. Only one of them
    answers, and which one depends on the order the routers are included in,
    so BOTH are limited here.
    """
    monkeypatch.setenv("TESTING", "false")

    for endpoint, name in (
        (AUTH_REFRESH_ENDPOINT, "refresh"),
        (AUTH_REGISTER_ENDPOINT, "register"),
        (API_REFRESH_ENDPOINT, "refresh"),
        (API_REGISTER_ENDPOINT, "register"),
    ):
        groups = limiter._dynamic_route_limits.get(endpoint)
        assert groups, f"{endpoint} has no named rate limit registered"
        limits = list(groups[0])
        assert limits, f"{endpoint}'s rate limit did not resolve"
        assert limits[0].limit.amount == _limit_amount(LIMITS_CONFIG[name])


def test_the_three_routes_share_one_limiter_keyed_on_the_client():
    """
    One limiter for the whole process, keyed on the real client address.

    Two limiters would mean two buckets and two switches, and a route on a
    limiter of its own is exactly how a login route ended up with no limit
    at all.
    """
    assert routes.auth.limiter is limiter
    assert depthsight_api.limiter is limiter
    assert limiter._key_func is get_trusted_client_ip


def test_an_undefined_limit_name_cannot_fail_closed_on_the_auth_token_route(
    monkeypatch,
):
    """
    A missing name cannot turn the route into a deny.

    `get_limit_value` falls back to the generic default for an unknown name,
    and the generic default ALLOWS, so the route can never start refusing
    every login because a name went missing.
    """
    monkeypatch.setenv("TESTING", "false")

    groups = limiter._dynamic_route_limits.get(AUTH_TOKEN_ENDPOINT)
    assert groups, "the /api/v1/auth/token route has no named rate limit"

    monkeypatch.delitem(LIMITS_CONFIG, "login")
    limits = list(groups[0])

    assert limits, "the route's rate limit did not resolve"
    assert limits[0].limit.amount == _limit_amount(LIMITS_CONFIG["default"])
    assert limits[0].limit.amount > 0


def test_the_named_limit_helpers_return_the_configured_values(monkeypatch):
    """Each route asks for a NAME, and each name resolves to its value."""
    monkeypatch.setenv("TESTING", "false")

    assert get_login_limit_value() == LIMITS_CONFIG["login"]
    assert get_refresh_limit_value() == LIMITS_CONFIG["refresh"]
    assert get_register_limit_value() == LIMITS_CONFIG["register"]
    assert get_limit_value("register") == "3/minute"

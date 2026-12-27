# tests/test_login_rate_limit_is_per_client.py
#
# The login route's rate limit must be per CUSTOMER, not one shared bucket.
#
# THE DEFECT THIS FILE DEFENDS
# ----------------------------
# `api/depthsight_api.py` keyed the limiter on `slowapi.util.get_remote_address`,
# which is `request.client.host`. The API container is reachable ONLY through
# the Caddy reverse proxy -- the `api` service in `docker-compose.yml` publishes
# no ports and `caddy` reverse-proxies `/api/*` to `api:8000` (`caddy.config`)
# -- so `request.client.host` was the CADDY CONTAINER's address, the SAME value
# for every customer. One client could therefore exhaust the shared bucket and
# lock every other investor out of login with HTTP 429.
#
# The route also asked for `get_limit_value("5/hour")` -- a VALUE where a NAME
# belongs -- so the lookup missed and the route ran on the generic default
# instead of the named `login` limit in LIMITS_CONFIG.
#
# Every test in this file can go red. Run it against the pre-fix code (restore
# the parent commit's `api/depthsight_api.py` and leave this file and
# `api/rate_limit_key.py` in place) and it fails.

import pytest
from starlette.requests import Request

from api.depthsight_api import (
    LIMITS_CONFIG,
    get_limit_value,
    limiter,
)
from api.rate_limit_key import get_trusted_client_ip

# The address of the proxy in front of the API: a private address on the
# docker network, which is what `request.client.host` is in production.
PROXY_PEER = "172.20.0.5"

# Three different customers, each on its own address.
ABUSIVE_CLIENT = "203.0.113.10"
OTHER_CLIENT = "203.0.113.11"
THIRD_CLIENT = "203.0.113.12"

# The endpoint key slowapi registers the login route's limit under.
LOGIN_ENDPOINT = "api.depthsight_api.login_for_access_token"


def _request(peer: str, forwarded_for: str = "") -> Request:
    """A real Starlette request, as the limiter sees it."""
    headers = []
    if forwarded_for:
        headers.append((b"x-forwarded-for", forwarded_for.encode()))
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/token",
        "query_string": b"",
        "headers": headers,
        "client": (peer, 54321),
        "server": ("depthsight-api", 8000),
        "scheme": "http",
    }
    return Request(scope)


def _proxy_headers(client_ip: str) -> dict:
    """The headers the proxy sends: the client address in X-Forwarded-For."""
    return {"X-Forwarded-For": client_ip}


def _limit_amount(limit: str) -> int:
    """How many requests a limit string allows ("5/minute" -> 5)."""
    return int(limit.replace(" ", "").split("/")[0])


@pytest.fixture
def throttled_login(monkeypatch):
    """
    The login route with the limiter ON and a small, test-only limit.

    `TEST_LIMIT_LOGIN` is this repository's own hook for exactly this:
    `get_limit_value` reads `TEST_LIMIT_<NAME>`, and the route's limit is
    resolved per request, so the override reaches the real route.
    """
    monkeypatch.setenv("TEST_LIMIT_LOGIN", "2/minute")
    was_enabled = limiter.enabled
    limiter.enabled = True
    try:
        yield
    finally:
        limiter.enabled = was_enabled


async def test_a_normal_login_attempt_succeeds(
    test_client, pro_user, throttled_login
):
    """(i) A legitimate customer logs in -- no 429."""
    response = await test_client.post(
        "/api/v1/token",
        data={"username": pro_user.username, "password": "password"},
        headers=_proxy_headers(OTHER_CLIENT),
    )
    assert response.status_code == 200, response.text
    assert response.json()["token"]["access_token"]


async def test_one_client_over_the_limit_is_refused_and_another_client_still_logs_in(
    test_client, pro_user, throttled_login
):
    """
    (c) The protection still works, and it is aimed at the abusive client.

    The abusive client burns its allowance and is then refused with 429; a
    DIFFERENT customer is unaffected.
    """
    credentials = {"username": pro_user.username, "password": "password"}

    first = await test_client.post(
        "/api/v1/token", data=credentials, headers=_proxy_headers(ABUSIVE_CLIENT)
    )
    assert first.status_code == 200, first.text

    second = await test_client.post(
        "/api/v1/token", data=credentials, headers=_proxy_headers(ABUSIVE_CLIENT)
    )
    assert second.status_code == 200, second.text

    third = await test_client.post(
        "/api/v1/token", data=credentials, headers=_proxy_headers(ABUSIVE_CLIENT)
    )
    assert third.status_code == 429, third.text

    # A different customer is not locked out by the abusive one.
    other = await test_client.post(
        "/api/v1/token", data=credentials, headers=_proxy_headers(THIRD_CLIENT)
    )
    assert other.status_code == 200, other.text


def test_two_customers_do_not_share_one_rate_limit_bucket():
    """(iii) The limiter's key is the client address, not one shared bucket."""
    request_a = _request(peer=PROXY_PEER, forwarded_for="198.51.100.7")
    request_b = _request(peer=PROXY_PEER, forwarded_for="198.51.100.8")

    key_a = limiter._key_func(request_a)
    key_b = limiter._key_func(request_b)

    assert key_a != key_b, "two customers shared one rate limit bucket"
    assert key_a == "198.51.100.7"
    assert key_b == "198.51.100.8"


def test_the_limiter_keys_on_the_trusted_client_address():
    """The limiter's key function is the one that resolves the client."""
    assert limiter._key_func is get_trusted_client_ip


def test_a_client_supplied_forwarded_header_is_ignored_without_a_trusted_proxy(
    monkeypatch,
):
    """
    With no trusted proxy in front, a client cannot choose its own bucket.

    The peer address IS the client address then, so a spoofed
    X-Forwarded-For must not change the key.
    """
    monkeypatch.setenv("TRUSTED_PROXY_CIDRS", "10.10.10.0/24")

    request = _request(peer="198.51.100.99", forwarded_for="203.0.113.77")

    assert get_trusted_client_ip(request) == "198.51.100.99"


def test_the_key_falls_back_to_the_peer_when_the_proxy_forwards_nothing():
    """No forwarded address: the peer's own address is the safe answer."""
    request = _request(peer=PROXY_PEER)

    assert get_trusted_client_ip(request) == PROXY_PEER


def test_a_spoofed_forwarded_chain_cannot_choose_the_bucket():
    """
    A client-supplied entry at the FRONT of the chain is ignored.

    The proxy appends the address it saw, so the right-most entry is the one
    the proxy asserted; an entry a client put in front of it cannot be.
    """
    request = _request(
        peer=PROXY_PEER, forwarded_for="203.0.113.77, 198.51.100.20"
    )

    assert get_trusted_client_ip(request) == "198.51.100.20"


def test_the_login_route_runs_on_the_named_login_limit(monkeypatch):
    """
    (b) The route's limit is the NAMED one, not the generic default.

    The old code asked for `get_limit_value("5/hour")` -- a VALUE where a NAME
    belongs -- so the lookup missed and the route silently ran on the generic
    default instead of the named `login` limit.
    """
    monkeypatch.setenv("TESTING", "false")

    groups = limiter._dynamic_route_limits.get(LOGIN_ENDPOINT)
    assert groups, "the login route has no named rate limit registered"

    limits = list(groups[0])
    assert limits, "the login route's rate limit did not resolve"

    assert limits[0].limit.amount == _limit_amount(LIMITS_CONFIG["login"])
    assert limits[0].limit.amount != _limit_amount(LIMITS_CONFIG["default"])


def test_an_undefined_limit_name_cannot_fail_closed_on_the_login_route(monkeypatch):
    """
    (b) A missing name cannot turn the route into a deny.

    `get_limit_value` falls back to the generic default for an unknown name,
    and the generic default ALLOWS. The route can therefore never start
    refusing every login because a name went missing.
    """
    monkeypatch.setenv("TESTING", "false")

    groups = limiter._dynamic_route_limits.get(LOGIN_ENDPOINT)
    assert groups, "the login route has no named rate limit registered"

    # The name is present and has a sane value.
    assert LIMITS_CONFIG["login"] == "5/minute"
    assert _limit_amount(get_limit_value("login")) > 0

    # And if the name were to go missing, the route's own limit falls back to
    # the generic default, which still ALLOWS.
    monkeypatch.delitem(LIMITS_CONFIG, "login")
    limits = list(groups[0])

    assert limits, "the login route's rate limit did not resolve"
    assert limits[0].limit.amount == _limit_amount(LIMITS_CONFIG["default"])
    assert limits[0].limit.amount > 0

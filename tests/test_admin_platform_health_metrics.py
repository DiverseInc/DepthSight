# File: tests/test_admin_platform_health_metrics.py
"""
The admin platform-health endpoint must not publish a FABRICATED metric.

Context
-------
`GET /api/v1/admin/health/metrics` answered with four literals, published
under a "# TODO: Replace with real metric gathering logic" comment:

    average_response_time_ms  22.0
    uptime_30_days_percent    99.98
    total_requests_24h        1234567
    error_rate_24h            0.02

None of them was a measurement of anything. The owner's admin dashboard
rendered them as readings of the live system -- 1,234,567 requests in a day
is the giveaway -- so the console was making a FALSE STATEMENT about the
production system. A dashboard that shows nothing is better than one that
shows a number it invented.

The platform collects none of these four metrics today: there is no request
counter, no response-time recorder, no error counter and no uptime history
anywhere in the service, and the audit log records security events to a
file, not every request with a status code. So the honest answer is "not
collected": each metric is null, with its state named in `metric_status`.

The rule these tests enforce, stated once so a future change cannot quietly
undo them:

    Every metric is either a real measurement or explicitly unavailable.
    A fabricated, hardcoded or placeholder number is never acceptable.

These tests drive the REAL endpoint through the REAL admin authorisation,
so they assert on what an operator's browser actually receives.
"""

import pytest
from httpx import AsyncClient

from api import models
from api.schemas import SystemMetrics
from pydantic import ValidationError

METRICS_PATH = "/api/v1/admin/health/metrics"

# The four metric names the dashboard already reads. Pinned as literals so a
# change to the response envelope is a visible, deliberate act.
METRIC_KEYS = (
    "average_response_time_ms",
    "uptime_30_days_percent",
    "total_requests_24h",
    "error_rate_24h",
)

# The constants the endpoint used to publish. Pinned as literals -- not
# imported from the product -- so that a regression is caught even if the
# product stops naming them.
PLACEHOLDER_VALUES = (22.0, 99.98, 1234567, 0.02)
PLACEHOLDER_LITERAL = "1234567"

# The states a metric may be in.
NOT_COLLECTED = "not_collected"
MEASURED = "measured"


def _make_user(db_session, username: str, role: str) -> models.User:
    """A user with a role, committed to the test database."""
    user = models.User(
        username=username,
        email=f"{username}@example.com",
        hashed_password="not-a-real-hash",
        role=role,
        plan="pro",
        is_active=True,
        xp=0,
        level=1,
    )
    db_session.add(user)
    return user


async def _admin_client(db_session, authenticated_client_factory) -> AsyncClient:
    admin = _make_user(db_session, "metrics_admin", "admin")
    await db_session.commit()
    await db_session.refresh(admin)
    return await authenticated_client_factory(admin)


async def _get_metrics(client: AsyncClient):
    response = await client.get(METRICS_PATH)
    assert response.status_code == 200, response.text
    return response


async def test_the_endpoint_never_publishes_the_placeholder_numbers(
    db_session, authenticated_client_factory
):
    """The four constants must not come back, in any form."""
    client = await _admin_client(db_session, authenticated_client_factory)
    async with client:
        response = await _get_metrics(client)

    # The literal placeholder must not appear anywhere in the answer -- not
    # as a metric, not as a string, not in a nested object.
    assert PLACEHOLDER_LITERAL not in response.text

    body = response.json()
    for key in METRIC_KEYS:
        assert body[key] not in PLACEHOLDER_VALUES, (
            f"{key} is the placeholder value {body[key]!r}, not a measurement"
        )


async def test_every_metric_is_measured_or_explicitly_unavailable(
    db_session, authenticated_client_factory
):
    """No metric may be silently absent: it is measured, or it says why."""
    client = await _admin_client(db_session, authenticated_client_factory)
    async with client:
        response = await _get_metrics(client)

    body = response.json()
    status = body.get("metric_status")

    assert isinstance(status, dict), (
        "the response must carry a per-metric status map: an unavailable "
        "metric with no explanation is indistinguishable from a broken client"
    )

    for key in METRIC_KEYS:
        assert key in body, f"{key} disappeared from the response envelope"
        value = body[key]
        state = status.get(key)

        assert state, f"{key} has no status at all"

        if value is None:
            # Unavailable means unavailable: the state has to say so.
            assert state == NOT_COLLECTED, (
                f"{key} is null but its status is {state!r}: a null metric "
                f"must be marked {NOT_COLLECTED!r}"
            )
        else:
            # A value that IS there must be a real number, and it must not
            # be one of the placeholders wearing a different name.
            assert state == MEASURED, (
                f"{key} carries a value but its status is {state!r}"
            )
            assert isinstance(value, (int, float)) and not isinstance(value, bool)
            assert value not in PLACEHOLDER_VALUES


async def test_an_unavailable_metric_is_null_and_not_zero(
    db_session, authenticated_client_factory
):
    """Zero would read as a measurement. Absence must look like absence."""
    client = await _admin_client(db_session, authenticated_client_factory)
    async with client:
        response = await _get_metrics(client)

    body = response.json()
    status = body["metric_status"]

    for key in METRIC_KEYS:
        if status.get(key) == NOT_COLLECTED:
            assert body[key] is None, (
                f"{key} is marked {NOT_COLLECTED!r} but carries "
                f"{body[key]!r} -- zero would look like a real reading"
            )


async def test_the_response_envelope_is_unchanged(
    db_session, authenticated_client_factory
):
    """The dashboard's field names are the same ones it read before."""
    client = await _admin_client(db_session, authenticated_client_factory)
    async with client:
        response = await _get_metrics(client)

    body = response.json()
    for key in METRIC_KEYS:
        assert key in body
    # The only addition is the per-metric status map.
    assert set(body) == set(METRIC_KEYS) | {"metric_status"}


async def test_the_admin_authorisation_is_unchanged(
    db_session, authenticated_client_factory, test_client
):
    """Admin only, exactly as before: 401 without a token, 403 without the
    role, 200 with it. The fix moves no permission and adds no route."""
    anonymous = await test_client.get(METRICS_PATH)
    assert anonymous.status_code == 401, anonymous.text

    plain = _make_user(db_session, "metrics_plain_user", "user")
    await db_session.commit()
    await db_session.refresh(plain)
    plain_client = await authenticated_client_factory(plain)
    async with plain_client:
        forbidden = await plain_client.get(METRICS_PATH)
    assert forbidden.status_code == 403, forbidden.text

    admin_client = await _admin_client(db_session, authenticated_client_factory)
    async with admin_client:
        allowed = await admin_client.get(METRICS_PATH)
    assert allowed.status_code == 200, allowed.text


def test_the_route_is_still_the_same_admin_only_route():
    """The path, the method and the router's admin dependency are untouched."""
    from api.routes.admin import admin_router

    routes = {route.path: route for route in admin_router.routes}
    assert METRICS_PATH in routes, (
        f"the endpoint moved: {sorted(p for p in routes if 'health' in p)}"
    )
    assert routes[METRICS_PATH].methods == {"GET"}

    # The admin requirement lives on the router, and it is still there.
    assert admin_router.dependencies, (
        "the admin router lost its admin dependency"
    )


def test_the_placeholder_literal_is_gone_from_the_served_code():
    """The fabricated number must not be sitting in the served code again.

    Scoped to the code that is served (the API, the dashboard and the PWA).
    The test tree is excluded on purpose: test fixtures legitimately contain
    that digit run in unrelated secrets and identifiers.
    """
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[1]
    served = ("api", "frontend/src", "pwa")
    offenders = []
    for area in served:
        for path in (repo_root / area).rglob("*"):
            if not path.is_file() or path.suffix not in {".py", ".ts", ".tsx"}:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            if PLACEHOLDER_LITERAL in text:
                offenders.append(str(path.relative_to(repo_root)))

    assert not offenders, (
        f"the placeholder literal {PLACEHOLDER_LITERAL} is back in: {offenders}"
    )


def test_the_schema_refuses_a_status_that_disagrees_with_the_value():
    """The API must not be able to publish a metric it describes wrongly.

    The console shows "Not measured" for a null value and a reading for a
    value that is present, so a response whose status map disagrees with its
    own values would tell the operator two different things about the same
    metric: the map would claim "measured" beside a null, or a number would
    sit beside "not_collected". The schema refuses to build such a response,
    so the endpoint cannot ship one.
    """
    honest = {
        "average_response_time_ms": None,
        "uptime_30_days_percent": None,
        "total_requests_24h": None,
        "error_rate_24h": None,
        "metric_status": {
            "average_response_time_ms": "not_collected",
            "uptime_30_days_percent": "not_collected",
            "total_requests_24h": "not_collected",
            "error_rate_24h": "not_collected",
        },
    }

    # The honest response still validates.
    SystemMetrics(**honest)

    # A value the platform says it never collected.
    with pytest.raises(ValidationError):
        SystemMetrics(
            **{
                **honest,
                "total_requests_24h": 1234567,
            }
        )

    # A measurement that was never made.
    with pytest.raises(ValidationError):
        SystemMetrics(
            **{
                **honest,
                "metric_status": {
                    **honest["metric_status"],
                    "total_requests_24h": "measured",
                },
            }
        )

    # A status nobody defined.
    with pytest.raises(ValidationError):
        SystemMetrics(
            **{
                **honest,
                "metric_status": {
                    **honest["metric_status"],
                    "total_requests_24h": "probably",
                },
            }
        )

    # A value whose status was simply left out of the map. An absent entry is
    # not permission to publish an unlabelled number.
    with pytest.raises(ValidationError):
        SystemMetrics(
            **{
                "average_response_time_ms": None,
                "uptime_30_days_percent": None,
                "error_rate_24h": None,
                "metric_status": {
                    "average_response_time_ms": "not_collected",
                    "uptime_30_days_percent": "not_collected",
                    "error_rate_24h": "not_collected",
                },
                "total_requests_24h": 1234567,
            }
        )

    # A status for a metric this response does not carry. The map describes
    # the metrics that are there; it may not invent one.
    with pytest.raises(ValidationError):
        SystemMetrics(
            **{
                **honest,
                "metric_status": {
                    **honest["metric_status"],
                    "requests_24h": "measured",
                },
            }
        )

    # A metric with no status at all. A null with no status is
    # indistinguishable from a broken client, so the map must describe
    # every metric the response carries.
    with pytest.raises(ValidationError):
        SystemMetrics(
            **{
                "average_response_time_ms": None,
                "uptime_30_days_percent": None,
                "total_requests_24h": None,
                "error_rate_24h": None,
                "metric_status": {
                    "average_response_time_ms": "not_collected",
                    "uptime_30_days_percent": "not_collected",
                    "total_requests_24h": "not_collected",
                },
            }
        )


def test_the_guard_also_runs_on_the_http_response_path():
    """The check must not be a rule that only applies in the test file.

    The endpoint declares `response_model=schemas.SystemMetrics`, so FastAPI
    validates the dict it returns against that model -- which means the
    validator runs for every real request, not only when a test constructs the
    model by hand. This builds the same kind of route and proves the guard
    fires on the wire: an inconsistent payload is refused rather than served.
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()

    @app.get("/m", response_model=SystemMetrics)
    async def metrics():
        # Exactly the shape the old endpoint served: a number the platform
        # says it never collected.
        return {
            "average_response_time_ms": None,
            "uptime_30_days_percent": None,
            "total_requests_24h": 1234567,
            "error_rate_24h": None,
            "metric_status": {
                "average_response_time_ms": "not_collected",
                "uptime_30_days_percent": "not_collected",
                "total_requests_24h": "not_collected",
                "error_rate_24h": "not_collected",
            },
        }

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.get("/m")

    assert response.status_code != 200, (
        "the inconsistent payload was served instead of being refused"
    )

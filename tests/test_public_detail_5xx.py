# tests/test_public_detail_5xx.py
"""A DELIBERATE 5xx must publish its own reason; every other 5xx must not.

THE DEFECT THIS PINS
--------------------
`api/depthsight_api.py` -> `http_exception_handler_custom` masks EVERY 5xx
body, so no route can leak a stack trace, a SQL statement or a bound
parameter. That mask is right and it stays.

The cost of the mask was measured on production on 2026-12-19:
`GET /api/v1/notifications/vapid_public_key` answered **503** with
`{"error": "Internal Server Error", "detail": "An unexpected error occurred.
Quote the reference id when you contact support.", "error_id": "..."}`
while the route's own detail -- "Notification service is not configured." --
was discarded. The reader was told nothing except a reference id, and the one
fact that would have explained the outage was thrown away.

THE FIX
-------
`api/errors.py` adds `PublicDetailHTTPException`. A route that raises it
publishes its own hand-written detail; every other 5xx keeps the generic
body and the reference id.

THE RULE THAT MAKES IT SAFE
----------------------------
Masking is still the DEFAULT, and the opt-in has two hard gates:

  * the detail must be a LITERAL string -- no f-string, no `str(e)`; and
  * only the two route modules listed in `ALLOWED_OPT_IN_FILES` may use the
    class at all.

Both gates are enforced by walking the real source with `ast`, so a later
change that interpolates an exception into a published detail fails the
build instead of quietly shipping a leak.
"""

import ast
import json
import os
from pathlib import Path

import pytest
from fastapi import HTTPException as FastAPIHTTPException
from fastapi.routing import APIRoute
from starlette.requests import Request

from api.depthsight_api import app, http_exception_handler_custom
from api.errors import PublicDetailHTTPException

REPO_ROOT = Path(__file__).resolve().parents[1]
API_DIR = REPO_ROOT / "api"

# The only modules allowed to opt in. A new one must be reviewed and added
# here on purpose -- the opt-in is not a free-for-all.
ALLOWED_OPT_IN_FILES = {
    "api/routes/notifications.py",
    "api/routes/strategies.py",
}

# A production-shaped leak: SQL, table, column and the caller's prompt.
LEAKY_DETAIL = (
    "Failed to create genetic run: (sqlalchemy.dialects.postgresql.asyncpg."
    "Error) value too long [SQL: INSERT INTO genetic_runs (id, user_id) "
    "VALUES (%(id)s, %(user_id)s)] [parameters: {'user_id': 7}]"
)

SAFE_DETAIL = "Notification service is not configured."


def _request(path: str = "/api/v1/notifications/vapid_public_key") -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "headers": [(b"host", b"testserver")],
            "client": ("1.2.3.4", 51000),
            "query_string": b"",
        }
    )


def _body(response) -> dict:
    return json.loads(response.body.decode())


# ---------------------------------------------------------------------------
# 1. The opt-in branch publishes the detail
# ---------------------------------------------------------------------------


async def test_a_public_detail_5xx_publishes_its_own_detail():
    """The deliberate condition reaches the client as itself."""
    exc = PublicDetailHTTPException(status_code=503, detail=SAFE_DETAIL)

    response = await http_exception_handler_custom(_request(), exc)

    assert response.status_code == 503
    payload = _body(response)
    assert payload["detail"] == SAFE_DETAIL
    # The label must not claim an internal error for a configuration gap.
    assert payload["error"] == "Service Unavailable"


async def test_a_public_detail_5xx_carries_no_reference_id():
    """There is no hidden internal error to correlate, so there is no id.

    A reference id tells the reader to quote it to support. For a deliberate
    condition the message IS the answer, and a dangling id is noise.
    """
    exc = PublicDetailHTTPException(status_code=503, detail=SAFE_DETAIL)

    response = await http_exception_handler_custom(_request(), exc)

    assert "error_id" not in _body(response)


# ---------------------------------------------------------------------------
# 2. The default is unchanged: every other 5xx is still masked
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [500, 502, 503])
async def test_a_plain_5xx_still_returns_the_generic_body(status_code):
    """THE SECURITY PROPERTY. A plain HTTPException is masked, whatever it says."""
    exc = FastAPIHTTPException(status_code=status_code, detail=LEAKY_DETAIL)

    response = await http_exception_handler_custom(_request(), exc)

    assert response.status_code == status_code
    payload = _body(response)
    assert payload["detail"] != LEAKY_DETAIL
    assert LEAKY_DETAIL not in response.body.decode()
    assert payload["error_id"]
    assert payload["error"] == "Internal Server Error"


async def test_a_plain_5xx_and_a_public_detail_5xx_are_different_bodies():
    """The two branches must not overlap."""
    plain = await http_exception_handler_custom(
        _request(), FastAPIHTTPException(status_code=503, detail=LEAKY_DETAIL)
    )
    public = await http_exception_handler_custom(
        _request(), PublicDetailHTTPException(status_code=503, detail=SAFE_DETAIL)
    )

    assert plain.body != public.body


# ---------------------------------------------------------------------------
# 3. The subclass is really routed to the custom handler
# ---------------------------------------------------------------------------


async def test_the_public_detail_subclass_reaches_the_custom_handler():
    """A subclass could fall through to Starlette's default handler.

    Starlette looks the handler up along the exception's MRO, so a subclass of
    `fastapi.HTTPException` does reach `http_exception_handler_custom` -- but
    only if the app registered it for that class. This mounts a real route on
    the REAL app and asks for the real response.
    """

    async def deliberate_route():
        raise PublicDetailHTTPException(status_code=503, detail=SAFE_DETAIL)

    route = APIRoute("/api/v1/__public_detail_probe__", deliberate_route, methods=["GET"])
    app.router.routes.insert(0, route)
    try:
        from httpx import ASGITransport, AsyncClient

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get("/api/v1/__public_detail_probe__")
    finally:
        app.router.routes.remove(route)

    assert response.status_code == 503
    payload = response.json()
    assert payload["detail"] == SAFE_DETAIL
    assert payload["error"] == "Service Unavailable"


# ---------------------------------------------------------------------------
# 4. The measured production path
# ---------------------------------------------------------------------------


async def test_the_notifications_route_publishes_the_configuration_reason(
    free_user_client, monkeypatch
):
    """The endpoint measured on production on 2026-12-19.

    `GET /api/v1/notifications/vapid_public_key` with `VAPID_PUBLIC_KEY`
    unset raised a deliberate 503 whose detail the global mask discarded.
    """
    monkeypatch.delenv("VAPID_PUBLIC_KEY", raising=False)

    response = await free_user_client.get("/api/v1/notifications/vapid_public_key")

    assert response.status_code == 503
    payload = response.json()
    assert payload["detail"] == "Notification service is not configured."
    assert payload["error"] == "Service Unavailable"
    assert "error_id" not in payload


async def test_the_notifications_route_still_serves_the_key_when_it_is_set(
    free_user_client, monkeypatch
):
    """The happy path must be untouched by the change."""
    monkeypatch.setenv("VAPID_PUBLIC_KEY", "test-public-key")

    response = await free_user_client.get("/api/v1/notifications/vapid_public_key")

    assert response.status_code == 200
    assert response.json()["public_key"] == "test-public-key"


# ---------------------------------------------------------------------------
# 5. The gates: literal details, and only allow-listed modules
# ---------------------------------------------------------------------------


def _opt_in_call_sites() -> list[tuple[str, ast.Call]]:
    """Every `PublicDetailHTTPException(...)` call in api/, with its file."""
    sites: list[tuple[str, ast.Call]] = []
    for path in sorted(API_DIR.rglob("*.py")):
        rel = path.relative_to(REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = getattr(func, "id", None) or getattr(func, "attr", None)
            if name == "PublicDetailHTTPException":
                sites.append((rel, node))
    return sites


def test_at_least_one_opt_in_call_site_exists():
    """Guards against the test suite passing because the class is unused."""
    assert _opt_in_call_sites(), "no PublicDetailHTTPException call site found"


def test_only_allow_listed_modules_opt_in():
    """A new module must be reviewed and added here on purpose."""
    used = {rel for rel, _ in _opt_in_call_sites()}
    assert used <= ALLOWED_OPT_IN_FILES, (
        f"these modules opted in without review: {sorted(used - ALLOWED_OPT_IN_FILES)}"
    )


def test_every_published_detail_is_a_literal_string():
    """THE LEAK GATE.

    `detail=str(e)` would turn the opt-in back into the very leak the mask
    exists to prevent, so every call site's detail must be a plain string
    literal -- never an f-string, a name, a call or a concatenation.
    """
    offenders = []
    for rel, call in _opt_in_call_sites():
        detail_node = None
        for keyword in call.keywords:
            if keyword.arg == "detail":
                detail_node = keyword.value
        if detail_node is None and len(call.args) >= 2:
            detail_node = call.args[1]
        if detail_node is None:
            offenders.append(f"{rel}: no detail argument")
            continue
        if not (isinstance(detail_node, ast.Constant) and isinstance(detail_node.value, str)):
            offenders.append(f"{rel}: detail is not a string literal")
    assert not offenders, "published 5xx details must be literals: " + "; ".join(offenders)


def test_the_published_details_contain_no_path_or_stack_markers():
    """A literal can still be a bad literal -- check it reads like a reason."""
    for rel, call in _opt_in_call_sites():
        for keyword in call.keywords:
            if keyword.arg != "detail":
                continue
            value = keyword.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                text = value.value
                assert "Traceback" not in text, f"{rel}: detail looks like a traceback"
                assert "  File \"" not in text, f"{rel}: detail looks like a traceback"
                assert text.endswith("."), f"{rel}: detail should read as a sentence"
                assert len(text) < 120, f"{rel}: detail is too long to be a reason"


def test_the_strategy_command_sites_publish_their_reason():
    """Both bot-command failures are deliberate conditions, not crashes.

    A refused Redis publish means the bot did not get the command. That is
    the one fact the operator needs, and the generic mask hides it.
    """
    source = (API_DIR / "routes" / "strategies.py").read_text(encoding="utf-8")
    assert source.count("raise PublicDetailHTTPException(") >= 2
    assert 'detail="Failed to send start strategy command to the bot."' in source
    assert 'detail="Failed to send stop strategy command to the bot."' in source


def test_the_module_exposes_no_way_to_mark_an_arbitrary_exception():
    """The opt-in must be a TYPE, not a flag anything can set on any exception.

    If the opt-in were an attribute, any code anywhere could write
    `exc.public_detail = True` on a plain HTTPException carrying `str(e)` and
    the mask would be defeated. So `api/errors.py` must not mention the
    attribute at all -- not as an assignment, not as an attribute access and
    not as a string (which is what `setattr` would use).
    """
    tree = ast.parse((API_DIR / "errors.py").read_text(encoding="utf-8"))
    offenders = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "public_detail":
            offenders.append(f"attribute access at line {node.lineno}")
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "public_detail":
                    offenders.append(f"assignment at line {node.lineno}")
        if (
            isinstance(node, ast.Constant)
            and node.value == "public_detail"
        ):
            offenders.append(f"string literal at line {node.lineno}")
    assert not offenders, "the opt-in must be a type: " + "; ".join(offenders)

    plain = FastAPIHTTPException(status_code=500, detail="x")
    assert not hasattr(plain, "public_detail")
    assert not hasattr(plain, "publish_detail")

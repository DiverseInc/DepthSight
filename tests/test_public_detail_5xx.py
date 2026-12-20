# tests/test_public_detail_5xx.py
"""A DELIBERATE 5xx must publish its own reason; every other 5xx must not.

THE DEFECT THIS PINS
--------------------
`api/depthsight_api.py` -> `http_exception_handler_custom` masks EVERY 5xx
body, so no route can leak a stack trace, a SQL statement or a bound
parameter to a client. That mask is right and it stays.

The cost of the mask was measured on production on 2026-12-19:
`GET /api/v1/notifications/vapid_public_key` answered **503** with
`{"error": "Internal Server Error", "detail": "An unexpected error occurred.
Quote the reference id when you contact support.", "error_id": "..."}`
while the route's own detail -- "Notification service is not configured." --
was discarded. The reader was told nothing except a reference id, and the one
fact that would have explained the outage was thrown away.

The same mask also hides main's OWN deliberate refusals: the API refuses a
DYNAMIC symbol selection and a regime-change stop with an explanation the
customer can act on, and on main both explanations are masked into
"Internal Server Error". Measured consequence: after merging PR #54 onto
main, 7 of PR #54's own new tests fail because they assert the message.

THE FIX
-------
`api/errors.py` adds `PublicDetailHTTPException`. A route that raises it
publishes its own registered reason; every other 5xx keeps the generic body
and the reference id.

THE RULES THAT MAKE IT SAFE
----------------------------
Masking is still the DEFAULT, and the opt-in has three hard gates:

  * the status code must be a 5xx -- a 4xx keeps the normal body shape;
  * the detail must be one of the REGISTERED reasons in
    `api/errors.py` PUBLISHABLE_5XX_DETAILS, checked at CONSTRUCTION, so an
    alias, a concatenation or `str(e)` is refused before it can exist;
  * only the allow-listed modules may use the class at all.

The construction-time check is the security boundary, not a style rule: a
source scan cannot see `P = PublicDetailHTTPException; P(503, str(e))`, so the
scan alone would let a leak through. The registry closes it however the
exception is built. This file checks all three.
"""

import ast
import json
import logging
from pathlib import Path

import pytest
from fastapi import HTTPException as FastAPIHTTPException
from fastapi.routing import APIRoute
from starlette.requests import Request

import api.errors as errors_module
from api.depthsight_api import app, http_exception_handler_custom
from api.errors import PUBLISHABLE_5XX_DETAILS, PublicDetailHTTPException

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


class _LogCapture(logging.Handler):
    """Captures FORMATTED log records -- the traceback is part of the text."""

    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []
        self.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def _capture(logger_name: str) -> _LogCapture:
    handler = _LogCapture()
    logging.getLogger(logger_name).addHandler(handler)
    return handler


def _release(logger_name: str, handler: _LogCapture) -> None:
    logging.getLogger(logger_name).removeHandler(handler)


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


async def test_the_published_detail_is_written_to_the_server_log():
    """The reader gets the reason; the operator gets it in the log too."""
    capture = _capture("api.depthsight_api")
    try:
        exc = PublicDetailHTTPException(status_code=503, detail=SAFE_DETAIL)
        await http_exception_handler_custom(_request(), exc)
    finally:
        _release("api.depthsight_api", capture)

    assert SAFE_DETAIL in capture.text
    # A deliberate configuration gap is not an internal error.
    assert "WARNING" in capture.text
    assert "ERROR" not in capture.text


@pytest.mark.parametrize(
    "reason",
    [
        errors_module.REASON_DYNAMIC_SELECTION_UNAVAILABLE,
        errors_module.REASON_REGIME_STOP_UNAVAILABLE,
        errors_module.REASON_START_COMMAND_FAILED,
        errors_module.REASON_STOP_COMMAND_FAILED,
    ],
)
async def test_every_registered_reason_publishes_itself(reason):
    """Each registered reason reaches the client unchanged."""
    exc = PublicDetailHTTPException(status_code=503, detail=reason)

    response = await http_exception_handler_custom(_request(), exc)

    assert _body(response)["detail"] == reason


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


async def test_the_masked_5xx_logs_the_real_detail_under_the_same_reference_id():
    """The mask's two halves stay joined.

    The client gets an id; the server log must carry the SAME id next to the
    real detail, or the id is useless to support.
    """
    capture = _capture("api.depthsight_api")
    try:
        exc = FastAPIHTTPException(status_code=500, detail=LEAKY_DETAIL)
        response = await http_exception_handler_custom(_request(), exc)
    finally:
        _release("api.depthsight_api", capture)

    error_id = _body(response)["error_id"]
    assert error_id in capture.text
    assert LEAKY_DETAIL in capture.text
    assert LEAKY_DETAIL not in response.body.decode()


async def test_a_plain_5xx_and_a_public_detail_5xx_are_different_bodies():
    """The two branches must not overlap."""
    plain = await http_exception_handler_custom(
        _request(), FastAPIHTTPException(status_code=503, detail=LEAKY_DETAIL)
    )
    public = await http_exception_handler_custom(
        _request(), PublicDetailHTTPException(status_code=503, detail=SAFE_DETAIL)
    )

    assert plain.body != public.body


async def test_a_4xx_body_is_byte_for_byte_unchanged():
    """The opt-in must not touch the 4xx shape."""
    response = await http_exception_handler_custom(
        _request(), FastAPIHTTPException(status_code=404, detail="Task not found in DB")
    )

    assert response.body == b'{"error":"Task not found in DB","detail":null}'


@pytest.mark.parametrize("status_code", [200, 404, 499, 600, 700])
def test_a_status_outside_the_5xx_range_is_refused(status_code):
    """The opt-in is for 5xx and nothing else, at BOTH ends of the range.

    A status below 500 is a client error and must keep the normal body shape.
    A status above 599 is not a real HTTP status at all: it would answer the
    client with a code no browser, proxy or HTTP library knows how to read.
    Both are refused at construction, in the same place the detail is.
    """
    with pytest.raises(ValueError):
        PublicDetailHTTPException(status_code=status_code, detail=SAFE_DETAIL)


@pytest.mark.parametrize("status_code", [500, 502, 503, 599])
def test_every_status_inside_the_5xx_range_is_accepted(status_code):
    """The whole 5xx range is usable -- the guard is not too narrow."""
    exc = PublicDetailHTTPException(status_code=status_code, detail=SAFE_DETAIL)

    assert exc.status_code == status_code
    assert exc.detail == SAFE_DETAIL


# ---------------------------------------------------------------------------
# 3. The construction-time gates: the security boundary
# ---------------------------------------------------------------------------


def test_an_unregistered_detail_is_refused_at_construction():
    """A detail that is not a registered reason can never exist.

    This is what closes the alias hole: the refusal happens in the
    constructor, so it does not matter HOW the exception is built.
    """
    with pytest.raises(ValueError):
        PublicDetailHTTPException(status_code=503, detail=LEAKY_DETAIL)


def test_an_aliased_construction_cannot_publish_an_unregistered_detail():
    """THE ALIAS HOLE.

    `P = PublicDetailHTTPException; P(503, str(e))` is invisible to a scan of
    the call sites, so a source-level gate alone would let the leak through.
    The registry refuses it whatever the name used to build it.
    """
    Alias = PublicDetailHTTPException

    with pytest.raises(ValueError):
        Alias(status_code=503, detail=LEAKY_DETAIL)


def test_a_computed_detail_is_refused_at_construction():
    """A detail built at runtime is not a registered reason.

    The registry is VALUE-based, and that is the right axis: what reaches the
    client is the string, so what is checked is the string. A computed value
    that happens to equal a registered reason publishes that registered reason
    -- which is safe -- while a computed value that is NOT registered is
    refused outright.
    """
    computed = f"Failed to create genetic run: {LEAKY_DETAIL}"

    with pytest.raises(ValueError):
        PublicDetailHTTPException(status_code=503, detail=computed)


def test_a_computed_detail_that_equals_a_registered_reason_is_allowed():
    """The registry checks the VALUE, so a rebuilt registered reason is fine."""
    computed = "Notification service is " + "not configured."

    exc = PublicDetailHTTPException(status_code=503, detail=computed)

    assert exc.detail == SAFE_DETAIL


def test_a_4xx_cannot_take_the_opt_in():
    """A 4xx must keep the normal body shape, so the class refuses it."""
    with pytest.raises(ValueError):
        PublicDetailHTTPException(
            status_code=404, detail="Notification service is not configured."
        )


def test_the_registry_is_not_empty_and_holds_only_sentences():
    """The registry is the review gate, so it must be readable prose."""
    assert PUBLISHABLE_5XX_DETAILS
    for detail in PUBLISHABLE_5XX_DETAILS:
        assert isinstance(detail, str)
        assert detail.endswith(".")
        assert "Traceback" not in detail
        assert "  File \"" not in detail


def test_every_registered_reason_is_reachable_from_a_call_site():
    """A registered reason nobody publishes is dead weight -- and a sign that
    the registry and the routes have drifted apart."""
    published = {
        value
        for _, call in _opt_in_call_sites()
        for value in [_resolve_detail(call)]
        if value is not None
    }
    assert published == set(PUBLISHABLE_5XX_DETAILS)


# ---------------------------------------------------------------------------
# 4. The subclass is really routed to the custom handler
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
# 5. The measured production path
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
# 6. The source gates: which modules may opt in, and with what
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


def _detail_argument(call: ast.Call):
    for keyword in call.keywords:
        if keyword.arg == "detail":
            return keyword.value
    if len(call.args) >= 2:
        return call.args[1]
    return None


def _resolve_detail(call: ast.Call):
    """The string a call site would publish, or None if it is not resolvable.

    A literal resolves to itself. A NAME resolves to the module constant it
    names. Anything else -- an f-string, a call, a concatenation -- resolves
    to None, which is refused.
    """
    node = _detail_argument(call)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        value = getattr(errors_module, node.id, None)
        if isinstance(value, str):
            return value
    return None


def test_at_least_one_opt_in_call_site_exists():
    """Guards against the test suite passing because the class is unused."""
    assert _opt_in_call_sites(), "no PublicDetailHTTPException call site found"


def test_only_allow_listed_modules_opt_in():
    """A new module must be reviewed and added here on purpose."""
    used = {rel for rel, _ in _opt_in_call_sites()}
    assert used <= ALLOWED_OPT_IN_FILES, (
        f"these modules opted in without review: {sorted(used - ALLOWED_OPT_IN_FILES)}"
    )


def test_every_call_site_passes_a_registered_reason():
    """The reason at a call site must resolve to one the registry knows.

    A detail that does not resolve (an f-string, a call, a concatenation) or
    that resolves to something unregistered is refused: the registry check at
    construction is the real boundary, and this makes the failure a build
    failure instead of a runtime 500.
    """
    offenders = []
    for rel, call in _opt_in_call_sites():
        value = _resolve_detail(call)
        if value is None:
            offenders.append(f"{rel}: the detail does not resolve to a literal")
        elif value not in PUBLISHABLE_5XX_DETAILS:
            offenders.append(f"{rel}: {value!r} is not registered")
    assert not offenders, "; ".join(offenders)


def test_each_call_site_publishes_its_own_reason():
    """A call site must publish the reason that describes ITS condition.

    `test_the_strategy_command_sites_publish_their_reason` proves that all four
    reasons are present in the file and that four opt-in sites exist. This
    proves WHICH site publishes WHICH reason: a refused start must never be
    reported as a refused stop, and a count of four opt-in sites cannot tell
    two reasons apart.
    """
    source = (API_DIR / "routes" / "strategies.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    reasons_by_function = {}
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        found = set()
        for call in ast.walk(node):
            if not isinstance(call, ast.Call):
                continue
            if getattr(call.func, "id", None) != "PublicDetailHTTPException":
                continue
            detail = _detail_argument(call)
            if isinstance(detail, ast.Name):
                found.add(detail.id)
        if found:
            reasons_by_function[node.name] = found

    assert reasons_by_function["start_strategy_instance"] == {
        "REASON_DYNAMIC_SELECTION_UNAVAILABLE",
        "REASON_REGIME_STOP_UNAVAILABLE",
        "REASON_SCREENER_FEED_CANNOT_DELIVER_SYMBOL",
        "REASON_START_COMMAND_FAILED",
    }
    assert reasons_by_function["stop_strategy_instance"] == {
        "REASON_STOP_COMMAND_FAILED",
    }


def test_the_strategy_command_sites_publish_their_reason():
    """Both bot-command failures are deliberate conditions, not crashes.

    A refused Redis publish means the bot did not get the command. That is
    the one fact the operator needs, and the generic mask hides it.
    """
    source = (API_DIR / "routes" / "strategies.py").read_text(encoding="utf-8")
    assert source.count("raise PublicDetailHTTPException(") >= 4
    assert "detail=REASON_START_COMMAND_FAILED" in source
    assert "detail=REASON_STOP_COMMAND_FAILED" in source
    assert "detail=REASON_DYNAMIC_SELECTION_UNAVAILABLE" in source
    assert "detail=REASON_REGIME_STOP_UNAVAILABLE" in source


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
        if isinstance(node, ast.Constant) and node.value == "public_detail":
            offenders.append(f"string literal at line {node.lineno}")
    assert not offenders, "the opt-in must be a type: " + "; ".join(offenders)

    plain = FastAPIHTTPException(status_code=500, detail="x")
    assert not hasattr(plain, "public_detail")
    assert not hasattr(plain, "publish_detail")

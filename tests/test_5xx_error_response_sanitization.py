# tests/test_5xx_error_response_sanitization.py
"""No 5xx response may ever carry raw exception text to a client.

THE DEFECT THIS PINS
--------------------
`api/depthsight_api.py` -> `http_exception_handler_custom` returned
`{"error": exc.detail, "detail": None}` for EVERY status code. A route that
did `raise HTTPException(status_code=500, detail=str(e))` therefore shipped
the raw exception text -- a SQL statement, table and column names, bound
parameters and the caller's prompt -- straight to the client.

The measured worst case is `api/routes/discovery.py:162-171`: a broad
`except Exception` wraps `db.commit()` and raises
`HTTPException(500, detail=f"Failed to create genetic run: {str(e)}")`.

THE FIX
-------
The central HTTP exception handler now sanitizes `status_code >= 500`:
it logs the real detail server-side under a generated reference id and
returns a generic message plus that reference id. 4xx responses are left
byte-for-byte alone, and the Starlette default handler that serves 404/405
is untouched.

This file pins:
  * the handler is genuinely REGISTERED for the exception class routes raise
    (a handler that exists but is never registered fixes nothing);
  * a 5xx HTTPException whose detail carries SQL/table/column/parameters is
    sanitized and carries a reference id;
  * the real detail and the reference id are written to the server log;
  * the measured discovery.py path is covered end to end;
  * the production health shapes 401 / 405 / 404 are byte-for-byte unchanged;
  * 4xx and 422 wording is unchanged;
  * an unhandled exception still returns a generic message plus a reference
    id and logs the detail.
"""

import json
import logging
import re

import fastapi.exception_handlers
import pytest
from fastapi import HTTPException as FastAPIHTTPException
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.requests import Request

from api.depthsight_api import (
    app,
    http_exception_handler_custom,
    validation_exception_handler,
)

PROMPT = "CONFIDENTIAL-PROMPT-MARKER-abc123"

# The production-shaped error: SQL statement, table name, column names and
# the bound parameters carrying the caller's prompt.
LEAKY_DB_ERROR = (
    "(sqlalchemy.dialects.postgresql.asyncpg.Error) value too long for type "
    "character varying(36)\n"
    "[SQL: INSERT INTO genetic_runs (id, user_id, config_json) VALUES "
    "(%(id)s, %(user_id)s, %(config_json)s)]\n"
    "[parameters: {'config_json': 'CONFIDENTIAL-PROMPT-MARKER-abc123', "
    "'user_id': 7}]"
)

LEAKY_DETAIL = f"Failed to create genetic run: {LEAKY_DB_ERROR}"

# Nothing in this list may appear in a 5xx client-facing body.
SECRETS = (
    "INSERT INTO",
    "genetic_runs",
    "config_json",
    "sqlalchemy",
    "character varying(36)",
    PROMPT,
    "Failed to create genetic run",
)

REFERENCE_ID_RE = re.compile(r"^[0-9a-f]{32}$")
HEX32_RE = re.compile(r"\b[0-9a-f]{32}\b")
LOG_ERROR_ID_RE = re.compile(r"error_id=([0-9a-f]{32})")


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


def _request(path: str = "/api/v1/discovery/runs") -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "headers": [(b"host", b"testserver")],
            "client": ("1.2.3.4", 51000),
            "query_string": b"",
        }
    )


def _mount_temp_route(endpoint, path: str) -> APIRoute:
    """Mount a route on the REAL app so requests traverse its real handler
    registration, then remove it in a finally block."""
    route = APIRoute(path, endpoint, methods=["GET"])
    app.router.routes.insert(0, route)
    return route


def _unmount_temp_route(route: APIRoute) -> None:
    app.router.routes.remove(route)


def _assert_no_secrets(body: str) -> None:
    for secret in SECRETS:
        assert secret not in body, f"the 5xx body disclosed {secret!r}: {body}"


# ---------------------------------------------------------------------------
# 1. Registration: the handler under test is the one the app actually calls
# ---------------------------------------------------------------------------


def test_the_5xx_http_exception_handler_is_the_registered_one():
    """A handler that exists but is never registered fixes nothing.

    The app must route `fastapi.HTTPException` -- the class routes raise -- to
    `http_exception_handler_custom`. The Starlette base class keeps FastAPI's
    default handler, which is what produces the exact 404/405 bodies.
    """
    assert app.exception_handlers[FastAPIHTTPException] is http_exception_handler_custom
    assert app.exception_handlers[Exception] is validation_exception_handler
    assert (
        app.exception_handlers[StarletteHTTPException]
        is fastapi.exception_handlers.http_exception_handler
    )


# ---------------------------------------------------------------------------
# 2. A 5xx HTTPException is sanitized and carries a reference id
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [500, 502, 503])
async def test_a_5xx_http_exception_returns_generic_body_and_reference_id(status_code):
    """`api/depthsight_api.py` -> `http_exception_handler_custom`."""
    exc = FastAPIHTTPException(status_code=status_code, detail=LEAKY_DETAIL)

    response = await http_exception_handler_custom(_request(), exc)

    assert response.status_code == status_code
    body = response.body.decode()
    _assert_no_secrets(body)

    payload = json.loads(body)
    assert payload["error"] == "Internal Server Error"
    assert payload["detail"] == (
        "An unexpected error occurred. Quote the reference id when you contact support."
    )
    assert REFERENCE_ID_RE.fullmatch(payload["error_id"]), (
        f"the client must receive a generated reference id: {payload}"
    )


async def test_a_5xx_http_exception_logs_the_real_detail_with_the_reference_id():
    """The raw detail must move to the server log, joined by the reference id."""
    exc = FastAPIHTTPException(status_code=500, detail=LEAKY_DETAIL)

    handler = _capture("api.depthsight_api")
    try:
        response = await http_exception_handler_custom(_request(), exc)
    finally:
        _release("api.depthsight_api", handler)

    error_id = json.loads(response.body.decode())["error_id"]
    assert handler.lines, "the 5xx detail was not logged at all"
    assert "INSERT INTO genetic_runs" in handler.text, handler.text
    assert "config_json" in handler.text, handler.text
    assert PROMPT in handler.text, handler.text
    assert error_id in handler.text, (
        f"the server log must let support find the detail by reference id: {handler.text}"
    )


async def test_a_500_http_exception_from_a_route_is_sanitized_end_to_end():
    """The registered app handler, reached through a real route, sanitizes 500."""

    async def leaky_route():
        raise FastAPIHTTPException(status_code=500, detail=LEAKY_DETAIL)

    route = _mount_temp_route(leaky_route, "/__test_5xx_http_exception")
    try:
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            response = await client.get("/__test_5xx_http_exception")
    finally:
        _unmount_temp_route(route)

    assert response.status_code == 500
    _assert_no_secrets(response.text)
    payload = response.json()
    assert payload["error"] == "Internal Server Error"
    assert REFERENCE_ID_RE.fullmatch(payload["error_id"])


async def test_discovery_run_failure_is_sanitized_and_logged_with_the_reference_id(
    pro_user_client, mocker
):
    """`api/routes/discovery.py:162-171`, the measured residual path.

    `crud.create_genetic_run` (which wraps the DB write) raises the
    production-shaped SQLAlchemy error. The route catches it and raises
    `HTTPException(500, detail=f"Failed to create genetic run: {str(e)}")`.
    The client must receive none of it; the detail must be in the log next to
    the reference id the client was given.
    """
    mocker.patch(
        "api.crud.create_genetic_run", side_effect=RuntimeError(LEAKY_DB_ERROR)
    )

    handler = _capture("api.depthsight_api")
    try:
        response = await pro_user_client.post(
            "/api/v1/discovery/runs", json={"config_json": {"population_size": 50}}
        )
    finally:
        _release("api.depthsight_api", handler)

    assert response.status_code == 500, (
        f"expected the failure to surface as 500, got {response.status_code}: "
        f"{response.text}"
    )
    _assert_no_secrets(response.text)
    payload = response.json()
    assert payload["error"] == "Internal Server Error"
    error_id = payload["error_id"]
    assert REFERENCE_ID_RE.fullmatch(error_id)

    assert handler.lines, "the server-side detail was not logged"
    assert "INSERT INTO genetic_runs" in handler.text, handler.text
    assert PROMPT in handler.text, handler.text
    assert error_id in handler.text, handler.text


async def test_ai_chat_500_client_reference_id_is_the_id_that_logs_the_raw_error(
    free_user_client, mocker
):
    """`POST /api/v1/ai/chat` 500 path: ONE reference id, not two.

    Regression for the two-id split. The route used to mint id A, log the raw
    exception under A, and raise `HTTPException(detail="...(reference A).")`.
    The central handler then minted a fresh id B, logged only the pre-formatted
    reference-A string under B, and returned B to the client -- so the id in
    the response did not lead to the raw error in the server log. Now the
    route mints no id and raises the raw exception text; the central handler
    mints the single id, logs that raw detail under it, and returns the same
    id. The client body's id must equal the id in the log record that carries
    the raw exception text.
    """
    mocker.patch(
        "api.ai_assistant.get_chat_response",
        side_effect=RuntimeError(LEAKY_DB_ERROR),
    )
    route_logs = _capture("api.routes.ai")
    handler_logs = _capture("api.depthsight_api")
    try:
        response = await free_user_client.post(
            "/api/v1/ai/chat",
            json={
                "session_id": "s" * 36,
                "text_prompt": PROMPT,
                "mode": "advisor",
            },
        )
    finally:
        _release("api.routes.ai", route_logs)
        _release("api.depthsight_api", handler_logs)

    assert response.status_code == 500, response.text
    _assert_no_secrets(response.text)
    payload = response.json()
    error_id = payload["error_id"]
    assert REFERENCE_ID_RE.fullmatch(error_id), payload

    raw_exception_marker = LEAKY_DB_ERROR.splitlines()[0]
    raw_records = [
        line
        for line in route_logs.lines + handler_logs.lines
        if raw_exception_marker in line and PROMPT in line
    ]
    assert raw_records, (
        "the raw exception detail was not logged server-side: "
        f"route={route_logs.lines!r} handler={handler_logs.lines!r}"
    )

    ids_in_raw_log_records = {
        match.group(0) for line in raw_records for match in HEX32_RE.finditer(line)
    }
    assert ids_in_raw_log_records == {error_id}, (
        "the client body must carry the SAME reference id under which the raw "
        f"exception is logged. client={error_id} "
        f"logged={sorted(ids_in_raw_log_records)}"
    )

    handler_record_ids = {
        match.group(1)
        for line in handler_logs.lines
        for match in LOG_ERROR_ID_RE.finditer(line)
    }
    assert handler_record_ids == {error_id}, (
        f"the central handler logged {sorted(handler_record_ids)}, "
        f"but the client received {error_id}"
    )


# ---------------------------------------------------------------------------
# 3. The production health shapes are byte-for-byte unchanged
# ---------------------------------------------------------------------------


async def test_unauthenticated_resume_has_the_exact_401_body(test_client):
    response = await test_client.post("/api/v1/portfolio/positions/resume")

    assert response.status_code == 401
    assert response.content == b'{"error":"Not authenticated","detail":null}'


async def test_method_not_allowed_has_the_exact_405_body(test_client):
    response = await test_client.get("/api/v1/portfolio/positions/resume")

    assert response.status_code == 405
    assert response.content == b'{"detail":"Method Not Allowed"}'


async def test_bogus_route_has_the_exact_404_body(test_client):
    response = await test_client.get("/api/v1/__no_such_route_for_404_shape__")

    assert response.status_code == 404
    assert response.content == b'{"detail":"Not Found"}'


# ---------------------------------------------------------------------------
# 4. 4xx responses (and 422 validation) keep their current wording
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status_code, detail",
    [
        (400, "Bad request detail"),
        (403, "Forbidden detail"),
        (404, "Missing detail"),
        (409, "Conflict detail"),
    ],
)
async def test_4xx_http_exception_body_is_unchanged(status_code, detail):
    response = await http_exception_handler_custom(
        _request(), FastAPIHTTPException(status_code=status_code, detail=detail)
    )

    assert response.status_code == status_code
    expected = json.dumps({"error": detail, "detail": None}, separators=(",", ":"))
    assert response.body.decode() == expected


async def test_422_validation_wording_is_unchanged():
    """A request validation error is still FastAPI's default 422 shape."""

    async def echo(count: int):
        return {"count": count}

    route = _mount_temp_route(echo, "/__test_422_validation_shape")
    try:
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            response = await client.get(
                "/__test_422_validation_shape", params={"count": "not-an-int"}
            )
    finally:
        _unmount_temp_route(route)

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail, "the validation error must list its issues"
    issue = detail[0]
    assert issue["type"] == "int_parsing"
    assert issue["loc"] == ["query", "count"]
    assert "valid integer" in issue["msg"]


# ---------------------------------------------------------------------------
# 5. An unhandled exception still returns a generic message + reference id
# ---------------------------------------------------------------------------


async def test_an_unhandled_exception_returns_generic_message_reference_id_and_logs_detail():
    """`api/depthsight_api.py` -> `validation_exception_handler` (registered
    for `Exception`). The generic body and the reference id must survive, and
    the raw detail must be in the server log under that reference id."""

    async def exploding_route():
        raise RuntimeError(LEAKY_DETAIL)

    route = _mount_temp_route(exploding_route, "/__test_unhandled_exception")
    handler = _capture("api.depthsight_api")
    try:
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            response = await client.get("/__test_unhandled_exception")
    finally:
        _unmount_temp_route(route)
        _release("api.depthsight_api", handler)

    assert response.status_code == 500
    _assert_no_secrets(response.text)
    payload = response.json()
    assert payload["error"] == "Internal Server Error"
    assert payload["detail"] == (
        "An unexpected error occurred. Quote the reference id when you contact support."
    )
    error_id = payload["error_id"]
    assert REFERENCE_ID_RE.fullmatch(error_id)

    assert handler.lines, "the unhandled exception was not logged"
    assert "INSERT INTO genetic_runs" in handler.text, handler.text
    assert PROMPT in handler.text, handler.text
    assert error_id in handler.text, handler.text

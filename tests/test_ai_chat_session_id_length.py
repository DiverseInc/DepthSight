# tests/test_ai_chat_session_id_length.py
"""The AI chat session id must be bounded at the boundary, and an unexpected
server error must never disclose the SQL, the table or the caller's prompt.

THE DEFECT THIS PINS (measured against production on 2026-11-13)
----------------------------------------------------------------
`POST /api/v1/ai/chat` returned HTTP 500 with the raw SQLAlchemy error in the
response body whenever `session_id` was longer than 36 characters -- the width
of `ai_chat_messages.session_id` (VARCHAR(36)).

Measured boundary, exact: 34, 35 and 36 characters -> 200. 37, 38, 40 and 64
-> 500, with this shape of body:

    {"error": "Internal Server Error",
     "detail": "(sqlalchemy.dialects.postgresql.asyncpg.Error) value too long
                for type character varying(36)\\n[SQL: INSERT INTO
                ai_chat_messages (id, user_id, session_id, role, content,
                created_at, image_base64, image_mime_type) VALUES (...)]"}

So the disclosed body carried the table name, all eight column names, the user
id, the session id, the role and THE CALLER'S FULL PROMPT TEXT. No JWT,
password or key was exposed -- the disclosure is the schema and the prompt.

Two INDEPENDENT defects produced that body:

  1. `api/schemas.py` constrained `session_id` to nothing, so pydantic never
     rejected it and the narrow column raised at INSERT time;
  2. the global unhandled-exception handler put `str(exc)` in the response, so
     the SQLAlchemy error -- SQL text AND bound parameters -- reached the
     client.

Fixing (1) alone moves the failure to a clean 422. Fixing (2) alone hides the
disclosure but the request still 500s. BOTH are asserted below, because either
one alone is a half-fix.

A THIRD route to the same disclosure was found by an independent audit of this
branch: `api/routes/ai.py` wrote the raw exception text into the assistant's
message row, COMMITTED it, and `GET /api/v1/ai/chat/history/{session_id}` then
served that row back (and the Co-Pilot renders it in a bubble). The 500 body
was already generic, but the stored row still carried the SQL and the prompt.
It is fixed here too, and asserted.

WHAT THIS CLOSES, PRECISELY
----------------------------
The MEASURED path no longer discloses: `POST /api/v1/ai/chat` (both the 500
body and the row it stores) and `GET /api/v1/ai/chat/history/{session_id}`
(which serves that stored row back). A SQLAlchemy error on those two routes no
longer puts the SQL statement, the column list or the bound parameters -- the
caller's prompt -- into a client-visible body.

WHAT THIS DOES NOT CLOSE (RESIDUAL -- a separate decision, deliberately NOT
taken here)
----------------------------------------------------------------------------
The `HTTPException` channel is still open. `api/depthsight_api.py:2202-2206`
returns `{"error": exc.detail}`, so any `raise HTTPException(..., detail=str(e))`
still ships the raw exception text to the client. Measured: 22 `detail=str(...)`
sites in 9 files -- `api/hft_router.py` x4, `api/simulation_router.py` x8,
`api/routes/admin.py` x2, `api/routes/ai.py` x2, `api/routes/affiliate.py` x1,
`api/routes/api_keys.py` x1, `api/routes/backtests.py` x1,
`api/routes/model_lab.py` x1, `api/routes/strategies.py` x2 -- plus
`detail=f"...{e}..."` sites in `api/routes/discovery.py:170`,
`api/routes/diagnostics.py`, `api/routes/portfolio.py`, `api/routes/tasks.py`,
`api/ai_assistant.py` and `api/depthsight_api.py:770`, and the JSON-RPC error
message at `api/mcp_memory_server.py:146`.

OBSERVATION, NOT A GUARANTEE: most of the sampled try-blocks do NOT wrap a
database write (they wrap Redis/Celery publishes and outbound HTTP calls), so
SQL text is unlikely on those paths. But that does not hold universally:
`api/routes/discovery.py:162-171` wraps `db.add`/`db.commit` in a broad
`except Exception` and ships `str(e)`, so THAT path can carry SQL text and
bound parameters. Closing the channel is a wider change across the
admin/simulation surface and needs its own decision.

WHAT IS DELIBERATELY NOT IN SCOPE
---------------------------------
`ai_chat_messages.session_id` stays VARCHAR(36). Widening the column is an
undecided product decision, so there is NO migration here. The fix is at the
boundary: a session id longer than the column is a CLIENT error (422), not a
server error.

The Co-Pilot's own session id is `uuidv4()` -- exactly 36 characters, the
column limit with zero headroom -- so the shipped UI is unaffected; this
guards API clients and integrators that compose a session id from a prefix.

The id also enters as a PATH PARAMETER on the two history routes
(`api/routes/ai.py`), which are not schema fields, so the bound is declared
on the parameter itself. Without that, the SAME value would be a clean 422
on `POST /api/v1/ai/chat` and an unbounded id on
`GET /api/v1/ai/chat/history/{session_id}`.

RECORDED CONSEQUENCES (each one is a real change, not a footnote)
----------------------------------------------------------------
* `min_length=1` makes `session_id=""` a 422. It used to reach
  `api/ai_assistant.py:1464-1466`, which generated a uuid4 when the id was
  empty. That branch is now dead for HTTP callers. No shipped client sends
  "": the frontend sends `uuidv4()` (36), the PWA sends `session-<timestamp>`
  (21) and `pwa/services/geminiService.ts` sends `placeholder_session_id`
  (23) -- all inside the bound.
* The detail now goes to the SERVER LOG. `logger.exception` writes the
  exception, its traceback and its bound parameters -- the caller's prompt --
  to `logs/api.log` and to stdout. That is a deliberate data-flow change: the
  prompt moves from the client to the server log, and it is asserted by a
  test rather than left implicit.
* The six `api/hub_router.py` routes now answer 422 for a >36-character
  `topic_id` where they used to answer 404 (like, delete, verify, unverify),
  200 (comments) or a route-dependent error (comments POST). That is a
  behaviour change; it is correct -- `hub_topics.id` is VARCHAR(36) -- and it
  is the point of the change.
* `api/routes/gamification.py`'s `general_exception_handler_custom` is
  LATENT: it is imported at `api/depthsight_api.py:193` but only
  `RateLimitExceeded` is registered on the app (`:1537`), so it cannot have
  served the disclosed 500. It is fixed anyway because it is a latent leak if
  anyone ever registers it, but it is NOT part of the measured production
  path and its tests guard code the app never calls.
"""

import logging

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
from starlette.requests import Request

from api import schemas
from api.database import get_db
from api.routes.gamification import general_exception_handler_custom

# ai_chat_messages.session_id is VARCHAR(36).
MAX_SESSION_ID = 36

# A synthetic marker. It stands in for the caller's own prompt text, which is
# the thing that leaked.
PROMPT = "CONFIDENTIAL-PROMPT-MARKER-abc123"

# The shape of the production error, reproduced faithfully: the SQL statement,
# the column list and the BOUND PARAMETERS (which carry the prompt).
LEAKY_DB_ERROR = (
    "(sqlalchemy.dialects.postgresql.asyncpg.Error) value too long for type "
    "character varying(36)\n"
    "[SQL: INSERT INTO ai_chat_messages (id, user_id, session_id, role, "
    "content, created_at, image_base64, image_mime_type) VALUES (%(id)s, "
    "%(user_id)s, %(session_id)s, %(role)s, %(content)s, %(created_at)s, "
    "%(image_base64)s, %(image_mime_type)s)]\n"
    "[parameters: {'session_id': 'sssssssssssssssssssssssssssssssssss', "
    "'role': 'user', 'content': 'CONFIDENTIAL-PROMPT-MARKER-abc123'}]"
)

# Nothing in this list may ever appear in a client-facing error body.
SECRETS = (
    "ai_chat_messages",
    "INSERT INTO",
    "image_base64",
    "image_mime_type",
    "character varying(36)",
    "sqlalchemy",
    PROMPT,
)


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
    """Attach a capture handler to one logger and return it.

    A handler on the logger itself is used (rather than `caplog`) so the
    capture does not depend on the record propagating to the root logger.
    """
    handler = _LogCapture()
    logging.getLogger(logger_name).addHandler(handler)
    return handler


def _release(logger_name: str, handler: _LogCapture) -> None:
    logging.getLogger(logger_name).removeHandler(handler)


def _request(path: str = "/api/v1/leaderboard") -> Request:
    """A minimal real Starlette Request -- the handlers read method and path."""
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


def _no_raise_client(app, source_client) -> AsyncClient:
    """A client that does NOT re-raise the server error.

    Starlette's ServerErrorMiddleware sends the 500 response and then re-raises
    the exception so the server can log it. httpx re-raises it too unless
    `raise_app_exceptions=False`, which is how a real client sees the body.
    """
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    client = AsyncClient(transport=transport, base_url="http://testserver")
    authorization = source_client.headers.get("authorization")
    assert authorization, "the source client must be authenticated"
    client.headers.update({"Authorization": authorization})
    return client


# ---------------------------------------------------------------------------
# 1. The boundary: 37 characters is a CLIENT error, not a server error
# ---------------------------------------------------------------------------


async def test_a_37_character_session_id_is_rejected_with_422_not_500(
    free_user_client, mocker
):
    """`api/schemas.py` -> `AIChatRequest.session_id`.

    The request body of POST /api/v1/ai/chat. The rejection happens in
    pydantic, BEFORE the route runs, so the database is never touched and the
    narrow VARCHAR(36) column never raises.
    """
    chat = mocker.patch(
        "api.ai_assistant.get_chat_response",
        return_value=schemas.AIChatResponse(
            text_response="ok", session_id="s" * MAX_SESSION_ID
        ),
    )

    response = await free_user_client.post(
        "/api/v1/ai/chat",
        json={"session_id": "s" * 37, "text_prompt": PROMPT, "mode": "advisor"},
    )

    assert response.status_code == 422, (
        "a 37-character session_id must be a 422 (client error), not a "
        f"{response.status_code}: {response.text}"
    )
    # The route never ran: no AI call, no INSERT.
    chat.assert_not_called()


async def test_the_init_session_endpoint_rejects_a_37_character_session_id(
    free_user_client,
):
    """`api/schemas.py` -> `AIChatInitSessionRequest.session_id`.

    The second request body that reaches the same column
    (POST /api/v1/ai/chat/history/init).
    """
    response = await free_user_client.post(
        "/api/v1/ai/chat/history/init",
        json={"session_id": "s" * 37, "initial_message": "hello"},
    )

    assert response.status_code == 422, (
        "a 37-character session_id must be a 422 (client error), not a "
        f"{response.status_code}: {response.text}"
    )


def test_the_message_schema_rejects_a_37_character_session_id():
    """`api/schemas.py` -> `AIChatMessageCreate.session_id`.

    This is the schema the chat route builds and hands to
    `crud.create_chat_message`, which is where the INSERT happens. It is
    asserted directly because it is a nested model, not a request body.
    """
    with pytest.raises(ValidationError):
        schemas.AIChatMessageCreate(
            session_id="s" * 37, role="user", content="hello"
        )

    accepted = schemas.AIChatMessageCreate(
        session_id="s" * MAX_SESSION_ID, role="user", content="hello"
    )
    assert accepted.session_id == "s" * MAX_SESSION_ID


async def test_a_36_character_session_id_is_still_accepted(free_user_client, mocker):
    """The boundary must not move in the wrong direction.

    36 characters is the column width, so it is still valid and must still
    work end to end.
    """
    session_id = "s" * MAX_SESSION_ID
    chat = mocker.patch(
        "api.ai_assistant.get_chat_response",
        return_value=schemas.AIChatResponse(
            text_response="ok", session_id=session_id
        ),
    )

    response = await free_user_client.post(
        "/api/v1/ai/chat",
        json={"session_id": session_id, "text_prompt": PROMPT, "mode": "advisor"},
    )

    assert response.status_code == 200, (
        f"a {MAX_SESSION_ID}-character session_id must still be accepted: "
        f"{response.text}"
    )
    assert response.json()["session_id"] == session_id
    chat.assert_awaited_once()


# ---------------------------------------------------------------------------
# 1b. The same id enters as a PATH PARAMETER on the history routes
# ---------------------------------------------------------------------------


async def test_the_chat_history_path_rejects_a_37_character_session_id(
    free_user_client,
):
    """`api/routes/ai.py` -> the `session_id` PATH parameter of the GET route.

    A path parameter is not a schema field, so the bound has to be declared on
    the parameter itself. Without it the id is unbounded at this entry point.
    """
    response = await free_user_client.get(f"/api/v1/ai/chat/history/{'s' * 37}")

    assert response.status_code == 422, (
        "a 37-character session_id in the path must be a 422 (client error), "
        f"not a {response.status_code}: {response.text}"
    )


async def test_the_chat_history_path_accepts_a_36_character_session_id(
    free_user_client,
):
    """The path bound must not move in the wrong direction either."""
    response = await free_user_client.get(
        f"/api/v1/ai/chat/history/{'s' * MAX_SESSION_ID}"
    )

    assert response.status_code == 200, (
        f"a {MAX_SESSION_ID}-character session_id in the path must still be "
        f"accepted: {response.text}"
    )
    assert response.json()["data"] == []


async def test_the_chat_history_delete_path_rejects_a_37_character_session_id(
    free_user_client,
):
    """`api/routes/ai.py` -> the `session_id` PATH parameter of the DELETE route."""
    response = await free_user_client.delete(f"/api/v1/ai/chat/history/{'s' * 37}")

    assert response.status_code == 422, (
        "a 37-character session_id in the path must be a 422 (client error), "
        f"not a {response.status_code}: {response.text}"
    )


async def test_the_chat_history_delete_path_accepts_a_36_character_session_id(
    free_user_client,
):
    """The delete path bound must not move in the wrong direction either."""
    response = await free_user_client.delete(
        f"/api/v1/ai/chat/history/{'s' * MAX_SESSION_ID}"
    )

    assert response.status_code == 204, (
        f"a {MAX_SESSION_ID}-character session_id in the path must still be "
        f"accepted: {response.status_code} {response.text}"
    )


# ---------------------------------------------------------------------------
# 1c. The other String(36) path ids: the agent memory id and the hub topic id
# ---------------------------------------------------------------------------


def _hub_app():
    """A minimal app that mounts the REAL hub router.

    The hub router is only mounted on the main app when IS_CENTRAL_HUB is
    true, so the main app cannot serve these routes in the test environment.
    The router object itself -- the route signatures under test -- is the
    product code.
    """
    from fastapi import FastAPI

    from api.hub_router import router as hub_router

    mini = FastAPI()
    mini.include_router(hub_router)
    # The hub routes that carry a rate limit read the limiter off the app.
    from api.depthsight_api import limiter

    mini.state.limiter = limiter
    return mini


def _db_override(session):
    """A FastAPI generator dependency override for `session`.

    It MUST be an async generator function. `lambda: _yield_session(session)`
    does not work: FastAPI calls the override and awaits its result, so the
    lambda hands the route an async generator object instead of a session.
    The route then fails inside its own try/except and returns a 500 --
    which looks exactly like a broken product and is not one.
    """

    async def override():
        yield session

    return override


async def test_the_memory_path_rejects_a_37_character_memory_id(free_user_client):
    """`api/routes/ai.py` -> the `memory_id` PATH parameter.

    `agent_memories.id` is a VARCHAR(36) uuid4 primary key, the same shape of
    id as the chat session id, so it gets the same bound.
    """
    response = await free_user_client.delete(f"/api/v1/ai/memories/{'s' * 37}")

    assert response.status_code == 422, (
        "a 37-character memory_id in the path must be a 422 (client error), "
        f"not a {response.status_code}: {response.text}"
    )


async def test_the_memory_path_accepts_a_36_character_memory_id(free_user_client):
    """The memory path bound must not move in the wrong direction.

    The status asserted here is the one the route returns TODAY for a
    well-formed id that does not exist: 404, "Memory not found or not owned
    by user". Measured against the running app before the bound was added.
    """
    response = await free_user_client.delete(
        f"/api/v1/ai/memories/{'s' * MAX_SESSION_ID}"
    )

    assert response.status_code == 404, (
        f"a {MAX_SESSION_ID}-character memory_id must still reach the route: "
        f"{response.status_code} {response.text}"
    )
    assert response.json()["error"] == "Memory not found or not owned by user"


async def test_the_hub_topic_path_rejects_a_37_character_topic_id(db_session):
    """`api/hub_router.py` -> the `topic_id` PATH parameter (GET comments)."""
    mini = _hub_app()
    mini.dependency_overrides[get_db] = _db_override(db_session)

    transport = ASGITransport(app=mini, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(f"/api/v1/hub/topics/{'s' * 37}/comments")

    assert response.status_code == 422, (
        "a 37-character topic_id in the path must be a 422 (client error), "
        f"not a {response.status_code}: {response.text}"
    )


async def test_the_hub_topic_path_accepts_a_36_character_topic_id(db_session):
    """The hub topic path bound must not move in the wrong direction.

    The status asserted here is the one the route returns TODAY for a
    well-formed id that does not exist: 200 with an empty list. Measured
    against the running app before the bound was added.
    """
    mini = _hub_app()
    mini.dependency_overrides[get_db] = _db_override(db_session)

    transport = ASGITransport(app=mini, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(f"/api/v1/hub/topics/{'s' * MAX_SESSION_ID}/comments")

    assert response.status_code == 200, (
        f"a {MAX_SESSION_ID}-character topic_id must still reach the route: "
        f"{response.status_code} {response.text}"
    )
    assert response.json() == []


async def test_the_hub_topic_delete_path_rejects_a_37_character_topic_id(db_session):
    """`api/hub_router.py` -> the `topic_id` PATH parameter (DELETE topic)."""
    mini = _hub_app()
    mini.dependency_overrides[get_db] = _db_override(db_session)

    transport = ASGITransport(app=mini, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.delete(f"/api/v1/hub/topics/{'s' * 37}")

    assert response.status_code == 422, (
        "a 37-character topic_id in the path must be a 422 (client error), "
        f"not a {response.status_code}: {response.text}"
    )


async def test_the_hub_topic_delete_path_accepts_a_36_character_topic_id(db_session):
    """The hub delete path bound must not move in the wrong direction.

    The status asserted here is the one the route returns TODAY for a
    well-formed id that does not exist: 404, "Topic not found." Measured
    against the running app before the bound was added.
    """
    mini = _hub_app()
    mini.dependency_overrides[get_db] = _db_override(db_session)

    transport = ASGITransport(app=mini, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.delete(f"/api/v1/hub/topics/{'s' * MAX_SESSION_ID}")

    assert response.status_code == 404, (
        f"a {MAX_SESSION_ID}-character topic_id must still reach the route: "
        f"{response.status_code} {response.text}"
    )
    # This mini app carries FastAPI's default HTTPException body ({"detail":
    # ...}); the main app's custom handler is not mounted here.
    assert response.json()["detail"] == "Topic not found."


# ---------------------------------------------------------------------------
# 1d. The remaining hub topic routes: the bound is on every one of them
# ---------------------------------------------------------------------------


async def test_the_hub_like_path_rejects_a_37_character_topic_id(db_session):
    """`api/hub_router.py` -> the `topic_id` PATH parameter (POST /like)."""
    mini = _hub_app()
    mini.dependency_overrides[get_db] = _db_override(db_session)

    transport = ASGITransport(app=mini, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(f"/api/v1/hub/topics/{'s' * 37}/like")

    assert response.status_code == 422, (
        "a 37-character topic_id in the path must be a 422 (client error), "
        f"not a {response.status_code}: {response.text}"
    )


async def test_the_hub_comment_path_rejects_a_37_character_topic_id(db_session):
    """`api/hub_router.py` -> the `topic_id` PATH parameter (POST /comments).

    The body is VALID on purpose: an invalid body would also produce a 422,
    and the test would pass for the wrong reason.
    """
    mini = _hub_app()
    mini.dependency_overrides[get_db] = _db_override(db_session)

    transport = ASGITransport(app=mini, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(
            f"/api/v1/hub/topics/{'s' * 37}/comments",
            json={"author_name": "probe", "text": "hello"},
        )

    assert response.status_code == 422, (
        "a 37-character topic_id in the path must be a 422 (client error), "
        f"not a {response.status_code}: {response.text}"
    )


async def test_the_hub_verify_path_rejects_a_37_character_topic_id(db_session):
    """`api/hub_router.py` -> the `topic_id` PATH parameter (POST /verify)."""
    mini = _hub_app()
    mini.dependency_overrides[get_db] = _db_override(db_session)

    transport = ASGITransport(app=mini, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(f"/api/v1/hub/topics/{'s' * 37}/verify")

    assert response.status_code == 422, (
        "a 37-character topic_id in the path must be a 422 (client error), "
        f"not a {response.status_code}: {response.text}"
    )


async def test_the_hub_unverify_path_rejects_a_37_character_topic_id(db_session):
    """`api/hub_router.py` -> the `topic_id` PATH parameter (POST /unverify)."""
    mini = _hub_app()
    mini.dependency_overrides[get_db] = _db_override(db_session)

    transport = ASGITransport(app=mini, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post(f"/api/v1/hub/topics/{'s' * 37}/unverify")

    assert response.status_code == 422, (
        "a 37-character topic_id in the path must be a 422 (client error), "
        f"not a {response.status_code}: {response.text}"
    )


# ---------------------------------------------------------------------------
# 2b. The error message STORED IN THE DATABASE is client-visible too
# ---------------------------------------------------------------------------


async def test_the_stored_error_message_does_not_disclose_the_exception(
    free_user_client, mocker
):
    """`api/routes/ai.py` -> the error message written into `ai_chat_messages`.

    The raw exception text used to be written into the assistant's message
    row and COMMITTED. That row is then served back by
    `GET /api/v1/ai/chat/history/{session_id}` and rendered in the Co-Pilot
    bubble, so a SQLAlchemy error put the SQL statement, its column list and
    the bound parameters -- the caller's prompt -- into a client-visible
    body, even though the 500 response itself was already generic.
    """
    mocker.patch(
        "api.ai_assistant.get_chat_response", side_effect=RuntimeError(LEAKY_DB_ERROR)
    )
    session_id = "s" * MAX_SESSION_ID

    response = await free_user_client.post(
        "/api/v1/ai/chat",
        json={"session_id": session_id, "text_prompt": PROMPT, "mode": "advisor"},
    )

    assert response.status_code == 500, (
        f"the request was expected to fail, got {response.status_code}: "
        f"{response.text}"
    )
    assert "ai_chat_messages" not in response.text
    assert PROMPT not in response.text

    history = await free_user_client.get(f"/api/v1/ai/chat/history/{session_id}")
    assert history.status_code == 200, (
        f"the history must still be readable: {history.status_code} {history.text}"
    )

    # Only the assistant's message is under test: the user's own prompt is
    # stored in their own history by design.
    assistant_messages = [
        message for message in history.json()["data"] if message["role"] == "assistant"
    ]
    assert assistant_messages, "the error message must still be stored"

    for message in assistant_messages:
        content = message["content"]
        assert "ai_chat_messages" not in content, f"the stored row disclosed the table: {content}"
        assert "INSERT INTO" not in content, f"the stored row disclosed the SQL: {content}"
        assert PROMPT not in content, f"the stored row disclosed the prompt: {content}"
        assert "Sorry, an error occurred" in content


async def test_the_ai_chat_error_is_logged_server_side(free_user_client, mocker):
    """`api/routes/ai.py` -> the error is still diagnosable server-side.

    The detail moved OUT of the client-visible row and INTO the log. That is
    a deliberate data-flow change: the caller's prompt is now written to the
    server log (and to stdout) with the traceback.
    """
    mocker.patch(
        "api.ai_assistant.get_chat_response", side_effect=RuntimeError(LEAKY_DB_ERROR)
    )

    handler = _capture("api.routes.ai")
    try:
        response = await free_user_client.post(
            "/api/v1/ai/chat",
            json={
                "session_id": "s" * MAX_SESSION_ID,
                "text_prompt": PROMPT,
                "mode": "advisor",
            },
        )
    finally:
        _release("api.routes.ai", handler)

    assert response.status_code == 500
    assert handler.lines, "the unexpected error was not logged at all"
    assert "ai_chat_messages" in handler.text, (
        f"the log does not carry the detail: {handler.text}"
    )
    assert PROMPT in handler.text, (
        f"the log does not carry the detail: {handler.text}"
    )


# ---------------------------------------------------------------------------
# 2. An unexpected server error must not disclose anything
# ---------------------------------------------------------------------------


async def test_an_unexpected_db_error_does_not_disclose_the_sql_or_the_prompt(
    app, free_user_client, mocker
):
    """`api/depthsight_api.py` -> the global unhandled-exception handler.

    The DB write is made to fail with the PRODUCTION error text (table name,
    column list, bound parameters carrying the prompt). The client must get a
    generic 500 and a correlation id -- never the error text.
    """
    mocker.patch(
        "api.crud.create_chat_message", side_effect=RuntimeError(LEAKY_DB_ERROR)
    )

    async with _no_raise_client(app, free_user_client) as client:
        response = await client.post(
            "/api/v1/ai/chat",
            json={
                "session_id": "s" * MAX_SESSION_ID,
                "text_prompt": PROMPT,
                "mode": "advisor",
            },
        )

    assert response.status_code == 500, (
        f"the request was expected to fail, got {response.status_code}: "
        f"{response.text}"
    )

    body = response.text
    for secret in SECRETS:
        assert secret not in body, (
            f"the error body disclosed {secret!r}: {body}"
        )

    payload = response.json()
    assert payload["error"] == "Internal Server Error"
    assert payload.get("error_id"), "the client must be given a correlation id"


async def test_the_unexpected_error_is_logged_server_side(
    app, free_user_client, mocker
):
    """`api/depthsight_api.py` -> the global unhandled-exception handler.

    The detail must move from the client to the server log: it is still
    diagnosable, it is just no longer disclosed.
    """
    mocker.patch(
        "api.crud.create_chat_message", side_effect=RuntimeError(LEAKY_DB_ERROR)
    )

    handler = _capture("api.depthsight_api")
    try:
        async with _no_raise_client(app, free_user_client) as client:
            response = await client.post(
                "/api/v1/ai/chat",
                json={
                    "session_id": "s" * MAX_SESSION_ID,
                    "text_prompt": PROMPT,
                    "mode": "advisor",
                },
            )
    finally:
        _release("api.depthsight_api", handler)

    assert response.status_code == 500
    assert handler.lines, "the unexpected error was not logged at all"
    assert "ai_chat_messages" in handler.text, (
        f"the log does not carry the detail: {handler.text}"
    )
    assert PROMPT in handler.text, (
        f"the log does not carry the detail: {handler.text}"
    )


async def test_the_gamification_handler_does_not_disclose_the_exception():
    """`api/routes/gamification.py` -> `general_exception_handler_custom`.

    The same `str(exc)` pattern, in its own handler. It is asserted directly:
    this handler is not registered on the app (only `RateLimitExceeded` is),
    so there is no route that reaches it.
    """
    try:
        raise RuntimeError(LEAKY_DB_ERROR)
    except RuntimeError as exc:
        response = await general_exception_handler_custom(_request(), exc)

    assert response.status_code == 500
    body = response.body.decode()
    for secret in SECRETS:
        assert secret not in body, f"the error body disclosed {secret!r}: {body}"
    assert response.body and b"error_id" in response.body


async def test_the_gamification_handler_logs_the_detail_server_side():
    """`api/routes/gamification.py` -> `general_exception_handler_custom`."""
    handler = _capture("api.routes.gamification")
    try:
        try:
            raise RuntimeError(LEAKY_DB_ERROR)
        except RuntimeError as exc:
            await general_exception_handler_custom(_request(), exc)
    finally:
        _release("api.routes.gamification", handler)

    assert handler.lines, "the unexpected error was not logged at all"
    assert "ai_chat_messages" in handler.text, (
        f"the log does not carry the detail: {handler.text}"
    )
    assert PROMPT in handler.text, (
        f"the log does not carry the detail: {handler.text}"
    )

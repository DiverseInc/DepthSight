# api/errors.py
"""Error types shared by the API surface.

THE PROBLEM THIS SOLVES
------------------------
`api/depthsight_api.py` -> `http_exception_handler_custom` masks EVERY 5xx
body, so that a route doing `raise HTTPException(500, detail=str(e))` can
never ship a stack trace, a SQL statement or a bound parameter to a client.
That mask is correct and must stay.

But a DELIBERATE 5xx is not an internal error.  "Notification service is not
configured." is a configuration gap the operator can act on, and the mask
turns it into "An unexpected error occurred. Quote the reference id when you
contact support." -- which tells the reader nothing and hides the one fact
that would fix it.  That was measured on production on 2026-12-19:
`GET /api/v1/notifications/vapid_public_key` answered 503 with the generic
body while the route's own detail ("Notification service is not configured.")
was discarded.

THE RULE
--------
Masking stays the DEFAULT.  A 5xx publishes its own detail only when the
route raises `PublicDetailHTTPException`, and then only because a human
wrote that detail as a fixed string.

The detail MUST be a literal.  Interpolating an exception (`detail=str(e)`)
would turn this class into the leak the mask exists to prevent, so
`tests/test_public_detail_5xx.py` walks every call site in `api/` and fails
the build if any of them passes a computed value.
"""

try:
    from fastapi import HTTPException
except ModuleNotFoundError:  # pragma: no cover - mirrors api/depthsight_api.py
    # FastAPI is optional for a few script-style entry points. Keep this
    # module importable there; without an app there are no routes to raise.
    class HTTPException(Exception):  # type: ignore[no-redef]
        status_code = 0
        detail = ""


class PublicDetailHTTPException(HTTPException):
    """A 5xx whose detail is safe to publish verbatim.

    Use it ONLY for a deliberate, hand-written condition -- a missing
    configuration, an unavailable dependency, a refused upstream command.
    Never use it for an unexpected error: those keep the generic body and the
    reference id.
    """

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(status_code=status_code, detail=detail)


def http_reason_phrase(status_code: int) -> str:
    """The HTTP reason phrase for a status code ("Service Unavailable").

    Used as the `error` label of a published-detail 5xx so the body never
    claims "Internal Server Error" for a condition that is not one.
    """
    try:
        from http import HTTPStatus

        return HTTPStatus(status_code).phrase
    except ValueError:  # pragma: no cover - non-standard status codes
        return "Service Unavailable"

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

THE SAME MASK ALSO HIDES MAIN'S OWN DELIBERATE REFUSALS.  The API refuses a
DYNAMIC symbol selection and a regime-change stop with an explanation the
customer can act on, and on `main` both explanations are masked into
"Internal Server Error".  Measured consequence: after merging PR #54 onto
main, 7 of PR #54's own new tests fail because they assert the message and
not just the status.

THE RULE
--------
Masking stays the DEFAULT.  A 5xx publishes its own reason only when the
route raises `PublicDetailHTTPException`, and then only with a reason that
is REGISTERED below.

WHY THE REASONS ARE A REGISTRY AND NOT A STYLE RULE
----------------------------------------------------
The registry is the security boundary, and it is enforced at CONSTRUCTION,
not by inspection:

  * the detail must be one of `PUBLISHABLE_5XX_DETAILS` -- a fixed tuple of
    hand-written strings.  Anything else is refused before the exception can
    exist, so `str(e)`, a concatenation, or a value smuggled in through an
    alias can never reach a client;
  * the status code must be a 5xx -- a 4xx keeps the normal body shape.

A source scan cannot enforce that on its own: `P = PublicDetailHTTPException;
P(503, str(e))` is invisible to a scan of the call sites, and that is exactly
the hole that would let a leak through.  The registry closes it regardless of
how the exception is built.  `tests/test_public_detail_5xx.py` checks both:
the runtime refusal AND that every call site passes a registered reason.
"""

try:
    from fastapi import HTTPException
except ModuleNotFoundError:  # pragma: no cover - mirrors api/depthsight_api.py
    # FastAPI is optional for a few script-style entry points. Keep this
    # module importable there; without an app there are no routes to raise.
    class HTTPException(Exception):  # type: ignore[no-redef]
        status_code = 0
        detail = ""


# THE PUBLISHABLE REASONS.
#
# Adding a reason here is a deliberate, reviewable act: it is the list of
# sentences this service is allowed to say to a client when it fails on
# purpose.  Nothing outside this tuple can ever be published.

REASON_NOTIFICATIONS_NOT_CONFIGURED = "Notification service is not configured."

REASON_START_COMMAND_FAILED = "Failed to send start strategy command to the bot."

REASON_STOP_COMMAND_FAILED = "Failed to send stop strategy command to the bot."

REASON_DYNAMIC_SELECTION_UNAVAILABLE = (
    "Dynamic symbol selection is not available on this deployment. "
    "It requires a reachable symbol screener, and there is no "
    "automatic fallback, so a dynamic strategy would start and then "
    "never trade. Choose an explicit symbol instead (STATIC/FIXED), "
    "or set SYMBOL_SELECTION_ALLOW_DYNAMIC=true if you have your own "
    "screener running."
)

REASON_REGIME_STOP_UNAVAILABLE = (
    "The regime-change stop (breakeven_on_regime_change) cannot be "
    "armed on this deployment. It is fed only by the screener "
    "WebSocket feed, and this deployment has no such feed "
    "configured (SYMBOL_SOURCE_MODE is not 'MAIN_APP', or "
    "MAIN_APP_WS_ENABLED is false, or MAIN_APP_WS_URL is not a "
    "ws:// / wss:// URL). The strategy would start and its stop "
    "would never fire. Turn the option off, or point the "
    "deployment at a working screener feed."
)

# The screener feed cannot deliver a symbol on THIS deployment, so a
# DYNAMIC strategy started here would have zero symbols.
#
# This is a FOUR-STATE condition (the feed switch is off; the URL is
# missing or unusable; the URL names the upstream's reserved hostname; the
# URL names this fork's own frontend socket), and the registry publishes
# ONE reason for all four -- because a published detail is a fixed,
# hand-written string, and the per-state cause belongs in the server log
# where the operator reads it next to the stack of what the deployment is
# doing.  The reason names EVERY switch an operator has to look at, so it
# is actionable whichever of the four states it is.
REASON_SCREENER_FEED_CANNOT_DELIVER_SYMBOL = (
    "This deployment's screener WebSocket feed cannot deliver a symbol, so a "
    "dynamic strategy would start with zero symbols, report 'running' and "
    "never trade. Check MAIN_APP_WS_ENABLED (the feed switch), "
    "MAIN_APP_WS_URL (must be a ws:// or wss:// URL of a screener service "
    "you control -- not the upstream's depthsight.pro host, and not this "
    "fork's own frontend /ws socket), and SYMBOL_SOURCE_MODE (must be "
    "MAIN_APP). Choose an explicit symbol instead (STATIC/FIXED)."
)

PUBLISHABLE_5XX_DETAILS = (
    REASON_NOTIFICATIONS_NOT_CONFIGURED,
    REASON_START_COMMAND_FAILED,
    REASON_STOP_COMMAND_FAILED,
    REASON_DYNAMIC_SELECTION_UNAVAILABLE,
    REASON_REGIME_STOP_UNAVAILABLE,
    REASON_SCREENER_FEED_CANNOT_DELIVER_SYMBOL,
)


class PublicDetailHTTPException(HTTPException):
    """A 5xx whose detail is safe to publish verbatim.

    Use it ONLY for a deliberate, hand-written condition -- a missing
    configuration, an unavailable dependency, a refused upstream command.
    Never use it for an unexpected error: those keep the generic body and the
    reference id.

    The constructor refuses anything that is not a registered reason, and
    refuses a non-5xx status.  Both refusals are failures at the point of
    construction, so a mistake can never become a published detail.
    """

    def __init__(self, status_code: int, detail: str) -> None:
        # 5xx AND ONLY 5xx, both ends of the range. A status below 500 is a
        # client error and must keep the normal body shape. A status above 599
        # is not a real HTTP status at all: it would answer the client with a
        # code no browser, proxy or HTTP library knows how to read. Both are
        # refused here, at construction, for the same reason the detail is.
        if not isinstance(status_code, int) or not (500 <= status_code < 600):
            raise ValueError(
                "PublicDetailHTTPException is for 5xx only (500-599); "
                f"{status_code!r} must raise HTTPException so the body shape "
                "stays byte-for-byte unchanged."
            )
        if not isinstance(detail, str) or detail not in PUBLISHABLE_5XX_DETAILS:
            raise ValueError(
                "the detail is not a registered publishable reason; add it to "
                "api/errors.py PUBLISHABLE_5XX_DETAILS if it is safe to publish."
            )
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

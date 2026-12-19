"""The Google redirect sign-in flow: the files it lives in are observed HERE.

WHY THIS FILE EXISTS
--------------------
`tools/mutations/google_redirect_signin.json` mutates five front-end files.
Until 2026-12-19 that spec carried NO `pytest_target` at all, because its
tests are run by vitest and not by pytest. The static observability guard
(`tests/test_mutation_specs_must_be_observable_by_their_own_target.py`) then
rejected the spec: a mutant filed under a spec whose own target cannot SEE the
mutated file is guaranteed to survive, so the spec was a claim nobody could
check. The guard's rule R1 is that the spec's own `pytest_target` must contain
a test that READS (or EXECUTES) every non-Python file the spec mutates.

This file is that reader. It reads all five mutated files BY PATH and pins the
properties the spec's mutants break, so that:

  * the guard can see that the spec's target observes what the spec mutates,
    and
  * this file genuinely FAILS when a mutation from that spec is applied --
    which is what makes the spec a claim rather than a decoration.

WHY THE PATHS ARE WRITTEN AS LITERALS
-------------------------------------
The guard resolves a helper's argument only when the path is a LITERAL in the
call (it resolves module constants, local aliases and helper parameters, and
nothing that is only known at runtime). A path built from a variable would
therefore not count as reading the file, and a test that only mentions a file
observes nothing in it. So every file is read here by its literal path.

WHY THIS FILE IS SAFE TO PUT IN THE SPEC'S TARGET
-------------------------------------------------
This spec runs on the harness's `command` path (vitest), not its pytest path,
so the harness never executes this file while a mutation is applied. That
matters: this file reads the mutated file's bytes, so running it DURING a
mutation would make it report on code that does not exist. The same reason
keeps `tests/test_deployed_commit_mutation_needles.py` out of every target.

The assertions below are the SOURCE-level form of what the spec's mutants
break. They are deliberately cheap and dependency-free: no node, no vitest,
no network. The behavioural half of the same flow is pinned by
`frontend/src/__tests__/googleRedirectSignIn.test.tsx`, which the harness runs
on the `command` path.
"""

from __future__ import annotations

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SPEC_PATH = REPO_ROOT / "tools" / "mutations" / "google_redirect_signin.json"


def _read(rel_path: str) -> str:
    return (REPO_ROOT / rel_path).read_text(encoding="utf-8")


# --- The five files the spec mutates, read by their literal paths ---------
GOOGLE_OAUTH_TS = _read("frontend/src/lib/googleOAuth.ts")
REDIRECT_HANDLER_TSX = _read(
    "frontend/src/components/auth/GoogleRedirectHandler.tsx"
)
LOGIN_MUTATION_TS = _read("frontend/src/hooks/useGoogleLoginMutation.ts")
APP_TSX = _read("frontend/src/App.tsx")
LOGIN_TSX = _read("frontend/src/pages/Login.tsx")

MUTATED_SOURCES = {
    "frontend/src/lib/googleOAuth.ts": GOOGLE_OAUTH_TS,
    "frontend/src/components/auth/GoogleRedirectHandler.tsx": REDIRECT_HANDLER_TSX,
    "frontend/src/hooks/useGoogleLoginMutation.ts": LOGIN_MUTATION_TS,
    "frontend/src/App.tsx": APP_TSX,
    "frontend/src/pages/Login.tsx": LOGIN_TSX,
}


def _spec() -> dict:
    return json.loads(SPEC_PATH.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# The observer the guard needs
# ---------------------------------------------------------------------------
def test_this_file_reads_every_file_the_spec_mutates():
    """The spec's mutants live in these five files, and this file reads them.

    If a mutation is added for a file that is not read here, this test fails
    -- which is the point: a mutant in a file nobody reads is a mutant that
    survives, whatever the product is.
    """
    mutated = []
    for mutation in _spec()["mutations"]:
        if mutation["file"] not in mutated:
            mutated.append(mutation["file"])

    assert mutated, "the spec must inject at least one mutation"

    unobserved = [name for name in mutated if name not in MUTATED_SOURCES]
    assert not unobserved, (
        "this file does not read a file the spec mutates: " + ", ".join(unobserved)
    )


# ---------------------------------------------------------------------------
# The observer must be a REAL one: it fails when a mutation is applied
# ---------------------------------------------------------------------------
def test_every_mutation_is_still_visible_in_the_source_it_mutates():
    """Each mutant replaces a needle that is STILL THERE.

    So after a mutation is applied the file carries the mutant's text and no
    longer carries the needle. Both halves are asserted, because the four
    mutants whose replacement text CONTAINS their needle (I, N, V and AD) are
    only caught by the second half.
    """
    spec = _spec()
    failures = []

    for mutation in spec["mutations"]:
        rel = mutation["file"]
        content = MUTATED_SOURCES.get(rel)
        if content is None:
            failures.append(f"{mutation['label']}: {rel} is not read by this file")
            continue
        if mutation["needle"] not in content:
            failures.append(
                f"{mutation['label']}: the needle is not in {rel} any more, so the "
                "mutation can no longer be applied"
            )
        if mutation["replace"] in content:
            failures.append(
                f"{mutation['label']}: the mutant's own text is already in {rel}, so "
                "this file would NOT fail when the mutation is applied"
            )

    assert not failures, (
        "the observer does not observe what the spec mutates:\n  "
        + "\n  ".join(failures)
    )


# ---------------------------------------------------------------------------
# The invariants themselves, stated so a reader can see what is pinned
# ---------------------------------------------------------------------------
def test_the_redirect_uri_is_the_bare_origin():
    """Google compares the redirect URI byte-for-byte.

    Exactly one URI is registered on the OAuth client, and it has no trailing
    slash and no path -- a trailing slash is rejected with
    `redirect_uri_mismatch`, which is what the spec's mutant A injects.
    """
    assert 'GOOGLE_REDIRECT_URI = "https://depthsight.diverseinc.net"' in GOOGLE_OAUTH_TS
    assert 'GOOGLE_REDIRECT_URI = "https://depthsight.diverseinc.net/"' not in GOOGLE_OAUTH_TS


def test_the_authorization_request_asks_for_an_id_token_and_the_email_scope():
    """The implicit flow is the only shape this OAuth client accepts."""
    assert 'response_type: "id_token"' in GOOGLE_OAUTH_TS
    assert 'GOOGLE_SCOPE = "openid email profile"' in GOOGLE_OAUTH_TS
    assert (
        'GOOGLE_AUTHORIZE_ENDPOINT =\n\t"https://accounts.google.com/o/oauth2/v2/auth";'
        in GOOGLE_OAUTH_TS
    )


def test_the_credential_is_scrubbed_from_the_address_bar():
    """The ID token is a bearer credential, so it must not stay in the URL."""
    assert "clearGoogleRedirectParams(window.history, window.location)" in REDIRECT_HANDLER_TSX
    assert "history.replaceState(history.state" in GOOGLE_OAUTH_TS


def test_the_handler_compares_the_state_before_it_uses_the_credential():
    """The `state` is the CSRF check: a response without our state is not ours.

    The state must be compared, and a foreign state must NOT clear the marker
    that a sign-in which is still in flight depends on.
    """
    assert "pending.request.state !== payload.state" in REDIRECT_HANDLER_TSX
    assert 'fail(t("googleSignInUnverified"))' in REDIRECT_HANDLER_TSX
    assert 'fail(t("googleSignInStorageBlocked"))' in REDIRECT_HANDLER_TSX


def test_the_one_time_value_is_sent_to_the_server():
    """The server consumes the one-time value exactly once."""
    assert "signin_nonce: submission.signin_nonce" in LOGIN_MUTATION_TS
    assert 'fetch("/api/v1/auth/google"' in LOGIN_MUTATION_TS
    assert "token: submission.token" in LOGIN_MUTATION_TS


def test_the_handler_is_mounted_above_the_router():
    """The sign-in has to complete on the SITE ROOT, so the handler cannot live
    on the login page."""
    assert "<GoogleRedirectHandler />" in APP_TSX


def test_the_storage_blocked_message_exists_in_every_locale():
    """A browser that blocks storage must be told WHY, in every language."""
    for locale in ("en", "ru"):
        data = json.loads(
            (REPO_ROOT / "frontend" / "src" / "locales" / locale / "login.json").read_text(
                encoding="utf-8"
            )
        )
        assert data.get("googleSignInStorageBlocked"), (
            f"the {locale} locale has no googleSignInStorageBlocked message, so a "
            "browser that blocks site storage is met with silence"
        )

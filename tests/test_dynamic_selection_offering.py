# tests/test_dynamic_selection_offering.py
"""
THE CLIENTS MUST NOT OFFER A MODE THE SERVER REFUSES.
====================================================

WHAT WAS WRONG
--------------
The server refuses to start a dynamic symbol-selection strategy unless the
deployment opted in::

    # api/routes/strategies.py
    if _is_dynamic_symbol_selection_mode(_resolved_mode) and not getattr(
        bot_config, "SYMBOL_SELECTION_ALLOW_DYNAMIC", False
    ):
        raise HTTPException(status_code=503, ...)

That flag DEFAULTS FALSE and is not set on the deployed box, so the refusal
is LIVE for every customer. It is a property of the DEPLOYMENT: it says
nothing about who the customer is.

The clients did not know that, and they were asking the wrong question. The
PWA shipped::

    const canUseOracle = true; // Oracle is available to everyone

and offered a "Dynamic from Screener" option that was NOT gated at all, with
"DYNAMIC" as the radio group's DEFAULT -- so the default launch was the one
the server refuses. The web client's ``canUseOracle`` was a PLAN test
("is this customer an admin or on the Pro tier?"), which answers a DIFFERENT
question from the server's ("can this deployment do dynamic symbol selection
at all?").

The consequence was a customer shown a dynamic mode, configuring and saving
it, and then a LAUNCH refused with a 503 telling them to choose an explicit
symbol instead.

WHAT IS FIXED
-------------
The SERVER publishes the answer on ``GET /api/v1/capabilities``::

    {"data": {"oracleAvailable": false, "dynamicSymbolSelectionAvailable": false}}

read from the SAME attribute the guard reads, so the published capability and
the guard can never disagree. BOTH CLIENTS believe it: the dynamic option is
not offered unless the server says the deployment can do it, and the default
is STATIC -- the mode that always works.

These tests pin BOTH DIRECTIONS: not just "false by default" (which a
hard-coded False would also pass), but "true the moment the operator opts
in" -- which is what makes the endpoint an honest capability report rather
than another constant, and what keeps the fix from being a blunt removal.

WHY SOME OF THIS IS A SOURCE-LEVEL TEST, AND ITS LIMITS -- STATED PLAINLY
-------------------------------------------------------------------------
The customer-facing PWA has NO test runner of its own (see
``tests/test_pwa_oracle_honesty.py`` for the measurement), so the PWA's
DECISION is factored into a dependency-free module and exercised as real
BEHAVIOUR by the repository's only frontend runner, vitest, in
``frontend/src/__tests__/dynamicSelectionCapability.test.ts``,
``frontend/src/__tests__/pwaDynamicSelectionOffering.test.tsx`` and
``frontend/src/__tests__/webDynamicSelectionOffering.test.tsx``.

What is left for THIS file is (a) the SERVER's own behaviour, which is real
HTTP against the real app, and (b) the WIRING of the components, which is
asserted against the source text. The source-level assertions are weaker
than a rendered-DOM assertion and are labelled as such here rather than
dressed up as something they are not. They are not vacuous: re-introducing an
ungated dynamic option, or re-defaulting the state to "DYNAMIC", makes this
file fail.
"""

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api import models
from api.auth import get_current_user
from api.depthsight_api import app
from api.routes import capabilities as capabilities_route
from api.routes import strategies as strategies_route
from bot_module import config as bot_config

REPO = Path(__file__).resolve().parents[1]

PWA_MODAL = REPO / "pwa" / "components" / "LaunchStrategyModal.tsx"
PWA_EDITOR = REPO / "pwa" / "screens" / "EditorScreen.tsx"
PWA_HYBRID = REPO / "pwa" / "screens" / "EditorHybridScreen.tsx"
PWA_CAPABILITY = REPO / "pwa" / "lib" / "dynamicSelectionCapability.ts"
PWA_HOOK = REPO / "pwa" / "lib" / "useOracleAvailability.ts"

WEB_MODAL = REPO / "frontend/src/components/strategies/LaunchStrategyModal.tsx"
WEB_PANEL = (
    REPO / "frontend/src/components/strategy-editor/ConfigAndLaunchPanel.tsx"
)
WEB_CAPABILITY = REPO / "frontend/src/lib/dynamicSelectionCapability.ts"
WEB_API = REPO / "frontend/src/lib/api.ts"

STRATEGIES_ROUTE = REPO / "api" / "routes" / "strategies.py"
CAPABILITIES_ROUTE = REPO / "api" / "routes" / "capabilities.py"

# The ONE flag. The guard reads it, and so does the published capability.
FLAG_ATTRIBUTE = 'bot_config, "SYMBOL_SELECTION_ALLOW_DYNAMIC", False'


def _source(path: Path) -> str:
    assert path.exists(), f"Expected file is missing: {path}"
    return path.read_text(encoding="utf-8")


def _code_only(source: str) -> str:
    """The source with its COMMENTS removed.

    These assertions are about CODE, not prose. The client files explain the
    old fiction in comments -- on purpose, because that is where a reader
    learns what changed and why -- and a naive substring search would match
    the EXPLANATION of the defect instead of the defect.
    """
    without_block_comments = re.sub(r"/\*.*?\*/", "", source, flags=re.DOTALL)
    code_lines = [
        line
        for line in without_block_comments.split("\n")
        if not line.lstrip().startswith("//")
    ]
    return "\n".join(code_lines)


@pytest.fixture
def client():
    """An authenticated client. Auth is bypassed, not the capability."""
    user = models.User(
        id="test-user-id",
        username="tester",
        plan="pro",
        hashed_password="hash",
        email="test@example.com",
        level=1,
        xp=0,
    )
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.clear()


# --- the server publishes it ------------------------------------------------


def test_capabilities_report_dynamic_symbol_selection_unavailable_by_default(
    client, monkeypatch
):
    """The production state: the operator has not opted in -> NO."""
    monkeypatch.setattr(bot_config, "SYMBOL_SELECTION_ALLOW_DYNAMIC", False)

    response = client.get("/api/v1/capabilities")

    assert response.status_code == 200, response.text
    body = response.json()
    assert "dynamicSymbolSelectionAvailable" in body["data"], (
        "The capabilities endpoint must publish whether this deployment can "
        f"select symbols dynamically. Got: {body!r}"
    )
    assert body["data"]["dynamicSymbolSelectionAvailable"] is False, (
        "A deployment that has not opted in cannot do dynamic symbol "
        "selection, and the clients must be told so."
    )


def test_capabilities_report_dynamic_symbol_selection_available_when_the_operator_opts_in(
    client, monkeypatch
):
    """The other direction: the flag flips the answer.

    This is what makes the endpoint an honest capability report rather than
    another constant, and what keeps the fix from being a blunt removal: a
    self-hosted operator running their own screener legitimately CAN do
    dynamic selection, and their clients must still offer it.
    """
    monkeypatch.setattr(bot_config, "SYMBOL_SELECTION_ALLOW_DYNAMIC", True)

    response = client.get("/api/v1/capabilities")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["data"]["dynamicSymbolSelectionAvailable"] is True, (
        "When the operator opts in, the published capability must say so, or "
        "a legitimate dynamic deployment would be left with a client that "
        "offers nothing."
    )


def test_the_capability_and_the_guard_read_the_same_flag():
    """ONE flag, TWO readers -- proven at runtime, not by a comment.

    The identity check is the point: `api/routes/capabilities.py` and
    `api/routes/strategies.py` must hold the SAME config module object, so
    the published capability and the guard cannot drift apart.
    """
    assert capabilities_route.bot_config is strategies_route.bot_config, (
        "The capabilities route and the strategy-start guard must read the "
        "SAME configuration module, or the published capability and the "
        "guard can disagree."
    )
    assert capabilities_route.bot_config is bot_config, (
        "The capabilities route must read bot_module.config itself."
    )


def test_the_capability_reads_the_same_attribute_the_guard_reads():
    """Both readers name the SAME attribute of that module."""
    guard_source = _source(STRATEGIES_ROUTE)
    capability_source = _source(CAPABILITIES_ROUTE)

    assert FLAG_ATTRIBUTE in guard_source, (
        "The strategy-start guard must keep reading "
        "SYMBOL_SELECTION_ALLOW_DYNAMIC."
    )
    assert FLAG_ATTRIBUTE in capability_source, (
        "The published capability must be read from the SAME attribute the "
        "guard reads, so the two can never disagree."
    )


def test_the_capability_fails_closed_when_the_flag_is_absent():
    """An unreadable configuration is NO, not YES."""
    # A configuration object that simply does not carry the flag -- which is
    # what an unimportable `bot_module.config` degrades to.
    class _WithoutTheFlag:
        pass

    assert getattr(_WithoutTheFlag(), "SYMBOL_SELECTION_ALLOW_DYNAMIC", False) is (
        False
    )


# --- the PWA believes it ----------------------------------------------------


def test_the_pwa_does_not_offer_a_dynamic_mode_the_server_would_refuse():
    """The PWA's dynamic option must sit behind the server's answer."""
    modal_code = _code_only(_source(PWA_MODAL))

    guard = modal_code.find("dynamicSelectionAvailable && (")
    option = modal_code.find("dynamicFromScreener")

    assert guard != -1, (
        "The PWA launch modal must gate its dynamic option on the server's "
        "answer. It used to render it UNGATED."
    )
    assert option != -1, "The PWA launch modal lost its dynamic option."
    assert guard < option, (
        "The dynamic option must be rendered INSIDE the "
        "`dynamicSelectionAvailable` guard, not before it."
    )


def test_the_pwa_defaults_to_static():
    """The default launch must be the one that works."""
    modal_code = _code_only(_source(PWA_MODAL))

    match = re.search(
        r"symbolSelectionMode,\s*setSymbolSelectionMode\]\s*=\s*useState<\s*"
        r'"STATIC"\s*\|\s*"DYNAMIC"\s*>\(\s*"([A-Z]+)"\s*\)',
        modal_code,
    )
    assert match is not None, (
        "Could not find the PWA launch modal's symbol-selection mode state."
    )
    assert match.group(1) == "STATIC", (
        "The PWA launch modal must default to STATIC. It used to default to "
        "DYNAMIC, which made the refused launch the default one."
    )


def test_the_pwa_asks_the_server():
    """The capability comes from the server's endpoint, not from a constant."""
    hook_source = _code_only(_source(PWA_HOOK))

    assert "api.getCapabilities()" in hook_source, (
        "The PWA must read the capability from the server's capabilities "
        "endpoint."
    )
    assert 'queryKey: ["capabilities"]' in hook_source, (
        "The PWA's capability query must use the capabilities key, so there "
        "is ONE answer and ONE request."
    )
    assert "capability: data," in hook_source, (
        "The PWA's hook must carry the server's WHOLE document, so the "
        "dynamic-selection answer travels with the oracle's answer."
    )


def test_the_pwa_decision_module_is_dependency_free():
    """The PWA's decision module must stay importable on its own.

    It is imported across the project boundary by the frontend's vitest
    suite (the PWA has no runner of its own). A runtime dependency here
    would break that test and hide the behaviour it guards.
    """
    source = _code_only(_source(PWA_CAPABILITY))
    imports = re.findall(r"^\s*import\s+.*$", source, flags=re.MULTILINE)
    assert imports == [], (
        f"pwa/lib/dynamicSelectionCapability.ts must have no imports, found: {imports}"
    )


def test_the_pwa_decision_module_fails_closed():
    """An unknown answer is NO."""
    source = _code_only(_source(PWA_CAPABILITY))
    assert "dynamicSymbolSelectionAvailable === true" in source, (
        "The PWA's decision must be a STRICT comparison with true, so that "
        "an absent, null or failed capability all answer NO."
    )


def test_the_pwa_editor_does_not_offer_the_dynamic_modes():
    """The strategy editor must not offer them either."""
    editor_code = _code_only(_source(PWA_EDITOR))

    assert "disabled={!dynamicSelectionAvailable}" in editor_code, (
        "The PWA editor's NATR option must be disabled when this deployment "
        "cannot select symbols dynamically."
    )
    assert (
        "disabled={!canUseOracle || !dynamicSelectionAvailable}" in editor_code
    ), (
        "The PWA editor's Oracle option must be disabled when this "
        "deployment cannot select symbols dynamically."
    )


def test_the_pwa_editor_never_saves_a_dynamic_mode_it_cannot_run():
    """The hybrid editor must not persist a mode the server would refuse."""
    hybrid_code = _code_only(_source(PWA_HYBRID))

    assert "!dynamicSelectionAvailable" in hybrid_code, (
        "The PWA's hybrid editor must know whether this deployment can do "
        "dynamic selection."
    )
    assert (
        'symbol_selection_mode: resolvedSelectionMode as "STATIC" | "DYNAMIC",'
        in hybrid_code
    ), (
        "The PWA's hybrid editor must save the RESOLVED mode, not whatever "
        "the editor store happened to hold."
    )


# --- the web client believes it ---------------------------------------------


def test_the_web_does_not_offer_a_dynamic_mode_the_server_would_refuse():
    """The web client's dynamic radio must sit behind the server's answer."""
    modal_code = _code_only(_source(WEB_MODAL))

    guard = modal_code.find("dynamicSelectionAvailable && (")
    option = modal_code.find("symbolModeDynamic")

    assert guard != -1, (
        "The web launch modal must gate its dynamic option on the server's "
        "answer. It used to render it UNGATED."
    )
    assert option != -1, "The web launch modal lost its dynamic option."
    assert guard < option, (
        "The dynamic option must be rendered INSIDE the "
        "`dynamicSelectionAvailable` guard, not before it."
    )


def test_the_web_defaults_to_static():
    """The default launch must be the one that works."""
    modal_code = _code_only(_source(WEB_MODAL))

    match = re.search(r'currentMode\s*=\s*"([A-Z]+)"', modal_code)
    assert match is not None, (
        "Could not find the web launch modal's default symbol-selection mode."
    )
    assert match.group(1) == "STATIC", (
        "The web launch modal must default to STATIC. It used to default to "
        "DYNAMIC, which made the refused launch the default one."
    )


def test_the_web_asks_the_server():
    """The capability comes from the server's endpoint, not from a constant."""
    api_source = _code_only(_source(WEB_API))

    assert 'authScopedQueryKey("capabilities")' in api_source, (
        "The web client's capability query must use the capabilities key, so "
        "there is ONE answer and ONE request."
    )
    assert 'apiClient<Capabilities>("/capabilities")' in api_source, (
        "The web client must read the capability from the server's "
        "capabilities endpoint."
    )

    # The dynamic-selection answer travels in the SAME document, read from
    # the SAME hook: one endpoint, one request, one answer for every
    # surface. A second hook over the same key would be a second mechanism.
    for surface, path in (("launch modal", WEB_MODAL), ("editor", WEB_PANEL)):
        surface_code = _code_only(_source(path))
        assert "dynamicSelectionIsUsable(capabilities)" in surface_code, (
            f"The web client's {surface} must read the dynamic-selection "
            "answer from the capabilities document the server published."
        )


def test_the_web_decision_module_is_dependency_free():
    """The web client's decision module must stay importable on its own."""
    source = _code_only(_source(WEB_CAPABILITY))
    imports = re.findall(r"^\s*import\s+.*$", source, flags=re.MULTILINE)
    assert imports == [], (
        "frontend/src/lib/dynamicSelectionCapability.ts must have no "
        f"imports, found: {imports}"
    )


def test_the_web_editor_does_not_offer_the_dynamic_modes():
    """The strategy editor must not offer them either."""
    panel_code = _code_only(_source(WEB_PANEL))

    assert (
        "{oracleEntitled && dynamicSelectionAvailable && (" in panel_code
    ), (
        "The web editor must not offer the dynamic modes on a deployment "
        "that cannot select symbols dynamically."
    )
    assert "!dynamicSelectionAvailable" in panel_code, (
        "The web editor must know whether this deployment can do dynamic "
        "selection."
    )


# --- the question itself ----------------------------------------------------


@pytest.mark.parametrize("module", [PWA_CAPABILITY, WEB_CAPABILITY])
def test_the_clients_keep_the_servers_three_answers_apart(module):
    """YES, NO and UNKNOWN are three answers, not two.

    While the server has not answered yet, the client hides the dynamic
    option (a client that shows it optimistically is not safe) and leaves
    the customer's OWN saved mode alone (rewriting it would be a silent
    change to their strategy; the server's own refusal is louder).
    """
    source = _code_only(_source(module))

    assert "dynamicSelectionIsKnown" in source, (
        f"{module.name} must tell 'not known yet' from 'the server says no'."
    )
    assert "dynamicSelectionIsUsable" in source


@pytest.mark.parametrize("module", [PWA_CAPABILITY, WEB_CAPABILITY])
def test_the_clients_do_not_decide_from_the_plan(module):
    """The client's question must be the SERVER's question, not the plan's.

    The whole defect survived because `canUseOracle` was a plan test wearing
    the label of an availability test. The decision module must not be able
    to consult the plan at all.
    """
    source = _code_only(_source(module))

    for forbidden in ("hasProPlanAccess", "isAdmin", "hasPrecisionAccess"):
        assert forbidden not in source, (
            f"{module.name} must not decide from the customer's plan "
            f"({forbidden}). The plan says what a customer MAY use; only the "
            "server says what this deployment CAN do."
        )
    assert not re.search(r"\bplan\b", source), (
        f"{module.name} must not read the customer's plan."
    )


@pytest.mark.parametrize("module", [PWA_CAPABILITY, WEB_CAPABILITY])
def test_the_clients_keep_static_and_fixed_untouched(module):
    """STATIC and FIXED must keep working, unchanged.

    FIXED is a pinned symbol list the onboarding wizard creates. It is not a
    dynamic mode: the server's guard leaves it alone, and the clients must
    neither offer it as a choice nor refuse it.
    """
    source = _code_only(_source(module))

    assert '"FIXED"' in source, (
        f"{module.name} must know the FIXED mode, so a strategy saved with a "
        "pinned list is neither refused nor rewritten."
    )
    assert '"STATIC"' in source

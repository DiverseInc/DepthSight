# tests/test_oracle_availability_frontend_sources.py
"""The front-end files `oracle_availability_frontend.json` mutates must be OBSERVABLE.

WHY THIS FILE EXISTS
--------------------
`tools/mutations/oracle_availability_frontend.json` mutates five TypeScript
files. Four of them had NO test in the repository that read their bytes:

    pwa/lib/useOracleAvailability.ts
    frontend/src/features/hft-dashboard/components/StrategyControls.tsx
    frontend/src/features/hft-dashboard/lib/oracleConfig.ts
    frontend/src/features/hft-dashboard/components/OracleScanner.tsx

`tests/test_mutation_specs_must_be_observable_by_their_own_target.py` (rule
R1) rejects a spec whose own `pytest_target` cannot observe a file the spec
mutates: without such a test, EVERY mutant of that file is guaranteed to
survive, whatever the product is. A mutant filed under a spec that cannot see
it is a SILENT GAP -- the harness reports a survivor, which reads as a hole in
the PRODUCT when the truth is that the MUTANT is filed in the wrong place.

These four files are TypeScript, so their behavioural tests are vitest's. The
pytest path cannot import them. The assertion is therefore made AT SOURCE
LEVEL, exactly as `tests/test_pwa_oracle_honesty.py` already does for the PWA
("the PWA screen cannot be imported by the pytest path at all"). Source-level
is not a weaker claim here: each assertion below pins the exact expression the
spec's mutation replaces, so it FAILS when the mutation is applied and PASSES
when the file is restored. A test that passes either way would be worse than
no test at all, because it would make the spec a false claim.

This file changes NO product behaviour. It only makes the spec's claim
truthful.
"""

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PWA = REPO_ROOT / "pwa"
FRONTEND = REPO_ROOT / "frontend" / "src"

USE_ORACLE_AVAILABILITY = PWA / "lib" / "useOracleAvailability.ts"
STRATEGY_CONTROLS = (
    FRONTEND / "features" / "hft-dashboard" / "components" / "StrategyControls.tsx"
)
ORACLE_CONFIG = FRONTEND / "features" / "hft-dashboard" / "lib" / "oracleConfig.ts"
ORACLE_SCANNER = (
    FRONTEND / "features" / "hft-dashboard" / "components" / "OracleScanner.tsx"
)


def _source(path: Path) -> str:
    assert path.exists(), f"Expected file is missing: {path}"
    return path.read_text(encoding="utf-8")


def _code_only(source: str) -> str:
    """The source with its COMMENTS removed.

    These files explain the old fiction in comments -- on purpose, because
    that is where a reader learns what changed and why -- and a naive
    substring search would match the EXPLANATION of the defect instead of the
    defect. `oracleConfig.ts` says `use_oracle: true` in a comment precisely
    to explain that it is the STORED config that may still say so.

    Block comments (``/* ... */`` and the JSX ``{/* ... */}`` form) are
    dropped whole; a line whose first non-space characters are ``//`` is
    dropped whole. A TRAILING comment stays, so re-introducing the defect
    with a note next to it is still caught.
    """
    without_block_comments = re.sub(r"/\*.*?\*/", "", source, flags=re.DOTALL)
    code_lines = [
        line
        for line in without_block_comments.splitlines()
        if not line.lstrip().startswith("//")
    ]
    return "\n".join(code_lines)


@pytest.fixture(scope="module")
def availability_hook_source() -> str:
    return _code_only(_source(USE_ORACLE_AVAILABILITY))


@pytest.fixture(scope="module")
def strategy_controls_source() -> str:
    return _code_only(_source(STRATEGY_CONTROLS))


@pytest.fixture(scope="module")
def oracle_config_source() -> str:
    return _code_only(_source(ORACLE_CONFIG))


@pytest.fixture(scope="module")
def oracle_scanner_source() -> str:
    return _code_only(_source(ORACLE_SCANNER))


def test_the_pwa_keeps_asking_the_server(availability_hook_source: str):
    """The client must keep ASKING, not ask once and drift.

    It used to ask ONCE per mount -- a plain `useEffect` with an empty
    dependency array -- and never again, so the answer could drift away from
    the server for the whole life of the mount. A model deployed later would
    never light the feature up, and a model removed later would never put it
    out.

    Mutation M in `oracle_availability_frontend.json` replaces the interval
    with `false` and mutation N replaces the foreground refetch with `false`.
    """
    assert (
        "\t\trefetchInterval: ORACLE_AVAILABILITY_REFRESH_MS,"
        in availability_hook_source
    ), (
        "The PWA no longer re-asks the server on an interval, so the oracle "
        "answer can drift away from the server for the life of the mount."
    )
    assert (
        "\t\trefetchOnWindowFocus: true," in availability_hook_source
    ), (
        "The PWA no longer re-asks the server when the app comes back to the "
        "foreground, so a model deployed while the app was closed is not "
        "picked up."
    )
    assert "refetchInterval: false" not in availability_hook_source, (
        "The PWA's refetch interval has been switched off: it asks the server "
        "once and then drifts."
    )
    assert "refetchOnWindowFocus: false" not in availability_hook_source, (
        "The PWA's foreground refetch has been switched off: it never re-asks "
        "the server."
    )


def test_the_hft_dashboard_asks_the_server_about_the_oracle(
    strategy_controls_source: str,
):
    """The dashboard's Oracle toggle must read the SERVER's answer.

    On a deployment whose api container logs, once per worker:
        WARNING [api.simulation_router:122] - Oracle model not found at
        /app/data/oracle_model.joblib

    a toggle that says ON tells the customer a regime filter is running,
    when nothing could produce a regime to filter on.
    """
    assert (
        "\tconst oracleAvailable = capabilities?.oracleAvailable === true;"
        in strategy_controls_source
    ), (
        "The HFT dashboard no longer reads the oracle's availability from the "
        "server's capability document, so it cannot know whether a real model "
        "is loaded."
    )
    assert "\tconst oracleAvailable = true;" not in strategy_controls_source, (
        "The HFT dashboard believes the oracle is always available. It is "
        "only available when the SERVER has a model loaded."
    )


def test_the_hft_oracle_filter_is_off_when_there_is_no_model(
    oracle_config_source: str,
):
    """An unavailable oracle means the filter is OFF, derived on the way out.

    It is DERIVED, not stored, so that re-reading the stored config -- which
    may still say `use_oracle: true` -- cannot switch the fiction back on.
    """
    assert (
        "\treturn { ...config, use_oracle: false };" in oracle_config_source
    ), (
        "The HFT config no longer forces the oracle filter OFF when the "
        "server has no model: the customer's saved `use_oracle: true` would "
        "switch the fiction back on."
    )
    assert (
        "\treturn { ...config, use_oracle: true };" not in oracle_config_source
    ), (
        "The HFT config forces the oracle filter ON with no model loaded."
    )


def test_the_oracle_scanner_reports_what_it_can_see(oracle_scanner_source: str):
    """The scanner must say what arrived, not claim to be 'Active'.

    A status line that says "Active" whether or not a single oracle signal
    arrived can never go red, which is a status that says nothing.
    """
    assert (
        'oracleSymbols.length > 0 ? "Receiving" : "No signal"'
        in oracle_scanner_source
    ), (
        "The Oracle scanner no longer reports what it can see. It must say "
        "whether signals are arriving, or that there is no signal."
    )
    assert (
        'oracleSymbols.length > 0 ? "Active" : "Active"' not in oracle_scanner_source
    ), (
        "The Oracle scanner claims 'Active' whether or not a single oracle "
        "signal has arrived -- a status line that can never go red."
    )

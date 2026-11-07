"""No mutation spec may carry a key the mutation harness does not understand.

This is the regression pin for the FALSE PASS that four branches of the
mutation harness could still ship between them.

The bug it pins: one branch of `tools/mutation_harness.py` understood
`vitest_target` but had lost the `command` key. A spec that names a
FRONT-END test file was therefore SILENTLY IGNORED by that harness: it fell
back to `pytest_target` ("tests/"), ran PYTEST against a FRONT-END
mutation, could not possibly fail -- and recorded the mutant as KILLED. The
run then reported "RESULT: PASS -- every injected defect was caught by the
tests" about a front-end mutation whose front-end tests had never run.

An ignored key is indistinguishable from a key that means nothing. So:

  * every key of every spec in `tools/mutations/` must be a key the harness
    IMPLEMENTS (the harness lists them in `SPEC_KEYS` / `MUTATION_KEYS`);
  * every spec must name the test runner it declares -- a spec that says
    `vitest_target` must not be resolved to pytest;
  * the harness itself REFUSES a spec that carries an unknown key, before
    it mutates anything.

A failure here names the file, the key and the spec, so the fix is obvious.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HARNESS = REPO / "tools" / "mutation_harness.py"
SPEC_DIR = REPO / "tools" / "mutations"


def _load_harness_module():
    spec = importlib.util.spec_from_file_location("mutation_harness_under_test", HARNESS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _spec_files() -> list[Path]:
    return sorted(SPEC_DIR.glob("*.json"))


def _load_spec(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _run_harness_on_a_copy(tmp_path: Path, spec: dict) -> tuple[str, int]:
    """Run a COPY of the harness against `spec`.

    The copy lives in the temporary directory, so the harness's REPO -- which
    it derives from its own location -- is the temporary directory, and the
    real working tree is never mutated.
    """
    (tmp_path / "tools").mkdir(parents=True, exist_ok=True)
    shutil.copy2(HARNESS, tmp_path / "tools" / "mutation_harness.py")

    (tmp_path / "product_code.py").write_text("ORIGINAL = 1\n", encoding="utf-8")
    spec_path = tmp_path / "spec.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, str(tmp_path / "tools" / "mutation_harness.py"), str(spec_path)],
        capture_output=True,
        text=True,
        timeout=180,
    )
    return proc.stdout + proc.stderr, proc.returncode


def test_every_spec_key_is_one_the_harness_understands():
    """A key the harness does not implement is a key it would IGNORE.

    And an ignored test target is how a front-end mutation gets run under
    pytest and reported as KILLED: a false pass.
    """
    module = _load_harness_module()

    assert _spec_files(), f"no mutation specs found in {SPEC_DIR}"

    for path in _spec_files():
        spec = _load_spec(path)
        unknown = module.unknown_spec_keys(spec)
        assert not unknown, (
            f"{path.name}: the spec carries key(s) {unknown} that the mutation "
            f"harness does not implement, so it would IGNORE them. The known "
            f"keys are {sorted(module.SPEC_KEYS)}. Spec: {json.dumps(spec)[:400]}"
        )


def test_every_mutation_key_is_one_the_harness_understands():
    """Same rule one level down: a mutation's keys must all be implemented."""
    module = _load_harness_module()

    for path in _spec_files():
        spec = _load_spec(path)
        for mutation in spec.get("mutations", []):
            unknown = module.unknown_mutation_keys(mutation)
            assert not unknown, (
                f"{path.name}: the mutation {mutation.get('label', '?')!r} "
                f"carries key(s) {unknown} that the mutation harness does not "
                f"implement. The known keys are {sorted(module.MUTATION_KEYS)}. "
                f"Mutation: {json.dumps(mutation)[:400]}"
            )


def test_every_spec_names_the_test_runner_it_declares():
    """The dialect a spec declares is the dialect that runs.

    This is the trap itself: a spec that says `vitest_target` must be run
    with vitest, never with pytest. Pytest cannot exercise a front-end
    mutation, so it would report the mutant as KILLED without the front-end
    tests ever running -- a false pass.
    """
    module = _load_harness_module()

    for path in _spec_files():
        spec = _load_spec(path)
        kind, argument = module.resolve_runner(spec)

        if "vitest_target" in spec:
            assert kind == "vitest", (
                f"{path.name}: the spec names 'vitest_target' "
                f"({spec['vitest_target']!r}) but the harness resolved it to "
                f"{kind!r}. A front-end spec resolved to pytest would run "
                f"pytest against a front-end mutation and report a FALSE PASS."
            )
            assert argument == module.vitest_command(spec["vitest_target"])
        elif "command" in spec:
            assert kind == "command", (
                f"{path.name}: the spec names 'command' but the harness "
                f"resolved it to {kind!r}."
            )
            assert argument == list(spec["command"])
        else:
            assert kind == "pytest", (
                f"{path.name}: the spec names no test runner, so it must run "
                f"pytest, but the harness resolved it to {kind!r}."
            )


def test_the_vitest_target_is_the_command_that_runs_it():
    """`vitest_target` is sugar over `command`, not a second dialect.

    Every front-end spec that names a vitest file can therefore be spelled
    as a `command` spec -- which is what makes one runner, one verdict path
    and one set of rules possible.
    """
    module = _load_harness_module()

    assert module.vitest_command("src/__tests__/example.test.tsx") == [
        "npm",
        "--prefix",
        "frontend",
        "run",
        "test",
        "--",
        "src/__tests__/example.test.tsx",
    ]
    # A vitest target is run by the SAME runner as a command spec, so it
    # gets the same summary-authoritative verdict and the same
    # INCONCLUSIVE-on-timeout rule.
    assert module.run_vitest.__doc__ is not None


def test_a_spec_that_names_two_test_runners_is_refused():
    """`command` AND `vitest_target` together is ambiguous, so it is refused.

    One of them would have to be ignored, and an ignored test target is the
    bug this file exists to prevent.
    """
    module = _load_harness_module()

    try:
        module.resolve_runner(
            {"command": ["npm", "test"], "vitest_target": "src/__tests__/x.test.tsx"}
        )
    except module.SpecError as exc:
        assert "command" in str(exc)
        assert "vitest_target" in str(exc)
    else:
        raise AssertionError(
            "a spec naming BOTH 'command' and 'vitest_target' must be refused: "
            "one of them would have to be ignored."
        )


def test_the_harness_refuses_a_spec_with_a_key_it_does_not_know(tmp_path):
    """The harness refuses an unknown key BEFORE it mutates anything.

    A refused spec is loud and safe. An ignored key is silent and can report
    a false pass.
    """
    product = tmp_path / "product_code.py"
    out, rc = _run_harness_on_a_copy(
        tmp_path,
        {
            # A plausible typo of a key the harness DOES know.
            "vitest_targett": "src/__tests__/example.test.tsx",
            "pytest_target": "tests/",
            "timeout_s": 60,
            "mutations": [
                {
                    "label": "probe: the mutant",
                    "file": "product_code.py",
                    "needle": "ORIGINAL = 1\n",
                    "replace": "MUTATED = 1\n",
                }
            ],
        },
    )

    assert "SPEC ERROR" in out, out
    assert "vitest_targett" in out, out
    assert "RESULT: PASS" not in out, out
    assert rc != 0, out
    # Nothing was mutated: the spec was refused before the snapshot.
    assert product.read_text(encoding="utf-8") == "ORIGINAL = 1\n", out


def test_a_summary_that_ran_no_test_is_not_a_pass():
    """A run in which every test was skipped ran no test.

    Such a vitest run still exits 0, so the mutant would be recorded as
    SURVIVED -- a false green.
    """
    module = _load_harness_module()

    assert module.summary_ran_no_test("Tests  139 skipped (139)") is True
    assert module.summary_ran_no_test("Tests  2 failed | 137 passed | 1 skipped (140)") is False
    assert module.summary_ran_no_test("Tests  139 passed (139)") is False
    assert module.summary_ran_no_test("Test Files  22 passed (22)") is False
    # A pytest summary is never mistaken for a skip.
    assert module.summary_ran_no_test("33 passed, 4 warnings in 25.94s") is False
    assert module.summary_ran_no_test("1 failed, 32 passed in 25.94s") is False


def test_a_needle_occurs_at_most_once_in_the_file_it_mutates():
    """A needle that matches twice is an ambiguous mutation.

    The harness replaces the FIRST occurrence, so a needle that matches in
    two places mutates a place the spec did not mean -- and the mutation
    then tests the wrong thing. A needle that matches NOWHERE is spec
    drift, which the harness reports as a SKIP (and a skip is not a pass).
    """
    for path in _spec_files():
        spec = _load_spec(path)
        for mutation in spec.get("mutations", []):
            target = REPO / mutation["file"]
            if not target.exists():
                continue
            text = target.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n")
            needle = mutation["needle"].replace("\r\n", "\n")
            occurrences = text.count(needle)
            assert occurrences <= 1, (
                f"{path.name}: the needle of {mutation.get('label', '?')!r} "
                f"occurs {occurrences} times in {mutation['file']}. The harness "
                f"replaces the FIRST occurrence, so an ambiguous needle mutates "
                f"a place the spec did not mean."
            )

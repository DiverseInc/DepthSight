# tests/test_the_smoke_test_reads_the_commit_the_api_publishes.py
"""The smoke test must check the archive of the commit the api PUBLISHES.

THE DEFECT THIS PINS
--------------------
The api publishes the running commit out of its OWN environment:

    api/routes/diagnostics.py:58
        APP_COMMIT = (os.getenv("DEPLOYED_COMMIT") or "").strip() or None

and that value is the `commit` field of GET /api/v1/status -- the commit the
AGPL-3.0 section 13 offer turns into an archive URL. The ops sidecar is
given the SAME value through the compose `environment:` entry, but the smoke
test read the stamp out of the MOUNTED .env FIRST and used its own
environment only as a fallback (ops/scripts/smoke-test.sh:295-302 before
this change).

Two sources can disagree, and they agreed only by CIRCUMSTANCE: the stamp
happened not to be in the mounted file. MEASURED 2026-12-04 with
`docker compose config`: with .env holding DEPLOYED_COMMIT=old and the
compose entry interpolating a shell-only variable (PUBLISH_COMMIT), the
resolved api environment is DEPLOYED_COMMIT: ""; with the entry
interpolating DEPLOYED_COMMIT itself, it is the STALE "old". So a stamp
sitting in the mounted .env can never be what the api publishes -- and a
smoke test that read it there would fetch a DIFFERENT archive than the one
the offer names, and report a false alarm about the offer.

THE FIX, AND WHAT IS PINNED HERE
--------------------------------
The smoke test reads the stamp from its OWN ENVIRONMENT ONLY -- the same
source the api publishes from -- and never out of a file.

These are BEHAVIOURAL tests: they run the REAL script (with a stub `curl`
that records every request) against a fixture .env that holds a DIFFERENT
commit from the one the environment carries, and assert that the archive the
script fetches is the ENVIRONMENT's. A copy of the logic in the test would
prove nothing about the script (AGENTS.md: "Verify against the real
function, not a reimplementation").

The structural assertions say the rule in one line -- the stamp comes from
`${DEPLOYED_COMMIT:-}`, and no code line reads the stamp key out of a file
-- but the LIVE run is what actually defends the behaviour.

WHAT THE 13-ENGINE PANEL FOUND HERE (2026-12-04)
-------------------------------------------------
The panel returned DO NOT SHIP: all 9 casting engines failed this file, and
it named two holes.

* M7b SURVIVED. The structural rule keyed on the LITERAL string "ENV_FILE",
  so a smoke test that read the stamp out of the MOUNTED PATH
  (/opt/depthsight/.env) was invisible to it, and the nine-suite run stayed
  GREEN (283 passed, 0 failed) with the defect silently reintroduced. The
  rule is now keyed on ANY spelling of an environment file -- the ENV_FILE
  variable, the DEPLOY_ENV_FILE knob, the literal mounted path, a relative
  .env -- because the panel MEASURED that the sidecar's working directory is
  `/` and the file is mounted read-only at /opt/depthsight/.env, and that a
  RELATIVE .env grep therefore reads NOTHING at all (so the literal path is
  the spelling that actually works in the container, and the faithful
  mutation).

* N4 (LOW, but real) had NO TEST AT ALL: the smoke test's LOUD-FAILURE
  branch -- ops/scripts/smoke-test.sh:326-331 (a 404 -> `[FAIL]`, an empty
  body -> `[FAIL]`) and the `exit "$FAIL"` at :342 -- was uncovered, while
  the SKIP case was covered. A gate that fails silently is exactly what
  this project is trying to prevent, so the loud-failure branch is now
  driven against a stub GitHub that answers 404, and against one that
  answers 200 with an EMPTY body.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SMOKE_TEST = REPO_ROOT / "ops" / "scripts" / "smoke-test.sh"

# The commit the CONTAINER ENVIRONMENT carries -- the one the api publishes
# and the one the offer names.
ENV_COMMIT = "1111111111111111111111111111111111111111"

# A DIFFERENT commit, sitting in the mounted .env. The whole point of the
# fixture is that the two sources are NOT the same value.
FILE_COMMIT = "2222222222222222222222222222222222222222"

# The URL the offer promises, for a given commit.
ARCHIVE_URL = "https://github.com/DiverseInc/DepthSight/archive/{commit}.tar.gz"

# The exact line the smoke test prints when the running build names no
# commit. It is pinned verbatim because other tooling matches it: the
# substring "SKIP the source archive check" is what
# tests/test_the_offer_is_served_over_a_verified_certificate.py greps for
# (its own assertion), so that part of the line must not be reworded.
#
# MEASURED 2026-12-04 (review panel, round 5): the line used to be
# "  [ok] SKIP the source archive check: no DEPLOYED_COMMIT is stamped",
# which presented a build that names NO commit as a SUCCESS. It now says
# what the case really is -- the running build names no commit -- and it
# is a warning, not an [ok]. The case still does not FAIL the smoke test,
# still writes no alert file
# and still leaves the exit status alone: the DEPLOY that did not publish
# the commit reports itself FAILED (owner's decision, 2026-12-04), and this
# script runs against the RUNNING site, whose health a missing stamp does
# not change.
SKIP_LINE = "  [warn] SKIP the source archive check: the running build names no commit (no DEPLOYED_COMMIT is stamped), so there is no archive to fetch"

# The spellings that name an ENVIRONMENT FILE.
#
# MEASURED 2026-12-04 by the 13-engine panel: the rule that used to key on
# the literal string "ENV_FILE" did NOT see a smoke test that greps the
# LITERAL MOUNTED PATH, and the nine-suite run stayed GREEN (283 passed,
# 0 failed) with the defect reintroduced. So the rule is keyed on every
# spelling a file can be named by:
#
#   ENV_FILE   -> $ENV_FILE and $DEPLOY_ENV_FILE (the script's own knob)
#   ENV_PATH   -> a path variable
#   DOTENV     -> $DOTENV
#   .env       -> /opt/depthsight/.env (the mounted path) and a relative
#                 .env
ENV_FILE_SPELLINGS = ("ENV_FILE", "ENV_PATH", "DOTENV", ".env")

# The spellings that name the STAMP. The api publishes DEPLOYED_COMMIT, so
# that is the key a reading of the stamp has to mention; the others are the
# names a script would give the value it read.
STAMP_SPELLINGS = (
    "DEPLOYED_COMMIT",
    "STAMPED_COMMIT",
    "STAMP_KEY",
    "PUBLISH_COMMIT",
    "DEPLOY_COMMIT",
)

# A line that RUNS a file: the POSIX `.` operator, `source`, or `eval`.
# Sourcing the mounted .env would put its DEPLOYED_COMMIT into the script's
# own environment -- the wrong stamp, through the right line.
EXECUTES_A_FILE = re.compile(r"(?:^|[\s;&|()])(?:\.|source|eval)\s+[\"'$/~]")

# An assignment, with an optional shell keyword in front of the name.
ASSIGNMENT = re.compile(
    r"^\s*(?:local|export|readonly|declare|typeset)?\s*"
    r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)\s*=(?!=)\s*(?P<rhs>.*)$"
)

# A variable whose name says it holds a commit.
STAMP_VARIABLE = re.compile(r"stamp|commit", re.IGNORECASE)

# A stub curl: it answers from a table keyed by the URL, and it RECORDS
# every request it was asked to make. `-o`/`-w` are understood so the real
# script can be run against it unchanged.
#
# The archive answer is configurable ($STUB_ARCHIVE_CODE / $STUB_ARCHIVE_BODY)
# so a test can make GitHub answer 404, or answer 200 with no bytes at all.
STUB_CURL = """cat > bin/curl <<'CURLSTUB'
#!/bin/bash
out=""
fmt=""
url=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift 2;;
    -w) fmt="$2"; shift 2;;
    --max-time) shift 2;;
    -*) shift;;
    *) url="$1"; shift;;
  esac
done
printf '%s\\n' "$url" >> "$CURL_LOG"
code=200
body="stub"
case "$url" in
  *"/archive/"*) code="$STUB_ARCHIVE_CODE"; body="$STUB_ARCHIVE_BODY";;
  *"/source"*) code=200; body="<html>DiverseInc/DepthSight</html>";;
  *"/ws"*) code=101; body="";;
  *"/api/v1/status"*) code=200; body='{"data":{"status":"ok"}}';;
esac
if [ -n "$out" ] && [ "$out" != "/dev/null" ]; then printf '%s' "$body" > "$out"; fi
if [ -z "$out" ]; then printf '%s' "$body"; fi
if [ -n "$fmt" ]; then printf '%s' "$code"; fi
exit 0
CURLSTUB
"""


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def _bash() -> str:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not available on this machine")
    return bash


def _run(body: str) -> dict:
    """Run a bash script and report what happened.

    The script is fed over STDIN (`bash -s`) as BYTES: as a command-line
    argument the Windows->WSL launcher re-quotes it and the quoting does not
    survive, and in text mode Windows rewrites every "\\n" to "\\r\\n" on the
    way into the pipe, which bash then reads as a stray carriage return.
    """
    proc = subprocess.run(
        [_bash(), "-s"],
        input=body.encode("utf-8"),
        capture_output=True,
        timeout=300,
    )
    stdout = proc.stdout.decode("utf-8", errors="replace")
    stderr = proc.stderr.decode("utf-8", errors="replace")
    rc = 255
    for line in stdout.splitlines():
        if line.startswith("RC="):
            rc = int(line[3:].strip() or "255")
    return {"rc": rc, "stdout": stdout, "stderr": stderr}


def _requests(stdout: str) -> list:
    """The URLs the stub curl was asked for, as reported by the driver."""
    out = []
    for line in stdout.splitlines():
        if line.startswith("REQUEST "):
            out.append(line[len("REQUEST "):].strip())
    return out


def _section(stdout: str, tag: str) -> str:
    """The lines the driver tagged with `tag`, as one string."""
    out = []
    for line in stdout.splitlines():
        if line.startswith(tag + " "):
            out.append(line[len(tag) + 1:])
    return "\n".join(out)


def _code_lines(script: str) -> list:
    """The script's CODE lines, with their numbers.

    A comment says what the script does; only a code line can do it. The
    structural rules below are about the code, so the comments are skipped.
    """
    out = []
    for number, line in enumerate(script.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        out.append((number, line))
    return out


def _mentions(line: str, spellings) -> bool:
    """Whether the line names any of the spellings (case-insensitively)."""
    lowered = line.lower()
    return any(spelling.lower() in lowered for spelling in spellings)


def _drive_smoke_test(
    env_commit: str,
    file_commit: str,
    archive_code: str = "200",
    archive_body: str = "tarball-bytes",
) -> dict:
    """Run the REAL smoke test with a fixture .env and a stubbed GitHub.

    The whole script is run (it is copied into the shell verbatim), because
    the interesting part is what it DECIDES: which archive it asks for, and
    its exit status, which is what carries a failure out of the `| tee`
    pipeline.

    `env_commit` is what the container ENVIRONMENT carries -- what the api
    publishes. `file_commit` is what the mounted .env carries -- a DIFFERENT
    commit, because a fixture where the two agree cannot show a disagreement.

    `archive_code`/`archive_body` are what the stubbed GitHub answers for the
    archive URL: 404, or a 200 with no bytes at all.
    """
    script = SMOKE_TEST.read_text(encoding="utf-8", errors="replace")
    export_stamp = ""
    if env_commit:
        export_stamp = f"export DEPLOYED_COMMIT='{env_commit}'\n"
    body = (
        "set -u\n"
        "WORK=$(mktemp -d) || exit 1\n"
        "trap 'rm -rf \"$WORK\"' EXIT\n"
        "cd \"$WORK\" || exit 1\n"
        "mkdir -p bin state\n"
        + STUB_CURL
        + "printf '#!/bin/bash\\nexit 0\\n' > bin/psql\n"
        "chmod +x bin/curl bin/psql\n"
        "cat > smoke-test.sh <<'SMOKETESTSCRIPT'\n"
        + script
        + "\nSMOKETESTSCRIPT\n"
        + f"printf '%s\\n' 'DEPLOYED_COMMIT={file_commit}' > \"$WORK/env\"\n"
        "export PATH=\"$WORK/bin:$PATH\"\n"
        "export CURL_LOG=\"$WORK/curl.log\"\n"
        f"export STUB_ARCHIVE_CODE='{archive_code}'\n"
        f"export STUB_ARCHIVE_BODY='{archive_body}'\n"
        "export STATE_DIR=\"$WORK/state\"\n"
        "export PUBLIC_BASE_URL=\"https://example.invalid\"\n"
        # The stub psql never connects anywhere, so this value is only
        # there because the script reads it under `set -u`.
        "export POSTGRES_PASSWORD=\"not-a-real-password\"\n"
        "export DEPLOY_ENV_FILE=\"$WORK/env\"\n"
        "unset DEPLOYED_COMMIT\n"
        + export_stamp
        + "bash smoke-test.sh\n"
        "echo \"RC=$?\"\n"
        "if [ -f \"$CURL_LOG\" ]; then sed 's/^/REQUEST /' \"$CURL_LOG\"; fi\n"
        # The log is what the operator reads, and the alert file is what
        # reaches the channel -- both are the "loud" part of a failure.
        "sed 's/^/LOG /' \"$STATE_DIR/smoke.log\" 2>/dev/null\n"
        "sed 's/^/ALERT /' \"$STATE_DIR/alert\" 2>/dev/null\n"
    )
    result = _run(body)
    result["requests"] = _requests(result["stdout"])
    result["log"] = _section(result["stdout"], "LOG")
    result["alert"] = _section(result["stdout"], "ALERT")
    return result


# --------------------------------------------------------------------------
# The rule, stated structurally
# --------------------------------------------------------------------------
class TestTheStampComesFromTheContainerEnvironment:
    def test_the_stamp_is_read_from_the_environment_variable(self):
        """The stamp is read out of the environment the api publishes from.

        WHY: the api publishes `os.getenv("DEPLOYED_COMMIT")`
        (api/routes/diagnostics.py:58), so the environment is the ONLY
        source that can hold what the api publishes.

        MEASURED 2026-12-04 with `docker compose config`: with .env holding
        DEPLOYED_COMMIT=old and the compose entry interpolating a
        shell-only variable, the resolved api environment is
        DEPLOYED_COMMIT: "". The file is not the source.
        """
        source = SMOKE_TEST.read_text(encoding="utf-8")
        assert "${DEPLOYED_COMMIT:-}" in source, (
            "the smoke test must read the stamp out of the environment with "
            f"the ${{DEPLOYED_COMMIT:-}} form; it does not:\n{source}"
        )

    def test_the_stamp_is_never_read_out_of_a_file(self):
        """No code line may read the stamp key out of an ENVIRONMENT FILE.

        WHY: a stamp read out of the mounted .env is a DIFFERENT source
        than the one the api publishes, so the two can disagree -- and the
        smoke test would then fetch the archive of a commit the api does
        NOT publish, and report a false alarm about the offer.

        MEASURED 2026-12-04 with `docker compose config`: with .env
        holding DEPLOYED_COMMIT=old and the compose entry interpolating
        DEPLOYED_COMMIT itself, the resolved api environment is the STALE
        "old"; interpolating a shell-only variable instead resolves it to
        "". The mounted file can therefore never be what the api
        publishes, so it must not be read for the stamp either.

        MEASURED 2026-12-04 by the 13-engine panel: the rule that used to
        key on the literal string "ENV_FILE" did NOT see a smoke test that
        greps the LITERAL MOUNTED PATH, and the whole nine-suite run stayed
        GREEN (283 passed, 0 failed) with the defect reintroduced. The rule
        is therefore keyed on ANY spelling of an environment file: the
        ENV_FILE variable, the DEPLOY_ENV_FILE knob, /opt/depthsight/.env,
        a relative .env. The panel MEASURED that the sidecar's working
        directory is `/` and the file is mounted read-only at
        /opt/depthsight/.env, so the literal path is the spelling that
        actually works in the container (and a relative .env grep reads
        NOTHING at all).

        THE MUTATION THAT KILLS THIS TEST: the smoke test greps
        /opt/depthsight/.env for DEPLOYED_COMMIT instead of using
        $ENV_FILE -- RED.
        """
        source = SMOKE_TEST.read_text(encoding="utf-8")
        offenders = [
            (number, line)
            for number, line in _code_lines(source)
            if _mentions(line, STAMP_SPELLINGS)
            and _mentions(line, ENV_FILE_SPELLINGS)
        ]
        assert not offenders, (
            "the smoke test reads the deployed commit out of a file: "
            + "; ".join(
                f"line {number}: {line.strip()!r}" for number, line in offenders
            )
            + ". The stamp has to come from the container environment, which "
            "is where the api reads it from."
        )

    def test_the_environment_file_is_never_sourced_or_executed(self):
        """The mounted .env is SANITY-CHECKED, never RUN.

        WHY: sourcing (or eval'ing) the mounted .env puts its contents into
        the script's own environment -- and the mounted file CAN carry
        DEPLOYED_COMMIT, which is exactly the value the api does NOT
        publish. A sourced .env would import the wrong stamp through the
        very line that is supposed to read the right one, and the rule
        above would not see it: the sourcing line does not have to name the
        stamp at all.

        MEASURED 2026-12-04 in the mutation worktree (C:/dev/smoke-r4): a
        smoke test that sources $ENV_FILE -- whose fixture carries a
        DIFFERENT commit -- fetches the FIXTURE's archive instead of the
        environment's, and the behavioural test
        test_it_fetches_the_archive_of_the_commit_the_environment_carries
        goes RED. A file that carried no stamp would leave the stamp alone,
        which is why this rule has to be structural rather than
        behavioural.

        THE MUTATION THAT KILLS THIS TEST: `. /opt/depthsight/.env` (or
        `source "$ENV_FILE"`, or `eval "$(cat "$ENV_FILE")"`) -- RED.
        """
        source = SMOKE_TEST.read_text(encoding="utf-8")
        offenders = [
            (number, line)
            for number, line in _code_lines(source)
            if _mentions(line, ENV_FILE_SPELLINGS)
            and EXECUTES_A_FILE.search(line)
        ]
        assert not offenders, (
            "the smoke test runs the environment file: "
            + "; ".join(
                f"line {number}: {line.strip()!r}" for number, line in offenders
            )
            + ". Running it would put a DEPLOYED_COMMIT the api does not "
            "publish into the script's own environment."
        )

    def test_every_assignment_of_the_stamp_comes_from_the_environment(self):
        """Wherever the stamp is ASSIGNED, it comes from the environment.

        WHY: the container's own environment is the ONLY source that can
        hold what the api publishes (api/routes/diagnostics.py:58). An
        assignment that takes the stamp from anything else -- a file, a
        temp copy of a file, the output of a helper -- is the same defect
        wearing a different hat, and the rule above only sees the ones
        that name a file ON THE SAME LINE.

        MEASURED 2026-12-04 by the 13-engine panel: the nine-suite run
        stayed GREEN (283 passed, 0 failed) while the smoke test read the
        stamp out of the mounted file, because no rule looked at where the
        stamp was ASSIGNED from.

        THE MUTATION THAT KILLS THIS TEST: the stamp is assigned from
        anything other than `${DEPLOYED_COMMIT:-}` -- RED.
        """
        source = SMOKE_TEST.read_text(encoding="utf-8")
        offenders = []
        for number, line in _code_lines(source):
            match = ASSIGNMENT.match(line)
            if not match:
                continue
            name = match.group("name")
            if not STAMP_VARIABLE.search(name):
                continue
            if "url" in name.lower():
                # A URL BUILT from the stamp is not a source of the stamp.
                continue
            if "${DEPLOYED_COMMIT" not in match.group("rhs"):
                offenders.append((number, line))
        assert not offenders, (
            "the stamp is assigned from something other than the container "
            "environment: "
            + "; ".join(
                f"line {number}: {line.strip()!r}" for number, line in offenders
            )
            + ". The environment is the only source that can hold what the "
            "api publishes."
        )


# --------------------------------------------------------------------------
# The rule, proved by a real run
# --------------------------------------------------------------------------
class TestTheSmokeTestChecksTheCommitTheApiPublishes:
    def test_it_fetches_the_archive_of_the_commit_the_environment_carries(self):
        """The environment wins over the mounted file.

        WHY: the api publishes the commit it carries in its environment, so
        the archive the smoke test checks has to be THAT one's. A file that
        carries a different commit is the disagreement that produced the
        false alarm the reviewer panel measured.

        MEASURED 2026-12-04 with `docker compose config`: the api's
        environment resolves to the shell's value, and a stamp left in the
        mounted .env resolves to "" -- so the file's commit is never what
        the api publishes.
        """
        result = _drive_smoke_test(ENV_COMMIT, FILE_COMMIT)
        assert result["rc"] == 0, result["stdout"] + result["stderr"]
        archives = [r for r in result["requests"] if "/archive/" in r]
        assert archives == [ARCHIVE_URL.format(commit=ENV_COMMIT)], (
            f"the smoke test asked for {archives}; it has to ask for the "
            "archive of the commit the ENVIRONMENT carries"
        )
        assert FILE_COMMIT not in result["stdout"], (
            "the smoke test used the commit from the mounted file: "
            + result["stdout"]
        )

    def test_a_stamp_only_in_the_mounted_file_is_not_used(self):
        """A file-only stamp is ignored, and the check is SKIPPED.

        WHY: the api publishes NO commit when its environment carries none,
        so the offer names no archive and there is nothing to check. The
        file's stamp is the one value the api cannot be publishing -- using
        it would fetch an archive of a commit the service is not running,
        which is exactly the false alarm.

        MEASURED 2026-12-04 with `docker compose config`: with .env holding
        DEPLOYED_COMMIT=old and the compose entry interpolating a
        shell-only variable, the resolved api environment is
        DEPLOYED_COMMIT: "" -- the stale file is ignored by the api, so the
        smoke test has to ignore it too.
        """
        result = _drive_smoke_test("", FILE_COMMIT)
        assert result["rc"] == 0, (
            "the smoke test failed a deployment with no stamped commit: "
            + result["stdout"]
            + result["stderr"]
        )
        assert [r for r in result["requests"] if "/archive/" in r] == [], (
            "the smoke test fetched an archive for a commit only the "
            "mounted file carries: " + str(result["requests"])
        )
        assert SKIP_LINE in result["stdout"], (
            "the skip is not reported with the exact line the ops tooling "
            f"greps for ({SKIP_LINE!r}): " + result["stdout"]
        )
        assert FILE_COMMIT not in result["stdout"], (
            "the smoke test used the commit from the mounted file: "
            + result["stdout"]
        )


# --------------------------------------------------------------------------
# The gate has to fail LOUDLY
# --------------------------------------------------------------------------
class TestTheSmokeTestFailsLoudly:
    def test_an_archive_that_is_not_there_fails_the_smoke_test(self):
        """A 404 archive FAILS the smoke test, and says what is wrong.

        WHY: the offer names a file that is not there. The ops container
        runs this every five minutes, and the operator only hears about it
        through the log and the alert file -- so a gate that fails SILENTLY
        is exactly what this project is trying to prevent.

        MEASURED 2026-12-04 by the 13-engine panel (N4): the smoke test's
        LOUD-FAILURE branch -- ops/scripts/smoke-test.sh:326-331 (a 404 ->
        `[FAIL]`, an empty body -> `[FAIL]`) and the `exit "$FAIL"` at :342
        -- had NO test at all, while the SKIP case was covered. MEASURED
        2026-12-03: the whole block is piped into `tee`, so it runs in a
        SUBSHELL and the FAIL=1 set inside it never reaches the parent
        shell (the script's own comment at :334-338) -- the EXIT STATUS is
        the only thing that carries the failure out, and the alert file is
        written from it.

        THE MUTATION THAT KILLS THIS TEST: the FAIL branch is dropped, so
        a 404 archive is accepted -- RED.
        """
        result = _drive_smoke_test(
            ENV_COMMIT, FILE_COMMIT, archive_code="404", archive_body="Not Found"
        )
        assert result["rc"] != 0, (
            "the smoke test passed with an archive that does not exist: "
            + result["stdout"]
        )
        assert "[FAIL]" in result["log"], (
            "the smoke test's LOG does not say [FAIL]: " + result["log"]
        )
        assert "404" in result["stdout"], (
            "the failure does not report the status it got: " + result["stdout"]
        )
        assert ARCHIVE_URL.format(commit=ENV_COMMIT) in result["stdout"], (
            "the failure does not name the archive that is missing: "
            + result["stdout"]
        )
        assert FILE_COMMIT not in result["stdout"], (
            "the smoke test checked the commit from the mounted file: "
            + result["stdout"]
        )
        assert "FAILED" in result["alert"], (
            "the failure did not reach the alert file the operator reads: "
            + result["alert"]
        )

    def test_an_empty_archive_fails_the_smoke_test(self):
        """A 200 with NO BYTES is not an archive, and it FAILS.

        WHY: GitHub answers 200 with an empty body for a tarball that is
        not there. A check that only looks at the status code calls that a
        healthy offer -- the offer promises a downloadable file, and an
        empty file is not a download.

        MEASURED 2026-12-04 by the 13-engine panel (N4): the empty-body
        branch -- ops/scripts/smoke-test.sh:329-331 -- was untested here.
        MEASURED 2026-12-04 in the mutation worktree (C:/dev/smoke-r4): with
        the branch dropped, the run exits 0 and the operator is told
        nothing.

        THE MUTATION THAT KILLS THIS TEST: the empty-body branch is
        dropped, so an EMPTY archive is accepted -- RED.
        """
        result = _drive_smoke_test(
            ENV_COMMIT, FILE_COMMIT, archive_code="200", archive_body=""
        )
        assert result["rc"] != 0, (
            "the smoke test passed with an EMPTY archive: " + result["stdout"]
        )
        assert "[FAIL]" in result["log"], (
            "the smoke test's LOG does not say [FAIL]: " + result["log"]
        )
        assert "empty" in result["stdout"].lower(), (
            "the failure does not say the archive was empty: " + result["stdout"]
        )
        assert ARCHIVE_URL.format(commit=ENV_COMMIT) in result["stdout"], (
            "the failure does not name the archive that is empty: "
            + result["stdout"]
        )
        assert "FAILED" in result["alert"], (
            "the failure did not reach the alert file the operator reads: "
            + result["alert"]
        )

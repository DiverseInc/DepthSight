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
"""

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

# The exact line the ops tooling greps for. It is pinned verbatim because
# other tooling matches it, so it must not be reworded.
SKIP_LINE = "  [ok] SKIP the source archive check: no DEPLOYED_COMMIT is stamped"

# A stub curl: it answers from a table keyed by the URL, and it RECORDS
# every request it was asked to make. `-o`/`-w` are understood so the real
# script can be run against it unchanged.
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
  *"/archive/"*) code=200; body="tarball-bytes";;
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


def _drive_smoke_test(env_commit: str, file_commit: str) -> dict:
    """Run the REAL smoke test with a fixture .env and a stubbed GitHub.

    The whole script is run (it is copied into the shell verbatim), because
    the interesting part is what it DECIDES: which archive it asks for, and
    its exit status, which is what carries a failure out of the `| tee`
    pipeline.

    `env_commit` is what the container ENVIRONMENT carries -- what the api
    publishes. `file_commit` is what the mounted .env carries -- a DIFFERENT
    commit, because a fixture where the two agree cannot show a disagreement.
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
    )
    result = _run(body)
    result["requests"] = _requests(result["stdout"])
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
        """No code line may read the stamp key out of a file.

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
        """
        source = SMOKE_TEST.read_text(encoding="utf-8")
        offenders = [
            (number, line)
            for number, line in _code_lines(source)
            if ("DEPLOYED_COMMIT" in line or "STAMP_KEY" in line)
            and "ENV_FILE" in line
        ]
        assert not offenders, (
            "the smoke test reads the deployed commit out of a file: "
            + "; ".join(
                f"line {number}: {line.strip()!r}" for number, line in offenders
            )
            + ". The stamp has to come from the container environment, which "
            "is where the api reads it from."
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

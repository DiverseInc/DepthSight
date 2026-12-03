"""The AUTOMATIC (CI/CD) deploy must publish the commit it built.

THE DEFECT THIS PINS (MEASURED 2026-12-03 on the live host)
-----------------------------------------------------------
`GET /api/v1/status` published `"commit": null` on production, and the ops
smoke log said, on every single run:

    [ok] SKIP the source archive check: no DEPLOYED_COMMIT is stamped

So the AGPL-3.0 section 13 offer had no commit to name: it fell back to "the
tip of main, and email the owner for the exact one". The offer's promise --
that the archive it names is the exact tree of the running build -- was not
machine-checkable, because the running build never said which commit it was.

WHY THE AUTOMATIC DEPLOY WAS THE ONE THAT MISSED IT
---------------------------------------------------
There is exactly ONE implementation of the stamp,
`ops/scripts/record_deployed_commit.sh`, and TWO deploy paths call it:

  * the MANUAL path (AGENTS.md, the web terminal): it calls the script, which
    writes `DEPLOYED_COMMIT=<sha>` into `.env`, which `docker-compose.yml`
    hands to the api service as `env_file`;
  * `update.sh` (the one-click installer's updater): the same script.

The Elestio CI/CD build path calls NEITHER. MEASURED on the host: the
UpdateBuild log never mentions the stamp script, and the deployed `.env`
(4,148 bytes / 141 lines) carries NO `DEPLOYED_COMMIT` line -- while the SAME
host's stamp script works perfectly when it is called by hand (its log line
`DEPLOYED_COMMIT=59fee674a31196235730ab44c97deb5beb754de8` was printed).

THE FIX, AND WHY IT LOOKS LIKE THIS
-----------------------------------
The obvious fix -- "let the CI path write the stamp into `.env` too" -- CANNOT
work on that host, and the failure was MEASURED, not guessed: Elestio OWNS
`.env`. When a lifecycle hook changes that file, Elestio takes its "Creating
.env file" path and dies on its own `chmod -i` (GNU chmod: "unexpected
argument '-i' found"), and the build fails in 6-7 seconds. Three UpdateBuilds
were lost to it.

So the fix never writes `.env`. It hands the commit to the RUNNING api
container through the compose ENVIRONMENT instead:

  1. `docker-compose.yml` gives the api (and the ops sidecar) a
     `DEPLOYED_COMMIT=${DEPLOYED_COMMIT:-}` entry. MEASURED with
     `docker compose config` against the real compose file: the value is
     resolved from the shell environment FIRST and from the project `.env`
     file SECOND, so the manual path (stamp in `.env`) and the automatic path
     (variable exported before `docker compose up`) BOTH work, and with
     neither the value is EMPTY -- which the api publishes as no commit at
     all, which is the truth rather than a lie;
  2. `ops/scripts/publish_deployed_commit.sh` asks the ONE stamp script for
     the validated commit (`--print`: all the same refusals, no write), hands
     it to compose through the environment, re-creates ONLY the api and the
     ops sidecar, and READS THE VALUE BACK OUT of the running container;
  3. the Elestio pipeline runs that script as its post-deploy hook. A hook
     failure must never fail a deploy -- availability outranks metadata --
     so the hook command ends in `; exit 0` and the refusal stays visible in
     the build log.

WHAT WOULD BE A LIE, AND IS NOT DONE HERE
-----------------------------------------
A stamp that outlives the deploy that wrote it would be a FALSE claim: the
offer would name an archive that is not the tree the service is running. So
the value is NEVER stored in a file that survives the deploy: it is exported
into the container's environment, and it is only ever published when the hook
actually ran. If the hook is missing, the api publishes NO commit -- exactly
as it does today -- instead of a stale one.
"""

import base64
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
COMPOSE_YML = REPO_ROOT / "docker-compose.yml"
AGENTS_MD = REPO_ROOT / "AGENTS.md"
STAMP_SCRIPT = "ops/scripts/record_deployed_commit.sh"
PUBLISH_SCRIPT = "ops/scripts/publish_deployed_commit.sh"

# The ONE public repository the AGPL-3.0 section 13 offer names. The stamp
# script refuses to stamp a commit whose origin is anything else, so the
# fixture DECLARES this url -- and an insteadOf rewrite maps it onto a local
# bare repository, so the real check runs without touching the network.
PUBLIC_URL = "https://github.com/DiverseInc/DepthSight.git"

# The services that have to CARRY the stamp: the api publishes it, and the ops
# sidecar is what checks that the archive the offer names really exists.
STAMPED_SERVICES = ("api", "ops")


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def _bash() -> str:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not available on this machine")
    return bash


def _compose_service_block(service: str) -> str:
    """The text of one service block of docker-compose.yml."""
    compose = COMPOSE_YML.read_text(encoding="utf-8")
    match = re.search(
        rf"(?ms)^  {re.escape(service)}:\n(.*?)(?=^  \w|\Z)", compose
    )
    assert match, f"docker-compose.yml has no {service} service block"
    return match.group(1)


def _environment_block(service: str) -> str:
    """The `environment:` list of one service block."""
    block = _compose_service_block(service)
    match = re.search(r"(?ms)^    environment:\n(.*?)(?=^    \w|\Z)", block)
    assert match, f"the {service} service has no environment: block"
    return match.group(1)


def _environment_entries(service: str) -> list:
    """The LIST ENTRIES of one service's `environment:` block.

    Only the entries: the block also carries the comments that explain them,
    and a comment is not a value.
    """
    env = _environment_block(service)
    return [
        line.strip()
        for line in env.splitlines()
        if line.strip().startswith("- ") and not line.strip().startswith("- #")
    ]


def _hook_commands() -> list:
    """Every command line in AGENTS.md that invokes the publish script."""
    agents = AGENTS_MD.read_text(encoding="utf-8")
    return [
        line.strip()
        for line in agents.splitlines()
        if PUBLISH_SCRIPT in line and "bash " in line
    ]


def _drive_publish(setup: str = "", readback=None):
    """Run the REAL publish script in a throwaway git repository with a fake
    `docker` on PATH, and report what happened.

    The fake docker records every call it receives and, for
    `compose exec -T api printenv DEPLOYED_COMMIT`, prints the value the
    environment carries -- which is how the real container answers. `readback`
    overrides that answer, so a container that does NOT carry the commit can
    be simulated.
    """
    body = (
        "set -u\n"
        'WORK=$(mktemp -d) || exit 1\n'
        'ORIGIN_BASE=$(mktemp -d) || exit 1\n'
        'BIN=$(mktemp -d) || exit 1\n'
        "trap 'rm -rf \"$WORK\" \"$ORIGIN_BASE\" \"$BIN\"' EXIT\n"
        'cd "$WORK" || exit 1\n'
        "git init -q . >/dev/null 2>&1\n"
        "git config user.email t@example.com\n"
        "git config user.name t\n"
        # The two scripts are put in the tree BEFORE the commit, because in
        # the real repository they are TRACKED files: a checkout that carried
        # them as untracked files would be dirty, and the stamp script
        # refuses a dirty checkout -- for the wrong reason.
        #
        # They travel as base64 rather than as a path: the script runs under
        # WSL, where a Windows path does not exist.
        "mkdir -p ops/scripts\n"
        f"printf '%s' '{_b64(STAMP_SCRIPT)}' | base64 -d > ops/scripts/record_deployed_commit.sh\n"
        f"printf '%s' '{_b64(PUBLISH_SCRIPT)}' | base64 -d > ops/scripts/publish_deployed_commit.sh\n"
        "printf 'print(1)\\n' > app.py\n"
        "printf 'services: {}\\n' > docker-compose.yml\n"
        "printf '.env\\n' > .gitignore\n"
        "git add -A >/dev/null 2>&1\n"
        "git commit -qm first >/dev/null 2>&1\n"
    )
    body += (
        'git init -q --bare "$ORIGIN_BASE/origin.git" >/dev/null 2>&1\n'
        f'git remote add origin "{PUBLIC_URL}"\n'
        'git config "url.$ORIGIN_BASE/origin.git.insteadOf" '
        f'"{PUBLIC_URL}"\n'
        "git push -q origin HEAD:refs/heads/main >/dev/null 2>&1\n"
        "git fetch -q origin >/dev/null 2>&1\n"
    )
    body += (
        "printf 'POSTGRES_PASSWORD=secret\\n' > .env\n"
        # The fake docker: it records every call, and it answers the
        # read-back exactly the way the real container would -- with the
        # value the environment carries.
        'cat > "$BIN/docker" <<\'FAKE\'\n'
        "#!/bin/sh\n"
        'printf "docker %s\\n" "$*" >> "$DOCKER_LOG"\n'
        'if [ "$1" = "compose" ] && [ "$2" = "exec" ]; then\n'
        '  if [ -n "${FAKE_READBACK:-}" ]; then\n'
        '    printf "%s\\n" "$FAKE_READBACK"\n'
        "  else\n"
        '    printf "%s\\n" "${DEPLOYED_COMMIT:-}"\n'
        "  fi\n"
        "  exit 0\n"
        "fi\n"
        "exit 0\n"
        "FAKE\n"
        'chmod +x "$BIN/docker"\n'
        'export PATH="$BIN:$PATH"\n'
        'export DOCKER_LOG="$WORK/docker.log"\n'
        "SHA=$(git rev-parse HEAD)\n"
    )
    if readback is not None:
        body += f'export FAKE_READBACK="{readback}"\n'
    body += setup
    body += (
        "( bash ops/scripts/publish_deployed_commit.sh )\n"
        "rc=$?\n"
        "printf 'RC=%s\\n' \"$rc\"\n"
        "printf 'SHA=%s\\n' \"$SHA\"\n"
        "printf 'ENV=%s\\n' \"$(base64 \"$WORK/.env\" | tr -d '\\n')\"\n"
        "if [ -f \"$WORK/docker.log\" ]; then\n"
        "  printf 'DOCKERLOG=%s\\n' \"$(base64 \"$WORK/docker.log\" | tr -d '\\n')\"\n"
        "else\n"
        "  printf 'DOCKERLOG=\\n'\n"
        "fi\n"
    )

    proc = subprocess.run(
        [_bash(), "-s"],
        input=body.encode("utf-8"),
        capture_output=True,
        timeout=300,
    )
    out = proc.stdout.decode("utf-8", errors="replace")
    err = proc.stderr.decode("utf-8", errors="replace")
    fields = {}
    for line in out.splitlines():
        key, _sep, value = line.partition("=")
        if key in ("RC", "SHA", "ENV", "DOCKERLOG"):
            fields[key] = value
    log_b64 = fields.get("DOCKERLOG", "")
    return {
        "rc": int(fields.get("RC", "255")),
        "stdout": out,
        "stderr": err,
        "sha": fields.get("SHA", ""),
        "env": base64.b64decode(fields.get("ENV", "")) if fields.get("ENV") else b"",
        "docker_log": (
            base64.b64decode(log_b64).decode("utf-8", errors="replace")
            if log_b64
            else ""
        ),
    }


def _b64(relative_path: str) -> str:
    """A repository file as base64, for the shell to decode.

    The scripts run under WSL, where a Windows path does not exist, so the
    bytes travel in the script itself rather than as a path.
    """
    return base64.b64encode((REPO_ROOT / relative_path).read_bytes()).decode()


def _drive_stamp_print(setup: str = "", publish: str = "published"):
    """Run the REAL stamp script in `--print` mode in a throwaway repository."""
    body = (
        "set -u\n"
        'WORK=$(mktemp -d) || exit 1\n'
        'ORIGIN_BASE=$(mktemp -d) || exit 1\n'
        "trap 'rm -rf \"$WORK\" \"$ORIGIN_BASE\"' EXIT\n"
        'cd "$WORK" || exit 1\n'
        "git init -q . >/dev/null 2>&1\n"
        "git config user.email t@example.com\n"
        "git config user.name t\n"
        # The script is put in the tree BEFORE the commit: an untracked file
        # would make the checkout dirty, and the stamp script refuses a dirty
        # checkout -- for the wrong reason.
        f"printf '%s' '{_b64(STAMP_SCRIPT)}' | base64 -d > stamp.sh\n"
        "printf 'print(1)\\n' > app.py\n"
        "printf 'services: {}\\n' > docker-compose.yml\n"
        "printf '.env\\n' > .gitignore\n"
        "git add -A >/dev/null 2>&1\n"
        "git commit -qm first >/dev/null 2>&1\n"
    )
    if publish != "no-remote":
        body += (
            'git init -q --bare "$ORIGIN_BASE/origin.git" >/dev/null 2>&1\n'
            f'git remote add origin "{PUBLIC_URL}"\n'
            'git config "url.$ORIGIN_BASE/origin.git.insteadOf" '
            f'"{PUBLIC_URL}"\n'
            "git push -q origin HEAD:refs/heads/main >/dev/null 2>&1\n"
            "git fetch -q origin >/dev/null 2>&1\n"
        )
    if publish == "unpushed":
        # A second commit that is NEVER pushed: HEAD points at it, so the
        # published refs do not contain it.
        body += (
            "printf 'print(2)\\n' > app.py\n"
            "git commit -qam second >/dev/null 2>&1\n"
        )
    body += (
        "printf 'POSTGRES_PASSWORD=secret\\n' > .env\n"
        "SHA=$(git rev-parse HEAD)\n"
        + setup
        + "( bash stamp.sh --print )\n"
        "rc=$?\n"
        "printf 'RC=%s\\n' \"$rc\"\n"
        "printf 'SHA=%s\\n' \"$SHA\"\n"
        "printf 'ENV=%s\\n' \"$(base64 \"$WORK/.env\" | tr -d '\\n')\"\n"
    )
    proc = subprocess.run(
        [_bash(), "-s"],
        input=body.encode("utf-8"),
        capture_output=True,
        timeout=300,
    )
    out = proc.stdout.decode("utf-8", errors="replace")
    err = proc.stderr.decode("utf-8", errors="replace")
    fields = {}
    for line in out.splitlines():
        key, _sep, value = line.partition("=")
        if key in ("RC", "SHA", "ENV"):
            fields[key] = value
    return {
        "rc": int(fields.get("RC", "255")),
        "stdout": out,
        "stderr": err,
        "sha": fields.get("SHA", ""),
        "env": base64.b64decode(fields.get("ENV", "")) if fields.get("ENV") else b"",
    }


# --------------------------------------------------------------------------
# The compose file has to carry the stamp into the containers
# --------------------------------------------------------------------------
class TestTheComposeFileCarriesTheStamp:
    @pytest.mark.parametrize("service", STAMPED_SERVICES)
    def test_the_service_carries_the_commit(self, service: str):
        """`environment:` beats `env_file:`, so this entry is what decides
        what the container sees."""
        entries = _environment_entries(service)
        stamped = [e for e in entries if e.startswith("- DEPLOYED_COMMIT")]
        assert stamped, (
            f"the {service} service has no DEPLOYED_COMMIT entry in its "
            "environment: list. The api publishes that value as the `commit` "
            "field of GET /api/v1/status, and the ops sidecar checks the "
            "archive it names."
        )

    @pytest.mark.parametrize("service", STAMPED_SERVICES)
    def test_the_value_is_resolved_at_deploy_time(self, service: str):
        """A hardcoded sha would be a stamp of a commit nobody deployed.

        MEASURED by the mutation proof on 2026-12-03: the first version of
        this test looped over the entries, so DELETING the entry made the
        loop run zero times and the test pass VACUOUSLY. So the entry is
        asserted to be there first, and exactly one: the loop cannot be
        empty.
        """
        stamped = [
            e for e in _environment_entries(service) if "DEPLOYED_COMMIT" in e
        ]
        assert len(stamped) == 1, (
            f"the {service} service must carry exactly one DEPLOYED_COMMIT "
            f"entry in its environment: list; it carries {stamped}"
        )
        entry = stamped[0]
        assert "${" in entry, (
            f"the {service} service carries a LITERAL commit: {entry!r}. "
            "The value has to be resolved by compose at deploy time."
        )
        assert not re.search(r"[0-9a-f]{40}", entry), (
            f"the {service} service carries a hardcoded commit sha: {entry!r}"
        )

    def test_the_api_keeps_reading_the_environment_file(self):
        """The manual path still works: the stamp script writes `.env`, and
        the api still gets that file."""
        block = _compose_service_block("api")
        assert "env_file: .env" in block, (
            "the api service must keep reading .env, or the documented manual "
            "deploy (which stamps .env) stops working"
        )

    def test_the_value_is_optional(self):
        """With nothing set, the value is EMPTY -- and an empty value is
        published as NO commit, which is the truth rather than a lie."""
        for service in STAMPED_SERVICES:
            stamped = [
                e for e in _environment_entries(service) if "DEPLOYED_COMMIT" in e
            ]
            assert len(stamped) == 1, (
                f"the {service} service must carry exactly one "
                f"DEPLOYED_COMMIT entry; it carries {stamped}"
            )
            assert ":-" in stamped[0] or "?" in stamped[0], (
                f"the {service} service's DEPLOYED_COMMIT entry is not "
                f"optional: {stamped[0]!r}. An unset variable must resolve "
                "to an empty value, not to a broken deploy."
            )


# --------------------------------------------------------------------------
# The stamp script can answer without writing
# --------------------------------------------------------------------------
class TestTheStampScriptCanPrintWithoutWriting:
    def test_print_mode_prints_the_commit_and_writes_nothing(self):
        result = _drive_stamp_print()
        assert result["rc"] == 0, result["stderr"]
        assert result["sha"] in result["stdout"], (
            "the --print mode must print the commit it validated"
        )
        assert b"DEPLOYED_COMMIT=" not in result["env"], (
            "the --print mode must not write the stamp into .env: it answers "
            "a question, it does not record anything"
        )

    def test_print_mode_prints_only_the_commit(self):
        """The caller captures stdout, so stdout has to be the sha and
        nothing else."""
        result = _drive_stamp_print()
        printed = [
            line.strip()
            for line in result["stdout"].splitlines()
            if line.strip() and not line.startswith(("RC=", "SHA=", "ENV="))
        ]
        assert printed == [result["sha"]], (
            f"--print must print exactly one line -- the commit -- but it "
            f"printed {printed}"
        )

    def test_print_mode_still_refuses_a_dirty_checkout(self):
        """The refusals are the point of the script; a mode that skipped them
        would let the CI path publish a commit the tree does not match."""
        result = _drive_stamp_print("printf 'SECRET = 1\\n' > sneaky.py\n")
        assert result["rc"] == 1, (result["stdout"], result["stderr"])
        assert "REFUSING" in result["stderr"]

    def test_print_mode_refuses_a_commit_that_is_not_published(self):
        result = _drive_stamp_print(publish="unpushed")
        assert result["rc"] == 1, (result["stdout"], result["stderr"])
        assert "not published" in result["stderr"].lower()

    def test_the_default_mode_still_writes_the_environment_file(self):
        """Adding a mode must not change what the manual path does."""
        source = (REPO_ROOT / STAMP_SCRIPT).read_text(encoding="utf-8")
        assert "--print" in source
        # The write still happens on the default path: the file ends with the
        # stamp assignment, and the mode switch only decides what happens
        # AFTER the validation.
        assert 'DEPLOYED_COMMIT=" sha cr' in source


# --------------------------------------------------------------------------
# The publish script
# --------------------------------------------------------------------------
class TestThePublishScript:
    def test_the_script_exists(self):
        assert (REPO_ROOT / PUBLISH_SCRIPT).is_file(), (
            f"{PUBLISH_SCRIPT} must exist: it is how the automatic deploy "
            "publishes the commit it built"
        )

    def test_it_never_writes_the_environment_file(self):
        """MEASURED: Elestio owns `.env` on that host, and a hook that
        changes it kills the build in 6-7 seconds."""
        source = (REPO_ROOT / PUBLISH_SCRIPT).read_text(encoding="utf-8")
        for line in source.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if re.search(r"(?<![\d&])>{1,2}(?!&)", stripped):
                assert ".env" not in stripped, (
                    f"the publish script redirects into .env: {stripped!r}. "
                    "Elestio owns that file on the deploy host and a change to "
                    "it fails the whole build."
                )

    def test_it_never_computes_the_commit_itself(self):
        """The validation lives in exactly ONE script. A second copy would
        drift, and the offer's claim would be true of whichever copy ran."""
        source = (REPO_ROOT / PUBLISH_SCRIPT).read_text(encoding="utf-8")
        assert "git rev-parse" not in source, (
            "the publish script must not take the commit itself; it has to ask "
            + STAMP_SCRIPT
        )
        assert "git " not in source, (
            "the publish script runs no git command at all: the whole "
            "validation belongs to " + STAMP_SCRIPT
        )

    def test_it_asks_the_one_stamp_script(self):
        """MEASURED by the mutation proof on 2026-12-03: the first version
        of this test looked for the stamp script's path anywhere in the
        file -- and a COMMENT mentions that path, so replacing the CALL
        with a second implementation of the stamp left it green. So the
        assertion is on an EXECUTABLE line, not on the text of the file."""
        source = (REPO_ROOT / PUBLISH_SCRIPT).read_text(encoding="utf-8")
        executable = [
            line
            for line in source.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        callers = [line for line in executable if STAMP_SCRIPT in line]
        assert callers, (
            "the publish script must ask " + STAMP_SCRIPT + " for the commit"
        )
        assert any("--print" in line for line in callers), (
            "the publish script must ask for the commit WITHOUT writing it "
            "into .env"
        )

    def test_a_clean_deployment_publishes_the_commit(self):
        result = _drive_publish()
        assert result["rc"] == 0, (result["stdout"], result["stderr"])
        assert f"DEPLOYED_COMMIT_PUBLISHED={result['sha']}" in result["stdout"], (
            "the publish script must say which commit it published"
        )

    def test_it_recreates_only_the_api_and_the_ops_sidecar(self):
        """Recreating everything would restart the whole stack for a
        metadata value; recreating nothing would publish nothing."""
        result = _drive_publish()
        assert result["rc"] == 0, (result["stdout"], result["stderr"])
        up = [
            line
            for line in result["docker_log"].splitlines()
            if "compose up" in line
        ]
        assert len(up) == 1, f"expected exactly one compose up, got {up}"
        call = up[0]
        assert "--force-recreate" in call, call
        assert "--no-deps" in call, call
        for service in STAMPED_SERVICES:
            assert re.search(rf"\b{service}\b", call), (
                f"the {service} service was not re-created: {call}"
            )

    def test_the_running_container_is_asked_for_the_value(self):
        """The value that matters is the one in the RUNNING container."""
        result = _drive_publish()
        assert result["rc"] == 0, (result["stdout"], result["stderr"])
        assert "compose exec -T api printenv DEPLOYED_COMMIT" in (
            result["docker_log"]
        ), result["docker_log"]

    def test_it_fails_when_the_running_container_does_not_carry_the_commit(self):
        result = _drive_publish(readback="0000000000000000000000000000000000000000")
        assert result["rc"] == 1, (result["stdout"], result["stderr"])
        assert "publish_deployed_commit" in result["stderr"], (
            "the refusal has to say who is speaking"
        )
        assert result["sha"] in result["stderr"], (
            "the refusal has to name the commit it expected"
        )

    def test_it_leaves_the_environment_file_untouched(self):
        result = _drive_publish()
        assert result["rc"] == 0, (result["stdout"], result["stderr"])
        assert result["env"] == b"POSTGRES_PASSWORD=secret\n", (
            "the publish script changed .env: " + repr(result["env"])
        )

    def test_a_dirty_checkout_stops_it_before_any_container_is_touched(self):
        result = _drive_publish("printf 'SECRET = 1\\n' > sneaky.py\n")
        assert result["rc"] == 1, (result["stdout"], result["stderr"])
        assert result["docker_log"] == "", (
            "the publish script touched a container even though the checkout "
            "was not the committed tree: " + result["docker_log"]
        )


# --------------------------------------------------------------------------
# The hook the pipeline runs
# --------------------------------------------------------------------------
    def test_the_container_name_it_inspects_is_the_one_the_compose_file_names(
        self,
    ):
        """The script reads the compose project off the RUNNING api
        container, so the name it looks for has to be the name the compose
        file gives that container."""
        source = (REPO_ROOT / PUBLISH_SCRIPT).read_text(encoding="utf-8")
        match = re.search(r'API_CONTAINER="([^"]+)"', source)
        assert match, "the publish script does not name the api container"
        assert f"container_name: {match.group(1)}" in _compose_service_block(
            "api"
        ), (
            f"the publish script looks for the container {match.group(1)!r}, "
            "which is not the name docker-compose.yml gives the api service"
        )


# --------------------------------------------------------------------------
# The hook the pipeline runs
# --------------------------------------------------------------------------
class TestThePipelineHook:
    def test_agents_md_documents_the_hook(self):
        """The hook lives in the dashboard, which is not in the repository.
        So the repository has to carry the command it must contain."""
        agents = AGENTS_MD.read_text(encoding="utf-8")
        assert PUBLISH_SCRIPT in agents, (
            "AGENTS.md must document the post-deploy hook that publishes the "
            "commit, so the pipeline setting can be checked against the "
            "repository instead of against memory"
        )

    def test_the_hook_cannot_fail_the_deploy(self):
        """Availability outranks metadata: a stamp that cannot be written
        must not take the site down with it."""
        commands = _hook_commands()
        assert commands, "AGENTS.md does not show the hook command"
        for line in commands:
            assert line.endswith("exit 0"), (
                f"the hook command must end in `; exit 0`, or a failed stamp "
                f"would fail the deploy: {line!r}"
            )

    def test_the_hook_never_writes_the_environment_file(self):
        for line in _hook_commands():
            assert "record_deployed_commit" not in line, (
                "the hook must not call the script that writes .env: "
                f"{line!r}"
            )

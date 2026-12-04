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
`ops/scripts/record_deployed_commit.sh`, and THREE deploy paths call it:

  * the MANUAL path (AGENTS.md, the web terminal): it calls the script with
    `--print` and EXPORTS the validated commit, and `docker-compose.yml`
    hands that export to the api service through its `environment:` list;
  * `update.sh` (the one-click installer's updater): the same script, with
    `--print`, and the same export;
  * `ops/scripts/publish_deployed_commit.sh`, which the Elestio CI/CD DEPLOY
    path runs as its post-deploy hook: the same script, with `--print`, and
    the same export (`ops/scripts/publish_deployed_commit.sh:129`).

BEFORE THE FIX, the Elestio CI/CD build path called NEITHER the stamp script
nor `update.sh`. MEASURED on the host: the UpdateBuild log never mentions
the stamp script, and the deployed `.env` (4,148 bytes / 141 lines) carries
NO `DEPLOYED_COMMIT` line -- while the SAME host's stamp script works
perfectly when it is called by hand (its log line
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
     `DEPLOYED_COMMIT=${PUBLISH_COMMIT:-}` entry. The variable it reads is
     DELIBERATELY named `PUBLISH_COMMIT`: it is the shell-only hand-off, and
     nothing ever writes that name into `.env`. MEASURED with `docker
     compose config` against the real compose file, four cases:
       .env holds DEPLOYED_COMMIT=old, the entry reads ${DEPLOYED_COMMIT:-}
         -> the api gets "old": a commit it is NOT running;
       .env holds DEPLOYED_COMMIT=old, the entry reads ${PUBLISH_COMMIT:-}
         -> the api gets "": the stale file is ignored;
       .env holds DEPLOYED_COMMIT=old through `env_file:`, the entry is an
         explicit empty value -> the api gets "": `environment:` beats
         `env_file:`;
       the shell holds PUBLISH_COMMIT=new -> the api gets "new".
     With no export at all the value is EMPTY -- which the api publishes as
     no commit at all, which is the truth rather than a lie;
  2. `ops/scripts/publish_deployed_commit.sh` asks the ONE stamp script for
     the validated commit (`--print`: all the same refusals, no write), hands
     it to compose through the environment, re-creates ONLY the api and the
     ops sidecar, and READS THE VALUE BACK OUT of the running container;
  3. the Elestio pipeline runs that script as its post-deploy hook. The hook
     does not mask its failure: OWNER'S DECISION, 2026-12-04 ("Yes, red
     badge") -- a deploy that finishes without publishing the commit must
     not report success -- so the hook command has no `; exit 0`, and a
     refused stamp (or a running api that does not carry the commit) makes
     the post-deploy command exit non-zero, which the pipeline reports as
     FAILED. The site does not go down for it: the deploy has ALREADY
     COMPLETED by the time the post-deploy command runs, and the containers
     are up and serving the new build. The residual cost, stated plainly: a
     transient failure on the host (GitHub unreachable during the hook, for
     example) turns the pipeline red on a healthy site -- a true report of a
     failed step, not a false alarm about the site.

WHAT WOULD BE A LIE, AND IS NOT DONE HERE
-----------------------------------------
A stamp that outlives the deploy that wrote it would be a FALSE claim: the
offer would name an archive that is not the tree the service is running. So
the value is NEVER stored in a file that survives the deploy: it is exported
into the container's environment, and it is only ever published when the hook
actually ran. If the hook is missing, the api publishes NO commit -- exactly
as it does today -- instead of a stale one.

AND THE DEPENDENCY THAT TRUTH HAS, stated here so it is not lost:
Compose resolves an interpolated `${VAR}` from the shell environment FIRST
and from the project `.env` file SECOND (MEASURED with `docker compose
config`), and `environment:` beats `env_file:` for the same key. A stamp
LEFT IN `.env` would therefore be picked up by a later deploy that never set
the variable, and the api would publish a commit it is not running.

That dependency is now GONE BY CONSTRUCTION rather than by circumstance,
which is what the review panel asked for on 2026-12-04:
  * the variable the compose file interpolates is `PUBLISH_COMMIT`, a name
    NO deploy path writes into `.env`, so the stale-file answer cannot even
    be produced (MEASURED above);
  * and no deploy path leaves a stamp in `.env` any more: the manual path
    (AGENTS.md) EXPORTS the validated commit, the hook never touches the
    file, and `update.sh` asks the stamp script for `--print` and exports
    that too.
`tests/test_update_sh_never_writes_the_stamp.py` pins the same thing from
the other side, and the test below pins that the manual path asks for
`--print`.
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


def _drive_publish(
    setup: str = "",
    readback=None,
    project: str = "",
    fail_first: int = 0,
    tip_ahead: bool = False,
):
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
        #
        # FAKE_PROJECT   what `docker inspect` reports as the compose
        #                project of the running containers (empty = none).
        # FAKE_FAIL_FIRST  how many read-backs answer with the WRONG value
        #                before the right one arrives (a container that is
        #                still starting).
        'cat > "$BIN/docker" <<\'FAKE\'\n'
        "#!/bin/sh\n"
        'printf "docker %s\\n" "$*" >> "$DOCKER_LOG"\n'
        'if [ "$1" = "inspect" ]; then\n'
        '  printf "%s\\n" "${FAKE_PROJECT:-}"\n'
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "compose" ]; then\n'
        '  case " $* " in\n'
        '    *" exec "*)\n'
        '      if [ -n "${FAKE_READBACK:-}" ]; then\n'
        '        printf "%s\\n" "$FAKE_READBACK"\n'
        '        exit 0\n'
        "      fi\n"
        '      n=$(cat "$DOCKER_COUNT" 2>/dev/null || echo 0)\n'
        '      n=$((n + 1))\n'
        '      printf "%s" "$n" > "$DOCKER_COUNT"\n'
        '      if [ -n "${FAKE_FAIL_FIRST:-}" ] && [ "$n" -le "$FAKE_FAIL_FIRST" ]; then\n'
        '        printf "%s\\n" "0000000000000000000000000000000000000000"\n'
        "      else\n"
        # The container carries DEPLOYED_COMMIT, but the shell that created it
        # carried PUBLISH_COMMIT: docker-compose.yml maps the one onto the
        # other (`DEPLOYED_COMMIT=${PUBLISH_COMMIT:-}`), and `environment:`
        # beats `env_file:` -- MEASURED 2026-12-04 with `docker compose
        # config`. So the fake answers with the shell's value, under the key
        # the container really has.
        '        printf "%s\\n" "${PUBLISH_COMMIT:-}"\n'
        "      fi\n"
        "      exit 0\n"
        "      ;;\n"
        "  esac\n"
        "fi\n"
        "exit 0\n"
        "FAKE\n"
        'chmod +x "$BIN/docker"\n'
        'export PATH="$BIN:$PATH"\n'
        'export DOCKER_LOG="$WORK/docker.log"\n'
        'export DOCKER_COUNT="$WORK/docker.count"\n'
        "SHA=$(git rev-parse HEAD)\n"
    )
    if readback is not None:
        body += f'export FAKE_READBACK="{readback}"\n'
    if project:
        body += f'export FAKE_PROJECT="{project}"\n'
    if fail_first:
        body += f'export FAKE_FAIL_FIRST="{fail_first}"\n'
    if tip_ahead:
        # The remote's main branch moves AHEAD of the checkout: the commit
        # under test is an ANCESTOR of the tip of main, so the stamp script
        # accepts it -- but a script that published "the tip of main" instead
        # would publish a DIFFERENT commit. The test can then tell the two
        # apart.
        body += (
            "printf 'print(2)\\n' > app.py\n"
            "git commit -qam second >/dev/null 2>&1\n"
            "git push -q origin HEAD:refs/heads/main >/dev/null 2>&1\n"
            "git fetch -q origin >/dev/null 2>&1\n"
            "git reset -q --hard HEAD~1 >/dev/null 2>&1\n"
            "TIP=$(git rev-parse origin/main)\n"
            # The sha under test is the one the checkout is AT now.
            "SHA=$(git rev-parse HEAD)\n"
        )
    body += setup
    body += (
        "( bash ops/scripts/publish_deployed_commit.sh )\n"
        "rc=$?\n"
        "printf 'RC=%s\\n' \"$rc\"\n"
        "printf 'SHA=%s\\n' \"$SHA\"\n"
        "printf 'TIP=%s\\n' \"${TIP:-none}\"\n"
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
        if key in ("RC", "SHA", "TIP", "ENV", "DOCKERLOG"):
            fields[key] = value
    log_b64 = fields.get("DOCKERLOG", "")
    return {
        "rc": int(fields.get("RC", "255")),
        "stdout": out,
        "stderr": err,
        "sha": fields.get("SHA", ""),
        "tip": fields.get("TIP", ""),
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
        """The api still reads `.env` -- for everything ELSE.

        The api service needs that file for all the OTHER configuration it
        carries (the database password, the API keys, the domain), so it must
        keep `env_file: .env`. What changed is only the STAMP: it no longer
        travels through that file, because a value in `.env` can be answered
        by a LATER deploy that never set it, and the api would then publish a
        commit it is NOT running."""
        block = _compose_service_block("api")
        assert "env_file: .env" in block, (
            "the api service must keep reading .env, or it loses every other "
            "setting it carries"
        )

    def test_the_stamp_comes_from_a_variable_nothing_writes_into_the_env_file(self):
        """The published commit must come from the SHELL and from nowhere else.

        MEASURED 2026-12-04 with `docker compose config`: Compose resolves an
        interpolated `${VAR}` from the shell environment FIRST and from the
        project `.env` file SECOND, and `environment:` beats `env_file:` for
        the same key. So a stamp LEFT IN `.env` by another deploy path is
        picked up by the next deploy that does not set the variable -- and the
        api publishes a commit it is NOT running, which is the one promise the
        AGPL-3.0 section 13 offer must not break.

        The entry therefore interpolates PUBLISH_COMMIT, a name NO deploy path
        writes into `.env`: with `DEPLOYED_COMMIT=old` sitting in `.env` the
        api's resolved environment is `DEPLOYED_COMMIT: ""`, not "old".
        """
        for service in STAMPED_SERVICES:
            stamped = [
                e for e in _environment_entries(service) if "DEPLOYED_COMMIT" in e
            ]
            assert stamped, f"the {service} service has no DEPLOYED_COMMIT entry"
            assert "${PUBLISH_COMMIT:-}" in stamped[0], (
                f"the {service} service's DEPLOYED_COMMIT entry must "
                f"interpolate PUBLISH_COMMIT, a name nothing writes into .env: "
                f"{stamped[0]!r}. Interpolating DEPLOYED_COMMIT itself lets a "
                "stale stamp in .env answer the question -- MEASURED "
                "2026-12-04: the api would get the STALE commit."
            )

    def test_no_deploy_path_asks_the_stamp_script_to_write_the_env_file(self):
        """No deploy path may leave a stamp in `.env`.

        The stamp script can still RECORD -- it is the one implementation of
        the stamp -- but no deploy path may use that mode any more: a stamp in
        `.env` survives the deploy that wrote it, and Compose answers an unset
        variable from that file, so a later deploy that does not set the
        variable would publish the OLD commit. Every deploy path asks the
        stamp script for `--print` (which writes nothing) and exports the
        value instead."""
        stamp_script = "ops/scripts/record_deployed_commit.sh"
        for path in (REPO_ROOT / "update.sh", REPO_ROOT / "AGENTS.md"):
            text = path.read_text(encoding="utf-8")
            calls = [
                line for line in text.splitlines()
                if stamp_script in line
                and not line.strip().startswith("#")
                # Only an INVOCATION counts: prose that merely names the
                # script (this very docstring does) is not a call.
                and ("bash " in line or "$(" in line or " sh " in line)
            ]
            assert calls, f"{path.name} never calls the stamp script"
            for line in calls:
                assert "--print" in line, (
                    f"{path.name} calls the stamp script in RECORD mode: "
                    f"{line.strip()!r}. That writes DEPLOYED_COMMIT into .env, "
                    "and a stamp in .env outlives the deploy that wrote it."
                )

    def test_the_value_is_optional(self):
        """With nothing set, the value is EMPTY -- and an empty value is
        published as NO commit, which is the truth rather than a lie.

        `${VAR?err}` is NOT good enough here: it makes Compose FAIL when the
        variable is unset, and "unset" is the normal case (a deploy whose
        hook did not run). So only the `:-` form is accepted."""
        for service in STAMPED_SERVICES:
            stamped = [
                e for e in _environment_entries(service) if "DEPLOYED_COMMIT" in e
            ]
            assert len(stamped) == 1, (
                f"the {service} service must carry exactly one "
                f"DEPLOYED_COMMIT entry; it carries {stamped}"
            )
            assert ":-" in stamped[0], (
                f"the {service} service's DEPLOYED_COMMIT entry must use the "
                f"`{{VAR:-}}` form: {stamped[0]!r}. `${{VAR?err}}` would make "
                "Compose fail when the variable is unset, and unset is the "
                "normal case."
            )
            assert "?" not in stamped[0].split(":-", 1)[1], (
                f"the {service} service's DEPLOYED_COMMIT entry uses the "
                f"required-variable form: {stamped[0]!r}"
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
        metadata value; recreating nothing would publish nothing.

        MEASURED by the reviewer panel on 2026-12-03: the first version of
        this test asserted that `api` and `ops` were PRESENT in the command
        and never that anything else was ABSENT -- so adding `postgres` to
        the command left the suite green, and that would take the production
        database down on every deploy. The services are now compared as a
        SET."""
        result = _drive_publish()
        assert result["rc"] == 0, (result["stdout"], result["stderr"])
        up = [
            line
            for line in result["docker_log"].splitlines()
            if "compose" in line and re.search(r"\bup\b", line)
        ]
        assert len(up) == 1, f"expected exactly one compose up, got {up}"
        call = up[0]
        assert "--force-recreate" in call, call
        assert "--no-deps" in call, call
        services = call.split("--force-recreate", 1)[1].split()
        assert sorted(services) == sorted(STAMPED_SERVICES), (
            f"the publish script must re-create EXACTLY {STAMPED_SERVICES} and "
            f"nothing else; it re-creates {services}"
        )

    def test_it_uses_the_compose_project_of_the_running_containers(self):
        """MEASURED by the reviewer panel: the compose-project detection was
        untested, and it is the code that decides whether the script touches
        the running containers at all -- with the wrong project name, `up`
        fails with "name already in use" and the stamp is never published."""
        result = _drive_publish(project="depthsight-prod")
        assert result["rc"] == 0, (result["stdout"], result["stderr"])
        up = [
            line
            for line in result["docker_log"].splitlines()
            if "compose" in line and re.search(r"\bup\b", line)
        ]
        assert len(up) == 1, up
        assert "-p depthsight-prod" in up[0], (
            "the publish script must use the compose project the running "
            f"containers carry; it ran {up[0]!r}"
        )

    def test_it_publishes_the_commit_it_validated_and_not_the_tip_of_main(self):
        """The offer names the tree of the RUNNING BUILD. The remote's main
        branch may be ahead of the checkout, and then "the tip of main" is a
        DIFFERENT commit from the one that was built."""
        result = _drive_publish(tip_ahead=True)
        assert result["rc"] == 0, (result["stdout"], result["stderr"])
        assert result["tip"] and result["tip"] != result["sha"], (
            "the fixture must have a remote main that is ahead of the "
            f"checkout: tip={result['tip']!r} sha={result['sha']!r}"
        )
        assert (
            f"DEPLOYED_COMMIT_PUBLISHED={result['sha']}" in result["stdout"]
        ), (
            "the publish script must publish the commit it validated, not the "
            f"tip of main: {result['stdout']}"
        )
        assert (
            f"DEPLOYED_COMMIT_PUBLISHED={result['tip']}" not in result["stdout"]
        ), (
            "the publish script published the TIP of main instead of the "
            "commit it validated"
        )

    def test_it_retries_until_the_running_container_carries_the_commit(self):
        """A container that is still starting answers nothing. The read-back
        is retried a BOUNDED number of times, and the publish must succeed
        once the container answers."""
        result = _drive_publish(fail_first=2)
        assert result["rc"] == 0, (result["stdout"], result["stderr"])
        reads = [
            line
            for line in result["docker_log"].splitlines()
            if "printenv DEPLOYED_COMMIT" in line
        ]
        assert len(reads) >= 3, (
            "the read-back must be retried while the container answers the "
            f"wrong thing; it read {len(reads)} time(s)"
        )
        assert (
            f"DEPLOYED_COMMIT_PUBLISHED={result['sha']}" in result["stdout"]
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


class TestTheManualPathLeavesNoStampInTheEnvironmentFile:
    """THE STALE-STAMP CLOSURE.

    MEASURED 2026-12-03 by the reviewer panel: Compose resolves an
    interpolated `${VAR}` from the shell environment FIRST and from the
    project `.env` file SECOND, and the MANUAL deploy path used to WRITE the
    stamp into that `.env`. So a stamp left there would be picked up by a
    later deploy that never sets the variable -- the CI deploy whose hook
    did not run -- and the api would publish a commit it is NOT running.

    The manual path therefore asks the one stamp script for the commit and
    EXPORTS it (`--print`, which writes nothing), and the value travels to
    the container through the compose environment like the automatic path's
    value does. This test is the guard on that closure.

    MEASURED 2026-12-04 by the reviewer panel again: the closure was only
    HALF closed -- `update.sh` still wrote the stamp into `.env`, so the
    invariant could be broken by a host that ran it. The closure is now
    complete on BOTH sides:
      * no deploy path writes the stamp into `.env` any more (this class and
        `test_no_deploy_path_asks_the_stamp_script_to_write_the_env_file`);
      * and the compose entry interpolates a variable that no file can hold,
        so even a stamp left in `.env` cannot answer it
        (`test_the_stamp_comes_from_a_variable_nothing_writes_into_the_env_file`).
    """

    def _manual_block(self) -> str:
        agents = AGENTS_MD.read_text(encoding="utf-8")
        start = agents.index("## Deploying to Elestio")
        fence = agents.index("```bash", start)
        end = agents.index("```", fence + len("```bash"))
        return agents[fence:end]

    def test_the_manual_path_asks_for_the_commit_without_writing_it(self):
        block = self._manual_block()
        invocations = [
            line
            for line in block.splitlines()
            if STAMP_SCRIPT in line and not line.strip().startswith("#")
        ]
        assert invocations, "the manual deploy path does not call the stamp script"
        for line in invocations:
            assert "--print" in line, (
                "the manual deploy path must ask for the commit with --print "
                f"(which writes nothing); it runs {line.strip()!r}. A stamp "
                "left in .env would be published by a later deploy that never "
                "set the variable -- a commit the service is not running."
            )

    def test_the_manual_path_exports_the_commit_into_the_shell(self):
        """The manual path must HAND the validated commit to the environment.

        MEASURED 2026-12-04 by the panel: the assignment and the export have
        to be SEPARATE lines. `export X=$(cmd)` returns 0 whatever `cmd`
        returned, so under `set -e` a REFUSED stamp would not stop the
        sequence -- the panel measured the one-line form carrying on and
        reporting "UPDATE COMPLETE!" with an empty commit. So the block must
        ASSIGN the stamp from the one implementation and EXPORT that name,
        and the exported name has to be the one docker-compose.yml
        interpolates.
        """
        block = self._manual_block()
        assigns = [
            line
            for line in block.splitlines()
            if STAMP_SCRIPT in line and not line.strip().startswith("#")
        ]
        assert assigns, "the manual deploy path does not call the stamp script"
        exports = [
            line
            for line in block.splitlines()
            if "export" in line and "PUBLISH_COMMIT" in line
        ]
        assert exports, (
            "the manual deploy path must EXPORT PUBLISH_COMMIT, the variable "
            "docker-compose.yml interpolates for the api. Exporting a "
            "different name hands the container nothing, and the api would "
            "publish no commit at all."
        )
        for line in assigns:
            assert "--print" in line, (
                f"the manual deploy path must ask for --print: {line.strip()!r}"
            )

    def test_every_deploy_path_exports_the_variable_the_compose_file_reads(self):
        """The export and the compose entry have to name the SAME variable.

        The compose entry reads `${PUBLISH_COMMIT:-}` and the container's key
        is `DEPLOYED_COMMIT`; the shell has to carry the value under the
        name the entry interpolates, or the api publishes no commit. This is
        the seam between three files -- AGENTS.md, `update.sh` and
        `ops/scripts/publish_deployed_commit.sh` -- and it is checked here so
        a rename on one side cannot silently break the other."""
        entry = [
            e for e in _environment_entries("api") if "DEPLOYED_COMMIT" in e
        ]
        assert entry, "the api service has no DEPLOYED_COMMIT entry"
        variable = entry[0].split("${", 1)[1].split(":-", 1)[0]
        for path in (
            REPO_ROOT / "update.sh",
            REPO_ROOT / "ops" / "scripts" / "publish_deployed_commit.sh",
            AGENTS_MD,
        ):
            text = path.read_text(encoding="utf-8")
            exports = [
                line for line in text.splitlines()
                if "export" in line and variable in line
            ]
            assert exports, (
                f"{path.name} never exports {variable}, which is the variable "
                f"docker-compose.yml interpolates for the api. The api would "
                "publish no commit."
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

    def test_the_hook_does_not_mask_its_failure(self):
        """The pipeline must report FAILED when the running build names no
        commit (owner's decision, 2026-12-04).

        The publish script already exits 1 on a refused stamp and on a
        read-back mismatch, and its own message says the site is untouched
        and the containers are running. The hook command must let that exit
        status reach the pipeline: a `; exit 0` at the end of it would
        swallow it, and the build would report SUCCESS for a deploy that did
        not publish the commit.

        The site is not taken down by it: the deploy has ALREADY COMPLETED
        by the time the post-deploy command runs -- the containers are up
        and serving the new build.
        """
        commands = _hook_commands()
        assert commands, "AGENTS.md does not show the hook command"
        for line in commands:
            assert not line.rstrip().endswith("exit 0"), (
                "the hook command must NOT end in `; exit 0`: a refused stamp, "
                "or a running api that does not carry the commit, has to make "
                "the post-deploy command exit non-zero so the pipeline reports "
                "FAILED (owner's decision, 2026-12-04). The site is not taken "
                "down by it -- the deploy has already completed by the time "
                f"the post-deploy command runs: {line!r}"
            )

    def test_the_hook_never_writes_the_environment_file(self):
        for line in _hook_commands():
            assert "record_deployed_commit" not in line, (
                "the hook must not call the script that writes .env: "
                f"{line!r}"
            )

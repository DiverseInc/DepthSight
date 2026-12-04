#!/bin/bash
#
# Hand the commit this deployment was built from to the RUNNING api
# container, so that GET /api/v1/status publishes it as the `commit` field.
#
# WHY THIS EXISTS (MEASURED 2026-12-03 on the live host)
# ------------------------------------------------------
# The AGPL-3.0 section 13 offer at /source names the commit of the running
# build, and the api publishes that commit as the `commit` field of the
# unauthenticated GET /api/v1/status. On production that field was `null`,
# and the ops smoke log said, on every single run:
#
#     [ok] SKIP the source archive check: no DEPLOYED_COMMIT is stamped
#
# (that was the PRE-FIX wording of the log. The smoke test now says
# "[warn] SKIP the source archive check: the running build names no
# commit", because a build that names no commit is not a healthy
# result - it is a missing fact, and it says so.)
#
# So the offer had no commit to name: it fell back to "the tip of main, and
# email the owner for the exact one". The promise that the archive is the
# exact tree of the running build was not machine-checkable, because the
# running build never said which commit it was.
#
# There is ONE implementation of the stamp --
# ops/scripts/record_deployed_commit.sh -- and EVERY deploy path asks it for
# the commit instead of taking the commit itself. BEFORE THE FIX, the
# Elestio CI/CD build path called NEITHER it nor update.sh -- this script is
# what it calls now. MEASURED: the UpdateBuild log never
# mentions the stamp, and the deployed .env (4,148 bytes / 141 lines) carries
# no DEPLOYED_COMMIT line -- while the SAME host's stamp script works
# perfectly when it is called by hand (its log line was
# DEPLOYED_COMMIT=59fee674a31196235730ab44c97deb5beb754de8).
#
# WHY IT NEVER WRITES .env (MEASURED, not guessed)
# -------------------------------------------------
# Elestio OWNS .env on that host. When a lifecycle hook changes the file,
# Elestio takes its "Creating .env file" path and dies on its own `chmod -i`
# (GNU chmod: "unexpected argument '-i' found"), and the build fails in 6-7
# seconds. Three UpdateBuilds were lost to exactly that.
#
# So the commit is never written anywhere. It is exported into the environment
# of the `docker compose` call, and docker-compose.yml hands it to the api
# service through its `environment:` list (`environment:` wins over
# `env_file:`). The container then carries it in its own environment, which
# is where the api reads it from.
#
# WHY THE VALUE CANNOT GO STALE
# ------------------------------
# The value is not stored: it is computed from the checkout at the moment
# this script runs, handed to the container, and then READ BACK OUT of the
# running container. If this script never runs, the api publishes NO commit
# -- the truth -- instead of a stale one that would name an archive the
# service is not running.
#
# THAT CLAIM HAS ONE DEPENDENCY, and it is stated here so nobody has to
# guess: Compose resolves an interpolated ${VAR} from the shell environment
# FIRST and from the project `.env` file SECOND (MEASURED 2026-12-03 with
# `docker compose config`: with the value only in `.env` the container gets
# the `.env` value). So a stamp LEFT IN `.env` would be picked up by a later
# deploy that does not set the variable -- and the api would publish a
# commit it is NOT running.
#
# THAT DEPENDENCY IS NOW GONE, and it is gone BY CONSTRUCTION rather than by
# circumstance. The variable docker-compose.yml interpolates is
# PUBLISH_COMMIT, a name nothing ever writes into `.env`, and `environment:`
# beats `env_file:` for the same key. MEASURED 2026-12-04 with `docker
# compose config`, four cases:
#   .env holds DEPLOYED_COMMIT=old, the entry reads ${DEPLOYED_COMMIT:-}
#     -> the api gets "old": a commit it is NOT running;
#   .env holds DEPLOYED_COMMIT=old, the entry reads ${PUBLISH_COMMIT:-}
#     -> the api gets "": the stale file is ignored;
#   .env holds DEPLOYED_COMMIT=old through `env_file:`, the entry is an
#     explicit empty value -> the api gets "": `environment:` beats
#     `env_file:`;
#   the shell holds PUBLISH_COMMIT=new -> the api gets "new".
#
# So the api's published commit comes from the SHELL and from nowhere else:
#   * THIS script exports PUBLISH_COMMIT before `docker compose up`;
#   * the MANUAL deploy path (AGENTS.md) exports it too, on TWO SEPARATE
#     LINES -- an assignment, and then an export of that name:
#       PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)
#       export PUBLISH_COMMIT
#     The one-line form (`export PUBLISH_COMMIT=$(bash
#     ops/scripts/record_deployed_commit.sh --print)`) is BROKEN: `export
#     X=$(cmd)` returns 0 whatever `cmd` returned, so under `set -e` a
#     REFUSED stamp would NOT stop the sequence -- the deploy would carry on
#     with an empty commit and report success. MEASURED 2026-12-04 by the
#     review panel: the one-line form exited 0 and printed "UPDATE
#     COMPLETE!", while the two-line form exited 1 and aborted the deploy.
#   * `update.sh` (the one-click installer's updater, a DIFFERENT
#     deployment) exports it as well, right after its own stamp step.
#
# And no deploy path writes the stamp into `.env` any more:
#   * the MANUAL deploy path (AGENTS.md) EXPORTS the validated commit
#     instead of writing it into `.env`;
#   * this script never writes `.env` either -- MEASURED: Elestio OWNS that
#     file, and a lifecycle hook that changes it kills the build in 6-7
#     seconds (its own `chmod -i`);
#   * `update.sh` asks the stamp script for the commit (`--print`, which
#     writes nothing) and exports it, so the file it used to write is
#     never written on any host.
#
# The name the api reads is still DEPLOYED_COMMIT -- that is the key in the
# CONTAINER's environment, and it is what GET /api/v1/status publishes. What
# the api can SEE, though, is only ever the shell's value: `environment:`
# beats `env_file:`, so a stamp sitting in `.env` cannot be the commit the
# api publishes.
#
# WHAT IT TOUCHES
# ---------------
# It re-creates ONLY the api service and the ops sidecar, and nothing else:
# the api publishes the commit, and the ops sidecar is what checks that the
# archive the offer names really exists. Nothing is built, nothing is
# pulled, and .env is not touched.
#
# Usage: bash ops/scripts/publish_deployed_commit.sh
#
# Run it as `bash ...`, never as `./...`: every tracked script in this
# repository is mode 100644 (there is not one 100755 file in it), so a bare
# `./...` fails with "Permission denied" on the deploy host.

set -euo pipefail

# --- where the project is ----------------------------------------------------
# From this script's own path, so it works from any working directory: the
# deploy hook may run it from anywhere.
SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
PROJECT_ROOT=$(cd "$SCRIPT_DIR/../.." && pwd)
cd "$PROJECT_ROOT"

# --- the commit, from the ONE implementation --------------------------------
# `--print` runs every refusal the recording path runs and writes nothing.
COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)

if [ -z "$COMMIT" ]; then
    echo "publish_deployed_commit: the stamp script printed no commit." >&2
    echo "NOTHING HAS BEEN CHANGED." >&2
    exit 1
fi

# --- hand it to the containers ----------------------------------------------
# PUBLISH_COMMIT, not DEPLOYED_COMMIT: the name is DELIBERATE. It is the
# variable docker-compose.yml interpolates, and nothing ever writes it into
# `.env` -- so Compose can never answer it from a stale file. MEASURED
# 2026-12-04 with `docker compose config`: with a stale stamp in `.env` and
# the entry reading ${DEPLOYED_COMMIT:-} the api gets the STALE commit; with
# the entry reading ${PUBLISH_COMMIT:-} the api gets "" and the stale file
# is ignored.
export PUBLISH_COMMIT="$COMMIT"

# --- which compose project owns the running containers ----------------------
# Compose derives the project name from the directory by default, but the
# deploy on this host may have used another one, and a `docker compose up`
# with the wrong project name cannot touch the running containers at all: the
# container names are fixed, so it fails with "name already in use" and the
# stamp is never published. So the project is read from the label the running
# api container carries.
API_CONTAINER="depthsight_api"
COMPOSE_PROJECT=""
if command -v docker >/dev/null 2>&1; then
    COMPOSE_PROJECT=$(docker inspect --format '{{ index .Config.Labels "com.docker.compose.project" }}' "$API_CONTAINER" 2>/dev/null || true)
    case "$COMPOSE_PROJECT" in
        ""|"<no value>"|"<nil>")
            COMPOSE_PROJECT=""
            ;;
    esac
fi

if [ -n "$COMPOSE_PROJECT" ]; then
    COMPOSE=(docker compose -p "$COMPOSE_PROJECT")
else
    COMPOSE=(docker compose)
fi

# --- re-create ONLY the services that carry the stamp ------------------------
# Nothing is built: the image the deploy built is already there, and this is
# a re-CREATE of two containers so that they pick up the value. `--no-deps`
# keeps the rest of the stack exactly as it is.
"${COMPOSE[@]}" up -d --no-deps --force-recreate api ops

# --- read the value back out of the RUNNING container -----------------------
# The value that matters is the one the running service carries, not the one
# this script meant to hand it. A container that is still starting answers
# nothing, so the read is retried a BOUNDED number of times -- never forever.
ATTEMPT=1
PUBLISHED=""
while [ "$ATTEMPT" -le 5 ]; do
    PUBLISHED=$("${COMPOSE[@]}" exec -T api printenv DEPLOYED_COMMIT 2>/dev/null || true)
    if [ "$PUBLISHED" = "$COMMIT" ]; then
        break
    fi
    ATTEMPT=$((ATTEMPT + 1))
    if [ "$ATTEMPT" -le 5 ]; then
        sleep 3
    fi
done

if [ "$PUBLISHED" != "$COMMIT" ]; then
    echo "publish_deployed_commit: the running api does not carry the commit." >&2
    echo >&2
    echo "The api publishes this value as the 'commit' field of" >&2
    echo "GET /api/v1/status, and the source offer points a reader at the" >&2
    echo "archive of exactly that commit. Publishing a value the running" >&2
    echo "service does not carry would make that promise false." >&2
    echo >&2
    echo "  expected: $COMMIT" >&2
    echo "  actual:   ${PUBLISHED:-<the container answered nothing>}" >&2
    echo >&2
    echo "The commit itself was validated; what failed is the HAND-OVER." >&2
    echo "The site is untouched: the containers are running." >&2
    exit 1
fi

echo "DEPLOYED_COMMIT_PUBLISHED=$COMMIT"

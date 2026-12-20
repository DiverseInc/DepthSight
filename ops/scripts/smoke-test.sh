#!/bin/bash
# ============================================================
# Smoke test wrapper for the cron container.
#
# Talks to postgres + the api over the docker network, not via
# docker socket, so we don't need to mount /var/run/docker.sock.
#
# On failure, writes /opt/ops/state/alert that you can ship to
# Slack/email/PagerDuty via a separate channel, or just curl
# the file from outside.
# ============================================================
set -u

STATE_DIR="${STATE_DIR:-/opt/ops/state}"
ALERT_FILE="$STATE_DIR/alert"
LOG_FILE="$STATE_DIR/smoke.log"

mkdir -p "$STATE_DIR"

DOMAIN="${PUBLIC_BASE_URL:-https://depthsight.diverseinc.net}"
# The live environment file. The ops container mounts it read-only at this
# path, and the smoke test SANITY-CHECKS it -- that is how the Elestio .env
# corruption regression is caught automatically. It is overridable so the
# smoke test can be exercised against a fixture.
#
# It is NOT where the deployed commit comes from: the api publishes that
# commit out of its OWN environment, and the compose `environment:` entry is
# what puts it there. A stamp read out of this file would be a DIFFERENT
# source than the one the api publishes, so the two could disagree.
ENV_FILE="${DEPLOY_ENV_FILE:-/opt/depthsight/.env}"
PG_HOST="${POSTGRES_HOST:-postgres}"
PG_DB="${POSTGRES_DB:-depthsight_db}"
PG_USER="${POSTGRES_USER:-depthsight_user}"
API_URL="$DOMAIN/api/v1"

FAIL=0

# The source offer is a PUBLIC document, so it has to be served over a
# certificate that verifies -- the liveness checks below use `curl -k` on
# purpose, but this one must not.
#
# curl's exit codes are DISTINCT: 60 is "the certificate does not verify",
# 7 is "connection refused", 28 is "timeout". ONLY 60 is a certificate
# failure. So the status is CAPTURED, and it DECIDES the message: reporting
# every failure as a certificate failure sends the operator to fix a
# certificate that is perfectly fine.
#
# The status is captured in the ELSE branch of a plain `if curl`: inside
# `if ! cmd` the `$?` is the status of the NEGATION (0), not of the command,
# so the negation form cannot report WHICH failure it was.
#
# The request is retried a BOUNDED three times, with a pause between the
# attempts, exactly like the sibling checks in update.sh: this smoke test
# runs every five minutes from ops/loop.sh, and caddy may still be coming
# up when it fires.
#
# It is a FUNCTION so that the REAL logic is what the tests exercise
# (AGENTS.md: "Verify against the real function, not a reimplementation").
# It sets the smoke test's own FAIL counter instead of exiting, so the
# remaining checks still run and the alert file is still written.
check_offer_certificate() {
    local attempt status
    status=0
    for attempt in 1 2 3; do
        if curl -s -o /dev/null --max-time 10 "$DOMAIN/source" 2>/dev/null; then
            return 0
        else
            status=$?
        fi
        if [ "$attempt" -lt 3 ]; then
            sleep 5
        fi
    done

    if [ "$status" -eq 60 ]; then
        echo "  [FAIL] GET $DOMAIN/source -> the TLS certificate did not verify"
    else
        echo "  [FAIL] GET $DOMAIN/source -> the site did not answer (curl exit status $status, which is not a certificate failure)"
    fi
    FAIL=1
    return 1
}

# ---------------------------------------------------------------------------
# The api's own liveness route.
#
# MEASURED DEFECT (2026-12-03): this check used to curl the SITE ROOT and
# called the result "API health". During the 10 h 11 min outage of
# 2026-12-02 -> 2026-12-03 the root answered 200 for the WHOLE outage (it
# serves the React shell) while every /api/v1/* route answered 502, so the
# check that existed to notice a dead api reported a healthy service and the
# alert file was never written. It asks the api itself now.
#
# It reads the BODY as well as the status code, because a 200 alone cannot
# tell "the api answered" from "the single-page app answered": a path the
# proxy does not route falls through to the app's catch-all, which also
# answers 200 with the app shell.
#
# It retries a BOUNDED three times, exactly like the certificate check
# above: this script runs every five minutes, and a caddy that is briefly
# restarting must not raise a false alarm about a dead api.
# ---------------------------------------------------------------------------
API_STATUS_CODE=""
API_STATUS=""

# The api's OWN severity vocabulary (api/routes/diagnostics.py:164-171):
#
#   ok / idle   -> everything is fine (idle = nothing is subscribed)
#   degraded    -> a component is degraded: ONE market-data stream went
#                  stale, while the api itself is alive and serving 200s
#   error       -> a component is BROKEN: the database, the task queue or
#                  the market feed itself
#
# The check FAILS on "error" and on an api that does not answer at all, and
# REPORTS "degraded" in the log without failing the run. That split is
# deliberate: the alert file is the owner's one signal that the site is
# BROKEN, and a feed that went stale for a minute must not turn it into
# noise that fires every five minutes -- an alert that always fires is an
# alert nobody reads, and the next real outage would be missed. The
# degraded state is still reported on every run, and /api/v1/status
# publishes it.
#
# The status is read from the OVERALL status -- the first level of the
# "data" object -- and not any "status" anywhere in the body. A plain
# search for "status":"ok" is wrong: the live body carries a status per
# COMPONENT as well
#
#   {"data":{"status":"ok",...,"components":[
#      {"name":"database_connection","status":"ok",...},...]}}
#
# so a body whose overall status is "degraded" while a component still
# says "ok" would pass a plain search.
#
# The body is read with POSIX tools only, because the ops sidecar runs
# alpine:3.19 with busybox: busybox sed/grep do NOT support [[:space:]]
# (MEASURED on busybox 1.36.1: "sed: bad regex '...[[:space:]]...': Unknown
# character class name"), and a parse that only works under GNU tools would
# report a HEALTHY api as dead -- every five minutes, forever. So the
# whitespace is removed with tr instead, which makes a compact body and a
# pretty-printed one read exactly the same way.
#
# Prints the overall status the api reported, or nothing when the body
# carries no status at all.
api_body_status() {
    local flat
    flat=$(tr -d ' \t\r\n' < "$1")
    # Only the FIRST level of the "data" object is read: the bracket
    # expression stops at the first "{" or "}", and the components live
    # inside the next object, so a component's status can never be
    # mistaken for the overall one.
    printf '%s' "$flat" \
        | grep -o '"data":{[^{}]*' \
        | head -1 \
        | grep -o '"status":"[^"]*"' \
        | head -1 \
        | sed 's/"status":"//; s/"$//'
}

check_api_status() {
    local attempt body status
    attempt=1
    while [ "$attempt" -le 3 ]; do
        body=$(mktemp)
        API_STATUS_CODE=$(curl -sk -o "$body" -w "%{http_code}" --max-time 10 "$API_URL/status" 2>/dev/null) || API_STATUS_CODE="000"
        status=""
        if [ "$API_STATUS_CODE" = "200" ]; then
            status=$(api_body_status "$body")
        fi
        if [ -n "$status" ] && [ "$status" != "error" ]; then
            rm -f "$body"
            API_STATUS="$status"
            return 0
        fi
        rm -f "$body"
        if [ "$attempt" -lt 3 ]; then
            sleep 5
        fi
        attempt=$((attempt + 1))
    done

    echo "  [FAIL] GET $API_URL/status -> $API_STATUS_CODE (the api did not return 200 with a usable status)"
    FAIL=1
    return 1
}

{
    echo "=== smoke test @ $(date -u +%Y-%m-%dT%H:%M:%SZ) ==="

    # 1. Postgres reachable + roles sane
    if PGPASSWORD="$POSTGRES_PASSWORD" psql -h "$PG_HOST" -U "$PG_USER" -d "$PG_DB" \
            -c "SELECT 1 FROM users LIMIT 1;" >/dev/null 2>&1; then
        echo "  [ok] postgres reachable, users table queryable"
    else
        echo "  [FAIL] postgres unreachable or users table missing"
        FAIL=1
    fi

    # 2. The api's own health route. THIS is the check that has to notice a
    #    dead api: during the 2026-12-02 -> 2026-12-03 outage it answered
    #    502 while the site root answered 200 for the whole outage.
    if check_api_status; then
        if [ "$API_STATUS" = "degraded" ]; then
            echo "  [ok] GET $API_URL/status -> $API_STATUS_CODE (the api is up, but it reports status degraded: a component is degraded, the api itself is serving)"
        else
            echo "  [ok] GET $API_URL/status -> $API_STATUS_CODE (the api answered: status $API_STATUS)"
        fi
    else
        FAIL=1
    fi

    # 3. The site root -- a FRONTEND check, and labelled as one, so that
    #    nobody reads it as the api's health: it answers 200 whenever the
    #    React shell is served, dead api or not.
    HTTP_CODE=$(curl -sk -o /dev/null -w "%{http_code}" --max-time 10 "$DOMAIN" 2>/dev/null || echo "000")
    if [ "$HTTP_CODE" = "200" ] || [ "$HTTP_CODE" = "301" ] || [ "$HTTP_CODE" = "302" ]; then
        echo "  [ok] GET $DOMAIN -> $HTTP_CODE (frontend root served)"
    else
        echo "  [FAIL] GET $DOMAIN -> $HTTP_CODE (frontend root)"
        FAIL=1
    fi

    # 4. WebSocket upgrade response (404/426/400/101 = expected for plain curl,
    #    because ws servers reject plain HTTP with one of these. Only fail on
    #    connection errors (000) or 5xx server errors.)
    WS_CODE=$(curl -sk -o /dev/null -w "%{http_code}" --max-time 5 "$DOMAIN/ws" 2>/dev/null || echo "000")
    case "$WS_CODE" in
        404|426|400|101)
            echo "  [ok] GET $DOMAIN/ws -> $WS_CODE (ws endpoint reachable)"
            ;;
        5*)
            echo "  [FAIL] GET $DOMAIN/ws -> $WS_CODE (server error)"
            FAIL=1
            ;;
        000)
            echo "  [FAIL] GET $DOMAIN/ws -> connection failed"
            FAIL=1
            ;;
        *)
            echo "  [FAIL] GET $DOMAIN/ws -> $WS_CODE (unexpected)"
            FAIL=1
            ;;
    esac

    # 5. .env sanity (if mounted)
    if [ -f "$ENV_FILE" ]; then
        if grep -q '[{}]' "$ENV_FILE"; then
            echo "  [FAIL] .env contains { or } characters - elestio .env bug regressed!"
            FAIL=1
        else
            echo "  [ok] .env is clean (no { or })"
        fi
    fi

    # 6. The AGPL-3.0 section 13 source offer must be reachable AND served
    #    over a certificate that verifies.
    #
    #    A 200 on /source is NOT enough: when the Caddy route is missing the
    #    path falls through to the React SPA catch-all, which also answers
    #    200 with the app shell. The BODY is therefore checked for the
    #    repository address the offer has to carry, so a broken route is
    #    reported instead of looking healthy.
    #
    #    The liveness checks above use `curl -k` ON PURPOSE: they ask "is the
    #    server answering", and a certificate problem must not make a healthy
    #    site look dead. This check asks a different question -- "is the PUBLIC
    #    offer being served properly" -- and a check that skips certificate
    #    verification cannot tell the real offer from one served through an
    #    impersonated certificate. So this one verifies, and a certificate
    #    failure is reported as itself rather than as "unreachable".
    #
    #    The verification itself is the FUNCTION check_offer_certificate
    #    (above), because the exit status of curl has to be READ to tell a
    #    certificate failure (60) from a site that is not answering (7, 28)
    #    -- and inside `if ! curl` that status cannot be read at all.
    if check_offer_certificate; then
        SOURCE_CODE=$(curl -s -o /dev/null -w "%{http_code}" --max-time 10 "$DOMAIN/source" 2>/dev/null || echo "000")
        if [ "$SOURCE_CODE" != "200" ]; then
            echo "  [FAIL] GET $DOMAIN/source -> $SOURCE_CODE (source offer unreachable)"
            FAIL=1
        elif curl -s --max-time 10 "$DOMAIN/source" 2>/dev/null | grep -q "DiverseInc/DepthSight"; then
            echo "  [ok] GET $DOMAIN/source -> 200 (source offer served over a verified certificate)"
        else
            echo "  [FAIL] GET $DOMAIN/source -> 200 but the source offer was not served"
            FAIL=1
        fi
    fi

    # 7. The AGPL offer PROMISES a downloadable archive of the exact tree of
    #    the running build, and until now nothing ever FETCHED it: a 404
    #    archive or an empty archive passed every check, because only the
    #    PAGE was checked.
    #
    #    The commit is the STAMPED one -- the same DEPLOYED_COMMIT the api
    #    publishes as the `commit` field of GET /api/v1/status. It is read
    #    from THIS CONTAINER'S ENVIRONMENT, and from nowhere else.
    #
    #    WHY: the api publishes the value out of its OWN environment
    #    (api/routes/diagnostics.py:63 reads os.getenv("DEPLOYED_COMMIT")),
    #    and the compose `environment:` entry is what puts it there. The
    #    mounted .env is a DIFFERENT source, so the two can disagree: the
    #    check would then fetch the archive of a commit the api does NOT
    #    publish, and report a false alarm about the offer.
    #
    #    MEASURED 2026-12-04 with `docker compose config`: with .env
    #    holding DEPLOYED_COMMIT=old and the compose entry interpolating a
    #    shell-only variable, the resolved api environment is
    #    DEPLOYED_COMMIT: ""; with the entry interpolating DEPLOYED_COMMIT
    #    itself it is the STALE "old". A stamp in the mounted file can
    #    therefore NEVER be what the api publishes, so it is not read here
    #    either.
    #
    #    A deployment with no stamp SKIPS the check, and the skip is REPORTED
    #    as a warning and not as an [ok]: the running build names no commit.
    #    It is not a FAILURE here: the DEPLOY that did not publish the commit
    #    reports itself FAILED (owner's decision, 2026-12-04), and this script
    #    runs against the RUNNING site, whose health a missing stamp does not
    #    change. Whether an un-stamped build should ALERT is the owner's open
    #    decision. A stamped commit whose archive does not resolve FAILS.
    STAMPED_COMMIT="${DEPLOYED_COMMIT:-}"
    if [ -z "$STAMPED_COMMIT" ]; then
        echo "  [warn] SKIP the source archive check: the running build names no commit (no DEPLOYED_COMMIT is stamped), so there is no archive to fetch"
    else
        ARCHIVE_URL="https://github.com/DiverseInc/DepthSight/archive/${STAMPED_COMMIT}.tar.gz"
        ARCHIVE_BODY=$(mktemp)
        ARCHIVE_CODE=$(curl -sL -o "$ARCHIVE_BODY" -w "%{http_code}" --max-time 30 "$ARCHIVE_URL" 2>/dev/null || echo "000")
        if [ "$ARCHIVE_CODE" != "200" ]; then
            echo "  [FAIL] GET $ARCHIVE_URL -> $ARCHIVE_CODE (the source archive the offer names is not available)"
            FAIL=1
        elif [ ! -s "$ARCHIVE_BODY" ]; then
            echo "  [FAIL] GET $ARCHIVE_URL -> 200 but the source archive is empty"
            FAIL=1
        else
            echo "  [ok] GET $ARCHIVE_URL -> 200 (the source archive the offer names is available)"
        fi
        rm -f "$ARCHIVE_BODY"
    fi

    # This whole block is piped into tee, so it runs in a SUBSHELL and a
    # FAIL=1 set inside it never reaches the parent shell -- the alert
    # file below could never be written. The exit status is what carries
    # the failure out of the pipeline.
    exit "$FAIL"
} 2>&1 | tee -a "$LOG_FILE"
SMOKE_RC=${PIPESTATUS[0]}

# Rotate log if it gets big (>1MB)
if [ -f "$LOG_FILE" ] && [ "$(stat -c%s "$LOG_FILE" 2>/dev/null || echo 0)" -gt 1048576 ]; then
    mv "$LOG_FILE" "$LOG_FILE.old"
fi

if [ "$SMOKE_RC" -ne 0 ]; then
    {
        echo "=== ALERT: smoke test FAILED at $(date -u +%Y-%m-%dT%H:%M:%SZ) ==="
        tail -20 "$LOG_FILE"
        echo "=== /ALERT ==="
    } > "$ALERT_FILE"
    exit 1
else
    # Clear any old alert
    rm -f "$ALERT_FILE"
    exit 0
fi

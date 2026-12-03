"""
THE DEFECT THIS PINS
--------------------
On 2026-12-02 the api, bot, celery_worker and websocket containers
crash-looped on a Fernet key that cryptography 51.0.0 refused: the key is
the right 32 bytes written in the STANDARD base64 alphabet, and 51.0.0
validates the STRICT url-safe one. Every /api/v1/* route answered 502 for
10 h 11 min (2026-12-02T14:34Z -> 2026-12-03T00:45Z).

The five-minute smoke test never noticed. Its "API health" check curled the
SITE ROOT -- the React shell, which answered 200 for the WHOLE outage -- and
reported the result as the api's health. So the one check that existed to
notice a dead api reported a healthy service for the entire outage, and the
alert file was never written.

WHAT IS PINNED HERE
-------------------
1. The smoke test asks the API ITSELF, and reads the body: a 200 from the
   single-page app's catch-all route cannot pass as a healthy api, because
   a proxy that does not route a path answers it with the app shell.
2. The check can actually fail the run: it raises the smoke test's own FAIL
   counter, and the run exits non-zero on it.
3. The status it reads is the OVERALL one -- the api's body carries a status
   per COMPONENT as well, and a component's status must never be mistaken
   for the overall one.
4. The api's own severity vocabulary decides what fails and what is only
   REPORTED: "error" (a broken api, database or queue) fails the run, while
   "degraded" (one market-data stream went stale, the api still serving) is
   reported in the log without hijacking the alert file -- an alert that
   fires every five minutes for a stale stream is an alert nobody reads,
   and the next real outage would be missed.
5. The check retries a BOUNDED number of times, so a caddy that is briefly
   restarting cannot raise a false alarm -- the same lesson the certificate
   check beside it already learned.

Every behavioural test below runs the REAL function out of smoke-test.sh
(AGENTS.md: "Verify against the real function, not a reimplementation").
"""

import re
from pathlib import Path

import pytest

from tests.test_update_sh_records_the_deployed_commit import (
    _extract_function,
    _run_bash_raw,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SMOKE_TEST = REPO_ROOT / "ops" / "scripts" / "smoke-test.sh"

# The names of the two functions in smoke-test.sh this file exercises. They
# have to be the names IN the script: a test that reimplemented the check
# would prove that the copy works, not that the script does.
API_STATUS_FUNCTION = "check_api_status"
API_BODY_FUNCTION = "api_body_status"

# What a healthy api answers with (measured verbatim against
# GET https://depthsight.diverseinc.net/api/v1/status on 2026-12-03).
# It carries a status per COMPONENT as well as the overall one.
HEALTHY_BODY = (
    '{"data":{"status":"ok","version":"0.4.0","commit":null,'
    '"timestamp_utc":"2026-12-03T12:03:29.193621Z","components":['
    '{"name":"database_connection","status":"ok","detail":"SELECT 1 succeeded"},'
    '{"name":"market_data_streams","status":"ok",'
    '"detail":"6 live of 6 kline streams."}]},'
    '"error":null,"detail":null}'
)

# What the proxy answers for a path it does not route: the React shell. It
# is a 200, and it is NOT the api.
APP_SHELL = (
    "<!DOCTYPE html><html lang=\"en\" class=\"dark\"><head>"
    "<meta charset=\"UTF-8\" /><title>DepthSight</title></head>"
    "<body><div id=\"app\"></div></body></html>"
)

# What the api answers when a COMPONENT is broken: the database, the task
# queue or the market feed itself. The api's own vocabulary
# (api/routes/diagnostics.py:159-166) makes this the overall "error".
ERROR_BODY = (
    '{"data":{"status":"error","version":"0.4.0","components":['
    '{"name":"database_connection","status":"error",'
    '"detail":"SELECT 1 failed: ConnectionRefusedError: ..."}]},'
    '"error":null,"detail":null}'
)

# What the api answers when ONE market-data stream went stale while the api
# itself is alive and serving 200s.
DEGRADED_BODY = '{"data":{"status":"degraded"},"error":null,"detail":null}'

# THE FALSE GREEN: the overall status is degraded, but a COMPONENT still
# reports ok. A check that searches the whole body for "status":"ok" would
# report this body as healthy.
DEGRADED_WITH_OK_COMPONENT_BODY = (
    '{"data":{"status":"degraded","version":"0.4.0",'
    '"timestamp_utc":"2026-12-03T12:03:29.193621Z","components":['
    '{"name":"database_connection","status":"ok","detail":"SELECT 1 succeeded"},'
    '{"name":"market_data_streams","status":"degraded",'
    '"detail":"1 live of 6 kline streams."}]},'
    '"error":null,"detail":null}'
)


def _sh_single_quoted(value: str) -> str:
    """A bash single-quoted literal for an arbitrary string."""
    return "'" + value.replace("'", "'\\''") + "'"


def _run_api_check(
    fail_times: int = 0,
    fail_code: str = "502",
    fail_body: str = "",
    ok_code: str = "200",
    ok_body: str = HEALTHY_BODY,
) -> dict:
    """The REAL api check, lifted out of smoke-test.sh and run under bash.

    The stub `curl` writes the body to the file named by -o and prints the
    status code on stdout, exactly like the real curl does, so the check
    reads both the same way it does in production. It COUNTS its calls, so
    the retry bound is measured instead of assumed.

    `fail_times` is how many of the FIRST calls fail; the calls after that
    succeed. `fail_code` / `fail_body` are what a failing call returns.

    The smoke test runs under `set -u` and NOT `set -e`, and that is what is
    reproduced here: `set -e` would abort the snippet on the check's own
    non-zero return and hide the failure message it had just printed.
    """
    text = SMOKE_TEST.read_text(encoding="utf-8")
    body = (
        "set -u\n"
        "FAIL=0\n"
        "DOMAIN='https://depthsight.example.test'\n"
        'API_URL="$DOMAIN/api/v1"\n'
        # The script's own globals: without them `set -u` would abort the
        # snippet on the first reference to a variable the script defines
        # outside the functions.
        'API_STATUS_CODE=""\n'
        'API_STATUS=""\n'
        + _extract_function(text, API_BODY_FUNCTION)
        + "\n"
        + _extract_function(text, API_STATUS_FUNCTION)
        + "\n"
        + "CURL_CALLS=0\n"
        + "CALL_LOG=$(mktemp)\n"
        + f"FAIL_TIMES={fail_times}\n"
        + f"FAIL_CODE={_sh_single_quoted(fail_code)}\n"
        + f"FAIL_BODY={_sh_single_quoted(fail_body)}\n"
        + f"OK_CODE={_sh_single_quoted(ok_code)}\n"
        + f"OK_BODY={_sh_single_quoted(ok_body)}\n"
        + "curl() {\n"
        # The call count lives in a FILE, not in a shell variable: the check
        # reads the stub's stdout through a command substitution, which runs
        # in a subshell, so a counter incremented in the stub would never be
        # seen by the parent shell.
        + "    printf 'call\\n' >> \"$CALL_LOG\"\n"
        + '    local n out="" prev=""\n'
        + '    n=$(wc -l < "$CALL_LOG")\n'
        + '    for a in "$@"; do\n'
        + '        if [ "$prev" = "-o" ]; then out="$a"; fi\n'
        + '        prev="$a"\n'
        + "    done\n"
        + '    if [ "$n" -le "$FAIL_TIMES" ]; then\n'
        + '        printf \'%s\' "$FAIL_BODY" > "$out"\n'
        + '        printf \'%s\' "$FAIL_CODE"\n'
        + "        return 0\n"
        + "    fi\n"
        + '    printf \'%s\' "$OK_BODY" > "$out"\n'
        + '    printf \'%s\' "$OK_CODE"\n'
        + "    return 0\n"
        + "}\n"
        + "sleep() { :; }\n"
        # The check is called the way the smoke test calls it -- as the
        # CONDITION of an `if`, and its RETURN VALUE is read afterwards. An
        # `exit` inside the function would kill the snippet before these
        # lines ran, so their presence proves the function returns.
        + "if check_api_status; then\n"
        + "    RC=0\n"
        + "else\n"
        + "    RC=1\n"
        + "fi\n"
        + 'echo "RC=$RC"\n'
        + 'echo "FAIL=$FAIL"\n'
        + 'echo "CODE=$API_STATUS_CODE"\n'
        + 'echo "STATUS=$API_STATUS"\n'
        # The call count is read from the log at the END, not printed by the
        # stub itself: the stub's stdout IS the status code the check reads,
        # so anything it printed would end up inside that code.
        + 'echo "CALLS=$(wc -l < "$CALL_LOG")"\n'
    )
    result = _run_bash_raw(body)
    match = re.search(r"^CALLS=(\d+)\s*$", result["stdout"], re.MULTILINE)
    assert match, result["stdout"]
    result["calls"] = int(match.group(1))
    result["output"] = result["stdout"] + result["stderr"]
    return result


class TestTheSmokeTestAsksTheApiItself:
    """The check has to POINT at the api, not at the site root."""

    def test_the_smoke_test_probes_an_api_route(self):
        text = SMOKE_TEST.read_text(encoding="utf-8")
        assert "$API_URL/status" in text, (
            "the smoke test never asks the api for its status; it asks the "
            "site root, which answers 200 whether the api is alive or dead"
        )

    def test_the_api_url_is_the_api_prefix(self):
        text = SMOKE_TEST.read_text(encoding="utf-8")
        assert 'API_URL="$DOMAIN/api/v1"' in text, (
            "the api url must be the api prefix under the public base url, "
            "so the check keeps working when PUBLIC_BASE_URL changes"
        )

    def test_the_api_check_is_wired_into_the_run(self):
        """The check has to be part of the run, not a function nobody calls."""
        text = SMOKE_TEST.read_text(encoding="utf-8")
        assert f"if {API_STATUS_FUNCTION}; then" in text, (
            "the api check is not called as the condition of an if, so its "
            "failure cannot be acted on"
        )
        assert "exit \"$FAIL\"" in text, (
            "the smoke test does not exit on its FAIL counter, so a failed "
            "check cannot fail the run"
        )

    def test_the_frontend_root_is_still_checked(self):
        """The fix must not DELETE coverage: the frontend is still checked.

        It is simply no longer reported as the api's health -- during the
        outage it answered 200 while every api route was 502.
        """
        text = SMOKE_TEST.read_text(encoding="utf-8")
        assert '"$DOMAIN"' in text, (
            "the site root is no longer checked at all; the fix was supposed "
            "to add an api check, not remove the frontend one"
        )

    def test_the_api_check_reads_the_body_not_only_the_code(self):
        """A 200 is not enough: the proxy answers unknown paths with the
        single-page app, and that is also a 200."""
        text = SMOKE_TEST.read_text(encoding="utf-8")
        assert f"{API_BODY_FUNCTION}" in text, (
            "the api check reads the status code only, so the app shell "
            "would pass as a healthy api"
        )

    def test_the_body_parse_uses_posix_tools_only(self):
        """The ops sidecar runs alpine:3.19 with busybox.

        MEASURED there (busybox 1.36.1): `sed: bad regex '...[[:space:]]...':
        Unknown character class name`. A parse that only works under GNU
        tools would report a HEALTHY api as dead -- every five minutes, for
        ever -- because the check could not read the body at all.
        """
        function = _extract_function(
            SMOKE_TEST.read_text(encoding="utf-8"), API_BODY_FUNCTION
        )
        assert "[[:" not in function, (
            "the body parse uses a POSIX character class, which busybox sed "
            "and grep do not support:\n" + function
        )
        for gnu_only in (r"\d", r"\w", r"\s", r"\b"):
            assert gnu_only not in function, (
                f"the body parse uses the GNU-only escape {gnu_only}, which "
                "busybox does not support:\n" + function
            )

    def test_the_body_parse_reads_the_overall_status(self):
        """Not any "status" in the body: the OVERALL one.

        The live body carries a status per component as well, so a plain
        search would accept a body whose overall status is degraded.
        """
        function = _extract_function(
            SMOKE_TEST.read_text(encoding="utf-8"), API_BODY_FUNCTION
        )
        assert "head -1" in function, (
            "the body parse does not stop at the first data object, so a "
            "component's status could be read as the overall one:\n" + function
        )


class TestTheApiCheckRunsForReal:
    """The check as the smoke test runs it, not as this file imagines it."""

    def test_a_healthy_api_passes(self):
        result = _run_api_check()
        assert result["rc"] == 0, result["output"]
        assert "RC=0" in result["stdout"], result["output"]
        assert "FAIL=0" in result["stdout"], result["output"]
        assert "CODE=200" in result["stdout"], result["output"]
        assert "STATUS=ok" in result["stdout"], result["output"]
        assert "[FAIL]" not in result["output"], (
            "the check passed and still printed an error: " + result["output"]
        )
        assert result["calls"] == 1, (
            f"the check made {result['calls']} requests although the first one "
            "succeeded; a check that passes must not keep asking"
        )

    def test_a_dead_api_fails(self):
        """The outage itself: every /api/v1/* route answered 502."""
        result = _run_api_check(fail_times=99, fail_code="502")
        assert result["rc"] == 0, result["output"]
        assert "RC=1" in result["stdout"], result["output"]
        assert "FAIL=1" in result["stdout"], (
            "the api was dead and the smoke test's FAIL counter was not "
            "raised, so the run would have reported success: " + result["output"]
        )
        assert "[FAIL]" in result["output"], (
            "the api was dead and nothing said so: " + result["output"]
        )
        assert "/api/v1/status" in result["output"], (
            "the failure message does not name the route that failed: "
            + result["output"]
        )

    def test_an_api_that_answers_nothing_fails(self):
        """curl exit 7 is "connection refused": the api is not answering."""
        result = _run_api_check(fail_times=99, fail_code="000")
        assert "RC=1" in result["stdout"], result["output"]
        assert "FAIL=1" in result["stdout"], result["output"]

    def test_the_app_shell_is_not_a_healthy_api(self):
        """The false green this whole change exists to remove.

        The proxy answers a path it does not route with the single-page app,
        which is a 200. A check that reads the status code alone would call
        that a healthy api.
        """
        result = _run_api_check(fail_times=99, fail_code="200", fail_body=APP_SHELL)
        assert "RC=1" in result["stdout"], (
            "the single-page app shell was accepted as a healthy api: "
            + result["output"]
        )
        assert "FAIL=1" in result["stdout"], result["output"]

    def test_a_broken_api_fails(self):
        """The api's own "error": a broken database, queue or feed.

        This is a HARD failure -- the site is broken -- so it has to fail
        the run and write the alert file.
        """
        result = _run_api_check(fail_times=99, fail_code="200", fail_body=ERROR_BODY)
        assert "RC=1" in result["stdout"], (
            "an api reporting status error passed the check: " + result["output"]
        )
        assert "FAIL=1" in result["stdout"], result["output"]

    def test_a_degraded_api_is_reported_but_does_not_fail_the_run(self):
        """One market-data stream went stale; the api is still serving.

        The api is UP, so the alert file -- the owner's one signal that the
        site is BROKEN -- must not be hijacked by it. The state is still
        reported, on every run.
        """
        result = _run_api_check(fail_times=99, fail_code="200", fail_body=DEGRADED_BODY)
        assert "RC=0" in result["stdout"], (
            "a degraded api failed the run; a stale stream would rewrite the "
            "alert file every five minutes: " + result["output"]
        )
        assert "FAIL=0" in result["stdout"], result["output"]
        assert "STATUS=degraded" in result["stdout"], (
            "the degraded state was not reported: " + result["output"]
        )
        assert "STATUS=ok" not in result["stdout"], (
            "a degraded api was reported as ok: " + result["output"]
        )

    def test_a_degraded_api_with_a_healthy_component_is_reported_as_degraded(self):
        """The false green: the OVERALL status is degraded while a
        COMPONENT still reports ok."""
        result = _run_api_check(
            fail_times=99, fail_code="200", fail_body=DEGRADED_WITH_OK_COMPONENT_BODY
        )
        assert "STATUS=degraded" in result["stdout"], (
            "the overall status was not the one that was read: " + result["output"]
        )
        assert "STATUS=ok" not in result["stdout"], (
            "a component's status was mistaken for the overall one: "
            + result["output"]
        )

    def test_the_live_body_is_accepted(self):
        """The body production actually returns, verbatim."""
        result = _run_api_check(ok_body=HEALTHY_BODY)
        assert "RC=0" in result["stdout"], result["output"]
        assert "FAIL=0" in result["stdout"], result["output"]
        assert "STATUS=ok" in result["stdout"], result["output"]

    def test_a_pretty_printed_body_is_accepted(self):
        """A pretty-printed body carries newlines; it is still a healthy api."""
        result = _run_api_check(
            ok_body='{\n  "data": {\n    "status": "ok",\n'
                   '    "version": "0.4.0"\n  },\n  "error": null\n}'
        )
        assert "RC=0" in result["stdout"], result["output"]
        assert "FAIL=0" in result["stdout"], result["output"]
        assert "STATUS=ok" in result["stdout"], result["output"]

    def test_a_pretty_printed_degraded_body_is_reported_as_degraded(self):
        result = _run_api_check(
            fail_times=99,
            fail_code="200",
            fail_body='{\n  "data": {\n    "status": "degraded",\n'
                      '    "components": [{"name": "x", "status": "ok"}]\n  }\n}',
        )
        assert "STATUS=degraded" in result["stdout"], result["output"]
        assert "STATUS=ok" not in result["stdout"], result["output"]

    def test_the_check_retries_a_bounded_number_of_times(self):
        """A caddy that is briefly restarting must not raise a false alarm,
        and the retry must not be unbounded."""
        result = _run_api_check(fail_times=2, fail_code="502")
        assert "RC=0" in result["stdout"], (
            "the api came back on the third attempt and the check did not "
            "notice: " + result["output"]
        )
        assert result["calls"] == 3, (
            f"the check made {result['calls']} requests; a check that succeeds "
            "on the third attempt must ask exactly three times"
        )

    def test_the_retry_is_bounded(self):
        result = _run_api_check(fail_times=99, fail_code="502")
        assert result["calls"] == 3, (
            f"the check made {result['calls']} requests against an api that "
            "never answers; the retry has to be bounded"
        )


if __name__ == "__main__":
    pytest.main([__file__])

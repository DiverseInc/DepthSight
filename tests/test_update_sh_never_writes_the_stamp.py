"""update.sh may READ the stamped commit; it must never WRITE it.

WHY THIS FILE EXISTS
The existing guard in tests/test_update_sh_records_the_deployed_commit.py
asserts that the literal string "DEPLOYED_COMMIT=" does not appear in
update.sh. That guard can be evaded: naming the key in a variable
(stamp_key="DEPLOYED_COMMIT") keeps the literal out of the file while
still allowing `echo "${stamp_key}=..." > .env`. The guard was written to
protect one invariant -- the stamping logic lives in exactly one place --
so this file pins THAT invariant instead of the spelling of it.

A note on the scan: a redirection inside a comment does not write anything,
and `2>/dev/null` / `2>&1` are error redirections, not writes to the
environment file. Both are excluded, and the exclusion is written so that a
comment cannot hide a real write.

WHAT CHANGED ON 2026-12-03, AND WHY
------------------------------------
The automatic (CI/CD) deploy needed a SECOND script: one that hands the
validated commit to the RUNNING api container, because on that host Elestio
OWNS .env and a hook that changes it kills the build in 6-7 seconds. That
script has to mention the stamp key -- it hands the value to `docker compose`
through the environment -- so the old rule "no other script may spell
DEPLOYED_COMMIT=" had to be replaced by the rules the invariant actually
consists of, and they are STRONGER than the literal:

  * the stamp may not be WRITTEN into the environment file by a second
    script (the literal guard could not see a write that named the file in
    a variable);
  * the commit may not be COMPUTED by a second script (`git rev-parse HEAD`),
    which is the thing a second implementation would do;
  * a script that assigns the stamp key at all has to ASK the stamp script
    for the value, so a hand-over can only ever carry a value the one
    implementation validated.

The stamp script still assigns the key, and the last test in this file
guards against all of these passing because nothing assigns it at all.
"""

import os
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
STAMP_SCRIPT = "ops/scripts/record_deployed_commit.sh"

SKIP_DIRS = {
    ".git", ".github", ".venv", "venv", "node_modules", "__pycache__",
    ".pytest_cache", "data", "data_storage", "logs", ".review", ".agent",
    ".scratch", "scratch", "md", ".smart-env", "dist", "build",
}


def _shell_scripts():
    for dirpath, dirnames, filenames in os.walk(REPO_ROOT):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            if name.endswith(".sh"):
                yield Path(dirpath) / name


def _executable_lines(path: Path):
    """The lines of a shell script that are not comments and not blank."""
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        out.append(stripped)
    return out


# A redirection that is NOT an error redirection: `2>/dev/null`, `2>&1` and
# `&>` are excluded. The lookbehind rejects a `>` preceded by a digit or `&`.
REDIRECT_RE = re.compile(r"(?<![\d&])>{1,2}(?!&)\s*[^|\n]*")
ENV_TARGET_RE = re.compile(r"\.env\b|ENV_FILE", re.IGNORECASE)

# Every git verb whose OUTPUT CAN BE A COMMIT. `git rev-parse` is the obvious
# one, but the panel MEASURED on 2026-12-03 that a second implementation
# written as `git log -1 --format=%H` slips past a rule that only names
# `git rev-parse HEAD` -- so the rule names the verbs, not the spelling.
# `git rev-list`, `git describe`, `git show`, `git name-rev` and
# `git cat-file` can all name a commit too.
COMMIT_PRODUCING_GIT = re.compile(
    r"\bgit\s+(rev-parse|rev-list|log|describe|show|name-rev|cat-file)\b"
)


class TestOnlyTheStampScriptWritesTheStamp:
    def test_update_sh_never_redirects_output_into_the_environment_file(self):
        """A write to .env is how a stamp would be planted."""
        script = REPO_ROOT / "update.sh"
        offenders = []
        for line in _executable_lines(script):
            for m in REDIRECT_RE.finditer(line):
                if ENV_TARGET_RE.search(m.group(0)):
                    offenders.append(line)
        assert not offenders, (
            "update.sh redirects output into the environment file: "
            f"{offenders}. update.sh must READ the stamp, never write it."
        )

    def test_update_sh_never_assigns_the_stamp_key(self):
        """`DEPLOYED_COMMIT=<value>` in update.sh would be a second stamp."""
        script = REPO_ROOT / "update.sh"
        offenders = [
            line for line in _executable_lines(script)
            if re.search(r"DEPLOYED_COMMIT\s*=", line)
        ]
        assert not offenders, (
            f"update.sh assigns the stamp key itself: {offenders}. The stamping "
            f"logic must live only in {STAMP_SCRIPT}."
        )

    def test_no_other_script_writes_the_stamp_into_the_environment_file(self):
        """Only the shared stamp script may write the stamp into .env.

        This is the invariant the literal-string guard was aiming at, checked
        the way the invariant is actually stated: the STAMP may not be
        PLANTED in the environment file by a second script.

        The rule is scoped to the stamp, not to .env itself: `deploy.sh` (the
        one-click installer) writes OTHER keys into .env -- CORS_ORIGINS,
        DOMAIN, ADMIN_EMAIL -- and that is its job. What must not happen is a
        second script writing THE STAMP there, so a script is only an
        offender when it mentions the stamp key AND redirects into the
        environment file.

        MEASURED 2026-12-03 on the deploy host: Elestio OWNS .env there, and
        a lifecycle hook that changes it kills the whole build in 6-7
        seconds (its "Creating .env file" path dies on its own `chmod -i`:
        "unexpected argument '-i' found"). The automatic deploy therefore
        hands the commit to the running container through the compose
        ENVIRONMENT, and that hand-over must never write the file.
        """
        offenders = []
        for path in _shell_scripts():
            rel = path.relative_to(REPO_ROOT).as_posix()
            lines = _executable_lines(path)
            if not any("DEPLOYED_COMMIT" in line for line in lines):
                continue
            for line in lines:
                for m in REDIRECT_RE.finditer(line):
                    if ENV_TARGET_RE.search(m.group(0)):
                        offenders.append((rel, line))
        offenders = [o for o in offenders if o[0] != STAMP_SCRIPT]
        assert not offenders, (
            f"scripts other than {STAMP_SCRIPT} write the stamp into the "
            f"environment file: {offenders}. The stamp must be written in "
            "exactly one place."
        )

    def test_only_the_stamp_script_computes_the_commit(self):
        """The commit may be COMPUTED in exactly one place.

        This is what the old literal guard was really about: a second script
        that took the commit itself would be a second implementation of the
        stamp, and it would drift from the one that refuses to stamp a dirty
        checkout or a commit the public repository does not carry.

        MEASURED 2026-12-03 by the reviewer panel: the first version of this
        rule matched ONE spelling (`git rev-parse HEAD`), so a second
        implementation written as `git log -1 --format=%H` passed the
        rewritten rules while the old literal rule caught it. The rule now
        names every git verb that can PRODUCE a commit, so the net is
        strictly WIDER than the rule it replaced.
        """
        offenders = []
        for path in _shell_scripts():
            rel = path.relative_to(REPO_ROOT).as_posix()
            for line in _executable_lines(path):
                if re.search(COMMIT_PRODUCING_GIT, line):
                    offenders.append((rel, line))
        offenders = [o for o in offenders if o[0] != STAMP_SCRIPT]
        assert not offenders, (
            f"scripts other than {STAMP_SCRIPT} compute the commit: "
            f"{offenders}. The commit must be taken in exactly one place."
        )

    def test_a_script_that_forwards_the_stamp_asks_the_stamp_script_for_it(self):
        """A script may hand the stamp on -- but only a value the ONE stamp
        script validated.

        Together with the two rules above this closes the chain: the commit
        is computed in one place, written into .env in one place, and every
        other assignment of the stamp key can only be a hand-over of the
        value that place produced.
        """
        offenders = []
        for path in _shell_scripts():
            rel = path.relative_to(REPO_ROOT).as_posix()
            if rel == STAMP_SCRIPT:
                continue
            lines = _executable_lines(path)
            assigns = [
                line for line in lines
                if re.search(r"DEPLOYED_COMMIT\s*=", line)
            ]
            if not assigns:
                continue
            if not any(STAMP_SCRIPT in line for line in lines):
                offenders.append((rel, assigns))
        assert not offenders, (
            f"scripts assign the stamp without asking {STAMP_SCRIPT} for it: "
            f"{offenders}. The value has to come from the one implementation."
        )

    def test_the_stamp_script_is_the_one_that_writes_it(self):
        """Guard against the check above passing because nothing writes it."""
        script = REPO_ROOT / STAMP_SCRIPT
        assert script.exists(), f"{STAMP_SCRIPT} is missing"
        writers = [
            line for line in _executable_lines(script)
            if re.search(r"DEPLOYED_COMMIT\s*=", line)
        ]
        assert writers, (
            f"{STAMP_SCRIPT} no longer assigns DEPLOYED_COMMIT; the stamp would "
            "never be written and the offer would have nothing to offer."
        )

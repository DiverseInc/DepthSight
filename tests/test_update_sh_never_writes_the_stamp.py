r"""update.sh may READ the stamped commit; it must never WRITE it.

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

WHAT CHANGED ON 2026-12-04, AND WHY (MEASURED BY THE REVIEW PANEL)
-------------------------------------------------------------------
The 13-engine panel re-reviewed this pull request on 2026-12-04 and returned
DO NOT SHIP, because the rules above are NARROWER than the rule they
replaced in one measured way.

The rule this file replaced (origin/main) was: across EVERY shell script in
the repository, an executable line matching `DEPLOYED_COMMIT\s*=` is an
offender, unless the file is ops/scripts/record_deployed_commit.sh.

The panel MEASURED two mutants that pass the 2026-12-03 rules and FAIL that
old rule, each of them in a script that mentions
ops/scripts/record_deployed_commit.sh somewhere ELSE:

    M8   DEPLOYED_COMMIT=$(cat .git/HEAD)
    M13  DEPLOYED_COMMIT=$(git -C . rev-parse HEAD)

Three measured causes:

  (a) the git-verb rule matched `git rev-parse` but NOT `git -C . rev-parse`
      -- an option, and the argument that option takes, sat between `git`
      and the verb;
  (b) the forwarding rule asked whether the FILE mentioned the stamp script
      on ANY line, not whether the ASSIGNMENT did -- so one mention excused
      every assignment in the file;
  (c) nothing forbade reading git's own internals (.git/HEAD), which is not
      a git verb at all.

So the rules below are:

  1. the commit is COMPUTED in exactly one place: every git verb whose
     output CAN be a commit, with options allowed between `git` and the verb;
  2. git's own internals (.git/HEAD and friends) are READ in exactly one
     place: the stamp script;
  3. a commit-carrying variable may only ever hold the value the ONE
     implementation validated. The two names that carry a commit are
     DEPLOYED_COMMIT (the key the api reads from the container's
     environment) and PUBLISH_COMMIT (the shell-only hand-off
     docker-compose.yml interpolates -- MEASURED 2026-12-04 with `docker
     compose config`: with `${DEPLOYED_COMMIT:-}` a stale stamp left in .env
     wins, with `${PUBLISH_COMMIT:-}` it cannot). The check is PER LINE: the
     line that assigns the name must ask ops/scripts/record_deployed_commit.sh
     for the value (`--print`), or hand on a variable that the same file
     took from that one call. A mention of the stamp script on another line
     excuses NOTHING.

The last tests in this file prove the net is STRICTLY WIDER than the rule it
replaced: they apply the old rule's logic and the new logic to the SAME
corpus of synthetic mutants, and assert that everything the old rule caught
is caught by the new one, that the panel's own M8 and M13 are caught, and
that the ONLY difference is the hand-over that asks the one implementation.
"""

import os
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
STAMP_SCRIPT = "ops/scripts/record_deployed_commit.sh"

# A file that is not the stamp script. Used as the identity of the synthetic
# mutants in the corpus tests, so that the exemption for the one
# implementation never applies to them.
SCRATCH = "ops/scripts/scratch.sh"

SKIP_DIRS = {
    ".git", ".github", ".venv", "venv", "node_modules", "__pycache__",
    ".pytest_cache", "data", "data_storage", "logs", ".review", ".agent",
    ".scratch", "scratch", "md", ".smart-env", "dist", "build",
}

# The names that CARRY a commit, and therefore may only ever hold a value the
# one implementation validated:
#   DEPLOYED_COMMIT  the key the api reads out of the container's environment
#                    (GET /api/v1/status publishes it as `commit`);
#   PUBLISH_COMMIT   the shell-only hand-off docker-compose.yml interpolates.
# MEASURED 2026-12-04 with `docker compose config`: with the entry reading
# ${DEPLOYED_COMMIT:-} a stale stamp left in .env is what the api gets; with
# ${PUBLISH_COMMIT:-} the api gets "" and the stale file is ignored. Both
# names carry a commit, so the guard covers BOTH.
COMMIT_CARRYING_VARS = ("DEPLOYED_COMMIT", "PUBLISH_COMMIT")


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
#
# MEASURED on 2026-12-04: the first version of this pattern was
# `\bgit\s+(?:-\S+\s+)*(?:rev-parse|...)\b`, and the panel's mutant M13
# (`git -C . rev-parse HEAD`) PASSED it -- because `-C` takes the directory
# as a SEPARATE argument, and `(?:-\S+\s+)*` cannot swallow a bare word.
# So an option may be followed by the one argument it takes, and the verb is
# what is left. Killing mutation: drop the `(?:\s+[^\s]+)?` and M13 goes
# GREEN again.
COMMIT_PRODUCING_GIT = re.compile(
    r"\bgit\s+(?:-{1,2}[^\s]+(?:\s+[^\s]+)?\s+)*"
    r"(?:rev-parse|rev-list|log|describe|show|name-rev|cat-file)\b"
)

# Git's OWN INTERNALS. A commit can be obtained from `.git/HEAD` without
# asking git at all, so a rule that only names git verbs cannot see it.
# MEASURED on 2026-12-04: the panel's mutant M8 (`DEPLOYED_COMMIT=$(cat
# .git/HEAD)`) was GREEN under the 2026-12-03 rules, because "cat" is not a
# git verb and nothing forbade reading the repository's own files.
GIT_INTERNALS_RE = re.compile(
    r"\.git/(?:HEAD|refs|packed-refs|COMMIT_EDITMSG)\b"
)

# A shell assignment: an optional `export`/`local`/`readonly`/`declare`, a
# name, and the value. The value is everything after the `=`.
_ASSIGN_RE = re.compile(
    r"^\s*(?:export\s+|declare\s+(?:-\w+\s+)*|local\s+|readonly\s+)?"
    r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$"
)

# The ONE shape of a value that carries the validated commit: the output of
# the stamp script's `--print` mode, and nothing else. `--print` validates
# the commit (it refuses a dirty checkout and a commit the public repository
# does not carry) and writes NOTHING.
#
# The shell that runs it may be `bash` or `sh`, and the script may be given
# as `./ops/...`; everything else about the invocation is spelled out here
# so that a MENTION of the script cannot pass for an invocation of it.
_STAMP_CALL = r"(?:\./)?" + re.escape(STAMP_SCRIPT) + r"\s+--print\b"
_STAMP_VALUE_RE = re.compile(
    r"^\"?\$\(\s*(?:(?:ba)?sh\s+)?" + _STAMP_CALL + r"\s*\)\"?$"
)

# A value that merely COPIES another variable: "$COMMIT" or "${COMMIT}".
# This is the hand-over shape: the line does not compute anything, it
# carries a value that was computed somewhere else.
_COPY_RE = re.compile(r"^\"?\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?\"?$")


def _strip_inline_comment(text):
    """Drop a trailing `# comment`; a `#` that is not preceded by a space is
    part of a word (a path, a sha, a URL) and is kept."""
    for i, ch in enumerate(text):
        if ch == "#" and (i == 0 or text[i - 1] in " \t"):
            return text[:i]
    return text


def _assignment(line):
    """(name, value) when the line assigns a variable, else None.

    The value has its trailing comment stripped, so that a line cannot buy
    itself an exemption by mentioning the stamp script after the value.
    """
    m = _ASSIGN_RE.match(line)
    if not m:
        return None
    return m.group(1), _strip_inline_comment(m.group(2)).strip()


def _is_stamp_output(value):
    """True when the value IS the one implementation's validated output."""
    return bool(_STAMP_VALUE_RE.match(value))


def _hand_over_source(value):
    """The variable a value merely copies ("$COMMIT" -> "COMMIT"), or None."""
    m = _COPY_RE.match(value)
    return m.group(1) if m else None


def _source_is_the_stamp_script(lines, name):
    """True when `name` is assigned in this file ONLY by the one
    implementation.

    This is what a hand-over looks like: the file asks the stamp script for
    the commit (`COMMIT=$(bash ops/scripts/record_deployed_commit.sh
    --print)`) and then hands that value on (`export PUBLISH_COMMIT="$COMMIT"`).
    The PROVENANCE is checked, not the mention: a file that merely MENTIONS
    the stamp script, or that takes the value from anywhere else, does not
    pass.
    """
    sources = []
    for line in lines:
        parsed = _assignment(line)
        if parsed and parsed[0] == name:
            sources.append(parsed[1])
    if not sources:
        return False
    return all(_is_stamp_output(value) for value in sources)


def _assignment_offender(lines, line):
    """Why this line is an offender, or None when the line is allowed.

    A commit-carrying variable may hold the value the one implementation
    validated, and nothing else:
      * the line asks the stamp script for it (`--print`), or
      * the line hands on a variable that this same file took from that one
        call.
    """
    parsed = _assignment(line)
    if not parsed:
        return None
    name, value = parsed
    if name not in COMMIT_CARRYING_VARS:
        return None
    if _is_stamp_output(value):
        return None
    source = _hand_over_source(value)
    if source and _source_is_the_stamp_script(lines, source):
        return None
    return (
        f"{name} carries a commit that the one implementation did not "
        f"validate"
    )


def _file_offenders(rel, lines):
    """Every (line, reason) in this file that breaks the rules.

    The stamp script is the ONE implementation, so it is exempt from all of
    them: it is the place where the commit is computed and the place where
    the stamp is written.
    """
    if rel == STAMP_SCRIPT:
        return []
    offenders = []
    for line in lines:
        if COMMIT_PRODUCING_GIT.search(line):
            offenders.append((line, "computes the commit with git"))
        if GIT_INTERNALS_RE.search(line):
            offenders.append((line, "reads git's own internals"))
        reason = _assignment_offender(lines, line)
        if reason:
            offenders.append((line, reason))
    return offenders


def _old_rule_flags(rel, line):
    """The rule this file replaced (origin/main, before 2026-12-03).

    Any executable line matching `DEPLOYED_COMMIT\\s*=` outside the stamp
    script is an offender. It is written out here so that the new rules can
    be MEASURED against it instead of being asserted to be better.
    """
    if rel == STAMP_SCRIPT:
        return False
    return re.search(r"DEPLOYED_COMMIT\s*=", line) is not None


# The corpus the new rules are measured against. Every entry is a synthetic
# mutant line; none of them is in the repository.
#
# The written-out entries are the ones the panel MEASURED (M8 and M13) or the
# shapes a second implementation takes. The generated families below cover the
# verbs and the option forms the rules name, so that narrowing a rule breaks
# the property test instead of quietly shrinking it.
_CORPUS = (
    ("the old rule's own spelling",
     "DEPLOYED_COMMIT=$(git rev-parse HEAD)"),
    ("a second verb",
     "DEPLOYED_COMMIT=$(git log -1 --format=%H)"),
    ("M13: a flag, and the argument it takes, before the verb",
     "DEPLOYED_COMMIT=$(git -C . rev-parse HEAD)"),
    ("M8: git's own internals",
     "DEPLOYED_COMMIT=$(cat .git/HEAD)"),
    ("the shell hand-off name, reading git's internals",
     "PUBLISH_COMMIT=$(cat .git/HEAD)"),
    ("the shell hand-off name, git with a flag",
     "PUBLISH_COMMIT=$(git -C . rev-parse HEAD)"),
    ("the sanctioned hand-over",
     "DEPLOYED_COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)"),
    ("the sanctioned hand-over, exported",
     "export DEPLOYED_COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)"),
    ("a value computed from somewhere else entirely",
     "DEPLOYED_COMMIT=$(cat /tmp/not-the-stamp)"),
    ("the same, under the shell hand-off name",
     "PUBLISH_COMMIT=$(cat /tmp/not-the-stamp)"),
    ("a hand-over of a variable this file never took from the stamp script",
     'export PUBLISH_COMMIT="$COMMIT"'),
    ("a script that computes the commit without assigning it",
     "git rev-parse HEAD"),
    ("a mention of the stamp script on the line itself",
     "DEPLOYED_COMMIT=$(cat /tmp/not-the-stamp) "
     "# see ops/scripts/record_deployed_commit.sh --print"),
)

# The two corpus lines that the new rule ALLOWS and the old rule rejected.
# This is the ONE legitimate difference, and it is written out so that the
# test fails if a THIRD shape is let through.
SANCTIONED = (
    "DEPLOYED_COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)",
    "export DEPLOYED_COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)",
)


def _corpus():
    """The corpus of synthetic mutant lines, written out and generated.

    The generated families are what make this a PROPERTY rather than a list
    of spellings the rule happens to satisfy: every verb the rule names, with
    every option form a second implementation would plausibly use, and every
    git-internal path the rule names, under both commit-carrying names.

    Each generated family appears in more than one SHAPE on purpose. A line
    that assigns a commit-carrying variable is caught by the forwarding rule
    whatever the git rule does, so a family made only of such lines would not
    pin the git rule at all: narrowing it would leave every line caught by
    the forwarding rule and the property would still hold. The families
    therefore also contain lines that NO other rule can see -- a commit
    computed under another name (`SHA=$(git -C . rev-parse HEAD)`), and git's
    internals read under another name (`SHA=$(cat .git/HEAD)`). Narrowing
    any ONE rule then leaves one of those lines green, and this property
    fails.

    Killing mutation: narrow any one rule (a verb, the option handling, a
    git-internal path, a name, the per-line check) and one of the corpus
    lines goes GREEN and the property fails.
    """
    corpus = list(_CORPUS)
    for verb in ("rev-parse", "rev-list", "log", "describe", "show",
                 "name-rev", "cat-file"):
        for opts in ("", " -C .", " --no-pager", " -c core.abbrev=8"):
            corpus.append((
                f"git{opts} {verb}",
                f"DEPLOYED_COMMIT=$(git{opts} {verb} HEAD)",
            ))
            # The same command under a name that carries no commit: only the
            # git-verb rule can see this one.
            corpus.append((
                f"git{opts} {verb}, under another name",
                f"SHA=$(git{opts} {verb} HEAD)",
            ))
    for path in (".git/HEAD", ".git/refs", ".git/refs/heads/main",
                 ".git/packed-refs", ".git/COMMIT_EDITMSG"):
        corpus.append((
            f"cat {path}",
            f"DEPLOYED_COMMIT=$(cat {path})",
        ))
        corpus.append((
            f"cat {path}, under the hand-off name",
            f"PUBLISH_COMMIT=$(cat {path})",
        ))
        # The same read under a name that carries no commit: only the
        # git-internals rule can see this one.
        corpus.append((
            f"cat {path}, under another name",
            f"SHA=$(cat {path})",
        ))
    for name in COMMIT_CARRYING_VARS:
        corpus.append((
            f"{name} computed from a file",
            f"{name}=$(cat /tmp/not-the-stamp)",
        ))
    return corpus


def _is_sanctioned_hand_over(line):
    """True for the ONE shape the new rule allows and the old rule rejected:
    the line that asks the one implementation for the value."""
    parsed = _assignment(line)
    if not parsed:
        return False
    name, value = parsed
    return name in COMMIT_CARRYING_VARS and _is_stamp_output(value)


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

        MEASURED 2026-12-04 by the reviewer panel: the pattern that did
        that still let `git -C . rev-parse HEAD` through, because `-C` takes
        its directory as a SEPARATE argument. An option may now be followed
        by the one argument it takes.

        Killing mutation: narrow COMMIT_PRODUCING_GIT back to
        `\\bgit\\s+(?:-\\S+\\s+)*(?:rev-parse|...)\\b` and the panel's M13
        mutant goes GREEN again.
        """
        offenders = []
        for path in _shell_scripts():
            rel = path.relative_to(REPO_ROOT).as_posix()
            for line in _executable_lines(path):
                if rel == STAMP_SCRIPT:
                    continue
                if COMMIT_PRODUCING_GIT.search(line):
                    offenders.append((rel, line))
        assert not offenders, (
            f"scripts other than {STAMP_SCRIPT} compute the commit: "
            f"{offenders}. The commit must be taken in exactly one place."
        )

    def test_only_the_stamp_script_reads_gits_own_internals(self):
        """The commit may not be READ OUT OF GIT's OWN FILES either.

        A rule that names git verbs cannot see `cat .git/HEAD`: that is not
        a git verb, it is the repository's own bookkeeping, and it names a
        commit just as well.

        MEASURED 2026-12-04 by the reviewer panel: the mutant
        `DEPLOYED_COMMIT=$(cat .git/HEAD)` was GREEN under the rules that
        existed on 2026-12-03, while the rule this file replaced caught it.

        Killing mutation: delete the `.git/HEAD` alternative from
        GIT_INTERNALS_RE and that mutant goes GREEN again.
        """
        offenders = []
        for path in _shell_scripts():
            rel = path.relative_to(REPO_ROOT).as_posix()
            if rel == STAMP_SCRIPT:
                continue
            for line in _executable_lines(path):
                if GIT_INTERNALS_RE.search(line):
                    offenders.append((rel, line))
        assert not offenders, (
            f"scripts other than {STAMP_SCRIPT} read git's own internals: "
            f"{offenders}. The commit must be taken in exactly one place."
        )

    def test_a_commit_carrying_variable_only_ever_holds_the_validated_commit(self):
        """A commit-carrying variable may only carry the ONE value.

        Together with the rules above this closes the chain: the commit is
        computed in one place, git's own internals are read in one place, and
        every other assignment of a commit-carrying name can only be a
        hand-over of the value that place produced.

        The check is PER LINE. MEASURED 2026-12-04 by the reviewer panel:
        the 2026-12-03 version asked whether the FILE mentioned the stamp
        script on ANY line, so a file that mentioned it once could assign
        anything anywhere -- that is exactly how the mutants M8 and M13
        passed.

        The two names are covered: DEPLOYED_COMMIT (the key the api reads
        from the container) and PUBLISH_COMMIT (the shell-only hand-off
        docker-compose.yml interpolates).

        Killing mutation: make the rule ask about the FILE instead of the
        LINE, and the panel's M8 mutant goes GREEN again.
        """
        offenders = []
        for path in _shell_scripts():
            rel = path.relative_to(REPO_ROOT).as_posix()
            lines = _executable_lines(path)
            for line, reason in _file_offenders(rel, lines):
                offenders.append((rel, line, reason))
        assert not offenders, (
            "a commit-carrying variable carries a commit the one "
            f"implementation did not validate: {offenders}. The value must "
            f"come from {STAMP_SCRIPT} --print."
        )

    def test_a_mention_of_the_stamp_script_does_not_excuse_an_assignment(self):
        """A mention on ANOTHER line excuses nothing.

        This is the panel's M8 and M13 in their measured context: a script
        that asks the one implementation for the commit on one line, and then
        assigns a commit-carrying variable it computed ITSELF on another.

        Killing mutation: accept a file that mentions the stamp script
        anywhere, and this test goes GREEN again.
        """
        for label, mutant in (
            ("M8", "DEPLOYED_COMMIT=$(cat .git/HEAD)"),
            ("M13", "DEPLOYED_COMMIT=$(git -C . rev-parse HEAD)"),
        ):
            script = [
                "COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)",
                mutant,
            ]
            offenders = _file_offenders(SCRATCH, script)
            assert offenders, (
                f"the panel's mutant {label} ({mutant!r}) passes: a script "
                "that mentions the stamp script may still not assign a "
                "commit it computed itself."
            )

    def test_a_hand_over_without_the_one_implementation_behind_it_is_caught(self):
        """A hand-over is allowed only when the VALUE came from the stamp.

        The one legitimate shape of a hand-over is: ask the one
        implementation for the commit, and carry that value on. The PROVENANCE
        is what is checked -- a file that copies a variable it took from
        somewhere else is caught.

        Killing mutation: accept any bare `$VARIABLE` copy and this test
        goes GREEN again.
        """
        caught = _file_offenders(
            SCRATCH,
            ['COMMIT=$(cat /tmp/not-the-stamp)', 'export PUBLISH_COMMIT="$COMMIT"'],
        )
        assert caught, (
            "a hand-over of a value that did not come from the one "
            "implementation must be caught"
        )
        allowed = _file_offenders(
            SCRATCH,
            [
                "COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)",
                'export PUBLISH_COMMIT="$COMMIT"',
            ],
        )
        assert not allowed, (
            f"the one legitimate hand-over is caught: {allowed}. The value "
            "came from the one implementation."
        )

    def test_the_new_rule_catches_everything_the_old_rule_caught(self):
        """The net is STRICTLY WIDER than the rule this file replaced.

        The rule that was replaced (origin/main) is written out in
        `_old_rule_flags`, and the new rules are written out in
        `_file_offenders`. Both are applied to the SAME corpus of synthetic
        mutants, and the relation between them is asserted:

          * everything the old rule caught is caught by the new rules, with
            ONE exception -- the hand-over that asks the one implementation
            for the value, which the old rule rejected only because it
            spelled the name;
          * the new rules catch things the old rule could not see at all
            (the mutants M8 and M13 among them);
          * the exception set is EXACTLY the two documented lines, so a third
            shape cannot be let through quietly.

        Killing mutation: narrow any one rule (a verb, the option handling,
        a git-internal path, a name, the per-line check) and one of the
        corpus lines goes GREEN and this test fails.
        """
        sanctioned = set()
        wider = []
        for label, line in _corpus():
            old = _old_rule_flags(SCRATCH, line)
            new = bool(_file_offenders(SCRATCH, [line]))
            if _is_sanctioned_hand_over(line):
                sanctioned.add(line)
                assert not new, (
                    f"the sanctioned hand-over must be allowed: {label!r}"
                )
                assert old, (
                    "the sanctioned hand-over must be VISIBLE as the "
                    f"difference: the old rule caught it too: {label!r}"
                )
                continue
            assert new, (
                "the new rules must catch every synthetic mutant, and the "
                f"old rule caught this one: {label!r} ({line!r})"
            )
            if old:
                continue
            wider.append(label)
        assert set(sanctioned) == set(SANCTIONED), (
            "the ONE legitimate difference is the hand-over that asks the "
            f"one implementation, and nothing else: {sorted(sanctioned)}"
        )
        assert wider, (
            "the new rules must be wider than the rule they replaced in the "
            "other direction too: they must catch mutants the old rule "
            "could not see (the panel's M8 and M13 are in the corpus)."
        )

    def test_the_panel_mutants_m8_and_m13_are_caught(self):
        """The panel's own two mutants, by name.

        MEASURED 2026-12-04 by the 13-engine review panel: these two lines
        pass the rules that existed on 2026-12-03 and fail the rule this
        file replaced.

          M8   DEPLOYED_COMMIT=$(cat .git/HEAD)
          M13  DEPLOYED_COMMIT=$(git -C . rev-parse HEAD)

        Killing mutation: any of the three rules losing M8 or M13 makes this
        test fail.
        """
        for label, mutant in (
            ("M8", "DEPLOYED_COMMIT=$(cat .git/HEAD)"),
            ("M13", "DEPLOYED_COMMIT=$(git -C . rev-parse HEAD)"),
        ):
            offenders = _file_offenders(SCRATCH, [mutant])
            assert offenders, (
                f"the panel's mutant {label} ({mutant!r}) is not caught by "
                "the new rules"
            )
            assert _old_rule_flags(SCRATCH, mutant), (
                f"the panel's mutant {label} ({mutant!r}) is not caught by "
                "the rule this file replaced, so it proves nothing"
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

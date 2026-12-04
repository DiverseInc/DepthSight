r"""update.sh may READ the stamped commit; it must never WRITE it.

WHY THIS FILE EXISTS
--------------------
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
-----------------------------------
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
DO NOT SHIP: nine of the nine casting engines FAILED it, and three mutants
SURVIVED the whole nine-suite run (283 passed, 0 failed).

  M3   `cd /opt/app/depthsight && DEPLOYED_COMMIT=$(cat /tmp/not-the-stamp)`
       added to a shell script: the whole nine-suite run stayed GREEN. An
       A/B against the rule this file replaced (origin/main, commit 59fee67)
       proved the OLD rule FAILS on this mutant and the 2026-12-03 rules
       PASS it. Cause: the assignment rule matched with `.match()`, so it
       only saw lines that START with the assignment, while the old rule
       searched anywhere in the line. The panel swept 832 spellings of a
       second implementation (12 prefixes x 8 value forms x 2 names x
       4 suffixes): the old rule caught 416, the 2026-12-03 rules missed
       176 of them (42.3%). The property test's corpus (about 86 lines)
       contained ZERO lines that spell the stamp key without being a
       line-initial assignment -- so the property was proved only over a
       corpus that cannot represent the shape.
  M6   the AGENTS.md manual deploy block swallowing the stamp script's
       refusal (`|| true`): 283 passed, 0 failed. Cause: the guard scanned
       only `*.sh` files, so AGENTS.md was invisible to it -- and the
       manual block IS a deploy path: the owner pastes it into the Elestio
       web terminal.
  N1   `export X=$(cmd)` returns 0 WHATEVER `cmd` returned, so under
       `set -e` a REFUSED stamp no longer stops the deploy. MEASURED end to
       end by the panel: the pre-PR `update.sh` exited 1 and aborted the
       deploy; the one-line-export version exited 0 and printed "UPDATE
       COMPLETE!". The product is now the two-line shape, in BOTH
       `update.sh` and the AGENTS.md manual block:

           PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)
           export PUBLISH_COMMIT

So the rules below are:

  1. the assignment rule sees the WHOLE LINE. An executable line that
     contains `DEPLOYED_COMMIT=` or `PUBLISH_COMMIT=` ANYWHERE in it (at a
     word boundary) is a commit-carrying assignment, and it is judged by
     the hand-over rule -- the same way the rule this file replaced judged
     it. The sanctioned hand-over exemption stays, but it holds only for a
     value that came from the ONE implementation.
  2. the AGENTS.md manual deploy block is a DEPLOY PATH and is scanned with
     the same rules as the shell scripts. Only the FENCED BASH blocks are
     scanned: the prose around them talks about the stamp and is not code
     that can run.
  3. a REFUSED stamp must ABORT the deploy, and that is proved
     BEHAVIOURALLY: the real stamp step of `update.sh` and of the AGENTS.md
     manual block is driven in a throwaway repository whose stamp script
     refuses, and the sequence has to stop there.

WHAT THIS FILE CLAIMS, AND HOW FAR THAT IS PROVEN
--------------------------------------------------
"The new rules are STRICTLY WIDER than the rule they replaced" is NOT what
this file claims any more -- the panel measured that the claim was not
established. What this file claims, and what the corpus test MEASURES, is:

  * over the generated corpus (prefixes x assignment forms x names x value
    forms x suffixes), every spelling the OLD rule caught is caught by the
    new rules, except two DOCUMENTED exception classes:
      - the sanctioned hand-over that asks the one implementation for the
        value (the old rule rejected it only because it spelled the name);
      - the spellings where the OLD rule OVER-matched: a variable whose
        name merely CONTAINS the stamp key (`MY_DEPLOYED_COMMIT=`), which
        is not a stamp assignment at all. The corpus contains that class
        and the test pins it in BOTH directions.
  * the new rules catch many spellings the OLD rule could not see at all
    (the panel's M8, M13 and M3 among them), and they catch them whether
    the assignment sits at the start of the line or in the middle of it.

The word boundary in rule 1 is what makes the second exception class
exist, and it is there for a MEASURED reason:
`DEPLOYED_COMMIT_PUBLISHED=$COMMIT` is printed by
ops/scripts/publish_deployed_commit.sh, and the api reads the key
`DEPLOYED_COMMIT` -- not a variable whose name happens to contain it.
"""

import base64
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
STAMP_SCRIPT = "ops/scripts/record_deployed_commit.sh"
AGENTS_MD = "AGENTS.md"
UPDATE_SH = "update.sh"
PUBLISH_SCRIPT = "ops/scripts/publish_deployed_commit.sh"

# The ONE public repository the stamp script will accept as `origin`. The
# sandbox rewrites it onto a local bare repository with an insteadOf rule,
# so the real check runs without touching the network.
PUBLIC_URL = "https://github.com/DiverseInc/DepthSight.git"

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

# The literal text of the one implementation's output, as it appears in a
# command substitution.
STAMP_OUTPUT = "$(bash " + STAMP_SCRIPT + " --print)"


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


def _agents_bash_blocks():
    """The FENCED BASH blocks of AGENTS.md, as lists of executable lines.

    The manual deploy block is a DEPLOY PATH -- the maintainer has no SSH
    and pastes it into the Elestio web terminal -- so the rules that protect
    the stamp have to apply to it.

    Only the fenced bash blocks are scanned. The PROSE around them talks
    about the stamp (`DEPLOYED_COMMIT=${PUBLISH_COMMIT:-}`, "with
    `DEPLOYED_COMMIT=old` sitting in `.env`") and is not code that can run;
    scanning prose would flag the documentation of the very rule.

    MEASURED 2026-12-04 by the reviewer panel: the mutant that appended
    `|| true` to the stamp step of the manual block passed the whole
    nine-suite run (283 passed), because the guard scanned only `*.sh`
    files. This function is what makes AGENTS.md visible to it.
    """
    try:
        text = (REPO_ROOT / AGENTS_MD).read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        return []
    blocks = []
    current = None
    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped.startswith("```"):
            if current is not None:
                blocks.append(current)
                current = None
            elif stripped == "```bash":
                current = []
            continue
        if current is None:
            continue
        if not stripped or stripped.startswith("#"):
            continue
        current.append(stripped)
    if current is not None:
        blocks.append(current)
    return blocks


def _deploy_sources():
    """Every (label, lines, is_script) a deploy path can live in.

    A deploy path is either a shell script or one of the fenced bash blocks
    of AGENTS.md.
    """
    for path in _shell_scripts():
        yield (
            path.relative_to(REPO_ROOT).as_posix(),
            _executable_lines(path),
            True,
        )
    for index, block in enumerate(_agents_bash_blocks()):
        yield f"{AGENTS_MD} (bash block {index + 1})", block, False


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
# .git/HEAD)`) was GREEN under the rules that existed on 2026-12-03, because
# "cat" is not a git verb and nothing forbade reading the repository's own
# files.
GIT_INTERNALS_RE = re.compile(
    r"\.git/(?:HEAD|refs|packed-refs|COMMIT_EDITMSG)\b"
)

# An assignment ANYWHERE in a line -- not only at the start of it.
#
# MEASURED 2026-12-04 by the reviewer panel: the rule that existed on
# 2026-12-03 matched the assignment only at the START of the line, and the
# panel's mutant M3 (`cd /opt/app/depthsight && DEPLOYED_COMMIT=$(cat
# /tmp/not-the-stamp)`) PASSED it while the rule this file replaced
# FAILED it. The panel swept 832 spellings of that shape and the old rules
# missed 176 of them (42.3%).
#
# The left boundary is a WORD boundary: the api reads the key
# DEPLOYED_COMMIT, and a variable whose name merely CONTAINS it
# (`DEPLOYED_COMMIT_PUBLISHED`, printed by ops/scripts/publish_deployed_commit.sh)
# is not the stamp. The old rule had no such boundary and over-matched that
# class; the corpus pins the difference in BOTH directions.
#
# Killing mutation: anchor this pattern at the start of the line again
# (`^`) and the panel's M3 goes GREEN -- and the corpus property fails.
_ASSIGN_RE = re.compile(
    r"(?<![A-Za-z0-9_])"
    r"(?:export\s+|declare\s+(?:-\w+\s+)*|local\s+|readonly\s+)?"
    r"([A-Za-z_][A-Za-z0-9_]*)\s*="
)

# The shape the 2026-12-03 rule had: an assignment at the START of the
# line. Used ONLY to describe a corpus line as "line-initial", so that the
# property test can prove the corpus can represent a non-line-initial
# assignment at all.
_LINE_INITIAL_ASSIGN_RE = re.compile(
    r"^\s*(?:export\s+|declare\s+(?:-\w+\s+)*|local\s+|readonly\s+)?"
    r"[A-Za-z_][A-Za-z0-9_]*\s*="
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


def _assignments(line):
    """Every (name, value) this line assigns, wherever they sit in it.

    The value is everything after the `=` up to the end of the line, with
    the trailing comment stripped, so that a line cannot buy itself an
    exemption by mentioning the stamp script after the value.

    MEASURED 2026-12-04 by the reviewer panel: this used to look at the
    START of the line only, and the panel's mutant M3 -- an assignment in
    the middle of a line -- passed the whole nine-suite run.
    """
    out = []
    for match in _ASSIGN_RE.finditer(line):
        value = _strip_inline_comment(line[match.end():]).strip()
        out.append((match.group(1), value))
    return out


def _is_stamp_output(value):
    """True when the value IS the one implementation's validated output."""
    return bool(_STAMP_VALUE_RE.match(value))


def _hand_over_source(value):
    """The variable a value merely copies ("$COMMIT" -> "COMMIT"), or None."""
    match = _COPY_RE.match(value)
    return match.group(1) if match else None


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
        for assigned, value in _assignments(line):
            if assigned == name:
                sources.append(value)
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
    for name, value in _assignments(line):
        if name not in COMMIT_CARRYING_VARS:
            continue
        if _is_stamp_output(value):
            continue
        source = _hand_over_source(value)
        if source and _source_is_the_stamp_script(lines, source):
            continue
        return (
            f"{name} carries a commit that the one implementation did not "
            f"validate"
        )
    return None


def _git_rules_for(label):
    """Whether the git rules apply to this deploy path.

    They apply to the SHELL SCRIPTS. They do NOT apply to the AGENTS.md
    bash blocks, and the reason is written down in `_file_offenders`: the
    manual block contains one git-verb line and it is a deliberate
    human-facing check of the pulled commit (`git log -1 --oneline`), not a
    second implementation of the stamp. Every way a value can REACH the
    stamp key in that block is caught by the assignment rule.
    """
    return not label.startswith(AGENTS_MD)


def _file_offenders(rel, lines, git_rules=True):
    """Every (line, reason) in this file that breaks the rules.

    The stamp script is the ONE implementation, so it is exempt from all of
    them: it is the place where the commit is computed and the place where
    the stamp is written.

    `git_rules` is False for the AGENTS.md bash blocks, and the reason is
    written down there: the manual block contains ONE git-verb line, and it
    is a deliberate human-facing check of the pulled commit (`git log -1
    --oneline`, with the block's own comment "MUST show the expected
    commit, else the pull no-opped"). It displays a commit; it does not
    implement a stamp. Every way a value can REACH the stamp key in that
    block is caught by the assignment rule above, which is the rule that
    matters there.
    """
    if rel == STAMP_SCRIPT:
        return []
    offenders = []
    for line in lines:
        if git_rules and COMMIT_PRODUCING_GIT.search(line):
            offenders.append((line, "computes the commit with git"))
        if git_rules and GIT_INTERNALS_RE.search(line):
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

    Note what it does NOT do: it has no word boundary, so it also flags a
    variable whose name merely CONTAINS the key (`MY_DEPLOYED_COMMIT=`).
    That class is in the corpus and is pinned in BOTH directions.
    """
    if rel == STAMP_SCRIPT:
        return False
    return re.search(r"DEPLOYED_COMMIT\s*=", line) is not None


# The corpus the new rules are measured against. Every entry is a synthetic
# mutant line; none of them is in the repository.
#
# The corpus is GENERATED over the space a second implementation can take:
# a PREFIX (where the assignment sits in the line), an ASSIGNMENT FORM (a
# plain assignment or an export), a NAME (the two that carry a commit), a
# VALUE FORM (where the value comes from) and a SUFFIX (what follows it).
#
# The panel MEASURED on 2026-12-04 that the 2026-12-03 rules missed 176 of
# the 832 spellings of that space (42.3%), because the assignment rule only
# saw assignments at the START of a line. The prefixes below are what makes
# that shape representable: `cd /opt/app/depthsight && DEPLOYED_COMMIT=...`
# is the panel's own M3.

_PREFIXES = (
    "",
    "cd /opt/app/depthsight && ",
    "cd /opt/app/depthsight && cd /opt/app/depthsight && ",
    "docker compose up -d && ",
    "echo deploying && ",
    "true && ",
    "cd /opt/app/depthsight; ",
)

_ASSIGN_FORMS = ("", "export ")

_VALUE_FORMS = (
    ("a file that is not the stamp", "$(cat /tmp/not-the-stamp)"),
    ("a pipe inside the value", "$(cat /tmp/not-the-stamp | tr -d '\\n')"),
    ("git rev-parse", "$(git rev-parse HEAD)"),
    ("git log", "$(git log -1 --format=%H)"),
    ("git with an option", "$(git -C . rev-parse HEAD)"),
    ("git's own internals", "$(cat .git/HEAD)"),
    ("the one implementation", STAMP_OUTPUT),
    ("a hand-over of a variable this file never took from the stamp",
     '"$COMMIT"'),
)

_SUFFIXES = ("", " || true", "   # a comment")

# The three kinds of corpus line.
OFFENDER = "offender"
SANCTIONED = "sanctioned"
OVER_MATCH = "over-match"
UNRELATED = "unrelated"


def _corpus():
    """The corpus of synthetic mutant lines, written out and generated.

    The generated families are what make this a PROPERTY rather than a list
    of spellings the rule happens to satisfy: every PREFIX an assignment
    can hide behind, every assignment FORM, every commit-carrying NAME,
    every VALUE FORM the rule names, and every SUFFIX.

    Each generated family appears in more than one SHAPE on purpose. A line
    that assigns a commit-carrying variable is caught by the hand-over rule
    whatever the git rule does, so a family made only of such lines would
    not pin the git rule at all: narrowing it would leave every line caught
    by the hand-over rule and the property would still hold. The families
    therefore also contain lines that NO other rule can see -- a commit
    computed under another name (`SHA=$(git -C . rev-parse HEAD)`), and git's
    internals read under another name (`SHA=$(cat .git/HEAD)`). Narrowing
    any ONE rule then leaves one of those lines green, and this property
    fails.

    Killing mutation: narrow any one rule (a verb, the option handling, a
    git-internal path, a name, the per-line check, or -- the one the panel
    MEASURED surviving -- the assignment rule back to the start of the line)
    and one of the corpus lines goes GREEN and the property fails.
    """
    corpus = []
    for prefix in _PREFIXES:
        for form in _ASSIGN_FORMS:
            for name in COMMIT_CARRYING_VARS:
                for label, value in _VALUE_FORMS:
                    for suffix in _SUFFIXES:
                        line = f"{prefix}{form}{name}={value}{suffix}"
                        # The sanctioned hand-over: the value IS the one
                        # implementation's output, and nothing follows it
                        # except a comment.
                        clean = (
                            value == STAMP_OUTPUT
                            and suffix in ("", "   # a comment")
                        )
                        category = SANCTIONED if clean else OFFENDER
                        corpus.append((
                            f"{prefix!r} {form!r} {name} <- {label} {suffix!r}",
                            line,
                            category,
                        ))
    # The shapes that are written out, because the panel named them.
    corpus.extend([
        ("M8: git's own internals",
         "DEPLOYED_COMMIT=$(cat .git/HEAD)", OFFENDER),
        ("M13: a flag, and the argument it takes, before the verb",
         "DEPLOYED_COMMIT=$(git -C . rev-parse HEAD)", OFFENDER),
        ("M3: the assignment is NOT at the start of the line",
         "cd /opt/app/depthsight && DEPLOYED_COMMIT=$(cat /tmp/not-the-stamp)",
         OFFENDER),
        ("M3 under the hand-off name",
         "cd /opt/app/depthsight && PUBLISH_COMMIT=$(cat /tmp/not-the-stamp)",
         OFFENDER),
        ("M3 with a pipe in the value",
         "cd /opt/app/depthsight && DEPLOYED_COMMIT=$(cat /tmp/not-the-stamp "
         "| tr -d '\\n')", OFFENDER),
        ("M3 behind a docker command",
         "docker compose up -d && DEPLOYED_COMMIT=$(git rev-parse HEAD)",
         OFFENDER),
        ("a commit computed under a name that carries none",
         "SHA=$(git -C . rev-parse HEAD)", OFFENDER),
        ("git's internals read under a name that carries none",
         "SHA=$(cat .git/HEAD)", OFFENDER),
        ("a git verb on its own",
         "git rev-parse HEAD", OFFENDER),
        ("a mention of the stamp script on the line itself",
         "DEPLOYED_COMMIT=$(cat /tmp/not-the-stamp) "
         "# see ops/scripts/record_deployed_commit.sh --print", OFFENDER),
        ("the old rule over-matched: the name merely CONTAINS the key",
         "MY_DEPLOYED_COMMIT=$(cat /tmp/not-the-stamp)", OVER_MATCH),
        ("the old rule over-matched: the key inside a longer name",
         "STALE_DEPLOYED_COMMIT=$(cat /tmp/not-the-stamp)", OVER_MATCH),
        ("the product's own shape: the key inside a longer name",
         "DEPLOYED_COMMIT_PUBLISHED=$COMMIT", UNRELATED),
        ("a name that merely contains the hand-off name",
         "PREPUBLISH_COMMIT=$(cat /tmp/not-the-stamp)", UNRELATED),
    ])
    return corpus


def _is_sanctioned_hand_over(line):
    """True for the ONE shape the new rule allows and the old rule rejected:
    the line that asks the one implementation for the value."""
    for name, value in _assignments(line):
        if name in COMMIT_CARRYING_VARS and _is_stamp_output(value):
            return True
    return False


# --------------------------------------------------------------------------
# The behavioural half: drive the REAL stamp step and watch it refuse.
# --------------------------------------------------------------------------
def _bash():
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not available on this machine")
    return bash


def _b64(relative_path):
    """A repository file as base64, for the shell to decode.

    The scripts run under WSL, where a Windows path does not exist, so the
    bytes travel in the script itself rather than as a path.
    """
    return base64.b64encode((REPO_ROOT / relative_path).read_bytes()).decode()


def _stamp_step(lines):
    """The stamp step of a deploy path, and the statement that follows it.

    The stamp step is the line that asks the ONE implementation for the
    commit, plus the line that exports it (the product's two-line shape).
    The statement that follows is the next thing the deploy path does --
    the thing that must NOT happen when the stamp script refuses.
    """
    for index, line in enumerate(lines):
        if STAMP_SCRIPT not in line or "--print" not in line:
            continue
        step = [line]
        following = index + 1
        if following < len(lines):
            nxt = _strip_inline_comment(lines[following]).strip()
            if re.match(r"^export\s+[A-Za-z_][A-Za-z0-9_]*$", nxt):
                step.append(lines[following])
                following += 1
        nxt_statement = lines[following] if following < len(lines) else None
        return step, nxt_statement
    return None, None


def _manual_deploy_block():
    """The fenced bash block of AGENTS.md that takes the stamp."""
    for block in _agents_bash_blocks():
        step, _nxt = _stamp_step(block)
        if step:
            return block
    return []


def _deploy_stamp_steps():
    """(label, stamp step, next statement) for every deploy path."""
    steps = []
    step, nxt = _stamp_step(_executable_lines(REPO_ROOT / UPDATE_SH))
    assert step, f"{UPDATE_SH} does not take the stamp from {STAMP_SCRIPT}"
    steps.append((UPDATE_SH, step, nxt))
    block = _manual_deploy_block()
    step, nxt = _stamp_step(block)
    assert step, f"{AGENTS_MD} has no manual deploy block that takes the stamp"
    steps.append((f"{AGENTS_MD} (manual deploy block)", step, nxt))
    return steps


def _drive_stamp_step(step, next_statement, refuse=True):
    """Run the REAL stamp step in a throwaway repository and report what
    happened.

    The stamp script is the REAL one, carried in as base64 because the
    harness runs under WSL where a Windows path does not exist. The
    repository is a real git repository whose `origin` is the public
    repository, rewritten onto a local bare repository with an insteadOf
    rule -- so no network is touched and the real refusals run.

    `refuse=True` leaves the tip of the checkout UNPUBLISHED, which is one
    of the refusals the stamp script implements ("REFUSING to stamp a
    commit that is not published"). The stamp step must then ABORT.

    `refuse=False` publishes the tip, so the stamp script accepts: that is
    the CONTROL, and it proves the sandbox is able to reach the statement
    after the stamp step -- so a refusal that does not abort is a real
    failure and not a broken sandbox.
    """
    body = [
        "set -u",
        'WORK=$(mktemp -d) || exit 1',
        'ORIGIN_BASE=$(mktemp -d) || exit 1',
        'BIN=$(mktemp -d) || exit 1',
        'trap \'rm -rf "$WORK" "$ORIGIN_BASE" "$BIN"\' EXIT',
        'cd "$WORK" || exit 1',
        "git init -q . >/dev/null 2>&1",
        "git config user.email t@example.com",
        "git config user.name t",
        "mkdir -p ops/scripts",
        f"printf '%s' '{_b64(STAMP_SCRIPT)}' | base64 -d "
        f"> ops/scripts/record_deployed_commit.sh",
        "printf 'print(1)\\n' > app.py",
        "printf 'services: {}\\n' > docker-compose.yml",
        "printf '.env\\n' > .gitignore",
        "git add -A >/dev/null 2>&1",
        "git commit -qm first >/dev/null 2>&1",
        'git init -q --bare "$ORIGIN_BASE/origin.git" >/dev/null 2>&1',
        f'git remote add origin "{PUBLIC_URL}"',
        'git config "url.$ORIGIN_BASE/origin.git.insteadOf" '
        f'"{PUBLIC_URL}"',
        "git push -q origin HEAD:refs/heads/main >/dev/null 2>&1",
        "git fetch -q origin >/dev/null 2>&1",
    ]
    if refuse:
        # A commit that is never pushed: the stamp script REFUSES it.
        body += [
            "printf 'print(2)\\n' > app.py",
            "git commit -qam second >/dev/null 2>&1",
        ]
    body += [
        "printf 'POSTGRES_PASSWORD=secret\\n' > .env",
        # The fake docker: the statement after the stamp step is a
        # `docker compose ...` in the manual block, and it must never run
        # when the stamp is refused. It records every call it receives.
        'cat > "$BIN/docker" <<\'FAKE\'',
        "#!/bin/sh",
        'printf "docker %s\\n" "$*" >> "$DOCKER_LOG"',
        "exit 0",
        "FAKE",
        'chmod +x "$BIN/docker"',
        'export PATH="$BIN:$PATH"',
        'export DOCKER_LOG="$WORK/docker.log"',
        "(",
        # The fail-fast semantics under test: `set -e`, and nounset OFF,
        # because the product's deploy paths do not set it.
        "  set -e",
        "  set +u",
        '  cd "$WORK"',
    ]
    body += [f"  {line}" for line in step]
    if next_statement is not None:
        body.append(f"  {next_statement}")
    body += [
        '  echo "SEQUENCE-CONTINUED"',
        ")",
        "rc=$?",
        'printf \'RC=%s\\n\' "$rc"',
        'if [ -f "$WORK/docker.log" ]; then',
        "  printf 'DOCKERLOG=%s\\n' "
        "\"$(base64 \\\"$WORK/docker.log\\\" | tr -d '\\n')\"",
        "else",
        "  printf 'DOCKERLOG=\\n'",
        "fi",
    ]
    script = "\n".join(body) + "\n"
    proc = subprocess.run(
        [_bash(), "-s"],
        input=script.encode("utf-8"),
        capture_output=True,
        timeout=300,
    )
    out = proc.stdout.decode("utf-8", errors="replace")
    err = proc.stderr.decode("utf-8", errors="replace")
    fields = {}
    for line in out.splitlines():
        key, _sep, value = line.partition("=")
        if key in ("RC", "DOCKERLOG"):
            fields[key] = value
    log_b64 = fields.get("DOCKERLOG", "")
    return {
        "rc": int(fields.get("RC", "255")),
        "stdout": out,
        "stderr": err,
        "ran": "RC=" in out,
        "continued": "SEQUENCE-CONTINUED" in out,
        "docker_log": (
            base64.b64decode(log_b64).decode("utf-8", errors="replace")
            if log_b64
            else ""
        ),
    }


class TestOnlyTheStampScriptWritesTheStamp:
    def test_update_sh_never_redirects_output_into_the_environment_file(self):
        """A write to .env is how a stamp would be planted."""
        script = REPO_ROOT / "update.sh"
        offenders = []
        for line in _executable_lines(script):
            for match in REDIRECT_RE.finditer(line):
                if ENV_TARGET_RE.search(match.group(0)):
                    offenders.append(line)
        assert not offenders, (
            "update.sh redirects output into the environment file: "
            f"{offenders}. update.sh must READ the stamp, never write it."
        )

    def test_update_sh_never_assigns_the_stamp_key(self):
        """`DEPLOYED_COMMIT=<value>` in update.sh would be a second stamp.

        The rule is scoped to DEPLOYED_COMMIT ON PURPOSE. `PUBLISH_COMMIT` is
        a DIFFERENT name -- the shell-only hand-off docker-compose.yml
        interpolates -- and the product legitimately assigns it:

            PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)
            export PUBLISH_COMMIT

        So the rule that forbids update.sh from writing THE STAMP stays
        exactly as strict as it was, and the rule that covers the hand-off
        name is the hand-over rule in the next test, which is as strong as
        this one was: the value has to come from the one implementation.

        MEASURED 2026-12-04 by the reviewer panel: the first version of
        this file's rules let a second implementation through by hiding the
        assignment in the middle of a line, so this rule searches the WHOLE
        line (`re.search`), not just its start.
        """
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

        The AGENTS.md bash blocks are scanned too, because the manual deploy
        block is a deploy path.
        """
        offenders = []
        for label, lines, _is_script in _deploy_sources():
            if not any("DEPLOYED_COMMIT" in line for line in lines):
                continue
            for line in lines:
                for match in REDIRECT_RE.finditer(line):
                    if ENV_TARGET_RE.search(match.group(0)):
                        offenders.append((label, line))
        offenders = [o for o in offenders if o[0] != STAMP_SCRIPT]
        assert not offenders, (
            f"deploy paths other than {STAMP_SCRIPT} write the stamp into the "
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

        This rule covers the SHELL SCRIPTS. The AGENTS.md bash blocks are
        not covered by it, and the reason is written down: the manual block
        contains one git-verb line, and it is a deliberate human-facing
        check of the pulled commit (`git log -1 --oneline`, with the block's
        own comment "MUST show the expected commit, else the pull no-opped").
        It displays a commit; it does not implement a stamp. Every way a
        value can REACH the stamp key in that block is caught by the
        hand-over rule below.

        Killing mutation: narrow COMMIT_PRODUCING_GIT back to
        `\\bgit\\s+(?:-\\S+\\s+)*(?:rev-parse|...)\\b` and the panel's M13
        mutant goes GREEN again.
        """
        offenders = []
        for label, lines, is_script in _deploy_sources():
            if not is_script:
                continue
            for line in lines:
                if label == STAMP_SCRIPT:
                    continue
                if COMMIT_PRODUCING_GIT.search(line):
                    offenders.append((label, line))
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
        for label, lines, is_script in _deploy_sources():
            if not is_script:
                continue
            for line in lines:
                if label == STAMP_SCRIPT:
                    continue
                if GIT_INTERNALS_RE.search(line):
                    offenders.append((label, line))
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

        The line is searched WHOLE, not only at its start. MEASURED
        2026-12-04 by the reviewer panel: the version that matched only a
        line-initial assignment let the mutant M3
        (`cd /opt/app/depthsight && DEPLOYED_COMMIT=$(cat /tmp/not-the-stamp)`)
        pass the whole nine-suite run, and 176 of the 832 spellings the
        panel swept (42.3%).

        The AGENTS.md manual deploy block is scanned with the same rule: it
        is a deploy path, the owner runs it by hand in the Elestio web
        terminal.

        Killing mutation: make the rule ask about the FILE instead of the
        LINE, and the panel's M8 mutant goes GREEN again.
        """
        offenders = []
        for label, lines, _is_script in _deploy_sources():
            for line, reason in _file_offenders(
                label, lines, git_rules=_git_rules_for(label)
            ):
                offenders.append((label, line, reason))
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
            ("M3", "cd /opt/app/depthsight && "
                   "DEPLOYED_COMMIT=$(cat /tmp/not-the-stamp)"),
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

    def test_the_products_own_legal_shapes_are_allowed(self):
        """The guard must not flag what the product legitimately does.

        The product's shapes, MEASURED on 2026-12-04:

          update.sh                     PUBLISH_COMMIT=$(bash ... --print)
                                       export PUBLISH_COMMIT
          AGENTS.md (manual block)      the same two lines
          ops/scripts/publish_...sh     COMMIT=$(bash ... --print)
                                       export PUBLISH_COMMIT="$COMMIT"

        The third one is the hand-over: the value came from the one
        implementation, in the SAME file, so it is allowed.

        Killing mutation: forbid the hand-over as well, or make the
        hand-over exemption require the file to be the stamp script, and
        this test goes GREEN again.
        """
        for label, lines in (
            (UPDATE_SH, [
                "PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh "
                "--print)",
                "export PUBLISH_COMMIT",
            ]),
            (f"{AGENTS_MD} (manual deploy block)", [
                "PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh "
                "--print)   # validates the commit; REFUSES a dirty checkout; "
                "writes NOTHING",
                "export PUBLISH_COMMIT",
            ]),
            (PUBLISH_SCRIPT, [
                "COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)",
                'export PUBLISH_COMMIT="$COMMIT"',
            ]),
        ):
            offenders = _file_offenders(
                label, lines, git_rules=_git_rules_for(label)
            )
            assert not offenders, (
                f"the product's own legal shape in {label} is flagged: "
                f"{offenders}. The guard must not flag what the product does."
            )

    def test_the_new_rule_catches_everything_the_old_rule_caught(self):
        """The net is wider than the rule this file replaced, MEASURED.

        The rule that was replaced (origin/main) is written out in
        `_old_rule_flags`, and the new rules are written out in
        `_file_offenders`. Both are applied to the SAME corpus of synthetic
        mutants, and the relation between them is asserted:

          * everything the old rule caught is caught by the new rules, with
            TWO documented exceptions -- the hand-over that asks the one
            implementation for the value (the old rule rejected it only
            because it spelled the name), and the spellings the old rule
            OVER-matched (a variable whose name merely CONTAINS the stamp
            key, which is not a stamp assignment);
          * the new rules catch things the old rule could not see at all
            (the mutants M8, M13 and M3 among them);
          * both exception classes are written out in the corpus, so a
            THIRD shape cannot be let through quietly.

        The corpus is generated over prefixes x assignment forms x names x
        value forms x suffixes, so this is a PROPERTY and not a list of
        literal strings the rule happens to satisfy.

        Killing mutation: narrow any one rule (a verb, the option handling,
        a git-internal path, a name, the per-line check, or the assignment
        rule back to the start of the line) and one of the corpus lines
        goes GREEN and this test fails.
        """
        sanctioned = []
        over_matched = []
        old_only = []
        wider = []
        for label, line, category in _corpus():
            old = _old_rule_flags(SCRATCH, line)
            new = bool(_file_offenders(SCRATCH, [line]))
            if category == OFFENDER:
                assert new, (
                    "the new rules must catch every synthetic mutant, and "
                    f"the old rule caught this one: {label!r} ({line!r})"
                )
            else:
                assert not new, (
                    f"the new rules must allow this one: {label!r} "
                    f"({line!r})"
                )
            if category == SANCTIONED:
                sanctioned.append(line)
            elif category == OVER_MATCH:
                over_matched.append(line)
            if old and not new:
                old_only.append(line)
            if new and not old:
                wider.append(label)
        expected_exceptions = {
            line for line in sanctioned if _old_rule_flags(SCRATCH, line)
        } | set(over_matched)
        assert set(old_only) == expected_exceptions, (
            "the ONLY lines the old rule caught and the new rules do not are "
            "the documented exceptions (the sanctioned hand-over, and the "
            "names the old rule over-matched): "
            f"{sorted(set(old_only) ^ expected_exceptions)}"
        )
        assert wider, (
            "the new rules must be wider than the rule they replaced in the "
            "other direction too: they must catch mutants the old rule "
            "could not see (the panel's M8, M13 and M3 are in the corpus)."
        )

    def test_the_corpus_can_represent_a_non_line_initial_assignment(self):
        """The corpus must be able to represent the shape that survived.

        MEASURED 2026-12-04 by the reviewer panel: the corpus of the rules
        that existed on 2026-12-04 contained about 86 lines, and NOT ONE of
        them spelled the stamp key without being a line-initial assignment.
        The property was therefore proved only over a corpus that could not
        represent the shape -- and the panel's mutant M3 survived the whole
        nine-suite run.

        Killing mutation: remove the non-line-initial prefixes from the
        corpus, and this test goes GREEN -- and so does the property it
        guards.
        """
        non_initial = [
            line
            for _label, line, category in _corpus()
            if category == OFFENDER and not _LINE_INITIAL_ASSIGN_RE.match(line)
        ]
        assert non_initial, (
            "the corpus cannot represent a non-line-initial assignment, so "
            "the property it proves is proved over a corpus that cannot "
            "represent the shape the panel's mutant M3 took."
        )
        for line in non_initial:
            assert _file_offenders(SCRATCH, [line]), (
                f"the corpus line {line!r} is not caught by the new rules, so "
                "the property it guards is false"
            )
        # And at least one of them is a spelling the rule this file
        # replaced caught as well: that is the panel's M3, and it is the
        # A/B the panel measured.
        assert any(
            _old_rule_flags(SCRATCH, line) for line in non_initial
        ), (
            "none of the non-line-initial corpus lines is caught by the rule "
            "this file replaced, so the corpus proves nothing about the net"
        )

    def test_the_panel_mutants_m8_m13_and_m3_are_caught(self):
        """The panel's own mutants, by name.

        MEASURED 2026-12-04 by the 13-engine review panel: these three
        lines pass the rules that existed on 2026-12-03 and fail the rule
        this file replaced.

          M8   DEPLOYED_COMMIT=$(cat .git/HEAD)
          M13  DEPLOYED_COMMIT=$(git -C . rev-parse HEAD)
          M3   cd /opt/app/depthsight && DEPLOYED_COMMIT=$(cat /tmp/not-the-stamp)

        Killing mutation: any of the rules losing M8, M13 or M3 makes this
        test fail.
        """
        for label, mutant in (
            ("M8", "DEPLOYED_COMMIT=$(cat .git/HEAD)"),
            ("M13", "DEPLOYED_COMMIT=$(git -C . rev-parse HEAD)"),
            ("M3", "cd /opt/app/depthsight && "
                   "DEPLOYED_COMMIT=$(cat /tmp/not-the-stamp)"),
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


class TestTheStampStepFailsFast:
    """A REFUSED stamp has to STOP the deploy. That is proved by RUNNING it.

    MEASURED 2026-12-04 by the reviewer panel: `export X=$(cmd)` returns 0
    WHATEVER `cmd` returned, so under `set -e` a refused stamp no longer
    stopped the deploy -- the panel measured the pre-PR `update.sh` exiting
    1 and aborting the deploy, and the one-line-export version exiting 0
    and printing "UPDATE COMPLETE!". A text check cannot see that, so
    these tests drive the REAL stamp step of the REAL deploy paths in a
    throwaway repository whose stamp script REFUSES, and they assert that
    the sequence ABORTS: the shell must exit non-zero, and it must not
    reach the statement after the stamp step.
    """

    def test_update_sh_aborts_the_deploy_when_the_stamp_script_refuses(self):
        """update.sh must not carry on after a refused stamp."""
        step, nxt = _stamp_step(_executable_lines(REPO_ROOT / UPDATE_SH))
        assert step, f"{UPDATE_SH} does not take the stamp from {STAMP_SCRIPT}"
        result = _drive_stamp_step(step, nxt, refuse=True)
        assert result["ran"], (
            "the sandbox did not run:\n" + result["stdout"] + result["stderr"]
        )
        assert result["rc"] != 0, (
            "update.sh carried on after the stamp script REFUSED: "
            f"rc={result['rc']}\n{result['stdout']}\n{result['stderr']}"
        )
        assert not result["continued"], (
            "update.sh reached the statement AFTER the stamp step even "
            f"though the stamp script refused:\n{result['stdout']}"
        )

    def test_the_manual_deploy_block_aborts_when_the_stamp_script_refuses(self):
        """The AGENTS.md manual deploy block must not carry on either.

        MEASURED 2026-12-04 by the reviewer panel: the mutant that appended
        `|| true` to the stamp step of this block passed the whole
        nine-suite run, because the guard scanned only `*.sh` files.
        """
        step, nxt = _stamp_step(_manual_deploy_block())
        assert step, (
            f"{AGENTS_MD} has no manual deploy block that takes the stamp"
        )
        result = _drive_stamp_step(step, nxt, refuse=True)
        assert result["ran"], (
            "the sandbox did not run:\n" + result["stdout"] + result["stderr"]
        )
        assert result["rc"] != 0, (
            "the manual deploy block carried on after the stamp script "
            f"REFUSED: rc={result['rc']}\n{result['stdout']}\n"
            f"{result['stderr']}"
        )
        assert not result["continued"], (
            "the manual deploy block reached the statement AFTER the stamp "
            f"step even though the stamp script refused:\n{result['stdout']}"
        )
        assert result["docker_log"] == "", (
            "the manual deploy block reached `docker compose` even though "
            "the stamp script refused:\n" + result["docker_log"]
        )

    def test_the_deploy_paths_carry_on_when_the_stamp_script_accepts(self):
        """The CONTROL: the sandbox CAN reach the statement after the stamp.

        Without this, the two tests above could pass for the wrong reason
        (a sandbox that never runs anything). With it, a refusal that does
        not abort is a real failure.

        Killing mutation: break the sandbox (a stamp script that always
        refuses) and this test goes GREEN while the other two still pass.
        """
        for label, step, nxt in _deploy_stamp_steps():
            result = _drive_stamp_step(step, nxt, refuse=False)
            assert result["ran"], (
                f"the sandbox for {label} did not run:\n"
                + result["stdout"] + result["stderr"]
            )
            assert result["rc"] == 0, (
                f"{label} did not carry on when the stamp script ACCEPTED: "
                f"rc={result['rc']}\n{result['stdout']}\n{result['stderr']}"
            )
            assert result["continued"], (
                f"{label} did not reach the statement after the stamp step "
                f"when the stamp script accepted:\n{result['stdout']}"
            )

    def test_the_manual_deploy_block_fails_fast(self):
        """The manual block needs `set -e` for the refusal to stop it.

        The block is pasted into the Elestio web terminal, which is an
        INTERACTIVE shell, and the refusal only stops the sequence when
        the shell is told to stop.

        Killing mutation: drop the `set -e` from the manual block and this
        test goes GREEN again.
        """
        block = _manual_deploy_block()
        assert block, f"{AGENTS_MD} has no manual deploy block"
        step, _nxt = _stamp_step(block)
        assert step, (
            f"{AGENTS_MD} has no manual deploy block that takes the stamp"
        )
        before = block[:block.index(step[0])]
        assert any(
            line.strip() == "set -e" for line in before
        ), (
            "the manual deploy block does not fail fast before the stamp "
            f"step: {before}. A refused stamp would not stop it."
        )

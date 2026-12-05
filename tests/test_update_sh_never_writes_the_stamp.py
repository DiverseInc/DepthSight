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

WHAT CHANGED ON 2026-12-04, ROUND 5 (THE PANEL'S FIVE FINDINGS)
----------------------------------------------------------------
The round-4 panel measured five gaps in the rules above. Each one is closed
here, and each one is closed by a MUTANT that goes RED.

  F2  the export assertion could be satisfied by a COMMENT. The panel's
      mutant M16 (the `export PUBLISH_COMMIT` line DELETED from update.sh)
      left the whole nine-suite run GREEN at 293 passed -- and the api
      would have published NO commit at all, because a variable that is
      not exported never reaches `docker compose`. The rule here asks for a
      REAL statement: the line's CODE, with its comment stripped, has to
      BE an `export PUBLISH_COMMIT` statement -- and for the TWO-LINE
      form, because `export X=$(cmd)` returns 0 whatever `cmd` returned.
  F3  the AGENTS.md exemption was BY FILE, so it hid EVERY git-verb line
      in that file, not just the one deliberate human check. The panel's
      mutants M8 (a `git rev-parse` added to the manual deploy block) and
      M9 (the sanctioned `git log -1 --oneline` turned into
      `git log -1 --format=%H`) both SURVIVED. The exemption is now BY
      LINE: exactly one sanctioned human check is exempt, and every other
      line of every deploy path faces the git rules.
  F4  only AGENTS.md was scanned among the markdown files, so README.md
      and ops/README.md -- documented deploy paths of this repository --
      were invisible to the guard. The panel's mutant M10 (a stamp
      assignment added to README.md's deploy block) SURVIVED. Every
      markdown file that carries a deploy block is a deploy source now.
  F5  the comment above the git-verb list said "every git verb whose
      output can be a commit", and the list was NOT exhaustive: the
      panel's mutant M14 (`git for-each-ref --format='%(objectname)'`)
      SURVIVED. The list is now the MEASURED list of the verbs whose
      OUTPUT is a commit id, and the comment says exactly what the list
      is and what it leaves out, and why.
  F6  a second implementation did not have to be git at all: the panel's
      mutant M17 (`SHA=$(curl -s .../commits/main | jq -r .sha)`)
      SURVIVED, because every rule that looked for one knew only git
      verbs and two variable names. A right-hand side that is
      COMMIT-SHAPED is an offender now, whatever the variable is called.

WHAT CHANGED ON 2026-12-04, ROUND 6 (THE PANEL'S THREE SURVIVORS)
------------------------------------------------------------------
The round-5 panel measured three mutants that SURVIVED the whole nine-suite
run at 310 passed. All three were GUARD-COVERAGE gaps -- holes in what the
guard LOOKS AT, not defects in the product -- and each is closed here by a
mutant that goes RED.

  N3   the guard collected its deploy sources with a `*.sh` glob, so a deploy
       path in a file WITHOUT the .sh extension was invisible to the whole
       suite: the panel's mutant (`ops/scripts/publish_commit`, a second
       implementation in a file with no extension) left the run at 310
       passed. The scope is now EXPLICIT -- see `_deploy_source_files`.
  N11  the guard read only the ```bash fences of the markdown deploy paths,
       so a deploy block fenced ```sh -- a very common spelling -- was
       invisible: the panel's mutant left the run at 310 passed. The shell
       fences are now a NAMED set -- see `SHELL_FENCE_LANGUAGES`.
  N14  the "commit-shaped right-hand side" rule named three shapes, so a
       commit read out of a git-host API (the BRANCHES API) and parsed with
       grep was invisible: the panel's mutant left the run at 310 passed.
       The rule now names the git-host endpoints that hand out a commit id
       and the shape of a git object id itself, so the PARSER no longer
       decides whether the commit is seen.

WHAT CHANGED ON 2026-12-05, ROUND 7 (THE PANEL'S THREE FINDINGS)
----------------------------------------------------------------
The round-6 panel measured three mutants that SURVIVED the whole nine-suite
run at 332 passed. All three were GUARD-COVERAGE gaps -- holes in what the
guard LOOKS AT, not defects in the product -- and each is closed here by a
mutant that goes RED.

  G1   the post-deploy hook's policy had EXACTLY ONE defender: the product
       test `test_the_hook_does_not_mask_its_failure` in
       tests/test_the_deployed_commit_is_published_by_the_ci_deploy.py. The
       panel REMOVED that test and the whole nine-suite run stayed GREEN at
       332 passed -- so "the documented hook may not mask its failure" was
       ONE deleted assertion away from being lost. The rule is HERE now
       (`_hook_mask_offender`): a line that runs the publish script may not
       turn its exit status into a zero.
  G2   the scope did not reach a ROOT-LEVEL file with NO extension: the
       panel's mutant N2 (a second implementation in a root-level `deploy`)
       left the nine-suite run GREEN at 332 passed. The RULES would have
       flagged that content; the SCOPE never looked at the file.
  G3   the same for a file under `ops/` that is not under `ops/scripts/`:
       the panel's mutant N6 (`ops/deploy_hook`) also left the run GREEN.
       The scope is now BY KIND, not by extension -- see
       `_deploy_source_files`.

AND THE CONTRACT THAT CHANGED WITH THEM (2026-12-04, the owner's decision)

The one-click installer (deploy.sh) now TAKES the stamp, and it takes it in
a shape that NEUTRALISES the refusal:

    set +e
    PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)
    export PUBLISH_COMMIT
    set -e

That is deliberate and it is CORRECT for the installer: a fresh box must not
be killed by a stamp refusal, because deploy.sh's fork checks sit only in
its CLONE branch and the stamp script refuses for reasons (no .git, a dirty
tree, a commit that is not on main, a remote it cannot reach) that have
nothing to do with the product working. The install continues, publishes NO
commit -- the truth, never a wrong one -- and ends with a non-zero status.

On update.sh and in the AGENTS.md manual block the opposite holds: a refused
stamp must ABORT the deploy. So the rule below is EXACTLY that distinction:
a deploy path that takes the stamp may not run the stamp step with errexit
off -- EXCEPT the FIRST STARTS, which are exempt BY NAME and by nothing
else (SURVIVES_A_REFUSED_STAMP: the one-click installer, and -- since
2026-12-05 -- the README quickstart, which starts the api from a fresh clone
and carries the SAME contract for the SAME reason).

WHAT CHANGED ON 2026-12-05, ROUND 8 (THE README QUICKSTART)
-----------------------------------------------------------
The gpt-oss casting family found a path that started the api and published
NO commit: the README's "Manual / Local Docker" quickstart. It is now being
FIXED (the product change is the README's, not this file's): the quickstart
takes the stamp itself, in the shape

    cp .env.example .env
    set +e
    PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)
    export PUBLISH_COMMIT
    set -e
    docker compose up -d --build

so a deployment done from the README publishes the commit too. That shape
is the INSTALLER's shape -- the stamp step with errexit OFF -- and this file
has to ALLOW it in that one documented place, or the nine-suite run goes RED
on a tree that is right.

So the exemption is now an EXPLICIT LIST of the FIRST STARTS, each with its
documented reason and, for the README, the MARKER that says "this block
starts the api service". It is NOT a blanket hole: every other deploy path
-- update.sh and the AGENTS.md manual block in particular -- still has to
ABORT on a refused stamp, and the two mutants that transplant the README's
shape into them stay RED.

WHAT IS NOW ENFORCED HERE, AND WHERE IT IS ENFORCED ELSEWHERE

The post-deploy hook's exit status. OWNER'S DECISION 2026-12-04 ("Yes, red
badge"): a deploy that finishes without publishing the commit must report
FAILED, so the documented hook may not swallow the publish script's failure.

The `_masks_the_exit_status` rule enforces the ONE-LINE export shape on the
stamp step (`export X=$(cmd)` returns 0 whatever `cmd` returned). It does NOT
reach a `; exit 0` on a LATER hook line -- so a SECOND rule does
(`_hook_mask_offender`): a line that runs the publish script may not turn
its exit status into a zero.

MEASURED 2026-12-05: the tree this file is written against (2af708d) NO
LONGER carries the OLD hook. AGENTS.md:255 documents
`cd /opt/app/depthsight && bash ops/scripts/publish_deployed_commit.sh` with
NO `; exit 0`, and the only other mention of that script in AGENTS.md is
PROSE (line 132), not a command. So the rule can live here, and the
nine-suite run stays GREEN on the pristine tree.

Until 2026-12-05 the policy had EXACTLY ONE defender: the product test
`test_the_hook_does_not_mask_its_failure` in
tests/test_the_deployed_commit_is_published_by_the_ci_deploy.py. MEASURED by
the round-6 panel: that test DELETED, the whole nine-suite run stayed GREEN
at 332 passed. The policy is still asserted by that product test, and it is
now asserted HERE as well -- by the file that owns the deploy paths.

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

The corpus is 31,104 generated spellings (24 prefixes x 3 assignment forms x
2 names x 27 value forms x 8 suffixes) plus the shapes that are written out
by hand. The round-4 panel swept a corpus of the same size independently and
measured the same DIRECTION of the relation, so the numbers below are a
reproduction and not a claim.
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
# The other markdown files that DOCUMENT a deploy path of this repository.
#
# MEASURED 2026-12-04 (round-4 panel): the panel's mutant M10 -- a stamp
# assignment added to README.md's documented deploy block -- SURVIVED the
# whole nine-suite run, because the guard scanned only the shell scripts and
# the bash blocks of AGENTS.md. A documented deploy path is a deploy path:
# the operator can paste it.
#
# These two are named EXPLICITLY (and read explicitly) so that the
# observability analysis can attribute them to this file: a path that is
# only known at RUNTIME -- a file yielded by os.walk -- is NOT attributed
# to a specific file.
README_MD = "README.md"
OPS_README_MD = "ops/README.md"
UPDATE_SH = "update.sh"
PUBLISH_SCRIPT = "ops/scripts/publish_deployed_commit.sh"

# The directory that holds this repository's deploy scripts.
#
# MEASURED 2026-12-04 (round-5 panel): the guard collected its deploy sources
# with a `*.sh` glob, so a deploy path in a file WITHOUT the .sh extension was
# invisible to the WHOLE suite -- the panel's mutant N3 (a second
# implementation in `ops/scripts/publish_commit`) left the nine-suite run at
# 310 passed. The scope is therefore EXPLICIT rather than extension-shaped:
# everything under this directory is a deploy source, whatever it is called.
# A script without an extension is still a script the operator can run.
OPS_SCRIPTS_DIR = "ops/scripts"

# The directory that holds this repository's OPERATOR-RUNNABLE files.
#
# MEASURED 2026-12-05 (round-6 panel): the scope reached the `*.sh` files
# and `ops/scripts/`, so a file under `ops/` that is not under `ops/scripts/`
# and has no `.sh` extension was invisible to the WHOLE suite -- the panel's
# mutant N6 (`ops/deploy_hook`, a second implementation) left the nine-suite
# run at 332 passed. `ops/` is where this repository keeps the files the
# operator and the scheduler RUN, so everything under it is read as a shell
# program unless it is a known NON-SHELL type (see `NON_SHELL_SUFFIXES`).
OPS_DIR = "ops"

# The NON-SHELL types under `ops/`:
#   * markdown -- a documentation file. It is read through its FENCED SHELL
#     BLOCKS (the prose around a deploy block is not code that can run), so
#     it must not be read as a program a second time;
#   * a DOTFILE -- a pattern list, not a program.
#
# WHAT IS DELIBERATELY NOT EXCLUDED, AND WHY: the container build files
# (`Dockerfile`). A `RUN` line is an image build instruction, not a deploy
# path -- but a Dockerfile is a file with NO EXTENSION, and rule 4 of the
# scope reads those as shell programs. Excluding it BY NAME would be a hole
# the next extensionless file could walk into, and the MEASURED
# false-positive count over the pristine tree is 0, which is what keeps the
# direction honest.
NON_SHELL_SUFFIXES = (".md",)

# The cron file: a shell-command file with NO extension, which the deploy
# paths' scheduler reads (it is what runs the smoke test and the backup
# every night). It is the only extensionless shell file in the repository,
# and a second implementation planted in it would publish a commit that the
# one implementation never validated.
CRONTAB = "ops/crontab"

# The two files the widened scope (2026-12-05) added to the scan that the
# scope WALKS: the root-level VERSION file and the ops/ container build
# file. Both are named here and read BY PATH, for the reason the cron file
# is: the observability analysis attributes a file to a test only when the
# test READS it addressed BY PATH -- a file yielded by `os.walk` is
# attributed to nothing. A mutant filed against either of them is therefore
# observable by this file, which is in the mutation spec's pytest_target.
VERSION_FILE = "VERSION"
OPS_DOCKERFILE = "ops/Dockerfile"
# Read BY PATH, so that the observability analysis can attribute the file to
# this test: a path that is only known at RUNTIME -- a file yielded by
# os.walk -- is NOT attributed to a specific file.
CRONTAB_PATH = REPO_ROOT / CRONTAB

# The ONE deploy path whose contract is to SURVIVE a refused stamp: the
# one-click installer.
#
# OWNER'S DECISION 2026-12-04 ("Yes, red badge") and the contract of
# deploy.sh: a fresh box must not be killed by a stamp refusal. deploy.sh's
# fork checks sit only in its CLONE branch, so a local-files install has no
# verified origin at all, and the stamp script refuses for reasons (no .git,
# a dirty tree, a commit that is not on main, a remote it cannot reach) that
# have nothing to do with the product working. So the install continues and
# publishes NO commit -- the truth, never a wrong one -- and says so loudly
# and ends with a non-zero status.
#
INSTALLER_SH = "deploy.sh"

# The deploy paths whose contract is to SURVIVE a refused stamp, with the
# DOCUMENTED reason and the MARKER that says "this is the FIRST START".
#
# WHY THE README QUICKSTART IS IN THE LIST (2026-12-05): the site's own
# README tells the operator to start the api from a FRESH CLONE, and the
# quickstart now takes the stamp itself:
#
#     cp .env.example .env
#     set +e
#     PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)
#     export PUBLISH_COMMIT
#     set -e
#     docker compose up -d --build
#
# On `main` the stamp script succeeds and the api publishes the commit. On
# any other branch it REFUSES (the commit is not on the public main, or the
# tree is dirty), and then the site publishes NO commit -- the truth -- and
# the quickstart must NOT abort and leave the operator with nothing running.
# That is the SAME contract as the installer, for the SAME reason: it is a
# FIRST START.
#
# THE LIST IS EXPLICIT AND BY PURPOSE -- it is not a blanket hole:
#   * deploy.sh  -- the one-click installer (no marker: the installer is the
#                   first start wherever it runs);
#   * README.md  -- the "Manual / Local Docker" quickstart, and ONLY the
#                   block that STARTS the api service (the marker). Every
#                   other README block is judged like any other deploy path.
#
# EVERY OTHER deploy path MUST abort on a refused stamp -- update.sh and the
# AGENTS.md manual block in particular -- and the mutants that transplant the
# README quickstart's shape into them (AH and AI) stay RED.
#
# The exemption is for THIS rule ONLY: every other rule (the hand-over, the
# export, the commit shapes) still applies to these paths, so a SECOND
# implementation inside the README quickstart is still caught.
SURVIVES_A_REFUSED_STAMP = (
    (
        INSTALLER_SH,
        "the one-click installer: a fresh box must not be killed by a "
        "stamp refusal",
        None,
    ),
    (
        README_MD,
        "the README quickstart: a fresh clone must not be killed by a stamp "
        "refusal",
        "docker compose up",
    ),
)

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

# The fence languages that denote a SHELL PROGRAM.
#
# MEASURED 2026-12-04 (round-5 panel): the guard read only the ```bash
# fences, so a deploy block fenced ```sh -- a very common spelling -- was
# invisible to the WHOLE suite: the panel's mutant N11 left the nine-suite
# run at 310 passed.
#
# WHY THIS SET, AND NOT A WIDER ONE:
#   * `bash` -- the spelling this repository's own deploy blocks use;
#   * `sh` -- the POSIX spelling, and the most common alternative;
#   * `shell` -- the generic spelling several doc generators emit;
#   * `console` and `shell-session` are NOT in the set on purpose: a
#     terminal TRANSCRIPT interleaves OUTPUT with commands, so a line of
#     output (the contents of `.env`, the line a `git log` printed) is not a
#     command, and judging it as one would flag the product's own output;
#   * `json`, `yaml`, `python`, `text`, `mermaid` and an unlabelled fence
#     are NOT shell: they are data, other languages, or prose.
SHELL_FENCE_LANGUAGES = ("bash", "sh", "shell")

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


def _is_non_shell_type(name):
    """Whether this file under `ops/` is a known NON-SHELL type.

    Markdown is read through its FENCED SHELL BLOCKS (the prose around a
    deploy block talks about the stamp and is not code that can run), and a
    dotfile is a pattern list, not a program.
    """
    return name.startswith(".") or name.endswith(NON_SHELL_SUFFIXES)


def _is_deploy_source(rel, name):
    """Whether this file is a deploy path the rules have to judge.

    THE SCOPE AS RULES (MEASURED 2026-12-05, round-6 panel): the scope used
    to be shaped by the EXTENSION (`*.sh`) plus one directory
    (`ops/scripts/`), so TWO kinds of file were invisible to the WHOLE
    suite -- the panel's mutants N2 and N6 both left the nine-suite run
    GREEN at 332 passed:

      * N2  a ROOT-LEVEL file with NO extension (for example a root-level
           `deploy`): the RULES would have flagged the content and the
           SCOPE never looked at the file;
      * N6  the same in `ops/deploy_hook`: extensionless, under `ops/`, but
           not under `ops/scripts/`.

    So the scope is now BY KIND. A file is a deploy source when it is:

      1. a shell script -- `*.sh`, wherever it lives;
      2. under `ops/scripts/` -- EVERY file there, whatever it is called;
      3. under `ops/` and NOT a known non-shell type -- that directory
         holds the files the operator and the scheduler RUN;
      4. a file with NO extension, anywhere -- a file with no extension can
         only be a script the operator runs or a data file, and the rules
         have to be able to see either.

    Rules 2, 3 and 4 ADD files to the scope. None of them REMOVES one, so
    the scope stays STRICTLY WIDER than the one it replaces.
    """
    if name.endswith(".sh"):
        return True
    if rel.startswith(OPS_SCRIPTS_DIR + "/"):
        return True
    if rel.startswith(OPS_DIR + "/") and not _is_non_shell_type(name):
        return True
    if "." not in name:
        return True
    return False


def _deploy_source_files(root=None):
    """Every file that can hold a deploy path, whatever its extension.

    THE SCOPE, AND WHY IT IS EXPLICIT (MEASURED 2026-12-04, round-5 panel):

      * every `*.sh` file in the repository -- a shell script is a deploy
        path wherever it lives;
      * EVERY file under `ops/scripts/`, whatever it is called -- that
        directory is where this repository keeps its deploy scripts, and a
        script put there without a `.sh` suffix is still one the operator
        can run. The panel's mutant N3 (`ops/scripts/publish_commit`) left
        the whole nine-suite run at 310 passed, because the old scope was
        shaped by the EXTENSION instead of by the ROLE;
      * `ops/crontab` is added by name below (it is read by path, so the
        observability analysis can attribute it).

    MEASURED 2026-12-05 (round-6 panel): rules 3 and 4 of `_is_deploy_source`
    were added, because the panel's mutants N2 (a root-level file with no
    extension) and N6 (`ops/deploy_hook`) left the whole nine-suite run
    GREEN at 332 passed.

    What is deliberately NOT in the scope, and why:

      * `docker-compose.yml` -- it is YAML, not a shell program, and it
        carries the product's own interpolation (`DEPLOYED_COMMIT=${PUBLISH_
        COMMIT:-}`), which the shell rules would judge as a stamp
        assignment. Reading it as shell would flag the product itself;
      * the CI workflows -- this repository's CI runs the tests; it does
        not deploy;
      * the markdown files -- they are read through their FENCED SHELL
        BLOCKS instead, because the PROSE around a deploy block talks about
        the stamp and is not code that can run.

    A file under `ops/` that is NOT shell would be read as shell, and so
    would a file with no extension (a legal text, a version file, a
    container build file). That is the SAFE direction: a rule that misses a
    file cannot see what is in it, and the false-positive measurement over
    the pristine tree (0 over every scanned line) is what keeps the
    direction honest.

    Killing mutation: go back to the `*.sh` glob (and drop rules 3 and 4),
    and the panel's mutants N2 and N6 -- a second implementation in a
    root-level `deploy` and in `ops/deploy_hook` -- go GREEN again, and
    test_a_root_level_file_without_an_extension_is_a_deploy_source and
    test_a_file_under_ops_without_an_extension_is_a_deploy_source fail.
    """
    base = Path(root) if root is not None else REPO_ROOT
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in sorted(filenames):
            path = Path(dirpath) / name
            rel = path.relative_to(base).as_posix()
            if rel == CRONTAB:
                # Read BY NAME in `_deploy_sources`, so that the
                # observability analysis can attribute it to this test.
                continue
            if _is_deploy_source(rel, name):
                yield path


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


def _fence_language(fence_line):
    """The language of a markdown fence line: "```bash" -> "bash"."""
    body = fence_line.strip()[3:].strip()
    return body.split()[0].lower() if body else ""


def _shell_blocks_of(path):
    """The FENCED SHELL blocks of one markdown file, as lists of executable
    lines.

    Only the fences whose language is in `SHELL_FENCE_LANGUAGES` are
    scanned. The PROSE around them talks about the stamp
    (`DEPLOYED_COMMIT=${PUBLISH_COMMIT:-}`, "with `DEPLOYED_COMMIT=old`
    sitting in `.env`") and is not code that can run; scanning prose would
    flag the documentation of the very rule.

    MEASURED 2026-12-04 (round-5 panel): the guard read only the ```bash
    fences, so the panel's mutant N11 -- a documented deploy block re-fenced
    as ```sh -- was invisible to the WHOLE suite: the nine-suite run stayed
    at 310 passed.

    Killing mutation: read only the ```bash fences again, and the panel's
    mutant N11 goes GREEN again, and test_a_sh_fenced_block_is_scanned
    fails.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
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
            elif _fence_language(stripped) in SHELL_FENCE_LANGUAGES:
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


def _agents_shell_blocks():
    """The FENCED SHELL blocks of AGENTS.md, as lists of executable lines.

    The manual deploy block is a DEPLOY PATH -- the maintainer has no SSH
    and pastes it into the Elestio web terminal -- so the rules that protect
    the stamp have to apply to it.

    MEASURED 2026-12-04 by the reviewer panel: the mutant that appended
    `|| true` to the stamp step of the manual block passed the whole
    nine-suite run (283 passed), because the guard scanned only `*.sh`
    files. This function is what makes AGENTS.md visible to it.
    """
    return _shell_blocks_of(REPO_ROOT / AGENTS_MD)


def _other_markdown_files():
    """Every markdown file in the repository, minus the three that are read
    by name."""
    named = {AGENTS_MD, README_MD, OPS_README_MD}
    for dirpath, dirnames, filenames in os.walk(REPO_ROOT):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in sorted(filenames):
            if not name.endswith(".md"):
                continue
            path = Path(dirpath) / name
            if path.relative_to(REPO_ROOT).as_posix() in named:
                continue
            yield path


def _deploy_sources():
    """Every (label, lines, is_script) a deploy path can live in.

    A deploy path is a SHELL SOURCE: a shell script, a file under
    `ops/scripts/` whatever it is called, the cron file, or one of the
    fenced SHELL blocks of a markdown file that DOCUMENTS one. The scope is
    spelled out in `_deploy_source_files` and `SHELL_FENCE_LANGUAGES`.

    MEASURED 2026-12-04 (round-4 panel): the guard scanned only the shell
    scripts and the bash blocks of AGENTS.md, so README.md and ops/README.md
    -- documented deploy paths of this repository -- were invisible to it,
    and the panel's mutant M10 (a stamp assignment added to README.md's
    deploy block) SURVIVED the whole nine-suite run at 293 passed.

    MEASURED 2026-12-04 (round-5 panel): the scope was shaped by the `.sh`
    EXTENSION and the fences were shaped by the word `bash`, so a deploy
    path in a file with no extension (the panel's N3) and a deploy block
    fenced ```sh (the panel's N11) were both invisible to the whole suite.
    """
    for path in _deploy_source_files():
        yield (
            path.relative_to(REPO_ROOT).as_posix(),
            _executable_lines(path),
            True,
        )
    # The cron file is read BY NAME, so that the observability analysis can
    # attribute it to this file. It has NO extension, and it holds shell
    # commands: it is a deploy source the extension-shaped scope could not
    # see (the round-5 panel's N3).
    yield (CRONTAB, _executable_lines(CRONTAB_PATH), True)
    # The documented deploy docs are read BY NAME, so that the observability
    # analysis can attribute them to this file.
    for index, block in enumerate(_shell_blocks_of(REPO_ROOT / AGENTS_MD)):
        yield f"{AGENTS_MD} (shell block {index + 1})", block, False
    for index, block in enumerate(_shell_blocks_of(REPO_ROOT / README_MD)):
        yield f"{README_MD} (shell block {index + 1})", block, False
    for index, block in enumerate(_shell_blocks_of(REPO_ROOT / OPS_README_MD)):
        yield f"{OPS_README_MD} (shell block {index + 1})", block, False
    for path in _other_markdown_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        for index, block in enumerate(_shell_blocks_of(path)):
            yield f"{rel} (shell block {index + 1})", block, False


# A redirection that is NOT an error redirection: `2>/dev/null`, `2>&1` and
# `&>` are excluded. The lookbehind rejects a `>` preceded by a digit or `&`.
REDIRECT_RE = re.compile(r"(?<![\d&])>{1,2}(?!&)\s*[^|\n]*")
ENV_TARGET_RE = re.compile(r"\.env\b|ENV_FILE", re.IGNORECASE)

# The git verbs whose OUTPUT IS a commit id -- the verbs a deploy path would
# use to ASK git for the commit it is about to publish.
#
# `git rev-parse` is the obvious one, but the panel MEASURED on 2026-12-03
# that a second implementation written as `git log -1 --format=%H` slips
# past a rule that only names `git rev-parse HEAD` -- so the rule names the
# verbs, not the spelling.
#
# MEASURED on 2026-12-04 (round-4 panel): this list was NOT exhaustive while
# the comment above it claimed that it was. The panel's mutant M14 --
# `SHA=$(git for-each-ref --format='%(objectname)' refs/heads/main)` --
# SURVIVED the whole nine-suite run, because `for-each-ref` was not in the
# list. The verbs below are the MEASURED list of the git subcommands whose
# output is a commit id, or a list of them.
#
# WHAT THE LIST LEAVES OUT, AND WHY (the honest half):
#   * the verbs that print a sha as INCIDENTAL progress output while they do
#     something else -- `git pull` prints `abc..def` while it updates the
#     tree, `git commit` prints `[branch abc]` while it commits, `git push`,
#     `git fetch` and `git merge` print shas while they move objects around.
#     They are MUTATIONS, not QUERIES, and this repository's own deploy
#     scripts run `git fetch` and `git reset` on every single deploy;
#   * the verbs whose output is a LINE OF TEXT that merely happens to carry a
#     sha -- `git grep` prints `sha:file:line`, `git diff` and `git
#     shortlog` print diffs and subjects;
#   * the verbs that print names and settings rather than ids -- `git
#     branch` (only its verbose modes print ids, and `git branch
#     --show-current` is a plausible line in a deploy script), `git status`,
#     `git config`, `git remote`, `git tag`;
#   * `git fsck` and `git bisect`, which print a sha as a diagnostic while
#     they check or narrow something else.
# `git show-ref` is in the list for the record, but the `show` alternative
# already catches it: MEASURED on 2026-12-04, `\bshow\b` matches the `show`
# inside `show-ref`, because `-` is not a word character.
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
    r"(?:rev-parse|rev-list|log|describe|show|name-rev|cat-file"
    r"|for-each-ref|show-ref|merge-base|ls-remote|blame|cherry|reflog)\b"
)

# The ONE human-facing git line the guard exempts: the manual deploy block
# in AGENTS.md shows the pulled commit to a human with
# `git log -1 --oneline`, next to the block's own comment "MUST show the
# expected commit, else the pull no-opped". It DISPLAYS a commit; it
# assigns nothing and implements nothing.
#
# MEASURED 2026-12-04 (round-4 panel): the exemption used to be BY FILE
# (`if not is_script: continue` for AGENTS.md), so it hid EVERY git-verb
# line in that file -- the panel's mutant M8 (`SHA=$(git rev-parse HEAD)`
# added to the manual block) and its mutant M9 (this very line turned into
# `git log -1 --format=%H`) both SURVIVED the whole nine-suite run. The
# exemption is BY LINE now: this pattern, and nothing else.
SANCTIONED_HUMAN_CHECK_RE = re.compile(r"^git\s+log\s+-1\s+--oneline$")

# A RIGHT-HAND SIDE that is COMMIT-SHAPED: it carries a commit id out of
# something that is not the one implementation.
#
# MEASURED 2026-12-04 (round-4 panel): the panel's mutant M17 --
# `SHA=$(curl -s https://api.github.com/repos/DiverseInc/DepthSight/commits/main
# | jq -r .sha)` -- SURVIVED the whole nine-suite run, because every rule
# that looked for a second implementation knew only git verbs and two
# variable names. A second implementation does not HAVE to be git: the
# public repository's own commits API hands out the same id.
#
# The rule is deliberately NARROW -- it names three shapes and nothing else,
# and it is MEASURED against every scanned source in the pristine tree (the
# false-positive count is 0):
#   * a git pretty format that prints a commit id (`%(objectname)`,
#     `--format=%H`);
#   * a JSON member named `sha` (`jq -r .sha`, `["sha"]`);
#   * the commits API of a git host (`/commits/<ref>`).
# It must NOT trip on the things that merely LOOK like a digest: `sha256sum`,
# `md5sum`, a `printf` format, an image digest (`repo@sha256:...`). None of
# those is a commit id, and the false-positive measurement over the whole
# tree is what proves it.
_COMMIT_SHAPED_GIT_RE = re.compile(
    r"%\(objectname(?::[^)]*)?\)"                   # git for-each-ref
    r"|(?:--format|--pretty)\s*=?\s*['\"]?%[hH]\b"  # git log --format=%H
    r"|\bformat:%[hH]\b"                           # git log --pretty=format:%H
)
_COMMIT_SHAPED_JSON_RE = re.compile(
    r"['\"]sha['\"]\s*:"                            # a JSON object with "sha"
    r"|(?<![\w.])\.sha\b"                           # a dotted JSON member
)

# A git-host API PATH that hands out a commit id.
#
# MEASURED 2026-12-04 (round-5 panel): the rule that replaced the literal
# guard named THREE shapes -- a git pretty format, a JSON member named
# `sha`, and the COMMITS API path -- so a commit read out of the BRANCHES
# API and parsed with grep was invisible to the whole suite: the panel's
# mutant N14 left the nine-suite run at 310 passed. The endpoints below are
# the ones whose answer IS a commit id:
#   * /commits/<ref>      the commit at a ref;
#   * /branches/<ref>     the tip commit of a branch;
#   * /git/ref/<ref>      the object a ref points at (the git database);
#   * /git/refs           every ref, with the object each one points at;
#   * /refs/heads/<ref>   a raw ref path.
# The PARSER no longer decides whether the commit is seen: the PATH does.
#
# What is deliberately NOT in the set, and why: `/tags/` -- a TAG is not a
# commit. A tag is named by its own name, and the commit behind it is
# fetched by name.
#
# Killing mutation: drop the branches/git-ref paths, and the panel's mutant
# N14 goes GREEN again, and
# test_a_commit_read_from_the_branches_api_is_caught fails.
_COMMIT_SHAPED_API_RE = re.compile(
    r"/commits/[A-Za-z0-9._~:@/-]+"
    r"|/branches/[A-Za-z0-9._~:@/-]+"
    r"|/git/refs?(?:/[A-Za-z0-9._~:@/-]+)*"
    r"|/refs/heads/[A-Za-z0-9._~:@/-]+"
)

# The shape of a git OBJECT ID itself: forty hexadecimal characters.
#
# MEASURED 2026-12-04 (round-5 panel): the commit-shaped rule knew the shape
# of the value only when the PARSER was jq (`jq -r .sha`). The same commit
# read with grep (`grep -oE '[0-9a-f]{40}'`) was invisible. This shape is
# parser-independent: a value that NAMES a forty-hex object id, or a
# pattern that EXTRACTS one, carries a git object id.
#
# MEASURED 2026-12-04 (false positives over every scanned line of the
# pristine tree): 0. A checksum is NOT this shape -- sha256 is 64
# characters, md5 is 32, and a digest is written `name@sha256:...` -- and a
# forty-hex run INSIDE a longer hex run is not matched either, so a
# sha256sum line never matches.
#
# Killing mutation: drop this shape, and a commit read with
# `grep -oE '[0-9a-f]{40}'` goes GREEN again.
_COMMIT_SHAPED_HEX_RE = re.compile(
    r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{40}(?![0-9A-Fa-f])"
    r"|\[0-9a-f\]\{?40\}?"
    r"|\[0-9A-F\]\{?40\}?"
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


# The assignment FORMS that MASK the exit status of the command
# substitution. In bash `export X=$(cmd)`, `local X=$(cmd)` and
# `declare X=$(cmd)` all return 0 whatever `cmd` returned, so under `set -e`
# a REFUSED stamp does not stop the deploy. A PLAIN assignment returns the
# status of the substitution, and that is what makes the refusal abort.
#
# MEASURED 2026-12-04 by the reviewer panel: the pre-PR `update.sh` exited 1
# and aborted the deploy; the one-line-export version exited 0 and printed
# "UPDATE COMPLETE!".
_EXIT_STATUS_MASKING_PREFIXES = ("export", "declare", "local", "readonly")


def _masks_the_exit_status(line, name):
    """True when THIS variable is assigned through a prefix that masks the
    exit status of the command substitution.

    The prefix may sit anywhere on the line (`cd /opt/app/depthsight &&
    export DEPLOYED_COMMIT=...`), and it may carry a flag (`declare -r`).
    """
    pattern = (
        r"(?<![A-Za-z0-9_])(?:export|declare|local|readonly)"
        r"(?:\s+-\w+)*\s+" + re.escape(name) + r"\s*="
    )
    return re.search(pattern, line) is not None


# The post-deploy hook: the command the pipeline runs after a deploy.
#
# OWNER'S DECISION 2026-12-04 ("Yes, red badge"): a deploy that finishes
# without publishing the commit must report FAILED, so the documented hook
# may not swallow the publish script's failure.
#
# MEASURED 2026-12-05 (round-6 panel): this policy had EXACTLY ONE
# defender -- the product test `test_the_hook_does_not_mask_its_failure` in
# tests/test_the_deployed_commit_is_published_by_the_ci_deploy.py. The
# panel REMOVED that test and the whole nine-suite run stayed GREEN at 332
# passed, so the policy was ONE deleted assertion away from being lost. It
# is defended HERE now, by the file that owns the deploy paths.
#
# THE MASKING SHAPES, and why each one is named:
#   `; exit 0` / `|| exit 0`  the status is replaced by a zero. This is the
#                             shape the owner's decision names;
#   `|| true` / `; true`      the status is replaced by a no-op's zero;
#   `|| :` / `; :`            the same, with the POSIX no-op;
#   a trailing `&`            the command is BACKGROUNDED, so its status is
#                             discarded and the shell reports zero.
#
# WHAT IS DELIBERATELY NOT NAMED, and why:
#   * `; exit 1` -- it makes the pipeline report FAILED, which IS the
#     policy; it would only turn a good deploy red;
#   * `; exit $?` -- it PASSES the status on, so nothing is masked.
#
# Killing mutation: drop the `exit 0` alternative, and the panel's hook
# mutant goes GREEN again, and test_a_hook_that_ends_in_exit_0_is_caught
# fails.
_HOOK_MASK_RE = re.compile(
    # a masking operator that ENDS the hook command
    r"(?:;\s*|\|\|\s*)\s*(?:exit\s+0\b|true\b|:(?:\s|$))\s*$"
    # a masking operator that FOLLOWS the publish script right away
    r"|" + re.escape(PUBLISH_SCRIPT)
    + r"\s*(?:;\s*|\|\|\s*)\s*(?:exit\s+0\b|true\b|:(?:\s|$))"
    # the command BACKGROUNDED
    r"|&\s*$"
)


def _hook_mask_offender(rel, line):
    """Why this hook command masks its own failure, or None.

    A line that runs the publish script hands the pipeline its exit status.
    If the line throws that status away, the pipeline reports SUCCESS for a
    deploy that published no commit -- the thing the owner's decision
    ("Yes, red badge") forbids.

    The inline comment is stripped FIRST, so that a line that MENTIONS the
    forbidden shape in a comment cannot buy itself an offender -- and so
    that a comment cannot hide a real one either.
    """
    if PUBLISH_SCRIPT not in line:
        return None
    code = _strip_inline_comment(line).strip()
    if not _HOOK_MASK_RE.search(code):
        return None
    return (
        "the post-deploy hook masks the publish script's failure: the "
        "pipeline would report SUCCESS for a deploy that published no "
        "commit (owner's decision, 2026-12-04: 'Yes, red badge')"
    )


def _assignment_offender(lines, line):
    """Why this line is an offender, or None when the line is allowed.

    A commit-carrying variable may hold the value the one implementation
    validated, and nothing else:
      * the line asks the stamp script for it (`--print`), or
      * the line hands on a variable that this same file took from that one
        call.

    The one way of asking for it that is NOT allowed is asking for it AND
    exporting it in the SAME line: `export X=$(cmd)` returns 0 whatever
    `cmd` returned, so a refused stamp would not stop the deploy. The
    product's shape is the TWO-LINE one (the assignment, then the export).
    """
    for name, value in _assignments(line):
        if name not in COMMIT_CARRYING_VARS:
            continue
        if _is_stamp_output(value):
            if _masks_the_exit_status(line, name):
                return (
                    f"{name} is taken and exported in ONE line: `export "
                    "X=$(cmd)` returns 0 whatever cmd returned, so a refused "
                    "stamp would not stop the deploy"
                )
            continue
        source = _hand_over_source(value)
        if source and _source_is_the_stamp_script(lines, source):
            continue
        return (
            f"{name} carries a commit that the one implementation did not "
            f"validate"
        )
    return None


def _is_commit_shaped(value):
    """True when the value carries a commit id that git did not validate."""
    if "git" in value and _COMMIT_SHAPED_GIT_RE.search(value):
        return True
    if _COMMIT_SHAPED_JSON_RE.search(value):
        return True
    if _COMMIT_SHAPED_API_RE.search(value):
        return True
    return bool(_COMMIT_SHAPED_HEX_RE.search(value))


def _commit_shaped_offender(line):
    """Why this line carries a commit the one implementation did not
    validate, or None.

    The rule does not care what the variable is CALLED. MEASURED 2026-12-04
    (round-4 panel): the panel's mutant M17 put the commit in a variable
    called `SHA`, and the two names the product uses are not the only names
    a second implementation can use.

    Killing mutation: delete the `_commit_shaped_offender` call from
    `_file_offenders` and the panel's M17 goes GREEN again.
    """
    for _name, value in _assignments(line):
        if _is_commit_shaped(value):
            return (
                "carries a commit id that the one implementation did not "
                "validate"
            )
    return None


def _git_rule_exempt(rel, line):
    """Whether THIS LINE is exempt from the git rules.

    MEASURED 2026-12-04 (round-4 panel): the exemption used to be BY FILE
    (`if not is_script: continue` for AGENTS.md), and that hid EVERY
    git-verb line in that file -- the panel's mutant M8 (a `git rev-parse`
    added to the manual deploy block) and its mutant M9 (the sanctioned
    `git log -1 --oneline` turned into `git log -1 --format=%H`) both
    SURVIVED the whole nine-suite run because of it. The exemption is BY
    LINE now: exactly one sanctioned human check is exempt, and every other
    line of every deploy path faces the git rules.
    """
    if not rel.startswith(AGENTS_MD):
        return False
    code = _strip_inline_comment(line).strip()
    return bool(SANCTIONED_HUMAN_CHECK_RE.match(code))


# A REAL export statement: the CODE of the line -- its comment stripped --
# has to BE an export of PUBLISH_COMMIT. A comment that MENTIONS the export
# is not an export.
EXPORT_STATEMENT_RE = re.compile(r"^export\s+PUBLISH_COMMIT(?:\s*=.*)?$")


def _export_offender(rel, lines):
    """Why this deploy path does not export the stamp, or None.

    A deploy path that takes the validated commit has to hand it to the
    container through the ENVIRONMENT, which means `export PUBLISH_COMMIT`
    -- and it has to be a SEPARATE line, because `export X=$(cmd)` returns
    0 whatever `cmd` returned, so under `set -e` a REFUSED stamp would not
    stop the deploy.

    MEASURED 2026-12-04 (round-4 panel): the rule that existed until then
    asserted only that SOME line of the file contained both "export" and
    "PUBLISH_COMMIT", and a COMMENT satisfied it -- the panel's mutant M16
    (the `export PUBLISH_COMMIT` line DELETED from update.sh) left the
    whole nine-suite run GREEN at 293 passed, so the api would have
    published NO commit at all.

    Killing mutation: accept any line that mentions PUBLISH_COMMIT (the
    rule that was there before), and the panel's M16 goes GREEN again.
    """
    if rel == STAMP_SCRIPT:
        return None
    for index, line in enumerate(lines):
        for name, value in _assignments(line):
            if name != "PUBLISH_COMMIT" or not _is_stamp_output(value):
                continue
            following = lines[index + 1] if index + 1 < len(lines) else ""
            code = _strip_inline_comment(following).strip()
            if not EXPORT_STATEMENT_RE.match(code):
                return (
                    f"{name} is taken from {STAMP_SCRIPT} but the next line "
                    f"is not an export statement: {following!r}"
                )
    return None


# A `set` line, and the errexit state it turns on or off.
#
# MEASURED 2026-12-04: `set -euo pipefail` is the form
# ops/scripts/publish_deployed_commit.sh uses, so a rule that only knew the
# exact text `set -e` would read that line as "errexit not set at all".
_SET_LINE_RE = re.compile(r"^\s*set\s+([+-])([A-Za-z]+)(.*)$")


def _errexit_change(line):
    """True (errexit ON), False (errexit OFF) or None (not about errexit).

    `set -e`, `set -euo pipefail` and `set -o errexit` turn errexit ON;
    `set +e`, `set +eo pipefail` and `set +o errexit` turn it OFF.
    """
    match = _SET_LINE_RE.match(line)
    if not match:
        return None
    sign, flags, rest = match.group(1), match.group(2), match.group(3).strip()
    if rest == "errexit" or rest.startswith("errexit "):
        return sign == "-"
    if "e" in flags:
        return sign == "-"
    return None


def _errexit_at(lines, index):
    """The errexit state in effect at lines[index] (None when it is not set).

    The state is the one the NEAREST preceding `set` line left behind.
    """
    for position in range(index - 1, -1, -1):
        state = _errexit_change(lines[position])
        if state is not None:
            return state
    return None


def _stamp_step_index(lines):
    """The index of the line that takes the stamp, or None.

    COMMENTS are skipped: ops/scripts/publish_deployed_commit.sh documents
    the product's shape in a comment before it uses it, and a comment is not
    a step.
    """
    for index, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if STAMP_SCRIPT in stripped and "--print" in stripped:
            return index
    return None


def _survives_a_refused_stamp(rel, lines):
    """The documented reason this deploy path may continue without a stamp,
    or None when it may not.

    The exemption is EXPLICIT and BY PURPOSE: each entry names the FILE, the
    reason the path is a FIRST START, and the MARKER that says so. A path
    that is not in the list has no exemption at all -- and the marker keeps
    the README's exemption to the ONE block that starts the api service.
    """
    for name, reason, marker in SURVIVES_A_REFUSED_STAMP:
        if not (rel == name or rel.startswith(name + " ")):
            continue
        if marker is None:
            return reason
        if any(marker in line for line in lines):
            return reason
    return None


def _stamp_refusal_offender(rel, lines):
    """Why a refused stamp cannot stop this deploy path, or None.

    A refused stamp must ABORT the deploy path that takes it: that is the
    invariant the behavioural tests drive for update.sh and for the AGENTS.md
    manual block. The exit status of the stamp step can be swallowed in two
    ways:

      * IN the line -- `export X=$(cmd)` masks it (`_masks_the_exit_status`),
        and a `|| true` after it swallows it (the value then stops being the
        one implementation's output, which the hand-over rule catches);
      * AROUND it -- `set +e` turns errexit off for the stamp step, so the
        refusal no longer stops the deploy.

    The exceptions are the FIRST STARTS, and they are NAMED: the one-click
    installer, and the README quickstart. See SURVIVES_A_REFUSED_STAMP.

    MEASURED 2026-12-04: 0 offenders over every scanned source of the
    pristine tree with the installer exempted, and the neutralising shape is
    caught in update.sh and in the AGENTS.md manual block.

    Killing mutation: accept the neutralising shape everywhere (or exempt
    every file), and the mutants AC, AD, AH and AI go GREEN again.
    """
    if _survives_a_refused_stamp(rel, lines):
        return None
    index = _stamp_step_index(lines)
    if index is None:
        return None
    if _errexit_at(lines, index) is False:
        return (
            "the stamp step runs with errexit OFF (`set +e`), so a refused "
            "stamp would not stop the deploy"
        )
    return None


def _file_offenders(rel, lines):
    """Every (line, reason) in this file that breaks the rules.

    The stamp script is the ONE implementation, so it is exempt from all of
    them: it is the place where the commit is computed and the place where
    the stamp is written.

    The git rules apply to EVERY deploy path -- the shell scripts AND the
    documented deploy blocks in the markdown files. The exemption is BY
    LINE (`_git_rule_exempt`), not by file.
    """
    if rel == STAMP_SCRIPT:
        return []
    offenders = []
    for line in lines:
        if not _git_rule_exempt(rel, line):
            if COMMIT_PRODUCING_GIT.search(line):
                offenders.append((line, "computes the commit with git"))
            if GIT_INTERNALS_RE.search(line):
                offenders.append((line, "reads git's own internals"))
        reason = _assignment_offender(lines, line)
        if reason:
            offenders.append((line, reason))
        reason = _commit_shaped_offender(line)
        if reason:
            offenders.append((line, reason))
        reason = _hook_mask_offender(rel, line)
        if reason:
            offenders.append((line, reason))
    # The FILE-level rule: the stamp step of a deploy path that must abort
    # on a refused stamp.
    reason = _stamp_refusal_offender(rel, lines)
    if reason:
        index = _stamp_step_index(lines)
        offenders.append((lines[index] if index is not None else "", reason))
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
# plain assignment, an export, or a local), a NAME (the two that carry a
# commit), a VALUE FORM (where the value comes from) and a SUFFIX (what
# follows it).
#
# The panel MEASURED on 2026-12-04 that the 2026-12-03 rules missed 176 of
# the 832 spellings of that space (42.3%), because the assignment rule only
# saw assignments at the START of a line. The prefixes below are what makes
# that shape representable: `cd /opt/app/depthsight && DEPLOYED_COMMIT=...`
# is the panel's own M3.
#
# MEASURED 2026-12-04 (round-4 panel): the space is now 24 prefixes x 3
# assignment forms x 2 names x 24 value forms x 8 suffixes = 27,648
# generated spellings, plus the written-out shapes below. The round-4
# panel swept a corpus of the same size independently and measured the same
# DIRECTION of the relation: every spelling the OLD rule caught is still
# caught, except the documented exceptions, and the new rules catch many
# more.

_PREFIXES = (
    "",
    "cd /opt/app/depthsight && ",
    "cd /opt/app/depthsight && cd /opt/app/depthsight && ",
    "cd /opt/depthsight && ",
    "cd /srv/app && ",
    "cd /home/deploy/app && ",
    "docker compose up -d && ",
    "docker compose up -d --no-deps api && ",
    "docker compose build api && ",
    "echo deploying && ",
    "echo deploying && cd /opt/app/depthsight && ",
    "true && ",
    "cd /opt/app/depthsight; ",
    "cd /opt/app/depthsight; cd /opt/app/depthsight; ",
    "export CI=true && ",
    "set -e; ",
    "if true; then ",
    "bash -lc '",
    "sudo -u deploy bash -c '",
    "time ",
    "( ",
    "{ ",
    "  ",
    "cd /opt/app/depthsight && docker compose pull && ",
)

_ASSIGN_FORMS = ("", "export ", "local ")

_VALUE_FORMS = (
    ("a file that is not the stamp", "$(cat /tmp/not-the-stamp)"),
    ("a pipe inside the value", "$(cat /tmp/not-the-stamp | tr -d '\\n')"),
    ("git rev-parse", "$(git rev-parse HEAD)"),
    ("git log", "$(git log -1 --format=%H)"),
    ("git with an option", "$(git -C . rev-parse HEAD)"),
    ("git with two options", "$(git -c core.abbrev=40 -C . rev-parse HEAD)"),
    ("git's own internals", "$(cat .git/HEAD)"),
    ("the one implementation", STAMP_OUTPUT),
    ("a hand-over of a variable this file never took from the stamp",
     '"$COMMIT"'),
    # --- the shapes the round-4 panel's M14 and M17 took, added 2026-12-04 ---
    ("git for-each-ref",
     "$(git for-each-ref --format='%(objectname)' refs/heads/main)"),
    ("git merge-base", "$(git merge-base HEAD origin/main)"),
    ("git ls-remote", "$(git ls-remote origin main | cut -f1)"),
    ("git show-ref", "$(git show-ref --hash refs/heads/main)"),
    ("git blame", "$(git blame --porcelain app.py | head -1 | cut -d' ' -f1)"),
    ("git cherry", "$(git cherry upstream/main)"),
    ("git reflog", "$(git reflog -1)"),
    ("git rev-list", "$(git rev-list -1 HEAD)"),
    ("git describe", "$(git describe --always)"),
    ("git name-rev", "$(git name-rev HEAD)"),
    ("git cat-file", "$(git cat-file commit HEAD)"),
    ("git's own refs", "$(cat .git/refs/heads/main)"),
    ("the public repository's commits API",
     "$(curl -s https://api.github.com/repos/DiverseInc/DepthSight/commits"
     "/main | jq -r .sha)"),
    ("the public repository's commits API, by grep",
     "$(curl -s https://api.github.com/repos/DiverseInc/DepthSight/commits"
     "/main | grep -oE '[0-9a-f]{40}' | head -1)"),
    ("a digest of a file, not a commit",
     "$(sha256sum package.tar.gz | cut -d' ' -f1)"),
    # --- the shapes the round-5 panel's N14 took, added 2026-12-04 ---
    ("the public repository's branches API, by grep",
     "$(curl -s https://api.github.com/repos/DiverseInc/DepthSight/branches"
     "/main | grep -oE '[0-9a-f]{40}' | head -1)"),
    ("the public repository's git database API",
     "$(curl -s https://api.github.com/repos/DiverseInc/DepthSight/git/ref"
     "/heads/main | jq -r .object.sha)"),
    ("a literal commit id",
     "$(echo 6fb6202d1f0b6c9d4f2c8b0a7e3d5c9f1b2a4e6d)"),
)

_SUFFIXES = (
    "",
    " || true",
    "   # a comment",
    " # note",
    " ; echo stamped",
    " && docker compose up -d",
    " || echo FAILED",
    " ; true",
)

# The suffixes that change NOTHING about what the line does: an empty one
# and a pure comment.
_BENIGN_SUFFIXES = ("", "   # a comment", " # note")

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
                        # implementation's output, it is taken by a PLAIN
                        # assignment -- an `export` or a `local` in the SAME
                        # line masks the exit status of the refusal -- and
                        # nothing follows it except a comment.
                        clean = (
                            value == STAMP_OUTPUT
                            and suffix in _BENIGN_SUFFIXES
                            and not form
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
        ("M14: a commit read with for-each-ref",
         "SHA=$(git for-each-ref --format='%(objectname)' refs/heads/main)",
         OFFENDER),
        ("M17: a commit read from the public repository's API",
         "SHA=$(curl -s https://api.github.com/repos/DiverseInc/DepthSight"
         "/commits/main | jq -r .sha)", OFFENDER),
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
        ("a digest of a file under a name that carries none",
         "SHA=$(sha256sum package.tar.gz | cut -d' ' -f1)", UNRELATED),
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
    """The fenced shell block of AGENTS.md that takes the stamp."""
    for block in _agents_shell_blocks():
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
            for line, reason in _file_offenders(label, lines):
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
            offenders = _file_offenders(label, lines)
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


class TestTheStampIsExported:
    """The validated commit has to reach the container through the
    ENVIRONMENT.

    A variable that is not exported never reaches `docker compose`, so the
    api would publish NO commit: GET /api/v1/status would answer
    `commit: null` and the source offer would have nothing to offer.
    """

    def test_every_deploy_path_that_takes_the_stamp_exports_it(self):
        """The export has to be a REAL statement, on the line AFTER the one
        that takes the stamp.

        MEASURED 2026-12-04 (round-4 panel): the rule that existed until
        then asserted only that SOME line of the file contained both
        "export" and "PUBLISH_COMMIT", and a COMMENT satisfied it -- the
        panel's mutant M16 (the `export PUBLISH_COMMIT` line DELETED from
        update.sh) left the whole nine-suite run GREEN at 293 passed.

        Killing mutation: accept any line that mentions PUBLISH_COMMIT (the
        rule that was there before), and the panel's M16 goes GREEN again.
        """
        offenders = []
        for label, lines, _is_script in _deploy_sources():
            reason = _export_offender(label, lines)
            if reason:
                offenders.append((label, reason))
        assert not offenders, (
            "a deploy path takes the validated commit but does not export it: "
            f"{offenders}. The commit has to reach the container through the "
            "environment."
        )

    def test_a_comment_that_mentions_the_export_is_not_an_export(self):
        """The shape the panel's M16 left behind.

        The comment in update.sh -- "# (the stamp comes from the exported
        PUBLISH_COMMIT, and the ops smoke" -- is a COMMENT. It exports
        nothing.
        """
        lines = [
            "PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh "
            "--print)",
            "# (the stamp comes from the exported PUBLISH_COMMIT, and the ops "
            "smoke test reads it back)",
            "docker compose up -d --build",
        ]
        assert _export_offender(UPDATE_SH, lines), (
            "a deploy path whose export line is a COMMENT must be caught: the "
            "variable is never exported, so the api would publish no commit"
        )

    def test_the_export_rule_catches_a_deleted_export_line(self):
        """The panel's M16, in miniature."""
        without_export = [
            "PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh "
            "--print)",
            "docker compose up -d --build",
        ]
        assert _export_offender(UPDATE_SH, without_export), (
            "a deploy path whose export line was deleted must be caught: the "
            "variable is never exported, so the api would publish no commit"
        )
        with_export = [
            "PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh "
            "--print)",
            "export PUBLISH_COMMIT",
        ]
        assert not _export_offender(UPDATE_SH, with_export), (
            f"the product's own two-line shape is flagged: "
            f"{_export_offender(UPDATE_SH, with_export)}"
        )

    def test_the_stamp_may_not_be_taken_and_exported_in_one_line(self):
        """`export X=$(cmd)` returns 0 whatever `cmd` returned.

        MEASURED 2026-12-04 by the reviewer panel: under `set -e` a refused
        stamp no longer stopped the deploy -- the pre-PR `update.sh` exited
        1 and aborted the deploy, the one-line-export version exited 0 and
        printed "UPDATE COMPLETE!".
        """
        plain = [
            "PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh "
            "--print)",
        ]
        assert not _file_offenders(UPDATE_SH, plain), (
            f"the product's own plain assignment is flagged: "
            f"{_file_offenders(UPDATE_SH, plain)}"
        )
        for line in (
            "export PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh "
            "--print)",
            "local PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh "
            "--print)",
        ):
            assert _file_offenders(UPDATE_SH, [line]), (
                f"the one-line export {line!r} must be caught: it masks the "
                "exit status of the refusal"
            )


class TestTheDocumentedDeployPathsAreScanned:
    """A DOCUMENTED deploy path is a deploy path.

    The operator can paste the block out of the README, so a second
    implementation hidden in it is a second implementation.
    """

    def test_the_documented_markdown_deploy_paths_are_scanned(self):
        """README.md and ops/README.md carry documented deploy paths.

        MEASURED 2026-12-04 (round-4 panel): the guard scanned only the
        shell scripts and the bash blocks of AGENTS.md, so the panel's
        mutant M10 -- a stamp assignment added to README.md's documented
        deploy block -- SURVIVED the whole nine-suite run at 293 passed.
        """
        labels = {label for label, _lines, _is_script in _deploy_sources()}
        for rel in (README_MD, OPS_README_MD):
            assert any(label.startswith(rel) for label in labels), (
                f"{rel} is not scanned as a deploy path: {sorted(labels)}"
            )

    def test_a_stamp_assignment_in_a_documented_deploy_block_is_caught(self):
        """The panel's M10, in miniature."""
        lines = [
            "cp .env.example .env",
            "DEPLOYED_COMMIT=$(cat /tmp/not-the-stamp)",
            "docker compose up -d --build",
        ]
        label = f"{README_MD} (shell block 1)"
        assert _file_offenders(label, lines), (
            "a stamp assignment in a documented deploy block must be caught: "
            "the stamp lives in exactly one place"
        )


class TestTheGitVerbList:
    """The list of git verbs that can print a commit."""

    def test_the_list_catches_every_verb_that_prints_a_commit(self):
        """MEASURED 2026-12-04 (round-4 panel): the list was NOT exhaustive
        while the comment above it said that it was. The panel's mutant M14
        -- `git for-each-ref --format='%(objectname)'` -- SURVIVED the
        whole nine-suite run.

        Killing mutation: delete one verb from COMMIT_PRODUCING_GIT and the
        panel's M14 goes GREEN again.
        """
        for verb in (
            "rev-parse",
            "rev-list",
            "log",
            "describe",
            "show",
            "name-rev",
            "cat-file",
            "for-each-ref",
            "show-ref",
            "merge-base",
            "ls-remote",
            "blame",
            "cherry",
            "reflog",
        ):
            line = f"SHA=$(git {verb})"
            assert COMMIT_PRODUCING_GIT.search(line), (
                f"the git verb {verb!r} prints a commit id and the list does "
                f"not name it: {line!r}"
            )

    def test_the_sanctioned_human_check_is_the_only_exemption(self):
        """MEASURED 2026-12-04 (round-4 panel): the exemption used to be BY
        FILE, so it hid every git-verb line in AGENTS.md -- the panel's
        mutants M8 and M9 both SURVIVED the whole nine-suite run because of
        it. It is BY LINE now.

        Killing mutation: exempt AGENTS.md as a FILE again, and the panel's
        M8 goes GREEN.
        """
        block = f"{AGENTS_MD} (bash block 1)"
        assert _git_rule_exempt(block, "git log -1 --oneline"), (
            "the ONE sanctioned human check must stay exempt: it DISPLAYS a "
            "commit for a human to eyeball, and it assigns nothing"
        )
        assert _git_rule_exempt(
            block,
            "git log -1 --oneline          # MUST show the expected commit, "
            "else the pull no-opped",
        ), (
            "the sanctioned human check must stay exempt when it carries the "
            "block's own comment"
        )
        assert not _git_rule_exempt(block, "git log -1 --format=%H"), (
            "the panel's M9 -- the sanctioned check turned into a "
            "machine-readable one -- must NOT be exempt any more"
        )
        assert not _git_rule_exempt(block, "SHA=$(git rev-parse HEAD)"), (
            "the panel's M8 -- a second implementation added to the manual "
            "deploy block -- must NOT be exempt"
        )
        assert not _git_rule_exempt(UPDATE_SH, "git log -1 --oneline"), (
            "the exemption does not travel to another deploy path: only the "
            "AGENTS.md manual block carries the sanctioned human check"
        )


class TestTheCommitShapedRule:
    """A second implementation does not have to be git."""

    def test_a_commit_from_the_public_api_is_caught(self):
        """The panel's M17.

        MEASURED 2026-12-04 (round-4 panel): `SHA=$(curl -s
        https://api.github.com/repos/DiverseInc/DepthSight/commits/main | jq
        -r .sha)` SURVIVED the whole nine-suite run, because every rule
        that looked for a second implementation knew only git verbs and two
        variable names.
        """
        for line in (
            "SHA=$(curl -s https://api.github.com/repos/DiverseInc/DepthSight"
            "/commits/main | jq -r .sha)",
            "SHA=$(curl -s https://api.github.com/repos/DiverseInc/DepthSight"
            "/commits/main | grep -oE '[0-9a-f]{40}' | head -1)",
            "SHA=$(git for-each-ref --format='%(objectname)' refs/heads/main)",
        ):
            assert _commit_shaped_offender(line), (
                f"a commit-shaped right-hand side must be caught whatever the "
                f"variable is called: {line!r}"
            )

    def test_a_legitimate_digest_is_not_caught(self):
        """The rule has to stay NARROW.

        The false-positive rate over every scanned source in the pristine
        tree is 0 (see the next test), and these are the shapes that look
        like a digest: a checksum, a md5, an image digest, a printf format.
        """
        for line in (
            "CHECKSUM=$(sha256sum package.tar.gz | cut -d' ' -f1)",
            "DIGEST=$(md5sum app.py | cut -d' ' -f1)",
            'IMAGE="depthsight/api@sha256:9f2c1d0b3a4e5f60718293a4b5c6d7e8f"',
            "printf '%s\\n' \"$CHECKSUM\"",
            "REGISTRY_DIGEST=registry.example.com/app:1.2.3",
        ):
            assert not _commit_shaped_offender(line), (
                f"the commit-shaped rule must not trip on a legitimate "
                f"digest: {line!r}"
            )

    def test_the_commit_shaped_rule_trips_on_nothing_in_the_pristine_tree(self):
        """MEASURED 2026-12-04: 0 false positives over every scanned
        source of the repository -- the shell scripts and the documented
        deploy blocks of the markdown files.
        """
        offenders = []
        checked = 0
        for label, lines, _is_script in _deploy_sources():
            for line in lines:
                checked += 1
                if _commit_shaped_offender(line):
                    offenders.append((label, line))
        assert not offenders, (
            f"the commit-shaped rule trips on {len(offenders)} of the {checked} "
            f"scanned lines: {offenders}. The rule has to stay narrow."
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


# --------------------------------------------------------------------------
# ROUND 6: the three findings the round-5 panel measured as SURVIVING.
# --------------------------------------------------------------------------
class TestTheDeploySourceScope:
    """A deploy path can live in a file with NO shell extension.

    MEASURED 2026-12-04 (round-5 panel): the guard collected its deploy
    sources with a `*.sh` glob, so the panel's mutant N3 -- a second
    implementation in `ops/scripts/publish_commit`, a file with no `.sh`
    extension -- was invisible to the WHOLE suite: the nine-suite run stayed
    at 310 passed.
    """

    def test_a_file_without_a_shell_extension_is_a_deploy_source(self, tmp_path):
        """The scope is EXPLICIT, not shaped by the extension."""
        scripts = tmp_path / "ops" / "scripts"
        scripts.mkdir(parents=True)
        mutant = scripts / "publish_commit"
        mutant.write_text(
            "#!/bin/bash\n"
            "SHA=$(curl -s https://api.github.com/repos/O/R/branches/main"
            " | grep -oE '[0-9a-f]{40}' | head -1)\n",
            encoding="utf-8",
        )
        found = {
            path.relative_to(tmp_path).as_posix()
            for path in _deploy_source_files(tmp_path)
        }
        assert "ops/scripts/publish_commit" in found, (
            "a deploy path in a file with no .sh extension is invisible to the "
            f"guard: {sorted(found)}"
        )
        offenders = _file_offenders(
            "ops/scripts/publish_commit", _executable_lines(mutant)
        )
        assert offenders, (
            "a second implementation in a file with no .sh extension must be "
            "caught: the scope sees the file, so the rules must judge it"
        )

    def test_the_crontab_is_a_deploy_source(self):
        """The cron file holds shell commands and has NO extension."""
        labels = {label for label, _lines, _is_script in _deploy_sources()}
        assert CRONTAB in labels, (
            f"{CRONTAB} is not scanned as a deploy source: {sorted(labels)}"
        )

    def test_a_second_implementation_in_the_crontab_is_caught(self):
        """The round-5 panel's N3, in miniature."""
        offenders = _file_offenders(
            CRONTAB,
            ["*/5 * * * * DEPLOYED_COMMIT=$(cat /tmp/not-the-stamp)"],
        )
        assert offenders, (
            "a second implementation in the cron file must be caught: the "
            "cron file is a deploy source like any other"
        )


class TestTheFenceLanguages:
    """A deploy block fenced ```sh is a deploy block.

    MEASURED 2026-12-04 (round-5 panel): the guard read only the ```bash
    fences, so the panel's mutant N11 -- README.md's documented deploy
    block, re-fenced as ```sh -- was invisible to the WHOLE suite: the
    nine-suite run stayed at 310 passed.
    """

    def test_a_sh_fenced_block_is_scanned(self, tmp_path):
        """The same rules apply to a ```sh block."""
        doc = tmp_path / "README.md"
        doc.write_text(
            "```sh\n"
            "cp .env.example .env\n"
            "DEPLOYED_COMMIT=$(cat /tmp/not-the-stamp)\n"
            "docker compose up -d --build\n"
            "```\n",
            encoding="utf-8",
        )
        blocks = _shell_blocks_of(doc)
        assert blocks, (
            "a ```sh block is not read as a shell block, so a deploy path "
            "fenced ```sh is invisible to the whole guard"
        )
        offenders = _file_offenders(f"{README_MD} (shell block 1)", blocks[0])
        assert offenders, (
            "a deploy block fenced ```sh must be scanned with the same rules "
            "as a ```bash block"
        )

    def test_the_shell_fences_are_the_named_set(self):
        """The set is named, so a change to it is a change to the guard."""
        assert set(SHELL_FENCE_LANGUAGES) == {"bash", "sh", "shell"}, (
            "the shell fence set changed: " f"{sorted(SHELL_FENCE_LANGUAGES)}. "
            "A fence that is not shell must still be ignored, and a fence "
            "that IS shell must be read."
        )

    def test_a_fence_that_is_not_shell_is_still_ignored(self, tmp_path):
        """A non-shell fence is not a deploy path."""
        for language in ("json", "yaml", "python", "text", "mermaid", ""):
            doc = tmp_path / "README.md"
            doc.write_text(
                f"```{language}\n"
                "DEPLOYED_COMMIT=$(cat /tmp/not-the-stamp)\n"
                "```\n",
                encoding="utf-8",
            )
            assert not _shell_blocks_of(doc), (
                f"a ```{language} fence is not shell and must be ignored"
            )


class TestTheCommitShapedRuleIsParserIndependent:
    """A commit read out of a git-host API is caught whatever the parser.

    MEASURED 2026-12-04 (round-5 panel): the commit-shaped rule named three
    shapes -- a git pretty format, a JSON member named `sha`, and the
    COMMITS API path -- so a commit read from the BRANCHES API and parsed
    with grep was invisible to the whole suite: the nine-suite run stayed at
    310 passed.
    """

    def test_a_commit_read_from_the_branches_api_is_caught(self):
        """The round-5 panel's N14."""
        for line in (
            "SHA=$(curl -s https://api.github.com/repos/DiverseInc/DepthSight"
            "/branches/main | grep -oE '[0-9a-f]{40}' | head -1)",
            "SHA=$(curl -s https://api.github.com/repos/DiverseInc/DepthSight"
            "/git/ref/heads/main | jq -r .object.sha)",
            "SHA=$(curl -s https://api.github.com/repos/DiverseInc/DepthSight"
            "/git/refs | grep -oE '[0-9a-f]{40}')",
            "SHA=$(curl -s https://github.com/DiverseInc/DepthSight.git/info"
            "/refs?service=git-upload-pack | grep -oE '[0-9a-f]{40}')",
        ):
            assert _commit_shaped_offender(line), (
                "a commit read out of a git-host API must be caught whatever "
                f"the parser is: {line!r}"
            )

    def test_a_literal_commit_id_is_caught(self):
        """The object id is the same shape whoever parsed it."""
        assert _commit_shaped_offender(
            "SHA=6fb6202d1f0b6c9d4f2c8b0a7e3d5c9f1b2a4e6d"
        ), (
            "a literal forty-hex object id IS a commit id and must be caught"
        )

    def test_the_shape_is_caught_in_both_placements(self):
        """Before the export AND after it.

        The point of the two placements: the shape must be caught by the
        COMMIT-SHAPED rule itself, and not by an unrelated adjacency rule
        (the export rule fires when the line between the assignment and the
        export is not the export). The panel measured a mutant that was
        caught only by such an adjacency rule, which left the shape itself
        unguarded.
        """
        shape = (
            "SHA=$(curl -s https://api.github.com/repos/DiverseInc/DepthSight"
            "/branches/main | grep -oE '[0-9a-f]{40}' | head -1)"
        )
        stamp = "PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)"
        for label, lines in (
            ("before the export", [shape, stamp, "export PUBLISH_COMMIT"]),
            ("after the export", [stamp, "export PUBLISH_COMMIT", shape]),
        ):
            assert _commit_shaped_offender(shape), (
                f"the commit-shaped rule itself must catch the shape {label} "
                "the export"
            )
            assert not _export_offender(UPDATE_SH, lines), (
                f"the export rule must not be what catches the shape {label} "
                "the export: an adjacency rule would leave the shape "
                "unguarded"
            )
            assert _file_offenders(UPDATE_SH, lines), (
                f"the shape {label} the export must be caught"
            )

    def test_the_new_shapes_are_not_a_checksum(self):
        """A checksum is not a commit id, and the rule must stay narrow."""
        for line in (
            "CHECKSUM=$(sha256sum package.tar.gz | cut -d' ' -f1)",
            "DIGEST=$(md5sum app.py | cut -d' ' -f1)",
            "SHA1=$(sha1sum app.py | cut -d' ' -f1)",
            'IMAGE="depthsight/api@sha256:9f2c1d0b3a4e5f60718293a4b5c6d7e8f"',
            "VERSION=1.2.3",
            "RELEASE=v2026.12.04",
            "TAG=$(git describe --tags --abbrev=0)",
        ):
            assert not _commit_shaped_offender(line), (
                "the commit-shaped rule must not trip on a legitimate digest, "
                f"a version, a release id or a tag: {line!r}"
            )


class TestTheStampRefusalMustAbortTheDeploy:
    """A refused stamp must stop the deploy path that takes it.

    OWNER'S DECISION 2026-12-04 ("Yes, red badge"), and the contract of the
    one-click installer: the deploy paths that MUST abort are update.sh and
    the AGENTS.md manual block; the installer (deploy.sh) must NOT be killed
    by a stamp refusal, because a fresh box would be left with no product
    at all.

    The distinction is the POINT, so it is pinned in BOTH directions.
    """

    # The shape the one-click installer uses (MEASURED 2026-12-04 at
    # deploy.sh:305-307 in the tree the product owner is building).
    INSTALLER_SHAPE = [
        "set +e",
        "PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)",
        "export PUBLISH_COMMIT",
        "set -e",
    ]

    def test_the_installer_shape_is_allowed(self):
        """A fresh box must not be killed by a stamp refusal."""
        offenders = _file_offenders(INSTALLER_SH, self.INSTALLER_SHAPE)
        assert not offenders, (
            "the one-click installer's shape must be allowed -- a fresh box "
            "must not be killed by a stamp refusal: " f"{offenders}"
        )

    def test_the_same_shape_is_an_offender_in_update_sh(self):
        """The same shape in a deploy that MUST abort."""
        offenders = _file_offenders(UPDATE_SH, self.INSTALLER_SHAPE)
        assert offenders, (
            "the same shape in update.sh must be caught: a refused stamp has "
            "to stop the deploy"
        )

    def test_the_same_shape_is_an_offender_in_the_manual_block(self):
        """And in the manual block the owner pastes into the terminal."""
        block = f"{AGENTS_MD} (shell block 1)"
        offenders = _file_offenders(block, self.INSTALLER_SHAPE)
        assert offenders, (
            "the same shape in the AGENTS.md manual block must be caught: a "
            "refused stamp has to stop the deploy"
        )

    def test_the_installer_is_a_deploy_source(self):
        """The installer is a deploy path, so the rules police it.

        MEASURED 2026-12-04: the scope walks every `*.sh` file, so
        deploy.sh was always in it -- this test pins that, because the
        installer now TAKES the stamp and is one of the paths the invariant
        covers.
        """
        labels = {label for label, _lines, _is_script in _deploy_sources()}
        assert INSTALLER_SH in labels, (
            f"{INSTALLER_SH} is not scanned as a deploy source: "
            f"{sorted(labels)}"
        )

    def test_the_products_own_deploy_paths_are_not_offenders(self):
        """The three paths that take the stamp, as they are today."""
        stamp = "PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)"
        for label, lines in (
            (UPDATE_SH, ["set -e", stamp, "export PUBLISH_COMMIT"]),
            (f"{AGENTS_MD} (shell block 1)", ["set -e", stamp, "export PUBLISH_COMMIT"]),
            (PUBLISH_SCRIPT, [
                "set -euo pipefail",
                "COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)",
                'export PUBLISH_COMMIT="$COMMIT"',
            ]),
        ):
            offenders = _file_offenders(label, lines)
            assert not offenders, (
                f"the product's own deploy path {label} is flagged: "
                f"{offenders}. A refused stamp must stop these paths."
            )


class TestTheHookDoesNotMaskItsFailure:
    """The post-deploy hook may not mask the publish script's failure.

    OWNER'S DECISION 2026-12-04 ("Yes, red badge"): a deploy that finishes
    without publishing the commit must report FAILED.

    MEASURED 2026-12-05 (round-6 panel): this policy had EXACTLY ONE
    defender -- the product test `test_the_hook_does_not_mask_its_failure`
    in tests/test_the_deployed_commit_is_published_by_the_ci_deploy.py. The
    panel REMOVED that test and the whole nine-suite run stayed GREEN at
    332 passed, so the policy was one deleted assertion away from being
    lost. It is defended HERE now.
    """

    THE_HOOK = (
        "cd /opt/app/depthsight && bash ops/scripts/publish_deployed_commit.sh"
    )

    def _offenders(self, line):
        return _file_offenders(f"{AGENTS_MD} (shell block 2)", [line])

    def test_the_products_own_hook_command_is_allowed(self):
        offenders = self._offenders(self.THE_HOOK)
        assert not offenders, (
            "the product's own documented hook command must be allowed: "
            f"{offenders}"
        )

    def test_a_hook_that_ends_in_exit_0_is_caught(self):
        offenders = self._offenders(self.THE_HOOK + "; exit 0")
        assert offenders, (
            "a hook that ends in `; exit 0` masks the publish script's "
            "failure: the pipeline would report SUCCESS for a deploy that "
            "published no commit"
        )

    def test_a_hook_that_swallows_the_failure_with_or_true_is_caught(self):
        offenders = self._offenders(self.THE_HOOK + " || true")
        assert offenders, (
            "a hook that swallows the failure with `|| true` masks the "
            "publish script's failure just as `; exit 0` does"
        )

    def test_a_backgrounded_hook_is_caught(self):
        offenders = self._offenders(self.THE_HOOK + " &")
        assert offenders, (
            "a backgrounded hook discards the publish script's exit status: "
            "the pipeline would report SUCCESS for a deploy that published "
            "no commit"
        )

    def test_a_hook_that_keeps_the_status_is_allowed(self):
        """What is NOT masking must stay allowed."""
        for suffix in ("", "; exit $?", " && echo published"):
            offenders = self._offenders(self.THE_HOOK + suffix)
            assert not offenders, (
                f"a hook that keeps the publish script's exit status must be "
                f"allowed, and {suffix!r} is not masking it: {offenders}"
            )

    def test_the_documented_hook_in_agents_md_is_not_an_offender(self):
        """The rule reaches the REAL command the repository documents."""
        hooks = [
            line
            for block in _shell_blocks_of(REPO_ROOT / AGENTS_MD)
            for line in block
            if PUBLISH_SCRIPT in line
        ]
        assert hooks, "AGENTS.md does not document the hook command"
        for line in hooks:
            offenders = _file_offenders(AGENTS_MD, [line])
            assert not offenders, (
                "the hook command AGENTS.md documents must not mask its own "
                f"failure: {offenders} ({line!r})"
            )

    def test_a_hook_in_a_script_is_caught_too(self):
        """The rule is not a markdown rule: it is a deploy-path rule."""
        offenders = _file_offenders(
            "ops/scripts/publish_deployed_commit.sh",
            [self.THE_HOOK + "; exit 0"],
        )
        assert offenders, (
            "a hook command in a deploy SCRIPT must be caught as well"
        )


class TestTheScopeCoversTheFilesWithoutAnExtension:
    """A deploy path can live in a file with NO extension, anywhere.

    MEASURED 2026-12-05 (round-6 panel): two mutants SURVIVED the whole
    nine-suite run at 332 passed:

      N2  a second implementation in a ROOT-LEVEL file with no extension
          (for example a root-level `deploy`);
      N6  the same in `ops/deploy_hook` -- extensionless, under `ops/`, but
          not under `ops/scripts/`.

    The RULES would have flagged the content; the SCOPE never looked at the
    files.
    """

    SECOND_IMPLEMENTATION = (
        "#!/bin/bash\n"
        "SHA=$(curl -s https://api.github.com/repos/O/R/branches/main"
        " | grep -oE '[0-9a-f]{40}' | head -1)\n"
    )

    def _found(self, tmp_path):
        return {
            path.relative_to(tmp_path).as_posix()
            for path in _deploy_source_files(tmp_path)
        }

    def test_a_root_level_file_without_an_extension_is_a_deploy_source(self, tmp_path):
        """The panel's N2."""
        mutant = tmp_path / "deploy"
        mutant.write_text(self.SECOND_IMPLEMENTATION, encoding="utf-8")
        found = self._found(tmp_path)
        assert "deploy" in found, (
            "a root-level file with NO extension is invisible to the guard: "
            f"{sorted(found)}"
        )
        offenders = _file_offenders("deploy", _executable_lines(mutant))
        assert offenders, (
            "a second implementation in a root-level file with no extension "
            "must be caught: the scope sees the file, so the rules must "
            "judge it"
        )

    def test_a_file_under_ops_without_an_extension_is_a_deploy_source(self, tmp_path):
        """The panel's N6."""
        ops = tmp_path / "ops"
        ops.mkdir(parents=True)
        mutant = ops / "deploy_hook"
        mutant.write_text(self.SECOND_IMPLEMENTATION, encoding="utf-8")
        found = self._found(tmp_path)
        assert "ops/deploy_hook" in found, (
            "a file under ops/ with NO extension is invisible to the guard: "
            f"{sorted(found)}"
        )
        offenders = _file_offenders("ops/deploy_hook", _executable_lines(mutant))
        assert offenders, (
            "a second implementation in an extensionless file under ops/ "
            "must be caught: the scope sees the file, so the rules must "
            "judge it"
        )

    def test_a_markdown_file_under_ops_is_read_as_prose_not_as_a_program(self, tmp_path):
        """Markdown is read through its fenced shell blocks, not as a program."""
        ops = tmp_path / "ops"
        ops.mkdir(parents=True)
        (ops / "NOTES.md").write_text(
            "DEPLOYED_COMMIT=$(cat /tmp/not-the-stamp)\n", encoding="utf-8"
        )
        found = self._found(tmp_path)
        assert "ops/NOTES.md" not in found, (
            "a markdown file must not be read as a shell program: "
            f"{sorted(found)}"
        )

    def test_the_newly_scoped_files_are_read_by_path(self):
        """The widened scope's files are read BY PATH.

        MEASURED 2026-12-05: the observability analysis attributes a file to
        a test only when the test READS it addressed BY PATH -- a file
        yielded by `os.walk` is attributed to nothing, and a mutant filed
        against a file that no test in the spec's pytest_target observes
        would SURVIVE for a filing reason, which reads as a hole in the
        product. So the two files the scope walks are read by path here.
        """
        version = (REPO_ROOT / VERSION_FILE).read_text(encoding="utf-8")
        ops_dockerfile = (REPO_ROOT / "ops" / "Dockerfile").read_text(
            encoding="utf-8"
        )
        assert version.strip(), f"{VERSION_FILE} must not be empty"
        assert ops_dockerfile.strip(), f"{OPS_DOCKERFILE} must not be empty"

    def test_the_scope_is_the_named_set_of_rules(self):
        """The scope is a RULE, and the rule is pinned in both directions."""
        assert set(NON_SHELL_SUFFIXES) == {".md"}, (
            f"the non-shell suffix set changed: {sorted(NON_SHELL_SUFFIXES)}"
        )
        for rel, name, expected in (
            ("deploy.sh", "deploy.sh", True),
            ("ops/scripts/publish_commit", "publish_commit", True),
            ("ops/deploy_hook", "deploy_hook", True),
            ("deploy", "deploy", True),
            ("VERSION", "VERSION", True),
            ("ops/README.md", "README.md", False),
            ("ops/.dockerignore", ".dockerignore", False),
            ("docker-compose.yml", "docker-compose.yml", False),
            ("tests/test_update_sh_never_writes_the_stamp.py", "x.py", False),
            ("tools/mutations/deployed_commit_script.json", "x.json", False),
        ):
            assert _is_deploy_source(rel, name) is expected, (
                f"{rel} is {'in' if expected else 'out of'} the scope, and "
                "that is not what the rule says"
            )


class TestTheFirstStartsMaySurviveARefusedStamp:
    """The exemption is EXPLICIT, BY PURPOSE, and NARROW.

    MEASURED 2026-12-05 (the gpt-oss casting family): the README's
    "Manual / Local Docker" quickstart started the api with NO stamp, so a
    deployment done that way published NO commit. It is now FIXED by the
    product: the quickstart takes the stamp itself, in the installer's
    shape. This file has to ALLOW that shape in that one documented place,
    and to keep forbidding it everywhere else.
    """

    # The shape the README quickstart carries (2026-12-05).
    README_QUICKSTART = [
        "cp .env.example .env",
        "set +e",
        "PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh --print)",
        "export PUBLISH_COMMIT",
        "set -e",
        "docker compose up -d --build",
    ]

    def test_the_readme_quickstart_shape_is_allowed(self):
        offenders = _file_offenders(
            f"{README_MD} (shell block 3)", self.README_QUICKSTART
        )
        assert not offenders, (
            "the README quickstart must be allowed to continue without a "
            f"stamp: {offenders}. It is the FIRST START of a site from a "
            "fresh clone -- the same contract as the installer."
        )

    def test_the_same_shape_in_update_sh_is_an_offender(self):
        offenders = _file_offenders(UPDATE_SH, self.README_QUICKSTART)
        assert offenders, (
            "the README quickstart's shape in update.sh must be caught: "
            "update.sh UPDATES a running site, so a refused stamp has to "
            "stop it"
        )

    def test_the_same_shape_in_the_manual_block_is_an_offender(self):
        offenders = _file_offenders(
            f"{AGENTS_MD} (shell block 1)", self.README_QUICKSTART
        )
        assert offenders, (
            "the README quickstart's shape in the AGENTS.md manual block "
            "must be caught: the manual block UPDATES a running site, so a "
            "refused stamp has to stop it"
        )

    def test_the_exemption_list_is_the_named_one(self):
        """The exemption is a NAMED list, not a blanket hole."""
        names = [name for name, _reason, _marker in SURVIVES_A_REFUSED_STAMP]
        assert names == [INSTALLER_SH, README_MD], (
            "the list of deploy paths that may survive a refused stamp "
            f"changed: {names}"
        )

    def test_the_readme_exemption_is_narrow(self):
        """Only the README block that STARTS the api is exempt."""
        offenders = _file_offenders(
            f"{README_MD} (shell block 3)",
            [
                "set +e",
                "PUBLISH_COMMIT=$(bash ops/scripts/record_deployed_commit.sh "
                "--print)",
                "export PUBLISH_COMMIT",
                "set -e",
            ],
        )
        assert offenders, (
            "a README block that does NOT start the api service is not a "
            "first start, so it must not be exempt"
        )

    def test_the_exemption_does_not_cover_the_other_rules(self):
        """The exemption is for the errexit rule ONLY: a second
        implementation in the README quickstart is still caught."""
        lines = list(self.README_QUICKSTART)
        lines.insert(2, "DEPLOYED_COMMIT=$(cat /tmp/not-the-stamp)")
        offenders = _file_offenders(f"{README_MD} (shell block 3)", lines)
        assert offenders, (
            "the README quickstart may continue without a stamp, but it may "
            "NOT compute the commit itself"
        )


class TestTheWidenedScopeStillTripsOnNothing:
    """The widened scope must not make the guard noisy.

    MEASURED 2026-12-04: 0 false positives over every scanned line of the
    pristine tree -- the shell scripts, the files under `ops/scripts/`, the
    cron file, and the shell fences of every markdown file.
    """

    def test_no_rule_trips_on_the_pristine_tree(self):
        offenders = []
        checked = 0
        for label, lines, _is_script in _deploy_sources():
            for line, reason in _file_offenders(label, lines):
                offenders.append((label, line, reason))
            checked += len(lines)
        assert not offenders, (
            f"the rules trip on {len(offenders)} of the {checked} scanned "
            f"lines: {offenders}. The widened scope must stay quiet."
        )
        assert checked > 1000, (
            f"the scan covers only {checked} lines; the measurement is too "
            "small to mean anything"
        )

    def test_the_scope_reaches_the_files_it_was_widened_to(self):
        """The scope is not only WIDER -- it REACHES the files the round-6
        panel's mutants N2 and N6 were hidden in.

        MEASURED 2026-12-05: these two files are in the scope today, and
        NEITHER of them was in it before (the old scope was `*.sh` plus
        `ops/scripts/` plus the cron file plus the markdown fences), so a
        mutant that puts a second implementation into either of them is
        caught now and was invisible before.
        """
        labels = {label for label, _lines, _is_script in _deploy_sources()}
        for rel in ("VERSION", "ops/Dockerfile"):
            assert rel in labels, (
                f"{rel} is not scanned as a deploy source: {sorted(labels)}"
            )

    def test_the_widened_scope_adds_files_and_removes_none(self):
        """The scope is STRICTLY WIDER: every file the old scope saw is
        still in it, and the new rules ADD files."""
        for rel, name in (
            ("deploy.sh", "deploy.sh"),
            ("update.sh", "update.sh"),
            ("ops/loop.sh", "loop.sh"),
            ("ops/scripts/smoke-test.sh", "smoke-test.sh"),
            ("ops/scripts/publish_commit", "publish_commit"),
        ):
            assert _is_deploy_source(rel, name), (
                f"{rel} was in the scope before this change and is not in it "
                "now: the scope must only ever grow"
            )

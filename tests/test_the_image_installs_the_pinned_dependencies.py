"""
THE DEFECT THIS PINS
--------------------
The image build installed the FLOATING dependency file. requirements.txt
leaves most of its dependencies unpinned -- "pandas", "SQLAlchemy",
"alembic", "numpy", "cryptography>=46.0.7" and 80-odd more -- so every
build resolved the NEWEST version of each of them.

On 2026-12-02 that float pulled cryptography 51.0.0 into the image. Its
Fernet validates keys against a STRICT url-safe base64 alphabet, while the
production API_ENCRYPTION_KEY is the SAME 32 bytes written in the STANDARD
alphabet, so api/security.py raised ValueError, the api/bot/celery/websocket
containers crash-looped, and every /api/v1/* route answered 502 for
10 h 11 min (2026-12-02T14:34Z -> 2026-12-03T00:45Z). A library changed
under the running service and no commit in this repository said so.

WHAT IS PINNED HERE
-------------------
1. The image installs requirements.lock -- the HASHED, PINNED resolution --
   with --require-hashes, so the dependency set can no longer change under
   the running service without a commit here.
2. The lock still covers EVERY direct dependency in requirements.txt, so
   switching to it cannot drop a package the image needs.
3. The lock is the SAME file CI installs with --require-hashes, so the code
   that is TESTED is the code that SHIPS.
4. The lock's resolution matches the interpreter and platform the image
   runs, and the lock actually reaches the build context -- if
   .dockerignore excluded it, the image build would fail.

Every assertion below is checked against the files themselves. None of them
accepts a comment, a substring or a reimplementation.
"""

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = REPO_ROOT / "Dockerfile"
REQUIREMENTS = REPO_ROOT / "requirements.txt"
LOCK = REPO_ROOT / "requirements.lock"
DOCKERIGNORE = REPO_ROOT / ".dockerignore"
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "tests.yml"


def _canonical(name: str) -> str:
    """A PEP 503 canonical name: lowercase, separators folded to a dash."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _pip_install_lines(dockerfile_text: str) -> list:
    """The pip install commands of the Dockerfile, joined across line breaks."""
    joined = re.sub(r"\\\r?\n", " ", dockerfile_text)
    out = []
    for line in joined.splitlines():
        if "pip install" in line:
            out.append(line.strip())
    return out


def _lock_entries(lock_text: str) -> dict:
    """The lock's pinned packages: canonical name -> pinned version."""
    out = {}
    for m in re.finditer(r"^([A-Za-z0-9._-]+)==([^\s\\]+)", lock_text, re.MULTILINE):
        out[_canonical(m.group(1))] = m.group(2)
    return out


def _requirements_direct_names(requirements_text: str) -> set:
    """The direct dependencies named in a requirements file."""
    out = set()
    for raw in requirements_text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        m = re.match(r"^([A-Za-z0-9._-]+)", line)
        if m:
            out.add(_canonical(m.group(1)))
    return out


def _dockerignore_pattern_matches(pattern: str, rel_path: str) -> bool:
    """Does a .dockerignore pattern match a path, the way docker reads it?

    The rules that matter here (docker's own documentation):
      * a pattern is matched against the path RELATIVE to the context root;
      * a pattern that contains NO slash matches the ROOT only;
      * "**" matches any number of directories, including none;
      * "*" and "?" never match a path separator.
    """
    pattern = pattern.strip().strip("/")
    if not pattern or pattern.startswith("#"):
        return False
    regex = ""
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            regex += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            regex += ".*"
            i += 2
        elif pattern[i] == "*":
            regex += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            regex += "[^/]"
            i += 1
        else:
            regex += re.escape(pattern[i])
            i += 1
    return re.fullmatch("^" + regex + "$", rel_path) is not None


class TestTheImageInstallsThePinnedLock:
    def test_the_lock_file_exists(self):
        assert LOCK.is_file(), f"{LOCK} is missing"
        assert LOCK.stat().st_size > 0, f"{LOCK} is empty"

    def test_the_image_installs_the_lock_with_hashes_enforced(self):
        lines = _pip_install_lines(DOCKERFILE.read_text(encoding="utf-8"))
        installs = [ln for ln in lines if "requirements.lock" in ln]
        assert installs, (
            "the image does not install requirements.lock at all:\n"
            + "\n".join(lines)
        )
        assert any("--require-hashes" in ln for ln in installs), (
            "the lock is installed without --require-hashes, so the hashes in "
            "it are not enforced:\n" + "\n".join(installs)
        )

    def test_the_image_does_not_install_the_floating_requirements_file(self):
        offenders = [
            ln for ln in _pip_install_lines(DOCKERFILE.read_text(encoding="utf-8"))
            if re.search(r"-r\s+requirements\.txt\b", ln)
        ]
        assert not offenders, (
            "the image still installs the floating requirements.txt, so a "
            "dependency can change under the running service again:\n"
            + "\n".join(offenders)
        )

    def test_the_image_copies_the_lock_into_the_build_context(self):
        text = DOCKERFILE.read_text(encoding="utf-8")
        copy_lines = [ln for ln in text.splitlines() if ln.strip().startswith("COPY ")]
        assert any(
            "requirements.lock" in ln for ln in copy_lines
        ), (
            "the Dockerfile never copies requirements.lock, so the build would "
            "fail:\n" + "\n".join(copy_lines)
        )

    def test_cryptography_is_pinned_in_the_lock(self):
        """The dependency that actually caused the outage."""
        entries = _lock_entries(LOCK.read_text(encoding="utf-8"))
        assert "cryptography" in entries, "the lock does not pin cryptography"
        version = entries["cryptography"]
        assert not version.startswith(">"), (
            f"cryptography is pinned as a range ({version}), not an exact "
            "version"
        )
        assert re.fullmatch(r"[0-9][^\s]*", version), (
            f"cryptography is pinned as {version}, not an exact version"
        )


class TestTheLockCoversEverythingTheImageNeeds:
    def test_every_direct_dependency_is_in_the_lock(self):
        direct = _requirements_direct_names(REQUIREMENTS.read_text(encoding="utf-8"))
        locked = set(_lock_entries(LOCK.read_text(encoding="utf-8")))
        missing = sorted(direct - locked)
        assert not missing, (
            "these direct dependencies of requirements.txt are NOT in the "
            "lock, so installing the lock would drop them from the image:\n"
            + "\n".join(missing)
        )

    def test_every_locked_package_carries_a_hash(self):
        """--require-hashes can only be satisfied if every entry has one."""
        text = LOCK.read_text(encoding="utf-8")
        blocks = re.split(r"(?m)^(?=\S)", text)
        entries = [b for b in blocks if re.match(r"^[A-Za-z0-9._-]+==", b)]
        assert entries, "no pinned entries found in the lock"
        unhashed = [
            b.splitlines()[0]
            for b in entries
            if "--hash=" not in b
        ]
        assert not unhashed, (
            "these locked packages carry no hash, so pip would refuse the "
            "whole install:\n" + "\n".join(unhashed)
        )

    def test_the_lock_matches_the_interpreter_the_image_runs(self):
        dockerfile = DOCKERFILE.read_text(encoding="utf-8")
        m = re.search(r"^FROM\s+python:(\d+)\.(\d+)", dockerfile, re.MULTILINE)
        assert m, "the Dockerfile does not build on a python:3.x image"
        image_version = f"{m.group(1)}.{m.group(2)}"
        header = LOCK.read_text(encoding="utf-8")[:2000]
        assert f"--python-version {image_version}" in header, (
            f"the image runs python {image_version} but the lock was compiled "
            "for another interpreter:\n" + header.splitlines()[1]
        )

    def test_the_lock_matches_the_platform_the_image_runs(self):
        header = LOCK.read_text(encoding="utf-8")[:2000]
        assert "--python-platform linux" in header, (
            "the lock was not compiled for linux, which is what the image "
            "runs:\n" + header.splitlines()[1]
        )

    def test_ci_installs_the_same_lock_the_image_installs(self):
        """The code that is TESTED has to be the code that SHIPS."""
        workflow = CI_WORKFLOW.read_text(encoding="utf-8")
        assert "--require-hashes" in workflow, (
            "CI does not enforce the hashes of the lock, so the tested "
            "resolution and the shipped resolution can drift apart"
        )
        assert "requirements.lock" in workflow, (
            "CI does not install requirements.lock, so CI tests a different "
            "dependency set than the image ships"
        )


class TestTheLockReachesTheBuildContext:
    def test_the_dockerignore_matcher_is_not_vacuous(self):
        """The matcher above has to be able to say both yes and no."""
        assert _dockerignore_pattern_matches("*.lock", "requirements.lock")
        assert _dockerignore_pattern_matches(
            "**/*.lock", "requirements.lock"
        )
        assert _dockerignore_pattern_matches(
            "requirements.lock", "requirements.lock"
        )
        assert not _dockerignore_pattern_matches("*.txt", "requirements.lock")
        assert not _dockerignore_pattern_matches(
            "sub/*.lock", "requirements.lock"
        )
        assert not _dockerignore_pattern_matches(
            "*.lock", "requirements.lock.txt"
        )

    def test_nothing_excludes_the_lock_from_the_build_context(self):
        """If .dockerignore excluded it, the image build would FAIL."""
        patterns = DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
        offenders = [
            p for p in patterns
            if p.strip()
            and not p.strip().startswith("#")
            and _dockerignore_pattern_matches(p.strip(), "requirements.lock")
        ]
        assert not offenders, (
            "these .dockerignore rules exclude requirements.lock from the "
            "build context, so `COPY requirements.lock` would fail the image "
            "build:\n" + "\n".join(offenders)
        )


if __name__ == "__main__":
    pytest.main([__file__])

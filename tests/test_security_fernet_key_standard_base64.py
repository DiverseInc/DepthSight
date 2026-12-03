# tests/test_security_fernet_key_standard_base64.py
"""
Regression test for the 2026-12-02 production outage.

api/security.py built its Fernet instances with `Fernet(key.encode())`.
cryptography 51.0.0 validates that key against a STRICT url-safe base64
alphabet, so a key stored as STANDARD base64 (which can contain '+' or '/')
raises at IMPORT time:

    ValueError: Fernet key must be 32 url-safe base64-encoded bytes.

api, bot, celery_worker and websocket all import api.security, so one bad
alphabet crash-looped every API process (public API 502, frontend still 200).

The key VALUE was never wrong: translating '+' -> '-' and '/' -> '_' yields the
very same 32 raw bytes, so everything encrypted before the outage still
decrypts. These tests pin that behaviour:

  * a STANDARD base64 key (with a real '+') imports and encrypts/decrypts,
  * data encrypted under the url-safe form of the same key still decrypts,
  * the comma-separated multi-key list still encrypts with the FIRST key and
    decrypts with ALL of them,
  * an already url-safe key still works,
  * a key that does not decode to exactly 32 bytes still raises ValueError.

The probe runs in a subprocess because api/security.py raises at import time,
so the failure is observed exactly the way production saw it.
"""

import base64
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet, InvalidToken

REPO_ROOT = Path(__file__).resolve().parent.parent

_PLAINTEXT = "depthsight-fernet-probe"

# Runs in a child interpreter with API_ENCRYPTION_KEY set in its environment.
# Any failure (including the import-time ValueError) is reported as JSON so the
# assertion message carries the real reason instead of a bare exit code.
_PROBE = r"""
import json
import os
import sys

mode = os.environ.get("PROBE_MODE", "import_only")

try:
    import api.security as security
except Exception as exc:
    print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}))
    sys.exit(0)

try:
    if mode == "import_only":
        payload = {"ok": True}
    elif mode == "roundtrip":
        token = security.encrypt_data(os.environ["PROBE_PLAINTEXT"])
        payload = {
            "ok": True,
            "token": token,
            "roundtrip": security.decrypt_data(token),
        }
    elif mode == "decrypt":
        payload = {
            "ok": True,
            "decrypted": security.decrypt_data(os.environ["PROBE_CIPHERTEXT"]),
        }
    else:
        payload = {"ok": False, "error": f"unknown PROBE_MODE {mode}"}
except Exception as exc:
    payload = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

print(json.dumps(payload))
"""


def _throwaway_standard_key(label: str, length: int = 32) -> str:
    """A throwaway key whose STANDARD base64 encoding really contains a '+'."""
    for seed in range(1000):
        raw = hashlib.sha256(f"{label}:{seed}".encode()).digest()[:length]
        encoded = base64.b64encode(raw).decode("ascii")
        if "+" in encoded:
            return encoded
    raise AssertionError(f"no standard base64 key containing '+' found for {label}")


def _to_urlsafe(key: str) -> str:
    """The url-safe spelling of the SAME key material."""
    return key.replace("+", "-").replace("/", "_")


def _run_probe(env_overrides: dict) -> dict:
    """Import api.security in a child process and report what happened."""
    env = os.environ.copy()
    env.update(env_overrides)
    env["JWT_SECRET_KEY"] = "fernet-probe-jwt-secret"
    env.setdefault("PROBE_PLAINTEXT", _PLAINTEXT)

    completed = subprocess.run(
        [sys.executable, "-c", _PROBE],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )

    try:
        payload = json.loads(completed.stdout.strip())
    except json.JSONDecodeError:
        pytest.fail(
            "the api.security probe produced no JSON result\n"
            f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
        )

    if payload.get("ok") is False:
        payload["stderr"] = completed.stderr
    return payload


def test_standard_base64_key_imports_api_security():
    """The outage case: a STANDARD base64 key must not crash the import."""
    key = _throwaway_standard_key("import")
    assert "+" in key, "the probe key must really contain a '+'"

    payload = _run_probe({"API_ENCRYPTION_KEY": key})

    assert payload.get("ok"), payload


def test_standard_base64_key_encrypts_and_decrypts():
    key = _throwaway_standard_key("roundtrip")
    assert "+" in key, "the probe key must really contain a '+'"

    payload = _run_probe(
        {"API_ENCRYPTION_KEY": key, "PROBE_MODE": "roundtrip"}
    )

    assert payload.get("ok"), payload
    assert payload["roundtrip"] == _PLAINTEXT


def test_data_encrypted_with_the_url_safe_form_still_decrypts():
    """The fix must not change the key material, only its spelling."""
    standard = _throwaway_standard_key("cross")
    urlsafe = _to_urlsafe(standard)

    assert base64.b64decode(standard) == base64.urlsafe_b64decode(urlsafe)

    legacy_token = Fernet(urlsafe.encode()).encrypt(b"legacy-secret").decode()

    payload = _run_probe(
        {
            "API_ENCRYPTION_KEY": standard,
            "PROBE_MODE": "decrypt",
            "PROBE_CIPHERTEXT": legacy_token,
        }
    )

    assert payload.get("ok"), payload
    assert payload["decrypted"] == "legacy-secret"


def test_multi_key_list_decrypts_with_the_fallback_key():
    first = _throwaway_standard_key("multi-first")
    fallback = _to_urlsafe(_throwaway_standard_key("multi-fallback"))
    assert "+" in first, "the first probe key must really contain a '+'"

    legacy_token = Fernet(fallback.encode()).encrypt(b"legacy-value").decode()

    payload = _run_probe(
        {
            "API_ENCRYPTION_KEY": f"{first},{fallback}",
            "PROBE_MODE": "decrypt",
            "PROBE_CIPHERTEXT": legacy_token,
        }
    )

    assert payload.get("ok"), payload
    assert payload["decrypted"] == "legacy-value"


def test_multi_key_list_encrypts_with_the_first_key():
    first = _throwaway_standard_key("multi-first")
    fallback = _to_urlsafe(_throwaway_standard_key("multi-fallback"))

    payload = _run_probe(
        {
            "API_ENCRYPTION_KEY": f"{first},{fallback}",
            "PROBE_MODE": "roundtrip",
        }
    )

    assert payload.get("ok"), payload

    token = payload["token"].encode()
    assert Fernet(_to_urlsafe(first).encode()).decrypt(token) == _PLAINTEXT.encode()
    with pytest.raises(InvalidToken):
        Fernet(fallback.encode()).decrypt(token)


def test_url_safe_key_still_works():
    urlsafe = _to_urlsafe(_throwaway_standard_key("urlsafe"))
    assert "+" not in urlsafe and "/" not in urlsafe

    payload = _run_probe(
        {"API_ENCRYPTION_KEY": urlsafe, "PROBE_MODE": "roundtrip"}
    )

    assert payload.get("ok"), payload
    assert payload["roundtrip"] == _PLAINTEXT


def test_key_that_does_not_decode_to_32_bytes_still_raises():
    """A wrong-length key must still be refused, not silently accepted."""
    short = _throwaway_standard_key("too-short", length=31)
    assert "+" in short, "the probe key must really contain a '+'"

    payload = _run_probe({"API_ENCRYPTION_KEY": short})

    assert not payload.get("ok"), payload
    assert "ValueError" in payload["error"], payload
    assert "Fernet key must be 32" in payload["error"], payload


def test_key_that_is_not_base64_at_all_still_raises():
    payload = _run_probe({"API_ENCRYPTION_KEY": "not-a-fernet-key"})

    assert not payload.get("ok"), payload
    assert "ValueError" in payload["error"], payload
    assert "Fernet key must be 32" in payload["error"], payload

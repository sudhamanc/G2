"""Runtime Secrets Manager credential fetch with an ARN-keyed cache (task 2.2).

The runtime fetches a model provider credential by the resolved profile's
``secretReference`` through ``GetSecretValue`` and keeps it in memory only
(design › Profile resolution to LiteLLM; threat-model T-11 / I-3). Entries are
keyed by the secret reference (ARN) with a 300 second TTL: a hit inside the
TTL performs no store call, a changed reference is fetched immediately and an
expired entry is re-fetched.

The credential value is returned as a ``SecretStr`` so its text and repr forms
hide it; it is never logged, echoed in an error or written anywhere.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

from botocore.exceptions import ClientError
from pydantic import SecretStr

__all__ = [
    "CACHE_TTL_SECONDS",
    "SecretFetchError",
    "SecretsCache",
    "get_secret_value",
    "reset_cache",
]

#: ARN-keyed credential cache TTL (design › Profile resolution to LiteLLM).
CACHE_TTL_SECONDS = 300.0

#: ``(secret_reference) -> SecretString`` (the injected seam / Secrets Manager).
SecretReader = Callable[[str], str]
Clock = Callable[[], float]


class SecretFetchError(Exception):
    """A secret could not be fetched or does not exist.

    ``code`` carries the runtime configuration-error code:
    ``SecretReferenceMissing`` when the reference does not exist and
    ``SecretStoreUnavailable`` when the store cannot confirm it. The message
    names only the secret reference identifier — never a value or AWS error.
    """

    def __init__(self, code: str, reference: str) -> None:
        self.code = code
        self.reference = reference
        if code == "SecretReferenceMissing":
            message = f"secret reference '{reference}' was not found"
        else:
            message = f"secret store unavailable for reference '{reference}'"
        self.message = message
        super().__init__(message)


def _read_secret_from_secrets_manager(reference: str) -> str:
    """Production secret reader: ``GetSecretValue`` for the reference."""
    import boto3

    client = boto3.client("secretsmanager")
    response = client.get_secret_value(SecretId=reference)
    secret = response.get("SecretString")
    if not isinstance(secret, str) or not secret:
        raise RuntimeError("secret response carried no SecretString")
    return secret


class SecretsCache:
    """Process-local credential cache keyed by the secret reference (ARN)."""

    def __init__(
        self,
        *,
        reader: SecretReader | None = None,
        clock: Clock = time.monotonic,
        ttl_s: float = CACHE_TTL_SECONDS,
    ) -> None:
        self._reader = reader
        self._clock = clock
        self._ttl_s = ttl_s
        self._entries: dict[str, tuple[SecretStr, float]] = {}
        self._lock = threading.Lock()

    def clear(self) -> None:
        """Drop every cached credential (test teardown)."""
        with self._lock:
            self._entries.clear()

    def get_secret_value(self, secret_reference: str) -> SecretStr:
        """Return the credential for ``secret_reference``, fetching on a miss."""
        if not isinstance(secret_reference, str) or not secret_reference.strip():
            raise SecretFetchError("SecretReferenceMissing", str(secret_reference))

        with self._lock:
            now = self._clock()
            cached = self._entries.get(secret_reference)
            if cached is not None and cached[1] > now:
                return cached[0]
            self._drop_expired(now)
            secret = self._fetch(secret_reference)
            self._entries[secret_reference] = (secret, now + self._ttl_s)
            return secret

    def _drop_expired(self, now: float) -> None:
        for reference in list(self._entries):
            if self._entries[reference][1] <= now:
                del self._entries[reference]

    def _fetch(self, secret_reference: str) -> SecretStr:
        reader = self._reader or _read_secret_from_secrets_manager
        failure_code: str | None = None
        raw: Any = None
        try:
            raw = reader(secret_reference)
        except ClientError as exc:
            error_code = str(exc.response.get("Error", {}).get("Code", ""))
            if error_code == "ResourceNotFoundException":
                failure_code = "SecretReferenceMissing"
            else:
                failure_code = "SecretStoreUnavailable"
        except Exception:  # noqa: BLE001 — name only the configuration code
            failure_code = "SecretStoreUnavailable"
        if failure_code is not None:
            raise SecretFetchError(failure_code, secret_reference)
        if not isinstance(raw, str) or not raw:
            raise SecretFetchError("SecretStoreUnavailable", secret_reference)
        return SecretStr(raw)


#: Process-level default cache (one per warm runtime environment).
_default_cache: SecretsCache | None = None


def get_secret_value(secret_reference: str) -> SecretStr:
    """Fetch a credential through the process default cache."""
    global _default_cache
    if _default_cache is None:
        _default_cache = SecretsCache()
    return _default_cache.get_secret_value(secret_reference)


def reset_cache() -> None:
    """Drop the process default cache (test teardown)."""
    global _default_cache
    _default_cache = None

"""Runtime Secrets Manager credential cache (task 2.2).

Covers design › Profile resolution to LiteLLM › ``runtime/secrets_cache.py``
and threat-model T-11 / I-3: the ARN-keyed memory cache with a 300 s TTL,
immediate re-fetch when the reference changes, the ``SecretReferenceMissing``
/ ``SecretStoreUnavailable`` error mapping, and the rule that the credential
value never appears in a log record, exception text or textual return value.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from botocore.exceptions import ClientError

REF_A = "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-fast-a1b2c3"
REF_B = (
    "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-reasoning-d4e5f6"
)
SECRET = "test-secret-value"
ROTATED = "test-secret-value-rotated"
SECRET_B = "second-secret-value"


def _secrets_cache() -> Any:
    from galaxy_sample_agent.runtime import secrets_cache

    return secrets_cache


class FakeReader:
    def __init__(self, values: dict[str, str], raises: Exception | None = None) -> None:
        self.values = values
        self.raises = raises
        self.reads: list[str] = []

    def __call__(self, reference: str) -> str:
        self.reads.append(reference)
        if self.raises is not None:
            raise self.raises
        return self.values[reference]


class FakeClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _cache(
    module: Any,
    reader: FakeReader,
    clock: FakeClock,
) -> Any:
    return module.SecretsCache(reader=reader, clock=clock)


def _client_error(code: str, message: str = "aws error body") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "GetSecretValue")


def test_secrets_cache__cache_hit_ttl_expiry_and_reference_change_refetch() -> None:
    module = _secrets_cache()
    assert module.CACHE_TTL_SECONDS == 300.0

    reader = FakeReader({REF_A: SECRET, REF_B: SECRET_B})
    clock = FakeClock(1_000.0)
    cache = _cache(module, reader, clock)

    first = cache.get_secret_value(REF_A)
    assert first.get_secret_value() == SECRET
    assert reader.reads == [REF_A]

    # Cache hit inside the TTL: no second store read.
    clock.now = 1_299.9
    assert cache.get_secret_value(REF_A).get_secret_value() == SECRET
    assert reader.reads == [REF_A]

    # TTL boundary: the entry is expired and the rotated value is fetched.
    reader.values[REF_A] = ROTATED
    clock.now = 1_300.0
    assert cache.get_secret_value(REF_A).get_secret_value() == ROTATED
    assert reader.reads == [REF_A, REF_A]

    # A changed ARN is a miss and is fetched immediately.
    clock.now = 1_300.0
    assert cache.get_secret_value(REF_B).get_secret_value() == SECRET_B
    assert reader.reads == [REF_A, REF_A, REF_B]

    # The earlier reference is still a hit within its fresh TTL.
    assert cache.get_secret_value(REF_A).get_secret_value() == ROTATED
    assert reader.reads == [REF_A, REF_A, REF_B]


def test_secrets_cache__returned_credential_hides_the_value_in_text_and_repr() -> None:
    module = _secrets_cache()
    reader = FakeReader({REF_A: SECRET})
    cache = _cache(module, reader, FakeClock())

    credential = cache.get_secret_value(REF_A)

    assert credential.get_secret_value() == SECRET
    assert SECRET not in str(credential)
    assert SECRET not in repr(credential)
    assert str(credential) == "**********"


def test_secrets_cache__resource_not_found_maps_to_secret_reference_missing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    module = _secrets_cache()
    error = _client_error("ResourceNotFoundException", f"secret body carrying {SECRET}")
    reader = FakeReader({REF_A: SECRET}, raises=error)
    cache = _cache(module, reader, FakeClock())

    with pytest.raises(module.SecretFetchError) as exc_info:
        cache.get_secret_value(REF_A)

    assert exc_info.value.code == "SecretReferenceMissing"
    assert REF_A in str(exc_info.value)
    assert SECRET not in str(exc_info.value)
    assert SECRET not in repr(exc_info.value)
    assert SECRET not in caplog.text
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    for record in caplog.records:
        assert SECRET not in record.getMessage()
        assert SECRET not in repr(record.__dict__)

    # A failed fetch is not cached: the next call reads the store again.
    reader.raises = None
    assert cache.get_secret_value(REF_A).get_secret_value() == SECRET
    assert reader.reads == [REF_A, REF_A]


@pytest.mark.parametrize(
    "failure",
    [
        _client_error("AccessDeniedException", f"denied {SECRET}"),
        _client_error("ThrottlingException", f"throttled {SECRET}"),
        TimeoutError(SECRET),
        OSError(f"connection reset while reading {SECRET}"),
        RuntimeError(f"unexpected store failure {SECRET}"),
    ],
    ids=["access-denied", "throttled", "timeout", "connection", "unexpected"],
)
def test_secrets_cache__store_failure_maps_to_secret_store_unavailable(
    failure: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    module = _secrets_cache()
    reader = FakeReader({}, raises=failure)
    cache = _cache(module, reader, FakeClock())

    with pytest.raises(module.SecretFetchError) as exc_info:
        cache.get_secret_value(REF_A)

    assert exc_info.value.code == "SecretStoreUnavailable"
    assert REF_A in str(exc_info.value)
    assert SECRET not in str(exc_info.value)
    assert SECRET not in repr(exc_info.value)
    assert SECRET not in str(exc_info.value.args)
    assert SECRET not in caplog.text
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


@pytest.mark.parametrize("reference", ["", "   "])
def test_secrets_cache__blank_reference_is_rejected_without_reading_the_store(
    reference: str,
) -> None:
    module = _secrets_cache()
    reader = FakeReader({REF_A: SECRET})
    cache = _cache(module, reader, FakeClock())

    with pytest.raises(module.SecretFetchError) as exc_info:
        cache.get_secret_value(reference)

    assert exc_info.value.code == "SecretReferenceMissing"
    assert reader.reads == []


@pytest.mark.parametrize("response_value", ["", None, 123])
def test_secrets_cache__store_response_without_a_secret_string_is_unavailable(
    response_value: Any,
) -> None:
    module = _secrets_cache()

    class OddReader:
        def __call__(self, reference: str) -> Any:
            return response_value

    cache = _cache(module, OddReader(), FakeClock())  # type: ignore[arg-type]

    with pytest.raises(module.SecretFetchError) as exc_info:
        cache.get_secret_value(REF_A)

    assert exc_info.value.code == "SecretStoreUnavailable"
    assert SECRET not in str(exc_info.value)


def test_secrets_cache__module_level_cache_rejects_a_blank_reference_and_resets() -> (
    None
):
    module = _secrets_cache()
    module.reset_cache()

    with pytest.raises(module.SecretFetchError) as exc_info:
        module.get_secret_value("   ")
    assert exc_info.value.code == "SecretReferenceMissing"

    module.reset_cache()

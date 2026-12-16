"""Injectable dependency seams for the fulfillment simulators.

The store, the Secrets Manager client (the API key and the registry entry's
callback secret), the callback-lane SQS sender, the callback HTTP transport,
the clock and the URL guard are reached through module-level seams that unit
tests replace with fakes. In production the seams are ``None`` and the real
clients are built lazily on first use.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from typing import Any

from fulfillment_core.store import FulfillmentStore, epoch_ms_now

__all__ = [
    "get_clock",
    "get_sleeper",
    "get_sqs",
    "get_store",
    "get_url_validator",
    "reset",
    "set_clock",
    "set_secrets",
    "set_sleeper",
    "set_sqs",
    "set_store",
    "set_url_validator",
]

_store: FulfillmentStore | None = None
_secrets_client: Any | None = None
_sqs_client: Any | None = None
_clock: Callable[[], int] | None = None
_sleeper: Callable[[float], None] | None = None
_url_validator: Callable[[str], None] | None = None


def get_store() -> FulfillmentStore:
    """The simulator's run-state store (lazy boto3 in production)."""
    global _store
    if _store is None:
        table_name = os.environ.get("SIM_STATE_TABLE_NAME", "")
        if not table_name:
            raise RuntimeError("SIM_STATE_TABLE_NAME is required")
        _store = FulfillmentStore(table_name)
    return _store


def set_store(store: FulfillmentStore | None) -> None:
    global _store
    _store = store


def get_secrets() -> Any:
    """The Secrets Manager client (lazy boto3 in production)."""
    global _secrets_client
    if _secrets_client is None:
        import boto3

        _secrets_client = boto3.client("secretsmanager", region_name="us-east-2")
    return _secrets_client


def set_secrets(client: Any | None) -> None:
    global _secrets_client
    _secrets_client = client


def get_sqs() -> Any:
    """The SQS client (lazy boto3 in production)."""
    global _sqs_client
    if _sqs_client is None:
        import boto3

        _sqs_client = boto3.client("sqs", region_name="us-east-2")
    return _sqs_client


def set_sqs(client: Any | None) -> None:
    global _sqs_client
    _sqs_client = client


def get_clock() -> Callable[[], int]:
    """The epoch-millis clock (injectable for the determinism tests)."""
    return _clock if _clock is not None else epoch_ms_now


def set_clock(clock: Callable[[], int] | None) -> None:
    global _clock
    _clock = clock


def get_sleeper() -> Callable[[float], None]:
    """The sleep seam (the ``timeout`` hold and the injected latency; tests
    replace it with a no-op recorder)."""
    return _sleeper if _sleeper is not None else time.sleep


def set_sleeper(sleeper: Callable[[float], None] | None) -> None:
    global _sleeper
    _sleeper = sleeper


def get_url_validator() -> Callable[[str], None]:
    """The URL-guard seam (``url_guard.validate_callback_url`` in production;
    a stub in the loopback-receiver tests — the m-0244 precedent)."""
    if _url_validator is not None:
        return _url_validator
    from fulfillment_core.url_guard import validate_callback_url

    return validate_callback_url


def set_url_validator(validator: Callable[[str], None] | None) -> None:
    global _url_validator
    _url_validator = validator


def reset() -> None:
    """Restore the production seams (test teardown)."""
    global _store, _secrets_client, _sqs_client, _clock, _sleeper, _url_validator
    _store = None
    _secrets_client = None
    _sqs_client = None
    _clock = None
    _sleeper = None
    _url_validator = None

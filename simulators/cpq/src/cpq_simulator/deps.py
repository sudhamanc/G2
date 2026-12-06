"""Injectable dependency seams (design › Handlers — thin parse → domain → map).

Every external edge the handlers touch — the run-state store, the target
client, the M2M token provider, Secrets Manager, the async channel clients
(SQS / EventBridge) and the sleep used for injected latency and backoff — is
reached through a module-level seam that unit tests replace with a fake. In
production the seams are ``None`` and the real implementation is built lazily
on first use.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from cpq_simulator import config
from cpq_simulator.store import CpqSimulatorStore
from cpq_simulator.target_client import TargetClient

__all__ = [
    "get_events",
    "get_secrets",
    "get_sleep",
    "get_sqs",
    "get_store",
    "get_target_client",
    "get_token_provider",
    "reset",
    "set_events",
    "set_secrets",
    "set_sleep",
    "set_sqs",
    "set_store",
    "set_target_client",
    "set_token_provider",
]

_store: CpqSimulatorStore | None = None
_target_client: TargetClient | None = None
_token_provider: Callable[[], str] | None = None
_secrets: Any | None = None
_sqs: Any | None = None
_events: Any | None = None
_sleep: Callable[[float], None] = time.sleep


def get_store() -> CpqSimulatorStore:
    """The run-state store (built lazily from ``CPQ_STATE_TABLE_NAME``)."""
    global _store
    if _store is None:
        table = config.state_table_name()
        if not table:
            raise RuntimeError(
                "CPQ_STATE_TABLE_NAME is required for the CPQ simulator store"
            )
        _store = CpqSimulatorStore(table)
    return _store


def set_store(store: CpqSimulatorStore | None) -> None:
    global _store
    _store = store


def get_target_client() -> TargetClient:
    """The sync target client (built lazily with the M2M token provider)."""
    global _target_client
    if _target_client is None:
        # The client calls the provider per request and uses the RESULT as
        # the bearer string, so it must be wired with a callable that
        # RETURNS the token. Passing ``get_token_provider`` itself (board
        # m-0239) made the client send ``Bearer <function get_token at
        # 0x...>`` — the provider returns a callable, not the token, and the
        # stub rejected it with 401 InvalidToken. The wrapper resolves the
        # provider at request time, so the seam stays swappable and the
        # token is resolved per request (m2m caches it 55 min).
        _target_client = TargetClient(token_provider=lambda: get_token_provider()())
    return _target_client


def set_target_client(client: TargetClient | None) -> None:
    global _target_client
    _target_client = client


def get_token_provider() -> Callable[[], str]:
    """The M2M token provider (client-credentials grant, 55-min cache)."""
    from cpq_simulator import m2m

    global _token_provider
    if _token_provider is None:
        _token_provider = m2m.get_token
    return _token_provider


def set_token_provider(provider: Callable[[], str] | None) -> None:
    global _token_provider
    _token_provider = provider


def get_secrets() -> Any:
    """The Secrets Manager client (built lazily)."""
    global _secrets
    if _secrets is None:
        import boto3

        _secrets = boto3.client("secretsmanager")
    return _secrets


def set_secrets(client: Any | None) -> None:
    global _secrets
    _secrets = client


def get_sqs() -> Any:
    """The SQS client (built lazily; the async channel)."""
    global _sqs
    if _sqs is None:
        import boto3

        _sqs = boto3.client("sqs")
    return _sqs


def set_sqs(client: Any | None) -> None:
    global _sqs
    _sqs = client


def get_events() -> Any:
    """The EventBridge client (built lazily; the async channel)."""
    global _events
    if _events is None:
        import boto3

        _events = boto3.client("events")
    return _events


def set_events(client: Any | None) -> None:
    global _events
    _events = client


def get_sleep() -> Callable[[float], None]:
    """The sleep used for injected latency and backoff (tests inject a no-op)."""
    return _sleep


def set_sleep(sleep: Callable[[float], None] | None) -> None:
    global _sleep
    _sleep = sleep if sleep is not None else time.sleep


def reset() -> None:
    """Drop every seam (test isolation)."""
    global _store, _target_client, _token_provider, _secrets, _sqs, _events, _sleep
    _store = None
    _target_client = None
    _token_provider = None
    _secrets = None
    _sqs = None
    _events = None
    _sleep = time.sleep

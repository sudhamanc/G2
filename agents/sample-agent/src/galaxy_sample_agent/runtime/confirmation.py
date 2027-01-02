"""Runtime-owned confirmation store (design › Confirmation protocol).

The store is ephemeral, process-local state (a lock-protected dict) keyed by
``(sessionId, sub)`` holding at most one live pending proposal and one live
accepted confirmation per key. It is **not** ADK session state and is never
rendered into the model context: the model, its tool-call arguments and tool
results have no code path that writes it.

- :func:`accept_confirmation` is the only entry that creates an accepted
  confirmation. The entrypoint calls it after the user token is verified, with
  the request envelope's ``confirm`` field. It requires ``confirm.approve is
  True`` and ``confirm.id`` equal to a live :class:`PendingConfirmation` for the
  same ``(sessionId, sub)``; a mismatch, an unknown id or an expired id raises
  :class:`ConfirmationMismatch` (HTTP 400 ``ConfirmationMismatch``) and changes
  nothing. The accepted record carries the runtime's stored canonical
  arguments hash — arguments are never re-read from the request (threat-model
  T-3).
- :meth:`ConfirmationStore.propose` stores the pending proposal when the gate
  refuses a side-effecting call for a missing confirmation. At most one pending
  proposal per key is kept; a new proposal replaces the previous one.
- Pending and accepted confirmations expire 600 s after creation
  (:data:`CONFIRMATION_TTL_SECONDS`), dropped lazily on access and by the
  per-invocation :meth:`ConfirmationStore.sweep`.
- An accepted confirmation is single use: the gate marks it consumed
  (:meth:`ConfirmationStore.consume`) on the successful gate evaluation, so a
  second identical call needs a fresh confirmation.
- :func:`args_hash` is ``sha256(canonical_arguments(arguments))`` with the
  design's canonical JSON (``sort_keys=True, separators=(",", ":"),
  ensure_ascii=True``); only JSON scalars/objects/arrays are accepted and
  non-serialisable values are rejected before hashing.
- :func:`idempotency_key` derives ``"idem-" +
  sha256(f"{sub}|{tool}|{argsHash}|{confirmation_id}").hexdigest()[:32]``, sent
  to the gateway as ``X-Galaxy-Idempotency-Key`` for side-effecting calls.
"""

from __future__ import annotations

import hashlib
import json
import math
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import Any, cast

__all__ = [
    "CONFIRMATION_TTL_SECONDS",
    "AcceptedConfirmation",
    "ConfirmChoice",
    "ConfirmationMismatch",
    "ConfirmationRequest",
    "ConfirmationStore",
    "InvalidArguments",
    "PendingConfirmation",
    "accept_confirmation",
    "args_hash",
    "canonical_arguments",
    "idempotency_key",
]

#: Pending and accepted confirmations expire 600 s after creation.
CONFIRMATION_TTL_SECONDS = 600.0


class InvalidArguments(ValueError):
    """Tool arguments are not JSON scalars/objects/arrays (rejected pre-hash)."""


class ConfirmationMismatch(Exception):
    """Confirmation id unknown, expired or not matching a live proposal.

    Maps to HTTP 400 ``{"error":{"code":"ConfirmationMismatch"}}`` with no
    state change (design › Confirmation protocol).
    """

    code = "ConfirmationMismatch"
    http_status = 400

    def __init__(
        self, message: str = "confirmation does not match a live proposal"
    ) -> None:
        super().__init__(message)


@dataclass(frozen=True)
class PendingConfirmation:
    id: str
    sessionId: str
    sub: str
    tool: str
    arguments: dict[str, Any]
    argsHash: str
    correlationId: str
    createdAt: float
    expiresAt: float


@dataclass(frozen=True)
class AcceptedConfirmation:
    id: str
    sessionId: str
    sub: str
    tool: str
    argsHash: str
    correlationId: str
    createdAt: float
    expiresAt: float
    consumedAt: float | None = None


@dataclass(frozen=True)
class ConfirmChoice:
    """The request envelope's ``confirm`` field: opaque id plus approve flag."""

    id: str
    approve: bool


@dataclass(frozen=True)
class ConfirmationRequest:
    """The confirmation-relevant part of one verified user request turn."""

    sessionId: str
    sub: str
    correlationId: str
    confirm: ConfirmChoice | None = None


def _json_safe(value: Any) -> Any:
    """Validate and normalise one JSON value (scalars, objects and arrays only).

    Raises :class:`InvalidArguments` for anything a JSON document cannot carry
    (non-string object keys, non-finite numbers, tuples, sets, bytes, arbitrary
    objects) so non-serialisable arguments are rejected before hashing.
    """
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise InvalidArguments("arguments must be JSON values")
        return value
    if isinstance(value, Mapping):
        normalised: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise InvalidArguments("arguments must be JSON values")
            normalised[key] = _json_safe(item)
        return normalised
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    raise InvalidArguments("arguments must be JSON values")


def canonical_arguments(arguments: Mapping[str, Any]) -> str:
    """Return the canonical JSON text of tool arguments.

    ``json.dumps(arguments, sort_keys=True, separators=(",", ":"),
    ensure_ascii=True)`` over validated JSON values (design › Confirmation
    protocol). Never includes a representation of a rejected value in its
    error.
    """
    if not isinstance(arguments, Mapping):
        raise InvalidArguments("arguments must be JSON values")
    normalised = _json_safe(arguments)
    return json.dumps(
        normalised,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )


def args_hash(arguments: Mapping[str, Any]) -> str:
    """``sha256(canonical_json(arguments))`` as lower-case hex."""
    canonical = canonical_arguments(arguments)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def idempotency_key(sub: str, tool: str, args_hash: str, confirmation_id: str) -> str:
    """Derive the side-effecting call's idempotency key.

    ``"idem-" + sha256(f"{sub}|{tool}|{argsHash}|{confirmation_id}").hexdigest()[:32]``.
    Stable across retries of the same confirmed call and distinct across
    distinct confirmations, actions and users.
    """
    material = f"{sub}|{tool}|{args_hash}|{confirmation_id}"
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()
    return f"idem-{digest[:32]}"


class ConfirmationStore:
    """Process-local, lock-protected confirmation store keyed ``(sessionId, sub)``.

    The clock is injected (epoch seconds) so tests control expiry without
    sleeps; the composition point passes ``testing.seams.get_clock()`` or
    ``time.time``.
    """

    def __init__(self, *, clock: Callable[[], float] | None = None) -> None:
        self._clock: Callable[[], float] = clock if clock is not None else time.time
        self._lock = threading.RLock()
        self._pending: dict[tuple[str, str], PendingConfirmation] = {}
        self._accepted: dict[tuple[str, str], AcceptedConfirmation] = {}

    def now(self) -> float:
        """Return the store's current epoch seconds from the injected clock."""
        return float(self._clock())

    def _at(self, now: float | None) -> float:
        return self.now() if now is None else now

    def _live_pending_locked(
        self, key: tuple[str, str], at: float
    ) -> PendingConfirmation | None:
        """Return the live pending record for ``key``, lazily dropping expiry."""
        pending = self._pending.get(key)
        if pending is None:
            return None
        if pending.expiresAt <= at:
            del self._pending[key]
            return None
        return pending

    def _live_accepted_locked(
        self, key: tuple[str, str], at: float
    ) -> AcceptedConfirmation | None:
        """Return the live accepted record for ``key``, lazily dropping expiry."""
        accepted = self._accepted.get(key)
        if accepted is None:
            return None
        if accepted.expiresAt <= at:
            del self._accepted[key]
            return None
        return accepted

    def sweep(self, *, now: float | None = None) -> int:
        """Drop every expired pending and accepted record; return the count."""
        at = self._at(now)
        dropped = 0
        with self._lock:
            for key in list(self._pending):
                pending = self._pending[key]
                if pending.expiresAt <= at:
                    del self._pending[key]
                    dropped += 1
            for key in list(self._accepted):
                accepted = self._accepted[key]
                accepted_expires = accepted.expiresAt
                if accepted_expires <= at:
                    del self._accepted[key]
                    dropped += 1
        return dropped

    def propose(
        self,
        *,
        session_id: str,
        sub: str,
        tool: str,
        arguments: Mapping[str, Any],
        correlation_id: str,
        now: float | None = None,
    ) -> PendingConfirmation:
        """Store the pending proposal for ``(session_id, sub)``.

        Holds at most one live pending proposal per key: a new proposal replaces
        the previous one. The stored arguments are the canonical JSON copy,
        never the caller's mutable mapping.
        """
        canonical = canonical_arguments(arguments)
        stored_arguments = cast(dict[str, Any], json.loads(canonical))
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        at = self._at(now)
        key = (session_id, sub)
        pending = PendingConfirmation(
            id=str(uuid.uuid4()),
            sessionId=session_id,
            sub=sub,
            tool=tool,
            arguments=stored_arguments,
            argsHash=digest,
            correlationId=correlation_id,
            createdAt=at,
            expiresAt=at + CONFIRMATION_TTL_SECONDS,
        )
        with self._lock:
            self._live_pending_locked(key, at)
            self._pending[key] = pending
        return pending

    def pending_for(
        self, session_id: str, sub: str, *, now: float | None = None
    ) -> PendingConfirmation | None:
        """Return the live pending proposal for ``(session_id, sub)``, if any."""
        at = self._at(now)
        with self._lock:
            return self._live_pending_locked((session_id, sub), at)

    def accepted_for(
        self,
        session_id: str,
        sub: str,
        *,
        tool: str,
        args_hash: str,
        now: float | None = None,
    ) -> AcceptedConfirmation | None:
        """Return the live, unconsumed accepted confirmation matching the call.

        Matches iff ``tool`` and ``argsHash`` are equal, the record has not
        expired (``expiresAt > now``) and ``consumedAt is None``.
        """
        at = self._at(now)
        with self._lock:
            accepted = self._live_accepted_locked((session_id, sub), at)
            if accepted is None or accepted.consumedAt is not None:
                return None
            if accepted.tool != tool or accepted.argsHash != args_hash:
                return None
            return accepted

    def consume(
        self, accepted: AcceptedConfirmation, *, now: float | None = None
    ) -> AcceptedConfirmation:
        """Mark the accepted confirmation consumed (single use).

        Returns the stored record with ``consumedAt`` set to ``now``. Raises
        ``ValueError`` when the confirmation is no longer live or already
        consumed.
        """
        at = self._at(now)
        key = (accepted.sessionId, accepted.sub)
        with self._lock:
            stored = self._live_accepted_locked(key, at)
            if (
                stored is None
                or stored.id != accepted.id
                or stored.consumedAt is not None
            ):
                raise ValueError("confirmation is no longer live")
            consumed = replace(stored, consumedAt=at)
            self._accepted[key] = consumed
            return consumed

    def accept(
        self, request: ConfirmationRequest, *, now: float | None = None
    ) -> AcceptedConfirmation | None:
        """Move the matching live pending proposal to an accepted confirmation.

        This is the only path that creates an accepted confirmation. Without a
        ``confirm`` field the request is a normal turn and the store is
        unchanged (``None`` is returned). ``confirm.approve is not True`` or an
        id that is not the live pending proposal's id raises
        :class:`ConfirmationMismatch` with no state change.
        """
        if request.confirm is None:
            return None
        if request.confirm.approve is not True:
            raise ConfirmationMismatch("confirmation was not approved")
        at = self._at(now)
        key = (request.sessionId, request.sub)
        with self._lock:
            pending = self._live_pending_locked(key, at)
            if pending is None or pending.id != request.confirm.id:
                raise ConfirmationMismatch(
                    "confirmation id does not match a live proposal"
                )
            accepted = AcceptedConfirmation(
                id=pending.id,
                sessionId=pending.sessionId,
                sub=pending.sub,
                tool=pending.tool,
                argsHash=pending.argsHash,
                correlationId=request.correlationId,
                createdAt=at,
                expiresAt=at + CONFIRMATION_TTL_SECONDS,
                consumedAt=None,
            )
            self._accepted[key] = accepted
            del self._pending[key]
            return accepted


def accept_confirmation(
    request: ConfirmationRequest, store: ConfirmationStore
) -> AcceptedConfirmation | None:
    """The entrypoint's confirmation entry point (design › Confirmation protocol).

    Called only after the user token is verified. Delegates to
    :meth:`ConfirmationStore.accept`.
    """
    return store.accept(request)

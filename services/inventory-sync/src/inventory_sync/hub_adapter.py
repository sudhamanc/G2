"""The integration-hub seam (design §4, D5 — task 4.1).

The dispatch adapter is the **only** code that touches the hub: the
:class:`HubSeam` protocol is the three-part contract the HLD's D5 requires
from skeleton change 7 —

1. **invoke** — ``invoke(system_id, operation, payload, idempotency_key,
   correlation_id)`` → :class:`ConnectorResult`; the hub applies the registry
   entry's timeout, retry policy, rate limit and SSRF guard and forwards the
   caller's idempotency key so the SoT applies exactly once;
2. **signed callback** — the hub delivers the connector completion of an
   ``accepted`` result to ``POST /callbacks/inventory-sync`` (HMAC,
   :mod:`inventory_sync.callback`);
3. **status poll** — ``poll_status(...)`` → :class:`PollResult`, the sweeper's
   polling fallback for a late confirmation.

Two implementations: :class:`HttpHubSeam` (the real hub's REST API, wired when
``GALAXY_HUB_SEAM=http``) and the **test-scoped stub** — which lives under
``tests/`` (``tests/hub_stub.py``), is never deployed, and is retired when
skeleton change 7 lands (the stub is deleted, this module's protocol is what
change 7's hub must satisfy). No caller-supplied URL is ever fetched (T-8):
the only outbound target is the fixed ``GALAXY_HUB_URL`` from stack config.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Literal, Protocol, runtime_checkable

__all__ = [
    "APPLY_OPERATIONS",
    "DEFAULT_HUB_TIMEOUT_S",
    "HUB_TIMEOUT_ENV",
    "ConnectorError",
    "ConnectorResult",
    "HttpHubSeam",
    "HubSeam",
    "PollResult",
    "UnknownInventoryTypeError",
    "apply_operation",
]

#: The registry entry's apply operations — **one per inventory type** (D2
#: ruling, board m-2474 / design › Integration): the simulator (and any
#: vendor-like TMF system) keys the inventory type off the URL, so a single
#: product-path operation cannot serve service/resource bodies (a TMF638 body
#: posted to the product path 400s). The product operation name is preserved
#: verbatim (the delivered shape); the two new operations carry the same
#: shape (``transport: rest``, ``completion: sync``, ``externalRefPath:
#: $.id``) on the TMF638/639 collection paths. Every hub-seam call selects
#: the operation by the row's ``inventory_type``.
APPLY_OPERATIONS: dict[str, str] = {
    "product": "applyInventoryUpdate",
    "service": "applyServiceInventoryUpdate",
    "resource": "applyResourceInventoryUpdate",
}


class UnknownInventoryTypeError(ValueError):
    """A row's ``inventory_type`` has no declared apply operation — a registry
    configuration error, never retryable (D2 ruling)."""


def apply_operation(inventory_type: str) -> str:
    """The registry operation id for an inventory update, by inventory type
    (D2 ruling — every hub-seam call selects the per-type apply operation).

    Raises :class:`UnknownInventoryTypeError` for a type with no declared
    operation (a non-retryable configuration error — the dispatch callers
    map it to a permanent failure)."""
    try:
        return APPLY_OPERATIONS[str(inventory_type)]
    except KeyError:
        raise UnknownInventoryTypeError(
            f"no apply operation declared for inventory type {inventory_type!r}"
        ) from None


#: The seam's read timeout (seconds) and its environment override
#: (REV-IS-4 — the timeout budget must leave headroom below the calling
#: function's timeout: the API function is 30 s and runs the inline dispatch
#: synchronously after the accept transaction + publish, so a hub that hangs
#: for its full budget would consume the whole invocation and the caller
#: would get a gateway 502 even though the instruction committed. The default
#: 10 s keeps ~20 s of headroom on the API path; on the consumer (60 s, batch
#: 10) the worst case 10 × 10 s exceeds the function timeout, but a
#: timed-out batch redelivers everything and the UNIQUE(idempotency_key)
#: guard makes the redelivery effect-free — safe, just wasteful. Set
#: ``GALAXY_HUB_TIMEOUT_S`` to tune per environment.)
HUB_TIMEOUT_ENV = "GALAXY_HUB_TIMEOUT_S"
DEFAULT_HUB_TIMEOUT_S = 10.0


@dataclass(frozen=True)
class ConnectorError:
    """A connector failure (the hub's classification — design §3.5).

    ``retryable`` is the §3.5 predicate: connection errors, read timeouts,
    HTTP 429, 5xx and hub-unavailable are retryable; HTTP 4xx (including the
    simulator's reject-scenario TMF 409) is permanent.
    """

    retryable: bool
    code: str | None
    message: str


@dataclass(frozen=True)
class ConnectorResult:
    """The invoke outcome: ``completed`` (the SoT applied and confirmed),
    ``accepted`` (dispatch established, confirmation pending — callback or
    poll) or ``failed`` (carries the classified :class:`ConnectorError`)."""

    status: Literal["completed", "accepted", "failed"]
    external_ref: str | None
    data: dict[str, Any] | None
    error: ConnectorError | None


@dataclass(frozen=True)
class PollResult:
    """The status-poll outcome (the sweeper's polling fallback)."""

    status: Literal["confirmed", "pending", "failed"]
    data: dict[str, Any] | None
    confirmed_at: str | None


@runtime_checkable
class HubSeam(Protocol):
    """The hub seam contract (design §4/D5)."""

    def invoke(
        self,
        *,
        system_id: str,
        operation: str,
        payload: dict[str, Any],
        idempotency_key: str,
        correlation_id: str,
    ) -> ConnectorResult: ...

    def poll_status(
        self,
        *,
        system_id: str,
        operation: str,
        external_ref: str,
        correlation_id: str,
    ) -> PollResult: ...


class HttpHubSeam:
    """The real hub's REST API seam (skeleton change 7).

    ``POST {GALAXY_HUB_URL}/invoke`` and ``POST {GALAXY_HUB_URL}/poll`` with
    the M2M bearer (the hub authenticates inventory-sync's dedicated client);
    the fixed base URL is stack config — no caller-supplied URL is ever
    fetched (T-8). The wire shapes are the hub's contract (change 7); this
    skeleton maps the documented response fields onto the seam dataclasses.

    The read timeout is configurable (``GALAXY_HUB_TIMEOUT_S``, default
    :data:`DEFAULT_HUB_TIMEOUT_S`) and deliberately sits **below** the
    calling function's timeout so a hung hub cannot consume the whole
    invocation budget (REV-IS-4 — the budget is documented at the constant).
    """

    def __init__(
        self,
        *,
        base_url: str,
        token_provider: Any | None = None,
        timeout_s: float | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._token_provider = token_provider
        # REV-IS-4: the read timeout is configurable (GALAXY_HUB_TIMEOUT_S)
        # and defaults BELOW the calling function's timeout (the module
        # constant's comment documents the budget).
        if timeout_s is not None:
            self._timeout_s = timeout_s
        else:
            raw = os.environ.get(HUB_TIMEOUT_ENV, "")
            if not raw:
                self._timeout_s = DEFAULT_HUB_TIMEOUT_S
            else:
                try:
                    self._timeout_s = float(raw)
                except ValueError as exc:
                    raise RuntimeError(
                        f"{HUB_TIMEOUT_ENV} must be a number of seconds, got {raw!r}"
                    ) from exc

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        if not self._base_url:
            raise RuntimeError("GALAXY_HUB_URL is required when GALAXY_HUB_SEAM=http")
        headers = {"Content-Type": "application/json"}
        if self._token_provider is not None:
            headers["Authorization"] = f"Bearer {self._token_provider()}"
        request = urllib.request.Request(
            f"{self._base_url}{path}",
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout_s) as response:
                parsed: Any = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            # A hub 5xx/unavailable is a retryable connector failure; the
            # caller classifies via the returned result, never an exception.
            return {
                "status": "failed",
                "error": {
                    "retryable": True,
                    "code": f"hub-http-{exc.code}",
                    "message": "hub invoke failed",
                },
            }
        except (urllib.error.URLError, TimeoutError, OSError):
            return {
                "status": "failed",
                "error": {
                    "retryable": True,
                    "code": "hub-unavailable",
                    "message": "hub unreachable",
                },
            }
        return parsed if isinstance(parsed, dict) else {}

    @staticmethod
    def _error_of(raw: Any) -> ConnectorError | None:
        if not isinstance(raw, dict):
            return None
        return ConnectorError(
            retryable=bool(raw.get("retryable", False)),
            code=raw.get("code") if isinstance(raw.get("code"), str) else None,
            message=str(raw.get("message", "")),
        )

    def invoke(
        self,
        *,
        system_id: str,
        operation: str,
        payload: dict[str, Any],
        idempotency_key: str,
        correlation_id: str,
    ) -> ConnectorResult:
        raw = self._post(
            "/invoke",
            {
                "systemId": system_id,
                "operation": operation,
                "payload": payload,
                "idempotencyKey": idempotency_key,
                "correlationId": correlation_id,
            },
        )
        status = str(raw.get("status", "failed"))
        if status not in ("completed", "accepted", "failed"):
            status = "failed"
        external_ref = raw.get("externalRef")
        data = raw.get("data")
        return ConnectorResult(
            status=status,  # type: ignore[arg-type]
            external_ref=str(external_ref) if external_ref else None,
            data=data if isinstance(data, dict) else None,
            error=self._error_of(raw.get("error")),
        )

    def poll_status(
        self,
        *,
        system_id: str,
        operation: str,
        external_ref: str,
        correlation_id: str,
    ) -> PollResult:
        raw = self._post(
            "/poll",
            {
                "systemId": system_id,
                "operation": operation,
                "externalRef": external_ref,
                "correlationId": correlation_id,
            },
        )
        status = str(raw.get("status", "pending"))
        if status not in ("confirmed", "pending", "failed"):
            status = "pending"
        confirmed_at = raw.get("confirmedAt")
        data = raw.get("data")
        return PollResult(
            status=status,  # type: ignore[arg-type]
            data=data if isinstance(data, dict) else None,
            confirmed_at=str(confirmed_at) if confirmed_at else None,
        )

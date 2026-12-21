"""The test-scoped hub stub (design §4, ADR-0008 pattern 3 — task 4.1).

**Test-scoped — never deployed.** ``TestScopedHubStub`` implements the
:class:`~inventory_sync.hub_adapter.HubSeam` protocol in-process and talks to
the simulator's HTTP API directly with the registry-like config (systemId →
baseUrl, apiKey, callbackUrl, both callback secrets), holding a mini registry
— it plays the hub role until skeleton change 7 lands. Because the stub plays
the hub role in-process, it holds **both** callback secrets: the registry
entry's callback secret (hub-managed namespace — it verifies the simulator's
callback to the hub receiver) and the receiver secret
``galaxy/dev/inventory-sync/callback-hmac`` (it signs the delivery to
inventory-sync's callback route).

**Retirement plan:** when skeleton change 7 delivers the hub, this module is
deleted and :class:`~inventory_sync.hub_adapter.HttpHubSeam` is wired (the
adapter module is the only code that touches the hub); the seam contract is
what change 7's hub must satisfy.

The stub drives the four simulator scenarios by forwarding to the simulator's
HTTP API (the transport is injectable — the unit tests drive it with a fake
simulator, no network). No caller-supplied URL is ever fetched (T-8): the
base URLs come from the mini registry (stack/test config).
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Protocol

from inventory_sync.hub_adapter import (
    APPLY_OPERATIONS,
    ConnectorError,
    ConnectorResult,
    PollResult,
)

__all__ = ["RegistryEntry", "SimulatorTransport", "TestScopedHubStub"]

#: The simulator's TMF target paths (the registry entry's operation target).
_SIM_PATHS = {
    "product": "/tmf-api/productInventory/v4/product",
    "service": "/tmf-api/serviceInventory/v4/service",
    "resource": "/tmf-api/resourceInventoryManagement/v4/resource",
}


@dataclass(frozen=True)
class RegistryEntry:
    """The mini registry entry the stub holds (systemId → connection config)."""

    system_id: str
    base_url: str
    api_key: str
    inventory_type: str
    callback_url: str | None = None
    callback_secret: str | None = None


class SimulatorTransport(Protocol):
    """The injectable HTTP surface the stub drives (the fake simulator in
    unit tests; ``urllib`` in the demo harness)."""

    def post(
        self, *, url: str, body: dict[str, Any], headers: dict[str, str]
    ) -> tuple[int, Any]: ...

    def get(self, *, url: str, headers: dict[str, str]) -> tuple[int, Any]: ...


class _UrllibTransport:
    """The default transport: ``urllib.request``, redirects not followed."""

    def post(
        self, *, url: str, body: dict[str, Any], headers: dict[str, str]
    ) -> tuple[int, Any]:
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={**headers, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return int(response.status), json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return int(exc.code), json.loads(raw)
            except json.JSONDecodeError:
                return int(exc.code), raw

    def get(self, *, url: str, headers: dict[str, str]) -> tuple[int, Any]:
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return int(response.status), json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return int(exc.code), json.loads(raw)
            except json.JSONDecodeError:
                return int(exc.code), raw


def _classify_status(status: int) -> ConnectorError:
    """The §3.5 predicate on an HTTP status: 429/5xx retryable; 4xx
    permanent."""
    if status == 429 or status >= 500:
        return ConnectorError(
            retryable=True,
            code=f"http-{status}",
            message=f"simulator answered {status}",
        )
    return ConnectorError(
        retryable=False, code=f"http-{status}", message=f"simulator answered {status}"
    )


class TestScopedHubStub:
    """The in-process hub role (test-scoped; never deployed).

    It holds **both** callback secrets (design §4): the registry entry's
    callback secret per entry (it verifies the simulator's callback to the hub
    receiver) and the receiver secret (it signs the delivery to
    inventory-sync's callback route)."""

    def __init__(
        self,
        registry: dict[str, RegistryEntry],
        *,
        transport: SimulatorTransport | None = None,
        receiver_secret: str = "test-receiver-secret",
    ) -> None:
        self._registry = registry
        self._transport: SimulatorTransport = (
            transport if transport is not None else _UrllibTransport()
        )
        self._receiver_secret = receiver_secret
        #: The deliveries the stub would forward to inventory-sync's callback
        #: route (the test harness asserts on them).
        self.callback_deliveries: list[dict[str, Any]] = []

    def _entry(self, system_id: str) -> RegistryEntry:
        entry = self._registry.get(system_id)
        if entry is None:
            # An unknown registry id fails the instruction into fallout (the
            # hub's registry lookup — design §1: never at assignment time).
            return RegistryEntry(
                system_id=system_id,
                base_url="",
                api_key="",
                inventory_type="product",
            )
        return entry

    def invoke(
        self,
        *,
        system_id: str,
        operation: str,
        payload: dict[str, Any],
        idempotency_key: str,
        correlation_id: str,
    ) -> ConnectorResult:
        if operation not in APPLY_OPERATIONS.values():
            return ConnectorResult(
                status="failed",
                external_ref=None,
                data=None,
                error=ConnectorError(
                    retryable=False,
                    code="unknown-operation",
                    message=f"unknown operation '{operation}'",
                ),
            )
        entry = self._entry(system_id)
        if not entry.base_url:
            return ConnectorResult(
                status="failed",
                external_ref=None,
                data=None,
                error=ConnectorError(
                    retryable=False,
                    code="unknown-system",
                    message=f"system '{system_id}' is not registered",
                ),
            )
        path = _SIM_PATHS.get(entry.inventory_type, _SIM_PATHS["product"])
        url = f"{entry.base_url}{path}"
        headers = {"X-Api-Key": entry.api_key, "X-Correlation-Id": correlation_id}
        status, body = self._transport.post(
            url=url,
            body=payload,
            headers={**headers, "Idempotency-Key": idempotency_key},
        )
        if status == 201:
            # Sync confirmation: the item is the confirmation.
            item_id = body.get("id") if isinstance(body, dict) else None
            return ConnectorResult(
                status="completed",
                external_ref=str(item_id) if item_id else None,
                data=body if isinstance(body, dict) else None,
                error=None,
            )
        if status == 202:
            external_ref = body.get("externalRef") if isinstance(body, dict) else None
            if entry.callback_url and isinstance(body, dict):
                # The stub plays the hub role: it would verify the simulator's
                # signed callback (registry secret) and deliver the signed
                # confirmation to inventory-sync's callback route (receiver
                # secret). The delivery itself is the callback receiver's job
                # once the hub lands; the stub records it for the harness.
                self.callback_deliveries.append(
                    {
                        "system_id": system_id,
                        "externalRef": external_ref,
                        "callbackUrl": entry.callback_url,
                    }
                )
            return ConnectorResult(
                status="accepted",
                external_ref=str(external_ref) if external_ref else None,
                data=body if isinstance(body, dict) else None,
                error=None,
            )
        error = _classify_status(status)
        if isinstance(body, dict) and body.get("message"):
            error = ConnectorError(
                retryable=error.retryable,
                code=error.code,
                message=str(body["message"]),
            )
        return ConnectorResult(
            status="failed", external_ref=None, data=None, error=error
        )

    def poll_status(
        self,
        *,
        system_id: str,
        operation: str,
        external_ref: str,
        correlation_id: str,
    ) -> PollResult:
        entry = self._entry(system_id)
        if not entry.base_url:
            return PollResult(status="pending", data=None, confirmed_at=None)
        path = _SIM_PATHS.get(entry.inventory_type, _SIM_PATHS["product"])
        url = f"{entry.base_url}{path}/{external_ref}"
        status, body = self._transport.get(
            url=url,
            headers={"X-Api-Key": entry.api_key, "X-Correlation-Id": correlation_id},
        )
        if status != 200 or not isinstance(body, dict):
            return PollResult(status="pending", data=None, confirmed_at=None)
        # The external reference IS the item id: confirmed when the item's
        # state matches the action's target state (design §4.3).
        item_state = body.get("status") or body.get("state")
        confirmed = item_state in ("active", "terminated")
        return PollResult(
            status="confirmed" if confirmed else "pending",
            data=body,
            confirmed_at=str(
                body.get("startDate") or body.get("startOperatingDate") or ""
            )
            or None,
        )

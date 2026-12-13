"""The agreement client + verification (design D5/D13/D14 — task 3.1).

The agreement-path order's TMF651 Agreement is read through the integration
hub's ``/invoke`` seam (D5): ``POST {GALAXY_HUB_URL}/invoke`` with the
product-ordering M2M bearer, ``systemId`` from ``GALAXY_AGREEMENT_SYSTEM_ID``,
operation ``getAgreement`` and payload ``{agreementId}``. The hub substitutes
the operation's ``{id}`` path parameter (ADR-0018), SSRF-guards the
fully-substituted URL and performs the read with the registry entry's
credentials. **The agreement is resolved by ``agreementReference.id`` only —
the ``href`` is never fetched** (threat-model T-4, build-verification point
1); no caller-supplied URL is ever fetched by product-ordering.

The TMF651 Agreement is validated with Pydantic v2 at the boundary: a
malformed payload (missing ``id``/``status``/``engagedParty``/
``agreementPeriod``/``agreementItem``) is **fail closed** —
``503 AgreementSystemUnavailable``, nothing stored (threat-model T-15,
build-verification point 6).

**Failure mapping (D13):** ``completed`` → verify; ``failed`` + retryable
(target-timeout, target-5xx, target-429, connection-error, rate-limited) →
``503 AgreementSystemUnavailable`` (nothing stored, the idempotency key is not
consumed); ``failed`` + non-retryable ``target-4xx`` → ``400
AgreementVerificationFailed`` naming the agreement (the agreement system gave
a definitive verdict on this read — covers the unknown-agreement 404); any
other non-retryable code (unknown-system, unknown-operation, ssrf-blocked,
mapping-*, missing-path-param, …) → ``503 AgreementSystemUnavailable`` (a
registry/configuration fault — intake fails cleanly).

**Error hygiene (threat-model-1, build-verification point):** the ``400``
message names only the agreement and the fact of rejection — never the
target's response body or any internal detail (the hub's classifier already
emits a generic message; this module never echoes ``error.message``).
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any, Protocol, runtime_checkable

from galaxy_common.tmf import TmfApiError, TmfErrorKind
from pydantic import BaseModel, ConfigDict, Field, ValidationError

__all__ = [
    "Agreement",
    "AgreementClient",
    "AgreementItem",
    "AgreementPeriod",
    "EngagedParty",
    "Transport",
    "verify_agreement",
]

#: The registry entry's operation for the agreement read (design › Integration).
GET_AGREEMENT_OPERATION = "getAgreement"

#: The seam's read timeout (seconds) and its environment override — bounded
#: above the registry entry's timeout policy (connectMs 3000 + readMs 15000).
HUB_TIMEOUT_ENV = "GALAXY_HUB_TIMEOUT_S"
DEFAULT_HUB_TIMEOUT_S = 20.0

#: The TMF651 ``status`` value the platform requires (design D10).
REQUIRED_AGREEMENT_STATUS = "active"


# --------------------------------------------------------------------------
# The TMF651 Agreement boundary models (Pydantic v2; D10)
# --------------------------------------------------------------------------


class EngagedParty(BaseModel):
    """A party engaged in the agreement (TMF651 v4.0.0 ``RelatedParty``)."""

    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(min_length=1)
    href: str | None = None
    name: str | None = None
    role: str | None = None
    type: str | None = Field(default=None, alias="@type")


class AgreementPeriod(BaseModel):
    """The agreement's time period (TMF651 v4.0.0 ``TimePeriod``)."""

    startDateTime: str | None = None
    endDateTime: str | None = None


class AgreementProductSpecificationRef(BaseModel):
    """The product specification an agreement item contracts (Galaxy
    extension — the platform matches order items to agreement items by this
    id, D16)."""

    id: str = Field(min_length=1)
    version: str | None = None


class AgreementCharacteristic(BaseModel):
    """A contracted characteristic (Galaxy extension)."""

    name: str = Field(min_length=1)
    valueType: str | None = None
    value: Any = None


class AgreementItem(BaseModel):
    """An agreement item with contracted values (Galaxy extensions declared
    via ``@schemaLocation`` — D10)."""

    id: str = Field(min_length=1)
    name: str | None = None
    description: str | None = None
    productSpecification: AgreementProductSpecificationRef | None = None
    quantity: int | None = None
    productCharacteristic: list[AgreementCharacteristic] | None = None
    price: dict[str, Any] | None = None


class Agreement(BaseModel):
    """The TMF651 Agreement the platform reads at intake.

    The five fields the platform verifies/validates against are **required**
    (a payload missing any of them is malformed → 503, fail closed —
    threat-model T-15); the rest is carried as delivered.
    """

    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(min_length=1)
    status: str = Field(min_length=1)
    engagedParty: list[EngagedParty]
    agreementPeriod: AgreementPeriod
    agreementItem: list[AgreementItem]
    name: str | None = None
    description: str | None = None
    href: str | None = None
    agreementType: str | None = None
    type: str | None = Field(default=None, alias="@type")


# --------------------------------------------------------------------------
# The transport seam (injectable for tests — no network, no AWS)
# --------------------------------------------------------------------------


@runtime_checkable
class Transport(Protocol):
    """The HTTP surface the client uses (injectable for tests)."""

    def request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: str | None,
        timeout_s: float,
    ) -> tuple[int, str]: ...


class _UrllibTransport:
    """The default transport: ``urllib.request`` (no new dependency).
    Redirects are not followed (the hub is a fixed stack-config URL)."""

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(
            self,
            req: urllib.request.Request,
            fp: Any,
            code: int,
            msg: str,
            headers: Any,
            newurl: str,
        ) -> None:
            return None

    def request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: str | None,
        timeout_s: float,
    ) -> tuple[int, str]:
        request = urllib.request.Request(
            url,
            data=body.encode("utf-8") if body is not None else None,
            headers=headers,
            method=method,
        )
        opener = urllib.request.build_opener(self._NoRedirect)
        try:
            with opener.open(request, timeout=timeout_s) as response:
                return int(response.status), response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            return int(exc.code), raw


def _timeout_s() -> float:
    raw = os.environ.get(HUB_TIMEOUT_ENV, "")
    if not raw:
        return DEFAULT_HUB_TIMEOUT_S
    try:
        return float(raw)
    except ValueError:
        return DEFAULT_HUB_TIMEOUT_S


# --------------------------------------------------------------------------
# The TMF error constructors (error hygiene — threat-model-1)
# --------------------------------------------------------------------------


def _unavailable(detail: str) -> TmfApiError:
    """The 503 for every agreement-read fault (D13). The message names the
    fault class only — never the target's response body or internal detail."""
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="AgreementSystemUnavailable",
        message=f"Agreement system unavailable: {detail}; the order was not accepted",
    )


def _verification_failed(agreement_id: str, reason: str) -> TmfApiError:
    """The 400 for a definitive verification verdict. The message names only
    the agreement and the fact of rejection — never the target's response
    body or internal detail (threat-model-1)."""
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="AgreementVerificationFailed",
        message=f"Agreement '{agreement_id}' {reason}",
    )


# --------------------------------------------------------------------------
# The client
# --------------------------------------------------------------------------


class AgreementClient:
    """The agreement read through the hub ``/invoke`` seam (D5).

    ``POST {base_url}/invoke`` with the product-ordering M2M bearer; the
    fixed base URL is stack config (``GALAXY_HUB_URL``) — no caller-supplied
    URL is ever fetched. The agreement is resolved by **id only** (the
    ``href`` is never fetched — T-4). Every failure maps per D13 and raises
    :class:`~galaxy_common.tmf.TmfApiError` (the caller's idempotency key is
    not consumed on a 503 — a retry re-reads).
    """

    def __init__(
        self,
        *,
        base_url: str,
        system_id: str,
        token_provider: Callable[[], str] | None = None,
        timeout_s: float | None = None,
        transport: Transport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._system_id = system_id
        self._token_provider = token_provider
        self._timeout_s = timeout_s if timeout_s is not None else _timeout_s()
        self._transport: Transport = (
            transport if transport is not None else _UrllibTransport()
        )

    def read(
        self,
        *,
        agreement_id: str,
        idempotency_key: str,
        correlation_id: str,
    ) -> Agreement:
        """Read and verify-parse one agreement; raise ``TmfApiError`` per D13.

        ``idempotency_key`` is the derived, deterministic key
        (``agreement-read:<resolved order key>``): a retry of the same order
        re-invokes (a ``failed`` result does not consume the hub's key); a
        ``completed`` result is replayed within the hub's idempotency window
        (the agreement is read-only external data).
        """
        if not self._base_url or not self._system_id:
            # A configuration fault — intake fails cleanly (503).
            raise _unavailable(
                "GALAXY_HUB_URL and GALAXY_AGREEMENT_SYSTEM_ID are required "
                "for the agreement read"
            )
        headers = {"Content-Type": "application/json"}
        if correlation_id:
            headers["X-Correlation-Id"] = correlation_id
        if self._token_provider is not None:
            headers["Authorization"] = f"Bearer {self._token_provider()}"
        body = json.dumps(
            {
                "systemId": self._system_id,
                "operation": GET_AGREEMENT_OPERATION,
                "payload": {"agreementId": agreement_id},
                "idempotencyKey": idempotency_key,
                "correlationId": correlation_id,
            }
        )
        try:
            status, raw = self._transport.request(
                method="POST",
                url=f"{self._base_url}/invoke",
                headers=headers,
                body=body,
                timeout_s=self._timeout_s,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            # Never echo the exception detail (it may carry request context).
            raise _unavailable(
                f"the hub seam is unreachable ({type(exc).__name__})"
            ) from None
        if not 200 <= status < 300:
            # A transport-level hub fault — retryable (D13).
            raise _unavailable(f"the hub seam answered HTTP {status}")
        try:
            parsed: Any = json.loads(raw)
        except json.JSONDecodeError:
            raise _unavailable("the hub seam answered malformed JSON") from None
        if not isinstance(parsed, dict):
            raise _unavailable("the hub seam answered an unexpected shape")
        return self._map_result(parsed, agreement_id=agreement_id)

    def _map_result(self, result: Mapping[str, Any], *, agreement_id: str) -> Agreement:
        """The D13 mapping of the invoke result."""
        status = str(result.get("status", "failed"))
        if status == "completed":
            return self._parse_agreement(result.get("data"), agreement_id=agreement_id)
        if status == "failed":
            error = result.get("error")
            retryable = (
                bool(error.get("retryable")) if isinstance(error, dict) else True
            )
            code = error.get("code") if isinstance(error, dict) else None
            if retryable:
                raise _unavailable("the agreement system could not be read")
            if code == "target-4xx":
                # A definitive verdict on this read (covers the unknown-
                # agreement 404). The message names the agreement + the fact
                # of rejection only — never the target's body (T-9).
                raise _verification_failed(
                    agreement_id,
                    "referenced by the order was rejected by the agreement system",
                )
            # Any other non-retryable code (unknown-system, unknown-operation,
            # ssrf-blocked, mapping-*, missing-path-param, …) is a
            # registry/configuration fault — intake fails cleanly.
            raise _unavailable("the agreement read is misconfigured")
        # An unexpected status (e.g. "accepted" on a sync operation) — fail
        # closed; nothing stored, the key is not consumed.
        raise _unavailable("the hub seam answered an unexpected result status")

    def _parse_agreement(self, data: Any, *, agreement_id: str) -> Agreement:
        """Pydantic v2 validation of the TMF651 Agreement at the boundary —
        a malformed payload is fail closed (503, T-15)."""
        if not isinstance(data, dict):
            raise _unavailable("the agreement system returned no agreement data")
        try:
            agreement = Agreement.model_validate(data)
        except ValidationError as exc:
            # Never echo the validation detail (it may quote the payload).
            raise _unavailable(
                "the agreement system returned a malformed agreement"
            ) from exc
        if agreement.id != agreement_id:
            # The read was by id; a different id is unusable data.
            raise _unavailable("the agreement system returned a different agreement")
        return agreement


# --------------------------------------------------------------------------
# Verification (exists / active / customer-is-party — design › Verification)
# --------------------------------------------------------------------------


def _customer_party_ids(order: Mapping[str, Any]) -> list[str]:
    """The party ids the order names with ``role: "customer"``."""
    ids: list[str] = []
    related = order.get("relatedParty")
    if not isinstance(related, list):
        return ids
    for entry in related:
        if not isinstance(entry, Mapping) or entry.get("role") != "customer":
            continue
        party = entry.get("partyOrPartyRole")
        if isinstance(party, Mapping):
            identifier = party.get("id")
            if isinstance(identifier, str) and identifier:
                ids.append(identifier)
            continue
        # Tolerate a flat ``id`` on the entry itself (defensive).
        identifier = entry.get("id")
        if isinstance(identifier, str) and identifier:
            ids.append(identifier)
    return ids


def verify_agreement(*, agreement: Agreement, order: Mapping[str, Any]) -> None:
    """Verify the read agreement against the order; raise ``400
    AgreementVerificationFailed`` naming the reason on any failure.

    1. **Active** — ``status == "active"``; else 400 naming the agreement +
       its state.
    2. **Customer-is-party** — the order's ``relatedParty`` entry with
       ``role: "customer"`` names a party id present in the agreement's
       ``engagedParty[].id``. An order with no customer ``relatedParty`` is a
       400 ("order names no customer party"); a mismatch is a 400 naming the
       reason.

    (The **exists** check is the read itself: the hub returned the agreement
    for the referenced id — a 404 from the target is the ``target-4xx`` → 400
    path, D13.)
    """
    if agreement.status != REQUIRED_AGREEMENT_STATUS:
        raise _verification_failed(
            agreement.id,
            f"is in state '{agreement.status}'; only 'active' agreements may "
            "be referenced",
        )
    customer_ids = _customer_party_ids(order)
    if not customer_ids:
        raise _verification_failed(
            agreement.id,
            "cannot be verified: the order names no customer party",
        )
    engaged = {party.id for party in agreement.engagedParty}
    if not any(customer_id in engaged for customer_id in customer_ids):
        raise _verification_failed(
            agreement.id,
            f"does not name customer '{customer_ids[0]}' as a party",
        )

"""The idempotent accept handler — one handler for both entries (design §7).

The sync endpoint (``router.py``) and the async SQS recorder (``recorder.py``)
both run **this** handler, so a message whose ``externalId`` was already
submitted synchronously produces no second order (spec: "Same order over both
channels keeps one identity").

Dedupe (design §2b): lookup order ``IDEM#<key>`` → replay the original result;
else ``EXTERNAL#<ext>`` → replay the original result; else create the order and
write both records. The replayed result carries the **original** status and
body, so a duplicate submission returns the target's original result rather
than creating a second order.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from stub_order_intake import deps
from stub_order_intake.validation import validate_product_order

__all__ = ["AcceptResult", "accept_cancellation", "accept_product_order"]


@dataclass(frozen=True)
class AcceptResult:
    """The handler's outcome: status + body + headers (replayed or created)."""

    status: int
    body: dict[str, Any]
    headers: dict[str, str]


def _first_external_id(body: dict[str, Any]) -> str:
    for entry in body.get("externalId", []):
        if (
            isinstance(entry, dict)
            and isinstance(entry.get("id"), str)
            and entry.get("id")
        ):
            return str(entry["id"])
    return ""


def accept_product_order(
    body: Any, *, idempotency_key: str | None, correlation_id: str = ""
) -> AcceptResult:
    """Validate, dedupe and accept one ProductOrder (the idempotent core).

    ``idempotency_key`` is the caller's ``Idempotency-Key`` (sync) or the SQS
    message attribute (async). When absent, dedupe falls back to the natural
    key (``externalId``) alone.
    """
    validate_product_order(body)
    external_id = _first_external_id(body)
    store = deps.get_store()

    # 1. dedupe on the idempotency key → replay the original result.
    if idempotency_key:
        prior = store.get_idem_result(idempotency_key)
        if prior is not None:
            return AcceptResult(
                status=int(prior.get("responseStatus", 201)),
                body=prior.get("responseBody") or {},
                headers={},
            )

    # 2. dedupe on the natural key → replay the original result.
    if external_id:
        prior_order = store.get_external_order(external_id)
        if prior_order is not None:
            prior_result = store.get_idem_result(
                str(prior_order.get("idempotencyKey", ""))
            )
            if prior_result is not None:
                return AcceptResult(
                    status=int(prior_result.get("responseStatus", 201)),
                    body=prior_result.get("responseBody") or {},
                    headers={},
                )
            # the natural-key record exists but its result record does not —
            # replay a minimal acknowledged result for the prior order.
            order_id = str(prior_order.get("orderId", ""))
            return AcceptResult(
                status=201,
                body={
                    "@type": "ProductOrder",
                    "id": order_id,
                    "state": "acknowledged",
                    "externalId": [
                        {
                            "@type": "ExternalIdentifier",
                            "owner": "cpq-simulator",
                            "id": external_id,
                        }
                    ],
                },
                headers={},
            )

    # 3. create the order and write both dedupe records.
    order_id = f"po-{uuid.uuid4().hex[:8]}"
    href = f"/tmf-api/productOrderingManagement/v5/productOrder/{order_id}"
    response_body: dict[str, Any] = {
        "@type": "ProductOrder",
        "id": order_id,
        "href": href,
        "state": "acknowledged",
        "externalId": body.get("externalId"),
    }
    store.create_order(
        order_id=order_id,
        external_id=external_id,
        idempotency_key=idempotency_key or f"auto-{order_id}",
        response_body=response_body,
    )
    headers: dict[str, str] = {"location": href}
    if correlation_id:
        headers["x-correlation-id"] = correlation_id
    return AcceptResult(status=201, body=response_body, headers=headers)


def accept_cancellation(body: Any, *, correlation_id: str = "") -> AcceptResult:
    """Accept a CancelProductOrder (stub scope: accepts any order reference).

    Records the cancellation to ``CANCEL#<cancelId>``. No existence/state
    validation — that is the real product-ordering's behaviour (change 4).
    """
    if not isinstance(body, dict):
        from galaxy_common.tmf import TmfApiError, TmfErrorKind

        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="the request body must be a CancelProductOrder object",
        )
    product_order = body.get("productOrder")
    product_order_id = (
        product_order.get("id") if isinstance(product_order, dict) else None
    )
    if not product_order_id:
        from galaxy_common.tmf import TmfApiError, TmfErrorKind

        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidInput",
            message="productOrder.id is required",
        )
    cancel_id = f"co-{uuid.uuid4().hex[:8]}"
    href = f"/tmf-api/productOrderingManagement/v5/cancelProductOrder/{cancel_id}"
    response_body: dict[str, Any] = {
        "@type": "CancelProductOrder",
        "id": cancel_id,
        "href": href,
        "productOrder": {"id": product_order_id, "@type": "ProductOrderRef"},
        "cancellationReason": body.get("cancellationReason", "customer-requested"),
        "state": "acknowledged",
    }
    deps.get_store().record_cancellation(
        cancel_id=cancel_id,
        product_order_id=str(product_order_id),
        cancellation_reason=str(response_body["cancellationReason"]),
        state="acknowledged",
    )
    headers: dict[str, str] = {"location": href}
    if correlation_id:
        headers["x-correlation-id"] = correlation_id
    return AcceptResult(status=201, body=response_body, headers=headers)

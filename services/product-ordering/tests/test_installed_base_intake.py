"""Unit tests for the lifecycle intake validation (add-installed-base-read-
and-adopt — tasks 5.1–5.3).

Covers every row of the design's downstream→TMF mapping table (200 active →
validated; 200 other state → 400 naming the state; 404 → 400; IS 400
``NoSourceOfTruthAssigned`` → 503; IS 503 / transport failure / any other
non-2xx / malformed → 503 ``InstalledBaseUnavailable``), the timeout,
no-redirects, the leak test (TM-20), accept-with-recorded-reference, the
missing/unknown/terminated 400s, the async duplicate-of-rejection, the
503-retry-creates-exactly-one-order case, revision gating, ``add``-only
orders skipping the read, and the OM-INV-04 pins (an amendment attempt on a
completed order whose item activated ``ib-1`` → TMF error, order and installed
base unchanged; a **new** TMF622 order with ``action: modify`` referencing
``ib-1`` → accepted, the original unchanged).
"""

from __future__ import annotations

import json
import urllib.error
from typing import Any
from urllib.parse import quote

import pytest
from galaxy_common.testing import make_api_event
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from product_ordering_principals import CPQ_M2M, ORDER_OPERATIONS

from product_ordering import deps, installed_base, router
from product_ordering.config import API_BASE_PATH

COLLECTION = f"{API_BASE_PATH}/productOrder"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


class FakeTransport:
    """The transport fake: scripts the HTTP answer and records the request."""

    def __init__(
        self,
        *,
        status: int = 200,
        body: Any = None,
        raises: Exception | None = None,
    ) -> None:
        self.status = status
        self.body = body if body is not None else {"id": "ib-1", "state": "active"}
        self.raises = raises
        self.requests: list[dict[str, Any]] = []

    def request(
        self,
        *,
        method: str,
        url: str,
        headers: dict[str, str],
        body: str | None,
        timeout_s: float,
    ) -> tuple[int, str]:
        self.requests.append(
            {
                "method": method,
                "url": url,
                "headers": headers,
                "body": body,
                "timeout_s": timeout_s,
            }
        )
        if self.raises is not None:
            raise self.raises
        return self.status, json.dumps(self.body)


def _client(
    transport: FakeTransport, **overrides: Any
) -> installed_base.InstalledBaseClient:
    kwargs: dict[str, Any] = {
        "base_url": "https://inventory-sync.test",
        "token_provider": lambda: "test-m2m-token",
        "timeout_s": 10.0,
        "transport": transport,
    }
    kwargs.update(overrides)
    return installed_base.InstalledBaseClient(**kwargs)


def _read(
    client: Any, *, entry_id: str = "ib-1", inventory_type: str = "service"
) -> Any:
    return client.read_by_id(
        entry_id=entry_id,
        inventory_type=inventory_type,
        item_label="productOrderItem[0]",
        correlation_id="corr-1",
    )


# ==========================================================================
# Task 5.1 — the client's mapping table
# ==========================================================================


def test_200_active_entry_is_validated() -> None:
    transport = FakeTransport(
        body={
            "id": "ib-1",
            "state": "active",
            "sourceSystem": "inventory-simulator",
            "readAt": "2026-12-14T09:00:00Z",
        }
    )
    client = _client(transport)
    entry, state = _read(client)
    assert state == "active"
    assert entry.id == "ib-1"
    assert entry.sourceSystem == "inventory-simulator"
    request = transport.requests[0]
    assert request["method"] == "GET"
    assert (
        request["url"]
        == "https://inventory-sync.test/tmf-api/inventorySyncManagement/v5/installedBase/serviceInventory/ib-1"
    )
    assert request["headers"]["Authorization"] == "Bearer test-m2m-token"
    assert request["headers"]["X-Correlation-Id"] == "corr-1"
    assert request["body"] is None  # a GET carries no body


def test_200_other_state_maps_to_400_naming_the_state() -> None:
    """200 + another state → 400 naming the item, the entry and its state
    (the spec's terminated scenario)."""
    transport = FakeTransport(body={"id": "ib-2", "state": "terminated"})
    client = _client(transport)
    _entry, state = _read(client, entry_id="ib-2")
    assert state == "terminated"  # the client returns; the validation step rejects
    # The product state field is ``status``:
    transport = FakeTransport(body={"id": "ib-3", "status": "terminated"})
    client = _client(transport)
    _entry, state = _read(client, entry_id="ib-3", inventory_type="product")
    assert state == "terminated"


def test_404_maps_to_400_naming_the_unknown_entry() -> None:
    transport = FakeTransport(status=404, body={"code": "404", "reason": "NotFound"})
    client = _client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        _read(client, entry_id="ib-9")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InstalledBaseValidationFailed"
    assert "ib-9" in (excinfo.value.message or "")
    assert "does not exist" in (excinfo.value.message or "")


def test_is_400_no_source_of_truth_maps_to_503() -> None:
    """IS 400 ``NoSourceOfTruthAssigned`` → 503 ``InstalledBaseUnavailable``
    (a platform configuration fault — fail closed, never the sender's fault;
    the message names the type)."""
    transport = FakeTransport(
        status=400,
        body={
            "code": "400",
            "reason": "NoSourceOfTruthAssigned",
            "message": "no source of truth assigned for service inventory",
        },
    )
    client = _client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        _read(client)
    assert excinfo.value.kind == TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "InstalledBaseUnavailable"
    assert "service" in (excinfo.value.message or "")


def test_is_503_maps_to_503() -> None:
    transport = FakeTransport(
        status=503, body={"code": "503", "reason": "SourceSystemUnavailable"}
    )
    client = _client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        _read(client)
    assert excinfo.value.kind == TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "InstalledBaseUnavailable"


def test_other_non_2xx_maps_to_503() -> None:
    transport = FakeTransport(status=500, body={"code": "500"})
    client = _client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        _read(client)
    assert excinfo.value.reason == "InstalledBaseUnavailable"


def test_transport_failure_maps_to_503() -> None:
    transport = FakeTransport(raises=urllib.error.URLError("connection refused"))
    client = _client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        _read(client)
    assert excinfo.value.reason == "InstalledBaseUnavailable"


def test_timeout_maps_to_503() -> None:
    transport = FakeTransport(raises=TimeoutError("read timed out"))
    client = _client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        _read(client)
    assert excinfo.value.reason == "InstalledBaseUnavailable"


def test_malformed_entry_maps_to_503() -> None:
    """A malformed entry → fail closed 503 (the T-15 precedent)."""
    transport = FakeTransport(body={"no_id_field": True})
    client = _client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        _read(client)
    assert excinfo.value.reason == "InstalledBaseUnavailable"


def test_missing_url_fails_cleanly_with_503() -> None:
    """A missing ``GALAXY_INVENTORY_SYNC_API_URL`` fails the validation with a
    clean 503 (the ``GALAXY_HUB_URL`` precedent)."""
    client = installed_base.InstalledBaseClient(base_url="", transport=FakeTransport())
    with pytest.raises(TmfApiError) as excinfo:
        _read(client)
    assert excinfo.value.reason == "InstalledBaseUnavailable"


def test_error_bodies_never_echo_the_target_body() -> None:
    """TM-20 leak test: the 400/503 bodies never echo the target's response
    body."""
    secret_body = {"detail": "INTERNAL-DATABASE-DETAIL", "stack": "traceback"}
    transport = FakeTransport(status=503, body=secret_body)
    client = _client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        _read(client)
    assert "INTERNAL-DATABASE-DETAIL" not in (excinfo.value.message or "")
    assert "traceback" not in (excinfo.value.message or "")
    transport = FakeTransport(status=404, body=secret_body)
    client = _client(transport)
    with pytest.raises(TmfApiError) as excinfo:
        _read(client)
    assert "INTERNAL-DATABASE-DETAIL" not in (excinfo.value.message or "")


def test_no_redirects_are_followed() -> None:
    """The default transport does not follow redirects (T-4)."""
    transport = installed_base._UrllibTransport()
    handler = installed_base._UrllibTransport._NoRedirect()
    assert (
        handler.redirect_request(None, None, 302, "found", {}, "https://evil.test/x")
        is None
    )
    del transport


def test_read_is_by_id_only_href_never_fetched() -> None:
    """The read is **by id only** — the entry's ``href`` is never fetched
    (T-4): the client issues exactly one GET to the constructed URL."""
    transport = FakeTransport(
        body={"id": "ib-1", "state": "active", "href": "https://evil.test/steal"}
    )
    client = _client(transport)
    _read(client)
    assert len(transport.requests) == 1
    assert "evil.test" not in transport.requests[0]["url"]


@pytest.mark.parametrize(
    "crafted",
    ["svc-1?x=2", "../adoptionBatch", "a#b", "a/b", "a@b:c", "svc 1", "%2e%2e"],
)
def test_crafted_entry_ids_are_percent_encoded_in_the_request_url(
    crafted: str,
) -> None:
    """RC-IB-2 regression (the TM-13 class the threat model pinned for the
    hub): the caller-supplied entry id is percent-encoded into the URL, so a
    crafted reference id can never alter the effective request — ``svc-1?x=2``
    validates the entry ``svc-1?x=2`` (not ``svc-1``), ``../adoptionBatch``
    cannot traverse to another inventory-sync route. The path segment is
    exactly the encoded id; the validated/recorded id stays the original."""
    transport = FakeTransport(body={"id": crafted, "state": "active"})
    client = _client(transport)
    entry, state = _read(client, entry_id=crafted)
    url = transport.requests[0]["url"]
    marker = "/installedBase/serviceInventory/"
    segment = url.rsplit(marker, 1)[1]
    # The segment is exactly the encoded id: no raw query/fragment separator
    # and no raw path separator (``..%2FadoptionBatch`` is ONE segment — the
    # server decodes it to a literal id that does not exist → 404; the dots
    # themselves are unreserved and safe inside a segment).
    assert segment == quote(crafted, safe="")
    assert "?" not in segment
    assert "#" not in segment
    assert "/" not in segment
    assert state == "active"
    assert entry.id == crafted


# ==========================================================================
# Task 5.2 — the intake wiring
# ==========================================================================


#: The sentinel distinguishing "no reference declared" (None) from "the
#: default reference" (the sentinel).
_UNSET_REFERENCE = object()


def _lifecycle_body(
    *,
    action: str = "modify",
    reference: Any = _UNSET_REFERENCE,
    **overrides: Any,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "@type": "ProductOrder",
        "category": "enterprise",
        "productOrderItem": [
            {
                "id": "1",
                "action": action,
                "product": {
                    "@type": "Product",
                    "productSpecification": {
                        "id": "6b1c2d3e-0000-4000-8000-000000000001",
                        "version": "1",
                        "@type": "ProductSpecificationRef",
                    },
                    "productCharacteristic": [
                        {"name": "bandwidthMbps", "valueType": "integer", "value": 100}
                    ],
                },
            }
        ],
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": "ext-lifecycle-1",
            }
        ],
    }
    if reference is _UNSET_REFERENCE:
        reference = {"id": "ib-1", "inventoryType": "service"}
    if reference is not None:
        body["productOrderItem"][0]["installedBaseReference"] = reference
    body.update(overrides)
    return body


def _create(event_body: dict[str, Any], *, key: str = "key-1") -> dict[str, Any]:
    return make_api_event(
        method="POST",
        path=COLLECTION,
        headers={"Idempotency-Key": key},
        body=event_body,
    )


def test_change_order_referencing_active_entry_is_accepted(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    installed_base: Any,
    moto_table: Any,
) -> None:
    """Scenario "Change order referencing an active entry is accepted": 201
    with the order in state ``acknowledged``, and the item's installed-base
    reference is retrievable from the order."""
    as_caller(CPQ_M2M)
    result = router.handler(_create(_lifecycle_body()), None)
    assert result["statusCode"] == 201
    resource = _body(result)
    assert resource["state"] == "acknowledged"
    item = resource["productOrderItem"][0]
    reference = item["installedBaseReference"]
    assert reference["id"] == "ib-1"
    assert reference["inventoryType"] == "service"
    assert reference["sourceSystem"] == "inventory-simulator"
    assert reference["readAt"]
    # The read happened (the fake recorded it).
    assert installed_base.reads[0]["entry_id"] == "ib-1"
    # The reference is retrievable from the order (GET by id).
    fetched = router.handler(
        make_api_event(method="GET", path=f"{COLLECTION}/{resource['id']}"), None
    )
    assert fetched["statusCode"] == 200
    fetched_item = _body(fetched)["productOrderItem"][0]
    assert fetched_item["installedBaseReference"]["id"] == "ib-1"


def test_order_missing_reference_is_rejected_naming_the_item(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    installed_base: Any,
    moto_table: Any,
) -> None:
    """Missing ``installedBaseReference`` on a lifecycle item → 400 naming the
    item (no read needed)."""
    as_caller(CPQ_M2M)
    result = router.handler(_create(_lifecycle_body(reference=None)), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InstalledBaseValidationFailed"
    assert "productOrderItem[0]" in error["message"]
    assert installed_base.reads == []  # no read was made
    assert dsql.tables.get("product_order", []) == []


def test_order_referencing_unknown_entry_is_rejected(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    installed_base: Any,
    moto_table: Any,
) -> None:
    """Scenario "Order referencing an unknown installed-base entry is
    rejected": 400 naming the item and the unknown entry; no order created."""
    from conftest import FakeInstalledBaseClient

    deps.set_installed_base_client(FakeInstalledBaseClient(state="missing"))
    as_caller(CPQ_M2M)
    result = router.handler(_create(_lifecycle_body()), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InstalledBaseValidationFailed"
    assert "ib-1" in error["message"]
    assert dsql.tables.get("product_order", []) == []


def test_order_targeting_terminated_entry_is_rejected_naming_the_state(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    installed_base: Any,
    moto_table: Any,
) -> None:
    """Scenario "Order targeting a terminated entry is rejected": 400 naming
    the item, the entry and its state ``terminated``."""
    from conftest import FakeInstalledBaseClient

    deps.set_installed_base_client(FakeInstalledBaseClient(state="terminated"))
    as_caller(CPQ_M2M)
    result = router.handler(_create(_lifecycle_body(action="delete")), None)
    assert result["statusCode"] == 400
    error = _body(result)
    assert error["reason"] == "InstalledBaseValidationFailed"
    assert "terminated" in error["message"]
    assert dsql.tables.get("product_order", []) == []


def test_unavailable_installed_base_fails_intake_with_503(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    installed_base: Any,
    moto_table: Any,
) -> None:
    """Scenario "Unavailable installed base fails intake cleanly": 503, no
    order stored."""
    from conftest import FakeInstalledBaseClient

    deps.set_installed_base_client(FakeInstalledBaseClient(state="unavailable"))
    as_caller(CPQ_M2M)
    result = router.handler(_create(_lifecycle_body()), None)
    assert result["statusCode"] == 503
    assert _body(result)["reason"] == "InstalledBaseUnavailable"
    assert dsql.tables.get("product_order", []) == []


def test_add_only_order_skips_the_installed_base_read(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    installed_base: Any,
    moto_table: Any,
) -> None:
    """``add``/``noChange``-only orders skip the validation entirely — no
    extra hop."""
    as_caller(CPQ_M2M)
    body = _lifecycle_body(action="add", reference=None)
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 201
    assert installed_base.reads == []


def test_async_submission_is_validated_the_same_way(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    installed_base: Any,
) -> None:
    """Scenario "Async submission is validated the same way": the same
    lifecycle order over the async channel is rejected identically (the
    exception propagates — the consumer classifies it as permanent)."""
    from conftest import FakeInstalledBaseClient

    from product_ordering import accept

    deps.set_installed_base_client(FakeInstalledBaseClient(state="missing"))
    with pytest.raises(TmfApiError) as excinfo:
        accept.accept_async(
            _lifecycle_body(),
            external_id_attribute="ext-lifecycle-1",
            correlation_id="corr-async",
        )
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InstalledBaseValidationFailed"
    assert dsql.tables.get("product_order", []) == []


def test_resubmission_with_same_key_replays_the_original_rejection(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    installed_base: Any,
    moto_table: Any,
) -> None:
    """Scenario "Re-submission with the same key returns the original
    rejection": the gateway replays the original 400."""
    from conftest import FakeInstalledBaseClient

    deps.set_installed_base_client(FakeInstalledBaseClient(state="missing"))
    as_caller(CPQ_M2M)
    first = router.handler(_create(_lifecycle_body(), key="key-replay-1"), None)
    assert first["statusCode"] == 400
    second = router.handler(_create(_lifecycle_body(), key="key-replay-1"), None)
    assert second["statusCode"] == 400
    assert _body(second) == _body(first)
    assert dsql.tables.get("product_order", []) == []


def test_503_retry_creates_exactly_one_order(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    installed_base: Any,
    moto_table: Any,
) -> None:
    """Scenario "Unavailable installed base fails intake cleanly and a retry
    creates one order": the 503 does not consume the key; the retry after
    recovery creates exactly one order."""
    from conftest import FakeInstalledBaseClient

    client = FakeInstalledBaseClient(state="unavailable")
    deps.set_installed_base_client(client)
    as_caller(CPQ_M2M)
    first = router.handler(_create(_lifecycle_body(), key="key-retry-1"), None)
    assert first["statusCode"] == 503
    assert dsql.tables.get("product_order", []) == []
    # The installed base recovers.
    deps.set_installed_base_client(FakeInstalledBaseClient(state="active"))
    second = router.handler(_create(_lifecycle_body(), key="key-retry-1"), None)
    assert second["statusCode"] == 201
    orders = dsql.tables.get("product_order", [])
    assert len(orders) == 1  # exactly one order


def test_revision_lifecycle_items_are_gated_identically(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    installed_base: Any,
    moto_table: Any,
) -> None:
    """Revisions (``supplements``) are gated identically through the shared
    core: a revision whose lifecycle item references an unknown entry is
    rejected."""
    import uuid

    from conftest import FakeInstalledBaseClient

    deps.set_installed_base_client(FakeInstalledBaseClient(state="missing"))
    original = str(uuid.uuid4())
    dsql.seed(
        "product_order",
        [
            {
                "id": original,
                "external_id": "ext-original-lc",
                "state": "inProgress",
                "category": None,
                "description": None,
                "priority": None,
                "requested_start_date": None,
                "requested_completion_date": None,
                "order_payload": {"@type": "ProductOrder"},
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    as_caller(CPQ_M2M)
    body = _lifecycle_body(
        externalId=[
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": "ext-revision-lc",
            }
        ],
        orderRelationship=[{"id": original, "relationshipType": "supplements"}],
    )
    result = router.handler(_create(body), None)
    assert result["statusCode"] == 400
    assert _body(result)["reason"] == "InstalledBaseValidationFailed"
    assert len(dsql.tables.get("product_order", [])) == 1  # only the original


# ==========================================================================
# Task 5.3 — the recorded reference + the OM-INV-04 pins
# ==========================================================================


def test_reference_is_recorded_on_the_item_and_rides_the_create_event(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    installed_base: Any,
    moto_table: Any,
) -> None:
    """The validated reference is written in the same transaction as the
    order (the typed columns) and rides ``ProductOrderCreateEvent``."""
    as_caller(CPQ_M2M)
    result = router.handler(_create(_lifecycle_body()), None)
    assert result["statusCode"] == 201
    order_id = _body(result)["id"]
    # The typed columns on the item row.
    items = [
        row
        for row in dsql.tables.get("product_order_item", [])
        if row.get("order_id") == order_id
    ]
    assert len(items) == 1
    assert items[0]["installed_base_entry_id"] == "ib-1"
    assert items[0]["installed_base_inventory_type"] == "service"
    assert items[0]["installed_base_source_system"] == "inventory-simulator"
    assert items[0]["installed_base_read_at"] is not None
    # The create event carries the reference (inherited via the ProductOrder
    # schema ref — no asyncapi edit).
    create_events = [
        envelope
        for envelope in publisher.published
        if envelope["data"]["eventType"] == "ProductOrderCreateEvent"
    ]
    assert len(create_events) == 1
    event_item = create_events[0]["data"]["event"]["productOrder"]["productOrderItem"][
        0
    ]
    assert event_item["installedBaseReference"]["id"] == "ib-1"


def test_amending_a_completed_order_to_change_a_live_service_is_rejected(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    installed_base: Any,
    moto_table: Any,
) -> None:
    """OM-INV-04 pin: an amendment attempt on a completed order whose item
    activated ``ib-1`` → TMF error, order and installed base unchanged."""
    as_caller(ORDER_OPERATIONS)
    order_id = str(__import__("uuid").uuid4())
    dsql.seed(
        "product_order",
        [
            {
                "id": order_id,
                "external_id": "ext-completed-1",
                "state": "completed",
                "category": None,
                "description": None,
                "priority": None,
                "requested_start_date": None,
                "requested_completion_date": None,
                "order_payload": {"@type": "ProductOrder"},
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    # The amendment attempt: PATCH on the final-state order → 409 (the
    # delivered final-state guard — no new mechanism, D6).
    result = router.handler(
        make_api_event(
            method="PATCH",
            path=f"{COLLECTION}/{order_id}",
            body={"category": "premium"},
        ),
        None,
    )
    assert result["statusCode"] == 409
    # The order is unchanged.
    row = dsql.tables["product_order"][0]
    assert row["state"] == "completed"
    assert row["category"] is None
    # The installed base is unchanged (no read, no write).
    assert installed_base.reads == []


def test_supported_path_is_a_new_lifecycle_order(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    catalog: Any,
    publisher: Any,
    installed_base: Any,
    moto_table: Any,
) -> None:
    """OM-INV-04 pin: a **new** TMF622 order whose item carries ``action:
    modify`` referencing ``ib-1`` → accepted, the original completed order
    remains unchanged."""
    as_caller(CPQ_M2M)
    original_id = str(__import__("uuid").uuid4())
    dsql.seed(
        "product_order",
        [
            {
                "id": original_id,
                "external_id": "ext-completed-2",
                "state": "completed",
                "category": None,
                "description": None,
                "priority": None,
                "requested_start_date": None,
                "requested_completion_date": None,
                "order_payload": {"@type": "ProductOrder"},
                "created_at": "2026-12-06T18:00:00+00:00",
                "updated_at": "2026-12-06T18:00:00+00:00",
            }
        ],
    )
    result = router.handler(
        _create(
            _lifecycle_body(
                externalId=[
                    {
                        "@type": "ExternalIdentifier",
                        "owner": "cpq-simulator",
                        "externalIdentifierType": "ProductOrder",
                        "id": "ext-new-lifecycle-1",
                    }
                ]
            )
        ),
        None,
    )
    assert result["statusCode"] == 201
    new_order = _body(result)
    assert new_order["id"] != original_id
    assert new_order["productOrderItem"][0]["installedBaseReference"]["id"] == "ib-1"
    # The original completed order is unchanged.
    original_row = next(
        row for row in dsql.tables["product_order"] if row["id"] == original_id
    )
    assert original_row["state"] == "completed"

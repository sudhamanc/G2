"""The TMF651 Agreement read surface + seeding/state control + agreement-path
templates (add-intake-routing-and-agreement, tasks 6.1–6.3).

The CPQ simulator stands in for the external agreement system. These tests
cover the spec scenarios:

- "The platform reads a seeded agreement with contracted values";
- "Collection retrieval is paginated with totals";
- "Unknown agreement id returns 404";
- "Agreement state is changeable without redeployment";
- "Agreement read failure drives the platform's clean-failure path";
- "Agreement seeding and control endpoints are admin-protected";
- the **independent auth enforcement** of the agreementApiKey read surface and
  the admin-JWT control surface (threat-model build-verification point 5 — no
  auth fall-through in either direction);
- the agreement-path / mis-routed / over-quantity order templates and the
  rejection recording (a non-retryable target 4xx is recorded with the TMF
  error body and never retried; the same identity over both channels).
"""

from __future__ import annotations

from typing import Any

from cpq_testkit import (
    AGREEMENT_API_KEY,
    AGREEMENT_BASE,
    PM_TOKEN,
)

from cpq_simulator import deps
from cpq_simulator.seed import (
    AGREEMENT_DEMO_PRODUCT_SPEC_ID,
    SEED_AGREEMENTS,
    SEED_TEMPLATES,
)

AGREEMENT_SURFACE = f"{AGREEMENT_BASE}/agreement"


# ---------------------------------------------------------------------------
# 6.1 — the TMF651 Agreement read surface
# ---------------------------------------------------------------------------


def test_read_seeded_agreement_with_contracted_values(api: Any) -> None:
    """Spec: "The platform reads a seeded agreement with contracted values" —
    200 with the id, status, engaged parties, agreement period and agreement
    items with their contracted values."""
    client, *_rest = api
    status, agreement, _headers = client.agreement_call("GET", "/agreement/agr-1")
    assert status == 200
    assert agreement["id"] == "agr-1"
    assert agreement["@type"] == "Agreement"
    assert agreement["href"] == f"{AGREEMENT_BASE}/agreement/agr-1"
    assert agreement["status"] == "active"
    # engaged parties
    assert agreement["engagedParty"][0]["id"] == "cust-1"
    # agreement period
    assert agreement["agreementPeriod"]["endDateTime"] == "2027-06-30T00:00:00Z"
    # agreement items with contracted values
    item = agreement["agreementItem"][0]
    assert item["productSpecification"]["id"] == AGREEMENT_DEMO_PRODUCT_SPEC_ID
    assert item["quantity"] == 5
    assert item["price"]["amount"] == 1200.0


def test_collection_is_paginated_with_totals(api: Any) -> None:
    """Spec: "Collection retrieval is paginated with totals" — at most ``limit``
    agreements with ``X-Total-Count``/``X-Result-Count`` consistent with the
    query."""
    client, *_rest = api
    status, page, headers = client.agreement_call(
        "GET", "/agreement", query="offset=0&limit=2"
    )
    assert status == 200
    assert len(page) == 2
    assert headers["x-total-count"] == str(len(SEED_AGREEMENTS))
    assert headers["x-result-count"] == "2"
    # the full collection
    _status, all_page, all_headers = client.agreement_call("GET", "/agreement")
    assert len(all_page) == len(SEED_AGREEMENTS)
    assert all_headers["x-total-count"] == str(len(SEED_AGREEMENTS))
    assert all_headers["x-result-count"] == str(len(SEED_AGREEMENTS))


def test_unknown_agreement_id_returns_404(api: Any) -> None:
    """Spec: "Unknown agreement id returns 404" — a TMF-shaped 404."""
    client, *_rest = api
    status, payload, _headers = client.agreement_call("GET", "/agreement/nope")
    assert status == 404
    assert payload["reason"] == "NotFound"
    assert payload["code"] == "404"


def test_agreement_fields_selection(api: Any) -> None:
    """``fields=`` selection on the read surface; an unknown attribute is a 400."""
    client, *_rest = api
    status, agreement, _headers = client.agreement_call(
        "GET", "/agreement/agr-1", query="fields=id,status"
    )
    assert status == 200
    # the required identity fields (id/@type/name/status + href) ride along
    # regardless of the selection (TEST-CPQ-1 — a projection never produces a
    # schema-violating body)
    assert agreement["id"] == "agr-1"
    assert agreement["status"] == "active"
    assert agreement["@type"] == "Agreement"
    assert agreement["name"] == "Acme enterprise agreement"
    # a non-required, non-selected field is excluded
    assert "agreementType" not in agreement
    assert "agreementItem" not in agreement
    # a nested selection
    _status, nested, _headers = client.agreement_call(
        "GET", "/agreement/agr-1", query="fields=agreementPeriod.startDateTime"
    )
    assert _status == 200
    assert nested["agreementPeriod"] == {"startDateTime": "2026-01-01T00:00:00Z"}
    # an unknown attribute → 400
    status, payload, _headers = client.agreement_call(
        "GET", "/agreement/agr-1", query="fields=bogus"
    )
    assert status == 400
    assert payload["reason"] == "InvalidInput"


def test_agreement_read_failure_injection_fail(api: Any) -> None:
    """Spec: "Agreement read failure drives the platform's clean-failure path" —
    ``agreementReads.mode: fail`` makes every read a TMF 503."""
    client, *_rest = api
    # a healthy read first (seeds the store)
    status, _agreement, _headers = client.agreement_call("GET", "/agreement/agr-1")
    assert status == 200
    # configure the failure injection
    status, _config, _headers = client.call(
        "PUT", "/config", {"agreementReads": {"mode": "fail"}}
    )
    assert status == 200
    # every read now fails with a 503
    status, payload, _headers = client.agreement_call("GET", "/agreement/agr-1")
    assert status == 503
    assert payload["reason"] == "ServiceUnavailable"
    # even an unknown id fails with the 503 (the injection precedes the lookup)
    status, _payload, _headers = client.agreement_call("GET", "/agreement/nope")
    assert status == 503


def test_agreement_read_failure_injection_timeout(api: Any) -> None:
    """``agreementReads.mode: timeout`` hangs the read (the sleep seam is a
    no-op in tests) and then fails with a 503 — the hub classifies it a
    retryable target-timeout and the platform fails intake cleanly."""
    client, *_rest = api
    status, _config, _headers = client.call(
        "PUT", "/config", {"agreementReads": {"mode": "timeout"}}
    )
    assert status == 200
    status, payload, _headers = client.agreement_call("GET", "/agreement/agr-1")
    assert status == 503
    assert payload["reason"] == "ServiceUnavailable"


def test_agreement_read_latency_injection(api: Any) -> None:
    """``agreementReads.latencyMs`` injects a per-read latency (the sleep seam
    records it); the read still succeeds."""
    client, *_rest = api
    slept: list[float] = []
    deps.set_sleep(lambda seconds: slept.append(seconds))
    status, _config, _headers = client.call(
        "PUT", "/config", {"agreementReads": {"mode": "ok", "latencyMs": 250}}
    )
    assert status == 200
    status, agreement, _headers = client.agreement_call("GET", "/agreement/agr-1")
    assert status == 200
    assert agreement["id"] == "agr-1"
    assert 0.25 in slept


def test_invalid_agreement_reads_config_is_rejected(api: Any) -> None:
    """An invalid ``agreementReads`` config is a 400 and the previous config
    stays in effect."""
    client, *_rest = api
    status, payload, _headers = client.call(
        "PUT", "/config", {"agreementReads": {"mode": "teleport"}}
    )
    assert status == 400
    assert payload["reason"] == "InvalidInput"
    # the config still reads back without agreementReads (the default)
    _status, config, _headers = client.call("GET", "/config")
    assert "agreementReads" not in config


# ---------------------------------------------------------------------------
# Build-verification point 5 — the two auth schemes are independently enforced
# ---------------------------------------------------------------------------


def test_agreement_surface_requires_api_key_not_jwt(api: Any) -> None:
    """The agreement read surface authenticates with ``X-Api-Key`` only: a
    request with a valid JWT but no API key is a 401 (no fall-through to the
    admin-JWT path)."""
    client, *_rest = api
    # a valid admin JWT, no X-Api-Key → 401
    status, payload, _headers = client.call("GET", f"{AGREEMENT_BASE}/agreement/agr-1")
    assert status == 401
    assert payload["reason"] == "Unauthorized"
    # no auth at all → 401
    status, _payload, _headers = client.agreement_call(
        "GET", "/agreement/agr-1", api_key=None
    )
    assert status == 401


def test_agreement_surface_accepts_api_key_without_jwt(api: Any) -> None:
    """A request with a valid ``X-Api-Key`` and no JWT is served (the read
    surface does not require the admin JWT)."""
    client, *_rest = api
    status, agreement, _headers = client.agreement_call("GET", "/agreement/agr-1")
    assert status == 200
    assert agreement["id"] == "agr-1"


def test_agreement_surface_rejects_wrong_api_key(api: Any) -> None:
    """A wrong ``X-Api-Key`` is a 401 (constant-time comparison)."""
    client, *_rest = api
    status, _payload, _headers = client.agreement_call(
        "GET", "/agreement/agr-1", api_key="wrong-key"
    )
    assert status == 401


def test_control_surface_rejects_api_key_not_jwt(api: Any) -> None:
    """The control API authenticates with the admin JWT only: a request with an
    ``X-Api-Key`` but no JWT is a 401 (no fall-through to the API-key path)."""
    client, *_rest = api
    status, _payload, _headers = client.call(
        "GET", "/templates", headers={"X-Api-Key": AGREEMENT_API_KEY}, token=None
    )
    assert status == 401


def test_control_surface_requires_admin_role(api: Any) -> None:
    """A valid JWT without the ``admin`` role is a 403 on the control surface;
    no token is a 401."""
    client, *_rest = api
    status, _payload, _headers = client.call("GET", "/templates", token=PM_TOKEN)
    assert status == 403
    status, _payload, _headers = client.call("GET", "/templates", token=None)
    assert status == 401


def test_agreement_control_endpoints_reject_anonymous(api: Any) -> None:
    """Spec: "Agreement seeding and control endpoints are admin-protected" — a
    request without a token is a 401 and no agreement is changed."""
    client, *_rest = api
    status, _payload, _headers = client.call(
        "POST", "/agreements", {"id": "agr-x"}, token=None
    )
    assert status == 401
    status, _payload, _headers = client.call(
        "PUT", "/agreements/agr-1/state", {"status": "suspended"}, token=None
    )
    assert status == 401
    # agr-1 is unchanged (still active)
    _status, agreement, _headers = client.agreement_call("GET", "/agreement/agr-1")
    assert agreement["status"] == "active"


def test_agreement_control_endpoints_reject_non_admin(api: Any) -> None:
    """An authenticated caller holding only the order-operations role is a 403
    and no agreement is changed."""
    client, *_rest = api
    status, _payload, _headers = client.call(
        "POST", "/agreements", {"id": "agr-x"}, token=PM_TOKEN
    )
    assert status == 403
    status, _payload, _headers = client.call(
        "PUT", "/agreements/agr-1/state", {"status": "suspended"}, token=PM_TOKEN
    )
    assert status == 403
    _status, agreement, _headers = client.agreement_call("GET", "/agreement/agr-1")
    assert agreement["status"] == "active"


# ---------------------------------------------------------------------------
# 6.2 — agreement seeding + state control
# ---------------------------------------------------------------------------


def test_seed_agreement_creates_and_is_readable(api: Any) -> None:
    """``POST /_sim/cpq/agreements`` (seedAgreement) seeds an agreement the read
    surface then serves (201 + Location)."""
    client, *_rest = api
    payload = {
        "id": "agr-9",
        "@type": "Agreement",
        "name": "Test agreement",
        "agreementType": "commercial",
        "status": "active",
        "agreementPeriod": {
            "startDateTime": "2026-01-01T00:00:00Z",
            "endDateTime": "2027-06-30T00:00:00Z",
        },
        "engagedParty": [
            {
                "id": "cust-1",
                "name": "Acme Enterprises",
                "role": "buyer",
                "@type": "RelatedParty",
                "@referredType": "Organization",
            }
        ],
        "agreementItem": [
            {
                "id": "ai-1",
                "productSpecification": {
                    "id": AGREEMENT_DEMO_PRODUCT_SPEC_ID,
                    "version": "1",
                    "@type": "ProductSpecificationRef",
                },
                "quantity": 5,
            }
        ],
    }
    status, created, headers = client.call(
        "POST", "/agreements", payload, headers={"Idempotency-Key": "seed-1"}
    )
    assert status == 201
    assert created["id"] == "agr-9"
    assert headers["location"] == f"{AGREEMENT_BASE}/agreement/agr-9"
    # the read surface serves it
    _status, read, _headers = client.agreement_call("GET", "/agreement/agr-9")
    assert _status == 200
    assert read["name"] == "Test agreement"


def test_seed_agreement_duplicate_id_is_409(api: Any) -> None:
    """An id that already exists is a TMF 409 (use the state-control endpoint
    to change an existing agreement's state)."""
    client, *_rest = api
    payload = {
        "id": "agr-1",  # already seeded
        "@type": "Agreement",
        "name": "Duplicate",
        "status": "active",
    }
    status, payload_out, _headers = client.call("POST", "/agreements", payload)
    assert status == 409
    assert payload_out["reason"] == "StateConflict"


def test_seed_agreement_invalid_payload_is_400(api: Any) -> None:
    """A payload missing the required identity fields (or an invalid status) is
    a 400 naming the field."""
    client, *_rest = api
    # missing name
    status, payload, _headers = client.call(
        "POST", "/agreements", {"id": "agr-x", "@type": "Agreement", "status": "active"}
    )
    assert status == 400
    assert "name" in payload["message"]
    # invalid status
    status, payload, _headers = client.call(
        "POST",
        "/agreements",
        {"id": "agr-x", "@type": "Agreement", "name": "X", "status": "teleport"},
    )
    assert status == 400
    assert "status" in payload["message"]
    # wrong @type
    status, payload, _headers = client.call(
        "POST",
        "/agreements",
        {"id": "agr-x", "@type": "Contract", "name": "X", "status": "active"},
    )
    assert status == 400


def test_set_agreement_state_changes_state_without_redeploy(api: Any) -> None:
    """Spec: "Agreement state is changeable without redeployment" — a subsequent
    read reports the new state."""
    client, *_rest = api
    # agr-2 is seeded suspended; change it to active
    status, updated, _headers = client.call(
        "PUT", "/agreements/agr-2/state", {"status": "active"}
    )
    assert status == 200
    assert updated["id"] == "agr-2"
    assert updated["status"] == "active"
    # the read surface reports the new state (no redeployment)
    _status, read, _headers = client.agreement_call("GET", "/agreement/agr-2")
    assert _status == 200
    assert read["status"] == "active"


def test_set_agreement_state_unknown_id_is_404(api: Any) -> None:
    """An unknown id is a TMF-shaped 404."""
    client, *_rest = api
    status, payload, _headers = client.call(
        "PUT", "/agreements/nope/state", {"status": "active"}
    )
    assert status == 404
    assert payload["reason"] == "NotFound"


def test_set_agreement_state_invalid_status_is_400(api: Any) -> None:
    """An invalid state is a 400; an unknown key is a 400 naming the key."""
    client, *_rest = api
    status, payload, _headers = client.call(
        "PUT", "/agreements/agr-1/state", {"status": "teleport"}
    )
    assert status == 400
    assert "status" in payload["message"]
    status, payload, _headers = client.call(
        "PUT", "/agreements/agr-1/state", {"status": "active", "bogus": 1}
    )
    assert status == 400
    assert "bogus" in payload["message"]


def test_seed_and_reset_report_agreements_seeded(api: Any) -> None:
    """``/seed`` and ``/reset`` report ``agreementsSeeded`` (contract ›
    SeedResult/ResetResult). A fresh store seeds the demo agreements; a re-run
    is get-or-create (0 re-seeded)."""
    client, *_rest = api
    # a fresh store: the first seed creates the demo agreements + templates
    status, result, _headers = client.call("POST", "/seed")
    assert status == 200
    assert result["agreementsSeeded"] == len(SEED_AGREEMENTS)
    assert result["templatesSeeded"] == len(SEED_TEMPLATES)
    assert result["configCreated"] is True
    # a re-run is get-or-create: nothing re-seeded
    status, result, _headers = client.call("POST", "/seed")
    assert status == 200
    assert result["agreementsSeeded"] == 0
    assert result["templatesSeeded"] == 0
    assert result["configCreated"] is False
    # reset restores the config and reports the agreements (get-or-create)
    status, result, _headers = client.call("POST", "/reset")
    assert status == 200
    assert result["agreementsSeeded"] == 0
    assert result["configRestored"] is True


# ---------------------------------------------------------------------------
# 6.3 — agreement-aware order templates + rejection recording
# ---------------------------------------------------------------------------


def test_agreement_templates_are_seeded_with_the_right_shape(api: Any) -> None:
    """The three agreement-path templates exist with the contracted shapes."""
    client, *_rest = api
    # tpl-agreement-5site: carries the agreement reference, quantity within
    # the contracted value, 5 sites.
    _status, tpl, _headers = client.call("GET", "/templates/tpl-agreement-5site")
    assert tpl["productOrder"]["agreementReference"]["id"] == "agr-1"
    assert tpl["productOrder"]["productOrderItem"][0]["quantity"] == 3
    assert len(tpl["productOrder"]["place"]) == 5
    assert tpl["productOrder"]["relatedParty"][0]["partyOrPartyRole"]["id"] == "cust-1"
    # tpl-misrouted-12site: 12 sites, NO agreement reference.
    _status, tpl, _headers = client.call("GET", "/templates/tpl-misrouted-12site")
    assert "agreementReference" not in tpl["productOrder"]
    assert len(tpl["productOrder"]["place"]) == 12
    # tpl-agreement-overqty: quantity 8 > contracted 5.
    _status, tpl, _headers = client.call("GET", "/templates/tpl-agreement-overqty")
    assert tpl["productOrder"]["agreementReference"]["id"] == "agr-1"
    assert tpl["productOrder"]["productOrderItem"][0]["quantity"] == 8


def test_agreement_path_submission_is_recorded(api: Any) -> None:
    """Spec: "Agreement-path order is submitted and recorded" — the recorded
    submission shows the target's 201 with the created order id, and the
    recorded request payload carries the agreement reference."""
    client, target, *_rest = api
    client.call(
        "PUT",
        "/config",
        {"targetUrl": "https://abc123.execute-api.us-east-2.amazonaws.com"},
    )
    status, record, _headers = client.call(
        "POST",
        "/submissions",
        {"templateId": "tpl-agreement-5site"},
        headers={"Idempotency-Key": "agr-path-1"},
    )
    assert status == 201
    assert record["status"] == "completed"
    assert record["orderId"] == "po-1"  # the fake target's created order id
    # the recorded request payload carries the agreement reference
    assert record["request"]["agreementReference"]["id"] == "agr-1"
    # the target received the order with the agreement reference
    sent = target.calls[0]
    assert sent["body"]["agreementReference"]["id"] == "agr-1"


def test_misrouted_submission_is_recorded_with_rejection_and_no_retry(api: Any) -> None:
    """Spec: "Mis-routed submission is recorded with the rejection reason" — the
    target responds 400 with a TMF-shaped error body naming the rule; the
    simulator records the rejection with the error body and no retry is
    attempted."""
    from cpq_simulator.target_client import TargetResponse

    client, target, *_rest = api
    client.call(
        "PUT",
        "/config",
        {"targetUrl": "https://abc123.execute-api.us-east-2.amazonaws.com"},
    )
    # script a non-retryable 400 rejection (the routing rejection)
    rejection = {
        "code": "400",
        "reason": "IntakeRoutingRejected",
        "message": "order matches routing rule 'irr-site-count'; agreement path required",
        "status": "400",
    }
    target.script = [TargetResponse(400, rejection)]
    status, record, _headers = client.call(
        "POST",
        "/submissions",
        {"templateId": "tpl-misrouted-12site"},
        headers={"Idempotency-Key": "misrouted-1"},
    )
    assert status == 201
    assert record["status"] == "rejected"
    assert record["responseStatus"] == 400
    assert record["responseBody"] == rejection
    assert record["orderId"] is None
    # no retry: exactly one attempt
    assert record["attempts"] == 1
    assert len(target.calls) == 1


def test_same_agreement_template_keeps_one_identity_over_both_channels(
    api: Any,
) -> None:
    """Spec: "The same agreement-path template keeps one identity over both
    channels" — both submissions are recorded with the same ``externalId`` and
    ``Idempotency-Key``, so a target deduping on the natural key sees exactly
    one order."""
    sqs_target = "https://sqs.us-east-2.amazonaws.com/123456789012/order-intake"
    client, _target, sqs, _events, _db = api
    identity = {
        "templateId": "tpl-agreement-5site",
        "externalId": "ext-1",
        "idempotencyKey": "key-1",
    }
    # synchronous submission with an explicit identity
    client.call(
        "PUT",
        "/config",
        {"targetUrl": "https://abc123.execute-api.us-east-2.amazonaws.com"},
    )
    status, sync_record, _headers = client.call(
        "POST", "/submissions", identity, headers={"Idempotency-Key": "sync-1"}
    )
    assert status == 201
    assert sync_record["status"] == "completed"
    assert sync_record["externalId"] == "ext-1"
    assert sync_record["idempotencyKey"] == "key-1"
    # asynchronous submission with the SAME identity
    client.call(
        "PUT",
        "/config",
        {"channel": {"mode": "async", "kind": "sqs", "target": sqs_target}},
    )
    status, async_record, _headers = client.call(
        "POST", "/submissions", identity, headers={"Idempotency-Key": "async-1"}
    )
    assert status == 201
    assert async_record["status"] == "completed"
    assert async_record["externalId"] == "ext-1"
    assert async_record["idempotencyKey"] == "key-1"
    # both recorded with the same identity
    assert sync_record["externalId"] == async_record["externalId"] == "ext-1"
    assert sync_record["idempotencyKey"] == async_record["idempotencyKey"] == "key-1"
    # the async channel received the message with the same identity
    assert sqs.sent
    assert sqs.sent[0]["MessageAttributes"]["externalId"]["StringValue"] == "ext-1"
    assert sqs.sent[0]["MessageAttributes"]["Idempotency-Key"]["StringValue"] == "key-1"


def test_agreement_templates_are_in_the_seeded_set() -> None:
    """The three agreement-path templates are part of the seeded template set
    (a data-defined addition, not code)."""
    assert "tpl-agreement-5site" in SEED_TEMPLATES
    assert "tpl-misrouted-12site" in SEED_TEMPLATES
    assert "tpl-agreement-overqty" in SEED_TEMPLATES
    assert set(SEED_AGREEMENTS) == {"agr-1", "agr-2", "agr-3"}

"""Product-ordering security tests (task 8.2 of add-product-ordering).

Threat-model mitigations verified end to end through the **real** router and
handlers (the ``product_ordering_wsgi`` contract harness), not just at the
unit level:

* **(a) T-5/T-6 — mass assignment.** The create payload is closed
  (``additionalProperties: false``): a server-managed key (``state``, ``id``,
  ``href``, ``creationDate``) or any key outside the allowlist is rejected
  with a TMF 400 **naming the key**, and nothing is stored. The merge-patch
  payload and the cancellation payload are closed the same way.
* **(b) T-7 — injection.** A hostile ``state`` filter, ``fields=``, paging
  value or ``{id}`` is rejected at the boundary (400/404); the hostile value
  never reaches the SQL text (it is a bound parameter or rejected before the
  query).
* **(c) T-9/T-10 — the M2M secret/token never leaks.** On the token-exchange
  failure path the sentinel client secret appears in no log record, response
  body or exception message.
* **(d) T-2/T-3 — order-intake authorization.** The CPQ simulator's M2M
  client is accepted on commands; an authenticated caller without the action
  is denied 403; an unavailable policy service fails closed 503. (Real-Cedar
  acceptance/deny against the deployed stack is the deploy-smoke check, task
  8.4 — moto cannot exercise real IAM, the m-0015 lesson.)
* **(e) T-7 — ``fields=`` never reaches SQL text.** The selection is a
  post-query projection; the SQL text is identical with and without it.

(req: threat-model T-2/T-3/T-5/T-6/T-7/T-9/T-10; AGENTS.md §8.6.)
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Make the contract harness (and the service it drives) importable. The
# harness installs the caller injection and the fakes at import.
sys.path.insert(0, str(ROOT / "tests" / "contract"))

from product_ordering_wsgi import (
    ACTIVE_VERSION_ID,
    CPQ_M2M_CALLER,
    IDEMPOTENCY_TABLE,
    ORDER_OPERATIONS_CALLER,
    PM_CALLER,
    agreement_client,
    call,
    clear_policy,
    dsql,
    idempotency_table_env,
    reset_harness,
    seed_default_rules,
    set_caller,
    set_policy,
)

BASE = "/tmf-api/productOrderingManagement/v5"
COLLECTION = f"{BASE}/productOrder"
CANCEL_COLLECTION = f"{BASE}/cancelProductOrder"

#: The sentinel M2M client secret: it must never appear in a log record,
#: response body or exception message on any failure path.
SENTINEL_SECRET = "SENTINEL-M2M-SECRET-DO-NOT-LEAK-9f86d081884c7d65"


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests."""
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = os.environ["IDEMPOTENCY_TABLE_NAME"]
    desc = client.describe_table(TableName=table)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict | None = None
    while True:
        resp = client.scan(
            TableName=table, **({"ExclusiveStartKey": start_key} if start_key else {})
        )
        for item in resp.get("Items", []):
            client.delete_item(TableName=table, Key={a: item[a] for a in key_attrs})
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> Any:
    """A moto-backed DynamoDB idempotency table for the whole module.

    Uses the harness's table name (shared with the contract module — the
    ``IdempotencyGateway`` caches its persistence layer and the table name on
    first use, so a divergent name would make the cached layer look for a
    table absent from the current moto context).
    """
    import boto3
    from moto import mock_aws

    with idempotency_table_env(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    """Fresh DSQL + an empty idempotency table before every test."""
    reset_harness()
    _clear_idempotency_table()


def _order_body(external_id: str, **overrides: Any) -> dict:
    """A valid create payload citing the fake catalog's active version."""
    body: dict[str, Any] = {
        "@type": "ProductOrder",
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": external_id,
            }
        ],
        "productOrderItem": [
            {
                "id": "1",
                "action": "add",
                "product": {
                    "@type": "Product",
                    "productSpecification": {
                        "id": ACTIVE_VERSION_ID,
                        "version": "1",
                        "@type": "ProductSpecificationRef",
                    },
                    "productCharacteristic": [
                        {
                            "name": "bandwidthMbps",
                            "valueType": "integer",
                            "value": 1000,
                        }
                    ],
                },
            }
        ],
    }
    body.update(overrides)
    return body


def _create(external_id: str, *, key: str | None = None, **overrides: Any) -> Any:
    headers = {"Idempotency-Key": key} if key else {}
    return call(
        "POST",
        COLLECTION,
        headers=headers,
        json_body=_order_body(external_id, **overrides),
    )


def _order_count() -> int:
    result = call("GET", COLLECTION)
    assert result.status == 200
    return int(result.headers["x-total-count"])


def _assert_tmf_error(result: Any, status: int) -> None:
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"


def _sql_texts() -> list[str]:
    """Every SQL statement the fake DSQL has executed (T-7 assertions)."""
    return [sql for sql, _params in dsql().executed]


# ===========================================================================
# (a) T-5/T-6 — mass assignment on the closed create / PATCH / cancel payloads
# ===========================================================================


@pytest.mark.parametrize("key", ["state", "id", "href", "creationDate"])
def test_a_create_mass_assignment_server_managed_key_400_naming(key: str) -> None:
    """T-6: a server-managed key on create is rejected 400 naming the key."""
    before = _order_count()
    result = _create("ext-mass-a", key="key-mass-a", **{key: "injected"})
    _assert_tmf_error(result, 400)
    assert key in result.body["message"], "the message names the offending key"
    assert _order_count() == before, "nothing is stored"


def test_a_create_unknown_key_400_naming() -> None:
    """T-6: any key outside the create allowlist is rejected naming the key."""
    before = _order_count()
    result = _create("ext-mass-b", key="key-mass-b", totallyUnknownField="x")
    _assert_tmf_error(result, 400)
    assert "totallyUnknownField" in result.body["message"]
    assert _order_count() == before, "nothing is stored"


def test_a_patch_mass_assignment_state_400_naming() -> None:
    """T-5: ``state`` on a merge-patch is rejected 400 naming the key."""
    created = _create("ext-mass-patch", key="key-mass-patch")
    order_id = created.body["id"]
    refused = call(
        "PATCH",
        f"{COLLECTION}/{order_id}",
        json_body={"state": "completed"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 400)
    assert "state" in refused.body["message"], "the message names the offending key"
    read = call("GET", f"{COLLECTION}/{order_id}").body
    assert read["state"] == "acknowledged", "the order is unchanged"


@pytest.mark.parametrize(
    "key",
    [
        "externalId",
        "productOrderItem",
        "orderRelationship",
        "id",
        "href",
        "creationDate",
    ],
)
def test_a_patch_unknown_key_400_naming(key: str) -> None:
    """T-5: any key outside the patchable allowlist is rejected naming the key."""
    created = _create("ext-mass-patch2", key="key-mass-patch2")
    order_id = created.body["id"]
    refused = call(
        "PATCH",
        f"{COLLECTION}/{order_id}",
        json_body={key: "injected"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 400)
    assert key in refused.body["message"], "the message names the offending key"


def test_a_cancel_mass_assignment_state_400_naming() -> None:
    """T-6: ``state`` on a cancellation is rejected 400 naming the key."""
    created = _create("ext-mass-cancel", key="key-mass-cancel")
    order_id = created.body["id"]
    refused = call(
        "POST",
        CANCEL_COLLECTION,
        headers={"Idempotency-Key": "key-mass-cancel-1"},
        json_body={
            "@type": "CancelProductOrder",
            "productOrder": {"@type": "ProductOrderRef", "id": order_id},
            "state": "cancelled",
        },
    )
    _assert_tmf_error(refused, 400)
    assert "state" in refused.body["message"], "the message names the offending key"
    read = call("GET", f"{COLLECTION}/{order_id}").body
    assert read["state"] == "acknowledged", "the order is unchanged"


def test_a_rejected_mass_assignment_changes_nothing() -> None:
    """T-5/T-6: a rejected mass-assignment attempt stores nothing at all."""
    before = _order_count()
    outbox_before = len(dsql().tables.get("product_ordering_outbox", []))
    _create("ext-mass-nothing", key="key-mass-nothing", state="completed", id="hack")
    assert _order_count() == before, "no order is created"
    assert len(dsql().tables.get("product_ordering_outbox", [])) == outbox_before, (
        "no event is published"
    )


# ===========================================================================
# (b) T-7 — injection attempts through state filter, fields=, paging and {id}
# ===========================================================================


def test_b_state_filter_injection_rejected() -> None:
    """T-7: a hostile ``state`` filter is rejected; it never reaches SQL."""
    hostile = "inProgress'; DROP TABLE product_order; --"
    result = call("GET", f"{COLLECTION}?state={hostile}")
    _assert_tmf_error(result, 400)
    # The hostile fragment appears in no SQL statement text.
    assert not any("DROP TABLE" in sql for sql in _sql_texts())


def test_b_fields_injection_rejected() -> None:
    """T-7: a hostile ``fields=`` attribute is rejected; never in SQL text."""
    hostile = "id; DROP TABLE product_order"
    result = call("GET", f"{COLLECTION}?fields={hostile}")
    _assert_tmf_error(result, 400)
    assert not any("DROP TABLE" in sql for sql in _sql_texts())


def test_b_paging_injection_rejected() -> None:
    """T-7: a hostile paging value is rejected; never in SQL text."""
    result = call("GET", f"{COLLECTION}?offset=0; DROP TABLE product_order")
    _assert_tmf_error(result, 400)
    assert not any("DROP TABLE" in sql for sql in _sql_texts())


def test_b_path_id_injection_rejected_404() -> None:
    """T-7: a hostile ``{id}`` is a 404 (no such resource); never in SQL text."""
    hostile = "abc'; DROP TABLE product_order; --"
    result = call("GET", f"{COLLECTION}/{hostile}")
    _assert_tmf_error(result, 404)
    assert not any("DROP TABLE" in sql for sql in _sql_texts())


def test_b_hostile_values_are_bound_parameters_never_interpolated() -> None:
    """T-7: a *valid* filter value is a bound parameter, never in SQL text."""
    # A valid state filter executes a query; the state value must be a bound
    # parameter (in the params tuple), not interpolated into the SQL text.
    result = call("GET", f"{COLLECTION}?state=acknowledged")
    assert result.status == 200
    state_queries = [
        (sql, params)
        for sql, params in dsql().executed
        if params and "acknowledged" in [str(p) for p in params]
    ]
    assert state_queries, "the state filter reached the query as a parameter"
    for sql, _params in state_queries:
        assert "acknowledged" not in sql, "the value is bound, never in the SQL text"


# ===========================================================================
# (c) T-9/T-10 — the M2M secret never leaks on the token-exchange failure path
# ===========================================================================


def test_c_sentinel_secret_never_leaks_on_token_exchange_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """T-9/T-10: the client secret is in no log, exception or response."""
    from product_ordering import deps, m2m

    class SentinelSecrets:
        def get_secret_value(self, *, SecretId: str) -> dict[str, Any]:
            return {"SecretString": SENTINEL_SECRET}

    deps.set_secrets(SentinelSecrets())
    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "client-product-ordering-m2m")
    monkeypatch.setenv(
        "GALAXY_AUTH_TOKEN_ENDPOINT", "https://token.example.com/oauth2/token"
    )
    m2m.reset_token_cache()

    def failing_urlopen(request: Any, timeout: float) -> Any:
        raise OSError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", failing_urlopen)
    with caplog.at_level(logging.DEBUG), pytest.raises(RuntimeError) as exc_info:
        m2m.m2m_token_provider()()
    # The secret appears in neither the exception message nor any log record.
    assert SENTINEL_SECRET not in str(exc_info.value)
    for record in caplog.records:
        assert SENTINEL_SECRET not in record.getMessage()
        assert SENTINEL_SECRET not in repr(record.msg)
    m2m.reset_token_cache()
    deps.set_secrets(None)


def test_c_sentinel_secret_absent_from_failure_responses() -> None:
    """T-9/T-10: no failure response body carries the M2M secret."""
    # The catalog-unavailable and policy-unavailable failure paths are the
    # router-reachable failure surfaces; neither body may carry a secret.
    from galaxy_common.tmf import TmfApiError, TmfErrorKind
    from product_ordering_wsgi import set_catalog

    set_catalog(
        raises=TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="CatalogUnavailable"
        )
    )
    result = _create("ext-secret-leak", key="key-secret-leak")
    _assert_tmf_error(result, 503)
    body_str = str(result.body)
    assert SENTINEL_SECRET not in body_str
    assert "secret" not in body_str.lower()


# ===========================================================================
# (d) T-2/T-3 — order-intake authorization (fake-Cedar; real-Cedar is 8.4)
# ===========================================================================


def test_d_machine_caller_accepted_on_command() -> None:
    """T-2: the CPQ simulator's M2M client is accepted on a command."""
    set_caller(CPQ_M2M_CALLER)
    created = _create("ext-machine-sec", key="key-machine-sec")
    assert created.status == 201
    assert created.body["state"] == "acknowledged"


def test_d_user_without_action_denied_403() -> None:
    """T-2: an authenticated caller without the action is denied 403."""
    before = _order_count()
    set_caller(PM_CALLER)
    set_policy(decision="EXPLICIT_DENY")
    result = _create("ext-denied-sec", key="key-denied-sec")
    _assert_tmf_error(result, 403)
    clear_policy()
    set_caller(ORDER_OPERATIONS_CALLER)
    assert _order_count() == before, "no order is created"


def _assert_read_refused(result: Any) -> None:
    """A refused read is 403 TMF Error only, no data and no count headers."""
    _assert_tmf_error(result, 403)
    assert set(result.body) <= {
        "code",
        "reason",
        "message",
        "status",
        "referenceError",
        "@type",
    }
    assert "x-total-count" not in result.headers
    assert "x-result-count" not in result.headers
    assert "relatedParty" not in str(result.body)
    assert "productOrderItem" not in str(result.body)


def test_d_reads_require_a_policy_allow_not_just_a_token() -> None:
    """T-2 / spec: reads are policy-decided — a denied policy blocks every
    read (collection, item, sub-resources) with 403 and a policy allow
    returns 200 (rewritten auth-only pin, tasks 8.2/8.3).

    Scenarios: A policy-denied caller cannot read orders; A project manager
    reads an assigned customer's order by id / item relationships / a
    cancellation (the allow leg runs as the unrestricted orderOperations
    caller; the customer-scoped cases live in the dedicated scope suite).
    """
    created = _create("ext-read-sec", key="key-read-sec")
    order_id = created.body["id"]
    # Seed a second item, one relationship and one cancellation for the
    # sub-resource reads.
    items = dsql().tables["product_order_item"]
    first_item = next(row for row in items if row["order_id"] == order_id)
    second_item = dict(first_item)
    second_item["id"] = "11111111-1111-4111-8111-111111111111"
    second_item["item_key"] = "2"
    dsql().seed("product_order_item", [second_item])
    dsql().seed(
        "product_order_item_relationship",
        [
            {
                "id": "22222222-2222-4222-8222-222222222222",
                "order_id": order_id,
                "item_id": str(first_item["id"]),
                "related_item_id": str(second_item["id"]),
                "relationship_type": "bundles",
                "created_at": "2026-12-06T18:00:02+00:00",
            }
        ],
    )
    dsql().seed(
        "product_order_cancellation",
        [
            {
                "id": "33333333-3333-4333-8333-333333333333",
                "order_id": order_id,
                "state": "inProgress",
                "cancellation_reason": "withdrawn",
                "requested_cancellation_date": None,
                "ponr_report": None,
                "effective_cancellation_date": None,
                "created_at": "2026-06-06T18:00:00+00:00",
                "updated_at": "2026-06-06T18:00:00+00:00",
            }
        ],
    )

    # Deny: every read is refused 403 TMF Error with no data or counts.
    set_policy(decision="EXPLICIT_DENY")
    for path in (
        COLLECTION,
        f"{COLLECTION}/{order_id}",
        f"{COLLECTION}/{order_id}/productOrderItemRelationship",
        f"{CANCEL_COLLECTION}/33333333-3333-4333-8333-333333333333",
    ):
        refused = call("GET", path)
        _assert_read_refused(refused)

    # Allow: the healthy default returns 200 on the same reads.
    clear_policy()
    set_caller(ORDER_OPERATIONS_CALLER)
    collection = call("GET", COLLECTION)
    assert collection.status == 200
    assert collection.headers.get("x-total-count") is not None
    assert call("GET", f"{COLLECTION}/{order_id}").status == 200
    relationships = call(
        "GET", f"{COLLECTION}/{order_id}/productOrderItemRelationship"
    )
    assert relationships.status == 200
    assert relationships.headers.get("x-total-count") == "1"
    cancellation = call(
        "GET", f"{CANCEL_COLLECTION}/33333333-3333-4333-8333-333333333333"
    )
    assert cancellation.status == 200


def test_d_policy_unavailable_fails_closed_503() -> None:
    """T-3: an unavailable policy service fails closed — access is never granted."""
    before = _order_count()
    set_policy(raises=RuntimeError("VP timeout"))
    result = _create("ext-vp-outage-sec", key="key-vp-outage-sec")
    _assert_tmf_error(result, 503)
    assert result.body["reason"] == "PolicyServiceUnavailable"
    clear_policy()
    assert _order_count() == before, "fail closed — nothing is created"


# ===========================================================================
# (e) T-7 — fields= is a post-query projection, never in the SQL text
# ===========================================================================


def test_e_fields_projection_does_not_change_sql_text() -> None:
    """T-7: the SQL text is identical with and without ``fields=``."""
    _create("ext-fields-sec", key="key-fields-sec")
    # Capture the SQL of a plain list.
    dsql().executed.clear()
    plain = call("GET", COLLECTION)
    assert plain.status == 200
    plain_sql = _sql_texts()
    # Capture the SQL of a fields=-selected list.
    dsql().executed.clear()
    selected = call("GET", f"{COLLECTION}?fields=category")
    assert selected.status == 200
    selected_sql = _sql_texts()
    # The projection is post-query: the SQL text is unchanged.
    assert plain_sql == selected_sql, "fields= never reaches the SQL text"
    # And the projection is applied to the response: identity fields always
    # survive; the non-selected externalId is dropped.
    for item in selected.body:
        assert {"id", "href", "@type", "state"} <= set(item)
        assert "externalId" not in item


# ===========================================================================
# add-intake-routing-and-agreement (task 8.3) — the intake-routing / agreement
# surfaces' security properties, verified through the real router:
#
#  * **(f) T-6/T-7 — closed rule payloads + rule-command authorization.**
#    Server-assigned keys on the rule create/PATCH payloads are rejected 400
#    naming the key (the rule set is unchanged); the ``manageIntakeRules``
#    command is denied 403 for a caller without the action, 401 without a
#    token, and fails closed 503 when the policy service is unavailable.
#  * **(g) T-3/T-4/T-15 — the agreement read is id-only, fail-closed and
#    leak-free.** The hub read resolves by ``agreementReference.id`` only (the
#    ``href`` is never fetched — it appears in no read call and no SQL); an
#    unavailable/failed agreement read fails intake cleanly (503/400) storing
#    nothing and leaking no internal detail or target response body; an
#    incomparable contracted value is a violation (fail closed, never a silent
#    pass). (The malformed-payload → 503 and type-mismatch detection logic is
#    ``services/product-ordering/tests/test_agreement.py`` /
#    ``test_validation.py`` — the unit level; this suite proves the end-to-end
#    clean-failure + no-leak posture through the router.)
#  * **(h) T-7 — closed ProductOrder create.** The server-assigned intake
#    fields (``intakePath``, ``contractedValueValidation``) are rejected on
#    create, naming the key.
# ===========================================================================

ROUTING_RULES = f"{BASE}/intakeRoutingRule"
VALIDATION_RULES = f"{BASE}/contractedValueValidationRule"


def _rule_body(**overrides: Any) -> dict:
    body: dict[str, Any] = {
        "@type": "IntakeRoutingRule",
        "name": "Priority orders stay transactional",
        "condition": [
            {"field": "itemCharacteristic.priority-order", "op": "eq", "value": True}
        ],
        "targetPath": "transactional",
    }
    body.update(overrides)
    return body


def _validation_rule_body(**overrides: Any) -> dict:
    body: dict[str, Any] = {
        "@type": "ContractedValueValidationRule",
        "name": "Ordered quantity within contracted quantity",
        "orderedValue": {"kind": "itemQuantity"},
        "contractedValue": {"kind": "agreementItemQuantity"},
        "comparison": "lte",
    }
    body.update(overrides)
    return body


def _agreement_payload(**overrides: Any) -> dict:
    payload: dict[str, Any] = {
        "id": "agr-1",
        "status": "active",
        "agreementPeriod": {
            "startDateTime": "2026-01-01T00:00:00Z",
            "endDateTime": "2027-06-30T00:00:00Z",
        },
        "engagedParty": [{"id": "cust-1"}],
        "agreementItem": [
            {
                "id": "ai-1",
                "productSpecification": {"id": ACTIVE_VERSION_ID},
                "quantity": 5,
            }
        ],
    }
    payload.update(overrides)
    return payload


def _agreement_order(external_id: str, **overrides: Any) -> dict:
    body = _order_body(external_id, **overrides)
    body["place"] = [{"code": f"site-{i}"} for i in range(3)]
    body["relatedParty"] = [{"role": "customer", "partyOrPartyRole": {"id": "cust-1"}}]
    body["requestedCompletionDate"] = "2027-03-01T00:00:00Z"
    body["agreementReference"] = {
        "id": "agr-1",
        "href": "/tmf-api/agreementManagement/v5/agreement/agr-1",
        "@type": "AgreementRef",
    }
    body["productOrderItem"][0]["quantity"] = 3
    return body


# -- (f) T-6/T-7 — closed rule payloads -------------------------------------


@pytest.mark.parametrize(
    "key", ["id", "href", "seeded", "conditionVersion", "createdBy", "createdAt"]
)
def test_f_rule_create_server_assigned_key_400_naming_the_key(key: str) -> None:
    """T-6: a server-assigned key on a routing-rule create is rejected 400
    naming the key; the rule set is unchanged."""
    result = call(
        "POST",
        ROUTING_RULES,
        headers={"Idempotency-Key": f"sec-rule-closed-{key}"},
        json_body=_rule_body(**{key: "injected-value"}),
    )
    _assert_tmf_error(result, 400)
    assert key in str(result.body.get("message", ""))
    assert call("GET", ROUTING_RULES).body == []


def test_f_rule_patch_server_assigned_key_400_naming_the_key() -> None:
    """T-6: a server-assigned key on a routing-rule PATCH is rejected 400
    naming the key."""
    seed_default_rules()
    rule = call("GET", ROUTING_RULES).body[0]
    result = call(
        "PATCH",
        f"{ROUTING_RULES}/{rule['id']}",
        headers={"Content-Type": "application/merge-patch+json"},
        json_body={"seeded": False},
    )
    _assert_tmf_error(result, 400)
    assert "seeded" in str(result.body.get("message", ""))


def test_f_validation_rule_create_server_assigned_key_400() -> None:
    """T-6: a server-assigned key on a validation-rule create is rejected 400
    naming the key; the rule set is unchanged."""
    result = call(
        "POST",
        VALIDATION_RULES,
        headers={"Idempotency-Key": "sec-cvr-closed"},
        json_body=_validation_rule_body(conditionVersion="2.0"),
    )
    _assert_tmf_error(result, 400)
    assert "conditionVersion" in str(result.body.get("message", ""))
    assert call("GET", VALIDATION_RULES).body == []


# -- (f) T-6 — rule-command authorization (manageIntakeRules, fail closed) ---


def test_f_rule_command_denied_caller_403_no_rule_created() -> None:
    """A caller denied the manageIntakeRules action is rejected 403 and no
    rule is created."""
    set_policy(decision="EXPLICIT_DENY")
    set_caller(PM_CALLER)
    result = call(
        "POST",
        ROUTING_RULES,
        headers={"Idempotency-Key": "sec-rule-denied"},
        json_body=_rule_body(),
    )
    _assert_tmf_error(result, 403)
    assert call("GET", ROUTING_RULES).body == []


def test_f_rule_command_no_token_401() -> None:
    """A request without a token is rejected 401 (TMF shape)."""
    result = call(
        "POST",
        ROUTING_RULES,
        headers={"Authorization": None, "Idempotency-Key": "sec-rule-anon"},
        json_body=_rule_body(),
    )
    _assert_tmf_error(result, 401)


def test_f_rule_command_policy_unavailable_503_fail_closed() -> None:
    """An unavailable policy service fails the rule command closed 503 — no
    rule is created (the authorization is never skipped)."""
    set_policy(raises=RuntimeError("policy service unreachable"))
    result = call(
        "POST",
        ROUTING_RULES,
        headers={"Idempotency-Key": "sec-rule-vp-down"},
        json_body=_rule_body(),
    )
    _assert_tmf_error(result, 503)
    assert call("GET", ROUTING_RULES).body == []


# -- (g) T-3/T-4 — the agreement read is id-only, fail-closed, leak-free -----


def test_g_agreement_read_resolves_by_id_only_href_never_fetched() -> None:
    """T-3/T-4: the agreement read resolves by ``agreementReference.id`` only —
    the ``href`` is never fetched. The href value appears in no hub read call
    and no SQL statement."""
    seed_default_rules()
    agreement_client().agreements["agr-1"] = _agreement_payload()
    href = "/tmf-api/agreementManagement/v5/agreement/agr-1"
    dsql().executed.clear()
    created = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "sec-agr-idonly"},
        json_body=_agreement_order("ext-agr-idonly"),
    )
    assert created.status == 201, created.body
    # The hub read was made with the id, and the recorded call carries no URL.
    assert agreement_client().calls, "the agreement read was performed"
    assert all(c["agreement_id"] == "agr-1" for c in agreement_client().calls)
    assert all("url" not in c and "href" not in c for c in agreement_client().calls)
    # The href value never reaches a SQL statement (the read is id-only).
    assert not any(href in sql for sql in _sql_texts())


def test_g_agreement_system_unavailable_503_clean_no_order_no_leak() -> None:
    """T-15/D13: an unavailable agreement system fails intake cleanly 503,
    stores no order, and leaks no internal detail or target response body."""
    seed_default_rules()
    agreement_client().raises = _tmf_503()
    result = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "sec-agr-503"},
        json_body=_agreement_order("ext-agr-503"),
    )
    _assert_tmf_error(result, 503)
    assert result.body["reason"] == "AgreementSystemUnavailable"
    # No order stored, and the failure carries no internal detail.
    assert _order_count() == 0
    blob = str(result.body)
    assert "Traceback" not in blob and "SENTINEL" not in blob


def test_g_agreement_verification_failure_400_no_target_body_leak() -> None:
    """T-15/D13: a failed agreement verification rejects 400 without echoing
    the target's response body or internal detail."""
    seed_default_rules()
    # An unknown agreement id → the hub's target-4xx verdict (D13 → 400).
    result = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "sec-agr-400"},
        json_body=_agreement_order(
            "ext-agr-400",
            agreementReference={
                "id": "agr-unknown",
                "href": "/tmf-api/agreementManagement/v5/agreement/agr-unknown",
                "@type": "AgreementRef",
            },
        ),
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "AgreementVerificationFailed"
    assert _order_count() == 0
    # The 400 names the agreement and the fact of rejection — no target body,
    # no stack trace, no sentinel secret.
    blob = str(result.body)
    assert "Traceback" not in blob and "SENTINEL" not in blob


def test_g_incomparable_contracted_value_is_a_violation_not_a_silent_pass() -> None:
    """T-15: a value that cannot be compared with its counterpart is a
    **violation** — the order is rejected 400, never silently accepted (fail
    closed). Via the API the reachable incomparable case for the shipped
    quantity rule is a **missing** ordered value (the order item carries no
    quantity to compare against the contracted quantity); the literal
    string-vs-number type mismatch is proven at the pure-function level in
    ``services/product-ordering/tests/test_validation.py::
    test_type_mismatched_values_are_violations``."""
    seed_default_rules()
    agreement_client().agreements["agr-1"] = _agreement_payload()
    body = _agreement_order("ext-agr-mismatch")
    # The order item carries no quantity → the itemQuantity rule has no ordered
    # value to compare → a violation (fail closed), not a silent pass.
    del body["productOrderItem"][0]["quantity"]
    result = call(
        "POST",
        COLLECTION,
        headers={"Idempotency-Key": "sec-agr-mismatch"},
        json_body=body,
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "ContractedValueViolation"
    assert _order_count() == 0


def _tmf_503():
    from galaxy_common.tmf import TmfApiError, TmfErrorKind

    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="AgreementSystemUnavailable"
    )


# -- (h) T-7 — closed ProductOrder create (new server-assigned fields) -------


@pytest.mark.parametrize("key", ["intakePath", "contractedValueValidation"])
def test_h_product_order_create_server_assigned_intake_field_400(key: str) -> None:
    """T-7: the server-assigned intake fields are rejected on create, naming
    the key (they are never accepted from a client)."""
    value = "agreement" if key == "intakePath" else {"agreementId": "agr-1"}
    result = _create("ext-closed-intake", key=f"sec-closed-{key}", **{key: value})
    _assert_tmf_error(result, 400)
    assert key in str(result.body.get("message", ""))
    assert _order_count() == 0

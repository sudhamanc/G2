"""Service-ordering security tests (task 8.2 of add-service-ordering).

Threat-model mitigations verified end to end through the **real** router and
handlers (the ``service_ordering_wsgi`` contract harness), not just at the
unit level:

* **(a) T-5/T-6 — mass assignment.** The decomposition, cancellation and
  status-report payloads are closed (``additionalProperties: false``): a
  server-managed key (``state``, ``id``, ``href``) or any key outside the
  allowlist is rejected with a TMF 400 **naming the key**, and nothing is
  stored. The merge-patch payload is closed the same way (``state`` is never
  patchable; hold/unhold are dedicated actions).
* **(b) T-7 — injection.** A hostile ``state``/``productOrderId`` filter,
  ``fields=``, paging value or ``{id}`` is rejected at the boundary (400/404);
  the hostile value never reaches the SQL text (it is a bound parameter or
  rejected before the query).
* **(c) T-9/T-10 — the M2M secret/token never leaks.** On the token-exchange
  failure path the sentinel client secret appears in no log record, response
  body or exception message; no failure response body carries it either.
* **(d) T-2/T-3 — service-ordering authorization (fake-Cedar here).** The
  service-ordering M2M client is accepted on commands; an authenticated caller
  without the action is denied 403; an unavailable policy service fails closed
  503; reads are policy-decided (a scripted deny refuses 403, a policy allow
  returns 200 on collection, item, cancellation and decomposition). The
  **real-Cedar** acceptance/deny
  against the deployed stack (the m-0015 lesson — moto cannot exercise real
  IAM) and the publisher-impersonation rejection at the hub boundary are the
  cloud-marked legs of ``tests/integration/test_service_ordering_dev.py``
  (run after the deploy, task 10.1).
* **(e) T-7 — ``fields=`` never reaches SQL text.** The selection is a
  post-query projection; the SQL text is identical with and without it.
* **(f) TM-SO-02 / T-8 — traversal-shaped ``productOrderId``.** Values
  containing ``../``, ``/`` or encoded variants are rejected 400 naming the
  field at **every** boundary (sync command body, ``GET
  /decomposition/{productOrderId}`` path, collection filter, async ``orderid``
  extension) with **no outbound call and nothing stored** — a path-significant
  id can never reach another product-ordering route.

(req: threat-model T-2/T-3/T-5/T-6/T-7/T-8/T-9/T-10/TM-SO-02; AGENTS.md §8.6.)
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

from service_ordering_wsgi import (
    M2M_CALLER,
    ORDER_OPERATIONS_CALLER,
    PM_CALLER,
    call,
    clear_policy,
    dsql,
    idempotency_table_env,
    product_orders,
    published_envelopes,
    reset_harness,
    set_caller,
    set_catalog,
    set_policy,
)

BASE = "/tmf-api/serviceOrderingManagement/v5"
COLLECTION = f"{BASE}/serviceOrder"
DECOMPOSITION = f"{BASE}/decomposition"
CANCEL_COLLECTION = f"{BASE}/cancelServiceOrder"

#: A product order id the fake product-order client serves (a UUID).
PO_ID = "a1b2c3d4-0000-4000-8000-000000000001"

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
            TableName="galaxy-idempotency-so-contract",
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


def _register_order(order_id: str = PO_ID, *, state: str = "acknowledged") -> str:
    from service_ordering_wsgi import product_order

    product_orders().orders[order_id] = product_order(order_id, state=state)
    return order_id


def _decompose(order_id: str = PO_ID, *, key: str | None = None, **extra: Any) -> Any:
    headers = {"Idempotency-Key": key} if key else {}
    return call(
        "POST", DECOMPOSITION, headers=headers, json_body={"productOrderId": order_id, **extra}
    )


def _service_order_count() -> int:
    result = call("GET", COLLECTION)
    assert result.status == 200
    return int(result.headers["x-total-count"])


def _assert_tmf_error(result: Any, status: int) -> None:
    assert result.status == status, f"expected {status}, got {result.status}: {result.body}"
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"


def _sql_texts() -> list[str]:
    """Every SQL statement the fake DSQL has executed (T-7 assertions)."""
    return [sql for sql, _params in dsql().executed]


# ===========================================================================
# (a) T-5/T-6 — mass assignment on the closed decomposition / cancel / report
#     / PATCH payloads
# ===========================================================================


@pytest.mark.parametrize("key", ["state", "id", "href"])
def test_a_decomposition_mass_assignment_server_managed_key_400_naming(key: str) -> None:
    """T-6: a server-managed key on the decomposition command is rejected 400
    naming the key (the command is closed against {productOrderId})."""
    _register_order()
    before = _service_order_count()
    result = _decompose(key="key-mass-decomp", **{key: "injected"})
    _assert_tmf_error(result, 400)
    assert key in result.body["message"], "the message names the offending key"
    assert _service_order_count() == before, "nothing is stored"


def test_a_decomposition_unknown_key_400_naming() -> None:
    """T-6: any key outside the decomposition allowlist is rejected naming the
    key."""
    _register_order()
    before = _service_order_count()
    result = _decompose(key="key-mass-decomp-2", totallyUnknownField="x")
    _assert_tmf_error(result, 400)
    assert "totallyUnknownField" in result.body["message"]
    assert _service_order_count() == before, "nothing is stored"


def test_a_cancel_mass_assignment_state_400_naming() -> None:
    """T-6: ``state`` on a cancellation is rejected 400 naming the key."""
    _register_order()
    created = _decompose(key="key-mass-cancel-seed")
    assert created.status == 201
    order_id = created.body["id"]
    refused = call(
        "POST",
        CANCEL_COLLECTION,
        headers={"Idempotency-Key": "key-mass-cancel-1"},
        json_body={
            "@type": "CancelServiceOrder",
            "serviceOrder": {"@type": "ServiceOrderRef", "id": order_id},
            "state": "cancelled",
        },
    )
    _assert_tmf_error(refused, 400)
    assert "state" in refused.body["message"], "the message names the offending key"
    read = call("GET", f"{COLLECTION}/{order_id}")
    assert read.body["state"] == "acknowledged", "the service order is unchanged"


@pytest.mark.parametrize("key", ["id", "href", "creationDate", "effectiveCancellationDate"])
def test_a_cancel_unknown_key_400_naming(key: str) -> None:
    """T-6: any key outside the cancel allowlist is rejected naming the key."""
    _register_order()
    created = _decompose(key=f"key-mass-cancel-seed-{key}")
    order_id = created.body["id"]
    refused = call(
        "POST",
        CANCEL_COLLECTION,
        headers={"Idempotency-Key": f"key-mass-cancel-{key}"},
        json_body={
            "@type": "CancelServiceOrder",
            "serviceOrder": {"@type": "ServiceOrderRef", "id": order_id},
            key: "injected",
        },
    )
    _assert_tmf_error(refused, 400)
    assert key in refused.body["message"], "the message names the offending key"


def test_a_report_mass_assignment_state_400_naming() -> None:
    """T-6: ``state`` on a status report is rejected 400 naming the key (the
    report payload is closed against {signal, items})."""
    _register_order()
    created = _decompose(key="key-mass-report-seed")
    order_id = created.body["id"]
    refused = call(
        "POST",
        f"{COLLECTION}/{order_id}/fulfillmentStatusReport",
        headers={"Idempotency-Key": "key-mass-report-1"},
        json_body={"signal": "firstActivity", "state": "completed"},
    )
    _assert_tmf_error(refused, 400)
    assert "state" in refused.body["message"], "the message names the offending key"
    read = call("GET", f"{COLLECTION}/{order_id}")
    assert read.body["state"] == "acknowledged", "the service order is unchanged"


def test_a_report_ponr_fact_unknown_key_400_naming() -> None:
    """T-6: a key outside the PONR-fact allowlist is rejected naming the key
    (items[] is closed against {itemId, pastPONR, reportedBy, details})."""
    _register_order()
    created = _decompose(key="key-mass-ponr-seed")
    order_id = created.body["id"]
    item_id = created.body["serviceOrderItem"][0]["id"]
    refused = call(
        "POST",
        f"{COLLECTION}/{order_id}/fulfillmentStatusReport",
        headers={"Idempotency-Key": "key-mass-ponr-1"},
        json_body={
            "signal": "firstActivity",
            "items": [{"itemId": item_id, "pastPONR": True, "state": "cancelled"}],
        },
    )
    _assert_tmf_error(refused, 400)
    # DEF-SO-02 (fixed in ddc5fa0): the diagnostic names the full loc path of
    # the nested offender, not just the containing field.
    assert "state" in refused.body["message"], "the message names the nested key"
    assert "items.0.state" in refused.body["message"], (
        f"the message names the full nested path, got: {refused.body['message']}"
    )


def test_a_patch_mass_assignment_state_400_naming() -> None:
    """T-5: ``state`` on a merge-patch is rejected 400 naming the key — state
    changes travel on the dedicated operations, never on PATCH."""
    _register_order()
    created = _decompose(key="key-mass-patch-seed")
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
    assert read["state"] == "acknowledged", "the service order is unchanged"


@pytest.mark.parametrize(
    "key", ["relatedEntity", "serviceOrderItem", "id", "href", "orderDate"]
)
def test_a_patch_unknown_key_400_naming(key: str) -> None:
    """T-5: any key outside the patchable allowlist is rejected naming the
    key, in every state."""
    _register_order()
    created = _decompose(key=f"key-mass-patch-seed-{key}")
    order_id = created.body["id"]
    refused = call(
        "PATCH",
        f"{COLLECTION}/{order_id}",
        json_body={key: "injected"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 400)
    assert key in refused.body["message"], "the message names the offending key"


def test_a_rejected_mass_assignment_changes_nothing() -> None:
    """T-5/T-6: a rejected mass-assignment attempt stores nothing at all — no
    service order, no run row, no event."""
    _register_order()
    before = _service_order_count()
    outbox_before = len(dsql().tables.get("service_ordering_outbox", []))
    _decompose(key="key-mass-nothing", state="completed", id="hack")
    assert _service_order_count() == before, "no service order is created"
    assert dsql().tables.get("decomposition_run", []) == [], "no run row is stored"
    assert (
        len(dsql().tables.get("service_ordering_outbox", [])) == outbox_before
    ), "no event is published"


# ===========================================================================
# (b) T-7 — injection attempts through state/productOrderId filters, fields=,
#     paging and {id}
# ===========================================================================


def test_b_state_filter_injection_rejected() -> None:
    """T-7: a hostile ``state`` filter is rejected; it never reaches SQL."""
    hostile = "inProgress'; DROP TABLE service_order; --"
    result = call("GET", f"{COLLECTION}?state={hostile}")
    _assert_tmf_error(result, 400)
    # The hostile fragment appears in no SQL statement text.
    assert not any("DROP TABLE" in sql for sql in _sql_texts())


def test_b_product_order_filter_injection_rejected() -> None:
    """T-7/TM-SO-02: a hostile ``productOrderId`` filter is rejected 400
    naming the field; it never reaches SQL and no outbound call is made."""
    hostile = "a1b2c3d4-0000-4000-8000-000000000001' OR '1'='1"
    result = call("GET", f"{COLLECTION}?productOrderId={hostile}")
    _assert_tmf_error(result, 400)
    assert "productOrderId" in result.body["message"]
    assert not any("DROP TABLE" in sql or "OR '1'='1" in sql for sql in _sql_texts())
    assert product_orders().calls == [], "no outbound call is made"


def test_b_fields_injection_rejected() -> None:
    """T-7: a hostile ``fields=`` attribute is rejected; never in SQL text."""
    hostile = "id; DROP TABLE service_order"
    result = call("GET", f"{COLLECTION}?fields={hostile}")
    _assert_tmf_error(result, 400)
    assert not any("DROP TABLE" in sql for sql in _sql_texts())


def test_b_paging_injection_rejected() -> None:
    """T-7: a hostile paging value is rejected; never in SQL text."""
    result = call("GET", f"{COLLECTION}?offset=0; DROP TABLE service_order")
    _assert_tmf_error(result, 400)
    assert not any("DROP TABLE" in sql for sql in _sql_texts())


def test_b_path_id_injection_rejected_404() -> None:
    """T-7: a hostile ``{id}`` is a 404 (no such resource); never in SQL
    text."""
    hostile = "abc'; DROP TABLE service_order; --"
    result = call("GET", f"{COLLECTION}/{hostile}")
    _assert_tmf_error(result, 404)
    assert not any("DROP TABLE" in sql for sql in _sql_texts())


def test_b_hostile_values_are_bound_parameters_never_interpolated() -> None:
    """T-7: a *valid* filter value is a bound parameter, never in SQL text."""
    _register_order()
    _decompose(key="key-bound-param")
    dsql().executed.clear()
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
# (c) T-9/T-10 — the M2M secret never leaks on the token-exchange failure
#     path or in any failure response
# ===========================================================================


def test_c_sentinel_secret_never_leaks_on_token_exchange_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """T-9/T-10: the client secret is in no log, exception or response."""
    from service_ordering import deps, m2m

    class SentinelSecrets:
        def get_secret_value(self, *, SecretId: str) -> dict[str, Any]:
            return {"SecretString": SENTINEL_SECRET}

    deps.set_secrets(SentinelSecrets())
    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", "client-service-ordering-m2m")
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

    _register_order()
    set_catalog(
        raises=TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="DependencyUnavailable"
        )
    )
    result = _decompose(key="key-secret-leak")
    _assert_tmf_error(result, 503)
    body_str = str(result.body)
    assert SENTINEL_SECRET not in body_str
    assert "secret" not in body_str.lower()


def test_c_outbox_rows_carry_no_secrets() -> None:
    """T-9: every outbox row written by the flows carries no secret material
    (``assert_no_secrets`` runs before every row — py-common, fail-closed)."""
    from galaxy_common.secrets import assert_no_secrets

    _register_order()
    created = _decompose(key="key-outbox-secrets")
    assert created.status == 201
    order_id = created.body["id"]
    call(
        "POST",
        f"{COLLECTION}/{order_id}/fulfillmentStatusReport",
        headers={"Idempotency-Key": "key-outbox-secrets-report"},
        json_body={"signal": "firstActivity"},
    )
    rows = dsql().tables.get("service_ordering_outbox", [])
    assert rows, "the flows wrote outbox rows"
    for row in rows:
        # assert_no_secrets is the delivered guard; re-running it here proves
        # the committed rows pass it.
        assert_no_secrets(row.get("payload"))


# ===========================================================================
# (d) T-2/T-3 — service-ordering authorization (fake-Cedar; the real-Cedar
#     legs are cloud-marked in tests/integration/test_service_ordering_dev.py)
# ===========================================================================


def test_d_machine_caller_accepted_on_command() -> None:
    """T-2: the service-ordering M2M client is accepted on a command."""
    _register_order()
    set_caller(M2M_CALLER)
    created = _decompose(key="key-machine-sec")
    assert created.status == 201
    assert created.body["state"] == "acknowledged"


def test_d_user_without_action_denied_403() -> None:
    """T-2: an authenticated caller without the action is denied 403."""
    _register_order()
    before = _service_order_count()
    set_caller(PM_CALLER)
    set_policy(decision="EXPLICIT_DENY")
    result = _decompose(key="key-denied-sec")
    _assert_tmf_error(result, 403)
    clear_policy()
    set_caller(ORDER_OPERATIONS_CALLER)
    assert _service_order_count() == before, "no service order is created"
    assert published_envelopes() == [], "no event is published"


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


def test_d_reads_require_a_policy_allow_not_just_a_token() -> None:
    """T-2 / spec: reads are policy-decided — a denied policy blocks every read
    (collection, item, cancellation, decomposition) with 403 and a policy allow
    returns 200 (rewritten auth-only pin, tasks 8.2/8.3).

    Scenarios: A policy-denied caller cannot read service orders; A policy-
    allowed project manager reads only assigned customers' service orders /
    sub-resource reads (the allow leg runs unrestricted; the scoped PM cases
    live in the dedicated scope suite).
    """
    _register_order()
    created = _decompose(key="key-read-sec")
    assert created.status == 201
    order_id = created.body["id"]
    cancel = call(
        "POST",
        CANCEL_COLLECTION,
        headers={"Idempotency-Key": "key-read-sec-cancel"},
        json_body={
            "@type": "CancelServiceOrder",
            "serviceOrder": {"@type": "ServiceOrderRef", "id": order_id},
            "cancellationReason": "Customer withdrew the request",
        },
    )
    assert cancel.status == 201, cancel.body
    cancellation_id = cancel.body["id"]

    # Deny: every read is refused 403 TMF Error with no data or counts.
    set_policy(decision="EXPLICIT_DENY")
    for path in (
        COLLECTION,
        f"{COLLECTION}/{order_id}",
        f"{CANCEL_COLLECTION}/{cancellation_id}",
        f"{DECOMPOSITION}/{PO_ID}",
    ):
        refused = call("GET", path)
        _assert_read_refused(refused)

    # Allow: the healthy default returns 200 on the same reads.
    clear_policy()
    set_caller(ORDER_OPERATIONS_CALLER)
    collection = call("GET", COLLECTION)
    assert collection.status == 200
    assert collection.headers.get("x-total-count") == "1"
    assert call("GET", f"{COLLECTION}/{order_id}").status == 200
    assert call("GET", f"{CANCEL_COLLECTION}/{cancellation_id}").status == 200
    assert call("GET", f"{DECOMPOSITION}/{PO_ID}").status == 200


def test_d_policy_unavailable_fails_closed_503() -> None:
    """T-3/T-11: an unavailable policy service fails closed — access is never
    granted without an explicit allow."""
    _register_order()
    before = _service_order_count()
    set_policy(raises=RuntimeError("VP timeout"))
    result = _decompose(key="key-vp-outage-sec")
    _assert_tmf_error(result, 503)
    assert result.body["reason"] == "PolicyServiceUnavailable"
    clear_policy()
    assert _service_order_count() == before, "fail closed — nothing is created"


# ===========================================================================
# (e) T-7 — fields= is a post-query projection, never in the SQL text
# ===========================================================================


def test_e_fields_projection_does_not_change_sql_text() -> None:
    """T-7: the SQL text is identical with and without ``fields=``."""
    _register_order()
    _decompose(key="key-fields-sec")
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
    # survive; the non-selected serviceOrderItem is dropped.
    for item in selected.body:
        assert {"id", "href", "@type", "state"} <= set(item)
        assert "serviceOrderItem" not in item


# ===========================================================================
# (f) TM-SO-02 / T-8 — traversal-shaped productOrderId at every boundary
# ===========================================================================

#: Traversal-shaped and non-UUID values (design §12 hardening table): each
#: must be rejected 400 naming the field with no outbound call and nothing
#: stored — a path-significant id can never reach another product-ordering
#: route.
TRAVERSAL_VALUES = [
    "../../admin",
    "a/b",
    "..%2F..%2Fadmin",
    "..",
    "",
    "a" * 65,  # over-length
    "a1b2c3d4-0000-4000-8000-000000000001/extra",
]


@pytest.mark.parametrize("value", TRAVERSAL_VALUES)
def test_f_sync_command_body_traversal_rejected(value: str) -> None:
    """TM-SO-02: the sync command body boundary."""
    result = _decompose(value, key="key-traversal-body")
    _assert_tmf_error(result, 400)
    assert "productOrderId" in result.body["message"]
    assert product_orders().calls == [], "no outbound call is made"
    assert _service_order_count() == 0, "nothing is stored"


@pytest.mark.parametrize("value", TRAVERSAL_VALUES)
def test_f_decomposition_run_path_traversal_rejected(value: str) -> None:
    """TM-SO-02: the ``GET /decomposition/{productOrderId}`` path boundary."""
    from urllib.parse import quote

    # The harness passes PATH_INFO verbatim; percent-encoded and raw forms
    # both reach the handler the same way the deployed API Gateway delivers
    # them (the gateway does not decode path segments for this route).
    result = call("GET", f"{DECOMPOSITION}/{quote(value, safe='')}")
    if value == "":
        # An empty segment does not match the route at all — the router
        # answers its TMF 404 (no protected data addressed).
        _assert_tmf_error(result, 404)
    else:
        _assert_tmf_error(result, 400)
        assert "productOrderId" in result.body["message"]
    assert product_orders().calls == [], "no outbound call is made"


@pytest.mark.parametrize("value", TRAVERSAL_VALUES)
def test_f_collection_filter_traversal_rejected(value: str) -> None:
    """TM-SO-02: the ``productOrderId`` collection-filter boundary."""
    from urllib.parse import quote

    result = call("GET", f"{COLLECTION}?productOrderId={quote(value, safe='')}")
    # The query parser keeps blank values, so even the empty form reaches the
    # boundary and is rejected 400 naming the field.
    _assert_tmf_error(result, 400)
    assert "productOrderId" in result.body["message"]
    assert product_orders().calls == [], "no outbound call is made"


@pytest.mark.parametrize("value", ["../../admin", "a/b", "..%2F..%2Fadmin"])
def test_f_async_orderid_extension_traversal_rejected(value: str) -> None:
    """TM-SO-02: the async ``orderid`` extension boundary — the same
    decomposition module validates it; a non-UUID id is a permanent 400-class
    error (the consumer acks; nothing is stored, no outbound call)."""
    from galaxy_common.tmf import TmfApiError
    from service_ordering import decomposition

    with pytest.raises(TmfApiError) as exc_info:
        decomposition.decompose_async(value, correlation_id="c-traversal")
    assert exc_info.value.kind.value == 400
    assert product_orders().calls == [], "no outbound call is made"
    assert not dsql().tables.get("service_order"), "nothing is stored"
    assert not dsql().tables.get("decomposition_run"), "no run row is stored"


def test_f_valid_uuid_is_the_only_accepted_form() -> None:
    """TM-SO-02: a valid UUID passes the boundary and reaches the (fake)
    product-ordering read — the guard rejects the format, not the value."""
    _register_order()
    result = _decompose(PO_ID, key="key-valid-uuid")
    assert result.status == 201
    assert product_orders().calls == [PO_ID]
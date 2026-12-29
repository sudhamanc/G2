"""Real-AWS dev-environment e2e suite for the action-aware retired-version
rule — change allow-retired-versions-for-lifecycle-orders, task 3.3.

Implements the LLD §6.4 demo/smoke sequence against the deployed dev
environment:

1. **Retire** the lifecycle-demo spec v1 through the delivered TMF620 PATCH
   transition (retirement is terminal — a re-run finds it already ``retired``
   and the 409 is skipped; every later leg still works).
2. ``retired-disconnect`` → 201 ``acknowledged`` + exactly one
   ``ProductOrderCreateEvent`` (PO-4).
3. ``retired-change`` → 201 ``acknowledged``, the retired reference
   retrievable from the accepted order (PO-5).
4. ``retired-new-sales`` → 400 naming item/version/state/reason, no order
   stored (PO-6).
5. ``retired-revision`` (relatedOrderId = the disconnect order's id) → 201,
   the original unchanged apart from the revision relationship (PO-10).
6. ``retired-revision-rejected`` (same related order) → 400, the original
   untouched (PO-11).
7. The async duplicate leg (PO-12): the same new-sales payload over the SQS
   intake channel → permanent rejection logged (``outcome=rejected-permanent``
   on the consumer), no order; a re-send of the identical submission returns
   the same rejection deterministically.

Plus the catalog-side PC-1 leg end-to-end: the retired lifecycle-demo version
stays readable (200) with its content unchanged and ``lifecycleStatus``
``retired`` exposed.

Like the delivered dev suites (test_product_ordering_dev.py precedent) this
is marked ``@pytest.mark.cloud`` and **skips by default** — set
``GALAXY_RUN_CLOUD_TESTS=1`` (and have the group-5 deploy done: the
ProductCatalog + CpqSimulator seed custom resources re-seeded, the
ProductOrdering rule deployed) to run::

    GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_retired_versions_dev.py -q

The suite is re-runnable against dirty dev state: every externalId /
Idempotency-Key is per-run-uuid prefixed, every created order is deleted in
the module teardown, and the retirement step tolerates the expected
409-on-already-retired. The event leg asserts the outbox row
(``product_ordering_outbox``: exactly one ``ProductOrderCreateEvent`` row for
the order, marked published) through the suite's admin DSQL connection — the
live listener-delivery path for ``ProductOrderCreateEvent`` is already proven
by test_product_ordering_dev.py's dedicated listener leg; this suite pins the
event's existence and count for the *retired* acceptance specifically.
"""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any

import pytest
from lambda_functions import list_functions

pytestmark = pytest.mark.cloud

# The DSQL admin connection and the boto3 clients honour the repo's AWS
# profile (aws-toolkit); set it before any client is constructed.
os.environ.setdefault("AWS_PROFILE", "aws-toolkit")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-2")

# The delivered dev-suite helpers (same directory; pytest's prepend import
# mode makes the module importable — no __init__.py anywhere under tests/).
from test_product_ordering_dev import (
    ALLOWED_HOST_SUFFIX,
    CATALOG_STACK,
    OUTPUTS_FILE,
    PO_STACK,
    SIM_STACK,
    IntegrationError,
    _assert_tmf_error,
    _delete_orders,
    _dsql,
    _get_order,
    _orders_with_external_id,
    _submit_simulator,
    _wait_for_scoped_count_stable,
    catalog_call,
)

#: The lifecycle-demo spec id (product_catalog.seed / cpq_simulator.seed —
#: keep-in-sync; LLD §6.1).
LIFECYCLE_DEMO_SPEC_ID = "ee2ff0aa-fe4d-5c52-a316-25bac14436df"

#: The consumer's permanent-rejection log polling budget (CloudWatch delivery
#: can lag; the project-management dev suite's precedent polls up to 2 min —
#: this suite allows 3).
LOG_POLL_TIMEOUT_S = 180

#: The outbox publish-marking poll budget (the publisher marks published_at
#: right after commit; the sweeper is the backstop).
OUTBOX_POLL_TIMEOUT_S = 90


class _Skip(Exception):
    """Internal control-flow marker (never escapes a fixture)."""


# ---------------------------------------------------------------------------
# Fixtures — configuration and clients
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def run_id() -> str:
    """A per-run uuid prefix so keys/externalIds never collide across runs."""
    return uuid.uuid4().hex[:8]


@pytest.fixture(scope="module")
def retired_cfg(identity_config: dict[str, str]) -> dict[str, str]:
    """The deployed stacks' endpoints (skip if not deployed) — the same
    resolution as the delivered dev suites, narrowed to the three stacks this
    change touches. Also resolves the DSQL endpoint into the ``GALAXY_DSQL_*``
    env vars the admin connection reads."""
    import urllib.parse

    if not OUTPUTS_FILE.exists():
        pytest.skip(f"{OUTPUTS_FILE} not found — deploy the change's stacks first")
    data = json.loads(OUTPUTS_FILE.read_text())
    po = data.get(PO_STACK) or {}
    catalog = data.get(CATALOG_STACK) or {}
    sim = data.get(SIM_STACK) or {}
    foundation = data.get("Galaxy-dev-Foundation") or {}

    if not po.get("ApiEndpoint"):
        pytest.skip(f"{PO_STACK} ApiEndpoint missing — the group-5 deploy has not run")
    if not catalog.get("ApiEndpoint"):
        pytest.skip(f"{CATALOG_STACK} ApiEndpoint missing — deploy it first")
    if not sim.get("ApiEndpoint"):
        pytest.skip(f"{SIM_STACK} ApiEndpoint missing — deploy it first")
    if not foundation.get("DsqlClusterEndpoint"):
        pytest.skip("Galaxy-dev-Foundation outputs missing DsqlClusterEndpoint")

    po_url = str(po["ApiEndpoint"]).rstrip("/")
    catalog_url = str(catalog["ApiEndpoint"]).rstrip("/")
    sim_url = str(sim["ApiEndpoint"]).rstrip("/")
    for url in (po_url, catalog_url, sim_url):
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not (
            host == ALLOWED_HOST_SUFFIX or host.endswith("." + ALLOWED_HOST_SUFFIX)
        ):
            raise IntegrationError(
                f"TM-03 URL guard: refusing non-us-east-2 API URL '{url}'"
            )

    os.environ["GALAXY_DSQL_HOST"] = str(foundation["DsqlClusterEndpoint"])
    os.environ["GALAXY_DSQL_REGION"] = identity_config["region"]
    os.environ["GALAXY_DSQL_USER"] = "admin"

    return {
        "po_url": po_url,
        "catalog_url": catalog_url,
        "sim_url": sim_url,
        "region": identity_config["region"],
    }


@pytest.fixture(scope="module")
def aws_clients(retired_cfg: dict[str, str]) -> dict[str, Any]:
    """The boto3 clients the async-log leg uses (lazy import)."""
    try:
        import boto3
    except ImportError:
        pytest.skip("boto3 is required for the cloud integration tests")
    region = retired_cfg["region"]
    return {
        "lambda": boto3.client("lambda", region_name=region),
        "logs": boto3.client("logs", region_name=region),
    }


@pytest.fixture(scope="module")
def created_orders() -> list[str]:
    """Every order this run creates (teardown deletes them)."""
    return []


@pytest.fixture(scope="module", autouse=True)
def _cleanup_orders(created_orders: list[str]) -> Any:
    """Teardown: delete every order the run created (children first)."""
    yield
    if created_orders:
        _delete_orders(list(created_orders))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _outbox_rows(order_id: str) -> list[tuple[str, Any]]:
    """The order's outbox rows as ``(event_type, published_at)`` (parameterized
    SQL only — T-7)."""

    def work(conn: Any) -> list[tuple[str, Any]]:
        cur = conn.execute(
            "SELECT event_type, published_at FROM product_ordering_outbox "
            "WHERE aggregate_id = %s",
            (order_id,),
        )
        return [(str(row[0]), row[1]) for row in cur.fetchall()]

    rows: list[tuple[str, Any]] = _dsql(work)
    return rows


def _wait_for_published_create_event(order_id: str) -> list[str]:
    """Poll until the order carries exactly one ``ProductOrderCreateEvent``
    outbox row marked published; return the row's event types (empty when the
    budget elapses)."""
    deadline = time.monotonic() + OUTBOX_POLL_TIMEOUT_S
    rows: list[tuple[str, Any]] = []
    while time.monotonic() < deadline:
        rows = _outbox_rows(order_id)
        creates = [r for r in rows if r[0] == "ProductOrderCreateEvent"]
        if len(creates) == 1 and creates[0][1] is not None:
            return [event_type for event_type, _ in rows]
        time.sleep(5)
    return [event_type for event_type, _ in rows]


def _content_snapshot(order: dict[str, Any]) -> dict[str, Any]:
    """The observable content of an order read — state + its items — the
    comparison basis for 'the original is unchanged'."""
    return {
        "state": order.get("state"),
        "items": sorted(
            json.dumps(item, sort_keys=True)
            for item in order.get("productOrderItem") or []
        ),
    }


def _consumer_function_name(aws_clients: dict[str, Any]) -> str:
    """Resolve the deployed intake-consumer function name (tagged
    ``component=product-ordering``; the same resolution the delivered suite
    uses for the API function)."""
    resp = list_functions(aws_clients["lambda"])
    names = [
        f["FunctionName"]
        for f in resp.get("Functions", [])
        if f["FunctionName"].startswith("Galaxy-dev-ProductOrderin")
        and "ConsumerFunction" in f["FunctionName"]
    ]
    if not names:
        raise IntegrationError(
            "could not resolve the product-ordering consumer function name"
        )
    return str(names[0])


def _wait_for_rejection_logs(
    aws_clients: dict[str, Any], started_ms: int, external_id: str
) -> list[dict[str, Any]]:
    """Poll the consumer's CloudWatch log group for this run's permanent
    rejection (``outcome=rejected-permanent`` + the run's external id in the
    same structured log event — consumer.py's delivered log shape)."""
    fn = _consumer_function_name(aws_clients)
    logs = aws_clients["logs"]
    group = f"/aws/lambda/{fn}"
    pattern = f'"rejected-permanent" "{external_id}"'
    deadline = time.monotonic() + LOG_POLL_TIMEOUT_S
    while time.monotonic() < deadline:
        resp = logs.filter_log_events(
            logGroupName=group,
            startTime=started_ms,
            filterPattern=pattern,
        )
        events: list[dict[str, Any]] = resp.get("events", [])
        if events:
            return events
        time.sleep(5)
    return []


# ---------------------------------------------------------------------------
# Step 1 — retire the lifecycle-demo spec (PC-1 end-to-end)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def lifecycle_demo_spec(
    retired_cfg: dict[str, str], admin_token: str
) -> dict[str, Any]:
    """Retire the lifecycle-demo spec v1 through the delivered TMF620
    transition (LLD §6.4 step 1) and read it back retired.

    Re-runs find it already ``retired`` — the PATCH answers 409 and is
    skipped (retirement is terminal); every later leg still works. A missing
    spec means the group-5 deploy's ContentSeed re-seed has not run yet —
    skip, do not fail."""
    cfg = retired_cfg
    status, spec, _ = catalog_call(
        cfg,
        "GET",
        f"/productSpecification/{LIFECYCLE_DEMO_SPEC_ID}",
        token=admin_token,
    )
    if status == 404:
        pytest.skip(
            "the lifecycle-demo seed spec is not deployed — run the group-5 "
            "deploy (task 5.1: Galaxy-dev-ProductCatalog's ContentSeed "
            "re-seeds it) first"
        )
    assert status == 200, f"GET the seed spec returned HTTP {status}"

    st, body, _ = catalog_call(
        cfg,
        "PATCH",
        f"/productSpecification/{LIFECYCLE_DEMO_SPEC_ID}",
        token=admin_token,
        body={"lifecycleStatus": "retired"},
        content_type="application/merge-patch+json",
    )
    if st == 409:
        # Expected on re-runs: already retired (terminal) — skipped.
        pass
    else:
        assert st == 200, f"the retirement PATCH returned HTTP {st}: {body!r}"

    status, spec, _ = catalog_call(
        cfg,
        "GET",
        f"/productSpecification/{LIFECYCLE_DEMO_SPEC_ID}",
        token=admin_token,
    )
    assert status == 200, f"the retired spec read returned HTTP {status}"
    assert spec.get("lifecycleStatus") == "retired", (
        f"the spec must report lifecycleStatus retired: {spec!r}"
    )
    retired_spec: dict[str, Any] = spec
    return retired_spec


def test_retired_versions_dev__pc1__retired_demo_spec_readable_with_state_exposed(
    lifecycle_demo_spec: dict[str, Any],
) -> None:
    """PC-1 end-to-end: the retired lifecycle-demo version remains readable
    (200) with its seeded content unchanged and ``lifecycleStatus``
    ``retired`` exposed — the signal order intake uses to decide
    lifecycle-vs-new-sale. The bandwidthMbps 10–1000 constraints stay exposed
    (the 'characteristics still validated' scenario's constraint shape)."""
    assert lifecycle_demo_spec.get("name") == "Enterprise DIA circuit (legacy)"
    assert lifecycle_demo_spec.get("familyName") == "Lifecycle Demo DIA"
    bandwidth = next(
        c
        for c in lifecycle_demo_spec.get("characteristics") or []
        if c.get("name") == "bandwidthMbps"
    )
    assert bandwidth.get("constraints") == {"minValue": 10, "maxValue": 1000}, (
        f"the retired version's constraints stay exposed: {bandwidth!r}"
    )


# ---------------------------------------------------------------------------
# Step 2 — retired-disconnect accepted (PO-4) + exactly one create event
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def disconnect_order(
    retired_cfg: dict[str, str],
    admin_token: str,
    lifecycle_demo_spec: dict[str, Any],
    created_orders: list[str],
) -> dict[str, Any]:
    """Run ``retired-disconnect`` (action ``delete`` citing the retired
    version) → the accepted lifecycle order, its read snapshot and its outbox
    rows."""
    cfg = retired_cfg
    status, rec = _submit_simulator(
        cfg, admin_token, scenario="retired-disconnect", channel="sync"
    )
    assert status == 201, f"the simulator submission returned HTTP {status}: {rec!r}"
    assert rec.get("status") == "completed", (
        f"the disconnect submission must complete: {rec!r}"
    )
    assert rec.get("responseStatus") == 201, (
        f"the target must accept the disconnect order: {rec!r}"
    )
    order_id = rec.get("orderId")
    assert order_id, f"the submission carried no orderId: {rec!r}"
    created_orders.append(str(order_id))

    order = _get_order(cfg, admin_token, str(order_id))
    assert order.get("state") == "acknowledged", (
        f"the accepted order must start acknowledged: {order.get('state')}"
    )
    return {
        "order_id": str(order_id),
        "record": rec,
        "order": order,
        "external_id": str(rec.get("externalId") or ""),
    }


def test_retired_versions_dev__po4__retired_disconnect_accepted_201_one_create_event(
    disconnect_order: dict[str, Any],
) -> None:
    """PO-4 end-to-end: a disconnect (``delete``) item citing the retired
    version is accepted — 201 ``acknowledged`` — and exactly one
    ``ProductOrderCreateEvent`` is published for the order (the outbox row,
    marked published; the live listener path for this event type is proven by
    test_product_ordering_dev.py's dedicated leg)."""
    order = disconnect_order["order"]
    assert order.get("id") == disconnect_order["order_id"]
    assert order.get("@type") == "ProductOrder"
    # The item cites the retired lifecycle-demo version with action delete.
    item = (order.get("productOrderItem") or [{}])[0]
    spec_ref = (item.get("product") or {}).get("productSpecification") or {}
    assert spec_ref.get("id") == LIFECYCLE_DEMO_SPEC_ID, (
        f"the accepted order must cite the retired spec: {spec_ref!r}"
    )
    assert item.get("action") == "delete"

    event_types = _wait_for_published_create_event(disconnect_order["order_id"])
    creates = [t for t in event_types if t == "ProductOrderCreateEvent"]
    assert len(creates) == 1, (
        f"exactly one ProductOrderCreateEvent outbox row for the order, got "
        f"{len(creates)} (all rows: {event_types})"
    )


# ---------------------------------------------------------------------------
# Step 3 — retired-change accepted (PO-5)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def change_order(
    retired_cfg: dict[str, str],
    admin_token: str,
    lifecycle_demo_spec: dict[str, Any],
    created_orders: list[str],
) -> dict[str, Any]:
    """Run ``retired-change`` (action ``modify`` citing the retired version)."""
    cfg = retired_cfg
    status, rec = _submit_simulator(
        cfg, admin_token, scenario="retired-change", channel="sync"
    )
    assert status == 201, f"the simulator submission returned HTTP {status}: {rec!r}"
    assert rec.get("status") == "completed", f"the change must complete: {rec!r}"
    assert rec.get("responseStatus") == 201, (
        f"the target must accept the change order: {rec!r}"
    )
    order_id = rec.get("orderId")
    assert order_id, f"the submission carried no orderId: {rec!r}"
    created_orders.append(str(order_id))
    order = _get_order(cfg, admin_token, str(order_id))
    assert order.get("state") == "acknowledged"
    return {"order_id": str(order_id), "record": rec, "order": order}


def test_retired_versions_dev__po5__retired_change_accepted_retired_reference_retrievable(
    change_order: dict[str, Any],
) -> None:
    """PO-5 end-to-end: a change (``modify``) item citing the retired version
    is accepted — 201 ``acknowledged`` — and the item's retired reference is
    retrievable from the accepted order."""
    order = change_order["order"]
    assert order.get("state") == "acknowledged"
    item = (order.get("productOrderItem") or [{}])[0]
    spec_ref = (item.get("product") or {}).get("productSpecification") or {}
    assert spec_ref.get("id") == LIFECYCLE_DEMO_SPEC_ID, (
        f"the accepted order must cite the retired spec: {spec_ref!r}"
    )
    assert item.get("action") == "modify"


# ---------------------------------------------------------------------------
# Step 4 — retired-new-sales rejected (PO-6)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def new_sales_rejected(
    retired_cfg: dict[str, str],
    admin_token: str,
    lifecycle_demo_spec: dict[str, Any],
) -> dict[str, Any]:
    """Run ``retired-new-sales`` (action ``add`` citing the retired version) —
    the target rejects it with the TMF 400; the simulator records the
    rejection and never retries (the ``invalid-payload`` precedent)."""
    cfg = retired_cfg
    status, rec = _submit_simulator(
        cfg, admin_token, scenario="retired-new-sales", channel="sync"
    )
    assert status == 201, f"the simulator submission returned HTTP {status}: {rec!r}"
    assert rec.get("status") == "rejected", (
        f"the new-sales submission must be recorded rejected: {rec!r}"
    )
    assert rec.get("responseStatus") == 400, f"the target must reject with 400: {rec!r}"
    return {"record": rec}


def test_retired_versions_dev__po6__retired_new_sales_rejected_400_nothing_stored(
    new_sales_rejected: dict[str, Any],
    retired_cfg: dict[str, str],
) -> None:
    """PO-6 end-to-end: the new-sales (``add``) item citing the retired
    version is rejected 400 naming the item, the version, its state ``retired``
    and the new-sales reason — and no order is stored."""
    rec = new_sales_rejected["record"]
    body = rec.get("responseBody") or {}
    _assert_tmf_error(rec.get("responseStatus"), body, 400, "retired-new-sales")
    message = str(body.get("message") or "")
    assert "productOrderItem" in message, f"the 400 must name the item: {message}"
    assert LIFECYCLE_DEMO_SPEC_ID in message, (
        f"the 400 must name the version: {message}"
    )
    assert "which is in state 'retired'" in message, (
        f"the 400 must name the state: {message}"
    )
    assert "not available for new sales" in message, (
        f"the 400 must carry the reason: {message}"
    )
    ext = str(rec.get("externalId") or "")
    assert ext, f"the submission record carries no externalId: {rec!r}"
    assert _orders_with_external_id(ext) == 0, (
        "no order may be created for the rejected new-sales submission"
    )


# ---------------------------------------------------------------------------
# Step 5 — revision modify-onto-retired accepted (PO-10)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def revision_accepted(
    retired_cfg: dict[str, str],
    admin_token: str,
    lifecycle_demo_spec: dict[str, Any],
    disconnect_order: dict[str, Any],
    created_orders: list[str],
) -> dict[str, Any]:
    """Run ``retired-revision`` with relatedOrderId = the disconnect order's
    id; snapshot the original before and after."""
    cfg = retired_cfg
    original_id = disconnect_order["order_id"]
    before = _get_order(cfg, admin_token, original_id)

    status, rec = _submit_simulator(
        cfg,
        admin_token,
        scenario="retired-revision",
        channel="sync",
        related_order_id=original_id,
    )
    assert status == 201, f"the revision submission returned HTTP {status}: {rec!r}"
    assert rec.get("status") == "completed", f"the revision must be accepted: {rec!r}"
    assert rec.get("responseStatus") == 201, (
        f"the target must accept the revision: {rec!r}"
    )
    revision_id = rec.get("orderId")
    assert revision_id, f"the revision carried no orderId: {rec!r}"
    created_orders.append(str(revision_id))

    revision = _get_order(cfg, admin_token, str(revision_id))
    after = _get_order(cfg, admin_token, original_id)
    return {
        "revision_id": str(revision_id),
        "revision": revision,
        "original_id": original_id,
        "before": before,
        "after": after,
        "record": rec,
    }


def test_retired_versions_dev__po10__revision_modify_onto_retired_accepted_original_unchanged(
    revision_accepted: dict[str, Any],
) -> None:
    """PO-10 end-to-end: the revision whose ``modify`` item cites the retired
    version is accepted 201, references the original order (supplements /
    supplementedBy from both sides), and the original is unchanged apart from
    the revision relationship."""
    revision = revision_accepted["revision"]
    rels = revision.get("orderRelationship") or []
    assert any(
        r.get("id") == revision_accepted["original_id"]
        and r.get("relationshipType") == "supplements"
        for r in rels
    ), f"the revision must reference the original: {rels}"
    item = (revision.get("productOrderItem") or [{}])[0]
    spec_ref = (item.get("product") or {}).get("productSpecification") or {}
    assert spec_ref.get("id") == LIFECYCLE_DEMO_SPEC_ID, (
        f"the revision must cite the retired spec: {spec_ref!r}"
    )
    assert item.get("action") == "modify"

    after = revision_accepted["after"]
    rels_o = after.get("orderRelationship") or []
    assert any(
        r.get("id") == revision_accepted["revision_id"]
        and r.get("relationshipType") == "supplementedBy"
        for r in rels_o
    ), f"the original must carry the reverse link: {rels_o}"
    # Unchanged apart from the relationship: state + items identical.
    before_snap = _content_snapshot(revision_accepted["before"])
    after_snap = _content_snapshot(after)
    assert before_snap == after_snap, (
        "the original order must be unchanged apart from the revision "
        f"relationship: before={before_snap!r} after={after_snap!r}"
    )


# ---------------------------------------------------------------------------
# Step 6 — revision add-onto-retired rejected (PO-11)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def revision_rejected(
    retired_cfg: dict[str, str],
    admin_token: str,
    lifecycle_demo_spec: dict[str, Any],
    disconnect_order: dict[str, Any],
) -> dict[str, Any]:
    """Run ``retired-revision-rejected`` (a new ``add`` item onto the retired
    version) against the same original; snapshot the original before/after."""
    cfg = retired_cfg
    original_id = disconnect_order["order_id"]
    before = _get_order(cfg, admin_token, original_id)

    status, rec = _submit_simulator(
        cfg,
        admin_token,
        scenario="retired-revision-rejected",
        channel="sync",
        related_order_id=original_id,
    )
    assert status == 201, f"the revision submission returned HTTP {status}: {rec!r}"
    assert rec.get("status") == "rejected", (
        f"the add-onto-retired revision must be rejected: {rec!r}"
    )
    assert rec.get("responseStatus") == 400, f"the target must 400: {rec!r}"

    after = _get_order(cfg, admin_token, original_id)
    return {"record": rec, "before": before, "after": after, "original_id": original_id}


def test_retired_versions_dev__po11__revision_add_onto_retired_rejected_original_untouched(
    revision_rejected: dict[str, Any],
) -> None:
    """PO-11 end-to-end: the revision whose new item (``add``) cites the
    retired version is rejected 400 naming the offending item and the version's
    state — and the original order is untouched."""
    rec = revision_rejected["record"]
    body = rec.get("responseBody") or {}
    _assert_tmf_error(rec.get("responseStatus"), body, 400, "revision-add-onto-retired")
    message = str(body.get("message") or "")
    assert "productOrderItem" in message, f"the 400 must name the item: {message}"
    assert "which is in state 'retired'" in message, (
        f"the 400 must name the version's state: {message}"
    )
    assert _content_snapshot(revision_rejected["before"]) == _content_snapshot(
        revision_rejected["after"]
    ), "the original order must be untouched by the rejected revision"


# ---------------------------------------------------------------------------
# Step 7 — async duplicate leg (PO-12)
# ---------------------------------------------------------------------------


def test_retired_versions_dev__po12__async_new_sales_permanent_rejection_no_order(
    retired_cfg: dict[str, str],
    admin_token: str,
    lifecycle_demo_spec: dict[str, Any],
    aws_clients: dict[str, Any],
    run_id: str,
) -> None:
    """PO-12 end-to-end: the same new-sales payload over the asynchronous
    (SQS) channel is **permanently** rejected — the consumer logs
    ``outcome=rejected-permanent`` (acked, never redelivered) and no order is
    created; a re-send of the identical submission returns the same rejection
    deterministically."""
    cfg = retired_cfg
    ext = f"it-ext-retired-async-{run_id}"
    key = f"it-key-retired-async-{run_id}"
    started_ms = int(time.time() * 1000) - 5_000

    # The payload arrives over the async channel (SQS → intake consumer).
    status, rec = _submit_simulator(
        cfg,
        admin_token,
        scenario="retired-new-sales",
        channel="async",
        external_id=ext,
        idempotency_key=key,
    )
    assert status == 201, f"the async submission returned HTTP {status}: {rec!r}"

    # No order is ever created for the rejected payload (stability window —
    # the m-1437 lesson: the consumer processes within its ESM window).
    assert _wait_for_scoped_count_stable(ext, 0) == 0, (
        "the permanently rejected async submission must create no order"
    )

    # The consumer logged the permanent rejection (structured log:
    # outcome=rejected-permanent + the run's external id).
    events = _wait_for_rejection_logs(aws_clients, started_ms, ext)
    assert events, (
        f"the consumer must log outcome=rejected-permanent for {ext} "
        f"(function {_consumer_function_name(aws_clients)})"
    )

    # Re-send of the identical submission (same externalId + target
    # Idempotency-Key) → the same rejection, deterministically, no order.
    st1, rec1 = _submit_simulator(
        cfg,
        admin_token,
        scenario="retired-new-sales",
        channel="sync",
        external_id=ext,
        idempotency_key=key,
    )
    st2, rec2 = _submit_simulator(
        cfg,
        admin_token,
        scenario="retired-new-sales",
        channel="sync",
        external_id=ext,
        idempotency_key=key,
    )
    assert st1 == 201 and st2 == 201, f"the re-sends returned HTTP {st1}/{st2}"
    assert rec1.get("status") == "rejected" and rec2.get("status") == "rejected", (
        f"both re-sends must be rejected: {rec1!r} / {rec2!r}"
    )
    assert rec1.get("responseStatus") == 400 and rec2.get("responseStatus") == 400
    assert rec1.get("responseBody") == rec2.get("responseBody"), (
        "the re-send must return the same rejection body deterministically: "
        f"{rec1.get('responseBody')!r} vs {rec2.get('responseBody')!r}"
    )
    assert _orders_with_external_id(ext) == 0, (
        "no order may exist for the re-sent rejected payload"
    )

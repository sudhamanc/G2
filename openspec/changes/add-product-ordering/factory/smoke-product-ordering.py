#!/usr/bin/env python3
"""Task 10.2 smoke for add-product-ordering (Migration Plan step 6).

Legs: 1 unauth 401 · 2 simulator happy 201 + create event · 3 duplicate
Idempotency-Key + simulator duplicate-submission · 4 async duplicate
externalId · 5 draft-version 400 · 6 cancel acknowledged -> cancelled +
events · 7 catalog unavailable 503 then same-key retry one order ·
8 status report -> inProgress + one event, redelivery no-op.

Run: uv run --with boto3 python openspec/changes/add-product-ordering/factory/smoke-product-ordering.py
(from the repo root; reads infra/cdk-outputs.dev.json)
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid

import boto3

REGION = "us-east-2"
PROFILE = "aws-toolkit"
os.environ.setdefault("AWS_PROFILE", PROFILE)

OUTPUTS = json.load(open("infra/cdk-outputs.dev.json"))
PO_BASE = OUTPUTS["Galaxy-dev-ProductOrdering"]["ApiEndpoint"] + "/tmf-api/productOrderingManagement/v5"
CATALOG_BASE = OUTPUTS["Galaxy-dev-ProductCatalog"]["ApiEndpoint"] + "/tmf-api/productCatalogManagement/v5"
SIM_BASE = OUTPUTS["Galaxy-dev-CpqSimulator"]["ApiEndpoint"] + "/_sim/cpq"
HUB_URL = OUTPUTS["Galaxy-dev-EventHub"]["EventHubApiUrl"]
IDENTITY = OUTPUTS["Galaxy-dev-Identity"]
API_FUNCTION = "Galaxy-dev-ProductOrderin-ProductOrderingApiFuncti-KhIZa6f2Jety"
LISTENER_QUEUE = "galaxy-eventhub-ordering-demo"

cog = boto3.client("cognito-idp", region_name=REGION)
sm = boto3.client("secretsmanager", region_name=REGION)
ddb = boto3.client("dynamodb", region_name=REGION)
sqs = boto3.client("sqs", region_name=REGION)
lam = boto3.client("lambda", region_name=REGION)

RESULTS: list[tuple[str, bool, str]] = []


def record(leg: str, ok: bool, detail: str) -> None:
    RESULTS.append((leg, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {leg}: {detail}", flush=True)


def req(method: str, url: str, *, token: str | None = None, body: object | None = None,
        headers: dict[str, str] | None = None, expect: int | None = None):
    hdrs = {"Accept": "application/json", **(headers or {})}
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    r = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=60) as resp:
            status, raw, rh = resp.status, resp.read(), dict(resp.headers)
    except urllib.error.HTTPError as e:
        status, raw, rh = e.code, e.read(), dict(e.headers)
    parsed = None
    try:
        parsed = json.loads(raw)
    except Exception:
        parsed = None
    if expect is not None and status != expect:
        raise AssertionError(f"{method} {url}: expected {expect}, got {status}: {raw[:300]!r}")
    return status, parsed, rh


def admin_token() -> str:
    pw = sm.get_secret_value(SecretId="galaxy/dev/identity/admin-user-password")["SecretString"]
    resp = cog.initiate_auth(
        ClientId=IDENTITY["UserPoolClientId"],
        AuthFlow="USER_PASSWORD_AUTH",
        AuthParameters={"USERNAME": "galaxy-admin", "PASSWORD": pw},
    )
    return resp["AuthenticationResult"]["AccessToken"]


def drain_queue(queue_url: str) -> list[dict]:
    """Receive and delete everything currently on the listener queue."""
    envs: list[dict] = []
    while True:
        resp = sqs.receive_message(
            QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=5,
            MessageAttributeNames=["All"],
        )
        msgs = resp.get("Messages", [])
        if not msgs:
            return envs
        for m in msgs:
            try:
                envs.append(json.loads(m["Body"]))
            except Exception:
                envs.append({"raw": m["Body"]})
            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=m["ReceiptHandle"])


def poll_events(queue_url: str, want: int, timeout_s: int = 90) -> list[dict]:
    """Poll until `want` envelopes are on the queue (draining as we go)."""
    deadline = time.time() + timeout_s
    found: list[dict] = []
    while time.time() < deadline and len(found) < want:
        found.extend(drain_queue(queue_url))
        if len(found) < want:
            time.sleep(3)
    return found


def detail_of(envelope: dict) -> dict:
    """EventBridge envelope -> the CloudEvents envelope in `detail`."""
    d = envelope.get("detail", envelope)
    if isinstance(d, str):
        d = json.loads(d)
    return d


def order_count(token: str) -> int:
    _, _, rh = req("GET", PO_BASE + "/productOrder?limit=1", token=token)
    return int(rh.get("X-Total-Count", rh.get("x-total-count", "-1")))


def create_payload(spec_id: str, external_id: str | None = None) -> dict:
    item = {"id": "1", "action": "add",
            "product": {"@type": "Product",
                        "productSpecification": {"@type": "ProductSpecificationRef",
                                                 "id": spec_id, "version": "1"},
                        "productCharacteristic": [
                            {"name": "bandwidthMbps", "valueType": "integer", "value": 100},
                            {"name": "ottSecurity", "valueType": "boolean", "value": True}]}}
    body: dict = {"productOrderItem": [item]}
    if external_id:
        body["externalId"] = [{"externalIdentifierType": "ProductOrder", "externalId": external_id}]
    return body


def main() -> int:
    run = str(int(time.time()))
    token = admin_token()
    print(f"admin token acquired (run {run})")

    # ---- setup: seed an active catalog version -----------------------------
    st, spec, _ = req("POST", CATALOG_BASE + "/productSpecification", token=token,
                      headers={"Idempotency-Key": f"smoke-seed-{run}"},
                      body={"name": "OTT Security + DIA Bundle",
                            "familyName": f"OTT Security + DIA Bundle (smoke-{run})",
                            "description": "Task-10.2 smoke seed.",
                            "characteristics": [
                                {"name": "bandwidthMbps", "valueType": "integer", "required": True,
                                 "cardinality": {"min": 1, "max": 1},
                                 "constraints": {"minValue": 10, "maxValue": 1000}},
                                {"name": "ottSecurity", "valueType": "boolean", "required": True,
                                 "cardinality": {"min": 1, "max": 1}}]},
                      expect=201)
    spec_id = spec["id"]
    req("PATCH", f"{CATALOG_BASE}/productSpecification/{spec_id}", token=token,
        headers={"Content-Type": "application/merge-patch+json"},
        body={"lifecycleStatus": "test"}, expect=200)
    req("PATCH", f"{CATALOG_BASE}/productSpecification/{spec_id}", token=token,
        headers={"Content-Type": "application/merge-patch+json"},
        body={"lifecycleStatus": "active"}, expect=200)
    print(f"seeded active catalog version {spec_id}")

    # ---- setup: point the simulator template at the seeded version ---------
    ddb.update_item(
        TableName="cpq-simulator-state",
        Key={"pk": {"S": "TEMPLATE#tpl-ott-dia-3site"}, "sk": {"S": "TEMPLATE"}},
        UpdateExpression="SET productOrder.productOrderItem[0].product.productSpecification.id = :vid",
        ExpressionAttributeValues={":vid": {"S": spec_id}},
    )
    print("simulator template re-pointed")

    # ---- setup: register the hub listener ----------------------------------
    st, sub, _ = req("POST", HUB_URL + "/tmf-api/event/v4/hub", token=token,
                     headers={"Idempotency-Key": f"smoke-listener-{run}"},
                     body={"callback": "sqs:ordering-demo", "query": "component=product-ordering"})
    # 409 AlreadyRegistered is fine on a re-run: the listener from the previous
    # smoke run is still active with the same callback/query, so the rule and
    # target we need already exist.
    if st not in (200, 201, 409):
        record("setup-listener", False, f"HTTP {st}: {json.dumps(sub)[:200]}")
        return 1
    queue_url = sqs.get_queue_url(QueueName=LISTENER_QUEUE)["QueueUrl"]
    print(f"listener registered; queue {LISTENER_QUEUE}")

    # ---- setup: point the simulator at the real endpoint -------------------
    st, cfg, _ = req("PUT", SIM_BASE + "/config", token=token,
                     body={"targetUrl": PO_BASE.rsplit("/tmf-api", 1)[0]}, expect=200)
    print("simulator targetUrl set")
    # ---- setup: configure the async channel (SQS -> product-ordering intake) --
    # Leg 4 submits the same externalId over the async channel; the simulator
    # sends it to the intake queue and the shared idempotent handler dedupes.
    st, cfg_async, _ = req("PUT", SIM_BASE + "/config", token=token,
                           body={"channel": {"mode": "async", "kind": "sqs",
                                             "target": OUTPUTS["Galaxy-dev-ProductOrdering"]["IntakeQueueUrl"]}},
                           expect=200)
    print("simulator async channel set (sqs -> intake queue)")
    drain_queue(queue_url)  # clear anything left from earlier runs

    # ---- leg 1: unauthenticated create -> TMF 401 --------------------------
    st, body, _ = req("POST", PO_BASE + "/productOrder",
                      headers={"Idempotency-Key": f"smoke-unauth-{run}"},
                      body={"productOrderItem": []})
    ok = st == 401 and isinstance(body, dict) and body.get("code") and body.get("reason")
    record("1 unauth create", ok, f"HTTP {st}, code={body.get('code') if isinstance(body, dict) else body!r}")

    # ---- leg 2: simulator happy -> 201 acknowledged + create event ---------
    req("PUT", SIM_BASE + "/scenario", token=token, body={"scenario": "happy"}, expect=200)
    st, rec, _ = req("POST", SIM_BASE + "/submissions", token=token,
                     headers={"Idempotency-Key": f"smoke-happy-{run}"},
                     body={"channel": "sync"}, expect=201)
    order_id = rec.get("orderId")
    ok = rec.get("status") == "completed" and rec.get("responseStatus") == 201 and order_id
    record("2a simulator happy", ok, f"status={rec.get('status')} responseStatus={rec.get('responseStatus')} orderId={order_id}")
    if not order_id:
        record("2b order readback", False, "no orderId")
        return summarize()
    st, order, _ = req("GET", f"{PO_BASE}/productOrder/{order_id}", token=token, expect=200)
    record("2b order readback", order.get("state") == "acknowledged",
           f"state={order.get('state')} places={len(order.get('place', []))}")
    baseline = order_count(token)
    envs = poll_events(queue_url, 1)
    create_events = [detail_of(e) for e in envs
                     if detail_of(e).get("type") == "galaxy.product-ordering.ProductOrderCreateEvent"
                     and detail_of(e).get("subject") == order_id]
    ev_ok = len(create_events) == 1
    record("2c create event on listener", ev_ok,
           f"{len(create_events)} ProductOrderCreateEvent for {order_id} (baseline count {baseline})")

    # ---- leg 3a: duplicate Idempotency-Key -> original result --------------
    dup_key = f"smoke-dupkey-{run}"
    ext_a = f"smoke-ext-a-{run}"
    st, o1, _ = req("POST", PO_BASE + "/productOrder", token=token,
                    headers={"Idempotency-Key": dup_key},
                    body=create_payload(spec_id, ext_a), expect=201)
    st2, o2, _ = req("POST", PO_BASE + "/productOrder", token=token,
                     headers={"Idempotency-Key": dup_key},
                     body=create_payload(spec_id, ext_a), expect=201)
    count = order_count(token)
    record("3a duplicate Idempotency-Key",
           o1.get("id") == o2.get("id") and count == baseline + 1,
           f"same id={o1.get('id') == o2.get('id')}, count {baseline}->{count}")

    # ---- leg 3b: simulator duplicate-submission -> original order ----------
    req("PUT", SIM_BASE + "/scenario", token=token, body={"scenario": "duplicate-submission"}, expect=200)
    st, rec2, _ = req("POST", SIM_BASE + "/submissions", token=token,
                      headers={"Idempotency-Key": f"smoke-dupsub-{run}"},
                      body={"channel": "sync"}, expect=201)
    count = order_count(token)
    record("3b simulator duplicate-submission",
           rec2.get("orderId") == order_id and count == baseline + 1,
           f"orderId==happy: {rec2.get('orderId') == order_id}, count={count}")

    # ---- leg 4: async duplicate with the same externalId -------------------
    st, rec3, _ = req("POST", SIM_BASE + "/submissions", token=token,
                      headers={"Idempotency-Key": f"smoke-async-{run}"},
                      body={"channel": "async"})
    time.sleep(20)  # let the consumer process
    count = order_count(token)
    record("4 async duplicate externalId",
           st in (200, 201, 202) and count == baseline + 1,
           f"submit HTTP {st}, count={count} (no second order)")

    # ---- leg 5: draft-version item -> 400 naming the item ------------------
    st, draft, _ = req("POST", CATALOG_BASE + "/productSpecification", token=token,
                       headers={"Idempotency-Key": f"smoke-draft-{run}"},
                       body={"name": "Draft-only spec", "familyName": f"smoke-draft-{run}",
                             "characteristics": []}, expect=201)
    st, err, _ = req("POST", PO_BASE + "/productOrder", token=token,
                     headers={"Idempotency-Key": f"smoke-draftorder-{run}"},
                     body=create_payload(draft["id"]), expect=400)
    msg = json.dumps(err)
    count = order_count(token)
    record("5 draft-version 400",
           "productOrderItem" in msg and count == baseline + 1,
           f"HTTP {st}, names item: {'productOrderItem' in msg}, count={count}")

    # ---- leg 6: cancel an acknowledged order -> cancelled + events ---------
    ext_c = f"smoke-ext-cancel-{run}"
    st, oc, _ = req("POST", PO_BASE + "/productOrder", token=token,
                    headers={"Idempotency-Key": f"smoke-cancelorder-{run}"},
                    body=create_payload(spec_id, ext_c), expect=201)
    cancel_order = oc["id"]
    drain_queue(queue_url)
    st, canc, _ = req("POST", PO_BASE + "/cancelProductOrder", token=token,
                      headers={"Idempotency-Key": f"smoke-cancel-{run}"},
                      body={"@type": "CancelProductOrder",
                            "productOrder": {"@type": "ProductOrderRef", "id": cancel_order},
                            "cancellationReason": "Task-10.2 smoke leg 6"}, expect=201)
    cancel_id = canc.get("id")
    st, oc2, _ = req("GET", f"{PO_BASE}/productOrder/{cancel_order}", token=token, expect=200)
    envs = poll_events(queue_url, 3)
    types = sorted(detail_of(e).get("type", "") for e in envs
                   if detail_of(e).get("subject") == cancel_order)
    expected = sorted([
        "galaxy.product-ordering.CancelProductOrderCreateEvent",
        "galaxy.product-ordering.CancelProductOrderStateChangeEvent",
        "galaxy.product-ordering.ProductOrderStateChangeEvent",
    ])
    record("6 cancel acknowledged order",
           oc2.get("state") == "cancelled" and types == expected,
           f"order state={oc2.get('state')}, events={types}")

    # ---- leg 7: catalog unavailable -> 503, same-key retry -> one order ----
    cfg_api = lam.get_function_configuration(FunctionName=API_FUNCTION)
    orig_catalog_url = cfg_api["Environment"]["Variables"]["GALAXY_CATALOG_API_URL"]
    lam.update_function_configuration(
        FunctionName=API_FUNCTION,
        Environment={"Variables": {**cfg_api["Environment"]["Variables"],
                                   "GALAXY_CATALOG_API_URL": "https://catalog-unavailable.invalid/tmf-api/productCatalogManagement/v5"}},
    )
    lam.get_waiter("function_updated").wait(FunctionName=API_FUNCTION)
    time.sleep(20)
    unavail_key = f"smoke-unavail-{run}"
    # Capture the FIRST create's status in its own variable: the retry below
    # rebinds `st`, and the TMF error body carries code="503" with the domain
    # reason in `reason` (py-common: code defaults to the status string).
    st_first, err7, _ = req("POST", PO_BASE + "/productOrder", token=token,
                            headers={"Idempotency-Key": unavail_key},
                            body=create_payload(spec_id, f"smoke-ext-unavail-{run}"))
    reason7 = err7.get("reason") if isinstance(err7, dict) else None
    # restore
    lam.update_function_configuration(
        FunctionName=API_FUNCTION,
        Environment={"Variables": {**cfg_api["Environment"]["Variables"],
                                   "GALAXY_CATALOG_API_URL": orig_catalog_url}},
    )
    lam.get_waiter("function_updated").wait(FunctionName=API_FUNCTION)
    time.sleep(20)
    count_before = order_count(token)
    st, o7, _ = req("POST", PO_BASE + "/productOrder", token=token,
                    headers={"Idempotency-Key": unavail_key},
                    body=create_payload(spec_id, f"smoke-ext-unavail-{run}"), expect=201)
    count_after = order_count(token)
    record("7 catalog unavailable 503 + retry",
           st_first == 503 and reason7 == "CatalogUnavailable" and count_after == count_before + 1,
           f"first HTTP {st_first} reason={reason7}; retry orderId={o7.get('id')}, "
           f"count {count_before}->{count_after} (exactly one order)")

    # ---- leg 8: status report -> inProgress + one event; redelivery --------
    corr = f"smoke-corr-{run}"
    report_key = f"smoke-report-{run}"
    drain_queue(queue_url)
    st, rep, _ = req("POST", f"{PO_BASE}/productOrder/{o7['id']}/fulfillmentStatusReport", token=token,
                     headers={"Idempotency-Key": report_key, "X-Correlation-Id": corr},
                     body={"signal": "firstActivity"}, expect=200)
    st, o8, _ = req("GET", f"{PO_BASE}/productOrder/{o7['id']}", token=token, expect=200)
    envs = poll_events(queue_url, 1, timeout_s=60)
    state_events = [detail_of(e) for e in envs
                    if detail_of(e).get("type") == "galaxy.product-ordering.ProductOrderStateChangeEvent"
                    and detail_of(e).get("subject") == o7["id"]]
    ev_ok = (o8.get("state") == "inProgress" and len(state_events) == 1
             and state_events[0].get("data", {}).get("event", {}).get("productOrder", {}).get("state") == "inProgress")
    record("8a report -> inProgress + one event", ev_ok,
           f"state={o8.get('state')}, state-change events={len(state_events)}")
    # redelivery: same Idempotency-Key -> original result, no second event
    st, rep2, _ = req("POST", f"{PO_BASE}/productOrder/{o7['id']}/fulfillmentStatusReport", token=token,
                      headers={"Idempotency-Key": report_key, "X-Correlation-Id": corr},
                      body={"signal": "firstActivity"}, expect=200)
    time.sleep(10)
    extra = drain_queue(queue_url)
    extra_state = [e for e in extra
                   if detail_of(e).get("type") == "galaxy.product-ordering.ProductOrderStateChangeEvent"]
    count = order_count(token)
    record("8b redelivered report",
           not extra_state and count == count_after,
           f"redelivery HTTP {st}, extra state events={len(extra_state)}, count={count}")

    return summarize()


def summarize() -> int:
    print("\n=== smoke summary ===")
    failed = [r for r in RESULTS if not r[1]]
    for leg, ok, detail in RESULTS:
        print(f"{'PASS' if ok else 'FAIL'}  {leg}: {detail}")
    print(f"\n{len(RESULTS) - len(failed)}/{len(RESULTS)} legs passed")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as e:
        print(f"[FAIL] assertion: {e}")
        sys.exit(1)
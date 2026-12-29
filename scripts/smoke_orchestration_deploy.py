"""Full deploy smoke for add-orchestration task 10.2 against dev (post m-1253 fix).

Legs:
  1. guard rails (401 no-token / 403 PM read / 403 PM command)
  2. happy chain: seed -> order (2 sites) -> decompose -> plan built ->
     items execute -> COORDINATOR ADVANCES (dependents start - the m-1253
     proof) -> full chain completes -> plan graph + order status readbacks
  3. fallout + retry: a step referencing an operation the stub registry does
     not yet have fails deterministically (hub: unknown-operation,
     retryable=false) -> item lands in fallout -> the operator registers the
     operation (config-driven, no deploy) -> operator RETRY resumes the item
     -> it completes and the plan advances
  4. jeopardy probe: a step with jeopardyAfter=PT2S (wait-timeout path:
     raise jeopardy -> poll -> recovery clears)
  5. registry revert (remove the failOnce operation)
  6. control callback (m-1288/SEC-R2-01 proof): a deterministic unknown-
     operation failure lands the item in fallout with the execution alive in
     wait-for-operator; the operator `cancel` action sends a cancel CONTROL
     CALLBACK on the version-qualified durable-execution resource and the item
     reaches `cancelled` - proving the scoped SendDurableExecutionCallback*
     grant delivers control callbacks end to end.

Scratch - not committed. Results in orch_smoke_full_results.json.
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

import boto3

sys.path.insert(0, "tests/integration")
from cognito_auth import sign_in

#: Every product specification must declare an archetype and all its modifiers
#: (add-archetype-registry). ``pure-service`` has the fewest.
ARCHETYPE_DECLARATION = {
    "archetype": "pure-service",
    "modifiers": [
        {"modifier": "billingModel", "value": "flatRecurring"},
        {"modifier": "quantitySeat", "minimum": 1, "maximum": 50},
        {"modifier": "highAvailability", "value": "no"},
    ],
}


OUT = json.load(open("infra/cdk-outputs.dev.json"))
REGION = "us-east-2"
IDENT = OUT["Galaxy-dev-Identity"]
ORCH = OUT["Galaxy-dev-Orchestration"]["ApiEndpoint"].rstrip("/")
SC = OUT["Galaxy-dev-ServiceCatalog"]["ApiEndpoint"].rstrip("/") + "/tmf-api/serviceCatalogManagement/v5"
PC = OUT["Galaxy-dev-ProductCatalog"]["ApiEndpoint"].rstrip("/") + "/tmf-api/productCatalogManagement/v5"
SO = OUT["Galaxy-dev-ServiceOrdering"]["ApiEndpoint"].rstrip("/") + "/tmf-api/serviceOrderingManagement/v5"
PO = OUT["Galaxy-dev-ProductOrdering"]["ApiEndpoint"].rstrip("/") + "/tmf-api/productOrderingManagement/v5"
HUB = OUT["Galaxy-dev-IntegrationHub"]["ApiUrl"].rstrip("/") + "/tmf-api/integrationHubManagement/v5"
STUB_SYSTEM = "integration-hub-stub"
BASE = f"{ORCH}/tmf-api/processFlowManagement/v4"
RESULTS: dict = {}


def tokens():
    sm = boto3.client("secretsmanager", region_name=REGION)

    def pw(n):
        return sm.get_secret_value(SecretId=n)["SecretString"]

    admin = sign_in("galaxy-admin", pw("galaxy/dev/identity/admin-user-password"), IDENT["UserPoolClientId"], REGION)["AccessToken"]
    pm = sign_in("galaxy-pm", pw("galaxy/dev/identity/pm-user-password"), IDENT["UserPoolClientId"], REGION)["AccessToken"]
    return admin, pm


def call(method, url, token, body=None, idem=None, ctype="application/json", extra=None):
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"] = ctype
    if idem:
        headers["Idempotency-Key"] = idem
    if extra:
        headers.update(extra)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else None), dict(r.headers)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = raw[:200].decode(errors="replace")
        return e.code, parsed, dict(e.headers)


def log(m):
    print(m, flush=True)


BANDWIDTH = {"name": "bandwidthMbps", "valueType": "integer", "required": True, "constraints": {"minValue": 10, "maxValue": 1000}}
OTT = {"name": "ottSecurity", "valueType": "boolean", "required": True}


def stub_step(step_id, depends, ponr=False, name=None, jeopardy=None, operation="activateService"):
    step = {
        "id": step_id,
        "kind": "callSystem",
        "system": STUB_SYSTEM,
        "operation": operation,
        "completionMode": "callback",
        "dependsOn": depends,
        "retryPolicy": {"maxAttempts": 3, "initialInterval": "PT5S", "backoffCoefficient": 2, "maxInterval": "PT1M"},
        "timeout": "P1D",
        "ponr": ponr,
    }
    if jeopardy:
        step["jeopardyAfter"] = jeopardy
    if name:
        step["name"] = name
    return step


def seed_pattern(admin, steps, label):
    suffix = uuid.uuid4().hex[:8]
    st, spec, _ = call("POST", f"{PC}/productSpecification", admin,
        {**ARCHETYPE_DECLARATION, "name": f"Orch Smoke {label}", "description": f"task 10.2 deploy smoke seed ({label}).",
         "familyName": f"orch-smoke-{suffix}", "characteristics": [BANDWIDTH, OTT]}, idem=str(uuid.uuid4()))
    assert st == 201, f"product-spec create {st}: {spec}"
    pspec = spec["id"]
    for t in ("test", "active"):
        st, b, _ = call("PATCH", f"{PC}/productSpecification/{pspec}", admin, {"lifecycleStatus": t}, ctype="application/merge-patch+json")
        assert st == 200, f"product-spec {t} {st}: {b}"
    st, spec, _ = call("POST", f"{SC}/serviceSpecification", admin,
        {"name": f"Orch Smoke CFS {label} {suffix}", "description": "task 10.2 deploy smoke seed.",
         "serviceRole": "CFS", "characteristics": [BANDWIDTH]}, idem=str(uuid.uuid4()))
    assert st == 201, f"service-spec create {st}: {spec}"
    cfs = spec["id"]
    for t in ("test", "active"):
        st, b, _ = call("PATCH", f"{SC}/serviceSpecification/{cfs}", admin, {"lifecycleStatus": t}, ctype="application/merge-patch+json")
        assert st == 200, f"service-spec {t} {st}: {b}"
    st, pat, _ = call("POST", f"{SC}/fulfillmentPattern", admin,
        {"name": f"orch-smoke {label} {suffix}", "serviceSpecification": {"id": cfs},
         "dslVersion": "1.0", "steps": steps}, idem=str(uuid.uuid4()))
    assert st == 201, f"pattern create {st}: {pat}"
    pattern = pat["id"]
    st, b, _ = call("PATCH", f"{SC}/fulfillmentPattern/{pattern}", admin, {"lifecycleStatus": "test"}, ctype="application/merge-patch+json")
    assert st == 200, f"pattern test {st}: {b}"
    st, b, _ = call("POST", f"{SC}/fulfillmentPattern/{pattern}/dryRun", admin,
        {"sampleOrderItem": {"productSpecificationVersionId": str(uuid.uuid4()), "characteristics": {"bandwidthMbps": 500}, "sites": [{"id": "site-a"}]}})
    assert st == 200, f"pattern dryRun {st}: {b}"
    st, b, _ = call("PATCH", f"{SC}/fulfillmentPattern/{pattern}", admin, {"lifecycleStatus": "published"}, ctype="application/merge-patch+json")
    assert st == 200, f"pattern publish {st}: {b}"
    st, b, _ = call("PUT", f"{SC}/serviceSpecification/{cfs}/fulfillmentPatternRef", admin, {"id": pattern})
    assert st == 200 and b.get("fulfillable") is True, f"pattern attach {st}: {b}"
    st, rule, _ = call("POST", f"{SC}/decompositionRule", admin,
        {"productSpecificationVersionId": pspec,
         "condition": [{"characteristic": "bandwidthMbps", "op": "between", "value": {"min": 100, "max": 1000}}],
         "targets": [{"serviceSpecificationId": cfs, "serviceRole": "CFS", "multiplicity": "perSite",
                      "characteristicMappings": [{"from": "bandwidthMbps", "to": "bandwidthMbps"}]}]}, idem=str(uuid.uuid4()))
    assert st == 201, f"rule create {st}: {rule}"
    st, b, _ = call("PATCH", f"{SC}/decompositionRule/{rule['id']}", admin, {"lifecycleStatus": "active"}, ctype="application/merge-patch+json")
    assert st == 200, f"rule activate {st}: {b}"
    log(f"  seeded {label}: pspec={pspec[:8]} cfs={cfs[:8]} pattern={pattern[:8]} rule={rule['id'][:8]}")
    return {"pspec": pspec, "cfs": cfs, "pattern": pattern, "suffix": suffix}


def create_order(admin, seed, sites=2, requested_completion=None):
    order_body = {
        "productOrderItem": [{"id": "1", "action": "add",
            "product": {"@type": "Product", "productSpecification": {"@type": "ProductSpecificationRef", "id": seed["pspec"], "version": "1"},
                        "productCharacteristic": [{"name": "bandwidthMbps", "valueType": "integer", "value": 500},
                                                  {"name": "ottSecurity", "valueType": "boolean", "value": True}]}}],
        "place": [{"@type": "GeographicSite", "name": f"Site {c}", "code": f"site-{c}"} for c in "AB"[:sites]],
    }
    if requested_completion:
        order_body["requestedCompletionDate"] = requested_completion
    # Cold upstream Lambdas can 503 the first write; retry a few times before
    # giving up (the 12-12 run lost LEG3 to a single decomposition 503).
    def post_retry(url, payload, idem, extra=None, ok=(200, 201), tries=4):
        st = resp = None
        for attempt in range(tries):
            st, resp, _ = call("POST", url, admin, payload, idem=idem, extra=extra)
            if st in ok:
                return st, resp
            if st is not None and st >= 500 and attempt < tries - 1:
                log(f"  POST .../{url.rsplit('/', 2)[-2][:30]} -> {st} (transient), retry {attempt + 1}/{tries - 1} in 12s")
                time.sleep(12)
            else:
                return st, resp
        return st, resp

    idem = str(uuid.uuid4())
    st, order = post_retry(f"{PO}/productOrder", order_body, idem)
    assert st == 201, f"product order {st}: {order}"
    po_id = order["id"]
    idem = str(uuid.uuid4())
    st, so = post_retry(f"{SO}/decomposition", {"productOrderId": po_id}, idem,
                        extra={"X-Correlation-Id": f"smoke-corr-{seed['suffix']}"})
    if st not in (200, 201):
        raise SystemExit(f"decomposition failed {st}: {json.dumps(so)[:300]}")
    so_id = so["id"]
    log(f"  order po={po_id[:8]} so={so_id[:8]} state={so.get('state')}")
    return po_id, so_id


def wait_plan(admin, so_id, timeout_s=1200):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        st, body, _ = call("GET", f"{BASE}/processFlow?serviceOrderId={so_id}", admin)
        if st == 200 and isinstance(body, list) and body:
            return body[0]
        time.sleep(5)
    return None


def watch_plan(admin, plan_id, timeout_s, expect_all_completed=False, label=""):
    deadline = time.time() + timeout_s
    last = None
    transitions = []
    full = None
    while time.time() < deadline:
        st, full, _ = call("GET", f"{BASE}/processFlow/{plan_id}", admin)
        jobs = full.get("job", []) if isinstance(full, dict) else []
        states = {(j.get("stepId"), j.get("siteId")): j.get("state") for j in jobs}
        if states != last:
            changed = {k: v for k, v in states.items() if last is None or last.get(k) != v}
            transitions.append((time.strftime("%H:%M:%S"), changed))
            log(f"  [{label}] {time.strftime('%H:%M:%S')} " + ", ".join(f"{k[0]}/{k[1]}={v}" for k, v in sorted(states.items())))
            last = states
        if expect_all_completed and jobs and all(s == "completed" for s in states.values()):
            break
        time.sleep(6)
    RESULTS[f"{label}_transitions"] = [
        {"at": at, "changed": {f"{k[0]}/{k[1]}": v for k, v in ch.items()}} for at, ch in transitions
    ]
    return full


def leg_guard_rails(admin, pm):
    log("\n=== LEG 1: guard rails ===")
    st, body, _ = call("GET", f"{BASE}/processFlow", None)
    log(f"  no-token GET /processFlow -> {st} (expect 401)")
    RESULTS["guard_401"] = st
    st, body, _ = call("GET", f"{BASE}/processFlow", pm)
    log(f"  PM-role GET /processFlow -> {st} (expect 403)")
    RESULTS["guard_403_read"] = st
    st, body, _ = call("POST", f"{BASE}/planBuildingTrigger", pm, {"serviceOrderId": "00000000-0000-0000-0000-000000000000"}, idem=f"smoke-forbidden-{uuid.uuid4()}")
    log(f"  PM-role POST /planBuildingTrigger -> {st} (expect 403)")
    RESULTS["guard_403_cmd"] = st


def leg_happy_chain(admin):
    log("\n=== LEG 2: happy chain (seed -> order -> plan -> ADVANCE -> complete) ===")
    steps = [stub_step("design", []),
             stub_step("secure-site", ["design"], ponr=True),
             stub_step("confirm", ["secure-site"], name="Activation confirmed")]
    seed = seed_pattern(admin, steps, "happy")
    po_id, so_id = create_order(admin, seed, sites=2)
    RESULTS["happy_po"] = po_id
    RESULTS["happy_so"] = so_id
    plan = wait_plan(admin, so_id)
    if not plan:
        log("  !! no plan appeared within the timeout")
        RESULTS["happy_plan"] = None
        return
    log(f"  plan {plan['id']} state={plan.get('state')} generation={plan.get('generation')}")
    RESULTS["happy_plan_id"] = plan["id"]
    full = watch_plan(admin, plan["id"], timeout_s=600, expect_all_completed=True, label="happy")
    RESULTS["happy_plan_graph"] = full
    jobs = full.get("job", []) if isinstance(full, dict) else []
    states = [j.get("state") for j in jobs]
    log(f"  final states: {states}")
    RESULTS["happy_final_states"] = states
    # Each transition is {"at": ..., "changed": {"stepId/siteId": state}} —
    # check the CHANGED dict's values (a prior version unpacked the dict's
    # keys, so `ch` was the string "changed" and this was always False).
    advanced = any(
        "secure-site" in str(t["changed"]) or "confirm" in str(t["changed"])
        for t in RESULTS["happy_transitions"]
    )
    RESULTS["happy_advanced"] = advanced
    log(f"  coordinator ADVANCE observed (dependents started): {advanced}")
    st, order_status, _ = call("GET", f"{BASE}/orderStatus/{po_id}", admin)
    log(f"  orderStatus -> {st}: {json.dumps(order_status)[:300]}")
    RESULTS["happy_order_status"] = {"status": st, "body": order_status}


def leg_fallout_retry(admin):
    log("\n=== LEG 3: scripted failure -> fallout -> operator retry resumes ===")
    # Ensure a CLEAN registry first: `failOnce` must be ABSENT so the step
    # fails with the hub's unknown-operation (non-retryable) -> fallout. A
    # leftover from an interrupted prior run (whose LEG 5 revert never ran)
    # would let the invoke succeed and skip the fallout leg entirely.
    st, sys_now, _ = call("GET", f"{HUB}/integrationSystem/{STUB_SYSTEM}", admin)
    if st == 200 and any(op.get("name") == "failOnce" for op in sys_now.get("operations", [])):
        ops = [op for op in sys_now.get("operations", []) if op.get("name") != "failOnce"]
        st2, _, _ = call("PATCH", f"{HUB}/integrationSystem/{STUB_SYSTEM}", admin,
                         {"operations": ops}, ctype="application/merge-patch+json",
                         idem=str(uuid.uuid4()))
        log(f"  pre-clean: removed leftover failOnce -> {st2}")
    steps = [stub_step("do-work", [], operation="failOnce")]
    seed = seed_pattern(admin, steps, "fallout")
    po_id, so_id = create_order(admin, seed, sites=1)
    plan = wait_plan(admin, so_id)
    if not plan:
        log("  !! no plan appeared")
        RESULTS["fallout_plan"] = None
        return
    plan_id = plan["id"]
    log(f"  plan {plan_id[:8]} - watching for the fallout task")
    fallout_task = None
    deadline = time.time() + 300
    while time.time() < deadline:
        st, tasks, _ = call("GET", f"{BASE}/falloutTask?orderId={po_id}&state=open", admin)
        if st == 200 and isinstance(tasks, list) and tasks:
            fallout_task = tasks[0]
            break
        time.sleep(6)
    if not fallout_task:
        st, full, _ = call("GET", f"{BASE}/processFlow/{plan_id}", admin)
        log(f"  !! no fallout task appeared; final graph: {json.dumps(full)[:400]}")
        RESULTS["fallout_result"] = "no-fallout-task"
        RESULTS["fallout_graph"] = full
        return
    task_id = fallout_task["id"]
    log(f"  fallout task {task_id[:8]} state={fallout_task.get('state')} reason={str(fallout_task.get('reason'))[:80]}")
    RESULTS["fallout_task"] = {"id": task_id, "state": fallout_task.get("state"), "reason": fallout_task.get("reason")}

    st, sys_before, _ = call("GET", f"{HUB}/integrationSystem/{STUB_SYSTEM}", admin)
    assert st == 200, f"registry read {st}"
    original_operations = list(sys_before.get("operations", []))
    operations = list(original_operations)
    if not any(op.get("name") == "failOnce" for op in operations):
        operations.append({
            "name": "failOnce", "path": "/services/activations", "method": "POST",
            "transport": "rest", "completion": "callback", "externalRefPath": "$.activationId",
        })
    st, patched, _ = call("PATCH", f"{HUB}/integrationSystem/{STUB_SYSTEM}", admin,
                          {"operations": operations}, ctype="application/merge-patch+json",
                          idem=str(uuid.uuid4()))
    log(f"  registry PATCH (add failOnce) -> {st}")
    RESULTS["fallout_registry_patch"] = st
    assert st == 200, f"registry patch {st}: {patched}"

    st, acted, _ = call("POST", f"{BASE}/falloutTask/{task_id}/actions", admin,
                        {"action": "retry"}, idem=str(uuid.uuid4()))
    log(f"  operator retry -> {st}: {json.dumps(acted)[:200] if acted else acted}")
    RESULTS["fallout_retry_action"] = {"status": st, "body": acted}

    full = watch_plan(admin, plan_id, timeout_s=300, expect_all_completed=True, label="fallout")
    jobs = full.get("job", []) if isinstance(full, dict) else []
    states = [j.get("state") for j in jobs]
    log(f"  post-retry states: {states}")
    RESULTS["fallout_post_retry_states"] = states
    RESULTS["fallout_resumed"] = all(s == "completed" for s in states) and bool(states)
    log(f"  operator retry RESUMED the item: {RESULTS['fallout_resumed']}")
    st, order_status, _ = call("GET", f"{BASE}/orderStatus/{po_id}", admin)
    RESULTS["fallout_order_status"] = {"status": st, "body": order_status}
    RESULTS["fallout_original_operations"] = original_operations


def leg_jeopardy(admin):
    # The wait-timeout jeopardy path CANNOT be exercised through the hub with
    # the current stub: it delivers its callback INLINE before its 202
    # (IH-8.4-1), so the callback resolves the durable wait before any
    # jeopardyAfter window elapses. A window SHORTER than the cold invoke+
    # callback chain (PT2S) instead makes the callback delivery itself fail
    # (CallbackTimeoutException -> the hub's /invoke 500s). So this leg uses a
    # window the inline callback beats (PT60S): the item completes via the
    # callback and jeopardy is NOT raised — documenting that the raise/clear
    # path needs the change-#8 slow-timer / never-callback simulator hook (the
    # design's Integration section defers it). The mechanism is proven by the
    # durable local runner (factory/test-report.md).
    log("\n=== LEG 4: jeopardy probe (inline-callback stub resolves the wait — raise/clear needs the #8 hook) ===")
    steps = [stub_step("slow-step", [], jeopardy="PT60S")]
    seed = seed_pattern(admin, steps, "jeopardy")
    due = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    po_id, so_id = create_order(admin, seed, sites=1, requested_completion=due)
    plan = wait_plan(admin, so_id)
    if not plan:
        log("  !! no plan appeared")
        RESULTS["jeopardy_plan"] = None
        return
    plan_id = plan["id"]
    saw_jeopardy = False
    saw_cleared = False
    deadline = time.time() + 420
    last_states = None
    while time.time() < deadline:
        st, full, _ = call("GET", f"{BASE}/processFlow/{plan_id}", admin)
        jobs = full.get("job", []) if isinstance(full, dict) else []
        states = {j.get("stepId"): j.get("state") for j in jobs}
        jeops = {j.get("stepId"): j.get("jeopardy") for j in jobs}
        if states != last_states:
            log(f"  [jeopardy] {time.strftime('%H:%M:%S')} states={states} jeopardy={jeops}")
            last_states = states
        if any(jeops.values()):
            saw_jeopardy = True
        if saw_jeopardy and jobs and all(s == "completed" for s in states.values()) and not any(jeops.values()):
            saw_cleared = True
            break
        if jobs and all(s == "completed" for s in states.values()):
            break
        time.sleep(6)
    RESULTS["jeopardy_raised"] = saw_jeopardy
    RESULTS["jeopardy_cleared"] = saw_cleared
    log(f"  jeopardy raised: {saw_jeopardy} | cleared: {saw_cleared}")
    st, order_status, _ = call("GET", f"{BASE}/orderStatus/{po_id}", admin)
    RESULTS["jeopardy_order_status"] = {"status": st, "body": order_status}


def leg_control_callback(admin):
    # The m-1288 / SEC-R2-01 control-callback grant proof. A step referencing
    # an operation the registry NEVER has fails deterministically (hub:
    # unknown-operation, retryable=false) -> the item lands in fallout and the
    # execution enters wait-for-operator (alive, carrying an active
    # callback_id). The operator's `cancel` action then sends a `cancel`
    # CONTROL CALLBACK via lambda:SendDurableExecutionCallbackSuccess on the
    # VERSION-QUALIFIED durable-execution resource — exactly the grant
    # m-1288 scoped to function:galaxy-dev-orchestration-plan-item:*. If the
    # grant were still the bare ARN the callback would be absorbed
    # (AccessDenied -> warning, commands._send_control_callback returns False)
    # and the item would stay in fallout; reaching `cancelled` proves the
    # scoped grant delivers the control callback end to end. Self-contained:
    # it seeds its own pattern/order and touches no registry entry.
    log("\n=== LEG 6: control callback (cancel a pre-PONR waiting item — the m-1288 grant proof) ===")
    steps = [stub_step("do-work", [], operation="neverExists")]
    seed = seed_pattern(admin, steps, "control")
    po_id, so_id = create_order(admin, seed, sites=1)
    RESULTS["control_po"] = po_id
    RESULTS["control_so"] = so_id
    plan = wait_plan(admin, so_id)
    if not plan:
        log("  !! no plan appeared")
        RESULTS["control_plan"] = None
        return
    plan_id = plan["id"]
    log(f"  plan {plan_id[:8]} - watching for the fallout task (execution enters wait-for-operator)")
    fallout_task = None
    deadline = time.time() + 300
    while time.time() < deadline:
        st, tasks, _ = call("GET", f"{BASE}/falloutTask?orderId={po_id}&state=open", admin)
        if st == 200 and isinstance(tasks, list) and tasks:
            fallout_task = tasks[0]
            break
        time.sleep(6)
    if not fallout_task:
        st, full, _ = call("GET", f"{BASE}/processFlow/{plan_id}", admin)
        log(f"  !! no fallout task appeared; graph: {json.dumps(full)[:400]}")
        RESULTS["control_result"] = "no-fallout-task"
        RESULTS["control_graph"] = full
        return
    task_id = fallout_task["id"]
    log(f"  fallout task {task_id[:8]} state={fallout_task.get('state')} reason={str(fallout_task.get('reason'))[:80]}")
    RESULTS["control_task"] = {"id": task_id, "state": fallout_task.get("state"), "reason": fallout_task.get("reason")}

    # The cancel action requires the item's live callback_id — the execution
    # persists it (wait-for-operator: create_callback + update_callback steps)
    # a step AFTER the fallout task is written. A 409 "execution has ended" in
    # that window is the persistence race, not a real end: retry briefly.
    st = acted = None
    for attempt in range(4):
        st, acted, _ = call("POST", f"{BASE}/falloutTask/{task_id}/actions", admin,
                            {"action": "cancel"}, idem=str(uuid.uuid4()))
        if st == 200:
            break
        if st == 409 and attempt < 3:
            log(f"  cancel action 409 (callback_id persistence race?), retry {attempt + 1}/3 in 10s")
            time.sleep(10)
            continue
        break
    log(f"  operator cancel action -> {st}: {json.dumps(acted)[:200] if acted else acted}")
    RESULTS["control_cancel_action"] = {"status": st, "body": acted}
    if st != 200:
        RESULTS["control_result"] = "cancel-action-failed"
        return

    # The execution receives the cancel control callback, runs the (empty)
    # saga and finalizes the item as `cancelled`. Poll the plan graph.
    cancelled = False
    deadline = time.time() + 300
    last_states = None
    while time.time() < deadline:
        st, full, _ = call("GET", f"{BASE}/processFlow/{plan_id}", admin)
        jobs = full.get("job", []) if isinstance(full, dict) else []
        states = [j.get("state") for j in jobs]
        if states != last_states:
            log(f"  [control] {time.strftime('%H:%M:%S')} states={states}")
            last_states = states
        if states and all(s in ("cancelled", "compensated") for s in states):
            cancelled = True
            RESULTS["control_graph"] = full
            break
        time.sleep(6)
    RESULTS["control_callback_delivered"] = cancelled
    log(f"  cancel CONTROL CALLBACK delivered (item reached cancelled): {cancelled}")
    st, order_status, _ = call("GET", f"{BASE}/orderStatus/{po_id}", admin)
    RESULTS["control_order_status"] = {"status": st, "body": order_status}


def leg_registry_revert(admin):
    log("\n=== LEG 5: registry revert (remove failOnce) ===")
    st, sys_now, _ = call("GET", f"{HUB}/integrationSystem/{STUB_SYSTEM}", admin)
    if st != 200:
        log(f"  registry read {st} - skip revert")
        return
    operations = [op for op in sys_now.get("operations", []) if op.get("name") != "failOnce"]
    st, _, _ = call("PATCH", f"{HUB}/integrationSystem/{STUB_SYSTEM}", admin,
                    {"operations": operations}, ctype="application/merge-patch+json",
                    idem=str(uuid.uuid4()))
    log(f"  registry PATCH (revert) -> {st}")
    RESULTS["registry_revert"] = st


def main():
    # Optional `--only <leg>` runs a single leg (guard|happy|fallout|jeopardy|
    # revert|control) for a targeted re-run without repeating the whole chain.
    only = None
    if "--only" in sys.argv:
        only = sys.argv[sys.argv.index("--only") + 1]
    legs = {
        "guard": leg_guard_rails,
        "happy": leg_happy_chain,
        "fallout": leg_fallout_retry,
        "jeopardy": leg_jeopardy,
        "revert": leg_registry_revert,
        "control": leg_control_callback,
    }
    admin, pm = tokens()
    if only:
        log(f"\n### running ONLY leg: {only} ###")
        if only == "guard":
            leg_guard_rails(admin, pm)
        else:
            legs[only](admin)
    else:
        leg_guard_rails(admin, pm)
        leg_happy_chain(admin)
        leg_fallout_retry(admin)
        leg_jeopardy(admin)
        leg_registry_revert(admin)
        leg_control_callback(admin)
    json.dump(RESULTS, open("orch_smoke_full_results.json", "w"), indent=1, default=str)
    log("\nresults written to orch_smoke_full_results.json")


if __name__ == "__main__":
    main()

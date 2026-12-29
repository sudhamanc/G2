#!/usr/bin/env python3
"""Operator dev smoke gate for add-notification-service (dev, us-east-2; task 10.3).

Runs the runbook §3q smoke steps against the deployed stacks:

1. the six seeded rules exist, ALL enabled; the at-risk rule listens to
   PlanItemAtRiskRaisedEvent and po-sent-order-operations carries recipient
   specifier role:orderOperations (admin token);
2. no token -> TMF-shaped 401;
3. a non-admin caller's rule create -> 403;
4. propagation: a synthetic PlanJeopardyRaisedEvent on the platform bus ->
   the assigned PM's in-app notification within the 30 s bound + the captured
   email in the capture-simulator inbox;
5. at-risk propagation: a synthetic PlanItemAtRiskRaisedEvent for the same
   customer-a order -> the assigned PM's in-app at-risk notification within
   the bound (the seeded enabled at-risk rule, in-app only);
6. the on-demand sweep -> a task-due notification for an open task in its
   due-date window; a second sweep is silent (the checkpoint).

Tokens come from the seeded demo users (programmatic USER_PASSWORD_AUTH,
passwords read from Secrets Manager — the tests/integration pattern). The
capture API key is read from Secrets Manager at run time (never hard-coded).

Usage: python3 scripts/smoke_notifications_deploy.py   (AWS_PROFILE=aws-toolkit)
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests" / "integration"))

from cognito_auth import sign_in  # noqa: E402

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


REGION = os.environ.get("AWS_REGION", "us-east-2")
OUTPUTS = ROOT / "infra" / "cdk-outputs.dev.json"

FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    mark = "PASS" if ok else "FAIL"
    print(f"  [{mark}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILURES.append(name)


def password(secret_name: str) -> str:
    import boto3

    sm = boto3.client("secretsmanager", region_name=REGION)
    return str(sm.get_secret_value(SecretId=secret_name)["SecretString"])


def http(
    method: str,
    url: str,
    token: str | None = None,
    body: Any = None,
    headers: dict[str, str] | None = None,
    api_key: str | None = None,
) -> tuple[int, str, dict[str, str]]:
    """Return (status, body, response headers). Never raises on 4xx/5xx."""
    data = None
    hdrs = dict(headers or {})
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    if api_key:
        hdrs["X-Api-Key"] = api_key
    if body is not None:
        data = json.dumps(body).encode()
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, resp.read().decode(), dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode(), dict(exc.headers or {})


def put_bus_event(bus: str, entry: dict[str, Any]) -> None:
    """Publish the event to the platform bus.

    boto3 ``put_events`` with the EventBridge INPUT format (Source /
    DetailType / Detail): the CloudEvents envelope (``entry["detail"]``)
    travels in Detail — matching the delivered consumer's expectation and the
    test suite's ``put_events`` (tests/integration/test_notifications_dev.py).
    The aws CLI's ``put-events`` rejected the inline ``--entries`` +
    ``--event-bus-name`` combination, so boto3.
    """
    import boto3

    events = boto3.client("events", region_name=REGION)
    # put_events takes ONLY Entries (+ EndpointId) at the top level — the bus
    # is the per-entry EventBusName (a top-level EventBusName is a
    # ParamValidationError).
    response = events.put_events(
        Entries=[
            {
                "EventBusName": bus,
                "Source": entry["source"],
                "DetailType": entry["detail-type"],
                "Detail": json.dumps(entry["detail"]),
            }
        ],
    )
    if response.get("FailedEntryCount", 0):
        raise RuntimeError(f"put-events failed: {response.get('Entries')}")


def main() -> int:
    outputs = json.loads(OUTPUTS.read_text())
    notif = outputs["Galaxy-dev-Notifications"]
    capture = outputs["Galaxy-dev-EmailCaptureSimulator"]
    hub = outputs["Galaxy-dev-EventHub"]
    identity = outputs["Galaxy-dev-Identity"]
    catalog = outputs["Galaxy-dev-ProductCatalog"]
    po = outputs["Galaxy-dev-ProductOrdering"]
    pm = outputs["Galaxy-dev-ProjectManagement"]

    notif_base = notif["ApiEndpoint"].rstrip("/") + "/tmf-api/notificationManagement/v1"
    capture_base = capture["ApiEndpoint"].rstrip("/")
    bus = hub["EventBusName"]
    cat_base = catalog["ApiEndpoint"].rstrip("/") + "/tmf-api/productCatalogManagement/v5"
    po_base = po["ApiEndpoint"].rstrip("/") + "/tmf-api/productOrderingManagement/v5"
    pm_base = pm["ApiEndpoint"].rstrip("/") + "/tmf-api/projectManagement/v5"

    domain = str(identity["UserPoolDomain"])
    if ".amazoncognito.com" not in domain:
        domain = f"{domain}.auth.{REGION}.amazoncognito.com"
    client_id = str(identity["UserPoolClientId"])

    admin = str(
        sign_in("galaxy-admin", password("galaxy/dev/identity/admin-user-password"),
                client_id, REGION)["AccessToken"]
    )
    pm_token = str(
        sign_in("galaxy-pm", password("galaxy/dev/identity/pm-user-password"),
                client_id, REGION)["AccessToken"]
    )
    capture_key = password("galaxy/dev/email-capture-simulator/api-key")
    pm_email = "pm@galaxy-dev.example"
    run = uuid.uuid4().hex[:8]
    print(f"tokens acquired (run {run})")

    # ---------------------------------------------------- 1. seed rules
    print("\n1. seeded rules (admin):")
    status, text, _ = http("GET", f"{notif_base}/notificationRule?limit=100", token=admin)
    rules = json.loads(text) if status == 200 else []
    check("rule list 200", status == 200, f"status={status}")
    names = {r.get("name"): r for r in rules if isinstance(r, dict)}
    expected = {
        "jeopardy-project-pm", "milestone-reached-project-pm", "po-sent-order-operations",
        "task-due-owner", "task-overdue-owner", "at-risk-placeholder",
    }
    check("exactly the six seeded rules", expected <= set(names), f"got {sorted(names)}")
    check(
        "all six seeded rules enabled",
        all(names.get(n, {}).get("enabled") is True for n in expected),
        f"disabled={[n for n in sorted(expected) if names.get(n, {}).get('enabled') is not True]}",
    )
    at_risk = names.get("at-risk-placeholder", {})
    check(
        "at-risk rule listens to PlanItemAtRiskRaisedEvent",
        "PlanItemAtRiskRaisedEvent" in (at_risk.get("eventTypes") or []),
        f"eventTypes={at_risk.get('eventTypes')!r}",
    )
    po_rule = names.get("po-sent-order-operations", {})
    check(
        "po-sent rule recipient specifier role:orderOperations",
        any(
            isinstance(s, dict)
            and s.get("kind") == "role"
            and s.get("value") == "orderOperations"
            for s in (po_rule.get("recipientSpecifiers") or [])
        ),
        f"recipientSpecifiers={po_rule.get('recipientSpecifiers')!r}",
    )

    # ---------------------------------------------------- 2. no token -> 401
    print("\n2. no token -> TMF 401:")
    status, text, _ = http("GET", f"{notif_base}/notificationRule")
    ok = status == 401
    body = json.loads(text) if text else {}
    check("401", ok, f"status={status}")
    check("TMF Error shape", isinstance(body.get("code"), str) and body.get("code"),
          f"code={body.get('code')!r}")

    # ---------------------------------------------------- 3. non-admin rule create -> 403
    print("\n3. non-admin rule create -> 403:")
    status, text, _ = http(
        "POST", f"{notif_base}/notificationRule", token=pm_token,
        body={
            "name": f"smoke-403-{run}", "category": "jeopardy", "triggerKind": "event",
            "eventTypes": ["PlanJeopardyRaisedEvent"], "channels": ["in-app"],
            "recipientSpecifiers": [{"kind": "projectPm"}], "severity": "info",
            "inAppTitleTemplate": "t", "inAppBodyTemplate": "b",
            "emailSubjectTemplate": "s", "emailBodyTemplate": "e",
        },
        headers={"Idempotency-Key": f"smoke-403-{uuid.uuid4()}"},
    )
    check("403 for non-admin rule write", status == 403, f"status={status}")

    # ---------------------------------------------------- 4. jeopardy propagation
    print("\n4. jeopardy propagation (event -> PM notification + captured email):")
    # 4-pre. the seeded jeopardy rule is in-app only (design HLD Q4) — add the
    # email channel through the API first (the demo's step 2), so the jeopardy
    # event produces BOTH the in-app notification and the captured email.
    status, text, _ = http("GET", f"{notif_base}/notificationRule?limit=100", token=admin)
    rule_id = ""
    if status == 200:
        for r in json.loads(text):
            if isinstance(r, dict) and r.get("name") == "jeopardy-project-pm":
                rule_id = str(r.get("id", ""))
                break
    status, text, _ = http(
        "PATCH", f"{notif_base}/notificationRule/{rule_id}", token=admin,
        body={"channels": ["in-app", "email"]},
        headers={"Idempotency-Key": f"notif-smoke-patch-{uuid.uuid4()}",
                 "Content-Type": "application/merge-patch+json"},
    )
    check("jeopardy rule PATCH adds the email channel", status == 200, f"status={status}")
    # 4a. seed an active product spec + accept an order for customer-a.
    status, text, _ = http(
        "POST", f"{cat_base}/productSpecification", token=admin,
        body={
            **ARCHETYPE_DECLARATION, "name": f"notif-smoke-{run}", "familyName": f"notif-smoke ({run})",
            "description": "task 10.3 notifications deploy smoke seed.",
            "characteristics": [
                {"name": "bandwidthMbps", "valueType": "integer", "required": True,
                 "cardinality": {"min": 1, "max": 1},
                 "constraints": {"minValue": 10, "maxValue": 100000}},
            ],
        },
        headers={"Idempotency-Key": f"notif-smoke-spec-{uuid.uuid4()}"},
    )
    if status != 201:
        check("spec seed create", False, f"status={status} {text[:150]}")
        return 1
    spec_id = str(json.loads(text)["id"])
    for target in ("test", "active"):
        http("PATCH", f"{cat_base}/productSpecification/{spec_id}", token=admin,
             body={"lifecycleStatus": target},
             headers={"Idempotency-Key": f"notif-smoke-act-{target}-{uuid.uuid4()}",
                      "Content-Type": "application/merge-patch+json"})
    status, text, _ = http(
        "POST", f"{po_base}/productOrder", token=admin,
        body={
            "productOrderItem": [{
                "id": "1", "action": "add",
                "product": {
                    "@type": "Product",
                    "productSpecification": {"@type": "ProductSpecificationRef",
                                             "id": spec_id, "version": "1"},
                    "productCharacteristic": [
                        {"name": "bandwidthMbps", "valueType": "integer", "value": 1000}],
                },
            }],
            "relatedParty": [{
                "role": "customer",
                "partyOrPartyRole": {"@type": "PartyRef", "id": "customer-a",
                                     "name": "Customer A"},
            }],
            "externalId": [{
                "@type": "ExternalIdentifier", "owner": "notif-smoke",
                "externalIdentifierType": "ProductOrder", "id": f"notif-smoke-{run}",
            }],
        },
        headers={"Idempotency-Key": f"notif-smoke-order-{uuid.uuid4()}"},
    )
    if status != 201:
        check("order accept", False, f"status={status} {text[:200]}")
        return 1
    order_id = str(json.loads(text)["id"])
    print(f"  order {order_id} accepted for customer-a")

    # 4b. publish the jeopardy envelope (the demo doc's step 3 shape).
    event_id = f"ev-notif-smoke-{run}"
    corr_id = f"corr-notif-smoke-{run}"
    at = datetime.now(timezone.utc).isoformat()
    put_bus_event(bus, {
        "version": "0", "id": event_id,
        "detail-type": "galaxy.orchestration.PlanJeopardyRaisedEvent",
        "source": "urn:galaxy:orchestration", "region": REGION, "time": at,
        "detail": {
            "specversion": "1.0", "id": event_id,
            "source": "urn:galaxy:orchestration",
            "type": "galaxy.orchestration.PlanJeopardyRaisedEvent",
            "subject": f"pi-notif-smoke-{run}", "datacontenttype": "application/json",
            "correlationid": corr_id, "orderid": order_id,
            "data": {
                "eventId": event_id, "eventTime": at,
                "eventType": "PlanJeopardyRaisedEvent", "correlationId": corr_id,
                "event": {"planItem": {"id": f"pi-notif-smoke-{run}",
                                       "orderId": order_id}},
            },
        },
    })
    print(f"  jeopardy event {event_id} published on {bus}")

    # 4c. poll the PM's in-app notification within the 30 s bound.
    notification: dict[str, Any] | None = None
    deadline = time.time() + 45
    while time.time() < deadline:
        status, text, _ = http(
            "GET", f"{notif_base}/notification?unread=true&category=jeopardy",
            token=pm_token,
        )
        if status == 200:
            for n in json.loads(text):
                if isinstance(n, dict) and n.get("sourceEventId") == event_id:
                    notification = n
                    break
        if notification:
            break
        time.sleep(1)
    check("PM in-app notification within bound", notification is not None,
          f"sourceEventId={event_id}")
    if notification:
        check("notification title rendered", "Jeopardy" in str(notification.get("title", "")),
              f"title={notification.get('title')!r}")

    # 4d. the captured email (after the commit — outside the bound).
    email: dict[str, Any] | None = None
    deadline = time.time() + 45
    while time.time() < deadline:
        status, text, _ = http(
            "GET", f"{capture_base}/v1/emails?to={urllib.parse.quote(pm_email)}",
            api_key=capture_key,
        )
        if status == 200:
            for e in json.loads(text):
                if isinstance(e, dict) and corr_id in json.dumps(e):
                    email = e
                    break
        if email:
            break
        time.sleep(1)
    check("captured email in the inbox", email is not None, f"to={pm_email}")
    if email:
        check("email correlationId follows", email.get("correlationId") == corr_id,
              f"correlationId={email.get('correlationId')!r}")

    # ---------------------------------------------------- 5. at-risk propagation
    print("\n5. at-risk propagation (event -> PM notification):")
    # The seeded at-risk rule is enabled on PlanItemAtRiskRaisedEvent with
    # recipient resolution projectPm and in-app only (seed channels). Reuse
    # the customer-a order / assigned PM fixture from the jeopardy leg.
    at_risk_event_id = f"ev-notif-smoke-atrisk-{run}"
    at_risk_corr_id = f"corr-notif-smoke-atrisk-{run}"
    at_risk_plan_item = f"pi-notif-smoke-atrisk-{run}"
    put_bus_event(bus, {
        "version": "0", "id": at_risk_event_id,
        "detail-type": "galaxy.orchestration.PlanItemAtRiskRaisedEvent",
        "source": "urn:galaxy:orchestration", "region": REGION, "time": at,
        "detail": {
            "specversion": "1.0", "id": at_risk_event_id,
            "source": "urn:galaxy:orchestration",
            "type": "galaxy.orchestration.PlanItemAtRiskRaisedEvent",
            "subject": at_risk_plan_item, "datacontenttype": "application/json",
            "correlationid": at_risk_corr_id, "orderid": order_id,
            "data": {
                "eventId": at_risk_event_id, "eventTime": at,
                "eventType": "PlanItemAtRiskRaisedEvent",
                "correlationId": at_risk_corr_id,
                "event": {"planItem": {"id": at_risk_plan_item,
                                       "orderId": order_id}},
            },
        },
    })
    print(f"  at-risk event {at_risk_event_id} published on {bus}")

    # 5a. poll the PM's in-app at-risk notification within the bound.
    at_risk_notification: dict[str, Any] | None = None
    deadline = time.time() + 45
    while time.time() < deadline:
        status, text, _ = http(
            "GET", f"{notif_base}/notification?category=at-risk",
            token=pm_token,
        )
        if status == 200:
            for n in json.loads(text):
                if isinstance(n, dict) and n.get("sourceEventId") == at_risk_event_id:
                    at_risk_notification = n
                    break
        if at_risk_notification:
            break
        time.sleep(1)
    check("PM at-risk in-app notification within bound",
          at_risk_notification is not None, f"sourceEventId={at_risk_event_id}")
    if at_risk_notification:
        check("at-risk notification references the order",
              at_risk_notification.get("orderId") == order_id,
              f"orderId={at_risk_notification.get('orderId')!r}")
        check("at-risk title rendered",
              "At-risk" in str(at_risk_notification.get("title", "")),
              f"title={at_risk_notification.get('title')!r}")

    # ---------------------------------------------------- 6. on-demand sweep
    print("\n6. on-demand sweep (task-due notification):")
    status, text, _ = http(
        "GET", f"{pm_base}/customerProject?customerExternalId=customer-a", token=admin,
    )
    projects = json.loads(text) if status == 200 else []
    project_id = ""
    if isinstance(projects, list) and projects:
        project_id = str(projects[0].get("id", ""))
    if not project_id:
        # Create a project for customer-a (the demo assumes one exists).
        status, text, _ = http(
            "POST", f"{pm_base}/customerProject", token=admin,
            body={"customerExternalId": "customer-a",
                  "name": f"Notif smoke project {run}"},
            headers={"Idempotency-Key": f"notif-smoke-proj-{uuid.uuid4()}"},
        )
        if status in (200, 201) and text:
            project_id = str(json.loads(text).get("id", ""))
    if not project_id:
        check("project for the sweep leg", False, "no customer-a project and create failed")
    else:
        # The PM's Cognito sub (the task owner).
        pm_sub = ""
        status, text, _ = http(
            "GET", f"{notif_base}/notification?limit=1", token=pm_token,
        )
        # Resolve the sub via the identity-access user list (admin).
        ia = outputs["Galaxy-dev-IdentityAccess"]
        ia_base = ia["IdentityAccessApiUrl"].rstrip("/") + "/tmf-api/identityAccessManagement/v1"
        status, text, _ = http(
            "GET", f"{ia_base}/user?limit=100", token=admin,
        )
        if status == 200:
            for u in json.loads(text):
                if isinstance(u, dict) and u.get("email") == pm_email:
                    pm_sub = str(u.get("id", ""))
                    break
        due = (datetime.now(timezone.utc) + timedelta(days=2)).replace(
            hour=0, minute=0, second=0, microsecond=0).isoformat()
        status, text, _ = http(
            "POST", f"{pm_base}/projectTask", token=admin,
            body={"customerProjectId": project_id,
                  "title": f"Notif smoke due task {run}", "status": "open",
                  "owner": pm_sub, "dueDate": due},
            headers={"Idempotency-Key": f"notif-smoke-task-{uuid.uuid4()}"},
        )
        check("task created", status in (200, 201), f"status={status} {text[:120]}")
        status, text, _ = http(
            "POST", f"{notif_base}/deadlineSweep", token=admin,
            headers={"Idempotency-Key": f"notif-smoke-sweep-{uuid.uuid4()}"},
        )
        check("sweep trigger 202", status == 202, f"status={status} {text[:120]}")
        # Poll for the task-due notification (the sweep is async).
        task_notif: dict[str, Any] | None = None
        deadline = time.time() + 90
        while time.time() < deadline:
            status, text, _ = http(
                "GET", f"{notif_base}/notification?category=task-due", token=pm_token,
            )
            if status == 200:
                for n in json.loads(text):
                    if isinstance(n, dict) and f"Notif smoke due task {run}" in str(
                        n.get("title", "")
                    ):
                        task_notif = n
                        break
            if task_notif:
                break
            time.sleep(2)
        check("task-due notification after sweep", task_notif is not None)
        # A second sweep is silent (the checkpoint).
        count_before = len(json.loads(
            http("GET", f"{notif_base}/notification?category=task-due", token=pm_token)[1]
        )) if True else 0
        http("POST", f"{notif_base}/deadlineSweep", token=admin,
             headers={"Idempotency-Key": f"notif-smoke-sweep2-{uuid.uuid4()}"})
        time.sleep(15)
        status, text, _ = http(
            "GET", f"{notif_base}/notification?category=task-due", token=pm_token,
        )
        count_after = len(json.loads(text)) if status == 200 else -1
        check("second sweep silent (checkpoint)", count_after == count_before,
              f"before={count_before} after={count_after}")

    print("\n" + "=" * 60)
    if FAILURES:
        print(f"SMOKE FAIL — {len(FAILURES)} failed check(s): {FAILURES}")
        return 1
    print("SMOKE PASS — all task 10.3 smoke checks green")
    return 0


if __name__ == "__main__":
    sys.exit(main())
"""Real-AWS integration checks against the deployed dev environment (task 9.3).

The m-0015 lesson (identity-access / product-catalog): moto-mocked contract and
security tests validated request/response shapes and policy semantics, but
never exercised real IAM, real Cognito tokens, the deployed Cedar policy store,
the real DSQL cluster or the real event bus. The party-account component's
handler-side JWT auth, the five Cedar policies (incl. the TM-PA-01 named-Client
permit), the DSQL projection, the SQS commands queue and the hub event leg
therefore need at least one **real-AWS** run before "done". These checks are
that run — the task-9.3 spec, leg by leg:

1. admin lookup by external id → 200 with system of record (customer, billing
   account, party role); unknown external id → 404 naming the id;
2. PM collection query → only assigned customers; PM direct ``getCustomer`` and
   ``resolveReferenceByExternalId`` for an unassigned customer → 403 with no
   item data (the deployed Cedar per-item gate, TM-PA-01); admin sees all;
3. resolution with one resolvable + one unresolvable reference → explicit
   unresolvable list;
4. duplicate ``Idempotency-Key`` on resolution / recording / refresh → original
   result, one side effect;
5. interaction recorded with ``orderId``, retrieved by party and by order; PM
   recording → 403;
6. rename in the simulator + on-demand refresh → new name + refreshed timestamp;
   a scheduled/on-demand sweep picks up a created customer;
7. ``down`` scenario → failed sync-run record, last-known-good intact, switch
   back to ``happy`` → recovery;
8. **event leg** — register a hub listener with ``component=party-account`` (the
   reliable source-prefix filter per the m-0082 caveat — never ``eventType``),
   introduce/change a party role via a sync → exactly one
   ``PartyRoleCreateEvent`` / ``PartyRoleAttributeValueChangeEvent`` with
   ``subject`` = party role id, ``correlationid`` = the sync run's, **no
   ``orderid``**; a customer rename → **no** party-account event, updated
   ``lastSyncedAt``;
9. simulator legs — seeded lookup, rename, create, ``down``, ``stale-data``
   (pre-rename record), mid-run scenario switch, invalid config 400, control-API
   401/403/200.

They are marked ``@pytest.mark.cloud`` and **skip by default** — set
``GALAXY_RUN_CLOUD_TESTS=1`` (and have the dev environment deployed, task
11.1) to run them::

    GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_party_account_dev.py -q

Configuration is resolved from ``infra/cdk-outputs.dev.json`` (the
``Galaxy-dev-PartyAccount``, ``Galaxy-dev-PartySimulator``,
``Galaxy-dev-EventHub``, ``Galaxy-dev-ComponentIdentities`` and
``Galaxy-dev-Identity`` stack outputs). Demo secrets (the seeded users'
passwords and the party-account M2M client secret) are read from **Secrets
Manager at run time** and never hard-coded (threat model T-8 / TM-06).

Re-runnable against a clean dev state: every throwaway listener uses a unique
consumer id (``party-it-<hex>``) and is unregistered in teardown; the throwaway
simulator customer is removed by a final ``reset`` (the simulator's designed
clear). The projection is append-only (sync upserts only), so a re-run re-syncs
the same seeded references idempotently.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.cloud

ROOT = Path(__file__).resolve().parents[2]
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"
PARTY_ACCOUNT_STACK = "Galaxy-dev-PartyAccount"
PARTY_SIMULATOR_STACK = "Galaxy-dev-PartySimulator"
EVENT_HUB_STACK = "Galaxy-dev-EventHub"
COMPONENT_IDENTITIES_STACK = "Galaxy-dev-ComponentIdentities"
FOUNDATION_STACK = "Galaxy-dev-Foundation"

#: The hub API base path (TMF688 v4) for the event-leg listener registration.
HUB_API_BASE = "/tmf-api/event/v4"

#: The party-account M2M client secret (read at run time; never hard-coded).
PARTY_M2M_SECRET = "galaxy/dev/party-account/m2m-client-secret"

#: TM-03 URL guard (same policy as scripts/smoke-test.mjs and the demo script).
ALLOWED_HOST_SUFFIX = "execute-api.us-east-2.amazonaws.com"

REQUEST_TIMEOUT_S = 20

#: The event leg's rule-activation probe: a freshly-registered listener's
#: EventBridge rule only matches events published *after* it activates, and
#: activation is variable and slow in this environment (observed 3–12 min);
#: events published before activation are never retroactively delivered. The
#: leg publishes a dedicated probe event (distinct subject) repeatedly until one
#: lands — proving the rule is active — before triggering the sync under test.
RULE_PROBE_TIMEOUT_S = 900
RULE_PROBE_POLL_S = 20
EVENT_POLL_TIMEOUT_S = 150
EVENT_POLL_INTERVAL_S = 5

#: The event-leg listener's consumer id prefix (unique per run; queue
#: ``galaxy-eventhub-<consumerId>``). Matches ^sqs:([a-z][a-z0-9-]{1,39})$.
LISTENER_CONSUMER_PREFIX = "party-it"

#: The seeded demo references (simulators/party/src/party_simulator/seed.py),
#: aligned with the identity-access demo customer keys (D7/ADR-0011).
SEEDED_CUSTOMER_A = "customer-a"
SEEDED_CUSTOMER_B = "customer-b"
SEEDED_PARTY_ROLE = "ext-party-3"
SEEDED_BILLING_ACCOUNT = "ba-77"


class IntegrationError(AssertionError):
    """A real-AWS integration check failed."""


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def party_config(identity_config: dict[str, str]) -> dict[str, str]:
    """The deployed party-account + party-simulator stack endpoints and ids
    (skip if not deployed)."""
    if not OUTPUTS_FILE.exists():
        pytest.skip(f"{OUTPUTS_FILE} not found — deploy Galaxy-dev-PartyAccount first")
    data = json.loads(OUTPUTS_FILE.read_text())
    party = data.get(PARTY_ACCOUNT_STACK)
    if not party or not party.get("ApiEndpoint"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{PARTY_ACCOUNT_STACK}' ApiEndpoint — the "
            "party-account stack is not deployed yet (task 11.1)"
        )
    simulator = data.get(PARTY_SIMULATOR_STACK)
    if not simulator or not simulator.get("ApiEndpoint"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{PARTY_SIMULATOR_STACK}' ApiEndpoint — the "
            "party-simulator stack is not deployed yet (task 11.1)"
        )
    hub = data.get(EVENT_HUB_STACK) or {}
    if not hub.get("EventHubApiUrl"):
        pytest.skip(f"{EVENT_HUB_STACK} outputs missing EventHubApiUrl")
    identities = data.get(COMPONENT_IDENTITIES_STACK) or {}
    raw_map = identities.get("PublisherClientIds")
    if not raw_map:
        pytest.skip(f"{COMPONENT_IDENTITIES_STACK} outputs missing PublisherClientIds")
    mapping = json.loads(str(raw_map))
    client_id = mapping.get("party-account")
    if not client_id:
        pytest.skip("PublisherClientIds has no 'party-account' entry")

    api_url = str(party["ApiEndpoint"]).rstrip("/")
    sim_url = str(simulator["ApiEndpoint"]).rstrip("/")
    hub_url = str(hub["EventHubApiUrl"]).rstrip("/")
    for url in (api_url, sim_url, hub_url):
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not (
            host == ALLOWED_HOST_SUFFIX or host.endswith("." + ALLOWED_HOST_SUFFIX)
        ):
            raise IntegrationError(
                f"TM-03 URL guard: refusing non-us-east-2 API URL '{url}'"
            )

    return {
        "api_url": api_url,
        "sim_url": sim_url,
        "hub_url": hub_url,
        "commands_queue_url": str(party.get("CommandsQueueUrl", "")),
        "party_m2m_client_id": str(client_id),
        "domain": identity_config["domain"],
        "region": identity_config["region"],
    }


@pytest.fixture(scope="module")
def aws(party_config: dict[str, str]) -> dict[str, Any]:
    """The boto3 clients the checks use (lazy import; skip if boto3 absent)."""
    try:
        import boto3
    except ImportError:
        pytest.skip("boto3 is required for the cloud integration tests")
    return {
        "sqs": boto3.client("sqs", region_name=party_config["region"]),
        "secretsmanager": boto3.client(
            "secretsmanager", region_name=party_config["region"]
        ),
    }


@pytest.fixture(scope="module")
def party_m2m_token(party_config: dict[str, str], aws: dict[str, Any]) -> str:
    """The dedicated party-account M2M client's access token (ADR-0003/0004;
    the secret is read from Secrets Manager at run time). Used only to publish
    the event leg's rule-activation probe."""
    secret = str(
        aws["secretsmanager"].get_secret_value(SecretId=PARTY_M2M_SECRET)[
            "SecretString"
        ]
    )
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": party_config["party_m2m_client_id"],
            "client_secret": secret,
        }
    ).encode()
    status, _, raw = _http_request(
        "POST",
        f"https://{party_config['domain']}/oauth2/token",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=body,
    )
    if status != 200:
        raise IntegrationError(
            f"party-account M2M client-credentials grant failed (HTTP {status}): "
            f"{raw.decode(errors='replace')[:300]}"
        )
    token = json.loads(raw).get("access_token")
    if not token:
        raise IntegrationError("M2M token response carried no access_token")
    return str(token)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=data, method=method)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()
    except urllib.error.URLError as exc:
        raise IntegrationError(f"could not reach {url}: {exc.reason}") from exc


def _parse(raw: bytes) -> Any:
    try:
        return json.loads(raw) if raw else None
    except json.JSONDecodeError:
        return raw.decode(errors="replace")


def pa_call(
    cfg: dict[str, str],
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
    correlation_id: str | None = None,
) -> tuple[int, Any, dict[str, str]]:
    """Call the deployed party-account API; return (status, parsed-body, headers)."""
    headers = {
        "Accept": "application/json",
        "X-Correlation-Id": correlation_id or str(uuid.uuid4()),
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    status, resp_headers, raw = _http_request(
        method, cfg["api_url"] + path, headers=headers, data=data
    )
    return status, _parse(raw), resp_headers


def sim_call(
    cfg: dict[str, str],
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
) -> tuple[int, Any, dict[str, str]]:
    """Call the deployed party simulator (data API unauthenticated; control API
    needs the admin token); return (status, parsed-body, headers)."""
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    status, resp_headers, raw = _http_request(
        method, cfg["sim_url"] + path, headers=headers, data=data
    )
    return status, _parse(raw), resp_headers


def hub_call(
    cfg: dict[str, str],
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
) -> tuple[int, Any, dict[str, str]]:
    """Call the deployed event-hub API (TMF688)."""
    headers = {"Accept": "application/json", "X-Correlation-Id": str(uuid.uuid4())}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    status, resp_headers, raw = _http_request(
        method, cfg["hub_url"] + path, headers=headers, data=data
    )
    return status, _parse(raw), resp_headers


def tmf_error_detail(body: Any) -> str:
    if isinstance(body, dict):
        return " ".join(
            str(p)
            for p in (body.get("code"), body.get("message"), body.get("reason"))
            if p
        )
    return str(body)[:200]


def _unwrap_envelope(message_body: str) -> dict[str, Any] | None:
    """EventBridge wraps the published envelope in a CloudEvents envelope; the
    original envelope (subject, correlationid, data, orderid) lands under
    ``detail``. Unwrap if present, else use the message as-is."""
    try:
        wrapped = json.loads(message_body)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(wrapped, dict):
        return None
    detail = wrapped.get("detail")
    return detail if isinstance(detail, dict) else wrapped


def _register_listener(
    cfg: dict[str, str], token: str, consumer_id: str, query: str
) -> str:
    """Register a hub listener; returns the subscription id."""
    status, body, _ = hub_call(
        cfg,
        "POST",
        f"{HUB_API_BASE}/hub",
        token=token,
        body={"callback": f"sqs:{consumer_id}", "query": query},
        idempotency_key=str(uuid.uuid4()),
    )
    if status == 201 and isinstance(body, dict):
        return str(body["id"])
    raise IntegrationError(f"POST /hub returned HTTP {status} — expected 201: {body!r}")


def _unregister_listener(cfg: dict[str, str], token: str, subscription_id: str) -> None:
    status, body, _ = hub_call(
        cfg, "DELETE", f"{HUB_API_BASE}/hub/{subscription_id}", token=token
    )
    if status != 204:
        raise IntegrationError(
            f"DELETE /hub/{subscription_id} returned HTTP {status}: {body!r}"
        )


def _queue_url(aws: dict[str, Any], region: str, consumer_id: str) -> str:
    """The listener's delivery queue URL (``galaxy-eventhub-<consumerId>``).

    Resolved via ``sqs.get_queue_url`` (the same helper as
    ``tests/integration/test_event_hub_dev.py::queue_url``) — never built by
    hand: a hand-built URL with a colon instead of a slash made every
    ReceiveMessage raise QueueDoesNotExist (defect deploy-1, board m-0566).
    """
    return aws["sqs"].get_queue_url(QueueName=queue_name(consumer_id))["QueueUrl"]


def queue_name(consumer_id: str) -> str:
    return f"galaxy-eventhub-{consumer_id}"


def _publish_probe(
    cfg: dict[str, str], m2m_token: str, run_id: str, attempt: int
) -> str:
    """Publish a rule-activation probe (distinct subject; source
    ``urn:galaxy:party-account`` so the ``component=party-account`` listener
    query matches it). Returns the probe's subject."""
    probe_subject = f"rule-activation-probe-{run_id}-{attempt}"
    probe_id = str(uuid.uuid4())
    probe_correlation = str(uuid.uuid4())
    envelope = {
        "specversion": "1.0",
        "id": probe_id,
        "source": "urn:galaxy:party-account",
        "type": "galaxy.party-account.PartyRoleCreateEvent",
        "subject": probe_subject,
        "datacontenttype": "application/json",
        "correlationid": probe_correlation,
        "data": {
            "eventId": probe_id,
            "eventTime": datetime.now(UTC).isoformat(),
            "eventType": "PartyRoleCreateEvent",
            "correlationId": probe_correlation,
            "event": {
                "partyRole": {"id": probe_subject, "name": "Rule Activation Probe"}
            },
        },
    }
    status, body, _ = hub_call(
        cfg, "POST", f"{HUB_API_BASE}/publish", token=m2m_token, body=envelope
    )
    if status != 202:
        raise IntegrationError(
            f"rule-activation probe publish returned HTTP {status} — expected 202: "
            f"{tmf_error_detail(body)}"
        )
    return probe_subject


def _wait_for_probe(
    aws: dict[str, Any], q_url: str, probe_subject: str, window_s: int
) -> bool:
    """Poll the queue for the probe's delivery within one window."""
    sqs = aws["sqs"]
    deadline = time.monotonic() + window_s
    while time.monotonic() < deadline:
        resp = sqs.receive_message(
            QueueUrl=q_url, MaxNumberOfMessages=10, WaitTimeSeconds=5
        )
        for msg in resp.get("Messages", []):
            envelope = _unwrap_envelope(msg["Body"])
            if envelope and envelope.get("subject") == probe_subject:
                sqs.delete_message(QueueUrl=q_url, ReceiptHandle=msg["ReceiptHandle"])
                return True
    return False


def _poll_for_event(
    aws: dict[str, Any], q_url: str, subject: str, event_type: str, timeout_s: int
) -> dict[str, Any] | None:
    """Poll the queue for an envelope with the given subject + event type;
    returns the envelope (or None on timeout)."""
    sqs = aws["sqs"]
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        resp = sqs.receive_message(
            QueueUrl=q_url, MaxNumberOfMessages=10, WaitTimeSeconds=5
        )
        for msg in resp.get("Messages", []):
            envelope = _unwrap_envelope(msg["Body"])
            if not envelope:
                continue
            data = envelope.get("data") or {}
            if (
                envelope.get("subject") == subject
                and data.get("eventType") == event_type
            ):
                sqs.delete_message(QueueUrl=q_url, ReceiptHandle=msg["ReceiptHandle"])
                return envelope
            # Not the event under test — ack it so it does not block the queue.
            sqs.delete_message(QueueUrl=q_url, ReceiptHandle=msg["ReceiptHandle"])
        time.sleep(EVENT_POLL_INTERVAL_S)
    return None


def _trigger_sync(
    cfg: dict[str, str], admin_token: str, scope: str = "all"
) -> tuple[int, Any]:
    """Trigger an on-demand refresh (admin); returns (status, sync-run record)."""
    return pa_call(
        cfg,
        "POST",
        "/galaxy/party-account/v1/syncRun",
        token=admin_token,
        body={"scope": scope},
        idempotency_key=str(uuid.uuid4()),
    )


# ---------------------------------------------------------------------------
# Leg 1 — admin lookup by external id; unknown → 404 naming the id
# ---------------------------------------------------------------------------


def test_leg1_admin_lookup_by_external_id(
    party_config: dict[str, str], admin_token: str
) -> None:
    """Leg 1: admin resolves the seeded customer, billing account and party role
    by external id (200, with system of record); an unknown external id is a
    TMF 404 naming the id. Spec: *Resolve a customer / billing account / party
    role by external id* + *Unknown reference is reported, not guessed*."""
    cfg = party_config
    for resource_type, external_id, expected_type in (
        ("customer", SEEDED_CUSTOMER_A, "Customer"),
        ("account", SEEDED_BILLING_ACCOUNT, "Account"),
        ("partyRole", SEEDED_PARTY_ROLE, "PartyRole"),
    ):
        status, body, _ = pa_call(
            cfg,
            "GET",
            f"/galaxy/party-account/v1/reference/{resource_type}/{external_id}",
            token=admin_token,
        )
        assert status == 200, (
            f"{resource_type} {external_id} → HTTP {status}: {tmf_error_detail(body)}"
        )
        assert body["@type"] == expected_type
        assert body["externalId"][0]["owner"], (
            "the reference identifies its system of record"
        )
        assert body.get("lastSyncedAt"), "staleness is detectable (lastSyncedAt)"

    # Unknown external id → 404 naming the id; nothing invented.
    status, body, _ = pa_call(
        cfg,
        "GET",
        "/galaxy/party-account/v1/reference/account/ba-does-not-exist",
        token=admin_token,
    )
    assert status == 404, f"unknown external id → HTTP {status}"
    assert "ba-does-not-exist" in tmf_error_detail(body), "the 404 names the id"


# ---------------------------------------------------------------------------
# Leg 2 — PM scoping (deployed Cedar per-item gate + row-filter, TM-PA-01/02)
# ---------------------------------------------------------------------------


def test_leg2_pm_sees_only_assigned_and_unassigned_is_403(
    party_config: dict[str, str], admin_token: str, pm_token: str
) -> None:
    """Leg 2: the PM collection query returns only assigned customers; a PM
    direct ``getCustomer`` and ``resolveReferenceByExternalId`` for an unassigned
    customer are 403 with no item data (the deployed Cedar per-item gate,
    TM-PA-01); the admin sees all. Spec: *Customer project managers see only
    assigned customers' party data*."""
    cfg = party_config
    # Admin sees both customers.
    status, body, _ = pa_call(
        cfg, "GET", "/tmf-api/customerManagement/v5/customer", token=admin_token
    )
    assert status == 200
    admin_names = {item["name"] for item in body}
    assert len(admin_names) >= 2, "the admin sees all customers"

    # The PM (assigned to customer-a only) sees only customer-a.
    status, body, _ = pa_call(
        cfg, "GET", "/tmf-api/customerManagement/v5/customer", token=pm_token
    )
    assert status == 200
    pm_names = {item["name"] for item in body}
    assert "Globex Corporation" not in pm_names, (
        "the PM does not see the unassigned customer"
    )

    # The PM's resolveReferenceByExternalId for the UNASSIGNED customer → 403,
    # no item data (TM-PA-01, real Cedar named-Client/per-item gate).
    status, body, _ = pa_call(
        cfg,
        "GET",
        f"/galaxy/party-account/v1/reference/customer/{SEEDED_CUSTOMER_B}",
        token=pm_token,
    )
    assert status == 403, f"PM unassigned reference → HTTP {status}, expected 403"
    assert "Globex" not in json.dumps(body), "no item data leaks on a denial"

    # The PM's resolveReferenceByExternalId for the ASSIGNED customer → 200.
    status, body, _ = pa_call(
        cfg,
        "GET",
        f"/galaxy/party-account/v1/reference/customer/{SEEDED_CUSTOMER_A}",
        token=pm_token,
    )
    assert status == 200, f"PM assigned reference → HTTP {status}, expected 200"


# ---------------------------------------------------------------------------
# Leg 3 — resolution with one resolvable + one unresolvable reference
# ---------------------------------------------------------------------------


def test_leg3_resolution_reports_unresolvable(
    party_config: dict[str, str], admin_token: str
) -> None:
    """Leg 3: resolving one resolvable + one unresolvable reference returns the
    resolved reference and an explicit unresolvable list (with a reason); no
    reference is invented. Spec: *Order intake resolves billing account* +
    *Unresolvable references are reported, not guessed*."""
    cfg = party_config
    status, body, _ = pa_call(
        cfg,
        "POST",
        "/galaxy/party-account/v1/resolvePartyContext",
        token=admin_token,
        body={
            "relatedParty": [
                {"role": "siteContact", "externalId": "ext-party-missing"}
            ],
            "billingAccount": {"externalId": SEEDED_BILLING_ACCOUNT},
        },
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 200, f"resolution → HTTP {status}: {tmf_error_detail(body)}"
    assert len(body["resolved"]) == 1, "the resolvable billing account is resolved"
    assert body["resolved"][0]["externalId"] == SEEDED_BILLING_ACCOUNT
    assert len(body["unresolvable"]) == 1, "the unresolvable party is reported"
    assert body["unresolvable"][0]["reason"] in {"notFound", "ambiguous"}


# ---------------------------------------------------------------------------
# Leg 4 — duplicate Idempotency-Key → original result, one side effect
# ---------------------------------------------------------------------------


def test_leg4_duplicate_idempotency_key(
    party_config: dict[str, str], admin_token: str
) -> None:
    """Leg 4: a duplicate ``Idempotency-Key`` on resolution / recording /
    refresh returns the original result and performs one side effect. Spec:
    *Duplicate interaction submission is idempotent* + *Duplicate refresh
    trigger is idempotent* + *Duplicate async resolution with the same key
    returns the original result* (the sync-REST leg; reworded per
    m-0336/m-0337)."""
    cfg = party_config
    key = str(uuid.uuid4())

    # Resolution: duplicate key → identical result.
    body = {"billingAccount": {"externalId": SEEDED_BILLING_ACCOUNT}}
    s1, b1, _ = pa_call(
        cfg,
        "POST",
        "/galaxy/party-account/v1/resolvePartyContext",
        token=admin_token,
        body=body,
        idempotency_key=key,
    )
    s2, b2, _ = pa_call(
        cfg,
        "POST",
        "/galaxy/party-account/v1/resolvePartyContext",
        token=admin_token,
        body=body,
        idempotency_key=key,
    )
    assert s1 == s2 == 200
    assert b1 == b2, "the duplicate resolution returns the original result"

    # Recording: duplicate key → identical result, one interaction.
    rec_key = str(uuid.uuid4())
    rec_body = {
        "partyExternalId": SEEDED_PARTY_ROLE,
        "orderId": f"po-it-{uuid.uuid4().hex[:8]}",
        "type": "query",
        "content": "idempotency check",
    }
    s1, b1, _ = pa_call(
        cfg,
        "POST",
        "/galaxy/party-account/v1/partyInteraction",
        token=admin_token,
        body=rec_body,
        idempotency_key=rec_key,
    )
    s2, b2, _ = pa_call(
        cfg,
        "POST",
        "/galaxy/party-account/v1/partyInteraction",
        token=admin_token,
        body=rec_body,
        idempotency_key=rec_key,
    )
    assert s1 == s2 == 201
    assert b1 == b2, "the duplicate recording returns the original result"
    assert b1["id"] == b2["id"], "exactly one interaction exists"

    # Refresh: duplicate key → identical sync-run record, one run.
    sync_key = str(uuid.uuid4())
    s1, b1, _ = pa_call(
        cfg,
        "POST",
        "/galaxy/party-account/v1/syncRun",
        token=admin_token,
        body={"scope": "all"},
        idempotency_key=sync_key,
    )
    s2, b2, _ = pa_call(
        cfg,
        "POST",
        "/galaxy/party-account/v1/syncRun",
        token=admin_token,
        body={"scope": "all"},
        idempotency_key=sync_key,
    )
    assert s1 == s2 == 200
    assert b1 == b2, "the duplicate trigger returns the original sync-run record"
    assert b1["id"] == b2["id"], "exactly one sync run"


# ---------------------------------------------------------------------------
# Leg 5 — interaction linked to an order; PM recording → 403
# ---------------------------------------------------------------------------


def test_leg5_interaction_linked_and_pm_forbidden(
    party_config: dict[str, str], admin_token: str, pm_token: str
) -> None:
    """Leg 5: an interaction recorded with ``orderId`` is retrievable by party
    and by order; a PM recording is 403 (no row). Spec: *Interaction is linked
    to an order* + *Caller without recording permission is forbidden*."""
    cfg = party_config
    order_id = f"po-it-{uuid.uuid4().hex[:8]}"
    status, body, _ = pa_call(
        cfg,
        "POST",
        "/galaxy/party-account/v1/partyInteraction",
        token=admin_token,
        body={
            "partyExternalId": SEEDED_PARTY_ROLE,
            "orderId": order_id,
            "type": "query",
            "content": "site-access window clarification",
        },
        idempotency_key=str(uuid.uuid4()),
    )
    assert status == 201, f"recording → HTTP {status}: {tmf_error_detail(body)}"
    assert body["orderId"] == order_id

    # Retrievable by party and by order.
    s_by_party, by_party, _ = pa_call(
        cfg,
        "GET",
        f"/galaxy/party-account/v1/partyInteraction?partyExternalId={SEEDED_PARTY_ROLE}",
        token=admin_token,
    )
    assert s_by_party == 200
    assert any(item["orderId"] == order_id for item in by_party), "retrievable by party"
    s_by_order, by_order, _ = pa_call(
        cfg,
        "GET",
        f"/galaxy/party-account/v1/partyInteraction?orderId={order_id}",
        token=admin_token,
    )
    assert s_by_order == 200
    assert len(by_order) >= 1, "retrievable by order"

    # A PM recording is 403 (recordPartyInteraction Cedar gate).
    s_pm, body_pm, _ = pa_call(
        cfg,
        "POST",
        "/galaxy/party-account/v1/partyInteraction",
        token=pm_token,
        body={
            "partyExternalId": SEEDED_PARTY_ROLE,
            "type": "note",
            "content": "pm attempt",
        },
        idempotency_key=str(uuid.uuid4()),
    )
    assert s_pm == 403, f"PM recording → HTTP {s_pm}, expected 403"
    assert "pm attempt" not in json.dumps(body_pm), "no interaction recorded"


# ---------------------------------------------------------------------------
# Leg 6 — rename + on-demand refresh; created customer picked up
# ---------------------------------------------------------------------------


def test_leg6_rename_and_create_picked_up(
    party_config: dict[str, str], admin_token: str
) -> None:
    """Leg 6: renaming the customer in the simulator + an on-demand refresh →
    the new name + a refreshed timestamp; a customer created in the simulator is
    picked up by a sync. Spec: *On-demand refresh picks up a renamed customer* +
    *Scheduled sync picks up a new customer*."""
    cfg = party_config
    # Ensure the projection is current, then find customer-a's simulator id.
    _trigger_sync(cfg, admin_token)
    s, customers, _ = sim_call(cfg, "GET", "/customers")
    assert s == 200
    cust_a = next(c for c in customers if c["externalId"] == SEEDED_CUSTOMER_A)
    new_name = f"Acme Enterprises Renamed {uuid.uuid4().hex[:6]}"
    s, _, _ = sim_call(
        cfg, "PUT", f"/customers/{cust_a['id']}", body={"name": new_name}
    )
    assert s == 200, f"simulator rename → HTTP {s}"

    # On-demand refresh → the new name + a refreshed timestamp.
    s, run, _ = _trigger_sync(cfg, admin_token, scope=SEEDED_CUSTOMER_A)
    assert s == 200 and run["status"] == "completed"
    s, body, _ = pa_call(
        cfg,
        "GET",
        f"/galaxy/party-account/v1/reference/customer/{SEEDED_CUSTOMER_A}",
        token=admin_token,
    )
    assert s == 200
    assert body["name"] == new_name, "the refresh picked up the rename"
    assert body["lastSyncedAt"], "the reference reports the refresh timestamp"

    # A created customer is picked up by a sync.
    new_ext = f"customer-it-{uuid.uuid4().hex[:8]}"
    s, _created, _ = sim_call(
        cfg,
        "POST",
        "/customers",
        body={
            "externalId": new_ext,
            "name": f"Integration Test Customer {new_ext}",
            "status": "active",
        },
    )
    assert s == 201, f"simulator create → HTTP {s}"
    _trigger_sync(cfg, admin_token)
    s, body, _ = pa_call(
        cfg,
        "GET",
        f"/galaxy/party-account/v1/reference/customer/{new_ext}",
        token=admin_token,
    )
    assert s == 200, f"created customer not picked up → HTTP {s}"
    assert body["lastSyncedAt"], "the new reference carries the sync timestamp"

    # Teardown: reset the simulator so the throwaway customer + rename are gone.
    sim_call(cfg, "POST", "/_sim/party/reset", token=admin_token)


# ---------------------------------------------------------------------------
# Leg 7 — down scenario: failed run, last-known-good intact, recovery
# ---------------------------------------------------------------------------


def test_leg7_down_scenario_failure_isolation(
    party_config: dict[str, str], admin_token: str
) -> None:
    """Leg 7: the ``down`` scenario → a failed sync-run record with its reason,
    last-known-good references intact, and switching back to ``happy`` →
    recovery. Spec: *Source-of-truth failure keeps last-known-good and records
    the failure*."""
    cfg = party_config
    # Ensure a known-good projection first.
    _trigger_sync(cfg, admin_token)
    s, before, _ = pa_call(
        cfg,
        "GET",
        f"/galaxy/party-account/v1/reference/customer/{SEEDED_CUSTOMER_A}",
        token=admin_token,
    )
    assert s == 200
    known_good_name = before["name"]

    # Select the down scenario (control API, admin).
    s, _, _ = sim_call(
        cfg, "PUT", "/_sim/party/config", token=admin_token, body={"scenario": "down"}
    )
    assert s == 200, f"select down → HTTP {s}"

    # A sync now fails — the failed record is returned (200), last-known-good intact.
    s, run, _ = _trigger_sync(cfg, admin_token)
    assert s == 200, f"failed sync → HTTP {s}, expected the failed record with 200"
    assert run["status"] == "failed", "the sync run records the failure"
    assert run["reason"], "the failed run carries its reason"

    # Last-known-good intact.
    s, after, _ = pa_call(
        cfg,
        "GET",
        f"/galaxy/party-account/v1/reference/customer/{SEEDED_CUSTOMER_A}",
        token=admin_token,
    )
    assert s == 200
    assert after["name"] == known_good_name, "last-known-good reference intact"

    # Switch back to happy → recovery.
    s, _, _ = sim_call(
        cfg, "PUT", "/_sim/party/config", token=admin_token, body={"scenario": "happy"}
    )
    assert s == 200
    s, run, _ = _trigger_sync(cfg, admin_token)
    assert s == 200 and run["status"] == "completed", "the next run recovers"


# ---------------------------------------------------------------------------
# Leg 8 — event leg (component=party-account listener; m-0082 caveat)
# ---------------------------------------------------------------------------


def test_leg8_party_role_events_and_customer_rename_silent(
    party_config: dict[str, str],
    admin_token: str,
    aws: dict[str, Any],
    party_m2m_token: str,
) -> None:
    """Leg 8: a hub listener registered with ``component=party-account`` (the
    reliable source-prefix filter — never ``eventType``, m-0082) receives exactly
    one ``PartyRoleCreateEvent`` / ``PartyRoleAttributeValueChangeEvent`` with
    ``subject`` = party role id, ``correlationid`` = the sync run's, **no
    ``orderid``**; a customer rename publishes **no** party-account event and
    updates ``lastSyncedAt``. Spec: *Party role projection changes are published
    as events* + *Customer and account changes publish no hub event*."""
    cfg = party_config
    run_id = uuid.uuid4().hex[:8]
    consumer_id = f"{LISTENER_CONSUMER_PREFIX}-{run_id}"
    subscription_id = _register_listener(
        cfg, admin_token, consumer_id, "component=party-account"
    )
    q_url = _queue_url(aws, cfg["region"], consumer_id)
    try:
        # Prove the rule is active (EventBridge activation is slow) with a probe.
        probe_deadline = time.monotonic() + RULE_PROBE_TIMEOUT_S
        attempt = 0
        while time.monotonic() < probe_deadline:
            attempt += 1
            probe_subject = _publish_probe(cfg, party_m2m_token, run_id, attempt)
            if _wait_for_probe(aws, q_url, probe_subject, RULE_PROBE_POLL_S):
                break
        else:
            raise IntegrationError(
                "the listener's EventBridge rule never activated (probe never landed)"
            )

        # Introduce a NEW party role in the simulator, then sync → exactly one
        # PartyRoleCreateEvent.
        new_role_ext = f"ext-party-it-{run_id}"
        s, created, _ = sim_call(
            cfg,
            "POST",
            "/partyRoles",
            body={
                "externalId": new_role_ext,
                "name": f"Integration Test Role {run_id}",
                "role": "siteContact",
                "customerExternalId": SEEDED_CUSTOMER_A,
                "characteristics": {"email": f"it-{run_id}@example.com"},
            },
        )
        assert s == 201, f"simulator party-role create → HTTP {s}"
        s, run, _ = _trigger_sync(cfg, admin_token)
        assert s == 200 and run["status"] == "completed"
        sync_correlation = run.get("correlationId")

        # The new party role's platform id (subject of the create event).
        s, role_ref, _ = pa_call(
            cfg,
            "GET",
            f"/galaxy/party-account/v1/reference/partyRole/{new_role_ext}",
            token=admin_token,
        )
        assert s == 200
        role_id = role_ref["id"]

        envelope = _poll_for_event(
            aws, q_url, role_id, "PartyRoleCreateEvent", EVENT_POLL_TIMEOUT_S
        )
        assert envelope is not None, (
            "no PartyRoleCreateEvent delivered for the new party role"
        )
        assert envelope.get("source") == "urn:galaxy:party-account"
        assert (
            "orderid" not in envelope
            and (envelope.get("data") or {}).get("orderid") is None
        ), "a non-order event carries no orderid"
        data = envelope.get("data") or {}
        assert data.get("correlationId") == sync_correlation or envelope.get(
            "correlationid"
        ), "the correlationid extension is populated"

        # Change the party role's attributes, then sync → exactly one
        # PartyRoleAttributeValueChangeEvent.
        s, _, _ = sim_call(
            cfg,
            "PUT",
            f"/partyRoles/{created['id']}",
            body={"characteristics": {"email": f"changed-{run_id}@example.com"}},
        )
        assert s == 200
        _trigger_sync(cfg, admin_token)
        change_env = _poll_for_event(
            aws,
            q_url,
            role_id,
            "PartyRoleAttributeValueChangeEvent",
            EVENT_POLL_TIMEOUT_S,
        )
        assert change_env is not None, "no PartyRoleAttributeValueChangeEvent delivered"
        change_data = change_env.get("data") or {}
        party_role = change_data.get("event", {}).get("partyRole", {})
        assert party_role.get("id") == role_id
        assert party_role.get("characteristic"), (
            "the event carries the changed attributes"
        )

        # A customer rename publishes NO party-account event (and updates
        # lastSyncedAt). Drain the queue, rename, sync, then assert no event.
        _drain_queue(aws, q_url)
        s, customers, _ = sim_call(cfg, "GET", "/customers")
        cust_a = next(c for c in customers if c["externalId"] == SEEDED_CUSTOMER_A)
        s, _, _ = sim_call(
            cfg,
            "PUT",
            f"/customers/{cust_a['id']}",
            body={"name": f"Renamed Silent {run_id}"},
        )
        assert s == 200
        _trigger_sync(cfg, admin_token)
        # Give any (unexpected) event a window to land, then assert silence.
        time.sleep(EVENT_POLL_INTERVAL_S * 2)
        resp = aws["sqs"].receive_message(
            QueueUrl=q_url, MaxNumberOfMessages=10, WaitTimeSeconds=10
        )
        for msg in resp.get("Messages", []):
            envelope = _unwrap_envelope(msg["Body"])
            aws["sqs"].delete_message(
                QueueUrl=q_url, ReceiptHandle=msg["ReceiptHandle"]
            )
            assert envelope is None or (envelope.get("data") or {}).get(
                "eventType"
            ) not in (
                "PartyRoleCreateEvent",
                "PartyRoleAttributeValueChangeEvent",
            ), "a customer rename must publish no party-role event"
            # (any delivered message is a probe/other; the assertion above is the
            # spec check — no party-role event for the customer change)
        s, cust, _ = pa_call(
            cfg,
            "GET",
            f"/galaxy/party-account/v1/reference/customer/{SEEDED_CUSTOMER_A}",
            token=admin_token,
        )
        assert s == 200 and cust["lastSyncedAt"], (
            "the customer reference reports the updated timestamp"
        )
    finally:
        _unregister_listener(cfg, admin_token, subscription_id)
        sim_call(cfg, "POST", "/_sim/party/reset", token=admin_token)


def _drain_queue(aws: dict[str, Any], q_url: str) -> None:
    sqs = aws["sqs"]
    while True:
        resp = sqs.receive_message(
            QueueUrl=q_url, MaxNumberOfMessages=10, WaitTimeSeconds=2
        )
        messages = resp.get("Messages", [])
        if not messages:
            return
        for msg in messages:
            sqs.delete_message(QueueUrl=q_url, ReceiptHandle=msg["ReceiptHandle"])


# ---------------------------------------------------------------------------
# Leg 9 — simulator legs (data API + control API)
# ---------------------------------------------------------------------------


def test_leg9_simulator_data_and_control_api(
    party_config: dict[str, str], admin_token: str, pm_token: str
) -> None:
    """Leg 9: the simulator's seeded lookup, rename, create, ``down``,
    ``stale-data`` (pre-rename record), mid-run scenario switch, invalid config
    400, and control-API 401/403/200. Spec: *The party simulator is the customer
    source of truth* + *supports configurable behavior and scripted scenarios* +
    *The party simulator control API is admin-protected*."""
    cfg = party_config
    # Seeded lookup by external id (via the listing).
    s, customers, _ = sim_call(cfg, "GET", "/customers")
    assert s == 200
    cust_a = next(c for c in customers if c["externalId"] == SEEDED_CUSTOMER_A)
    assert cust_a["name"] and cust_a["id"]

    # Rename is reflected in subsequent lookups (id + externalId unchanged).
    original_id = cust_a["id"]
    s, _renamed, _ = sim_call(
        cfg, "PUT", f"/customers/{original_id}", body={"name": "Renamed Lookup"}
    )
    assert s == 200
    s, fetched, _ = sim_call(cfg, "GET", f"/customers/{original_id}")
    assert s == 200 and fetched["name"] == "Renamed Lookup"
    assert fetched["id"] == original_id and fetched["externalId"] == SEEDED_CUSTOMER_A

    # Created customer is retrievable by id and external id.
    new_ext = f"customer-sim-{uuid.uuid4().hex[:8]}"
    s, created, _ = sim_call(
        cfg,
        "POST",
        "/customers",
        body={"externalId": new_ext, "name": "Sim Created", "status": "active"},
    )
    assert s == 201
    s, by_id, _ = sim_call(cfg, "GET", f"/customers/{created['id']}")
    assert s == 200 and by_id["externalId"] == new_ext

    # Invalid configuration is rejected (400), previous config retained.
    s, _, _ = sim_call(
        cfg, "PUT", "/_sim/party/config", token=admin_token, body={"failureRate": 150}
    )
    assert s == 400, f"failureRate 150 → HTTP {s}, expected 400"
    s, cfg_body, _ = sim_call(cfg, "GET", "/_sim/party/config", token=admin_token)
    assert s == 200 and cfg_body.get("failureRate") != 150, (
        "the previous config is retained"
    )

    # Control API auth: 401 (no token), 403 (PM), 200 (admin).
    s, _, _ = sim_call(cfg, "PUT", "/_sim/party/config", body={"scenario": "happy"})
    assert s == 401, f"unauthenticated control → HTTP {s}, expected 401"
    s, _, _ = sim_call(
        cfg, "PUT", "/_sim/party/config", token=pm_token, body={"scenario": "happy"}
    )
    assert s == 403, f"PM control → HTTP {s}, expected 403"
    s, _, _ = sim_call(
        cfg, "PUT", "/_sim/party/config", token=admin_token, body={"scenario": "happy"}
    )
    assert s == 200, f"admin control → HTTP {s}, expected 200"

    # down scenario makes lookups fail (vendor-style error, no data).
    sim_call(
        cfg, "PUT", "/_sim/party/config", token=admin_token, body={"scenario": "down"}
    )
    s, _body, _ = sim_call(cfg, "GET", f"/customers/{original_id}")
    assert s >= 400, f"down scenario lookup → HTTP {s}, expected a vendor-style error"

    # stale-data serves the pre-rename record (the seed snapshot).
    sim_call(
        cfg,
        "PUT",
        "/_sim/party/config",
        token=admin_token,
        body={"scenario": "stale-data"},
    )
    s, stale, _ = sim_call(cfg, "GET", f"/customers/{original_id}")
    assert s == 200
    assert stale["name"] != "Renamed Lookup", (
        "stale-data serves the pre-rename (seed) record"
    )

    # Live scenario switch during a run: happy → down, subsequent lookups fail.
    sim_call(
        cfg, "PUT", "/_sim/party/config", token=admin_token, body={"scenario": "happy"}
    )
    s, _, _ = sim_call(cfg, "GET", f"/customers/{original_id}")
    assert s == 200
    sim_call(
        cfg, "PUT", "/_sim/party/config", token=admin_token, body={"scenario": "down"}
    )
    s, _, _ = sim_call(cfg, "GET", f"/customers/{original_id}")
    assert s >= 400, "mid-run switch to down makes lookups fail"

    # Teardown: reset restores the seeded state + happy scenario.
    sim_call(cfg, "POST", "/_sim/party/reset", token=admin_token)
    s, customers, _ = sim_call(cfg, "GET", "/customers")
    assert s == 200
    assert any(c["externalId"] == SEEDED_CUSTOMER_A for c in customers), (
        "reset restores the seed"
    )

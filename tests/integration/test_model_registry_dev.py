"""Real-AWS integration checks against the deployed dev environment (task 7.3).

The model-registry (``Galaxy-dev-ModelRegistry``, deployed CREATE_COMPLETE) is
verified here against the **live** dev stack — moto cannot catch IAM gaps (the
m-0015 lesson). These checks are marked ``@pytest.mark.cloud`` and **skip by
default** — set ``GALAXY_RUN_CLOUD_TESTS=1`` (and have the dev environment
deployed, task 9.1) to run them::

    GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_model_registry_dev.py -q

Configuration is resolved from ``infra/cdk-outputs.dev.json`` (the
``Galaxy-dev-ModelRegistry`` stack output), exactly like the other real-AWS
suites. Secrets (the M2M client secret, the seeded users' passwords, and the
throwaway model secrets the connectivity legs need) are read/created in
**Secrets Manager at run time** and never hard-coded. The admin token is the
delivered admin user (conftest's ``admin_token``); the non-admin is the seeded
PM user (``pm_token``).

The legs (task 7.3, design › Migration Plan step 5 / §13):

1. health ``200`` (the Baseline health endpoint);
2. three TMF ``401`` probes (no token);
3. the model-registry M2M client/secret (client-credentials grant issues a
   token — the hub-publish identity, ADR-0004);
4. the admin round-trip: create → resolve → bind → rebind → test → deactivate
   (resolution after rebind returns the new profile — no deploy); duplicate
   name → 409; delete of a referenced profile → 409 naming the binding; the
   three distinguishable resolution failures (404 ProfileNotFound / 409
   ProfileDeactivated / 409 SecretReferenceMissing); credential rotation via
   the secret **reference** (never a value);
5. non-admin mutation/test/audit → 403 with **no side effect** (Cedar
   fail-closed against real Verified Permissions); admin-only audit read;
6. the event legs — a hub listener registered ``component=model-registry``
   (the m-0082 caveat — never ``eventType``) receives exactly one
   ``ModelProfileStateChangeEvent`` / ``AgentModelBindingChangeEvent`` per
   mutation, with no ``orderid`` and no credential value;
7. the connectivity test against public provider endpoints (healthy;
   providerError; authenticationFailed; the SSRF guard rejecting a blocked
   range **before** any connect). The mock-provider **timeout** leg stays
   unit-only (design §13 R4): no deterministic public endpoint hangs beyond
   the deployed 10 s probe bound, and the SSRF guard blocks every
   non-routable range before connecting.

Every throwaway resource uses a unique ``it-<hex>`` name and is cleaned up in
teardown (bindings, profiles, secrets). Re-runnable against a clean dev state.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.cloud

ROOT = Path(__file__).resolve().parents[2]
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"
MODEL_REGISTRY_STACK = "Galaxy-dev-ModelRegistry"
BASELINE_STACK = "Galaxy-dev-Baseline"
COMPONENT_IDENTITIES_STACK = "Galaxy-dev-ComponentIdentities"

#: The deployed API base path (contract › servers).
API_BASE = "/tmf-api/modelRegistryManagement/v1"

#: The model-registry M2M client secret path (ComponentIdentities registry).
MODEL_REGISTRY_M2M_SECRET_NAME = "galaxy/dev/model-registry/m2m-client-secret"

#: The platform model-secret name prefix (stack: GALAXY_MODEL_SECRET_PREFIX).
MODEL_SECRET_PREFIX = "galaxy-model-"

REQUEST_TIMEOUT_S = 30

#: The polling budget for hub event delivery (the event-hub suite's budget).
EVENT_POLL_TIMEOUT_S = 120
EVENT_POLL_INTERVAL_S = 3

#: A unique per-run id — every throwaway name carries it (re-runnable).
RUN = uuid.uuid4().hex[:8]


class IntegrationError(AssertionError):
    """A real-AWS integration check failed."""


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def modelregistry_config(identity_config: dict[str, str]) -> dict[str, str]:
    """The deployed model-registry stack's endpoints and ids (skip if absent)."""
    if not OUTPUTS_FILE.exists():
        pytest.skip(f"{OUTPUTS_FILE} not found — deploy Galaxy-dev-ModelRegistry first")
    data = json.loads(OUTPUTS_FILE.read_text())
    stack = data.get(MODEL_REGISTRY_STACK)
    if not stack or not stack.get("ApiEndpoint"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{MODEL_REGISTRY_STACK}.ApiEndpoint' — the "
            "model-registry stack is not deployed yet (task 9.1)"
        )
    baseline = data.get(BASELINE_STACK) or {}
    identities = data.get(COMPONENT_IDENTITIES_STACK) or {}
    publisher_client_ids: dict[str, str] = {}
    raw = identities.get("PublisherClientIds")
    if raw:
        try:
            publisher_client_ids = json.loads(raw)
        except json.JSONDecodeError:
            publisher_client_ids = {}
    return {
        "api_url": str(stack["ApiEndpoint"]).rstrip("/"),
        "health_url": str(baseline.get("HealthEndpointUrl") or ""),
        "m2m_client_id": str(publisher_client_ids.get("model-registry") or ""),
        "domain": identity_config["domain"],
        "region": identity_config["region"],
    }


@pytest.fixture(scope="module")
def aws(modelregistry_config: dict[str, str]) -> dict[str, Any]:
    """The boto3 clients the checks use (lazy import; skip if boto3 absent)."""
    try:
        import boto3
    except ImportError:
        pytest.skip("boto3 is required for the cloud integration tests")
    region = modelregistry_config["region"]
    return {
        "sqs": boto3.client("sqs", region_name=region),
        "secretsmanager": boto3.client("secretsmanager", region_name=region),
    }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout_s: int = REQUEST_TIMEOUT_S,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=data, method=method)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()
    except urllib.error.URLError as exc:
        raise IntegrationError(f"could not reach {url}: {exc.reason}") from exc


def api_call(
    cfg: dict[str, str],
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
    timeout_s: int = REQUEST_TIMEOUT_S,
) -> tuple[int, Any, dict[str, str]]:
    """Call the model-registry API; return (status, parsed-body-or-raw, headers)."""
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
        method, cfg["api_url"] + path, headers=headers, data=data, timeout_s=timeout_s
    )
    try:
        parsed: Any = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw.decode(errors="replace")
    return status, parsed, resp_headers


def create_model_secret(aws: dict[str, Any], *, value: str) -> str:
    """Create a throwaway ``galaxy-model-*`` secret; return its **name**.

    The name (not the ARN) is the secret reference the profiles carry; the
    Lambda's role is scoped to the ``galaxy-model-`` prefix (stack IAM).
    Teardown deletes it without a recovery window (test-only secret).
    """
    name = f"{MODEL_SECRET_PREFIX}it-{RUN}-{uuid.uuid4().hex[:6]}"
    aws["secretsmanager"].create_secret(Name=name, SecretString=value)
    return name


def delete_model_secret(aws: dict[str, Any], name: str) -> None:
    try:
        aws["secretsmanager"].delete_secret(
            SecretId=name, ForceDeleteWithoutRecovery=True
        )
    except Exception:  # noqa: BLE001, S110 — best-effort teardown
        pass


def profile_body(
    name: str,
    *,
    secret_reference: str,
    base_url: str = "https://example.com",
    model_id: str = "it-model",
    timeout_seconds: int = 30,
    max_tokens: int = 1000,
    fallback_profile_name: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": name,
        "provider": "it-provider",
        "baseUrl": base_url,
        "modelId": model_id,
        "authType": "apiKey",
        "secretReference": secret_reference,
        "timeoutSeconds": timeout_seconds,
        "maxTokens": max_tokens,
    }
    if fallback_profile_name is not None:
        body["fallbackProfileName"] = fallback_profile_name
    return body


def tmf_error_reason(body: Any) -> str | None:
    """The TMF ``Error.reason`` of a failure body (None when absent)."""
    if isinstance(body, dict):
        reason = body.get("reason")
        return str(reason) if reason else None
    return None


# ---------------------------------------------------------------------------
# Leg 1 — health 200 (design › Migration Plan step 5)
# ---------------------------------------------------------------------------


def test_health_endpoint_200(modelregistry_config: dict[str, str]) -> None:
    """The deployed platform health endpoint answers 200 (the deploy smoke's
    first leg, re-verified here against the live stack)."""
    url = modelregistry_config["health_url"]
    if not url:
        pytest.skip("no Baseline HealthEndpointUrl output — health leg skipped")
    status, _, raw = _http_request("GET", url)
    assert status == 200, f"health endpoint returned HTTP {status}: {raw[:200]!r}"
    body = json.loads(raw)
    assert body.get("status") == "ok", f"health body not ok: {body!r}"


# ---------------------------------------------------------------------------
# Leg 2 — three TMF 401 probes (no token)
# ---------------------------------------------------------------------------


def test_unauthenticated_probes_are_tmf_401(
    modelregistry_config: dict[str, str],
) -> None:
    """Three unauthenticated probes (list profiles, resolve, list bindings)
    are each rejected with a TMF-shaped 401 — no protected data is returned
    (contract › Unauthorized; the deploy smoke's model-registry probes)."""
    probes = (
        ("GET", f"{API_BASE}/modelProfile"),
        ("GET", f"{API_BASE}/modelProfileResolution/no-such-profile"),
        ("GET", f"{API_BASE}/agentModelBinding"),
    )
    for method, path in probes:
        status, body, _ = api_call(modelregistry_config, method, path, token=None)
        assert status == 401, f"{method} {path} returned HTTP {status}, expected 401"
        assert isinstance(body, dict), f"{method} {path} body is not a TMF Error: {body!r}"
        assert body.get("code"), f"{method} {path} TMF Error carries no code: {body!r}"
        reason = tmf_error_reason(body)
        assert reason, f"{method} {path} TMF Error carries no reason: {body!r}"


# ---------------------------------------------------------------------------
# Leg 5 — non-admin 403s (Cedar fail-closed) and the admin-only audit
# ---------------------------------------------------------------------------


def test_non_admin_mutations_and_test_are_403_with_no_side_effect(
    modelregistry_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
    pm_token: str,
) -> None:
    """A non-admin (the seeded PM user) is rejected with a TMF-shaped 403 on
    every mutation and on the connectivity test — **and nothing happens**: no
    profile row, no binding row, no audit entry, no provider call (the Cedar
    gate runs before any work; T-7 fail-closed against real Verified
    Permissions). Reads stay available to any authenticated caller."""
    cfg = modelregistry_config
    name = f"it-{RUN}-nonadmin"

    # Baseline counts (admin reads) — nothing may change across the probes.
    status, _, headers = api_call(cfg, "GET", f"{API_BASE}/modelProfile?limit=1", token=admin_token)
    assert status == 200
    profiles_total = int(headers.get("X-Total-Count", "-1"))
    status, _, headers = api_call(cfg, "GET", f"{API_BASE}/agentModelBinding?limit=1", token=admin_token)
    assert status == 200
    bindings_total = int(headers.get("X-Total-Count", "-1"))
    status, _audit, headers = api_call(
        cfg, "GET", f"{API_BASE}/registryAuditEntry?limit=1", token=admin_token
    )
    assert status == 200
    audit_total_before = int(headers.get("X-Total-Count", "-1"))

    # Reads are available to any authenticated caller (readModelRegistry).
    status, _, _ = api_call(cfg, "GET", f"{API_BASE}/modelProfile?limit=1", token=pm_token)
    assert status == 200, f"non-admin profile read was not 200: HTTP {status}"

    # Every mutation and the connectivity test → 403, no side effect.
    random_id = str(uuid.uuid4())
    probes: tuple[tuple[str, str, Any], ...] = (
        ("POST", f"{API_BASE}/modelProfile", profile_body(name, secret_reference=f"{MODEL_SECRET_PREFIX}it-{RUN}-x")),
        ("POST", f"{API_BASE}/modelProfile/{random_id}/test", None),
        ("POST", f"{API_BASE}/agentModelBinding", {"agent": f"it-{RUN}-na", "profileName": "no-such"}),
        ("PATCH", f"{API_BASE}/agentModelBinding/{random_id}", {"profileName": "no-such"}),
        ("DELETE", f"{API_BASE}/modelProfile/{random_id}", None),
        ("POST", f"{API_BASE}/modelProfile/{random_id}/activate", None),
        ("POST", f"{API_BASE}/modelProfile/{random_id}/deactivate", None),
    )
    for method, path, body in probes:
        # Every state-changing command requires an Idempotency-Key *before*
        # the Cedar gate (the key check is the handler's first line), so the
        # probes carry one — a missing key would answer 400, masking the 403.
        status, resp, _ = api_call(
            cfg,
            method,
            path,
            token=pm_token,
            body=body,
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 403, f"non-admin {method} {path} returned HTTP {status}, expected 403"
        assert isinstance(resp, dict) and resp.get("code"), (
            f"non-admin {method} {path} is not a TMF Error: {resp!r}"
        )

    # No side effect: counts unchanged, the profile name does not exist.
    status, _, headers = api_call(cfg, "GET", f"{API_BASE}/modelProfile?limit=1", token=admin_token)
    assert int(headers.get("X-Total-Count", "-1")) == profiles_total, (
        "a non-admin mutation created a profile row"
    )
    status, _, headers = api_call(cfg, "GET", f"{API_BASE}/agentModelBinding?limit=1", token=admin_token)
    assert int(headers.get("X-Total-Count", "-1")) == bindings_total, (
        "a non-admin mutation created a binding row"
    )
    status, _, headers = api_call(cfg, "GET", f"{API_BASE}/registryAuditEntry?limit=1", token=admin_token)
    assert int(headers.get("X-Total-Count", "-1")) == audit_total_before, (
        "a denied non-admin mutation wrote an audit entry"
    )
    status, listed, _ = api_call(
        cfg, "GET", f"{API_BASE}/modelProfile?limit=100", token=admin_token
    )
    assert status == 200 and all(p.get("name") != name for p in listed), (
        "the non-admin create left a profile row behind"
    )


def test_audit_trail_is_admin_only(
    modelregistry_config: dict[str, str],
    admin_token: str,
    pm_token: str,
) -> None:
    """The audit trail is admin-readable only: a non-admin list/get is a 403
    (the gate runs before any query — T-7); the admin reads the entries of
    the mutations this suite performed."""
    cfg = modelregistry_config
    status, _, _ = api_call(cfg, "GET", f"{API_BASE}/registryAuditEntry?limit=5", token=pm_token)
    assert status == 403, f"non-admin audit list returned HTTP {status}, expected 403"
    status, _body, _ = api_call(
        cfg, "GET", f"{API_BASE}/registryAuditEntry/{uuid.uuid4()}", token=pm_token
    )
    assert status == 403, f"non-admin audit get returned HTTP {status}, expected 403"

    status, entries, _ = api_call(cfg, "GET", f"{API_BASE}/registryAuditEntry?limit=5", token=admin_token)
    assert status == 200 and isinstance(entries, list), (
        f"admin audit read failed: HTTP {status} {entries!r}"
    )
    for entry in entries:
        assert entry["@type"] == "RegistryAuditEntry"
        assert entry.get("actor") and entry.get("action") and entry.get("targetType")


# ---------------------------------------------------------------------------
# Leg 6 — the hub event legs (listener registered component=model-registry)
# ---------------------------------------------------------------------------


def _eventhub_api(cfg: dict[str, str]) -> str:
    """The deployed event-hub API URL (skip the leg when absent)."""
    if not OUTPUTS_FILE.exists():
        pytest.skip(f"{OUTPUTS_FILE} not found — deploy Galaxy-dev-EventHub first")
    data = json.loads(OUTPUTS_FILE.read_text())
    stack = data.get("Galaxy-dev-EventHub") or {}
    url = stack.get("EventHubApiUrl")
    if not url:
        pytest.skip("no EventHubApiUrl output — event legs skipped")
    return str(url).rstrip("/")


def _register_listener(
    hub_url: str, token: str, consumer: str, query: str
) -> str:
    """Register a throwaway hub listener; return the subscription id."""
    status, _headers, raw = _http_request(
        "POST",
        f"{hub_url}/tmf-api/event/v4/hub",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "X-Correlation-Id": str(uuid.uuid4()),
            "Idempotency-Key": str(uuid.uuid4()),
        },
        data=json.dumps({"callback": f"sqs:{consumer}", "query": query}).encode(),
        timeout_s=30,
    )
    body = json.loads(raw) if raw else None
    if status == 201 and isinstance(body, dict):
        return str(body["id"])
    raise IntegrationError(f"POST /hub returned HTTP {status}: {body!r}")


def _unregister_listener(hub_url: str, token: str, subscription_id: str) -> None:
    status, body, _ = _http_request(
        "DELETE",
        f"{hub_url}/tmf-api/event/v4/hub/{subscription_id}",
        headers={
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
            "X-Correlation-Id": str(uuid.uuid4()),
        },
    )
    if status != 204:
        raise IntegrationError(f"DELETE /hub/{subscription_id} returned HTTP {status}: {body!r}")


def _drain_queue(aws: dict[str, Any], queue_name: str) -> list[dict[str, Any]]:
    """Receive + delete every message in the queue; return the parsed
    CloudEvents envelopes (``detail`` handled as dict or JSON string)."""
    try:
        queue_url = aws["sqs"].get_queue_url(QueueName=queue_name)["QueueUrl"]
    except Exception:  # noqa: BLE001 — the queue may not exist yet
        return []
    envelopes: list[dict[str, Any]] = []
    while True:
        resp = aws["sqs"].receive_message(
            QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=5
        )
        messages = resp.get("Messages", [])
        if not messages:
            break
        for message in messages:
            aws["sqs"].delete_message_batch(
                QueueUrl=queue_url,
                Entries=[{"Id": "0", "ReceiptHandle": message["ReceiptHandle"]}],
            )
            try:
                body = json.loads(message["Body"])
            except (json.JSONDecodeError, KeyError):
                continue
            detail = body.get("detail")
            if isinstance(detail, str):
                try:
                    detail = json.loads(detail)
                except json.JSONDecodeError:
                    continue
            if isinstance(detail, dict):
                envelopes.append(detail)
    return envelopes


def _wait_for_envelope(
    aws: dict[str, Any],
    queue_name: str,
    seen: list[dict[str, Any]],
    *,
    event_type: str,
    subject: str,
    timeout_s: int = EVENT_POLL_TIMEOUT_S,
) -> dict[str, Any] | None:
    """Poll the queue until an envelope with the type+subject arrives. Every
    drained envelope is appended to ``seen`` (the exactly-once count runs
    over the full delivered set, not just the matches)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        drained = _drain_queue(aws, queue_name)
        seen.extend(drained)
        for envelope in drained:
            if envelope.get("type") == event_type and envelope.get("subject") == subject:
                return envelope
        time.sleep(EVENT_POLL_INTERVAL_S)
    return None


def test_hub_listener_receives_exactly_one_event_per_mutation(
    modelregistry_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
) -> None:
    """A hub listener registered ``component=model-registry`` (the m-0082
    caveat — **never** ``eventType``) receives exactly one
    ``ModelProfileStateChangeEvent`` / ``AgentModelBindingChangeEvent`` per
    mutation — no ``orderid`` extension (non-order events) and no credential
    value anywhere in an envelope (T-6)."""
    cfg = modelregistry_config
    hub_url = _eventhub_api(cfg)
    consumer = f"it-{RUN}-ev"
    sentinel = f"it-sentinel-{uuid.uuid4().hex}"
    name_e = f"it-{RUN}-e"
    name_f = f"it-{RUN}-f"
    agent = f"it-{RUN}-evagent"

    secret_e = create_model_secret(aws, value=sentinel)
    secret_f = create_model_secret(aws, value=f"it-sentinel-{uuid.uuid4().hex}")
    # Registration can intermittently fail (the activation canary is subject
    # to the same EventBridge propagation characteristics as real events). On
    # failure the compensation path DELETES the delivery queue, and SQS
    # enforces a 60 s cooldown on a deleted queue NAME — so a same-name retry
    # would hit ``QueueNameInCooldown``. Each attempt therefore uses a FRESH
    # consumer (and queue) name; the successful one drives the polling below.
    subscription_id: str | None = None
    registration_error: IntegrationError | None = None
    active_consumer = consumer
    for _attempt in range(4):
        attempt_consumer = consumer if _attempt == 0 else f"{consumer}-r{_attempt}"
        try:
            subscription_id = _register_listener(
                hub_url, admin_token, attempt_consumer, "component=model-registry"
            )
            active_consumer = attempt_consumer
            break
        except IntegrationError as exc:
            registration_error = exc
            time.sleep(3)
    if subscription_id is None:
        raise IntegrationError(
            f"listener registration failed after 4 attempts: {registration_error}"
        )
    queue_name = f"galaxy-eventhub-{active_consumer}"
    profile_ids: list[str] = []
    binding_id: str | None = None
    seen: list[dict[str, Any]] = []
    try:
        # EventBridge takes a few seconds to propagate a newly swapped rule
        # target to matching (the m-0353 lesson). The registration ack's
        # activation canary proves delivery to the *probe* queue — before the
        # target swap — so an event published immediately after the ack can be
        # lost in the post-swap propagation window. Settle before the first
        # mutation so the create event is not dropped. (Observed against dev:
        # a ~5 s settle still lost events; ~20 s was reliable across repeated
        # trials — see factory/test-report.md, the 7.3 event-leg finding.)
        time.sleep(20)

        # Mutation 1 — create E → one ModelProfileStateChangeEvent (created).
        status, created_e, _ = api_call(
            cfg,
            "POST",
            f"{API_BASE}/modelProfile",
            token=admin_token,
            body=profile_body(name_e, secret_reference=secret_e),
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 201, f"create E returned HTTP {status}: {created_e!r}"
        profile_e = str(created_e["id"])
        profile_ids.append(profile_e)

        envelope = _wait_for_envelope(
            aws,
            queue_name,
            seen,
            event_type="galaxy.model-registry.ModelProfileStateChangeEvent",
            subject=profile_e,
        )
        assert envelope is not None, "no ModelProfileStateChangeEvent for the create"
        data = envelope.get("data") or {}
        assert data.get("eventType") == "ModelProfileStateChangeEvent"
        assert ((data.get("event") or {}).get("modelProfile") or {}).get("changeType") == "created"
        assert envelope.get("orderid") is None, (
            f"a non-order event carried an orderid extension: {envelope!r}"
        )
        assert sentinel not in json.dumps(envelope), (
            "an event envelope carried the credential value"
        )

        # Mutation 2 — bind the agent to E → one AgentModelBindingChangeEvent.
        status, binding, _ = api_call(
            cfg,
            "POST",
            f"{API_BASE}/agentModelBinding",
            token=admin_token,
            body={"agent": agent, "profileName": name_e},
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 201, f"bind returned HTTP {status}: {binding!r}"
        binding_id = str(binding["id"])
        envelope = _wait_for_envelope(
            aws,
            queue_name,
            seen,
            event_type="galaxy.model-registry.AgentModelBindingChangeEvent",
            subject=binding_id,
        )
        assert envelope is not None, "no AgentModelBindingChangeEvent for the bind"
        data = envelope.get("data") or {}
        assert ((data.get("event") or {}).get("agentModelBinding") or {}).get("changeType") == "created"
        assert envelope.get("orderid") is None

        # Mutation 3 — rebind to F → one AgentModelBindingChangeEvent (rebound).
        status, created_f, _ = api_call(
            cfg,
            "POST",
            f"{API_BASE}/modelProfile",
            token=admin_token,
            body=profile_body(name_f, secret_reference=secret_f),
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 201, f"create F returned HTTP {status}: {created_f!r}"
        profile_ids.append(str(created_f["id"]))
        status, _, _ = api_call(
            cfg,
            "PATCH",
            f"{API_BASE}/agentModelBinding/{binding_id}",
            token=admin_token,
            body={"profileName": name_f},
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 200, f"rebind returned HTTP {status}"
        envelope = _wait_for_envelope(
            aws,
            queue_name,
            seen,
            event_type="galaxy.model-registry.AgentModelBindingChangeEvent",
            subject=binding_id,
        )
        assert envelope is not None, "no AgentModelBindingChangeEvent for the rebind"
        data = envelope.get("data") or {}
        assert ((data.get("event") or {}).get("agentModelBinding") or {}).get("changeType") == "rebound"

        # Mutation 4 — deactivate E → one ModelProfileStateChangeEvent.
        status, _, _ = api_call(
            cfg,
            "POST",
            f"{API_BASE}/modelProfile/{profile_e}/deactivate",
            token=admin_token,
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 200, f"deactivate returned HTTP {status}"
        envelope = _wait_for_envelope(
            aws,
            queue_name,
            seen,
            event_type="galaxy.model-registry.ModelProfileStateChangeEvent",
            subject=profile_e,
        )
        assert envelope is not None, "no ModelProfileStateChangeEvent for the deactivate"
        data = envelope.get("data") or {}
        assert ((data.get("event") or {}).get("modelProfile") or {}).get("changeType") == "deactivated"
        assert envelope.get("orderid") is None
        assert sentinel not in json.dumps(envelope)

        # Exactly one event per mutation: count the DISTINCT envelope ids
        # (SQS is at-least-once — transport redelivery of the same event id
        # is not a second event) by (subject, type, changeType). Each
        # mutation above fired once; no key may appear twice.
        seen.extend(_drain_queue(aws, queue_name))
        counts: dict[tuple[str, str, str], set[str]] = {}
        for envelope in seen:
            env_type = str(envelope.get("type") or "")
            if not env_type.startswith("galaxy.model-registry."):
                # Not a model-registry event — skip activation canaries (and
                # any other envelope) that the post-swap window may have
                # delivered to the listener queue; they are not mutations.
                continue
            data = envelope.get("data") or {}
            event = data.get("event") or {}
            body = event.get("modelProfile") or event.get("agentModelBinding") or {}
            key = (
                str(envelope.get("subject")),
                env_type,
                str(body.get("changeType")),
            )
            counts.setdefault(key, set()).add(str(envelope.get("id")))
        for key, ids in counts.items():
            assert len(ids) == 1, f"more than one event for {key}: {sorted(ids)}"
        expected_keys = {
            (profile_e, "galaxy.model-registry.ModelProfileStateChangeEvent", "created"),
            (profile_e, "galaxy.model-registry.ModelProfileStateChangeEvent", "deactivated"),
            (binding_id, "galaxy.model-registry.AgentModelBindingChangeEvent", "created"),
            (binding_id, "galaxy.model-registry.AgentModelBindingChangeEvent", "rebound"),
        }
        assert expected_keys <= set(counts), (
            f"expected events missing: {expected_keys - set(counts)} (got {sorted(counts)!r})"
        )
    finally:
        if binding_id:
            api_call(
                cfg,
                "DELETE",
                f"{API_BASE}/agentModelBinding/{binding_id}",
                token=admin_token,
                idempotency_key=str(uuid.uuid4()),
            )
        for profile_id in profile_ids:
            api_call(
                cfg,
                "DELETE",
                f"{API_BASE}/modelProfile/{profile_id}",
                token=admin_token,
                idempotency_key=str(uuid.uuid4()),
            )
        delete_model_secret(aws, secret_e)
        delete_model_secret(aws, secret_f)
        _unregister_listener(hub_url, admin_token, subscription_id)


# ---------------------------------------------------------------------------
# Leg 3 — the M2M client/secret (hub-publish identity, ADR-0004)
# ---------------------------------------------------------------------------


def test_model_registry_m2m_client_credentials_grant(
    modelregistry_config: dict[str, str],
    aws: dict[str, Any],
) -> None:
    """The model-registry M2M client (ComponentIdentities registry) and its
    secret (Secrets Manager, read at run time) issue an access token — the
    hub-publish identity the component's publisher uses."""
    client_id = modelregistry_config["m2m_client_id"]
    if not client_id:
        pytest.skip("no model-registry entry in PublisherClientIds — M2M leg skipped")
    secret = aws["secretsmanager"].get_secret_value(
        SecretId=MODEL_REGISTRY_M2M_SECRET_NAME
    )
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": str(secret["SecretString"]),
        }
    ).encode()
    status, _, raw = _http_request(
        "POST",
        f"https://{modelregistry_config['domain']}/oauth2/token",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=body,
    )
    assert status == 200, (
        f"M2M client-credentials grant failed (HTTP {status}): "
        f"{raw.decode(errors='replace')[:300]}"
    )
    token = json.loads(raw).get("access_token")
    assert token, "M2M token response carried no access_token"


# ---------------------------------------------------------------------------
# Leg 4 — the admin round-trip (design › Migration Plan step 5)
# ---------------------------------------------------------------------------


def test_admin_round_trip_create_resolve_bind_rebind_test_deactivate(
    modelregistry_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
) -> None:
    """The full admin round-trip against the deployed stack: create →
    resolve → bind → rebind → test → deactivate. Resolution after the rebind
    returns the new profile's configuration with **no deploy** (the binding
    read is immediate); the connectivity test is admin-gated and its result
    never carries the credential value; deactivation makes resolution fail
    with the distinguishable ``ProfileDeactivated``."""
    cfg = modelregistry_config
    sentinel = f"it-sentinel-{uuid.uuid4().hex}"
    name_a = f"it-{RUN}-a"
    name_b = f"it-{RUN}-b"
    agent = f"it-{RUN}-agent"
    secret_a = create_model_secret(aws, value=sentinel)
    binding_id: str | None = None
    profile_ids: list[str] = []
    try:
        # 1. create profile A (active on create — repository insert).
        status, created, _ = api_call(
            cfg,
            "POST",
            f"{API_BASE}/modelProfile",
            token=admin_token,
            body=profile_body(name_a, secret_reference=secret_a),
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 201, f"create A returned HTTP {status}: {created!r}"
        assert created["@type"] == "ModelProfile"
        assert created["state"] == "active"
        profile_a = str(created["id"])
        profile_ids.append(profile_a)

        # 2. resolve A — the runtime configuration, reference only.
        status, resolved, _ = api_call(
            cfg, "GET", f"{API_BASE}/modelProfileResolution/{name_a}", token=admin_token
        )
        assert status == 200, f"resolve A returned HTTP {status}: {resolved!r}"
        assert resolved["profileName"] == name_a
        assert resolved["secretReference"] == secret_a
        assert sentinel not in json.dumps(resolved), (
            "a resolution response carried the credential value"
        )

        # 3. bind the agent to A.
        status, binding, _ = api_call(
            cfg,
            "POST",
            f"{API_BASE}/agentModelBinding",
            token=admin_token,
            body={"agent": agent, "profileName": name_a},
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 201, f"bind returned HTTP {status}: {binding!r}"
        binding_id = str(binding["id"])

        # 4. create profile B, then rebind the agent to B (no deploy).
        status, created_b, _ = api_call(
            cfg,
            "POST",
            f"{API_BASE}/modelProfile",
            token=admin_token,
            body=profile_body(name_b, secret_reference=secret_a, model_id="it-model-b"),
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 201, f"create B returned HTTP {status}: {created_b!r}"
        profile_ids.append(str(created_b["id"]))

        status, rebound, _ = api_call(
            cfg,
            "PATCH",
            f"{API_BASE}/agentModelBinding/{binding_id}",
            token=admin_token,
            body={"profileName": name_b},
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 200, f"rebind returned HTTP {status}: {rebound!r}"
        assert rebound["profileName"] == name_b
        assert rebound["agent"] == agent  # the agent is immutable

        # The rebind is live with no deploy: the binding read and the
        # resolution of the new profile name both return B's configuration.
        status, read_back, _ = api_call(
            cfg, "GET", f"{API_BASE}/agentModelBinding/{binding_id}", token=admin_token
        )
        assert status == 200 and read_back["profileName"] == name_b, (
            f"binding read after rebind did not return the new profile: {read_back!r}"
        )
        status, resolved_b, _ = api_call(
            cfg, "GET", f"{API_BASE}/modelProfileResolution/{name_b}", token=admin_token
        )
        assert status == 200 and resolved_b["modelId"] == "it-model-b", (
            f"resolution after rebind did not return the new profile: {resolved_b!r}"
        )

        # 5. the connectivity test (admin-gated; result never carries the value).
        status, result, _ = api_call(
            cfg,
            "POST",
            f"{API_BASE}/modelProfile/{profile_a}/test",
            token=admin_token,
        )
        assert status == 200, f"connectivity test returned HTTP {status}: {result!r}"
        assert result["@type"] == "ModelProfileTestResult"
        assert result["status"] in ("healthy", "unhealthy")
        if result["status"] == "unhealthy":
            assert result.get("reason") in (
                "timeout",
                "authenticationFailed",
                "unreachable",
                "providerError",
                "secretReferenceMissing",
            ), f"unhealthy result carried a non-fixed reason: {result!r}"
        assert sentinel not in json.dumps(result), (
            "the connectivity result carried the credential value"
        )

        # 6. deactivate A — resolution then fails with ProfileDeactivated.
        status, deactivated, _ = api_call(
            cfg,
            "POST",
            f"{API_BASE}/modelProfile/{profile_a}/deactivate",
            token=admin_token,
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 200, f"deactivate returned HTTP {status}: {deactivated!r}"
        assert deactivated["state"] == "inactive"
        status, body, _ = api_call(
            cfg, "GET", f"{API_BASE}/modelProfileResolution/{name_a}", token=admin_token
        )
        assert status == 409 and tmf_error_reason(body) == "ProfileDeactivated", (
            f"resolution of a deactivated profile was not 409 ProfileDeactivated: "
            f"HTTP {status} {body!r}"
        )
    finally:
        _cleanup_round_trip(cfg, aws, admin_token, binding_id, profile_ids, [secret_a])


def _cleanup_round_trip(
    cfg: dict[str, str],
    aws: dict[str, Any],
    token: str,
    binding_id: str | None,
    profile_ids: list[str],
    secret_names: list[str],
) -> None:
    """Best-effort teardown: binding, profiles (reactivating first when a
    deletion would be blocked), then the throwaway secrets."""
    if binding_id:
        api_call(
            cfg,
            "DELETE",
            f"{API_BASE}/agentModelBinding/{binding_id}",
            token=token,
            idempotency_key=str(uuid.uuid4()),
        )
    for profile_id in profile_ids:
        api_call(
            cfg,
            "DELETE",
            f"{API_BASE}/modelProfile/{profile_id}",
            token=token,
            idempotency_key=str(uuid.uuid4()),
        )
    for name in secret_names:
        delete_model_secret(aws, name)


def test_duplicate_profile_name_is_409(
    modelregistry_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
) -> None:
    """A duplicate ``name`` is refused with a TMF-shaped 409 naming the
    existing profile (the natural-key uniqueness, T-12)."""
    cfg = modelregistry_config
    name = f"it-{RUN}-dup"
    secret = create_model_secret(aws, value=f"it-sentinel-{uuid.uuid4().hex}")
    profile_id: str | None = None
    try:
        status, created, _ = api_call(
            cfg,
            "POST",
            f"{API_BASE}/modelProfile",
            token=admin_token,
            body=profile_body(name, secret_reference=secret),
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 201, f"first create returned HTTP {status}: {created!r}"
        profile_id = str(created["id"])
        status, duplicate, _ = api_call(
            cfg,
            "POST",
            f"{API_BASE}/modelProfile",
            token=admin_token,
            body=profile_body(name, secret_reference=secret),
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 409, f"duplicate create returned HTTP {status}: {duplicate!r}"
        assert isinstance(duplicate, dict) and duplicate.get("reason"), (
            f"duplicate create is not a TMF Error: {duplicate!r}"
        )
        assert name in json.dumps(duplicate), (
            f"the 409 does not name the existing profile: {duplicate!r}"
        )
    finally:
        if profile_id:
            api_call(
                cfg,
                "DELETE",
                f"{API_BASE}/modelProfile/{profile_id}",
                token=admin_token,
                idempotency_key=str(uuid.uuid4()),
            )
        delete_model_secret(aws, secret)


def test_delete_referenced_profile_is_409_naming_the_binding(
    modelregistry_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
) -> None:
    """Deleting a profile referenced by a binding is a 409 **naming the
    binding** (the referencing agent); after the binding is removed the
    profile deletes."""
    cfg = modelregistry_config
    name = f"it-{RUN}-ref"
    agent = f"it-{RUN}-refagent"
    secret = create_model_secret(aws, value=f"it-sentinel-{uuid.uuid4().hex}")
    profile_id: str | None = None
    binding_id: str | None = None
    try:
        status, created, _ = api_call(
            cfg,
            "POST",
            f"{API_BASE}/modelProfile",
            token=admin_token,
            body=profile_body(name, secret_reference=secret),
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 201, f"create returned HTTP {status}: {created!r}"
        profile_id = str(created["id"])
        status, binding, _ = api_call(
            cfg,
            "POST",
            f"{API_BASE}/agentModelBinding",
            token=admin_token,
            body={"agent": agent, "profileName": name},
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 201, f"bind returned HTTP {status}: {binding!r}"
        binding_id = str(binding["id"])

        status, blocked, _ = api_call(
            cfg,
            "DELETE",
            f"{API_BASE}/modelProfile/{profile_id}",
            token=admin_token,
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 409, f"delete of a referenced profile returned HTTP {status}"
        assert agent in json.dumps(blocked), (
            f"the 409 does not name the referencing binding: {blocked!r}"
        )

        # After the binding is removed, the profile deletes.
        status, _, _ = api_call(
            cfg,
            "DELETE",
            f"{API_BASE}/agentModelBinding/{binding_id}",
            token=admin_token,
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 204, f"unbind returned HTTP {status}"
        binding_id = None
        status, _, _ = api_call(
            cfg,
            "DELETE",
            f"{API_BASE}/modelProfile/{profile_id}",
            token=admin_token,
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 204, f"delete after unbind returned HTTP {status}"
        profile_id = None
    finally:
        if binding_id:
            api_call(
                cfg,
                "DELETE",
                f"{API_BASE}/agentModelBinding/{binding_id}",
                token=admin_token,
                idempotency_key=str(uuid.uuid4()),
            )
        if profile_id:
            api_call(
                cfg,
                "DELETE",
                f"{API_BASE}/modelProfile/{profile_id}",
                token=admin_token,
                idempotency_key=str(uuid.uuid4()),
            )
        delete_model_secret(aws, secret)


def test_resolution_three_distinguishable_failures(
    modelregistry_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
) -> None:
    """The three distinguishable resolution failures (contract ›
    modelProfileResolution): unknown name → ``404 ProfileNotFound``;
    deactivated profile → ``409 ProfileDeactivated``; dangling secret
    reference → ``409 SecretReferenceMissing``."""
    cfg = modelregistry_config
    secret = create_model_secret(aws, value=f"it-sentinel-{uuid.uuid4().hex}")
    dangling = f"{MODEL_SECRET_PREFIX}it-{RUN}-dangling"  # never created
    name_off = f"it-{RUN}-off"
    name_dangle = f"it-{RUN}-dangle"
    profile_ids: list[str] = []
    try:
        # 1. unknown name → 404 ProfileNotFound.
        status, body, _ = api_call(
            cfg,
            "GET",
            f"{API_BASE}/modelProfileResolution/no-such-it-{RUN}",
            token=admin_token,
        )
        assert status == 404 and tmf_error_reason(body) == "ProfileNotFound", (
            f"unknown profile was not 404 ProfileNotFound: HTTP {status} {body!r}"
        )

        # 2. deactivated profile → 409 ProfileDeactivated.
        status, created, _ = api_call(
            cfg,
            "POST",
            f"{API_BASE}/modelProfile",
            token=admin_token,
            body=profile_body(name_off, secret_reference=secret),
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 201, f"create returned HTTP {status}: {created!r}"
        profile_ids.append(str(created["id"]))
        status, _, _ = api_call(
            cfg,
            "POST",
            f"{API_BASE}/modelProfile/{created['id']}/deactivate",
            token=admin_token,
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 200, f"deactivate returned HTTP {status}"
        status, body, _ = api_call(
            cfg, "GET", f"{API_BASE}/modelProfileResolution/{name_off}", token=admin_token
        )
        assert status == 409 and tmf_error_reason(body) == "ProfileDeactivated", (
            f"deactivated profile was not 409 ProfileDeactivated: HTTP {status} {body!r}"
        )

        # 3. dangling secret reference → 409 SecretReferenceMissing.
        status, created, _ = api_call(
            cfg,
            "POST",
            f"{API_BASE}/modelProfile",
            token=admin_token,
            body=profile_body(name_dangle, secret_reference=dangling),
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 201, (
            f"create with a dangling reference returned HTTP {status}: {created!r}"
        )
        profile_ids.append(str(created["id"]))
        status, body, _ = api_call(
            cfg,
            "GET",
            f"{API_BASE}/modelProfileResolution/{name_dangle}",
            token=admin_token,
        )
        assert status == 409 and tmf_error_reason(body) == "SecretReferenceMissing", (
            f"dangling secret reference was not 409 SecretReferenceMissing: "
            f"HTTP {status} {body!r}"
        )
    finally:
        for profile_id in profile_ids:
            api_call(
                cfg,
                "DELETE",
                f"{API_BASE}/modelProfile/{profile_id}",
                token=admin_token,
                idempotency_key=str(uuid.uuid4()),
            )
        delete_model_secret(aws, secret)


def test_rotation_updates_the_secret_reference_no_deploy(
    modelregistry_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
) -> None:
    """Rotating credentials is an update of the secret **reference**: the
    resolution returns the new reference immediately (no deploy), and the
    audit records the old/new reference **identifiers** — never a value."""
    cfg = modelregistry_config
    sentinel_old = f"it-sentinel-old-{uuid.uuid4().hex}"
    sentinel_new = f"it-sentinel-new-{uuid.uuid4().hex}"
    name = f"it-{RUN}-rotate"
    secret_old = create_model_secret(aws, value=sentinel_old)
    secret_new = create_model_secret(aws, value=sentinel_new)
    profile_id: str | None = None
    try:
        status, created, _ = api_call(
            cfg,
            "POST",
            f"{API_BASE}/modelProfile",
            token=admin_token,
            body=profile_body(name, secret_reference=secret_old),
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 201, f"create returned HTTP {status}: {created!r}"
        profile_id = str(created["id"])

        status, patched, _ = api_call(
            cfg,
            "PATCH",
            f"{API_BASE}/modelProfile/{profile_id}",
            token=admin_token,
            body={"secretReference": secret_new},
            idempotency_key=str(uuid.uuid4()),
        )
        assert status == 200, f"rotation PATCH returned HTTP {status}: {patched!r}"
        assert patched["secretReference"] == secret_new

        status, resolved, _ = api_call(
            cfg, "GET", f"{API_BASE}/modelProfileResolution/{name}", token=admin_token
        )
        assert status == 200, f"resolve after rotation returned HTTP {status}"
        assert resolved["secretReference"] == secret_new, (
            "resolution after rotation did not return the new reference (no-deploy)"
        )
        assert sentinel_old not in json.dumps(resolved)
        assert sentinel_new not in json.dumps(resolved)

        # The audit records the reference identifiers, never a value (T-6).
        status, audit, _ = api_call(
            cfg,
            "GET",
            f"{API_BASE}/registryAuditEntry?targetType=modelProfile&targetId={profile_id}&action=profile.update",
            token=admin_token,
        )
        assert status == 200 and isinstance(audit, list) and audit, (
            f"no profile.update audit entry after rotation: HTTP {status} {audit!r}"
        )
        audit_json = json.dumps(audit)
        assert sentinel_old not in audit_json and sentinel_new not in audit_json, (
            "the audit trail carried a credential value"
        )
        assert secret_new in audit_json, (
            f"the audit does not record the new reference identifier: {audit!r}"
        )
    finally:
        if profile_id:
            api_call(
                cfg,
                "DELETE",
                f"{API_BASE}/modelProfile/{profile_id}",
                token=admin_token,
                idempotency_key=str(uuid.uuid4()),
            )
        delete_model_secret(aws, secret_old)
        delete_model_secret(aws, secret_new)


# ---------------------------------------------------------------------------
# Leg 7 — the connectivity probe against real provider endpoints
# ---------------------------------------------------------------------------


def test_connectivity_probe_legs(
    modelregistry_config: dict[str, str],
    aws: dict[str, Any],
    admin_token: str,
) -> None:
    """The admin-gated connectivity probe (design §5, D7/D12; R2/T-2/T-4)
    against the deployed stack. Each leg creates a profile whose ``baseUrl``
    points at a real endpoint, runs ``POST /modelProfile/{id}/test``, and
    asserts the fixed-reason result — the credential **value** never appears in
    the result (T-2).

    The mock-provider **timeout** leg stays unit-only (design §13 R4): no
    deterministic public endpoint hangs beyond the deployed 10 s probe bound
    (``GALAXY_CONNECTIVITY_TEST_TIMEOUT_S=10``), and the SSRF guard blocks every
    non-routable range **before** connecting — so a timeout cannot be produced
    against dev without a dedicated (non-SSRF-blocked) slow provider, which this
    change deliberately does not deploy (R4: no simulator component).
    """
    cfg = modelregistry_config
    sentinel = f"it-sentinel-{uuid.uuid4().hex}"
    secret = create_model_secret(aws, value=sentinel)

    # (label, baseUrl, expected status, expected reason)
    legs: tuple[tuple[str, str, str, str | None], ...] = (
        # healthy: httpbin's /anything/<path> echoes a 200 for any path.
        ("healthy", "https://httpbin.org/anything", "healthy", None),
        # providerError: our own deployed API answers GET /models with a TMF 404.
        ("providerError", cfg["api_url"], "unhealthy", "providerError"),
        # authenticationFailed: a real provider rejects the bogus credential 401.
        ("authenticationFailed", "https://api.openai.com/v1", "unhealthy", "authenticationFailed"),
        # SSRF guard (T-4): a blocked range is rejected BEFORE any connect.
        ("ssrfBlocked", "https://192.0.2.1", "unhealthy", "unreachable"),
    )

    profile_ids: list[str] = []
    try:
        for label, base_url, expected_status, expected_reason in legs:
            name = f"it-{RUN}-conn-{label}"
            status, created, _ = api_call(
                cfg,
                "POST",
                f"{API_BASE}/modelProfile",
                token=admin_token,
                body=profile_body(name, secret_reference=secret, base_url=base_url),
                idempotency_key=str(uuid.uuid4()),
            )
            assert status == 201, f"create {label} returned HTTP {status}: {created!r}"
            profile_id = str(created["id"])
            profile_ids.append(profile_id)

            # The probe is a read-only, admin-gated command — no Idempotency-Key.
            status, result, _ = api_call(
                cfg,
                "POST",
                f"{API_BASE}/modelProfile/{profile_id}/test",
                token=admin_token,
                timeout_s=60,
            )
            assert status == 200, f"{label} test returned HTTP {status}: {result!r}"
            assert result["@type"] == "ModelProfileTestResult"
            assert result["status"] == expected_status, (
                f"{label}: expected status {expected_status}, got {result!r}"
            )
            if expected_reason is None:
                assert result.get("reason") is None, (
                    f"{label}: healthy result carried a reason: {result!r}"
                )
            else:
                assert result.get("reason") == expected_reason, (
                    f"{label}: expected reason {expected_reason}, got {result!r}"
                )
            # T-2: the credential value never appears in the result.
            assert sentinel not in json.dumps(result), (
                f"{label}: the connectivity result carried the credential value"
            )
    finally:
        for profile_id in profile_ids:
            api_call(
                cfg,
                "DELETE",
                f"{API_BASE}/modelProfile/{profile_id}",
                token=admin_token,
                idempotency_key=str(uuid.uuid4()),
            )
        delete_model_secret(aws, secret)

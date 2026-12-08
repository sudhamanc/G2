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
    aws["secretsmanager"].create_secret(
        Name=name, SecretString=value, ForceDeleteWithoutRecovery=False
    )
    return name


def delete_model_secret(aws: dict[str, Any], name: str) -> None:
    try:
        aws["secretsmanager"].delete_secret(
            SecretId=name, ForceDeleteWithoutRecovery=True
        )
    except Exception:  # noqa: BLE001 — best-effort teardown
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
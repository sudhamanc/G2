#!/usr/bin/env python3
"""Operator-gated deploy smoke and performance harness for add-capability-registry (task 4.4).

This script is **not** run during the build stage (automatic deployment is OFF).
A human operator runs it against the deployed dev environment in ``us-east-2``
with ``AWS_PROFILE=aws-toolkit`` after the approval-gated release, recording the
``p50/p95/p99`` numbers in ``openspec/changes/archive/2026-12-29-add-capability-registry/factory/
test-report.md``.

Design mapping (source maps every row/budget to an assertion):

* **§10.5 row 1** — integration engineer (Cognito user with the
  ``integrationEngineer`` role) creates capability + adapter + route and reads
  them (201/200); route patch yields an immutable version 2 and the versions
  read returns both; the resolution query returns the winning adapter/rule.
* **§10.5 row 2** — a ``customerProjectManager`` user gets 403 (TMF-shaped) on
  hub create/read/resolve and on ``GET /manualTask`` and
  ``POST /manualTask/{id}/completion``; no token gets 401 on the same surfaces.
* **§10.5 row 3** — orchestration's M2M client (client-credentials token) gets
  200 on ``GET /capabilityResolution`` (named-Client policy) and 403 on
  capability create (and 403 on config reads — least privilege).
* **§10.5 row 4** — the Cedar policy-store unavailability path (503, never
  access) is covered by unit tests (policy fake raising /
  ``GALAXY_POLICY_FORCE_FAIL=true`` test env only); this deploy smoke asserts
  the test-only flag is NOT enabled and an invalid/forged token is rejected
  401 by the handler (fail closed, never access).
* **§10.5 row 5 / Demo story** — two adapters for ``activateService`` plus
  effective-dated rules; an order resolves ``activateService`` by context to
  adapter A; an unmatched ``provisionDevice`` capability creates exactly one
  manual task with **zero** outbound calls (simulator workRecords delta 0);
  the operator completes it with a serial number; dependents start; an
  in-flight item keeps its pinned routing after a new rule takes effect; the
  next order picks up the new adapter with the same pattern version; a
  fixed-system pattern stays unchanged (no capability fields on its job).
* **§15.5 budgets** — warm-Lambda timing loop N=20 with
  ``time.perf_counter`` computing p50/p95/p99: resolution p95 <= 250 ms /
  p99 <= 500 ms; capability/adapter/route CRUD p95 <= 500 ms / p99 <= 1 s;
  manual-task read p95 <= 300 ms; completion p95 <= 700 ms / p99 <= 1.5 s;
  plan build p95 overhead <= 500 ms for 10 distinct contexts (with vs without
  capability steps). Call-count assertions use the integration-hub router
  Lambda's CloudWatch Logs: one resolution call per distinct
  ``(capability, context)`` pair (2 identical items -> 1 call; 10 distinct
  contexts -> 10 calls) and zero on a duplicate plan-build trigger.

``infra/cdk-outputs.dev.json`` is read lazily *after* argument parsing, boto3
and ``tests/integration/cognito_auth.py`` are imported lazily, so ``--help``
works without network access or AWS credentials. Credentials and secrets are
read at runtime (Secrets Manager / Cognito admin APIs) and never printed.

Notes:
* The smoke creates run-suffixed hub/catalog resources (there are no DELETE
  routes for capability/adapter/route by design) so a run leaves identifiable
  demo content in dev.
* Throwaway Cognito users (``smoke-ie-<run>``, ``smoke-ops-<run>``) are deleted
  in ``finally`` unless ``--keep-users`` is given.
* The harness needs the delivered cosmos/oso simulator stacks for the
  zero-outbound workRecords assertion; override systems/operations with
  ``--system-a`` / ``--operation-a`` / ``--system-b`` / ``--operation-b``.

Exit codes: 0 = every check passed; 1 = at least one check failed; 2 = blocked
(missing outputs/AWS prerequisites, no changes executed).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import secrets
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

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


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUTS = ROOT / "infra" / "cdk-outputs.dev.json"

#: AGENTS.md §7: every regional resource in us-east-2; the TM-03 URL guard
#: refuses non-us-east-2 API endpoints.
REGION = "us-east-2"
ALLOWED_HOST_SUFFIX = "execute-api.us-east-2.amazonaws.com"

HTTP_TIMEOUT_S = 60.0
MAX_POST_RETRIES = 4
POST_RETRY_DELAY_S = 8.0
PLAN_WAIT_TIMEOUT_S = 300.0
MANUAL_TASK_WAIT_TIMEOUT_S = 300.0
DEPENDENT_START_TIMEOUT_S = 240.0
LOG_SETTLE_S = 12.0
LOG_POLL_INTERVAL_S = 4.0
LOG_WAIT_TIMEOUT_S = 90.0
CALL_COUNT_PRE_DELAY_S = 2.0

#: §15.5 timing loop. N=20 is fixed by the design budget.
PERF_N = 20
PERF_WARMUP = 2

#: §15.5 budgets (milliseconds unless noted).
RESOLUTION_P95_MS = 250.0
RESOLUTION_P99_MS = 500.0
CRUD_P95_MS = 500.0
CRUD_P99_MS = 1000.0
MANUAL_TASK_READ_P95_MS = 300.0
COMPLETION_P95_MS = 700.0
COMPLETION_P99_MS = 1500.0
PLAN_BUILD_OVERHEAD_P95_MS = 500.0
PLAN_BUILD_DISTINCT_CONTEXTS = 10

BUDGET_ROWS: tuple[tuple[str, str], ...] = (
    ("resolution query", "p95 <= 250 ms, p99 <= 500 ms"),
    ("capability/adapter/route CRUD", "p95 <= 500 ms, p99 <= 1000 ms (1 s)"),
    ("manual-task read", "p95 <= 300 ms"),
    ("manual-task completion", "p95 <= 700 ms, p99 <= 1500 ms (1.5 s)"),
    (
        "plan build",
        "p95 overhead <= 500 ms for 10 distinct contexts (capability vs fixed-system)",
    ),
    ("call counts", "1 resolution per distinct (capability, context); 0 on duplicate trigger"),
)

LEGS: tuple[tuple[str, str], ...] = (
    (
        "1",
        "§10.5.1 — integrationEngineer creates capability + adapter + route and reads them "
        "(201/200); route patch/versions; resolution query 200",
    ),
    (
        "2",
        "§10.5.2 — customerProjectManager 403 on hub create/read/resolve and on GET "
        "/manualTask and POST /manualTask/{id}/completion; no token 401",
    ),
    (
        "3",
        "§10.5.3 — orchestration M2M client: 200 on GET /capabilityResolution (named-Client "
        "policy), 403 on capability create (and config reads)",
    ),
    (
        "4",
        "§10.5.4 — Cedar policy-store outage guard: test-only flag off; invalid token 401 "
        "(fail closed); 503 outage path is unit-test covered",
    ),
    (
        "5",
        "§10.5.5 / Demo story — two adapters + effective-dated rules; context resolution; "
        "unmatched capability -> one manual task with zero outbound calls; completion with "
        "serial number; dependents start; in-flight item keeps routing after a new rule; "
        "next order picks the new adapter; fixed-system pattern unchanged",
    ),
    (
        "perf",
        "§15.5 — warm-Lambda timing loop N=20 (p50/p95/p99) against all budgets + resolution "
        "call-count assertions (distinct pairs, dedupe, duplicate trigger = 0)",
    ),
)
LEG_ORDER: tuple[str, ...] = ("1", "2", "3", "4", "5", "perf")

ADMIN_USERNAME = "galaxy-admin"
ADMIN_PASSWORD_SECRET = "galaxy/dev/identity/admin-user-password"
PM_USERNAME = "galaxy-pm"
PM_PASSWORD_SECRET = "galaxy/dev/identity/pm-user-password"
ORCHESTRATION_M2M_SECRET = "galaxy/dev/orchestration/m2m-client-secret"

#: Product/service characteristic definitions used by the demo and perf seeds.
BANDWIDTH_DEF: dict[str, Any] = {
    "name": "bandwidthMbps",
    "valueType": "integer",
    "required": True,
    "constraints": {"minValue": 10, "maxValue": 1000},
}
VENDOR_DEF: dict[str, Any] = {"name": "vendor", "valueType": "string", "required": False}
COUNTRY_DEF: dict[str, Any] = {"name": "country", "valueType": "string", "required": False}
DEFAULT_CHARACTERISTIC_DEFS: tuple[dict[str, Any], ...] = (
    BANDWIDTH_DEF,
    VENDOR_DEF,
    COUNTRY_DEF,
)
DEFAULT_DECOMP_MAPPINGS: tuple[dict[str, str], ...] = (
    {"from": "bandwidthMbps", "to": "bandwidthMbps"},
    {"from": "vendor", "to": "vendor"},
    {"from": "country", "to": "country"},
)
CHARACTERISTIC_VALUE_TYPES: dict[str, str] = {
    "bandwidthMbps": "integer",
    "vendor": "string",
    "country": "string",
}
RETRY_ONCE: dict[str, Any] = {
    "maxAttempts": 1,
    "initialInterval": "PT1S",
    "backoffCoefficient": 1,
    "maxInterval": "PT1S",
}
RETRY_THREE: dict[str, Any] = {
    "maxAttempts": 3,
    "initialInterval": "PT5S",
    "backoffCoefficient": 2,
    "maxInterval": "PT1M",
}

CHECKS: list[dict[str, Any]] = []
PERF_RESULTS: dict[str, Any] = {}


class SmokeBlocked(Exception):
    """Environment/setup prerequisite missing (exit 2)."""


class SmokeError(Exception):
    """An assertion or setup step failed (exit 1)."""


@dataclass(frozen=True)
class HttpResult:
    status: int
    body: Any
    headers: dict[str, str]
    elapsed_ms: float


@dataclass(frozen=True)
class Config:
    region: str
    domain: str
    pool_id: str
    web_client_id: str
    publisher_ids: dict[str, str]
    hub_base: str
    orch_base: str
    sc_base: str
    pc_base: str
    so_base: str
    po_base: str
    sim_control_bases: dict[str, str]
    outputs: dict[str, Any]


@dataclass(frozen=True)
class RegisteredSystem:
    system_id: str
    operation: str
    completion: str


@dataclass(frozen=True)
class PlanSeed:
    pspec: str
    cfs: str
    pattern: str
    rule_id: str
    label: str


@dataclass(frozen=True)
class HubLogTarget:
    function_name: str
    log_group: str


# ---------------------------------------------------------------------------
# Assertion + output helpers
# ---------------------------------------------------------------------------


def check(name: str, ok: bool, detail: str = "", ref: str = "") -> bool:
    """Record and print one PASS/FAIL check (detail is bounded, no secrets)."""
    bounded = detail[:500]
    CHECKS.append({"name": name, "ok": bool(ok), "detail": bounded, "ref": ref})
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  — {bounded[:300]}" if bounded else ""), flush=True)
    return bool(ok)


def expect(condition: bool, label: str, detail: str = "", ref: str = "") -> None:
    """Explicit assertion: emits PASS/FAIL and raises on failure."""
    if not check(label, condition, detail, ref):
        raise SmokeError(f"{label}: {detail}")


def require(condition: bool, label: str, ref: str = "", detail: str = "") -> None:
    """Setup assertion: silent on success, records FAIL and raises on failure."""
    if not condition:
        msg = detail or label
        check(label, False, msg, ref)
        raise SmokeError(f"{label}: {msg}")


def _safe_body(body: Any) -> str:
    """A bounded body summary for diagnostics; never dumps completion data."""
    if isinstance(body, dict):
        parts = [
            f"{k}={body.get(k)}"
            for k in ("code", "reason", "message")
            if body.get(k) is not None
        ]
        if parts:
            return "; ".join(str(p) for p in parts)[:200]
        return f"keys={sorted(str(k) for k in body.keys())[:12]}"
    if isinstance(body, list):
        return f"list(len={len(body)})"
    if body is None:
        return "empty"
    return str(body)[:120]


def expect_status(
    res: HttpResult, expected: int, label: str, detail: str = "", ref: str = ""
) -> Any:
    """Explicit status assertion; returns the parsed body."""
    ok = res.status == expected
    msg = detail or f"status={res.status}"
    if not ok:
        msg = f"status={res.status} expected={expected} body={_safe_body(res.body)}"
    if not check(label, ok, msg, ref):
        raise SmokeError(f"{label}: {msg}")
    return res.body


def expect_tmf(res: HttpResult, expected: int, label: str, ref: str = "") -> None:
    """Explicit TMF-shaped error assertion (non-empty code and reason)."""
    body = res.body
    code = body.get("code") if isinstance(body, dict) else ""
    reason = body.get("reason") if isinstance(body, dict) else ""
    ok = (
        res.status == expected
        and isinstance(body, dict)
        and bool(str(code).strip())
        and bool(str(reason).strip())
    )
    detail = f"status={res.status} code={code} reason={reason}"
    if not check(label, ok, detail, ref):
        raise SmokeError(f"{label}: {detail}")


def require_status(
    res: HttpResult,
    expected: int | tuple[int, ...] | list[int] | set[int],
    label: str,
    ref: str = "",
) -> None:
    """Setup status assertion: silent on success, records FAIL and raises on failure."""
    allowed = expected if isinstance(expected, (tuple, list, set)) else (expected,)
    if res.status not in allowed:
        detail = f"status={res.status} expected={expected} body={_safe_body(res.body)}"
        check(label, False, detail, ref)
        raise SmokeError(f"{label}: {detail}")


def require_entity(
    res: HttpResult, expected: int, label: str, ref: str = ""
) -> dict[str, Any]:
    require_status(res, expected, label, ref)
    body = res.body
    require(
        isinstance(body, dict) and bool(body.get("id")),
        f"{label} returned no id",
        ref,
        detail=f"body={_safe_body(body)}",
    )
    assert isinstance(body, dict)
    return body


# ---------------------------------------------------------------------------
# HTTP + time helpers
# ---------------------------------------------------------------------------


def _parse_body(raw: bytes) -> Any:
    if not raw:
        return None
    text = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except ValueError:
        return text


def http(
    method: str,
    url: str,
    *,
    token: str | None = None,
    body: Any = None,
    idempotency_key: str | None = None,
    content_type: str | None = None,
    timeout: float = HTTP_TIMEOUT_S,
    correlation_id: str | None = None,
) -> HttpResult:
    """One HTTP call (never raises on 4xx/5xx); returns status/body/headers/elapsed ms."""
    data: bytes | None = None
    headers: dict[str, str] = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = content_type or "application/json"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    if correlation_id:
        headers["X-Correlation-Id"] = correlation_id
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            raw = resp.read()
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            status = int(resp.status)
            resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
        return HttpResult(status, _parse_body(raw), resp_headers, elapsed_ms)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        resp_headers = {str(k).lower(): str(v) for k, v in (exc.headers or {}).items()}
        return HttpResult(int(exc.code), _parse_body(raw), resp_headers, elapsed_ms)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        path = urllib.parse.urlsplit(url).path
        raise SmokeError(
            f"{method} {path} transport error after {elapsed_ms:.0f} ms: {type(exc).__name__}"
        ) from exc


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def rfc3339_utc(value: datetime) -> str:
    return (
        value.astimezone(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def _stats(values: list[float]) -> dict[str, float]:
    return {
        "min_ms": round(min(values), 1) if values else 0.0,
        "p50_ms": round(_percentile(values, 50.0), 1),
        "p95_ms": round(_percentile(values, 95.0), 1),
        "p99_ms": round(_percentile(values, 99.0), 1),
        "max_ms": round(max(values), 1) if values else 0.0,
        "mean_ms": round(sum(values) / len(values), 1) if values else 0.0,
    }


def _budget_check(
    name: str,
    samples: list[float],
    p95_budget: float,
    p99_budget: float | None = None,
    ref: str = "15.5",
) -> dict[str, float]:
    stats = _stats(samples)
    PERF_RESULTS[name] = {
        "n": len(samples),
        **stats,
        "p95_budget_ms": p95_budget,
        "p99_budget_ms": p99_budget,
    }
    ok = (
        len(samples) == PERF_N
        and stats["p95_ms"] <= p95_budget
        and (p99_budget is None or stats["p99_ms"] <= p99_budget)
    )
    detail = (
        f"n={len(samples)} p50={stats['p50_ms']}ms p95={stats['p95_ms']}ms "
        f"p99={stats['p99_ms']}ms budget p95<={p95_budget}ms"
    )
    if p99_budget is not None:
        detail += f" p99<={p99_budget}ms"
    expect(ok, name, detail, ref)
    return stats


# ---------------------------------------------------------------------------
# Configuration (read lazily after argument parsing) + URL guard
# ---------------------------------------------------------------------------


def _guarded_api_url(url: str, label: str) -> str:
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or ""
    if parsed.scheme != "https" or not (
        host == ALLOWED_HOST_SUFFIX or host.endswith("." + ALLOWED_HOST_SUFFIX)
    ):
        raise SmokeBlocked(
            f"TM-03 URL guard: refusing non-us-east-2 API URL for {label}: {url}"
        )
    return url


def _stack_output(outputs: dict[str, Any], stack: str, key: str) -> str:
    stack_outputs = outputs.get(stack)
    if not isinstance(stack_outputs, dict) or not stack_outputs.get(key):
        raise SmokeBlocked(
            f"{DEFAULT_OUTPUTS.name} has no '{stack}' output '{key}' — deploy the dev "
            "stacks first (us-east-2, AWS_PROFILE=aws-toolkit)"
        )
    return str(stack_outputs[key])


def load_config(outputs_path: Path) -> Config:
    if not outputs_path.exists():
        raise SmokeBlocked(
            f"outputs file {outputs_path} not found — deploy the dev stacks and pass "
            "--outputs (or use the default infra/cdk-outputs.dev.json)"
        )
    try:
        outputs = json.loads(outputs_path.read_text())
    except ValueError as exc:
        raise SmokeBlocked(f"outputs file {outputs_path} is not valid JSON") from exc

    domain = _stack_output(outputs, "Galaxy-dev-Identity", "UserPoolDomain")
    if ".amazoncognito.com" not in domain:
        domain = f"{domain}.auth.{REGION}.amazoncognito.com"
    pool_id = _stack_output(outputs, "Galaxy-dev-Identity", "UserPoolId")
    web_client_id = _stack_output(outputs, "Galaxy-dev-Identity", "UserPoolClientId")

    identities = outputs.get("Galaxy-dev-ComponentIdentities") or {}
    raw_publishers = identities.get("PublisherClientIds") if isinstance(identities, dict) else None
    if not raw_publishers:
        raise SmokeBlocked(
            "Galaxy-dev-ComponentIdentities outputs missing PublisherClientIds — not fully "
            "deployed"
        )
    try:
        publisher_ids = json.loads(raw_publishers) if isinstance(raw_publishers, str) else dict(raw_publishers)
    except (TypeError, ValueError) as exc:
        raise SmokeBlocked("PublisherClientIds is not a JSON object") from exc
    if not isinstance(publisher_ids, dict):
        raise SmokeBlocked("PublisherClientIds is not a JSON object")

    hub_endpoint = (
        outputs.get("Galaxy-dev-IntegrationHub", {}).get("ApiUrl")
        or outputs.get("Galaxy-dev-IntegrationHub", {}).get("ApiEndpoint")
    )
    if not hub_endpoint:
        raise SmokeBlocked("Galaxy-dev-IntegrationHub outputs missing ApiUrl — deploy it first")
    hub_base = _guarded_api_url(
        f"{str(hub_endpoint).rstrip('/')}/tmf-api/integrationHubManagement/v5",
        "integration-hub management API",
    )
    orch_base = _guarded_api_url(
        f"{_stack_output(outputs, 'Galaxy-dev-Orchestration', 'ApiEndpoint').rstrip('/')}"
        "/tmf-api/processFlowManagement/v4",
        "orchestration API",
    )
    sc_base = _guarded_api_url(
        f"{_stack_output(outputs, 'Galaxy-dev-ServiceCatalog', 'ApiEndpoint').rstrip('/')}"
        "/tmf-api/serviceCatalogManagement/v5",
        "service-catalog API",
    )
    pc_base = _guarded_api_url(
        f"{_stack_output(outputs, 'Galaxy-dev-ProductCatalog', 'ApiEndpoint').rstrip('/')}"
        "/tmf-api/productCatalogManagement/v5",
        "product-catalog API",
    )
    po_base = _guarded_api_url(
        f"{_stack_output(outputs, 'Galaxy-dev-ProductOrdering', 'ApiEndpoint').rstrip('/')}"
        "/tmf-api/productOrderingManagement/v5",
        "product-ordering API",
    )
    so_base = _guarded_api_url(
        f"{_stack_output(outputs, 'Galaxy-dev-ServiceOrdering', 'ApiEndpoint').rstrip('/')}"
        "/tmf-api/serviceOrderingManagement/v5",
        "service-ordering API",
    )

    sim_control_bases: dict[str, str] = {}
    for system_id, stack in (
        ("cosmos", "Galaxy-dev-CosmosSimulator"),
        ("oso", "Galaxy-dev-OsoSimulator"),
    ):
        stack_outputs = outputs.get(stack) or {}
        endpoint = stack_outputs.get("ApiEndpoint") if isinstance(stack_outputs, dict) else None
        if endpoint:
            sim_control_bases[system_id] = _guarded_api_url(
                f"{str(endpoint).rstrip('/')}/_sim/{system_id}",
                f"{stack} simulator control",
            )

    return Config(
        region=REGION,
        domain=domain,
        pool_id=pool_id,
        web_client_id=web_client_id,
        publisher_ids=publisher_ids,
        hub_base=hub_base,
        orch_base=orch_base,
        sc_base=sc_base,
        pc_base=pc_base,
        so_base=so_base,
        po_base=po_base,
        sim_control_bases=sim_control_bases,
        outputs=outputs,
    )


# ---------------------------------------------------------------------------
# AWS / token helpers (lazy boto3; reuse tests/integration/cognito_auth.py)
# ---------------------------------------------------------------------------


def _boto(client: str) -> Any:
    try:
        import boto3
    except ImportError as exc:
        raise SmokeBlocked(
            "boto3 is required for the operator smoke (run with the repo venv / uv sync)"
        ) from exc
    return boto3.client(client, region_name=REGION)


def secret_value(secret_name: str) -> str:
    return str(
        _boto("secretsmanager")
        .get_secret_value(SecretId=secret_name)
        .get("SecretString")
    )


def _strong_password() -> str:
    alphabet = string.ascii_letters + string.digits + "!@#$%&*"
    while True:
        candidate = "".join(secrets.choice(alphabet) for _ in range(20))
        if (
            any(c.islower() for c in candidate)
            and any(c.isupper() for c in candidate)
            and any(c.isdigit() for c in candidate)
            and any(c in "!@#$%&*" for c in candidate)
        ):
            return candidate


def _ensure_ephemeral_user(pool_id: str, username: str, group: str) -> str:
    """Create/reuse a throwaway Cognito user in ``group``; return its password."""
    from botocore.exceptions import ClientError

    cognito = _boto("cognito-idp")
    password = _strong_password()
    try:
        cognito.admin_create_user(
            UserPoolId=pool_id,
            Username=username,
            TemporaryPassword=password,
            UserAttributes=[{"Name": "email", "Value": f"{username}@galaxy-dev.example"}],
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code == "UsernameExistsException":
            pass
        elif code in ("AccessDenied", "UnauthorizedOperation", "AccessDeniedException"):
            raise SmokeBlocked(
                f"cognito-idp admin grants are required to create the throwaway user "
                f"'{username}' ({code})"
            ) from exc
        else:
            raise SmokeError(f"admin_create_user failed for '{username}' ({code})") from exc
    try:
        cognito.admin_set_user_password(
            UserPoolId=pool_id, Username=username, Password=password, Permanent=True
        )
        cognito.admin_add_user_to_group(
            UserPoolId=pool_id, Username=username, GroupName=group
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code in ("ResourceNotFoundException", "GroupDoesNotExistException"):
            raise SmokeBlocked(
                f"Cognito group '{group}' not found in the pool — deploy Galaxy-dev-Identity"
            ) from exc
        raise SmokeError(f"ephemeral user '{username}' setup failed ({code})") from exc
    return password


def _delete_user_best_effort(pool_id: str, username: str) -> None:
    from botocore.exceptions import ClientError

    try:
        _boto("cognito-idp").admin_delete_user(UserPoolId=pool_id, Username=username)
    except ClientError:
        pass


def _sign_in_user(username: str, password: str, client_id: str) -> str:
    """Programmatic USER_PASSWORD_AUTH sign-in via tests/integration/cognito_auth.py."""
    sys.path.insert(0, str(ROOT / "tests" / "integration"))
    try:
        from cognito_auth import SignInError, sign_in
    except ImportError as exc:
        raise SmokeBlocked(
            "tests/integration/cognito_auth.py is missing from the checkout"
        ) from exc
    try:
        result = sign_in(username, password, client_id, REGION)
    except SignInError as exc:
        raise SmokeError(f"programmatic sign-in as '{username}' failed: {exc}") from exc
    token = result.get("AccessToken")
    if not token:
        raise SmokeError(f"programmatic sign-in as '{username}' returned no AccessToken")
    return str(token)


def _m2m_token(domain: str, client_id: str, secret_name: str) -> str:
    secret = secret_value(secret_name)
    data = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": secret,
        }
    ).encode()
    request = urllib.request.Request(
        f"https://{domain}/oauth2/token",
        data=data,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as resp:
            payload = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        raise SmokeError(
            f"M2M client-credentials grant failed for client '{client_id}': HTTP {exc.code}"
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise SmokeError(
            f"M2M client-credentials grant transport error for client '{client_id}': "
            f"{type(exc).__name__}"
        ) from exc
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not token:
        raise SmokeError(f"M2M token response for client '{client_id}' carried no access_token")
    return str(token)


def prepare_tokens(
    cfg: Config, run: str, created_users: list[str]
) -> dict[str, str]:
    """Acquire admin/PM/IE/ops user tokens and the orchestration M2M token."""
    try:
        created_users.append(f"smoke-ie-{run}")
        ie_password = _ensure_ephemeral_user(
            cfg.pool_id, f"smoke-ie-{run}", "integrationEngineer"
        )
        created_users.append(f"smoke-ops-{run}")
        ops_password = _ensure_ephemeral_user(
            cfg.pool_id, f"smoke-ops-{run}", "orderOperations"
        )
    except Exception:
        for username in created_users:
            _delete_user_best_effort(cfg.pool_id, username)
        raise

    admin_token = _sign_in_user(
        ADMIN_USERNAME, secret_value(ADMIN_PASSWORD_SECRET), cfg.web_client_id
    )
    pm_token = _sign_in_user(
        PM_USERNAME, secret_value(PM_PASSWORD_SECRET), cfg.web_client_id
    )
    ie_token = _sign_in_user(f"smoke-ie-{run}", ie_password, cfg.web_client_id)
    ops_token = _sign_in_user(f"smoke-ops-{run}", ops_password, cfg.web_client_id)

    orch_client_id = str(cfg.publisher_ids.get("orchestration") or "")
    if not orch_client_id:
        raise SmokeBlocked(
            "Galaxy-dev-ComponentIdentities PublisherClientIds has no 'orchestration' entry"
        )
    m2m_token = _m2m_token(cfg.domain, orch_client_id, ORCHESTRATION_M2M_SECRET)

    return {
        "admin": admin_token,
        "pm": pm_token,
        "ie": ie_token,
        "ops": ops_token,
        "orch_m2m": m2m_token,
    }


# ---------------------------------------------------------------------------
# Hub registry helpers (systems / capabilities / adapters / routes)
# ---------------------------------------------------------------------------


def resolve_system(
    cfg: Config, admin_token: str, system_id: str, operation_override: str = ""
) -> RegisteredSystem:
    res = http("GET", f"{cfg.hub_base}/integrationSystem/{str(system_id)}", token=admin_token)
    if res.status != 200:
        raise SmokeBlocked(
            f"registered system '{system_id}' is not readable (HTTP {res.status}) — register "
            "the delivered cosmos/oso simulators or pass --system-a/--system-b"
        )
    body = res.body
    if not isinstance(body, dict):
        raise SmokeBlocked(f"integrationSystem/{system_id} response is not an object")
    ops = body.get("operations") or []
    if not isinstance(ops, list) or not ops:
        raise SmokeBlocked(f"registered system '{system_id}' declares no operations")

    chosen: dict[str, Any] | None = None
    if operation_override:
        for op in ops:
            if isinstance(op, dict) and op.get("name") == operation_override:
                chosen = op
                break
        if chosen is None:
            raise SmokeBlocked(
                f"registered system '{system_id}' does not declare operation "
                f"'{operation_override}'"
            )
    else:
        for op in ops:
            if isinstance(op, dict) and op.get("name") == "activateService":
                chosen = op
                break
        if chosen is None:
            for op in ops:
                if isinstance(op, dict) and op.get("completion") in ("sync", "callback", "poll"):
                    chosen = op
                    break
        if chosen is None:
            chosen = ops[0] if isinstance(ops[0], dict) else {}
    operation_name = str(chosen.get("name") or "")
    completion = str(chosen.get("completion") or "")
    if not operation_name or completion not in ("sync", "callback", "poll"):
        raise SmokeBlocked(
            f"system '{system_id}' operation selection is invalid "
            f"(name={operation_name!r} completion={completion!r})"
        )
    return RegisteredSystem(str(body.get("id") or system_id), operation_name, completion)


def discover_systems(
    cfg: Config, admin_token: str, args: argparse.Namespace, *, needs_simulators: bool
) -> dict[str, RegisteredSystem]:
    sys_a = resolve_system(cfg, admin_token, args.system_a, args.operation_a)
    sys_b = resolve_system(cfg, admin_token, args.system_b, args.operation_b)
    if sys_a.system_id == sys_b.system_id:
        raise SmokeBlocked("--system-a and --system-b must be two distinct registered systems")
    # Only legs 5 and perf run orders and count the simulators' work records.
    for system_id in (sys_a.system_id, sys_b.system_id) if needs_simulators else ():
        if system_id not in cfg.sim_control_bases:
            raise SmokeBlocked(
                f"no simulator control base is available for system '{system_id}' — the "
                "zero-outbound assertion needs the delivered Cosmos/OSO simulator stacks in "
                "infra/cdk-outputs.dev.json (use --system-a cosmos --system-b oso)"
            )
    return {"a": sys_a, "b": sys_b}


def capability_step(
    step_id: str,
    capability: str,
    depends_on: list[str],
    *,
    ponr: bool = False,
    timeout: str = "P1D",
) -> dict[str, Any]:
    return {
        "id": step_id,
        "kind": "callSystem",
        "capability": capability,
        "dependsOn": depends_on,
        "retryPolicy": dict(RETRY_ONCE),
        "timeout": timeout,
        "ponr": ponr,
    }


def fixed_system_step(
    step_id: str,
    system_id: str,
    operation: str,
    completion_mode: str,
    depends_on: list[str],
    *,
    ponr: bool = False,
    timeout: str = "P1D",
) -> dict[str, Any]:
    step: dict[str, Any] = {
        "id": step_id,
        "kind": "callSystem",
        "system": system_id,
        "operation": operation,
        "completionMode": completion_mode,
        "dependsOn": depends_on,
        "retryPolicy": dict(RETRY_ONCE),
        "timeout": timeout,
        "ponr": ponr,
    }
    if completion_mode == "poll":
        step["pollInterval"] = "PT60S"
    return step


def customer_related_party(customer_id: str) -> list[dict[str, Any]]:
    """TMF622 relatedParty; carries both nested and flat id for the context reader."""
    return [
        {
            "role": "customer",
            "@type": "RelatedPartyRefOrPartyRoleRef",
            "id": customer_id,
            "partyOrPartyRole": {"id": customer_id},
        }
    ]


def _product_order_item(
    item_id: str, pspec: str, values: dict[str, Any]
) -> dict[str, Any]:
    characteristics = [
        {
            "name": name,
            "valueType": CHARACTERISTIC_VALUE_TYPES.get(name, "string"),
            "value": value,
        }
        for name, value in values.items()
    ]
    return {
        "id": item_id,
        "action": "add",
        "product": {
            "@type": "Product",
            "productSpecification": {
                "@type": "ProductSpecificationRef",
                "id": pspec,
                "version": "1",
            },
            "productCharacteristic": characteristics,
        },
    }


def post_with_retry(
    url: str,
    token: str,
    payload: Any,
    idempotency_key: str,
    label: str,
    ref: str,
    *,
    ok: tuple[int, ...] = (200, 201),
    correlation_id: str | None = None,
) -> HttpResult:
    """POST with bounded retries on transient 5xx (cold upstream Lambdas)."""
    res: HttpResult | None = None
    for attempt in range(MAX_POST_RETRIES):
        res = http(
            "POST",
            url,
            token=token,
            body=payload,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
        )
        if res.status in ok:
            return res
        if res.status >= 500 and attempt < MAX_POST_RETRIES - 1:
            time.sleep(POST_RETRY_DELAY_S)
            continue
        require_status(res, ok, label, ref)
    assert res is not None
    require_status(res, ok, label, ref)
    return res


def seed_fulfillment_pattern(
    cfg: Config,
    admin_token: str,
    run: str,
    label: str,
    steps: list[dict[str, Any]],
) -> PlanSeed:
    """Create + publish a pattern, attach it to an active CFS, and activate a
    decomposition rule (the delivered catalog/seed shape)."""
    ref = "10.5.5"
    suffix = uuid.uuid4().hex[:8]
    try:
        res = http(
            "POST",
            f"{cfg.pc_base}/productSpecification",
            token=admin_token,
            body={
                **ARCHETYPE_DECLARATION, "name": f"Capability Routing Smoke {label} {suffix}",
                "description": f"task 4.4 operator smoke seed ({label}).",
                "familyName": f"cap-routing-smoke-{suffix}",
                "characteristics": list(DEFAULT_CHARACTERISTIC_DEFS),
            },
            idempotency_key=str(uuid.uuid4()),
        )
        body = require_entity(
            res, 201, f"seed[{label}] create productSpecification", ref
        )
        pspec = str(body["id"])
        for target in ("test", "active"):
            res = http(
                "PATCH",
                f"{cfg.pc_base}/productSpecification/{pspec}",
                token=admin_token,
                body={"lifecycleStatus": target},
                content_type="application/merge-patch+json",
            )
            require_status(res, 200, f"seed[{label}] productSpecification -> {target}", ref)

        res = http(
            "POST",
            f"{cfg.sc_base}/serviceSpecification",
            token=admin_token,
            body={
                "name": f"Capability Routing Smoke CFS {label} {suffix}",
                "description": f"task 4.4 operator smoke seed ({label}).",
                "serviceRole": "CFS",
                "characteristics": list(DEFAULT_CHARACTERISTIC_DEFS),
            },
            idempotency_key=str(uuid.uuid4()),
        )
        body = require_entity(
            res, 201, f"seed[{label}] create serviceSpecification", ref
        )
        cfs = str(body["id"])
        for target in ("test", "active"):
            res = http(
                "PATCH",
                f"{cfg.sc_base}/serviceSpecification/{cfs}",
                token=admin_token,
                body={"lifecycleStatus": target},
                content_type="application/merge-patch+json",
            )
            require_status(res, 200, f"seed[{label}] serviceSpecification -> {target}", ref)

        res = http(
            "POST",
            f"{cfg.sc_base}/fulfillmentPattern",
            token=admin_token,
            body={
                "name": f"cap-routing-smoke {label} {suffix}",
                "serviceSpecification": {"id": cfs},
                "dslVersion": "1.0",
                "steps": steps,
            },
            idempotency_key=str(uuid.uuid4()),
        )
        body = require_entity(
            res, 201, f"seed[{label}] create fulfillmentPattern", ref
        )
        pattern = str(body["id"])

        res = http(
            "PATCH",
            f"{cfg.sc_base}/fulfillmentPattern/{pattern}",
            token=admin_token,
            body={"lifecycleStatus": "test"},
            content_type="application/merge-patch+json",
        )
        require_status(res, 200, f"seed[{label}] pattern -> test", ref)

        res = http(
            "POST",
            f"{cfg.sc_base}/fulfillmentPattern/{pattern}/dryRun",
            token=admin_token,
            body={
                "sampleOrderItem": {
                    "productSpecificationVersionId": str(uuid.uuid4()),
                    "characteristics": {"bandwidthMbps": 500, "vendor": "ACME", "country": "US"},
                    "sites": [{"id": "site-a"}],
                }
            },
        )
        require_status(res, 200, f"seed[{label}] pattern dryRun", ref)

        res = http(
            "PATCH",
            f"{cfg.sc_base}/fulfillmentPattern/{pattern}",
            token=admin_token,
            body={"lifecycleStatus": "published"},
            content_type="application/merge-patch+json",
        )
        require_status(res, 200, f"seed[{label}] pattern -> published", ref)

        res = http(
            "PUT",
            f"{cfg.sc_base}/serviceSpecification/{cfs}/fulfillmentPatternRef",
            token=admin_token,
            body={"id": pattern},
        )
        require_status(res, 200, f"seed[{label}] pattern attach", ref)
        require(
            isinstance(res.body, dict) and res.body.get("fulfillable") is True,
            f"seed[{label}] CFS fulfillable after pattern attach",
            ref,
        )

        res = http(
            "POST",
            f"{cfg.sc_base}/decompositionRule",
            token=admin_token,
            body={
                "productSpecificationVersionId": pspec,
                "condition": [
                    {
                        "characteristic": "bandwidthMbps",
                        "op": "between",
                        "value": {"min": 100, "max": 1000},
                    }
                ],
                "targets": [
                    {
                        "serviceSpecificationId": cfs,
                        "serviceRole": "CFS",
                        "multiplicity": "perSite",
                        "characteristicMappings": list(DEFAULT_DECOMP_MAPPINGS),
                    }
                ],
            },
            idempotency_key=str(uuid.uuid4()),
        )
        body = require_entity(
            res, 201, f"seed[{label}] create decompositionRule", ref
        )
        rule_id = str(body["id"])
        res = http(
            "PATCH",
            f"{cfg.sc_base}/decompositionRule/{rule_id}",
            token=admin_token,
            body={"lifecycleStatus": "active"},
            content_type="application/merge-patch+json",
        )
        require_status(res, 200, f"seed[{label}] decompositionRule -> active", ref)
    except SmokeError as exc:
        check(f"seed[{label}] failed", False, str(exc)[:300], ref)
        raise
    return PlanSeed(pspec=pspec, cfs=cfs, pattern=pattern, rule_id=rule_id, label=label)


def create_order(
    cfg: Config,
    admin_token: str,
    seed: PlanSeed,
    items: list[dict[str, Any]],
    site_codes: list[str],
    related_party: list[dict[str, Any]],
    label: str,
    *,
    correlation_id: str | None = None,
) -> tuple[str, str]:
    """Place a product order and decompose it; returns (product_order_id, service_order_id)."""
    ref = "10.5.5"
    order_body: dict[str, Any] = {
        "productOrderItem": [
            _product_order_item(str(index + 1), seed.pspec, values)
            for index, values in enumerate(items)
        ],
        "place": [
            {
                "@type": "GeographicSite",
                "name": f"Site {code}",
                "code": code,
            }
            for code in site_codes
        ],
        "relatedParty": related_party,
    }
    try:
        res = post_with_retry(
            f"{cfg.po_base}/productOrder",
            admin_token,
            order_body,
            str(uuid.uuid4()),
            f"order[{label}] POST productOrder",
            ref,
            ok=(201,),
        )
        body = require_entity(res, 201, f"order[{label}] POST productOrder", ref)
        po_id = str(body["id"])

        res = post_with_retry(
            f"{cfg.so_base}/decomposition",
            admin_token,
            {"productOrderId": po_id},
            str(uuid.uuid4()),
            f"order[{label}] decomposition",
            ref,
            ok=(200, 201),
            correlation_id=correlation_id or f"smoke-cap-{label}-{uuid.uuid4().hex[:8]}",
        )
        body = res.body
        require(
            isinstance(body, dict) and body.get("id"),
            f"order[{label}] decomposition returned no id",
            ref,
            detail=f"body={_safe_body(body)}",
        )
        assert isinstance(body, dict)
        so_id = str(body["id"])
    except SmokeError as exc:
        check(f"order[{label}] creation failed", False, str(exc)[:300], ref)
        raise
    return po_id, so_id


def trigger_plan_build(
    cfg: Config,
    token: str,
    so_id: str,
    *,
    correlation_id: str | None = None,
) -> HttpResult:
    return http(
        "POST",
        f"{cfg.orch_base}/planBuildingTrigger",
        token=token,
        body={"serviceOrderId": so_id},
        idempotency_key=str(uuid.uuid4()),
        correlation_id=correlation_id,
    )


def fetch_plan(cfg: Config, token: str, plan_id: str) -> dict[str, Any]:
    res = http("GET", f"{cfg.orch_base}/processFlow/{plan_id}", token=token)
    require_status(res, 200, f"GET /processFlow/{plan_id}", "10.5.5")
    if not isinstance(res.body, dict):
        raise SmokeError(f"GET /processFlow/{plan_id} returned a non-object body")
    return res.body


def wait_for_manual_tasks(
    cfg: Config,
    token: str,
    order_id: str,
    capability: str,
    state: str,
    expected: int,
    *,
    timeout_s: float = MANUAL_TASK_WAIT_TIMEOUT_S,
) -> list[dict[str, Any]]:
    url = (
        f"{cfg.orch_base}/manualTask?orderId={urllib.parse.quote(order_id)}"
        f"&capability={urllib.parse.quote(capability)}&state={urllib.parse.quote(state)}"
        "&limit=100"
    )
    deadline = time.monotonic() + timeout_s
    last: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        res = http("GET", url, token=token)
        if res.status == 200 and isinstance(res.body, list):
            last = [task for task in res.body if isinstance(task, dict)]
            if len(last) >= expected:
                return last
        time.sleep(4)
    raise SmokeError(
        f"expected {expected} manual task(s) for order {order_id} capability '{capability}' "
        f"state '{state}', observed {len(last)} after {timeout_s:.0f}s"
    )


def simulator_record_count(cfg: Config, admin_token: str, system_id: str) -> int:
    base = cfg.sim_control_bases.get(system_id)
    if not base:
        raise SmokeBlocked(
            f"no simulator control base for system '{system_id}' — cannot assert zero outbound calls"
        )
    res = http("GET", f"{base}/workRecords?limit=1", token=admin_token)
    require_status(res, 200, f"GET workRecords ({system_id})", "10.5.5")
    total_header = res.headers.get("x-total-count")
    if total_header is not None:
        try:
            return int(total_header)
        except ValueError:
            pass
    if isinstance(res.body, dict):
        records = res.body.get("workRecords") or []
        return len(records) if isinstance(records, list) else 0
    if isinstance(res.body, list):
        return len(res.body)
    return 0


def _resolution_query_url(
    cfg: Config, capability: str, context: dict[str, str], instant: str
) -> str:
    params: dict[str, str] = {"capability": capability, "instant": instant}
    params.update(context)
    return f"{cfg.hub_base}/capabilityResolution?{urllib.parse.urlencode(params)}"


def _expect_automated_resolution(
    cfg: Config,
    token: str,
    *,
    capability: str,
    context: dict[str, str],
    instant: str,
    adapter_id: str,
    rule_id: str,
    rule_version: int,
    system: RegisteredSystem,
    label: str,
    ref: str,
) -> None:
    res = http("GET", _resolution_query_url(cfg, capability, context, instant), token=token)
    body = expect_status(res, 200, label, f"status={res.status}", ref)
    ok = (
        isinstance(body, dict)
        and body.get("capability") == capability
        and body.get("adapterKind") == "automated"
        and body.get("adapterId") == adapter_id
        and body.get("routingRuleId") == rule_id
        and body.get("routingRuleVersion") == rule_version
        and body.get("systemId") == system.system_id
        and body.get("operation") == system.operation
        and body.get("completionMode") == system.completion
        and body.get("instant") == body.get("resolvedAt")
        and str(body.get("instant", "")).endswith("Z")
    )
    expect(
        ok,
        label,
        f"adapter={body.get('adapterId') if isinstance(body, dict) else ''} "
        f"rule={body.get('routingRuleId') if isinstance(body, dict) else ''} "
        f"v={body.get('routingRuleVersion') if isinstance(body, dict) else ''}",
        ref,
    )


def _expect_manual_resolution(
    cfg: Config,
    token: str,
    *,
    capability: str,
    context: dict[str, str],
    instant: str,
    label: str,
    ref: str,
) -> None:
    res = http("GET", _resolution_query_url(cfg, capability, context, instant), token=token)
    body = expect_status(res, 200, label, f"status={res.status}", ref)
    ok = (
        isinstance(body, dict)
        and body.get("capability") == capability
        and body.get("adapterKind") == "manual"
        and body.get("instant") == body.get("resolvedAt")
        and str(body.get("instant", "")).endswith("Z")
        and not body.get("adapterId")
        and not body.get("routingRuleId")
        and not body.get("systemId")
        and not body.get("operation")
        and not body.get("completionMode")
    )
    expect(ok, label, f"kind={body.get('adapterKind') if isinstance(body, dict) else ''}", ref)


# ---------------------------------------------------------------------------
# CloudWatch Logs resolution call counter (hub router logs, never values)
# ---------------------------------------------------------------------------


def resolve_hub_router_log_target() -> HubLogTarget:
    lam = _boto("lambda")
    names: list[str] = []
    marker: str | None = None
    while True:
        kwargs: dict[str, Any] = {"MaxItems": 50}
        if marker:
            kwargs["Marker"] = marker
        resp = lam.list_functions(**kwargs)
        for fn in resp.get("Functions", []):
            name = str(fn.get("FunctionName", ""))
            if name.startswith("Galaxy-dev-IntegrationHub") and "Router" in name:
                names.append(name)
        marker = resp.get("NextMarker")
        if not marker:
            break
    if not names:
        raise SmokeError(
            "could not resolve the integration-hub router Lambda (Galaxy-dev-IntegrationHub "
            "RouterFunction not found in this account/region)"
        )
    function_name = sorted(names)[0]
    log_group = ""
    try:
        config = lam.get_function_configuration(FunctionName=function_name)
        log_group = str((config.get("LoggingConfig") or {}).get("LogGroup") or "")
    except Exception:
        log_group = ""
    if not log_group:
        log_group = f"/aws/lambda/{function_name}"
    return HubLogTarget(function_name, log_group)


def _count_resolution_request_events(events: list[dict[str, Any]]) -> int:
    count = 0
    for event in events:
        message = str(event.get("message") or "")
        try:
            parsed = json.loads(message)
        except ValueError:
            continue
        if not isinstance(parsed, dict):
            continue
        if parsed.get("message") != "request received":
            continue
        path = str(parsed.get("path") or "")
        method = str(parsed.get("method") or "")
        if method == "GET" and path.endswith("/capabilityResolution"):
            count += 1
    return count


def count_resolution_calls(
    log_group: str,
    start_ms: int,
    expected: int,
    *,
    settle_s: float = LOG_SETTLE_S,
    timeout_s: float = LOG_WAIT_TIMEOUT_S,
) -> int:
    """Count POST-auth resolution request logs from ``start_ms`` onward.

    Polls until the count reaches ``expected`` and the settle window has
    passed (or, for expected=0, until the settle window passes and the log
    delivery has caught up). Returns the observed count.
    """
    logs = _boto("logs")
    started = time.monotonic()
    deadline = started + timeout_s
    count = 0
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            resp = logs.filter_log_events(
                logGroupName=log_group,
                startTime=start_ms,
                filterPattern="capabilityResolution",
                limit=500,
            )
            count = _count_resolution_request_events(resp.get("events", []))
            last_error = None
        except Exception as exc:  # noqa: BLE001 — surface below if it never succeeds
            last_error = exc
            time.sleep(LOG_POLL_INTERVAL_S)
            continue
        elapsed = time.monotonic() - started
        if count > expected:
            return count
        if elapsed >= settle_s and (expected == 0 or count >= expected):
            return count
        time.sleep(LOG_POLL_INTERVAL_S)
    if last_error is not None:
        raise SmokeError(
            f"CloudWatch log query failed for {log_group}: {type(last_error).__name__}"
        )
    return count


# ---------------------------------------------------------------------------
# Leg 1 — §10.5 row 1: integrationEngineer capability/adapter/route CRUD
# ---------------------------------------------------------------------------


def leg_1_integration_engineer_crud(
    cfg: Config,
    tokens: dict[str, str],
    systems: dict[str, RegisteredSystem],
    run: str,
    state: dict[str, Any],
) -> None:
    ie = tokens["ie"]
    sys_a = systems["a"]
    ref = "10.5.1"
    cap_name = f"crudCapability{run}"

    res = http(
        "POST",
        f"{cfg.hub_base}/capability",
        token=ie,
        body={"name": cap_name, "description": "task 4.4 deploy smoke CRUD capability"},
        idempotency_key=str(uuid.uuid4()),
    )
    body = expect_status(
        res, 201, "§10.5.1 IE POST /capability -> 201", f"status={res.status}", ref
    )
    expect(
        isinstance(body, dict)
        and body.get("id")
        and body.get("name") == cap_name
        and body.get("@type") == "Capability",
        "§10.5.1 capability resource shape (id/href/@type/name)",
        f"name={cap_name}",
        ref,
    )
    expect(
        bool(res.headers.get("location")),
        "§10.5.1 POST /capability returns a Location header",
        f"location={res.headers.get('location', '')[:80]}",
        ref,
    )
    require(isinstance(body, dict) and body.get("id"), "§10.5.1 capability id missing", ref)
    cap_id = str(body["id"])
    state["leg1"] = {"capability_id": cap_id, "capability_name": cap_name}

    res = http("GET", f"{cfg.hub_base}/capability/{cap_id}", token=ie)
    body = expect_status(
        res, 200, "§10.5.1 IE GET /capability/{id} -> 200", f"status={res.status}", ref
    )
    expect(
        isinstance(body, dict) and str(body.get("id")) == cap_id,
        "§10.5.1 capability read returns the created resource",
        f"id={body.get('id') if isinstance(body, dict) else ''}",
        ref,
    )

    res = http("GET", f"{cfg.hub_base}/capability?limit=100", token=ie)
    body = expect_status(
        res, 200, "§10.5.1 IE GET /capability -> 200", f"status={res.status}", ref
    )
    items = body.get("capability") if isinstance(body, dict) else None
    expect(
        isinstance(items, list)
        and any(isinstance(item, dict) and str(item.get("id")) == cap_id for item in items),
        "§10.5.1 capability collection includes the created capability",
        f"items={len(items) if isinstance(items, list) else 0}",
        ref,
    )
    expect(
        "x-total-count" in res.headers and "x-result-count" in res.headers,
        "§10.5.1 capability collection carries TMF630 paging headers",
        f"headers={sorted(k for k in res.headers if 'count' in k)}",
        ref,
    )

    res = http(
        "POST",
        f"{cfg.hub_base}/capabilityAdapter",
        token=ie,
        body={"capability": cap_name, "systemId": sys_a.system_id, "operation": sys_a.operation},
        idempotency_key=str(uuid.uuid4()),
    )
    body = expect_status(
        res, 201, "§10.5.1 IE POST /capabilityAdapter -> 201", f"status={res.status}", ref
    )
    expect(
        isinstance(body, dict)
        and body.get("id")
        and body.get("capability") == cap_name
        and body.get("systemId") == sys_a.system_id
        and body.get("operation") == sys_a.operation,
        "§10.5.1 adapter resource shape/values",
        f"system={sys_a.system_id} operation={sys_a.operation}",
        ref,
    )
    require(isinstance(body, dict) and body.get("id"), "§10.5.1 adapter id missing", ref)
    adapter_id = str(body["id"])
    state["leg1"]["adapter_id"] = adapter_id

    res = http("GET", f"{cfg.hub_base}/capabilityAdapter/{adapter_id}", token=ie)
    body = expect_status(
        res,
        200,
        "§10.5.1 IE GET /capabilityAdapter/{id} -> 200",
        f"status={res.status}",
        ref,
    )
    expect(
        isinstance(body, dict) and str(body.get("id")) == adapter_id,
        "§10.5.1 adapter read returns the created adapter",
        f"id={body.get('id') if isinstance(body, dict) else ''}",
        ref,
    )

    res = http(
        "GET",
        f"{cfg.hub_base}/capabilityAdapter?capability={urllib.parse.quote(cap_name)}&limit=100",
        token=ie,
    )
    body = expect_status(
        res, 200, "§10.5.1 IE GET /capabilityAdapter?capability=... -> 200", f"status={res.status}", ref
    )
    adapters = body.get("capabilityAdapter") if isinstance(body, dict) else None
    expect(
        isinstance(adapters, list)
        and any(isinstance(item, dict) and str(item.get("id")) == adapter_id for item in adapters),
        "§10.5.1 adapter collection filter returns the adapter",
        f"items={len(adapters) if isinstance(adapters, list) else 0}",
        ref,
    )

    now = utc_now()
    effective_from = rfc3339_utc(now - timedelta(hours=1))
    effective_to = rfc3339_utc(now + timedelta(days=365))
    res = http(
        "POST",
        f"{cfg.hub_base}/capabilityRoute",
        token=ie,
        body={
            "capability": cap_name,
            "conditions": {"vendor": "ACME", "region": "US"},
            "priority": 10,
            "adapterId": adapter_id,
            "effectiveFrom": effective_from,
        },
        idempotency_key=str(uuid.uuid4()),
    )
    body = expect_status(
        res, 201, "§10.5.1 IE POST /capabilityRoute -> 201", f"status={res.status}", ref
    )
    expect(
        isinstance(body, dict)
        and body.get("id")
        and body.get("version") == 1
        and body.get("capability") == cap_name
        and body.get("adapterId") == adapter_id,
        "§10.5.1 route created as version 1 bound to the adapter",
        f"priority={body.get('priority') if isinstance(body, dict) else ''}",
        ref,
    )
    require(isinstance(body, dict) and body.get("id"), "§10.5.1 route id missing", ref)
    route_id = str(body["id"])

    res = http("GET", f"{cfg.hub_base}/capabilityRoute/{route_id}", token=ie)
    body = expect_status(
        res,
        200,
        "§10.5.1 IE GET /capabilityRoute/{id} -> 200",
        f"status={res.status}",
        ref,
    )
    expect(
        isinstance(body, dict) and body.get("version") == 1,
        "§10.5.1 route read returns version 1",
        f"version={body.get('version') if isinstance(body, dict) else ''}",
        ref,
    )

    res = http(
        "PATCH",
        f"{cfg.hub_base}/capabilityRoute/{route_id}",
        token=ie,
        body={"effectiveTo": effective_to},
        content_type="application/merge-patch+json",
    )
    body = expect_status(
        res,
        200,
        "§10.5.1 IE PATCH /capabilityRoute/{id} -> 200 (new version)",
        f"status={res.status}",
        ref,
    )
    expect(
        isinstance(body, dict)
        and body.get("version") == 2
        and body.get("effectiveTo") == effective_to,
        "§10.5.1 route patch produced version 2 with the new effectiveTo",
        f"version={body.get('version') if isinstance(body, dict) else ''}",
        ref,
    )

    res = http(
        "GET", f"{cfg.hub_base}/capabilityRoute/{route_id}/versions?limit=50", token=ie
    )
    body = expect_status(
        res,
        200,
        "§10.5.1 IE GET /capabilityRoute/{id}/versions -> 200",
        f"status={res.status}",
        ref,
    )
    versions = body.get("capabilityRouteVersion") if isinstance(body, dict) else None
    version_numbers = {
        int(item.get("version"))
        for item in (versions or [])
        if isinstance(item, dict) and item.get("version") is not None
    }
    expect(
        isinstance(versions, list) and version_numbers.issuperset({1, 2}),
        "§10.5.1 route versions returns immutable v1 and v2",
        f"versions={sorted(version_numbers)}",
        ref,
    )

    resolution_url = _resolution_query_url(
        cfg,
        cap_name,
        {"vendor": "ACME", "region": "US"},
        rfc3339_utc(now),
    )
    res = http("GET", resolution_url, token=ie)
    body = expect_status(
        res,
        200,
        "§10.5.1 IE GET /capabilityResolution -> 200",
        f"status={res.status}",
        ref,
    )
    expect(
        isinstance(body, dict)
        and body.get("adapterKind") == "automated"
        and body.get("adapterId") == adapter_id
        and body.get("routingRuleId") == route_id
        and body.get("routingRuleVersion") == 2
        and body.get("systemId") == sys_a.system_id
        and body.get("operation") == sys_a.operation
        and body.get("completionMode") == sys_a.completion
        and body.get("instant") == body.get("resolvedAt")
        and str(body.get("instant", "")).endswith("Z"),
        "§10.5.1 resolution returns the winning adapter/rule/system/operation with instant==resolvedAt",
        f"kind={body.get('adapterKind') if isinstance(body, dict) else ''}",
        ref,
    )
    state["leg1"]["route_id"] = route_id


# ---------------------------------------------------------------------------
# Leg 2 — §10.5 row 2: CPM 403 and no-token 401 on hub + manual-task routes
# ---------------------------------------------------------------------------


def leg_2_cpm_and_unauthenticated_guards(
    cfg: Config,
    tokens: dict[str, str],
    systems: dict[str, RegisteredSystem],
    run: str,
    state: dict[str, Any],
) -> None:
    pm = tokens["pm"]
    sys_a = systems["a"]
    ref = "10.5.2"
    leg1 = state.get("leg1") or {}
    probe_cap = str(leg1.get("capability_name") or "capabilityResolutionProbe")
    probe_cap_id = str(
        leg1.get("capability_id") or "00000000-0000-4000-8000-000000000000"
    )
    probe_adapter_id = str(
        leg1.get("adapter_id") or "00000000-0000-4000-8000-000000000000"
    )
    body_adapter = {
        "capability": probe_cap,
        "systemId": sys_a.system_id,
        "operation": sys_a.operation,
    }
    body_route = {
        "capability": probe_cap,
        "conditions": {"vendor": "ACME", "region": "US"},
        "priority": 1,
        "adapterId": probe_adapter_id,
        "effectiveFrom": rfc3339_utc(utc_now() - timedelta(hours=1)),
    }
    denied_requests: tuple[tuple[str, str, str, Any, bool], ...] = (
        ("POST /capability", "POST", f"{cfg.hub_base}/capability", {"name": f"cpmDenied{run}"}, True),
        ("GET /capability", "GET", f"{cfg.hub_base}/capability?limit=10", None, False),
        ("GET /capability/{id}", "GET", f"{cfg.hub_base}/capability/{probe_cap_id}", None, False),
        (
            "POST /capabilityAdapter",
            "POST",
            f"{cfg.hub_base}/capabilityAdapter",
            body_adapter,
            True,
        ),
        ("GET /capabilityAdapter", "GET", f"{cfg.hub_base}/capabilityAdapter?limit=10", None, False),
        ("POST /capabilityRoute", "POST", f"{cfg.hub_base}/capabilityRoute", body_route, True),
        ("GET /capabilityRoute", "GET", f"{cfg.hub_base}/capabilityRoute?limit=10", None, False),
        (
            "GET /capabilityResolution",
            "GET",
            _resolution_query_url(
                cfg, probe_cap, {"vendor": "ACME", "region": "US"}, rfc3339_utc(utc_now())
            ),
            None,
            False,
        ),
        ("GET /manualTask", "GET", f"{cfg.orch_base}/manualTask?limit=10", None, False),
        (
            "POST /manualTask/{id}/completion",
            "POST",
            f"{cfg.orch_base}/manualTask/00000000-0000-4000-8000-000000000001/completion",
            {"completionData": {"serialNumber": "SN-DENIED"}},
            True,
        ),
    )
    for label, method, url, body, needs_idem in denied_requests:
        kwargs: dict[str, Any] = {"token": pm}
        if body is not None:
            kwargs["body"] = body
        if needs_idem:
            kwargs["idempotency_key"] = str(uuid.uuid4())
        res = http(method, url, **kwargs)
        expect_tmf(
            res,
            403,
            f"§10.5.2 customerProjectManager {label} -> 403 TMF",
            ref,
        )

    unauthenticated_requests: tuple[tuple[str, str, str, Any, bool], ...] = (
        ("GET /capability", "GET", f"{cfg.hub_base}/capability?limit=10", None, False),
        ("POST /capability", "POST", f"{cfg.hub_base}/capability", {"name": f"anonDenied{run}"}, True),
        (
            "GET /capabilityResolution",
            "GET",
            _resolution_query_url(
                cfg, probe_cap, {"vendor": "ACME", "region": "US"}, rfc3339_utc(utc_now())
            ),
            None,
            False,
        ),
        ("GET /manualTask", "GET", f"{cfg.orch_base}/manualTask?limit=10", None, False),
        (
            "POST /manualTask/{id}/completion",
            "POST",
            f"{cfg.orch_base}/manualTask/00000000-0000-4000-8000-000000000001/completion",
            {"completionData": {"serialNumber": "SN-ANON"}},
            True,
        ),
    )
    for label, method, url, body, needs_idem in unauthenticated_requests:
        kwargs2: dict[str, Any] = {}
        if body is not None:
            kwargs2["body"] = body
        if needs_idem:
            kwargs2["idempotency_key"] = str(uuid.uuid4())
        res = http(method, url, **kwargs2)
        expect_tmf(
            res,
            401,
            f"§10.5.2 no token {label} -> 401 TMF",
            ref,
        )


# ---------------------------------------------------------------------------
# Leg 3 — §10.5 row 3: orchestration M2M resolution 200 / capability create 403
# ---------------------------------------------------------------------------


def leg_3_orchestration_m2m_resolution(
    cfg: Config,
    tokens: dict[str, str],
    systems: dict[str, RegisteredSystem],
    run: str,
    state: dict[str, Any],
) -> None:
    m2m = tokens["orch_m2m"]
    ref = "10.5.3"
    leg1 = state.get("leg1") or {}
    cap_name = str(leg1.get("capability_name") or "")
    if not cap_name:
        expect(
            False,
            "§10.5.3 orchestration M2M GET /capabilityResolution -> 200",
            "leg 1 did not create a registered capability to resolve",
            ref,
        )
        return
    res = http(
        "GET",
        _resolution_query_url(
            cfg, cap_name, {"vendor": "ACME", "region": "US"}, rfc3339_utc(utc_now())
        ),
        token=m2m,
    )
    body = expect_status(
        res,
        200,
        "§10.5.3 orchestration M2M GET /capabilityResolution -> 200",
        f"status={res.status}",
        ref,
    )
    expect(
        isinstance(body, dict)
        and body.get("capability") == cap_name
        and body.get("adapterKind") in ("automated", "manual")
        and body.get("instant") == body.get("resolvedAt"),
        "§10.5.3 M2M resolution response shape (capability/adapterKind/instant)",
        f"kind={body.get('adapterKind') if isinstance(body, dict) else ''}",
        ref,
    )

    res = http(
        "POST",
        f"{cfg.hub_base}/capability",
        token=m2m,
        body={"name": f"m2mDenied{run}", "description": "must be denied"},
        idempotency_key=str(uuid.uuid4()),
    )
    expect_tmf(
        res,
        403,
        "§10.5.3 orchestration M2M POST /capability -> 403 TMF",
        ref,
    )

    res = http("GET", f"{cfg.hub_base}/capability?limit=10", token=m2m)
    expect_tmf(
        res,
        403,
        "§10.5.3 orchestration M2M GET /capability -> 403 TMF (least privilege)",
        ref,
    )


# ---------------------------------------------------------------------------
# Leg 4 — §10.5 row 4: fail-closed mapping (unit-test-only 503 path guard)
# ---------------------------------------------------------------------------


def leg_4_policy_store_outage_mapping(
    cfg: Config,
    tokens: dict[str, str],
    systems: dict[str, RegisteredSystem],
    run: str,
    state: dict[str, Any],
) -> None:
    ref = "10.5.4"
    forced = os.environ.get("GALAXY_POLICY_FORCE_FAIL", "")
    expect(
        forced.strip().lower() not in ("1", "true", "yes"),
        "§10.5.4 GALAXY_POLICY_FORCE_FAIL is unit-test-only and NOT enabled for this dev smoke",
        f"env={forced!r}",
        ref,
    )
    for label, method, url in (
        ("hub GET /capability", "GET", f"{cfg.hub_base}/capability?limit=1"),
        ("orchestration GET /manualTask", "GET", f"{cfg.orch_base}/manualTask?limit=1"),
    ):
        res = http(method, url, token="not-a-valid-jwt")
        expect_tmf(
            res,
            401,
            f"§10.5.4 fail-closed invalid token {label} -> 401 TMF (never access; "
            "policy-store 503 path is unit-test covered per design §10.5 row 4)",
            ref,
        )


# ---------------------------------------------------------------------------
# Leg 5 — §10.5 row 5 / Demo story
# ---------------------------------------------------------------------------


def leg_5_demo_path(
    cfg: Config,
    tokens: dict[str, str],
    systems: dict[str, RegisteredSystem],
    run: str,
    state: dict[str, Any],
) -> None:
    ie = tokens["ie"]
    admin = tokens["admin"]
    ops = tokens["ops"]
    sys_a = systems["a"]
    sys_b = systems["b"]
    ref = "10.5.5"

    def _create_demo_capability(name: str, description: str, operation_label: str) -> str:
        res = http(
            "POST",
            f"{cfg.hub_base}/capability",
            token=ie,
            body={"name": name, "description": description},
            idempotency_key=str(uuid.uuid4()),
        )
        body = expect_status(
            res, 201, operation_label, f"status={res.status}", ref
        )
        require(
            isinstance(body, dict) and body.get("id"),
            f"{operation_label} returned no id",
            ref,
        )
        return str(body["id"])

    def _create_demo_adapter(capability: str, system: RegisteredSystem, label: str) -> str:
        res = http(
            "POST",
            f"{cfg.hub_base}/capabilityAdapter",
            token=ie,
            body={
                "capability": capability,
                "systemId": system.system_id,
                "operation": system.operation,
            },
            idempotency_key=str(uuid.uuid4()),
        )
        body = expect_status(res, 201, label, f"status={res.status}", ref)
        require(isinstance(body, dict) and body.get("id"), f"{label} returned no id", ref)
        return str(body["id"])

    def _create_demo_route(
        capability: str,
        conditions: dict[str, str],
        priority: int,
        adapter_id: str,
        effective_from: str,
        label: str,
    ) -> str:
        res = http(
            "POST",
            f"{cfg.hub_base}/capabilityRoute",
            token=ie,
            body={
                "capability": capability,
                "conditions": conditions,
                "priority": priority,
                "adapterId": adapter_id,
                "effectiveFrom": effective_from,
            },
            idempotency_key=str(uuid.uuid4()),
        )
        body = expect_status(res, 201, label, f"status={res.status}", ref)
        require(
            isinstance(body, dict)
            and body.get("id")
            and body.get("version") == 1,
            f"{label} returned no id/version 1",
            ref,
        )
        return str(body["id"])

    activate_cap = f"activateService{run}"
    provision_cap = f"provisionDevice{run}"
    _create_demo_capability(
        activate_cap,
        "task 4.4 demo activation capability",
        "§10.5.5 demo register capability activateService -> 201",
    )
    _create_demo_capability(
        provision_cap,
        "task 4.4 demo device provisioning capability (manual fallback)",
        "§10.5.5 demo register capability provisionDevice -> 201",
    )

    adapter_a = _create_demo_adapter(
        activate_cap, sys_a, "§10.5.5 demo adapter A (system A operation) -> 201"
    )
    adapter_b = _create_demo_adapter(
        activate_cap, sys_b, "§10.5.5 demo adapter B (system B operation) -> 201"
    )
    expect(
        adapter_a != adapter_b,
        "§10.5.5 demo registers two distinct adapters for activateService",
        f"a={adapter_a[:8]} b={adapter_b[:8]}",
        ref,
    )

    context_conditions = {"vendor": "ACME", "region": "US"}
    demo_context = {
        "vendor": "ACME",
        "region": "US",
        "customerId": "customer-b",
    }
    route_r1_id = _create_demo_route(
        activate_cap,
        context_conditions,
        20,
        adapter_a,
        rfc3339_utc(utc_now() - timedelta(hours=1)),
        "§10.5.5 demo effective-dated route R1 (ACME/US priority 20 -> adapter A) -> 201",
    )
    route_r1_version = 1

    steps = [
        capability_step("device", provision_cap, []),
        capability_step("activate", activate_cap, ["device"]),
    ]
    seed = seed_fulfillment_pattern(cfg, admin, run, "demo", steps)
    state["demo"] = {
        "activate_cap": activate_cap,
        "provision_cap": provision_cap,
        "adapter_a": adapter_a,
        "adapter_b": adapter_b,
        "route_r1": route_r1_id,
        "seed": seed,
    }

    related = customer_related_party("customer-b")
    before_counts = {
        system_id: simulator_record_count(cfg, admin, system_id)
        for system_id in (sys_a.system_id, sys_b.system_id)
    }
    po1, so1 = create_order(
        cfg,
        admin,
        seed,
        items=[{"vendor": "ACME", "country": "US", "bandwidthMbps": 500}],
        site_codes=["site-beta"],
        related_party=related,
        label="demo-1",
        correlation_id=f"smoke-demo-1-{run}",
    )
    build1 = trigger_plan_build(
        cfg, admin, so1, correlation_id=f"smoke-demo-1-{run}"
    )
    body1 = expect_status(
        build1,
        200,
        "§10.5.5 demo order 1 plan build trigger -> 200",
        f"status={build1.status}",
        ref,
    )
    require(
        isinstance(body1, dict) and body1.get("id"),
        "§10.5.5 order 1 plan id missing",
        ref,
    )
    plan1_id = str(body1["id"])
    plan1 = fetch_plan(cfg, admin, plan1_id)
    jobs1 = [job for job in (plan1.get("job") or []) if isinstance(job, dict)]
    require(
        len(jobs1) == 2,
        "§10.5.5 demo order 1 plan has two items (device + activate)",
        ref,
        detail=f"jobs={len(jobs1)}",
    )
    device_job = next((job for job in jobs1 if job.get("stepId") == "device"), None)
    activate_job = next((job for job in jobs1 if job.get("stepId") == "activate"), None)
    require(
        isinstance(device_job, dict) and isinstance(activate_job, dict),
        "§10.5.5 demo order 1 plan has device and activate jobs",
        ref,
    )
    assert isinstance(device_job, dict) and isinstance(activate_job, dict)

    tasks1 = wait_for_manual_tasks(
        cfg, ops, po1, provision_cap, "open", 1, timeout_s=MANUAL_TASK_WAIT_TIMEOUT_S
    )
    expect(
        len(tasks1) == 1,
        "§10.5.5 unmatched capability creates exactly one open manual task",
        f"open={len(tasks1)}",
        ref,
    )
    task1 = tasks1[0]
    task1_id = str(task1.get("id") or "")
    require(task1_id, "§10.5.5 manual task id missing", ref)

    res_task_get = http("GET", f"{cfg.orch_base}/manualTask/{task1_id}", token=ops)
    task_body = expect_status(
        res_task_get,
        200,
        "§10.5.5 order operations reads the manual task -> 200",
        f"status={res_task_get.status}",
        ref,
    )
    expect(
        isinstance(task_body, dict)
        and task_body.get("state") == "open"
        and task_body.get("capability") == provision_cap
        and task_body.get("productOrderId") == po1
        and task_body.get("siteId") == "site-beta"
        and "completionData" not in task_body,
        "§10.5.5 ManualTask carries capability/order/site refs and no completionData",
        f"state={task_body.get('state') if isinstance(task_body, dict) else ''}",
        ref,
    )

    plan1 = fetch_plan(cfg, admin, plan1_id)
    jobs1 = [job for job in (plan1.get("job") or []) if isinstance(job, dict)]
    device_job = next((job for job in jobs1 if job.get("stepId") == "device"), None)
    activate_job = next((job for job in jobs1 if job.get("stepId") == "activate"), None)
    require(
        isinstance(device_job, dict) and isinstance(activate_job, dict),
        "§10.5.5 demo order 1 jobs present after manual task creation",
        ref,
    )
    assert isinstance(device_job, dict) and isinstance(activate_job, dict)

    expect(
        device_job.get("capability") == provision_cap
        and device_job.get("adapterKind") == "manual"
        and device_job.get("manualTaskId") == task1_id
        and not device_job.get("adapterId")
        and not device_job.get("routingRuleId")
        and not device_job.get("systemId")
        and not device_job.get("operation"),
        "§10.5.5 manual fallback item is pinned to manual adapter with no ids and a manualTaskId",
        f"manualTaskId={task1_id[:8]}",
        ref,
    )
    expect(
        activate_job.get("capability") == activate_cap
        and activate_job.get("adapterKind") == "automated"
        and activate_job.get("adapterId") == adapter_a
        and activate_job.get("routingRuleId") == route_r1_id
        and activate_job.get("systemId") == sys_a.system_id
        and activate_job.get("operation") == sys_a.operation,
        "§10.5.5 order 1 activate item resolved by context to adapter A (rule R1)",
        f"adapter={str(activate_job.get('adapterId'))[:8]} rule={str(activate_job.get('routingRuleId'))[:8]}",
        ref,
    )

    _expect_automated_resolution(
        cfg,
        ie,
        capability=activate_cap,
        context=demo_context | {"productSpecificationId": seed.pspec},
        instant=rfc3339_utc(utc_now()),
        adapter_id=adapter_a,
        rule_id=route_r1_id,
        rule_version=route_r1_version,
        system=sys_a,
        label="§10.5.5 resolve activateService by context -> adapter A / rule R1",
        ref=ref,
    )
    _expect_manual_resolution(
        cfg,
        ie,
        capability=provision_cap,
        context=demo_context | {"productSpecificationId": seed.pspec},
        instant=rfc3339_utc(utc_now()),
        label="§10.5.5 resolve provisionDevice (no matching route) -> manual with no ids",
        ref=ref,
    )

    after_counts = {
        system_id: simulator_record_count(cfg, admin, system_id)
        for system_id in (sys_a.system_id, sys_b.system_id)
    }
    deltas = {
        system_id: after_counts[system_id] - before_counts.get(system_id, 0)
        for system_id in after_counts
    }
    expect(
        all(delta == 0 for delta in deltas.values()),
        "§10.5.5 manual fallback makes zero outbound calls (simulator workRecords delta 0)",
        f"delta={deltas}",
        ref,
    )

    now2 = utc_now()
    r2_effective = rfc3339_utc(now2)
    pre_r2_instant = rfc3339_utc(now2 - timedelta(seconds=1))
    route_r2_id = _create_demo_route(
        activate_cap,
        context_conditions,
        10,
        adapter_b,
        r2_effective,
        "§10.5.5 demo new route R2 (ACME/US priority 10 -> adapter B) -> 201",
    )

    _expect_automated_resolution(
        cfg,
        ie,
        capability=activate_cap,
        context=demo_context | {"productSpecificationId": seed.pspec},
        instant=pre_r2_instant,
        adapter_id=adapter_a,
        rule_id=route_r1_id,
        rule_version=route_r1_version,
        system=sys_a,
        label="§10.5.5 effective-dated window: instant before R2 effectiveFrom picks R1/adapter A",
        ref=ref,
    )
    _expect_automated_resolution(
        cfg,
        ie,
        capability=activate_cap,
        context=demo_context | {"productSpecificationId": seed.pspec},
        instant=r2_effective,
        adapter_id=adapter_b,
        rule_id=route_r2_id,
        rule_version=1,
        system=sys_b,
        label="§10.5.5 new rule R2 takes effect at its effectiveFrom (half-open start) -> adapter B",
        ref=ref,
    )

    plan1_after_r2 = fetch_plan(cfg, admin, plan1_id)
    jobs1_after_r2 = [
        job for job in (plan1_after_r2.get("job") or []) if isinstance(job, dict)
    ]
    activate_after_r2 = next(
        (job for job in jobs1_after_r2 if job.get("stepId") == "activate"), None
    )
    require(
        isinstance(activate_after_r2, dict),
        "§10.5.5 order 1 activate job missing after R2",
        ref,
    )
    assert isinstance(activate_after_r2, dict)
    expect(
        activate_after_r2.get("adapterId") == adapter_a
        and activate_after_r2.get("routingRuleId") == route_r1_id
        and activate_after_r2.get("systemId") == sys_a.system_id,
        "§10.5.5 in-flight order 1 item keeps pinned routing (adapter A/R1) after R2 takes effect",
        f"adapter={str(activate_after_r2.get('adapterId'))[:8]} rule={str(activate_after_r2.get('routingRuleId'))[:8]}",
        ref,
    )

    serial = f"SN-{run}"
    res_complete = http(
        "POST",
        f"{cfg.orch_base}/manualTask/{task1_id}/completion",
        token=ops,
        body={"completionData": {"serialNumber": serial}},
        idempotency_key=str(uuid.uuid4()),
    )
    completed_body = expect_status(
        res_complete,
        200,
        "§10.5.5 order operations completes the manual task with a serial number -> 200",
        f"status={res_complete.status}",
        ref,
    )
    expect(
        isinstance(completed_body, dict)
        and completed_body.get("state") == "completed"
        and str(completed_body.get("id")) == task1_id
        and "completionData" not in completed_body,
        "§10.5.5 completion returns the completed ManualTask without completionData",
        f"state={completed_body.get('state') if isinstance(completed_body, dict) else ''}",
        ref,
    )

    deadline = time.monotonic() + DEPENDENT_START_TIMEOUT_S
    activate_state: Any = None
    activate_job_after: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        res_plan = http("GET", f"{cfg.orch_base}/processFlow/{plan1_id}", token=admin)
        if res_plan.status == 200 and isinstance(res_plan.body, dict):
            jobs_now = [
                job
                for job in (res_plan.body.get("job") or [])
                if isinstance(job, dict)
            ]
            candidate = next(
                (job for job in jobs_now if job.get("stepId") == "activate"), None
            )
            if isinstance(candidate, dict):
                activate_state = candidate.get("state")
                activate_job_after = candidate
                if activate_state in ("running", "waiting", "completed"):
                    break
        time.sleep(4)
    expect(
        activate_state in ("running", "waiting", "completed"),
        "§10.5.5 manual task completion starts the dependent activate item",
        f"activate state={activate_state}",
        ref,
    )
    require(
        isinstance(activate_job_after, dict),
        "§10.5.5 activate job missing after completion",
        ref,
    )
    assert isinstance(activate_job_after, dict)
    expect(
        activate_job_after.get("adapterId") == adapter_a
        and activate_job_after.get("routingRuleId") == route_r1_id,
        "§10.5.5 order 1 item keeps pinned adapter A/R1 through execution after R2",
        f"adapter={str(activate_job_after.get('adapterId'))[:8]}",
        ref,
    )

    res_job = http("GET", f"{cfg.orch_base}/job/{device_job['id']}", token=ops)
    job_body = expect_status(
        res_job,
        200,
        "§10.5.5 authorized job read returns the completed manual plan item -> 200",
        f"status={res_job.status}",
        ref,
    )
    expect(
        isinstance(job_body, dict)
        and job_body.get("completionData") == {"serialNumber": serial}
        and job_body.get("capability") == provision_cap
        and job_body.get("adapterKind") == "manual",
        "§10.5.5 completion data is stored on the plan item and returned by the authorized job read",
        "completionData matches serialNumber",
        ref,
    )

    po2, so2 = create_order(
        cfg,
        admin,
        seed,
        items=[{"vendor": "ACME", "country": "US", "bandwidthMbps": 500}],
        site_codes=["site-next"],
        related_party=related,
        label="demo-2",
        correlation_id=f"smoke-demo-2-{run}",
    )
    build2 = trigger_plan_build(
        cfg, admin, so2, correlation_id=f"smoke-demo-2-{run}"
    )
    body2 = expect_status(
        build2,
        200,
        "§10.5.5 demo next order plan build trigger -> 200",
        f"status={build2.status}",
        ref,
    )
    require(
        isinstance(body2, dict) and body2.get("id"),
        "§10.5.5 order 2 plan id missing",
        ref,
    )
    plan2_id = str(body2["id"])
    plan2 = fetch_plan(cfg, admin, plan2_id)
    jobs2 = [job for job in (plan2.get("job") or []) if isinstance(job, dict)]
    activate_job2 = next(
        (job for job in jobs2 if job.get("stepId") == "activate"), None
    )
    require(
        isinstance(activate_job2, dict),
        "§10.5.5 order 2 activate job missing",
        ref,
    )
    assert isinstance(activate_job2, dict)
    expect(
        activate_job2.get("capability") == activate_cap
        and activate_job2.get("adapterKind") == "automated"
        and activate_job2.get("adapterId") == adapter_b
        and activate_job2.get("routingRuleId") == route_r2_id
        and activate_job2.get("systemId") == sys_b.system_id
        and activate_job2.get("operation") == sys_b.operation,
        "§10.5.5 next order picks up the new adapter B/R2 with no deploy",
        f"adapter={str(activate_job2.get('adapterId'))[:8]} rule={str(activate_job2.get('routingRuleId'))[:8]}",
        ref,
    )
    expect(
        all(job.get("patternId") == seed.pattern for job in jobs2)
        and jobs1
        and jobs2
        and jobs1[0].get("patternVersion") == jobs2[0].get("patternVersion"),
        "§10.5.5 next order uses the same pattern/version (no new workflow)",
        f"pattern={seed.pattern[:8]} version={jobs2[0].get('patternVersion') if jobs2 else ''}",
        ref,
    )

    fixed_steps = [
        fixed_system_step(
            "fixed",
            sys_a.system_id,
            sys_a.operation,
            sys_a.completion,
            [],
        )
    ]
    fixed_seed = seed_fulfillment_pattern(cfg, admin, run, "fixed", fixed_steps)
    po_fixed, so_fixed = create_order(
        cfg,
        admin,
        fixed_seed,
        items=[{"vendor": "ACME", "country": "US", "bandwidthMbps": 500}],
        site_codes=["site-fixed"],
        related_party=related,
        label="fixed",
        correlation_id=f"smoke-fixed-{run}",
    )
    build_fixed = trigger_plan_build(
        cfg, admin, so_fixed, correlation_id=f"smoke-fixed-{run}"
    )
    body_fixed = expect_status(
        build_fixed,
        200,
        "§10.5.5 fixed-system pattern plan build trigger -> 200",
        f"status={build_fixed.status}",
        ref,
    )
    require(
        isinstance(body_fixed, dict) and body_fixed.get("id"),
        "§10.5.5 fixed-system plan id missing",
        ref,
    )
    plan_fixed = fetch_plan(cfg, admin, str(body_fixed["id"]))
    jobs_fixed = [job for job in (plan_fixed.get("job") or []) if isinstance(job, dict)]
    require(
        len(jobs_fixed) == 1,
        "§10.5.5 fixed-system pattern plan has one item",
        ref,
        detail=f"jobs={len(jobs_fixed)}",
    )
    fixed_job = jobs_fixed[0]
    expect(
        fixed_job.get("stepId") == "fixed"
        and not fixed_job.get("capability")
        and not fixed_job.get("adapterKind")
        and not fixed_job.get("adapterId")
        and not fixed_job.get("routingRuleId")
        and not fixed_job.get("systemId")
        and not fixed_job.get("operation")
        and not fixed_job.get("manualTaskId"),
        "§10.5.5 fixed-system pattern remains unchanged (no capability routing fields on its job)",
        f"stepId={fixed_job.get('stepId')}",
        ref,
    )


# ---------------------------------------------------------------------------
# Performance leg — §15.5 timing budgets + resolution call counts
# ---------------------------------------------------------------------------


def _perf_seed_simple_capability_adapter_route(
    cfg: Config,
    ie_token: str,
    capability: str,
    sys: RegisteredSystem,
    route_conditions: dict[str, str],
    ref: str = "15.5",
) -> tuple[str, str]:
    eff_from = rfc3339_utc(utc_now() - timedelta(hours=1))
    res = http(
        "POST",
        f"{cfg.hub_base}/capability",
        token=ie_token,
        body={"name": capability, "description": "§15.5 performance harness capability"},
        idempotency_key=str(uuid.uuid4()),
    )
    cap_body = require_entity(res, 201, f"perf setup create capability {capability}", ref)
    res = http(
        "POST",
        f"{cfg.hub_base}/capabilityAdapter",
        token=ie_token,
        body={
            "capability": capability,
            "systemId": sys.system_id,
            "operation": sys.operation,
        },
        idempotency_key=str(uuid.uuid4()),
    )
    adapter_body = require_entity(
        res, 201, f"perf setup create adapter for {capability}", ref
    )
    adapter_id = str(adapter_body["id"])
    res = http(
        "POST",
        f"{cfg.hub_base}/capabilityRoute",
        token=ie_token,
        body={
            "capability": capability,
            "conditions": route_conditions,
            "priority": 1,
            "adapterId": adapter_id,
            "effectiveFrom": eff_from,
        },
        idempotency_key=str(uuid.uuid4()),
    )
    require_status(res, 201, f"perf setup create route for {capability}", ref)
    return str(cap_body["id"]), adapter_id


def _perf_crud_once(
    cfg: Config,
    ie_token: str,
    sys: RegisteredSystem,
    name: str,
    eff_from: str,
    ref: str,
) -> dict[str, float]:
    timings: dict[str, float] = {}
    res = http(
        "POST",
        f"{cfg.hub_base}/capability",
        token=ie_token,
        body={"name": name, "description": "§15.5 CRUD timing"},
        idempotency_key=str(uuid.uuid4()),
    )
    cap_body = require_entity(res, 201, f"CRUD capability.create ({name})", ref)
    timings["capability.create"] = res.elapsed_ms
    cap_id = str(cap_body["id"])

    res = http("GET", f"{cfg.hub_base}/capability/{cap_id}", token=ie_token)
    require_status(res, 200, f"CRUD capability.read ({name})", ref)
    timings["capability.read"] = res.elapsed_ms

    res = http(
        "POST",
        f"{cfg.hub_base}/capabilityAdapter",
        token=ie_token,
        body={"capability": name, "systemId": sys.system_id, "operation": sys.operation},
        idempotency_key=str(uuid.uuid4()),
    )
    adapter_body = require_entity(res, 201, f"CRUD adapter.create ({name})", ref)
    timings["adapter.create"] = res.elapsed_ms
    adapter_id = str(adapter_body["id"])

    res = http("GET", f"{cfg.hub_base}/capabilityAdapter/{adapter_id}", token=ie_token)
    require_status(res, 200, f"CRUD adapter.read ({name})", ref)
    timings["adapter.read"] = res.elapsed_ms

    res = http(
        "POST",
        f"{cfg.hub_base}/capabilityRoute",
        token=ie_token,
        body={
            "capability": name,
            "conditions": {},
            "priority": 1,
            "adapterId": adapter_id,
            "effectiveFrom": eff_from,
        },
        idempotency_key=str(uuid.uuid4()),
    )
    route_body = require_entity(res, 201, f"CRUD route.create ({name})", ref)
    timings["route.create"] = res.elapsed_ms
    route_id = str(route_body["id"])

    res = http("GET", f"{cfg.hub_base}/capabilityRoute/{route_id}", token=ie_token)
    require_status(res, 200, f"CRUD route.read ({name})", ref)
    timings["route.read"] = res.elapsed_ms

    res = http(
        "PATCH",
        f"{cfg.hub_base}/capabilityRoute/{route_id}",
        token=ie_token,
        body={"conditions": {"vendor": "ACME"}},
        content_type="application/merge-patch+json",
    )
    require_status(res, 200, f"CRUD route.patch ({name})", ref)
    timings["route.patch"] = res.elapsed_ms
    return timings


def _timed_plan_build(
    cfg: Config,
    admin_token: str,
    seed: PlanSeed,
    items: list[dict[str, Any]],
    label: str,
    ref: str,
) -> tuple[float, str]:
    po_id, so_id = create_order(
        cfg,
        admin_token,
        seed,
        items,
        ["site-perf"],
        customer_related_party("customer-b"),
        label=label,
        correlation_id=f"smoke-{label}",
    )
    res = trigger_plan_build(cfg, admin_token, so_id, correlation_id=f"smoke-{label}")
    if res.status != 200 or not isinstance(res.body, dict) or not res.body.get("id"):
        check(
            f"plan build timing {label}",
            False,
            f"status={res.status} body={_safe_body(res.body)}",
            ref,
        )
        raise SmokeError(f"plan build timing {label} failed")
    return res.elapsed_ms, str(res.body["id"])


def leg_perf(
    cfg: Config,
    tokens: dict[str, str],
    systems: dict[str, RegisteredSystem],
    run: str,
    state: dict[str, Any],
) -> None:
    ie = tokens["ie"]
    admin = tokens["admin"]
    ops = tokens["ops"]
    sys_a = systems["a"]
    sys_b = systems["b"]
    ref = "15.5"

    # ------------------------------------------------------------------
    # 1) Resolution query timing (p95 <= 250 ms, p99 <= 500 ms)
    # ------------------------------------------------------------------
    resolve_cap = f"perfResolve{run}"
    resolve_cap_id, resolve_adapter_id = _perf_seed_simple_capability_adapter_route(
        cfg, ie, resolve_cap, sys_a, {}, ref
    )
    resolve_url = _resolution_query_url(
        cfg,
        resolve_cap,
        {"vendor": "ACME", "region": "US", "customerId": "customer-b"},
        rfc3339_utc(utc_now()),
    )
    for _ in range(PERF_WARMUP):
        warm = http("GET", resolve_url, token=ie)
        require_status(warm, 200, "perf resolution warm-up", ref)
    resolution_samples: list[float] = []
    for index in range(PERF_N):
        res = http("GET", resolve_url, token=ie)
        ok = (
            res.status == 200
            and isinstance(res.body, dict)
            and res.body.get("adapterKind") == "automated"
            and res.body.get("adapterId") == resolve_adapter_id
        )
        if not ok:
            check(
                f"§15.5 resolution sample {index} status/body",
                False,
                f"status={res.status} body={_safe_body(res.body)}",
                ref,
            )
            raise SmokeError("resolution timing sample failed")
        resolution_samples.append(res.elapsed_ms)
    _budget_check(
        "§15.5 resolution query p95 <= 250 ms / p99 <= 500 ms",
        resolution_samples,
        RESOLUTION_P95_MS,
        RESOLUTION_P99_MS,
        ref,
    )

    # ------------------------------------------------------------------
    # 2) Capability/adapter/route CRUD timing (p95 <= 500 ms, p99 <= 1 s)
    # ------------------------------------------------------------------
    eff_from = rfc3339_utc(utc_now() - timedelta(hours=1))
    _perf_crud_once(cfg, ie, sys_a, f"perfCrudWarm{run}", eff_from, ref)
    crud_samples: dict[str, list[float]] = {
        key: []
        for key in (
            "capability.create",
            "capability.read",
            "adapter.create",
            "adapter.read",
            "route.create",
            "route.read",
            "route.patch",
        )
    }
    for index in range(PERF_N):
        timings = _perf_crud_once(
            cfg, ie, sys_a, f"perfCrud{run}{index:02d}", eff_from, ref
        )
        for key, value in timings.items():
            crud_samples[key].append(value)
    for key, samples in crud_samples.items():
        _budget_check(
            f"§15.5 CRUD {key} p95 <= 500 ms / p99 <= 1000 ms",
            samples,
            CRUD_P95_MS,
            CRUD_P99_MS,
            ref,
        )

    # ------------------------------------------------------------------
    # 3) Manual-task read (p95 <= 300 ms) + completion (p95 <= 700 / p99 <= 1.5 s)
    # ------------------------------------------------------------------
    manual_cap = f"perfManual{run}"
    res = http(
        "POST",
        f"{cfg.hub_base}/capability",
        token=ie,
        body={"name": manual_cap, "description": "§15.5 manual fallback capability"},
        idempotency_key=str(uuid.uuid4()),
    )
    require_entity(res, 201, "perf setup create manual capability", ref)
    manual_seed = seed_fulfillment_pattern(
        cfg,
        admin,
        run,
        "perf-manual",
        [capability_step("manual", manual_cap, [])],
    )
    task_total = PERF_N + PERF_WARMUP
    site_codes = [f"perf-site-{index:02d}" for index in range(task_total)]
    po_manual, so_manual = create_order(
        cfg,
        admin,
        manual_seed,
        items=[{"vendor": "ACME", "country": "US", "bandwidthMbps": 500}],
        site_codes=site_codes,
        related_party=customer_related_party("customer-b"),
        label="perf-manual",
        correlation_id=f"smoke-perf-manual-{run}",
    )
    build_manual = trigger_plan_build(
        cfg, admin, so_manual, correlation_id=f"smoke-perf-manual-{run}"
    )
    require_status(build_manual, 200, "perf manual order plan build", ref)
    manual_plan_id = (
        str(build_manual.body.get("id"))
        if isinstance(build_manual.body, dict) and build_manual.body.get("id")
        else ""
    )
    require(manual_plan_id, "perf manual order plan id missing", ref)
    manual_tasks = wait_for_manual_tasks(
        cfg,
        ops,
        po_manual,
        manual_cap,
        "open",
        task_total,
        timeout_s=MANUAL_TASK_WAIT_TIMEOUT_S,
    )
    expect(
        len(manual_tasks) == task_total,
        "§15.5 perf manual order created N+warmup open manual tasks",
        f"open={len(manual_tasks)} expected={task_total}",
        ref,
    )
    require(
        len(manual_tasks) >= task_total,
        "§15.5 not enough open manual tasks for completion timing",
        ref,
    )

    read_task_id = str(manual_tasks[0]["id"])
    for _ in range(PERF_WARMUP):
        warm = http("GET", f"{cfg.orch_base}/manualTask/{read_task_id}", token=ops)
        require_status(warm, 200, "perf manual-task read warm-up", ref)
    read_samples: list[float] = []
    for index in range(PERF_N):
        res = http("GET", f"{cfg.orch_base}/manualTask/{read_task_id}", token=ops)
        if res.status != 200 or not isinstance(res.body, dict) or res.body.get("id") != read_task_id:
            check(
                f"§15.5 manual-task read sample {index} status/body",
                False,
                f"status={res.status} body={_safe_body(res.body)}",
                ref,
            )
            raise SmokeError("manual-task read timing sample failed")
        read_samples.append(res.elapsed_ms)
    _budget_check(
        "§15.5 manual-task read p95 <= 300 ms",
        read_samples,
        MANUAL_TASK_READ_P95_MS,
        None,
        ref,
    )

    for index in range(PERF_WARMUP):
        task = manual_tasks[index]
        res = http(
            "POST",
            f"{cfg.orch_base}/manualTask/{task['id']}/completion",
            token=ops,
            body={"completionData": {"serialNumber": f"SN-WARM-{index:02d}"}},
            idempotency_key=str(uuid.uuid4()),
        )
        require_status(res, 200, "perf completion warm-up", ref)
    completion_samples: list[float] = []
    for index in range(PERF_N):
        task = manual_tasks[PERF_WARMUP + index]
        res = http(
            "POST",
            f"{cfg.orch_base}/manualTask/{task['id']}/completion",
            token=ops,
            body={"completionData": {"serialNumber": f"SN-PERF-{index:02d}"}},
            idempotency_key=str(uuid.uuid4()),
        )
        ok = (
            res.status == 200
            and isinstance(res.body, dict)
            and res.body.get("state") == "completed"
            and "completionData" not in res.body
        )
        if not ok:
            check(
                f"§15.5 completion sample {index} status/body",
                False,
                f"status={res.status} state={res.body.get('state') if isinstance(res.body, dict) else ''}",
                ref,
            )
            raise SmokeError("completion timing sample failed")
        completion_samples.append(res.elapsed_ms)
    _budget_check(
        "§15.5 completion command p95 <= 700 ms / p99 <= 1500 ms",
        completion_samples,
        COMPLETION_P95_MS,
        COMPLETION_P99_MS,
        ref,
    )

    # ------------------------------------------------------------------
    # 4) Plan-build overhead (<= 500 ms p95) for 10 distinct contexts
    #    and call-count assertions (one per distinct pair, dedupe, 0 on duplicate)
    # ------------------------------------------------------------------
    perf_plan_cap = f"perfPlan{run}"
    _, plan_adapter_id = _perf_seed_simple_capability_adapter_route(
        cfg, ie, perf_plan_cap, sys_a, {}, ref
    )
    cap_pattern_seed = seed_fulfillment_pattern(
        cfg,
        admin,
        run,
        "perf-plan-cap",
        [capability_step("plan", perf_plan_cap, [])],
    )
    fixed_pattern_seed = seed_fulfillment_pattern(
        cfg,
        admin,
        run,
        "perf-plan-fixed",
        [fixed_system_step("fixed", sys_a.system_id, sys_a.operation, sys_a.completion, [])],
    )

    distinct_items = [
        {"vendor": f"V{index:02d}", "country": "US", "bandwidthMbps": 500}
        for index in range(PLAN_BUILD_DISTINCT_CONTEXTS)
    ]
    identical_items = [
        {"vendor": "ACME", "country": "US", "bandwidthMbps": 500}
        for _ in range(2)
    ]

    try:
        log_target = resolve_hub_router_log_target()
    except SmokeError as exc:
        check(
            "§15.5 resolution call-count probe (hub router log group)",
            False,
            str(exc)[:300],
            ref,
        )
        raise

    # 4a) 10 distinct (capability, context) pairs -> exactly 10 resolution calls
    time.sleep(CALL_COUNT_PRE_DELAY_S)
    distinct_start_ms = int(time.time() * 1000) - 1000
    po_distinct, so_distinct = create_order(
        cfg,
        admin,
        cap_pattern_seed,
        distinct_items,
        ["site-plan"],
        customer_related_party("customer-b"),
        label="perf-distinct",
        correlation_id=f"smoke-perf-distinct-{run}",
    )
    build_distinct = trigger_plan_build(
        cfg, admin, so_distinct, correlation_id=f"smoke-perf-distinct-{run}"
    )
    require_status(build_distinct, 200, "perf distinct-context plan build", ref)
    distinct_plan_id = (
        str(build_distinct.body.get("id"))
        if isinstance(build_distinct.body, dict) and build_distinct.body.get("id")
        else ""
    )
    require(distinct_plan_id, "perf distinct-context plan id missing", ref)
    plan_distinct = fetch_plan(cfg, admin, distinct_plan_id)
    jobs_distinct = [
        job for job in (plan_distinct.get("job") or []) if isinstance(job, dict)
    ]
    expect(
        len(jobs_distinct) == PLAN_BUILD_DISTINCT_CONTEXTS
        and all(
            job.get("capability") == perf_plan_cap
            and job.get("adapterKind") == "automated"
            and job.get("adapterId") == plan_adapter_id
            for job in jobs_distinct
        ),
        "§15.5 distinct-context plan has 10 capability items pinned to the adapter",
        f"jobs={len(jobs_distinct)}",
        ref,
    )
    count_distinct = count_resolution_calls(
        log_target.log_group,
        distinct_start_ms,
        PLAN_BUILD_DISTINCT_CONTEXTS,
    )
    expect(
        count_distinct == PLAN_BUILD_DISTINCT_CONTEXTS,
        "§15.5 call count: 10 distinct (capability, context) pairs -> exactly 10 resolution calls",
        f"observed={count_distinct}",
        ref,
    )

    # 4b) duplicate (capability, context) pairs -> deduped to exactly 1 call
    time.sleep(CALL_COUNT_PRE_DELAY_S)
    dedupe_start_ms = int(time.time() * 1000) - 1000
    po_dupe, so_dupe = create_order(
        cfg,
        admin,
        cap_pattern_seed,
        identical_items,
        ["site-plan"],
        customer_related_party("customer-b"),
        label="perf-dedupe",
        correlation_id=f"smoke-perf-dedupe-{run}",
    )
    build_dupe = trigger_plan_build(
        cfg, admin, so_dupe, correlation_id=f"smoke-perf-dedupe-{run}"
    )
    require_status(build_dupe, 200, "perf dedupe plan build", ref)
    dupe_plan_id = (
        str(build_dupe.body.get("id"))
        if isinstance(build_dupe.body, dict) and build_dupe.body.get("id")
        else ""
    )
    require(dupe_plan_id, "perf dedupe plan id missing", ref)
    plan_dupe = fetch_plan(cfg, admin, dupe_plan_id)
    jobs_dupe = [job for job in (plan_dupe.get("job") or []) if isinstance(job, dict)]
    expect(
        len(jobs_dupe) == 2
        and all(job.get("capability") == perf_plan_cap for job in jobs_dupe),
        "§15.5 dedupe plan has two items for the same capability/context",
        f"jobs={len(jobs_dupe)}",
        ref,
    )
    count_dedupe = count_resolution_calls(
        log_target.log_group, dedupe_start_ms, 1
    )
    expect(
        count_dedupe == 1,
        "§15.5 call count: duplicate (capability, context) pairs -> one resolution call",
        f"observed={count_dedupe}",
        ref,
    )

    # 4c) duplicate plan-build trigger -> zero resolution calls
    time.sleep(CALL_COUNT_PRE_DELAY_S)
    duplicate_trigger_start_ms = int(time.time() * 1000) - 1000
    build_again = trigger_plan_build(
        cfg, admin, so_dupe, correlation_id=f"smoke-perf-dup-trigger-{run}"
    )
    require_status(build_again, 200, "perf duplicate plan-build trigger", ref)
    expect(
        isinstance(build_again.body, dict)
        and str(build_again.body.get("id")) == dupe_plan_id,
        "§15.5 duplicate plan-build trigger returns the original plan",
        f"plan={str(build_again.body.get('id'))[:8] if isinstance(build_again.body, dict) else ''}",
        ref,
    )
    count_zero = count_resolution_calls(
        log_target.log_group, duplicate_trigger_start_ms, 0
    )
    expect(
        count_zero == 0,
        "§15.5 call count: duplicate plan-build trigger -> zero resolution calls",
        f"observed={count_zero}",
        ref,
    )

    # 4d) Plan-build timing: N warm builds with capability steps (10 distinct
    #     contexts) vs N warm fixed-system builds; overhead p95 <= 500 ms.
    _timed_plan_build(cfg, admin, cap_pattern_seed, distinct_items, "perf-warm-cap", ref)
    _timed_plan_build(cfg, admin, fixed_pattern_seed, distinct_items, "perf-warm-base", ref)
    cap_build_ms: list[float] = []
    base_build_ms: list[float] = []
    first_cap_plan_id = ""
    first_base_plan_id = ""
    for index in range(PERF_N):
        cap_ms, cap_plan_id = _timed_plan_build(
            cfg, admin, cap_pattern_seed, distinct_items, f"perf-plan-cap-{index:02d}", ref
        )
        cap_build_ms.append(cap_ms)
        if index == 0:
            first_cap_plan_id = cap_plan_id
        base_ms, base_plan_id = _timed_plan_build(
            cfg, admin, fixed_pattern_seed, distinct_items, f"perf-plan-base-{index:02d}", ref
        )
        base_build_ms.append(base_ms)
        if index == 0:
            first_base_plan_id = base_plan_id

    if first_cap_plan_id:
        cap_plan = fetch_plan(cfg, admin, first_cap_plan_id)
        cap_jobs = [job for job in (cap_plan.get("job") or []) if isinstance(job, dict)]
        expect(
            len(cap_jobs) == PLAN_BUILD_DISTINCT_CONTEXTS
            and all(
                job.get("capability") == perf_plan_cap
                and job.get("adapterKind") == "automated"
                and job.get("adapterId") == plan_adapter_id
                for job in cap_jobs
            ),
            "§15.5 plan build with capability steps pins 10 distinct-context items",
            f"jobs={len(cap_jobs)}",
            ref,
        )
    if first_base_plan_id:
        base_plan = fetch_plan(cfg, admin, first_base_plan_id)
        base_jobs = [job for job in (base_plan.get("job") or []) if isinstance(job, dict)]
        expect(
            len(base_jobs) == PLAN_BUILD_DISTINCT_CONTEXTS
            and all(
                not job.get("capability")
                and not job.get("adapterKind")
                and not job.get("adapterId")
                for job in base_jobs
            ),
            "§15.5 plan build with fixed-system steps has no capability routing fields",
            f"jobs={len(base_jobs)}",
            ref,
        )

    cap_stats = _stats(cap_build_ms)
    base_stats = _stats(base_build_ms)
    PERF_RESULTS["plan_build_samples"] = {
        "capability_steps": {"n": len(cap_build_ms), **cap_stats},
        "fixed_system_steps": {"n": len(base_build_ms), **base_stats},
    }
    overhead_ms = [cap - base for cap, base in zip(cap_build_ms, base_build_ms)]
    _budget_check(
        "§15.5 plan build p95 overhead for 10 distinct contexts <= 500 ms",
        overhead_ms,
        PLAN_BUILD_OVERHEAD_P95_MS,
        None,
        ref,
    )

    # Touch sys_b so the two-system assumption of the harness is explicit.
    _ = sys_b
    _ = resolve_cap_id
    _ = manual_plan_id


# ---------------------------------------------------------------------------
# CLI + main
# ---------------------------------------------------------------------------


def _help_epilog() -> str:
    legs = "\n".join(f"  {leg_id:>4}  {title}" for leg_id, title in LEGS)
    budgets = "\n".join(f"  {name}: {description}" for name, description in BUDGET_ROWS)
    return (
        "Smoke legs (design.md §10.5):\n"
        f"{legs}\n\n"
        "Timing budgets (design.md §15.5, N=20 warm Lambda, p50/p95/p99):\n"
        f"{budgets}\n\n"
        "Environment (required for real runs, not for --help):\n"
        "  AWS_PROFILE=aws-toolkit, region us-east-2, deployed dev stacks,\n"
        "  infra/cdk-outputs.dev.json (read lazily after argument parsing).\n\n"
        "Examples:\n"
        "  python3 scripts/smoke_capability_routing.py --help\n"
        "  AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_capability_routing.py\n"
        "  AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_capability_routing.py --legs 1,2,3,4,5\n"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="smoke_capability_routing.py",
        description=(
            "Operator-gated deploy smoke and performance harness for add-capability-registry "
            "(task 4.4). NOT run in build; needs a deployed dev environment in us-east-2 and "
            "AWS_PROFILE=aws-toolkit. Reads infra/cdk-outputs.dev.json lazily after argument "
            "parsing; --help needs no network or AWS credentials."
        ),
        epilog=_help_epilog(),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--outputs",
        default=str(DEFAULT_OUTPUTS),
        help=f"Stack outputs JSON (default: {DEFAULT_OUTPUTS})",
    )
    parser.add_argument(
        "--legs",
        default="all",
        help="Comma-separated legs to run: 1,2,3,4,5,perf or all (default: all)",
    )
    parser.add_argument(
        "--system-a",
        default="cosmos",
        help="First registered system id for adapters (default: cosmos)",
    )
    parser.add_argument(
        "--operation-a",
        default="",
        help="Operation on system-a (default: activateService if declared, else first)",
    )
    parser.add_argument(
        "--system-b",
        default="oso",
        help="Second registered system id for adapters (default: oso)",
    )
    parser.add_argument(
        "--operation-b",
        default="",
        help="Operation on system-b (default: activateService if declared, else first)",
    )
    parser.add_argument(
        "--run-id",
        default=None,
        help="Short alphanumeric run suffix for unique names (default: random 8 hex chars)",
    )
    parser.add_argument(
        "--keep-users",
        action="store_true",
        help="Do not delete the throwaway Cognito users (smoke-ie-<run>, smoke-ops-<run>)",
    )
    parser.add_argument(
        "--results",
        default="",
        help="Optional path to write a JSON results summary (checks + perf stats; no secrets)",
    )
    return parser


def _parse_leg_selection(raw: str) -> tuple[str, ...]:
    value = raw.strip().lower()
    if value == "all" or value == "":
        return LEG_ORDER
    selected: list[str] = []
    for part in value.split(","):
        token = part.strip()
        if token not in LEG_ORDER:
            raise SmokeBlocked(
                f"unknown leg '{token}' — choose from {', '.join(LEG_ORDER)} or 'all'"
            )
        if token not in selected:
            selected.append(token)
    return tuple(leg_id for leg_id in LEG_ORDER if leg_id in selected)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    run_uuid = uuid.uuid4().hex[:8]
    run = args.run_id if args.run_id else run_uuid
    if not run.isalnum():
        print("ERROR: --run-id must be alphanumeric", file=sys.stderr)
        return 2

    created_users: list[str] = []
    pool_id = ""
    try:
        cfg = load_config(Path(args.outputs))
        pool_id = cfg.pool_id
        try:
            selected_legs = _parse_leg_selection(args.legs)
        except SmokeBlocked as exc:
            print(f"BLOCKED: {exc}", file=sys.stderr)
            return 2
        tokens = prepare_tokens(cfg, run, created_users)
        systems = discover_systems(
            cfg,
            tokens["admin"],
            args,
            needs_simulators=bool({"5", "perf"} & set(selected_legs)),
        )

        state: dict[str, Any] = {"run": run}
        runners: dict[str, Callable[[Config, dict[str, str], dict[str, RegisteredSystem], str, dict[str, Any]], None]] = {
            "1": leg_1_integration_engineer_crud,
            "2": leg_2_cpm_and_unauthenticated_guards,
            "3": leg_3_orchestration_m2m_resolution,
            "4": leg_4_policy_store_outage_mapping,
            "5": leg_5_demo_path,
            "perf": leg_perf,
        }
        for leg_id in selected_legs:
            print(f"\n=== LEG {leg_id} ===", flush=True)
            try:
                runners[leg_id](cfg, tokens, systems, run, state)
            except SmokeBlocked:
                raise
            except SmokeError as exc:
                check(f"leg {leg_id} aborted", False, str(exc)[:400], "")
            except Exception as exc:  # noqa: BLE001 — contain unexpected errors as FAIL
                check(
                    f"leg {leg_id} unexpected error",
                    False,
                    f"unexpected {type(exc).__name__}",
                    "",
                )
    except SmokeBlocked as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2
    finally:
        if not args.keep_users and pool_id:
            for username in created_users:
                _delete_user_best_effort(pool_id, username)

    failed = [entry for entry in CHECKS if not entry["ok"]]
    passed = len(CHECKS) - len(failed)
    print(f"\n{passed}/{len(CHECKS)} checks passed")
    if failed:
        print("FAILED:")
        for entry in failed:
            print(f"  - {entry['name']}: {entry['detail'][:200]}")
    if args.results:
        payload = {"run": run, "checks": CHECKS, "perf": PERF_RESULTS}
        Path(args.results).write_text(json.dumps(payload, indent=2))
        print(f"results written to {args.results}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

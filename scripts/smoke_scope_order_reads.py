#!/usr/bin/env python3
"""Dev smoke gate and performance harness for scope-order-reads-to-assigned-customers (task 7.1).

Covers every live acceptance leg of the change against the deployed dev
environment (Stage 11 operator gate) and the offline ``--self-check`` against
an in-process fake API (no network, no AWS):

1. live-derived seed expectations (no hard-coded snapshot): the admin
   (unrestricted) product-order read is paged through (limit up to 1000) and
   grouped by ``relatedParty`` role customer id; service orders are paged
   through and resolved through their originating product order's effective
   customer references (admin-derived, revision chains included); projection
   own rows = admin-derived customer-bearing own rows and inherited rows =
   admin-derived revisions without own references whose supplemented order has
   effective customers (0 on current dev), asserted against the shared
   Foundation DSQL counts; measured distributions are reported as info, not a
   fixed snapshot, and the semantic invariants must hold;
2. existing-seed discovery: ``po-a`` (customer-a), ``po-b`` (customer-b) and
   ``po-n`` (no customer reference) are discovered from the admin product-order
   read. No order submission happens, so no CPQ simulator ``targetUrl`` repoint
   is needed. If an order-submit leg is ever added it MUST point the CPQ
   simulator ``targetUrl`` at ProductOrdering and restore the previous value
   afterwards, as ``scripts/smoke_pm_assignment_and_checklists.py`` does;
3. ``galaxy-pm`` (assigned to ``customer-a``): admin-derived expectations for
   the product list total/result counts and every item ``customer-a``, offset
   50/limit 50 page count derived from the scope total, and a scoped
   ``state=inProgress`` product list total derived from the admin paging
   (``X-Total-Count`` equals the admin-derived customer-a inProgress count and
   every item is inProgress customer-a); ``GET /productOrder/{po-a}`` 200;
   ``po-b`` and ``po-n`` 403 with TMF ``Error`` keys only, no order data and
   no count headers; service list total derived from customer-a effective
   service orders;
4. unrestricted and machine readers: admin and ``orderOperations`` product
   list totals, ``orderOperations`` and admin service list totals and the
   service-ordering M2M Client product/service totals all equal the
   admin-derived all-order counts; ``auditRecord`` PM 403 and
   ``orderOperations`` 200;
5. Portal-linked reads: pick a customer-a project's milestone-linked order ids
   and classify each from admin reads: in-scope (carries the project's
   customer) asserts ``galaxy-pm`` 200; existing no-customer/out-of-scope
   asserts 403 TMF ``Error``; an id absent from the admin product read is
   classified unknown by an admin GET /productOrder/{id} and, when that admin
   read is 404, asserts ``galaxy-pm`` GET /productOrder/{id} returns 404 TMF
   ``Error`` with no order data or count headers (recorded as ``unknown_404``);
   the leg records ``in_scope_200``, ``out_scope_403_ok`` and ``unknown_404``
   counts and the customer-a umbrella/child fixture counts as info (0 on
   current dev — absence never fails by itself);
6. the test-only policy outage path is not enabled in dev: CloudFormation
   ``describe_stack_resources`` per ordering stack (with a truncated-prefix
   Lambda-name fallback tolerant of CDK 64-character truncation) selects both
   ordering API Lambdas and asserts ``GALAXY_POLICY_FORCE_FAIL`` and
   ``GALAXY_CEDAR_TARGET_ANY_MODE`` are absent;
7. TM-04 live assertions against real Verified Permissions: ``containsAny``
   allows an assigned multi-customer target set, denies a disjoint set and the
   empty target set, allows an unrestricted/mixed-role user and a Client. If
   the operator is unsupported the check fails, records it and routes the
   ``_CONTAINS_ANY = False`` no-sentinel fallback to ``backend-developer``;
8. performance measurement (baseline-adjusted service latency): for each
   ordering API host a same-run unauthenticated 401 baseline (1 warm-up + >=
   30 measured GETs to the collection URL host) is measured, then one warm-up
   and >= 30 measured requests per shape (product collection limit=50, product
   collection limit=1000, product single order, product item relationships,
   service collection limit=50, service single order) with monotonic
   ``time.perf_counter_ns()`` timing around the HTTP round trip; each sample
   is adjusted by ``max(0, sample - baseline p50)`` and adjusted p50/p95 are
   compared with the NFR targets (collection adjusted p50 <= 200 ms, adjusted
   p95 <= 600 ms at limit=50 and <= 1000 ms at limit=1000; single and
   sub-resource adjusted p50 <= 150 ms, adjusted p95 <= 500 ms); raw p50/p95,
   baseline p50/p95 and adjusted p50/p95 are recorded and a shape passes only
   when the adjusted values meet the budgets.

Live operational rules: dev Lambda concurrency is limited to 10 — run one
live suite at a time and never during a release; never run
``tests/integration/test_project_management_dev.py`` against dev. This script
never deploys or destroys anything; no CloudFormation or release command is
executed.

Usage
-----
    python scripts/smoke_scope_order_reads.py --self-check
    AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_scope_order_reads.py \\
        --admin-token "$ADMIN" --pm-token "$PM" --ops-token "$OPS" \\
        --m2m-token "$M2M"

Defaults resolve from ``infra/cdk-outputs.dev.json``: API bases from
``Galaxy-dev-ProductOrdering`` / ``Galaxy-dev-ServiceOrdering`` /
``Galaxy-dev-ProjectManagement`` ``ApiEndpoint`` plus their contract base path,
``PolicyStoreId`` from ``Galaxy-dev-Identity``, ``DsqlClusterEndpoint`` from
``Galaxy-dev-Foundation``. Live invocation flags: ``--product-ordering-url``,
``--service-ordering-url``, ``--project-management-url``, ``--policy-store-id``,
``--dsql-endpoint``, ``--admin-token``, ``--pm-token``, ``--ops-token``,
``--m2m-token``, ``--perf-requests`` (default 30, minimum 30) and
``--allow-url`` (local testing only; the default URL guard accepts only https
us-east-2 API Gateway endpoints).

Tokens are optional; when omitted they are obtained by programmatic sign-in of
the seeded demo users (``galaxy-admin``, ``galaxy-pm``, ``ops-1``; passwords
read from Secrets Manager at run time) and the service-ordering M2M client
(``Galaxy-dev-ComponentIdentities`` PublisherClientIds, secret
``galaxy/dev/service-ordering/m2m-client-secret``, client-credentials grant).
Secrets are read at run time and never printed.

Exit codes: 0 = every check passed; 1 = at least one check failed; 2 = usage or
configuration error. The live run is the Stage 11 operator gate.
"""

from __future__ import annotations

import argparse
import ast
import json
import math
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

ROOT = Path(__file__).resolve().parents[1]
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"
REGION = "us-east-2"
ALLOWED_HOST_SUFFIX = "execute-api.us-east-2.amazonaws.com"

IDENTITY_STACK = "Galaxy-dev-Identity"
COMPONENT_IDENTITIES_STACK = "Galaxy-dev-ComponentIdentities"
FOUNDATION_STACK = "Galaxy-dev-Foundation"
PRODUCT_ORDERING_STACK = "Galaxy-dev-ProductOrdering"
SERVICE_ORDERING_STACK = "Galaxy-dev-ServiceOrdering"
PROJECT_MANAGEMENT_STACK = "Galaxy-dev-ProjectManagement"

PO_BASE_PATH = "/tmf-api/productOrderingManagement/v5"
SO_BASE_PATH = "/tmf-api/serviceOrderingManagement/v5"
PM_BASE_PATH = "/tmf-api/projectManagement/v5"

API_PO = "productOrdering"
API_SO = "serviceOrdering"
API_PM = "projectManagement"

#: Milestone-linked order id absent from the admin product list and from
#: product-ordering entirely (admin/PM GET -> 404) used by the self-check.
FAKE_UNKNOWN_MILESTONE_ORDER_ID = "00000000-0000-4000-8000-999999999999"

ADMIN_SECRET = "galaxy/dev/identity/admin-user-password"
PM_SECRET = "galaxy/dev/identity/pm-user-password"
FIXTURE_SECRET = "galaxy/dev/identity/fixture-{username}-password"
M2M_SECRET = "galaxy/dev/service-ordering/m2m-client-secret"

#: The seeded demo users the live smoke signs in as (programmatic
#: USER_PASSWORD_AUTH; passwords read from Secrets Manager at run time).
LIVE_USERS: dict[str, tuple[str, str]] = {
    "admin": ("galaxy-admin", ADMIN_SECRET),
    "pm": ("galaxy-pm", PM_SECRET),
    "ops": ("ops-1", FIXTURE_SECRET.format(username="ops-1")),
}

TMF_ERROR_KEYS = frozenset(
    {"code", "reason", "message", "status", "referenceError", "@type"}
)

MIN_PERF_SAMPLES = 30
SCOPED_ROLES = frozenset({"customerProjectManager", "programManager"})
UNRESTRICTED_ROLES = frozenset(
    {"admin", "orderOperations", "integrationEngineer", "internalReadOnly"}
)

#: Static self-check: the script must never execute a deploy/destroy or shell
#: command (checked over the parsed AST), and its docstring must document the
#: live flags, discovery choice, CPQ targetUrl restore rule and the dev rules.
REQUIRED_DOC_PHRASES = (
    "--self-check",
    "--product-ordering-url",
    "--service-ordering-url",
    "--project-management-url",
    "--policy-store-id",
    "--dsql-endpoint",
    "--admin-token",
    "--pm-token",
    "--ops-token",
    "--m2m-token",
    "--perf-requests",
    "--allow-url",
    "existing-seed discovery",
    "no order submission",
    "cpq simulator",
    "targeturl",
    "restore",
    "lambda concurrency is limited to 10",
    "one live suite at a time",
    "never during a release",
    "tests/integration/test_project_management_dev.py",
    "containsany",
    "backend-developer",
    "_contains_any = false",
    "no-sentinel",
    "warm-up",
    "p50",
    "p95",
    "never deploys or destroys",
    "admin-derived",
    "describe_stack_resources",
    "truncated",
    "galaxy_cedar_target_any_mode",
    "baseline-adjusted",
    "401 baseline",
    "adjusted p50",
    "portal-linked",
    "effective customer references",
    "state=inprogress",
    "unknown_404",
    "in_scope_200",
    "out_scope_403_ok",
)
EXPECTED_CLI_FLAGS = frozenset(
    {
        "--self-check",
        "--product-ordering-url",
        "--service-ordering-url",
        "--project-management-url",
        "--policy-store-id",
        "--dsql-endpoint",
        "--admin-token",
        "--pm-token",
        "--ops-token",
        "--m2m-token",
        "--perf-requests",
        "--allow-url",
    }
)


class SmokeError(Exception):
    """A smoke leg failed or a precondition is missing."""


class ConfigError(Exception):
    """Usage/configuration error (exit 2)."""


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: Any
    headers: dict[str, str]


@dataclass(frozen=True)
class Tm04Case:
    id: str
    label: str
    expect: str
    principal_type: str
    principal_id: str
    roles: tuple[str, ...]
    assigned_customers: tuple[str, ...]
    target_customers: tuple[str, ...]
    resource_id: str
    action: str = "readProductOrderData"
    resource_type: str = "ProductOrder"


@dataclass(frozen=True)
class Tm04Result:
    supported: bool
    reason: str | None
    decisions: dict[str, str]


@dataclass(frozen=True)
class ShapeSpec:
    id: str
    label: str
    api: str
    path: str
    params: dict[str, Any] | None
    p50_ms: float
    p95_ms: float


#: TM-04 live assertions against real Verified Permissions (design › Test
#: design hooks › TM-04 build verification). Each case is a direct
#: IsAuthorized call mirroring galaxy_common.policy.authorize's request shape
#: (principal inline entity for User; no entities for Client; context carries
#: assignedCustomers and targetCustomers as Cedar sets; empty target set is
#: ``{"set": []}`` — no ``""`` sentinel).
TM04_CASES: tuple[Tm04Case, ...] = (
    Tm04Case(
        id="assigned_multi_customer",
        label="containsAny allows scoped PM on assigned multi-customer target set",
        expect="ALLOW",
        principal_type="User",
        principal_id="tm04-pm",
        roles=("customerProjectManager",),
        assigned_customers=("customer-a",),
        target_customers=("customer-a", "customer-b"),
        resource_id="tm04-order-multi-customer",
    ),
    Tm04Case(
        id="disjoint_target",
        label="containsAny denies scoped PM on disjoint target set",
        expect="DENY",
        principal_type="User",
        principal_id="tm04-pm",
        roles=("customerProjectManager",),
        assigned_customers=("customer-a",),
        target_customers=("customer-b",),
        resource_id="tm04-order-disjoint",
    ),
    Tm04Case(
        id="empty_target",
        label="containsAny denies scoped PM on the empty target set",
        expect="DENY",
        principal_type="User",
        principal_id="tm04-pm",
        roles=("customerProjectManager",),
        assigned_customers=("customer-a",),
        target_customers=(),
        resource_id="tm04-order-empty",
    ),
    Tm04Case(
        id="mixed_role",
        label="mixed-role user (customerProjectManager + orderOperations) allowed on disjoint target set",
        expect="ALLOW",
        principal_type="User",
        principal_id="tm04-pm-ops",
        roles=("customerProjectManager", "orderOperations"),
        assigned_customers=("customer-a",),
        target_customers=("customer-b",),
        resource_id="tm04-order-mixed-role",
    ),
    Tm04Case(
        id="client",
        label="Client principal allowed on disjoint target set",
        expect="ALLOW",
        principal_type="Client",
        principal_id="client-service-ordering-m2m",
        roles=(),
        assigned_customers=(),
        target_customers=("customer-b",),
        resource_id="tm04-order-client",
    ),
)


# ---------------------------------------------------------------------------
# Transport seam (live HTTP / in-process fake)
# ---------------------------------------------------------------------------


class SmokeApi(Protocol):
    is_live: bool

    def request(
        self,
        api: str,
        method: str,
        path: str,
        *,
        token: str | None = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> HttpResponse: ...

    def evaluate_tm04(self) -> Tm04Result: ...

    def policy_outage_disabled(self) -> tuple[bool, str]: ...

    def projection_counts(self) -> tuple[int, int]: ...

    def service_customer_distribution(self) -> dict[str, int]: ...


# ---------------------------------------------------------------------------
# Pure helpers (shared by live legs and the self-check controls)
# ---------------------------------------------------------------------------


def _decode_json(raw: bytes) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return raw.decode("utf-8", errors="replace")[:200]


def customer_party_ids(order: Any) -> list[str]:
    """The order's customer references (mirrors validation.customer_party_ids)."""
    if not isinstance(order, dict):
        return []
    related = order.get("relatedParty")
    if not isinstance(related, list):
        return []
    ids: list[str] = []
    for entry in related:
        if not isinstance(entry, dict) or entry.get("role") != "customer":
            continue
        party = entry.get("partyOrPartyRole")
        identifier = party.get("id") if isinstance(party, dict) else entry.get("id")
        if isinstance(identifier, str) and identifier:
            ids.append(identifier)
    return ids


def _customer_set(order: Any) -> set[str]:
    return set(customer_party_ids(order))


def product_distribution(items: Iterable[Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        customers = _customer_set(item)
        keys = sorted(customers) if customers else ["<none>"]
        for key in keys:
            counts[key] = counts.get(key, 0) + 1
    return counts


def _format_distribution(distribution: dict[str, int]) -> str:
    return (
        "distribution={"
        + ", ".join(f"{key}: {distribution[key]}" for key in sorted(distribution))
        + "}"
    )


def distribution_problems(
    measured: dict[str, int], expected: dict[str, int]
) -> list[str]:
    problems: list[str] = []
    keys = sorted(set(measured) | set(expected))
    drift = {
        key: measured.get(key, 0)
        for key in keys
        if measured.get(key, 0) != expected.get(key, 0)
    }
    if drift:
        problems.append(
            "drift "
            + ", ".join(
                f"{key}: measured={drift[key]} expected={expected.get(key, 0)}"
                for key in sorted(drift)
            )
        )
    measured_total = sum(measured.values())
    expected_total = sum(expected.values())
    if measured_total != expected_total:
        problems.append(f"total measured={measured_total} expected={expected_total}")
    return problems


def refusal_problems(
    response: HttpResponse,
    expected_status: int,
    *,
    forbidden_substrings: Iterable[str] = (),
    expected_reason: str | None = "Forbidden",
) -> list[str]:
    """Return every refusal-integrity problem for a 403 TMF Error response."""
    problems: list[str] = []
    if response.status != expected_status:
        problems.append(f"status={response.status} expected={expected_status}")
    body = response.body
    if not isinstance(body, dict):
        problems.append(f"body is not a TMF Error object (type={type(body).__name__})")
        return problems
    extra_keys = sorted(set(body) - TMF_ERROR_KEYS)
    if extra_keys:
        problems.append(f"non-TMF Error keys present: {extra_keys}")
    if str(body.get("code", "")) != str(expected_status):
        problems.append(f"code={body.get('code')!r} expected={expected_status!r}")
    reason = body.get("reason")
    if expected_reason is not None and reason != expected_reason:
        problems.append(f"reason={reason!r} expected={expected_reason!r}")
    if not isinstance(reason, str) or not reason:
        problems.append("reason missing")
    for header in ("x-total-count", "x-result-count"):
        if header in response.headers:
            problems.append(f"count header present: {header}")
    text = json.dumps(body, default=str)
    for needle in forbidden_substrings:
        if isinstance(needle, str) and needle and needle in text:
            problems.append("refusal body contains forbidden order/customer value")
    return problems


def percentile_ms(samples: list[float], pct: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    return ordered[low] + (ordered[high] - ordered[low]) * (rank - low)


def performance_verdict(
    shape: ShapeSpec,
    samples: list[float],
    baseline_p50_ms: float = 0.0,
    baseline_p95_ms: float | None = None,
) -> tuple[bool, str]:
    """Baseline-adjusted latency verdict (D4).

    The NFR budgets are compared with the handler-added service latency:
    each sample has the same-run unauthenticated 401 baseline p50 to the same
    ordering API host subtracted (clamped at 0); raw p50/p95, baseline p50/p95
    and adjusted p50/p95 are recorded in the detail line.
    """
    if len(samples) < MIN_PERF_SAMPLES:
        return False, f"n={len(samples)} < {MIN_PERF_SAMPLES} measured requests"
    raw_p50 = percentile_ms(samples, 50.0)
    raw_p95 = percentile_ms(samples, 95.0)
    adjusted_samples = [max(0.0, sample - baseline_p50_ms) for sample in samples]
    adjusted_p50 = percentile_ms(adjusted_samples, 50.0)
    adjusted_p95 = percentile_ms(adjusted_samples, 95.0)
    ok = adjusted_p50 <= shape.p50_ms and adjusted_p95 <= shape.p95_ms
    detail = (
        f"n={len(samples)} raw p50={raw_p50:.1f}ms p95={raw_p95:.1f}ms "
        f"baseline p50={baseline_p50_ms:.1f}ms"
        + (f" p95={baseline_p95_ms:.1f}ms" if baseline_p95_ms is not None else "")
        + f" adjusted p50={adjusted_p50:.1f}ms p95={adjusted_p95:.1f}ms "
        f"targets adjusted p50<={shape.p50_ms:.0f}ms "
        f"adjusted p95<={shape.p95_ms:.0f}ms"
    )
    return ok, detail


def _measure_baseline(
    api: SmokeApi,
    api_name: str,
    path: str,
    request_count: int,
    params: dict[str, Any] | None = None,
) -> tuple[list[float] | None, str]:
    """Measure one unauthenticated 401 baseline (1 warm-up + N measured) to the
    ordering API host's collection URL, with monotonic round-trip timing."""
    warmup = api.request(api_name, "GET", path, token=None, params=params)
    if warmup.status != 401:
        return None, f"baseline warm-up status={warmup.status} expected 401"
    samples: list[float] = []
    for _ in range(request_count):
        started_ns = time.perf_counter_ns()
        response = api.request(api_name, "GET", path, token=None, params=params)
        elapsed_ms = (time.perf_counter_ns() - started_ns) / 1_000_000.0
        if response.status != 401:
            return (
                None,
                f"baseline measured request status={response.status} expected 401",
            )
        samples.append(elapsed_ms)
    return samples, ""


def validate_api_url(url: str, label: str, *, allow_any: bool) -> str:
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if not parsed.scheme or not host:
        raise ConfigError(f"{label} is not a valid URL")
    if not allow_any and (
        parsed.scheme != "https"
        or not (host == ALLOWED_HOST_SUFFIX or host.endswith("." + ALLOWED_HOST_SUFFIX))
    ):
        raise ConfigError(
            f"{label} must be an https us-east-2 API Gateway URL "
            f"(*.{ALLOWED_HOST_SUFFIX}); got scheme={parsed.scheme!r} host={host!r} "
            "(use --allow-url for local testing only)"
        )
    return url.rstrip("/")


def policy_outage_check(disabled: bool, detail: str) -> tuple[bool, str]:
    if disabled:
        return True, detail
    return False, f"GALAXY_POLICY_FORCE_FAIL check failed: {detail}"


#: D3: ordering API stacks, their API Lambda construct and the two environment
#: flags the dev smoke asserts absent (test-only policy outage toggle and the
#: Cedar target-any fallback toggle — neither is ever set by a stack).
ORDERING_API_STACKS: tuple[tuple[str, str, str], ...] = (
    ("product-ordering", PRODUCT_ORDERING_STACK, "ProductOrderingApiFunction"),
    ("service-ordering", SERVICE_ORDERING_STACK, "ServiceOrderingApiFunction"),
)
POLICY_FORCE_FAIL_ENV = "GALAXY_POLICY_FORCE_FAIL"
CEDAR_TARGET_ANY_ENV = "GALAXY_CEDAR_TARGET_ANY_MODE"


def _cdk_name_matches(stack_name: str, construct_name: str, function_name: str) -> bool:
    """Match a CDK-generated Lambda name tolerant of 64-character truncation.

    CDK renders ``<stack>-<construct>-<random suffix>``; when that exceeds 64
    characters it shortens the stack and construct tokens while keeping the
    leading characters of each and the hyphen-separated random suffix.
    """
    if not stack_name or not construct_name or not function_name:
        return False
    if function_name.startswith(f"{stack_name}-{construct_name}-"):
        return True
    min_prefix = 8
    max_stack = min(len(stack_name), len(function_name) - 2)
    for stack_len in range(max_stack, min_prefix - 1, -1):
        if not function_name.startswith(stack_name[:stack_len]):
            continue
        rest = function_name[stack_len:]
        if not rest.startswith("-"):
            continue
        rest = rest[1:]
        max_construct = min(len(construct_name), len(rest) - 2)
        for construct_len in range(max_construct, min_prefix - 1, -1):
            if not rest.startswith(construct_name[:construct_len]):
                continue
            tail = rest[construct_len:]
            if tail.startswith("-") and len(tail) > 1 and tail[1:].isalnum():
                return True
    return False


def _select_api_functions_from_stack_resources(
    stack_name: str, construct_name: str, resources: Iterable[Any]
) -> list[str]:
    """Select ordering API Lambda physical ids from CloudFormation stack
    resources (logical id prefix or truncated physical-name match)."""
    found: list[str] = []
    construct_lower = construct_name.lower()
    for resource in resources:
        if not isinstance(resource, dict):
            continue
        if resource.get("ResourceType") != "AWS::Lambda::Function":
            continue
        logical = resource.get("LogicalResourceId")
        physical = resource.get("PhysicalResourceId")
        if (
            not isinstance(logical, str)
            or not isinstance(physical, str)
            or not physical
        ):
            continue
        if (
            logical.lower().startswith(construct_lower)
            or _cdk_name_matches(stack_name, construct_name, physical)
        ) and physical not in found:
            found.append(physical)
    return found


def _select_api_functions_from_lambda_list(
    stack_name: str, construct_name: str, functions: Iterable[Any]
) -> list[str]:
    """Select ordering API Lambda names from ListFunctions results, tolerant
    of CDK 64-character truncated names."""
    found: list[str] = []
    for function in functions:
        if not isinstance(function, dict):
            continue
        name = function.get("FunctionName")
        if not isinstance(name, str) or not name:
            continue
        if _cdk_name_matches(stack_name, construct_name, name) and name not in found:
            found.append(name)
    return found


def _function_env_problems(
    environments: Iterable[tuple[str, dict[str, Any]]],
) -> list[str]:
    problems: list[str] = []
    for name, env in environments:
        env_map = env if isinstance(env, dict) else {}
        for flag in (POLICY_FORCE_FAIL_ENV, CEDAR_TARGET_ANY_ENV):
            if flag in env_map:
                problems.append(f"{flag} present on {name}")
    return problems


def policy_outage_status(
    functions_by_stack: dict[str, list[str]],
    environments: Iterable[tuple[str, dict[str, Any]]],
) -> tuple[bool, str]:
    if not functions_by_stack:
        return False, "no ordering API stacks checked"
    missing = [label for label, names in functions_by_stack.items() if not names]
    if missing:
        return (
            False,
            "ordering API functions not found for: " + ", ".join(sorted(missing)),
        )
    problems = _function_env_problems(environments)
    if problems:
        return False, "; ".join(problems)
    names = sorted(name for names in functions_by_stack.values() for name in names)
    return (
        True,
        f"{POLICY_FORCE_FAIL_ENV} and {CEDAR_TARGET_ANY_ENV} absent on: "
        + ", ".join(names),
    )


def _cedar_set(values: Iterable[str]) -> dict[str, Any]:
    return {"set": [{"string": str(value)} for value in values]}


def tm04_case_request(case: Tm04Case, policy_store_id: str) -> dict[str, Any]:
    principal = {"entityType": case.principal_type, "entityId": case.principal_id}
    context = {
        "assignedCustomers": _cedar_set(case.assigned_customers),
        "targetCustomers": _cedar_set(case.target_customers),
    }
    request: dict[str, Any] = {
        "policyStoreId": policy_store_id,
        "principal": principal,
        "action": {"actionType": "GalaxyIdentity::Action", "actionId": case.action},
        "resource": {"entityType": case.resource_type, "entityId": case.resource_id},
        "context": {"contextMap": context},
    }
    if case.principal_type == "User":
        request["entities"] = {
            "entityList": [
                {
                    "identifier": principal,
                    "attributes": {
                        "roles": _cedar_set(case.roles),
                        "sub": {"string": case.principal_id},
                    },
                }
            ]
        }
    return request


def evaluate_tm04_checks(result: Tm04Result) -> list[tuple[str, bool, str]]:
    if not result.supported:
        return [
            (
                "TM-04 real Verified Permissions: containsAny on sets supported",
                False,
                (
                    f"containsAny unsupported ({result.reason}); record it and route the "
                    "_CONTAINS_ANY = False no-sentinel fallback to backend-developer"
                ),
            )
        ]
    checks: list[tuple[str, bool, str]] = []
    for case in TM04_CASES:
        observed = result.decisions.get(case.id, "")
        checks.append(
            (
                f"TM-04 real Verified Permissions: {case.label}",
                observed == case.expect,
                f"expected={case.expect} observed={observed or 'missing'}",
            )
        )
    return checks


def _call_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _call_name(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ""


def _command_call_problems(source: str) -> list[str]:
    """AST scan: no deploy/destroy call, no shell execution, no command module."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return ["source is not valid Python"]
    problems: list[str] = []
    forbidden_modules = {"subprocess", "pty", "shlex"}
    shell_names = {
        "os.system",
        "os.popen",
        "os.spawnl",
        "os.spawnle",
        "os.spawnlp",
        "os.spawnlpe",
        "os.spawnv",
        "os.spawnve",
        "os.spawnvp",
        "os.spawnvpe",
        "os.execl",
        "os.execle",
        "os.execlp",
        "os.execlpe",
        "os.execv",
        "os.execve",
        "os.execvp",
        "os.execvpe",
    }
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in forbidden_modules:
                    problems.append(f"forbidden import: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            module = (node.module or "").split(".")[0]
            if module in forbidden_modules:
                problems.append(f"forbidden import: {module}")
        elif isinstance(node, ast.Call):
            name = _call_name(node.func)
            lowered = name.lower()
            if name in shell_names or lowered.startswith(
                ("subprocess.", "pty.", "shlex.")
            ):
                problems.append(f"shell command call: {name}")
            last_segment = lowered.rsplit(".", 1)[-1]
            if any(word in last_segment for word in ("deploy", "destroy", "teardown")):
                problems.append(f"deploy/destroy call: {name}")
            for keyword in node.keywords:
                if (
                    keyword.arg == "shell"
                    and isinstance(keyword.value, ast.Constant)
                    and keyword.value.value is True
                ):
                    problems.append(f"shell=True call: {name}")
    return sorted(set(problems))


def static_source_checks() -> list[tuple[str, bool, str]]:
    source = Path(__file__).resolve().read_text(encoding="utf-8")
    doc_normalized = " ".join((__doc__ or "").lower().split())
    command_problems = _command_call_problems(source)
    missing_doc = [
        phrase for phrase in REQUIRED_DOC_PHRASES if phrase not in doc_normalized
    ]
    parser = build_parser()
    flags = {option for action in parser._actions for option in action.option_strings}
    missing_flags = sorted(EXPECTED_CLI_FLAGS - flags)
    return [
        (
            "static: script executes no deploy/destroy or shell command",
            not command_problems,
            (
                f"problems: {command_problems}"
                if command_problems
                else "no deploy/destroy or shell call"
            ),
        ),
        (
            (
                "static: docstring documents live flags, existing-seed discovery "
                "choice, CPQ targetUrl restore rule and dev rules"
            ),
            not missing_doc,
            f"missing doc phrases: {missing_doc}" if missing_doc else "all present",
        ),
        (
            "static: argparse exposes the documented live invocation flags",
            not missing_flags,
            f"missing flags: {missing_flags}" if missing_flags else "all present",
        ),
    ]


def _perf_check_name(shape: ShapeSpec) -> str:
    return (
        f"performance (baseline-adjusted): {shape.label} "
        f"adjusted p50<={shape.p50_ms:.0f}ms adjusted p95<={shape.p95_ms:.0f}ms "
        f"(n>={MIN_PERF_SAMPLES})"
    )


def _pick_order(
    items: Iterable[Any],
    predicate: Any,
    preferred_classification: str = "transactional",
) -> dict[str, Any] | None:
    candidates = [item for item in items if isinstance(item, dict) and predicate(item)]
    for item in candidates:
        if item.get("orderClassification") == preferred_classification:
            return item
    return candidates[0] if candidates else None


def _order_id(item: dict[str, Any] | None) -> str | None:
    if item is None:
        return None
    value = item.get("id")
    return value if isinstance(value, str) and value else None


def _order_relationship_parent(order: Any) -> str | None:
    """The supplemented original order id from a revision's stored
    ``orderRelationship`` (``relationshipType: supplements``)."""
    if not isinstance(order, dict):
        return None
    relationships = order.get("orderRelationship")
    if not isinstance(relationships, list):
        return None
    for entry in relationships:
        if not isinstance(entry, dict):
            continue
        if entry.get("relationshipType") != "supplements":
            continue
        parent_id = entry.get("id")
        if isinstance(parent_id, str) and parent_id:
            return parent_id
    return None


@dataclass
class ProjectionExpectation:
    """Admin-derived expectation for the ``product_order_customer`` rows."""

    own_rows: int
    inherited_rows: int
    customer_bearing_orders: int
    revision_orders: int
    effective_keys: dict[str, set[str]]


def derive_projection_expectation(orders: Iterable[Any]) -> ProjectionExpectation:
    """Derive the projection expectations from the admin product-order read (D1).

    Own rows come from the orders' own ``relatedParty`` customer references.
    A revision without own customer references inherits the effective customer
    keys of the order it supplements (recursively, cycle-safe). Inherited rows
    are the distinct effective keys of such inheriting revisions; a revision
    with its own references keeps its own rows and stops propagation.
    """
    own_keys: dict[str, set[str]] = {}
    parents: dict[str, str] = {}
    order_ids: list[str] = []
    customer_bearing_orders = 0
    for order in orders:
        if not isinstance(order, dict):
            continue
        order_id = order.get("id")
        if not isinstance(order_id, str) or not order_id:
            continue
        order_ids.append(order_id)
        keys = _customer_set(order)
        own_keys[order_id] = keys
        if keys:
            customer_bearing_orders += 1
        parent_id = _order_relationship_parent(order)
        if parent_id:
            parents[order_id] = parent_id

    memo: dict[str, set[str]] = {}
    visiting: set[str] = set()

    def effective(order_id: str) -> set[str]:
        if order_id in memo:
            return memo[order_id]
        if order_id in visiting:
            return set()
        visiting.add(order_id)
        keys = set(own_keys.get(order_id, set()))
        if not keys:
            parent_id = parents.get(order_id)
            if parent_id and parent_id in own_keys:
                keys = effective(parent_id)
        visiting.discard(order_id)
        memo[order_id] = keys
        return keys

    effective_keys = {order_id: effective(order_id) for order_id in order_ids}
    own_rows = sum(
        len(own_keys[order_id]) for order_id in order_ids if own_keys[order_id]
    )
    inherited_rows = 0
    revision_orders = 0
    for order_id in order_ids:
        if order_id in parents:
            revision_orders += 1
            if not own_keys[order_id] and effective_keys[order_id]:
                inherited_rows += len(effective_keys[order_id])
    return ProjectionExpectation(
        own_rows=own_rows,
        inherited_rows=inherited_rows,
        customer_bearing_orders=customer_bearing_orders,
        revision_orders=revision_orders,
        effective_keys=effective_keys,
    )


def _service_product_order_id(service: Any) -> str | None:
    """The originating product order id from a service order's relatedEntity."""
    if not isinstance(service, dict):
        return None
    related = service.get("relatedEntity")
    if not isinstance(related, list):
        return None
    for entry in related:
        if not isinstance(entry, dict):
            continue
        if entry.get("role") == "productOrder":
            identifier = entry.get("id")
            if isinstance(identifier, str) and identifier:
                return identifier
    for entry in related:
        if not isinstance(entry, dict):
            continue
        if entry.get("@type") == "ProductOrderRef":
            identifier = entry.get("id")
            if isinstance(identifier, str) and identifier:
                return identifier
    return None


def service_scope_keys(service: Any, effective_keys: dict[str, set[str]]) -> set[str]:
    product_order_id = _service_product_order_id(service)
    if not product_order_id:
        return set()
    return set(effective_keys.get(product_order_id, set()))


def derive_service_distribution(
    service_items: Iterable[Any], effective_keys: dict[str, set[str]]
) -> dict[str, int]:
    """Group admin service orders by their originating product order's
    effective customer references (``<none>`` when it has none)."""
    distribution: dict[str, int] = {}
    for service in service_items:
        keys = service_scope_keys(service, effective_keys)
        if keys:
            for key in sorted(keys):
                distribution[key] = distribution.get(key, 0) + 1
        else:
            distribution["<none>"] = distribution.get("<none>", 0) + 1
    return distribution


def count_services_in_scope(
    service_items: Iterable[Any],
    effective_keys: dict[str, set[str]],
    assigned: set[str],
) -> int:
    return sum(
        1
        for service in service_items
        if service_scope_keys(service, effective_keys) & assigned
    )


def _fetch_collection_all(
    api: SmokeApi,
    api_name: str,
    path: str,
    token: str,
    *,
    page_limit: int = 1000,
    max_pages: int = 100,
) -> tuple[list[Any], int, list[str]]:
    """Page through an unrestricted collection (limit up to 1000) until all
    orders are aggregated; return (items, total, consistency problems)."""
    items: list[Any] = []
    seen_ids: set[str] = set()
    problems: list[str] = []
    offset = 0
    total: int | None = None
    pages = 0
    while True:
        response = api.request(
            api_name,
            "GET",
            path,
            token=token,
            params={"limit": page_limit, "offset": offset},
        )
        if response.status != 200:
            problems.append(f"page offset={offset} status={response.status}")
            break
        page = response.body if isinstance(response.body, list) else []
        header_total = response.headers.get("x-total-count", "")
        header_result = response.headers.get("x-result-count", "")
        try:
            parsed_total: int | None = int(header_total)
        except ValueError:
            parsed_total = None
            problems.append(
                f"page offset={offset} non-integer X-Total-Count={header_total!r}"
            )
        if parsed_total is not None:
            if total is None:
                total = parsed_total
            elif total != parsed_total:
                problems.append(
                    f"X-Total-Count changed across pages ({total} -> {parsed_total})"
                )
        if header_result != str(len(page)):
            problems.append(
                f"page offset={offset} X-Result-Count={header_result!r} len={len(page)}"
            )
        for item in page:
            item_id = item.get("id") if isinstance(item, dict) else None
            if isinstance(item_id, str) and item_id:
                if item_id in seen_ids:
                    problems.append(f"duplicate order id across pages: {item_id}")
                    continue
                seen_ids.add(item_id)
            items.append(item)
        pages += 1
        if not page:
            break
        offset += len(page)
        if total is not None and offset >= total:
            break
        if pages >= max_pages:
            problems.append(f"page cap {max_pages} reached at offset={offset}")
            break
    if total is None:
        total = len(items)
    if total != len(items):
        problems.append(f"aggregated items={len(items)} != X-Total-Count={total}")
    return items, total, problems


def portal_check_verdict(
    *,
    linked_total: int,
    in_scope_total: int,
    in_scope_failures: list[str],
    out_scope_total: int,
    out_scope_failures: list[str],
    unknown_total: int,
    unknown_failures: list[str],
    unclassified: list[str],
    umbrella_count: int,
    child_count: int,
    source: str,
) -> tuple[bool, str]:
    """Verdict for the Portal-linked order read check (D2/CR-6).

    In-scope linked orders must return 200 to the assigned PM, existing
    out-of-scope/no-customer linked orders must return 403 TMF Error, and
    unknown linked ids (admin GET 404) must return 404 TMF Error; unknown ids
    are acceptable and counted in the detail line.
    """
    ok = (
        linked_total > 0
        and not in_scope_failures
        and not out_scope_failures
        and not unknown_failures
        and not unclassified
    )
    detail = (
        f"source={source} linked={linked_total} in_scope={in_scope_total} "
        f"in_scope_200={in_scope_total - len(in_scope_failures)} "
        f"out_scope={out_scope_total} "
        f"out_scope_403_ok={out_scope_total - len(out_scope_failures)} "
        f"unknown={unknown_total} "
        f"unknown_404={unknown_total - len(unknown_failures)} "
        f"customer-a umbrella={umbrella_count} child={child_count}"
    )
    if in_scope_failures:
        detail += f" in_scope_bad={len(in_scope_failures)}"
    if out_scope_failures:
        detail += f" out_scope_bad={len(out_scope_failures)}"
    if unknown_failures:
        detail += f" unknown_bad={len(unknown_failures)}"
    if unclassified:
        detail += f" unclassified={len(unclassified)}"
    if linked_total == 0:
        detail += " no project-linked milestone order ids"
    return ok, detail


def unknown_linked_order_problems(
    admin_response: HttpResponse,
    pm_response: HttpResponse,
    order_id: str,
) -> list[str]:
    """Assert an unknown milestone-linked order id is 404 at both layers.

    The admin read must be 404 (the order does not exist in product-ordering),
    and the assigned PM's read must be a 404 TMF ``Error`` with no order data
    and no ``X-Total-Count``/``X-Result-Count`` headers.
    """
    problems: list[str] = []
    if admin_response.status != 404:
        problems.append(f"admin status={admin_response.status} expected 404")
    pm_problems = refusal_problems(
        pm_response,
        404,
        forbidden_substrings=(order_id,),
        expected_reason="NotFound",
    )
    if pm_problems:
        problems.extend(pm_problems)
    return problems


def _effective_keys_from_admin_body(
    body: dict[str, Any],
    effective_keys: dict[str, set[str]],
) -> set[str]:
    """The effective customer keys for an order read after the admin list
    page (own references, or the supplemented order's effective keys for a
    revision without own references)."""
    keys = _customer_set(body)
    if keys:
        return keys
    parent_id = _order_relationship_parent(body)
    if parent_id and parent_id in effective_keys:
        return set(effective_keys[parent_id])
    return set()


def derive_scoped_state_count(
    orders: Iterable[Any],
    effective_keys: dict[str, set[str]],
    customer_key: str,
    state: str,
) -> int:
    """Count admin-visible orders in ``state`` whose effective customer keys
    include ``customer_key`` (CR-10 scoped state total)."""
    count = 0
    for order in orders:
        if not isinstance(order, dict):
            continue
        order_id = order.get("id")
        if not isinstance(order_id, str) or not order_id:
            continue
        if order.get("state") != state:
            continue
        if customer_key in effective_keys.get(order_id, set()):
            count += 1
    return count


def scoped_state_problems(
    response: HttpResponse,
    *,
    expected_total: int,
    limit: int,
    customer_key: str,
    state: str,
) -> list[str]:
    """Validate the scoped ``state=`` collection page against the
    admin-derived total (X-Total-Count, page math, state and customer scope)."""
    problems: list[str] = []
    if response.status != 200:
        problems.append(f"status={response.status} expected=200")
    items = response.body if isinstance(response.body, list) else []
    total_header = response.headers.get("x-total-count", "")
    result_header = response.headers.get("x-result-count", "")
    expected_result = min(limit, expected_total)
    if total_header != str(expected_total):
        problems.append(f"X-Total-Count={total_header!r} expected={expected_total}")
    if result_header != str(expected_result):
        problems.append(f"X-Result-Count={result_header!r} expected={expected_result}")
    if len(items) != expected_result:
        problems.append(f"items={len(items)} expected={expected_result}")
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            problems.append(f"item[{index}] is not an object")
            break
        if item.get("state") != state:
            problems.append(
                f"item[{index}] state={item.get('state')!r} expected={state!r}"
            )
            break
        if customer_key not in _customer_set(item):
            problems.append(f"item[{index}] lacks customer {customer_key!r}")
            break
    return problems


# ---------------------------------------------------------------------------
# Fake API (self-check) — in-process, no network, no AWS
# ---------------------------------------------------------------------------


class FakeSmokeApi:
    """In-process fake of the product-ordering, service-ordering and
    project-management read APIs with the current dev measured snapshot shape
    (395 product orders: 64 customer-a, 34 cust-1, 17 customer-b, 17
    party-acme, 263 none incl. five no-customer revision links; 185 service
    orders: 10 customer-a, 12 party-acme, 163 none; 132 own projection rows,
    0 inherited) and the real order-read policy semantics (gate + record
    decisions with containsAny behavior). Expectations in the smoke are
    derived from these admin reads, never hard-coded."""

    is_live = False

    def __init__(self) -> None:
        self.tokens: dict[str, dict[str, Any]] = {
            "tok-admin": {"kind": "user", "roles": {"admin"}, "customers": set()},
            "tok-pm": {
                "kind": "user",
                "roles": {"customerProjectManager"},
                "customers": {"customer-a"},
            },
            "tok-ops": {
                "kind": "user",
                "roles": {"orderOperations"},
                "customers": set(),
            },
            "tok-m2m": {"kind": "client", "roles": set(), "customers": set()},
        }
        self.orders: dict[str, dict[str, Any]] = {}
        self.services: dict[str, dict[str, Any]] = {}
        self.projects: dict[str, dict[str, Any]] = {}
        self.milestones: list[dict[str, Any]] = []
        self._build_seed()

    def _build_seed(self) -> None:
        specs: tuple[tuple[str | None, int], ...] = (
            ("customer-a", 64),
            ("cust-1", 34),
            ("customer-b", 17),
            ("party-acme", 17),
            (None, 263),
        )
        index = 0
        none_order_ids: list[str] = []
        for customer, count in specs:
            for _ in range(count):
                index += 1
                order_id = f"00000000-0000-4000-8000-{index:012d}"
                related: list[dict[str, Any]] | None = None
                if customer is not None:
                    related = [
                        {
                            "role": "customer",
                            "partyOrPartyRole": {
                                "id": customer,
                                "@type": "PartyRef",
                            },
                        }
                    ]
                else:
                    none_order_ids.append(order_id)
                classification = "transactional"
                order_relationship: list[dict[str, Any]] | None = None
                items: list[dict[str, Any]] = []
                relationships: list[dict[str, Any]] = []
                if customer == "customer-a" and index == 1:
                    items = [
                        {
                            "id": "1",
                            "action": "add",
                            "productOrderItemRelationship": [
                                {"id": "2", "relationshipType": "reliesOn"}
                            ],
                        },
                        {"id": "2", "action": "add"},
                    ]
                    relationships = [
                        {
                            "id": f"rel-{index}-1",
                            "href": (
                                f"{PO_BASE_PATH}/productOrder/{order_id}"
                                f"/productOrderItemRelationship/rel-{index}-1"
                            ),
                            "@type": "ProductOrderItemRelationship",
                            "relationshipType": "reliesOn",
                            "productOrderItem": {"id": "1"},
                            "relatedProductOrderItem": {"id": "2"},
                        },
                        {
                            "id": f"rel-{index}-2",
                            "href": (
                                f"{PO_BASE_PATH}/productOrder/{order_id}"
                                f"/productOrderItemRelationship/rel-{index}-2"
                            ),
                            "@type": "ProductOrderItemRelationship",
                            "relationshipType": "dependsOn",
                            "productOrderItem": {"id": "2"},
                            "relatedProductOrderItem": {"id": "1"},
                        },
                    ]
                self.orders[order_id] = {
                    "id": order_id,
                    "state": "inProgress" if index <= 3 else "acknowledged",
                    "relatedParty": related,
                    "orderClassification": classification,
                    "orderRelationship": order_relationship,
                    "items": items,
                    "relationships": relationships,
                }

        # Mirror the current dev revision shape: five no-customer orders are
        # revisions of a no-customer order (zero effective customers, so zero
        # inherited projection rows).
        if len(none_order_ids) >= 6:
            chain_root = none_order_ids[0]
            for revision_id in none_order_ids[-5:]:
                order = self.orders[revision_id]
                order["orderClassification"] = "transactionalRevision"
                order["orderRelationship"] = [
                    {"id": chain_root, "relationshipType": "supplements"}
                ]

        self._first_order_for_customer: dict[str | None, str] = {}
        for order_id, order in self.orders.items():
            customers = self._order_customers(order)
            if not customers and None not in self._first_order_for_customer:
                self._first_order_for_customer[None] = order_id
            for key in customers:
                if key not in self._first_order_for_customer:
                    self._first_order_for_customer[key] = order_id

        customer_a_orders = [
            order_id
            for order_id, order in self.orders.items()
            if "customer-a" in self._order_customers(order)
        ]
        customer_b_orders = [
            order_id
            for order_id, order in self.orders.items()
            if "customer-b" in self._order_customers(order)
        ]
        self.projects["proj-a"] = {
            "id": "proj-a",
            "href": f"{PM_BASE_PATH}/customerProject/proj-a",
            "@type": "CustomerProject",
            "customerExternalId": "customer-a",
            "state": "active",
        }
        # Project-linked milestones: two in-scope customer-a orders, one
        # customer-b order, one no-customer order and one unknown order id
        # (admin GET 404; the current dev project has 12 in-scope and 14
        # unknown linked ids and no customer-a umbrella/child classification).
        self.milestones = [
            {
                "id": "ms-a-1",
                "href": f"{PM_BASE_PATH}/milestone/ms-a-1",
                "@type": "Milestone",
                "customerProjectId": "proj-a",
                "orderId": customer_a_orders[0],
            },
            {
                "id": "ms-a-2",
                "href": f"{PM_BASE_PATH}/milestone/ms-a-2",
                "@type": "Milestone",
                "customerProjectId": "proj-a",
                "orderId": customer_a_orders[1],
            },
            {
                "id": "ms-a-3",
                "href": f"{PM_BASE_PATH}/milestone/ms-a-3",
                "@type": "Milestone",
                "customerProjectId": "proj-a",
                "orderId": customer_b_orders[0],
            },
            {
                "id": "ms-a-4",
                "href": f"{PM_BASE_PATH}/milestone/ms-a-4",
                "@type": "Milestone",
                "customerProjectId": "proj-a",
                "orderId": none_order_ids[0],
            },
            {
                "id": "ms-a-5",
                "href": f"{PM_BASE_PATH}/milestone/ms-a-5",
                "@type": "Milestone",
                "customerProjectId": "proj-a",
                "orderId": FAKE_UNKNOWN_MILESTONE_ORDER_ID,
            },
        ]

        service_groups: tuple[tuple[str | None, int], ...] = (
            ("customer-a", 10),
            ("party-acme", 12),
            (None, 163),
        )
        service_index = 0
        for customer, count in service_groups:
            product_order_id = self._pick_product_order(customer)
            for _ in range(count):
                service_index += 1
                service_id = f"00000001-0000-4000-8000-{service_index:012d}"
                self.services[service_id] = {
                    "id": service_id,
                    "effective_customer": customer,
                    "product_order_id": product_order_id,
                    "resource": {
                        "id": service_id,
                        "href": f"{SO_BASE_PATH}/serviceOrder/{service_id}",
                        "@type": "ServiceOrder",
                        "state": "acknowledged",
                        "relatedEntity": [
                            {
                                "role": "productOrder",
                                "@type": "ProductOrderRef",
                                "id": product_order_id,
                            }
                        ],
                        "serviceOrderItem": [],
                    },
                }

    def _pick_product_order(self, customer: str | None) -> str:
        return self._first_order_for_customer.get(customer, "")

    # -- token / actor helpers -------------------------------------------

    @staticmethod
    def _scope(actor: dict[str, Any]) -> set[str] | None:
        if actor.get("kind") == "client":
            return None
        roles = set(actor.get("roles") or set())
        scoped = bool(roles & SCOPED_ROLES) and not (roles & UNRESTRICTED_ROLES)
        if not scoped:
            return None
        return set(actor.get("customers") or set())

    @classmethod
    def _allow_record(cls, actor: dict[str, Any], target_customers: set[str]) -> bool:
        scope = cls._scope(actor)
        if scope is None:
            return True
        return bool(target_customers) and bool(scope & target_customers)

    @staticmethod
    def _order_customers(order: dict[str, Any]) -> set[str]:
        return _customer_set(order)

    @staticmethod
    def _param_int(query: dict[str, str], key: str, default: int) -> int:
        raw = query.get(key)
        if raw is None:
            return default
        return int(raw)

    @staticmethod
    def _json(status: int, body: Any) -> HttpResponse:
        return HttpResponse(status, body, {"content-type": "application/json"})

    @staticmethod
    def _page_headers(total: int, result: int) -> dict[str, str]:
        return {
            "content-type": "application/json",
            "x-total-count": str(total),
            "x-result-count": str(result),
        }

    @staticmethod
    def _error(status: int, reason: str) -> HttpResponse:
        body = {"code": str(status), "reason": reason, "status": str(status)}
        return HttpResponse(status, body, {})

    @staticmethod
    def _po_resource(
        order: dict[str, Any], *, include_children: bool
    ) -> dict[str, Any]:
        resource: dict[str, Any] = {
            "id": order["id"],
            "href": f"{PO_BASE_PATH}/productOrder/{order['id']}",
            "@type": "ProductOrder",
            "state": order["state"],
        }
        if order.get("relatedParty") is not None:
            resource["relatedParty"] = order["relatedParty"]
        if order.get("orderClassification") is not None:
            resource["orderClassification"] = order["orderClassification"]
        if order.get("orderRelationship") is not None:
            resource["orderRelationship"] = order["orderRelationship"]
        if order.get("parentOrderReference") is not None:
            resource["parentOrderReference"] = order["parentOrderReference"]
        if include_children:
            resource["productOrderItem"] = [
                dict(item) for item in order.get("items", [])
            ]
        return resource

    # -- transport -------------------------------------------------------

    def request(
        self,
        api: str,
        method: str,
        path: str,
        *,
        token: str | None = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> HttpResponse:
        del headers
        if method != "GET":
            return self._error(405, "MethodNotAllowed")
        actor = self.tokens.get(token or "")
        if actor is None:
            return self._error(401, "Unauthorized")
        query = {
            str(key): str(value)
            for key, value in (params or {}).items()
            if value is not None
        }
        segments = [segment for segment in path.split("?")[0].split("/") if segment]
        if api == API_PO:
            return self._product_ordering(actor, segments, query)
        if api == API_SO:
            return self._service_ordering(actor, segments, query)
        if api == API_PM:
            return self._project_management(actor, segments, query)
        return self._error(404, "NotFound")

    def _product_ordering(
        self, actor: dict[str, Any], segments: list[str], query: dict[str, str]
    ) -> HttpResponse:
        if not segments:
            return self._error(404, "NotFound")
        family = segments[0]
        if family == "productOrder":
            if len(segments) == 1:
                return self._product_list(actor, query)
            order_id = segments[1]
            order = self.orders.get(order_id)
            if len(segments) == 2:
                if order is None:
                    return self._error(404, "NotFound")
                if not self._allow_record(actor, self._order_customers(order)):
                    return self._error(403, "Forbidden")
                return self._json(200, self._po_resource(order, include_children=True))
            if len(segments) == 3 and segments[2] == "productOrderItemRelationship":
                if order is None:
                    return self._error(404, "NotFound")
                if not self._allow_record(actor, self._order_customers(order)):
                    return self._error(403, "Forbidden")
                relationships = list(order.get("relationships", []))
                offset = self._param_int(query, "offset", 0)
                limit = self._param_int(query, "limit", 50)
                page = relationships[offset : offset + limit]
                return HttpResponse(
                    200,
                    page,
                    self._page_headers(len(relationships), len(page)),
                )
            return self._error(404, "NotFound")
        if family == "auditRecord":
            if len(segments) != 1:
                return self._error(404, "NotFound")
            roles = set(actor.get("roles") or set())
            if actor["kind"] == "client" or not (
                roles & {"admin", "orderOperations", "integrationEngineer"}
            ):
                return self._error(403, "Forbidden")
            entries = [
                {
                    "id": "audit-1",
                    "href": f"{PO_BASE_PATH}/auditRecord/audit-1",
                    "@type": "AuditRecord",
                    "entityType": "productOrder",
                    "entityId": "po-a",
                    "action": "create",
                }
            ]
            return HttpResponse(
                200,
                entries,
                self._page_headers(len(entries), len(entries)),
            )
        return self._error(404, "NotFound")

    def _product_list(
        self, actor: dict[str, Any], query: dict[str, str]
    ) -> HttpResponse:
        scope = self._scope(actor)
        state_filter = query.get("state")
        visible: list[dict[str, Any]] = []
        for order in self.orders.values():
            customers = self._order_customers(order)
            if scope is not None and not (customers & scope):
                continue
            if state_filter is not None and order["state"] != state_filter:
                continue
            visible.append(order)
        offset = self._param_int(query, "offset", 0)
        limit = self._param_int(query, "limit", 50)
        page = visible[offset : offset + limit]
        resources = [self._po_resource(order, include_children=False) for order in page]
        return HttpResponse(
            200,
            resources,
            self._page_headers(len(visible), len(resources)),
        )

    def _service_ordering(
        self, actor: dict[str, Any], segments: list[str], query: dict[str, str]
    ) -> HttpResponse:
        if not segments or segments[0] != "serviceOrder":
            return self._error(404, "NotFound")
        if len(segments) == 1:
            scope = self._scope(actor)
            visible: list[dict[str, Any]] = []
            for service in self.services.values():
                effective = service["effective_customer"]
                if scope is not None and (effective is None or effective not in scope):
                    continue
                visible.append(service)
            offset = self._param_int(query, "offset", 0)
            limit = self._param_int(query, "limit", 50)
            page = visible[offset : offset + limit]
            resources = [dict(service["resource"]) for service in page]
            return HttpResponse(
                200,
                resources,
                self._page_headers(len(visible), len(resources)),
            )
        if len(segments) == 2:
            service = self.services.get(segments[1])
            if service is None:
                return self._error(404, "NotFound")
            effective = service["effective_customer"]
            target = set() if effective is None else {effective}
            if not self._allow_record(actor, target):
                return self._error(403, "Forbidden")
            return self._json(200, service["resource"])
        return self._error(404, "NotFound")

    def _project_management(
        self, actor: dict[str, Any], segments: list[str], query: dict[str, str]
    ) -> HttpResponse:
        if not segments:
            return self._error(404, "NotFound")
        if segments[0] == "customerProject" and len(segments) == 1:
            if actor["kind"] == "client":
                return self._error(403, "Forbidden")
            scope = self._scope(actor)
            projects = list(self.projects.values())
            if scope is not None:
                projects = [
                    project
                    for project in projects
                    if project["customerExternalId"] in scope
                ]
            return self._json(200, projects)
        if segments[0] == "milestone" and len(segments) == 1:
            if actor["kind"] == "client":
                return self._error(403, "Forbidden")
            project_id = query.get("customerProjectId", "")
            if project_id == "proj-a":
                return self._json(200, list(self.milestones))
            return self._json(200, [])
        return self._error(404, "NotFound")

    # -- TM-04 / outage / seed measurements -----------------------------

    def evaluate_tm04(self) -> Tm04Result:
        decisions = {case.id: self._fake_cedar_decision(case) for case in TM04_CASES}
        return Tm04Result(supported=True, reason=None, decisions=decisions)

    @staticmethod
    def _fake_cedar_decision(case: Tm04Case) -> str:
        if case.principal_type == "Client":
            return "ALLOW"
        roles = set(case.roles)
        unrestricted = bool(roles & UNRESTRICTED_ROLES) or not (roles & SCOPED_ROLES)
        if unrestricted:
            return "ALLOW"
        target = set(case.target_customers)
        if not target:
            return "DENY"
        return "ALLOW" if set(case.assigned_customers) & target else "DENY"

    def policy_outage_disabled(self) -> tuple[bool, str]:
        return (
            True,
            (
                "GALAXY_POLICY_FORCE_FAIL and GALAXY_CEDAR_TARGET_ANY_MODE absent on: "
                "Galaxy-dev-ProductOrderin-ProductOrderingApiFuncti-KhIZa6f2Jety, "
                "Galaxy-dev-ServiceOrderin-ServiceOrderingApiFuncti-OVXO7IE73C0R"
            ),
        )

    def projection_counts(self) -> tuple[int, int]:
        expectation = derive_projection_expectation(self.orders.values())
        return expectation.own_rows, expectation.own_rows + expectation.inherited_rows

    def service_customer_distribution(self) -> dict[str, int]:
        distribution: dict[str, int] = {}
        for service in self.services.values():
            key = service["effective_customer"] or "<none>"
            distribution[key] = distribution.get(key, 0) + 1
        return distribution


# ---------------------------------------------------------------------------
# Live API (HTTP + real Verified Permissions + dev DSQL)
# ---------------------------------------------------------------------------


class LiveSmokeApi:
    """Live dev client: HTTP read calls, real Verified Permissions direct
    IsAuthorized checks (TM-04), the ordering API Lambda environment check
    (policy outage toggle absent) and Foundation DSQL projection queries."""

    is_live = True

    def __init__(
        self,
        *,
        product_ordering_url: str,
        service_ordering_url: str,
        project_management_url: str,
        policy_store_id: str,
        dsql_endpoint: str,
        region: str,
    ) -> None:
        self._bases = {
            API_PO: product_ordering_url.rstrip("/"),
            API_SO: service_ordering_url.rstrip("/"),
            API_PM: project_management_url.rstrip("/"),
        }
        self.policy_store_id = policy_store_id
        self.dsql_endpoint = dsql_endpoint
        self.region = region
        self.timeout_s = 30

    def request(
        self,
        api: str,
        method: str,
        path: str,
        *,
        token: str | None = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> HttpResponse:
        base = self._bases[api]
        url = base + path
        if params:
            query = urllib.parse.urlencode(
                {key: value for key, value in params.items() if value is not None}
            )
            if query:
                url = f"{url}?{query}"
        request_headers: dict[str, str] = {"Accept": "application/json"}
        if headers:
            request_headers.update(headers)
        if token:
            request_headers["Authorization"] = f"Bearer {token}"
        request = urllib.request.Request(url, method=method, headers=request_headers)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                raw = response.read()
                return HttpResponse(
                    response.status,
                    _decode_json(raw),
                    {
                        str(key).lower(): str(value)
                        for key, value in response.headers.items()
                    },
                )
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return HttpResponse(
                exc.code,
                _decode_json(raw),
                {
                    str(key).lower(): str(value)
                    for key, value in (exc.headers or {}).items()
                },
            )
        except urllib.error.URLError as exc:
            raise SmokeError(f"could not reach the {api} API ({exc.reason})") from exc

    def evaluate_tm04(self) -> Tm04Result:
        try:
            import boto3
            from botocore.config import Config as BotoConfig
            from botocore.exceptions import ClientError
        except ImportError as exc:
            raise ConfigError(
                "boto3 is required for the TM-04 real Verified Permissions check"
            ) from exc
        client = boto3.client(
            "verifiedpermissions",
            region_name=self.region,
            config=BotoConfig(
                connect_timeout=10,
                read_timeout=10,
                retries={"max_attempts": 1, "mode": "standard"},
            ),
        )
        decisions: dict[str, str] = {}
        for case in TM04_CASES:
            kwargs = tm04_case_request(case, self.policy_store_id)
            try:
                response = client.is_authorized(**kwargs)
            except ClientError as exc:
                response_error = (
                    exc.response.get("Error", {})
                    if isinstance(exc.response, dict)
                    else {}
                )
                code = (
                    str(response_error.get("Code", ""))
                    if isinstance(response_error, dict)
                    else ""
                )
                message = (
                    str(response_error.get("Message", "")).lower()
                    if isinstance(response_error, dict)
                    else ""
                )
                if code == "ValidationException" or any(
                    token in message
                    for token in (
                        "containsany",
                        "operator",
                        "syntax",
                        "not supported",
                        "unsupported",
                    )
                ):
                    return Tm04Result(
                        supported=False,
                        reason=code or "containsAny operator rejected",
                        decisions={},
                    )
                raise ConfigError(
                    f"TM-04 Verified Permissions call failed "
                    f"({code or type(exc).__name__})"
                ) from exc
            except Exception as exc:
                raise ConfigError(
                    f"TM-04 Verified Permissions call failed ({type(exc).__name__})"
                ) from exc
            decisions[case.id] = str(response.get("decision", ""))
        return Tm04Result(supported=True, reason=None, decisions=decisions)

    def policy_outage_disabled(self) -> tuple[bool, str]:
        try:
            import boto3
            from botocore.exceptions import ClientError
        except ImportError as exc:
            raise ConfigError("boto3 is required for the policy outage check") from exc
        cfn = boto3.client("cloudformation", region_name=self.region)
        lam = boto3.client("lambda", region_name=self.region)

        def _error_code(exc: ClientError) -> str:
            response_error = (
                exc.response.get("Error", {}) if isinstance(exc.response, dict) else {}
            )
            return (
                str(response_error.get("Code", ""))
                if isinstance(response_error, dict)
                else ""
            ) or type(exc).__name__

        functions_by_stack: dict[str, list[str]] = {}
        environments: list[tuple[str, dict[str, Any]]] = []
        discovery: list[str] = []
        lambda_functions: list[Any] | None = None
        for label, stack, construct in ORDERING_API_STACKS:
            names: list[str] = []
            try:
                next_token: str | None = None
                resources: list[Any] = []
                while True:
                    kwargs: dict[str, Any] = {"StackName": stack}
                    if next_token:
                        kwargs["NextToken"] = next_token
                    response = cfn.describe_stack_resources(**kwargs)
                    resources.extend(response.get("StackResources", []))
                    next_token = response.get("NextToken")
                    if not next_token:
                        break
                names = _select_api_functions_from_stack_resources(
                    stack, construct, resources
                )
                if names:
                    discovery.append(f"{label}=cloudformation")
                else:
                    discovery.append(f"{label}=cloudformation-no-match")
            except ClientError as exc:
                discovery.append(f"{label}=cloudformation-failed({_error_code(exc)})")
            if not names:
                if lambda_functions is None:
                    lambda_functions = []
                    try:
                        marker: str | None = None
                        while True:
                            kwargs: dict[str, Any] = {}
                            if marker:
                                kwargs["Marker"] = marker
                            page = lam.list_functions(**kwargs)
                            lambda_functions.extend(page.get("Functions", []))
                            marker = page.get("NextMarker")
                            if not marker:
                                break
                    except ClientError as exc:
                        return False, f"lambda list failed ({_error_code(exc)})"
                names = _select_api_functions_from_lambda_list(
                    stack, construct, lambda_functions
                )
                if names:
                    discovery.append(f"{label}=lambda-list")
            functions_by_stack[label] = names
            for name in names:
                try:
                    config = lam.get_function_configuration(FunctionName=name)
                except ClientError as exc:
                    return (
                        False,
                        (
                            f"get_function_configuration failed on {name} "
                            f"({_error_code(exc)})"
                        ),
                    )
                env = (config.get("Environment") or {}).get("Variables") or {}
                environments.append((name, env if isinstance(env, dict) else {}))
        ok, detail = policy_outage_status(functions_by_stack, environments)
        if ok and discovery:
            detail += f" [discovered via {', '.join(discovery)}]"
        return ok, detail

    def _dsql_connect(self) -> Any:
        try:
            from aurora_dsql_psycopg import connect
        except ImportError as exc:
            raise ConfigError(
                "aurora_dsql_psycopg is required for the projection and "
                "service distribution seed counts"
            ) from exc
        try:
            conn = connect(host=self.dsql_endpoint, region=self.region, user="admin")
        except Exception as exc:
            raise SmokeError(
                f"could not connect to the dev DSQL cluster ({type(exc).__name__})"
            ) from exc
        conn.autocommit = True
        return conn

    def projection_counts(self) -> tuple[int, int]:
        conn = self._dsql_connect()
        try:
            with conn.transaction(), conn.cursor() as cursor:
                cursor.execute(
                    "SELECT count(*) FROM product_order_customer "
                    "WHERE inherited = false"
                )
                own_row = cursor.fetchone()
                cursor.execute("SELECT count(*) FROM product_order_customer")
                total_row = cursor.fetchone()
            own = int(own_row[0]) if own_row is not None else 0
            total = int(total_row[0]) if total_row is not None else 0
            return own, total
        except SmokeError:
            raise
        except Exception as exc:
            raise SmokeError(
                f"projection row count query failed ({type(exc).__name__})"
            ) from exc
        finally:
            conn.close()

    def service_customer_distribution(self) -> dict[str, int]:
        conn = self._dsql_connect()
        try:
            with conn.transaction(), conn.cursor() as cursor:
                cursor.execute(
                    "SELECT s.id, c.customer_key FROM service_order s "
                    "JOIN product_order_customer c "
                    "ON c.product_order_id::text = s.product_order_id"
                )
                joined_rows = cursor.fetchall()
                cursor.execute("SELECT count(*) FROM service_order")
                total_row = cursor.fetchone()
            total = int(total_row[0]) if total_row is not None else 0
            keys_by_service: dict[str, set[str]] = {}
            for row in joined_rows:
                if row is None or len(row) < 2:
                    continue
                keys_by_service.setdefault(str(row[0]), set()).add(str(row[1]))
            distribution: dict[str, int] = {}
            for keys in keys_by_service.values():
                for key in keys:
                    distribution[key] = distribution.get(key, 0) + 1
            distribution["<none>"] = total - len(keys_by_service)
            return distribution
        except SmokeError:
            raise
        except Exception as exc:
            raise SmokeError(
                f"service customer distribution query failed ({type(exc).__name__})"
            ) from exc
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Live configuration / token resolution (boto3 imported lazily)
# ---------------------------------------------------------------------------


def _load_outputs() -> dict[str, Any]:
    if not OUTPUTS_FILE.exists():
        raise ConfigError(
            f"outputs file not found: {OUTPUTS_FILE}. Pass the URL/token flags "
            "or deploy the dev stacks first."
        )
    try:
        data = json.loads(OUTPUTS_FILE.read_text())
    except json.JSONDecodeError as exc:
        raise ConfigError(f"outputs file is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError("outputs file is not a JSON object")
    return data


def _resolve_output_value(outputs: dict[str, Any], stack: str, key: str) -> str | None:
    value = (outputs.get(stack) or {}).get(key)
    return str(value) if value else None


def _resolve_api_url(
    outputs: dict[str, Any],
    stack: str,
    output_key: str,
    base_path: str,
    cli_value: str | None,
    label: str,
    allow_any: bool,
) -> str:
    if cli_value:
        url = cli_value
    else:
        endpoint = _resolve_output_value(outputs, stack, output_key)
        if not endpoint:
            raise ConfigError(
                f"{label} is required ({stack}.{output_key} not found in outputs)"
            )
        url = endpoint.rstrip("/") + base_path
    return validate_api_url(url, label, allow_any=allow_any)


def _read_secret(secret_name: str, region: str) -> str:
    import boto3

    try:
        secretsmanager = boto3.client("secretsmanager", region_name=region)
        return str(
            secretsmanager.get_secret_value(SecretId=secret_name)["SecretString"]
        )
    except Exception as exc:
        raise ConfigError(
            f"secret {secret_name} is not readable ({type(exc).__name__}); "
            "check AWS credentials (aws login --profile aws-toolkit) and the dev seed"
        ) from exc


def _sign_in(*, username: str, secret_name: str, client_id: str, region: str) -> str:
    import boto3

    password = _read_secret(secret_name, region)
    try:
        cognito = boto3.client("cognito-idp", region_name=region)
        response = cognito.initiate_auth(
            ClientId=client_id,
            AuthFlow="USER_PASSWORD_AUTH",
            AuthParameters={"USERNAME": username, "PASSWORD": password},
        )
    except Exception as exc:
        raise ConfigError(
            f"sign-in failed for demo user '{username}' ({type(exc).__name__}); "
            "check the seeded users or pass the token flag explicitly"
        ) from exc
    token = (response.get("AuthenticationResult") or {}).get("AccessToken")
    if not isinstance(token, str) or not token:
        raise ConfigError(f"sign-in for '{username}' returned no AccessToken")
    return token


def _resolve_service_ordering_client_id(outputs: dict[str, Any]) -> str:
    component_identities = outputs.get(COMPONENT_IDENTITIES_STACK) or {}
    raw = component_identities.get("PublisherClientIds")
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            value = parsed.get("service-ordering")
            if isinstance(value, str) and value:
                return value
    for key, value in component_identities.items():
        lowered = str(key).lower()
        if (
            "serviceordering" in lowered
            and "clientid" in lowered
            and isinstance(value, str)
            and value
        ):
            return value
    raise ConfigError(
        f"{COMPONENT_IDENTITIES_STACK}.PublisherClientIds has no service-ordering "
        "client id — deploy ComponentIdentities or pass --m2m-token"
    )


def _resolve_token_endpoint(identity: dict[str, Any], region: str) -> str:
    domain = str(identity.get("UserPoolDomain", ""))
    if not domain:
        raise ConfigError(
            f"{IDENTITY_STACK}.UserPoolDomain missing — pass --m2m-token or "
            "deploy the Identity stack"
        )
    base = domain.rstrip("/")
    if not base.startswith(("http://", "https://")):
        base = f"https://{base}.auth.{region}.amazoncognito.com"
    return f"{base}/oauth2/token"


def _client_credentials_token(
    *, client_id: str, secret_name: str, token_endpoint: str, region: str
) -> str:
    secret = _read_secret(secret_name, region)
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": secret,
        }
    ).encode()
    request = urllib.request.Request(
        token_endpoint,
        data=body,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = json.loads(response.read())
    except Exception as exc:
        raise ConfigError(
            f"M2M client-credentials grant failed for client '{client_id}' "
            f"({type(exc).__name__}); check the secret and Identity stack outputs"
        ) from exc
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token:
        raise ConfigError("M2M token response carried no access_token")
    return token


def resolve_tokens(args: Any, outputs: dict[str, Any], region: str) -> dict[str, str]:
    identity = outputs.get(IDENTITY_STACK) or {}
    client_id = str(identity.get("UserPoolClientId", ""))
    values: dict[str, str] = {}
    for key, cli_value in (
        ("admin", args.admin_token),
        ("pm", args.pm_token),
        ("ops", args.ops_token),
    ):
        if cli_value:
            values[key] = cli_value
            continue
        if not client_id:
            raise ConfigError(
                f"{IDENTITY_STACK}.UserPoolClientId missing — pass "
                f"--{key}-token or deploy the Identity stack"
            )
        username, secret_name = LIVE_USERS[key]
        values[key] = _sign_in(
            username=username,
            secret_name=secret_name,
            client_id=client_id,
            region=region,
        )
    if args.m2m_token:
        values["m2m"] = args.m2m_token
    else:
        m2m_client_id = _resolve_service_ordering_client_id(outputs)
        token_endpoint = _resolve_token_endpoint(identity, region)
        values["m2m"] = _client_credentials_token(
            client_id=m2m_client_id,
            secret_name=M2M_SECRET,
            token_endpoint=token_endpoint,
            region=region,
        )
    return values


# ---------------------------------------------------------------------------
# Smoke legs
# ---------------------------------------------------------------------------


def _portal_linked_order_check(
    api: SmokeApi,
    pm_token: str,
    admin_items: list[Any],
    effective_keys: dict[str, set[str]],
    admin_token: str,
) -> tuple[bool, str]:
    """D2/CR-6: Portal-linked order reads follow the scope rule.

    Pick a customer-a project's milestone-linked order ids; classify each from
    the admin reads: effective customer references include the project's
    customer -> in-scope (PM 200); otherwise existing no-customer/out-of-scope
    -> PM 403 TMF ``Error``; ids absent from the admin product read are
    classified unknown by an admin GET /productOrder/{id} -> when the admin
    read is 404 the PM read must be 404 TMF ``Error`` with no data or count
    headers (recorded as unknown_404). Customer-a umbrella/child counts are
    recorded as info only (0 on current dev; absence never fails by itself)."""
    umbrella_count = sum(
        1
        for item in admin_items
        if isinstance(item, dict)
        and "customer-a" in _customer_set(item)
        and item.get("orderClassification") == "umbrella"
    )
    child_count = sum(
        1
        for item in admin_items
        if isinstance(item, dict)
        and "customer-a" in _customer_set(item)
        and item.get("orderClassification") == "child"
    )

    projects = api.request(
        API_PM, "GET", "/customerProject", token=pm_token, params={"limit": 100}
    )
    if projects.status != 200 or not isinstance(projects.body, list):
        return False, f"portal customerProject read failed (status={projects.status})"
    project = next(
        (
            item
            for item in projects.body
            if isinstance(item, dict)
            and item.get("customerExternalId") == "customer-a"
            and isinstance(item.get("id"), str)
            and item["id"]
        ),
        None,
    )
    if project is None:
        project = next(
            (
                item
                for item in projects.body
                if isinstance(item, dict)
                and isinstance(item.get("id"), str)
                and item["id"]
            ),
            None,
        )
    if project is None:
        return False, "no customer-a project found for galaxy-pm"
    project_id = str(project["id"])
    project_customer = str(project.get("customerExternalId") or "customer-a")

    milestones = api.request(
        API_PM,
        "GET",
        "/milestone",
        token=pm_token,
        params={"customerProjectId": project_id, "limit": 100},
    )
    if milestones.status != 200 or not isinstance(milestones.body, list):
        return (
            False,
            (
                f"portal milestone read failed for project {project_id} "
                f"(status={milestones.status})"
            ),
        )
    portal_ids: list[str] = []
    for milestone in milestones.body:
        order_id = milestone.get("orderId") if isinstance(milestone, dict) else None
        if isinstance(order_id, str) and order_id and order_id not in portal_ids:
            portal_ids.append(order_id)

    in_scope_total = 0
    out_scope_total = 0
    unknown_total = 0
    in_scope_failures: list[str] = []
    out_scope_failures: list[str] = []
    unknown_failures: list[str] = []
    unclassified: list[str] = []
    for order_id in portal_ids:
        keys = effective_keys.get(order_id)
        if keys is None:
            admin_response = api.request(
                API_PO, "GET", f"/productOrder/{order_id}", token=admin_token
            )
            if admin_response.status == 404:
                unknown_total += 1
                pm_response = api.request(
                    API_PO, "GET", f"/productOrder/{order_id}", token=pm_token
                )
                problems = unknown_linked_order_problems(
                    admin_response, pm_response, order_id
                )
                if problems:
                    unknown_failures.append(f"{order_id}:{'/'.join(problems)}")
                continue
            if admin_response.status == 200 and isinstance(admin_response.body, dict):
                keys = _effective_keys_from_admin_body(
                    admin_response.body, effective_keys
                )
            else:
                unclassified.append(order_id)
                continue
        response = api.request(
            API_PO, "GET", f"/productOrder/{order_id}", token=pm_token
        )
        if project_customer in keys:
            in_scope_total += 1
            if response.status != 200:
                in_scope_failures.append(f"{order_id}:status={response.status}")
        else:
            out_scope_total += 1
            problems = refusal_problems(response, 403, forbidden_substrings=(order_id,))
            if problems:
                out_scope_failures.append(f"{order_id}:{'/'.join(problems)}")
    return portal_check_verdict(
        linked_total=len(portal_ids),
        in_scope_total=in_scope_total,
        in_scope_failures=in_scope_failures,
        out_scope_total=out_scope_total,
        out_scope_failures=out_scope_failures,
        unknown_total=unknown_total,
        unknown_failures=unknown_failures,
        unclassified=unclassified,
        umbrella_count=umbrella_count,
        child_count=child_count,
        source=f"project={project_id} milestones",
    )


def run_smoke(
    api: SmokeApi, tokens: dict[str, str], *, perf_requests: int = MIN_PERF_SAMPLES
) -> int:
    """Run every smoke leg; return 0 on all-green, 1 otherwise."""
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(
            f"{'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail else "")
        )
        if not ok:
            failures.append(name)

    for name, ok, detail in static_source_checks():
        check(name, ok, detail)

    admin = tokens.get("admin", "")
    pm = tokens.get("pm", "")
    ops = tokens.get("ops", "")
    m2m = tokens.get("m2m", "")
    for key, value in (("admin", admin), ("pm", pm), ("ops", ops), ("m2m", m2m)):
        if not value:
            raise SmokeError(f"missing token for {key}")

    # ---- admin product orders: page through all pages (D1) --------------
    admin_products, product_total, product_page_problems = _fetch_collection_all(
        api, API_PO, "/productOrder", admin
    )
    measured_product_distribution = product_distribution(admin_products)
    check(
        "dev seed: admin product list pages complete and distribution is "
        "measured (info, no fixed snapshot)",
        not product_page_problems and len(admin_products) == product_total,
        f"pages_ok={not product_page_problems} total={product_total} "
        f"n={len(admin_products)} "
        f"{_format_distribution(measured_product_distribution)}"
        + (" " + " ".join(product_page_problems) if product_page_problems else ""),
    )

    projection_expectation = derive_projection_expectation(admin_products)
    effective_keys = projection_expectation.effective_keys
    admin_product_ids = [
        str(item["id"])
        for item in admin_products
        if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
    ]

    # ---- existing-seed discovery ---------------------------------------
    po_a_item = _pick_order(
        admin_products, lambda item: _customer_set(item) == {"customer-a"}
    )
    po_b_item = _pick_order(
        admin_products, lambda item: _customer_set(item) == {"customer-b"}
    )
    po_n_item = _pick_order(admin_products, lambda item: not _customer_set(item))
    po_a = _order_id(po_a_item)
    po_b = _order_id(po_b_item)
    po_n = _order_id(po_n_item)
    po_a_customers = _customer_set(po_a_item) if po_a_item else set()
    po_b_customers = _customer_set(po_b_item) if po_b_item else set()
    po_n_customers = _customer_set(po_n_item) if po_n_item else set()
    discovery_ok = (
        bool(po_a and po_b and po_n)
        and len({po_a, po_b, po_n}) == 3
        and po_a_customers == {"customer-a"}
        and po_b_customers == {"customer-b"}
        and po_n_customers == set()
    )
    check(
        "existing-seed discovery: po-a (customer-a), po-b (customer-b), "
        "po-n (no customer) without order submission",
        discovery_ok,
        f"po-a={po_a or 'missing'} po-b={po_b or 'missing'} po-n={po_n or 'missing'}",
    )

    # ---- projection rows: admin-derived own/inherited expectation (D1) --
    own_rows, total_rows = api.projection_counts()
    actual_inherited = total_rows - own_rows
    expected_own = projection_expectation.own_rows
    expected_inherited = projection_expectation.inherited_rows
    projection_ok = (
        own_rows == expected_own
        and actual_inherited >= 0
        and actual_inherited == expected_inherited
        and total_rows == own_rows + actual_inherited
    )
    check(
        "dev seed: product_order_customer own/inherited rows match "
        "admin-derived expectation",
        projection_ok,
        f"own actual={own_rows} derived={expected_own}; "
        f"inherited actual={actual_inherited} derived={expected_inherited}; "
        f"customer-bearing orders="
        f"{projection_expectation.customer_bearing_orders} "
        f"revision orders={projection_expectation.revision_orders}",
    )

    # ---- admin service orders: page + derive effective distribution -----
    admin_services, service_total, service_page_problems = _fetch_collection_all(
        api, API_SO, "/serviceOrder", admin
    )
    derived_service_distribution = derive_service_distribution(
        admin_services, effective_keys
    )
    db_service_distribution = api.service_customer_distribution()
    service_consistency_problems = distribution_problems(
        db_service_distribution, derived_service_distribution
    )
    check(
        "dev seed: service-order distribution matches admin-derived effective "
        "customer references",
        not service_page_problems
        and not service_consistency_problems
        and len(admin_services) == service_total,
        f"pages_ok={not service_page_problems} total={service_total} "
        f"n={len(admin_services)} "
        f"derived={_format_distribution(derived_service_distribution)} "
        f"db={_format_distribution(db_service_distribution)}"
        + (" " + " ".join(service_page_problems) if service_page_problems else "")
        + (
            " " + " ".join(service_consistency_problems)
            if service_consistency_problems
            else ""
        ),
    )

    # ---- galaxy-pm product collection (expectations derived) ------------
    pm_product_expected_total = sum(
        1
        for order_id in admin_product_ids
        if "customer-a" in effective_keys.get(order_id, set())
    )
    pm_limit = 50
    pm_page1 = api.request(
        API_PO,
        "GET",
        "/productOrder",
        token=pm,
        params={"limit": pm_limit, "offset": 0},
    )
    pm_items1 = pm_page1.body if isinstance(pm_page1.body, list) else []
    page1_total = pm_page1.headers.get("x-total-count", "")
    page1_result = pm_page1.headers.get("x-result-count", "")
    page1_expected_result = min(pm_limit, pm_product_expected_total)
    page1_customers_ok = all("customer-a" in _customer_set(item) for item in pm_items1)
    check(
        "galaxy-pm product list page 1: total maps to customer-a effective "
        "orders, page respects limit, every item customer-a",
        pm_page1.status == 200
        and page1_total == str(pm_product_expected_total)
        and page1_result == str(page1_expected_result)
        and len(pm_items1) == page1_expected_result
        and page1_customers_ok,
        f"status={pm_page1.status} total={page1_total} "
        f"expected={pm_product_expected_total} result={page1_result} "
        f"expected_result={page1_expected_result} n={len(pm_items1)} "
        f"customers_ok={page1_customers_ok}",
    )
    pm_page2 = api.request(
        API_PO,
        "GET",
        "/productOrder",
        token=pm,
        params={"limit": pm_limit, "offset": 50},
    )
    pm_items2 = pm_page2.body if isinstance(pm_page2.body, list) else []
    page2_total = pm_page2.headers.get("x-total-count", "")
    page2_result = pm_page2.headers.get("x-result-count", "")
    page2_expected_result = max(0, min(pm_limit, pm_product_expected_total - 50))
    page2_customers_ok = all("customer-a" in _customer_set(item) for item in pm_items2)
    check(
        "galaxy-pm product list offset=50&limit=50: page count derived from "
        "customer-a scope and every item customer-a",
        pm_page2.status == 200
        and page2_total == str(pm_product_expected_total)
        and page2_result == str(page2_expected_result)
        and len(pm_items2) == page2_expected_result
        and page2_customers_ok,
        f"status={pm_page2.status} total={page2_total} "
        f"expected={pm_product_expected_total} result={page2_result} "
        f"expected_result={page2_expected_result} n={len(pm_items2)} "
        f"customers_ok={page2_customers_ok}",
    )

    # ---- galaxy-pm scoped state total (CR-10) ---------------------------
    expected_state_total = derive_scoped_state_count(
        admin_products, effective_keys, "customer-a", "inProgress"
    )
    pm_state_response = api.request(
        API_PO,
        "GET",
        "/productOrder",
        token=pm,
        params={"state": "inProgress", "limit": 50, "offset": 0},
    )
    state_problems = scoped_state_problems(
        pm_state_response,
        expected_total=expected_state_total,
        limit=50,
        customer_key="customer-a",
        state="inProgress",
    )
    state_items = (
        pm_state_response.body if isinstance(pm_state_response.body, list) else []
    )
    check(
        "galaxy-pm product list state=inProgress: X-Total-Count matches the "
        "admin-derived customer-a inProgress count and every item is inProgress customer-a",
        not state_problems,
        f"status={pm_state_response.status} "
        f"total={pm_state_response.headers.get('x-total-count', '')} "
        f"expected={expected_state_total} "
        f"result={pm_state_response.headers.get('x-result-count', '')} "
        f"items={len(state_items)}"
        + (" " + " ".join(state_problems) if state_problems else ""),
    )

    # ---- galaxy-pm single reads ----------------------------------------
    if po_a:
        po_a_resp = api.request(API_PO, "GET", f"/productOrder/{po_a}", token=pm)
        body_id = po_a_resp.body.get("id") if isinstance(po_a_resp.body, dict) else None
        check(
            "galaxy-pm GET /productOrder/{po-a} -> 200",
            po_a_resp.status == 200 and body_id == po_a,
            f"status={po_a_resp.status} id={body_id}",
        )
    else:
        check(
            "galaxy-pm GET /productOrder/{po-a} -> 200",
            False,
            "po-a not discovered from the admin seed",
        )
    if po_b:
        po_b_resp = api.request(API_PO, "GET", f"/productOrder/{po_b}", token=pm)
        po_b_problems = refusal_problems(
            po_b_resp, 403, forbidden_substrings=(po_b, "customer-b")
        )
        check(
            "galaxy-pm GET /productOrder/{po-b} -> 403 TMF Error, no order data "
            "or count headers",
            not po_b_problems,
            "; ".join(po_b_problems)
            if po_b_problems
            else "status=403 keys subset of TMF Error, no counts",
        )
    else:
        check(
            "galaxy-pm GET /productOrder/{po-b} -> 403 TMF Error, no order data "
            "or count headers",
            False,
            "po-b not discovered from the admin seed",
        )
    if po_n:
        po_n_resp = api.request(API_PO, "GET", f"/productOrder/{po_n}", token=pm)
        po_n_problems = refusal_problems(po_n_resp, 403, forbidden_substrings=(po_n,))
        check(
            "galaxy-pm GET /productOrder/{po-n} -> 403 TMF Error, no order data "
            "or count headers",
            not po_n_problems,
            "; ".join(po_n_problems)
            if po_n_problems
            else "status=403 keys subset of TMF Error, no counts",
        )
    else:
        check(
            "galaxy-pm GET /productOrder/{po-n} -> 403 TMF Error, no order data "
            "or count headers",
            False,
            "po-n not discovered from the admin seed",
        )

    # ---- galaxy-pm service collection (expectations derived) ------------
    pm_service_expected_total = count_services_in_scope(
        admin_services, effective_keys, {"customer-a"}
    )
    pm_services = api.request(
        API_SO, "GET", "/serviceOrder", token=pm, params={"limit": 1000, "offset": 0}
    )
    pm_service_items = pm_services.body if isinstance(pm_services.body, list) else []
    pm_service_total_header = pm_services.headers.get("x-total-count", "")
    pm_service_result_header = pm_services.headers.get("x-result-count", "")
    pm_service_expected_result = min(1000, pm_service_expected_total)
    so_a = next(
        (
            str(item["id"])
            for item in pm_service_items
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
        ),
        None,
    )
    check(
        "galaxy-pm service list: total matches customer-a effective service count",
        pm_services.status == 200
        and pm_service_total_header == str(pm_service_expected_total)
        and pm_service_result_header == str(pm_service_expected_result)
        and len(pm_service_items) == pm_service_expected_result
        and so_a is not None,
        f"status={pm_services.status} total={pm_service_total_header} "
        f"expected={pm_service_expected_total} result={pm_service_result_header} "
        f"expected_result={pm_service_expected_result} "
        f"n={len(pm_service_items)} so-a={so_a or 'missing'}",
    )

    # ---- unrestricted readers (totals equal admin-derived all-order counts)
    for role_label, token in (("admin", admin), ("orderOperations", ops)):
        resp = api.request(
            API_PO,
            "GET",
            "/productOrder",
            token=token,
            params={"limit": 1000, "offset": 0},
        )
        total = resp.headers.get("x-total-count", "")
        result = resp.headers.get("x-result-count", "")
        items = resp.body if isinstance(resp.body, list) else []
        expected_result = min(1000, product_total)
        check(
            f"{role_label} product list: total matches admin-derived product count",
            resp.status == 200
            and total == str(product_total)
            and result == str(expected_result)
            and len(items) == expected_result,
            f"status={resp.status} total={total} expected={product_total} "
            f"result={result} expected_result={expected_result} n={len(items)}",
        )
    for role_label, token in (("orderOperations", ops), ("admin", admin)):
        resp = api.request(
            API_SO,
            "GET",
            "/serviceOrder",
            token=token,
            params={"limit": 1000, "offset": 0},
        )
        total = resp.headers.get("x-total-count", "")
        result = resp.headers.get("x-result-count", "")
        items = resp.body if isinstance(resp.body, list) else []
        expected_result = min(1000, service_total)
        check(
            f"{role_label} service list: total matches admin-derived service count",
            resp.status == 200
            and total == str(service_total)
            and result == str(expected_result)
            and len(items) == expected_result,
            f"status={resp.status} total={total} expected={service_total} "
            f"result={result} expected_result={expected_result} n={len(items)}",
        )

    # ---- machine Client (service-ordering M2M) -------------------------
    m2m_product = api.request(
        API_PO,
        "GET",
        "/productOrder",
        token=m2m,
        params={"limit": 1000, "offset": 0},
    )
    m2m_product_items = m2m_product.body if isinstance(m2m_product.body, list) else []
    m2m_product_expected_result = min(1000, product_total)
    check(
        "machine Client (service-ordering M2M) product list: total matches "
        "admin-derived product count",
        m2m_product.status == 200
        and m2m_product.headers.get("x-total-count", "") == str(product_total)
        and m2m_product.headers.get("x-result-count", "")
        == str(m2m_product_expected_result)
        and len(m2m_product_items) == m2m_product_expected_result,
        f"status={m2m_product.status} "
        f"total={m2m_product.headers.get('x-total-count', '')} "
        f"expected={product_total} "
        f"result={m2m_product.headers.get('x-result-count', '')} "
        f"expected_result={m2m_product_expected_result} "
        f"n={len(m2m_product_items)}",
    )
    m2m_service = api.request(
        API_SO,
        "GET",
        "/serviceOrder",
        token=m2m,
        params={"limit": 1000, "offset": 0},
    )
    m2m_service_items = m2m_service.body if isinstance(m2m_service.body, list) else []
    m2m_service_expected_result = min(1000, service_total)
    check(
        "machine Client (service-ordering M2M) service list: total matches "
        "admin-derived service count",
        m2m_service.status == 200
        and m2m_service.headers.get("x-total-count", "") == str(service_total)
        and m2m_service.headers.get("x-result-count", "")
        == str(m2m_service_expected_result)
        and len(m2m_service_items) == m2m_service_expected_result,
        f"status={m2m_service.status} "
        f"total={m2m_service.headers.get('x-total-count', '')} "
        f"expected={service_total} "
        f"result={m2m_service.headers.get('x-result-count', '')} "
        f"expected_result={m2m_service_expected_result} "
        f"n={len(m2m_service_items)}",
    )

    # ---- auditRecord unchanged -----------------------------------------
    audit_pm = api.request(API_PO, "GET", "/auditRecord", token=pm, params={"limit": 1})
    audit_pm_problems = refusal_problems(audit_pm, 403)
    check(
        "auditRecord: galaxy-pm -> 403 TMF Error, no count headers",
        not audit_pm_problems,
        "; ".join(audit_pm_problems)
        if audit_pm_problems
        else "status=403 keys subset of TMF Error, no counts",
    )
    audit_ops = api.request(
        API_PO, "GET", "/auditRecord", token=ops, params={"limit": 1}
    )
    audit_ops_items = audit_ops.body if isinstance(audit_ops.body, list) else []
    check(
        "auditRecord: orderOperations -> 200",
        audit_ops.status == 200 and isinstance(audit_ops.body, list),
        f"status={audit_ops.status} n={len(audit_ops_items)}",
    )

    # ---- Portal-linked order reads (D2/CR-6) ---------------------------
    portal_ok, portal_detail = _portal_linked_order_check(
        api, pm, admin_products, effective_keys, admin
    )
    check(
        "Portal-linked order reads for galaxy-pm follow the scope rule "
        "(200 in-scope / 403 out-of-scope or no customer / 404 unknown)",
        portal_ok,
        portal_detail,
    )

    # ---- policy outage path not enabled in dev (D3) --------------------
    disabled, outage_detail = api.policy_outage_disabled()
    outage_ok, outage_message = policy_outage_check(disabled, outage_detail)
    check(
        "policy outage path not enabled in dev (GALAXY_POLICY_FORCE_FAIL and "
        "GALAXY_CEDAR_TARGET_ANY_MODE absent on both ordering API functions)",
        outage_ok,
        outage_message,
    )

    # ---- TM-04 real Verified Permissions -------------------------------
    tm04_result = api.evaluate_tm04()
    for name, ok, detail in evaluate_tm04_checks(tm04_result):
        check(name, ok, detail)
    if not tm04_result.supported:
        print(
            "TM-04: route the _CONTAINS_ANY = False no-sentinel fallback "
            "to backend-developer"
        )

    # ---- performance measurement ---------------------------------------
    # D4: baseline-adjusted service latency — one same-run unauthenticated 401
    # baseline per ordering API host (1 warm-up + N measured), then each shape
    # adjusted per sample by max(0, sample - baseline_p50).
    baseline_samples: dict[str, list[float]] = {}
    baseline_errors: dict[str, str] = {}
    for api_name, baseline_path, host_label in (
        (API_PO, "/productOrder", "product-ordering host"),
        (API_SO, "/serviceOrder", "service-ordering host"),
    ):
        samples, error = _measure_baseline(
            api,
            api_name,
            baseline_path,
            perf_requests,
            params={"limit": 50, "offset": 0},
        )
        if error:
            baseline_errors[api_name] = error
            check(
                f"performance baseline: {host_label} unauthenticated 401 "
                f"(n>={MIN_PERF_SAMPLES})",
                False,
                error,
            )
        else:
            baseline_samples[api_name] = samples
            b_p50 = percentile_ms(samples, 50.0)
            b_p95 = percentile_ms(samples, 95.0)
            check(
                f"performance baseline: {host_label} unauthenticated 401 "
                f"(n>={MIN_PERF_SAMPLES})",
                len(samples) >= MIN_PERF_SAMPLES,
                f"n={len(samples)} baseline p50={b_p50:.1f}ms "
                f"p95={b_p95:.1f}ms (same-run 401 baseline to the collection URL)",
            )

    shape_specs: list[ShapeSpec] = [
        ShapeSpec(
            id="product_collection_limit_50",
            label="product collection limit=50",
            api=API_PO,
            path="/productOrder",
            params={"limit": 50, "offset": 0},
            p50_ms=200.0,
            p95_ms=600.0,
        ),
        ShapeSpec(
            id="product_collection_limit_1000",
            label="product collection limit=1000",
            api=API_PO,
            path="/productOrder",
            params={"limit": 1000, "offset": 0},
            p50_ms=200.0,
            p95_ms=1000.0,
        ),
        ShapeSpec(
            id="product_single_order",
            label="product single order",
            api=API_PO,
            path=f"/productOrder/{po_a}" if po_a else "",
            params=None,
            p50_ms=150.0,
            p95_ms=500.0,
        ),
        ShapeSpec(
            id="product_item_relationships",
            label="product item relationships",
            api=API_PO,
            path=(f"/productOrder/{po_a}/productOrderItemRelationship" if po_a else ""),
            params={"limit": 50, "offset": 0},
            p50_ms=150.0,
            p95_ms=500.0,
        ),
        ShapeSpec(
            id="service_collection_limit_50",
            label="service collection limit=50",
            api=API_SO,
            path="/serviceOrder",
            params={"limit": 50, "offset": 0},
            p50_ms=200.0,
            p95_ms=600.0,
        ),
        ShapeSpec(
            id="service_single_order",
            label="service single order",
            api=API_SO,
            path=f"/serviceOrder/{so_a}" if so_a else "",
            params=None,
            p50_ms=150.0,
            p95_ms=500.0,
        ),
    ]
    for shape in shape_specs:
        if not shape.path:
            check(
                _perf_check_name(shape),
                False,
                "seed order id for this shape was not discovered",
            )
            continue
        if shape.api not in baseline_samples:
            check(
                _perf_check_name(shape),
                False,
                f"baseline unavailable: {baseline_errors.get(shape.api, 'missing')}",
            )
            continue
        warmup = api.request(
            shape.api, "GET", shape.path, token=pm, params=shape.params
        )
        if warmup.status != 200:
            check(
                _perf_check_name(shape),
                False,
                f"warm-up request status={warmup.status}",
            )
            continue
        samples: list[float] = []
        measurement_failure = ""
        for _ in range(perf_requests):
            started_ns = time.perf_counter_ns()
            response = api.request(
                shape.api, "GET", shape.path, token=pm, params=shape.params
            )
            elapsed_ms = (time.perf_counter_ns() - started_ns) / 1_000_000.0
            if response.status != 200:
                measurement_failure = f"measured request status={response.status}"
                break
            samples.append(elapsed_ms)
        if measurement_failure:
            check(_perf_check_name(shape), False, measurement_failure)
            continue
        baseline_p50 = percentile_ms(baseline_samples[shape.api], 50.0)
        baseline_p95 = percentile_ms(baseline_samples[shape.api], 95.0)
        ok, detail = performance_verdict(shape, samples, baseline_p50, baseline_p95)
        check(_perf_check_name(shape), ok, detail)

    return 1 if failures else 0


# ---------------------------------------------------------------------------
# Self-check and entry points
# ---------------------------------------------------------------------------


def self_check() -> int:
    api = FakeSmokeApi()
    tokens = {
        "admin": "tok-admin",
        "pm": "tok-pm",
        "ops": "tok-ops",
        "m2m": "tok-m2m",
    }
    code = run_smoke(api, tokens, perf_requests=MIN_PERF_SAMPLES)
    if code != 0:
        print(f"smoke self-check FAILED (exit {code})")
        return code

    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(
            f"{'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail else "")
        )
        if not ok:
            failures.append(name)

    # Negative control: unsupported containsAny records the routing.
    unsupported = evaluate_tm04_checks(
        Tm04Result(supported=False, reason="ValidationException", decisions={})
    )
    unsupported_detail = " | ".join(detail for _, ok, detail in unsupported if not ok)
    check(
        "self-check: TM-04 unsupported containsAny fails and routes the "
        "_CONTAINS_ANY = False no-sentinel fallback to backend-developer",
        len(unsupported) == 1
        and not unsupported[0][1]
        and "backend-developer" in unsupported_detail
        and "_CONTAINS_ANY = False" in unsupported_detail
        and "no-sentinel" in unsupported_detail,
        unsupported_detail[:200],
    )

    # Negative control: a wrong TM-04 decision is a failing check.
    wrong_decisions = {case.id: "DENY" for case in TM04_CASES}
    wrong_decisions["assigned_multi_customer"] = "ALLOW"
    wrong_checks = evaluate_tm04_checks(
        Tm04Result(supported=True, reason=None, decisions=wrong_decisions)
    )
    check(
        "self-check: TM-04 decision mismatch is reported as a failure",
        any(not ok for _, ok, _ in wrong_checks),
        f"failed={[name for name, ok, _ in wrong_checks if not ok][:1]}",
    )

    # Negative control: performance target comparison rejects over-budget data.
    shape = ShapeSpec(
        id="synthetic",
        label="synthetic",
        api=API_PO,
        path="/productOrder",
        params=None,
        p50_ms=200.0,
        p95_ms=600.0,
    )
    bad_ok, bad_detail = performance_verdict(shape, [1000.0] * MIN_PERF_SAMPLES)
    good_ok, good_detail = performance_verdict(shape, [100.0] * MIN_PERF_SAMPLES)
    check(
        "self-check: performance comparison rejects an over-budget sample set "
        "and accepts an in-budget set",
        not bad_ok and good_ok,
        f"bad={bad_detail[:80]} good={good_detail[:80]}",
    )

    # D4 control: baseline-adjusted pass (raw p50 over target, adjusted inside)
    # and an adjusted fail case.
    adjusted_pass, pass_detail = performance_verdict(
        shape,
        [245.0] * MIN_PERF_SAMPLES,
        baseline_p50_ms=137.0,
        baseline_p95_ms=180.0,
    )
    adjusted_fail, fail_detail = performance_verdict(
        shape,
        [345.0] * MIN_PERF_SAMPLES,
        baseline_p50_ms=137.0,
        baseline_p95_ms=180.0,
    )
    check(
        "self-check: D4 baseline-adjusted perf accepts raw p50 over target when "
        "adjusted fits and rejects adjusted over-budget",
        adjusted_pass
        and not adjusted_fail
        and "adjusted" in pass_detail
        and "raw" in pass_detail
        and "baseline" in pass_detail,
        f"pass={pass_detail[:160]} fail={fail_detail[:120]}",
    )

    # Negative control: URL guard.
    guard_ok = True
    guard_notes: list[str] = []
    for bad_url in ("http://example.test/orders", "https://evil.example.test/orders"):
        try:
            validate_api_url(bad_url, "test", allow_any=False)
            guard_ok = False
            guard_notes.append(f"accepted {bad_url}")
        except ConfigError:
            pass
    try:
        accepted = validate_api_url(
            "https://abc.execute-api.us-east-2.amazonaws.com",
            "test",
            allow_any=False,
        )
        if accepted != "https://abc.execute-api.us-east-2.amazonaws.com":
            guard_ok = False
            guard_notes.append("execute-api URL altered")
    except ConfigError:
        guard_ok = False
        guard_notes.append("rejected execute-api URL")
    check(
        "self-check: URL guard accepts only https us-east-2 API Gateway endpoints "
        "unless --allow-url is set",
        guard_ok,
        "; ".join(guard_notes) or "ok",
    )

    # Negative control: refusal integrity checks.
    good_refusal = HttpResponse(
        403, {"code": "403", "reason": "Forbidden", "status": "403"}, {}
    )
    bad_refusal = HttpResponse(
        403,
        {
            "code": "403",
            "reason": "Forbidden",
            "relatedParty": [{"role": "customer"}],
        },
        {"x-total-count": "1"},
    )
    wrong_status = HttpResponse(200, {"id": "po-1", "state": "inProgress"}, {})
    check(
        "self-check: refusal check rejects order data, non-TMF keys, count headers "
        "and a non-403 status",
        not refusal_problems(good_refusal, 403)
        and bool(refusal_problems(bad_refusal, 403))
        and bool(refusal_problems(wrong_status, 403)),
        "valid refusal accepted; invalid refusals rejected",
    )

    # Negative control: policy outage check.
    outage_ok, _ = policy_outage_check(True, "absent")
    outage_bad, outage_bad_detail = policy_outage_check(
        False, "GALAXY_POLICY_FORCE_FAIL present on ProductOrderingApiFunction"
    )
    check(
        "self-check: policy outage check fails when GALAXY_POLICY_FORCE_FAIL "
        "is present",
        outage_ok
        and not outage_bad
        and "GALAXY_POLICY_FORCE_FAIL" in outage_bad_detail,
        outage_bad_detail[:160],
    )

    # Negative control: seed distribution drift.
    drifted = distribution_problems(
        {
            "customer-a": 59,
            "cust-1": 27,
            "customer-b": 17,
            "party-acme": 17,
            "<none>": 263,
        },
        {
            "customer-a": 60,
            "cust-1": 27,
            "customer-b": 17,
            "party-acme": 17,
            "<none>": 263,
        },
    )
    clean = distribution_problems(
        {
            "customer-a": 60,
            "cust-1": 27,
            "customer-b": 17,
            "party-acme": 17,
            "<none>": 263,
        },
        {
            "customer-a": 60,
            "cust-1": 27,
            "customer-b": 17,
            "party-acme": 17,
            "<none>": 263,
        },
    )
    check(
        "self-check: seed distribution drift is reported with the measured counts",
        bool(drifted) and not clean,
        " | ".join(drifted)[:160],
    )

    # D3 controls: CDK 64-char truncated Lambda names, stack-resource lookup
    # and both environment flags absent.
    truncated_product = (
        "Galaxy-dev-ProductOrderin-ProductOrderingApiFuncti-KhIZa6f2Jety"
    )
    truncated_service = (
        "Galaxy-dev-ServiceOrderin-ServiceOrderingApiFuncti-OVXO7IE73C0R"
    )
    name_match_ok = (
        _cdk_name_matches(
            PRODUCT_ORDERING_STACK,
            "ProductOrderingApiFunction",
            truncated_product,
        )
        and _cdk_name_matches(
            SERVICE_ORDERING_STACK,
            "ServiceOrderingApiFunction",
            truncated_service,
        )
        and not _cdk_name_matches(
            PRODUCT_ORDERING_STACK,
            "ProductOrderingApiFunction",
            "Galaxy-dev-ProductOrdering-ProductOrderingConsumerFunction-abc123",
        )
        and not _cdk_name_matches(
            PRODUCT_ORDERING_STACK,
            "ProductOrderingApiFunction",
            "Galaxy-dev-ServiceOrderin-ServiceOrderingApiFuncti-OVXO7IE73C0R",
        )
    )
    check(
        "self-check: D3 truncated CDK Lambda names match their ordering API "
        "construct and reject other constructs/stacks",
        name_match_ok,
        f"product={truncated_product} service={truncated_service}",
    )
    stack_resources = [
        {
            "LogicalResourceId": "ProductOrderingApiFunctionA1B2C3D4",
            "PhysicalResourceId": truncated_product,
            "ResourceType": "AWS::Lambda::Function",
        },
        {
            "LogicalResourceId": "ProductOrderingConsumerFunctionE5F6A7B8",
            "PhysicalResourceId": "Galaxy-dev-ProductOrdering-ProductOrderingConsumerFunction-x",
            "ResourceType": "AWS::Lambda::Function",
        },
        {
            "LogicalResourceId": "ProductOrderingApiRole9A8B7C6D",
            "PhysicalResourceId": "role-arn",
            "ResourceType": "AWS::IAM::Role",
        },
    ]
    picked_resources = _select_api_functions_from_stack_resources(
        PRODUCT_ORDERING_STACK,
        "ProductOrderingApiFunction",
        stack_resources,
    )
    picked_lambda_list = _select_api_functions_from_lambda_list(
        PRODUCT_ORDERING_STACK,
        "ProductOrderingApiFunction",
        [
            {"FunctionName": truncated_product},
            {
                "FunctionName": "Galaxy-dev-ProductOrdering-ProductOrderingConsumerFunction-x"
            },
        ],
    )
    check(
        "self-check: D3 API Lambda lookup selects the API function from stack "
        "resources and truncated-name Lambda list results",
        picked_resources == [truncated_product]
        and picked_lambda_list == [truncated_product],
        f"resources={picked_resources} list={picked_lambda_list}",
    )
    env_problem_cases = [
        (
            "force-fail",
            _function_env_problems(
                [(truncated_product, {POLICY_FORCE_FAIL_ENV: "true"})]
            ),
        ),
        (
            "cedar-toggle",
            _function_env_problems(
                [(truncated_service, {CEDAR_TARGET_ANY_ENV: "true"})]
            ),
        ),
    ]
    clean_env = _function_env_problems(
        [
            (truncated_product, {}),
            (truncated_service, {"GALAXY_VP_POLICY_STORE_ID": "store"}),
        ]
    )
    outage_clean, _ = policy_outage_status(
        {
            "product-ordering": [truncated_product],
            "service-ordering": [truncated_service],
        },
        [(truncated_product, {}), (truncated_service, {})],
    )
    outage_missing, missing_detail = policy_outage_status(
        {"product-ordering": [truncated_product], "service-ordering": []},
        [(truncated_product, {})],
    )
    check(
        "self-check: D3 env check rejects GALAXY_POLICY_FORCE_FAIL or "
        "GALAXY_CEDAR_TARGET_ANY_MODE and requires both API functions",
        all(bool(problems) for _, problems in env_problem_cases)
        and not clean_env
        and outage_clean
        and not outage_missing
        and "service-ordering" in missing_detail,
        f"problems={[name for name, problems in env_problem_cases if problems]} "
        f"clean={outage_clean} missing={outage_missing}",
    )

    # D1 controls: admin-derived projection/service expectations (own rows,
    # inherited revision chain, own-ref stop, cycle termination) and paging.
    synthetic_orders = [
        {
            "id": "root",
            "relatedParty": [
                {"role": "customer", "partyOrPartyRole": {"id": "customer-a"}}
            ],
        },
        {
            "id": "rev1",
            "orderRelationship": [{"id": "root", "relationshipType": "supplements"}],
        },
        {
            "id": "rev2",
            "orderRelationship": [{"id": "rev1", "relationshipType": "supplements"}],
        },
        {
            "id": "own-rev",
            "relatedParty": [
                {"role": "customer", "partyOrPartyRole": {"id": "customer-b"}}
            ],
            "orderRelationship": [{"id": "root", "relationshipType": "supplements"}],
        },
        {
            "id": "cycle-a",
            "orderRelationship": [{"id": "cycle-b", "relationshipType": "supplements"}],
        },
        {
            "id": "cycle-b",
            "orderRelationship": [{"id": "cycle-a", "relationshipType": "supplements"}],
        },
    ]
    synthetic_expectation = derive_projection_expectation(synthetic_orders)
    check(
        "self-check: D1 projection expectation derives own rows, inherited "
        "revision chains, own-ref stop and cycle termination",
        synthetic_expectation.own_rows == 2
        and synthetic_expectation.inherited_rows == 2
        and synthetic_expectation.customer_bearing_orders == 2
        and synthetic_expectation.revision_orders == 5
        and synthetic_expectation.effective_keys.get("rev2") == {"customer-a"}
        and synthetic_expectation.effective_keys.get("own-rev") == {"customer-b"}
        and synthetic_expectation.effective_keys.get("cycle-a") == set(),
        f"own={synthetic_expectation.own_rows} "
        f"inherited={synthetic_expectation.inherited_rows} "
        f"revisions={synthetic_expectation.revision_orders}",
    )
    synthetic_services = [
        {"id": "s1", "relatedEntity": [{"role": "productOrder", "id": "root"}]},
        {"id": "s2", "relatedEntity": [{"role": "productOrder", "id": "rev2"}]},
        {"id": "s3", "relatedEntity": [{"role": "productOrder", "id": "missing"}]},
    ]
    synthetic_service_distribution = derive_service_distribution(
        synthetic_services, synthetic_expectation.effective_keys
    )
    check(
        "self-check: D1 service distribution resolves each service order's "
        "originating product order effective customer refs",
        synthetic_service_distribution == {"customer-a": 2, "<none>": 1},
        _format_distribution(synthetic_service_distribution),
    )
    paged_api = FakeSmokeApi()
    paged_items, paged_total, paged_problems = _fetch_collection_all(
        paged_api,
        API_PO,
        "/productOrder",
        "tok-admin",
        page_limit=100,
    )
    check(
        "self-check: D1 admin product paging aggregates every page",
        paged_total == len(paged_api.orders)
        and len(paged_items) == paged_total
        and not paged_problems
        and paged_total > 100,
        f"total={paged_total} n={len(paged_items)} pages_ok={not paged_problems}",
    )

    # D2 controls: portal verdict accepts the fixture limitation (no customer-a
    # umbrella/child classification) when linked orders follow 200/403, and
    # rejects in-scope/out-of-scope violations.
    fixture_ok, fixture_detail = portal_check_verdict(
        linked_total=4,
        in_scope_total=0,
        in_scope_failures=[],
        out_scope_total=4,
        out_scope_failures=[],
        unknown_total=0,
        unknown_failures=[],
        unclassified=[],
        umbrella_count=0,
        child_count=0,
        source="synthetic",
    )
    in_scope_bad, _ = portal_check_verdict(
        linked_total=2,
        in_scope_total=1,
        in_scope_failures=["bad"],
        out_scope_total=1,
        out_scope_failures=[],
        unknown_total=0,
        unknown_failures=[],
        unclassified=[],
        umbrella_count=0,
        child_count=0,
        source="synthetic",
    )
    out_scope_bad, _ = portal_check_verdict(
        linked_total=2,
        in_scope_total=1,
        in_scope_failures=[],
        out_scope_total=1,
        out_scope_failures=["bad"],
        unknown_total=0,
        unknown_failures=[],
        unclassified=[],
        umbrella_count=0,
        child_count=0,
        source="synthetic",
    )
    check(
        "self-check: D2 portal verdict accepts no customer-a umbrella/child "
        "fixture when linked orders follow 200/403 and rejects violations",
        fixture_ok
        and not in_scope_bad
        and not out_scope_bad
        and "umbrella=0 child=0" in fixture_detail,
        fixture_detail[:180],
    )

    # CR-6 controls: an unknown milestone-linked id is classified unknown and
    # passes when admin and PM GET /productOrder/{id} return clean 404 TMF
    # Errors; it fails when the PM GET is not 404.
    unknown_portal_api = FakeSmokeApi()
    unknown_items, _, _ = _fetch_collection_all(
        unknown_portal_api, API_PO, "/productOrder", "tok-admin"
    )
    unknown_expectation = derive_projection_expectation(unknown_items)
    unknown_ok, unknown_detail = _portal_linked_order_check(
        unknown_portal_api,
        "tok-pm",
        unknown_items,
        unknown_expectation.effective_keys,
        "tok-admin",
    )
    check(
        "self-check: CR-6 unknown milestone-linked id passes when admin and PM "
        "GET /productOrder/{id} return clean 404 TMF Error",
        unknown_ok
        and "unknown=1" in unknown_detail
        and "unknown_404=1" in unknown_detail
        and "in_scope_200=2" in unknown_detail
        and "out_scope_403_ok=2" in unknown_detail,
        unknown_detail[:200],
    )
    admin_404 = HttpResponse(
        404, {"code": "404", "reason": "NotFound", "status": "404"}, {}
    )
    good_pm_404 = HttpResponse(
        404, {"code": "404", "reason": "NotFound", "status": "404"}, {}
    )
    bad_pm_404_count = HttpResponse(
        404,
        {"code": "404", "reason": "NotFound", "status": "404"},
        {"x-total-count": "0"},
    )
    bad_pm_403 = HttpResponse(
        403, {"code": "403", "reason": "Forbidden", "status": "403"}, {}
    )
    check(
        "self-check: CR-6 unknown 404 requires a clean TMF Error with no "
        "data/count headers and rejects a non-404 PM status",
        not unknown_linked_order_problems(admin_404, good_pm_404, "unknown-id")
        and bool(
            unknown_linked_order_problems(admin_404, bad_pm_404_count, "unknown-id")
        )
        and bool(unknown_linked_order_problems(admin_404, bad_pm_403, "unknown-id")),
        "valid 404 accepted; count-header 404 and 403 refusal rejected",
    )

    class _Non404UnknownPortalApi(FakeSmokeApi):
        def request(
            self,
            api: str,
            method: str,
            path: str,
            *,
            token: str | None = None,
            params: dict[str, Any] | None = None,
            headers: dict[str, str] | None = None,
        ) -> HttpResponse:
            if (
                api == API_PO
                and method == "GET"
                and path == f"/productOrder/{FAKE_UNKNOWN_MILESTONE_ORDER_ID}"
                and token == "tok-pm"
            ):
                return HttpResponse(
                    200,
                    {
                        "id": FAKE_UNKNOWN_MILESTONE_ORDER_ID,
                        "state": "acknowledged",
                    },
                    {},
                )
            return super().request(
                api, method, path, token=token, params=params, headers=headers
            )

    bad_unknown_api = _Non404UnknownPortalApi()
    bad_unknown_items, _, _ = _fetch_collection_all(
        bad_unknown_api, API_PO, "/productOrder", "tok-admin"
    )
    bad_unknown_expectation = derive_projection_expectation(bad_unknown_items)
    bad_unknown_ok, bad_unknown_detail = _portal_linked_order_check(
        bad_unknown_api,
        "tok-pm",
        bad_unknown_items,
        bad_unknown_expectation.effective_keys,
        "tok-admin",
    )
    check(
        "self-check: CR-6 unknown milestone-linked id fails when PM GET is not 404",
        not bad_unknown_ok
        and "unknown_bad=1" in bad_unknown_detail
        and "unknown_404=0" in bad_unknown_detail,
        bad_unknown_detail[:200],
    )

    # CR-10 control: scoped state count derivation pass and fail cases.
    state_orders = [
        {
            "id": "a1",
            "state": "inProgress",
            "relatedParty": [
                {"role": "customer", "partyOrPartyRole": {"id": "customer-a"}}
            ],
        },
        {
            "id": "a2",
            "state": "inProgress",
            "relatedParty": [
                {"role": "customer", "partyOrPartyRole": {"id": "customer-a"}}
            ],
        },
        {
            "id": "a3",
            "state": "acknowledged",
            "relatedParty": [
                {"role": "customer", "partyOrPartyRole": {"id": "customer-a"}}
            ],
        },
        {
            "id": "b1",
            "state": "inProgress",
            "relatedParty": [
                {"role": "customer", "partyOrPartyRole": {"id": "customer-b"}}
            ],
        },
        {"id": "n1", "state": "inProgress"},
    ]
    state_expectation = derive_projection_expectation(state_orders)
    derived_state = derive_scoped_state_count(
        state_orders,
        state_expectation.effective_keys,
        "customer-a",
        "inProgress",
    )
    good_state_response = HttpResponse(
        200,
        [state_orders[0], state_orders[1]],
        {"x-total-count": "2", "x-result-count": "2"},
    )
    bad_state_response = HttpResponse(
        200,
        [state_orders[0], state_orders[3]],
        {"x-total-count": "3", "x-result-count": "2"},
    )
    check(
        "self-check: CR-10 scoped state count derivation accepts an "
        "admin-derived inProgress customer-a total and rejects a leaked/incorrect state page",
        derived_state == 2
        and not scoped_state_problems(
            good_state_response,
            expected_total=derived_state,
            limit=50,
            customer_key="customer-a",
            state="inProgress",
        )
        and bool(
            scoped_state_problems(
                bad_state_response,
                expected_total=derived_state,
                limit=50,
                customer_key="customer-a",
                state="inProgress",
            )
        ),
        f"derived={derived_state} good_total={good_state_response.headers.get('x-total-count', '')} "
        f"bad_total={bad_state_response.headers.get('x-total-count', '')}",
    )

    if failures:
        print(f"smoke self-check FAILED ({len(failures)} failures)")
        return 1
    print("smoke self-check PASS")
    return 0


def run_live(args: Any) -> int:
    if args.perf_requests < MIN_PERF_SAMPLES:
        raise ConfigError(
            f"--perf-requests must be >= {MIN_PERF_SAMPLES} (got {args.perf_requests})"
        )
    outputs = _load_outputs()
    allow_any = bool(args.allow_url)
    product_ordering_url = _resolve_api_url(
        outputs,
        PRODUCT_ORDERING_STACK,
        "ApiEndpoint",
        PO_BASE_PATH,
        args.product_ordering_url,
        "--product-ordering-url",
        allow_any,
    )
    service_ordering_url = _resolve_api_url(
        outputs,
        SERVICE_ORDERING_STACK,
        "ApiEndpoint",
        SO_BASE_PATH,
        args.service_ordering_url,
        "--service-ordering-url",
        allow_any,
    )
    project_management_url = _resolve_api_url(
        outputs,
        PROJECT_MANAGEMENT_STACK,
        "ApiEndpoint",
        PM_BASE_PATH,
        args.project_management_url,
        "--project-management-url",
        allow_any,
    )
    policy_store_id = args.policy_store_id or _resolve_output_value(
        outputs, IDENTITY_STACK, "PolicyStoreId"
    )
    if not policy_store_id:
        raise ConfigError(
            "--policy-store-id is required "
            f"({IDENTITY_STACK}.PolicyStoreId not found in outputs)"
        )
    dsql_endpoint = args.dsql_endpoint or _resolve_output_value(
        outputs, FOUNDATION_STACK, "DsqlClusterEndpoint"
    )
    if not dsql_endpoint:
        raise ConfigError(
            "--dsql-endpoint is required "
            f"({FOUNDATION_STACK}.DsqlClusterEndpoint not found in outputs)"
        )
    tokens = resolve_tokens(args, outputs, REGION)
    api = LiveSmokeApi(
        product_ordering_url=product_ordering_url,
        service_ordering_url=service_ordering_url,
        project_management_url=project_management_url,
        policy_store_id=str(policy_store_id),
        dsql_endpoint=str(dsql_endpoint),
        region=REGION,
    )
    code = run_smoke(api, tokens, perf_requests=args.perf_requests)
    if code == 0:
        print("smoke checks PASS")
    return code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Dev smoke gate and performance harness for "
            "scope-order-reads-to-assigned-customers"
        )
    )
    parser.add_argument(
        "--self-check",
        action="store_true",
        help="run every leg against an in-process fake API (no network, no AWS)",
    )
    parser.add_argument(
        "--product-ordering-url",
        default=None,
        help=(
            "product-ordering API base URL including "
            f"{PO_BASE_PATH} (default: outputs ApiEndpoint + base path)"
        ),
    )
    parser.add_argument(
        "--service-ordering-url",
        default=None,
        help=(
            "service-ordering API base URL including "
            f"{SO_BASE_PATH} (default: outputs ApiEndpoint + base path)"
        ),
    )
    parser.add_argument(
        "--project-management-url",
        default=None,
        help=(
            "project-management API base URL including "
            f"{PM_BASE_PATH} (default: outputs ApiEndpoint + base path)"
        ),
    )
    parser.add_argument(
        "--policy-store-id",
        default=None,
        help="Verified Permissions policy store id (default: outputs PolicyStoreId)",
    )
    parser.add_argument(
        "--dsql-endpoint",
        default=None,
        help="Foundation DSQL cluster endpoint for the projection/service seed counts",
    )
    parser.add_argument("--admin-token", default=None, help="galaxy-admin access token")
    parser.add_argument("--pm-token", default=None, help="galaxy-pm access token")
    parser.add_argument(
        "--ops-token", default=None, help="ops-1 orderOperations access token"
    )
    parser.add_argument(
        "--m2m-token",
        default=None,
        help="service-ordering M2M client-credentials access token",
    )
    parser.add_argument(
        "--perf-requests",
        type=int,
        default=MIN_PERF_SAMPLES,
        help=f"measured requests per performance shape (default {MIN_PERF_SAMPLES}, minimum {MIN_PERF_SAMPLES})",
    )
    parser.add_argument(
        "--allow-url",
        action="store_true",
        help="allow non-us-east-2/non-https API URLs for local testing only",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.self_check:
        return self_check()
    try:
        return run_live(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    except SmokeError as exc:
        print(f"smoke failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Dev smoke gate for assign-projects-through-user-groups (task 7.2).

Covers every leg of the change against the deployed dev environment and the
offline ``--self-check`` against an in-process fake API (no network, no AWS):

1. setup: the admin creates a temporary user group "Smoke assign through
   groups PMs" (administrator ``pm-1``, members ``pm-2`` and ``pm-noemail``,
   covered customer ``customer-b``) and one manual customer project for
   ``customer-a`` (left unassigned; no assignment rule matches ``customer-a``);
2. admin group assignment: ``POST /customerProject/{id}/assign`` with
   ``targetGroupId`` -> 200 with ``ownerGroupId``/``ownerGroupName`` (the
   owner group survives the response and the queue read); the project leaves
   the shared unassigned queue and appears in ``GET /groupQueue`` as a summary
   entry carrying the owning group's name;
3. group queue reads: a member (``pm-2``) reads the queue; a member who does
   not cover the project's customer (``pm-noemail``) reads the queue entry but
   its direct project read stays 403 (the queue read grants no direct project
   access); ``GET /groupQueue`` for a non-member (``ops-1``) is 403;
4. refusal legs: a non-member claim (``pm-3``) -> 403 naming the failing
   condition in words without the group's identity (``Caller is not a member of
   the user group that owns project '<id>'``, ADV-7; a group name or id never
   appears); a member not covering the customer (``pm-noemail``) -> 400
   whose message names the customer; a group admin naming a non-member target
   -> 403; a non-admin naming a group target -> 403; every refusal changes no
   owner; each command sends an ``Idempotency-Key`` and every refusal is a TMF
   Error echoing ``X-Correlation-Id``;
5. deletion guard: ``DELETE /userGroup/{id}`` of a group owning a project ->
   409 ``GroupOwnsProjects`` naming the project, leaving the group and the
   project intact;
6. eligible-target list: the group admin's ``GET /assignmentTarget`` person
   list offers only the eligible member; ``search`` escapes ``%`` and ``_``
   literally (they match nothing, not everyone) and never matches a labeled
   user's identifier; the group list (``kind=group``) is admin-only;
7. group-admin assignment: the group admin picks ``pm-2`` from that list and
   assigns the queued project -> 200; ``pm-2`` sees the project in
   ``GET /myFollowUps``;
8. deletion guard after reassignment: ``DELETE /userGroup/{id}`` -> 204 and
   the group is gone (404);
9. hosted Portal live channel: the deployed Portal's ``/runtime-config.js``
   carries ``VITE_APPSYNC_EVENTS_URL`` as ``wss://<host>/event/realtime`` (the
   "Live updates are not configured" banner branch is not taken) with no
   publishing key, and the page loads ``/runtime-config.js``.

The script creates one temporary group and always deletes it in a ``finally``
block (reassigning the smoke project first when a leg failed before the
group-admin assignment) so no smoke group stays behind. The manual smoke
project has no delete API and stays assigned to the member it was assigned to
(``pm-2``); it is named "Smoke assign-through-groups project".

The script never submits an order: no CPQ order, no order submission route and
no CPQ simulator call happens. If an order-submitting leg is ever added it MUST
point the CPQ simulator ``targetUrl`` at product ordering and restore the prior
value afterwards, as ``scripts/smoke_pm_assignment_and_checklists.py`` does.

Live dev operational rules: Lambda concurrency in dev is limited to 10 — run
one leg at a time (this script is sequential, no concurrency), run live smoke
and cloud-marked suites one at a time and never during a release; never run
``tests/integration/test_project_management_dev.py`` against dev; dev teardown
is human-only. This script never deploys or destroys anything.

The ``--self-check`` runs the same legs against an in-process fake API shaped
like dev (direct coverage ``pm-1`` customer-a, ``pm-2`` customer-a and
customer-b; ``pm-3`` and ``pm-noemail`` none; fixture users active), prints
the dev rules, exercises negative controls (a missing correlation id, a
non-TMF refusal body, a refusal body that names the group, an unescaped
search, an ineligible target in the list, a group list offered to a group
admin, a deletion guard that allows an owned group, a delete that fails after
reassignment, a runtime config without the live channel address or with a
publishing key, a page that skips the runtime config, a 400 coverage message
that does not name the customer, and cleanup after a failed leg), proves no
secret, token or email is printed, proves no AWS SDK is imported, and runs the
static checks (no deploy/destroy call, no shell command, no concurrency
import, no order submission). Against dev the tokens are optional; when
omitted they are obtained by programmatic sign-in (USER_PASSWORD_AUTH) of the
seeded users, with passwords read from Secrets Manager at run time and never
printed.

Usage
-----
    python scripts/smoke_assign_through_groups.py --self-check
    AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_assign_through_groups.py \\
        --api-url https://<identity-access-api>/tmf-api/identityAccessManagement/v1 \\
        --project-management-url https://<pm-api>/tmf-api/projectManagement/v5 \\
        --portal-url https://<portal>.cloudfront.net \\
        --admin-token "$ADMIN" --pm1-token "$PM1" --pm2-token "$PM2" \\
        --pm-noemail-token "$PM_NOEMAIL" --pm3-token "$PM3" --ops-token "$OPS"

Defaults resolve from ``infra/cdk-outputs.dev.json``: the identity-access base
URL from ``Galaxy-dev-IdentityAccess.IdentityAccessApiUrl``, the
project-management base URL from ``Galaxy-dev-ProjectManagement.ApiEndpoint``
and the hosted Portal from ``Galaxy-dev-WebHosting.PortalUrl``. ``--allow-url``
allows non-us-east-2/non-https URLs for local testing only. Preconditions on
dev: the dev seed has run (``scripts/seed_pm_assignment_and_checklists.py``)
so the fixture users exist and ``pm-2`` covers ``customer-a``; the fixture
users' passwords live in Secrets Manager at
``galaxy/dev/identity/fixture-<username>-password``.

Exit codes: 0 = every check passed; 1 = a check failed; 2 = usage/config error.
"""

from __future__ import annotations

import argparse
import ast
import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

ROOT = Path(__file__).resolve().parents[1]
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"
REGION = os.environ.get("AWS_REGION", "us-east-2")
ALLOWED_HOST_SUFFIX = "execute-api.us-east-2.amazonaws.com"

IDENTITY_STACK = "Galaxy-dev-Identity"
IDENTITY_ACCESS_STACK = "Galaxy-dev-IdentityAccess"
PROJECT_MANAGEMENT_STACK = "Galaxy-dev-ProjectManagement"
WEB_HOSTING_STACK = "Galaxy-dev-WebHosting"

IDENTITY_ACCESS_BASE_PATH = "/tmf-api/identityAccessManagement/v1"
PM_BASE_PATH = "/tmf-api/projectManagement/v5"

API_IDENTITY = "identityAccess"
API_PM = "projectManagement"

TEMP_GROUP_NAME = "Smoke assign through groups PMs"
TEMP_PROJECT_NAME = "Smoke assign-through-groups project"
PROJECT_CUSTOMER = "customer-a"
GROUP_COVERED_CUSTOMER = "customer-b"
DEMO_CUSTOMERS = (PROJECT_CUSTOMER, GROUP_COVERED_CUSTOMER)

ADMIN_SECRET = "galaxy/dev/identity/admin-user-password"
FIXTURE_SECRET = "galaxy/dev/identity/fixture-{username}-password"

#: The seeded demo users the live smoke signs in as (programmatic
#: USER_PASSWORD_AUTH; passwords read from Secrets Manager at run time).
LIVE_USERS: dict[str, tuple[str, str]] = {
    "admin": ("galaxy-admin", ADMIN_SECRET),
    "pm1": ("pm-1", FIXTURE_SECRET.format(username="pm-1")),
    "pm2": ("pm-2", FIXTURE_SECRET.format(username="pm-2")),
    "pm_noemail": ("pm-noemail", FIXTURE_SECRET.format(username="pm-noemail")),
    "pm3": ("pm-3", FIXTURE_SECRET.format(username="pm-3")),
    "ops": ("ops-1", FIXTURE_SECRET.format(username="ops-1")),
}

TOKEN_KEYS: tuple[str, ...] = (
    "admin",
    "pm1",
    "pm2",
    "pm_noemail",
    "pm3",
    "ops",
)

TMF_ERROR_KEYS = frozenset(
    {"code", "reason", "message", "status", "referenceError", "@type"}
)
GROUP_QUEUE_ENTRY_KEYS = frozenset(
    {
        "id",
        "href",
        "@type",
        "name",
        "description",
        "customerExternalId",
        "state",
        "executionReadiness",
        "ownerGroupId",
        "ownerGroupName",
        "ownerDisplayName",
        "createdDate",
        "lastUpdated",
    }
)
UNASSIGNED_QUEUE_ENTRY_KEYS = frozenset(
    {
        "id",
        "href",
        "@type",
        "name",
        "description",
        "customerExternalId",
        "state",
        "executionReadiness",
        "createdDate",
        "lastUpdated",
    }
)
ASSIGNMENT_TARGET_KEYS = frozenset({"id", "kind", "displayName", "userGroups"})

LIVE_CHANNEL_RE = re.compile(r"^wss://[^/]+/event/realtime$")
SECRET_CONFIG_RE = re.compile(r"secret|password|api[_-]?key|token", re.IGNORECASE)
GENERIC_DENIAL = "Access denied by policy"
NOT_CONFIGURED_BANNER = "Live updates are not configured"

DEV_RULES: tuple[str, ...] = (
    (
        "dev rules: Lambda concurrency in dev is limited to 10 — run live smoke "
        "one leg at a time and never during a release."
    ),
    (
        "dev rules: never run tests/integration/test_project_management_dev.py "
        "against dev."
    ),
    (
        "dev rules: live smoke and cloud-marked suites run one at a time; dev "
        "teardown is human-only."
    ),
    "dev rules: this script never deploys or destroys anything.",
)
CPQ_RESTORE_RULE = (
    "CPQ restore rule: this script submits no order and never touches the CPQ "
    "simulator; if an order-submitting leg is ever added it must point the CPQ "
    "simulator targetUrl at product ordering and restore the prior targetUrl "
    "afterwards."
)

#: Static self-check: the script must never execute a deploy/destroy or shell
#: command, must run one request at a time, never submit an order, and its
#: docstring must record the live flags, the dev rules and the CPQ restore
#: rule.
REQUIRED_DOC_PHRASES = (
    "--self-check",
    "--api-url",
    "--project-management-url",
    "--portal-url",
    "--admin-token",
    "--pm1-token",
    "--pm2-token",
    "--pm-noemail-token",
    "--pm3-token",
    "--ops-token",
    "--allow-url",
    "no order submission",
    "cpq simulator",
    "targeturl",
    "restore",
    "lambda concurrency in dev is limited to 10",
    "one leg at a time",
    "never during a release",
    "tests/integration/test_project_management_dev.py",
    "secrets manager",
    "programmatic sign-in",
    "idempotency-key",
    "temporary group",
    "never deploys or destroys",
    "x-correlation-id",
    "no network",
    "negative controls",
    "group queue",
    "owner group",
    "deletion guard",
    "live updates are not configured",
    "wss://<host>/event/realtime",
)
EXPECTED_CLI_FLAGS = frozenset(
    {
        "--self-check",
        "--api-url",
        "--project-management-url",
        "--portal-url",
        "--admin-token",
        "--pm1-token",
        "--pm2-token",
        "--pm-noemail-token",
        "--pm3-token",
        "--ops-token",
        "--allow-url",
    }
)
ORDER_SUBMISSION_CALLS = frozenset(
    {
        "accept_order",
        "begin_order_intake",
        "restore_order_intake",
        "submit_order",
        "submit_cpq_order",
    }
)
ORDER_PATH_NEEDLES = ("/_sim/", "/submissions")
FORBIDDEN_CONCURRENCY_MODULES = frozenset(
    {"concurrent", "threading", "asyncio", "multiprocessing", "_thread"}
)

#: The legs the self-check must see pass (proves no leg was skipped).
LEG_PHRASES = (
    "admin group assignment",
    "leaves the shared unassigned queue",
    "group queue",
    "non-member claim",
    "does not cover the customer",
    "group admin naming a non-member",
    "non-admin naming a group target",
    "search escapes",
    "admin-only",
    "deletion guard",
    "after reassignment",
    "hosted portal live channel",
)

FAKE_TOKENS: dict[str, str] = {
    "admin": "tok-admin",
    "pm1": "tok-pm1",
    "pm2": "tok-pm2",
    "pm_noemail": "tok-pm-noemail",
    "pm3": "tok-pm3",
    "ops": "tok-ops",
}

FAKE_LIVE_CHANNEL_URL = (
    "wss://fakeevents.appsync-realtime-api.us-east-2.amazonaws.com/event/realtime"
)


class SmokeError(Exception):
    """A smoke leg failed or a precondition is missing."""


class _StopRun(Exception):
    """Internal: setup failed; stop the legs, the finally still cleans up."""


class ConfigError(Exception):
    """Usage/configuration error (exit 2)."""


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: Any
    headers: dict[str, str]


def _new_idem(prefix: str) -> str:
    return f"smoke-{prefix}-{uuid.uuid4()}"


def _new_correlation() -> str:
    return f"smoke-corr-{uuid.uuid4()}"


def _iso_now() -> str:
    return datetime.now(UTC).isoformat()


def _resource_id(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    value = body.get("id")
    return value if isinstance(value, str) and value else None


def _ref_ids(raw: Any) -> list[str] | None:
    """Collapse a TMF reference array to ids, preserving order; None if invalid."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        return None
    ids: list[str] = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        value = item.get("id")
        if not isinstance(value, str) or not value:
            return None
        ids.append(value)
    return list(dict.fromkeys(ids))


# ---------------------------------------------------------------------------
# Verdict helpers (shared by live legs, the fake run and the controls)
# ---------------------------------------------------------------------------


def _correlation_problems(response: HttpResponse, expected: str) -> list[str]:
    header = response.headers.get("x-correlation-id", "")
    if not header:
        return ["x-correlation-id header missing"]
    if header != expected:
        return [f"x-correlation-id={header!r} expected={expected!r}"]
    return []


def tmf_error_problems(
    response: HttpResponse,
    *,
    expected_status: int,
    expected_reason: str,
    expected_correlation: str | None = None,
    expected_message: str | None = None,
    message_contains: Iterable[str] = (),
    message_excludes: Iterable[str] = (),
    message_prefix: str | None = None,
    require_message: bool = True,
) -> list[str]:
    """Every problem with a TMF ``Error`` refusal: status, keys, reason,
    message condition, correlation echo, no count headers."""
    problems: list[str] = []
    if response.status != expected_status:
        problems.append(f"status={response.status} expected={expected_status}")
    body = response.body
    message: Any = None
    if not isinstance(body, dict):
        problems.append(f"body is not a TMF Error object (type={type(body).__name__})")
    else:
        extra_keys = sorted(set(body) - TMF_ERROR_KEYS)
        if extra_keys:
            problems.append(f"non-TMF Error keys present: {extra_keys}")
        if str(body.get("code", "")) != str(expected_status):
            problems.append(f"code={body.get('code')!r} expected={expected_status!r}")
        reason = body.get("reason")
        if not isinstance(reason, str) or not reason:
            problems.append("reason missing")
        elif reason != expected_reason:
            problems.append(f"reason={reason!r} expected={expected_reason!r}")
        status_field = body.get("status")
        if status_field is not None and str(status_field) != str(expected_status):
            problems.append(
                f"status field={status_field!r} expected={expected_status!r}"
            )
        message = body.get("message")
        if require_message and (not isinstance(message, str) or not message.strip()):
            problems.append("message missing")
        elif expected_message is not None and message != expected_message:
            problems.append(f"message={message!r} expected={expected_message!r}")
        if isinstance(message, str):
            if message_prefix is not None and not message.startswith(message_prefix):
                problems.append(f"message does not start with {message_prefix!r}")
            for needle in message_contains:
                if isinstance(needle, str) and needle and needle not in message:
                    problems.append("message missing required text")
            for needle in message_excludes:
                if isinstance(needle, str) and needle and needle in message:
                    problems.append("message contains forbidden text")
    for header in ("x-total-count", "x-result-count"):
        if header in response.headers:
            problems.append(f"count header present: {header}")
    if expected_correlation is not None:
        problems.extend(_correlation_problems(response, expected_correlation))
    else:
        if not response.headers.get("x-correlation-id", ""):
            problems.append("x-correlation-id header missing")
    return problems


def _collection_problems(
    response: HttpResponse,
    *,
    allowed_keys: frozenset[str] | None = None,
    expected_type: str | None = None,
) -> tuple[list[str], list[Any]]:
    problems: list[str] = []
    items = response.body
    if not isinstance(items, list):
        problems.append(f"body is not a list (type={type(items).__name__})")
        return problems, []
    result_count = response.headers.get("x-result-count")
    if result_count is None:
        problems.append("x-result-count header missing")
    elif result_count != str(len(items)):
        problems.append(f"X-Result-Count={result_count!r} len={len(items)}")
    total = response.headers.get("x-total-count")
    if total is None:
        problems.append("x-total-count header missing")
    else:
        try:
            if int(total) < len(items):
                problems.append(f"X-Total-Count={total} < len={len(items)}")
        except ValueError:
            problems.append(f"X-Total-Count is not an integer: {total!r}")
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            problems.append(f"item {index} is not an object")
            continue
        if expected_type is not None and item.get("@type") != expected_type:
            problems.append(
                f"item {index} @type={item.get('@type')!r} expected={expected_type!r}"
            )
        if allowed_keys is not None:
            extra = sorted(set(item) - allowed_keys)
            if extra:
                problems.append(f"item {index} has unexpected keys: {extra}")
    return problems, items


def _item_ids(items: Iterable[Any]) -> list[str]:
    ids: list[str] = []
    for item in items:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            ids.append(item["id"])
    return ids


def queue_problems(
    response: HttpResponse,
    *,
    expected_correlation: str,
    expected_type: str,
    allowed_keys: frozenset[str],
    required_keys: Iterable[str],
    project_id: str,
    expect_present: bool | None = None,
    expected_group_id: str | None = None,
    expected_group_name: str | None = None,
    expected_customer: str | None = None,
) -> list[str]:
    """A summary queue read: 200 collection, headers, the entry shape and the
    project's presence."""
    problems: list[str] = []
    if response.status != 200:
        problems.append(f"status={response.status} expected=200")
    collection, items = _collection_problems(
        response, allowed_keys=allowed_keys, expected_type=expected_type
    )
    problems.extend(collection)
    ids = _item_ids(items)
    if expect_present is not None:
        present = project_id in ids
        if expect_present and not present:
            problems.append("expected project missing from the collection")
        if not expect_present and present:
            problems.append("project still present in the collection")
    for item in items:
        if not isinstance(item, dict) or item.get("id") != project_id:
            continue
        for key in required_keys:
            if key not in item:
                problems.append(f"entry missing {key}")
        href = item.get("href")
        if isinstance(href, str) and not href.endswith(
            f"/customerProject/{project_id}"
        ):
            problems.append("entry href does not address the project")
        if expected_group_id is not None and (
            item.get("ownerGroupId") != expected_group_id
        ):
            problems.append("entry ownerGroupId mismatch")
        if expected_group_name is not None:
            if item.get("ownerGroupName") != expected_group_name:
                problems.append("entry ownerGroupName mismatch")
            if item.get("ownerDisplayName") != expected_group_name:
                problems.append("entry ownerDisplayName mismatch")
        if expected_customer is not None and (
            item.get("customerExternalId") != expected_customer
        ):
            problems.append("entry customer mismatch")
    problems.extend(_correlation_problems(response, expected_correlation))
    return problems


def unassigned_queue_problems(
    response: HttpResponse,
    *,
    expected_correlation: str,
    project_id: str,
    expect_present: bool,
) -> list[str]:
    return queue_problems(
        response,
        expected_correlation=expected_correlation,
        expected_type="UnassignedQueueEntry",
        allowed_keys=UNASSIGNED_QUEUE_ENTRY_KEYS,
        required_keys=(
            "id",
            "href",
            "@type",
            "name",
            "customerExternalId",
            "state",
            "createdDate",
        ),
        project_id=project_id,
        expect_present=expect_present,
    )


def group_queue_problems(
    response: HttpResponse,
    *,
    expected_correlation: str,
    project_id: str,
    expect_present: bool,
    expected_group_id: str | None = None,
    expected_group_name: str | None = None,
    expected_customer: str | None = None,
) -> list[str]:
    return queue_problems(
        response,
        expected_correlation=expected_correlation,
        expected_type="GroupQueueEntry",
        allowed_keys=GROUP_QUEUE_ENTRY_KEYS,
        required_keys=(
            "id",
            "href",
            "@type",
            "name",
            "customerExternalId",
            "state",
            "ownerGroupId",
            "ownerGroupName",
            "createdDate",
        ),
        project_id=project_id,
        expect_present=expect_present,
        expected_group_id=expected_group_id,
        expected_group_name=expected_group_name,
        expected_customer=expected_customer,
    )


def _no_count_headers_problems(response: HttpResponse) -> list[str]:
    return [
        f"count header present: {header}"
        for header in ("x-total-count", "x-result-count")
        if header in response.headers
    ]


def created_group_problems(
    response: HttpResponse,
    *,
    expected_correlation: str,
    group_name: str,
    admin_sub: str,
    member_subs: Iterable[str],
    customer_keys: Iterable[str],
) -> list[str]:
    """The admin create leg: 201 + ``Location`` and the created group body."""
    problems: list[str] = []
    if response.status != 201:
        problems.append(f"status={response.status} expected=201")
    location = response.headers.get("location", "")
    expected_members = sorted(member_subs)
    expected_customers = list(customer_keys)
    body = response.body
    group_id: str | None = None
    if not isinstance(body, dict):
        problems.append("body is not a UserGroup object")
    else:
        group_id = _resource_id(body)
        if group_id is None:
            problems.append("body id missing")
        else:
            href = body.get("href")
            if not isinstance(href, str) or not href.endswith(f"/userGroup/{group_id}"):
                problems.append(f"href={href!r}")
        if body.get("@type") != "UserGroup":
            problems.append(f"@type={body.get('@type')!r}")
        if body.get("name") != group_name:
            problems.append(f"name={body.get('name')!r} expected={group_name!r}")
        admins = body.get("administrators")
        admin_ids = (
            [ref.get("id") for ref in admins if isinstance(ref, dict)]
            if isinstance(admins, list)
            else []
        )
        if admin_ids != [admin_sub]:
            problems.append("administrators do not match the requested admin")
        members = body.get("members")
        member_ids: list[Any] = []
        if isinstance(members, list):
            for member in members:
                user = member.get("user") if isinstance(member, dict) else None
                if isinstance(user, dict):
                    member_ids.append(user.get("id"))
        if sorted(str(value) for value in member_ids) != expected_members:
            problems.append("members do not match the requested members")
        customers = body.get("coveredCustomers")
        customer_ids = (
            [ref.get("id") for ref in customers if isinstance(ref, dict)]
            if isinstance(customers, list)
            else []
        )
        if customer_ids != expected_customers:
            problems.append("coveredCustomers do not match the request")
    if not location:
        problems.append("Location header missing")
    elif group_id is not None and not location.endswith(f"/userGroup/{group_id}"):
        problems.append(f"Location={location!r}")
    problems.extend(_correlation_problems(response, expected_correlation))
    problems.extend(_no_count_headers_problems(response))
    return problems


def created_project_problems(
    response: HttpResponse,
    *,
    expected_correlation: str,
    project_name: str,
    customer: str,
) -> list[str]:
    problems: list[str] = []
    if response.status != 201:
        problems.append(f"status={response.status} expected=201")
    location = response.headers.get("location", "")
    body = response.body
    project_id: str | None = None
    if not isinstance(body, dict):
        problems.append("body is not a CustomerProject object")
    else:
        project_id = _resource_id(body)
        if project_id is None:
            problems.append("body id missing")
        else:
            href = body.get("href")
            if not isinstance(href, str) or not href.endswith(
                f"/customerProject/{project_id}"
            ):
                problems.append(f"href={href!r}")
        if body.get("@type") != "CustomerProject":
            problems.append(f"@type={body.get('@type')!r}")
        if body.get("name") != project_name:
            problems.append(f"name={body.get('name')!r} expected={project_name!r}")
        if body.get("customerExternalId") != customer:
            problems.append("customerExternalId mismatch")
        if body.get("ownerUserId") is not None:
            problems.append("created project must be unassigned (ownerUserId)")
        if body.get("ownerGroupId") is not None:
            problems.append("created project must be unassigned (ownerGroupId)")
    if not location:
        problems.append("Location header missing")
    elif project_id is not None and not location.endswith(
        f"/customerProject/{project_id}"
    ):
        problems.append(f"Location={location!r}")
    problems.extend(_correlation_problems(response, expected_correlation))
    problems.extend(_no_count_headers_problems(response))
    return problems


def group_resource_problems(
    response: HttpResponse,
    *,
    expected_correlation: str,
    group_id: str,
    group_name: str,
) -> list[str]:
    problems: list[str] = []
    if response.status != 200:
        problems.append(f"status={response.status} expected=200")
    body = response.body
    if not isinstance(body, dict):
        problems.append("body is not a UserGroup object")
    else:
        if body.get("id") != group_id:
            problems.append(f"id={body.get('id')!r} expected={group_id!r}")
        if body.get("name") != group_name:
            problems.append(f"name={body.get('name')!r} expected={group_name!r}")
    problems.extend(_correlation_problems(response, expected_correlation))
    return problems


def assigned_to_group_problems(
    response: HttpResponse,
    *,
    expected_correlation: str,
    project_id: str,
    group_id: str,
    group_name: str,
) -> list[str]:
    problems: list[str] = []
    if response.status != 200:
        problems.append(f"status={response.status} expected=200")
    body = response.body
    if not isinstance(body, dict):
        problems.append("body is not a CustomerProject object")
    else:
        if body.get("id") != project_id:
            problems.append(f"id={body.get('id')!r} expected={project_id!r}")
        if body.get("@type") != "CustomerProject":
            problems.append(f"@type={body.get('@type')!r}")
        if body.get("ownerGroupId") != group_id:
            problems.append("ownerGroupId mismatch")
        if body.get("ownerGroupName") != group_name:
            problems.append("ownerGroupName mismatch")
        if body.get("ownerDisplayName") != group_name:
            problems.append("ownerDisplayName mismatch")
        if body.get("ownerUserId") is not None:
            problems.append("group-owned project must have no ownerUserId")
    problems.extend(_correlation_problems(response, expected_correlation))
    problems.extend(_no_count_headers_problems(response))
    return problems


def assigned_to_person_problems(
    response: HttpResponse,
    *,
    expected_correlation: str,
    project_id: str,
    owner_sub: str,
) -> list[str]:
    problems: list[str] = []
    if response.status != 200:
        problems.append(f"status={response.status} expected=200")
    body = response.body
    if not isinstance(body, dict):
        problems.append("body is not a CustomerProject object")
    else:
        if body.get("id") != project_id:
            problems.append(f"id={body.get('id')!r} expected={project_id!r}")
        if body.get("@type") != "CustomerProject":
            problems.append(f"@type={body.get('@type')!r}")
        if body.get("ownerUserId") != owner_sub:
            problems.append("ownerUserId mismatch")
        if body.get("ownerGroupId") is not None:
            problems.append("person-owned project must have no ownerGroupId")
        if body.get("ownerGroupName") is not None:
            problems.append("person-owned project must have no ownerGroupName")
        label = body.get("ownerDisplayName")
        if not isinstance(label, str) or not label.strip():
            problems.append("ownerDisplayName missing")
    problems.extend(_correlation_problems(response, expected_correlation))
    problems.extend(_no_count_headers_problems(response))
    return problems


def project_owner_problems(
    response: HttpResponse,
    *,
    expected_correlation: str,
    project_id: str,
    owner_group_id: str | None,
    owner_user_id: str | None,
) -> list[str]:
    problems: list[str] = []
    if response.status != 200:
        problems.append(f"status={response.status} expected=200")
    body = response.body
    if not isinstance(body, dict):
        problems.append("body is not a CustomerProject object")
    else:
        if body.get("id") != project_id:
            problems.append(f"id={body.get('id')!r} expected={project_id!r}")
        if body.get("ownerGroupId") != owner_group_id:
            problems.append("ownerGroupId mismatch")
        if body.get("ownerUserId") != owner_user_id:
            problems.append("ownerUserId mismatch")
    problems.extend(_correlation_problems(response, expected_correlation))
    problems.extend(_no_count_headers_problems(response))
    return problems


def delete_no_content_problems(
    response: HttpResponse, *, expected_correlation: str
) -> list[str]:
    problems: list[str] = []
    if response.status != 204:
        problems.append(f"status={response.status} expected=204")
    if response.body not in (None, ""):
        problems.append(f"body present on 204: {type(response.body).__name__}")
    problems.extend(_correlation_problems(response, expected_correlation))
    return problems


def my_follow_ups_problems(
    response: HttpResponse,
    *,
    expected_correlation: str,
    project_id: str,
    expect_present: bool,
) -> list[str]:
    problems: list[str] = []
    if response.status != 200:
        problems.append(f"status={response.status} expected=200")
    body = response.body
    if not isinstance(body, dict):
        problems.append("body is not a MyFollowUps object")
    else:
        projects = body.get("projects")
        if not isinstance(projects, list):
            problems.append("projects is not a list")
            projects = []
        ids = _item_ids(projects)
        if expect_present and project_id not in ids:
            problems.append("project missing from myFollowUps")
        if not expect_present and project_id in ids:
            problems.append("project present in myFollowUps")
        if not isinstance(body.get("tasks"), list):
            problems.append("tasks is not a list")
    problems.extend(_correlation_problems(response, expected_correlation))
    return problems


def eligible_targets_problems(
    response: HttpResponse,
    *,
    expected_correlation: str,
    expected_kind: str,
    required_ids: Iterable[str] = (),
    forbidden_ids: Iterable[str] = (),
    require_user_group: tuple[str, str, str] | None = None,
    expected_group_entry: tuple[str, str] | None = None,
    expected_total: int | None = None,
) -> list[str]:
    """An eligible-target page: 200, headers, entry shape, eligibility, and
    (for a person) the group names. Never reports a display name value."""
    problems: list[str] = []
    if response.status != 200:
        problems.append(f"status={response.status} expected=200")
    collection, items = _collection_problems(
        response, allowed_keys=ASSIGNMENT_TARGET_KEYS
    )
    problems.extend(collection)
    if expected_total is not None and (
        response.headers.get("x-total-count") != str(expected_total)
    ):
        problems.append(
            f"X-Total-Count={response.headers.get('x-total-count', '')!r} "
            f"expected={expected_total!r}"
        )
    ids: list[str] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        if item.get("kind") != expected_kind:
            problems.append(
                f"item {index} kind={item.get('kind')!r} expected={expected_kind!r}"
            )
        ident = item.get("id")
        if not isinstance(ident, str) or not ident:
            problems.append(f"item {index} id missing")
            continue
        ids.append(ident)
        label = item.get("displayName")
        if not isinstance(label, str) or not label.strip():
            problems.append(f"item {index} displayName missing")
        groups = item.get("userGroups")
        if groups is not None:
            if not isinstance(groups, list):
                problems.append(f"item {index} userGroups is not a list")
            else:
                for group in groups:
                    if (
                        not isinstance(group, dict)
                        or not isinstance(group.get("id"), str)
                        or not group.get("id")
                        or not isinstance(group.get("name"), str)
                        or not group.get("name")
                    ):
                        problems.append(f"item {index} userGroups entry malformed")
                        break
    for required in required_ids:
        if required not in ids:
            problems.append("required eligible target missing from the list")
    for forbidden in forbidden_ids:
        if forbidden in ids:
            problems.append("ineligible target present in the list")
    if require_user_group is not None:
        target_id, group_id, group_name = require_user_group
        matched = next(
            (
                item
                for item in items
                if isinstance(item, dict) and item.get("id") == target_id
            ),
            None,
        )
        groups = matched.get("userGroups") if isinstance(matched, dict) else None
        pairs = [
            (group.get("id"), group.get("name"))
            for group in groups or []
            if isinstance(group, dict)
        ]
        if (group_id, group_name) not in pairs:
            problems.append("target entry does not carry the expected user group")
    if expected_group_entry is not None:
        group_id, group_name = expected_group_entry
        matched = next(
            (
                item
                for item in items
                if isinstance(item, dict) and item.get("id") == group_id
            ),
            None,
        )
        if not isinstance(matched, dict):
            problems.append("expected group entry missing from the list")
        elif matched.get("displayName") != group_name:
            problems.append("group entry displayName mismatch")
    problems.extend(_correlation_problems(response, expected_correlation))
    return problems


def zero_targets_problems(
    response: HttpResponse, *, expected_correlation: str
) -> list[str]:
    problems: list[str] = []
    if response.status != 200:
        problems.append(f"status={response.status} expected=200")
    body = response.body
    if body != []:
        count = len(body) if isinstance(body, list) else "non-list"
        problems.append(f"items={count} expected=0")
    for header, expected in (
        ("x-total-count", "0"),
        ("x-result-count", "0"),
    ):
        if response.headers.get(header) != expected:
            problems.append(
                f"{header}={response.headers.get(header, '')!r} expected={expected!r}"
            )
    problems.extend(_correlation_problems(response, expected_correlation))
    return problems


def portal_live_problems(
    config_response: HttpResponse, page_response: HttpResponse
) -> list[str]:
    """The hosted Portal's runtime config carries the live channel address
    (the "Live updates are not configured" banner branch is not taken) and no
    publishing key, and the page loads the config script."""
    problems: list[str] = []
    if config_response.status != 200:
        problems.append(
            f"runtime-config.js status={config_response.status} expected=200"
        )
    text = config_response.body if isinstance(config_response.body, str) else ""
    match = re.match(
        r"^\s*window\.__GALAXY_CONFIG__\s*=\s*(\{.*\})\s*;\s*$",
        text,
        re.DOTALL,
    )
    if not match:
        problems.append("runtime-config.js is not window.__GALAXY_CONFIG__ = {...};")
    else:
        try:
            config = json.loads(match.group(1))
        except json.JSONDecodeError:
            config = None
            problems.append("runtime-config.js config is not valid JSON")
        if not isinstance(config, dict):
            problems.append("runtime-config.js config is not an object")
            config = {}
        url = config.get("VITE_APPSYNC_EVENTS_URL")
        if not isinstance(url, str) or not url:
            problems.append(
                "VITE_APPSYNC_EVENTS_URL missing — the not-configured "
                f"banner ({NOT_CONFIGURED_BANNER!r}) branch would be taken"
            )
        elif not LIVE_CHANNEL_RE.match(url):
            problems.append(
                "VITE_APPSYNC_EVENTS_URL is not wss://<host>/event/realtime"
            )
        if SECRET_CONFIG_RE.search(json.dumps(config)):
            problems.append("runtime config carries a secret-like key or value")
    if page_response.status != 200:
        problems.append(f"Portal page status={page_response.status} expected=200")
    page_text = page_response.body if isinstance(page_response.body, str) else ""
    if 'src="/runtime-config.js"' not in page_text:
        problems.append("Portal page does not load /runtime-config.js")
    return problems


# ---------------------------------------------------------------------------
# Static source checks (never execute a deploy/destroy, shell or order call)
# ---------------------------------------------------------------------------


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


def _concurrency_problems(source: str) -> list[str]:
    """AST scan: the smoke runs one request at a time (no concurrent client)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return ["source is not valid Python"]
    problems: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in FORBIDDEN_CONCURRENCY_MODULES:
                    problems.append(f"concurrency import: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            module = (node.module or "").split(".")[0]
            if module in FORBIDDEN_CONCURRENCY_MODULES:
                problems.append(f"concurrency import: {module}")
        elif isinstance(node, ast.Call):
            name = _call_name(node.func).lower()
            last_segment = name.rsplit(".", 1)[-1]
            if (
                last_segment
                in {
                    "threadpoolexecutor",
                    "processpoolexecutor",
                    "thread",
                    "timer",
                    "event",
                    "lock",
                }
                or "threading." in name
                or "concurrent." in name
            ):
                problems.append(f"concurrency call: {name}")
    return sorted(set(problems))


def _order_submission_problems(source: str) -> list[str]:
    """AST scan: the smoke never submits an order or calls the CPQ simulator."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return ["source is not valid Python"]
    problems: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _call_name(node.func)
            last_segment = name.lower().rsplit(".", 1)[-1]
            if last_segment in ORDER_SUBMISSION_CALLS or "submit" in last_segment:
                problems.append(f"order submission call: {name}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            value = node.value
            if value in ORDER_PATH_NEEDLES:
                continue
            if any(needle in value for needle in ORDER_PATH_NEEDLES):
                problems.append(f"CPQ simulator path constant: {value[:40]!r}")
    return sorted(set(problems))


def static_source_checks() -> list[tuple[str, bool, str]]:
    source = Path(__file__).resolve().read_text(encoding="utf-8")
    doc_normalized = " ".join((__doc__ or "").lower().split())
    command_problems = _command_call_problems(source)
    concurrency_problems = _concurrency_problems(source)
    order_problems = _order_submission_problems(source)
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
                "static: script runs one request at a time (no concurrent or "
                "threaded import)"
            ),
            not concurrency_problems,
            (
                f"problems: {concurrency_problems}"
                if concurrency_problems
                else "no concurrency import"
            ),
        ),
        (
            (
                "static: script submits no order (no CPQ simulator call, no "
                "order submission)"
            ),
            not order_problems,
            (
                f"problems: {order_problems}"
                if order_problems
                else "no order submission call or CPQ simulator path"
            ),
        ),
        (
            (
                "static: docstring records the dev rules, the CPQ restore rule "
                "and the live flags"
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
        body: Any = None,
        idempotency_key: str | None = None,
        params: dict[str, Any] | None = None,
        correlation_id: str | None = None,
    ) -> HttpResponse: ...

    def actor_sub(self, token: str) -> str: ...

    def portal_runtime_config(self) -> HttpResponse: ...

    def portal_page(self) -> HttpResponse: ...


# ---------------------------------------------------------------------------
# Fake API (self-check) — in-process, no network, no AWS
# ---------------------------------------------------------------------------


class FakeSmokeApi:
    """In-process fake of the identity-access user groups (create/read/delete
    with the deletion guard), the project-management ownership commands and
    reads (customerProject create/read, unassignedQueue, groupQueue,
    assignmentTarget, myFollowUps), and the hosted Portal files.

    It enforces the spec semantics: row-derived claim decision (a group-owned
    project is claimed only by a member of the owning group); group-admin
    assignment only to a member of the owning group; group targets admin-only;
    eligible-target SQL predicates with escaped search (``%``/``_`` literal,
    never the identifier of a labeled user); the deletion guard 409 naming the
    owned projects; every response echoes the request's correlation id. Toggle
    flags turn single behaviours wrong for the negative controls."""

    is_live = False

    # negative-control toggles (default healthy)
    no_correlation_header = False
    non_tmf_error_body = False
    group_name_in_claim_refusal = False
    queue_read_grants_project_access = False
    unescaped_search = False
    ineligible_targets_listed = False
    group_list_for_group_admin = False
    delete_guard_allows_owned = False
    delete_after_reassignment_fails = False
    portal_channel_missing = False
    portal_page_skips_config = False
    portal_config_has_key = False
    coverage_message_without_customer = False
    assignment_target_unavailable = False
    member_assignment_unavailable = False

    def __init__(self) -> None:
        self.tokens: dict[str, str] = {
            token: sub
            for token, sub in (
                ("tok-admin", "sub-admin"),
                ("tok-pm1", "sub-pm-1"),
                ("tok-pm2", "sub-pm-2"),
                ("tok-pm-noemail", "sub-pm-noemail"),
                ("tok-pm3", "sub-pm-3"),
                ("tok-ops", "sub-ops-1"),
            )
        }
        self.users: dict[str, dict[str, Any]] = {
            "sub-admin": {
                "email": "admin@example.internal",
                "display_name": None,
                "status": "active",
                "roles": {"admin"},
            },
            "sub-pm-1": {
                "email": "pm-1@example.internal",
                "display_name": None,
                "status": "active",
                "roles": {"customerProjectManager"},
            },
            "sub-pm-2": {
                "email": "pm-2@example.internal",
                "display_name": None,
                "status": "active",
                "roles": {"customerProjectManager"},
            },
            "sub-pm-3": {
                "email": "pm-3@example.internal",
                "display_name": None,
                "status": "active",
                "roles": {"customerProjectManager"},
            },
            "sub-pm-noemail": {
                "email": None,
                "display_name": None,
                "status": "active",
                "roles": {"customerProjectManager"},
            },
            "sub-ops-1": {
                "email": "ops-1@example.internal",
                "display_name": None,
                "status": "active",
                "roles": {"orderOperations"},
            },
        }
        #: The dev-shape direct coverage (seed_pm_assignment_and_checklists):
        #: pm-1 covers customer-a, pm-2 covers customer-a and customer-b;
        #: pm-3 and pm-noemail hold none.
        self.direct_customers: dict[str, set[str]] = {
            "sub-pm-1": {PROJECT_CUSTOMER},
            "sub-pm-2": {PROJECT_CUSTOMER, GROUP_COVERED_CUSTOMER},
        }
        self.demo_customers: tuple[str, ...] = DEMO_CUSTOMERS
        self.groups: dict[str, dict[str, Any]] = {}
        self.projects: dict[str, dict[str, Any]] = {}
        self.idempotency: dict[
            tuple[str, str, str], tuple[int, Any, dict[str, str]]
        ] = {}
        self.events: list[tuple[str, str]] = []

    # -- helpers ---------------------------------------------------------

    def _roles(self, sub: str) -> set[str]:
        return set(self.users.get(sub, {}).get("roles", set()))

    def _member_groups(self, sub: str) -> list[str]:
        return [
            gid
            for gid, group in self.groups.items()
            if any(member["user"] == sub for member in group["members"])
        ]

    def _admin_groups(self, sub: str) -> list[str]:
        return [gid for gid, group in self.groups.items() if sub in group["admins"]]

    def _coverage(self, sub: str) -> set[str]:
        keys = set(self.direct_customers.get(sub, set()))
        for group in self.groups.values():
            if any(member["user"] == sub for member in group["members"]):
                keys |= set(group["customers"])
        return keys

    def _display_label(self, sub: str) -> str:
        user = self.users.get(sub) or {}
        name = (user.get("display_name") or "").strip()
        if name:
            return name
        email = (user.get("email") or "").strip()
        if email:
            return email
        return sub

    def _group_name(self, group_id: str | None) -> str | None:
        if group_id is None:
            return None
        group = self.groups.get(group_id)
        return str(group["name"]) if group else None

    def _response(
        self,
        status: int,
        body: Any,
        correlation: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> HttpResponse:
        headers: dict[str, str] = {}
        if body is not None:
            headers["content-type"] = "application/json"
        if not self.no_correlation_header:
            headers["x-correlation-id"] = correlation
        for key, value in (extra_headers or {}).items():
            headers[key.lower()] = str(value)
        return HttpResponse(status, body, headers)

    def _error(
        self,
        status: int,
        reason: str,
        correlation: str,
        message: str | None = None,
    ) -> HttpResponse:
        if self.non_tmf_error_body:
            return self._response(status, "forbidden", correlation)
        body: dict[str, Any] = {
            "code": str(status),
            "reason": reason,
            "status": str(status),
        }
        if message is not None:
            body["message"] = message
        return self._response(status, body, correlation)

    # -- resources -------------------------------------------------------

    def _group_resource(self, group: dict[str, Any]) -> dict[str, Any]:
        base = IDENTITY_ACCESS_BASE_PATH
        return {
            "id": group["id"],
            "href": f"{base}/userGroup/{group['id']}",
            "@type": "UserGroup",
            "name": group["name"],
            "administrators": [
                {"id": sub, "href": f"{base}/user/{sub}", "@type": "User"}
                for sub in group["admins"]
            ],
            "members": [
                {
                    "id": member["id"],
                    "href": f"{base}/userGroupMember/{member['id']}",
                    "@type": "UserGroupMember",
                    "user": {
                        "id": member["user"],
                        "href": f"{base}/user/{member['user']}",
                        "@type": "User",
                    },
                    "displayName": self._display_label(member["user"]),
                    "addedAt": member["added_at"],
                }
                for member in group["members"]
            ],
            "coveredCustomers": [
                {
                    "id": key,
                    "href": f"{base}/demoCustomer/{key}",
                    "@type": "DemoCustomer",
                }
                for key in group["customers"]
            ],
            "createdAt": group["created_at"],
            "updatedAt": group["updated_at"],
        }

    def _project_resource(self, project: dict[str, Any]) -> dict[str, Any]:
        resource: dict[str, Any] = {
            "id": project["id"],
            "href": f"{PM_BASE_PATH}/customerProject/{project['id']}",
            "@type": "CustomerProject",
            "name": project["name"],
            "customerExternalId": project["customerExternalId"],
            "state": project["state"],
            "source": project["source"],
            "executionReadiness": project["execution_readiness"],
            "createdDate": project["created_at"],
            "lastUpdated": project["updated_at"],
        }
        owner_group = project["owner_group_id"]
        owner_user = project["owner_user_id"]
        if owner_group is not None:
            group_name = self._group_name(owner_group) or owner_group
            resource["ownerUserId"] = None
            resource["ownerGroupId"] = owner_group
            resource["ownerGroupName"] = group_name
            resource["ownerDisplayName"] = group_name
        elif owner_user is not None:
            resource["ownerUserId"] = owner_user
            resource["ownerDisplayName"] = self._display_label(owner_user)
        else:
            resource["ownerUserId"] = None
        return resource

    def _group_queue_entry(self, project: dict[str, Any]) -> dict[str, Any]:
        group_id = project["owner_group_id"]
        group_name = self._group_name(group_id) or group_id
        return {
            "id": project["id"],
            "href": f"{PM_BASE_PATH}/customerProject/{project['id']}",
            "@type": "GroupQueueEntry",
            "name": project["name"],
            "customerExternalId": project["customerExternalId"],
            "state": project["state"],
            "executionReadiness": project["execution_readiness"],
            "ownerGroupId": group_id,
            "ownerGroupName": group_name,
            "ownerDisplayName": group_name,
            "createdDate": project["created_at"],
            "lastUpdated": project["updated_at"],
        }

    @staticmethod
    def _unassigned_entry(project: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": project["id"],
            "href": f"{PM_BASE_PATH}/customerProject/{project['id']}",
            "@type": "UnassignedQueueEntry",
            "name": project["name"],
            "customerExternalId": project["customerExternalId"],
            "state": project["state"],
            "executionReadiness": project["execution_readiness"],
            "createdDate": project["created_at"],
            "lastUpdated": project["updated_at"],
        }

    def _person_target_entry(self, user_id: str) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "id": user_id,
            "kind": "person",
            "displayName": self._display_label(user_id),
        }
        groups: list[dict[str, str]] = []
        for group_id in self._member_groups(user_id):
            group = self.groups.get(group_id)
            if group:
                groups.append({"id": group_id, "name": group["name"]})
        groups.sort(key=lambda item: (item["name"].lower(), item["id"]))
        if groups:
            entry["userGroups"] = groups
        return entry

    # -- search (the escaped ILIKE predicate) ---------------------------

    def _search_match_value(self, value: str, search: str) -> bool:
        if self.unescaped_search and ("%" in search or "_" in search):
            return True
        return search.lower() in value.lower()

    def _person_search_match(self, user_id: str, search: str) -> bool:
        if self.unescaped_search and ("%" in search or "_" in search):
            return True
        values = [self._display_label(user_id)]
        for group_id in self._member_groups(user_id):
            group = self.groups.get(group_id)
            if group:
                values.append(group["name"])
        return any(search.lower() in value.lower() for value in values)

    # -- transport -------------------------------------------------------

    def actor_sub(self, token: str) -> str:
        sub = self.tokens.get(token)
        if sub is None:
            raise SmokeError("unknown token")
        return sub

    def portal_runtime_config(self) -> HttpResponse:
        config: dict[str, str] = {
            "VITE_COGNITO_DOMAIN": ("https://fake.auth.us-east-2.amazoncognito.com"),
            "VITE_COGNITO_CLIENT_ID": "fake-client-id",
            "VITE_PRODUCT_ORDERING_API_BASE_URL": "/",
        }
        if not self.portal_channel_missing:
            config["VITE_APPSYNC_EVENTS_URL"] = FAKE_LIVE_CHANNEL_URL
        if self.portal_config_has_key:
            config["VITE_APPSYNC_API_KEY"] = "da2-fake-publishing-key"
        return HttpResponse(
            200,
            f"window.__GALAXY_CONFIG__ = {json.dumps(config)};\n",
            {"content-type": "application/javascript"},
        )

    def portal_page(self) -> HttpResponse:
        script = (
            ""
            if self.portal_page_skips_config
            else '<script src="/runtime-config.js"></script>'
        )
        html = (
            "<!doctype html><html><head><title>Galaxy Project Portal</title>"
            f'</head><body><div id="root"></div>{script}'
            '<script type="module" src="/assets/app.js"></script></body></html>'
        )
        return HttpResponse(200, html, {"content-type": "text/html"})

    def request(
        self,
        api: str,
        method: str,
        path: str,
        *,
        token: str | None = None,
        body: Any = None,
        idempotency_key: str | None = None,
        params: dict[str, Any] | None = None,
        correlation_id: str | None = None,
    ) -> HttpResponse:
        corr = correlation_id or _new_correlation()
        if not token:
            return self._error(
                401, "MissingToken", corr, "A valid access token is required"
            )
        sub = self.tokens.get(token)
        if sub is None:
            return self._error(
                401, "InvalidToken", corr, "A valid access token is required"
            )
        parts = urllib.parse.urlsplit(path)
        segments = [segment for segment in parts.path.split("/") if segment]
        query = {
            str(key): str(value)
            for key, value in (params or {}).items()
            if value is not None
        }
        if api == API_IDENTITY:
            return self._identity(
                sub, method, segments, query, body, idempotency_key, corr
            )
        if api == API_PM:
            return self._project_management(
                sub, method, segments, query, body, idempotency_key, corr
            )
        return self._error(404, "NotFound", corr)

    # -- identity-access ------------------------------------------------

    def _identity(
        self,
        sub: str,
        method: str,
        segments: list[str],
        query: dict[str, str],
        body: Any,
        idempotency_key: str | None,
        corr: str,
    ) -> HttpResponse:
        del query
        if segments == ["userGroup"] and method == "POST":
            return self._create_group(sub, body, idempotency_key, corr)
        if len(segments) == 2 and segments[0] == "userGroup":
            if method == "GET":
                return self._get_group(sub, segments[1], corr)
            if method == "DELETE":
                return self._delete_group(sub, segments[1], idempotency_key, corr)
        return self._error(404, "NotFound", corr)

    def _create_group(
        self,
        sub: str,
        body: Any,
        idempotency_key: str | None,
        corr: str,
    ) -> HttpResponse:
        if "admin" not in self._roles(sub):
            return self._error(403, "Forbidden", corr, GENERIC_DENIAL)
        if not idempotency_key:
            return self._error(
                400,
                "MissingIdempotencyKey",
                corr,
                "Idempotency-Key header is required for this command",
            )
        if not isinstance(body, dict):
            return self._error(400, "InvalidInput", corr, "body must be an object")
        name = body.get("name")
        if not isinstance(name, str) or not name.strip():
            return self._error(400, "InvalidInput", corr, "name is required")
        name = name.strip()
        if any(
            str(group["name"]).lower() == name.lower() for group in self.groups.values()
        ):
            return self._error(
                409, "Conflict", corr, "A user group with that name exists"
            )
        admins = _ref_ids(body.get("administrators"))
        if admins is None or not admins:
            return self._error(400, "InvalidInput", corr, "administrators is required")
        for admin_sub in admins:
            user = self.users.get(admin_sub)
            if user is None or user["status"] != "active":
                return self._error(
                    400,
                    "InvalidInput",
                    corr,
                    f"User '{admin_sub}' is not active",
                )
        members = _ref_ids(body.get("members"))
        if members is None:
            return self._error(400, "InvalidInput", corr, "members must be an array")
        for member_sub in members:
            user = self.users.get(member_sub)
            if user is None or user["status"] != "active":
                return self._error(
                    400,
                    "InvalidInput",
                    corr,
                    f"User '{member_sub}' is not active",
                )
        customers = _ref_ids(body.get("coveredCustomers"))
        if customers is None:
            return self._error(
                400, "InvalidInput", corr, "coveredCustomers must be an array"
            )
        for customer in customers:
            if customer not in self.demo_customers:
                return self._error(
                    400, "InvalidInput", corr, f"Customer '{customer}' unknown"
                )
        group_id = str(uuid.uuid4())
        now = _iso_now()
        group: dict[str, Any] = {
            "id": group_id,
            "name": name,
            "admins": admins,
            "members": [
                {
                    "id": str(uuid.uuid4()),
                    "user": member_sub,
                    "added_at": now,
                }
                for member_sub in members
            ],
            "customers": customers,
            "created_at": now,
            "updated_at": now,
        }
        self.groups[group_id] = group
        resource = self._group_resource(group)
        return self._response(
            201,
            resource,
            corr,
            extra_headers={"Location": resource["href"]},
        )

    def _get_group(self, sub: str, group_id: str, corr: str) -> HttpResponse:
        group = self.groups.get(group_id)
        if "admin" in self._roles(sub):
            if group is None:
                # The delivered identity-access 404 NotFound is a bare TMF Error
                # (message omitted): mirror the live shape here.
                return self._error(404, "NotFound", corr)
            return self._response(200, self._group_resource(group), corr)
        if group is not None and sub in group["admins"]:
            return self._response(200, self._group_resource(group), corr)
        return self._error(403, "Forbidden", corr, GENERIC_DENIAL)

    def _delete_group(
        self,
        sub: str,
        group_id: str,
        idempotency_key: str | None,
        corr: str,
    ) -> HttpResponse:
        if "admin" not in self._roles(sub):
            return self._error(403, "Forbidden", corr, GENERIC_DENIAL)
        if not idempotency_key:
            return self._error(
                400,
                "MissingIdempotencyKey",
                corr,
                "Idempotency-Key header is required for this command",
            )
        group = self.groups.get(group_id)
        if group is None:
            # The delivered identity-access 404 NotFound is a bare TMF Error
            # (message omitted): mirror the live shape here.
            return self._error(404, "NotFound", corr)
        owned = sorted(
            (
                project
                for project in self.projects.values()
                if project["owner_group_id"] == group_id
            ),
            key=lambda project: (project["created_at"], project["id"]),
        )
        if owned and not self.delete_guard_allows_owned:
            return self._error(
                409,
                "GroupOwnsProjects",
                corr,
                self._group_owns_projects_message(group, owned),
            )
        if not owned and self.delete_after_reassignment_fails:
            return self._error(
                409,
                "GroupOwnsProjects",
                corr,
                f"User group '{group['name']}' owns projects: none",
            )
        del self.groups[group_id]
        return self._response(204, None, corr)

    @staticmethod
    def _group_owns_projects_message(
        group: dict[str, Any], owned: list[dict[str, Any]]
    ) -> str:
        listed = owned[:10]
        parts = [
            f"{project['id']} ({(project.get('name') or '')[:120]})"
            for project in listed
        ]
        message = f"User group '{group['name']}' owns projects: " + ", ".join(parts)
        remaining = len(owned) - len(listed)
        if remaining > 0:
            message += f", and {remaining} more"
        return message

    # -- project-management ---------------------------------------------

    def _project_management(
        self,
        sub: str,
        method: str,
        segments: list[str],
        query: dict[str, str],
        body: Any,
        idempotency_key: str | None,
        corr: str,
    ) -> HttpResponse:
        if segments == ["customerProject"] and method == "POST":
            return self._create_project(sub, body, idempotency_key, corr)
        if len(segments) == 2 and segments[0] == "customerProject" and method == "GET":
            return self._get_project(sub, segments[1], corr)
        if len(segments) == 3 and segments[0] == "customerProject":
            if segments[2] == "assign" and method == "POST":
                return self._assign_project(
                    sub, segments[1], body, idempotency_key, corr
                )
            if segments[2] == "claim" and method == "POST":
                return self._claim_project(sub, segments[1], idempotency_key, corr)
        if segments == ["unassignedQueue"] and method == "GET":
            return self._unassigned_queue(sub, query, corr)
        if segments == ["groupQueue"] and method == "GET":
            return self._group_queue(sub, query, corr)
        if segments == ["assignmentTarget"] and method == "GET":
            return self._assignment_target(sub, query, corr)
        if segments == ["myFollowUps"] and method == "GET":
            return self._my_follow_ups(sub, corr)
        return self._error(404, "NotFound", corr, "Resource not found")

    def _create_project(
        self,
        sub: str,
        body: Any,
        idempotency_key: str | None,
        corr: str,
    ) -> HttpResponse:
        if not idempotency_key:
            return self._error(
                400,
                "MissingIdempotencyKey",
                corr,
                "Idempotency-Key header is required for this command",
            )
        if not isinstance(body, dict):
            return self._error(400, "InvalidInput", corr, "body must be an object")
        name = body.get("name")
        customer = body.get("customerExternalId")
        if not isinstance(name, str) or not name.strip():
            return self._error(400, "InvalidInput", corr, "name is required")
        if not isinstance(customer, str) or not customer.strip():
            return self._error(
                400, "InvalidInput", corr, "customerExternalId is required"
            )
        roles = self._roles(sub)
        allowed = "admin" in roles or (
            "customerProjectManager" in roles and customer in self._coverage(sub)
        )
        if not allowed:
            return self._error(403, "Forbidden", corr, GENERIC_DENIAL)
        project_id = str(uuid.uuid4())
        now = _iso_now()
        project: dict[str, Any] = {
            "id": project_id,
            "name": name.strip(),
            "customerExternalId": customer,
            "state": "active",
            "source": "manual",
            "execution_readiness": "pending",
            "owner_user_id": None,
            "owner_group_id": None,
            "created_at": now,
            "updated_at": now,
        }
        self.projects[project_id] = project
        resource = self._project_resource(project)
        return self._response(
            201,
            resource,
            corr,
            extra_headers={"Location": resource["href"]},
        )

    def _get_project(self, sub: str, project_id: str, corr: str) -> HttpResponse:
        project = self.projects.get(project_id)
        if project is None:
            return self._error(404, "NotFound", corr, "Resource not found")
        roles = self._roles(sub)
        allowed = "admin" in roles or "internalReadOnly" in roles
        if not allowed and "customerProjectManager" in roles:
            allowed = project["customerExternalId"] in self._coverage(sub)
        if not allowed and self.queue_read_grants_project_access:
            group_id = project["owner_group_id"]
            if group_id:
                group = self.groups.get(group_id)
                if group and any(m["user"] == sub for m in group["members"]):
                    allowed = True
        if not allowed:
            # A bare Cedar deny from galaxy_common.policy.authorize(): the
            # delivered TMF Error carries code/reason only (the optional message
            # is omitted). Mirror the live shape here.
            return self._error(403, "Forbidden", corr)
        return self._response(200, self._project_resource(project), corr)

    def _paged(
        self,
        builder: Callable[[Any], Any],
        items: list[Any],
        query: dict[str, str],
        corr: str,
    ) -> HttpResponse:
        try:
            limit = int(query.get("limit", "50"))
            offset = int(query.get("offset", "0"))
        except ValueError:
            return self._error(
                400, "InvalidInput", corr, "limit and offset must be integers"
            )
        if limit < 1 or offset < 0:
            return self._error(
                400, "InvalidInput", corr, "limit and offset out of range"
            )
        page = items[offset : offset + limit]
        return self._response(
            200,
            [builder(item) for item in page],
            corr,
            extra_headers={
                "x-total-count": str(len(items)),
                "x-result-count": str(len(page)),
            },
        )

    def _unassigned_queue(
        self, sub: str, query: dict[str, str], corr: str
    ) -> HttpResponse:
        roles = self._roles(sub)
        if not (
            "admin" in roles
            or "customerProjectManager" in roles
            or "programManager" in roles
        ):
            return self._error(403, "Forbidden", corr, GENERIC_DENIAL)
        selected = sorted(
            (
                project
                for project in self.projects.values()
                if project["owner_user_id"] is None
                and project["owner_group_id"] is None
            ),
            key=lambda project: (project["created_at"], project["id"]),
        )
        return self._paged(self._unassigned_entry, selected, query, corr)

    def _group_queue(self, sub: str, query: dict[str, str], corr: str) -> HttpResponse:
        roles = self._roles(sub)
        group_id = query.get("groupId")
        if group_id is not None:
            try:
                uuid.UUID(group_id)
            except ValueError:
                return self._error(400, "InvalidInput", corr, "groupId must be a UUID")
        is_admin = "admin" in roles
        member_groups = self._member_groups(sub)
        admin_groups = self._admin_groups(sub)
        if is_admin:
            selected = [
                project
                for project in self.projects.values()
                if project["owner_group_id"] is not None
                and (group_id is None or project["owner_group_id"] == group_id)
            ]
        else:
            if group_id is not None:
                if group_id not in member_groups and group_id not in admin_groups:
                    return self._error(
                        403,
                        "Forbidden",
                        corr,
                        "Caller is not a member or administrator of that user group",
                    )
                scope = {group_id}
            else:
                if not member_groups and not admin_groups:
                    return self._error(
                        403,
                        "Forbidden",
                        corr,
                        "Caller is not a member or administrator of any user group",
                    )
                scope = set(member_groups) | set(admin_groups)
            selected = [
                project
                for project in self.projects.values()
                if project["owner_group_id"] in scope
            ]
        selected.sort(key=lambda project: (project["created_at"], project["id"]))
        return self._paged(self._group_queue_entry, selected, query, corr)

    def _assignment_target(
        self, sub: str, query: dict[str, str], corr: str
    ) -> HttpResponse:
        project_id = query.get("customerProjectId")
        task_id = query.get("projectTaskId")
        if (project_id is None) == (task_id is None):
            return self._error(
                400,
                "InvalidInput",
                corr,
                "Exactly one of customerProjectId or projectTaskId is required",
            )
        kind = query.get("kind", "person")
        if kind not in ("person", "group"):
            return self._error(
                400, "InvalidInput", corr, "kind must be person or group"
            )
        search = query.get("search")
        if search is not None:
            search = search.strip()
            if len(search) < 1 or len(search) > 100:
                return self._error(
                    400,
                    "InvalidInput",
                    corr,
                    "search must be between 1 and 100 characters",
                )
        if self.assignment_target_unavailable:
            return self._error(
                500, "InternalServerError", corr, "Internal server error"
            )
        roles = self._roles(sub)
        is_admin = "admin" in roles
        if kind == "group":
            if task_id is not None:
                return self._error(
                    400,
                    "InvalidInput",
                    corr,
                    "kind=group is only offered for a customer project",
                )
            if not is_admin and not (
                self.group_list_for_group_admin and "customerProjectManager" in roles
            ):
                return self._error(403, "Forbidden", corr, GENERIC_DENIAL)
            entries: list[dict[str, Any]] = []
            for group_id, group in self.groups.items():
                if search is not None and not self._search_match_value(
                    group["name"], search
                ):
                    continue
                entries.append(
                    {
                        "id": group_id,
                        "kind": "group",
                        "displayName": group["name"],
                    }
                )
            entries.sort(key=lambda entry: (entry["displayName"].lower(), entry["id"]))
            return self._paged(lambda entry: entry, entries, query, corr)
        project = self.projects.get(project_id) if project_id is not None else None
        if project is None:
            return self._error(404, "NotFound", corr, "Resource not found")
        owner_group = project["owner_group_id"]
        if owner_group is not None:
            if not is_admin and owner_group not in self._admin_groups(sub):
                return self._error(403, "Forbidden", corr, GENERIC_DENIAL)
        elif not (
            is_admin or "programManager" in roles or sub == project["owner_user_id"]
        ):
            return self._error(403, "Forbidden", corr, GENERIC_DENIAL)
        candidates: list[str] = []
        if self.ineligible_targets_listed:
            candidates = [
                user_id
                for user_id, user in self.users.items()
                if user["status"] == "active"
            ]
        else:
            owner_group_obj = (
                self.groups.get(owner_group) if owner_group is not None else None
            )
            for user_id, user in self.users.items():
                if user["status"] != "active":
                    continue
                if "customerProjectManager" not in user["roles"]:
                    continue
                if project["customerExternalId"] not in self._coverage(user_id):
                    continue
                if (
                    owner_group is not None
                    and not is_admin
                    and (
                        owner_group_obj is None
                        or not any(
                            member["user"] == user_id
                            for member in owner_group_obj["members"]
                        )
                    )
                ):
                    continue
                candidates.append(user_id)
        entries = []
        for user_id in sorted(candidates):
            if search is not None and not self._person_search_match(user_id, search):
                continue
            entries.append(self._person_target_entry(user_id))
        entries.sort(key=lambda entry: (entry["displayName"].lower(), entry["id"]))
        return self._paged(lambda entry: entry, entries, query, corr)

    def _assign_project(
        self,
        sub: str,
        project_id: str,
        body: Any,
        idempotency_key: str | None,
        corr: str,
    ) -> HttpResponse:
        if not idempotency_key:
            return self._error(
                400,
                "MissingIdempotencyKey",
                corr,
                "Idempotency-Key header is required for this command",
            )
        stored = self._idem_get("assign", sub, idempotency_key, corr)
        if stored is not None:
            return stored
        if not isinstance(body, dict):
            return self._error(400, "InvalidInput", corr, "body must be an object")
        extra = sorted(set(body) - {"targetOwner", "targetGroupId"})
        if extra:
            return self._error(400, "InvalidInput", corr, f"unexpected fields: {extra}")
        has_owner = "targetOwner" in body
        has_group = "targetGroupId" in body
        if has_owner == has_group:
            return self._error(
                400,
                "InvalidInput",
                corr,
                "Exactly one of targetOwner or targetGroupId is required",
            )
        target_owner = body.get("targetOwner")
        target_group = body.get("targetGroupId")
        if has_group:
            if not isinstance(target_group, str) or not target_group.strip():
                return self._error(
                    400, "InvalidInput", corr, "targetGroupId must be a UUID"
                )
            try:
                uuid.UUID(target_group)
            except ValueError:
                return self._error(
                    400, "InvalidInput", corr, "targetGroupId must be a UUID"
                )
        if has_owner and (
            not isinstance(target_owner, str) or not target_owner.strip()
        ):
            return self._error(
                400, "InvalidInput", corr, "targetOwner must not be blank"
            )
        project = self.projects.get(project_id)
        if project is None:
            return self._error(404, "NotFound", corr, "Resource not found")
        roles = self._roles(sub)
        is_admin = "admin" in roles
        if self.member_assignment_unavailable and not is_admin and has_owner:
            return self._error(
                500, "InternalServerError", corr, "Internal server error"
            )
        if has_group:
            if not is_admin:
                message = GENERIC_DENIAL
                if target_group in self._admin_groups(sub):
                    group_name = self._group_name(target_group)
                    if group_name:
                        message = (
                            f"Assigning a project to user group '{group_name}' "
                            "requires the admin role"
                        )
                return self._error(403, "Forbidden", corr, message)
        else:
            owner_group = project["owner_group_id"]
            if owner_group is not None:
                if not is_admin:
                    group = self.groups.get(owner_group)
                    if group is None or sub not in group["admins"]:
                        return self._error(403, "Forbidden", corr, GENERIC_DENIAL)
                    if not any(
                        member["user"] == target_owner for member in group["members"]
                    ):
                        return self._error(
                            403,
                            "Forbidden",
                            corr,
                            f"User '{target_owner}' is not a member of user "
                            f"group '{group['name']}'",
                        )
            elif not is_admin and not (
                "customerProjectManager" in roles
                or "programManager" in roles
                or sub == project["owner_user_id"]
            ):
                return self._error(403, "Forbidden", corr, GENERIC_DENIAL)
        if project["state"] != "active":
            return self._error(
                409,
                "ProjectClosed",
                corr,
                f"Project '{project_id}' is closed and cannot be modified",
            )
        if has_group:
            if target_group not in self.groups:
                return self._error(
                    400,
                    "InvalidTarget",
                    corr,
                    f"User group '{target_group}' does not exist",
                )
            project["owner_group_id"] = target_group
            project["owner_user_id"] = None
        else:
            target = self.users.get(target_owner or "")
            if target is None or target["status"] != "active":
                return self._error(
                    400,
                    "InvalidTarget",
                    corr,
                    f"User '{target_owner}' is not active",
                )
            if "customerProjectManager" not in target["roles"]:
                return self._error(
                    400,
                    "InvalidTarget",
                    corr,
                    f"User '{target_owner}' does not hold the project-manager role",
                )
            customer = project["customerExternalId"]
            if customer not in self._coverage(target_owner or ""):
                if self.coverage_message_without_customer:
                    message = f"User '{target_owner}' is not eligible"
                else:
                    message = (
                        f"User '{target_owner}' does not cover customer '{customer}'"
                    )
                return self._error(400, "InvalidTarget", corr, message)
            project["owner_user_id"] = target_owner
            project["owner_group_id"] = None
        project["updated_at"] = _iso_now()
        resource = self._project_resource(project)
        self._idem_put("assign", sub, idempotency_key, 200, resource)
        self.events.append(("CustomerProjectAssignmentChangeEvent", project["id"]))
        return self._response(200, resource, corr)

    def _claim_project(
        self,
        sub: str,
        project_id: str,
        idempotency_key: str | None,
        corr: str,
    ) -> HttpResponse:
        if not idempotency_key:
            return self._error(
                400,
                "MissingIdempotencyKey",
                corr,
                "Idempotency-Key header is required for this command",
            )
        stored = self._idem_get("claim", sub, idempotency_key, corr)
        if stored is not None:
            return stored
        project = self.projects.get(project_id)
        if project is None:
            return self._error(404, "NotFound", corr, "Resource not found")
        roles = self._roles(sub)
        owner_group = project["owner_group_id"]
        if owner_group is not None:
            group = self.groups.get(owner_group)
            is_member = group is not None and any(
                member["user"] == sub for member in group["members"]
            )
            if not is_member and "admin" not in roles:
                # ADV-7 (design.md:2070): the delivered claim refusal names the
                # failing condition in words without the group's identity.
                message = (
                    "Caller is not a member of the user group that owns project "
                    f"'{project_id}'"
                )
                if self.group_name_in_claim_refusal and group is not None:
                    message = f"Caller is not a member of user group '{group['name']}'"
                return self._error(403, "Forbidden", corr, message)
        elif not (
            "admin" in roles
            or "customerProjectManager" in roles
            or "programManager" in roles
        ):
            return self._error(403, "Forbidden", corr, GENERIC_DENIAL)
        if project["state"] != "active":
            return self._error(
                409,
                "ProjectClosed",
                corr,
                f"Project '{project_id}' is closed and cannot be modified",
            )
        target = self.users.get(sub) or {}
        if target.get("status") != "active":
            return self._error(
                400, "InvalidTarget", corr, f"User '{sub}' is not active"
            )
        if "customerProjectManager" not in target.get("roles", set()):
            return self._error(
                400,
                "InvalidTarget",
                corr,
                f"User '{sub}' does not hold the project-manager role",
            )
        customer = project["customerExternalId"]
        if customer not in self._coverage(sub):
            if self.coverage_message_without_customer:
                message = f"User '{sub}' is not eligible"
            else:
                message = f"User '{sub}' does not cover customer '{customer}'"
            return self._error(400, "InvalidTarget", corr, message)
        project["owner_user_id"] = sub
        project["owner_group_id"] = None
        project["updated_at"] = _iso_now()
        resource = self._project_resource(project)
        self._idem_put("claim", sub, idempotency_key, 200, resource)
        self.events.append(("CustomerProjectAssignmentChangeEvent", project["id"]))
        return self._response(200, resource, corr)

    def _my_follow_ups(self, sub: str, corr: str) -> HttpResponse:
        owned = sorted(
            (
                project
                for project in self.projects.values()
                if project["owner_user_id"] == sub
            ),
            key=lambda project: (project["created_at"], project["id"]),
        )
        projects = [
            {
                "id": project["id"],
                "name": project["name"],
                "customerExternalId": project["customerExternalId"],
                "state": project["state"],
                "executionReadiness": project["execution_readiness"],
                "ownerDisplayName": self._display_label(sub),
            }
            for project in owned
        ]
        return self._response(200, {"projects": projects, "tasks": []}, corr)

    def _idem_get(
        self, handler: str, sub: str, key: str, corr: str
    ) -> HttpResponse | None:
        stored = self.idempotency.get((handler, sub, key))
        if stored is None:
            return None
        status, body, headers = stored
        return self._response(status, body, corr, extra_headers=headers)

    def _idem_put(
        self,
        handler: str,
        sub: str,
        key: str,
        status: int,
        body: Any,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.idempotency[(handler, sub, key)] = (
            status,
            body,
            dict(headers or {}),
        )


# ---------------------------------------------------------------------------
# Live HTTP client
# ---------------------------------------------------------------------------


def _jwt_sub(token: str) -> str:
    try:
        payload = token.split(".")[1]
        padded = payload + "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
        sub = claims.get("sub")
    except Exception as exc:
        raise SmokeError(
            f"could not read sub from token ({type(exc).__name__})"
        ) from exc
    if not isinstance(sub, str) or not sub:
        raise SmokeError("token carries no sub claim")
    return sub


class LiveSmokeApi:
    """Live dev client: HTTP calls to the identity-access and project-management
    APIs with the request's ``X-Correlation-Id`` echoed back, JWT ``sub``
    resolution and the hosted Portal file reads."""

    is_live = True

    def __init__(
        self,
        *,
        identity_access_url: str,
        project_management_url: str,
        portal_url: str,
        region: str,
    ) -> None:
        self._bases = {
            API_IDENTITY: identity_access_url.rstrip("/"),
            API_PM: project_management_url.rstrip("/"),
        }
        self.portal_url = portal_url.rstrip("/")
        self.region = region
        self.timeout_s = 30

    def actor_sub(self, token: str) -> str:
        return _jwt_sub(token)

    def request(
        self,
        api: str,
        method: str,
        path: str,
        *,
        token: str | None = None,
        body: Any = None,
        idempotency_key: str | None = None,
        params: dict[str, Any] | None = None,
        correlation_id: str | None = None,
    ) -> HttpResponse:
        base = self._bases[api]
        url = base + path
        if params:
            query = urllib.parse.urlencode(
                {key: value for key, value in params.items() if value is not None}
            )
            if query:
                url = f"{url}?{query}"
        corr = correlation_id or _new_correlation()
        headers: dict[str, str] = {
            "Accept": "application/json",
            "X-Correlation-Id": corr,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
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

    def _fetch_text(self, url: str) -> HttpResponse:
        request = urllib.request.Request(url, method="GET", headers={"Accept": "*/*"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                raw = response.read()
                return HttpResponse(
                    response.status,
                    raw.decode("utf-8", errors="replace"),
                    {
                        str(key).lower(): str(value)
                        for key, value in response.headers.items()
                    },
                )
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            return HttpResponse(
                exc.code,
                raw.decode("utf-8", errors="replace"),
                {
                    str(key).lower(): str(value)
                    for key, value in (exc.headers or {}).items()
                },
            )
        except urllib.error.URLError as exc:
            raise SmokeError(
                f"could not reach the hosted Portal ({exc.reason})"
            ) from exc

    def portal_runtime_config(self) -> HttpResponse:
        return self._fetch_text(f"{self.portal_url}/runtime-config.js")

    def portal_page(self) -> HttpResponse:
        return self._fetch_text(f"{self.portal_url}/")


def _decode_json(raw: bytes) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return raw.decode("utf-8", errors="replace")[:200]


# ---------------------------------------------------------------------------
# Smoke legs
# ---------------------------------------------------------------------------


def print_dev_rules() -> None:
    for line in DEV_RULES:
        print(line)
    print(CPQ_RESTORE_RULE)


def _join(problems: list[str]) -> str:
    return "ok" if not problems else "; ".join(problems)


def _cleanup(
    api: SmokeApi,
    admin_token: str,
    group_id: str | None,
    project_id: str | None,
    member_sub: str,
) -> list[str]:
    """Delete the temporary group this run created, also after a failed leg.

    When the group still owns the smoke project, reassign the project to the
    member target first so the group can be deleted. A 404 on the delete is
    accepted when the run already deleted the group."""
    problems: list[str] = []
    if group_id is None:
        return problems
    if project_id is not None:
        corr = _new_correlation()
        project_response = api.request(
            API_PM,
            "GET",
            f"/customerProject/{project_id}",
            token=admin_token,
            correlation_id=corr,
        )
        if (
            project_response.status == 200
            and isinstance(project_response.body, dict)
            and project_response.body.get("ownerGroupId") == group_id
        ):
            corr = _new_correlation()
            assign_response = api.request(
                API_PM,
                "POST",
                f"/customerProject/{project_id}/assign",
                token=admin_token,
                body={"targetOwner": member_sub},
                idempotency_key=_new_idem("cleanup-reassign"),
                correlation_id=corr,
            )
            if assign_response.status != 200:
                problems.append(
                    "cleanup reassign of the smoke project failed: "
                    f"status={assign_response.status}"
                )
    corr = _new_correlation()
    response = api.request(
        API_IDENTITY,
        "DELETE",
        f"/userGroup/{group_id}",
        token=admin_token,
        idempotency_key=_new_idem("cleanup-delete"),
        correlation_id=corr,
    )
    if response.status == 204:
        return problems
    if response.status == 404:
        not_found = tmf_error_problems(
            response,
            expected_status=404,
            expected_reason="NotFound",
            expected_correlation=corr,
            # The delivered identity-access 404 NotFound is a bare TMF Error.
            require_message=False,
        )
        if not_found:
            problems.append(
                "cleanup delete returned 404 malformed: " + "; ".join(not_found)
            )
        return problems
    problems.append(
        f"cleanup delete of the temporary group failed: status={response.status}"
    )
    return problems


def run_smoke(
    api: SmokeApi,
    tokens: dict[str, str],
    *,
    emit: Callable[[str], None] = print,
) -> int:
    """Run every smoke leg; return 0 on all-green, 1 otherwise."""
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        emit(f"{'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail else ""))
        if not ok:
            failures.append(name)

    def verdict(name: str, problems: list[str]) -> None:
        check(name, not problems, _join(problems))

    for name, ok, detail in static_source_checks():
        check(name, ok, detail)

    for key in TOKEN_KEYS:
        if not tokens.get(key):
            raise SmokeError(f"missing token for {key}")
    admin = tokens["admin"]
    pm1 = tokens["pm1"]
    pm2 = tokens["pm2"]
    pm_noemail = tokens["pm_noemail"]
    pm3 = tokens["pm3"]
    ops = tokens["ops"]

    pm1_sub = api.actor_sub(pm1)
    pm2_sub = api.actor_sub(pm2)
    pmnoemail_sub = api.actor_sub(pm_noemail)
    pm3_sub = api.actor_sub(pm3)

    temp_group_id: str | None = None
    project_id: str | None = None
    cleanup_problems: list[str] = []
    try:
        # 0. setup: temporary group ---------------------------------------
        corr = _new_correlation()
        response = api.request(
            API_IDENTITY,
            "POST",
            "/userGroup",
            token=admin,
            body={
                "name": TEMP_GROUP_NAME,
                "administrators": [{"id": pm1_sub}],
                "members": [{"id": pm2_sub}, {"id": pmnoemail_sub}],
                "coveredCustomers": [{"id": GROUP_COVERED_CUSTOMER}],
            },
            idempotency_key=_new_idem("create-group"),
            correlation_id=corr,
        )
        group_problems = created_group_problems(
            response,
            expected_correlation=corr,
            group_name=TEMP_GROUP_NAME,
            admin_sub=pm1_sub,
            member_subs=(pm2_sub, pmnoemail_sub),
            customer_keys=(GROUP_COVERED_CUSTOMER,),
        )
        temp_group_id = (
            _resource_id(response.body)
            if isinstance(response.body, dict) and response.status == 201
            else None
        )
        if temp_group_id is None:
            group_problems.append("group id missing")
        verdict(
            "setup: admin creates the temporary group with pm-1 as "
            "administrator, pm-2 and pm-noemail as members and customer-b "
            "covered",
            group_problems,
        )

        # 0. setup: smoke project ----------------------------------------
        if temp_group_id is not None:
            corr = _new_correlation()
            response = api.request(
                API_PM,
                "POST",
                "/customerProject",
                token=admin,
                body={
                    "customerExternalId": PROJECT_CUSTOMER,
                    "name": TEMP_PROJECT_NAME,
                },
                idempotency_key=_new_idem("create-project"),
                correlation_id=corr,
            )
            project_problems = created_project_problems(
                response,
                expected_correlation=corr,
                project_name=TEMP_PROJECT_NAME,
                customer=PROJECT_CUSTOMER,
            )
            project_id = (
                _resource_id(response.body)
                if isinstance(response.body, dict) and response.status == 201
                else None
            )
            if project_id is None:
                project_problems.append("project id missing")
            verdict(
                "setup: admin creates the smoke project in customer-a "
                "(unassigned; no assignment rule matches)",
                project_problems,
            )

        if temp_group_id is None or project_id is None:
            raise _StopRun

        # precondition: the project is in the shared unassigned queue -----
        corr = _new_correlation()
        response = api.request(
            API_PM,
            "GET",
            "/unassignedQueue",
            token=admin,
            correlation_id=corr,
        )
        verdict(
            "precondition: the smoke project is in the shared unassigned "
            "queue before assignment",
            unassigned_queue_problems(
                response,
                expected_correlation=corr,
                project_id=project_id,
                expect_present=True,
            ),
        )

        # 1. admin group assignment --------------------------------------
        corr = _new_correlation()
        response = api.request(
            API_PM,
            "POST",
            f"/customerProject/{project_id}/assign",
            token=admin,
            body={"targetGroupId": temp_group_id},
            idempotency_key=_new_idem("assign-group"),
            correlation_id=corr,
        )
        verdict(
            "admin group assignment: POST /customerProject/{id}/assign with "
            "targetGroupId returns 200 with ownerGroupId and ownerGroupName",
            assigned_to_group_problems(
                response,
                expected_correlation=corr,
                project_id=project_id,
                group_id=temp_group_id,
                group_name=TEMP_GROUP_NAME,
            ),
        )

        corr = _new_correlation()
        response = api.request(
            API_PM,
            "GET",
            "/unassignedQueue",
            token=admin,
            correlation_id=corr,
        )
        verdict(
            "admin group assignment: the project leaves the shared unassigned queue",
            unassigned_queue_problems(
                response,
                expected_correlation=corr,
                project_id=project_id,
                expect_present=False,
            ),
        )

        corr = _new_correlation()
        response = api.request(
            API_PM,
            "GET",
            "/groupQueue",
            token=admin,
            params={"groupId": temp_group_id},
            correlation_id=corr,
        )
        verdict(
            "admin group assignment: the project appears in GET /groupQueue "
            "with the owning group's name and summary fields only",
            group_queue_problems(
                response,
                expected_correlation=corr,
                project_id=project_id,
                expect_present=True,
                expected_group_id=temp_group_id,
                expected_group_name=TEMP_GROUP_NAME,
                expected_customer=PROJECT_CUSTOMER,
            ),
        )

        # 2. group queue reads (member / non-member / no direct access) ---
        corr = _new_correlation()
        response = api.request(
            API_PM,
            "GET",
            "/groupQueue",
            token=pm2,
            correlation_id=corr,
        )
        verdict(
            "group queue: a member (pm-2) reads the group queue and sees the "
            "queued project",
            group_queue_problems(
                response,
                expected_correlation=corr,
                project_id=project_id,
                expect_present=True,
                expected_group_id=temp_group_id,
                expected_group_name=TEMP_GROUP_NAME,
                expected_customer=PROJECT_CUSTOMER,
            ),
        )

        corr = _new_correlation()
        queue_response = api.request(
            API_PM,
            "GET",
            "/groupQueue",
            token=pm_noemail,
            params={"groupId": temp_group_id},
            correlation_id=corr,
        )
        queue_problems = group_queue_problems(
            queue_response,
            expected_correlation=corr,
            project_id=project_id,
            expect_present=True,
            expected_group_id=temp_group_id,
            expected_group_name=TEMP_GROUP_NAME,
            expected_customer=PROJECT_CUSTOMER,
        )
        corr = _new_correlation()
        direct_response = api.request(
            API_PM,
            "GET",
            f"/customerProject/{project_id}",
            token=pm_noemail,
            correlation_id=corr,
        )
        direct_problems = tmf_error_problems(
            direct_response,
            expected_status=403,
            expected_reason="Forbidden",
            expected_correlation=corr,
            # A bare Cedar deny from galaxy_common.policy.authorize(): the
            # delivered TMF Error omits the optional message.
            require_message=False,
        )
        verdict(
            "group queue: a member who does not cover the customer reads the "
            "queue entry but the direct project read is 403 (the queue read "
            "grants no direct project access)",
            queue_problems + direct_problems,
        )

        corr = _new_correlation()
        response = api.request(
            API_PM,
            "GET",
            "/groupQueue",
            token=ops,
            correlation_id=corr,
        )
        verdict(
            "group queue: GET /groupQueue for a non-member (ops-1) is 403 with "
            "a TMF Error and no count headers",
            tmf_error_problems(
                response,
                expected_status=403,
                expected_reason="Forbidden",
                expected_correlation=corr,
            ),
        )

        # 3. refusal legs (project still in the group's queue) ------------
        corr = _new_correlation()
        response = api.request(
            API_PM,
            "POST",
            f"/customerProject/{project_id}/claim",
            token=pm3,
            idempotency_key=_new_idem("claim-nonmember"),
            correlation_id=corr,
        )
        verdict(
            "refusal: a non-member claim of a group-owned project is 403 naming "
            "the failing condition and no group (ADV-7/ADV-1)",
            tmf_error_problems(
                response,
                expected_status=403,
                expected_reason="Forbidden",
                expected_correlation=corr,
                # ADV-7 (design.md:2070): the delivered claim refusal names the
                # failing condition in words without the group's identity.
                expected_message=(
                    "Caller is not a member of the user group that owns project "
                    f"'{project_id}'"
                ),
                message_excludes=(TEMP_GROUP_NAME,),
            ),
        )

        corr = _new_correlation()
        response = api.request(
            API_PM,
            "POST",
            f"/customerProject/{project_id}/claim",
            token=pm_noemail,
            idempotency_key=_new_idem("claim-nocover"),
            correlation_id=corr,
        )
        expected_message = (
            f"User '{pmnoemail_sub}' does not cover customer '{PROJECT_CUSTOMER}'"
        )
        verdict(
            "refusal: a member who does not cover the customer claim is 400 "
            "naming the customer",
            tmf_error_problems(
                response,
                expected_status=400,
                expected_reason="InvalidTarget",
                expected_correlation=corr,
                expected_message=expected_message,
            ),
        )

        corr = _new_correlation()
        response = api.request(
            API_PM,
            "POST",
            f"/customerProject/{project_id}/assign",
            token=pm1,
            body={"targetOwner": pm3_sub},
            idempotency_key=_new_idem("assign-nonmember"),
            correlation_id=corr,
        )
        verdict(
            "refusal: a group admin naming a non-member target is 403",
            tmf_error_problems(
                response,
                expected_status=403,
                expected_reason="Forbidden",
                expected_correlation=corr,
            ),
        )

        corr = _new_correlation()
        response = api.request(
            API_PM,
            "POST",
            f"/customerProject/{project_id}/assign",
            token=pm1,
            body={"targetGroupId": temp_group_id},
            idempotency_key=_new_idem("assign-group-nonadmin"),
            correlation_id=corr,
        )
        verdict(
            "refusal: a non-admin naming a group target is 403",
            tmf_error_problems(
                response,
                expected_status=403,
                expected_reason="Forbidden",
                expected_correlation=corr,
            ),
        )

        corr = _new_correlation()
        response = api.request(
            API_PM,
            "GET",
            f"/customerProject/{project_id}",
            token=admin,
            correlation_id=corr,
        )
        verdict(
            "refusal: the refused commands changed no owner (the project still "
            "waits in the group queue)",
            project_owner_problems(
                response,
                expected_correlation=corr,
                project_id=project_id,
                owner_group_id=temp_group_id,
                owner_user_id=None,
            ),
        )

        # 4. deletion guard: group owns a project -> 409 -------------------
        corr = _new_correlation()
        delete_response = api.request(
            API_IDENTITY,
            "DELETE",
            f"/userGroup/{temp_group_id}",
            token=admin,
            idempotency_key=_new_idem("delete-owned"),
            correlation_id=corr,
        )
        delete_problems = tmf_error_problems(
            delete_response,
            expected_status=409,
            expected_reason="GroupOwnsProjects",
            expected_correlation=corr,
            message_prefix="User group ",
            message_contains=(
                TEMP_GROUP_NAME,
                project_id,
                f"{project_id} ({TEMP_PROJECT_NAME})",
            ),
            message_excludes=("and 0 more",),
        )
        corr = _new_correlation()
        group_response = api.request(
            API_IDENTITY,
            "GET",
            f"/userGroup/{temp_group_id}",
            token=admin,
            correlation_id=corr,
        )
        group_read_problems = group_resource_problems(
            group_response,
            expected_correlation=corr,
            group_id=temp_group_id,
            group_name=TEMP_GROUP_NAME,
        )
        corr = _new_correlation()
        project_response = api.request(
            API_PM,
            "GET",
            f"/customerProject/{project_id}",
            token=admin,
            correlation_id=corr,
        )
        owner_problems = project_owner_problems(
            project_response,
            expected_correlation=corr,
            project_id=project_id,
            owner_group_id=temp_group_id,
            owner_user_id=None,
        )
        verdict(
            "deletion guard: DELETE /userGroup/{id} of a group owning a project "
            "is 409 GroupOwnsProjects naming the project, leaving the group and "
            "the project intact",
            delete_problems + group_read_problems + owner_problems,
        )

        # 5. eligible-target list (group admin), escaped search, group list -
        corr = _new_correlation()
        response = api.request(
            API_PM,
            "GET",
            "/assignmentTarget",
            token=pm1,
            params={"customerProjectId": project_id, "kind": "person"},
            correlation_id=corr,
        )
        verdict(
            "eligible-target list: the group admin's person list offers only "
            "the eligible member (pm-2) and not a non-covering member or a "
            "non-member",
            eligible_targets_problems(
                response,
                expected_correlation=corr,
                expected_kind="person",
                required_ids=(pm2_sub,),
                forbidden_ids=(pm1_sub, pmnoemail_sub, pm3_sub),
                require_user_group=(pm2_sub, temp_group_id, TEMP_GROUP_NAME),
                expected_total=1,
            ),
        )

        escaped_problems: list[str] = []
        for term in ("%", "_"):
            corr = _new_correlation()
            response = api.request(
                API_PM,
                "GET",
                "/assignmentTarget",
                token=pm1,
                params={
                    "customerProjectId": project_id,
                    "kind": "person",
                    "search": term,
                },
                correlation_id=corr,
            )
            problems = zero_targets_problems(response, expected_correlation=corr)
            if problems:
                escaped_problems.append(f"search={term!r}: " + "; ".join(problems))
        verdict(
            "eligible-target list: search escapes % and _ literally (they "
            "match nothing, not everyone)",
            escaped_problems,
        )

        corr = _new_correlation()
        response = api.request(
            API_PM,
            "GET",
            "/assignmentTarget",
            token=pm1,
            params={
                "customerProjectId": project_id,
                "kind": "person",
                "search": pm2_sub,
            },
            correlation_id=corr,
        )
        identifier_problems = zero_targets_problems(response, expected_correlation=corr)
        corr = _new_correlation()
        response = api.request(
            API_PM,
            "GET",
            "/assignmentTarget",
            token=pm1,
            params={
                "customerProjectId": project_id,
                "kind": "person",
                "search": "pm-2",
            },
            correlation_id=corr,
        )
        label_problems = eligible_targets_problems(
            response,
            expected_correlation=corr,
            expected_kind="person",
            required_ids=(pm2_sub,),
            forbidden_ids=(pm1_sub, pmnoemail_sub, pm3_sub),
        )
        verdict(
            "eligible-target list: search matches the person's label and never "
            "a labeled user's identifier",
            identifier_problems + label_problems,
        )

        corr = _new_correlation()
        response = api.request(
            API_PM,
            "GET",
            "/assignmentTarget",
            token=pm1,
            params={"customerProjectId": project_id, "kind": "group"},
            correlation_id=corr,
        )
        verdict(
            "eligible-target list: the group list is admin-only (a group admin "
            "naming kind=group is 403)",
            tmf_error_problems(
                response,
                expected_status=403,
                expected_reason="Forbidden",
                expected_correlation=corr,
            ),
        )

        corr = _new_correlation()
        response = api.request(
            API_PM,
            "GET",
            "/assignmentTarget",
            token=admin,
            params={"customerProjectId": project_id, "kind": "group"},
            correlation_id=corr,
        )
        verdict(
            "eligible-target list: the admin's group list shows the temporary "
            "group by name",
            eligible_targets_problems(
                response,
                expected_correlation=corr,
                expected_kind="group",
                required_ids=(temp_group_id,),
                expected_group_entry=(temp_group_id, TEMP_GROUP_NAME),
            ),
        )

        # 6. group-admin assignment and the member's follow-ups ------------
        corr = _new_correlation()
        response = api.request(
            API_PM,
            "POST",
            f"/customerProject/{project_id}/assign",
            token=pm1,
            body={"targetOwner": pm2_sub},
            idempotency_key=_new_idem("assign-member"),
            correlation_id=corr,
        )
        verdict(
            "group-admin assignment: the group admin selects pm-2 from "
            "GET /assignmentTarget and assigns the queued project to that "
            "member (200)",
            assigned_to_person_problems(
                response,
                expected_correlation=corr,
                project_id=project_id,
                owner_sub=pm2_sub,
            ),
        )

        corr = _new_correlation()
        response = api.request(
            API_PM,
            "GET",
            "/myFollowUps",
            token=pm2,
            correlation_id=corr,
        )
        verdict(
            "group-admin assignment: the member sees the project in GET /myFollowUps",
            my_follow_ups_problems(
                response,
                expected_correlation=corr,
                project_id=project_id,
                expect_present=True,
            ),
        )

        # 7. deletion guard after reassignment -> 204 ----------------------
        corr = _new_correlation()
        delete_response = api.request(
            API_IDENTITY,
            "DELETE",
            f"/userGroup/{temp_group_id}",
            token=admin,
            idempotency_key=_new_idem("delete-after-reassign"),
            correlation_id=corr,
        )
        delete_problems = delete_no_content_problems(
            delete_response, expected_correlation=corr
        )
        corr = _new_correlation()
        gone_response = api.request(
            API_IDENTITY,
            "GET",
            f"/userGroup/{temp_group_id}",
            token=admin,
            correlation_id=corr,
        )
        gone_problems = tmf_error_problems(
            gone_response,
            expected_status=404,
            expected_reason="NotFound",
            expected_correlation=corr,
            # The delivered identity-access 404 NotFound is a bare TMF Error.
            require_message=False,
        )
        verdict(
            "deletion guard: after reassignment the group owns no project and "
            "DELETE returns 204, then the group read is 404",
            delete_problems + gone_problems,
        )

        # 8. hosted Portal live channel ------------------------------------
        config_response = api.portal_runtime_config()
        page_response = api.portal_page()
        verdict(
            "hosted Portal live channel: runtime config carries "
            "wss://<host>/event/realtime (the 'Live updates are not configured' "
            "banner is absent) and no publishing key",
            portal_live_problems(config_response, page_response),
        )
    except _StopRun:
        pass
    finally:
        cleanup_problems = _cleanup(api, admin, temp_group_id, project_id, pm2_sub)

    check(
        "cleanup: the temporary group is deleted (no smoke group left behind)",
        not cleanup_problems,
        _join(cleanup_problems),
    )
    return 0 if not failures else 1


# ---------------------------------------------------------------------------
# Self-check
# ---------------------------------------------------------------------------


def _fake(**flags: Any) -> FakeSmokeApi:
    api = FakeSmokeApi()
    for key, value in flags.items():
        setattr(api, key, value)
    return api


def self_check() -> int:
    print_dev_rules()
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(
            f"{'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail else "")
        )
        if not ok:
            failures.append(name)

    fake = FakeSmokeApi()
    lines: list[str] = []
    code = run_smoke(fake, FAKE_TOKENS, emit=lines.append)
    check(
        "self-check: run_smoke passes every leg against the in-process fake API",
        code == 0,
        f"exit={code}",
    )
    missing_legs = [
        phrase
        for phrase in LEG_PHRASES
        if not any(
            line.startswith("PASS") and phrase.lower() in line.lower() for line in lines
        )
    ]
    check(
        "self-check: every listed leg ran and passed against the fake API",
        not missing_legs,
        f"missing: {missing_legs}" if missing_legs else "all legs PASS",
    )
    token_leaks = sum(
        1 for token in FAKE_TOKENS.values() if any(token in line for line in lines)
    )
    email_like_lines = sum(1 for line in lines if "@" in line)
    check(
        "self-check: the run prints no secret, token or email",
        token_leaks == 0 and email_like_lines == 0,
        f"token_leaks={token_leaks} email_like_lines={email_like_lines}",
    )
    check(
        "self-check: no AWS SDK is imported (self-check makes no live call)",
        "boto3" not in sys.modules and "botocore" not in sys.modules,
        "boto3/botocore absent",
    )
    check(
        "self-check: the temporary group was deleted (no smoke group left behind)",
        fake.groups == {},
        f"groups={len(fake.groups)}",
    )
    leftover = [
        project
        for project in fake.projects.values()
        if project["name"] == TEMP_PROJECT_NAME
    ]
    check(
        "self-check: the smoke project remains assigned to the member target "
        "(no delete API) and no group owns it",
        len(leftover) == 1
        and leftover[0]["owner_user_id"] == "sub-pm-2"
        and leftover[0]["owner_group_id"] is None,
        f"projects={len(leftover)}",
    )
    check(
        "self-check: only the two successful assignments published an event "
        "(refusals publish nothing)",
        len(fake.events) == 2
        and all(
            event[0] == "CustomerProjectAssignmentChangeEvent" for event in fake.events
        ),
        f"events={len(fake.events)}",
    )

    second = FakeSmokeApi()
    second_code = run_smoke(second, FAKE_TOKENS, emit=lambda _line: None)
    check(
        "self-check: a second consecutive smoke run on a fresh fake also passes",
        second_code == 0 and second.groups == {},
        f"exit={second_code}",
    )

    # negative controls: a single wrong behaviour fails the run ----------
    controls: tuple[tuple[str, dict[str, Any]], ...] = (
        ("a missing correlation id fails the run", {"no_correlation_header": True}),
        ("a non-TMF refusal body fails the run", {"non_tmf_error_body": True}),
        (
            "a claim refusal that names the group fails the run",
            {"group_name_in_claim_refusal": True},
        ),
        (
            "a queue read that grants direct project access fails the run",
            {"queue_read_grants_project_access": True},
        ),
        ("an unescaped search fails the run", {"unescaped_search": True}),
        (
            "an ineligible target in the list fails the run",
            {"ineligible_targets_listed": True},
        ),
        (
            "a group list offered to a group admin fails the run",
            {"group_list_for_group_admin": True},
        ),
        (
            "a deletion guard that allows an owned group fails the run",
            {"delete_guard_allows_owned": True},
        ),
        (
            "a delete that fails after reassignment fails the run",
            {"delete_after_reassignment_fails": True},
        ),
        (
            (
                "a runtime config without the live channel address fails the "
                "run (the not-configured banner would be shown)"
            ),
            {"portal_channel_missing": True},
        ),
        (
            "a Portal page that skips /runtime-config.js fails the run",
            {"portal_page_skips_config": True},
        ),
        (
            "a runtime config that carries a publishing key fails the run",
            {"portal_config_has_key": True},
        ),
        (
            ("a 400 coverage message that does not name the customer fails the run"),
            {"coverage_message_without_customer": True},
        ),
        (
            "an unavailable eligible-target read fails the run",
            {"assignment_target_unavailable": True},
        ),
    )
    for name, flags in controls:
        rc = run_smoke(_fake(**flags), FAKE_TOKENS, emit=lambda _line: None)
        check("self-check negative control: " + name, rc == 1, f"exit={rc}")

    # cleanup after a failed leg that left the group owning the project ---
    cleanup_fake = _fake(member_assignment_unavailable=True)
    cleanup_code = run_smoke(cleanup_fake, FAKE_TOKENS, emit=lambda _line: None)
    cleanup_leftover = [
        project
        for project in cleanup_fake.projects.values()
        if project["name"] == TEMP_PROJECT_NAME
    ]
    check(
        "self-check negative control: a failed leg still cleans up the "
        "temporary group (reassigned, then deleted)",
        cleanup_code == 1
        and cleanup_fake.groups == {}
        and len(cleanup_leftover) == 1
        and cleanup_leftover[0]["owner_user_id"] == "sub-pm-2",
        f"exit={cleanup_code} groups={len(cleanup_fake.groups)}",
    )

    if failures:
        print(f"smoke self-check FAILED ({len(failures)} failures)")
        return 1
    print("smoke self-check PASS")
    return 0


# ---------------------------------------------------------------------------
# Live run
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
            f"(*.{ALLOWED_HOST_SUFFIX}); got scheme={parsed.scheme!r} "
            f"host={host!r} (use --allow-url for local testing only)"
        )
    return url.rstrip("/")


def validate_portal_url(url: str, *, allow_any: bool) -> str:
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if not parsed.scheme or not host:
        raise ConfigError("--portal-url is not a valid URL")
    if not allow_any and parsed.scheme != "https":
        raise ConfigError(
            "--portal-url must be an https URL (use --allow-url for local testing only)"
        )
    return url.rstrip("/")


def _resolve_identity_api_url(
    outputs: dict[str, Any], cli_value: str | None, *, allow_any: bool
) -> str:
    if cli_value:
        url = cli_value
    else:
        endpoint = _resolve_output_value(
            outputs, IDENTITY_ACCESS_STACK, "IdentityAccessApiUrl"
        )
        if not endpoint:
            raise ConfigError(
                "--api-url is required "
                f"({IDENTITY_ACCESS_STACK}.IdentityAccessApiUrl not found in "
                "outputs)"
            )
        url = endpoint.rstrip("/") + IDENTITY_ACCESS_BASE_PATH
    return validate_api_url(url, "--api-url", allow_any=allow_any)


def _resolve_pm_api_url(
    outputs: dict[str, Any], cli_value: str | None, *, allow_any: bool
) -> str:
    if cli_value:
        url = cli_value
    else:
        endpoint = _resolve_output_value(
            outputs, PROJECT_MANAGEMENT_STACK, "ApiEndpoint"
        )
        if not endpoint:
            raise ConfigError(
                "--project-management-url is required "
                f"({PROJECT_MANAGEMENT_STACK}.ApiEndpoint not found in outputs)"
            )
        url = endpoint.rstrip("/") + PM_BASE_PATH
    return validate_api_url(url, "--project-management-url", allow_any=allow_any)


def _resolve_portal_url(
    outputs: dict[str, Any], cli_value: str | None, *, allow_any: bool
) -> str:
    if cli_value:
        url = cli_value
    else:
        url = _resolve_output_value(outputs, WEB_HOSTING_STACK, "PortalUrl")
        if not url:
            raise ConfigError(
                "--portal-url is required "
                f"({WEB_HOSTING_STACK}.PortalUrl not found in outputs)"
            )
    return validate_portal_url(url, allow_any=allow_any)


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
            "check AWS credentials (aws login --profile aws-toolkit) and the "
            "dev seed"
        ) from exc


def _sign_in(*, username: str, secret_name: str, client_id: str, region: str) -> str:
    """Programmatic USER_PASSWORD_AUTH sign-in; the password is read from
    Secrets Manager at run time and never printed."""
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
            "check the seeded users or pass the token flags explicitly"
        ) from exc
    token = (response.get("AuthenticationResult") or {}).get("AccessToken")
    if not isinstance(token, str) or not token:
        raise ConfigError(f"sign-in for '{username}' returned no AccessToken")
    return token


def resolve_tokens(args: Any, outputs: dict[str, Any], region: str) -> dict[str, str]:
    identity = outputs.get(IDENTITY_STACK) or {}
    client_id = str(identity.get("UserPoolClientId", ""))
    values: dict[str, str] = {}
    for key in TOKEN_KEYS:
        cli_value = getattr(args, f"{key}_token", None)
        if cli_value:
            values[key] = cli_value
            continue
        if not client_id:
            raise ConfigError(
                f"missing token for {key} "
                f"({IDENTITY_STACK}.UserPoolClientId not found in outputs)"
            )
        username, secret_name = LIVE_USERS[key]
        values[key] = _sign_in(
            username=username,
            secret_name=secret_name,
            client_id=client_id,
            region=region,
        )
    return values


def run_live(args: Any) -> int:
    print_dev_rules()
    outputs = _load_outputs()
    allow_any = bool(args.allow_url)
    identity_access_url = _resolve_identity_api_url(
        outputs, args.api_url, allow_any=allow_any
    )
    project_management_url = _resolve_pm_api_url(
        outputs, args.project_management_url, allow_any=allow_any
    )
    portal_url = _resolve_portal_url(outputs, args.portal_url, allow_any=allow_any)
    tokens = resolve_tokens(args, outputs, REGION)
    api = LiveSmokeApi(
        identity_access_url=identity_access_url,
        project_management_url=project_management_url,
        portal_url=portal_url,
        region=REGION,
    )
    code = run_smoke(api, tokens)
    if code == 0:
        print("smoke checks PASS")
    return code


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Dev smoke gate for assign-projects-through-user-groups "
            "(assignment through user groups)"
        )
    )
    parser.add_argument(
        "--self-check",
        action="store_true",
        help="run every leg against an in-process fake API (no network, no AWS)",
    )
    parser.add_argument(
        "--api-url",
        default=None,
        help=(
            "identity-access API base URL including "
            f"{IDENTITY_ACCESS_BASE_PATH} (default: outputs "
            "IdentityAccessApiUrl + base path)"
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
        "--portal-url",
        default=None,
        help="hosted Project Portal URL (default: outputs PortalUrl)",
    )
    parser.add_argument("--admin-token", default=None, help="galaxy-admin access token")
    parser.add_argument("--pm1-token", default=None, help="pm-1 access token")
    parser.add_argument("--pm2-token", default=None, help="pm-2 access token")
    parser.add_argument(
        "--pm-noemail-token", default=None, help="pm-noemail access token"
    )
    parser.add_argument("--pm3-token", default=None, help="pm-3 access token")
    parser.add_argument("--ops-token", default=None, help="ops-1 access token")
    parser.add_argument(
        "--allow-url",
        action="store_true",
        help="allow non-us-east-2/non-https URLs for local testing only",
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

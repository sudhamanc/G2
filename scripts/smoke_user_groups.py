#!/usr/bin/env python3
"""Dev smoke gate for add-user-groups (task 7.1, SMOKE-FIX-1).

Covers every live leg of the change against the deployed dev environment and
the offline ``--self-check`` against an in-process fake API (no network, no
AWS):

1. ``galaxy-admin`` ``GET /userGroupAuthority`` -> 200 ``platformAdmin: true``
   (booleans only);
2. admin discovers the seeded customer-a and customer-b demo records (no order
   submission; no project created);
3. precondition: ``pm-3``, the seeded user without direct assignments, has no
   customer coverage — its collection is 200 empty and the customer-b record
   is 403 TMF ``Error``. Dev also keeps the PM demo seed's direct assignments
   for ``pm-1`` (customer-a, customer-b) and ``pm-2`` (customer-a, customer-b),
   so every coverage assertion in this smoke uses ``pm-3``; if the ``pm-3``
   precondition is false the run stops with a clear message and never deletes
   or edits assignments;
4. ``pm-3`` (neither admin nor group admin) probe returns
   ``{platformAdmin: false, groupAdmin: false}`` and its group list is 403;
5. group-admin designation gives no coverage: admin creates a second temporary
   group "Smoke PM-3 admin group" administered by ``pm-3`` covering
   ``customer-b`` with no members; ``pm-3``'s probe is ``groupAdmin: true``,
   its list names only that group and it still gets 403 on the customer-b
   record (and 200 empty collection); admin deletes that group (204) and
   ``pm-3`` is back to ``{false, false}`` with a 403 list;
6. admin ``POST /userGroup`` with an ``Idempotency-Key`` naming
   "Smoke Connectivity PMs", admin ``pm-1`` and covered customer ``customer-b``
   -> 201 + ``Location``;
7. admin ``POST /userGroupMember`` adding ``pm-2`` -> 201 + ``Location`` (no
   coverage assertions on ``pm-2``: its direct assignments stay as seeded);
8. ``pm-1`` ``GET /userGroupAuthority`` -> ``groupAdmin: true`` and
   ``GET /userGroup`` names only its administered group;
9. ``pm-1`` adds ``pm-3`` -> 201 + ``Location``; on the next request ``pm-3``
   reads the covered customer-b record (200) and sees only customer-b in its
   collection, while the customer-a record and the customer-a filter are
   refused 403 TMF ``Error`` with the correlation id echoed and no data or
   count headers;
10. ``pm-1`` ``PATCH /userGroup/{id}`` adding ``customer-a`` -> 403 TMF
    ``Error`` with a correlation id, and the group still covers ``customer-b``
    only with admins ``pm-1`` and members ``pm-2`` and ``pm-3``;
11. admin reads ``/role`` and ``/userRole`` for ``galaxy-pm`` and confirms the
    ``customerProjectManager`` role record exists;
12. opt-in only: ``--claim-project`` (off by default) discovers an unassigned
    ``customer-a`` project read-only through ``GET /customerProject`` and lets
    ``galaxy-pm`` claim it; no project is created, and without the flag no
    project is claimed;
13. admin ``DELETE /userGroup/{id}`` -> 204, the group is gone (404) and
    ``pm-3`` no longer covers ``customer-b`` on the next request (403 TMF
    ``Error`` on the record and an empty 200 collection).

The script always deletes the temporary groups it created in a ``finally``
block, also when a leg fails, and never touches other dev data (assignments or
groups it did not create).

The script never submits an order: no order submission happens, so no CPQ
simulator repoint is needed. If an order-submitting leg is ever added it MUST
point the CPQ simulator ``targetUrl`` at product ordering and restore the
prior value afterwards, as ``scripts/smoke_pm_assignment_and_checklists.py``
does.

The ``--self-check`` runs the same legs against an in-process fake API shaped
like dev (``pm-1`` and ``pm-2`` already hold direct coverage of customer-a and
customer-b; ``pm-3`` has none), prints the dev rules and the CPQ restore rule,
exercises negative controls (a 403 without a TMF ``Error`` body or without the
``X-Correlation-Id`` header fails the leg; a group-admin PATCH that changed
the covered customers fails the leg; a delete that does not revoke coverage
fails the leg; a covered ``pm-3`` precondition fails with a clear message; an
admin-designation-grants-coverage fake fails the not-a-member leg; failed
delete legs still leave the temporary groups deleted by cleanup), verifies the
503 policy outage fail-closed mapping locally (never forced in dev: the live
run checks ``GALAXY_POLICY_FORCE_FAIL`` is absent on the identity-access
Lambda) and runs the static check (no deploy/destroy call, no shell command,
no order submission).

Live dev operational rules: Lambda concurrency in dev is limited to 10 — run
one live suite at a time and never during a release; never run
``tests/integration/test_project_management_dev.py`` against dev; dev
teardown is human-only. This script never deploys or destroys anything.

Usage
-----
    python scripts/smoke_user_groups.py --self-check
    AWS_PROFILE=aws-toolkit .venv/bin/python scripts/smoke_user_groups.py \\
        --api-url https://<identity-access-api>/tmf-api/identityAccessManagement/v1 \\
        --project-management-url https://<pm-api>/tmf-api/projectManagement/v5 \\
        --admin-token "$ADMIN" --pm1-token "$PM1" --pm2-token "$PM2" \\
        --pm3-token "$PM3" --pm-token "$GALAXY_PM"
    # opt-in (off by default; claims a real dev project): add --claim-project

Tokens are optional; when omitted they are obtained by programmatic sign-in
(USER_PASSWORD_AUTH) of the seeded users, with passwords read from Secrets
Manager at run time and never printed. Defaults resolve from
``infra/cdk-outputs.dev.json``: the identity-access base URL from
``Galaxy-dev-IdentityAccess.IdentityAccessApiUrl`` and the project-management
base URL from ``Galaxy-dev-ProjectManagement.ApiEndpoint``. ``--allow-url``
allows non-us-east-2/non-https URLs for local testing only.

Exit codes: 0 = every check passed; 1 = a check failed; 2 = usage/config error.
"""

from __future__ import annotations

import argparse
import ast
import base64
import json
import os
import sys
import unicodedata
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

IDENTITY_ACCESS_BASE_PATH = "/tmf-api/identityAccessManagement/v1"
PM_BASE_PATH = "/tmf-api/projectManagement/v5"

API_IDENTITY = "identityAccess"
API_PM = "projectManagement"

SMOKE_GROUP_NAME = "Smoke Connectivity PMs"
PM3_ADMIN_GROUP_NAME = "Smoke PM-3 admin group"
COVERED_CUSTOMER = "customer-b"
UNCOVERED_CUSTOMER = "customer-a"
PM_ROLE_NAME = "customerProjectManager"

ADMIN_SECRET = "galaxy/dev/identity/admin-user-password"
PM_SECRET = "galaxy/dev/identity/pm-user-password"
FIXTURE_SECRET = "galaxy/dev/identity/fixture-{username}-password"

#: The seeded demo users the live smoke signs in as (programmatic
#: USER_PASSWORD_AUTH; passwords read from Secrets Manager at run time).
LIVE_USERS: dict[str, tuple[str, str]] = {
    "admin": ("galaxy-admin", ADMIN_SECRET),
    "pm1": ("pm-1", FIXTURE_SECRET.format(username="pm-1")),
    "pm2": ("pm-2", FIXTURE_SECRET.format(username="pm-2")),
    "pm3": ("pm-3", FIXTURE_SECRET.format(username="pm-3")),
    "pm": ("galaxy-pm", PM_SECRET),
}

POLICY_FORCE_FAIL_ENV = "GALAXY_POLICY_FORCE_FAIL"
IDENTITY_ACCESS_FUNCTION_CONSTRUCT = "IdentityAccessFunction"

TMF_ERROR_KEYS = frozenset(
    {"code", "reason", "message", "status", "referenceError", "@type"}
)
AUTHORITY_KEYS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "platformAdmin",
        "groupAdmin",
    }
)
GROUP_KEYS = frozenset(
    {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "name",
        "administrators",
        "members",
        "coveredCustomers",
        "createdAt",
        "updatedAt",
    }
)

DEV_RULES: tuple[str, ...] = (
    (
        "dev rules: Lambda concurrency in dev is limited to 10 — run live suites "
        "one at a time and never during a release."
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
#: command, never submit an order, and its docstring must record the live
#: flags, the dev rules and the CPQ restore rule.
REQUIRED_DOC_PHRASES = (
    "--self-check",
    "--api-url",
    "--project-management-url",
    "--admin-token",
    "--pm1-token",
    "--pm2-token",
    "--pm3-token",
    "--pm-token",
    "--allow-url",
    "--claim-project",
    "no order submission",
    "cpq simulator",
    "targeturl",
    "restore",
    "lambda concurrency in dev is limited to 10",
    "one live suite at a time",
    "never during a release",
    "tests/integration/test_project_management_dev.py",
    "secrets manager",
    "programmatic sign-in",
    "idempotency-key",
    "galaxy_policy_force_fail",
    "fail-closed",
    "503",
    "never deploys or destroys",
    "x-correlation-id",
    "negative controls",
    "dev rules",
    "pm-3",
    "temporary groups",
)
EXPECTED_CLI_FLAGS = frozenset(
    {
        "--self-check",
        "--api-url",
        "--project-management-url",
        "--admin-token",
        "--pm1-token",
        "--pm2-token",
        "--pm3-token",
        "--pm-token",
        "--allow-url",
        "--claim-project",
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


class SmokeError(Exception):
    """A smoke leg failed or a precondition is missing."""


class _SmokeStopped(Exception):
    """Internal: a precondition failed; stop the legs, the finally cleans up."""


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


def _decode_json(raw: bytes) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return raw.decode("utf-8", errors="replace")[:200]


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


def _target_group_from_body(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    group = body.get("group")
    if not isinstance(group, dict):
        return None
    group_id = group.get("id")
    if isinstance(group_id, str) and group_id:
        return group_id
    return None


def _resource_id(body: Any) -> str | None:
    if not isinstance(body, dict):
        return None
    value = body.get("id")
    return value if isinstance(value, str) and value else None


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
    forbidden: Iterable[str] = (),
) -> list[str]:
    """Every problem with a TMF ``Error`` refusal: status, keys, reason,
    correlation echo, no count headers and no leaked values."""
    problems: list[str] = []
    if response.status != expected_status:
        problems.append(f"status={response.status} expected={expected_status}")
    body = response.body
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
    for header in ("x-total-count", "x-result-count"):
        if header in response.headers:
            problems.append(f"count header present: {header}")
    if expected_correlation is not None:
        problems.extend(_correlation_problems(response, expected_correlation))
    else:
        if not response.headers.get("x-correlation-id", ""):
            problems.append("x-correlation-id header missing")
    text = json.dumps(body, default=str)
    for needle in forbidden:
        if isinstance(needle, str) and needle and needle in text:
            problems.append(f"refusal body contains forbidden value: {needle}")
    return problems


def outage_problems(response: HttpResponse, *, expected_correlation: str) -> list[str]:
    """The local fail-closed mapping for a policy outage: 503
    ``PolicyServiceUnavailable`` TMF ``Error`` with the correlation id echoed."""
    return tmf_error_problems(
        response,
        expected_status=503,
        expected_reason="PolicyServiceUnavailable",
        expected_correlation=expected_correlation,
    )


def authority_problems(
    response: HttpResponse,
    *,
    expected_correlation: str,
    platform_admin: bool,
    group_admin: bool | None = None,
) -> list[str]:
    """``GET /userGroupAuthority`` must be the singleton with two booleans and
    no group or user data."""
    problems: list[str] = []
    if response.status != 200:
        problems.append(f"status={response.status} expected=200")
    body = response.body
    if not isinstance(body, dict):
        problems.append("body is not a UserGroupAuthority object")
    else:
        extra = sorted(set(body) - AUTHORITY_KEYS)
        if extra:
            problems.append(f"non-authority keys present: {extra}")
        if body.get("id") != "authority":
            problems.append(f"id={body.get('id')!r} expected='authority'")
        href = body.get("href")
        if not isinstance(href, str) or not href.endswith("/userGroupAuthority"):
            problems.append(f"href={href!r}")
        if body.get("@type") != "UserGroupAuthority":
            problems.append(f"@type={body.get('@type')!r}")
        pa = body.get("platformAdmin")
        if not isinstance(pa, bool):
            problems.append(f"platformAdmin={pa!r} is not a boolean")
        elif pa is not platform_admin:
            problems.append(f"platformAdmin={pa!r} expected={platform_admin!r}")
        ga = body.get("groupAdmin")
        if not isinstance(ga, bool):
            problems.append(f"groupAdmin={ga!r} is not a boolean")
        elif group_admin is not None and ga is not group_admin:
            problems.append(f"groupAdmin={ga!r} expected={group_admin!r}")
    problems.extend(_correlation_problems(response, expected_correlation))
    return problems


def created_group_problems(
    response: HttpResponse,
    *,
    expected_correlation: str,
    group_name: str,
    admin_sub: str,
    customer_key: str,
) -> list[str]:
    """The admin create leg: 201 + ``Location`` and the created group body."""
    problems: list[str] = []
    if response.status != 201:
        problems.append(f"status={response.status} expected=201")
    location = response.headers.get("location", "")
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
            problems.append(f"administrators={admin_ids} expected={[admin_sub]}")
        if body.get("members") != []:
            problems.append(f"members={body.get('members')!r} expected=[]")
        customers = body.get("coveredCustomers")
        customer_ids = (
            [ref.get("id") for ref in customers if isinstance(ref, dict)]
            if isinstance(customers, list)
            else []
        )
        if customer_ids != [customer_key]:
            problems.append(
                f"coveredCustomers={customer_ids} expected={[customer_key]}"
            )
    if not location:
        problems.append("Location header missing")
    elif group_id is not None and not location.endswith(f"/userGroup/{group_id}"):
        problems.append(f"Location={location!r}")
    problems.extend(_correlation_problems(response, expected_correlation))
    return problems


def member_created_problems(
    response: HttpResponse,
    *,
    expected_correlation: str,
    group_id: str,
    user_sub: str,
) -> list[str]:
    """The membership add leg: 201 + ``Location`` + ``UserGroupMember``."""
    problems: list[str] = []
    if response.status != 201:
        problems.append(f"status={response.status} expected=201")
    location = response.headers.get("location", "")
    body = response.body
    if not isinstance(body, dict):
        problems.append("body is not a UserGroupMember object")
    else:
        member_id = _resource_id(body)
        if member_id is None:
            problems.append("body id missing")
        else:
            if not location.endswith(f"/userGroupMember/{member_id}"):
                problems.append(
                    f"Location={location!r} does not point at "
                    f"/userGroupMember/{member_id}"
                )
            href = body.get("href")
            if not isinstance(href, str) or not href.endswith(
                f"/userGroupMember/{member_id}"
            ):
                problems.append(f"href={href!r}")
        if body.get("@type") != "UserGroupMember":
            problems.append(f"@type={body.get('@type')!r}")
        group_ref = body.get("group")
        if not isinstance(group_ref, dict) or group_ref.get("id") != group_id:
            problems.append(f"group={group_ref!r} expected id={group_id!r}")
        user_ref = body.get("user")
        if not isinstance(user_ref, dict) or user_ref.get("id") != user_sub:
            problems.append(f"user={user_ref!r} expected id={user_sub!r}")
    if not location:
        problems.append("Location header missing")
    problems.extend(_correlation_problems(response, expected_correlation))
    return problems


def group_item_problems(
    response: HttpResponse,
    *,
    expected_correlation: str,
    group_id: str,
    group_name: str,
    admin_sub: str,
    customer_keys: Iterable[str],
    member_users: Iterable[str] | None = None,
) -> list[str]:
    """A group read-back: id/name, admins, covered customers and members."""
    expected_customers = list(customer_keys)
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
        admins = body.get("administrators")
        admin_ids = (
            [ref.get("id") for ref in admins if isinstance(ref, dict)]
            if isinstance(admins, list)
            else []
        )
        if admin_ids != [admin_sub]:
            problems.append(f"administrators={admin_ids} expected={[admin_sub]}")
        customers = body.get("coveredCustomers")
        customer_ids = (
            [ref.get("id") for ref in customers if isinstance(ref, dict)]
            if isinstance(customers, list)
            else []
        )
        if customer_ids != expected_customers:
            problems.append(
                f"coveredCustomers={customer_ids} expected={expected_customers}"
            )
        if member_users is not None:
            expected_members = sorted(member_users)
            members = body.get("members")
            users: list[Any] = []
            if isinstance(members, list):
                for member in members:
                    user = member.get("user") if isinstance(member, dict) else None
                    if isinstance(user, dict):
                        users.append(user.get("id"))
            if sorted(str(user) for user in users) != expected_members:
                problems.append(
                    f"members={sorted(str(user) for user in users)} "
                    f"expected={expected_members}"
                )
    problems.extend(_correlation_problems(response, expected_correlation))
    return problems


def group_admin_list_problems(
    response: HttpResponse,
    *,
    expected_correlation: str,
    group_id: str,
    group_name: str,
) -> list[str]:
    """The group-admin collection must name only the administered group."""
    problems: list[str] = []
    if response.status != 200:
        problems.append(f"status={response.status} expected=200")
    if not isinstance(response.body, list):
        problems.append("body is not a list")
        items: list[Any] = []
    else:
        items = response.body
    if response.headers.get("x-total-count") != "1":
        problems.append(
            f"X-Total-Count={response.headers.get('x-total-count', '')!r} expected='1'"
        )
    if response.headers.get("x-result-count") != str(len(items)):
        problems.append(
            f"X-Result-Count={response.headers.get('x-result-count', '')!r} "
            f"len={len(items)}"
        )
    if len(items) != 1:
        problems.append(f"items={len(items)} expected=1")
    for item in items:
        if not isinstance(item, dict):
            problems.append("item is not an object")
            continue
        extra = sorted(set(item) - GROUP_KEYS)
        if extra:
            problems.append(f"non-UserGroup keys present: {extra}")
        if item.get("id") != group_id:
            problems.append(f"item id={item.get('id')!r} expected={group_id!r}")
        if item.get("name") != group_name:
            problems.append(f"item name={item.get('name')!r} expected={group_name!r}")
    problems.extend(_correlation_problems(response, expected_correlation))
    return problems


def records_visible_problems(
    response: HttpResponse,
    *,
    expected_correlation: str,
    allowed_customers: Iterable[str],
) -> list[str]:
    """A customer-scoped demo collection: 200 and only allowed customers."""
    allowed = set(allowed_customers)
    problems: list[str] = []
    if response.status != 200:
        problems.append(f"status={response.status} expected=200")
    if not isinstance(response.body, list):
        problems.append("body is not a list")
        items: list[Any] = []
    else:
        items = response.body
    if response.headers.get("x-result-count") != str(len(items)):
        problems.append(
            f"X-Result-Count={response.headers.get('x-result-count', '')!r} "
            f"len={len(items)}"
        )
    if response.headers.get("x-total-count") != str(len(items)):
        problems.append(
            f"X-Total-Count={response.headers.get('x-total-count', '')!r} "
            f"len={len(items)}"
        )
    for item in items:
        if not isinstance(item, dict):
            problems.append("item is not an object")
            continue
        customer = item.get("customer")
        key = customer.get("id") if isinstance(customer, dict) else None
        if key not in allowed:
            problems.append(f"record {item.get('id')!r} exposes customer {key!r}")
    problems.extend(_correlation_problems(response, expected_correlation))
    return problems


def record_problems(
    response: HttpResponse,
    *,
    expected_correlation: str,
    record_id: str,
    customer_key: str,
) -> list[str]:
    problems: list[str] = []
    if response.status != 200:
        problems.append(f"status={response.status} expected=200")
    body = response.body
    if not isinstance(body, dict):
        problems.append("body is not a DemoCustomerRecord object")
    else:
        if body.get("id") != record_id:
            problems.append(f"id={body.get('id')!r} expected={record_id!r}")
        customer = body.get("customer")
        key = customer.get("id") if isinstance(customer, dict) else None
        if key != customer_key:
            problems.append(f"customer={key!r} expected={customer_key!r}")
    problems.extend(_correlation_problems(response, expected_correlation))
    return problems


def delete_problems(response: HttpResponse, *, expected_correlation: str) -> list[str]:
    problems: list[str] = []
    if response.status != 204:
        problems.append(f"status={response.status} expected=204")
    if response.body not in (None, ""):
        problems.append(f"body present on 204: {type(response.body).__name__}")
    problems.extend(_correlation_problems(response, expected_correlation))
    return problems


def claim_problems(
    response: HttpResponse, *, expected_correlation: str, owner_sub: str
) -> list[str]:
    problems: list[str] = []
    if response.status != 200:
        problems.append(f"status={response.status} expected=200")
    body = response.body
    if not isinstance(body, dict):
        problems.append("body is not a CustomerProject object")
    else:
        if _resource_id(body) is None:
            problems.append("project id missing")
        if body.get("ownerUserId") != owner_sub:
            problems.append(
                f"ownerUserId={body.get('ownerUserId')!r} expected={owner_sub!r}"
            )
    problems.extend(_correlation_problems(response, expected_correlation))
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
                "static: script submits no order (no CPQ simulator call, no order "
                "submission)"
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
                "static: docstring records the dev rules, the CPQ restore rule and "
                "the live flags"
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
# Identity-access Lambda environment check (never forces a failure in dev)
# ---------------------------------------------------------------------------


def _cdk_name_matches(stack_name: str, construct_name: str, function_name: str) -> bool:
    """Match a CDK-generated Lambda name tolerant of 64-character truncation."""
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
        if POLICY_FORCE_FAIL_ENV in env_map:
            problems.append(f"{POLICY_FORCE_FAIL_ENV} present on {name}")
    return problems


def policy_outage_status(
    functions_by_stack: dict[str, list[str]],
    environments: Iterable[tuple[str, dict[str, Any]]],
) -> tuple[bool, str]:
    if not functions_by_stack:
        return False, "no identity-access stack checked"
    missing = [label for label, names in functions_by_stack.items() if not names]
    if missing:
        return (
            False,
            "identity-access Lambda not found for: " + ", ".join(sorted(missing)),
        )
    problems = _function_env_problems(environments)
    if problems:
        return False, "; ".join(problems)
    names = sorted(name for names in functions_by_stack.values() for name in names)
    return (
        True,
        f"{POLICY_FORCE_FAIL_ENV} absent on: " + ", ".join(names),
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
        body: Any = None,
        idempotency_key: str | None = None,
        params: dict[str, Any] | None = None,
        correlation_id: str | None = None,
    ) -> HttpResponse: ...

    def actor_sub(self, token: str) -> str: ...

    def policy_outage_disabled(self) -> tuple[bool, str]: ...


# ---------------------------------------------------------------------------
# Fake API (self-check) — in-process, no network, no AWS
# ---------------------------------------------------------------------------


class FakeSmokeApi:
    """In-process fake of the identity-access user-group API, the seeded
    authority probe, the customer-scoped demo records, the role/userRole reads
    and the project-management list/claim endpoints. It enforces the spec
    semantics: admin allow; group-admin membership only on administered groups
    (contains); group-admin collection row-filtered; group-admin PATCH refused
    403 before load; every response echoes the request's correlation id; the
    policy outage maps to a 503 ``PolicyServiceUnavailable`` TMF ``Error``."""

    is_live = False
    allow_group_admin_patch = False
    delete_revokes = True

    def __init__(self) -> None:
        self.tokens: dict[str, dict[str, Any]] = {
            "tok-admin": {"sub": "sub-admin", "roles": {"admin"}},
            "tok-pm1": {"sub": "sub-pm-1", "roles": {"customerProjectManager"}},
            "tok-pm2": {"sub": "sub-pm-2", "roles": {"customerProjectManager"}},
            "tok-pm3": {"sub": "sub-pm-3", "roles": {"customerProjectManager"}},
            "tok-pm": {"sub": "sub-galaxy-pm", "roles": {"customerProjectManager"}},
        }
        self.users: dict[str, dict[str, str]] = {
            "sub-admin": {"email": "galaxy-admin@example.internal", "status": "active"},
            "sub-pm-1": {"email": "pm-1@example.internal", "status": "active"},
            "sub-pm-2": {"email": "pm-2@example.internal", "status": "active"},
            "sub-pm-3": {"email": "pm-3@example.internal", "status": "active"},
            "sub-galaxy-pm": {
                "email": "galaxy-pm@example.internal",
                "status": "active",
            },
        }
        #: The dev-shape direct assignments: the PM-assignment demo seed gives
        #: pm-1 customer-a and pm-2 customer-a + customer-b (plus pm-1
        #: customer-b in dev); galaxy-pm holds customer-a; pm-3 holds none.
        self.direct_customers: dict[str, list[str]] = {
            "sub-pm-1": [UNCOVERED_CUSTOMER, COVERED_CUSTOMER],
            "sub-pm-2": [UNCOVERED_CUSTOMER, COVERED_CUSTOMER],
            "sub-galaxy-pm": [UNCOVERED_CUSTOMER],
        }
        self.customers: dict[str, str] = {
            UNCOVERED_CUSTOMER: "Acme Cable (customer A)",
            COVERED_CUSTOMER: "Globex Networks (customer B)",
        }
        self.records: dict[str, dict[str, Any]] = {
            "rec-customer-a": {
                "id": "rec-customer-a",
                "customer": UNCOVERED_CUSTOMER,
                "title": "Acme Cable (customer A) demo record",
            },
            "rec-customer-b": {
                "id": "rec-customer-b",
                "customer": COVERED_CUSTOMER,
                "title": "Globex Networks (customer B) demo record",
            },
        }
        self.roles: list[dict[str, Any]] = [
            {"id": "role-admin", "name": "admin"},
            {"id": "role-pm", "name": PM_ROLE_NAME},
        ]
        self.user_roles: list[dict[str, str]] = [
            {"id": "ur-1", "user": "sub-galaxy-pm", "role": "role-pm"},
        ]
        self.groups: dict[str, dict[str, Any]] = {}
        self.idempotency: dict[
            tuple[str, str, str], tuple[int, Any, dict[str, str]]
        ] = {}
        self.projects: dict[str, dict[str, Any]] = {
            "proj-a-unassigned": {
                "id": "proj-a-unassigned",
                "name": "Smoke claim project",
                "customerExternalId": UNCOVERED_CUSTOMER,
                "state": "active",
                "source": "orderFeed",
                "ownerUserId": None,
                "executionReadiness": "pending",
                "createdDate": "2026-12-30T09:00:00Z",
                "lastUpdated": "2026-12-30T09:00:00Z",
            }
        }
        self.policy_outage = False
        self.policy_outage_detail = (
            f"{POLICY_FORCE_FAIL_ENV} absent on: "
            "Galaxy-dev-IdentityAccess-IdentityAccessFunction-AbCdEfGh"
        )

    # -- response / error helpers ---------------------------------------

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
        body: dict[str, Any] = {
            "code": str(status),
            "reason": reason,
            "status": str(status),
        }
        if message:
            body["message"] = message
        return self._response(status, body, correlation)

    @staticmethod
    def _is_admin(caller: dict[str, Any]) -> bool:
        return bool("admin" in caller["roles"])

    def _administered(self, sub: str) -> list[str]:
        return sorted(
            group_id
            for group_id, group in self.groups.items()
            if sub in group["admins"]
        )

    def _coverage(self, sub: str) -> set[str]:
        keys = set(self.direct_customers.get(sub, ()))
        for group in self.groups.values():
            if any(member["user"] == sub for member in group["members"]):
                keys |= set(group["customers"])
        return keys

    def _idem_get(
        self, handler: str, caller: dict[str, Any], key: str, correlation: str
    ) -> HttpResponse | None:
        stored = self.idempotency.get((handler, caller["sub"], key))
        if stored is None:
            return None
        status, body, headers = stored
        return self._response(status, body, correlation, extra_headers=headers)

    def _idem_put(
        self,
        handler: str,
        caller: dict[str, Any],
        key: str,
        status: int,
        body: Any,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.idempotency[(handler, caller["sub"], key)] = (
            status,
            body,
            dict(headers or {}),
        )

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

    def _member_resource(self, group_id: str, member: dict[str, Any]) -> dict[str, Any]:
        base = IDENTITY_ACCESS_BASE_PATH
        return {
            "id": member["id"],
            "href": f"{base}/userGroupMember/{member['id']}",
            "@type": "UserGroupMember",
            "group": {
                "id": group_id,
                "href": f"{base}/userGroup/{group_id}",
                "@type": "UserGroup",
            },
            "user": {
                "id": member["user"],
                "href": f"{base}/user/{member['user']}",
                "@type": "User",
            },
            "addedAt": member["added_at"],
        }

    def _record_resource(self, record: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": record["id"],
            "href": f"{IDENTITY_ACCESS_BASE_PATH}/demoCustomerRecord/{record['id']}",
            "@type": "DemoCustomerRecord",
            "customer": {"id": record["customer"]},
            "title": record["title"],
            "payload": {"customer": record["customer"], "sample": True},
            "createdAt": "2026-12-30T09:00:00Z",
        }

    def _project_resource(self, project: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": project["id"],
            "href": f"{PM_BASE_PATH}/customerProject/{project['id']}",
            "@type": "CustomerProject",
            "name": project["name"],
            "customerExternalId": project["customerExternalId"],
            "state": project["state"],
            "source": project["source"],
            "ownerUserId": project["ownerUserId"],
            "executionReadiness": project["executionReadiness"],
            "createdDate": project["createdDate"],
            "lastUpdated": project["lastUpdated"],
        }

    # -- transport -------------------------------------------------------

    def actor_sub(self, token: str) -> str:
        actor = self.tokens.get(token)
        if actor is None:
            raise SmokeError("unknown token")
        return str(actor["sub"])

    def policy_outage_disabled(self) -> tuple[bool, str]:
        return True, self.policy_outage_detail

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
        if self.policy_outage:
            return self._error(503, "PolicyServiceUnavailable", corr)
        actor = self.tokens.get(token or "")
        if actor is None:
            return self._error(401, "Unauthorized", corr)
        caller: dict[str, Any] = {
            "sub": actor["sub"],
            "roles": set(actor["roles"]),
        }
        parts = urllib.parse.urlsplit(path)
        segments = [seg for seg in parts.path.split("/") if seg]
        query = {
            str(key): str(value)
            for key, value in (params or {}).items()
            if value is not None
        }
        if api == API_IDENTITY:
            return self._identity(
                caller, method, segments, query, body, idempotency_key, corr
            )
        if api == API_PM:
            return self._project_management(
                caller, method, segments, query, body, idempotency_key, corr
            )
        return self._error(404, "NotFound", corr)

    def _identity(
        self,
        caller: dict[str, Any],
        method: str,
        segments: list[str],
        query: dict[str, str],
        body: Any,
        idempotency_key: str | None,
        corr: str,
    ) -> HttpResponse:
        base = IDENTITY_ACCESS_BASE_PATH
        if segments == ["userGroupAuthority"] and method == "GET":
            administered = self._administered(caller["sub"])
            return self._response(
                200,
                {
                    "id": "authority",
                    "href": f"{base}/userGroupAuthority",
                    "@type": "UserGroupAuthority",
                    "platformAdmin": self._is_admin(caller),
                    "groupAdmin": len(administered) > 0,
                },
                corr,
            )
        if segments == ["demoCustomerRecord"] and method == "GET":
            return self._list_records(caller, query, corr)
        if (
            len(segments) == 2
            and segments[0] == "demoCustomerRecord"
            and method == "GET"
        ):
            record = self.records.get(segments[1])
            if record is None:
                return self._error(404, "NotFound", corr)
            if self._is_admin(caller) or record["customer"] in self._coverage(
                caller["sub"]
            ):
                return self._response(200, self._record_resource(record), corr)
            return self._error(403, "Forbidden", corr)
        if segments == ["userGroup"] and method == "GET":
            return self._list_groups(caller, query, corr)
        if segments == ["userGroup"] and method == "POST":
            return self._create_group(caller, body, idempotency_key, corr)
        if (
            len(segments) == 2
            and segments[0] == "userGroup"
            and method in ("GET", "PATCH", "DELETE")
        ):
            group_id = segments[1]
            if method == "GET":
                return self._get_group(caller, group_id, corr)
            if method == "PATCH":
                return self._patch_group(caller, group_id, body, idempotency_key, corr)
            return self._delete_group(caller, group_id, idempotency_key, corr)
        if segments == ["userGroupMember"] and method == "POST":
            return self._create_member(caller, body, idempotency_key, corr)
        if segments == ["userRole"] and method == "GET":
            if not self._is_admin(caller):
                return self._error(403, "Forbidden", corr)
            user_filter = query.get("user")
            rows = [
                row
                for row in self.user_roles
                if user_filter is None or row["user"] == user_filter
            ]
            items = [
                {
                    "id": row["id"],
                    "href": f"{base}/userRole/{row['id']}",
                    "@type": "UserRole",
                    "user": {
                        "id": row["user"],
                        "href": f"{base}/user/{row['user']}",
                        "@type": "User",
                    },
                    "role": {
                        "id": row["role"],
                        "href": f"{base}/role/{row['role']}",
                        "@type": "Role",
                    },
                    "assignedAt": "2026-12-30T09:00:00Z",
                }
                for row in rows
            ]
            return self._response(
                200,
                items,
                corr,
                extra_headers={
                    "x-total-count": str(len(items)),
                    "x-result-count": str(len(items)),
                },
            )
        if segments == ["role"] and method == "GET":
            if not self._is_admin(caller):
                return self._error(403, "Forbidden", corr)
            items = [
                {
                    "id": role["id"],
                    "href": f"{base}/role/{role['id']}",
                    "@type": "Role",
                    "name": role["name"],
                    "isSystem": True,
                }
                for role in self.roles
            ]
            return self._response(
                200,
                items,
                corr,
                extra_headers={
                    "x-total-count": str(len(items)),
                    "x-result-count": str(len(items)),
                },
            )
        return self._error(404, "NotFound", corr)

    def _list_records(
        self, caller: dict[str, Any], query: dict[str, str], corr: str
    ) -> HttpResponse:
        admin = self._is_admin(caller)
        coverage = None if admin else self._coverage(caller["sub"])
        customer_filter = query.get("customer")
        if customer_filter is not None and not admin:
            assert coverage is not None
            if customer_filter not in coverage:
                return self._error(403, "Forbidden", corr)
        records = list(self.records.values())
        if admin:
            if customer_filter is not None:
                records = [r for r in records if r["customer"] == customer_filter]
        else:
            assert coverage is not None
            allowed = {customer_filter} if customer_filter is not None else coverage
            records = [r for r in records if r["customer"] in allowed]
        limit = int(query.get("limit", "50"))
        offset = int(query.get("offset", "0"))
        page = records[offset : offset + limit]
        return self._response(
            200,
            [self._record_resource(record) for record in page],
            corr,
            extra_headers={
                "x-total-count": str(len(records)),
                "x-result-count": str(len(page)),
            },
        )

    def _list_groups(
        self, caller: dict[str, Any], query: dict[str, str], corr: str
    ) -> HttpResponse:
        admin = self._is_admin(caller)
        administered = self._administered(caller["sub"])
        if not admin and not administered:
            return self._error(403, "Forbidden", corr)
        groups = sorted(self.groups.values(), key=lambda g: g["name_normalized"])
        if not admin:
            groups = [g for g in groups if g["id"] in administered]
        limit = int(query.get("limit", "50"))
        offset = int(query.get("offset", "0"))
        page = [self._group_resource(g) for g in groups[offset : offset + limit]]
        return self._response(
            200,
            page,
            corr,
            extra_headers={
                "x-total-count": str(len(groups)),
                "x-result-count": str(len(page)),
            },
        )

    def _create_group(
        self,
        caller: dict[str, Any],
        body: Any,
        idempotency_key: str | None,
        corr: str,
    ) -> HttpResponse:
        if not self._is_admin(caller):
            return self._error(403, "Forbidden", corr)
        if not idempotency_key:
            return self._error(400, "MissingIdempotencyKey", corr)
        replay = self._idem_get("userGroup", caller, idempotency_key, corr)
        if replay is not None:
            return replay
        payload = body if isinstance(body, dict) else {}
        name_raw = payload.get("name")
        if not isinstance(name_raw, str):
            return self._error(400, "InvalidInput", corr)
        name = name_raw.strip()
        if not name or len(name) > 200:
            return self._error(400, "InvalidInput", corr)
        admin_ids = _ref_ids(payload.get("administrators"))
        member_ids = _ref_ids(payload.get("members", []))
        customer_ids = _ref_ids(payload.get("coveredCustomers", []))
        if admin_ids is None or member_ids is None or customer_ids is None:
            return self._error(400, "InvalidInput", corr)
        if not admin_ids:
            return self._error(400, "InvalidInput", corr)
        if any(
            self.users.get(user_id, {}).get("status") != "active"
            for user_id in [*admin_ids, *member_ids]
        ):
            return self._error(400, "InvalidInput", corr)
        if any(customer not in self.customers for customer in customer_ids):
            return self._error(400, "InvalidInput", corr)
        normalized = unicodedata.normalize("NFKC", name).casefold()
        if any(
            group["name_normalized"] == normalized for group in self.groups.values()
        ):
            return self._error(409, "Conflict", corr)
        group_id = str(uuid.uuid4())
        now = _iso_now()
        self.groups[group_id] = {
            "id": group_id,
            "name": name,
            "name_normalized": normalized,
            "created_at": now,
            "updated_at": now,
            "admins": admin_ids,
            "members": [
                {"id": str(uuid.uuid4()), "user": user_id, "added_at": now}
                for user_id in member_ids
            ],
            "customers": customer_ids,
        }
        result = self._group_resource(self.groups[group_id])
        headers = {"Location": result["href"]}
        self._idem_put("userGroup", caller, idempotency_key, 201, result, headers)
        return self._response(201, result, corr, extra_headers=headers)

    def _get_group(
        self, caller: dict[str, Any], group_id: str, corr: str
    ) -> HttpResponse:
        if not self._is_admin(caller) and group_id not in self._administered(
            caller["sub"]
        ):
            return self._error(403, "Forbidden", corr)
        group = self.groups.get(group_id)
        if group is None:
            return self._error(404, "NotFound", corr)
        return self._response(200, self._group_resource(group), corr)

    def _patch_group(
        self,
        caller: dict[str, Any],
        group_id: str,
        body: Any,
        idempotency_key: str | None,
        corr: str,
    ) -> HttpResponse:
        if not self._is_admin(caller) and not (
            self.allow_group_admin_patch
            and group_id in self._administered(caller["sub"])
        ):
            return self._error(403, "Forbidden", corr)
        if not idempotency_key:
            return self._error(400, "MissingIdempotencyKey", corr)
        replay = self._idem_get("userGroup", caller, idempotency_key, corr)
        if replay is not None:
            return replay
        group = self.groups.get(group_id)
        if group is None:
            return self._error(404, "NotFound", corr)
        payload = body if isinstance(body, dict) else {}
        if "name" in payload:
            name_raw = payload["name"]
            if not isinstance(name_raw, str):
                return self._error(400, "InvalidInput", corr)
            name = name_raw.strip()
            if not name or len(name) > 200:
                return self._error(400, "InvalidInput", corr)
            normalized = unicodedata.normalize("NFKC", name).casefold()
            if any(
                other["id"] != group_id and other["name_normalized"] == normalized
                for other in self.groups.values()
            ):
                return self._error(409, "Conflict", corr)
            group["name"] = name
            group["name_normalized"] = normalized
        if "administrators" in payload:
            if payload["administrators"] is None:
                return self._error(400, "InvalidInput", corr)
            admin_ids = _ref_ids(payload["administrators"])
            if admin_ids is None:
                return self._error(400, "InvalidInput", corr)
            if not admin_ids:
                return self._error(409, "Conflict", corr)
            if any(
                self.users.get(user_id, {}).get("status") != "active"
                for user_id in admin_ids
            ):
                return self._error(400, "InvalidInput", corr)
            group["admins"] = admin_ids
        if "members" in payload:
            if payload["members"] is None:
                return self._error(400, "InvalidInput", corr)
            member_ids = _ref_ids(payload["members"])
            if member_ids is None:
                return self._error(400, "InvalidInput", corr)
            if any(
                self.users.get(user_id, {}).get("status") != "active"
                for user_id in member_ids
            ):
                return self._error(400, "InvalidInput", corr)
            existing = {member["user"]: member for member in group["members"]}
            group["members"] = [
                existing.get(
                    user_id,
                    {"id": str(uuid.uuid4()), "user": user_id, "added_at": _iso_now()},
                )
                for user_id in member_ids
            ]
        if "coveredCustomers" in payload:
            if payload["coveredCustomers"] is None:
                return self._error(400, "InvalidInput", corr)
            customer_ids = _ref_ids(payload["coveredCustomers"])
            if customer_ids is None:
                return self._error(400, "InvalidInput", corr)
            if any(customer not in self.customers for customer in customer_ids):
                return self._error(400, "InvalidInput", corr)
            group["customers"] = customer_ids
        if not group["admins"]:
            return self._error(409, "Conflict", corr)
        group["updated_at"] = _iso_now()
        result = self._group_resource(group)
        self._idem_put("userGroup", caller, idempotency_key, 200, result)
        return self._response(200, result, corr)

    def _delete_group(
        self,
        caller: dict[str, Any],
        group_id: str,
        idempotency_key: str | None,
        corr: str,
    ) -> HttpResponse:
        if not self._is_admin(caller):
            return self._error(403, "Forbidden", corr)
        if not idempotency_key:
            return self._error(400, "MissingIdempotencyKey", corr)
        replay = self._idem_get("userGroup", caller, idempotency_key, corr)
        if replay is not None:
            return replay
        if group_id not in self.groups:
            return self._error(404, "NotFound", corr)
        if self.delete_revokes:
            del self.groups[group_id]
        self._idem_put("userGroup", caller, idempotency_key, 204, None)
        return self._response(204, None, corr)

    def _create_member(
        self,
        caller: dict[str, Any],
        body: Any,
        idempotency_key: str | None,
        corr: str,
    ) -> HttpResponse:
        target_group = _target_group_from_body(body)
        administered = self._administered(caller["sub"])
        if not self._is_admin(caller) and (
            target_group is None or target_group not in administered
        ):
            return self._error(403, "Forbidden", corr)
        if not idempotency_key:
            return self._error(400, "MissingIdempotencyKey", corr)
        replay = self._idem_get("userGroupMember", caller, idempotency_key, corr)
        if replay is not None:
            return replay
        if (
            not isinstance(body, dict)
            or not isinstance(body.get("group"), dict)
            or not isinstance(body.get("user"), dict)
        ):
            return self._error(400, "InvalidInput", corr)
        group_id = body["group"].get("id")
        user_id = body["user"].get("id")
        if (
            not isinstance(group_id, str)
            or not group_id.strip()
            or not isinstance(user_id, str)
            or not user_id.strip()
        ):
            return self._error(400, "InvalidInput", corr)
        try:
            uuid.UUID(group_id)
        except ValueError:
            return self._error(400, "InvalidInput", corr)
        group = self.groups.get(group_id)
        if group is None:
            return self._error(404, "NotFound", corr)
        if self.users.get(user_id, {}).get("status") != "active":
            return self._error(400, "InvalidInput", corr)
        if any(member["user"] == user_id for member in group["members"]):
            return self._error(409, "Conflict", corr)
        member = {"id": str(uuid.uuid4()), "user": user_id, "added_at": _iso_now()}
        group["members"].append(member)
        group["updated_at"] = member["added_at"]
        result = self._member_resource(group_id, member)
        headers = {"Location": result["href"]}
        self._idem_put("userGroupMember", caller, idempotency_key, 201, result, headers)
        return self._response(201, result, corr, extra_headers=headers)

    def _project_management(
        self,
        caller: dict[str, Any],
        method: str,
        segments: list[str],
        query: dict[str, str],
        body: Any,
        idempotency_key: str | None,
        corr: str,
    ) -> HttpResponse:
        del body
        coverage = self._coverage(caller["sub"])
        if segments == ["customerProject"] and method == "GET":
            projects = [
                project
                for project in self.projects.values()
                if self._is_admin(caller) or project["customerExternalId"] in coverage
            ]
            limit = int(query.get("limit", "50"))
            offset = int(query.get("offset", "0"))
            page = projects[offset : offset + limit]
            return self._response(
                200,
                [self._project_resource(project) for project in page],
                corr,
                extra_headers={
                    "x-total-count": str(len(projects)),
                    "x-result-count": str(len(page)),
                },
            )
        if (
            len(segments) == 3
            and segments[0] == "customerProject"
            and segments[2] == "claim"
            and method == "POST"
        ):
            if not idempotency_key:
                return self._error(400, "MissingIdempotencyKey", corr)
            replay = self._idem_get("claim", caller, idempotency_key, corr)
            if replay is not None:
                return replay
            project = self.projects.get(segments[1])
            if project is None:
                return self._error(404, "NotFound", corr)
            if project["state"] != "active":
                return self._error(409, "ProjectClosed", corr)
            if project["ownerUserId"] is not None:
                return self._error(409, "AlreadyClaimed", corr)
            if project["customerExternalId"] not in coverage:
                return self._error(400, "InvalidTarget", corr)
            project["ownerUserId"] = caller["sub"]
            result = self._project_resource(project)
            self._idem_put("claim", caller, idempotency_key, 200, result)
            return self._response(200, result, corr)
        return self._error(404, "NotFound", corr)


class _NoRefusalCorrelationFake(FakeSmokeApi):
    """A 403 (and every error) without the echoed X-Correlation-Id header."""

    def _error(
        self,
        status: int,
        reason: str,
        correlation: str,
        message: str | None = None,
    ) -> HttpResponse:
        response = super()._error(status, reason, correlation, message)
        headers = {
            key: value
            for key, value in response.headers.items()
            if key != "x-correlation-id"
        }
        return HttpResponse(response.status, response.body, headers)


class _NonTmfErrorFake(FakeSmokeApi):
    """A 403 whose body is not a TMF Error object."""

    def _error(
        self,
        status: int,
        reason: str,
        correlation: str,
        message: str | None = None,
    ) -> HttpResponse:
        return HttpResponse(
            status,
            "Forbidden",
            {"content-type": "text/plain", "x-correlation-id": correlation},
        )


class _PermissivePatchFake(FakeSmokeApi):
    """A broken deployment where a group admin PATCH changes customers."""

    allow_group_admin_patch = True


class _NoRevokeFake(FakeSmokeApi):
    """A broken delete that returns 204 but leaves the group and coverage."""

    delete_revokes = False


class _Pm3CoveredFake(FakeSmokeApi):
    """A dev shape where pm-3 also holds a direct assignment.

    The precondition leg must fail with a clear message before any group is
    created rather than silently passing coverage assertions.
    """

    def __init__(self) -> None:
        super().__init__()
        self.direct_customers["sub-pm-3"] = [COVERED_CUSTOMER]


class _AdminCoverageFake(FakeSmokeApi):
    """A broken coverage rule where administering a group grants its customers."""

    def _coverage(self, sub: str) -> set[str]:
        keys = super()._coverage(sub)
        for group in self.groups.values():
            if sub in group["admins"]:
                keys |= set(group["customers"])
        return keys


class _DeleteFailsOnceFake(FakeSmokeApi):
    """A broken delete that answers 500 once per group and succeeds afterwards.

    The delete legs fail, the groups stay in place until the ``finally`` cleanup
    retries them, so the cleanup check proves the temporary groups are always
    removed.
    """

    def __init__(self) -> None:
        super().__init__()
        self.failed_delete_ids: set[str] = set()

    def _delete_group(
        self,
        caller: dict[str, Any],
        group_id: str,
        idempotency_key: str | None,
        corr: str,
    ) -> HttpResponse:
        if (
            self._is_admin(caller)
            and group_id in self.groups
            and group_id not in self.failed_delete_ids
        ):
            self.failed_delete_ids.add(group_id)
            return self._error(500, "InternalServerError", corr)
        return super()._delete_group(caller, group_id, idempotency_key, corr)


# ---------------------------------------------------------------------------
# Live API (HTTP)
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
    resolution and the identity-access Lambda environment check."""

    is_live = True

    def __init__(
        self,
        *,
        identity_access_url: str,
        project_management_url: str,
        region: str,
    ) -> None:
        self._bases = {
            API_IDENTITY: identity_access_url.rstrip("/"),
            API_PM: project_management_url.rstrip("/"),
        }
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
            headers["Content-Type"] = (
                "application/merge-patch+json"
                if method == "PATCH"
                else "application/json"
            )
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

        names: list[str] = []
        discovery = ""
        try:
            resources: list[Any] = []
            next_token: str | None = None
            while True:
                kwargs: dict[str, Any] = {"StackName": IDENTITY_ACCESS_STACK}
                if next_token:
                    kwargs["NextToken"] = next_token
                response = cfn.describe_stack_resources(**kwargs)
                resources.extend(response.get("StackResources", []))
                next_token = response.get("NextToken")
                if not next_token:
                    break
            names = _select_api_functions_from_stack_resources(
                IDENTITY_ACCESS_STACK,
                IDENTITY_ACCESS_FUNCTION_CONSTRUCT,
                resources,
            )
            discovery = "cloudformation" if names else "cloudformation-no-match"
        except ClientError as exc:
            discovery = f"cloudformation-failed({_error_code(exc)})"
        if not names:
            try:
                functions: list[Any] = []
                marker: str | None = None
                while True:
                    kwargs = {}
                    if marker:
                        kwargs["Marker"] = marker
                    page = lam.list_functions(**kwargs)
                    functions.extend(page.get("Functions", []))
                    marker = page.get("NextMarker")
                    if not marker:
                        break
                names = _select_api_functions_from_lambda_list(
                    IDENTITY_ACCESS_STACK,
                    IDENTITY_ACCESS_FUNCTION_CONSTRUCT,
                    functions,
                )
                if names:
                    discovery = "lambda-list"
            except ClientError as exc:
                return False, f"lambda list failed ({_error_code(exc)})"
        environments: list[tuple[str, dict[str, Any]]] = []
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
        ok, detail = policy_outage_status({"identity-access": names}, environments)
        if ok and discovery:
            detail += f" [discovered via {discovery}]"
        return ok, detail


# ---------------------------------------------------------------------------
# Smoke legs
# ---------------------------------------------------------------------------


def print_dev_rules() -> None:
    for line in DEV_RULES:
        print(line)
    print(CPQ_RESTORE_RULE)


def _join(problems: list[str]) -> str:
    return "ok" if not problems else "; ".join(problems)


def _cleanup_groups(
    api: SmokeApi, admin_token: str, group_ids: Iterable[str]
) -> list[str]:
    """Delete every temporary group this run created, also after a failed leg.

    A ``404 NotFound`` TMF ``Error`` is accepted (a leg already deleted the
    group); any other non-204 response is reported as a cleanup failure.
    """
    problems: list[str] = []
    for group_id in group_ids:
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
            continue
        if response.status == 404:
            error_problems = tmf_error_problems(
                response,
                expected_status=404,
                expected_reason="NotFound",
                expected_correlation=corr,
            )
            if error_problems:
                problems.append(
                    f"cleanup delete group {group_id} 404 malformed: "
                    + "; ".join(error_problems)
                )
            continue
        problems.append(f"cleanup delete group {group_id} status={response.status}")
    return problems


def run_smoke(
    api: SmokeApi,
    tokens: dict[str, str],
    *,
    claim_project: bool = False,
    emit: Callable[[str], None] = print,
) -> int:
    """Run every smoke leg; return 0 on all-green, 1 otherwise."""
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        emit(f"{'PASS' if ok else 'FAIL'}  {name}" + (f" — {detail}" if detail else ""))
        if not ok:
            failures.append(name)

    for name, ok, detail in static_source_checks():
        check(name, ok, detail)

    outage_ok, outage_detail = api.policy_outage_disabled()
    check(
        "dev: GALAXY_POLICY_FORCE_FAIL is absent on the identity-access Lambda "
        "(503 fail-closed never forced in dev)",
        outage_ok,
        outage_detail,
    )

    for key in ("admin", "pm1", "pm2", "pm3", "pm"):
        if not tokens.get(key):
            raise SmokeError(f"missing token for {key}")
    admin = tokens["admin"]
    pm1 = tokens["pm1"]
    pm2 = tokens["pm2"]
    pm3 = tokens["pm3"]
    pm = tokens["pm"]

    pm1_sub = api.actor_sub(pm1)
    pm2_sub = api.actor_sub(pm2)
    pm3_sub = api.actor_sub(pm3)
    pm_sub = api.actor_sub(pm)

    created_group_ids: list[str] = []
    try:
        # 1. admin authority probe --------------------------------------
        corr = _new_correlation()
        probe = api.request(
            API_IDENTITY,
            "GET",
            "/userGroupAuthority",
            token=admin,
            correlation_id=corr,
        )
        problems = authority_problems(
            probe, expected_correlation=corr, platform_admin=True
        )
        check(
            "admin authority probe: GET /userGroupAuthority returns 200 with "
            "platformAdmin true and booleans only",
            not problems,
            _join(problems),
        )

        # 2. seeded demo records discovery ------------------------------
        corr = _new_correlation()
        records = api.request(
            API_IDENTITY,
            "GET",
            "/demoCustomerRecord",
            token=admin,
            params={"limit": 200},
            correlation_id=corr,
        )
        discovery_problems: list[str] = []
        record_a: str | None = None
        record_b: str | None = None
        if records.status != 200 or not isinstance(records.body, list):
            discovery_problems.append(f"status={records.status}")
        else:
            for item in records.body:
                if not isinstance(item, dict):
                    continue
                customer = item.get("customer")
                key = customer.get("id") if isinstance(customer, dict) else None
                record_id = item.get("id")
                if not isinstance(record_id, str) or not record_id:
                    continue
                if key == UNCOVERED_CUSTOMER and record_a is None:
                    record_a = record_id
                if key == COVERED_CUSTOMER and record_b is None:
                    record_b = record_id
            if record_a is None:
                discovery_problems.append("no customer-a demo record")
            if record_b is None:
                discovery_problems.append("no customer-b demo record")
        check(
            "seeded demo records discovery: admin reads a customer-a and a "
            "customer-b demoCustomerRecord",
            not discovery_problems,
            _join(discovery_problems)
            if discovery_problems
            else f"customer-a={record_a} customer-b={record_b}",
        )
        if record_a is None or record_b is None:
            check(
                "smoke run completed without error",
                False,
                "seeded demo records missing; remaining legs skipped",
            )
            raise _SmokeStopped

        # 3. pm-3 precondition: no direct customer coverage -------------
        # Dev keeps the PM demo seed's direct assignments for pm-1 and pm-2
        # (customer-a and customer-b), so every coverage assertion in this
        # smoke uses pm-3, the seeded user without assignments.
        corr = _new_correlation()
        pm3_empty = api.request(
            API_IDENTITY,
            "GET",
            "/demoCustomerRecord",
            token=pm3,
            params={"limit": 200},
            correlation_id=corr,
        )
        precondition_problems = records_visible_problems(
            pm3_empty, expected_correlation=corr, allowed_customers=set()
        )
        corr = _new_correlation()
        pm3_blocked = api.request(
            API_IDENTITY,
            "GET",
            f"/demoCustomerRecord/{record_b}",
            token=pm3,
            correlation_id=corr,
        )
        precondition_problems += tmf_error_problems(
            pm3_blocked,
            expected_status=403,
            expected_reason="Forbidden",
            expected_correlation=corr,
            forbidden=(record_b,),
        )
        check(
            "pm-3 precondition: pm-3 has no direct customer coverage (empty "
            "collection and 403 TMF Error on the customer-b record)",
            not precondition_problems,
            "ok"
            if not precondition_problems
            else (
                "pm-3 precondition failed: pm-3 has direct customer coverage or "
                "a legacy group membership; stop and inspect "
                "identity_customer_assignment (this smoke never deletes "
                "assignments): " + _join(precondition_problems)
            ),
        )
        if precondition_problems:
            check(
                "smoke run completed without error",
                False,
                "pm-3 precondition false; remaining legs skipped",
            )
            raise _SmokeStopped

        # 4. pm-3 has neither authority --------------------------------
        corr = _new_correlation()
        pm3_probe = api.request(
            API_IDENTITY,
            "GET",
            "/userGroupAuthority",
            token=pm3,
            correlation_id=corr,
        )
        problems = authority_problems(
            pm3_probe,
            expected_correlation=corr,
            platform_admin=False,
            group_admin=False,
        )
        corr = _new_correlation()
        pm3_list = api.request(
            API_IDENTITY,
            "GET",
            "/userGroup",
            token=pm3,
            params={"limit": 50},
            correlation_id=corr,
        )
        problems += tmf_error_problems(
            pm3_list,
            expected_status=403,
            expected_reason="Forbidden",
            expected_correlation=corr,
            forbidden=(SMOKE_GROUP_NAME, PM3_ADMIN_GROUP_NAME),
        )
        check(
            "caller with neither authority: pm-3 probe is 200 with "
            "platformAdmin false and groupAdmin false, and its group list is "
            "refused 403 TMF Error",
            not problems,
            _join(problems),
        )

        # 5. group-admin designation gives no coverage ------------------
        # A second temporary group administered by pm-3 covers customer-b with
        # no members: pm-3 must still be refused the customer-b record.
        corr = _new_correlation()
        idem = _new_idem("pm3-group-create")
        pm3_group_body = {
            "name": PM3_ADMIN_GROUP_NAME,
            "administrators": [{"id": pm3_sub}],
            "members": [],
            "coveredCustomers": [{"id": COVERED_CUSTOMER}],
        }
        pm3_group_created = api.request(
            API_IDENTITY,
            "POST",
            "/userGroup",
            token=admin,
            body=pm3_group_body,
            idempotency_key=idem,
            correlation_id=corr,
        )
        pm3_group_problems = created_group_problems(
            pm3_group_created,
            expected_correlation=corr,
            group_name=PM3_ADMIN_GROUP_NAME,
            admin_sub=pm3_sub,
            customer_key=COVERED_CUSTOMER,
        )
        pm3_group_id = _resource_id(pm3_group_created.body)
        if pm3_group_id is not None:
            created_group_ids.append(pm3_group_id)
        check(
            "admin creates the temporary group 'Smoke PM-3 admin group' "
            "administered by pm-3 with no members and covered customer "
            "customer-b (201 + Location)",
            not pm3_group_problems and pm3_group_id is not None,
            _join(pm3_group_problems)
            if pm3_group_problems
            else f"group={pm3_group_id}",
        )
        if pm3_group_id is not None:
            corr = _new_correlation()
            pm3_admin_probe = api.request(
                API_IDENTITY,
                "GET",
                "/userGroupAuthority",
                token=pm3,
                correlation_id=corr,
            )
            problems = authority_problems(
                pm3_admin_probe,
                expected_correlation=corr,
                platform_admin=False,
                group_admin=True,
            )
            corr = _new_correlation()
            pm3_admin_list = api.request(
                API_IDENTITY,
                "GET",
                "/userGroup",
                token=pm3,
                params={"limit": 50},
                correlation_id=corr,
            )
            problems += group_admin_list_problems(
                pm3_admin_list,
                expected_correlation=corr,
                group_id=pm3_group_id,
                group_name=PM3_ADMIN_GROUP_NAME,
            )
            check(
                "group admin pm-3 probe: platformAdmin false, groupAdmin true, "
                "and its group list names only the administered temporary group",
                not problems,
                _join(problems),
            )
            corr = _new_correlation()
            pm3_admin_record = api.request(
                API_IDENTITY,
                "GET",
                f"/demoCustomerRecord/{record_b}",
                token=pm3,
                correlation_id=corr,
            )
            problems = tmf_error_problems(
                pm3_admin_record,
                expected_status=403,
                expected_reason="Forbidden",
                expected_correlation=corr,
                forbidden=(record_b,),
            )
            corr = _new_correlation()
            pm3_admin_collection = api.request(
                API_IDENTITY,
                "GET",
                "/demoCustomerRecord",
                token=pm3,
                params={"limit": 200},
                correlation_id=corr,
            )
            problems += records_visible_problems(
                pm3_admin_collection,
                expected_correlation=corr,
                allowed_customers=set(),
            )
            check(
                "group admin pm-3 is not a member: the customer-b record read is "
                "refused 403 TMF Error and its collection is empty (admin "
                "designation gives no coverage)",
                not problems,
                _join(problems),
            )
            corr = _new_correlation()
            idem = _new_idem("pm3-group-delete")
            pm3_group_deleted = api.request(
                API_IDENTITY,
                "DELETE",
                f"/userGroup/{pm3_group_id}",
                token=admin,
                idempotency_key=idem,
                correlation_id=corr,
            )
            problems = delete_problems(pm3_group_deleted, expected_correlation=corr)
            check(
                "admin deletes the temporary pm-3-administered group (204, no body)",
                not problems,
                _join(problems),
            )
            corr = _new_correlation()
            pm3_after_group = api.request(
                API_IDENTITY,
                "GET",
                "/userGroupAuthority",
                token=pm3,
                correlation_id=corr,
            )
            problems = authority_problems(
                pm3_after_group,
                expected_correlation=corr,
                platform_admin=False,
                group_admin=False,
            )
            corr = _new_correlation()
            pm3_after_list = api.request(
                API_IDENTITY,
                "GET",
                "/userGroup",
                token=pm3,
                params={"limit": 50},
                correlation_id=corr,
            )
            problems += tmf_error_problems(
                pm3_after_list,
                expected_status=403,
                expected_reason="Forbidden",
                expected_correlation=corr,
                forbidden=(pm3_group_id, PM3_ADMIN_GROUP_NAME),
            )
            check(
                "after the temporary group is deleted pm-3 has neither "
                "authority again (probe false/false and group list 403 TMF "
                "Error)",
                not problems,
                _join(problems),
            )
        else:
            check(
                "group admin pm-3 is not a member: the customer-b record read is "
                "refused 403 TMF Error and its collection is empty (admin "
                "designation gives no coverage)",
                False,
                "temporary group creation failed; pm-3 group-admin legs skipped",
            )

        # 6. admin creates the main user group --------------------------
        corr = _new_correlation()
        idem = _new_idem("group-create")
        create_body = {
            "name": SMOKE_GROUP_NAME,
            "administrators": [{"id": pm1_sub}],
            "members": [],
            "coveredCustomers": [{"id": COVERED_CUSTOMER}],
        }
        created = api.request(
            API_IDENTITY,
            "POST",
            "/userGroup",
            token=admin,
            body=create_body,
            idempotency_key=idem,
            correlation_id=corr,
        )
        create_problems = created_group_problems(
            created,
            expected_correlation=corr,
            group_name=SMOKE_GROUP_NAME,
            admin_sub=pm1_sub,
            customer_key=COVERED_CUSTOMER,
        )
        group_id = _resource_id(created.body)
        if group_id is not None:
            created_group_ids.append(group_id)
        check(
            "admin creates the user group 'Smoke Connectivity PMs' with admin "
            "pm-1 and covered customer customer-b (201 + Location)",
            not create_problems and group_id is not None,
            _join(create_problems) if create_problems else f"group={group_id}",
        )
        if group_id is None:
            check(
                "smoke run completed without error",
                False,
                "group creation failed; remaining legs skipped",
            )
            raise _SmokeStopped

        # 7. admin adds pm-2 (membership only; no coverage assertions on pm-2)
        corr = _new_correlation()
        idem = _new_idem("member-add-pm2")
        added = api.request(
            API_IDENTITY,
            "POST",
            "/userGroupMember",
            token=admin,
            body={"group": {"id": group_id}, "user": {"id": pm2_sub}},
            idempotency_key=idem,
            correlation_id=corr,
        )
        problems = member_created_problems(
            added, expected_correlation=corr, group_id=group_id, user_sub=pm2_sub
        )
        check(
            "admin adds pm-2 as a member (201 + Location)",
            not problems,
            _join(problems),
        )

        # 8. group admin pm-1 probe and list ----------------------------
        corr = _new_correlation()
        pm1_probe = api.request(
            API_IDENTITY,
            "GET",
            "/userGroupAuthority",
            token=pm1,
            correlation_id=corr,
        )
        problems = authority_problems(
            pm1_probe,
            expected_correlation=corr,
            platform_admin=False,
            group_admin=True,
        )
        check(
            "group admin pm-1 authority probe: platformAdmin false, groupAdmin true",
            not problems,
            _join(problems),
        )
        corr = _new_correlation()
        pm1_list = api.request(
            API_IDENTITY,
            "GET",
            "/userGroup",
            token=pm1,
            params={"limit": 50},
            correlation_id=corr,
        )
        problems = group_admin_list_problems(
            pm1_list,
            expected_correlation=corr,
            group_id=group_id,
            group_name=SMOKE_GROUP_NAME,
        )
        check(
            "group admin pm-1 lists only its administered group",
            not problems,
            _join(problems),
        )

        # 9. pm-1 adds pm-3; pm-3 covers customer-b on the next request --
        corr = _new_correlation()
        idem = _new_idem("member-add-pm3")
        added = api.request(
            API_IDENTITY,
            "POST",
            "/userGroupMember",
            token=pm1,
            body={"group": {"id": group_id}, "user": {"id": pm3_sub}},
            idempotency_key=idem,
            correlation_id=corr,
        )
        problems = member_created_problems(
            added, expected_correlation=corr, group_id=group_id, user_sub=pm3_sub
        )
        check(
            "group admin pm-1 adds pm-3 as a member (201 + Location)",
            not problems,
            _join(problems),
        )

        corr = _new_correlation()
        pm3_record = api.request(
            API_IDENTITY,
            "GET",
            f"/demoCustomerRecord/{record_b}",
            token=pm3,
            correlation_id=corr,
        )
        covered_problems = record_problems(
            pm3_record,
            expected_correlation=corr,
            record_id=record_b,
            customer_key=COVERED_CUSTOMER,
        )
        corr = _new_correlation()
        pm3_collection = api.request(
            API_IDENTITY,
            "GET",
            "/demoCustomerRecord",
            token=pm3,
            params={"limit": 200},
            correlation_id=corr,
        )
        covered_problems += records_visible_problems(
            pm3_collection,
            expected_correlation=corr,
            allowed_customers={COVERED_CUSTOMER},
        )
        check(
            "next request: pm-3 reads the covered customer-b record and sees "
            "only customer-b in its collection",
            not covered_problems,
            _join(covered_problems),
        )

        corr = _new_correlation()
        pm3_a = api.request(
            API_IDENTITY,
            "GET",
            f"/demoCustomerRecord/{record_a}",
            token=pm3,
            correlation_id=corr,
        )
        problems = tmf_error_problems(
            pm3_a,
            expected_status=403,
            expected_reason="Forbidden",
            expected_correlation=corr,
            forbidden=(record_a,),
        )
        check(
            "next request: the pm-3 customer-a record read is refused 403 TMF "
            "Error with correlation id and no data",
            not problems,
            _join(problems),
        )

        corr = _new_correlation()
        pm3_filter = api.request(
            API_IDENTITY,
            "GET",
            "/demoCustomerRecord",
            token=pm3,
            params={"customer": UNCOVERED_CUSTOMER, "limit": 50},
            correlation_id=corr,
        )
        problems = tmf_error_problems(
            pm3_filter,
            expected_status=403,
            expected_reason="Forbidden",
            expected_correlation=corr,
            forbidden=(UNCOVERED_CUSTOMER, record_a),
        )
        check(
            "next request: the pm-3 collection filtered to customer-a is "
            "refused 403 TMF Error",
            not problems,
            _join(problems),
        )

        # 10. group admin pm-1 cannot change covered customers -----------
        corr = _new_correlation()
        idem = _new_idem("group-patch-ga")
        patch = api.request(
            API_IDENTITY,
            "PATCH",
            f"/userGroup/{group_id}",
            token=pm1,
            body={"coveredCustomers": [{"id": UNCOVERED_CUSTOMER}]},
            idempotency_key=idem,
            correlation_id=corr,
        )
        problems = tmf_error_problems(
            patch,
            expected_status=403,
            expected_reason="Forbidden",
            expected_correlation=corr,
            forbidden=(UNCOVERED_CUSTOMER,),
        )
        check(
            "group admin pm-1 PATCH adding customer-a is refused 403 TMF Error "
            "with correlation id",
            not problems,
            _join(problems),
        )
        corr = _new_correlation()
        after = api.request(
            API_IDENTITY,
            "GET",
            f"/userGroup/{group_id}",
            token=admin,
            correlation_id=corr,
        )
        problems = group_item_problems(
            after,
            expected_correlation=corr,
            group_id=group_id,
            group_name=SMOKE_GROUP_NAME,
            admin_sub=pm1_sub,
            customer_keys=[COVERED_CUSTOMER],
            member_users={pm2_sub, pm3_sub},
        )
        check(
            "after the refused PATCH the group still covers customer-b only",
            not problems,
            _join(problems),
        )

        # 11. galaxy-pm holds the customerProjectManager role record -----
        corr = _new_correlation()
        roles = api.request(
            API_IDENTITY,
            "GET",
            "/role",
            token=admin,
            params={"limit": 50},
            correlation_id=corr,
        )
        corr = _new_correlation()
        user_roles = api.request(
            API_IDENTITY,
            "GET",
            "/userRole",
            token=admin,
            params={"user": pm_sub, "limit": 50},
            correlation_id=corr,
        )
        role_problems: list[str] = []
        role_id: str | None = None
        if roles.status != 200 or not isinstance(roles.body, list):
            role_problems.append(f"role list status={roles.status}")
        else:
            for role in roles.body:
                if isinstance(role, dict) and role.get("name") == PM_ROLE_NAME:
                    candidate = role.get("id")
                    if isinstance(candidate, str) and candidate:
                        role_id = candidate
            if role_id is None:
                role_problems.append(f"{PM_ROLE_NAME} role record not found")
        if user_roles.status != 200 or not isinstance(user_roles.body, list):
            role_problems.append(f"userRole list status={user_roles.status}")
        elif role_id is not None:
            holds = any(
                isinstance(assignment, dict)
                and isinstance(assignment.get("role"), dict)
                and assignment["role"].get("id") == role_id
                and isinstance(assignment.get("user"), dict)
                and assignment["user"].get("id") == pm_sub
                for assignment in user_roles.body
            )
            if not holds:
                role_problems.append(
                    "galaxy-pm does not hold the customerProjectManager role record"
                )
        check(
            "galaxy-pm holds the customerProjectManager role record",
            not role_problems,
            _join(role_problems) if role_problems else f"role={role_id}",
        )

        # 12. opt-in claim leg (--claim-project, off by default) ---------
        claim_leg_name = (
            "galaxy-pm claims an unassigned customer-a project when "
            "--claim-project is set (opt-in; off by default)"
        )
        if not claim_project:
            check(
                claim_leg_name,
                True,
                "skipped: opt-in --claim-project is off; no project claimed",
            )
        else:
            corr = _new_correlation()
            projects = api.request(
                API_PM,
                "GET",
                "/customerProject",
                token=pm,
                params={"limit": 100},
                correlation_id=corr,
            )
            if projects.status != 200 or not isinstance(projects.body, list):
                check(claim_leg_name, False, f"project list status={projects.status}")
            else:
                candidate: str | None = None
                for project in projects.body:
                    if not isinstance(project, dict):
                        continue
                    project_id = project.get("id")
                    if (
                        isinstance(project_id, str)
                        and project_id
                        and project.get("customerExternalId") == UNCOVERED_CUSTOMER
                        and project.get("state") == "active"
                        and project.get("ownerUserId") is None
                    ):
                        candidate = project_id
                        break
                if candidate is None:
                    check(
                        claim_leg_name,
                        True,
                        "skipped: no unassigned active customer-a project "
                        "discoverable; no project created",
                    )
                else:
                    corr = _new_correlation()
                    idem = _new_idem("claim")
                    claim = api.request(
                        API_PM,
                        "POST",
                        f"/customerProject/{candidate}/claim",
                        token=pm,
                        idempotency_key=idem,
                        correlation_id=corr,
                    )
                    problems = claim_problems(
                        claim, expected_correlation=corr, owner_sub=pm_sub
                    )
                    check(
                        claim_leg_name,
                        not problems,
                        f"project={candidate} {_join(problems)}",
                    )

        # 13. admin deletes the main group; pm-3 coverage is revoked -----
        corr = _new_correlation()
        idem = _new_idem("group-delete")
        deleted = api.request(
            API_IDENTITY,
            "DELETE",
            f"/userGroup/{group_id}",
            token=admin,
            idempotency_key=idem,
            correlation_id=corr,
        )
        problems = delete_problems(deleted, expected_correlation=corr)
        check(
            "admin deletes the user group (204, no body)",
            not problems,
            _join(problems),
        )
        corr = _new_correlation()
        gone = api.request(
            API_IDENTITY,
            "GET",
            f"/userGroup/{group_id}",
            token=admin,
            correlation_id=corr,
        )
        gone_problems = tmf_error_problems(
            gone,
            expected_status=404,
            expected_reason="NotFound",
            expected_correlation=corr,
            forbidden=(SMOKE_GROUP_NAME,),
        )
        corr = _new_correlation()
        admin_list = api.request(
            API_IDENTITY,
            "GET",
            "/userGroup",
            token=admin,
            params={"limit": 50},
            correlation_id=corr,
        )
        if admin_list.status != 200 or not isinstance(admin_list.body, list):
            gone_problems.append(f"admin group list status={admin_list.status}")
        else:
            listed_ids = [
                item.get("id") for item in admin_list.body if isinstance(item, dict)
            ]
            if group_id in listed_ids:
                gone_problems.append("deleted group still appears in the group list")
        check(
            "after delete: the group is gone (admin GET 404 TMF Error and absent "
            "from the list)",
            not gone_problems,
            _join(gone_problems),
        )
        corr = _new_correlation()
        pm3_after = api.request(
            API_IDENTITY,
            "GET",
            f"/demoCustomerRecord/{record_b}",
            token=pm3,
            correlation_id=corr,
        )
        revoked = tmf_error_problems(
            pm3_after,
            expected_status=403,
            expected_reason="Forbidden",
            expected_correlation=corr,
            forbidden=(record_b,),
        )
        corr = _new_correlation()
        pm3_after_collection = api.request(
            API_IDENTITY,
            "GET",
            "/demoCustomerRecord",
            token=pm3,
            params={"limit": 200},
            correlation_id=corr,
        )
        revoked += records_visible_problems(
            pm3_after_collection,
            expected_correlation=corr,
            allowed_customers=set(),
        )
        check(
            "after delete: pm-3 no longer covers customer-b (403 TMF Error on "
            "the record and an empty 200 collection on the next request)",
            not revoked,
            _join(revoked),
        )
    except _SmokeStopped:
        pass
    finally:
        if created_group_ids:
            try:
                cleanup_problems = _cleanup_groups(api, admin, created_group_ids)
            except SmokeError as exc:
                cleanup_problems = [f"cleanup request failed ({exc})"]
            check(
                "cleanup: every temporary smoke group was deleted (also after a "
                "failed leg)",
                not cleanup_problems,
                _join(cleanup_problems)
                if cleanup_problems
                else f"groups={len(created_group_ids)}",
            )

    if failures:
        emit(f"smoke run FAILED ({len(failures)} failures)")
        return 1
    return 0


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
                f"({IDENTITY_ACCESS_STACK}.IdentityAccessApiUrl not found in outputs)"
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
    for key, cli_value in (
        ("admin", args.admin_token),
        ("pm1", args.pm1_token),
        ("pm2", args.pm2_token),
        ("pm3", args.pm3_token),
        ("pm", args.pm_token),
    ):
        if cli_value:
            values[key] = cli_value
            continue
        if not client_id:
            raise ConfigError(
                f"{IDENTITY_STACK}.UserPoolClientId missing — pass --{key}-token "
                "or deploy the Identity stack"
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
    tokens = resolve_tokens(args, outputs, REGION)
    api = LiveSmokeApi(
        identity_access_url=identity_access_url,
        project_management_url=project_management_url,
        region=REGION,
    )
    code = run_smoke(api, tokens, claim_project=args.claim_project)
    if code == 0:
        print("smoke checks PASS")
    return code


# ---------------------------------------------------------------------------
# Self-check
# ---------------------------------------------------------------------------

FAKE_TOKENS: dict[str, str] = {
    "admin": "tok-admin",
    "pm1": "tok-pm1",
    "pm2": "tok-pm2",
    "pm3": "tok-pm3",
    "pm": "tok-pm",
}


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
    code = run_smoke(fake, FAKE_TOKENS)
    check(
        "self-check: run_smoke passes every live leg against the in-process fake API",
        code == 0,
        f"exit={code}",
    )
    dev_shape_ok = (
        set(fake.direct_customers.get("sub-pm-1", []))
        == {UNCOVERED_CUSTOMER, COVERED_CUSTOMER}
        and set(fake.direct_customers.get("sub-pm-2", []))
        == {UNCOVERED_CUSTOMER, COVERED_CUSTOMER}
        and "sub-pm-3" not in fake.direct_customers
    )
    check(
        "self-check: the passing run used the dev-shape direct coverage "
        "(pm-1 and pm-2 already cover customer-a and customer-b; pm-3 has none)",
        dev_shape_ok,
        f"pm1={fake.direct_customers.get('sub-pm-1')} "
        f"pm2={fake.direct_customers.get('sub-pm-2')} "
        f"pm3={fake.direct_customers.get('sub-pm-3')}",
    )
    owner = fake.projects["proj-a-unassigned"]["ownerUserId"]
    check(
        "self-check: leg 11 is opt-in and off by default (no project claimed: "
        "galaxy-pm does not own the discoverable project)",
        owner is None,
        f"owner={owner}",
    )
    check(
        "self-check: the smoke leaves no smoke group behind (temporary groups "
        "deleted, coverage revoked)",
        fake.groups == {},
        f"groups={len(fake.groups)}",
    )
    second_code = run_smoke(FakeSmokeApi(), FAKE_TOKENS, emit=lambda _line: None)
    check(
        "self-check: a second consecutive smoke run on a fresh fake also passes",
        second_code == 0,
        f"exit={second_code}",
    )
    claim_api = FakeSmokeApi()
    claim_lines: list[str] = []
    claim_code = run_smoke(
        claim_api, FAKE_TOKENS, claim_project=True, emit=claim_lines.append
    )
    claim_owner = claim_api.projects["proj-a-unassigned"]["ownerUserId"]
    check(
        "self-check: --claim-project runs the claim leg (galaxy-pm owns the "
        "unassigned customer-a project) and cleans up",
        claim_code == 0
        and claim_owner == "sub-galaxy-pm"
        and claim_api.groups == {}
        and any(
            line.startswith("PASS")
            and "claims an unassigned customer-a project" in line
            and "skipped" not in line
            for line in claim_lines
        ),
        f"exit={claim_code} owner={claim_owner}",
    )

    def run_lines(api_obj: FakeSmokeApi) -> tuple[int, list[str]]:
        lines: list[str] = []
        rc = run_smoke(api_obj, FAKE_TOKENS, emit=lines.append)
        return rc, lines

    # -- negative controls: refusal verdicts -----------------------------
    clean_error = HttpResponse(
        403,
        {"code": "403", "reason": "Forbidden", "status": "403"},
        {"x-correlation-id": "corr-1"},
    )
    check(
        "self-check: a clean 403 TMF Error with the correlation id passes the refusal verdict",
        not tmf_error_problems(
            clean_error,
            expected_status=403,
            expected_reason="Forbidden",
            expected_correlation="corr-1",
        ),
        "no problems",
    )
    no_correlation = HttpResponse(
        403,
        {"code": "403", "reason": "Forbidden", "status": "403"},
        {},
    )
    check(
        "self-check: a 403 without the x-correlation-id header fails the refusal verdict",
        bool(
            tmf_error_problems(
                no_correlation,
                expected_status=403,
                expected_reason="Forbidden",
                expected_correlation="corr-1",
            )
        ),
        "correlation missing",
    )
    non_tmf = HttpResponse(403, "Forbidden", {"x-correlation-id": "corr-1"})
    check(
        "self-check: a 403 without a TMF Error body fails the refusal verdict",
        bool(
            tmf_error_problems(
                non_tmf,
                expected_status=403,
                expected_reason="Forbidden",
                expected_correlation="corr-1",
            )
        ),
        "non-TMF body",
    )
    extra_key = HttpResponse(
        403,
        {"code": "403", "reason": "Forbidden", "status": "403", "groups": []},
        {"x-correlation-id": "corr-1"},
    )
    count_header = HttpResponse(
        403,
        {"code": "403", "reason": "Forbidden", "status": "403"},
        {"x-correlation-id": "corr-1", "x-total-count": "1"},
    )
    check(
        "self-check: a 403 with non-TMF Error keys or count headers fails the refusal verdict",
        bool(
            tmf_error_problems(
                extra_key,
                expected_status=403,
                expected_reason="Forbidden",
                expected_correlation="corr-1",
            )
        )
        and bool(
            tmf_error_problems(
                count_header,
                expected_status=403,
                expected_reason="Forbidden",
                expected_correlation="corr-1",
            )
        ),
        "extra key and count header rejected",
    )
    leaked_error = HttpResponse(
        403,
        {
            "code": "403",
            "reason": "Forbidden",
            "status": "403",
            "message": "record rec-customer-b",
        },
        {"x-correlation-id": "corr-1"},
    )
    check(
        "self-check: a refusal body carrying the record id fails the refusal verdict",
        bool(
            tmf_error_problems(
                leaked_error,
                expected_status=403,
                expected_reason="Forbidden",
                expected_correlation="corr-1",
                forbidden=("rec-customer-b",),
            )
        ),
        "record id rejected",
    )

    # -- negative controls: full smoke runs against broken fakes ---------
    rc, lines = run_lines(_NoRefusalCorrelationFake())
    check(
        "self-check: a 403 without the correlation id fails the smoke run",
        rc == 1
        and any(
            line.startswith("FAIL") and "x-correlation-id header missing" in line
            for line in lines
        ),
        f"exit={rc} failed={sum(line.startswith('FAIL') for line in lines)}",
    )
    rc, lines = run_lines(_NonTmfErrorFake())
    check(
        "self-check: a 403 without a TMF Error body fails the smoke run",
        rc == 1
        and any(
            line.startswith("FAIL") and "body is not a TMF Error object" in line
            for line in lines
        ),
        f"exit={rc} failed={sum(line.startswith('FAIL') for line in lines)}",
    )
    rc, lines = run_lines(_PermissivePatchFake())
    check(
        "self-check: a group-admin PATCH that changed the covered customers fails the smoke run",
        rc == 1
        and any(
            line.startswith("FAIL") and "PATCH adding customer-a is refused" in line
            for line in lines
        )
        and any(
            line.startswith("FAIL") and "still covers customer-b only" in line
            for line in lines
        ),
        f"exit={rc} failed={sum(line.startswith('FAIL') for line in lines)}",
    )
    rc, lines = run_lines(_NoRevokeFake())
    check(
        "self-check: a delete that does not revoke coverage fails the smoke run",
        rc == 1
        and any(
            line.startswith("FAIL") and "the group is gone" in line for line in lines
        )
        and any(
            line.startswith("FAIL") and "no longer covers customer-b" in line
            for line in lines
        ),
        f"exit={rc} failed={sum(line.startswith('FAIL') for line in lines)}",
    )
    pm3_covered_fake = _Pm3CoveredFake()
    rc, lines = run_lines(pm3_covered_fake)
    check(
        "self-check: a covered pm-3 (precondition false) fails the smoke run "
        "with a clear message before creating any group",
        rc == 1
        and any(
            line.startswith("FAIL")
            and "pm-3 precondition" in line
            and "identity_customer_assignment" in line
            for line in lines
        )
        and pm3_covered_fake.groups == {}
        and not any("admin creates the user group" in line for line in lines),
        f"exit={rc} failed={sum(line.startswith('FAIL') for line in lines)}",
    )
    admin_coverage_fake = _AdminCoverageFake()
    rc, lines = run_lines(admin_coverage_fake)
    check(
        "self-check: a fake where administering a group grants its customers "
        "fails the group-admin pm-3 not-a-member leg",
        rc == 1
        and any(
            line.startswith("FAIL") and "group admin pm-3 is not a member" in line
            for line in lines
        )
        and admin_coverage_fake.groups == {},
        f"exit={rc} failed={sum(line.startswith('FAIL') for line in lines)}",
    )
    delete_fake = _DeleteFailsOnceFake()
    rc, lines = run_lines(delete_fake)
    check(
        "self-check: temporary groups are deleted in cleanup even when the "
        "delete legs fail",
        rc == 1
        and any(
            line.startswith("FAIL") and "admin deletes the user group" in line
            for line in lines
        )
        and any(
            line.startswith("PASS")
            and "cleanup: every temporary smoke group was deleted" in line
            for line in lines
        )
        and delete_fake.groups == {},
        f"exit={rc} failed={sum(line.startswith('FAIL') for line in lines)}",
    )

    # -- negative controls: the 503 fail-closed outage mapping -------------
    outage_fake = FakeSmokeApi()
    outage_fake.policy_outage = True
    outage_corr = "corr-outage-1"
    outage_response = outage_fake.request(
        API_IDENTITY,
        "GET",
        "/userGroupAuthority",
        token="tok-admin",
        correlation_id=outage_corr,
    )
    wrong_outage = HttpResponse(
        503,
        {"code": "500", "reason": "InternalServerError", "status": "500"},
        {"x-correlation-id": outage_corr},
    )
    check(
        "self-check: the 503 policy outage fail-closed mapping is covered locally "
        "(503 PolicyServiceUnavailable, TMF Error, correlation id echoed) and a wrong mapping is rejected",
        not outage_problems(outage_response, expected_correlation=outage_corr)
        and bool(outage_problems(wrong_outage, expected_correlation=outage_corr)),
        f"status={outage_response.status} "
        f"reason={outage_response.body.get('reason') if isinstance(outage_response.body, dict) else None}",
    )

    # -- negative controls: identity Lambda env check ----------------------
    truncated = "Galaxy-dev-IdentityAcces-IdentityAccessFuncti-AbCdEfGh"
    exact = "Galaxy-dev-IdentityAccess-IdentityAccessFunction-AbCdEfGh"
    function_match_ok = (
        _cdk_name_matches(
            IDENTITY_ACCESS_STACK, IDENTITY_ACCESS_FUNCTION_CONSTRUCT, exact
        )
        and _cdk_name_matches(
            IDENTITY_ACCESS_STACK, IDENTITY_ACCESS_FUNCTION_CONSTRUCT, truncated
        )
        and not _cdk_name_matches(
            IDENTITY_ACCESS_STACK,
            IDENTITY_ACCESS_FUNCTION_CONSTRUCT,
            "Galaxy-dev-IdentityAccess-SomeOtherFunction-AbCdEfGh",
        )
    )
    env_problems = _function_env_problems([(exact, {POLICY_FORCE_FAIL_ENV: "true"})])
    clean_env = _function_env_problems([(exact, {})])
    missing_ok, missing_detail = policy_outage_status(
        {"identity-access": []}, [(exact, {})]
    )
    found_ok, _ = policy_outage_status({"identity-access": [exact]}, [(exact, {})])
    check(
        "self-check: the identity Lambda env check rejects GALAXY_POLICY_FORCE_FAIL, "
        "tolerates CDK-truncated names and requires the function",
        function_match_ok
        and bool(env_problems)
        and not clean_env
        and not missing_ok
        and found_ok
        and "identity-access" in missing_detail,
        f"problems={len(env_problems)} found={found_ok} missing={missing_ok}",
    )

    # -- negative controls: authority and group-list verdicts --------------
    authority_ok = HttpResponse(
        200,
        {
            "id": "authority",
            "href": f"{IDENTITY_ACCESS_BASE_PATH}/userGroupAuthority",
            "@type": "UserGroupAuthority",
            "platformAdmin": False,
            "groupAdmin": True,
        },
        {"x-correlation-id": "corr-auth"},
    )
    leaked_authority = HttpResponse(
        200,
        {**authority_ok.body, "groups": []},
        {"x-correlation-id": "corr-auth"},
    )
    string_flag = HttpResponse(
        200,
        {**authority_ok.body, "platformAdmin": "false"},
        {"x-correlation-id": "corr-auth"},
    )
    check(
        "self-check: the authority verdict rejects group data leakage and non-boolean flags",
        not authority_problems(
            authority_ok,
            expected_correlation="corr-auth",
            platform_admin=False,
            group_admin=True,
        )
        and bool(
            authority_problems(
                leaked_authority,
                expected_correlation="corr-auth",
                platform_admin=False,
                group_admin=True,
            )
        )
        and bool(
            authority_problems(
                string_flag,
                expected_correlation="corr-auth",
                platform_admin=False,
                group_admin=True,
            )
        ),
        "booleans-only enforced",
    )
    page_headers = {
        "x-correlation-id": "corr-list",
        "x-total-count": "1",
        "x-result-count": "1",
    }
    good_list = HttpResponse(
        200,
        [{"id": "g-1", "name": SMOKE_GROUP_NAME}],
        page_headers,
    )
    two_items = HttpResponse(
        200,
        [
            {"id": "g-1", "name": SMOKE_GROUP_NAME},
            {"id": "g-2", "name": "Other group"},
        ],
        {
            "x-correlation-id": "corr-list",
            "x-total-count": "2",
            "x-result-count": "2",
        },
    )
    leaked_field = HttpResponse(
        200,
        [{"id": "g-1", "name": SMOKE_GROUP_NAME, "extra": 1}],
        page_headers,
    )
    wrong_total = HttpResponse(
        200,
        [{"id": "g-1", "name": SMOKE_GROUP_NAME}],
        {
            "x-correlation-id": "corr-list",
            "x-total-count": "2",
            "x-result-count": "1",
        },
    )
    check(
        "self-check: the group-admin list verdict rejects a second group, a leaked field or a wrong total",
        not group_admin_list_problems(
            good_list,
            expected_correlation="corr-list",
            group_id="g-1",
            group_name=SMOKE_GROUP_NAME,
        )
        and bool(
            group_admin_list_problems(
                two_items,
                expected_correlation="corr-list",
                group_id="g-1",
                group_name=SMOKE_GROUP_NAME,
            )
        )
        and bool(
            group_admin_list_problems(
                leaked_field,
                expected_correlation="corr-list",
                group_id="g-1",
                group_name=SMOKE_GROUP_NAME,
            )
        )
        and bool(
            group_admin_list_problems(
                wrong_total,
                expected_correlation="corr-list",
                group_id="g-1",
                group_name=SMOKE_GROUP_NAME,
            )
        ),
        "single administered group enforced",
    )

    # -- negative controls: static guard -----------------------------------
    bad_deploy = "def run():\n    deploy_stack()\n"
    bad_shell = "import subprocess\nsubprocess.run(['true'])\n"
    bad_order = "def run():\n    submit_cpq_order('tok')\n"
    bad_cpq = "def run():\n    client.put('" + "/_sim/" + "cpq/config')\n"
    own_source = Path(__file__).resolve().read_text(encoding="utf-8")
    check(
        "self-check: the static guard rejects deploy/destroy calls, shell commands and order submission and this script is clean",
        bool(_command_call_problems(bad_deploy))
        and bool(_command_call_problems(bad_shell))
        and not _command_call_problems(own_source)
        and bool(_order_submission_problems(bad_order))
        and bool(_order_submission_problems(bad_cpq))
        and not _order_submission_problems(own_source),
        "own source clean; bad sources rejected",
    )

    # -- negative controls: fake semantics ----------------------------------
    idem_api = FakeSmokeApi()
    missing = idem_api.request(
        API_IDENTITY,
        "POST",
        "/userGroup",
        token="tok-admin",
        body={"name": "No key group", "administrators": [{"id": "sub-pm-1"}]},
        correlation_id="corr-idem",
    )
    missing_problems = tmf_error_problems(
        missing,
        expected_status=400,
        expected_reason="MissingIdempotencyKey",
        expected_correlation="corr-idem",
    )
    replay_body = {
        "name": "Replay group",
        "administrators": [{"id": "sub-pm-1"}],
        "coveredCustomers": [{"id": COVERED_CUSTOMER}],
    }
    first = idem_api.request(
        API_IDENTITY,
        "POST",
        "/userGroup",
        token="tok-admin",
        body=replay_body,
        idempotency_key="idem-replay-1",
        correlation_id="corr-first",
    )
    second = idem_api.request(
        API_IDENTITY,
        "POST",
        "/userGroup",
        token="tok-admin",
        body=replay_body,
        idempotency_key="idem-replay-1",
        correlation_id="corr-second",
    )
    replay_ok = (
        first.status == 201
        and second.status == 201
        and isinstance(first.body, dict)
        and isinstance(second.body, dict)
        and first.body.get("id") == second.body.get("id")
        and len(idem_api.groups) == 1
        and second.headers.get("x-correlation-id") == "corr-second"
        and second.headers.get("location") == first.headers.get("location")
    )
    check(
        "self-check: the fake requires Idempotency-Key on commands and replays the same key with the stored result and the current correlation id",
        not missing_problems and replay_ok,
        f"missing_status={missing.status} replay={replay_ok}",
    )
    permit_api = FakeSmokeApi()
    created = permit_api.request(
        API_IDENTITY,
        "POST",
        "/userGroup",
        token="tok-admin",
        body={
            "name": "Permit group",
            "administrators": [{"id": "sub-pm-1"}],
            "coveredCustomers": [{"id": COVERED_CUSTOMER}],
        },
        idempotency_key="permit-1",
        correlation_id="corr-permit-1",
    )
    permit_group_id = _resource_id(created.body) or ""
    other_group = permit_api.request(
        API_IDENTITY,
        "POST",
        "/userGroupMember",
        token="tok-pm1",
        body={
            "group": {"id": "00000000-0000-4000-8000-000000000999"},
            "user": {"id": "sub-pm-2"},
        },
        idempotency_key="permit-2",
        correlation_id="corr-permit-2",
    )
    unauthorised = permit_api.request(
        API_IDENTITY,
        "POST",
        "/userGroupMember",
        token="tok-pm3",
        body={
            "group": {"id": permit_group_id},
            "user": {"id": "sub-pm-2"},
        },
        idempotency_key="permit-3",
        correlation_id="corr-permit-3",
    )
    check(
        "self-check: the fake group-admin membership permit refuses another group and a caller with neither authority (403 TMF Error)",
        not tmf_error_problems(
            other_group,
            expected_status=403,
            expected_reason="Forbidden",
            expected_correlation="corr-permit-2",
        )
        and not tmf_error_problems(
            unauthorised,
            expected_status=403,
            expected_reason="Forbidden",
            expected_correlation="corr-permit-3",
        ),
        f"other={other_group.status} unauthorised={unauthorised.status}",
    )
    second_group = permit_api.request(
        API_IDENTITY,
        "POST",
        "/userGroup",
        token="tok-admin",
        body={
            "name": "Other group",
            "administrators": [{"id": "sub-pm-3"}],
        },
        idempotency_key="permit-4",
        correlation_id="corr-permit-4",
    )
    other_group_id = _resource_id(second_group.body) or ""
    cross_read = permit_api.request(
        API_IDENTITY,
        "GET",
        f"/userGroup/{other_group_id}",
        token="tok-pm1",
        correlation_id="corr-permit-5",
    )
    admin_unknown = permit_api.request(
        API_IDENTITY,
        "GET",
        "/userGroup/00000000-0000-4000-8000-000000000999",
        token="tok-admin",
        correlation_id="corr-permit-6",
    )
    check(
        "self-check: the fake group-admin item read of another group is 403 TMF Error before load and admin unknown id is 404 NotFound",
        not tmf_error_problems(
            cross_read,
            expected_status=403,
            expected_reason="Forbidden",
            expected_correlation="corr-permit-5",
            forbidden=(other_group_id, "Other group"),
        )
        and not tmf_error_problems(
            admin_unknown,
            expected_status=404,
            expected_reason="NotFound",
            expected_correlation="corr-permit-6",
        ),
        f"cross={cross_read.status} admin_unknown={admin_unknown.status}",
    )

    if failures:
        print(f"smoke self-check FAILED ({len(failures)} failures)")
        return 1
    print("smoke self-check PASS")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Dev smoke gate for add-user-groups (user groups and coverage)"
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
            f"{IDENTITY_ACCESS_BASE_PATH} (default: outputs IdentityAccessApiUrl "
            "+ base path)"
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
    parser.add_argument("--admin-token", default=None, help="galaxy-admin access token")
    parser.add_argument("--pm1-token", default=None, help="pm-1 access token")
    parser.add_argument("--pm2-token", default=None, help="pm-2 access token")
    parser.add_argument("--pm3-token", default=None, help="pm-3 access token")
    parser.add_argument("--pm-token", default=None, help="galaxy-pm access token")
    parser.add_argument(
        "--allow-url",
        action="store_true",
        help="allow non-us-east-2/non-https API URLs for local testing only",
    )
    parser.add_argument(
        "--claim-project",
        action="store_true",
        help=(
            "opt-in (off by default): discover an unassigned customer-a project "
            "read-only and claim it as galaxy-pm; claims a real dev project"
        ),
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

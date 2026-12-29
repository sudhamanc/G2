"""Project-management security tests (task 8.2 of add-project-management-core).

The threat-sketch (``factory/threat-model.md``) build-stage verification
items, exercised through the **real** router and handlers (the
``project_management_wsgi`` contract harness), not just at the unit level:

* **(a) T1/T2 — Cedar PM scoping, fail closed.** An assigned PM is allowed to
  read/write the customer's projects; an **unassigned PM is denied 403 with NO
  item data on every one of the 16 operations** (direct id and via collection
  filter); a non-order-operations caller writing is denied. The policy
  decisions are made by :class:`DeployedCedarSemantics`, a faithful stand-in
  for the **deployed** Cedar policy set
  (``infra/lib/project-management-stack.ts`` + the identity stack's
  ``adminFullAccess``). A **real-Cedar-engine** verification of the same
  policy text (``cedarpy``, the Rust Cedar engine) runs when available
  (``uv run --with cedarpy pytest tests/security``) — the m-0015 lesson.
* **(a/T8) publish binding.** The project-management M2M client is allowed to
  publish (``sourceComponent == "project-management"``); **any other Client
  principal is denied** (never a blanket ``principal is Client`` grant; the
  ``adminFullAccess`` blanket requires ``principal is User`` so it never covers
  M2M).
* **(b) T2 — VP unavailable → 503 fail closed**, no access on reads or writes.
* **(c) T3 — mass assignment.** PATCH with ``id``/``customerExternalId``/
  ``source``/``externalId`` and an unknown ``fields=`` attribute → 400 naming
  the key; a closed create payload rejects an unknown key.
* **(d) T4 — injection.** Hostile filter / ``fields=`` / paging / ``{id}``
  values are bound parameters or rejected — never interpolated into SQL text.
* **(e) T7 — secrets hygiene.** A sentinel M2M secret appears in no log record,
  response or exception message on the token-exchange failure path; the outbox
  write is guarded (``assert_no_secrets``) and the event payloads carry ids +
  states only.
* **(f) T10 — state-machine bypass.** A terminal-status transition → 409; a
  forged ``transitions`` entry in a payload is rejected (the log is appended
  server-side).
* **(g) T9 — double-apply.** A redelivered event (same ``eventId``) is deduped
  before any side effect — effect-free.

Run (from the repository root)::

    uv run pytest tests/security/test_project_management_security.py -q

The real-Cedar-engine policy verification additionally runs with::

    uv run --with cedarpy pytest tests/security/test_project_management_security.py -q
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Make the contract harness (and the service it drives) importable. The
# harness installs the caller injection and the fakes at import.
sys.path.insert(0, str(ROOT / "tests" / "contract"))

# The harness import MUST come first: it inserts the service source path and
# sets the env the handlers read at import (its module docstring) — so the
# block is deliberately NOT isort-ordered (I001 suppressed).
from project_management_wsgi import (  # noqa: I001
    ADMIN_CALLER,
    IDEMPOTENCY_TABLE,
    MS_B_ID,
    NO_ROLE_CALLER,
    ORDER_OPERATIONS_CALLER,
    PM_CALLER,
    PROJ_A_ID,
    PROJ_B_ID,
    RA_1_ID,
    RA_2_ID,
    SITE_B1_ID,
    TASK_2_ID,
    call,
    caller_injection,
    dsql,
    idempotency_table_env,
    order_client,
    reset_harness,
    set_caller,
)
from project_management import deps
from galaxy_common.policy import IsAuthorizedResult

#: The project-management M2M publisher client id the named-Client publish
#: binding (``name/projectManagementPublishBinding``) pins —
#: ``principal == Client::<id>``. The deploy-time id is a ComponentIdentities
#: token; this is the test's stand-in (it matches the harness's PM_M2M_CALLER).
PM_M2M_CLIENT_ID = "client-project-management-m2m"

#: The sentinel M2M client secret: it must never appear in a log record,
#: response body or exception message on any failure path (T7).
SENTINEL_SECRET = "SENTINEL-M2M-SECRET-DO-NOT-LEAK-9f86d081884c7d65"


# ===========================================================================
# A faithful stand-in for the DEPLOYED Cedar policy set
# ===========================================================================


class DeployedCedarSemantics:
    """A policy client that evaluates the **deployed** Cedar policy semantics.

    Mirrors the policy statements in ``infra/lib/project-management-stack.ts``
    (``ProjectManagementReadCollection``, ``ProjectManagementReadAssignedRecord``,
    ``ProjectManagementManageRecord``, ``ProjectManagementRegisterHub``,
    ``ProjectManagementPublishBinding``) plus the identity stack's
    ``adminFullAccess``. Unlike the service's permissive unit fake (which lets
    *any* Client through), this pins the **named-Client** publish permit, so it
    catches the T8 gap. It is the build-stage stand-in for the real engine; the
    ``cedarpy``-based test below verifies the same policy text with the actual
    Rust Cedar engine when available.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> IsAuthorizedResult:
        self.calls.append(
            {
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        kind = str(principal.get("entityType"))
        entity_id = str(principal.get("entityId"))
        action_id = str(action.get("actionId"))
        resource_type = str(resource.get("entityType"))
        roles = self._roles(entities)
        assigned = self._assigned(context)
        target = self._target(context)

        # adminFullAccess (identity stack): an admin User permits everything.
        # `principal is User` — it NEVER covers a Client (M2M) principal.
        if kind == "User" and "admin" in roles:
            return IsAuthorizedResult(decision="ALLOW")

        if action_id == "readProjectData":
            # Users only — the M2M client is deliberately NOT granted this.
            if kind != "User":
                return IsAuthorizedResult(decision="IMPLICIT_DENY")
            if "customerProjectManager" not in roles:
                return IsAuthorizedResult(decision="IMPLICIT_DENY")
            if resource_type == "ProjectCollection":
                # PM may read the collections — the handler row-filters.
                return IsAuthorizedResult(decision="ALLOW")
            if resource_type == "ProjectRecord":
                # PM may read a record only for an ASSIGNED customer.
                if target is not None and target in assigned:
                    return IsAuthorizedResult(decision="ALLOW")
                return IsAuthorizedResult(decision="IMPLICIT_DENY")
            return IsAuthorizedResult(decision="IMPLICIT_DENY")

        if action_id == "manageProjectData":
            # Users only; PM and order-operations, scoped to assigned customers.
            if kind != "User":
                return IsAuthorizedResult(decision="IMPLICIT_DENY")
            if not (roles & {"customerProjectManager", "orderOperations"}):
                return IsAuthorizedResult(decision="IMPLICIT_DENY")
            if resource_type != "ProjectRecord":
                return IsAuthorizedResult(decision="IMPLICIT_DENY")
            if target is not None and target in assigned:
                return IsAuthorizedResult(decision="ALLOW")
            return IsAuthorizedResult(decision="IMPLICIT_DENY")

        if action_id == "publishEvent":
            # T8 — the named-Client publish binding: ONLY the project-management
            # M2M client, and only publishing as this component. NEVER a blanket
            # `principal is Client`.
            if kind == "Client" and entity_id == PM_M2M_CLIENT_ID:
                source = self._source_component(context)
                if source == "project-management":
                    return IsAuthorizedResult(decision="ALLOW")
            return IsAuthorizedResult(decision="IMPLICIT_DENY")

        if action_id == "registerHub":
            # The deploy-time hub registration runs with the component's own
            # M2M client.
            if kind == "Client" and entity_id == PM_M2M_CLIENT_ID:
                return IsAuthorizedResult(decision="ALLOW")
            return IsAuthorizedResult(decision="IMPLICIT_DENY")

        return IsAuthorizedResult(decision="IMPLICIT_DENY")

    @staticmethod
    def _roles(entities: list[dict[str, Any]] | None) -> set[str]:
        if not entities:
            return set()
        attributes = entities[0].get("attributes") or {}
        roles = attributes.get("roles") or {}
        return {
            str(entry.get("string"))
            for entry in roles.get("set", [])
            if isinstance(entry, dict)
        }

    @staticmethod
    def _assigned(context: dict[str, Any]) -> set[str]:
        assigned = context.get("assignedCustomers") or {}
        return {
            str(entry.get("string"))
            for entry in assigned.get("set", [])
            if isinstance(entry, dict)
        }

    @staticmethod
    def _target(context: dict[str, Any]) -> str | None:
        target = context.get("targetCustomer")
        if isinstance(target, dict):
            return str(target.get("string"))
        return None

    @staticmethod
    def _source_component(context: dict[str, Any]) -> str | None:
        source = context.get("sourceComponent")
        if isinstance(source, dict):
            return str(source.get("string"))
        return None


@pytest.fixture
def deployed_cedar() -> DeployedCedarSemantics:
    """Wire the faithful deployed-policy client into the handler's seam."""
    client = DeployedCedarSemantics()
    deps.set_vp_client(client)
    return client


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests."""
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = os.environ["IDEMPOTENCY_TABLE_NAME"]
    desc = client.describe_table(TableName=table)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict | None = None
    while True:
        resp = client.scan(
            TableName=table, **({"ExclusiveStartKey": start_key} if start_key else {})
        )
        for item in resp.get("Items", []):
            client.delete_item(TableName=table, Key={a: item[a] for a in key_attrs})
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> Any:
    """A moto-backed DynamoDB idempotency table for the whole module (the
    harness's table name — shared with the contract module's runs)."""
    import boto3
    from moto import mock_aws

    with idempotency_table_env(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    """Fresh DSQL + an empty idempotency table before every test."""
    reset_harness()
    _clear_idempotency_table()


@pytest.fixture(autouse=True)
def _active_caller_injection() -> Any:
    """Re-apply the project-management caller injection for this test.

    The m-0200 lesson: every contract harness replaces
    ``galaxy_common.handler.authenticate`` with its own fake, and the
    **last-imported** harness wins process-wide. In a combined
    ``pytest tests/security -k project`` run another component's harness
    (e.g. the billing-bridge simulator's) may be imported after this one, so
    without re-applying the project-management injection the tests would run
    under another component's injected principal (the Cedar scoping legs would
    see the wrong caller). This fixture re-applies the project-management
    injection for the wrapped test and restores the previous one afterwards.
    """
    with caller_injection():
        yield


def _assert_tmf_error(result: Any, status: int) -> None:
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"


def _assert_no_project_data(result: Any) -> None:
    """A denial discloses NO project data (T1/T2)."""
    body = result.body
    assert isinstance(body, dict), "the denial body is a TMF Error, not a resource"
    for forbidden in ("name", "customerExternalId", "siteCode", "state", "source"):
        assert forbidden not in body, f"the denial leaks '{forbidden}'"


# ===========================================================================
# (a) T1/T2 — Cedar PM scoping, fail closed (all 16 operations)
# ===========================================================================


def test_a_assigned_pm_reads_collection_and_item(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """T1: an assigned PM reads their customer's collection (row-filtered) and
    a direct item of it — both allowed."""
    set_caller(PM_CALLER)  # assigned to c-1 only
    collection = call("GET", "/tmf-api/projectManagement/v5/customerProject")
    assert collection.status == 200
    customers = {item["customerExternalId"] for item in collection.body}
    assert customers == {"c-1"}, "the PM collection is row-filtered to c-1"

    item = call("GET", f"/tmf-api/projectManagement/v5/customerProject/{PROJ_A_ID}")
    assert item.status == 200
    assert item.body["customerExternalId"] == "c-1"


def test_a_unassigned_pm_refused_on_all_sixteen_operations(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """T1/T2: an unassigned PM (assigned to c-1, requesting c-2's resources) is
    refused with a TMF 403 carrying NO item data on **every one of the 16
    operations** — direct id and via collection filter."""
    set_caller(PM_CALLER)  # assigned to c-1; c-2 is unassigned
    base = "/tmf-api/projectManagement/v5"
    cases: list[tuple[str, str, dict[str, Any] | None, str]] = [
        # direct-item reads of c-2's resources
        ("GET", f"{base}/customerProject/{PROJ_B_ID}", None, "get project"),
        ("GET", f"{base}/projectSite/{SITE_B1_ID}", None, "get site"),
        ("GET", f"{base}/milestone/{MS_B_ID}", None, "get milestone"),
        ("GET", f"{base}/raItem/{RA_2_ID}", None, "get raItem"),
        ("GET", f"{base}/projectTask/{TASK_2_ID}", None, "get task"),
        # collection reads filtered to c-2's project/customer
        ("GET", f"{base}/customerProject?customerExternalId=c-2", None, "list projects"),
        ("GET", f"{base}/projectSite?customerProjectId={PROJ_B_ID}", None, "list sites"),
        ("GET", f"{base}/milestone?customerProjectId={PROJ_B_ID}", None, "list milestones"),
        ("GET", f"{base}/raItem?customerProjectId={PROJ_B_ID}", None, "list raItems"),
        ("GET", f"{base}/projectTask?customerProjectId={PROJ_B_ID}", None, "list tasks"),
        # writes targeting c-2
        (
            "POST",
            f"{base}/customerProject",
            {"customerExternalId": "c-2", "name": "Sneaky"},
            "create project",
        ),
        ("PATCH", f"{base}/customerProject/{PROJ_B_ID}", {"name": "Hijack"}, "patch project"),
        (
            "POST",
            f"{base}/raItem",
            {"customerProjectId": str(PROJ_B_ID), "raType": "risk", "title": "x", "owner": "o"},
            "create raItem",
        ),
        ("PATCH", f"{base}/raItem/{RA_2_ID}", {"title": "Hijack"}, "patch raItem"),
        (
            "POST",
            f"{base}/projectTask",
            {"customerProjectId": str(PROJ_B_ID), "title": "x", "owner": "o"},
            "create task",
        ),
        ("PATCH", f"{base}/projectTask/{TASK_2_ID}", {"title": "Hijack"}, "patch task"),
    ]
    assert len(cases) == 16, "the contract has exactly 16 operations"
    for method, path, body, label in cases:
        headers = {"Idempotency-Key": f"key-deny-{label.replace(' ', '-')}"} if body else {}
        content_type = (
            "application/merge-patch+json" if method == "PATCH" else "application/json"
        )
        result = call(method, path, headers=headers, json_body=body, content_type=content_type)
        _assert_tmf_error(result, 403)
        _assert_no_project_data(result)


def test_a_non_pm_non_ops_caller_write_denied(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """T1/T2: a caller with no project role cannot write (manageProjectData is
    PM/order-operations only) — 403, nothing written."""
    set_caller(NO_ROLE_CALLER)
    base = "/tmf-api/projectManagement/v5"
    result = call(
        "POST",
        f"{base}/customerProject",
        headers={"Idempotency-Key": "key-norole-create"},
        json_body={"customerExternalId": "c-1", "name": "Nope"},
    )
    _assert_tmf_error(result, 403)
    listed = call("GET", f"{base}/customerProject")
    # The no-role caller also cannot read the collection (readProjectData is
    # PM/admin only) — but the point of THIS test is the write denial.
    assert listed.status in (200, 403)


def test_a_order_operations_write_allowed_for_assigned(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """T1: order-operations (assigned to c-1) may write c-1's resources."""
    set_caller(ORDER_OPERATIONS_CALLER)
    base = "/tmf-api/projectManagement/v5"
    result = call(
        "PATCH",
        f"{base}/customerProject/{PROJ_A_ID}",
        headers={"Idempotency-Key": "key-ops-patch"},
        json_body={"name": "Ops-renamed"},
        content_type="application/merge-patch+json",
    )
    assert result.status == 200, f"order-operations write denied: {result.body}"
    assert result.body["name"] == "Ops-renamed"


def test_a_publish_binding_pm_m2m_allowed_other_clients_denied(
    deployed_cedar: DeployedCedarSemantics,
) -> None:
    """T8: the project-management M2M client may publish as this component;
    ANY other Client principal is denied (never a blanket Client grant)."""

    def decide(principal_id: str, source: str) -> str:
        result = deployed_cedar.is_authorized(
            policy_store_id="store",
            principal={"entityType": "Client", "entityId": principal_id},
            action={"actionType": "GalaxyIdentity::Action", "actionId": "publishEvent"},
            resource={"entityType": "EventEnvelope", "entityId": "e-1"},
            context={"sourceComponent": {"string": source}},
            entities=None,
        )
        return str(result.decision)

    assert decide(PM_M2M_CLIENT_ID, "project-management") == "ALLOW"
    # The same client publishing as ANOTHER component is denied.
    assert decide(PM_M2M_CLIENT_ID, "product-ordering") == "IMPLICIT_DENY"
    # Any other client is denied, even publishing as project-management.
    assert decide("client-someone-else-m2m", "project-management") == "IMPLICIT_DENY"


# ===========================================================================
# (b) T2 — VP unavailable fails closed (503), no access
# ===========================================================================


def test_b_vp_unavailable_fails_closed_503_no_access() -> None:
    """T2: an unavailable policy service yields a TMF 503 and NO access — on a
    read and a write (fail closed, never fail open)."""
    set_caller(PM_CALLER)
    deps.set_vp_client(_RaisingPolicyClient())
    base = "/tmf-api/projectManagement/v5"

    read = call("GET", f"{base}/customerProject/{PROJ_A_ID}")
    _assert_tmf_error(read, 503)
    assert read.body.get("reason") == "PolicyServiceUnavailable"
    _assert_no_project_data(read)

    write = call(
        "PATCH",
        f"{base}/customerProject/{PROJ_A_ID}",
        headers={"Idempotency-Key": "key-vp-out"},
        json_body={"name": "Should not apply"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(write, 503)
    assert write.body.get("reason") == "PolicyServiceUnavailable"


class _RaisingPolicyClient:
    """A policy client whose every decision raises (VP unavailable)."""

    def is_authorized(self, **_kwargs: Any) -> IsAuthorizedResult:
        raise RuntimeError("VP unavailable")


# ===========================================================================
# (c) T3 — mass assignment (closed payloads + fields= allow-lists)
# ===========================================================================


@pytest.mark.parametrize("key", ["id", "customerExternalId", "externalId", "source"])
def test_c_mass_assignment_non_patchable_key_400_naming_it(key: str) -> None:
    """T3: a PATCH carrying a non-patchable key is a 400 naming the key, and
    the resource is unchanged."""
    set_caller(PM_CALLER)
    base = "/tmf-api/projectManagement/v5"
    result = call(
        "PATCH",
        f"{base}/customerProject/{PROJ_A_ID}",
        headers={"Idempotency-Key": f"key-mass-{key}"},
        json_body={key: "hijacked"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(result, 400)
    assert key in result.body["message"], "the message names the offending key"
    fetched = call("GET", f"{base}/customerProject/{PROJ_A_ID}")
    assert fetched.body["customerExternalId"] == "c-1", "resource unchanged"
    assert fetched.body["source"] == "orderFeed", "resource unchanged"


def test_c_unknown_fields_attribute_400() -> None:
    """T3: an unknown ``fields=`` attribute is a 400 naming it (the allow-list
    is enforced; the value never reaches the SQL text)."""
    set_caller(PM_CALLER)
    base = "/tmf-api/projectManagement/v5"
    result = call("GET", f"{base}/customerProject?fields=secretColumn")
    _assert_tmf_error(result, 400)
    assert "secretColumn" in result.body["message"]


def test_c_create_with_unknown_key_400() -> None:
    """T3: the create payload is closed — an unknown key is a 400 and nothing
    is created."""
    set_caller(PM_CALLER)
    base = "/tmf-api/projectManagement/v5"
    result = call(
        "POST",
        f"{base}/customerProject",
        headers={"Idempotency-Key": "key-mass-create"},
        json_body={"customerExternalId": "c-1", "name": "X", "source": "orderFeed"},
    )
    _assert_tmf_error(result, 400)
    assert "source" in result.body["message"]


# ===========================================================================
# (d) T4 — injection (bound parameters, bounded paging, validated {id})
# ===========================================================================


def test_d_injection_through_filters_is_bound_not_interpolated() -> None:
    """T4: a hostile filter value is a bound parameter — it never appears in
    the SQL text (parameterized SQL only). An admin caller (no row-filter) is
    used so the value reaches the SQL layer as a bound parameter."""
    set_caller(ADMIN_CALLER)
    base = "/tmf-api/projectManagement/v5"
    payload = "c-1'; DROP TABLE project_customer_project; --"
    before = len(dsql().executed)
    result = call("GET", f"{base}/customerProject?customerExternalId={payload}")
    # The value is bound; the query runs and returns (no rows for this key).
    assert result.status == 200
    for sql, _params in dsql().executed[before:]:
        assert "DROP TABLE" not in sql, "the payload was interpolated into SQL"
        assert payload not in sql, "the payload was interpolated into SQL"
    # The table still exists and is queryable.
    after = call("GET", f"{base}/customerProject")
    assert after.status == 200


def test_d_injection_through_fields_and_paging_rejected() -> None:
    """T4: a hostile ``fields=`` value is rejected by the allow-list (400), and
    out-of-range paging is rejected (400) — neither reaches the SQL text."""
    set_caller(PM_CALLER)
    base = "/tmf-api/projectManagement/v5"
    fields = call("GET", f"{base}/customerProject?fields=name;DROP+TABLE+x")
    _assert_tmf_error(fields, 400)

    bad_limit = call("GET", f"{base}/customerProject?limit=0")
    _assert_tmf_error(bad_limit, 400)
    negative_offset = call("GET", f"{base}/customerProject?offset=-1")
    _assert_tmf_error(negative_offset, 400)


def test_d_malformed_id_404_before_any_query() -> None:
    """T4: a malformed ``{id}`` is validated **before** the query — a TMF 404
    and no SQL is issued (the id never reaches the database)."""
    set_caller(PM_CALLER)
    base = "/tmf-api/projectManagement/v5"
    before = len(dsql().executed)
    result = call("GET", f"{base}/customerProject/1;DROP--TABLE")
    _assert_tmf_error(result, 404)
    assert len(dsql().executed) == before, "no query runs for a malformed id"


# ===========================================================================
# (e) T7 — secrets hygiene
# ===========================================================================


def test_e_sentinel_secret_never_leaks_on_token_exchange_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """T7: the M2M client secret is in no log, exception or response on the
    token-exchange failure path."""
    from project_management import m2m

    class SentinelSecrets:
        def get_secret_value(self, *, SecretId: str) -> dict[str, Any]:
            return {"SecretString": SENTINEL_SECRET}

    deps.set_secrets(SentinelSecrets())
    monkeypatch.setenv("GALAXY_M2M_CLIENT_ID", PM_M2M_CLIENT_ID)
    monkeypatch.setenv(
        "GALAXY_AUTH_TOKEN_ENDPOINT", "https://token.example.com/oauth2/token"
    )
    m2m.reset_token_cache()

    def failing_urlopen(request: Any, timeout: float) -> Any:
        raise OSError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", failing_urlopen)
    with caplog.at_level(logging.DEBUG), pytest.raises(Exception) as exc_info:
        m2m.m2m_token_provider()()
    assert SENTINEL_SECRET not in str(exc_info.value)
    for record in caplog.records:
        assert SENTINEL_SECRET not in record.getMessage()
        assert SENTINEL_SECRET not in repr(record.msg)
    m2m.reset_token_cache()
    deps.set_secrets(None)


def test_e_outbox_write_guards_against_secrets() -> None:
    """T7: ``assert_no_secrets`` guards the outbox path — an event payload
    carrying a secret-shaped value is rejected before the row is written."""
    from galaxy_common.secrets import SecretLeakError
    from project_management import events

    row = {
        "id": "proj-1",
        "customer_external_id": "c-1",
        "name": "Acme",
        # A secret-shaped value in a field the create event SERIALIZES (the
        # full customerProject resource) — the guard must reject it.
        "description": "api_key=AKIAIOSFODNN7EXAMPLE",
        "state": "active",
        "source": "manual",
        "created_at": None,
        "updated_at": None,
    }
    conn = dsql()
    with pytest.raises(SecretLeakError):
        events.write_project_create_event(
            conn, row=row, base_path="/tmf-api/projectManagement/v5", order_id=None
        )
    # The guarded write stored no outbox row.
    assert not conn.tables.get("project_outbox"), "no outbox row was written"


def test_e_event_payloads_carry_ids_and_states_only() -> None:
    """T7: the published event payloads carry ids + states only — no RAID/task
    content, no customer PII beyond the external id."""
    set_caller(PM_CALLER)
    base = "/tmf-api/projectManagement/v5"
    created = call(
        "POST",
        f"{base}/raItem",
        headers={"Idempotency-Key": "key-event-payload"},
        json_body={
            "customerProjectId": str(PROJ_A_ID),
            "raType": "risk",
            "title": "Confidential risk content",
            "description": "A sensitive description.",
            "owner": "pm-1",
        },
    )
    assert created.status == 201
    from project_management_wsgi import published_envelopes

    envelopes = published_envelopes()
    assert len(envelopes) == 1
    body = envelopes[0]["data"]["event"]["raItem"]
    # ids + status only — no title/description/owner leaked into the event.
    assert set(body.keys()) == {"id", "status"}


# ===========================================================================
# (f) T10 — state-machine bypass
# ===========================================================================


def test_f_terminal_status_transition_409() -> None:
    """T10: a transition out of a terminal status is a 409 StateConflict and
    the resource is unchanged."""
    set_caller(PM_CALLER)
    base = "/tmf-api/projectManagement/v5"
    # Close the seeded open raItem (c-1, the PM's assigned customer), then
    # attempt to re-open it.
    closed = call(
        "PATCH",
        f"{base}/raItem/{RA_1_ID}",
        headers={"Idempotency-Key": "key-terminal-close"},
        json_body={"status": "closed"},
        content_type="application/merge-patch+json",
    )
    assert closed.status == 200
    reopen = call(
        "PATCH",
        f"{base}/raItem/{RA_1_ID}",
        headers={"Idempotency-Key": "key-terminal-reopen"},
        json_body={"status": "open"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(reopen, 409)
    fetched = call("GET", f"{base}/raItem/{RA_1_ID}")
    assert fetched.body["status"] == "closed", "resource unchanged"


def test_f_forged_transitions_entry_rejected() -> None:
    """T10: a PATCH carrying a ``transitions`` key is rejected (the transition
    log is appended server-side, never accepted from the payload)."""
    set_caller(PM_CALLER)
    base = "/tmf-api/projectManagement/v5"
    result = call(
        "PATCH",
        f"{base}/raItem/{RA_1_ID}",
        headers={"Idempotency-Key": "key-forged-transitions"},
        json_body={"transitions": [{"from": "open", "to": "closed", "by": "attacker"}]},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(result, 400)
    assert "transitions" in result.body["message"]


# ===========================================================================
# (g) T9 — double-apply (redelivered event is effect-free)
# ===========================================================================


def test_g_duplicate_event_redelivery_effect_free() -> None:
    """T9: a redelivered event (same ``eventId``) is effect-free — the second
    delivery changes nothing (no second project, no second order link).

    RC-2: the dedupe claim now follows the commit, so the redelivered copy
    reprocesses first (the projection is idempotent find-or-create) and is
    then acked as a duplicate — the order is read back twice, but the
    projection state is unchanged."""
    import json

    from project_management import consumer

    order_id = "po-dedupe-1"
    order_client().orders[order_id] = {
        "id": order_id,
        "@type": "ProductOrder",
        "state": "acknowledged",
        "relatedParty": [
            {"role": "customer", "partyOrPartyRole": {"@type": "PartyRef", "id": "c-1"}}
        ],
        "place": [{"@type": "GeographicSite", "code": "site-a", "name": "Site A"}],
        "productOrderItem": [{"id": "oi-1"}],
        "requestedCompletionDate": "2027-03-31T00:00:00+00:00",
    }
    event_id = "evt-dedupe-1"
    envelope = {
        "detail": {
            "specversion": "1.0",
            "id": event_id,
            "source": "urn:galaxy:product-ordering",
            "type": "galaxy.product-ordering.ProductOrderCreateEvent",
            "subject": order_id,
            "datacontenttype": "application/json",
            "correlationid": "corr-dedupe",
            "orderid": order_id,
            "data": {
                "eventId": event_id,
                "eventTime": "2026-12-08T00:00:00+00:00",
                "eventType": "ProductOrderCreateEvent",
                "correlationId": "corr-dedupe",
                "event": {},
            },
        }
    }

    def record(message_id: str) -> dict[str, Any]:
        return {
            "messageId": message_id,
            "body": json.dumps(envelope),
            "attributes": {"approximateReceiveCount": "1"},
            # add-four-date-model (advisory A-4): the consumer selects its
            # branch from the consuming queue's component; the product-ordering
            # registration delivers on galaxy-eventhub-project-management.
            "eventSourceARN": (
                "arn:aws:sqs:us-east-2:123456789012:"
                "galaxy-eventhub-project-management"
            ),
        }

    first = consumer.handler({"Records": [record("m-1")]}, None)
    assert first == {"batchItemFailures": []}
    # The first delivery did the work: the order is linked to the projection
    # (c-1's order-feed project is joined, not duplicated).
    order_links = [
        row
        for row in dsql().tables.get("project_order", [])
        if str(row.get("order_id")) == order_id
    ]
    assert len(order_links) == 1, "the first delivery linked the order"
    projects_after_first = len(dsql().tables.get("project_customer_project", []))

    # The SAME event delivered again (same eventId): deduped, no re-apply.
    second = consumer.handler({"Records": [record("m-2")]}, None)
    assert second == {"batchItemFailures": []}
    assert (
        len(dsql().tables.get("project_customer_project", [])) == projects_after_first
    ), "the duplicate changed nothing"
    order_links_after = [
        row
        for row in dsql().tables.get("project_order", [])
        if str(row.get("order_id")) == order_id
    ]
    assert len(order_links_after) == 1, "the duplicate created no second link"
    # RC-2: the duplicate reprocesses (idempotent) before the claim check, so
    # the order is read back twice — but the projection state is unchanged
    # (no second project, no second link; asserted above).
    assert order_client().requested.count(order_id) == 2


# ===========================================================================
# Real-Cedar-engine verification of the deployed policy text (m-0015 lesson)
# ===========================================================================

#: The deployed Cedar policy statements (mirrors
#: ``infra/lib/project-management-stack.ts`` ``cedarPolicies`` + the identity
#: stack's ``adminFullAccess``). Kept in sync with the stack by hand; the
#: ``test_cedar_policy_text_matches_the_stack`` guard below fails if the stack
#: drifts. The M2M client id is the test's stand-in for the deploy-time
#: ``m2mClientId`` token.
_DEPLOYED_POLICY_TEXT = """
permit(principal, action, resource) when { principal is User && principal.roles.contains("admin") };
permit(principal, action == GalaxyIdentity::Action::"readProjectData", GalaxyIdentity::ProjectCollection)
  when { principal is User && principal.roles.contains("customerProjectManager") };
permit(principal, action == GalaxyIdentity::Action::"readProjectData", GalaxyIdentity::ProjectRecord)
  when { principal is User && principal.roles.contains("customerProjectManager")
    && context.assignedCustomers.contains(context.targetCustomer) };
permit(principal, action == GalaxyIdentity::Action::"manageProjectData", GalaxyIdentity::ProjectRecord)
  when { principal is User
    && (principal.roles.contains("customerProjectManager") || principal.roles.contains("orderOperations"))
    && context.assignedCustomers.contains(context.targetCustomer) };
permit(principal == Client::"client-project-management-m2m", action == GalaxyIdentity::Action::"registerHub", resource);
permit(principal == Client::"client-project-management-m2m", action == GalaxyIdentity::Action::"publishEvent", resource)
  when { context.sourceComponent == "project-management" };
"""

#: The action contexts the delivered ``authorize`` helper passes, declared for
#: every action so cedarpy accepts the context on each request.
_PROJECT_ACTION_CONTEXT = {
    "type": "Record",
    "attributes": {
        "assignedCustomers": {"type": "Set", "element": {"type": "String"}},
        "targetCustomer": {"type": "String"},
        "sourceComponent": {"type": "String"},
    },
}

_CEDAR_SCHEMA = {
    "GalaxyIdentity": {
        "entityTypes": {
            "User": {
                "shape": {
                    "type": "Record",
                    "attributes": {
                        "roles": {"type": "Set", "element": {"type": "String"}}
                    },
                }
            },
            "Client": {"shape": {"type": "Record", "attributes": {}}},
            "ProjectCollection": {"shape": {"type": "Record", "attributes": {}}},
            "ProjectRecord": {"shape": {"type": "Record", "attributes": {}}},
            "EventEnvelope": {"shape": {"type": "Record", "attributes": {}}},
            "Hub": {"shape": {"type": "Record", "attributes": {}}},
        },
        "actions": {
            "readProjectData": {
                "appliesTo": {
                    "principalTypes": ["User"],
                    "resourceTypes": ["ProjectCollection", "ProjectRecord"],
                    "context": _PROJECT_ACTION_CONTEXT,
                }
            },
            "manageProjectData": {
                "appliesTo": {
                    "principalTypes": ["User"],
                    "resourceTypes": ["ProjectRecord"],
                    "context": _PROJECT_ACTION_CONTEXT,
                }
            },
            "publishEvent": {
                "appliesTo": {
                    "principalTypes": ["Client"],
                    "resourceTypes": ["EventEnvelope"],
                    "context": _PROJECT_ACTION_CONTEXT,
                }
            },
            "registerHub": {
                "appliesTo": {
                    "principalTypes": ["Client"],
                    "resourceTypes": ["Hub"],
                    "context": _PROJECT_ACTION_CONTEXT,
                }
            },
        },
    }
}


def _cedarpy():
    """Import cedarpy (the Rust Cedar engine) or None when absent."""
    try:
        import cedarpy

        return cedarpy
    except ImportError:
        return None


def _build_cedar_engine():
    """Build the real-Cedar engine handles for the deployed policy set.

    Returns ``(policy_set, schema, entities)`` or raises. The policy text needs
    two semantics-preserving rewrites for cedarpy 4.x's standalone parser (the
    Verified Permissions single-namespace binding does not exist there):
    (1) bare ``User``/``Client`` type references are namespace-qualified to
    ``GalaxyIdentity::User``/``GalaxyIdentity::Client``; (2) an entity-type
    resource scope is rewritten to the wildcard ``resource`` plus a
    ``resource is <type>`` when-clause — the two forms are equivalent in Cedar,
    and cedarpy's parser rejects entity-type scopes in the principal/resource
    positions.
    """
    import json
    import re

    from cedarpy import Entities, PolicySet, Schema

    text = _DEPLOYED_POLICY_TEXT
    # (1) Namespace-qualify the bare entity-type references (the lookbehind
    # keeps already-qualified `GalaxyIdentity::User` untouched).
    text = re.sub(r"(?<!:)\bUser\b", "GalaxyIdentity::User", text)
    text = re.sub(r"(?<!:)\bClient\b", "GalaxyIdentity::Client", text)
    # (2) Rewrite the entity-type resource scopes to the wildcard form.
    pattern = re.compile(
        r'permit\(principal,\s*(action == GalaxyIdentity::Action::"\w+",\s*)'
        r"GalaxyIdentity::(ProjectCollection|ProjectRecord)\)\s*"
        r"when\s*\{(.+?)\}\s*;",
        re.DOTALL,
    )

    def _rewrite(match: re.Match[str]) -> str:
        action, entity_type, when = match.group(1), match.group(2), match.group(3)
        return (
            f"permit(principal, {action}resource) "
            f"when {{ resource is GalaxyIdentity::{entity_type} &&{when} }};"
        )

    text = pattern.sub(_rewrite, text)

    policy_set = PolicySet.from_str(text)
    schema = Schema.from_json_str(json.dumps(_CEDAR_SCHEMA))
    entities = [
        {
            "uid": {"__entity": {"type": "GalaxyIdentity::User", "id": "pm-1"}},
            "attrs": {"roles": ["customerProjectManager"]},
            "parents": [],
        },
        {
            "uid": {"__entity": {"type": "GalaxyIdentity::User", "id": "ops-1"}},
            "attrs": {"roles": ["orderOperations"]},
            "parents": [],
        },
        {
            "uid": {"__entity": {"type": "GalaxyIdentity::User", "id": "admin-1"}},
            "attrs": {"roles": ["admin"]},
            "parents": [],
        },
        {
            "uid": {
                "__entity": {
                    "type": "GalaxyIdentity::Client",
                    "id": PM_M2M_CLIENT_ID,
                }
            },
            "attrs": {},
            "parents": [],
        },
        {
            "uid": {
                "__entity": {
                    "type": "GalaxyIdentity::Client",
                    "id": "client-someone-else-m2m",
                }
            },
            "attrs": {},
            "parents": [],
        },
    ]
    entity_handles = Entities.from_json_str(json.dumps(entities), schema)
    return policy_set, schema, entity_handles


def _cedar_decide(
    policy_set: Any,
    schema: Any,
    entities: Any,
    *,
    principal_type: str,
    principal_id: str,
    action: str,
    resource_type: str,
    resource_id: str = "collection",
    context: dict[str, Any] | None = None,
) -> str:
    from cedarpy import is_authorized

    request = {
        "principal": f'GalaxyIdentity::{principal_type}::"{principal_id}"',
        "action": f'GalaxyIdentity::Action::"{action}"',
        "resource": f'GalaxyIdentity::{resource_type}::"{resource_id}"',
        # cedarpy requires the declared context attributes to be present on
        # every request; the policies that do not reference them ignore them.
        "context": {
            "assignedCustomers": [],
            "targetCustomer": "",
            "sourceComponent": "",
            **(context or {}),
        },
    }
    decision = is_authorized(request, policy_set, entities, schema).decision
    # cedarpy returns a ``Decision`` enum (``Decision.Allow``); normalise to the
    # bare name ("Allow"/"Deny"/"NoDecision").
    return str(getattr(decision, "name", decision))


@pytest.mark.skipif(
    _cedarpy() is None,
    reason="real-Cedar verification needs cedarpy: uv run --with cedarpy pytest tests/security",
)
def test_real_cedar_pm_scoping_and_publish_binding() -> None:
    """The **real Cedar engine** (cedarpy, the Rust Cedar reference
    implementation) evaluates the deployed policy text: the PM record permits
    are scoped to assigned customers (T1/T2), and the named-Client publish
    binding lets the project-management M2M client through and denies any other
    Client (T8)."""
    policy_set, schema, entities = _build_cedar_engine()

    # T1/T2 — the PM record permits are scoped to assigned customers.
    assigned_read = _cedar_decide(
        policy_set,
        schema,
        entities,
        principal_type="User",
        principal_id="pm-1",
        action="readProjectData",
        resource_type="ProjectRecord",
        resource_id="proj-1",
        context={"assignedCustomers": ["c-1"], "targetCustomer": "c-1"},
    )
    unassigned_read = _cedar_decide(
        policy_set,
        schema,
        entities,
        principal_type="User",
        principal_id="pm-1",
        action="readProjectData",
        resource_type="ProjectRecord",
        resource_id="proj-2",
        context={"assignedCustomers": ["c-1"], "targetCustomer": "c-2"},
    )
    assigned_manage = _cedar_decide(
        policy_set,
        schema,
        entities,
        principal_type="User",
        principal_id="pm-1",
        action="manageProjectData",
        resource_type="ProjectRecord",
        resource_id="proj-1",
        context={"assignedCustomers": ["c-1"], "targetCustomer": "c-1"},
    )
    unassigned_manage = _cedar_decide(
        policy_set,
        schema,
        entities,
        principal_type="User",
        principal_id="pm-1",
        action="manageProjectData",
        resource_type="ProjectRecord",
        resource_id="proj-2",
        context={"assignedCustomers": ["c-1"], "targetCustomer": "c-2"},
    )
    assert assigned_read == "Allow"
    assert unassigned_read == "Deny"
    assert assigned_manage == "Allow"
    assert unassigned_manage == "Deny"

    # T8 — the named-Client publish binding.
    pm_publish = _cedar_decide(
        policy_set,
        schema,
        entities,
        principal_type="Client",
        principal_id=PM_M2M_CLIENT_ID,
        action="publishEvent",
        resource_type="EventEnvelope",
        resource_id="env-1",
        context={"sourceComponent": "project-management"},
    )
    other_publish = _cedar_decide(
        policy_set,
        schema,
        entities,
        principal_type="Client",
        principal_id="client-someone-else-m2m",
        action="publishEvent",
        resource_type="EventEnvelope",
        resource_id="env-1",
        context={"sourceComponent": "project-management"},
    )
    assert pm_publish == "Allow"
    assert other_publish == "Deny"

    # The admin permit covers everything.
    admin = _cedar_decide(
        policy_set,
        schema,
        entities,
        principal_type="User",
        principal_id="admin-1",
        action="manageProjectData",
        resource_type="ProjectRecord",
        resource_id="proj-2",
    )
    assert admin == "Allow"


def test_cedar_policy_text_matches_the_stack() -> None:
    """Guard against drift: the policy statements mirrored in this module must
    match the ones the ``Galaxy-dev-ProjectManagement`` stack deploys. If the
    stack changes a statement, this test fails and the mirror must be
    updated."""
    stack = (ROOT / "infra" / "lib" / "project-management-stack.ts").read_text()
    # Each deployed statement's distinctive fragment must be present in the
    # stack source (the mirror is a faithful copy, modulo whitespace).
    fragments = [
        'principal.roles.contains("customerProjectManager")',
        "context.assignedCustomers.contains(context.targetCustomer)",
        'principal.roles.contains("orderOperations")',
        'principal == Client::"${props.m2mClientId}"',
        'context.sourceComponent == "project-management"',
    ]
    for fragment in fragments:
        assert fragment in stack, (
            f"the deployed policy set drifted — {fragment!r} is no longer in "
            "infra/lib/project-management-stack.ts; update _DEPLOYED_POLICY_TEXT"
        )
"""Contract test: the project-management API vs contracts/openapi/project-management.yaml.

Task 8.1 of add-project-management-core, extended by task 8.1 of
add-project-reporting-and-appointments. Schemathesis drives the real
``project_management.router.handler`` (via the WSGI adapter in
``project_management_wsgi.py``) with generated requests and validates every
response against the OpenAPI contract: status-code conformance, content type,
TMF ``Error`` bodies, the ``CustomerProject`` / ``ProjectSite`` /
``Milestone`` / ``RaItem`` / ``ProjectTask`` / ``Appointment`` /
``StatusReport`` / ``JeopardySummary`` / ``StatusReportExportResult`` resource
schemas, the TMF630 conventions (``offset``/``limit`` paging with
``X-Total-Count`` / ``X-Result-Count``, ``fields=`` selection, the required
``Idempotency-Key`` on the nine commands) and the closed command payloads
(``additionalProperties: false`` — T3).

The nine add-project-reporting-and-appointments operations
(``listAppointment``, ``getAppointment``, ``createAppointment``,
``patchAppointment``, ``getJeopardySummary``, ``listStatusReport``,
``generateStatusReport``, ``getStatusReport``, ``exportStatusReport``) run
through the same generated-case conformance plus the explicit shape tests
below (the appointment lifecycle, the jeopardy roll-up, the report
generate/export legs, the presigned-URL shape and TTL).

The harness runs a **healthy admin** configuration (see
``project_management_wsgi.py``): a verified admin caller is injected in place
of JWT verification and the policy client returns ``ALLOW`` by default. The
paths that are therefore **unreachable in this harness** — and covered by the
unit and security suites instead — are:

- **401** (tampered / expired / wrong-audience tokens): the harness answers a
  *missing* bearer token with the TMF 401 ``MissingToken`` (the deployed
  behaviour, exercised here and in the explicit shape test below), but the
  token's content is not verified. ``packages/py-common/tests/test_auth.py``
  and ``test_handler.py`` cover the rest;
  ``services/project-management/tests/test_router.py``
  (``test_unauthenticated_request_is_refused_tmf_shape_no_data``) covers the
  router wiring;
- **403 / 503** (policy deny / policy service unavailable): the explicit
  shape tests below script the policy fake (``set_policy``) and assert the
  TMF shapes through the real router; the **real-Cedar** verification of the
  deployed policy set (T1/T2/T8 — assigned PM allowed, unassigned PM 403 with
  no data on all 25 ops, named-Client publish binding) is
  ``tests/security/test_project_management_security.py`` (the #6 sixteen) and
  ``tests/security/test_project_reporting_security.py`` (the nine new ops);
- **PM row-filtering**: the harness caller is an admin (no row-filter); the
  PM scoping legs are the security suite (deployed-policy semantics +
  real-Cedar) and the real-AWS integration suite (task 8.3, post-deploy).

The explicit (non-Schemathesis) tests below pin the deterministic shapes the
generated cases cannot guarantee: every error status (400/401/403/404/409/503),
the closed command payloads (T3 mass-assignment keys → 400 naming the key),
the required ``Idempotency-Key`` (``MissingIdempotencyKey``) and its replay,
the paging headers, ``fields=`` allow-lists, the merge-patch content type and
the correlation-id substitution rule (m-0139). Each maps to a spec-delta
scenario or a threat-model mitigation (see factory/test-report.md).

Run (from the repository root; schemathesis is provided ephemerally so the
committed lockfiles stay untouched)::

    uv run --with schemathesis pytest tests/contract/test_project_management_contract.py -q

After the dev deployment (task 9.1) the same contract can be exercised
against the deployed endpoint::

    uv run --with schemathesis schemathesis run contracts/openapi/project-management.yaml \
        --url "$(node -e 'const o=require("./infra/cdk-outputs.dev.json");console.log(o["Galaxy-dev-ProjectManagement"]["ApiEndpoint"])')" \
        --checks all --header "Authorization=Bearer $TOKEN"
"""

from __future__ import annotations

import json
import os
from typing import Any

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

from hypothesis import settings as _hypothesis_settings
from project_management_wsgi import (
    ADMIN_CALLER,
    CUSTOMER_A,
    CUSTOMER_B,
    DISABLED_SUB,
    DUE_TS,
    GROUP_ADMIN_CALLER,
    GROUP_ADMIN_SUB,
    GROUP_G1_ID,
    GROUP_G1_NAME,
    GROUP_G2_ID,
    GROUP_G2_NAME,
    GROUP_MEMBER_CALLER,
    GROUP_MEMBER_SUB,
    IDEMPOTENCY_TABLE,
    INTERNAL_READ_ONLY_CALLER,
    INTERNAL_READ_ONLY_SUB,
    MS_A_ID,
    ORDER_OPERATIONS_CALLER,
    PGM_CALLER,
    PGM_SUB,
    PM_CALLER,
    PM_NOEMAIL_SUB,
    PM_RECORDED_SUB,
    PM_SECOND_SUB,
    PROJ_A_ID,
    PROJ_B_ID,
    RA_1_ID,
    SEED_TS,
    SITE_A1_ID,
    SITE_A2_ID,
    SITE_B1_ID,
    TASK_1_ID,
    app,
    audit_rows,
    call,
    caller_injection,
    dsql,
    idempotency_table_env,
    order_client,
    outbox_rows,
    policy_calls,
    published_envelopes,
    reset_harness,
    reset_upload_policy_reader,
    s3,
    seed_directory_user,
    seed_group,
    seed_group_project,
    seed_project,
    seed_rows,
    set_caller,
    set_policy,
    set_upload_policy,
    ssm,
    table_rows,
)
from schemathesis.pytest import parametrize
from schemathesis.specs.openapi.checks import (
    ignored_auth,
    positive_data_acceptance,
    unsupported_method,
)

# test-4 (identity precedent) — deterministic case generation. Schemathesis
# drives hypothesis; with a random seed the generated cases (and therefore
# which checks fire) change on every run, which made the suite a flaky gate.
# derandomize derives the seed from the test id, database=None stops replaying
# stale stored examples, and deadline=None keeps slow generated cases from
# tripping hypothesis's timer.
_hypothesis_settings.register_profile(
    "galaxy-contract",
    derandomize=True,
    database=None,
    deadline=None,
)
_hypothesis_settings.load_profile("galaxy-contract")

BASE = "/tmf-api/projectManagement/v5"
CUSTOMER_PROJECTS = f"{BASE}/customerProject"
PROJECT_SITES = f"{BASE}/projectSite"
MILESTONES = f"{BASE}/milestone"
RA_ITEMS = f"{BASE}/raItem"
PROJECT_TASKS = f"{BASE}/projectTask"
APPOINTMENTS = f"{BASE}/appointment"
STATUS_REPORTS = f"{BASE}/statusReport"
# add-project-documents-and-notes — the document/note surfaces.
DOCUMENTS = f"{BASE}/document"
DOCUMENT_TYPES = f"{BASE}/documentType"
DOCUMENT_UPLOAD_POLICY = f"{BASE}/documentUploadPolicy"
DOCUMENT_REQUIREMENTS = f"{BASE}/documentRequirement"
DOCUMENT_REQUIREMENT_STATUS = f"{BASE}/documentRequirementStatus"
NOTES = f"{BASE}/note"
# add-project-hierarchy-model (F-01) — the order-scoped internal release view.
ORDER_RELEASE_VIEWS = f"{BASE}/order"

#: Fixed ids for the new resources (the harness seeds no document/note/
#: requirement rows — the tests create them through the API; these stand-in ids
#: are only used for the 401/404 legs, which answer before any lookup).
APPT_ID = "a6000000-0000-4000-8000-0000000000a1"
#: An order id linked to PROJECT A (seeded inside the 200 test) and an unknown
#: one (the 404 leg).
ORDER_LINKED_ID = "a1000000-0000-4000-8000-000000000111"
ORDER_UNKNOWN_ID = "a1000000-0000-4000-8000-000000000199"
REPORT_ID = "b7000000-0000-4000-8000-0000000000b1"
DOC_ID = "c8000000-0000-4000-8000-0000000000c1"
NOTE_ID = "d9000000-0000-4000-8000-0000000000d1"
REQUIREMENT_ID = "e1000000-0000-4000-8000-0000000000e1"


def _clear_idempotency_table() -> None:
    """Empty the moto-backed idempotency table between tests.

    The idempotency gateway keys its records on the effective key (handler +
    principal + hash of the ``Idempotency-Key`` value). Without this reset a
    key generated for one operation can replay another operation's stored
    response, so one operation's result leaks into another's.
    """
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    table = os.environ["IDEMPOTENCY_TABLE_NAME"]
    # delete_item requires only the key-schema attributes, not the whole scanned
    # item. Read the key schema once and project each item onto it.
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
def _moto_idempotency_table() -> None:
    """A moto-backed DynamoDB idempotency table for the whole module.

    Every command (the six create/patch operations) carries the
    contract-required ``Idempotency-Key`` header, so the idempotency gateway
    persists its records here. The table name is module-private
    (``galaxy-idempotency-pm-contract``, the harness constant) and isolated
    from the other harnesses'; the env var is restored on teardown so the
    other contract modules keep their own configuration.
    """
    import boto3
    from moto import mock_aws

    global _moto_idempotency_active
    with idempotency_table_env(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        _moto_idempotency_active = True
        try:
            yield
        finally:
            _moto_idempotency_active = False


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    """Fresh seeded DSQL + an empty idempotency table before every test.

    Each parametrized test is one operation; giving it a clean inventory and
    an empty idempotency store removes the cross-operation state that made the
    suite's failures depend on run order.
    """
    reset_harness()
    _clear_idempotency_table()


@pytest.fixture(autouse=True)
def _active_caller_injection() -> Any:
    """Re-apply the project-management caller injection for this test.

    The m-0200 lesson: every contract harness replaces
    ``galaxy_common.handler.authenticate`` with its own fake, and the
    **last-imported** harness wins process-wide. In a combined
    ``pytest tests/contract -k project_management`` run another component's
    harness may be imported after this one, so without re-applying the
    project-management injection the tests would run under another
    component's injected principal (the PM row-filter and the ``created_by``
    provenance would see the wrong caller). This fixture re-applies the
    project-management injection for the wrapped test and restores the
    previous one afterwards.
    """
    with caller_injection():
        yield


#: True only while this module's moto-backed idempotency table is active. The
#: ``before_call`` hook below is registered globally (Schemathesis hooks are
#: process-wide), so it also fires for the other contract test modules, which
#: have their own table configuration; the flag keeps the hook a no-op there
#: instead of letting boto3 reach real AWS or clear their store.
_moto_idempotency_active = False


@schemathesis.hook
def before_call(ctx: object, case: object, **_kwargs: object) -> None:
    """Empty the idempotency store before every generated case.

    The function-scoped fixture above resets state once per *operation*, but
    Schemathesis drives Hypothesis, which runs many generated cases inside
    that one test. A negative case derived from a positive one inherits its
    ``Idempotency-Key``; without a per-case reset the gateway replays the
    stored result for the invalid body, tripping ST201 even though the handler
    correctly rejects it. Clearing the store per case makes every generated
    case evaluate independently, which is what a conformance suite needs —
    idempotency replay semantics are covered by the explicit tests below and
    the unit tests, not here.

    Gated on ``_moto_idempotency_active``: the hook is global, so it also
    fires for the other contract test modules, which have no moto mock under
    this module's table name.
    """
    if not _moto_idempotency_active:
        return
    _clear_idempotency_table()


# The harness serves the contract at /openapi.json (see project_management_wsgi.py);
# from_wsgi loads the spec through the app itself.
schema = schemathesis.openapi.from_wsgi("/openapi.json", app)


@parametrize(project_management=schema)
def test_project_management_api_conforms_to_contract(case) -> None:
    """Every generated request must answer per the contract.

    Schemathesis validates status-code conformance, content type, the TMF
    ``Error`` schema on failure responses, and the resource schemas
    (``CustomerProject``, ``ProjectSite``, ``Milestone``, ``RaItem``,
    ``ProjectTask``) on success responses — including the paging headers
    (``X-Total-Count`` / ``X-Result-Count``) and the closed command payloads
    (``additionalProperties: false`` — T3: a generated unknown key must be
    answered with a declared status, never silently applied).

    ``unsupported_method`` is excluded: it enforces the RFC convention
    (405 + ``Allow`` header) for undeclared methods, but this platform's
    method gating lives at the router, which answers a TMF-shaped 404 for
    undeclared methods on a known route family (asserted in
    ``services/project-management/tests/test_router.py``
    (``test_unknown_method_on_a_known_route_is_tmf_404``)).

    ``ignored_auth`` is excluded: it flags an API that answers 200 to an
    obviously invalid generated token. The harness injects a verified caller
    and deliberately does not verify the token's content (JWT verification is
    proven in ``packages/py-common/tests/test_auth.py``); a *missing* bearer
    token is still answered with the TMF 401 ``MissingToken`` (the deployed
    behaviour), so the negative-auth path is exercised — only the
    "accepts a garbage token" heuristic is unreachable here by design.

    ``positive_data_acceptance`` (ST202) is excluded for **every** operation
    (the party-account/product-ordering precedent): its premise — every
    schema-valid request is accepted — does not hold for this API.
    (1) The lookup operations take a generated ``{id}`` (a free string,
    ``minLength: 1``) that references no seeded record, and the handler
    correctly answers a TMF 404 naming the id (no reference is ever invented);
    (2) ``fields=`` is a free-form string whose allow-list the handler
    enforces (an unknown attribute is a correct 400); (3) the command payloads
    are closed and domain-validated — a schema-valid body can still reference
    a non-existent project (correct 404) or an invalid ``raType``/``state``
    (correct 400). The referential and domain validation is covered by the
    explicit tests below and ``services/project-management/tests/``.
    """
    case.call_and_validate(
        excluded_checks=[unsupported_method, ignored_auth, positive_data_acceptance]
    )


# ===========================================================================
# Explicit shape tests — the deterministic pins the generated cases cannot
# guarantee (each maps to a spec scenario or threat-model mitigation).
# ===========================================================================


def _assert_tmf_error(result: object, status: int) -> None:
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict)
    assert result.body.get("code"), "TMF Error.code must be non-empty"
    assert result.body.get("reason"), "TMF Error.reason must be non-empty"


# --- T12 (extended): exactly the 87 contracted operations ---------------------

_SPEC_PATH = (
    __import__("pathlib").Path(__file__).resolve().parents[2]
    / "contracts"
    / "openapi"
    / "project-management.yaml"
)

#: The nine add-project-reporting-and-appointments operations (task 1.1).
_ROADMAP7_OPERATIONS = {
    "listAppointment",
    "getAppointment",
    "createAppointment",
    "patchAppointment",
    "getJeopardySummary",
    "listStatusReport",
    "generateStatusReport",
    "getStatusReport",
    "exportStatusReport",
}

#: The four add-four-date-model PM forecast-override operations.
_FOUR_DATE_OPERATIONS = {
    "setMilestoneForecastOverride",
    "clearMilestoneForecastOverride",
    "setSiteServiceForecastOverride",
    "clearSiteServiceForecastOverride",
}

#: The seventeen add-project-documents-and-notes operations (tasks 1.1/4.x —
#: the document, note and requirement-configuration surfaces).
_DOCUMENTS_OPERATIONS = {
    "listDocument",
    "getDocument",
    "createDocument",
    "listDocumentVersion",
    "getDocumentVersion",
    "getDocumentContent",
    "createDocumentUploadIntent",
    "listDocumentType",
    "getDocumentUploadPolicy",
    "listDocumentRequirement",
    "createDocumentRequirement",
    "deleteDocumentRequirement",
    "getDocumentRequirementStatus",
    "listNote",
    "getNote",
    "createNote",
    "deleteNote",
}

#: The fifteen add-project-hierarchy-model operations (tasks 2.1/2.2/2.3 and
#: the F-01 order-scoped release view — the rollout-group, release and
#: internal release-view surfaces; the release-aware ``projectSite`` reads
#: extend the delivered operations and are not new operations).
_HIERARCHY_OPERATIONS = {
    "listRolloutGroup",
    "createRolloutGroup",
    "getRolloutGroup",
    "updateRolloutGroup",
    "assignRolloutGroupManager",
    "assignRolloutGroupSite",
    "removeRolloutGroupSite",
    "listRelease",
    "createRelease",
    "getRelease",
    "addReleaseSite",
    "removeReleaseSite",
    "releaseRelease",
    "getProjectReleaseView",
    "getOrderProjectReleaseView",
}

#: The two add-project-assignment-through-user-groups operations (contract
#: 1.6.0): the group queue read and the eligible-target list.
_ASSIGN_THROUGH_GROUPS_OPERATIONS = {
    "listGroupQueue",
    "listAssignmentTarget",
}


def test_exactly_ninety_one_operations_including_the_new_ones() -> None:
    """T12 (#7 boundary, extended): the contract exposes exactly the 93
    operations — the #6 sixteen, the nine appointment/jeopardy/report
    operations of add-project-reporting-and-appointments, the seventeen
    document/note operations of add-project-documents-and-notes, the four
    forecast-override operations of add-four-date-model, the
    fifteen rollout-group/release/release-view operations of
    add-project-hierarchy-model (including the F-01 order-scoped
    ``getOrderProjectReleaseView``) and the two
    assign-projects-through-user-groups operations (``listGroupQueue`` and
    ``listAssignmentTarget``, contract 1.6.0).

    The count pin was lifted from xfail (board m-2010 / m-2015) by the
    add-project-documents-and-notes test stage, re-pinned to 86 by the
    add-project-hierarchy-model test stage, re-pinned to 87 for the
    review-cycle-1 contract amendment (F-01) and re-pinned to 93 for
    assign-projects-through-user-groups (additive: +2 operations; the PM
    router implements every path — the contract-ahead-of-router xfail set in
    ``tests/contract/conftest.py`` is empty)."""
    import yaml

    document = yaml.safe_load(_SPEC_PATH.read_text())
    operations: list[tuple[str, str, str | None]] = []
    for path, item in document["paths"].items():
        for method, op in item.items():
            if method in ("get", "post", "patch", "put", "delete"):
                operations.append((path, method, op.get("operationId")))
    assert len(operations) == 93, f"expected 93 operations, got {len(operations)}"
    operation_ids = {operation_id for _, _, operation_id in operations}
    missing = (
        _ROADMAP7_OPERATIONS
        | _DOCUMENTS_OPERATIONS
        | _FOUR_DATE_OPERATIONS
        | _HIERARCHY_OPERATIONS
        | _ASSIGN_THROUGH_GROUPS_OPERATIONS
    ) - operation_ids
    assert not missing, f"the contract is missing the new operations: {sorted(missing)}"


# --- 401: unauthenticated requests are refused (spec scenario) --------------


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", CUSTOMER_PROJECTS),
        ("POST", CUSTOMER_PROJECTS),
        ("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}"),
        ("PATCH", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}"),
        ("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/jeopardySummary"),
        ("GET", PROJECT_SITES),
        ("GET", f"{PROJECT_SITES}/a1000000-0000-4000-8000-000000000011"),
        ("GET", MILESTONES),
        ("GET", f"{MILESTONES}/a1000000-0000-4000-8000-000000000301"),
        ("GET", RA_ITEMS),
        ("POST", RA_ITEMS),
        ("GET", f"{RA_ITEMS}/{RA_1_ID}"),
        ("PATCH", f"{RA_ITEMS}/{RA_1_ID}"),
        ("GET", PROJECT_TASKS),
        ("POST", PROJECT_TASKS),
        ("GET", f"{PROJECT_TASKS}/{TASK_1_ID}"),
        ("PATCH", f"{PROJECT_TASKS}/{TASK_1_ID}"),
        # add-project-reporting-and-appointments — the nine new operations.
        ("GET", APPOINTMENTS),
        ("POST", APPOINTMENTS),
        ("GET", f"{APPOINTMENTS}/{APPT_ID}"),
        ("PATCH", f"{APPOINTMENTS}/{APPT_ID}"),
        ("GET", STATUS_REPORTS),
        ("POST", STATUS_REPORTS),
        ("GET", f"{STATUS_REPORTS}/{REPORT_ID}"),
        ("POST", f"{STATUS_REPORTS}/{REPORT_ID}/export"),
        # add-project-documents-and-notes — the document/note operations.
        ("GET", DOCUMENTS),
        ("POST", DOCUMENTS),
        ("POST", f"{BASE}/document/uploadIntent"),
        ("GET", f"{DOCUMENTS}/{DOC_ID}"),
        ("GET", f"{DOCUMENTS}/{DOC_ID}/versions"),
        ("POST", f"{DOCUMENTS}/{DOC_ID}/content"),
        ("GET", DOCUMENT_TYPES),
        ("GET", DOCUMENT_UPLOAD_POLICY),
        ("GET", DOCUMENT_REQUIREMENTS),
        ("POST", DOCUMENT_REQUIREMENTS),
        ("GET", DOCUMENT_REQUIREMENT_STATUS),
        ("GET", NOTES),
        ("POST", NOTES),
        ("GET", f"{NOTES}/{NOTE_ID}"),
        ("DELETE", f"{NOTES}/{NOTE_ID}"),
        # add-project-hierarchy-model (F-01) — the order-scoped release view.
        ("GET", f"{ORDER_RELEASE_VIEWS}/{ORDER_UNKNOWN_ID}/releaseView"),
    ],
)
def test_unauthenticated_request_is_rejected_with_tmf_401(
    method: str, path: str
) -> None:
    """Spec: 'Unauthenticated request is refused' — 401 with a TMF-shaped
    body on every one of the 25 operations; no project data is disclosed."""
    result = call(method, path, headers={"Authorization": None})
    _assert_tmf_error(result, 401)
    assert result.body.get("reason") == "MissingToken"


# --- 404: missing project returns 404 (spec scenario) ------------------------


def test_missing_project_returns_404_naming_the_id() -> None:
    """Spec: 'Missing project returns 404' — the 404 names the id; nothing is
    invented."""
    unknown = "99999999-0000-4000-8000-000000000099"
    result = call("GET", f"{CUSTOMER_PROJECTS}/{unknown}")
    _assert_tmf_error(result, 404)
    assert unknown in result.body["message"]


def test_malformed_id_is_404_before_any_query() -> None:
    """T4: a malformed ``{id}`` is validated **before** the query — a TMF 404
    and no SQL is issued for it."""
    before = len(dsql().executed)
    result = call("GET", f"{CUSTOMER_PROJECTS}/not-a-uuid")
    _assert_tmf_error(result, 404)
    assert len(dsql().executed) == before, "no query runs for a malformed id"


# --- 400: closed command payloads (T3 mass assignment) -----------------------


@pytest.mark.parametrize(
    "key",
    ["id", "customerExternalId", "externalId", "source"],
)
def test_non_patchable_field_is_rejected_naming_it(key: str) -> None:
    """Spec: 'Non-patchable field is rejected' — a PATCH attempting to change
    the project's id or customer reference is 400 naming the key, and the
    project is unchanged."""
    result = call(
        "PATCH",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}",
        headers={"Idempotency-Key": f"key-nonpatch-{key}"},
        json_body={key: "hijacked", "name": "unchanged?"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(result, 400)
    assert key in result.body["message"], "the message names the offending key"
    fetched = call("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}")
    assert fetched.body["name"] == "Acme enterprise rollout", "project unchanged"
    assert fetched.body["customerExternalId"] == "c-1", "project unchanged"


def test_create_with_unknown_field_is_rejected() -> None:
    """T3: the create payload is closed — an unknown key is 400 and nothing is
    created."""
    result = call(
        "POST",
        CUSTOMER_PROJECTS,
        headers={"Idempotency-Key": "key-create-unknown"},
        json_body={
            "customerExternalId": "c-1",
            "name": "Sneaky",
            "source": "orderFeed",
        },
    )
    _assert_tmf_error(result, 400)
    assert "source" in result.body["message"]


# --- 400: required Idempotency-Key (AGENTS.md §8.2) --------------------------


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("POST", CUSTOMER_PROJECTS, {"customerExternalId": "c-1", "name": "P"}),
        (
            "PATCH",
            f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}",
            {"name": "Renamed"},
        ),
        (
            "POST",
            RA_ITEMS,
            {
                "customerProjectId": str(PROJ_A_ID),
                "raType": "risk",
                "title": "T",
                "owner": "pm-1",
            },
        ),
        ("PATCH", f"{RA_ITEMS}/{RA_1_ID}", {"title": "T2"}),
        (
            "POST",
            PROJECT_TASKS,
            {
                "customerProjectId": str(PROJ_A_ID),
                "title": "T",
                "owner": "pm-1",
            },
        ),
        ("PATCH", f"{PROJECT_TASKS}/{TASK_1_ID}", {"title": "T2"}),
        # add-project-reporting-and-appointments — the three new commands.
        (
            "POST",
            APPOINTMENTS,
            {
                "customerProjectId": str(PROJ_A_ID),
                "validFor": {
                    "start": "2027-02-10T09:00:00Z",
                    "end": "2027-02-10T11:00:00Z",
                },
            },
        ),
        ("PATCH", f"{APPOINTMENTS}/{APPT_ID}", {"status": "confirmed"}),
        ("POST", STATUS_REPORTS, {"customerProjectId": str(PROJ_A_ID)}),
        # add-project-documents-and-notes — the four new commands.
        (
            "POST",
            f"{BASE}/document/uploadIntent",
            {
                "name": "SOW-2027",
                "documentType": "sow",
                "customerProjectId": str(PROJ_A_ID),
                "mimeType": "application/pdf",
                "sizeBytes": 1024,
                "fileName": "sow.pdf",
            },
        ),
        (
            "POST",
            DOCUMENTS,
            {
                "uploadId": DOC_ID,
                "name": "SOW-2027",
                "documentType": "sow",
                "customerProjectId": str(PROJ_A_ID),
                "mimeType": "application/pdf",
                "sizeBytes": 1024,
                "fileName": "sow.pdf",
            },
        ),
        (
            "POST",
            DOCUMENT_REQUIREMENTS,
            {
                "productSpecificationRef": "ps-1",
                "documentType": "sow",
                "enabled": True,
            },
        ),
        ("POST", NOTES, {"text": "hello", "customerProjectId": str(PROJ_A_ID)}),
    ],
)
def test_command_without_idempotency_key_is_400(
    method: str, path: str, body: dict
) -> None:
    """AGENTS.md §8.2: the commands require an ``Idempotency-Key`` —
    missing → 400 ``MissingIdempotencyKey``."""
    result = call(
        method,
        path,
        json_body=body,
        content_type=(
            "application/merge-patch+json" if method == "PATCH" else "application/json"
        ),
    )
    _assert_tmf_error(result, 400)
    assert result.body.get("reason") == "MissingIdempotencyKey"


# --- 403 / 503: the scripted policy shapes -----------------------------------


def test_policy_deny_is_403_tmf_shape_no_data() -> None:
    """The contract's 403 ``Forbidden`` shape on a gated read — no item data
    (the real-Cedar decisions are the security suite's job)."""
    set_policy(decision="EXPLICIT_DENY")
    result = call("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}")
    _assert_tmf_error(result, 403)
    assert "name" not in result.body, "no item data on a denial"


def test_policy_unavailable_fails_closed_503() -> None:
    """The contract's 503 ``PolicyServiceUnavailable`` shape — fail closed,
    never access."""
    set_policy(raises=RuntimeError("VP timeout"))
    result = call("GET", CUSTOMER_PROJECTS)
    _assert_tmf_error(result, 503)
    assert result.body.get("reason") == "PolicyServiceUnavailable"


# --- 200 shapes: paging headers, fields=, merge-patch ------------------------


def test_collection_retrieval_carries_paging_headers() -> None:
    """Spec: 'Collection retrieval carries paging headers' — ``offset=0`` +
    ``limit=1`` → 200 with ``X-Total-Count`` / ``X-Result-Count`` matching the
    result set."""
    result = call("GET", f"{CUSTOMER_PROJECTS}?offset=0&limit=1")
    assert result.status == 200
    assert result.headers["x-total-count"] == "2"
    assert result.headers["x-result-count"] == "1"
    assert len(result.body) == 1


def test_fields_selection_and_unknown_attribute() -> None:
    """TMF630: ``fields=`` selection returns the identity fields, the
    resource's contract ``required`` attributes and the selected attribute
    (product-ordering convention — PM-DEFECT-1 fix); an unknown attribute is
    a 400 naming it (T3)."""
    result = call("GET", f"{CUSTOMER_PROJECTS}?fields=name")
    assert result.status == 200
    item = result.body[0]
    assert {"id", "href", "@type", "name"} <= set(item)
    # The CustomerProject ``required`` attributes survive the projection
    # (the contract stays satisfiable under ``fields=``).
    assert {"customerExternalId", "state", "source"} <= set(item)

    unknown = call("GET", f"{CUSTOMER_PROJECTS}?fields=totallyUnknown")
    _assert_tmf_error(unknown, 400)
    assert "totallyUnknown" in unknown.body["message"]


def test_fields_selection_preserves_required_attributes() -> None:
    """TMF630 ``fields=`` conformance — **PM-DEFECT-1 reproduction** (owner:
    backend-developer).

    The contract declares ``fields=`` as an enum of every attribute **and** a
    ``required`` list on each resource schema, so a ``fields=id`` request is a
    valid request whose response must still carry every ``required`` attribute.
    The handler's projection (``reads.py`` ``_IDENTITY_FIELDS``) keeps only
    ``id``/``href``/``@type`` and strips the required attributes, so the
    response violates the contract's own schema (Schemathesis ST108 on the
    five list operations).

    This reads each resource's ``required`` list from the contract and asserts
    it survives a ``fields=id`` selection. It is **fix-direction-agnostic**: it
    passes whether the fix keeps the required fields in the handler (the
    product-ordering convention — "identity + required fields always survive
    the projection") or relaxes the contract's ``required`` list (the
    party-account convention). Currently red until PM-DEFECT-1 is fixed.
    """
    import yaml

    document = yaml.safe_load(_SPEC_PATH.read_text())
    collections = [
        ("CustomerProject", f"{BASE}/customerProject"),
        ("ProjectSite", f"{BASE}/projectSite"),
        ("Milestone", f"{BASE}/milestone"),
        ("RaItem", f"{BASE}/raItem"),
        ("ProjectTask", f"{BASE}/projectTask"),
    ]
    violations: dict[str, list[str]] = {}
    for schema_name, path in collections:
        required = set(
            document["components"]["schemas"][schema_name].get("required", [])
        )
        result = call("GET", f"{path}?fields=id")
        assert result.status == 200, f"{schema_name}: {result.status} {result.body}"
        item = result.body[0] if result.body else {}
        missing = required - set(item.keys())
        if missing:
            violations[schema_name] = sorted(missing)
    assert not violations, (
        "PM-DEFECT-1: the fields= projection strips the contract's required "
        f"attributes (the response violates the resource schema): {violations}"
    )


def test_patch_uses_merge_patch_content_type() -> None:
    """The contract declares ``application/merge-patch+json`` for the PATCH
    operations — the handler accepts it and applies the patchable set."""
    result = call(
        "PATCH",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}",
        headers={"Idempotency-Key": "key-merge-patch"},
        json_body={"name": "Acme enterprise rollout — revised"},
        content_type="application/merge-patch+json",
    )
    assert result.status == 200
    assert result.body["name"] == "Acme enterprise rollout — revised"
    fetched = call("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}")
    assert fetched.body["name"] == "Acme enterprise rollout — revised"


# --- idempotent replay (spec scenarios: duplicate submissions) ---------------


def test_duplicate_command_submission_is_idempotent() -> None:
    """Spec: 'Duplicate command submission is idempotent' — the second
    submission with the same key receives the same status and body, and
    exactly one project exists."""
    body = {"customerExternalId": "c-1", "name": "Acme Phase 2"}
    first = call(
        "POST",
        CUSTOMER_PROJECTS,
        headers={"Idempotency-Key": "key-dup-pm-1"},
        json_body=body,
    )
    assert first.status == 201
    second = call(
        "POST",
        CUSTOMER_PROJECTS,
        headers={"Idempotency-Key": "key-dup-pm-1"},
        json_body=body,
    )
    assert second.status == 201
    assert second.body == first.body, "the original result is returned"
    listed = call("GET", f"{CUSTOMER_PROJECTS}?customerExternalId=c-1")
    names = [item["name"] for item in listed.body]
    assert names.count("Acme Phase 2") == 1, "exactly one project exists"


def test_duplicate_ra_item_key_returns_the_original_result() -> None:
    """Spec: 'Duplicate creation is idempotent' (RAID) — the second submission
    receives the same status and body; exactly one RAID item exists."""
    body = {
        "customerProjectId": str(PROJ_A_ID),
        "raType": "risk",
        "title": "Duplicate-key risk",
        "owner": "pm-1",
    }
    first = call(
        "POST", RA_ITEMS, headers={"Idempotency-Key": "key-dup-ra-1"}, json_body=body
    )
    assert first.status == 201
    second = call(
        "POST", RA_ITEMS, headers={"Idempotency-Key": "key-dup-ra-1"}, json_body=body
    )
    assert second.status == 201
    assert second.body == first.body
    listed = call("GET", f"{RA_ITEMS}?customerProjectId={PROJ_A_ID}")
    titles = [item["title"] for item in listed.body]
    assert titles.count("Duplicate-key risk") == 1, "exactly one RAID item"


# --- RAID/task lifecycle shapes (spec scenarios) ------------------------------


def test_risk_is_raised_and_closed_with_timestamped_transitions() -> None:
    """Spec: 'Risk is raised and closed' — create (open) then patch to
    closed; both transitions are recorded with timestamps."""
    created = call(
        "POST",
        RA_ITEMS,
        headers={"Idempotency-Key": "key-ra-lifecycle"},
        json_body={
            "customerProjectId": str(PROJ_A_ID),
            "raType": "risk",
            "title": "Access window risk",
            "owner": "pm-1",
        },
    )
    assert created.status == 201
    item_id = created.body["id"]
    assert created.body["status"] == "open"

    closed = call(
        "PATCH",
        f"{RA_ITEMS}/{item_id}",
        headers={"Idempotency-Key": "key-ra-close"},
        json_body={"status": "closed"},
        content_type="application/merge-patch+json",
    )
    assert closed.status == 200
    assert closed.body["status"] == "closed"
    transitions = closed.body["transitions"]
    assert len(transitions) == 2
    assert all(entry.get("at") for entry in transitions), "timestamps recorded"
    assert transitions[0]["to"] == "open"
    assert transitions[1]["from"] == "open" and transitions[1]["to"] == "closed"


def test_terminal_status_patch_is_409() -> None:
    """T10: a patch out of a terminal status is a 409 ``StateConflict`` and
    the resource is unchanged."""
    closed = call(
        "PATCH",
        f"{RA_ITEMS}/{RA_1_ID}",
        headers={"Idempotency-Key": "key-ra-terminal-1"},
        json_body={"status": "closed"},
        content_type="application/merge-patch+json",
    )
    assert closed.status == 200
    again = call(
        "PATCH",
        f"{RA_ITEMS}/{RA_1_ID}",
        headers={"Idempotency-Key": "key-ra-terminal-2"},
        json_body={"status": "open"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(again, 409)
    fetched = call("GET", f"{RA_ITEMS}/{RA_1_ID}")
    assert fetched.body["status"] == "closed", "resource unchanged"


# --- PM scoping shapes (the contract documents the 403 filter rule) ----------


def test_pm_filtering_by_unassigned_customer_is_403() -> None:
    """The contract's ``customerExternalId`` filter rule: a PM filtering by an
    unassigned customer is rejected 403 (the row-filter leg; the full scoping
    matrix is the security suite)."""
    from project_management_wsgi import PM_CALLER

    set_caller(PM_CALLER)
    result = call("GET", f"{CUSTOMER_PROJECTS}?customerExternalId=c-2")
    _assert_tmf_error(result, 403)


def test_admin_sees_all_customers() -> None:
    """The admin collection carries both customers' projects."""
    result = call("GET", CUSTOMER_PROJECTS)
    assert result.status == 200
    customers = {item["customerExternalId"] for item in result.body}
    assert customers == {"c-1", "c-2"}


# --- correlation id (m-0139 lesson) ------------------------------------------


def test_malformed_correlation_id_is_substituted_never_echoed() -> None:
    """The contract declares no ``maxLength`` on ``X-Correlation-Id`` — a
    malformed value is **substituted** with a fresh id, never echoed (the
    m-0139 lesson)."""
    hostile = "bad id with spaces and 'quotes'; DROP TABLE"
    result = call("GET", CUSTOMER_PROJECTS, headers={"X-Correlation-Id": hostile})
    assert result.status == 200
    returned = result.headers.get("x-correlation-id", "")
    assert returned, "a correlation id is always returned"
    assert returned != hostile, "the malformed value is never echoed"
    assert "DROP TABLE" not in returned


# ===========================================================================
# add-project-reporting-and-appointments — the nine new operations
# (spec-delta scenarios + threat-model mitigations; see factory/test-report.md)
# ===========================================================================

from datetime import UTC, datetime

from galaxy_common import db
from project_management import deps, repository


def _book(
    key: str,
    *,
    project_id: object = None,
    site_id: object = None,
    **overrides: object,
) -> object:
    """Book an appointment through the API (the spec's booking scenario)."""
    body: dict[str, object] = {
        "customerProjectId": str(project_id or PROJ_A_ID),
        "validFor": {
            "start": "2027-02-10T09:00:00Z",
            "end": "2027-02-10T11:00:00Z",
        },
        "category": "siteSurvey",
        "relatedParty": [
            {"id": "pm-1", "role": "project manager", "name": "Priya Manager"},
            {"id": "eng-1", "role": "field engineer", "name": "Ed Engineer"},
        ],
        "relatedPlace": {"id": "site-a", "name": "Site A"},
    }
    if site_id is not None:
        body["siteId"] = str(site_id)
    body.update(overrides)
    return call("POST", APPOINTMENTS, headers={"Idempotency-Key": key}, json_body=body)


def _set_milestone_jeopardy(
    milestone_id: object, jeopardy: bool, reason: str | None
) -> None:
    """Put a seeded milestone in (or out of) jeopardy through the repository
    (the read-time roll-up reads current state — D4)."""

    def put(conn: object) -> None:
        repository.update_milestone_jeopardy(
            conn,  # type: ignore[arg-type]
            milestone_id=str(milestone_id),
            jeopardy=jeopardy,
            reason=reason,
        )

    db.transaction(put, provider=deps.get_provider())  # type: ignore[arg-type]


def _generate_report(key: str, project_id: object = None) -> object:
    return call(
        "POST",
        STATUS_REPORTS,
        headers={"Idempotency-Key": key},
        json_body={"customerProjectId": str(project_id or PROJ_A_ID)},
    )


# --- spec: Appointment is booked against a project site ----------------------


def test_appointment_is_booked_against_a_project_site() -> None:
    """Spec: 'Appointment is booked against a project site' — 201 with the
    appointment ``initialized``, tied to the project and site, carrying the
    participants, place, category and time window."""
    created = _book("key-book-1", site_id=SITE_A1_ID)
    assert created.status == 201, f"booking failed: {created.body}"
    body = created.body
    assert body["status"] == "initialized"
    assert body["customerProjectId"] == str(PROJ_A_ID)
    assert body["siteId"] == str(SITE_A1_ID)
    assert body["category"] == "siteSurvey"
    window = body["validFor"]
    assert datetime.fromisoformat(window["start"]) == datetime(
        2027, 2, 10, 9, 0, tzinfo=UTC
    )
    assert datetime.fromisoformat(window["end"]) == datetime(
        2027, 2, 10, 11, 0, tzinfo=UTC
    )
    parties = {p["id"]: p["role"] for p in body["relatedParty"]}
    assert parties == {"pm-1": "project manager", "eng-1": "field engineer"}
    assert body["relatedPlace"]["id"] == "site-a"
    assert created.headers.get("location", "").endswith(f"/appointment/{body['id']}")


# --- spec: Invalid time window is rejected -----------------------------------


def test_invalid_time_window_is_rejected() -> None:
    """Spec: 'Invalid time window is rejected' — a create without a window or
    with an end at/before the start is a 400 TMF Error and nothing is stored."""
    no_window = call(
        "POST",
        APPOINTMENTS,
        headers={"Idempotency-Key": "key-no-window"},
        json_body={"customerProjectId": str(PROJ_A_ID)},
    )
    _assert_tmf_error(no_window, 400)

    reversed_window = _book(
        "key-reversed-window",
        validFor={"start": "2027-02-10T11:00:00Z", "end": "2027-02-10T09:00:00Z"},
    )
    _assert_tmf_error(reversed_window, 400)

    equal_window = _book(
        "key-equal-window",
        validFor={"start": "2027-02-10T09:00:00Z", "end": "2027-02-10T09:00:00Z"},
    )
    _assert_tmf_error(equal_window, 400)

    listed = call("GET", APPOINTMENTS)
    assert listed.body == [], "no appointment is stored for a rejected create"


# --- spec: Duplicate booking is idempotent ------------------------------------


def test_duplicate_booking_is_idempotent() -> None:
    """Spec: 'Duplicate booking is idempotent' — the same ``Idempotency-Key``
    receives the same status and body; exactly one appointment exists."""
    first = _book("key-dup-book")
    assert first.status == 201
    second = _book("key-dup-book")
    assert second.status == 201
    assert second.body == first.body, "the original result is returned"
    listed = call("GET", f"{APPOINTMENTS}?customerProjectId={PROJ_A_ID}")
    assert len(listed.body) == 1, "exactly one appointment exists"


# --- spec: Appointments are listed per project and site with paging -----------


def test_appointments_are_listed_per_project_and_site_with_paging() -> None:
    """Spec: 'Appointments are listed per project and site with paging' —
    only the filtered site's appointments come back, with the totals headers
    matching the result set."""
    _book("key-list-site-a", site_id=SITE_A1_ID)
    _book("key-list-site-b", site_id=SITE_A2_ID)
    result = call(
        "GET",
        f"{APPOINTMENTS}?customerProjectId={PROJ_A_ID}&siteId={SITE_A1_ID}"
        "&offset=0&limit=10",
    )
    assert result.status == 200
    assert len(result.body) == 1
    assert all(item["siteId"] == str(SITE_A1_ID) for item in result.body)
    assert result.headers["x-total-count"] == "1"
    assert result.headers["x-result-count"] == "1"


# --- spec: appointment lifecycle (TMF646) -------------------------------------


def test_appointment_is_rescheduled_before_confirmation() -> None:
    """Spec: 'Appointment is rescheduled before confirmation' — a window patch
    while ``initialized`` is 200, shows the new window, keeps the state, and
    publishes nothing (a reschedule is not a state change)."""
    created = _book("key-reschedule")
    assert created.status == 201
    events_before = len(published_envelopes())

    patched = call(
        "PATCH",
        f"{APPOINTMENTS}/{created.body['id']}",
        headers={"Idempotency-Key": "key-reschedule-1"},
        json_body={
            "validFor": {
                "start": "2027-02-12T09:00:00Z",
                "end": "2027-02-12T11:00:00Z",
            }
        },
        content_type="application/merge-patch+json",
    )
    assert patched.status == 200, f"reschedule refused: {patched.body}"
    assert patched.body["status"] == "initialized", "state unchanged"
    assert datetime.fromisoformat(patched.body["validFor"]["start"]) == datetime(
        2027, 2, 12, 9, 0, tzinfo=UTC
    )
    assert len(published_envelopes()) == events_before, "a reschedule publishes nothing"


def test_rescheduling_after_confirmation_is_refused() -> None:
    """Spec: 'Rescheduling after confirmation is refused' — a window patch on
    a ``confirmed`` appointment is a 409 with non-empty code/reason; the
    window is unchanged and nothing publishes."""
    created = _book("key-confirm-reschedule")
    confirmed = call(
        "PATCH",
        f"{APPOINTMENTS}/{created.body['id']}",
        headers={"Idempotency-Key": "key-confirm-reschedule-1"},
        json_body={"status": "confirmed"},
        content_type="application/merge-patch+json",
    )
    assert confirmed.status == 200
    events_before = len(published_envelopes())

    refused = call(
        "PATCH",
        f"{APPOINTMENTS}/{created.body['id']}",
        headers={"Idempotency-Key": "key-confirm-reschedule-2"},
        json_body={
            "validFor": {
                "start": "2027-02-14T09:00:00Z",
                "end": "2027-02-14T11:00:00Z",
            }
        },
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    assert refused.body.get("reason") == "StateConflict"

    fetched = call("GET", f"{APPOINTMENTS}/{created.body['id']}")
    assert datetime.fromisoformat(fetched.body["validFor"]["start"]) == datetime(
        2027, 2, 10, 9, 0, tzinfo=UTC
    ), "the time window is unchanged"
    assert len(published_envelopes()) == events_before, "nothing publishes"


def test_appointment_is_confirmed_and_completed() -> None:
    """Spec: 'Appointment is confirmed and completed' — each transition is 200
    and reports the new state, with both transitions recorded with
    timestamps."""
    created = _book("key-lifecycle")
    confirmed = call(
        "PATCH",
        f"{APPOINTMENTS}/{created.body['id']}",
        headers={"Idempotency-Key": "key-lifecycle-confirm"},
        json_body={"status": "confirmed"},
        content_type="application/merge-patch+json",
    )
    assert confirmed.status == 200
    assert confirmed.body["status"] == "confirmed"

    completed = call(
        "PATCH",
        f"{APPOINTMENTS}/{created.body['id']}",
        headers={"Idempotency-Key": "key-lifecycle-complete"},
        json_body={"status": "completed"},
        content_type="application/merge-patch+json",
    )
    assert completed.status == 200
    assert completed.body["status"] == "completed"

    transitions = completed.body["transitions"]
    assert len(transitions) == 3  # initialized + confirmed + completed
    assert all(entry.get("at") for entry in transitions), "timestamps recorded"
    assert (
        transitions[1]["from"] == "initialized" and transitions[1]["to"] == "confirmed"
    )
    assert transitions[2]["from"] == "confirmed" and transitions[2]["to"] == "completed"


def test_appointment_is_cancelled_before_completion() -> None:
    """Spec: 'Appointment is cancelled before completion' — the appointment
    reports ``cancelled`` with a cancellation timestamp and no longer appears
    as an upcoming appointment."""
    created = _book("key-cancel")
    call(
        "PATCH",
        f"{APPOINTMENTS}/{created.body['id']}",
        headers={"Idempotency-Key": "key-cancel-confirm"},
        json_body={"status": "confirmed"},
        content_type="application/merge-patch+json",
    )
    cancelled = call(
        "PATCH",
        f"{APPOINTMENTS}/{created.body['id']}",
        headers={"Idempotency-Key": "key-cancel-do"},
        json_body={"status": "cancelled"},
        content_type="application/merge-patch+json",
    )
    assert cancelled.status == 200
    assert cancelled.body["status"] == "cancelled"
    cancel_entry = cancelled.body["transitions"][-1]
    assert cancel_entry["to"] == "cancelled" and cancel_entry["at"]

    report = _generate_report("key-cancel-report")
    assert report.status == 201
    upcoming = report.body["snapshot"]["upcomingAppointments"]
    assert all(item["id"] != created.body["id"] for item in upcoming), (
        "a cancelled appointment is not upcoming"
    )


def test_disallowed_lifecycle_transition_is_rejected() -> None:
    """Spec: 'Disallowed lifecycle transition is rejected' — ``initialized →
    completed`` directly is a 409 and the appointment remains ``initialized``."""
    created = _book("key-disallowed")
    refused = call(
        "PATCH",
        f"{APPOINTMENTS}/{created.body['id']}",
        headers={"Idempotency-Key": "key-disallowed-1"},
        json_body={"status": "completed"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 409)
    fetched = call("GET", f"{APPOINTMENTS}/{created.body['id']}")
    assert fetched.body["status"] == "initialized", "the appointment is unchanged"


# --- spec: appointment events (D8) --------------------------------------------


def test_booking_publishes_exactly_one_create_event() -> None:
    """Spec: 'Booking publishes exactly one create event' — exactly one
    ``AppointmentCreateEvent`` with the appointment id as subject, the
    component type, a populated ``correlationid`` and **no** ``orderid``."""
    created = _book("key-event-create")
    assert created.status == 201
    creates = [
        envelope
        for envelope in published_envelopes()
        if envelope["type"] == "galaxy.project-management.AppointmentCreateEvent"
    ]
    assert len(creates) == 1, "exactly one create event"
    envelope = creates[0]
    assert envelope["subject"] == created.body["id"]
    assert envelope["source"] == "urn:galaxy:project-management"
    assert envelope["correlationid"], "correlationid is populated"
    assert "orderid" not in envelope, "appointments carry no order tie (D8)"
    assert envelope["data"]["eventId"] == envelope["id"]
    assert envelope["data"]["event"]["appointment"]["id"] == created.body["id"]


def test_confirmation_publishes_state_change_event() -> None:
    """Spec: 'Confirmation publishes a state-change event' — exactly one
    ``AppointmentStateChangeEvent`` with the appointment id as subject and a
    payload reporting the new state ``confirmed``."""
    created = _book("key-event-confirm")
    call(
        "PATCH",
        f"{APPOINTMENTS}/{created.body['id']}",
        headers={"Idempotency-Key": "key-event-confirm-1"},
        json_body={"status": "confirmed"},
        content_type="application/merge-patch+json",
    )
    changes = [
        envelope
        for envelope in published_envelopes()
        if envelope["type"] == "galaxy.project-management.AppointmentStateChangeEvent"
    ]
    assert len(changes) == 1, "exactly one state-change event"
    envelope = changes[0]
    assert envelope["subject"] == created.body["id"]
    assert envelope["data"]["event"]["appointment"] == {
        "id": created.body["id"],
        "status": "confirmed",
    }
    assert "orderid" not in envelope, "no order tie (D8)"


def test_rejected_change_publishes_nothing() -> None:
    """Spec: 'Rejected change publishes nothing' — a refused patch (409) adds
    no event to the outbox/publish stream."""
    created = _book("key-event-rejected")
    call(
        "PATCH",
        f"{APPOINTMENTS}/{created.body['id']}",
        headers={"Idempotency-Key": "key-event-rejected-confirm"},
        json_body={"status": "confirmed"},
        content_type="application/merge-patch+json",
    )
    events_before = len(published_envelopes())
    refused_reschedule = call(
        "PATCH",
        f"{APPOINTMENTS}/{created.body['id']}",
        headers={"Idempotency-Key": "key-event-rejected-reschedule"},
        json_body={
            "validFor": {
                "start": "2027-03-10T09:00:00Z",
                "end": "2027-03-10T11:00:00Z",
            }
        },
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused_reschedule, 409)
    assert len(published_envelopes()) == events_before, (
        "a rejected change publishes nothing"
    )


# --- spec: jeopardy roll-up (D4) ----------------------------------------------


def test_jeopardy_summary_lists_milestones_in_jeopardy_with_reasons() -> None:
    """Spec: 'Roll-up lists milestones in jeopardy with reasons' — the seeded
    jeopardy milestone appears under its site with a reason naming oi-9."""
    _set_milestone_jeopardy(MS_A_ID, True, "order item oi-9 is in jeopardy")
    result = call("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/jeopardySummary")
    assert result.status == 200
    assert result.body["customerProjectId"] == str(PROJ_A_ID)
    site_a = [group for group in result.body["bySite"] if group["siteCode"] == "site-a"]
    assert site_a, "the milestone is listed under site-a"
    milestones = site_a[0]["milestones"]
    assert any(
        item["id"] == str(MS_A_ID) and "oi-9" in item["jeopardyReason"]
        for item in milestones
    ), "the reason names oi-9"


def test_jeopardy_summary_clears_on_recovery() -> None:
    """Spec: 'Roll-up clears on recovery' — when the milestone's jeopardy
    clears, the summary no longer lists it (read-time aggregation)."""
    _set_milestone_jeopardy(MS_A_ID, True, "order item oi-9 is in jeopardy")
    listed = call("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/jeopardySummary")
    assert listed.body["bySite"], "the milestone is listed while in jeopardy"

    _set_milestone_jeopardy(MS_A_ID, False, None)
    cleared = call("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/jeopardySummary")
    assert cleared.status == 200
    assert cleared.body["bySite"] == [], "the entry cleared on recovery"


def test_jeopardy_summary_empty_when_nothing_at_risk() -> None:
    """Spec: 'Roll-up is empty when nothing is at risk' — no milestone in
    jeopardy → the summary reports none."""
    result = call("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/jeopardySummary")
    assert result.status == 200
    assert result.body["bySite"] == []


# --- spec: status reports (D5) -------------------------------------------------


def test_report_reflects_current_state() -> None:
    """Spec: 'Report reflects current state' — the snapshot shows the site
    states and the milestone in jeopardy, and a document download is offered."""
    for row in dsql().tables.get("project_site", []):
        if row["id"] == SITE_A1_ID:
            row["rolled_up_status"] = "complete"
    _set_milestone_jeopardy(MS_A_ID, True, "order item oi-9 is in jeopardy")

    generated = _generate_report("key-report-state")
    assert generated.status == 201
    snapshot = generated.body["snapshot"]
    site_states = {
        site["siteCode"]: site["rolledUpStatus"] for site in snapshot["sites"]
    }
    assert site_states["site-a"] == "complete"
    assert site_states["site-b"] == "pending"
    assert any(m["jeopardy"] for m in snapshot["milestones"]), (
        "the milestone is flagged in jeopardy"
    )

    exported = call("POST", f"{STATUS_REPORTS}/{generated.body['id']}/export")
    assert exported.status == 200
    assert exported.body["format"] == "application/pdf", "a download is offered"


def test_report_includes_jeopardy_rollup_and_upcoming_appointments() -> None:
    """Spec: 'Report includes jeopardy roll-up and upcoming appointments' —
    the snapshot lists the jeopardy milestone with its reason, the open RAID
    item and the upcoming appointment with its time window."""
    _set_milestone_jeopardy(MS_A_ID, True, "order item oi-9 is in jeopardy")
    appt = _book("key-report-appt", site_id=SITE_A1_ID)
    assert appt.status == 201

    generated = _generate_report("key-report-full")
    assert generated.status == 201
    snapshot = generated.body["snapshot"]

    rollup = snapshot["jeopardySummary"]
    assert any(
        "oi-9" in item["jeopardyReason"]
        for group in rollup["bySite"]
        for item in group["milestones"]
    ), "the roll-up names the at-risk milestone with its reason"
    assert any(item["id"] == str(RA_1_ID) for item in snapshot["openRaItems"]), (
        "the open RAID item is listed"
    )
    upcoming = snapshot["upcomingAppointments"]
    assert any(item["id"] == appt.body["id"] for item in upcoming), (
        "the upcoming appointment is listed"
    )
    windowed = next(item for item in upcoming if item["id"] == appt.body["id"])
    assert windowed["validFor"]["start"] and windowed["validFor"]["end"]


def test_report_generation_is_recorded_and_retrievable() -> None:
    """Spec: 'Report generation is recorded and retrievable' — two generations
    produce two instances, each with its own timestamp; the first is
    unchanged."""
    first = _generate_report("key-gen-1")
    assert first.status == 201
    second = _generate_report("key-gen-2")
    assert second.status == 201
    assert second.body["id"] != first.body["id"], "a new instance"

    fetched = call("GET", f"{STATUS_REPORTS}/{first.body['id']}")
    assert fetched.status == 200
    assert fetched.body["generatedAt"] == first.body["generatedAt"], (
        "the first instance is unchanged"
    )

    listed = call("GET", f"{STATUS_REPORTS}?customerProjectId={PROJ_A_ID}")
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "2"
    assert {item["id"] for item in listed.body} == {
        first.body["id"],
        second.body["id"],
    }


def test_report_export_is_a_document_download() -> None:
    """Spec: 'Report export is a document download' — the export returns the
    ``StatusReportExportResult`` (presigned URL, 15-minute TTL) and the
    rendered PDF is stored under the server-generated key; re-export is
    effect-free."""
    generated = _generate_report("key-export")
    assert generated.status == 201
    report_id = generated.body["id"]

    exported = call("POST", f"{STATUS_REPORTS}/{report_id}/export")
    assert exported.status == 200
    body = exported.body
    assert body["reportId"] == report_id
    assert body["format"] == "application/pdf"
    assert body["downloadUrl"].startswith("https://")
    assert "X-Amz-Expires=900" in body["downloadUrl"], "15-minute TTL"
    assert body["expiresAt"]

    # The presign is single-object, 900 s (R5).
    assert s3().presigns[-1]["expires_in"] == 900
    assert s3().presigns[-1]["params"]["Key"] == (
        f"project-reports/{PROJ_A_ID}/{report_id}.pdf"
    )
    pdf_bytes = s3().objects.get(f"project-reports/{PROJ_A_ID}/{report_id}.pdf")
    assert pdf_bytes is not None and pdf_bytes.startswith(b"%PDF"), (
        "the rendered PDF is stored"
    )

    # Re-export is effect-free: the same server-generated key, no new object.
    again = call("POST", f"{STATUS_REPORTS}/{report_id}/export")
    assert again.status == 200
    assert again.body["downloadUrl"] == body["downloadUrl"]
    assert len(s3().objects) == 1, "re-export created no second artifact"


# --- 404 / 400 shapes for the new resources ------------------------------------


def test_unknown_appointment_and_report_ids_404_naming_the_id() -> None:
    """The 404 names the missing id; nothing is invented."""
    unknown = "99999999-0000-4000-8000-000000000099"
    appt = call("GET", f"{APPOINTMENTS}/{unknown}")
    _assert_tmf_error(appt, 404)
    assert unknown in appt.body["message"]

    report = call("GET", f"{STATUS_REPORTS}/{unknown}")
    _assert_tmf_error(report, 404)
    assert unknown in report.body["message"]

    export = call("POST", f"{STATUS_REPORTS}/{unknown}/export")
    _assert_tmf_error(export, 404)
    assert unknown in export.body["message"]


def test_malformed_id_404_before_any_query_new_resources() -> None:
    """T4: a malformed ``{id}`` on the new resources is validated **before**
    the query — a TMF 404 and no SQL is issued."""
    before = len(dsql().executed)
    for path in (
        f"{APPOINTMENTS}/not-a-uuid",
        f"{STATUS_REPORTS}/not-a-uuid",
        f"{STATUS_REPORTS}/not-a-uuid/export",
        f"{CUSTOMER_PROJECTS}/not-a-uuid/jeopardySummary",
    ):
        method = "POST" if path.endswith("/export") else "GET"
        result = call(method, path)
        _assert_tmf_error(result, 404)
    assert len(dsql().executed) == before, "no query runs for a malformed id"


# --- R3: closed payloads + non-patchable keys on the new resources -------------


@pytest.mark.parametrize(
    "key",
    ["customerProjectId", "siteId", "created_by", "transitions", "createdDate"],
)
def test_appointment_non_patchable_key_rejected_naming_it(key: str) -> None:
    """R3: a PATCH appointment carrying a non-patchable key (the scoping keys,
    ``created_by``, the transition log, the creation timestamp) is a 400
    naming the key; the appointment is unchanged."""
    created = _book("key-mass-book", site_id=SITE_A1_ID)
    assert created.status == 201
    result = call(
        "PATCH",
        f"{APPOINTMENTS}/{created.body['id']}",
        headers={"Idempotency-Key": f"key-mass-appt-{key}"},
        json_body={key: "hijacked"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(result, 400)
    assert key in result.body["message"], "the message names the offending key"
    fetched = call("GET", f"{APPOINTMENTS}/{created.body['id']}")
    assert fetched.body["customerProjectId"] == str(PROJ_A_ID), "unchanged"
    assert fetched.body["siteId"] == str(SITE_A1_ID), "unchanged"


def test_appointment_create_with_unknown_key_or_status_rejected() -> None:
    """R3: the create payload is closed — an unknown key (``created_by``) and
    ``status`` (not settable on create) are both 400s; nothing is created."""
    base = {
        "customerProjectId": str(PROJ_A_ID),
        "validFor": {
            "start": "2027-02-10T09:00:00Z",
            "end": "2027-02-10T11:00:00Z",
        },
    }
    with_status = call(
        "POST",
        APPOINTMENTS,
        headers={"Idempotency-Key": "key-create-status"},
        json_body={**base, "status": "confirmed"},
    )
    _assert_tmf_error(with_status, 400)

    with_created_by = call(
        "POST",
        APPOINTMENTS,
        headers={"Idempotency-Key": "key-create-created-by"},
        json_body={**base, "created_by": "attacker"},
    )
    _assert_tmf_error(with_created_by, 400)

    listed = call("GET", APPOINTMENTS)
    assert listed.body == [], "nothing was created"


def test_created_by_comes_from_the_verified_principal() -> None:
    """R3: the stored ``created_by`` and the creation transition's ``by`` are
    the **verified JWT sub** — never a payload value."""
    created = _book("key-created-by")
    assert created.status == 201
    transitions = created.body["transitions"]
    assert transitions[0]["to"] == "initialized"
    assert transitions[0]["by"] == "admin-contract-sub", (
        "the harness's verified caller's sub"
    )
    rows = dsql().tables.get("project_appointment", [])
    row = next(item for item in rows if item["id"] == created.body["id"])
    assert row["created_by"] == "admin-contract-sub"


# --- TMF630 conventions on the new collections ----------------------------------


def test_fields_allowlist_new_resources() -> None:
    """TMF630: ``fields=`` on the new collections honours the allow-list —
    the identity + contract-required attributes survive, an unknown attribute
    is a 400 naming it."""
    created = _book("key-fields")
    assert created.status == 201

    selected = call("GET", f"{APPOINTMENTS}?fields=category")
    assert selected.status == 200
    item = selected.body[0]
    assert {"id", "href", "@type", "category"} <= set(item)
    assert {"customerProjectId", "status", "validFor"} <= set(item), (
        "the contract's required attributes survive"
    )

    unknown = call("GET", f"{APPOINTMENTS}?fields=totallyUnknown")
    _assert_tmf_error(unknown, 400)
    assert "totallyUnknown" in unknown.body["message"]

    report = _generate_report("key-fields-report")
    assert report.status == 201
    selected_report = call("GET", f"{STATUS_REPORTS}?fields=generatedAt")
    assert selected_report.status == 200
    report_item = selected_report.body[0]
    assert {"id", "href", "@type", "generatedAt"} <= set(report_item)
    assert {"customerProjectId", "snapshot"} <= set(report_item)

    unknown_report = call("GET", f"{STATUS_REPORTS}?fields=secretColumn")
    _assert_tmf_error(unknown_report, 400)
    assert "secretColumn" in unknown_report.body["message"]


def test_patch_appointment_uses_merge_patch_content_type() -> None:
    """The contract declares ``application/merge-patch+json`` for
    ``patchAppointment`` — the handler accepts it and applies the patchable
    set."""
    created = _book("key-merge-patch-appt")
    result = call(
        "PATCH",
        f"{APPOINTMENTS}/{created.body['id']}",
        headers={"Idempotency-Key": "key-merge-patch-appt-1"},
        json_body={"category": "installation"},
        content_type="application/merge-patch+json",
    )
    assert result.status == 200
    assert result.body["category"] == "installation"


# --- 403 / 503 shapes for the new operations ------------------------------------


def test_policy_deny_new_operations_403_no_data() -> None:
    """The contract's 403 ``Forbidden`` shape on the new operations — no item
    data on a denial (the real-Cedar decisions are the security suite's job)."""
    created = _book("key-deny-book")
    assert created.status == 201
    report = _generate_report("key-deny-report")
    assert report.status == 201

    set_policy(decision="EXPLICIT_DENY")
    get_appt = call("GET", f"{APPOINTMENTS}/{created.body['id']}")
    _assert_tmf_error(get_appt, 403)
    assert (
        "validFor" not in get_appt.body and "customerProjectId" not in get_appt.body
    ), "no item data on a denial"

    summary = call("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/jeopardySummary")
    _assert_tmf_error(summary, 403)

    get_report = call("GET", f"{STATUS_REPORTS}/{report.body['id']}")
    _assert_tmf_error(get_report, 403)

    export = call("POST", f"{STATUS_REPORTS}/{report.body['id']}/export")
    _assert_tmf_error(export, 403)
    assert "downloadUrl" not in export.body, "no download URL on a denial"

    create = _book("key-deny-create")
    _assert_tmf_error(create, 403)


def test_policy_unavailable_new_operations_503() -> None:
    """The contract's 503 ``PolicyServiceUnavailable`` shape on the new
    operations — fail closed, never access."""
    set_policy(raises=RuntimeError("VP timeout"))
    create = _book("key-vp-out-book")
    _assert_tmf_error(create, 503)
    assert create.body.get("reason") == "PolicyServiceUnavailable"

    listed = call("GET", APPOINTMENTS)
    _assert_tmf_error(listed, 503)

    generate = _generate_report("key-vp-out-report")
    _assert_tmf_error(generate, 503)


# --- PM scoping shapes for the new collections -----------------------------------


def test_pm_appointment_collection_row_filtered_and_unassigned_filter_403() -> None:
    """The PM collection is row-filtered to the assigned customer's projects;
    filtering by an unassigned customer's project is a 403 (no data)."""
    from project_management_wsgi import PM_CALLER

    _book("key-pm-book-a", project_id=PROJ_A_ID, site_id=SITE_A1_ID)
    _book("key-pm-book-b", project_id=PROJ_B_ID, site_id=SITE_B1_ID)

    set_caller(PM_CALLER)  # assigned to c-1 only
    listed = call("GET", APPOINTMENTS)
    assert listed.status == 200
    assert all(item["customerProjectId"] == str(PROJ_A_ID) for item in listed.body), (
        "the PM collection is row-filtered to c-1's projects"
    )

    refused = call("GET", f"{APPOINTMENTS}?customerProjectId={PROJ_B_ID}")
    _assert_tmf_error(refused, 403)


# ===========================================================================
# add-project-documents-and-notes — the document/note/requirement surfaces
# (task 8.2): the explicit shape tests for every error reason in the LLD
# table (design › Error model), the TM-2 caps and the upload-protocol legs.
# The Schemathesis conformance cases above cover the generated-input fuzzing
# of the same operations (the conftest xfail pins for the contract-ahead-of-
# router operations were lifted by this test stage).
# ===========================================================================


def _intent_body(
    proj: object = None,
    *,
    name: str = "SOW-2027",
    doc_type: str = "sow",
    mime: str = "application/pdf",
    size: int = 1024,
    site: object = None,
    order: object = None,
    file_name: str = "sow.pdf",
    description: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "name": name,
        "documentType": doc_type,
        "customerProjectId": str(proj if proj is not None else PROJ_A_ID),
        "mimeType": mime,
        "sizeBytes": size,
        "fileName": file_name,
    }
    if description is not None:
        body["description"] = description
    if site is not None:
        body["siteId"] = str(site)
    if order is not None:
        body["orderId"] = str(order)
    return body


def _confirm_body(
    upload_id: str,
    proj: object = None,
    *,
    name: str = "SOW-2027",
    doc_type: str = "sow",
    mime: str = "application/pdf",
    size: int = 1024,
    site: object = None,
    order: object = None,
    file_name: str = "sow.pdf",
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "uploadId": upload_id,
        "name": name,
        "documentType": doc_type,
        "customerProjectId": str(proj if proj is not None else PROJ_A_ID),
        "mimeType": mime,
        "sizeBytes": size,
        "fileName": file_name,
    }
    if site is not None:
        body["siteId"] = str(site)
    if order is not None:
        body["orderId"] = str(order)
    return body


def _upload(
    *,
    key: str = "key-upload",
    body_bytes: bytes = b"%PDF-1.4 test bytes",
    mime: str = "application/pdf",
    size: int = 1024,
    name: str = "SOW-2027",
    doc_type: str = "sow",
    site: object = None,
    order: object = None,
    proj: object = None,
    stage: bool = True,
) -> tuple[Any, Any]:
    """Drive the two upload legs through the harness: intent → (stage the
    bytes in the fake S3, standing in for the browser PUT) → confirm. Returns
    ``(intent_result, confirm_result)``."""
    project = proj if proj is not None else PROJ_A_ID
    intent = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": f"{key}-intent"},
        json_body=_intent_body(
            project,
            name=name,
            doc_type=doc_type,
            mime=mime,
            size=size,
            site=site,
            order=order,
        ),
    )
    assert intent.status == 200, intent.body
    upload_id = intent.body["uploadId"]
    if stage:
        s3().stage_object(
            key=f"project-documents-staging/{project}/{upload_id}",
            body=body_bytes,
            mime=mime,
        )
    confirm = call(
        "POST",
        DOCUMENTS,
        headers={"Idempotency-Key": f"{key}-confirm"},
        json_body=_confirm_body(
            upload_id,
            project,
            name=name,
            doc_type=doc_type,
            mime=mime,
            size=size,
            site=site,
            order=order,
        ),
    )
    return intent, confirm


# --- the upload protocol's happy shapes --------------------------------------


def test_document_upload_round_trip_shapes() -> None:
    """Spec: 'Project-level document is attached and downloaded' — the full
    protocol through the real router: intent 200 (the presigned PUT offer),
    confirm 201 (the ``Document`` resource + ``Location``), the list carries
    the paging headers, and the content leg offers a presigned GET with the
    RFC 5987 disposition and the stored MIME."""
    intent, confirm = _upload(key="key-round-trip")
    # The intent offer.
    assert intent.body["uploadMethod"] == "PUT"
    assert intent.body["uploadId"]
    assert intent.body["uploadUrl"].startswith("https://")
    assert intent.body["expiresAt"]
    # The confirm result — the Document resource.
    assert confirm.status == 201, confirm.body
    document = confirm.body
    assert document["@type"] == "Document"
    assert document["name"] == "SOW-2027"
    assert document["documentType"] == "sow"
    assert document["version"] == 1
    assert document["customerProjectId"] == str(PROJ_A_ID)
    assert document["fileName"] == "sow.pdf"
    assert document["sizeBytes"] == len(b"%PDF-1.4 test bytes")
    assert document["relatedParty"][0]["role"] == "author"
    assert document["relatedParty"][0]["id"] == "admin-contract-sub", (
        "the author is the verified JWT sub, never client input"
    )
    assert confirm.headers["location"].endswith(f"/document/{document['id']}")
    # The list carries the document with the paging headers.
    listed = call("GET", f"{DOCUMENTS}?customerProjectId={PROJ_A_ID}")
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "1"
    assert listed.headers["x-result-count"] == "1"
    assert listed.body[0]["id"] == document["id"]
    # The content leg — authorize first, then the presigned GET.
    content = call("POST", f"{DOCUMENTS}/{document['id']}/content")
    assert content.status == 200
    assert content.body["version"] == 1
    assert content.body["fileName"] == "sow.pdf"
    assert content.body["mimeType"] == "application/pdf"
    assert content.body["downloadUrl"].startswith("https://")
    presign = s3().presigns[-1]
    assert presign["method"] == "get_object"
    assert presign["expires_in"] == 900, "the download URL is 15 minutes"
    disposition = presign["params"]["ResponseContentDisposition"]
    assert disposition.startswith("attachment; filename*=UTF-8''")
    assert presign["params"]["ResponseContentType"] == "application/pdf"


def test_second_upload_bumps_the_version_and_publishes_the_version_event() -> None:
    """Spec: 'Revised document becomes version 2' — a second confirm of the
    same name+type+scope bumps the SAME header to version 2 (the version
    history keeps both) and publishes ``DocumentVersionCreateEvent``."""
    _upload(key="key-version-1")
    _intent2, confirm2 = _upload(key="key-version-2")
    assert confirm2.status == 201, confirm2.body
    assert confirm2.body["version"] == 2
    listed = call("GET", f"{DOCUMENTS}?customerProjectId={PROJ_A_ID}")
    assert listed.headers["x-total-count"] == "1", "one header, two versions"
    versions = call("GET", f"{DOCUMENTS}/{confirm2.body['id']}/versions")
    assert versions.status == 200
    assert [item["version"] for item in versions.body] == [1, 2], "oldest first"
    assert versions.body[1]["current"] is True
    assert versions.body[0]["current"] is False
    version_events = [
        envelope
        for envelope in published_envelopes()
        if envelope["type"] == "galaxy.project-management.DocumentVersionCreateEvent"
    ]
    assert len(version_events) == 1
    assert version_events[0]["data"]["event"]["document"]["version"] == 2


def test_duplicate_confirm_returns_the_original_with_one_version() -> None:
    """Spec: 'Duplicate document submission is idempotent' — a replayed
    confirm under the same ``Idempotency-Key`` returns the original 201 and
    creates no second version."""
    intent = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": "key-dup-confirm-intent"},
        json_body=_intent_body(),
    )
    assert intent.status == 200
    upload_id = intent.body["uploadId"]
    s3().stage_object(
        key=f"project-documents-staging/{PROJ_A_ID}/{upload_id}",
        body=b"%PDF-1.4 test bytes",
        mime="application/pdf",
    )
    first = call(
        "POST",
        DOCUMENTS,
        headers={"Idempotency-Key": "key-dup-confirm"},
        json_body=_confirm_body(upload_id),
    )
    assert first.status == 201
    replay = call(
        "POST",
        DOCUMENTS,
        headers={"Idempotency-Key": "key-dup-confirm"},
        json_body=_confirm_body(upload_id),
    )
    assert replay.status == 201
    assert replay.body["id"] == first.body["id"]
    assert replay.body["version"] == 1, "the replay created no second version"
    listed = call("GET", f"{DOCUMENTS}/{first.body['id']}/versions")
    assert len(listed.body) == 1


def test_intent_duplicate_key_returns_the_same_offer() -> None:
    """Design › Handlers: the intent's stored original is the intent offer —
    a replay returns the same ``uploadId``/``uploadUrl``."""
    body = _intent_body()
    first = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": "key-intent-replay"},
        json_body=body,
    )
    replay = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": "key-intent-replay"},
        json_body=body,
    )
    assert first.status == 200 and replay.status == 200
    assert replay.body["uploadId"] == first.body["uploadId"]
    assert replay.body["uploadUrl"] == first.body["uploadUrl"]


# --- 400 reasons: the LLD table (design › Error model) ------------------------


def test_file_too_large_is_400_at_intent_and_confirm() -> None:
    """Spec: 'Oversized file is rejected' — the declared size over the
    configured maximum is a 400 ``FileTooLarge`` at intent (message names the
    limit), and the ACTUAL stored size is re-checked at confirm."""
    oversized = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": "key-oversized-intent"},
        json_body=_intent_body(size=26214401),
    )
    _assert_tmf_error(oversized, 400)
    assert oversized.body.get("reason") == "FileTooLarge"
    assert "26214400" in oversized.body.get("message", ""), (
        "the message names the configured limit"
    )
    # The confirm leg re-checks the STORED size (declared values never trusted).
    intent = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": "key-oversized-confirm-intent"},
        json_body=_intent_body(size=1024),
    )
    assert intent.status == 200
    upload_id = intent.body["uploadId"]
    s3().stage_object(
        key=f"project-documents-staging/{PROJ_A_ID}/{upload_id}",
        body=b"x" * (26214400 + 1),
        mime="application/pdf",
    )
    confirm = call(
        "POST",
        DOCUMENTS,
        headers={"Idempotency-Key": "key-oversized-confirm"},
        json_body=_confirm_body(upload_id, size=1024),
    )
    _assert_tmf_error(confirm, 400)
    assert confirm.body.get("reason") == "FileTooLarge"


def test_unsupported_mime_is_400_at_intent_and_confirm() -> None:
    """Spec: 'Disallowed file type is rejected' — the declared MIME at intent
    and the STORED MIME at confirm are both checked against the allow-list
    (message names the type)."""
    refused = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": "key-exe-intent"},
        json_body=_intent_body(mime="application/x-msdownload"),
    )
    _assert_tmf_error(refused, 400)
    assert refused.body.get("reason") == "UnsupportedMimeType"
    assert "application/x-msdownload" in refused.body.get("message", "")
    # The confirm leg: the stored type wins — a staged disallowed MIME is
    # rejected even when the declared one is fine.
    intent = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": "key-exe-confirm-intent"},
        json_body=_intent_body(),
    )
    assert intent.status == 200
    upload_id = intent.body["uploadId"]
    s3().stage_object(
        key=f"project-documents-staging/{PROJ_A_ID}/{upload_id}",
        body=b"MZ",
        mime="application/x-msdownload",
    )
    confirm = call(
        "POST",
        DOCUMENTS,
        headers={"Idempotency-Key": "key-exe-confirm"},
        json_body=_confirm_body(upload_id),
    )
    _assert_tmf_error(confirm, 400)
    assert confirm.body.get("reason") == "UnsupportedMimeType"


def test_unknown_document_type_is_400() -> None:
    """Spec: 'Unknown type is rejected' — a ``documentType`` outside the
    effective vocabulary is a 400 ``UnknownDocumentType`` naming the type."""
    refused = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": "key-unknown-type"},
        json_body=_intent_body(doc_type="fancyForm"),
    )
    _assert_tmf_error(refused, 400)
    assert refused.body.get("reason") == "UnknownDocumentType"
    assert "fancyForm" in refused.body.get("message", "")


def test_scope_target_not_in_project_is_400() -> None:
    """Spec: 'Site of another project is rejected' / 'Order of another
    customer is rejected' — a site/order that does not belong to the named
    project is a 400 ``ScopeTargetNotInProject`` (documents AND notes)."""
    site_refused = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": "key-foreign-site"},
        json_body=_intent_body(site=SITE_B1_ID),
    )
    _assert_tmf_error(site_refused, 400)
    assert site_refused.body.get("reason") == "ScopeTargetNotInProject"
    order_refused = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": "key-foreign-order-doc"},
        json_body=_intent_body(order="po-2"),  # ORDER_B's order — another project
    )
    _assert_tmf_error(order_refused, 400)
    assert order_refused.body.get("reason") == "ScopeTargetNotInProject"
    note_refused = call(
        "POST",
        NOTES,
        headers={"Idempotency-Key": "key-foreign-order-note"},
        json_body={
            "text": "hello",
            "customerProjectId": str(PROJ_A_ID),
            "orderId": "po-2",  # ORDER_B's order — another customer's project
        },
    )
    _assert_tmf_error(note_refused, 400)
    assert note_refused.body.get("reason") == "ScopeTargetNotInProject"
    # Nothing stored by any of the refused legs.
    assert dsql().tables.get("project_document", []) == []
    assert dsql().tables.get("project_note", []) == []


def test_missing_document_type_is_400() -> None:
    """Spec: 'Missing type is rejected' — a document without a
    ``documentType`` is a 400 ``InvalidInput`` at the closed-model boundary;
    nothing is stored."""
    body = _intent_body()
    del body["documentType"]
    refused = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": "key-missing-type"},
        json_body=body,
    )
    _assert_tmf_error(refused, 400)
    assert refused.body.get("reason") == "InvalidInput"
    assert dsql().tables.get("project_document", []) == []


def test_site_scope_document_is_attached_and_filterable() -> None:
    """Spec: 'Site-level document is attached' — a document attached to a
    site of the project is 201 with the site reference, and the collection
    filtered by project + site lists it."""
    intent, confirm = _upload(key="key-site-scope", site=SITE_A1_ID)
    assert intent.status == 200
    assert confirm.status == 201, confirm.body
    assert confirm.body["siteId"] == str(SITE_A1_ID)
    assert "orderId" not in confirm.body
    filtered = call(
        "GET",
        f"{DOCUMENTS}?customerProjectId={PROJ_A_ID}&siteId={SITE_A1_ID}",
    )
    assert filtered.status == 200
    assert filtered.headers["x-total-count"] == "1"
    assert filtered.body[0]["id"] == confirm.body["id"]
    # The same document is NOT listed under the project's other site.
    other_site = call(
        "GET",
        f"{DOCUMENTS}?customerProjectId={PROJ_A_ID}&siteId={SITE_A2_ID}",
    )
    assert other_site.status == 200
    assert other_site.headers["x-total-count"] == "0"


def test_upload_not_found_is_400() -> None:
    """Design › Error model: a confirm referencing an unknown/expired
    ``uploadId`` (the staging object gone) is a 400 ``UploadNotFound`` —
    nothing was staged."""
    confirm = call(
        "POST",
        DOCUMENTS,
        headers={"Idempotency-Key": "key-no-staging"},
        json_body=_confirm_body("f6000000-0000-4000-8000-0000000000f1"),
    )
    _assert_tmf_error(confirm, 400)
    assert confirm.body.get("reason") == "UploadNotFound"


def test_secret_pattern_note_content_is_a_clean_400() -> None:
    """Board m-2245 (decision (b)): user content matching the platform outbox
    secret guard is a clean 400 SecretPatternContent — TMF Error shape, the
    message names the offending field only, never echoes the value."""
    resp = call(
        "POST",
        NOTES,
        headers={"Idempotency-Key": "key-secret-note"},
        json_body={
            "text": "password: hunter21234",
            "customerProjectId": str(PROJ_A_ID),
        },
    )
    _assert_tmf_error(resp, 400)
    assert resp.body.get("reason") == "SecretPatternContent"
    assert "text" in resp.body.get("message", "")
    assert "hunter21234" not in json.dumps(resp.body)


def test_secret_pattern_document_name_is_400_naming_the_field() -> None:
    """Board m-2245 (decision (b)) on the document legs: the intent pre-check
    refuses a secret-pattern ``name``/``fileName`` BEFORE any DB/Cedar/S3
    call — the 400 names the field, never the value, and no presign happens."""
    presigns_before = len(s3().presigns)
    resp = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": "key-secret-name"},
        json_body=_intent_body(name="password: hunter21234"),
    )
    _assert_tmf_error(resp, 400)
    assert resp.body.get("reason") == "SecretPatternContent"
    assert "name" in resp.body.get("message", "")
    assert "hunter21234" not in json.dumps(resp.body)
    assert len(s3().presigns) == presigns_before, "no S3 call before the refusal"


def test_tm2_caps_reject_oversized_and_control_fields() -> None:
    """Threat-model TM-2 (task 1.2/3.2): the Pydantic boundary caps — an
    oversized ``fileName`` (255), ``name`` (500) or ``description`` (2000)
    and C0/C1 control characters in ``fileName`` are rejected at the boundary
    (400 ``InvalidInput``), never stored."""
    oversized_file_name = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": "key-tm2-file-name"},
        json_body=_intent_body(file_name="f" * 256),
    )
    _assert_tmf_error(oversized_file_name, 400)
    assert oversized_file_name.body.get("reason") == "InvalidInput"

    oversized_name = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": "key-tm2-name"},
        json_body=_intent_body(name="n" * 501),
    )
    _assert_tmf_error(oversized_name, 400)
    assert oversized_name.body.get("reason") == "InvalidInput"

    oversized_description = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": "key-tm2-description"},
        json_body=_intent_body(description="d" * 2001),
    )
    _assert_tmf_error(oversized_description, 400)
    assert oversized_description.body.get("reason") == "InvalidInput"

    control_chars = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": "key-tm2-controls"},
        json_body=_intent_body(file_name="sow\x00.pdf"),
    )
    _assert_tmf_error(control_chars, 400)
    assert control_chars.body.get("reason") == "InvalidInput"


def test_note_text_is_required() -> None:
    """Spec: 'Note text is required' — an empty/whitespace text is a 400
    ``InvalidInput`` (the Pydantic min_length passes whitespace; the handler
    refuses it)."""
    empty = call(
        "POST",
        NOTES,
        headers={"Idempotency-Key": "key-empty-note"},
        json_body={"text": "   ", "customerProjectId": str(PROJ_A_ID)},
    )
    _assert_tmf_error(empty, 400)
    assert empty.body.get("reason") == "InvalidInput"


def test_duplicate_requirement_is_409_state_conflict() -> None:
    """Design › Error model: a duplicate ``(productSpecificationRef,
    documentType)`` requirement create is a 409 ``StateConflict``."""
    body = {
        "productSpecificationRef": "ps-contract-1",
        "documentType": "sow",
        "enabled": True,
    }
    first = call(
        "POST",
        DOCUMENT_REQUIREMENTS,
        headers={"Idempotency-Key": "key-req-1"},
        json_body=body,
    )
    assert first.status == 201, first.body
    duplicate = call(
        "POST",
        DOCUMENT_REQUIREMENTS,
        headers={"Idempotency-Key": "key-req-2"},
        json_body=body,
    )
    _assert_tmf_error(duplicate, 409)
    assert duplicate.body.get("reason") == "StateConflict"


def test_requirement_config_is_unrestricted_admin_only() -> None:
    """Design › Handlers: the requirement configuration is platform-wide —
    a scoped PM (even one assigned to the project's customer) is refused with
    a 403; the unrestricted admin passes."""
    from project_management_wsgi import PM_CALLER

    set_caller(PM_CALLER)
    listed = call("GET", DOCUMENT_REQUIREMENTS)
    _assert_tmf_error(listed, 403)
    created = call(
        "POST",
        DOCUMENT_REQUIREMENTS,
        headers={"Idempotency-Key": "key-req-pm"},
        json_body={
            "productSpecificationRef": "ps-contract-2",
            "documentType": "sow",
            "enabled": True,
        },
    )
    _assert_tmf_error(created, 403)
    set_caller(ADMIN_CALLER)
    admin_listed = call("GET", DOCUMENT_REQUIREMENTS)
    assert admin_listed.status == 200


def test_unknown_document_note_and_requirement_ids_404() -> None:
    """Spec: 'Missing document returns 404' — unknown document/version/note/
    requirement ids are a TMF 404 ``NotFound`` naming the id."""
    document = call("GET", f"{DOCUMENTS}/{DOC_ID}")
    _assert_tmf_error(document, 404)
    version = call("GET", f"{DOCUMENTS}/{DOC_ID}/versions/1")
    _assert_tmf_error(version, 404)
    note = call("GET", f"{NOTES}/{NOTE_ID}")
    _assert_tmf_error(note, 404)
    requirement = call("DELETE", f"{DOCUMENT_REQUIREMENTS}/{REQUIREMENT_ID}")
    _assert_tmf_error(requirement, 404)


def test_note_delete_non_author_is_403_note_still_exists() -> None:
    """Spec: 'Non-author cannot delete a note' — the in-domain author-or-
    unrestricted-admin check runs AFTER the Cedar decision; anyone else is a
    403 and the note still exists."""
    from project_management_wsgi import ORDER_OPERATIONS_CALLER, PM_CALLER

    set_caller(PM_CALLER)
    created = call(
        "POST",
        NOTES,
        headers={"Idempotency-Key": "key-note-author"},
        json_body={"text": "PM note", "customerProjectId": str(PROJ_A_ID)},
    )
    assert created.status == 201
    note_id = created.body["id"]

    set_caller(ORDER_OPERATIONS_CALLER)  # assigned to c-1, NOT the author
    refused = call("DELETE", f"{NOTES}/{note_id}")
    _assert_tmf_error(refused, 403)
    assert refused.body.get("reason") == "Forbidden"

    still_there = call("GET", f"{NOTES}/{note_id}")
    assert still_there.status == 200, "the note still exists after the refusal"


# --- 403 / 503: the fail-closed shapes on the new operations -------------------


def test_unassigned_customer_document_and_note_refused() -> None:
    """Spec: 'Unassigned customer's document is refused' / '...note is
    refused' — the PM (assigned to c-1 only) gets a 403 with NO metadata on
    another customer's document/note, and the collection filter is refused."""
    from project_management_wsgi import PM_CALLER

    # An admin attaches a document and a note to the UNASSIGNED customer's
    # project.
    set_caller(ADMIN_CALLER)
    _intent, confirm = _upload(key="key-unassigned-doc", proj=PROJ_B_ID)
    assert confirm.status == 201
    note = call(
        "POST",
        NOTES,
        headers={"Idempotency-Key": "key-unassigned-note"},
        json_body={"text": "globex note", "customerProjectId": str(PROJ_B_ID)},
    )
    assert note.status == 201

    set_caller(PM_CALLER)  # assigned to c-1 only
    documents = call("GET", f"{DOCUMENTS}?customerProjectId={PROJ_B_ID}")
    _assert_tmf_error(documents, 403)
    assert "name" not in documents.body, "no item data on a refusal"
    notes = call("GET", f"{NOTES}?customerProjectId={PROJ_B_ID}")
    _assert_tmf_error(notes, 403)
    # The per-ITEM 403 (a direct navigation to another customer's document id)
    # is a Cedar decision the harness's always-ALLOW policy fake cannot model
    # (harness docstring: the PM scoping legs are the security suite) — it is
    # proven by services/project-management/tests/test_documents_reads.py
    # (``test_get_document_unassigned_customer_is_403_no_metadata``),
    # test_notes_handlers.py (``test_get_note_unassigned_customer_is_403``)
    # and the real-Cedar security suite.


def test_policy_deny_documents_notes_403_no_presign() -> None:
    """Design › Security / D7: the Cedar denial refuses the upload legs and
    the note commands — and **no presigned URL is issued before the
    decision** (the fake S3 receives no presign call)."""
    set_policy(decision="EXPLICIT_DENY")
    presigns_before = len(s3().presigns)
    intent = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": "key-deny-intent"},
        json_body=_intent_body(),
    )
    _assert_tmf_error(intent, 403)
    confirm = call(
        "POST",
        DOCUMENTS,
        headers={"Idempotency-Key": "key-deny-confirm"},
        json_body=_confirm_body("f6000000-0000-4000-8000-0000000000f1"),
    )
    _assert_tmf_error(confirm, 403)
    note = call(
        "POST",
        NOTES,
        headers={"Idempotency-Key": "key-deny-note"},
        json_body={"text": "hello", "customerProjectId": str(PROJ_A_ID)},
    )
    _assert_tmf_error(note, 403)
    assert len(s3().presigns) == presigns_before, "no presign before the decision"


def test_policy_unavailable_documents_notes_503_fail_closed() -> None:
    """Spec: 'Policy decision unavailable fails closed' — the policy service
    outage refuses every upload leg and the note commands with a TMF 503
    ``PolicyServiceUnavailable``; nothing is stored, no presign is issued."""
    set_policy(raises=RuntimeError("VP timeout"))
    presigns_before = len(s3().presigns)
    intent = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": "key-vp-out-intent"},
        json_body=_intent_body(),
    )
    _assert_tmf_error(intent, 503)
    assert intent.body.get("reason") == "PolicyServiceUnavailable"
    note = call(
        "POST",
        NOTES,
        headers={"Idempotency-Key": "key-vp-out-note"},
        json_body={"text": "hello", "customerProjectId": str(PROJ_A_ID)},
    )
    _assert_tmf_error(note, 503)
    assert note.body.get("reason") == "PolicyServiceUnavailable"
    assert len(s3().presigns) == presigns_before, "no presign before the decision"
    assert dsql().tables.get("project_note", []) == [], "nothing stored"


def test_policy_unavailable_cold_is_503_policy_unavailable() -> None:
    """Design › Configuration (HLD question 5): a cold environment whose SSM
    policy read fails refuses the upload operations with a TMF 503
    ``PolicyUnavailable`` — an unvalidated upload is never accepted."""
    ssm().fail_with = RuntimeError("SSM outage")
    reset_upload_policy_reader()
    policy = call("GET", DOCUMENT_UPLOAD_POLICY)
    _assert_tmf_error(policy, 503)
    assert policy.body.get("reason") == "PolicyUnavailable"
    types = call("GET", DOCUMENT_TYPES)
    _assert_tmf_error(types, 503)
    intent = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": "key-policy-out-intent"},
        json_body=_intent_body(),
    )
    _assert_tmf_error(intent, 503)
    assert intent.body.get("reason") == "PolicyUnavailable"
    assert s3().presign_keys("put_object") == [], "no presign on a policy outage"


def test_status_upstream_outage_is_503_upstream_unavailable() -> None:
    """Design › Error model: the status query's product-ordering read-forward
    failing is a 503 ``UpstreamUnavailable`` — never an empty or
    false-satisfied status (the #15 gate-failure contract, m-1526)."""
    order_client().fail_with = RuntimeError("product-ordering timeout")
    status = call("GET", f"{DOCUMENT_REQUIREMENT_STATUS}?customerProjectId={PROJ_A_ID}")
    _assert_tmf_error(status, 503)
    assert status.body.get("reason") == "UpstreamUnavailable"
    assert "satisfied" not in status.body, "satisfied is never computed"


def test_configuration_change_takes_effect_without_deployment() -> None:
    """Spec: 'Configuration change takes effect without deployment' — the
    SSM policy parameter is the deploy-free configuration path: editing it
    (here: adding a custom document type) changes the effective vocabulary
    within the TTL, with no code deploy."""
    before = call("GET", DOCUMENT_TYPES)
    assert before.status == 200
    types_before = {entry["documentType"] for entry in before.body}
    assert {"sow", "bom", "msa", "handoffForm", "permit"} <= types_before
    assert not any(
        entry["custom"]
        for entry in before.body
        if entry["documentType"] == "siteSurveyReport"
    )

    # Operations edit the parameter in place — the harness scripts the new
    # value and drops the cached reader (the design's cache-bypass hook).
    set_upload_policy(
        {
            "maxFileSizeBytes": 26214400,
            "allowedMimeTypes": ["application/pdf", "image/png"],
            "customDocumentTypes": ["siteSurveyReport"],
        }
    )
    after = call("GET", DOCUMENT_TYPES)
    assert after.status == 200
    entry = next(
        item for item in after.body if item["documentType"] == "siteSurveyReport"
    )
    assert entry["custom"] is True
    # The new type is immediately usable in an intent.
    intent = call(
        "POST",
        f"{BASE}/document/uploadIntent",
        headers={"Idempotency-Key": "key-custom-type"},
        json_body=_intent_body(doc_type="siteSurveyReport"),
    )
    assert intent.status == 200, intent.body


def test_document_type_and_upload_policy_are_authenticated_reads() -> None:
    """Design › Handlers: ``GET /documentType`` and ``GET /documentUploadPolicy``
    serve any authenticated caller (the vocabulary and the platform restriction
    are not customer data) — the shapes the portal pre-check consumes."""
    types = call("GET", DOCUMENT_TYPES)
    assert types.status == 200
    assert isinstance(types.body, list)
    assert all({"documentType", "custom"} <= set(entry) for entry in types.body)

    policy = call("GET", DOCUMENT_UPLOAD_POLICY)
    assert policy.status == 200
    assert policy.body["maxFileSizeBytes"] == 26214400
    assert "application/pdf" in policy.body["allowedMimeTypes"]


# ===========================================================================
# add-project-hierarchy-model (F-01) — the order-scoped internal release
# view (``GET /order/{orderId}/releaseView``, operationId
# ``getOrderProjectReleaseView``). The umbrella-revision intake read: the
# project is resolved from the order-feed link and the caller cannot select
# another project. Authorization runs before any existence lookup.
# ===========================================================================


def _seed_order_link(order_id: str) -> None:
    """Seed an order-feed link from a TMF622 order to PROJ_A (a distinct row
    id so the seeded ``po-1``/``po-2`` links stay untouched)."""
    import uuid

    from project_management_wsgi import DUE_TS, SEED_TS

    dsql().seed(
        "project_order",
        [
            {
                "id": uuid.UUID("a1000000-0000-4000-8000-000000000121"),
                "customer_project_id": PROJ_A_ID,
                "order_id": order_id,
                "order_state": "acknowledged",
                "requested_completion_date": DUE_TS,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            }
        ],
    )


def test_order_release_view__linked_order_returns_project_release_view() -> None:
    """The linked order resolves its project's release view in one round
    trip: identity, customer, state and every site's release state and
    derived change path (same shape as ``getProjectReleaseView``)."""
    _seed_order_link(ORDER_LINKED_ID)
    result = call("GET", f"{ORDER_RELEASE_VIEWS}/{ORDER_LINKED_ID}/releaseView")
    assert result.status == 200, result.body
    assert result.body["customerProjectId"] == str(PROJ_A_ID)
    assert result.body["customerExternalId"] == CUSTOMER_A
    assert result.body["state"] == "active"
    sites = {site["siteCode"]: site for site in result.body["sites"]}
    assert {"site-a", "site-b"} <= set(sites)
    for site in sites.values():
        assert site["releaseState"] in {"unreleased", "released"}
        assert site["changePath"] in {"inPlace", "inFlightChange", "changeOrder"}


def test_order_release_view__unknown_order_404_naming_it() -> None:
    """An unknown order id answers a TMF 404 naming it — no project is
    invented, no project release state is disclosed."""
    result = call("GET", f"{ORDER_RELEASE_VIEWS}/{ORDER_UNKNOWN_ID}/releaseView")
    _assert_tmf_error(result, 404)
    assert ORDER_UNKNOWN_ID in result.body["message"]
    assert "site-a" not in json.dumps(result.body)


def test_order_release_view__malformed_order_id_404() -> None:
    """A malformed order id addresses nothing — TMF 404 before any lookup
    (T4: path ids are validated at the boundary)."""
    result = call("GET", f"{ORDER_RELEASE_VIEWS}/not-a-uuid/releaseView")
    _assert_tmf_error(result, 404)


def test_order_release_view__denied_403_no_site_data() -> None:
    """The order-scoped read is the M2M-only internal surface: a policy
    deny answers 403 Forbidden with no site, release state or project data,
    and authorization runs before the order link is looked up (no existence
    oracle)."""
    _seed_order_link(ORDER_LINKED_ID)
    set_policy(decision="EXPLICIT_DENY")
    denied = call("GET", f"{ORDER_RELEASE_VIEWS}/{ORDER_LINKED_ID}/releaseView")
    _assert_tmf_error(denied, 403)
    assert denied.body["reason"] == "Forbidden"
    body = json.dumps(denied.body)
    assert "site-a" not in body
    assert "site-b" not in body
    assert CUSTOMER_A not in body

    # Even an unknown order id is denied (the decision precedes existence).
    set_policy(decision="EXPLICIT_DENY")
    unknown = call("GET", f"{ORDER_RELEASE_VIEWS}/{ORDER_UNKNOWN_ID}/releaseView")
    _assert_tmf_error(unknown, 403)
    assert unknown.body["reason"] == "Forbidden"


def test_order_release_view__policy_unavailable_503_fails_closed() -> None:
    """An unavailable policy service refuses the read with a TMF 503
    PolicyServiceUnavailable — fail closed, never an unchecked 200."""
    _seed_order_link(ORDER_LINKED_ID)
    set_policy(raises=RuntimeError("VP timeout"))
    failed = call("GET", f"{ORDER_RELEASE_VIEWS}/{ORDER_LINKED_ID}/releaseView")
    _assert_tmf_error(failed, 503)
    assert failed.body["reason"] == "PolicyServiceUnavailable"
    assert "site-a" not in json.dumps(failed.body)


# ===========================================================================
# add-pm-assignment-and-checklists (task 12.2): explicit contract shape tests
# for the PM-workspace operations of project-management 1.5.0.
# ===========================================================================

UNASSIGNED_QUEUE = f"{BASE}/unassignedQueue"
ASSIGNMENT_RULES = f"{BASE}/projectAssignmentRule"
# assign-projects-through-user-groups (contract 1.6.0): the additive reads.
GROUP_QUEUE = f"{BASE}/groupQueue"
ASSIGNMENT_TARGET = f"{BASE}/assignmentTarget"
CHECKLIST_TEMPLATES = f"{BASE}/projectChecklistTemplate"
CHECKLISTS = f"{BASE}/projectChecklist"
CHECKLIST_ITEMS = f"{BASE}/projectChecklistItem"
ACCEPTANCES = f"{BASE}/projectAcceptance"
OVERDUE = f"{BASE}/overdueTask"
FOLLOW_UPS = f"{BASE}/myFollowUps"
MISSING_UUID = "00000000-0000-4000-8000-000000000001"


def _idem(key: str) -> dict[str, str]:
    return {"Idempotency-Key": key}


def _events_named(event_type: str) -> list[dict[str, Any]]:
    """The published CloudEvents envelopes of one event type."""
    suffix = f".{event_type}"
    return [e for e in published_envelopes() if str(e.get("type", "")).endswith(suffix)]


def _all_events() -> list[dict[str, Any]]:
    return list(published_envelopes())


def _create_project(
    customer: str = "c-1",
    name: str = "Contract project",
    *,
    closure_template_id: str | None = None,
    handoff_template_id: str | None = None,
    key: str = "key-project-create",
) -> Any:
    body: dict[str, Any] = {"customerExternalId": customer, "name": name}
    if closure_template_id is not None:
        body["closureTemplateId"] = closure_template_id
    if handoff_template_id is not None:
        body["handoffTemplateId"] = handoff_template_id
    return call("POST", CUSTOMER_PROJECTS, headers=_idem(key), json_body=body)


def _create_template(
    kind: str,
    name: str,
    items: list[dict[str, Any]],
    *,
    priority: int = 0,
    active: bool = True,
    key: str,
) -> Any:
    return call(
        "POST",
        CHECKLIST_TEMPLATES,
        headers=_idem(key),
        json_body={
            "kind": kind,
            "name": name,
            "priority": priority,
            "active": active,
            "items": items,
        },
    )


# --- Unassigned queue (summary-only cross-customer exception) ----------------


def test_unassigned_queue_lists_only_ownerless_projects_with_paging_headers() -> None:
    """Spec: 'New project appears in the unassigned queue' — a project with an
    owner leaves the queue; the collection pages with the TMF630 headers."""
    for row in dsql().tables["project_customer_project"]:
        if str(row["id"]) == str(PROJ_B_ID):
            row["owner_user_id"] = PM_SECOND_SUB
    result = call("GET", f"{UNASSIGNED_QUEUE}?offset=0&limit=10")
    assert result.status == 200, result.body
    assert result.headers["x-total-count"] == "1"
    assert result.headers["x-result-count"] == "1"
    assert [entry["id"] for entry in result.body] == [str(PROJ_A_ID)]
    assert result.body[0]["customerExternalId"] == CUSTOMER_A
    assert result.body[0].get("createdDate")


def test_unassigned_queue_entry_shape_is_the_summary_only_unassigned_queue_entry() -> (
    None
):
    """Contract: ``listUnassignedQueue`` returns ``UnassignedQueueEntry``
    items — the summary-only resource type (id, name, description, customer
    reference, state, readiness, timestamps) with no sites, tasks or other
    project detail. The entry is NOT a ``CustomerProject`` resource."""
    result = call("GET", UNASSIGNED_QUEUE)
    assert result.status == 200, result.body
    assert result.body, "the seeded owner-less projects appear in the queue"
    allowed_keys = {
        "id",
        "href",
        "@type",
        "@baseType",
        "@schemaLocation",
        "name",
        "description",
        "customerExternalId",
        "state",
        "executionReadiness",
        "createdDate",
        "lastUpdated",
    }
    for entry in result.body:
        assert entry["@type"] == "UnassignedQueueEntry", (
            "contract › UnassignedQueueEntry.@type is const 'UnassignedQueueEntry'"
        )
        assert set(entry) <= allowed_keys, (
            f"summary-only entry leaked non-schema attributes: "
            f"{sorted(set(entry) - allowed_keys)}"
        )
        assert "sites" not in entry and "tasks" not in entry


# --- Commands: Idempotency-Key + authentication ------------------------------


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("POST", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/claim", None),
        (
            "POST",
            f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/assign",
            {"targetOwner": PM_SECOND_SUB},
        ),
        (
            "POST",
            f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/transfer",
            {"targetOwner": PM_SECOND_SUB},
        ),
        ("POST", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/readyForExecution", None),
        (
            "POST",
            ASSIGNMENT_RULES,
            {"priority": 1, "customerExternalId": "c-1", "targetUserId": PM_SECOND_SUB},
        ),
        ("PATCH", f"{ASSIGNMENT_RULES}/{MISSING_UUID}", {"active": False}),
        ("DELETE", f"{ASSIGNMENT_RULES}/{MISSING_UUID}", None),
        (
            "POST",
            CHECKLIST_TEMPLATES,
            {"kind": "handoff", "name": "H", "items": [{"label": "Item"}]},
        ),
        ("PATCH", f"{CHECKLIST_TEMPLATES}/{MISSING_UUID}", {"name": "Renamed"}),
        ("DELETE", f"{CHECKLIST_TEMPLATES}/{MISSING_UUID}", None),
        ("POST", f"{CHECKLIST_ITEMS}/{MISSING_UUID}/complete", None),
        ("PATCH", f"{ACCEPTANCES}/{MISSING_UUID}", {"evidenceReference": "ev-1"}),
        ("DELETE", f"{ACCEPTANCES}/{MISSING_UUID}", None),
        ("POST", f"{PROJECT_TASKS}/{TASK_1_ID}/recall", None),
        ("POST", f"{PROJECT_TASKS}/{TASK_1_ID}/bypass", {"reason": "superseded"}),
        (
            "POST",
            f"{PROJECT_TASKS}/{TASK_1_ID}/transfer",
            {"targetOwner": PM_SECOND_SUB},
        ),
    ],
)
def test_new_commands_require_idempotency_key(
    method: str, path: str, body: dict[str, Any] | None
) -> None:
    """AGENTS.md §8.2 / contract: every PM-workspace command requires an
    ``Idempotency-Key`` — missing → TMF 400 ``MissingIdempotencyKey``."""
    result = call(
        method,
        path,
        json_body=body,
        content_type=(
            "application/merge-patch+json" if method == "PATCH" else "application/json"
        ),
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "MissingIdempotencyKey"


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("GET", UNASSIGNED_QUEUE, None),
        ("GET", ASSIGNMENT_RULES, None),
        (
            "POST",
            ASSIGNMENT_RULES,
            {"priority": 1, "customerExternalId": "c-1", "targetUserId": PM_SECOND_SUB},
        ),
        ("GET", CHECKLIST_TEMPLATES, None),
        ("GET", CHECKLISTS, None),
        ("GET", CHECKLIST_ITEMS, None),
        ("POST", f"{CHECKLIST_ITEMS}/{MISSING_UUID}/complete", None),
        ("GET", ACCEPTANCES, None),
        ("PATCH", f"{ACCEPTANCES}/{MISSING_UUID}", {}),
        ("DELETE", f"{ACCEPTANCES}/{MISSING_UUID}", None),
        ("GET", OVERDUE, None),
        ("GET", FOLLOW_UPS, None),
        ("POST", f"{PROJECT_TASKS}/{TASK_1_ID}/recall", None),
        # assign-projects-through-user-groups (contract 1.6.0): the two new
        # reads require a token like every other operation.
        ("GET", GROUP_QUEUE, None),
        ("GET", f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}", None),
    ],
)
def test_new_operations_require_authentication(
    method: str, path: str, body: dict[str, Any] | None
) -> None:
    """Spec: 'Unauthenticated queue request is refused' (and the platform-wide
    401 rule) — no bearer token → TMF 401 ``MissingToken`` with no data."""
    result = call(
        method,
        path,
        headers={"Authorization": None},
        json_body=body,
        content_type=(
            "application/merge-patch+json" if method == "PATCH" else "application/json"
        ),
    )
    _assert_tmf_error(result, 401)
    assert result.body["reason"] == "MissingToken"
    assert not isinstance(result.body, list)


# --- Claim / assign / transfer + events + idempotent replay ------------------


def test_claim_by_covering_pm_succeeds_records_history_and_publishes_event() -> None:
    """Spec: 'Project manager claims an unassigned project' and 'Assignment
    removes the project from the queue' and 'Project assignment publishes
    exactly one event' — 200, owner set, history recorded with actor and
    timestamp, queue entry gone, exactly one
    ``CustomerProjectAssignmentChangeEvent`` with a populated ``correlationid``,
    and a replay with the same key returns the original result without a
    second history row or event."""
    set_caller(PM_CALLER)  # pm-contract-sub, active PM covering c-1
    claimed = call(
        "POST", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/claim", headers=_idem("key-claim-1")
    )
    assert claimed.status == 200, claimed.body
    assert claimed.body["ownerUserId"] == PM_CALLER.subject
    assert claimed.body["executionReadiness"] == "pending"

    # The queue no longer lists the project.
    queue = call("GET", UNASSIGNED_QUEUE)
    assert str(PROJ_A_ID) not in {entry["id"] for entry in queue.body}

    history = [
        row
        for row in table_rows("project_assignment_history")
        if str(row.get("customer_project_id")) == str(PROJ_A_ID)
    ]
    assert len(history) == 1
    assert history[0]["mode"] == "claim"
    assert history[0]["owner_user_id"] == PM_CALLER.subject
    assert history[0]["actor_user_id"] == PM_CALLER.subject
    assert history[0].get("acted_at")

    events = _events_named("CustomerProjectAssignmentChangeEvent")
    assert len(events) == 1
    envelope = events[0]
    assert envelope["type"] == (
        "galaxy.project-management.CustomerProjectAssignmentChangeEvent"
    )
    assert envelope["source"] == "urn:galaxy:project-management"
    assert envelope["subject"] == str(PROJ_A_ID)
    assert envelope.get("correlationid")
    event = envelope["data"]["event"]
    assert event["customerProjectId"] == str(PROJ_A_ID)
    assert event["assignment"]["ownerUserId"] == PM_CALLER.subject
    assert event["assignment"]["previousOwnerUserId"] is None
    assert event["assignment"]["mode"] == "claim"

    # Idempotent replay: same status/body, no second history row, no second event.
    replay = call(
        "POST", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/claim", headers=_idem("key-claim-1")
    )
    assert replay.status == 200
    assert replay.body == claimed.body
    assert len(table_rows("project_assignment_history")) == 1
    assert len(_events_named("CustomerProjectAssignmentChangeEvent")) == 1


def test_second_claim_with_a_new_key_is_409_already_claimed() -> None:
    """Spec: 'Concurrent claims resolve to one winner' (the sequential
    invariant) — a second claim of the now-owned project with a different
    key is refused 409 ``AlreadyClaimed`` with a TMF Error body; the owner
    stays the first claimant."""
    set_caller(PM_CALLER)
    first = call(
        "POST", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/claim", headers=_idem("key-race-1")
    )
    assert first.status == 200
    second = call(
        "POST", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/claim", headers=_idem("key-race-2")
    )
    _assert_tmf_error(second, 409)
    assert second.body["reason"] == "AlreadyClaimed"
    owner = call("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}").body["ownerUserId"]
    assert owner == PM_CALLER.subject
    assert len(table_rows("project_assignment_history")) == 1


def test_claim_by_non_covering_pm_is_400_invalid_target_no_mutation_no_event() -> None:
    """Spec: 'Claim by a project manager who does not cover the project's
    customer is rejected' — 400 ``InvalidTarget``, project stays unassigned,
    no history row, no event."""
    set_caller(PM_CALLER)  # covers c-1 only; PROJ_B is c-2
    result = call(
        "POST", f"{CUSTOMER_PROJECTS}/{PROJ_B_ID}/claim", headers=_idem("key-cover-1")
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "InvalidTarget"
    assert table_rows("project_assignment_history") == []
    assert outbox_rows() == []
    assert call("GET", f"{CUSTOMER_PROJECTS}/{PROJ_B_ID}").body["ownerUserId"] is None


def test_assign_and_transfer_record_ownership_and_publish_events() -> None:
    """Spec: 'Program manager assigns a project manually', 'Owning project
    manager transfers a project' and 'Project assignment publishes exactly
    one event' — assign then transfer: history rows carry previous/new owner,
    mode, actor and timestamp; one event per change."""
    assigned = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/assign",
        headers=_idem("key-assign-1"),
        json_body={"targetOwner": PM_CALLER.subject},
    )
    assert assigned.status == 200, assigned.body
    assert assigned.body["ownerUserId"] == PM_CALLER.subject

    transferred = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/transfer",
        headers=_idem("key-transfer-1"),
        json_body={"targetOwner": PM_SECOND_SUB},
    )
    assert transferred.status == 200, transferred.body
    assert transferred.body["ownerUserId"] == PM_SECOND_SUB

    history = [
        row
        for row in table_rows("project_assignment_history")
        if str(row.get("customer_project_id")) == str(PROJ_A_ID)
    ]
    assert [row["mode"] for row in history] == ["assign", "transfer"]
    assert history[0]["previous_owner_user_id"] is None
    assert history[0]["owner_user_id"] == PM_CALLER.subject
    assert history[0]["actor_user_id"] == ADMIN_CALLER.subject
    assert history[1]["previous_owner_user_id"] == PM_CALLER.subject
    assert history[1]["owner_user_id"] == PM_SECOND_SUB
    assert history[1]["actor_user_id"] == ADMIN_CALLER.subject

    events = _events_named("CustomerProjectAssignmentChangeEvent")
    assert len(events) == 2
    second = events[1]["data"]["event"]["assignment"]
    assert second["previousOwnerUserId"] == PM_CALLER.subject
    assert second["ownerUserId"] == PM_SECOND_SUB
    assert second["mode"] == "transfer"


@pytest.mark.parametrize(
    "path,target",
    [
        (f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/assign", "no-such-user"),
        (f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/assign", INTERNAL_READ_ONLY_SUB),
        (f"{CUSTOMER_PROJECTS}/{PROJ_B_ID}/assign", PM_CALLER.subject),
        (f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/transfer", "no-such-user"),
        (f"{CUSTOMER_PROJECTS}/{PROJ_B_ID}/transfer", PM_CALLER.subject),
    ],
)
def test_assignment_to_invalid_or_uncovered_target_is_400_invalid_target(
    path: str, target: str
) -> None:
    """Spec: 'Assignment to an invalid target is rejected' and 'Assignment to a
    target outside the project's customer coverage is rejected' — 400
    ``InvalidTarget``, owner unchanged, no history row, no event."""
    result = call(
        "POST",
        path,
        headers=_idem("key-invalid-target"),
        json_body={"targetOwner": target},
    )
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "InvalidTarget"
    assert table_rows("project_assignment_history") == []
    assert outbox_rows() == []


def test_assignment_fails_closed_503_when_identity_directory_unreachable() -> None:
    """Spec: 'Assignment fails closed when the identity directory is
    unreachable' — 503 ``ServiceUnavailable`` and the owner is unchanged."""
    # Task 8.7: match only the identity_user status read
    # (directory._SELECT_USER_STATUS = "SELECT status FROM identity_user WHERE
    # user_id = %s"), not the shared coverage query that also reads
    # identity_user_group_member / identity_user_group_customer (which returns
    # 503 PolicyServiceUnavailable earlier inside authorize()).
    dsql()._fail_on = "FROM identity_user WHERE"
    result = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/assign",
        headers=_idem("key-dir-down"),
        json_body={"targetOwner": PM_CALLER.subject},
    )
    _assert_tmf_error(result, 503)
    assert result.body["reason"] == "ServiceUnavailable"
    assert table_rows("project_assignment_history") == []
    assert outbox_rows() == []
    assert call("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}").body["ownerUserId"] is None


def test_assignment_policy_deny_is_403_no_change_and_policy_unavailable_503() -> None:
    """Contract 403/503 shapes for the assignment commands: a policy deny
    changes nothing and publishes nothing; an unavailable policy service fails
    closed with 503 ``PolicyServiceUnavailable``."""
    set_policy(decision="EXPLICIT_DENY")
    denied = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/transfer",
        headers=_idem("key-deny-transfer"),
        json_body={"targetOwner": PM_SECOND_SUB},
    )
    _assert_tmf_error(denied, 403)
    assert table_rows("project_assignment_history") == []
    assert outbox_rows() == []

    reset_harness()
    set_policy(raises=RuntimeError("VP timeout"))
    failed = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/claim",
        headers=_idem("key-503-claim"),
    )
    _assert_tmf_error(failed, 503)
    assert failed.body["reason"] == "PolicyServiceUnavailable"
    assert table_rows("project_assignment_history") == []


def test_assignment_unknown_or_malformed_project_id_is_404() -> None:
    """The envelope loads the target row before any write: unknown or
    malformed project id → TMF 404 naming nothing sensitive, no mutation."""
    unknown = call(
        "POST", f"{CUSTOMER_PROJECTS}/{MISSING_UUID}/claim", headers=_idem("key-404-1")
    )
    _assert_tmf_error(unknown, 404)
    assert MISSING_UUID in unknown.body["message"]

    malformed = call(
        "POST", f"{CUSTOMER_PROJECTS}/not-a-uuid/claim", headers=_idem("key-404-2")
    )
    _assert_tmf_error(malformed, 404)

    no_events = _all_events()
    assert no_events == []
    assert table_rows("project_assignment_history") == []


# --- Rule CRUD + audit + conflict -------------------------------------------


def test_assignment_rule_create_list_get_patch_delete_with_audit_rows() -> None:
    """Contract: rule CRUD round-trip; closed payloads reject unknown keys;
    every mutation writes one ``identity_audit_entry`` row (TM-5) with the
    action, target rule id and the verified actor; the rule list pages with
    TMF630 headers and filters ``active``/``customerExternalId``."""
    created = call(
        "POST",
        ASSIGNMENT_RULES,
        headers=_idem("key-rule-create"),
        json_body={
            "priority": 1,
            "customerExternalId": "c-1",
            "targetUserId": PM_SECOND_SUB,
            "active": True,
        },
    )
    assert created.status == 201, created.body
    assert created.body["@type"] == "ProjectAssignmentRule"
    assert created.body["priority"] == 1
    assert created.body["customerExternalId"] == "c-1"
    assert created.body["targetUserId"] == PM_SECOND_SUB
    assert created.body["active"] is True
    assert created.headers["location"] == created.body["href"]
    rule_id = created.body["id"]

    listed = call("GET", f"{ASSIGNMENT_RULES}?active=true&customerExternalId=c-1")
    assert listed.status == 200
    assert listed.headers["x-total-count"] == "1"
    assert [item["id"] for item in listed.body] == [rule_id]
    assert call("GET", f"{ASSIGNMENT_RULES}?customerExternalId=c-9").body == []

    fetched = call("GET", f"{ASSIGNMENT_RULES}/{rule_id}")
    assert fetched.status == 200
    assert fetched.body["id"] == rule_id

    patched = call(
        "PATCH",
        f"{ASSIGNMENT_RULES}/{rule_id}",
        headers=_idem("key-rule-patch"),
        json_body={"active": False},
        content_type="application/merge-patch+json",
    )
    assert patched.status == 200
    assert patched.body["active"] is False
    assert patched.body["priority"] == 1

    deleted = call(
        "DELETE", f"{ASSIGNMENT_RULES}/{rule_id}", headers=_idem("key-rule-delete")
    )
    assert deleted.status == 204
    assert deleted.body is None

    gone = call("GET", f"{ASSIGNMENT_RULES}/{rule_id}")
    _assert_tmf_error(gone, 404)

    audits = [
        row
        for row in audit_rows()
        if row.get("action") in ("rule.create", "rule.update", "rule.delete")
    ]
    assert [row["action"] for row in audits] == [
        "rule.create",
        "rule.update",
        "rule.delete",
    ]
    assert all(row["target"] == rule_id for row in audits)
    assert all(row["actor"] == ADMIN_CALLER.subject for row in audits)


def test_assignment_rule_closed_payload_and_duplicate_priority() -> None:
    """The rule payload is closed (unknown key → 400 naming it) and a priority
    already used by another rule is a TMF 409 Conflict (unique priority)."""
    unknown_key = call(
        "POST",
        ASSIGNMENT_RULES,
        headers=_idem("key-rule-unknown-key"),
        json_body={
            "priority": 5,
            "customerExternalId": "c-1",
            "targetUserId": PM_SECOND_SUB,
            "bogus": True,
        },
    )
    _assert_tmf_error(unknown_key, 400)

    created = call(
        "POST",
        ASSIGNMENT_RULES,
        headers=_idem("key-rule-dup-1"),
        json_body={
            "priority": 7,
            "customerExternalId": "c-1",
            "targetUserId": PM_SECOND_SUB,
        },
    )
    assert created.status == 201
    dsql()._unique_violation_on = "INSERT INTO project_assignment_rule"
    duplicate = call(
        "POST",
        ASSIGNMENT_RULES,
        headers=_idem("key-rule-dup-2"),
        json_body={
            "priority": 7,
            "customerExternalId": "c-2",
            "targetUserId": PM_SECOND_SUB,
        },
    )
    _assert_tmf_error(duplicate, 409)
    assert duplicate.body["reason"] == "Conflict"
    assert len(table_rows("project_assignment_rule")) == 1


# --- Checklist templates (closure invariant, immutable items, TemplateInUse) --


def test_closure_template_requires_mandatory_customer_acceptance_item() -> None:
    """Spec: 'Closure template without a mandatory customer-acceptance item is
    rejected' — 400 ``ClosureAcceptanceItemRequired`` on create; nothing
    stored, no audit row, no event. A template with the item is 201."""
    without_item = _create_template(
        "closure",
        "No acceptance",
        [{"label": "Supplier clearance", "mandatory": True}],
        key="key-tpl-bad-1",
    )
    _assert_tmf_error(without_item, 400)
    assert without_item.body["reason"] == "ClosureAcceptanceItemRequired"

    optional_only = _create_template(
        "closure",
        "Optional acceptance",
        [{"label": "Acceptance", "mandatory": False, "itemKey": "customerAcceptance"}],
        key="key-tpl-bad-2",
    )
    _assert_tmf_error(optional_only, 400)
    assert optional_only.body["reason"] == "ClosureAcceptanceItemRequired"

    assert table_rows("project_checklist_template") == []
    assert [
        row
        for row in audit_rows()
        if str(row.get("action", "")).startswith("template.")
    ] == []
    assert _all_events() == []

    good = _create_template(
        "closure",
        "Closure",
        [
            {"label": "Supplier clearance", "mandatory": True},
            {
                "label": "Customer acceptance",
                "mandatory": True,
                "itemKey": "customerAcceptance",
            },
        ],
        key="key-tpl-good",
    )
    assert good.status == 201, good.body
    assert good.body["kind"] == "closure"
    assert [item["mandatory"] for item in good.body["items"]] == [True, True]
    assert len(table_rows("project_checklist_template")) == 1


def test_handoff_template_crud_items_immutable_and_update_revalidates_closure() -> None:
    """Spec: 'Admin creates a handoff template with mandatory and optional
    items' — 201 with items and flags; PATCH only accepts name/active (items
    are immutable → 400); a stored closure template lacking the mandatory
    customerAcceptance item is refused 400 on update with nothing changed and
    no audit row (the update re-validates the stored items)."""
    created = _create_template(
        "handoff",
        "Sales handoff",
        [
            {"label": "Signed order form", "mandatory": True},
            {"label": "Kickoff notes", "mandatory": False},
        ],
        key="key-tpl-handoff",
    )
    assert created.status == 201, created.body
    assert created.body["name"] == "Sales handoff"
    assert [(i["label"], i["mandatory"]) for i in created.body["items"]] == [
        ("Signed order form", True),
        ("Kickoff notes", False),
    ]
    template_id = created.body["id"]

    immutable = call(
        "PATCH",
        f"{CHECKLIST_TEMPLATES}/{template_id}",
        headers=_idem("key-tpl-items-patch"),
        json_body={"items": [{"label": "Changed"}]},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(immutable, 400)

    renamed = call(
        "PATCH",
        f"{CHECKLIST_TEMPLATES}/{template_id}",
        headers=_idem("key-tpl-rename"),
        json_body={"name": "Renamed handoff", "active": False},
        content_type="application/merge-patch+json",
    )
    assert renamed.status == 200, renamed.body
    assert renamed.body["name"] == "Renamed handoff"
    assert renamed.body["active"] is False

    # A legacy/seeded closure template without the mandatory acceptance item
    # cannot be updated (re-validated against the stored items).
    seed_rows(
        "project_checklist_template",
        [
            {
                "id": "b0000000-0000-4000-8000-000000000001",
                "kind": "closure",
                "name": "Legacy closure",
                "priority": 0,
                "active": True,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            }
        ],
    )
    seed_rows(
        "project_checklist_template_item",
        [
            {
                "id": "b0000000-0000-4000-8000-000000000011",
                "template_id": "b0000000-0000-4000-8000-000000000001",
                "label": "Invoice clearance",
                "mandatory": True,
                "item_key": None,
                "default_owner_user_id": None,
                "document_type_binding": None,
                "position": 0,
            }
        ],
    )
    before = [dict(row) for row in table_rows("project_checklist_template")]
    before_audits = len(audit_rows())
    refused = call(
        "PATCH",
        f"{CHECKLIST_TEMPLATES}/b0000000-0000-4000-8000-000000000001",
        headers=_idem("key-tpl-legacy-update"),
        json_body={"name": "Changed"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "ClosureAcceptanceItemRequired"
    assert table_rows("project_checklist_template") == before
    assert len(audit_rows()) == before_audits

    actions = [
        row.get("action")
        for row in audit_rows()
        if str(row.get("target")) == template_id
    ]
    assert actions == ["template.create", "template.update"]


def test_template_in_use_refused_409_and_unused_delete_204() -> None:
    """Spec: 'Deleting an instantiated template is refused' (409
    ``TemplateInUse``) and 'Template change affects only subsequent projects'
    (instances copy items). An unused template deletes 204; the used one
    remains."""
    used = _create_template(
        "handoff",
        "Used handoff",
        [{"label": "A", "mandatory": True}],
        priority=5,
        key="key-tpl-used",
    )
    unused = _create_template(
        "handoff",
        "Unused handoff",
        [{"label": "B", "mandatory": False}],
        priority=9,
        key="key-tpl-unused",
    )
    assert used.status == 201 and unused.status == 201
    used_id = used.body["id"]
    unused_id = unused.body["id"]

    project = _create_project("c-1", "Template project", handoff_template_id=used_id)
    assert project.status == 201, project.body

    refused = call(
        "DELETE", f"{CHECKLIST_TEMPLATES}/{used_id}", headers=_idem("key-tpl-del-used")
    )
    _assert_tmf_error(refused, 409)
    assert refused.body["reason"] == "TemplateInUse"
    assert call("GET", f"{CHECKLIST_TEMPLATES}/{used_id}").status == 200

    deleted = call(
        "DELETE",
        f"{CHECKLIST_TEMPLATES}/{unused_id}",
        headers=_idem("key-tpl-del-unused"),
    )
    assert deleted.status == 204
    assert call("GET", f"{CHECKLIST_TEMPLATES}/{unused_id}").status == 404

    delete_audits = [
        row
        for row in audit_rows()
        if row.get("action") == "template.delete" and row.get("target") == unused_id
    ]
    assert len(delete_audits) == 1


# --- Checklists, gates and acceptance (spec scenarios, contract shapes) ------


def test_checklist_lifecycle_readiness_closure_and_acceptance() -> None:
    """The end-to-end contract shapes for the revised spec:

    * manual create with an explicit closure template instantiates an open
      checklist from it (the lowest-priority active default for handoff);
    * readiness is refused 409 ``OpenMandatoryChecklistItems`` with
      ``openItems[]`` naming the open mandatory item (project stays pending);
    * completing the item records actor + timestamp, publishes one
      ``ProjectChecklistStateChangeEvent`` and readiness then succeeds;
    * closure is refused 409 ``OpenMandatoryClosureItems`` with ``openItems[]``
      while the mandatory closure items are open;
    * completing the reserved item with an evidence reference captures the
      immutable acceptance (one record, actor, timestamp, evidence);
    * a second capture with a different key is 409 ``ImmutableRecord``;
    * closing succeeds (200, state closed) once items are complete and the
      acceptance is captured; the acceptance stays retrievable unchanged;
    * PATCH/DELETE of the acceptance are always 409 ``ImmutableRecord``.
    """
    handoff = _create_template(
        "handoff",
        "Handoff",
        [{"label": "Confirm site access", "mandatory": True}],
        priority=1,
        key="key-life-handoff",
    )
    closure = _create_template(
        "closure",
        "Closure",
        [
            {"label": "Supplier invoice clearance", "mandatory": True},
            {
                "label": "Customer acceptance",
                "mandatory": True,
                "itemKey": "customerAcceptance",
            },
        ],
        priority=1,
        key="key-life-closure",
    )
    assert handoff.status == 201 and closure.status == 201

    created = _create_project(
        "c-1",
        "Lifecycle project",
        closure_template_id=closure.body["id"],
        key="key-life-create",
    )
    assert created.status == 201, created.body
    project_id = created.body["id"]
    assert created.body["ownerUserId"] is None
    assert created.body["executionReadiness"] == "pending"

    checklists = call("GET", f"{CHECKLISTS}?customerProjectId={project_id}")
    assert checklists.status == 200
    assert checklists.headers["x-total-count"] == "2"
    by_kind = {row["kind"]: row for row in checklists.body}
    assert by_kind["handoff"]["templateId"] == handoff.body["id"]
    assert by_kind["closure"]["templateId"] == closure.body["id"]
    assert all(row["customerProjectId"] == project_id for row in checklists.body)

    handoff_items = call(
        "GET", f"{CHECKLIST_ITEMS}?projectChecklistId={by_kind['handoff']['id']}"
    )
    assert handoff_items.status == 200
    assert len(handoff_items.body) == 1
    handoff_item = handoff_items.body[0]
    assert handoff_item["label"] == "Confirm site access"
    assert handoff_item["mandatory"] is True
    assert handoff_item["state"] == "open"

    closure_items = call(
        "GET", f"{CHECKLIST_ITEMS}?projectChecklistId={by_kind['closure']['id']}"
    )
    assert closure_items.status == 200
    assert [item["label"] for item in closure_items.body] == [
        "Supplier invoice clearance",
        "Customer acceptance",
    ]
    invoice_item, acceptance_item = closure_items.body
    assert acceptance_item["label"] == "Customer acceptance"

    # Readiness refused while the mandatory handoff item is open.
    events_before = len(_all_events())
    gate = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/readyForExecution",
        headers=_idem("key-ready-1"),
    )
    _assert_tmf_error(gate, 409)
    assert gate.body["reason"] == "OpenMandatoryChecklistItems"
    assert gate.body["openItems"] == [
        {
            "id": handoff_item["id"],
            "label": "Confirm site access",
            "mandatory": True,
        }
    ]
    assert gate.body["message"].count(handoff_item["id"]) == 1
    assert len(_all_events()) == events_before
    assert (
        call("GET", f"{CUSTOMER_PROJECTS}/{project_id}").body["executionReadiness"]
        == "pending"
    )

    # Completing the item records actor + timestamp and publishes one event.
    completed = call(
        "POST",
        f"{CHECKLIST_ITEMS}/{handoff_item['id']}/complete",
        headers=_idem("key-complete-handoff"),
    )
    assert completed.status == 200, completed.body
    assert completed.body["state"] == "complete"
    assert completed.body["completedByUserId"] == ADMIN_CALLER.subject
    assert completed.body.get("completedAt")
    checklist_events = _events_named("ProjectChecklistStateChangeEvent")
    assert len(checklist_events) == 1
    assert checklist_events[0]["subject"] == by_kind["handoff"]["id"]
    assert (
        checklist_events[0]["data"]["event"]["projectChecklistItemId"]
        == (handoff_item["id"])
    )
    assert checklist_events[0]["data"]["event"]["completedByUserId"] == (
        ADMIN_CALLER.subject
    )
    assert checklist_events[0].get("correlationid")

    # Re-completing the same item is an idempotent no-op (no second event).
    again = call(
        "POST",
        f"{CHECKLIST_ITEMS}/{handoff_item['id']}/complete",
        headers=_idem("key-complete-handoff-2"),
    )
    assert again.status == 200
    assert again.body["completedByUserId"] == ADMIN_CALLER.subject
    assert len(_events_named("ProjectChecklistStateChangeEvent")) == 1

    ready = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/readyForExecution",
        headers=_idem("key-ready-2"),
    )
    assert ready.status == 200, ready.body
    assert ready.body["executionReadiness"] == "ready"

    # Closure refused while mandatory closure items are open.
    close_gate = call(
        "PATCH",
        f"{CUSTOMER_PROJECTS}/{project_id}",
        headers=_idem("key-close-1"),
        json_body={"state": "closed"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(close_gate, 409)
    assert close_gate.body["reason"] == "OpenMandatoryClosureItems"
    assert {item["id"] for item in close_gate.body["openItems"]} == {
        invoice_item["id"],
        acceptance_item["id"],
    }
    assert close_gate.body["message"].count(invoice_item["id"]) == 1
    assert call("GET", f"{CUSTOMER_PROJECTS}/{project_id}").body["state"] == "active"

    # Complete the non-acceptance mandatory item: closure still refused because
    # the acceptance is not captured yet.
    invoice_done = call(
        "POST",
        f"{CHECKLIST_ITEMS}/{invoice_item['id']}/complete",
        headers=_idem("key-complete-invoice"),
    )
    assert invoice_done.status == 200
    assert invoice_done.body["state"] == "complete"
    still_open = call(
        "PATCH",
        f"{CUSTOMER_PROJECTS}/{project_id}",
        headers=_idem("key-close-2"),
        json_body={"state": "closed"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(still_open, 409)
    assert still_open.body["reason"] == "OpenMandatoryClosureItems"
    assert [item["id"] for item in still_open.body["openItems"]] == [
        acceptance_item["id"]
    ]
    assert call("GET", f"{CUSTOMER_PROJECTS}/{project_id}").body["state"] == "active"

    # The non-acceptance completion captures no acceptance.
    assert call("GET", f"{ACCEPTANCES}?customerProjectId={project_id}").body == []

    # Complete the reserved customer-acceptance item with an evidence ref.
    captured = call(
        "POST",
        f"{CHECKLIST_ITEMS}/{acceptance_item['id']}/complete",
        headers=_idem("key-complete-acceptance"),
        json_body={"evidenceReference": "ev-1"},
    )
    assert captured.status == 200, captured.body
    assert captured.body["state"] == "complete"
    assert captured.body["completedByUserId"] == ADMIN_CALLER.subject

    acceptances = call("GET", f"{ACCEPTANCES}?customerProjectId={project_id}")
    assert acceptances.status == 200
    assert acceptances.headers["x-total-count"] == "1"
    assert len(acceptances.body) == 1
    acceptance = acceptances.body[0]
    assert acceptance["customerProjectId"] == project_id
    assert acceptance["acceptedByUserId"] == ADMIN_CALLER.subject
    assert acceptance["acceptedAt"]
    assert acceptance["evidenceReference"] == "ev-1"
    acceptance_id = acceptance["id"]

    # A second capture with a different Idempotency-Key is 409 ImmutableRecord.
    second = call(
        "POST",
        f"{CHECKLIST_ITEMS}/{acceptance_item['id']}/complete",
        headers=_idem("key-complete-acceptance-2"),
        json_body={"evidenceReference": "ev-2"},
    )
    _assert_tmf_error(second, 409)
    assert second.body["reason"] == "ImmutableRecord"
    assert len(call("GET", f"{ACCEPTANCES}?customerProjectId={project_id}").body) == 1

    # PATCH/DELETE of the acceptance are always 409 ImmutableRecord.
    patch = call(
        "PATCH",
        f"{ACCEPTANCES}/{acceptance_id}",
        headers=_idem("key-acceptance-patch"),
        json_body={"evidenceReference": "ev-3"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(patch, 409)
    assert patch.body["reason"] == "ImmutableRecord"
    delete = call(
        "DELETE",
        f"{ACCEPTANCES}/{acceptance_id}",
        headers=_idem("key-acceptance-delete"),
    )
    _assert_tmf_error(delete, 409)
    assert delete.body["reason"] == "ImmutableRecord"

    # Closure now succeeds and publishes the delivered state event.
    closed = call(
        "PATCH",
        f"{CUSTOMER_PROJECTS}/{project_id}",
        headers=_idem("key-close-3"),
        json_body={"state": "closed"},
        content_type="application/merge-patch+json",
    )
    assert closed.status == 200, closed.body
    assert closed.body["state"] == "closed"
    assert len(_events_named("CustomerProjectStateChangeEvent")) == 1

    # Acceptance stays retrievable unchanged after closure.
    fetched = call("GET", f"{ACCEPTANCES}/{acceptance_id}")
    assert fetched.status == 200
    assert fetched.body == acceptance


def test_checklist_item_resource_exposes_the_reserved_item_key() -> None:
    """Contract › ``ProjectChecklistItem`` declares the ``itemKey`` attribute
    copied from the template item; the portal identifies the reserved
    customer-acceptance item by ``item.itemKey === 'customerAcceptance'`` to
    render the evidence-reference field (task 10.9). The reserved item MUST
    carry ``itemKey: "customerAcceptance"`` on the API resource."""
    closure = _create_template(
        "closure",
        "Closure keyed",
        [
            {
                "label": "Customer acceptance",
                "mandatory": True,
                "itemKey": "customerAcceptance",
            }
        ],
        key="key-itemkey-closure",
    )
    assert closure.status == 201, closure.body
    created = _create_project(
        "c-1",
        "Item key project",
        closure_template_id=closure.body["id"],
        key="key-itemkey-project",
    )
    assert created.status == 201, created.body
    project_id = created.body["id"]
    checklists = call(
        "GET", f"{CHECKLISTS}?customerProjectId={project_id}&kind=closure"
    )
    assert len(checklists.body) == 1
    items = call(
        "GET", f"{CHECKLIST_ITEMS}?projectChecklistId={checklists.body[0]['id']}"
    )
    assert len(items.body) == 1
    assert items.body[0]["label"] == "Customer acceptance"
    assert items.body[0].get("itemKey") == "customerAcceptance"


def test_closure_refused_without_closure_checklist_409_no_closure_checklist() -> None:
    """Spec: 'Closing a project with no closure checklist is refused' — 409
    ``NoClosureChecklist`` naming the blocker; the project stays active and
    nothing is published."""
    result = call(
        "PATCH",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}",
        headers=_idem("key-close-no-checklist"),
        json_body={"state": "closed"},
        content_type="application/merge-patch+json",
    )
    _assert_tmf_error(result, 409)
    assert result.body["reason"] == "NoClosureChecklist"
    assert call("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}").body["state"] == "active"
    assert _all_events() == []


def test_manual_create_with_unknown_or_wrong_kind_template_is_404_no_project() -> None:
    """Spec: 'Unknown named template is rejected' and the wrong-kind explicit
    template → 404 with no project created (the creation transaction rolls
    back)."""
    closure = _create_template(
        "closure",
        "Closure only",
        [{"label": "Acceptance", "mandatory": True, "itemKey": "customerAcceptance"}],
        key="key-wrong-kind-closure",
    )
    assert closure.status == 201
    before = len(table_rows("project_customer_project"))

    unknown = _create_project(
        "c-1",
        "Unknown template",
        handoff_template_id=MISSING_UUID,
        key="key-unknown-tpl",
    )
    _assert_tmf_error(unknown, 404)
    assert MISSING_UUID in unknown.body["message"]

    wrong_kind = _create_project(
        "c-1",
        "Wrong kind",
        handoff_template_id=closure.body["id"],
        key="key-wrong-kind",
    )
    _assert_tmf_error(wrong_kind, 404)

    assert len(table_rows("project_customer_project")) == before
    assert table_rows("project_checklist") == []
    assert _all_events() == []


def test_project_create_without_active_template_creates_no_checklist_instance() -> None:
    """Spec: 'No active template of a kind creates no checklist instance' —
    the project exists, no checklist; readiness has no open mandatory items to
    block."""
    created = _create_project("c-1", "No templates", key="key-no-templates")
    assert created.status == 201, created.body
    project_id = created.body["id"]
    assert call("GET", f"{CHECKLISTS}?customerProjectId={project_id}").body == []
    ready = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{project_id}/readyForExecution",
        headers=_idem("key-ready-no-templates"),
    )
    assert ready.status == 200, ready.body
    assert ready.body["executionReadiness"] == "ready"


# --- Tasks lifecycle + events ------------------------------------------------


def test_recall_returns_task_to_pool_and_publishes_both_events() -> None:
    """Spec: 'Recalled task returns to the open pool' and 'Recall publishes a
    task-assignment event and a task-state event' — 200, owner null, status
    open, transition recorded; exactly one of each event in the outbox."""
    # Seed an in-progress task owned by pm-contract-sub on project A.
    seed_rows(
        "project_task",
        [
            {
                "id": "a1000000-0000-4000-8000-000000000777",
                "customer_project_id": PROJ_A_ID,
                "site_id": None,
                "title": "In-flight survey",
                "description": None,
                "owner": PM_CALLER.subject,
                "status": "inProgress",
                "due_date": None,
                "transitions": [],
                "created_by": ADMIN_CALLER.subject,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            }
        ],
    )
    task_id = "a1000000-0000-4000-8000-000000000777"
    result = call(
        "POST", f"{PROJECT_TASKS}/{task_id}/recall", headers=_idem("key-recall-1")
    )
    assert result.status == 200, result.body
    assert result.body["owner"] is None
    assert result.body["status"] == "open"
    assert len(result.body["transitions"]) >= 1

    assignment_events = _events_named("ProjectTaskAssignmentChangeEvent")
    state_events = _events_named("ProjectTaskStateChangeEvent")
    assert len(assignment_events) == 1
    assert len(state_events) == 1
    assert assignment_events[0]["subject"] == task_id
    event = assignment_events[0]["data"]["event"]
    assert event["ownerUserId"] is None
    assert event["status"] == "open"
    assert event["action"] == "recalled"
    assert event["actorUserId"] == ADMIN_CALLER.subject
    assert state_events[0]["subject"] == task_id
    assert state_events[0]["data"]["event"]["projectTask"]["status"] == "open"

    actions = [
        row
        for row in table_rows("project_task_action")
        if str(row.get("project_task_id")) == task_id
    ]
    assert len(actions) == 1
    assert actions[0]["action"] == "recall"
    assert actions[0]["actor_user_id"] == ADMIN_CALLER.subject
    assert actions[0].get("acted_at")


def test_bypass_requires_reason_publishes_state_only_and_removes_from_overdue() -> None:
    """Spec: 'Bypass without a reason is rejected' (400
    ``BypassReasonRequired``), 'Bypassed task with a reason leaves open
    counts' — status bypassed, recorded actor/timestamp/reason, exactly one
    ``ProjectTaskStateChangeEvent`` with status bypassed and no assignment
    event."""
    seed_rows(
        "project_task",
        [
            {
                "id": "a1000000-0000-4000-8000-000000000778",
                "customer_project_id": PROJ_A_ID,
                "site_id": None,
                "title": "Past due task",
                "description": None,
                "owner": PM_CALLER.subject,
                "status": "open",
                "due_date": SEED_TS,
                "transitions": [],
                "created_by": ADMIN_CALLER.subject,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            }
        ],
    )
    task_id = "a1000000-0000-4000-8000-000000000778"

    no_reason = call(
        "POST",
        f"{PROJECT_TASKS}/{task_id}/bypass",
        headers=_idem("key-bypass-empty"),
        json_body={"reason": "   "},
    )
    _assert_tmf_error(no_reason, 400)
    assert no_reason.body["reason"] == "BypassReasonRequired"
    assert outbox_rows() == []

    missing_reason = call(
        "POST",
        f"{PROJECT_TASKS}/{task_id}/bypass",
        headers=_idem("key-bypass-missing"),
        json_body={},
    )
    _assert_tmf_error(missing_reason, 400)

    bypassed = call(
        "POST",
        f"{PROJECT_TASKS}/{task_id}/bypass",
        headers=_idem("key-bypass-ok"),
        json_body={"reason": "superseded by task t-2"},
    )
    assert bypassed.status == 200, bypassed.body
    assert bypassed.body["status"] == "bypassed"
    state_events = _events_named("ProjectTaskStateChangeEvent")
    assert len(state_events) == 1
    assert state_events[0]["data"]["event"]["projectTask"]["status"] == "bypassed"
    assert _events_named("ProjectTaskAssignmentChangeEvent") == []

    actions = [
        row
        for row in table_rows("project_task_action")
        if str(row.get("project_task_id")) == task_id
    ]
    assert len(actions) == 1
    assert actions[0]["action"] == "bypass"
    assert actions[0]["reason"] == "superseded by task t-2"
    assert actions[0]["actor_user_id"] == ADMIN_CALLER.subject
    assert actions[0].get("acted_at")

    overdue = call("GET", OVERDUE)
    assert overdue.status == 200
    assert task_id not in {entry["id"] for entry in overdue.body}
    assert overdue.headers["x-total-count"] == str(len(overdue.body))


def test_bypass_and_recall_of_a_completed_task_are_409_task_final_state() -> None:
    """Spec: 'Bypassing a completed task is refused' / 'Recalling a completed
    task is refused' — 409 ``TaskFinalState``, state unchanged, no event."""
    seed_rows(
        "project_task",
        [
            {
                "id": "a1000000-0000-4000-8000-000000000779",
                "customer_project_id": PROJ_A_ID,
                "site_id": None,
                "title": "Done task",
                "description": None,
                "owner": PM_CALLER.subject,
                "status": "completed",
                "due_date": None,
                "transitions": [],
                "created_by": ADMIN_CALLER.subject,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            }
        ],
    )
    task_id = "a1000000-0000-4000-8000-000000000779"
    bypass = call(
        "POST",
        f"{PROJECT_TASKS}/{task_id}/bypass",
        headers=_idem("key-bypass-final"),
        json_body={"reason": "nope"},
    )
    _assert_tmf_error(bypass, 409)
    assert bypass.body["reason"] == "TaskFinalState"
    recall = call(
        "POST", f"{PROJECT_TASKS}/{task_id}/recall", headers=_idem("key-recall-final")
    )
    _assert_tmf_error(recall, 409)
    assert recall.body["reason"] == "TaskFinalState"
    assert call("GET", f"{PROJECT_TASKS}/{task_id}").body["status"] == "completed"
    assert outbox_rows() == []


def test_task_transfer_to_inactive_target_is_400_and_active_target_succeeds() -> None:
    """Spec: 'Task reassignment to an inactive target is rejected' (400
    ``InvalidTarget``) and 'Task reassignment to an active target is evented
    via the task update' — a transfer to an active user is 200, records the
    action and publishes one ``ProjectTaskAssignmentChangeEvent``."""
    seed_rows(
        "identity_user",
        [{"user_id": "u-deactivated", "status": "deactivated"}],
    )
    inactive = call(
        "POST",
        f"{PROJECT_TASKS}/{TASK_1_ID}/transfer",
        headers=_idem("key-transfer-task-inactive"),
        json_body={"targetOwner": "u-deactivated"},
    )
    _assert_tmf_error(inactive, 400)
    assert inactive.body["reason"] == "InvalidTarget"
    assert call("GET", f"{PROJECT_TASKS}/{TASK_1_ID}").body["owner"] == "pm-1"

    transferred = call(
        "POST",
        f"{PROJECT_TASKS}/{TASK_1_ID}/transfer",
        headers=_idem("key-transfer-task-active"),
        json_body={"targetOwner": PM_SECOND_SUB},
    )
    assert transferred.status == 200, transferred.body
    assert transferred.body["owner"] == PM_SECOND_SUB
    events = _events_named("ProjectTaskAssignmentChangeEvent")
    assert len(events) == 1
    assert events[0]["data"]["event"]["ownerUserId"] == PM_SECOND_SUB
    assert events[0]["data"]["event"]["previousOwnerUserId"] == "pm-1"
    assert events[0]["data"]["event"]["action"] == "transferred"


def test_task_update_owner_path_records_and_events_the_change() -> None:
    """Spec: 'Task reassignment to an active target is evented via the task
    update' — PATCH ``owner`` on the delivered task update records the action
    row and publishes one ``ProjectTaskAssignmentChangeEvent``."""
    patched = call(
        "PATCH",
        f"{PROJECT_TASKS}/{TASK_1_ID}",
        headers=_idem("key-patch-task-owner"),
        json_body={"owner": PM_SECOND_SUB},
        content_type="application/merge-patch+json",
    )
    assert patched.status == 200, patched.body
    assert patched.body["owner"] == PM_SECOND_SUB
    events = _events_named("ProjectTaskAssignmentChangeEvent")
    assert len(events) == 1
    assert events[0]["data"]["event"]["ownerUserId"] == PM_SECOND_SUB
    actions = [
        row
        for row in table_rows("project_task_action")
        if str(row.get("project_task_id")) == str(TASK_1_ID)
    ]
    assert len(actions) == 1
    assert actions[0]["action"] == "transfer"
    assert actions[0]["new_owner"] == PM_SECOND_SUB


# --- Follow-ups + overdue reads ----------------------------------------------


def test_my_follow_ups_shape_has_only_projects_and_tasks_no_checklist_items() -> None:
    """Spec: 'My follow-ups view' / contract ``MyFollowUps`` — the body has
    exactly ``projects`` and ``tasks`` (no ``checklistItems`` key anywhere);
    scoped to the caller (owned projects + open/in-progress tasks only)."""
    # Give the PM an owned project and an open task assigned to the PM.
    for row in dsql().tables["project_customer_project"]:
        if str(row["id"]) == str(PROJ_A_ID):
            row["owner_user_id"] = PM_CALLER.subject
    for row in dsql().tables["project_task"]:
        if str(row["id"]) == str(TASK_1_ID):
            row["owner"] = PM_CALLER.subject
    set_caller(PM_CALLER)
    result = call("GET", FOLLOW_UPS)
    assert result.status == 200, result.body
    assert set(result.body) == {"projects", "tasks"}
    assert "checklistItems" not in json.dumps(result.body)
    assert [project["id"] for project in result.body["projects"]] == [str(PROJ_A_ID)]
    assert [task["id"] for task in result.body["tasks"]] == [str(TASK_1_ID)]
    assert result.body["tasks"][0]["overdue"] is False

    # Another signed-in caller (no owned projects/tasks) sees an empty aggregate
    # — never the PM's entries.
    set_caller(PM_CALLER.__class__(kind="user", subject="someone-else", roles=()))
    other = call("GET", FOLLOW_UPS)
    assert other.status == 200
    assert other.body == {"projects": [], "tasks": []}


def test_overdue_task_entries_carry_contract_fields_and_paging_headers() -> None:
    """Spec: 'Past-due open task becomes overdue' / contract ``OverdueTask``
    — an entry carries the task, project, owner, due date and ``daysPastDue``;
    the collection pages with TMF630 headers."""
    seed_rows(
        "project_task",
        [
            {
                "id": "a1000000-0000-4000-8000-000000000780",
                "customer_project_id": PROJ_A_ID,
                "site_id": None,
                "title": "Overdue task",
                "description": None,
                "owner": PM_CALLER.subject,
                "status": "open",
                "due_date": SEED_TS,
                "transitions": [],
                "created_by": ADMIN_CALLER.subject,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            }
        ],
    )
    result = call("GET", f"{OVERDUE}?limit=10")
    assert result.status == 200, result.body
    assert result.headers["x-total-count"] == "1"
    assert result.headers["x-result-count"] == "1"
    entry = result.body[0]
    assert entry["id"] == "a1000000-0000-4000-8000-000000000780"
    assert entry["@type"] == "OverdueTask"
    assert entry["customerProjectId"] == str(PROJ_A_ID)
    assert entry["customerExternalId"] == CUSTOMER_A
    assert entry["owner"] == PM_CALLER.subject
    assert entry["dueDate"]
    assert entry["daysPastDue"] >= 1
    assert entry["href"].endswith(f"/projectTask/{entry['id']}")


def test_internal_read_only_overdue_read_is_allowed_and_queue_read_is_denied() -> None:
    """Spec: 'Read-only caller sees all overdue tasks' / 'Read-only user
    cannot read the unassigned queue' — with a scripted policy decision the
    overdue collection is a 200 for the read-only caller; the 403 shape is the
    queue read denied by policy."""
    set_caller(INTERNAL_READ_ONLY_CALLER)
    assert call("GET", OVERDUE).status == 200
    assert call("GET", FOLLOW_UPS).status == 200

    set_policy(decision="EXPLICIT_DENY")
    denied = call("GET", UNASSIGNED_QUEUE)
    _assert_tmf_error(denied, 403)
    assert not isinstance(denied.body, list)


# --- Contract query-parameter validation on the new collections ---------------


_NEW_COLLECTION_FIELDS = [
    ASSIGNMENT_RULES,
    CHECKLIST_TEMPLATES,
    CHECKLISTS,
    CHECKLIST_ITEMS,
    ACCEPTANCES,
    OVERDUE,
]


@pytest.mark.parametrize("path", _NEW_COLLECTION_FIELDS)
def test_new_collections_reject_an_unknown_fields_attribute(path: str) -> None:
    """TMF630: ``fields=`` is validated against the contract allow-list — an
    unknown attribute is a TMF 400 naming it (the delivered read handlers use
    ``parse_fields``; a schema-violating request must not be accepted)."""
    result = call("GET", f"{path}?fields=totallyUnknown")
    _assert_tmf_error(result, 400)
    assert result.body["reason"] == "InvalidInput"


@pytest.mark.parametrize(
    "path",
    [
        f"{CHECKLISTS}?customerProjectId=",
        f"{CHECKLISTS}?kind=not-a-kind",
        f"{CHECKLIST_ITEMS}?projectChecklistId=",
        f"{CHECKLIST_ITEMS}?state=not-a-state",
        f"{CHECKLIST_TEMPLATES}?kind=not-a-kind",
        f"{ACCEPTANCES}?customerProjectId=",
        f"{OVERDUE}?customerProjectId=",
    ],
)
def test_new_collections_reject_empty_or_out_of_enum_filters(path: str) -> None:
    """Every string filter declares ``minLength: 1`` and the enum filters
    declare their values; a schema-violating query is rejected with a TMF 400
    (never silently treated as no filter)."""
    result = call("GET", path)
    _assert_tmf_error(result, 400)


def test_template_change_affects_only_subsequent_projects() -> None:
    """Spec: 'Template change affects only subsequent projects' — the project
    created from the first template keeps its copied items; a later project
    copies the changed default template's items."""
    first = _create_template(
        "handoff",
        "First handoff",
        [{"label": "Signed order form", "mandatory": True}],
        priority=1,
        active=True,
        key="key-tpl-scope-first",
    )
    assert first.status == 201, first.body
    project_one = _create_project(
        "c-1",
        "First project",
        handoff_template_id=first.body["id"],
        key="key-tpl-scope-p1",
    )
    assert project_one.status == 201, project_one.body
    p1 = project_one.body["id"]

    second = _create_template(
        "handoff",
        "Second handoff",
        [{"label": "Kickoff notes", "mandatory": False}],
        priority=2,
        active=True,
        key="key-tpl-scope-second",
    )
    assert second.status == 201, second.body
    deactivated = call(
        "PATCH",
        f"{CHECKLIST_TEMPLATES}/{first.body['id']}",
        headers=_idem("key-tpl-scope-deactivate"),
        json_body={"active": False},
        content_type="application/merge-patch+json",
    )
    assert deactivated.status == 200, deactivated.body

    project_two = _create_project("c-1", "Second project", key="key-tpl-scope-p2")
    assert project_two.status == 201, project_two.body
    p2 = project_two.body["id"]

    def handoff_items(project_id: str) -> list[dict[str, Any]]:
        checklists = call(
            "GET", f"{CHECKLISTS}?customerProjectId={project_id}&kind=handoff"
        )
        assert len(checklists.body) == 1
        items = call(
            "GET", f"{CHECKLIST_ITEMS}?projectChecklistId={checklists.body[0]['id']}"
        )
        return items.body

    assert [item["label"] for item in handoff_items(p1)] == ["Signed order form"]
    assert [item["label"] for item in handoff_items(p2)] == ["Kickoff notes"]
    assert all(item["state"] == "open" for item in handoff_items(p1))


def test_order_derived_project_instantiates_the_default_checklist_templates() -> None:
    """Spec: 'Order-derived project instantiates the default templates' —
    the shared creation service (order-feed consumer) instantiates one handoff
    and one closure checklist in the creation transaction, copying each default
    template's items as open."""
    from project_management import consumer

    handoff = _create_template(
        "handoff",
        "Order handoff",
        [
            {"label": "Signed order form", "mandatory": True},
            {"label": "Kickoff notes", "mandatory": False},
        ],
        priority=1,
        key="key-order-handoff",
    )
    closure = _create_template(
        "closure",
        "Order closure",
        [
            {
                "label": "Customer acceptance",
                "mandatory": True,
                "itemKey": "customerAcceptance",
            }
        ],
        priority=1,
        key="key-order-closure",
    )
    assert handoff.status == 201 and closure.status == 201

    order_id = "po-order-template"
    order_customer = "c-3"  # a customer with no pre-existing project (D2 creates one)
    order_client().orders[order_id] = {
        "id": order_id,
        "@type": "ProductOrder",
        "state": "acknowledged",
        "relatedParty": [
            {
                "role": "customer",
                "partyOrPartyRole": {"@type": "PartyRef", "id": order_customer},
            }
        ],
        "place": [{"@type": "GeographicSite", "code": "site-a", "name": "Site A"}],
        "productOrderItem": [{"id": "oi-1"}],
        "requestedCompletionDate": "2027-03-31T00:00:00+00:00",
    }
    event_id = "evt-order-template-1"
    envelope = {
        "detail": {
            "specversion": "1.0",
            "id": event_id,
            "source": "urn:galaxy:product-ordering",
            "type": "galaxy.product-ordering.ProductOrderCreateEvent",
            "subject": order_id,
            "datacontenttype": "application/json",
            "correlationid": "corr-order-template",
            "orderid": order_id,
            "data": {
                "eventId": event_id,
                "eventTime": "2026-12-08T00:00:00+00:00",
                "eventType": "ProductOrderCreateEvent",
                "correlationId": "corr-order-template",
                "event": {},
            },
        }
    }
    record = {
        "messageId": "m-order-template",
        "body": json.dumps(envelope),
        "attributes": {"approximateReceiveCount": "1"},
        "eventSourceARN": (
            "arn:aws:sqs:us-east-2:123456789012:galaxy-eventhub-project-management"
        ),
    }
    result = consumer.handler({"Records": [record]}, None)
    assert result == {"batchItemFailures": []}

    projects = [
        row
        for row in dsql().tables["project_customer_project"]
        if str(row.get("customer_external_id")) == order_customer
    ]
    assert len(projects) == 1, "the order-derived project was created"
    project_id = str(projects[0]["id"])

    checklists = call("GET", f"{CHECKLISTS}?customerProjectId={project_id}")
    assert checklists.status == 200
    assert checklists.headers["x-total-count"] == "2"
    by_kind = {row["kind"]: row for row in checklists.body}
    assert by_kind["handoff"]["templateId"] == handoff.body["id"]
    assert by_kind["closure"]["templateId"] == closure.body["id"]

    handoff_items = call(
        "GET", f"{CHECKLIST_ITEMS}?projectChecklistId={by_kind['handoff']['id']}"
    ).body
    assert [
        (item["label"], item["mandatory"], item["state"]) for item in handoff_items
    ] == [
        ("Signed order form", True, "open"),
        ("Kickoff notes", False, "open"),
    ]
    closure_items = call(
        "GET", f"{CHECKLIST_ITEMS}?projectChecklistId={by_kind['closure']['id']}"
    ).body
    assert [
        (item["label"], item["mandatory"], item["state"]) for item in closure_items
    ] == [("Customer acceptance", True, "open")]


# ===========================================================================
# Review fix round 1 (CR-1..CR-4, CR-8, SEC-01..SEC-03) — API-level tests
# (CR-9 / m-4523). The contract WSGI harness drives the real router; the scope
# decisions against the real Cedar policy set are in
# tests/security/test_pm_assignment_policy.py (real-Cedar router tests).
# ===========================================================================

_CHECKLIST_A_ID = "d1000000-0000-4000-8000-000000000001"
_CHECKLIST_B_ID = "d1000000-0000-4000-8000-000000000002"
_CHECKLIST_ITEM_A_ID = "d1000000-0000-4000-8000-000000000011"
_CHECKLIST_ITEM_B_ID = "d1000000-0000-4000-8000-000000000012"
_ACCEPTANCE_A_ID = "d1000000-0000-4000-8000-000000000021"
_ACCEPTANCE_B_ID = "d1000000-0000-4000-8000-000000000022"
_DANGLING_ITEM_ID = "d1000000-0000-4000-8000-000000000031"
_MISSING_CHECKLIST_ID = "d1000000-0000-4000-8000-000000000099"
_OVERDUE_A1_ID = "d1000000-0000-4000-8000-000000000501"
_OVERDUE_A2_ID = "d1000000-0000-4000-8000-000000000502"
_OVERDUE_B1_ID = "d1000000-0000-4000-8000-000000000503"
_PAST_DUE_TASK_ID = "d1000000-0000-4000-8000-000000000511"
_FUTURE_TASK_ID = "d1000000-0000-4000-8000-000000000512"


def _seed_checklists_items_and_acceptances() -> None:
    """Seed one checklist, one checklist item and one acceptance for each
    seeded project (c-1's PROJ_A and c-2's PROJ_B) — the rows the PM / PGM /
    read-only collection-scoping tests read (SEC-01/CR-2, SEC-03/CR-3)."""
    seed_rows(
        "project_checklist",
        [
            {
                "id": _CHECKLIST_A_ID,
                "customer_project_id": PROJ_A_ID,
                "kind": "handoff",
                "template_id": None,
                "created_at": SEED_TS,
            },
            {
                "id": _CHECKLIST_B_ID,
                "customer_project_id": PROJ_B_ID,
                "kind": "handoff",
                "template_id": None,
                "created_at": SEED_TS,
            },
        ],
    )
    seed_rows(
        "project_checklist_item",
        [
            {
                "id": _CHECKLIST_ITEM_A_ID,
                "project_checklist_id": _CHECKLIST_A_ID,
                "template_item_id": None,
                "item_key": None,
                "label": "Acme handoff item",
                "mandatory": True,
                "state": "open",
                "assigned_to_user_id": None,
                "completed_by_user_id": None,
                "completed_at": None,
                "created_at": SEED_TS,
            },
            {
                "id": _CHECKLIST_ITEM_B_ID,
                "project_checklist_id": _CHECKLIST_B_ID,
                "template_item_id": None,
                "item_key": None,
                "label": "Globex secret label",
                "mandatory": True,
                "state": "open",
                "assigned_to_user_id": None,
                "completed_by_user_id": None,
                "completed_at": None,
                "created_at": SEED_TS,
            },
        ],
    )
    seed_rows(
        "project_customer_acceptance",
        [
            {
                "id": _ACCEPTANCE_A_ID,
                "customer_project_id": PROJ_A_ID,
                "accepted_by_user_id": PM_CALLER.subject,
                "accepted_at": SEED_TS,
                "evidence_reference": "ev-a",
            },
            {
                "id": _ACCEPTANCE_B_ID,
                "customer_project_id": PROJ_B_ID,
                "accepted_by_user_id": "pm-2",
                "accepted_at": SEED_TS,
                "evidence_reference": "ev-b",
            },
        ],
    )


def _seed_pgm_supervision(pm_sub: str) -> None:
    """Seed ``pgm-contract-sub`` supervising ``pm_sub`` in the identity
    directory (the decision-time supervision resolution reads it)."""
    dsql().seed(
        "identity_program_assignment",
        [
            {
                "id": "e1000000-0000-4000-8000-000000000001",
                "program_manager_user_id": PGM_SUB,
                "project_manager_user_id": pm_sub,
            }
        ],
    )


def _set_project_owner(project_id: Any, owner: str) -> None:
    for row in dsql().tables["project_customer_project"]:
        if str(row["id"]) == str(project_id):
            row["owner_user_id"] = owner


def _seed_overdue_tasks() -> None:
    """Three overdue open tasks: two on PROJ_A (c-1) and one on PROJ_B (c-2),
    with distinct due dates so ordering and paging are deterministic."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    rows = [
        (_OVERDUE_A1_ID, PROJ_A_ID, PM_CALLER.subject, now - timedelta(days=3)),
        (_OVERDUE_A2_ID, PROJ_A_ID, PM_CALLER.subject, now - timedelta(days=1)),
        (_OVERDUE_B1_ID, PROJ_B_ID, PM_SECOND_SUB, now - timedelta(days=2)),
    ]
    seed_rows(
        "project_task",
        [
            {
                "id": task_id,
                "customer_project_id": project_id,
                "site_id": None,
                "title": f"Overdue {task_id}",
                "description": None,
                "owner": owner,
                "status": "open",
                "due_date": due,
                "transitions": [],
                "created_by": ADMIN_CALLER.subject,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            }
            for task_id, project_id, owner, due in rows
        ],
    )


def test_assignment_rule_patch_rejects_empty_merged_values_400_unchanged() -> None:
    """CR-1 / m-4515 (contract surface): a PATCH leaving either merged
    customerExternalId or targetUserId empty (or whitespace-only) is a TMF
    400 InvalidInput, the rule row is unchanged and no rule.update audit row
    is written; the scope re-authorization of the merged values against the
    real Cedar policy set is proven in the real-Cedar router test."""
    created = call(
        "POST",
        ASSIGNMENT_RULES,
        headers=_idem("key-rule-empty-create"),
        json_body={
            "priority": 11,
            "customerExternalId": "c-1",
            "targetUserId": PM_SECOND_SUB,
        },
    )
    assert created.status == 201, created.body
    rule_id = created.body["id"]
    before = [dict(row) for row in table_rows("project_assignment_rule")]

    for index, body in enumerate(
        (
            {"customerExternalId": ""},
            {"targetUserId": ""},
            {"customerExternalId": "   "},
            {"targetUserId": "   "},
        )
    ):
        result = call(
            "PATCH",
            f"{ASSIGNMENT_RULES}/{rule_id}",
            headers=_idem(f"key-rule-empty-patch-{index}"),
            json_body=body,
            content_type="application/merge-patch+json",
        )
        _assert_tmf_error(result, 400)
        assert result.body["reason"] == "InvalidInput"

    assert [dict(row) for row in table_rows("project_assignment_rule")] == before
    assert [row for row in audit_rows() if row.get("action") == "rule.update"] == []

    # A valid PATCH still updates the row and writes the one audit entry.
    patched = call(
        "PATCH",
        f"{ASSIGNMENT_RULES}/{rule_id}",
        headers=_idem("key-rule-empty-valid-patch"),
        json_body={"priority": 12},
        content_type="application/merge-patch+json",
    )
    assert patched.status == 200, patched.body
    assert patched.body["priority"] == 12
    updates = [row for row in audit_rows() if row.get("action") == "rule.update"]
    assert len(updates) == 1
    assert updates[0]["target"] == rule_id


def test_checklist_collections_are_pm_customer_scoped_filtered_and_unfiltered() -> None:
    """SEC-01 / CR-2 / m-4511 / m-4516: GET /projectChecklist and
    GET /projectChecklistItem are PM customer-scoped through each checklist's
    project — an unfiltered read returns only the caller's assigned customer's
    rows, filtering by an unassigned customer's project / checklist is 403
    with no data, and the admin read stays unfiltered."""
    _seed_checklists_items_and_acceptances()

    set_caller(PM_CALLER)  # assigned to c-1 only
    checklists = call("GET", CHECKLISTS)
    assert checklists.status == 200, checklists.body
    assert checklists.headers["x-total-count"] == "1"
    assert [row["id"] for row in checklists.body] == [_CHECKLIST_A_ID]
    assert [row["customerProjectId"] for row in checklists.body] == [str(PROJ_A_ID)]
    assert "Globex" not in json.dumps(checklists.body)

    filtered = call("GET", f"{CHECKLISTS}?customerProjectId={PROJ_A_ID}")
    assert filtered.status == 200
    assert [row["id"] for row in filtered.body] == [_CHECKLIST_A_ID]

    foreign = call("GET", f"{CHECKLISTS}?customerProjectId={PROJ_B_ID}")
    _assert_tmf_error(foreign, 403)
    assert _CHECKLIST_B_ID not in json.dumps(foreign.body)

    items = call("GET", CHECKLIST_ITEMS)
    assert items.status == 200, items.body
    assert items.headers["x-total-count"] == "1"
    assert [row["id"] for row in items.body] == [_CHECKLIST_ITEM_A_ID]
    assert "Globex secret label" not in json.dumps(items.body)

    filtered_items = call(
        "GET", f"{CHECKLIST_ITEMS}?projectChecklistId={_CHECKLIST_A_ID}"
    )
    assert filtered_items.status == 200
    assert [row["id"] for row in filtered_items.body] == [_CHECKLIST_ITEM_A_ID]

    foreign_items = call(
        "GET", f"{CHECKLIST_ITEMS}?projectChecklistId={_CHECKLIST_B_ID}"
    )
    _assert_tmf_error(foreign_items, 403)
    assert "Globex secret label" not in json.dumps(foreign_items.body)

    # An unknown checklist id is refused the same way (403, no data).
    unknown_items = call("GET", f"{CHECKLIST_ITEMS}?projectChecklistId={MISSING_UUID}")
    _assert_tmf_error(unknown_items, 403)

    # Admin (unfiltered) still sees both customers' rows.
    set_caller(ADMIN_CALLER)
    all_checklists = call("GET", CHECKLISTS)
    assert all_checklists.status == 200
    assert {row["id"] for row in all_checklists.body} == {
        _CHECKLIST_A_ID,
        _CHECKLIST_B_ID,
    }
    assert all_checklists.headers["x-total-count"] == "2"
    all_items = call("GET", CHECKLIST_ITEMS)
    assert all_items.status == 200
    assert {row["id"] for row in all_items.body} == {
        _CHECKLIST_ITEM_A_ID,
        _CHECKLIST_ITEM_B_ID,
    }


def test_pgm_checklist_collections_read_the_supervised_union() -> None:
    """SEC-01/CR-2 PGM case + SEC-03/CR-3: a programManager's checklist
    collections are row-filtered to the union of the supervised PMs'
    customers — a supervised PM covering c-1 only shows c-1 rows and refuses
    the c-2 filters 403; supervising a PM covering both customers widens the
    union; removing supervision revokes on the next request."""
    _seed_checklists_items_and_acceptances()
    _seed_pgm_supervision(PM_CALLER.subject)  # pm-contract-sub covers c-1 only
    set_caller(PGM_CALLER)

    checklists = call("GET", CHECKLISTS)
    assert checklists.status == 200, checklists.body
    assert [row["id"] for row in checklists.body] == [_CHECKLIST_A_ID]
    foreign = call("GET", f"{CHECKLISTS}?customerProjectId={PROJ_B_ID}")
    _assert_tmf_error(foreign, 403)
    items = call("GET", CHECKLIST_ITEMS)
    assert items.status == 200
    assert [row["id"] for row in items.body] == [_CHECKLIST_ITEM_A_ID]
    foreign_items = call(
        "GET", f"{CHECKLIST_ITEMS}?projectChecklistId={_CHECKLIST_B_ID}"
    )
    _assert_tmf_error(foreign_items, 403)

    # Supervising pm-second (covers c-1 and c-2) widens the union to both.
    dsql().tables["identity_program_assignment"] = [
        {
            "id": "e1000000-0000-4000-8000-000000000002",
            "program_manager_user_id": PGM_SUB,
            "project_manager_user_id": PM_SECOND_SUB,
        }
    ]
    both_checklists = call("GET", CHECKLISTS)
    assert both_checklists.status == 200
    assert {row["id"] for row in both_checklists.body} == {
        _CHECKLIST_A_ID,
        _CHECKLIST_B_ID,
    }
    filtered_b = call("GET", f"{CHECKLISTS}?customerProjectId={PROJ_B_ID}")
    assert filtered_b.status == 200
    assert [row["id"] for row in filtered_b.body] == [_CHECKLIST_B_ID]
    both_items = call("GET", CHECKLIST_ITEMS)
    assert {row["id"] for row in both_items.body} == {
        _CHECKLIST_ITEM_A_ID,
        _CHECKLIST_ITEM_B_ID,
    }
    filtered_items_b = call(
        "GET", f"{CHECKLIST_ITEMS}?projectChecklistId={_CHECKLIST_B_ID}"
    )
    assert [row["id"] for row in filtered_items_b.body] == [_CHECKLIST_ITEM_B_ID]

    # Removing supervision revokes oversight on the next request.
    dsql().tables["identity_program_assignment"] = []
    revoked = call("GET", CHECKLISTS)
    assert revoked.status == 200
    assert revoked.body == []
    revoked_filter = call("GET", f"{CHECKLISTS}?customerProjectId={PROJ_A_ID}")
    _assert_tmf_error(revoked_filter, 403)


def test_pgm_collection_reads_use_the_supervised_union() -> None:
    """SEC-03 / CR-3 / m-4512 / m-4517: a programManager's collection reads
    resolve the decision-time supervised union across /customerProject,
    /projectSite, /projectTask, /projectChecklist and /projectAcceptance —
    in-scope rows are visible, an out-of-scope project filter is 403 (no
    data), a wider supervised union shows both customers' rows, and removing
    supervision revokes on the next decision."""
    _seed_checklists_items_and_acceptances()
    _seed_pgm_supervision(PM_CALLER.subject)  # covers c-1 only
    set_caller(PGM_CALLER)

    projects = call("GET", CUSTOMER_PROJECTS)
    assert projects.status == 200, projects.body
    assert [row["id"] for row in projects.body] == [str(PROJ_A_ID)]
    assert "Globex" not in json.dumps(projects.body)
    sites = call("GET", PROJECT_SITES)
    assert sites.status == 200
    assert {row["customerProjectId"] for row in sites.body} == {str(PROJ_A_ID)}
    tasks = call("GET", PROJECT_TASKS)
    assert tasks.status == 200
    assert {row["customerProjectId"] for row in tasks.body} == {str(PROJ_A_ID)}
    checklists = call("GET", CHECKLISTS)
    assert [row["id"] for row in checklists.body] == [_CHECKLIST_A_ID]
    acceptances = call("GET", ACCEPTANCES)
    assert [row["id"] for row in acceptances.body] == [_ACCEPTANCE_A_ID]

    # Out-of-scope filters refused 403 with no data.
    for path in (
        f"{CUSTOMER_PROJECTS}?customerExternalId={CUSTOMER_B}",
        f"{PROJECT_SITES}?customerProjectId={PROJ_B_ID}",
        f"{PROJECT_TASKS}?customerProjectId={PROJ_B_ID}",
        f"{CHECKLISTS}?customerProjectId={PROJ_B_ID}",
        f"{ACCEPTANCES}?customerProjectId={PROJ_B_ID}",
    ):
        refused = call("GET", path)
        _assert_tmf_error(refused, 403)
        assert "Globex" not in json.dumps(refused.body), path

    # Supervising pm-second (covers c-1 and c-2) widens the union to both.
    dsql().tables["identity_program_assignment"] = [
        {
            "id": "e1000000-0000-4000-8000-000000000002",
            "program_manager_user_id": PGM_SUB,
            "project_manager_user_id": PM_SECOND_SUB,
        }
    ]
    both_projects = call("GET", CUSTOMER_PROJECTS)
    assert {row["id"] for row in both_projects.body} == {
        str(PROJ_A_ID),
        str(PROJ_B_ID),
    }
    both_sites = call("GET", f"{PROJECT_SITES}?customerProjectId={PROJ_B_ID}")
    assert both_sites.status == 200
    assert {row["customerProjectId"] for row in both_sites.body} == {str(PROJ_B_ID)}
    both_tasks = call("GET", f"{PROJECT_TASKS}?customerProjectId={PROJ_B_ID}")
    assert both_tasks.status == 200
    assert {row["customerProjectId"] for row in both_tasks.body} == {str(PROJ_B_ID)}
    both_checklists = call("GET", f"{CHECKLISTS}?customerProjectId={PROJ_B_ID}")
    assert both_checklists.status == 200
    assert [row["id"] for row in both_checklists.body] == [_CHECKLIST_B_ID]
    both_acceptances = call("GET", f"{ACCEPTANCES}?customerProjectId={PROJ_B_ID}")
    assert both_acceptances.status == 200
    assert [row["id"] for row in both_acceptances.body] == [_ACCEPTANCE_B_ID]
    filtered_customer = call(
        "GET", f"{CUSTOMER_PROJECTS}?customerExternalId={CUSTOMER_B}"
    )
    assert filtered_customer.status == 200
    assert [row["id"] for row in filtered_customer.body] == [str(PROJ_B_ID)]

    # Removing supervision revokes oversight on the next request: the PGM has
    # no own assignments, so the collections are empty and filters are 403.
    dsql().tables["identity_program_assignment"] = []
    revoked_projects = call("GET", CUSTOMER_PROJECTS)
    assert revoked_projects.status == 200
    assert revoked_projects.body == []
    revoked_sites = call("GET", PROJECT_SITES)
    assert revoked_sites.status == 200
    assert revoked_sites.body == []
    revoked_filter = call("GET", f"{ACCEPTANCES}?customerProjectId={PROJ_A_ID}")
    _assert_tmf_error(revoked_filter, 403)


def test_internal_read_only_collection_reads_return_all_customers() -> None:
    """SEC-03 / CR-3 / m-4512 / m-4517: the internalReadOnly role holds the
    read-any permit — its collections (/customerProject, /projectSite,
    /projectTask, /projectChecklist, /projectAcceptance) return every
    customer's rows despite the caller holding no identity_customer_assignment
    rows."""
    _seed_checklists_items_and_acceptances()
    set_caller(INTERNAL_READ_ONLY_CALLER)

    projects = call("GET", CUSTOMER_PROJECTS)
    assert projects.status == 200, projects.body
    assert {row["id"] for row in projects.body} == {
        str(PROJ_A_ID),
        str(PROJ_B_ID),
    }
    sites = call("GET", PROJECT_SITES)
    assert sites.status == 200
    assert {row["customerProjectId"] for row in sites.body} == {
        str(PROJ_A_ID),
        str(PROJ_B_ID),
    }
    tasks = call("GET", PROJECT_TASKS)
    assert tasks.status == 200
    assert {row["customerProjectId"] for row in tasks.body} == {
        str(PROJ_A_ID),
        str(PROJ_B_ID),
    }
    checklists = call("GET", CHECKLISTS)
    assert checklists.status == 200
    assert {row["id"] for row in checklists.body} == {
        _CHECKLIST_A_ID,
        _CHECKLIST_B_ID,
    }
    acceptances = call("GET", ACCEPTANCES)
    assert acceptances.status == 200
    assert {row["id"] for row in acceptances.body} == {
        _ACCEPTANCE_A_ID,
        _ACCEPTANCE_B_ID,
    }
    filtered_b = call("GET", f"{PROJECT_SITES}?customerProjectId={PROJ_B_ID}")
    assert filtered_b.status == 200
    assert {row["customerProjectId"] for row in filtered_b.body} == {str(PROJ_B_ID)}


def test_overdue_task_customer_project_filter_and_sql_paging_headers() -> None:
    """CR-4 / m-4518: GET /overdueTask applies its contract customerProjectId
    filter composed with the role scope and paginates in SQL with honest
    headers — only the requested project's rows, X-Total-Count is the total
    count (not the page length), X-Result-Count is the page length, ordered by
    due date; a PM filtering an out-of-scope project is 403 with no data."""
    _seed_overdue_tasks()
    _set_project_owner(PROJ_A_ID, PM_CALLER.subject)
    _set_project_owner(PROJ_B_ID, PM_SECOND_SUB)

    # Admin: unfiltered pages over the SQL total (3 tasks, dates -3d, -2d, -1d).
    page = call("GET", f"{OVERDUE}?limit=2")
    assert page.status == 200, page.body
    assert page.headers["x-total-count"] == "3"
    assert page.headers["x-result-count"] == "2"
    assert [entry["id"] for entry in page.body] == [_OVERDUE_A1_ID, _OVERDUE_B1_ID]

    page_two = call("GET", f"{OVERDUE}?limit=2&offset=2")
    assert page_two.status == 200
    assert page_two.headers["x-total-count"] == "3"
    assert page_two.headers["x-result-count"] == "1"
    assert [entry["id"] for entry in page_two.body] == [_OVERDUE_A2_ID]

    filtered = call("GET", f"{OVERDUE}?customerProjectId={PROJ_B_ID}")
    assert filtered.status == 200, filtered.body
    assert [entry["id"] for entry in filtered.body] == [_OVERDUE_B1_ID]
    assert filtered.headers["x-total-count"] == "1"
    assert filtered.headers["x-result-count"] == "1"

    filtered_a = call("GET", f"{OVERDUE}?customerProjectId={PROJ_A_ID}&limit=1")
    assert filtered_a.status == 200
    assert [entry["id"] for entry in filtered_a.body] == [_OVERDUE_A1_ID]
    assert filtered_a.headers["x-total-count"] == "2"
    assert filtered_a.headers["x-result-count"] == "1"

    # PM owning PROJ_A only: scoped to owned projects, out-of-scope filter 403.
    set_caller(PM_CALLER)
    scoped = call("GET", OVERDUE)
    assert scoped.status == 200
    assert {entry["id"] for entry in scoped.body} == {
        _OVERDUE_A1_ID,
        _OVERDUE_A2_ID,
    }
    assert scoped.headers["x-total-count"] == "2"
    refused = call("GET", f"{OVERDUE}?customerProjectId={PROJ_B_ID}")
    _assert_tmf_error(refused, 403)
    assert _OVERDUE_B1_ID not in json.dumps(refused.body)
    in_scope = call("GET", f"{OVERDUE}?customerProjectId={PROJ_A_ID}")
    assert in_scope.status == 200
    assert {entry["id"] for entry in in_scope.body} == {
        _OVERDUE_A1_ID,
        _OVERDUE_A2_ID,
    }


def test_dangling_checklist_item_without_parent_checklist_returns_404() -> None:
    """SEC-02 / CR-7 / m-4513 / m-4521: an item row whose parent checklist row
    is missing fails closed with 404 (it is never returned 200 without
    resolving and authorizing its project)."""
    seed_rows(
        "project_checklist_item",
        [
            {
                "id": _DANGLING_ITEM_ID,
                "project_checklist_id": _MISSING_CHECKLIST_ID,
                "template_item_id": None,
                "item_key": None,
                "label": "Dangling item",
                "mandatory": True,
                "state": "open",
                "assigned_to_user_id": None,
                "completed_by_user_id": None,
                "completed_at": None,
                "created_at": SEED_TS,
            }
        ],
    )
    # The read-any role would have been served 200 by the old fail-open path.
    set_caller(INTERNAL_READ_ONLY_CALLER)
    dangling = call("GET", f"{CHECKLIST_ITEMS}/{_DANGLING_ITEM_ID}")
    _assert_tmf_error(dangling, 404)
    assert dangling.body["reason"] == "NotFound"
    assert _MISSING_CHECKLIST_ID in dangling.body["message"]

    set_caller(PM_CALLER)
    pm_dangling = call("GET", f"{CHECKLIST_ITEMS}/{_DANGLING_ITEM_ID}")
    _assert_tmf_error(pm_dangling, 404)


def test_my_follow_ups_overdue_flag_is_true_within_the_first_day_past_due() -> None:
    """CR-8 / m-4522: the follow-up overdue flag uses the same ``due_date <
    now`` predicate as /overdueTask — a task 1-23h past due is overdue true
    (daysPastDue 0 on /overdueTask, so the old whole-days check hid it) and a
    not-yet-due task is overdue false."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    seed_rows(
        "project_task",
        [
            {
                "id": _PAST_DUE_TASK_ID,
                "customer_project_id": PROJ_A_ID,
                "site_id": None,
                "title": "Due two hours ago",
                "description": None,
                "owner": PM_CALLER.subject,
                "status": "open",
                "due_date": now - timedelta(hours=2),
                "transitions": [],
                "created_by": ADMIN_CALLER.subject,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
            {
                "id": _FUTURE_TASK_ID,
                "customer_project_id": PROJ_A_ID,
                "site_id": None,
                "title": "Due in two hours",
                "description": None,
                "owner": PM_CALLER.subject,
                "status": "open",
                "due_date": now + timedelta(hours=2),
                "transitions": [],
                "created_by": ADMIN_CALLER.subject,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            },
        ],
    )
    set_caller(PM_CALLER)
    follow = call("GET", FOLLOW_UPS)
    assert follow.status == 200, follow.body
    by_id = {task["id"]: task for task in follow.body["tasks"]}
    assert by_id[_PAST_DUE_TASK_ID]["overdue"] is True
    assert by_id[_FUTURE_TASK_ID]["overdue"] is False

    # The same task is listed by /overdueTask with daysPastDue 0 — the two
    # reads agree on the predicate.
    set_caller(ADMIN_CALLER)
    overdue = call("GET", OVERDUE)
    assert overdue.status == 200, overdue.body
    entries = {entry["id"]: entry for entry in overdue.body}
    assert _PAST_DUE_TASK_ID in entries
    assert entries[_PAST_DUE_TASK_ID]["daysPastDue"] == 0
    assert _FUTURE_TASK_ID not in entries


# ===========================================================================
# DEPLOY-09 (m-4662 / m-4680 LLD option A) — claim on an owned row: every
# claim authorizes on the role-only UnassignedQueue permit, then the closed
# guard, the caller-coverage guard (400 InvalidTarget) and the conditional
# claim UPDATE (0 rows -> 409 AlreadyClaimed). Assign/transfer keep the
# owner-based ProjectRecord pick. The real-Cedar side is in
# tests/security/test_pm_assignment_policy.py.
# ===========================================================================

_PM2_CALLER = PM_CALLER.__class__(
    kind="user", subject=PM_SECOND_SUB, roles=("customerProjectManager",)
)


def test_second_covering_pm_claim_on_owned_project_is_409_already_claimed() -> None:
    """DEPLOY-09 / m-4662 (spec 'Concurrent claims resolve to one winner',
    staggered loser): a covering PM who loads a project another PM already
    owns and claims it is refused 409 AlreadyClaimed (never 403), the owner
    stays the first claimant, no second history row or event is written."""
    set_caller(_PM2_CALLER)  # pm-second, active PM covering c-1 and c-2
    first = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/claim",
        headers=_idem("key-owned-claim-1"),
    )
    assert first.status == 200, first.body
    assert first.body["ownerUserId"] == PM_SECOND_SUB
    assert len(table_rows("project_assignment_history")) == 1
    assert len(_events_named("CustomerProjectAssignmentChangeEvent")) == 1

    # A different covering PM (staggered loser: loads the row after the winner
    # committed) claims the owned project -> 409 AlreadyClaimed, never 403.
    set_caller(PM_CALLER)  # pm-contract-sub covers c-1; not the owner
    second = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}/claim",
        headers=_idem("key-owned-claim-2"),
    )
    _assert_tmf_error(second, 409)
    assert second.body["reason"] == "AlreadyClaimed"
    assert (
        call("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}").body["ownerUserId"]
        == PM_SECOND_SUB
    )
    assert len(table_rows("project_assignment_history")) == 1
    assert len(_events_named("CustomerProjectAssignmentChangeEvent")) == 1


def test_non_covering_pm_claim_on_owned_project_is_400_invalid_target() -> None:
    """DEPLOY-09 / m-4680 (guard order): the caller-coverage guard precedes
    the claim transaction, so a non-covering active PM claiming an owned
    project is 400 InvalidTarget (never 403, never 409), the owner is
    unchanged and nothing is written or published."""
    set_caller(_PM2_CALLER)
    first = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_B_ID}/claim",
        headers=_idem("key-owned-nc-1"),
    )
    assert first.status == 200, first.body  # pm-second covers c-2; PROJ_B is c-2
    assert first.body["ownerUserId"] == PM_SECOND_SUB
    before_history = len(table_rows("project_assignment_history"))
    before_events = len(_events_named("CustomerProjectAssignmentChangeEvent"))

    # pm-contract-sub covers c-1 only; PROJ_B (c-2) is owned by pm-second.
    set_caller(PM_CALLER)
    refused = call(
        "POST",
        f"{CUSTOMER_PROJECTS}/{PROJ_B_ID}/claim",
        headers=_idem("key-owned-nc-2"),
    )
    _assert_tmf_error(refused, 400)
    assert refused.body["reason"] == "InvalidTarget"
    assert (
        call("GET", f"{CUSTOMER_PROJECTS}/{PROJ_B_ID}").body["ownerUserId"]
        == PM_SECOND_SUB
    )
    assert len(table_rows("project_assignment_history")) == before_history
    assert len(_events_named("CustomerProjectAssignmentChangeEvent")) == before_events


# ===========================================================================
# assign-projects-through-user-groups (task 9.1): explicit contract shapes of
# project-management 1.6.0 — the additive owner fields, the `ownerGroupId`
# filter, the group-target assignment rule, the two new reads
# (`GET /groupQueue`, `GET /assignmentTarget`) with paging/fields/validation,
# and the closed `CustomerProjectPatch` refusing ownership fields.
# ===========================================================================


def _tmf_error_keys() -> set[str]:
    return {"code", "reason", "message", "status", "@baseType", "@schemaLocation"}


def _custom_uuid(prefix: str, index: int) -> str:
    return f"{prefix}-0000-4000-8000-0000000000{index:02d}"


def _assert_error_reason(result: Any, status: int, reason: str) -> None:
    _assert_tmf_error(result, status)
    assert result.body["reason"] == reason
    assert set(result.body) <= _tmf_error_keys()


def _seeded_uuid(prefix: str, index: int) -> Any:
    """A deterministic UUID under the test's prefix (helper for seeded ids)."""
    import uuid

    digits = f"{index:012d}"
    return uuid.UUID(f"{prefix}-0000-4000-8000-{digits}")


def test_owner_group_fields_on_project_read_and_owner_group_filter() -> None:
    """Contract 1.6.0: a group-owned project carries additive `ownerGroupId`,
    `ownerGroupName` and `ownerDisplayName` (the group's name) with no person
    owner; the collection supports the additive `ownerGroupId` filter with
    the TMF630 paging headers; an invalid UUID is a 400 naming the field."""
    group_id = seed_group(
        GROUP_G1_NAME, group_id=GROUP_G1_ID, admins=[GROUP_ADMIN_SUB]
    )
    owned_id = seed_group_project(
        group_id,
        project_id=_seeded_uuid("b1c2d3e4", 31),
        customer=CUSTOMER_A,
        name="Acme Phase 4 — SD-WAN",
    )
    # Another project of the same customer, not owned by the group.
    seed_group_project(
        GROUP_G2_ID,
        project_id=_seeded_uuid("b1c2d3e4", 32),
        customer=CUSTOMER_A,
        name="Field Services rollout",
    )

    filtered = call("GET", f"{CUSTOMER_PROJECTS}?ownerGroupId={group_id}")
    assert filtered.status == 200, filtered.body
    assert filtered.headers["x-total-count"] == "1"
    assert filtered.headers["x-result-count"] == "1"
    [entry] = filtered.body
    assert entry["id"] == str(owned_id)
    assert entry["ownerGroupId"] == str(group_id)
    assert entry["ownerGroupName"] == GROUP_G1_NAME
    assert entry["ownerDisplayName"] == GROUP_G1_NAME
    assert entry.get("ownerUserId") is None

    # Self-read carries the same additive fields.
    single = call("GET", f"{CUSTOMER_PROJECTS}/{owned_id}")
    assert single.status == 200, single.body
    assert single.body["ownerGroupId"] == str(group_id)
    assert single.body["ownerGroupName"] == GROUP_G1_NAME
    assert single.body["ownerDisplayName"] == GROUP_G1_NAME

    # Invalid UUID filter → 400 naming the field.
    invalid = call("GET", f"{CUSTOMER_PROJECTS}?ownerGroupId=not-a-uuid")
    _assert_error_reason(invalid, 400, "InvalidInput")
    assert "ownerGroupId" in invalid.body["message"]

    # The filter combines with the customer filter and paging.
    combined = call(
        "GET",
        f"{CUSTOMER_PROJECTS}?ownerGroupId={group_id}&customerExternalId={CUSTOMER_A}",
    )
    assert combined.status == 200
    assert [entry["id"] for entry in combined.body] == [str(owned_id)]


def test_owner_display_name_precedence_on_project_reads() -> None:
    """Spec 'Owners are reported by display name': the recorded name wins over
    the email, the email over the identifier, and a user with neither a name
    nor an email shows the identifier with no email fabricated; the identifier
    stays beside the label."""
    recorded = seed_project(
        _seeded_uuid("b1c2d3e4", 41),
        customer=CUSTOMER_A,
        name="Recorded owner project",
        owner_user_id=PM_RECORDED_SUB,
    )
    emailed = seed_project(
        _seeded_uuid("b1c2d3e4", 42),
        customer=CUSTOMER_A,
        name="Emailed owner project",
        owner_user_id=PM_CALLER.subject,
    )
    noemail = seed_project(
        _seeded_uuid("b1c2d3e4", 43),
        customer=CUSTOMER_A,
        name="No-email owner project",
        owner_user_id=PM_NOEMAIL_SUB,
    )
    for project_id, expected_label, owner_id in (
        (recorded, "Recorded Name", PM_RECORDED_SUB),
        (emailed, "pm@example.com", PM_CALLER.subject),
        (noemail, "pm-noemail", PM_NOEMAIL_SUB),
    ):
        result = call("GET", f"{CUSTOMER_PROJECTS}/{project_id}")
        assert result.status == 200, result.body
        assert result.body["ownerUserId"] == owner_id
        assert result.body["ownerDisplayName"] == expected_label
        assert result.body.get("ownerGroupId") is None

    # The group-owned label is the group's name (not an identifier).
    group_id = seed_group(GROUP_G1_NAME, group_id=GROUP_G1_ID)
    group_project = seed_group_project(
        group_id, project_id=_seeded_uuid("b1c2d3e4", 44), customer=CUSTOMER_A
    )
    group_read = call("GET", f"{CUSTOMER_PROJECTS}/{group_project}")
    assert group_read.status == 200, group_read.body
    assert group_read.body["ownerDisplayName"] == GROUP_G1_NAME
    assert group_read.body["ownerGroupName"] == GROUP_G1_NAME
    assert group_read.body.get("ownerUserId") is None


def test_assignment_rule_target_group_id_with_nullable_target_user_id() -> None:
    """Contract 1.6.0: a `projectAssignmentRule` may target a user group —
    `targetGroupId` set with `targetUserId` null, the exactly-one target
    validated on create and on the merged patch, and never both or neither."""
    created = call(
        "POST",
        ASSIGNMENT_RULES,
        headers=_idem("key-rule-group-1"),
        json_body={
            "priority": 1,
            "customerExternalId": CUSTOMER_A,
            "targetGroupId": str(GROUP_G1_ID),
        },
    )
    assert created.status == 201, created.body
    rule = created.body
    assert rule["targetGroupId"] == str(GROUP_G1_ID)
    assert rule.get("targetUserId") is None
    assert rule["active"] is True

    read = call("GET", f"{ASSIGNMENT_RULES}/{rule['id']}")
    assert read.status == 200, read.body
    assert read.body["targetGroupId"] == str(GROUP_G1_ID)
    assert read.body.get("targetUserId") is None

    # Retarget to a person: the merged pair has exactly one target.
    retargeted = call(
        "PATCH",
        f"{ASSIGNMENT_RULES}/{rule['id']}",
        headers=_idem("key-rule-group-2"),
        json_body={"targetGroupId": None, "targetUserId": PM_SECOND_SUB},
        content_type="application/merge-patch+json",
    )
    assert retargeted.status == 200, retargeted.body
    assert retargeted.body["targetUserId"] == PM_SECOND_SUB
    assert retargeted.body.get("targetGroupId") is None

    # Both targets → 400 InvalidInput.
    both = call(
        "POST",
        ASSIGNMENT_RULES,
        headers=_idem("key-rule-group-both"),
        json_body={
            "priority": 2,
            "customerExternalId": CUSTOMER_A,
            "targetUserId": PM_SECOND_SUB,
            "targetGroupId": str(GROUP_G1_ID),
        },
    )
    _assert_error_reason(both, 400, "InvalidInput")
    assert "target" in both.body["message"].lower()

    neither = call(
        "POST",
        ASSIGNMENT_RULES,
        headers=_idem("key-rule-group-neither"),
        json_body={"priority": 3, "customerExternalId": CUSTOMER_A},
    )
    _assert_error_reason(neither, 400, "InvalidInput")

    # A non-UUID targetGroupId → 400 naming the field.
    bad = call(
        "POST",
        ASSIGNMENT_RULES,
        headers=_idem("key-rule-group-bad"),
        json_body={
            "priority": 4,
            "customerExternalId": CUSTOMER_A,
            "targetGroupId": "not-a-uuid",
        },
    )
    _assert_error_reason(bad, 400, "InvalidInput")
    assert "targetGroupId" in bad.body["message"]


def test_group_queue_read_paging_fields_entries_and_validation() -> None:
    """Spec 'Projects assigned to a user group wait in that group's queue':
    `GET /groupQueue` returns summary-only `GroupQueueEntry` pages with the
    TMF630 headers, `fields=` selection and the `groupId` filter; a member of
    the group and a group admin read it, a caller outside every group is 403,
    and a non-UUID `groupId` is a 400 naming the field."""
    group_id = seed_group(
        GROUP_G1_NAME,
        group_id=GROUP_G1_ID,
        admins=[GROUP_ADMIN_SUB],
        members=[GROUP_MEMBER_SUB],
    )
    first = seed_group_project(
        group_id, project_id=_seeded_uuid("b1c2d3e4", 51), customer=CUSTOMER_A, name="Group A"
    )
    second = seed_group_project(
        group_id, project_id=_seeded_uuid("b1c2d3e4", 52), customer=CUSTOMER_A, name="Group B"
    )
    other = seed_group_project(
        GROUP_G2_ID, project_id=_seeded_uuid("b1c2d3e4", 53), customer=CUSTOMER_B, name="Other"
    )

    # Platform admin reads every group's queue: 3 entries, headers set.
    all_queues = call("GET", GROUP_QUEUE)
    assert all_queues.status == 200, all_queues.body
    assert all_queues.headers["x-total-count"] == "3"
    assert all_queues.headers["x-result-count"] == "3"
    assert {entry["id"] for entry in all_queues.body} == {
        str(first),
        str(second),
        str(other),
    }
    for entry in all_queues.body:
        assert entry["@type"] == "GroupQueueEntry"
        assert entry["href"].endswith(f"/customerProject/{entry['id']}")
        assert entry["ownerDisplayName"] == entry["ownerGroupName"]
        assert "sites" not in entry and "tasks" not in entry
        assert entry["ownerGroupName"] in (GROUP_G1_NAME, GROUP_G2_NAME)
    by_id = {entry["id"]: entry for entry in all_queues.body}
    assert by_id[str(first)]["customerExternalId"] == CUSTOMER_A
    assert by_id[str(first)]["name"] == "Group A"
    assert by_id[str(first)]["ownerGroupId"] == str(group_id)
    assert by_id[str(first)]["ownerGroupName"] == GROUP_G1_NAME
    assert by_id[str(first)]["createdDate"]
    assert by_id[str(first)]["state"] == "active"

    # Paging: limit=1 keeps X-Total-Count 3 and X-Result-Count 1.
    page = call("GET", f"{GROUP_QUEUE}?limit=1")
    assert page.status == 200
    assert page.headers["x-total-count"] == "3"
    assert page.headers["x-result-count"] == "1"
    assert len(page.body) == 1

    # fields= selection drops unselected optional fields, keeps the required
    # ones (the contract's required list survives).
    selected = call("GET", f"{GROUP_QUEUE}?fields=name")
    assert selected.status == 200, selected.body
    for entry in selected.body:
        assert "description" not in entry
        assert "ownerDisplayName" not in entry
        assert entry["name"]
        assert entry["ownerGroupId"] and entry["ownerGroupName"]
    bad_fields = call("GET", f"{GROUP_QUEUE}?fields=totallyUnknown")
    _assert_error_reason(bad_fields, 400, "InvalidInput")

    # groupId filter: the admin narrows to G1.
    filtered = call("GET", f"{GROUP_QUEUE}?groupId={group_id}")
    assert filtered.status == 200, filtered.body
    assert filtered.headers["x-total-count"] == "2"
    assert {entry["id"] for entry in filtered.body} == {str(first), str(second)}

    # Invalid groupId → 400 naming the field.
    invalid = call("GET", f"{GROUP_QUEUE}?groupId=not-a-uuid")
    _assert_error_reason(invalid, 400, "InvalidInput")
    assert "groupId" in invalid.body["message"]

    # A member of G1 reads G1's queue (and the collection) but is refused
    # G2's queue with a TMF 403 (no entries disclosed).
    set_caller(GROUP_MEMBER_CALLER)
    member_named = call("GET", f"{GROUP_QUEUE}?groupId={group_id}")
    assert member_named.status == 200, member_named.body
    assert member_named.headers["x-total-count"] == "2"
    assert {entry["id"] for entry in member_named.body} == {str(first), str(second)}
    member_collection = call("GET", GROUP_QUEUE)
    assert member_collection.status == 200, member_collection.body
    assert {entry["id"] for entry in member_collection.body} == {str(first), str(second)}
    member_other = call("GET", f"{GROUP_QUEUE}?groupId={GROUP_G2_ID}")
    _assert_error_reason(member_other, 403, "Forbidden")
    assert str(other) not in json.dumps(member_other.body)

    # The group admin of G1 reads G1's queue (and the collection).
    set_caller(GROUP_ADMIN_CALLER)
    admin_named = call("GET", f"{GROUP_QUEUE}?groupId={group_id}")
    assert admin_named.status == 200, admin_named.body
    assert {entry["id"] for entry in admin_named.body} == {str(first), str(second)}

    # A caller outside every group (a PM with no membership) is refused 403
    # with no queue entries.
    set_caller(PM_CALLER)
    outsider = call("GET", GROUP_QUEUE)
    _assert_error_reason(outsider, 403, "Forbidden")
    assert str(first) not in json.dumps(outsider.body)


def test_assignment_target_scope_kind_search_and_validation() -> None:
    """Spec 'Assignment targets are offered as searchable eligible lists':
    `GET /assignmentTarget` requires exactly one of `customerProjectId` /
    `projectTaskId`, offers `kind=group` only for a project (admin-only),
    escapes `search` metacharacters, bounds `search` to 1–100 characters,
    pages with `X-Total-Count`/`X-Result-Count`, supports `fields=`, answers
    404 for an unknown scope and 403 for a caller who may not assign."""
    group_id = seed_group(
        GROUP_G1_NAME,
        group_id=GROUP_G1_ID,
        admins=[GROUP_ADMIN_SUB],
        members=[GROUP_MEMBER_SUB],
        covered_customers=[CUSTOMER_A],
    )
    group_project = seed_group_project(
        group_id, project_id=_seeded_uuid("b1c2d3e4", 61), customer=CUSTOMER_A
    )

    # Eligible people for PROJ_A (customer c-1): pm-contract-sub (direct) and
    # pm-second (direct) — never the deactivated user or the order-operations
    # user; each carries a display name.
    people = call("GET", f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}")
    assert people.status == 200, people.body
    assert people.headers["x-total-count"] == people.headers["x-result-count"]
    ids = {entry["id"] for entry in people.body}
    assert PM_CALLER.subject in ids and PM_SECOND_SUB in ids
    assert DISABLED_SUB not in ids
    assert ORDER_OPERATIONS_CALLER.subject not in ids
    for entry in people.body:
        assert entry["kind"] == "person"
        assert entry["displayName"]
        assert "roles" not in entry and "customers" not in entry

    # Search matches the display label/email and group names, escapes LIKE
    # metacharacters literally, and bounds 1–100 characters.
    searched = call("GET", f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}&search=pm-second@")
    assert searched.status == 200, searched.body
    assert [entry["id"] for entry in searched.body] == [PM_SECOND_SUB]

    literal = call(
        "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}&search=%25"
    )
    assert literal.status == 200, literal.body
    assert literal.body == []

    for term in ("", "%20%20", "x" * 101):
        bad = call(
            "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}&search={term}"
        )
        _assert_error_reason(bad, 400, "InvalidInput")
        assert "search" in bad.body["message"]

    # Paging and fields=.
    paged = call("GET", f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}&limit=1")
    assert paged.status == 200
    assert paged.headers["x-result-count"] == "1"
    assert int(paged.headers["x-total-count"]) >= 2
    selected = call(
        "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}&fields=displayName"
    )
    assert selected.status == 200, selected.body
    assert all("userGroups" not in entry for entry in selected.body)
    bad_fields = call(
        "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}&fields=totallyUnknown"
    )
    _assert_error_reason(bad_fields, 400, "InvalidInput")

    # Platform-admin group list: every user group by name.
    groups = call(f"GET", f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}&kind=group")
    assert groups.status == 200, groups.body
    group_entries = {entry["id"]: entry for entry in groups.body}
    assert group_entries[str(group_id)]["kind"] == "group"
    assert group_entries[str(group_id)]["displayName"] == GROUP_G1_NAME
    assert group_entries[str(GROUP_G2_ID)]["displayName"] == GROUP_G2_NAME

    # kind=group is project-only; both/neither scope ids are 400.
    kind_task = call(
        "GET", f"{ASSIGNMENT_TARGET}?projectTaskId={TASK_1_ID}&kind=group"
    )
    _assert_error_reason(kind_task, 400, "InvalidInput")
    assert "customer project" in kind_task.body["message"]

    both = call(
        "GET",
        f"{ASSIGNMENT_TARGET}?customerProjectId={PROJ_A_ID}&projectTaskId={TASK_1_ID}",
    )
    _assert_error_reason(both, 400, "InvalidInput")
    assert both.body["message"] == (
        "Exactly one of customerProjectId or projectTaskId is required"
    )
    neither = call("GET", ASSIGNMENT_TARGET)
    _assert_error_reason(neither, 400, "InvalidInput")
    assert neither.body["message"] == (
        "Exactly one of customerProjectId or projectTaskId is required"
    )

    # Unknown scope → 404.
    unknown = call(
        "GET",
        f"{ASSIGNMENT_TARGET}?customerProjectId={MISSING_UUID}",
    )
    _assert_error_reason(unknown, 404, "NotFound")
    unknown_task = call(
        "GET", f"{ASSIGNMENT_TARGET}?projectTaskId={MISSING_UUID}"
    )
    _assert_error_reason(unknown_task, 404, "NotFound")

    # Task transfer list offers active users other than the current owner.
    task_id = _seeded_uuid("b1c2d3e4", 62)
    seed_rows(
        "project_task",
        [
            {
                "id": task_id,
                "customer_project_id": PROJ_A_ID,
                "site_id": SITE_A1_ID,
                "title": "Transferable task",
                "description": None,
                "owner": PM_CALLER.subject,
                "status": "open",
                "due_date": DUE_TS,
                "transitions": [],
                "created_by": ADMIN_CALLER.subject,
                "created_at": SEED_TS,
                "updated_at": SEED_TS,
            }
        ],
    )
    task_targets = call("GET", f"{ASSIGNMENT_TARGET}?projectTaskId={task_id}")
    assert task_targets.status == 200, task_targets.body
    task_ids = {entry["id"] for entry in task_targets.body}
    assert PM_SECOND_SUB in task_ids
    assert PM_CALLER.subject not in task_ids
    assert DISABLED_SUB not in task_ids

    # The owning group's admin reads the eligible members of that group only:
    # group-member-contract-sub (member, covers c-1 via the group) is listed,
    # pm-contract-sub (eligible PM who is not a member) is not.
    set_caller(GROUP_ADMIN_CALLER)
    admin_targets = call(
        "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={group_project}"
    )
    assert admin_targets.status == 200, admin_targets.body
    admin_ids = {entry["id"] for entry in admin_targets.body}
    assert GROUP_MEMBER_SUB in admin_ids
    assert PM_CALLER.subject not in admin_ids
    first_entry = next(
        entry for entry in admin_targets.body if entry["id"] == GROUP_MEMBER_SUB
    )
    assert first_entry["displayName"] == "group-member@example.com"
    assert [g["name"] for g in first_entry.get("userGroups", [])] == [GROUP_G1_NAME]

    # A group admin naming kind=group is admin-only → 403 (GroupTarget has no
    # permit beyond adminFullAccess).
    admin_group_list = call(
        "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={group_project}&kind=group"
    )
    _assert_error_reason(admin_group_list, 403, "Forbidden")

    # A caller who may not assign or transfer (PM not owning/overseeing/
    # administering) is refused 403 with no target data.
    set_caller(PM_CALLER)
    refused = call(
        "GET", f"{ASSIGNMENT_TARGET}?customerProjectId={group_project}"
    )
    _assert_error_reason(refused, 403, "Forbidden")
    assert GROUP_MEMBER_SUB not in json.dumps(refused.body)


def test_customer_project_patch_refuses_ownership_fields() -> None:
    """Contract 1.6.0: `CustomerProjectPatch` stays closed to
    `{name, description, state}` — ownership cannot be set through PATCH; each
    ownership field is a 400 naming the field and the owner stays unchanged."""
    group_id = seed_group(GROUP_G1_NAME, group_id=GROUP_G1_ID)
    before = call("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}").body
    assert before.get("ownerUserId") is None
    assert before.get("ownerGroupId") is None
    for index, body in enumerate(
        (
            {"ownerGroupId": str(group_id)},
            {"ownerUserId": PM_CALLER.subject},
            {"ownerDisplayName": "Connectivity PMs"},
            {"ownerGroupName": GROUP_G1_NAME},
        )
    ):
        result = call(
            "PATCH",
            f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}",
            headers=_idem(f"key-patch-owner-{index}"),
            json_body=body,
            content_type="application/merge-patch+json",
        )
        _assert_error_reason(result, 400, "InvalidInput")
        assert "is not patchable" in result.body["message"]
    after = call("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}").body
    assert after.get("ownerUserId") is None
    assert after.get("ownerGroupId") is None

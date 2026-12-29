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
    IDEMPOTENCY_TABLE,
    MS_A_ID,
    PROJ_A_ID,
    PROJ_B_ID,
    RA_1_ID,
    SITE_A1_ID,
    SITE_A2_ID,
    SITE_B1_ID,
    TASK_1_ID,
    app,
    call,
    caller_injection,
    dsql,
    idempotency_table_env,
    order_client,
    published_envelopes,
    reset_harness,
    reset_upload_policy_reader,
    s3,
    set_caller,
    set_policy,
    set_upload_policy,
    ssm,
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


def test_exactly_ninety_one_operations_including_the_new_ones() -> None:
    """T12 (#7 boundary, extended): the contract exposes exactly the 91
    operations — the #6 sixteen, the nine appointment/jeopardy/report
    operations of add-project-reporting-and-appointments, the seventeen
    document/note operations of add-project-documents-and-notes, the four
    forecast-override operations of add-four-date-model and the
    fifteen rollout-group/release/release-view operations of
    add-project-hierarchy-model (including the F-01 order-scoped
    ``getOrderProjectReleaseView``).

    The count pin was lifted from xfail (board m-2010 / m-2015) by the
    add-project-documents-and-notes test stage, re-pinned to 86 by the
    add-project-hierarchy-model test stage and re-pinned to 87 for the
    review-cycle-1 contract amendment (F-01): the PM router implements the
    hierarchy paths (the remaining contract-ahead-of-router operations —
    unassignedQueue, projectAssignmentRule, checklist, acceptance, overdue
    and follow-ups — stay xfail-ed in ``tests/contract/conftest.py`` until
    their owning changes land)."""
    import yaml

    document = yaml.safe_load(_SPEC_PATH.read_text())
    operations: list[tuple[str, str, str | None]] = []
    for path, item in document["paths"].items():
        for method, op in item.items():
            if method in ("get", "post", "patch", "put", "delete"):
                operations.append((path, method, op.get("operationId")))
    assert len(operations) == 91, f"expected 91 operations, got {len(operations)}"
    operation_ids = {operation_id for _, _, operation_id in operations}
    missing = (
        _ROADMAP7_OPERATIONS
        | _DOCUMENTS_OPERATIONS
        | _FOUR_DATE_OPERATIONS
        | _HIERARCHY_OPERATIONS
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

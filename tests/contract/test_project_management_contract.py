"""Contract test: the project-management API vs contracts/openapi/project-management.yaml.

Task 8.1 of add-project-management-core. Schemathesis drives the real
``project_management.router.handler`` (via the WSGI adapter in
``project_management_wsgi.py``) with generated requests and validates every
response against the OpenAPI contract: status-code conformance, content type,
TMF ``Error`` bodies, the ``CustomerProject`` / ``ProjectSite`` /
``Milestone`` / ``RaItem`` / ``ProjectTask`` resource schemas, the TMF630
conventions (``offset``/``limit`` paging with ``X-Total-Count`` /
``X-Result-Count``, ``fields=`` selection, the required ``Idempotency-Key``
on the six commands) and the closed command payloads
(``additionalProperties: false`` — T3).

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
  no data on all 16 ops, named-Client publish binding) is
  ``tests/security/test_project_management_security.py``;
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

import os

import pytest

schemathesis = pytest.importorskip(
    "schemathesis",
    reason="contract tests need schemathesis: uv run --with schemathesis pytest tests/contract",
)

from hypothesis import settings as _hypothesis_settings
from project_management_wsgi import (
    IDEMPOTENCY_TABLE,
    PROJ_A_ID,
    RA_1_ID,
    TASK_1_ID,
    app,
    call,
    dsql,
    idempotency_table_env,
    reset_harness,
    set_caller,
    set_policy,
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


# --- T12: exactly the 16 contracted operations, no appointment/report -------

_SPEC_PATH = (
    __import__("pathlib").Path(__file__).resolve().parents[2]
    / "contracts"
    / "openapi"
    / "project-management.yaml"
)


def test_exactly_sixteen_operations_and_no_roadmap7_resource() -> None:
    """T12 (#7 boundary): the contract exposes exactly the 16 operations —
    no appointment (TMF646) and no exportable-report resource."""
    import yaml

    document = yaml.safe_load(_SPEC_PATH.read_text())
    operations = [
        (path, method)
        for path, item in document["paths"].items()
        for method in item
        if method in ("get", "post", "patch", "put", "delete")
    ]
    assert len(operations) == 16, f"expected 16 operations, got {len(operations)}"
    joined = " ".join(path for path, _ in operations)
    assert "appointment" not in joined.lower()
    assert "report" not in joined.lower()


# --- 401: unauthenticated requests are refused (spec scenario) --------------


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", CUSTOMER_PROJECTS),
        ("POST", CUSTOMER_PROJECTS),
        ("GET", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}"),
        ("PATCH", f"{CUSTOMER_PROJECTS}/{PROJ_A_ID}"),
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
    ],
)
def test_unauthenticated_request_is_rejected_with_tmf_401(
    method: str, path: str
) -> None:
    """Spec: 'Unauthenticated request is refused' — 401 with a TMF-shaped
    body on every one of the 16 operations; no project data is disclosed."""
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
    ],
)
def test_command_without_idempotency_key_is_400(
    method: str, path: str, body: dict
) -> None:
    """AGENTS.md §8.2: the six commands require an ``Idempotency-Key`` —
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
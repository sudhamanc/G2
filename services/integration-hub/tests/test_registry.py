"""Registry service tests (task 4.2, design §1; threat-model F-02/F-04/TM-IH-25).

The spec scenarios: "Register a system", "Read a registry entry without the
secret", "An entry with an invalid enum is rejected", "An entry carrying a
raw secret value is rejected", "Invalid registration payload is rejected",
"Collection retrieval is paginated with totals" — plus the mass-assignment
keys, off-pattern queue destination, off-host tokenUrl and off-namespace
secret ARN rejections.
"""

from __future__ import annotations

from typing import Any

import pytest
from galaxy_common import TmfApiError, TmfErrorKind

from integration_hub import registry
from tests.conftest import ACCOUNT, FakeDSQL, seed_mapping

BASE = "https://cosmos-sim.test"

VALID_CREATE: dict[str, Any] = {
    "id": "cosmos",
    "name": "Cosmos",
    "kind": "fulfillment",
    "mode": "simulator",
    "baseUrl": BASE,
    "auth": {
        "type": "oauth2-client-credentials",
        "tokenUrl": f"{BASE}/oauth/token",
        "scopes": ["fulfillment"],
        "secretArn": f"arn:aws:secretsmanager:us-east-2:{ACCOUNT}:secret:galaxy/dev/integration-hub/registry/cosmos/oauth2-AbCdEf",
    },
    "callback": {
        "mode": "webhook",
        "verification": "hmac-sha256",
        "secretArn": f"arn:aws:secretsmanager:us-east-2:{ACCOUNT}:secret:galaxy/dev/integration-hub/registry/cosmos/callback-hmac-AbCdEf",
    },
    "timeouts": {"connectMs": 3000, "readMs": 15000},
    "retry": {
        "maxAttempts": 5,
        "initialInterval": "PT2S",
        "backoffCoefficient": 2.0,
        "maxInterval": "PT5M",
    },
    "rateLimit": {"requestsPerSecond": 10, "burst": 20},
    "operations": [
        {
            "name": "activateService",
            "method": "POST",
            "path": "/services/activations",
            "completion": "callback",
            "requestMapping": "cosmos/activate-req",
            "responseMapping": "cosmos/activate-resp",
            "externalRefPath": "$.activationId",
        }
    ],
    "health": {"path": "/health", "intervalMinutes": 5},
}


@pytest.fixture
def provider(hub_env: dict[str, Any]) -> FakeDSQL:
    return hub_env["db"]


def _create_with_id(system_id: str) -> dict[str, Any]:
    """A valid create payload whose secret ARNs and mapping refs match the
    entry's id."""
    payload = dict(VALID_CREATE)
    payload["id"] = system_id
    payload["auth"] = dict(
        VALID_CREATE["auth"],
        secretArn=f"arn:aws:secretsmanager:us-east-2:{ACCOUNT}:secret:galaxy/dev/integration-hub/registry/{system_id}/oauth2-AbCdEf",
    )
    payload["callback"] = dict(
        VALID_CREATE["callback"],
        secretArn=f"arn:aws:secretsmanager:us-east-2:{ACCOUNT}:secret:galaxy/dev/integration-hub/registry/{system_id}/callback-hmac-AbCdEf",
    )
    payload["operations"] = [
        dict(
            op,
            requestMapping=f"{system_id}/activate-req",
            responseMapping=f"{system_id}/activate-resp",
        )
        for op in VALID_CREATE["operations"]
    ]
    return payload


def test_register_a_system(provider: FakeDSQL) -> None:
    """Spec: 201 with id/href/@type; the secret value is not present."""
    resource = registry.create_system(dict(VALID_CREATE), actor="engineer-1")
    assert resource["id"] == "cosmos"
    assert resource["href"].endswith("/integrationSystem/cosmos")
    assert resource["@type"] == "IntegrationSystem"
    assert resource["version"] == 1
    # The secret reference is present; no secret value anywhere.
    assert "secretArn" in resource["auth"]
    serialized = repr(resource)
    assert "oauth2-AbCdEf" in serialized  # the ARN reference only
    # The audit row was written with the actor.
    versions = provider.tables["hub_system_version"]
    assert any(row["actor"] == "engineer-1" for row in versions.values())


def test_duplicate_id_is_a_state_conflict(provider: FakeDSQL) -> None:
    registry.create_system(_create_with_id("cosmos"), actor="engineer-1")
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(_create_with_id("cosmos"), actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.STATE_CONFLICT


def test_read_a_registry_entry_without_the_secret(provider: FakeDSQL) -> None:
    """Spec: the response shows the secret reference, never the value."""
    registry.create_system(dict(VALID_CREATE), actor="engineer-1")
    resource = registry.get_system("cosmos")
    assert resource["auth"]["secretArn"].endswith("oauth2-AbCdEf")
    # No value-shaped field exists in the entry.
    for key in resource["auth"]:
        assert key not in ("secretValue", "value", "password", "token")


def test_malformed_port_base_url_is_a_400_not_a_500(
    provider: FakeDSQL,
) -> None:
    """SR-01: ``https://host:abc`` used to raise a raw ``ValueError`` from
    ``parts.port`` (urlsplit does not validate the port), which the registry
    boundary did not catch — a contained TMF 500 instead of 400."""
    payload = dict(VALID_CREATE, baseUrl="https://cosmos-sim.test:abc")
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(payload, actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert "baseUrl" in (excinfo.value.message or "")
    assert not provider.tables["hub_system"]


def test_non_compilable_external_ref_path_is_rejected_at_save(
    provider: FakeDSQL,
) -> None:
    """SR-01: ``externalRefPath`` is compile-validated at save time like
    mapping expressions — a non-compilable path (e.g. ``!``) would otherwise
    reach the receiver/invoke evaluation and surface as a contained 500."""
    payload = _create_with_id("cosmos")
    payload["operations"][0]["externalRefPath"] = "!"
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(payload, actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert "externalRefPath" in (excinfo.value.message or "")
    assert not provider.tables["hub_system"]


def test_invalid_enum_is_rejected(provider: FakeDSQL) -> None:
    """Spec: kind `telepathy` → 400 naming the field; nothing created."""
    payload = dict(VALID_CREATE, kind="telepathy")
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(payload, actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert "kind" in (excinfo.value.message or "")
    assert not provider.tables["hub_system"]


def test_invalid_operation_completion_is_rejected(provider: FakeDSQL) -> None:
    operations = [
        {
            "name": "activateService",
            "method": "POST",
            "path": "/services/activations",
            "completion": "teleport",
            "externalRefPath": "$.activationId",
        }
    ]
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(
            dict(VALID_CREATE, operations=operations), actor="engineer-1"
        )
    assert excinfo.value.kind == TmfErrorKind.VALIDATION


def test_inline_secret_value_is_rejected(provider: FakeDSQL) -> None:
    """Spec: an auth config carrying a raw secret value → 400 InlineSecretValue;
    nothing stored, logged or echoed."""
    auth = dict(VALID_CREATE["auth"])
    auth.pop("secretArn")
    auth["clientSecret"] = "super-secret-value"
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(dict(VALID_CREATE, auth=auth), actor="engineer-1")
    assert excinfo.value.reason == "InlineSecretValue"
    assert "super-secret-value" not in (excinfo.value.message or "")
    assert not provider.tables["hub_system"]


def test_invalid_registration_payload_is_rejected(provider: FakeDSQL) -> None:
    """Spec: no base endpoint → 400 TMF-shaped; no entry created."""
    payload = dict(VALID_CREATE)
    payload.pop("baseUrl")
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(payload, actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert not provider.tables["hub_system"]


def test_collection_is_paginated_with_totals(provider: FakeDSQL) -> None:
    for index in range(3):
        registry.create_system(_create_with_id(f"sys-{index}"), actor="engineer-1")
    items, total = registry.list_systems(offset=0, limit=2)
    assert total == 3
    assert len(items) == 2


def test_mass_assignment_keys_are_rejected(provider: FakeDSQL) -> None:
    """TM-IH-25: version/healthStatus/id are read-only — unknown keys → 400."""
    registry.create_system(dict(VALID_CREATE), actor="engineer-1")
    for key in ("version", "healthStatus", "id", "createdAt"):
        with pytest.raises(TmfApiError) as excinfo:
            registry.patch_system("cosmos", {key: "x"}, actor="engineer-1")
        assert excinfo.value.kind == TmfErrorKind.VALIDATION


def test_null_patch_value_is_rejected(provider: FakeDSQL) -> None:
    registry.create_system(dict(VALID_CREATE), actor="engineer-1")
    with pytest.raises(TmfApiError):
        registry.patch_system("cosmos", {"description": None}, actor="engineer-1")


def test_off_pattern_queue_destination_is_rejected(provider: FakeDSQL) -> None:
    """F-02: SQS URL, foreign-account ARN and non-galaxy bus name → 400."""
    operations = [
        {
            "name": "dispatch",
            "transport": "queue",
            "completion": "callback",
            "externalRefPath": "$.messageId",
        }
    ]
    queue_cases = [
        {
            "type": "sqs",
            "destination": "https://sqs.us-east-2.amazonaws.com/123456789012/other-queue",
        },
        {"type": "sqs", "destination": "arn:aws:sqs:us-east-2:999999999999:galaxy-x"},
        {"type": "sqs", "destination": f"arn:aws:sqs:us-east-2:{ACCOUNT}:other-queue"},
        {"type": "eventbridge", "destination": "not-galaxy-bus", "detailType": "x"},
    ]
    for queue in queue_cases:
        with pytest.raises(TmfApiError) as excinfo:
            registry.create_system(
                _create_with_id("q-sys") | {"operations": operations, "queue": queue},
                actor="engineer-1",
            )
        assert excinfo.value.kind == TmfErrorKind.VALIDATION
        assert "queue" in (excinfo.value.message or "")
    # The valid patterns pass.
    for queue in (
        {
            "type": "sqs",
            "destination": f"arn:aws:sqs:us-east-2:{ACCOUNT}:galaxy-hub-jobs",
        },
        {"type": "eventbridge", "destination": "galaxy-jobs", "detailType": "dispatch"},
    ):
        registry.create_system(
            _create_with_id(f"q-{queue['type']}")
            | {"operations": operations, "queue": queue},
            actor="engineer-1",
        )


def test_off_host_token_url_is_rejected(provider: FakeDSQL) -> None:
    """F-04: auth.tokenUrl on another origin → 400 at save time."""
    auth = dict(VALID_CREATE["auth"], tokenUrl="https://evil.test/oauth/token")
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(dict(VALID_CREATE, auth=auth), actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    # The callback tokenUrl is pinned too.
    callback = dict(
        VALID_CREATE["callback"],
        verification="oauth-bearer",
        tokenUrl="https://evil.test/introspect",
    )
    with pytest.raises(TmfApiError):
        registry.create_system(
            _create_with_id("c2") | {"callback": callback}, actor="engineer-1"
        )


def test_secret_arn_outside_the_namespace_is_rejected(provider: FakeDSQL) -> None:
    """D12: the ARN must live in galaxy/dev/integration-hub/registry/<systemId>/."""
    auth = dict(
        VALID_CREATE["auth"],
        secretArn=f"arn:aws:secretsmanager:us-east-2:{ACCOUNT}:secret:galaxy/dev/other-system/oauth2-x",
    )
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(dict(VALID_CREATE, auth=auth), actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION


def test_secret_arn_with_namespace_mid_string_is_rejected(
    provider: FakeDSQL,
) -> None:
    """SR-02: the app check mirrors the prefix-based IAM grant — an ARN with
    the hub namespace embedded mid-string (``…:secret:evil/galaxy/dev/…``)
    passed the old substring check but fails IAM at fetch time; it must be
    rejected 400 at save time instead."""
    auth = dict(
        VALID_CREATE["auth"],
        secretArn=f"arn:aws:secretsmanager:us-east-2:{ACCOUNT}:secret:evil/galaxy/dev/integration-hub/registry/cosmos/oauth2-x",
    )
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(dict(VALID_CREATE, auth=auth), actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert not provider.tables["hub_system"]
    # A wrong-region or wrong-account ARN is rejected too (the grant is
    # region/account-scoped).
    for bad_arn in (
        f"arn:aws:secretsmanager:eu-west-1:{ACCOUNT}:secret:galaxy/dev/integration-hub/registry/cosmos/oauth2-x",
        "arn:aws:secretsmanager:us-east-2:999999999999:secret:galaxy/dev/integration-hub/registry/cosmos/oauth2-x",
    ):
        with pytest.raises(TmfApiError):
            registry.create_system(
                dict(VALID_CREATE, auth=dict(VALID_CREATE["auth"], secretArn=bad_arn)),
                actor="engineer-1",
            )


def test_http_base_url_is_rejected(provider: FakeDSQL) -> None:
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(
            dict(VALID_CREATE, baseUrl="http://cosmos-sim.test"), actor="engineer-1"
        )
    assert excinfo.value.kind == TmfErrorKind.VALIDATION


def test_patch_writes_a_new_version(provider: FakeDSQL) -> None:
    """Spec: an update creates a new version without mutating the old one.
    The endpoint change re-points the pinned tokenUrl too (F-04)."""
    registry.create_system(dict(VALID_CREATE), actor="engineer-1")
    updated = registry.patch_system(
        "cosmos",
        {
            "mode": "live",
            "baseUrl": "https://cosmos.vendor.test",
            "auth": dict(
                VALID_CREATE["auth"], tokenUrl="https://cosmos.vendor.test/oauth/token"
            ),
        },
        actor="engineer-2",
    )
    assert updated["version"] == 2
    assert updated["mode"] == "live"
    versions = registry.list_system_versions(system_id="cosmos")
    assert versions[0][0]["version"] == 2
    assert versions[0][0]["action"] == "updated"
    assert versions[0][1]["version"] == 1
    assert versions[0][1]["action"] == "created"
    assert versions[0][0]["changedFields"] == ["auth", "baseUrl", "mode"]
    assert versions[0][0]["actor"] == "engineer-2"


def test_delete_is_soft(provider: FakeDSQL) -> None:
    registry.create_system(dict(VALID_CREATE), actor="engineer-1")
    registry.delete_system("cosmos", actor="engineer-1")
    with pytest.raises(TmfApiError) as excinfo:
        registry.get_system("cosmos")
    assert excinfo.value.kind == TmfErrorKind.NOT_FOUND
    # The version history stays readable.
    versions, total = registry.list_system_versions(system_id="cosmos")
    assert total == 2
    assert versions[0]["action"] == "deleted"


def test_recreate_after_soft_delete_revives_the_entry(provider: FakeDSQL) -> None:
    """IH-8.4-2: a soft-deleted id is revived, not 409 — the deleted row
    still occupies the hub_system PK, so recreation replaces its content and
    clears deleted_at (the demo's re-runnability claim: "the entry id is
    reused")."""
    registry.create_system(dict(VALID_CREATE), actor="engineer-1")
    registry.delete_system("cosmos", actor="engineer-1")
    # The live read is 404 while deleted...
    with pytest.raises(TmfApiError) as excinfo:
        registry.get_system("cosmos")
    assert excinfo.value.kind == TmfErrorKind.NOT_FOUND
    # ...but recreation with the same id succeeds (was: 409 StateConflict).
    resource = registry.create_system(dict(VALID_CREATE), actor="engineer-2")
    assert resource["id"] == "cosmos"
    assert resource["version"] == 3  # v1 created, v2 deleted, v3 revived
    # The entry is live and readable again.
    live = registry.get_system("cosmos")
    assert live["id"] == "cosmos"
    # The audit trail keeps the full history: created → deleted → created.
    versions, total = registry.list_system_versions(system_id="cosmos")
    assert total == 3
    assert [v["action"] for v in versions] == ["created", "deleted", "created"]
    assert versions[0]["actor"] == "engineer-2"


def test_recreate_after_soft_delete_replaces_content(provider: FakeDSQL) -> None:
    """The revived entry carries the NEW payload's content (not the deleted
    row's), and health resets to unknown (the new content is unverified)."""
    registry.create_system(dict(VALID_CREATE), actor="engineer-1")
    registry.delete_system("cosmos", actor="engineer-1")
    payload = dict(VALID_CREATE)
    payload["name"] = "Cosmos Renamed"
    payload["timeouts"] = {"connectMs": 1000, "readMs": 5000}
    resource = registry.create_system(payload, actor="engineer-1")
    assert resource["name"] == "Cosmos Renamed"
    assert resource["timeouts"] == {"connectMs": 1000, "readMs": 5000}
    assert resource["healthStatus"] == "unknown"
    # The live row is visible to the collection read again.
    rows, total = registry.list_systems()
    assert total == 1
    assert rows[0]["name"] == "Cosmos Renamed"


def test_duplicate_live_id_still_conflicts_after_revive_fix(provider: FakeDSQL) -> None:
    """The revive path does not weaken the live-duplicate guard: creating a
    second entry over a LIVE id is still 409 StateConflict."""
    registry.create_system(dict(VALID_CREATE), actor="engineer-1")
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(dict(VALID_CREATE), actor="engineer-2")
    assert excinfo.value.kind == TmfErrorKind.STATE_CONFLICT


def test_fields_selection(provider: FakeDSQL) -> None:
    registry.create_system(dict(VALID_CREATE), actor="engineer-1")
    resource = registry.get_system("cosmos", fields="name,mode")
    assert set(resource) == {"id", "href", "@type", "name", "mode"}


# ---------------------------------------------------------------------------
# ADR-0018 — pathParams save-time validation + the agreement kind (task 5.2)
# ---------------------------------------------------------------------------

#: The default pathParams for the agreement read operation (a module constant,
#: not a mutable default argument — ruff B006).
_AGREEMENT_PATH_PARAMS: dict[str, Any] = {"id": "agreementId"}


#: A valid create payload for an agreement-kind system whose operation is the
#: TMF651 read-by-id the agreement path needs (design › Integration).
#: ``path_params=None`` omits pathParams entirely (the missing-mapping case).
def _agreement_create(
    *,
    path: str = "/tmf-api/agreementManagement/v5/agreement/{id}",
    path_params: Any = _AGREEMENT_PATH_PARAMS,
    system_id: str = "agreement-system",
) -> dict[str, Any]:
    operation: dict[str, Any] = {
        "name": "getAgreement",
        "method": "GET",
        "path": path,
        "completion": "sync",
    }
    if path_params is not None:
        operation["pathParams"] = dict(path_params)
    payload = dict(VALID_CREATE)
    payload["id"] = system_id
    payload["kind"] = "agreement"
    payload["auth"] = dict(
        VALID_CREATE["auth"],
        secretArn=f"arn:aws:secretsmanager:us-east-2:{ACCOUNT}:secret:galaxy/dev/integration-hub/registry/{system_id}/api-key-AbCdEf",
    )
    payload["callback"] = dict(
        VALID_CREATE["callback"],
        secretArn=f"arn:aws:secretsmanager:us-east-2:{ACCOUNT}:secret:galaxy/dev/integration-hub/registry/{system_id}/callback-hmac-AbCdEf",
    )
    payload["operations"] = [operation]
    return payload


def test_agreement_kind_entry_is_created_and_readable(provider: FakeDSQL) -> None:
    """Spec: "An agreement-kind entry is created and readable" — kind
    ``agreement`` is accepted (201) and the operation's pathParams round-trip."""
    resource = registry.create_system(_agreement_create(), actor="engineer-1")
    assert resource["kind"] == "agreement"
    assert resource["operations"][0]["pathParams"] == {"id": "agreementId"}


def test_collection_filters_by_agreement_kind(provider: FakeDSQL) -> None:
    """Spec: "An agreement-kind entry is created and filterable" — a
    ``kind=agreement`` filter returns only agreement-kind entries."""
    registry.create_system(_agreement_create(), actor="engineer-1")
    registry.create_system(dict(VALID_CREATE), actor="engineer-1")  # fulfillment
    items, total = registry.list_systems(kind="agreement")
    assert total == 1
    assert [item["id"] for item in items] == ["agreement-system"]
    # The unfiltered collection still sees both.
    _, all_total = registry.list_systems()
    assert all_total == 2


def test_path_placeholder_without_path_params_entry_is_rejected(
    provider: FakeDSQL,
) -> None:
    """A path ``{name}`` with no matching ``pathParams`` entry → 400 naming the
    offending operation; no entry created."""
    payload = _agreement_create(path_params=None)  # path has {id}, no pathParams
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(payload, actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert "getAgreement" in (excinfo.value.message or "")
    assert "pathParams" in (excinfo.value.message or "")
    rows, _ = registry.list_systems()
    assert rows == []


def test_path_params_value_must_be_a_non_empty_field_name(
    provider: FakeDSQL,
) -> None:
    """A ``pathParams`` value that is not a non-empty string field name → 400
    naming the offending operation; no entry created."""
    for bad in ("", 5, None, ["agreementId"], {"nested": "x"}):
        payload = _agreement_create(path_params={"id": bad})
        with pytest.raises(TmfApiError) as excinfo:
            registry.create_system(payload, actor="engineer-1")
        assert excinfo.value.kind == TmfErrorKind.VALIDATION, f"bad={bad!r}"
        assert "getAgreement" in (excinfo.value.message or "")
    rows, _ = registry.list_systems()
    assert rows == []


def test_orphan_path_params_entry_is_rejected(provider: FakeDSQL) -> None:
    """A ``pathParams`` entry with no placeholder in the path → 400 naming the
    offending operation; no entry created."""
    # Path has {id}; pathParams declares {id} and an orphan {siteId}.
    payload = _agreement_create(path_params={"id": "agreementId", "siteId": "site"})
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(payload, actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert "getAgreement" in (excinfo.value.message or "")
    assert "siteId" in (excinfo.value.message or "")
    rows, _ = registry.list_systems()
    assert rows == []


def test_path_params_on_a_path_without_placeholders_is_rejected(
    provider: FakeDSQL,
) -> None:
    """pathParams declared on a path with no placeholder → every entry is an
    orphan → 400 naming the offending operation."""
    payload = _agreement_create(
        path="/tmf-api/agreementManagement/v5/agreement",
        path_params={"id": "agreementId"},
    )
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(payload, actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert "getAgreement" in (excinfo.value.message or "")
    rows, _ = registry.list_systems()
    assert rows == []


def test_path_params_on_a_queue_operation_is_rejected(provider: FakeDSQL) -> None:
    """pathParams requires a rest operation with a path; a queue transport has
    none → 400."""
    payload = _agreement_create()
    payload["queue"] = {
        "type": "sqs",
        "destination": f"arn:aws:sqs:us-east-2:{ACCOUNT}:galaxy-agreement",
    }
    payload["operations"] = [
        {
            "name": "enqueueAgreement",
            "transport": "queue",
            "completion": "callback",
            "externalRefPath": "$.MessageId",
            "pathParams": {"id": "agreementId"},
        }
    ]
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(payload, actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert "enqueueAgreement" in (excinfo.value.message or "")
    rows, _ = registry.list_systems()
    assert rows == []


def test_valid_path_params_entry_is_accepted(provider: FakeDSQL) -> None:
    """A consistent pathParams declaration (every placeholder mapped, every
    value a non-empty field name, no orphans) is accepted."""
    payload = _agreement_create(
        path="/tmf-api/agreementManagement/v5/agreement/{id}/items/{itemId}",
        path_params={"id": "agreementId", "itemId": "itemId"},
    )
    resource = registry.create_system(payload, actor="engineer-1")
    assert resource["operations"][0]["pathParams"] == {
        "id": "agreementId",
        "itemId": "itemId",
    }


# ---------------------------------------------------------------------------
# ADR-0025 — queryParams save-time validation (task 1.2)
# ---------------------------------------------------------------------------

#: The filtered collection-read operation's ``queryParams`` (the simulator-era
#: names, design › Integration).
_LIST_QUERY_PARAMS: dict[str, Any] = {
    "customerId": "customerId",
    "siteId": "siteId",
    "specificationId": "specificationId",
    "state": "state",
    "offset": "offset",
    "limit": "limit",
}


def _query_create(
    *,
    query_params: Any = _LIST_QUERY_PARAMS,
    path: str = "/tmf-api/productInventory/v4/product",
    system_id: str = "inventory-system",
) -> dict[str, Any]:
    operation: dict[str, Any] = {
        "name": "listProductInventory",
        "method": "GET",
        "path": path,
        "completion": "sync",
    }
    if query_params is not None:
        operation["queryParams"] = dict(query_params)
    payload = dict(VALID_CREATE)
    payload["id"] = system_id
    payload["kind"] = "inventory"
    payload["auth"] = dict(
        VALID_CREATE["auth"],
        secretArn=f"arn:aws:secretsmanager:us-east-2:{ACCOUNT}:secret:galaxy/dev/integration-hub/registry/{system_id}/api-key-AbCdEf",
    )
    payload["callback"] = dict(
        VALID_CREATE["callback"],
        secretArn=f"arn:aws:secretsmanager:us-east-2:{ACCOUNT}:secret:galaxy/dev/integration-hub/registry/{system_id}/callback-hmac-AbCdEf",
    )
    payload["operations"] = [operation]
    return payload


def test_query_params_declaration_round_trips(provider: FakeDSQL) -> None:
    """Spec: "Operations without query parameters are unchanged" (the other
    side): a valid ``queryParams`` declaration is accepted and round-trips."""
    resource = registry.create_system(_query_create(), actor="engineer-1")
    assert resource["operations"][0]["queryParams"] == _LIST_QUERY_PARAMS
    # A dotted name (a live system's attribute-filter name) stays expressible.
    dotted = _query_create(
        query_params={"productSpecification.id": "specificationId"},
        system_id="inventory-system-2",
    )
    resource = registry.create_system(dotted, actor="engineer-1")
    assert resource["operations"][0]["queryParams"] == {
        "productSpecification.id": "specificationId"
    }


@pytest.mark.parametrize(
    "bad_value",
    ["", 5, None, ["customerId"], {"nested": "x"}],
)
def test_query_params_value_must_be_a_non_empty_field_name(
    provider: FakeDSQL, bad_value: Any
) -> None:
    """Spec: "An invalid query-parameter declaration is rejected at save
    time" — a ``queryParams`` value that is not a non-empty payload field name
    → 400 naming the offending operation; no entry created or changed."""
    payload = _query_create(query_params={"customerId": bad_value})
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(payload, actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert "listProductInventory" in (excinfo.value.message or "")
    assert "queryParams" in (excinfo.value.message or "")
    rows, _ = registry.list_systems()
    assert rows == []


@pytest.mark.parametrize(
    "bad_name",
    ["", "cust id", "a" * 65, "name=evil", "name&x", "na/me", "n#ame"],
)
def test_query_params_name_charset_is_bounded(
    provider: FakeDSQL, bad_name: str
) -> None:
    """SR-TM-2 save-time hardening: a ``queryParams`` **name** that does not
    match ``^[A-Za-z0-9._-]{1,64}$`` (names enter the URL raw) → 400 naming
    the offending operation; no entry created or changed."""
    payload = _query_create(query_params={bad_name: "customerId"})
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(payload, actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert "listProductInventory" in (excinfo.value.message or "")
    rows, _ = registry.list_systems()
    assert rows == []


def test_query_params_on_queue_transport_is_rejected(provider: FakeDSQL) -> None:
    """A queue-transport operation may not declare ``queryParams`` → 400
    naming the offending operation; no entry created."""
    payload = _query_create()
    payload["operations"] = [
        {
            "name": "queueOp",
            "transport": "queue",
            "completion": "callback",
            "externalRefPath": "$.messageId",
            "queryParams": {"customerId": "customerId"},
        }
    ]
    payload["queue"] = {
        "type": "sqs",
        "destination": f"arn:aws:sqs:us-east-2:{ACCOUNT}:galaxy-test-queue",
    }
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(payload, actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert "queueOp" in (excinfo.value.message or "")
    rows, _ = registry.list_systems()
    assert rows == []


def test_operation_without_query_params_is_unchanged(provider: FakeDSQL) -> None:
    """Spec: "Operations without query parameters are unchanged" — an entry
    whose operation declares no ``queryParams`` is created exactly as before
    (backward compatible)."""
    resource = registry.create_system(
        _query_create(query_params=None), actor="engineer-1"
    )
    assert "queryParams" not in resource["operations"][0]


# ---------------------------------------------------------------------------
# RC-2 (m-2204) — inbound declaration mapping refs must be prefixed
# ---------------------------------------------------------------------------


def _with_inbound(payload: dict[str, Any], mapping_ref: str) -> dict[str, Any]:
    return payload | {"inbound": {"notification": {"mapping": mapping_ref}}}


def test_inbound_bare_mapping_ref_is_rejected_at_save(provider: FakeDSQL) -> None:
    """RC-2 (m-2204): an inbound notification declaration must use the
    prefixed ``<systemId>/<mappingId>`` form — a bare mapping id is rejected
    with 400 InvalidInput naming the required form; nothing is stored."""
    payload = _with_inbound(_create_with_id("ext-sched"), "appointment-notification")
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(payload, actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InvalidInput"
    message = excinfo.value.message or ""
    assert "inbound.notification.mapping" in message
    assert "prefixed" in message
    assert "ext-sched/<mappingId>" in message
    assert not provider.tables["hub_system"]


def test_inbound_bare_mapping_ref_patch_is_rejected(provider: FakeDSQL) -> None:
    """RC-2: the same rule applies to PATCH — the entry is left unchanged."""
    registry.create_system(_create_with_id("ext-sched"), actor="engineer-1")
    with pytest.raises(TmfApiError) as excinfo:
        registry.patch_system(
            "ext-sched",
            {"inbound": {"notification": {"mapping": "appointment-notification"}}},
            actor="engineer-1",
        )
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InvalidInput"
    assert "prefixed" in (excinfo.value.message or "")
    resource = registry.get_system("ext-sched")
    assert "inbound" not in resource
    assert resource["version"] == 1


def test_prefixed_forward_looking_inbound_mapping_is_accepted(
    provider: FakeDSQL,
) -> None:
    """RC-2: a not-yet-existing prefixed declaration is still accepted as
    forward-looking (the contract's own create example; delivery-time
    resolution enforces it)."""
    payload = _with_inbound(
        _create_with_id("ext-sched"), "ext-sched/appointment-notification"
    )
    resource = registry.create_system(payload, actor="engineer-1")
    assert resource["inbound"] == {
        "notification": {"mapping": "ext-sched/appointment-notification"}
    }


def test_existing_inbound_mapping_must_be_notification_direction(
    provider: FakeDSQL,
) -> None:
    """RC-2: the save-time direction check still fires for an existing mapping
    — this system's request-direction mapping is rejected 400 InvalidInput."""
    seed_mapping(
        provider,
        mapping_id="activate-req",
        system_id="ext-sched",
        direction="request",
    )
    payload = _with_inbound(_create_with_id("ext-sched"), "ext-sched/activate-req")
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(payload, actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InvalidInput"
    assert not provider.tables["hub_system"]


def test_existing_inbound_mapping_of_another_system_is_rejected(
    provider: FakeDSQL,
) -> None:
    """RC-2: a mapping owned by a different system is rejected even when its
    direction is notification."""
    seed_mapping(
        provider,
        mapping_id="appointment-notification",
        system_id="other-system",
        direction="notification",
    )
    payload = _with_inbound(
        _create_with_id("ext-sched"), "ext-sched/appointment-notification"
    )
    with pytest.raises(TmfApiError) as excinfo:
        registry.create_system(payload, actor="engineer-1")
    assert excinfo.value.kind == TmfErrorKind.VALIDATION
    assert excinfo.value.reason == "InvalidInput"
    assert not provider.tables["hub_system"]


def test_operation_bare_mapping_refs_remain_accepted(provider: FakeDSQL) -> None:
    """RC-2 scoping: only inbound declarations require the prefixed form;
    operation requestMapping/responseMapping keep accepting a bare mapping id
    as delivered."""
    payload = _create_with_id("cosmos")
    payload["operations"][0]["requestMapping"] = "activate-req"
    payload["operations"][0]["responseMapping"] = "activate-resp"
    resource = registry.create_system(payload, actor="engineer-1")
    assert resource["operations"][0]["requestMapping"] == "activate-req"
    assert resource["operations"][0]["responseMapping"] == "activate-resp"

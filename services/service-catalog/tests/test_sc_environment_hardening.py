"""Environment hardening (task 10.2/10.6 traceability) for
add-catalog-effective-dates-and-promotion — service-catalog.

The service-catalog spec delta's environment scenarios had only migration/schema
coverage in the build (``test_service_catalog_migrations.py``); the product-
catalog mirror (``test_effective_dates_environments.py``) covers the equivalent
product scenarios. This file pins the observable service-catalog behaviour
independently:

- S1 "A created rule defaults to dev" — a rule created without naming an
  environment reports ``environment: dev``.
- S2 "Direct authoring in test is forbidden" — a spec creation naming a
  non-dev environment is a 403 (the ``has``-guarded dev-only forbid fires;
  TM-01 / TEST-CAT-4, fixed in b3992656: the create path now attaches the
  payload's environment via ``web.authorize_manage(environment=...)``).
- S3 "The collection is filterable by environment" — the spec collection
  filters by ``environment`` (TEST-CAT-5, fixed in b3992656).

The forbid's policy TEXT is pinned at the infra level
(``infra/test/service-catalog-stack.test.ts``) and the product-catalog mirror
by ``test_effective_dates_environments.py``.

Run: ``uv run pytest services/service-catalog/tests/test_sc_environment_hardening.py``
(unique basename — the repo-wide pytest basename-collision guard, board m-0066).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from conftest import Api
from galaxy_common.policy import IsAuthorizedResult

from service_catalog import deps

RULES = "decompositionRule"
SPECS = "serviceSpecification"
PSV = str(uuid.uuid4())


class DevOnlyForbidPolicyClient:
    """The ``has``-guarded dev-only forbid, modelled at the unit level: an
    authoring evaluation whose ``context.environment`` is a non-dev value DENIES
    (the forbid matches); ``dev`` proceeds. Mirrors the product-catalog suite's
    fixture of the same name (test_effective_dates_environments.py)."""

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
        self.calls.append({"action": action, "context": context})
        env = context.get("environment")
        env_value = env.get("string") if isinstance(env, dict) else env
        if env_value is not None and env_value != "dev":
            return IsAuthorizedResult(decision="EXPLICIT_DENY")
        return IsAuthorizedResult(decision="ALLOW")


@pytest.fixture
def forbid_vp(api: Api) -> DevOnlyForbidPolicyClient:
    client = DevOnlyForbidPolicyClient()
    deps.set_vp_client(client)
    api.vp = client  # type: ignore[assignment]
    return client


@pytest.fixture
def catalog(api: Api) -> Any:
    from test_rules import FakeCatalog

    fake = FakeCatalog()
    fake.put(spec_id=PSV)
    deps.set_catalog(fake)
    return fake


def _create_rule(api: Api, **kw: Any) -> tuple[int, Any]:
    # A target spec is required for a rule, and it must be active
    # (ReferenceNotActive otherwise) — walk it draft → test → active.
    status, spec, _ = api.call(
        "POST",
        SPECS,
        {
            "name": f"tgt-{uuid.uuid4().hex[:6]}",
            "serviceRole": "CFS",
            "characteristics": [{"name": "bandwidth", "valueType": "integer"}],
        },
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert status == 201
    sid = str(spec["id"])
    for state in ("test", "active"):
        assert api.call("PATCH", f"{SPECS}/{sid}", {"lifecycleStatus": state})[0] == 200
    body = {
        "productSpecificationVersionId": PSV,
        "targets": [
            {
                "serviceSpecificationId": sid,
                "serviceRole": "CFS",
                "multiplicity": "perItem",
            }
        ],
        **kw,
    }
    status, out, _ = api.call(
        "POST", RULES, body, headers={"Idempotency-Key": str(uuid.uuid4())}
    )
    return status, out


def test_sc_created_rule_defaults_to_dev(api: Api, catalog: Any) -> None:
    """S1: a rule created without naming an environment reports environment
    ``dev`` (the create default; direct authoring is dev-only)."""
    status, body = _create_rule(api)
    assert status == 201, body
    assert body["environment"] == "dev", "a rule defaults to the dev environment"
    read_status, read, _ = api.call("GET", f"{RULES}/{body['id']}")
    assert read_status == 200
    assert read["environment"] == "dev"


def test_sc_direct_authoring_in_test_is_forbidden_403(
    api: Api, forbid_vp: DevOnlyForbidPolicyClient
) -> None:
    """S2 / TM-01 (TEST-CAT-4, fixed b3992656): a spec creation naming
    environment ``test`` is refused with a 403 — the create path attaches the
    payload's environment to the Cedar context, so the has-guarded dev-only
    forbid fires; the TMF body states test/prod accept configuration only
    through promotion and no version is created."""
    status, body, _ = api.call(
        "POST",
        SPECS,
        {"name": "env-test-forbidden", "serviceRole": "CFS", "environment": "test"},
        headers={"Idempotency-Key": "env-test-forbidden"},
    )
    assert status == 403, body
    assert body.get("reason") == "Forbidden", body
    # The create evaluation carried context.environment == "test" (the
    # has-guarded forbid needs the key to fire — TM-01). The "test and prod
    # accept configuration only through promotion" wording is the deployed
    # Cedar forbid statement's message (verified at the infra level + the dev
    # smoke), not reproducible by a unit-level policy fake.
    assert forbid_vp.calls
    env = forbid_vp.calls[0]["context"].get("environment")
    env_value = env.get("string") if isinstance(env, dict) else env
    assert env_value == "test"
    # No version was created.
    _, listed, _ = api.call("GET", SPECS, query="environment=test")
    assert listed == []


def test_sc_collection_filterable_by_environment(api: Api) -> None:
    """S3: the spec collection filters by ``environment`` — a client filtering
    by a non-dev environment gets only that environment's items. (A non-dev
    version can only exist via promotion, so the second environment is seeded
    directly in the store to isolate the filter behaviour.)"""
    # One dev version through the API.
    status, dev_spec, _ = api.call(
        "POST",
        SPECS,
        {"name": "dev-filter", "serviceRole": "CFS"},
        headers={"Idempotency-Key": "env-filter-dev"},
    )
    assert status == 201
    assert dev_spec["environment"] == "dev"
    # Seed a test-environment version directly in the store (as a promotion
    # would have produced) to exercise the filter. The store is keyed by id.
    test_id = str(uuid.uuid4())
    api.store.specs[test_id] = {
        "id": test_id,
        "family_key": "env-filter-family",
        "family_name": "Env Filter",
        "version_number": 1,
        "name": "test-filter",
        "description": "promoted into test",
        "service_role": "CFS",
        "lifecycle_status": "active",
        "fulfillment_pattern_id": None,
        "row_version": 0,
        "created_at": api.store._ts(),
        "updated_at": api.store._ts(),
        "environment": "test",
        "valid_from": None,
        "valid_to": None,
        "characteristics": [],
    }
    # Filtering by environment=test returns only the test version.
    status, items, _ = api.call("GET", SPECS, query="environment=test")
    assert status == 200
    assert all(item["environment"] == "test" for item in items), (
        "every returned item reports the filtered environment"
    )
    assert any(item["id"] == test_id for item in items)
    assert not any(item["id"] == dev_spec["id"] for item in items), (
        "no dev item is returned under environment=test"
    )

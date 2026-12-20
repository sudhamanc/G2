"""Environment hardening (task 10.2/10.6 traceability) for
add-catalog-effective-dates-and-promotion — service-catalog.

The service-catalog spec delta's environment scenarios had only migration/schema
coverage in the build (``test_service_catalog_migrations.py``); the product-
catalog mirror (``test_effective_dates_environments.py``) covers the equivalent
product scenarios. This file pins the observable service-catalog behaviour
independently:

- S1 "A created rule defaults to dev" — a rule created without naming an
  environment reports ``environment: dev``.
- S3 "The collection is filterable by environment" — the spec collection
  filters by ``environment``.

S2 "Direct authoring in test is forbidden" is NOT pinned here: the service-
catalog create path calls ``web.authorize_manage()`` WITHOUT attaching the
payload's ``environment`` to the Cedar context (product-catalog passes
``extra_context={"environment": ...}, require_environment=True``), so the
TM-01 dev-only forbid cannot fire on an SC create — reported as TEST-CAT-4
(board m-2410) to backend-developer. The forbid's policy TEXT is pinned at the
infra level (``infra/test/service-catalog-stack.test.ts``) and the product-
catalog mirror is pinned by ``test_effective_dates_environments.py``.

Run: ``uv run pytest services/service-catalog/tests/test_sc_environment_hardening.py``
(unique basename — the repo-wide pytest basename-collision guard, board m-0066).
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from conftest import Api
from service_catalog import deps

RULES = "decompositionRule"
SPECS = "serviceSpecification"
PSV = str(uuid.uuid4())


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
        assert (
            api.call("PATCH", f"{SPECS}/{sid}", {"lifecycleStatus": state})[0] == 200
        )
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


@pytest.mark.xfail(
    strict=True,
    reason=(
        "TEST-CAT-5 (board m-2411): the service-catalog spec collection is NOT "
        "filterable by environment — spec_handlers._list_filters parses only "
        "lifecycleStatus/serviceRole/name/familyName and never passes "
        "environment, although the service-level list_specs supports it and the "
        "requirement says 'filterable on the collections'. Remove this marker "
        "once the handler wires the environment filter (strict xfail will XPASS)."
    ),
)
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
"""Environment-context pre-read pins (board m-2423 / m-2428 / m-2433) for
add-catalog-effective-dates-and-promotion — service-catalog.

The SC spec/rule patch/delete and the ``fulfillmentPatternRef`` link mutation
previously called ``web.authorize_manage()`` WITHOUT an environment context, so
the TM-01 ``has``-guarded dev-only forbid could not fire on them (it would 403
once the policy deploys — a functional break, not just contract drift). This
suite pins the fix, mirroring product-catalog's delivered pre-read
(``test_effective_dates_environments.py``):

- spec / rule patch, delete and the ``fulfillmentPatternRef`` link mutation
  perform a **read-only pre-read** of the stored version's environment and
  attach it to the Cedar context (``extra_context={"environment": ...}`` +
  ``require_environment=True``);
- an **unknown id pre-reads ``"dev"``** so ``authorize`` passes and the
  transactional load 404s (the pre-read never reveals existence);
- an **unauthorized caller is 403 even for an unknown id** (authorize runs
  before the load);
- ``fields=`` is validated **after** the pre-read and **before** the mutation
  (400, nothing stored, no event);
- every ``fulfillmentPattern`` mutation carries the ``"dev"`` context constant
  (m-2433 decision, option (c) — patterns are not environment-scoped).

Driven through the router with the in-memory DSQL (``dsql``), the fake policy
client (``vp``) and the fake hub publisher (``publisher``) — no AWS.

Run: ``uv run pytest services/service-catalog/tests/test_sc_environment_preread.py``
(unique basename — the repo-wide pytest basename-collision guard, board m-0066).
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from galaxy_common.testing import make_api_event
from sc_fakedb import FakeDSQL
from service_catalog_principals import SERVICE_DESIGNER

from service_catalog import router

BASE = "/tmf-api/serviceCatalogManagement/v5"
SPECS = f"{BASE}/serviceSpecification"
RULES = f"{BASE}/decompositionRule"
PATTERNS = f"{BASE}/fulfillmentPattern"
SPEC_TABLE = "service_catalog_spec"
RULE_TABLE = "service_catalog_rule"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _call(
    method: str,
    path: str,
    body: Any = None,
    *,
    query: str = "",
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    return router.handler(
        make_api_event(
            method=method,
            path=path if path.startswith("/") else f"{BASE}/{path}",
            headers=headers,
            body=body,
            query_string=query,
        ),
        None,
    )


def _seed_spec(
    dsql: FakeDSQL,
    *,
    spec_id: str | None = None,
    family_key: str = "family-a",
    version_number: int = 1,
    lifecycle_status: str = "draft",
    environment: str = "dev",
) -> str:
    spec_id = spec_id or str(uuid.uuid4())
    dsql.seed(
        SPEC_TABLE,
        [
            {
                "id": spec_id,
                "family_key": family_key,
                "family_name": "Family A",
                "version_number": version_number,
                "name": "Spec A",
                "description": "desc",
                "service_role": "CFS",
                "lifecycle_status": lifecycle_status,
                "fulfillment_pattern_id": None,
                "row_version": 0,
                "created_at": "2026-12-05T10:00:00+00:00",
                "updated_at": "2026-12-05T10:00:00+00:00",
                "environment": environment,
                "valid_from": None,
                "valid_to": None,
            }
        ],
    )
    return spec_id


def _seed_rule(
    dsql: FakeDSQL,
    *,
    rule_id: str | None = None,
    product_spec_id: str = "ps-1",
    version_number: int = 1,
    lifecycle_status: str = "draft",
    environment: str = "dev",
) -> str:
    rule_id = rule_id or str(uuid.uuid4())
    dsql.seed(
        RULE_TABLE,
        [
            {
                "id": rule_id,
                "product_spec_id": product_spec_id,
                "version_number": version_number,
                "lifecycle_status": lifecycle_status,
                "condition_version": "1",
                "condition": [],
                "row_version": 0,
                "created_at": "2026-12-05T10:00:00+00:00",
                "updated_at": "2026-12-05T10:00:00+00:00",
                "environment": environment,
            }
        ],
    )
    return rule_id


def _environment_of(vp: Any, index: int = 0) -> Any:
    """The ``context.environment`` Cedar value of the ``index``-th VP call."""
    return vp.calls[index]["context"].get("environment")


# ==========================================================================
# Spec patch / delete — the stored version's environment rides the context
# ==========================================================================


def test_spec_patch_attaches_the_stored_environment(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    # A test-environment version (only reachable via promotion) — the patch
    # evaluation must carry that stored environment, not "dev".
    as_caller(SERVICE_DESIGNER)
    spec_id = _seed_spec(dsql, environment="test")
    result = _call("PATCH", f"{SPECS}/{spec_id}", {"description": "x"})
    assert result["statusCode"] == 200, _body(result)
    assert _environment_of(vp) == {"string": "test"}, (
        "spec patch attaches the stored version's environment to the Cedar context"
    )


def test_spec_patch_unknown_id_prereads_dev_then_404(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    # The pre-read of an unknown id reads "dev" (so authorize passes) and the
    # transactional load 404s — the pre-read never reveals existence.
    as_caller(SERVICE_DESIGNER)
    result = _call("PATCH", f"{SPECS}/{uuid.uuid4()}", {"description": "x"})
    assert result["statusCode"] == 404
    assert _environment_of(vp) == {"string": "dev"}, (
        "an unknown id pre-reads the dev constant"
    )


def test_spec_patch_unauthorized_unknown_id_is_403_not_404(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    # authorize runs before the load, so an unauthorized caller gets 403 even
    # for an unknown id (the pre-read reads "dev", authorize denies).
    as_caller(SERVICE_DESIGNER)
    vp.decision = "EXPLICIT_DENY"
    result = _call("PATCH", f"{SPECS}/{uuid.uuid4()}", {"description": "x"})
    assert result["statusCode"] == 403


def test_spec_delete_attaches_the_stored_environment(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    as_caller(SERVICE_DESIGNER)
    spec_id = _seed_spec(dsql, environment="prod", lifecycle_status="draft")
    result = _call("DELETE", f"{SPECS}/{spec_id}")
    assert result["statusCode"] == 204, _body(result)
    assert _environment_of(vp) == {"string": "prod"}, (
        "spec delete attaches the stored version's environment to the Cedar context"
    )


def test_spec_invalid_fields_rejected_after_preread_before_mutation(
    as_caller: Any, dsql: FakeDSQL, vp: Any, publisher: Any
) -> None:
    # Validation order: pre-read → fields= (400) → authorize → load. An invalid
    # fields= is a 400 and the mutation is NOT applied (nothing stored, no event).
    as_caller(SERVICE_DESIGNER)
    spec_id = _seed_spec(dsql, environment="test")
    result = _call(
        "PATCH", f"{SPECS}/{spec_id}", {"description": "x"}, query="fields=bogus"
    )
    assert result["statusCode"] == 400
    row = next(r for r in dsql.tables[SPEC_TABLE] if r["id"] == spec_id)
    assert row["description"] == "desc", "the mutation must not be applied"
    assert publisher.published == [], "no event is published on a rejected patch"


# ==========================================================================
# Rule patch / delete — the same pre-read on the rule version
# ==========================================================================


def test_rule_patch_attaches_the_stored_environment(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    as_caller(SERVICE_DESIGNER)
    rule_id = _seed_rule(dsql, environment="test")
    # An empty merge-patch on a draft rule is a no-op edit (200) — the context
    # is what this test pins, not the edit.
    result = _call("PATCH", f"{RULES}/{rule_id}", {})
    assert result["statusCode"] == 200, _body(result)
    assert _environment_of(vp) == {"string": "test"}, (
        "rule patch attaches the stored version's environment to the Cedar context"
    )


def test_rule_patch_unknown_id_prereads_dev_then_404(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    as_caller(SERVICE_DESIGNER)
    result = _call("PATCH", f"{RULES}/{uuid.uuid4()}", {})
    assert result["statusCode"] == 404
    assert _environment_of(vp) == {"string": "dev"}


def test_rule_delete_attaches_the_stored_environment(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    as_caller(SERVICE_DESIGNER)
    rule_id = _seed_rule(dsql, environment="test", lifecycle_status="draft")
    result = _call("DELETE", f"{RULES}/{rule_id}")
    assert result["statusCode"] == 204, _body(result)
    assert _environment_of(vp) == {"string": "test"}, (
        "rule delete attaches the stored version's environment to the Cedar context"
    )


# ==========================================================================
# The link mutation (fulfillmentPatternRef attach/detach) — the spec's env
# ==========================================================================


def test_pattern_ref_detach_attaches_the_stored_spec_environment(
    as_caller: Any, dsql: FakeDSQL, vp: Any
) -> None:
    # The link mutation authorizes under the SPEC's stored environment (the
    # resource being mutated is the spec version, not the pattern).
    as_caller(SERVICE_DESIGNER)
    spec_id = _seed_spec(dsql, environment="test", lifecycle_status="active")
    result = _call("DELETE", f"{SPECS}/{spec_id}/fulfillmentPatternRef")
    assert result["statusCode"] == 200, _body(result)
    assert _environment_of(vp) == {"string": "test"}, (
        "the fulfillmentPatternRef link mutation carries the spec's environment"
    )


# ==========================================================================
# fulfillmentPattern mutations — the "dev" context constant (m-2433 option c)
# ==========================================================================


def test_pattern_mutations_carry_the_dev_constant(api: Any) -> None:
    from test_api_patterns import SAMPLE, create

    pattern = create(api)  # a spec + a draft pattern over HTTP
    pid = str(pattern["id"])
    # create evaluated with the dev constant.
    assert _environment_of(api.vp, len(api.vp.calls) - 1) == {"string": "dev"}
    # PATCH (a draft content edit) — the dev constant.
    status, _, _ = api.call("PATCH", f"fulfillmentPattern/{pid}", {"description": "x"})
    assert status == 200
    assert _environment_of(api.vp, len(api.vp.calls) - 1) == {"string": "dev"}
    # dryRun — the dev constant.
    status, _, _ = api.call("POST", f"fulfillmentPattern/{pid}/dryRun", SAMPLE)
    assert status == 200
    assert _environment_of(api.vp, len(api.vp.calls) - 1) == {"string": "dev"}
    # DELETE — the dev constant.
    status, _, _ = api.call("DELETE", f"fulfillmentPattern/{pid}")
    assert status == 204
    assert _environment_of(api.vp, len(api.vp.calls) - 1) == {"string": "dev"}

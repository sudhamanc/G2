"""PC-1 pinning regression test — change allow-retired-versions-for-lifecycle-orders.

Spec (product-catalog › **Catalog version references by order items follow the
lifecycle state**, ADDED requirement, D3):

    #### Scenario: A retired version remains readable with its state exposed
    - **GIVEN** a product specification version that has been retired
    - **WHEN** a client reads that version
    - **THEN** the response has status 200, the version returns its full stored
      content unchanged, and it reports `lifecycleStatus` `retired` so that
      order intake can decide whether a reference to it is a lifecycle action
      or a new sale

This is the catalog-side deliverable of the change: **no product-catalog
production code changed or may change** (design.md › Detailed design §2 — the
readable-retired behavior is delivered; the ADDED spec text pins it). A
failure here is a defect report to backend-developer, not a fix in this suite.

Driven through the delivered router with the in-memory DSQL (the delivered
test pattern) — the transitions run through the delivered TMF620 PATCH
lifecycle transition, exactly the mechanism the demo/smoke sequence (LLD §6.4)
and order intake rely on.

The MODIFIED requirement's terminal-state legs are re-pinned alongside (the
runbook's re-run behavior depends on them): a retired version cannot be
reactivated (PATCH → 409, state unchanged) and a content edit on a retired
version stays rejected (immutability).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from galaxy_common.testing import make_api_event
from product_catalog_principals import CATALOG_MANAGER, M2M, PM

from product_catalog import deps, router, seed
from product_catalog.service_catalog_client import ArchetypeView, ModifierView

BASE = "/tmf-api/productCatalogManagement/v5"
COLLECTION = f"{BASE}/productSpecification"

#: The TMF630 identity/content fields a read must return unchanged after
#: retirement (``lifecycleStatus`` and the server-managed timestamps are the
#: only fields allowed to differ from the pre-retirement read).
_CONTENT_FIELDS = ("id", "href", "@type", "name", "description", "familyName")

#: A valid declaration for the registry fake (add-archetype-registry task 6.5).
ARCHETYPE_CODE = "managed-hardware-service"


def _declaration() -> list[dict[str, Any]]:
    return [
        {"modifier": "delivery", "value": "onNet"},
        {"modifier": "install", "value": "self"},
    ]


def _archetype_view() -> ArchetypeView:
    return ArchetypeView(
        code=ARCHETYPE_CODE,
        status="active",
        applicable_modifiers=("delivery", "install"),
        ponr_milestone="Service activated",
    )


def _modifier_views() -> tuple[ModifierView, ...]:
    return (
        ModifierView(
            code="delivery",
            status="active",
            value_type="enumerated",
            allowed_values=("onNet", "offNet", "partner", "external"),
        ),
        ModifierView(
            code="install",
            status="active",
            value_type="enumerated",
            allowed_values=("self", "pro", "takeover", "none"),
        ),
    )


class FakeRegistryClient:
    """Registry fake supplying the views the declaration validation reads."""

    def get_archetype(
        self,
        code: str,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> ArchetypeView | None:
        if code == ARCHETYPE_CODE:
            return _archetype_view()
        return None

    def list_active_modifiers(
        self,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> tuple[ModifierView, ...]:
        return _modifier_views()


@pytest.fixture
def registry() -> FakeRegistryClient:
    client = FakeRegistryClient()
    deps.set_service_catalog_client(client)
    return client


def _item(id_: str) -> str:
    return f"{COLLECTION}/{id_}"


def _body(result: dict[str, Any]) -> Any:
    return json.loads(result["body"]) if result["body"] else None


def _transition(as_caller: Any, spec_id: str, target: str) -> dict[str, Any]:
    """The delivered TMF620 lifecycle transition (PATCH merge-patch)."""
    result: dict[str, Any] = router.handler(
        make_api_event(
            method="PATCH",
            path=_item(spec_id),
            headers={"Content-Type": "application/merge-patch+json"},
            body={"lifecycleStatus": target},
        ),
        None,
    )
    return result


def _read(as_caller: Any, spec_id: str) -> dict[str, Any]:
    result: dict[str, Any] = router.handler(
        make_api_event(method="GET", path=_item(spec_id)), None
    )
    return result


def _content_of(body: dict[str, Any]) -> dict[str, Any]:
    """The stored content of a read body, with the server-managed fields
    removed — the comparison basis for 'full stored content unchanged'."""
    return {
        **{field: body.get(field) for field in _CONTENT_FIELDS},
        "version": body.get("version"),
        "characteristics": body.get("characteristics"),
    }


# ==========================================================================
# PC-1 — a generic spec walked through the delivered lifecycle
# ==========================================================================


def test_pc1__retired_version_remains_readable_with_its_state_exposed(
    as_caller: Any,
    dsql: Any,
    vp: Any,
    publisher: Any,
    moto_table: Any,
    registry: FakeRegistryClient,
) -> None:
    """Scenario: *A retired version remains readable with its state exposed*.

    Walk a spec draft → test → active → retired through the delivered
    transitions, then read it **auth-only** as a different principal: 200,
    the full stored content unchanged, ``lifecycleStatus`` ``retired`` — the
    signal order intake needs to decide lifecycle-vs-new-sale. The read makes
    **no Cedar call** (reads are auth-only, D8)."""
    as_caller(CATALOG_MANAGER)
    created = router.handler(
        make_api_event(
            method="POST",
            path=COLLECTION,
            headers={"Idempotency-Key": "pc1-create"},
            body={
                "name": "PC-1 legacy circuit",
                "familyName": "PC-1 family",
                "description": "retirement readability pin",
                "archetype": ARCHETYPE_CODE,
                "modifiers": _declaration(),
                "characteristics": [
                    {
                        "name": "bandwidthMbps",
                        "valueType": "integer",
                        "required": True,
                        "cardinality": {"min": 1, "max": 1},
                        "constraints": {"minValue": 10, "maxValue": 1000},
                    }
                ],
            },
        ),
        None,
    )
    assert created["statusCode"] == 201, _body(created)
    spec_id = str(_body(created)["id"])

    # The delivered progression (the MODIFIED requirement's valid path).
    for target in ("test", "active"):
        result = _transition(as_caller, spec_id, target)
        assert result["statusCode"] == 200, (
            f"{target} transition failed: {_body(result)}"
        )
        assert _body(result)["lifecycleStatus"] == target

    # The full stored content BEFORE retirement.
    before = _read(as_caller, spec_id)
    assert before["statusCode"] == 200
    before_body = _body(before)
    assert before_body["lifecycleStatus"] == "active"

    # Retire through the delivered transition (active → retired).
    retired = _transition(as_caller, spec_id, "retired")
    assert retired["statusCode"] == 200, _body(retired)
    assert _body(retired)["lifecycleStatus"] == "retired"

    # PC-1 proper: a DIFFERENT authenticated principal reads it, auth-only.
    as_caller(PM)
    calls_before = len(vp.calls)
    after = _read(as_caller, spec_id)
    assert after["statusCode"] == 200, (
        f"a retired version MUST remain readable (200), not 404/403: {_body(after)}"
    )
    after_body = _body(after)
    assert after_body["lifecycleStatus"] == "retired", (
        "the read must expose lifecycleStatus 'retired' so order intake can "
        f"decide lifecycle-vs-new-sale: {after_body!r}"
    )
    assert _content_of(after_body) == _content_of(before_body), (
        "the full stored content must be unchanged after retirement"
    )
    assert len(vp.calls) == calls_before, (
        "reads are auth-only — the retired read must make no Cedar call (D8)"
    )

    # The terminal state (the MODIFIED requirement): reactivation and content
    # edits stay rejected — the demo runbook's re-run (PATCH 409 skipped)
    # depends on retirement being terminal.
    reactivate = _transition(as_caller, spec_id, "active")
    assert reactivate["statusCode"] == 409, (
        f"a retired version cannot be reactivated: {_body(reactivate)}"
    )
    edit = router.handler(
        make_api_event(
            method="PATCH",
            path=_item(spec_id),
            headers={"Content-Type": "application/merge-patch+json"},
            body={"description": "clobbered after retirement"},
        ),
        None,
    )
    assert edit["statusCode"] == 409, (
        f"a retired version's content stays immutable: {_body(edit)}"
    )
    final = _read(as_caller, spec_id)
    assert _body(final)["lifecycleStatus"] == "retired"
    assert _body(final)["description"] == before_body["description"]


# ==========================================================================
# PC-1 — the seeded lifecycle-demo fixture (the demo/smoke's spec)
# ==========================================================================


def test_pc1__seeded_lifecycle_demo_spec_retires_and_stays_readable(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    """The same scenario against the **seeded lifecycle-demo spec** — the
    exact fixture (``ee2ff0aa-fe4d-5c52-a316-25bac14436df``) the CPQ
    ``retired-*`` templates and the product-ordering contract's
    ``retiredNewSalesVersion`` example cite. The ContentSeed lands it
    ``active``; the delivered PATCH retires it (the demo runbook's step 1);
    the read afterwards reports ``retired`` with the seeded content and the
    bandwidthMbps 10–1000 constraints intact (the 'characteristics still
    validated' scenario's constraint shape). The read runs as the machine
    caller — order intake's view of the catalog."""
    seed.seed(dsql)
    spec_id = seed.LIFECYCLE_DEMO_PRODUCT_SPEC_ID
    assert spec_id == "ee2ff0aa-fe4d-5c52-a316-25bac14436df"

    as_caller(CATALOG_MANAGER)
    seeded = _read(as_caller, spec_id)
    assert seeded["statusCode"] == 200
    seeded_body = _body(seeded)
    assert seeded_body["lifecycleStatus"] == "active", (
        "the spec is seeded active — retirement is the demo's transition, "
        "never the seed's"
    )

    retired = _transition(as_caller, spec_id, "retired")
    assert retired["statusCode"] == 200, _body(retired)

    as_caller(M2M)  # the machine caller — order intake reads auth-only
    after = _read(as_caller, spec_id)
    assert after["statusCode"] == 200, _body(after)
    after_body = _body(after)
    assert after_body["lifecycleStatus"] == "retired"
    assert after_body["name"] == "Enterprise DIA circuit (legacy)"
    assert after_body["familyName"] == "Lifecycle Demo DIA"
    assert _content_of(after_body) == {
        **_content_of(seeded_body),
    }, "the seeded content must be unchanged by the retirement"
    bandwidth = next(
        c for c in after_body["characteristics"] if c["name"] == "bandwidthMbps"
    )
    assert bandwidth["constraints"] == {"minValue": 10, "maxValue": 1000}, (
        f"the retired version's constraints stay exposed for validation: {bandwidth!r}"
    )


def test_pc1__retired_demo_spec_re_run_transition_is_409_state_unchanged(
    as_caller: Any, dsql: Any, vp: Any, publisher: Any
) -> None:
    """The demo runbook's re-run behavior (LLD §6.4 step 1): retirement is
    terminal, so a second run finds the spec already ``retired`` — the PATCH
    answers 409 and is skipped; every later leg still works (the read keeps
    answering 200 with the state exposed)."""
    seed.seed(dsql)
    spec_id = seed.LIFECYCLE_DEMO_PRODUCT_SPEC_ID
    as_caller(CATALOG_MANAGER)
    first = _transition(as_caller, spec_id, "retired")
    assert first["statusCode"] == 200, _body(first)

    second = _transition(as_caller, spec_id, "retired")
    assert second["statusCode"] == 409, (
        f"a re-run retirement must be a skipped 409: {_body(second)}"
    )
    body = _body(second)
    assert body.get("code") and body.get("reason"), (
        "the 409 carries a TMF-shaped error body"
    )

    read = _read(as_caller, spec_id)
    assert read["statusCode"] == 200
    assert _body(read)["lifecycleStatus"] == "retired", (
        "the state is unchanged and stays exposed for the later legs"
    )

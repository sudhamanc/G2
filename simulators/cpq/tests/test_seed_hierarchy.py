"""Unit tests for the project-hierarchy CPQ order templates
(add-project-hierarchy-model, task 5.1).

The CPQ simulator carries two demonstration templates for the release-driven
project hierarchy (baseline §0 — the requirement is the platform's behaviour):

- ``tpl-umbrella-order`` — an agreement-path umbrella order carrying the TMF651
  agreement reference only (no parent-order or project reference), multi-site;
- ``tpl-child-order`` — a child order carrying the parent-order, agreement and
  project references and naming a released site (``site-a``).

Both are seeded through the delivered ``SEED_TEMPLATES``/``seed_all`` mechanism
and exposed by the existing template list/get/submit surface.
"""

from __future__ import annotations

from typing import Any

from cpq_simulator import deps, seed

UMBRELLA_TEMPLATE_ID = "tpl-umbrella-order"
CHILD_TEMPLATE_ID = "tpl-child-order"
#: The seeded agreement the hierarchy templates cite (the agreement-path demo
#: agreement: active, contracted quantity 5, period ending 2027-06-30).
AGREEMENT_ID = "agr-1"
#: The demo product specification the agreement-path templates cite (the
#: product-catalog seed, deterministic UUIDv5 id — pinned as a literal here).
PRODUCT_SPEC_ID = "2649e528-4c24-5fdf-a6b7-995c8d204650"
#: The fixed demo project id the child template names (the project-management
#: project is created by the umbrella acceptance; a demo/test points this at
#: the project it created).
PROJECT_ID = "b1c2d3e4-0000-4000-8000-000000000001"
#: The demo customer shared with the agreement-path templates and agreements.
CUSTOMER_ID = "cust-1"
PUBLIC_TARGET = "https://abc123.execute-api.us-east-2.amazonaws.com"


def _order(template_id: str) -> dict[str, Any]:
    template = seed.SEED_TEMPLATES[template_id]
    order = template["productOrder"]
    assert isinstance(order, dict)
    return order


def test_hierarchy_templates_are_in_the_seeded_set() -> None:
    """Both hierarchy templates are seeded data rows in SEED_TEMPLATES (data,
    not code — the delivered template-row mechanism)."""
    assert UMBRELLA_TEMPLATE_ID in seed.SEED_TEMPLATES
    assert CHILD_TEMPLATE_ID in seed.SEED_TEMPLATES


def test_umbrella_template_carries_the_agreement_reference_only() -> None:
    """The umbrella template is an agreement-path order: the TMF651 agreement
    reference only — no parent-order reference and no project reference — and
    it names several sites (multi-site)."""
    assert UMBRELLA_TEMPLATE_ID in seed.SEED_TEMPLATES
    order = _order(UMBRELLA_TEMPLATE_ID)
    assert order["@type"] == "ProductOrder"
    agreement = order["agreementReference"]
    assert agreement["id"] == AGREEMENT_ID
    assert agreement["@type"] == "AgreementRef"
    assert agreement["href"].endswith(f"/agreement/{AGREEMENT_ID}")
    assert "parentOrderReference" not in order
    assert "projectReference" not in order
    assert "orderRelationship" not in order  # not a revision
    places = order["place"]
    assert len(places) >= 2  # multi-site
    assert [place["code"] for place in places] == ["site-a", "site-b", "site-c"]
    assert order["relatedParty"][0]["partyOrPartyRole"]["id"] == CUSTOMER_ID
    item = order["productOrderItem"][0]
    assert item["action"] == "add"
    assert item["product"]["productSpecification"]["id"] == PRODUCT_SPEC_ID
    assert 1 <= item["quantity"] <= 5  # within agr-1's contracted quantity
    assert order["externalId"][0]["id"] == "{{externalId}}"


def test_child_template_carries_all_three_references_and_names_a_released_site() -> (
    None
):
    """The child template carries the parent-order, agreement and project
    references (the parent id is the trigger's ``{{relatedOrderId}}``
    placeholder) and names one site of the umbrella (the released site
    ``site-a``)."""
    assert UMBRELLA_TEMPLATE_ID in seed.SEED_TEMPLATES
    assert CHILD_TEMPLATE_ID in seed.SEED_TEMPLATES
    order = _order(CHILD_TEMPLATE_ID)
    assert order["@type"] == "ProductOrder"
    assert order["agreementReference"]["id"] == AGREEMENT_ID
    assert order["agreementReference"]["@type"] == "AgreementRef"
    assert order["parentOrderReference"] == {
        "@type": "ProductOrderRef",
        "id": "{{relatedOrderId}}",
    }
    assert order["projectReference"] == {
        "@type": "CustomerProjectRef",
        "id": PROJECT_ID,
    }
    assert order["place"] == [
        {
            "@type": "GeographicSite",
            "name": "Site A",
            "code": "site-a",
            "status": "active",
        }
    ]
    # the child's site is one of the umbrella template's sites
    umbrella_codes = {place["code"] for place in _order(UMBRELLA_TEMPLATE_ID)["place"]}
    assert order["place"][0]["code"] in umbrella_codes
    assert order["relatedParty"][0]["partyOrPartyRole"]["id"] == CUSTOMER_ID
    assert "orderRelationship" not in order  # not a revision
    item = order["productOrderItem"][0]
    assert item["action"] == "add"
    assert item["product"]["productSpecification"]["id"] == PRODUCT_SPEC_ID
    assert order["externalId"][0]["id"] == "{{externalId}}"


def test_hierarchy_templates_seed_idempotently_and_are_listed_by_the_surface(
    api: Any,
) -> None:
    """Both templates seed through ``seed_all`` (get-or-create) and are listed
    by the existing template surface (``GET /templates`` /
    ``GET /templates/{id}``)."""
    client, _target, _sqs, _events, _db = api
    store = deps.get_store()

    first = seed.seed_all(store)
    assert first.templates_seeded == len(seed.SEED_TEMPLATES)
    # get-or-create: a re-run re-seeds nothing and never overwrites
    second = seed.seed_all(store)
    assert second.templates_seeded == 0
    assert second.config_created is False

    status, templates, headers = client.call("GET", "/templates")
    assert status == 200
    by_id = {template["id"]: template for template in templates}
    assert {UMBRELLA_TEMPLATE_ID, CHILD_TEMPLATE_ID} <= set(by_id)
    assert headers["x-total-count"] == str(len(seed.SEED_TEMPLATES))
    for template_id in (UMBRELLA_TEMPLATE_ID, CHILD_TEMPLATE_ID):
        assert by_id[template_id]["@type"] == "OrderTemplate"
        assert by_id[template_id]["href"] == f"/_sim/cpq/templates/{template_id}"

    status, umbrella, _headers = client.call(
        "GET", f"/templates/{UMBRELLA_TEMPLATE_ID}"
    )
    assert status == 200
    assert umbrella["productOrder"]["agreementReference"]["id"] == AGREEMENT_ID
    assert "parentOrderReference" not in umbrella["productOrder"]
    assert "projectReference" not in umbrella["productOrder"]

    status, child, _headers = client.call("GET", f"/templates/{CHILD_TEMPLATE_ID}")
    assert status == 200
    assert child["productOrder"]["agreementReference"]["id"] == AGREEMENT_ID
    assert child["productOrder"]["parentOrderReference"]["id"] == "{{relatedOrderId}}"
    assert child["productOrder"]["projectReference"]["id"] == PROJECT_ID

    # the seed control endpoint is likewise idempotent over the template set
    status, result, _headers = client.call("POST", "/seed")
    assert status == 200
    assert result["templatesSeeded"] == 0


def test_umbrella_template_submits_through_the_existing_surface(api: Any) -> None:
    """A submission of the umbrella template records the agreement reference
    only (no parent-order or project reference) and all three sites."""
    client, target, _sqs, _events, _db = api
    status, _payload, _headers = client.call(
        "PUT", "/config", {"targetUrl": PUBLIC_TARGET}
    )
    assert status == 200
    status, record, _headers = client.call(
        "POST",
        "/submissions",
        {"templateId": UMBRELLA_TEMPLATE_ID},
        headers={"Idempotency-Key": "hierarchy-umbrella-1"},
    )
    assert status == 201
    assert record["status"] == "completed"
    assert record["templateId"] == UMBRELLA_TEMPLATE_ID
    request = record["request"]
    assert request["agreementReference"]["id"] == AGREEMENT_ID
    assert "parentOrderReference" not in request
    assert "projectReference" not in request
    assert len(request["place"]) == 3
    assert request["externalId"][0]["id"] == record["externalId"]
    sent = target.calls[0]["body"]
    assert sent["agreementReference"]["id"] == AGREEMENT_ID
    assert "parentOrderReference" not in sent
    assert "projectReference" not in sent


def test_child_template_submits_with_the_three_references(api: Any) -> None:
    """A submission of the child template records all three references — the
    parent-order id is substituted from the trigger's ``relatedOrderId`` — and
    the released site it names."""
    client, target, _sqs, _events, _db = api
    status, _payload, _headers = client.call(
        "PUT", "/config", {"targetUrl": PUBLIC_TARGET}
    )
    assert status == 200
    parent_order_id = "a1b2c3d4-0000-4000-8000-000000000009"
    status, record, _headers = client.call(
        "POST",
        "/submissions",
        {"templateId": CHILD_TEMPLATE_ID, "relatedOrderId": parent_order_id},
        headers={"Idempotency-Key": "hierarchy-child-1"},
    )
    assert status == 201
    assert record["status"] == "completed"
    assert record["templateId"] == CHILD_TEMPLATE_ID
    request = record["request"]
    assert request["agreementReference"]["id"] == AGREEMENT_ID
    assert request["parentOrderReference"] == {
        "@type": "ProductOrderRef",
        "id": parent_order_id,
    }
    assert request["projectReference"]["id"] == PROJECT_ID
    assert request["projectReference"]["@type"] == "CustomerProjectRef"
    assert [place["code"] for place in request["place"]] == ["site-a"]
    sent = target.calls[0]["body"]
    assert sent["agreementReference"]["id"] == AGREEMENT_ID
    assert sent["parentOrderReference"]["id"] == parent_order_id
    assert sent["projectReference"]["id"] == PROJECT_ID
    assert [place["code"] for place in sent["place"]] == ["site-a"]

"""Envelope drift test (task 7.2 of add-event-hub).

Two contracts, one envelope — the **Contracts sync rule** (design ›
Contracts › AsyncAPI): the OpenAPI ``EventEnvelope`` schema (the publish
request body, ``contracts/openapi/event-hub.yaml``) is kept **structurally
identical** to the AsyncAPI ``CloudEventsEnvelope`` schema
(``contracts/asyncapi/event-hub.yaml``); if one changes, both change. This
module proves the rule mechanically:

1. the two envelope schemas (and their ``TmfEventPayload`` sub-schemas) are
   structurally identical once the documentation-only keys (``description``,
   ``$id``) are stripped;
2. ``py-common``'s ``build_envelope`` output validates against the AsyncAPI
   schema for hypothesis-generated envelopes — both order-scoped (carrying
   ``orderid``) and non-order (omitting it), the two examples the contract
   documents.

Run with the contract suite (jsonschema_rs ships with schemathesis)::

    uv run --with schemathesis pytest tests/contract -q
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

ROOT = Path(__file__).resolve().parents[2]

# jsonschema_rs ships with schemathesis (the contract suite's dependency);
# the drift test validates the AsyncAPI schema with it.
pytest.importorskip(
    "jsonschema_rs",
    reason="drift test needs jsonschema_rs: uv run --with schemathesis pytest tests/contract",
)

from jsonschema_rs import Draft202012Validator  # noqa: E402

from galaxy_common.events import EventSpec, build_envelope  # noqa: E402

OPENAPI_PATH = ROOT / "contracts" / "openapi" / "event-hub.yaml"
ASYNCAPI_PATH = ROOT / "contracts" / "asyncapi" / "event-hub.yaml"

#: Documentation-only keys: they carry no structural meaning, so the sync
#: rule compares the schemas with them stripped.
_DOC_KEYS = frozenset({"description", "$id", "$comment", "examples", "example"})


def _load(path: Path) -> dict[str, Any]:
    return yaml.safe_load(path.read_text())


def _strip_docs(node: Any) -> Any:
    """Recursively remove documentation-only keys from a schema tree."""
    if isinstance(node, dict):
        return {
            key: _strip_docs(value)
            for key, value in node.items()
            if key not in _DOC_KEYS
        }
    if isinstance(node, list):
        return [_strip_docs(item) for item in node]
    return node


@pytest.fixture(scope="module")
def openapi_envelope() -> dict[str, Any]:
    doc = _load(OPENAPI_PATH)
    return doc["components"]["schemas"]["EventEnvelope"]


@pytest.fixture(scope="module")
def asyncapi_envelope() -> dict[str, Any]:
    doc = _load(ASYNCAPI_PATH)
    return doc["components"]["schemas"]["CloudEventsEnvelope"]


def test_openapi_and_asyncapi_envelope_schemas_are_structurally_identical(
    openapi_envelope: dict[str, Any], asyncapi_envelope: dict[str, Any]
) -> None:
    """The Contracts sync rule: the OpenAPI ``EventEnvelope`` (publish body)
    and the AsyncAPI ``CloudEventsEnvelope`` (the bus message) are the same
    schema — same required fields, same property constraints, same
    ``TmfEventPayload`` sub-schema. If one changes, both change."""
    assert _strip_docs(openapi_envelope) == _strip_docs(asyncapi_envelope), (
        "the OpenAPI EventEnvelope and the AsyncAPI CloudEventsEnvelope have "
        "drifted — update both contracts together (design › Contracts › "
        "AsyncAPI sync rule)"
    )


def test_tmf_event_payload_subschemas_are_structurally_identical() -> None:
    """The ``data`` sub-schema (``TmfEventPayload``) is part of the envelope
    contract and must not drift either."""
    openapi_doc = _load(OPENAPI_PATH)
    asyncapi_doc = _load(ASYNCAPI_PATH)
    openapi_payload = openapi_doc["components"]["schemas"]["TmfEventPayload"]
    asyncapi_payload = asyncapi_doc["components"]["schemas"]["TmfEventPayload"]
    assert _strip_docs(openapi_payload) == _strip_docs(asyncapi_payload)


def _asyncapi_validator(asyncapi_envelope: dict[str, Any]) -> Draft202012Validator:
    """A validator for the AsyncAPI envelope schema with its ``data``
    ``$ref`` inlined (the on-disk schema keeps the ref; validation needs the
    resolved tree)."""
    doc = _load(ASYNCAPI_PATH)
    schema = copy.deepcopy(asyncapi_envelope)
    schema["properties"]["data"] = copy.deepcopy(
        doc["components"]["schemas"]["TmfEventPayload"]
    )
    return Draft202012Validator(schema)


#: The event types the contract documents as order-scoped (the type-name
#: heuristic: the TMF event name contains ``Order``) and non-order.
_ORDER_EVENT_TYPES = [
    "ProductOrderStateChangeEvent",
    "DemoOrderStateChangeEvent",
    "CancelProductOrderCreateEvent",
]
_NON_ORDER_EVENT_TYPES = [
    "ProductSpecificationLifecycleChangeEvent",
    "CatalogItemChangedEvent",
]

_components = st.sampled_from(
    ["demo", "product-ordering", "product-catalog", "service-ordering"]
)
_event_types = st.sampled_from(_ORDER_EVENT_TYPES + _NON_ORDER_EVENT_TYPES)
_subjects = st.from_regex(r"[a-z][a-z0-9-]{0,30}", fullmatch=True)
_order_ids = st.from_regex(r"po-[a-z0-9]{1,16}", fullmatch=True)
_correlation_ids = st.from_regex(r"corr-[a-z0-9-]{1,24}", fullmatch=True)


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    component=_components,
    event_type=_event_types,
    subject=_subjects,
    order_id=st.none() | _order_ids,
    correlation_id=_correlation_ids,
)
def test_build_envelope_validates_against_the_asyncapi_schema(
    component: str,
    event_type: str,
    subject: str,
    order_id: str | None,
    correlation_id: str,
    asyncapi_envelope: dict[str, Any],
) -> None:
    """``py-common.build_envelope`` output is a valid AsyncAPI
    ``CloudEventsEnvelope`` for every generated envelope — order-scoped
    (``orderid`` present) and non-order (``orderid`` omitted), the two
    documented shapes."""
    spec = EventSpec(
        component=component,
        event_type=event_type,
        subject=subject,
        event={"resource": {"id": subject, "state": "inProgress"}},
        order_id=order_id,
    )
    envelope = build_envelope(spec, correlation_id=correlation_id)

    validator = _asyncapi_validator(asyncapi_envelope)
    errors = list(validator.iter_errors(envelope))
    assert not errors, f"build_envelope output violates the AsyncAPI schema: {errors}"

    # The orderid scope rule the contract documents: present exactly when an
    # order id was supplied (the type-name heuristic decides order scope;
    # JSON Schema cannot express it, so the hub boundary enforces it).
    if order_id is not None:
        assert envelope["orderid"] == order_id
    else:
        assert "orderid" not in envelope
    # And the envelope carries the required correlationid extension.
    assert envelope["correlationid"] == correlation_id
    assert envelope["data"]["correlationId"] == correlation_id
    assert envelope["id"] == envelope["data"]["eventId"]


@given(event_type=st.sampled_from(_ORDER_EVENT_TYPES))
def test_order_scoped_event_types_match_the_type_name_heuristic(
    event_type: str,
) -> None:
    """The hub-boundary order-scope heuristic (design › Publish path rule 4)
    and the contract's documented examples agree: every order-scoped event
    type contains ``Order``, every non-order one does not."""
    for order_type in _ORDER_EVENT_TYPES:
        assert "Order" in order_type
    for non_order in _NON_ORDER_EVENT_TYPES:
        assert "Order" not in non_order
    assert "Order" in event_type
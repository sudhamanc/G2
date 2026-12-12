"""Unit tests for galaxy_common.jsonsafe (BB-DEV-5).

boto3's DynamoDB deserializer (and psycopg for NUMERIC columns) returns
numbers as :class:`decimal.Decimal`, which ``json.dumps`` rejects — the
integration-hub ``/poll`` step 2a 500'd on a stored correlation payload
(test-report §10.16). These tests pin the two complements:

- :func:`galaxy_common.jsonsafe.json_safe` — recursive Decimal → number
  coercion at a read boundary;
- :func:`galaxy_common.jsonsafe.json_default` — the ``json.dumps(default=...)``
  hook the handler factory uses as defense-in-depth.

Every test here fails against the pre-fix behaviour (plain ``json.dumps``
raises ``TypeError`` on a Decimal).
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest

from galaxy_common.handler import TmfResponse, tmf_handler
from galaxy_common.jsonsafe import json_default, json_safe
from galaxy_common.testing import make_api_event


class FakeLambdaContext:
    function_name = "test-func"

    def get_remaining_time_in_millis(self) -> int:
        return 300000


# --------------------------------------------------------------------------
# json_default — the json.dumps(default=...) hook
# --------------------------------------------------------------------------


def test_json_default_converts_integral_decimal_to_int() -> None:
    """An integral Decimal serializes as an int (no trailing ``.0``)."""
    body = json.dumps({"amount": Decimal(100)}, default=json_default)
    assert body == '{"amount": 100}'
    assert json.loads(body)["amount"] == 100


def test_json_default_converts_fractional_decimal_to_float() -> None:
    """A fractional Decimal serializes as a float."""
    body = json.dumps({"amount": Decimal("19.99")}, default=json_default)
    assert json.loads(body)["amount"] == 19.99


def test_json_default_rejects_other_types() -> None:
    """The encoder never silently stringifies an unknown object — anything
    that is not a Decimal still raises TypeError (surfaces as a bug)."""
    with pytest.raises(TypeError):
        json.dumps({"x": object()}, default=json_default)


# --------------------------------------------------------------------------
# json_safe — recursive coercion at a read boundary
# --------------------------------------------------------------------------


def test_json_safe_coerces_nested_decimals() -> None:
    """Decimal → int/float recursively through dicts and lists; everything
    else passes through unchanged."""
    value = {
        "state": "active",
        "amount": Decimal("19.99"),
        "count": Decimal(3),
        "nested": {"items": [Decimal("1.5"), Decimal(2)]},
        "flag": True,
        "text": "x",
        "none": None,
    }
    safe = json_safe(value)
    assert safe == {
        "state": "active",
        "amount": 19.99,
        "count": 3,
        "nested": {"items": [1.5, 2]},
        "flag": True,
        "text": "x",
        "none": None,
    }
    # The coerced payload is JSON-serializable with plain json.dumps, and the
    # numbers are int/float — never Decimal.
    parsed = json.loads(json.dumps(safe))
    assert isinstance(parsed["amount"], float)
    assert isinstance(parsed["count"], int)
    assert isinstance(parsed["nested"]["items"][0], float)
    assert isinstance(parsed["nested"]["items"][1], int)


def test_json_safe_passes_scalars_through() -> None:
    """Non-Decimal scalars (and containers without Decimals) are returned
    unchanged."""
    assert json_safe("text") == "text"
    assert json_safe(7) == 7
    assert json_safe(None) is None
    assert json_safe([1, "a", None]) == [1, "a", None]
    assert json_safe({"a": {"b": 1}}) == {"a": {"b": 1}}


# --------------------------------------------------------------------------
# Handler factory — defense-in-depth: a Decimal body never 500s
# --------------------------------------------------------------------------


def test_handler_serializes_decimal_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A business response carrying Decimal values (e.g. straight from a
    DynamoDB read) serializes cleanly through the handler factory — pre-fix,
    ``json.dumps`` in ``_proxy`` raised TypeError and the handler contained
    it as a TMF-shaped 500 (BB-DEV-5)."""
    monkeypatch.setenv("POWERTOOLS_SERVICE_NAME", "galaxy-jsonsafe-test")

    def business(request: Any) -> TmfResponse:
        return TmfResponse(
            status=200,
            body={
                "status": "confirmed",
                "data": {"amount": Decimal("19.99"), "count": Decimal(3)},
            },
        )

    handler = tmf_handler(business, exempt=True)
    event = make_api_event(method="POST", path="/test")
    response = handler(event, FakeLambdaContext())

    assert response["statusCode"] == 200
    body = json.loads(response["body"])
    assert body["status"] == "confirmed"
    assert body["data"]["amount"] == 19.99
    assert body["data"]["count"] == 3

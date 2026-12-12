"""JSON-safety helpers for values that arrive from DynamoDB / DSQL as Decimal.

boto3's DynamoDB deserializer (and psycopg for NUMERIC columns) returns
numbers as :class:`decimal.Decimal`, which :func:`json.dumps` rejects — the
integration-hub ``/poll`` step 2a 500'd on a stored correlation payload
(BB-DEV-5, test-report §10.16). Two complements, one conversion rule
(**Decimal → int when the value is integral, else float** — integral values
stay exact, no trailing ``.0``):

- :func:`json_safe` — recursive coercion applied at a **read boundary** (a
  store read, a row read), so stored payloads are JSON-safe at the source;
- :func:`json_default` — a ``json.dumps(default=...)`` hook for
  **serialization points** (the handler factory's response serialization),
  as defense-in-depth. Any other non-serializable type still raises
  ``TypeError`` — the encoder never silently stringifies an unknown object.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

__all__ = ["json_default", "json_safe"]


def _decimal_to_number(value: Decimal) -> int | float:
    """Decimal → int when the value is integral (exact), else float."""
    if value.is_finite() and value == value.to_integral_value():
        return int(value)
    return float(value)


def json_default(value: Any) -> Any:
    """The ``json.dumps(default=...)`` hook: Decimal → int/float.

    Any other type raises ``TypeError`` — the encoder never silently
    stringifies an unknown object (a non-serializable value is a bug and
    must surface as one).
    """
    if isinstance(value, Decimal):
        return _decimal_to_number(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def json_safe(value: Any) -> Any:
    """Recursively convert Decimal → int/float through dicts and lists.

    Everything else passes through unchanged — apply at a read boundary so
    every consumer of the value sees JSON-safe numbers.
    """
    if isinstance(value, Decimal):
        return _decimal_to_number(value)
    if isinstance(value, dict):
        return {key: json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [json_safe(item) for item in value]
    return value

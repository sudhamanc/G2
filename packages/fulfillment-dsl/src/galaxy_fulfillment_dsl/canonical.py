"""Canonical JSON and SHA-256 content hash (design › Canonicalization and hash).

``content_sha256`` hashes the validated ``{dslVersion, steps}`` document **only**
(not pattern name/description). Canonical form: defaults materialized
(``dependsOn=[]``, ``ponr=false``), empty/absent optionals omitted, ``steps``
sorted by id, id lists sorted and de-duplicated, durations normalized from total
seconds, integral numbers emitted as integers, object keys sorted, UTF-8 with no
insignificant whitespace (JCS-style). Read-only ``compensatedBy`` is excluded.
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any

from galaxy_fulfillment_dsl.durations import normalize_duration
from galaxy_fulfillment_dsl.models import FulfillmentPattern

__all__ = ["canonical_document", "canonical_json", "content_sha256"]

_DURATION_FIELDS = ("timeout", "jeopardyAfter", "pollInterval", "duration")
_SORTED_LISTS = ("dependsOn", "repeats")


def _number(value: float) -> int | float:
    """Minimal decimal form: ``2.0`` → ``2``; ``1.5`` stays."""
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite number")
        if value.is_integer():
            return int(value)
    return value


def _canonical_step(step: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in step.items() if v is not None and k != "compensatedBy"}
    for key in _DURATION_FIELDS:
        if key in out:
            out[key] = normalize_duration(out[key])
    for key in _SORTED_LISTS:
        if key in out:
            out[key] = sorted(set(out[key]))
    retry = {k: v for k, v in out["retryPolicy"].items() if v is not None}
    retry["initialInterval"] = normalize_duration(retry["initialInterval"])
    retry["maxInterval"] = normalize_duration(retry["maxInterval"])
    retry["backoffCoefficient"] = _number(retry["backoffCoefficient"])
    errors = retry.get("nonRetryableErrors")
    if errors:
        retry["nonRetryableErrors"] = sorted(set(errors))
    else:
        retry.pop("nonRetryableErrors", None)
    out["retryPolicy"] = retry
    if "parameters" in out:
        out["parameters"] = {
            k: _number(v)
            if isinstance(v, (int, float)) and not isinstance(v, bool)
            else v
            for k, v in out["parameters"].items()
        }
    return out


def canonical_document(document: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Return ``(canonical document, sha256 hex)`` for a structurally valid document.

    Raises ``pydantic.ValidationError`` / ``ValueError`` for an invalid one — call
    :func:`galaxy_fulfillment_dsl.validate.validate` first for reportable errors.
    """
    model = FulfillmentPattern.model_validate(document)
    steps = [_canonical_step(s.model_dump(mode="python")) for s in model.steps]
    steps.sort(key=lambda s: str(s["id"]))
    canonical: dict[str, Any] = {"dslVersion": model.dslVersion, "steps": steps}
    return canonical, content_sha256(canonical)


def canonical_json(canonical: dict[str, Any]) -> str:
    """JCS-style serialization of an already canonical document."""
    return json.dumps(
        canonical,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def content_sha256(canonical: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(canonical).encode("utf-8")).hexdigest()

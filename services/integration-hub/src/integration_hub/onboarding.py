"""The onboarding-wizard backend (design §7, D14; task 4.4).

**OpenAPI upload (F-05 guards).** Size cap first — content over **1 MiB**
(the contract's ``maxLength: 1048576``) is ``400`` **before parsing** (an
oversized document must not reach the parser or exhaust Lambda memory).
Parsing runs under an alias-count/nesting-depth guard — a
billion-laughs-style YAML bomb is rejected ``400
InvalidOpenApiDescription``, never expanded (the guard walks the composed
node graph and computes the *expanded* size with memoized alias targets;
``yaml.safe_load`` alone is bomb-vulnerable). The check is "parsable OpenAPI
3.x": the ``openapi`` field matches ``^3\\.`` and a ``paths`` object exists —
no full OpenAPI validation library. Valid documents are stored in the hub's
S3 bucket (``openapi/<systemId>/<version>.<ext>``, version = max+1 assigned
in the same transaction as the ``hub_openapi`` insert) and their metadata
returned (``201``).

**Retrieval is safe-by-construction (F-05):** the stored document is served
only as the upload format's explicit content type (``application/yaml`` /
``application/json`` — **never** ``text/html``) plus
``X-Content-Type-Options: nosniff``, so the untrusted bytes can never render
inline as HTML (stored-XSS closed).

**Test call (F-08 audit).** ``createTestCall`` runs the invoke pipeline
(§3.2 steps 1, 4–10) with the engineer's principal and ``Idempotency-Key``
required; every test call writes an audit record — actor (user sub),
``systemId``, ``operation``, outcome and correlation id — as a structured
log record (``event: hub.testCall``) plus the ``HubTestCall`` metric.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any

import yaml
from aws_lambda_powertools import Metrics
from galaxy_common import TmfApiError, TmfErrorKind, db
from galaxy_common.observability import get_correlation
from pydantic import BaseModel, ConfigDict, Field

from integration_hub import deps, repository
from integration_hub.config import API_BASE_PATH

__all__ = [
    "MAX_CONTENT_BYTES",
    "create_test_call",
    "get_content",
    "get_openapi",
    "list_openapi",
    "upload_openapi",
]

#: The upload size cap (contract › OpenApiDescriptionCreate.content
#: maxLength; F-05 — checked **before** parsing).
MAX_CONTENT_BYTES = 1048576

_test_call_logger = logging.getLogger("integration_hub.test_call")
_test_call_metrics = Metrics()

#: The alias-expansion / depth guards (F-05).
MAX_EXPANDED_NODES = 200_000
MAX_NESTING_DEPTH = 100

_OPENAPI_VERSION_RE = re.compile(r"^3\.")


class OpenApiDescriptionCreate(BaseModel):
    """Contract › OpenApiDescriptionCreate."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    systemId: str = Field(min_length=1)
    format: str
    content: str = Field(min_length=2)


def _invalid_openapi(message: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="InvalidOpenApiDescription",
        message=message,
    )


# --------------------------------------------------------------------------
# F-05 parse guards
# --------------------------------------------------------------------------


def _guard_yaml(content: str) -> Any:
    """Parse YAML under the alias-count/nesting-depth guard (F-05).

    ``yaml.compose`` builds the node graph with aliases **resolved to their
    target node objects** (an alias is a reference, not a copy). The
    *expanded* size is then computed over that DAG with memoized node sizes:
    a billion-laughs document references the same growing nodes many times,
    so the computed expansion explodes exponentially and is rejected before
    ``safe_load`` ever materializes it. Memoization keeps the guard itself
    linear in the document size.
    """
    try:
        root = yaml.compose(content)
    except yaml.YAMLError as exc:
        raise _invalid_openapi(
            f"content is not parsable YAML ({exc.__class__.__name__})"
        ) from exc
    if root is None:
        raise _invalid_openapi("content is empty")

    sizes: dict[int, int] = {}

    def expanded_size(node: Any, depth: int) -> int:
        if depth > MAX_NESTING_DEPTH:
            raise _invalid_openapi("content nesting depth exceeds the guard")
        key = id(node)
        if key in sizes:
            return sizes[key]
        children: list[Any] = []
        if isinstance(node, yaml.nodes.MappingNode):
            children = [item for pair in node.value for item in pair]
        elif isinstance(node, yaml.nodes.SequenceNode):
            children = list(node.value)
        total = 1
        for child in children:
            total += expanded_size(child, depth + 1)
            if total > MAX_EXPANDED_NODES:
                raise _invalid_openapi("content alias expansion exceeds the guard")
        sizes[key] = total
        return total

    expanded_size(root, 0)
    try:
        return yaml.safe_load(content)
    except yaml.YAMLError as exc:
        raise _invalid_openapi(
            f"content is not parsable YAML ({exc.__class__.__name__})"
        ) from exc


def _check_openapi_shape(document: Any) -> None:
    """ "Parsable OpenAPI 3.x": ``openapi`` matches ``^3\\.`` + a ``paths`` object."""
    if not isinstance(document, dict):
        raise _invalid_openapi("content is not an OpenAPI document object")
    version = document.get("openapi")
    if not isinstance(version, str) or not _OPENAPI_VERSION_RE.match(version):
        raise _invalid_openapi("the openapi field must match 3.x")
    if not isinstance(document.get("paths"), dict):
        raise _invalid_openapi("the document must carry a paths object")


def _parse_content(content: str, fmt: str) -> Any:
    """Size cap first (F-05), then the format's guarded parse."""
    if len(content.encode("utf-8")) > MAX_CONTENT_BYTES:
        raise _invalid_openapi("content exceeds the 1 MiB upload cap")
    if fmt == "yaml":
        document = _guard_yaml(content)
    else:
        try:
            document = json.loads(content)
        except json.JSONDecodeError as exc:
            raise _invalid_openapi("content is not parsable JSON") from exc
    _check_openapi_shape(document)
    return document


# --------------------------------------------------------------------------
# Upload / retrieval
# --------------------------------------------------------------------------


def to_openapi_resource(row: dict[str, Any]) -> dict[str, Any]:
    """The TMF630 resource shape (contract › OpenApiDescription)."""
    return {
        "id": row["id"],
        "href": f"{API_BASE_PATH}/openApiDescription/{row['id']}",
        "@type": "OpenApiDescription",
        "systemId": row["system_id"],
        "version": row["version"],
        "format": row["format"],
        "checksum": row["checksum"],
        "sizeBytes": row["size_bytes"],
        "uploadedBy": row["uploaded_by"],
        "createdAt": row["created_at"],
    }


def upload_openapi(payload: dict[str, Any], *, actor: str) -> dict[str, Any]:
    """Upload a system's OpenAPI description (F-05 guards; D14)."""
    try:
        body = OpenApiDescriptionCreate.model_validate(payload)
    except Exception as exc:
        first: dict[str, Any] = (getattr(exc, "errors", lambda: [{}])() or [{}])[0]
        field = ".".join(str(part) for part in first.get("loc", ())) or "body"
        raise _raise_invalid(field, first.get("msg", "invalid value")) from exc
    if body.format not in ("json", "yaml"):
        raise _invalid_openapi("format must be json or yaml")
    # The system must be a live registry entry.
    system = _load_system(body.systemId)
    if system is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="UnknownReference",
            message=f"no live registry entry '{body.systemId}'",
        )
    # Size cap first, then the guarded parse (nothing stored on failure).
    _parse_content(body.content, body.format)

    raw = body.content.encode("utf-8")
    checksum = f"sha256:{hashlib.sha256(raw).hexdigest()}"

    def work(conn: Any) -> int:
        return repository.insert_openapi(
            conn,
            system_id=body.systemId,
            format=body.format,
            s3_key="",  # assigned below once the version is known
            checksum=checksum,
            size_bytes=len(raw),
            uploaded_by=actor,
        )

    # The version is assigned in the same transaction as the metadata insert;
    # the S3 key carries it. A two-step write: the transaction assigns the
    # version and inserts the row, then the object is stored under that key.
    version = db.transaction(work, provider=deps.get_provider())
    s3_key = f"openapi/{body.systemId}/{version}.{body.format}"
    # Rewrite the row's key now that the version is known (same logical step;
    # the UNIQUE(system_id, version) constraint already guards the version).
    _update_s3_key(body.systemId, version, s3_key)
    deps.get_s3_client().put_object(
        Bucket=deps.get_config().openapi_bucket,
        Key=s3_key,
        Body=raw,
        ContentType="application/yaml" if body.format == "yaml" else "application/json",
    )

    def load(conn: Any) -> dict[str, Any] | None:
        return repository.load_openapi_by_system_version(conn, body.systemId, version)

    row = db.transaction(load, provider=deps.get_provider())
    if row is None:  # pragma: no cover
        raise RuntimeError("openapi metadata vanished after insert")
    return to_openapi_resource(row)


def _raise_invalid(field: str, message: str) -> Any:
    raise TmfApiError(
        TmfErrorKind.VALIDATION, reason="InvalidInput", message=f"{field}: {message}"
    )


def _update_s3_key(system_id: str, version: int, s3_key: str) -> None:
    def work(conn: Any) -> None:
        conn.execute(
            "UPDATE hub_openapi SET s3_key = %s WHERE system_id = %s AND version = %s",
            (s3_key, system_id, version),
        )

    db.transaction(work, provider=deps.get_provider())


def _load_system(system_id: str) -> dict[str, Any] | None:
    def work(conn: Any) -> dict[str, Any] | None:
        return repository.load_system(conn, system_id)

    return db.transaction(work, provider=deps.get_provider())


def get_openapi(openapi_id: str) -> dict[str, Any]:
    """Read upload metadata (404 when unknown)."""

    def work(conn: Any) -> dict[str, Any] | None:
        return repository.load_openapi(conn, openapi_id)

    row = db.transaction(work, provider=deps.get_provider())
    if row is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            reason="NotFound",
            message=f"no openApiDescription '{openapi_id}'",
        )
    return to_openapi_resource(row)


def list_openapi(
    *, system_id: str, offset: int = 0, limit: int = 50
) -> tuple[list[dict[str, Any]], int]:
    def work(conn: Any) -> tuple[list[dict[str, Any]], int]:
        rows = repository.list_openapi_descriptions(
            conn, system_id=system_id, offset=offset, limit=limit
        )
        total = repository.count_openapi_descriptions(conn, system_id=system_id)
        return rows, total

    rows, total = db.transaction(work, provider=deps.get_provider())
    return [to_openapi_resource(row) for row in rows], total


#: The explicit content types the stored document may be served as (F-05:
#: never ``text/html``).
_CONTENT_TYPES = {"yaml": "application/yaml", "json": "application/json"}


def get_content(openapi_id: str) -> tuple[bytes, str]:
    """Download the stored document verbatim (F-05 safe-by-construction).

    Returns ``(body, content_type)``; the handler adds
    ``X-Content-Type-Options: nosniff``.
    """

    def work(conn: Any) -> dict[str, Any] | None:
        return repository.load_openapi(conn, openapi_id)

    row = db.transaction(work, provider=deps.get_provider())
    if row is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            reason="NotFound",
            message=f"no openApiDescription '{openapi_id}'",
        )
    response = deps.get_s3_client().get_object(
        Bucket=deps.get_config().openapi_bucket, Key=row["s3_key"]
    )
    body: bytes = response["Body"].read()
    return body, _CONTENT_TYPES[row["format"]]


# --------------------------------------------------------------------------
# Test call (F-08 audit; design §7)
# --------------------------------------------------------------------------


class TestCallRequest(BaseModel):
    """Contract › TestCallRequest."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    systemId: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)


def create_test_call(payload: dict[str, Any], *, actor: str) -> dict[str, Any]:
    """Run an onboarding test call through the identical invoke path (steps
    1, 4–10 — no correlation registration) and report the result envelope.

    **F-08 audit:** every test call writes an audit record — actor (user
    sub), ``systemId``, ``operation``, outcome (result status or error code)
    and correlation id — as a structured log record (``event: hub.testCall``)
    plus the ``HubTestCall`` metric (dimensions: systemId, outcome).
    """
    from integration_hub import invoke

    try:
        body = TestCallRequest.model_validate(payload)
    except Exception as exc:
        first: dict[str, Any] = (getattr(exc, "errors", lambda: [{}])() or [{}])[0]
        field = ".".join(str(part) for part in first.get("loc", ())) or "body"
        raise _raise_invalid(field, first.get("msg", "invalid value")) from exc

    correlation_id = _correlation_or_new()
    request = invoke.InvokeRequestModel(
        systemId=body.systemId,
        operation=body.operation,
        payload=body.payload,
        # CR-03: the forwarded key is unique **per test call** — the
        # correlation id is unique per request, so two different test calls
        # by the same actor are two distinct operations at a deduping target
        # (the fixed per-actor key made a re-test return the first call's
        # stale result). Resubmission idempotency is served by the
        # tmf_handler IdempotencySpec gateway (keyed on the submission's
        # Idempotency-Key header) **before** this runs — the target is still
        # never called twice on a resubmission.
        idempotencyKey=f"test-call:{actor}:{correlation_id}",
        correlationId=correlation_id,
    )
    # The test call runs with the engineer's principal (no hub_caller row);
    # steps 2–3 differ (design §3.2) — the caller row is unused on this path.
    caller = invoke.CallerRow(
        component="test-call",
        client_id=actor,
        mode="http",
        callback_url=None,
        receiver_secret_arn=None,
        function_arn=None,
    )
    try:
        result = invoke.run_invoke(request=request, caller=caller, for_test_call=True)
    except TmfApiError:
        _audit_test_call(
            actor=actor,
            system_id=body.systemId,
            operation=body.operation,
            outcome="error",
        )
        raise
    outcome = result.error.code if result.error else result.status
    _audit_test_call(
        actor=actor, system_id=body.systemId, operation=body.operation, outcome=outcome
    )
    return result.to_envelope()


def _correlation_or_new() -> str:
    from galaxy_common.observability import new_correlation_id

    correlation = get_correlation()
    return correlation.correlation_id if correlation else new_correlation_id()


def _audit_test_call(
    *, actor: str, system_id: str, operation: str, outcome: str
) -> None:
    """The F-08 audit record: structured log + metric (no DSQL row — test
    calls change no registry state)."""
    correlation = get_correlation()
    _test_call_logger.info(
        "hub.testCall",
        extra={
            "event": "hub.testCall",
            "actor": actor,
            "systemId": system_id,
            "operation": operation,
            "outcome": outcome,
            "correlationId": correlation.correlation_id if correlation else None,
        },
    )
    _test_call_metrics.add_metadata(
        "dimensions", {"systemId": system_id, "outcome": outcome}
    )
    _test_call_metrics.add_metric("HubTestCall", "Count", 1)

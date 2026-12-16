"""The 12-step invoke pipeline (design §3.2; task 5.1).

The single path for ``POST /invoke`` (the seam) and the onboarding test
call. Ordered steps:

1. parse + validate (Pydantic; invalid → 400 naming the field);
2. M2M auth + ``hub_caller`` gate (seam; the handler authenticates, the
   pipeline resolves the caller row);
3. idempotency wrap (D5 — the delivered gateway with one custom persistence
   layer whose ``save()`` deletes the record when the stored body is a
   ``failed`` business outcome, so a failure does not consume the key);
4. registry read + operation lookup — unknown → ``200 {failed,
   unknown-system|unknown-operation, retryable: false}`` on the seam / 404
   on the test call (management semantics); **no invoke-path cache** (D6);
4b. path-parameter substitution (ADR-0018) — when the operation declares
   ``pathParams``, each ``{name}`` in its path resolves from the **request
   payload** (pre-request-mapping), URL-encodes (``quote(value, safe="")``)
   and substitutes; a missing/empty value → ``missing-path-param``
   (non-retryable) with **no request sent**; operations without ``pathParams``
   are untouched;
4c. query-parameter substitution (ADR-0025) — when the operation declares
   ``queryParams``, each declared parameter whose payload field is **present
   and non-empty** is appended as ``name=urlEncode(value)`` (the integer
   ``0`` counts as present — ``offset=0`` is appended, the falsy-zero trap,
   SR-TM-2; missing/``null``/empty-string fields are omitted — there is no
   ``missing-query-param`` failure mode); the SSRF guard below validates the
   **fully-built URL**; operations without ``queryParams`` are untouched;
5. active-mapping resolution — a referenced mapping with no active version
   → ``mapping-not-active`` (non-retryable);
6. SSRF guard — validates the **fully-substituted** URL (registered-host
   pinning unchanged); blocked → ``ssrf-blocked`` (non-retryable), **no
   network request**;
7. rate limit — over limit → ``rate-limited`` (retryable); the endpoint is
   never called beyond the limit;
8. request mapping — evaluation error/timeout → ``mapping-error`` /
   ``mapping-timeout`` (retryable); **no partially transformed payload is
   ever sent**;
9. target call — the transport (§3.5) with the entry's timeouts, registry
   credentials fetched inside the call, forwarded ``Idempotency-Key`` +
   ``X-Correlation-Id``, at most one immediate connection retry;
10. response handling — success: response mapping → ``data``,
    ``externalRefPath`` → ``externalRef``; ``sync`` → ``completed``;
    ``callback``/``poll``/``queue`` → step 11. Failure: classify (§3.5);
11. correlation registration (callback/poll/queue, race close — §4.3)
    **before** the invoke response returns, with the **F-06 rule**:
    ``callbackId`` honored **only** when the caller's ``hub_caller`` row has
    ``mode='durable'``; for http-mode callers it is ignored (warning log
    ``callbackId-ignored-http-caller``, never stored, never routed); the
    correlation row's ``mode`` always comes from ``hub_caller`` at invoke
    time;
12. result envelope — ``200 {status, externalRef?, data?, error?}``; the
    idempotency gateway stores it unless it is ``failed`` (§3.3).
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from galaxy_common import TmfApiError, TmfErrorKind, db
from pydantic import BaseModel, ConfigDict, Field

from integration_hub import deps, mappings, repository, ssrf, transports
from integration_hub.correlation import CorrelationStore, RegistrationOutcome
from integration_hub.domain import ConnectorResult, ErrorCode, failed
from integration_hub.ratelimit import TokenBucket

#: ADR-0018: a ``{name}`` placeholder in an operation's path.
_PATH_PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")

__all__ = [
    "InvokeRequestModel",
    "run_invoke",
    "seam_persistence",
]

_logger = logging.getLogger(__name__)


class InvokeRequestModel(BaseModel):
    """Contract › InvokeRequest (the seam wire shape — fixed by the delivered
    consumer-side adapter, ADR-0016)."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    systemId: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)
    idempotencyKey: str = Field(min_length=1)
    correlationId: str = Field(min_length=1)
    callbackId: str | None = Field(default=None, min_length=1)


@dataclass(frozen=True)
class CallerRow:
    """The caller's ``hub_caller`` row (resolved at invoke time — the
    correlation row's mode **always** comes from here, F-06)."""

    component: str
    client_id: str
    mode: str  # durable | http
    callback_url: str | None
    receiver_secret_arn: str | None
    function_arn: str | None


def seam_persistence(*, table_name: str, boto3_client: Any | None = None) -> Any:
    """The D5 wrapper: a persistence layer whose success save **deletes** the
    record when the stored body is a ``failed`` business outcome — a failure
    does not consume the key (the caller's retry re-invokes).

    Built over the delivered DynamoDB persistence layer; ``completed`` /
    ``accepted`` results persist normally (a duplicate returns the original
    result without a second target call). ``boto3_client`` is injectable for
    tests; by default a regional client is built (the region from the env, so
    the layer resolves the same endpoint the hub's other clients do).
    """
    import os

    from aws_lambda_powertools.utilities.idempotency.persistence.dynamodb import (
        DynamoDBPersistenceLayer,
    )

    if boto3_client is None:
        import boto3

        boto3_client = boto3.client(
            "dynamodb", region_name=os.environ.get("AWS_REGION", "us-east-2")
        )

    class _SeamPersistence(DynamoDBPersistenceLayer):
        def save_success(self, data: dict[str, Any], result: dict[str, Any]) -> None:
            body = result.get("body")
            parsed: Any = body
            if isinstance(body, str):
                try:
                    parsed = json.loads(body)
                except json.JSONDecodeError:
                    parsed = None
            if isinstance(parsed, dict) and parsed.get("status") == "failed":
                # D5: a failed business outcome does not consume the key.
                self.delete_record(data=data, exception=_FailedResultReplay())
                return
            super().save_success(data=data, result=result)

    return _SeamPersistence(table_name=table_name, boto3_client=boto3_client)


class _FailedResultReplay(Exception):
    """The marker exception ``delete_record`` receives for a released key."""


def run_invoke(
    *,
    request: InvokeRequestModel,
    caller: CallerRow,
    for_test_call: bool = False,
) -> ConnectorResult:
    """The 12-step pipeline (steps 4–12; steps 1–3 live in the handlers).

    ``for_test_call`` switches the unknown system/operation leg to the
    management semantics (404) — the test call runs the identical path
    otherwise (D14).
    """
    provider = deps.get_provider()

    # -- Step 4: registry read + operation lookup (no cache, D6). ---------
    def load_system(conn: Any) -> dict[str, Any] | None:
        return repository.load_system(conn, request.systemId)

    system = db.transaction(load_system, provider=provider)
    if system is None:
        if for_test_call:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                reason="NotFound",
                message=f"no live registry entry '{request.systemId}'",
            )
        return failed(
            ErrorCode.UNKNOWN_SYSTEM, f"no live registry entry '{request.systemId}'"
        )

    operation = next(
        (
            op
            for op in system.get("operations", [])
            if op.get("name") == request.operation
        ),
        None,
    )
    if operation is None:
        if for_test_call:
            raise TmfApiError(
                TmfErrorKind.NOT_FOUND,
                reason="NotFound",
                message=f"no operation '{request.operation}' on '{request.systemId}'",
            )
        return failed(
            ErrorCode.UNKNOWN_OPERATION,
            f"no operation '{request.operation}' on '{request.systemId}'",
        )

    # -- Step 4b: path-parameter substitution (ADR-0018). Resolve each
    # ``{name}`` placeholder in the operation's path from the **request
    # payload** (pre-request-mapping) via ``operation.pathParams``, URL-encode
    # it (``quote(value, safe="")``) and substitute it — **before** the SSRF
    # guard validates the fully-substituted URL (the target host is always the
    # registry entry's base endpoint). A missing/empty payload value fails the
    # invoke as ``missing-path-param`` (non-retryable) with **no request sent**.
    # Operations without ``pathParams`` keep the verbatim ``base_url + path``.
    operation_path = str(operation.get("path", ""))
    path_params = operation.get("pathParams")
    if path_params:
        substituted_path, missing = _resolve_path_params(
            path=operation_path,
            path_params=path_params,
            payload=request.payload,
        )
        if missing is not None:
            return missing
    else:
        substituted_path = operation_path

    # -- Step 4c: query-parameter substitution (ADR-0025). Append each
    # declared query parameter whose payload field is **present and non-empty**
    # — the integer ``0`` counts as present (``offset=0`` is the first page;
    # the falsy-zero trap, SR-TM-2); only missing/``null``/empty-string fields
    # are omitted, so one operation serves filtered, partially filtered and
    # unfiltered reads (there is no ``missing-query-param`` failure mode).
    # Values are URL-encoded (``quote(value, safe="")``) and the SSRF guard
    # below validates the **fully-built URL** (step 6). Operations without
    # ``queryParams`` keep the verbatim ``base_url + path``.
    query_params = operation.get("queryParams")
    query_string = ""
    if query_params:
        query_string = _build_query_string(
            query_params=query_params, payload=request.payload
        )

    # -- Step 5: active-mapping resolution (no cache, D6). ----------------
    timeout_ms = deps.get_config().mapping_timeout_ms
    try:
        request_mapping = (
            mappings.resolve_active_mapping(operation["requestMapping"])
            if operation.get("requestMapping")
            else None
        )
        response_mapping = (
            mappings.resolve_active_mapping(operation["responseMapping"])
            if operation.get("responseMapping")
            else None
        )
    except mappings.MappingNotActiveError as exc:
        return failed(
            ErrorCode.MAPPING_NOT_ACTIVE,
            f"referenced mapping '{exc.ref}' has no active version",
        )

    # -- Step 6: SSRF guard (no network request when blocked). The guard
    # validates the **fully-substituted** URL (ADR-0018) including the
    # query string built in step 4c (ADR-0025): registered-host pinning is
    # unchanged, so a substituted or query value can never redirect the call
    # or inject a parameter.
    base_url = str(system["base_url"])
    target_url = base_url.rstrip("/") + substituted_path + query_string
    try:
        ssrf.validate_url(
            target_url,
            registered_host=ssrf.parse_url(base_url).host,
            resolver=deps.get_resolver(),
        )
    except ssrf.SsrfBlockedError as exc:
        return failed(ErrorCode.SSRF_BLOCKED, exc.reason)

    # -- Step 7: rate limit (the endpoint is never called beyond it). -----
    rate_limit = system.get("rate_limit") or {}
    bucket = TokenBucket(table=deps.get_rate_limit_table())
    allowed = bucket.try_acquire(
        system_id=request.systemId,
        requests_per_second=float(rate_limit.get("requestsPerSecond", 10)),
        burst=int(rate_limit.get("burst", 20)),
    )
    if not allowed:
        return failed(
            ErrorCode.RATE_LIMITED,
            f"system '{request.systemId}' is over its rate limit",
        )

    # -- Step 8: request mapping (built in memory; sent only on success). -
    try:
        mapped_payload = mappings.evaluate_optional(
            request_mapping["expression"] if request_mapping else None,
            request.payload,
            timeout_ms=timeout_ms,
        )
    except mappings.MappingTimeoutError as exc:
        return failed(ErrorCode.MAPPING_TIMEOUT, str(exc))
    except mappings.MappingEvaluationError as exc:
        return failed(ErrorCode.MAPPING_ERROR, str(exc))

    # -- Step 9: the target call (the transport). --------------------------
    timeouts = system.get("timeouts") or {}
    body_bytes = (
        json.dumps(mapped_payload).encode("utf-8")
        if mapped_payload is not None
        else None
    )
    transport_request = transports.TransportRequest(
        system_id=request.systemId,
        operation=request.operation,
        method=str(operation.get("method", "POST")),
        url=target_url,
        headers={"Content-Type": "application/json"},
        body=body_bytes,
        connect_timeout_s=float(timeouts.get("connectMs", 3000)) / 1000.0,
        read_timeout_s=float(timeouts.get("readMs", 15000)) / 1000.0,
        auth=system.get("auth") or {},
        idempotency_key=request.idempotencyKey,
        correlation_id=request.correlationId,
    )
    # Transport selection is data (design §3.5): ``operation.transport``
    # picks the implementation through the documented plug-in seam
    # (CR-06 — the helper was dead in the shipped path until now).
    transport: transports.Transport = transports.select_transport(
        operation, queue_config=system.get("queue")
    )
    outcome = transport.execute(transport_request)
    if outcome.status == "failed":
        _log_target_failure(request, outcome)
        return ConnectorResult(status="failed", error=outcome.error)

    # -- Step 10: response handling. ---------------------------------------
    external_ref: str | None = outcome.external_ref
    data: Any = outcome.body
    if outcome.status == "completed" and response_mapping is not None:
        try:
            data = mappings.evaluate_expression(
                response_mapping["expression"], outcome.body, timeout_ms=timeout_ms
            )
        except mappings.MappingTimeoutError as exc:
            return failed(ErrorCode.MAPPING_TIMEOUT, str(exc))
        except mappings.MappingEvaluationError as exc:
            return failed(ErrorCode.MAPPING_ERROR, str(exc))
    if (
        operation.get("externalRefPath")
        and external_ref is None
        and outcome.body is not None
    ):
        try:
            extracted = mappings.evaluate_expression(
                str(operation["externalRefPath"]), outcome.body, timeout_ms=timeout_ms
            )
            if extracted is not None:
                external_ref = str(extracted)
        except (mappings.MappingTimeoutError, mappings.MappingEvaluationError):
            # The ref extraction failing is a mapping failure, not a silent
            # pass: classify retryable (the caller's retry re-invokes).
            return failed(ErrorCode.MAPPING_ERROR, "external ref extraction failed")

    completion = operation.get("completion", "sync")
    if completion == "sync":
        return ConnectorResult(
            status="completed", externalRef=external_ref, data=_as_dict(data)
        )

    # -- Step 11: correlation registration (race close, §4.3) + F-06. -----
    # The test call runs steps 1, 4–10 only (design §3.2): no correlation
    # registration — it reports the target's response, it does not start work.
    if for_test_call:
        return ConnectorResult(status="accepted", externalRef=external_ref)
    if external_ref is None:
        return failed(
            ErrorCode.MAPPING_ERROR,
            "the target returned no external reference",
        )
    # F-06: callbackId honored only for durable-mode callers.
    callback_id = request.callbackId
    if callback_id is not None and caller.mode != "durable":
        _logger.warning(
            "callbackId-ignored-http-caller",
            extra={
                "systemId": request.systemId,
                "caller": caller.component,
            },
        )
        callback_id = None

    store = CorrelationStore(
        table=deps.get_correlation_table(),
        ttl_days=deps.get_config().correlation_ttl_days,
    )
    registration, row = store.register_pending(
        system_id=request.systemId,
        external_ref=external_ref,
        caller=caller.component,
        mode=caller.mode,
        operation=request.operation,
        callback_id=callback_id,
    )
    if registration == RegistrationOutcome.DUPLICATE:
        return failed(
            ErrorCode.DUPLICATE_EXTERNAL_REF,
            f"external ref '{external_ref}' is already registered",
        )
    if registration == RegistrationOutcome.ADOPT_AUDIT and row is not None:
        # A late callback already stored the completion: adopt it — route it
        # to the caller now and move the row to completed (§4.3).
        store.adopt_audit(
            system_id=request.systemId,
            external_ref=external_ref,
            caller=caller.component,
            mode=caller.mode,
            callback_id=callback_id,
        )
        # m-1269: route the row adopt_audit just wrote, NOT the stale
        # register_pending snapshot. The audit-only row the late callback
        # stored carries no callbackId (and no confirmationId — adopt_audit
        # generates one); routing it made route_completion see a durable-mode
        # row with callbackId=None and return False, so the caller's durable
        # wait never completed. The inline-callback stub delivers before its
        # 202, so ADOPT_AUDIT is the normal path for stub-routed durable
        # invokes — this stalled every such item. Re-reading picks up the
        # callbackId + confirmationId route_completion needs.
        current = store.get(system_id=request.systemId, external_ref=external_ref)
        routed_row = (
            current
            if current is not None
            else {
                **row,
                "caller": caller.component,
                "mode": caller.mode,
                "callbackId": callback_id,
            }
        )
        from integration_hub import delivery

        delivery.route_completion(
            system_id=request.systemId,
            external_ref=external_ref,
            row=routed_row,
        )
    # Step 12: the result envelope.
    return ConnectorResult(status="accepted", externalRef=external_ref)


def _build_query_string(
    *, query_params: dict[str, Any], payload: dict[str, Any]
) -> str:
    """ADR-0025 query-parameter substitution (a pure string operation on data).

    For each declared ``name -> payload field`` mapping, appends
    ``name=urlEncode(payload[field])`` when the payload field is **present and
    non-empty**:

    - the **integer ``0`` counts as present** — ``offset=0`` is the first page
      and IS appended (the falsy-zero trap, SR-TM-2);
    - only **missing, ``null`` or empty-string** fields are omitted (and a
      non-scalar — dict/list — cannot form a query value; it is omitted too —
      there is no ``missing-query-param`` failure mode, ADR-0025 item 3);
    - values are URL-encoded (``quote(value, safe="")``), so a value can never
      inject a parameter (``&``/``=`` are percent-encoded) or break out of the
      query string;
    - booleans are omitted (not a pinned query-value class; ``isinstance(True,
      int)`` would otherwise sneak them in as ``1``/``0``).

    Names are sorted for a deterministic query string. The caller appends the
    result to the target URL **before** the SSRF guard validates it.
    """
    parts: list[str] = []
    for name in sorted(query_params):
        field = query_params[name]
        if not isinstance(field, str) or not field:
            # Save-time validation rejects this shape; omit defensively.
            continue
        value = payload.get(field)
        if value is None:
            continue
        if isinstance(value, str):
            if value == "":
                continue
            encoded = quote(value, safe="")
        elif isinstance(value, bool):
            continue
        elif isinstance(value, int | float):
            # The falsy-zero pin: 0 and 0.0 are present values.
            encoded = quote(str(value), safe="")
        else:
            continue  # dict/list — cannot form a query value; omitted.
        parts.append(f"{name}={encoded}")
    return ("?" + "&".join(parts)) if parts else ""


def _resolve_path_params(
    *,
    path: str,
    path_params: dict[str, Any],
    payload: dict[str, Any],
) -> tuple[str, ConnectorResult | None]:
    """ADR-0018 path-parameter substitution (a pure string operation on data).

    Resolves each ``{name}`` placeholder in ``path`` to
    ``payload[pathParams[name]]``, stringifies and URL-encodes it
    (``quote(value, safe="")`` — so ``/ ? # : @ [ ] %`` and control chars are
    all percent-encoded and a value can never break out of its path segment or
    redirect the call to another host) and substitutes it.

    Returns ``(substituted_path, None)`` on success, or ``(path, failed_result)``
    when a placeholder's payload value is missing, empty (``""``/``null``) or
    not a scalar that can form a path segment — the caller fails the invoke
    with ``missing-path-param`` and sends **no request** (the first element is
    unused on the failure path; it is the unmodified ``path`` so the return
    type stays ``str`` for the caller).
    """
    substituted = path
    for name in _PATH_PLACEHOLDER_RE.findall(path):
        field = path_params.get(name)
        if not isinstance(field, str) or not field:
            # Save-time validation rejects this shape; fail closed at runtime.
            return path, failed(
                ErrorCode.MISSING_PATH_PARAM,
                f"path parameter '{name}' has no usable payload field mapping",
            )
        value = payload.get(field)
        if isinstance(value, str):
            if value == "":
                return path, failed(
                    ErrorCode.MISSING_PATH_PARAM,
                    f"path parameter '{name}' has no value in payload field '{field}'",
                )
            encoded = quote(value, safe="")
        elif isinstance(value, bool) or not isinstance(value, (int, float)):
            # null / missing / a non-scalar (dict, list) cannot form a path
            # segment — fail closed (never a silent pass).
            return path, failed(
                ErrorCode.MISSING_PATH_PARAM,
                f"path parameter '{name}' has no value in payload field '{field}'",
            )
        else:
            encoded = quote(str(value), safe="")
        substituted = substituted.replace("{" + name + "}", encoded)
    return substituted, None


def _log_target_failure(
    request: InvokeRequestModel, outcome: transports.TransportOutcome
) -> None:
    """threat-model-2: log the target's HTTP status **distinctly** on failure so
    a credential-misconfig 401/403 (classified ``target-4xx``, which otherwise
    looks like client-error traffic) is alertable to an operator. The target's
    response body is never logged (the hub's logging rules); a structured
    ``ConnectorError`` field is out of scope (ADR-0016 wire shape)."""
    extra: dict[str, Any] = {
        "systemId": request.systemId,
        "operation": request.operation,
        "errorCode": outcome.error.code if outcome.error else None,
    }
    if outcome.http_status is not None:
        extra["targetHttpStatus"] = outcome.http_status
    _logger.warning("target-call-failed", extra=extra)


def _as_dict(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return value
    if value is None:
        return None
    return {"value": value}

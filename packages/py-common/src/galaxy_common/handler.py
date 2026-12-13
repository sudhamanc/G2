"""Handler factory: wires the library's areas into a thin Lambda handler.

``tmf_handler`` wraps a thin business function into an API Gateway (HTTP API
v2) Lambda handler and guarantees, as library-level invariants:

1. the event is parsed (failure → generic 400 ``InvalidInput``);
2. a correlation id is resolved from ``X-Correlation-Id`` (validated, TM-02) or
   generated, active for the whole request, echoed on the response, and carried
   on every log record;
3. **authentication is required-by-default (TM-02):** the factory raises at
   *handler construction* when neither ``auth=AuthConfig(...)`` (protected
   handler) nor ``exempt=True`` (deliberately public, code-reviewed against
   §8.6) is supplied, so a handler can never silently become an anonymous
   endpoint. With ``auth`` set, the bearer token is verified after parsing and
   before the core (and before the idempotency gateway), so the 401 log
   carries the request's correlation id and the verified principal reaches the
   idempotency gateway and the policy helper;
4. when an :class:`~galaxy_common.idempotency.IdempotencySpec` is given, the
   command is wrapped for idempotency (principal-scoped key, task 7.2);
5. the business call maps ``TmfApiError`` to a TMF error response and **contains
   every other exception as a TMF-shaped 500** with no internal detail (RC-02),
   logging full detail with the correlation id;
6. the correlation id is always overwritten on the response (so replays carry
   the *current* request's id) under the lower-cased ``x-correlation-id`` key
   (one casing convention for every response header key — ICA-14) and
   ``content-type: application/json`` is set.

Only method and path are ever logged — never the body or headers (I-8).
"""

from __future__ import annotations

import base64
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs

from galaxy_common.auth import AuthConfig, authenticate, use_caller
from galaxy_common.idempotency import IdempotencyGateway, IdempotencySpec
from galaxy_common.invocation import use_lambda_context
from galaxy_common.jsonsafe import json_default
from galaxy_common.observability import (
    new_correlation_id,
    resolve_correlation_id,
    setup_observability,
    use_correlation,
)
from galaxy_common.tmf import (
    TmfApiError,
    TmfError,
    TmfResource,
    map_exception,
    tmf_error_response,
)

__all__ = ["TmfRequest", "TmfResponse", "parse_request", "tmf_handler"]


@dataclass(frozen=True)
class TmfRequest:
    """The parsed HTTP API v2 request handed to the business function."""

    method: str
    path: str
    headers: dict[str, str]  # lower-cased keys
    # First value per key (review-code-8): repeated query parameters collapse to
    # the first. TMF ``fields=`` selection / multi-value params will need a
    # ``dict[str, list[str]]`` here when a consumer requires it.
    query: dict[str, str]
    json: dict[str, Any] | None  # parsed body; None when absent
    raw_body: str | None


@dataclass(frozen=True)
class TmfResponse:
    """The business function's response; serialized by the factory."""

    status: int = 200
    body: Any = None  # dict / TmfResource — serialized by the factory
    headers: dict[str, str] = field(default_factory=dict)


class _ParseError(Exception):
    """Raised when the inbound event cannot be parsed (→ generic 400)."""


def parse_request(event: dict[str, Any]) -> TmfRequest:
    """Parse an API Gateway HTTP API v2.0 event into a :class:`TmfRequest`.

    Raises :class:`_ParseError` on a malformed event or a body that is not a
    JSON object; the factory maps that to a generic 400 ``InvalidInput``.
    """
    if not isinstance(event, dict):
        raise _ParseError("event must be an object")
    request_context = event.get("requestContext")
    http = (request_context or {}).get("http") or {}
    method = str(http.get("method", ""))
    path = str(http.get("path", ""))

    raw_headers = event.get("headers") or {}
    if not isinstance(raw_headers, dict):
        raise _ParseError("headers must be an object")
    headers = {str(key).lower(): str(value) for key, value in raw_headers.items()}

    raw_body = event.get("body")
    if event.get("isBase64Encoded") and isinstance(raw_body, str):
        try:
            raw_body = base64.b64decode(raw_body).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise _ParseError("body is not valid base64") from exc

    # keep_blank_values=True so a present-but-empty parameter (``?status=``)
    # is kept as "" rather than dropped — handlers validate enum / date-time
    # params and must see an empty value (a schema violation) instead of
    # mistaking it for an absent parameter (build-1 / D-2). Repeated query
    # parameters still collapse to the first value (review-code-8).
    query = {
        key: values[0]
        for key, values in parse_qs(
            event.get("rawQueryString") or "", keep_blank_values=True
        ).items()
    }

    json_body: dict[str, Any] | None = None
    if raw_body:
        try:
            parsed = json.loads(raw_body)
        except json.JSONDecodeError as exc:
            raise _ParseError("body is not valid JSON") from exc
        if not isinstance(parsed, dict):
            raise _ParseError("body must be a JSON object")
        json_body = parsed

    return TmfRequest(
        method=method,
        path=path,
        headers=headers,
        query=query,
        json=json_body,
        raw_body=raw_body,
    )


def _proxy(status: int, body: Any, headers: dict[str, str]) -> dict[str, Any]:
    """Build an API Gateway proxy-response dict (body serialized to JSON).

    ``default=json_default`` is defense-in-depth for Decimal values (DynamoDB
    reads / DSQL NUMERIC columns — BB-DEV-5): they serialize as numbers
    instead of raising ``TypeError`` into a contained 500. Any other
    non-serializable type still raises (a bug must surface).
    """
    body_dict = body.to_tmf_dict() if isinstance(body, TmfResource) else body
    body_str = (
        json.dumps(body_dict, default=json_default) if body_dict is not None else ""
    )
    return {"statusCode": status, "body": body_str, "headers": dict(headers)}


def _tmf_error_body(
    code: str, reason: str, message: str | None = None
) -> dict[str, Any]:
    return TmfError(code=code, reason=reason, message=message).to_tmf_dict()


def tmf_handler(
    fn: Callable[[TmfRequest], TmfResponse],
    *,
    idempotency: IdempotencySpec | None = None,
    handler_name: str | None = None,
    auth: AuthConfig | None = None,
    exempt: bool = False,
) -> Callable[[dict[str, Any], Any], dict[str, Any]]:
    """Wrap a thin business function into an API Gateway (HTTP API v2) handler.

    ``fn`` takes a :class:`TmfRequest` and returns a :class:`TmfResponse` (or
    raises ``TmfApiError``). The returned handler takes ``(event, context)`` and
    returns the API Gateway proxy dict. When ``idempotency`` is given, the
    command is wrapped for idempotent execution (task 7.2).

    **Authentication is required-by-default (TM-02).** Supply exactly one
    explicit auth decision:

    - ``auth=AuthConfig(...)`` — the handler verifies the bearer token
      (:func:`galaxy_common.auth.authenticate`) after parsing and before the
      core, so a 401 carries the request's correlation id and the verified
      principal reaches the idempotency gateway;
    - ``exempt=True`` — a deliberately public handler, code-reviewed against
      §8.6 ("every API is authenticated"). Reserved for convention demos and
      future reviewed public endpoints; the health probe never uses
      ``tmf_handler`` and needs no marker.

    Supplying neither (or both) raises :class:`ValueError` **at handler
    construction** — a handler can never silently become an anonymous
    endpoint.
    """
    if auth is not None and exempt:
        raise ValueError(
            "tmf_handler: supply either auth=AuthConfig(...) or exempt=True, "
            "not both (TM-02)"
        )
    if auth is None and not exempt:
        raise ValueError(
            "tmf_handler: an explicit auth decision is required (TM-02) — pass "
            "auth=AuthConfig(...) for a protected handler or exempt=True for a "
            "deliberately public one (code-reviewed against §8.6)"
        )

    name = handler_name or fn.__name__
    observability = setup_observability()
    logger = observability.logger
    metrics = observability.metrics

    # The core the idempotency gateway wraps: business call + serialization.
    # It receives the already-parsed request (the handler parses the event once
    # and passes it through — review-code-3). **Every exception propagates** —
    # including ``TmfApiError`` (ICA-03): converting it into a normal return
    # here would make ``@idempotent`` persist the 4xx/5xx response as a
    # COMPLETE record for 24 h, so a transient fail-closed 503 (or a 400 the
    # client fixes and resubmits) would poison the Idempotency-Key and the
    # command could never execute with it. The outer handler catches
    # ``TmfApiError`` from ``gateway.execute`` and maps it to the TMF error
    # response, and Powertools deletes the IN_PROGRESS record on any
    # exception, so the key is not consumed and the client can retry.
    def _execute(request: TmfRequest) -> dict[str, Any]:
        response = fn(request)
        return _proxy(response.status, response.body, dict(response.headers))

    gateway = (
        IdempotencyGateway(name, idempotency, _execute)
        if idempotency is not None
        else None
    )

    def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
        # Correlation is resolved first (defensively) so every response — including
        # a parse-failure 400 — carries the current request's X-Correlation-Id.
        raw_headers = event.get("headers") if isinstance(event, dict) else None
        lowered = (
            {str(k).lower(): str(v) for k, v in raw_headers.items()}
            if isinstance(raw_headers, dict)
            else {}
        )
        correlation_id = resolve_correlation_id(lowered) or new_correlation_id()

        # use_caller(None): the verified caller never leaks across invocations
        # in a warm environment (authenticate() sets it inside this scope).
        # use_lambda_context: the invocation context is invocation-scoped
        # state (test-1) — the idempotency gateway reads it when a seam calls
        # it without the context, so in-progress records carry the
        # invocation's deadline.
        with (
            use_correlation(correlation_id),
            use_caller(None),
            use_lambda_context(context),
        ):
            metrics.add_metric("HandlerInvocation", "Count", 1)
            try:
                request = parse_request(event)
            except _ParseError:
                # S-4: parse failures are answered generically — no detail.
                logger.error("request parse failed")
                return _shape(
                    _proxy(400, _tmf_error_body("400", "InvalidInput"), {}),
                    correlation_id,
                )

            # TM-02: authenticate after parsing and before the core (and
            # before the idempotency gateway), so the 401 log carries the
            # request's correlation id and the verified principal reaches the
            # gateway. The token value is never logged.
            if auth is not None:
                try:
                    authenticate(event, auth)
                except TmfApiError as exc:
                    logger.warning(
                        "authentication failed", extra={"reason": exc.reason}
                    )
                    status, body = tmf_error_response(exc)
                    return _shape(_proxy(status, body, {}), correlation_id)

            # I-8: log method + path only — never the body or headers.
            logger.info(
                "request received",
                extra={"method": request.method, "path": request.path},
            )

            try:
                if gateway is not None:
                    proxy = gateway.execute(event, context, request)
                else:
                    proxy = _execute(request)
            except TmfApiError as exc:
                status, body = tmf_error_response(exc)
                proxy = _proxy(status, body, {})
            except Exception as exc:
                # Downstream failures the library recognises (OCC exhaustion,
                # unique-violation backstop, validation, downstream timeout) are
                # mapped to their TMF status via tmf.map_exception; anything
                # else is an *unexpected* failure contained as a TMF-shaped 500
                # with no internal detail (RC-02), logged with the correlation id.
                mapped = map_exception(exc)
                if mapped is not None:
                    logger.warning(
                        "downstream failure mapped to a TMF error",
                        extra={"error_type": type(exc).__name__},
                    )
                    status, body = tmf_error_response(mapped)
                    proxy = _proxy(status, body, {})
                else:
                    logger.error("unhandled exception", exc_info=exc)
                    proxy = _proxy(
                        500,
                        _tmf_error_body(
                            "500", "InternalServerError", "Internal service error"
                        ),
                        {},
                    )
            return _shape(proxy, correlation_id)

    return handler


def _shape(proxy: dict[str, Any], correlation_id: str) -> dict[str, Any]:
    """Step 5: always overwrite the correlation header and set content-type.

    **One casing convention (ICA-14):** every response header key is
    lower-cased — business-supplied keys *and* the factory's canonical
    ``x-correlation-id`` / ``content-type``. HTTP header names are
    case-insensitive (and API Gateway v2 normalises them), so this is
    wire-equivalent; the dict simply stops mixing conventions. Any
    case-insensitive ``x-correlation-id`` duplicate from the business code is
    dropped, so the factory's canonical value cannot produce two entries for
    one logical header (review-code-7).
    """
    headers = {
        str(key).lower(): value for key, value in (proxy.get("headers") or {}).items()
    }
    headers.pop("x-correlation-id", None)  # the factory's canonical value wins
    headers["content-type"] = "application/json"
    headers["x-correlation-id"] = correlation_id
    return {**proxy, "headers": headers}

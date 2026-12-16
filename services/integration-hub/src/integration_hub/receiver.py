"""The callback receiver pipeline (design §4.2; task 5.3).

``POST /callbacks/{systemId}`` — ordered:

1. **System lookup** — ``hub_system`` by ``systemId`` (``deleted_at IS
   NULL``); unknown/deleted → ``404 NotFound``, not processed;
2. **Authentication** — per the entry's ``callback`` config:
   - ``hmac-sha256``: fetch the registry callback secret, HMAC-SHA256 over
     ``"<X-Galaxy-Timestamp>.<raw body>"``, ``hmac.compare_digest``; reject
     missing/malformed headers, mismatch and ``|now - timestamp| > 300 s`` →
     ``401 InvalidSignature`` logged with the correlation id, **no state
     change**;
   - ``oauth-bearer``: verify the bearer against ``callback.tokenUrl`` —
     **pinned to the entry's registered host and fetched through the SSRF
     guard** (F-04). **No JWT/user-token fallback path exists** (TM-IH-03);
3. **Operation match + external ref extraction** — evaluate each
   ``callback``-mode operation's ``externalRefPath`` (declaration order); the
   first non-null extraction wins. None → ``400 MissingExternalRef``;
4. **Response-mapping validation** — evaluate the matched operation's
   ``responseMapping`` (active version); failure → ``400
   InvalidCallbackPayload``, wait not resolved, rejection recorded;
5. **Correlate + complete** — the §4.1 state machine: matched ``pending`` →
   conditional completion → ``200 {result: completed}``; ``completed`` →
   ``200 {result: duplicate}`` no-op; missing → ``PutItem audit-only`` →
   ``202 {result: stored-for-audit}``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from typing import Any

from galaxy_common import TmfApiError, TmfErrorKind, db
from pydantic import BaseModel, ConfigDict

from integration_hub import deps, mappings, repository, ssrf
from integration_hub.correlation import CompletionOutcome, CorrelationStore
from integration_hub.ssrf import PinnedHttpClient

__all__ = ["REPLAY_WINDOW_S", "receive_callback", "verify_inbound"]

_logger = logging.getLogger(__name__)

#: The replay window (5 minutes — the contract's pinned rule).
REPLAY_WINDOW_S = 300


class CallbackResult(BaseModel):
    """The receiver's outcome (contract › CallbackResponse)."""

    model_config = ConfigDict(populate_by_name=True)

    status: int
    result: str


def _lowered(headers: dict[str, str]) -> dict[str, str]:
    """Header keys are case-insensitive; ``parse_request`` lower-cases them,
    but the receiver normalizes defensively (direct callers included)."""
    return {str(key).lower(): value for key, value in headers.items()}


def verify_inbound(
    *, entry: dict[str, Any], headers: dict[str, str], raw_body: str
) -> None:
    """The **shared** per-entry inbound verification (add-appointment-flowback,
    design › LLD Entry 1 step 3; threat-model S-1/S-5/T-1) — one
    implementation, two routes (the callback receiver and the notifications
    ingress), no second auth implementation.

    Dispatches on the entry's ``callback.verification`` config:

    - ``hmac-sha256``: HMAC-SHA256 over the canonical string
      ``"<X-Galaxy-Timestamp>.<raw body>"``, constant-time compare, 5-minute
      absolute replay window;
    - ``oauth-bearer``: bearer verification pinned to the entry's registered
      host through the SSRF guard (F-04).

    Raises the delivered ``401`` TMF errors on any rejection (missing/
    malformed headers, mismatch, stale timestamp, invalid bearer)."""
    verification = (entry.get("callback") or {}).get("verification")
    if verification == "hmac-sha256":
        _verify_hmac(entry=entry, headers=headers, raw_body=raw_body)
    elif verification == "oauth-bearer":
        _verify_oauth_bearer(entry=entry, headers=headers)
    else:
        raise TmfApiError(
            TmfErrorKind.AUTHENTICATION,
            reason="Unauthorized",
            message="no callback verification configured",
        )


def _verify_hmac(
    *,
    entry: dict[str, Any],
    headers: dict[str, str],
    raw_body: str,
) -> None:
    """HMAC leg: constant-time compare over ``"<timestamp>.<raw body>"`` with
    the 5-minute replay window. Raises ``401 InvalidSignature`` on any
    rejection (missing/malformed headers, mismatch, stale timestamp)."""
    headers = _lowered(headers)
    signature = headers.get("x-galaxy-signature", "")
    timestamp = headers.get("x-galaxy-timestamp", "")
    if not signature or not timestamp:
        raise _invalid_signature()
    try:
        ts = int(timestamp)
    except ValueError:
        raise _invalid_signature() from None
    if abs(time.time() - ts) > REPLAY_WINDOW_S:
        raise _invalid_signature()
    secret_arn = (entry.get("callback") or {}).get("secretArn")
    if not secret_arn:
        raise _invalid_signature()
    response = deps.get_secrets_client().get_secret_value(SecretId=str(secret_arn))
    secret = str(response.get("SecretString", ""))
    canonical = f"{timestamp}.{raw_body}".encode()
    expected = hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise _invalid_signature()


def _invalid_signature() -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.AUTHENTICATION,
        reason="InvalidSignature",
        message="Callback signature is missing, malformed or outside the replay window",
    )


def _verify_oauth_bearer(*, entry: dict[str, Any], headers: dict[str, str]) -> None:
    """OAuth leg: verify the bearer against ``callback.tokenUrl`` — pinned to
    the entry's registered host and fetched through the SSRF guard (F-04).
    **There is no JWT/user-token fallback path** (TM-IH-03)."""
    authorization = _lowered(headers).get("authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise TmfApiError(
            TmfErrorKind.AUTHENTICATION,
            reason="Unauthorized",
            message="missing bearer token",
        )
    callback = entry.get("callback") or {}
    token_url = callback.get("tokenUrl")
    if not token_url:
        raise TmfApiError(
            TmfErrorKind.AUTHENTICATION,
            reason="Unauthorized",
            message="no token endpoint configured",
        )
    base_url = str(entry.get("base_url", ""))
    try:
        base_host = ssrf.parse_url(base_url).host
        # F-04: the endpoint is pinned to the registered host (re-checked per
        # call) and the verification call runs through the SSRF guard.
        ssrf.validate_url(
            str(token_url), registered_host=base_host, resolver=deps.get_resolver()
        )
        client = PinnedHttpClient(resolver=deps.get_resolver())
        response = client.request(
            "POST",
            str(token_url),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Authorization": f"Bearer {token.strip()}",
            },
            body=b"token=" + token.strip().encode("utf-8"),
        )
    except ssrf.SsrfBlockedError:
        raise TmfApiError(
            TmfErrorKind.AUTHENTICATION,
            reason="Unauthorized",
            message="token endpoint rejected",
        ) from None
    except (OSError, ConnectionError):
        raise TmfApiError(
            TmfErrorKind.AUTHENTICATION,
            reason="Unauthorized",
            message="token verification failed",
        ) from None
    if not 200 <= response.status < 300:
        raise TmfApiError(
            TmfErrorKind.AUTHENTICATION, reason="Unauthorized", message="invalid token"
        )


def receive_callback(
    *,
    system_id: str,
    headers: dict[str, str],
    raw_body: str,
) -> CallbackResult:
    """The receiver pipeline (design §4.2). Raises the TMF errors above;
    returns the ``200``/``202`` outcome."""

    # -- Step 1: system lookup (deleted_at IS NULL). ------------------------
    def load(conn: Any) -> dict[str, Any] | None:
        return repository.load_system(conn, system_id)

    entry = db.transaction(load, provider=deps.get_provider())
    if entry is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            reason="NotFound",
            message=f"no live registry entry '{system_id}'",
        )

    # -- Step 2: authentication (never user tokens — TM-IH-03). The shared
    # per-entry helper (add-appointment-flowback task 4.1 — one
    # implementation, two routes). ----------------------------------------
    verify_inbound(entry=entry, headers=headers, raw_body=raw_body)

    # -- Step 3: operation match + external ref extraction. ----------------
    try:
        payload: Any = json.loads(raw_body) if raw_body else {}
    except json.JSONDecodeError:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidCallbackPayload",
            message="callback body is not valid JSON",
        ) from None
    if not isinstance(payload, dict):
        payload = {}

    timeout_ms = deps.get_config().mapping_timeout_ms
    matched: dict[str, Any] | None = None
    external_ref: str | None = None
    for operation in entry.get("operations", []):
        if operation.get("completion") != "callback":
            continue
        ref_path = operation.get("externalRefPath")
        if not ref_path:
            continue
        try:
            extracted = mappings.evaluate_expression(
                str(ref_path), payload, timeout_ms=timeout_ms
            )
        except (mappings.MappingTimeoutError, mappings.MappingEvaluationError):
            continue
        if extracted is not None:
            matched = operation
            external_ref = str(extracted)
            break
    if matched is None or external_ref is None:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="MissingExternalRef",
            message="the callback payload carries no extractable external reference",
        )

    # -- Step 4: response-mapping validation. ------------------------------
    result_data: Any = payload
    response_mapping_ref = matched.get("responseMapping")
    if response_mapping_ref:
        try:
            response_mapping = mappings.resolve_active_mapping(response_mapping_ref)
        except mappings.MappingNotActiveError:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidCallbackPayload",
                message=f"response mapping '{response_mapping_ref}' has no active version",
            ) from None
        try:
            result_data = mappings.evaluate_expression(
                response_mapping["expression"], payload, timeout_ms=timeout_ms
            )
        except (mappings.MappingTimeoutError, mappings.MappingEvaluationError):
            # The wait is NOT resolved; the rejection is recorded for audit.
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidCallbackPayload",
                message=f"callback payload does not satisfy the response mapping '{response_mapping_ref}'",
            ) from None

    # -- Step 5: correlate + complete (the §4.1 state machine). -------------
    store = CorrelationStore(
        table=deps.get_correlation_table(),
        ttl_days=deps.get_config().correlation_ttl_days,
    )
    outcome, row = store.complete(
        system_id=system_id,
        external_ref=external_ref,
        result={
            "data": result_data
            if isinstance(result_data, dict)
            else {"value": result_data}
        },
    )
    if outcome == CompletionOutcome.COMPLETED and row is not None:
        # Fast path: route the completion to the caller (F-06: the mode comes
        # from the row, recorded from hub_caller at invoke time).
        from integration_hub import delivery

        try:
            delivery.route_completion(
                system_id=system_id, external_ref=external_ref, row=row
            )
        except Exception as exc:
            # row for the sweeper's bounded retry (design §4.4); the callback
            # itself was verified and completed — the response stays 200.
            _logger.warning(
                "completion delivery failed; the sweeper will retry", exc_info=exc
            )
        return CallbackResult(status=200, result="completed")
    if outcome == CompletionOutcome.DUPLICATE:
        return CallbackResult(status=200, result="duplicate")
    return CallbackResult(status=202, result="stored-for-audit")

"""The poll pipeline (design §4.6; task 5.5) behind ``POST /poll``.

1. validate + M2M auth + ``hub_caller`` gate (as invoke);
2. ``GetItem pk = <systemId>#<externalRef>``:
   - ``completed`` (or ``audit-only`` — a late callback already holds the
     result) → ``200 {status: confirmed, data, confirmedAt}`` — **no target
     call**;
   - ``pending``/missing → query the operation's **status path**
     (``GET baseUrl + status.path``, ``{id}`` → externalRef) through the SSRF
     guard + rate limit, mapped by ``status.responseMapping`` to the
     canonical ``{state: pending|completed|failed, data?}`` (without a
     mapping, the raw response's top-level ``state`` field is read):
     - ``completed`` → record the completion (the same conditional write,
       ``delivered=true`` so the sweeper skips it, **no routing** — the
       caller is polling and gets the answer directly) → ``confirmed``;
     - ``failed`` → ``200 {status: failed, error: <classified>}``;
     - ``pending`` / target unreachable / non-terminal → ``200 {status:
       pending}`` (a target fault during poll is ``pending``, not ``failed``
       — poll is non-destructive);
3. unknown system/operation → ``200 {status: failed, error: {retryable:
   false, code: unknown-system|unknown-operation}}`` (seam semantics —
   business outcome, never HTTP error).
"""

from __future__ import annotations

from typing import Any

from galaxy_common import db
from pydantic import BaseModel, ConfigDict, Field

from integration_hub import deps, mappings, repository, ssrf, transports
from integration_hub.correlation import CorrelationStore
from integration_hub.domain import ConnectorResult, ErrorCode, failed
from integration_hub.ratelimit import TokenBucket
from integration_hub.ssrf import PinnedHttpClient

__all__ = ["PollRequestModel", "run_poll"]


class PollRequestModel(BaseModel):
    """Contract › PollRequest (the seam wire shape — ADR-0016)."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    systemId: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    externalRef: str = Field(min_length=1)
    correlationId: str = Field(min_length=1)


def run_poll(request: PollRequestModel) -> ConnectorResult:
    """The poll pipeline (steps 2–3; step 1 lives in the handler)."""
    provider = deps.get_provider()
    store = CorrelationStore(
        table=deps.get_correlation_table(),
        ttl_days=deps.get_config().correlation_ttl_days,
    )

    # -- Step 2a: the completion store first (no target call when it holds
    # the result — a callback arrived, or an earlier poll reached terminal).
    row = store.get(system_id=request.systemId, external_ref=request.externalRef)
    if row is not None and row.get("state") in ("completed", "audit-only"):
        result = row.get("result") or {}
        return ConnectorResult(
            status="confirmed",
            data=result.get("data") if isinstance(result, dict) else None,
            confirmedAt=row.get("confirmedAt"),
        )

    # -- Registry + operation lookup (unknown → seam business outcome). ----
    def load_system(conn: Any) -> dict[str, Any] | None:
        return repository.load_system(conn, request.systemId)

    system = db.transaction(load_system, provider=provider)
    if system is None:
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
        return failed(
            ErrorCode.UNKNOWN_OPERATION,
            f"no operation '{request.operation}' on '{request.systemId}'",
        )
    status_config = operation.get("status") or {}
    status_path = str(status_config.get("path", ""))
    if not status_path:
        return failed(
            ErrorCode.UNKNOWN_OPERATION,
            f"operation '{request.operation}' has no status configuration",
        )

    # -- Step 2b: the status query through the SSRF guard + rate limit. ----
    base_url = str(system["base_url"])
    status_url = base_url.rstrip("/") + status_path.replace("{id}", request.externalRef)
    try:
        ssrf.validate_url(
            status_url,
            registered_host=ssrf.parse_url(base_url).host,
            resolver=deps.get_resolver(),
        )
    except ssrf.SsrfBlockedError:
        # A target fault during poll is pending, not failed (non-destructive).
        return ConnectorResult(status="pending")
    rate_limit = system.get("rate_limit") or {}
    bucket = TokenBucket(table=deps.get_rate_limit_table())
    if not bucket.try_acquire(
        system_id=request.systemId,
        requests_per_second=float(rate_limit.get("requestsPerSecond", 10)),
        burst=int(rate_limit.get("burst", 20)),
    ):
        return ConnectorResult(status="pending")

    timeouts = system.get("timeouts") or {}
    transport = transports.RestTransport(
        http_client=PinnedHttpClient(resolver=deps.get_resolver())
    )
    outcome = transport.execute(
        transports.TransportRequest(
            system_id=request.systemId,
            operation=request.operation,
            method="GET",
            url=status_url,
            headers={"Content-Type": "application/json"},
            connect_timeout_s=float(timeouts.get("connectMs", 3000)) / 1000.0,
            read_timeout_s=float(timeouts.get("readMs", 15000)) / 1000.0,
            auth=system.get("auth") or {},
            correlation_id=request.correlationId,
        )
    )
    if outcome.status == "failed":
        # Target unreachable / non-2xx during poll → pending (non-destructive).
        return ConnectorResult(status="pending")

    # -- Canonical state mapping (status.responseMapping or the raw top-level
    # ``state`` field). -----------------------------------------------
    timeout_ms = deps.get_config().mapping_timeout_ms
    state: str = "pending"
    data: Any = outcome.body
    mapping_ref = status_config.get("responseMapping")
    if mapping_ref:
        try:
            mapped = mappings.resolve_active_mapping(mapping_ref)
            mapped_value = mappings.evaluate_expression(
                mapped["expression"], outcome.body, timeout_ms=timeout_ms
            )
            if isinstance(mapped_value, dict):
                state = str(mapped_value.get("state", "pending"))
                data = mapped_value.get("data", outcome.body)
            else:
                state = str(mapped_value)
        except (
            mappings.MappingNotActiveError,
            mappings.MappingEvaluationError,
            mappings.MappingTimeoutError,
        ):
            return ConnectorResult(status="pending")
    elif isinstance(outcome.body, dict):
        state = str(outcome.body.get("state", "pending"))

    if state == "completed":
        # Record the completion (the same conditional write; delivered=true so
        # the sweeper skips it — no routing: the caller is polling).
        confirmed_at = _record_completion(
            store=store,
            system_id=request.systemId,
            external_ref=request.externalRef,
            data=data if isinstance(data, dict) else {"value": data},
        )
        return ConnectorResult(
            status="confirmed",
            data=data if isinstance(data, dict) else None,
            confirmedAt=confirmed_at,
        )
    if state == "failed":
        return failed(ErrorCode.TARGET_4XX, "target reported a terminal failure state")
    return ConnectorResult(status="pending")


def _record_completion(
    *, store: CorrelationStore, system_id: str, external_ref: str, data: dict[str, Any]
) -> str:
    """Record a poll-observed completion: the same conditional write as the
    receiver, but ``delivered=true`` (the sweeper skips it) and **no
    routing** — the caller is polling and gets the answer directly."""
    from integration_hub.correlation import CompletionOutcome

    outcome, row = store.complete(
        system_id=system_id, external_ref=external_ref, result={"data": data}
    )
    if outcome == CompletionOutcome.COMPLETED and row is not None:
        store.mark_delivered(system_id=system_id, external_ref=external_ref)
    return str((row or {}).get("confirmedAt", ""))

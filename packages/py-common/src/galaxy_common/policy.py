"""The single authorization decision path (add-identity-access, design › policy).

Every protected handler calls :func:`authorize` before doing work — components
never hand-assemble Cedar requests (Decision 4's mitigation). The helper is
**fail closed**: access is granted only on an explicit ``ALLOW``; a deny is a
TMF 403, an unavailable/timed-out policy service is a TMF 503, and both are
audited (``denied`` / ``failed``) in the caller's DSQL transaction context.

Flow (design › ``galaxy_common.policy``):

1. the verified :class:`~galaxy_common.auth.Caller` from the contextvar (the
   handler authenticated first); absent → contained 500 (defensive);
2. the principal (``User``/``Client`` entity identifier) and, for users, the
   **inline principal entity** carrying the ``roles`` attribute from
   ``cognito:groups`` and the caller's subject as the ``sub`` attribute
   (m-3425) — passed in the request, never entity-synced;
3. the caller's customer assignments (user principals only) from
   ``identity_customer_assignment`` → ``assignedCustomers`` context;
4. one Verified Permissions ``IsAuthorized`` call (lazy boto3, ~3 s timeout,
   **no retry** — a retry only delays the fail-closed 503);
5. decision mapping: ``ALLOW`` → proceed; ``EXPLICIT_DENY``/``IMPLICIT_DENY``
   → ``denied`` audit + TMF 403; VP timeout/throttling/error → ``failed``
   audit + TMF 503.

**Directory provider (board m-2674; ADR-0034):** a component that owns a
**dedicated** DSQL cluster passes ``directory_provider`` (a provider for the
shared Foundation cluster that holds the identity-access directory tables).
When set, the three identity-directory interactions — the ``assignedCustomers``
fetch, the programManager supervision resolution and the deny/503 audit write —
run through it, while the component's domain data keeps its own ``provider``.
The default ``None`` routes everything through ``provider`` — byte-identical
behaviour for every shared-cluster component. Cedar stays fail closed either
way: a directory outage fails the decision closed (503), never open.

**TM-05:** if the deny/503 audit write itself fails, the failure propagates as
a contained TMF 500 — the request **stays denied** (the helper never returns
"allow" on an audit failure); only the audit entry is lost in that case. The
audit write is never swallowed into a silent allow.

The test-only ``GALAXY_POLICY_FORCE_FAIL=true`` toggle (mirrors the baseline's
``HEALTH_FORCE_FAIL``) forces the fail-closed 503 path; the stack never sets
it and no API can set it (T-20: availability-only, never an allow).
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from galaxy_common.auth import Caller, current_caller
from galaxy_common.db import ConnectionProvider, _rows_of, transaction
from galaxy_common.directory import customers_for_users, supervised_pm_ids
from galaxy_common.observability import get_correlation, new_correlation_id
from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "IsAuthorizedResult",
    "PolicyClient",
    "authorize",
]

_logger = logging.getLogger(__name__)

#: The program-manager role name (the Cognito group, 1:1 with the TMF672
#: ``identity_role`` row; ADR-0024). The decision-time supervision resolution
#: runs **only** for callers whose verified roles contain this name — every
#: other role (and every M2M client) gets a byte-identical context and zero
#: extra queries (the backward-compatibility guard, design › Handlers ›
#: Py-common).
_PROGRAM_MANAGER_ROLE = "programManager"

#: Cedar action entity type (namespace-qualified). **Build-stage verification
#: item (task 5.4):** the exact action-reference form is verified against the
#: current Verified Permissions / Cedar docs; if the API expects the short
#: form, adjust here — the semantics are fixed by the spec, only the syntax
#: may change.
_ACTION_ENTITY_TYPE = "GalaxyIdentity::Action"

#: Resource entity id used for collection-level decisions (no specific item).
_COLLECTION_RESOURCE_ID = "collection"

#: Verified Permissions call timeout (seconds) — one attempt, no retry.
_VP_TIMEOUT_S = 3

#: Module-level boto3 client cache (lazy: importing this module needs no AWS).
_vp_client: Any | None = None


@dataclass(frozen=True)
class IsAuthorizedResult:
    """The decision helper's normalized VP result.

    ``decision`` is ``"ALLOW"``, ``"EXPLICIT_DENY"`` or ``"IMPLICIT_DENY"``
    (Cedar is default-deny, so anything unlisted denies); ``reason`` carries
    the VP error reason when the decision could not be produced.
    """

    decision: str
    reason: str | None = None


@runtime_checkable
class PolicyClient(Protocol):
    """The decision client :func:`authorize` calls (injectable for tests)."""

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> IsAuthorizedResult: ...


class _Boto3PolicyClient:
    """Adapter: the snake_case :class:`PolicyClient` protocol over boto3's
    ``verifiedpermissions`` client (camelCase wire shape)."""

    def __init__(self, boto_client: Any) -> None:
        self._client = boto_client

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> IsAuthorizedResult:
        kwargs: dict[str, Any] = {
            "policyStoreId": policy_store_id,
            "principal": principal,
            "action": action,
            "resource": resource,
            "context": {"contextMap": context},
        }
        if entities is not None:
            kwargs["entities"] = {"entityList": entities}
        response = self._client.is_authorized(**kwargs)
        return IsAuthorizedResult(
            decision=str(response.get("decision", "")),
            reason=response.get("errorReason"),
        )


def _default_vp_client() -> Any:
    """The lazy boto3 Verified Permissions client (~3 s timeout, no retry)."""
    global _vp_client  # one cached client per warm environment
    if _vp_client is None:
        import boto3
        from botocore.config import Config

        _vp_client = boto3.client(
            "verifiedpermissions",
            config=Config(
                connect_timeout=_VP_TIMEOUT_S,
                read_timeout=_VP_TIMEOUT_S,
                retries={"max_attempts": 1, "mode": "standard"},
            ),
        )
    return _vp_client


def _to_cedar_value(value: Any) -> dict[str, Any]:
    """Convert a raw Python context value to a VP ``contextMap`` CedarValue."""
    if isinstance(value, bool):  # before int: bool is an int subclass
        return {"boolean": value}
    if isinstance(value, int):
        return {"long": value}
    if isinstance(value, str):
        return {"string": value}
    if isinstance(value, (list, tuple)):
        return {"set": [_to_cedar_value(item) for item in value]}
    if isinstance(value, dict):
        # Already a typed CedarValue ({"string": ...} etc.) — pass through.
        return value
    raise ValueError(f"unsupported authorization context value: {type(value).__name__}")


def _fetch_assigned_customers(
    user_id: str, provider: ConnectionProvider | None
) -> list[str]:
    """The caller's assigned customers (the Cedar scoping source of truth)."""

    def work(conn: Any) -> list[str]:
        rows = _rows_of(
            conn.execute(
                "SELECT customer_key FROM identity_customer_assignment WHERE user_id = %s",
                (user_id,),
            )
        )
        return [str(row[0]) for row in rows]

    result: list[str] = transaction(work, provider=provider)
    return result


def _write_audit_entry(
    caller: Caller,
    *,
    outcome: str,
    action: str,
    target: str,
    provider: ConnectionProvider | None,
) -> None:
    """Append the deny/503 audit entry (append-only by convention)."""
    correlation = get_correlation()
    correlation_id = correlation.correlation_id if correlation else new_correlation_id()

    def work(conn: Any) -> None:
        conn.execute(
            "INSERT INTO identity_audit_entry "
            "(actor, actor_kind, action, target, outcome, correlation_id) "
            "VALUES (%s, %s, %s, %s, %s, %s)",
            (caller.subject, caller.kind, action, target, outcome, correlation_id),
        )

    transaction(work, provider=provider)


def authorize(
    *,
    action: str,
    resource: str,
    resource_id: str | None = None,
    target_customer: str | None = None,
    extra_context: dict[str, Any] | None = None,
    require_environment: bool = False,
    policy_store_id: str | None = None,
    vp_client: PolicyClient | None = None,
    provider: ConnectionProvider | None = None,
    directory_provider: ConnectionProvider | None = None,
) -> None:
    """Decide one request; return only on an explicit ALLOW, else raise.

    Raises ``TmfApiError(AUTHORIZATION)`` (→ TMF 403) on a Cedar deny and
    ``TmfApiError(DOWNSTREAM_UNAVAILABLE, reason="PolicyServiceUnavailable")``
    (→ TMF 503) when no decision could be produced (fail closed). A failure of
    the deny/503 audit write propagates as a contained 500 — the request stays
    denied (TM-05).

    ``require_environment`` (add-catalog-effective-dates-and-promotion, TM-01
    defense-in-depth): when True, the call site **must** attach an
    ``environment`` key to ``extra_context`` (the authoring actions carry it so
    the dev-only ``has``-guarded forbid can fire). A call site that omits it is
    a programming mistake — it fails loudly with 503
    ``PolicyServiceUnavailable`` **before** the VP call, rather than relying on
    the policy-level missing-key deny alone. The order components (which have no
    environment dimension) leave it False.

    ``directory_provider`` (board m-2674; ADR-0034): for a component with a
    **dedicated** DSQL cluster, the provider of the shared Foundation cluster
    that holds the identity-access directory tables. When set, the
    identity-directory interactions only — the ``assignedCustomers`` fetch, the
    supervision resolution and the deny/503 audit write — run through it; the
    component's domain data keeps ``provider``. ``None`` (the default) routes
    everything through ``provider`` — byte-identical behaviour for every
    existing component.
    """
    # 1. The verified caller (the handler authenticated first).
    caller = current_caller()
    if caller is None:
        # Defensive: authorize() is only reachable behind tmf_handler(auth=...).
        raise RuntimeError(
            "galaxy_common.policy.authorize() requires an authenticated caller"
        )

    store_id = policy_store_id or os.environ.get("GALAXY_VP_POLICY_STORE_ID")
    if not store_id:
        raise RuntimeError("GALAXY_VP_POLICY_STORE_ID is required for authorization")

    # 2. Principal + inline principal entity (roles and sub attributes, user
    #    only — m-3425: the owning-PM permit reads principal.sub). Client
    #    principals send no inline entity.
    principal = {
        "entityType": "Client" if caller.kind == "client" else "User",
        "entityId": caller.subject,
    }
    entities: list[dict[str, Any]] | None = None
    if caller.kind == "user":
        entities = [
            {
                "identifier": principal,
                "attributes": {
                    "roles": {
                        "set": [{"string": role} for role in caller.roles],
                    },
                    "sub": {"string": caller.subject},
                },
            }
        ]

    # 3. Assignments (user principals only) → assignedCustomers context.
    # The directory provider (board m-2674; ADR-0034): the identity-directory
    # interactions run through it when set; the component's domain data keeps
    # ``provider``. Default None → byte-identical to the pre-split behaviour.
    dir_provider = directory_provider if directory_provider is not None else provider
    assigned_customers: list[str] = []
    supervised_pms: list[str] = []
    if caller.kind == "user":
        assigned_customers = _fetch_assigned_customers(caller.subject, dir_provider)
        # ADR-0024 decision 3 (add-pm-assignment-and-checklists): decision-time
        # supervision resolution — ONLY for callers whose verified roles contain
        # programManager. A program manager's per-customer scoping is exactly
        # its supervised PMs' coverage: the supervised PMs are resolved from
        # identity_program_assignment, their customers unioned into
        # assignedCustomers, and the new supervisedPMs context key carries them
        # (the PGM permits read both). Backward compatible: every other role
        # (and every M2M client) gets a byte-identical context and ZERO extra
        # queries — the py-common guard (design › Handlers › Py-common).
        if _PROGRAM_MANAGER_ROLE in caller.roles:
            supervised_pms = supervised_pm_ids(caller.subject, dir_provider)
            if supervised_pms:
                supervised_customers = customers_for_users(supervised_pms, dir_provider)
                # Union, deduplicated, order-preserving (the caller's own
                # assignments first).
                assigned_customers = list(
                    dict.fromkeys([*assigned_customers, *supervised_customers])
                )

    # 4. Context (CedarValue-typed for contextMap). targetCustomer is omitted
    #    when absent: collection decisions do not reference it; item decisions
    #    always pass the item's customer.
    context: dict[str, Any] = {
        "assignedCustomers": _to_cedar_value(assigned_customers),
    }
    if caller.kind == "user" and _PROGRAM_MANAGER_ROLE in caller.roles:
        # The supervisedPMs key is present for EVERY programManager caller (an
        # empty set when it supervises no one) — the PGM permits read it; a
        # non-PGM caller never sees the key (byte-identical context).
        context["supervisedPMs"] = _to_cedar_value(supervised_pms)
    if target_customer is not None:
        context["targetCustomer"] = _to_cedar_value(target_customer)
    for key, value in (extra_context or {}).items():
        context[key] = _to_cedar_value(value)

    # TM-01 defense-in-depth (add-catalog-effective-dates-and-promotion): an
    # authoring evaluation must carry the environment key. A call site that
    # omits it is a programming mistake — fail loudly with a 503 BEFORE the VP
    # call, rather than relying on the policy-level missing-key deny alone.
    if require_environment and "environment" not in context:
        _logger.warning(
            "authoring evaluation missing context.environment; failing closed",
            extra={"action": action, "target": resource},
        )
        raise TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="PolicyServiceUnavailable"
        )

    action_ref = {"actionType": _ACTION_ENTITY_TYPE, "actionId": action}
    resource_ref = {
        "entityType": resource,
        "entityId": resource_id if resource_id is not None else _COLLECTION_RESOURCE_ID,
    }

    # 5. One VP call — fail closed, no retry. The test-only toggle forces the
    #    unavailable path (availability-only; never an allow).
    decision: IsAuthorizedResult | None = None
    vp_failed = os.environ.get("GALAXY_POLICY_FORCE_FAIL", "").lower() == "true"
    if not vp_failed:
        client: PolicyClient = (
            vp_client
            if vp_client is not None
            else _Boto3PolicyClient(_default_vp_client())
        )
        try:
            decision = client.is_authorized(
                policy_store_id=store_id,
                principal=principal,
                action=action_ref,
                resource=resource_ref,
                context=context,
                entities=entities,
            )
        except Exception as exc:
            # VP timeout / throttling / error: fail closed (no retry — a retry
            # only delays the safe denial). Full detail is logged with the
            # request's correlation id (handler.py pattern); the response
            # carries none of it.
            _logger.warning("policy service call failed; failing closed", exc_info=exc)
            vp_failed = True

    # 6. Decision mapping.
    if not vp_failed and decision is not None and decision.decision == "ALLOW":
        return  # explicit allow — proceed

    outcome = "failed" if vp_failed else "denied"
    audit_action = "request.unavailable" if vp_failed else "request.denied"
    target = resource if resource_id is None else f"{resource}:{resource_id}"

    # TM-05: the audit write is never swallowed — a failure propagates as a
    # contained 500 and the request stays denied. The audit write is a
    # directory interaction (board m-2674; ADR-0034): it follows the directory
    # provider so the platform keeps ONE audit trail on the shared cluster.
    try:
        _write_audit_entry(
            caller,
            outcome=outcome,
            action=audit_action,
            target=target,
            provider=dir_provider,
        )
    except Exception as audit_exc:
        _logger.error(
            "authorization audit write failed; the request stays denied",
            exc_info=audit_exc,
            extra={"outcome": outcome, "action": action, "target": target},
        )
        raise RuntimeError(
            "authorization audit write failed; request stays denied"
        ) from audit_exc

    if vp_failed:
        _logger.warning(
            "authorization decision unavailable; failing closed",
            extra={"action": action, "target": target},
        )
        raise TmfApiError(
            TmfErrorKind.DOWNSTREAM_UNAVAILABLE, reason="PolicyServiceUnavailable"
        )

    _logger.warning(
        "authorization denied",
        extra={"action": action, "target": target, "principal": caller.subject},
    )
    raise TmfApiError(TmfErrorKind.AUTHORIZATION)

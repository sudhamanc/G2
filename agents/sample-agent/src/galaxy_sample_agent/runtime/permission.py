"""Verified Permissions gate for side-effecting tool calls (task 3.1).

Design › Permission descriptor per tool, design › Handlers › Tool gate step
3(c). The gate builds the ``IsAuthorized`` request identically to the
delivered ``galaxy_common.policy.authorize`` (read from that module), so the
runtime's decision matches what the component itself would decide:

* principal is **always** ``{"entityType": "User", "entityId": sub}`` with the
  inline principal entity carrying ``roles`` (from the verified token's
  ``cognito:groups``) and ``sub`` — the runtime's own M2M identity is never
  the principal (threat-model E-1, spec: a side-effecting tool never executes
  under the runtime identity);
* action is ``{"actionType": "GalaxyIdentity::Action", "actionId": ...}``;
* resource is ``{"entityType": ..., "entityId": <id or "collection">}``;
* ``context`` carries exactly ``environment`` (a Cedar string) when the
  tool's descriptor declares ``uses_environment``, read from
  ``GALAXY_ENVIRONMENT``; the delivered ``devOnlyAuthoringForbid`` is
  ``has``-guarded, so a missing key must fail closed.

Fail-closed mapping (threat-model D-3): one ``is_authorized`` call per
decision, connect/read timeout 3 s and a single attempt (no retry).
``ALLOW`` proceeds; ``EXPLICIT_DENY``/``IMPLICIT_DENY`` refuse
``permission_denied``; any exception, timeout, throttle, empty or unknown
decision, missing ``GALAXY_VP_POLICY_STORE_ID`` or missing
``GALAXY_ENVIRONMENT`` refuses ``permission_unavailable``. No refusal reaches
the gateway: this module has no gateway collaborator.

The production client is :class:`Boto3PolicyClient` (snake_case protocol over
the boto3 ``verifiedpermissions`` camelCase wire shape, lazily created); tests
and the evaluation harness inject their own :class:`PolicyClient`.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol, runtime_checkable

from galaxy_sample_agent.auth import Caller
from galaxy_sample_agent.runtime.tool_descriptors import (
    TOOL_DESCRIPTORS,
    ToolDescriptor,
)

__all__ = [
    "ACTION_ENTITY_TYPE",
    "COLLECTION_RESOURCE_ID",
    "ENVIRONMENT_ENV",
    "POLICY_STORE_ID_ENV",
    "REFUSAL_NO_ACTING_USER",
    "REFUSAL_PERMISSION_DENIED",
    "REFUSAL_PERMISSION_UNAVAILABLE",
    "VP_RETRIES",
    "VP_TIMEOUT_SECONDS",
    "Boto3PolicyClient",
    "IsAuthorizedResult",
    "PermissionDecision",
    "PermissionGate",
    "PolicyClient",
    "build_is_authorized_request",
]

#: Verified Permissions call timeout (seconds), connect and read — one attempt.
VP_TIMEOUT_SECONDS: Final = 3

#: Single-attempt retry policy: no automatic retry (a retry only delays the
#: fail-closed refusal).
VP_RETRIES: Final[dict[str, Any]] = {"max_attempts": 1, "mode": "standard"}

#: Cedar action entity type (namespace-qualified), identical to the delivered
#: ``galaxy_common.policy``.
ACTION_ENTITY_TYPE: Final = "GalaxyIdentity::Action"

#: Resource entity id used when the tool arguments carry no resource id.
COLLECTION_RESOURCE_ID: Final = "collection"

#: Policy store id environment variable (design › Configuration).
POLICY_STORE_ID_ENV: Final = "GALAXY_VP_POLICY_STORE_ID"

#: Environment context key source (the dev-only authoring forbid input).
ENVIRONMENT_ENV: Final = "GALAXY_ENVIRONMENT"

#: Refusal reasons from the platform's exact vocabulary.
REFUSAL_PERMISSION_DENIED: Final = "permission_denied"
REFUSAL_PERMISSION_UNAVAILABLE: Final = "permission_unavailable"
REFUSAL_NO_ACTING_USER: Final = "no_acting_user"

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class IsAuthorizedResult:
    """The normalized Verified Permissions result.

    ``decision`` is ``"ALLOW"``, ``"EXPLICIT_DENY"`` or ``"IMPLICIT_DENY"``
    (Cedar is default-deny); ``reason`` carries the VP reason when present.
    Mirrors ``galaxy_common.policy.IsAuthorizedResult``.
    """

    decision: str
    reason: str | None = None


@runtime_checkable
class PolicyClient(Protocol):
    """The decision client the gate calls (structural protocol of
    ``galaxy_common.policy.PolicyClient``; injectable for tests)."""

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: Mapping[str, Any],
        action: Mapping[str, Any],
        resource: Mapping[str, Any],
        context: Mapping[str, Any],
        entities: Sequence[Mapping[str, Any]] | None,
    ) -> IsAuthorizedResult: ...


class Boto3PolicyClient:
    """Adapter: the snake_case :class:`PolicyClient` protocol over boto3's
    ``verifiedpermissions`` client (camelCase wire shape).

    The boto3 client is created lazily on first use with the 3 s connect/read
    timeout and the single-attempt retry policy. An injected client is used
    as-is (tests).
    """

    def __init__(self, boto_client: Any | None = None) -> None:
        self._client: Any | None = boto_client
        self._lock = threading.Lock()

    def _verified_permissions(self) -> Any:
        with self._lock:
            if self._client is None:
                import boto3
                from botocore.config import Config

                self._client = boto3.client(
                    "verifiedpermissions",
                    config=Config(
                        connect_timeout=VP_TIMEOUT_SECONDS,
                        read_timeout=VP_TIMEOUT_SECONDS,
                        retries=dict(VP_RETRIES),
                    ),
                )
            return self._client

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: Mapping[str, Any],
        action: Mapping[str, Any],
        resource: Mapping[str, Any],
        context: Mapping[str, Any],
        entities: Sequence[Mapping[str, Any]] | None,
    ) -> IsAuthorizedResult:
        kwargs: dict[str, Any] = {
            "policyStoreId": policy_store_id,
            "principal": dict(principal),
            "action": dict(action),
            "resource": dict(resource),
            "context": {"contextMap": dict(context)},
        }
        if entities is not None:
            kwargs["entities"] = {"entityList": [dict(entity) for entity in entities]}
        response: Any = self._verified_permissions().is_authorized(**kwargs)
        raw_reason = response.get("errorReason")
        return IsAuthorizedResult(
            decision=str(response.get("decision", "")),
            reason=raw_reason if isinstance(raw_reason, str) else None,
        )


@dataclass(frozen=True)
class PermissionDecision:
    """The gate's decision for one side-effecting tool call.

    ``allowed`` is ``True`` only on an explicit ``ALLOW``. Otherwise
    ``refusal_reason`` is ``permission_denied``, ``permission_unavailable`` or
    ``no_acting_user``; ``policy_decision``/``policy_reason`` carry the VP
    answer when one was produced.
    """

    allowed: bool
    refusal_reason: str | None = None
    policy_decision: str | None = None
    policy_reason: str | None = None


def build_is_authorized_request(
    *,
    caller: Caller,
    descriptor: ToolDescriptor,
    arguments: Mapping[str, Any],
    policy_store_id: str,
    environment: str | None,
) -> dict[str, Any]:
    """Build the ``IsAuthorized`` request kwargs for one side-effecting tool.

    The shape mirrors the delivered ``galaxy_common.policy.authorize``
    field-for-field: principal User entity, inline principal entity with
    ``roles`` and ``sub``, ``GalaxyIdentity::Action`` reference, resource
    entity with the tool argument id (or ``collection``), and
    ``contextMap.environment`` only when the descriptor declares
    ``uses_environment``. The principal is always a ``User``; a Client caller
    cannot produce a request.
    """
    permission = descriptor.permission
    if permission is None:
        raise ValueError(f"tool {descriptor.name!r} has no permission descriptor")
    if caller.kind != "user":
        raise ValueError("the permission principal is always a User")
    if permission.uses_environment and (environment is None or not environment.strip()):
        raise ValueError("context.environment is required for this action")

    principal: dict[str, Any] = {
        "entityType": "User",
        "entityId": caller.subject,
    }
    entities: list[dict[str, Any]] = [
        {
            "identifier": principal,
            "attributes": {
                "roles": {"set": [{"string": role} for role in caller.roles]},
                "sub": {"string": caller.subject},
            },
        }
    ]
    action_ref: dict[str, Any] = {
        "actionType": ACTION_ENTITY_TYPE,
        "actionId": permission.action,
    }
    resource_id = COLLECTION_RESOURCE_ID
    if permission.resource_id_arg is not None:
        raw_id = arguments.get(permission.resource_id_arg)
        if raw_id is not None:
            resource_id = str(raw_id)
    resource_ref: dict[str, Any] = {
        "entityType": permission.resource_type,
        "entityId": resource_id,
    }
    context: dict[str, Any] = {}
    if permission.uses_environment:
        context["environment"] = {"string": str(environment).strip()}
    return {
        "policy_store_id": policy_store_id,
        "principal": principal,
        "action": action_ref,
        "resource": resource_ref,
        "context": context,
        "entities": entities,
    }


def _map_decision(
    result: Any, *, tool_name: str, action: str, target: str
) -> PermissionDecision:
    """Map the VP result to the gate decision, failing closed by default."""
    raw_decision = getattr(result, "decision", None)
    raw_reason = getattr(result, "reason", None)
    decision = raw_decision.strip() if isinstance(raw_decision, str) else ""
    policy_reason = raw_reason if isinstance(raw_reason, str) else None

    if decision == "ALLOW":
        return PermissionDecision(
            allowed=True,
            policy_decision=decision,
            policy_reason=policy_reason,
        )
    if decision in {"EXPLICIT_DENY", "IMPLICIT_DENY"}:
        _logger.warning(
            "authorization denied",
            extra={
                "tool": tool_name,
                "action": action,
                "target": target,
                "policy_decision": decision,
            },
        )
        return PermissionDecision(
            allowed=False,
            refusal_reason=REFUSAL_PERMISSION_DENIED,
            policy_decision=decision,
            policy_reason=policy_reason,
        )
    _logger.warning(
        "authorization decision unavailable; failing closed",
        extra={
            "tool": tool_name,
            "action": action,
            "target": target,
            "policy_decision": decision or None,
        },
    )
    return PermissionDecision(
        allowed=False,
        refusal_reason=REFUSAL_PERMISSION_UNAVAILABLE,
        policy_decision=decision or None,
        policy_reason=policy_reason,
    )


class PermissionGate:
    """The fail-closed Verified Permissions gate for side-effecting tools.

    ``policy_client`` defaults to the production :class:`Boto3PolicyClient`
    (lazily creates the boto3 client on first decision); tests inject their
    own client. The gate reads ``GALAXY_VP_POLICY_STORE_ID`` and
    ``GALAXY_ENVIRONMENT`` from the process environment on every call (no
    cache) and makes exactly one ``is_authorized`` call per decision.
    """

    def __init__(self, policy_client: PolicyClient | None = None) -> None:
        self._policy_client: PolicyClient = (
            policy_client if policy_client is not None else Boto3PolicyClient()
        )

    def check(
        self,
        *,
        caller: Caller,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> PermissionDecision:
        """Decide one side-effecting tool call for the acting user.

        Unknown or read-only tools raise ``ValueError`` (the gate is called
        only for side-effecting tools in the agent allowlist, after the
        allowlist/exposure check). A Client caller or an empty subject
        refuses ``no_acting_user`` with no policy call: the principal is
        always a ``User``.
        """
        descriptor = TOOL_DESCRIPTORS.get(tool_name)
        if descriptor is None:
            raise ValueError(f"tool {tool_name!r} has no descriptor")
        permission = descriptor.permission
        if not descriptor.side_effecting or permission is None:
            raise ValueError(f"tool {tool_name!r} is not side-effecting")

        if caller.kind != "user" or not caller.subject.strip():
            return PermissionDecision(
                allowed=False, refusal_reason=REFUSAL_NO_ACTING_USER
            )

        policy_store_id = os.environ.get(POLICY_STORE_ID_ENV, "").strip()
        if not policy_store_id:
            _logger.warning(
                "GALAXY_VP_POLICY_STORE_ID is not configured; failing closed",
                extra={"tool": tool_name, "action": permission.action},
            )
            return PermissionDecision(
                allowed=False, refusal_reason=REFUSAL_PERMISSION_UNAVAILABLE
            )

        environment = os.environ.get(ENVIRONMENT_ENV, "").strip()
        if permission.uses_environment and not environment:
            _logger.warning(
                "GALAXY_ENVIRONMENT is not configured for an authoring "
                "evaluation; failing closed",
                extra={"tool": tool_name, "action": permission.action},
            )
            return PermissionDecision(
                allowed=False, refusal_reason=REFUSAL_PERMISSION_UNAVAILABLE
            )

        request = build_is_authorized_request(
            caller=caller,
            descriptor=descriptor,
            arguments=arguments,
            policy_store_id=policy_store_id,
            environment=environment if permission.uses_environment else None,
        )
        resource_id = request["resource"]["entityId"]
        target = f"{permission.resource_type}:{resource_id}"

        result: Any = None
        failed = False
        try:
            result = self._policy_client.is_authorized(
                policy_store_id=request["policy_store_id"],
                principal=request["principal"],
                action=request["action"],
                resource=request["resource"],
                context=request["context"],
                entities=request["entities"],
            )
        except Exception as exc:  # every failure fails closed
            _logger.warning(
                "policy service call failed; failing closed",
                exc_info=exc,
                extra={
                    "tool": tool_name,
                    "action": permission.action,
                    "target": target,
                },
            )
            failed = True

        if failed:
            return PermissionDecision(
                allowed=False, refusal_reason=REFUSAL_PERMISSION_UNAVAILABLE
            )
        return _map_decision(
            result, tool_name=tool_name, action=permission.action, target=target
        )

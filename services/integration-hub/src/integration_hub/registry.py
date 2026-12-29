"""The registry service (design §1, §2.1; task 4.2).

Create / get / patch / delete / list / versions over ``hub_system`` +
``hub_system_version`` (D6: every mutation writes an immutable version row
with the actor and the changed fields in one OCC transaction).

Save-time validation (the contract's conditional requirements, §1):

- ``rest`` operations require ``method`` + ``path``; ``callback``/``poll``
  require ``externalRefPath``; ``poll`` requires ``status``; ``queue``
  requires the entry's ``queue`` config;
- auth-type requirements (``api-key`` → ``headerName``+``secretArn``;
  ``basic`` → ``secretArn``; ``oauth2-client-credentials`` →
  ``tokenUrl``+``secretArn``); callback verification requirements
  (``hmac-sha256`` → ``secretArn``; ``oauth-bearer`` → ``tokenUrl``);
- **inline secret value → ``400 InlineSecretValue``** (nothing stored,
  logged or echoed — D12);
- secret ARNs must live in the hub-managed namespace
  ``galaxy/dev/integration-hub/registry/<systemId>/`` → else ``400``;
- ``baseUrl`` https-only + SSRF save-time validation (3.1) with
  ``auth.tokenUrl``/``callback.tokenUrl`` pinned to the registered host
  (F-04);
- ``queue.destination`` validated against the account/region-pinned
  ``galaxy-*`` pattern (F-02);
- PATCH against a **closed allow-list excluding read-only fields**
  (TM-IH-25): unknown key → ``400``, ``null`` rejected, arrays replaced
  wholesale.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from galaxy_common import TmfApiError, TmfErrorKind, db
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from integration_hub import deps, mappings, repository, ssrf
from integration_hub.config import API_BASE_PATH

__all__ = [
    "create_system",
    "delete_system",
    "get_system",
    "list_system_versions",
    "list_systems",
    "patch_system",
    "to_resource",
    "validate_entry_payload",
]

#: The closed PATCH allow-list (contract › IntegrationSystemPatch; TM-IH-25
#: — read-only fields ``version``/``healthStatus``/``id`` are excluded).
PATCH_ALLOW_LIST: frozenset[str] = frozenset(
    {
        "name",
        "description",
        "mode",
        "baseUrl",
        "auth",
        "callback",
        "timeouts",
        "retry",
        "rateLimit",
        "operations",
        "health",
        "queue",
        "inbound",
    }
)

#: Keys whose presence inside auth/callback config means an inline secret
#: value (D12: ARN references only).
_INLINE_SECRET_KEYS: frozenset[str] = frozenset(
    {"secretValue", "value", "password", "apiKey", "token", "clientSecret", "key"}
)

_ID_RE = re.compile(r"^[a-z][a-z0-9-]{1,62}[a-z0-9]$")
_OPERATION_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,62}$")
_MAPPING_REF_RE = re.compile(r"^[a-z][a-z0-9-]{1,62}[a-z0-9]$")
_ISO_DURATION_RE = re.compile(r"^PT[0-9]+(\.[0-9]+)?[SM]$")


def _invalid(field: str, message: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="InvalidInput",
        message=f"{field}: {message}",
    )


# --------------------------------------------------------------------------
# Pydantic models (contract › SystemAuth … IntegrationSystemCreate)
# --------------------------------------------------------------------------


class SystemAuth(BaseModel):
    """Contract › SystemAuth."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    type: Literal["none", "api-key", "basic", "oauth2-client-credentials"]
    headerName: str | None = None
    tokenUrl: str | None = None
    scopes: list[str] | None = None
    secretArn: str | None = None


class SystemCallback(BaseModel):
    """Contract › SystemCallback."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    mode: Literal["webhook", "none"]
    verification: Literal["hmac-sha256", "oauth-bearer"]
    secretArn: str | None = None
    tokenUrl: str | None = None


class Timeouts(BaseModel):
    """Contract › Timeouts."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    connectMs: int = Field(ge=100, le=30000)
    readMs: int = Field(ge=100, le=120000)


class RetryPolicy(BaseModel):
    """Contract › RetryPolicy."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    maxAttempts: int = Field(ge=1, le=20)
    initialInterval: str
    backoffCoefficient: float = Field(ge=1, le=10)
    maxInterval: str


class RateLimit(BaseModel):
    """Contract › RateLimit."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    requestsPerSecond: float = Field(gt=0)
    burst: int = Field(ge=1)


class QueueConfig(BaseModel):
    """Contract › QueueConfig."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    type: Literal["sqs", "eventbridge"]
    destination: str = Field(min_length=1)
    detailType: str | None = None


class InboundNotificationChannel(BaseModel):
    """Contract › InboundNotificationConfig.notification — the one
    notification channel per system in v1 (add-appointment-flowback, D2)."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    mapping: str = Field(min_length=1)


class InboundNotificationConfig(BaseModel):
    """Contract › InboundNotificationConfig — the optional inbound
    notification declaration (ADR-0030). Entries without it behave exactly as
    before."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    notification: InboundNotificationChannel


class HealthConfig(BaseModel):
    """Contract › HealthConfig."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    path: str
    intervalMinutes: int = Field(default=5, ge=1, le=1440)


class PollStatusConfig(BaseModel):
    """Contract › PollStatusConfig."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    method: Literal["GET"] = "GET"
    path: str
    responseMapping: str | None = None


class Operation(BaseModel):
    """Contract › IntegrationSystemOperation."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    name: str
    transport: Literal["rest", "queue"] = "rest"
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"] | None = None
    path: str | None = None
    #: ADR-0018: maps each ``{name}`` placeholder in ``path`` to the payload
    #: field name the hub reads the value from at invoke time. Typed ``Any``
    #: so a non-string value reaches the save-time check (``_check_path_params``)
    #: and is rejected ``400`` naming the offending operation, instead of a
    #: generic schema error.
    pathParams: dict[str, Any] | None = None
    #: ADR-0025: maps each query-parameter name to the payload field name the
    #: hub reads the value from at invoke time. Typed ``Any`` so a non-string
    #: value reaches the save-time check (``_check_query_params``) and is
    #: rejected ``400`` naming the offending operation.
    queryParams: dict[str, Any] | None = None
    completion: Literal["sync", "callback", "poll"]
    requestMapping: str | None = None
    responseMapping: str | None = None
    externalRefPath: str | None = None
    status: PollStatusConfig | None = None


class SystemCreate(BaseModel):
    """Contract › IntegrationSystemCreate."""

    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    id: str
    name: str = Field(min_length=1)
    description: str | None = None
    #: ``agreement`` (add-intake-routing-and-agreement) marks a system that
    #: serves TMF651 Agreements — the agreement path reads it at order intake.
    kind: Literal["fulfillment", "billing", "inventory", "party", "cpq", "agreement"]
    mode: Literal["simulator", "live"]
    baseUrl: str
    auth: SystemAuth
    callback: SystemCallback
    timeouts: Timeouts
    retry: RetryPolicy
    rateLimit: RateLimit
    operations: list[Operation] = Field(min_length=1)
    health: HealthConfig
    queue: QueueConfig | None = None
    #: The optional inbound-notification declaration (add-appointment-flowback,
    #: D2) — patchable like every other object field (replaced wholesale; a
    #: subsequent delivery reads the new registry version with no deploy).
    inbound: InboundNotificationConfig | None = None


# --------------------------------------------------------------------------
# Save-time validation
# --------------------------------------------------------------------------


def _check_inline_secrets(config: dict[str, Any], *, where: str) -> None:
    for key in config:
        if key in _INLINE_SECRET_KEYS:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InlineSecretValue",
                message=f"{where} carries an inline secret value; reference secrets by ARN only",
            )


def _check_secret_arn(arn: str | None, *, system_id: str, where: str) -> None:
    """SR-02: mirror the IAM ``GetSecretValue`` grant exactly — the ARN must
    sit under the full namespaced prefix
    ``arn:aws:secretsmanager:<region>:<account>:secret:galaxy/dev/integration-hub/registry/<systemId>/``
    (the grant is prefix-based; the old substring check let a namespace
    embedded **mid-string** — e.g. ``…:secret:evil/galaxy/dev/…`` — pass the
    app check only to fail IAM at fetch time). The region comes from
    ``HubConfig``; when the account id is not configured the account segment
    accepts any 12-digit id (the same fallback the queue-destination check
    uses — IAM remains the real boundary)."""
    if arn is None:
        return
    config = deps.get_config()
    account_part = (
        re.escape(config.aws_account_id) if config.aws_account_id else r"[0-9]{12}"
    )
    pattern = re.compile(
        rf"^arn:aws:secretsmanager:{re.escape(config.aws_region)}:{account_part}"
        rf":secret:galaxy/dev/integration-hub/registry/{re.escape(system_id)}/.+$"
    )
    if not pattern.match(arn):
        raise _invalid(
            where,
            f"secretArn must live in the hub-managed namespace "
            f"galaxy/dev/integration-hub/registry/{system_id}/ "
            f"(arn:aws:secretsmanager:{config.aws_region}:<account>:secret:"
            f"galaxy/dev/integration-hub/registry/{system_id}/<name>)",
        )


def _check_token_url_pinned(url: str, *, base_host: str, where: str) -> None:
    """F-04: the token/introspection endpoint is pinned to the registered host."""
    try:
        target = ssrf.parse_url(url)
    except ssrf.SsrfBlockedError as exc:
        raise _invalid(
            where, f"tokenUrl is not a valid https URL ({exc.reason})"
        ) from exc
    if target.host != base_host:
        raise _invalid(where, "tokenUrl must be on the entry's registered baseUrl host")


def _check_queue_destination(destination: str, *, queue_type: str) -> None:
    """F-02: the account/region-pinned ``galaxy-*`` destination rule."""
    config = deps.get_config()
    if queue_type == "sqs":
        if destination.startswith(("https://", "http://")):
            raise _invalid(
                "queue.destination",
                "an SQS queue URL is rejected — the hub derives the URL from the queue ARN",
            )
        account_part = (
            f"{config.aws_account_id}:" if config.aws_account_id else r"[0-9]{12}:"
        )
        pattern = re.compile(
            rf"^arn:aws:sqs:{re.escape(config.aws_region)}:{account_part}"
            r"galaxy-[A-Za-z0-9_-]+$"
        )
        if not pattern.match(destination):
            raise _invalid(
                "queue.destination",
                f"must be the queue ARN arn:aws:sqs:{config.aws_region}:<account>:galaxy-<name>",
            )
    else:
        if not re.match(r"^galaxy-[A-Za-z0-9_-]+$", destination):
            raise _invalid(
                "queue.destination", "an EventBridge bus name must match galaxy-<name>"
            )


def _check_mapping_ref(
    ref: str | None, *, system_id: str, where: str, require_prefix: bool = False
) -> None:
    """A mapping ref is a bare mapping id or ``<systemId>/<mappingId>``; the
    systemId part (when present) must be this entry's id.

    An inbound notification declaration (``require_prefix=True``, RC-2 /
    m-2204) MUST use the prefixed form: ``hub_mapping.id`` is globally unique,
    so a bare forward-looking ref could later resolve another system's mapping
    (delivery-time resolution matches by mapping id alone). Operation refs
    keep accepting a bare id as delivered."""
    if ref is None:
        return
    if "/" in ref:
        ref_system, _, ref_id = ref.partition("/")
        if ref_system != system_id or not _MAPPING_REF_RE.match(ref_id):
            raise _invalid(
                where, "mapping ref must be <systemId>/<mappingId> of this system"
            )
    elif require_prefix:
        raise _invalid(
            where,
            "mapping ref must use the prefixed form "
            f"'{system_id}/<mappingId>' (a bare mapping id is not allowed)",
        )
    elif not _MAPPING_REF_RE.match(ref):
        raise _invalid(where, "mapping ref must be a kebab-case mapping id")


#: ADR-0018: a ``{name}`` placeholder in an operation's path.
_PATH_PLACEHOLDER_RE = re.compile(r"\{([^{}]+)\}")


def _check_path_params(operation: Operation, *, where: str) -> None:
    """ADR-0018 save-time validation of an operation's ``pathParams`` against
    its ``path`` placeholders. Rejects ``400 InvalidInput`` naming the
    offending operation when:

    - the path contains a ``{name}`` with no matching ``pathParams`` entry;
    - a ``pathParams`` value is not a non-empty payload field name;
    - a ``pathParams`` entry has no placeholder in the path (orphan);
    - ``pathParams`` is declared on an operation with no path (queue transport).

    Operations whose path has no placeholder and declare no ``pathParams`` are
    untouched (backward compatible)."""
    path = operation.path
    if path is None:
        # A rest operation always has a path; a queue transport has none (the
        # caller rejects pathParams there before this runs). Defensive guard.
        if operation.pathParams is not None:
            raise _invalid(
                where, "pathParams requires an operation path (rest transport only)"
            )
        return
    placeholders = set(_PATH_PLACEHOLDER_RE.findall(path))
    path_params = operation.pathParams or {}
    declared = set(path_params)
    for name in sorted(placeholders - declared):
        raise _invalid(
            where,
            f"path placeholder '{name}' has no matching pathParams entry",
        )
    for name in sorted(declared - placeholders):
        raise _invalid(
            where,
            f"pathParams entry '{name}' has no matching placeholder in the path",
        )
    for name, field in path_params.items():
        if not isinstance(field, str) or not field:
            raise _invalid(
                where, f"pathParams '{name}' must be a non-empty payload field name"
            )


#: ADR-0025 / SR-TM-2: a ``queryParams`` **name** — names enter the URL raw,
#: so the charset and length are bounded at save time (defense-in-depth).
_QUERY_PARAM_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _check_query_params(operation: Operation, *, where: str) -> None:
    """ADR-0025 save-time validation of an operation's ``queryParams``,
    mirroring :func:`_check_path_params`. Rejects ``400 InvalidInput`` naming
    the offending operation when:

    - a ``queryParams`` value is not a non-empty payload field name;
    - a ``queryParams`` **name** does not match ``^[A-Za-z0-9._-]{1,64}$``
      (names enter the URL raw — the SR-TM-2 charset bound; dotted names like
      ``productSpecification.id`` remain expressible);
    - ``queryParams`` is declared on an operation with no path (queue
      transport).

    Operations that declare no ``queryParams`` are untouched (backward
    compatible)."""
    if operation.queryParams is None:
        return
    if operation.path is None:
        raise _invalid(
            where, "queryParams requires an operation path (rest transport only)"
        )
    for name, field in operation.queryParams.items():
        if not _QUERY_PARAM_NAME_RE.match(name):
            raise _invalid(
                where,
                f"queryParams name '{name}' must match "
                "^[A-Za-z0-9._-]{1,64}$ (names enter the URL raw)",
            )
        if not isinstance(field, str) or not field:
            raise _invalid(
                where, f"queryParams '{name}' must be a non-empty payload field name"
            )


def validate_entry_payload(
    payload: dict[str, Any],
    *,
    model: type[SystemCreate] | None = None,
) -> SystemCreate:
    """Parse + validate the full entry shape (create or the merged patch)."""
    model_cls = model or SystemCreate
    # Inline secret values (D12) — checked on the **raw** payload before the
    # closed-schema parse (an inline value is a distinct 400 reason, not a
    # generic "extra field" violation).
    for where in ("auth", "callback"):
        section = payload.get(where)
        if isinstance(section, dict):
            _check_inline_secrets(section, where=where)
    try:
        entry = model_cls.model_validate(payload)
    except ValidationError as exc:
        first = exc.errors()[0]
        field = ".".join(str(part) for part in first.get("loc", ())) or "body"
        raise _invalid(field, first.get("msg", "invalid value")) from exc

    system_id = entry.id

    # Auth-type conditional requirements.
    auth = entry.auth
    if auth.type == "api-key" and (auth.headerName is None or auth.secretArn is None):
        raise _invalid("auth", "api-key requires headerName and secretArn")
    if auth.type == "basic" and auth.secretArn is None:
        raise _invalid("auth", "basic requires secretArn")
    if auth.type == "oauth2-client-credentials" and (
        auth.tokenUrl is None or auth.secretArn is None
    ):
        raise _invalid(
            "auth", "oauth2-client-credentials requires tokenUrl and secretArn"
        )
    _check_secret_arn(auth.secretArn, system_id=system_id, where="auth.secretArn")

    # baseUrl: https-only + SSRF save-time validation (steps 1–4, no request).
    try:
        base = ssrf.parse_url(entry.baseUrl)
    except ssrf.SsrfBlockedError as exc:
        raise _invalid("baseUrl", f"not a valid https endpoint ({exc.reason})") from exc
    try:
        ssrf.validate_url(
            entry.baseUrl,
            registered_host=base.host,
            resolver=deps.get_resolver(),
        )
    except ssrf.SsrfBlockedError as exc:
        raise TmfApiError(
            TmfErrorKind.VALIDATION, reason="SsrfBlocked", message=exc.reason
        ) from exc

    # F-04: token endpoints pinned to the registered host.
    if auth.tokenUrl is not None:
        _check_token_url_pinned(
            auth.tokenUrl, base_host=base.host, where="auth.tokenUrl"
        )

    # Callback verification requirements.
    callback = entry.callback
    if callback.verification == "hmac-sha256" and callback.secretArn is None:
        raise _invalid("callback", "hmac-sha256 verification requires secretArn")
    if callback.verification == "oauth-bearer" and callback.tokenUrl is None:
        raise _invalid("callback", "oauth-bearer verification requires tokenUrl")
    _check_secret_arn(
        callback.secretArn, system_id=system_id, where="callback.secretArn"
    )
    if callback.tokenUrl is not None:
        _check_token_url_pinned(
            callback.tokenUrl, base_host=base.host, where="callback.tokenUrl"
        )

    # Retry policy durations.
    if not _ISO_DURATION_RE.match(entry.retry.initialInterval):
        raise _invalid(
            "retry.initialInterval", "must be an ISO 8601 duration (PT#S/PT#M)"
        )
    if not _ISO_DURATION_RE.match(entry.retry.maxInterval):
        raise _invalid("retry.maxInterval", "must be an ISO 8601 duration (PT#S/PT#M)")

    # Health path.
    if not entry.health.path.startswith("/"):
        raise _invalid("health.path", "must start with /")

    # Queue config + operations.
    if entry.queue is not None:
        if entry.queue.type == "eventbridge" and entry.queue.detailType is None:
            raise _invalid("queue.detailType", "eventbridge requires detailType")
        _check_queue_destination(entry.queue.destination, queue_type=entry.queue.type)

    seen_names: set[str] = set()
    for operation in entry.operations:
        if not _OPERATION_NAME_RE.match(operation.name):
            raise _invalid("operations.name", "must be an alphanumeric operation name")
        if operation.name in seen_names:
            raise _invalid("operations.name", f"duplicate operation '{operation.name}'")
        seen_names.add(operation.name)
        if operation.transport == "rest":
            if operation.method is None or operation.path is None:
                raise _invalid(
                    f"operations.{operation.name}", "rest requires method and path"
                )
            if not operation.path.startswith("/"):
                raise _invalid(f"operations.{operation.name}.path", "must start with /")
            # ADR-0018: pathParams must match the path's placeholders.
            _check_path_params(
                operation, where=f"operations.{operation.name}.pathParams"
            )
            # ADR-0025: queryParams names/fields are save-time validated
            # (names enter the URL raw — the SR-TM-2 charset bound).
            _check_query_params(
                operation, where=f"operations.{operation.name}.queryParams"
            )
        else:
            # A queue transport has no path; pathParams is meaningless there.
            if operation.pathParams is not None:
                raise _invalid(
                    f"operations.{operation.name}.pathParams",
                    "pathParams requires a rest operation with a path",
                )
            # ADR-0025: a queue transport may not declare queryParams.
            if operation.queryParams is not None:
                raise _invalid(
                    f"operations.{operation.name}.queryParams",
                    "queryParams requires a rest operation with a path",
                )
            if entry.queue is None:
                raise _invalid(
                    f"operations.{operation.name}",
                    "queue transport requires the entry's queue configuration",
                )
        if (
            operation.completion in ("callback", "poll")
            and not operation.externalRefPath
        ):
            raise _invalid(
                f"operations.{operation.name}",
                "callback/poll operations require externalRefPath",
            )
        if operation.externalRefPath:
            # SR-01: compile-validate the ref-extraction expression at save
            # time, like mapping expressions — the receiver/invoke/poll
            # evaluation paths must never meet a non-compilable path (a raw
            # InvalidMappingExpressionError there would surface as a 500).
            try:
                mappings.compile_expression(operation.externalRefPath)
            except mappings.InvalidMappingExpressionError as exc:
                raise _invalid(
                    f"operations.{operation.name}.externalRefPath",
                    f"externalRefPath does not compile: {exc}",
                ) from exc
        if operation.completion == "poll" and operation.status is None:
            raise _invalid(
                f"operations.{operation.name}", "poll operations require status"
            )
        if operation.status is not None and not operation.status.path.startswith("/"):
            raise _invalid(
                f"operations.{operation.name}.status.path", "must start with /"
            )
        _check_mapping_ref(
            operation.requestMapping,
            system_id=system_id,
            where=f"operations.{operation.name}.requestMapping",
        )
        _check_mapping_ref(
            operation.responseMapping,
            system_id=system_id,
            where=f"operations.{operation.name}.responseMapping",
        )
    # The inbound declaration's mapping ref (add-appointment-flowback, D2):
    # the prefixed ``<systemId>/<mappingId>`` form is required (RC-2 / m-2204
    # — a bare forward-looking ref could later resolve another system's
    # globally-unique mapping id); the direction/existence check runs in the
    # mutation transaction (:func:`_check_inbound_mapping` — it needs the
    # mapping row).
    if entry.inbound is not None:
        _check_mapping_ref(
            entry.inbound.notification.mapping,
            system_id=system_id,
            where="inbound.notification.mapping",
            require_prefix=True,
        )
    return entry


def _check_inbound_mapping(conn: Any, *, system_id: str, ref: str) -> None:
    """The inbound declaration's save-time direction check (contract ›
    InboundNotificationConfig): when the referenced mapping **exists**, it
    must be a mapping of this system whose ``direction`` is ``notification`` —
    else ``400 InvalidInput``.

    The ref is always prefixed ``<systemId>/<mappingId>`` (enforced by
    :func:`_check_mapping_ref` with ``require_prefix=True``, RC-2 / m-2204),
    so the resolved mapping id cannot later belong to another system.

    A mapping that does not exist yet is accepted: a mapping can only be
    created **after** its system exists (``create_mapping`` requires a live
    registry entry), so a create/patch carrying the declaration necessarily
    precedes the mapping's creation — the contract's own create example
    (``ext-sched``) declares ``ext-sched/appointment-notification`` before it
    exists. Delivery-time resolution (``resolve_active_mapping``) is the
    enforcement point for a missing or non-active mapping (400
    ``InvalidNotificationPayload`` + audit)."""
    mapping_id = ref.split("/", 1)[1] if "/" in ref else ref
    rows = repository.list_mappings(conn, mapping_id=mapping_id, limit=1)
    if not rows:
        return
    row = rows[0]
    if row["system_id"] != system_id or row["direction"] != "notification":
        raise _invalid(
            "inbound.notification.mapping",
            "must reference a mapping of this system whose direction is notification",
        )


def _entry_row(entry: SystemCreate) -> dict[str, Any]:
    """The repository row shape (snake_case columns)."""
    return {
        "id": entry.id,
        "name": entry.name,
        "description": entry.description,
        "kind": entry.kind,
        "mode": entry.mode,
        "base_url": entry.baseUrl,
        "auth": entry.auth.model_dump(exclude_none=True),
        "callback": entry.callback.model_dump(exclude_none=True),
        "timeouts": entry.timeouts.model_dump(),
        "retry": entry.retry.model_dump(),
        "rate_limit": entry.rateLimit.model_dump(),
        "operations": [op.model_dump(exclude_none=True) for op in entry.operations],
        "health": entry.health.model_dump(exclude_none=True),
        "queue": entry.queue.model_dump(exclude_none=True) if entry.queue else None,
        "inbound": (
            entry.inbound.model_dump(exclude_none=True) if entry.inbound else None
        ),
    }


# --------------------------------------------------------------------------
# Resource serialization (TMF630)
# --------------------------------------------------------------------------


def to_resource(row: dict[str, Any]) -> dict[str, Any]:
    """The TMF630 resource shape (contract › IntegrationSystem)."""
    resource: dict[str, Any] = {
        "id": row["id"],
        "href": f"{API_BASE_PATH}/integrationSystem/{row['id']}",
        "@type": "IntegrationSystem",
        "name": row["name"],
        "kind": row["kind"],
        "mode": row["mode"],
        "baseUrl": row["base_url"],
        "auth": row["auth"],
        "callback": row["callback"],
        "timeouts": row["timeouts"],
        "retry": row["retry"],
        "rateLimit": row["rate_limit"],
        "operations": row["operations"],
        "health": row["health"],
        "version": row["current_version"],
        "healthStatus": row["health_status"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
    }
    if row.get("description") is not None:
        resource["description"] = row["description"]
    if row.get("queue") is not None:
        resource["queue"] = row["queue"]
    if row.get("inbound") is not None:
        resource["inbound"] = row["inbound"]
    if row.get("health_checked_at") is not None:
        resource["healthCheckedAt"] = row["health_checked_at"]
    return resource


def apply_fields(resource: dict[str, Any], fields: str | None) -> dict[str, Any]:
    """Top-level-only ``fields=`` selection (TMF630)."""
    if not fields:
        return resource
    wanted = {part.strip() for part in fields.split(",") if part.strip()}
    selected = {key: value for key, value in resource.items() if key in wanted}
    # The TMF identity fields are always present.
    for key in ("id", "href", "@type"):
        if key in resource:
            selected[key] = resource[key]
    return selected


# --------------------------------------------------------------------------
# Service functions
# --------------------------------------------------------------------------


def _is_unique_violation(exc: BaseException) -> bool:
    """True for a duplicate-key violation (SQLSTATE 23505) — the real
    psycopg error **and** the test fake's equivalent (attribute-based
    detection, the ``galaxy_common.tmf.map_exception`` pattern)."""
    return getattr(exc, "sqlstate", None) == "23505"


def create_system(payload: dict[str, Any], *, actor: str) -> dict[str, Any]:
    """Create a registry entry (version 1) + its audit row in one transaction.

    A **soft-deleted** id is revived instead of conflicting (IH-8.4-2): the
    deleted row still occupies the ``hub_system`` PK, so recreation replaces
    its content and clears ``deleted_at`` (the audit trail keeps the full
    history). A duplicate of a **live** id remains 409 StateConflict.
    """
    entry = validate_entry_payload(payload)
    row = _entry_row(entry)

    def work(conn: Any) -> dict[str, Any] | None:
        if entry.inbound is not None:
            _check_inbound_mapping(
                conn, system_id=entry.id, ref=entry.inbound.notification.mapping
            )
        repository.create_system(conn, entry=row, actor=actor)
        return repository.load_system(conn, entry.id)

    try:
        created = db.transaction(work, provider=deps.get_provider())
    except Exception as exc:
        if _is_unique_violation(exc):
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="StateConflict",
                message=f"a registry entry with id '{entry.id}' already exists",
            ) from exc
        raise
    if created is None:  # pragma: no cover — the insert just committed
        raise RuntimeError("registry entry vanished after insert")
    return to_resource(created)


def get_system(system_id: str, *, fields: str | None = None) -> dict[str, Any]:
    """Read the live entry (404 when unknown/deleted)."""

    def work(conn: Any) -> dict[str, Any] | None:
        return repository.load_system(conn, system_id)

    row = db.transaction(work, provider=deps.get_provider())
    if row is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            reason="NotFound",
            message=f"no live registry entry '{system_id}'",
        )
    return apply_fields(to_resource(row), fields)


def patch_system(
    system_id: str, patch: dict[str, Any], *, actor: str
) -> dict[str, Any]:
    """PATCH against the closed allow-list; every accepted patch writes a
    new immutable version (the audit row carries actor + changed fields)."""
    unknown = set(patch) - PATCH_ALLOW_LIST
    if unknown:
        raise _invalid(min(unknown), "is not a mutable field (closed allow-list)")
    for key, value in patch.items():
        if value is None:
            raise _invalid(key, "null is rejected (merge-patch)")

    def work(conn: Any) -> dict[str, Any] | None:
        current = repository.load_system(conn, system_id)
        if current is None:
            return None
        # Merge the patch onto the current entry and re-validate the whole
        # shape (a mode switch or endpoint change re-runs every save-time
        # check, including the SSRF guard on the new baseUrl).
        merged: dict[str, Any] = {
            "id": current["id"],
            "name": current["name"],
            "description": current.get("description"),
            "kind": current["kind"],
            "mode": current["mode"],
            "baseUrl": current["base_url"],
            "auth": current["auth"],
            "callback": current["callback"],
            "timeouts": current["timeouts"],
            "retry": current["retry"],
            "rateLimit": current["rate_limit"],
            "operations": current["operations"],
            "health": current["health"],
            "queue": current.get("queue"),
            "inbound": current.get("inbound"),
        }
        merged.update(patch)
        entry = validate_entry_payload(merged)
        row = _entry_row(entry)
        fields = {key: row[_column_for(key)] for key in patch}
        if entry.inbound is not None:
            _check_inbound_mapping(
                conn,
                system_id=system_id,
                ref=entry.inbound.notification.mapping,
            )
        if not repository.update_system(
            conn, system_id=system_id, fields=fields, actor=actor
        ):
            return None
        return repository.load_system(conn, system_id)

    updated = db.transaction(work, provider=deps.get_provider())
    if updated is None:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            reason="NotFound",
            message=f"no live registry entry '{system_id}'",
        )
    return to_resource(updated)


def _column_for(field: str) -> str:
    """The repository column for a patchable field."""
    return {
        "name": "name",
        "description": "description",
        "mode": "mode",
        "baseUrl": "base_url",
        "auth": "auth",
        "callback": "callback",
        "timeouts": "timeouts",
        "retry": "retry",
        "rateLimit": "rate_limit",
        "operations": "operations",
        "health": "health",
        "queue": "queue",
        "inbound": "inbound",
    }[field]


def delete_system(system_id: str, *, actor: str) -> None:
    """Soft delete (``deleted_at``) + the ``deleted`` audit version."""

    def work(conn: Any) -> bool:
        return repository.soft_delete_system(conn, system_id=system_id, actor=actor)

    deleted = db.transaction(work, provider=deps.get_provider())
    if not deleted:
        raise TmfApiError(
            TmfErrorKind.NOT_FOUND,
            reason="NotFound",
            message=f"no live registry entry '{system_id}'",
        )


def list_systems(
    *,
    kind: str | None = None,
    mode: str | None = None,
    offset: int = 0,
    limit: int = 50,
    fields: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Live entries with the kind/mode filters, paginated (totals included)."""

    def work(conn: Any) -> tuple[list[dict[str, Any]], int]:
        rows = repository.list_systems(
            conn, kind=kind, mode=mode, offset=offset, limit=limit
        )
        total = repository.count_systems(conn, kind=kind, mode=mode)
        return rows, total

    rows, total = db.transaction(work, provider=deps.get_provider())
    return [apply_fields(to_resource(row), fields) for row in rows], total


def list_system_versions(
    *, system_id: str, offset: int = 0, limit: int = 50
) -> tuple[list[dict[str, Any]], int]:
    """The audit trail: immutable versions, newest first (D6)."""

    def work(conn: Any) -> tuple[list[dict[str, Any]], int]:
        rows = repository.list_system_versions(
            conn, system_id=system_id, offset=offset, limit=limit
        )
        total = repository.count_system_versions(conn, system_id=system_id)
        return rows, total

    rows, total = db.transaction(work, provider=deps.get_provider())
    versions = [
        {
            "systemId": row["system_id"],
            "version": row["version"],
            "action": row["action"],
            "actor": row["actor"],
            "changedFields": row["changed_fields"],
            "createdAt": row["created_at"],
            "snapshot": row["snapshot"],
        }
        for row in rows
    ]
    return versions, total

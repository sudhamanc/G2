"""Pure domain logic for model-registry (design §3/§4/§5 — tasks 3.1–3.3).

- the **field validation** rules (missing base URL, unknown auth type,
  non-positive timeout/max tokens → 400 naming the field), the
  ``secretReference`` shape validation and the **credential-value refusal**
  (a raw value in place of or alongside a reference → 400, never stored or
  echoed — T-1), the ``name``/``state``/``agent`` immutability rules and the
  unknown-field rejection (T-5);
- the **cycle-safe fallback walk** (D6/T-8): the ``name → fallback → …`` walk
  with a visited set, self-reference rejection and the cycle report;
- the **resolution sequence** (D2/D3): look up by name, the three
  distinguishable failures, the ``DescribeSecret`` existence check (never the
  value — R1/R3) and the runtime configuration;
- the **connectivity probe** (D7/D12, R2/T-2/T-4): the SSRF guard before any
  socket connect, the bounded one-attempt authenticated provider call, and
  the fixed-reason result — the fetched credential value never enters a log,
  error, response or trace and is released after the probe;
- the **audit diff** helpers (changed fields, stringified — a
  ``secretReference`` change records the old/new reference identifiers, never
  a value — T-6);
- the **TMF error-mapping rules** (design §12) as factory functions.
"""

from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import ssl
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from botocore.exceptions import ClientError
from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "AUTH_TYPES",
    "PROBE_REASONS",
    "STATES",
    "SsrfBlockedError",
    "changed_field",
    "conflict",
    "forbidden",
    "invalid_input",
    "iso",
    "missing_idempotency_key",
    "not_found",
    "policy_unavailable",
    "profile_changed_fields",
    "profile_deactivated",
    "profile_not_found",
    "resolve_runtime_configuration",
    "secret_reference_missing",
    "secret_store_unavailable",
    "set_profile_state_error",
    "test_profile_connectivity",
    "validate_fallback_acyclicity",
    "validate_patch_fields",
    "validate_profile_fields",
    "validate_secret_reference",
]

#: The closed authType enum (contract › ModelProfile.authType — deliberately
#: closed; adding an auth type is a contract change, design §1).
AUTH_TYPES: tuple[str, ...] = ("apiKey", "oauth2ClientCredentials")

#: The profile states (contract › ModelProfile.state).
STATES: tuple[str, ...] = ("active", "inactive")

#: The fixed connectivity-probe reasons (D7/T-2 — a fixed set, never
#: provider error text and never anything alongside a credential value).
PROBE_REASONS: tuple[str, ...] = (
    "timeout",
    "authenticationFailed",
    "unreachable",
    "providerError",
    "secretReferenceMissing",
)

#: The profile's mutable fields (contract › ModelProfileUpdate) mapped to
#: their ``model_registry_profile`` columns. ``name`` and ``state`` are
#: immutable through PATCH (D8/T-5).
PROFILE_MUTABLE_FIELDS: dict[str, str] = {
    "provider": "provider",
    "baseUrl": "base_url",
    "modelId": "model_id",
    "authType": "auth_type",
    "secretReference": "secret_reference",
    "timeoutSeconds": "timeout_seconds",
    "maxTokens": "max_tokens",
    "fallbackProfileName": "fallback_profile_name",
}

#: A profile lookup by name (the fallback walk's step — returns the row or
#: None; injectable so the walk is unit-testable without a database).
ProfileLookup = Callable[[str], dict[str, Any] | None]

#: The Secrets Manager ARN shape (a structural reference — never a value).
_SECRET_ARN_RE = re.compile(
    r"arn:aws:secretsmanager:[a-z0-9-]+:[0-9]{12}:secret:[A-Za-z0-9/._+=@-]+",
    re.IGNORECASE,
)

#: The maximum length of a secret reference (ARN or name).
_SECRET_REFERENCE_MAX_LEN = 2048


# --------------------------------------------------------------------------
# TMF error-mapping rules (design §12)
# --------------------------------------------------------------------------


def invalid_input(message: str) -> TmfApiError:
    """400 ``InvalidInput`` — the message names the offending field/reference
    and **never carries a secret value** (T-1)."""
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput", message=message)


def missing_idempotency_key() -> TmfApiError:
    """400 ``MissingIdempotencyKey`` — a command without its required key."""
    return TmfApiError(
        TmfErrorKind.VALIDATION,
        reason="MissingIdempotencyKey",
        message="Idempotency-Key header is required for this command",
    )


def not_found(resource: str, identifier: str) -> TmfApiError:
    """404 ``NotFound`` — the message **names the id**; nothing invented."""
    return TmfApiError(
        TmfErrorKind.NOT_FOUND,
        message=f"No {resource} with id '{identifier}'",
    )


def profile_not_found(name: str) -> TmfApiError:
    """404 ``ProfileNotFound`` — resolution of an unknown profile name
    (distinguishable failure 1 of 3, design §3)."""
    return TmfApiError(
        TmfErrorKind.NOT_FOUND,
        reason="ProfileNotFound",
        message=f"Model profile '{name}' not found",
    )


def profile_deactivated(name: str) -> TmfApiError:
    """409 ``ProfileDeactivated`` — resolution of a deactivated profile
    (distinguishable failure 2 of 3, design §3)."""
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="ProfileDeactivated",
        message=f"Model profile '{name}' is deactivated",
    )


def secret_reference_missing(name: str, reference: str) -> TmfApiError:
    """409 ``SecretReferenceMissing`` — resolution of a profile whose
    referenced secret no longer exists (distinguishable failure 3 of 3; the
    message names the profile **and** the missing reference — the reference
    is an identifier, never a value)."""
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT,
        reason="SecretReferenceMissing",
        message=(f"Model profile '{name}' references missing secret '{reference}'"),
    )


def conflict(message: str) -> TmfApiError:
    """409 ``Conflict`` — a duplicate natural key or a state conflict (the
    message names the existing/referencing record)."""
    return TmfApiError(TmfErrorKind.STATE_CONFLICT, reason="Conflict", message=message)


def forbidden(message: str = "Access denied by policy") -> TmfApiError:
    """403 ``Forbidden`` — a Cedar deny (the helper audits it); no data."""
    return TmfApiError(TmfErrorKind.AUTHORIZATION, message=message)


def policy_unavailable() -> TmfApiError:
    """503 ``PolicyServiceUnavailable`` — fail closed (the helper audits it)."""
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="PolicyServiceUnavailable",
        message="Authorization decision unavailable; request denied",
    )


def secret_store_unavailable() -> TmfApiError:
    """503 — an inaccessible-but-present secret (permissions/throttle) at
    resolution: contained, **no model call** (design §12 downstream mapping)."""
    return TmfApiError(
        TmfErrorKind.DOWNSTREAM_UNAVAILABLE,
        reason="SecretStoreUnavailable",
        message="The secret store could not be reached",
    )


def set_profile_state_error(name: str, state: str) -> TmfApiError:
    """409 — activate/deactivate of a profile already in the target state."""
    return conflict(f"Model profile '{name}' is already {state}")


# --------------------------------------------------------------------------
# Field validation (task 3.1 — design §4, D8)
# --------------------------------------------------------------------------


def iso(value: Any) -> str | None:
    """A timestamp (or any value) as an ISO string, ``None`` passthrough."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _is_https_url(value: str) -> bool:
    """True for an ``https://`` URL with a host (contract › baseUrl: an HTTPS
    URI)."""
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.hostname)


def validate_profile_fields(
    *,
    name: str,
    provider: str,
    base_url: str,
    model_id: str,
    auth_type: str,
    secret_reference: str,
    timeout_seconds: int,
    max_tokens: int,
    secret_prefix: str = "galaxy-model-",
) -> None:
    """The field rules (design §4): a missing base URL, an unknown auth type
    or a non-positive timeout/max tokens is a 400 **naming the field**. The
    ``secretReference`` shape is validated here too (T-1), scoped by
    ``secret_prefix`` (design §11 ``GALAXY_MODEL_SECRET_PREFIX`` — the
    handlers pass the configured prefix; the default is the platform name
    prefix)."""
    if not name.strip():
        raise invalid_input("name is required")
    if not provider.strip():
        raise invalid_input("provider is required")
    if not base_url.strip() or not _is_https_url(base_url):
        raise invalid_input("baseUrl is required and must be an https URI")
    if not model_id.strip():
        raise invalid_input("modelId is required")
    if auth_type not in AUTH_TYPES:
        raise invalid_input(f"authType must be one of {', '.join(AUTH_TYPES)}")
    if (
        not isinstance(timeout_seconds, int)
        or isinstance(timeout_seconds, bool)
        or timeout_seconds <= 0
    ):
        raise invalid_input("timeoutSeconds must be a positive integer")
    if (
        not isinstance(max_tokens, int)
        or isinstance(max_tokens, bool)
        or max_tokens <= 0
    ):
        raise invalid_input("maxTokens must be a positive integer")
    validate_secret_reference(secret_reference, prefix=secret_prefix)


def validate_secret_reference(value: str, prefix: str = "galaxy-model-") -> None:
    """The ``secretReference`` shape validation and the **credential-value
    refusal** (T-1): the reference must be a Secrets Manager secret ARN or a
    secret name carrying the platform prefix — anything else (a raw credential
    value in place of a reference) is a 400. The submitted value is **never
    echoed** in the message, stored or logged.

    ``prefix`` is the platform model-secret prefix (design §11
    ``GALAXY_MODEL_SECRET_PREFIX``); an ARN prefix's ``secret:`` tail is the
    name prefix.
    """
    name: str | None = None
    if _SECRET_ARN_RE.fullmatch(value):
        name = value.split(":secret:", 1)[1]
    elif (
        not value.startswith("arn:")
        and "\n" not in value
        and len(value) <= _SECRET_REFERENCE_MAX_LEN
    ):
        name = value
    tail = prefix.split("secret:", 1)[1] if "secret:" in prefix else prefix
    if name is None or not name.startswith(tail):
        raise invalid_input(
            "secretReference must be a platform secret reference "
            "(a Secrets Manager secret ARN or name), not a credential value"
        )


#: The immutable fields of a profile PATCH (D8/T-5): ``name`` is the stable
#: key agents and bindings reference; ``state`` changes only through the
#: dedicated activate/deactivate actions.
IMMUTABLE_PROFILE_PATCH_FIELDS: tuple[str, ...] = ("name", "state")

#: The immutable field of a binding PATCH (D5/T-5): the agent is the unique
#: natural key; a rebind changes ``profileName`` only.
IMMUTABLE_BINDING_PATCH_FIELDS: tuple[str, ...] = ("agent",)


def validate_patch_fields(
    payload: dict[str, Any],
    *,
    immutable: tuple[str, ...],
    allowed: frozenset[str],
) -> None:
    """The merge-patch field rules (T-5): an immutable field (``name``/
    ``state`` on a profile, ``agent`` on a binding) and an unknown field are
    each a 400 **naming the field**. (The closed pydantic models reject
    unknown fields at parse time; this is the explicit domain rule.)"""
    for key in payload:
        if key in immutable:
            raise invalid_input(f"'{key}' is immutable and cannot be patched")
        if key not in allowed:
            raise invalid_input(f"unknown field '{key}'")


# --------------------------------------------------------------------------
# Cycle-safe fallback walk (task 3.1 — design §4, D6/T-8)
# --------------------------------------------------------------------------


def validate_fallback_acyclicity(
    own_name: str,
    fallback: str | None,
    lookup: ProfileLookup,
) -> None:
    """Walk ``own_name → fallback → fallback's fallback → …`` and reject a
    declaration that would create a cycle (directly or transitively).

    - a fallback naming a **nonexistent** profile is a 400 naming it;
    - a **self-reference** (``fallback == own_name``) is rejected;
    - a walk that returns to an already-visited profile is a 400 reporting
      the cycle (e.g. ``fast → reasoning → fast``);
    - the walk is bounded by the visited set, so it **terminates** (T-8).
    """
    if fallback is None:
        return
    if fallback == own_name:
        raise invalid_input(
            f"fallbackProfileName would create a cycle: {own_name} → {own_name}"
        )
    visited: list[str] = [own_name]
    visited_set: set[str] = {own_name}
    current: str | None = fallback
    while current is not None:
        row = lookup(current)
        if row is None:
            raise invalid_input(
                f"fallbackProfileName '{current}' does not reference an existing profile"
            )
        # The visited set grows with the chain as it is walked, so a return
        # to ANY earlier profile (including the own name) is a cycle and the
        # walk always terminates (T-8).
        visited.append(current)
        visited_set.add(current)
        nxt = row.get("fallback_profile_name")
        if nxt is None:
            return  # the chain ends — acyclic
        if nxt in visited_set:
            cycle = " → ".join([*visited, nxt])
            raise invalid_input(f"fallbackProfileName would create a cycle: {cycle}")
        current = str(nxt)


# --------------------------------------------------------------------------
# Resolution sequence (task 3.2 — design §3, D2/D3)
# --------------------------------------------------------------------------

#: The ``DescribeSecret`` seam: raises ``botocore.exceptions.ClientError`` on
#: failure (the caller maps it); returns None on success. **Never the value**
#: (R1/R3 — existence/readability only).
DescribeSecret = Callable[[str], None]


def resolve_runtime_configuration(
    name: str,
    row: dict[str, Any] | None,
    *,
    describe_secret: DescribeSecret,
) -> dict[str, Any]:
    """The D3 sequence for ``resolveModelProfile`` (steps 2–5).

    ``row`` is the profile looked up by name (None when unknown). The three
    failure modes are distinguishable by status **and** ``reason``:
    ``404 ProfileNotFound`` / ``409 ProfileDeactivated`` /
    ``409 SecretReferenceMissing``. A missing secret maps to the 409; an
    inaccessible-but-present secret (permissions/throttle) maps to a contained
    503. Success returns the runtime configuration — **no credential value,
    no mutation, no model call**.
    """
    if row is None:
        raise profile_not_found(name)
    if str(row["state"]) != "active":
        raise profile_deactivated(name)
    reference = str(row["secret_reference"])
    try:
        describe_secret(reference)
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code == "ResourceNotFoundException":
            raise secret_reference_missing(name, reference) from None
        # Inaccessible-but-present (permissions/throttle): contained 503,
        # never a raw AWS error and never a model call (design §12).
        raise secret_store_unavailable() from None
    return {
        "profileName": str(row["name"]),
        "provider": str(row["provider"]),
        "baseUrl": str(row["base_url"]),
        "modelId": str(row["model_id"]),
        "authType": str(row["auth_type"]),
        "secretReference": reference,
        "timeoutSeconds": int(row["timeout_seconds"]),
        "maxTokens": int(row["max_tokens"]),
        "fallbackProfileName": (
            str(row["fallback_profile_name"])
            if row.get("fallback_profile_name") is not None
            else None
        ),
        "resolvedAt": datetime.now(UTC).isoformat(),
    }


# --------------------------------------------------------------------------
# Audit diff helpers (task 4.4 support — design §8, D10/T-6)
# --------------------------------------------------------------------------


def _stringify(value: Any) -> str | int | float | bool | None:
    """A changed-field value in the contract's shape (string/number/boolean/
    null). A ``secretReference`` change stringifies to the **reference
    identifier** — the registry never holds a value to stringify (T-6)."""
    if value is None:
        return None
    if isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def changed_field(field: str, old: Any, new: Any) -> dict[str, Any]:
    """One ``ChangedField`` entry (contract › ChangedField)."""
    return {"field": field, "oldValue": _stringify(old), "newValue": _stringify(new)}


def profile_changed_fields(
    before: dict[str, Any], after: dict[str, Any]
) -> list[dict[str, Any]]:
    """The changed mutable profile fields between two rows (the audit's
    ``changed_fields``; values stringified — reference identifiers only)."""
    changed: list[dict[str, Any]] = []
    for field, column in PROFILE_MUTABLE_FIELDS.items():
        old = before.get(column)
        new = after.get(column)
        if old != new:
            changed.append(changed_field(field, old, new))
    return changed


# --------------------------------------------------------------------------
# Connectivity probe (task 3.3 — design §5, D7/D12; R2/T-2/T-4)
# --------------------------------------------------------------------------


class SsrfBlockedError(Exception):
    """The provider URL/IP was rejected by the SSRF guard — **before any
    socket connect** (T-4). The message names the rejected property, never a
    resolved address beyond what the profile itself already holds."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"ssrf-blocked: {reason}")


#: The only accepted port for a provider endpoint (the integration-hub
#: pinned-client pattern, D12).
_ALLOWED_PORT = 443

#: The explicit deny prefix — 6to4: its embedded IPv4 can carry a blocked
#: address while passing every ``ipaddress`` property check.
_DENY_6TO4 = ipaddress.ip_network("2002::/16")

#: The resolver seam (``socket.getaddrinfo`` shape) — injectable for tests.
Resolver = Callable[[str, int], list[tuple[Any, ...]]]

#: The transport seam: ``(method, url, headers, timeout_s) -> status int``.
#: Raises ``TimeoutError`` / ``OSError`` / ``http.client.HTTPException`` on
#: failure. Injectable for tests; the production default is the pinned HTTPS
#: client below.
Transport = Callable[[str, str, dict[str, str], float], int]


def _parse_provider_url(url: str) -> tuple[str, int, str]:
    """Parse + scheme hardening (the integration-hub pattern, D12): https
    only, userinfo rejected, port 443 only. Returns ``(host, port, path)``."""
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise SsrfBlockedError("url is not parseable") from exc
    if parts.scheme != "https":
        raise SsrfBlockedError("only https provider endpoints are allowed")
    if (
        parts.username is not None
        or parts.password is not None
        or "@" in (parts.netloc or "")
    ):
        raise SsrfBlockedError("userinfo in a URL is rejected")
    if not parts.hostname:
        raise SsrfBlockedError("url carries no host")
    try:
        raw_port = parts.port
    except ValueError as exc:
        raise SsrfBlockedError("port is not a valid integer") from exc
    port = raw_port if raw_port is not None else _ALLOWED_PORT
    if port != _ALLOWED_PORT:
        raise SsrfBlockedError("only port 443 is allowed")
    path = parts.path or "/"
    if parts.query:
        path = f"{path}?{parts.query}"
    return parts.hostname.lower(), port, path


def _validate_ip(ip_str: str) -> None:
    """Reject private/loopback/link-local (incl. the cloud-metadata address
    169.254.169.254)/reserved/multicast/unspecified **and** the 6to4 deny
    prefix (T-4). IPv4-mapped forms are validated explicitly."""
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError as exc:
        raise SsrfBlockedError("resolved address is not an IP literal") from exc
    if ip.version == 6:
        if ip in _DENY_6TO4:
            raise SsrfBlockedError("6to4 addresses (2002::/16) are denied")
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            _validate_ip(str(mapped))
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    ):
        raise SsrfBlockedError("resolved address is in a blocked range")


def _resolve_and_validate(
    hostname: str, *, resolver: Resolver | None = None
) -> tuple[str, ...]:
    """Resolve the hostname and validate **all** resolved IPs (one bad IP
    rejects the whole call). Returns the validated IPs in resolution order —
    the caller connects to one of **them** (the pinned-client pattern). The
    guard runs **before any socket connect** (T-4)."""
    resolve: Resolver = resolver or socket.getaddrinfo
    try:
        infos = resolve(hostname, _ALLOWED_PORT)
    except (socket.gaierror, OSError) as exc:
        raise SsrfBlockedError("hostname does not resolve") from exc
    ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        ip = str(sockaddr[0])
        _validate_ip(ip)
        ips.append(ip)
    if not ips:
        raise SsrfBlockedError("hostname resolves to no addresses")
    return tuple(ips)


def _open_pinned_socket(
    host: str, port: int, ip: str, *, timeout_s: float
) -> ssl.SSLSocket:
    """Connect to the **validated IP** with SNI = the original hostname (the
    integration-hub pinned-client pattern, copied locally — model-registry
    cannot import integration-hub).

    Closing the DNS-rebinding TOCTOU (review-code-1/SEC-01): the OS cannot
    re-resolve between check and connect — the socket is opened against the
    address the guard validated, never a hostname that would trigger a second
    resolution. A fresh socket per call — no pooling, no keep-alive. The
    address family comes from the validated IP itself."""
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(timeout_s)
    try:
        sock.connect((ip, port))
    except OSError:
        sock.close()
        raise
    context = ssl.create_default_context()
    try:
        return context.wrap_socket(sock, server_hostname=host)
    except OSError:
        sock.close()
        raise


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """An HTTPS connection over an already-pinned, validated socket."""

    def __init__(self, host: str, sock: ssl.SSLSocket, timeout: float) -> None:
        super().__init__(host, timeout=timeout)
        self._pinned_sock = sock

    def connect(self) -> None:
        self.sock = self._pinned_sock


def _pinned_transport(
    method: str, url: str, headers: dict[str, str], timeout_s: float
) -> int:
    """The production transport: **one resolve-validate-pin** (review-code-1/
    review-code-6 — the guard and the connect share a single resolution, so
    the DNS-rebinding TOCTOU is closed: the socket connects to the validated
    IP with SNI/Host = the original hostname), **one attempt**, no redirects,
    no retries (D7: at most one attempt). The credential travels only in the
    request headers — never logged, never returned."""
    host, port, path = _parse_provider_url(url)
    ips = _resolve_and_validate(host)
    sock = _open_pinned_socket(host, port, ips[0], timeout_s=timeout_s)
    sock.settimeout(timeout_s)  # the read phase uses the same bound
    conn = _PinnedHTTPSConnection(host, sock, timeout=0.0)
    try:
        conn.request(method, path, headers=headers)
        response = conn.getresponse()
        response.read()  # drain; the body is never inspected or logged
        return int(response.status)
    finally:
        conn.close()


def _probe_result(
    profile_id: str,
    status: str,
    reason: str | None,
    tested_at: str,
) -> dict[str, Any]:
    """The ``ModelProfileTestResult`` resource (contract ›
    ModelProfileTestResult) — ``profile`` is a Reference by id; the result
    never carries a credential value."""
    result: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "href": f"/tmf-api/modelRegistryManagement/v1/modelProfile/{profile_id}/testResult",
        "@type": "ModelProfileTestResult",
        "profile": {
            "id": profile_id,
            "href": f"/tmf-api/modelRegistryManagement/v1/modelProfile/{profile_id}",
            "@type": "ModelProfile",
        },
        "status": status,
        "testedAt": tested_at,
    }
    if reason is not None:
        result["reason"] = reason
    return result


def test_profile_connectivity(
    row: dict[str, Any],
    *,
    secrets_client: Any,
    timeout_s: float,
    resolver: Resolver | None = None,
    transport: Transport | None = None,
) -> dict[str, Any]:
    """The bounded, admin-gated connectivity probe (D7) — **the R2/T-2
    build-verify obligation, the single highest-risk line in the component**.

    Sequence (design §5):

    1. ``DescribeSecret`` + ``GetSecretValue`` — the credential value is held
       **in memory only**: never logged, never echoed, never persisted, never
       returned (T-2);
    2. the SSRF guard validates the ``baseUrl`` **before any socket connect**
       (T-4);
    3. one minimal authenticated provider call (a models-list GET) under
       ``timeout_s``, **at most one attempt**, no customer data;
    4. the result is ``healthy`` (2xx) or ``unhealthy`` + a **fixed reason**
       from :data:`PROBE_REASONS` — the provider error text is never echoed
       alongside the credential;
    5. the value is released after the probe; the profile record is
       **unchanged** (no write anywhere in this function).
    """
    profile_id = str(row["id"])
    reference = str(row["secret_reference"])
    base_url = str(row["base_url"])
    auth_type = str(row["auth_type"])

    tested_at = datetime.now(UTC).isoformat()

    # 1. The secret: existence, then the value — in memory only (R2).
    try:
        secrets_client.describe_secret(SecretId=reference)
        secret_response = secrets_client.get_secret_value(SecretId=reference)
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code == "ResourceNotFoundException":
            return _probe_result(
                profile_id, "unhealthy", "secretReferenceMissing", tested_at
            )
        # An inaccessible secret store: contained unhealthy result (the probe
        # ran; the credential could not be fetched). Never echoes the error.
        return _probe_result(profile_id, "unhealthy", "unreachable", tested_at)

    value = str(secret_response["SecretString"])
    try:
        # 2. The SSRF guard — before any socket connect (T-4). With the
        #    injected test transport the guard runs here (a blocked URL must
        #    never reach the fake transport); in production the pinned
        #    transport runs the single resolve-validate-pin itself — one
        #    resolution per probe (review-code-6), still before any socket
        #    connect, and its SsrfBlockedError is contained below.
        if transport is not None:
            try:
                host, _port, _path = _parse_provider_url(base_url)
                _resolve_and_validate(host, resolver=resolver)
            except SsrfBlockedError:
                # Rejected before connecting — the result never names the
                # resolved address and never carries the credential.
                return _probe_result(profile_id, "unhealthy", "unreachable", tested_at)

        # 3. One minimal authenticated provider call (a models-list GET),
        #    at most one attempt, no customer data. The credential travels
        #    only in the request header — never logged, never returned.
        send: Transport = transport or _pinned_transport
        url = base_url.rstrip("/") + "/models"
        headers = {"Accept": "application/json"}
        if auth_type in AUTH_TYPES:
            headers["Authorization"] = f"Bearer {value}"
        try:
            status = send("GET", url, headers, timeout_s)
        except TimeoutError:
            return _probe_result(profile_id, "unhealthy", "timeout", tested_at)
        except SsrfBlockedError:
            # The production transport's own guard rejected the URL/IP
            # (review-code-1 secondary effect): a contained unhealthy result,
            # never a 500.
            return _probe_result(profile_id, "unhealthy", "unreachable", tested_at)
        except (OSError, http.client.HTTPException):
            return _probe_result(profile_id, "unhealthy", "unreachable", tested_at)

        # 4. The fixed-reason result (2xx healthy; 401/403 authentication;
        #    anything else a provider error — the provider's error text is
        #    never echoed).
        if 200 <= status < 300:
            return _probe_result(profile_id, "healthy", None, tested_at)
        if status in (401, 403):
            return _probe_result(
                profile_id, "unhealthy", "authenticationFailed", tested_at
            )
        return _probe_result(profile_id, "unhealthy", "providerError", tested_at)
    finally:
        # 5. Release the value after the probe (R2: bounded in-memory use —
        #    the reference is dropped; the string is never stored anywhere).
        del value

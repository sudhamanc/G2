"""Unit tests for the model-registry domain logic (tasks 3.1–3.3).

Covers every validation branch, the credential-value refusal, the
immutability rules, the cycle report and the self-reference rejection (3.1);
the full-config resolution success, all three distinguishable failures, the
503 containment and the sentinel-value assertion (3.2); and the connectivity
probe — healthy / timeout / 401 / unreachable / SSRF-before-connect / missing
secret — with the caplog sentinel proving the credential appears in no log
record, exception message or response (3.3, R2/T-2/T-4).
"""

from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest
from botocore.exceptions import ClientError
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from model_registry import domain

SENTINEL = "SENTINEL-CREDENTIAL-VALUE-do-not-log-9f8e7d"
VALID_ARN = (
    "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-openai-a1b2c3"
)
VALID_NAME = "galaxy-model-openai-a1b2c3"


def _profile_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": "9c1f4a2e-0000-4000-8000-000000000001",
        "name": "reasoning",
        "provider": "openai",
        "base_url": "https://api.openai.com/v1",
        "model_id": "gpt-4o",
        "auth_type": "apiKey",
        "secret_reference": VALID_ARN,
        "timeout_seconds": 60,
        "max_tokens": 4096,
        "fallback_profile_name": None,
        "state": "active",
    }
    row.update(overrides)
    return row


def _fields(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "name": "reasoning",
        "provider": "openai",
        "base_url": "https://api.openai.com/v1",
        "model_id": "gpt-4o",
        "auth_type": "apiKey",
        "secret_reference": VALID_ARN,
        "timeout_seconds": 60,
        "max_tokens": 4096,
    }
    fields.update(overrides)
    return fields


# --------------------------------------------------------------------------
# 3.1 — field validation
# --------------------------------------------------------------------------


def test_valid_fields_pass() -> None:
    domain.validate_profile_fields(**_fields())


@pytest.mark.parametrize(
    ("field", "api_name", "value"),
    [
        ("base_url", "baseUrl", ""),
        ("base_url", "baseUrl", "not a url"),
        ("base_url", "baseUrl", "http://api.openai.com/v1"),
        ("provider", "provider", "  "),
        ("model_id", "modelId", ""),
        ("name", "name", ""),
    ],
)
def test_missing_or_invalid_field_is_400_naming_it(
    field: str, api_name: str, value: str
) -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_profile_fields(**_fields(**{field: value}))
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert api_name in (excinfo.value.message or "")


def test_unknown_auth_type_is_400_naming_it() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_profile_fields(**_fields(auth_type="magic"))
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert "authType" in (excinfo.value.message or "")


@pytest.mark.parametrize("value", [0, -1, -60])
def test_non_positive_timeout_is_400_naming_it(value: int) -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_profile_fields(**_fields(timeout_seconds=value))
    assert "timeoutSeconds" in (excinfo.value.message or "")


@pytest.mark.parametrize("value", [0, -5])
def test_non_positive_max_tokens_is_400_naming_it(value: int) -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_profile_fields(**_fields(max_tokens=value))
    assert "maxTokens" in (excinfo.value.message or "")


# --------------------------------------------------------------------------
# 3.1 — secret reference shape + credential-value refusal (T-1)
# --------------------------------------------------------------------------


def test_secret_reference_accepts_arn_and_prefixed_name() -> None:
    domain.validate_secret_reference(VALID_ARN)
    domain.validate_secret_reference(VALID_NAME)
    domain.validate_secret_reference("galaxy-model-anthropic", prefix="galaxy-model-")


@pytest.mark.parametrize(
    "value",
    [
        "sk-proj-abc123secretvalue",  # a raw credential value
        "hunter2",  # a bare value without the platform prefix
        "arn:aws:sqs:us-east-2:111122223333:queue",  # a non-secretsmanager ARN
        "arn:aws:secretsmanager:us-east-2:111122223333:secret:other-secret",
        "",  # empty
    ],
)
def test_credential_value_submission_is_refused_400_never_echoed(value: str) -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_secret_reference(value)
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    message = excinfo.value.message or ""
    # T-1: the submitted value is never echoed in the error (the empty value
    # is trivially "in" every string — the shape refusal is the assertion).
    if value:
        assert value not in message
    assert "secretReference" in message


def test_validate_profile_fields_refuses_credential_value() -> None:
    with pytest.raises(TmfApiError):
        domain.validate_profile_fields(
            **_fields(secret_reference="sk-proj-abc123secretvalue")
        )


def test_validate_profile_fields_secret_prefix_scopes_validation() -> None:
    """review-code-2/SEC-02: the ``secret_prefix`` parameter scopes the
    secret-reference validation (design §11 ``GALAXY_MODEL_SECRET_PREFIX``) —
    a reference under a custom prefix passes with that prefix and is refused
    with the default."""
    custom_arn = (
        "arn:aws:secretsmanager:us-east-2:111122223333:secret:custom-model-x1y2z3"
    )
    # The custom-prefix reference passes with the custom prefix …
    domain.validate_profile_fields(
        **_fields(secret_reference=custom_arn), secret_prefix="custom-model-"
    )
    # … and is refused with the default prefix.
    with pytest.raises(TmfApiError):
        domain.validate_profile_fields(**_fields(secret_reference=custom_arn))
    # The default-prefix reference still passes with the default.
    domain.validate_profile_fields(**_fields())


# --------------------------------------------------------------------------
# 3.1 — immutability + unknown fields (T-5)
# --------------------------------------------------------------------------


def test_profile_patch_rejects_immutable_name_and_state() -> None:
    allowed = frozenset(domain.PROFILE_MUTABLE_FIELDS)
    for field in ("name", "state"):
        with pytest.raises(TmfApiError) as excinfo:
            domain.validate_patch_fields(
                {field: "x"},
                immutable=domain.IMMUTABLE_PROFILE_PATCH_FIELDS,
                allowed=allowed,
            )
        assert excinfo.value.kind is TmfErrorKind.VALIDATION
        assert field in (excinfo.value.message or "")


def test_profile_patch_rejects_unknown_field() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_patch_fields(
            {"apiKey": "sk-..."},
            immutable=domain.IMMUTABLE_PROFILE_PATCH_FIELDS,
            allowed=frozenset(domain.PROFILE_MUTABLE_FIELDS),
        )
    assert "apiKey" in (excinfo.value.message or "")


def test_profile_patch_accepts_mutable_fields() -> None:
    domain.validate_patch_fields(
        {"modelId": "gpt-4.1", "secretReference": VALID_ARN},
        immutable=domain.IMMUTABLE_PROFILE_PATCH_FIELDS,
        allowed=frozenset(domain.PROFILE_MUTABLE_FIELDS),
    )


def test_binding_patch_rejects_immutable_agent() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_patch_fields(
            {"agent": "other"},
            immutable=domain.IMMUTABLE_BINDING_PATCH_FIELDS,
            allowed=frozenset({"profileName"}),
        )
    assert "agent" in (excinfo.value.message or "")


# --------------------------------------------------------------------------
# 3.1 — cycle-safe fallback walk (T-8)
# --------------------------------------------------------------------------


def _lookup(rows: dict[str, dict[str, Any]]) -> domain.ProfileLookup:
    return lambda name: rows.get(name)


def test_fallback_none_is_valid() -> None:
    domain.validate_fallback_acyclicity("reasoning", None, _lookup({}))


def test_nonexistent_fallback_is_400_naming_it() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_fallback_acyclicity("reasoning", "turbo", _lookup({}))
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert "turbo" in (excinfo.value.message or "")


def test_self_reference_is_rejected() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_fallback_acyclicity(
            "fast", "fast", _lookup({"fast": _profile_row(name="fast")})
        )
    assert "fast → fast" in (excinfo.value.message or "")


def test_two_profile_cycle_is_reported() -> None:
    """The spec scenario: reasoning declares fallback fast; updating fast to
    declare fallback reasoning is rejected reporting the cycle."""
    rows = {
        "reasoning": _profile_row(name="reasoning", fallback_profile_name="fast"),
        "fast": _profile_row(name="fast"),
    }
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_fallback_acyclicity("fast", "reasoning", _lookup(rows))
    assert "fast → reasoning → fast" in (excinfo.value.message or "")


def test_transitive_cycle_is_reported_and_walk_terminates() -> None:
    rows = {
        "a": _profile_row(name="a", fallback_profile_name="b"),
        "b": _profile_row(name="b", fallback_profile_name="c"),
        "c": _profile_row(name="c", fallback_profile_name="a"),
    }
    with pytest.raises(TmfApiError) as excinfo:
        domain.validate_fallback_acyclicity("a", "b", _lookup(rows))
    assert "a → b → c → a" in (excinfo.value.message or "")


def test_acyclic_chain_passes() -> None:
    rows = {
        "reasoning": _profile_row(name="reasoning", fallback_profile_name="fast"),
        "fast": _profile_row(name="fast"),
    }
    domain.validate_fallback_acyclicity("reasoning", "fast", _lookup(rows))
    # Patching fast to declare fallback reasoning (which falls back to fast)
    # is the cycle — but a fresh chain a → b (no fallback) is fine.
    rows2 = {
        "x": _profile_row(name="x", fallback_profile_name="y"),
        "y": _profile_row(name="y"),
    }
    domain.validate_fallback_acyclicity("x", "y", _lookup(rows2))


# --------------------------------------------------------------------------
# 3.2 — resolution sequence (R1/R3)
# --------------------------------------------------------------------------


def _no_secret(_reference: str) -> None:
    return None


def _client_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "boom"}}, "DescribeSecret")


def test_resolution_returns_full_config_without_credential() -> None:
    config = domain.resolve_runtime_configuration(
        "reasoning",
        _profile_row(fallback_profile_name="fast"),
        describe_secret=_no_secret,
    )
    assert config["profileName"] == "reasoning"
    assert config["provider"] == "openai"
    assert config["baseUrl"] == "https://api.openai.com/v1"
    assert config["modelId"] == "gpt-4o"
    assert config["authType"] == "apiKey"
    assert config["secretReference"] == VALID_ARN
    assert config["timeoutSeconds"] == 60
    assert config["maxTokens"] == 4096
    assert config["fallbackProfileName"] == "fast"
    assert config["resolvedAt"]
    # R3: the response carries the reference identifier only — never a value.
    assert "value" not in json.dumps(config).lower() or SENTINEL not in json.dumps(
        config
    )
    assert SENTINEL not in json.dumps(config)


def test_resolution_unknown_profile_is_404_profile_not_found() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.resolve_runtime_configuration("turbo", None, describe_secret=_no_secret)
    assert excinfo.value.kind is TmfErrorKind.NOT_FOUND
    assert excinfo.value.reason == "ProfileNotFound"
    assert "turbo" in (excinfo.value.message or "")


def test_resolution_deactivated_profile_is_409_profile_deactivated() -> None:
    with pytest.raises(TmfApiError) as excinfo:
        domain.resolve_runtime_configuration(
            "off",
            _profile_row(name="off", state="inactive"),
            describe_secret=_no_secret,
        )
    assert excinfo.value.kind is TmfErrorKind.STATE_CONFLICT
    assert excinfo.value.reason == "ProfileDeactivated"
    assert "off" in (excinfo.value.message or "")


def test_resolution_missing_secret_is_409_secret_reference_missing() -> None:
    def describe(_reference: str) -> None:
        raise _client_error("ResourceNotFoundException")

    with pytest.raises(TmfApiError) as excinfo:
        domain.resolve_runtime_configuration(
            "dangling", _profile_row(name="dangling"), describe_secret=describe
        )
    assert excinfo.value.kind is TmfErrorKind.STATE_CONFLICT
    assert excinfo.value.reason == "SecretReferenceMissing"
    # The message names the profile AND the missing reference.
    assert "dangling" in (excinfo.value.message or "")
    assert VALID_ARN in (excinfo.value.message or "")


def test_resolution_inaccessible_secret_is_contained_503() -> None:
    def describe(_reference: str) -> None:
        raise _client_error("AccessDeniedException")

    with pytest.raises(TmfApiError) as excinfo:
        domain.resolve_runtime_configuration(
            "reasoning", _profile_row(), describe_secret=describe
        )
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert excinfo.value.reason == "SecretStoreUnavailable"


def test_resolution_failure_modes_are_distinguishable() -> None:
    """The three failures differ by BOTH status and reason (spec scenario)."""
    outcomes = []
    for name, row, describe in (
        ("gone", None, _no_secret),
        ("off", _profile_row(name="off", state="inactive"), _no_secret),
        (
            "dangling",
            _profile_row(name="dangling"),
            lambda r: (_ for _ in ()).throw(_client_error("ResourceNotFoundException")),
        ),
    ):
        with pytest.raises(TmfApiError) as excinfo:
            domain.resolve_runtime_configuration(name, row, describe_secret=describe)
        outcomes.append((excinfo.value.kind.value, excinfo.value.reason))
    assert outcomes == [
        (404, "ProfileNotFound"),
        (409, "ProfileDeactivated"),
        (409, "SecretReferenceMissing"),
    ]


# --------------------------------------------------------------------------
# 3.2 — audit diff helpers (T-6)
# --------------------------------------------------------------------------


def test_profile_changed_fields_records_reference_identifiers_only() -> None:
    before = _profile_row(secret_reference="galaxy-model-old", model_id="model-a")
    after = _profile_row(secret_reference="galaxy-model-new", model_id="model-b")
    changed = domain.profile_changed_fields(before, after)
    assert changed == [
        {"field": "modelId", "oldValue": "model-a", "newValue": "model-b"},
        {
            "field": "secretReference",
            "oldValue": "galaxy-model-old",
            "newValue": "galaxy-model-new",
        },
    ]
    # The changed fields carry the reference identifiers — never a value.
    assert SENTINEL not in json.dumps(changed)


# --------------------------------------------------------------------------
# 3.3 — connectivity probe (R2/T-2/T-4)
# --------------------------------------------------------------------------


class FakeSecretsClient:
    """In-memory Secrets Manager stand-in (the probe's only secret surface)."""

    def __init__(self, secrets: dict[str, str] | None = None) -> None:
        self.secrets = secrets or {}

    def describe_secret(self, *, SecretId: str) -> dict[str, Any]:
        if SecretId not in self.secrets:
            raise _client_error("ResourceNotFoundException")
        return {"Name": SecretId}

    def get_secret_value(self, *, SecretId: str) -> dict[str, Any]:
        if SecretId not in self.secrets:
            raise _client_error("ResourceNotFoundException")
        return {"SecretString": self.secrets[SecretId]}


def _public_resolver(_host: str, _port: int) -> list[tuple[Any, ...]]:
    """A resolver returning a public IP (the test bypasses real DNS)."""
    return [(2, 1, 6, "", ("93.184.216.34", 0))]


def _probe(
    transport: Any,
    *,
    secrets: dict[str, str] | None = None,
    resolver: Any = _public_resolver,
    base_url: str = "https://api.openai.com/v1",
) -> dict[str, Any]:
    client = FakeSecretsClient(
        secrets if secrets is not None else {VALID_ARN: SENTINEL}
    )
    return domain.test_profile_connectivity(
        _profile_row(base_url=base_url),
        secrets_client=client,
        timeout_s=5.0,
        resolver=resolver,
        transport=transport,
    )


def test_probe_healthy_on_2xx() -> None:
    calls: list[tuple[str, str, dict[str, str], float]] = []

    def transport(
        method: str, url: str, headers: dict[str, str], timeout: float
    ) -> int:
        calls.append((method, url, headers, timeout))
        return 200

    result = _probe(transport)
    assert result["status"] == "healthy"
    assert result.get("reason") is None
    assert result["@type"] == "ModelProfileTestResult"
    assert result["profile"]["id"] == _profile_row()["id"]
    # One minimal authenticated call: a models-list GET with the bearer auth.
    assert len(calls) == 1
    method, url, headers, timeout = calls[0]
    assert method == "GET"
    assert url == "https://api.openai.com/v1/models"
    assert headers["Authorization"] == f"Bearer {SENTINEL}"
    assert timeout == 5.0


def test_probe_timeout_reason() -> None:
    def transport(*_args: Any) -> int:
        raise TimeoutError("probe timed out")

    result = _probe(transport)
    assert result["status"] == "unhealthy"
    assert result["reason"] == "timeout"


def test_probe_401_is_authentication_failed() -> None:
    result = _probe(lambda *args: 401)
    assert result["status"] == "unhealthy"
    assert result["reason"] == "authenticationFailed"


def test_probe_403_is_authentication_failed() -> None:
    result = _probe(lambda *args: 403)
    assert result["reason"] == "authenticationFailed"


def test_probe_other_status_is_provider_error() -> None:
    result = _probe(lambda *args: 500)
    assert result["status"] == "unhealthy"
    assert result["reason"] == "providerError"


def test_probe_connection_error_is_unreachable() -> None:
    def transport(*_args: Any) -> int:
        raise ConnectionError("no route")

    result = _probe(transport)
    assert result["status"] == "unhealthy"
    assert result["reason"] == "unreachable"


def test_probe_missing_secret_is_secret_reference_missing() -> None:
    called = False

    def transport(*_args: Any) -> int:
        nonlocal called
        called = True
        return 200

    result = _probe(transport, secrets={})
    assert result["status"] == "unhealthy"
    assert result["reason"] == "secretReferenceMissing"
    # No provider call is made when the secret is missing.
    assert called is False


@pytest.mark.parametrize(
    "base_url",
    [
        "https://169.254.169.254/latest/meta-data",  # the metadata address
        "https://127.0.0.1:443/v1",  # loopback
        "https://10.0.0.5/v1",  # RFC1918
        "https://192.168.1.1/v1",  # RFC1918
        "https://172.16.0.1/v1",  # RFC1918
        "http://api.openai.com/v1",  # not https
        "https://api.openai.com:8443/v1",  # not port 443
        "https://user:pass@api.openai.com/v1",  # userinfo
    ],
)
def test_probe_ssrf_guard_rejects_before_connecting(base_url: str) -> None:
    """T-4: the guard rejects private/link-local/loopback/metadata/reserved
    ranges and non-https URLs **before** any socket connect — the transport
    is never called. The IP-literal cases use the real resolver (a literal
    needs no DNS); the fake public resolver would mask the block."""
    called = False

    def transport(*_args: Any) -> int:
        nonlocal called
        called = True
        return 200

    result = _probe(transport, base_url=base_url, resolver=None)
    assert result["status"] == "unhealthy"
    assert result["reason"] == "unreachable"
    assert called is False


def test_probe_ssrf_guard_rejects_private_resolved_ip() -> None:
    """A hostname resolving into a blocked range is rejected pre-connect."""

    def resolver(_host: str, _port: int) -> list[tuple[Any, ...]]:
        return [(2, 1, 6, "", ("10.1.2.3", 0))]

    called = False

    def transport(*_args: Any) -> int:
        nonlocal called
        called = True
        return 200

    result = _probe(transport, resolver=resolver)
    assert result["status"] == "unhealthy"
    assert result["reason"] == "unreachable"
    assert called is False


def test_probe_credential_never_appears_in_logs_or_response(caplog: Any) -> None:
    """R2/T-2 sentinel test: the fetched credential value appears in NO log
    record, exception message or response — and the reason/provider error
    text is never echoed alongside it."""
    caplog.set_level(logging.DEBUG)

    def transport(*_args: Any) -> int:
        # A provider that fails — its "error text" must never be echoed.
        raise ConnectionError(f"connection refused while using {SENTINEL}")

    with caplog.at_level(logging.DEBUG):
        result = _probe(transport)

    assert result["status"] == "unhealthy"
    assert result["reason"] == "unreachable"
    rendered = json.dumps(result) + caplog.text
    assert SENTINEL not in rendered
    for record in caplog.records:
        assert SENTINEL not in record.getMessage()
        assert SENTINEL not in repr(record.args)


def test_probe_credential_never_appears_when_provider_fails_with_401(
    caplog: Any,
) -> None:
    caplog.set_level(logging.DEBUG)
    with caplog.at_level(logging.DEBUG):
        result = _probe(lambda *args: 401)
    assert result["reason"] == "authenticationFailed"
    assert SENTINEL not in json.dumps(result) + caplog.text


def test_probe_against_local_http_server_fixture() -> None:
    """The mock provider fixture (design §13, R4): a small local HTTP server
    scripted 2xx. The probe's resolver/transport seams let the guard run
    (against a public IP) while the transport reaches the local fixture."""
    requests_seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests_seen.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"object": "list"}')

        def log_message(self, *args: Any) -> None:
            pass  # silence the fixture server

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        import urllib.request

        def transport(
            method: str, url: str, headers: dict[str, str], timeout: float
        ) -> int:
            # The seam reaches the local fixture server (http, ephemeral
            # port); the production pinned client would use the validated
            # https target.
            local = url.replace("https://api.openai.com", f"http://127.0.0.1:{port}")
            request = urllib.request.Request(local, headers=headers, method=method)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return int(response.status)

        result = _probe(transport)
        assert result["status"] == "healthy"
        assert requests_seen == ["/v1/models"]
    finally:
        server.shutdown()
        server.server_close()


def test_probe_does_not_change_the_profile_record() -> None:
    """The probe is read-only: it performs no write (the profile record is
    unchanged — design §5). The function has no database surface at all."""
    result = _probe(lambda *args: 200)
    assert result["status"] == "healthy"
    # The row passed in is not mutated.
    row = _profile_row()
    before = dict(row)
    domain.test_profile_connectivity(
        row,
        secrets_client=FakeSecretsClient({VALID_ARN: SENTINEL}),
        timeout_s=5.0,
        resolver=_public_resolver,
        transport=lambda *args: 200,
    )
    assert row == before


# --------------------------------------------------------------------------
# The production pinned transport (review-code-1 / SEC-01 — DNS rebinding)
# --------------------------------------------------------------------------


def test_pinned_transport_connects_to_the_validated_ip_not_the_hostname(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """review-code-1/SEC-01: the production transport must connect to the
    **validated IP** — a DNS-rebinding second answer (the metadata address)
    is never resolved or connected to. The resolver runs exactly once (the
    guard and the connect share one resolution — review-code-6) and the
    socket is opened against the validated address, never the hostname."""
    resolutions: list[str] = []

    def fake_getaddrinfo(
        host: str, _port: int, *args: Any, **kwargs: Any
    ) -> list[tuple[Any, ...]]:
        resolutions.append(host)
        if len(resolutions) == 1:
            return [(2, 1, 6, "", ("93.184.216.34", 0))]
        # The rebinding answer — must never be reached.
        return [(2, 1, 6, "", ("169.254.169.254", 0))]

    monkeypatch.setattr(domain.socket, "getaddrinfo", fake_getaddrinfo)
    opened: list[tuple[str, int, str]] = []

    def fake_open(host: str, port: int, ip: str, *, timeout_s: float) -> Any:
        opened.append((host, port, ip))
        raise OSError("test stops before the real connect")

    monkeypatch.setattr(domain, "_open_pinned_socket", fake_open)
    with pytest.raises(OSError):
        domain._pinned_transport("GET", "https://api.openai.com/v1", {}, 5.0)
    # The socket was opened against the VALIDATED ip (SNI/Host = hostname),
    # and the resolver ran exactly once — the rebinding second answer was
    # never resolved or used.
    assert opened == [("api.openai.com", 443, "93.184.216.34")]
    assert len(resolutions) == 1


def test_pinned_transport_rejects_blocked_resolution_before_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hostname whose single resolution lands in a blocked range is
    rejected before any socket is opened (T-4) — SsrfBlockedError, never a
    connect."""
    monkeypatch.setattr(
        domain.socket,
        "getaddrinfo",
        lambda host, port, *a, **k: [(2, 1, 6, "", ("10.1.2.3", 0))],
    )
    called = False

    def fake_open(host: str, port: int, ip: str, *, timeout_s: float) -> Any:
        nonlocal called
        called = True
        raise AssertionError("must not connect")

    monkeypatch.setattr(domain, "_open_pinned_socket", fake_open)
    with pytest.raises(domain.SsrfBlockedError):
        domain._pinned_transport("GET", "https://api.openai.com/v1", {}, 5.0)
    assert called is False


def test_probe_production_transport_guard_failure_is_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """review-code-1 secondary effect: with the production transport
    (``transport=None``) the guard runs inside the transport; a blocked
    resolution is a contained unhealthy ``unreachable`` result — never a 500
    (SsrfBlockedError must not escape the probe)."""

    def fake_getaddrinfo(
        host: str, _port: int, *args: Any, **kwargs: Any
    ) -> list[tuple[Any, ...]]:
        return [(2, 1, 6, "", ("10.1.2.3", 0))]

    monkeypatch.setattr(domain.socket, "getaddrinfo", fake_getaddrinfo)
    result = _probe(None)  # transport=None → the production pinned transport
    assert result["status"] == "unhealthy"
    assert result["reason"] == "unreachable"

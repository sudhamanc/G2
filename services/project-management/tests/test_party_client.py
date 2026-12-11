"""Unit tests for the party-account customer-reference resolution client
(design §3 step 2 / §6, D12): URL construction, the canonical-identifier
selection and the **transient** failure mapping (404/409/5xx/timeout →
503 DependencyUnavailable → redelivery → DLQ — never a permanent rejection,
never a phantom project)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import domain
from project_management.party_client import PartyAccountClient

BASE = "https://party-account.example.com"


class FakeTransport:
    """Scriptable transport: a list of (status, body) or a raised exception."""

    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def get(self, *, url: str, headers: dict[str, str]) -> tuple[int, bytes]:
        self.calls.append({"url": url, "headers": headers})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        status, body = response
        return status, body if isinstance(body, bytes) else json.dumps(body).encode()


def _customer_resource(
    external_id: str = "customer-a", **kwargs: Any
) -> dict[str, Any]:
    resource: dict[str, Any] = {
        "id": "c1a2b3d4-0000-4000-8000-000000000001",
        "@type": "Customer",
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "party-simulator",
                "externalIdentifierType": "Customer",
                "id": external_id,
            }
        ],
        "name": "Acme Enterprises",
        "status": "active",
    }
    resource.update(kwargs)
    return resource


def _client(transport: FakeTransport) -> PartyAccountClient:
    return PartyAccountClient(
        base_url=BASE,
        token_provider=lambda: "m2m-token",
        transport=transport,
    )


def test_resolves_the_canonical_customer_external_id_and_name() -> None:
    transport = FakeTransport([(200, _customer_resource("customer-a"))])
    external_id, name = _client(transport).resolve_customer("party-acme")
    assert external_id == "customer-a"
    assert name == "Acme Enterprises"
    call = transport.calls[0]
    assert (
        call["url"] == f"{BASE}/galaxy/party-account/v1/reference/customer/party-acme"
    )
    assert call["headers"]["Authorization"] == "Bearer m2m-token"
    assert call["headers"]["Accept"] == "application/json"


def test_prefers_the_customer_typed_identifier() -> None:
    """The canonical entry is the one typed ``Customer`` — not merely the
    first identifier."""
    resource = _customer_resource("customer-a")
    resource["externalId"] = [
        {"@type": "ExternalIdentifier", "owner": "legacy", "id": "legacy-1"},
        {
            "@type": "ExternalIdentifier",
            "owner": "party-simulator",
            "externalIdentifierType": "Customer",
            "id": "customer-a",
        },
    ]
    transport = FakeTransport([(200, resource)])
    external_id, _ = _client(transport).resolve_customer("party-acme")
    assert external_id == "customer-a"


def test_quotes_the_external_id_in_the_path() -> None:
    transport = FakeTransport([(200, _customer_resource())])
    _client(transport).resolve_customer("cust with space")
    assert transport.calls[0]["url"].endswith("/reference/customer/cust%20with%20space")


def test_empty_external_id_is_rejected_without_a_request() -> None:
    transport = FakeTransport([])
    with pytest.raises(TmfApiError) as excinfo:
        _client(transport).resolve_customer("")
    assert excinfo.value.kind is TmfErrorKind.VALIDATION
    assert transport.calls == []


@pytest.mark.parametrize("status", [404, 409, 500, 503, 401, 403, 302])
def test_every_failure_status_is_transient(status: int) -> None:
    """D12: 404 (not registered), 409 (ambiguous), 5xx, 401/403 and 3xx are
    ALL transient (→ redelivery → DLQ) — never a permanent rejection."""
    transport = FakeTransport([(status, {"code": str(status)})])
    with pytest.raises(TmfApiError) as excinfo:
        _client(transport).resolve_customer("party-acme")
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert not domain.is_permanent(excinfo.value)


def test_transport_error_is_transient() -> None:
    transport = FakeTransport([TimeoutError("read timed out")])
    with pytest.raises(TmfApiError) as excinfo:
        _client(transport).resolve_customer("party-acme")
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert not domain.is_permanent(excinfo.value)


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        json.dumps(["not", "an", "object"]).encode(),
        json.dumps({"@type": "Customer"}).encode(),  # no externalId
        json.dumps({"externalId": []}).encode(),  # empty identifiers
        json.dumps({"externalId": [{"id": ""}]}).encode(),  # no usable id
    ],
)
def test_malformed_resolution_is_transient(body: bytes) -> None:
    """A malformed resolution never invents a reference — transient."""
    transport = FakeTransport([(200, body)])
    with pytest.raises(TmfApiError) as excinfo:
        _client(transport).resolve_customer("party-acme")
    assert excinfo.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert not domain.is_permanent(excinfo.value)


def test_missing_name_is_none() -> None:
    resource = _customer_resource("customer-a")
    del resource["name"]
    transport = FakeTransport([(200, resource)])
    external_id, name = _client(transport).resolve_customer("party-acme")
    assert external_id == "customer-a"
    assert name is None


@pytest.mark.parametrize("base", ["", "not-a-url", "ftp://party.example.com"])
def test_base_url_must_be_absolute_http(base: str) -> None:
    with pytest.raises(ValueError, match="PARTY_ACCOUNT_BASE_URL"):
        PartyAccountClient(base_url=base, token_provider=lambda: "t")

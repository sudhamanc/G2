"""Unit tests for the hub seam (task 4.1): the test-scoped stub's invoke/poll
against a fake simulator — completed / accepted / failed-retryable /
failed-permanent results — and the HttpHubSeam skeleton's error mapping.

The stub module lives under ``tests/`` (test-scoped, never deployed); these
tests pin its behavior against the four simulator scenarios.
"""

from __future__ import annotations

import urllib.error
from typing import Any

import pytest
from hub_stub import RegistryEntry, TestScopedHubStub

from inventory_sync.hub_adapter import (
    APPLY_OPERATIONS,
    HttpHubSeam,
)

BASE = "https://simulator.example.com"


class FakeSimulator:
    """The fake simulator's HTTP surface: scripted responses per path."""

    def __init__(self) -> None:
        self.post_responses: dict[str, tuple[int, Any]] = {}
        self.get_responses: dict[str, tuple[int, Any]] = {}
        self.posts: list[dict[str, Any]] = []
        self.gets: list[dict[str, Any]] = []

    def post(
        self, *, url: str, body: dict[str, Any], headers: dict[str, str]
    ) -> tuple[int, Any]:
        self.posts.append({"url": url, "body": body, "headers": headers})
        return self.post_responses.get(url, (201, {"id": "inv-1", "status": "active"}))

    def get(self, *, url: str, headers: dict[str, str]) -> tuple[int, Any]:
        self.gets.append({"url": url, "headers": headers})
        return self.get_responses.get(url, (404, {"code": "404"}))


@pytest.fixture
def sim() -> FakeSimulator:
    return FakeSimulator()


# ==========================================================================
# D2 ruling (board m-2474) — per-type apply operation selection
# ==========================================================================


def test_apply_operation_maps_per_type() -> None:
    from inventory_sync.hub_adapter import apply_operation

    assert apply_operation("product") == "applyInventoryUpdate"
    assert apply_operation("service") == "applyServiceInventoryUpdate"
    assert apply_operation("resource") == "applyResourceInventoryUpdate"


def test_apply_operation_unknown_type_raises() -> None:
    from inventory_sync.hub_adapter import UnknownInventoryTypeError, apply_operation

    with pytest.raises(UnknownInventoryTypeError):
        apply_operation("widget")


@pytest.fixture
def stub(sim: FakeSimulator) -> TestScopedHubStub:
    return TestScopedHubStub(
        {
            "inventory-simulator": RegistryEntry(
                system_id="inventory-simulator",
                base_url=BASE,
                api_key="the-api-key",
                inventory_type="product",
                callback_url="https://hub.example/callbacks/inventory-simulator",
                callback_secret="registry-secret",
            )
        },
        transport=sim,
    )


# ==========================================================================
# invoke — the four outcomes
# ==========================================================================


def test_invoke_completed(stub: TestScopedHubStub, sim: FakeSimulator) -> None:
    sim.post_responses[f"{BASE}/tmf-api/productInventory/v4/product"] = (
        201,
        {"id": "inv-1", "status": "active"},
    )
    result = stub.invoke(
        system_id="inventory-simulator",
        operation=APPLY_OPERATIONS["product"],
        payload={"@type": "Product", "status": "active"},
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    assert result.status == "completed"
    assert result.external_ref == "inv-1"
    assert result.error is None
    # The API key and the idempotency key ride the call.
    post = sim.posts[0]
    assert post["headers"]["X-Api-Key"] == "the-api-key"
    assert post["headers"]["Idempotency-Key"] == "key-1"
    assert post["headers"]["X-Correlation-Id"] == "corr-1"


def test_invoke_accepted_records_callback_delivery(
    stub: TestScopedHubStub, sim: FakeSimulator
) -> None:
    sim.post_responses[f"{BASE}/tmf-api/productInventory/v4/product"] = (
        202,
        {"externalRef": "inv-1", "status": "accepted"},
    )
    result = stub.invoke(
        system_id="inventory-simulator",
        operation=APPLY_OPERATIONS["product"],
        payload={"@type": "Product"},
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    assert result.status == "accepted"
    assert result.external_ref == "inv-1"
    # The stub plays the hub role: it records the callback delivery.
    assert len(stub.callback_deliveries) == 1
    assert stub.callback_deliveries[0]["externalRef"] == "inv-1"


def test_invoke_failed_retryable_timeout(
    stub: TestScopedHubStub, sim: FakeSimulator
) -> None:
    """The `timeout` scenario: a 5xx/read-timeout is retryable (§3.5)."""
    sim.post_responses[f"{BASE}/tmf-api/productInventory/v4/product"] = (
        504,
        {"code": "504", "message": "gateway timeout"},
    )
    result = stub.invoke(
        system_id="inventory-simulator",
        operation=APPLY_OPERATIONS["product"],
        payload={"@type": "Product"},
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.retryable is True


def test_invoke_failed_permanent_reject(
    stub: TestScopedHubStub, sim: FakeSimulator
) -> None:
    """The `reject` scenario: the simulator's TMF-shaped 409 is permanent
    (§3.5 — the policy is exhausted at attempt 1)."""
    sim.post_responses[f"{BASE}/tmf-api/productInventory/v4/product"] = (
        409,
        {
            "code": "409",
            "reason": "StateConflict",
            "message": "Update rejected: product 'ott-security' is blocked",
        },
    )
    result = stub.invoke(
        system_id="inventory-simulator",
        operation=APPLY_OPERATIONS["product"],
        payload={"@type": "Product"},
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.retryable is False
    assert "blocked" in result.error.message


def test_invoke_unknown_system_fails_into_fallout(
    stub: TestScopedHubStub, sim: FakeSimulator
) -> None:
    """An unknown registry id fails the instruction (the hub's registry
    lookup — never at assignment time)."""
    result = stub.invoke(
        system_id="no-such-system",
        operation=APPLY_OPERATIONS["product"],
        payload={"@type": "Product"},
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.code == "unknown-system"


def test_invoke_unknown_operation_is_permanent(
    stub: TestScopedHubStub, sim: FakeSimulator
) -> None:
    result = stub.invoke(
        system_id="inventory-simulator",
        operation="not-a-real-operation",
        payload={},
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.retryable is False


# ==========================================================================
# poll_status — the polling fallback
# ==========================================================================


def test_poll_confirmed_when_item_matches_target(
    stub: TestScopedHubStub, sim: FakeSimulator
) -> None:
    sim.get_responses[f"{BASE}/tmf-api/productInventory/v4/product/inv-1"] = (
        200,
        {"id": "inv-1", "status": "active", "startDate": "2026-12-06T18:00:01Z"},
    )
    poll = stub.poll_status(
        system_id="inventory-simulator",
        operation=APPLY_OPERATIONS["product"],
        external_ref="inv-1",
        correlation_id="corr-1",
    )
    assert poll.status == "confirmed"
    assert poll.confirmed_at == "2026-12-06T18:00:01Z"


def test_poll_pending_when_item_not_at_target(
    stub: TestScopedHubStub, sim: FakeSimulator
) -> None:
    sim.get_responses[f"{BASE}/tmf-api/productInventory/v4/product/inv-1"] = (
        200,
        {"id": "inv-1", "status": "created"},
    )
    poll = stub.poll_status(
        system_id="inventory-simulator",
        operation=APPLY_OPERATIONS["product"],
        external_ref="inv-1",
        correlation_id="corr-1",
    )
    assert poll.status == "pending"


def test_poll_unknown_item_is_pending(
    stub: TestScopedHubStub, sim: FakeSimulator
) -> None:
    poll = stub.poll_status(
        system_id="inventory-simulator",
        operation=APPLY_OPERATIONS["product"],
        external_ref="inv-unknown",
        correlation_id="corr-1",
    )
    assert poll.status == "pending"


# ==========================================================================
# HttpHubSeam skeleton — error mapping (no caller-supplied URL is ever
# fetched: the base URL is fixed stack config, T-8)
# ==========================================================================


def test_http_seam_maps_unreachable_to_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seam = HttpHubSeam(base_url="https://hub.example.com")

    def raise_unreachable(request: Any, timeout: float) -> Any:
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", raise_unreachable)
    result = seam.invoke(
        system_id="inventory-simulator",
        operation=APPLY_OPERATIONS["product"],
        payload={},
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.retryable is True
    assert result.error.code == "hub-unavailable"


def test_http_seam_maps_http_error_to_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seam = HttpHubSeam(base_url="https://hub.example.com")

    def raise_http_error(request: Any, timeout: float) -> Any:
        raise urllib.error.HTTPError(
            url="https://hub.example.com/invoke",
            code=503,
            msg="unavailable",
            hdrs=None,  # type: ignore[arg-type]
            fp=None,  # type: ignore[arg-type]
        )

    monkeypatch.setattr(urllib.request, "urlopen", raise_http_error)
    result = seam.invoke(
        system_id="inventory-simulator",
        operation=APPLY_OPERATIONS["product"],
        payload={},
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    assert result.status == "failed"
    assert result.error is not None
    assert result.error.retryable is True


def test_http_seam_requires_base_url() -> None:
    seam = HttpHubSeam(base_url="")
    with pytest.raises(RuntimeError):
        seam.invoke(
            system_id="x",
            operation=APPLY_OPERATIONS["product"],
            payload={},
            idempotency_key="k",
            correlation_id="c",
        )


# ==========================================================================
# M2M bearer on the seam routes (SEC-IS-01 / REV-IS-1 — ADR-0016: the hub's
# /invoke and /poll require the M2M bearer; an unauthenticated call is 401)
# ==========================================================================


def _capture_urlopen(
    monkeypatch: pytest.MonkeyPatch,
) -> list[Any]:
    """Patch ``urllib.request.urlopen`` to record the outgoing request (and
    fail the call — the tests assert the request, not the response)."""
    captured: list[Any] = []

    def fake_urlopen(request: Any, timeout: float) -> Any:
        captured.append(request)
        raise urllib.error.URLError("captured")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return captured


def test_http_seam_sends_m2m_bearer_on_invoke_and_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The seam carries the M2M bearer on BOTH seam routes (the hub's
    /invoke//poll gate — SEC-IS-01/REV-IS-1)."""
    captured = _capture_urlopen(monkeypatch)
    seam = HttpHubSeam(
        base_url="https://hub.example.com", token_provider=lambda: "tok-123"
    )
    seam.invoke(
        system_id="inventory-simulator",
        operation=APPLY_OPERATIONS["product"],
        payload={},
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    seam.poll_status(
        system_id="inventory-simulator",
        operation=APPLY_OPERATIONS["product"],
        external_ref="inv-1",
        correlation_id="corr-1",
    )
    assert len(captured) == 2
    for request in captured:
        assert request.get_header("Authorization") == "Bearer tok-123"


def test_http_seam_without_token_provider_sends_no_bearer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The header is added only when a token provider was wired — the
    production wiring (deps.get_hub_seam) always provides one."""
    captured = _capture_urlopen(monkeypatch)
    seam = HttpHubSeam(base_url="https://hub.example.com")
    seam.invoke(
        system_id="inventory-simulator",
        operation=APPLY_OPERATIONS["product"],
        payload={},
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    assert captured[0].get_header("Authorization") is None


# ==========================================================================
# Read-timeout budget (REV-IS-4 — configurable, below the function timeout)
# ==========================================================================


def _capture_timeouts(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    timeouts: list[float] = []

    def fake_urlopen(request: Any, timeout: float) -> Any:
        timeouts.append(timeout)
        raise urllib.error.URLError("captured")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    return timeouts


def test_http_seam_default_timeout_below_function_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default read timeout leaves headroom below the API function's
    30 s timeout (the inline dispatch runs synchronously in it — REV-IS-4)."""
    from inventory_sync.hub_adapter import DEFAULT_HUB_TIMEOUT_S

    monkeypatch.delenv("GALAXY_HUB_TIMEOUT_S", raising=False)
    timeouts = _capture_timeouts(monkeypatch)
    seam = HttpHubSeam(base_url="https://hub.example.com")
    seam.invoke(
        system_id="inventory-simulator",
        operation=APPLY_OPERATIONS["product"],
        payload={},
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    assert timeouts == [DEFAULT_HUB_TIMEOUT_S]
    assert DEFAULT_HUB_TIMEOUT_S < 30  # the API function's timeout


def test_http_seam_timeout_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GALAXY_HUB_TIMEOUT_S", "7.5")
    timeouts = _capture_timeouts(monkeypatch)
    seam = HttpHubSeam(base_url="https://hub.example.com")
    seam.invoke(
        system_id="inventory-simulator",
        operation=APPLY_OPERATIONS["product"],
        payload={},
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    assert timeouts == [7.5]


def test_http_seam_invalid_timeout_env_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GALAXY_HUB_TIMEOUT_S", "soon")
    with pytest.raises(RuntimeError):
        HttpHubSeam(base_url="https://hub.example.com")


def test_stub_is_test_scoped() -> None:
    """The stub module lives under tests/ — it is never deployed (the
    production seam is HttpHubSeam, wired via GALAXY_HUB_SEAM=http)."""
    import hub_stub  # noqa: F401

    import inventory_sync.hub_adapter as adapter

    assert not hasattr(adapter, "TestScopedHubStub")


# ==========================================================================
# deps.get_hub_seam — the seam toggle
# ==========================================================================


def test_deps_get_hub_seam_http_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    from inventory_sync import deps

    monkeypatch.setenv("GALAXY_HUB_SEAM", "http")
    monkeypatch.setenv("GALAXY_HUB_URL", "https://hub.example.com")
    seam = deps.get_hub_seam()
    assert isinstance(seam, HttpHubSeam)


def test_deps_get_hub_seam_wires_m2m_token_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The production seam is wired WITH the dedicated M2M bearer (ADR-0016;
    SEC-IS-01/REV-IS-1): the outgoing invoke/poll requests carry
    ``Authorization: Bearer <token>`` from ``m2m.m2m_token_provider()``."""
    from inventory_sync import deps, m2m

    monkeypatch.setattr(m2m, "_get_token", lambda: "tok-deps")
    monkeypatch.setenv("GALAXY_HUB_SEAM", "http")
    monkeypatch.setenv("GALAXY_HUB_URL", "https://hub.example.com")
    captured = _capture_urlopen(monkeypatch)
    seam = deps.get_hub_seam()
    seam.invoke(
        system_id="inventory-simulator",
        operation=APPLY_OPERATIONS["product"],
        payload={},
        idempotency_key="key-1",
        correlation_id="corr-1",
    )
    assert captured[0].get_header("Authorization") == "Bearer tok-deps"


def test_deps_get_hub_seam_stub_mode_is_test_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ``stub`` mode is test-only — production raises (the stub is never
    deployed; change 7's hub replaces it)."""
    from inventory_sync import deps

    monkeypatch.setenv("GALAXY_HUB_SEAM", "stub")
    with pytest.raises(RuntimeError):
        deps.get_hub_seam()

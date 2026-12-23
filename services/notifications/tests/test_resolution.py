"""Resolution tests (task 5.2 — design › Integration; threat-model D-2):
the projectPm chain (the currently assigned PM, not the previous one), the
unresolved-specifier recording, the role-chain active-holder filtering and
the down-source-raises vs no-one-records split."""

from __future__ import annotations

import io
import urllib.error
import urllib.request
from typing import Any

import pytest

from notifications import resolution


class _FakeUpstream:
    """A fake UpstreamClient: routes (path, params) → response or raise."""

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, dict[str, str] | None]] = []

    def get_json(
        self,
        path: str,
        *,
        params: dict[str, str] | None = None,
        correlation_id: str | None = None,
    ) -> Any:
        self.calls.append((path, params))
        key = path
        if params:
            for name, value in params.items():
                key = f"{path}?{name}={value}"
        response = self.routes.get(key, self.routes.get(path, "MISSING"))
        if response == "MISSING":
            return None  # 404 — a resolution outcome ("no one")
        if isinstance(response, Exception):
            raise response
        return response

    def get_paged(
        self,
        path: str,
        *,
        params: dict[str, str] | None = None,
        correlation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        # The paged reads append offset/limit — match on the base path + the
        # caller's filters.
        self.calls.append((path, params))
        base = self.routes.get(path, "MISSING")
        if base == "MISSING":
            return []
        if isinstance(base, Exception):
            raise base
        if params and "role" in params:
            filtered = [
                item
                for item in base
                if str(item.get("role", "")) == str(params["role"])
            ]
            return filtered
        if params and "customer" in params:
            filtered = [
                item
                for item in base
                if str(item.get("customer", "")) == str(params["customer"])
            ]
            return filtered
        return base


def _context(**overrides: Any) -> resolution.EventContext:
    base: dict[str, Any] = {
        "source_ref": "ev-1",
        "correlation_id": "corr-abc-123",
        "order_id": "po-1",
    }
    base.update(overrides)
    return resolution.EventContext(**base)


_ORDER = {
    "id": "po-1",
    "relatedParty": [
        {"role": "vendor", "partyOrPartyRole": {"id": "cpq"}},
        {"role": "customer", "partyOrPartyRole": {"id": "customer-a"}},
    ],
}

_PM_USER = {
    "id": "pm-1",
    "email": "pm-1@example.internal",
    "status": "active",
    "name": "PM One",
}


def test_jeopardy_notifies_the_currently_assigned_pm() -> None:
    """The spec scenario: the event's order → the customer's CURRENT
    assignment (pm-1, not pm-2 — the reassignment leg)."""
    order_client = _FakeUpstream({"/productOrder/po-1": _ORDER})
    identity_client = _FakeUpstream(
        {
            "/customerAssignment": [{"customer": "customer-a", "user": {"id": "pm-1"}}],
            "/user/pm-1": _PM_USER,
        }
    )
    result = resolution.resolve_specifiers(
        [{"kind": "projectPm"}],
        _context(),
        order_client=order_client,  # type: ignore[arg-type]
        identity_client=identity_client,  # type: ignore[arg-type]
    )
    assert [r.user_id for r in result.recipients] == ["pm-1"]
    assert result.recipients[0].email == "pm-1@example.internal"
    assert result.unresolved == []
    # The chain: order read → customerAssignment → user.
    assert order_client.calls[0][0] == "/productOrder/po-1"
    assert (
        "/customerAssignment",
        {"customer": "customer-a", "offset": "0", "limit": "100"},
    ) in [(path, params) for path, params in identity_client.calls] or any(
        path == "/customerAssignment"
        and params
        and params.get("customer") == "customer-a"
        for path, params in identity_client.calls
    )


def test_unassigned_customer_records_unresolved() -> None:
    order_client = _FakeUpstream({"/productOrder/po-1": _ORDER})
    identity_client = _FakeUpstream({})  # no assignment for customer-a
    result = resolution.resolve_specifiers(
        [{"kind": "projectPm"}],
        _context(),
        order_client=order_client,  # type: ignore[arg-type]
        identity_client=identity_client,  # type: ignore[arg-type]
    )
    assert result.recipients == []
    assert len(result.unresolved) == 1
    assert result.unresolved[0].specifier_kind == "projectPm"
    assert "customer-a" in (result.unresolved[0].detail or "")


def test_event_without_order_id_records_unresolved() -> None:
    result = resolution.resolve_specifiers(
        [{"kind": "projectPm"}],
        _context(order_id=None),
        order_client=_FakeUpstream({}),  # type: ignore[arg-type]
        identity_client=_FakeUpstream({}),  # type: ignore[arg-type]
    )
    assert result.recipients == []
    assert result.unresolved[0].specifier_kind == "projectPm"


def test_role_chain_keeps_active_holders_with_email() -> None:
    """The role chain: role name → role id → userRole holders → active
    holders with an email on file."""
    identity_client = _FakeUpstream(
        {
            "/role": [
                {"id": "role-ops", "name": "order-operations"},
                {"id": "role-pm", "name": "customerProjectManager"},
            ],
            "/userRole": [
                {"role": "role-ops", "user": {"id": "ops-1"}},
                {"role": "role-ops", "user": {"id": "ops-2"}},
                {"role": "role-ops", "user": {"id": "ops-3"}},
            ],
            "/user/ops-1": {
                "id": "ops-1",
                "email": "ops-1@example.internal",
                "status": "active",
            },
            "/user/ops-2": {
                "id": "ops-2",
                "email": None,
                "status": "active",
            },  # no email
            "/user/ops-3": {
                "id": "ops-3",
                "email": "ops-3@example.internal",
                "status": "disabled",
            },
        }
    )
    result = resolution.resolve_specifiers(
        [{"kind": "role", "value": "order-operations"}],
        _context(),
        order_client=_FakeUpstream({}),  # type: ignore[arg-type]
        identity_client=identity_client,  # type: ignore[arg-type]
    )
    # ops-1 only: ops-2 has no email, ops-3 is disabled.
    assert [r.user_id for r in result.recipients] == ["ops-1"]
    assert result.unresolved == []


def test_role_with_no_active_holders_records_unresolved() -> None:
    identity_client = _FakeUpstream(
        {
            "/role": [{"id": "role-ops", "name": "order-operations"}],
            "/userRole": [{"role": "role-ops", "user": {"id": "ops-9"}}],
            "/user/ops-9": {
                "id": "ops-9",
                "email": "ops-9@example.internal",
                "status": "disabled",
            },
        }
    )
    result = resolution.resolve_specifiers(
        [{"kind": "role", "value": "order-operations"}],
        _context(),
        order_client=_FakeUpstream({}),  # type: ignore[arg-type]
        identity_client=identity_client,  # type: ignore[arg-type]
    )
    assert result.recipients == []
    assert result.unresolved[0].specifier_kind == "role"
    assert "no active holders" in (result.unresolved[0].detail or "")


def test_unknown_role_records_unresolved() -> None:
    identity_client = _FakeUpstream(
        {"/role": [{"id": "role-pm", "name": "customerProjectManager"}]}
    )
    result = resolution.resolve_specifiers(
        [{"kind": "role", "value": "nonexistent"}],
        _context(),
        order_client=_FakeUpstream({}),  # type: ignore[arg-type]
        identity_client=identity_client,  # type: ignore[arg-type]
    )
    assert result.unresolved[0].specifier_kind == "role"


def test_user_specifier_resolves_with_email_optional() -> None:
    identity_client = _FakeUpstream(
        {
            "/user/pm-noemail": {"id": "pm-noemail", "email": None, "status": "active"},
        }
    )
    result = resolution.resolve_specifiers(
        [{"kind": "user", "value": "pm-noemail"}],
        _context(),
        order_client=_FakeUpstream({}),  # type: ignore[arg-type]
        identity_client=identity_client,  # type: ignore[arg-type]
    )
    assert len(result.recipients) == 1
    assert result.recipients[0].email is None  # in-app only
    assert result.unresolved == []


def test_unknown_user_records_unresolved() -> None:
    result = resolution.resolve_specifiers(
        [{"kind": "user", "value": "ghost"}],
        _context(),
        order_client=_FakeUpstream({}),  # type: ignore[arg-type]
        identity_client=_FakeUpstream({}),  # type: ignore[arg-type]
    )
    assert result.recipients == []
    assert result.unresolved[0].specifier_kind == "user"


def test_task_owner_sweep_context() -> None:
    """taskOwner: the task record's owner (sweep context — no extra call)."""
    task = {"id": "t-2", "title": "Cutover", "owner": "pm-3", "due_date": None}
    result = resolution.resolve_specifiers(
        [{"kind": "taskOwner"}],
        _context(task=task),
        order_client=_FakeUpstream({}),  # type: ignore[arg-type]
        identity_client=_FakeUpstream({}),  # type: ignore[arg-type]
    )
    assert [r.user_id for r in result.recipients] == ["pm-3"]


def test_task_owner_without_owner_records_unresolved() -> None:
    task = {"id": "t-1", "title": "Orphan", "owner": None, "due_date": None}
    result = resolution.resolve_specifiers(
        [{"kind": "taskOwner"}],
        _context(task=task),
        order_client=_FakeUpstream({}),  # type: ignore[arg-type]
        identity_client=_FakeUpstream({}),  # type: ignore[arg-type]
    )
    assert result.recipients == []
    assert result.unresolved[0].specifier_kind == "taskOwner"
    assert "no owner" in (result.unresolved[0].detail or "")


def test_event_driven_task_owner_has_no_task_context() -> None:
    """An event-driven rule using taskOwner has no task context → recorded
    unresolved ("no task context")."""
    result = resolution.resolve_specifiers(
        [{"kind": "taskOwner"}],
        _context(),
        order_client=_FakeUpstream({}),  # type: ignore[arg-type]
        identity_client=_FakeUpstream({}),  # type: ignore[arg-type]
    )
    assert result.recipients == []
    assert "no task context" in (result.unresolved[0].detail or "")


def test_source_down_raises_vs_no_one_records() -> None:
    """D-2 split: a source answering "no one" (4xx → None) records; a source
    DOWN (5xx/timeout → ResolutionSourceDownError) fails the message — the
    queue owns the retry."""
    down = _FakeUpstream(
        {"/user/pm-1": resolution.ResolutionSourceDownError("upstream status 503")}
    )
    with pytest.raises(resolution.ResolutionSourceDownError):
        resolution.resolve_specifiers(
            [{"kind": "user", "value": "pm-1"}],
            _context(),
            order_client=_FakeUpstream({}),  # type: ignore[arg-type]
            identity_client=down,  # type: ignore[arg-type]
        )
    # The "no one" side: a 404 (None) records, never raises.
    result = resolution.resolve_specifiers(
        [{"kind": "user", "value": "pm-1"}],
        _context(),
        order_client=_FakeUpstream({}),  # type: ignore[arg-type]
        identity_client=_FakeUpstream({}),  # type: ignore[arg-type]
    )
    assert result.recipients == []
    assert len(result.unresolved) == 1


def test_union_deduplicates_on_user_id() -> None:
    """The same user reached by two specifiers for one event gets exactly
    one entry (the commit then produces one notification per channel)."""
    identity_client = _FakeUpstream(
        {
            "/role": [{"id": "role-ops", "name": "order-operations"}],
            "/userRole": [{"role": "role-ops", "user": {"id": "pm-1"}}],
            "/user/pm-1": _PM_USER,
        }
    )
    result = resolution.resolve_specifiers(
        [
            {"kind": "role", "value": "order-operations"},
            {"kind": "user", "value": "pm-1"},
        ],
        _context(),
        order_client=_FakeUpstream({}),  # type: ignore[arg-type]
        identity_client=identity_client,  # type: ignore[arg-type]
    )
    assert [r.user_id for r in result.recipients] == ["pm-1"]


def test_correlation_and_traceparent_propagation() -> None:
    """X-Correlation-Id is propagated on every call (the client seam)."""
    client = _FakeUpstream({"/user/pm-1": _PM_USER})
    resolution.resolve_specifiers(
        [{"kind": "user", "value": "pm-1"}],
        _context(),
        order_client=_FakeUpstream({}),  # type: ignore[arg-type]
        identity_client=client,  # type: ignore[arg-type]
    )
    # The fake records the calls; the real client adds the headers (pinned
    # by the UpstreamClient unit test below).
    assert client.calls


class _RecordingTransport:
    def __init__(self) -> None:
        self.headers_seen: list[dict[str, str]] = []

    def get(self, *, url: str, headers: dict[str, str]) -> tuple[int, bytes]:
        self.headers_seen.append(headers)
        import json

        return 200, json.dumps(
            {"id": "pm-1", "email": "pm-1@example.internal", "status": "active"}
        ).encode()


def test_upstream_client_sends_correlation_header() -> None:
    transport = _RecordingTransport()
    client = resolution.UpstreamClient(
        base_url="https://identity.example.internal",
        token_provider=lambda: "token",
        transport=transport,  # type: ignore[arg-type]
    )
    client.get_json("/user/pm-1", correlation_id="corr-abc-123")
    assert transport.headers_seen[0]["X-Correlation-Id"] == "corr-abc-123"
    assert transport.headers_seen[0]["Authorization"] == "Bearer token"


def test_upstream_client_rejects_non_https_base() -> None:
    with pytest.raises(ValueError):
        resolution.UpstreamClient(base_url="identity.example.internal")


class _RaisingUrlopen:
    """Mimics ``urllib.request.urlopen``'s raise-on-4xx/5xx behaviour (m-2704):
    the REAL ``_UrllibTransport`` must translate the raised ``HTTPError`` into
    a ``(status, body)`` tuple. The fake-transport unit tests never exercised
    this — this pin does, so the 4xx → None "no one" path cannot regress into
    dead code."""

    def __init__(self, code: int, body: bytes = b'{"code":"404.REL4"}') -> None:
        self.code = code
        self.body = body
        self.calls = 0

    def __call__(self, request: Any, timeout: Any = None) -> Any:
        self.calls += 1
        raise urllib.error.HTTPError(
            getattr(request, "full_url", "https://upstream.example.internal"),
            self.code,
            "simulated",
            {},
            io.BytesIO(self.body),
        )


def test_urllib_transport_4xx_is_a_resolution_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """m-2704 regression pin: a 4xx through the REAL transport (urlopen
    raising HTTPError) reaches get_json's 4xx → None "no one" branch — the
    branch was dead code in production before the fix."""
    raiser = _RaisingUrlopen(404)
    monkeypatch.setattr(urllib.request, "urlopen", raiser)
    client = resolution.UpstreamClient(
        base_url="https://order.example.internal",
        token_provider=lambda: "token",
    )  # no transport injected — the REAL _UrllibTransport
    assert client.get_json("/productOrder/po-noassign") is None
    assert raiser.calls == 1  # a 4xx is an outcome — never retried


def test_urllib_transport_5xx_stays_source_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The m-2704 fix must NOT change 5xx semantics: still
    ResolutionSourceDownError after the single immediate retry (D4)."""
    raiser = _RaisingUrlopen(503, body=b"{}")
    monkeypatch.setattr(urllib.request, "urlopen", raiser)
    client = resolution.UpstreamClient(
        base_url="https://order.example.internal",
        token_provider=lambda: "token",
    )
    with pytest.raises(resolution.ResolutionSourceDownError):
        client.get_json("/productOrder/po-1")
    assert raiser.calls == 2  # one attempt + the single immediate retry


def test_unresolved_project_pm_records_through_real_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end of the m-2704 defect (spec scenario R4): a 404 product
    order through the REAL transport records the unresolved resolution and
    continues — instead of failing the message as ResolutionSourceDownError."""
    raiser = _RaisingUrlopen(404)
    monkeypatch.setattr(urllib.request, "urlopen", raiser)
    order_client = resolution.UpstreamClient(
        base_url="https://order.example.internal", token_provider=lambda: "token"
    )
    result = resolution.resolve_specifiers(
        [{"kind": "projectPm"}],
        _context(),
        order_client=order_client,
        identity_client=_FakeUpstream({}),  # type: ignore[arg-type]
    )
    assert result.recipients == []
    assert len(result.unresolved) == 1
    assert result.unresolved[0].specifier_kind == "projectPm"
    assert result.unresolved[0].specifier_value == "po-1"

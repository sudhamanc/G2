"""Unit tests for ``galaxy_common.policy`` (task 3.4, TM-05/T-8/T-9).

A fake ``PolicyClient`` + fake DSQL provider (no AWS) cover the task's verify
criterion: allow, deny, timeout, the ``GALAXY_POLICY_FORCE_FAIL`` toggle and
the audit-failure path — plus the principal/entity/context assembly.
"""

from __future__ import annotations

from typing import Any

import pytest
from fakes import FakeExecutor, FakeProvider, FakeResult

from galaxy_common.auth import Caller, use_caller
from galaxy_common.policy import IsAuthorizedResult, authorize
from galaxy_common.tmf import TmfApiError, TmfErrorKind


class FakePolicyClient:
    """Records the request; returns a scripted decision or raises."""

    def __init__(
        self,
        *,
        decision: str = "ALLOW",
        raises: Exception | None = None,
    ) -> None:
        self.decision = decision
        self.raises = raises
        self.calls: list[dict[str, Any]] = []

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
        self.calls.append(
            {
                "policy_store_id": policy_store_id,
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        if self.raises is not None:
            raise self.raises
        return IsAuthorizedResult(decision=self.decision)


class AssignmentsExecutor(FakeExecutor):
    """FakeExecutor that answers the assignments SELECT with scripted rows
    and can fail the audit INSERT (TM-05)."""

    def __init__(
        self,
        *,
        assignments: list[str] | None = None,
        audit_fails: bool = False,
    ) -> None:
        super().__init__()
        self._assignments = assignments or []
        self._audit_fails = audit_fails

    def execute(self, sql: str, params: Any = None) -> FakeResult:
        if sql.startswith("SELECT customer_key FROM identity_customer_assignment"):
            assert params is not None
            self.executed.append((sql, params))  # record like the base fake
            return FakeResult([(row,) for row in self._assignments])
        if sql.startswith("INSERT INTO identity_audit_entry") and self._audit_fails:
            raise RuntimeError("DSQL unavailable")
        return super().execute(sql, params)


@pytest.fixture(autouse=True)
def _isolate_caller() -> Any:
    with use_caller(None):
        yield


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GALAXY_POLICY_FORCE_FAIL", raising=False)
    monkeypatch.setenv("GALAXY_VP_POLICY_STORE_ID", "store-test")


def _user(subject: str = "user-1", roles: tuple[str, ...] = ("admin",)) -> Caller:
    return Caller(kind="user", subject=subject, roles=roles)


def _client() -> Caller:
    return Caller(kind="client", subject="client-m2m", roles=())


# --------------------------------------------------------------------------
# Allow / deny / fail-closed
# --------------------------------------------------------------------------


def test_allow_proceeds_without_audit() -> None:
    vp = FakePolicyClient(decision="ALLOW")
    conn = AssignmentsExecutor()
    provider = FakeProvider(conn)

    with use_caller(_user()):
        authorize(
            action="readDemoCollection",
            resource="DemoCollection",
            vp_client=vp,
            provider=provider,
        )

    assert len(vp.calls) == 1
    # No audit entry on the allow path.
    assert not any(
        sql.startswith("INSERT INTO identity_audit_entry") for sql, _ in conn.executed
    )


def test_require_environment_missing_key_fails_503_before_vp() -> None:
    """TM-01 defense-in-depth (add-catalog-effective-dates-and-promotion): an
    authoring evaluation that omits ``context.environment`` is a programming
    mistake — the wrapper fails it loudly with 503 ``PolicyServiceUnavailable``
    BEFORE the VP call (the call site never reaches the policy service)."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = AssignmentsExecutor()
    provider = FakeProvider(conn)

    with use_caller(_user()), pytest.raises(TmfApiError) as exc_info:
        authorize(
            action="manageProductSpecification",
            resource="ProductSpecification",
            require_environment=True,
            vp_client=vp,
            provider=provider,
        )

    exc = exc_info.value
    assert exc.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc.reason == "PolicyServiceUnavailable"
    # The VP call was never made (the assertion fires before it).
    assert vp.calls == []


def test_require_environment_with_key_attaches_it_and_proceeds() -> None:
    """With the key present, the evaluation proceeds and the VP request carries
    ``context.environment`` (the dev-only forbid's input)."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = AssignmentsExecutor()
    provider = FakeProvider(conn)

    with use_caller(_user()):
        authorize(
            action="manageProductSpecification",
            resource="ProductSpecification",
            extra_context={"environment": "dev"},
            require_environment=True,
            vp_client=vp,
            provider=provider,
        )

    assert len(vp.calls) == 1
    context = vp.calls[0]["context"]
    assert context["environment"] == {"string": "dev"}


def test_explicit_deny_raises_403_and_writes_denied_audit() -> None:
    vp = FakePolicyClient(decision="EXPLICIT_DENY")
    conn = AssignmentsExecutor()
    provider = FakeProvider(conn)

    with use_caller(_user()), pytest.raises(TmfApiError) as exc_info:
        authorize(
            action="readDemoRecord",
            resource="DemoRecord",
            resource_id="record-1",
            target_customer="customer-b",
            vp_client=vp,
            provider=provider,
        )

    exc = exc_info.value
    assert exc.kind is TmfErrorKind.AUTHORIZATION
    assert exc.code == "403"
    assert exc.reason != ""
    audits = [
        (sql, params)
        for sql, params in conn.executed
        if sql.startswith("INSERT INTO identity_audit_entry")
    ]
    assert len(audits) == 1
    params = audits[0][1]
    assert params is not None
    # (actor, actor_kind, action, target, outcome, correlation_id)
    assert params[0] == "user-1"
    assert params[1] == "user"
    assert params[2] == "request.denied"
    assert params[3] == "DemoRecord:record-1"
    assert params[4] == "denied"


def test_implicit_deny_is_a_deny() -> None:
    vp = FakePolicyClient(decision="IMPLICIT_DENY")
    with use_caller(_user()), pytest.raises(TmfApiError) as exc_info:
        authorize(
            action="readDemoCollection",
            resource="DemoCollection",
            vp_client=vp,
            provider=FakeProvider(AssignmentsExecutor()),
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION


def test_vp_error_fails_closed_503_with_failed_audit() -> None:
    vp = FakePolicyClient(raises=TimeoutError("VP timed out"))
    conn = AssignmentsExecutor()
    with use_caller(_user()), pytest.raises(TmfApiError) as exc_info:
        authorize(
            action="readDemoCollection",
            resource="DemoCollection",
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    exc = exc_info.value
    assert exc.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc.reason == "PolicyServiceUnavailable"
    audits = [
        params
        for sql, params in conn.executed
        if sql.startswith("INSERT INTO identity_audit_entry")
    ]
    assert len(audits) == 1
    assert audits[0] is not None
    assert audits[0][4] == "failed"  # outcome
    assert audits[0][2] == "request.unavailable"


def test_force_fail_toggle_fails_closed_without_calling_vp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # T-20: the toggle is availability-only — it forces the 503, never an allow.
    monkeypatch.setenv("GALAXY_POLICY_FORCE_FAIL", "true")
    vp = FakePolicyClient(decision="ALLOW")
    conn = AssignmentsExecutor()
    with use_caller(_user()), pytest.raises(TmfApiError) as exc_info:
        authorize(
            action="readDemoCollection",
            resource="DemoCollection",
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert vp.calls == []  # the VP was never called
    assert any(
        sql.startswith("INSERT INTO identity_audit_entry") for sql, _ in conn.executed
    )


def test_audit_failure_stays_denied() -> None:
    # TM-05 / T-9: a deny whose audit write fails propagates as a contained
    # error — the request stays denied; the helper never returns "allow".
    vp = FakePolicyClient(decision="EXPLICIT_DENY")
    conn = AssignmentsExecutor(audit_fails=True)
    with use_caller(_user()), pytest.raises(RuntimeError, match="stays denied"):
        authorize(
            action="readDemoCollection",
            resource="DemoCollection",
            vp_client=vp,
            provider=FakeProvider(conn),
        )


# --------------------------------------------------------------------------
# Principal / entity / context assembly
# --------------------------------------------------------------------------


def test_user_principal_carries_roles_entity_and_assignments() -> None:
    vp = FakePolicyClient(decision="ALLOW")
    conn = AssignmentsExecutor(assignments=["customer-a", "customer-b"])
    with use_caller(_user(roles=("customerProjectManager",))):
        authorize(
            action="readDemoRecord",
            resource="DemoRecord",
            resource_id="record-9",
            target_customer="customer-a",
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    call = vp.calls[0]
    assert call["principal"] == {
        "entityType": "User",
        "entityId": "user-1",
    }
    # Inline principal entity with the roles attribute (no entity sync).
    assert call["entities"] == [
        {
            "identifier": {"entityType": "User", "entityId": "user-1"},
            "attributes": {
                "roles": {"set": [{"string": "customerProjectManager"}]},
            },
        }
    ]
    # Assignments fetched for the user and carried in the context.
    assert any(
        sql.startswith("SELECT customer_key FROM identity_customer_assignment")
        for sql, _ in conn.executed
    )
    assert call["context"]["assignedCustomers"] == {
        "set": [{"string": "customer-a"}, {"string": "customer-b"}]
    }
    assert call["context"]["targetCustomer"] == {"string": "customer-a"}
    assert call["action"] == {
        "actionType": "GalaxyIdentity::Action",
        "actionId": "readDemoRecord",
    }
    assert call["resource"] == {"entityType": "DemoRecord", "entityId": "record-9"}


def test_client_principal_skips_assignments_and_roles() -> None:
    vp = FakePolicyClient(decision="ALLOW")
    conn = AssignmentsExecutor(assignments=["should-not-be-read"])
    with use_caller(_client()):
        authorize(
            action="readDemoCollection",
            resource="DemoCollection",
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    call = vp.calls[0]
    assert call["principal"] == {"entityType": "Client", "entityId": "client-m2m"}
    assert call["entities"] is None
    # M2M principals skip the assignment fetch entirely.
    assert not any(sql.startswith("SELECT customer_key") for sql, _ in conn.executed)
    assert call["context"]["assignedCustomers"] == {"set": []}
    assert "targetCustomer" not in call["context"]


def test_extra_context_is_merged() -> None:
    vp = FakePolicyClient(decision="ALLOW")
    with use_caller(_user()):
        authorize(
            action="readDemoCollection",
            resource="DemoCollection",
            extra_context={"purpose": {"string": "demo"}},
            vp_client=vp,
            provider=FakeProvider(AssignmentsExecutor()),
        )
    assert vp.calls[0]["context"]["purpose"] == {"string": "demo"}


def test_missing_caller_is_a_contained_error() -> None:
    # Defensive: authorize() behind an unauthenticated handler is a bug.
    with pytest.raises(RuntimeError, match="authenticated caller"):
        authorize(
            action="readDemoCollection",
            resource="DemoCollection",
            vp_client=FakePolicyClient(),
            provider=FakeProvider(AssignmentsExecutor()),
        )


def test_missing_policy_store_id_is_a_config_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GALAXY_VP_POLICY_STORE_ID", raising=False)
    with (
        use_caller(_user()),
        pytest.raises(RuntimeError, match="GALAXY_VP_POLICY_STORE_ID"),
    ):
        authorize(
            action="readDemoCollection",
            resource="DemoCollection",
            vp_client=FakePolicyClient(),
            provider=FakeProvider(AssignmentsExecutor()),
        )


def test_policy_store_id_argument_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GALAXY_VP_POLICY_STORE_ID", "env-store")
    vp = FakePolicyClient(decision="ALLOW")
    with use_caller(_user()):
        authorize(
            action="readDemoCollection",
            resource="DemoCollection",
            policy_store_id="arg-store",
            vp_client=vp,
            provider=FakeProvider(AssignmentsExecutor()),
        )
    assert vp.calls[0]["policy_store_id"] == "arg-store"

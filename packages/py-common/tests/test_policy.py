"""Unit tests for ``galaxy_common.policy`` (task 3.4, TM-05/T-8/T-9).

A fake ``PolicyClient`` + fake DSQL provider (no AWS) cover the task's verify
criterion: allow, deny, timeout, the ``GALAXY_POLICY_FORCE_FAIL`` toggle and
the audit-failure path — plus the principal/entity/context assembly.
"""

from __future__ import annotations

from typing import Any

import pytest
from fakes import FakeExecutor, FakeProvider, FakeResult

from galaxy_common import policy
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


class DirectoryFailingExecutor(FakeExecutor):
    """FakeExecutor whose identity-directory read fails (TM-02); the audit
    INSERT still works unless ``audit_fails`` is set."""

    def __init__(self, *, audit_fails: bool = False) -> None:
        super().__init__()
        self._audit_fails = audit_fails

    def execute(self, sql: str, params: Any = None) -> FakeResult:
        if sql.startswith("SELECT customer_key FROM identity_customer_assignment"):
            raise RuntimeError("directory read failed")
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
    # Inline principal entity with the roles and sub attributes (no entity sync).
    assert call["entities"] == [
        {
            "identifier": {"entityType": "User", "entityId": "user-1"},
            "attributes": {
                "roles": {"set": [{"string": "customerProjectManager"}]},
                "sub": {"string": "user-1"},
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


def test_inline_user_entity_carries_sub_equal_to_caller_subject() -> None:
    """m-3425 / decision m-3526: the owning-PM `ProjectRecord` permit reads
    `principal.sub`, so the inline `User` entity carries the caller subject as
    a Cedar String attribute alongside `roles`."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = AssignmentsExecutor(assignments=["customer-a"])
    with use_caller(_user(subject="cognito-sub-42", roles=("customerProjectManager",))):
        authorize(
            action="manageProjectAssignment",
            resource="ProjectRecord",
            resource_id="project-7",
            target_customer="customer-a",
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    entities = vp.calls[0]["entities"]
    assert entities is not None and len(entities) == 1
    attributes = entities[0]["attributes"]
    assert attributes["sub"] == {"string": "cognito-sub-42"}
    assert attributes["roles"] == {"set": [{"string": "customerProjectManager"}]}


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


# --------------------------------------------------------------------------
# ADR-0024 decision 3 (add-pm-assignment-and-checklists, task 3.1):
# decision-time supervision resolution for programManager callers.
# --------------------------------------------------------------------------


class SupervisionExecutor(FakeExecutor):
    """FakeExecutor answering the caller's own assignments, the supervision
    read and the supervised-PM customer union."""

    def __init__(
        self,
        *,
        own_assignments: list[str],
        supervised: list[str],
        pm_customers: dict[str, list[str]],
    ) -> None:
        super().__init__()
        self._own = own_assignments
        self._supervised = supervised
        self._pm_customers = pm_customers

    def execute(self, sql: str, params: Any = None) -> FakeResult:
        params = tuple(params) if params is not None else ()
        flat = " ".join(sql.split())
        self.executed.append((sql, params))
        if flat.startswith(
            "SELECT customer_key FROM identity_customer_assignment WHERE user_id = %s"
        ):
            return FakeResult([(row,) for row in self._own])
        if flat.startswith(
            "SELECT customer_key FROM identity_customer_assignment "
            "WHERE user_id = ANY(%s)"
        ):
            out: list[str] = []
            for user_id in params[0]:
                out.extend(self._pm_customers.get(str(user_id), []))
            return FakeResult([(key,) for key in out])
        if flat.startswith(
            "SELECT project_manager_user_id FROM identity_program_assignment "
            "WHERE program_manager_user_id = %s"
        ):
            return FakeResult([(pm,) for pm in self._supervised])
        return FakeResult([])


def _pgm(subject: str = "pgm-1") -> Caller:
    return Caller(kind="user", subject=subject, roles=("programManager",))


def test_pgm_caller_gets_union_and_both_keys() -> None:
    """A programManager caller gets the supervisedPMs key and the assignedCustomers
    union (its own + its supervised PMs' customers)."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = SupervisionExecutor(
        own_assignments=["c-own"],
        supervised=["pm-1", "pm-2"],
        pm_customers={"pm-1": ["c-1", "c-2"], "pm-2": ["c-3"]},
    )
    with use_caller(_pgm()):
        authorize(
            action="manageProjectAssignment",
            resource="ProjectRecord",
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    context = vp.calls[0]["context"]
    # Both keys present.
    assert context["supervisedPMs"] == {"set": [{"string": "pm-1"}, {"string": "pm-2"}]}
    # The union: own + supervised PMs' customers (deduplicated).
    assert context["assignedCustomers"] == {
        "set": [
            {"string": "c-own"},
            {"string": "c-1"},
            {"string": "c-2"},
            {"string": "c-3"},
        ]
    }


def test_pgm_caller_with_no_supervision_gets_empty_key_and_own_only() -> None:
    """A PGM supervising no one still gets the supervisedPMs key (empty set) and
    its own assignments only."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = SupervisionExecutor(
        own_assignments=["c-own"], supervised=[], pm_customers={}
    )
    with use_caller(_pgm()):
        authorize(
            action="readDemoCollection",
            resource="DemoCollection",
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    context = vp.calls[0]["context"]
    assert context["supervisedPMs"] == {"set": []}
    assert context["assignedCustomers"] == {"set": [{"string": "c-own"}]}


def test_non_pgm_caller_gets_byte_identical_context_and_zero_extra_queries() -> None:
    """The backward-compatibility guard: a caller WITHOUT the programManager role
    gets a byte-identical context (no supervisedPMs key) and ZERO extra queries
    (no supervision read, no customer-union read) — every delivered component is
    unaffected."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = SupervisionExecutor(
        own_assignments=["c-1", "c-2"],
        supervised=["should-not-be-read"],
        pm_customers={"should-not-be-read": ["should-not-appear"]},
    )
    with use_caller(_user(roles=("customerProjectManager",))):
        authorize(
            action="readDemoRecord",
            resource="DemoRecord",
            resource_id="record-1",
            target_customer="c-1",
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    context = vp.calls[0]["context"]
    # No supervisedPMs key (byte-identical to the pre-change context).
    assert "supervisedPMs" not in context
    assert context["assignedCustomers"] == {
        "set": [{"string": "c-1"}, {"string": "c-2"}]
    }
    # ZERO extra queries: only the caller's own assignments SELECT ran — no
    # identity_program_assignment read, no ANY(%s) union read.
    assert not any("identity_program_assignment" in sql for sql, _ in conn.executed)
    assert not any("ANY" in sql.upper() for sql, _ in conn.executed)
    assignment_reads = [
        sql
        for sql, _ in conn.executed
        if sql.startswith("SELECT customer_key FROM identity_customer_assignment")
    ]
    assert len(assignment_reads) == 1


def test_m2m_client_gets_no_supervision_even_if_role_listed() -> None:
    """M2M clients skip the assignment fetch entirely (delivered behavior) — the
    supervision resolution never runs for them."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = SupervisionExecutor(
        own_assignments=[], supervised=["should-not-be-read"], pm_customers={}
    )
    with use_caller(_client()):
        authorize(
            action="readDemoCollection",
            resource="DemoCollection",
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    context = vp.calls[0]["context"]
    assert "supervisedPMs" not in context
    assert not any("identity_program_assignment" in sql for sql, _ in conn.executed)


# --------------------------------------------------------------------------
# Directory provider (board m-2674; ADR-0034): a dedicated-cluster component
# routes the identity-directory interactions to the shared-cluster provider;
# the component's domain data keeps its own provider.
# --------------------------------------------------------------------------


class _IdentityGuardExecutor(FakeExecutor):
    """The component's (dedicated-cluster) fake connection: records every
    statement and **fails loudly** if an identity-directory query ever reaches
    it — the exact defect m-2674 (``UndefinedTable`` on the dedicated cluster)."""

    def execute(self, sql: str, params: Any = None) -> FakeResult:
        if "identity_" in sql:
            raise AssertionError(
                f"identity-directory query hit the component provider: {sql!r}"
            )
        return super().execute(sql, params)


def test_directory_provider_routes_the_assignment_fetch() -> None:
    """The ``assignedCustomers`` fetch runs through the directory provider; the
    component provider sees no identity query and the context carries the
    directory's rows."""
    vp = FakePolicyClient(decision="ALLOW")
    dir_conn = AssignmentsExecutor(assignments=["customer-dir"])
    component_conn = _IdentityGuardExecutor()

    with use_caller(_user()):
        authorize(
            action="readDemoCollection",
            resource="DemoCollection",
            vp_client=vp,
            provider=FakeProvider(component_conn),
            directory_provider=FakeProvider(dir_conn),
        )

    assert any(
        sql.startswith("SELECT customer_key FROM identity_customer_assignment")
        for sql, _ in dir_conn.executed
    )
    # The component provider never saw an identity query (the guard above
    # would have raised); the context carries the directory's assignments.
    assert vp.calls[0]["context"]["assignedCustomers"] == {
        "set": [{"string": "customer-dir"}]
    }


def test_directory_provider_routes_the_supervision_resolution() -> None:
    """The programManager supervision reads (``identity_program_assignment`` +
    the supervised-PM customer union) run through the directory provider."""
    vp = FakePolicyClient(decision="ALLOW")
    dir_conn = SupervisionExecutor(
        own_assignments=["c-own"],
        supervised=["pm-1"],
        pm_customers={"pm-1": ["c-1"]},
    )
    component_conn = _IdentityGuardExecutor()

    with use_caller(_pgm()):
        authorize(
            action="readDemoCollection",
            resource="DemoCollection",
            vp_client=vp,
            provider=FakeProvider(component_conn),
            directory_provider=FakeProvider(dir_conn),
        )

    context = vp.calls[0]["context"]
    assert context["supervisedPMs"] == {"set": [{"string": "pm-1"}]}
    assert context["assignedCustomers"] == {
        "set": [{"string": "c-own"}, {"string": "c-1"}]
    }
    assert any("identity_program_assignment" in sql for sql, _ in dir_conn.executed)


def test_directory_provider_routes_the_deny_audit_write() -> None:
    """The deny/503 audit write is a directory interaction: it lands on the
    directory provider (one audit trail on the shared cluster), never on the
    component's dedicated cluster."""
    vp = FakePolicyClient(decision="EXPLICIT_DENY")
    dir_conn = AssignmentsExecutor()
    component_conn = _IdentityGuardExecutor()

    with use_caller(_user()), pytest.raises(TmfApiError):
        authorize(
            action="readDemoRecord",
            resource="DemoRecord",
            resource_id="record-1",
            vp_client=vp,
            provider=FakeProvider(component_conn),
            directory_provider=FakeProvider(dir_conn),
        )

    audits = [
        (sql, params)
        for sql, params in dir_conn.executed
        if sql.startswith("INSERT INTO identity_audit_entry")
    ]
    assert len(audits) == 1
    assert audits[0][1] is not None
    assert audits[0][1][4] == "denied"


def test_directory_audit_failure_stays_denied() -> None:
    """TM-05 holds with the directory provider: a failing directory audit write
    propagates as a contained error — the request stays denied, never allowed."""
    vp = FakePolicyClient(decision="EXPLICIT_DENY")
    dir_conn = AssignmentsExecutor(audit_fails=True)
    with use_caller(_user()), pytest.raises(RuntimeError, match="stays denied"):
        authorize(
            action="readDemoCollection",
            resource="DemoCollection",
            vp_client=vp,
            provider=FakeProvider(AssignmentsExecutor()),
            directory_provider=FakeProvider(dir_conn),
        )


def test_default_directory_provider_routes_everything_through_the_component() -> None:
    """The backward-compatibility guard (m-2674 exit criterion 1): with
    ``directory_provider`` unset, every identity-directory interaction — the
    assignment fetch AND the audit write — hits the component provider, exactly
    as before the seam existed."""
    vp = FakePolicyClient(decision="EXPLICIT_DENY")
    conn = AssignmentsExecutor(assignments=["customer-a"])
    with use_caller(_user()), pytest.raises(TmfApiError):
        authorize(
            action="readDemoRecord",
            resource="DemoRecord",
            resource_id="record-1",
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    assignment_reads = [
        sql
        for sql, _ in conn.executed
        if sql.startswith("SELECT customer_key FROM identity_customer_assignment")
    ]
    audits = [
        sql
        for sql, _ in conn.executed
        if sql.startswith("INSERT INTO identity_audit_entry")
    ]
    assert len(assignment_reads) == 1
    assert len(audits) == 1
    # The VP context still carries the component provider's assignments.
    assert vp.calls[0]["context"]["assignedCustomers"] == {
        "set": [{"string": "customer-a"}]
    }


# --------------------------------------------------------------------------
# Order-read scoping context (scope-order-reads-to-assigned-customers, task
# 1.1): dedicated targetCustomers (TM-02, TM-03) and policy.record_denial.
# --------------------------------------------------------------------------


def test_target_customers_serializes_sorted_distinct_set() -> None:
    """TM-03 / task 1.1: ``target_customers`` becomes a sorted, deduplicated
    Cedar set under ``context["targetCustomers"]``."""
    vp = FakePolicyClient(decision="ALLOW")
    with use_caller(_user()):
        authorize(
            action="readProductOrderData",
            resource="ProductOrder",
            resource_id="po-1",
            target_customers=["b", "a", "a"],
            vp_client=vp,
            provider=FakeProvider(AssignmentsExecutor()),
        )
    assert vp.calls[0]["context"]["targetCustomers"] == {
        "set": [{"string": "a"}, {"string": "b"}]
    }


def test_target_customers_empty_serializes_to_empty_set() -> None:
    """An order with no customer reference passes an empty target set."""
    vp = FakePolicyClient(decision="ALLOW")
    with use_caller(_user()):
        authorize(
            action="readProductOrderData",
            resource="ProductOrder",
            resource_id="po-n",
            target_customers=[],
            vp_client=vp,
            provider=FakeProvider(AssignmentsExecutor()),
        )
    assert vp.calls[0]["context"]["targetCustomers"] == {"set": []}


def test_default_target_customers_omits_key_and_keeps_context_identical() -> None:
    """Backward-compatibility guard: callers that pass no target keep a
    byte-identical context (no ``targetCustomers`` key)."""
    vp = FakePolicyClient(decision="ALLOW")
    with use_caller(_user()):
        authorize(
            action="readDemoCollection",
            resource="DemoCollection",
            vp_client=vp,
            provider=FakeProvider(AssignmentsExecutor(assignments=["customer-a"])),
        )
    context = vp.calls[0]["context"]
    assert "targetCustomers" not in context
    assert context == {"assignedCustomers": {"set": [{"string": "customer-a"}]}}


def test_target_customer_and_target_customers_are_both_present() -> None:
    vp = FakePolicyClient(decision="ALLOW")
    with use_caller(_user()):
        authorize(
            action="readDemoRecord",
            resource="DemoRecord",
            resource_id="record-1",
            target_customer="customer-a",
            target_customers=["customer-b", "customer-a"],
            vp_client=vp,
            provider=FakeProvider(AssignmentsExecutor()),
        )
    context = vp.calls[0]["context"]
    assert context["targetCustomer"] == {"string": "customer-a"}
    assert context["targetCustomers"] == {
        "set": [{"string": "customer-a"}, {"string": "customer-b"}]
    }


def test_client_principal_gets_target_customers_and_no_assignments() -> None:
    vp = FakePolicyClient(decision="ALLOW")
    conn = AssignmentsExecutor(assignments=["should-not-be-read"])
    with use_caller(_client()):
        authorize(
            action="readServiceOrderData",
            resource="ServiceOrder",
            resource_id="so-b",
            target_customers=["customer-b"],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    context = vp.calls[0]["context"]
    assert context["targetCustomers"] == {"set": [{"string": "customer-b"}]}
    assert context["assignedCustomers"] == {"set": []}
    assert not any(sql.startswith("SELECT customer_key") for sql, _ in conn.executed)


_RESERVED_CONTEXT_KEYS = (
    "assignedCustomers",
    "supervisedPMs",
    "targetCustomer",
    "targetCustomers",
    "administeredGroups",
    "targetGroup",
    "memberGroups",
    "targetUserGroups",
)


@pytest.mark.parametrize("reserved_key", _RESERVED_CONTEXT_KEYS)
def test_reserved_extra_context_key_raises_before_vp_and_audit(
    reserved_key: str,
) -> None:
    """TM-03: a reserved decision-context key in extra_context is rejected
    loudly with ValueError before any VP call or audit write."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = AssignmentsExecutor(assignments=["customer-a"])
    with (
        use_caller(_user()),
        pytest.raises(ValueError, match="reserved key"),
    ):
        authorize(
            action="readProductOrderData",
            resource="ProductOrder",
            resource_id="po-1",
            extra_context={reserved_key: "customer-b"},
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    assert vp.calls == []
    assert not any(
        sql.startswith("INSERT INTO identity_audit_entry") for sql, _ in conn.executed
    )


def test_extra_context_merges_while_dedicated_keys_stay_authoritative() -> None:
    """TM-03: non-reserved extra_context still merges, and the dedicated
    scope/target keys carry the decision-time values."""
    vp = FakePolicyClient(decision="ALLOW")
    with use_caller(_user()):
        authorize(
            action="readProductOrderData",
            resource="ProductOrder",
            resource_id="po-1",
            target_customer="customer-a",
            target_customers=["customer-a", "customer-b"],
            extra_context={"purpose": {"string": "demo"}},
            vp_client=vp,
            provider=FakeProvider(AssignmentsExecutor(assignments=["customer-a"])),
        )
    context = vp.calls[0]["context"]
    assert context["purpose"] == {"string": "demo"}
    assert context["assignedCustomers"] == {"set": [{"string": "customer-a"}]}
    assert context["targetCustomer"] == {"string": "customer-a"}
    assert context["targetCustomers"] == {
        "set": [{"string": "customer-a"}, {"string": "customer-b"}]
    }


# --------------------------------------------------------------------------
# TM-02: identity-directory read failure inside authorize() fails closed
# (scope-order-reads-to-assigned-customers, task 1.1).
# --------------------------------------------------------------------------


def test_directory_read_failure_inside_authorize_fails_closed_503() -> None:
    """TM-02: a failing identity-directory read inside authorize() takes the
    existing fail-closed path: no VP call, one request.unavailable audit row,
    TMF 503 PolicyServiceUnavailable."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = DirectoryFailingExecutor()
    with use_caller(_user()), pytest.raises(TmfApiError) as exc_info:
        authorize(
            action="readProductOrderData",
            resource="ProductOrder",
            resource_id="po-1",
            target_customers=["customer-a"],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    exc = exc_info.value
    assert exc.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc.reason == "PolicyServiceUnavailable"
    assert vp.calls == []
    audits = [
        params
        for sql, params in conn.executed
        if sql.startswith("INSERT INTO identity_audit_entry")
    ]
    assert len(audits) == 1
    assert audits[0] is not None
    assert audits[0][2] == "request.unavailable"
    assert audits[0][3] == "ProductOrder:po-1"
    assert audits[0][4] == "failed"


def test_directory_read_and_audit_failure_inside_authorize_is_contained_500() -> None:
    """TM-02 / TM-05: when the same directory outage also breaks the audit
    write, the failure is the contained 500 (RuntimeError) and the request
    stays denied — no VP call is made."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = DirectoryFailingExecutor(audit_fails=True)
    with use_caller(_user()), pytest.raises(RuntimeError, match="stays denied"):
        authorize(
            action="readProductOrderData",
            resource="ProductOrder",
            resource_id="po-1",
            target_customers=["customer-a"],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    assert vp.calls == []


# --------------------------------------------------------------------------
# policy.record_denial: the handler-side refusal audit entry (TM-02, TM-05,
# scope-order-reads-to-assigned-customers task 1.1).
# --------------------------------------------------------------------------


class _ConnectFailingProvider:
    """ConnectionProvider whose connect() always raises."""

    def connect(self) -> FakeExecutor:
        raise RuntimeError("connect failed")


def test_record_denial_writes_one_denied_audit_row() -> None:
    conn = AssignmentsExecutor()
    with use_caller(_user()):
        policy.record_denial(
            action="request.denied",
            resource="ServiceOrderCollection",
            provider=FakeProvider(conn),
        )
    audits = [
        params
        for sql, params in conn.executed
        if sql.startswith("INSERT INTO identity_audit_entry")
    ]
    assert len(audits) == 1
    assert audits[0] is not None
    assert audits[0][0] == "user-1"
    assert audits[0][1] == "user"
    assert audits[0][2] == "request.denied"
    assert audits[0][3] == "ServiceOrderCollection"
    assert audits[0][4] == "denied"
    assert isinstance(audits[0][5], str) and audits[0][5]


def test_record_denial_accepts_explicit_caller_and_resource_id() -> None:
    conn = AssignmentsExecutor()
    policy.record_denial(
        _client(),
        action="request.denied",
        resource="ProductOrder",
        resource_id="po-1",
        provider=FakeProvider(conn),
    )
    audits = [
        params
        for sql, params in conn.executed
        if sql.startswith("INSERT INTO identity_audit_entry")
    ]
    assert len(audits) == 1
    assert audits[0] is not None
    assert audits[0][0] == "client-m2m"
    assert audits[0][1] == "client"
    assert audits[0][3] == "ProductOrder:po-1"
    assert audits[0][4] == "denied"


def test_record_denial_audit_insert_failure_raises_runtime_error() -> None:
    conn = AssignmentsExecutor(audit_fails=True)
    with use_caller(_user()), pytest.raises(RuntimeError, match="stays denied"):
        policy.record_denial(
            action="request.denied",
            resource="ServiceOrderCollection",
            provider=FakeProvider(conn),
        )


def test_record_denial_provider_failure_raises_runtime_error() -> None:
    with use_caller(_user()), pytest.raises(RuntimeError, match="stays denied"):
        policy.record_denial(
            action="request.denied",
            resource="ServiceOrderCollection",
            provider=_ConnectFailingProvider(),
        )


def test_record_denial_without_caller_is_a_contained_error() -> None:
    with pytest.raises(RuntimeError, match="authenticated caller"):
        policy.record_denial(
            action="request.denied",
            resource="ServiceOrderCollection",
            provider=FakeProvider(AssignmentsExecutor()),
        )


def test_record_denial_routes_to_directory_provider() -> None:
    dir_conn = AssignmentsExecutor()
    component_conn = _IdentityGuardExecutor()
    with use_caller(_user()):
        policy.record_denial(
            action="request.denied",
            resource="ServiceOrderCollection",
            provider=FakeProvider(component_conn),
            directory_provider=FakeProvider(dir_conn),
        )
    audits = [
        params
        for sql, params in dir_conn.executed
        if sql.startswith("INSERT INTO identity_audit_entry")
    ]
    assert len(audits) == 1
    assert audits[0] is not None
    assert audits[0][4] == "denied"


# --------------------------------------------------------------------------
# Opt-in group authority context (add-user-groups task 1.2; ADR-0051):
# administeredGroups / targetGroup reserved keys for user principals only.
# --------------------------------------------------------------------------

_GROUP_ADMIN_QUERY_PREFIX = "SELECT group_id FROM identity_user_group_admin"


class GroupAuthorityExecutor(AssignmentsExecutor):
    """FakeExecutor answering the effective-coverage read and the
    administered-groups read; can fail the administered read."""

    def __init__(
        self,
        *,
        assignments: list[str] | None = None,
        administered: list[str] | None = None,
        admin_read_fails: bool = False,
        audit_fails: bool = False,
    ) -> None:
        super().__init__(assignments=assignments, audit_fails=audit_fails)
        self._administered = administered or []
        self._admin_read_fails = admin_read_fails

    def execute(self, sql: str, params: Any = None) -> FakeResult:
        if sql.startswith(_GROUP_ADMIN_QUERY_PREFIX):
            if self._admin_read_fails:
                raise RuntimeError("directory read failed")
            self.executed.append((sql, params))  # record like the base fake
            return FakeResult([(group_id,) for group_id in self._administered])
        return super().execute(sql, params)


def _group_admin_reads(conn: FakeExecutor) -> list[Any]:
    return [
        sql for sql, _ in conn.executed if sql.startswith(_GROUP_ADMIN_QUERY_PREFIX)
    ]


def test_group_authority_defaults_keep_context_byte_identical_and_zero_reads() -> None:
    """With the new parameters at their defaults the context is byte-identical
    to the delivered helper and no administered-groups read runs."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = GroupAuthorityExecutor(
        assignments=["customer-a"], administered=["g-should-not-be-read"]
    )
    with use_caller(_user(roles=("customerProjectManager",))):
        authorize(
            action="readDemoCollection",
            resource="DemoCollection",
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    context = vp.calls[0]["context"]
    assert context == {"assignedCustomers": {"set": [{"string": "customer-a"}]}}
    assert "administeredGroups" not in context
    assert "targetGroup" not in context
    assert _group_admin_reads(conn) == []


def test_group_authority_true_reads_and_adds_administered_groups_set() -> None:
    """``group_authority=True`` reads the caller's administered group ids and
    carries them as the Cedar set ``context["administeredGroups"]``."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = GroupAuthorityExecutor(administered=["g-1", "g-2"])
    with use_caller(_user()):
        authorize(
            action="readUserGroup",
            resource="UserGroupCollection",
            group_authority=True,
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    context = vp.calls[0]["context"]
    assert context["administeredGroups"] == {
        "set": [{"string": "g-1"}, {"string": "g-2"}]
    }
    reads = [
        params
        for sql, params in conn.executed
        if sql.startswith(_GROUP_ADMIN_QUERY_PREFIX)
    ]
    assert len(reads) == 1
    assert reads[0] == ("user-1",)


def test_group_authority_true_empty_set_still_presents_key() -> None:
    """A caller who administers no group still gets an empty Cedar set — the
    permits test ``!isEmpty()``/``contains`` and a missing key would deny."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = GroupAuthorityExecutor(administered=[])
    with use_caller(_user(roles=("customerProjectManager",))):
        authorize(
            action="searchDirectoryUsers",
            resource="UserDirectory",
            group_authority=True,
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    assert vp.calls[0]["context"]["administeredGroups"] == {"set": []}


def test_target_group_adds_target_group_string_without_administered_groups() -> None:
    """``target_group`` adds the string key ``context["targetGroup"]``; without
    ``group_authority``/``group_authority_scope`` the administered key stays
    absent (collection decisions and admin callers)."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = GroupAuthorityExecutor(administered=["g-should-not-be-read"])
    with use_caller(_user(roles=("customerProjectManager",))):
        authorize(
            action="manageGroupMembership",
            resource="UserGroupMember",
            target_group="g-1",
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    context = vp.calls[0]["context"]
    assert context["targetGroup"] == {"string": "g-1"}
    assert "administeredGroups" not in context
    assert _group_admin_reads(conn) == []


def test_group_authority_scope_skips_the_directory_read() -> None:
    """``group_authority_scope`` takes the ids as given (already resolved by
    ``directory.resolve_scope``) — no administered-groups read runs."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = GroupAuthorityExecutor(administered=["g-should-not-be-read"])
    with use_caller(_user(roles=("customerProjectManager",))):
        authorize(
            action="readUserGroup",
            resource="UserGroup",
            resource_id="g-1",
            target_group="g-1",
            group_authority=True,
            group_authority_scope=["g-1"],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    context = vp.calls[0]["context"]
    assert context["administeredGroups"] == {"set": [{"string": "g-1"}]}
    assert context["targetGroup"] == {"string": "g-1"}
    assert _group_admin_reads(conn) == []


def test_group_authority_scope_without_flag_still_adds_administered_groups() -> None:
    """A supplied ``group_authority_scope`` alone is enough to add the key
    (``group_authority or group_authority_scope is not None``)."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = GroupAuthorityExecutor(administered=["g-should-not-be-read"])
    with use_caller(_user(roles=("customerProjectManager",))):
        authorize(
            action="readUserGroup",
            resource="UserGroupCollection",
            group_authority_scope=["g-7"],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    assert vp.calls[0]["context"]["administeredGroups"] == {"set": [{"string": "g-7"}]}
    assert _group_admin_reads(conn) == []


def test_group_authority_scope_empty_presents_empty_set_and_skips_read() -> None:
    vp = FakePolicyClient(decision="ALLOW")
    conn = GroupAuthorityExecutor(administered=["g-should-not-be-read"])
    with use_caller(_user(roles=("customerProjectManager",))):
        authorize(
            action="readUserGroup",
            resource="UserGroupCollection",
            group_authority=True,
            group_authority_scope=[],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    assert vp.calls[0]["context"]["administeredGroups"] == {"set": []}
    assert _group_admin_reads(conn) == []


def test_directory_scope_and_group_authority_scope_keep_one_resolution() -> None:
    """A handler that resolved the scope once passes both ``directory_scope``
    and ``group_authority_scope``: authorize() runs no directory read at all."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = GroupAuthorityExecutor(
        assignments=["c-should-not-be-read"],
        administered=["g-should-not-be-read"],
    )
    with use_caller(_user(roles=("customerProjectManager",))):
        authorize(
            action="readUserGroup",
            resource="UserGroup",
            resource_id="g-1",
            target_group="g-1",
            group_authority=True,
            group_authority_scope=["g-1"],
            directory_scope=(["c-a"], []),
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    context = vp.calls[0]["context"]
    assert context["assignedCustomers"] == {"set": [{"string": "c-a"}]}
    assert context["administeredGroups"] == {"set": [{"string": "g-1"}]}
    assert conn.executed == []


def test_group_authority_read_uses_directory_provider() -> None:
    """The opt-in administered-groups read is a directory interaction and
    follows ``directory_provider`` when a component owns a dedicated cluster."""
    vp = FakePolicyClient(decision="ALLOW")
    dir_conn = GroupAuthorityExecutor(administered=["g-1"])
    component_conn = _IdentityGuardExecutor()
    with use_caller(_user()):
        authorize(
            action="readUserGroup",
            resource="UserGroupCollection",
            group_authority=True,
            vp_client=vp,
            provider=FakeProvider(component_conn),
            directory_provider=FakeProvider(dir_conn),
        )
    assert vp.calls[0]["context"]["administeredGroups"] == {"set": [{"string": "g-1"}]}
    assert len(_group_admin_reads(dir_conn)) == 1


def test_group_authority_read_failure_fails_closed_503_with_unavailable_audit() -> None:
    """A failing administered-groups read takes the existing fail-closed path:
    no VP call, one ``request.unavailable`` audit row, 503
    ``PolicyServiceUnavailable``."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = GroupAuthorityExecutor(admin_read_fails=True)
    with use_caller(_user()), pytest.raises(TmfApiError) as exc_info:
        authorize(
            action="readUserGroup",
            resource="UserGroupCollection",
            group_authority=True,
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    exc = exc_info.value
    assert exc.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc.reason == "PolicyServiceUnavailable"
    assert vp.calls == []
    audits = [
        params
        for sql, params in conn.executed
        if sql.startswith("INSERT INTO identity_audit_entry")
    ]
    assert len(audits) == 1
    assert audits[0] is not None
    assert audits[0][2] == "request.unavailable"
    assert audits[0][4] == "failed"


def test_group_authority_read_and_audit_failure_is_contained_500() -> None:
    """When the same directory outage also breaks the audit write, the failure
    is the contained 500 (RuntimeError) and the request stays denied — no VP
    call is made."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = GroupAuthorityExecutor(admin_read_fails=True, audit_fails=True)
    with use_caller(_user()), pytest.raises(RuntimeError, match="stays denied"):
        authorize(
            action="readUserGroup",
            resource="UserGroupCollection",
            group_authority=True,
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    assert vp.calls == []


def test_client_principal_gets_no_group_context_keys() -> None:
    """A Client (M2M) principal gets no group context — neither
    ``administeredGroups`` nor ``targetGroup`` — and no group read."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = GroupAuthorityExecutor(
        assignments=["should-not-be-read"], administered=["g-should-not-be-read"]
    )
    with use_caller(_client()):
        authorize(
            action="manageGroupMembership",
            resource="UserGroupMember",
            target_group="g-1",
            group_authority=True,
            group_authority_scope=["g-1"],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    context = vp.calls[0]["context"]
    assert "administeredGroups" not in context
    assert "targetGroup" not in context
    assert _group_admin_reads(conn) == []


# --------------------------------------------------------------------------
# Opt-in member/target group context (assign-projects-through-user-groups
# task 1.2; design › D4, Shared helper API › galaxy_common.policy):
# memberGroups / targetUserGroups reserved keys for user principals only.
# --------------------------------------------------------------------------

_MEMBER_GROUP_QUERY_PREFIX = "SELECT group_id FROM identity_user_group_member"


class MemberGroupExecutor(GroupAuthorityExecutor):
    """FakeExecutor answering the member-group read (``member_group_ids``) and
    recording it, so the no-extra-query guard can assert policy runs none of
    it."""

    def __init__(self, *, members: list[str] | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._members = members or []

    def execute(self, sql: str, params: Any = None) -> FakeResult:
        if sql.startswith(_MEMBER_GROUP_QUERY_PREFIX):
            self.executed.append((sql, params))
            return FakeResult([(group_id,) for group_id in self._members])
        return super().execute(sql, params)


def _member_group_reads(conn: FakeExecutor) -> list[Any]:
    return [
        sql for sql, _ in conn.executed if sql.startswith(_MEMBER_GROUP_QUERY_PREFIX)
    ]


def test_member_groups_defaults_keep_context_byte_identical_and_zero_extra_queries() -> (
    None
):
    """With ``member_groups``/``target_user_groups`` at their defaults (None)
    the context is byte-identical to the delivered helper and no member/target
    group read runs — only the delivered effective-coverage read."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = MemberGroupExecutor(
        assignments=["customer-a"],
        administered=["g-should-not-be-read"],
        members=["g-should-not-be-read"],
    )
    with use_caller(_user(roles=("customerProjectManager",))):
        authorize(
            action="readDemoCollection",
            resource="DemoCollection",
            member_groups=None,
            target_user_groups=None,
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    context = vp.calls[0]["context"]
    assert context == {"assignedCustomers": {"set": [{"string": "customer-a"}]}}
    assert "memberGroups" not in context
    assert "targetUserGroups" not in context
    assert _member_group_reads(conn) == []
    assert _group_admin_reads(conn) == []
    # Exactly the delivered coverage read ran (zero extra queries).
    assert len(conn.executed) == 1
    assert conn.executed[0][0].startswith(
        "SELECT customer_key FROM identity_customer_assignment"
    )


def test_member_groups_true_adds_member_groups_set() -> None:
    """``member_groups=["g-1"]`` becomes the Cedar set context["memberGroups"]
    and targetUserGroups stays absent."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = MemberGroupExecutor(assignments=["customer-a"])
    with use_caller(_user(roles=("customerProjectManager",))):
        authorize(
            action="manageProjectAssignment",
            resource="GroupQueue",
            resource_id="project-1",
            target_group="g-1",
            member_groups=["g-1"],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    context = vp.calls[0]["context"]
    assert context["memberGroups"] == {"set": [{"string": "g-1"}]}
    assert "targetUserGroups" not in context
    assert context["targetGroup"] == {"string": "g-1"}
    assert _member_group_reads(conn) == []


def test_member_groups_empty_presents_key_with_empty_set() -> None:
    """``member_groups=[]`` still presents the key as an empty Cedar set — the
    permits test ``contains`` and a missing key would deny."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = MemberGroupExecutor(assignments=["customer-a"])
    with use_caller(_user(roles=("customerProjectManager",))):
        authorize(
            action="manageProjectAssignment",
            resource="GroupQueue",
            resource_id="project-1",
            target_group="g-1",
            member_groups=[],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    context = vp.calls[0]["context"]
    assert "memberGroups" in context
    assert context["memberGroups"] == {"set": []}


def test_target_user_groups_adds_target_user_groups_set() -> None:
    """``target_user_groups=["g-2"]`` becomes context["targetUserGroups"] and
    memberGroups stays absent."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = MemberGroupExecutor(assignments=["customer-a"])
    with use_caller(_user(roles=("customerProjectManager",))):
        authorize(
            action="manageProjectAssignment",
            resource="GroupQueue",
            resource_id="project-1",
            target_group="g-2",
            target_user_groups=["g-2"],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    context = vp.calls[0]["context"]
    assert context["targetUserGroups"] == {"set": [{"string": "g-2"}]}
    assert "memberGroups" not in context


def test_target_user_groups_empty_presents_key_with_empty_set() -> None:
    """``target_user_groups=[]`` still presents the key as an empty Cedar set."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = MemberGroupExecutor(assignments=["customer-a"])
    with use_caller(_user(roles=("customerProjectManager",))):
        authorize(
            action="manageProjectAssignment",
            resource="GroupQueue",
            resource_id="project-1",
            target_group="g-2",
            target_user_groups=[],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    context = vp.calls[0]["context"]
    assert "targetUserGroups" in context
    assert context["targetUserGroups"] == {"set": []}


def test_member_and_target_user_groups_together_keep_delivered_context() -> None:
    """Both opt-in sets ride beside the delivered context keys unchanged."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = MemberGroupExecutor(assignments=["customer-a"])
    with use_caller(_user(roles=("customerProjectManager",))):
        authorize(
            action="manageProjectAssignment",
            resource="GroupQueue",
            resource_id="project-1",
            target_customer="customer-a",
            target_group="g-1",
            member_groups=["g-1"],
            target_user_groups=["g-1", "g-2"],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    context = vp.calls[0]["context"]
    assert context["assignedCustomers"] == {"set": [{"string": "customer-a"}]}
    assert context["targetCustomer"] == {"string": "customer-a"}
    assert context["memberGroups"] == {"set": [{"string": "g-1"}]}
    assert context["targetUserGroups"] == {
        "set": [{"string": "g-1"}, {"string": "g-2"}]
    }
    assert context["targetGroup"] == {"string": "g-1"}


def test_client_principal_gets_no_member_or_target_user_group_keys() -> None:
    """A Client (M2M) principal gets no memberGroups/targetUserGroups context
    even when the call site supplies them, and no group reads run."""
    vp = FakePolicyClient(decision="ALLOW")
    conn = MemberGroupExecutor(
        assignments=["should-not-be-read"],
        administered=["g-should-not-be-read"],
        members=["g-should-not-be-read"],
    )
    with use_caller(_client()):
        authorize(
            action="manageProjectAssignment",
            resource="GroupQueue",
            resource_id="project-1",
            target_group="g-1",
            member_groups=["g-1"],
            target_user_groups=["g-2"],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    context = vp.calls[0]["context"]
    assert "memberGroups" not in context
    assert "targetUserGroups" not in context
    assert "targetGroup" not in context
    assert _member_group_reads(conn) == []
    assert _group_admin_reads(conn) == []

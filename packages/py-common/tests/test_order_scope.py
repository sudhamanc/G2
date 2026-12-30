"""Unit tests for ``galaxy_common.order_scope`` (scope-order-reads-to-assigned-
customers, task 1.2).

Covers the role truth table (``is_customer_scoped``), the decision-time
customer scope lookup (``customer_scope_for_reads``, including the TM-02
fail-closed mapping and logging), and the single item-decision helper
(``order_read_item_authorize``) in both its ``containsAny`` mode and the
``_CONTAINS_ANY = False`` per-key fallback (TM-04, no ``""`` sentinel).
"""

from __future__ import annotations

import logging
from typing import Any

import psycopg
import pytest
from fakes import FakeProvider

from galaxy_common import order_scope
from galaxy_common.auth import Caller, use_caller
from galaxy_common.db import OccExhaustedError
from galaxy_common.observability import use_correlation
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.testing import FakeExecutor, FakeResult
from galaxy_common.tmf import TmfApiError, TmfErrorKind


@pytest.fixture(autouse=True)
def _isolate_caller() -> Any:
    with use_caller(None):
        yield


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GALAXY_POLICY_FORCE_FAIL", raising=False)
    monkeypatch.setenv("GALAXY_VP_POLICY_STORE_ID", "store-test")


def _user(
    subject: str = "pm-1", roles: tuple[str, ...] = ("customerProjectManager",)
) -> Caller:
    return Caller(kind="user", subject=subject, roles=roles)


def _client() -> Caller:
    return Caller(kind="client", subject="client-m2m", roles=())


class DirectoryExecutor(FakeExecutor):
    """FakeExecutor answering the directory helper's identity-table reads.

    Seeded ``customer_assignments`` (user_id → customer keys) and
    ``program_assignments`` (program manager → supervised PM ids). Both can be
    mutated between calls (unassignment / role-change timing) and an optional
    ``raises`` exception makes the identity-directory read fail (TM-02).
    """

    def __init__(
        self,
        *,
        customer_assignments: dict[str, list[str]] | None = None,
        program_assignments: dict[str, list[str]] | None = None,
        raises: Exception | None = None,
    ) -> None:
        super().__init__()
        self.customer_assignments: dict[str, list[str]] = dict(
            customer_assignments or {}
        )
        self.program_assignments: dict[str, list[str]] = dict(program_assignments or {})
        self.raises = raises

    def execute(self, sql: str, params: Any = None) -> FakeResult:
        params = tuple(params) if params is not None else ()
        flat = " ".join(sql.split())
        if sql.startswith(
            "SELECT customer_key FROM identity_customer_assignment WHERE user_id = ANY(%s)"
        ):
            self.executed.append((sql, params))
            if self.raises is not None:
                raise self.raises
            out: list[str] = []
            for user_id in params[0]:
                out.extend(self.customer_assignments.get(str(user_id), []))
            return FakeResult([(key,) for key in out])
        if sql.startswith(
            "SELECT customer_key FROM identity_customer_assignment WHERE user_id = %s"
        ):
            self.executed.append((sql, params))
            if self.raises is not None:
                raise self.raises
            keys = self.customer_assignments.get(str(params[0]), [])
            return FakeResult([(key,) for key in keys])
        if flat.startswith(
            "SELECT project_manager_user_id FROM identity_program_assignment "
            "WHERE program_manager_user_id = %s"
        ):
            self.executed.append((sql, params))
            if self.raises is not None:
                raise self.raises
            pms = self.program_assignments.get(str(params[0]), [])
            return FakeResult([(pm,) for pm in pms])
        return super().execute(sql, params)


class _NoIdentityExecutor(FakeExecutor):
    """Component-provider guard: fails loudly if a directory read reaches it."""

    def execute(self, sql: str, params: Any = None) -> FakeResult:
        if "identity_" in sql:
            raise AssertionError(
                f"identity-directory query hit the component provider: {sql!r}"
            )
        return super().execute(sql, params)


class _ScriptedPolicyClient:
    """Records each VP request and returns a scripted decision or raises.

    ``script`` is consumed in order; an entry is ``(decision, None)`` for a
    decision or ``("", exception)`` to raise that exception.
    """

    def __init__(
        self,
        script: list[tuple[str, Exception | None]] | None = None,
    ) -> None:
        self._script = list(script or [("ALLOW", None)])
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
        entry = self._script.pop(0)
        decision, raises = entry
        if raises is not None:
            raise raises
        return IsAuthorizedResult(decision=decision)


# --------------------------------------------------------------------------
# Role definition (the one shared classification)
# --------------------------------------------------------------------------


def test_role_constant_sets_are_exact() -> None:
    assert order_scope.SCOPED_ROLES == frozenset(
        {"customerProjectManager", "programManager"}
    )
    assert order_scope.UNRESTRICTED_ORDER_ROLES == frozenset(
        {"admin", "orderOperations", "integrationEngineer", "internalReadOnly"}
    )


@pytest.mark.parametrize(
    ("roles", "expected"),
    [
        (("customerProjectManager",), True),
        (("programManager",), True),
        (("customerProjectManager", "programManager"), True),
        (("customerProjectManager", "orderOperations"), False),
        (("customerProjectManager", "admin"), False),
        (("programManager", "integrationEngineer"), False),
        (("programManager", "internalReadOnly"), False),
        (("admin",), False),
        (("orderOperations",), False),
        (("integrationEngineer",), False),
        (("internalReadOnly",), False),
        (("catalogManager",), False),
        (("admin", "orderOperations"), False),
        ((), False),
    ],
)
def test_is_customer_scoped_role_truth_table(
    roles: tuple[str, ...], expected: bool
) -> None:
    caller = Caller(kind="user", subject="user-1", roles=roles)
    assert order_scope.is_customer_scoped(caller) is expected


def test_is_customer_scoped_client_is_never_scoped() -> None:
    # M2M clients are never scoped even if a role string were somehow listed.
    client = Caller(
        kind="client", subject="client-m2m", roles=("customerProjectManager",)
    )
    assert order_scope.is_customer_scoped(client) is False


def test_is_customer_scoped_none_and_absent_caller_are_false() -> None:
    assert order_scope.is_customer_scoped(None) is False
    assert order_scope.is_customer_scoped() is False


def test_is_customer_scoped_defaults_to_current_caller() -> None:
    with use_caller(_user()):
        assert order_scope.is_customer_scoped() is True
    with use_caller(Caller(kind="user", subject="ops-1", roles=("orderOperations",))):
        assert order_scope.is_customer_scoped() is False


# --------------------------------------------------------------------------
# customer_scope_for_reads
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "roles",
    [
        ("admin",),
        ("orderOperations",),
        ("integrationEngineer",),
        ("internalReadOnly",),
        ("catalogManager",),
        ("customerProjectManager", "orderOperations"),
        (),
    ],
)
def test_customer_scope_for_reads_none_for_unrestricted(
    roles: tuple[str, ...],
) -> None:
    conn = DirectoryExecutor(customer_assignments={"pm-1": ["customer-a"]})
    provider = FakeProvider(conn)
    with use_caller(_user("pm-1", roles)):
        assert order_scope.customer_scope_for_reads(provider=provider) is None
    # Unrestricted callers issue no directory read at all.
    assert conn.executed == []
    assert provider.connect_count == 0


def test_customer_scope_for_reads_none_for_client() -> None:
    conn = DirectoryExecutor(customer_assignments={"client-m2m": ["customer-a"]})
    provider = FakeProvider(conn)
    with use_caller(_client()):
        assert order_scope.customer_scope_for_reads(provider=provider) is None
    assert conn.executed == []
    assert provider.connect_count == 0


def test_customer_scope_for_reads_none_without_caller() -> None:
    conn = DirectoryExecutor(customer_assignments={"pm-1": ["customer-a"]})
    assert order_scope.customer_scope_for_reads(provider=FakeProvider(conn)) is None
    assert conn.executed == []


def test_customer_scope_for_reads_returns_pm_assignments_without_extra_queries() -> (
    None
):
    conn = DirectoryExecutor(
        customer_assignments={"pm-1": ["customer-a", "customer-b"]},
        program_assignments={"pgm-1": ["pm-1"]},
    )
    with use_caller(_user("pm-1", ("customerProjectManager",))):
        scope = order_scope.customer_scope_for_reads(provider=FakeProvider(conn))
    assert scope == ["customer-a", "customer-b"]
    # A project manager gets own assignments only: zero supervision queries.
    assert not any("identity_program_assignment" in sql for sql, _ in conn.executed)
    assert not any("ANY" in sql.upper() for sql, _ in conn.executed)
    assert len(conn.executed) == 1


def test_customer_scope_for_reads_program_manager_supervised_union() -> None:
    conn = DirectoryExecutor(
        customer_assignments={
            "pgm-1": ["c-own", "c-1"],
            "pm-1": ["c-1", "c-2"],
            "pm-2": ["c-3"],
        },
        program_assignments={"pgm-1": ["pm-1", "pm-2"]},
    )
    with use_caller(_user("pgm-1", ("programManager",))):
        scope = order_scope.customer_scope_for_reads(provider=FakeProvider(conn))
    # Own first, supervised PMs' customers unioned, order-preserving dedupe.
    assert scope == ["c-own", "c-1", "c-2", "c-3"]


def test_customer_scope_for_reads_empty_scope_for_unassigned_pm() -> None:
    conn = DirectoryExecutor()
    with use_caller(_user("pm-empty", ("customerProjectManager",))):
        scope = order_scope.customer_scope_for_reads(provider=FakeProvider(conn))
    assert scope == []


def test_customer_scope_for_reads_no_cache_unassignment_and_assignment_take_effect() -> (
    None
):
    conn = DirectoryExecutor(customer_assignments={"pm-1": ["customer-a"]})
    provider = FakeProvider(conn)
    with use_caller(_user("pm-1", ("customerProjectManager",))):
        assert order_scope.customer_scope_for_reads(provider=provider) == ["customer-a"]
        # Unassignment takes effect on the very next call (no cache).
        conn.customer_assignments["pm-1"] = []
        assert order_scope.customer_scope_for_reads(provider=provider) == []
        # A new assignment takes effect on the next call as well.
        conn.customer_assignments["pm-1"] = ["customer-b"]
        assert order_scope.customer_scope_for_reads(provider=provider) == ["customer-b"]


def test_customer_scope_for_reads_routes_to_directory_provider() -> None:
    dir_conn = DirectoryExecutor(customer_assignments={"pm-1": ["customer-dir"]})
    component_conn = _NoIdentityExecutor()
    with use_caller(_user("pm-1", ("customerProjectManager",))):
        scope = order_scope.customer_scope_for_reads(
            provider=FakeProvider(component_conn),
            directory_provider=FakeProvider(dir_conn),
        )
    assert scope == ["customer-dir"]
    assert any("identity_customer_assignment" in sql for sql, _ in dir_conn.executed)
    # The component provider never saw the identity query (the guard raises).
    assert component_conn.executed == []


def test_customer_scope_for_reads_default_directory_provider_is_provider() -> None:
    conn = DirectoryExecutor(customer_assignments={"pm-1": ["customer-a"]})
    with use_caller(_user("pm-1", ("customerProjectManager",))):
        scope = order_scope.customer_scope_for_reads(provider=FakeProvider(conn))
    assert scope == ["customer-a"]
    assert any("identity_customer_assignment" in sql for sql, _ in conn.executed)


@pytest.mark.parametrize(
    "exc",
    [
        psycopg.OperationalError("connection lost"),
        OccExhaustedError(5),
        RuntimeError("directory read failed"),
    ],
)
def test_customer_scope_for_reads_directory_failure_fails_closed_503(
    exc: Exception,
) -> None:
    conn = DirectoryExecutor(customer_assignments={"pm-1": ["customer-a"]}, raises=exc)
    with (
        use_caller(_user("pm-1", ("customerProjectManager",))),
        pytest.raises(TmfApiError) as exc_info,
    ):
        order_scope.customer_scope_for_reads(provider=FakeProvider(conn))
    api_error = exc_info.value
    assert api_error.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert api_error.reason == "PolicyServiceUnavailable"
    assert api_error.code == "503"
    # Never returns a partial customer list and writes no audit row.
    assert not any(
        sql.startswith("INSERT INTO identity_audit_entry") for sql, _ in conn.executed
    )


def test_customer_scope_for_reads_failure_logs_once_with_correlation_and_no_keys(
    caplog: pytest.LogCaptureFixture,
) -> None:
    logger_name = "galaxy_common.order_scope"
    caplog.set_level(logging.WARNING, logger=logger_name)
    conn = DirectoryExecutor(raises=RuntimeError("directory read failed"))
    with (
        use_caller(_user("pm-1", ("customerProjectManager",))),
        use_correlation("corr-order-scope-1"),
        pytest.raises(TmfApiError),
    ):
        order_scope.customer_scope_for_reads(provider=FakeProvider(conn))

    records = [r for r in caplog.records if r.name == logger_name]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING
    # Correlation id carried on the record (CorrelationFilter/extra field).
    assert getattr(record, "correlation_id", None) == "corr-order-scope-1"
    # No customer keys or scope values leak into the log line.
    message = record.getMessage()
    assert "customer-" not in message
    assert "assignedCustomers" not in message
    assert "targetCustomers" not in message


# --------------------------------------------------------------------------
# order_read_item_authorize — containsAny mode (default)
# --------------------------------------------------------------------------


def test_item_authorize_contains_any_sorted_distinct_target_set() -> None:
    vp = _ScriptedPolicyClient([("ALLOW", None)])
    conn = DirectoryExecutor(customer_assignments={"pm-1": ["customer-a"]})
    with use_caller(_user("pm-1", ("customerProjectManager",))):
        order_scope.order_read_item_authorize(
            action="readProductOrderData",
            resource="ProductOrder",
            resource_id="po-1",
            target_customers=["b", "a", "a"],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    assert len(vp.calls) == 1
    call = vp.calls[0]
    assert call["action"] == {
        "actionType": "GalaxyIdentity::Action",
        "actionId": "readProductOrderData",
    }
    assert call["resource"] == {"entityType": "ProductOrder", "entityId": "po-1"}
    assert call["context"]["targetCustomers"] == {
        "set": [{"string": "a"}, {"string": "b"}]
    }
    # Item decisions never carry the singular targetCustomer key.
    assert "targetCustomer" not in call["context"]


def test_item_authorize_contains_any_empty_target_set_is_empty_cedar_set() -> None:
    vp = _ScriptedPolicyClient([("ALLOW", None)])
    conn = DirectoryExecutor(customer_assignments={"pm-1": ["customer-a"]})
    with use_caller(_user("pm-1", ("customerProjectManager",))):
        order_scope.order_read_item_authorize(
            action="readServiceOrderData",
            resource="ServiceOrder",
            resource_id="so-n",
            target_customers=[],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    assert len(vp.calls) == 1
    context = vp.calls[0]["context"]
    assert context["targetCustomers"] == {"set": []}
    assert "targetCustomer" not in context


def test_item_authorize_forwards_directory_provider() -> None:
    vp = _ScriptedPolicyClient([("ALLOW", None)])
    dir_conn = DirectoryExecutor(customer_assignments={"pm-1": ["customer-dir"]})
    component_conn = _NoIdentityExecutor()
    with use_caller(_user("pm-1", ("customerProjectManager",))):
        order_scope.order_read_item_authorize(
            action="readProductOrderData",
            resource="ProductOrder",
            resource_id="po-1",
            target_customers=["customer-dir"],
            vp_client=vp,
            provider=FakeProvider(component_conn),
            directory_provider=FakeProvider(dir_conn),
        )
    assert any("identity_customer_assignment" in sql for sql, _ in dir_conn.executed)
    assert component_conn.executed == []


def test_item_authorize_deny_raises_403_and_writes_denied_audit() -> None:
    vp = _ScriptedPolicyClient([("EXPLICIT_DENY", None)])
    conn = DirectoryExecutor(customer_assignments={"pm-1": ["customer-a"]})
    with (
        use_caller(_user("pm-1", ("customerProjectManager",))),
        pytest.raises(TmfApiError) as exc_info,
    ):
        order_scope.order_read_item_authorize(
            action="readProductOrderData",
            resource="ProductOrder",
            resource_id="po-b",
            target_customers=["customer-b"],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    despite = [
        params
        for sql, params in conn.executed
        if sql.startswith("INSERT INTO identity_audit_entry")
    ]
    assert len(despite) == 1
    assert despite[0] is not None
    assert despite[0][2] == "request.denied"
    assert despite[0][3] == "ProductOrder:po-b"


def test_item_authorize_vp_outage_raises_503() -> None:
    vp = _ScriptedPolicyClient([("", TimeoutError("VP timed out"))])
    conn = DirectoryExecutor(customer_assignments={"pm-1": ["customer-a"]})
    with (
        use_caller(_user("pm-1", ("customerProjectManager",))),
        pytest.raises(TmfApiError) as exc_info,
    ):
        order_scope.order_read_item_authorize(
            action="readProductOrderData",
            resource="ProductOrder",
            resource_id="po-a",
            target_customers=["customer-a"],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    exc = exc_info.value
    assert exc.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc.reason == "PolicyServiceUnavailable"
    assert len(vp.calls) == 1


# --------------------------------------------------------------------------
# order_read_item_authorize — _CONTAINS_ANY = False per-key fallback (TM-04)
# --------------------------------------------------------------------------


def _fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(order_scope, "_CONTAINS_ANY", False)


def test_fallback_first_allow_short_circuits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fallback(monkeypatch)
    vp = _ScriptedPolicyClient(
        [("EXPLICIT_DENY", None), ("ALLOW", None), ("ALLOW", None)]
    )
    conn = DirectoryExecutor(customer_assignments={"pm-1": ["customer-a"]})
    with use_caller(_user("pm-1", ("customerProjectManager",))):
        order_scope.order_read_item_authorize(
            action="readProductOrderData",
            resource="ProductOrder",
            resource_id="po-1",
            target_customers=["b", "a", "a"],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    # Sorted distinct keys: a then b; stops at the first ALLOW (b).
    assert len(vp.calls) == 2
    assert vp.calls[0]["context"]["targetCustomer"] == {"string": "a"}
    assert vp.calls[1]["context"]["targetCustomer"] == {"string": "b"}
    for call in vp.calls:
        assert "targetCustomers" not in call["context"]


def test_fallback_all_deny_raises_last_403(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fallback(monkeypatch)
    vp = _ScriptedPolicyClient([("EXPLICIT_DENY", None), ("IMPLICIT_DENY", None)])
    conn = DirectoryExecutor(customer_assignments={"pm-1": ["customer-a"]})
    with (
        use_caller(_user("pm-1", ("customerProjectManager",))),
        pytest.raises(TmfApiError) as exc_info,
    ):
        order_scope.order_read_item_authorize(
            action="readProductOrderData",
            resource="ProductOrder",
            resource_id="po-b",
            target_customers=["b", "a"],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    assert len(vp.calls) == 2
    assert [c["context"]["targetCustomer"] for c in vp.calls] == [
        {"string": "a"},
        {"string": "b"},
    ]
    denied_audits = [
        params
        for sql, params in conn.executed
        if sql.startswith("INSERT INTO identity_audit_entry")
    ]
    assert len(denied_audits) == 2


def test_fallback_first_key_503_propagates_immediately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fallback(monkeypatch)
    vp = _ScriptedPolicyClient([("", TimeoutError("VP down")), ("ALLOW", None)])
    conn = DirectoryExecutor(customer_assignments={"pm-1": ["customer-a"]})
    with (
        use_caller(_user("pm-1", ("customerProjectManager",))),
        pytest.raises(TmfApiError) as exc_info,
    ):
        order_scope.order_read_item_authorize(
            action="readProductOrderData",
            resource="ProductOrder",
            resource_id="po-1",
            target_customers=["a", "b"],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    exc = exc_info.value
    assert exc.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc.reason == "PolicyServiceUnavailable"
    assert len(vp.calls) == 1


def test_fallback_second_key_503_propagates_after_first_deny(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fallback(monkeypatch)
    vp = _ScriptedPolicyClient(
        [("EXPLICIT_DENY", None), ("", TimeoutError("VP down")), ("ALLOW", None)]
    )
    conn = DirectoryExecutor(customer_assignments={"pm-1": ["customer-a"]})
    with (
        use_caller(_user("pm-1", ("customerProjectManager",))),
        pytest.raises(TmfApiError) as exc_info,
    ):
        order_scope.order_read_item_authorize(
            action="readProductOrderData",
            resource="ProductOrder",
            resource_id="po-1",
            target_customers=["a", "b"],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert len(vp.calls) == 2


def test_fallback_empty_target_set_makes_one_no_target_call_and_denies_scoped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fallback(monkeypatch)
    vp = _ScriptedPolicyClient([("IMPLICIT_DENY", None)])
    conn = DirectoryExecutor(customer_assignments={"pm-1": ["customer-a"]})
    with (
        use_caller(_user("pm-1", ("customerProjectManager",))),
        pytest.raises(TmfApiError) as exc_info,
    ):
        order_scope.order_read_item_authorize(
            action="readProductOrderData",
            resource="ProductOrder",
            resource_id="po-n",
            target_customers=[],
            vp_client=vp,
            provider=FakeProvider(conn),
        )
    assert exc_info.value.kind is TmfErrorKind.AUTHORIZATION
    # Exactly one call, carrying neither targetCustomer nor targetCustomers —
    # no "" sentinel.
    assert len(vp.calls) == 1
    context = vp.calls[0]["context"]
    assert "targetCustomer" not in context
    assert "targetCustomers" not in context
    assert context.get("targetCustomer") is None


def test_fallback_empty_target_set_allows_unrestricted_and_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fallback(monkeypatch)
    for caller in (
        Caller(kind="user", subject="admin-1", roles=("admin",)),
        _client(),
    ):
        vp = _ScriptedPolicyClient([("ALLOW", None)])
        conn = DirectoryExecutor()
        with use_caller(caller):
            order_scope.order_read_item_authorize(
                action="readServiceOrderData",
                resource="ServiceOrder",
                resource_id="so-n",
                target_customers=[],
                vp_client=vp,
                provider=FakeProvider(conn),
            )
        assert len(vp.calls) == 1
        context = vp.calls[0]["context"]
        assert "targetCustomer" not in context
        assert "targetCustomers" not in context

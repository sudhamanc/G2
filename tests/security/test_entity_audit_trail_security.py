"""Security tests: the entity audit trail of add-entity-audit-trail (task
8.4) — the threat-model verification items V-1/V-2/V-3/V-5 and T-5 across
the three components, over the real routers via the contract WSGI harnesses.

- **V-2 deny-path disclosure:** 401 (missing token), 403 (policy deny) and
  503 (VP outage — fail closed, never open) disclose **zero entry content**
  on all three ``auditRecord`` collections.
- **V-5 / I-4 secret guard end-to-end:** a secret-shaped value in an audited
  field aborts the whole state-change transaction (``SecretLeakError``) —
  nothing at rest, no silent audit gap (product-ordering PATCH leg).
- **V-3 / TM-1 redaction at integration level:** ``contactEmail`` at any
  depth, both sides → ``[redacted]`` while address values stay visible (the
  demo requirement) — through the real writer into the fakedb.
- **T-5 actor attribution:** no code path feeds a caller-writable header or
  message attribute into ``actor_id``/``actor_type`` — a static AST sweep of
  every ``audit.write`` call site plus a behavioural leg (spoofed headers
  never change the recorded actor).

Run (from the repository root)::

    uv run pytest tests/security/test_entity_audit_trail_security.py -q
"""

from __future__ import annotations

import ast
import os
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

import orchestration_wsgi as orch
import product_ordering_wsgi as po
import project_management_wsgi as pm

PO_BASE = "/tmf-api/productOrderingManagement/v5"
PM_BASE = "/tmf-api/projectManagement/v5"
ORCH_BASE = "/tmf-api/processFlowManagement/v4"

MARKER = "deny-path-secret-marker"

_AWS_ENV_KEYS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")
for _k in _AWS_ENV_KEYS:
    if os.environ.get(_k) == "testing":
        os.environ.pop(_k, None)


@pytest.fixture(scope="module", autouse=True)
def _scoped_testing_credentials() -> Any:
    yield
    for _k in _AWS_ENV_KEYS:
        if os.environ.get(_k) == "testing":
            os.environ.pop(_k, None)


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> Any:
    """A moto-backed DynamoDB idempotency table for the product-ordering
    harness (the POST legs below carry the contract-required
    ``Idempotency-Key``; the module-private table name is isolated from the
    other suites')."""
    import boto3
    from moto import mock_aws

    with po.idempotency_table_env(), mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=po.IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


def _marker_row(
    *, entity_id: str, entity_type: str, action: str, recorded_at: str, **extra: Any
) -> dict[str, Any]:
    return {
        "id": f"audit-{entity_id}-{action}-{recorded_at}",
        "entity_type": entity_type,
        "entity_id": entity_id,
        "order_id": None,
        "action": action,
        "actor_id": "pm-1",
        "actor_type": "human",
        "correlation_id": "corr-sec",
        "old_values": {"field": MARKER},
        "new_values": {"field": f"{MARKER}-new"},
        "context": {},
        "recorded_at": recorded_at,
        **extra,
    }


# ---------------------------------------------------------------------------
# V-2 — deny-path disclosure: 401 / 403 / 503 disclose zero entry content
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "harness,base,table,row",
    [
        pytest.param(
            po,
            PO_BASE,
            "audit_record",
            _marker_row(
                entity_id="po-1001-item-2",
                entity_type="productOrderItem",
                action="update",
                recorded_at="2027-01-11T14:02:00+00:00",
            ),
            id="product-ordering",
        ),
        pytest.param(
            pm,
            PM_BASE,
            "project_audit_record",
            _marker_row(
                entity_id=str(pm.SITE_A1_ID),
                entity_type="projectSite",
                action="update",
                recorded_at="2027-01-11T14:02:00+00:00",
            ),
            id="project-management",
        ),
        pytest.param(
            orch,
            ORCH_BASE,
            "orchestration_audit_record",
            _marker_row(
                entity_id=orch.ITEM_ID,
                entity_type="planItem",
                action="retry",
                recorded_at="2027-01-11T14:02:00+00:00",
                order_id=orch.PRODUCT_ORDER_ID,
            ),
            id="orchestration",
        ),
    ],
)
def test_unauthenticated_request_discloses_no_entries(
    harness: Any, base: str, table: str, row: dict[str, Any]
) -> None:
    """V-2: a request without a valid access token answers a TMF 401 with no
    audit data disclosed."""
    harness.reset_harness()
    harness.dsql().seed(table, [row])
    with harness.caller_injection():
        result = harness.call(
            "GET", f"{base}/auditRecord", headers={"Authorization": None}
        )
    assert result.status == 401, result.body
    assert result.body["reason"] in ("MissingToken", "Unauthorized", "InvalidToken")
    assert MARKER not in str(result.body)


@pytest.mark.parametrize(
    "harness,base,table,row,entity",
    [
        pytest.param(
            po,
            PO_BASE,
            "audit_record",
            _marker_row(
                entity_id="po-1001-item-2",
                entity_type="productOrderItem",
                action="update",
                recorded_at="2027-01-11T14:02:00+00:00",
            ),
            "po-1001-item-2",
            id="product-ordering",
        ),
        pytest.param(
            pm,
            PM_BASE,
            "project_audit_record",
            _marker_row(
                entity_id=str(pm.SITE_A1_ID),
                entity_type="projectSite",
                action="update",
                recorded_at="2027-01-11T14:02:00+00:00",
            ),
            str(pm.SITE_A1_ID),
            id="project-management",
        ),
        pytest.param(
            orch,
            ORCH_BASE,
            "orchestration_audit_record",
            _marker_row(
                entity_id=orch.ITEM_ID,
                entity_type="planItem",
                action="retry",
                recorded_at="2027-01-11T14:02:00+00:00",
                order_id=orch.PRODUCT_ORDER_ID,
            ),
            orch.ITEM_ID,
            id="orchestration",
        ),
    ],
)
def test_denied_caller_is_refused_with_zero_entries(
    harness: Any, base: str, table: str, row: dict[str, Any], entity: str
) -> None:
    """V-2 / I-1: a caller without the read authorization answers a TMF 403
    with zero entries disclosed (the deny changes nothing). The query uses
    the SEEDED entity — the deny must fire on the authorization decision,
    whatever the entity resolves to."""
    harness.reset_harness()
    harness.dsql().seed(table, [row])
    harness.set_policy(decision="EXPLICIT_DENY")
    with harness.caller_injection():
        result = harness.call("GET", f"{base}/auditRecord?entityId={entity}")
    assert result.status == 403, result.body
    assert MARKER not in str(result.body)
    assert result.body["reason"] == "Forbidden"


@pytest.mark.parametrize(
    "harness,base,table,row,entity",
    [
        pytest.param(
            po,
            PO_BASE,
            "audit_record",
            _marker_row(
                entity_id="po-1001-item-2",
                entity_type="productOrderItem",
                action="update",
                recorded_at="2027-01-11T14:02:00+00:00",
            ),
            "po-1001-item-2",
            id="product-ordering",
        ),
        pytest.param(
            pm,
            PM_BASE,
            "project_audit_record",
            _marker_row(
                entity_id=str(pm.SITE_A1_ID),
                entity_type="projectSite",
                action="update",
                recorded_at="2027-01-11T14:02:00+00:00",
            ),
            str(pm.SITE_A1_ID),
            id="project-management",
        ),
        pytest.param(
            orch,
            ORCH_BASE,
            "orchestration_audit_record",
            _marker_row(
                entity_id=orch.ITEM_ID,
                entity_type="planItem",
                action="retry",
                recorded_at="2027-01-11T14:02:00+00:00",
                order_id=orch.PRODUCT_ORDER_ID,
            ),
            orch.ITEM_ID,
            id="orchestration",
        ),
    ],
)
def test_vp_outage_fails_closed_with_zero_entries(
    harness: Any, base: str, table: str, row: dict[str, Any], entity: str
) -> None:
    """V-2: a policy-service outage fails CLOSED — TMF 503, never open, zero
    entries disclosed. The query uses the seeded entity (the PM handler
    resolves the entity's customer before its per-item decision, so the
    outage leg needs a resolvable entity)."""
    harness.reset_harness()
    harness.dsql().seed(table, [row])
    harness.set_policy(raises=RuntimeError("vp outage"))
    with harness.caller_injection():
        result = harness.call("GET", f"{base}/auditRecord?entityId={entity}")
    assert result.status == 503, result.body
    assert MARKER not in str(result.body)


# ---------------------------------------------------------------------------
# V-5 / I-4 — the secret guard end-to-end (product-ordering PATCH leg)
# ---------------------------------------------------------------------------


def test_secret_shaped_value_in_an_audited_field_aborts_the_transaction() -> None:
    """I-4 / V-5: a secret-shaped value in an audited field (the order's
    ``description``) raises ``SecretLeakError`` inside the state-change
    transaction — the PATCH fails closed (contained 500), the description is
    NOT stored and NO audit row exists (no silent audit gap, nothing at
    rest)."""
    po.reset_harness()
    conn = po.dsql()
    with po.caller_injection():
        created = po.call(
            "POST",
            f"{PO_BASE}/productOrder",
            headers={"Idempotency-Key": "sec-1"},
            json_body={
                "@type": "ProductOrder",
                "category": "enterprise",
                "description": "initial",
                "externalId": [
                    {
                        "@type": "ExternalIdentifier",
                        "owner": "cpq-simulator",
                        "externalIdentifierType": "ProductOrder",
                        "id": "po-secret-1",
                    }
                ],
                "productOrderItem": [
                    {
                        "id": "item-1",
                        "action": "add",
                        "product": {
                            "@type": "Product",
                            "productSpecification": {
                                "id": po.ACTIVE_VERSION_ID,
                                "version": "1",
                                "@type": "ProductSpecificationRef",
                            },
                            "productCharacteristic": [
                                {
                                    "name": "bandwidthMbps",
                                    "valueType": "integer",
                                    "value": 100,
                                }
                            ],
                        },
                    }
                ],
            },
        )
        assert created.status == 201, created.body
        order_id = created.body["id"]
        # A secret-shaped value (the password=… shape) in the patchable
        # description field — the audit entry would carry it in new_values.
        patched = po.call(
            "PATCH",
            f"{PO_BASE}/productOrder/{order_id}",
            headers={"Content-Type": "application/merge-patch+json"},
            json_body={"description": "password=Sup3rSecret123"},
        )
    assert patched.status == 500, patched.body  # contained — never exception text
    assert "Sup3rSecret123" not in str(patched.body)
    # Nothing at rest: the stored description is unchanged, and the PATCH
    # produced NO audit entry (the create entries from the successful POST
    # above are the only rows — the failed PATCH left no partial trail).
    order = next(r for r in conn.tables.get("product_order", []) if r["id"] == order_id)
    assert order["description"] == "initial"
    updates = [
        r for r in conn.tables.get("audit_record", []) if r["action"] == "update"
    ]
    assert updates == []
    assert all(
        "Sup3rSecret123" not in str(r) for r in conn.tables.get("audit_record", [])
    )


# ---------------------------------------------------------------------------
# V-3 / TM-1 — redaction at integration level (writer → fakedb)
# ---------------------------------------------------------------------------


def test_contact_email_redacted_both_sides_address_visible() -> None:
    """TM-1 / V-3: ``contactEmail`` at any depth on both sides is stored as
    ``[redacted]`` while the address values stay visible (the demo
    requirement) — through the real component writer into the fakedb."""
    from product_ordering import audit as po_audit

    po.reset_harness()
    conn = po.dsql()
    po_audit.write(
        conn,
        entity_type="productOrder",
        entity_id="po-redact-1",
        action="update",
        actor=po_audit.actor_for(None),
        correlation_id="corr-redact",
        old_values={
            "contact": {"contactEmail": "old@example.com", "addressLine1": "1 Old St"},
            "quantity": 2,
        },
        new_values={
            "contact": {"contactEmail": "new@example.com", "addressLine1": "2 New St"},
            "quantity": 3,
        },
    )
    rows = conn.tables.get("audit_record", [])
    assert len(rows) == 1
    row = rows[0]
    assert row["old_values"]["contact"]["contactEmail"] == "[redacted]"
    assert row["new_values"]["contact"]["contactEmail"] == "[redacted]"
    # The real values appear nowhere in the stored row.
    assert "old@example.com" not in str(row)
    assert "new@example.com" not in str(row)
    # Addresses stay visible (the demo decision).
    assert row["old_values"]["contact"]["addressLine1"] == "1 Old St"
    assert row["new_values"]["contact"]["addressLine1"] == "2 New St"
    # Non-PII keys untouched.
    assert row["old_values"]["quantity"] == 2
    assert row["new_values"]["quantity"] == 3


# ---------------------------------------------------------------------------
# T-5 — actor attribution: never a caller-writable header
# ---------------------------------------------------------------------------

#: The actor expressions the write hooks may use (design D8 — the verified
#: principal, the component identity or the configured async intake system).
_ALLOWED_ACTOR_CALLS = frozenset(
    {"actor_for", "system_actor", "async_actor", "resolve_actor"}
)


class _ActorFlow:
    """Bounded dataflow for one source file: which ``actor`` expressions
    resolve to a verified-principal source.

    Resolves, in order: a direct call to an allowed helper; a local variable
    assigned from an allowed call (or from a local wrapper function whose own
    return resolves); a function PARAMETER whose every call site passes an
    allowed actor expression (fixed-point iteration, depth-bounded). Anything
    else — a header read, a message attribute, a literal — is an offender.
    """

    def __init__(self, tree: ast.AST) -> None:
        self.assigned: dict[str, bool] = {}
        self.wrappers: set[str] = set()
        self.param_ok: dict[tuple[str, str], bool] = {}
        self.funcs: dict[str, ast.FunctionDef] = {}
        # line -> the chain of enclosing function names, innermost first
        # (a closure captures its outer function's parameters).
        self.enclosing: dict[int, list[str]] = {}
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                self.funcs[node.name] = node
                for line in range(node.lineno, (node.end_lineno or node.lineno) + 1):
                    self.enclosing.setdefault(line, []).append(node.name)
        # Pass 1: local wrappers — functions whose return resolves directly.
        for name, fn in self.funcs.items():
            if self._return_resolves(fn, depth=0):
                self.wrappers.add(name)
        # Pass 2: assignments.
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                ok = self._call_ok(node.value, depth=0)
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self.assigned[target.id] = ok
        # Pass 3: parameters — a parameter is OK when EVERY call site of the
        # enclosing function passes an allowed actor expression. Fixed-point
        # iteration so a chain (_accept → _accept_core → hook) resolves.
        for _round in range(4):
            changed = False
            for name, fn in self.funcs.items():
                params = {a.arg for a in fn.args.args + fn.args.kwonlyargs}
                for param in params:
                    call_sites = [
                        node
                        for node in ast.walk(tree)
                        if isinstance(node, ast.Call) and _call_name(node.func) == name
                    ]
                    if not call_sites:
                        continue  # never called — cannot attribute anything
                    results = []
                    for call in call_sites:
                        # The argument expression evaluates in the CALLER's
                        # scope (the chain of functions containing the call
                        # site — a closure captures its outer's parameters).
                        chain = self.enclosing.get(call.lineno)
                        kw = next((k for k in call.keywords if k.arg == param), None)
                        if kw is None:
                            default = self._param_default(fn, param)
                            results.append(
                                default is not None
                                and self._expr_ok(default, chain=None, depth=1)
                            )
                        else:
                            results.append(
                                self._expr_ok(kw.value, chain=chain, depth=1)
                            )
                    ok = all(results)
                    if self.param_ok.get((name, param)) != ok:
                        self.param_ok[(name, param)] = ok
                        changed = True
            if not changed:
                break

    def _param_default(self, fn: ast.FunctionDef, param: str) -> ast.expr | None:
        defaults = list(fn.args.defaults) + [d for d in fn.args.kw_defaults if d]
        args = fn.args.args + fn.args.kwonlyargs
        for arg, default in zip(args[len(args) - len(defaults) :], defaults):
            if arg.arg == param:
                return default
        return None

    def _return_resolves(self, fn: ast.FunctionDef, depth: int) -> bool:
        for node in ast.walk(fn):
            if isinstance(node, ast.Return) and node.value is not None:
                return self._expr_ok(node.value, chain=[fn.name], depth=depth + 1)
        return False

    def _call_ok(self, call: ast.Call, depth: int) -> bool:
        name = _call_name(call.func)
        return bool(name in _ALLOWED_ACTOR_CALLS or name in self.wrappers)

    def _expr_ok(self, value: ast.expr, chain: list[str] | None, depth: int) -> bool:
        if depth > 3:
            return False
        if isinstance(value, ast.Call):
            return self._call_ok(value, depth=depth)
        if isinstance(value, ast.Name):
            if self.assigned.get(value.id):
                return True
            for fname in chain or []:
                if self.param_ok.get((fname, value.id)):
                    return True
            return False
        return False

    def actor_ok_at(self, node: ast.Call, actor_kw: ast.keyword) -> bool:
        chain = self.enclosing.get(node.lineno) or []
        return self._expr_ok(actor_kw.value, chain=chain, depth=0)


def test_no_audit_write_site_takes_its_actor_from_a_request_header() -> None:
    """T-5 (static): every ``audit.write`` call site in the three services
    resolves its ``actor`` from the verified-principal helpers (``actor_for``
    / ``system_actor`` / ``async_actor`` / ``resolve_actor``), a local
    variable or parameter that resolves to one, or a local wrapper whose own
    return resolves to one — never from a header, a message attribute or any
    other caller-writable source."""
    offenders: list[str] = []
    for service in ("product-ordering", "project-management", "orchestration"):
        pkg = ROOT / "services" / service / "src"
        for path in sorted(pkg.rglob("*.py")):
            tree = ast.parse(path.read_text())
            flow = _ActorFlow(tree)
            for node in ast.walk(tree):
                if not (
                    isinstance(node, ast.Call) and _call_name(node.func) == "write"
                ):
                    continue
                # Only the audit module's write helper (the module-level
                # writer is ``_writer.write``; the hooks call ``audit.write``).
                if not (
                    isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id in ("audit", "_writer")
                ):
                    continue
                actor_kw = next((kw for kw in node.keywords if kw.arg == "actor"), None)
                if actor_kw is None:
                    continue  # the writer's own write() takes an AuditEntry
                if flow.actor_ok_at(node, actor_kw):
                    continue
                if _optional_actor_ok(pkg, tree, node, actor_kw.value):
                    continue
                offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert offenders == [], (
        "audit.write call sites whose actor is not resolved from the "
        f"verified-principal helpers: {offenders}"
    )


def _optional_actor_ok(
    pkg: Path, tree: ast.AST, write: ast.Call, value: ast.expr
) -> bool:
    """Whether ``value`` is ``param if param is not None else <allowed call>``
    and every caller of the enclosing function, in any module of the service,
    either omits the parameter or passes an actor its own file resolves.

    ``rollup.apply_rollup`` is written this way: it is called from other
    modules, which the single-file flow cannot see.
    """
    if not isinstance(value, ast.Name):
        return False
    owner = next(
        fn
        for fn in ast.walk(tree)
        if isinstance(fn, ast.FunctionDef)
        and fn.lineno <= write.lineno <= (fn.end_lineno or fn.lineno)
    )
    source = next(
        (
            node.value
            for node in ast.walk(owner)
            if isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == value.id for t in node.targets)
        ),
        None,
    )
    if not (
        isinstance(source, ast.IfExp)
        and isinstance(source.body, ast.Name)
        and isinstance(source.orelse, ast.Call)
        and _call_name(source.orelse.func) in _ALLOWED_ACTOR_CALLS
    ):
        return False
    return _callers_pass_verified_actor(pkg, owner.name, source.body.id, set())


def _callers_pass_verified_actor(
    pkg: Path, function: str, param: str, seen: set[str]
) -> bool:
    if function in seen:
        return True
    seen.add(function)
    for path in sorted(pkg.rglob("*.py")):
        tree = ast.parse(path.read_text())
        flow = _ActorFlow(tree)
        for call in ast.walk(tree):
            if not (isinstance(call, ast.Call) and _call_name(call.func) == function):
                continue
            passed = next((kw for kw in call.keywords if kw.arg == param), None)
            if passed is None or flow.actor_ok_at(call, passed):
                continue
            # The caller may only forward its own optional parameter.
            chain = flow.enclosing.get(call.lineno) or []
            caller = flow.funcs[chain[-1]] if chain else None
            if not (
                caller is not None
                and isinstance(passed.value, ast.Name)
                and passed.value.id in {a.arg for a in caller.args.kwonlyargs}
                and _is_none(flow._param_default(caller, passed.value.id))
                and _callers_pass_verified_actor(
                    pkg, caller.name, passed.value.id, seen
                )
            ):
                return False
    return True


def _is_none(expr: ast.expr | None) -> bool:
    return isinstance(expr, ast.Constant) and expr.value is None


def _call_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def test_spoofed_actor_headers_never_change_the_recorded_actor() -> None:
    """T-5 (behavioural): a request carrying spoofed actor headers still
    attributes the audit entry to the VERIFIED caller."""
    po.reset_harness()
    conn = po.dsql()
    with po.caller_injection():
        created = po.call(
            "POST",
            f"{PO_BASE}/productOrder",
            headers={"Idempotency-Key": "sec-2"},
            json_body={
                "@type": "ProductOrder",
                "category": "enterprise",
                "externalId": [
                    {
                        "@type": "ExternalIdentifier",
                        "owner": "cpq-simulator",
                        "externalIdentifierType": "ProductOrder",
                        "id": "po-spoof-1",
                    }
                ],
                "productOrderItem": [
                    {
                        "id": "item-1",
                        "action": "add",
                        "product": {
                            "@type": "Product",
                            "productSpecification": {
                                "id": po.ACTIVE_VERSION_ID,
                                "version": "1",
                                "@type": "ProductSpecificationRef",
                            },
                            "productCharacteristic": [
                                {
                                    "name": "bandwidthMbps",
                                    "valueType": "integer",
                                    "value": 100,
                                }
                            ],
                        },
                    }
                ],
            },
        )
        assert created.status == 201, created.body
        order_id = created.body["id"]
        patched = po.call(
            "PATCH",
            f"{PO_BASE}/productOrder/{order_id}",
            headers={
                "Content-Type": "application/merge-patch+json",
                "X-Actor-Id": "hacker",
                "X-User-Id": "hacker",
                "X-Correlation-Actor": "hacker",
            },
            json_body={"category": "premium"},
        )
    assert patched.status == 200, patched.body
    updates = [
        r
        for r in conn.tables.get("audit_record", [])
        if r["action"] == "update" and r["entity_id"] == "po-spoof-1"
    ]
    assert len(updates) == 1
    # The verified caller (the harness injects ORDER_OPERATIONS_CALLER),
    # never the spoofed header value.
    assert updates[0]["actor_id"] == po.ORDER_OPERATIONS_CALLER.subject
    assert updates[0]["actor_type"] == "human"
    assert "hacker" not in str(updates[0])

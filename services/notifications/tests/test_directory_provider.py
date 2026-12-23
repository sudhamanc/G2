"""Directory-provider routing tests (board m-2674; ADR-0034).

The notifications component owns a **dedicated** DSQL cluster that does not
host the identity-access directory tables. The Cedar path must therefore
resolve ``assignedCustomers`` (and write the deny/503 audit entry) through the
**directory provider** — the shared Foundation cluster stand-in — and never via
a direct ``identity_customer_assignment`` query on the dedicated cluster (the
m-2674 ``UndefinedTable`` 500 defect).

These tests prove, through the real handler path:

1. the rules and ops Cedar decisions resolve ``assignedCustomers`` from the
   directory provider (the VP context carries the directory's rows; the
   dedicated cluster sees **no** identity query);
2. a denied request lands its ``identity_audit_entry`` row on the directory
   cluster (one audit trail on the shared cluster), never on the dedicated one;
3. the ``deps.get_directory_provider()`` seam builds from the
   ``GALAXY_DIRECTORY_DSQL_*`` env and fails loudly (``RuntimeError`` naming
   the variable) when the host is missing — never a silent fallback.
"""

from __future__ import annotations

from typing import Any

import pytest
from fakedb import FakeDSQL
from galaxy_common.db import DsqlConnectionProvider
from galaxy_common.testing import make_api_event
from testkit import ADMIN, OPS, FakePolicyClient

from notifications import deps, ops, rules
from notifications.config import BASE_PATH

CREATE_PATH = f"{BASE_PATH}/notificationRule"
DELIVERY_PATH = f"{BASE_PATH}/notificationDelivery"

_VALID_CREATE = {
    "name": "jeopardy-project-pm",
    "category": "jeopardy",
    "triggerKind": "event",
    "eventTypes": ["PlanJeopardyRaisedEvent"],
    "channels": ["in-app"],
    "recipientSpecifiers": [{"kind": "projectPm"}],
    "severity": "warning",
    "inAppTitleTemplate": "Jeopardy on order {{order.id}}",
    "inAppBodyTemplate": "A plan item of order {{order.id}} is in jeopardy.",
    "emailSubjectTemplate": "Jeopardy on order {{order.id}}",
    "emailBodyTemplate": "Order {{order.id}}: a plan item is in jeopardy.",
    "enabled": True,
}


def _seed_directory_assignment(directory_db: FakeDSQL, user_id: str) -> None:
    """Seed the shared-cluster directory with one assignment for ``user_id``."""
    directory_db.seed(
        "identity_customer_assignment",
        [{"user_id": user_id, "customer_key": "customer-dir"}],
    )


# --------------------------------------------------------------------------
# The Cedar path resolves assignedCustomers via the directory provider
# --------------------------------------------------------------------------


def test_rules_cedar_path_resolves_assigned_customers_via_directory_provider(
    fake_db: FakeDSQL,
    directory_db: FakeDSQL,
    as_caller: Any,
    vp: Any,
    idempotency: str,
) -> None:
    """The rules Cedar decision reads the caller's assignments from the
    directory provider — the dedicated cluster's fake sees NO identity query
    (the m-2674 defect: it does not host the directory tables)."""
    _seed_directory_assignment(directory_db, ADMIN.subject)
    as_caller(ADMIN)

    response = rules.create_notification_rule_handler(
        make_api_event(
            method="POST",
            path=CREATE_PATH,
            headers={
                "Idempotency-Key": "key-dir-1",
                "Content-Type": "application/json",
            },
            body=_VALID_CREATE,
        ),
        None,
    )

    assert response["statusCode"] == 201
    # The VP context carries the DIRECTORY's assignment for the caller.
    context = vp.calls[0]["context"]
    assert context["assignedCustomers"] == {"set": [{"string": "customer-dir"}]}
    # The directory cluster served the assignment read…
    assert directory_db.sql_for("identity_customer_assignment")
    # …and the dedicated cluster was NEVER queried for the directory table.
    assert fake_db.sql_for("identity_customer_assignment") == []


def test_ops_cedar_path_resolves_assigned_customers_via_directory_provider(
    fake_db: FakeDSQL,
    directory_db: FakeDSQL,
    as_caller: Any,
    vp: Any,
) -> None:
    """Same routing proof for the ops Cedar decision (the delivery list)."""
    _seed_directory_assignment(directory_db, OPS.subject)
    as_caller(OPS)

    response = ops.list_notification_delivery_handler(
        make_api_event(method="GET", path=DELIVERY_PATH), None
    )

    assert response["statusCode"] == 200
    context = vp.calls[0]["context"]
    assert context["assignedCustomers"] == {"set": [{"string": "customer-dir"}]}
    assert directory_db.sql_for("identity_customer_assignment")
    assert fake_db.sql_for("identity_customer_assignment") == []


def test_denied_request_audits_on_the_directory_cluster(
    fake_db: FakeDSQL,
    directory_db: FakeDSQL,
    as_caller: Any,
    vp: Any,
) -> None:
    """TM-05 + ADR-0034: a denied request lands its ``identity_audit_entry``
    row on the shared (directory) cluster — the platform keeps ONE audit
    trail — and the dedicated cluster sees no identity write."""
    deps.set_vp_client(FakePolicyClient(decision="EXPLICIT_DENY"))
    as_caller(OPS)

    response = ops.list_notification_delivery_handler(
        make_api_event(method="GET", path=DELIVERY_PATH), None
    )

    assert response["statusCode"] == 403
    audits = directory_db.sql_for("identity_audit_entry")
    assert len(audits) == 1
    params = audits[0][1]
    assert params is not None
    # (actor, actor_kind, action, target, outcome, correlation_id)
    assert params[0] == OPS.subject
    assert params[4] == "denied"
    assert fake_db.sql_for("identity_audit_entry") == []


# --------------------------------------------------------------------------
# The deps seam: env-built in production, loud failure when the host is missing
# --------------------------------------------------------------------------


def test_get_directory_provider_raises_when_host_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing ``GALAXY_DIRECTORY_DSQL_HOST`` fails loudly with a clear
    RuntimeError naming the variable — never a silent fallback to the
    dedicated cluster (which would reproduce the UndefinedTable defect)."""
    deps.set_directory_provider(None)
    monkeypatch.delenv("GALAXY_DIRECTORY_DSQL_HOST", raising=False)
    with pytest.raises(RuntimeError, match="GALAXY_DIRECTORY_DSQL_HOST"):
        deps.get_directory_provider()


def test_get_directory_provider_builds_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the env set, the seam builds the directory provider from
    ``GALAXY_DIRECTORY_DSQL_*`` (the ICA-12 shared-cluster posture)."""
    deps.set_directory_provider(None)
    monkeypatch.setenv("GALAXY_DIRECTORY_DSQL_HOST", "foundation.cluster.amazonaws.com")
    monkeypatch.setenv("GALAXY_DIRECTORY_DSQL_REGION", "us-east-2")
    monkeypatch.setenv("GALAXY_DIRECTORY_DSQL_USER", "admin")
    provider = deps.get_directory_provider()
    assert isinstance(provider, DsqlConnectionProvider)
    assert provider.cache_key == (
        "foundation.cluster.amazonaws.com",
        "us-east-2",
        "admin",
    )


def test_get_directory_provider_prefers_the_injected_seam(
    directory_db: FakeDSQL,
) -> None:
    """The injected fake wins over the env (the test seam pattern)."""
    provider = deps.get_directory_provider()
    assert provider.connect() is directory_db

"""Unit tests for the portal-events AppSync Lambda authorizer
(add-pm-assignment-and-checklists task 11.5; design › UI › Live updates ›
Subscription-side authentication; threat-model TM-1/S13).

No AWS and no network: an in-memory JWKS (real RSA keys) drives the real
``galaxy_common.auth.authenticate`` path (RS256, issuer, expiry, token_use,
audience) and an in-memory DSQL executor drives the real
``galaxy_common.directory`` decision-time reads. The tests prove the task's
verify clauses:

- a missing, expired or tampered token is refused (no anonymous subscribe);
- a shared events API key presented instead of a JWT is refused;
- on ``/users/{userId}/*`` a token whose ``sub`` differs from the path userId
  is refused (cross-user leak closed), including for an admin;
- the owner's own channel passes;
- on ``/projects/{projectId}`` the subscriber's effective-customer coverage of
  the project's customer is enforced through the shared
  ``galaxy_common.directory`` resolution (direct assignments ∪ group-covered
  customers, plus for a ``programManager`` the union of the supervised PMs'
  effective coverage); a group member is allowed, a removed member is denied
  on the next decision, an uncovered customer, a missing project or a project
  with no customer is refused; ``admin`` passes;
- anything else (other channel families, wildcards, publish, unknown
  operations) is refused by default;
- a directory failure fails closed; the project and coverage reads are
  parameterized; the response carries no reason and no token/API key is ever
  logged.
"""

from __future__ import annotations

import base64
import logging
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from galaxy_common.auth import get_resolver, reset_jwks_resolvers
from jwt.exceptions import PyJWKClientError

from galaxy_portal_events_authorizer.handler import lambda_handler, set_provider

ISSUER = "https://cognito-idp.us-east-2.amazonaws.com/us-east-2_test"
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
KID = "portal-events-key-1"
WEB_CLIENT_ID = "web-client-id-1"
API_KEY = "da2-test-sentinel"  # non-secret fixture sentinel, not a JWT
PROJECT_ID = "11111111-1111-4111-8111-111111111111"
MISSING_PROJECT_ID = "22222222-2222-4222-8222-222222222222"
PROJECT_B_ID = "33333333-3333-4333-8333-333333333333"
PROJECT_C_ID = "44444444-4444-4444-8444-444444444444"


def _b64url_int(value: int) -> str:
    byte_length = max(1, (value.bit_length() + 7) // 8)
    return (
        base64.urlsafe_b64encode(value.to_bytes(byte_length, "big"))
        .rstrip(b"=")
        .decode()
    )


@dataclass(frozen=True)
class Keys:
    private_pem: str
    public_pem: str
    other_private_pem: str


def _generate_key() -> tuple[str, str]:
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = (
        private.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    return private_pem, public_pem


@pytest.fixture(scope="module")
def keys() -> Keys:
    private_pem, public_pem = _generate_key()
    other_private_pem, _other_public = _generate_key()
    return Keys(
        private_pem=private_pem,
        public_pem=public_pem,
        other_private_pem=other_private_pem,
    )


class _FakeJwksClient:
    """Mimics PyJWKClient: serves one public key for the pinned kid."""

    def __init__(self, public_pem: str) -> None:
        self._public_pem = public_pem

    def get_signing_key_from_jwt(self, token: str) -> Any:
        header = jwt.get_unverified_header(token)
        if header.get("kid") != KID:
            raise PyJWKClientError("no signing key for kid")
        return SimpleNamespace(key=self._public_pem)


class FakeResult:
    """Stand-in for a psycopg cursor (fetchall only)."""

    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


class FakeConnection:
    """In-memory DSQL executor answering the authorizer's parameterized reads.

    Records every ``(sql, params)`` so tests can assert parameterization and
    the absence of writes. ``fail=True`` simulates a directory outage.
    """

    def __init__(
        self,
        *,
        customer_assignments: dict[str, list[str]] | None = None,
        group_memberships: dict[str, list[str]] | None = None,
        group_covered_customers: dict[str, list[str]] | None = None,
        program_assignments: dict[str, list[str]] | None = None,
        project_customers: dict[str, str | None] | None = None,
        fail: bool = False,
    ) -> None:
        self.customer_assignments = customer_assignments or {}
        self.group_memberships = group_memberships or {}
        self.group_covered_customers = group_covered_customers or {}
        self.program_assignments = program_assignments or {}
        self.project_customers = project_customers or {}
        self.fail = fail
        self.executed: list[tuple[str, tuple[Any, ...] | None]] = []

    def _group_covered(self, user_id: str) -> list[str]:
        out: list[str] = []
        for group_id in self.group_memberships.get(user_id, []):
            out.extend(self.group_covered_customers.get(group_id, []))
        return out

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> FakeResult:
        bound = tuple(params) if params is not None else ()
        self.executed.append((sql, bound))
        if self.fail:
            raise RuntimeError("directory unavailable")
        flat = " ".join(sql.split())
        # Shared effective coverage: direct assignments UNION ALL group-covered
        # customers (galaxy_common.directory._EFFECTIVE_COVERAGE_QUERY).
        if flat.startswith(
            "SELECT customer_key FROM identity_customer_assignment "
            "WHERE user_id = %s UNION ALL"
        ):
            user_id = str(bound[0])
            keys = [
                *self.customer_assignments.get(user_id, []),
                *self._group_covered(user_id),
            ]
            return FakeResult([(customer,) for customer in keys])
        # Shared effective coverage for a set of users (PGM supervised union).
        if flat.startswith(
            "SELECT customer_key FROM identity_customer_assignment "
            "WHERE user_id = ANY(%s) UNION ALL"
        ):
            out: list[str] = []
            for user_id in bound[0]:
                out.extend(self.customer_assignments.get(str(user_id), []))
            for user_id in bound[1]:
                out.extend(self._group_covered(str(user_id)))
            return FakeResult([(customer,) for customer in out])
        if flat.startswith(
            "SELECT project_manager_user_id FROM identity_program_assignment "
            "WHERE program_manager_user_id = %s"
        ):
            pms = self.program_assignments.get(str(bound[0]), [])
            return FakeResult([(pm,) for pm in pms])
        if flat.startswith(
            "SELECT customer_external_id FROM project_customer_project WHERE id = %s"
        ):
            if str(bound[0]) in self.project_customers:
                return FakeResult([(self.project_customers[str(bound[0])],)])
            return FakeResult([])
        return FakeResult([])

    @contextmanager
    def transaction(self) -> Iterator[None]:
        yield


class FakeProvider:
    """ConnectionProvider returning one fixed FakeConnection."""

    def __init__(self, connection: FakeConnection) -> None:
        self.connection = connection
        self.connect_count = 0

    def connect(self) -> FakeConnection:
        self.connect_count += 1
        return self.connection


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GALAXY_AUTH_ISSUER", ISSUER)
    monkeypatch.setenv("GALAXY_AUTH_JWKS_URL", JWKS_URL)
    monkeypatch.setenv("GALAXY_AUTH_AUDIENCE", WEB_CLIENT_ID)
    monkeypatch.delenv("GALAXY_DIRECTORY_DSQL_HOST", raising=False)


@pytest.fixture(autouse=True)
def _fake_jwks(keys: Keys) -> Iterator[None]:
    reset_jwks_resolvers()
    get_resolver(JWKS_URL, client_factory=lambda _url: _FakeJwksClient(keys.public_pem))
    yield
    reset_jwks_resolvers()


@pytest.fixture(autouse=True)
def _reset_provider() -> Iterator[None]:
    yield
    set_provider(None)


@pytest.fixture
def provider() -> Iterator[FakeProvider]:
    """The default directory mirror: pm-1 covers c-1; pm-2 covers c-2/c-3;
    pgm-1 supervises pm-1 (c-1) and pm-2; pgm-2 supervises pm-2 only;
    project PROJECT_ID belongs to customer c-1."""
    connection = FakeConnection(
        customer_assignments={
            "pm-1": ["c-1"],
            "pm-2": ["c-2", "c-3"],
        },
        program_assignments={
            "pgm-1": ["pm-1", "pm-2"],
            "pgm-2": ["pm-2"],
        },
        project_customers={PROJECT_ID: "c-1"},
    )
    fake = FakeProvider(connection)
    set_provider(fake)
    yield fake


@pytest.fixture
def group_provider() -> Iterator[FakeProvider]:
    """The group-coverage mirror: no direct assignments. pm-2 is a member of
    g-1 (covers c-2); pm-4 is a member of g-1 (c-2) and g-2 (c-3); pm-1
    administers g-1 but is not a member; pgm-1 supervises pm-2. PROJECT_B_ID
    belongs to c-2, PROJECT_C_ID to c-3 and PROJECT_ID to c-1."""
    connection = FakeConnection(
        customer_assignments={},
        group_memberships={
            "pm-2": ["g-1"],
            "pm-4": ["g-1", "g-2"],
        },
        group_covered_customers={
            "g-1": ["c-2"],
            "g-2": ["c-3"],
        },
        program_assignments={"pgm-1": ["pm-2"]},
        project_customers={
            PROJECT_B_ID: "c-2",
            PROJECT_C_ID: "c-3",
            PROJECT_ID: "c-1",
        },
    )
    fake = FakeProvider(connection)
    set_provider(fake)
    yield fake


def user_claims(
    sub: str, groups: Sequence[str] = (), *, exp_offset: int = 3600
) -> dict[str, Any]:
    now = int(time.time())
    return {
        "sub": sub,
        "client_id": WEB_CLIENT_ID,
        "iss": ISSUER,
        "iat": now,
        "exp": now + exp_offset,
        "token_use": "access",
        "cognito:groups": list(groups),
        "email": f"{sub}@example.com",
    }


def sign(claims: dict[str, Any], keys: Keys, *, private_pem: str | None = None) -> str:
    return jwt.encode(
        claims,
        private_pem if private_pem is not None else keys.private_pem,
        algorithm="RS256",
        headers={"kid": KID},
    )


def authorizer_event(
    token: str | None = None,
    *,
    operation: str = "EVENT_CONNECT",
    channel: str | None = None,
    namespace: str | None = None,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "requestContext": {
            "apiId": "api-123",
            "accountId": "123456789012",
            "requestId": "req-1",
            "operation": operation,
            "channelNamespaceName": namespace,
            "channel": channel,
        },
        "requestHeaders": {},
    }
    if token is not None:
        event["authorizationToken"] = token
    return event


def assert_denied(result: dict[str, Any]) -> None:
    # Fail closed with no reason/oracle and decision-time re-evaluation.
    assert result == {"isAuthorized": False, "ttlOverride": 0}


def assert_allowed(result: dict[str, Any]) -> None:
    # Decision-time re-evaluation: no authorizer result caching.
    assert result == {"isAuthorized": True, "ttlOverride": 0}


# --------------------------------------------------------------------------
# Connection authentication (TM-1)
# --------------------------------------------------------------------------


def test_event_connect_accepts_valid_user_jwt(keys: Keys) -> None:
    token = sign(user_claims("u-1"), keys)
    result = lambda_handler(authorizer_event(token), None)
    assert_allowed(result)


def test_event_connect_refuses_missing_token(keys: Keys) -> None:
    assert_denied(lambda_handler(authorizer_event(None), None))
    assert_denied(lambda_handler(authorizer_event(""), None))


def test_event_connect_refuses_expired_token(keys: Keys) -> None:
    token = sign(user_claims("u-1", exp_offset=-3600), keys)
    assert_denied(lambda_handler(authorizer_event(token), None))


def test_event_connect_refuses_tampered_token(keys: Keys) -> None:
    token = sign(user_claims("u-1"), keys, private_pem=keys.other_private_pem)
    assert_denied(lambda_handler(authorizer_event(token), None))


def test_event_connect_refuses_id_token(keys: Keys) -> None:
    claims = user_claims("u-1")
    claims["token_use"] = "id"
    token = sign(claims, keys)
    assert_denied(lambda_handler(authorizer_event(token), None))


def test_event_connect_refuses_events_api_key_instead_of_jwt(keys: Keys) -> None:
    assert_denied(lambda_handler(authorizer_event(API_KEY), None))


def test_client_kind_token_is_refused_for_subscriptions(keys: Keys) -> None:
    # A token whose sub == client_id (the deterministic client rule) is not a
    # browser subscription principal, even with a matching audience.
    claims = user_claims(WEB_CLIENT_ID)
    claims["client_id"] = WEB_CLIENT_ID
    token = sign(claims, keys)
    assert_denied(lambda_handler(authorizer_event(token), None))


# --------------------------------------------------------------------------
# Per-user channels: token sub == path userId
# --------------------------------------------------------------------------


def test_own_followups_channel_passes_without_directory_read(
    keys: Keys, provider: FakeProvider
) -> None:
    token = sign(user_claims("u-1"), keys)
    result = lambda_handler(
        authorizer_event(
            token,
            operation="EVENT_SUBSCRIBE",
            channel="/users/u-1/followups",
            namespace="users",
        ),
        None,
    )
    assert_allowed(result)
    assert provider.connect_count == 0


def test_own_notifications_channel_passes(keys: Keys) -> None:
    token = sign(user_claims("u-1"), keys)
    result = lambda_handler(
        authorizer_event(
            token,
            operation="EVENT_SUBSCRIBE",
            channel="/users/u-1/notifications",
            namespace="users",
        ),
        None,
    )
    assert_allowed(result)


def test_cross_user_subscription_is_refused(keys: Keys) -> None:
    token = sign(user_claims("u-1", ("customerProjectManager",)), keys)
    result = lambda_handler(
        authorizer_event(
            token,
            operation="EVENT_SUBSCRIBE",
            channel="/users/u-2/followups",
            namespace="users",
        ),
        None,
    )
    assert_denied(result)


def test_cross_user_subscription_is_refused_for_admin(keys: Keys) -> None:
    token = sign(user_claims("admin-1", ("admin",)), keys)
    result = lambda_handler(
        authorizer_event(
            token,
            operation="EVENT_SUBSCRIBE",
            channel="/users/u-2/followups",
            namespace="users",
        ),
        None,
    )
    assert_denied(result)


def test_wildcard_across_users_is_refused(keys: Keys) -> None:
    token = sign(user_claims("u-1"), keys)
    result = lambda_handler(
        authorizer_event(
            token,
            operation="EVENT_SUBSCRIBE",
            channel="/users/*/followups",
            namespace="users",
        ),
        None,
    )
    assert_denied(result)


def test_unrelated_channel_is_refused(keys: Keys) -> None:
    token = sign(user_claims("u-1"), keys)
    assert_denied(
        lambda_handler(
            authorizer_event(
                token, operation="EVENT_SUBSCRIBE", channel="/secrets/all"
            ),
            None,
        )
    )
    assert_denied(
        lambda_handler(
            authorizer_event(token, operation="EVENT_SUBSCRIBE", channel="/users/u-1"),
            None,
        )
    )


# --------------------------------------------------------------------------
# Per-project channel: assigned-customer coverage (PGM union, admin pass)
# --------------------------------------------------------------------------


def test_project_subscription_allowed_for_covering_pm(
    keys: Keys, provider: FakeProvider
) -> None:
    token = sign(user_claims("pm-1", ("customerProjectManager",)), keys)
    result = lambda_handler(
        authorizer_event(
            token,
            operation="EVENT_SUBSCRIBE",
            channel=f"/projects/{PROJECT_ID}",
            namespace="projects",
        ),
        None,
    )
    assert_allowed(result)
    # Non-PGM: zero supervision queries (backward-compatible role guard).
    assert not any(
        "identity_program_assignment" in sql for sql, _ in provider.connection.executed
    )


def test_project_subscription_refused_for_uncovered_customer(
    keys: Keys, provider: FakeProvider
) -> None:
    token = sign(user_claims("pm-2", ("customerProjectManager",)), keys)
    result = lambda_handler(
        authorizer_event(
            token,
            operation="EVENT_SUBSCRIBE",
            channel=f"/projects/{PROJECT_ID}",
            namespace="projects",
        ),
        None,
    )
    assert_denied(result)


def test_project_subscription_refused_when_project_missing(
    keys: Keys, provider: FakeProvider
) -> None:
    token = sign(user_claims("pm-1", ("customerProjectManager",)), keys)
    result = lambda_handler(
        authorizer_event(
            token,
            operation="EVENT_SUBSCRIBE",
            channel=f"/projects/{MISSING_PROJECT_ID}",
            namespace="projects",
        ),
        None,
    )
    assert_denied(result)


def test_project_subscription_refused_when_project_has_no_customer(
    keys: Keys,
) -> None:
    connection = FakeConnection(project_customers={PROJECT_ID: None})
    set_provider(FakeProvider(connection))
    token = sign(user_claims("pm-1", ("customerProjectManager",)), keys)
    result = lambda_handler(
        authorizer_event(
            token,
            operation="EVENT_SUBSCRIBE",
            channel=f"/projects/{PROJECT_ID}",
            namespace="projects",
        ),
        None,
    )
    assert_denied(result)


def test_project_subscription_pgm_union_allows_supervised_customer(
    keys: Keys, provider: FakeProvider
) -> None:
    # pgm-1 has no own customer assignments; pm-1 (supervised) covers c-1.
    token = sign(user_claims("pgm-1", ("programManager",)), keys)
    result = lambda_handler(
        authorizer_event(
            token,
            operation="EVENT_SUBSCRIBE",
            channel=f"/projects/{PROJECT_ID}",
            namespace="projects",
        ),
        None,
    )
    assert_allowed(result)
    assert any(
        "identity_program_assignment" in sql for sql, _ in provider.connection.executed
    )


def test_project_subscription_pgm_outside_supervised_union_is_refused(
    keys: Keys, provider: FakeProvider
) -> None:
    # pgm-2 supervises only pm-2 (c-2/c-3); the project's customer is c-1.
    token = sign(user_claims("pgm-2", ("programManager",)), keys)
    result = lambda_handler(
        authorizer_event(
            token,
            operation="EVENT_SUBSCRIBE",
            channel=f"/projects/{PROJECT_ID}",
            namespace="projects",
        ),
        None,
    )
    assert_denied(result)


def test_project_subscription_admin_passes(keys: Keys, provider: FakeProvider) -> None:
    token = sign(user_claims("admin-1", ("admin",)), keys)
    result = lambda_handler(
        authorizer_event(
            token,
            operation="EVENT_SUBSCRIBE",
            channel=f"/projects/{PROJECT_ID}",
            namespace="projects",
        ),
        None,
    )
    assert_allowed(result)


def test_project_subscription_internal_readonly_without_coverage_is_refused(
    keys: Keys, provider: FakeProvider
) -> None:
    # Only admin passes unconditionally (pinned design); read-only without
    # assigned-customer coverage is refused on the live channel.
    token = sign(user_claims("ro-1", ("internalReadOnly",)), keys)
    result = lambda_handler(
        authorizer_event(
            token,
            operation="EVENT_SUBSCRIBE",
            channel=f"/projects/{PROJECT_ID}",
            namespace="projects",
        ),
        None,
    )
    assert_denied(result)


def test_project_wildcard_is_refused_for_admin(keys: Keys) -> None:
    token = sign(user_claims("admin-1", ("admin",)), keys)
    result = lambda_handler(
        authorizer_event(
            token,
            operation="EVENT_SUBSCRIBE",
            channel="/projects/*",
            namespace="projects",
        ),
        None,
    )
    assert_denied(result)


# --------------------------------------------------------------------------
# Per-project channel: shared effective coverage (direct ∪ group; PGM union)
# --------------------------------------------------------------------------


def _subscribe(token: str, channel: str) -> dict[str, Any]:
    return lambda_handler(
        authorizer_event(
            token,
            operation="EVENT_SUBSCRIBE",
            channel=channel,
            namespace="projects",
        ),
        None,
    )


def test_project_subscription_group_member_is_allowed(
    keys: Keys, group_provider: FakeProvider
) -> None:
    # pm-2 has no direct assignment; member of g-1 covering c-2 (PROJECT_B_ID).
    token = sign(user_claims("pm-2", ("customerProjectManager",)), keys)
    assert_allowed(_subscribe(token, f"/projects/{PROJECT_B_ID}"))


def test_project_subscription_group_member_without_membership_is_denied(
    keys: Keys, group_provider: FakeProvider
) -> None:
    # pm-3 has no direct assignment and no group membership.
    token = sign(user_claims("pm-3", ("customerProjectManager",)), keys)
    assert_denied(_subscribe(token, f"/projects/{PROJECT_B_ID}"))


def test_project_subscription_removed_group_member_is_denied_on_next_decision(
    keys: Keys, group_provider: FakeProvider
) -> None:
    token = sign(user_claims("pm-2", ("customerProjectManager",)), keys)
    assert_allowed(_subscribe(token, f"/projects/{PROJECT_B_ID}"))
    # Membership removed: the next decision revokes the group's coverage (no
    # cache; ttlOverride is 0 on every allow and deny).
    group_provider.connection.group_memberships["pm-2"].remove("g-1")
    assert_denied(_subscribe(token, f"/projects/{PROJECT_B_ID}"))


def test_project_subscription_group_member_covers_only_the_groups_customers(
    keys: Keys, group_provider: FakeProvider
) -> None:
    # g-1 covers c-2 only; PROJECT_ID (customer c-1) stays refused.
    token = sign(user_claims("pm-2", ("customerProjectManager",)), keys)
    assert_allowed(_subscribe(token, f"/projects/{PROJECT_B_ID}"))
    assert_denied(_subscribe(token, f"/projects/{PROJECT_ID}"))


def test_project_subscription_member_of_two_groups_covers_the_union(
    keys: Keys, group_provider: FakeProvider
) -> None:
    token = sign(user_claims("pm-4", ("customerProjectManager",)), keys)
    assert_allowed(_subscribe(token, f"/projects/{PROJECT_B_ID}"))
    assert_allowed(_subscribe(token, f"/projects/{PROJECT_C_ID}"))


def test_project_subscription_group_admin_without_membership_is_denied(
    keys: Keys, group_provider: FakeProvider
) -> None:
    # pm-1 administers g-1 (covering c-2) but is not a member: no coverage,
    # and the admin designation table is never consulted.
    token = sign(user_claims("pm-1", ("customerProjectManager",)), keys)
    assert_denied(_subscribe(token, f"/projects/{PROJECT_B_ID}"))
    assert not any(
        "identity_user_group_admin" in sql
        for sql, _ in group_provider.connection.executed
    )


def test_project_subscription_pgm_union_includes_group_covered_member(
    keys: Keys, group_provider: FakeProvider
) -> None:
    # pgm-1 has no direct assignment; supervises pm-2 whose g-1 covers c-2.
    token = sign(user_claims("pgm-1", ("programManager",)), keys)
    assert_allowed(_subscribe(token, f"/projects/{PROJECT_B_ID}"))
    any_calls = [
        (sql, params)
        for sql, params in group_provider.connection.executed
        if "ANY(%s)" in sql
    ]
    assert len(any_calls) == 1
    union_sql, union_params = any_calls[0]
    assert "UNION ALL" in " ".join(union_sql.split())
    assert union_params == (["pm-2"], ["pm-2"])


def test_project_subscription_admin_still_passes_with_group_tables(
    keys: Keys, group_provider: FakeProvider
) -> None:
    token = sign(user_claims("admin-1", ("admin",)), keys)
    assert_allowed(_subscribe(token, f"/projects/{PROJECT_B_ID}"))
    assert group_provider.connect_count == 0


def test_project_subscription_group_coverage_uses_shared_resolution(
    keys: Keys, group_provider: FakeProvider
) -> None:
    token = sign(user_claims("pm-2", ("customerProjectManager",)), keys)
    assert_allowed(_subscribe(token, f"/projects/{PROJECT_B_ID}"))
    coverage_reads = [
        (sql, params)
        for sql, params in group_provider.connection.executed
        if "identity_customer_assignment" in sql
    ]
    assert len(coverage_reads) == 1
    sql, params = coverage_reads[0]
    flat = " ".join(sql.split())
    assert "UNION ALL" in flat
    assert "identity_user_group_member" in flat
    assert "identity_user_group_customer" in flat
    assert "pm-2" not in sql
    assert params == ("pm-2", "pm-2")
    assert not any(
        "identity_user_group_admin" in sql
        for sql, _ in group_provider.connection.executed
    )


def test_project_subscription_extra_path_segment_is_refused(keys: Keys) -> None:
    token = sign(user_claims("pm-1", ("customerProjectManager",)), keys)
    result = lambda_handler(
        authorizer_event(
            token,
            operation="EVENT_SUBSCRIBE",
            channel=f"/projects/{PROJECT_ID}/extra",
            namespace="projects",
        ),
        None,
    )
    assert_denied(result)


# --------------------------------------------------------------------------
# Operation / channel guards and fail-closed behavior
# --------------------------------------------------------------------------


def test_event_publish_is_refused(keys: Keys) -> None:
    token = sign(user_claims("admin-1", ("admin",)), keys)
    result = lambda_handler(
        authorizer_event(
            token,
            operation="EVENT_PUBLISH",
            channel=f"/projects/{PROJECT_ID}",
            namespace="projects",
        ),
        None,
    )
    assert_denied(result)


def test_unknown_operation_is_refused(keys: Keys) -> None:
    token = sign(user_claims("u-1"), keys)
    assert_denied(
        lambda_handler(authorizer_event(token, operation="EVENT_ADMIN"), None)
    )


def test_subscribe_without_channel_is_refused(keys: Keys) -> None:
    token = sign(user_claims("u-1"), keys)
    assert_denied(
        lambda_handler(authorizer_event(token, operation="EVENT_SUBSCRIBE"), None)
    )


def test_missing_request_context_is_refused(keys: Keys) -> None:
    token = sign(user_claims("u-1"), keys)
    assert_denied(lambda_handler({"authorizationToken": token}, None))


def test_directory_failure_fails_closed(keys: Keys) -> None:
    connection = FakeConnection(fail=True)
    set_provider(FakeProvider(connection))
    token = sign(user_claims("pm-1", ("customerProjectManager",)), keys)
    result = lambda_handler(
        authorizer_event(
            token,
            operation="EVENT_SUBSCRIBE",
            channel=f"/projects/{PROJECT_ID}",
            namespace="projects",
        ),
        None,
    )
    assert_denied(result)


def test_project_and_directory_reads_are_parameterized_select_only(
    keys: Keys, provider: FakeProvider
) -> None:
    token = sign(user_claims("pm-1", ("customerProjectManager",)), keys)
    lambda_handler(
        authorizer_event(
            token,
            operation="EVENT_SUBSCRIBE",
            channel=f"/projects/{PROJECT_ID}",
            namespace="projects",
        ),
        None,
    )
    project_reads = [
        (sql, params)
        for sql, params in provider.connection.executed
        if "project_customer_project" in sql
    ]
    assert len(project_reads) == 1
    sql, params = project_reads[0]
    assert "%s" in sql
    assert PROJECT_ID not in sql
    assert params == (PROJECT_ID,)
    for executed_sql, _ in provider.connection.executed:
        assert executed_sql.lstrip().upper().startswith("SELECT")


def test_no_token_or_api_key_is_logged(
    keys: Keys, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="galaxy.portal_events_authorizer")
    token = sign(user_claims("u-1"), keys)
    lambda_handler(
        authorizer_event(
            token, operation="EVENT_SUBSCRIBE", channel="/users/u-2/followups"
        ),
        None,
    )
    lambda_handler(authorizer_event(API_KEY), None)
    assert token not in caplog.text
    assert API_KEY not in caplog.text

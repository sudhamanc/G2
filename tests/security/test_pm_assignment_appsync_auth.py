"""Security tests for the Portal AppSync Events subscription authorizer
(add-pm-assignment-and-checklists, task 12.5; threat-model TM-1; task 11.5).

The **real** authorizer Lambda handler
(``infra/lambda/portal-events-authorizer``) is driven with real RS256 Cognito
JWTs (the ``galaxy_common.auth.authenticate`` path: issuer, audience, expiry,
``token_use == access``) and an in-memory DSQL executor for its decision-time
directory reads:

* a browser subscription presenting the shared events API key instead of a
  user JWT is refused (the key is publish-side only);
* a subscription to ``/users/{otherUserId}/followups`` with a valid token whose
  ``sub`` differs from the path userId is refused — the owner's own channel
  passes without any directory read;
* a ``/projects/{projectId}`` subscription is allowed only when the subscriber
  covers the project's customer: the caller's own assignments, plus the
  supervised PMs' union for a ``programManager``; admins pass; uncovered /
  unknown projects are refused;
* the Portal's documented WebSocket credential (``Authorization: Bearer <jwt>``
  in the ``header-<base64url>`` subprotocol and subscribe frames — the m-3562
  transport fix) is accepted by the authorizer (it strips an optional Bearer);
* a directory outage fails closed with no reason/oracle and no token/claim in
  the logs; publish operations and wildcard channels are refused;
* wiring: the Portal Events stack attaches the Lambda authorizer for connect +
  subscribe (TTL 0) and keeps publish ``API_KEY``; the Portal source presents
  no events API key and carries the Bearer credential.

Run (from the repository root)::

    uv run pytest tests/security/test_pm_assignment_appsync_auth.py -q
"""

from __future__ import annotations

import logging
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.exceptions import PyJWKClientError

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "infra" / "lambda" / "portal-events-authorizer" / "src"))

import importlib.util

from galaxy_portal_events_authorizer import handler as authorizer_handler
from galaxy_portal_events_authorizer.handler import (
    lambda_handler,
    set_provider,
)

# Other contract harnesses patch ``galaxy_common.auth.authenticate`` process-
# wide at import (the m-0200 cross-module interference class). Load the real
# auth module privately and bind the authorizer to it so these tests always
# exercise the real RS256 verification regardless of collection order.
_real_auth_path = ROOT / "packages" / "py-common" / "src" / "galaxy_common" / "auth.py"
_real_auth_spec = importlib.util.spec_from_file_location(
    "galaxy_common_real_auth", _real_auth_path
)
assert _real_auth_spec is not None and _real_auth_spec.loader is not None
_real_auth = importlib.util.module_from_spec(_real_auth_spec)
sys.modules[_real_auth_spec.name] = _real_auth
_real_auth_spec.loader.exec_module(_real_auth)

ISSUER = "https://cognito-idp.us-east-2.amazonaws.com/us-east-2_test"
JWKS_URL = f"{ISSUER}/.well-known/jwks.json"
KID = "portal-events-key-1"
WEB_CLIENT_ID = "web-client-id-1"
API_KEY = "da2-portal-events-shared-key-do-not-log"
PROJECT_A = "11111111-1111-4111-8111-111111111111"
PROJECT_B = "22222222-2222-4222-8222-222222222222"
MISSING_PROJECT = "33333333-3333-4333-8333-333333333333"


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
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


class FakeConnection:
    """In-memory DSQL executor answering the authorizer's parameterized reads.

    The shared effective-coverage resolution (``galaxy_common.directory``,
    add-user-groups task 4.2/8.7) reads direct assignments UNION ALL the
    customers covered by the user groups the user is a member of. The fake
    seeds the four ``identity_user_group*`` tables from the
    ``group_memberships`` (user -> group ids) and ``group_covered_customers``
    (group -> customer keys) maps and answers both effective-coverage query
    shapes: the scalar two-parameter query (``_EFFECTIVE_COVERAGE_QUERY``) and
    the ``ANY(%s)`` twice query (``_EFFECTIVE_COVERAGE_FOR_USERS_QUERY``).

    ``fail=True`` simulates a directory outage. Every SQL statement is
    recorded so the tests can assert parameterization and no writes.
    """

    def __init__(
        self,
        *,
        customer_assignments: dict[str, list[str]] | None = None,
        program_assignments: dict[str, list[str]] | None = None,
        project_customers: dict[str, str | None] | None = None,
        group_memberships: dict[str, list[str]] | None = None,
        group_covered_customers: dict[str, list[str]] | None = None,
        fail: bool = False,
    ) -> None:
        self.customer_assignments = customer_assignments or {}
        self.program_assignments = program_assignments or {}
        self.project_customers = project_customers or {}
        self.group_memberships = group_memberships or {}
        self.group_covered_customers = group_covered_customers or {}
        self.fail = fail
        self.executed: list[tuple[str, tuple[Any, ...] | None]] = []
        # The four identity_user_group* tables (one row per seeded group,
        # member and covered customer; the authorizer's reads join them).
        self.tables: dict[str, list[dict[str, Any]]] = {
            "identity_user_group": [],
            "identity_user_group_admin": [],
            "identity_user_group_member": [],
            "identity_user_group_customer": [],
        }
        for group_id, customers in self.group_covered_customers.items():
            self.tables["identity_user_group"].append(
                {
                    "id": group_id,
                    "name": group_id,
                    "name_normalized": group_id.casefold(),
                }
            )
            for customer_key in customers:
                self.tables["identity_user_group_customer"].append(
                    {
                        "id": f"{group_id}:{customer_key}",
                        "group_id": group_id,
                        "customer_key": customer_key,
                    }
                )
        for user_id, group_ids in self.group_memberships.items():
            for group_id in group_ids:
                self.tables["identity_user_group_member"].append(
                    {
                        "id": f"{group_id}:{user_id}",
                        "group_id": group_id,
                        "user_id": user_id,
                    }
                )

    def _effective_coverage_for_users(self, user_ids: Sequence[Any]) -> list[str]:
        out: list[str] = []
        for raw_user_id in user_ids:
            user_id = str(raw_user_id)
            out.extend(self.customer_assignments.get(user_id, []))
            for group_id in self.group_memberships.get(user_id, []):
                out.extend(self.group_covered_customers.get(group_id, []))
        return list(dict.fromkeys(out))

    def execute(self, sql: str, params: Sequence[Any] | None = None) -> FakeResult:
        bound = tuple(params) if params is not None else ()
        self.executed.append((sql, bound))
        if self.fail:
            raise RuntimeError("directory unavailable")
        flat = " ".join(sql.split())
        if flat.startswith(
            "SELECT customer_key FROM identity_customer_assignment "
            "WHERE user_id = %s UNION ALL "
            "SELECT c.customer_key FROM identity_user_group_member m "
            "JOIN identity_user_group_customer c ON c.group_id = m.group_id "
            "WHERE m.user_id = %s"
        ):
            out = self._effective_coverage_for_users([bound[0]])
            return FakeResult([(customer,) for customer in out])
        if flat.startswith(
            "SELECT customer_key FROM identity_customer_assignment "
            "WHERE user_id = ANY(%s) UNION ALL "
            "SELECT c.customer_key FROM identity_user_group_member m "
            "JOIN identity_user_group_customer c ON c.group_id = m.group_id "
            "WHERE m.user_id = ANY(%s)"
        ):
            out = self._effective_coverage_for_users(list(bound[0]))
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
def _fake_jwks(keys: Keys, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    _real_auth.reset_jwks_resolvers()
    _real_auth.get_resolver(
        JWKS_URL, client_factory=lambda _url: _FakeJwksClient(keys.public_pem)
    )
    monkeypatch.setattr(authorizer_handler, "authenticate", _real_auth.authenticate)
    yield
    _real_auth.reset_jwks_resolvers()


@pytest.fixture(autouse=True)
def _reset_provider() -> Iterator[None]:
    yield
    set_provider(None)


@pytest.fixture
def provider() -> Iterator[FakeProvider]:
    """pm-1 covers c-1; pm-2 covers c-2; pgm-1 supervises pm-1 (the union
    gives it c-1 only); PROJECT_A is c-1, PROJECT_B is c-2."""
    connection = FakeConnection(
        customer_assignments={"pm-1": ["c-1"], "pm-2": ["c-2"]},
        program_assignments={"pgm-1": ["pm-1"]},
        project_customers={PROJECT_A: "c-1", PROJECT_B: "c-2"},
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
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "requestContext": {
            "apiId": "api-123",
            "accountId": "123456789012",
            "requestId": "req-1",
            "operation": operation,
            "channelNamespaceName": "users"
            if (channel or "").startswith("/users/")
            else "projects",
            "channel": channel,
        },
        "requestHeaders": {},
    }
    if token is not None:
        event["authorizationToken"] = token
    return event


def assert_denied(result: dict[str, Any]) -> None:
    # Fail closed: no reason/oracle, never cached.
    assert result == {"isAuthorized": False, "ttlOverride": 0}


def assert_allowed(result: dict[str, Any]) -> None:
    assert result == {"isAuthorized": True, "ttlOverride": 0}


# --------------------------------------------------------------------------
# 1. The shared events API key (or any non-user credential) is refused
# --------------------------------------------------------------------------


def test_events_api_key_presented_as_subscription_credential_is_refused() -> None:
    """TM-1: the shared AppSync Events API key is publish-side only — a
    browser presenting it to connect or subscribe is refused (no anonymous
    subscription)."""
    assert_denied(lambda_handler(authorizer_event(API_KEY), None))
    assert_denied(
        lambda_handler(
            authorizer_event(
                API_KEY, operation="EVENT_SUBSCRIBE", channel="/projects/" + PROJECT_A
            ),
            None,
        )
    )
    # Missing token is refused too.
    assert_denied(lambda_handler(authorizer_event(None), None))


def test_expired_and_tampered_user_tokens_are_refused(keys: Keys) -> None:
    """The authorizer verifies the Cognito user JWT through the platform
    authenticator: expired and tampered tokens are refused."""
    expired = sign(user_claims("pm-1", exp_offset=-3600), keys)
    assert_denied(lambda_handler(authorizer_event(expired), None))

    valid = sign(user_claims("pm-1"), keys)
    tampered = sign(user_claims("pm-1"), keys, private_pem=keys.other_private_pem)
    assert_denied(lambda_handler(authorizer_event(tampered), None))
    assert valid != tampered


# --------------------------------------------------------------------------
# 2. /users/{userId}/* — sub == path userId; own channel passes
# --------------------------------------------------------------------------


def test_cross_user_subscription_is_refused_and_own_channel_passes(
    keys: Keys, provider: FakeProvider
) -> None:
    """A token whose ``sub`` differs from the path ``userId`` is refused
    (including for an admin); the owner's own channel is allowed and needs no
    directory read."""
    pm_token = sign(user_claims("pm-1", ("customerProjectManager",)), keys)
    assert_denied(
        lambda_handler(
            authorizer_event(
                pm_token,
                operation="EVENT_SUBSCRIBE",
                channel="/users/pm-2/followups",
            ),
            None,
        )
    )
    admin_token = sign(user_claims("admin-1", ("admin",)), keys)
    assert_denied(
        lambda_handler(
            authorizer_event(
                admin_token,
                operation="EVENT_SUBSCRIBE",
                channel="/users/pm-1/followups",
            ),
            None,
        )
    )
    assert_allowed(
        lambda_handler(
            authorizer_event(
                pm_token,
                operation="EVENT_SUBSCRIBE",
                channel="/users/pm-1/followups",
            ),
            None,
        )
    )
    assert_allowed(
        lambda_handler(authorizer_event(pm_token, operation="EVENT_CONNECT"), None)
    )
    assert provider.connect_count == 0, "own-channel checks read no directory"


# --------------------------------------------------------------------------
# 3. /projects/{projectId} — customer coverage, PGM union, admin pass
# --------------------------------------------------------------------------


def test_project_channel_requires_customer_coverage_with_pgm_union_and_admin(
    keys: Keys, provider: FakeProvider
) -> None:
    """A covering PM receives its project's channel; an uncovered customer
    (or an unknown project) is refused; a PGM's coverage is the union of the
    supervised PMs' assignments (so pgm-1 covers c-1 only); admins pass."""
    pm_token = sign(user_claims("pm-1", ("customerProjectManager",)), keys)
    assert_allowed(
        lambda_handler(
            authorizer_event(
                pm_token,
                operation="EVENT_SUBSCRIBE",
                channel=f"/projects/{PROJECT_A}",
            ),
            None,
        )
    )
    assert_denied(
        lambda_handler(
            authorizer_event(
                pm_token,
                operation="EVENT_SUBSCRIBE",
                channel=f"/projects/{PROJECT_B}",
            ),
            None,
        )
    )
    assert_denied(
        lambda_handler(
            authorizer_event(
                pm_token,
                operation="EVENT_SUBSCRIBE",
                channel=f"/projects/{MISSING_PROJECT}",
            ),
            None,
        )
    )

    pgm_token = sign(user_claims("pgm-1", ("programManager",)), keys)
    # PGM union: supervises pm-1 (c-1) → PROJECT_A allowed.
    assert_allowed(
        lambda_handler(
            authorizer_event(
                pgm_token,
                operation="EVENT_SUBSCRIBE",
                channel=f"/projects/{PROJECT_A}",
            ),
            None,
        )
    )
    # c-2 belongs to pm-2, whom pgm-1 does NOT supervise → refused.
    assert_denied(
        lambda_handler(
            authorizer_event(
                pgm_token,
                operation="EVENT_SUBSCRIBE",
                channel=f"/projects/{PROJECT_B}",
            ),
            None,
        )
    )
    executed = " ".join(sql for sql, _ in provider.connection.executed)
    assert "identity_program_assignment" in executed, (
        "the PGM decision read the supervision rows at decision time"
    )
    assert (
        "SELECT customer_key FROM identity_customer_assignment WHERE user_id = %s "
        "UNION ALL " in executed
    ), "the coverage decision uses the shared UNION ALL effective-coverage query"
    assert "JOIN identity_user_group_customer" in executed

    # Admin passes the project coverage gate (still a canonical project UUID).
    admin_token = sign(user_claims("admin-1", ("admin",)), keys)
    assert_allowed(
        lambda_handler(
            authorizer_event(
                admin_token,
                operation="EVENT_SUBSCRIBE",
                channel=f"/projects/{PROJECT_B}",
            ),
            None,
        )
    )


def test_project_channel_group_member_is_allowed_and_removed_member_denied(
    keys: Keys,
) -> None:
    """Spec (identity-access): 'Live project channel subscription follows group
    coverage' — a member of a group covering the project's customer is allowed
    on the next subscribe decision; removing the membership revokes it."""
    connection = FakeConnection(
        customer_assignments={},
        program_assignments={},
        project_customers={PROJECT_A: "c-1", PROJECT_B: "c-2"},
        group_memberships={"pm-2": ["g-1"]},
        group_covered_customers={"g-1": ["c-2"]},
    )
    set_provider(FakeProvider(connection))
    pm_token = sign(user_claims("pm-2", ("customerProjectManager",)), keys)

    assert_allowed(
        lambda_handler(
            authorizer_event(
                pm_token,
                operation="EVENT_SUBSCRIBE",
                channel=f"/projects/{PROJECT_B}",
            ),
            None,
        )
    )
    assert_denied(
        lambda_handler(
            authorizer_event(
                pm_token,
                operation="EVENT_SUBSCRIBE",
                channel=f"/projects/{PROJECT_A}",
            ),
            None,
        )
    )

    # Removal takes effect on the very next decision (ttlOverride: 0).
    connection.tables["identity_user_group_member"] = []
    connection.group_memberships["pm-2"] = []
    assert_denied(
        lambda_handler(
            authorizer_event(
                pm_token,
                operation="EVENT_SUBSCRIBE",
                channel=f"/projects/{PROJECT_B}",
            ),
            None,
        )
    )
    executed = " ".join(sql for sql, _ in connection.executed)
    assert "UNION ALL" in executed
    assert "JOIN identity_user_group_customer c ON c.group_id = m.group_id" in executed


def test_program_manager_supervising_a_group_member_is_allowed(keys: Keys) -> None:
    """Spec (identity-access): 'Group coverage extends a program manager's live
    channel access' — a PGM overseeing a group member without a direct
    assignment inherits the member's group-covered customers."""
    connection = FakeConnection(
        customer_assignments={},
        program_assignments={"pgm-2": ["pm-3"]},
        project_customers={PROJECT_A: "c-1", PROJECT_B: "c-2"},
        group_memberships={"pm-3": ["g-2"]},
        group_covered_customers={"g-2": ["c-2"]},
    )
    set_provider(FakeProvider(connection))
    pgm_token = sign(user_claims("pgm-2", ("programManager",)), keys)

    assert_allowed(
        lambda_handler(
            authorizer_event(
                pgm_token,
                operation="EVENT_SUBSCRIBE",
                channel=f"/projects/{PROJECT_B}",
            ),
            None,
        )
    )
    assert_denied(
        lambda_handler(
            authorizer_event(
                pgm_token,
                operation="EVENT_SUBSCRIBE",
                channel=f"/projects/{PROJECT_A}",
            ),
            None,
        )
    )
    executed = " ".join(sql for sql, _ in connection.executed)
    assert (
        "SELECT customer_key FROM identity_customer_assignment WHERE user_id = ANY(%s) "
        "UNION ALL " in executed
    )
    assert "JOIN identity_user_group_customer" in executed


def test_wildcards_publish_and_unknown_operations_are_refused(keys: Keys) -> None:
    """Default deny: wildcard channels, publish operations and unknown channel
    families are refused."""
    pm_token = sign(user_claims("pm-1", ("customerProjectManager",)), keys)
    for channel in (
        "/projects/*",
        "/projects/not-a-uuid",
        f"/projects/{PROJECT_A}/extra",
        "/users/pm-1",
        "/admin/anything",
    ):
        assert_denied(
            lambda_handler(
                authorizer_event(
                    pm_token, operation="EVENT_SUBSCRIBE", channel=channel
                ),
                None,
            )
        )
    assert_denied(
        lambda_handler(
            authorizer_event(
                pm_token, operation="EVENT_PUBLISH", channel="/projects/" + PROJECT_A
            ),
            None,
        )
    )
    assert_denied(
        lambda_handler(
            authorizer_event(pm_token, operation="EVENT_SUBSCRIBE", channel=None),
            None,
        )
    )


# --------------------------------------------------------------------------
# 4. The Portal's Bearer credential (m-3562) is accepted
# --------------------------------------------------------------------------


def test_bearer_prefixed_portal_credential_is_accepted(keys: Keys) -> None:
    """The Portal transport sends ``Authorization: Bearer <jwt>`` (m-3562) in
    the header subprotocol and subscribe authorization; the authorizer strips
    the optional Bearer prefix and verifies the JWT."""
    raw = sign(user_claims("pm-1", ("customerProjectManager",)), keys)
    bearer = f"Bearer {raw}"
    assert_allowed(
        lambda_handler(authorizer_event(bearer, operation="EVENT_CONNECT"), None)
    )
    assert_allowed(
        lambda_handler(
            authorizer_event(
                bearer,
                operation="EVENT_SUBSCRIBE",
                channel="/users/pm-1/followups",
            ),
            None,
        )
    )
    # A bare "Bearer " with no token is refused.
    assert_denied(
        lambda_handler(authorizer_event("Bearer ", operation="EVENT_CONNECT"), None)
    )


# --------------------------------------------------------------------------
# 5. Fail closed on a directory outage; no token or claim is logged
# --------------------------------------------------------------------------


def test_directory_outage_fails_closed_and_never_logs_the_token(
    keys: Keys, provider: FakeProvider, caplog: pytest.LogCaptureFixture
) -> None:
    """A directory read failure refuses the project subscription (fail
    closed), the response carries no reason/oracle, and the token/claim value
    never appears in the logs."""
    provider.connection.fail = True
    token = sign(user_claims("pm-1", ("customerProjectManager",)), keys)
    caplog.set_level(logging.DEBUG)
    result = lambda_handler(
        authorizer_event(
            token, operation="EVENT_SUBSCRIBE", channel=f"/projects/{PROJECT_A}"
        ),
        None,
    )
    assert_denied(result)
    assert token not in caplog.text
    assert "pm-1" not in caplog.text
    assert API_KEY not in caplog.text


# --------------------------------------------------------------------------
# 6. Wiring: stack attaches the Lambda authorizer; Portal carries no API key
# --------------------------------------------------------------------------


def test_stack_wires_lambda_authorizer_for_subscribe_and_publish_stays_api_key() -> (
    None
):
    """The Portal Events stack attaches the task 11.5 Lambda authorizer as the
    Events API subscription/connect authorizer with result caching disabled
    (TTL 0), and keeps publish API-key only (the bridge)."""
    stack = (ROOT / "infra" / "lib" / "portal-events-stack.ts").read_text()
    assert "AUTHORIZER_HANDLER" in stack
    assert "galaxy_portal_events_authorizer.handler.lambda_handler" in stack
    assert "authorizationType: appsync.AppSyncAuthorizationType.LAMBDA" in stack
    assert "lambdaAuthorizerConfig" in stack
    assert "authorizationType: appsync.AppSyncAuthorizationType.API_KEY" in stack
    assert (
        "defaultSubscribeAuthModeTypes: [appsync.AppSyncAuthorizationType.LAMBDA]"
        in stack
    )
    assert (
        "defaultPublishAuthModeTypes: [appsync.AppSyncAuthorizationType.API_KEY]"
        in stack
    )
    assert "resultsCacheTtl: Duration.seconds(0)" in stack
    assert "connectionAuthModeTypes: [appsync.AppSyncAuthorizationType.LAMBDA]" in stack
    assert "handler: AUTHORIZER_HANDLER" in stack


def test_portal_presents_bearer_user_credential_and_no_events_api_key() -> None:
    """The Portal source keeps the shared events API key out of every browser
    path and presents the caller's JWT as a Bearer credential (m-3562)."""
    portal = ROOT / "apps" / "project-portal" / "src"
    transport = (portal / "lib" / "events" / "transport.ts").read_text()
    assert "`Bearer ${token}`" in transport
    assert "toBearerToken" in transport
    assert "apiKey" not in transport.lower()
    assert "x-api-key" not in transport.lower()
    provider_src = (portal / "lib" / "events" / "LiveEventsProvider.tsx").read_text()
    assert "apiKey" not in provider_src.lower()
    assert "x-api-key" not in provider_src.lower()
    # No source file carries the AppSync API key credential pattern.
    for path in portal.rglob("*"):
        if path.is_file() and path.suffix in (".ts", ".tsx"):
            text = path.read_text()
            assert "x-api-key" not in text.lower(), str(path)
            assert "aws_appsync_graphql_api_key" not in text.lower(), str(path)

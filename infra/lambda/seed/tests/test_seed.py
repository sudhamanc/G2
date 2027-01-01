"""Unit tests for the seed custom resource (add-identity-access task 5.6).

Proves the task's verify criteria with fakes (no AWS, no DSQL cluster):
- re-running the seed creates no duplicates (get-or-create everywhere);
- generated passwords never appear in logs or the CFN response (TM-06 / T-17);
- seeded users join their role groups and are activated for direct sign-in
  (review fix ICA-01 — without the ``cognito:groups`` claim every role-keyed
  Cedar policy denies, and an unactivated user cannot complete sign-in).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from typing import Any, Self

import pytest

from galaxy_seed.handler import lambda_handler
from galaxy_seed.secrets_guard import RedactionFilter
from galaxy_seed.seed import (
    ADMIN_SECRET_NAME,
    ADMIN_USERNAME,
    CUSTOMERS,
    FIXTURE_USERS,
    GROUPS,
    PM_NOEMAIL_COGNITO_EMAIL,
    PM_SECRET_NAME,
    PM_USERNAME,
    USER_GROUPS,
    fixture_secret_name,
    run_seed,
)
from galaxy_seed.store import DsqlSeedStore

USER_POOL_ID = "us-east-2_pool123"
ADMIN_EMAIL = "admin@galaxy-dev.example"
PM_EMAIL = "pm@galaxy-dev.example"


class FakeCognito:
    """In-memory ``cognito-idp`` fake recording every call."""

    def __init__(self) -> None:
        self.groups: list[str] = []
        self.users: dict[str, dict[str, str]] = {}
        #: group name → member usernames (set semantics mirror Cognito's
        #: idempotent add: re-adding an existing member is a no-op success).
        self.memberships: dict[str, set[str]] = {}
        self.create_group_calls: list[dict[str, Any]] = []
        self.create_user_calls: list[dict[str, Any]] = []
        self.add_user_to_group_calls: list[dict[str, Any]] = []
        self.set_user_password_calls: list[dict[str, Any]] = []
        self._sub_seq = 0

    def list_groups(self, **kwargs: Any) -> dict[str, Any]:
        return {"Groups": [{"GroupName": g} for g in self.groups]}

    def create_group(self, **kwargs: Any) -> dict[str, Any]:
        self.create_group_calls.append(kwargs)
        self.groups.append(str(kwargs["GroupName"]))
        return {"Group": {"GroupName": kwargs["GroupName"]}}

    def admin_get_user(self, **kwargs: Any) -> dict[str, Any]:
        username = str(kwargs["Username"])
        if username not in self.users:
            raise ValueError("UserNotFoundException: user not found")
        user = self.users[username]
        attributes: list[dict[str, str]] = [{"Name": "sub", "Value": user["sub"]}]
        if user["email"] is not None:
            attributes.append({"Name": "email", "Value": user["email"]})
        return {"UserAttributes": attributes, "UserStatus": user["status"]}

    def admin_create_user(self, **kwargs: Any) -> dict[str, Any]:
        username = str(kwargs["Username"])
        self.create_user_calls.append(kwargs)
        self._sub_seq += 1
        sub = f"sub-{self._sub_seq}"
        email = next(
            (
                a["Value"]
                for a in kwargs.get("UserAttributes", [])
                if a["Name"] == "email"
            ),
            None,
        )
        # Real Cognito: AdminCreateUser with a temporary password leaves the
        # user FORCE_CHANGE_PASSWORD (the activation call completes it).
        self.users[username] = {
            "sub": sub,
            "email": email,
            "status": "FORCE_CHANGE_PASSWORD",
        }
        return {"User": {"Attributes": [{"Name": "sub", "Value": sub}]}}

    def admin_add_user_to_group(self, **kwargs: Any) -> dict[str, Any]:
        self.add_user_to_group_calls.append(kwargs)
        group = str(kwargs["GroupName"])
        username = str(kwargs["Username"])
        # Idempotent in real Cognito: re-adding an existing member succeeds
        # without duplicating (the set mirrors that).
        self.memberships.setdefault(group, set()).add(username)
        return {}

    def admin_set_user_password(self, **kwargs: Any) -> dict[str, Any]:
        self.set_user_password_calls.append(kwargs)
        username = str(kwargs["Username"])
        if kwargs.get("Permanent"):
            # Real Cognito: setting a permanent password moves the user to
            # CONFIRMED — immediate sign-in (AdminSetUserPassword API docs).
            self.users[username]["status"] = "CONFIRMED"
        return {}


class FakeSecretsManager:
    """In-memory ``secretsmanager`` fake recording every call."""

    def __init__(self) -> None:
        self.secrets: dict[str, str] = {}
        self.create_calls: list[dict[str, Any]] = []
        self.get_value_calls: list[dict[str, Any]] = []

    def describe_secret(self, **kwargs: Any) -> dict[str, Any]:
        name = str(kwargs["SecretId"])
        if name not in self.secrets:
            raise ValueError("ResourceNotFoundException: secret not found")
        return {"Name": name}

    def create_secret(self, **kwargs: Any) -> dict[str, Any]:
        self.create_calls.append(kwargs)
        self.secrets[str(kwargs["Name"])] = str(kwargs["SecretString"])
        return {"Name": kwargs["Name"]}

    def get_secret_value(self, **kwargs: Any) -> dict[str, Any]:
        self.get_value_calls.append(kwargs)
        name = str(kwargs["SecretId"])
        if name not in self.secrets:
            raise ValueError("ResourceNotFoundException: secret not found")
        return {"Name": name, "SecretString": self.secrets[name]}


class FakeStore:
    """In-memory :class:`SeedStore` fake (dicts keyed by natural key)."""

    def __init__(self) -> None:
        self.customers: dict[str, str] = {}
        self.records: dict[tuple[str, str], dict[str, Any]] = {}
        self.assignments: dict[tuple[str, str], bool] = {}
        self.users: dict[str, dict[str, str]] = {}
        #: role name → {description, is_system} (the identity_role row).
        self.roles: dict[str, dict[str, Any]] = {}
        #: (user_id, role_id) → present (the identity_user_role row).
        self.user_roles: dict[tuple[str, str], bool] = {}
        #: INSERT-only records: a get-or-create re-run must add nothing here.
        self.role_inserts: list[dict[str, Any]] = []
        self.user_role_inserts: list[tuple[str, str]] = []
        #: Existing non-system rows converged by ensure_system_role (TM-1).
        self.role_updates: list[dict[str, Any]] = []
        #: Every get-or-create call (proves the re-run re-checks, not skips).
        self.get_role_calls: list[str] = []
        self.get_user_role_calls: list[tuple[str, str]] = []

    def get_or_create_customer(self, customer_key: str, name: str) -> None:
        self.customers.setdefault(customer_key, name)

    def get_or_create_demo_record(
        self, customer_key: str, title: str, payload: dict[str, Any]
    ) -> None:
        self.records.setdefault((customer_key, title), payload)

    def get_or_create_assignment(self, user_id: str, customer_key: str) -> None:
        self.assignments.setdefault((user_id, customer_key), True)

    def mirror_user_status(self, user_id: str, email: str | None, status: str) -> None:
        self.users[user_id] = {"email": email, "status": status}

    def get_or_create_role(
        self, name: str, description: str | None, is_system: bool
    ) -> str:
        self.get_role_calls.append(name)
        if name not in self.roles:
            self.roles[name] = {"description": description, "is_system": is_system}
            self.role_inserts.append(
                {"name": name, "description": description, "is_system": is_system}
            )
        # Stable fake id per role name (the real store returns the row's uuid).
        return f"role-{name}"

    def ensure_system_role(self, name: str, description: str) -> str:
        # Mirrors DsqlSeedStore.ensure_system_role: insert when absent, then
        # converge an existing non-system row to is_system = true with the
        # canonical description (the real UPDATE is scoped to
        # `name = %s AND is_system = false`, so a system row is untouched).
        role_id = self.get_or_create_role(name, description, is_system=True)
        role = self.roles[name]
        if role["is_system"] is False:
            role["is_system"] = True
            role["description"] = description
            self.role_updates.append(
                {"name": name, "description": description, "is_system": True}
            )
        return role_id

    def get_or_create_user_role(self, user_id: str, role_id: str) -> None:
        self.get_user_role_calls.append((user_id, role_id))
        if (user_id, role_id) not in self.user_roles:
            self.user_roles[(user_id, role_id)] = True
            self.user_role_inserts.append((user_id, role_id))


class FakeDsqlCursor:
    """psycopg cursor double recording every executed statement."""

    def __init__(self, conn: FakeDsqlConnection) -> None:
        self._conn = conn

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str, params: Sequence[Any]) -> None:
        self._conn.statements.append((sql, tuple(params)))

    def fetchone(self) -> Any:
        if not self._conn.select_results:
            return None
        return self._conn.select_results.pop(0)


class _NullContext:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *args: object) -> None:
        return None


class FakeDsqlConnection:
    """Minimal psycopg connection double for the DsqlSeedStore SQL path."""

    def __init__(self, select_results: Sequence[Any] = ()) -> None:
        self.select_results: list[Any] = list(select_results)
        self.statements: list[tuple[str, tuple[Any, ...]]] = []
        self.autocommit = True

    def transaction(self) -> _NullContext:
        return _NullContext()

    def cursor(self) -> FakeDsqlCursor:
        return FakeDsqlCursor(self)


def _seed(
    cognito: FakeCognito, sm: FakeSecretsManager, store: FakeStore
) -> dict[str, str]:
    return run_seed(
        cognito,
        sm,
        store,
        user_pool_id=USER_POOL_ID,
        admin_email=ADMIN_EMAIL,
        pm_email=PM_EMAIL,
    )


# ------------------------------------------------------------- seed contents


def test_seed_creates_all_entities() -> None:
    cognito, sm, store = FakeCognito(), FakeSecretsManager(), FakeStore()
    summary = _seed(cognito, sm, store)

    assert summary == {"status": "seeded"}
    assert set(cognito.groups) == set(GROUPS)
    assert {c["Username"] for c in cognito.create_user_calls} == {
        ADMIN_USERNAME,
        PM_USERNAME,
        *(username for username, _, _ in FIXTURE_USERS),
    }
    assert set(sm.secrets) == {
        ADMIN_SECRET_NAME,
        PM_SECRET_NAME,
        *(fixture_secret_name(username) for username, _, _ in FIXTURE_USERS),
    }
    assert set(store.customers) == {key for key, _ in CUSTOMERS}
    assert len(store.records) == len(CUSTOMERS)
    assert len(store.assignments) == 1
    assert len(store.users) == 2 + len(FIXTURE_USERS)


def test_rerun_creates_no_duplicates() -> None:
    cognito, sm, store = FakeCognito(), FakeSecretsManager(), FakeStore()
    _seed(cognito, sm, store)
    groups_after_first = len(cognito.groups)
    user_creates_after_first = len(cognito.create_user_calls)
    secret_creates_after_first = len(sm.create_calls)
    customers_after_first = len(store.customers)

    _seed(cognito, sm, store)  # second run — everything already exists

    assert len(cognito.groups) == groups_after_first
    assert len(cognito.create_user_calls) == user_creates_after_first
    assert len(sm.create_calls) == secret_creates_after_first
    assert len(store.customers) == customers_after_first
    assert len(store.records) == len(CUSTOMERS)
    assert len(store.assignments) == 1


# ------------------------------------------------- group membership (ICA-01)


def test_seed_adds_users_to_role_groups() -> None:
    """Every seeded user joins its role group — the cognito:groups source.

    Without the membership the access tokens carry no ``cognito:groups`` claim
    and every role-keyed Cedar policy denies (ICA-01).
    """
    cognito, sm, store = FakeCognito(), FakeSecretsManager(), FakeStore()
    _seed(cognito, sm, store)

    expected_memberships: dict[str, set[str]] = {
        "admin": {ADMIN_USERNAME},
        "customerProjectManager": {PM_USERNAME},
    }
    for username, _, group in FIXTURE_USERS:
        expected_memberships.setdefault(group, set()).add(username)
    assert cognito.memberships == expected_memberships
    # Exactly one add per seeded user, matching the USER_GROUPS mapping plus
    # the fixture-user groups (board m-2705).
    expected_pairs = {(username, group) for username, group in USER_GROUPS.items()}
    expected_pairs |= {(username, group) for username, _, group in FIXTURE_USERS}
    assert {
        (call["Username"], call["GroupName"])
        for call in cognito.add_user_to_group_calls
    } == expected_pairs
    assert len(cognito.add_user_to_group_calls) == (
        len(USER_GROUPS) + len(FIXTURE_USERS)
    )


def test_seed_activates_users_for_direct_signin() -> None:
    """AdminCreateUser → AdminSetUserPassword(Permanent=true) for both users.

    The documented activation sequence (verified against the AdminSetUserPassword
    API docs at build time): a temporary password leaves the user
    FORCE_CHANGE_PASSWORD; setting it permanently moves the user to CONFIRMED
    with immediate sign-in (ICA-01).
    """
    cognito, sm, store = FakeCognito(), FakeSecretsManager(), FakeStore()
    _seed(cognito, sm, store)

    assert len(cognito.set_user_password_calls) == 2 + len(FIXTURE_USERS)
    assert {call["Username"] for call in cognito.set_user_password_calls} == {
        ADMIN_USERNAME,
        PM_USERNAME,
        *(username for username, _, _ in FIXTURE_USERS),
    }
    assert all(call["Permanent"] is True for call in cognito.set_user_password_calls)
    # The password set permanently is the generated one (already in Secrets
    # Manager) — the fake records it; never assert on its value in logs.
    for call in cognito.set_user_password_calls:
        assert call["Password"]  # non-empty
    # All users end CONFIRMED: direct sign-in, tokens carry cognito:groups.
    assert cognito.users[ADMIN_USERNAME]["status"] == "CONFIRMED"
    assert cognito.users[PM_USERNAME]["status"] == "CONFIRMED"


def test_rerun_no_duplicate_memberships_or_reactivation() -> None:
    """Re-runs are idempotent for membership and activation (ICA-01)."""
    cognito, sm, store = FakeCognito(), FakeSecretsManager(), FakeStore()
    _seed(cognito, sm, store)
    memberships_after_first = {g: set(u) for g, u in cognito.memberships.items()}
    activation_calls_after_first = len(cognito.set_user_password_calls)

    _seed(cognito, sm, store)  # second run — everything already exists

    # Memberships unchanged (AdminAddUserToGroup is idempotent — the fake's
    # set semantics mirror Cognito's no-op on re-add).
    assert cognito.memberships == memberships_after_first
    # Already CONFIRMED: no second activation call.
    assert len(cognito.set_user_password_calls) == activation_calls_after_first
    # The add is still issued (idempotent no-op in Cognito), never duplicated
    # as state.
    assert len(cognito.add_user_to_group_calls) == (
        2 * (len(USER_GROUPS) + len(FIXTURE_USERS))
    )


def test_rerun_activates_user_left_unconfirmed() -> None:
    """A user left FORCE_CHANGE_PASSWORD by a crashed run is re-activated.

    The password is read back from Secrets Manager (the secret exists by the
    time a re-run happens — the create path writes it before returning).
    """
    cognito, sm, store = FakeCognito(), FakeSecretsManager(), FakeStore()
    _seed(cognito, sm, store)
    # Simulate a crash between create and activation on a previous run.
    cognito.users[PM_USERNAME]["status"] = "FORCE_CHANGE_PASSWORD"
    activation_calls_after_first = len(cognito.set_user_password_calls)

    _seed(cognito, sm, store)

    assert len(cognito.set_user_password_calls) == activation_calls_after_first + 1
    pm_activation = cognito.set_user_password_calls[-1]
    assert pm_activation["Username"] == PM_USERNAME
    assert pm_activation["Permanent"] is True
    assert pm_activation["Password"] == sm.secrets[PM_SECRET_NAME]
    assert cognito.users[PM_USERNAME]["status"] == "CONFIRMED"


def test_rerun_unconfirmed_without_secret_warns_and_continues(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unconfirmed + secret gone: activation impossible — warn, never fail.

    The password is unrecoverable from Cognito; the seed logs the warning and
    completes (the operator resets the password via the console for the demo).
    """
    cognito, sm, store = FakeCognito(), FakeSecretsManager(), FakeStore()
    _seed(cognito, sm, store)
    cognito.users[PM_USERNAME]["status"] = "FORCE_CHANGE_PASSWORD"
    del sm.secrets[PM_SECRET_NAME]
    activation_calls_after_first = len(cognito.set_user_password_calls)

    with caplog.at_level(logging.WARNING, logger="galaxy_seed.seed"):
        summary = _seed(cognito, sm, store)

    assert summary == {"status": "seeded"}
    assert len(cognito.set_user_password_calls) == activation_calls_after_first
    assert "cannot activate" in caplog.text


# --------------------------------------------- notification fixture users (m-2705)


def test_fixture_users_mirrored_with_emails() -> None:
    """The five fixture users land active in the identity_user mirror.

    The notifications recipient resolution reads emails from the
    identity-access ``user`` resource (the DSQL mirror) only — the mirror is
    what unblocks the 9.3 email/in-app legs (board m-2705). ``pm-noemail``
    mirrors with email = NULL (the in-app-only scenario).
    """
    cognito, sm, store = FakeCognito(), FakeSecretsManager(), FakeStore()
    _seed(cognito, sm, store)

    for username, email, _ in FIXTURE_USERS:
        sub = cognito.users[username]["sub"]
        assert sub in store.users, f"{username} is not mirrored"
        assert store.users[sub]["status"] == "active"
        assert store.users[sub]["email"] == email


def test_pm_noemail_mirrors_null_with_placeholder_cognito_email() -> None:
    """``pm-noemail``: placeholder Cognito email attribute, NULL mirror.

    The pool marks ``email`` required AND immutable, so AdminCreateUser cannot
    omit the attribute even with a temporary password (the API-docs omission
    clause covers mutable required attributes only — verified against the live
    pool, board m-2705 deploy failure). The directory carries a placeholder
    attribute; the MIRROR carries NULL, which is the resolution's "no address
    on file" state (resolution reads the mirror only, never Cognito).
    """
    cognito, sm, store = FakeCognito(), FakeSecretsManager(), FakeStore()
    _seed(cognito, sm, store)

    create_calls = {str(call["Username"]): call for call in cognito.create_user_calls}
    noemail_call = create_calls["pm-noemail"]
    # The directory attribute is the documented placeholder (never NULL — the
    # pool rejects a missing required immutable attribute).
    assert any(
        a["Name"] == "email" and a["Value"] == PM_NOEMAIL_COGNITO_EMAIL
        for a in noemail_call["UserAttributes"]
    )
    # A temporary password is always supplied (activation completes it).
    assert noemail_call["TemporaryPassword"]
    # The mirror — the resolution's source of truth — carries NULL.
    sub = cognito.users["pm-noemail"]["sub"]
    assert store.users[sub]["email"] is None
    # The other four fixture users mirror their real emails.
    for username, email, _ in FIXTURE_USERS:
        if email is None:
            continue
        assert any(
            a["Name"] == "email" and a["Value"] == email
            for a in create_calls[username]["UserAttributes"]
        )


def test_rerun_fixture_users_no_duplicates() -> None:
    """Re-runs never duplicate fixture users, secrets, memberships or mirrors."""
    cognito, sm, store = FakeCognito(), FakeSecretsManager(), FakeStore()
    _seed(cognito, sm, store)
    users_after_first = len(cognito.users)
    secrets_after_first = len(sm.secrets)
    mirrors_after_first = len(store.users)

    _seed(cognito, sm, store)  # second run — everything already exists

    assert len(cognito.users) == users_after_first
    assert len(sm.create_calls) == secrets_after_first
    assert len(store.users) == mirrors_after_first
    # Every fixture user is still mirrored active with its email.
    for username, email, _ in FIXTURE_USERS:
        sub = cognito.users[username]["sub"]
        assert store.users[sub] == {"email": email, "status": "active"}


# ------------------------------- seeded project-manager role record (add-user-groups 2.6)


def test_seed_gives_pm_the_project_manager_role_record() -> None:
    """The seed writes the customerProjectManager role row and galaxy-pm's membership.

    Without the ``identity_role`` / ``identity_user_role`` row
    ``directory.is_active_project_manager`` is false and ``galaxy-pm`` cannot
    claim or own a project (spec: The seeded project manager holds the
    project-manager role record).
    """
    cognito, sm, store = FakeCognito(), FakeSecretsManager(), FakeStore()
    _seed(cognito, sm, store)

    assert store.roles["customerProjectManager"] == {
        "description": "Customer project manager — sees only assigned customers' data.",
        "is_system": True,
    }
    pm_sub = cognito.users[PM_USERNAME]["sub"]
    admin_sub = cognito.users[ADMIN_USERNAME]["sub"]
    assert store.user_roles == {(pm_sub, "role-customerProjectManager"): True}
    # galaxy-admin (and the fixture users) do not get the role record.
    assert (admin_sub, "role-customerProjectManager") not in store.user_roles


def test_rerun_adds_no_second_role_or_membership() -> None:
    """Seeding the role record is idempotent: a re-run inserts nothing twice."""
    cognito, sm, store = FakeCognito(), FakeSecretsManager(), FakeStore()
    _seed(cognito, sm, store)
    _seed(cognito, sm, store)  # second run — roles and membership already exist

    assert len(store.role_inserts) == 2
    assert len(store.user_role_inserts) == 1
    assert set(store.roles) == {"customerProjectManager", "admin"}
    assert len(store.user_roles) == 1
    # The re-run re-checks the existing rows (get-or-create), never skips.
    assert store.get_role_calls == [
        "customerProjectManager",
        "admin",
        "customerProjectManager",
        "admin",
    ]
    pm_sub = cognito.users[PM_USERNAME]["sub"]
    assert store.get_user_role_calls == [
        (pm_sub, "role-customerProjectManager"),
        (pm_sub, "role-customerProjectManager"),
    ]


# --------------------------------------------- seeded admin system role (TM-1)

ADMIN_ROLE_TEXT = "Platform administrator — sees all customers and all admin APIs."


def test_seed_gives_admin_the_admin_system_role() -> None:
    """The seed writes the admin identity_role row as a system role (TM-1).

    The Role definitions screen cannot create an is_system row (POST /role
    omits is_system; the column defaults to false), so the seeded row is the
    only in-product way the list shows ``admin`` as a system role whose name is
    not editable.
    """
    cognito, sm, store = FakeCognito(), FakeSecretsManager(), FakeStore()
    _seed(cognito, sm, store)

    assert store.roles["admin"] == {
        "description": ADMIN_ROLE_TEXT,
        "is_system": True,
    }
    # No user-role membership for admin: admin authority is the admin Cognito
    # group claim, not an identity_user_role row.
    admin_sub = cognito.users[ADMIN_USERNAME]["sub"]
    assert all(user_id != admin_sub for user_id, _ in store.user_roles)
    # No new Cognito group: the admin group is declared by the Identity stack
    # and created by the seed's existing group loop.
    assert set(cognito.groups) == set(GROUPS)


def test_rerun_inserts_admin_role_once() -> None:
    """Re-running the seed inserts one admin row and corrects nothing."""
    cognito, sm, store = FakeCognito(), FakeSecretsManager(), FakeStore()
    _seed(cognito, sm, store)
    _seed(cognito, sm, store)

    admin_inserts = [row for row in store.role_inserts if row["name"] == "admin"]
    assert admin_inserts == [
        {"name": "admin", "description": ADMIN_ROLE_TEXT, "is_system": True}
    ]
    assert store.roles["admin"]["is_system"] is True
    assert store.role_updates == []


def test_existing_non_system_admin_role_is_corrected() -> None:
    """An existing non-system admin row converges to a system role (TM-1).

    Two seeds must leave ``admin`` as is_system = true with the canonical
    description; another existing non-system role is never touched.
    """
    cognito, sm, store = FakeCognito(), FakeSecretsManager(), FakeStore()
    # Simulate an admin row created earlier from the Role definitions screen
    # (POST /role omits is_system; the column default is false).
    store.roles["admin"] = {
        "description": "Created from the screen",
        "is_system": False,
    }
    store.roles["billingClerk"] = {"description": "Untouched", "is_system": False}

    _seed(cognito, sm, store)

    assert store.roles["admin"] == {
        "description": ADMIN_ROLE_TEXT,
        "is_system": True,
    }
    assert store.roles["billingClerk"] == {
        "description": "Untouched",
        "is_system": False,
    }
    # The existing admin row was corrected, not re-inserted.
    assert [row["name"] for row in store.role_inserts] == ["customerProjectManager"]
    assert store.role_updates == [
        {"name": "admin", "description": ADMIN_ROLE_TEXT, "is_system": True}
    ]


def test_dsql_ensure_system_role_inserts_absent_row_as_system(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GALAXY_DSQL_HOST", "dsql.seed.example")
    conn = FakeDsqlConnection(select_results=[None, None, ("role-id",)])
    store = DsqlSeedStore()
    store._conn = conn

    role_id = store.ensure_system_role("admin", ADMIN_ROLE_TEXT)

    assert role_id == "role-id"
    inserts = [
        (sql, params) for sql, params in conn.statements if sql.startswith("INSERT")
    ]
    assert inserts == [
        (
            (
                "INSERT INTO identity_role (name, description, is_system) "
                "VALUES (%s, %s, %s)"
            ),
            ("admin", ADMIN_ROLE_TEXT, True),
        )
    ]
    assert not any(sql.startswith("UPDATE") for sql, _ in conn.statements)


def test_dsql_ensure_system_role_corrects_existing_non_system_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GALAXY_DSQL_HOST", "dsql.seed.example")
    conn = FakeDsqlConnection(select_results=[("role-id", False)])
    store = DsqlSeedStore()
    store._conn = conn

    role_id = store.ensure_system_role("admin", ADMIN_ROLE_TEXT)

    assert role_id == "role-id"
    assert not any(sql.startswith("INSERT") for sql, _ in conn.statements)
    updates = [
        (sql, params) for sql, params in conn.statements if sql.startswith("UPDATE")
    ]
    assert updates == [
        (
            (
                "UPDATE identity_role SET is_system = true, description = %s "
                "WHERE name = %s AND is_system = false"
            ),
            (ADMIN_ROLE_TEXT, "admin"),
        )
    ]


def test_dsql_ensure_system_role_leaves_existing_system_row_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GALAXY_DSQL_HOST", "dsql.seed.example")
    conn = FakeDsqlConnection(select_results=[("role-id", True)])
    store = DsqlSeedStore()
    store._conn = conn

    role_id = store.ensure_system_role("admin", ADMIN_ROLE_TEXT)

    assert role_id == "role-id"
    assert not any(sql.startswith(("INSERT", "UPDATE")) for sql, _ in conn.statements)


# ------------------------------------------------------------- secret hygiene


def test_passwords_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    cognito, sm, store = FakeCognito(), FakeSecretsManager(), FakeStore()
    seed_logger = logging.getLogger("galaxy_seed.seed")
    seed_logger.addFilter(RedactionFilter())
    try:
        with caplog.at_level(logging.INFO):
            _seed(cognito, sm, store)
    finally:
        seed_logger.filters.remove(seed_logger.filters[-1])

    assert sm.secrets  # passwords were generated and stored
    for password in sm.secrets.values():
        assert password not in caplog.text


def test_passwords_never_in_cfn_response(monkeypatch: pytest.MonkeyPatch) -> None:
    import galaxy_seed.handler as handler_mod

    cognito, sm, store = FakeCognito(), FakeSecretsManager(), FakeStore()
    monkeypatch.setattr(handler_mod, "_clients", lambda: (cognito, sm, store))

    event = {
        "RequestType": "Create",
        "StackId": "stack-id",
        "RequestId": "request-id",
        "LogicalResourceId": "Seed",
        "ResourceProperties": {
            "UserPoolId": USER_POOL_ID,
            "AdminEmail": ADMIN_EMAIL,
            "PmEmail": PM_EMAIL,
        },
    }
    response = lambda_handler(event, None)

    assert response["Data"] == {"status": "seeded"}
    response_text = json.dumps(response)
    for password in sm.secrets.values():
        assert password not in response_text


def test_handler_delete_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    import galaxy_seed.handler as handler_mod

    # Delete must not build any client (no boto3 / DSQL).
    monkeypatch.setattr(
        handler_mod,
        "_clients",
        lambda: pytest.fail("Delete must not build clients"),
    )

    event = {
        "RequestType": "Delete",
        "StackId": "stack-id",
        "RequestId": "request-id",
        "LogicalResourceId": "Seed",
        "PhysicalResourceId": "seed",
        "ResourceProperties": {},
    }
    response = lambda_handler(event, None)

    assert response == {"PhysicalResourceId": "seed"}

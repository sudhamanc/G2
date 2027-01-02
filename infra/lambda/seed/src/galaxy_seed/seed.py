"""Seed orchestration (add-identity-access task 5.6).

Idempotent (get-or-create everywhere — re-runs never duplicate): provisions the
``admin``, ``customerProjectManager`` and ``orderOperations`` groups, an admin
user and a PM user (generated passwords → Secrets Manager, **group membership**
so tokens carry the ``cognito:groups`` claim, **activated for direct sign-in**,
status mirrored in DSQL), the five notification-suite fixture users
(add-notification-service; board m-1876 / m-1903 / m-2705 — see FIXTURE_USERS),
customers A and B, demo records for both, the PM→customer-A assignment, the
seeded project manager's ``customerProjectManager`` role record
(identity_role + identity_user_role, get-or-create; add-user-groups task 2.6),
and the seeded ``admin`` system role record (identity_role, is_system = true,
idempotent with existing-row convergence; TM-1).

Review fix ICA-01: without group membership the access tokens carry no
``cognito:groups`` claim and every role-keyed Cedar policy denies; without
activation (AdminCreateUser with a temporary password leaves the user
FORCE_CHANGE_PASSWORD) the hosted-UI/SRP sign-in hits the forced-password-change
challenge. The seed therefore adds each user to its group
(``AdminAddUserToGroup`` — idempotent) and completes activation
(``AdminSetUserPassword(Permanent=true)`` → CONFIRMED, immediate sign-in; the
exact sequence is verified against the AdminSetUserPassword API docs at build
time).

Secret hygiene (TM-06): generated passwords are written straight to Secrets
Manager and **never** logged, returned to CloudFormation, or echoed; the log path
runs redaction and the CFN response path runs ``assert_no_secrets``. On a re-run
the password is read back from Secrets Manager only to complete activation of a
user that is not yet CONFIRMED.

The Cognito, Secrets Manager and DSQL-store clients are injected (protocols) so
the logic is unit-testable with fakes — no AWS, no cluster required.
"""

from __future__ import annotations

import logging
import secrets as pysecrets
import string
from dataclasses import dataclass
from typing import Any, Protocol

from .secrets_guard import assert_no_secrets
from .store import SeedStore

logger = logging.getLogger(__name__)

__all__ = ["SeedError", "run_seed"]

#: The seeded role set (the TMF672 ``role`` resources map 1:1 to these groups).
#: ``orderOperations`` is get-or-created here too (the Identity stack also
#: declares it — both are idempotent): the seed must not race the stack's
#: declarative group when it adds the ops fixture user (board m-2705).
GROUPS = ("admin", "customerProjectManager", "orderOperations")

#: Seeded user usernames and the galaxy secret paths their passwords live at.
ADMIN_USERNAME = "galaxy-admin"
PM_USERNAME = "galaxy-pm"
ADMIN_SECRET_NAME = "galaxy/dev/identity/admin-user-password"
PM_SECRET_NAME = "galaxy/dev/identity/pm-user-password"

#: The five notification-suite fixture users (add-notification-service; board
#: m-1876 / m-1903 / m-2705 — the deploy-stage seeding the test suite's 9.3
#: email/in-app legs depend on). Seeded at deploy time so their emails land in
#: the identity-access ``identity_user`` mirror: the notifications recipient
#: resolution reads emails from the identity-access ``user`` resource only
#: (never Cognito attributes), and identity-access has no user-creation API —
#: the seed is the delivered user-creation path.
#:
#: Each entry is ``(username, mirror_email, group)``. ``pm-noemail`` is
#: deliberately WITHOUT a mirrored email (the in-app-only scenario): the
#: identity-access mirror (``email = NULL``) is the resolution's source of
#: truth, so a NULL mirrored email is exactly the "recipient without an
#: address on file" state the suite's in-app leg pins. The Cognito directory
#: still carries a placeholder email attribute for this user — the pool marks
#: ``email`` required AND immutable, and AdminCreateUser cannot omit a
#: required immutable attribute even with a temporary password (the API-docs
#: omission clause covers mutable required attributes only; verified against
#: the live pool, board m-2705 deploy failure). The placeholder is never read
#: for delivery (resolution reads the mirror only).
#:
#: Passwords are generated and stored at ``galaxy/dev/identity/fixture-
#: <username>-password`` (the same secret-hygiene path as the demo users);
#: the test suite reads them back at runtime, never hard-codes them.
FIXTURE_USERS: tuple[tuple[str, str | None, str], ...] = (
    ("pm-1", "pm-1@example.internal", "customerProjectManager"),
    ("pm-2", "pm-2@example.internal", "customerProjectManager"),
    ("pm-3", "pm-3@example.internal", "customerProjectManager"),
    ("ops-1", "ops-1@example.internal", "orderOperations"),
    ("pm-noemail", None, "customerProjectManager"),
)

#: The placeholder Cognito email attribute for ``pm-noemail`` (the pool marks
#: ``email`` required + immutable, so the directory attribute cannot be
#: omitted; the MIRROR carries NULL — see FIXTURE_USERS).
PM_NOEMAIL_COGNITO_EMAIL = "pm-noemail@example.internal"


def fixture_secret_name(username: str) -> str:
    """The galaxy secret path a fixture user's password lives at."""
    return f"galaxy/dev/identity/fixture-{username}-password"


#: Seeded user → Cognito group (ICA-01). Group membership is what populates the
#: ``cognito:groups`` claim on the access token; without it every role-keyed
#: Cedar policy denies.
USER_GROUPS: dict[str, str] = {
    ADMIN_USERNAME: "admin",
    PM_USERNAME: "customerProjectManager",
}

#: The Cognito ``UserStatus`` of a user who can sign in directly.
#: AdminCreateUser with a temporary password leaves the user
#: FORCE_CHANGE_PASSWORD; AdminSetUserPassword(Permanent=true) moves the user to
#: CONFIRMED (verified against the AdminSetUserPassword API docs at build time).
CONFIRMED_STATUS = "CONFIRMED"

#: The two seeded demo customers (customer_key, name).
CUSTOMERS = (("customer-a", "Customer A"), ("customer-b", "Customer B"))

#: The customer the PM is assigned to at seed time (the demo flips it to B).
ASSIGNED_CUSTOMER_KEY = "customer-a"

#: The TMF672 role record the seeded project manager holds (add-user-groups
#: task 2.6). The role name matches the Cognito group of the same name; the
#: identity_role / identity_user_role rows make
#: ``directory.is_active_project_manager`` true for galaxy-pm.
PROJECT_MANAGER_ROLE = "customerProjectManager"
PROJECT_MANAGER_ROLE_DESCRIPTION = (
    "Customer project manager — sees only assigned customers' data."
)

#: The platform administrator role record, seeded as a SYSTEM role (TM-1).
#: The Role definitions screen cannot create an is_system row (POST /role omits
#: is_system; the column defaults to false), and renaming the admin role record
#: would rename the backing Cognito ``admin`` group and remove the admin claim
#: from every administrator. No user-role membership is seeded: admin authority
#: is the ``admin`` Cognito group claim.
ADMIN_ROLE = "admin"
ADMIN_ROLE_DESCRIPTION = (
    "Platform administrator — sees all customers and all admin APIs."
)


class SeedError(Exception):
    """Raised when seeding fails. The message never carries a secret."""


class CognitoClient(Protocol):
    """The ``cognito-idp`` surface the seed uses (boto3-compatible)."""

    def list_groups(self, **kwargs: Any) -> dict[str, Any]: ...

    def create_group(self, **kwargs: Any) -> dict[str, Any]: ...

    def admin_get_user(self, **kwargs: Any) -> dict[str, Any]: ...

    def admin_create_user(self, **kwargs: Any) -> dict[str, Any]: ...

    def admin_add_user_to_group(self, **kwargs: Any) -> dict[str, Any]: ...

    def admin_set_user_password(self, **kwargs: Any) -> dict[str, Any]: ...


class SecretsManagerClient(Protocol):
    """The ``secretsmanager`` surface the seed uses (boto3-compatible)."""

    def describe_secret(self, **kwargs: Any) -> dict[str, Any]: ...

    def create_secret(self, **kwargs: Any) -> dict[str, Any]: ...

    def get_secret_value(self, **kwargs: Any) -> dict[str, Any]: ...


@dataclass(frozen=True)
class SeededUser:
    """A seeded directory user: ``sub``, Cognito status, and (on create) password."""

    sub: str
    #: The Cognito ``UserStatus`` observed at seed time.
    status: str
    #: The generated password — present only when this run created the user.
    password: str | None = None


def run_seed(
    cognito: CognitoClient,
    secretsmanager: SecretsManagerClient,
    store: SeedStore,
    *,
    user_pool_id: str,
    admin_email: str,
    pm_email: str,
) -> dict[str, str]:
    """Run the idempotent seed; return a small non-secret status summary."""
    for group in GROUPS:
        _get_or_create_group(cognito, user_pool_id=user_pool_id, group_name=group)

    admin = _get_or_create_user(
        cognito,
        secretsmanager,
        user_pool_id=user_pool_id,
        username=ADMIN_USERNAME,
        email=admin_email,
        secret_name=ADMIN_SECRET_NAME,
    )
    pm = _get_or_create_user(
        cognito,
        secretsmanager,
        user_pool_id=user_pool_id,
        username=PM_USERNAME,
        email=pm_email,
        secret_name=PM_SECRET_NAME,
    )

    # ICA-01 (group membership): AdminAddUserToGroup is idempotent — re-adding
    # an existing member is a no-op success — so re-runs never duplicate. The
    # membership is what populates the `cognito:groups` claim the role-keyed
    # Cedar policies read.
    for username, group in USER_GROUPS.items():
        cognito.admin_add_user_to_group(
            UserPoolId=user_pool_id, Username=username, GroupName=group
        )

    # ICA-01 (activation): complete the password flow so both users can sign in
    # directly (status CONFIRMED). A freshly created user carries its password;
    # a re-run reads it back from Secrets Manager (warn + skip when the secret
    # is gone — the password is unrecoverable from Cognito).
    _ensure_signin_ready(
        cognito,
        secretsmanager,
        user_pool_id=user_pool_id,
        username=ADMIN_USERNAME,
        secret_name=ADMIN_SECRET_NAME,
        user=admin,
    )
    _ensure_signin_ready(
        cognito,
        secretsmanager,
        user_pool_id=user_pool_id,
        username=PM_USERNAME,
        secret_name=PM_SECRET_NAME,
        user=pm,
    )

    # Directory status mirrors in DSQL (the TMF672-shaped `user` resource reads
    # these; Cognito remains the directory of record).
    store.mirror_user_status(admin.sub, admin_email, "active")
    store.mirror_user_status(pm.sub, pm_email, "active")

    # Notification-suite fixture users (board m-2705): the same get-or-create /
    # membership / activation / mirror path as the demo users. The mirror is
    # what the notifications recipient resolution reads (identity-access
    # ``user`` resource); ``pm-noemail`` mirrors with email = NULL (the
    # in-app-only scenario — see FIXTURE_USERS). The Cognito directory carries
    # a placeholder email attribute for pm-noemail (the pool marks email
    # required + immutable — the attribute cannot be omitted), but the mirror
    # is the resolution's source of truth, so the NULL mirror is what makes
    # the user in-app-only.
    for username, email, group in FIXTURE_USERS:
        secret_name = fixture_secret_name(username)
        cognito_email = email if email is not None else PM_NOEMAIL_COGNITO_EMAIL
        user = _get_or_create_user(
            cognito,
            secretsmanager,
            user_pool_id=user_pool_id,
            username=username,
            email=cognito_email,
            secret_name=secret_name,
        )
        cognito.admin_add_user_to_group(
            UserPoolId=user_pool_id, Username=username, GroupName=group
        )
        _ensure_signin_ready(
            cognito,
            secretsmanager,
            user_pool_id=user_pool_id,
            username=username,
            secret_name=secret_name,
            user=user,
        )
        store.mirror_user_status(user.sub, email, "active")

    # The seeded project manager's role record (add-user-groups task 2.6):
    # get-or-create the customerProjectManager identity_role row (is_system)
    # and galaxy-pm's identity_user_role membership — re-running inserts
    # nothing twice. No new Cognito group, no new user, galaxy-admin does not
    # get the role.
    role_id = store.get_or_create_role(
        PROJECT_MANAGER_ROLE,
        PROJECT_MANAGER_ROLE_DESCRIPTION,
        is_system=True,
    )
    store.get_or_create_user_role(pm.sub, role_id)

    # get-or-create the admin identity_role row as a SYSTEM role (TM-1): the
    # Role definitions screen cannot create an is_system row (POST /role omits
    # is_system; the column defaults to false), so the seeded row is the only
    # in-product way for the Role definitions list to show `admin` as a system
    # role whose name is not editable. No new group, user or user-role row:
    # admin authority is the Cognito group claim. ensure_system_role also
    # converges an existing non-system `admin` row to is_system = true.
    store.ensure_system_role(ADMIN_ROLE, ADMIN_ROLE_DESCRIPTION)

    for customer_key, name in CUSTOMERS:
        store.get_or_create_customer(customer_key, name)
        store.get_or_create_demo_record(
            customer_key,
            f"{name} demo record",
            {"customer": customer_key, "sample": True},
        )

    store.get_or_create_assignment(pm.sub, ASSIGNED_CUSTOMER_KEY)

    logger.info(
        "seed complete: groups=%s users=%s customers=%s",
        GROUPS,
        2 + len(FIXTURE_USERS),
        len(CUSTOMERS),
    )
    # Fail-closed guard: the summary returned to CloudFormation carries no secret.
    summary = {"status": "seeded"}
    assert_no_secrets(summary, context="seed response")
    return summary


# ---------------------------------------------------------------- groups


def _get_or_create_group(
    cognito: CognitoClient, *, user_pool_id: str, group_name: str
) -> None:
    listing = cognito.list_groups(UserPoolId=user_pool_id)
    for group in listing.get("Groups", []):
        if group.get("GroupName") == group_name:
            return
    cognito.create_group(UserPoolId=user_pool_id, GroupName=group_name)
    logger.info("created group: %s", group_name)


# ---------------------------------------------------------------- users


def _get_or_create_user(
    cognito: CognitoClient,
    secretsmanager: SecretsManagerClient,
    *,
    user_pool_id: str,
    username: str,
    email: str | None,
    secret_name: str,
) -> SeededUser:
    """Get-or-create a seeded user; return the directory user record.

    On create, a strong password is generated and written straight to Secrets
    Manager (never logged, never returned). AdminCreateUser with a temporary
    password leaves the user FORCE_CHANGE_PASSWORD; :func:`_ensure_signin_ready`
    completes the activation right after (ICA-01). On a re-run the user is found
    with its current status; if the secret were missing the password is
    unrecoverable (Cognito does not return it) and a warning is logged.

    ``email`` may be ``None`` (no email attribute on the directory user). The
    fixture path never passes ``None`` today: the pool marks ``email`` required
    + immutable, so ``pm-noemail`` gets a placeholder Cognito attribute
    (``PM_NOEMAIL_COGNITO_EMAIL``) while its MIRROR carries NULL — the mirror
    is the resolution's source of truth (board m-2705).
    """
    try:
        response = cognito.admin_get_user(UserPoolId=user_pool_id, Username=username)
    except Exception:  # noqa: BLE001 - AdminGetUser raises when the user is absent
        response = None

    if response is not None:
        # User exists (re-run): nothing is created. The password is unrecoverable
        # from Cognito, so if the secret were missing we can only warn.
        sub = _extract_sub(response)
        status = str(response.get("UserStatus", ""))
        if not _secret_exists(secretsmanager, secret_name):
            logger.warning(
                "user %s exists but secret %s is missing; password is unrecoverable "
                "(reset it via the console for the demo)",
                username,
                secret_name,
            )
        return SeededUser(sub=sub, status=status)

    password = _generate_password()
    attributes: list[dict[str, str]] = []
    if email is not None:
        attributes = [
            {"Name": "email", "Value": email},
            {"Name": "email_verified", "Value": "true"},
        ]
    created = cognito.admin_create_user(
        UserPoolId=user_pool_id,
        Username=username,
        TemporaryPassword=password,
        MessageAction="SUPPRESS",
        UserAttributes=attributes,
    )
    sub = _extract_sub(created)
    _create_secret(secretsmanager, secret_name=secret_name, password=password)
    logger.info("created user: %s (password stored in Secrets Manager)", username)
    # AdminCreateUser with a temporary password leaves the user
    # FORCE_CHANGE_PASSWORD; _ensure_signin_ready sets the same password
    # permanently (CONFIRMED, direct sign-in) right after (ICA-01).
    return SeededUser(sub=sub, status="FORCE_CHANGE_PASSWORD", password=password)


def _ensure_signin_ready(
    cognito: CognitoClient,
    secretsmanager: SecretsManagerClient,
    *,
    user_pool_id: str,
    username: str,
    secret_name: str,
    user: SeededUser,
) -> None:
    """Ensure the user can sign in directly (Cognito status CONFIRMED).

    AdminCreateUser with a temporary password leaves the user
    FORCE_CHANGE_PASSWORD — the hosted-UI/SRP sign-in would hit the
    forced-password-change challenge and no token (with its ``cognito:groups``
    claim) would ever be issued. ``AdminSetUserPassword(Permanent=true)`` sets
    the same password permanently and moves the user to CONFIRMED — immediate
    sign-in (sequence verified against the AdminSetUserPassword API docs at
    build time; ICA-01).

    A freshly created user carries its generated password. On a re-run the
    password is read back from Secrets Manager; when the secret is gone the
    password is unrecoverable and the user is left as-is with a warning (reset
    it via the console for the demo). A failure of the activation call on a
    freshly created user propagates — the custom resource fails, CloudFormation
    rolls back, and the re-deploy retries activation (the secret exists by
    then), so the failure is never silent.
    """
    if user.status == CONFIRMED_STATUS:
        return

    password = user.password
    if password is None:
        password = _read_secret_password(secretsmanager, secret_name)
        if password is None:
            logger.warning(
                "user %s is not confirmed and secret %s is missing; cannot "
                "activate (reset the password via the console for the demo)",
                username,
                secret_name,
            )
            return

    cognito.admin_set_user_password(
        UserPoolId=user_pool_id,
        Username=username,
        Password=password,
        Permanent=True,
    )
    logger.info("activated user for direct sign-in: %s", username)


def _extract_sub(response: dict[str, Any]) -> str:
    """Pull the ``sub`` out of an AdminGetUser / AdminCreateUser response."""
    attributes = response.get("UserAttributes") or response.get("User", {}).get(
        "Attributes", []
    )
    for attribute in attributes:
        if attribute.get("Name") == "sub":
            return str(attribute.get("Value"))
    raise SeedError("Cognito response carried no sub")


def _generate_password() -> str:
    """A strong password satisfying the pool policy (upper + lower + digit + symbol)."""
    upper, lower = string.ascii_uppercase, string.ascii_lowercase
    digits, symbols = string.digits, "!@#$%^&*()-_=+"
    alphabet = upper + lower + digits + symbols
    rng = pysecrets.SystemRandom()
    chars = [
        pysecrets.choice(upper),
        pysecrets.choice(lower),
        pysecrets.choice(digits),
        pysecrets.choice(symbols),
    ]
    chars += [pysecrets.choice(alphabet) for _ in range(20)]
    rng.shuffle(chars)
    return "".join(chars)


# ---------------------------------------------------------------- secrets


def _secret_exists(secretsmanager: SecretsManagerClient, secret_name: str) -> bool:
    try:
        secretsmanager.describe_secret(SecretId=secret_name)
        return True
    except Exception:  # noqa: BLE001 - any describe failure ⇒ treat as absent
        return False


def _read_secret_password(
    secretsmanager: SecretsManagerClient, secret_name: str
) -> str | None:
    """Read a seeded user's password back from Secrets Manager (re-run activation).

    Returns ``None`` when the secret is absent or carries no string value. The
    password is used only for the ``AdminSetUserPassword`` call — never logged,
    never returned (TM-06).
    """
    try:
        response = secretsmanager.get_secret_value(SecretId=secret_name)
    except Exception:  # noqa: BLE001 - any get failure ⇒ treat as absent
        return None
    secret_string = response.get("SecretString")
    return str(secret_string) if secret_string else None


def _create_secret(
    secretsmanager: SecretsManagerClient, *, secret_name: str, password: str
) -> None:
    secretsmanager.create_secret(
        Name=secret_name,
        SecretString=password,
        Description=f"Galaxy seeded user password ({secret_name})",
    )
    # The password is now in Secrets Manager; never log or return it.

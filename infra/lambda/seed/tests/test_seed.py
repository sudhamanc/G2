"""Unit tests for the seed custom resource (add-identity-access task 5.6).

Proves the task's verify criteria with fakes (no AWS, no DSQL cluster):
- re-running the seed creates no duplicates (get-or-create everywhere);
- generated passwords never appear in logs or the CFN response (TM-06 / T-17).
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

from galaxy_seed.handler import lambda_handler
from galaxy_seed.secrets_guard import RedactionFilter
from galaxy_seed.seed import (
    ADMIN_SECRET_NAME,
    ADMIN_USERNAME,
    CUSTOMERS,
    GROUPS,
    PM_SECRET_NAME,
    PM_USERNAME,
    run_seed,
)

USER_POOL_ID = "us-east-2_pool123"
ADMIN_EMAIL = "admin@galaxy-dev.example"
PM_EMAIL = "pm@galaxy-dev.example"


class FakeCognito:
    """In-memory ``cognito-idp`` fake recording every call."""

    def __init__(self) -> None:
        self.groups: list[str] = []
        self.users: dict[str, dict[str, str]] = {}
        self.create_group_calls: list[dict[str, Any]] = []
        self.create_user_calls: list[dict[str, Any]] = []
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
        return {
            "UserAttributes": [
                {"Name": "sub", "Value": user["sub"]},
                {"Name": "email", "Value": user["email"]},
            ]
        }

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
        self.users[username] = {"sub": sub, "email": str(email)}
        return {"User": {"Attributes": [{"Name": "sub", "Value": sub}]}}


class FakeSecretsManager:
    """In-memory ``secretsmanager`` fake recording every call."""

    def __init__(self) -> None:
        self.secrets: dict[str, str] = {}
        self.create_calls: list[dict[str, Any]] = []

    def describe_secret(self, **kwargs: Any) -> dict[str, Any]:
        name = str(kwargs["SecretId"])
        if name not in self.secrets:
            raise ValueError("ResourceNotFoundException: secret not found")
        return {"Name": name}

    def create_secret(self, **kwargs: Any) -> dict[str, Any]:
        self.create_calls.append(kwargs)
        self.secrets[str(kwargs["Name"])] = str(kwargs["SecretString"])
        return {"Name": kwargs["Name"]}


class FakeStore:
    """In-memory :class:`SeedStore` fake (dicts keyed by natural key)."""

    def __init__(self) -> None:
        self.customers: dict[str, str] = {}
        self.records: dict[tuple[str, str], dict[str, Any]] = {}
        self.assignments: dict[tuple[str, str], bool] = {}
        self.users: dict[str, dict[str, str]] = {}

    def get_or_create_customer(self, customer_key: str, name: str) -> None:
        self.customers.setdefault(customer_key, name)

    def get_or_create_demo_record(
        self, customer_key: str, title: str, payload: dict[str, Any]
    ) -> None:
        self.records.setdefault((customer_key, title), payload)

    def get_or_create_assignment(self, user_id: str, customer_key: str) -> None:
        self.assignments.setdefault((user_id, customer_key), True)

    def mirror_user_status(self, user_id: str, email: str | None, status: str) -> None:
        self.users[user_id] = {"email": str(email), "status": status}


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
    }
    assert set(sm.secrets) == {ADMIN_SECRET_NAME, PM_SECRET_NAME}
    assert set(store.customers) == {key for key, _ in CUSTOMERS}
    assert len(store.records) == len(CUSTOMERS)
    assert len(store.assignments) == 1
    assert len(store.users) == 2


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

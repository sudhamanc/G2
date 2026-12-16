"""Task 6.1/6.2 — the Cosmos profile, the seeded catalog and the CFN seed
handler."""

from __future__ import annotations

from typing import Any

import boto3
import pytest
from fulfillment_core.profile import VendorProfile, WorkTypeDef
from fulfillment_core.seed_data import default_config
from fulfillment_core.store import FulfillmentStore
from moto import mock_aws

from cosmos_simulator.profile import COSMO_PROFILE
from cosmos_simulator.seed import seed_all
from cosmos_simulator.seed_function import lambda_handler

TABLE = "cosmos-simulator-state-test"


def _table() -> Any:
    resource = boto3.resource("dynamodb", region_name="us-east-2")
    resource.create_table(
        TableName=TABLE,
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    return FulfillmentStore(TABLE, resource=resource)


def test_profile_validated_at_import() -> None:
    # The profile validates at import (module load already ran it); a bad
    # progression fails at import.
    bad = VendorProfile(
        system_id="x",
        resource_name="workOrder",
        collection_key="workOrders",
        cancel_collection_key="workOrderCancellations",
        id_prefix="wo-",
        status_vocabulary=COSMO_PROFILE.status_vocabulary,
        failure_error_code="FULFILLMENT_FAILED",
        work_types=(
            WorkTypeDef(
                name="bad",
                kind="activate",
                service_category="x",
                status_progression=("received", "completed"),  # does not start pending
                step_durations_ms=(0, 1000),
                description="bad",
            ),
        ),
    )
    with pytest.raises(ValueError):
        bad.validate()


def test_seeded_catalog_counts() -> None:
    # Cosmos: 6 work types (OTT-security + third-party × activation/
    # termination/amend), including the walking-skeleton demo type.
    assert len(COSMO_PROFILE.work_types) == 6
    names = {definition.name for definition in COSMO_PROFILE.work_types}
    assert "ott-security-activation" in names
    assert {"ott-security-termination", "ott-security-amend"} <= names
    assert {
        "third-party-activation",
        "third-party-termination",
        "third-party-amend",
    } <= names
    for definition in COSMO_PROFILE.work_types:
        assert definition.status_progression[0] == "pending"
        assert definition.status_progression[-1] in ("completed", "failed", "cancelled")
        assert 9000 <= definition.step_durations_ms[-1] <= 13000  # demo pacing


def test_seed_get_or_create_never_overwrites_config() -> None:
    with mock_aws():
        store = _table()
        # First seed creates the config.
        summary = seed_all(store)
        assert summary.config_created is True
        assert summary.work_types == 6 and summary.scenarios == 6
        # An operator's configuration survives a re-seed (redeploy).
        store.update_config({"scenario": "timeout", "seed": "operator-seed"})
        summary = seed_all(store)
        assert summary.config_created is False
        config = store.get_config()
        assert config is not None
        assert config["scenario"] == "timeout"
        assert config["seed"] == "operator-seed"


def test_seed_function_cfn_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    with mock_aws():
        _table()
        # The handler builds its own boto3 resource — pin the region (the
        # production Lambda runs in us-east-2; moto tables are per-region).
        monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-2")
        monkeypatch.setenv("SIM_STATE_TABLE_NAME", TABLE)
        # Create: runs the get-or-create seed.
        response = lambda_handler(
            {"RequestType": "Create", "PhysicalResourceId": None}, None
        )
        assert response["PhysicalResourceId"] == "cosmos-simulator-seed"
        assert response["Data"]["workTypesSeeded"] == 6
        # Delete: a no-op (the seeded items go with the table).
        response = lambda_handler(
            {"RequestType": "Delete", "PhysicalResourceId": "x"}, None
        )
        assert response["PhysicalResourceId"] == "x"


def test_default_config_fail_safe() -> None:
    config = default_config()
    assert config["scenario"] == "happy-path"
    assert config["seed"] == "demo-seed-1"
    assert config["callbackUrl"] is None  # the fail-safe default
    assert config["timeoutHoldMs"] == 20000

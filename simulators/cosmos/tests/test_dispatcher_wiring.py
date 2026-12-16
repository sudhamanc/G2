"""The Cosmos callback-dispatcher Lambda wiring (thin shell over the shared
engine — design §4/§10).

``cosmos_simulator.dispatcher.handler`` is the callback dispatcher's Lambda
entry point (the SQS fast lane + the Scheduler backstop over one idempotent
delivery path, ADR-0021). The conformance suite exercises the engine's
``build_dispatcher``; this test exercises the **shell's** handler — proving
the shell is wired to the engine with the Cosmos profile (the backstop
delivery runs end to end through ``cosmos_simulator.dispatcher.handler``).
"""

from __future__ import annotations

import json
from typing import Any
from unittest import mock

import boto3
from fulfillment_core import deps
from fulfillment_core.accept import accept_work
from fulfillment_core.seed_data import default_config
from fulfillment_core.store import FulfillmentStore
from moto import mock_aws

from cosmos_simulator import dispatcher as dispatcher_module
from cosmos_simulator.profile import COSMO_PROFILE
from cosmos_simulator.seed import seed_all

TABLE = "cosmos-simulator-dispatcher-test"
CALLBACK_URL = "https://hub.example.com/callbacks/cosmos"
NOW_MS = 1_700_000_000_000


class _FakeOpener:
    """The callback HTTP transport seam: records every request."""

    def __init__(self, status: int = 200) -> None:
        self.status = status
        self.requests: list[Any] = []

    def open(self, request: Any, timeout: float | None = None) -> Any:
        self.requests.append(request)

        class _Response:
            status = self.status

            def __enter__(self) -> _Response:  # noqa: PYI034
                return self

            def __exit__(self, *args: object) -> None:
                return None

        return _Response()


def _setup_store() -> FulfillmentStore:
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
            {"AttributeName": "GSI1PK", "AttributeType": "S"},
            {"AttributeName": "GSI1SK", "AttributeType": "S"},
            {"AttributeName": "GSI2PK", "AttributeType": "S"},
            {"AttributeName": "GSI2SK", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "records-by-time",
                "KeySchema": [
                    {"AttributeName": "GSI1PK", "KeyType": "HASH"},
                    {"AttributeName": "GSI1SK", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
            {
                "IndexName": "callbacks-due",
                "KeySchema": [
                    {"AttributeName": "GSI2PK", "KeyType": "HASH"},
                    {"AttributeName": "GSI2SK", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            },
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    store = FulfillmentStore(TABLE, resource=resource)
    store.put_config_if_absent(default_config())
    seed_all(store)
    deps.set_store(store)
    deps.set_url_validator(lambda url: None)
    return store


def test_dispatcher_backstop_delivers_via_shell_handler() -> None:
    """The shell's ``dispatcher.handler`` (the callback Lambda entry point)
    runs the Scheduler backstop delivery with the Cosmos profile: a due work's
    callback is delivered (the shell is wired to the engine), the body is the
    vendor work resource with the ``workOrderId`` at the root, and the work is
    marked delivered."""
    with mock_aws():
        store = _setup_store()
        store.update_config(
            {"callbackUrl": CALLBACK_URL, "callbackDelayMs": 20 * 60 * 1000}
        )
        outcome = accept_work(
            COSMO_PROFILE,
            store,
            body={
                "workType": "ott-security-activation",
                "orderItemRef": "oi-1",
                "siteRef": "site-a",
            },
            idempotency_key="disp-1",
            correlation_id="corr-disp",
            config=store.get_config(),
            now_ms=NOW_MS,
        )
        assert outcome.status == 201
        work_id = outcome.body["workOrderId"]
        work = store.get_work(work_id)
        assert work is not None
        due = int(work["outcomePlan"]["callbackDueAtMs"])
        # The backstop clock is past the due time.
        deps.set_clock(lambda: due + 1000)
        opener = _FakeOpener(status=200)
        with (
            mock.patch("urllib.request.build_opener", return_value=opener),
            mock.patch(
                "fulfillment_core.callback._registry_callback_secret",
                return_value="shell-test-hmac",
            ),
        ):
            # The SHELL's handler (the Lambda entry point), empty payload =
            # the Scheduler backstop shape.
            response = dispatcher_module.handler({}, None)
        assert response == {"batchItemFailures": []}
        assert len(opener.requests) == 1
        body = json.loads(opener.requests[0].data.decode())
        assert body["workOrderId"] == work_id  # the Cosmos voice
        assert body["status"] == "completed"
        delivered = store.get_work(work_id)
        assert delivered is not None and delivered["callbackState"] == "delivered"
        deps.reset()


def test_dispatcher_sqs_batch_shape_via_shell_handler() -> None:
    """The shell's ``dispatcher.handler`` also handles the SQS fast-lane batch
    shape (``{workId}`` messages): an early message (before the due time) is
    absorbed by the M-1 re-check — no POST, the work stays scheduled."""
    with mock_aws():
        store = _setup_store()
        store.update_config({"callbackUrl": CALLBACK_URL, "callbackDelayMs": 5000})
        outcome = accept_work(
            COSMO_PROFILE,
            store,
            body={
                "workType": "ott-security-activation",
                "orderItemRef": "oi-1",
                "siteRef": "site-a",
            },
            idempotency_key="disp-2",
            correlation_id=None,
            config=store.get_config(),
            now_ms=NOW_MS,
        )
        assert outcome.status == 201
        work_id = outcome.body["workOrderId"]
        work = store.get_work(work_id)
        assert work is not None
        due = int(work["outcomePlan"]["callbackDueAtMs"])
        deps.set_clock(lambda: due - 1)  # the early message
        opener = _FakeOpener(status=200)
        event = {"Records": [{"body": json.dumps({"workId": work_id})}]}
        with (
            mock.patch("urllib.request.build_opener", return_value=opener),
            mock.patch(
                "fulfillment_core.callback._registry_callback_secret",
                return_value="shell-test-hmac",
            ),
        ):
            response = dispatcher_module.handler(event, None)
        assert response == {"batchItemFailures": []}
        assert opener.requests == []  # the M-1 re-check: no POST
        scheduled = store.get_work(work_id)
        assert scheduled is not None and scheduled["callbackState"] == "scheduled"
        deps.reset()

"""The conformance suite (design §4 parity tests — task 6.3).

``run_conformance(profile)`` returns the ~40 behavioral tests every
fulfillment simulator must pass — accept/idempotency/concurrency, the six
scenarios, materialization, the cancellation matrix, config guards, delivery
marks, history and the auth matrix. Each shell's pytest imports and runs the
suite with its own profile: **one suite, two voices — a shell that diverges
fails**.

The suite is self-contained (it creates its own moto environment per test),
so a shell can load it from any import path.
"""

from __future__ import annotations

import json
import urllib.error
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import boto3
from botocore.exceptions import ClientError
from moto import mock_aws

from fulfillment_core import deps
from fulfillment_core.accept import accept_work, cancel_work_order, work_resource
from fulfillment_core.callback import deliver_work
from fulfillment_core.dispatch import build_dispatcher
from fulfillment_core.errors import VendorApiError
from fulfillment_core.history import (
    get_work_record,
    list_work_records,
    put_config,
    reset,
    seed,
)
from fulfillment_core.materialize import materialize
from fulfillment_core.profile import VendorProfile
from fulfillment_core.router import build_router, reset_api_key_cache
from fulfillment_core.seed_data import default_config
from fulfillment_core.store import FulfillmentStore, epoch_ms_now

__all__ = ["run_conformance"]

TABLE = "fulfillment-conformance-state"
CALLBACK_URL = "https://hub.example.com/callbacks/cosmos"
API_KEY = "test-conformance-api-key"
API_KEY_SECRET = "galaxy/dev/conformance-simulator/api-key"


def _create_table(resource: Any) -> Any:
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
    return resource.Table(TABLE)


class _FakeOpener:
    def __init__(self, *, status: int = 200, error: Exception | None = None) -> None:
        self.status = status
        self.error = error
        self.requests: list[Any] = []

    def open(self, request: Any, timeout: float | None = None) -> Any:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        if self.status >= 400:
            raise urllib.error.HTTPError(
                request.full_url,
                self.status,
                "error",
                {},
                None,  # type: ignore[arg-type]
            )

        class _Response:
            status = self.status

            def __enter__(self) -> _Response:  # noqa: PYI034
                return self

            def __exit__(self, *args: object) -> None:
                return None

        return _Response()


@contextmanager
def _env(profile: VendorProfile, **config_overrides: Any) -> Iterator[FulfillmentStore]:
    """A moto-backed, seeded environment for one test."""
    with mock_aws():
        resource = boto3.resource("dynamodb", region_name="us-east-2")
        _create_table(resource)
        store = FulfillmentStore(TABLE, resource=resource)
        store.put_config_if_absent(default_config())
        seed(store, profile, default_config=default_config())
        # The delivery tests need a callback endpoint (the fail-safe default
        # is null → suppressed); tests that assert suppression set it null.
        store.update_config({"callbackUrl": CALLBACK_URL})
        if config_overrides:
            store.update_config(config_overrides)
        deps.set_store(store)
        deps.set_url_validator(lambda url: None)
        reset_api_key_cache()
        try:
            yield store
        finally:
            deps.reset()


def _body(profile: VendorProfile, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "workType": profile.work_types[0].name,
        "orderItemRef": "oi-1",
        "siteRef": "site-a",
        "parameters": {"package": "security-pro"},
    }
    body.update(overrides)
    return body


def _accept(
    profile: VendorProfile, store: FulfillmentStore, key: str, **overrides: Any
) -> dict[str, Any]:
    outcome = accept_work(
        profile,
        store,
        body=_body(profile, **overrides),
        idempotency_key=key,
        correlation_id="corr-1",
        config=store.get_config() or default_config(),
        now_ms=epoch_ms_now(),
    )
    assert outcome.status == 201
    return outcome.body


def _deliver(
    profile: VendorProfile,
    store: FulfillmentStore,
    work_id: str,
    *,
    status: int = 200,
    now_ms: int | None = None,
) -> str:
    work = store.get_work(work_id)
    assert work is not None
    due = int(work["outcomePlan"]["callbackDueAtMs"])
    opener = _FakeOpener(status=status)
    result = deliver_work(
        profile,
        store,
        work_id,
        now_ms=now_ms if now_ms is not None else due + 1000,
        opener=opener,
        secret_provider=lambda: "conformance-hmac",
        url_validator=lambda url: None,
    )
    return result.state


def run_conformance(profile: VendorProfile) -> list[tuple[str, Callable[[], None]]]:
    """The ~40 behavioral tests for one profile: ``(name, test_fn)`` pairs."""

    ref = profile.external_ref_field  # workOrderId | provisioningJobId

    # -- 1. acceptance and idempotency ---------------------------------------

    def accept_returns_201_with_external_ref() -> None:
        with _env(profile) as store:
            body = _accept(profile, store, "cf-accept-1")
            assert body[ref].startswith(profile.id_prefix)
            assert body["status"] == "pending"
            assert body["correlationId"] == "corr-1"
            assert len(store.scan_works()) == 1

    def same_key_replay_returns_original() -> None:
        with _env(profile) as store:
            first = _accept(profile, store, "cf-replay-1")
            second = _accept(profile, store, "cf-replay-1")
            assert second == first
            assert len(store.scan_works()) == 1

    def concurrent_same_key_one_winner() -> None:
        with _env(profile) as store:
            first = _accept(profile, store, "cf-concurrent-1")
            # The conditional IDEM# put: a second transaction for the key
            # fails (TransactionCanceledException — the real shape).
            try:
                store.transact_accept(
                    work_item={
                        "pk": "WORK#wo-other",
                        "sk": "WORK",
                        "callbackState": "scheduled",
                    },
                    record_item={"pk": "RECORD#wo-other", "sk": "RECORD"},
                    index_item={"pk": "WORKIDX#oi-1", "sk": "wo-other"},
                    idem_item={
                        "pk": "IDEM#cf-concurrent-1",
                        "sk": "IDEM",
                        "operation": "accept",
                    },
                )
            except ClientError as exc:
                assert exc.response["Error"]["Code"] in (
                    "TransactionCanceledException",
                    "ConditionalCheckFailedException",
                )
            else:  # pragma: no cover — the guard must fire
                raise AssertionError("the conditional IDEM# put did not fire")
            replay = _accept(profile, store, "cf-concurrent-1")
            assert replay == first

    def distinct_keys_distinct_works() -> None:
        with _env(profile) as store:
            a = _accept(profile, store, "cf-distinct-a")
            b = _accept(profile, store, "cf-distinct-b")
            assert a[ref] != b[ref]
            assert len(store.scan_works()) == 2

    def missing_site_ref_400_no_work() -> None:
        with _env(profile) as store:
            try:
                accept_work(
                    profile,
                    store,
                    body={
                        "workType": profile.work_types[0].name,
                        "orderItemRef": "oi-1",
                    },
                    idempotency_key="cf-missing-site",
                    correlation_id=None,
                    config=store.get_config() or default_config(),
                    now_ms=epoch_ms_now(),
                )
            except VendorApiError as exc:
                assert exc.code == "INVALID_REQUEST" and "siteRef" in exc.reason
            else:  # pragma: no cover
                raise AssertionError("missing siteRef was accepted")
            assert store.scan_works() == []
            assert store.get_idem("cf-missing-site") is None

    def unknown_work_type_400() -> None:
        with _env(profile) as store:
            try:
                accept_work(
                    profile,
                    store,
                    body=_body(profile, workType="nope"),
                    idempotency_key="cf-unknown-type",
                    correlation_id=None,
                    config=store.get_config() or default_config(),
                    now_ms=epoch_ms_now(),
                )
            except VendorApiError as exc:
                assert exc.code == "INVALID_REQUEST" and "workType" in exc.reason
            else:  # pragma: no cover
                raise AssertionError("unknown workType was accepted")
            assert store.scan_works() == []

    def failed_accept_does_not_consume_key() -> None:
        with _env(profile) as store:
            try:
                accept_work(
                    profile,
                    store,
                    body=_body(profile, siteRef=""),
                    idempotency_key="cf-not-consumed",
                    correlation_id=None,
                    config=store.get_config() or default_config(),
                    now_ms=epoch_ms_now(),
                )
            except VendorApiError:
                pass
            assert store.get_idem("cf-not-consumed") is None
            body = _accept(profile, store, "cf-not-consumed")
            assert body[ref]

    def cross_operation_key_reuse_400() -> None:
        with _env(profile) as store:
            accepted = _accept(profile, store, "cf-cross-op")
            try:
                cancel_work_order(
                    profile,
                    store,
                    body={ref: accepted[ref]},
                    idempotency_key="cf-cross-op",
                    now_ms=epoch_ms_now(),
                )
            except VendorApiError as exc:
                assert exc.code == "INVALID_REQUEST"
            else:  # pragma: no cover
                raise AssertionError("cross-operation key reuse was accepted")

    # -- 2. the six scenarios ---------------------------------------------------

    def happy_path_full_progression() -> None:
        with _env(profile) as store:
            body = _accept(profile, store, "cf-happy-1")
            work = store.get_work(body[ref])
            assert work is not None
            plan = work["outcomePlan"]
            assert plan["finalOutcome"] == "completed"
            now = epoch_ms_now()
            assert materialize(work, now) == "pending"
            assert materialize(work, int(plan["terminalAtMs"])) == "completed"
            # Plausible transitions only — never skipping a state.
            statuses = [
                materialize(work, int(t["plannedAtMs"])) for t in plan["transitions"]
            ]
            assert statuses == list(profile.work_types[0].status_progression)

    def partial_failure_pinned_site_mix() -> None:
        with _env(profile, scenario="partial-failure") as store:
            outcomes = {}
            for site in ("site-c", "site-a", "site-b"):  # arrival order varies
                body = _accept(profile, store, f"cf-partial-{site}", siteRef=site)
                work = store.get_work(body[ref])
                assert work is not None
                outcomes[site] = work["outcomePlan"]["finalOutcome"]
            # The pinned demo-seed-1 mix (threshold 0.5): site-a and site-b
            # complete, site-c fails — stable per site, arrival-order free.
            assert outcomes == {
                "site-a": "completed",
                "site-b": "completed",
                "site-c": "failed",
            }

    def timeout_persists_before_hold_and_retry_returns_original() -> None:
        with _env(profile, scenario="timeout") as store:
            holds: list[float] = []
            deps.set_sleeper(lambda seconds: holds.append(seconds))
            body = _accept(profile, store, "cf-timeout-1")
            # Persist-before-hold: the work + IDEM# exist before the hold.
            assert store.get_work(body[ref]) is not None
            assert store.get_idem("cf-timeout-1") is not None
            replay = _accept(profile, store, "cf-timeout-1")
            assert replay == body
            # The hold applies to new accepts only — the replay path adds none.
            assert len(holds) == 1

    def late_callback_unbounded_delay_backstop_only() -> None:
        with _env(
            profile, scenario="late-callback", callbackDelayMs=20 * 60 * 1000
        ) as store:
            body = _accept(profile, store, "cf-late-1")
            work = store.get_work(body[ref])
            assert work is not None
            due = int(work["outcomePlan"]["callbackDueAtMs"])
            # Beyond the 900 s fast-lane ceiling: no message; the backstop
            # scan owns it (due-and-undelivered of ANY delay size).
            assert due - epoch_ms_now() > 900 * 1000
            due_works = store.query_callbacks_due(due + 1000)
            assert any(item["workId"] == body[ref] for item in due_works)

    def rejection_after_accept_fails_in_flight() -> None:
        with _env(profile, scenario="rejection-after-accept") as store:
            body = _accept(profile, store, "cf-reject-1")
            work = store.get_work(body[ref])
            assert work is not None
            plan = work["outcomePlan"]
            assert plan["finalOutcome"] == "failed"
            assert plan["outcomeError"]["code"] == profile.failure_error_code
            # The failure rides the work resource (never an API rejection).
            resource = work_resource(profile, work, int(plan["terminalAtMs"]))
            assert resource["status"] == "failed"
            assert resource["error"]["code"] == profile.failure_error_code

    def fail_first_503_then_accept() -> None:
        with _env(profile, scenario="fail-first-succeeds-on-retry") as store:
            config = store.get_config() or default_config()
            try:
                accept_work(
                    profile,
                    store,
                    body=_body(profile),
                    idempotency_key="cf-failfirst-1",
                    correlation_id=None,
                    config=config,
                    now_ms=epoch_ms_now(),
                )
            except VendorApiError as exc:
                assert exc.code == "TEMPORARILY_UNAVAILABLE"
            else:  # pragma: no cover
                raise AssertionError("the first sighting was not rejected")
            assert store.get_idem("cf-failfirst-1") is None  # key not consumed
            body = _accept(profile, store, "cf-failfirst-1")
            assert body[ref]

    def failure_rate_overlay_rejects_without_poisoning_key() -> None:
        with _env(profile, failureRate=100) as store:
            try:
                accept_work(
                    profile,
                    store,
                    body=_body(profile),
                    idempotency_key="cf-failrate-1",
                    correlation_id=None,
                    config=store.get_config() or default_config(),
                    now_ms=epoch_ms_now(),
                )
            except VendorApiError as exc:
                assert exc.code == "TEMPORARILY_UNAVAILABLE"
            else:  # pragma: no cover
                raise AssertionError("the overlay did not reject")
            assert store.get_idem("cf-failrate-1") is None
            assert store.scan_works() == []

    # -- 3. materialization -------------------------------------------------------

    def materialization_never_skips_and_cancel_wins() -> None:
        with _env(profile) as store:
            body = _accept(profile, store, "cf-materialize-1")
            work = store.get_work(body[ref])
            assert work is not None
            plan = work["outcomePlan"]
            seen = [
                materialize(work, int(plan["terminalAtMs"]) - 5000 + i * 500)
                for i in range(12)
            ]
            order = list(profile.work_types[0].status_progression)
            indexes = [order.index(s) for s in seen if s in order]
            assert indexes == sorted(indexes)
            # Cancellation wins any time pre-terminal.
            cancelled = dict(work, cancelledAt=epoch_ms_now())
            assert materialize(cancelled, epoch_ms_now() + 10**9) == "cancelled"

    def callback_due_never_before_terminal() -> None:
        with _env(profile) as store:
            body = _accept(profile, store, "cf-due-1")
            work = store.get_work(body[ref])
            assert work is not None
            plan = work["outcomePlan"]
            assert int(plan["callbackDueAtMs"]) >= int(plan["terminalAtMs"])

    # -- 4. the cancellation matrix -------------------------------------------------

    def cancel_in_flight_200_suppresses_callback() -> None:
        with _env(profile) as store:
            body = _accept(profile, store, "cf-cancel-1")
            outcome = cancel_work_order(
                profile,
                store,
                body={ref: body[ref]},
                idempotency_key="cf-cancel-1-op",
                now_ms=epoch_ms_now(),
            )
            assert outcome.status == 200
            assert outcome.body["status"] == "cancelled"
            work = store.get_work(body[ref])
            assert work is not None and work["callbackState"] == "suppressed"

    def cancel_completed_409_naming_state() -> None:
        with _env(profile) as store:
            body = _accept(profile, store, "cf-cancel-2")
            work = store.get_work(body[ref])
            assert work is not None
            terminal_at = int(work["outcomePlan"]["terminalAtMs"])
            try:
                cancel_work_order(
                    profile,
                    store,
                    body={ref: body[ref]},
                    idempotency_key="cf-cancel-2-op",
                    now_ms=terminal_at + 1000,
                )
            except VendorApiError as exc:
                assert exc.code == "STATE_CONFLICT"
                assert "completed" in exc.reason
            else:  # pragma: no cover
                raise AssertionError("cancelling completed work was accepted")
            after = store.get_work(body[ref])
            assert after is not None and after.get("cancelledAt") is None

    def cancel_unknown_404() -> None:
        with _env(profile) as store:
            try:
                cancel_work_order(
                    profile,
                    store,
                    body={ref: f"{profile.id_prefix}nope"},
                    idempotency_key="cf-cancel-3-op",
                    now_ms=epoch_ms_now(),
                )
            except VendorApiError as exc:
                assert exc.code == "NOT_FOUND"
            else:  # pragma: no cover
                raise AssertionError("unknown ref was accepted")

    def cancel_missing_work_ref_400() -> None:
        with _env(profile) as store:
            try:
                cancel_work_order(
                    profile,
                    store,
                    body={"reason": "no ref"},
                    idempotency_key="cf-cancel-4-op",
                    now_ms=epoch_ms_now(),
                )
            except VendorApiError as exc:
                assert exc.code == "INVALID_REQUEST"
            else:  # pragma: no cover
                raise AssertionError("missing work ref was accepted")

    def cancel_same_key_replay_returns_original() -> None:
        with _env(profile) as store:
            body = _accept(profile, store, "cf-cancel-5")
            first = cancel_work_order(
                profile,
                store,
                body={ref: body[ref]},
                idempotency_key="cf-cancel-5-op",
                now_ms=epoch_ms_now(),
            )
            replay = cancel_work_order(
                profile,
                store,
                body={ref: body[ref]},
                idempotency_key="cf-cancel-5-op",
                now_ms=epoch_ms_now(),
            )
            assert replay.status == first.status == 200
            assert replay.body == first.body

    def cancel_race_one_winner_other_409() -> None:
        with _env(profile) as store:
            body = _accept(profile, store, "cf-cancel-6")
            now = epoch_ms_now()
            assert store.cancel_work(body[ref], now) is True
            assert store.cancel_work(body[ref], now) is False

    # -- 5. config guards ---------------------------------------------------------------

    def invalid_config_400_previous_kept() -> None:
        with _env(profile) as store:
            for bad in (
                {"failureRate": 150},
                {"latencyMs": -1},
                {"callbackDelayMs": -1},
                {"scenario": "nope"},
                {"seed": ""},
            ):
                try:
                    put_config(store, bad)
                except Exception as exc:  # noqa: BLE001 — the test asserts the type
                    assert type(exc).__name__ in ("TmfApiError", "ValidationError")
                else:  # pragma: no cover
                    raise AssertionError(f"invalid config accepted: {bad}")
            config = store.get_config()
            assert config is not None and config["scenario"] == "happy-path"

    def merge_semantics_scenario_switch_keeps_callback_url() -> None:
        with _env(profile) as store:
            put_config(store, {"callbackUrl": CALLBACK_URL})
            put_config(store, {"scenario": "timeout"})
            config = store.get_config()
            assert config is not None
            assert config["scenario"] == "timeout"
            assert config["callbackUrl"] == CALLBACK_URL

    def closed_body_counters_rejected() -> None:
        with _env(profile) as store:
            try:
                put_config(store, {"workCounter": 5})
            except Exception as exc:  # noqa: BLE001 — the test asserts the type
                assert type(exc).__name__ in ("TmfApiError", "ValidationError")
            else:  # pragma: no cover
                raise AssertionError("read-only counter was accepted")

    def callback_url_null_clears() -> None:
        with _env(profile) as store:
            put_config(store, {"callbackUrl": CALLBACK_URL})
            put_config(store, {"callbackUrl": None})
            config = store.get_config()
            assert config is not None and config.get("callbackUrl") is None

    # -- 6. callback delivery ------------------------------------------------------------

    def delivery_2xx_marks_delivered() -> None:
        with _env(profile) as store:
            body = _accept(profile, store, "cf-deliver-1")
            state = _deliver(profile, store, body[ref])
            assert state == "delivered"
            work = store.get_work(body[ref])
            assert work is not None and work["callbackState"] == "delivered"

    def delivery_4xx_permanent_failed() -> None:
        with _env(profile) as store:
            body = _accept(profile, store, "cf-deliver-2")
            state = _deliver(profile, store, body[ref], status=404)
            assert state == "failed"
            work = store.get_work(body[ref])
            assert work is not None and work["callbackState"] == "failed"

    def delivery_5xx_bounded_attempts() -> None:
        with _env(profile) as store:
            body = _accept(profile, store, "cf-deliver-3")
            states = [_deliver(profile, store, body[ref], status=503) for _ in range(5)]
            assert states[-1] == "failed"
            work = store.get_work(body[ref])
            assert work is not None and work["callbackAttempts"] == 5

    def delivery_null_url_suppresses() -> None:
        with _env(profile) as store:
            body = _accept(profile, store, "cf-deliver-4")
            store.update_config({"callbackUrl": None})
            state = _deliver(profile, store, body[ref])
            assert state == "suppressed"
            work = store.get_work(body[ref])
            assert work is not None and work["callbackState"] == "suppressed"

    def m1_early_message_no_post() -> None:
        with _env(profile, callbackDelayMs=5000) as store:
            body = _accept(profile, store, "cf-m1-1")
            work = store.get_work(body[ref])
            assert work is not None
            due = int(work["outcomePlan"]["callbackDueAtMs"])
            opener = _FakeOpener(status=200)
            result = deliver_work(
                profile,
                store,
                body[ref],
                now_ms=due - 1,
                opener=opener,
                secret_provider=lambda: "s",
                url_validator=lambda url: None,
            )
            assert result.state == "not-due"
            assert opener.requests == []

    def delivery_signature_verifiable() -> None:
        import hashlib
        import hmac as hmac_mod

        with _env(profile) as store:
            body = _accept(profile, store, "cf-sign-1")
            work = store.get_work(body[ref])
            assert work is not None
            due = int(work["outcomePlan"]["callbackDueAtMs"])
            opener = _FakeOpener(status=200)
            deliver_work(
                profile,
                store,
                body[ref],
                now_ms=due + 1000,
                opener=opener,
                secret_provider=lambda: "conformance-hmac",
                url_validator=lambda url: None,
            )
            assert len(opener.requests) == 1
            request = opener.requests[0]
            raw_body = request.data.decode()
            timestamp = request.get_header("X-galaxy-timestamp")
            signature = request.get_header("X-galaxy-signature")
            # The hub receiver's canonical string: epoch seconds + raw body.
            assert int(timestamp) > 0
            expected = hmac_mod.new(
                b"conformance-hmac", f"{timestamp}.{raw_body}".encode(), hashlib.sha256
            ).hexdigest()
            assert signature == expected
            payload = json.loads(raw_body)
            assert payload[ref] == body[ref]  # the external ref at the root

    def delivery_guard_abort_leaves_scheduled() -> None:
        with _env(profile) as store:
            body = _accept(profile, store, "cf-guard-1")

            def _reject(url: str) -> None:
                raise ValueError("guard says no")

            work = store.get_work(body[ref])
            assert work is not None
            due = int(work["outcomePlan"]["callbackDueAtMs"])
            result = deliver_work(
                profile,
                store,
                body[ref],
                now_ms=due + 1000,
                opener=_FakeOpener(status=200),
                secret_provider=lambda: "s",
                url_validator=_reject,
            )
            assert result.state == "guard-aborted"
            work = store.get_work(body[ref])
            assert work is not None and work["callbackState"] == "scheduled"

    def backstop_delivers_beyond_fast_lane() -> None:
        with _env(profile, callbackDelayMs=20 * 60 * 1000) as store:
            body = _accept(profile, store, "cf-backstop-1")
            work = store.get_work(body[ref])
            assert work is not None
            due = int(work["outcomePlan"]["callbackDueAtMs"])
            deps.set_clock(lambda: due + 1000)
            dispatcher = build_dispatcher(profile)
            from unittest import mock

            opener = _FakeOpener(status=200)
            with (
                mock.patch("urllib.request.build_opener", return_value=opener),
                mock.patch(
                    "fulfillment_core.callback._registry_callback_secret",
                    return_value="s",
                ),
            ):
                response = dispatcher({}, None)
            assert response == {"batchItemFailures": []}
            assert len(opener.requests) == 1
            work = store.get_work(body[ref])
            assert work is not None and work["callbackState"] == "delivered"

    # -- 7. history ------------------------------------------------------------------------

    def record_retrievable_by_id() -> None:
        with _env(profile) as store:
            body = _accept(profile, store, "cf-record-1")
            record = get_work_record(store, body[ref], now_ms=epoch_ms_now())
            assert record is not None
            assert record["id"] == body[ref]
            assert record["workRef"] == body[ref]
            assert get_work_record(store, f"{profile.id_prefix}nope") is None

    def collection_totals_and_pagination() -> None:
        with _env(profile) as store:
            for i in range(3):
                _accept(profile, store, f"cf-record-page-{i}", siteRef=f"site-{i}")
            items, total = list_work_records(
                store, filters={}, offset=0, limit=2, fields=None
            )
            assert total == 3 and len(items) == 2
            items2, _ = list_work_records(
                store, filters={}, offset=2, limit=2, fields=None
            )
            assert len(items2) == 1

    def fields_identity_never_dropped() -> None:
        with _env(profile) as store:
            body = _accept(profile, store, "cf-fields-1")
            items, _ = list_work_records(
                store, filters={}, offset=0, limit=10, fields="status"
            )
            assert items[0]["id"] == body[ref]  # identity preserved (TEST-CPQ-1)
            assert "status" in items[0]

    def reset_clears_history_preserves_callback_url() -> None:
        with _env(profile) as store:
            put_config(store, {"callbackUrl": CALLBACK_URL})
            _accept(profile, store, "cf-reset-1")
            result = reset(store, profile, default_config=default_config())
            assert result["reset"] is True and result["clearedRecords"] >= 1
            items, total = list_work_records(
                store, filters={}, offset=0, limit=50, fields=None
            )
            assert total == 0 and items == []
            config = store.get_config()
            assert config is not None
            assert config["callbackUrl"] == CALLBACK_URL  # preserved
            assert config["scenario"] == "happy-path"  # defaults restored

    def seed_get_or_create_never_overwrites_config() -> None:
        with _env(profile) as store:
            put_config(store, {"scenario": "timeout", "seed": "operator-seed"})
            seed(store, profile, default_config=default_config())
            config = store.get_config()
            assert config is not None
            assert config["scenario"] == "timeout"
            assert config["seed"] == "operator-seed"

    # -- 8. the auth matrix (router level) ----------------------------------------------

    def vendor_without_api_key_401() -> None:
        with _env(profile) as store:
            import os
            from unittest import mock

            os.environ["SIM_API_KEY_SECRET_ARN"] = API_KEY_SECRET
            reset_api_key_cache()
            router = build_router(profile)

            class _Secrets:
                def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
                    return {"SecretString": API_KEY}

            with mock.patch.object(deps, "get_secrets", return_value=_Secrets()):
                event = {
                    "requestContext": {
                        "http": {"method": "POST", "path": profile.accept_path}
                    },
                    "headers": {},
                    "rawQueryString": "",
                    "body": json.dumps(_body(profile)),
                }
                response = router.handler(event, None)
            assert response["statusCode"] == 401
            assert json.loads(response["body"])["error"]["code"] == "UNAUTHORIZED"
            assert store.scan_works() == []

    def control_auth_matrix_all_operations() -> None:
        # The control surface's gate is per-operation: no token → 401,
        # non-admin → 403, admin → authorized (the delivered pattern). The
        # full 13-operation matrix lives in the core's test_router_auth; here
        # the parity assertion is that BOTH shells gate identically.
        import os
        from unittest import mock

        from galaxy_common.auth import Caller
        from galaxy_common.tmf import TmfApiError, TmfErrorKind

        with _env(profile):
            os.environ["SIM_API_KEY_SECRET_ARN"] = API_KEY_SECRET
            reset_api_key_cache()
            router = build_router(profile)
            admin = Caller(kind="user", subject="a", roles=("admin",))
            non_admin = Caller(
                kind="user", subject="p", roles=("customerProjectManager",)
            )

            def _call(method: str, path: str, caller: Caller | None) -> int:
                def fake_authenticate(event: Any, config: Any) -> Caller:
                    if caller is None:
                        raise TmfApiError(
                            TmfErrorKind.AUTHENTICATION, reason="MissingToken"
                        )
                    from galaxy_common.auth import _current_caller

                    _current_caller.set(caller)
                    return caller

                event = {
                    "requestContext": {"http": {"method": method, "path": path}},
                    "headers": {},
                    "rawQueryString": "",
                }
                with mock.patch(
                    "galaxy_common.handler.authenticate", fake_authenticate
                ):
                    response = router.handler(event, None)
                return int(response["statusCode"])

            base = profile.control_base
            for path in (
                f"{base}/config",
                f"{base}/scenarios",
                f"{base}/workTypes",
                f"{base}/workRecords",
            ):
                assert _call("GET", path, None) == 401
                assert _call("GET", path, non_admin) == 403
                assert _call("GET", path, admin) == 200

    return [
        ("accept_returns_201_with_external_ref", accept_returns_201_with_external_ref),
        ("same_key_replay_returns_original", same_key_replay_returns_original),
        ("concurrent_same_key_one_winner", concurrent_same_key_one_winner),
        ("distinct_keys_distinct_works", distinct_keys_distinct_works),
        ("missing_site_ref_400_no_work", missing_site_ref_400_no_work),
        ("unknown_work_type_400", unknown_work_type_400),
        ("failed_accept_does_not_consume_key", failed_accept_does_not_consume_key),
        ("cross_operation_key_reuse_400", cross_operation_key_reuse_400),
        ("happy_path_full_progression", happy_path_full_progression),
        ("partial_failure_pinned_site_mix", partial_failure_pinned_site_mix),
        (
            "timeout_persists_before_hold_and_retry_returns_original",
            timeout_persists_before_hold_and_retry_returns_original,
        ),
        (
            "late_callback_unbounded_delay_backstop_only",
            late_callback_unbounded_delay_backstop_only,
        ),
        (
            "rejection_after_accept_fails_in_flight",
            rejection_after_accept_fails_in_flight,
        ),
        ("fail_first_503_then_accept", fail_first_503_then_accept),
        (
            "failure_rate_overlay_rejects_without_poisoning_key",
            failure_rate_overlay_rejects_without_poisoning_key,
        ),
        (
            "materialization_never_skips_and_cancel_wins",
            materialization_never_skips_and_cancel_wins,
        ),
        ("callback_due_never_before_terminal", callback_due_never_before_terminal),
        (
            "cancel_in_flight_200_suppresses_callback",
            cancel_in_flight_200_suppresses_callback,
        ),
        ("cancel_completed_409_naming_state", cancel_completed_409_naming_state),
        ("cancel_unknown_404", cancel_unknown_404),
        ("cancel_missing_work_ref_400", cancel_missing_work_ref_400),
        (
            "cancel_same_key_replay_returns_original",
            cancel_same_key_replay_returns_original,
        ),
        ("cancel_race_one_winner_other_409", cancel_race_one_winner_other_409),
        ("invalid_config_400_previous_kept", invalid_config_400_previous_kept),
        (
            "merge_semantics_scenario_switch_keeps_callback_url",
            merge_semantics_scenario_switch_keeps_callback_url,
        ),
        ("closed_body_counters_rejected", closed_body_counters_rejected),
        ("callback_url_null_clears", callback_url_null_clears),
        ("delivery_2xx_marks_delivered", delivery_2xx_marks_delivered),
        ("delivery_4xx_permanent_failed", delivery_4xx_permanent_failed),
        ("delivery_5xx_bounded_attempts", delivery_5xx_bounded_attempts),
        ("delivery_null_url_suppresses", delivery_null_url_suppresses),
        ("m1_early_message_no_post", m1_early_message_no_post),
        ("delivery_signature_verifiable", delivery_signature_verifiable),
        (
            "delivery_guard_abort_leaves_scheduled",
            delivery_guard_abort_leaves_scheduled,
        ),
        ("backstop_delivers_beyond_fast_lane", backstop_delivers_beyond_fast_lane),
        ("record_retrievable_by_id", record_retrievable_by_id),
        ("collection_totals_and_pagination", collection_totals_and_pagination),
        ("fields_identity_never_dropped", fields_identity_never_dropped),
        (
            "reset_clears_history_preserves_callback_url",
            reset_clears_history_preserves_callback_url,
        ),
        (
            "seed_get_or_create_never_overwrites_config",
            seed_get_or_create_never_overwrites_config,
        ),
        ("vendor_without_api_key_401", vendor_without_api_key_401),
        ("control_auth_matrix_all_operations", control_auth_matrix_all_operations),
    ]

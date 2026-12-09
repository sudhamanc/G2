"""The shared sync routine (design §3 — task 3.2).

One routine shared by the scheduled sweep (``sync_entry.py``) and the
on-demand refresh (``sync_runs.py`` — runs **synchronously within the
request**, so "subsequent lookups return the new name" holds when the trigger
returns). Pure module structure:
``run_sync(provider, source_client, scope, trigger, correlation_id) ->
SyncRunResult``.

- **Pull before upsert:** all three listings (``/customers``, ``/partyRoles``,
  ``/billingAccounts``) are pulled **before any upsert**, so a source outage
  fails the run before the projection is touched (last-known-good survives —
  failure isolation).
- **Upsert batching:** batches of ≤100 references, **one ``db.transaction``
  per batch**. The party-role batch transaction also writes the party-role
  outbox rows — the outbox row commits in the **same transaction** as the
  projection upsert (D4). Customers and accounts write no outbox rows.
  ``HubPublisher.publish`` runs after each batch commit (failure absorbed —
  the sweeper recovers).
- **Party-role diff:** not projected → INSERT + ``PartyRoleCreateEvent``;
  projected with differing attributes → UPDATE +
  ``PartyRoleAttributeValueChangeEvent``; unchanged → touch only, no event.
- **Sync-run lifecycle:** INSERT ``running`` **before** the pulls → UPDATE
  ``completed`` (with counts) or ``failed`` (with reason) + ``finished_at``.
  At the start of every run, stale ``running`` records (older than
  ``STALE_RUNNING_SECONDS``) are reconciled to ``failed``/``Interrupted``
  (CR-3 — an interrupted sync must not leave a permanently-running record).
- **Failure isolation:** a source outage → ``status='failed'``,
  ``reason='SourceOfTruthUnavailable'``, **no projection row touched**; the
  next schedule retries. A partial batch failure (OCC exhaustion) leaves the
  committed batches intact and records the failure.
- **On-demand scope:** ``scope`` is ``"all"`` or one customer's external id
  (the source listings are pulled in full; the scope filters the upserts).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from galaxy_common import db
from galaxy_common.db import ConnectionProvider, Executor, OccExhaustedError
from galaxy_common.events import OutboxRow
from galaxy_common.observability import new_correlation_id

from party_account import domain, events, repository
from party_account.config import PARTY_ROLE_BASE_PATH
from party_account.source_client import SYSTEM_OF_RECORD, SourceUnavailableError

__all__ = ["BATCH_SIZE", "SyncRunResult", "run_sync"]

_logger = logging.getLogger(__name__)

#: Upsert batch size (design §3: batches of up to 100 references).
BATCH_SIZE = 100

#: The failure reason recorded when the source of truth is unavailable.
SOURCE_UNAVAILABLE_REASON = "SourceOfTruthUnavailable"

#: The failure reason recorded when OCC retries are exhausted mid-run.
OCC_EXHAUSTED_REASON = "OccExhausted"


@dataclass(frozen=True)
class SyncRunResult:
    """The sync-run outcome (the record the ledger holds)."""

    run_id: str
    status: str  # "completed" | "failed"
    reason: str | None
    counts: dict[str, Any] | None


def _chunks(items: Sequence[Any], size: int) -> list[list[Any]]:
    return [list(items[i : i + size]) for i in range(0, len(items), size)]


#: Bound on the upsert-race retry (test-4). A ``UniqueViolation`` (23505)
#: aborts the batch transaction; the winning row is committed by the time the
#: violation surfaces, so a couple of retries suffice for the retry's
#: SELECT-first upsert to find it and take the UPDATE path.
_RACE_RETRY_ATTEMPTS = 3

#: A ``running`` sync-run record older than this is reconciled to
#: ``failed``/``Interrupted`` at the start of the next run (CR-3 — a sync
#: interrupted mid-flight, e.g. an API Lambda timeout, must not leave a
#: permanently-running ledger record). Comfortably above the <=2s design
#: target and the 30s function timeout, so a legitimately running concurrent
#: sync is never touched.
STALE_RUNNING_SECONDS = 300


def _batch_transaction[T](
    work: Callable[[Executor], T], provider: ConnectionProvider | None
) -> T:
    """Run one batch transaction with a bounded retry on ``UniqueViolation``
    (test-4 — the design §2 race handling, made to function on real DSQL).

    Real DSQL/Postgres **aborts** the transaction on a unique-constraint
    violation (SQLSTATE 23505), so converting the violation to the UPDATE
    path *inside* the aborted transaction cannot work (the follow-up statement
    would raise ``InFailedSqlTransaction``). The violation therefore propagates
    to this boundary: the transaction rolls back and the batch is retried —
    the retry's SELECT-first upsert finds the committed row and takes the
    UPDATE path, re-applying the same value (the upsert is idempotent). OCC
    conflicts (40001/OC000) are retried inside :func:`galaxy_common.db.transaction`
    itself; this retry covers 23505 only.
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            return db.transaction(work, provider=provider)
        except psycopg.errors.UniqueViolation:
            if attempt >= _RACE_RETRY_ATTEMPTS:
                raise


def _record(source: dict[str, Any], required: tuple[str, ...]) -> dict[str, Any] | None:
    """A source record with its required fields, or None when malformed
    (a malformed record is skipped — the listing stays usable)."""
    if any(
        not isinstance(source.get(field), str) or not source[field]
        for field in required
    ):
        return None
    return source


def _customer_upserts(source: dict[str, Any]) -> dict[str, Any] | None:
    record = _record(source, ("externalId", "name"))
    if record is None:
        return None
    return {
        "system_of_record": SYSTEM_OF_RECORD,
        "external_id": str(record["externalId"]),
        "name": str(record["name"]),
        "description": record.get("description"),
        "status": record.get("status"),
    }


def _party_role_upserts(source: dict[str, Any]) -> dict[str, Any] | None:
    record = _record(source, ("externalId", "name", "customerExternalId"))
    if record is None:
        return None
    characteristics = source.get("characteristics")
    return {
        "system_of_record": SYSTEM_OF_RECORD,
        "external_id": str(record["externalId"]),
        "name": str(record["name"]),
        "role": source.get("role"),
        "customer_external_id": str(record["customerExternalId"]),
        "attributes": dict(characteristics)
        if isinstance(characteristics, dict)
        else {},
        "status": source.get("status"),
    }


def _account_upserts(source: dict[str, Any]) -> dict[str, Any] | None:
    record = _record(source, ("externalId", "name", "customerExternalId"))
    if record is None:
        return None
    return {
        "system_of_record": SYSTEM_OF_RECORD,
        "external_id": str(record["externalId"]),
        "name": str(record["name"]),
        "account_type": source.get("accountType"),
        "state": source.get("state"),
        "customer_external_id": str(record["customerExternalId"]),
    }


def _in_scope(customer_external_id: str, scope: str) -> bool:
    return scope == "all" or customer_external_id == scope


def run_sync(
    provider: ConnectionProvider | None,
    source_client: Any,
    scope: str = "all",
    trigger: str = "scheduled",
    correlation_id: str | None = None,
) -> SyncRunResult:
    """Run one sync (design §3); returns the sync-run outcome.

    ``provider`` is the DSQL connection provider (None → the ``GALAXY_DSQL_*``
    default); ``source_client`` is the source-of-truth pull client (injectable
    for tests). The routine never raises for a source outage or OCC
    exhaustion — both are recorded in the sync-run ledger and returned.
    """
    correlation = correlation_id or new_correlation_id()

    # 1. Reconcile stale 'running' records (CR-3), then the run record:
    # INSERT 'running' BEFORE the pulls.
    def start(conn: Executor) -> str:
        repository.reconcile_stale_sync_runs(
            conn,
            older_than=datetime.now(UTC) - timedelta(seconds=STALE_RUNNING_SECONDS),
        )
        return repository.insert_sync_run(
            conn,
            sync_trigger=trigger,
            scope=scope,
            correlation_id=correlation,
        )

    run_id = db.transaction(start, provider=provider)

    # 2. Pull ALL THREE listings before any upsert (failure isolation).
    try:
        customers = source_client.list_customers()
        party_roles = source_client.list_party_roles()
        accounts = source_client.list_billing_accounts()
    except SourceUnavailableError:
        _logger.warning(
            "sync failed at the pull stage; no projection row touched",
            extra={"run_id": run_id, "reason": SOURCE_UNAVAILABLE_REASON},
        )
        _finish(provider, run_id, "failed", SOURCE_UNAVAILABLE_REASON, None)
        return SyncRunResult(run_id, "failed", SOURCE_UNAVAILABLE_REASON, None)
    except Exception as exc:  # noqa: BLE001 — any pull failure is an outage
        _logger.warning(
            "sync failed at the pull stage; no projection row touched",
            extra={
                "run_id": run_id,
                "reason": SOURCE_UNAVAILABLE_REASON,
                "error_type": type(exc).__name__,
            },
        )
        _finish(provider, run_id, "failed", SOURCE_UNAVAILABLE_REASON, None)
        return SyncRunResult(run_id, "failed", SOURCE_UNAVAILABLE_REASON, None)

    # 3. Scope filter (on-demand: one customer or all).
    customer_records = [
        mapped
        for mapped in (
            _customer_upserts(record)
            for record in customers
            if isinstance(record, dict)
        )
        if mapped is not None and (scope == "all" or mapped["external_id"] == scope)
    ]
    role_records = [
        mapped
        for mapped in (
            _party_role_upserts(record)
            for record in party_roles
            if isinstance(record, dict)
        )
        if mapped is not None and _in_scope(mapped["customer_external_id"], scope)
    ]
    account_records = [
        mapped
        for mapped in (
            _account_upserts(record) for record in accounts if isinstance(record, dict)
        )
        if mapped is not None and _in_scope(mapped["customer_external_id"], scope)
    ]

    # 4. Upsert in batches of ≤100, one transaction per batch.
    counts = {
        "customersUpserted": 0,
        "partyRolesUpserted": 0,
        "accountsUpserted": 0,
        "eventsPublished": 0,
    }
    try:
        for batch in _chunks(customer_records, BATCH_SIZE):
            _upsert_customers_batch(provider, batch)
            counts["customersUpserted"] += len(batch)
        for batch in _chunks(role_records, BATCH_SIZE):
            published = _upsert_party_roles_batch(provider, batch, correlation)
            counts["partyRolesUpserted"] += len(batch)
            counts["eventsPublished"] += len(published)
        for batch in _chunks(account_records, BATCH_SIZE):
            _upsert_accounts_batch(provider, batch)
            counts["accountsUpserted"] += len(batch)
    except OccExhaustedError:
        # Partial batch failure: the committed batches stay intact (idempotent
        # upserts, no corruption); the failure is recorded and the next
        # schedule retries.
        _logger.warning("sync failed: OCC retries exhausted", extra={"run_id": run_id})
        _finish(provider, run_id, "failed", OCC_EXHAUSTED_REASON, counts)
        return SyncRunResult(run_id, "failed", OCC_EXHAUSTED_REASON, counts)

    # 5. The run record: completed with counts.
    _finish(provider, run_id, "completed", None, counts)
    return SyncRunResult(run_id, "completed", None, counts)


def _finish(
    provider: ConnectionProvider | None,
    run_id: str,
    status: str,
    reason: str | None,
    counts: dict[str, Any] | None,
) -> None:
    def work(conn: Executor) -> None:
        repository.finish_sync_run(
            conn, run_id, status=status, reason=reason, counts=counts
        )

    db.transaction(work, provider=provider)


def _upsert_customers_batch(
    provider: ConnectionProvider | None, batch: list[dict[str, Any]]
) -> None:
    def work(conn: Executor) -> None:
        for record in batch:
            repository.upsert_customer(conn, **record)

    _batch_transaction(work, provider)


def _upsert_accounts_batch(
    provider: ConnectionProvider | None, batch: list[dict[str, Any]]
) -> None:
    def work(conn: Executor) -> None:
        for record in batch:
            repository.upsert_account(conn, **record)

    _batch_transaction(work, provider)


def _upsert_party_roles_batch(
    provider: ConnectionProvider | None,
    batch: list[dict[str, Any]],
    correlation_id: str,
) -> list[OutboxRow]:
    """One transaction for the batch: the diff reads, the upserts and the
    party-role outbox rows commit together (D4); publish runs after commit
    (failure absorbed — the sweeper recovers).

    The outbox rows are **returned by the work function** so a race retry
    (test-4) re-runs the whole transaction from scratch — the rows of an
    aborted attempt are rolled back with it and never published twice."""

    def work(conn: Executor) -> list[OutboxRow]:
        rows: list[OutboxRow] = []
        external_ids = [record["external_id"] for record in batch]
        existing = repository.existing_party_roles(conn, SYSTEM_OF_RECORD, external_ids)
        for record in batch:
            diff = domain.diff_party_role(
                existing.get(record["external_id"]), record["attributes"]
            )
            row, _created = repository.upsert_party_role(conn, **record)
            if diff.action == "insert":
                rows.append(
                    events.write_create_event(
                        conn,
                        row=row,
                        base_path=PARTY_ROLE_BASE_PATH,
                        correlation_id=correlation_id,
                    )
                )
            elif diff.action == "update":
                rows.append(
                    events.write_attribute_change_event(
                        conn,
                        row=row,
                        changed=diff.changed_characteristics,
                        correlation_id=correlation_id,
                    )
                )
            # "touch": no event (design §3).
        return rows

    rows = _batch_transaction(work, provider)
    events.publish_rows(rows, provider=provider)
    return rows

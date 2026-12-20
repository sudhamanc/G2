"""Concurrency hardening (task 10.3) for add-catalog-effective-dates-and-promotion —
service-catalog promotion writes.

The delivered ``concurrentdb`` fake models snapshot isolation + commit-time OCC
for the spec/rule repository. The promotion surface serialises same-family
writes through the ``service_catalog_promotion_family_guard`` row (the
write-skew serializer, design › Data model OCC hot spots): every same-family
write transaction upserts the guard row first, so two concurrent violators
collide at commit (SQLSTATE 40001), the loser's whole transaction retries and
re-validates, and the re-validation sees the winner's committed row.

This file pins that invariant for the two races the task names, over a minimal
promotion-shaped fake (snapshot isolation + guard-row write-write conflict +
the named interleave hook) driving the REAL repository functions
(:func:`service_catalog.promotions.upsert_family_guard`,
:func:`find_pending_for_family`, :func:`find_most_recent_promoted`,
:func:`insert_promotion_request`, :func:`mark_rolled_back`) inside the REAL
whole-transaction OCC retry wrapper (:func:`galaxy_common.db.transaction`):

- **CT-P1** two concurrent promotion creations for one family → exactly one
  request is stored and the loser re-validates to ``PendingPromotionExists``
  (the handler's 409);
- **CT-P2** a rollback racing a newer promotion → the family guard serialises
  them; the out-of-order rollback's retry re-validates the most-recent check and
  is refused (``NotMostRecent`` — the handler's 409 ``NotMostRecentPromotion``),
  nothing changed.

Run: ``uv run pytest services/service-catalog/tests/test_sc_promotion_concurrency.py``
(unique basename — the repo-wide pytest basename-collision guard, board m-0066).
"""

from __future__ import annotations

import copy
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import psycopg.errors
import pytest
from galaxy_common.db import transaction as db_transaction

from service_catalog import promotions as promo

FAMILY = "race-family"
GUARD_TABLE = "service_catalog_promotion_family_guard"
PROMO_TABLE = "service_catalog_promotion_request"


class PendingExists(Exception):
    """The handler's 409 ``PendingPromotionExists`` condition (re-validation
    found the family's open request)."""


class NotMostRecent(Exception):
    """The handler's 409 ``NotMostRecentPromotion`` condition."""


class Result:
    def __init__(
        self, rows: list[tuple[Any, ...]] | None = None, rowcount: int = 0
    ) -> None:
        self._rows = [tuple(r) for r in (rows or [])]
        self.rowcount = rowcount

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


class _Tx:
    def __init__(self, db: RaceDB) -> None:
        self.db = db
        #: snapshot taken at transaction start (deep copy of the committed tables)
        self.snapshot: dict[str, list[dict[str, Any]]] = copy.deepcopy(db.tables)
        #: buffered writes: (table, key) -> (op, row)
        self.writes: dict[tuple[str, str], tuple[str, dict[str, Any] | None]] = {}

    def visible(self, table: str) -> list[dict[str, Any]]:
        rows = [dict(r) for r in self.snapshot.get(table, [])]
        for (t, key), (op, row) in self.writes.items():
            if t != table:
                continue
            rows = [
                r
                for r in rows
                if str(r.get("id")) != key and str(r.get("family_key")) != key
            ]
            if op != "delete" and row is not None:
                rows.append(dict(row))
        return rows


_CURRENT: list[_Tx | None] = [None]


class RaceDB:
    """A minimal DSQL fake for the promotion write path: snapshot isolation,
    commit-time write-write conflict on the guard row, and a named interleave
    hook (the delivered concurrentdb pattern)."""

    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {
            GUARD_TABLE: [],
            PROMO_TABLE: [],
        }
        self._hooks: list[tuple[str, Any, bool]] = []
        self.conflicts = 0

    def interleave(self, fragment: str, fn: Any) -> None:
        self._hooks.append((fragment, fn, False))

    @contextmanager
    def _conn_tx(self):
        tx = _Tx(self)
        # Save/restore (not clear): the interleave hook runs a NESTED transaction
        # to completion, so the outer transaction's stash must survive it.
        prev = _CURRENT[0]
        _CURRENT[0] = tx
        try:
            yield
        except BaseException:
            _CURRENT[0] = prev
            raise
        _CURRENT[0] = prev
        self._commit(tx)

    def connect(self) -> RaceConn:
        return RaceConn(self)

    def _commit(self, tx: _Tx) -> None:
        # Write-write conflict: every written guard key must still match the
        # snapshot (a concurrent commit of the same guard row conflicts).
        for table, key in tx.writes:
            if table != GUARD_TABLE:
                continue
            committed = next(
                (
                    r
                    for r in self.tables[GUARD_TABLE]
                    if str(r.get("family_key")) == key
                ),
                None,
            )
            snap = next(
                (
                    r
                    for r in tx.snapshot.get(GUARD_TABLE, [])
                    if str(r.get("family_key")) == key
                ),
                None,
            )
            if committed != snap:
                self.conflicts += 1
                raise psycopg.errors.SerializationFailure(
                    "write-write conflict on guard row"
                )
        for (table, key), (op, row) in tx.writes.items():
            self.tables[table] = [
                r
                for r in self.tables[table]
                if str(r.get("id")) != key and str(r.get("family_key")) != key
            ]
            if op != "delete" and row is not None:
                self.tables[table].append(dict(row))

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Result:
        p = tuple(params) if params is not None else ()
        tx = _CURRENT[0]
        assert tx is not None, "execute outside a transaction"
        body = " ".join(sql.split())
        for i, (fragment, fn, fired) in enumerate(self._hooks):
            if not fired and fragment in body:
                self._hooks[i] = (fragment, fn, True)
                fn()
                break
        if body == promo._UPSERT_FAMILY_GUARD:
            return self._guard_upsert(tx, str(p[0]))
        if body == promo._SELECT_PENDING_FOR_FAMILY:
            return self._select_pending(tx, str(p[0]))
        if body == promo._SELECT_MOST_RECENT_PROMOTED:
            return self._select_most_recent(tx, str(p[0]), str(p[1]))
        if body == promo._INSERT_PROMOTION:
            return self._insert_promotion(tx, p)
        if body == promo._UPDATE_PROMOTED:
            return self._update_promoted(tx, p)
        if body == promo._UPDATE_ROLLED_BACK:
            return self._update_rolled_back(tx, str(p[0]))
        raise AssertionError(f"RaceDB: unsupported SQL {sql!r}")

    def _guard_upsert(self, tx: _Tx, family_key: str) -> Result:
        existing = next(
            (
                r
                for r in tx.visible(GUARD_TABLE)
                if str(r.get("family_key")) == family_key
            ),
            None,
        )
        if existing is not None:
            out = dict(existing)
            out["row_version"] = int(existing.get("row_version", 0)) + 1
            tx.writes[(GUARD_TABLE, family_key)] = ("update", out)
        else:
            row = {"family_key": family_key, "row_version": 1}
            tx.writes[(GUARD_TABLE, family_key)] = ("insert", row)
        return Result()

    def _select_pending(self, tx: _Tx, family_key: str) -> Result:
        rows = [
            r
            for r in tx.visible(PROMO_TABLE)
            if str(r.get("family_key")) == family_key
            and r.get("state") == "pendingApproval"
        ]
        return Result([(str(r["id"]),) for r in rows])

    def _select_most_recent(self, tx: _Tx, family_key: str, target: str) -> Result:
        rows = [
            r
            for r in tx.visible(PROMO_TABLE)
            if str(r.get("family_key")) == family_key
            and r.get("target_environment") == target
            and r.get("state") == "promoted"
        ]
        rows.sort(
            key=lambda r: r.get("decided_at") or datetime.min.replace(tzinfo=UTC),
            reverse=True,
        )
        return Result([(str(r["id"]),) for r in rows])

    def _insert_promotion(self, tx: _Tx, p: tuple[Any, ...]) -> Result:
        row = {
            "id": str(p[0]),
            "source_type": p[1],
            "family_key": p[2],
            "source_version_id": str(p[3]),
            "target_environment": p[4],
            "state": "pendingApproval",
            "requester_id": p[5],
            "reason": p[6],
            "created_at": datetime.now(UTC),
        }
        tx.writes[(PROMO_TABLE, row["id"])] = ("insert", row)
        return Result(rowcount=1)

    def _update_promoted(self, tx: _Tx, p: tuple[Any, ...]) -> Result:
        approver_id, applied_id, rollback_id, request_id = (
            str(p[0]),
            str(p[1]) if p[1] is not None else None,
            str(p[2]) if p[2] is not None else None,
            str(p[3]),
        )
        row = next(
            (r for r in tx.visible(PROMO_TABLE) if str(r.get("id")) == request_id),
            None,
        )
        if row is None or row.get("state") != "pendingApproval":
            return Result(rowcount=0)
        out = dict(row)
        out["state"] = "promoted"
        out["approver_id"] = approver_id
        out["applied_version_id"] = applied_id
        out["rollback_point_version_id"] = rollback_id
        out["decided_at"] = datetime.now(UTC)
        tx.writes[(PROMO_TABLE, request_id)] = ("update", out)
        return Result(rowcount=1)

    def _update_rolled_back(self, tx: _Tx, request_id: str) -> Result:
        row = next(
            (r for r in tx.visible(PROMO_TABLE) if str(r.get("id")) == request_id),
            None,
        )
        if row is None or row.get("state") != "promoted":
            return Result(rowcount=0)
        out = dict(row)
        out["state"] = "rolledBack"
        out["rolled_back_at"] = datetime.now(UTC)
        tx.writes[(PROMO_TABLE, request_id)] = ("update", out)
        return Result(rowcount=1)


class RaceConn:
    def __init__(self, db: RaceDB) -> None:
        self._db = db

    def execute(self, sql: str, params: tuple[Any, ...] | None = None) -> Result:
        return self._db.execute(sql, params)

    @contextmanager
    def transaction(self):
        with self._db._conn_tx():
            yield self

    def invalidate(self, conn: RaceConn) -> None:  # pragma: no cover
        pass


class RaceProvider:
    def __init__(self, db: RaceDB) -> None:
        self.db = db

    def connect(self) -> RaceConn:
        return self.db.connect()

    def invalidate(self, conn: RaceConn) -> None:  # pragma: no cover
        pass


def _run(db: RaceDB, work: Any) -> Any:
    return db_transaction(work, provider=RaceProvider(db), sleep=lambda _s: None)


def _create_work(request_id: str) -> Any:
    """The create transaction's work function (the eligibility guards the handler
    runs, minus auth/idempotency): upsert the family guard, re-validate the
    one-pending rule, then insert. Mirrors ``create_promotion_request``'s work."""

    def work(conn: Any) -> str:
        promo.upsert_family_guard(conn, FAMILY)
        pending = promo.find_pending_for_family(conn, FAMILY)
        if pending is not None:
            raise PendingExists(pending)
        promo.insert_promotion_request(
            conn,
            request_id=request_id,
            source_type="specification",
            family_key=FAMILY,
            source_version_id=str(uuid.uuid4()),
            target_environment="test",
            requester_id="sd-sub",
            reason="race",
        )
        return request_id

    return work


def test_ct_p1_two_concurrent_creations_exactly_one_request() -> None:
    """CT-P1: two concurrent promotion creations for one family → exactly one
    request is stored; the loser's transaction collides on the family-guard row
    (40001), retries, re-validates and finds the winner's pending request
    (``PendingExists`` — the handler's 409 ``PendingPromotionExists``)."""
    db = RaceDB()
    winner_id = str(uuid.uuid4())
    loser_id = str(uuid.uuid4())

    # The interleave: when the winner's transaction upserts the family guard,
    # the loser's create runs to completion (commits) while the winner is
    # mid-flight — the write-skew window the guard row closes. The winner then
    # re-validates against its (pre-loser) snapshot, inserts, and conflicts on
    # the guard row at commit → retries → sees the loser's pending → 409.
    db.interleave(promo._UPSERT_FAMILY_GUARD, lambda: _run(db, _create_work(loser_id)))
    with pytest.raises(PendingExists):
        _run(db, _create_work(winner_id))

    stored = db.tables[PROMO_TABLE]
    assert len(stored) == 1, "exactly one request is stored for the family"
    assert stored[0]["id"] == loser_id, "the interleaved (first-committed) create wins"
    assert stored[0]["state"] == "pendingApproval"
    assert db.conflicts >= 1, "the loser collided on the guard row (40001)"


def test_ct_p2_rollback_racing_a_newer_promotion_is_refused() -> None:
    """CT-P2: a rollback of an older ``promoted`` request racing a newer
    promotion. The newer promotion commits during the rollback's guard upsert
    (the interleave); the rollback's most-recent re-validation — on its retry
    after the guard-row conflict — sees the newer request as most recent and is
    refused (``NotMostRecent`` — the handler's 409 ``NotMostRecentPromotion``).
    Nothing changes: the older request stays ``promoted``."""
    db = RaceDB()
    older_id = str(uuid.uuid4())
    base = datetime.now(UTC)
    db.tables[PROMO_TABLE] = [
        {
            "id": older_id,
            "family_key": FAMILY,
            "target_environment": "test",
            "state": "promoted",
            "decided_at": base,
        },
    ]
    newer_id = str(uuid.uuid4())

    def rollback_work(conn: Any) -> int:
        # The rollback transaction upserts the family guard first (the
        # serializer), then re-validates the most-recent check, then performs
        # the state-guarded mark.
        promo.upsert_family_guard(conn, FAMILY)
        most_recent = promo.find_most_recent_promoted(conn, FAMILY, "test")
        if most_recent != older_id:
            raise NotMostRecent(str(most_recent))
        return promo.mark_rolled_back(conn, older_id)

    # The interleave: a newer promoted request commits during the rollback's
    # guard upsert (it upserts the guard + commits a later-decided promoted
    # row), so the rollback's retry re-validates against it.
    def newer_promotion() -> None:
        def work(conn: Any) -> None:
            promo.upsert_family_guard(conn, FAMILY)
            conn.execute(
                promo._INSERT_PROMOTION,
                (
                    newer_id,
                    "specification",
                    FAMILY,
                    str(uuid.uuid4()),
                    "test",
                    "sd-sub",
                    "newer",
                ),
            )
            # Promote it immediately (state-guarded pending → promoted) so it is
            # the most-recent promoted request with a later decided_at.
            conn.execute(
                promo._UPDATE_PROMOTED,
                ("admin-sub", str(uuid.uuid4()), None, newer_id),
            )

        _run(db, work)

    db.interleave(promo._UPSERT_FAMILY_GUARD, newer_promotion)
    with pytest.raises(NotMostRecent):
        _run(db, rollback_work)

    # Nothing changed: the older request is still promoted (the out-of-order
    # rollback was refused); the newer request exists and is promoted.
    states = {r["id"]: r["state"] for r in db.tables[PROMO_TABLE]}
    assert states[older_id] == "promoted", "the out-of-order rollback changed nothing"
    assert states.get(newer_id) == "promoted"
    assert db.conflicts >= 1, "the rollback collided on the guard row (40001)"

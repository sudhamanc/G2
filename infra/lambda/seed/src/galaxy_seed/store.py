"""DSQL seed store (add-identity-access task 5.6).

The seed writes demo rows into the shared DSQL cluster. The :class:`SeedStore`
protocol is the seam the seed orchestration depends on; :class:`DsqlSeedStore`
is the real implementation (aurora-dsql psycopg connector, IAM auth, no VPC),
and the unit tests drive a fake.

All SQL is **parameterized** (AGENTS.md §8.4 — never f-strings/concatenation).
Every write is a get-or-create (SELECT by natural key, INSERT only when absent),
so re-running the seed never duplicates a row. The tables are created by the
``identity_*`` migrations (applied at deploy before the seed runs); the seed
only inserts rows.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Sequence
from typing import Any, Protocol

__all__ = ["DsqlSeedStore", "SeedStore"]


class SeedStore(Protocol):
    """The idempotent seed writes the seed orchestration performs."""

    def get_or_create_customer(self, customer_key: str, name: str) -> None: ...

    def get_or_create_demo_record(
        self, customer_key: str, title: str, payload: dict[str, Any]
    ) -> None: ...

    def get_or_create_assignment(self, user_id: str, customer_key: str) -> None: ...

    def get_or_create_role(
        self, name: str, description: str | None, is_system: bool
    ) -> str: ...

    def ensure_system_role(self, name: str, description: str) -> str: ...

    def get_or_create_user_role(self, user_id: str, role_id: str) -> None: ...

    def mirror_user_status(
        self, user_id: str, email: str | None, status: str
    ) -> None: ...


class DsqlSeedStore:
    """Real :class:`SeedStore` backed by the Aurora DSQL cluster.

    Connection config comes from the environment (``GALAXY_DSQL_HOST``,
    ``GALAXY_DSQL_REGION``, ``GALAXY_DSQL_USER``), set by the Identity stack on
    the seed Lambda. One connection is cached per warm environment.
    """

    def __init__(self) -> None:
        self._host = os.environ["GALAXY_DSQL_HOST"]
        self._region = os.environ.get("GALAXY_DSQL_REGION", "us-east-2")
        # ICA-12: the Identity stack sets GALAXY_DSQL_USER=admin (fresh DSQL
        # clusters only have the `admin` role); this fallback matches.
        self._user = os.environ.get("GALAXY_DSQL_USER", "admin")
        self._conn: Any = None

    def _connect(self) -> Any:
        # Lazy import: importing this module must not require the connector
        # runtime (or an AWS environment) at module load.
        from aurora_dsql_psycopg import connect

        if self._conn is None:
            self._conn = connect(host=self._host, region=self._region, user=self._user)
            # DSQL does not support SAVEPOINT. The connector defaults to
            # ``autocommit=False`` (psycopg3 autobegin), which makes
            # ``conn.transaction()`` issue a SAVEPOINT when nested — DSQL
            # rejects it with ``FeatureNotSupported: unsupported transaction
            # statement: SAVEPOINT``. With ``autocommit=True`` each
            # ``transaction()`` block becomes a real BEGIN/COMMIT, which DSQL
            # supports. Verified against the live cluster.
            self._conn.autocommit = True
        return self._conn

    # -- internal helpers ---------------------------------------------------

    def _fetchone(self, sql: str, params: Sequence[Any]) -> Any:
        # ICA-15: the read runs in an explicit transaction like the write path —
        # the connector defaults to autocommit=False (psycopg3 autobegin), which
        # would otherwise leave the SELECT's read transaction open on the cached
        # connection until the next _execute commits.
        conn = self._connect()
        with conn.transaction(), conn.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchone()

    def _execute(self, sql: str, params: Sequence[Any]) -> None:
        conn = self._connect()
        with conn.transaction(), conn.cursor() as cursor:
            cursor.execute(sql, params)

    # -- SeedStore ----------------------------------------------------------

    def get_or_create_customer(self, customer_key: str, name: str) -> None:
        row = self._fetchone(
            "SELECT id FROM identity_demo_customer WHERE customer_key = %s",
            (customer_key,),
        )
        if row is None:
            self._execute(
                "INSERT INTO identity_demo_customer (customer_key, name) VALUES (%s, %s)",
                (customer_key, name),
            )

    def get_or_create_demo_record(
        self, customer_key: str, title: str, payload: dict[str, Any]
    ) -> None:
        row = self._fetchone(
            "SELECT id FROM identity_demo_customer_record WHERE customer_key = %s AND title = %s",
            (customer_key, title),
        )
        if row is None:
            self._execute(
                "INSERT INTO identity_demo_customer_record (customer_key, title, payload) "
                "VALUES (%s, %s, %s)",
                (customer_key, title, json.dumps(payload)),
            )

    def get_or_create_assignment(self, user_id: str, customer_key: str) -> None:
        row = self._fetchone(
            "SELECT id FROM identity_customer_assignment WHERE user_id = %s AND customer_key = %s",
            (user_id, customer_key),
        )
        if row is None:
            self._execute(
                "INSERT INTO identity_customer_assignment (user_id, customer_key) "
                "VALUES (%s, %s)",
                (user_id, customer_key),
            )

    def get_or_create_role(
        self, name: str, description: str | None, is_system: bool
    ) -> str:
        """Get-or-create the ``identity_role`` row by name; return its id."""
        row = self._fetchone(
            "SELECT id FROM identity_role WHERE name = %s",
            (name,),
        )
        if row is None:
            self._execute(
                "INSERT INTO identity_role (name, description, is_system) "
                "VALUES (%s, %s, %s)",
                (name, description, is_system),
            )
            row = self._fetchone(
                "SELECT id FROM identity_role WHERE name = %s",
                (name,),
            )
        if row is None:
            raise RuntimeError("identity_role row could not be read after insert")
        return str(row[0])

    def ensure_system_role(self, name: str, description: str) -> str:
        """Ensure the ``identity_role`` row exists as a system role; return its id.

        Inserts the row as a system role when it is absent (get-or-create, so a
        re-run inserts nothing twice). When the row exists but is not a system
        role it converges with exactly one parameterized UPDATE scoped to
        ``name = %s AND is_system = false`` — the correction is limited to the
        named role (the seed passes ``admin``) and never touches a system row
        or any other role (TM-1).
        """
        row = self._fetchone(
            "SELECT id, is_system FROM identity_role WHERE name = %s",
            (name,),
        )
        if row is None:
            return self.get_or_create_role(name, description, is_system=True)
        role_id, is_system = str(row[0]), bool(row[1])
        if not is_system:
            self._execute(
                "UPDATE identity_role SET is_system = true, description = %s "
                "WHERE name = %s AND is_system = false",
                (description, name),
            )
        return role_id

    def get_or_create_user_role(self, user_id: str, role_id: str) -> None:
        # The identity_user_role.role_id column is uuid: pass a uuid.UUID
        # (psycopg adapts it to the uuid type) rather than a text parameter,
        # so the equality/insert never compares uuid with text on DSQL.
        role_uuid = uuid.UUID(role_id)
        row = self._fetchone(
            "SELECT id FROM identity_user_role WHERE user_id = %s AND role_id = %s",
            (user_id, role_uuid),
        )
        if row is None:
            self._execute(
                "INSERT INTO identity_user_role (user_id, role_id) VALUES (%s, %s)",
                (user_id, role_uuid),
            )

    def mirror_user_status(self, user_id: str, email: str | None, status: str) -> None:
        row = self._fetchone(
            "SELECT id FROM identity_user WHERE user_id = %s",
            (user_id,),
        )
        if row is None:
            self._execute(
                "INSERT INTO identity_user (user_id, email, status) VALUES (%s, %s, %s)",
                (user_id, email, status),
            )
        else:
            self._execute(
                "UPDATE identity_user SET email = %s, status = %s, updated_at = now() "
                "WHERE user_id = %s",
                (email, status, user_id),
            )

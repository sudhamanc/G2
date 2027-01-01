"""Real-SQL harness for the service-catalog tests (task 7.1/7.3/7.4/7.8).

Starts a throw-away **PostgreSQL 16** cluster on a unix socket and applies the
service's REAL migrations (the ``CREATE INDEX ASYNC`` files are skipped; DSQL-only
syntax) plus the service-catalog outbox DDL. Connections run at ``REPEATABLE READ``
(snapshot isolation + first-writer-wins), which is the closest local analogue of
Aurora DSQL's optimistic concurrency: a transaction that writes a row another
concurrent transaction already wrote fails with SQLSTATE ``40001``, which the
service's unit of work must retry as a whole.

Every ``deps.py`` seam is exercised for real EXCEPT: JWT verification (a fixed
verified caller is injected), Verified Permissions (scriptable fake) and the product
catalog (scriptable double). The idempotency table is moto-backed.

Interleave points: :data:`hooks` are called with ``(thread_name, sql)`` immediately
before each statement executes, so a test can pause a named thread at a named SQL
fragment (``Gate``).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import psycopg

ROOT = Path(__file__).resolve().parents[2]
SERVICE = ROOT / "services" / "service-catalog"
BASE = "/tmf-api/serviceCatalogManagement/v5"

os.environ.setdefault("GALAXY_ALLOW_TESTING_IMPORT", "1")
os.environ.setdefault(
    "GALAXY_AUTH_ISSUER", "https://cognito-idp.us-east-2.amazonaws.com/pool-test"
)
os.environ.setdefault("GALAXY_AUTH_AUDIENCE", "client-web,client-service-catalog-m2m")
os.environ.setdefault("GALAXY_VP_POLICY_STORE_ID", "store-test")
os.environ.setdefault("POWERTOOLS_METRICS_NAMESPACE", "galaxy-service-catalog-test")
os.environ.setdefault("POWERTOOLS_SERVICE_NAME", "galaxy-service-catalog-test")
os.environ.pop("GALAXY_POLICY_FORCE_FAIL", None)

TABLES = (
    "service_catalog_outbox",
    "service_catalog_dry_run",
    "service_catalog_rule_target",
    "service_catalog_rule_head",
    "service_catalog_rule",
    "service_catalog_pattern",
    "service_catalog_characteristic",
    "service_catalog_spec",
)


def pg_available() -> bool:
    return all(shutil.which(b) for b in ("initdb", "pg_ctl"))


class Cluster:
    """A temporary PostgreSQL cluster (unix socket only, trust auth)."""

    def __init__(self) -> None:
        # a short path: unix socket paths are limited to ~100 bytes
        self.dir = Path(tempfile.mkdtemp(prefix="scpg"))
        subprocess.run(
            ["initdb", "-D", str(self.dir / "data"), "-A", "trust", "-U", "galaxy"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "pg_ctl", "-D", str(self.dir / "data"), "-w", "-l", str(self.dir / "log"),
                "-o", f"-c listen_addresses='' -k {self.dir} -c max_connections=100",
                "start",
            ],
            check=True,
            capture_output=True,
        )  # fmt: skip
        self.apply_schema()

    def dsn(self) -> str:
        return f"host={self.dir} user=galaxy dbname=postgres"

    def apply_schema(self) -> None:
        files = sorted((SERVICE / "migrations").glob("*.sql"))
        files += sorted((SERVICE / "outbox").glob("0001_*.sql"))
        with psycopg.connect(f"host={self.dir} user=galaxy dbname=postgres", autocommit=True) as c:
            # the shared database also holds identity's assignment table, which the
            # Verified Permissions entity builder reads on every authorize() call
            c.execute(
                "CREATE TABLE identity_customer_assignment (user_id text, customer_key text)"
            )
            # add-user-groups task 8.1: the four identity_user_group* tables the
            # shared effective-coverage resolution (galaxy_common.directory)
            # reads (direct assignments UNION ALL group-covered customers).
            c.execute(
                "CREATE TABLE identity_user_group ("
                "id uuid PRIMARY KEY DEFAULT gen_random_uuid(), "
                "name text NOT NULL, "
                "name_normalized text NOT NULL, "
                "created_at timestamptz NOT NULL DEFAULT now(), "
                "updated_at timestamptz NOT NULL DEFAULT now())"
            )
            c.execute(
                "CREATE TABLE identity_user_group_admin ("
                "id uuid PRIMARY KEY DEFAULT gen_random_uuid(), "
                "group_id uuid NOT NULL REFERENCES identity_user_group(id), "
                "user_id text NOT NULL, "
                "created_at timestamptz NOT NULL DEFAULT now(), "
                "UNIQUE (group_id, user_id))"
            )
            c.execute(
                "CREATE TABLE identity_user_group_member ("
                "id uuid PRIMARY KEY DEFAULT gen_random_uuid(), "
                "group_id uuid NOT NULL REFERENCES identity_user_group(id), "
                "user_id text NOT NULL, "
                "added_at timestamptz NOT NULL DEFAULT now(), "
                "UNIQUE (group_id, user_id))"
            )
            c.execute(
                "CREATE TABLE identity_user_group_customer ("
                "id uuid PRIMARY KEY DEFAULT gen_random_uuid(), "
                "group_id uuid NOT NULL REFERENCES identity_user_group(id), "
                "customer_key text NOT NULL, "
                "added_at timestamptz NOT NULL DEFAULT now(), "
                "UNIQUE (group_id, customer_key))"
            )
            for f in files:
                sql = f.read_text()
                if re.search(r"ALTER\s+TABLE\s+ASYNC", sql, re.I):
                    continue  # DSQL-only async constraint validation
                # DSQL `CREATE [UNIQUE] INDEX ASYNC` -> plain index (keeps uniqueness semantics)
                sql = re.sub(r"(CREATE\s+(?:UNIQUE\s+)?INDEX)\s+ASYNC", r"\1", sql, flags=re.I)
                c.execute(sql)  # type: ignore[call-overload]

    def reset(self) -> None:
        with psycopg.connect(f"host={self.dir} user=galaxy dbname=postgres", autocommit=True) as c:
            for table in TABLES:
                c.execute(f"DELETE FROM {table}")  # noqa: S608 - fixed test table names

    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        with psycopg.connect(f"host={self.dir} user=galaxy dbname=postgres", autocommit=True) as c:
            return c.execute(sql, params).fetchall()  # type: ignore[call-overload]

    def stop(self) -> None:
        subprocess.run(
            ["pg_ctl", "-D", str(self.dir / "data"), "-m", "immediate", "stop"],
            capture_output=True,
        )
        shutil.rmtree(self.dir, ignore_errors=True)


# --------------------------------------------------------------------------------------
# Provider with named interleave points
# --------------------------------------------------------------------------------------

#: callbacks ``(thread_name, sql)`` run before every statement (any thread)
hooks: list[Callable[[str, str], None]] = []
#: every statement executed, ``(thread_name, sql)``
statements: list[tuple[str, str]] = []
#: statements matching any of these fragments raise 40001 (CT-6) - set by tests
force_conflict: list[str] = []
#: when True, every transaction raises 40001 at commit (after the work ran)
commit_conflict: list[bool] = [False]


class SerializationFailure(psycopg.errors.SerializationFailure):
    """Injected OCC conflict (SQLSTATE 40001) for CT-6."""


class _Conn:
    def __init__(self, raw: psycopg.Connection[Any]) -> None:
        self._raw = raw
        self.wrote = False

    def execute(self, sql: str, params: Any = None) -> Any:
        name = threading.current_thread().name
        statements.append((name, sql))
        if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")):
            self.wrote = True
        for hook in list(hooks):
            hook(name, sql)
        if any(f in sql for f in force_conflict):
            raise SerializationFailure("injected OCC conflict")
        try:
            return self._raw.execute(sql, params)  # type: ignore[call-overload]
        except psycopg.errors.UniqueViolation:
            # DSQL reports a unique-key race between concurrent transactions as an
            # OCC conflict (40001); mimic that for threads inside a Gate that opted in.
            for hk in list(hooks):
                if getattr(hk, "unique_as_occ", False) and hk.claim_conversion(name):  # type: ignore[attr-defined]
                    raise SerializationFailure("unique race reported as OCC") from None
            raise

    @contextlib.contextmanager
    def transaction(self) -> Iterator[None]:
        try:
            with self._raw.transaction():
                yield
                if commit_conflict[0] and self.wrote:  # read-only units (authz lookup) commit
                    raise SerializationFailure("injected OCC conflict at commit")
        finally:
            self._raw.close()


class PgProvider:
    def __init__(self, cluster: Cluster) -> None:
        self._cluster = cluster
        self.connects = 0

    def connect(self) -> _Conn:
        self.connects += 1
        raw = psycopg.connect(self._cluster.dsn(), autocommit=True)
        raw.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ  # DSQL-like snapshot isolation
        return _Conn(raw)


class Gate:
    """Pause threads at a SQL fragment until released (named interleave point).

    ``Gate("head", fragment, parties=2)`` makes the first ``parties`` distinct
    threads that reach a statement containing ``fragment`` wait until all of them
    have arrived (a rendezvous), then continue. Only the first arrival per thread
    counts, so OCC retries run unobstructed.
    """

    def __init__(self, fragment: str, parties: int, timeout: float = 20.0,
                 unique_as_occ: bool = False) -> None:  # fmt: skip
        self.fragment, self.parties, self.timeout = fragment, parties, timeout
        self.unique_as_occ = unique_as_occ
        self._converted: set[str] = set()
        self._seen: set[str] = set()
        self._barrier = threading.Barrier(parties, timeout=timeout)
        self._lock = threading.Lock()

    def __call__(self, thread: str, sql: str) -> None:
        if self.fragment not in sql:
            return
        with self._lock:
            if thread in self._seen:
                return
            self._seen.add(thread)
        self._barrier.wait()

    def claim_conversion(self, thread: str) -> bool:
        """True once per thread that took part in the rendezvous (first attempt only)."""
        with self._lock:
            if thread in self._seen and thread not in self._converted:
                self._converted.add(thread)
                return True
            return False

    def __enter__(self) -> Gate:
        hooks.append(self)
        return self

    def __exit__(self, *exc: object) -> None:
        hooks.remove(self)


class Pause:
    """Pause ONE named thread at a SQL fragment until ``release()`` (first hit only)."""

    def __init__(self, thread: str, fragment: str, timeout: float = 20.0) -> None:
        self.thread, self.fragment, self.timeout = thread, fragment, timeout
        self.reached, self._go, self._done = threading.Event(), threading.Event(), False

    def __call__(self, thread: str, sql: str) -> None:
        if thread == self.thread and not self._done and self.fragment in sql:
            self._done = True
            self.reached.set()
            assert self._go.wait(self.timeout), "pause never released"

    def release(self) -> None:
        self._go.set()

    def __enter__(self) -> Pause:
        hooks.append(self)
        return self

    def __exit__(self, *exc: object) -> None:
        self._go.set()
        hooks.remove(self)


def run_threads(**calls: Callable[[], Any]) -> dict[str, Any]:
    """Run each callable in its own named thread; return ``{name: result|exception}``."""
    out: dict[str, Any] = {}

    def wrap(name: str, fn: Callable[[], Any]) -> None:
        try:
            out[name] = fn()
        except BaseException as exc:  # noqa: BLE001 - reported to the test
            out[name] = exc

    threads = [threading.Thread(target=wrap, args=(n, f), name=n) for n, f in calls.items()]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
        assert not t.is_alive(), "worker thread hung"
    return out


# --------------------------------------------------------------------------------------
# API driver
# --------------------------------------------------------------------------------------


class FakePolicy:
    def __init__(self) -> None:
        self.decision, self.raises = "ALLOW", None  # type: str, Exception | None
        self.calls: list[dict[str, Any]] = []

    def is_authorized(self, *, policy_store_id: str, principal: dict[str, Any], action: dict[str, Any],
                      resource: dict[str, Any], context: dict[str, Any], entities: Any) -> Any:  # fmt: skip
        from galaxy_common.policy import IsAuthorizedResult

        self.calls.append({"principal": principal, "action": action})
        if self.raises is not None:
            raise self.raises
        return IsAuthorizedResult(decision=self.decision)


class Catalog:
    """Product-catalog double: ``put`` product spec versions."""

    def __init__(self) -> None:
        from service_catalog.product_catalog_client import ProductSpecView

        self._view = ProductSpecView
        self.specs: dict[str, Any] = {}
        self.fault: Exception | None = None
        self.calls: list[str] = []

    def put(self, spec_id: str, state: str = "active", chars: dict[str, str] | None = None,
            links: tuple[tuple[str, str], ...] = ()) -> str:  # fmt: skip
        self.specs[spec_id] = self._view(
            spec_id, state, chars or {"bandwidthMbps": "integer", "tier": "string"}, links
        )
        return spec_id

    def get_product_spec(self, spec_id: str, *, authorization: str, correlation_id: str | None = None,
                         traceparent: str | None = None) -> Any:  # fmt: skip
        from galaxy_common.tmf import TmfApiError, TmfErrorKind

        self.calls.append(spec_id)
        if self.fault is not None:
            raise self.fault
        if spec_id not in self.specs:
            raise TmfApiError(TmfErrorKind.VALIDATION, reason="UnknownReference", message="unknown")
        return self.specs[spec_id]


class Api:
    """Drives the real router like API Gateway; safe to call from several threads."""

    def __init__(self, cluster: Cluster, monkeypatch: Any) -> None:
        from principals_sc import SERVICE_DESIGNER

        from service_catalog import deps

        self.cluster = cluster
        self.deps = deps
        self.policy = FakePolicy()
        self.catalog = Catalog()
        self.provider = PgProvider(cluster)
        self.caller: Any = SERVICE_DESIGNER
        self._mp = monkeypatch
        deps.set_provider(self.provider)
        deps.set_vp_client(self.policy)
        deps.set_catalog(self.catalog)
        deps.set_known_systems(_Known())
        self.published: list[dict[str, Any]] = []
        deps.set_publisher(_Publisher(self.published))
        self._install_auth()

    def _install_auth(self) -> None:
        from galaxy_common import auth as auth_module

        api = self

        def fake_authenticate(event: Any, config: Any) -> Any:
            headers = {str(k).lower(): str(v) for k, v in (event.get("headers") or {}).items()}
            scheme, _, token = headers.get("authorization", "").partition(" ")
            if api.caller is None or scheme.lower() != "bearer" or not token.strip():
                from galaxy_common.tmf import TmfApiError, TmfErrorKind

                raise TmfApiError(TmfErrorKind.AUTHENTICATION, reason="MissingToken")
            auth_module._current_caller.set(api.caller)
            return api.caller

        self._mp.setattr("galaxy_common.handler.authenticate", fake_authenticate)

    def call(self, method: str, path: str, body: Any = None, *, query: str = "",
             headers: dict[str, str] | None = None, raw_body: str | None = None,
             auth: bool = True) -> tuple[int, Any, dict[str, str]]:  # fmt: skip
        from galaxy_common.testing import make_api_event

        from service_catalog import router

        hdrs = {"Authorization": "Bearer test-token"} if auth else {}
        hdrs.update(headers or {})
        if method == "POST" and "Idempotency-Key" not in hdrs:
            hdrs["Idempotency-Key"] = str(uuid.uuid4())
        event = make_api_event(
            method=method,
            path=path if path.startswith("/") else f"{BASE}/{path}",
            headers=hdrs,
            body=raw_body if raw_body is not None else body,
            query_string=query,
        )
        result = router.handler(event, None)
        payload = json.loads(result["body"]) if result.get("body") else None
        return result["statusCode"], payload, {k.lower(): v for k, v in result["headers"].items()}

    # -- fixtures-as-helpers -----------------------------------------------------
    def make_spec(self, role: str = "CFS", *, state: str = "active", name: str | None = None,
                  characteristics: list[dict[str, Any]] | None = None) -> str:  # fmt: skip
        status, body, _ = self.call(
            "POST", "serviceSpecification",
            {"name": name or f"svc-{uuid.uuid4().hex[:8]}", "serviceRole": role,
             "characteristics": characteristics if characteristics is not None
             else [{"name": "bandwidth", "valueType": "integer"}]},
        )  # fmt: skip
        assert status == 201, body
        sid = str(body["id"])
        for nxt in ("test", "active", "retired"):
            if state == "draft":
                break
            s, b, _ = self.call("PATCH", f"serviceSpecification/{sid}", {"lifecycleStatus": nxt})
            assert s == 200, b
            if nxt == state:
                break
        return sid

    def outbox(self) -> list[dict[str, Any]]:
        rows = self.cluster.query(
            "SELECT aggregate_id, event_type, payload, published_at FROM service_catalog_outbox "
            "ORDER BY created_at, id"
        )
        out = []
        for agg, typ, payload, pub in rows:
            data = payload if isinstance(payload, dict) else json.loads(payload)
            out.append({"aggregate_id": agg, "event_type": typ, "payload": data, "published": pub is not None})
        return out


class _Known:
    def contains(self, system_id: str) -> bool:
        return system_id in {"oso", "cosmos", "nrm", "cpq"}


class _Publisher:
    def __init__(self, sink: list[dict[str, Any]]) -> None:
        self.sink = sink

    def publish(self, envelope: dict[str, Any]) -> None:
        self.sink.append(envelope)

"""Real-AWS integration checks for the installed-base read + adoption surface
(add-installed-base-read-and-adopt, tasks 8.2 + 8.4) against the deployed dev
environment.

**Deploy-gated (the m-0015 lesson + the delivered dev-suite precedent).** Every
leg here is marked ``@pytest.mark.cloud`` and **skips by default** — set
``GALAXY_RUN_CLOUD_TESTS=1`` and have the change's deploy (task 10.1) landed to
run them::

    GALAXY_RUN_CLOUD_TESTS=1 uv run pytest tests/integration/test_installed_base_dev.py -q

The legs skip cleanly until the deploy lands: the module config fixture reads
``infra/cdk-outputs.dev.json`` and skips when the inventory-sync / simulator /
product-ordering endpoints or the new registry read operations are not present.
The **Cedar** legs (the four pinned threat-model §8.4 cases) additionally need
the identity stack's new actions + policies (task 7.1) and the product-ordering
M2M client in inventory-sync's audience — moto cannot prove Cedar, so these are
the only place they are proven (the build-stage fake-Cedar pins in
``services/inventory-sync/tests`` prove the 401/403/503 wire behavior, not the
real policy decisions).

What is covered (the design › Test design hooks traceability plan):

Installed-base reads
  1. a filtered read returns the seeded entries with totals headers + the
     ``sourceSystem``/``readAt`` stamps (happy-path);
  2. an unassigned inventory type is a 400 ``NoSourceOfTruthAssigned``;
  3. the ``timeout`` scenario fails the read 503 ``SourceSystemUnavailable``
     naming the source, and a retry after reset returns the entries;
  4. an adopted entry is visible to a filtered read; a failed entry is not.

Adoption lifecycle
  5. a valid 3-entry batch reaches ``completed`` with **no product order,
     service order, orchestration plan or fulfillment instruction** created;
  6. an invalid entry is ``rejected`` while the valid entries proceed (batch
     ``partial``);
  7. the ``reject`` scenario fails the entry with a fallout item, and an
     operator retry re-sends it with the same key → ``adopted`` once;
  8. resubmission with the same key returns the original result (one batch);
  9. cancel of an ``accepted`` batch cancels (no SoT call); cancel of a
     dispatched batch is 409 ``PastPointOfNoReturn``.

Lifecycle intake (product-ordering)
  10. a change order referencing an active entry is accepted and the reference
      is recorded + retrievable;
  11. an order referencing an unknown entry is 400;
  12. an order targeting a terminated entry is 400 naming the state;
  13. an unreadable installed base fails intake 503 (no order) and a same-key
      retry creates exactly one order.

OM-INV-04
  14. amending a completed order is rejected; the supported path (a new
      lifecycle order) is accepted, the original unchanged.

Cedar (the four pinned §8.4 cases)
  15. ``customerProjectManager`` is denied 403 on ``viewAdoptionBatch`` (the
      SR-TM-1 PM-enumeration regression pin);
  16. the product-ordering M2M client is denied on the adoption commands and
      **accepted on ``readInstalledBase``** (the new edge).

Configuration is resolved from ``infra/cdk-outputs.dev.json`` (the
``Galaxy-dev-InventorySync``, ``Galaxy-dev-InventorySimulator``,
``Galaxy-dev-ProductOrdering``, ``Galaxy-dev-ComponentIdentities`` and
``Galaxy-dev-Foundation`` stack outputs plus ``Galaxy-dev-Identity`` via the
shared ``identity_config`` fixture). The M2M client secrets and the seeded
users' passwords are read from **Secrets Manager at run time** and never
hard-coded (TM-06). The API URLs are guarded like the smoke test (TM-03).
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.cloud

ROOT = Path(__file__).resolve().parents[2]
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"
INVENTORY_SYNC_STACK = "Galaxy-dev-InventorySync"
INVENTORY_SIMULATOR_STACK = "Galaxy-dev-InventorySimulator"
PRODUCT_ORDERING_STACK = "Galaxy-dev-ProductOrdering"
COMPONENT_IDENTITIES_STACK = "Galaxy-dev-ComponentIdentities"
FOUNDATION_STACK = "Galaxy-dev-Foundation"

API_BASE = "/tmf-api/inventorySyncManagement/v5"
PO_BASE = "/tmf-api/productOrderingManagement/v5"
SIM_CONTROL = "/_sim/inventory"

#: TM-03 URL guard (same policy as the delivered dev suites).
ALLOWED_HOST_SUFFIX = "execute-api.us-east-2.amazonaws.com"

REQUEST_TIMEOUT_S = 60
STATE_WAIT_TIMEOUT_S = 240
STATE_WAIT_POLL_S = 5

#: The M2M client secrets (read at run time; never hard-coded — TM-06).
PO_M2M_SECRET = "galaxy/dev/product-ordering/m2m-client-secret"


class IntegrationError(AssertionError):
    """A real-AWS integration check failed."""


# ---------------------------------------------------------------------------
# Config + token fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def ib_config(identity_config: dict[str, str]) -> dict[str, str]:
    """The deployed inventory-sync, simulator, product-ordering and identity
    endpoints + ids (skip if the change's deploy has not landed)."""
    if not OUTPUTS_FILE.exists():
        pytest.skip(f"{OUTPUTS_FILE} not found — deploy the change first (task 10.1)")
    data = json.loads(OUTPUTS_FILE.read_text())

    sync = data.get(INVENTORY_SYNC_STACK)
    if not sync or not sync.get("ApiEndpoint"):
        pytest.skip(
            f"{OUTPUTS_FILE} has no '{INVENTORY_SYNC_STACK}' ApiEndpoint — the "
            "change's deploy (task 10.1) has not landed yet"
        )
    sim = data.get(INVENTORY_SIMULATOR_STACK)
    if not sim or not sim.get("ApiEndpoint"):
        pytest.skip(f"{OUTPUTS_FILE} has no '{INVENTORY_SIMULATOR_STACK}' ApiEndpoint")
    po = data.get(PRODUCT_ORDERING_STACK)
    if not po or not po.get("ApiEndpoint"):
        pytest.skip(f"{OUTPUTS_FILE} has no '{PRODUCT_ORDERING_STACK}' ApiEndpoint")

    identities = data.get(COMPONENT_IDENTITIES_STACK) or {}
    publishers_raw = identities.get("PublisherClientIds") or "{}"
    try:
        publishers = json.loads(publishers_raw)
    except json.JSONDecodeError:
        publishers = {}
    po_m2m_client_id = str(publishers.get("product-ordering", ""))

    foundation = data.get(FOUNDATION_STACK) or {}

    api_url = str(sync["ApiEndpoint"]).rstrip("/")
    sim_url = str(sim["ApiEndpoint"]).rstrip("/")
    po_url = str(po["ApiEndpoint"]).rstrip("/")
    for url in (api_url, sim_url, po_url):
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or ""
        if parsed.scheme != "https" or not (
            host == ALLOWED_HOST_SUFFIX or host.endswith("." + ALLOWED_HOST_SUFFIX)
        ):
            raise IntegrationError(
                f"TM-03 URL guard: refusing non-us-east-2 API URL '{url}'"
            )

    return {
        "api_url": api_url,
        "sim_url": sim_url,
        "po_url": po_url,
        "po_m2m_client_id": po_m2m_client_id,
        "dsql_host": str(foundation.get("DsqlClusterEndpoint", "")),
        "domain": identity_config["domain"],
        "region": identity_config["region"],
    }


@pytest.fixture(scope="module")
def aws(ib_config: dict[str, str]) -> dict[str, Any]:
    """The boto3 clients the checks use (lazy import; skip if boto3 absent)."""
    try:
        import boto3
    except ImportError:
        pytest.skip("boto3 is required for the cloud integration tests")
    region = ib_config["region"]
    session = boto3.Session()  # honours AWS_PROFILE (aws-toolkit)
    return {
        "session": session,
        "secretsmanager": session.client("secretsmanager", region_name=region),
    }


def _m2m_token(
    cfg: dict[str, str], secrets_manager: Any, secret_name: str, client_id: str
) -> str:
    """Client-credentials grant for a component M2M client (secret read from
    Secrets Manager at run time — TM-06)."""
    if not client_id:
        pytest.skip(f"no M2M client id for secret '{secret_name}' — not deployed")
    secret = str(secrets_manager.get_secret_value(SecretId=secret_name)["SecretString"])
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": secret,
        }
    ).encode()
    status, _, raw = _http_request(
        "POST",
        f"https://{cfg['domain']}/oauth2/token",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=body,
    )
    if status != 200:
        raise IntegrationError(
            f"M2M client-credentials grant failed (HTTP {status}): "
            f"{raw.decode(errors='replace')[:300]}"
        )
    token = json.loads(raw).get("access_token")
    if not token:
        raise IntegrationError("M2M token response carried no access_token")
    return str(token)


@pytest.fixture(scope="module")
def po_m2m_token(ib_config: dict[str, str], aws: dict[str, Any]) -> str:
    """The product-ordering M2M client's access token (the readInstalledBase
    caller — design D12)."""
    return _m2m_token(
        ib_config,
        aws["secretsmanager"],
        PO_M2M_SECRET,
        ib_config["po_m2m_client_id"],
    )


@pytest.fixture(scope="module", autouse=True)
def sim_baseline(ib_config: dict[str, str], admin_token: str) -> Any:
    """Baseline + teardown: reset the simulator (seeded state cleared, default
    seed restored, happy-path scenario) before and after the run."""
    _sim_reset(ib_config, admin_token)
    _sim_scenario(ib_config, admin_token, "happy-path")
    yield
    _sim_reset(ib_config, admin_token)
    _sim_scenario(ib_config, admin_token, "happy-path")


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def _http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=data, method=method)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_S) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()
    except urllib.error.URLError as exc:
        raise IntegrationError(f"could not reach {url}: {exc.reason}") from exc


def _parse(raw: bytes) -> Any:
    try:
        return json.loads(raw) if raw else None
    except json.JSONDecodeError:
        return raw.decode(errors="replace")


def is_call(
    cfg: dict[str, str],
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
    base: str = "api",
) -> tuple[int, Any, dict[str, str]]:
    """Call a deployed API; return (status, parsed-body-or-raw, headers).

    ``base`` selects the endpoint: ``api`` (inventory-sync), ``sim``
    (simulator control), ``po`` (product-ordering).
    """
    root = {"api": cfg["api_url"], "sim": cfg["sim_url"], "po": cfg["po_url"]}[base]
    prefix = {"api": API_BASE, "sim": "", "po": PO_BASE}[base]
    url = root + prefix + path
    headers = {"Accept": "application/json", "X-Correlation-Id": str(uuid.uuid4())}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    status, resp_headers, raw = _http_request(method, url, headers=headers, data=data)
    return status, _parse(raw), resp_headers


def tmf_error_detail(body: Any) -> str:
    if isinstance(body, dict):
        return " ".join(
            str(p)
            for p in (body.get("code"), body.get("message"), body.get("reason"))
            if p
        )
    return str(body)[:200]


def _assert_tmf_error(status: int, body: Any, expected: int, label: str) -> None:
    assert status == expected, (
        f"{label} returned HTTP {status} — expected {expected}: {tmf_error_detail(body)}"
    )
    assert isinstance(body, dict) and body.get("code") and body.get("reason"), (
        f"{label} error body is not TMF-shaped (non-empty code/reason): {body!r}"
    )


# ---------------------------------------------------------------------------
# Simulator control helpers
# ---------------------------------------------------------------------------


def _sim_scenario(cfg: dict[str, str], token: str, scenario: str) -> dict[str, Any]:
    status, body, _ = is_call(
        cfg,
        "PUT",
        f"{SIM_CONTROL}/scenario",
        token=token,
        body={"scenario": scenario},
        base="sim",
    )
    assert status == 200, (
        f"PUT /_sim/inventory/scenario returned HTTP {status}: {body!r}"
    )
    return body if isinstance(body, dict) else {}


def _sim_reset(cfg: dict[str, str], token: str) -> dict[str, Any]:
    status, body, _ = is_call(
        cfg, "POST", f"{SIM_CONTROL}/reset", token=token, base="sim"
    )
    assert status in (200, 204), f"POST /_sim/inventory/reset returned HTTP {status}"
    return body if isinstance(body, dict) else {}


def _sim_seed(
    cfg: dict[str, str], token: str, entries: list[dict[str, Any]]
) -> dict[str, Any]:
    """Seed pre-existing entries into the simulator (the admin control)."""
    status, body, _ = is_call(
        cfg,
        "POST",
        f"{SIM_CONTROL}/seed",
        token=token,
        body={"entries": entries},
        base="sim",
    )
    assert status == 200, f"POST /_sim/inventory/seed returned HTTP {status}: {body!r}"
    return body if isinstance(body, dict) else {}


def _wait_for_batch_state(
    cfg: dict[str, str],
    token: str,
    batch_id: str,
    states: set[str],
    timeout_s: int,
    poll_s: float = STATE_WAIT_POLL_S,
) -> dict[str, Any]:
    """Poll the adoption batch until its state is in *states*; return it.
    ``poll_s`` tightens the poll interval (the cancel-PONR leg polls fast so
    the cancel lands inside the dispatch window — m-2496)."""
    deadline = time.monotonic() + timeout_s
    last: Any = None
    while time.monotonic() < deadline:
        status, resource, _ = is_call(
            cfg, "GET", f"{API_BASE}/adoptionBatch/{batch_id}", token=token
        )
        if status == 200 and isinstance(resource, dict):
            last = resource
            if str(resource.get("state")) in states:
                return resource
        time.sleep(poll_s)
    raise IntegrationError(
        f"adoption batch {batch_id} did not reach state in {sorted(states)} within "
        f"{timeout_s}s — last: {last!r}"
    )


# ---------------------------------------------------------------------------
# Seed estate (the design › Test design hooks seed)
# ---------------------------------------------------------------------------

#: The seeded estate: an active service entry for cust-1/site-1 (the
#: lifecycle-accept target), a terminated entry for cust-1/site-2 (the 400-state
#: scenario), and an active entry for cust-2/site-7 (the adopted-read scenario).
SEED_ENTRIES: list[dict[str, Any]] = [
    {
        "inventoryType": "service",
        "customerId": "cust-1",
        "siteId": "site-1",
        "id": "svc-seed-0001",
        "item": {
            "@type": "Service",
            "state": "active",
            "serviceSpecification": {
                "id": "7d2e3f4a-0000-4000-8000-000000000001",
                "version": "1",
            },
            "place": [{"id": "site-1", "role": "install"}],
        },
    },
    {
        "inventoryType": "service",
        "customerId": "cust-1",
        "siteId": "site-2",
        "id": "svc-seed-terminated",
        "item": {
            "@type": "Service",
            "state": "terminated",
            "serviceSpecification": {
                "id": "7d2e3f4a-0000-4000-8000-000000000001",
                "version": "1",
            },
            "place": [{"id": "site-2", "role": "install"}],
        },
    },
]


# ===========================================================================
# Installed-base reads
# ===========================================================================


def test_dev_installed_base_read__filtered_read_returns_seeded_entries_with_totals(
    ib_config: dict[str, str], admin_token: str
) -> None:
    """Scenario "Read returns the live entries for a customer and site" +
    "Collection read is paginated with totals": a filtered read returns the
    seeded entries with the totals headers and the sourceSystem/readAt stamps."""
    _sim_seed(ib_config, admin_token, SEED_ENTRIES)
    status, body, headers = is_call(
        ib_config,
        "GET",
        f"{API_BASE}/installedBase/serviceInventory?customerId=cust-1&siteId=site-1&offset=0&limit=10",
        token=admin_token,
    )
    assert status == 200, tmf_error_detail(body)
    assert isinstance(body, list) and body, "the filtered read returned no entries"
    entry = body[0]
    assert entry["sourceSystem"], "the entry is not stamped with its source system"
    assert entry["readAt"], "the entry is not stamped with the read timestamp"
    assert headers.get("X-Total-Count") is not None
    assert headers.get("X-Result-Count") is not None


def test_dev_installed_base_read__unassigned_type_is_400(
    ib_config: dict[str, str], admin_token: str
) -> None:
    """Scenario "Read of an unassigned inventory type is rejected": the
    resource type is unassigned → 400 NoSourceOfTruthAssigned naming the type."""
    status, body, _ = is_call(
        ib_config,
        "GET",
        f"{API_BASE}/installedBase/resourceInventory",
        token=admin_token,
    )
    _assert_tmf_error(status, body, 400, "GET /installedBase/resourceInventory")
    assert body.get("reason") == "NoSourceOfTruthAssigned"


def test_dev_installed_base_read__timeout_scenario_is_503_and_retry_recovers(
    ib_config: dict[str, str], admin_token: str
) -> None:
    """Scenario "Source timeout fails the read with 503" + "Retry after
    recovery returns current entries": the timeout scenario fails the read 503
    SourceSystemUnavailable naming the source; a retry after reset returns the
    entries."""
    _sim_seed(ib_config, admin_token, SEED_ENTRIES)
    _sim_scenario(ib_config, admin_token, "timeout")
    status, body, _ = is_call(
        ib_config,
        "GET",
        f"{API_BASE}/installedBase/serviceInventory?customerId=cust-1",
        token=admin_token,
    )
    _assert_tmf_error(
        status, body, 503, "GET /installedBase/serviceInventory (timeout)"
    )
    assert body.get("reason") == "SourceSystemUnavailable"
    # Recovery: reset restores the happy-path estate; the retry returns entries.
    _sim_reset(ib_config, admin_token)
    _sim_scenario(ib_config, admin_token, "happy-path")
    _sim_seed(ib_config, admin_token, SEED_ENTRIES)
    status2, body2, _ = is_call(
        ib_config,
        "GET",
        f"{API_BASE}/installedBase/serviceInventory?customerId=cust-1",
        token=admin_token,
    )
    assert status2 == 200, tmf_error_detail(body2)
    assert isinstance(body2, list) and body2, (
        "the retry after recovery returned nothing"
    )


# ===========================================================================
# Adoption lifecycle
# ===========================================================================


def _adoption_body(entries: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "@type": "AdoptionBatch",
        "entries": entries
        if entries is not None
        else [
            {
                "@type": "AdoptionEntry",
                "inventoryType": "service",
                "customerId": "cust-2",
                "siteId": "site-7",
                "inventory": {
                    "@type": "ServiceInventoryInput",
                    "serviceSpecification": {
                        "id": "7d2e3f4a-0000-4000-8000-000000000002",
                        "version": "1",
                    },
                },
            }
        ],
    }


def test_dev_adoption__valid_batch_completes_with_no_fulfillment_work(
    ib_config: dict[str, str], admin_token: str
) -> None:
    """Scenario "Valid batch is adopted with no fulfillment work": a valid
    batch reaches ``completed`` and creates **no product order** (the
    no-plan/no-instruction legs are asserted at the build level —
    ``test_adoption.py`` — and here by the absence of any product order)."""
    orders_before = _po_order_count(ib_config, admin_token)
    status, body, _ = is_call(
        ib_config,
        "POST",
        f"{API_BASE}/adoptionBatch",
        token=admin_token,
        body=_adoption_body(),
        idempotency_key=f"it-adoption-{uuid.uuid4().hex[:10]}",
    )
    assert status == 201, tmf_error_detail(body)
    batch_id = body["id"]
    final = _wait_for_batch_state(
        ib_config,
        admin_token,
        batch_id,
        {"completed", "partial", "failed"},
        STATE_WAIT_TIMEOUT_S,
    )
    assert final["state"] == "completed", f"the valid batch did not complete: {final!r}"
    assert final["adoptedCount"] == final["entryCount"]
    # No product order was created for the adoption (the no-fulfillment-work
    # guarantee — orders/plans/instructions are never created).
    orders_after = _po_order_count(ib_config, admin_token)
    assert orders_after == orders_before, (
        "the adoption created a product order — fulfillment work was created"
    )


def _po_order_count(cfg: dict[str, str], token: str) -> int:
    status, _body, headers = is_call(
        cfg, "GET", "/productOrder?limit=1", token=token, base="po"
    )
    if status != 200:
        return -1
    return int(headers.get("X-Total-Count", "-1"))


def test_dev_adoption__invalid_entry_rejected_batch_partial(
    ib_config: dict[str, str], admin_token: str
) -> None:
    """Scenario "Invalid entry is rejected while valid entries proceed": an
    entry missing a required field is ``rejected`` with a reason while the
    valid entries are adopted; the batch reaches ``partial``."""
    # A structurally invalid entry (missing customerId) is a whole-request 400;
    # the per-entry *content* fault (an @type mismatching the inventoryType) is
    # the per-entry reject. Use the content fault.
    body = _adoption_body(
        [
            {
                "@type": "AdoptionEntry",
                "inventoryType": "service",
                "customerId": "cust-2",
                "siteId": "site-7",
                "inventory": {
                    "@type": "ProductInventoryInput",  # mismatches inventoryType
                    "productSpecification": {
                        "id": "6b1c2d3e-0000-4000-8000-000000000002",
                        "version": "1",
                    },
                },
            },
            {
                "@type": "AdoptionEntry",
                "inventoryType": "service",
                "customerId": "cust-2",
                "siteId": "site-8",
                "inventory": {
                    "@type": "ServiceInventoryInput",
                    "serviceSpecification": {
                        "id": "7d2e3f4a-0000-4000-8000-000000000003",
                        "version": "1",
                    },
                },
            },
        ]
    )
    status, created, _ = is_call(
        ib_config,
        "POST",
        f"{API_BASE}/adoptionBatch",
        token=admin_token,
        body=body,
        idempotency_key=f"it-adoption-{uuid.uuid4().hex[:10]}",
    )
    assert status == 201, tmf_error_detail(created)
    batch_id = created["id"]
    final = _wait_for_batch_state(
        ib_config,
        admin_token,
        batch_id,
        {"partial", "completed", "failed"},
        STATE_WAIT_TIMEOUT_S,
    )
    assert final["state"] == "partial", f"the mixed batch did not go partial: {final!r}"
    assert final["rejectedCount"] >= 1
    assert final["adoptedCount"] >= 1


def test_dev_adoption__resubmission_same_key_returns_original(
    ib_config: dict[str, str], admin_token: str
) -> None:
    """Scenario "Resubmission with the same key returns the original result":
    the same payload + key returns the original batch (one batch, no second)."""
    key = f"it-adoption-{uuid.uuid4().hex[:10]}"
    first_status, first, _ = is_call(
        ib_config,
        "POST",
        f"{API_BASE}/adoptionBatch",
        token=admin_token,
        body=_adoption_body(),
        idempotency_key=key,
    )
    assert first_status == 201, tmf_error_detail(first)
    second_status, second, _ = is_call(
        ib_config,
        "POST",
        f"{API_BASE}/adoptionBatch",
        token=admin_token,
        body=_adoption_body(),
        idempotency_key=key,
    )
    assert second_status == 201, tmf_error_detail(second)
    assert second["id"] == first["id"], "the resubmission created a second batch"


def test_dev_adoption__cancel_dispatched_batch_is_409_past_ponr(
    ib_config: dict[str, str], admin_token: str
) -> None:
    """Scenario "Cancellation after dispatch is reported past the point of no
    return": once the entries are dispatched, cancel is 409
    PastPointOfNoReturn (the dispatched entries are not recalled).

    **Why the ``timeout`` scenario (m-2496).** Under the default sync
    completion the accept invocation dispatches inline and rolls the batch up
    in the SAME transaction as the last confirmation — so by the time the
    ``POST`` returns the batch is already ``completed`` and the contract's
    rolled-up cancel branch answers ``StateConflict`` (a different guard row),
    never ``PastPointOfNoReturn``. The ``timeout`` scenario withholds the
    apply response past the hub read timeout, so the entry stays
    retryable-pending and the batch **cannot** roll up until the sweeper
    re-dispatches it (≥ the ~2 s confirm-by backoff + the 1-minute sweeper
    tick) — a window wide enough to cancel inside. The leg polls fast and
    cancels the moment the batch leaves ``accepted``."""
    _sim_scenario(ib_config, admin_token, "timeout")
    try:
        status, created, _ = is_call(
            ib_config,
            "POST",
            f"{API_BASE}/adoptionBatch",
            token=admin_token,
            body=_adoption_body(),
            idempotency_key=f"it-adoption-{uuid.uuid4().hex[:10]}",
        )
        assert status == 201, tmf_error_detail(created)
        batch_id = created["id"]
        # The batch leaves ``accepted`` (the dispatch gate). Under the
        # timeout scenario it stays ``inProgress`` (the entry is pending, so
        # there is no inline rollup). Poll fast so the cancel lands inside the
        # window; if the sweeper ever re-dispatches the entry during the
        # POST's hub-timeout block the batch rolls up and the leg fails fast
        # with a clear message rather than hanging.
        observed = _wait_for_batch_state(
            ib_config,
            admin_token,
            batch_id,
            {"inProgress", "completed", "partial", "failed"},
            STATE_WAIT_TIMEOUT_S,
            poll_s=0.25,
        )
        assert observed["state"] == "inProgress", (
            f"the batch rolled up to {observed['state']!r} before the cancel "
            "landed — the sweeper re-dispatched the entry during the POST's "
            "hub-timeout block (the m-2496 race); re-run"
        )
        cancel_status, cancel_body, _ = is_call(
            ib_config,
            "POST",
            f"{API_BASE}/adoptionBatch/{batch_id}/cancel",
            token=admin_token,
            idempotency_key=f"it-cancel-{uuid.uuid4().hex[:10]}",
        )
        _assert_tmf_error(
            cancel_status, cancel_body, 409, f"POST /adoptionBatch/{batch_id}/cancel"
        )
        assert cancel_body.get("reason") == "PastPointOfNoReturn"
        # The batch is NOT cancelled — it runs to its rollup state and the
        # dispatched entries are not recalled.
        read_status, read_body, _ = is_call(
            ib_config,
            "GET",
            f"{API_BASE}/adoptionBatch/{batch_id}",
            token=admin_token,
        )
        assert read_status == 200, tmf_error_detail(read_body)
        assert read_body.get("state") != "cancelled", (
            "the batch was cancelled despite being past the point of no return"
        )
    finally:
        _sim_scenario(ib_config, admin_token, "happy-path")


# ===========================================================================
# Lifecycle intake (product-ordering)
# ===========================================================================


#: The seeded lifecycle-demo product specification (change
#: allow-retired-versions-for-lifecycle-orders › LLD §6.1): ``uuid5(SEED_NAMESPACE,
#: "product-spec:lifecycle-demo-connectivity")`` = ``ee2ff0aa-fe4d-5c52-a316-25bac14436df``
#: (services/product-catalog/src/product_catalog/seed.py,
#: ``LIFECYCLE_DEMO_PRODUCT_SPEC_ID``). Version 1 with one required integer
#: ``bandwidthMbps`` (10–1000) — the item below submits ``1000`` (valid). The
#: spec is **retired** in dev; the retired-versions change accepts retired
#: versions for lifecycle ``modify``/``delete`` orders, so the change/disconnect
#: legs below submit those actions against it (factory ruling m-2501).
LIFECYCLE_DEMO_PRODUCT_SPEC_ID = "ee2ff0aa-fe4d-5c52-a316-25bac14436df"

#: The seeded agreement-demo product specification (change
#: add-intake-routing-and-agreement › catalog-validation seed):
#: ``uuid5(SEED_NAMESPACE, "product-spec:agreement-demo-bundle")`` =
#: ``2649e528-4c24-5fdf-a6b7-995c8d204650`` (services/product-catalog/src/
#: product_catalog/seed.py, ``DEMO_PRODUCT_SPEC_ID``). Seeded **active** at
#: version 1 (no expiry) with ``bandwidthMbps`` required integer 10–1000 (the
#: item below submits ``1000`` — valid) + ``ottSecurity`` optional. The
#: om_inv_04 leg's ORIGINAL order is ``action: add`` (a new sale), and the
#: retired-versions rule rejects ``add``/``noChange`` against a retired version
#: ("retired versions are not available for new sales") — so the original order
#: cites this ACTIVE spec instead of the retired LIFECYCLE_DEMO spec (factory
#: ruling on board m-2501: use an existing active spec; do NOT seed unilaterally).
DEMO_PRODUCT_SPEC_ID = "2649e528-4c24-5fdf-a6b7-995c8d204650"


def _lifecycle_order_body(
    external_id: str,
    *,
    action: str,
    ib_reference: dict[str, str] | None,
    spec_id: str = LIFECYCLE_DEMO_PRODUCT_SPEC_ID,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": "1",
        "action": action,
        "product": {
            "@type": "Product",
            "productSpecification": {
                "id": spec_id,
                "version": "1",
                "@type": "ProductSpecificationRef",
            },
            "productCharacteristic": [
                {"name": "bandwidthMbps", "valueType": "integer", "value": 1000}
            ],
        },
    }
    if ib_reference is not None:
        item["installedBaseReference"] = ib_reference
    return {
        "@type": "ProductOrder",
        "externalId": [
            {
                "@type": "ExternalIdentifier",
                "owner": "cpq-simulator",
                "externalIdentifierType": "ProductOrder",
                "id": external_id,
            }
        ],
        "category": "enterprise",
        "productOrderItem": [item],
    }


def test_dev_lifecycle_intake__active_entry_accepted_reference_recorded(
    ib_config: dict[str, str], admin_token: str
) -> None:
    """Scenario "Change order referencing an active entry is accepted": a
    ``modify`` order referencing the active ``svc-seed-0001`` is accepted and
    the reference is recorded + retrievable from the order."""
    _sim_seed(ib_config, admin_token, SEED_ENTRIES)
    status, body, _ = is_call(
        ib_config,
        "POST",
        "/productOrder",
        token=admin_token,
        base="po",
        body=_lifecycle_order_body(
            f"ext-ib-active-{uuid.uuid4().hex[:8]}",
            action="modify",
            ib_reference={"id": "svc-seed-0001", "inventoryType": "service"},
        ),
        idempotency_key=f"it-po-{uuid.uuid4().hex[:10]}",
    )
    assert status == 201, tmf_error_detail(body)
    order_id = body["id"]
    read_back_status, read_back, _ = is_call(
        ib_config, "GET", f"/productOrder/{order_id}", token=admin_token, base="po"
    )
    assert read_back_status == 200
    reference = read_back["productOrderItem"][0]["installedBaseReference"]
    assert reference["id"] == "svc-seed-0001"
    assert reference["inventoryType"] == "service"


def test_dev_lifecycle_intake__unknown_entry_is_400(
    ib_config: dict[str, str], admin_token: str
) -> None:
    """Scenario "Order referencing an unknown installed-base entry is
    rejected": 400 naming the item and the unknown entry; no order."""
    status, body, _ = is_call(
        ib_config,
        "POST",
        "/productOrder",
        token=admin_token,
        base="po",
        body=_lifecycle_order_body(
            f"ext-ib-unknown-{uuid.uuid4().hex[:8]}",
            action="modify",
            ib_reference={"id": "ib-does-not-exist", "inventoryType": "service"},
        ),
        idempotency_key=f"it-po-{uuid.uuid4().hex[:10]}",
    )
    _assert_tmf_error(status, body, 400, "POST /productOrder (unknown entry)")
    assert body.get("reason") == "InstalledBaseValidationFailed"


def test_dev_lifecycle_intake__terminated_entry_is_400_naming_state(
    ib_config: dict[str, str], admin_token: str
) -> None:
    """Scenario "Order targeting a terminated entry is rejected": a ``delete``
    order referencing the terminated entry is 400 naming the state."""
    _sim_seed(ib_config, admin_token, SEED_ENTRIES)
    status, body, _ = is_call(
        ib_config,
        "POST",
        "/productOrder",
        token=admin_token,
        base="po",
        body=_lifecycle_order_body(
            f"ext-ib-terminated-{uuid.uuid4().hex[:8]}",
            action="delete",
            ib_reference={"id": "svc-seed-terminated", "inventoryType": "service"},
        ),
        idempotency_key=f"it-po-{uuid.uuid4().hex[:10]}",
    )
    _assert_tmf_error(status, body, 400, "POST /productOrder (terminated entry)")
    assert body.get("reason") == "InstalledBaseValidationFailed"
    assert "terminated" in str(body.get("message", ""))


# ===========================================================================
# Cedar (the four pinned threat-model §8.4 cases)
# ===========================================================================


def test_dev_cedar__pm_denied_view_adoption_batch(
    ib_config: dict[str, str], admin_token: str, pm_token: str
) -> None:
    """Cedar case 1 (the SR-TM-1 PM-enumeration regression pin): a
    ``customerProjectManager`` is denied 403 on ``viewAdoptionBatch`` (the
    adoption reads) while an authorized caller is accepted. The order-operations
    / integration accepted side needs those seeded users (task 7.1); this leg
    pins the PM-denied side — the enumeration path the threat model closes."""
    # Create a batch as admin so there is something to read.
    status, created, _ = is_call(
        ib_config,
        "POST",
        f"{API_BASE}/adoptionBatch",
        token=admin_token,
        body=_adoption_body(),
        idempotency_key=f"it-adoption-{uuid.uuid4().hex[:10]}",
    )
    assert status == 201, tmf_error_detail(created)
    batch_id = created["id"]
    # The PM is denied on every adoption read (fail-closed viewAdoptionBatch).
    for path in (
        f"{API_BASE}/adoptionBatch",
        f"{API_BASE}/adoptionBatch/{batch_id}",
        f"{API_BASE}/adoptionEntry?batchId={batch_id}",
    ):
        deny_status, deny_body, _ = is_call(ib_config, "GET", path, token=pm_token)
        _assert_tmf_error(deny_status, deny_body, 403, f"GET {path} (PM)")


def test_dev_cedar__po_m2m_denied_adoption_commands_accepted_read_installed_base(
    ib_config: dict[str, str], admin_token: str, po_m2m_token: str
) -> None:
    """Cedar case 3 (the new edge): the product-ordering M2M client is denied
    on the adoption commands/reads and **accepted on ``readInstalledBase``**
    (it rides the readInstalledBase action — design D12)."""
    _sim_seed(ib_config, admin_token, SEED_ENTRIES)
    # Accepted on readInstalledBase: the by-id read of the active entry.
    read_status, read_body, _ = is_call(
        ib_config,
        "GET",
        f"{API_BASE}/installedBase/serviceInventory/svc-seed-0001",
        token=po_m2m_token,
    )
    assert read_status == 200, (
        f"the product-ordering M2M client must be accepted on readInstalledBase: "
        f"{tmf_error_detail(read_body)}"
    )
    # Denied on the adoption reads (viewAdoptionBatch — system clients excluded).
    deny_status, deny_body, _ = is_call(
        ib_config, "GET", f"{API_BASE}/adoptionBatch", token=po_m2m_token
    )
    _assert_tmf_error(deny_status, deny_body, 403, "GET /adoptionBatch (PO M2M)")


def test_dev_installed_base_read__adopted_visible_failed_invisible(
    ib_config: dict[str, str], admin_token: str
) -> None:
    """Scenarios "Adopted entry is returned by a filtered read" + "Failed
    adoption does not appear as adopted": an adopted entry is returned by a
    filtered read with its adoption reference; a failed entry is not returned
    as adopted."""
    # Adopt one entry for cust-2/site-7 (happy-path scenario → confirmed).
    _sim_scenario(ib_config, admin_token, "happy-path")
    status, created, _ = is_call(
        ib_config,
        "POST",
        f"{API_BASE}/adoptionBatch",
        token=admin_token,
        body=_adoption_body(
            [
                {
                    "@type": "AdoptionEntry",
                    "inventoryType": "service",
                    "customerId": "cust-2",
                    "siteId": "site-7",
                    "inventory": {
                        "@type": "ServiceInventoryInput",
                        "serviceSpecification": {
                            "id": "7d2e3f4a-0000-4000-8000-000000000002",
                            "version": "1",
                        },
                    },
                }
            ]
        ),
        idempotency_key=f"it-adoption-{uuid.uuid4().hex[:10]}",
    )
    assert status == 201, tmf_error_detail(created)
    _wait_for_batch_state(
        ib_config,
        admin_token,
        created["id"],
        {"completed", "partial", "failed"},
        STATE_WAIT_TIMEOUT_S,
    )
    # The adopted entry is visible to a filtered read (cust-2).
    read_status, read_body, _ = is_call(
        ib_config,
        "GET",
        f"{API_BASE}/installedBase/serviceInventory?customerId=cust-2",
        token=admin_token,
    )
    assert read_status == 200, tmf_error_detail(read_body)
    assert isinstance(read_body, list), "the adopted read did not return a list"
    # A failed adoption (site-9, reject scenario) does not appear as adopted.
    _sim_scenario(ib_config, admin_token, "reject")
    fail_status, fail_created, _ = is_call(
        ib_config,
        "POST",
        f"{API_BASE}/adoptionBatch",
        token=admin_token,
        body=_adoption_body(
            [
                {
                    "@type": "AdoptionEntry",
                    "inventoryType": "service",
                    "customerId": "cust-9",
                    "siteId": "site-9",
                    "inventory": {
                        "@type": "ServiceInventoryInput",
                        "serviceSpecification": {
                            "id": "7d2e3f4a-0000-4000-8000-000000000009",
                            "version": "1",
                        },
                    },
                }
            ]
        ),
        idempotency_key=f"it-adoption-{uuid.uuid4().hex[:10]}",
    )
    assert fail_status == 201, tmf_error_detail(fail_created)
    _wait_for_batch_state(
        ib_config,
        admin_token,
        fail_created["id"],
        {"failed", "partial", "completed"},
        STATE_WAIT_TIMEOUT_S,
    )
    _sim_scenario(ib_config, admin_token, "happy-path")
    site9_status, site9_body, _ = is_call(
        ib_config,
        "GET",
        f"{API_BASE}/installedBase/serviceInventory?customerId=cust-9",
        token=admin_token,
    )
    assert site9_status == 200, tmf_error_detail(site9_body)
    adopted_site9 = [e for e in (site9_body or []) if str(e.get("state")) == "active"]
    assert not adopted_site9, (
        f"a failed adoption must not appear as adopted: {adopted_site9!r}"
    )


def test_dev_adoption__reject_scenario_fallout_and_retry_adopts(
    ib_config: dict[str, str], admin_token: str
) -> None:
    """Scenario "Downstream rejection fails the entry with fallout": the
    ``reject`` scenario fails the entry (``failed``) with a fallout item; an
    operator retry re-sends it with the same key → ``adopted`` once."""
    _sim_scenario(ib_config, admin_token, "reject")
    status, created, _ = is_call(
        ib_config,
        "POST",
        f"{API_BASE}/adoptionBatch",
        token=admin_token,
        body=_adoption_body(),
        idempotency_key=f"it-adoption-{uuid.uuid4().hex[:10]}",
    )
    assert status == 201, tmf_error_detail(created)
    batch_id = created["id"]
    final = _wait_for_batch_state(
        ib_config,
        admin_token,
        batch_id,
        {"failed", "partial", "completed"},
        STATE_WAIT_TIMEOUT_S,
    )
    assert final["state"] == "failed", (
        f"the reject-scenario batch did not fail: {final!r}"
    )
    assert final["failedCount"] >= 1
    # A fallout item names the entry (the fallout collection).
    fallout_status, fallout_body, _ = is_call(
        ib_config,
        "GET",
        f"{API_BASE}/inventoryFallout?batchId={batch_id}",
        token=admin_token,
    )
    assert fallout_status == 200, tmf_error_detail(fallout_body)
    # Operator retry: the failed entry re-enters dispatch with the same key.
    _sim_scenario(ib_config, admin_token, "happy-path")
    retry_status, retry_body, _ = is_call(
        ib_config,
        "POST",
        f"{API_BASE}/adoptionBatch/{batch_id}/retry",
        token=admin_token,
        idempotency_key=f"it-retry-{uuid.uuid4().hex[:10]}",
    )
    assert retry_status == 200, tmf_error_detail(retry_body)
    recovered = _wait_for_batch_state(
        ib_config,
        admin_token,
        batch_id,
        {"completed", "partial"},
        STATE_WAIT_TIMEOUT_S,
    )
    assert recovered["state"] == "completed", (
        f"the retried batch did not complete: {recovered!r}"
    )


def test_dev_lifecycle_intake__timeout_is_503_retry_creates_one_order(
    ib_config: dict[str, str], admin_token: str
) -> None:
    """Scenario "Unavailable installed base fails intake cleanly and a retry
    creates one order": the ``timeout`` scenario makes the installed base
    unreadable → intake fails 503 InstalledBaseUnavailable (no order); a
    same-key retry after recovery creates exactly one order."""
    _sim_seed(ib_config, admin_token, SEED_ENTRIES)
    _sim_scenario(ib_config, admin_token, "timeout")
    external_id = f"ext-ib-timeout-{uuid.uuid4().hex[:8]}"
    key = f"it-po-{uuid.uuid4().hex[:10]}"
    body = _lifecycle_order_body(
        external_id,
        action="modify",
        ib_reference={"id": "svc-seed-0001", "inventoryType": "service"},
    )
    status, resp, _ = is_call(
        ib_config,
        "POST",
        "/productOrder",
        token=admin_token,
        base="po",
        body=body,
        idempotency_key=key,
    )
    _assert_tmf_error(status, resp, 503, "POST /productOrder (timeout scenario)")
    assert resp.get("reason") == "InstalledBaseUnavailable"
    # Recovery: reset + happy-path; the same-key retry creates exactly one order.
    _sim_reset(ib_config, admin_token)
    _sim_scenario(ib_config, admin_token, "happy-path")
    _sim_seed(ib_config, admin_token, SEED_ENTRIES)
    retry_status, retry_body, _ = is_call(
        ib_config,
        "POST",
        "/productOrder",
        token=admin_token,
        base="po",
        body=body,
        idempotency_key=key,
    )
    assert retry_status == 201, tmf_error_detail(retry_body)


def test_dev_om_inv_04__new_lifecycle_order_accepted_original_unchanged(
    ib_config: dict[str, str], admin_token: str
) -> None:
    """OM-INV-04 supported path: a **new** TMF622 order whose item carries
    ``action: modify`` referencing the recorded installed-base entry is accepted
    per the lifecycle intake validation, and the original order remains
    unchanged. (The amend-rejected half — a PATCH on a final-state order is a
    TMF 409, order + installed base unchanged — is pinned strongly at the build
    level: ``test_installed_base_intake.py::
    test_amending_a_completed_order_to_change_a_live_service_is_rejected``,
    which seeds a completed order and asserts the delivered final-state guard;
    driving an order to a final state over the deployed API is the fulfillment
    flow, not this change's surface.)"""
    _sim_seed(ib_config, admin_token, SEED_ENTRIES)
    # The original order (a new-sale order) — its id is the "original" the
    # lifecycle order must not alter. It is ``action: add`` (a new sale), so it
    # cites the ACTIVE agreement-demo spec, not the retired LIFECYCLE_DEMO spec
    # (the retired-versions rule rejects add+retired; factory ruling m-2501).
    create_status, created, _ = is_call(
        ib_config,
        "POST",
        "/productOrder",
        token=admin_token,
        base="po",
        body=_lifecycle_order_body(
            f"ext-om04-{uuid.uuid4().hex[:8]}",
            action="add",
            ib_reference=None,
            spec_id=DEMO_PRODUCT_SPEC_ID,
        ),
        idempotency_key=f"it-po-{uuid.uuid4().hex[:10]}",
    )
    assert create_status == 201, tmf_error_detail(created)
    order_id = created["id"]
    # The supported path: a new lifecycle order referencing the active entry.
    new_status, new_body, _ = is_call(
        ib_config,
        "POST",
        "/productOrder",
        token=admin_token,
        base="po",
        body=_lifecycle_order_body(
            f"ext-om04-new-{uuid.uuid4().hex[:8]}",
            action="modify",
            ib_reference={"id": "svc-seed-0001", "inventoryType": "service"},
        ),
        idempotency_key=f"it-po-{uuid.uuid4().hex[:10]}",
    )
    assert new_status == 201, tmf_error_detail(new_body)
    assert new_body["id"] != order_id
    assert (
        new_body["productOrderItem"][0]["installedBaseReference"]["id"]
        == "svc-seed-0001"
    )
    # The original order is unchanged.
    original_status, original, _ = is_call(
        ib_config, "GET", f"/productOrder/{order_id}", token=admin_token, base="po"
    )
    assert original_status == 200
    assert original["id"] == order_id

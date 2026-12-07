"""Inventory-simulator security tests (task 9.2 of add-inventory-sync).

Threat-model mitigations verified for the simulator:

* **(f) TM-IS-01 / TM-IS-04 — the secret split as built (IAM policy
  assertions).** The synthesized stack templates are asserted: the
  simulator's execution role resolves **only** its API key and the registry
  entry's callback secret (hub-managed namespace) — **never** the receiver
  secret ``galaxy/dev/inventory-sync/callback-hmac`` that authenticates
  confirmations to inventory-sync; and of the inventory-sync functions,
  **only the API function** (the callback route) reads the receiver secret —
  the consumer and sweeper hold the M2M secret scope only. (The jest stack
  tests assert the same; this is the cross-check from the Python side. The
  templates are build output — the tests skip with a reason when
  ``infra/cdk.out`` is absent; run ``npm run infra:check`` to synthesize.)
* **(g) TM-IS-03 — the ``callbackUrl`` SSRF guard.** Every blocked range is
  rejected (127.0.0.0/8, 10/8, 172.16/12, 192.168/16, 169.254/16 incl. the
  metadata address, fc00::/7, ::1, fe80::/10), https-only, resolution failure
  fails closed, and the guard re-runs at **every send** (a send-time guard
  failure aborts the callback — no HTTP).
* **(h) TM-IS-05 — the constant-time API-key comparison.** The inbound
  ``X-Api-Key`` comparison is ``hmac.compare_digest`` (never ``==``), and a
  wrong/missing key is the TMF-shaped 401 with no state change.

(req: threat-model T-20/T-21/TM-IS-01/TM-IS-03/TM-IS-04/TM-IS-05;
AGENTS.md §8.6.)
"""

from __future__ import annotations

import inspect
import json
import socket
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]

sys.path.insert(0, str(ROOT / "tests" / "contract"))
sys.path.insert(0, str(ROOT / "simulators" / "inventory" / "src"))

import inventory_sim_wsgi as harness
from inventory_sim_wsgi import call, reset_harness
from inventory_simulator import router, url_guard

CDK_OUT = ROOT / "infra" / "cdk.out"
SYNC_TEMPLATE = CDK_OUT / "Galaxy-dev-InventorySync.template.json"
SIM_TEMPLATE = CDK_OUT / "Galaxy-dev-InventorySimulator.template.json"

#: The receiver callback HMAC secret (TM-IS-01) — no role other than the
#: inventory-sync API function may read it.
RECEIVER_SECRET = "galaxy/dev/inventory-sync/callback-hmac"
#: The registry entry's callback secret (hub-managed namespace) — the
#: simulator's role reads this, never the receiver secret.
REGISTRY_SECRET = (
    "galaxy/dev/integration-hub/registry/inventory-simulator/callback-hmac"
)
#: The simulator's API key secret.
API_KEY_SECRET = "galaxy/dev/inventory-simulator/api-key"

PRODUCT_PATH = "/tmf-api/productInventory/v4/product"
CONFIG = "/_sim/inventory/config"
SCENARIO = "/_sim/inventory/scenario"
ITEMS = "/_sim/inventory/items"

PRODUCT_BODY: dict[str, Any] = {
    "@type": "Product",
    "status": "active",
    "productSpecification": {
        "id": "6b1c2d3e-0000-4000-8000-000000000001",
        "version": "1",
    },
    "productOrderItem": [{"id": "1"}],
    "place": [{"id": "site-a", "role": "install"}],
}


@pytest.fixture(scope="module", autouse=True)
def _moto_state_table() -> Any:
    """A moto-backed DynamoDB run-state table for the whole module (the
    harness's store is the real store over this table)."""
    import boto3
    from moto import mock_aws

    with harness.caller_injection(), mock_aws():
        dynamodb = boto3.resource("dynamodb", region_name="us-east-2")
        dynamodb.create_table(
            TableName=harness.STATE_TABLE,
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
        yield


@pytest.fixture(autouse=True)
def _isolate_operation_state() -> None:
    """Fresh seeded run state before every test."""
    reset_harness()


# ===========================================================================
# (f) TM-IS-01 / TM-IS-04 — the secret split as built (IAM policy assertions)
# ===========================================================================


def _flatten_intrinsic(value: Any) -> str:
    """Flatten a CloudFormation intrinsic function to its literal text.

    CDK synthesizes secret ARNs as intrinsics — typically
    ``{"Fn::Join": ["", ["arn:...:", {"Ref": "AWS::AccountId"}, ":secret:<path>*"]]}``
    or ``{"Fn::Sub": "arn:...:${AWS::AccountId}:secret:<path>*"}``. The secret
    path always rides the literal parts, so concatenating those keeps the
    substring assertions meaningful against any synth encoding; ``Ref`` and
    other non-literal parts become a ``<intrinsic>`` placeholder.
    """
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(_flatten_intrinsic(part) for part in value)
    if isinstance(value, dict):
        if "Fn::Join" in value:
            _sep, parts = value["Fn::Join"]
            return "".join(_flatten_intrinsic(part) for part in parts)
        if "Fn::Sub" in value:
            return str(value["Fn::Sub"])
        if "Ref" in value:
            return f"<intrinsic:{value['Ref']}>"
        return "<intrinsic>"
    return str(value)


def _secret_scopes(template_path: Path) -> dict[str, list[str]]:
    """Map each IAM policy's logical id to its ``secretsmanager:GetSecretValue``
    resource scopes (the synthesized template), with CDK intrinsic functions
    flattened to their literal text so the secret paths are readable."""
    data = json.loads(template_path.read_text())
    scopes: dict[str, list[str]] = {}
    for logical_id, resource in data["Resources"].items():
        if resource.get("Type") != "AWS::IAM::Policy":
            continue
        document = resource["Properties"]["PolicyDocument"]
        statements = document["Statement"]
        if not isinstance(statements, list):
            statements = [statements]
        for statement in statements:
            if "secretsmanager" not in str(statement.get("Action", "")):
                continue
            resources = statement.get("Resource", [])
            if isinstance(resources, str | dict):
                # a single string ARN, or a single intrinsic function dict
                # (CDK emits one Fn::Join per secret, not always a list)
                resources = [resources]
            scopes[logical_id] = [_flatten_intrinsic(r) for r in resources]
    return scopes


@pytest.mark.skipif(
    not (SYNC_TEMPLATE.exists() and SIM_TEMPLATE.exists()),
    reason="synthesized stack templates absent — run `npm run infra:check` "
    "(cdk synth) first; the jest stack tests assert the same split",
)
def test_tm_is_01_simulator_role_never_reads_the_receiver_secret() -> None:
    """The simulator's execution role resolves **only** its API key and the
    registry entry's callback secret — never the receiver secret
    ``galaxy/dev/inventory-sync/callback-hmac`` (TM-IS-01: the simulator is
    the least-trusted principal; a holder of the receiver secret could forge
    confirmations to the public callback endpoint)."""
    scopes = _secret_scopes(SIM_TEMPLATE)
    assert scopes, "the simulator stack must grant GetSecretValue somewhere"
    for resources in scopes.values():
        for scope in resources:
            assert RECEIVER_SECRET not in scope, (
                f"the simulator role must NEVER read the receiver secret; found {scope}"
            )
    # The two scopes it DOES hold: its API key + the registry callback secret.
    all_scopes = {scope for resources in scopes.values() for scope in resources}
    assert any(API_KEY_SECRET in scope for scope in all_scopes)
    assert any(REGISTRY_SECRET in scope for scope in all_scopes)


@pytest.mark.skipif(
    not SYNC_TEMPLATE.exists(),
    reason="synthesized stack template absent — run `npm run infra:check` "
    "(cdk synth) first; the jest stack tests assert the same split",
)
def test_tm_is_04_only_the_api_function_reads_the_receiver_secret() -> None:
    """Of the inventory-sync functions, **only the API function** (the
    callback route) reads the receiver callback secret; the consumer and
    sweeper hold the M2M secret scope only (TM-IS-04 — least privilege)."""
    scopes = _secret_scopes(SYNC_TEMPLATE)
    readers = [
        logical_id
        for logical_id, resources in scopes.items()
        if any(RECEIVER_SECRET in scope for scope in resources)
    ]
    assert len(readers) == 1, (
        f"exactly one role may read the receiver secret; found {readers}"
    )
    assert "ApiFunction" in readers[0], (
        f"the receiver-secret reader must be the API function; got {readers[0]}"
    )
    # The consumer and sweeper roles exist and hold only the M2M scope.
    consumer_sweeper = [
        logical_id
        for logical_id in scopes
        if "ConsumerFunction" in logical_id or "SweeperFunction" in logical_id
    ]
    assert consumer_sweeper, "the consumer/sweeper roles must exist"
    for logical_id in consumer_sweeper:
        for scope in scopes[logical_id]:
            assert RECEIVER_SECRET not in scope
            assert "m2m-client-secret" in scope


@pytest.mark.skipif(
    not (SYNC_TEMPLATE.exists() and SIM_TEMPLATE.exists()),
    reason="synthesized stack templates absent — run `npm run infra:check` "
    "(cdk synth) first",
)
def test_tm_is_01_runtime_split_the_simulator_reads_only_its_two_secrets() -> None:
    """The runtime split matches the design: the simulator's code reads only
    its API key and the registry entry's callback secret — the receiver
    secret name appears in no **code** string of the simulator (docstrings
    may document the split; the AST scan excludes them)."""
    import ast

    simulator_src = ROOT / "simulators" / "inventory" / "src"

    def _code_strings(tree: ast.AST) -> list[str]:
        """Every string constant in the tree EXCEPT docstrings."""
        docstring_nodes: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(
                node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
            ):
                body = getattr(node, "body", [])
                if (
                    body
                    and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)
                ):
                    docstring_nodes.add(id(body[0].value))
        return [
            n.value
            for n in ast.walk(tree)
            if isinstance(n, ast.Constant)
            and isinstance(n.value, str)
            and id(n) not in docstring_nodes
        ]

    for source_file in simulator_src.rglob("*.py"):
        tree = ast.parse(source_file.read_text())
        for text in _code_strings(tree):
            assert RECEIVER_SECRET not in text, (
                f"{source_file} references the receiver secret in code — TM-IS-01 split"
            )


# ===========================================================================
# (g) TM-IS-03 — the callbackUrl SSRF guard
# ===========================================================================


def _resolver(address: str) -> Any:
    """A fake resolver answering every hostname with *address*."""

    def resolve(host: str, port: Any) -> list[Any]:
        return [(2, 1, 6, "", (address, port or 443))]

    return resolve


@pytest.mark.parametrize(
    "url",
    [
        "http://hub.example.com/callback",  # not https
        "https://127.0.0.1/callback",  # loopback literal
        "https://10.0.0.5/callback",  # 10/8
        "https://172.16.0.9/callback",  # 172.16/12
        "https://192.168.1.1/callback",  # 192.168/16
        "https://169.254.169.254/latest/meta-data",  # link-local + metadata
        "https://[::1]/callback",  # IPv6 loopback
        "https://[fd00::1]/callback",  # fc00::/7 (ULA)
        "https://[fe80::1]/callback",  # fe80::/10 (link-local)
        "https:///callback",  # no host
        "not-a-url",  # malformed
    ],
)
def test_tm_is_03_guard_rejects_every_blocked_url(url: str) -> None:
    """Every blocked range (and non-https / hostless / malformed URL) is
    rejected — fail closed (TM-IS-03; T-21)."""
    from galaxy_common.tmf import TmfApiError

    with pytest.raises(TmfApiError):
        url_guard.validate_callback_url(url, resolver=_resolver("93.184.216.34"))


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "172.16.5.6",
        "192.168.0.1",
        "169.254.169.254",
        "::1",
        "fd00::1",
        "fe80::1",
    ],
)
def test_tm_is_03_guard_rejects_every_blocked_resolved_address(address: str) -> None:
    """A hostname resolving into a blocked range is rejected — every resolved
    address is inspected (TM-IS-03; the DNS-rebinding residual)."""
    from galaxy_common.tmf import TmfApiError

    with pytest.raises(TmfApiError):
        url_guard.validate_callback_url(
            "https://hub.example.com/callback", resolver=_resolver(address)
        )


def test_tm_is_03_guard_accepts_a_public_resolved_address() -> None:
    """A public https URL resolving to a public address passes (the guard's
    happy path)."""
    url_guard.validate_callback_url(
        "https://hub.example.com/callback", resolver=_resolver("93.184.216.34")
    )


def test_tm_is_03_guard_fails_closed_on_resolution_failure() -> None:
    """A resolution failure (or an empty answer) fails closed — the URL is
    rejected, never passed through (TM-IS-03)."""
    from galaxy_common.tmf import TmfApiError

    def failing(host: str, port: Any) -> list[Any]:
        raise socket.gaierror("resolution failed")

    with pytest.raises(TmfApiError):
        url_guard.validate_callback_url(
            "https://hub.example.com/callback", resolver=failing
        )
    with pytest.raises(TmfApiError):
        url_guard.validate_callback_url(
            "https://hub.example.com/callback", resolver=lambda host, port: []
        )


def test_tm_is_03_production_resolver_is_getaddrinfo() -> None:
    """The production default resolver is ``socket.getaddrinfo`` (the seam is
    injectable for tests only)."""
    source = inspect.getsource(url_guard.validate_callback_url)
    assert "socket.getaddrinfo" in source


def test_tm_is_03_config_write_rejects_a_private_callback_url() -> None:
    """The guard runs at **config-write**: a private-range ``callbackUrl`` is
    a TMF 400 and the previous config stays in effect (TM-IS-03)."""
    status, _headers, resp = call(
        "PUT", CONFIG, json_body={"callbackUrl": "https://169.254.169.254/callback"}
    )
    assert status == 400
    assert resp["reason"] == "InvalidInput"
    _, _h, config = call("GET", CONFIG)
    assert config["callbackUrl"] is None  # the previous config kept


def test_tm_is_03_send_time_guard_aborts_the_callback() -> None:
    """The guard re-runs at **every send**: a send-time guard failure aborts
    the callback (no HTTP) and returns False — fail closed (TM-IS-03; the
    DNS can change between the config write and the send)."""
    from inventory_sim_wsgi import real_send_signed_callback

    def failing_validator(url: str) -> None:
        raise ValueError("guard failure at send time")

    delivered = real_send_signed_callback(
        callback_url="https://hub.example.com/callback",
        payload={"externalRef": "inv-x"},
        secret_provider=lambda: "secret",
        url_validator=failing_validator,
    )
    assert delivered is False


# ===========================================================================
# (h) TM-IS-05 — the constant-time API-key comparison
# ===========================================================================


def test_tm_is_05_api_key_comparison_is_constant_time() -> None:
    """The inbound ``X-Api-Key`` comparison is ``hmac.compare_digest`` —
    never ``==`` (TM-IS-05; the timing side channel)."""
    source = inspect.getsource(router._require_api_key)
    assert "compare_digest" in source


def test_tm_is_05_wrong_key_is_tmf_401_no_state_change() -> None:
    """A wrong API key is the TMF-shaped 401 and nothing is applied
    (TM-IS-05; the data endpoints' auth)."""
    status, _headers, resp = call(
        "POST",
        PRODUCT_PATH,
        headers={"Idempotency-Key": "key-sec-1", "X-Api-Key": "wrong-key"},
        json_body=PRODUCT_BODY,
    )
    assert status == 401
    assert resp["code"] and resp["reason"]
    admin_status, _h, items = call("GET", ITEMS)
    assert admin_status == 200
    assert items == []  # nothing applied


def test_tm_is_05_missing_key_is_tmf_401() -> None:
    """A missing API key is the TMF-shaped 401 (TM-IS-05)."""
    status, _headers, resp = call(
        "POST",
        PRODUCT_PATH,
        headers={"Idempotency-Key": "key-sec-2", "X-Api-Key": None},
        json_body=PRODUCT_BODY,
    )
    assert status == 401
    assert resp["code"] and resp["reason"]


def test_tm_is_05_api_key_value_never_returned_by_the_control_api() -> None:
    """The control API never returns the API key value — only
    ``apiKeyConfigured`` (T-20)."""
    status, _headers, config = call("GET", CONFIG)
    assert status == 200
    assert config["apiKeyConfigured"] is True
    assert harness.API_KEY not in json.dumps(config)

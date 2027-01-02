"""Security suite: the threat-model controls and review-focus items V-1..V-18
that are testable for harden-studio-shell-and-admin (task 5.3).

Server decisions run against the real ``identity_access`` and ``model_registry``
routers through the delivered WSGI doubles (``tests/contract/identity_wsgi.py``,
``tests/contract/model_registry_wsgi.py``; no AWS, the identity idempotency
store is moto-backed). The model-registry admin gate is decided by
:class:`DeployedCedarSemantics`, a faithful stand-in for the deployed Cedar
policy set (adminFullAccess for an admin User; readModelRegistry for any
authenticated User or Client; everything else implicitly denied — fail closed),
mirroring ``tests/security/test_model_registry_security.py``.

Covered:

* non-admin tokens are refused 403 (TMF Error shape, correlation id) with no
  change and no data on role create/update, ``GET /auditEntry``,
  ``GET /auditEntry/{id}``, ``GET /registryAuditEntry``, every profile/binding
  mutation, and the connectivity test; the policy service outage fails closed
  503 (never allow);
* the screen gate issues zero requests and renders no admin data (component
  tests plus source assertions on ``RoleGate`` and the three screens);
* no credential value appears in any response, audit entry, event or log, and
  the screen has no credential field (source assertions + sentinel checks);
* source assertions over ``apps/studio/src/features/**``, ``components/**``,
  ``lib/**``, ``routes/**``, ``App.tsx``, ``router.tsx``, ``vite.proxy.ts`` and
  ``vite.config.ts``: no untrusted HTML constructs, no ``localStorage``/
  ``sessionStorage`` outside the delivered PKCE verifier/state, no console
  logging of tokens/claims/authorization/idempotency keys/secret references/
  response bodies, no ``GALAXY_MODEL_REGISTRY_PROXY_TARGET`` under
  ``apps/studio/src``, and no proxy ``rewrite``/``configure`` or header logging;
* the delivered dev-proxy guard (executed through ``node --experimental-strip-types``)
  rejects ``http://``, non-``execute-api.us-east-2`` hosts, lookalike suffixes,
  userinfo, path/query/hash and malformed input without echoing the raw target,
  and the proxy is absent from the build;
* the query cache is empty after sign-out (``SessionCacheReset`` rendered in
  ``AppInner`` below the providers, clears only when ``status === 'signedOut'``,
  no storage) — V-18;
* ``infra/lib/web-hosting-stack.ts`` adds no new CSP origin (``connect-src 'self'``
  unchanged), no new IAM role/secret/resource, and the diffs of the granted
  infra files are additive model-registry/seed lines only;
* the seeded ``admin`` role is a system role precondition (task 4.1's seed test);
* the file list shows no change under ``contracts/``, ``services/``,
  ``simulators/``, ``agents/``, ``packages/``, ``docs/architecture/``,
  ``docs/adr/``, ``CHANGELOG.md`` and no ``package.json``/lockfile change;
* the accepted residuals R1–R6 are recorded with owners (threat-model §8 and
  the runbook), not defects;
* the query-lifecycle and role/profile form static invariants (staleTime 0,
  refetchOnMount 'always', onSettled invalidation, no polling, system-role name
  read-only, immutable profile name/state, active-profile binding choices).

Run (from the checkout root)::

    uv run pytest tests/security/test_studio_shell_and_admin.py -q
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "contract"))

# The harness imports MUST come first (each inserts the service source path and
# sets the env the handlers read at import; deliberately not isort-ordered —
# I001 suppressed).
import identity_wsgi as iw  # noqa: I001
import model_registry_wsgi as mr

from galaxy_common.policy import IsAuthorizedResult
from model_registry import deps as model_registry_deps

ID_BASE = "/tmf-api/identityAccessManagement/v1"
MR_BASE = "/tmf-api/modelRegistryManagement/v1"
IDEMPOTENCY_TABLE = os.environ.get(
    "IDEMPOTENCY_TABLE_NAME", "galaxy-idempotency-contract"
)
# The Studio change's own fixed commit range: its base on main (the parent of
# its first implementation commit 807656bb) and its archived head 9ee9e47d.
# The scope and additive-diff assertions describe what harden-studio-shell-and-admin
# itself altered, so they compare these fixed commits, not the current checkout
# against main; a later merged feature cannot trip them.
STUDIO_CHANGE_BASE = "896ec0017d05ceee7f60ddf1c86564b61a8a8dd5"
STUDIO_CHANGE_HEAD = "9ee9e47d970d2c37acf68de07376f616123b5f04"

STUDIO = ROOT / "apps" / "studio"
SRC = STUDIO / "src"

TMF_ERROR_KEYS = {
    "code",
    "reason",
    "message",
    "status",
    "@type",
    "@baseType",
    "@schemaLocation",
}

VALID_PROFILE_CREATE = {
    "name": "security-profile",
    "provider": "openai",
    "baseUrl": "https://api.openai.com/v1",
    "modelId": "gpt-4o",
    "authType": "apiKey",
    "secretReference": "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-sec-a1b2c3",
    "timeoutSeconds": 60,
    "maxTokens": 4096,
}


# ---------------------------------------------------------------------------
# Deployed Cedar semantics stand-in and harness fixtures
# ---------------------------------------------------------------------------


class DeployedCedarSemantics:
    """adminFullAccess (admin User) + name/modelRegistryRead (any User/Client);
    every other action implicitly denied (fail closed). Optionally raises to
    simulate a policy-service outage."""

    def __init__(self, raises: Exception | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.raises = raises

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> IsAuthorizedResult:
        self.calls.append(
            {
                "principal": principal,
                "action": action,
                "resource": resource,
                "context": context,
                "entities": entities,
            }
        )
        if self.raises is not None:
            raise self.raises
        kind = str(principal.get("entityType"))
        action_id = str(action.get("actionId"))
        roles: set[str] = set()
        if kind == "User":
            principal_id = str(principal.get("entityId"))
            for entity in entities or []:
                identifier = entity.get("identifier") or {}
                if (
                    identifier.get("entityType") == "User"
                    and identifier.get("entityId") == principal_id
                ):
                    attributes = entity.get("attributes") or {}
                    roles = {
                        str(item.get("string"))
                        for item in (attributes.get("roles") or {}).get("set", [])
                        if isinstance(item, dict)
                    }
                    break
        if kind == "User" and "admin" in roles:
            return IsAuthorizedResult(decision="ALLOW")
        if action_id == "readModelRegistry" and kind in ("User", "Client"):
            return IsAuthorizedResult(decision="ALLOW")
        return IsAuthorizedResult(decision="IMPLICIT_DENY")


def _clear_idempotency_table() -> None:
    import boto3

    client = boto3.client("dynamodb", region_name="us-east-2")
    desc = client.describe_table(TableName=IDEMPOTENCY_TABLE)["Table"]
    key_attrs = [k["AttributeName"] for k in desc["KeySchema"]]
    start_key: dict | None = None
    while True:
        resp = client.scan(
            TableName=IDEMPOTENCY_TABLE,
            **({"ExclusiveStartKey": start_key} if start_key else {}),
        )
        for item in resp.get("Items", []):
            client.delete_item(
                TableName=IDEMPOTENCY_TABLE, Key={a: item[a] for a in key_attrs}
            )
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            break


@pytest.fixture(scope="module", autouse=True)
def _moto_idempotency_table() -> object:
    import boto3
    from moto import mock_aws

    with mock_aws():
        boto3.client("dynamodb", region_name="us-east-2").create_table(
            TableName=IDEMPOTENCY_TABLE,
            KeySchema=[{"AttributeName": "id", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


@pytest.fixture(autouse=True)
def _fresh_state() -> object:
    iw.reset_harness()
    mr.reset_harness()
    iw.set_caller(iw.ADMIN_CALLER)
    mr.set_caller(mr.ADMIN_CALLER)
    model_registry_deps.set_vp_client(DeployedCedarSemantics())
    _clear_idempotency_table()
    yield


def _id_call(
    method: str,
    path: str,
    *,
    headers: dict[str, str | None] | None = None,
    json_body: Any = None,
    content_type: str = "application/json",
) -> Any:
    with iw.caller_injection():
        return iw.call(
            method,
            ID_BASE + path,
            headers=headers,
            json_body=json_body,
            content_type=content_type,
        )


def _mr_call(
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    content_type: str = "application/json",
) -> Any:
    with mr.caller_injection():
        return mr.call(
            method,
            MR_BASE + path,
            headers=headers,
            json_body=json_body,
            content_type=content_type,
        )


def _assert_tmf_error(result: Any, status: int, *, reason: str | None = None) -> None:
    assert result.status == status, (
        f"expected {status}, got {result.status}: {result.body}"
    )
    assert isinstance(result.body, dict), result.body
    assert result.body.get("code") == str(status), result.body
    assert result.body.get("reason"), result.body
    if reason is not None:
        assert result.body["reason"] == reason, result.body
    assert set(result.body) <= TMF_ERROR_KEYS, result.body
    assert result.headers.get("x-correlation-id"), "missing X-Correlation-Id header"
    assert "x-total-count" not in result.headers
    assert "x-result-count" not in result.headers
    assert "items" not in result.body


# ---------------------------------------------------------------------------
# Source helpers
# ---------------------------------------------------------------------------


def _strip_comments(source: str) -> str:
    """Remove JS/TS comments while preserving string literals (so a URL's `//`
    is not mistaken for a comment and comment prose never trips a detector)."""
    out: list[str] = []
    i = 0
    n = len(source)
    state: str | None = None  # None, "'", '"', '`', 'line', 'block'
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if state is None:
            if ch == "/" and nxt == "/":
                state = "line"
                i += 2
                continue
            if ch == "/" and nxt == "*":
                state = "block"
                i += 2
                continue
            if ch in "'\"`":
                state = ch
                out.append(ch)
                i += 1
                continue
            out.append(ch)
            i += 1
        elif state == "line":
            if ch == "\n":
                state = None
                out.append("\n")
            i += 1
        elif state == "block":
            if ch == "*" and nxt == "/":
                state = None
                i += 2
            else:
                i += 1
        else:
            out.append(ch)
            if ch == "\\":
                if i + 1 < n:
                    out.append(source[i + 1])
                    i += 2
                    continue
            elif ch == state:
                state = None
            i += 1
    return "".join(out)


def _walk_ts(root: Path, *, include_tests: bool = False) -> list[Path]:
    if not root.exists():
        return []
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix not in (".ts", ".tsx"):
            continue
        if not include_tests and (
            "/test/" in str(path)
            or path.name.endswith(".test.ts")
            or path.name.endswith(".test.tsx")
        ):
            continue
        files.append(path)
    return files


def _studio_sources() -> list[Path]:
    """All non-test Studio sources under src/."""
    return _walk_ts(SRC)


def _listed_sources() -> list[Path]:
    """The source-assertion root list (features/**, components/**, lib/**,
    routes/**, App.tsx, router.tsx, vite.proxy.ts, vite.config.ts)."""
    files: list[Path] = []
    for name in ("features", "components", "lib", "routes"):
        files.extend(_walk_ts(SRC / name))
    for name in ("App.tsx", "router.tsx"):
        path = SRC / name
        if path.exists():
            files.append(path)
    for name in ("vite.proxy.ts", "vite.config.ts"):
        path = STUDIO / name
        if path.exists():
            files.append(path)
    return files


def _admin_feature_sources() -> list[Path]:
    roots = [
        SRC / "features" / "admin-common",
        SRC / "features" / "role-definitions",
        SRC / "features" / "model-registry",
        SRC / "features" / "audit-trail",
    ]
    files: list[Path] = []
    for root in roots:
        files.extend(_walk_ts(root))
    for name in (
        "components/AdminScreenFrame.tsx",
        "components/RefusalBanner.tsx",
        "components/ConfirmDialog.tsx",
        "lib/navigation.ts",
        "lib/auth/SessionCacheReset.tsx",
        "lib/a11y/useDialogFocusReturn.ts",
        "routes/RouteLoading.tsx",
    ):
        path = SRC / name
        assert path.exists(), f"expected admin source file is missing: {name}"
        files.append(path)
    return files


def _project(path: Path) -> str:
    return str(path.relative_to(ROOT))


def _source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _git(*args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(ROOT), *args], check=False, capture_output=True, text=True
    )
    assert completed.returncode == 0, (
        f"git {' '.join(args)} failed (exit {completed.returncode}): {completed.stderr}"
    )
    return completed.stdout


def _studio_change_range() -> tuple[str, str]:
    """The Studio change's own fixed commit range: base on main -> archived head.

    The scope and additive-diff assertions describe what ``harden-studio-shell-and-admin``
    itself altered, so they compare its base on main (``896ec001``, the parent of
    its first implementation commit ``807656bb``) with its archived head
    ``9ee9e47d``. A later feature merged into main therefore cannot trip them.
    """
    base = _git("rev-parse", "--verify", f"{STUDIO_CHANGE_BASE}^{{commit}}").strip()
    head = _git("rev-parse", "--verify", f"{STUDIO_CHANGE_HEAD}^{{commit}}").strip()
    return base, head


def _changed_paths() -> set[str]:
    base, head = _studio_change_range()
    paths = set(_git("diff", "--name-only", base, head).splitlines())
    return {path.strip() for path in paths if path.strip()}


def _added_lines(relative_path: str) -> list[str]:
    base, head = _studio_change_range()
    diff = _git("diff", "--unified=0", base, head, "--", relative_path)
    return [
        line[1:]
        for line in diff.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    ]


# ===========================================================================
# Server decisions: non-admin refusal, fail closed, no credential leak
# ===========================================================================


def _model_registry_snapshot() -> dict[str, list[dict[str, Any]]]:
    conn = mr.dsql()
    return {
        table: [dict(row) for row in rows]
        for table, rows in conn.tables.items()
        if table.startswith("model_registry_")
    }


def test_studio_security__server__non_admin_refused_403_with_no_change_and_no_data() -> (
    None
):
    """A non-admin token is refused 403 (TMF Error shape + correlation id) with
    no change and no data on every admin read/command/test (V-13, V-16)."""
    role_rows_before = list(iw.table_rows("identity_role"))
    audit_rows_before = list(iw.table_rows("identity_audit_entry"))
    mr_tables_before = _model_registry_snapshot()
    envelopes_before = len(mr.published_envelopes())
    provider_calls_before = len(mr.probe_transport().calls)
    secret_value_calls_before = len(mr.secrets_client().value_calls)

    iw.set_caller(iw.PLAIN_USER_CALLER)
    mr.set_caller(mr.NONADMIN_CALLER)

    identity_attempts = [
        ("GET", "/role?limit=200", None, "application/json"),
        ("GET", f"/role/{iw.ROLE_ADMIN_ID}", None, "application/json"),
        ("POST", "/role", {"name": "billingClerk"}, "application/json"),
        (
            "PATCH",
            f"/role/{iw.ROLE_ADMIN_ID}",
            {"description": "denied"},
            "application/merge-patch+json",
        ),
        ("GET", "/auditEntry?limit=200", None, "application/json"),
        ("GET", f"/auditEntry/{iw.AUDIT_ID}", None, "application/json"),
    ]
    for index, (method, path, body, content_type) in enumerate(identity_attempts):
        headers: dict[str, str] = {"X-Correlation-Id": f"corr-sec-id-{index}"}
        if method in ("POST", "PATCH"):
            headers["Idempotency-Key"] = f"key-sec-id-{index}"
        result = _id_call(
            method, path, headers=headers, json_body=body, content_type=content_type
        )
        _assert_tmf_error(result, 403, reason="Forbidden")
        assert result.headers["x-correlation-id"] == f"corr-sec-id-{index}"

    registry_attempts = [
        ("POST", "/modelProfile", VALID_PROFILE_CREATE, "application/json"),
        (
            "PATCH",
            f"/modelProfile/{mr.REASONING_ID}",
            {"modelId": "denied"},
            "application/merge-patch+json",
        ),
        ("DELETE", f"/modelProfile/{mr.OFF_ID}", None, "application/json"),
        ("POST", f"/modelProfile/{mr.OFF_ID}/activate", None, "application/json"),
        ("POST", f"/modelProfile/{mr.FAST_ID}/deactivate", None, "application/json"),
        ("POST", f"/modelProfile/{mr.FAST_ID}/test", None, "application/json"),
        (
            "POST",
            "/agentModelBinding",
            {"agent": "should-not-bind", "profileName": "reasoning"},
            "application/json",
        ),
        (
            "PATCH",
            f"/agentModelBinding/{mr.BINDING_ID}",
            {"profileName": "fast"},
            "application/merge-patch+json",
        ),
        ("DELETE", f"/agentModelBinding/{mr.BINDING_ID}", None, "application/json"),
        ("GET", "/registryAuditEntry?limit=200", None, "application/json"),
        ("GET", f"/registryAuditEntry/{mr.AUDIT_ID}", None, "application/json"),
    ]
    for index, (method, path, body, content_type) in enumerate(registry_attempts):
        headers = {"X-Correlation-Id": f"corr-sec-mr-{index}"}
        if method != "GET":
            headers["Idempotency-Key"] = f"key-sec-mr-{index}"
        result = _mr_call(
            method, path, headers=headers, json_body=body, content_type=content_type
        )
        _assert_tmf_error(result, 403, reason="Forbidden")
        assert result.headers["x-correlation-id"] == f"corr-sec-mr-{index}"

    # No change and no data leak: tables, events, provider calls and secret
    # reads are untouched; the identity role rows are unchanged; the only new
    # identity audit rows are the deny-path request.denied records.
    assert list(iw.table_rows("identity_role")) == role_rows_before
    assert _model_registry_snapshot() == mr_tables_before
    assert len(mr.published_envelopes()) == envelopes_before
    assert len(mr.probe_transport().calls) == provider_calls_before
    assert len(mr.secrets_client().value_calls) == secret_value_calls_before

    new_audit = list(iw.table_rows("identity_audit_entry"))[len(audit_rows_before) :]
    assert len(new_audit) == len(identity_attempts), new_audit
    for row in new_audit:
        assert row.get("outcome") == "denied", row
        assert row.get("action") == "request.denied", row
        assert row.get("actor") == iw.PLAIN_USER_CALLER.subject
        assert str(row.get("correlation_id", "")).startswith("corr-sec-id-")
    assert not any(
        row.get("action") in ("role.create", "role.update") for row in new_audit
    )


def test_studio_security__server__policy_outage_fails_closed_with_503_never_allow() -> (
    None
):
    """An unavailable policy service fails closed: 503 PolicyServiceUnavailable,
    the TMF Error shape, the correlation id, and no data or change — never a
    200 (threat-model fail-closed requirement)."""
    role_rows_before = list(iw.table_rows("identity_role"))
    mr_tables_before = _model_registry_snapshot()

    # identity-access: every policy decision raises (VP outage).
    iw.set_policy(raises=RuntimeError("vp unavailable"))
    identity_ops = [
        ("GET", "/role?limit=200", None),
        ("POST", "/role", {"name": "billingClerk"}),
        ("GET", "/auditEntry?limit=200", None),
    ]
    for index, (method, path, body) in enumerate(identity_ops):
        headers = {"X-Correlation-Id": f"corr-sec-id-503-{index}"}
        if method == "POST":
            headers["Idempotency-Key"] = f"key-sec-id-503-{index}"
        result = _id_call(method, path, headers=headers, json_body=body)
        _assert_tmf_error(result, 503, reason="PolicyServiceUnavailable")
        assert result.headers["x-correlation-id"] == f"corr-sec-id-503-{index}"
        assert result.status != 200
    assert list(iw.table_rows("identity_role")) == role_rows_before

    # model-registry: the installed Cedar semantics raise (VP outage).
    model_registry_deps.set_vp_client(
        DeployedCedarSemantics(raises=RuntimeError("vp unavailable"))
    )
    registry_ops = [
        ("GET", "/modelProfile?limit=200", None),
        ("POST", "/modelProfile", VALID_PROFILE_CREATE),
        ("POST", f"/modelProfile/{mr.FAST_ID}/test", None),
        ("GET", "/registryAuditEntry?limit=200", None),
    ]
    for index, (method, path, body) in enumerate(registry_ops):
        headers = {"X-Correlation-Id": f"corr-sec-mr-503-{index}"}
        if method == "POST":
            headers["Idempotency-Key"] = f"key-sec-mr-503-{index}"
        result = _mr_call(method, path, headers=headers, json_body=body)
        _assert_tmf_error(result, 503, reason="PolicyServiceUnavailable")
        assert result.headers["x-correlation-id"] == f"corr-sec-mr-503-{index}"
        assert result.status != 200
    assert _model_registry_snapshot() == mr_tables_before
    assert len(mr.probe_transport().calls) == 0
    assert len(mr.secrets_client().value_calls) == 0


def test_studio_security__server__no_credential_value_in_responses_audit_events_or_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """No credential value appears in any response, audit entry, event or log
    record; the secret reference is shown only as a reference (V-4, T-6)."""
    caplog.set_level("DEBUG")
    sentinels = list(mr.secrets_client().secrets.values())
    assert sentinels, "the harness must hold credential sentinels for the check"

    def _assert_no_sentinel(label: str, *blobs: Any) -> None:
        rendered = " ".join(str(blob) for blob in blobs)
        for sentinel in sentinels:
            assert sentinel not in rendered, (
                f"credential value leaked in {label}: {sentinel}"
            )

    responses = [
        _mr_call("GET", "/modelProfile?limit=200"),
        _mr_call("GET", f"/modelProfile/{mr.REASONING_ID}"),
        _mr_call("GET", "/modelProfileResolution/reasoning"),
        _mr_call("GET", "/agentModelBinding?limit=200"),
        _mr_call("POST", f"/modelProfile/{mr.FAST_ID}/test"),
        _mr_call("GET", "/registryAuditEntry?limit=200"),
    ]
    for result in responses:
        assert result.status == 200, result.body
        _assert_no_sentinel("response", result.body, result.headers)

    test_result = responses[4].body
    assert test_result["status"] in ("healthy", "unhealthy")
    assert "secretReference" not in test_result
    assert "secretValue" not in test_result

    # Rotate the secret reference: the audit records the old/new reference ids
    # and never a value.
    rotated_ref = "arn:aws:secretsmanager:us-east-2:111122223333:secret:galaxy-model-rotated-a1b2c3"
    rotated = _mr_call(
        "PATCH",
        f"/modelProfile/{mr.REASONING_ID}",
        headers={
            "Idempotency-Key": "key-sec-rotate",
            "X-Correlation-Id": "corr-sec-rotate",
        },
        json_body={"secretReference": rotated_ref},
        content_type="application/merge-patch+json",
    )
    assert rotated.status == 200, rotated.body
    _assert_no_sentinel("rotate response", rotated.body, rotated.headers)

    audit_after = _mr_call("GET", "/registryAuditEntry?limit=200")
    assert audit_after.status == 200, audit_after.body
    _assert_no_sentinel("registry audit", audit_after.body, audit_after.headers)
    assert rotated_ref in json.dumps(audit_after.body, default=str)
    _assert_no_sentinel("published events", mr.published_envelopes())
    _assert_no_sentinel("log", caplog.text)

    # A profile create response/audit/event never carries a credential value.
    created = _mr_call(
        "POST",
        "/modelProfile",
        headers={
            "Idempotency-Key": "key-sec-create",
            "X-Correlation-Id": "corr-sec-create",
        },
        json_body=VALID_PROFILE_CREATE,
    )
    assert created.status == 201, created.body
    _assert_no_sentinel("create response", created.body, created.headers)
    assert created.body["secretReference"] == VALID_PROFILE_CREATE["secretReference"]
    latest_audit = _mr_call("GET", "/registryAuditEntry?limit=200").body
    _assert_no_sentinel("registry audit after create", latest_audit)
    _assert_no_sentinel("published events after create", mr.published_envelopes())
    _assert_no_sentinel("log after create", caplog.text)


# ===========================================================================
# Source assertions: untrusted text, storage, logging, session cache, credential
# surface, gate, proxy, query lifecycle, forms, infra, file list, residuals
# ===========================================================================


def test_studio_security__source__no_untrusted_html_constructs() -> None:
    """No dangerouslySetInnerHTML, dangerous HTML props, URL from server text,
    eval/new Function or innerHTML in the listed Studio sources (V-2)."""
    detectors = {
        "dangerouslySetInnerHTML": re.compile(r"\bdangerouslySetInnerHTML\b"),
        "dangerously": re.compile(r"\bdangerously\b"),
        "href={": re.compile(r"href=\{"),
        "src={": re.compile(r"src=\{"),
        "window.open": re.compile(r"window\.open"),
        "eval(": re.compile(r"\beval\("),
        "new Function": re.compile(r"\bnew Function\b"),
        "innerHTML": re.compile(r"\binnerHTML\b"),
    }
    # Positive controls: the detectors catch constructed samples.
    assert detectors["dangerouslySetInnerHTML"].search("dangerouslySetInnerHTML={x}")
    assert detectors["href={"].search("href={serverValue}")
    assert detectors["new Function"].search("new Function('return 1')")

    files = _listed_sources()
    assert files, "the source walk found no files"
    violations: list[str] = []
    for path in files:
        content = _strip_comments(_source(path))
        for name, pattern in detectors.items():
            if pattern.search(content):
                violations.append(f"{_project(path)}: {name}")
    assert violations == [], violations

    # baseUrl is rendered as text, not a link (model registry screen).
    screen = _source(SRC / "features" / "model-registry" / "ModelRegistryScreen.tsx")
    assert "formatValue(profile.baseUrl)" in screen
    assert "href={" not in _strip_comments(screen)


def test_studio_security__source__no_storage_or_logging_of_tokens_claims_or_keys() -> (
    None
):
    """Tokens and claims stay in memory; only the delivered PKCE verifier/state
    uses sessionStorage; no localStorage; no console logging; no idempotency
    key, secret reference or response body is logged or persisted (V-3, V-5)."""
    # Positive controls.
    assert re.search(r"\blocalStorage\s*\.", "localStorage.setItem('t', x)")
    assert re.search(r"\bconsole\s*\.", "console.log(token)")

    all_files = _studio_sources()
    assert all_files
    local_storage_violations: list[str] = []
    console_violations: list[str] = []
    session_storage_files: set[str] = set()
    session_key_violations: list[str] = []
    session_token_violations: list[str] = []
    console_pattern = re.compile(
        r"\bconsole\s*\.\s*(log|debug|info|warn|error|trace|dir|table)"
    )
    session_access = re.compile(
        r"sessionStorage\.(setItem|getItem|removeItem)\(\s*([A-Za-z0-9_$'\"]+)"
    )
    token_session_write = re.compile(
        r"sessionStorage\.setItem\([^)]*(?:token|jwt|authorization|bearer|secret|idempotency)",
        re.IGNORECASE,
    )

    for path in all_files:
        content = _strip_comments(_source(path))
        if re.search(r"\blocalStorage\s*[.\[]", content):
            local_storage_violations.append(_project(path))
        if console_pattern.search(content):
            console_violations.append(_project(path))
        if "sessionStorage" in content:
            session_storage_files.add(_project(path))
        for match in session_access.finditer(content):
            method, key_expr = match.group(1), match.group(2)
            if key_expr not in ("VERIFIER_KEY", "STATE_KEY"):
                session_key_violations.append(
                    f"{_project(path)}: sessionStorage.{method} key {key_expr}"
                )
        if token_session_write.search(content):
            session_token_violations.append(_project(path))

    assert local_storage_violations == [], local_storage_violations
    assert console_violations == [], console_violations
    assert session_storage_files == {"apps/studio/src/lib/auth/cognito.ts"}, (
        f"unexpected sessionStorage usage: {sorted(session_storage_files)}"
    )
    assert session_key_violations == [], session_key_violations
    assert session_token_violations == [], session_token_violations

    # Token provider stays in memory: AuthProvider has no storage access and
    # the client layer reads the token via getAccessToken.
    auth_provider = _strip_comments(_source(SRC / "lib" / "auth" / "AuthProvider.tsx"))
    assert "localStorage" not in auth_provider and "sessionStorage" not in auth_provider
    clients = _strip_comments(_source(SRC / "lib" / "api" / "clients.tsx"))
    assert "getAccessToken" in clients
    assert "localStorage" not in clients and "sessionStorage" not in clients
    assert "idempotencyKey" in clients and "crypto.randomUUID()" in clients

    # The connectivity test call has no Idempotency-Key header, and the PATCH
    # hooks send the Idempotency-Key via params.header (V-5).
    registry_queries = _strip_comments(
        _source(SRC / "features" / "model-registry" / "modelRegistryQueries.ts")
    )
    assert "'Idempotency-Key': key" in registry_queries
    test_hook_block = registry_queries.split("export function useTestModelProfile", 1)[
        1
    ].split("export interface CreateAgentBindingInput", 1)[0]
    assert "Idempotency-Key" not in test_hook_block, (
        "the connectivity test hook must send no Idempotency-Key"
    )
    assert "params: { path: { id: input.id } }" in test_hook_block
    assert "body:" not in test_hook_block, "the connectivity test sends no body"
    assert "'/modelProfile/{id}/test'" in test_hook_block


def test_studio_security__source__session_cache_reset_clears_on_sign_out() -> None:
    """SessionCacheReset is rendered in AppInner below AuthProvider and
    QueryClientProvider, clears the query client only when status is signedOut,
    touches no storage, and is the only effect clearing the cache (V-18, TM-2)."""
    app = _strip_comments(_source(SRC / "App.tsx"))
    assert "import { SessionCacheReset }" in app
    assert "<SessionCacheReset" in app
    assert "function AppInner" in app
    assert "<AuthProvider" in app and "<QueryClientProvider" in app
    # The component is rendered inside AppInner, which sits below both providers.
    auth_pos = app.index("<AuthProvider")
    query_pos = app.index("<QueryClientProvider")
    inner_pos = app.index("<AppInner")
    reset_pos = app.index("<SessionCacheReset")
    assert auth_pos < inner_pos and query_pos < inner_pos < reset_pos

    reset = _strip_comments(_source(SRC / "lib" / "auth" / "SessionCacheReset.tsx"))
    assert "if (status === 'signedOut') queryClient.clear()" in reset
    assert "[status, queryClient]" in reset
    assert "return null" in reset
    assert "localStorage" not in reset and "sessionStorage" not in reset
    assert "fetch(" not in reset

    # No other component clears the query cache on navigation/sign-in-out.
    cache_clearers = [
        _project(path)
        for path in _studio_sources()
        if "queryClient.clear()" in _strip_comments(_source(path))
    ]
    assert cache_clearers == ["apps/studio/src/lib/auth/SessionCacheReset.tsx"], (
        cache_clearers
    )

    # The delivered component test asserts both caches empty on sign-out and
    # untouched for signedIn/loading (run in the test stage's Studio suite).
    session_test = _source(SRC / "test" / "sessionCache.test.tsx")
    assert "getQueryCache().getAll()" in session_test
    assert "getMutationCache().getAll()" in session_test
    assert (
        "clears the query and mutation caches when the session signs out"
        in session_test
    )
    assert (
        "leaves the cache untouched while the session is signed in or loading"
        in session_test
    )


def test_studio_security__source__no_credential_field_or_embedded_credential() -> None:
    """No credential surface: no password input, no credential/api-key/token
    field, the only secret entry is the plain-text secretReference input with
    autocomplete off and the galaxy-model- help text (V-4, T4)."""
    files = _listed_sources()
    password_violations: list[str] = []
    for path in files:
        content = _strip_comments(_source(path))
        if re.search(r"""type\s*=\s*["']password["']""", content):
            password_violations.append(_project(path))
    assert password_violations == [], password_violations

    registry_files = _walk_ts(SRC / "features" / "model-registry")
    forbidden_identifiers = re.compile(
        r"\b(secretValue|credentialValue|apiKeyValue|plaintextSecret)\b"
    )
    for path in registry_files:
        assert forbidden_identifiers.search(_strip_comments(_source(path))) is None, (
            _project(path)
        )

    form = _strip_comments(
        _source(SRC / "features" / "model-registry" / "ModelProfileFormDialog.tsx")
    )
    assert 'data-testid="model-profile-form-secret-reference"' in form
    assert 'type="text"' in form
    assert 'autoComplete="off"' in form
    assert "galaxy-model-" in form
    # The secret reference has an accessible label and describedby help text.
    assert "Secret reference" in form
    assert 'aria-describedby="model-profile-form-secret-help"' in form
    assert 'id="model-profile-form-secret-help"' in form
    # No state field and no credential field ids/labels.
    assert "model-profile-form-state" not in form
    for banned in ("credential", "api-key", "password", "secret-value", "token"):
        assert f"model-profile-form-{banned}" not in form, banned
    # No input control for the profile name on edit, no state in the patch.
    assert "model-profile-form-name-readonly" in form
    assert "patch.name" not in form and "patch.state" not in form
    assert "model-profile-form-provider" in form
    assert "model-profile-form-base-url" in form
    assert "model-profile-form-model-id" in form
    assert "model-profile-form-auth-type" in form
    assert "model-profile-form-timeout" in form
    assert "model-profile-form-max-tokens" in form
    assert "model-profile-form-fallback" in form
    assert '<option value="">No fallback</option>' in form
    assert "fallbackProfileName ? { fallbackProfileName }" in form
    assert "patch.fallbackProfileName = clearedFallback" in form

    # The table renders the secret reference as text (`formatValue`).
    screen = _strip_comments(
        _source(SRC / "features" / "model-registry" / "ModelRegistryScreen.tsx")
    )
    assert "formatValue(profile.secretReference)" in screen
    assert "model-profile-secret-reference" in screen


def test_studio_security__source__screen_gate_issues_zero_requests_and_renders_no_admin_data() -> (
    None
):
    """RoleGate wraps each admin screen before any query hook runs; a gate miss
    renders AccessRefused and issues zero requests; the component tests assert
    zero calls and no admin data (V-1, S1/E1)."""
    role_gate = _strip_comments(_source(SRC / "components" / "RoleGate.tsx"))
    assert "hasAnyRole(granted, roles)" in role_gate
    assert "AccessRefused" in role_gate
    for forbidden in ("useQuery", "useApi", "@galaxy/api-clients", "fetch("):
        assert forbidden not in role_gate, forbidden

    screens = {
        "role-definitions": (
            SRC / "features" / "role-definitions" / "RoleDefinitionsScreen.tsx",
            SRC / "test" / "roleDefinitionsScreen.test.tsx",
        ),
        "model-registry": (
            SRC / "features" / "model-registry" / "ModelRegistryScreen.tsx",
            SRC / "test" / "modelRegistryScreen.test.tsx",
        ),
        "audit-trail": (
            SRC / "features" / "audit-trail" / "AuditTrailScreen.tsx",
            SRC / "test" / "auditTrailScreen.test.tsx",
        ),
    }
    for name, (screen_path, test_path) in screens.items():
        screen = _strip_comments(_source(screen_path))
        assert "<RoleGate roles={ADMIN_ROLES}>" in screen, (
            f"{name} lacks the admin RoleGate"
        )
        assert "from '@/lib/roles'" in screen and "ADMIN_ROLES" in screen
        test_source = _source(test_path)
        assert "access-refused" in test_source
        assert "toHaveLength(0)" in test_source
        assert "queryByTestId(" in test_source
        assert "rendered.calls" in test_source
    role_test = _source(SRC / "test" / "roleDefinitionsScreen.test.tsx")
    assert (
        "renders the delivered access-refused naming admin with zero requests when the caller lacks the admin role"
        in role_test
    )
    assert "expect(rendered.calls).toHaveLength(0)" in role_test
    registry_test = _source(SRC / "test" / "modelRegistryScreen.test.tsx")
    assert (
        "refuses a non-admin caller naming admin and issues zero requests"
        in registry_test
    )
    assert "expect(rendered.calls).toHaveLength(0)" in registry_test
    audit_test = _source(SRC / "test" / "auditTrailScreen.test.tsx")
    assert (
        "renders the delivered access-refused naming admin with zero requests when the caller lacks the admin role"
        in audit_test
    )
    assert "expect(rendered.calls).toHaveLength(0)" in audit_test
    navigation_test = _source(SRC / "test" / "adminNavigation.test.tsx")
    assert "studio__admin_navigation__non_admin_refused" in navigation_test
    assert "expect(adminRequests).toHaveLength(0)" in navigation_test
    assert "expect(rendered.calls).toHaveLength(0)" in navigation_test


def test_studio_security__source__dev_proxy_guard_rejects_bad_targets_and_build_has_no_proxy() -> (
    None
):
    """The delivered dev-proxy guard rejects http://, non-execute-api.us-east-2
    hosts, lookalikes, userinfo, path/query/hash and malformed input without
    echoing the raw target; the proxy exists only in the dev server config and
    never in the bundle (V-8, S4, R3)."""
    node = shutil.which("node")
    assert node, "node is required to exercise the delivered dev-proxy guard"
    host = "abc123def4.execute-api.us-east-2.amazonaws.com"
    raw_valid = f"https://{host}"
    entries = [
        {"label": "unset", "omit": True},
        {"label": "blank", "value": ""},
        {"label": "blank_spaces", "value": "   "},
        {"label": "valid", "value": raw_valid},
        {"label": "valid_trailing_slash", "value": f"{raw_valid}/"},
        {"label": "http", "value": f"http://{host}"},
        {"label": "other_host", "value": "https://api.openai.com"},
        {
            "label": "other_region",
            "value": "https://abc123def4.execute-api.us-east-1.amazonaws.com",
        },
        {
            "label": "lookalike_prefix",
            "value": "https://evil-execute-api.us-east-2.amazonaws.com",
        },
        {
            "label": "lookalike_suffix",
            "value": "https://fakeexecute-api.us-east-2.amazonaws.com",
        },
        {
            "label": "lookalike_trailing",
            "value": "https://execute-api.us-east-2.amazonaws.com.evil.example",
        },
        {"label": "userinfo", "value": f"https://user:pass@{host}"},
        {"label": "path", "value": f"{raw_valid}/v1"},
        {"label": "query", "value": f"{raw_valid}?x=1"},
        {"label": "hash", "value": f"{raw_valid}#frag"},
        {"label": "malformed", "value": "not a url"},
        {"label": "malformed_no_scheme", "value": "no-scheme.example.com"},
    ]
    script = (
        "import { resolveModelRegistryProxyTarget } from './apps/studio/vite.proxy.ts';\n"
        "const entries = " + json.dumps(entries) + ";\n"
        "const out = {};\n"
        "for (const item of entries) {\n"
        "  const raw = item.omit ? undefined : item.value;\n"
        "  try {\n"
        "    const result = resolveModelRegistryProxyTarget(raw);\n"
        "    out[item.label] = { ok: true, value: result === null ? null : result.origin };\n"
        "  } catch (err) {\n"
        "    out[item.label] = { ok: false, message: String((err && err.message) || err) };\n"
        "  }\n"
        "}\n"
        "process.stdout.write(JSON.stringify(out));\n"
    )
    completed = subprocess.run(
        [node, "--experimental-strip-types", "--no-warnings", "-e", script],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert completed.returncode == 0, completed.stderr
    results = json.loads(completed.stdout.strip().splitlines()[-1])

    for label in ("unset", "blank", "blank_spaces"):
        assert results[label] == {"ok": True, "value": None}, (label, results[label])
    assert results["valid"] == {"ok": True, "value": raw_valid}
    assert results["valid_trailing_slash"] == {"ok": True, "value": raw_valid}

    expectations = {
        "http": "https",
        "other_host": "execute-api.us-east-2.amazonaws.com",
        "other_region": "execute-api.us-east-2.amazonaws.com",
        "lookalike_prefix": "execute-api.us-east-2.amazonaws.com",
        "lookalike_suffix": "execute-api.us-east-2.amazonaws.com",
        "lookalike_trailing": "execute-api.us-east-2.amazonaws.com",
        "userinfo": "credentials",
        "path": "path, query or hash",
        "query": "path, query or hash",
        "hash": "path, query or hash",
        "malformed": "not a valid URL",
        "malformed_no_scheme": "not a valid URL",
    }
    for label, expected_message in expectations.items():
        outcome = results[label]
        assert outcome["ok"] is False, f"{label} was accepted: {outcome}"
        assert expected_message in outcome["message"], (label, outcome["message"])
        # The error never echoes the raw value (which could carry userinfo).
        raw = next(item["value"] for item in entries if item["label"] == label)
        assert raw not in outcome["message"], (label, outcome["message"])
    assert "user:pass" not in results["userinfo"]["message"]

    # Non-VITE_ env name, read only with process.env in vite.config.ts; the
    # literal never appears under apps/studio/src; proxy has no rewrite/configure
    # or header logging; build carries no proxy; loopback port unchanged.
    proxy_source = _strip_comments(_source(STUDIO / "vite.proxy.ts"))
    assert (
        "MODEL_REGISTRY_PROXY_TARGET_ENV = 'GALAXY_MODEL_REGISTRY_PROXY_TARGET'"
        in proxy_source
    )
    assert "VITE_" not in proxy_source.split("MODEL_REGISTRY_PROXY_TARGET_ENV")[0]
    assert "ALLOWED_HOST_PATTERN" in proxy_source
    assert "execute-api\\.us-east-2\\.amazonaws\\.com" in proxy_source
    config_source = _strip_comments(_source(STUDIO / "vite.config.ts"))
    assert "process.env[MODEL_REGISTRY_PROXY_TARGET_ENV]" in config_source
    assert "'/tmf-api/modelRegistryManagement': {" in config_source
    assert "target: modelRegistryProxyTarget.origin" in config_source
    assert "changeOrigin: true" in config_source
    assert "secure: true" in config_source
    assert "rewrite" not in config_source
    assert "configure" not in config_source
    assert "onProxyReq" not in config_source
    assert "console" not in config_source
    assert "port: 5174" in config_source
    assert "host: '127.0.0.1'" in config_source
    assert "strictPort: true" in config_source
    # The proxy entry lives only under `server:`; `build:` has no proxy.
    server_index = config_source.index("server:")
    build_index = config_source.index("build:")
    proxy_index = config_source.index("'/tmf-api/modelRegistryManagement'")
    assert server_index < proxy_index < build_index
    assert "proxy" not in config_source[build_index:]

    # The env literal never appears under apps/studio/src (so it cannot reach
    # the bundle) and — when the build output is present — not in the build.
    env_literal = "GALAXY_MODEL_REGISTRY_PROXY_TARGET"
    src_hits = [
        _project(path) for path in _studio_sources() if env_literal in _source(path)
    ]
    assert src_hits == [], src_hits
    dist_dir = STUDIO / "dist"
    if dist_dir.exists():
        dist_hits = [
            _project(path)
            for path in dist_dir.rglob("*")
            if path.is_file()
            and env_literal in path.read_bytes().decode("utf-8", "ignore")
        ]
        assert dist_hits == [], dist_hits

    proxy_test = _source(SRC / "test" / "modelRegistryProxy.test.ts")
    for case in (
        "non-https scheme",
        "another host or another Region",
        "lookalike host suffix",
        "userinfo",
        "path, query or hash",
        "not a URL",
        "never echoes the raw target",
    ):
        assert case in proxy_test, f"proxy guard test lacks case: {case}"


def test_studio_security__source__query_lifecycle_error_mapping_and_response_guards() -> (
    None
):
    """Admin reads are uncached-on-mount with no polling, guards reject a
    non-JSON 200, every mutation invalidates in onSettled, 403 clears only the
    admin prefix, and the refusal banner renders server text (V-6, V-9, V-12)."""
    role_queries = _strip_comments(
        _source(SRC / "features" / "role-definitions" / "roleDefinitionsQueries.ts")
    )
    registry_queries = _strip_comments(
        _source(SRC / "features" / "model-registry" / "modelRegistryQueries.ts")
    )
    audit_queries = _strip_comments(
        _source(SRC / "features" / "audit-trail" / "auditTrailQueries.ts")
    )

    for name, source in (
        ("roleDefinitionsQueries", role_queries),
        ("modelRegistryQueries", registry_queries),
        ("auditTrailQueries", audit_queries),
    ):
        assert "staleTime: 0" in source, name
        assert "refetchOnMount: 'always'" in source, name
        assert "refetchInterval" not in source, name
        assert "refetchOnWindowFocus" not in source, name
        # retry is off (inherited or explicit `retry: false`), never enabled.
        assert re.search(r"retry:\s*(?!\s*false)", source) is None, name

    assert "expectList" in role_queries and "limit: ADMIN_LIST_LIMIT" in role_queries
    assert (
        "expectList" in registry_queries
        and "limit: ADMIN_LIST_LIMIT" in registry_queries
    )
    assert "expectRecord" in audit_queries and "expectList" in audit_queries
    assert "limit: ADMIN_LIST_LIMIT" in audit_queries
    assert "enabled: id !== null" in audit_queries
    # Every mutation invalidates in onSettled.
    assert role_queries.count("onSettled") >= 2, (
        "role create/update must invalidate in onSettled"
    )
    assert registry_queries.count("onSettled") >= 6, (
        "every registry mutation must invalidate in onSettled"
    )
    assert (
        "invalidateQueries" in role_queries and "invalidateQueries" in registry_queries
    )

    response_guards = _strip_comments(
        _source(SRC / "features" / "admin-common" / "adminResponse.ts")
    )
    assert "Array.isArray(data)" in response_guards
    assert "throw new Error(" in response_guards
    assert "not a JSON array" in response_guards
    assert "not a JSON object" in response_guards
    assert "dev proxy" in response_guards

    for screen_name in (
        "role-definitions/RoleDefinitionsScreen.tsx",
        "model-registry/ModelRegistryScreen.tsx",
        "audit-trail/AuditTrailScreen.tsx",
    ):
        screen = _strip_comments(_source(SRC / "features" / screen_name))
        assert "query.queryKey[0] === 'admin'" in screen, screen_name
        assert "removeQueries(" in screen, screen_name
        assert "queryKey[0] === 'identity'" not in screen, screen_name

    banner = _strip_comments(_source(SRC / "components" / "RefusalBanner.tsx"))
    assert 'role="alert"' in banner
    assert (
        "{reason}" in banner and "{message}" in banner and "{correlationId}" in banner
    )
    assert "dangerouslySetInnerHTML" not in banner

    # No hard-coded server refusal text in the admin feature sources (VS-5).
    hard_coded = [
        "'Forbidden'",
        '"Forbidden"',
        "'Conflict'",
        '"Conflict"',
        "'InvalidInput'",
        '"InvalidInput"',
        "'MissingIdempotencyKey'",
        '"MissingIdempotencyKey"',
        "'PolicyServiceUnavailable'",
        '"PolicyServiceUnavailable"',
    ]
    for path in _admin_feature_sources():
        content = _strip_comments(_source(path))
        for literal in hard_coded:
            assert literal not in content, f"{_project(path)} hard-codes {literal}"


def test_studio_security__source__role_profile_and_binding_form_invariants() -> None:
    """System role name read-only; isSystem/id/href never in a body; profile
    name/state never in create/update; only active profiles offered; no
    credential control (V-10, V-11)."""
    role_form = _strip_comments(
        _source(SRC / "features" / "role-definitions" / "RoleFormDialog.tsx")
    )
    assert "role-form-name-readonly" in role_form
    assert "isSystemRole && role" in role_form
    assert (
        "if (!role.isSystem && trimmedName !== role.name) patch.name = trimmedName"
        in role_form
    )
    assert (
        "isSystem"
        not in role_form.split("const body: RoleCreate")[-1].split("};", 1)[0]
    )
    assert "role-form-name-error" in role_form and "Role name is required." in role_form
    assert "aria-invalid" in role_form and "aria-describedby" in role_form
    assert "role-form-name-error" in role_form

    binding_dialog = _strip_comments(
        _source(SRC / "features" / "model-registry" / "AgentBindingDialog.tsx")
    )
    assert "profiles.filter((profile) => profile.state === 'active')" in binding_dialog
    assert "agent-binding-form-no-active" in binding_dialog
    assert "Select an active profile" in binding_dialog
    assert "disabled={busy || profileName === ''}" in binding_dialog
    assert "if (profileName === '') return null;" in binding_dialog
    assert "agent-binding-form-agent-readonly" in binding_dialog
    assert "agent-binding-form-agent" in binding_dialog
    assert (
        "const body: AgentModelBindingCreate = { agent: agent.trim(), profileName };"
        in binding_dialog
    )

    # No AppSync/live subscription or polling in the admin screens.
    admin_dirs = [
        SRC / "features" / "admin-common",
        SRC / "features" / "role-definitions",
        SRC / "features" / "model-registry",
        SRC / "features" / "audit-trail",
    ]
    for directory in admin_dirs:
        for path in _walk_ts(directory):
            content = _strip_comments(_source(path))
            for banned in (
                "refetchInterval",
                "useLiveEvents",
                "subscribe(",
                "EventSource",
                "WebSocket",
            ):
                assert banned not in content, f"{_project(path)} uses {banned}"


def test_studio_security__source__infra_additive_lines_only_and_no_new_csp_origin_iam_secret_or_resource() -> (
    None
):
    """The Studio-admin-only infra additions (fixed range 896ec001..9ee9e47d)
    are additive only (model-registry and admin-system-role lines), and the
    live current-tree security invariants hold: the exact connect-src
    construction, Studio connect [signIn], Portal connect [signIn, documents]
    plus at most one guarded wss:// live host, the exact API pick lists and
    runtime config keys, no publishing key and no IAM/secret/resource construct
    beyond the WebApp itself (V-14, V-17, T7)."""
    hosting = _source(ROOT / "infra" / "lib" / "web-hosting-stack.ts")
    studio_block = hosting.split("const studio = new WebApp", 1)[1].split(
        "const portalConnect", 1
    )[0]
    portal_block = hosting.split("const portal = new WebApp", 1)[1].split(
        "new cdk.CfnOutput", 1
    )[0]
    # CSP stays exactly `connect-src 'self' <connect list>`.
    assert "`connect-src 'self' ${props.connect.join(' ')}`" in hosting
    assert "connect: [signIn]" in hosting
    assert "connect: [signIn, modelRegistry]" not in hosting
    # One literal connect array only (Studio); Portal uses portalConnect, built
    # from [signIn, documents] plus at most one guarded wss:// live-channel
    # host (exactly one wss:// host, no other origin or wildcard).
    assert re.findall(r"connect:\s*\[[^\]]*\]", hosting) == ["connect: [signIn]"]
    assert "connect: portalConnect" in portal_block
    assert "const portalConnect = [signIn, documents];" in hosting
    assert hosting.count("portalConnect.push(") == 1
    assert (
        "if (liveChannelUrl !== undefined) portalConnect.push(`wss://${Fn.select(2, Fn.split('/', liveChannelUrl))}`);"
        in hosting
    )
    assert "'*'" not in hosting.split("const portalConnect", 1)[1].split(
        "const portal", 1
    )[0]
    # The model-registry and merged event-hub prefixes; exact Studio and Portal
    # API pick lists on the current tree (no other API origin is forwarded).
    assert "modelRegistry: '/tmf-api/modelRegistryManagement/*'" in hosting
    assert "eventHub: '/tmf-api/event/*'" in hosting
    studio_pick = re.search(
        r"apis: pick\(\s*\{ \.\.\.props\.apis, eventHub: props\.eventHubApiEndpoint \},\s*\[([^\]]+)\]",
        studio_block,
    )
    assert studio_pick is not None
    assert re.findall(r"'([^']+)'", studio_pick.group(1)) == [
        "identityAccess",
        "orchestration",
        "productOrdering",
        "productCatalog",
        "serviceCatalog",
        "eventHub",
        "modelRegistry",
    ]
    portal_pick = re.search(
        r"apis: pick\(\s*\{ \.\.\.props\.apis, eventHub: props\.eventHubApiEndpoint \},\s*\[([^\]]+)\]",
        portal_block,
    )
    assert portal_pick is not None
    assert re.findall(r"'([^']+)'", portal_pick.group(1)) == [
        "projectManagement",
        "identityAccess",
        "productOrdering",
    ]
    # Runtime configs carry public identifiers only: Studio has the fixed
    # same-origin keys and no live socket; Portal has baseConfig plus exactly
    # the guarded live-channel address; no publishing key or secret.
    assert "VITE_MODEL_REGISTRY_API_BASE_URL: '/'" in studio_block
    assert "VITE_EVENT_HUB_API_BASE_URL: '/'" in studio_block
    assert "VITE_IDENTITY_ACCESS_API_BASE_URL: '/'" in studio_block
    assert sorted(re.findall(r"VITE_[A-Z0-9_]+", studio_block)) == [
        "VITE_EVENT_HUB_API_BASE_URL",
        "VITE_IDENTITY_ACCESS_API_BASE_URL",
        "VITE_MODEL_REGISTRY_API_BASE_URL",
    ]
    assert "VITE_APPSYNC_EVENTS_URL" not in studio_block
    assert (
        "...baseConfig," in portal_block
        and "...(liveChannelUrl !== undefined ? { VITE_APPSYNC_EVENTS_URL: liveChannelUrl } : {}),"
        in portal_block
    )
    assert sorted(re.findall(r"VITE_[A-Z0-9_]+", portal_block)) == [
        "VITE_APPSYNC_EVENTS_URL"
    ]
    assert "apiKey" not in hosting
    assert "APPSYNC_API_KEY" not in hosting
    assert "events-api-key" not in hosting
    assert "SecretValue" not in hosting
    # No IAM/secret/resource construct beyond the WebApp itself (two apps share
    # the construct class) and the WAF ACL policy statements.
    assert "new iam.PolicyStatement" in hosting
    assert "new iam.Role" not in hosting
    assert "new iam.User" not in hosting
    assert "new secretsmanager." not in hosting
    assert "new ssm." not in hosting
    assert "new sqs." not in hosting
    assert "new lambda." not in hosting
    assert hosting.count("new s3.Bucket(") == 1
    assert hosting.count("new cloudfront.Distribution(") == 1
    assert hosting.count("new cloudfront.ResponseHeadersPolicy(") == 1
    assert hosting.count("new cloudfront.Function(") == 1

    hosting_added = _added_lines("infra/lib/web-hosting-stack.ts")
    for line in hosting_added:
        assert "modelRegistry" in line or "VITE_MODEL_REGISTRY_API_BASE_URL" in line, (
            f"unexpected added line in web-hosting-stack.ts: {line!r}"
        )
    forbidden_added = re.compile(
        r"\biam\b|Secret|new\s+.*Role|new\s+.*Bucket|new\s+.*Function|addBehavior|WebAcl|waf|certificate|connect:",
        re.IGNORECASE,
    )
    assert not any(forbidden_added.search(line) for line in hosting_added), (
        hosting_added
    )

    model_registry_stack_added = _added_lines("infra/lib/model-registry-stack.ts")
    for line in model_registry_stack_added:
        assert "apiEndpoint" in line or line.strip() == "", (
            f"unexpected added line in model-registry-stack.ts: {line!r}"
        )
    galaxy_added = _added_lines("infra/bin/galaxy.ts")
    for line in galaxy_added:
        assert "modelRegistry" in line, f"unexpected added line in galaxy.ts: {line!r}"

    # The seed additions are the admin system role only — no new Cognito group,
    # user, user-role row, resource, IAM or secret.
    for relative in (
        "infra/lambda/seed/src/galaxy_seed/seed.py",
        "infra/lambda/seed/src/galaxy_seed/store.py",
    ):
        for line in _added_lines(relative):
            for banned in (
                "create_group",
                "admin_create_user",
                "create_secret",
                "get_or_create_user_role",
            ):
                assert banned not in line, f"{relative} adds {banned}: {line!r}"

    # The infra stack test carries the six Studio paths and the runtime config.
    infra_test = _source(ROOT / "infra" / "test" / "web-hosting-stack.test.ts")
    assert "VITE_MODEL_REGISTRY_API_BASE_URL: '/'" in infra_test
    assert "'/tmf-api/modelRegistryManagement/*'" in infra_test


def test_studio_security__files__no_change_outside_declared_scope() -> None:
    """No file under contracts/, services/, simulators/, agents/, packages/,
    docs/architecture/, docs/adr/ or CHANGELOG.md changed, and no package.json
    or lockfile changed (AGENTS.md §8.1, §8.5; design › Global constraints)."""
    changed = _changed_paths()
    assert changed, "the change diff must not be empty"
    banned_prefixes = (
        "contracts/",
        "services/",
        "simulators/",
        "agents/",
        "packages/",
        "docs/architecture/",
        "docs/adr/",
    )
    banned_names = {
        "CHANGELOG.md",
        "package.json",
        "package-lock.json",
        "uv.lock",
        "pyproject.toml",
    }
    violations = [
        path
        for path in sorted(changed)
        if path.startswith(banned_prefixes) or path.rsplit("/", 1)[-1] in banned_names
    ]
    assert violations == [], f"files changed outside the declared scope: {violations}"


def test_studio_security__docs__accepted_residuals_recorded_with_owners_not_defects() -> (
    None
):
    """The accepted residuals TM-3/R1, R2, R3, R5 and R6 are recorded with
    owners in the threat model and the runbook (no weakening of any assertion);
    the demo and runbook state the seeded-system-role precondition."""
    threat = _source(
        ROOT
        / "openspec"
        / "changes"
        / "archive"
        / "2027-01-01-harden-studio-shell-and-admin"
        / "factory"
        / "threat-model.md"
    )
    section_8 = threat.split("## 8. Residual risk register", 1)[1].split("## 9.", 1)[0]
    for residual in ("R1", "R2", "R3", "R4", "R5", "R6"):
        assert f"| {residual} |" in section_8, f"residual {residual} not recorded"
    assert "`solution-architect`" in section_8
    assert "`technical-designer`" in section_8
    assert "R4 | Dev seed preconditions" in section_8
    assert "Resolved" in section_8

    runbook = _source(ROOT / "docs" / "runbooks" / "studio-shell-and-admin.md")
    for residual in ("R1", "R2", "R3", "R5", "R6"):
        assert residual in runbook, f"runbook lacks residual {residual}"
    assert "solution-architect" in runbook
    assert "technical-designer" in runbook
    assert "TM-3" in runbook
    assert "seeded system role" in runbook
    assert "Sign in again" in runbook or "sign in again" in runbook

    demo = _source(ROOT / "docs" / "demo" / "harden-studio-shell-and-admin.md")
    assert "admin" in demo and "System role" in demo
    assert "precondition" in demo.lower()
    assert "reasoning" in demo and "fast" in demo


def _assert_seed_admin_role_precondition() -> None:
    """Run task 4.1's seed assertion — the admin row is seeded ``is_system``."""
    import importlib.util

    seed_src = ROOT / "infra" / "lambda" / "seed" / "src"
    seed_tests = ROOT / "infra" / "lambda" / "seed" / "tests"
    seed_file = seed_tests / "test_seed.py"
    if not seed_file.exists():
        pytest.fail(
            "the admin system-role seed task (task 4.1) has not landed: "
            "infra/lambda/seed/tests/test_seed.py is missing"
        )
    for directory in (str(seed_tests), str(seed_src)):
        if directory not in sys.path:
            sys.path.insert(0, directory)
    spec = importlib.util.spec_from_file_location(
        "studio_security_seed_test", seed_file
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assertion = getattr(module, "test_seed_gives_admin_the_admin_system_role", None)
    if assertion is None:
        pytest.fail(
            "the admin system-role seed assertion is missing — task 4.1 has not landed"
        )
    try:
        assertion()
    except AssertionError as exc:  # pragma: no cover - failure path
        pytest.fail(f"the seeded admin role is not a system role: {exc}")
    except ImportError as exc:  # pragma: no cover - failure path
        pytest.fail(f"the seed task cannot be imported: {exc}")


def test_studio_security__seed__admin_role_is_a_system_role_precondition() -> None:
    """The seeded admin role is a system role: the seed test asserts
    ``is_system = True``; the seeded hash in the harness lists admin as
    isSystem; the Role definitions screen renders it read-only as ``System role``."""
    _assert_seed_admin_role_precondition()

    roles = _id_call("GET", "/role?limit=200")
    assert roles.status == 200, roles.body
    admin_row = next((role for role in roles.body if role["name"] == "admin"), None)
    assert admin_row is not None, "the admin role row is missing"
    assert admin_row.get("isSystem") is True, admin_row

    screen = _strip_comments(
        _source(SRC / "features" / "role-definitions" / "RoleDefinitionsScreen.tsx")
    )
    assert "System role" in screen and "Not a system role" in screen
    form = _strip_comments(
        _source(SRC / "features" / "role-definitions" / "RoleFormDialog.tsx")
    )
    assert "role-form-name-readonly" in form
    assert "Role name (system role — not editable)" in form

#!/usr/bin/env python3
"""Galaxy Act 3 demo — identity & access (add-identity-access task 6.1).

Plays the demo story from the proposal end to end against a deployed dev
environment:

1. **PKCE sign-in as the PM** — semi-interactive: the script prints the
   Cognito hosted-UI authorize URL (S256 challenge); the human signs in as
   ``galaxy-pm`` in a browser and pastes back the redirect URL (or the bare
   ``code``); the script exchanges the code for tokens.
   Fallback for non-interactive runs: ``GALAXY_DEMO_PM_TOKEN``.
2. **PM collection query** — ``GET /demoCustomerRecord`` returns only the
   assigned customer's (customer-a) records.
3. **Forbidden call** — the PM requests a customer-b record by id and is
   rejected with a TMF-shaped 403 (no item data).
4. **Admin assignment flip** — the admin (``GALAXY_DEMO_ADMIN_TOKEN``, or a
   pasted token in interactive mode) deletes the PM→customer-a assignment and
   creates PM→customer-b. The change takes effect for the very next policy
   decision — no redeploy, no sync.
5. **PM re-query** — the PM's next ``GET /demoCustomerRecord`` now shows
   customer-b's records.
6. **M2M client** — the script reads the M2M client secret from Secrets
   Manager at run time, obtains a client-credentials token and calls the
   protected collection endpoint (the demo-scope grant sees all records).

Configuration is resolved from CLI flags, then ``infra/cdk-outputs.dev.json``
(``Galaxy-dev-Identity``: ``UserPoolDomain``, ``UserPoolClientId``,
``M2MClientId``; ``Galaxy-dev-IdentityAccess``: ``IdentityAccessApiUrl`` —
the API moved to its own stack in add-notification-service task 8.4, board
m-2029).

The API URL is guarded like the smoke test (TM-03): only https endpoints on
``*.execute-api.us-east-2.amazonaws.com`` are accepted; ``--allow-url``
overrides for local testing only.

Dependencies: Python 3.13 standard library only, except ``boto3`` which is
imported lazily for the M2M secret read (step 6). Run from a uv environment
that has boto3, e.g.::

    uv run --with boto3 python scripts/demo-identity-access.py

Exit codes:
    0 — the demo completed and every assertion passed
    1 — a demo step failed (assertion or unexpected HTTP status)
    2 — usage/config error (missing outputs, tokens refused, bad URL)
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
OUTPUTS_FILE = ROOT / "infra" / "cdk-outputs.dev.json"
STACK = "Galaxy-dev-Identity"
#: The identity-access API stack (add-notification-service task 8.4; board
#: m-2029): the API moved OUT of Galaxy-dev-Identity into its own stack that
#: deploys after ComponentIdentities (the notificationsM2mClientId audience
#: entry is cycle-free there). Its endpoint output is IdentityAccessApiUrl.
IDENTITY_ACCESS_STACK = "Galaxy-dev-IdentityAccess"

#: The PKCE client's demo redirect — must match the stack's callback URL
#: (infra/lib/identity-stack.ts DEMO_CALLBACK_URL).
CALLBACK_URL = "https://galaxy-dev.example.com/oauth2/idpresponse"

#: OAuth scopes the PKCE client is allowed (stack: openid, email, profile).
SCOPES = "openid email profile"

#: TM-03 URL guard (same policy as scripts/smoke-test.mjs): only us-east-2
#: API Gateway endpoints, so the demo can never be pointed at an arbitrary
#: host by a corrupted outputs file or a typo.
ALLOWED_HOST_PATTERN = "execute-api.us-east-2.amazonaws.com"

M2M_SECRET_NAME = "galaxy/dev/identity/m2m-client-secret"

REQUEST_TIMEOUT_S = 15


class DemoError(Exception):
    """A demo step failed (exit 1)."""


class ConfigError(Exception):
    """Usage/config problem (exit 2)."""


# ---------------------------------------------------------------------------
# Config resolution
# ---------------------------------------------------------------------------


def load_outputs() -> dict[str, Any]:
    if not OUTPUTS_FILE.exists():
        raise ConfigError(
            f"outputs file not found: {OUTPUTS_FILE}\n"
            f"Deploy first (npx cdk deploy Galaxy-dev-Identity "
            f"--outputs-file infra/cdk-outputs.dev.json) or pass --api-url etc."
        )
    try:
        data = json.loads(OUTPUTS_FILE.read_text())
    except json.JSONDecodeError as exc:
        raise ConfigError(f"outputs file is not valid JSON: {exc}") from exc
    stack = data.get(STACK)
    if not stack:
        raise ConfigError(f"outputs file has no '{STACK}' stack — deploy it first.")
    # The identity-access API moved to Galaxy-dev-IdentityAccess (task 8.4;
    # board m-2029) — fold its endpoint output into the merged dict.
    access = data.get(IDENTITY_ACCESS_STACK) or {}
    merged = dict(stack)
    if access.get("IdentityAccessApiUrl"):
        merged["IdentityAccessApiUrl"] = access["IdentityAccessApiUrl"]
    return merged


def resolve_config(args: argparse.Namespace) -> dict[str, str]:
    outputs: dict[str, Any] = {}
    if OUTPUTS_FILE.exists():
        try:
            outputs = load_outputs()
        except ConfigError:
            outputs = {}  # CLI flags may cover everything; fail below if not.

    def pick(flag: str, key: str, label: str) -> str:
        value = getattr(args, flag, None) or outputs.get(key)
        if not value:
            raise ConfigError(
                f"missing {label}: pass --{flag} or deploy the Galaxy stacks "
                f"({STACK} / {IDENTITY_ACCESS_STACK}) so "
                f"{OUTPUTS_FILE.name} contains {key}."
            )
        return str(value)

    api_url = pick("api_url", "IdentityAccessApiUrl", "identity-access API URL")
    assert_allowed_url(api_url, args.allow_url)
    # The UserPoolDomain output is the domain *prefix*; the Cognito hosted UI
    # (/login) and the /oauth2/token endpoint live at the full domain
    # "<prefix>.auth.<region>.amazoncognito.com". Build it unless --domain
    # already carries a full domain.
    domain = pick("domain", "UserPoolDomain", "Cognito domain")
    if ".amazoncognito.com" not in domain:
        domain = f"{domain}.auth.{args.region}.amazoncognito.com"
    return {
        "api_url": api_url.rstrip("/"),
        "domain": domain,
        "client_id": pick("client_id", "UserPoolClientId", "PKCE client id"),
        "m2m_client_id": pick("m2m_client_id", "M2MClientId", "M2M client id"),
        "region": args.region,
    }


def assert_allowed_url(url: str, allow_url: bool) -> None:
    if allow_url:
        print(f"  ! URL guard bypassed via --allow-url (local testing only)")
        return
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise ConfigError(
            f"TM-03 URL guard: only https:// URLs are accepted, got '{url}'."
        )
    host = parsed.hostname or ""
    if not host.endswith("." + ALLOWED_HOST_PATTERN) and host != ALLOWED_HOST_PATTERN:
        raise ConfigError(
            f"TM-03 URL guard: host '{host}' is not an API Gateway endpoint in "
            f"us-east-2 (*.{ALLOWED_HOST_PATTERN}). Pass --allow-url to override "
            f"(local testing only)."
        )


# ---------------------------------------------------------------------------
# HTTP helpers (stdlib only)
# ---------------------------------------------------------------------------


def http_request(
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
        raise DemoError(f"could not reach {url}: {exc.reason}") from exc


def api_call(
    cfg: dict[str, str],
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: Any | None = None,
    idempotency_key: str | None = None,
) -> tuple[int, Any, dict[str, str]]:
    """Call the identity API; return (status, parsed-body-or-raw, headers)."""
    url = cfg["api_url"] + path
    headers = {"Accept": "application/json", "X-Correlation-Id": str(uuid.uuid4())}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    status, resp_headers, raw = http_request(method, url, headers=headers, data=data)
    try:
        parsed: Any = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        parsed = raw.decode(errors="replace")
    return status, parsed, resp_headers


def tmf_error_detail(body: Any) -> str:
    """Best-effort one-line summary of a TMF Error body."""
    if isinstance(body, dict):
        code = body.get("code")
        message = body.get("message")
        reason = body.get("reason")
        return " ".join(str(p) for p in (code, message, reason) if p)
    return str(body)[:200]


# ---------------------------------------------------------------------------
# Step 1 — PKCE sign-in (semi-interactive)
# ---------------------------------------------------------------------------


def pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


def authorize_url(cfg: dict[str, str], challenge: str, state: str) -> str:
    params = urllib.parse.urlencode(
        {
            "response_type": "code",
            "client_id": cfg["client_id"],
            "redirect_uri": CALLBACK_URL,
            "scope": SCOPES,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
    )
    return f"https://{cfg['domain']}/login?{params}"


def extract_code(pasted: str) -> str:
    """Accept a full redirect URL or a bare authorization code."""
    pasted = pasted.strip()
    if "://" not in pasted:
        return pasted  # bare code
    parsed = urllib.parse.urlparse(pasted)
    query = urllib.parse.parse_qs(parsed.query)
    if "code" not in query:
        # The code can also arrive in the fragment (implicit), but the PKCE
        # flow uses the query; anything else is a user error.
        raise DemoError("the pasted URL has no 'code' parameter — paste the full redirect URL")
    return query["code"][0]


def exchange_code(cfg: dict[str, str], code: str, verifier: str) -> str:
    body = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "client_id": cfg["client_id"],
            "code": code,
            "redirect_uri": CALLBACK_URL,
            "code_verifier": verifier,
        }
    ).encode()
    status, _, raw = http_request(
        "POST",
        f"https://{cfg['domain']}/oauth2/token",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=body,
    )
    if status != 200:
        raise DemoError(f"code exchange failed (HTTP {status}): {raw.decode(errors='replace')[:300]}")
    token = json.loads(raw).get("access_token")
    if not token:
        raise DemoError("code exchange response carried no access_token")
    return token


def jwt_sub(access_token: str) -> str:
    """Decode the ``sub`` claim from a JWT access token (no verification —
    the API verifies; the demo only needs the claim for the assignment flip)."""
    try:
        _, payload, _ = access_token.split(".", 2)
        padded = payload + "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
        return str(claims["sub"])
    except Exception as exc:  # noqa: BLE001 — demo script, fail loudly
        raise DemoError(f"could not read 'sub' from the PM access token: {exc}") from exc


def get_pm_token(cfg: dict[str, str], args: argparse.Namespace) -> str:
    token = args.pm_token or os.environ.get("GALAXY_DEMO_PM_TOKEN")
    if token:
        print("  using PM token from " + ("--pm-token" if args.pm_token else "GALAXY_DEMO_PM_TOKEN"))
        return token
    if args.no_prompt:
        raise ConfigError(
            "no PM token: set GALAXY_DEMO_PM_TOKEN or pass --pm-token "
            "(--no-prompt refuses interactive sign-in)."
        )
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(8)
    url = authorize_url(cfg, challenge, state)
    print("\n  ── PKCE sign-in (act 3, step 1) ─────────────────────────────")
    print("  Open this URL in a browser and sign in as the PM user")
    print("  (galaxy-pm, password in Secrets Manager "
          "galaxy/dev/identity/pm-user-password):")
    print()
    print(f"    {url}")
    print()
    print("  After sign-in the browser lands on a dead demo page — that is")
    print("  expected. Copy the FULL redirect URL from the address bar")
    print(f"  ({CALLBACK_URL}?code=...&state=...) and paste it below.")
    while True:
        pasted = input("  redirect URL (or bare code): ").strip()
        if not pasted:
            continue
        try:
            code = extract_code(pasted)
        except DemoError as exc:
            print(f"  ! {exc}")
            continue
        break
    print("  exchanging the authorization code (S256 verifier)...")
    return exchange_code(cfg, code, verifier)


def get_admin_token(args: argparse.Namespace) -> str:
    token = args.admin_token or os.environ.get("GALAXY_DEMO_ADMIN_TOKEN")
    if token:
        print("  using admin token from " + ("--admin-token" if args.admin_token else "GALAXY_DEMO_ADMIN_TOKEN"))
        return token
    if args.no_prompt:
        raise ConfigError(
            "no admin token: set GALAXY_DEMO_ADMIN_TOKEN or pass --admin-token "
            "(--no-prompt refuses interactive prompts)."
        )
    print("\n  ── Admin token (act 3, step 4) ──────────────────────────────")
    print("  Sign in as the admin user (galaxy-admin) in another browser tab")
    print("  at the same hosted-UI URL, copy its access token (e.g. from the")
    print("  browser devtools or a token tool) and paste it below.")
    while True:
        pasted = input("  admin access token: ").strip()
        if pasted:
            return pasted


# ---------------------------------------------------------------------------
# Demo steps
# ---------------------------------------------------------------------------


def step(title: str) -> None:
    print(f"\n▶ {title}")


def ok(message: str) -> None:
    print(f"  ✓ {message}")


def fail(message: str) -> None:
    raise DemoError(message)


def list_records(cfg: dict[str, str], token: str) -> list[dict[str, Any]]:
    status, body, _ = api_call(cfg, "GET", "/tmf-api/identityAccessManagement/v1/demoCustomerRecord", token=token)
    if status != 200:
        fail(f"GET /demoCustomerRecord returned HTTP {status}: {tmf_error_detail(body)}")
    if not isinstance(body, list):
        fail(f"GET /demoCustomerRecord returned an unexpected body: {body!r:.200}")
    return body


def customer_of(record: dict[str, Any]) -> str:
    customer = record.get("customer") or {}
    return str(customer.get("id", "?"))


def step_pm_collection(cfg: dict[str, str], pm_token: str) -> None:
    step("PM collection query — only the assigned customer's records")
    records = list_records(cfg, pm_token)
    if not records:
        fail("the PM sees no records at all — is the seed deployed?")
    keys = {customer_of(r) for r in records}
    if keys != {"customer-a"}:
        fail(f"PM collection shows customers {sorted(keys)} — expected only ['customer-a']")
    ok(f"PM sees {len(records)} record(s), all customer-a: "
       + ", ".join(str(r.get("title", "?")) for r in records[:3]))


def step_forbidden_call(cfg: dict[str, str], pm_token: str, admin_token: str) -> None:
    step("Forbidden call — PM requests a customer-B record (expect TMF 403)")
    all_records = list_records(cfg, admin_token)
    b_records = [r for r in all_records if customer_of(r) == "customer-b"]
    if not b_records:
        fail("no customer-b records found (admin view) — is the seed deployed?")
    target = b_records[0]
    ok(f"admin sees all {len(all_records)} records (both customers) — the admin view")
    record_id = target["id"]
    status, body, _ = api_call(
        cfg, "GET", f"/tmf-api/identityAccessManagement/v1/demoCustomerRecord/{record_id}",
        token=pm_token,
    )
    if status != 403:
        fail(f"PM GET customer-b record returned HTTP {status} — expected 403: {tmf_error_detail(body)}")
    ok(f"PM GET /demoCustomerRecord/{record_id} → 403: {tmf_error_detail(body)}")


def step_admin_flip(cfg: dict[str, str], admin_token: str, pm_sub: str) -> None:
    step("Admin assignment flip — PM moves from customer-a to customer-b")
    base = "/tmf-api/identityAccessManagement/v1"
    status, body, _ = api_call(cfg, "GET", f"{base}/customerAssignment?user={urllib.parse.quote(pm_sub)}", token=admin_token)
    if status != 200:
        fail(f"list assignments failed (HTTP {status}): {tmf_error_detail(body)}")
    assignments = body if isinstance(body, list) else []
    a_assignments = [a for a in assignments if (a.get("customer") or {}).get("id") == "customer-a"]
    if not a_assignments:
        fail("no PM→customer-a assignment found — is the seed deployed?")
    assignment_id = a_assignments[0]["id"]
    status, body, _ = api_call(
        cfg, "DELETE", f"{base}/customerAssignment/{assignment_id}",
        token=admin_token, idempotency_key=str(uuid.uuid4()),
    )
    if status != 204:
        fail(f"DELETE assignment returned HTTP {status}: {tmf_error_detail(body)}")
    ok(f"deleted assignment {assignment_id} (PM→customer-a)")
    status, body, _ = api_call(
        cfg, "POST", f"{base}/customerAssignment",
        token=admin_token,
        body={"user": {"id": pm_sub}, "customer": {"id": "customer-b"}},
        idempotency_key=str(uuid.uuid4()),
    )
    if status != 201:
        fail(f"POST assignment returned HTTP {status}: {tmf_error_detail(body)}")
    ok("created PM→customer-b assignment — effective for the very next decision")


def step_pm_requery(cfg: dict[str, str], pm_token: str) -> None:
    step("PM re-query — customer-B records now visible, no redeploy or sync")
    records = list_records(cfg, pm_token)
    if not records:
        fail("PM sees no records after the flip")
    keys = {customer_of(r) for r in records}
    if keys != {"customer-b"}:
        fail(f"PM collection after flip shows customers {sorted(keys)} — expected only ['customer-b']")
    ok(f"PM now sees {len(records)} record(s), all customer-b")


def step_m2m(cfg: dict[str, str]) -> None:
    step("M2M client — client-credentials token calls a protected endpoint")
    try:
        import boto3  # noqa: PLC0415 — lazy: stdlib-only until this step
    except ImportError as exc:
        raise ConfigError(
            "boto3 is required for the M2M secret read; run with "
            "'uv run --with boto3 python scripts/demo-identity-access.py'"
        ) from exc
    try:
        client = boto3.client("secretsmanager", region_name=cfg["region"])
        secret = client.get_secret_value(SecretId=M2M_SECRET_NAME)["SecretString"]
    except Exception as exc:  # noqa: BLE001 — surface the AWS error plainly
        raise ConfigError(
            f"could not read {M2M_SECRET_NAME} from Secrets Manager: {exc}"
        ) from exc
    body = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": cfg["m2m_client_id"],
            "client_secret": secret,
        }
    ).encode()
    status, _, raw = http_request(
        "POST",
        f"https://{cfg['domain']}/oauth2/token",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=body,
    )
    if status != 200:
        fail(f"M2M client-credentials grant failed (HTTP {status}): {raw.decode(errors='replace')[:300]}")
    m2m_token = json.loads(raw).get("access_token")
    if not m2m_token:
        fail("M2M token response carried no access_token")
    ok("obtained M2M access token (secret read from Secrets Manager at run time)")
    records = list_records(cfg, m2m_token)
    keys = {customer_of(r) for r in records}
    if keys != {"customer-a", "customer-b"}:
        fail(f"M2M sees customers {sorted(keys)} — expected both (demo-scope grant)")
    ok(f"M2M client sees all {len(records)} records (both customers)")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="demo-identity-access.py",
        description="Galaxy Act 3 demo: PKCE sign-in, customer-scoped collection, "
        "403 on another customer's record, live admin assignment flip, M2M token.",
        epilog="Tokens: GALAXY_DEMO_PM_TOKEN / GALAXY_DEMO_ADMIN_TOKEN for "
        "non-interactive runs. Config: CLI flags, else "
        "infra/cdk-outputs.dev.json (Galaxy-dev-Identity + "
        "Galaxy-dev-IdentityAccess).",
    )
    parser.add_argument("--api-url", help="identity-access HTTP API URL (else IdentityAccessApiUrl output)")
    parser.add_argument("--domain", help="Cognito domain (else UserPoolDomain output)")
    parser.add_argument("--client-id", help="PKCE client id (else UserPoolClientId output)")
    parser.add_argument("--m2m-client-id", help="M2M client id (else M2MClientId output)")
    parser.add_argument("--region", default="us-east-2", help="AWS region (default: us-east-2)")
    parser.add_argument("--pm-token", help="PM access token (else GALAXY_DEMO_PM_TOKEN or PKCE sign-in)")
    parser.add_argument("--admin-token", help="admin access token (else GALAXY_DEMO_ADMIN_TOKEN or prompt)")
    parser.add_argument("--no-prompt", action="store_true",
                        help="never prompt; fail if tokens are missing (CI/non-interactive)")
    parser.add_argument("--allow-url", action="store_true",
                        help="bypass the TM-03 URL guard (local testing only)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    print("Galaxy Act 3 demo — identity & access (add-identity-access)")
    try:
        cfg = resolve_config(args)
    except ConfigError as exc:
        print(f"\nconfig error: {exc}", file=sys.stderr)
        return 2
    print(f"  API:    {cfg['api_url']}")
    print(f"  domain: {cfg['domain']}")

    try:
        pm_token = get_pm_token(cfg, args)
        pm_sub = jwt_sub(pm_token)
        ok(f"PM signed in (sub={pm_sub[:8]}…)")
        step_pm_collection(cfg, pm_token)
        admin_token = get_admin_token(args)
        step_forbidden_call(cfg, pm_token, admin_token)
        step_admin_flip(cfg, admin_token, pm_sub)
        step_pm_requery(cfg, pm_token)
        step_m2m(cfg)
    except DemoError as exc:
        print(f"\n✗ demo failed: {exc}", file=sys.stderr)
        return 1
    except ConfigError as exc:
        print(f"\nconfig error: {exc}", file=sys.stderr)
        return 2
    except (KeyboardInterrupt, EOFError):
        print("\ninterrupted.", file=sys.stderr)
        return 2

    print("\n══ Act 3 complete: PKCE sign-in, scoped collection, 403, live flip, M2M ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
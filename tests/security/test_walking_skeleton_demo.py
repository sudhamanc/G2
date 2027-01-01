"""Security assertions for ``wire-walking-skeleton-demo`` (task 4.4;
``factory/threat-model.md`` §5 V-1, V-5, V-6, V-7, V-9; advisories ADV-1
m-5307 and ADV-3 m-5309; design ``Security and IAM`` and ``Integration ›
Studio ↔ event hub``).

Every assertion reads the delivered files (the demo script, the Studio
source, the Vite proxy config, the docs and the tests) — nothing is copied
into a fixture that could drift — and each detector has a planted sample
check proving the assertion is not vacuous.

- **V-1 URL guard** — ``_guarded_api_url`` refuses ``http``, non-``us-east-2``
  execute-api hosts, lookalike suffixes, private/loopback/link-local/metadata
  hosts and credentials in URLs; ``--allow-url`` accepts only loopback hosts
  (``localhost``/``127.0.0.1``/``[::1]``) over ``https`` without userinfo and
  still refuses ``http``, userinfo and every non-loopback host; every API base
  in the outputs is guarded at load; ``--dry-run`` makes no network call.
- **V-5 secret redaction** — sentinel secrets in the fake AWS seam never appear
  in captured stdout/stderr or in a raised message; ``_safe_body`` returns only
  TMF ``code``/``reason``/``message`` or sorted key names; the api-key mirror
  prints only secret names; no header/token is printed.
- **ADV-3 (m-5309)** — ``get_secret_value`` is never called for
  ``galaxy/dev/integration-hub/registry/<sys>/callback-hmac`` (only
  ``describe_secret``); ``create_secret`` is called only for the
  registry-namespace api-key name; source assertion on the script.
- **V-6** — the seeded DLQ body carries no secret-shaped value and passes
  ``galaxy_common.secrets.assert_no_secrets`` (with a planted-secret mutation
  check proving the guard fires).
- **V-7 / V-9 Studio source assertions** — walk ``apps/studio/src``: no
  ``dangerouslySetInnerHTML`` assignment, no browser storage, no hand-written
  ``fetch(`` in the new dead-letter modules, no console logging, no
  ``GALAXY_EVENT_HUB_PROXY_TARGET`` under ``apps/studio/src``, no
  ``VITE_*KEY*`` env, ``FALLBACK_POLL_MS`` is 30 000 and the dead-letter hooks
  import it, ``messageId`` reaches the API only as ``params.path.id``, the Vite
  proxy is dev-only, loopback-bound, target-guarded (https, no userinfo,
  execute-api suffix, no path/query/hash), has no ``configure`` hook, no
  rewrite and no header logging; the proxy guard unit cases exist.
- **No secret value in docs or tests**; the change adds no file under
  ``contracts/``, ``services/``, ``packages/``, ``infra/lib/``, ``infra/bin/``,
  ``docs/architecture/``, ``docs/adr/`` or ``CHANGELOG.md``.

Run (from the repository root)::

    uv run pytest tests/security/test_walking_skeleton_demo.py -q
"""

from __future__ import annotations

import contextlib
import inspect
import io
import json
import re
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = ROOT / "scripts" / "demo-walking-skeleton.py"
STUDIO_SRC = ROOT / "apps" / "studio" / "src"
STUDIO_OPS = STUDIO_SRC / "features" / "order-operations"
STUDIO_TEST = STUDIO_SRC / "test"
VITE_CONFIG = ROOT / "apps" / "studio" / "vite.config.ts"
VITE_PROXY = ROOT / "apps" / "studio" / "vite.proxy.ts"
UI_KIT_CACHE = ROOT / "packages" / "ui-kit" / "src" / "live" / "cache.ts"
DEMO_DOC = ROOT / "docs" / "demo" / "wire-walking-skeleton-demo.md"
RUNBOOK_DOC = ROOT / "docs" / "runbooks" / "walking-skeleton-demo.md"
E2E_SPEC = ROOT / "tests" / "e2e" / "walking-skeleton-demo.spec.ts"
TEST_FILES = (
    ROOT / "tests" / "contract" / "test_walking_skeleton_demo.py",
    ROOT / "tests" / "integration" / "test_walking_skeleton_demo.py",
    ROOT / "tests" / "security" / "test_walking_skeleton_demo.py",
    E2E_SPEC,
)

#: Secret-shaped value sentinels used only inside the fakes (never a real secret).
SENTINEL_ADMIN_PASSWORD = "SENTINEL-admin-password-value"
SENTINEL_PM_PASSWORD = "SENTINEL-pm-password-value"
SENTINEL_COSMOS_API_KEY = "SENTINEL-cosmos-simulator-api-key-value"
SENTINEL_OSO_API_KEY = "SENTINEL-oso-simulator-api-key-value"
SENTINEL_CALLBACK_HMAC_COSMOS = "SENTINEL-cosmos-callback-hmac-value"
SENTINEL_CALLBACK_HMAC_OSO = "SENTINEL-oso-callback-hmac-value"
SENTINEL_ADMIN_TOKEN = "SENTINEL-admin-access-token-value"
SENTINEL_PM_TOKEN = "SENTINEL-pm-access-token-value"
ALL_SENTINELS = (
    SENTINEL_ADMIN_PASSWORD,
    SENTINEL_PM_PASSWORD,
    SENTINEL_COSMOS_API_KEY,
    SENTINEL_OSO_API_KEY,
    SENTINEL_CALLBACK_HMAC_COSMOS,
    SENTINEL_CALLBACK_HMAC_OSO,
    SENTINEL_ADMIN_TOKEN,
    SENTINEL_PM_TOKEN,
)

ADMIN_PASSWORD_SECRET = "galaxy/dev/identity/admin-user-password"
PM_PASSWORD_SECRET = "galaxy/dev/identity/pm-user-password"
REGISTRY_PREFIX = "galaxy/dev/integration-hub/registry"
GUARDED_HOST = "execute-api.us-east-2.amazonaws.com"

#: Secret-shaped shapes the seeded DLQ body must not carry (V-6).
SECRET_SHAPE_RE = re.compile(
    r"(?i)(password|passwd|secret[_-]?key|access[_-]?token|api[_-]?key|"
    r"authorization|bearer\s+[a-z0-9])"
)


def _load_demo_module() -> Any:
    spec = spec_from_file_location("demo_walking_skeleton_security", SCRIPT_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover
        raise ImportError(f"cannot load {SCRIPT_PATH}")
    module = module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


DEMO = _load_demo_module()


def _outputs() -> dict[str, Any]:
    def api(name: str) -> str:
        return f"https://{name}.execute-api.us-east-2.amazonaws.com"

    return {
        "Galaxy-dev-Identity": {
            "UserPoolDomain": "galaxy-dev-auth",
            "UserPoolId": "us-east-2_POOL",
            "UserPoolClientId": "client-web",
        },
        "Galaxy-dev-IntegrationHub": {"ApiUrl": api("integration-hub")},
        "Galaxy-dev-EventHub": {"EventHubApiUrl": api("event-hub")},
        "Galaxy-dev-ProductCatalog": {"ApiEndpoint": api("product-catalog")},
        "Galaxy-dev-ServiceCatalog": {"ApiEndpoint": api("service-catalog")},
        "Galaxy-dev-ProductOrdering": {"ApiEndpoint": api("product-ordering")},
        "Galaxy-dev-ServiceOrdering": {"ApiEndpoint": api("service-ordering")},
        "Galaxy-dev-Orchestration": {"ApiEndpoint": api("orchestration")},
        "Galaxy-dev-ProjectManagement": {"ApiEndpoint": api("project-management")},
        "Galaxy-dev-CosmosSimulator": {"ApiEndpoint": api("cosmos")},
        "Galaxy-dev-OsoSimulator": {"ApiEndpoint": api("oso")},
        "Galaxy-dev-CpqSimulator": {
            "ApiEndpoint": api("cpq"),
            "StateTableName": "galaxy-dev-cpq-simulator-state",
        },
        "Galaxy-dev-WebHosting": {
            "StudioUrl": "https://studio.galaxy.example.com",
            "PortalUrl": "https://portal.galaxy.example.com",
        },
    }


# ===========================================================================
# V-1 — URL guard
# ===========================================================================


UNGUARDED_API_URLS = [
    # Non-https schemes.
    "http://api.execute-api.us-east-2.amazonaws.com",
    "http://127.0.0.1",
    "http://localhost:5174",
    "ftp://api.execute-api.us-east-2.amazonaws.com",
    "file:///etc/passwd",
    # Another Region, or no Region label at all.
    "https://api.execute-api.us-west-2.amazonaws.com",
    "https://api.execute-api.us-east-1.amazonaws.com",
    "https://api.execute-api.amazonaws.com",
    # Lookalike host suffixes (attacker-controlled domains).
    "https://api.execute-api.us-east-2.amazonaws.com.attacker.test",
    "https://evil-execute-api.us-east-2.amazonaws.com.attacker.test",
    "https://api.execute-api.us-east-2.amazonaws.com.evil.com",
    "https://execute-api.us-east-2.amazonaws.com.evil.com",
    "https://not-execute-api.us-east-2.amazonaws.com",
    # Private, loopback, link-local and metadata addresses (no --allow-url).
    "https://127.0.0.1",
    "https://localhost",
    "https://[::1]",
    "https://169.254.169.254/latest/meta-data/iam/security-credentials/",
    "https://10.0.0.1",
    "https://172.16.0.1",
    "https://192.168.1.1",
    # Credentials in the URL (userinfo).
    "https://user:pass@api.execute-api.us-east-2.amazonaws.com",
    "https://user@api.execute-api.us-east-2.amazonaws.com",
    "https://api.execute-api.us-east-2.amazonaws.com@evil.test",
    # Empty / missing / non-string.
    "",
    "   ",
    "not a url",
    None,
    42,
]

GUARDED_API_URLS = [
    "https://execute-api.us-east-2.amazonaws.com",
    "https://api.execute-api.us-east-2.amazonaws.com",
    "https://abc123.execute-api.us-east-2.amazonaws.com",
    "https://api.execute-api.us-east-2.amazonaws.com/tmf-api/event/v4",
    "  https://api.execute-api.us-east-2.amazonaws.com  ",
]


@pytest.mark.parametrize("url", UNGUARDED_API_URLS)
def test_walking_skeleton_demo__security__url_guard_refuses_unguarded_api_base(
    url: Any,
) -> None:
    """V-1: an unguarded API base URL is refused with DemoBlocked (exit-2 class)."""
    with pytest.raises(DEMO.DemoBlocked):
        DEMO._guarded_api_url(url)


@pytest.mark.parametrize("url", GUARDED_API_URLS)
def test_walking_skeleton_demo__security__url_guard_accepts_guarded_us_east_2_api_base(
    url: str,
) -> None:
    """V-1: only https execute-api us-east-2 hosts (no userinfo) are accepted."""
    assert DEMO._guarded_api_url(url) == url.strip()


def test_walking_skeleton_demo__security__url_guard_detector_is_not_vacuous() -> None:
    """A planted valid host proves the guard accepts rather than refuses everything."""
    assert DEMO._guarded_api_url("https://abc.execute-api.us-east-2.amazonaws.com") == (
        "https://abc.execute-api.us-east-2.amazonaws.com"
    )
    with pytest.raises(DEMO.DemoBlocked):
        DEMO._guarded_api_url(
            "https://abc.execute-api.us-east-2.amazonaws.com.evil.test"
        )


ALLOW_URL_ACCEPTED = [
    "https://localhost",
    "https://localhost:8443",
    "https://127.0.0.1",
    "https://127.0.0.1:8443",
    "https://127.0.0.1:8443/tmf-api/event/v4",
    "https://[::1]",
    "https://[::1]:8443",
]

ALLOW_URL_REFUSED = [
    # http is still refused even on loopback.
    "http://127.0.0.1",
    "http://localhost:8443",
    "http://[::1]",
    # userinfo is still refused even on loopback.
    "https://user:pass@localhost",
    "https://user@127.0.0.1",
    "https://user:pass@[::1]",
    # Every non-loopback host is refused under --allow-url (ADV-1 m-5307).
    "https://api.execute-api.us-east-2.amazonaws.com",
    "https://abc.execute-api.us-east-2.amazonaws.com",
    "https://localhost.evil.test",
    "https://127.0.0.1.evil.test",
    "https://evil.test",
    "https://169.254.169.254",
    "https://10.0.0.1",
    "",
    None,
]


@pytest.mark.parametrize("url", ALLOW_URL_ACCEPTED)
def test_walking_skeleton_demo__security__allow_url_accepts_only_loopback_https(
    url: str,
) -> None:
    """ADV-1 (m-5307): --allow-url accepts only loopback hosts over https without userinfo."""
    assert DEMO._guarded_api_url(url, allow_url=True) == url.strip()


@pytest.mark.parametrize("url", ALLOW_URL_REFUSED)
def test_walking_skeleton_demo__security__allow_url_refuses_http_userinfo_and_non_loopback(
    url: Any,
) -> None:
    """ADV-1 (m-5307): --allow-url still refuses http, userinfo and every non-loopback host."""
    with pytest.raises(DEMO.DemoBlocked):
        DEMO._guarded_api_url(url, allow_url=True)


def test_walking_skeleton_demo__security__allow_url_override_does_not_widen_to_execute_api() -> (
    None
):
    """The narrowed override never accepts the execute-api host (it is not loopback)."""
    with pytest.raises(DEMO.DemoBlocked) as excinfo:
        DEMO._guarded_api_url(
            "https://api.execute-api.us-east-2.amazonaws.com", allow_url=True
        )
    assert "loopback" in str(excinfo.value)
    assert "api.execute-api.us-east-2.amazonaws.com" in str(excinfo.value)


LINK_URL_ACCEPTED = [
    "https://studio.galaxy.example.com",
    "https://portal.galaxy.example.com/projects/proj-1/status",
    "http://127.0.0.1:5174/operations/dead-letter?messageId=seeded-msg-1",
    "http://localhost:5173",
]

LINK_URL_REFUSED = [
    "javascript:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "ftp://studio.galaxy.example.com",
    "https://user:pass@studio.galaxy.example.com",
    "https://user@studio.galaxy.example.com",
    "https:///nohost",
    "",
    None,
]


@pytest.mark.parametrize("url", LINK_URL_REFUSED)
def test_walking_skeleton_demo__security__link_url_guard_refuses_non_http_and_userinfo(
    url: Any,
) -> None:
    """Printed links accept only http(s) without userinfo and with a host."""
    with pytest.raises(DEMO.DemoBlocked):
        DEMO._guarded_link_url(url)


@pytest.mark.parametrize("url", LINK_URL_ACCEPTED)
def test_walking_skeleton_demo__security__link_url_guard_accepts_dev_studio_loopback(
    url: str,
) -> None:
    assert DEMO._guarded_link_url(url) == url.strip()


def test_walking_skeleton_demo__security__every_config_api_base_is_guarded_at_load() -> (
    None
):
    """V-1: an unguarded output URL in any stack makes ``load_config`` exit-2 class."""
    stack_keys = [
        ("Galaxy-dev-IntegrationHub", "ApiUrl", "https://evil.example.com"),
        (
            "Galaxy-dev-EventHub",
            "EventHubApiUrl",
            "http://eh.execute-api.us-east-2.amazonaws.com",
        ),
        (
            "Galaxy-dev-ProductCatalog",
            "ApiEndpoint",
            "https://pc.execute-api.us-west-2.amazonaws.com",
        ),
        (
            "Galaxy-dev-ServiceCatalog",
            "ApiEndpoint",
            "https://sc.execute-api.us-east-2.amazonaws.com.attacker.test",
        ),
        (
            "Galaxy-dev-ProductOrdering",
            "ApiEndpoint",
            "https://user:pass@po.execute-api.us-east-2.amazonaws.com",
        ),
        ("Galaxy-dev-ServiceOrdering", "ApiEndpoint", "https://127.0.0.1"),
        ("Galaxy-dev-Orchestration", "ApiEndpoint", "https://169.254.169.254"),
        (
            "Galaxy-dev-ProjectManagement",
            "ApiEndpoint",
            "http://pm.execute-api.us-east-2.amazonaws.com",
        ),
        ("Galaxy-dev-CosmosSimulator", "ApiEndpoint", "https://cosmos.example.com"),
        (
            "Galaxy-dev-OsoSimulator",
            "ApiEndpoint",
            "http://oso.execute-api.us-east-2.amazonaws.com",
        ),
        (
            "Galaxy-dev-CpqSimulator",
            "ApiEndpoint",
            "https://cpq.execute-api.us-west-2.amazonaws.com",
        ),
    ]
    for stack, key, bad_url in stack_keys:
        outputs = _outputs()
        outputs[stack][key] = bad_url
        with pytest.raises(DEMO.DemoBlocked):
            DEMO.load_config(outputs)

    # The link URLs are guarded too (userinfo refused).
    outputs = _outputs()
    outputs["Galaxy-dev-WebHosting"]["StudioUrl"] = (
        "https://user:pass@studio.galaxy.example.com"
    )
    with pytest.raises(DEMO.DemoBlocked):
        DEMO.load_config(outputs)

    # The guarded fixture loads, and every API base is an https execute-api host.
    cfg = DEMO.load_config(_outputs())
    for field in (
        "integration_hub_url",
        "integration_hub_management_url",
        "event_hub_url",
        "product_catalog_url",
        "service_catalog_url",
        "product_ordering_url",
        "service_ordering_url",
        "orchestration_url",
        "project_management_url",
        "product_ordering_api_url",
        "cosmos_sim_url",
        "oso_sim_url",
        "cpq_sim_url",
    ):
        value = getattr(cfg, field)
        assert value.startswith("https://"), f"{field} is not https: {value}"
        host = value.split("://", 1)[1].split("/", 1)[0]
        assert "@" not in host, f"{field} carries userinfo: {value}"
        assert host == GUARDED_HOST or host.endswith("." + GUARDED_HOST), (
            f"{field} is not an execute-api us-east-2 host: {value}"
        )
        assert "us-west-2" not in value and "us-east-1" not in value


def test_walking_skeleton_demo__security__dry_run_cli_makes_no_network_call(
    tmp_path: Path,
) -> None:
    """V-1: ``--dry-run`` exits 0 and calls neither the HTTP nor the AWS seam."""
    outputs = tmp_path / "outputs.json"
    outputs.write_text(json.dumps(_outputs()), encoding="utf-8")

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("--dry-run made a network/AWS call")

    class BlockingAws:
        def __getattr__(self, name: str) -> Any:
            return forbidden

    stdout = io.StringIO()
    stderr = io.StringIO()
    runtime = DEMO.Runtime(http=forbidden, aws=BlockingAws())
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = DEMO.main(
            ["--outputs", str(outputs), "--dry-run", "--run-id", "demo1"],
            runtime=runtime,
        )
    assert code == 0
    document = json.loads(stdout.getvalue())
    assert document["dryRun"] is True


# ===========================================================================
# V-5 / ADV-3 — secret redaction, describe-only callback-hmac, api-key mirror
# ===========================================================================


class _FakeAws:
    """Minimal Runtime.aws seam recording every call (no real AWS)."""

    def __init__(self) -> None:
        self.secret_values = {
            ADMIN_PASSWORD_SECRET: SENTINEL_ADMIN_PASSWORD,
            PM_PASSWORD_SECRET: SENTINEL_PM_PASSWORD,
            "galaxy/dev/cosmos-simulator/api-key": SENTINEL_COSMOS_API_KEY,
            "galaxy/dev/oso-simulator/api-key": SENTINEL_OSO_API_KEY,
            f"{REGISTRY_PREFIX}/cosmos/callback-hmac": SENTINEL_CALLBACK_HMAC_COSMOS,
            f"{REGISTRY_PREFIX}/oso/callback-hmac": SENTINEL_CALLBACK_HMAC_OSO,
        }
        self.describe_calls: list[str] = []
        self.get_calls: list[str] = []
        self.create_calls: list[tuple[str, str]] = []
        self.sign_in_calls: list[tuple[str, str, str]] = []
        self.update_calls: list[dict[str, Any]] = []
        self.sent: list[str] = []

    @staticmethod
    def _arn(name: str) -> str:
        return f"arn:aws:secretsmanager:us-east-2:123456789012:secret:{name}-AbCdEf"

    def describe_secret(self, name: str) -> dict[str, Any] | None:
        self.describe_calls.append(name)
        if name in self.secret_values:
            return {"Arn": self._arn(name), "Name": name}
        return None

    def get_secret_value(self, name: str) -> str | None:
        self.get_calls.append(name)
        return self.secret_values.get(name)

    def create_secret(self, name: str, value: str) -> dict[str, Any]:
        self.create_calls.append((name, value))
        self.secret_values[name] = value
        return {"Arn": self._arn(name), "Name": name}

    def sign_in(self, username: str, password: str, client_id: str) -> dict[str, Any]:
        self.sign_in_calls.append((username, password, client_id))
        token = (
            SENTINEL_ADMIN_TOKEN if username == "galaxy-admin" else SENTINEL_PM_TOKEN
        )
        return {"AccessToken": token}

    def update_item(
        self, table: str, key: dict[str, Any], expression: str, values: dict[str, Any]
    ) -> dict[str, Any]:
        self.update_calls.append(
            {"table": table, "key": key, "expression": expression, "values": values}
        )
        return {}

    def send_message(self, queue_url: str, message_body: str) -> dict[str, Any]:
        self.sent.append(message_body)
        return {"MessageId": "seeded-msg-1"}

    def get_queue_url(self, queue_name: str) -> str:
        return f"https://sqs.us-east-2.amazonaws.com/123456789012/{queue_name}"


def _failing_http(*args: Any, **kwargs: Any) -> tuple[int, dict[str, str], bytes]:
    body = json.dumps(
        {
            "code": "500",
            "reason": "InternalError",
            "message": "boom",
            "apiKey": SENTINEL_COSMOS_API_KEY,
            "password": SENTINEL_ADMIN_PASSWORD,
        }
    ).encode("utf-8")
    return 500, {"content-type": "application/json"}, body


def test_walking_skeleton_demo__security__no_sentinel_secret_in_stdout_stderr_or_message() -> (
    None
):
    """V-5: sentinel secrets never appear in captured output or a raised message."""
    aws = _FakeAws()
    cfg = DEMO.load_config(_outputs())
    runtime = DEMO.Runtime(http=_failing_http, aws=aws)
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = DEMO.main(
            ["--run-id", "demo1", "--timeout", "480"], runtime=runtime, config=cfg
        )
    assert code in (1, 2)
    captured = stdout.getvalue() + "\n" + stderr.getvalue()
    for sentinel in ALL_SENTINELS:
        assert sentinel not in captured, f"secret sentinel leaked: {sentinel[:24]}"
    # No Authorization header, token or Idempotency-Key value is printed.
    assert "Bearer " not in captured
    assert "Authorization" not in captured
    assert "Idempotency-Key" not in captured
    assert "X-Correlation-Id" not in captured
    assert "InternalError" in captured  # the TMF reason is rendered


def test_walking_skeleton_demo__security__safe_body_returns_only_tmf_fields_or_key_names() -> (
    None
):
    """V-5: ``_safe_body`` echoes only TMF code/reason/message or sorted key names."""
    safe = DEMO._safe_body

    tmf = {
        "code": "400",
        "reason": "InvalidInput",
        "message": "bad input",
        "token": SENTINEL_ADMIN_TOKEN,
        "apiKey": SENTINEL_COSMOS_API_KEY,
    }
    rendered = safe(tmf)
    assert rendered == "code=400; reason=InvalidInput; message=bad input"
    assert SENTINEL_ADMIN_TOKEN not in rendered
    assert SENTINEL_COSMOS_API_KEY not in rendered

    keys_only = {
        "accessToken": SENTINEL_ADMIN_TOKEN,
        "password": SENTINEL_ADMIN_PASSWORD,
    }
    assert safe(keys_only) == "keys=accessToken,password"
    assert SENTINEL_ADMIN_TOKEN not in safe(keys_only)

    assert safe(b'{"code": "404", "reason": "NotFound"}') == "code=404; reason=NotFound"
    assert (
        safe('{"secret": "SENTINEL-value", "token": "SENTINEL-token"}')
        == "keys=secret,token"
    )
    assert safe("not json") == "non-JSON body"
    assert safe(b"\xff\xfe") == "non-JSON body"
    assert safe([1, 2]) == "list(len=2)"
    assert safe(None) == "empty"
    assert safe(7) == "<int>"
    assert SENTINEL_ADMIN_PASSWORD not in safe({"password": SENTINEL_ADMIN_PASSWORD})


def test_walking_skeleton_demo__security__api_key_mirror_prints_names_never_the_value() -> (
    None
):
    """V-5: the api-key mirror prints the two secret NAMES and never the value."""
    aws = _FakeAws()
    runtime = DEMO.Runtime(aws=aws)
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        arn = DEMO._ensure_api_key_arn(runtime, "cosmos")
    captured = stdout.getvalue()
    assert arn.startswith(
        "arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy/dev/integration-hub/registry/cosmos/api-key"
    )
    assert SENTINEL_COSMOS_API_KEY not in captured
    assert "galaxy/dev/cosmos-simulator/api-key" in captured
    assert f"{REGISTRY_PREFIX}/cosmos/api-key" in captured
    # The mirror read the simulator secret and created the registry-namespace one.
    assert "galaxy/dev/cosmos-simulator/api-key" in aws.get_calls
    assert [name for name, _ in aws.create_calls] == [
        f"{REGISTRY_PREFIX}/cosmos/api-key"
    ]
    assert aws.create_calls[0][1] == SENTINEL_COSMOS_API_KEY


def test_walking_skeleton_demo__security__callback_hmac_is_described_only() -> None:
    """ADV-3 (m-5309): callback-hmac is described only, never read with get_secret_value."""
    aws = _FakeAws()
    runtime = DEMO.Runtime(aws=aws)
    stdout = io.StringIO()
    with contextlib.redirect_stdout(stdout):
        arn = DEMO._ensure_callback_hmac_arn(runtime, "cosmos")
    assert arn.endswith(f"{REGISTRY_PREFIX}/cosmos/callback-hmac-AbCdEf")
    assert f"{REGISTRY_PREFIX}/cosmos/callback-hmac" in aws.describe_calls
    assert f"{REGISTRY_PREFIX}/cosmos/callback-hmac" not in aws.get_calls
    assert aws.create_calls == []
    assert SENTINEL_CALLBACK_HMAC_COSMOS not in stdout.getvalue()
    assert "adopted (described only)" in stdout.getvalue()


def test_walking_skeleton_demo__security__callback_hmac_source_never_reads_the_secret() -> (
    None
):
    """ADV-3 source assertion: ``_ensure_callback_hmac_arn`` never calls ``get_secret_value``."""
    import ast

    source = SCRIPT_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)

    functions = {
        node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)
    }
    assert "_ensure_callback_hmac_arn" in functions
    callback_fn = functions["_ensure_callback_hmac_arn"]

    def called_names(fn: ast.AST) -> list[str]:
        names: list[str] = []
        for node in ast.walk(fn):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    names.append(node.func.id)
                elif isinstance(node.func, ast.Attribute):
                    names.append(node.func.attr)
        return names

    callback_calls = called_names(callback_fn)
    # The helper delegates to the describe-only helper; never reads or creates.
    assert "_describe_secret_arn" in callback_calls
    assert "get_secret_value" not in callback_calls
    assert "create_secret" not in callback_calls
    describe_calls = called_names(functions["_describe_secret_arn"])
    assert "describe_secret" in describe_calls
    assert "get_secret_value" not in describe_calls

    # No get_secret_value call anywhere in the script is passed the callback-hmac name.
    secret_read_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get_secret_value"
    ]
    assert secret_read_calls, (
        "the script reads the identity passwords with get_secret_value"
    )
    for call in secret_read_calls:
        arguments = [ast.unparse(argument) for argument in call.args]
        assert not any("callback-hmac" in argument for argument in arguments), (
            f"callback-hmac read via get_secret_value: {arguments}"
        )
    # The literal callback-hmac leaf appears only in the describe-only helper and the
    # registry-name builder default usage, never in a get_secret_value call.
    assert 'f"{REGISTRY_SECRET_PREFIX}/{sys_id}/{leaf}"' in source
    assert source.count('"callback-hmac"') >= 2


# ===========================================================================
# V-6 — the seeded DLQ body carries no secret-shaped value
# ===========================================================================


def _seeded_body() -> dict[str, Any]:
    return DEMO._seeded_event_body(
        order_id="po-main-1",
        item_id="job-main-site-c-cosmos-activate",
        fallout_task_id="task-po-main-1",
        event_id="7c1e2d3f-4a5b-4c6d-8e9f-0a1b2c3d4e5f",
        correlation_id="corr-seed-1",
        timestamp="2027-01-01T12:00:00Z",
    )


def _walk_secret_shaped(node: Any, path: str = "$") -> list[str]:
    hits: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if SECRET_SHAPE_RE.search(str(key)):
                hits.append(f"{path}.{key}: key is secret-shaped")
            hits.extend(_walk_secret_shaped(value, f"{path}.{key}"))
    elif isinstance(node, list):
        for index, item in enumerate(node):
            hits.extend(_walk_secret_shaped(item, f"{path}[{index}]"))
    elif isinstance(node, str) and SECRET_SHAPE_RE.search(node):
        hits.append(f"{path}: {node[:60]!r}")
    return hits


def test_walking_skeleton_demo__security__seeded_dlq_body_carries_no_secret_shaped_value() -> (
    None
):
    """V-6: the seeded EventBridge/CloudEvents body carries ids and states only."""
    seeded = _seeded_body()
    assert _walk_secret_shaped(seeded) == []
    blob = json.dumps(seeded)
    assert "AKIA" not in blob
    for sentinel in ALL_SENTINELS:
        assert sentinel not in blob
    # No Secrets Manager ARN (a reference the script never puts in an event) and no
    # value-like token shape (a 40-character base64-alphabet run).
    assert re.search(r"arn:aws:", blob) is None
    assert re.search(r"[A-Za-z0-9/+=]{40}", blob) is None
    assert seeded["detail"]["type"] == "galaxy.orchestration.PlanItemFalloutEvent"

    # The delivered payload guard accepts the seeded body (deep scan) ...
    from galaxy_common.secrets import SecretLeakError, assert_no_secrets

    assert_no_secrets(seeded)
    # ... and rejects planted secret-shaped values (proves the guard is not vacuous).
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"note": "pass" + "word=" + SENTINEL_ADMIN_PASSWORD})
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"detail": {"note": "api_" + "key=abcdef123456"}})
    with pytest.raises(SecretLeakError):
        assert_no_secrets({"note": "Bearer " + "abcdefghijklmnopqrstuvwxyz"})


def test_walking_skeleton_demo__security__seeded_body_builder_used_by_the_script_is_the_same() -> (
    None
):
    """The script builds the seeded body through ``_seeded_event_body`` (no second copy)."""
    source = SCRIPT_PATH.read_text(encoding="utf-8")
    assert (
        'SEEDED_EVENT_DETAIL_TYPE = "galaxy.orchestration.PlanItemFalloutEvent"'
        in source
    )
    assert "_seeded_event_body(" in source
    assert source.count("def _seeded_event_body(") == 1
    assert "galaxy-eventhub-walking-skeleton-demo-dlq" in source
    assert 'HUB_LISTENER_CALLBACK = "sqs:walking-skeleton-demo"' in source
    assert 'HUB_LISTENER_QUERY = "component=orchestration"' in source


# ===========================================================================
# V-7 / V-9 — Studio source assertions (dead-letter view, proxy, queries)
# ===========================================================================


NEW_DEAD_LETTER_FILES = (
    STUDIO_OPS / "DeadLetterScreen.tsx",
    STUDIO_OPS / "deadLetterQueries.ts",
    STUDIO_OPS / "deadLetterFormat.ts",
)


def _strip_ts_comments(text: str) -> str:
    """Drop block and whole-line comments (so source guards do not match prose)."""
    without_blocks = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    return "\n".join(
        line
        for line in without_blocks.splitlines()
        if not line.lstrip().startswith("//")
    )


def _studio_sources() -> list[Path]:
    files: list[Path] = []
    for path in STUDIO_SRC.rglob("*"):
        if path.is_file() and path.suffix in (".ts", ".tsx"):
            files.append(path)
    return files


def _non_test_sources() -> list[Path]:
    return [path for path in _studio_sources() if "test" not in path.parts]


def test_walking_skeleton_demo__security__studio_has_no_dangerous_html_assignment() -> (
    None
):
    """V-7/T3: no ``dangerouslySetInnerHTML`` assignment anywhere in the Studio source."""
    detector = re.compile(r"dangerouslySetInnerHTML\s*[:=]")
    # Planted sample: the detector fires on a real JSX assignment.
    assert (
        detector.search("<div dangerouslySetInnerHTML={{ __html: x }} />") is not None
    )
    # A comment mention ("no dangerouslySetInnerHTML") is not an assignment.
    assert detector.search("// no dangerouslySetInnerHTML") is None
    offenders = [
        str(path.relative_to(ROOT))
        for path in _non_test_sources()
        if detector.search(path.read_text(encoding="utf-8")) is not None
    ]
    assert offenders == [], f"dangerouslySetInnerHTML found in: {offenders}"
    for path in NEW_DEAD_LETTER_FILES:
        assert path.is_file(), f"missing delivered file {path}"


def test_walking_skeleton_demo__security__dead_letter_modules_write_no_browser_storage() -> (
    None
):
    """V-7/I4: the dead-letter modules write nothing to localStorage/sessionStorage."""
    detector = re.compile(r"\b(?:localStorage|sessionStorage)\b")
    assert detector.search("local" + "Storage.setItem('t', x)") is not None
    for path in NEW_DEAD_LETTER_FILES:
        content = path.read_text(encoding="utf-8")
        assert detector.search(content) is None, f"browser storage in {path.name}"
    # The new modules also add no cookie/document.cookie write.
    for path in NEW_DEAD_LETTER_FILES:
        assert "document.cookie" not in path.read_text(encoding="utf-8")


def test_walking_skeleton_demo__security__dead_letter_modules_use_only_the_generated_client() -> (
    None
):
    """V-7/V-9: no hand-written fetch, no hand-built dead-letter URL, only the generated client."""
    fetch_call = re.compile(r"\bfetch\s*\(")
    assert fetch_call.search("await " + "fetch" + "(url)") is not None
    assert (
        fetch_call.search(
            "const query = useQuery({ queryFn: async () => client.GET('/deadLetter') })"
        )
        is None
    )
    for path in NEW_DEAD_LETTER_FILES:
        content = path.read_text(encoding="utf-8")
        assert fetch_call.search(content) is None, f"hand-written fetch in {path.name}"

    queries = (STUDIO_OPS / "deadLetterQueries.ts").read_text(encoding="utf-8")
    # Reads go through the generated client operations with params only.
    assert "client.GET('/deadLetter'" in queries
    assert "client.GET('/deadLetter/{id}'" in queries
    assert (
        "createEventHubClient" not in queries
    )  # built by the client factory, not the hooks
    assert "client.POST('/deadLetter/{id}/redrive'" in queries
    # messageId reaches the API only as params.path.id — never interpolated into a URL.
    assert "params: { path: { id: messageId } }" in queries
    assert "params: { path: { id: variables.messageId } }" in queries or (
        "params: { path: { id: messageId } }" in queries
    )
    code = _strip_ts_comments(queries)
    assert "${messageId}" not in code
    assert "encodeURIComponent(messageId)" not in code
    assert re.search(r"`[^`]*deadLetter", code) is None, (
        "template-literal URL in deadLetterQueries.ts"
    )
    # The redrive carries the Idempotency-Key header and no body.
    assert "Idempotency-Key" in queries
    redrive_section = queries.split("useRedriveDeadLetter")[-1]
    assert "body:" not in redrive_section, "redrive must send no body"
    assert "requestBody" not in redrive_section

    screen_raw = (STUDIO_OPS / "DeadLetterScreen.tsx").read_text(encoding="utf-8")
    screen = _strip_ts_comments(screen_raw)
    # The screen passes the trimmed search id to the hooks only; it never builds a URL.
    assert "useDeadLetterDetail(messageId, configured)" in screen_raw
    assert "/tmf-api/event" not in screen
    assert "client.GET" not in screen and "client.POST" not in screen
    assert re.search(r"\bfetch\s*\(", screen) is None
    assert "dead-letter-detail-body" in screen_raw
    assert "deadLetterBodyText(" in screen_raw
    assert "dangerouslySetInnerHTML" not in screen.replace(
        "no `dangerouslySetInnerHTML`", ""
    ).replace("never\n *   `dangerouslySetInnerHTML`", "").replace(
        "no dangerouslySetInnerHTML", ""
    )


def test_walking_skeleton_demo__security__dead_letter_modules_log_nothing() -> None:
    """V-9: no console logging (and no Authorization/token logging) in the new modules."""
    console_call = re.compile(r"\bconsole\s*\.")
    assert console_call.search("console" + ".log(token)") is not None
    for path in NEW_DEAD_LETTER_FILES:
        assert console_call.search(path.read_text(encoding="utf-8")) is None, (
            f"console call in {path.name}"
        )
    # No console call anywhere in the non-test Studio source (headers/tokens are never logged).
    offenders = [
        str(path.relative_to(ROOT))
        for path in _non_test_sources()
        if console_call.search(path.read_text(encoding="utf-8")) is not None
    ]
    assert offenders == [], f"console logging in Studio source: {offenders}"


def test_walking_skeleton_demo__security__studio_reads_no_secret_shaped_env() -> None:
    """V-7/I3: no VITE_*KEY* env anywhere in Studio source; the proxy env is absent from src."""
    key_env = re.compile(r"VITE_[A-Z0-9_]*KEY")
    assert key_env.search("VITE_EVENT_HUB_API" + "_KEY") is not None
    proxy_env = "GALAXY_EVENT_HUB_PROXY_TARGET"
    for path in _non_test_sources():
        content = path.read_text(encoding="utf-8")
        assert key_env.search(content) is None, (
            f"secret-shaped VITE_*KEY* env in {path.relative_to(ROOT)}"
        )
        assert proxy_env not in content, (
            f"GALAXY_EVENT_HUB_PROXY_TARGET under apps/studio/src ({path.relative_to(ROOT)})"
        )
    # The only allowed VITE_ env in the new modules is the non-secret event-hub address
    # (read in lib/auth/config.ts), never in the dead-letter modules themselves.
    for path in NEW_DEAD_LETTER_FILES:
        content = path.read_text(encoding="utf-8")
        assert (
            "VITE_EVENT_HUB_API_BASE_URL" not in content
            or path.name == "DeadLetterScreen.tsx"
        )
        assert "import.meta.env" not in content
    assert "VITE_EVENT_HUB_API_BASE_URL" in (
        STUDIO_SRC / "lib" / "auth" / "config.ts"
    ).read_text(encoding="utf-8")


def test_walking_skeleton_demo__security__fallback_poll_is_30_seconds_and_never_faster() -> (
    None
):
    """V-7/D1: ``FALLBACK_POLL_MS`` is 30 000 and the dead-letter hooks use it."""
    cache = UI_KIT_CACHE.read_text(encoding="utf-8")
    match = re.search(r"export const FALLBACK_POLL_MS\s*=\s*(\d[\d_]*)\s*;", cache)
    assert match is not None, "FALLBACK_POLL_MS not defined in ui-kit live/cache.ts"
    value = int(match.group(1).replace("_", ""))
    assert value == 30_000
    assert value >= 30_000

    queries = (STUDIO_OPS / "deadLetterQueries.ts").read_text(encoding="utf-8")
    assert "import { FALLBACK_POLL_MS } from '@galaxy/ui-kit'" in queries
    assert queries.count("refetchInterval: FALLBACK_POLL_MS") == 2  # list + detail
    # No hard-coded interval in the dead-letter hooks.
    hard_coded = re.findall(r"refetchInterval:\s*(\d[\d_]*)", queries)
    assert hard_coded == [], (
        f"hard-coded refetchInterval in deadLetterQueries.ts: {hard_coded}"
    )
    # No live subscription / websocket in the dead-letter view.
    for path in NEW_DEAD_LETTER_FILES:
        content = path.read_text(encoding="utf-8")
        assert "subscribe" not in content.lower()
        assert "WebSocket" not in content
        assert "AppSync" not in content


def test_walking_skeleton_demo__security__role_gate_is_fail_closed_for_event_operator_and_admin() -> (
    None
):
    """V-7/S4: the dead-letter view is wrapped in a RoleGate over EVENT_OPERATOR_ROLES."""
    roles = (STUDIO_SRC / "lib" / "roles.ts").read_text(encoding="utf-8")
    assert "eventOperator" in roles
    assert re.search(
        r"EVENT_OPERATOR_ROLES\s*=\s*\[[^\]]*ROLES\.eventOperator[^\]]*ROLES\.admin",
        roles,
    ) or (
        "EVENT_OPERATOR_ROLES" in roles
        and "eventOperator" in roles
        and "admin" in roles
    )
    screen = (STUDIO_OPS / "DeadLetterScreen.tsx").read_text(encoding="utf-8")
    assert "<RoleGate roles={EVENT_OPERATOR_ROLES}>" in screen
    assert "export function DeadLetterScreen" in screen
    gate = (STUDIO_SRC / "components" / "RoleGate.tsx").read_text(encoding="utf-8")
    # The gate does not mount children on a miss (fail closed, zero reads).
    assert "return null" in gate or "AccessRefused" in gate
    # The event-hub client is null when the address is empty: a null client issues no request.
    clients = (STUDIO_SRC / "lib" / "api" / "clients.tsx").read_text(encoding="utf-8")
    assert "eventHubApiBaseUrl" in clients
    assert "'/tmf-api/event/v4'" in clients
    queries = (STUDIO_OPS / "deadLetterQueries.ts").read_text(encoding="utf-8")
    assert "enabled: Boolean(enabled) && client !== null" in queries
    assert "if (!client) throw new Error" in queries
    # The not-configured notice text is the pinned one and renders no list.
    assert (
        "The dead-letter view is not configured — set VITE_EVENT_HUB_API_BASE_URL for this app."
        in screen
    )
    assert 'data-testid="dead-letter-not-configured"' in screen


def test_walking_skeleton_demo__security__vite_proxy_is_dev_only_loopback_and_target_guarded() -> (
    None
):
    """V-7/S8/V-9: the dev proxy reads a non-VITE env, binds loopback, guards its target."""
    proxy = VITE_PROXY.read_text(encoding="utf-8")
    config = VITE_CONFIG.read_text(encoding="utf-8")

    # The proxy target env is non-VITE and read with process.env only in the config/proxy.
    assert "GALAXY_EVENT_HUB_PROXY_TARGET" in proxy
    assert "process.env[EVENT_HUB_PROXY_TARGET_ENV]" in config
    # Neither module reads the target through Vite's import.meta.env (no bundling).
    assert "import.meta.env." not in config
    assert "import.meta.env." not in proxy

    # Guard: https only, no userinfo, no path/query/hash, execute-api us-east-2 host.
    assert "parsed.protocol !== 'https:'" in proxy
    assert "parsed.username !== ''" in proxy and "parsed.password !== ''" in proxy
    assert "parsed.pathname !== '/'" in proxy
    assert "parsed.search !== ''" in proxy
    assert "parsed.hash !== ''" in proxy
    assert "execute-api\\.us-east-2\\.amazonaws\\.com" in proxy
    assert "return null" in proxy  # unset/blank -> no proxy
    assert "throw new Error" in proxy  # invalid target fails fast, no fallback

    # The config sets loopback host, strict port, secure TLS and no rewrite/configure/logging.
    assert "host: '127.0.0.1'" in config
    assert "port: 5174" in config
    assert "strictPort: true" in config
    assert "secure: true" in config
    assert "changeOrigin: true" in config
    assert "rewrite" not in config
    assert "configure" not in config
    assert "console." not in config
    assert "console." not in proxy
    assert "proxy:" in config

    # The proxy guard unit tests pin the cases (the Studio component suite owns them).
    proxy_test = (STUDIO_TEST / "deadLetterProxy.test.ts").read_text(encoding="utf-8")
    for needle in (
        "non-https scheme",
        "lookalike",
        "userinfo",
        "path, query or hash",
        "blank",
    ):
        assert needle.lower() in proxy_test.lower(), (
            f"proxy guard test case missing: {needle}"
        )
    # The Studio security suite asserts the same source rules over the dead-letter modules.
    studio_security = (STUDIO_TEST / "orderOperationsSecurity.test.tsx").read_text(
        encoding="utf-8"
    )
    assert "NO_DANGEROUS_HTML_FILES" in studio_security
    assert "DeadLetterScreen.tsx" in studio_security
    assert "deadLetterQueries.ts" in studio_security
    assert "deadLetterFormat.ts" in studio_security
    assert "FALLBACK_POLL_MS" in studio_security


def test_walking_skeleton_demo__security__event_hub_redrive_requires_idempotency_key() -> (
    None
):
    """V-7/T5: the delivered redrive handler requires Idempotency-Key and sends no body."""
    handler = (
        ROOT / "services" / "event-hub" / "src" / "event_hub" / "dead_letters.py"
    ).read_text(encoding="utf-8")
    assert 'request.headers.get("idempotency-key")' in handler
    assert 'reason="MissingIdempotencyKey"' in handler
    # Redrive is idempotent via the gateway and audited.
    assert "event_redrive_audit" in handler
    assert "IdempotencySpec" in handler
    # Redrive does not accept a body: the handler reads no request body payload.
    assert "request.body" not in handler


# ===========================================================================
# bind-plan-items-to-their-site — corrected plan check is read-only, site-only
# ===========================================================================

#: The retired plan attribute the corrected plan check must not assert (built
#: by concatenation so the corrected test files carry no occurrence of it).
_RETIRED_PLAN_FIELD = "processFlow" + "Specification"

#: The delivered plan-item state vocabulary (the 11 states of
#: ``orchestration.domain.ITEM_STATES``).
_PLAN_ITEM_STATE_VOCABULARY = {
    "pending",
    "running",
    "waiting",
    "completed",
    "failed",
    "fallout",
    "skipped",
    "compensating",
    "compensated",
    "cancelled",
    "rolled_over",
}

_PLAN_CHECK_START = "plan = _read_plan(rt, cfg, admin, plan_id)"
_PLAN_CHECK_END = "failing_job = _job_at("


def _plan_check_segment() -> str:
    """The Act 3 plan-check block of the delivered script (source text)."""
    source = inspect.getsource(DEMO.act3_main_order)
    start = source.index(_PLAN_CHECK_START)
    end = source.index(_PLAN_CHECK_END, start)
    return source[start:end]


def test_walking_skeleton_demo__security__plan_check_is_read_only_on_the_existing_plan_read() -> (
    None
):
    """The corrected plan check reads only the existing plan read's embedded
    ``job[]`` (``_read_plan`` → ``_plan_jobs(plan)``): no new API call (no
    ``/job`` collection call), no direct DSQL, and it asserts nothing about the
    retired plan attribute. Its vocabulary is the delivered 11-state item
    vocabulary."""
    segment = _plan_check_segment()
    assert "_read_plan(rt, cfg, admin, plan_id)" in segment
    assert "_plan_jobs(plan)" in segment
    assert "_api_call(" not in segment, "the plan check added an API call"
    assert "/job" not in segment
    assert _RETIRED_PLAN_FIELD not in segment
    assert "dsql" not in segment.lower()
    assert "psycopg" not in segment.lower()

    # The added assertions are on the same embedded job[] already fetched.
    assert "orchestration plan active" in segment
    assert "plan item count 12" in segment
    assert "plan decomposition per site" in segment
    assert "plan jobs carry patternId and patternVersion 1" in segment
    assert "plan job states in the item-state vocabulary" in segment
    assert set(DEMO.PLAN_ITEM_STATE_VOCABULARY) == _PLAN_ITEM_STATE_VOCABULARY

    source = inspect.getsource(DEMO.act3_main_order)
    assert _RETIRED_PLAN_FIELD not in source
    assert '"/job' not in source and "/job?" not in source and "/job/" not in source


def test_walking_skeleton_demo__security__plan_check_adds_no_credential_or_host() -> (
    None
):
    """The plan check adds no credential read and no host: no
    ``get_secret_value``/``create_secret``, no literal ``http(s)://`` host, no
    secret/token handling beyond the existing injected ``admin`` token."""
    segment = _plan_check_segment()
    assert "get_secret_value" not in segment
    assert "create_secret" not in segment
    assert "describe_secret" not in segment
    assert "secret" not in segment.lower()
    assert "password" not in segment.lower()
    assert "http://" not in segment and "https://" not in segment
    assert "urlopen" not in segment and "requests." not in segment
    assert "url=" not in segment and "host=" not in segment


def test_walking_skeleton_demo__security__plan_view_carries_sites_but_no_secret_shaped_value() -> (
    None
):
    """The plan view carries the sites; the compact summary the script builds
    from it (``_plan_summary``) whitelists ids/states only and carries no
    secret-shaped value even when a job row carries an unexpected secret-shaped
    field."""
    plan = {
        "id": "plan-main",
        "state": "active",
        "jeopardy": False,
        "job": [
            {
                "id": f"job-{site}-{step}",
                "siteId": site,
                "stepId": step,
                "state": "waiting",
                "jeopardy": False,
                "attempt": 1,
                # An unexpected field a hostile projection could carry; the
                # summary must whitelist it away.
                "unexpected": SENTINEL_ADMIN_PASSWORD,
            }
            for site in ("site-a", "site-b", "site-c")
            for step in ("pilot-check", "cosmos-activate", "oso-activate", "service-live")
        ],
    }
    summary = DEMO._plan_summary(plan)
    assert summary["planId"] == "plan-main"
    assert len(summary["jobs"]) == 12
    assert {job["siteId"] for job in summary["jobs"]} == {
        "site-a",
        "site-b",
        "site-c",
    }
    assert set(summary["jobs"][0]) == {
        "id",
        "siteId",
        "stepId",
        "state",
        "jeopardy",
        "attempt",
    }
    rendered = json.dumps(summary)
    assert "site-a" in rendered
    assert SENTINEL_ADMIN_PASSWORD not in rendered
    assert SECRET_SHAPE_RE.search(rendered) is None


# ===========================================================================
# No secret value in the docs and tests
# ===========================================================================


SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(client_secret|clientsecret|password|passwd|secret_access_key|"
    r"secretaccesskey|api_key|apikey|access_key|accesskey)\b"
    r"\s*[:=]\s*[\"']?([A-Za-z0-9/+=_.:-]{8,})"
)
BEARER_LITERAL_RE = re.compile(r"Bearer\s+[A-Za-z0-9\-._~+/]{16,}={0,2}")
AWS_KEY_ID_RE = re.compile(r"(?<![A-Z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}")


def _literal_secret_assignments(text: str) -> list[tuple[str, str]]:
    """Secret-like identifier assigned a literal value (env lookups are not literals)."""
    found: list[tuple[str, str]] = []
    for match in SECRET_ASSIGN_RE.finditer(text):
        value = match.group(2)
        if value.startswith(("process.env", "import.meta.env", "os.environ")):
            continue
        # An all-caps identifier is a variable reference (e.g. `password = PASSWORD`), not a value.
        if re.fullmatch(r"[A-Z][A-Z0-9_]*", value):
            continue
        found.append((match.group(1), value))
    return found


def test_walking_skeleton_demo__security__no_secret_value_in_docs_or_tests() -> None:
    """No real secret value, bearer token or AWS key id appears in the docs or tests."""
    docs = [DEMO_DOC, RUNBOOK_DOC]
    tests = [
        ROOT / "tests" / "contract" / "test_walking_skeleton_demo.py",
        ROOT / "tests" / "integration" / "test_walking_skeleton_demo.py",
        ROOT / "tests" / "security" / "test_walking_skeleton_demo.py",
        E2E_SPEC,
    ]
    for path in docs + tests:
        assert path.is_file(), f"missing {path}"
        text = path.read_text(encoding="utf-8")
        assert _literal_secret_assignments(text) == [], (
            f"secret-shaped literal assignment in {path.name}"
        )
        assert BEARER_LITERAL_RE.findall(text) == [], (
            f"bearer token literal in {path.name}"
        )
        assert AWS_KEY_ID_RE.findall(text) == [], f"AWS key id in {path.name}"
    # The docs never carry the fakes' sentinel values (and no real secret is in them).
    for path in docs:
        text = path.read_text(encoding="utf-8")
        for sentinel in ALL_SENTINELS:
            assert sentinel not in text, f"sentinel value in {path.name}"

    # Planted samples (built by concatenation so this file itself stays clean): the
    # detectors fire on real secret-shaped literals and ignore env lookups.
    assert _literal_secret_assignments("pass" + 'word = "value-123456"')
    assert (
        _literal_secret_assignments("const PASSWORD = process.env.GALAXY_E2E_PASSWORD;")
        == []
    )
    assert BEARER_LITERAL_RE.findall(
        "Authorization: Bearer " + "abcdefghijklmnopqrstuvwxyz"
    )
    assert AWS_KEY_ID_RE.findall("AKIA" + "IOSFODNN7EXAMPLE")

    # The docs name the secrets (names only) and contain no secret value.
    runbook = RUNBOOK_DOC.read_text(encoding="utf-8")
    assert "never read with `get_secret_value`" in runbook
    assert "galaxy/dev/integration-hub/registry/<sys>/callback-hmac" in runbook

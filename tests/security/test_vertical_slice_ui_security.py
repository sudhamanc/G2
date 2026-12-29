"""Vertical-slice UI security assertions (add-vertical-slice-ui task 4.4).

Repository-level guards for the frontend-only slice in ``packages/ui-kit``,
``apps/studio`` and ``apps/project-portal``. They mirror threat-model §6 and
the design's Security and IAM › Input validation:

* no AppSync Events API key assignment or ``VITE_APPSYNC*KEY*`` build env in
  frontend source — the shared key is publish-side only (bridge Lambda,
  Secrets Manager) and the browser presents only the caller's Cognito JWT;
* no ``dangerouslySetInnerHTML`` in production source (all server text is a
  React text node);
* no token or secret written to ``localStorage``/``sessionStorage`` — only the
  transient PKCE verifier/state keys are stored;
* no ``console`` logging in the live transport and event modules, and no API
  key reference in the transport;
* the exact channel segment pattern
  ``^[A-Za-z0-9](?:[A-Za-z0-9-]{0,48}[A-Za-z0-9])?$`` and the tightened
  order-id regex ``^[A-Za-z0-9_-]{1,128}$`` are pinned in source and reject the
  hostile inputs from threat-model T1;
* ``FALLBACK_POLL_MS = 30_000`` (never faster) and the transport accepts only
  ``wss://`` endpoints and opens no socket without an access token;
* the consumed contracts and generated clients are untouched by this change
  scope (no edits under ``contracts/``, ``services/``, ``infra/`` or
  ``packages/api-clients/src/generated/``) and keep their pinned versions and
  operations.

Run from the repository root::

    uv run pytest tests/security/test_vertical_slice_ui_security.py -q
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UI_KIT_SRC = ROOT / "packages" / "ui-kit" / "src"
STUDIO_SRC = ROOT / "apps" / "studio" / "src"
PORTAL_SRC = ROOT / "apps" / "project-portal" / "src"
SOURCE_ROOTS = (UI_KIT_SRC, STUDIO_SRC, PORTAL_SRC)

#: Paths that this frontend-only change must not edit (task 4.4; tasks.md scope).
PROTECTED_PATHS = (
    "contracts",
    "services",
    "infra",
    "packages/api-clients/src/generated",
)

#: Positive controls are built by concatenation so this file never self-matches.
API_KEY_ASSIGNMENT = re.compile(r"api[_-]?key\s*[:=]", re.IGNORECASE)
APPSYNC_KEY_ENV = re.compile(r"VITE_APPSYNC[A-Z_]*KEY")
DANGEROUS_HTML = re.compile(r"dangerouslySetInnerHTML\s*[:=]")
STORAGE_CLEAR_OR_LENGTH = re.compile(
    r"window\.(?:local|session)Storage\.(?:clear\(\)|length\b)"
)
LOCAL_STORAGE_ACCESS = re.compile(r"\blocalStorage\s*[.\[]")
SESSION_STORAGE_INDEX = re.compile(r"\bsessionStorage\s*\[|sessionStorage\.clear\(")
SESSION_STORAGE_KEY = re.compile(
    r"sessionStorage\.(setItem|getItem|removeItem)\(\s*([A-Za-z0-9_$'\"]+)"
)
SESSION_TOKEN_WRITE = re.compile(
    r"sessionStorage\.setItem\([^)]*(?:token|jwt|authorization|bearer|secret)",
    re.IGNORECASE,
)
PKCE_KEY_EXPRESSIONS = frozenset({"VERIFIER_KEY", "STATE_KEY"})
CONSOLE_CALL = re.compile(r"\bconsole\s*\.")

#: The pinned validation patterns from design › Security and IAM › Input
#: validation / tasks.md Global constraints.
SEGMENT_PATTERN_SOURCE = r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,48}[A-Za-z0-9])?$"
ORDER_ID_PATTERN_SOURCE = r"^[A-Za-z0-9_-]{1,128}$"

GUARDED_FILES = (
    UI_KIT_SRC / "PlanGraph.tsx",
    UI_KIT_SRC / "AccessRefused.tsx",
    STUDIO_SRC / "features" / "order-operations" / "FalloutQueue.tsx",
    STUDIO_SRC / "features" / "order-operations" / "OrdersScreen.tsx",
    STUDIO_SRC / "features" / "order-operations" / "OrderDetailScreen.tsx",
    STUDIO_SRC / "features" / "order-operations" / "FalloutQueueScreen.tsx",
    PORTAL_SRC / "routes" / "ProjectStatusView.tsx",
)


def _is_test_file(path: Path) -> bool:
    rel = path.relative_to(ROOT).as_posix()
    return (
        "/__tests__/" in rel
        or "/test/" in rel
        or path.name.endswith((".test.ts", ".test.tsx", ".spec.ts", ".spec.tsx"))
    )


def _source_files(root: Path, *, production_only: bool = False) -> list[Path]:
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix not in (".ts", ".tsx"):
            continue
        if production_only and _is_test_file(path):
            continue
        files.append(path)
    return files


def _all_source_files() -> list[Path]:
    return [path for root in SOURCE_ROOTS for path in _source_files(root)]


def _production_source_files() -> list[Path]:
    return [path for root in SOURCE_ROOTS for path in _source_files(root, production_only=True)]


def _live_module_files() -> list[Path]:
    roots = (
        UI_KIT_SRC / "live",
        STUDIO_SRC / "lib" / "events",
        PORTAL_SRC / "lib" / "events",
    )
    return [path for root in roots for path in _source_files(root)]


def _run_git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


# ---------------------------------------------------------------------------
# Source-walk assertions (threat-model §6, S4, I5, I6, I7)
# ---------------------------------------------------------------------------


def test_no_appsync_api_key_or_key_env_in_frontend_source() -> None:
    """No AppSync API key assignment or ``VITE_APPSYNC*KEY*`` env in the three roots."""
    assert API_KEY_ASSIGNMENT.search("api" + "Key = 'secret'")
    assert APPSYNC_KEY_ENV.search("VITE_APPSYNC_" + "SOME_KEY")

    violations: list[str] = []
    for path in _all_source_files():
        text = path.read_text(encoding="utf-8")
        where = path.relative_to(ROOT).as_posix()
        if API_KEY_ASSIGNMENT.search(text):
            violations.append(f"{where}: AppSync API key assignment")
        if APPSYNC_KEY_ENV.search(text):
            violations.append(f"{where}: VITE_APPSYNC*KEY* build env")
    assert not violations, "AppSync API key material in frontend source:\n  " + "\n  ".join(
        violations
    )


def test_only_the_non_secret_live_endpoint_env_is_read_from_build_config() -> None:
    """Both app config modules read only ``VITE_APPSYNC_EVENTS_URL`` (no key env)."""
    for path in (
        STUDIO_SRC / "lib" / "auth" / "config.ts",
        PORTAL_SRC / "lib" / "auth" / "config.ts",
    ):
        text = path.read_text(encoding="utf-8")
        assert "VITE_APPSYNC_EVENTS_URL" in text, f"{path.relative_to(ROOT)}: live endpoint env missing"
        assert not APPSYNC_KEY_ENV.search(text), f"{path.relative_to(ROOT)}: key env present"


def test_no_dangerously_set_inner_html_in_production_source() -> None:
    """All server text is a React text node: no ``dangerouslySetInnerHTML`` usage."""
    assert DANGEROUS_HTML.search("<div dangerous" + "lySetInnerHTML={{ __html: x }} />")

    for path in GUARDED_FILES:
        assert path.is_file(), f"guarded file missing: {path.relative_to(ROOT)}"

    violations: list[str] = []
    for path in _production_source_files():
        if DANGEROUS_HTML.search(path.read_text(encoding="utf-8")):
            violations.append(path.relative_to(ROOT).as_posix())
    assert not violations, "dangerouslySetInnerHTML usage in production source:\n  " + "\n  ".join(
        violations
    )


def test_no_token_or_secret_writes_to_web_storage() -> None:
    """Tokens stay in memory; only the transient PKCE verifier/state use storage."""
    assert LOCAL_STORAGE_ACCESS.search("local" + "Storage.setItem('t', x)")
    assert SESSION_TOKEN_WRITE.search("session" + "Storage.setItem(TOKEN_KEY, t)")

    violations: list[str] = []
    for path in _all_source_files():
        text = path.read_text(encoding="utf-8")
        where = path.relative_to(ROOT).as_posix()
        if "/src/test/" in where:
            # Tests may empty the storages and assert they stay empty; neither
            # writes a value.
            text = STORAGE_CLEAR_OR_LENGTH.sub("", text)
        if LOCAL_STORAGE_ACCESS.search(text):
            violations.append(f"{where}: localStorage access")
        if SESSION_STORAGE_INDEX.search(text):
            violations.append(f"{where}: unexpected sessionStorage access")
        for match in SESSION_STORAGE_KEY.finditer(text):
            method, key_expression = match.group(1), match.group(2)
            if key_expression not in PKCE_KEY_EXPRESSIONS and "pkce" not in key_expression.lower():
                violations.append(
                    f"{where}: unexpected sessionStorage.{method} key {key_expression}"
                )
        if SESSION_TOKEN_WRITE.search(text):
            violations.append(f"{where}: token written to sessionStorage")
    assert not violations, "token/storage violation(s):\n  " + "\n  ".join(violations)


def test_no_console_logging_in_live_transport_and_event_modules() -> None:
    """The live transport and event modules never log frames, headers or tokens."""
    assert CONSOLE_CALL.search("console" + ".log(token)")

    live_files = _live_module_files()
    transport = UI_KIT_SRC / "live" / "transport.ts"
    assert transport in live_files

    violations: list[str] = []
    for path in live_files:
        if CONSOLE_CALL.search(path.read_text(encoding="utf-8")):
            violations.append(path.relative_to(ROOT).as_posix())
    assert not violations, "console logging in live modules:\n  " + "\n  ".join(violations)

    transport_source = transport.read_text(encoding="utf-8")
    assert not re.search(r"api[-_]?key", transport_source, re.IGNORECASE), (
        "the transport must present the caller JWT only — no AppSync API key reference"
    )
    assert "Authorization" in transport_source, (
        "the caller JWT must be presented in the subprotocol/authorization object"
    )


# ---------------------------------------------------------------------------
# Input validation and live-channel constants (threat-model T1, D1, I7, §6)
# ---------------------------------------------------------------------------


def test_channel_segment_and_order_id_patterns_are_pinned_in_source() -> None:
    """The exact segment and tightened order-id patterns are in source and reject hostile input."""
    channels = (UI_KIT_SRC / "live" / "channels.ts").read_text(encoding="utf-8")
    assert re.search(
        r"SEGMENT_PATTERN\s*=\s*/" + re.escape(SEGMENT_PATTERN_SOURCE) + r"/",
        channels,
    ), "channel segment pattern is not the pinned alphanumeric-start/end pattern"
    assert "A-Za-z0-9-]{1,50}" not in channels, "loose 1–50 channel pattern (ADV-3) still present"

    orders_screen = (
        STUDIO_SRC / "features" / "order-operations" / "OrdersScreen.tsx"
    ).read_text(encoding="utf-8")
    assert re.search(
        r"ORDER_IDENTIFIER_PATTERN\s*=\s*/" + re.escape(ORDER_ID_PATTERN_SOURCE) + r"/",
        orders_screen,
    ), "open-by-identifier regex is not the tightened order-id pattern"
    assert "A-Za-z0-9._-" not in orders_screen, "loose order-id pattern allowing dots still present"

    invalidation = (STUDIO_SRC / "lib" / "events" / "invalidation.ts").read_text(encoding="utf-8")
    assert re.search(
        r"IDENTIFIER_PATTERN\s*=\s*/" + re.escape(ORDER_ID_PATTERN_SOURCE) + r"/",
        invalidation,
    ), "invalidation identifier regex is not the tightened order-id pattern"

    segment = re.compile(SEGMENT_PATTERN_SOURCE)
    for valid in (
        "po-1",
        "proj-1",
        "123e4567-e89b-12d3-a456-426614174000",
        "a" * 50,
    ):
        assert segment.fullmatch(valid), f"valid channel segment rejected: {valid!r}"
    for invalid in ("-leading", "trailing-", "-", "a" * 51, "po/1", "po.1", ""):
        assert not segment.fullmatch(invalid), f"invalid channel segment accepted: {invalid!r}"

    order_id = re.compile(ORDER_ID_PATTERN_SOURCE)
    for valid in ("po-1", "123e4567-e89b-12d3-a456-426614174000", "po_1"):
        assert order_id.fullmatch(valid), f"valid order id rejected: {valid!r}"
    for invalid in (
        "",
        "   ",
        "/",
        "?",
        "#",
        ".",
        "..",
        ".po-1",
        "po-1.",
        "po/1",
        "po-1?x=1",
        "po-1#frag",
        "po 1",
        "a" * 129,
    ):
        assert not order_id.fullmatch(invalid), f"hostile order id accepted: {invalid!r}"


def test_fallback_poll_constant_and_wss_only_transport() -> None:
    """``FALLBACK_POLL_MS`` is 30_000 everywhere and the transport accepts only ``wss://``."""
    cache = (UI_KIT_SRC / "live" / "cache.ts").read_text(encoding="utf-8")
    assert re.search(r"export\s+const\s+FALLBACK_POLL_MS\s*=\s*30_000\b", cache), (
        "FALLBACK_POLL_MS must be defined as 30_000"
    )

    studio_queries = (
        STUDIO_SRC / "features" / "order-operations" / "queries.ts"
    ).read_text(encoding="utf-8")
    portal_queries = (PORTAL_SRC / "hooks" / "queries.ts").read_text(encoding="utf-8")
    for name, text in (("studio", studio_queries), ("portal", portal_queries)):
        assert "FALLBACK_POLL_MS" in text, f"{name} hooks do not use FALLBACK_POLL_MS"
        intervals = re.findall(r"refetchInterval:\s*([^,\n}]+)", text)
        assert intervals, f"no refetchInterval found in {name} hooks"
        for interval in intervals:
            assert interval.strip() == "FALLBACK_POLL_MS", (
                f"{name}: refetchInterval {interval.strip()!r} must use FALLBACK_POLL_MS"
            )

    portal_invalidation = (
        PORTAL_SRC / "lib" / "events" / "invalidation.ts"
    ).read_text(encoding="utf-8")
    assert "FALLBACK_POLL_MS" in portal_invalidation
    assert re.search(r"export\s*\{\s*FALLBACK_POLL_MS\s*\}", portal_invalidation), (
        "the portal invalidation module must re-export the ui-kit FALLBACK_POLL_MS"
    )

    transport = (UI_KIT_SRC / "live" / "transport.ts").read_text(encoding="utf-8")
    assert re.search(r"url\.protocol\s*===\s*['\"]wss:['\"]", transport), (
        "the transport must accept only the wss:// protocol"
    )
    assert re.search(
        r"throw new Error\(['\"]AppSync Events endpoint must use wss://",
        transport,
    ), "a non-wss:// endpoint must be rejected"
    assert "Cannot open AppSync Events socket without an access token" in transport, (
        "no socket may open without an access token"
    )

    # No production source accepts a plaintext ws:// endpoint.
    for path in _production_source_files():
        text = path.read_text(encoding="utf-8")
        assert "ws://" not in text, f"{path.relative_to(ROOT)}: plaintext ws:// endpoint"

    portal_transport = (PORTAL_SRC / "lib" / "events" / "transport.ts").read_text(encoding="utf-8")
    assert "createWebSocketTransport" in portal_transport
    assert "@galaxy/ui-kit" in portal_transport, "the portal transport must re-export the shared codec"
    assert "new WebSocket" not in portal_transport, "the portal must not carry a local codec"
    assert "ws://" not in portal_transport


# ---------------------------------------------------------------------------
# Change scope: consumed contracts and generated clients untouched
# ---------------------------------------------------------------------------


def test_protected_paths_are_untouched_by_the_change_scope() -> None:
    """No working-tree edit or untracked file under the protected paths."""
    status = _run_git("status", "--porcelain", "--", *PROTECTED_PATHS).strip()
    assert status == "", f"change scope edited protected paths:\n{status}"


def test_consumed_contracts_and_generated_clients_are_pinned() -> None:
    """The consumed OpenAPI/AsyncAPI contracts and API clients stay at their pinned versions/shapes."""
    orchestration = (
        ROOT / "contracts" / "openapi" / "orchestration.yaml"
    ).read_text(encoding="utf-8")
    project_management = (
        ROOT / "contracts" / "openapi" / "project-management.yaml"
    ).read_text(encoding="utf-8")

    assert re.search(r"^\s{2}version:\s*1\.2\.0\s*$", orchestration, re.MULTILINE), (
        "orchestration OpenAPI version is not the pinned 1.2.0"
    )
    assert "/tmf-api/processFlowManagement/v4" in orchestration
    for operation in (
        "listProcessFlow",
        "retrieveProcessFlow",
        "listJob",
        "listFalloutTask",
        "actOnFalloutTask",
        "retrieveOrderStatus",
    ):
        assert re.search(r"operationId:\s*" + operation + r"\b", orchestration), (
            f"orchestration contract missing consumed operation {operation}"
        )

    assert re.search(r"^\s{2}version:\s*1\.5\.0\s*$", project_management, re.MULTILINE), (
        "project-management OpenAPI version is not the pinned 1.5.0"
    )
    assert "/tmf-api/projectManagement/v5" in project_management
    for operation in ("getCustomerProject", "listProjectSite", "listMilestone"):
        assert re.search(r"operationId:\s*" + operation + r"\b", project_management), (
            f"project-management contract missing consumed operation {operation}"
        )

    asyncapi_versions = {
        "orchestration.yaml": "1.1.0",
        "project-management.yaml": "1.3.0",
        "product-ordering.yaml": "1.1.0",
    }
    for name, version in asyncapi_versions.items():
        text = (ROOT / "contracts" / "asyncapi" / name).read_text(encoding="utf-8")
        assert re.search(
            r"^\s{2}version:\s*" + re.escape(version) + r"\s*$", text, re.MULTILINE
        ), f"{name} version is not the pinned {version}"

    generated_orchestration = (
        ROOT / "packages" / "api-clients" / "src" / "generated" / "orchestration.ts"
    ).read_text(encoding="utf-8")
    for path_key in (
        '"/processFlow"',
        '"/processFlow/{id}"',
        '"/job"',
        '"/falloutTask"',
        '"/falloutTask/{id}/actions"',
        '"/orderStatus/{orderId}"',
    ):
        assert path_key in generated_orchestration, (
            f"generated orchestration client missing path {path_key}"
        )

    generated_pm = (
        ROOT / "packages" / "api-clients" / "src" / "generated" / "project-management.ts"
    ).read_text(encoding="utf-8")
    for path_key in (
        '"/tmf-api/projectManagement/v5/customerProject"',
        '"/tmf-api/projectManagement/v5/customerProject/{id}"',
        '"/tmf-api/projectManagement/v5/projectSite"',
        '"/tmf-api/projectManagement/v5/milestone"',
    ):
        assert path_key in generated_pm, f"generated project-management client missing path {path_key}"

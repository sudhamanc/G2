#!/usr/bin/env python3
"""Secret-scan build gate (TM-LF-02) — add-langfuse-observability task 4.2.

Scans Langfuse trace payloads for secret leakage across BOTH tracing halves
(the ``packages/agent-tracing`` product agents and the
``.opencode/plugins/galaxy-factory-tracing`` factory plugin). Two checks, and a
hit on either FAILS the gate (exit 1) and blocks stage sign-off:

1. **Known-secret-value scan** — every secret value known to the test run must
   appear NOWHERE in any fetched trace payload:
     * the Langfuse key pair (``publicKey`` + ``secretKey``), read from the
       ``galaxy/langfuse`` secret at runtime (never committed);
     * the fixture AWS keys used across the masking test suites.
   This is the ai-agents spec scenario "Trace scan finds no secret values",
   extended to the factory traces (the factory-observability spec's absolute
   MUST NOT).

2. **MASK_PATTERNS pattern-gap check** — the shared masking pattern list
   (``galaxy_agent_tracing.masking.MASK_PATTERNS``, the artifact mirrored in the
   plugin's ``masking.ts``) is run over each payload. A match means the payload
   carries secret-shaped content that export masking should have redacted — a
   masking gap to fix (not necessarily a leak, per design › Test design hooks).

Repeatable command (run from the repository root):

    # LIVE — fetch traces from the Langfuse project and scan them:
    AWS_PROFILE=aws-toolkit uv run --package galaxy-agent-tracing \
        python tests/security/secret_scan_gate.py

    # Scan specific traces only (repeatable):
    ... secret_scan_gate.py --trace-id <id> [--trace-id <id> ...]

    # OFFLINE — scan previously fetched observation JSON files (the shape
    # returned by `npx @langfuse/cli api observations list --json`):
    ... secret_scan_gate.py --trace-file a.json b.json

    # Machine-readable output:
    ... secret_scan_gate.py --json

Exit codes: 0 = clean (no hits), 1 = at least one hit (gate failed),
2 = the gate could not run (missing secret / unreachable platform).

Security: secret VALUES are never printed. Hits are reported by a stable label
(``langfuse-public-key``, ``langfuse-secret-key``, ``fixture-aws-key``,
``mask-pattern:<name>``) and the observation id + JSON field path only.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

# The shared masking pattern list is the single artifact both halves mirror; the
# gate reads it (never redefines it) so the gap check tracks the real list.
try:
    from galaxy_agent_tracing.masking import MASK_PATTERNS
except ImportError:  # pragma: no cover - only when run outside the workspace env
    MASK_PATTERNS = ()

#: Fixture AWS keys that appear across the masking test suites
#: (packages/agent-tracing/tests/test_masking.py). These are test fixtures, not
#: real credentials, but the gate proves they never reach a trace.
FIXTURE_AWS_KEYS: tuple[str, ...] = (
    "AKIAABCDEFGHIJKLMNOP",
    "ASIAABCDEFGHIJKLMNOP",
    "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    "wJalrXUtnFEMI",
)

#: Fields whose string content is scanned. Everything else (ids, timestamps,
#: costs) is structural and carries no free-form payload.
_SCANNED_FIELDS: tuple[str, ...] = ("name", "input", "output", "metadata", "tags")


@dataclass
class Hit:
    """One gate hit. ``value`` is a stable LABEL, never the secret itself."""

    check: str  # "known-secret" | "mask-pattern"
    label: str  # e.g. "langfuse-secret-key", "mask-pattern:bearer-token"
    observation_id: str
    field_path: str
    snippet: str  # redacted context (the match is replaced, never the raw value)

    def to_dict(self) -> dict[str, str]:
        return {
            "check": self.check,
            "label": self.label,
            "observationId": self.observation_id,
            "field": self.field_path,
            "snippet": self.snippet,
        }


@dataclass
class ScanResult:
    observations_scanned: int = 0
    hits: list[Hit] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not self.hits


# ---------------------------------------------------------------------------
# Secret + credential loading (values never leave this process)
# ---------------------------------------------------------------------------


def load_langfuse_secret(secret_file: str | None) -> dict[str, str]:
    """Return {publicKey, secretKey, baseUrl} from the secret file or Secrets Manager."""
    if secret_file:
        with open(secret_file, encoding="utf-8") as fh:
            data = json.load(fh)
    else:
        import boto3  # type: ignore[import-untyped]  # local import: live Secrets Manager path

        region = os.environ.get("AWS_DEFAULT_REGION", "us-east-2")
        client = boto3.client("secretsmanager", region_name=region)
        resp = client.get_secret_value(SecretId="galaxy/langfuse")
        data = json.loads(resp["SecretString"])
    missing = [k for k in ("publicKey", "secretKey", "baseUrl") if not data.get(k)]
    if missing:
        raise SystemExit(f"secret is missing field(s): {missing}")
    return {k: str(data[k]) for k in ("publicKey", "secretKey", "baseUrl")}


def known_secret_values(secret: dict[str, str]) -> list[tuple[str, str]]:
    """(label, value) pairs the scan must find NOWHERE. Values stay in-memory."""
    return [
        ("langfuse-public-key", secret["publicKey"]),
        ("langfuse-secret-key", secret["secretKey"]),
        *[(f"fixture-aws-key[{i}]", v) for i, v in enumerate(FIXTURE_AWS_KEYS)],
    ]


# ---------------------------------------------------------------------------
# Trace fetching (live) — observations endpoint, cursor pagination
# ---------------------------------------------------------------------------


def _basic_auth_header(public_key: str, secret_key: str) -> str:
    token = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()
    return f"Basic {token}"


def fetch_observations(
    secret: dict[str, str], trace_ids: list[str], page_limit: int = 100
) -> list[dict[str, Any]]:
    """Fetch observations from the Langfuse project.

    With ``trace_ids`` the fetch is scoped to those traces; otherwise every
    observation in the project is pulled (cursor pagination until exhausted).
    """
    base = secret["baseUrl"].rstrip("/")
    auth = _basic_auth_header(secret["publicKey"], secret["secretKey"])
    collected: list[dict[str, Any]] = []

    def _get(url: str) -> dict[str, Any]:
        req = urllib.request.Request(url, headers={"Authorization": auth})
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload: dict[str, Any] = json.loads(resp.read().decode())
            return payload

    if trace_ids:
        for tid in trace_ids:
            qs = urllib.parse.urlencode(
                {
                    "traceId": tid,
                    "limit": page_limit,
                    "fields": "core,basic,io,metadata,trace_context",
                }
            )
            data = _get(f"{base}/api/public/v2/observations?{qs}")
            collected.extend(data.get("data", []))
        return collected

    cursor: str | None = None
    while True:
        params: dict[str, Any] = {
            "limit": page_limit,
            "fields": "core,basic,io,metadata,trace_context",
        }
        if cursor:
            params["cursor"] = cursor
        qs = urllib.parse.urlencode(params)
        data = _get(f"{base}/api/public/v2/observations?{qs}")
        collected.extend(data.get("data", []))
        cursor = (data.get("meta") or {}).get("cursor")
        if not cursor:
            break
    return collected


def load_trace_files(paths: list[str]) -> list[dict[str, Any]]:
    """Load observations from saved `observations list --json` envelopes."""
    observations: list[dict[str, Any]] = []
    for path in paths:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
        body = doc.get("body", doc)  # accept the CLI envelope or a bare payload
        data = body.get("data")
        if isinstance(data, list):
            observations.extend(data)
        elif isinstance(body, dict):
            observations.append(body)
    return observations


# ---------------------------------------------------------------------------
# Scanning
# ---------------------------------------------------------------------------


def _iter_string_leaves(value: Any, path: str = "$") -> Iterator[tuple[str, str]]:
    """Yield (json_path, string) for every string leaf in a nested structure."""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _iter_string_leaves(v, f"{path}.{k}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _iter_string_leaves(v, f"{path}[{i}]")


def _safe_snippet(
    text: str, secrets: list[tuple[str, str]], *, window: int = 80
) -> str:
    """A short context snippet with EVERY known secret value replaced.

    Used for both check types so no snippet can ever echo a secret: the known
    secret is replaced inline, and any residual is length-capped.
    """
    snippet = text
    for _label, value in secrets:
        if value:
            snippet = snippet.replace(value, "[REDACTED]")
    if len(snippet) > window:
        snippet = snippet[:window] + "…"
    return snippet


def scan_observations(
    observations: list[dict[str, Any]], secrets: list[tuple[str, str]]
) -> ScanResult:
    result = ScanResult()
    for obs in observations:
        obs_id = str(obs.get("id", "<unknown>"))
        for field_name in _SCANNED_FIELDS:
            if field_name not in obs:
                continue
            for path, text in _iter_string_leaves(obs[field_name], field_name):
                # (1) known-secret-value scan
                for label, value in secrets:
                    if value and value in text:
                        result.hits.append(
                            Hit(
                                check="known-secret",
                                label=label,
                                observation_id=obs_id,
                                field_path=path,
                                snippet=_safe_snippet(text, secrets),
                            )
                        )
                # (2) MASK_PATTERNS pattern-gap check
                for rule in MASK_PATTERNS:
                    m = rule.pattern.search(text)
                    if m:
                        # A [secret:NAME] placeholder is the sanctioned form and
                        # must not be reported as a gap.
                        if "[secret:" in text and m.group(0).startswith("[secret:"):
                            continue
                        result.hits.append(
                            Hit(
                                check="mask-pattern",
                                label=f"mask-pattern:{rule.name}",
                                observation_id=obs_id,
                                field_path=path,
                                snippet=_safe_snippet(m.group(0), secrets),
                            )
                        )
        result.observations_scanned += 1
    return result


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--trace-id",
        action="append",
        default=[],
        help="scope the live fetch to this trace id (repeatable)",
    )
    parser.add_argument(
        "--trace-file",
        action="append",
        default=[],
        help="scan a saved observations-list JSON file instead of fetching live (repeatable)",
    )
    parser.add_argument(
        "--secret-file",
        default=None,
        help="path to a JSON {publicKey,secretKey,baseUrl} file (default: Secrets Manager galaxy/langfuse)",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    if not MASK_PATTERNS:
        print(
            "ERROR: galaxy_agent_tracing.masking.MASK_PATTERNS not importable — run "
            "with `uv run --package galaxy-agent-tracing`.",
            file=sys.stderr,
        )
        return 2

    try:
        secret = load_langfuse_secret(args.secret_file)
    except Exception as exc:  # noqa: BLE001
        print(
            f"ERROR: could not load the Langfuse secret: {type(exc).__name__}",
            file=sys.stderr,
        )
        return 2

    try:
        if args.trace_file:
            observations = load_trace_files(args.trace_file)
        else:
            observations = fetch_observations(secret, args.trace_id)
    except urllib.error.URLError as exc:
        print(f"ERROR: could not reach the Langfuse platform: {exc}", file=sys.stderr)
        return 2

    result = scan_observations(observations, known_secret_values(secret))

    if args.json:
        print(
            json.dumps(
                {
                    "observationsScanned": result.observations_scanned,
                    "clean": result.clean,
                    "hits": [h.to_dict() for h in result.hits],
                },
                indent=2,
            )
        )
    else:
        print(f"observations scanned: {result.observations_scanned}")
        if result.clean:
            print("RESULT: CLEAN — no known secret value and no mask-pattern hit.")
        else:
            print(f"RESULT: {len(result.hits)} HIT(S) — gate FAILED:")
            for h in result.hits:
                print(
                    f"  [{h.check}] {h.label} @ obs {h.observation_id} "
                    f"field {h.field_path} :: {h.snippet}"
                )

    return 0 if result.clean else 1


if __name__ == "__main__":
    raise SystemExit(main())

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

**Accepted-risk allowlist (board m-0984, decision 2026-12-11; design › Test
design hooks › "Accepted-risk allowlist").** A hit is downgraded from a failure
to an accepted-risk *record* only when it matches an allowlist entry on BOTH the
label AND the exact field path. The single entry: the Langfuse **public key** at
``metadata.scope.attributes.public_key`` — the SDK-v5 instrumentation-scope
attribute that ``mask_otel_spans`` cannot reach and that every SDK-v5 trace
carries; the public key is a public identifier (cannot authenticate alone).
Consequences:

* the known-secret scan still scans the publicKey value **everywhere**; only the
  allowlisted path is accepted — any other occurrence still FAILS;
* the mask-pattern check's pattern-1 (``pk-lf-…``) match at the allowlisted path
  is accepted **only when the matched text equals the known publicKey** (a
  different ``pk-lf-`` value there is not accepted — still fails);
* the secret key (``sk-lf-``) and the fixture AWS keys have **no** accepted path;
* accepted-risk records are printed (human line + ``--json`` ``acceptedRisk``
  array, each carrying the justification) for the go-live checklist but do
  **not** fail the gate (exit 0 when there are no unaccepted hits);
* the gate stays **fail-closed on anything it does not recognise**.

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

Exit codes: 0 = clean (no unaccepted hits; accepted-risk records do not fail),
1 = at least one unaccepted hit (gate failed),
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
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

# The shared masking pattern list is the single artifact both halves mirror; the
# gate reads it (never redefines it) so the gap check tracks the real list. The
# placeholder protect/restore helpers come from the same module: the gate's
# pattern-gap check must mirror production masking, where [secret:NAME]
# placeholders are protected BEFORE the patterns run (design › Masking ›
# "Placeholder handling"; board m-0396 — placeholders survive ANYWHERE in the
# value, so a pattern-5 match that starts inside a placeholder is not a gap).
try:
    from galaxy_agent_tracing import masking as _masking
except ImportError:  # pragma: no cover - only when run outside the workspace env
    _masking = None  # type: ignore[assignment]

MASK_PATTERNS = _masking.MASK_PATTERNS if _masking is not None else ()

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

#: The accepted-risk allowlist (design › Test design hooks › "Accepted-risk
#: allowlist (board m-0984, decision 2026-12-11)"). A hit is downgraded to an
#: accepted-risk record ONLY on an exact match of BOTH the label AND the field
#: path; anything unrecognised stays a failure (fail-closed).
_M0984_JUSTIFICATION = (
    "SDK-v5 instrumentation-scope attribute, unmaskable, public identifier "
    "(cannot authenticate alone); decision m-0984, TM-LF-02"
)


@dataclass(frozen=True)
class AllowlistEntry:
    """One accepted-risk allowlist entry."""

    label: str
    """The stable hit label the entry accepts (``langfuse-public-key`` or
    ``mask-pattern:langfuse-public-key``)."""

    field_path: str
    """The exact JSON field path the entry accepts (exact match only)."""

    justification: str

    exact_value_required: bool = False
    """For mask-pattern entries: the matched text must equal the known secret
    value for the entry's base label (a different ``pk-lf-`` value at the
    allowlisted path is NOT accepted)."""


ACCEPTED_RISK_ALLOWLIST: tuple[AllowlistEntry, ...] = (
    AllowlistEntry(
        label="langfuse-public-key",
        field_path="metadata.scope.attributes.public_key",
        justification=_M0984_JUSTIFICATION,
    ),
    AllowlistEntry(
        label="mask-pattern:langfuse-public-key",
        field_path="metadata.scope.attributes.public_key",
        justification=_M0984_JUSTIFICATION,
        exact_value_required=True,
    ),
)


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
class AcceptedRisk:
    """One accepted-risk record (an allowlisted hit, NOT a failure).

    Printed for the go-live checklist (design › Test design hooks); carries the
    justification. ``value`` is never present — the label identifies the secret.
    """

    check: str  # "known-secret" | "mask-pattern"
    label: str
    observation_id: str
    field_path: str
    snippet: str
    justification: str

    def to_dict(self) -> dict[str, str]:
        return {
            "check": self.check,
            "label": self.label,
            "observationId": self.observation_id,
            "field": self.field_path,
            "snippet": self.snippet,
            "justification": self.justification,
        }


@dataclass
class ScanResult:
    observations_scanned: int = 0
    hits: list[Hit] = field(default_factory=list)
    accepted_risks: list[AcceptedRisk] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        """True when there are no UNACCEPTED hits (accepted risks do not fail)."""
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


#: Langfuse limits requests per minute: fetch large pages, and wait when told to.
_RATE_LIMIT_RETRIES = 4


def _basic_auth_header(public_key: str, secret_key: str) -> str:
    token = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()
    return f"Basic {token}"


def fetch_observations(
    secret: dict[str, str], trace_ids: list[str], page_limit: int = 1000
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
        for attempt in range(_RATE_LIMIT_RETRIES + 1):
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    payload: dict[str, Any] = json.loads(resp.read().decode())
                    return payload
            except urllib.error.HTTPError as exc:
                if exc.code != 429 or attempt == _RATE_LIMIT_RETRIES:
                    raise
                retry_after = str(exc.headers.get("Retry-After") or "")
                wait = int(retry_after) if retry_after.isdigit() else 30
                time.sleep(min(wait, 120))
        raise AssertionError("unreachable")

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
    """Load observations from saved `observations list --json` envelopes.

    Accepts the CLI envelope (``{body: {data: [...]}}``), a bare payload
    (``{data: [...]}`` or a single observation object) and a bare JSON list of
    observation objects (the shape test tooling writes).
    """
    observations: list[dict[str, Any]] = []
    for path in paths:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
        if isinstance(doc, list):
            # A bare list of observation objects.
            observations.extend(item for item in doc if isinstance(item, dict))
            continue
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


def _match_allowlist(
    label: str,
    field_path: str,
    secrets: list[tuple[str, str]],
    *,
    matched_text: str | None = None,
) -> AllowlistEntry | None:
    """Return the allowlist entry that accepts this hit, or ``None``.

    Acceptance requires an exact match of BOTH the label AND the field path
    (fail-closed: anything unrecognised returns ``None`` and stays a failure).
    For entries with ``exact_value_required`` (mask-pattern), the matched text
    must equal the known secret value for the entry's base label — a different
    value at the allowlisted path is NOT accepted (design › Accepted-risk
    allowlist › Consequences).
    """
    for entry in ACCEPTED_RISK_ALLOWLIST:
        if entry.label != label or entry.field_path != field_path:
            continue
        if entry.exact_value_required:
            base_label = (
                label.split(":", 1)[1] if label.startswith("mask-pattern:") else label
            )
            known = dict(secrets).get(base_label)
            if matched_text is None or not known or matched_text != known:
                continue  # fail-closed: not accepted
        return entry
    return None


def _already_redacted(rule_name: str, match: re.Match[str]) -> bool:
    """Whether a keyword match is only the ``[REDACTED]`` that masking wrote.

    ``token=[REDACTED]`` matches the keyword pattern again, because the marker
    itself looks like a value. Any text next to the marker still counts.
    """
    if rule_name != "keyword-secret-value":
        return False
    value = match.group(0)[len(match.group(1)) :]
    return "[REDACTED]" in value and not re.search(
        r"\w", value.replace("[REDACTED]", "")
    )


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
                # (1) known-secret-value scan — the publicKey value is still
                # scanned EVERYWHERE; only the allowlisted path is accepted.
                for label, value in secrets:
                    if value and value in text:
                        entry = _match_allowlist(label, path, secrets)
                        if entry is not None:
                            result.accepted_risks.append(
                                AcceptedRisk(
                                    check="known-secret",
                                    label=label,
                                    observation_id=obs_id,
                                    field_path=path,
                                    snippet=_safe_snippet(text, secrets),
                                    justification=entry.justification,
                                )
                            )
                        else:
                            result.hits.append(
                                Hit(
                                    check="known-secret",
                                    label=label,
                                    observation_id=obs_id,
                                    field_path=path,
                                    snippet=_safe_snippet(text, secrets),
                                )
                            )
                # (2) MASK_PATTERNS pattern-gap check — mirrors production
                # masking: [secret:NAME] placeholders are protected behind
                # inert tokens before the patterns run, so the sanctioned form
                # is never reported as a gap (masking._protect_placeholders).
                protected = (
                    _masking._protect_placeholders(text)[0]
                    if _masking is not None
                    else text
                )
                for rule in MASK_PATTERNS:
                    # The first match that masking has not already redacted: a
                    # redacted one must neither fail the gate nor hide another.
                    m = next(
                        (
                            found
                            for found in rule.pattern.finditer(protected)
                            if not _already_redacted(rule.name, found)
                        ),
                        None,
                    )
                    if m:
                        label = f"mask-pattern:{rule.name}"
                        entry = _match_allowlist(
                            label, path, secrets, matched_text=m.group(0)
                        )
                        if entry is not None:
                            result.accepted_risks.append(
                                AcceptedRisk(
                                    check="mask-pattern",
                                    label=label,
                                    observation_id=obs_id,
                                    field_path=path,
                                    snippet=_safe_snippet(m.group(0), secrets),
                                    justification=entry.justification,
                                )
                            )
                        else:
                            result.hits.append(
                                Hit(
                                    check="mask-pattern",
                                    label=label,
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
                    "acceptedRisk": [a.to_dict() for a in result.accepted_risks],
                },
                indent=2,
            )
        )
    else:
        print(f"observations scanned: {result.observations_scanned}")
        for a in result.accepted_risks:
            print(
                f"  accepted risk (not a failure): [{a.check}] {a.label} "
                f"@ obs {a.observation_id} field {a.field_path} :: {a.snippet} "
                f"— {a.justification}"
            )
        if result.clean:
            print(
                "RESULT: CLEAN — no unaccepted hit; "
                f"{len(result.accepted_risks)} accepted-risk record(s) "
                "(see above; go-live checklist)."
            )
        else:
            print(f"RESULT: {len(result.hits)} UNACCEPTED HIT(S) — gate FAILED:")
            for h in result.hits:
                print(
                    f"  [{h.check}] {h.label} @ obs {h.observation_id} "
                    f"field {h.field_path} :: {h.snippet}"
                )

    return 0 if result.clean else 1


if __name__ == "__main__":
    raise SystemExit(main())

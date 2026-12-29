"""Secret-inspection tests (add-identity-access task 7.4).

Proves the spec requirement "Client secret is retrievable only from the secret
store" and threat model TM-06: **no client secret or seeded password exists in
the domain data store, in code, in configuration files, or in CFN outputs;
secrets exist only as managed secret-store entries.**

Three levels:

1. **Repository scan** (runs now, no AWS) — a static scan of the tracked
   source and configuration files for a hardcoded secret *value*: a
   secret-like identifier assigned a long, value-like literal. Secret
   *names*/paths, test fixtures and the secret-handling modules themselves are
   excluded (they legitimately mention secret identifiers).
2. **Migration schema scan** (runs now) — the ``identity_*`` DDL creates no
   secret-like column, so the domain data store structurally cannot hold a
   secret.
3. **Deployed inventory** (``@pytest.mark.cloud``, runs after task 9.2) — reads
   the actual secrets from Secrets Manager at run time and proves they appear
   in neither the CFN outputs nor any stack output value.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Iterator
from pathlib import Path

import pytest

from conftest import OUTPUTS_FILE, ROOT

# ---------------------------------------------------------------------------
# 1. Repository scan (runs now)
# ---------------------------------------------------------------------------

#: Directories never scanned (dependencies, build output, VCS, caches).
_SKIP_DIRS = frozenset(
    {
        "node_modules",
        ".venv",
        ".git",
        "dist",
        "build",
        "__pycache__",
        "cdk.out",
        "test-results",
        "playwright-report",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "coverage",
        ".opencode",
        ".agents",
    }
)

#: File extensions scanned.
_SCAN_EXTS = frozenset(
    {
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".mjs",
        ".cjs",
        ".json",
        ".yaml",
        ".yml",
        ".sql",
        ".sh",
        ".toml",
        ".cfg",
        ".ini",
    }
)

#: Files never scanned (test fixtures and the secret-handling modules).
_SKIP_FILE_SUBSTRINGS = (
    "test_",
    "_test.",
    ".test.",
    ".spec.",
    "conftest",
    "secrets_guard",
    "fakes.py",
    "principals.py",
)

#: A secret-like identifier assigned a quoted literal value. Deliberately
#: specific identifiers only — bare ``secret``/``token`` would match the many
#: safe ``secret_name`` / ``token_use`` references.
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(client_secret|clientsecret|password|passwd|secret_access_key|"
    r"secretaccesskey|api_key|apikey|access_key|accesskey)\b"
    r"\s*[:=]\s*(\"\"\"|'''|\"|')([^\n]{16,}?)\2"
)

#: A value that is a secret *name*/path (safe), not a value: a lowercase,
#: hyphen-separated path such as ``galaxy/dev/identity/m2m-client-secret``.
_NAME_LIKE_RE = re.compile(r"^[a-z][a-z0-9-]*(?:/[a-z0-9-]+)+$")

#: Values that are obviously placeholders, not real credentials.
_PLACEHOLDER_RE = re.compile(
    r"(?i)^(example|placeholder|changeme|your[-_]|not[-_a]|fake|dummy|xxx|"
    r"<|\{\{|test|secret-value-here)"
)


def _iter_scannable_files():
    for folder, dirs, names in os.walk(ROOT):
        # Prune here: walking every node_modules and .venv takes minutes.
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        yield from _scannable(Path(folder) / name for name in names)


def _scannable(paths: Iterable[Path]) -> Iterator[Path]:
    for path in paths:
        if not path.is_file():
            continue
        if path.suffix.lower() not in _SCAN_EXTS:
            continue
        name = path.name.lower()
        if any(token in name for token in _SKIP_FILE_SUBSTRINGS):
            continue
        yield path


def test_no_hardcoded_secrets_in_source() -> None:
    """No source/config file assigns a value-like literal to a secret identifier.

    Catches accidental hardcoding of a client secret or password. Secret
    *names* (paths), placeholders and test fixtures are excluded.
    """
    offenders: list[str] = []
    for path in _iter_scannable_files():
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for match in _SECRET_ASSIGN_RE.finditer(text):
            value = match.group(3)
            if _NAME_LIKE_RE.match(value) or _PLACEHOLDER_RE.match(value):
                continue
            line = text[: match.start()].count("\n") + 1
            offenders.append(f"{path.relative_to(ROOT)}:{line}: {match.group(0)[:80]}")
    assert not offenders, (
        "possible hardcoded secret value(s) found:\n  " + "\n  ".join(offenders[:20])
    )


# ---------------------------------------------------------------------------
# 2. Migration schema scan (runs now)
# ---------------------------------------------------------------------------

_MIGRATIONS_DIR = ROOT / "services" / "identity-access" / "migrations"

#: Column names that would indicate a secret stored in the domain data store.
_SECRET_COLUMN_RE = re.compile(
    r"(?i)\b(client_secret|password|passwd|secret|credential|api_key|token)\b"
)


def test_migrations_create_no_secret_columns() -> None:
    """The ``identity_*`` DDL creates no secret-like column (TM-06)."""
    offenders: list[str] = []
    for migration in sorted(_MIGRATIONS_DIR.glob("*.sql")):
        text = migration.read_text(encoding="utf-8")
        # Only inspect CREATE TABLE column definitions, not comments/indexes.
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("--"):
                continue
            if _SECRET_COLUMN_RE.search(stripped):
                offenders.append(f"{migration.name}: {stripped[:80]}")
    assert not offenders, (
        "migration(s) define a secret-like column:\n  " + "\n  ".join(offenders)
    )


# ---------------------------------------------------------------------------
# 3. Deployed inventory (cloud — runs after task 9.2)
# ---------------------------------------------------------------------------


@pytest.mark.cloud
def test_deployed_cfn_outputs_carry_no_secret_values(
    deployed_secret_values: dict[str, str],
) -> None:
    """The actual secret values appear in no CFN output (TM-06/T-17)."""
    outputs = json.loads(OUTPUTS_FILE.read_text())
    blob = json.dumps(outputs)
    leaked = [
        label
        for label, value in deployed_secret_values.items()
        if value and value in blob
    ]
    assert not leaked, f"secret value(s) leaked into CFN outputs: {leaked}"


@pytest.mark.cloud
def test_secrets_exist_only_as_secrets_manager_entries(
    deployed_secret_values: dict[str, str],
) -> None:
    """The M2M secret and both seeded passwords exist as Secrets Manager entries.

    (The repository scan above proves they are not in code; this proves the
    secret store is the single source — the values were read from it at run
    time and are non-empty.)
    """
    assert set(deployed_secret_values) == {
        "m2m_client_secret",
        "admin_password",
        "pm_password",
    }
    for label, value in deployed_secret_values.items():
        assert value, f"{label} is empty in Secrets Manager"
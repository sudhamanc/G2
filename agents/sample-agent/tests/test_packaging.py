"""Packaging, dependency-set and test-seam contract for galaxy-sample-agent.

Task 1.2 of add-agent-runtime-and-mcp-gateway. Pins design › Handlers and
modules › One dependency set, two artifacts and › Runtime HTTP contract ›
Container, threat-model VI-7 / E-10 / I-2 and advisory A-7.
"""

from __future__ import annotations

import ast
import importlib
import importlib.metadata
import json
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

MEMBER_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = MEMBER_ROOT.parents[1]
SRC_ROOT = MEMBER_ROOT / "src" / "galaxy_sample_agent"

# The runtime and gateway_guard packages are production code; evals is the
# evaluation harness and testing is the seam package itself. Advisory A-7: no
# production module may import galaxy_sample_agent.testing.
NON_PRODUCTION_PACKAGES = ("testing", "evals")

GUARD_BASE_REQUIREMENTS = {
    "aws-lambda-powertools",
    "pydantic>=2.9,<3",
    "pyjwt[crypto]>=2.9,<3",
    "boto3>=1.35,<2",
    "pyyaml",
}

AGENT_RUNTIME_REQUIREMENTS = {
    "google-adk[mcp]>=2.8,<3",
    "litellm>=1.84",
    "mcp",
    "galaxy-agent-tracing",
}

FORBIDDEN_GUARD_PACKAGES = (
    "google-adk",
    "litellm",
    "mcp",
    "openai",
    "anthropic",
    "galaxy-agent-tracing",
)

# DOCKER-CMD: the container starts the already-installed virtual environment
# directly. `uv run` re-syncs the root workspace at startup and fails in the
# image, which carries no workspace members beyond agent-tracing and
# sample-agent (design › Runtime HTTP contract › Container).
RUNTIME_CMD = [
    "/app/.venv/bin/python",
    "-m",
    "galaxy_sample_agent.runtime.app",
]

# Tokens that would make the container resolve or sync dependencies at start.
NO_RUNTIME_RESOLUTION_TOKENS = frozenset(
    {"uv", "uvx", "run", "sync", "lock", "pip", "pip3", "poetry", "pdm"}
)


def _normalise(requirement: str) -> str:
    return re.sub(r"\s+", "", requirement).lower()


def _load_toml(path: Path) -> dict[str, Any]:
    with path.open("rb") as handle:
        data: dict[str, Any] = tomllib.load(handle)
    return data


def _seams_module() -> ModuleType:
    return importlib.import_module("galaxy_sample_agent.testing.seams")


class _StubPolicyClient:
    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: Mapping[str, Any],
        action: Mapping[str, Any],
        resource: Mapping[str, Any],
        context: Mapping[str, Any],
        entities: Any,
    ) -> object:
        return ("ALLOW", None)


class _StubAuditWriter:
    def record(self, item: Mapping[str, Any]) -> None:
        return None


def _seam_pairs() -> list[tuple[str, str, object]]:
    return [
        ("set_secrets", "get_secrets", lambda reference: "secret-value"),
        ("set_token_provider", "get_token_provider", lambda: "m2m-token"),
        ("set_http", "get_http", lambda *args: None),
        (
            "set_gateway_transport",
            "get_gateway_transport",
            lambda *args, **kwargs: None,
        ),
        ("set_policy_client", "get_policy_client", _StubPolicyClient()),
        ("set_audit_writer", "get_audit_writer", _StubAuditWriter()),
        ("set_clock", "get_clock", lambda: 1_000_000.0),
        ("set_ulid", "get_ulid", lambda: "01ARZ3NDEKTSV4RRFFQ69G5FAV"),
    ]


# --- Packaging skeleton ---------------------------------------------------


def test_packaging__member_is_installed_workspace_package() -> None:
    for name in (
        "galaxy_sample_agent",
        "galaxy_sample_agent.runtime",
        "galaxy_sample_agent.testing",
        "galaxy_sample_agent.evals",
    ):
        module = importlib.import_module(name)
        assert module.__file__ is not None
        assert Path(module.__file__).resolve().is_relative_to(SRC_ROOT)
    assert importlib.metadata.version("galaxy-sample-agent") == "0.1.0"


def test_packaging__guard_base_set_is_minimal_and_agent_runtime_extra_is_separate() -> (
    None
):
    data = _load_toml(MEMBER_ROOT / "pyproject.toml")
    project = data["project"]

    assert project["name"] == "galaxy-sample-agent"
    assert project["requires-python"] == ">=3.13"

    base = {_normalise(dep) for dep in project["dependencies"]}
    assert base == GUARD_BASE_REQUIREMENTS
    for forbidden in FORBIDDEN_GUARD_PACKAGES:
        assert not any(dep.startswith(forbidden) for dep in base)

    extra = {
        _normalise(dep) for dep in project["optional-dependencies"]["agent_runtime"]
    }
    assert extra == AGENT_RUNTIME_REQUIREMENTS

    assert data["tool"]["uv"]["sources"]["galaxy-agent-tracing"] == {"workspace": True}


def test_packaging__root_workspace_registers_member_with_agent_runtime_extra() -> None:
    data = _load_toml(REPO_ROOT / "pyproject.toml")

    assert "agents/*" in data["tool"]["uv"]["workspace"]["members"]

    dev = {_normalise(dep) for dep in data["dependency-groups"]["dev"]}
    assert "galaxy-sample-agent[agent_runtime]" in dev

    assert data["tool"]["uv"]["sources"]["galaxy-sample-agent"] == {"workspace": True}


def test_packaging__dockerfile_matches_runtime_container_contract() -> None:
    text = (MEMBER_ROOT / "Dockerfile").read_text(encoding="utf-8")
    lines = [line.strip() for line in text.splitlines()]
    instructions = [line for line in lines if line and not line.startswith("#")]
    joined = re.sub(r"\\\s*\n", " ", text)
    joined = re.sub(r"\s+", " ", joined)

    from_lines = [line for line in instructions if line.startswith("FROM ")]
    assert from_lines == ["FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim"]
    assert not re.search(r"amd64|x86_64", text, re.IGNORECASE)

    assert "WORKDIR /app" in instructions
    assert "EXPOSE 8080" in instructions

    copy_lines = [line for line in instructions if line.startswith("COPY ")]
    copy_text = " ".join(copy_lines)
    assert re.search(r"pyproject\.toml", copy_text)
    assert re.search(r"uv\.lock", copy_text)
    assert re.search(r"packages/agent-tracing", copy_text)
    assert re.search(r"agents/sample-agent", copy_text)

    # ADV-5 (image hygiene): the image copies only the runtime workspace
    # inputs, not the member's tests/, its eval cases, or the package-internal
    # evals/ and testing/ seams (A-7 asserts those seams are inert).
    assert "agents/sample-agent/pyproject.toml" in copy_text
    assert "agents/sample-agent/src/galaxy_sample_agent/*.py" in copy_text
    assert "agents/sample-agent/src/galaxy_sample_agent/runtime" in copy_text
    assert "agents/sample-agent/src/galaxy_sample_agent/gateway_guard" in copy_text
    assert not any(
        re.search(r"agents/sample-agent/\s+\./agents/sample-agent/", line)
        for line in copy_lines
    ), "image COPY must not copy the whole agents/sample-agent directory"
    for excluded in (
        "agents/sample-agent/tests",
        "agents/sample-agent/evals",
        "/testing",
        "/evals",
    ):
        assert excluded not in copy_text, f"image COPY must not include {excluded}"

    assert (
        "uv sync --frozen --no-dev --extra agent_runtime "
        "--package galaxy-sample-agent" in joined
    )

    user_lines = [
        (index, line)
        for index, line in enumerate(instructions)
        if line.startswith("USER ")
    ]
    assert user_lines, "Dockerfile must run as a non-root user"
    user_index, user_line = user_lines[-1]
    user = user_line.split(maxsplit=1)[1]
    assert user not in {"root", "0", "0:0"}
    assert not user.startswith("0")

    cmd_lines = [
        (index, line)
        for index, line in enumerate(instructions)
        if line.startswith("CMD ")
    ]
    assert len(cmd_lines) == 1
    cmd_index, cmd_line = cmd_lines[0]
    assert user_index < cmd_index, "USER must precede CMD"
    assert json.loads(cmd_line.split(maxsplit=1)[1]) == RUNTIME_CMD


def test_packaging__container_cmd_does_not_resolve_or_sync_at_runtime() -> None:
    """DOCKER-CMD regression: the start command must not invoke uv at runtime.

    `uv run` re-syncs the root workspace when the container starts; the image
    does not carry the other workspace members (services/, simulators/,
    packages/py-common, ...) so the process exits before the app starts. The
    container must execute the installed virtual environment's interpreter
    directly, performing no resolution or sync at run time.
    """
    text = (MEMBER_ROOT / "Dockerfile").read_text(encoding="utf-8")
    instructions = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]

    cmd_lines = [line for line in instructions if line.startswith("CMD ")]
    assert len(cmd_lines) == 1
    cmd: list[str] = json.loads(cmd_lines[0].split(maxsplit=1)[1])

    assert cmd == RUNTIME_CMD
    assert cmd[0] == "/app/.venv/bin/python"
    assert cmd[1:] == ["-m", "galaxy_sample_agent.runtime.app"]

    lowered = [token.lower() for token in cmd]
    for token in NO_RUNTIME_RESOLUTION_TOKENS:
        assert token not in lowered, (
            f"container CMD must start the installed environment directly, "
            f"not resolve or sync dependencies at run time: {cmd}"
        )

    entrypoint_lines = [line for line in instructions if line.startswith("ENTRYPOINT ")]
    assert entrypoint_lines == [], "no ENTRYPOINT may prefix the start command"

    joined = re.sub(r"\\\s*\n", " ", text)
    joined = re.sub(r"\s+", " ", joined)
    assert "UV_PROJECT_ENVIRONMENT=/app/.venv" in joined


# --- Advisory A-7: no production import of testing ------------------------


def _iter_production_sources() -> list[tuple[Path, str]]:
    sources: list[tuple[Path, str]] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        relative = path.relative_to(SRC_ROOT)
        if relative.parts[0] in NON_PRODUCTION_PACKAGES:
            continue
        sources.append((path, path.read_text(encoding="utf-8")))
    return sources


def _resolved_module(node: ast.ImportFrom, relative: Path) -> str:
    if node.level == 0:
        return node.module or ""
    package_parts = relative.parent.parts
    keep = len(package_parts) - (node.level - 1)
    prefix = ["galaxy_sample_agent", *package_parts[: max(keep, 0)]]
    if node.module:
        return ".".join([*prefix, node.module])
    return ".".join(prefix)


def _testing_imports(relative: Path, tree: ast.AST) -> list[str]:
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "galaxy_sample_agent.testing" or alias.name.startswith(
                    "galaxy_sample_agent.testing."
                ):
                    hits.append(f"import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            resolved = _resolved_module(node, relative)
            if resolved == "galaxy_sample_agent.testing" or resolved.startswith(
                "galaxy_sample_agent.testing."
            ):
                hits.append(f"from {resolved} import ...")
            elif resolved == "galaxy_sample_agent" and any(
                alias.name == "testing" for alias in node.names
            ):
                hits.append("from galaxy_sample_agent import testing")
    return hits


def test_packaging__no_production_module_imports_testing() -> None:
    sources = _iter_production_sources()
    assert sources, "expected at least the package and runtime markers"

    offenders: list[str] = []
    for path, text in sources:
        relative = path.relative_to(SRC_ROOT)
        tree = ast.parse(text, filename=str(path))
        for hit in _testing_imports(relative, tree):
            offenders.append(f"{relative}: {hit}")

    assert offenders == [], f"production code imports testing: {offenders}"


# --- testing/seams.py -----------------------------------------------------


@pytest.mark.parametrize(
    ("setter_name", "getter_name", "value"),
    _seam_pairs(),
    ids=[
        "secrets",
        "token_provider",
        "http",
        "gateway_transport",
        "policy_client",
        "audit_writer",
        "clock",
        "ulid",
    ],
)
def test_seams__injector_is_gettable_and_resets(
    setter_name: str, getter_name: str, value: object
) -> None:
    seams = _seams_module()
    seams.reset_seams()
    try:
        getter = getattr(seams, getter_name)
        setter = getattr(seams, setter_name)
        assert getter() is None
        setter(value)
        assert getter() is value
        seams.reset_seams()
        assert getter() is None
    finally:
        seams.reset_seams()


def test_seams__reset_clears_every_injector() -> None:
    seams = _seams_module()
    seams.reset_seams()
    try:
        for setter_name, _, value in _seam_pairs():
            getattr(seams, setter_name)(value)
        seams.reset_seams()
        for _, getter_name, _ in _seam_pairs():
            assert getattr(seams, getter_name)() is None
    finally:
        seams.reset_seams()


def test_seams__injectors_are_independent() -> None:
    seams = _seams_module()
    seams.reset_seams()
    try:
        clock = lambda: 42.0
        ulid = lambda: "01ARZ3NDEKTSV4RRFFQ69G5FAV"

        seams.set_clock(clock)
        assert seams.get_clock() is clock
        assert seams.get_ulid() is None

        seams.set_ulid(ulid)
        assert seams.get_ulid() is ulid
        assert seams.get_clock() is clock

        seams.reset_seams()
        assert seams.get_clock() is None
        assert seams.get_ulid() is None
    finally:
        seams.reset_seams()

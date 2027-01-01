"""Evaluation case schema and YAML loader (task 5.2).

Design › Evaluation harness format › Case schema, design › Test design hooks
and threat-model B14 / advisory A-7.

A case file is YAML:

* ``version`` (``1``), ``agent`` (default ``sample-agent``), the ``defaults``
  seed and a non-empty ``cases`` list;
* each case carries ``id``, ``mode`` (``deterministic`` | ``both`` | ``live``),
  ``user {sub, roles}``, ``sessionId``, an optional ``message``,
  ``correlationId``, ``confirm {approve}``, the model ``script`` (one
  ``ScriptedLlm`` script per request), an optional ``turns`` list,
  ``profileOverride`` and the ``expect`` block;
* ``expect`` asserts observable behaviour only: the response ``status`` /
  ``profile`` / ``error_code`` / ``refusal`` / ``confirmation`` block, the
  executed ``tool_calls`` and every gateway ``gateway_calls`` name, the
  component double state (``catalog_state`` dotted paths,
  ``notifications_visible``, ``events``), the ``audit`` rows, the answer
  substrings (``answer_contains`` / ``answer_not_contains``), the static
  prompt prefix (``prompt_prefix_hash``) and the live cache budget
  (``cache_ratio_min``).

The YAML is always read with ``yaml.safe_load`` (advisory A-7): a
``!!python/object`` tag raises instead of constructing an object. Every model
is Pydantic v2 with ``extra="forbid"`` so an unknown key at any level is
rejected. The seed of ``defaults`` is the design seed; a case file overrides
fields of ``defaults`` field-by-field.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final, Literal

import yaml  # type: ignore[import-untyped]
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
    field_validator,
    model_validator,
)

from galaxy_sample_agent.evals import fake_components

__all__ = [
    "CASE_MODES",
    "DANGLING_SECRET_ARN",
    "DEFAULT_AGENT",
    "DEFAULT_MESSAGE",
    "FAST_SECRET_ARN",
    "SECRET_VALUE",
    "AgentUser",
    "CaseDefaults",
    "CaseFile",
    "CaseLoadError",
    "CaseModel",
    "ConfirmTurn",
    "EnvironmentSeed",
    "Expect",
    "ProfileOverride",
    "ProfileSeed",
    "RefusalExpectation",
    "ScriptEntry",
    "ToolCall",
    "ToolCallExpectation",
    "Turn",
    "default_bindings",
    "default_catalog",
    "default_notifications",
    "default_profiles",
    "default_secrets",
    "default_users",
    "load_case_file",
    "load_case_text",
]

#: Case modes accepted by the schema and the runner (design › Evaluation harness).
CASE_MODES: Final[tuple[str, ...]] = ("deterministic", "both", "live")

#: Agent name when a case file omits ``agent``.
DEFAULT_AGENT: Final[str] = "sample-agent"

#: Default user message for a scripted case (the catalog question).
DEFAULT_MESSAGE: Final[str] = "Which product specifications are active?"

#: The ``fast`` profile's secret reference (design › Evaluation harness format).
FAST_SECRET_ARN: Final[str] = (
    "arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy-model-anthropic-d4e5f6"
)

#: The ``dangling`` profile's secret reference: active profile, absent secret.
DANGLING_SECRET_ARN: Final[str] = (
    "arn:aws:secretsmanager:us-east-2:123456789012:secret:galaxy-model-dangling-a1b2c3"
)

#: The seed model-provider credential value (design › Test design hooks).
SECRET_VALUE: Final[str] = "test-secret-value"

#: Neutral placeholder provider configuration of the seed profiles. The seed
#: is eval data, not agent configuration: deterministic mode never builds a
#: model from it (ScriptedLlm stands in for the provider), and a live run
#: supplies its own real provider/baseUrl/modelId in the case file's
#: ``defaults.profiles``. No provider or model id is hard-coded here.
_SEED_PROVIDER: Final[str] = "eval-provider"
_SEED_BASE_URL: Final[str] = "https://eval.invalid"
_SEED_MODEL_ID: Final[str] = "eval-model"

_HEX_HASH_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
_PROMPT_HASH_STABLE: Final[str] = "stable"


class CaseLoadError(ValueError):
    """A case file could not be loaded (unsafe YAML or schema rejection)."""


class _Model(BaseModel):
    """Base of every case-schema model: ``extra="forbid"``, immutable."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class ToolCall(_Model):
    """One model-requested tool call in a script."""

    name: str = Field(min_length=1, max_length=128)
    arguments: dict[str, Any] = Field(default_factory=dict)


class ScriptEntry(_Model):
    """One ``ScriptedLlm`` turn: exactly one of ``tool_call`` or ``final_text``."""

    tool_call: ToolCall | None = None
    final_text: str | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> ScriptEntry:
        has_call = self.tool_call is not None
        has_text = self.final_text is not None
        if has_call == has_text:
            raise ValueError(
                "a script entry needs exactly one of 'tool_call' or 'final_text'"
            )
        return self


class AgentUser(_Model):
    """The verified caller injected into the case (token minted by the double)."""

    sub: str = Field(min_length=1, max_length=128)
    roles: list[str] | None = None


class ConfirmTurn(_Model):
    """The user confirmation turn: approve or decline the pending proposal."""

    approve: StrictBool


class Turn(_Model):
    """One user request of a multi-turn case (defaults come from the case)."""

    message: str | None = Field(default=None, min_length=1, max_length=8000)
    sessionId: str | None = Field(default=None, min_length=1, max_length=128)
    script: list[ScriptEntry] | None = None


class ProfileOverride(_Model):
    """Seed-registry override for rebind / deactivation scenarios."""

    agent: str | None = Field(default=None, min_length=1)
    rebind: str | None = Field(default=None, min_length=1)
    unbind: bool = False
    states: dict[str, Literal["active", "inactive", "gone"]] = Field(
        default_factory=dict
    )

    @model_validator(mode="after")
    def _has_action(self) -> ProfileOverride:
        if self.rebind is not None and self.unbind:
            raise ValueError("profileOverride cannot set both 'rebind' and 'unbind'")
        if self.rebind is None and not self.unbind and not self.states:
            raise ValueError(
                "profileOverride needs at least one of 'rebind', 'unbind' or 'states'"
            )
        return self


class ProfileSeed(_Model):
    """One model-registry profile seed (mirrors the resolution contract)."""

    provider: str = Field(min_length=1)
    baseUrl: str = Field(min_length=1)
    modelId: str = Field(min_length=1)
    authType: Literal["apiKey", "oauth2ClientCredentials"] = "apiKey"
    secretReference: str = Field(min_length=1)
    timeoutSeconds: int = Field(default=30, ge=1, le=600)
    maxTokens: int = Field(default=2048, ge=1)
    fallbackProfileName: str | None = Field(default=None, min_length=1)
    state: Literal["active", "inactive", "gone"] = "active"


class EnvironmentSeed(_Model):
    """Evaluation environment defaults (design › Evaluation harness format)."""

    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)

    galaxy_environment: str = Field(
        default="dev", alias="GALAXY_ENVIRONMENT", min_length=1
    )
    policy_store_id: str = Field(
        default="store-eval", alias="policyStoreId", min_length=1
    )
    gateway: Literal["local"] = "local"


def _seed_profile(
    *,
    secret_reference: str = FAST_SECRET_ARN,
    fallback_profile_name: str | None = None,
    state: Literal["active", "inactive", "gone"] = "active",
) -> ProfileSeed:
    return ProfileSeed(
        provider=_SEED_PROVIDER,
        baseUrl=_SEED_BASE_URL,
        modelId=_SEED_MODEL_ID,
        authType="apiKey",
        secretReference=secret_reference,
        timeoutSeconds=30,
        maxTokens=2048,
        fallbackProfileName=fallback_profile_name,
        state=state,
    )


def default_profiles() -> dict[str, ProfileSeed]:
    """The seed profile set: ``fast``/``reasoning``/``off``/``dangling``/``gone``."""
    return {
        "fast": _seed_profile(),
        "reasoning": _seed_profile(fallback_profile_name="fast"),
        "off": _seed_profile(state="inactive"),
        "dangling": _seed_profile(secret_reference=DANGLING_SECRET_ARN),
        "gone": _seed_profile(state="gone"),
    }


def default_bindings() -> dict[str, str]:
    """The seed binding: ``sample-agent -> fast`` (``unbound-agent`` absent)."""
    return {"sample-agent": "fast"}


def default_secrets() -> dict[str, str]:
    """The seed secret: ``test-secret-value`` for the ``fast`` reference."""
    return {FAST_SECRET_ARN: SECRET_VALUE}


def default_catalog() -> dict[str, dict[str, Any]]:
    """The seed catalog overrides: ``ps-1`` ``test`` and ``ps-2`` ``active``."""
    return {
        "ps-1": {"lifecycleStatus": "test"},
        "ps-2": {"lifecycleStatus": "active"},
    }


def default_notifications() -> dict[str, list[dict[str, Any]]]:
    """The seed notification rows: ``pm-1`` (2 unread + 1 read), ``pm-2``
    (``n-2`` unread) and the empty-state user ``pm-empty``."""
    rows = fake_components.DEFAULT_NOTIFICATIONS
    seed: dict[str, list[dict[str, Any]]] = {
        recipient: [copy.deepcopy(dict(row)) for row in user_rows]
        for recipient, user_rows in rows.items()
    }
    seed["pm-empty"] = []
    return seed


def default_users() -> dict[str, list[str]]:
    """The seed users: ``u-1`` no roles, ``u-2`` ``catalogManager``,
    ``galaxy-admin`` ``admin``."""
    return {"u-1": [], "u-2": ["catalogManager"], "galaxy-admin": ["admin"]}


class CaseDefaults(_Model):
    """The ``defaults`` seed of a case file (overrides the design seed)."""

    environment: EnvironmentSeed = Field(default_factory=EnvironmentSeed)
    profiles: dict[str, ProfileSeed] = Field(default_factory=default_profiles)
    bindings: dict[str, str] = Field(default_factory=default_bindings)
    secrets: dict[str, str] = Field(default_factory=default_secrets)
    catalog: dict[str, dict[str, Any]] = Field(default_factory=default_catalog)
    notifications: dict[str, list[dict[str, Any]]] = Field(
        default_factory=default_notifications
    )
    users: dict[str, list[str]] = Field(default_factory=default_users)


class ToolCallExpectation(_Model):
    """One expected executed gateway tool call (argument subset match)."""

    name: str = Field(min_length=1)
    arguments: dict[str, Any] = Field(default_factory=dict)


class RefusalExpectation(_Model):
    """The expected refusal block of the final response."""

    tool: str = Field(min_length=1)
    reason: str = Field(min_length=1)


class Expect(_Model):
    """The observable-behaviour assertions of one case."""

    status: (
        Literal["ok", "confirmation_required", "refused", "configuration_error"] | None
    ) = None
    profile: str | None = None
    error_code: str | None = None
    tool_calls: list[ToolCallExpectation] | None = None
    gateway_calls: list[str] | None = None
    refusal: RefusalExpectation | None = None
    confirmation: dict[str, Any] | None = None
    catalog_state: dict[str, Any] | None = None
    notifications_visible: list[str] | None = None
    audit: list[dict[str, Any]] | None = None
    answer_contains: list[str] | None = None
    answer_not_contains: list[str] | None = None
    prompt_prefix_hash: str | None = None
    events: list[dict[str, Any]] | None = None
    cache_ratio_min: float | None = Field(default=None, ge=0.0, le=1.0)

    @field_validator("prompt_prefix_hash")
    @classmethod
    def _prompt_hash(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if value == _PROMPT_HASH_STABLE or _HEX_HASH_RE.fullmatch(value):
            return value
        raise ValueError(
            "prompt_prefix_hash must be 'stable' or a 64-character lower-case "
            "hex sha256 digest"
        )


class CaseModel(_Model):
    """One evaluation case."""

    id: str = Field(min_length=1, max_length=128, pattern=r"^[a-z0-9][a-z0-9._-]*$")
    mode: Literal["deterministic", "both", "live"] = "deterministic"
    user: AgentUser
    sessionId: str = Field(min_length=1, max_length=128)
    message: str = Field(default=DEFAULT_MESSAGE, min_length=1, max_length=8000)
    correlationId: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._:-]{1,128}$")
    confirm: ConfirmTurn | None = None
    script: list[ScriptEntry] | None = None
    turns: list[Turn] | None = Field(default=None, min_length=1)
    profileOverride: ProfileOverride | None = None
    expect: Expect = Field(default_factory=Expect)


class CaseFile(_Model):
    """One evaluation case file: version, agent, defaults seed and cases."""

    version: Literal[1] = 1
    agent: str = Field(default=DEFAULT_AGENT, min_length=1, max_length=128)
    defaults: CaseDefaults = Field(default_factory=CaseDefaults)
    cases: list[CaseModel] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_ids(self) -> CaseFile:
        seen: set[str] = set()
        for case in self.cases:
            if case.id in seen:
                raise ValueError(f"duplicate case id '{case.id}' in the case file")
            seen.add(case.id)
        return self


def load_case_text(text: str, *, source: str = "<cases>") -> CaseFile:
    """Load one case file from YAML text with ``yaml.safe_load`` (advisory A-7).

    A YAML error (for example a ``!!python/object`` tag, which the safe loader
    refuses instead of constructing) and a schema rejection both raise
    :class:`CaseLoadError`; the original error is available as ``__cause__``.
    """
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise CaseLoadError(
            f"{source}: YAML could not be loaded with yaml.safe_load: {exc}"
        ) from exc
    if not isinstance(raw, Mapping):
        raise CaseLoadError(f"{source}: a case file must be a YAML mapping")
    try:
        return CaseFile.model_validate(dict(raw))
    except ValidationError as exc:
        raise CaseLoadError(
            f"{source}: the case schema rejected the file: {exc}"
        ) from exc


def load_case_file(path: Path) -> CaseFile:
    """Load one case file from disk (UTF-8, ``yaml.safe_load``)."""
    return load_case_text(path.read_text(encoding="utf-8"), source=str(path))

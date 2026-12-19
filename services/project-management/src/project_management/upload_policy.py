"""The deploy-free upload policy reader (add-project-documents-and-notes,
design › Configuration / D4 — task 3.1).

One SSM JSON parameter — ``/galaxy/<env>/project-management/document-policy`` —
holds the platform's file restrictions (``maxFileSizeBytes``,
``allowedMimeTypes``) and the configured custom document types
(``customDocumentTypes``). Operations change them **without a deployment** (the
spec's configuration-change scenario); the reader caches the policy for a
**30-second monotonic in-process TTL** per Lambda execution environment.

Failure behavior (HLD question 5 — pinned, fail closed):

- a ``GetParameter`` failure (or a **malformed** parameter — a closed Pydantic
  parse, so a typo in the JSON cannot widen restrictions) serves the
  **last-known-good** policy if the cache holds one (any age — a stale
  restriction is still a restriction);
- on a **cold environment with no cache and a failed read**, upload operations
  refuse with TMF ``503`` ``PolicyUnavailable`` — **never** accept an
  unvalidated upload. The spec's rejection scenarios (size/type violations →
  400, nothing stored) are untouched because validation always runs against
  *some* policy.

The known document-type set (``sow``, ``bom``, ``msa``, ``handoffForm``,
``permit``) is **code-level** (the spec names them as the minimum known set);
the effective vocabulary = known set ∪ ``customDocumentTypes``.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from project_management import deps
from project_management.config import document_policy_parameter_name
from project_management.domain import policy_unavailable

__all__ = [
    "KNOWN_DOCUMENT_TYPES",
    "POLICY_TTL_SECONDS",
    "DocumentPolicy",
    "UploadPolicyReader",
    "effective_vocabulary",
    "get_policy_reader",
    "list_document_types",
    "reset_policy_reader",
]

_logger = logging.getLogger(__name__)

#: The known document-type set (the spec's minimum — code-level constants, not
#: configuration; design › Configuration).
KNOWN_DOCUMENT_TYPES: tuple[str, ...] = ("sow", "bom", "msa", "handoffForm", "permit")

#: The in-process cache TTL (design › Configuration — 30 s, monotonic clock).
POLICY_TTL_SECONDS = 30.0

#: The custom-document-type pattern (non-empty, kebab/camel-case; design ›
#: Configuration — each entry validated).
_CUSTOM_TYPE_PATTERN = r"^[a-z][a-zA-Z0-9]*(-[a-z0-9]+)*$"


class DocumentPolicy(BaseModel):
    """The closed SSM policy schema (design › Configuration). A malformed
    parameter fails this parse and is treated as a **read failure** (the
    fail-closed path) — a typo can never widen restrictions."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    max_file_size_bytes: int = Field(alias="maxFileSizeBytes", ge=1)
    allowed_mime_types: list[str] = Field(alias="allowedMimeTypes", min_length=1)
    custom_document_types: list[str] = Field(
        alias="customDocumentTypes", default_factory=list
    )

    @field_validator("allowed_mime_types")
    @classmethod
    def _mime_types_non_empty(cls, value: list[str]) -> list[str]:
        if not all(entry.strip() for entry in value):
            raise ValueError("allowedMimeTypes entries must be non-empty")
        return value

    @field_validator("custom_document_types")
    @classmethod
    def _custom_types_valid(cls, value: list[str]) -> list[str]:
        import re

        pattern = re.compile(_CUSTOM_TYPE_PATTERN)
        seen: set[str] = set()
        for entry in value:
            if not pattern.match(entry):
                raise ValueError(
                    f"customDocumentTypes entry '{entry}' is not a valid "
                    "kebab/camel-case type"
                )
            if entry in seen:
                raise ValueError(f"customDocumentTypes entry '{entry}' is duplicated")
            seen.add(entry)
        return value


class UploadPolicyReader:
    """The cached SSM policy reader (30 s monotonic TTL, last-known-good,
    cold-start fail closed). One instance per Lambda execution environment."""

    def __init__(
        self,
        *,
        ssm: Any,
        parameter_name: str,
        ttl_seconds: float = POLICY_TTL_SECONDS,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ssm = ssm
        self._parameter_name = parameter_name
        self._ttl_seconds = ttl_seconds
        self._monotonic = monotonic
        # The fresh cache entry and the last-known-good (any age) are separate:
        # a stale-but-present last-known-good is served on a read failure, while
        # the fresh entry drives the TTL re-read.
        self._policy: DocumentPolicy | None = None
        self._fetched_at: float | None = None
        self._last_known_good: DocumentPolicy | None = None

    def get(self) -> DocumentPolicy:
        """The current policy (cached ≤ TTL). Raises TMF ``503``
        ``PolicyUnavailable`` on a cold-start read failure (fail closed)."""
        now = self._monotonic()
        if (
            self._policy is not None
            and self._fetched_at is not None
            and now - self._fetched_at < self._ttl_seconds
        ):
            return self._policy
        try:
            response = self._ssm.get_parameter(Name=self._parameter_name)
            raw = response["Parameter"]["Value"]
            policy = DocumentPolicy.model_validate_json(raw)
        except Exception as exc:
            # fail-closed path (ClientError, KeyError, ValidationError, JSON).
            _logger.warning(
                "document-policy read failed; serving last-known-good or "
                "failing closed",
                extra={"failure": type(exc).__name__},
            )
            if self._last_known_good is not None:
                return self._last_known_good
            raise policy_unavailable() from exc
        self._policy = policy
        self._fetched_at = now
        self._last_known_good = policy
        return policy


_reader: UploadPolicyReader | None = None


def get_policy_reader() -> UploadPolicyReader:
    """The module-level reader (lazy in production; tests inject via
    :func:`reset_policy_reader` + a fake SSM)."""
    global _reader
    if _reader is None:
        _reader = UploadPolicyReader(
            ssm=deps.get_ssm(),
            parameter_name=document_policy_parameter_name(),
        )
    return _reader


def reset_policy_reader() -> None:
    """Drop the cached reader (test teardown — the cache-bypass hook the design
    exposes for tests)."""
    global _reader
    _reader = None


def effective_vocabulary(policy: DocumentPolicy) -> frozenset[str]:
    """The effective vocabulary = known set ∪ ``customDocumentTypes``."""
    return frozenset([*KNOWN_DOCUMENT_TYPES, *policy.custom_document_types])


def list_document_types(policy: DocumentPolicy) -> list[dict[str, Any]]:
    """The listable vocabulary (``GET /documentType``): the known types
    (``custom: false``) followed by the configured custom types
    (``custom: true``), de-duplicated."""
    known = set(KNOWN_DOCUMENT_TYPES)
    entries: list[dict[str, Any]] = [
        {"documentType": t, "custom": False} for t in KNOWN_DOCUMENT_TYPES
    ]
    for custom in policy.custom_document_types:
        if custom not in known:
            entries.append({"documentType": custom, "custom": True})
            known.add(custom)
    return entries

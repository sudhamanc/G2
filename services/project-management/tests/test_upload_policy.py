"""Unit tests for the upload-policy reader (task 3.1 — design › Configuration).

The four failure modes the task pins (fresh-read, last-known-good, cold-start
503, malformed) plus the TTL expiry re-read, the effective vocabulary and the
listable type surface — all against a fake SSM (no AWS).
"""

from __future__ import annotations

from typing import Any

import pytest
from botocore.exceptions import ClientError
from galaxy_common.tmf import TmfApiError, TmfErrorKind

from project_management import upload_policy
from project_management.upload_policy import (
    KNOWN_DOCUMENT_TYPES,
    DocumentPolicy,
    UploadPolicyReader,
    effective_vocabulary,
    list_document_types,
)

PARAM = "/galaxy/dev/project-management/document-policy"

DEFAULT_POLICY = {
    "maxFileSizeBytes": 26214400,
    "allowedMimeTypes": ["application/pdf", "image/png"],
    "customDocumentTypes": [],
}


class FakeSSM:
    """The SSM Parameter Store fake: scriptable parameter values and failures."""

    def __init__(self) -> None:
        self.parameters: dict[str, str] = {PARAM: _json(DEFAULT_POLICY)}
        self.fail_with: Exception | None = None
        self.calls: list[str] = []

    def get_parameter(self, *, Name: str) -> dict[str, Any]:
        self.calls.append(Name)
        if self.fail_with is not None:
            raise self.fail_with
        if Name not in self.parameters:
            raise ClientError(
                {"Error": {"Code": "ParameterNotFound", "Message": "nope"}},
                "GetParameter",
            )
        return {"Parameter": {"Value": self.parameters[Name]}}


def _json(value: Any) -> str:
    import json

    return json.dumps(value)


class Clock:
    """An injectable monotonic clock (the TTL test advances it)."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_reader(ssm: FakeSSM, clock: Clock | None = None) -> UploadPolicyReader:
    return UploadPolicyReader(
        ssm=ssm,
        parameter_name=PARAM,
        ttl_seconds=30.0,
        monotonic=clock if clock is not None else Clock(),
    )


# --------------------------------------------------------------------------
# Fresh read + TTL
# --------------------------------------------------------------------------


def test_fresh_read_parses_the_policy() -> None:
    ssm = FakeSSM()
    reader = make_reader(ssm)
    policy = reader.get()
    assert policy.max_file_size_bytes == 26214400
    assert policy.allowed_mime_types == ["application/pdf", "image/png"]
    assert ssm.calls == [PARAM]


def test_ttl_expiry_re_reads() -> None:
    ssm = FakeSSM()
    clock = Clock()
    reader = make_reader(ssm, clock)
    reader.get()
    assert len(ssm.calls) == 1
    # Within the TTL — served from cache (no second read).
    clock.advance(29.0)
    reader.get()
    assert len(ssm.calls) == 1
    # Past the TTL — re-read.
    clock.advance(2.0)
    reader.get()
    assert len(ssm.calls) == 2


def test_cached_policy_is_returned_within_ttl() -> None:
    ssm = FakeSSM()
    clock = Clock()
    reader = make_reader(ssm, clock)
    first = reader.get()
    # A change in SSM within the TTL is NOT picked up (the cache serves the
    # entry read at fetch time).
    ssm.parameters[PARAM] = _json({**DEFAULT_POLICY, "maxFileSizeBytes": 999})
    clock.advance(10.0)
    second = reader.get()
    assert second.max_file_size_bytes == first.max_file_size_bytes == 26214400
    assert len(ssm.calls) == 1


# --------------------------------------------------------------------------
# Failure modes (fail closed)
# --------------------------------------------------------------------------


def test_cold_start_failure_is_503_policy_unavailable() -> None:
    ssm = FakeSSM()
    ssm.fail_with = ClientError(
        {"Error": {"Code": "ThrottlingException"}}, "GetParameter"
    )
    reader = make_reader(ssm)
    with pytest.raises(TmfApiError) as exc_info:
        reader.get()
    assert exc_info.value.kind is TmfErrorKind.DOWNSTREAM_UNAVAILABLE
    assert exc_info.value.reason == "PolicyUnavailable"


def test_last_known_good_is_served_on_read_failure() -> None:
    ssm = FakeSSM()
    reader = make_reader(ssm)
    first = reader.get()  # primes the last-known-good
    ssm.fail_with = ClientError(
        {"Error": {"Code": "ThrottlingException"}}, "GetParameter"
    )
    # Force a re-read (past the TTL) so the reader hits the failing SSM and
    # falls back to the last-known-good (any age — a stale restriction is still
    # a restriction).
    reader._monotonic = _AdvancingClock(1000.0, step=100.0)  # type: ignore[misc]
    served = reader.get()
    assert served.max_file_size_bytes == first.max_file_size_bytes


class _AdvancingClock:
    """A clock that jumps far ahead on every call (forces a re-read)."""

    def __init__(self, start: float, step: float) -> None:
        self.now = start
        self.step = step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


def test_malformed_json_is_a_read_failure_cold() -> None:
    ssm = FakeSSM()
    ssm.parameters[PARAM] = "{not json"
    reader = make_reader(ssm)
    with pytest.raises(TmfApiError) as exc_info:
        reader.get()
    assert exc_info.value.reason == "PolicyUnavailable"


def test_malformed_json_serves_last_known_good_when_warm() -> None:
    ssm = FakeSSM()
    reader = make_reader(ssm)
    first = reader.get()  # prime
    ssm.parameters[PARAM] = "{not json"  # a typo cannot widen restrictions
    reader._monotonic = _AdvancingClock(1000.0, step=100.0)  # type: ignore[misc]
    served = reader.get()
    assert served.max_file_size_bytes == first.max_file_size_bytes


def test_schema_violation_is_a_read_failure() -> None:
    # A policy with an empty allow-list violates the closed schema (min_length=1)
    # — treated as a read failure (cold → 503), never accepted.
    ssm = FakeSSM()
    ssm.parameters[PARAM] = _json(
        {"maxFileSizeBytes": 100, "allowedMimeTypes": [], "customDocumentTypes": []}
    )
    reader = make_reader(ssm)
    with pytest.raises(TmfApiError) as exc_info:
        reader.get()
    assert exc_info.value.reason == "PolicyUnavailable"


# --------------------------------------------------------------------------
# Vocabulary + listable surface
# --------------------------------------------------------------------------


def test_effective_vocabulary_is_known_union_custom() -> None:
    policy = DocumentPolicy.model_validate(
        {
            "maxFileSizeBytes": 100,
            "allowedMimeTypes": ["application/pdf"],
            "customDocumentTypes": ["siteSurveyReport", "signedHandoffForm"],
        }
    )
    vocabulary = effective_vocabulary(policy)
    for known in KNOWN_DOCUMENT_TYPES:
        assert known in vocabulary
    assert "siteSurveyReport" in vocabulary
    assert "signedHandoffForm" in vocabulary


def test_list_document_types_orders_known_then_custom() -> None:
    policy = DocumentPolicy.model_validate(
        {
            "maxFileSizeBytes": 100,
            "allowedMimeTypes": ["application/pdf"],
            "customDocumentTypes": ["siteSurveyReport"],
        }
    )
    entries = list_document_types(policy)
    assert entries[0] == {"documentType": "sow", "custom": False}
    custom = [entry for entry in entries if entry["custom"]]
    assert custom == [{"documentType": "siteSurveyReport", "custom": True}]
    # The known set is always present, in order.
    assert [
        entry["documentType"] for entry in entries[: len(KNOWN_DOCUMENT_TYPES)]
    ] == [
        *KNOWN_DOCUMENT_TYPES,
    ]


def test_custom_type_validation_rejects_bad_entries() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        DocumentPolicy.model_validate(
            {
                "maxFileSizeBytes": 100,
                "allowedMimeTypes": ["application/pdf"],
                "customDocumentTypes": ["not a valid type!"],
            }
        )
    with pytest.raises(ValidationError):
        DocumentPolicy.model_validate(
            {
                "maxFileSizeBytes": 100,
                "allowedMimeTypes": ["application/pdf"],
                "customDocumentTypes": ["dup", "dup"],
            }
        )


def test_module_reader_is_resettable() -> None:
    # The design's cache-bypass hook: reset drops the module-level reader.
    upload_policy.reset_policy_reader()
    assert upload_policy._reader is None

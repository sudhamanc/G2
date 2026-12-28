"""PatternService and DryRunService: the fulfillment-pattern lifecycle (ADR-0006).

* Content is validated by the shared pure DSL library (all error codes, phase
  ordered) and stored **canonical**; ``content_sha256`` is its hash.
* Lifecycle ``draft → test → published → retired``; content is editable only in
  ``draft``/``test`` (so a published version is immutable, and a plan can keep
  resolving it by id for as long as it lives).
* **Publication gate:** ``test → published`` needs a ``dry_run`` record for the
  *current* content hash (``409 DryRunRequired``); any edit changes the hash.
* ``DryRunService`` is constructed with a ``Repository`` and ``KnownSystems`` only
  — no outbox, publisher or client — and performs exactly one dry-run upsert
  (ADR-0006 #5).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from galaxy_common.db import Executor
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from galaxy_fulfillment_dsl.canonical import canonical_document
from galaxy_fulfillment_dsl.evaluate import (
    InvalidEvaluationInputError,
    validate_evaluation_input,
)
from galaxy_fulfillment_dsl.expand import InvalidSampleError, Sample, expand
from galaxy_fulfillment_dsl.validate import ValidationIssue, validate

from service_catalog import registry_repository as reg_repo
from service_catalog import repository as repo
from service_catalog.common import (
    Doc,
    TransitionSink,
    canonical_uuid,
    invalid_input,
    not_found,
    parse_sites,
    reject_unknown_keys,
    require_uuid_or_404,
    state_conflict,
    unknown_reference,
)
from service_catalog.known_systems import KnownSystems

__all__ = [
    "PATTERN_TRANSITIONS",
    "DryRunService",
    "PatternInvalidError",
    "PatternService",
    "pattern_etag",
    "pattern_resource",
]

PATTERN_STATES = ("draft", "test", "published", "retired")
PATTERN_TRANSITIONS: dict[str, str] = {
    "draft": "test",
    "test": "published",
    "published": "retired",
}
_CREATE_KEYS = (
    "name",
    "description",
    "serviceSpecification",
    "dslVersion",
    "steps",
    "copyFrom",
)
_PATCH_KEYS = ("name", "description", "dslVersion", "steps", "lifecycleStatus")


class PatternInvalidError(TmfApiError):
    """``400 InvalidPattern``; ``issues`` become the body's ``errors[]``."""

    def __init__(self, issues: list[ValidationIssue]) -> None:
        super().__init__(
            TmfErrorKind.VALIDATION,
            reason="InvalidPattern",
            message=issues[0].message,
            extra={
                "@type": "PatternValidationError",
                "errors": [issue.to_dict() for issue in issues],
            },
        )
        self.issues = issues


def _validated(
    steps: object, dsl_version: object, known: KnownSystems
) -> tuple[Doc, str]:
    """Validate ``{dslVersion, steps}`` and return ``(canonical document, sha256)``."""
    if not isinstance(steps, list):
        raise invalid_input("steps must be an array of step objects")
    document = {
        "dslVersion": dsl_version if dsl_version is not None else "1.0",
        "steps": steps,
    }
    issues = validate(document, known.contains)
    if issues:
        raise PatternInvalidError(issues)
    return canonical_document(document)


def pattern_etag(pattern: Doc) -> str:
    """Weak ETag: published versions are immutable, so clients may cache them."""
    return f'W/"{pattern["content_sha256"][:16]}-{pattern["lifecycle_status"]}"'


def _steps_with_compensation(content: Doc) -> list[Doc]:
    steps: list[Doc] = [dict(s) for s in content["steps"]]
    by_target = {
        s["compensates"]: s["id"] for s in steps if s["kind"] == "compensation"
    }
    for step in steps:
        if step["id"] in by_target:
            step["compensatedBy"] = by_target[step["id"]]
    return steps


def pattern_resource(
    pattern: Doc, *, dry_run_validated: bool, include_steps: bool = True
) -> Doc:
    """API-shaped body (handlers add ``href``/``@type``)."""
    out: Doc = {
        "id": pattern["id"],
        "serviceSpecification": {"id": pattern["spec_id"]},
        "version": pattern["version_number"],
        "lifecycleStatus": pattern["lifecycle_status"],
        "dslVersion": pattern["dsl_version"],
        "stepCount": pattern["step_count"],
        "dryRunValidated": dry_run_validated,
        "contentSha256": pattern["content_sha256"],
        "createdAt": pattern["created_at"],
        "updatedAt": pattern["updated_at"],
    }
    for key in ("name", "description"):
        if pattern.get(key) is not None:
            out[key] = pattern[key]
    if include_steps:
        out["steps"] = _steps_with_compensation(pattern["content"])
    return out


def _resource(conn: Executor, pattern: Doc, *, include_steps: bool = True) -> Doc:
    flag = repo.has_dry_run(conn, pattern["id"], pattern["content_sha256"])
    return pattern_resource(
        pattern, dry_run_validated=flag, include_steps=include_steps
    )


def _ref_id(body: Mapping[str, Any], key: str) -> str | None:
    ref = body.get(key)
    if not isinstance(ref, dict) or set(ref) - {"id"}:
        raise invalid_input(f"{key} must be an object {{id}}")
    return canonical_uuid(ref.get("id"))


class PatternService:
    def __init__(
        self,
        repository: repo.Repository,
        known_systems: KnownSystems,
        *,
        sink: TransitionSink | None = None,
    ) -> None:
        self._repo = repository
        self._known = known_systems
        self._sink = sink

    # -- queries ------------------------------------------------------------

    def list(
        self,
        *,
        offset: int,
        limit: int,
        spec_id: str | None = None,
        lifecycle_status: str | None = None,
        include_steps: bool = False,
    ) -> tuple[int, list[Doc]]:
        if lifecycle_status is not None and lifecycle_status not in PATTERN_STATES:
            raise invalid_input("lifecycleStatus filter is invalid")
        spec_filter = None
        if spec_id is not None:
            spec_filter = canonical_uuid(spec_id)
            if spec_filter is None:
                raise invalid_input("serviceSpecificationId filter must be a UUID")

        def work(conn: Executor) -> tuple[int, list[Doc]]:
            total, items = repo.list_patterns(
                conn,
                spec_id=spec_filter,
                lifecycle_status=lifecycle_status,
                offset=offset,
                limit=limit,
            )
            return total, [
                _resource(conn, p, include_steps=include_steps) for p in items
            ]

        return self._repo.run(work)

    def get(self, pattern_id: str) -> tuple[Doc, str]:
        """``(resource, ETag)`` for one pattern version."""
        pid = require_uuid_or_404(pattern_id)

        def work(conn: Executor) -> tuple[Doc, str]:
            pattern = repo.load_pattern(conn, pid)
            if pattern is None:
                raise not_found()
            return _resource(conn, pattern), pattern_etag(pattern)

        return self._repo.run(work)

    # -- commands -----------------------------------------------------------

    def create(self, raw: object) -> Doc:
        """Create a draft version from ``steps`` or ``copyFrom`` (steps only)."""
        if not isinstance(raw, dict):
            raise invalid_input("The request body must be a JSON object")
        reject_unknown_keys(raw, _CREATE_KEYS, "fulfillmentPattern")
        if ("steps" in raw) == ("copyFrom" in raw):
            raise invalid_input("Exactly one of steps or copyFrom is required")
        name, description = (
            _optional_text(raw, "name", 200),
            _optional_text(raw, "description", 2000),
        )
        spec_id = (
            _ref_id(raw, "serviceSpecification")
            if "serviceSpecification" in raw
            else None
        )
        if "serviceSpecification" not in raw:
            raise invalid_input("serviceSpecification is required")
        if spec_id is None:
            raise unknown_reference(
                "serviceSpecification.id must be the id of a service specification"
            )
        copy_from = _ref_id(raw, "copyFrom") if "copyFrom" in raw else None
        if "copyFrom" in raw and copy_from is None:
            raise unknown_reference(
                "copyFrom.id must be the id of a fulfillment pattern"
            )
        prepared = (
            _validated(raw["steps"], raw.get("dslVersion"), self._known)
            if "steps" in raw
            else None
        )

        def work(conn: Executor) -> Doc:
            if prepared is not None:
                canonical, digest = prepared
            else:
                assert copy_from is not None
                source = repo.load_pattern(conn, copy_from)
                if source is None:
                    raise unknown_reference(
                        f"Fulfillment pattern {copy_from} not found"
                    )
                canonical, digest = _validated(
                    source["content"]["steps"], source["dsl_version"], self._known
                )
            pattern = repo.create_pattern(
                conn,
                spec_id=spec_id,
                name=name,
                description=description,
                dsl_version=canonical["dslVersion"],
                step_count=len(canonical["steps"]),
                content=canonical,
                content_sha256=digest,
            )
            return _resource(conn, pattern)

        return self._repo.run(work)

    def update(self, pattern_id: str, raw: object) -> Doc:
        """Merge-patch: content edit (draft/test) and/or one lifecycle transition."""
        pid = require_uuid_or_404(pattern_id)
        if not isinstance(raw, dict):
            raise invalid_input("The patch body must be a JSON object")
        reject_unknown_keys(raw, _PATCH_KEYS, "fulfillmentPattern")
        if any(v is None for v in raw.values()):
            raise invalid_input("null is not allowed in a merge-patch")
        name, description = (
            _optional_text(raw, "name", 200),
            _optional_text(raw, "description", 2000),
        )
        target = raw.get("lifecycleStatus")
        if "lifecycleStatus" in raw and target not in PATTERN_STATES:
            raise invalid_input(f"lifecycleStatus must be one of {PATTERN_STATES}")
        edits_content = "steps" in raw or "dslVersion" in raw
        if "dslVersion" in raw and "steps" not in raw and raw["dslVersion"] != "1.0":
            raise invalid_input("dslVersion must be '1.0'")
        prepared = (
            _validated(raw["steps"], raw.get("dslVersion"), self._known)
            if "steps" in raw
            else None
        )
        edits_meta = name is not None or description is not None

        def work(conn: Executor) -> Doc:
            if target == "retired":
                # Workflow E: serialize the retirement guard with every
                # archetype/modifier write on the shared registry guard row.
                reg_repo.upsert_registry_guard(conn, reg_repo.REGISTRY_GUARD_KEY)
            pattern = repo.load_pattern(conn, pid)
            if pattern is None:
                raise not_found()
            current = pattern["lifecycle_status"]
            if (edits_content or edits_meta) and current not in ("draft", "test"):
                raise state_conflict(
                    f"A {current} pattern version is immutable; create a new version"
                )
            if target is not None and PATTERN_TRANSITIONS.get(current) != target:
                raise state_conflict(
                    f"Invalid lifecycle transition {current} → {target}"
                )
            digest = pattern["content_sha256"]
            if edits_content or edits_meta:
                canonical = prepared[0] if prepared else None
                if prepared:
                    digest = prepared[1]
                repo.update_pattern_content(
                    conn,
                    pid,
                    name=name,
                    description=description,
                    content=canonical,
                    dsl_version=canonical["dslVersion"] if canonical else None,
                    step_count=len(canonical["steps"]) if canonical else None,
                    content_sha256=digest if canonical else None,
                )
            if target is not None:
                self._check_gate(conn, pid, str(target), digest)
                repo.set_pattern_lifecycle(conn, pid, current=current, new=str(target))
            updated = repo.load_pattern(conn, pid) or {}
            if target is not None and self._sink is not None:
                self._sink.pattern_transition(conn, updated, current)
            return _resource(conn, updated)

        return self._repo.run(work)

    @staticmethod
    def _check_gate(conn: Executor, pattern_id: str, target: str, digest: str) -> None:
        if target == "published" and not repo.has_dry_run(conn, pattern_id, digest):
            raise TmfApiError(
                TmfErrorKind.STATE_CONFLICT,
                reason="DryRunRequired",
                message="A successful dry run of the current content is required before publication",
            )
        if target == "retired":
            referrer = repo.pattern_referrer(conn, pattern_id)
            if referrer is not None:
                raise state_conflict(
                    f"Cannot retire: referenced by service specification {referrer}; detach it first"
                )
            archetype = reg_repo.archetype_referrer_for_pattern(conn, pattern_id)
            if archetype is not None:
                raise state_conflict(
                    f"Cannot retire: referenced by archetype '{archetype['code']}'"
                )

    def delete(self, pattern_id: str) -> None:
        pid = require_uuid_or_404(pattern_id)
        self._repo.run(lambda conn: repo.delete_pattern(conn, pid))


def _optional_text(body: Mapping[str, Any], key: str, max_len: int) -> str | None:
    if key not in body:
        return None
    value = body[key]
    if not isinstance(value, str) or len(value) > max_len:
        raise invalid_input(f"{key} must be a string of at most {max_len} characters")
    return value


class DryRunService:
    """Plan preview without side effects (ADR-0006 #5); draft/test versions only.

    Deliberately takes only a :class:`~service_catalog.repository.Repository` and
    :class:`KnownSystems`: nothing here can call a system, create a task or write
    an event. The single write is the dry-run record for the current content hash.
    """

    def __init__(
        self, repository: repo.Repository, known_systems: KnownSystems
    ) -> None:
        self._repo = repository
        self._known = known_systems

    def run(self, pattern_id: str, raw_sample: object, principal: str) -> Doc:
        pid = require_uuid_or_404(pattern_id)
        sample = _parse_sample(raw_sample)

        def work(conn: Executor) -> Doc:
            pattern = repo.load_pattern(conn, pid)
            if pattern is None:
                raise not_found()
            if pattern["lifecycle_status"] not in ("draft", "test"):
                raise state_conflict(
                    f"A {pattern['lifecycle_status']} pattern version cannot be dry-run"
                )
            issues = validate(pattern["content"], self._known.contains)
            if issues:
                raise PatternInvalidError(issues)
            try:
                preview = expand(pattern["content"], sample)
            except InvalidSampleError as exc:
                raise TmfApiError(
                    TmfErrorKind.VALIDATION, reason="InvalidSample", message=str(exc)
                ) from exc
            repo.record_dry_run(conn, pid, pattern["content_sha256"], principal)
            return {
                "patternVersionId": pid,
                "contentSha256": pattern["content_sha256"],
                "dslVersion": pattern["dsl_version"],
                **preview.to_dict(),
            }

        return self._repo.run(work)


def _parse_sample(raw: object) -> Sample:
    """Validate the bounded sample (TM-SC-2) before any work; ``400 InvalidSample``."""
    try:
        if not isinstance(raw, dict) or "sampleOrderItem" not in raw:
            raise InvalidSampleError("sampleOrderItem is required")
        reject_unknown_keys(raw, ("sampleOrderItem",), "dryRun")
        item = raw["sampleOrderItem"]
        if not isinstance(item, dict):
            raise InvalidSampleError("sampleOrderItem must be an object")
        reject_unknown_keys(
            item,
            ("productSpecificationVersionId", "characteristics", "sites"),
            "sampleOrderItem",
        )
        if canonical_uuid(item.get("productSpecificationVersionId")) is None:
            raise InvalidSampleError("productSpecificationVersionId must be a UUID")
        evaluated = validate_evaluation_input(
            item.get("characteristics"), parse_sites(item.get("sites"))
        )
        return Sample(evaluated.sites)
    except (InvalidSampleError, InvalidEvaluationInputError, TmfApiError) as exc:
        raise TmfApiError(
            TmfErrorKind.VALIDATION,
            reason="InvalidSample",
            message=getattr(exc, "message", None) or str(exc) or "Invalid sample",
        ) from exc
